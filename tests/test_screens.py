"""
The screen channel: key strokes, each driver against a stand-in for its emulator, the waiting, and the tools
on machines with any mix of channels.
"""

import asyncio
import base64
import importlib.metadata
import io
import json
import os
import socket
import stat
import sys
import threading
import time

import pytest
import pytest_asyncio

from comrade import keymap, screens, server
from comrade.screens import look as look_mod
from comrade.screens import strokes
from comrade.screens.base import Screen, ScreenError, png_size, ppm_to_png
from mock_dos import MockDos

PIL = pytest.importorskip("PIL.Image")
from PIL import ImageDraw  # noqa: E402


def png(marks=(), size=(640, 400)) -> bytes:
    """A black picture with white boxes on it."""
    img = PIL.new("RGB", size)
    d = ImageDraw.Draw(img)
    for box in marks:
        d.rectangle(box, fill="white")
    b = io.BytesIO()
    img.save(b, "PNG")
    return b.getvalue()


# ---- keys --------------------------------------------------------------------

def test_strokes():
    assert strokes.parse("Dir{Enter}") == [("shift", "d"), ("i",), ("r",), ("enter",)]
    assert strokes.parse("{Alt+N}{Ctrl+Alt+Del}{F11}") == [("alt", "n"), ("ctrl", "alt", "del"), ("f11",)]
    assert strokes.parse("{{}}^c\n") == [("shift", "["), ("shift", "]"), ("ctrl", "c"), ("enter",)]
    assert strokes.parse("{+}{Ctrl++}") == [("shift", "="), ("ctrl", "shift", "=")]
    assert strokes.text("{Enter} ^C") == [strokes.char(c) for c in "{Enter} ^C"]
    assert strokes.name("PageUp") == ("pgup",)
    for bad in ("{Nope}", "{Enter", "}", "{Foo+A}", "{}", "é"):
        with pytest.raises(keymap.KeyParseError):
            strokes.parse(bad)


def test_every_key_has_a_code_in_every_driver():
    from comrade.screens import box86, qemu, x11
    keys = strokes.KEYS | set(strokes._PLAIN)
    assert keys - set(box86.SCAN) == {"pause"}      # a sequence of its own on a PC keyboard
    assert box86.SCAN["a"] == 0x1e and box86.SCAN["\\"] == 0x2b and box86.SCAN["/"] == 0x35 and box86.SCAN["="] == 0x0d
    for k in set(strokes._PLAIN) - set("abcdefghijklmnopqrstuvwxyz1234567890"):
        assert k in qemu.QCODE and k in x11.KEYSYM


def test_literal_text_for_the_agent():
    assert keymap.literal("a{B}\n") == [(0x1E, 97), (0x1A, 123), (0x30, 66), (0x1B, 125), (0x1C, 0x0D)]


# ---- endpoints -----------------------------------------------------------------

def test_parse_endpoints_with_a_screen():
    p = server.parse_endpoint
    assert p("86box:/run/a.sock") == {"transport": "none", "screen": {"kind": "86box", "path": "/run/a.sock"}}
    assert p("qemu:127.0.0.1:4444")["screen"] == {"kind": "qemu", "host": "127.0.0.1", "port": 4444}
    sp = p("listen:2001+serial:/dev/ttyUSB0@9600+x11::1/dosbox")
    assert sp["transport"] == "dual" and sp["screen"] == {"kind": "x11", "display": ":1", "window": "dosbox"}
    assert screens.show(sp["screen"]) == "x11::1/dosbox"
    assert p("screen:/run/s+tcp:h:1") == {"transport": "tcp", "host": "h", "port": 1,
                                          "screen": {"kind": "screen", "path": "/run/s"}}
    for bad in ("86box:", "86box:nonsense", "x11:1", "86box:/a+qemu:/b", "86box:/a+tcp:a:1+tcp:b:2"):
        with pytest.raises(ValueError):
            p(bad)


def test_ppm_to_png():
    ppm = b"P6\n# by QEMU\n2 1\n255\n" + bytes([255, 0, 0, 0, 0, 255])
    out = ppm_to_png(ppm)
    assert png_size(out) == (2, 1)
    assert PIL.open(io.BytesIO(out)).getpixel((1, 0)) == (0, 0, 255)
    with pytest.raises(ValueError):
        ppm_to_png(ppm[:-1])


