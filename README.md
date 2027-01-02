# COMrade

**Agentic control of a real, vintage MS-DOS machine — from Codex, Claude Code, or any MCP-capable agent, over a serial cable.**

COMrade lets a modern AI coding agent drive an actual DOS PC the way a person would, but programmatically and losslessly: watch its screen and console output, type commands and run programs, read and write files, list directories, and even poke raw memory and I/O ports — all over a single RS-232 serial line, or over Ethernet through the machine's packet driver, with no screen-scraping guesswork.

It is two small pieces:

- **`COMRADE.EXE`** — a resident TSR for DOS (16-bit real mode, Open Watcom; ~46 KB resident on a serial line, ~60 KB over TCP/IP, ~69 KB both, ~14 KB more with compression, `/LZ`) that services its link *at interrupt level* while any foreground program runs (`COMMAND.COM`, an editor, a compiler).
- **`comrade`** — a Python [MCP](https://modelcontextprotocol.io) server that exposes the DOS box to Codex, Claude Code, or another MCP-capable client as a clean set of tools.

Verified on **real MS-DOS 6.22** (and FreeDOS) under QEMU: end-to-end suite **22/22** over serial and over TCP/IP (both directions), Python unit suite **118/118**. A prebuilt `dist/COMRADE.EXE` ships in the repo, so you don't need the Watcom toolchain just to use it. GitHub Actions rebuilds it with Open Watcom whenever the DOS source (`src/`, `build.sh`) changes on main and commits it back, so it always matches the source; pull requests get a test build.

---

## Why

Bringing up and debugging vintage hardware (here, an IBM PC110-class 486 palmtop) means a lot of "type this, watch that, read this file, peek that register." COMrade turns all of that into tool calls an agent can make — so you can ask Codex or Claude Code to *"run the build and show me the errors,"* *"dump the BIOS data area,"* or *"check the PIC mask,"* and it just happens, on the real metal, over a serial cable.

The hard part is doing it **reliably while another program owns the machine**. COMrade captures the character stream at the DOS output interrupt (so nothing scrolls past unseen), injects keystrokes through the BIOS buffer, and does file I/O only in DOS-safe windows — all from a tiny interrupt-driven resident that never blocks the foreground.

## What it can do

- **Lossless console capture.** Hooks INT 29h (DOS "fast console output") into a ring, so fast scrolling and large dumps (`DIR /S`, compiler output, `TYPE` of a big file) are captured in full — not just whatever's on screen at snapshot time.
- **Live screen snapshots.** B800 text-mode reads — chars, per-cell attributes, and cursor — for TUIs/editors and driving text menus.
- **Be the keyboard.** Inject keystrokes two ways: into the **BIOS type-ahead buffer** (DOS / `INT 16h` programs), or as raw **make/break scancodes through the 8042 controller** — a real `INT 9`, so it also reaches games and full-screen apps that read the hardware directly. `key_down`/`key_up` hold and release keys. Or `run_command` to type-run-and-collect-output in one call.
- **Out-of-band filesystem.** Read, write, list, stat, and change attributes of files — directly via DOS calls, no console or keystrokes involved. Files can also stream **disk-to-disk** between the box and the bridge host (`file_read dest_path` / `file_write src_path`) without ever entering the model's context — verified end-to-end with a whole-file CRC-32 and retried on mismatch. A transfer goes as a **stream** where the box's COMRADE can: one request, and the pieces follow each other without a request and an answer for each (`transfer="auto"`, the default; `"chunk"` moves it piece by piece, `"stream"` insists). A stream can be stopped half way, other requests are answered while it runs, and a written one is OK only once the file is closed on the box's disk. Either way the file stays open on the box between pieces, the pieces are larger where the link gains from them (the link through Windows' TCP/IP), and on Windows 95 the file goes through Windows' own ring 0 file service.
- **See and drive it from outside.** A machine can also have a *screen channel*: its picture, keyboard and mouse through 86Box's or QEMU's control socket, an X window (DOSBox-X), or any program that speaks a small socket protocol. It works in BIOS setup, Windows and games, with or without the agent. The `screen` tool types, waits for a text, a change or stillness, and gives the screen back in one step. An IBM AS/400 or System/38 is worked the same way at its 5250 terminal: fields filled in by their labels, and waiting for the system's answer instead of guessing. See **[doc/SCREEN.md](doc/SCREEN.md)**.
- **Stays with you into Windows.** COMRADE keeps its link while Windows runs. In 386 enhanced mode (Windows 3.1 and Windows 95 by design; so far run on 3.1 in emulators only) Windows loads COMRADE's own device from the same EXE, and the resident part becomes the pipe: the device answers from inside Windows by making Windows' own calls, the screen through GDI, the mouse through `mouse_event`, files and memory through Windows, with nothing installed there. See **[doc/WINDOWS.md](doc/WINDOWS.md)**.
- **Direct hardware access.** Read/write any real-mode memory address and `IN`/`OUT` any I/O port — a `DEBUG`-style poke tool for chipset/driver bring-up.
- **Versioned, and updates itself over the wire.** Every build stamps a version into the binary (reported in HELLO); `check_update` tells you whether the agent on the box matches the `COMRADE.EXE` on your host, and `update_agent` pushes a new one — backing up the old, verifying the write, and rebooting into it while the bridge auto-reconnects.
- **Squeezed for the wire, if you want.** With `/LZ` replies are LZSS-compressed (~3× on real output), worth it when 115200 baud is the bottleneck; it costs ~15 KB of memory, so it is off by default.
- **Resilient bridge.** Auto-reconnects; the MCP server starts even if the box is off, and `status` reports the link state.

