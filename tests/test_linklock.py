"""Unit tests for the cross-process link lock (take-if-free ownership)."""

import asyncio
import os
import pathlib
import re
import sys
import time

import pytest

from comrade.linklock import LinkLock, _slug, fcntl


def test_slug_is_filesystem_safe_and_distinct():
    s = _slug("serial:/dev/ttyUSB0")
    assert re.fullmatch(r"[a-z0-9_]+", s)          # safe as a filename
    assert _slug("serial:/dev/ttyUSB0") == s       # deterministic
    assert _slug("tcp:127.0.0.1:7777") != s        # different target -> different lock


@pytest.mark.skipif(fcntl is None, reason="advisory locking needs POSIX fcntl")
def test_take_if_free_mutual_exclusion(tmp_path, monkeypatch):
    monkeypatch.setenv("COMRADE_LOCK_DIR", str(tmp_path))
    a = LinkLock.for_target("serial:/dev/ttyUSB0")
    b = LinkLock.for_target("serial:/dev/ttyUSB0")   # same cable

    assert a.try_acquire("session-A") is True
    assert a.held is True

    # A second session cannot take the link while A holds it, and can see who does.
    assert b.try_acquire("session-B") is False
    holder = b.read_holder()
    assert holder is not None
    assert holder["pid"] == os.getpid()
    assert holder["label"] == "session-A"
    assert holder["alive"] is True

    # Once A releases, B may take it (no stealing required, just hand-off).
    a.release()
    assert a.held is False
    assert b.try_acquire("session-B") is True
    b.release()


@pytest.mark.skipif(fcntl is None, reason="advisory locking needs POSIX fcntl")
def test_different_targets_do_not_collide(tmp_path, monkeypatch):
    monkeypatch.setenv("COMRADE_LOCK_DIR", str(tmp_path))
    a = LinkLock.for_target("serial:/dev/ttyUSB0")
    b = LinkLock.for_target("tcp:127.0.0.1:7777")    # a different box
    assert a.try_acquire() is True
    assert b.try_acquire() is True                    # no contention across boxes
    a.release()
    b.release()


def test_reacquire_after_release_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("COMRADE_LOCK_DIR", str(tmp_path))
    a = LinkLock.for_target("serial:/dev/ttyUSB0")
    assert a.try_acquire() is True
    assert a.try_acquire() is True                    # re-entrant while held
    a.release()
    assert a.try_acquire() is True                    # can grab again after release
    a.release()


def test_read_holder_is_none_when_free(tmp_path, monkeypatch):
    monkeypatch.setenv("COMRADE_LOCK_DIR", str(tmp_path))
    a = LinkLock.for_target("serial:/dev/ttyUSB0")
    assert a.read_holder() is None                    # no lock file yet -> free


# --- server-level ownership gating -----------------------------------------

@pytest.mark.skipif(fcntl is None, reason="advisory locking needs POSIX fcntl")
async def test_server_parks_and_toggles(tmp_path, monkeypatch):
    """A parked session refuses box ops; link_toggle takes a free link, and
    releasing hands it back."""
    monkeypatch.setenv("COMRADE_LOCK_DIR", str(tmp_path))
    from comrade import server
    from comrade.connection import ConnectionManager

    # Don't actually open a cable when the session goes active.
    async def _noop(self, *a, **k):
        pass
    monkeypatch.setattr(ConnectionManager, "start", _noop)
    monkeypatch.setattr(ConnectionManager, "stop", _noop)

    cm = ConnectionManager()
    lock = LinkLock.for_target("serial:/dev/ttyUSB0")
    monkeypatch.setitem(server._state, "cm", cm)
    monkeypatch.setitem(server._state, "lock", lock)
    monkeypatch.setitem(server._state, "active", False)

    # Parked: a box-touching tool is gated with a clear message.
    with pytest.raises(RuntimeError, match="PARKED"):
        server._cm()
    assert (await server.link_status())["active"] is False

    # Toggle on: the link is free, so we take it.
    res = await server.link_toggle()
    assert res["active"] is True and res["action"] == "acquired"
    assert server._cm() is cm                          # box ops now allowed

    # A *second* session (separate lock, same target) is blocked, not stealing.
    other = LinkLock.for_target("serial:/dev/ttyUSB0")
    assert other.try_acquire("intruder") is False

    # Toggle off: release hands the cable back.
    res = await server.link_toggle()
    assert res["active"] is False and res["action"] == "released"
    assert other.try_acquire("intruder") is True       # now free for the next session
    other.release()


