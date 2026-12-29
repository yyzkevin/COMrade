# Triggers that act by themselves

A trigger, here, is something COMRADE's device in Windows watches for by itself, and a list of things it then does by
itself: move the mouse, click, press keys, wait. The bridge sets it and goes quiet. When the condition is met the
device acts at once, within a few milliseconds, and then says what it did. Nothing has to cross the link between
seeing and acting, so the reaction is as quick over a 9600 baud line as over a network.

This is for the cases where looking from the host and answering is too slow or too uneven: a game (click where the
ball shows up), a dialog that has to be answered the moment it shows, a value in memory that has to be caught. For
a slow thing, an installer's next window, say, `window_wait` (the older, single trigger of doc/WINDOWS.md) is simpler.

It works in Windows 3.1 in 386 enhanced mode and in Windows 95, with COMRADE loaded before Windows. The resident
part under plain DOS has none of it yet: see "DOS (not built)" at the end.

## What there is

Eight triggers at once, numbered 1 to 8. Each has:

- **A condition**, one of:

  | kind | what is watched | fires |
  |---|---|---|
  | `pixels_change` | a rectangle of the screen | when anything in it differs from how it was when armed, and again on each further change |
  | `colour` | a rectangle, a colour, a tolerance, a count N | when at least N of its pixels have the colour |
  | `no_colour` | the same | when fewer than N have it |
  | (one pixel) | `colour` with a rectangle of 1 x 1 and N = 1; the `triggers_arm` tool calls it `pixel` | |
  | `window`, `window_gone` | top-level windows that show, by title and class | when one is there / when none is |
  | `memory_is`, `memory_not` | 1 to 16 bytes at a linear address | when they are / are not the bytes given |
  | `memory_change` | 1 to 16 bytes | on each change |
  | `port_is`, `port_not` | an I/O port, read and masked | when it is / is not the value |

  A condition that holds for a while (a colour, a window, memory that is something, a port) fires when it *begins*
  to hold, not again and again while it goes on holding. It has to stop holding and begin again for the next firing.
  A colour fits when each of its red, green and blue is within the tolerance of the one given.

- **Steps**, at most 32, done one after the other when it fires:

  | step | |
  |---|---|
  | wait N ms | 0 to 60000 |
  | mouse | exactly what `WIN_MOUSE` takes: move to a place, a button down or up |
  | keys | 1 to 6 scan codes, as `WIN_KEYS` takes them (a key down and up is two codes) |
  | disarm | another trigger by number, all the others, or this one (it finishes its steps and does not fire again) |

  The bridge writes these from friendlier ones: a `click` is a move, a button down, a wait of 20 ms and a button up
  (so 3 or 4 device steps), `keys` takes `keys_send`'s notation.

- **Once, or again and again**: a trigger fires once and is done, or (repeat) arms itself again after its steps,
  at most so many times (1 to 65535; there is no "for ever") and not sooner than a gap (10 ms at least) after the
  firing before.
- **A time limit** after which it is put away, fired or not. 0 is no limit; the bridge's default is ten minutes.

## What it can't do, on purpose

A trigger moves the mouse, presses keys and disarms triggers. It can't run a program, read or write a file, write
memory or a port, or send anything but its own report. What it clicks and types is of course whatever is on screen
at that moment: a trigger left armed goes on clicking by itself, so every one has a limit on its firings and (by
default) on its time, and:

- `triggers_disarm` with number 0 puts all of them away in one request. Steps under way stop where they are.
- **Windows ending** puts them all away. They are not there when Windows starts again.
- **A silent host**: the bridge can tell the device a number of seconds (`triggers_arm`'s `stop_if_silent_s`, or
  `Windows.triggers_silence`). If no request of any kind comes from the host for that long, the device puts all
  triggers away and says so (result "stopped"). It starts at 0: never. That is the default because the point of a
  trigger is that the host may be away, and the firing cap and the time limit bound it anyway.

## How the screen is read

Through Windows itself: every look is `GetDC(0)`, a `BitBlt` of the rectangle into a small bitmap of the device's
own and `GetDIBits`, made in a program's own time (the same foothold the screen grab and the window lists use: a
message to Program Manager in Windows 3.1, "appy time" in Windows 95). So it works with any display driver, any
size and any number of colours, and it sees what Windows thinks is on screen. On a display with a palette (256
colours) the pixels are turned into red, green and blue through the system palette as it is at that moment.

