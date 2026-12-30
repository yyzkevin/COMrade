# COMRADE on Windows NT

Windows NT (NT 4, 2000, XP; 32-bit x86) has no DOS under it, so neither the resident agent nor its VxD loads there.
On NT, COMRADE is two files that go on the machine together:

- **`COMRADNT.EXE`**, a service. It keeps the links (a COM port, TCP, or both at once) and speaks COMRADE's protocol.
- **`COMRADNT.SYS`**, its kernel driver. It answers what only ring 0 can: memory and I/O ports. Installed with a
  serial link it is also loaded at boot, keeps the serial port itself, and speaks the protocol alone whenever the
  service isn't there: in the first moments of Windows' start, when Windows never gets as far as the service, and
  inside a stop (a blue screen). See "The driver at boot".

**The protocol is the DOS agent's, unchanged** (doc/PROTOCOL.md): the same frames and CRC, the same opcodes and
payloads, answers on the link the request came in on, the same pairing line for a gateway. The bridge needs no new
tools and no NT mode: `file_*`, `dir_*`, `run_command`, `console_read`, `screen`, `screenshot`, `keys_send`,
`mouse_*`, `mem_*`, `io_*` are the same tools. One byte of HELLO says it is NT (below), and the bridge treats the
machine as it treats Windows 95 with the device loaded.

**Where this stands: run on Windows NT 4, 2000 and XP in an emulator; not yet on real hardware.** `build-nt.sh`
builds both files with Open Watcom. The protocol core (`src/nt/core.c`) is tested on the build machine against the
bridge's own codec (`tests/test_nt.py`, 30 tests). `tests/win/ntcheck.py` is the check run on each Windows below,
with the bridge's own code: 14 checks a link (a file written, read back and hashed, long names, `C:\` listed,
`run_command`, Ctrl+C on a running program, the text screen, WIN_INFO, the desktop's picture, the mouse, the
Windows key, physical memory, kernel memory, memory that isn't there, a port, and still answering after).

All in QEMU 10, installed with `/COM1 /listen 2001`. The first rows are from the first build (8f0b8260); the 14
checks, the window checks, the search and the driver at boot were all run again with build f8a8c706 (the driver
at boot and the serial line through it), and passed; the last build (2dd6252e) differs only in how the driver
keeps time inside a stop, and with it the driver at boot and the 14 checks over serial were run once more:

| | Windows NT 4 Workstation (SP1) | Windows 2000 Professional | Windows XP Professional SP3 |
|---|---|---|---|
| Machine | Pentium, 64 MB, VGA 640x480 in 16 colours | Pentium, 256 MB, Cirrus 800x600 in 256 colours | Pentium III (KVM), 512 MB, Cirrus 800x600 in 32 bits |
| Over the serial line | 14 of 14 | 14 of 14 | 14 of 14 |
| Over TCP (`/listen`) | not run: the emulated network card's driver didn't start there | 14 of 14 | 14 of 14 (firewall off) |
| Dial-out (`/connect` with `/ID`, set through the agent itself, and back) | not run (no network) | passed | passed |
| Ctrl+Alt+Del | the logon dialog from "Press Ctrl+Alt+Delete", and the security dialog when logged on | the security dialog | Task Manager |
| Starts with Windows, before anyone logs on | yes | yes | yes |
| REBOOT | yes | yes | yes |
| Replaced itself through the link (rename, `file_write`, `/install` or REBOOT) | yes (`/install`) | yes, both ways | yes |
| Window lists, `window_wait`, triggers, a script (`tests/win/ntui.py`) | 15 of 15, serial | 15 of 15, TCP and serial | 15 of 15, TCP and serial |
| Memory search, the network link by command (`tests/win/ntfind.py`) | 7 of 7, serial (no network to dial over) | 11 of 11 | 11 of 11 |
| The driver at boot: alone during the start, the service taking over, a hold, a stop (`tests/win/ntboot.py --crash`) | 26 of 26 | 26 of 26 | 26 of 26 |
| Restarted again and again through the service, the driver asked all the way (`tests/win/ntcycle.py`) | 5 of 5 | 4 of 4 | 5 of 5 |

