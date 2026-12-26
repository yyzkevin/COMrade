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


class Device:
    """The agent with COMRADE's device under it, as far as the bridge can tell: answers request()."""

    def __init__(self, regs, planes=None, mem=None, packed=True, dac=None):
        self.regs, self.planes, self.mem, self.packed = regs, planes, mem, packed
        self.dac = dac or bytes(768)
        self.keys = bytearray()
        self.mouse = bytearray()
        self.taken = 1 << 30                    # scan codes taken per request
        self.asked: list[int] = []

    async def request(self, op, payload=b"", timeout=None):
        self.asked.append(op)
        if op == Op.WIN_INFO:
            return Op.WIN_INFO_OK, struct.pack("<BBHIIIBB", 0, 1, 0x030A, 1, 1, 1, 3 | (4 if self.packed else 0), 0)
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
            self.mouse += payload[1:1 + payload[0]]
            return Op.WIN_MOUSE_OK, bytes([0, payload[0]])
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


def test_mouse_packets():
    assert windows.mouse_packets(10, -5, ("left",)) == bytes([0x09, 10, 5])           # y counts upwards on the wire
    assert windows.mouse_packets(-300, 0) == bytes([0x18, 0x01, 0, 0x18, 0xD3, 0])      # a long way goes in pieces
    assert windows.mouse_packets(0, 0, ("right", "middle")) == bytes([0x0E, 0, 0])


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
    with pytest.raises(windows.WindowsError, match="256 colours"):
        await windows.Windows(Device(SVGA)).look()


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
    await asyncio.to_thread(drv.mouse, None, None, 5, 0, ("left",))
    assert bytes(d.mouse) == bytes([0x09, 5, 0])
    with pytest.raises(ScreenError, match="distance"):
        await asyncio.to_thread(drv.mouse, 10, 10)

    t = WinAgent(Device(MODE3, mem=bytes(0x18000) + b"A\x07" * 2000), asyncio.get_running_loop())
    assert (await asyncio.to_thread(t.text))[0] == "A" * 80
    with pytest.raises(ScreenError, match="text"):
        await asyncio.to_thread(t.grab)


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
        dev = dos.windows = Device(MODE12, planes=[bytes(80 * 480)] * 4)
        st = await server.dos_status()
        assert st["channels"] == ["network", "screen"] and st["dos"]["windows"]["device"]
        assert (await server.screenshot())[0].type == "image"
        assert (await server.keys_send(keys="{Alt+F}"))["method"] == "screen"
        assert bytes(dev.keys) == bytes([0x38, 0x21, 0xA1, 0xB8]) and len(dos.injected) == 3
        await server.mouse_move(x=4, y=0, relative=True)
        assert bytes(dev.mouse) == bytes([0x08, 4, 0])
        with pytest.raises(RuntimeError, match="pixel"):
            await server.mouse_move(x=4, y=0)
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
