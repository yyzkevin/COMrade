"""
windows.py - Windows' screen, keyboard and mouse through COMRADE's device there (src/vxd/comvxd.asm).

While Windows runs in 386 enhanced mode (Windows 3.1, Windows 95) the resident agent keeps its link, and the
device it had Windows load answers the WIN_* requests from inside Windows. This module is the bridge's half:

  look()    what the monitor shows now: a text screen as its rows, a graphics screen as a picture, read from
            the display's own registers and memory (so it is Windows, or a DOS box that fills the screen)
  type()    scan codes into the VM that has the keyboard
  mouse()   a PS/2 mouse's packets, which Windows' own mouse driver takes as the mouse moving

The display is read as a plain VGA: text modes, the 16-colour planar modes (640x480, and 800x600 where a
driver sets it up the standard way) and 320x200 in 256 colours. A driver that runs the card in a mode of its
own (256 colours and up at 640x480 or more) can't be read this way; look() says so.
"""

from __future__ import annotations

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
    kind: str                   # "text", "planar" (16 colours or fewer), "packed" (256 colours, 320 wide), "other"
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


def key_code(key: str, up: bool) -> bytes:
    from .screens.box86 import SCAN                 # set 1; +0x100 marks an E0 key
    if key not in SCAN:
        raise WindowsError(f"no key {key!r}")
    c = SCAN[key]
    return (b"\xe0" if c & 0x100 else b"") + bytes([(c & 0x7F) | (0x80 if up else 0)])


def mouse_packets(dx: int, dy: int, buttons=()) -> bytes:
    """PS/2 mouse packets for a move of (dx, dy) pixels' worth (y down), ending with these buttons held.
    Windows adds its own acceleration to big steps, so a long way is gone in several small ones."""
    b = 0x08 | (1 if "left" in buttons else 0) | (2 if "right" in buttons else 0) | (4 if "middle" in buttons else 0)
    out = bytearray()
    dy = -dy                                                        # the mouse counts y upwards
    while True:
        sx = max(-255, min(255, dx))
        sy = max(-255, min(255, dy))
        out += bytes([b | (0x10 if sx < 0 else 0) | (0x20 if sy < 0 else 0), sx & 0xFF, sy & 0xFF])
        dx -= sx
        dy -= sy
        if not dx and not dy:
            return bytes(out)


class Windows:
    """Talks to the device over a ConnectionManager (cm.request)."""

    def __init__(self, cm):
        self.cm = cm
        self.packed: bool | None = None         # can the device pack display memory? asked once

    async def info(self) -> dict:
        _, p = await self.cm.request(Op.WIN_INFO)
        return protocol.unpack_win_info(p)

    async def type(self, keys, delay_ms: float = 30.0, batch: int = 4, timeout: float = 20.0) -> int:
        """Scan codes (set 1, makes and breaks) into the VM with the keyboard: `keys` is one bytes object a
        key press, as scancodes() gives them. A few go at a time with a pause after, because a DOS box takes
        them into the BIOS's 15-key buffer and loses what doesn't fit. Returns how many scan codes went."""
        import asyncio
        keys = [keys] if isinstance(keys, (bytes, bytearray)) else list(keys)
        total = 0
        for i in range(0, len(keys), batch):
            part = b"".join(keys[i:i + batch])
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
            if delay_ms > 0 and i + batch < len(keys):
                await asyncio.sleep(delay_ms * len(keys[i:i + batch]) / 1000.0)
        return total

    async def mouse(self, dx: int = 0, dy: int = 0, buttons=()) -> None:
        import asyncio
        data = mouse_packets(dx, dy, buttons)
        sent, idle = 0, 0.0
        while sent < len(data):
            part = data[sent:sent + 30]
            _, p = await self.cm.request(Op.WIN_MOUSE, protocol.pack_win_mouse(part))
            n = protocol.unpack_win_mouse(p)
            sent += n
            if n == len(part):
                idle = 0.0
                continue
            await asyncio.sleep(0.05)
            idle += 0.05
            if idle > 10:
                raise WindowsError("the mouse bytes aren't being taken (is a PS/2 mouse driver loaded in Windows?)")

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
        Raises WindowsError when the display is in a mode this can't read."""
        m = mode(await self.registers())
        if m.kind == "other":
            raise WindowsError(f"the display is in {m.why}; it can only be read in text, 16-colour VGA "
                               "and 320x200 modes (Windows' plain VGA driver)")
        if m.kind == "text":
            return {"mode": m, "lines": text_rows(m, await self.memory(m.base, m.pitch * m.height, None))}
        _, p = await self.cm.request(Op.WIN_DAC)
        dac = protocol.unpack_win_dac(p)
        if m.kind == "packed":
            rows = packed_rgb(m, await self.memory(m.base, m.pitch * m.height, None), dac)
        else:
            planes = [await self.memory(m.base, m.pitch * m.height, n) for n in range(4)]
            rows = planar_rgb(m, planes, palette(m.regs, dac))
        return {"mode": m, "png": png(m.width, m.height, rows)}
