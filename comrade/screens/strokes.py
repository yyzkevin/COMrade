"""
strokes.py - key strings as key strokes, the same for every screen driver.

A stroke is the keys held together, in the order they go down: ("ctrl", "alt", "del"), ("shift", "a"), ("enter",).
Each is a name in KEYS or an unshifted character of a US keyboard. The grammar is keys_send's: text is typed as
it is, {Enter} {Esc} {F1} {Up} name keys, {Alt+N} {Ctrl+Alt+Del} hold some, ^C is {Ctrl+C}, {{ and }} are braces,
and a line break is Enter.
"""

from __future__ import annotations

from ..keymap import KeyParseError

MODS = ("ctrl", "alt", "shift", "win")
KEYS = frozenset(MODS) | {
    "enter", "esc", "tab", "space", "backspace", "up", "down", "left", "right", "home", "end", "pgup", "pgdn",
    "ins", "del", "caps", "numlock", "scrolllock", "printscreen", "pause", "menu", "rctrl", "ralt", "rshift",
    *(f"f{n}" for n in range(1, 13))}
_ALIAS = {"return": "enter", "cr": "enter", "escape": "esc", "bksp": "backspace", "bs": "backspace",
          "pageup": "pgup", "pagedown": "pgdn", "insert": "ins", "delete": "del", "control": "ctrl",
          "lctrl": "ctrl", "lalt": "alt", "lshift": "shift", "altgr": "ralt", "capslock": "caps",
          "windows": "win", "super": "win", "meta": "win", "gui": "win", "prtsc": "printscreen", "break": "pause"}
_PLAIN = "abcdefghijklmnopqrstuvwxyz1234567890-=[]\\;'`,./"
_SHIFTED = dict(zip("!@#$%^&*()_+{}|:\"~<>?", "1234567890-=[]\\;'`,./"))


def char(ch: str) -> tuple[str, ...]:
    """The stroke that types one character on a US keyboard."""
    if ch in _PLAIN:
        return (ch,)
    if ch in _SHIFTED:
        return ("shift", _SHIFTED[ch])
    if ch.lower() in _PLAIN:
        return ("shift", ch.lower())
    named = {" ": "space", "\n": "enter", "\t": "tab"}.get(ch)
    if named:
        return (named,)
    raise KeyParseError(f"a US keyboard has no key for {ch!r}")


def text(s: str) -> list[tuple[str, ...]]:
    """Text as it is, braces and all."""
    return [char(c) for c in s.replace("\r\n", "\n").replace("\r", "\n")]


def name(key: str) -> tuple[str, ...]:
    """One key by its name or character, as key_down takes it. A shifted character is its two keys."""
    k = key if key == " " else key.strip()
    if len(k) == 1:
        return char(k)
    k = _ALIAS.get(k.lower(), k.lower())
    if k not in KEYS:
        raise KeyParseError(f"unknown key: {key!r}")
    return (k,)


def _token(tok: str) -> tuple[str, ...]:
    if len(tok) == 2 and tok[0] == "^":
        tok = "ctrl+" + tok[1]
    parts = [tok] if tok == "+" else (tok[:-1].split("+")[:-1] + ["+"] if tok.endswith("++") else tok.split("+"))
    *mods, last = parts
    out: list[str] = []
    for m in mods:
        n = name(m)
        if n[0] not in MODS + ("rctrl", "ralt", "rshift"):
            raise KeyParseError(f"{m!r} in {{{tok}}} isn't a key to hold: use Ctrl, Alt, Shift or Win")
        out += n
    if not last.strip():
        raise KeyParseError(f"unknown key token: {{{tok}}}")
    # {Alt+N} is Alt and the N key: a capital letter in a combination doesn't mean Shift.
    out += name(last.lower() if out and len(last.strip()) == 1 else last)
    return tuple(dict.fromkeys(out))


def parse(s: str) -> list[tuple[str, ...]]:
    out, i = [], 0
    s = s.replace("\r\n", "\n").replace("\r", "")
    while i < len(s):
        ch = s[i]
        if ch in "{}" and s[i + 1:i + 2] == ch:
            out.append(char(ch))
            i += 2
        elif ch == "{":
            end = s.find("}", i + 1)
            if end < 0:
                raise KeyParseError("unterminated '{' token")
            out.append(_token(s[i + 1:end]))
            i = end + 1
        elif ch == "}":
            raise KeyParseError("unbalanced '}'")
        elif ch == "^" and s[i + 1:i + 2].isalpha():
            out.append(("ctrl", s[i + 1].lower()))
            i += 2
        else:
            out.append(char(ch))
            i += 1
    return out