### Example session

```
run_command("ver")            → "MS-DOS Version 6.22"
dir_list("C:\\*.EXE")         → [{name: "FOO.EXE", size: 18342, mtime: ...}, ...]
file_read("C:\\CONFIG.SYS")   → "DEVICE=C:\\DOS\\HIMEM.SYS ..."
mem_dump("0040:0000", 32)     → 00400  XX XX XX XX-...  (BIOS data area)
io_in(0x21)                   → 0xA8   (master PIC interrupt mask)
```

## The tools

What each tool works on: plain DOS, Windows 3.1 (386 enhanced mode) and Windows 95 with COMRADE loaded before Windows (its driver answers inside Windows), and Windows NT 4 / 2000 / XP with the NT agent ([doc/NT.md](doc/NT.md)). IBM midrange systems (AS/400, System/38) at their 5250 terminal have a column too. "bridge" is the host's side and does not depend on the machine.

| | Tool | Does | DOS | Win 3.1 | Win 95 | NT / 2000 / XP | Midrange¹⁰ |
|---|---|---|---|---|---|---|---|
| **Observe** | `status` | connection + machine info, which Windows and which COMRADE build, round-trip ping | yes | yes | yes | yes | yes, its terminal's |
|  | `screen_read` | current 80×25 text screen + cursor + attributes (B800 snapshot) | yes | DOS boxes¹ | DOS boxes¹ | its shell² | yes, with its fields |
|  | `console_read` | lossless output stream, pulled incrementally by sequence number | yes | DOS boxes¹ | DOS boxes¹ | its shell² | – |
| **Drive** | `keys_send` | inject keystrokes — `method='bios'` (type-ahead buffer) or `'hardware'` (8042 / real `INT 9`, reaches games) | yes | yes | yes | yes | yes, its own keys |
|  | `key_down` / `key_up` | hold / release a key (hardware) — for games | yes | yes | yes | yes | – |
|  | `run_command` | type a command, run it, return its output once idle | yes | DOS boxes¹ | DOS boxes¹ | its shell² | – |
| **Screen** | `screen` | type or press keys, wait for a text / a change / stillness, get the screen back (text or picture) in one step | yes | yes | yes | yes | yes, and fills in fields |
|  | `screenshot`, `mouse_move`, `mouse_click` | the picture and the mouse: through COMRADE inside Windows, or through the machine's screen channel | screen channel³ | yes | yes | yes | the picture |
|  | `screen_attach` / `screen_detach` | give a machine a screen channel (`86box:`, `qemu:`, `x11:`, `screen:`) or take it away | any⁴ | any⁴ | any⁴ | any⁴ | any⁴ |
| **Windows** | `windows_list` / `window_controls` | the open windows, and a window's buttons, labels and fields with their text and place, asked of Windows itself | – | yes | yes | yes | – |
|  | `window_wait` | wait on the machine for a window to come or go, or a control to be there; the machine says so itself | – | yes | yes | yes | – |
|  | `script_run` | a list of steps (keys, click a control by name, fill a field, wait, branch) run in one go, one report back — [doc/SCRIPTS.md](doc/SCRIPTS.md) | – | yes | yes | yes | – |
|  | `triggers_arm` / `triggers_list` / `triggers_disarm` | up to eight triggers the machine watches for by itself (a part of the screen changing or showing a colour, a window, memory, a port) and acts on within milliseconds (waits, clicks, keys), then reports — [doc/TRIGGERS.md](doc/TRIGGERS.md) | – | yes | yes | yes | – |
|  | `windows_network` | start, stop or see the network link made through Windows' own TCP/IP (`/win`) — [doc/NETWORK.md](doc/NETWORK.md) | – | with a Winsock⁵ | yes | yes⁶ | – |
| **Files** | `file_read` / `file_write` | read/write file contents (text/base64), or stream disk↔disk via `dest_path`/`src_path` (CRC-32 verified, no model context); `transfer`: `auto` (a stream where the box can), `stream`, `chunk`; the result says which and the KB/s | yes | yes | yes, long names | yes, long names | – |
|  | `dir_list` | directory listing — names, sizes, attributes, timestamps | yes | yes | yes, long names | yes, long names | – |
|  | `file_stat` / `file_hash` | stat a single file/dir; a file's CRC-32, worked out on the machine | yes | yes | yes | yes | – |
|  | `file_setattr` | set/clear hidden, system, read-only, archive | yes | yes | yes | yes | – |
| **Hardware** | `mem_read` / `mem_write` / `mem_dump` | memory: real-mode (IVT, BIOS, video, ROM, RAM) in DOS; above 1 MB a linear address in Windows | first MB | yes | yes⁷ | yes, by the driver | – |
|  | `mem_find` | find text, bytes (with `??`) or a small regular expression in memory; in Windows the machine searches itself and only the places come back | first MB, read over the link | yes | yes⁷ | yes⁸ | – |
|  | `io_in` / `io_out` | byte/word port I/O (`IN`/`OUT`) | yes | yes | yes | yes, by the driver | – |
| **Maintain** | `check_update` | is the box's agent up to date vs the host's copy? | yes | yes | yes | yes | – |
|  | `update_agent` | push a new `COMRADE.EXE` and reboot into it (backup + verify) | yes | from DOS⁹ | from DOS⁹ | its own way⁹ | – |
|  | `reboot` | restart the box | yes | yes | yes | yes | – |
| **Windows NT** | `nt_status` | who is on the line: the service, or the kernel driver alone (Windows still starting, or stopped: a blue screen with its code, parameters and the driver they point into) — [doc/NT.md](doc/NT.md) | – | – | – | yes | – |
|  | `nt_drivers` | what the kernel has loaded, in its order: where Windows' start has got to | – | – | – | yes | – |
|  | `nt_registry` | read and change the registry through the kernel driver, also before Windows is up (turn a driver off) | – | – | – | yes | – |
|  | `nt_hold` | hold Windows at the very beginning of its start, let it go on from a hold or a stop | – | – | – | yes | – |
| **Machines** | `machines_list` | every box this bridge talks to, and whether each has COMRADE running, a bare DOS prompt, nothing yet, or is parked (another session owns its link); each link's health | bridge | bridge | bridge | bridge | bridge |
|  | `machine_add` / `machine_remove` | connect to another box (`tcp:HOST:PORT`, `serial:DEVICE[@BAUD]`, a screen like `86box:SOCKET`, or several joined with `+`) or let one go | bridge | bridge | bridge | bridge | bridge |
|  | `bootstrap_agent` | install and start COMRADE.EXE on a box that only has `CTTY COM1` on its serial port | yes | – | – | – | – |
| **Link** | `link_status` / `link_toggle` / `link_release` | does THIS session own a machine's link, take it, let it go | bridge | bridge | bridge | bridge | bridge |

