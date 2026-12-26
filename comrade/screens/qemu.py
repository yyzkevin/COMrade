"""
qemu.py - QEMU through its monitor, the human one (-monitor) or QMP (-qmp): which it is shows when it connects.

  qemu:/run/vm1.mon         qemu:127.0.0.1:4444
  qemu-system-i386 ... -qmp unix:/run/vm1.mon,server=on,wait=off

QMP can do more: hold a key down, and put the pointer on a pixel when the machine has a USB tablet. A monitor
takes one client at a time, so each call connects, asks and leaves. QEMU writes the picture to a file, so it and
the bridge must see the same folder (COMRADE_SHOT_DIR).
"""

from __future__ import annotations

import json
import os
import tempfile
import time

from .base import Lines, Screen, ScreenError, parse_address, png_size, ppm_to_png, shot_dir, show_address

QCODE = {"enter": "ret", "space": "spc", "ins": "insert", "del": "delete", "caps": "caps_lock", "numlock": "num_lock",
         "scrolllock": "scroll_lock", "printscreen": "print", "win": "meta_l", "rctrl": "ctrl_r", "ralt": "alt_r",
         "rshift": "shift_r", "-": "minus", "=": "equal", "\\": "backslash", ";": "semicolon", "'": "apostrophe",
         ",": "comma", ".": "dot", "/": "slash", "`": "grave_accent", "[": "bracket_left", "]": "bracket_right"}
PACE = 0.04         # between strokes; sendkey itself holds each for 20 ms


class _Monitor:
    """One conversation with the monitor, whichever kind it is."""

    def __init__(self, spec: dict):
        self.c = Lines(spec, 20)
        try:
            while b"\n" not in self.c.buf and b"(qemu)" not in self.c.buf:
                b = self.c.s.recv(65536)
                if not b:
                    raise ConnectionError("it closed the connection")
                self.c.buf += b
            self.qmp = self.c.buf.lstrip().startswith(b"{")
            if self.qmp:
                self.c.line()
                self.execute("qmp_capabilities")
            else:
                self.c.until(b"(qemu) ")
        except BaseException:
            self.c.close()
            raise

    def execute(self, cmd: str, **args):
        self.c.send(json.dumps({"execute": cmd, "id": cmd, **({"arguments": args} if args else {})}))
        while True:
            r = json.loads(self.c.line())
            if "error" in r and r.get("id", cmd) == cmd:
                raise ScreenError("QEMU: " + r["error"].get("desc", "refused"))
            if r.get("id") == cmd:
                return r["return"]

    def hmp(self, line: str) -> str:
        """A human-monitor command; what it printed."""
        if self.qmp:
            return self.execute("human-monitor-command", **{"command-line": line}).strip()
        self.c.send(line)
        out = self.c.until(b"(qemu) ").decode(errors="replace")
        return out.partition("\n")[2].strip()       # the first line is the echo of the command

    def input(self, *events: dict) -> None:
        self.execute("input-send-event", events=list(events))

    def close(self):
        self.c.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class Qemu(Screen):
    usage = "qemu:/PATH/TO/SOCKET or qemu:HOST:PORT (QEMU's -monitor or -qmp)"
    can = frozenset({"picture", "keys", "hold", "mouse", "mouse-relative"})
    parse = staticmethod(parse_address)
    show = staticmethod(show_address)

    def _with(self, do):
        try:
            with _Monitor(self.spec) as m:
                return do(m)
        except (OSError, ValueError) as exc:
            raise ScreenError(f"QEMU's monitor doesn't answer at {show_address(self.spec)} "
                              f"(off, or another client has it?): {exc}") from exc

    def grab(self):
        with tempfile.TemporaryDirectory(dir=shot_dir(), prefix="comrade-") as d:
            if shot_dir():
                os.chmod(d, 0o777)              # QEMU may run as another user there
            f = os.path.join(d, "screen.ppm")
            said = self._with(lambda m: m.hmp("screendump " + f))
            end = time.monotonic() + 3
            while True:                         # older QEMUs answer before the file is whole
                try:
                    with open(f, "rb") as h:
                        png = ppm_to_png(h.read())
                    png_size(png)
                    return png
                except (OSError, ValueError) as exc:
                    if time.monotonic() > end:
                        raise ScreenError(f"QEMU's picture didn't arrive ({said or exc}). QEMU writes it to a file: if it "
                                          "runs elsewhere or as another user, set COMRADE_SHOT_DIR to a folder both have") from exc
                    time.sleep(0.05)

    def keys(self, strokes):
        def do(m):
            for st in strokes:
                said = m.hmp("sendkey " + "-".join(QCODE.get(k, k) for k in st) + " 20")
                if said:
                    raise ScreenError("QEMU: " + said)
                time.sleep(PACE)
        self._with(do)

    def _qmp(self, what, do):
        def go(m):
            if not m.qmp:
                raise ScreenError(f"QEMU's human monitor can't {what}: give the machine a QMP socket "
                                  "(-qmp unix:/PATH,server=on,wait=off) and use that")
            do(m)
        self._with(go)

    def key(self, name, down):
        self._qmp("hold a key down", lambda m: m.input(
            {"type": "key", "data": {"down": down, "key": {"type": "qcode", "data": QCODE.get(name, name)}}}))

    _down: frozenset = frozenset()

    def mouse(self, x=None, y=None, dx=0, dy=0, buttons=()):
        ev = []
        if x is not None:
            w, h = png_size(self.grab())        # QEMU's axes run from 0 to 32767 over the picture
            ev = [{"type": "abs", "data": {"axis": a, "value": max(0, min(32767, round((v + .5) * 32767 / n)))}}
                  for a, v, n in (("x", x, w), ("y", y, h))]
        else:
            ev = [{"type": "rel", "data": {"axis": a, "value": v}} for a, v in (("x", dx), ("y", dy)) if v]
        now = frozenset(buttons)
        ev += [{"type": "btn", "data": {"button": b, "down": b in now}} for b in sorted(now ^ self._down)]

        def do(m):
            if x is not None and not any(p.get("absolute") for p in m.execute("query-mice")):
                raise ScreenError("this machine has a mouse, which only moves by a distance: use relative=True, or start "
                                  "QEMU with -device usb-tablet (the guest needs a driver for it)")
            if ev:
                m.input(*ev)
        self._qmp("move the mouse", do)
        self._down = now
