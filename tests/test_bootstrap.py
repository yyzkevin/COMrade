"""
Console mode and bootstrap: a DOS box with only CTTY COM1 on the line gets COMRADE.EXE typed in
through DEBUG and started, then answers like any other agent.
"""

import asyncio
import zlib

import pytest

from comrade import bootstrap, printable, server
from comrade.connection import ConnectionManager
from mock_console import MockConsoleDos

EXE = bytes(range(256)) * 20 + b"\x00" * 300 + b"MZ tail"   # zero runs exercise the skipped lines


async def _console_link(**kw):
    dos = MockConsoleDos(**kw)
    await dos.start_server()
    cm = ConnectionManager(op_timeout=1.0)
    await cm.start(dos.open_stream)
    for _ in range(100):                      # the probe gets echoed, the bridge pokes, a prompt appears
        if cm.console_mode:
            break
        await asyncio.sleep(0.05)
    return cm, dos


def test_debug_script_roundtrip():
    lines = bootstrap.debug_script(EXE, "X.BIN")
    assert lines[0] == f"F 100 L{len(EXE):X} 0"
    assert all(len(l) < 100 for l in lines)
    assert not any(l.startswith("E ") and set(l.split()[2:]) == {"00"} for l in lines)
    mem = bytearray(0x10000)
    for l in lines:
        if l.startswith("E "):
            parts = l.split()
            a = int(parts[1], 16)
            vals = bytes(int(x, 16) for x in parts[2:])
            mem[a:a + len(vals)] = vals
    assert bytes(mem[0x100:0x100 + len(EXE)]) == EXE
    assert lines[-7:] == ["RBX", "0", "RCX", f"{len(EXE):X}", "N X.BIN", "W", "Q"]


@pytest.mark.asyncio
async def test_console_mode_detected_and_probing_stops():
    cm, dos = await _console_link()
    try:
        assert cm.console_mode and not cm.connected.is_set()
        st = cm.status()
        assert st["mode"] == "console" and st["console_prompt"].endswith(">")
        before = dos.received
        await asyncio.sleep(2.5)              # the reconnect loop keeps running but must not probe
        assert dos.received == before
    finally:
        await cm.stop()
        await dos.close()


@pytest.mark.asyncio
async def test_bootstrap_with_the_printable_loader():
    cm, dos = await _console_link(has_debug=False)
    try:
        steps = []
        res = await bootstrap.bootstrap(cm, EXE, com=2, window=8, progress=steps.append)
        assert res["method"] == "loader"
        assert dos.programs_run == ["CLOAD"]
        assert cm.connected.is_set() and cm.hello["machine"].startswith("MOCK DOS")
        assert bytes(dos.fs["COMRADE.EXE"]) == EXE
        assert "CLOAD.COM" not in dos.fs                    # cleaned up
        assert dos.loaded_with == "COMRADE /COM2 /B 2400"   # the loader left the line at 2400
        h = await cm.file_hash("COMRADE.EXE")
        assert h["crc32"] == zlib.crc32(EXE) & 0xFFFFFFFF
    finally:
        await cm.stop()
        await dos.close()


@pytest.mark.asyncio
async def test_bootstrap_with_a_bare_drive_prompt():
    # DOS before 6 shows just "A>" unless PROMPT $P$G is set: still a prompt, and the install lands on A:.
    cm, dos = await _console_link(has_debug=False, prompt="A>")
    try:
        assert cm.console_mode and cm.status()["console_prompt"] == "A>"
        res = await bootstrap.bootstrap(cm, EXE, window=8)
        assert res["method"] == "loader"
        assert bytes(dos.fs["COMRADE.EXE"]) == EXE
        assert cm.connected.is_set()
    finally:
        await cm.stop()
        await dos.close()


@pytest.mark.asyncio
async def test_loader_resends_after_a_lost_character():
    # Lose one byte in the middle of the payload stream (after the loader has been typed in).
    loader_chars = sum(map(len, printable.build())) + 200
    cm, dos = await _console_link(has_debug=False, drop_at={loader_chars + 900})
    try:
        res = await bootstrap.bootstrap(cm, EXE[:3000], window=8, ack_timeout=1.0)
        assert res["method"] == "loader"
        assert dos.programs_run == ["CLOAD"]                # the block with the lost byte was sent again
        assert bytes(dos.fs["COMRADE.EXE"]) == EXE[:3000]
    finally:
        await cm.stop()
        await dos.close()


