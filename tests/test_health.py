"""
test_health.py - the bridge knows whether COMRADE answers on a link, and how fast.

From the requests the tools make, and from one PING of its own when the link has been idle (connection.py,
HEALTH_IDLE): never beside a request in flight, never into a DOS prompt, and a link that stops answering is
found out and dropped. The server shows it per route (machines_list, dos_status) and writes it to
COMRADE_HEALTH_FILE for a host program.
"""

import asyncio
import json
import os
import time

import pytest

from comrade.connection import ConnectionManager
from comrade.protocol import Op
from mock_console import MockConsoleDos
from mock_dos import MockDos


class CountingDos(MockDos):
    """Counts the PINGs it gets, and can take its time over a screen."""
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.pings, self.slow = 0, 0.0

    async def _dispatch(self, op, rid, p):
        if op == Op.PING:
            self.pings += 1
        if op == Op.SCREEN_GET and self.slow:
            await asyncio.sleep(self.slow)
        await super()._dispatch(op, rid, p)


def _quick(cm, idle=0.3):
    cm.health_idle, cm.health_wait, cm.health_retry = idle, 0.3, 0.2
    return cm


async def _until(cond, secs=5.0):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if cond():
            return True
        await asyncio.sleep(0.02)
    return cond()


@pytest.mark.asyncio
async def test_idle_link_is_asked_and_its_round_trip_kept():
    dos = await CountingDos().start_server()
    cm = _quick(ConnectionManager(op_timeout=2.0))
    try:
        await cm.start(dos.open_stream)
        assert cm.connected.is_set()
        first = dos.pings                                   # the probe that brought the link up
        assert await _until(lambda: cm.health_pings >= 2)    # nobody asks: the bridge does, again and again
        assert await _until(lambda: dos.pings >= first + 2)   # (counted when sent here, when received there)
        h = cm.health()
        assert h["state"] == "ok" and h["misses"] == 0
        assert h["ms"] is not None and 0 <= h["ms"] < 300
        assert time.time() - h["at"] < 1.0
        assert cm.status()["health"]["state"] == "ok"
    finally:
        await cm.stop()
        await dos.close()


@pytest.mark.asyncio
async def test_no_ping_of_its_own_while_requests_flow():
    dos = await CountingDos().start_server()
    cm = _quick(ConnectionManager(op_timeout=2.0))
    try:
        await cm.start(dos.open_stream)
        end = time.monotonic() + 1.0
        while time.monotonic() < end:                       # a tool at work: something every 100 ms
            await cm.get_screen()
            await asyncio.sleep(0.1)
        assert cm.health_pings == 0
        h = cm.health()
        assert h["state"] == "ok" and h["ms"] is not None and time.time() - h["at"] < 0.5
    finally:
        await cm.stop()
        await dos.close()


@pytest.mark.asyncio
async def test_no_ping_beside_a_request_in_flight():
    dos = await CountingDos().start_server()
    dos.slow = 1.0                                          # one request that takes a second to answer
    cm = _quick(ConnectionManager(op_timeout=3.0))
    try:
        await cm.start(dos.open_stream)
        before = dos.pings
        await cm.get_screen()                               # idle (0.3 s) passes three times over meanwhile
        assert cm.health_pings == 0 and dos.pings == before
        assert await _until(lambda: cm.health_pings >= 1)    # and once it is answered and quiet, it asks again
    finally:
        await cm.stop()
        await dos.close()


@pytest.mark.asyncio
async def test_lost_after_two_misses_and_back_again():
    dos = await CountingDos().start_server()
    cm = _quick(ConnectionManager(op_timeout=1.0))
    try:
        await cm.start(dos.open_stream)
        assert cm.health()["state"] == "ok"
        dos.silent = True                                   # switched off, or its cable pulled: the stream stays open
        assert await _until(lambda: cm.health()["misses"] == 1, 3.0)
        assert cm.health()["state"] == "ok"                 # one miss is asked again before it counts
        assert await _until(lambda: cm.drops == 1, 3.0)      # the second: the link is dropped
        assert await _until(lambda: cm.health()["state"] == "lost", 1.0)
        lost = cm.health()
        assert lost["at"] is not None and lost["since"] >= lost["at"]
        dos.silent = False                                  # back: the reconnect loop finds it
        assert await _until(lambda: cm.health()["state"] == "ok", 8.0)
        assert cm.health()["misses"] == 0
    finally:
        await cm.stop()
        await dos.close()


