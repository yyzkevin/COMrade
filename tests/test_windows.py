"""Windows through COMRADE's device: the codec, reading the display, and the screen the bridge makes of it."""

import asyncio
import struct

import pytest
import pytest_asyncio

from comrade import protocol, server, windows
from comrade.protocol import Op, Status
from comrade.screens import strokes
from comrade.screens.base import ScreenError
from comrade.screens.winagent import WinAgent
from mock_dos import MockDos

# The registers of the modes Windows and DOS leave a VGA in.
MODE12 = {"misc": 0xE3, "seq": bytes([3, 1, 0x0F, 0, 6]), "gc": bytes([0, 0, 0, 0, 0, 0, 5, 0x0F, 0xFF]),
          "crtc": bytes.fromhex("5f4f508254800b3e0040000000000000ea8cdf2800e704e3ff"),
          "ac": bytes.fromhex("000102030405140738393a3b3c3d3e3f01000f0000")}
MODE3 = {"misc": 0x67, "seq": bytes([3, 0, 3, 0, 2]), "gc": bytes([0, 0, 0, 0, 0, 0x10, 0x0E, 0, 0xFF]),
         "crtc": bytes.fromhex("5f4f50825581bf1f004f0d0e00000052" "9c8e8f281f96b9a3ff"), "ac": bytes(21)}
MODE13 = {"misc": 0x63, "seq": bytes([3, 1, 0x0F, 0, 0x0E]), "gc": bytes([0, 0, 0, 0, 0, 0x40, 5, 0x0F, 0xFF]),
          "crtc": bytes.fromhex("5f4f508254801fbf004100000000000" "09c8e8f284096b9a3ff"), "ac": bytes(21)}
SVGA = dict(MODE13, crtc=bytes.fromhex("5f4f508254800b3e0040000000000000ea8cdf5000e704e3ff"))     # 640x480, 256 colours


def pack_rle(src: bytes, room: int) -> tuple[int, bytes]:
    """The device's packer (comvxd.asm, rle_pack), to feed the bridge what the device would."""
    out, i, n = bytearray(), 0, len(src)
    while i < n and room - len(out) >= 2:
        r = 1
        while i + r < n and r < 129 and src[i + r] == src[i]:
            r += 1
        if r >= 3:
            out += bytes([r + 0x7E, src[i]])
            i += r
            continue
        ctl, m = len(out), 0
        out.append(0)
        while m < 128 and i + m < n and room - len(out) > 0:
            if m and i + m + 2 < n and src[i + m] == src[i + m + 1] == src[i + m + 2]:
                break
            out.append(src[i + m])
            m += 1
        out[ctl] = m - 1
        i += m
    return i, bytes(out)


