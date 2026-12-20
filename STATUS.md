# COMrade — build status

Agentic remote control of an MS-DOS machine over MCP: a resident DOS serial
agent (`COMRADE.EXE`, Open Watcom) that a modern host drives via a Python MCP
bridge (`comrade`) over a **serial line**.

> Getting started / build / run: [README.md](README.md).
> Wire protocol spec: [doc/PROTOCOL.md](doc/PROTOCOL.md).
> This file is the architecture + design-rationale narrative.

## Working end to end ✅

QEMU e2e (`tests/qemu/run-bridge-test.sh`): **19/19** on **real MS-DOS 6.22**
*and* FreeDOS, stable across runs. Python suite (`pytest tests/`): **99/99**.

Run against MS-DOS 6.22 (default) or FreeDOS:
```
DOS=msdos   ./tests/qemu/run-bridge-test.sh     # real MS-DOS 6.22 (boots Disk1)
DOS=freedos ./tests/qemu/run-bridge-test.sh
```

Proven primitives, driven from the modern host while DOS runs normally:
- **connect + HELLO** — agent announces itself on COM1; PING round-trips (~41 ms).
- **screen.read** — B800 snapshot of the live screen.
- **keys.send** — inject keystrokes into the BIOS buffer.
- **run a program + observe output** — `keys.send "dir{Enter}"` runs DIR and the
  listing is read back (`screen.read`). *This is the core requirement.*
- **console.read — lossless capture, even of large outputs** — `dir /s` scrolls
  ~6 screens (90 entries) AND a 15 KB single block write (INT 21h AH=40h, the
  path `type`/compilers use) is captured in full (300/300 lines, no overflow),
  pulled live during the output. The INT 29h hook is a minimal asm stub that
  appends each char to an 8 KB ring and tail-chains to the original handler for
  native-speed display, so it stays fast enough not to starve the serial channel
  even under sustained heavy output. An external read-file-and-cat program
  (compiler-style: read source → write output) is also captured losslessly.
- **file.read / file.write** — out-of-band file I/O. Run inline when DOS is idle
  (`InDOS==0`), else deferred to the INT 28h DOS-idle window so it is safe while
  the shell sits at its prompt. The PSP is swapped to our own around each op so
  our handles use our JFT and never collide with the foreground's. (See the
  TSR-safety details and the critical-error caveat under *Deferred*.)
- **dir.list / file.stat** — out-of-band directory enumeration (INT 21h
  find-first/next with the DTA swapped to our own buffer + restored; no PSP swap,
  so relative paths resolve against the box's current dir). Wildcard path; the
  bridge follows a start-index continuation across frames and decodes DOS attr +
  date/time. Same DOS-safe-window gating as file I/O. `file.stat` = find-first of
  an exact name. (verified on MS-DOS: root listing, subdir, and an exact stat.)
- **file.setattr** — read/modify a file's DOS attributes out-of-band (INT 21h
  AH=43h get/set; settable bits read-only/hidden/system/archive). The MCP tool
  takes per-flag tri-state (set/clear/leave) and does get-modify-set so it
  preserves flags you don't touch — `ATTRIB +h -r` without the console.
