"""
terminal.py - working a terminal that has a form on its screen: an IBM 5250 (AS/400, System/38), once for every driver
whose `can` has "fields".

Such a terminal is no PC screen. The host sends a whole screen with input fields; the user fills them in and presses a
key that hands the screen over (Enter, a function key, a page key); the keyboard is locked until the host has answered.
So nothing here is guessed from pictures or from stillness:
  - the screen "has settled" when the keyboard is unlocked again on what the host sent;
  - keys after such a key wait for that by themselves, so several screens can be passed in one go;
  - fields are named by their label, their number, or the text on their line in a list;
  - what the terminal refuses (a protected place, a letter in a number) ends the step, with the screen as it stands.

A form is the driver's form(): see base.py.
"""

from __future__ import annotations

import asyncio
import re
import time

from ..keymap import KeyParseError
from .base import Refused, ScreenError
from .look import MAX_SECONDS, STALL_SECONDS, _either, _flat, _news

KEYS = frozenset({"enter", "pageup", "pagedown", "fieldexit", "fieldplus", "fieldminus", "reset", "attn", "sysreq", "help",
                  "home", "tab", "backtab", "dup", "clear", "print", "eraseinput", "insert", "delete", "backspace", "up",
                  "down", "left", "right", "newline", *(f"f{n}" for n in range(1, 25))})
# These hand the screen to the host, which locks the keyboard until it has answered.
ASKS = frozenset({"enter", "pageup", "pagedown", "help", "clear", "print", *(f"f{n}" for n in range(1, 25))})
ALWAYS = frozenset({"reset", "attn", "sysreq"})         # work on a locked keyboard too
_ALIAS = {"return": "enter", "cr": "enter", "pgup": "pageup", "pgdn": "pagedown", "pagedn": "pagedown",
          "rollup": "pagedown", "rolldown": "pageup",   # (the 5250's own names: the text rolls up)
          "field+": "fieldplus", "field-": "fieldminus", "attention": "attn", "systemrequest": "sysreq", "sysrq": "sysreq",
          "errorreset": "reset", "shift+tab": "backtab", "duplicate": "dup", "prtsc": "print", "printscreen": "print",
          "ins": "insert", "del": "delete", "bksp": "backspace", "bs": "backspace"}
NO_SUCH = ("{Enter} {F1}..{F24} {PageUp} {PageDown} {FieldExit} {Field+} {Field-} {Reset} {Attn} {SysReq} {Help} {Home} {Tab} "
           "{Backtab} {Dup} {Clear} {Print} {EraseInput} {Insert} {Delete} {Backspace} and the arrows")

LIMIT, LIMIT_WORDS = 60.0, 120.0    # s: for the host's answer, and for words (it comes back at once when they're there)
STILL = 0.4                         # s without a change that end an answer: the host may send it in parts
LAG = 3.0                           # s after which a key the host has to answer had no effect
UNASKED = 5.0                       # s an unlocked screen may stand still without the words waited for
SHUT = 30.0                         # s the same for a screen without input fields: a machine's own programs (a System/38's
                                    # service monitor) leave the keyboard unlocked while they work


# ---- keys ----------------------------------------------------------------------

def key(name: str) -> str:
    """A key by its name, as the terminal has it: "PageDown" -> "pagedown", "Shift+F1" -> "f13"."""
    k = re.sub(r"[\s_]", "", name).lower()
    k = _ALIAS.get(k, k)
    m = re.fullmatch(r"(shift\+)?p?f(\d+)", k)
    if m:
        k = f"f{int(m[2]) + (12 if m[1] else 0)}"
    if k not in KEYS:
        hint = " ({F3} leaves, {F12} goes back, {Reset} unlocks after an error)" if k in ("esc", "escape") else ""
        raise KeyParseError(f"this is a 5250 terminal, which has no key {{{name}}}{hint}. It has {NO_SUCH}")
    return k


