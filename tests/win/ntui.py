"""
The NT agent's window lists, trigger, watches and a script, on a real Windows NT 4 / 2000 / XP
(tests/win/ntcheck.py has the rest: files, shell, memory, picture, keys).

    python tests/win/ntui.py HOST:PORT [--out DIR]

Needs a desktop that is logged on, with nothing in front that eats keys. It opens Notepad from the Run
box, works on it, and closes it again without saving.
"""

import asyncio
import pathlib
import sys
import zlib
import struct

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent.parent))
from comrade import protocol, script, windows                    # noqa: E402
from comrade.connection import ConnectionManager                 # noqa: E402

results = []


def check(name, ok, said=""):
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (": " + str(said) if said else ""), flush=True)


def pixels(png: bytes):
    """A PNG as the bridge writes it (8-bit RGB, no interlace) -> width, height, rows of RGB."""
    w, h = struct.unpack(">II", png[16:24])
    data, i = b"", 8
    while i < len(png):
        n, kind = struct.unpack(">I4s", png[i:i + 8])
        if kind == b"IDAT":
            data += png[i + 8:i + 8 + n]
        i += 12 + n
    raw = zlib.decompress(data)
    rows = [raw[y * (1 + w * 3) + 1:(y + 1) * (1 + w * 3)] for y in range(h)]
    return w, h, rows


async def events(w, n, seconds):
    out, end = [], asyncio.get_event_loop().time() + seconds
    while len(out) < n and asyncio.get_event_loop().time() < end:
        out += await w.trigger_events(0.2)
    return out


