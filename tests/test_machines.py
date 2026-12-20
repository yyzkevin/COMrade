"""
One bridge, several DOS boxes: machines from the command line and machine_add, and every tool
routed by `machine`.
"""

import asyncio

import pytest

from comrade import server
from mock_dos import MockDos


def test_parse_endpoint():
    assert server.parse_endpoint("tcp:127.0.0.1:7001") == {"transport": "tcp", "host": "127.0.0.1", "port": 7001}
    assert server.parse_endpoint("10.0.0.5:2001")["port"] == 2001
    assert server.parse_endpoint("serial:/dev/ttyUSB0@9600") == {
        "transport": "serial", "device": "/dev/ttyUSB0", "baud": 9600}
    assert server.parse_endpoint("/dev/ttyS0", 57600)["baud"] == 57600
    assert server.parse_endpoint("COM3")["device"] == "COM3"
    with pytest.raises(ValueError):
        server.parse_endpoint("nonsense")


async def _wait_connected(name):
    for _ in range(100):
        ms = {m["name"]: m for m in (await server.machines_list())["machines"]}
        if ms.get(name, {}).get("connected"):
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{name} never connected")


@pytest.mark.asyncio
async def test_two_machines_routed_by_name():
    a = MockDos(machine="MOCK DOS A")
    b = MockDos(machine="MOCK DOS B")
    await a.start_server()
    await b.start_server()
    server.MACHINES.clear()
    server.MACHINES["a"] = {"transport": "tcp", "host": a.host, "port": a.port}
    async with server._lifespan(server.mcp):
        try:
            await _wait_connected("a")
            # One machine: `machine` may be left out.
            assert (await server.dos_status())["dos"]["machine"] == "MOCK DOS A"

            await server.machine_add(name="b", endpoint=f"tcp:{b.host}:{b.port}")
            await _wait_connected("b")
            # Two machines: it must be named.
            with pytest.raises(ValueError, match="several machines"):
                await server.dos_status()
            assert (await server.dos_status(machine="b"))["dos"]["machine"] == "MOCK DOS B"

            await server.file_write(path="C:\\X.TXT", data="on a", machine="a")
            await server.file_write(path="C:\\X.TXT", data="on b", machine="b")
            assert bytes(a.fs["C:\\X.TXT"]) == b"on a"
            assert bytes(b.fs["C:\\X.TXT"]) == b"on b"

            names = [m["name"] for m in (await server.machines_list())["machines"]]
            assert names == ["a", "b"]
            with pytest.raises(ValueError, match="no machine named"):
                await server.dos_status(machine="c")
            with pytest.raises(ValueError, match="already"):
                await server.machine_add(name="a", endpoint="tcp:127.0.0.1:1")

            await server.machine_remove(name="b")
            assert (await server.dos_status())["dos"]["machine"] == "MOCK DOS A"
        finally:
            server.MACHINES.clear()
            await a.close()
            await b.close()


@pytest.mark.asyncio
async def test_start_with_no_machines_then_add():
    a = MockDos(machine="MOCK DOS A")
    await a.start_server()
    server.MACHINES.clear()
    server.CONFIG["no_default"] = True
    try:
        async with server._lifespan(server.mcp):
            assert (await server.machines_list())["machines"] == []
            with pytest.raises((RuntimeError, ValueError), match="no machines"):
                await server.dos_status()
            await server.machine_add(name="a", endpoint=f"tcp:{a.host}:{a.port}")
            await _wait_connected("a")
            assert (await server.dos_status())["dos"]["machine"] == "MOCK DOS A"
    finally:
        server.CONFIG.pop("no_default", None)
        await a.close()
