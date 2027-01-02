"""
look.py - looking at a machine's screen and waiting for something on it, once for every kind of screen.

A Source takes one Look after another: the screen channel's own text if it has it, or the agent's exact text
screen, or the picture. wait() presses keys, then looks until a text is there or gone, the screen has changed,
or it stands still. What makes that reliable:
  - the first look is taken before the keys go out, so what came of them is never missed;
  - after keys the screen counts as settled only once something has moved, or nothing has for the driver's `lag`:
    a picture taken too soon still shows the old screen;
  - a blinking cursor isn't a change;
  - a screen that is away for a moment (a restart) is looked at again, not reported as an error;
  - a wait for a text gives up on a screen that stands still for a minute (STALL_SECONDS), instead of sitting out its
    whole time in front of a question nobody expected or a machine that hangs;
  - a wait ends when COMRADE_NEWS_FILE, if that is set, is touched: how the program around the bridge gets a word in.

Pillow is needed to compare pictures, and the tesseract program to read words from them. Text screens need neither.
"""

from __future__ import annotations

import asyncio
import io
import os
import re
import shutil
import subprocess
import time

from .. import screen as agent_screen
from .base import Screen, ScreenError, png_size

MAX_SECONDS = 600.0
STALL_SECONDS = 60.0
NEEDS_PILLOW = "comparing pictures of the screen needs Pillow on the bridge's computer: pip install 'comrade[screen]'"
_TEXT_MODES = (0, 1, 2, 3, 7)


def _pillow():
    try:
        from PIL import Image, ImageChops
    except ImportError as exc:
        raise ScreenError(NEEDS_PILLOW) from exc
    return Image, ImageChops


def _tesseract() -> None:
    if not shutil.which("tesseract"):
        raise ScreenError("reading text from a picture needs the tesseract program on the bridge's computer; without it, wait "
                          "with until='change' or 'settle' and look at the picture")


def ocr(img) -> list[str]:
    """The words in a picture, read by Tesseract."""
    _tesseract()
    Image, _ = _pillow()
    k = 4 if img.width <= 800 else 2        # black or white, then larger: old systems' small letters read best so
    g = img.convert("L").point(lambda v: 255 if v > 127 else 0)
    b = io.BytesIO()
    g.resize((g.width * k, g.height * k), Image.LANCZOS).save(b, "PNG")
    try:
        r = subprocess.run(["tesseract", "-", "-", "--psm", "11"], input=b.getvalue(), capture_output=True, timeout=30,
                           env={**os.environ, "OMP_THREAD_LIMIT": "1"})
    except subprocess.TimeoutExpired:
        return []
    return [x.strip() for x in r.stdout.decode(errors="replace").split("\n") if re.search(r"[^\W_]{2}", x)]


def _either(what: str) -> list[str]:
    return [w.strip() for w in what.split("|") if w.strip()]


def _flat(s: str) -> str:
    return re.sub(r"\s+", " ", s).lower().strip()


def _alike(s: str) -> str:
    """The letters that reading a picture mixes up, as one: an underlined R (a menu's shortcut letter) comes out as B."""
    return _flat(s.replace("R", "B"))


def _short(w: str) -> bool:
    return len(re.findall(r"[^\W_]", w)) < 3