¹ The text tools are DOS's: inside Windows they see a DOS box that is in front, not Windows programs (use the Windows tools and `screenshot`).
² On NT they talk to the agent's own command shell (`cmd.exe`, no window), not to the desktop.
³ In plain DOS a picture or a mouse needs a screen channel (an emulator's, a KVM's); text comes from `screen_read`.
⁴ A screen channel belongs to the emulator or KVM, whatever runs in the machine; inside Windows COMRADE's own is preferred while it answers.
⁵ Plain Windows 3.1 has no TCP/IP of its own: with a WINSOCK.DLL (Trumpet's, say). Windows for Workgroups with Microsoft's TCP/IP is untested.
⁶ On NT it is the agent's own network link (what `/listen` and `/connect` set), ended and begun while the service runs.
⁷ On Windows 95 the addresses 0x00400000–0x7FFFFFFF are whichever 32-bit program is running at that instant.
⁸ On NT the system's half of the address space (0x80000000 and up: the kernel, drivers, pools, the file cache); a program's own memory is not searched there.
⁹ Inside Windows the running file is not replaced under it: copy the new file on, then restart properly; NT replaces itself by rename and restart.
¹⁰ An IBM midrange system (AS/400, System/38) has no COMRADE agent: it is worked at its 5250 terminal, through a relay that offers it (`screen:SOCKET`, [doc/SCREEN.md](doc/SCREEN.md)). Files go over FTP or on a tape.

Every tool takes an optional `machine`. With a single machine you can leave it out.

> `mem_write` and `io_out` are deliberately unguarded — like `DEBUG`'s `E`/`O`. They can reprogram hardware or crash the box. That's the point of a bring-up tool, but there's no seatbelt.

## How it works

```
  Codex / Claude Code ──stdio MCP──► comrade (Python bridge)
                                  │  serial byte stream, SYNC+checksum framed,
                                  │  LZSS-compressed  (115200 baud)
                                  ▼
                  ┌───────────── DOS box ─────────────┐
                  │ COMRADE.EXE (resident TSR):        │
                  │  • 16550 UART IRQ on COM1          │
                  │  • INT 29h hook → capture ring     │
                  │  • B800 screen snapshots           │
                  │  • BIOS + 8042 keystroke injection │
                  │  • file I/O in the INT 28h window  │
                  │  • far-pointer mem + IN/OUT access │
                  └────────────────────────────────────┘
```

**Why serial, not a network stack?** A DOS TCP/IP stack (mTCP, etc.) is cooperative — it must be *driven* constantly, and doing that from interrupt context while DOS runs an arbitrary program either crashes the box or never gets serviced. A UART is hardware interrupt-driven and byte-oriented: the ISR is tiny and safe to fire any time, including mid-command. That single change dissolved the whole problem.

The wire protocol (frame format, opcodes, payloads, compression) is documented in **[doc/PROTOCOL.md](doc/PROTOCOL.md)**. The architecture, the hard-won real-mode/ISR lessons, and the hardware bring-up checklist are in **[STATUS.md](STATUS.md)**.

## Quickstart

**Requirements:** Python 3.10+. To *rebuild* the agent (optional — a prebuilt EXE ships): Open Watcom (16-bit DOS cross-compiler; `env.sh` expects it at `/root/watcom` — edit for your path). To run the QEMU tests: `qemu-system-i386`, `mtools`, `curl`.

```bash
python3 -m venv .venv
.venv/bin/pip install -e .[test]        # installs mcp + pyserial-asyncio (+ test extras)

# (optional) rebuild the DOS agent:
. ./env.sh && ./build.sh                # -> dist/COMRADE.EXE

# run the suites:
.venv/bin/pytest tests/                 # 99 passing
DOS=msdos ./tests/qemu/run-bridge-test.sh   # real MS-DOS 6.22 under QEMU, 22 checks
```

## One box, many sessions (the link toggle)

Every MCP client — each Claude Code / Codex window, the IDE, the desktop app —
launches its **own** `python -m comrade` process. Point several at the same DOS
box and, left alone, they all open the one serial cable and drive it at once;
their framed requests interleave on the wire and corrupt each other. (Symptom:
"many processes, one tty," garbled replies, timeouts.)

COMrade arbitrates this with a **whole-host advisory lock keyed to the transport
target** (the serial device, or the relay `host:port`), so **only one session
owns the cable at a time**. A parked session takes the link once the owner
releases it, or takes it by force. On real serial the port is also opened
`exclusive` (TIOCEXCL) as a hard backstop. The lock is released automatically if
a session crashes.

- **Pick the owner at launch** with `--link` (or `COMRADE_LINK`):
  ```
  # this window drives the box; extra windows come up parked
  comrade --serial /dev/ttyUSB0 --link on   --label pc110-build
  comrade --serial /dev/ttyUSB0 --link off  --label spare      # parked on purpose
  ```
  Default (`--link auto`) takes the link if it's free, otherwise starts parked —
  so a lone session still Just Works with zero ceremony.
- **Hand off live**, without restarting anything:
  - `link_status` — am I the owner? if not, who is?
  - `link_toggle` — parked → take the link (only if free); owner → release it.
  - `link_toggle(force=True, grace=10)` — take it from the window that has it.
  - `link_release` — release when you're done so another window can grab it.

  A parked session's box tools (`run_command`, `file_read`, `mem_dump`, …) return
  a clear "this session is PARKED — call link_toggle" instead of fighting for the
  cable. To move the link from window A to window B: `link_release` in A, then
  `link_toggle` in B.
- **Take it by force** when the owner is busy elsewhere or forgotten:
  `link_toggle(force=True)` in B posts a takeover request next to the lock. A's
  bridge picks it up within a quarter second, lets its current tool call run for
  up to `grace` seconds (default 10), then closes the cable and parks; B opens it.
  Writes (`file_write`, `mem_write`, `update_agent`) always run to completion
  first, so a takeover never leaves half a file on the box. A's interrupted call
  and its later box tools report that the link was taken by force, and by whom.
  If A doesn't let go within `grace` + 5 s (a long write, a hung bridge, or a
  bridge from before this feature) B reports who still holds it and A keeps it.

