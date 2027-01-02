"""Window scripts (comrade/script.py) against a stand-in for the Windows helper."""

import asyncio
import json

import pytest

from comrade import protocol, script, windows
from comrade.script import Engine, ScriptError
from comrade.screens import strokes


def codes(keys: str) -> list:
    return windows.scancodes(strokes.parse(keys))


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.t += s


class FakeWin:
    """A desktop as the helper shows it: windows, their controls, and what clicks and keys do to it."""

    def __init__(self, clock=None, wait_for=True):
        self.clock = clock or Clock()
        self.wins: list = []
        self.ctls: dict = {}
        self.typed: list = []
        self.clicks: list = []
        self.on_click: dict = {}        # control hwnd -> what clicking it does
        self.on_keys: dict = {}         # keys as written -> what typing them does
        self.later: list = []           # (time, what happens then)
        self.asked: list = []
        self.looked = 0
        if not wait_for:
            self.wait_for = None

    def window(self, hwnd, title, active=True, visible=True, cls="#32770"):
        for w in self.wins:
            w["active"] = w["active"] and not active
        self.wins.append({"hwnd": hwnd, "title": title, "cls": cls, "visible": visible, "active": active,
                          "x": 100, "y": 100, "w": 400, "h": 300})
        self.ctls.setdefault(hwnd, [])
        return hwnd

    def control(self, hwnd, cid, title, cls="Button", enabled=True, visible=True, x=None, y=None):
        n = len(self.ctls[hwnd])
        c = {"hwnd": hwnd * 100 + n, "id": cid, "title": title, "cls": cls, "visible": visible, "enabled": enabled,
             "x": 120 if x is None else x, "y": 130 + 30 * n if y is None else y, "w": 80, "h": 20}
        self.ctls[hwnd].append(c)
        return c

    def close(self, hwnd):
        self.wins = [w for w in self.wins if w["hwnd"] != hwnd]
        if self.wins and not any(w["active"] for w in self.wins):
            self.wins[-1]["active"] = True

    def at(self, t, fn):
        self.later.append((t, fn))

    def _tick(self):
        due = [x for x in self.later if x[0] <= self.clock.t]
        self.later = [x for x in self.later if x[0] > self.clock.t]
        for _, fn in sorted(due, key=lambda x: x[0]):
            fn()

    async def windows(self):
        self._tick()
        self.asked.append("windows")
        return [dict(w) for w in self.wins]

    async def controls(self, hwnd):
        self._tick()
        self.asked.append("controls")
        return [dict(c) for c in self.ctls.get(hwnd, [])]

    async def type(self, keys, **kw):
        keys = list(keys)
        self.typed.append(keys)
        for written, fn in self.on_keys.items():
            if codes(written) == keys:
                fn()
        return sum(len(k) for k in keys)

    async def click(self, x=None, y=None, button="left", double=False):
        self.clicks.append((x, y, button, double))
        for cs in list(self.ctls.values()):
            for c in cs:
                if c["x"] <= x < c["x"] + c["w"] and c["y"] <= y < c["y"] + c["h"] and c["hwnd"] in self.on_click:
                    self.on_click[c["hwnd"]]()
                    return

    async def wait_for(self, stages, timeout_s):
        """The device's wait, as the bridge sees it: stages in order, or the time is up."""
        self.asked.append(("wait_for", stages, timeout_s))
        eng = Engine(self, sleep=self.clock.sleep, clock=self.clock)
        return await eng._poll(stages, timeout_s)

    async def look(self):
        self.looked += 1
        return {"png": b"\x89PNG..."}


def run(win, steps, **kw):
    eng = Engine(win, sleep=win.clock.sleep, clock=win.clock)
    return asyncio.run(eng.run(steps, **kw))


def desktop():
    w = FakeWin()
    w.window(1, "Program Manager", cls="Progman")
    return w


# ---- matching ----
def test_plain_drops_accelerators_case_and_dots():
    assert script.plain("&Apply") == "apply"
    assert script.plain("Save && E&xit") == "save & exit"
    assert script.plain("  Properties... ") == "properties"
    assert script.same("&Change Display Type...", "change display")
    assert not script.same("&Change Display Type...", "change display", exact=True)
    assert script.same("&OK", "ok", exact=True)