# ---- the drivers, each against a stand-in for its emulator ---------------------------

class LineServer:
    """Listens on a UNIX socket and answers each line with handler(line) -> bytes."""

    def __init__(self, path, handler, greeting=b""):
        self.path, self.handler, self.greeting = str(path), handler, greeting
        self.got = []
        self.s = socket.socket(socket.AF_UNIX)
        self.s.bind(self.path)
        self.s.listen(5)
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while True:
            try:
                c, _ = self.s.accept()
            except OSError:
                return
            with c:
                c.sendall(self.greeting)
                f = c.makefile("rb")
                for line in f:
                    line = line.decode().rstrip("\n")
                    self.got.append(line)
                    out = self.handler(line)
                    if out is None:
                        break
                    c.sendall(out)

    def close(self):
        self.s.close()
        os.unlink(self.path)


@pytest.fixture
def sock(tmp_path):
    made = []

    def make(handler, greeting=b""):
        made.append(LineServer(tmp_path / f"s{len(made)}", handler, greeting))
        return made[-1]
    yield make
    for s in made:
        s.close()


def drv(endpoint):
    return screens.make(screens.parse(endpoint))


def test_86box(sock, tmp_path):
    state = {"text": True, "inline": True, "tablet": False}

    def h(line):
        cmd = line.split()
        if cmd[0] == "text":
            if not state["text"]:
                return b'{"ok":false,"error":"not a text mode"}\n'
            rows = [b"C:\\>dir".ljust(20, b"\0").hex(), b"\xc9\xcd".hex()]
            return json.dumps({"ok": True, "chars": rows}).encode() + b"\n"
        if cmd[0] == "screenshot":
            if len(cmd) == 1:
                if state["inline"]:
                    return json.dumps({"ok": True, "png": base64.b64encode(png()).decode()}).encode() + b"\n"
                return b'{"ok":false,"error":"usage: screenshot <path>"}\n'
            with open(cmd[1], "wb") as f:
                f.write(png(size=(320, 200)))
        if cmd[0] == "pointer" and len(cmd) == 1:
            if "follows" not in state:              # a build without it
                return b'{"ok":false,"error":"unknown command"}\n'
            return json.dumps({"ok": True, "follows": state["follows"]}).encode() + b"\n"
        if cmd[0] == "status":
            return b'{"ok":true,"w":640,"h":400}\n'
        if cmd[0] == "tablet" and not state["tablet"]:
            return b'{"ok":false,"error":"no tablet configured"}\n'
        return b'{"ok":true}\n'
    s = sock(h)
    d = drv("86box:" + s.path)
    assert d.text() == ["C:\\>dir", "╔═"]
    state["text"] = False
    assert d.text() is None
    assert png_size(d.grab()) == (640, 400)
    state["inline"] = False                     # a build that only writes files
    assert png_size(d.grab()) == (320, 200)
    s.got.clear()
    d.keys(strokes.parse("A{Ctrl+Alt+Del}"))
    d.key("up", True)
    d.mouse(dx=5, dy=-3, buttons=("left", "middle"))
    d.fast(True)
    assert s.got == ["key down 0x2a 0x1e", "key up 0x1e 0x2a", "key down 0x1d 0x38 0x153", "key up 0x153 0x38 0x1d",
                     "key down 0x148", "mouse 5 -3 5", "ff on"]
    with pytest.raises(ScreenError, match="relative"):
        d.mouse(1, 2)
    state["tablet"] = True
    d.click(10, 20, "left")
    assert [g for g in s.got if g.startswith("tablet")][-3:] == ["tablet 10 20 0", "tablet 10 20 1", "tablet 10 20 0"]
    state["follows"] = True                     # the guest's own driver puts its pointer there
    d.mouse(320, 0, buttons=("left",))
    assert s.got[-1] == "pointer 32819 82 1"
    state["follows"] = False
    d.mouse(10, 20)
    assert s.got[-1] == "tablet 10 20 0"
    s.close()
    try:
        with pytest.raises(ScreenError, match="doesn't answer"):
            d.text()
    finally:
        open(s.path, "w").close()


