# COMrade

**Agentic control of a real, vintage MS-DOS machine — from Codex, Claude Code, or any MCP-capable agent, over a serial cable.**

COMrade lets a modern AI coding agent drive an actual DOS PC the way a person would, but programmatically and losslessly: watch its screen and console output, type commands and run programs, read and write files, list directories, and even poke raw memory and I/O ports — all over a single RS-232 serial line, with no network stack on the DOS side and no screen-scraping guesswork.

It is two small pieces:

- **`COMRADE.EXE`** — a resident TSR for DOS (16-bit real mode, Open Watcom; ~30 KB on disk, ~92 KB resident) that services the serial link *at interrupt level* while any foreground program runs (`COMMAND.COM`, an editor, a compiler).
- **`comrade`** — a Python [MCP](https://modelcontextprotocol.io) server that exposes the DOS box to Codex, Claude Code, or another MCP-capable client as a clean set of tools.

Verified on **real MS-DOS 6.22** (and FreeDOS) under QEMU: end-to-end suite **19/19**, Python unit suite **50/50**. A prebuilt `dist/COMRADE.EXE` ships in the repo, so you don't need the Watcom toolchain just to use it.

Optionally, the same `comrade` bridge can *also* reach the machine through an **Avocent DSR KVM-over-IP** switch — a real hardware keyboard/mouse and the raw VGA screen, with **no agent on the target** — covering the BIOS/boot-menu, graphics-mode, hung-box, and non-DOS cases the serial agent can't. Run one link, the other, or both. See **[Hardware KVM control](#also-hardware-kvm-control-optional-second-link)** below and **[doc/KVM.md](doc/KVM.md)**.

---

## Why

Bringing up and debugging vintage hardware (here, an IBM PC110-class 486 palmtop) means a lot of "type this, watch that, read this file, peek that register." COMrade turns all of that into tool calls an agent can make — so you can ask Codex or Claude Code to *"run the build and show me the errors,"* *"dump the BIOS data area,"* or *"check the PIC mask,"* and it just happens, on the real metal, over a serial cable.

The hard part is doing it **reliably while another program owns the machine**. COMrade captures the character stream at the DOS output interrupt (so nothing scrolls past unseen), injects keystrokes through the BIOS buffer, and does file I/O only in DOS-safe windows — all from a tiny interrupt-driven resident that never blocks the foreground.

## What it can do

- **Lossless console capture.** Hooks INT 29h (DOS "fast console output") into a ring, so fast scrolling and large dumps (`DIR /S`, compiler output, `TYPE` of a big file) are captured in full — not just whatever's on screen at snapshot time.
- **Live screen snapshots.** B800 text-mode reads — chars, per-cell attributes, and cursor — for TUIs/editors and driving text menus.
- **Be the keyboard.** Inject keystrokes two ways: into the **BIOS type-ahead buffer** (DOS / `INT 16h` programs), or as raw **make/break scancodes through the 8042 controller** — a real `INT 9`, so it also reaches games and full-screen apps that read the hardware directly. `key_down`/`key_up` hold and release keys. Or `run_command` to type-run-and-collect-output in one call.
- **Out-of-band filesystem.** Read, write, list, stat, and change attributes of files — directly via DOS calls, no console or keystrokes involved. Files can also stream **disk-to-disk** between the box and the bridge host (`file_read dest_path` / `file_write src_path`) without ever entering the model's context — verified end-to-end with a whole-file CRC-32 and retried on mismatch.
- **Direct hardware access.** Read/write any real-mode memory address and `IN`/`OUT` any I/O port — a `DEBUG`-style poke tool for chipset/driver bring-up.
- **Versioned, and updates itself over the wire.** Every build stamps a version into the binary (reported in HELLO); `check_update` tells you whether the agent on the box matches the `COMRADE.EXE` on your host, and `update_agent` pushes a new one — backing up the old, verifying the write, and rebooting into it while the bridge auto-reconnects.
- **Squeezed for the wire.** Replies are LZSS-compressed (~3× on real output) because 115200 baud is the bottleneck, not the CPU.
- **Resilient bridge.** Auto-reconnects; the MCP server starts even if the box is off, and `dos_status` reports the link state.

### Also: hardware KVM control (optional second link)

The bridge can additionally drive the machine through an **Avocent DSR KVM-over-IP** switch — injecting a real hardware keyboard/mouse and capturing the raw VGA screen, with **no agent on the target at all**. This reaches exactly what the serial agent can't:

- the **BIOS / POST / boot menu**, before DOS or `COMRADE.EXE` is loaded;
- **graphics / full-screen** modes (real pixels, not B800 text);
- a **hung** box, one with no COMrade installed, and **non-DOS** targets.

Use it to *bootstrap or recover* a machine — e.g. drive the boot menu and type the line that loads `COMRADE.EXE`, then hand off to the rich serial tools; if serial dies, fall back to the KVM. Configure a serial link, a KVM link, or **both** — at launch (`--kvm-host …`) or from the agent at runtime (`kvm_connect`). Input (keyboard/mouse) prefers the KVM when present (`keys_send via="auto"`); structured text/files/memory stay on the serial agent.

You can pull the screen either way: **`screenshot`** for the raw VGA image, or **`screen_ocr`** to OCR it to text locally (Tesseract — token-cheap, works with no agent and in graphics modes; approximate on bitmap fonts, so prefer the serial `screen_read` for exact DOS text when you have it).

**Watch alongside the agent.** The appliance is single-path, so once the bridge holds the KVM channel you can't also attach the vendor viewer. Instead, `vnc_start` re-serves the live screen as a **VNC server** sharing the same session — point any VNC viewer at it to watch full-rate and even move the mouse / type, right alongside the agent. (`examples/vnc_bridge.py` does the same without the MCP.)

The KVM client is **pure Python — no Java or vendor viewer**: it speaks the DSR protocol directly (APCP → TLS → AVSP login → keyboard/mouse + **DVC15** video decode), reverse-engineered from the appliance's own client. `screen_ocr` needs the `tesseract` binary on the bridge host (e.g. `apt-get install tesseract-ocr`). Full details, tool routing, and the runtime-config flow are in **[doc/KVM.md](doc/KVM.md)**.

### Example session

```
run_command("ver")            → "MS-DOS Version 6.22"
dir_list("C:\\*.EXE")         → [{name: "FOO.EXE", size: 18342, mtime: ...}, ...]
file_read("C:\\CONFIG.SYS")   → "DEVICE=C:\\DOS\\HIMEM.SYS ..."
mem_dump("0040:0000", 32)     → 00400  XX XX XX XX-...  (BIOS data area)
io_in(0x21)                   → 0xA8   (master PIC interrupt mask)
```

## The tools

| | Tool | Does |
|---|---|---|
| **Observe** | `dos_status` | status of **both** links (serial agent + KVM) + machine info + ping |
| | `screen_read` | current 80×25 screen + cursor + attributes (B800 snapshot) |
| | `console_read` | lossless output stream, pulled incrementally by sequence number |
| **Drive** | `keys_send` | inject keystrokes — `via='auto'` uses the **KVM** when present (real hardware keyboard: BIOS/games/any-OS), else the serial agent (`method='bios'` type-ahead, or `'hardware'` 8042 scancodes) |
| | `key_down` / `key_up` | hold / release a key (KVM or serial hardware) — for games |
| | `run_command` | type a command, run it, return its output once idle |
| **KVM** | `screenshot` | live VGA screen as a PNG image (works at BIOS/graphics/any-OS) |
| | `screen_ocr` | OCR that screen to text — local Tesseract, token-cheap, no agent needed |
| | `mouse_move` / `mouse_click` | absolute mouse in target pixels |
| | `vnc_start` / `vnc_stop` | mirror the live screen as a VNC server so a human can watch/type alongside the agent |
| | `kvm_targets` | list / switch the KVM's target devices |
| **Links** | `list_serial_ports` | enumerate serial ports on the bridge host |
| | `serial_connect` / `serial_disconnect` | wire up / drop the serial agent at runtime |
| | `kvm_connect` / `kvm_disconnect` | wire up / drop the KVM at runtime |
| **Files** | `file_read` / `file_write` | read/write file contents (text/base64), or stream disk↔disk via `dest_path`/`src_path` (CRC-32 verified, no model context) |
| | `dir_list` | directory listing — names, sizes, attributes, timestamps |
| | `file_stat` | stat a single file/dir |
| | `file_setattr` | set/clear hidden, system, read-only, archive |
| **Hardware** | `mem_read` / `mem_write` / `mem_dump` | real-mode memory (IVT, BIOS, video, ROM, RAM) |
| | `io_in` / `io_out` | byte/word port I/O (`IN`/`OUT`) |
| **Maintain** | `check_update` | is the box's agent up to date vs the host's `COMRADE.EXE`? |
| | `update_agent` | push a new `COMRADE.EXE` and reboot into it (backup + verify) |
| | `reboot` | warm-boot the box |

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
.venv/bin/pytest tests/                 # 50 passing
DOS=msdos ./tests/qemu/run-bridge-test.sh   # real MS-DOS 6.22 under QEMU, 22 checks
```

## Connecting to real hardware

On the DOS box, load the agent (e.g. from `AUTOEXEC.BAT`): `COMRADE /com1 /baud 115200`. Then connect the bridge from your control machine.

The agent defaults to COM1. Pick another port with `/com1`–`/com4` (standard resources: COM1 3F8h IRQ 4, COM2 2F8h IRQ 3, COM3 3E8h IRQ 4, COM4 2E8h IRQ 3), and override the address or IRQ with `/base HEX` and `/irq N` for a card mapped elsewhere, e.g. a PCMCIA serial card at `COMRADE /com4 /irq 5` or `COMRADE /base 2A0 /irq 10` (IRQ 2–15; 8–15 use the AT's second PIC). The agent checks that a UART answers at the address and refuses to install if not. It uses no flow control (RTS/CTS, DSR/DTR or XON/XOFF): the CRC-checked frames are retried instead.

Running `COMRADE` again doesn't load a second copy. It re-arms the resident one: the UART, the interrupt mask and the serial rings are set up again, which brings the link back after a laptop suspend. The port, IRQ and speed stay as they were unless you give new ones; a different port or IRQ replaces the resident copy instead. `COMRADE /R` always replaces it, and `COMRADE /U` unloads it.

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
- **No hardware yet (development):** QEMU bridges the guest COM1 to a host socket:
  ```
  qemu-system-i386 ... -serial tcp:127.0.0.1:7777,server,nowait
  .venv/bin/python -m comrade --tcp 127.0.0.1:7777
  ```

**Add hardware KVM control (optional).** If the machine is also on an Avocent DSR KVM-over-IP switch, add a KVM link — with or without the serial agent:
```
claude mcp add comrade -- /path/.venv/bin/python -m comrade \
    --serial /dev/ttyUSB0 \
    --kvm-host 192.168.1.50 --kvm-user admin --kvm-password 'secret' --kvm-index 3
```
Both links are optional: you can start with **neither** and use the `list_serial_ports`, `serial_connect`, `kvm_connect`, and `kvm_targets` tools to configure everything from the agent at runtime. See **[doc/KVM.md](doc/KVM.md)** for the tool routing and full flow. (No extra hardware on the DOS side — the KVM link talks to the appliance over the network.)

Codex stores MCP server configuration in `~/.codex/config.toml` and shares it across the Codex CLI, app, and IDE extension. After adding COMrade, use `/mcp` in Codex to confirm the server is enabled and its tools are visible.

> ⚠️ **Use a USB-serial adapter, never the Raspberry Pi GPIO UART pins directly.** A PC COM port is ±12 V RS-232; the Pi's GPIO is 3.3 V TTL — wiring them together **destroys the Pi**. (A MAX3232 level shifter in between is the only safe way to use GPIO.)

For first-boot guidance (start at 38400 baud, minimal DOS config, then step up to 115200), see **[STATUS.md](STATUS.md) → Hardware bring-up**.

## Repository layout

| Path | What |
|---|---|
| `src/` | the DOS agent (C++/asm, Open Watcom) |
| `comrade/` | the Python MCP bridge |
| `comrade/kvm/` | pure-Python Avocent DSR KVM client (APCP/TLS/AVSP + DVC15 video) |
| `tools/pi-relay.py` | serial↔TCP relay for a remote/Windows control host |
| `examples/realtime_bot.py` | realtime KVM control loop (library use, no MCP) — e.g. a game bot |
| `examples/vnc_bridge.py` | stand-alone KVM→VNC bridge (watch/type via a VNC viewer) |
| `dist/COMRADE.EXE` | prebuilt agent binary |
| `doc/PROTOCOL.md` | wire protocol spec |
| `doc/KVM.md` | the KVM link: config, tools, capability routing |
| `STATUS.md` | architecture, design rationale, hardware bring-up |
| `tests/` | Python unit suite + the QEMU end-to-end harness |

## Status

Works end to end on real MS-DOS 6.22 and FreeDOS under QEMU. Not yet exercised on
physical hardware — the only change there is pointing the bridge at a real serial
port. Known caveats and the resilience to-do list are tracked in
[STATUS.md](STATUS.md).
