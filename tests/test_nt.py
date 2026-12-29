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
    assert i["windows_list"]                            # WIN_UI and WIN_TRIG are answered (wwatch.c)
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


def _windows(root, *lines):
    """The stand-in's windows (posix.c): scope, window, parent, id, flags, x, y, w, h, title, class[, held]."""
    tmp = root / "windows.tmp"
    tmp.write_text("".join("\t".join(str(f) for f in ln) + "\n" for ln in lines))
    os.replace(tmp, root / "windows.txt")


PROGMAN = (0, 0x101, 0, 0, 1 | 2, 0, 0, 640, 480, "Program Manager", "Progman")
SETUP = (0, 0x2A4, 0x101, 0, 1 | 2 | 4, 100, 80, 300, 200, "Setup - Welcome", "#32770")
HIDDEN = (0, 0x333, 0, 0, 2, -32000, -32000, 10, 10, "", "tooltips_class32")


async def test_windows_and_what_is_inside_them(nt):
    cm, root = nt
    _windows(root, SETUP, PROGMAN, HIDDEN,
             (0x2A4, 0x2B0, 0x2A4, 1, 3, 300, 240, 80, 24, "&Next >", "Button"),
             (0x2A4, 0x2B2, 0x2A4, 1001, 3, 120, 120, 200, 20, "", "Edit", "C:\\PROGRAM"),
             (0x2A4, 0x2B4, 0x2A4, 2, 2, 210, 240, 80, 24, "Cancel", "Button"))
    w = windows.Windows(cm)
    tops = await w.windows()
    assert [t["hwnd"] for t in tops] == [0x2A4, 0x101, 0x333]            # front to back, as listed
    assert tops[0]["title"] == "Setup - Welcome" and tops[0]["cls"] == "#32770" and tops[0]["active"]
    assert tops[0]["parent"] == 0x101 and (tops[0]["x"], tops[0]["y"], tops[0]["w"], tops[0]["h"]) == (100, 80, 300, 200)
    assert not tops[2]["visible"] and tops[2]["x"] == -32000              # a place is signed
    inside = await w.controls(0x2A4)
    assert [(c["id"], c["title"], c["cls"]) for c in inside] == [
        (1, "&Next >", "Button"), (1001, "C:\\PROGRAM", "Edit"), (2, "Cancel", "Button")]
    assert not inside[2]["visible"] and inside[2]["enabled"]
    assert (await w.controls(0x2A4, fields=False))[1]["title"] == ""       # captions only: the field isn't asked
    assert await w.controls(0x999) == []                                  # no such window: nothing in it


async def test_a_long_list_of_windows_comes_in_pieces(nt):
    cm, root = nt
    _windows(root, *[(0, 0x400 + n, 0, 0, 1, n, n, 10, 10, f"window {n} " + "x" * 60, "Class") for n in range(200)])
    tops = await windows.Windows(cm).windows()                           # 18 KB: several reads of 3000
    assert [t["hwnd"] for t in tops] == [0x400 + n for n in range(200)]
    _windows(root, *[(0, 0x400 + n, 0, 0, 1, n, n, 10, 10, f"window {n} " + "x" * 80, "Class" * 8) for n in range(300)])
    await cm.request(Op.WIN_UI, protocol.pack_win_ui_make(0))
    _op, p = await cm.request(Op.WIN_UI, protocol.pack_win_ui_state())
    st = protocol.unpack_win_ui_state(p)
    assert st["truncated"] and st["bytes"] <= 24000 and 0 < st["count"] < 300