- **Several machines:** the lock is per machine (per endpoint), so one session
  can own `pc110` while another owns `qemu`. `--link` applies to every machine
  given at startup; `machine_add` takes the new machine's link if it's free and
  adds it parked otherwise. The link tools take `machine` like the rest.

> Coordination is **per host**: it covers all the bridges running on one control
> machine (the normal case). For the remote-relay topology, keep the relay
> single-client (`tools/pi-relay.py` and `ser2net` already accept one at a time),
> which arbitrates the cable on the relay's side.

## Connecting to real hardware

On the DOS box, load the agent (e.g. from `AUTOEXEC.BAT`): `COMRADE /com1 /baud 115200`. Then connect the bridge from your control machine.

The agent defaults to COM1. Pick another port with `/com1`–`/com4` (standard resources: COM1 3F8h IRQ 4, COM2 2F8h IRQ 3, COM3 3E8h IRQ 4, COM4 2E8h IRQ 3), and override the address or IRQ with `/base HEX` and `/irq N` for a card mapped elsewhere, e.g. a PCMCIA serial card at `COMRADE /com4 /irq 5` or `COMRADE /base 2A0 /irq 10` (IRQ 2–15; 8–15 use the AT's second PIC). The agent checks that a UART answers at the address and refuses to install if not. It uses no flow control (RTS/CTS, DSR/DTR or XON/XOFF): the CRC-checked frames are retried instead.

Running `COMRADE` again doesn't load a second copy. It re-arms the resident one: the UART, the interrupt mask and the serial rings are set up again, which brings the link back after a laptop suspend. The port, IRQ and speed stay as they were unless you give new ones; a different port or IRQ replaces the resident copy instead. `COMRADE /R` always replaces it, and `COMRADE /U` unloads it.

The speed has a short form: `/b 57600` or `/b57600` is the same as `/baud 57600`. `/LZ` compresses the replies, about 3× faster screens and file reads on a serial line, for about 15 KB more memory. Without it (the default) replies go uncompressed; if there isn't enough memory for the compressor (in a small UMB with `LH`, say) COMRADE runs without it. The old `/NOLZ` is still accepted and does nothing.

### Over Ethernet (TCP/IP)

COMRADE has its own small TCP/IP stack (ARP, IPv4, ICMP echo, DHCP and one TCP connection) that runs on a DOS **packet driver** for the network card: load the card's packet driver first (e.g. `NE2000 0x60 10 0x300`), then COMRADE in one of two ways:

- **`COMRADE /listen 2001`** — the agent waits for the bridge on TCP port 2001; connect with `--tcp <dos-ip>:2001`. It accepts a new connection whenever the old one is gone, so a restarted bridge just reconnects.
- **`COMRADE /connect 192.168.1.10:2001`** — the agent dials out to the bridge, which listens with `--listen 2001` (or `--listen 0.0.0.0:2001`). It keeps redialling while the bridge is away, and reconnects within a few seconds of its return. This works from behind NAT, and the bridge doesn't need to know the DOS machine's address.
- **`COMRADE /connect syslop.ai:2323 /id K7P2QX`** — a host name instead of an address is looked up with DNS (the name server DHCP gives, mTCP's `NAMESERVER`, or `/dns A.B.C.D`); the address found is kept for redials. `/id CODE` is the pairing code shown by [Syslop](https://syslop.ai)'s gateway: the agent sends `SYSLOP CODE LINK comrade` first on every connection, then the ordinary COMrade stream. If the gateway hangs up right after (a wrong or expired code), the agent waits a minute before dialling again.
- **`COMRADE /connect /id K7P2QX`** — `/connect` with nothing after it means `syslop.ai:2323`.
- **`... /win`** on any of these (`COMRADE /listen 2001 /win`, `COMRADE /connect syslop.ai:2323 /id K7P2QX /win`) — no packet driver: the network is left to **Windows**, and COMRADE's device there makes the same connection through Windows' own TCP/IP once Windows runs (so Windows keeps its network card): Windows 95's own, or on Windows 3.1 whatever brings a `WINSOCK.DLL` (tried with Trumpet Winsock). Nothing reaches the PC before that unless a serial port is given too. See [doc/WINDOWS.md](doc/WINDOWS.md), "The network left to Windows".
- **Later, by a command** — a COMRADE that was loaded without `/win` (on its serial line, say) can still be told, while Windows runs, to open that same link through Windows' TCP/IP: the bridge's `windows_network` tool (`listen` on a port, or `connect` to `HOST:PORT` with a pairing code; `stop` ends it). Nothing switches by itself: the serial line goes on beside it, and the link lasts until it is stopped or Windows ends, after which what the command line said holds again. Refused, with the reason, when COMRADE has the network card itself (a packet driver's link), when Windows isn't running with COMRADE's device, and when such a link is there already.
- **`COMRADE /S`** — what the resident copy's links are doing: its address, the bridge or gateway and whether it's connected, and whether the pairing code was accepted or refused (with the gateway's `ERROR:` line). The connection starts once COMRADE is resident, so run `/S` right after installing: it waits up to 20 s for the gateway's answer. Running plain `COMRADE` again shows the same.

The address comes from DHCP unless you give one: `/ip 192.168.1.50 [/mask 255.255.255.0] [/gw 192.168.1.1]`. COMRADE finds the packet driver by searching interrupts 60h–80h; `/pkt 61` names one. If you give none of `/ip`, `/mask`, `/gw` and `/pkt` and the machine is set up for [mTCP](http://www.brutman.com/mTCP/), COMRADE takes `PACKETINT`, `IPADDR`, `NETMASK` and `GATEWAY` from the file `MTCPCFG` names — except an address mTCP's `DHCP` wrote there, which may have expired, so it asks DHCP afresh then. Any of those four options means the file is ignored. It prints the address it got. With `/listen` or `/connect` the serial link is off unless you also name a port (`COMRADE /com1 /listen 2001` runs both, ~68 KB); a serial-only COMRADE leaves the network code out of memory altogether. `/U` and `/R` work as for serial; running `COMRADE` again with no options leaves a network copy as it is.

Common topologies:

- **Linux / macOS control host (simplest):** plug a USB-serial adapter in, null-modem it to the DOS box's COM1, and run the bridge directly:
  ```
  codex mcp add comrade -- /path/.venv/bin/python -m comrade --serial /dev/ttyUSB0 --baud 115200
  # or, for Claude Code:
  claude mcp add comrade -- /path/.venv/bin/python -m comrade --serial /dev/ttyUSB0 --baud 115200
  ```
- **Control host can't do native serial (e.g. Windows), or it's remote:** put a small box next to the DOS machine as a **serial↔TCP relay** — `ser2net` in raw mode, or the dependency-light `tools/pi-relay.py` (great on an old Raspberry Pi) — and connect over TCP:
  ```
  codex mcp add comrade -- /path/.venv/bin/python -m comrade --tcp <relay-ip>:2001
  # or, for Claude Code:
  claude mcp add comrade -- /path/.venv/bin/python -m comrade --tcp <relay-ip>:2001
  ```
- **A network-attached UART (e.g. a Wi-Fi serial card acting as a terminal server):** the agent sees an ordinary UART at the card's address and IRQ, and the card carries the byte stream over TCP. Have the card listen on a port and point the bridge at it with `--tcp <card-ip>:<port>`, as for a relay. The card must pass raw 8-bit bytes (no telnet negotiation or line-ending translation).
- **Ethernet:** see above — `--tcp <dos-ip>:2001` for an agent started with `/listen 2001`, or `--listen 2001` for one started with `/connect <bridge-ip>:2001`.
- **No hardware yet (development):** QEMU bridges the guest COM1 to a host socket:
  ```
  qemu-system-i386 ... -serial tcp:127.0.0.1:7777,server,nowait
  .venv/bin/python -m comrade --tcp 127.0.0.1:7777
  ```

Codex stores MCP server configuration in `~/.codex/config.toml` and shares it across the Codex CLI, app, and IDE extension. After adding COMrade, use `/mcp` in Codex to confirm the server is enabled and its tools are visible.

> ⚠️ **Use a USB-serial adapter, never the Raspberry Pi GPIO UART pins directly.** A PC COM port is ±12 V RS-232; the Pi's GPIO is 3.3 V TTL — wiring them together **destroys the Pi**. (A MAX3232 level shifter in between is the only safe way to use GPIO.)

For first-boot guidance (start at 38400 baud, minimal DOS config, then step up to 115200), see **[STATUS.md](STATUS.md) → Hardware bring-up**.

## Several machines

One bridge can drive several DOS boxes at once. Name them on the command line, add more while it runs with
`machine_add`, and pass `machine=NAME` to any tool:

```
python -m comrade --machine pc110=serial:/dev/ttyUSB0@115200 --machine qemu=tcp:127.0.0.1:7777
```

`--serial` / `--tcp` / `--listen` still work as before; on their own they make one machine called `dos`. An agent that dials out (`COMRADE /connect`) is a machine too: `--machine lab=listen:2001`, or `machine_add("lab", "listen:2001")`.

**One machine, two routes.** A PC on both its network card and its serial cable (`COMRADE /com1 /connect 192.168.1.10:2001`; it answers each request on the link it came in on) is one machine with both endpoints joined by `+`: `--machine pc=listen:2001+serial:/dev/ttyUSB0@115200`. Requests go over the network while it answers. A request that gets no answer there is sent again on the serial line; after two misses in a row the network is left alone for 30 s, then tried again. `status` shows the route in use and both routes' state. The link lock is the serial line's.

**Is it answering, and how fast.** The bridge keeps that for each route of each machine: from the requests the tools make, and, when a link it holds has been quiet for 15 s with nothing in flight, from one PING of its own (answered from interrupt level; nothing is typed, and never into a DOS prompt). Two of those unanswered and the link is taken for dead, dropped and looked for again. `machines_list` and `status` show it as `health`: `{held, route, routes: {serial|network: {state: ok|lost|none|console, ms, at, since, misses}}}`. With `COMRADE_HEALTH_FILE=/some/path` in the bridge's environment the same goes to that file as `{"at", "machines": {name: health}}`, rewritten whole when it changes (once a second at most, and every 30 s so its age says the bridge lives) and removed when the bridge stops: for a host program that wants a status light without calling a tool.

**Which COMRADE is that.** Every build is stamped with its source commit and build time; the agent says it in HELLO (`COMRADE/996d2cf3.20261229051826`, `COMRADNT/...` for the Windows NT one) and the same text is inside the file. `status` and `machines_list` give it as `build` beside the copy the bridge has at hand (`$COMRADE_EXE`, `$COMRADNT_EXE`): `older: true` when the machine's was built before the one here, with a sentence saying what to do, and a request an older copy refuses says so too. The health file carries it as well (comrade/buildstamp.py).

**Its screen too.** `--machine vm=tcp:127.0.0.1:7777+86box:/run/vm.sock` adds a screen channel; `--machine vm=86box:/run/vm.sock` is a machine with nothing else. See [doc/SCREEN.md](doc/SCREEN.md).

**Machines that come and go.** `--machines-from COMMAND` names a command that prints the machines there are now, one `NAME=ENDPOINT` a line (emulators in a sandbox, say). It is run again when a tool needs to know, so a machine started later is there without `machine_add`, and one that has gone is dropped. Several sessions share such machines: a tool takes the link when it needs it, waits its turn (up to 25 s) while another session's tool is using it, and lets it go when idle. `link_toggle` keeps it.

## Getting COMRADE onto a box with nothing but a serial cable

No floppy, no network, no way to copy files over? COMRADE can install itself through the DOS console, on any DOS:

1. Connect the bridge to the box's serial port as usual.
2. On the DOS box, send its console to that port: `MODE COM1:9600,N,8,1` then `CTTY COM1` (your port; the
   speed must match the bridge's `--baud` or `@BAUD`).
3. `machines_list` now shows the machine in `console` mode. Ask the agent to run `bootstrap_agent`.

The bridge sends a ~2.4 KB loader with `COPY COM1 CLOAD.COM`: DOS reads the port itself, raw, until a Ctrl-Z (about
10 s at DOS's own 2400 baud, so `MODE` isn't needed). It's 8086 machine code made only of printable characters
(`comrade/printable.py`) that patches the rest of itself in memory. DIR checks its size, and a short file is sent
again with gaps between the bytes. Then the loader drives the 8250 itself: with `speed` (and a link whose speed can
change: a serial port, or `rfc2217:HOST:PORT` such as ser2net) it moves the PC's port to that speed, the bridge
follows, and COMRADE.EXE comes across in blocks of 512 bytes as letters, each answered with its sum and length; a
bad block is sent again, two in a row step one speed down, and if the line goes quiet the loader goes back to the
console's speed. Seconds at 115200 instead of minutes at 2400. A bar on the PC's own screen shows the progress.
If the loader can't run, the bridge types the EXE in as a DEBUG script, and without DEBUG it tries `COPY CON`,
which only works where COPY CON reads the serial console: on real MS-DOS, CTTY moves only the standard handles,
so COPY CON still reads the PC's keyboard. Every typed character is checked against DOS's echo. Then a two-line `CGO.BAT`, written with ECHO, hands the console back to the
keyboard (`CTTY CON`) and loads `COMRADE /COMn /B <speed>` on the same port. COMRADE says HELLO, and the bridge checks the
installed file's CRC. The EXE it installs is `$COMRADE_EXE` if set, otherwise `dist/COMRADE.EXE` next to the
package.

While a bare DOS prompt is on the line, the bridge stops sending its PING probes (they would be typed at the
prompt), and `status` says so.

## Repository layout

| Path | What |
|---|---|
| `src/` | the DOS agent (C++/asm, Open Watcom); `src/vxd/`: its device for Windows' 386 enhanced mode; `src/nt/`: the Windows NT agent (`build-nt.sh`) |
| `comrade/` | the Python MCP bridge (`bootstrap.py`: installing COMRADE over a CTTY console) |
| `tools/pi-relay.py` | serial↔TCP relay for a remote/Windows control host |
| `dist/COMRADE.EXE` | prebuilt agent binary |
| `comrade/screens/` | the screen channel: its drivers, and the waiting they share |
| `doc/PROTOCOL.md` | wire protocol spec |
| `doc/SCREEN.md` | the screen channel: endpoints, tools, the socket protocol, writing a driver |
| `doc/WINDOWS.md` | COMRADE while Windows runs: what works, how the device (`src/vxd/`) is loaded and reached |
| `doc/NT.md` | COMRADE on Windows NT (NT 4, 2000, XP): a service and a kernel driver (`src/nt/`) speaking the same protocol; run on NT 4, 2000 and XP in an emulator, not yet on real hardware |
| `STATUS.md` | architecture, design rationale, hardware bring-up |
| `tests/` | Python unit suite + the QEMU end-to-end harness |

## Status

Works end to end on real MS-DOS 6.22 and FreeDOS under QEMU. Not yet exercised on
physical hardware — the only change there is pointing the bridge at a real serial
port. Known caveats and the resilience to-do list are tracked in
[STATUS.md](STATUS.md).
