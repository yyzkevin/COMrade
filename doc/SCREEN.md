# The screen channel

A machine in COMrade has channels, in any mix:

| Channel | What it is | Good for |
|---|---|---|
| network, serial | `COMRADE.EXE` on the machine, over TCP/IP or a serial line | exact text, console output, files, memory, ports |
| screen | the machine's picture, keyboard and mouse from outside it | everything the agent can't reach: BIOS setup, boot menus, Windows, games, a machine without the agent |

The screen channel needs nothing on the machine. A machine can have it alone.

## Endpoints

| Endpoint | Screen of | Text | Keys, held keys | Mouse |
|---|---|---|---|---|
| `86box:SOCKET` | 86Box with `--automation unix:/PATH` (or `tcp:PORT`) | exact, in text modes | yes, yes | by distance; to a pixel with a tablet configured, or a driver in the guest that follows positions (builds with a `pointer` request) |
| `qemu:SOCKET` | QEMU with `-qmp unix:/PATH,server=on,wait=off` | picture | yes, yes | by distance; to a pixel with `-device usb-tablet` |
| | QEMU with `-monitor unix:/PATH,server=on,wait=off` | picture | yes, no | no |
| `x11:DISPLAY/WINDOW NAME` | a window on an X display, e.g. `x11::1/dosbox` for DOSBox-X; without a name, the whole display | picture | yes, yes | to a pixel, by distance |
| `screen:SOCKET` | any program that speaks the protocol below; the 5250 terminal of an IBM midrange system when it offers `fields` | as it says | as it says | as it says |

`SOCKET` is a path or `HOST:PORT`. Join the screen to a machine's other endpoints with `+`:

```
python -m comrade --machine vm=tcp:127.0.0.1:7777+86box:/run/vm.sock --machine setup=qemu:/run/q.mon
```

or, while it runs, `machine_add("vm", "tcp:127.0.0.1:7777+86box:/run/vm.sock")`, or `screen_attach(endpoint, machine)` for a
machine that is there already. An endpoint can't hold a `+` of its own (in a path or a window's name).

What each needs on the bridge's computer:

- Waiting on a picture: Pillow, `pip install 'comrade[screen]'`. Text screens don't need it.
- Waiting for words on a picture: the `tesseract` program.
- `x11:`: `xdotool`, and ImageMagick's `import`.
- `qemu:`, and `86box:` builds that write pictures to a file: a folder both can see. When the emulator is in a container or runs
  as another user, name one in `COMRADE_SHOT_DIR`.
- `86box:HOST:PORT`: 86Box's token, in the file `COMRADE_86BOX_TOKEN_FILE` names.

## Tools

| Tool | Does |
|---|---|
| `screen` | types or presses keys, waits for a text, a change or stillness, and gives the screen back: one step |
| `screenshot` | the picture now |
| `mouse_move`, `mouse_click` | the mouse |
| `keys_send`, `key_down`, `key_up` | go through the screen's keyboard when there is one; `via="agent"` or `"screen"` picks |
| `screen_read` | the agent's text screen; without an agent, the screen channel's own text where it has it |
| `screen_attach`, `screen_detach` | give a machine a screen channel, or take it away |

```
screen(keys="{Del}", until="setup utility")          press Del, wait until SETUP is there
screen(text="FORMAT C: /S\n", until="Proceed")       type, wait for the question
screen(keys="Y{Enter}", until="complete|failed", seconds=600)
screen(keys="{Alt+N}")                               press, wait until the screen has settled
screen(gone="Please wait")                           wait until that text is gone
```

A text screen comes back as text, any other as its picture. The text is the screen channel's own when it has it (86Box), else
the agent's when COMRADE answers and the machine is in a text mode; `picture=true` gives the picture regardless. If the agent stops
answering while `screen` waits, it goes on with pictures. `screen` also works on a machine with only the agent, on text screens.

How it waits, the same for every kind of screen:

- The first look is taken before the keys go out. After keys the screen counts as settled once something has moved and then stood
  still, or when nothing has moved for a few seconds, so a picture of the old screen isn't taken for the new one.
- A blinking cursor isn't a change.
- Waiting for words (`until`, `gone`), it also comes back when nothing on the screen has changed for a minute: the machine may be
  asking something nobody expected, or hang. `stall` sets that time; `stall=0` waits the whole `seconds`.
- A program that runs the bridge can end a wait early: set `COMRADE_NEWS_FILE` to a file's path and touch that file. The tool then
  returns at once and says that there is news.