# ---- validate ----
@pytest.mark.parametrize("bad", [
    [{"do": "dance"}],
    [{"do": "keys"}],
    [{"do": "keys", "keys": "{Nokey}"}],
    [{"do": "click"}],
    [{"do": "click", "x": 5}],
    [{"do": "click", "x": 5, "y": 5, "control": "OK"}],
    [{"do": "click", "control": "OK", "button": "fourth"}],
    [{"do": "set", "control": "Name"}],
    [{"do": "wait", "for": "window"}],
    [{"do": "wait", "for": "smoke", "text": "x"}],
    [{"do": "wait", "for": "window", "text": "x", "timeout": 0}],
    [{"do": "wait", "for": "window", "text": "x", "else": [], "fail": "no"}],
    [{"do": "wait", "for": "window", "text": "x", "else": [{"do": "label", "name": "in"}]}],
    [{"do": "sleep"}],
    [{"do": "check", "window": "x"}],
    [{"do": "goto", "label": "nowhere"}],
    [{"do": "label", "name": "a"}, {"do": "label", "name": "a"}],
    [{"do": "keys", "keys": "a", "run": "format c:"}],
    {"not": "a list"},
    "[1, 2",
])
def test_validate_refuses(bad):
    with pytest.raises(ScriptError):
        script.validate(bad)


def test_validate_takes_json_text_and_a_steps_object():
    text = json.dumps({"steps": [{"do": "label", "name": "top"}, {"do": "goto", "label": "top", "max": 2}]})
    assert script.validate(text) == {"top": 0}


def test_validate_caps_the_list():
    with pytest.raises(ScriptError):
        script.validate([{"do": "sleep", "seconds": 0}] * (script.MAX_LIST + 1))


# ---- the steps ----
def test_keys_are_typed_as_scan_codes():
    w = desktop()
    r = run(w, [{"do": "keys", "keys": "{Alt+F}x", "pause": 0.5}])
    assert r["result"] == "finished" and r["steps_run"] == 1
    assert w.typed == [codes("{Alt+F}x")]
    assert w.clock.t == 0.5


def test_click_a_control_by_its_text_in_a_window():
    w = desktop()
    h = w.window(2, "Display Properties")
    w.control(h, 1, "OK")
    c = w.control(h, 12, "&Apply")
    r = run(w, [{"do": "click", "window": "display", "control": "apply"}])
    assert r["result"] == "finished"
    assert w.clicks == [(c["x"] + 40, c["y"] + 10, "left", False)]
    assert r["matched"] == {"hwnd": 2, "title": "Display Properties"}


def test_click_prefers_the_exact_words_and_takes_nth():
    w = desktop()
    h = w.window(2, "Printers")
    a = w.control(h, 1, "Add Printer")
    b = w.control(h, 2, "&Add...")
    run(w, [{"do": "click", "window": "Printers", "control": "add"},
            {"do": "click", "window": "Printers", "control": "add", "nth": 2},
            {"do": "click", "window": "Printers", "control": "add", "exact": True}])
    assert [k[:2] for k in w.clicks] == [(b["x"] + 40, b["y"] + 10), (a["x"] + 40, a["y"] + 10), (b["x"] + 40, b["y"] + 10)]


def test_click_at_a_place_right_double():
    w = desktop()
    run(w, [{"do": "click", "x": 10, "y": 20, "button": "right", "double": True}])
    assert w.clicks == [(10, 20, "right", True)]


def test_click_says_what_is_missing():
    w = desktop()
    h = w.window(2, "Setup")
    w.control(h, 1, "&Next >", enabled=False)
    r = run(w, [{"do": "click", "window": "Nowhere", "control": "OK"}])
    assert r["result"] == "stuck" and r["step"] == "1" and "no window titled 'Nowhere'" in r["why"]
    assert r["windows"] == ["Setup", "Program Manager"]
    r = run(w, [{"do": "click", "window": "Setup", "control": "Cancel"}])
    assert "has no control that says 'Cancel'" in r["why"]
    r = run(w, [{"do": "click", "window": "Setup", "control": "Next"}])
    assert "greyed out" in r["why"] and w.clicks == []


def test_hidden_controls_and_windows_are_not_found():
    w = desktop()
    h = w.window(2, "Setup")
    w.control(h, 1, "Finish", visible=False)
    w.window(3, "Ghost", active=False, visible=False)
    assert run(w, [{"do": "click", "window": "Setup", "control": "Finish"}])["result"] == "stuck"
    r = run(w, [{"do": "check", "window": "Ghost", "then": [{"do": "stop", "message": "seen"}]}])
    assert "message" not in r