def text(s: str) -> list[tuple[str, str]]:
    """Text as steps: ("type", text) and ("key", name). A line break is Enter, a tab goes to the next field."""
    out = []
    for part in re.split(r"(\n|\t)", s.replace("\r\n", "\n").replace("\r", "\n")):
        if part:
            out.append(("key", {"\n": "enter", "\t": "tab"}[part]) if part in "\n\t" else ("type", part))
    return out


def parse(s: str) -> list[tuple[str, str]]:
    """keys_send's notation as steps: text as it is, {F4}, {{ and }} for braces."""
    out: list[tuple[str, str]] = []

    def add(new):
        for kind, v in new:
            if kind == "type" and out and out[-1][0] == "type":
                v = out.pop()[1] + v
            out.append((kind, v))
    i = 0
    while i < len(s):
        if s[i] in "{}" and s[i + 1:i + 2] == s[i]:
            add([("type", s[i])])
            i += 2
        elif s[i] == "{":
            end = s.find("}", i + 1)
            if end < 0:
                raise KeyParseError("unterminated '{' token")
            tok = s[i + 1:end].strip()
            add([("type", " ")] if tok.lower() == "space" else [("type", tok)] if len(tok) == 1 else [("key", key(tok))])
            i = end + 1
        elif s[i] == "}":
            raise KeyParseError("unbalanced '}'")
        else:
            j = i
            while j < len(s) and s[j] not in "{}":
                j += 1
            add(text(s[i:j]))
            i = j
    return out


def _named(step: tuple[str, str]) -> str:
    return "the text" if step[0] == "type" else "{%s}" % (step[1].upper() if re.match(r"f\d", step[1]) else step[1].capitalize())


# ---- what a form says -------------------------------------------------------------

def rows(form: dict) -> list[str]:
    return [str(x).rstrip() for x in form.get("text") or ()]


def keyboard(form: dict) -> str:
    """ready, error (an operator error: Reset), busy (the host is working) or off (no session with a host: the relay says so,
    or the console does on an otherwise blank screen, or there is nothing at all on it, as when it is going down)."""
    said = [x for x in rows(form) if x]
    away = form.get("locked") and not form.get("error") and (not said or len(said) == 1 and "System not available" in said[0][:30])
    return ("off" if not form.get("session", True) or away else "error" if form.get("error") else
            "busy" if form.get("locked") else "ready")


def says(form: dict) -> str:
    return {"ready": "unlocked",
            "error": f"LOCKED by an operator error: {form.get('error')}. {{Reset}} unlocks it",
            "busy": "LOCKED: the system is working, or isn't taking input now",
            "off": "no session: the system is off, going down or still starting"}[keyboard(form)]


def _clean(label) -> str:
    """A label without its dot leaders and the prompt's arrow."""
    s = re.sub(r"(\s*\.){2,}", " ", str(label or ""))
    return re.sub(r"\s+", " ", re.sub(r"[\s.:]+$", "", s)).strip()


def _label(form: dict, f: dict) -> str:
    """What stands before the field on its line; the relay's own idea of a label (a list's heading, say) when nothing does.
    A prompt marks a changed value with "Library . . . . > ": the mark is no label."""
    all_rows = form.get("text") or []
    if 0 < f["row"] <= len(all_rows):
        left = max((g["col"] + g["length"] - 1 for g in form["fields"] if g["row"] == f["row"] and g["col"] < f["col"]), default=0)
        s = re.sub(r"(\s*\.){2,}", "  ", str(all_rows[f["row"] - 1])[left:f["col"] - 1])
        s = re.split(r"\s{2,}", re.sub(r"[\s.:=>]+$", "", s).strip())[-1]
        if re.search(r"\w", s):
            return s
    return _clean(re.sub(r"\*{4,}|={4,}|-{4,}", " ", str(f.get("label") or "")))[:60].rstrip()


def _line(form: dict, f: dict) -> str:
    """The text on a field's line, without what fields hold: what tells one line of a list from another."""
    all_rows = form.get("text") or []
    if not 0 < f["row"] <= len(all_rows):
        return ""
    s = list(str(all_rows[f["row"] - 1]))
    for g in form.get("fields") or ():
        if g["row"] == f["row"]:
            a = g["col"] - 1
            s[a:a + g["length"]] = " " * len(s[a:a + g["length"]])
    return re.sub(r"\s+", " ", "".join(s)).strip()


