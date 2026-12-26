"""
box86.py - 86Box through its automation socket (86Box --automation unix:/path or tcp:[HOST:]PORT).

  86box:/run/vm1.sock       86box:127.0.0.1:7086

A text screen comes as exact text. 86Box takes one client at a time, so each call connects, asks and leaves.
Over TCP it wants its token as the first line: COMRADE_86BOX_TOKEN_FILE names the file 86Box wrote it to
(automation.token in the VM's folder).
"""

from __future__ import annotations

import base64
import json
import os
import tempfile

from .base import Lines, Screen, ScreenError, parse_address, shot_dir, show_address

# Set-1 scancodes; +0x100 is an E0 key, as 86Box has it.
SCAN = {"esc": 0x01, "backspace": 0x0e, "tab": 0x0f, "enter": 0x1c, "ctrl": 0x1d, "shift": 0x2a, "rshift": 0x36,
        "alt": 0x38, "space": 0x39, "caps": 0x3a, "numlock": 0x45, "scrolllock": 0x46, "f11": 0x57, "f12": 0x58,
        "rctrl": 0x11d, "ralt": 0x138, "home": 0x147, "up": 0x148, "pgup": 0x149, "left": 0x14b, "right": 0x14d,
        "end": 0x14f, "down": 0x150, "pgdn": 0x151, "ins": 0x152, "del": 0x153, "win": 0x15b, "menu": 0x15d,
        "printscreen": 0x137}
SCAN.update({f"f{n + 1}": 0x3b + n for n in range(10)})
for _row, _base in (("1234567890-=", 0x02), ("qwertyuiop[]", 0x10), ("asdfghjkl;'`", 0x1e), ("\\zxcvbnm,./", 0x2b)):
    SCAN.update({c: _base + n for n, c in enumerate(_row)})
_BUTTON = {"left": 1, "right": 2, "middle": 4}


class Box86(Screen):
    usage = "86box:/PATH/TO/SOCKET or 86box:HOST:PORT (86Box's --automation endpoint)"
    can = frozenset({"picture", "text", "keys", "hold", "mouse", "mouse-relative", "fast"})
    parse = staticmethod(parse_address)
    show = staticmethod(show_address)

    def ask(self, *lines: str) -> dict:
        """Send requests on one connection; the last one's answer."""
        try:
            with Lines(self.spec, 60) as c:
                if "path" not in self.spec:
                    self._answer(c, "auth " + self._token())
                for line in lines:
                    r = self._answer(c, line)
                return r
        except (OSError, ValueError) as exc:
            raise ScreenError(f"86Box doesn't answer at {show_address(self.spec)} (off, paused or restarting?): {exc}") from exc

    @staticmethod
    def _answer(c: Lines, line: str) -> dict:
        c.send(line)
        r = json.loads(c.line())
        if not r.get("ok"):
            raise ScreenError(f"86Box: {r.get('error', 'refused')}")
        return r

    @staticmethod
    def _token() -> str:
        f = os.environ.get("COMRADE_86BOX_TOKEN_FILE")
        if not f:
            return "-"              # 86Box --automation-insecure takes any
        with open(f, encoding="ascii") as h:
            return h.read().strip()

    def text(self):
        try:
            r = self.ask("text")
        except ScreenError as exc:
            if "text mode" in str(exc):
                return None
            raise
        return [bytes.fromhex(row).decode("cp437").replace("\0", " ").rstrip() for row in r["chars"]]

    def grab(self):
        try:
            r = self.ask("screenshot")          # builds that send the picture back in the answer
            if r.get("png"):
                return base64.b64decode(r["png"])
        except ScreenError as exc:
            if "doesn't answer" in str(exc):
                raise
        with tempfile.TemporaryDirectory(dir=shot_dir(), prefix="comrade-") as d:
            f = os.path.join(d, "screen.png")
            self.ask("screenshot " + f)
            try:
                with open(f, "rb") as h:
                    return h.read()
            except OSError as exc:
                raise ScreenError("86Box wrote its picture where this bridge can't read it: set COMRADE_SHOT_DIR to "
                                  "a folder both have") from exc

    def keys(self, strokes):
        lines = []
        for st in strokes:
            codes = ["0x%x" % self._scan(k) for k in st]
            lines += ["key down " + " ".join(codes), "key up " + " ".join(reversed(codes))]
        if lines:
            self.ask(*lines)

    def key(self, name, down):
        self.ask("key %s 0x%x" % ("down" if down else "up", self._scan(name)))

    @staticmethod
    def _scan(k: str) -> int:
        if k not in SCAN:
            raise ScreenError(f"86Box: no key {k!r}")
        return SCAN[k]

    def mouse(self, x=None, y=None, dx=0, dy=0, buttons=()):
        b = sum(_BUTTON[x] for x in buttons)
        if x is None:
            self.ask(f"mouse {dx} {dy} {b}")
            return
        if self._pointer(x, y, b):
            return
        try:
            self.ask(f"tablet {x} {y} {b}")
        except ScreenError as exc:
            if "tablet" in str(exc).lower():
                raise ScreenError("this 86Box machine has a mouse, which only moves by a distance: use relative=True "
                                  "(a pixel can be named only when it has a tablet or touch screen, or a mouse driver "
                                  "that follows positions)") from exc
            raise

    def _pointer(self, x, y, b) -> bool:
        """Builds with a `pointer` request put the guest's own pointer at a place, 0..65535 across the picture, when a
        driver in the guest follows it (VMware's mouse interface: VBMOUSE, QEMouse...)."""
        try:
            if not self.ask("pointer").get("follows"):
                return False
        except ScreenError as exc:
            if "doesn't answer" in str(exc):
                raise
            return False                    # another build: it doesn't know the request
        st = self.ask("status")
        w, h = st.get("w") or 0, st.get("h") or 0
        if not w or not h:
            return False
        at = [max(0, min(65535, round((v + 0.5) / n * 65535))) for v, n in ((x, w), (y, h))]
        self.ask(f"pointer {at[0]} {at[1]} {b}")
        return True

    def fast(self, on):
        self.ask("ff " + ("on" if on else "off"))