def test_set_clicks_clears_and_types():
    w = desktop()
    h = w.window(2, "TCP/IP Properties")
    w.control(h, 100, "&IP Address:", cls="Static")
    f = w.control(h, 101, "10.0.0.1", cls="Edit")
    w.control(h, 102, "S&ubnet Mask:", cls="Static")
    g = w.control(h, 103, "", cls="Edit")
    r = run(w, [{"do": "set", "window": "TCP/IP", "after": "IP Address", "cls": "edit", "text": "192.168.0.5"},
                {"do": "set", "window": "TCP/IP", "id": 103, "text": "255.255.255.0", "clear": False}])
    assert r["result"] == "finished"
    assert [k[:2] for k in w.clicks] == [(f["x"] + 40, f["y"] + 10), (g["x"] + 40, g["y"] + 10)]
    assert w.typed == [codes("{Home}{Shift+End}{Del}"), codes("192.168.0.5"), codes("255.255.255.0")]


def test_set_types_braces_as_text():
    w = desktop()
    h = w.window(2, "Run")
    w.control(h, 5, "", cls="Edit")
    run(w, [{"do": "set", "window": "Run", "cls": "Edit", "text": "{Enter}", "clear": False}])
    assert w.typed == [windows.scancodes(strokes.text("{Enter}"))]


def test_wait_for_a_window_that_comes():
    w = desktop()
    w.at(3.0, lambda: w.window(2, "Display Properties"))
    r = run(w, [{"do": "wait", "for": "window", "text": "display properties", "timeout": 10}])
    assert r["result"] == "finished" and r["matched"]["title"] == "Display Properties"
    assert 3.0 <= r["seconds"] <= 3.5
    assert w.asked[0][0] == "wait_for" and w.asked[0][1] == [{"kind": "window", "text": "display properties"}]


def test_wait_times_out_and_says_so():
    w = desktop()
    r = run(w, [{"do": "wait", "for": "window", "text": "Setup", "timeout": 4}])
    assert r["result"] == "stuck" and r["step"] == "1" and r["do"] == "wait"
    assert "waited 4 s" in r["why"] and "'Setup'" in r["why"]
    r = run(w, [{"do": "wait", "for": "window", "text": "Setup", "timeout": 4, "fail": "Setup never started"}])
    assert r["why"] == "Setup never started"


def test_wait_else_runs_other_steps_and_goes_on():
    w = desktop()
    r = run(w, [{"do": "wait", "for": "window", "text": "Setup", "timeout": 2,
                 "else": [{"do": "keys", "keys": "{Enter}"}, {"do": "wait", "for": "window", "text": "Setup", "timeout": 2}]},
                {"do": "keys", "keys": "x"}])
    assert r["result"] == "stuck" and r["step"] == "1.else.2"
    assert w.typed == [codes("{Enter}")]
    w = desktop()
    w.on_keys["{Enter}"] = lambda: w.window(2, "Setup")
    r = run(w, [{"do": "wait", "for": "window", "text": "Setup", "timeout": 2,
                 "else": [{"do": "keys", "keys": "{Enter}"}, {"do": "wait", "for": "window", "text": "Setup", "timeout": 2}]},
                {"do": "keys", "keys": "x"}])
    assert r["result"] == "finished" and w.typed == [codes("{Enter}"), codes("x")] and r["steps_run"] == 4


def test_wait_for_a_window_to_go_and_a_control_to_come():
    w = desktop()
    h = w.window(2, "Copying Files")
    w.at(5.0, lambda: w.close(h))
    w.at(6.0, lambda: w.control(w.window(3, "Setup"), 1, "&Finish"))
    r = run(w, [{"do": "wait", "for": "window_gone", "text": "Copying", "timeout": 20},
                {"do": "wait", "for": "control", "text": "finish", "timeout": 20}])
    assert r["result"] == "finished" and r["matched"]["title"] == "Setup" and 6.0 <= r["seconds"] <= 6.5


def test_wait_in_stages():
    w = desktop()
    w.at(1.0, lambda: w.window(2, "Copying Files"))
    w.at(4.0, lambda: w.close(2))
    r = run(w, [{"do": "wait", "timeout": 30, "stages": [{"kind": "window", "text": "Copying"},
                                                          {"kind": "window_gone", "text": "Copying"}]}])
    assert r["result"] == "finished" and 4.0 <= r["seconds"] <= 4.5
    w = desktop()
    w.at(1.0, lambda: w.window(2, "Copying Files"))
    r = run(w, [{"do": "wait", "timeout": 3, "stages": [{"kind": "window", "text": "Copying"},
                                                         {"kind": "window_gone", "text": "Copying"}]}])
    assert r["result"] == "stuck" and "to go" in r["why"]


