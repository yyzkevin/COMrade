"""
Console mode and bootstrap: a DOS box with only CTTY COM1 on the line gets COMRADE.EXE typed in
through DEBUG and started, then answers like any other agent.
"""

import asyncio
import zlib

import pytest

from comrade import bootstrap, server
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
async def test_bootstrap_installs_and_starts_comrade():
    cm, dos = await _console_link()
    try:
        steps = []
        res = await bootstrap.bootstrap(cm, EXE, com=2, window=8, progress=steps.append)
        assert cm.connected.is_set() and cm.hello["machine"].startswith("MOCK DOS")
        assert bytes(dos.fs["COMRADE.EXE"]) == EXE
        assert "COMRADE.BIN" not in dos.fs
        assert dos.loaded_with == "COMRADE /COM2"
        assert res["lines_retyped"] == 0
        h = await cm.file_hash("COMRADE.EXE")             # the agent now answers normally
        assert h["crc32"] == zlib.crc32(EXE) & 0xFFFFFFFF
    finally:
        await cm.stop()
        await dos.close()


@pytest.mark.asyncio
async def test_bootstrap_retypes_lines_when_bytes_are_lost():
    cm, dos = await _console_link(drop_every=997)
    try:
        res = await bootstrap.bootstrap(cm, EXE[:2000], window=4, char_timeout=0.5)
        assert res["lines_retyped"] > 0
        assert bytes(dos.fs["COMRADE.EXE"]) == EXE[:2000]
    finally:
        await cm.stop()
        await dos.close()


@pytest.mark.asyncio
async def test_bootstrap_without_debug_says_so():
    cm, dos = await _console_link(has_debug=False)
    try:
        with pytest.raises(bootstrap.BootstrapError, match="no DEBUG"):
            await bootstrap.bootstrap(cm, EXE)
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
