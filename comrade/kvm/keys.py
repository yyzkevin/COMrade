"""
keys.py — parse a key string into USB-HID key events for the KVM.

Mirrors COMrade's keys_send token style so the two MCPs feel the same:
  plain text is typed literally; brace tokens for special keys, e.g.
  {Enter} {Esc} {Tab} {Up} {F1} {Ctrl+C} {Ctrl+Alt+Delete}. \n -> Enter.

parse(keys, caps_on=False) -> list of (modifiers, usb_code), where modifiers is a
list of USB modifier codes to hold while the key is tapped.
"""
from __future__ import annotations

from .avsp import USB, char_to_usb

# token name (lowercase) -> USB usage code
_NAMED = {
    "enter": USB["ENTER"], "return": USB["ENTER"], "esc": USB["ESC"],
    "escape": USB["ESC"], "tab": USB["TAB"], "space": USB["SPACE"],
    "backspace": USB["BACKSPACE"], "bksp": USB["BACKSPACE"], "delete": USB["DELETE"],
    "del": USB["DELETE"], "insert": USB["INSERT"], "ins": USB["INSERT"],
    "up": USB["UP"], "down": USB["DOWN"], "left": USB["LEFT"], "right": USB["RIGHT"],
    "home": USB["HOME"], "end": USB["END"], "pgup": USB["PGUP"], "pageup": USB["PGUP"],
    "pgdn": USB["PGDN"], "pagedown": USB["PGDN"], "caps": USB["CAPS"],
    "capslock": USB["CAPS"],
}
for _n in range(1, 13):
    _NAMED[f"f{_n}"] = USB[f"F{_n}"]

_MODS = {
    "ctrl": USB["LCTRL"], "control": USB["LCTRL"],
    "alt": USB["LALT"], "shift": USB["LSHIFT"],
    "win": USB["LGUI"], "gui": USB["LGUI"], "meta": USB["LGUI"],
}


def _resolve_token(tok: str, caps_on: bool):
    """Resolve one {token} (already stripped of braces) -> (mods, code)."""
    parts = tok.split("+")
    *mod_names, keyname = [p.strip() for p in parts]
    mods = []
    for m in mod_names:
        key = m.lower()
        if key not in _MODS:
            raise ValueError(f"unknown modifier {m!r} in token {{{tok}}}")
        mods.append(_MODS[key])
    kn = keyname.lower()
    if kn in _NAMED:
        return mods, _NAMED[kn]
    if len(keyname) == 1:                       # single key + modifiers, e.g. Ctrl+C
        if keyname.isalpha():                   # token letter = key name, no implied Shift
            return mods, USB[keyname.lower()]
        code, shift = char_to_usb(keyname)      # symbol keys may need Shift
        if shift and USB["LSHIFT"] not in mods:
            mods = mods + [USB["LSHIFT"]]
        return mods, code
    raise ValueError(f"unknown key token {{{tok}}}")


def resolve_one(name: str) -> tuple[list[int], int]:
    """Resolve a single key name/token to (modifiers, usb_code) — for hold/release.
    Accepts 'Up', 'Space', 'a', 'Ctrl', or a token body like 'Ctrl+C'."""
    name = name.strip()
    if name.startswith("{") and name.endswith("}"):
        name = name[1:-1]
    low = name.lower()
    if low in _MODS:                            # a bare modifier (hold Ctrl, etc.)
        return [], _MODS[low]
    return _resolve_token(name, caps_on=False)


def parse(keys: str, caps_on: bool = False) -> list[tuple[list[int], int]]:
    out: list[tuple[list[int], int]] = []
    i, n = 0, len(keys)
    while i < n:
        ch = keys[i]
        if ch == "{":
            j = keys.find("}", i)
            if j < 0:
                raise ValueError("unterminated '{' in key string")
            out.append(_resolve_token(keys[i + 1:j], caps_on))
            i = j + 1
            continue
        if ch == "\n":
            out.append(([], USB["ENTER"])); i += 1; continue
        if ch == "\t":
            out.append(([], USB["TAB"])); i += 1; continue
        code, shift = char_to_usb(ch)
        if ch.isalpha() and caps_on:            # compensate for target Caps Lock
            shift = not shift
        mods = [USB["LSHIFT"]] if shift else []
        out.append((mods, code))
        i += 1
    return out