# --- takeover requests (force) -------------------------------------------------

def test_takeover_request_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("COMRADE_LOCK_DIR", str(tmp_path))
    a = LinkLock.for_target("serial:/dev/ttyUSB0")
    assert a.read_request() is None
    req = a.request_takeover("taker", grace=2, margin=1)
    got = a.read_request()
    assert got["nonce"] == req["nonce"]
    assert got["pid"] == os.getpid() and got["label"] == "taker"
    a.withdraw_request("not-mine")                     # someone else's nonce: kept
    assert a.read_request() is not None
    a.withdraw_request(req["nonce"])
    assert a.read_request() is None


def test_lapsed_or_garbage_request_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setenv("COMRADE_LOCK_DIR", str(tmp_path))
    a = LinkLock.for_target("serial:/dev/ttyUSB0")
    a.request_takeover("taker", grace=0, margin=0)
    time.sleep(0.01)
    assert a.read_request() is None                    # lapsed
    with open(a.req_path, "w") as fh:
        fh.write("not json")
    assert a.read_request() is None                    # unreadable


# A second, real process owns the link while this test process forces it.  The
# holder runs the actual server code (watcher, in-flight accounting, park), with
# the cable stubbed out; `mode` picks what it is doing when the request lands.
_HOLDER = r'''
import asyncio, sys, time
from comrade import server
from comrade.connection import ConnectionManager
from comrade.linklock import LinkLock

mode, op_secs = sys.argv[1], float(sys.argv[2])

async def _noop(self, *a, **k):
    pass
ConnectionManager.start = _noop
ConnectionManager.stop = _noop

@server._box_op(critical=(mode == "critical"))
async def long_op():
    t_end = time.time() + op_secs
    while time.time() < t_end and server._state["active"]:
        await asyncio.sleep(0.02)
    if not server._state["active"]:
        raise ConnectionError("serial stream not open")   # what a cut op sees
    return "finished"

async def main():
    server._state.update(cm=ConnectionManager(),
                         lock=LinkLock.for_target("serial:/dev/ttyTEST"))
    assert server._state["lock"].try_acquire("holder")
    await server._go_active()
    print("READY", flush=True)
    if mode != "idle":
        try:
            print("OP", await long_op(), flush=True)
        except Exception as exc:
            print("OPERR", exc, flush=True)
    while server._state["active"]:
        await asyncio.sleep(0.05)
    print("PARKED", flush=True)

asyncio.run(main())
'''

_TARGET = "serial:/dev/ttyTEST"


async def _spawn_holder(tmp_path, mode, op_secs=0.0):
    env = dict(os.environ, COMRADE_LOCK_DIR=str(tmp_path))
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _HOLDER, mode, str(op_secs), env=env,
        cwd=str(pathlib.Path(__file__).resolve().parent.parent),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    assert await _line(proc, 20) == "READY"
    return proc


async def _line(proc, timeout=10.0) -> str:
    return (await asyncio.wait_for(proc.stdout.readline(), timeout)).decode().strip()


async def _reap(proc):
    """End the holder; it may already have exited on its own after parking."""
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    await proc.wait()


async def _noop(self, *a, **k):
    pass


@pytest.fixture
def requester(tmp_path, monkeypatch):
    """This process as a parked session pointed at the holder's link."""
    monkeypatch.setenv("COMRADE_LOCK_DIR", str(tmp_path))
    from comrade import server
    from comrade.connection import ConnectionManager
    monkeypatch.setattr(ConnectionManager, "start", _noop)
    monkeypatch.setattr(ConnectionManager, "stop", _noop)
    for key, val in (("cm", ConnectionManager()), ("lock", LinkLock.for_target(_TARGET)),
                     ("active", False), ("inflight", 0), ("critical", 0),
                     ("watch", None), ("preempted_by", None)):
        monkeypatch.setitem(server._state, key, val)
    return server