class Look:
    """One look at the screen: its text lines, or its picture."""

    def __init__(self, lines: list[str] | None = None, png: bytes | None = None, by_agent: bool = False):
        self.lines, self.png, self.by_agent = lines, png, by_agent
        self._img = None
        self._words: list[str] | None = None

    @property
    def img(self):
        if self._img is None:
            Image, _ = _pillow()
            try:
                with Image.open(io.BytesIO(self.png)) as i:
                    self._img = i.convert("RGB")
            except (OSError, ValueError, SyntaxError) as exc:
                raise ScreenError(f"the screen's picture can't be read: {exc}") from exc
        return self._img

    def moved(self, other: "Look") -> bool:
        """Does it differ from another look by more than a blinking cursor?"""
        if (self.lines is None) != (other.lines is None):
            return True
        if self.lines is not None:
            return self.lines != other.lines
        if self.png == other.png:
            return False
        a, b = self.img, other.img
        if a.size != b.size:
            return True
        _, chops = _pillow()
        box = chops.difference(a, b).convert("L").point(lambda v: 255 if v > 24 else 0).getbbox()
        if not box:
            return False
        s = a.width / 640
        w, h = box[2] - box[0], box[3] - box[1]
        return not ((w <= 4 * s and h <= 28 * s) or (w <= 12 * s and h <= 4 * s))

    def same_as(self, other: "Look") -> None:
        """Nothing moved since `other`: its words still hold (reading them takes a second or more)."""
        if self.lines is None and other.lines is None:
            self._words = other._words

    def words(self) -> list[str]:
        if self.lines is not None:
            return self.lines
        if self._words is None:
            self._words = ocr(self.img)
        return self._words

    def can_tell(self, what: str, every: bool = False) -> None:
        """Refuse a text that couldn't be found for sure on this screen. (Of several, one that can will do, unless `every`.)"""
        if self.lines is None:
            if (any if every else all)(_short(w) for w in _either(what) or [""]):
                raise ScreenError(f'"{what}" can\'t be told for sure on this screen, which is a picture: wait for whole words '
                                  "of three letters or more, or for 'settle'")
            _tesseract()

    def has(self, what: str) -> str | None:
        """Which of the texts "a|b" is on the screen."""
        self.can_tell(what)
        words = " ".join(self.words())
        here = _flat(words)
        if self.lines is not None:
            return next((w for w in _either(what) if _flat(w) in here), None)
        alike = _alike(words)
        return next((w for w in _either(what) if not _short(w) and (_flat(w) in here or _alike(w) in alike)), None)


class Source:
    """Where a machine's looks come from during one call. `channel` is its screen driver behind an async
    `call(method, *args)`, `agent` its connection when COMRADE answers on it; either may be None."""

    def __init__(self, channel=None, agent=None, picture: bool = False):
        self.channel, self.picture = channel, picture
        self.agent = None if picture and channel is not None else agent

    @property
    def poll(self) -> tuple[float, float]:
        return self.channel.driver.poll if self.channel else (0.3, 1.0)

    @property
    def lag(self) -> float:
        return self.channel.driver.lag if self.channel else 2.0

    async def look(self) -> Look:
        can: frozenset = await self.channel.can() if self.channel else frozenset()
        if "text" in can and not (self.picture and "picture" in can):
            lines = await self.channel.call("text")
            if lines is not None:
                return Look(lines)
            if "picture" in can:
                return Look(png=await self.channel.call("grab"))
        if self.agent is not None:
            try:
                view = agent_screen.render(await self.agent.get_screen(timeout=3 if self.channel else None))
                if view.mode in _TEXT_MODES:
                    return Look(view.text.split("\n"), by_agent=True)
                if self.channel is None:
                    raise ScreenError(f"this machine is in graphics mode {view.mode:#x}, and it has no screen channel to take a "
                                      "picture with (screen_attach adds one)")
            except (OSError, TimeoutError, asyncio.TimeoutError, ValueError):
                if self.channel is None:
                    raise
                self.agent = None               # it went away: pictures from here on
        if self.channel is None:
            raise ScreenError("this machine has no screen channel, and no COMRADE agent answers on it")
        if "picture" not in can:
            raise ScreenError("the screen isn't in a text mode, and this channel has no picture")
        return Look(png=await self.channel.call("grab"))


def _news() -> float:
    """When the file that says there's news was last touched (0: never, or there is none)."""
    try:
        return os.stat(os.environ["COMRADE_NEWS_FILE"]).st_mtime_ns if os.environ.get("COMRADE_NEWS_FILE") else 0
    except OSError:
        return 0