async def test_window_wait_is_told_by_the_agent_itself(nt):
    cm, root = nt
    _windows(root, PROGMAN)
    w = windows.Windows(cm)

    async def later():
        await asyncio.sleep(0.4)
        _windows(root, SETUP, PROGMAN, (0x2A4, 0x2B0, 0x2A4, 1, 3, 300, 240, 80, 24, "&Next >", "Button"))
    task = asyncio.ensure_future(later())
    got = await w.wait_for([{"kind": "window", "text": "setup"}, {"kind": "control", "text": "next", "cls": "button"}], 5)
    await task
    assert got["result"] == "fired" and got["how"] == "event"            # nothing was asked meanwhile
    assert got["hwnd"] == 0x2A4 and got["control"] == 0x2B0 and got["title"] == "Setup - Welcome" and got["stage"] == 2
    assert 300 <= got["ms"] < 2000
    st = await w.trigger_state()
    assert st["state"] == protocol.TRIG_FIRED and st["event_fetched"]
    # gone again; and one that never comes runs out of time, the stages met so far told
    asyncio.get_event_loop().call_later(0.3, _windows, root, PROGMAN)
    got = await w.wait_for([{"kind": "window_gone", "text": "Setup"}], 5)
    assert got["result"] == "fired" and got["how"] == "event"
    got = await w.wait_for([{"kind": "window", "text": "Program"}, {"kind": "window", "text": "never"}], 0.5)
    assert got["result"] == "timeout" and got["stage"] == 1 and got["hwnd"] == 0x101
    with pytest.raises(ValueError):
        await w.wait_for([{"kind": "nonsense", "text": "x"}], 1)


async def test_a_script_runs_on_an_nt_machine(nt):
    """script_run is the bridge's, on top of the lists, the trigger, keys and the mouse: nothing of its own here."""
    from comrade import script
    cm, root = nt
    _windows(root, SETUP, PROGMAN, (0x2A4, 0x2B0, 0x2A4, 1, 3, 300, 240, 80, 24, "&Next >", "Button"))
    out = await script.run(windows.Windows(cm), [
        {"do": "wait", "for": "window", "text": "Setup", "timeout": 3},
        {"do": "click", "window": "Setup", "control": "Next"},
        {"do": "keys", "keys": "{Enter}"}])
    assert out["result"] == "finished" and out["steps_run"] == 3, out
    log = (root / "desktop.log").read_text().splitlines()
    assert "mouse 0002 0 0" in log and "keys 1c" in " ".join(log)        # it clicked and it typed
    assert any(x.startswith("mouse 8001 ") for x in log)


async def _events(w, n, seconds=5.0):
    out = []
    end = asyncio.get_event_loop().time() + seconds
    while len(out) < n and asyncio.get_event_loop().time() < end:
        out += await w.trigger_events(0.2)
    return out


async def test_a_trigger_on_memory_acts_by_itself(nt):
    cm, root = nt
    w = windows.Windows(cm)
    base = 0x80000100
    await w.poke(base, b"\x00\x00")
    steps = (await w.triggers_arm(1, "memory_is", {"address": base, "bytes": b"\x12\x34"}, steps=[
        {"do": "wait", "ms": 30}, {"do": "click", "x": 320, "y": 240}, {"do": "keys", "keys": "{Enter}"}]))["steps"]
    assert steps == 6                                   # a wait; move, down, wait, up; the key's two codes in one
    lst = await w.triggers_list()
    assert lst["triggers"][0]["state"] == "armed" and lst["triggers"][0]["watching"] == "memory_is"
    assert [t["state"] for t in lst["triggers"][1:]] == ["free"] * 7
    await asyncio.sleep(0.2)
    assert await w.trigger_events() == []                                # the bytes aren't there yet
    await w.poke(base, b"\x12\x34")
    (ev,) = await _events(w, 1)
    assert ev["trigger"] == 1 and ev["result"] == "fired" and ev["fired"] == 1 and ev["firings"] == 1
    assert ev["steps_done"] == ev["steps"] == 6 and ev["detail"] == 0x12 and ev["watching"] == "memory_is"
    log = (root / "desktop.log").read_text().splitlines()
    i = log.index("mouse 8001 32819 32836")
    assert log[i + 1:i + 4] == ["mouse 0002 0 0", "mouse 0004 0 0", "keys 1c 9c"]
    assert "clock fine" in log and log[-1] == "clock coarse"             # the fine clock only while one is armed
    t = (await w.triggers_list())["triggers"][0]
    assert t["state"] == "done" and t["fired"] == 1 and t["looks"] > 3