async def _force(server, grace):
    t0 = time.monotonic()
    res = await server.link_toggle(force=True, grace=grace)
    return res, time.monotonic() - t0


@pytest.mark.skipif(fcntl is None, reason="advisory locking needs POSIX fcntl")
async def test_force_takes_from_idle_holder(tmp_path, requester):
    server = requester
    proc = await _spawn_holder(tmp_path, "idle")
    try:
        res, dt = await _force(server, grace=5)
        assert res["action"] == "taken" and res["forced"] is True
        assert res["from"]["label"] == "holder"
        assert dt < 2.0                                  # no in-flight work: prompt
        assert await _line(proc) == "PARKED"
        assert server._state["active"] is True
    finally:
        await server._go_parked()
        await _reap(proc)


@pytest.mark.skipif(fcntl is None, reason="advisory locking needs POSIX fcntl")
async def test_force_cuts_a_long_read_after_grace(tmp_path, requester):
    server = requester
    proc = await _spawn_holder(tmp_path, "busy", op_secs=30)
    try:
        res, dt = await _force(server, grace=1)
        assert res["action"] == "taken"
        assert 0.9 <= dt < 3.0                           # waited out the grace, no more
        err = await _line(proc)
        assert err.startswith("OPERR") and "taken by force" in err
        assert await _line(proc) == "PARKED"
    finally:
        await server._go_parked()
        await _reap(proc)


@pytest.mark.skipif(fcntl is None, reason="advisory locking needs POSIX fcntl")
async def test_force_lets_a_short_op_finish(tmp_path, requester):
    server = requester
    proc = await _spawn_holder(tmp_path, "busy", op_secs=1.5)
    try:
        res, dt = await _force(server, grace=10)
        assert res["action"] == "taken"
        assert 1.2 <= dt < 3.5                           # handed over when the op ended
        assert await _line(proc) == "OP finished"
        assert await _line(proc) == "PARKED"
    finally:
        await server._go_parked()
        await _reap(proc)


@pytest.mark.skipif(fcntl is None, reason="advisory locking needs POSIX fcntl")
async def test_force_never_cuts_a_write(tmp_path, requester):
    server = requester
    proc = await _spawn_holder(tmp_path, "critical", op_secs=2)
    try:
        res, dt = await _force(server, grace=0)          # grace 0 still waits for a write
        assert res["action"] == "taken"
        assert dt >= 1.7
        assert await _line(proc) == "OP finished"
        assert await _line(proc) == "PARKED"
    finally:
        await server._go_parked()
        await _reap(proc)


@pytest.mark.skipif(fcntl is None, reason="advisory locking needs POSIX fcntl")
async def test_force_gives_up_on_a_long_write_and_holder_keeps_link(
        tmp_path, requester, monkeypatch):
    server = requester
    monkeypatch.setattr(server, "_TAKEOVER_MARGIN", 1.5)
    proc = await _spawn_holder(tmp_path, "critical", op_secs=3)
    try:
        res, dt = await _force(server, grace=0)
        assert res["action"] == "blocked" and res["held_by"]["label"] == "holder"
        assert 1.4 <= dt < 3.0
        assert server._state["active"] is False
        assert server._state["lock"].read_request() is None     # request withdrawn
        assert await _line(proc) == "OP finished"
        await asyncio.sleep(0.6)                         # past a few watcher polls
        probe = LinkLock.for_target(_TARGET)
        assert probe.try_acquire("probe") is False       # holder kept the link
    finally:
        await _reap(proc)


@pytest.mark.skipif(fcntl is None, reason="advisory locking needs POSIX fcntl")
async def test_force_on_an_owner_changes_nothing(requester):
    server = requester
    assert (await server.link_toggle())["action"] == "acquired"
    try:
        res = await server.link_toggle(force=True)
        assert res["action"] == "noop" and server._state["active"] is True
    finally:
        await server._go_parked()
