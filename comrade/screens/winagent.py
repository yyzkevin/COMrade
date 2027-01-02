"""
winagent.py - Windows' own screen, keyboard and mouse, through the COMRADE agent (comrade/windows.py).

Not an endpoint: a machine gets this screen by itself while its agent says that Windows runs in 386 enhanced
mode with COMRADE's device loaded (Windows 3.1, Windows 95), and loses it when Windows ends. A screen channel
the machine was given (86box:, qemu:, x11:, screen:) gives the picture; keys and the mouse go through this one.

The device makes Windows' own calls. The picture is the one GDI copies of the screen, so any display driver
and any number of colours; a DOS box that fills the screen is read from the display itself, a text screen as
text. The mouse goes through mouse_event, the entry Windows' mouse driver uses: to a pixel of the picture or
by a distance, with its buttons, whatever mouse the machine has.
"""

from __future__ import annotations

import asyncio
import concurrent.futures

from .. import windows
from ..protocol import DosError, ProtocolError
from .base import Screen, ScreenError

_BUTTON = ("left", "right", "middle")


class NoAnswer(TimeoutError):
    """Windows, or COMRADE in it, didn't answer: worth leaving this channel alone for a while (look.Preferred)."""


class WinAgent(Screen):
    usage = "(no endpoint: it is there while Windows runs with COMRADE's device)"
    can = frozenset({"picture", "text", "keys", "hold", "mouse", "mouse-relative"})
    poll = (0.5, 2.0)           # a picture over a serial line takes a few seconds
    lag = 6.0

    def __init__(self, cm, loop: asyncio.AbstractEventLoop):
        super().__init__({"kind": "windows"})
        self.w = windows.Windows(cm)
        self.loop = loop

    @classmethod
    def show(cls, spec):
        return "windows"

    def _do(self, coro, seconds: float = 20.0):
        """Run one of windows.Windows' calls on the bridge's loop, from the worker thread a driver is called on."""
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return fut.result(seconds)
        except windows.WindowsError as exc:
            raise ScreenError(str(exc)) from exc
        except (DosError, ProtocolError) as exc:
            raise ScreenError(f"COMRADE's device in Windows refused ({exc}): has Windows ended?") from exc
        except (TimeoutError, concurrent.futures.TimeoutError, asyncio.TimeoutError, OSError) as exc:   # (three kinds before Python 3.11)
            fut.cancel()
            raise NoAnswer(f"COMRADE doesn't answer in Windows: {exc}") from exc

    def text(self):
        try:
            m = windows.mode(self._do(self.w.registers()))
        except ScreenError:
            return None                         # no registers to read: it is Windows' picture or nothing
        if m.kind != "text":
            return None
        return windows.text_rows(m, self._do(self.w.memory(m.base, m.pitch * m.height, None), 60.0))

    def grab(self):
        r = self._do(self.w.look(), 180.0)          # (over a serial line it takes its time)
        if "png" not in r:
            raise ScreenError("the screen is in a text mode, which this channel reads as text, not as a picture")
        return r["png"]

    def keys(self, strokes):
        self._do(self.w.type(windows.scancodes(strokes)), 60.0)

    def key(self, name, down):
        self._do(self.w.type([windows.key_code(name, not down)], delay_ms=0))

    def mouse(self, x=None, y=None, dx=0, dy=0, buttons=()):
        for b in buttons:
            if b not in _BUTTON:
                raise ScreenError(f"no mouse button {b!r}")
        self._do(self.w.mouse(x, y, dx, dy, tuple(buttons)))

    def click(self, x, y, button, double=False):
        self._do(self.w.click(x, y, button, double))