def test_wait_polls_when_the_device_cannot_wait():
    w = FakeWin(wait_for=False)
    w.window(1, "Program Manager")
    w.at(2.0, lambda: w.window(2, "Notepad - (Untitled)"))
    r = run(w, [{"do": "wait", "for": "window", "text": "notepad", "timeout": 10}])
    assert r["result"] == "finished" and r["matched"]["hwnd"] == 2 and 2.0 <= r["seconds"] <= 2.5
    assert all(a in ("windows", "controls") for a in w.asked)


def test_sleep():
    w = desktop()
    r = run(w, [{"do": "sleep", "seconds": 2.5}])
    assert r["seconds"] == 2.5


def test_check_branches():
    w = desktop()
    h = w.window(2, "Confirm")
    w.control(h, 6, "&Yes")
    steps = [{"do": "check", "window": "Confirm", "control": "Yes",
              "then": [{"do": "click", "window": "Confirm", "control": "Yes"}],
              "else": [{"do": "keys", "keys": "n"}]},
             {"do": "check", "window": "Confirm", "control": "No", "else": [{"do": "keys", "keys": "q"}]},
             {"do": "check", "window": "Missing", "then": [{"do": "stop", "ok": False, "message": "never"}]}]
    r = run(w, steps)
    assert r["result"] == "finished" and len(w.clicks) == 1 and w.typed == [codes("q")]
    assert r["steps_run"] == 5


def test_read_puts_controls_in_the_report():
    w = desktop()
    h = w.window(2, "Display Properties")
    w.control(h, 1, "OK")
    w.control(h, 2, "Cancel")
    w.control(h, 12, "&Apply", enabled=False)
    w.control(h, 99, "hidden", visible=False)
    r = run(w, [{"do": "read", "window": "Display", "as": "display"}])
    assert r["read"]["display"] == [{"id": 1, "title": "OK", "cls": "Button", "enabled": True},
                                    {"id": 2, "title": "Cancel", "cls": "Button", "enabled": True},
                                    {"id": 12, "title": "&Apply", "cls": "Button", "enabled": False}]
    assert run(w, [{"do": "read", "window": "Nope"}])["result"] == "stuck"


def test_label_and_goto_loop_until_done():
    w = desktop()
    h = w.window(2, "Setup")
    nxt = w.control(h, 1, "&Next >")
    pages = [0]

    def page():
        pages[0] += 1
        if pages[0] == 3:
            w.close(h)
            w.window(3, "Finished")
    w.on_click[nxt["hwnd"]] = page
    r = run(w, [{"do": "label", "name": "again"},
                {"do": "check", "window": "Finished", "then": [{"do": "stop", "message": "done"}]},
                {"do": "click", "window": "Setup", "control": "Next"},
                {"do": "goto", "label": "again"}])
    assert r["result"] == "finished" and r["message"] == "done" and pages[0] == 3
    assert r["step"] == "2.then.1"


def test_goto_has_a_cap():
    w = desktop()
    r = run(w, [{"do": "label", "name": "a"}, {"do": "sleep", "seconds": 0.1}, {"do": "goto", "label": "a", "max": 5}])
    assert r["result"] == "stuck" and r["step"] == "3" and "5 times" in r["why"]
    r = run(w, [{"do": "label", "name": "a"}, {"do": "goto", "label": "a"}])
    assert f"{script.GOTO_MAX} times" in r["why"]


def test_goto_from_inside_a_branch():
    w = desktop()
    r = run(w, [{"do": "check", "window": "Program Manager", "then": [{"do": "goto", "label": "end"}]},
                {"do": "keys", "keys": "skipped"},
                {"do": "label", "name": "end"},
                {"do": "keys", "keys": "z"}])
    assert r["result"] == "finished" and w.typed == [codes("z")]


def test_stop_ok_and_not_ok():
    w = desktop()
    r = run(w, [{"do": "stop", "message": "nothing to do"}, {"do": "keys", "keys": "x"}])
    assert r["result"] == "finished" and r["message"] == "nothing to do" and w.typed == []
    r = run(w, [{"do": "stop", "ok": False, "message": "wrong Windows"}])
    assert r["result"] == "stuck" and r["why"] == "wrong Windows"


