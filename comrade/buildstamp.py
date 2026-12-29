"""Which COMRADE is that? The build stamp a machine's COMRADE gives in HELLO, the stamp of the file this
bridge has at hand, and which of the two is newer.

build.sh stamps every build "<8 hex of the source commit>[-dirty].<UTC time, YYYYMMDDHHMMSS>" and the agent
says it in HELLO behind its name: "COMRADE/996d2cf3.20261229051826" (the DOS program, COMRADE.EXE) or
"COMRADNT/8f0b8260.20261228064658" (the Windows NT one, COMRADNT.EXE). The same text is inside the file, so
the copy a bridge carries can be read without running it.

Two copies are compared by build time: the commit says which source, but only the time has an order. A
machine whose copy is older gets `older: true` and a sentence saying what to do; one that is as new, newer,
or that cannot be told (no file here, a stamp of another form) gets nothing alarming.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone

_STAMP = re.compile(r"(COMRADE|COMRADNT)/([0-9a-f]{4,16}|nogit)(-dirty)?\.(\d{14})(?!\d)")
_STAMP_B = re.compile(rb"(COMRADE|COMRADNT)/([0-9a-f]{4,16}|nogit)(-dirty)?\.(\d{14})(?!\d)")

_FILE = {"COMRADE": "COMRADE.EXE", "COMRADNT": "COMRADNT.EXE"}
_ENV = {"COMRADE": "COMRADE_EXE", "COMRADNT": "COMRADNT_EXE"}

_cache: dict[tuple[str, str], tuple[tuple[float, int], dict | None]] = {}


def _when(digits: str) -> datetime | None:
    try:
        return datetime.strptime(digits, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _made(name: str, commit: str, dirty, digits: str) -> dict | None:
    at = _when(digits)
    if at is None:
        return None
    return {"agent": name, "commit": commit, "dirty": bool(dirty),
            "built": at.strftime("%Y-%m-%dT%H:%M:%SZ"), "stamp": int(digits),
            "text": f"{name}/{commit}{'-dirty' if dirty else ''}.{digits}"}


def parse(text) -> dict | None:
    """The stamp in a HELLO machine string (or any text that holds one): {agent, commit, dirty, built, stamp,
    text}; None when there is none (an old COMRADE said only "COMRADE/<hash>", another program answered)."""
    if not isinstance(text, str):
        return None
    m = _STAMP.search(text)
    return _made(m.group(1), m.group(2), m.group(3), m.group(4)) if m else None


def of_file(path: str, agent: str = "COMRADE") -> dict | None:
    """The stamp inside a COMRADE.EXE or COMRADNT.EXE on this side; None when the file is not there or holds none.
    (COMRADE.EXE carries the DOS program and the Windows device in one file; the stamp is the DOS program's.)"""
    try:
        st = os.stat(path)
        key = (st.st_mtime, st.st_size)
        hit = _cache.get((path, agent))
        if hit and hit[0] == key:
            return hit[1]
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None
    found = None
    for m in _STAMP_B.finditer(data):
        if m.group(1).decode() == agent:
            found = _made(agent, m.group(2).decode(), m.group(3), m.group(4).decode())
            if found:
                break
    _cache[(path, agent)] = (key, found)
    return found


def file_for(agent: str = "COMRADE") -> str | None:
    """The file of that agent this bridge has at hand: $COMRADE_EXE (or $COMRADNT_EXE), else the one beside the
    other's, else dist/ next to the package or in the working directory."""
    name = _FILE.get(agent)
    if not name:
        return None
    here = os.path.dirname(os.path.abspath(__file__))
    cands = [os.environ.get(_ENV[agent])]
    other = os.environ.get(_ENV["COMRADNT" if agent == "COMRADE" else "COMRADE"])
    if other:
        cands.append(os.path.join(os.path.dirname(other), name))
    cands += [os.path.join(os.path.dirname(here), "dist", name), os.path.join(here, "dist", name),
              os.path.join(os.getcwd(), "dist", name)]
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None


def _plain(b: dict) -> str:
    at = datetime.strptime(b["built"], "%Y-%m-%dT%H:%M:%SZ")
    return f"{at.day} {at.strftime('%b %Y %H:%M')} UTC"


def build(machine_text, path: str | None = None) -> dict | None:
    """What a machine's HELLO says of its COMRADE, beside the copy here:

        {agent, commit, built, text,                       the machine's
         here: {commit, built, text, path} | None,         this bridge's file, when there is one
         same: bool, older: bool, note: str}               older: the machine's was built before the one here

    None when the machine gave no stamp. `path` names the file to compare with (default: file_for)."""
    mine = parse(machine_text)
    if mine is None:
        return None
    out = {k: mine[k] for k in ("agent", "commit", "built", "text")}
    if mine["dirty"]:
        out["dirty"] = True
    path = path or file_for(mine["agent"])
    here = of_file(path, mine["agent"]) if path else None
    out["here"] = ({"commit": here["commit"], "built": here["built"], "text": here["text"], "path": path}
                   if here else None)
    out["same"] = bool(here and here["stamp"] == mine["stamp"] and here["commit"] == mine["commit"])
    out["older"] = bool(here and mine["stamp"] < here["stamp"])
    if out["older"]:
        var = "$" + _ENV[mine["agent"]]
        out["note"] = (f"this machine's {_FILE[mine['agent']]} was built {_plain(mine)} (source {mine['commit']}), "
                       f"the one here {_plain(here)} (source {here['commit']}): what was added since is not on the "
                       f"machine. Copy {var} ({path}) onto it again and restart it to get the newer one.")
    elif out["same"]:
        out["note"] = f"the machine has the same {_FILE[mine['agent']]} as the one here (built {_plain(mine)})"
    elif here:
        out["note"] = (f"the machine's {_FILE[mine['agent']]} (built {_plain(mine)}) is newer than the one here "
                       f"(built {_plain(here)})")
    else:
        out["note"] = f"built {_plain(mine)} from source {mine['commit']}; no {_FILE[mine['agent']]} here to compare with"
    return out


def older_note(machine_text) -> str | None:
    """The sentence for an error message: set only when the machine's copy is older than the one here."""
    b = build(machine_text)
    return b["note"] if b and b["older"] else None