async def test_a_trigger_again_and_again_and_one_that_ends_it(nt):
    cm, _root = nt
    w = windows.Windows(cm)
    base = 0x80000200
    await w.poke(base, b"\x00")
    await w.triggers_arm(2, "memory_change", {"address": base, "length": 1}, repeat=True, times=3, gap_ms=10, poll_ms=2)
    await w.triggers_arm(3, "port_is", {"port": 0x3DA, "mask": 0x08, "value": 0x08}, steps=[{"do": "disarm", "trigger": 4}])
    await w.triggers_arm(4, "port_not", {"port": 0x3DA, "mask": 0xFF, "value": 0x55}, repeat=True, times=1000, gap_ms=10)
    evs = await _events(w, 1, 2.0)                                      # 4 holds from the start (the port is 0): it fires once
    assert [(e["trigger"], e["result"]) for e in evs] == [(4, "fired")]
    for n in (1, 2, 3):
        await asyncio.sleep(0.08)
        await w.poke(base, bytes([n]))
    evs = await _events(w, 3, 3.0)
    assert sum(e["firings"] for e in evs if e["trigger"] == 2) == 3
    assert evs[-1]["result"] == "fired, the last time" and evs[-1]["fired"] == 3 and evs[-1]["detail"] == 3
    await w.poke(base, b"\x09")
    await cm.io_out(0x3DA, 0x08)                                        # 3 fires and puts 4 away
    evs = await _events(w, 1, 2.0)
    assert [(e["trigger"], e["result"]) for e in evs] == [(3, "fired")]
    states = [t["state"] for t in (await w.triggers_list())["triggers"]]
    assert states[1:4] == ["done", "done", "free"]


async def test_triggers_on_the_screen_and_on_windows(nt):
    cm, root = nt
    w = windows.Windows(cm)
    (root / "screen.txt").write_text("0 0 0\n")
    _windows(root, PROGMAN)
    await w.triggers_arm(1, "pixels_change", {"x": 100, "y": 100, "w": 32, "h": 32}, poll_ms=5)
    await w.triggers_arm(2, "colour", {"x": 100, "y": 100, "w": 32, "h": 32, "rgb": (200, 10, 10), "tolerance": 8, "count": 64})
    await w.triggers_arm(3, "no_colour", {"x": 0, "y": 0, "w": 8, "h": 8, "rgb": (0, 0, 0), "count": 64})
    await w.triggers_arm(5, "window", {"cls": "#32770"}, steps=[{"do": "keys", "keys": "{Esc}"}])
    await w.triggers_arm(6, "window_gone", {"text": "Program Manager"})
    await asyncio.sleep(0.3)
    assert await w.trigger_events() == []
    (root / "screen.txt").write_text("0 0 0\n110 110 8 8 205 12 4\n")    # 64 pixels near the colour, inside 1 and 2
    evs = await _events(w, 2, 3.0)
    assert sorted((e["trigger"], e["result"]) for e in evs) == [(1, "fired"), (2, "fired")]
    assert next(e for e in evs if e["trigger"] == 2)["detail"] == 64      # how many pixels had it
    _windows(root, SETUP, PROGMAN)
    (ev,) = await _events(w, 1, 3.0)
    assert ev["trigger"] == 5 and ev["detail"] == 0x2A4 and ev["steps_done"] == 1, ev
    assert "keys 01 81" in (root / "desktop.log").read_text().splitlines()
    lst = await w.triggers_list()
    assert [t["state"] for t in lst["triggers"]] == ["done", "done", "armed", "free", "done", "armed", "free", "free"]
    await w.triggers_disarm(3)
    await w.triggers_disarm()
    assert all(t["state"] == "free" for t in (await w.triggers_list())["triggers"])