# ---- the caps ----
def test_step_cap():
    w = desktop()
    r = run(w, [{"do": "label", "name": "a"}, {"do": "sleep", "seconds": 0}, {"do": "goto", "label": "a", "max": 1000}],
            max_steps=10)
    assert r["result"] == "stuck" and "10 steps" in r["why"] and r["steps_run"] == 10


def test_time_cap_cuts_waits_short():
    w = desktop()
    r = run(w, [{"do": "sleep", "seconds": 20}, {"do": "wait", "for": "window", "text": "X", "timeout": 600},
                {"do": "keys", "keys": "x"}], max_seconds=30)
    assert r["result"] == "stuck" and r["step"] == "2" and 30 <= r["seconds"] <= 31
    r = run(w, [{"do": "sleep", "seconds": 600}, {"do": "keys", "keys": "x"}], max_seconds=30)
    assert r["result"] == "stuck" and "30 seconds" in r["why"] and w.typed == []


# ---- when the machine can't ----
def test_an_old_helper_gets_a_clear_refusal():
    class Old:
        async def type(self, keys, **kw):
            return 0
    r = asyncio.run(Engine(Old()).run([{"do": "click", "window": "x", "control": "OK"}]))
    assert r["result"] == "stuck" and "older than window scripts" in r["why"] and "windows" not in r


def test_an_old_comrade_on_the_machine_gets_a_clear_refusal():
    w = desktop()

    async def refuse():
        raise protocol.DosError(protocol.Status.BAD_ARGS)
    w.windows = refuse
    r = run(w, [{"do": "wait", "for": "window_gone", "text": "x"}, {"do": "click", "window": "x", "control": "OK"}])
    assert r["result"] == "stuck" and "may be older" in r["why"]


def test_no_answer_is_reported_not_raised():
    w = desktop()

    async def silent(*a, **k):
        raise asyncio.TimeoutError()
    w.click = silent
    r = run(w, [{"do": "click", "x": 1, "y": 1}])
    assert r["result"] == "stuck" and "didn't answer" in r["why"]


def test_picture_only_when_stuck_and_asked():
    w = desktop()
    assert "png" not in run(w, [{"do": "click", "window": "x", "control": "y"}])
    assert "png" not in run(w, [{"do": "sleep", "seconds": 0}], picture=True)
    assert w.looked == 0
    assert run(w, [{"do": "click", "window": "x", "control": "y"}], picture=True)["png"].startswith(b"\x89PNG")


# ---- a whole one ----
def test_change_the_ip_address_start_to_end():
    """Control Panel's Network, as doc/SCRIPTS.md has it (the windows here are made up to its shape)."""
    w = desktop()
    net = [None]

    def open_network():
        h = w.window(10, "Network")
        w.control(h, 400, "The following &network components are installed:", cls="Static")
        w.control(h, 401, "", cls="ListBox")
        p = w.control(h, 403, "P&roperties")
        w.control(h, 1, "OK")
        w.on_click[p["hwnd"]] = open_tcpip
        net[0] = h

    def open_tcpip():
        h = w.window(11, "TCP/IP Properties")
        s = w.control(h, 500, "&Specify an IP address:")
        w.control(h, 501, "&IP Address:", cls="Static")
        w.control(h, 502, "", cls="Edit")
        w.control(h, 503, "S&ubnet Mask:", cls="Static")
        w.control(h, 504, "", cls="Edit")
        ok = w.control(h, 1, "OK")
        w.on_click[ok["hwnd"]] = lambda: w.close(h)
        w.on_click[s["hwnd"]] = lambda: None

    w.on_keys["{Enter}"] = open_network
    steps = [
        {"do": "keys", "keys": "{Ctrl+Esc}r"},
        {"do": "wait", "for": "window", "text": "Run", "timeout": 3,
         "else": [{"do": "keys", "keys": "control netcpl.cpl"}, {"do": "keys", "keys": "{Enter}"}]},
        {"do": "wait", "for": "window", "text": "Network", "timeout": 20, "fail": "Network didn't open"},
        {"do": "keys", "keys": "t"},
        {"do": "click", "window": "Network", "control": "Properties"},
        {"do": "wait", "for": "window", "text": "TCP/IP Properties", "timeout": 10},
        {"do": "click", "window": "TCP/IP", "control": "Specify an IP address"},
        {"do": "set", "window": "TCP/IP", "after": "IP Address", "cls": "Edit", "text": "192.168.0.5"},
        {"do": "set", "window": "TCP/IP", "after": "Subnet Mask", "cls": "Edit", "text": "255.255.255.0"},
        {"do": "click", "window": "TCP/IP", "control": "OK"},
        {"do": "wait", "for": "window_gone", "text": "TCP/IP Properties", "timeout": 10},
        {"do": "stop", "message": "address set; Network is still open"},
    ]
    r = run(w, steps)
    assert r["result"] == "finished", r
    assert r["message"] == "address set; Network is still open"
    assert codes("192.168.0.5") in w.typed and codes("255.255.255.0") in w.typed
    assert r["windows"] == ["Network", "Program Manager"]
    assert json.dumps(r)                              # the report is plain data