- A screen that is away for a moment (a restart) is looked at again.
- On a picture, words are found by OCR: wait for whole words of three letters or more, not for `C:\>`.

### A 5250 terminal (IBM midrange systems: AS/400, System/38)

A machine whose channel offers `fields` is worked at its terminal, and shows as `mode: terminal`, `kind: midrange` in `machines_list` and
`status`, with the health of the terminal's session. There is no COMRADE agent for such a system: files go over FTP or on a tape, and
the tools that need an agent say so. `screen` then does this:

```
screen(fill={"User": "ME", "Password": "..."}, keys="{Enter}")                sign on
screen(fill={"command": "CRTLIB"}, keys="{F4}")                               a command's prompt
screen(fill={"Library": "TEST", "Library type": "*TEST"}, keys="{Enter}")     fill it in by label
screen(fill={"command": "DSPLIB QGPL"}, keys="{Enter}", pages=10)             a list, read to its bottom (at most 10 pages)
screen(fill={"QPRINT": "5"}, keys="{Enter}")                                  option 5 on the line of a list that says QPRINT
screen(at="Library type", keys="{F4}")                                        the cursor first, for a key that depends on it
```

- **The answer** is the exact text (never OCR), the cursor, whether the keyboard is locked and why, and every input field: number, label,
  row/column, length, value. A hidden field (a password) is marked and its value is never shown. `screen_read` gives the same as JSON.
- **`fill`** clears each field and types the value, then `text` and `keys` follow. A field is named by its number, its label (the whole, its
  beginning or a part; `Library#2` is the second with that label; `command` is the command line), `row,column`, or the text on its line in a list. A value of several lines
  fills the fields under each other, as in an editor. When a
  name fits none or several, or a value is too long, nothing is typed and the answer lists the fields.
- **Keys**: `{Enter}` `{F1}`..`{F24}` (also `{Shift+F1}` = `{F13}`) `{PageUp}` `{PageDown}` `{FieldExit}` `{Field+}` `{Field-}` `{Reset}`
  `{Attn}` `{SysReq}` `{Help}` `{Home}` `{Tab}` `{Backtab}` `{Dup}` `{Clear}` `{Print}` `{EraseInput}` `{Insert}` `{Delete}` `{Backspace}` and the
  arrows. No Esc, Ctrl or Alt.
- **Waiting**: a key that hands the screen to the system locks the keyboard until the system has answered. "Settled" is that: unlocked again on
  what came (60 s by default). Keys after such a key wait for it by themselves. Waiting for words ends early once the keyboard is
  unlocked and they aren't there, because then the system waits for the user.
- **A refusal** (a letter in a number, typing outside a field) ends the step: the answer says why, what wasn't sent, and shows the screen.
  `{Reset}` unlocks; `fill` does that by itself.

One session drives a machine at a time (see "One box, many sessions" in the README). The lock is the agent link's, or the screen's on
a machine without one. Parking closes the screen channel too.

## The screen socket

For a screen COMrade has no driver for, such as an emulator in a browser tab. The program listens on a UNIX socket (or a TCP port);
the bridge connects, asks one JSON object a line, and waits for the one-line answer with the same `id` before it asks again.
A refusal is `{"id": n, "ok": false, "error": "a sentence"}`.

| Request | Answer, besides `id` and `"ok": true` |
|---|---|
| `{"op": "hello", "version": 1}` (always first) | `name`, `version`: 1, `can`: any of `picture` `text` `keys` `hold` `mouse` `mouse-relative` `fast` `fields` |
| `{"op": "picture"}` | `png`: the screen now, base64 |
| `{"op": "text"}` | `lines`: its rows, or `null` when it isn't in a text mode |
| `{"op": "keys", "strokes": [["shift","a"], ["enter"]]}` | once they are typed (at most 50 strokes a request) |
| `{"op": "key", "key": "up", "down": true}` | (`hold`) |
| `{"op": "mouse", "x": 10, "y": 20, "buttons": ["left"]}` | (`mouse`) move to a pixel of the picture, then have exactly these buttons down |
| `{"op": "mouse", "dx": 5, "dy": 0, "buttons": []}` | (`mouse-relative`) the same, by a distance |
| `{"op": "fast", "on": true}` | (`fast`) run at full speed, or at its own again |

Offer only what works: a tool that needs more says so. `picture` or `text` must be there. An answer may take up to 60 s. The socket has no
login: keep it where only the bridge's user can reach it.

