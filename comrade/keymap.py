"""
keymap.py - translate a human-friendly key string into BIOS keyboard-buffer
word pairs (scancode high byte, ASCII low byte) for KEYS_SEND.

Grammar accepted by parse():
  * Literal printable characters -> (physical scancode, ascii).
  * Newlines/tabs in the input map to {Enter}/{Tab}.
  * Brace tokens for named / special keys, case-insensitive:
      {Enter} {Esc} {Tab} {Backspace} {Space} {Del} {Ins}
      {Up} {Down} {Left} {Right} {Home} {End} {PgUp} {PgDn}
      {F1}..{F12}
      {Ctrl+C} (any letter); shorthand ^C outside braces.
  * {{ and }} are literal braces.

Special keys carry ASCII 0x00, so the scancode high byte is what the DOS
program reads -- those entries are the load-bearing ones.
"""

from __future__ import annotations

# Physical scancode for the base (unshifted) character on a US keyboard.
_SCAN_FOR_CHAR = {
    "a": 0x1E, "b": 0x30, "c": 0x2E, "d": 0x20, "e": 0x12, "f": 0x21,
    "g": 0x22, "h": 0x23, "i": 0x17, "j": 0x24, "k": 0x25, "l": 0x26,
    "m": 0x32, "n": 0x31, "o": 0x18, "p": 0x19, "q": 0x10, "r": 0x13,
    "s": 0x1F, "t": 0x14, "u": 0x16, "v": 0x2F, "w": 0x11, "x": 0x2D,
    "y": 0x15, "z": 0x2C,
    "1": 0x02, "2": 0x03, "3": 0x04, "4": 0x05, "5": 0x06,
    "6": 0x07, "7": 0x08, "8": 0x09, "9": 0x0A, "0": 0x0B,
    "-": 0x0C, "=": 0x0D, "[": 0x1A, "]": 0x1B, ";": 0x27,
    "'": 0x28, "`": 0x29, "\\": 0x2B, ",": 0x33, ".": 0x34, "/": 0x35,
    " ": 0x39,
}
# Shifted symbols share the scancode of the unshifted key on the same cap.
_SHIFT_SCAN = {
    "!": 0x02, "@": 0x03, "#": 0x04, "$": 0x05, "%": 0x06, "^": 0x07,
    "&": 0x08, "*": 0x09, "(": 0x0A, ")": 0x0B, "_": 0x0C, "+": 0x0D,
    "{": 0x1A, "}": 0x1B, ":": 0x27, '"': 0x28, "~": 0x29, "|": 0x2B,
    "<": 0x33, ">": 0x34, "?": 0x35,
}

# Named keys -> (scancode, ascii).
_NAMED = {
    "enter": (0x1C, 0x0D), "return": (0x1C, 0x0D), "cr": (0x1C, 0x0D),
    "esc": (0x01, 0x1B), "escape": (0x01, 0x1B),
    "tab": (0x0F, 0x09),
    "backspace": (0x0E, 0x08), "bksp": (0x0E, 0x08), "bs": (0x0E, 0x08),
    "space": (0x39, 0x20),
    "up": (0x48, 0x00), "down": (0x50, 0x00),
    "left": (0x4B, 0x00), "right": (0x4D, 0x00),
    "home": (0x47, 0x00), "end": (0x4F, 0x00),
    "pgup": (0x49, 0x00), "pgdn": (0x51, 0x00),
    "ins": (0x52, 0x00), "insert": (0x52, 0x00),
    "del": (0x53, 0x00), "delete": (0x53, 0x00),
    "f1": (0x3B, 0x00), "f2": (0x3C, 0x00), "f3": (0x3D, 0x00),
    "f4": (0x3E, 0x00), "f5": (0x3F, 0x00), "f6": (0x40, 0x00),
    "f7": (0x41, 0x00), "f8": (0x42, 0x00), "f9": (0x43, 0x00),
    "f10": (0x44, 0x00), "f11": (0x85, 0x00), "f12": (0x86, 0x00),
}


class KeyParseError(ValueError):
    pass


def _scan_for(ch: str) -> int:
    if ch in _SCAN_FOR_CHAR:
        return _SCAN_FOR_CHAR[ch]
    low = ch.lower()
    if low in _SCAN_FOR_CHAR:           # uppercase letter -> base key scancode
        return _SCAN_FOR_CHAR[low]
    if ch in _SHIFT_SCAN:
        return _SHIFT_SCAN[ch]
    return 0x00


def _ctrl(letter: str):
    letter = letter.lower()
    if len(letter) != 1 or not ("a" <= letter <= "z"):
        raise KeyParseError(f"Ctrl+{letter!r}: expected a single letter")
    return (_SCAN_FOR_CHAR[letter], ord(letter) - 0x60)


def _token(name: str):
    key = name.strip().lower()
    if key in _NAMED:
        return _NAMED[key]
    if key.startswith("ctrl+"):
        return _ctrl(key[5:])
    if key.startswith("^") and len(key) == 2:
        return _ctrl(key[1])
    raise KeyParseError(f"unknown key token: {{{name}}}")


def parse(s: str):
    """Return a list of (scancode, ascii) byte pairs."""
    pairs = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "{":
            if i + 1 < n and s[i + 1] == "{":
                pairs.append((_scan_for("{"), ord("{")))
                i += 2
                continue
            end = s.find("}", i + 1)
            if end == -1:
                raise KeyParseError("unterminated '{' token")
            pairs.append(_token(s[i + 1:end]))
            i = end + 1
            continue
        if ch == "}":
            if i + 1 < n and s[i + 1] == "}":
                pairs.append((_scan_for("}"), ord("}")))
                i += 2
                continue
            raise KeyParseError("unbalanced '}'")
        if ch == "^" and i + 1 < n and s[i + 1].isalpha():
            pairs.append(_ctrl(s[i + 1]))
            i += 2
            continue
        if ch == "\n":
            pairs.append(_NAMED["enter"])
        elif ch == "\r":
            pass  # fold CR into the following LF / ignore lone CR
        elif ch == "\t":
            pairs.append(_NAMED["tab"])
        else:
            pairs.append((_scan_for(ch), ord(ch) & 0xFF))
        i += 1
    return pairs