def test_the_examples_in_the_doc_are_valid_scripts():
    import os
    import re
    doc = open(os.path.join(os.path.dirname(__file__), "..", "doc", "SCRIPTS.md"), encoding="utf-8").read()
    blocks = [b for b in re.findall(r"```json\n(.*?)```", doc, re.S) if b.lstrip().startswith("[")]
    assert len(blocks) == 2
    for b in blocks:
        script.validate(b)


# ---- the tools (comrade/server.py) ----
def _server(win):
    """The bridge with one machine's link stood in for, and `win` as its Windows helper. None where the bridge
    can't be loaded (the stand-in test runner)."""
    server = pytest.importorskip("comrade.server")
    if not hasattr(server, "script_run"):
        return None
    cm = object()
    win.cm = cm
    server._state["cm"] = cm
    server._state["win_helper"] = win
    return server


def _done(server):
    server._state.pop("cm", None)
    server._state.pop("win_helper", None)


def test_tools_list_windows_and_controls():
    w = desktop()
    h = w.window(2, "Display Properties")
    w.control(h, 12, "&Apply", enabled=False)
    w.window(3, "", active=False)
    server = _server(w)
    if server is None:
        return
    try:
        r = asyncio.run(server.windows_list())
        assert [x["title"] for x in r["windows"]] == ["Program Manager", "Display Properties"]
        assert len(asyncio.run(server.windows_list(all=True))["windows"]) == 3
        r = asyncio.run(server.window_controls(window="display"))
        assert r["window"] == "Display Properties" and r["hwnd"] == 2
        assert r["controls"][0]["title"] == "&Apply" and r["controls"][0]["enabled"] is False
        assert asyncio.run(server.window_controls(hwnd=2))["controls"][0]["id"] == 12
        with pytest.raises(RuntimeError, match="no window titled 'Nope'.*'Display Properties'"):
            asyncio.run(server.window_controls(window="Nope"))
    finally:
        _done(server)


def test_tools_wait_and_run_a_script(tmp_path=None):
    w = desktop()
    w.clock.sleep = asyncio.sleep                       # (the tool runs on real time: keep the waits short)
    server = _server(w)
    if server is None:
        return
    try:
        r = asyncio.run(server.window_wait(stages=[{"kind": "window", "text": "program"}], seconds=1))
        assert r["result"] == "fired" and r["title"] == "Program Manager"
        with pytest.raises(ValueError):
            asyncio.run(server.window_wait(stages=[{"kind": "smoke", "text": "x"}]))
        r = asyncio.run(server.script_run(steps=[{"do": "keys", "keys": "a"}, {"do": "click", "window": "Nope", "control": "OK"}]))
        assert r["result"] == "stuck" and r["step"] == "2" and r["windows"] == ["Program Manager"]
        r = asyncio.run(server.script_run(steps=[{"do": "click", "window": "Nope", "control": "OK"}], picture=True))
        assert json.loads(r[0].text)["result"] == "stuck" and r[1].type == "image"
        with pytest.raises(ValueError):
            asyncio.run(server.script_run(steps=[{"do": "dance"}]))
        with pytest.raises(ValueError):
            asyncio.run(server.script_run())
    finally:
        _done(server)


def test_tools_refuse_without_windows_calls():
    server = pytest.importorskip("comrade.server")
    if not hasattr(server, "script_run"):
        return

    class Old:
        cm = object()
    server._state["cm"] = Old.cm
    server._state["win_helper"] = Old()
    try:
        with pytest.raises(RuntimeError, match="older than window scripts"):
            asyncio.run(server.windows_list())
    finally:
        _done(server)