@pytest.mark.asyncio
async def test_bootstrap_with_debug():
    cm, dos = await _console_link()
    try:
        res = await bootstrap.bootstrap(cm, EXE, com=2, window=8, method="debug")
        assert res["method"] == "debug" and res["lines_retyped"] == 0
        assert bytes(dos.fs["COMRADE.EXE"]) == EXE
        assert "COMRADE.BIN" not in dos.fs
        assert dos.loaded_with == "COMRADE /COM2 /B 2400"   # the console's speed (COMRADE's own is 115200)
    finally:
        await cm.stop()
        await dos.close()


@pytest.mark.asyncio
async def test_debug_method_retypes_lines_when_bytes_are_lost():
    cm, dos = await _console_link(drop_every=997)
    try:
        res = await bootstrap.bootstrap(cm, EXE[:2000], window=4, char_timeout=0.5, method="debug")
        assert res["lines_retyped"] > 0
        assert bytes(dos.fs["COMRADE.EXE"]) == EXE[:2000]
    finally:
        await cm.stop()
        await dos.close()


@pytest.mark.asyncio
async def test_debug_method_without_debug_says_so():
    cm, dos = await _console_link(has_debug=False)
    try:
        with pytest.raises(bootstrap.BootstrapError, match="no DEBUG"):
            await bootstrap.bootstrap(cm, EXE, method="debug")
    finally:
        await cm.stop()
        await dos.close()


@pytest.mark.asyncio
async def test_bootstrap_tool_on_a_named_machine(tmp_path, monkeypatch):
    exe = tmp_path / "COMRADE.EXE"
    exe.write_bytes(EXE)
    monkeypatch.setenv("COMRADE_EXE", str(exe))
    dos = MockConsoleDos()
    await dos.start_server()
    server.MACHINES.clear()
    server.MACHINES["box"] = {"transport": "tcp", "host": dos.host, "port": dos.port}
    async with server._lifespan(server.mcp):
        try:
            for _ in range(100):
                ms = (await server.machines_list())["machines"]
                if ms[0]["mode"] == "console":
                    break
                await asyncio.sleep(0.05)
            assert ms[0]["name"] == "box" and ms[0]["mode"] == "console"
            res = await server.bootstrap_agent(machine="box", window=8)
            assert res["verified"] is True
            st = await server.dos_status(machine="box")
            assert st["mode"] == "comrade"
        finally:
            server.MACHINES.clear()
            await dos.close()


def test_printable_loader_runs_on_an_8086():
    """The loader alone, on the test CPU: only printable bytes, and it rebuilds the file exactly."""
    import os
    from x86mini import Cpu
    payload = os.urandom(4099) + bytes(200)
    lines = printable.build(total=len(payload))
    assert all(0x20 <= ord(c) <= 0x7E for l in lines for c in l)
    assert all(len(l) <= 126 for l in lines)
    image = ("\r\n".join(lines) + "\r\n").encode()
    blocks = [payload[i:i + printable.BLOCK] for i in range(0, len(payload), printable.BLOCK)]
    # Through DOS: "S", COM1, divisor 12 (9600). Then, from the port: "Z", and each block followed by "y".
    dos_in = list("SAAM")
    port_in = "Z" + "".join(printable.encode(b) + "#y" for b in blocks) + "."
    out, fs = [], {}

    async def getc():
        return ord(dos_in.pop(0))

    async def run():
        cpu = Cpu(image, fs)
        cpu.rx = asyncio.Queue()
        for c in port_in:
            cpu.rx.put_nowait(ord(c))
        return await cpu.run(getc, lambda c: out.append(c)), cpu
    rc, cpu = asyncio.run(run())
    text = bytes(out)
    assert rc == 0 and text[0] == printable.READY and text.endswith(b"!")
    assert cpu.divisor == 12
    replies = [m for m in __import__("re").findall(rb"\+([A-P]{8})", text)]
    assert len(replies) == len(blocks)
    for blk, r in zip(blocks, replies):
        v = [c - 65 for c in r]
        assert (v[0] << 12 | v[1] << 8 | v[2] << 4 | v[3]) == sum(blk) & 0xFFFF
        assert (v[4] << 12 | v[5] << 8 | v[6] << 4 | v[7]) == len(blk)
    assert bytes(fs["COMRADE.EXE"]) == payload
    # The PC's bottom row showed the progress line (words, bar, percentage) while it received, then went back.
    shots = cpu.row_shots
    assert len(shots) == len(blocks) and all(x.startswith(" Installing COMrade") for x in shots)
    pcts = [int(x[printable.PCT_COL:printable.PCT_COL + 2]) for x in shots]
    assert pcts == sorted(pcts) and pcts[-1] == 99 and shots[0].count("\xdb") == pcts[0] // 2
    assert bytes(cpu.video[24 * 160:25 * 160:2]).startswith(b"C:\\>CTTY COM1")


