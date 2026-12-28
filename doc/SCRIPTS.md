# Window scripts

A model drives a machine one turn at a time: look, think, press, look. In Windows most of those turns are
known in advance ("open the dialog, click Properties, wait for the next window, fill the field"). A window
script is that sequence as plain data. The bridge runs it against COMRADE's device in Windows and reports
once: at the end, or at the step it got stuck on.

Scripts work where COMRADE's device does: Windows 3.1 in 386 enhanced mode and Windows 95, with COMRADE
loaded from AUTOEXEC.BAT before Windows (see [WINDOWS.md](WINDOWS.md)). They need a COMRADE.EXE and a bridge
that know the window list (`windows`, `controls`, `wait_for` in `comrade/windows.py`).

**Status:** the engine and its tools are tested against a stand-in for the Windows helper
(`tests/test_script.py`). Nothing here has been run against a real Windows yet, and the two examples below
are written from how Windows 95 lays out those dialogs, not from a run: expect to adjust titles and texts.

## The tools

| Tool | What it does |
|---|---|
| `windows_list` | The windows on the screen: title, class, handle, place, which is active |
| `window_controls` | A window's buttons, fields, lists and labels, with their text and place |
| `window_wait` | Wait in the machine for a window to come or go, or a control to appear |
| `script_run` | Run a list of steps; one report back |

Use the first three instead of a picture whenever the question is "what is open", "what does this dialog
say" or "has it finished": they are a few hundred bytes and exact. Use `script_run` whenever the next few
steps are known.

## A script

A JSON list of steps (or `{"steps": [...]}`). Each step is an object with `"do"` and that step's fields.
`"note"` is allowed on any step and ignored. Nothing in a script is code.

| `do` | Fields | What happens |
|---|---|---|
| `keys` | `keys`, `pause` | Types into the window with the keyboard, in `keys_send`'s notation: text as it is, `{Enter}` `{Tab}` `{F1}`, `{Alt+F}`, `{Ctrl+Esc}`, `{{` for a brace. `pause`: seconds to wait after |
| `click` | `window`, then `control` \| `id` \| `after` \| `cls`, `nth`, `exact`; or `x`, `y`; `button`, `double` | Clicks the middle of a control found by name, or a pixel |
| `set` | as `click` (no `x`, `y`), `text`, `clear` | Clicks a text field, clears it (`clear: false` leaves it), types `text` exactly as written |
| `wait` | `for`, `text`, `cls`, `timeout`, `else` \| `fail`; or `stages` | Waits for `window`, `window_gone` or `control`. On time out: runs `else` and goes on, or stops with `fail`, or stops with its own message |
| `check` | `window`, optional control fields, `then`, `else` | Is the window (and control) there now? Runs one branch |
| `read` | `window`, `as` | Puts the window's controls in the report under `read` |
| `sleep` | `seconds` | Waits |
| `label` | `name` | A place to come back to (top list only) |
| `goto` | `label`, `max` | Goes there; at most `max` times (default 20), then the script is stuck |
| `stop` | `message`, `ok` | Ends: finished, or stuck when `ok` is false |

### Finding things

- **Windows** are found by title. A part is enough and case doesn't count; `exact: true` wants the whole
  title. Of several, the active one is taken. With no `window`, the active window is meant. Hidden windows
  are never matched.
- **Controls** are found in that window by:
  - `control`: its text. `&` marks are ignored (`&Apply` is `Apply`), so are dots at the end (`Browse...`).
    The control whose whole text matches comes before one that only contains it.
  - `after`: the first control after the label with this text. This is how a text field is named, since a
    field's own text is what is typed in it: `"after": "IP Address", "cls": "Edit"`.
  - `id`: its number, as `window_controls` shows it.
  - `cls`: its class (`Button`, `Edit`, `Static`, `ListBox`, `ComboBox`), alone or to narrow the others.
  - `nth`: the second, third match (from 1).
- A control that is greyed out is not clicked: the script is stuck there and says so.

### Waiting

`wait` hands the stages to COMRADE's device (`wait_for`), which watches inside the machine and answers once;
nothing crosses the link meanwhile. With a COMRADE that can list windows but not wait, the bridge looks four
times a second instead.

```json
{"do": "wait", "for": "window", "text": "Display Properties", "timeout": 10}
{"do": "wait", "timeout": 600, "stages": [
  {"kind": "window", "text": "Copying Files"},
  {"kind": "window_gone", "text": "Copying Files"}]}
```

