"""A machine worked at a 5250 terminal (screens/terminal.py), against a made-up system behind a stand-in for its relay."""

import base64
import inspect
import json
import os
import sys

import pytest
import pytest_asyncio

import mock_relay
from comrade import keymap, server
from comrade.screens import terminal as t


@pytest_asyncio.fixture
async def relay(tmp_path):
    mock_relay.PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + bytes(8) + (800).to_bytes(4, "big") + (500).to_bytes(4, "big")).decode()
    r = mock_relay.Relay(tmp_path / "t.sock")
    server.MACHINES.clear()
    server.CONFIG["no_default"] = True
    async with server._lifespan(server.mcp):
        await server.machine_add(name="as400", endpoint=f"screen:{r.path}")
        yield r
    server.CONFIG.pop("no_default", None)
    r.close()


async def scr(**kw) -> str:
    return (await server.screen_step(**kw))[0].text


def test_keys():
    assert t.parse("a{{b}}{Enter}\t{Shift+F1}{PgDn}{Field Exit}{Field+}{sysrq}{x}{Space}") == [
        ("type", "a{b}"), ("key", "enter"), ("key", "tab"), ("key", "f13"), ("key", "pagedown"), ("key", "fieldexit"),
        ("key", "fieldplus"), ("key", "sysreq"), ("type", "x ")]
    assert t.parse("{F24}{PF4}{RollUp}{Shift+Tab}") == [("key", k) for k in ("f24", "f4", "pagedown", "backtab")]
    assert t.parse("^C") == [("type", "^C")]
    assert t.text("{F3}é\n") == [("type", "{F3}é"), ("key", "enter")]
    for bad in ("{F25}", "{Alt+N}", "{Ctrl+C}", "{Enter", "}"):
        with pytest.raises(keymap.KeyParseError):
            t.parse(bad)
    with pytest.raises(keymap.KeyParseError, match="F12"):
        t.parse("{Esc}")


async def test_sign_on_and_a_command(relay):
    out = await scr(fill={"User": "QSECOFR", "password": "HUSH"}, keys="{Enter}")
    assert "answered {Enter}" in out and "Main Menu" in out and "Keyboard: unlocked" in out and "HUSH" not in out
    assert '1. ===> [20/7] 153: ""' in out
    assert relay.sent[0] == ("signon", "enter", {1: "QSECOFR", 2: "HUSH"})
    out = await scr(fill={"command": "NOPE"}, keys="{Enter}")
    assert "Command NOPE not found." in out
    relay.show("signon")
    out = await scr(fill={2: "HUSH"})
    assert "HUSH" not in out and "2. Password [7/24] 10 hidden" in out


async def test_a_prompt_by_label_number_and_second_of_a_name(relay):
    relay.show("crtlib")
    out = await scr(fill={"Library type": "*TEST", "3": 2, "Source file": "QCLSRC", "Library#2": "QGPL"})
    assert relay.got == [{"op": "fill", "fields": [{"field": 2, "value": "*TEST"}, {"field": 3, "value": "2"},
                                                   {"field": 4, "value": "QCLSRC"}, {"field": 5, "value": "QGPL"}]}]
    assert '5. Library#2 [9/32] 10: "QGPL"' in out and "3. Copies [7/30] 3 numbers" in out
    with pytest.raises(ValueError, match="2 fields are called \"Library\".*Library#2"):
        await scr(fill={"Library": "X"}, keys="{Enter}")
    with pytest.raises(ValueError, match='no input field here is called "Nope".*1 \\(Library\\)'):
        await scr(fill={"Library type": "A", "Nope": "X"}, keys="{Enter}")
    with pytest.raises(ValueError, match="10 characters, not 11. Nothing"):
        await scr(fill={2: "ABCDEFGHIJK"}, keys="{Enter}")
    assert len(relay.got) == 1 and not relay.sent
    out = await scr(fill={"Library#1": "MINE"}, keys="{Enter}")
    assert "Library MINE created." in out and relay.libs == {"MINE": "*TEST"}


def test_a_changed_value_keeps_its_label():
    """A prompt puts "> " before what was changed. A relay that reads labels from above then says the line before."""
    form = {"rows": 24, "cols": 80, "text": ["", " Type choices, press Enter.", " Library  . . . . . . > 1BAD", " Library type . . . . > *NO",
                                             "      QDB       one", "      QDB2      two"] + [""] * 18,
            "fields": [{"n": n, "row": r, "col": c, "length": w, "label": label, "value": v} for n, (r, c, w, label, v) in enumerate([
                (3, 25, 10, "Type choices, press Enter", "1BAD"), (4, 25, 5, "Library", "*NO"), (5, 2, 1, "Opt", ""), (6, 2, 1, "Opt", ""),
                (24, 2, 79, "System request", "")], 1)]}
    assert [f["label"] for f in t.fields(form)] == ["Library", "Library type", "Opt", "Opt#2", "System request"]
    assert t.find(form, "Library")["n"] == 1 and t.find(form, "library type . . :")["n"] == 2
    assert t.find(form, "qdb")["n"] == 3 and t.find(form, "QDB2")["n"] == 4