async def test_a_trigger_runs_out_of_time_or_is_put_away_when_the_host_is_silent(nt):
    cm, _root = nt
    w = windows.Windows(cm)
    await w.triggers_arm(7, "memory_is", {"address": 0x80000300, "bytes": b"\x77"}, limit_s=0.3)
    (ev,) = await _events(w, 1, 2.0)
    assert (ev["trigger"], ev["result"], ev["firings"]) == (7, "timeout", 0)
    await w.triggers_arm(8, "memory_is", {"address": 0x80000300, "bytes": b"\x77"}, limit_s=0)
    await w.triggers_silence(1)
    t0 = asyncio.get_event_loop().time()
    (ev,) = await _events(w, 1, 4.0)                                    # (waiting for events asks nothing)
    assert (ev["trigger"], ev["result"]) == (8, "stopped: the host was silent")
    assert 0.8 <= asyncio.get_event_loop().time() - t0 < 2.5
    assert (await w.triggers_list())["triggers"][7]["state"] == "stopped"
    # what it can't be
    for bad in (protocol.pack_win_watch_arm(1, "colour", {"x": 0, "y": 0, "w": 8, "h": 8, "count": 1})[:20],
                b"\x00\x09" + bytes(40), b"\x02\x09", b"\x07"):
        _op, p = await cm.request(Op.WIN_WATCH, bad)
        assert p == bytes([Status.BAD_ARGS])


async def test_a_network_link_by_command(nt):
    cm, root = nt
    w = windows.Windows(cm)
    st = await w.net_status()
    assert st["state"] == "none" and st["how"] == "none" and st["address"] == "10.0.0.7" and not st["up"]
    with pytest.raises(windows.WindowsError):
        await w.net_stop()                                           # there is none to end
    with pytest.raises(windows.WindowsError):
        await w.net_start()                                          # "as the command line said": it said none
    st = await w.net_start(port=2323, host="gate.example", pairing="K7P2QX")
    assert (st["how"], st["mode"], st["state_code"], st["port"]) == ("command", "connect", 5, 2323)
    with pytest.raises(windows.WindowsError):
        await w.net_start(port=2001, listen=True)                    # there is such a link already
    st = await w.net_stop()
    assert st["state_code"] == 0 and st["mode"] is None
    st = await w.net_start(port=2001, listen=True)
    assert (st["mode"], st["state_code"]) == ("listen", 4)
    await w.net_stop()
    st = await w.net_start(port=2001, host="192.168.1.10")
    assert st["peer"] == "192.168.1.10"
    await w.net_stop()
    log = [x for x in (root / "desktop.log").read_text().splitlines() if x.startswith("net ")]
    assert log == ["net connect 2323 0.0.0.0 name=gate.example code=K7P2QX", "net end", "net listen 2001 0.0.0.0 name= code=",
                   "net end", "net connect 2001 192.168.1.10 name= code=", "net end"]
    _op, p = await cm.request(Op.WIN_NET, b"\x01\x02\x00")           # cut short
    assert p[0] == 4 and len(p) == 16


