"""
base.py - what a screen driver is.

A driver is a plain blocking class. The bridge calls it from a worker thread, one call at a time, and never
from two threads at once, so it needs no locks and no asyncio. It says what it can do in `can`, does
the methods that go with that, and raises ScreenError with a sentence a person can act on when it can't.
Waiting, OCR, the motion check, the link lock and the MCP tools are done once for all drivers, elsewhere.
"""

from __future__ import annotations

import os
import re
import socket
import struct
import time
import zlib


class ScreenError(RuntimeError):
    pass


class Refused(ScreenError):
    """The screen is there and understood, and said no: the reason in words."""


class Screen:
    usage = "KIND:REST"         # shown when an endpoint can't be read

    # Any of: "picture"  grab()          "text"   text()             "keys"  keys()
    #         "hold"     key()           "mouse"  mouse(x=, y=)      "mouse-relative"  mouse(dx=, dy=)
    #         "fast"     fast()
    #         "fields"   form(), fill(), cursor(), type(), press(): a terminal with a form on it (terminal.py)
    # A driver that only learns this once connected sets it in open().
    can: frozenset = frozenset({"picture", "keys"})

    poll = (0.3, 1.0)           # seconds between looks while waiting: in the first 5 s, and after them
    lag = 4.0                   # after keys, how long nothing may move before "nothing came of it"

    def __init__(self, spec: dict):
        self.spec = spec

    # -- the endpoint ----------------------------------------------------------
    @classmethod
    def parse(cls, rest: str) -> dict:
        """The endpoint after 'KIND:' as settings. ValueError when it can't be read."""
        raise NotImplementedError

    @classmethod
    def show(cls, spec: dict) -> str:
        """The settings as an endpoint again, for people and lists: no secrets in it."""
        raise NotImplementedError

    # -- the connection --------------------------------------------------------
    def open(self) -> None:
        """Connect, if there is something to keep connected. Called before the first use, and again after
        close() or an error, so it may be called at any time."""

    def close(self) -> None:
        """Let go of the screen (another session or person may want it). open() may follow."""

    # -- the screen ------------------------------------------------------------
    def text(self) -> list[str] | None:
        """The screen's rows as exact text, or None when it isn't in a text mode now."""
        return None

    def grab(self) -> bytes:
        """The screen now, as PNG."""
        raise NotImplementedError

    # -- a terminal with input fields (an IBM 5250) -------------------------------
    def form(self) -> dict:
        """The screen as the host made it: {"seq" (another at each change), "rows", "cols", "text": [row...], "cursor": [row, col],
        "fields": [{"n", "row", "col", "length", "label", "value", "hidden", "numeric"}...], "locked", "error": words or None,
        "insert", "session"}. All counted from 1. `fields` are the input fields; a hidden one's value is None."""
        raise NotImplementedError

    def fill(self, fields: list[dict]) -> None:
        """Clear each field and type its value: [{"field": number, "value": text}]."""
        raise NotImplementedError

    def cursor(self, row: int, col: int) -> None:
        raise NotImplementedError

    def type(self, text: str) -> None:
        """Type at the cursor. Refused, with the terminal's reason, where it takes no such character."""
        raise NotImplementedError

    def press(self, key: str) -> None:
        """One key of the terminal (terminal.KEYS)."""
        raise NotImplementedError

    # -- the keyboard ----------------------------------------------------------
    def keys(self, strokes: list[tuple[str, ...]]) -> None:
        """Press each stroke and let it go, at a pace the machine keeps up with. A stroke is the keys held
        together, in order, e.g. ("ctrl", "alt", "del"), ("shift", "1") or ("a",): names from strokes.KEYS and
        the unshifted characters of a US keyboard."""
        raise NotImplementedError

    def key(self, name: str, down: bool) -> None:
        """Press (and hold) or let go of one key, named as in keys()."""
        raise NotImplementedError

    # -- the mouse -------------------------------------------------------------
    def mouse(self, x: int | None = None, y: int | None = None, dx: int = 0, dy: int = 0,
              buttons: tuple[str, ...] = ()) -> None:
        """Move to a pixel of the picture (x, y) or by (dx, dy), then have exactly these buttons down
        ("left", "right", "middle")."""
        raise NotImplementedError

    def click(self, x: int | None, y: int | None, button: str, double: bool = False) -> None:
        for n in range(2 if double else 1):
            if n:
                time.sleep(0.08)
            self.mouse(x, y)
            time.sleep(0.05)
            self.mouse(x, y, buttons=(button,))
            time.sleep(0.08)
            self.mouse(x, y)

    # -- the rest --------------------------------------------------------------
    def fast(self, on: bool) -> None:
        """Run the machine as fast as it goes (emulators), or at its own speed again."""


# ---- helpers for drivers ------------------------------------------------------

def parse_address(rest: str) -> dict:
    """'/path/to/socket' or 'HOST:PORT'."""
    if "/" in rest:
        return {"path": rest}
    host, _, port = rest.rpartition(":")
    if not host or not port.isdigit():
        raise ValueError(f"{rest!r} is neither a socket's path (/run/x.sock) nor HOST:PORT")
    return {"host": host.strip("[]"), "port": int(port)}


def show_address(spec: dict) -> str:
    if "path" in spec:
        return spec["path"]
    host = f"[{spec['host']}]" if ":" in spec["host"] else spec["host"]
    return f"{host}:{spec['port']}"


class Lines:
    """A socket that talks in lines."""

    def __init__(self, spec: dict, timeout: float = 30.0):
        self.buf = b""
        if "path" in spec:
            self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.s.settimeout(timeout)
            try:
                self.s.connect(spec["path"])
            except BaseException:
                self.s.close()
                raise
        else:
            self.s = socket.create_connection((spec["host"], spec["port"]), timeout)

    def send(self, line: str) -> None:
        self.s.sendall(line.encode() + b"\n")

    def until(self, mark: bytes) -> bytes:
        while mark not in self.buf:
            b = self.s.recv(1 << 20)
            if not b:
                raise ConnectionError("it closed the connection")
            self.buf += b
        got, self.buf = self.buf.split(mark, 1)
        return got

    def line(self) -> bytes:
        return self.until(b"\n")

    def close(self) -> None:
        self.s.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def ppm_to_png(ppm: bytes) -> bytes:
    """A binary PPM (P6, 8 bits) as PNG. ValueError while it is still being written."""
    m = re.match(rb"P6\s+(?:#[^\n]*\n\s*)*(\d+)\s+(\d+)\s+255\s", ppm)
    if not m:
        raise ValueError("not a whole PPM picture")
    w, h = int(m[1]), int(m[2])
    rgb = memoryview(ppm)[m.end():]
    if len(rgb) < w * h * 3:
        raise ValueError("not a whole PPM picture")
    raw = b"".join(b"\0" + rgb[y * w * 3:(y + 1) * w * 3] for y in range(h))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 1)) + chunk(b"IEND", b""))


def png_size(png: bytes) -> tuple[int, int]:
    if png[:8] != b"\x89PNG\r\n\x1a\n" or len(png) < 24:
        raise ScreenError("the screen's picture didn't arrive as a PNG")
    return struct.unpack(">II", png[16:24])


def shot_dir() -> str | None:
    """Where a driver whose emulator writes the picture to a file has it written. The emulator must see the
    same folder: COMRADE_SHOT_DIR names one for an emulator in a container or under another user."""
    return os.environ.get("COMRADE_SHOT_DIR") or None