A stroke is the keys held together, in the order they go down; let them go in reverse. Keys are the unshifted characters of a US
keyboard (``a``-``z`` ``0``-``9`` ``- = [ ] \ ; ' ` , . /``) and `enter esc tab space backspace up down left right home end pgup pgdn ins
del caps numlock scrolllock printscreen pause menu f1`-`f12 ctrl alt shift win rctrl ralt rshift`.

### Terminals with fields

A program that has `fields` in its `can` is a 5250 terminal and answers these too. Version 1 stays version 1: what `can` doesn't say isn't asked, so
a program from before this, and a COMrade from before it, work as they did. All of it counts from 1.

| Request | Answer, besides `id` and `"ok": true` |
|---|---|
| `{"op": "hello", ...}` | as above, and if it likes `system`: what it is the terminal of, in words ("IBM 9402 A02") |
| `{"op": "screen"}` | `screen`: the object below |
| `{"op": "cursor", "row": 5, "col": 37}` | |
| `{"op": "type", "text": "DSPLIB"}` | typed at the cursor as the terminal does it |
| `{"op": "fill", "fields": [{"field": 2, "value": "*TEST"}]}` | each field cleared, then filled; all or none |
| `{"op": "key5250", "key": "enter"}` | pressed, and the keyboard locked if it is one the host answers |

`screen` holds `seq` (another number at each change), `rows`, `cols`, `text` (the rows), `cursor` [row, col], `fields` (the input fields only: `n`,
`row`, `col`, `length`, `label`, `value`, `hidden`, `numeric`), `locked`, `error` (an operator error in words, or null), `insert` and `session` (false: no host).
A hidden field's `value` is null and its place in `text` blank. `attrs` (runs of `[length, colour, flags]` for each row) and `sysreq` (the system
request line's `{"text"}` while it is open) may be there. What the terminal refuses is a refusal with its reason as the sentence. Keys are named
`enter f1`..`f24 pageup pagedown fieldexit fieldplus fieldminus reset attn sysreq help home tab backtab dup clear print eraseinput insert delete
backspace up down left right newline`.

## Writing a driver

A driver is one module in `comrade/screens/` with one class, and a line in `DRIVERS` in `comrade/screens/__init__.py`. The class derives
from `Screen` (`base.py`), is plain blocking Python, and is called from one thread at a time: no asyncio, no locks.

```python
class MyKvm(Screen):
    usage = "mykvm:HOST/PORT NUMBER"
    can = frozenset({"picture", "keys", "hold", "mouse"})

    @classmethod
    def parse(cls, rest): ...       # "10.0.0.5/3" -> {"host": "10.0.0.5", "index": 3}; ValueError if it can't be read
    @classmethod
    def show(cls, spec): ...        # and back, for lists: never a password

    def open(self): ...             # connect and log in; called before each use, so return at once when connected
    def close(self): ...            # let go, so another session or person can have it
    def grab(self): ...             # PNG bytes
    def keys(self, strokes): ...    # [("shift", "a"), ("enter",)], at a pace the machine keeps up with
    def key(self, name, down): ...
    def mouse(self, x=None, y=None, dx=0, dy=0, buttons=()): ...
```

Waiting, OCR, the motion check, the locks, parking and the tools come from COMrade; none of them know which driver they use. For
an IP KVM:

- **Login.** Take the user and password from environment variables in `open()`, not from the endpoint: endpoints are listed, logged
  and used as the name of the link lock.
- **A connection that lives.** Keep it open between calls with a thread of the driver's own for heartbeats and incoming video;
  `grab()` then returns the last whole frame, waiting for the first. After an error drop it, so the next `open()` connects again.
- **One user at a time.** `close()` is called when the session parks, when the machine is removed and when the bridge ends. A driver
  may also hang up by itself when it hasn't been used for a while.
- **Picture only.** Leave `text` out of `can`; the agent, if there is one, and OCR fill in.
- **Absolute mouse.** `x`, `y` are pixels of the picture `grab()` gives; scale them to the device's own range.
- **Slow frames.** Set `poll` (seconds between looks) and `lag` (how long after a key nothing may move before it is taken that nothing
  came of it) on the class, or on the object in `open()`.
- **Extra packages.** Import them inside the methods that need them, add an extra in `pyproject.toml`, and raise `ScreenError` with
  what to install.

- **A terminal with a form on it.** Say `fields` in `can` and give `form()`, `fill()`, `cursor()`, `type()` and `press()` (base.py); the rest is
  done once in `terminal.py`.

Test it against a stand-in for the device, as `tests/test_screens.py` does for each driver there is; `tests/test_screens_real.py` holds the tries on
real emulators.