Reading the display's memory directly would be quicker, but it only exists in a form the device can read in the
standard VGA modes. Anything above 640 x 480 in 16 colours is a card's own business (banked or linear, each
differently), and the grab code already found that out. So: GDI.

What that costs and means:

- **A look takes time**: 1 to 6 ms for one small rectangle, 6 to 8 ms for five (measured, emulated Pentium). `triggers_list` gives the last look's time as `screen_look_ms`. All screen triggers that are due are
  read in one look.
- **How often**: every `poll_ms`, 20 by default, 5 at least. After each look the device leaves Windows alone for
  twice as long as the look took and 8 ms more before the next, so that watching never takes more than a third
  of the machine. With one small rectangle and `poll_ms` 5 that comes to a look every 12 ms or so. This rule is
  there because without it looks every 5 ms starved Windows: Windows 95 no longer opened the Start menu on a
  click, and Windows 3.1 took up to half a second to get to a key.
- **Something shown for less than the time between two looks can be missed**, and `pixels_change` compares with
  the look before only by a checksum of the rectangle: a change and a change back between two looks is not seen.
- **A rectangle** is at most 4096 pixels and 256 a side: 64 x 64, 256 x 16, 128 x 32. Watch a small part where the
  thing must show up, not the whole playing field; use several triggers for several places.
- **A program that takes its time** (does not take its messages) makes the looks wait, as it makes the screen grab
  wait. Windows 3.1 is worse at this than Windows 95.
- **What goes past Windows is not seen.** A DOS box that fills the screen is not Windows' screen at all: the looks
  then see Windows' own picture, which stands still, and nothing fires (tried: see "What was tried"). A program
  that writes to the card directly while Windows is on screen (DirectDraw in exclusive full-screen mode, some WinG
  and "DCI" video paths) may or may not be seen by `BitBlt` from the screen, depending on the display driver.
  That was not tried. A game in a window that draws with GDI, WinG or DirectDraw in a window is seen as anything else.

Window triggers look at the list of top-level windows (50 ms at least between looks). Memory and port triggers don't
need Windows at all: the device looks from its own timer, every `poll_ms` (2 at least), whatever Windows is doing.
An address below 1 MB is the memory of the virtual machine Windows itself runs in (the "system VM"), not a DOS
box's. Above that it is a linear address as `mem_read` takes it. Memory that is paged out at the moment is not
looked at. A port is read by the device itself, with no regard for who Windows thinks owns it; reading some
ports changes them (a UART's data register, the VGA's 3DAh resets a flip-flop), which is the caller's to know.

## How quick

The device asks Windows for a timer interrupt every millisecond while a trigger is armed. Measured on the two test
machines (emulated: QEMU for Windows 3.1, 86Box for Windows 95; both share a host with other emulators, which adds
jitter that real hardware would not have):

| | Windows 3.1 (QEMU, 640x480x16) | Windows 95 OSR2 (86Box Pentium, 640x480x256) |
|---|---|---|
| one look at the screen, one small rectangle | 1 to 4 ms | 2 to 6 ms (five rectangles: 6 to 8 ms) |
| looks with `poll_ms` 20 (the default) | every 20 ms | every 20 ms |
| looks with `poll_ms` 5 | every 13 ms or so | every 12 ms or so |
| something the device itself caused, until its pixels were seen changed (this includes Windows drawing it) | a key (F10, the menu bar lights up): 7 to 43 ms, half of them under 14 (poll 20); 4 to 24 ms (poll 5) | a click on Start, the menu's pixels: 19 to 27 ms (poll 20), 19 to 34 ms (poll 5) |
| pixels seen changed, until the first step's key was in Windows' keyboard state | 2 to 5 ms | 2 to 6 ms |
| a wait of N ms (0, 1, 2, 5, 10, 30, 100; five runs each), until the key after it was there | N + 1 to N + 6 ms | N + 2 ms every time (N + 1 or N + 3 for 1 ms) |
| memory and port looks with `poll_ms` 2 | every 6 ms | every 3.6 ms |

Ten runs each for the screen rows, with the host otherwise idle. With three other emulators busy on the same two
processors the "until seen" times of Windows 3.1 spread out to 9 to 39 ms and the reaction to 3 to 12 ms. Times were
taken by the device's own millisecond clock, by chaining triggers: one fires on a byte the bridge writes and makes
the change, a second watches the pixels and presses Caps Lock, a third watches the keyboard state byte; the
differences between their firing times are the figures above, good to 2 ms.