async def wait(source: Source, press=None, until: str = "", gone: str = "", seconds: float | None = None,
               still: float | None = None, stall: float | None = None, beat=None) -> tuple[bool, str, Look]:
    """Look, `press` (an async function that sends the keys), and wait. (did it come, what happened, the last look).

    until: a text ("Finish|Restart": either), "change", "settle", or "" (settled, after keys). gone: a text.
    stall: a wait for a text gives up when nothing has moved for this long (0: never)."""
    until, gone = until.strip(), gone.strip()
    if gone and until in ("change", "settle"):
        until = ""
    did = press is not None
    if not (did or until or gone):
        return True, "the screen now", await source.look()
    limit = 120.0 if until or gone else 15.0
    if seconds is not None:
        limit = max(0.0, min(MAX_SECONDS, float(seconds)))
    settle = until in ("", "settle") and not gone
    quiet_for = max(0.3, float(still)) if still is not None else 2.0 if until == "settle" else 1.0
    give_up = STALL_SECONDS if stall is None else max(0.0, float(stall))
    news = _news()
    first = prev = await source.look()
    if first.lines is None:
        _pillow()                                       # say so before any key goes out
    for w in (until, gone):
        if w not in ("", "change", "settle"):
            first.can_tell(w, every=w is gone)
    if did:
        await press()
    start = since = time.monotonic()
    moved: float | None = None                          # when something last moved
    down = 0
    while True:
        await asyncio.sleep(source.poll[0] if time.monotonic() - start < 5 else source.poll[1])
        if beat is not None:
            await beat()
        try:
            now = await source.look()
            down = 0
        except (ScreenError, OSError, TimeoutError, asyncio.TimeoutError):
            down += 1                                   # restarting, or its page is away for a moment
            if (source.channel is not None and down > 10) or time.monotonic() - start >= limit:
                raise
            await asyncio.sleep(1)
            continue
        if prev.by_agent and not now.by_agent and source.agent is None:
            first = prev = now                          # the agent stopped answering: not a change on the screen
            since = time.monotonic()
            continue
        t = time.monotonic() - start
        if _news() != news:
            return False, f"stopped waiting after {t:.0f} s: there is news for you", now
        if now.moved(prev):
            moved, since = t, time.monotonic()
        else:
            now.same_as(prev)
        quiet = time.monotonic() - since
        if settle:
            # After keys: once something has come of them and stands still, or nothing has moved for a while.
            if quiet >= quiet_for and (not did or moved is not None or t >= source.lag):
                return True, (f"settled after {moved:.1f} s" if moved is not None else
                              f"nothing changed in {t:.0f} s" + (" after the keys" if did else "")), now
        elif until == "change":
            if moved is not None or now.moved(first):
                return True, f"changed after {t:.1f} s", now
        else:
            hit = now.has(until) if until else None
            if hit:
                return True, f'"{hit}" is there after {t:.0f} s', now
            if gone and not now.has(gone):
                return True, f'"{gone}" is gone after {t:.0f} s', now
            if give_up and quiet >= give_up and t < limit:
                missing = f'"{until}" isn\'t there' if until else f'"{gone}" is still there'
                return False, (f"stopped waiting after {t:.0f} s: nothing on the screen has changed for {quiet:.0f} s, and {missing}. "
                               "Look at it: it may be asking something, be finished, or hang. If it is only slow, wait again"), now
        if t >= limit:
            what = "it is still changing" if quiet < quiet_for else f"nothing has changed for the last {quiet:.0f} s"
            if until not in ("", "settle", "change"):
                what += f', and "{until}" isn\'t there'
            elif gone:
                what += f', and "{gone}" is still there'
            return False, f"waited {t:.0f} s: {what}", now
        prev = now


def size(png: bytes) -> str:
    return "%dx%d" % png_size(png)


