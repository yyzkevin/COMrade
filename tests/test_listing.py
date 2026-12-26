"""
--machines-from: machines that come and go by a command's list, and several sessions sharing them.
"""

import asyncio

import pytest
import pytest_asyncio

from comrade import server
from mock_dos import MockDos


@pytest_asyncio.fixture
async def listed(tmp_path, monkeypatch):
    f = tmp_path / "list"
    f.write_text("")
    server.MACHINES.clear()
    monkeypatch.setitem(server.CONFIG, "machines_from", f"cat {f}")
    monkeypatch.setitem(server.CONFIG, "no_default", True)
    monkeypatch.setattr(server, "_LIST_AGE", 0.0)
    monkeypatch.setattr(server, "_IDLE_RELEASE", 0.5)
    async with server._lifespan(server.mcp):
        yield f


async def test_a_machine_started_later_is_simply_there(listed):
    a, b = MockDos(machine="A"), MockDos(machine="B")
    await a.start_server()
    await b.start_server()
    try:
        with pytest.raises(RuntimeError, match="no machines"):
            await server.run_command(command="ver")
        listed.write_text(f"one=tcp:{a.host}:{a.port}\n\nbroken line\nbad=nonsense\n")
        assert (await server.dos_status(machine="one"))["dos"]["machine"] == "A"
        await server.file_write(path="C:\\X", data="hi")              # the only one: no name needed
        assert [m["name"] for m in (await server.machines_list())["machines"]] == ["one"]
        # It moved to another port (an emulator turned off and on), and a second one came.
        listed.write_text(f"one=tcp:{b.host}:{b.port}\ntwo=tcp:{a.host}:{a.port}\n")
        assert (await server.dos_status(machine="one"))["dos"]["machine"] == "B"
        assert (await server.dos_status(machine="two"))["dos"]["machine"] == "A"
        # One added by hand stays when the list doesn't have it.
        await server.machine_add(name="mine", endpoint="tcp:127.0.0.1:1")
        listed.write_text("")
        assert [m["name"] for m in (await server.machines_list())["machines"]] == ["mine"]
    finally:
        await a.close()
        await b.close()


async def test_a_failing_command_changes_nothing(listed, monkeypatch):
    listed.write_text("one=tcp:127.0.0.1:1\n")
    await server.machines_list()
    monkeypatch.setitem(server.CONFIG, "machines_from", "exit 3")
    assert [m["name"] for m in (await server.machines_list())["machines"]] == ["one"]


async def test_the_link_is_borrowed(listed, monkeypatch):
    """Taken by the tool that needs it, kept a little while, let go when idle, or at once when another session waits."""
    a = MockDos(machine="A")
    await a.start_server()
    try:
        listed.write_text(f"one=tcp:{a.host}:{a.port}\n")
        await server.machines_list()
        m = server._machines["one"]
        await server.file_write(path="C:\\X", data="hi")
        assert m.active
        await asyncio.sleep(1)
        assert not m.active
        # Another session: its tool waits for this one's, and this one lets go when it is done.
        other = server.Machine("one", m.spec, listed=m.listed)
        monkeypatch.setattr(server, "_IDLE_RELEASE", 60)
        await server.file_write(path="C:\\X", data="hi")
        assert m.active
        other.lock.want = lambda: open(other.lock.path + ".want", "w").write("1")     # (another process's pid)
        await other.use(5)
        assert other.active and not m.active
        # Busy there: said after a while, not taken away.
        other.inflight = 1
        await m.use(0.5)
        with pytest.raises(RuntimeError, match="PARKED.*busy there"):
            m.gate()
        await other.stop()
        await m.use(1)
        assert m.active and (await server.dos_status())["connected"]
        # link_toggle keeps it.
        assert (await server.link_toggle())["action"] == "acquired" and m.pinned
        assert (await server.link_toggle())["action"] == "released" and not m.active
    finally:
        await a.close()