async def test_memory_is_searched_on_the_machine(nt):
    from comrade import memfind
    cm, _root = nt
    w = windows.Windows(cm)
    base = 0x80000000
    mem = bytearray(0x10000)
    v = 99
    for i in range(len(mem)):                                        # noise without the words looked for
        v = (v * 1103515245 + 12345) & 0xFFFFFFFF
        mem[i] = 0x80 | (v >> 16) & 0x7F
    mem[0x0123:0x0123 + 12] = b"Hello, World"
    mem[0x0FFA:0x0FFA + 12] = b"hello, world"                       # over the end of a page
    mem[0x5000:0x5000 + 22] = "héllo".encode("utf-16-le") + b"H\0e\0l\0l\0o\0\0\0"
    mem[0xFFF8:0x10000] = b"HELLO, W"                                # cut off by the end of the memory
    mem[0x7000:0x7010] = b"id=4711; id=12; "
    for off in range(0, len(mem), 4096):
        await w.poke(base + off, bytes(mem[off:off + 4096]))

    async def find(pattern, kind="text", **kw):
        got = await w.mem_find(pattern, kind, **kw)
        spec = memfind.make_spec(pattern, kind, kw.get("ignore_case", False), kw.get("wide", False))
        want, _gave = memfind.search_bytes(bytes(mem), base, spec, 64)
        assert [(m["address"], m["length"]) for m in got["matches"]] == [(m["address"], m["length"]) for m in want], pattern
        for a in got["matches"]:                                    # the bytes around it: up to 8 before, of its own page
            at = a["address"] - base
            assert a["before"] == min(8, at % 4096) and len(a["bytes"]) == min(32, len(mem) - (at - a["before"]))
            assert a["bytes"] == bytes(mem[at - a["before"]:at - a["before"] + 32])
        return got

    got = await find("Hello, World")
    assert [m["address"] for m in got["matches"]] == [base + 0x123] and got["stopped"] == "done"
    assert got["matches"][0]["owner"]["module"] == "testdrv.sys" and got["matches"][0]["owner"]["base"] == base
    assert got["state"]["pages_there"] == 16 and got["state"]["pages_seen_before"] == 16     # each page once, not twice
    got = await find("hello, world", ignore_case=True)
    assert [m["address"] - base for m in got["matches"]] == [0x123, 0xFFA]
    await find("Hello", wide=True)
    await find("48 ?? 6C 6C 6F", "bytes")
    got = await find(r"id=\d+;", "regex")
    assert [(m["address"] - base, m["length"]) for m in got["matches"]] == [(0x7000, 8), (0x7009, 6)]
    await find("[Hh]ello, [Ww]orld", "regex")
    # every address a page shows at; a range; more places than are held at once
    got = await w.mem_find("Hello, World", every_view=True)
    assert [m["address"] - base for m in got["matches"]] == [0x123, 0x100123]
    got = await w.mem_find("Hello, World", start=base + 0x124, length=0x2000)
    assert got["matches"] == [] and got["state"]["last"] == base + 0x2123
    await w.poke(base + 0x9000, b"ab" * 300)
    got = await w.mem_find("ab", start=base, length=0x10000, max_matches=250)
    assert len(got["matches"]) == 250 and got["stopped"] == "enough"
    assert [m["address"] for m in got["matches"]] == [base + 0x9000 + 2 * i for i in range(250)]
    got = await w.mem_find("zzzz-not-there")
    assert got["matches"] == [] and got["stopped"] == "done" and got["state"]["next"] == 0xFFFFFFFF or got["state"]["state"] == "done"
    _op, p = await cm.request(Op.WIN_FIND, b"\x00" + bytes(12) + b"\x07")
    assert p == bytes([Status.BAD_ARGS])