The picture through GDI showed what the emulator's own screenshot showed (on Windows 2000 compared pixel for
pixel: the same but for the pointer; the security dialogs above are pictures taken on the logon desktop). Typing
was checked by opening Notepad from the Run box (Win+R) and typing a line with a capital in it, then reading it
off the picture; on Windows 2000 and NT 4 Enter typed at the logon dialog logged on. NT 4 SP1 has no `SendInput`,
so typing there went the older way (`keybd_event`).

`tests/win/ntboot.py` is the check of the driver at boot, over the serial line, with three restarts: after a
restart the driver greets alone (0.2 s into the kernel's start of its drivers) and tells how it stands, what the
kernel has loaded (8 modules on NT 4, 22 on 2000, 26 on XP at that moment), the kernel's memory and a registry
value; it writes a file and reads it back before the service runs; the service takes the line over (and 60 KB
written through the driver's line arrive whole, no byte lost, with the shell answering); Windows is caught and
held at the driver's start across a restart, a registry value is set while it stands still, and is there in the
running Windows after it is let go; Windows is stopped on purpose, the stop comes by itself with its code, and
inside it the modules, the kernel's memory and a port are read while the registry and unmapped memory are refused;
the stop holds while the host asks; a restart asked inside the stop restarts the machine and Windows comes up.

`tests/win/ntfind.py` is the check of the search and the network link by command: a text just written to a file is
found in the system's memory (all of it: 2 s on XP under KVM, 23 s on NT 4 and 75 s on 2000 emulated without it),
the images' own text with whose each place is, a regular expression, a range; then, over the serial line, the
command line's network link stopped (nobody answers on the port), a link begun by command that dials out with a
pairing code, ended, and the command line's begun again.

`tests/win/ntui.py` is the check of the window lists, the trigger and the watches, on a desktop that is logged on:
the top-level windows and the taskbar's own; a window trigger that presses Esc on the Run box the moment it shows;
`window_wait` told by the agent's own event when Notepad and its Edit control are there; the Run box's field and
Notepad's text read from the controls; colour triggers that agree with the picture's own pixels (so the palette of
a 16-colour and a 256-colour display is turned into red, green and blue the same way); a change trigger that sees
typing and types by itself; memory triggers on the kernel's image and a port trigger, through the driver; a script
that closes Notepad and clicks "No" by its name; and the triggers put away when the host is silent.

Faults found by running it, all fixed on this branch:

- The driver's first WIN_PEEK stopped Windows 2000: a calling-convention mismatch on `MmGetPhysicalAddress`
  (driver.c).
- Ctrl+C ended the shell and left its program running and printing.
- `/install` with new switches, typed through the agent, came back without the serial link (the copy just stopped
  still had the port), and before that didn't live through the restart it asked for.
- With the driver at boot, a shutdown now and then never finished (NT 4 and 2000): the service gone, the driver
  still answering, no restart. The driver's thread went on asking Windows for things (its list of modules, into
  memory that can be paged; files and the registry when the host asked) while Windows was putting the registry,
  the paging file and the disks away. It is now told of the shutdown and from then on answers only what needs
  nothing of Windows. `tests/win/ntcycle.py` restarts a machine again and again, asking the driver all the way.
- On the driver's serial line an answer of more than about a kilobyte (a file read, a picture) stopped part-way
  and went on only with the next answer: the interrupt routine could leave with the chip's "transmitter empty"
  already read away and bytes still to send.
- A picture that doesn't pack (Windows XP's photograph of a desktop, in 24 bits) never arrived: parts of it went
  in frames longer than the bridge's de-framer takes. No answer is over 8192 bytes now.

