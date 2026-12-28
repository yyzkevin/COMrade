"""
The Windows NT agent's protocol core (src/nt/core.c), run on this machine against the bridge's own codec.

COMRADNT.EXE is core.c with Win32 under it (src/nt/win32.c). Here the same core.c is built with src/nt/posix.c
under it instead (build-nt.sh test): files in a temporary directory that plays C:\\, /bin/sh as the shell, arrays
for memory and ports, a made-up picture as the desktop. What this proves is the wire: that an NT agent speaks
COMRADE's protocol as the bridge already speaks it - ConnectionManager, comrade/windows.py and run_command are used
as they are. What it can't prove is win32.c and the driver, which only run on Windows NT.

Skipped when there is no C compiler.
"""

import asyncio
import os
import pathlib
import shutil
import socket
import subprocess
import zlib

import pytest
import pytest_asyncio

from comrade import keymap, protocol, screen, server, windows
from comrade.connection import ConnectionManager
from comrade.protocol import Op, Status

ROOT = pathlib.Path(__file__).resolve().parent.parent
CC = os.environ.get("CC") or shutil.which("cc") or shutil.which("gcc")
pytestmark = pytest.mark.skipif(CC is None, reason="no C compiler to build the NT agent's core with")


@pytest.fixture(scope="session")
def agent_binary():
    subprocess.run(["sh", str(ROOT / "build-nt.sh"), "test"], check=True, cwd=ROOT, capture_output=True)
    return ROOT / "build" / "nt" / "comradnt-test"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _start(binary, root, bits=8):
    port = _free_port()
    proc = subprocess.Popen([str(binary), str(port), str(root), str(bits)])
    cm = ConnectionManager(op_timeout=5)

    async def open_stream():
        return await asyncio.open_connection("127.0.0.1", port)
    for _ in range(50):                             # until it listens
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            break
        except OSError:
            await asyncio.sleep(0.05)
    await cm.start(open_stream)
    await asyncio.wait_for(cm.connected.wait(), 5)
    return cm, proc


@pytest_asyncio.fixture
async def nt(agent_binary, tmp_path):
    cm, proc = await _start(agent_binary, tmp_path)
    try:
        yield cm, tmp_path
    finally:
        await cm.stop()
        proc.kill()
        proc.wait()


async def test_hello_says_windows_nt(nt):
    cm, _root = nt
    h = cm.hello
    assert h["machine"].startswith("COMRADNT/")
    assert h["windows"] == {"mode": "nt", "device": True, "version": "5.00"}
    assert h["network"]["on"] and h["network"]["connected"] and h["serial"] is False
    assert cm.chunk_max == 4096                     # said in HELLO, and taken up by the bridge
    assert await cm.ping() >= 0


async def test_files_round_trip(nt):
    cm, root = nt
    blob = bytes(range(256)) * 80 + b"tail"         # 20 KB: several chunks, compressible
    assert await cm.write_file("C:\\BIG.DAT", blob, mode="overwrite") == len(blob)
    assert (root / "BIG.DAT").read_bytes() == blob
    data, total, eof = await cm.read_file("C:\\BIG.DAT")
    assert data == blob and total == len(blob) and eof
    noise = os.urandom(9000)                        # doesn't compress: goes as it is
    await cm.write_file("C:\\NOISE.BIN", noise)
    assert (await cm.read_file("C:\\NOISE.BIN"))[0] == noise
    await cm.write_file("C:\\LOG.TXT", b"one\r\n")
    await cm.write_file("C:\\LOG.TXT", b"two\r\n", mode="append")
    assert (await cm.read_file("C:\\LOG.TXT"))[0] == b"one\r\ntwo\r\n"
    part, total, eof = await cm.read_file("C:\\BIG.DAT", offset=5000, length=3000)
    assert part == blob[5000:8000] and total == len(blob) and not eof
    h = await cm.file_hash("C:\\BIG.DAT")
    assert h["crc32"] == zlib.crc32(blob) and h["length"] == len(blob)


async def test_a_file_that_is_not_there(nt):
    cm, _root = nt
    with pytest.raises(protocol.DosError) as e:
        await cm.read_file("C:\\NOPE.TXT")
    assert e.value.code == Status.NOT_FOUND


async def test_directories(nt):
    cm, root = nt
    (root / "SRC").mkdir()
    names = [f"a long file name {i:03d}.c" for i in range(300)]     # more than one answer holds
    for n in names:
        (root / "SRC" / n).write_bytes(b"x" * 7)
    got = await cm.list_dir("C:\\SRC\\*.c")
    assert sorted(e["name"] for e in got) == names
    assert all(e["size"] == 7 and not e["is_dir"] for e in got)
    top = {e["name"]: e for e in await cm.list_dir("C:\\*.*")}
    assert top["SRC"]["is_dir"]