def fields(form: dict) -> list[dict]:
    """The input fields, each label made one of its kind ("Library", "Library#2"), and no hidden value."""
    seen: dict[str, int] = {}
    out = []
    for f in form.get("fields") or ():
        name = _label(form, f)
        n = seen[name.lower()] = seen.get(name.lower(), 0) + 1
        g = {"n": f["n"], "label": f"{name}#{n}" if n > 1 and name else name, "row": f["row"], "col": f["col"],
             "length": f["length"], "value": None if f.get("hidden") else str(f.get("value") or "").rstrip()}
        g.update({k: True for k in ("hidden", "numeric") if f.get(k)})
        g["line"] = _line(form, f)
        out.append(g)
    return out


def find(form: dict, what) -> dict:
    """The field meant by a number, a label, or the text on its line. ValueError says which there are."""
    fs = fields(form)
    w = str(what).strip()
    place = re.fullmatch(r"(\d+)\s*[,/]\s*(\d+)", w)
    if w.isdigit():
        hit = [f for f in fs if f["n"] == int(w)]
    elif place:
        hit = [f for f in fs if f["row"] == int(place[1]) and f["col"] <= int(place[2]) < f["col"] + f["length"]]
    else:
        flat = _flat(_clean(w))
        base = lambda f: _flat(f["label"])      # noqa: E731
        hit = ([f for f in fs if base(f) == flat] if any(f["label"] for f in fs) else [])
        if len(hit) == 1 and any(base(f).startswith(flat + "#") for f in fs):
            hit += [f for f in fs if base(f).startswith(flat + "#")]
            raise ValueError(f'{len(hit)} fields are called "{w}": say which by number, or as "{w}#2". ' + _which(hit))
        if not hit and flat.endswith("#1"):
            hit = [f for f in fs if base(f) == flat[:-2]]
        if not hit and flat in ("command", "command line"):
            hit = [f for f in fs if "===>" in f["line"] or "===>" in f["label"]] or \
                [f for f in fs if f["line"] == "::"]        # (a System/38's command entry: its free lines, the first has the ::)
        for test in (lambda f: base(f).startswith(flat), lambda f: flat in base(f),
                     lambda f: re.search(rf"(?<!\w){re.escape(flat)}(?!\w)", f["line"].lower()), lambda f: flat in f["line"].lower()):
            hit = hit or ([f for f in fs if test(f)] if flat else [])
    if not hit:
        raise ValueError(f'no input field here is called "{w}"' + (f". {_which(fs)}" if fs else ": this screen has none"))
    if len(hit) > 1:
        raise ValueError(f'"{w}" could be {len(hit)} fields: say which by number. ' + _which(hit))
    return hit[0]


def under(form: dict, what, value: str) -> list[dict]:
    """What to fill in for one value: the field, and for a value of several lines the fields right under it too (an editor's
    lines). ValueError when it doesn't fit; nothing is typed then."""
    f = find(form, what)
    lines = value.replace("\r\n", "\n").split("\n")
    if len(lines) > 1 and not lines[-1]:
        lines.pop()
    col = {g["row"]: g for g in fields(form) if g["col"] == f["col"]}
    out = []
    for i, line in enumerate(lines):
        g = col.get(f["row"] + i)
        if g is None:
            raise ValueError(f'"{what}" has {len(lines)} lines, and only {i} fields stand under each other here. Nothing was filled in')
        if len(line) > g["length"]:
            raise ValueError(f'field {g["n"]} ({g["label"] or what}) takes {g["length"]} characters, not {len(line)}. Nothing was filled in')
        out.append({"field": g["n"], "value": line})
    return out


def _which(fs: list[dict]) -> str:
    return "Fields: " + ", ".join(f'{f["n"]} ({f["label"] or f["line"][:40] or "no label"})' for f in fs[:30]) + "."


def _base(f: dict) -> str:
    return re.sub(r"#\d+$", "", f["label"])


