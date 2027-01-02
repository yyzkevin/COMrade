"""
windows.py - Windows' screen, keyboard, mouse and memory through COMRADE's device there (src/vxd/comvxd.asm).

While Windows runs in 386 enhanced mode (Windows 3.1, Windows 95) the resident agent is only the pipe: it
keeps the link, and the device it had Windows load answers from inside Windows, making Windows' own calls.
This module is the bridge's half:

  look()    what the monitor shows now. Windows' screen is a picture GDI copies (any size, any display
            driver, any number of colours); a DOS box that fills the screen is read from the display's own
            registers and memory, a text screen as its rows
  type()    scan codes into the VM that has the keyboard
  mouse()   the pointer to a pixel or by a distance, and its buttons, through Windows' mouse_event (the
            entry its own mouse driver uses, so it works with any mouse or none); click(), drag()
  peek(), poke()   memory by linear address, as Windows' system VM has it
  windows(), controls()   the windows Windows has, and what is in one (a dialog's buttons and fields), with
            their titles, classes and places: asked of USER, not read off the picture
  wait_for()   a trigger set in the device: it watches for a window, then a control in it, and tells by
            itself when they are there (or the time is up), so that nothing is asked meanwhile

The registers-and-memory way reads a plain VGA only: text modes, the 16-colour planar modes and 320x200 in
256 colours. That is all a DOS box needs; look() also falls back on it for Windows' own screen when the
device can't give the GDI picture.
"""

from __future__ import annotations

import asyncio
import random
import time
import re
import struct
import zlib
from dataclasses import dataclass, field

from . import protocol
from .protocol import Op


class WindowsError(RuntimeError):
    pass


@dataclass
class Mode:
    """What the VGA's registers say is on the screen."""
    kind: str                   # "text", "planar" (16 colours or fewer), "packed" (256 colours, 320 wide), "other";
                                # "windows": not from the registers, the picture GDI gave
    width: int = 0              # pixels, or columns in a text mode
    height: int = 0             # pixels, or rows
    pitch: int = 0              # bytes from one line to the next, as WIN_VMEM reads them
    base: int = 0               # offset from A0000 of the first byte shown
    planes: int = 4
    cursor: tuple = (0, 0)      # text: column, row
    why: str = ""               # "other": what is unusual about it
    regs: dict = field(default_factory=dict)