Seen with the driver at boot, and not the driver's: Windows 2000 under this emulator (no hardware virtualization)
now and then stops in its kernel on a warm restart, before any driver's code has run (it did before this driver
existed; the emulator is now started anew for each of its restarts), and once stayed for good in a shutdown that
was asked for ten seconds after its service had started, while it was still logging on. On NT 4 the port's own
driver (`Serial`) finds no port left when COM1 is the machine's only one and says so in the event log (NT's "at
least one service or driver failed" box at the logon screen can come from that).

Not run: real hardware; TCP on NT 4; other service packs; 16-bit colour; a second user on Windows XP (fast user
switching); a machine with the kernel debugger on its serial port; COM2 to COM4. Not to be merged before a real
machine.

## What answers what

| Request | On DOS | On Windows NT |
|---|---|---|
| PING / HELLO | the agent | the service; HELLO's `windows` byte is 3, the word after it the system's version (0400h, 0500h, 0501h) |
| FILE_READ / WRITE / ATTR / HASH, DIR_LIST | DOS | Win32, long file names; paths and names in the OEM code page, as on the wire |
| KEYS_SEND (cooked keys) | BIOS type-ahead buffer: DOS's prompt | the agent's own command shell (`cmd.exe`, no window), a line at a time |
| CONSOLE_GET | what DOS wrote to the console (INT 29h) | what that shell and its programs printed (64 KB kept) |
| SCREEN_GET | the text screen | the last 25 lines of that shell, as an 80x25 text screen |
| KEYS_RAW, WIN_KEYS (scan codes) | the 8042 / the VxD | the desktop that has the keyboard (`SendInput`), the logon screen included |
| WIN_MOUSE | the VxD: `mouse_event` | `mouse_event`: the flags on the wire are Windows' own |
| WIN_GRAB | the VxD: GDI copies the screen | GDI copies the screen; ready when the request returns; 8 bits a pixel with its colours, or 24 |
| MEM_READ / MEM_WRITE | real-mode memory | the driver: physical memory (the first megabyte is the same memory as on DOS) |
| WIN_PEEK / WIN_POKE | the VxD: linear address in the system VM | the driver: linear address, as the kernel has it |
| IO_IN / IO_OUT | IN / OUT | the driver: the HAL's port calls |
| REBOOT | warm boot | a forced system restart |
| WIN_VGA / WIN_DAC / WIN_VMEM | the VxD: the display's own registers and memory | refused (`BAD_ARGS`): NT keeps the display to its driver; the picture is WIN_GRAB's |
| WIN_INFO | the VxD | `device` 81h, flags 4 (packs), 8 (Windows' calls), 10h (lists windows), 20h (watches), 80h (the driver answers) |
| WIN_UI | the VxD asks USER, at a moment a program may | the service asks USER (`GetWindow`, `GetWindowText`), at once; a text field is asked what it holds with a 300 ms limit, so a hung program doesn't hold the agent |
| WIN_TRIG | the VxD: a hook tells it of new windows | the service looks ten times a second, and says so itself when the stages are met (WIN_EVENT) |
| WIN_WATCH | the VxD: its own timer, GDI in a program's time | a ticker thread on the millisecond clock: windows from USER, a rectangle of the screen through GDI, memory and ports through the driver; the steps are `mouse_event` and typed scan codes |
| WIN_NET | the VxD: a link through Windows' TCP/IP beside the resident part's | the service's own network link, ended and begun while it runs: listen on a port, connect to a host with a pairing code, stop, or again as the command line said. Not kept over a restart of the service |
| NT_INFO, NT_MODS, NT_REG, NT_HOLD | - | the kernel driver, alone on the line or through the service: how it stands, what the kernel has loaded, the registry, a hold at the start or in a stop |
| WIN_FIND | the VxD looks through the page tables | the service looks, in slices, through the system's half of the address space (80000000h and up); the driver says which pages are in memory and are RAM, so a device's registers are never read. A program's own memory is not searched: on NT each has its own, and no request says whose |

So `run_command` on an NT machine types the command at the agent's shell and reads what it prints, exactly as it
does at a DOS prompt: `cl /c hello.c`, `nmake`, `build -cZ`, `dir`. The shell runs as the service does (the system
account), in the root of the system drive. Ctrl+C (`{Ctrl+C}`) ends whatever the shell is running, and what that
started; the shell itself goes on, where it was.

Typing and the mouse go to whichever desktop has the keyboard, so the logon screen and a locked workstation can be
driven. Ctrl+Alt+Del can't be typed on NT (the system takes it below where typed keys go in); when the scan codes
that come in are Ctrl and Alt down and then Del, the service posts it to the logon process as a remote-control
program does.

Without the driver (`/nodriver`, or `COMRADNT.SYS` missing) everything else works; memory and ports answer with
status `ACCESS`.

## The driver at boot

NT has no DOS under it, so nothing of COMRADE's can be there before Windows as the resident agent is on DOS. The
nearest thing is a boot driver: one the loader reads into memory together with the kernel, which runs before any
disk driver has started. `COMRADNT /install /COM1` makes COMRADNT.SYS one (a copy in `system32\drivers`, start type
"boot", in the first group of drivers the loader starts), and from the next restart:

- **The driver has the serial port.** It runs the 16550 by its registers, with the port's interrupt connected to
  itself, and marks the port as taken the way the kernel debugger's port is marked (`KdComPortInUse`), so Windows'
  own serial driver passes it over: there is no COM1 in Windows then. (The kernel debugger on the same port wins:
  the driver then leaves it alone.)
- **It answers alone until the service runs**, from about 0.2 s after the kernel begins to run drivers: memory,
  ports, files (through the kernel's own file calls, so as soon as the boot disk can be read; a path, or the
  kernel's own name: `\SystemRoot\system32\drivers\foo.sys`), the registry, the list of what the kernel has loaded
  (which grows as Windows starts: its last entries are where the start has got to), a restart. Its greeting says
  "the kernel driver alone" (HELLO's `windows` byte is 4), and the bridge's `status` says which tools work then.
- **The service takes the line over** when it starts (it asks the driver for the line: `SER_ATTACH`), greets as
  the service, and from then on reads and writes the serial line through the driver; everything works as before.
  When the service is stopped, or ends without saying so, the driver answers again. The network link is the
  service's alone.
- **A stop (a blue screen) is told.** The kernel calls the driver when it stops; the driver sends the stop code and
  its four parameters by itself, and then goes on answering from inside the stop, with the machine at a standstill:
  the modules as they were (so the driver a parameter points into can be named), memory that is there, ports, a
  restart. Windows' own handling of the stop (the memory dump, the restart it is set to make) waits meanwhile: 3 s
  for a host's first request, then 20 s after each (`nt_hold stop_wait`), or until `nt_hold release`. The bridge
  asks by itself every 5 s from the moment the stop is told, for up to ten minutes, so that whoever is using it
  has time to look; with no bridge on the line Windows goes on after the 3 s.
- **Windows can be held at its start.** At its own start the driver listens 250 ms for a host that asks for a hold
  (`nt_hold catch` asks every 100 ms across a restart). Held, Windows waits before any later driver has run, and
  the registry can be changed: a driver that stops Windows at every start is turned off (`Start` = 4 under its
  `Services` key) before it gets its turn. This is the way out of a machine that never reaches the desktop.

The tools: `nt_status` (who is on the line, a stop and what it points into), `nt_drivers`, `nt_registry`,
`nt_hold`. On the wire: NT_INFO, NT_MODS, NT_REG, NT_HOLD and WIN_EVENT's first byte 3 (doc/PROTOCOL.md, "Windows
NT's kernel driver").

What it costs and what it can't do:

- **Windows has no COM1** while the driver has it, and the driver can't be unloaded: `COMRADNT /remove` (or
  `/install` without `/COMn`, or with `/noboot`) gives the port back at the next restart.
- **A restart asked of the driver alone is a reset**: nothing is put away first (the registry is written through;
  files that were open are checked by Windows at the next start). Through the service it is a proper restart.
- **Alone, the driver has no desktop, no shell, no directory listing**: the screen, keys, the mouse, `run_command`,
  `dir_list` and the window tools are the service's. A text-mode blue screen isn't read as a picture; its code
  and parameters are.
- **A boot driver that can't be loaded can keep Windows from starting.** `/install` therefore looks every name the
  driver imports up in this Windows' own `ntoskrnl.exe` and `hal.dll` first (`tools/ntimports.py` is the same check
  from outside): if one is missing the driver stays loaded on demand, as before, and nothing answers early. Its
  failing to load is set to be passed over (error control "normal"), not to stop the start.
- **Fixed places**: COM1 to COM4 at their standard addresses and interrupts (3F8/4, 2F8/3, 3E8/4, 2E8/3).

## Installing

Copy `COMRADNT.EXE` and `COMRADNT.SYS` into one directory on the machine, and as an administrator:

    COMRADNT /install /COM1                         a serial port, 115200 (or /B baud); the driver at boot, see above
    COMRADNT /install /listen 2001                  the bridge dials in:   comrade --tcp HOST:2001
    COMRADNT /install /connect 192.168.1.10:2001    the agent dials out:   comrade --listen 2001
    COMRADNT /install /COM1 /connect syslop.ai:2323 /ID K7P2QX      both links, and a gateway's pairing code

The switches are the DOS agent's where they mean the same. `/install` registers the service (it starts with
Windows from then on, before anyone logs on), and the service loads the driver. `COMRADNT /remove` stops and removes
both. `COMRADNT /run ...` runs it in the foreground instead, for trying it.