@pytest.mark.asyncio
async def test_loader_survives_a_lost_character_while_typing_it_in():
    # A real PC reading its port through the BIOS drops characters that arrive while it echoes. Inside COPY CON a
    # retyped line must not leave an empty line behind (ESC then CR would add one and break the loader).
    cm, dos = await _console_link(has_debug=False, drop_at={150})
    try:
        res = await bootstrap.bootstrap(cm, EXE, window=4)
        assert res["method"] == "loader"
        assert bytes(dos.fs["COMRADE.EXE"]) == EXE
        assert cm.connected.is_set()
    finally:
        await cm.stop()
        await dos.close()


@pytest.mark.asyncio
async def test_bootstrap_recovers_a_box_left_inside_copy_con():
    # An earlier attempt cut off while typing the loader leaves DOS inside COPY CON: Ctrl-Z gets the prompt back.
    cm, dos = await _console_link(has_debug=False)
    try:
        await cm.console_write(b"COPY CON STUCK.TXT\r")
        await asyncio.sleep(0.2)
        res = await bootstrap.bootstrap(cm, EXE, window=8)
        assert res["method"] == "loader"
        assert bytes(dos.fs["COMRADE.EXE"]) == EXE
    finally:
        await cm.stop()
        await dos.close()


@pytest.mark.asyncio
async def test_auto_sends_the_loader_with_copy_com_first():
    cm, dos = await _console_link()
    try:
        res = await bootstrap.bootstrap(cm, EXE, window=8, agent_args="/B 9600", baud=9600)
        assert res["method"] == "loader" and res["loader_via"] == "COPY COM"
        assert dos.programs_run == ["CLOAD"]
        assert bytes(dos.fs["COMRADE.EXE"]) == EXE
        assert bytes(dos.fs["CGO.BAT"]) == b"CTTY CON\r\nCOMRADE /COM1 /B 9600\r\n"   # written with ECHO
        assert dos.loaded_with == "COMRADE /COM1 /B 9600"
        # The loader drew its progress line on the PC's own screen (bar and percentage, bottom row) for every block
        # kept, and put the row back as it was when it finished.
        assert len(dos.cpu.row_shots) == len(range(0, len(EXE), 512)) and "99%" in dos.cpu.row_shots[-1]
        row = bytes(dos.cpu.video[24 * 160:25 * 160:2])
        assert row.rstrip() == b"C:\\>CTTY COM1"
    finally:
        await cm.stop()
        await dos.close()


@pytest.mark.asyncio
async def test_real_ms_dos_without_debug():
    # Real MS-DOS after CTTY COM1: COPY CON reads the PC's keyboard. COPY COM1 and ECHO still work, so no DEBUG needed.
    cm, dos = await _console_link(has_debug=False, copycon_reads_keyboard=True)
    try:
        res = await bootstrap.bootstrap(cm, EXE, window=8)
        assert res["loader_via"] == "COPY COM"
        assert bytes(dos.fs["COMRADE.EXE"]) == EXE and cm.connected.is_set()
    finally:
        await cm.stop()
        await dos.close()


@pytest.mark.asyncio
async def test_copy_com_resends_the_loader_when_bytes_are_lost():
    cm, dos = await _console_link(has_debug=False)
    try:
        start = dos.received
        dos.drop_at = {start + 120}                       # one loader byte lost while COPY COM1 reads it
        res = await bootstrap.bootstrap(cm, EXE, window=8)
        assert res["loader_via"] == "COPY COM"
        assert bytes(dos.fs["COMRADE.EXE"]) == EXE
    finally:
        await cm.stop()
        await dos.close()


@pytest.mark.asyncio
async def test_falls_back_to_debug_when_copy_com_does_not_work():
    cm, dos = await _console_link(copy_com=False)
    try:
        res = await bootstrap.bootstrap(cm, EXE[:3000], window=8)
        assert res["method"] == "debug"
    finally:
        await cm.stop()
        await dos.close()


@pytest.mark.asyncio
async def test_says_so_when_nothing_can_work():
    cm, dos = await _console_link(has_debug=False, copy_com=False, copycon_reads_keyboard=True)
    try:
        with pytest.raises(bootstrap.BootstrapError, match="own keyboard"):
            await bootstrap.bootstrap(cm, EXE, window=8)
    finally:
        await cm.stop()
        await dos.close()


