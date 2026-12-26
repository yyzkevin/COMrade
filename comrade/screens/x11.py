"""
x11.py - a program's window on an X display of this computer (DOSBox-X, PCem, any emulator without a control socket).

  x11::1                    the whole display :1
  x11::1/dosbox             the window with "dosbox" in its name there

Needs xdotool, and ImageMagick's import. The picture is the window as it is shown.
"""

from __future__ import annotations

import os
import shutil
import subprocess

from .base import Screen, ScreenError

KEYSYM = {"enter": "Return", "esc": "Escape", "tab": "Tab", "backspace": "BackSpace", "up": "Up", "down": "Down",
          "left": "Left", "right": "Right", "home": "Home", "end": "End", "pgup": "Prior", "pgdn": "Next",
          "ins": "Insert", "del": "Delete", "caps": "Caps_Lock", "numlock": "Num_Lock", "scrolllock": "Scroll_Lock",
          "printscreen": "Print", "pause": "Pause", "menu": "Menu", "win": "Super_L", "ctrl": "Control_L",
          "alt": "Alt_L", "shift": "Shift_L", "rctrl": "Control_R", "ralt": "Alt_R", "rshift": "Shift_R",
          "-": "minus", "=": "equal", "[": "bracketleft", "]": "bracketright", "\\": "backslash", ";": "semicolon",
          "'": "apostrophe", "`": "grave", ",": "comma", ".": "period", "/": "slash",
          **{f"f{n}": f"F{n}" for n in range(1, 13)}}
_BUTTON = {"left": "1", "middle": "2", "right": "3"}


class X11(Screen):
    usage = "x11:DISPLAY or x11:DISPLAY/WINDOW NAME, e.g. x11::1/dosbox"
    can = frozenset({"picture", "keys", "hold", "mouse", "mouse-relative"})

    def __init__(self, spec):
        super().__init__(spec)
        self.down: frozenset = frozenset()

    @classmethod
    def parse(cls, rest):
        display, _, window = rest.partition("/")
        if ":" not in display:
            raise ValueError(f"can't read {rest!r}: use {cls.usage}")
        return {"display": display, "window": window}

    @classmethod
    def show(cls, spec):
        return spec["display"] + ("/" + spec["window"] if spec["window"] else "")

    def _run(self, *cmd: str, check: bool = True, timeout: float = 60) -> bytes:
        if not shutil.which(cmd[0]):
            pkg = "imagemagick" if cmd[0] == "import" else cmd[0]
            raise ScreenError(f"an X screen needs {cmd[0]!r} on the bridge's computer: install {pkg}")
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=timeout,
                               env={**os.environ, "DISPLAY": self.spec["display"]})
        except subprocess.TimeoutExpired as exc:
            raise ScreenError(f"{cmd[0]} took too long on display {self.spec['display']}") from exc
        if check and r.returncode:
            why = r.stderr.decode(errors="replace").strip().split("\n")[0]
            raise ScreenError(f"{cmd[0]} failed on display {self.spec['display']}: {why or 'no reason given'}")
        return r.stdout

    def _window(self) -> str:
        """Its window's id now: an emulator that restarts gets a new one."""
        if not self.spec["window"]:
            return "root"
        ids = self._run("xdotool", "search", "--onlyvisible", "--name", self.spec["window"], check=False, timeout=10).split()
        if not ids:
            raise ScreenError(f"no window named {self.spec['window']!r} on display {self.spec['display']} (is it running?)")
        return ids[-1].decode()

    def grab(self):
        return self._run("import", "-window", self._window(), "png:-")

    def _focus(self) -> str:
        w = self._window()
        if w != "root":
            self._run("xdotool", "windowactivate", w, check=False, timeout=10)     # with a window manager
            self._run("xdotool", "windowfocus", w, check=False, timeout=10)        # without one
        return w

    @staticmethod
    def _sym(k: str) -> str:
        return KEYSYM.get(k, k)

    def keys(self, strokes):
        self._focus()
        for i in range(0, len(strokes), 100):
            self._run("xdotool", "key", "--delay", "50",
                      *["+".join(self._sym(k) for k in st) for st in strokes[i:i + 100]])

    def key(self, name, down):
        self._focus()
        self._run("xdotool", "keydown" if down else "keyup", self._sym(name))

    def mouse(self, x=None, y=None, dx=0, dy=0, buttons=()):
        w = self._focus()
        cmd = ["xdotool"]
        if x is not None:
            cmd += ["mousemove"] + (["--window", w] if w != "root" else []) + [str(x), str(y)]
        elif dx or dy:
            cmd += ["mousemove_relative", "--", str(dx), str(dy)]
        now = frozenset(buttons)
        for b in sorted(now ^ self.down):
            cmd += ["mousedown" if b in now else "mouseup", _BUTTON[b]]
        if len(cmd) > 1:
            self._run(*cmd)
        self.down = now