def test_qemu_human_monitor(sock):
    def h(line):
        out = "".join(f"{c}\x1b[D{c}" for c in line) + "\r\n"       # it echoes, redrawing as it goes
        if line.startswith("screendump "):
            with open(line.split()[1], "wb") as f:
                f.write(b"P6\n4 2\n255\n" + bytes(24))
        if line == "sendkey nokey 20":
            out += "unknown key: 'nokey'\r\n"
        return (out + "(qemu) ").encode()
    s = sock(h, b"QEMU 10.0.0 monitor - type 'help' for more information\r\n(qemu) ")
    d = drv("qemu:" + s.path)
    assert png_size(d.grab()) == (4, 2)
    s.got.clear()
    d.keys(strokes.parse("A:{Ctrl+Alt+Del}"))
    assert s.got == ["sendkey shift-a 20", "sendkey shift-semicolon 20", "sendkey ctrl-alt-delete 20"]
    with pytest.raises(ScreenError, match="unknown key"):
        d.keys([("nokey",)])
    with pytest.raises(ScreenError, match="QMP"):
        d.key("up", True)


def test_qemu_qmp(sock):
    mice = {"absolute": False}

    def h(line):
        q = json.loads(line)
        ret = {}
        if q["execute"] == "human-monitor-command":
            ret = ""
            cl = q["arguments"]["command-line"]
            if cl.startswith("screendump "):
                with open(cl.split()[1], "wb") as f:
                    f.write(b"P6\n640 480\n255\n" + bytes(640 * 480 * 3))
        elif q["execute"] == "query-mice":
            ret = [{"name": "m", "absolute": mice["absolute"]}]
        return b'{"event":"X"}\n' + json.dumps({"return": ret, "id": q["id"]}).encode() + b"\n"
    s = sock(h, b'{"QMP": {"version": {}}}\r\n')
    d = drv("qemu:" + s.path)
    assert png_size(d.grab()) == (640, 480)
    d.key("up", True)
    assert json.loads(s.got[-1])["arguments"]["events"] == [
        {"type": "key", "data": {"down": True, "key": {"type": "qcode", "data": "up"}}}]
    with pytest.raises(ScreenError, match="usb-tablet"):
        d.mouse(0, 0)
    mice["absolute"] = True
    d.click(639, 0, "left")
    down = json.loads([x for x in s.got if "input-send" in x][-2])["arguments"]["events"]
    assert down[0]["data"] == {"axis": "x", "value": 32741} and down[-1]["data"] == {"button": "left", "down": True}
    d.mouse(dx=3, dy=0)
    assert json.loads(s.got[-1])["arguments"]["events"] == [{"type": "rel", "data": {"axis": "x", "value": 3}}]