def test_a_system_38s_command_entry():
    """Thirteen free lines under each other: a command begins on the one with the ::."""
    form = {"rows": 24, "cols": 80, "text": [""] * 5 + ["        :: DSPLIB X", "           Library X not found.", "        ::"] + [""] * 16,
            "cursor": [8, 12], "fields": [{"n": r - 7, "row": r, "col": 12, "length": 58, "label": "not found", "value": ""} for r in range(8, 19)]}
    assert t.find(form, "command")["n"] == 1 and t.find(form, "9/12")["n"] == 2


def test_an_editor():
    """Many fields that are alike are said once, and lines of text go into the fields under each other."""
    form = {"rows": 24, "cols": 80, "text": ["", " SEU==>", " *************** Beginning of data ****"] + [""] * 21, "cursor": [4, 9],
            "fields": [{"n": 1, "row": 2, "col": 9, "length": 20, "label": "SEU", "value": ""}]
            + [{"n": 2 * r + k - 6, "row": r, "col": c, "length": w, "label": label, "value": v} for r in range(4, 10)
               for k, (c, w, label, v) in enumerate([(1, 7, "FMT **", "'''"), (9, 70, "*************** Beginning of data ******", "")])]}
    out = t.show(form)
    assert "3, 5, 7, 9, 11, 13. Beginning of data [4 to 9/9] 70: \"\" each" in out and len(out.split("\n")) < 32
    assert t.under(form, "4,9", "PGM\n  CALL X\nENDPGM\n") == [{"field": 3, "value": "PGM"}, {"field": 5, "value": "  CALL X"}, {"field": 7, "value": "ENDPGM"}]
    with pytest.raises(ValueError, match="7 lines, and only 6 fields"):
        t.under(form, 3, "\n".join("ABCDEFG"))


async def test_keys_wait_for_the_system_between_them(relay):
    relay.show("menu")
    out = await scr(text="CRTLIB\n", keys="AB{Tab}*TEST{Enter}WRKTHING{Enter}")
    assert relay.libs == {"AB": "*TEST"} and "Work with Things" in out
    assert [x["op"] for x in relay.got] == ["type", "key5250", "type", "key5250", "type", "key5250", "type", "key5250"]


async def test_lists(relay):
    relay.show("list")
    out = await scr(pages=10)
    assert "2 earlier pages" in out and out.index("THING00") < out.index("THING04") < out.index("THING08")
    assert out.count("Work with Things") == 2 and "Bottom" in out and "More..." not in out      # the first page's and the last's
    assert "1. Opt [4/2] 2: \"\"   on the line: THING06 number 6" in out
    await scr(fill={"thing07": "5"})
    assert relay.fields[1]["value"] == "5"
    with pytest.raises(ValueError, match="say which by number"):
        await scr(fill={"Opt": "5"})
    relay.show("menu")
    relay.text[23] = "A message that goes on".ljust(77) + "+  "
    assert "earlier page" not in await scr(pages=3) and not relay.sent[2:]      # not a list
    relay.page = 0
    relay.show("list")
    out = await scr(pages=2)
    assert "THING03" in out and "THING06" not in out and "More..." in out


async def test_an_operator_error(relay):
    relay.show("crtlib")
    out = await scr(at="Copies", text="1x", keys="{Enter}")
    assert out.startswith("The terminal refused: 0009: This field takes numbers only. Not sent: {Enter}")
    assert "LOCKED by an operator error: 0009" in out and "{Reset} unlocks" in out and not relay.sent
    assert "LOCKED by an operator error" in await scr()
    out = await scr(keys="A")
    assert "operator error" in out and "Not sent: the text" in out
    out = await scr(keys="{Reset}")
    assert "Keyboard: unlocked. Cursor: row 7, column 31, in field 3" in out
    out = await scr(at="1,5", text="A")
    assert "0005: The cursor is not in an input field" in out
    out = await scr(fill={"Library type": "*PROD"})        # named fields: the error is in nobody's way
    assert "error was reset first" in out and "Keyboard: unlocked" in out


async def test_waiting_where_nothing_can_be_typed(relay, monkeypatch):
    """A System/38's service monitor works with the keyboard unlocked: that it stands still says little."""
    monkeypatch.setattr(t, "UNASKED", 0.6)
    relay.show("menu")
    assert '"LOADED" is there' in await scr(fill={"command": "LOAD"}, keys="{Enter}", until="LOADED")
    monkeypatch.setattr(t, "SHUT", 0.9)
    out = await scr(keys="{Enter}", until="Nope")
    assert "no input fields and hasn't changed for 1 s: the system waits for a key, or is still at work" in out


async def test_waiting(relay):
    relay.show("menu")
    out = await scr(fill={"command": "HANG"}, keys="{Enter}", seconds=1)
    assert out.startswith("The keyboard is still locked") and "LOCKED: the system is working" in out
    out = await scr(keys="{Tab}", until="Done")             # goes on waiting, and types once it may
    assert '"Done" is there' in out
    out = await scr(fill={"command": "HANG"}, keys="{Enter}", until="Done|Failed")
    assert '"Done" is there after 3' in out                 # the old "Done" on the screen isn't taken for the new one
    out = await scr(keys="{Enter}", until="Nope", stall=1)
    assert "isn't there, and the keyboard is unlocked" in out
    assert "The screen changed" in await scr(fill={"command": "X"}, keys="{Enter}", until="change")
    assert "is gone" in await scr(fill={"command": "WRKTHING"}, keys="{Enter}", gone="Main Menu")
    assert "screen now" in await scr()