def show(form: dict) -> str:
    """A form for an AI to read: the text, then the cursor, the keyboard and the fields."""
    fs = fields(form)
    r, c = form.get("cursor") or (0, 0)
    cols = form.get("cols") or 80
    at = lambda f: (r - 1) * cols + c - ((f["row"] - 1) * cols + f["col"])      # noqa: E731
    here = next((f for f in fs if 0 <= at(f) < f["length"]), None)
    out = ["\n".join(rows(form)).rstrip() or "(blank)", "-" * 20,
           f"Keyboard: {says(form)}. Cursor: row {r}, column {c}, "
           + (f'in field {here["n"]}' if here else "not in an input field") + (". Insert is on." if form.get("insert") else ".")]
    if form.get("sysreq"):
        out.append(f'The system request line is open: "{form["sysreq"].get("text", "")}". Type on it (or nothing) and press {{Enter}}; '
                   "{Reset} closes it.")
    if fs:
        out.append("Input fields (number, label, row/column, length, value):")
        labels = [_base(f) for f in fs]
        alike: dict[tuple, list] = {}           # a list's options, an editor's lines: said once for all
        for f in fs:
            alike.setdefault((_base(f), f["col"], f["length"], f["value"], bool(f.get("hidden"))), []).append(f)
        said = 0
        for f in fs:
            same = alike[(_base(f), f["col"], f["length"], f["value"], bool(f.get("hidden")))]
            kind = (" numbers" if f.get("numeric") else "") + (" hidden" if f.get("hidden") else f': "{f["value"]}"')
            if len(same) >= 4:
                if f is same[0]:
                    out.append(f'{", ".join(str(g["n"]) for g in same)}. {_base(f) or "-"} [{f["row"]} to {same[-1]["row"]}/{f["col"]}] '
                               f'{f["length"]}{kind} each, one on a line: name one by the text on its line')
                continue
            said += 1
            if said > 60:
                continue
            many = not f["label"] or labels.count(_base(f)) > 1
            out.append(f'{f["n"]}. {f["label"] or "-"} [{f["row"]}/{f["col"]}] {f["length"]}{kind}'
                       + (f'   on the line: {f["line"][:45].rstrip()}' if many and f["line"] and f["line"] != f["label"] else ""))
        if said > 60:
            out.append(f"... and {said - 60} more")
    return "\n".join(out)


def as_dict(form: dict) -> dict:
    """The same for a tool that answers in fields."""
    r, c = form.get("cursor") or (0, 0)
    return {"rows": form.get("rows"), "cols": form.get("cols"), "text": "\n".join(rows(form)), "from": "terminal",
            "cursor": {"row": r, "col": c}, "keyboard": says(form), "locked": bool(form.get("locked")),
            "error": form.get("error"), "fields": fields(form)}


# ---- a step: fill, type, press, wait ---------------------------------------------------

class _Stop(Exception):
    """The step ends here, with this to say."""


