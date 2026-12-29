# COMRADE on Windows NT

Windows NT (NT 4, 2000, XP; 32-bit x86) has no DOS under it, so neither the resident agent nor its VxD loads there.
On NT, COMRADE is two files that go on the machine together:

- **`COMRADNT.EXE`**, a service. It keeps the links (a COM port, TCP, or both at once) and speaks COMRADE's protocol.
- **`COMRADNT.SYS`**, its kernel driver. It answers what only ring 0 can: memory and I/O ports.

**The protocol is the DOS agent's, unchanged** (doc/PROTOCOL.md): the same frames and CRC, the same opcodes and
payloads, answers on the link the request came in on, the same pairing line for a gateway. The bridge needs no new
tools and no NT mode: `file_*`, `dir_*`, `run_command`, `console_read`, `screen`, `screenshot`, `keys_send`,
`mouse_*`, `mem_*`, `io_*` are the same tools. One byte of HELLO says it is NT (below), and the bridge treats the
machine as it treats Windows 95 with the device loaded.

**Where this stands: run on Windows NT 4, 2000 and XP in an emulator; not yet on real hardware.** `build-nt.sh`
builds both files with Open Watcom. The protocol core (`src/nt/core.c`) is tested on the build machine against the
bridge's own codec (`tests/test_nt.py`, 28 tests). `tests/win/ntcheck.py` is the check run on each Windows below,
with the bridge's own code: 14 checks a link (a file written, read back and hashed, long names, `C:\` listed,
`run_command`, Ctrl+C on a running program, the text screen, WIN_INFO, the desktop's picture, the mouse, the
Windows key, physical memory, kernel memory, memory that isn't there, a port, and still answering after).

All in QEMU 10, installed with `/COM1 /listen 2001`, the same build (8f0b8260) on each:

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
| Window lists, `window_wait`, triggers, a script (`tests/win/ntui.py`, build a79885be) | 15 of 15, serial | 15 of 15, TCP and serial | 15 of 15, TCP and serial |

The picture through GDI showed what the emulator's own screenshot showed (on Windows 2000 compared pixel for
pixel: the same but for the pointer; the security dialogs above are pictures taken on the logon desktop). Typing
was checked by opening Notepad from the Run box (Win+R) and typing a line with a capital in it, then reading it
off the picture; on Windows 2000 and NT 4 Enter typed at the logon dialog logged on. NT 4 SP1 has no `SendInput`,
so typing there went the older way (`keybd_event`).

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
- A picture that doesn't pack (Windows XP's photograph of a desktop, in 24 bits) never arrived: parts of it went
  in frames longer than the bridge's de-framer takes. No answer is over 8192 bytes now.

Not run: real hardware; TCP on NT 4; other service packs; 16-bit colour; a second user on Windows XP (fast user
switching). Not to be merged before a real machine.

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

## Installing

Copy `COMRADNT.EXE` and `COMRADNT.SYS` into one directory on the machine, and as an administrator:

    COMRADNT /install /COM1                         a serial port, 115200 (or /B baud)
    COMRADNT /install /listen 2001                  the bridge dials in:   comrade --tcp HOST:2001
    COMRADNT /install /connect 192.168.1.10:2001    the agent dials out:   comrade --listen 2001
    COMRADNT /install /COM1 /connect syslop.ai:2323 /ID K7P2QX      both links, and a gateway's pairing code

The switches are the DOS agent's where they mean the same. `/install` registers the service (it starts with
Windows from then on, before anyone logs on), and the service loads the driver. `COMRADNT /remove` stops and removes
both. `COMRADNT /run ...` runs it in the foreground instead, for trying it.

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
                               physical memory, linear memory, I/O ports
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
- **More in the driver.** What it has now is what the protocol already asked of ring 0. Next, in the order that
  seems most useful: typing and the mouse below Win32 (through the keyboard and mouse class drivers, so they work
  with no desktop at all and Ctrl+Alt+Del is a real one); the driver keeping the link itself from boot (as the DOS
  agent is there before Windows), so a machine that stops on a blue screen or never reaches the service can still
  be read; a blue screen's text.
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