@pytest.mark.asyncio
async def test_loader_switches_to_a_faster_speed_for_the_transfer():
    # The console is at 2400 (no MODE); the loader moves the port to 115200 when asked, and we follow.
    cm, dos = await _console_link(has_debug=False)
    moves = []

    async def set_speed(b):
        moves.append(b)
    try:
        res = await bootstrap.bootstrap(cm, EXE, window=8, baud=2400, speed=115200, set_speed=set_speed)
        assert res["speed"] == 115200 and moves == [115200]
        assert 1 in dos.cpu.divisors                       # divisor 1: 115200 baud
        assert bytes(dos.fs["COMRADE.EXE"]) == EXE
        assert dos.loaded_with == "COMRADE /COM1 /B 115200"
    finally:
        await cm.stop()
        await dos.close()


@pytest.mark.asyncio
async def test_loader_steps_down_when_blocks_keep_failing():
    # This PC loses bytes above 38400: the transfer starts at 115200, blocks fail, it steps down until they don't.
    cm, dos = await _console_link(has_debug=False, max_baud=38400)
    moves = []

    async def set_speed(b):
        moves.append(b)
    try:
        res = await bootstrap.bootstrap(cm, EXE, window=8, baud=2400, speed=115200, set_speed=set_speed)
        assert res["speed"] == 38400
        assert moves[0] == 115200 and moves[-1] == 38400
        assert bytes(dos.fs["COMRADE.EXE"]) == EXE
        assert dos.loaded_with == "COMRADE /COM1 /B 38400"
    finally:
        await cm.stop()
        await dos.close()


@pytest.mark.asyncio
async def test_loader_stays_at_the_console_speed_without_a_way_to_follow():
    cm, dos = await _console_link(has_debug=False)
    try:
        res = await bootstrap.bootstrap(cm, EXE[:3000], window=8, baud=9600, speed=115200)   # no set_speed
        assert res["speed"] == 9600
        assert dos.cpu.divisor == 12 and 1 not in dos.cpu.divisors
    finally:
        await cm.stop()
        await dos.close()


def test_loader_keeps_the_same_file_already_there():
    """COMRADE.EXE already on the PC: the loader reports its sum and length, and "k" keeps it untouched."""
    import os, re
    from x86mini import Cpu
    payload = os.urandom(3000)
    lines = printable.build(total=len(payload))
    image = ("\r\n".join(lines) + "\r\n").encode()
    fs = {"COMRADE.EXE": bytearray(payload)}
    dos_in, out = list("SAAM"), []

    async def getc():
        return ord(dos_in.pop(0))

    async def run():
        cpu = Cpu(image, fs)
        cpu.rx = asyncio.Queue()
        for c in "Zk":
            cpu.rx.put_nowait(ord(c))
        return await cpu.run(getc, lambda c: out.append(c)), cpu
    rc, cpu = asyncio.run(run())
    text = bytes(out)
    m = re.search(rb"\+([A-P]{12})", text)
    v = 0
    for c in m.group(1):
        v = (v << 4) | (c - 65)
    assert v >> 32 == sum(payload) & 0xFFFF and v & 0xFFFFFFFF == len(payload)
    assert rc == 0 and text.endswith(b"!") and bytes(fs["COMRADE.EXE"]) == payload
    assert bytes(cpu.video[24 * 160:25 * 160:2]).startswith(b"C:\\>CTTY COM1")


def test_loader_says_when_there_is_no_file():
    import re
    from x86mini import Cpu
    lines = printable.build(total=100)
    image = ("\r\n".join(lines) + "\r\n").encode()
    out = []
    dos_in = list("SAAM")

    async def getc():
        return ord(dos_in.pop(0))

    async def run():
        cpu = Cpu(image, {})
        cpu.rx = asyncio.Queue()
        for c in "Z" + printable.encode(b"x" * 100) + "#y.":
            cpu.rx.put_nowait(ord(c))
        return await cpu.run(getc, lambda c: out.append(c)), cpu
    rc, cpu = asyncio.run(run())
    assert bytes(out)[:2] == bytes([printable.READY]) + b"-" and bytes(cpu.fs["COMRADE.EXE"]) == b"x" * 100


@pytest.mark.asyncio
async def test_bootstrap_skips_the_transfer_when_the_same_file_is_there():
    cm, dos = await _console_link()
    try:
        dos.fs["COMRADE.EXE"] = bytearray(EXE)
        res = await bootstrap.bootstrap(cm, EXE, window=8, agent_args="/B 9600", baud=9600)
        assert res["method"] == "loader" and res.get("already_there")
        assert bytes(dos.fs["COMRADE.EXE"]) == EXE and dos.loaded_with == "COMRADE /COM1 /B 9600"
        assert not dos.cpu.row_shots                 # nothing was sent, so no progress line
    finally:
        await cm.stop()
        await dos.close()