class Channel:
    """A driver, as the bridge uses it: off the event loop, one call at a time."""

    def __init__(self, driver: Screen, endpoint: str):
        self.driver, self.endpoint = driver, endpoint
        self.lock = asyncio.Lock()
        self.error: str | None = None

    async def call(self, method: str, *args, **kw):
        def run():
            self.driver.open()
            return getattr(self.driver, method)(*args, **kw)
        async with self.lock:
            try:
                r = await self._thread(run)
            except Exception as exc:
                self.error = str(exc) or type(exc).__name__
                raise
            self.error = None
            return r

    @staticmethod
    async def _thread(fn):
        """to_thread, but a cancelled caller still leaves the driver only once its call has ended."""
        task = asyncio.ensure_future(asyncio.to_thread(fn))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.wait([task])
            if not task.cancelled():
                task.exception()
            raise

    async def can(self) -> frozenset:
        if not self.driver.can:
            await self.call("open")
        return self.driver.can

    async def need(self, what: str, sentence: str) -> None:
        if what not in await self.can():
            if "fields" in self.driver.can:
                raise ScreenError(f"this machine is worked at a 5250 terminal, which can't {sentence}: use the screen tool's text, keys and fill")
            raise ScreenError(f"this screen channel ({self.endpoint}) can't {sentence}")

    async def close(self) -> None:
        async with self.lock:
            await self._thread(self.driver.close)

    async def probe(self) -> dict:
        """Does it answer, and with what? One look."""
        out = self.status()
        try:
            can = await self.can()
            out["can"] = sorted(can)
            if "fields" in can:
                from . import terminal
                t0 = time.monotonic()
                f = await self.call("form")
                how = terminal.keyboard(f)
                out.update(answers=True, ms=round((time.monotonic() - t0) * 1000), session=how != "off", keyboard=terminal.says(f),
                           showing=f"5250 terminal, {f.get('rows')}x{f.get('cols')}")
                out.pop("error", None)
                return out
            lines = await self.call("text") if "text" in can else None
            if lines is not None:
                out.update(answers=True, showing=f"text, {len(lines)} rows")
            elif "picture" in can:
                out.update(answers=True, showing="picture, " + size(await self.call("grab")))
            else:
                out.update(answers=True, showing="graphics, no picture")
            out.pop("error", None)
        except Exception as exc:  # noqa: BLE001 -- the reason is the answer
            out.update(answers=False, error=str(exc) or type(exc).__name__)
        return out

    def status(self) -> dict:
        return {"endpoint": self.endpoint, "can": sorted(self.driver.can), **({"error": self.error} if self.error else {})}


class Preferred(Channel):
    """Two channels to the same machine: the one inside it (COMRADE's device in Windows) types and has the mouse while
    it works, and the one outside it (the emulator's own, an IP KVM) does when it doesn't: Windows not up yet, hung, or a
    call the first one can't do. Looking is the other way round: the outside one has the picture at once, whatever
    Windows is doing, and the inside one sends it over the agent's link (a 640x480 picture takes half a minute on a
    serial line). A call that fails on the first is made again on the second, and the first is then left alone for a
    while, so that a hung Windows doesn't cost a wait on every look."""
    REST = 60.0
    LOOKS = frozenset({"grab", "text"})

    def __init__(self, first: Channel, second: Channel):
        self.first, self.second = first, second
        self.driver, self.endpoint = first.driver, f"{first.endpoint}, else {second.endpoint}"
        self.lock = first.lock
        self.error = None
        self.rest_until = 0.0
        self.last = "first"

    def _resting(self) -> bool:
        return time.monotonic() < self.rest_until

    async def call(self, method: str, *args, **kw):
        if method in self.LOOKS and "picture" in await self._outside():
            return await self.second.call(method, *args, **kw)
        if not self._resting():
            try:
                r = await self.first.call(method, *args, **kw)
                self.last, self.error = "first", None
                return r
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 -- whatever it is, the other channel is tried
                self.error = f"{self.first.endpoint}: {str(exc) or type(exc).__name__}"
                if not isinstance(exc, (ScreenError, AttributeError, NotImplementedError)):
                    self.rest_until = time.monotonic() + self.REST
        r = await self.second.call(method, *args, **kw)
        self.last = "second"
        return r

    async def _outside(self) -> frozenset:
        try:
            return await self.second.can()
        except Exception:  # noqa: BLE001 -- away: the inside one, then
            return frozenset()

    async def can(self) -> frozenset:
        second = await self.second.can()
        if self._resting():
            return second
        try:
            return (await self.first.can()) | second
        except Exception:  # noqa: BLE001
            return second

    async def close(self) -> None:
        pass                                    # each is closed by whoever made it

    def status(self) -> dict:
        out = self.first.status() if not self._resting() else self.second.status()
        out.update(endpoint=self.endpoint, using=(self.first if self.last == "first" and not self._resting()
                                                  else self.second).endpoint)
        if self.error:
            out["error"] = self.error
        return out

