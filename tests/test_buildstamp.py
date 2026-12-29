"""The build stamp: what a machine's COMRADE says of itself, the copy at hand, and which is newer."""
import os
import tempfile

from comrade import buildstamp, protocol

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXE = os.path.join(ROOT, "dist", "COMRADE.EXE")
NT = os.path.join(ROOT, "dist", "COMRADNT.EXE")


def _file(stamp: str, name: str = "COMRADE.EXE") -> str:
    d = tempfile.mkdtemp()
    p = os.path.join(d, name)
    with open(p, "wb") as f:
        f.write(b"MZ\x00\x01junk COMRADE/ not this one\x00" + stamp.encode() + b"\x00more\xff")
    return p


def test_parse_the_hello_string():
    b = buildstamp.parse("COMRADE/996d2cf3.20261229051826")
    assert b == {"agent": "COMRADE", "commit": "996d2cf3", "dirty": False, "built": "2026-12-29T05:18:26Z",
                 "stamp": 20261229051826, "text": "COMRADE/996d2cf3.20261229051826"}
    d = buildstamp.parse("COMRADE/0e98e11a-dirty.20261228184900")
    assert d["dirty"] and d["commit"] == "0e98e11a" and d["built"] == "2026-12-28T18:49:00Z"
    n = buildstamp.parse("COMRADNT/8f0b8260.20261228064658")
    assert n["agent"] == "COMRADNT" and n["commit"] == "8f0b8260"
    assert buildstamp.parse("COMRADE/nogit.20260101000000")["commit"] == "nogit"


def test_what_is_not_a_stamp():
    for t in (None, "", "COMRADE/run111", "COMRADE/996d2cf3", "COMRADE/996d2cf3.2026122905182",
              "COMRADE/996d2cf3.20261340051826", "DOSBOX/1.2", 12):
        assert buildstamp.parse(t) is None


def test_the_stamp_inside_the_files_in_dist():
    b = buildstamp.of_file(EXE)
    assert b and b["agent"] == "COMRADE" and len(b["commit"]) == 8 and b["built"].endswith("Z")
    assert buildstamp.of_file(EXE, "COMRADNT") is None           # (the DOS program's file is not the NT agent's)
    if os.path.isfile(NT):
        n = buildstamp.of_file(NT, "COMRADNT")
        assert n and n["agent"] == "COMRADNT"
    assert buildstamp.of_file(os.path.join(ROOT, "dist", "no-such.exe")) is None


def test_a_file_changed_is_read_again():
    p = _file("COMRADE/aaaaaaaa.20260101000000")
    assert buildstamp.of_file(p)["commit"] == "aaaaaaaa"
    with open(p, "wb") as f:
        f.write(b"x" * 300 + b"COMRADE/bbbbbbbb.20260202000000\x00")
    assert buildstamp.of_file(p)["commit"] == "bbbbbbbb"


def test_older_same_newer_and_nothing_to_compare():
    here = _file("COMRADE/bbbbbbbb.20261229051826")
    old = buildstamp.build("COMRADE/aaaaaaaa.20261227120000", here)
    assert old["older"] and not old["same"] and old["here"]["commit"] == "bbbbbbbb" and old["here"]["path"] == here
    assert "27 Dec 2026 12:00 UTC" in old["note"] and "29 Dec 2026 05:18 UTC" in old["note"]
    assert "$COMRADE_EXE" in old["note"] and "restart" in old["note"]
    same = buildstamp.build("COMRADE/bbbbbbbb.20261229051826", here)
    assert same["same"] and not same["older"] and "same" in same["note"]
    new = buildstamp.build("COMRADE/cccccccc.20261230000000", here)
    assert not new["older"] and not new["same"] and "newer than the one here" in new["note"]
    none = buildstamp.build("COMRADE/aaaaaaaa.20261227120000", os.path.join(os.path.dirname(here), "gone.exe"))
    assert none["here"] is None and not none["older"] and "no COMRADE.EXE here" in none["note"]
    assert buildstamp.build("COMRADE/run111", here) is None


def test_the_nt_agent_is_compared_with_its_own_file(monkeypatch=None):
    here = _file("COMRADNT/bbbbbbbb.20261229000000", "COMRADNT.EXE")
    b = buildstamp.build("COMRADNT/aaaaaaaa.20261228064658", here)
    assert b["older"] and "COMRADNT.EXE" in b["note"] and "$COMRADNT_EXE" in b["note"]
    # the DOS program's file says nothing of the NT agent
    assert buildstamp.build("COMRADNT/aaaaaaaa.20261228064658", _file("COMRADE/bbbbbbbb.20261229000000"))["here"] is None