async def test_run_command_is_the_same_tool(nt):
    cm, root = nt
    (root / "hello.txt").write_text("from the shell\n")
    r = await server._run_command(cm, "cat hello.txt; echo done-$((6*7))", 10.0, 500)
    assert "from the shell" in r["text"] and "done-42" in r["text"] and r["idle"]
    # what the shell said is also the agent's text screen
    view = screen.render(await cm.get_screen())
    assert "done-42" in view.text
    # the console is read by a count of bytes, as DOS's is
    head = (await cm.read_console(0xFFFFFFFF, 0))["next_seq"]
    await cm.send_keys(keymap.parse("echo again{Enter}"))
    for _ in range(40):
        c = await cm.read_console(head)
        if b"again" in c["data"]:
            break
        await asyncio.sleep(0.05)
    assert c["data"].strip() == b"again" and not c["overflow"]


async def test_a_long_output_overflows_the_ring_and_says_so(nt):
    cm, _root = nt
    await cm.send_keys(keymap.parse("seq 1 30000{Enter}"))          # ~170 KB, more than the 64 KB kept
    for _ in range(100):
        await asyncio.sleep(0.05)
        if (await cm.read_console(0xFFFFFFFF, 0))["next_seq"] > 160000:
            break
    c = await cm.read_console(0)
    assert c["overflow"] and c["base_seq"] > 0


async def test_memory_and_ports(nt):
    cm, _root = nt
    await cm.mem_write(0x400, b"BIOS data area")
    assert await cm.mem_read(0x400, 14) == b"BIOS data area"
    big = os.urandom(10000)
    await cm.mem_write(0x20000, big)
    assert await cm.mem_read(0x20000, len(big)) == big
    await cm.io_out(0x3F8, 0x5A)
    assert await cm.io_in(0x3F8) == 0x5A
    await cm.io_out(0x1F0, 0xBEEF, width=2)
    assert await cm.io_in(0x1F0, width=2) == 0xBEEF
    with pytest.raises(protocol.DosError):
        await cm.io_in(0x3F8, width=4)                 # 1 or 2, as on DOS


async def test_memory_by_linear_address(nt):
    cm, _root = nt
    w = windows.Windows(cm)
    data = os.urandom(9000)
    assert await w.poke(0x80000100, data) == len(data)
    assert await w.peek(0x80000100, len(data)) == data
    with pytest.raises(protocol.DosError):             # no memory there
        await w.peek(0x00400000, 16)


async def test_win_info(nt):
    cm, _root = nt
    i = await windows.Windows(cm).info()
    assert i["device"] == 0x81 and i["version"] == "5.00"
    assert i["packed"] and i["windows_calls"] and i["driver"]
    assert not i["windows_list"]                        # no WIN_UI on NT yet: the bridge must not ask for it
    assert i["keyboard_vm"] == i["system_vm"]           # no DOS boxes to tell apart