async def test_the_kernel_drivers_own_requests(nt):
    """NT_INFO, NT_MODS, NT_REG, NT_HOLD: the service passes them down to the kernel driver; the bridge's tools
    on top of them (the stand-in plays the driver)."""
    cm, _root = nt
    info = protocol.unpack_nt_info((await cm.request(Op.NT_INFO))[1])
    assert info["service_attached"] and info["driver_has_serial"] and not info["stopped"]
    assert (info["version"], info["build"], info["port"], info["irq"], info["baud"]) == ("5.01", 2600, 0x3F8, 4, 115200)
    mods, more = protocol.unpack_nt_mods((await cm.request(Op.NT_MODS, protocol.pack_nt_mods()))[1])
    assert [m["name"] for m in mods] == ["ntoskrnl.exe", "hal.dll", "baddrv.sys"] and not more and mods[0]["base"] == 0x80100000
    key = "HKLM\\SYSTEM\\CurrentControlSet\\Services\\BadDrv"
    got = protocol.unpack_nt_reg_get((await cm.request(Op.NT_REG, protocol.pack_nt_reg_get(key, "Start")))[1])
    assert got == {"type": "dword", "value": 1, "bytes": 4}
    got = protocol.unpack_nt_reg_get((await cm.request(Op.NT_REG, protocol.pack_nt_reg_get(key, "imagepath")))[1])
    assert got["type"] == "expand_string" and got["value"] == "bad.sys"
    t, d = protocol.reg_data("dword", 4)
    assert (await cm.request(Op.NT_REG, protocol.pack_nt_reg_set(key, "Start", t, d)))[1] == b"\x00"
    t, d = protocol.reg_data("multi_string", ["a", "bc"])
    await cm.request(Op.NT_REG, protocol.pack_nt_reg_set(key, "Group", t, d))
    vals = []
    for i in range(10):
        v = protocol.unpack_nt_reg_value((await cm.request(Op.NT_REG, protocol.pack_nt_reg_value(key, i)))[1])
        if v is None:
            break
        vals.append((v["name"], v["type"], v["value"]))
    assert vals == [("Start", "dword", 4), ("ImagePath", "expand_string", "bad.sys"), ("Group", "multi_string", ["a", "bc"])]
    assert protocol.unpack_nt_reg_key((await cm.request(Op.NT_REG, protocol.pack_nt_reg_key(key, 0)))[1]) is None
    await cm.request(Op.NT_REG, protocol.pack_nt_reg_delete(key, "Group"))
    _op, p = await cm.request(Op.NT_REG, protocol.pack_nt_reg_get(key, "Group"))
    assert p == bytes([Status.NOT_FOUND])
    _op, p = await cm.request(Op.NT_REG, protocol.pack_nt_reg_get("HKLM\\SOFTWARE\\Nothing", "x"))
    assert p == bytes([Status.NOT_FOUND])
    assert protocol.unpack_nt_hold((await cm.request(Op.NT_HOLD, b"\x00"))[1]) == {"held": False, "stopped": False}
    # the tools
    was = server._state.get("cm")
    server._state["cm"] = cm
    try:
        st = await server.nt_status()
        assert st["answering"] == "service" and st["windows"] == "5.01" and st["serial"]["port"] == "0x3F8" and st["up_s"] == 10.0
        drv = await server.nt_drivers(find="bad")
        assert drv["count"] == 3 and drv["drivers"] == [{"n": 3, "name": "baddrv.sys", "base": "0xF7400000", "size": "0x3000"}]
        got = await server.nt_registry("set", key, "Start", "dword", 3)
        assert got["was"] == 4 and got["now"] == 3 and got["type"] == "dword"
        lst = await server.nt_registry("list", key)
        assert lst["keys"] == [] and {"name": "Start", "type": "dword", "value": 3} in lst["values"]
        assert (await server.nt_registry("get", key, "ImagePath"))["value"] == "bad.sys"
        with pytest.raises(RuntimeError, match="no such key or value"):
            await server.nt_registry("get", key, "Nothing")
        assert await server.nt_hold("status") == {"held": False, "stopped": False}
    finally:
        if was is None:
            server._state.pop("cm", None)
        else:
            server._state["cm"] = was


def test_a_stop_and_the_kernel_drivers_greeting():
    """What the kernel driver says by itself: its HELLO (alone on the line, held, stopped) and a stop's event."""
    import struct
    name = b"COMRADNT/test"
    base = struct.pack("<BBBH", 1, 80, 25, 4096) + struct.pack("<H", len(name)) + name
    tail = bytes([5]) + bytes(8) + bytes(2) + bytes([4]) + struct.pack("<H", 0x0500)
    h = protocol.unpack_hello(base + tail + b"\x02")
    assert h["windows"] == {"mode": "nt-kernel", "device": False, "version": "5.00", "kernel": True, "held": False,
                            "stopped": True}
    assert h["serial"] and protocol.unpack_hello(base + tail + b"\x01")["windows"]["held"]
    ev = protocol.unpack_win_event(b"\x03" + struct.pack("<IIIIII", 0x7B, 0xF741B84C, 0xC0000034, 0, 0, 5120))
    assert ev["kind"] == "stop" and ev["name"] == "INACCESSIBLE_BOOT_DEVICE" and ev["up_ms"] == 5120
    assert ev["text"] == "*** STOP: 0x0000007B (0xF741B84C, 0xC0000034, 0x00000000, 0x00000000) INACCESSIBLE_BOOT_DEVICE"
    info = bytes([0, 4 | 16, 4, 0]) + struct.pack("<HIHHBI", 1381, 900, 40, 0x3F8, 4, 115200) + \
        struct.pack("<IIIIIIH", 0x0A, 1, 2, 3, 0x80123456, 0, 20)
    got = protocol.unpack_nt_info(info)
    assert got["stopped"] and got["stop"]["name"] == "IRQL_NOT_LESS_OR_EQUAL" and got["version"] == "4.00"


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