- **mem.read / mem.write / io.in / io.out** — direct **memory- and I/O-space**
  access (a hardware bring-up/debug tool). Memory: read/write any real-mode
  linear address 0..0xFFFFF via a normalised far pointer (IVT, BIOS data area,
  video B800, ROMs, RAM); chunked. I/O: byte/word `IN`/`OUT` on any port. Pure
  CPU ops (no DOS) so they dispatch immediately with no safe-window gating.
  Unguarded by design — `mem.write`/`io.out` can alter hardware or crash the box.
  (verified on MS-DOS: read BIOS video mode, RAM round-trip, and read the PIC
  mask to confirm the agent's own IRQ4 is unmasked.)
- **serial-link compression** — the 115200 baud link (~11.2 KB/s) is the
  bottleneck, so the agent LZSS-compresses reply payloads when it shrinks them
  (opcode COMP_FLAG; payload becomes `[origLen:2][lzss]`; raw otherwise → fully
  back-compatible). Measured ~2.9x on real `dir /s` output (more on screen
  snapshots) → effective ~33 KB/s of text. Stateless per-frame so it works with
  random-access `console.read`; quick-reject hash search → a few ms/KB on a 486.

## Architecture (serial)

```
Claude Code ──stdio MCP──► comrade (Python)
                              │  serial stream
                              │  (pyserial on hardware; a socket under QEMU)
                              ▼
                 ┌────────── DOS box ──────────┐
                 │ COMRADE.EXE (serial TSR):  │
                 │  • 16550 UART IRQ (COM1)    │
                 │  • frame parse/dispatch on  │
                 │    a private 8 KB ISR stack │
                 │  • INT 29h capture -> ring  │
                 │    (tiny asm stub, tail-    │
                 │     chains; no priv stack)  │
                 │  • B800 snapshot (screen)   │
                 │  • BIOS kbd buffer inject   │
                 │  • file I/O via INT 28h     │
                 └─────────────────────────────┘
```

**Why serial, not mTCP/TCP.** A DOS TCP/IP stack (mTCP, Novell LWP/LSL, …) is
cooperative: it must be *driven* frequently from somewhere, and doing that from
interrupt context while DOS runs an arbitrary program either crashes the box
(timer pump) or never gets serviced (idle pump). A UART is hardware
interrupt-driven and byte-oriented — the ISR is tiny and safe to fire any time,
including mid-command. That dissolved the whole problem.

### Hard-won lessons (load-bearing)
- **1-byte RX FIFO trigger** (`FCR=0x07`). A 14-byte trigger never fires for a
  short command frame and relies on the flaky character-timeout interrupt.
- **Private ISR stack.** Frame parse / screen-build needs far more stack than
  the interrupted foreground can spare; running it on the interrupted stack
  corrupts RX racily. Switch `SS:SP` to a private 8 KB stack, guarded against
  re-entry *before* the switch.
- **`pump_priv` must be called directly from an `__interrupt` handler.** Routing
  the stack switch through a normal function (passing the target as a far-ptr
  param) corrupts it. So the INT 28h handler lives in `serial.cpp` beside the
  UART ISR and uses the same inline pattern.
- **No mTCP ⇒ no far-heap mallocs ⇒ `_dos_keep` is clean** (keep the MCB size).
- **INT 29h / INT 28h need assembly stubs** (`src/isr.asm`), not Watcom
  `__interrupt`. DOS issues these from deep inside itself on a stack with no
  headroom; the `__interrupt` prologue overflows it and crashes the box. The
  **INT 28h** stub switches `SS:SP` to a private stack on its first instructions,
  then calls a C worker (file ops / key drain need the room). The **INT 29h**
  stub does the opposite — it stays tiny and runs on whatever stack DOS gave it,
  doing only ring-append + tail-chain (see below). (The hardware UART IRQ runs on
  the foreground stack, which has room, so it stays C.)
- **The INT 29h stub must preserve AX** — DOS uses AX after `INT 29h` returns;
  clobbering it (the C worker does) made `type` divide-by-zero.
- **INT 29h tail-chains the original handler for display** — the stub appends one
  byte to the ring then `jmp dword ptr cs:oldvec` to the native handler. Doing
  the display ourselves (INT 10h teletype per char) was far too heavy and starved
  the serial link on big outputs; tail-chaining keeps capture lossless AND fast.
- **INT 28h does NOT chain** — `_chain_intr` faults in this Watcom build, and on
  MS-DOS/FreeDOS the e2e passes (incl. heavy output) without re-invoking the
  previous INT 28h handler, so the stub just IRETs. (Only relevant if another TSR
  also hooks INT 28h.)

## Fixed: the injected-`type` crash (a keystroke-injection race)
- *Was:* injecting any command **>15 keystrokes** (e.g. `type A:\BIG.TXT`)
  triple-faulted the box (jump to ~null → infinite #UD). **Root cause:** a long
  command overflows the 15-slot BIOS type-ahead buffer, so the overflow is
  parked in a defer queue and drained by `keys_pump()`. That was being called
  from the **serial ISR (including the TX-complete interrupt)**, which can fire
  while the foreground is *mid-read* of the BIOS buffer → both sides update the
  head/tail pointers and corrupt them. **Fix:** drain deferred keys only from
  the **INT 28h idle hook** (DOS idle = the foreground is waiting for input, not
  mid-read). e2e regression test added (`type` a 300-line file → 300/300 lines
  captured, no crash).

## New: several machines, and bootstrapping over a CTTY console

- One bridge holds several named links (`--machine NAME=ENDPOINT`, `machine_add`); every tool takes `machine`.
- Console mode: a bare DOS prompt on the line (after `CTTY COMx`) is recognised from the raw bytes, PING probes
  stop (they'd be typed at the prompt), and `bootstrap_agent` types a printable-ASCII loader in with COPY CON
  (`comrade/printable.py`: self-patching 8086 code, then COMRADE.EXE streamed as letters with an ack every 8
  bytes), falling back to a DEBUG script, then loads it via a `CTTY CON` + `COMRADE /COMn` batch file.
- The loader is executed in the tests on a small 8086 interpreter (`tests/x86mini.py`), byte for byte as COPY
  CON would save it (CR LF line breaks included).
- Tested against `tests/mock_console.py` (an emulated COMMAND.COM + DEBUG + the loader on the test 8086,
  including lost bytes). **Not yet run on a real DOS** (MS-DOS, FreeDOS, DOSBox-X's shell) or hardware: how each
  DOS echoes under CTTY and reads with INT 21h AH=07h is the thing to watch.

## Deferred
- INT 28h does not chain to the previous handler (29h tail-chains the original;
  28h just IRETs). Only matters if another TSR also hooks INT 28h.
- **No `/u` unload.** `agent.cpp` parses only `/com1` / `/com2` / `/baud` / `/?`;
  there is no resident-unload path (the `*_uninstall` functions exist but are
  unreachable from the command line). The TSR stays resident until reboot.
- **Critical-error flag is unchecked.** The DOS-safe gate (`file_safe_now`) tests
  only the InDOS flag, never the DOS critical-error (`INT 24h` / ErrMode) flag —
  so an out-of-band file/dir/attr op can still fire during a critical-error
  window. Textbook gate is `InDOS==0 AND critErr==0`; add before flaky hardware.

## Hardware bring-up (first boot)

Everything above was validated in QEMU, whose lossless TCP-backed 16550 cannot
exercise real-line byte timing, FIFO overrun, or the host serial path. An
adversarial hardware-readiness review was run before first metal bring-up.

**Verified correct in code** (the usual real-PC gotchas are already handled):
MCR **OUT2** is asserted (`MCR=0x0B` — real PCs need it for IRQ delivery; QEMU
tolerates without), the 115200 divisor=1 math is exact, master-PIC EOI/unmask +
INT vectors are right for COM1(IRQ4)/COM2(IRQ3), `FCR` enables the FIFO at a
1-byte trigger, `LCR`=8N1. The `--serial` host path (pyserial-asyncio + the
SYNC/checksum `SerialFramer` + LZSS) is exercised end-to-end over a PTY.

**First-boot checklist:**
1. Control host: `pip install -e .` (pulls `pyserial-asyncio`); confirm the
   device node (`dmesg | grep tty`, don't assume `ttyUSB0`) + `dialout` group.
2. 3-wire null-modem (TX/RX crossed, GND); no flow control wired yet.
3. Boot the 486 **minimal** (no SMARTDRV/MOUSE/network) — the INT 28h hook does
   not chain, so other TSRs can't confound the first link test.
4. `COMRADE /com1 /baud 38400` (conservative) — confirm resident size ~110 KB.
5. Bridge at the **same** baud; success = a HELLO probe round-trips.
6. `dos_status` → `screen_read`, then step baud 38400→57600→115200, re-probing.
7. Stress inbound: a multi-KB `file_write` to floppy A: (longest IRQ-masked
   `INT 13h` windows) — the canonical RX-overrun test QEMU never ran.
8. Only then restore production TSRs; re-test, watching INT 28h-dependent ones.

**Deferred resilience** (real, but non-blocking for a controlled first boot —
characterize on metal, then harden):
- **RX-FIFO overrun** at 115200 with no RTS/CTS — a long interrupt-off window
  drops a byte → bad checksum → no reply. Mitigate operationally (lower baud
  first); longer term enable RTS/CTS both ends + agent-side CTS throttle.
- **No retransmit-on-timeout** — the bridge only retries on `BUSY`, so one lost
  frame aborts the op after the op-timeout. Add bounded retransmit (mind
  `WF_APPEND` idempotency).
- **INT 28h chaining** — tail-chain `oldInt28` (mirror the INT 29h stub) so
  SMARTDRV/PRINT/network INT 28h hookers aren't starved.
- **critErr gate**, **IIR-based ISR drain** (vs LSR-only), **TX-FIFO burst**,
  **env-block free**, **enable RX IRQ last** in install ordering.

Hardened already (so first-boot is *debuggable*, not a mystery wedge): the MCP
server starts even when the box/relay is unreachable and **auto-reconnects** in
the background (an unreachable box no longer hard-fails as "Failed to connect" —
`dos_status` shows the link state); framer resyncs past a bogus length instead of
stalling on 64 KB; a corrupt compressed frame is dropped, not fatal to the
reader; a bad serial node gives a clear error.

## Run it

See [README.md](README.md) for prerequisites and the one-time Python venv setup
(`.venv` with `pip install -e .[test]` — use `.venv/bin/python`, not bare
`python3`, or you get `ModuleNotFoundError: mcp`).

```
. ./env.sh && ./build.sh                 # -> dist/COMRADE.EXE
.venv/bin/pytest tests/                  # 99/99
DOS=msdos ./tests/qemu/run-bridge-test.sh   # QEMU e2e, 19/19

# MCP server (real hardware): DOS box COM1 <-> null-modem/USB-serial
claude mcp add comrade -- /root/dos2/.venv/bin/python -m comrade --serial /dev/ttyUSB0 --baud 115200
# MCP server (QEMU): guest COM1 mapped to a host socket
#   qemu ... -serial tcp:127.0.0.1:7777,server,nowait
.venv/bin/python -m comrade --tcp 127.0.0.1:7777
```

## MCP tools (the host-facing API)

Registered tool ids (underscored): `dos_status`, `screen_read`, `console_read`,
`keys_send`, `file_read`, `file_write`, `dir_list`, `file_stat`, `file_setattr`,
`mem_read`, `mem_write`, `mem_dump`, `io_in`, `io_out`, `key_down`, `key_up`,
`check_update`, `reboot`, `update_agent`, `run_command` (= `keys_send` a command
+ poll `console_read` until idle). Each build stamps a version
(`COMRADE/<git-hash>[-dirty].<UTC>`) into the binary, reported in HELLO;
`check_update` compares the running agent against the host's `COMRADE.EXE`
(extracted from the binary) and reports `update_available`. `update_agent` pushes
a new `COMRADE.EXE` (backup → write → verify → reboot → reconnect → report
old/new version); `reboot` warm-boots the box (8042 `0xFE`) and the bridge
auto-reconnects.
`keys_send` takes `method='bios'` (default; BIOS type-ahead buffer, INT 16h
input) or `method='hardware'` (raw make/break scancodes via the 8042 controller,
a real INT 9 — reaches games/full-screen apps); `key_down`/`key_up` hold/release
a key (hardware). Keystrokes are injected in small buffer-safe batches (≪ the
15-slot type-ahead buffer) at ~human speed (`COMRADE_KEY_DELAY_MS`, default 40 ms/
key; `COMRADE_KEY_BATCH`, default 4; `keys_send delay_ms=0` to send all at once),
so we never overrun the buffer (silent key loss, especially in hardware mode where
INT 9 fills it) or outrun a program that processes input per keypress. The
`file_read`/`file_write` also take a host `dest_path`/`src_path` to stream a file
**disk-to-disk** between the box and the bridge host without entering the model
context — verified end-to-end against the agent's whole-file CRC-32 (`OP_FILE_HASH`,
zlib-compatible) with retry. Host paths are confined to `COMRADE_HOST_FS_ROOT`
(default: the bridge's working dir). The
out-of-band filesystem surface (no console/keystrokes) is read / write / list /
stat / setattr; `mem_*`/`io_*` are direct memory/port access; `screen_read` +
`console_read` observe; `keys_send` + `run_command` drive. Payloads per tool:
[doc/PROTOCOL.md](doc/PROTOCOL.md).