def _expected() -> bytes:
    """posix.c's picture, as rows of r, g, b from the top."""
    out = bytearray()
    for y in range(480):
        for x in range(640):
            n = ((x // 16) + (y // 16) * 3) & 255
            out += bytes((n, 255 - n, n ^ 0x55))
    return bytes(out)


@pytest.mark.parametrize("bits", [8, 24])
async def test_the_desktop_picture(agent_binary, tmp_path, bits):
    cm, proc = await _start(agent_binary, tmp_path, bits)
    try:
        w = windows.Windows(cm)
        r = await w.look()                              # no display registers on NT: the GDI picture
        assert r["mode"].kind == "windows" and (r["mode"].width, r["mode"].height) == (640, 480)
        st = await w.snapshot()
        assert st["bits"] == bits and st["state"] == protocol.GRAB_READY
        pic = await w.picture()
        assert pic["png"] == windows.png(640, 480, _expected())
    finally:
        await cm.stop()
        proc.kill()
        proc.wait()


async def test_a_picture_that_does_not_pack(agent_binary, tmp_path):
    """A photograph of a desktop in 24 bits packs to nothing: every part of it must still come in a frame the bridge's
    de-framer takes (protocol.MAX_FRAME_PAYLOAD). Found on Windows XP, where such a picture never arrived."""
    cm, proc = await _start(agent_binary, tmp_path, 124)
    try:
        v, want = 12345, bytearray()
        for _ in range(640 * 480 * 3):
            v = (v * 1103515245 + 12345) & 0xFFFFFFFF
            want.append((v >> 16) & 0xFF)
        w = windows.Windows(cm)
        st = await w.snapshot()
        got = bytearray()
        while len(got) < len(want):
            _op, p = await cm.request(Op.WIN_GRAB, protocol.pack_win_grab_rows(len(got), 0xFFFF))
            got += protocol.unpack_win_grab_rows(p)
        assert st["bits"] == 24 and bytes(got) == bytes(want)
    finally:
        await cm.stop()
        proc.kill()
        proc.wait()


async def test_no_answer_is_longer_than_the_bridge_takes(nt):
    cm, root = nt
    (root / "noise.bin").write_bytes(os.urandom(20000))
    sizes = []
    for off in range(0, 20000, 4096):
        _op, p = await cm.request(Op.FILE_READ, protocol.pack_file_read("C:\\noise.bin", off, 0xFFFF))
        sizes.append(len(p))
    assert max(sizes) <= protocol.MAX_FRAME_PAYLOAD and sum(s - 11 for s in sizes) == 20000


async def test_keys_and_mouse_go_to_the_desktop(nt):
    cm, root = nt
    w = windows.Windows(cm)
    sent = await w.type(windows.scancodes([("ctrl", "alt", "del")]), delay_ms=0)
    assert sent == 8                                    # E0 53 and its break are two bytes each
    await w.snapshot()
    await w.click(320, 240)
    await w.move_by(-2, 3)
    log = (root / "desktop.log").read_text().splitlines()
    typed = " ".join(x[5:] for x in log if x.startswith("keys "))      # (in however many requests the bridge sent them)
    mice = [x for x in log if x.startswith("mouse ")]
    assert typed == "1d 38 e0 53 e0 d3 b8 9d"
    assert mice[0] == "mouse 8001 32819 32836"          # the middle of pixel (320, 240) of 640 x 480
    assert mice[1:3] == ["mouse 0002 0 0", "mouse 0004 0 0"]
    assert mice[3] == "mouse 0001 -2 3"                 # a distance is signed
    # raw scan codes (KEYS_RAW) are the same keyboard
    assert await cm.send_keys_raw(bytes([0x1E, 0x9E])) == 2
    assert (root / "desktop.log").read_text().splitlines()[-1] == "keys 1e 9e"


async def test_the_display_itself_is_refused(nt):
    cm, _root = nt
    for op in (Op.WIN_VGA, Op.WIN_DAC, Op.WIN_VMEM):
        _op, p = await cm.request(op, protocol.pack_win_vmem(0, 16, None) if op == Op.WIN_VMEM else b"")
        assert p == bytes([Status.BAD_ARGS])


async def test_a_bad_frame_does_not_stop_the_link(nt):
    cm, _root = nt
    cm._writer.write(b"\xab\x04\x01\x00\xff\xff garbage that is no frame")   # a length it can't be, then noise
    await cm._writer.drain()
    assert await cm.ping() >= 0
    with pytest.raises(protocol.DosError):
        await cm.request(0x7E)                           # no such request
    with pytest.raises(protocol.DosError) as e:
        await cm.request(Op.FILE_READ, b"\x05")         # cut short
    assert e.value.code == Status.BAD_ARGS


async def test_the_dos_updater_stays_off_an_nt_machine(nt):
    cm, _root = nt
    with pytest.raises(RuntimeError, match="Windows NT"):
        server._not_on_nt(cm, "update_agent")


def test_the_driver_image_is_checked(tmp_path):
    """tools/ntsys.py on the driver in dist/, when it has been built."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("ntsys", ROOT / "tools" / "ntsys.py")
    ntsys = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ntsys)
    sys_file = ROOT / "dist" / "COMRADNT.SYS"
    if not sys_file.exists():
        pytest.skip("dist/COMRADNT.SYS isn't built")
    d = sys_file.read_bytes()
    assert ntsys.check(d) == []
    imps = {k.lower(): v for k, v in ntsys.imports(d, ntsys.pe_offset(d)).items()}
    assert set(imps) == {"ntoskrnl.exe", "hal.dll"}
    assert "MmMapIoSpace" in imps["ntoskrnl.exe"] and "READ_PORT_UCHAR" in imps["hal.dll"]
    bad = bytearray(d)
    bad[-1] ^= 1                                         # any change, and the checksum no longer holds
    assert any("checksum" in w for w in ntsys.check(bytes(bad)))
