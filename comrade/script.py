"""
script.py - a sequence of steps in Windows, run by the bridge without the model in between.

The model's turn is the slow part of driving a machine: a look, a thought, a key, a look. A script is the
whole sequence as plain data (a JSON list of steps): type keys, click a button by its name, wait for a window
to come or go, do something else if it doesn't. The bridge runs it against COMRADE's device in Windows
(comrade/windows.py: the window list, a window's controls, the device's own wait) and gives the model one
short report at the end, or at the step it got stuck on. doc/SCRIPTS.md has the format.

Nothing in a script is code: every step is one of the kinds in KINDS, with the fields validate() allows.
"""

from __future__ import annotations

import asyncio
import json
import time

from . import protocol, windows
from .screens import strokes

KINDS = ("keys", "click", "set", "wait", "sleep", "check", "read", "label", "goto", "stop")
WAITS = ("window", "window_gone", "control")

MAX_STEPS = 200             # steps a script runs unless it says otherwise
HARD_STEPS = 2000
MAX_SECONDS = 120.0
HARD_SECONDS = 1800.0
MAX_LIST = 500              # steps a script may hold, nested ones counted
GOTO_MAX = 20               # times one goto may jump
WAIT_SECONDS = 10.0
POLL = 0.25                 # between looks, when the device can't wait by itself

_FIELDS = {
    "keys": {"keys", "pause"},
    "click": {"window", "control", "cls", "id", "after", "nth", "exact", "x", "y", "button", "double"},
    "set": {"window", "control", "cls", "id", "after", "nth", "exact", "text", "clear"},
    "wait": {"for", "text", "cls", "stages", "timeout", "else", "fail"},
    "sleep": {"seconds"},
    "check": {"window", "control", "cls", "id", "after", "nth", "exact", "then", "else"},
    "read": {"window", "exact", "as"},
    "label": {"name"},
    "goto": {"label", "max"},
    "stop": {"message", "ok"},
}


class ScriptError(ValueError):
    """The script itself is wrong: found before anything is done to the machine."""


class _Stuck(Exception):
    def __init__(self, why: str):
        super().__init__(why)
        self.why = why


class _Stop(Exception):
    def __init__(self, message: str, ok: bool):
        super().__init__(message)
        self.message, self.ok = message, ok


class _Goto(Exception):
    def __init__(self, label: str):
        super().__init__(label)
        self.label = label


def plain(s) -> str:
    """A title or a control's text as it is compared: no accelerator marks (&Apply is Apply, && is &), no case,
    no space at its ends, no dots after it (Properties... is Properties)."""
    out, s, i = [], str(s or ""), 0
    while i < len(s):
        if s[i] == "&":
            if s[i + 1:i + 2] == "&":
                out.append("&")
                i += 1
            i += 1
            continue
        out.append(s[i])
        i += 1
    return "".join(out).strip().rstrip(".").strip().casefold()


def same(have, want, exact: bool = False) -> bool:
    h, w = plain(have), plain(want)
    return h == w if exact else (w in h if w else not h)


def load(source) -> list:
    """A script from JSON text, or as it is when it is already a list. {"steps": [...]} is taken too."""
    if isinstance(source, (str, bytes, bytearray)):
        try:
            source = json.loads(source)
        except ValueError as exc:
            raise ScriptError(f"the script isn't JSON: {exc}") from exc
    if isinstance(source, dict) and isinstance(source.get("steps"), list):
        source = source["steps"]
    if not isinstance(source, list):
        raise ScriptError("a script is a list of steps")
    return source