So: from the pixels being there to the first action is a look period at worst (20 ms by default) plus 2 to 6 ms.
A step's wait is right to 2 ms on Windows 95 and to 6 ms on Windows 3.1 under QEMU, always late, never early.
Polling the screen faster than every 20 ms brought nothing that could be measured here, because the device then
has to leave Windows alone for most of the time between looks anyway (see "How the screen is read").

## What the host is told

Every firing is reported by an event (`WIN_EVENT`, the same unasked frame the older trigger uses, with 2 as its
first byte): which trigger, what happened (fired; fired for the last time; out of time; stopped because the host
was silent), how often it has fired in all, the time of the firing in ms since it was armed, how many of its steps
were done, and a detail (the pixel count for a colour, the first byte for memory, the port's value, the window).
The event of a firing goes out when its steps are done, so "steps done" is what really happened.

Events go out one at a time, some tens a second at best. When a trigger fires faster than that,
its events are joined: `firings` in an event says how many firings it stands for (tried: 150 firings in 1.8 s came
as 33 events, the counts adding up). Nothing is lost that way but the time of each single firing.

Events are sent on the link the trigger was armed on. Should one be lost (the link down just then), `triggers_list`
tells the same from the device's own state: for each trigger its state (free, armed, acting, done, timeout,
stopped), how often it fired, when it last did, how many steps of the last firing were done, how many looks it has had.

## From the bridge

- MCP tools: `triggers_arm` (number, kind, condition, steps, repeat, gap_ms, poll_ms, limit_s, stop_if_silent_s),
  `triggers_list` (events since the last call and the state of all; `wait_s` waits for the next event without
  asking the machine anything), `triggers_disarm` (a number, or 0 for all).
- Python: `Windows.triggers_arm()`, `.triggers_list()`, `.triggers_disarm()`, `.triggers_silence()`,
  `.trigger_events(wait_s)` in comrade/windows.py; the codec is `pack_win_watch_*`, `unpack_win_watch_list`,
  `unpack_win_event` in comrade/protocol.py.
- By hand: `tests/win/probe.py` has `warm`, `wlist`, `woff`, `wsilence`, `wevents`.

Kevin's example, "if this area's pixels change, wait 2 ms, click at 200,200, wait 30 ms, click at 300,300":

    triggers_arm(number=1, kind="pixels_change", condition={"x": 400, "y": 120, "w": 48, "h": 48},
                 steps=[{"do": "wait", "ms": 2}, {"do": "click", "x": 200, "y": 200},
                        {"do": "wait", "ms": 30}, {"do": "click", "x": 300, "y": 300}],
                 repeat=20, gap_ms=200)
    triggers_list(wait_s=30)      # -> the events, as they come

A click at a place moves the pointer there first and holds the button for 20 ms (`hold_ms`). Keys and clicks that
come in the very instant Windows is busy with something of its own (a menu just opening) can be lost on it, as a
person's would be; a `wait` of some tens of milliseconds before them is the careful form.

## On the wire

`WIN_WATCH` (0x2D), answered by `WIN_WATCH_OK` (0xAD); the exact bytes are in doc/PROTOCOL.md. In short: arm is
`0 | number | kind | flags | poll_ms:2 | limit_ms:4 | gap_ms:2 | times:2 | steps:1 | condition (24 bytes) |
steps x 8 bytes | len | title text | len | class`; `1` lists all eight (25 bytes each); `2 | number` puts one away
(0: all); `3 | seconds:2` sets the silent-host limit. The event is `WIN_EVENT` with first byte 2, 20 bytes.
`WIN_INFO`'s flags have bit 5 (0x20) set by a device that has this.

In the device it is one file, src/vxd/wwatch.inc: 440 bytes of state for each trigger, 3.5 KB of them in all,
and about 3 KB of code. COMRADE.EXE grew from 118,967 to 129,545 bytes; the resident part's size in memory did
not change (the device is only loaded by Windows).

## What was tried

On both test machines, with the COMRADE.EXE of this branch, over the serial line at 115200:

- a rectangle watched, the pixels changed, the device's own clicks and keys landed (a click on Program Manager's
  File menu and on Start opened them; Caps Lock toggled; Esc closed a menu; Alt+F, R and Ctrl+Esc, R opened Run),
  and the events said so, with the timings above;
- several at once: on Windows 95 six triggers (a change in one rectangle; a colour with tolerance 8, the same
  colour's absence, a near colour with tolerance 0 that must not fire and with tolerance 10 that must; a window
  class), four of them on the same rectangle, with different steps, each fired or stayed quiet as it should; five
  on Windows 3.1;