def mode(regs: dict) -> Mode:
    seq, gc, crtc = regs["seq"], regs["gc"], regs["crtc"]
    hde = crtc[1] + 1                                              # characters across
    vde = (crtc[0x12] | ((crtc[7] & 0x02) << 7) | ((crtc[7] & 0x40) << 3)) + 1
    repeat = (crtc[9] & 0x1F) + 1
    start = (crtc[0x0C] << 8) | crtc[0x0D]
    window = (gc[6] >> 2) & 3                                      # where the CPU sees the memory
    origin = (0, 0, 0x10000, 0x18000)[window]
    if not gc[6] & 1:                                              # alphanumeric
        rows = vde // repeat
        if not (hde in (40, 80, 132) and 10 <= rows <= 60):
            return Mode("other", why=f"a text mode of {hde} x {rows}", regs=regs)
        cur = ((crtc[0x0E] << 8) | crtc[0x0F]) - start
        return Mode("text", hde, rows, hde * 2, origin + start * 2,
                    cursor=(cur % hde, cur // hde) if 0 <= cur < hde * rows else (0, 0), regs=regs)
    if crtc[9] & 0x80:                                             # every line drawn twice
        repeat *= 2
    height = vde // repeat
    if seq[4] & 0x08:                                              # chain 4: one byte a pixel
        width = hde * 4
        if width != 320 or height > 240:
            return Mode("other", why=f"256 colours at {hde * 8} x {height}: the driver's own mode", regs=regs)
        return Mode("packed", width, height, crtc[0x13] * 8, origin + start * 4, regs=regs)
    if gc[5] & 0x60:
        return Mode("other", why="a CGA-style or 256-colour graphics mode without chain 4", regs=regs)
    width = hde * 8
    pitch = crtc[0x13] * 2
    if seq[1] & 0x08:                                              # dot clock halved: 320 wide
        width //= 2
    if pitch * 8 < width or not (200 <= height <= 768 and 320 <= width <= 1280):
        return Mode("other", why=f"a graphics mode of {width} x {height}, {pitch} bytes a line", regs=regs)
    if origin + start + pitch * height > protocol.VGA_BYTES or start + pitch * height > 0x10000:
        return Mode("other", why=f"{width} x {height} in 16 colours: more than the display's window shows at once",
                    regs=regs)
    return Mode("planar", width, height, pitch, origin + start, planes=4, regs=regs)


def palette(regs: dict, dac: bytes) -> list:
    """The 16 colours of a planar mode, as (r, g, b)."""
    ac = regs["ac"]
    out = []
    for i in range(16):
        if ac[0x10] & 0x80:
            n = (ac[i] & 0x0F) | ((ac[0x14] & 0x0F) << 4)
        else:
            n = (ac[i] & 0x3F) | ((ac[0x14] & 0x0C) << 4)
        out.append(rgb(dac, n))
    return out


def rgb(dac: bytes, n: int) -> tuple:
    return tuple((v & 0x3F) << 2 | (v & 0x3F) >> 4 for v in dac[n * 3:n * 3 + 3])


def planar_rgb(m: Mode, planes: list, pal: list) -> bytes:
    """Rows of r, g, b from the four planes of a 16-colour mode."""
    table = bytes(v for c in pal for v in c)
    out = bytearray(m.width * m.height * 3)
    spread = [int("".join(f"000{b}" for b in f"{v:08b}"), 2) for v in range(256)]   # bit n -> bit 4n
    o = 0
    for y in range(m.height):
        row = y * m.pitch
        for x in range(0, m.width, 8):
            i = row + (x >> 3)
            v = spread[planes[0][i]] | spread[planes[1][i]] << 1 | spread[planes[2][i]] << 2 | spread[planes[3][i]] << 3
            for k in range(28, 28 - 4 * min(8, m.width - x), -4):
                c = ((v >> k) & 15) * 3
                out[o:o + 3] = table[c:c + 3]
                o += 3
    return bytes(out)


def packed_rgb(m: Mode, mem: bytes, dac: bytes) -> bytes:
    out = bytearray()
    for y in range(m.height):
        for n in mem[y * m.pitch:y * m.pitch + m.width]:
            out += bytes(rgb(dac, n))
    return bytes(out)


def png(width: int, height: int, rows: bytes) -> bytes:
    raw = b"".join(b"\0" + rows[y * width * 3:(y + 1) * width * 3] for y in range(height))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def text_rows(m: Mode, mem: bytes) -> list:
    rows = []
    for y in range(m.height):
        cells = mem[y * m.pitch:y * m.pitch + m.width * 2:2]
        rows.append(bytes(c or 0x20 for c in cells).decode("cp437").rstrip())
    return rows


def scancodes(strokes) -> list:
    """Strokes (screens/strokes.py) as set-1 scan codes, one bytes object a stroke: its keys go down in order
    and come up in reverse."""
    return [b"".join(key_code(k, False) for k in st) + b"".join(key_code(k, True) for k in reversed(st))
            for st in strokes]


_SHIFTS = (b"\x2a", b"\x36")


def requests(keys, batch: int) -> list:
    """Key presses (scancodes()'s) as what goes into each request: [(scan codes, how many presses they end)].
    A combination ({Ctrl+Esc}) goes one key at a time: Windows looks whether Ctrl is down when it handles Esc, and
    when all of it came at once Ctrl is up again by then (Windows 95's Start menu didn't open)."""
    out, part = [], []
    for k in keys:
        codes = re.findall(rb"\xe0?[^\xe0]", bytes(k), re.S)
        if len(codes) <= 2 or (len(codes) == 4 and codes[0] in _SHIFTS):     # a key, or a capital
            part.append(k)
            if len(part) == batch:
                out.append((b"".join(part), len(part)))
                part = []
            continue
        if part:
            out.append((b"".join(part), len(part)))
            part = []
        out += [(c, 0) for c in codes[:-1]] + [(codes[-1], 1)]
    if part:
        out.append((b"".join(part), len(part)))
    return out


def key_code(key: str, up: bool) -> bytes:
    from .screens.box86 import SCAN                 # set 1; +0x100 marks an E0 key
    if key not in SCAN:
        raise WindowsError(f"no key {key!r}")
    c = SCAN[key]
    return (b"\xe0" if c & 0x100 else b"") + bytes([(c & 0x7F) | (0x80 if up else 0)])


BUTTONS = {"left": (protocol.ME_LEFT_DOWN, protocol.ME_LEFT_UP),
           "right": (protocol.ME_RIGHT_DOWN, protocol.ME_RIGHT_UP),
           "middle": (protocol.ME_MIDDLE_DOWN, protocol.ME_MIDDLE_UP)}


def place(x: int, y: int, width: int, height: int) -> tuple:
    """A pixel as mouse_event wants a place: 0..65535 across and down the screen, aimed at the pixel's middle."""
    if not (0 <= x < width and 0 <= y < height):
        raise WindowsError(f"({x}, {y}) is off the screen, which is {width} x {height}")
    return min(65535, ((2 * x + 1) * 65536) // (2 * width)), min(65535, ((2 * y + 1) * 65536) // (2 * height))


def dib_rgb(st: dict, data: bytes, colours: list) -> bytes:
    """Rows of r, g, b, top row first, from a picture as GDI gives it: bottom row first, each row padded to
    st["pitch"] bytes, a byte a pixel into `colours` (8 bits) or blue, green, red (24 bits)."""
    w, h, pitch, bits = st["width"], st["height"], st["pitch"], st["bits"]
    if bits == 8:
        table = [bytes([n]) * 3 for n in range(256)]
        for n, c in enumerate(colours[:256]):
            table[n] = bytes(c)
        if pitch < w:
            raise WindowsError(f"a picture {w} wide in rows of {pitch} bytes")
    elif bits == 24:
        if pitch < w * 3:
            raise WindowsError(f"a picture {w} wide in rows of {pitch} bytes")
    else:
        raise WindowsError(f"a picture of {bits} bits a pixel")
    if len(data) < pitch * h:
        raise WindowsError("the picture came back short")
    out = bytearray()
    for y in range(h - 1, -1, -1):
        row = data[y * pitch:y * pitch + (w if bits == 8 else w * 3)]
        if bits == 8:
            out += b"".join(map(table.__getitem__, row))
        else:
            px = bytearray(row)
            px[0::3], px[2::3] = row[2::3], row[0::3]
            out += px
    return bytes(out)


class Windows:
    """Talks to the device over a ConnectionManager (cm.request)."""

    def __init__(self, cm):
        self.cm = cm
        self.packed: bool | None = None         # can the device pack display memory? asked once
        self.size: tuple | None = None          # Windows' screen in pixels, from the last picture's state
        self.held: frozenset = frozenset()      # mouse buttons this has down
        self._ui_lock = asyncio.Lock()          # the device keeps one list of windows at a time
        self._wait_lock = asyncio.Lock()        # and one trigger

    async def info(self) -> dict:
        _, p = await self.cm.request(Op.WIN_INFO)
        return protocol.unpack_win_info(p)

    async def type(self, keys, delay_ms: float = 30.0, batch: int = 4, timeout: float = 20.0) -> int:
        """Scan codes (set 1, makes and breaks) into the VM with the keyboard: `keys` is one bytes object a
        key press, as scancodes() gives them. A few go at a time with a pause after, because a DOS box takes
        them into the BIOS's 15-key buffer and loses what doesn't fit. Returns how many scan codes went."""
        keys = [keys] if isinstance(keys, (bytes, bytearray)) else list(keys)
        total, parts = 0, requests(keys, batch)
        for i, (part, ends) in enumerate(parts):
            sent, idle = 0, 0.0
            while sent < len(part):
                _, p = await self.cm.request(Op.WIN_KEYS, protocol.pack_win_keys(part[sent:sent + 32]))
                n = protocol.unpack_win_keys(p)
                sent += n
                if n:
                    idle = 0.0
                    continue
                await asyncio.sleep(0.05)
                idle += 0.05
                if idle > timeout:
                    raise WindowsError(f"Windows stopped taking keys after {total + sent} scan codes")
            total += sent
            if delay_ms > 0 and ends and i + 1 < len(parts):
                await asyncio.sleep(delay_ms * ends / 1000.0)
        return total

    # ---- the mouse: Windows' mouse_event ----
    async def _event(self, flags: int, x: int = 0, y: int = 0) -> None:
        try:
            _, p = await self.cm.request(Op.WIN_MOUSE, protocol.pack_win_mouse(flags, x, y))
            protocol.unpack_win_mouse(p)
        except protocol.DosError as exc:
            raise WindowsError(f"Windows didn't take the mouse ({exc}): the device found no mouse_event to "
                               "call (is Windows itself on the screen, not a DOS box?)") from exc

    async def screen_size(self) -> tuple:
        """Windows' screen in pixels: from the last picture, or asked for (a picture is taken if there is none)."""
        if self.size is None:
            try:
                st = await self.grab_state()
                if st["state"] != protocol.GRAB_READY:
                    st = await self.snapshot()
            except (protocol.DosError, protocol.ProtocolError) as exc:
                raise WindowsError(f"the device can't say how big Windows' screen is ({exc}), so the mouse can't "
                                   "be put on a pixel; it can still go by a distance") from exc
            self.size = (st["width"], st["height"])
        return self.size

    async def move_to(self, x: int, y: int) -> None:
        w, h = await self.screen_size()
        await self._event(protocol.ME_MOVE | protocol.ME_ABSOLUTE, *place(x, y, w, h))

    async def move_by(self, dx: int, dy: int) -> None:
        """By a distance in the mouse's own counts, y downwards. Windows speeds up big steps as it does a real
        mouse's, so it goes in small ones; a place (move_to) is exact."""
        while dx or dy:
            sx, sy = max(-3, min(3, dx)), max(-3, min(3, dy))
            await self._event(protocol.ME_MOVE, sx, sy)
            dx -= sx
            dy -= sy

    async def button(self, name: str, down: bool) -> None:
        if name not in BUTTONS:
            raise WindowsError(f"no mouse button {name!r}")
        await self._event(BUTTONS[name][0 if down else 1])
        self.held = self.held | {name} if down else self.held - {name}

    async def mouse(self, x: int | None = None, y: int | None = None, dx: int = 0, dy: int = 0, buttons=()) -> None:
        """Move to a pixel (x, y) or by (dx, dy), then have exactly these buttons down."""
        for b in buttons:
            if b not in BUTTONS:
                raise WindowsError(f"no mouse button {b!r}")
        if x is not None:
            await self.move_to(x, y)
        elif dx or dy:
            await self.move_by(dx, dy)
        now = frozenset(buttons)
        for b in sorted(self.held - now):
            await self.button(b, False)
        for b in sorted(now - self.held):
            await self.button(b, True)

    async def click(self, x: int | None = None, y: int | None = None, button: str = "left", double: bool = False) -> None:
        """Click where the pointer is, or at a pixel. The two clicks of a double click go quickly enough for
        Windows' double-click time."""
        if x is not None:
            await self.move_to(x, y)
            await asyncio.sleep(0.05)
        for n in range(2 if double else 1):
            if n:
                await asyncio.sleep(0.08)
            await self.button(button, True)
            await asyncio.sleep(0.05)
            await self.button(button, False)

    async def drag(self, x0: int, y0: int, x1: int, y1: int, button: str = "left", steps: int = 8) -> None:
        """Press at one pixel, go to another in a few steps (Windows wants to see the mouse move), let go."""
        await self.move_to(x0, y0)
        await asyncio.sleep(0.05)
        await self.button(button, True)
        try:
            for i in range(1, max(1, steps) + 1):
                await asyncio.sleep(0.03)
                await self.move_to(x0 + (x1 - x0) * i // steps, y0 + (y1 - y0) * i // steps)
            await asyncio.sleep(0.05)
        finally:
            await self.button(button, False)

    # ---- memory by linear address ----
    async def peek(self, addr: int, length: int) -> bytes:
        out = bytearray()
        while len(out) < length:
            n = min(protocol.WIN_VMEM_MAX, length - len(out))
            _, p = await self.cm.request(Op.WIN_PEEK, protocol.pack_win_peek(addr + len(out), n))
            got = protocol.unpack_win_peek(p)
            if not got:
                raise WindowsError(f"no memory came back from {addr + len(out):#x}")
            out += got[:n]
        return bytes(out)

    async def mem_find(self, pattern, kind: str = "text", start: int = 0, length: int = 0, ignore_case: bool = False,
                       wide: bool = False, dotall: bool = False, max_matches: int = 64, timeout_s: float = 60.0,
                       progress=None, every_view: bool = False, whose: int = 8) -> dict:
        """Search memory on the machine (the device does it; memfind.py says what can be looked for). `length` 0:
        to the end of the address space. -> {"matches": [{address, length, before, bytes, owner?}], "stopped":
        "done" | "enough" | "time", "state": {...}, "seconds"}."""
        from . import memfind
        spec = memfind.make_spec(pattern, kind, ignore_case, wide, dotall)
        return await memfind.find_on_machine(self.cm, spec, start, length, max_matches, timeout_s, progress=progress,
                                             every_view=every_view, whose=whose)

    async def poke(self, addr: int, data: bytes) -> int:
        chunk = min(getattr(self.cm, "chunk_max", None) or protocol.DEFAULT_CHUNK_MAX, protocol.WIN_VMEM_MAX)
        for off in range(0, len(data), chunk):
            _, p = await self.cm.request(Op.WIN_POKE, protocol.pack_win_poke(addr + off, data[off:off + chunk]))
            protocol.unpack_win_poke(p)
        return len(data)

    # ---- Windows' windows ----
    async def _list(self, what: int, hwnd: int = 0, timeout: float = 15.0) -> list:
        async with self._ui_lock:
            waited = 0.0
            while True:                                          # (busy: it is in the middle of one)
                _, p = await self.cm.request(Op.WIN_UI, protocol.pack_win_ui_make(what, hwnd))
                if p and p[0] == protocol.Status.BUSY and waited < timeout:
                    await asyncio.sleep(0.1)
                    waited += 0.1
                    continue
                try:
                    protocol.unpack_win_ui_make(p)
                except protocol.DosError as exc:
                    raise WindowsError(f"the device can't list Windows' windows ({exc})") from exc
                break
            step = 0.02
            while True:
                _, p = await self.cm.request(Op.WIN_UI, protocol.pack_win_ui_state())
                st = protocol.unpack_win_ui_state(p)
                if st["state"] == protocol.GRAB_READY:
                    break
                if st["state"] == protocol.GRAB_FAILED:
                    raise WindowsError("Windows' windows can't be listed: " + {
                        1: "there is no moment at which Windows lets itself be asked",
                        2: "this Windows hasn't the calls for it", 3: "no memory for it",
                        4: "no memory for it"}.get(st["err"], f"reason {st['err']}"))
                if waited >= timeout:
                    raise WindowsError(f"Windows hasn't listed its windows after {timeout:.0f} seconds: the program "
                                       "in front isn't taking its messages (busy, or hung)")
                await asyncio.sleep(step)
                waited += step
                step = min(0.3, step * 1.5)
            data = bytearray()
            while len(data) < st["bytes"]:
                _, p = await self.cm.request(Op.WIN_UI, protocol.pack_win_ui_read(
                    len(data), min(protocol.WIN_UI_PIECE, st["bytes"] - len(data))))
                got = protocol.unpack_win_ui_read(p)
                if not got:
                    raise WindowsError("the list of windows stopped short")
                data += got
            return protocol.parse_win_ui(bytes(data))

    async def windows(self) -> list:
        """Windows' top-level windows, the one in front first: dicts with hwnd, title, cls, visible, active,
        x, y, w, h (screen pixels), and enabled, parent (its owner, 0 if none). Dialogs are among them."""
        return await self._list(protocol.UI_TOP)

    async def controls(self, hwnd: int, fields: bool = True) -> list:
        """Every window inside window `hwnd` (a dialog's buttons, fields, lists; and what is inside those),
        each before what it holds: dicts with hwnd, id, title (its text), cls, visible, enabled, x, y, w, h
        (screen pixels), parent. A control that shows only on another page of the dialog is not visible.

        A text field's title is what is typed in it, a combo box's what it shows, a list box's the chosen
        line: the device asks those controls themselves, which waits for the program that owns them.
        `fields=False` asks nothing of the program (captions only): for a program that may have hung."""
        return await self._list(protocol.UI_INSIDE if fields else protocol.UI_CAPTIONS, hwnd)

    async def net_status(self) -> dict:
        """How the network link through Windows' own TCP/IP stands (protocol.unpack_win_net)."""
        _, p = await self.cm.request(Op.WIN_NET, protocol.pack_win_net_state())
        return protocol.unpack_win_net(p)

    async def net_start(self, port: int = 0, host: str = "", pairing: str = "", listen: bool = False,
                        wait_s: float = 0.0) -> dict:
        """Have COMRADE's device open a network link through Windows' TCP/IP: listen on `port`, or connect to
        host:port (with a pairing code for a gateway). For a COMRADE loaded without /win; it lasts until
        net_stop() or until Windows ends, and the link this request came over stays as it is. With `wait_s`
        the state is asked again until the link listens, is connected, or cannot be had."""
        _, p = await self.cm.request(Op.WIN_NET, protocol.pack_win_net_start(port, host, pairing, listen))
        st = protocol.unpack_win_net(p)
        if st["code"]:
            raise WindowsError(st["refused"])
        t0 = time.monotonic()
        while wait_s and st["state_code"] in (1, 5) and time.monotonic() - t0 < wait_s:
            await asyncio.sleep(0.5)
            st = await self.net_status()
        return st

    async def net_stop(self, wait_s: float = 5.0) -> dict:
        """End the link through Windows' TCP/IP: its sockets are closed and Windows Sockets let go of."""
        _, p = await self.cm.request(Op.WIN_NET, protocol.pack_win_net_stop())
        st = protocol.unpack_win_net(p)
        if st["code"]:
            raise WindowsError(st["refused"])
        t0 = time.monotonic()
        while st["state_code"] not in (0, 8) and time.monotonic() - t0 < wait_s:
            await asyncio.sleep(0.3)
            st = await self.net_status()
        return st

    # ---- watches: triggers that act in the device by themselves (WIN_WATCH, doc/TRIGGERS.md) ----
    async def watch_steps(self, steps) -> list:
        """What a watch does when it fires, as the device takes it (8 bytes a step). A step is a dict:
          {"do": "wait", "ms": 30}
          {"do": "move", "x": 200, "y": 200}                         the pointer to a pixel
          {"do": "click", "x": 200, "y": 200, "button": "left", "double": false, "hold_ms": 20}   (x, y optional)
          {"do": "button", "button": "left", "down": true}
          {"do": "keys", "keys": "{Enter}"}                          keys_send's notation: text, {F1}, {Alt+F}
          {"do": "key", "key": "Left", "down": true}                 one key held or let go
          {"do": "disarm", "trigger": 3}                             a number, "self" (no more firings) or "others"
        A click is three or four of the device's steps, a key press one, a combination several."""
        from .screens import strokes
        out = []
        for i, st in enumerate(steps, 1):
            do = st.get("do")
            try:
                if do == "wait":
                    out.append(protocol.watch_step_wait(int(st.get("ms", 0))))
                elif do in ("move", "click"):
                    if st.get("x") is not None:
                        w, h = await self.screen_size()
                        out.append(protocol.watch_step_mouse(protocol.ME_MOVE | protocol.ME_ABSOLUTE,
                                                             *place(int(st["x"]), int(st["y"]), w, h)))
                    elif do == "move":
                        raise WindowsError("move needs x and y")
                    if do == "click":
                        b = st.get("button", "left")
                        if b not in BUTTONS:
                            raise WindowsError(f"no mouse button {b!r}")
                        for n in range(2 if st.get("double") else 1):
                            if n:
                                out.append(protocol.watch_step_wait(60))
                            out.append(protocol.watch_step_mouse(BUTTONS[b][0]))
                            if int(st.get("hold_ms", 20)) > 0:
                                out.append(protocol.watch_step_wait(int(st.get("hold_ms", 20))))
                            out.append(protocol.watch_step_mouse(BUTTONS[b][1]))
                elif do == "button":
                    b = st.get("button", "left")
                    if b not in BUTTONS:
                        raise WindowsError(f"no mouse button {b!r}")
                    out.append(protocol.watch_step_mouse(BUTTONS[b][0 if st.get("down", True) else 1]))
                elif do == "keys":
                    parts = requests(scancodes(strokes.parse(str(st.get("keys", "")))), 1)
                    for j, (codes, ends) in enumerate(parts):
                        for k in range(0, len(codes), 6):
                            out.append(protocol.watch_step_keys(codes[k:k + 6]))
                        if not ends and j + 1 < len(parts):     # inside a combination: Windows has to see Ctrl down
                            out.append(protocol.watch_step_wait(15))
                elif do == "key":
                    out.append(protocol.watch_step_keys(key_code(str(st.get("key", "")), not st.get("down", True))))
                elif do == "disarm":
                    t = st.get("trigger", "self")
                    out.append(protocol.watch_step_disarm(0 if t == "self" else 0xFF if t == "others" else int(t)))
                else:
                    raise WindowsError(f"no such step {do!r} (wait, move, click, button, keys, key, disarm)")
            except (KeyError, ValueError, TypeError) as exc:
                raise WindowsError(f"step {i}: {exc}") from exc
            except WindowsError as exc:
                raise WindowsError(f"step {i}: {exc}") from exc
        if len(out) > protocol.WATCH_STEPS:
            raise WindowsError(f"these steps come to {len(out)} of the device's, and a watch holds "
                               f"{protocol.WATCH_STEPS}: a click is 3 or 4 of them, a key press 1")
        return out

    async def triggers_arm(self, number: int, kind: str, cond: dict, steps=(), repeat: bool = False,
                           poll_ms: int = 0, limit_s: float = 600.0, gap_ms: int = 0, times: int = 0) -> dict:
        """Arm watch `number` (1 to 8; one that was there is replaced). kind and cond: protocol.pack_win_watch_arm.
        steps: what it does by itself when it fires (watch_steps). repeat: again after each firing, `times` at
        most, `gap_ms` apart. limit_s: put away after that long whatever happened (0: never)."""
        low = await self.watch_steps(steps)
        req = protocol.pack_win_watch_arm(number, kind, cond, low, repeat, poll_ms, int(limit_s * 1000), gap_ms, times)
        waited, lost = 0.0, 0
        while True:
            try:
                try:
                    op, p = await self.cm.request(Op.WIN_WATCH, req, timeout=4.0)
                except (TimeoutError, asyncio.TimeoutError):            # the request was lost on the way (a long
                    lost += 1                                           # one, on a serial line, while the machine
                    if lost > 2:                                        # is busy): arming again does no harm
                        raise
                    continue
                if op == Op.ERROR:
                    raise protocol.DosError(p[0] if p else 0)
            except protocol.DosError as exc:
                raise WindowsError(f"this COMRADE has no watches ({exc}): its COMRADE.EXE may be older, or Windows "
                                   "isn't running with its device") from exc
            if p and p[0] == protocol.Status.BUSY and waited < 5.0:     # a look at the screen is under way
                nap = 0.02 + 0.06 * random.random()                     # (not in step with the looks)
                await asyncio.sleep(nap)
                waited += nap
                continue
            protocol.unpack_win_watch(p)
            return {"trigger": number, "steps": len(low)}

    async def triggers_list(self) -> dict:
        _, p = await self.cm.request(Op.WIN_WATCH, protocol.pack_win_watch_list())
        return protocol.unpack_win_watch_list(p)

    async def triggers_disarm(self, number: int = 0) -> None:
        """Put watch `number` away, or all of them (0)."""
        _, p = await self.cm.request(Op.WIN_WATCH, protocol.pack_win_watch_off(number))
        protocol.unpack_win_watch(p)

    async def triggers_silence(self, seconds: int) -> None:
        """Have the device put every watch away by itself when no request has come from here for `seconds`
        (0: never, which is how it starts)."""
        _, p = await self.cm.request(Op.WIN_WATCH, protocol.pack_win_watch_silence(seconds))
        protocol.unpack_win_watch(p)

    def _kept(self) -> list:
        if not hasattr(self.cm, "watch_events"):
            self.cm.watch_events = []
        return self.cm.watch_events

    def _sort_events(self) -> None:
        """Take what the machine said unasked off the queue: the watches' events are kept, the rest forgotten."""
        q, others = getattr(self.cm, "events", None), []
        while q is not None and not q.empty():
            op, payload = q.get_nowait()
            ev = protocol.unpack_win_event(payload) if op == Op.WIN_EVENT else {}
            if ev.get("kind") == "watch":
                self._kept().append(ev)
            else:
                others.append((op, payload))
        if getattr(self.cm, "win_waiting", False):              # a wait_for() is out for its trigger's event
            for it in others:
                q.put_nowait(it)
        del self._kept()[:-200]

    async def trigger_events(self, wait_s: float = 0.0) -> list:
        """The watches' events since the last call, oldest first; if there are none, wait up to wait_s for one."""
        loop = asyncio.get_event_loop()
        end = loop.time() + max(0.0, wait_s)
        while True:
            self._sort_events()
            kept = self._kept()
            if kept or loop.time() >= end:
                out = list(kept)
                kept.clear()
                return out
            await asyncio.sleep(0.05)

    async def trigger_state(self) -> dict:
        _, p = await self.cm.request(Op.WIN_TRIG, protocol.pack_win_trig_state())
        return protocol.unpack_win_trig_state(p)

    async def disarm(self) -> None:
        _, p = await self.cm.request(Op.WIN_TRIG, protocol.pack_win_trig_off())
        protocol.unpack_win_trig(p)

    async def wait_for(self, stages, timeout_s: float) -> dict:
        """Wait until the stages are met, in order, or `timeout_s` has passed. A stage is a dict:
          {"kind": "window", "text": ..., "cls": ...}       a top-level window that shows, with `text` in its
                                                             title (and `cls` in its class, if given)
          {"kind": "window_gone", "text": ..., "cls": ...}  no such window any more
          {"kind": "control", "text": ..., "cls": ...}      a control that shows, with `text` in its text, in
                                                             the window the last "window" stage found
        Letters match in either case. Returns {"result": "fired" or "timeout", "stage": stages met, "hwnd":
        the window found (0: none), "title": its title, "control": the control found (0: none), "ms": how
        long it took, "how": "event", "state" or "polled"}.

        The device does the watching (a trigger): nothing is asked of the machine until it says, by itself,
        that the trigger fired. If no word comes, its state is asked for now and then; a device that has no
        triggers, or lost this one (Windows restarted), is made up for by listing the windows from here."""
        stages = [dict(s) for s in stages]
        protocol.pack_win_trig_arm(stages, 0)                       # (says what is wrong with them)
        async with self._wait_lock:
            self._sort_events()                                 # (a watch's events are kept for trigger_events)
            armed, waited = False, 0.0
            while True:
                try:
                    _, p = await self.cm.request(Op.WIN_TRIG, protocol.pack_win_trig_arm(stages, int(timeout_s * 1000)))
                except protocol.DosError:
                    break                                       # an agent without triggers
                if p and p[0] == protocol.Status.BUSY and waited < 3.0:
                    await asyncio.sleep(0.1)
                    waited += 0.1
                    continue
                armed = bool(p) and p[0] == protocol.Status.OK
                break
            if not armed:
                return await self._wait_polled(stages, timeout_s)
            t0 = asyncio.get_event_loop().time()
            self.cm.win_waiting = True
            try:
                return await self._wait_armed(stages, timeout_s, t0)
            except asyncio.CancelledError:
                try:
                    await asyncio.shield(self.disarm())
                except Exception:                              # noqa: BLE001 -- the wait is over either way
                    pass
                raise
            finally:
                self.cm.win_waiting = False

    @staticmethod
    def _told(d: dict, how: str) -> dict:
        return {"result": d["result"], "stage": d["stage"], "hwnd": d["hwnd"], "title": d["title"],
                "control": d.get("control", 0), "ms": d.get("ms", 0), "how": how}

    async def _wait_armed(self, stages, timeout_s: float, t0: float) -> dict:
        loop = asyncio.get_event_loop()
        check = 2.0                                             # until the state is asked for, should no word come
        while True:
            ev = None
            if hasattr(self.cm, "next_event"):
                try:
                    op, payload = await self.cm.next_event(check)
                    if op == Op.WIN_EVENT:
                        ev = protocol.unpack_win_event(payload)
                except TimeoutError:
                    pass
            else:
                await asyncio.sleep(min(check, 0.2))
            if ev is not None:
                if ev.get("kind") == "trigger":
                    return self._told(ev, "event")
                if ev.get("kind") == "watch":
                    self._kept().append(ev)
                continue
            try:
                st = await self.trigger_state()
            except (protocol.DosError, protocol.ProtocolError):
                st = {"state": protocol.TRIG_NONE}
            if st["state"] in (protocol.TRIG_FIRED, protocol.TRIG_TIMEOUT):
                st["result"] = "fired" if st["state"] == protocol.TRIG_FIRED else "timeout"
                return self._told(st, "state")
            left = timeout_s - (loop.time() - t0)
            if st["state"] != protocol.TRIG_ARMED:              # it is gone (Windows left and came back?)
                return await self._wait_polled(stages, max(0.0, left))
            if left < -5.0:                                     # armed long past its time: don't trust it
                return await self._wait_polled(stages, 0.0)
            check = 5.0

    async def _wait_polled(self, stages, timeout_s: float) -> dict:
        """wait_for() without the device's trigger: the windows are listed again and again."""
        loop = asyncio.get_event_loop()
        t0 = loop.time()
        met, found, ctl = 0, None, 0

        def has(w, st):
            return (w["visible"] and (st.get("text") or "").lower() in w["title"].lower()
                    and (st.get("cls") or "").lower() in w["cls"].lower())

        while True:
            while met < len(stages):
                st = stages[met]
                if st["kind"] == "control":
                    if found is None:
                        break
                    hit = next((c for c in await self.controls(found["hwnd"]) if has(c, st)), None)
                    if hit is None:
                        break
                    ctl = hit["hwnd"]
                else:
                    hit = next((w for w in await self.windows() if has(w, st)), None)
                    if (hit is None) == (st["kind"] == "window"):
                        break
                    if st["kind"] == "window":
                        found, ctl = hit, 0
                met += 1
            ms = int((loop.time() - t0) * 1000)
            told = {"stage": met, "hwnd": found["hwnd"] if found else 0, "title": found["title"] if found else "",
                    "control": ctl, "ms": ms}
            if met == len(stages):
                return self._told(dict(told, result="fired"), "polled")
            if loop.time() - t0 >= timeout_s:
                return self._told(dict(told, result="timeout"), "polled")
            await asyncio.sleep(0.3)

    # ---- the screen through GDI ----
    async def grab_state(self) -> dict:
        _, p = await self.cm.request(Op.WIN_GRAB, protocol.pack_win_grab_state())
        return protocol.unpack_win_grab_state(p)

    async def snapshot(self, timeout: float = 20.0) -> dict:
        """Have Windows copy its screen and wait until it has (it does so when the program in front next
        takes its messages, so a busy or hung program makes it wait). Returns the picture's state."""
        _, p = await self.cm.request(Op.WIN_GRAB, protocol.pack_win_grab_take())
        protocol.unpack_win_grab_take(p)
        waited, step = 0.0, 0.05
        while True:
            st = await self.grab_state()
            if st["state"] == protocol.GRAB_READY:
                self.size = (st["width"], st["height"])
                return st
            if st["state"] == protocol.GRAB_FAILED:
                raise WindowsError("Windows couldn't copy its screen (out of memory for the picture?)")
            if waited >= timeout:
                raise WindowsError(f"Windows hasn't copied its screen after {timeout:.0f} seconds: the program in "
                                   "front isn't taking its messages (busy, or hung)")
            await asyncio.sleep(step)
            waited += step
            step = min(0.5, step * 1.5)

    async def picture(self, timeout: float = 20.0) -> dict:
        """Windows' screen now: {"width", "height", "bits", "png"}."""
        st = await self.snapshot(timeout)
        colours = []
        if st["bits"] == 8:
            _, p = await self.cm.request(Op.WIN_GRAB, protocol.pack_win_grab_colours())
            colours = protocol.unpack_win_grab_colours(p)
        total = st["pitch"] * st["height"]
        data = bytearray()
        while len(data) < total:
            _, p = await self.cm.request(Op.WIN_GRAB, protocol.pack_win_grab_rows(len(data), min(0xFFFF, total - len(data))))
            data += protocol.unpack_win_grab_rows(p)
        rows = dib_rgb(st, bytes(data[:total]), colours)
        return {"width": st["width"], "height": st["height"], "bits": st["bits"], "png": png(st["width"], st["height"], rows)}

    async def registers(self) -> dict:
        _, p = await self.cm.request(Op.WIN_VGA)
        return protocol.unpack_win_vga(p)

    async def memory(self, offset: int, length: int, plane: int | None) -> bytes:
        """`length` bytes of display memory from `offset` (from A0000), of one plane or as it reads. Packed on
        the way where the device can: a screen is mostly runs of one byte, and the serial line is slow."""
        if self.packed is None:
            self.packed = (await self.info())["packed"]
        out = bytearray()
        while len(out) < length:
            if self.packed:
                _, p = await self.cm.request(Op.WIN_VMEM, protocol.pack_win_vmem_packed(
                    offset + len(out), min(0xFFFF, length - len(out)), plane))
                out += protocol.unpack_win_vmem_packed(p)
                continue
            n = min(protocol.WIN_VMEM_MAX, length - len(out))
            _, p = await self.cm.request(Op.WIN_VMEM, protocol.pack_win_vmem(offset + len(out), n, plane))
            got = protocol.unpack_win_vmem(p)
            if len(got) != n:
                raise WindowsError("the display's memory came back short")
            out += got
        return bytes(out[:length])

    async def look(self) -> dict:
        """{"mode": Mode, "lines": [...]} for a text screen, {"mode": Mode, "png": bytes} for a picture.

        Windows' own screen is the picture GDI copies. The display's registers say when it isn't Windows on
        the monitor: a text mode, or a DOS box with the keyboard in one of DOS's graphics modes (under 480
        lines) - those are read from the display itself. Raises WindowsError when neither way can read it."""
        m = None
        try:
            m = mode(await self.registers())
        except (protocol.DosError, protocol.ProtocolError):
            pass                                                    # the device can't see the display's registers
        if m is not None and m.kind == "text":
            return {"mode": m, "lines": text_rows(m, await self.memory(m.base, m.pitch * m.height, None))}
        dos_box = False
        if m is not None and m.kind in ("planar", "packed") and m.height < 480:
            i = await self.info()
            dos_box = i["keyboard_vm"] != i["system_vm"]
        if not dos_box:
            try:
                pic = await self.picture()
                return {"mode": Mode("windows", pic["width"], pic["height"], why=f"{pic['bits']} bits a pixel"),
                        "png": pic["png"]}
            except (WindowsError, protocol.DosError, protocol.ProtocolError) as exc:
                if m is None or m.kind == "other":
                    raise WindowsError(f"Windows' screen couldn't be copied ({exc})"
                                       + (f", and the display is in {m.why}, which can't be read directly" if m else "")
                                       ) from exc
        _, p = await self.cm.request(Op.WIN_DAC)
        dac = protocol.unpack_win_dac(p)
        if m.kind == "packed":
            rows = packed_rgb(m, await self.memory(m.base, m.pitch * m.height, None), dac)
        else:
            planes = [await self.memory(m.base, m.pitch * m.height, n) for n in range(4)]
            rows = planar_rgb(m, planes, palette(m.regs, dac))
        return {"mode": m, "png": png(m.width, m.height, rows)}