class Work:
    """One step on a terminal. `channel` is its driver behind an async call(method, *args)."""

    def __init__(self, channel, beat=None, still: float | None = None):
        self.ch, self.beat = channel, beat
        self.still = STILL if still is None else max(0.1, float(still))
        self.form: dict = {}
        self.before: dict = {}          # the form when the last key went to the host
        self.asked: str | None = None   # that key
        self.at = self.since = time.monotonic()
        self.away = 0.0                 # since when there has been no session
        self.notes: list[str] = []

    async def look(self) -> dict:
        new = await self.ch.call("form")
        if new.get("seq") != self.form.get("seq") or new.get("text") != self.form.get("text"):
            self.since = time.monotonic()
        self.form = new
        self.away = (self.away or time.monotonic()) if keyboard(new) == "off" else 0.0
        return new

    async def _pause(self) -> None:
        t = time.monotonic() - self.at
        await asyncio.sleep(0.1 if t < 5 else 0.5)
        if self.beat is not None:
            await self.beat()
        for tries in range(10, -1, -1):
            try:
                await self.look()
                return
            except (ScreenError, OSError) as exc:
                if isinstance(exc, Refused) or not tries:
                    raise
                await asyncio.sleep(1)      # its relay is being started again

    def _answered(self) -> bool:
        """Has the host answered the last key, and said all it has to say?"""
        now = time.monotonic()
        new = not self.asked or self.form.get("seq") != self.before.get("seq") or now - self.at >= LAG
        return new and now - self.since >= (self.still if self.asked else 0.1)

    async def ready(self, until: float) -> None:
        """Wait for an unlocked keyboard. _Stop when it doesn't come to that."""
        while True:
            how = keyboard(self.form)
            if how == "ready" and self._answered():
                return
            if how == "error":
                raise _Stop(f"The terminal shows an operator error: {self.form['error']}. {{Reset}} unlocks the keyboard")
            if how == "off" and time.monotonic() - self.away >= (3 if any(rows(self.form)) else 8):
                raise _Stop("There is no session with the system (it is off, going down or still starting). To wait for its start: "
                            "until=\"Sign On\", seconds=600")
            if time.monotonic() >= until:
                raise _Stop("The keyboard is still locked: the system is still working, or this screen takes no input. Wait on with "
                            "until='settle', or interrupt it with {SysReq} or {Attn}")
            await self._pause()

    async def act(self, fill: dict, at, steps: list, until: float) -> None:
        """Fill, put the cursor, then the steps in turn."""
        done = 0
        todo = steps
        try:
            if fill or at:
                if keyboard(self.form) == "error":
                    await self._key("reset")
                    self.notes.append("the operator error was reset first")
                await self.ready(until)
            if fill:
                want = []
                for name, value in fill.items():
                    want += under(self.form, name, "" if value is None else str(value))
                await self.ch.call("fill", want)
                await self.look()
            if at:
                m = re.fullmatch(r"\s*(\d+)\s*[,/]\s*(\d+)\s*", str(at))
                r, c = (int(m[1]), int(m[2])) if m else (lambda f: (f["row"], f["col"]))(find(self.form, at))
                await self.ch.call("cursor", r, c)
                await self.look()
            for done, (kind, v) in enumerate(steps):    # noqa: B007
                todo = steps[done:]
                if not (kind == "key" and v in ALWAYS):
                    await self.ready(until)
                if kind == "key":
                    await self._key(v)
                else:
                    await self.ch.call("type", v)
                    await self.look()
            todo = []
        except Refused as exc:
            await self.look()
            raise _Stop(f"The terminal refused: {exc}" + self._left(todo[1:])) from exc
        except _Stop as exc:
            raise _Stop(str(exc) + self._left(todo)) from exc

    @staticmethod
    def _left(todo: list) -> str:
        return f". Not sent: {' '.join(_named(s) for s in todo)}" if todo else ""

    async def _key(self, name: str) -> None:
        if name in ASKS or name == "attn":
            self.before, self.asked = self.form, name
        elif name == "reset":
            self.asked = None
        self.at = self.since = time.monotonic()
        await self.ch.call("press", name)
        await self.look()

    async def wait(self, until: str, gone: str, start: float, limit: float, stall: float | None) -> str:
        """Wait for the host's answer, or for words on the screen; what happened. _Stop when it didn't come."""
        news = _news()
        first = self.form
        took = lambda: f"{time.monotonic() - self.at:.1f} s"       # noqa: E731
        words = bool(gone) or until not in ("", "settle", "change")
        if not words and until != "change":
            await self.ready(start + limit)
            return f"The system answered {_named(('key', self.asked))} in {took()}" if self.asked and self.form.get("seq") != self.before.get("seq") \
                else f"Nothing came of {_named(('key', self.asked))}" if self.asked else "The screen now"
        while True:
            how, now = keyboard(self.form), time.monotonic()
            fresh = not self.asked or self.form.get("text") != self.before.get("text") or (how == "ready" and self._answered())
            if _news() != news:
                raise _Stop("Stopped waiting: there is news for you")
            if until == "change":
                if self.form.get("text") != (self.before if self.asked else first).get("text"):
                    return f"The screen changed after {took()}"
            elif fresh and (how != "busy" or now - self.since >= 1):
                here = _flat(" ".join(rows(self.form)))
                hit = next((w for w in _either(until) if _flat(w) in here), None) if until else None
                if hit:
                    return f'"{hit}" is there after {took()}'
                if gone and not any(_flat(w) in here for w in _either(gone)):
                    return f'"{gone}" is gone after {took()}'
            if how == "error" and self.asked:
                raise _Stop(f"The terminal shows an operator error: {self.form['error']}. {{Reset}} unlocks the keyboard")
            quiet = now - self.since
            missing = "nothing has changed" if until == "change" else f'"{until}" isn\'t there' if until else f'"{gone}" is still there'
            most = stall if stall is not None else None if how in ("busy", "off") else \
                STALL_SECONDS if not self.asked else UNASKED if self.form.get("fields") else SHUT
            if most and quiet >= most:
                raise _Stop(f"Stopped waiting after {now - start:.0f} s: {missing}, and "
                            + ("the keyboard is unlocked: the system is waiting for you" if how == "ready" and self.form.get("fields") else
                               f"the keyboard is unlocked, but the screen has no input fields and hasn't changed for {quiet:.0f} s: the "
                               "system waits for a key, or is still at work (stall= waits longer)" if how == "ready" else
                               f"nothing has changed for {quiet:.0f} s"))
            if now - start >= limit:
                raise _Stop(f"Waited {now - start:.0f} s: {missing}")
            await self._pause()