async def test_system_request_and_power_down(relay):
    relay.show("menu")
    assert "system request line is open" in await scr(keys="{SysReq}")
    await scr(keys="{Reset}")
    out = await scr(fill={"command": "PWRDWNSYS"}, keys="{Enter}")
    assert "no session with the system" in out and "Keyboard: no session: the system is off" in out
    out = await scr(text="A", seconds=3)
    assert "no session" in out and "Not sent: the text" in out
    relay.session, relay.locked, relay.text = True, True, [""] * 23 + ["- System not available - varied off"]
    assert "There is no session" in await scr(until="settle")         # (the console's own line says it too)
    relay.session = False
    st = await server.status()
    assert st["health"]["routes"]["terminal"]["state"] == "none" and st["screen"]["session"] is False


async def test_what_kind_of_machine_it_is(relay):
    m = (await server.machines_list())["machines"][0]
    assert m["mode"] == "terminal" and m["connected"] and m["kind"] == "midrange" and m["system"] == "IBM 9402 A02"
    assert m["health"]["routes"]["terminal"]["state"] == "ok" and m["screen"]["keyboard"] == "unlocked"
    assert (await server.status())["kind"] == "midrange"
    got = await server.screen_read(annotate_cursor=True, include_cells=True)
    assert got["cursor"] == {"row": 6, "col": 24} and got["text"].split("\n")[5].endswith("\u2588") and len(got["attrs"]) == 24
    assert [(f["label"], f["value"]) for f in got["fields"]] == [("User", ""), ("Password", None)] and not got["locked"]
    assert (await server.keys_send(keys="BOB{Tab}"))["keyboard"] == "unlocked" and relay.fields[0]["value"] == "BOB"
    assert (await server.screenshot())[0].type == "image"
    assert [x.type for x in await server.screen_step(picture=True)] == ["text", "image"]
    with pytest.raises(RuntimeError, match="5250 terminal"):
        await server.mouse_click(x=1, y=1)
    with pytest.raises(RuntimeError, match="5250 terminal"):
        await server.key_down(key="a")


@pytest.mark.parametrize("name", ["file_read", "file_write", "file_stat", "file_hash", "file_setattr", "dir_list", "mem_read", "mem_write", "mem_dump",
                                  "mem_find", "io_in", "io_out", "run_command", "console_read", "reboot", "update_agent", "check_update",
                                  "bootstrap_agent", "windows_list", "window_controls", "script_run", "nt_status", "windows_network"])
async def test_the_agents_tools_say_what_to_do_instead(relay, name):
    fn = {**vars(server)}[name]
    some = {"address": "0:0", "length": 1, "port": 1, "value": 1, "data": "00", "steps": [{"do": "keys", "keys": "a"}]}
    args = {k: some.get(k, "x") for k, p in inspect.signature(fn).parameters.items() if p.default is inspect.Parameter.empty or k == "steps"}
    with pytest.raises(Exception, match="IBM midrange system, which has no COMRADE agent.*FTP or on a tape"):
        await fn(**args)
    assert not relay.got


async def test_a_program_from_before_fields_is_what_it_was(relay, tmp_path):
    old = mock_relay.Relay(tmp_path / "old.sock", can=("text", "keys"))
    try:
        await server.machine_add(name="old", endpoint=f"screen:{old.path}")
        out = await scr(keys="a{Enter}", still=0.3, seconds=5, machine="old")
        assert "Text screen" in out and old.got == [{"op": "keys", "strokes": [["a"], ["enter"]]}]
        with pytest.raises(ValueError, match="fill, at and pages are for a 5250"):
            await scr(fill={"a": "b"}, machine="old")
        with pytest.raises(RuntimeError, match="only a screen channel"):
            await server.run_command(command="dir", machine="old")
    finally:
        old.close()


async def test_over_mcp(relay):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    await server.link_release()
    params = StdioServerParameters(command=sys.executable, args=["-m", "comrade", "--machine", "as400=screen:" + relay.path],
                                   env={**os.environ, "PYTHONPATH": os.path.dirname(os.path.dirname(os.path.abspath(__file__)))})
    async with stdio_client(params) as (r, w), ClientSession(r, w) as c:
        await c.initialize()
        out = await c.call_tool("screen", {"fill": {"User": "ME"}, "keys": "{Enter}"})
        assert not out.isError and "Main Menu" in out.content[0].text
        out = await c.call_tool("screen", {"fill": json.dumps({"1": "WRKTHING"}), "keys": "{Enter}", "pages": 3})      # (as some models write it)
        assert not out.isError and "THING08" in out.content[0].text
        out = await c.call_tool("file_read", {"path": "X"})
        assert out.isError and "FTP" in out.content[0].text