async def main():
    host, port = sys.argv[1].rsplit(":", 1)
    out = pathlib.Path(sys.argv[sys.argv.index("--out") + 1]) if "--out" in sys.argv else None
    cm = ConnectionManager(op_timeout=25)
    await cm.start(lambda: asyncio.open_connection(host, int(port)))
    await asyncio.wait_for(cm.connected.wait(), 60)
    w = windows.Windows(cm)
    print(cm.hello["machine"], cm.hello.get("windows"), flush=True)

    async def strokes(*ss, pause=0.3):
        for s in ss:
            await w.type(windows.scancodes([tuple(s.split())]), delay_ms=0)
            await asyncio.sleep(pause)

    info = await w.info()
    check("WIN_INFO says it lists windows", info["windows_list"], info)
    await w.triggers_disarm()
    # Nobody logged on (the machine was restarted)?  Log on first: what this types would land in the logon
    # dialog otherwise, and Alt+F4 there is "shut down".  An administrator with no password is assumed.
    for _ in range(8):
        titles = [t["title"] for t in await w.windows() if t["visible"] and t["title"]]
        if any(t in ("Begin Logon", "Welcome to Windows") for t in titles):
            await strokes("ctrl alt del", pause=4.0)
        elif any(t.startswith("Service Control Manager") for t in titles):
            await strokes("enter", pause=3.0)                     # NT's "a service or driver failed" box
        elif any(t in ("Log On to Windows", "Logon Information") for t in titles):
            await strokes("enter", pause=5.0)
            for _ in range(40):
                if any(t["cls"] == "Shell_TrayWnd" and t["visible"] for t in await w.windows()):
                    break
                await asyncio.sleep(3.0)
            await asyncio.sleep(15.0)
        else:
            break
    await strokes("esc", "esc")
    for _ in range(6):                                           # a Notepad left open by an earlier run: close it;
        old = next((t for t in await w.windows() if t["visible"] and (     # and what Windows greets a new logon with,
                    t["cls"] == "Notepad" or t["title"] == "Welcome"         # which lies over the desktop this works on
                    or t["title"].startswith("Getting Started with Windows"))), None)
        if old is None:
            break
        await w.click(old["x"] + old["w"] // 2, old["y"] + 12)
        await asyncio.sleep(0.5)
        await strokes("alt f4", pause=1.0)
        if any(t["visible"] and t["cls"] == "#32770" and t["title"] == "Notepad" for t in await w.windows()):
            await strokes("n", pause=1.0)

    # 1. the top-level windows
    tops = await w.windows()
    shown = [t for t in tops if t["visible"] and t["title"]]
    check("top-level windows are listed", len(tops) > 3 and any(t["cls"] in ("Progman", "Shell_TrayWnd") for t in tops),
          f"{len(tops)} windows, showing: " + ", ".join(repr(t["title"]) for t in shown[:6]))
    tray = next((t for t in tops if t["cls"] == "Shell_TrayWnd"), None)
    if tray:
        inside = await w.controls(tray["hwnd"])
        check("the taskbar's own windows are listed", any(c["cls"] == "Button" or "Start" in c["title"] or
                                                           c["cls"] in ("TrayNotifyWnd", "ReBarWindow32", "MSTaskSwWClass")
                                                           for c in inside),
              ", ".join(sorted({c["cls"] for c in inside}))[:200])

    # 2. a watch answers a dialog by itself: the Run box is closed the moment it shows
    await w.triggers_arm(1, "window", {"text": "Run", "cls": "#32770"}, steps=[{"do": "wait", "ms": 300},
                                                                                {"do": "keys", "keys": "{Esc}"}], limit_s=30)
    await strokes("win r")
    evs = await events(w, 1, 10)
    gone = await w.wait_for([{"kind": "window_gone", "text": "Run", "cls": "#32770"}], 5)
    check("a window trigger pressed Esc on the Run box by itself",
          len(evs) == 1 and evs[0]["result"] == "fired" and evs[0]["steps_done"] == evs[0]["steps"] and gone["result"] == "fired",
          (evs, gone))

    # 3. window_wait: told by the agent when Notepad is there
    await strokes("win r")
    got = await w.wait_for([{"kind": "window", "text": "Run", "cls": "#32770"}], 8)
    check("window_wait saw the Run box", got["result"] == "fired", got)
    await strokes(*"notepad", pause=0.08)
    run_box = await w.controls(got["hwnd"]) if got["hwnd"] else []
    field = next((c for c in run_box if c["cls"].lower() in ("edit", "combobox") and "notepad" in c["title"].lower()), None)
    check("the Run box's field holds what was typed", field is not None,
          [(c["cls"], c["title"]) for c in run_box if c["cls"].lower() in ("edit", "combobox")])
    t0 = asyncio.get_event_loop().time()
    await strokes("enter", pause=0)
    got = await w.wait_for([{"kind": "window", "text": "Notepad", "cls": "Notepad"},
                            {"kind": "control", "cls": "Edit"}], 15)
    check("window_wait: Notepad and its Edit control, by the agent's own event",
          got["result"] == "fired" and got["control"] and got["how"] == "event",
          dict(got, waited=round(asyncio.get_event_loop().time() - t0, 2)))
    note = got["hwnd"]
    await asyncio.sleep(1.0)

    # 4. what the field holds, after typing into it
    await strokes("shift c", *"omrade", "space", "4", "2", pause=0.05)
    await asyncio.sleep(0.5)
    inside = await w.controls(note)
    edit = next((c for c in inside if c["cls"] == "Edit"), None)
    check("Notepad's text is read from its Edit control", edit is not None and edit["title"] == "Comrade 42",
          edit and edit["title"])
    tops = await w.windows()
    mine = next((t for t in tops if t["hwnd"] == note), None)
    check("Notepad is the active window, with a place on the screen",
          mine is not None and mine["active"] and mine["w"] > 100 and mine["h"] > 50, mine)

    # 5. the screen: a colour trigger agrees with the picture; a change trigger sees typing
    if edit:
        pic = await w.picture()
        pw, ph, rows = pixels(pic["png"])
        px, py = edit["x"] + edit["w"] - 40, edit["y"] + edit["h"] - 30          # the far corner of the page: empty
        r, g, b = rows[py][px * 3:px * 3 + 3]
        await w.triggers_arm(2, "colour", {"x": px, "y": py, "w": 8, "h": 8, "rgb": (r, g, b), "tolerance": 2, "count": 64})
        await w.triggers_arm(3, "no_colour", {"x": px, "y": py, "w": 8, "h": 8, "rgb": (r ^ 0x80, g ^ 0x80, b), "tolerance": 2,
                                              "count": 1})
        await w.triggers_arm(4, "colour", {"x": px, "y": py, "w": 8, "h": 8, "rgb": (r ^ 0x80, g ^ 0x80, b), "tolerance": 2,
                                           "count": 1}, limit_s=1.5)
        evs = await events(w, 3, 6)
        said = sorted((e["trigger"], e["result"], e["detail"]) for e in evs)
        check("colour triggers see the picture's own colour", said == [(2, "fired", 64), (3, "fired", 0), (4, "timeout", 0)],
              (said, (r, g, b), (px, py)))
        await w.triggers_arm(5, "pixels_change", {"x": edit["x"] + 2, "y": edit["y"] + 2, "w": 200, "h": 20},
                             steps=[{"do": "keys", "keys": "!"}], poll_ms=20)
        await asyncio.sleep(1.0)                                                # (the caret blinks: that is a change too)
        await w.trigger_events()
        await w.triggers_disarm(5)
        await w.triggers_arm(5, "pixels_change", {"x": edit["x"] + 2, "y": edit["y"] + 40, "w": 200, "h": 16},
                             steps=[{"do": "keys", "keys": "!"}], poll_ms=20)
        await asyncio.sleep(0.8)
        quiet = await w.trigger_events()
        await strokes("enter", "enter", "enter", "x", pause=0.05)                # the caret comes down into the rectangle
        evs = await events(w, 1, 5)
        await asyncio.sleep(0.5)
        lst = await w.triggers_list()
        inside = await w.controls(note)
        text = next((c["title"] for c in inside if c["cls"] == "Edit"), "")
        check("a change trigger saw the typing and typed by itself",
              quiet == [] and len(evs) == 1 and evs[0]["trigger"] == 5 and "!" in text,
              (quiet, evs, text, lst["screen_look_ms"]))

    # 6. memory and a port, through the driver
    if info.get("driver"):
        base = None
        for cand in (0x80100000, 0x80400000, 0x804D7000, 0x80800000):          # where NT 4, 2000 and XP load the kernel
            try:
                if await w.peek(cand, 2) == b"MZ":
                    base = cand
                    break
            except Exception:                                                   # noqa: BLE001 -- nothing there
                pass
        if base is not None:
            await w.triggers_arm(6, "memory_is", {"address": base, "bytes": b"MZ"})
            await w.triggers_arm(7, "memory_not", {"address": base, "bytes": b"MZ"}, limit_s=1)
            evs = await events(w, 2, 5)
            said = sorted((e["trigger"], e["result"], e["detail"]) for e in evs)
            check("memory triggers read the kernel's image", said == [(6, "fired", 0x4D), (7, "timeout", 0)], (said, hex(base)))
        else:
            print("SKIP memory trigger: the kernel's image wasn't found where it was looked for", flush=True)
        await w.triggers_arm(8, "port_is", {"port": 0x70, "mask": 0x00, "value": 0x00}, repeat=True, times=3, gap_ms=50)
        evs = await events(w, 1, 4)
        check("a port trigger fires", len(evs) >= 1 and evs[0]["trigger"] == 8, evs)

    # 7. a script: close Notepad and answer its question by the button's name
    await w.triggers_disarm()
    rep = await script.run(w, [
        {"do": "keys", "keys": "{Alt+F4}", "pause": 0.5},
        {"do": "wait", "for": "window", "text": "Notepad", "cls": "#32770", "timeout": 8},
        {"do": "click", "window": "Notepad", "control": "No"},
        {"do": "wait", "for": "window_gone", "text": "Notepad", "timeout": 8}])
    check("a script closed Notepad and clicked No by name", rep["result"] == "finished" and rep["steps_run"] == 4, rep)

    # 8. the silent host
    await w.triggers_arm(1, "window", {"text": "a window that never comes"}, limit_s=0)
    await w.triggers_silence(2)
    evs = await events(w, 1, 6)
    check("triggers are put away when the host is silent", len(evs) == 1 and evs[0]["result"].startswith("stopped"), evs)
    await w.triggers_silence(0)
    await w.triggers_disarm()

    if out:
        out.mkdir(parents=True, exist_ok=True)
        (out / "after.png").write_bytes((await w.picture())["png"])
    await cm.stop()
    print(f"{sum(results)} of {len(results)} passed", flush=True)
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
