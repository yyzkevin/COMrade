"""
One bridge, several DOS boxes: machines from the command line and machine_add, and every tool
routed by `machine`.
"""

import asyncio

import pytest

from comrade import server
from comrade.connection import Listener
from mock_dos import MockDos


def test_parse_endpoint():
    assert server.parse_endpoint("tcp:127.0.0.1:7001") == {"transport": "tcp", "host": "127.0.0.1", "port": 7001}
    assert server.parse_endpoint("10.0.0.5:2001")["port"] == 2001
    assert server.parse_endpoint("serial:/dev/ttyUSB0@9600") == {
        "transport": "serial", "device": "/dev/ttyUSB0", "baud": 9600}
    assert server.parse_endpoint("/dev/ttyS0", 57600)["baud"] == 57600
    assert server.parse_endpoint("COM3")["device"] == "COM3"
    # A serial line reached over TCP (an emulator's COM1 behind a local port): tcp by itself, the serial one of two routes.
    assert server.parse_endpoint("line:127.0.0.1:4501") == {"transport": "tcp", "host": "127.0.0.1", "port": 4501, "line": True}
    two = server.parse_endpoint("tcp:127.0.0.1:5000+line:127.0.0.1:4501")
    assert two["transport"] == "dual" and [r["port"] for r in two["routes"]] == [5000, 4501]
    for bad in ("tcp:1.2.3.4:1+tcp:1.2.3.4:2", "line:a:1+line:a:2"):
        with pytest.raises(ValueError):
            server.parse_endpoint(bad)
    assert server.parse_endpoint("listen:2001") == {"transport": "listen", "host": "0.0.0.0", "port": 2001}
    assert server.parse_endpoint("listen:127.0.0.1:2001")["host"] == "127.0.0.1"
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


def _free_port() -> int:
    import socket
    with socket.socket() as sk:
        sk.bind(("127.0.0.1", 0))
        return sk.getsockname()[1]


@pytest.mark.asyncio
async def test_listen_machine_agent_dials_in_and_parking_frees_the_port():
    """A machine on listen:PORT waits for the agent (COMRADE /connect) to dial
    in.  Releasing its link closes the listening socket, so the session that
    takes the link next can bind the port."""
    port = _free_port()
    agent = MockDos(machine="MOCK DIALER")
    server.MACHINES.clear()
    server.MACHINES["lab"] = {"transport": "listen", "host": "127.0.0.1", "port": port}
    async with server._lifespan(server.mcp):
        try:
            for _ in range(50):                   # the listener binds in the background
                try:
                    await agent.dial("127.0.0.1", port)
                    break
                except OSError:
                    await asyncio.sleep(0.05)
            await _wait_connected("lab")
            assert (await server.dos_status())["dos"]["machine"] == "MOCK DIALER"
            listing = (await server.machines_list())["machines"][0]
            assert listing["endpoint"] == f"listen:127.0.0.1:{port}"

            assert (await server.link_toggle())["action"] == "released"
            nxt = await Listener("127.0.0.1", port).start()   # the next owner can bind it
            await nxt.close()
        finally:
            await agent.close()
            server.MACHINES.clear()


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


def test_parse_two_routes():
    sp = server.parse_endpoint("listen:2001+serial:/dev/ttyUSB0@115200")
    assert sp == {"transport": "dual", "routes": [
        {"transport": "listen", "host": "0.0.0.0", "port": 2001},
        {"transport": "serial", "device": "/dev/ttyUSB0", "baud": 115200}]}
    assert server.parse_endpoint("serial:/dev/ttyS0+tcp:10.0.0.5:2001")["routes"][0]["transport"] == "tcp"
    for bad in ("tcp:a:1+tcp:b:2", "serial:/dev/a+serial:/dev/b", "listen:1+serial:/dev/a+tcp:b:2"):
        with pytest.raises(ValueError):
            server.parse_endpoint(bad)


@pytest.mark.asyncio
async def test_one_machine_two_routes_falls_back_to_serial(monkeypatch):
    """A machine over the network and its serial line: requests take the network while it answers, the serial
    line when it stops (the same request sent again there), and the network again once it's back."""
    from comrade import routes
    net = MockDos(machine="BOX")
    ser = MockDos(machine="BOX")
    await net.start_server()
    await ser.start_server()
    server.MACHINES.clear()
    # The "serial line" is a second TCP mock here: only the routing is under test.
    server.MACHINES["box"] = {"transport": "dual", "routes": [
        {"transport": "tcp", "host": net.host, "port": net.port},
        {"transport": "tcp", "host": ser.host, "port": ser.port}]}
    monkeypatch.setattr(routes, "DOWN_FOR", 1.0)
    try:
        async with server._lifespan(server.mcp):
            m = server._machines["box"]
            m.cm.net.op_timeout = m.cm.serial.op_timeout = 0.5
            await _wait_connected("box")
            for _ in range(100):
                if m.cm.serial.connected.is_set():
                    break
                await asyncio.sleep(0.05)
            st = await server.dos_status()
            assert st["route"] == f"tcp:{net.host}:{net.port}" and st["routes"][f"tcp:{ser.host}:{ser.port}"]["connected"]
            await m.cm.ping()
            assert m.cm.failovers == 0

            net.silent = True                            # the network stops answering
            await m.cm.ping()                            # answered on serial, after one miss
            assert m.cm.failovers == 1
            await m.cm.ping()                            # second miss: the network is left alone
            assert m.cm.failovers == 2 and m.cm.route() == f"tcp:{ser.host}:{ser.port}"
            await m.cm.ping()                            # straight to serial, no miss
            assert m.cm.failovers == 2

            net.silent = False
            await asyncio.sleep(1.1)                     # DOWN_FOR is up: the network again
            if not m.cm.net.connected.is_set():          # its silence may have dropped the link: reconnecting
                for _ in range(200):
                    if m.cm.net.connected.is_set():
                        break
                    await asyncio.sleep(0.05)
            await m.cm.ping()
            assert m.cm.route() == f"tcp:{net.host}:{net.port}"
    finally:
        await net.close()
        await ser.close()
        server.MACHINES.clear()