Every wait has a timeout (10 s when it gives none). The whole script has two caps, set on `script_run`:
`max_seconds` (default 120, at most 1800) and `max_steps` (default 200, loops counted). A wait is cut short
by the script's time cap.

## The report

```json
{"result": "stuck", "step": "5", "do": "click",
 "why": "the window 'Network' has no control that says 'Properties'",
 "steps_run": 5, "seconds": 3.4,
 "matched": {"hwnd": 2136, "title": "Network"},
 "windows": ["Network", "Control Panel", "Program Manager"]}
```

- `result`: `finished` or `stuck`.
- `step`: where it ended. Steps count from 1; a step inside a branch is `4.else.1`.
- `why`: what was missing, in words. `message`: what a `stop` step said.
- `matched`: the last window a step found.
- `windows`: the titles on the screen at that moment, the active one first.
- `read`: what `read` steps collected.
- With `picture: true`, a picture of the screen is added when (and only when) it is stuck.

A script that is wrong (an unknown step, a missing field, a `goto` to nowhere) is refused before anything is
done to the machine.

## Keeping scripts in skills

`script_run` takes `file`: a JSON file on the bridge's host (inside the bridge's allowed folder,
`COMRADE_HOST_FS_ROOT`). A skill can ship the script for a task worked out once, and the model runs it by
name and reads one report.

## Example 1: open Display Properties and read its controls (Windows 95)

*Untested on a real machine.*

```json
[
  {"do": "keys", "keys": "{Ctrl+Esc}{Esc}", "note": "make sure no menu is open"},
  {"do": "keys", "keys": "{Ctrl+Esc}r"},
  {"do": "wait", "for": "window", "text": "Run", "timeout": 5, "fail": "the Run box didn't open"},
  {"do": "set", "window": "Run", "cls": "Edit", "text": "control desk.cpl"},
  {"do": "click", "window": "Run", "control": "OK"},
  {"do": "wait", "for": "window", "text": "Display Properties", "timeout": 20,
   "fail": "Display Properties didn't open"},
  {"do": "read", "window": "Display Properties", "as": "display"},
  {"do": "stop", "message": "Display Properties is open; its controls are in read.display"}
]
```

Windows 95's Run box keeps its text in a combo box; if `"cls": "Edit"` finds nothing there, type instead:
replace the `set` and `click` steps with `{"do": "keys", "keys": "control desk.cpl{Enter}"}`.

## Example 2: open Network and reach the TCP/IP address fields (Windows 95)

*Untested on a real machine.* It stops with the address fields filled in and the dialogs still open, so the
model can look before anything is confirmed: OK on both dialogs is what makes Windows ask to restart.

```json
[
  {"do": "keys", "keys": "{Ctrl+Esc}r"},
  {"do": "wait", "for": "window", "text": "Run", "timeout": 5, "fail": "the Run box didn't open"},
  {"do": "keys", "keys": "control netcpl.cpl{Enter}"},
  {"do": "wait", "for": "window", "text": "Network", "timeout": 20, "fail": "Network didn't open"},
  {"do": "click", "window": "Network", "cls": "ListBox"},
  {"do": "keys", "keys": "t", "note": "the list goes to the first entry starting with T: TCP/IP"},
  {"do": "click", "window": "Network", "control": "Properties"},
  {"do": "wait", "for": "window", "text": "TCP/IP Properties", "timeout": 10,
   "fail": "TCP/IP isn't installed, or another component was selected"},
  {"do": "check", "window": "TCP/IP Properties", "control": "Specify an IP address",
   "else": [{"do": "stop", "ok": false, "message": "the IP Address page isn't the one showing"}]},
  {"do": "click", "window": "TCP/IP Properties", "control": "Specify an IP address"},
  {"do": "set", "window": "TCP/IP Properties", "after": "IP Address", "cls": "Edit", "text": "192.168.0.5"},
  {"do": "set", "window": "TCP/IP Properties", "after": "Subnet Mask", "cls": "Edit", "text": "255.255.255.0"},
  {"do": "read", "window": "TCP/IP Properties", "as": "tcpip"},
  {"do": "stop", "message": "address typed in; TCP/IP Properties and Network are still open"}
]
```

Windows 95's address fields are a control of their own (four small fields in one), so `set` may need
`"cls"` changed to what `window_controls` shows for them, or the text typed with dots moving between the
parts. That is the kind of detail a first run against a real machine settles; once settled, the script is
kept and costs one tool call.