def validate(steps) -> dict:
    """Check a script before it runs. Returns its labels (name -> index in the top list)."""
    steps = load(steps)
    count = [0]
    labels: dict = {}
    gotos: list = []

    def num(st, key, where, low=0.0, high=HARD_SECONDS):
        v = st.get(key)
        if v is None:
            return
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not (low <= v <= high):
            raise ScriptError(f"step {where}: {key} is a number from {low:g} to {high:g}")

    def target(st, where, need=True):
        has = [k for k in ("control", "id", "after") if st.get(k) is not None]
        if "x" in st or "y" in st:
            if has or st.get("window") is not None:
                raise ScriptError(f"step {where}: give x and y, or a window and a control, not both")
            for k in ("x", "y"):
                if isinstance(st.get(k), bool) or not isinstance(st.get(k), int) or st[k] < 0:
                    raise ScriptError(f"step {where}: x and y are both whole numbers of pixels")
            return
        if need and not has and st.get("cls") is None:
            raise ScriptError(f"step {where}: which control? give control (its text), id, after (the label before it) or cls")
        if st.get("nth") is not None and (isinstance(st["nth"], bool) or not isinstance(st["nth"], int) or st["nth"] < 1):
            raise ScriptError(f"step {where}: nth counts from 1")
        if st.get("id") is not None and (isinstance(st["id"], bool) or not isinstance(st["id"], int)):
            raise ScriptError(f"step {where}: id is a control's number")

    def walk(lst, path, top):
        if not isinstance(lst, list):
            raise ScriptError(f"step {path or 'list'}: steps are a list")
        for i, st in enumerate(lst):
            where = f"{path}{i + 1}"
            count[0] += 1
            if count[0] > MAX_LIST:
                raise ScriptError(f"a script holds at most {MAX_LIST} steps")
            if not isinstance(st, dict) or st.get("do") not in KINDS:
                raise ScriptError(f"step {where}: \"do\" is one of {', '.join(KINDS)}")
            do = st["do"]
            extra = set(st) - _FIELDS[do] - {"do", "note"}
            if extra:
                raise ScriptError(f"step {where} ({do}): doesn't take {', '.join(sorted(extra))}")
            if do == "keys":
                if not isinstance(st.get("keys"), str) or not st["keys"]:
                    raise ScriptError(f"step {where}: keys is the text and keys to type, like \"192.168.0.5{{Tab}}\"")
                try:
                    strokes.parse(st["keys"])
                except Exception as exc:        # noqa: BLE001 -- whatever the key grammar says
                    raise ScriptError(f"step {where}: {exc}") from exc
                num(st, "pause", where, 0, 10)
            elif do == "click":
                target(st, where)
                if st.get("button", "left") not in ("left", "right", "middle"):
                    raise ScriptError(f"step {where}: button is left, right or middle")
            elif do == "set":
                target(st, where)
                if "x" in st:
                    raise ScriptError(f"step {where}: set wants a control, not a place")
                if not isinstance(st.get("text"), str):
                    raise ScriptError(f"step {where}: text is what to put in the field")
                try:
                    strokes.text(st["text"])
                except Exception as exc:        # noqa: BLE001
                    raise ScriptError(f"step {where}: {exc}") from exc
            elif do == "wait":
                stages = st.get("stages")
                if stages is None:
                    stages = [{"kind": st.get("for"), "text": st.get("text"), "cls": st.get("cls")}]
                elif "for" in st or "text" in st:
                    raise ScriptError(f"step {where}: give for and text, or stages, not both")
                if not isinstance(stages, list) or not 1 <= len(stages) <= 8:
                    raise ScriptError(f"step {where}: stages is a list of one to eight")
                for sg in stages:
                    if not isinstance(sg, dict) or sg.get("kind") not in WAITS:
                        raise ScriptError(f"step {where}: wait for one of {', '.join(WAITS)}")
                    if not isinstance(sg.get("text"), str) and not isinstance(sg.get("cls"), str):
                        raise ScriptError(f"step {where}: wait wants a text (a title, a control's words) or a cls")
                    if set(sg) - {"kind", "text", "cls"}:
                        raise ScriptError(f"step {where}: a stage has kind, text and cls")
                num(st, "timeout", where, 0.1)
                if "else" in st and "fail" in st:
                    raise ScriptError(f"step {where}: else or fail, not both")
                if "else" in st:
                    walk(st["else"], where + ".else.", False)
                if "fail" in st and not isinstance(st["fail"], str):
                    raise ScriptError(f"step {where}: fail is the message to stop with")
            elif do == "sleep":
                if st.get("seconds") is None:
                    raise ScriptError(f"step {where}: sleep wants seconds")
                num(st, "seconds", where, 0, 600)
            elif do == "check":
                if st.get("window") is None and not any(st.get(k) is not None for k in ("control", "id", "after", "cls")):
                    raise ScriptError(f"step {where}: check a window, or a control in one")
                target(st, where, need=False)
                if "then" not in st and "else" not in st:
                    raise ScriptError(f"step {where}: check wants then, else or both")
                for k in ("then", "else"):
                    if k in st:
                        walk(st[k], f"{where}.{k}.", False)
            elif do == "read":
                if st.get("as") is not None and not isinstance(st["as"], str):
                    raise ScriptError(f"step {where}: as is a name for what was read")
            elif do == "label":
                if not top:
                    raise ScriptError(f"step {where}: a label goes in the script's own list, not inside else or then")
                if not isinstance(st.get("name"), str) or not st["name"]:
                    raise ScriptError(f"step {where}: a label has a name")
                if st["name"] in labels:
                    raise ScriptError(f"step {where}: there are two labels named {st['name']!r}")
                labels[st["name"]] = i
            elif do == "goto":
                if not isinstance(st.get("label"), str):
                    raise ScriptError(f"step {where}: goto which label?")
                num(st, "max", where, 1, 1000)
                gotos.append((where, st["label"]))
            elif do == "stop":
                if "message" in st and not isinstance(st["message"], str):
                    raise ScriptError(f"step {where}: message is text")
            for k in ("window", "control", "after", "cls"):
                if st.get(k) is not None and not isinstance(st[k], str):
                    raise ScriptError(f"step {where}: {k} is text")

    walk(steps, "", True)
    for where, name in gotos:
        if name not in labels:
            raise ScriptError(f"step {where}: there is no label {name!r}")
    return labels