def test_x11(tmp_path, monkeypatch):
    log = tmp_path / "log"
    (tmp_path / "shot.png").write_bytes(png())
    for name, body in (("xdotool", f'echo "$DISPLAY $*" >> {log}\ncase "$*" in *search*nothing*) exit 1;; *search*) echo 41; echo 42;; esac'),
                       ("import", f'echo "import $*" >> {log}\ncat {tmp_path}/shot.png')):
        f = tmp_path / name
        f.write_text("#!/bin/sh\n" + body + "\n")
        f.chmod(f.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    d = drv("x11::7/DOSBox")
    assert png_size(d.grab()) == (640, 400)
    d.keys(strokes.parse("A:{Alt+F4}"))
    d.key("up", True)
    d.mouse(5, 6, buttons=("left",))
    d.mouse(5, 6)
    lines = [x for x in log.read_text().split("\n") if "search" not in x and "window" not in x.split()[1:2] and "windowa" not in x
             and "windowf" not in x and x]
    assert lines == ["import -window 42 png:-",
                     ":7 key --delay 50 Shift_L+a Shift_L+semicolon Alt_L+F4", ":7 keydown Up",
                     ":7 mousemove --window 42 5 6 mousedown 1", ":7 mousemove --window 42 5 6 mouseup 1"]
    with pytest.raises(ScreenError, match="no window named"):
        drv("x11::7/nothing").grab()


def plug_server(sock, screen):
    """A program that offers a screen, as doc/SCREEN.md has it."""
    def h(line):
        q = json.loads(line)
        r = {"id": q["id"], "ok": True}
        if q["op"] == "hello":
            r.update(name="Pretend", version=1, can=screen.can)
        elif q["op"] == "picture":
            r["png"] = base64.b64encode(screen.png).decode()
        elif q["op"] == "text":
            r["lines"] = screen.lines
        elif q["op"] in ("keys", "key", "mouse", "fast"):
            screen.did.append({k: v for k, v in q.items() if k != "id"})
            screen.after(q)
        else:
            r = {"id": q["id"], "ok": False, "error": f"no {q['op']} here"}
        return json.dumps(r).encode() + b"\n"
    return sock(h)


class Pretend:
    def __init__(self, can=("picture", "text", "keys", "hold", "mouse", "fast")):
        self.can, self.png, self.lines, self.did = list(can), png(), None, []

    def after(self, q):
        pass


def test_plug(sock):
    scr = Pretend()
    s = plug_server(sock, scr)
    d = drv("screen:" + s.path)
    d.open()
    assert d.name == "Pretend" and "mouse" in d.can and "mouse-relative" not in d.can
    assert d.text() is None and png_size(d.grab()) == (640, 400)
    scr.lines = ["C:\\>  "]
    assert d.text() == ["C:\\>"]
    d.keys([("shift", "a"), ("enter",)])
    d.key("up", False)
    d.mouse(3, 4, buttons=("right",))
    d.fast(True)
    assert scr.did == [{"op": "keys", "strokes": [["shift", "a"], ["enter"]]}, {"op": "key", "key": "up", "down": False},
                       {"op": "mouse", "x": 3, "y": 4, "buttons": ["right"]}, {"op": "fast", "on": True}]
    with pytest.raises(ScreenError, match="no dance here"):
        d.ask("dance")
    d.close()
    assert d.text() == ["C:\\>"]                # and it connects again by itself


# ---- waiting ---------------------------------------------------------------------

class Script(Screen):
    """A screen that plays a script: [(seconds after the keys, picture or lines or an error)]."""
    can = frozenset({"picture", "text", "keys", "fast"})
    poll = (0.02, 0.02)
    lag = 0.6

    def __init__(self, start, *then):
        super().__init__({})
        self.start, self.then, self.t0, self.pressed, self.ff = start, then, None, [], []

    def now(self):
        cur = self.start
        if self.t0 is not None:
            for at, what in self.then:
                if time.monotonic() - self.t0 >= at:
                    cur = what
        if isinstance(cur, Exception):
            raise cur
        return cur() if callable(cur) else cur

    def text(self):
        n = self.now()
        return n if isinstance(n, list) else None

    def grab(self):
        return self.now()

    def keys(self, st):
        self.pressed += st
        self.t0 = time.monotonic()

    def fast(self, on):
        self.ff.append(on)


async def run_wait(d, press=True, **kw):
    ch = look_mod.Channel(d, "x")

    async def keys():
        await ch.call("keys", [("enter",)])
    if not press:
        d.t0 = time.monotonic()
    return await look_mod.wait(look_mod.Source(ch), keys if press else None, **{"still": 0.3, **kw})


A, B, C = png(), png([(100, 100, 300, 200)]), png([(0, 0, 600, 300)])


async def test_settle_waits_for_what_the_keys_do_not_the_old_picture():
    ok, what, look = await run_wait(Script(A, (0.45, B)))       # B comes after `still` has passed on the old picture
    assert ok and look.png == B and what.startswith("settled")


async def test_settle_when_nothing_comes_of_the_keys():
    ok, what, look = await run_wait(Script(A))
    assert ok and look.png == A and "nothing changed" in what


async def test_a_blinking_cursor_is_not_a_change():
    cursor = png([(80, 110, 87, 112)])
    d = Script(lambda: A if int(time.monotonic() * 15) % 2 else cursor)
    ok, what, _ = await run_wait(d, until="change", seconds=0.7)
    assert not ok and "nothing has changed" in what


async def test_change_and_a_restart_in_between():
    gone = ScreenError("off for a moment")
    ok, what, look = await run_wait(Script(A, (0.05, gone), (0.3, C)), until="change", seconds=5)
    assert ok and look.png == C and "changed after" in what


async def test_until_and_gone_on_a_text_screen():
    d = Script(["C:\\>"], (0.1, ["Copying files", "50%"]), (0.4, ["All  done", "Restart now?"]))
    ok, what, look = await run_wait(d, until="Finish|all done", seconds=5)
    assert ok and '"all done" is there' in what and look.lines[1] == "Restart now?"
    ok, what, _ = await run_wait(Script(["Please wait"], (0.2, ["C:\\>"])), press=False, gone="please wait", seconds=5)
    assert ok and "gone" in what
    ok, what, _ = await run_wait(Script(["C:\\>"]), until="Finish", seconds=0.3)
    assert not ok and "\"Finish\" isn't there" in what


async def test_a_wait_for_words_gives_up_on_a_screen_that_stands_still():
    t0 = time.monotonic()
    ok, what, look = await run_wait(Script(["Copying"], (0.3, ["Insert disk 2"])), until="Finish", seconds=30, stall=0.6)
    assert not ok and look.lines == ["Insert disk 2"] and time.monotonic() - t0 < 10
    assert "nothing on the screen has changed" in what and "\"Finish\" isn't there" in what
    ok, what, _ = await run_wait(Script(["Please wait"]), press=False, gone="please wait", seconds=30, stall=0.4)
    assert not ok and "is still there" in what
    busy = Script(lambda: ["Copying", str(int(time.monotonic() * 5))])      # something moves: it isn't stuck
    ok, what, _ = await run_wait(busy, until="Finish", seconds=1.5, stall=0.6)
    assert not ok and "still changing" in what
    ok, what, _ = await run_wait(Script(["Copying"]), until="Finish", seconds=1.2, stall=0)
    assert not ok and what.startswith("waited")


async def test_news_ends_a_wait(tmp_path, monkeypatch):
    news = tmp_path / "news"
    monkeypatch.setenv("COMRADE_NEWS_FILE", str(news))
    waiting = asyncio.ensure_future(run_wait(Script(["Copying"]), until="Finish", seconds=30))
    await asyncio.sleep(0.5)
    news.touch()
    ok, what, look = await asyncio.wait_for(waiting, 5)
    assert not ok and "there is news" in what and look.lines == ["Copying"]
    ok, what, _ = await run_wait(Script(["Copying"]), until="Finish", seconds=0.5)       # old news doesn't end the next one
    assert not ok and what.startswith("waited")


async def test_until_on_a_picture_reads_its_words(monkeypatch):
    read = []
    monkeypatch.setattr(look_mod, "_tesseract", lambda: None)
    monkeypatch.setattr(look_mod, "ocr", lambda img: read.append(1) or (["Setup is Complete"] if img.getpixel((50, 50))[0] else ["hello"]))
    ok, what, _ = await run_wait(Script(A, (0.3, C)), until="setup is complete", seconds=5)
    assert ok and len(read) == 2                # once for each picture, not for each look
    d = Script(A)
    with pytest.raises(ScreenError, match="whole words"):
        await run_wait(d, until="C:\\>")
    assert d.pressed == []                      # said before any key went out


async def test_without_pillow_text_works_and_a_picture_says_what_to_install(monkeypatch):
    import builtins
    real = builtins.__import__

    def no_pil(name, *a, **k):
        if name.startswith("PIL"):
            raise ImportError(name)
        return real(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", no_pil)
    ok, _, _ = await run_wait(Script(["a"], (0.1, ["b"])))
    assert ok
    d = Script(A, (0.1, B))
    with pytest.raises(ScreenError, match=r"comrade\[screen\]"):
        await run_wait(d)
    assert d.pressed == []


async def test_a_dead_screen_is_given_up_on(monkeypatch):
    real = asyncio.sleep
    monkeypatch.setattr(look_mod.asyncio, "sleep", lambda s: real(min(s, 0.01)))
    with pytest.raises(ScreenError, match="off"):
        await run_wait(Script(A, (0, ScreenError("off"))), seconds=600)


# ---- the tools, on machines with any mix of channels ------------------------------------

@pytest_asyncio.fixture
async def bridge():
    server.MACHINES.clear()
    server.CONFIG["no_default"] = True
    async with server._lifespan(server.mcp):
        yield server
    server.CONFIG.pop("no_default", None)


async def connected(name):
    for _ in range(100):
        if (await server.dos_status(machine=name)).get("connected"):
            return
        await asyncio.sleep(0.05)
    raise AssertionError("never connected")


async def test_a_machine_with_only_a_screen(bridge, sock):
    scr = Pretend()
    scr.lines = ["Award BIOS"]
    s = plug_server(sock, scr)

    def after(q):
        scr.lines = ["SETUP", "Exit"]
    scr.after = after
    st = await server.machine_add(name="vm", endpoint="screen:" + s.path)
    assert st["channels"] == ["screen"] and st["screen"]["answers"] and st["mode"] == "screen" and st["link_active"]
    out = await server.screen_step(text="a{", keys="{Del}", until="setup", still=0.3)
    assert len(out) == 1 and "SETUP\nExit" in out[0].text
    assert scr.did == [{"op": "keys", "strokes": [["a"], ["shift", "["], ["del"]]}]
    scr.after = lambda q: None
    assert (await server.keys_send(keys="{Alt+N}"))["method"] == "screen"
    assert (await server.key_down(key="Up"))["method"] == "screen"
    assert scr.did[-2:] == [{"op": "keys", "strokes": [["alt", "n"]]}, {"op": "key", "key": "up", "down": True}]
    assert (await server.screen_read())["text"] == "SETUP\nExit"
    await server.mouse_click(x=5, y=6)
    assert [d["buttons"] for d in scr.did[-3:]] == [[], ["left"], []]
    with pytest.raises(ScreenError, match="by a distance"):
        await server.mouse_move(x=5, y=6, relative=True)
    assert (await server.screenshot())[0].type == "image"
    scr.lines = None
    out = await server.screen_step(fast=True)
    assert out[1].type == "image" and "640x400" in out[0].text and scr.did[-1] == {"op": "fast", "on": False}
    with pytest.raises(RuntimeError, match="no COMRADE agent"):
        await server.run_command(command="dir")
    with pytest.raises(RuntimeError, match="no COMRADE agent"):
        await server.keys_send(keys="a", via="agent")
    with pytest.raises(ValueError, match="machine_remove"):
        await server.screen_detach()


async def test_an_agent_and_a_screen(bridge, sock):
    dos = MockDos(machine="BOX")
    await dos.start_server()
    try:
        scr = Pretend(can=("picture", "keys"))
        s = plug_server(sock, scr)
        await server.machine_add(name="box", endpoint=f"tcp:{dos.host}:{dos.port}")
        await connected("box")
        # The agent alone: its text screen, its keyboard.
        out = await server.screen_step(text="ver", keys="{Enter}", still=0.3)
        assert "read by the agent" in out[0].text and scr.did == []
        with pytest.raises(RuntimeError, match="screen_attach"):
            await server.screenshot()
        st = await server.screen_attach(endpoint="screen:" + s.path)
        assert st["channels"] == ["network", "screen"] and st["screen"]["answers"]
        listed = (await server.machines_list())["machines"][0]
        assert listed["endpoint"] == f"tcp:{dos.host}:{dos.port}+screen:{s.path}"
        # Both: keys on the screen's keyboard, exact text from the agent, its picture on request.
        out = await server.screen_step(keys="{Enter}", still=0.3)
        assert "read by the agent" in out[0].text and scr.did[-1]["strokes"] == [["enter"]]
        assert (await server.screen_step(picture=True))[1].type == "image"
        # key_down: this screen can't hold a key, the agent can.
        assert "method" not in await server.key_down(key="Up")
        n = len(scr.did)
        assert (await server.keys_send(keys="x", via="agent"))["method"] == "bios" and len(scr.did) == n
        assert (await server.screen_detach())["channels"] == ["network"]
        assert (await server.dos_status())["connected"]
    finally:
        await dos.close()


async def test_the_agent_drops_out_while_waiting(monkeypatch):
    """The agent stops answering (Windows starts): pictures from there on, and that is no change by itself."""
    from comrade import protocol as p

    class Agent:
        n = 0

        async def get_screen(self, timeout=None):
            self.n += 1
            if self.n > 3:
                raise TimeoutError()
            return p.pack_screen_data(3, 4, 1, 0, 0, 1, b"C\x07:\x07\\\x07>\x07")
    d = Script(A)
    d.can = frozenset({"picture", "keys"})
    src = look_mod.Source(look_mod.Channel(d, "x"), Agent())
    ok, what, look = await look_mod.wait(src, None, until="change", seconds=0.6)
    assert not ok and look.png == A and src.agent is None
    # In a graphics mode the picture is what counts, though the agent answers.
    class Vga:
        async def get_screen(self, timeout=None):
            return p.pack_screen_data(0x12, 4, 1, 0, 0, 1, bytes(8))
    _, _, look = await look_mod.wait(look_mod.Source(look_mod.Channel(d, "x"), Vga()))
    assert look.png == A


async def test_parking_lets_go_of_the_screen(bridge, sock):
    scr = Pretend()
    s = plug_server(sock, scr)
    await server.machine_add(name="vm", endpoint="screen:" + s.path)
    drv_ = server._machines["vm"].screen.driver
    assert drv_.c is not None
    waiting = asyncio.ensure_future(server.screen_step(until="change", seconds=30))
    await asyncio.sleep(0.5)
    await server.link_release()
    assert drv_.c is None
    with pytest.raises(RuntimeError, match="PARKED"):
        await waiting
    for tool in (server.screen_step, server.screenshot, server.mouse_click):
        with pytest.raises(RuntimeError, match="PARKED"):
            await tool()
    assert (await server.dos_status())["screen"]["endpoint"] == "screen:" + s.path
    await server.link_toggle()
    assert (await server.dos_status())["screen"]["answers"]


async def test_two_sessions_cannot_drive_one_screen(bridge, sock):
    s = plug_server(sock, Pretend())
    await server.machine_add(name="a", endpoint="screen:" + s.path)
    b = await server.machine_add(name="b", endpoint="screen:" + s.path)
    assert not b["link_active"]


async def test_typing_waits_its_turn(bridge, sock):
    """Two tool calls at once: the second one's keys go out once the first has seen its result."""
    scr = Pretend(can=("text", "keys"))
    scr.lines = ["0"]

    def after(q):
        scr.lines = [str(int(scr.lines[0]) + 1)]
    scr.after = after
    s = plug_server(sock, scr)
    await server.machine_add(name="vm", endpoint="screen:" + s.path)
    one, two = await asyncio.gather(server.screen_step(keys="a", still=0.5), server.screen_step(keys="b", still=0.5))
    assert one[0].text.endswith("\n1") and two[0].text.endswith("\n2")


@pytest.mark.skipif(not importlib.metadata.version("mcp").startswith("1."), reason="needs the MCP SDK comrade runs on")
async def test_over_mcp_as_an_agent_sees_it(sock):
    """The bridge started as an agent starts it: the picture comes back in the answer, and a long wait gives signs of life."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    scr = Pretend()
    s = plug_server(sock, scr)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    params = StdioServerParameters(command=sys.executable, args=["-m", "comrade", "--machine", "vm=screen:" + s.path],
                                   env={**os.environ, "PYTHONPATH": root})
    async with stdio_client(params) as (r, w), ClientSession(r, w) as c:
        await c.initialize()
        names = {t.name for t in (await c.list_tools()).tools}
        assert {"screen", "screenshot", "screen_attach", "screen_detach", "mouse_move", "mouse_click", "keys_send", "run_command"} <= names
        out = await c.call_tool("screen", {"keys": "{Enter}", "still": 0.3, "seconds": 5})
        assert not out.isError and [x.type for x in out.content] == ["text", "image"], out
        assert base64.b64decode(out.content[1].data) == scr.png
        beats = []

        async def beat(progress, total, message):
            beats.append(progress)
        out = await c.call_tool("screen", {"until": "change", "seconds": 7}, progress_callback=beat)
        assert "waited 7 s" in out.content[0].text and beats
        out = await c.call_tool("screen", {"keys": "{Nope}"})
        assert out.isError and "unknown key" in out.content[0].text
        did = len(scr.did)
        out = await c.call_tool("screen", {"type_": "VER\n", "still": 0.3})       # a name it doesn't have: said, not dropped
        assert out.isError and "'type_'" in out.content[0].text and "text, keys" in out.content[0].text
        assert len(scr.did) == did
        out = await c.call_tool("screen", {"text": "v", "still": 0.3, "seconds": 5})
        assert not out.isError and scr.did[-1] == {"op": "keys", "strokes": [["v"]]}


def test_words_in_a_picture(monkeypatch):
    """An underlined R is read as B; a word too short to tell is left out when another of the texts will do."""
    look = look_mod.Look(png=b"")
    look._words = ["Programs", "& Help", "Bun...", "Shut Down"]
    monkeypatch.setattr(look_mod, "_tesseract", lambda: None)
    assert look.has("Run") == "Run" and look.has("run") is None and look.has("shut down") == "shut down"
    assert look.has("C:\\>|Shut Down") == "Shut Down"
    with pytest.raises(ScreenError):
        look.has("C:\\>")
    with pytest.raises(ScreenError):
        look.can_tell("OK|Shut Down", every=True)