With `/COMn` the driver is also set to be loaded at boot and to keep that port itself ("The driver at boot"): that
begins with the next restart; until then the service has the port, as it has with `/noboot` always. `/noboot`
leaves the driver loaded on demand: nothing answers before the service runs or in a stop, and Windows keeps its COM
port.

`/install` again with other switches changes a running agent's links, and can be typed through the agent itself
(`run_command`), as `COMRADE /R` on DOS: the link drops while the service restarts and comes back as asked.

Plain TCP, no TLS, as on DOS: the pairing code is the only key.

Windows XP's firewall (on from Service Pack 2) turns `/listen`'s callers away until the port is let through:
`netsh firewall add portopening TCP 2001 COMRADE`. `/connect` and the serial link need nothing.

## How it is made

```
 bridge ── serial / TCP ──► COMRADNT.EXE (service, the system account)
                               core.c    the protocol: frames, CRC, LZSS, every payload
                               wwatch.c  Windows' windows, the trigger on them, the watches
                               wfind.c   the search of memory
                               win32.c   links, files, the shell, the desktop, the service itself
                               │  DeviceIoControl, one a request (comradnt.h)
                               ▼
                            COMRADNT.SYS (ring 0)
                               driver.c  physical memory, linear memory, I/O ports
                               kagent.c  the serial port and the protocol by itself: at boot, in a stop
                               │
                               ▼  the 16550 (COM1)  ── serial ──► bridge
```