class Engine:
    """Runs a script against the Windows helper `win` (windows.Windows, or anything with its coroutines:
    windows, controls, wait_for, type, click, and look for a picture)."""

    def __init__(self, win, sleep=asyncio.sleep, clock=time.monotonic):
        self.win, self.sleep, self.clock = win, sleep, clock
        self.matched: dict | None = None
        self.outputs: dict = {}
        self.ran = 0
        self.at = ""
        self.doing = ""

    # ---- what the machine is asked ----
    def _have(self, name: str):
        fn = getattr(self.win, name, None)
        if fn is None:
            raise _Stuck(f"this bridge's Windows helper has no {name}(): its COMRADE is older than window scripts")
        return fn

    async def _ask(self, name: str, *args, **kw):
        try:
            return await self._have(name)(*args, **kw)
        except protocol.DosError as exc:
            raise _Stuck(f"COMRADE in Windows refused {name} ({exc}): the COMRADE.EXE on the machine may be older "
                         "than window scripts, or Windows has ended") from exc
        except (windows.WindowsError, protocol.ProtocolError) as exc:
            raise _Stuck(f"{name}: {exc}") from exc
        except (TimeoutError, asyncio.TimeoutError, OSError) as exc:
            raise _Stuck(f"COMRADE didn't answer ({name}): {exc or type(exc).__name__}") from exc

    async def _window(self, title, exact=False):
        """The window with this title: a visible one, the active one first. None when there isn't one."""
        wins = [w for w in await self._ask("windows") if w.get("visible", True) and same(w.get("title"), title, exact)]
        wins.sort(key=lambda w: (not w.get("active"), plain(w.get("title")) != plain(title)))
        return wins[0] if wins else None

    async def _active(self):
        wins = [w for w in await self._ask("windows") if w.get("visible", True)]
        for w in wins:
            if w.get("active"):
                return w
        return wins[0] if wins else None

    async def _find(self, st: dict):
        """(window, control) a step names; either is None when it isn't there."""
        w = await self._window(st["window"], st.get("exact", False)) if st.get("window") is not None else await self._active()
        if w is None:
            return None, None
        self.matched = {"hwnd": w.get("hwnd"), "title": w.get("title")}
        if not any(st.get(k) is not None for k in ("control", "id", "after", "cls")):
            return w, None
        ctls = [c for c in await self._ask("controls", w["hwnd"])]
        pool = ctls
        if st.get("after") is not None:
            start = next((i for i, c in enumerate(ctls) if same(c.get("title"), st["after"], st.get("exact", False))), None)
            pool = [] if start is None else ctls[start + 1:]
        hits = []
        for c in pool:
            if not c.get("visible", True):
                continue
            if st.get("control") is not None and not same(c.get("title"), st["control"], st.get("exact", False)):
                continue
            if st.get("id") is not None and c.get("id") != st["id"]:
                continue
            if st.get("cls") is not None and plain(c.get("cls")) != plain(st["cls"]):
                continue
            hits.append(c)
        if st.get("control") is not None:           # the exact words before words that only hold them
            hits.sort(key=lambda c: plain(c.get("title")) != plain(st["control"]))
        n = st.get("nth", 1)
        return w, (hits[n - 1] if len(hits) >= n else None)

    @staticmethod
    def _says(st: dict) -> str:
        parts = []
        if st.get("control") is not None:
            parts.append(f"that says {st['control']!r}")
        if st.get("id") is not None:
            parts.append(f"numbered {st['id']}")
        if st.get("after") is not None:
            parts.append(f"after the label {st['after']!r}")
        if st.get("cls") is not None:
            parts.append(f"of class {st['cls']}")
        return " ".join(["control"] + parts)

    async def _need(self, st: dict):
        w, c = await self._find(st)
        if w is None:
            raise _Stuck(f"there is no window titled {st['window']!r}" if st.get("window") is not None
                         else "there is no window on the screen")
        if c is None:
            raise _Stuck(f"the window {w.get('title')!r} has no {self._says(st)}")
        if not c.get("enabled", True):
            raise _Stuck(f"the {self._says(st)} in {w.get('title')!r} is greyed out")
        if c.get("w", 1) <= 0 or c.get("h", 1) <= 0:
            raise _Stuck(f"the {self._says(st)} in {w.get('title')!r} has no size on the screen")
        return w, c

    async def _type(self, keys: str, pause: float = 0.0):
        await self._ask("type", windows.scancodes(strokes.parse(keys)))
        if pause:
            await self.sleep(pause)

    # ---- the steps ----
    async def _keys(self, st):
        await self._type(st["keys"], st.get("pause", 0.0))

    async def _click(self, st):
        if "x" in st:
            x, y = st["x"], st["y"]
        else:
            _, c = await self._need(st)
            x, y = c["x"] + c["w"] // 2, c["y"] + c["h"] // 2
        await self._ask("click", x, y, st.get("button", "left"), bool(st.get("double", False)))

    async def _set(self, st):
        _, c = await self._need(st)
        await self._ask("click", c["x"] + c["w"] // 2, c["y"] + c["h"] // 2, "left", False)
        await self.sleep(0.1)
        if st.get("clear", True):
            await self._type("{Home}{Shift+End}{Del}")
        if st["text"]:
            await self._ask("type", windows.scancodes(strokes.text(st["text"])))

    async def _there(self, stage: dict):
        """Is what a stage waits for there now? Returns the window it was found in, or None."""
        wins = [w for w in await self._ask("windows") if w.get("visible", True)]
        if stage["kind"] in ("window", "window_gone"):
            for w in wins:
                if (stage.get("text") is None or same(w.get("title"), stage["text"])) and \
                        (stage.get("cls") is None or plain(w.get("cls")) == plain(stage["cls"])):
                    return w
            return None
        for w in sorted(wins, key=lambda w: not w.get("active")):
            for c in await self._ask("controls", w["hwnd"]):
                if c.get("visible", True) and (stage.get("text") is None or same(c.get("title"), stage["text"])) and \
                        (stage.get("cls") is None or plain(c.get("cls")) == plain(stage["cls"])):
                    return w
        return None

    async def _poll(self, stages: list, seconds: float) -> dict:
        """wait_for by looking, for a COMRADE that can list windows but can't wait by itself."""
        end, n, last = self.clock() + seconds, 0, None
        while True:
            while n < len(stages):
                w = await self._there(stages[n])
                if (w is None) != (stages[n]["kind"] == "window_gone"):
                    break
                last, n = w or last, n + 1
            if n == len(stages):
                return {"result": "fired", "stage": n, "hwnd": (last or {}).get("hwnd"), "title": (last or {}).get("title")}
            if self.clock() >= end:
                return {"result": "timeout", "stage": n, "hwnd": None, "title": None}
            await self.sleep(POLL)

    async def _wait(self, st):
        stages = st.get("stages") or [{"kind": st["for"], "text": st.get("text"), "cls": st.get("cls")}]
        stages = [{k: v for k, v in sg.items() if v is not None} for sg in stages]
        seconds = min(float(st.get("timeout", WAIT_SECONDS)), max(0.1, self.deadline - self.clock()))
        if getattr(self.win, "wait_for", None) is not None:
            r = await self._ask("wait_for", stages, seconds)
        else:
            r = await self._poll(stages, seconds)
        if r.get("result") == "fired":
            if r.get("title") is not None or r.get("hwnd") is not None:
                self.matched = {"hwnd": r.get("hwnd"), "title": r.get("title")}
            return
        sg = stages[min(int(r.get("stage") or 0), len(stages) - 1)]
        what = {"window": "a window", "window_gone": "the window to go:", "control": "a control"}[sg["kind"]]
        why = f"waited {seconds:g} s for {what} {sg.get('text', sg.get('cls'))!r}, and it didn't happen"
        if "else" in st:
            await self._run(st["else"], self.at + ".else.")
        else:
            raise _Stuck(st.get("fail") or why)

    async def _sleep(self, st):
        await self.sleep(min(float(st["seconds"]), max(0.0, self.deadline - self.clock())))

    async def _check(self, st):
        w, c = await self._find(st)
        named = any(st.get(k) is not None for k in ("control", "id", "after", "cls"))
        yes = w is not None and (c is not None if named else True)
        branch = "then" if yes else "else"
        if branch in st:
            await self._run(st[branch], f"{self.at}.{branch}.")

    async def _read(self, st):
        w = await self._window(st["window"], st.get("exact", False)) if st.get("window") is not None else await self._active()
        if w is None:
            raise _Stuck(f"there is no window titled {st.get('window')!r}" if st.get("window") is not None
                         else "there is no window on the screen")
        self.matched = {"hwnd": w.get("hwnd"), "title": w.get("title")}
        ctls = await self._ask("controls", w["hwnd"])
        self.outputs[st.get("as") or w.get("title") or "window"] = [
            {k: c.get(k) for k in ("id", "title", "cls", "enabled") if c.get(k) not in (None, "")}
            for c in ctls if c.get("visible", True)]

    async def _goto(self, st):
        key = self.at
        self.jumps[key] = self.jumps.get(key, 0) + 1
        most = int(st.get("max", GOTO_MAX))
        if self.jumps[key] > most:
            raise _Stuck(f"went round to {st['label']!r} {most} times and it still isn't done")
        raise _Goto(st["label"])

    async def _stop(self, st):
        raise _Stop(st.get("message", ""), bool(st.get("ok", True)))

    async def _label(self, st):
        return

    async def _run(self, lst: list, path: str, start: int = 0):
        for i in range(start, len(lst)):
            st = lst[i]
            self.at, self.doing = f"{path}{i + 1}", st["do"]
            if self.ran >= self.max_steps:
                raise _Stuck(f"the script ran {self.max_steps} steps, its limit")
            if self.clock() >= self.deadline:
                raise _Stuck(f"the script ran {self.max_seconds:g} seconds, its limit")
            self.ran += 1
            at = self.at
            await getattr(self, "_" + st["do"])(st)
            self.at = at

    async def run(self, steps, max_steps: int = MAX_STEPS, max_seconds: float = MAX_SECONDS, picture: bool = False) -> dict:
        """Run the script. Returns the report; raises ScriptError only for a script that is wrong before it starts."""
        steps = load(steps)
        labels = validate(steps)
        self.max_steps = max(1, min(int(max_steps), HARD_STEPS))
        self.max_seconds = max(1.0, min(float(max_seconds), HARD_SECONDS))
        began = self.clock()
        self.deadline = began + self.max_seconds
        self.jumps: dict = {}
        self.ran, self.at, self.doing, self.matched, self.outputs = 0, "", "", None, {}
        report: dict = {"result": "finished"}
        start = 0
        try:
            while True:
                try:
                    await self._run(steps, "", start)
                    break
                except _Goto as g:
                    start = labels[g.label]
        except _Stop as s:
            report = {"result": "finished" if s.ok else "stuck", "step": self.at, "do": "stop"}
            if s.message:
                report["message" if s.ok else "why"] = s.message
        except _Stuck as s:
            report = {"result": "stuck", "step": self.at, "do": self.doing, "why": s.why}
        report["steps_run"] = self.ran
        report["seconds"] = round(self.clock() - began, 1)
        if self.matched:
            report["matched"] = self.matched
        try:
            wins = [w for w in await self._have("windows")() if w.get("visible", True) and w.get("title")]
            wins.sort(key=lambda w: not w.get("active"))
            report["windows"] = [w["title"] for w in wins][:20]
        except Exception:                           # noqa: BLE001 -- the report goes back without them
            pass
        if self.outputs:
            report["read"] = self.outputs
        if picture and report["result"] == "stuck" and getattr(self.win, "look", None) is not None:
            try:
                png = (await self.win.look()).get("png")
                if png:
                    report["png"] = png
            except Exception:                       # noqa: BLE001
                pass
        return report


async def run(win, steps, **kw) -> dict:
    return await Engine(win).run(steps, **kw)