class Screen:
    """Windows' screen as GDI hands it over: pixels[y][x] is a colour number (8 bits) or (r, g, b) (24 bits)."""

    def __init__(self, width, height, bits, colours=()):
        self.width, self.height, self.bits, self.colours = width, height, bits, list(colours)
        self.pixels = [[0 if bits == 8 else (0, 0, 0)] * width for _ in range(height)]

    def dib(self):
        pitch = (self.width * self.bits // 8 + 3) & ~3
        rows = bytearray()
        for row in reversed(self.pixels):                           # bottom row first
            raw = bytes(row) if self.bits == 8 else b"".join(bytes([b, g, r]) for r, g, b in row)
            rows += raw.ljust(pitch, b"\xEE")                       # padding is not picture
        return self.width, self.height, self.bits, pitch, self.colours, bytes(rows)


class Device:
    """The agent with COMRADE's device under it, as far as the bridge can tell: answers request()."""

    def __init__(self, regs, planes=None, mem=None, packed=True, dac=None, screen=None, kbvm=1):
        self.regs, self.planes, self.mem, self.packed = regs, planes, mem, packed
        self.dac = dac or bytes(768)
        self.keys = bytearray()
        self.mouse: list[tuple] = []            # (flags, x, y) as mouse_event got them
        self.screen = screen                    # Windows' screen for GDI: a Screen, or None (a device that can't)
        self.kbvm = kbvm                        # the VM with the keyboard; 1 is the system VM
        self.shot = None                        # the picture taken: state, colours, rows
        self.polls = 0                          # state requests answered "coming" before it is ready
        self.ram = {}                           # linear address -> byte
        self.taken = 1 << 30                    # scan codes taken per request
        self.asked: list[int] = []

    async def request(self, op, payload=b"", timeout=None):
        self.asked.append(op)
        if op == Op.WIN_INFO:
            return Op.WIN_INFO_OK, struct.pack("<BBHIIIBB", 0, 1, 0x030A, 1, 1, self.kbvm, 1 | (4 if self.packed else 0), 0)
        if op == Op.WIN_VGA:
            r = self.regs
            return Op.WIN_VGA_OK, bytes([0, r["misc"]]) + r["seq"] + r["gc"] + r["crtc"] + r["ac"]
        if op == Op.WIN_DAC:
            return Op.WIN_DAC_OK, b"\0" + self.dac
        if op == Op.WIN_VMEM:
            off, n, plane = struct.unpack_from("<IHB", payload)
            src = (self.mem if plane == 0xFF else self.planes[plane])[off:off + n]
            if len(payload) > 7 and payload[7]:
                assert self.packed
                taken, data = pack_rle(src[:8192], 4289)
                return Op.WIN_VMEM_OK, b"\0" + struct.pack("<H", taken) + data
            return Op.WIN_VMEM_OK, b"\0" + src
        if op == Op.WIN_KEYS:
            n = min(struct.unpack_from("<H", payload)[0], self.taken)
            self.keys += payload[2:2 + n]
            return Op.WIN_KEYS_OK, b"\0" + struct.pack("<H", n)
        if op == Op.WIN_MOUSE:
            assert len(payload) == 6
            self.mouse.append(struct.unpack("<HHH", payload))
            return Op.WIN_MOUSE_OK, b"\0"
        if op == Op.WIN_GRAB and self.screen is not None:
            sub = payload[0]
            if sub == 0:
                self.shot, self.waits = self.screen.dib(), self.polls
                return Op.WIN_GRAB_OK, b"\0"
            if sub == 1:
                if self.shot is None:
                    return Op.WIN_GRAB_OK, b"\0" + struct.pack("<BHHBHH", 0, 0, 0, 0, 0, 0)
                if self.waits:
                    self.waits -= 1
                    return Op.WIN_GRAB_OK, b"\0" + struct.pack("<BHHBHH", 1, 0, 0, 0, 0, 0)
                w, h, bits, pitch, colours, _ = self.shot
                return Op.WIN_GRAB_OK, b"\0" + struct.pack("<BHHBHH", 2, w, h, bits, pitch, len(colours))
            if sub == 2:
                return Op.WIN_GRAB_OK, b"\0" + b"".join(bytes([b, g, r, 0]) for r, g, b in self.shot[4])
            if sub == 3:
                off, n = struct.unpack_from("<IH", payload, 1)
                taken, data = pack_rle(self.shot[5][off:off + n][:8192], 4289)
                return Op.WIN_GRAB_OK, b"\0" + struct.pack("<H", taken) + data
        if op == Op.WIN_PEEK:
            addr, n = struct.unpack_from("<IH", payload)
            if any(a not in self.ram for a in range(addr, addr + n)):
                return Op.WIN_PEEK_OK, bytes([Status.OTHER])
            return Op.WIN_PEEK_OK, b"\0" + bytes(self.ram[a] for a in range(addr, addr + n))
        if op == Op.WIN_POKE:
            addr = struct.unpack_from("<I", payload)[0]
            self.ram.update((addr + i, v) for i, v in enumerate(payload[4:]))
            return Op.WIN_POKE_OK, b"\0"
        return Op.ERROR, bytes([Status.BAD_ARGS, 0, 0])


def test_hello_says_how_windows_stands():
    base = protocol.pack_hello(80, 25, 1024, "COMRADE/x")
    assert "windows" not in protocol.unpack_hello(base + bytes(11))                 # an older agent
    h = protocol.unpack_hello(base + bytes(11) + bytes([2]) + struct.pack("<H", 0x030A))
    assert h["windows"] == {"mode": "enhanced", "device": True, "version": "3.10"}
    h = protocol.unpack_hello(base + bytes(11) + bytes([1, 0, 0]))
    assert h["windows"] == {"mode": "standard", "device": False, "version": None}


def test_modes():
    m = windows.mode(MODE12)
    assert (m.kind, m.width, m.height, m.pitch, m.base) == ("planar", 640, 480, 80, 0)
    m = windows.mode(MODE3)
    assert (m.kind, m.width, m.height, m.pitch, m.base, m.cursor) == ("text", 80, 25, 160, 0x18000, (2, 1))
    m = windows.mode(MODE13)
    assert (m.kind, m.width, m.height, m.pitch) == ("packed", 320, 200, 320)
    m = windows.mode(SVGA)
    assert m.kind == "other" and "256 colours" in m.why


def test_packed_memory_round_trip():
    src = bytes(100) + bytes(range(50)) + b"\xff" * 300 + b"ab" * 40 + b"\x07" * 2
    taken, data = pack_rle(src, 4289)
    assert taken == len(src) and len(data) < len(src) / 2
    assert protocol.unpack_win_vmem_packed(b"\0" + struct.pack("<H", taken) + data) == src
    with pytest.raises(protocol.ProtocolError):
        protocol.unpack_win_vmem_packed(b"\0" + struct.pack("<H", taken + 1) + data)
    with pytest.raises(protocol.DosError):
        protocol.unpack_win_vmem_packed(bytes([Status.OTHER]))


def test_a_pixel_as_mouse_event_wants_it():
    # Windows turns a place back into a pixel as place * size / 65536: every pixel has to come back as itself
    for size in (640, 800, 1024, 1280, 480, 600, 768):
        for px in (0, 1, size // 2, size - 2, size - 1):
            assert windows.place(px, 0, size, 480)[0] * size // 65536 == px
    assert windows.place(0, 0, 640, 480) == (51, 68)
    with pytest.raises(windows.WindowsError, match="off the screen"):
        windows.place(640, 0, 640, 480)
    assert protocol.pack_win_mouse(protocol.ME_MOVE, -3, 2) == bytes([1, 0, 0xFD, 0xFF, 2, 0])


def test_grab_codec():
    st = protocol.unpack_win_grab_state(b"\0" + struct.pack("<BHHBHH", 2, 800, 600, 8, 800, 256))
    assert st == {"state": 2, "width": 800, "height": 600, "bits": 8, "pitch": 800, "colours": 256}
    assert protocol.unpack_win_grab_colours(bytes([0, 1, 2, 3, 0, 4, 5, 6, 0])) == [(3, 2, 1), (6, 5, 4)]
    assert protocol.pack_win_grab_rows(0x12345, 4096) == bytes([3, 0x45, 0x23, 1, 0, 0, 0x10])
    assert protocol.pack_win_peek(0x80001000, 16) == bytes([0, 0x10, 0, 0x80, 16, 0])
    with pytest.raises(protocol.DosError):
        protocol.unpack_win_grab_state(bytes([Status.OTHER]))
    with pytest.raises(protocol.DosError):
        protocol.unpack_win_peek(bytes([Status.OTHER]))


def test_strokes_as_scan_codes():
    codes = windows.scancodes(strokes.parse("{Alt+F}a{Up}"))
    assert codes == [bytes([0x38, 0x21, 0xA1, 0xB8]), bytes([0x1E, 0x9E]), bytes([0xE0, 0x48, 0xE0, 0xC8])]
    with pytest.raises(windows.WindowsError):
        windows.key_code("pause", False)


def _png_pixels(png: bytes):
    from PIL import Image
    import io
    return Image.open(io.BytesIO(png)).convert("RGB")


@pytest.mark.parametrize("packed", [True, False])
async def test_look_at_a_picture(packed):
    pytest.importorskip("PIL")
    # one white pixel at (9, 2), a row of colour 5 at y=479, the rest black
    planes = [bytearray(80 * 480) for _ in range(4)]
    for p in planes:
        p[2 * 80 + 1] = 0x40
    for x in range(80):
        planes[0][479 * 80 + x] = planes[2][479 * 80 + x] = 0xFF
    dac = bytearray(768)
    dac[0x3F * 3:0x3F * 3 + 3] = b"\x3f\x3f\x3f"          # colour 15 -> DAC 3F: white
    dac[5 * 3:5 * 3 + 3] = b"\x2a\x00\x2a"                # colour 5 -> DAC 5: magenta
    d = Device(MODE12, planes=[bytes(p) for p in planes], packed=packed, dac=bytes(dac))
    r = await windows.Windows(d).look()
    assert r["mode"].kind == "planar"
    img = _png_pixels(r["png"])
    assert img.size == (640, 480)
    assert img.getpixel((9, 2)) == (255, 255, 255) and img.getpixel((8, 2)) == (0, 0, 0)
    assert img.getpixel((300, 479)) == (170, 0, 170)
    assert d.asked.count(Op.WIN_VMEM) == (4 * 5 if packed else 4 * 10)     # 38400 bytes a plane: 8192 or 4096 a request


async def test_look_at_text():
    row = lambda s: b"".join(bytes([c, 7]) for c in s.ljust(80).encode("cp437"))      # noqa: E731
    mem = bytes(0x18000) + row("C:\\WINDOWS>dir") + row("") * 23 + row("  last line")
    r = await windows.Windows(Device(MODE3, mem=mem)).look()
    assert r["lines"][0] == "C:\\WINDOWS>dir" and r["lines"][24] == "  last line" and len(r["lines"]) == 25


async def test_look_says_what_it_cannot_read():
    # a device that can't give GDI's picture, and a display in a mode of the driver's own
    with pytest.raises(windows.WindowsError, match="256 colours"):
        await windows.Windows(Device(SVGA)).look()


@pytest.mark.parametrize("bits", [8, 24])
async def test_look_at_windows_through_gdi(bits):
    pytest.importorskip("PIL")
    # 803 wide: rows are padded to four bytes, and the padding must not show
    scr = Screen(803, 600, bits, [(0, 0, 0), (255, 255, 255), (0, 128, 128)] + [(9, 9, 9)] * 253 if bits == 8 else ())
    teal, white = (2, 1) if bits == 8 else ((0, 128, 128), (255, 255, 255))
    scr.pixels[0] = [teal] * 803                                    # the top row
    scr.pixels[599][802] = white                                    # the last pixel
    scr.pixels[300][10] = white
    d = Device(SVGA, screen=scr)
    d.polls = 3                                                     # Windows takes a moment to copy it
    w = windows.Windows(d)
    r = await w.look()
    assert r["mode"].kind == "windows" and (r["mode"].width, r["mode"].height) == (803, 600)
    img = _png_pixels(r["png"])
    assert img.size == (803, 600)
    assert img.getpixel((0, 0)) == (0, 128, 128) and img.getpixel((802, 0)) == (0, 128, 128)
    assert img.getpixel((802, 599)) == (255, 255, 255) and img.getpixel((801, 599)) == (0, 0, 0)
    assert img.getpixel((10, 300)) == (255, 255, 255) and img.getpixel((10, 299)) == (0, 0, 0)
    assert w.size == (803, 600)
    assert Op.WIN_VMEM not in d.asked                               # not the display's memory


async def test_a_dos_box_on_the_screen_is_read_from_the_display():
    pytest.importorskip("PIL")
    scr = Screen(640, 480, 8, [(1, 2, 3)] * 256)
    # 320x200 with the keyboard in another VM: a DOS program's graphics, not Windows' picture
    d = Device(MODE13, mem=bytes(64000), screen=scr, kbvm=2)
    r = await windows.Windows(d).look()
    assert r["mode"].kind == "packed" and Op.WIN_GRAB not in d.asked
    # text is text whoever has the keyboard
    t = Device(MODE3, mem=bytes(0x18000) + b"A\x07" * 2000, screen=scr)
    assert (await windows.Windows(t).look())["lines"][0] == "A" * 80 and Op.WIN_GRAB not in t.asked
    # 640x480 with the keyboard in a DOS box: a DOS box in a window, so Windows' picture
    v = Device(MODE12, planes=[bytes(80 * 480)] * 4, screen=scr, kbvm=2)
    assert (await windows.Windows(v).look())["mode"].kind == "windows"


async def test_the_picture_that_does_not_come():
    d = Device(MODE12, planes=[bytes(80 * 480)] * 4, screen=Screen(640, 480, 8))
    d.polls = 1 << 30
    with pytest.raises(windows.WindowsError, match="messages"):
        await windows.Windows(d).snapshot(timeout=0.3)
    # look() then reads the display itself, as it can here
    w = windows.Windows(d)
    w.snapshot = lambda timeout=20.0: windows.Windows.snapshot(w, 0.2)
    assert (await w.look())["mode"].kind == "planar"


async def test_the_mouse_through_mouse_event():
    d = Device(SVGA, screen=Screen(800, 600, 8))
    w = windows.Windows(d)
    M, A = protocol.ME_MOVE, protocol.ME_ABSOLUTE
    await w.move_to(400, 300)                                       # the size is asked for: a picture is taken
    assert d.mouse == [(M | A, *windows.place(400, 300, 800, 600))] and d.asked.count(Op.WIN_GRAB) >= 2
    d.mouse.clear()
    await w.click(10, 20, "right", double=True)
    assert d.mouse == [(M | A, *windows.place(10, 20, 800, 600)), (8, 0, 0), (16, 0, 0), (8, 0, 0), (16, 0, 0)]
    d.mouse.clear()
    await w.move_by(-7, 2)                                          # small steps: Windows speeds up big ones
    assert d.mouse == [(M, 0xFFFD, 2), (M, 0xFFFD, 0), (M, 0xFFFF, 0)]
    d.mouse.clear()
    await w.drag(0, 0, 80, 40, steps=4)
    assert d.mouse[1] == (2, 0, 0) and d.mouse[-1] == (4, 0, 0) and len(d.mouse) == 7
    assert d.mouse[-2] == (M | A, *windows.place(80, 40, 800, 600))
    d.mouse.clear()
    await w.mouse(buttons=("left", "middle"))                       # exactly these down...
    await w.mouse(buttons=("middle",))                              # ...then only this one
    await w.mouse()
    assert d.mouse == [(2, 0, 0), (0x20, 0, 0), (4, 0, 0), (0x40, 0, 0)]
    with pytest.raises(windows.WindowsError, match="off the screen"):
        await w.move_to(800, 0)


async def test_memory_by_linear_address():
    d = Device(MODE12)
    w = windows.Windows(d)
    data = bytes(range(256)) * 40                                   # more than one request's worth
    assert await w.poke(0x80010000, data) == len(data)
    assert await w.peek(0x80010000, len(data)) == data
    assert d.asked.count(Op.WIN_PEEK) == 3
    with pytest.raises(protocol.DosError):
        await w.peek(0x400000, 4)                                   # nothing there


async def test_typing_goes_in_small_parts_and_waits_for_room():
    d = Device(MODE12)
    d.taken = 3                                         # Windows takes three scan codes a request
    keys = windows.scancodes(strokes.text("hello"))
    assert await windows.Windows(d).type(keys, delay_ms=0) == 10
    assert bytes(d.keys) == b"".join(keys)


async def test_the_screen_channel_made_of_it():
    """The driver is called from a worker thread and talks to the device on the loop, as the bridge has it."""
    pytest.importorskip("PIL")
    d = Device(MODE12, planes=[bytes(80 * 480)] * 4)
    drv = WinAgent(d, asyncio.get_running_loop())
    assert await asyncio.to_thread(drv.text) is None
    assert (await asyncio.to_thread(drv.grab))[:8] == b"\x89PNG\r\n\x1a\n"
    await asyncio.to_thread(drv.keys, strokes.parse("{Alt+F}"))
    assert bytes(d.keys) == bytes([0x38, 0x21, 0xA1, 0xB8])
    await asyncio.to_thread(drv.key, "shift", True)
    assert d.keys[-1] == 0x2A
    await asyncio.to_thread(drv.mouse, None, None, 2, 0, ("left",))
    assert d.mouse == [(1, 2, 0), (2, 0, 0)]
    with pytest.raises(ScreenError, match="mouse"):                 # this device can't say how big the screen is
        await asyncio.to_thread(drv.mouse, 10, 10)

    g = Device(SVGA, screen=Screen(640, 480, 24))
    drv = WinAgent(g, asyncio.get_running_loop())
    assert {"mouse", "mouse-relative", "picture"} <= drv.can
    assert (await asyncio.to_thread(drv.grab))[:8] == b"\x89PNG\r\n\x1a\n"
    await asyncio.to_thread(drv.click, 320, 240, "left", True)
    assert g.mouse == [(0x8001, *windows.place(320, 240, 640, 480)), (2, 0, 0), (4, 0, 0), (2, 0, 0), (4, 0, 0)]

    t = WinAgent(Device(MODE3, mem=bytes(0x18000) + b"A\x07" * 2000), asyncio.get_running_loop())
    assert (await asyncio.to_thread(t.text))[0] == "A" * 80
    with pytest.raises(ScreenError, match="text"):
        await asyncio.to_thread(t.grab)


# ---- Windows' windows, the trigger, the event --------------------------------------------

def ui_record(hwnd, title, cls, x=0, y=0, w=10, h=10, flags=3, parent=0, cid=0):
    t, c = title.encode("cp1252"), cls.encode("cp1252")
    return struct.pack("<HHHBhhhhB", hwnd, parent, cid, flags, x, y, w, h, len(t)) + t + bytes([len(c)]) + c


class UiDevice:
    """The device's windows and trigger, as the bridge sees them. `tops` and `inside` are lists of
    ui_record() arguments; a trigger that is set fires by an event if `say` is given (a coroutine function
    that sends one), stays armed if `silent`, and is unknown to an older device (`old`)."""

    def __init__(self, tops=(), inside=None, old=False, say=None, silent=False, polls=0):
        self.tops, self.inside, self.old, self.say, self.silent = list(tops), dict(inside or {}), old, say, silent
        self.polls, self.waits, self.data, self.busy = polls, 0, b"", 0
        self.trig = {"state": 0, "stage": 0, "n": 0, "hwnd": 0, "ctl": 0, "ms": 0, "title": b""}
        self.asked: list = []
        self.armed: list = []

    async def request(self, op, payload=b"", timeout=None):
        self.asked.append((op, payload[:1]))
        if op == Op.WIN_UI:
            sub = payload[0]
            if sub == 0:
                if self.busy:
                    self.busy -= 1
                    return Op.WIN_UI_OK, bytes([Status.BUSY])
                what, hwnd = payload[1], struct.unpack_from("<H", payload, 2)[0]
                rows = self.tops if what == 0 else self.inside.get(hwnd, [])
                self.data, self.count, self.waits = b"".join(ui_record(*r) for r in rows), len(rows), self.polls
                return Op.WIN_UI_OK, b"\0"
            if sub == 1:
                if self.waits:
                    self.waits -= 1
                    return Op.WIN_UI_OK, b"\0" + struct.pack("<BBHIHB", 1, 0, 0, 0, 0, 0)
                return Op.WIN_UI_OK, b"\0" + struct.pack("<BBHIHB", 2, 0, self.count, len(self.data), 0, 0)
            off, n = struct.unpack_from("<IH", payload, 1)
            part = self.data[off:off + min(n, 50)]                  # small pieces: the bridge has to ask on
            return Op.WIN_UI_OK, b"\0" + struct.pack("<H", len(part)) + part
        if op == Op.WIN_TRIG and not self.old:
            sub = payload[0]
            if sub == 0:
                self.armed.append(payload)
                self.trig = {"state": 1, "stage": 0, "n": payload[5], "hwnd": 0, "ctl": 0, "ms": 0, "title": b""}
                if self.say:
                    asyncio.get_event_loop().create_task(self.say(self))
                return Op.WIN_TRIG_OK, b"\0"
            if sub == 1:
                t = self.trig
                return Op.WIN_TRIG_OK, b"\0" + struct.pack("<BBBHHIBBB", t["state"], t["stage"], t["n"], t["hwnd"],
                                                             t["ctl"], t["ms"], 0, 0, len(t["title"])) + t["title"]
            self.trig["state"] = 0
            return Op.WIN_TRIG_OK, b"\0"
        return Op.ERROR, bytes([Status.BAD_ARGS, 0, 0])


def test_the_trigger_and_window_codec():
    recs = ui_record(0x15D0, "Open", "#32770", 64, 57, 472, 247, 7) + ui_record(0x17FC, "Notepad - (Untitled)", "Notepad", -4, -4, 648, 488, 1)
    a, b = protocol.parse_win_ui(recs)
    assert a == {"hwnd": 0x15D0, "parent": 0, "id": 0, "title": "Open", "cls": "#32770", "visible": True,
                 "enabled": True, "active": True, "x": 64, "y": 57, "w": 472, "h": 247}
    assert (b["x"], b["y"], b["enabled"], b["active"]) == (-4, -4, False, False)
    with pytest.raises(protocol.ProtocolError):
        protocol.parse_win_ui(recs[:-3])
    arm = protocol.pack_win_trig_arm([{"kind": "window", "text": "Open", "cls": "#32770"}, {"kind": "control", "text": "Cancel"}], 20000)
    assert arm == b"\x00" + struct.pack("<IB", 20000, 2) + b"\x01\x04Open\x06#32770" + b"\x03\x06Cancel\x00"
    for bad in ([], [{"kind": "x", "text": ""}], [{"kind": "window", "text": "a" * 65}], [{"kind": "window"}] * 9):
        with pytest.raises(ValueError):
            protocol.pack_win_trig_arm(bad, 1)
    ev = protocol.unpack_win_event(bytes([1, 1, 2, 2]) + struct.pack("<HHI", 0x15D0, 0x1C4C, 587) + b"\x04Open")
    assert ev == {"kind": "trigger", "result": "fired", "stage": 2, "stages": 2, "hwnd": 0x15D0, "control": 0x1C4C,
                  "ms": 587, "title": "Open"}
    assert protocol.unpack_win_event(bytes([1, 2, 0, 1]) + bytes(9))["result"] == "timeout"
    assert protocol.unpack_win_event(b"\x07abc")["kind"] == "unknown"
    assert protocol.unpack_win_info(struct.pack("<BBHIIIBB", 0, 1, 0x0400, 1, 1, 1, 0x1D, 0) + bytes(4))["windows_list"]


async def test_windows_and_controls_are_listed():
    d = UiDevice(tops=[(0x10, "Open", "#32770", 64, 57, 472, 247, 7), (0x20, "Program Manager", "Progman")],
                 inside={0x10: [(0x11, "OK", "Button", 433, 91, 88, 23, 3, 0x10, 1),
                                (0x12, "&Help", "Button", 433, 156, 88, 23, 0, 0x10, 1038)]}, polls=2)
    d.busy = 1                                                      # in the middle of another list: asked again
    w = windows.Windows(d)
    tops = await w.windows()
    assert [(x["hwnd"], x["title"], x["cls"], x["active"]) for x in tops] == [(0x10, "Open", "#32770", True), (0x20, "Program Manager", "Progman", False)]
    assert d.asked.count((Op.WIN_UI, b"\x02")) >= 2                 # it came in pieces
    inside = await w.controls(0x10)
    assert [(c["id"], c["title"], c["visible"], c["enabled"], c["parent"]) for c in inside] == [(1, "OK", True, True, 0x10), (1038, "&Help", False, False, 0x10)]
    assert await w.controls(0x99) == []
    with pytest.raises(windows.WindowsError, match="can't list"):
        await windows.Windows(Device(MODE12)).windows()             # a device without it


async def test_wait_for_is_told_by_the_device():
    """The trigger fires in the device, which says so unasked (reqId 0): nothing is asked meanwhile."""
    dos = MockDos(machine="BOX")

    async def say(dev):
        await asyncio.sleep(0.05)
        dev.trig.update(state=2, stage=2, hwnd=0x15D0, ctl=0x1C4C, ms=587, title=b"Open")
        await dos._send(Op.WIN_EVENT, 0, bytes([1, 1, 2, 2]) + struct.pack("<HHI", 0x15D0, 0x1C4C, 587) + b"\x04Open")

    dos.windows = dev = UiDevice(say=say)
    await dos.start_server()
    from comrade.connection import ConnectionManager
    cm = ConnectionManager(op_timeout=5)
    await cm.start(dos.open_stream)
    try:
        await asyncio.wait_for(cm.connected.wait(), 5)
        await dos._send(Op.WIN_EVENT, 0, bytes([1, 2, 0, 1]) + bytes(9))      # an old one, from a wait given up
        await asyncio.sleep(0.05)
        w = windows.Windows(cm)
        r = await w.wait_for([{"kind": "window", "text": "open"}, {"kind": "control", "text": "Cancel"}], 20)
        assert r == {"result": "fired", "stage": 2, "hwnd": 0x15D0, "title": "Open", "control": 0x1C4C, "ms": 587, "how": "event"}
        assert dev.armed[0][1:5] == struct.pack("<I", 20000) and (Op.WIN_TRIG, b"\x01") not in dev.asked
        assert cm.hello and cm.hellos >= 1                          # HELLO still goes where it went
    finally:
        await cm.stop()
        await dos.close()


async def test_wait_for_without_a_word_from_the_device():
    # The event is lost: the trigger's state, asked for after a while, tells.
    d = UiDevice(silent=True)
    w = windows.Windows(d)
    d.trig = {"state": 2, "stage": 1, "n": 1, "hwnd": 7, "ctl": 0, "ms": 40, "title": b"Setup"}
    real = d.request

    async def keep(op, payload=b"", timeout=None):                  # arming must not wipe what the test set
        if op == Op.WIN_TRIG and payload[0] == 0:
            return Op.WIN_TRIG_OK, b"\0"
        return await real(op, payload, timeout)
    d.request = keep
    r = await w.wait_for([{"kind": "window", "text": "Setup"}], 5)
    assert (r["result"], r["hwnd"], r["title"], r["how"]) == ("fired", 7, "Setup", "state")

    # A device with no triggers: the bridge lists the windows itself, stage after stage.
    d = UiDevice(tops=[(0x20, "Program Manager", "Progman")], inside={0x30: [(0x31, "Cancel", "Button", 0, 0, 5, 5, 3, 0x30, 2)]}, old=True)
    w = windows.Windows(d)

    async def later():
        await asyncio.sleep(0.4)
        d.tops.insert(0, (0x30, "Open", "#32770"))
    asyncio.get_event_loop().create_task(later())
    r = await w.wait_for([{"kind": "window", "text": "OPEN", "cls": "#32770"}, {"kind": "control", "text": "cancel"}], 5)
    assert (r["result"], r["stage"], r["hwnd"], r["title"], r["control"], r["how"]) == ("fired", 2, 0x30, "Open", 0x31, "polled")
    r = await w.wait_for([{"kind": "window_gone", "text": "Program"}], 0.5)
    assert (r["result"], r["stage"], r["how"]) == ("timeout", 0, "polled")
    r = await w.wait_for([{"kind": "window_gone", "text": "No such"}], 0.5)
    assert r["result"] == "fired"

    # The device forgot the trigger (Windows left and came back): the same.
    d = UiDevice(tops=[(0x30, "Open", "#32770")], silent=True)
    w = windows.Windows(d)

    async def forget():
        await asyncio.sleep(0.1)
        d.trig["state"] = 0
    asyncio.get_event_loop().create_task(forget())
    r = await w.wait_for([{"kind": "window", "text": "Open"}], 5)
    assert (r["result"], r["how"]) == ("fired", "polled")


# ---- the tools, on a machine whose agent says Windows is there ---------------------------

@pytest_asyncio.fixture
async def bridge():
    server.MACHINES.clear()
    server.CONFIG["no_default"] = True
    async with server._lifespan(server.mcp):
        yield server
    server.CONFIG.pop("no_default", None)


async def test_the_tools_go_through_the_device_while_windows_runs(bridge):
    pytest.importorskip("PIL")
    dos = MockDos(machine="BOX")
    await dos.start_server()
    try:
        await server.machine_add(name="box", endpoint=f"tcp:{dos.host}:{dos.port}")
        for _ in range(100):
            if (await server.dos_status(machine="box")).get("connected"):
                break
            await asyncio.sleep(0.05)
        # DOS: the agent's own screen and keyboard, and no picture to be had.
        st = await server.dos_status()
        assert st["channels"] == ["network"]
        assert (await server.keys_send(keys="ver"))["method"] == "bios"
        with pytest.raises(RuntimeError, match="screen_attach"):
            await server.screenshot()

        # Windows starts: its picture, its keyboard and its mouse, through the device.
        dev = dos.windows = Device(MODE12, planes=[bytes(80 * 480)] * 4, screen=Screen(640, 480, 8, [(0, 0, 0)] * 256))
        st = await server.dos_status()
        assert st["channels"] == ["network", "screen"] and st["dos"]["windows"]["device"]
        assert (await server.screenshot())[0].type == "image"
        assert (await server.keys_send(keys="{Alt+F}"))["method"] == "screen"
        assert bytes(dev.keys) == bytes([0x38, 0x21, 0xA1, 0xB8]) and len(dos.injected) == 3
        await server.mouse_move(x=3, y=0, relative=True)
        assert dev.mouse == [(1, 3, 0)]
        await server.mouse_move(x=4, y=0)
        assert dev.mouse[-1] == (0x8001, *windows.place(4, 0, 640, 480))
        await server.mouse_click(x=100, y=50)
        assert dev.mouse[-3:] == [(0x8001, *windows.place(100, 50, 640, 480)), (2, 0, 0), (4, 0, 0)]
        # memory above the first megabyte: Windows', through the device
        await server.mem_write(address="80001000", data="c0ffee")
        assert (await server.mem_read(address=0x80001000, length=3))["data"] == "c0ffee"
        with pytest.raises(RuntimeError, match="386 enhanced"):
            await server.mem_read(address=0x200000, length=4)
        with pytest.raises(RuntimeError, match="graphics"):
            await server.screen_read()
        out = await server.screen_step(keys="{Esc}", still=0.3)
        assert out[1].type == "image" and dev.keys[-2:] == bytes([0x01, 0x81])

        # A DOS box fills the screen: its text.
        dev.regs, dev.mem = MODE3, bytes(0x18000) + b"".join(bytes([c, 7]) for c in b"C:\\WINDOWS>".ljust(2000))
        assert (await server.screen_read())["text"].startswith("C:\\WINDOWS>")

        # Windows ends: the agent's own again.
        dos.windows = None
        assert (await server.keys_send(keys="x"))["method"] == "bios"
        assert (await server.dos_status())["channels"] == ["network"]
    finally:
        await dos.close()


def test_preferred_channel_falls_back():
    """Two channels: the picture comes from the machine's own; keys and the mouse go through the one inside Windows while
    it works, and a failure there sends the call, and the next ones for a while, to the machine's own."""
    import asyncio
    from comrade.screens import look
    from comrade.screens.base import Screen, ScreenError
    from comrade.screens.winagent import NoAnswer

    class Fake(Screen):
        def __init__(self, name, fail=None, can=("picture", "keys")):
            self.name, self.fail, self.can, self.calls = name, fail, frozenset(can), 0
        def open(self): pass
        def close(self): pass
        def _do(self):
            self.calls += 1
            if self.fail:
                raise self.fail
            return self.name
        def grab(self): return self._do()
        def keys(self, strokes): return self._do()

    async def go():
        inside, outside = Fake("inside"), Fake("outside", can=("picture", "keys", "hold"))
        ch = look.Preferred(look.Channel(inside, "windows"), look.Channel(outside, "86box"))
        assert await ch.call("grab") == "outside" and inside.calls == 0
        assert await ch.call("keys", []) == "inside"
        assert await ch.can() == frozenset({"picture", "keys", "hold"})
        assert ch.status()["using"] == "windows"
        inside.fail = ScreenError("can't do that")          # not a fault: only this call goes to the other
        assert await ch.call("keys", []) == "outside"
        inside.fail = None
        assert await ch.call("keys", []) == "inside"
        inside.fail = NoAnswer("Windows did not answer")    # a fault: rests
        assert await ch.call("keys", []) == "outside"
        n = inside.calls
        inside.fail = None
        assert await ch.call("keys", []) == "outside" and inside.calls == n
        assert ch.status()["using"] == "86box" and "did not answer" in ch.status()["error"]
        ch.rest_until = 0
        assert await ch.call("keys", []) == "inside"
        outside.can = frozenset({"keys"})                   # one without a picture: the inside one has it
        assert await ch.call("grab") == "inside"
    asyncio.run(go())


def test_windows_that_does_not_answer_is_given_up_on():
    """A call Windows never answers ends in seconds, as a fault, so that the machine's own channel takes over."""
    import asyncio
    from comrade.screens.winagent import NoAnswer, WinAgent

    async def go():
        w = WinAgent(object(), asyncio.get_running_loop())
        with pytest.raises(NoAnswer):
            await asyncio.to_thread(w._do, asyncio.sleep(30), 0.2)
    asyncio.run(go())


def test_a_combination_goes_one_key_at_a_time():
    """Windows 95 opened no Start menu for a {Ctrl+Esc} that came all at once: Ctrl was up again when it looked."""
    keys = windows.scancodes(strokes.parse("ab{Ctrl+Esc}r{Ctrl+Right}A"))
    assert [(c.hex(), n) for c, n in windows.requests(keys, 4)] == [
        ("1e9e30b0", 2), ("1d", 0), ("01", 0), ("81", 0), ("9d", 1), ("1393", 1),
        ("1d", 0), ("e04d", 0), ("e0cd", 0), ("9d", 1), ("2a1e9eaa", 1)]
    assert b"".join(c for c, _ in windows.requests(keys, 4)) == b"".join(keys)


def test_the_network_link_by_a_command():
    """windows.Windows.net_start / net_stop / net_status against a device that keeps the link's state."""
    class Dev:
        def __init__(self, refuse=0):
            self.refuse, self.mode, self.state, self.port, self.asked = refuse, 0, 0, 0, []
        async def request(self, op, payload=b"", timeout=None):
            assert op == Op.WIN_NET
            self.asked.append(bytes(payload))
            code = 0
            if payload[0] == 1:
                if self.refuse:
                    code = self.refuse
                elif self.mode:
                    code = 3
                else:
                    self.mode, self.port = payload[1], struct.unpack_from("<H", payload, 2)[0]
                    self.state = 1
            elif payload[0] == 2:
                if not self.mode:
                    code = 6
                else:
                    self.mode = self.state = 0
            elif self.state == 1:                               # asked again: Windows' TCP/IP has answered by now
                self.state = 4 if self.mode == 1 else 6
            ans = bytes([code, 2 if self.mode else 0, self.mode, self.state, 0, 0, 10, 0, 2, 15])
            return Op.WIN_NET_OK, ans + struct.pack("<H", self.port) + bytes(4)

    async def go():
        dev = Dev()
        w = windows.Windows(dev)
        st = await w.net_start(port=2001, listen=True, wait_s=3.0)
        assert st["state"] == "listening" and st["how"] == "command" and st["address"] == "10.0.2.15"
        with pytest.raises(windows.WindowsError, match="already"):
            await w.net_start(port=2002, listen=True)
        assert (await w.net_stop())["state"] == "none"
        with pytest.raises(windows.WindowsError, match="no link"):
            await w.net_stop()
        st = await w.net_start(port=2323, host="gw.example", pairing="K7P2QX", wait_s=3.0)
        assert st["up"] and dev.asked[-2][:2] == b"\x01\x02"
        with pytest.raises(windows.WindowsError, match="packet driver"):
            await windows.Windows(Dev(refuse=2)).net_start(port=2001, listen=True)
        with pytest.raises(windows.WindowsError, match="not running"):
            await windows.Windows(Dev(refuse=1)).net_start(port=2001, listen=True)
    asyncio.run(go())


# ---- watches in the device that act by themselves (WIN_WATCH, doc/TRIGGERS.md) ----

class WatchDevice(Device):
    """A device with watches: keeps what was armed, lists it, and can say an event."""

    def __init__(self):
        super().__init__(MODE12, screen=Screen(640, 480, 8))
        self.armed, self.off, self.silence, self.busy = {}, [], None, 0
        self.events: asyncio.Queue = asyncio.Queue()
        self.win_waiting = False

    async def request(self, op, payload=b"", timeout=None):
        if op != Op.WIN_WATCH:
            return await super().request(op, payload, timeout)
        sub = payload[0]
        if sub == 0:
            if self.busy:
                self.busy -= 1
                return Op.WIN_WATCH_OK, bytes([Status.BUSY])
            self.armed[payload[1]] = payload
            return Op.WIN_WATCH_OK, b"\0"
        if sub == 1:
            rows = b""
            for i in range(1, 9):
                a = self.armed.get(i)
                rows += struct.pack("<BBBBBIIIII", 1, a[2], a[3], 0, a[14], 0, 0, 1234, 61, 0) if a else bytes(25)
            return Op.WIN_WATCH_OK, b"\0" + struct.pack("<BH", 8, 4) + rows
        if sub == 2:
            self.off.append(payload[1])
            return Op.WIN_WATCH_OK, b"\0"
        self.silence = struct.unpack_from("<H", payload, 1)[0]
        return Op.WIN_WATCH_OK, b"\0"


def test_the_watch_codec():
    wait, click = protocol.watch_step_wait(30), protocol.watch_step_mouse(protocol.ME_LEFT_DOWN)
    arm = protocol.pack_win_watch_arm(3, "colour", {"x": 300, "y": 200, "w": 40, "h": 20, "rgb": (255, 0, 16),
                                                    "tolerance": 24, "count": 12}, [wait, click], True, 10, 60000, 250, 5)
    assert arm == (struct.pack("<BBBBHIHHB", 0, 3, 11, 1, 10, 60000, 250, 5, 2)
                   + struct.pack("<HHHHBBBBH", 300, 200, 40, 20, 255, 0, 16, 24, 12).ljust(24, b"\0")
                   + b"\x01\x00\x1e\x00\0\0\0\0" + b"\x02\x00\x02\x00\0\0\0\0" + b"\0\0")
    assert len(arm) == 15 + 24 + 16 + 2
    arm = protocol.pack_win_watch_arm(1, "window", {"text": "Open", "cls": "#32770"})
    assert arm[2] == 1 and arm.endswith(b"\x04Open\x06#32770")
    arm = protocol.pack_win_watch_arm(2, "memory_is", {"address": 0x417, "bytes": b"\x40"})
    assert arm[15:24] == struct.pack("<IB3x", 0x417, 1) + b"\x40"
    arm = protocol.pack_win_watch_arm(2, "port_not", {"port": 0x3DA, "mask": 8, "value": 0})
    assert (arm[2], arm[15:19]) == (31, b"\xda\x03\x08\x00")
    assert protocol.watch_step_keys(b"\x1c\x9c") == b"\x03\x02\x1c\x9c\0\0\0\0"
    assert protocol.watch_step_disarm(0xFF) == b"\x04\xff" + bytes(6)
    for bad in (dict(number=0, kind="window", cond={"text": "a"}), dict(number=9, kind="window", cond={"text": "a"}),
                dict(number=1, kind="smell", cond={}), dict(number=1, kind="window", cond={}),
                dict(number=1, kind="pixels_change", cond={"x": 0, "y": 0, "w": 65, "h": 64}),
                dict(number=1, kind="pixels_change", cond={"x": 0, "y": 0, "w": 257, "h": 1}),
                dict(number=1, kind="colour", cond={"x": 0, "y": 0, "w": 4, "h": 4, "count": 17}),
                dict(number=1, kind="memory_is", cond={"address": 0, "bytes": bytes(17)}),
                dict(number=1, kind="memory_change", cond={"address": 0, "length": 0}),
                dict(number=1, kind="window", cond={"text": "a"}, repeat=True),
                dict(number=1, kind="window", cond={"text": "a"}, steps=[b"\x01"] * 33),
                dict(number=1, kind="window", cond={"text": "a"}, steps=[b"\x01"])):
        with pytest.raises(ValueError):
            protocol.pack_win_watch_arm(**bad)
    with pytest.raises(ValueError):
        protocol.watch_step_keys(bytes(7))
    ev = protocol.unpack_win_event(struct.pack("<BBBBIHIBBI", 2, 3, 3, 11, 5, 2, 4711, 4, 4, 37))
    assert ev == {"kind": "watch", "trigger": 3, "result": "fired, the last time", "watching": "colour", "fired": 5,
                  "firings": 2, "ms": 4711, "steps_done": 4, "steps": 4, "detail": 37}
    assert protocol.unpack_win_event(struct.pack("<BBBBIHIBBI", 2, 1, 4, 10, 0, 0, 0, 0, 0, 0))["result"].startswith("stopped")
    st = protocol.unpack_win_watch_list(b"\0" + struct.pack("<BH", 8, 6) + struct.pack("<BBBBBIIIII", 2, 10, 1, 1, 3, 7, 900, 1000, 50, 9) + bytes(25 * 7))
    assert st["screen_look_ms"] == 6 and len(st["triggers"]) == 8
    assert st["triggers"][0] == {"trigger": 1, "state": "acting", "watching": "pixels_change", "repeat": True,
                                 "steps_done": 1, "steps": 3, "fired": 7, "last_ms": 900, "armed_ms": 1000, "looks": 50, "detail": 9}
    assert st["triggers"][1]["state"] == "free"
    with pytest.raises(protocol.DosError):
        protocol.unpack_win_watch(bytes([Status.BAD_ARGS]))


async def test_a_watch_is_armed_with_what_it_does():
    d = WatchDevice()
    d.busy = 2                                                      # a look at the screen was going on: asked again
    w = windows.Windows(d)
    r = await w.triggers_arm(2, "pixels_change", {"x": 10, "y": 300, "w": 32, "h": 32},
                             [{"do": "wait", "ms": 2}, {"do": "click", "x": 200, "y": 200},
                              {"do": "wait", "ms": 30}, {"do": "click", "x": 300, "y": 300, "button": "right", "hold_ms": 0},
                              {"do": "keys", "keys": "{Enter}"}, {"do": "disarm", "trigger": "others"}],
                             repeat=True, gap_ms=100, times=4, limit_s=30)
    a = d.armed[2]
    assert r == {"trigger": 2, "steps": a[14]} and a[14] == 11
    assert struct.unpack_from("<BBBBHIHH", a) == (0, 2, 10, 1, 0, 30000, 100, 4)
    steps = [a[39 + i * 8:47 + i * 8] for i in range(a[14])]
    x, y = windows.place(200, 200, 640, 480)
    assert steps[0] == protocol.watch_step_wait(2)
    assert steps[1] == protocol.watch_step_mouse(protocol.ME_MOVE | protocol.ME_ABSOLUTE, x, y)
    assert steps[2:5] == [protocol.watch_step_mouse(protocol.ME_LEFT_DOWN), protocol.watch_step_wait(20),
                          protocol.watch_step_mouse(protocol.ME_LEFT_UP)]
    assert steps[5] == protocol.watch_step_wait(30)
    assert steps[7:9] == [protocol.watch_step_mouse(protocol.ME_RIGHT_DOWN), protocol.watch_step_mouse(protocol.ME_RIGHT_UP)]
    assert steps[9] == protocol.watch_step_keys(b"\x1c\x9c") and steps[10] == protocol.watch_step_disarm(0xFF)
    for bad, why in (([{"do": "dance"}], "no such step"), ([{"do": "move"}], "needs x and y"),
                     ([{"do": "click", "x": 700, "y": 1}], "off the screen"),
                     ([{"do": "click", "button": "fourth"}], "no mouse button"),
                     ([{"do": "click"}] * 11, "holds 32")):
        with pytest.raises(windows.WindowsError, match=why):
            await w.triggers_arm(1, "window", {"text": "x"}, bad)
    assert 1 not in d.armed
    st = await w.triggers_list()
    assert [t["trigger"] for t in st["triggers"] if t["state"] != "free"] == [2] and st["screen_look_ms"] == 4
    await w.triggers_disarm(2)
    await w.triggers_disarm()
    await w.triggers_silence(90)
    assert d.off == [2, 0] and d.silence == 90
    with pytest.raises(windows.WindowsError, match="no watches"):
        await windows.Windows(UiDevice()).triggers_arm(1, "window", {"text": "x"})


async def test_what_the_watches_say_is_kept():
    d = WatchDevice()
    w = windows.Windows(d)
    fired = struct.pack("<BBBBIHIBBI", 2, 5, 1, 10, 1, 1, 70, 3, 3, 0)
    d.events.put_nowait((Op.WIN_EVENT, bytes([1, 2, 0, 1]) + bytes(9)))       # the other trigger's, stale
    d.events.put_nowait((Op.WIN_EVENT, fired))
    got = await w.trigger_events()
    assert [(e["trigger"], e["result"], e["steps_done"]) for e in got] == [(5, "fired", 3)]
    assert d.events.empty() and await w.trigger_events() == []

    async def later():
        await asyncio.sleep(0.15)
        d.events.put_nowait((Op.WIN_EVENT, fired))
    asyncio.get_event_loop().create_task(later())
    t0 = asyncio.get_event_loop().time()
    got = await w.trigger_events(5)
    assert len(got) == 1 and asyncio.get_event_loop().time() - t0 < 2
    assert await w.trigger_events(0.1) == []