@pytest.mark.asyncio
async def test_a_link_that_never_answered_is_none_and_gets_no_ping():
    async def nobody():
        raise ConnectionRefusedError("nothing there")
    cm = _quick(ConnectionManager(op_timeout=0.5))
    try:
        await cm.start(nobody)
        await asyncio.sleep(0.8)
        h = cm.health()
        assert h == {"state": "none", "ms": None, "at": None, "since": h["since"], "misses": 0}
        assert cm.health_pings == 0                          # (the reconnect loop is what asks a link that is down)
    finally:
        await cm.stop()


@pytest.mark.asyncio
async def test_a_dos_prompt_on_the_line_is_never_pinged():
    dos = MockConsoleDos()
    await dos.start_server()
    cm = _quick(ConnectionManager(op_timeout=1.0))
    try:
        await cm.start(dos.open_stream)
        assert await _until(lambda: cm.console_mode, 8.0)
        got = dos.received
        await asyncio.sleep(1.0)                             # idle three times over
        assert cm.health_pings == 0 and dos.received == got   # not one byte typed at the prompt
        assert cm.health()["state"] == "console"
    finally:
        await cm.stop()
        await dos.close()


# ---- the server: per route in the tools, and the file ----

@pytest.mark.asyncio
async def test_machines_list_and_the_health_file(tmp_path, monkeypatch):
    server = pytest.importorskip("comrade.server")
    net, ser = CountingDos(machine="BOX"), CountingDos(machine="BOX")
    await net.start_server()
    await ser.start_server()
    path = tmp_path / "health.json"
    monkeypatch.setenv("COMRADE_HEALTH_FILE", str(path))
    server.MACHINES.clear()
    server.MACHINES["box"] = {"transport": "dual", "routes": [
        {"transport": "tcp", "host": net.host, "port": net.port},
        {"transport": "tcp", "host": ser.host, "port": ser.port, "line": True}]}
    try:
        async with server._lifespan(server.mcp):
            m = server._machines["box"]
            for cm in (m.cm.net, m.cm.serial):
                _quick(cm)
            assert await _until(lambda: m.cm.net.connected.is_set() and m.cm.serial.connected.is_set())
            assert m.channels() == ["network", "serial"]
            h = m.health()
            assert h["held"] and h["route"] == "network"
            assert h["routes"]["network"]["state"] == "ok" and h["routes"]["serial"]["state"] == "ok"
            st = await server.dos_status()
            assert st["health"]["routes"]["serial"]["state"] == "ok"
            assert (await server.machines_list())["machines"][0]["health"]["route"] == "network"

            assert await _until(path.exists, 3.0)
            doc = json.loads(path.read_text())
            assert doc["machines"]["box"]["routes"]["network"]["state"] == "ok" and time.time() - doc["at"] < 5

            net.silent = True                                # the network route stops answering; nobody asks anything
            assert await _until(lambda: m.health()["routes"]["network"]["state"] == "lost", 6.0)
            assert m.health()["route"] == "serial" and m.health()["routes"]["serial"]["state"] == "ok"
            assert await _until(lambda: json.loads(path.read_text())["machines"]["box"]["route"] == "serial", 3.0)

            await m.go_parked()                              # another session has the link: nothing is known here
            assert m.health() == {"held": False, "route": None, "routes": {}}
        assert not path.exists()                             # gone with the bridge
    finally:
        server.MACHINES.clear()
        await net.close()
        await ser.close()


@pytest.mark.asyncio
async def test_no_health_file_without_the_variable(tmp_path, monkeypatch):
    server = pytest.importorskip("comrade.server")
    monkeypatch.delenv("COMRADE_HEALTH_FILE", raising=False)
    monkeypatch.chdir(tmp_path)
    dos = await CountingDos().start_server()
    server.MACHINES.clear()
    server.MACHINES["box"] = {"transport": "tcp", "host": dos.host, "port": dos.port}
    try:
        async with server._lifespan(server.mcp):
            await asyncio.sleep(0.3)
            assert server._machines["box"].health()["routes"]["network"]["state"] in ("ok", "none")
            assert [f for f in os.listdir(tmp_path) if not f.endswith(".lock")] == []   # (the link's lock file may be here)
    finally:
        server.MACHINES.clear()
        await dos.close()