- again and again with a cap: three firings, the last one saying so, then done; steps done each time;
- a step that puts another trigger away, and one that ends its own repeating;
- memory (is, changed) and a port (the VGA's 3DAh), 150 to 330 firings in a few seconds, the events' counts
  adding up to the firings; a port trigger firing 80 times a second while Windows was closed down;
- the silent-host limit: set to 3 s, the triggers were put away after 3 s without a request and said "stopped";
- Windows left with four armed (3.1: Alt+F4; 95: the Shut Down dialog, answered by a trigger's own keys) and
  started again: none armed afterwards, the resident part answered in between, arming worked again;
- a full-screen DOS box on Windows 3.1: the looks went on (Windows' own picture), nothing fired while `dir`
  scrolled the DOS screen; it fired once when Windows came back to the screen and drew itself again;
- beside all this the older things still worked: `window_wait`'s trigger by its event (with a watch's event kept
  for `triggers_list` meanwhile), window and control lists, the screen grab, mouse and keys from the bridge,
  memory read and write, a DOS box read as text.

Two faults were found this way and are fixed: a trigger firing from inside the device's tick started a second
tick each time, which brought Windows down after a few hundred firings; and the resident part could be handed
the next event while it was still sending one. One thing was only observed: on Windows 95 a key pressed by a
trigger in the same instant the Start menu was opening by a click was sometimes not taken (the steps were done,
the keyboard state did not change); in the timing runs, with nothing else going on, 70 of 70 key steps were.

Not tried: DirectDraw or WinG programs; a game; real hardware; the network link through Windows with triggers
on it (the test machine with a network card did not come up for this run); more than six triggers at once;
displays above 640x480 or with more than 256 colours (the grab's code path for them is the same).

## DOS (not built)

Under plain DOS there is no Windows to ask and no device: the resident part (the TSR) would have to watch by
itself. Nothing of this is built; this is how it would go, so that it can be decided on.

- **Where it would run**: on the timer tick the resident part already hooks (INT 08h, 18.2 times a second), or
  with the timer set faster for as long as a trigger is armed (the resident part would then call the old handler
  at the old rate, as programs that speed the timer up do). 18.2 Hz means up to 55 ms before a change is seen;
  a game that reprograms the timer itself takes that choice away, which has to be found out per game.
- **What it could watch**, in the same table format as `WIN_WATCH` (same kinds, same condition bytes, same steps,
  so the bridge and the tools stay one):
  - *the screen*: text mode is the easy one: characters and attributes at B800:0000, "this cell is / is not /
    changed". Graphics are the display's memory read directly: mode 13h (320 x 200, one byte a pixel at A000:0000)
    is easy; the 16-colour planar modes need the four planes read through the graphics controller, which means
    changing its registers from inside an interrupt and putting them back, with care for a program that is in the
    middle of its own drawing; SVGA modes are not practical (bank switching under a running game). A colour there
    is a colour *number*, not red, green and blue (or the DAC is read as well).
  - *memory*: bytes at a segment:offset are / are not / changed. The cheapest and often the best for a game
    (a score, a state byte).
  - *an I/O port*: read, masked, compared, with the same caution about ports that change when read.
- **What it could do**: put keys into the BIOS keyboard buffer (as the resident part does now for `keys_send`) or
  call the keyboard interrupt with scan codes for programs that read the keyboard themselves; mouse events through
  the mouse driver's own INT 33h functions (set position; buttons only where the program polls the driver, since a
  DOS program's mouse handling is its own); waits counted in ticks (so 55 ms steps unless the timer is sped up).
- **Reporting**: the same event frame on the link, sent from the resident part's main loop, not from inside the
  timer interrupt; joined when they come faster than the line takes them.
- **As an optional piece**: the resident part's size matters (it is what is left of the 640 K for the program
  being watched). So this would be a part that is only loaded when asked for (`COMRADE /TRIG`, or loaded and let
  go by a command while resident, if that can be done without moving what is already there), with a fixed, small
  table: four triggers of about 100 bytes each and 1 to 1.5 KB of code is a fair guess, nothing when not loaded.
- **Open questions**: how much the tick handler may do before a game's timing suffers (a 4096-pixel compare on
  an 8088 is not free); whether planar modes are worth their risk; whether the mouse part is worth having at all
  under DOS; protected-mode games (DOS extenders), where the tick still comes but the game's memory above 1 MB
  is out of the resident part's reach.