def test_the_file_at_hand_by_environment():
    here = _file("COMRADE/bbbbbbbb.20261229051826")
    nt = os.path.join(os.path.dirname(here), "COMRADNT.EXE")
    with open(nt, "wb") as f:
        f.write(b"COMRADNT/dddddddd.20261229060000\x00")
    keep = {k: os.environ.get(k) for k in ("COMRADE_EXE", "COMRADNT_EXE")}
    try:
        os.environ["COMRADE_EXE"] = here
        os.environ.pop("COMRADNT_EXE", None)
        assert buildstamp.file_for("COMRADE") == here
        assert buildstamp.file_for("COMRADNT") == nt            # beside the other's
        assert buildstamp.older_note("COMRADE/aaaaaaaa.20261227120000")
        assert buildstamp.older_note("COMRADE/bbbbbbbb.20261229051826") is None
        assert buildstamp.older_note("COMRADE/run111") is None
    finally:
        for k, v in keep.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_a_refusal_from_an_older_copy_says_so():
    import pytest
    server = pytest.importorskip("comrade.server")
    here = _file("COMRADE/bbbbbbbb.20261229051826")
    keep = os.environ.get("COMRADE_EXE")
    os.environ["COMRADE_EXE"] = here

    class Cm:
        hello = {"machine": "COMRADE/aaaaaaaa.20261227120000"}
    try:
        bad = protocol.DosError(int(protocol.Status.BAD_ARGS))
        assert "27 Dec 2026" in server._older(Cm, bad)
        wrapped = RuntimeError("refused")
        wrapped.__cause__ = bad
        assert server._older(Cm, wrapped)
        assert server._older(Cm, protocol.DosError(int(protocol.Status.NOT_FOUND))) is None     # a file not there is not it
        Cm.hello = {"machine": "COMRADE/bbbbbbbb.20261229051826"}
        assert server._older(Cm, bad) is None                                                   # as new as the one here
        Cm.hello = None
        assert server._older(Cm, bad) is None
        assert server._build(Cm) is None
    finally:
        if keep is None:
            os.environ.pop("COMRADE_EXE", None)
        else:
            os.environ["COMRADE_EXE"] = keep


import asyncio
import json
import time

import pytest

from mock_dos import MockDos


async def _until(cond, secs=5.0):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if cond():
            return True
        await asyncio.sleep(0.02)
    return cond()


@pytest.mark.asyncio
async def test_the_tools_and_the_health_file_carry_the_build(tmp_path, monkeypatch):
    server = pytest.importorskip("comrade.server")
    here = _file("COMRADE/bbbbbbbb.20261229051826")
    monkeypatch.setenv("COMRADE_EXE", here)
    path = tmp_path / "health.json"
    monkeypatch.setenv("COMRADE_HEALTH_FILE", str(path))
    old = MockDos(machine="COMRADE/aaaaaaaa.20261227120000")
    cur = MockDos(machine="COMRADE/bbbbbbbb.20261229051826")
    plain = MockDos(machine="BOX")                           # an old COMRADE, or a stand-in: no stamp, no `build`
    for d in (old, cur, plain):
        await d.start_server()
    server.MACHINES.clear()
    for name, d in (("old", old), ("cur", cur), ("plain", plain)):
        server.MACHINES[name] = {"transport": "tcp", "host": d.host, "port": d.port}
    try:
        async with server._lifespan(server.mcp):
            assert await _until(lambda: all(m.cm.connected.is_set() for m in server._machines.values()))
            st = await server.dos_status(machine="old")
            assert st["build"]["older"] and st["build"]["commit"] == "aaaaaaaa"
            assert st["build"]["built"] == "2026-12-27T12:00:00Z" and st["build"]["here"]["commit"] == "bbbbbbbb"
            st = await server.dos_status(machine="cur")
            assert st["build"]["same"] and not st["build"]["older"]
            assert "build" not in await server.dos_status(machine="plain")
            by = {m["name"]: m for m in (await server.machines_list())["machines"]}
            assert by["old"]["build"]["older"] and not by["cur"]["build"]["older"] and "build" not in by["plain"]
            assert await _until(lambda: path.exists() and "build" in json.loads(path.read_text())["machines"]["old"], 3.0)
            doc = json.loads(path.read_text())["machines"]
            assert doc["old"]["build"]["older"] and doc["cur"]["build"]["same"] and "build" not in doc["plain"]
            up = await server.check_update(machine="old")
            assert up["update_available"] and up["build"]["older"]
            assert not (await server.check_update(machine="cur"))["update_available"]
    finally:
        server.MACHINES.clear()
        for d in (old, cur, plain):
            await d.close()
