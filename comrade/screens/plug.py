"""
plug.py - a screen another program offers, over a small socket protocol (doc/SCREEN.md, "The screen socket").

  screen:/run/x.sock        screen:127.0.0.1:9000

For screens COMrade has no driver for: an emulator in a browser tab, a capture card. The program listens; the
bridge connects and asks, one JSON object a line, and gets one line back for each.
"""

from __future__ import annotations

import base64
import json

from .base import Lines, Screen, ScreenError, parse_address, show_address

VERSION = 1
_KNOWN = {"picture", "text", "keys", "hold", "mouse", "mouse-relative", "fast"}


class Plug(Screen):
    usage = "screen:/PATH/TO/SOCKET or screen:HOST:PORT"
    can = frozenset()                       # it says in its hello
    parse = staticmethod(parse_address)
    show = staticmethod(show_address)

    def __init__(self, spec):
        super().__init__(spec)
        self.c: Lines | None = None
        self.n = 0
        self.name = ""

    def open(self):
        if self.c is not None:
            return
        try:
            self.c = Lines(self.spec, 60)
        except OSError as exc:
            raise ScreenError(f"nothing answers at {show_address(self.spec)}: {exc}") from exc
        r = self.ask("hello", version=VERSION)
        self.name = str(r.get("name", ""))[:80]
        self.can = frozenset(_KNOWN & set(r.get("can") or ()))
        if not self.can & {"picture", "text"}:
            self.close()
            raise ScreenError(f"{self.name or show_address(self.spec)} offers neither a picture nor text")

    def close(self):
        c, self.c = self.c, None
        if c is not None:
            c.close()

    def ask(self, op: str, **args) -> dict:
        if self.c is None:
            self.open()
        self.n += 1
        try:
            self.c.send(json.dumps({"id": self.n, "op": op, **args}))
            while True:
                r = json.loads(self.c.line())
                if r.get("id") == self.n:       # (an answer to a call that was given up on is passed over)
                    break
        except (OSError, ValueError) as exc:
            self.close()
            raise ScreenError(f"{self.name or 'the screen'} at {show_address(self.spec)} stopped answering: {exc}") from exc
        if not r.get("ok"):
            raise ScreenError(f"{self.name or 'the screen'}: {r.get('error', 'refused')}")
        return r

    def text(self):
        lines = self.ask("text").get("lines")
        return None if lines is None else [str(x).rstrip() for x in lines]

    def grab(self):
        return base64.b64decode(self.ask("picture")["png"])

    def keys(self, strokes):
        for i in range(0, len(strokes), 50):    # in parts, so each is answered in good time
            self.ask("keys", strokes=[list(s) for s in strokes[i:i + 50]])

    def key(self, name, down):
        self.ask("key", key=name, down=down)

    def mouse(self, x=None, y=None, dx=0, dy=0, buttons=()):
        where = {"dx": dx, "dy": dy} if x is None else {"x": x, "y": y}
        self.ask("mouse", **where, buttons=list(buttons))

    def fast(self, on):
        self.ask("fast", on=on)