async def step(channel, fill: dict | None = None, at="", steps: list | None = None, until: str = "", gone: str = "",
               seconds: float | None = None, still: float | None = None, stall: float | None = None, pages: int = 0,
               beat=None) -> tuple[bool, str, dict, list[str]]:
    """Fill fields, put the cursor somewhere, type and press, and wait for the host: (did it come, what happened, the form
    now, the rows of the pages before it)."""
    until, gone, steps, fill = until.strip(), gone.strip(), steps or [], fill or {}
    w = Work(channel, beat, still)
    await w.look()
    did = bool(fill or at or steps)
    words = bool(gone) or until not in ("", "settle")
    limit = LIMIT_WORDS if words else LIMIT
    if seconds is not None:
        limit = max(0.0, min(MAX_SECONDS, float(seconds)))
    start = time.monotonic()
    read: list[str] = []
    try:
        if did:
            await w.act(fill, at, steps, start + limit)
        what = await w.wait(until, gone, start, limit, stall) if did or until or gone else "The screen now"
        ok = True
        if pages > 1:
            read = await _pages(w, int(pages), start + max(limit, LIMIT))
            what += f", {len(read)} earlier page{'s' * (len(read) != 1)} above it" if read else ""
    except _Stop as exc:
        ok, what = False, str(exc)
    return ok, "; ".join([what, *w.notes]), w.form, read


def more(form: dict) -> bool:
    """Does a list on the screen go on below? (A + on the last line is a message that goes on, not a list.)"""
    rs = rows(form)
    return any(re.search(r"(More\.\.\.|\s\+)$", r) for r in rs[:(form.get("rows") or len(rs)) - 1])


async def _pages(w: Work, most: int, until: float) -> list[str]:
    """Read a list on with Page Down until its bottom: the pages before the last, each without the lines that stand on
    the next one in the same place (headings, keys)."""
    pages = []
    while len(pages) < most - 1 and more(w.form) and keyboard(w.form) == "ready":
        was = rows(w.form)
        await w.act({}, "", [("key", "pagedown")], until)
        await w.ready(until)
        if rows(w.form) == was:
            break
        pages.append(was)
    last = rows(w.form)
    out = []
    for i, p in enumerate(pages):
        nxt = pages[i + 1] if i + 1 < len(pages) else last
        keep = [r for n, r in enumerate(p) if r.strip() and (i == 0 or n >= len(nxt) or r != nxt[n])
                and not re.fullmatch(r"\s*(More\.\.\.|\+)", r)]
        out.append("\n".join(keep))
    return out