def _run_loader_on_8086(payload: bytes, fs: dict, port_in: str):
    from x86mini import Cpu
    image = ("\r\n".join(printable.build(total=len(payload))) + "\r\n").encode()
    dos_in, out = list("SAAM"), []

    async def getc():
        return ord(dos_in.pop(0))

    async def run():
        cpu = Cpu(image, fs)
        cpu.rx = asyncio.Queue()
        for c in port_in:
            cpu.rx.put_nowait(ord(c))
        return await cpu.run(getc, lambda c: out.append(c)), cpu
    rc, cpu = asyncio.run(run())
    return rc, cpu, bytes(out)


def test_loader_takes_a_payload_bigger_than_its_segment():
    """A 70 KB COMRADE.EXE: the loader writes the file every FLUSH bytes ("w" each time), so any size fits."""
    import os
    payload = os.urandom(70_824)
    blocks = [payload[i:i + printable.BLOCK] for i in range(0, len(payload), printable.BLOCK)]
    fs = {}
    rc, cpu, text = _run_loader_on_8086(payload, fs, "Z" + "".join(printable.encode(b) + "#y" for b in blocks) + ".")
    assert rc == 0 and text.endswith(b"!") and bytes(fs["COMRADE.EXE"]) == payload
    assert text.count(b"w") == len(payload) // printable.FLUSH
    assert all(n <= printable.FLUSH for n in cpu.writes)
    pcts = [int(x[printable.PCT_COL:printable.PCT_COL + 2]) for x in cpu.row_shots]
    assert pcts == sorted(pcts) and pcts[-1] == 99
    assert bytes(cpu.video[24 * 160:25 * 160:2]).startswith(b"C:\\>CTTY COM1")


def test_loader_reports_a_big_file_already_there():
    import os, re
    payload = os.urandom(70_000)
    fs = {"COMRADE.EXE": bytearray(payload)}
    rc, cpu, text = _run_loader_on_8086(payload, fs, "Zk")
    v = 0
    for c in re.search(rb"\+([A-P]{12})", text).group(1):
        v = (v << 4) | (c - 65)
    assert v >> 32 == sum(payload) & 0xFFFF and v & 0xFFFFFFFF == 70_000
    assert rc == 0 and bytes(fs["COMRADE.EXE"]) == payload


def test_loader_says_so_when_the_disk_fills_up():
    import os
    payload = os.urandom(40_000)
    blocks = [payload[i:i + printable.BLOCK] for i in range(0, len(payload), printable.BLOCK)]

    from x86mini import Cpu
    orig = Cpu.__init__

    def small_disk(self, *a, **k):
        orig(self, *a, **k)
        self.disk_room = 10_000
    Cpu.__init__ = small_disk
    try:
        rc, cpu, text = _run_loader_on_8086(payload, {}, "Z" + "".join(printable.encode(b) + "#y" for b in blocks) + ".")
    finally:
        Cpu.__init__ = orig
    assert text.endswith(b"?") and b"w" not in text
    assert bytes(cpu.video[24 * 160:25 * 160:2]).startswith(b"C:\\>CTTY COM1")


BIG = bytes(range(256)) * 280 + b"MZ big tail"        # 71,691 bytes: more than one segment


@pytest.mark.asyncio
async def test_bootstrap_sends_a_70k_exe_with_the_loader():
    cm, dos = await _console_link()
    try:
        res = await bootstrap.bootstrap(cm, BIG, window=8, agent_args="/B 9600", baud=9600)
        assert res["method"] == "loader" and bytes(dos.fs["COMRADE.EXE"]) == BIG
        assert "CLOAD.COM" not in dos.fs
    finally:
        await cm.stop()
        await dos.close()


@pytest.mark.asyncio
async def test_bootstrap_with_debug_joins_parts_for_a_70k_exe():
    cm, dos = await _console_link()
    try:
        res = await bootstrap.bootstrap(cm, BIG, window=8, method="debug")
        assert res["method"] == "debug" and bytes(dos.fs["COMRADE.EXE"]) == BIG
        assert not [n for n in dos.fs if n.startswith("COMRADE.B")]
    finally:
        await cm.stop()
        await dos.close()


def test_debug_parts():
    parts = bootstrap.debug_parts(BIG)
    assert [p for p, _ in parts] == ["COMRADE.B1", "COMRADE.B2"] and b"".join(d for _, d in parts) == BIG
    assert bootstrap.debug_parts(EXE) == [("COMRADE.BIN", EXE)]