- **`src/nt/wwatch.c`** is the window lists, the trigger and the watches (WIN_UI, WIN_TRIG, WIN_WATCH), as
  portable as core.c: it looks and acts from `core_tick()`, which the system layer's ticker thread calls under the
  same lock as the requests.
- **`src/nt/wfind.c`** is the search of memory (WIN_FIND), the VxD's rules in C: also portable, also run from
  `core_tick()`, a slice of at most 12 ms at a time.
- **`src/nt/core.c`** is the protocol and nothing else. It includes `src/proto.h`, the DOS agent's own header, for
  the opcodes. Everything it needs done is an `os_*` call (`core.h`).
- **`src/nt/win32.c`** answers those on NT. One thread reads each link, one reads the shell; requests are handled
  one at a time under a lock. Serial is overlapped I/O on the COM port; TCP is Winsock 1.1 (`/listen`, or `/connect`
  with redial after 1 s doubling to 30 s, a minute after a refused pairing code).
- **`src/nt/kagent.c`** is the driver as an agent of its own: the 16550 (an interrupt routine that fills and
  empties two rings), the frames, the requests it answers alone (a system thread: the registry and files want
  one), the service's side of the line (attach, read, write), the stop (polled, with nothing of Windows' called
  but what may be called there) and the hold at its start.
- **`src/nt/driver.c`** is a legacy (NT 4 style) driver: no PnP, loaded by the service control manager, one open at a
  time, which the service holds. Linear memory is reached through its physical page, mapped anew for each request,
  so an address that isn't there is refused without being touched, and a write-protected page can still be written.
- **`src/nt/posix.c`** stands in for `win32.c` on the build machine, for the tests only.
- **`tools/ntsys.py`** finishes the driver image after the link (a true checksum, not marked as a DLL) and checks it
  (native subsystem, relocations, imports from the kernel and the HAL only).

Both files are built with the Open Watcom that builds the DOS agent, the driver against Watcom's own DDK headers
and import libraries: nothing of Microsoft's is needed or in the repository.

## Not done yet

- **A real machine**: see "Where this stands".
- **A search of a program's own memory.** WIN_FIND on NT covers the system's memory; the memory of one program
  (a game's score, say) would need a request that names the program.
- **Updating itself**: `update_agent` and `check_update` are the DOS agent's and refuse an NT machine. An NT update
  has to replace two files, one of them running.
- **One thing at a time in the driver alone.** A file request made while Windows can't yet give the file (it is
  checking the disk after a reset, say) waits in the kernel until it can, and the driver answers nothing else
  meanwhile; the bridge sees a silent line for that long. Seen on NT 4 after a reset: some tens of seconds.
- **More in the driver alone**: a directory listing and file attributes (now the service's only); taking the
  line back from a service that is there but stuck; typing and the mouse below Win32 (through the keyboard and
  mouse class drivers, so they work with no desktop at all and Ctrl+Alt+Del is a real one); the text of a blue
  screen as a picture.
- **The driver's serial line on real hardware**: tried in QEMU only. A real 16550 at 115200 with the interrupt
  shared or slow to be served is the thing to watch (`nt_status` counts bytes lost).
- **A full-screen DOS box or text-mode setup** can't be read (no WIN_VGA on NT).
- **Windows NT 3.51, 64-bit Windows, Vista and later** (services there have no desktop): not tried, not expected to
  work as it is.

## Windows in QEMU, for testing this

Windows XP (SP3): `-M pc -accel kvm -cpu pentium3`, IDE, `-vga cirrus`, `-net nic,model=rtl8139`; installs
unattended from an answer file on a floppy (`winnt.sif` with `Repartition=Yes`), and `[GuiRunOnce]` can turn the
firewall off and run `COMRADNT /install` off the same floppy.

Windows NT 4 (the 1996 CD, SP1): `-M pc,acpi=off -accel kvm -cpu pentium -m 64`, a 2 GB IDE disk, `-vga cirrus`.
Setup is walked by keyboard (no answer file from the CD). In its display step, Test hangs on a yellow screen:
Cancel instead (it runs in VGA). Neither the AMD PCnet driver on the CD nor the NE2000 one (`ne2k_isa`) started
the network. A ready-made Virtual PC image of NT 4 SP6a stopped with STOP 0x0000000A at start-up.

Windows 2000:


What it took (QEMU 10): `-M pc,acpi=off -cpu pentium -accel tcg -win2k-hack`, an IDE disk, `-vga cirrus`,
`-net nic,model=pcnet`. With KVM the first start after the text part of setup hangs at "Starting up". Setup may
reset while "Installing Components" and begin its second part again (Windows 2000's disk driver and a fast disk);
it got through on a later try. Setup's text part stops twice for Enter (the partition, the file system) even
with an answer file. An answer file on a floppy (`winnt.sif`) with `[GuiRunOnce]` can copy COMRADNT's two files off
the same floppy and run `/install` at the first logon.
