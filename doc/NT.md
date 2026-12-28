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

**Where this stands: first cut, run on Windows 2000 in an emulator.** `build-nt.sh` builds both files with Open
Watcom. The protocol core (`src/nt/core.c`) is tested on the build machine against the bridge's own codec
(`tests/test_nt.py`, 16 tests).

What has run, on Windows 2000 Professional (5.00.2195, no service pack) in QEMU 10 (Pentium, 256 MB, Cirrus
display at 800x600 in 256 colours, AMD PCnet, a serial port on a socket), installed with `/COM1 /listen 2001` and
driven with the bridge's own code, over TCP and again over the serial line, 11 checks of 11 on each:

- the service installs, starts with Windows before anyone logs on, and loads the driver; HELLO says NT 5.00 with
  both links and the driver;
- a 55 KB file written, read back and hashed; `C:\` listed with its long names;
- `run_command`: `ver` and `dir c:\comrade` come back as typed at a prompt;
- the picture through GDI matches the emulator's own screenshot, at the desktop and at the logon dialog;
  the Windows key opened the Start menu, Enter at the logon dialog logged on; the mouse moves;
- the driver: physical memory (the BIOS date at FFFF5h, the BIOS data area), linear memory (`MZ` at the kernel's
  base, 80400000h), ports (the CMOS clock);
- the agent replaced itself: the running EXE renamed with `run_command`, both new files written with `file_write`
  and checked with `file_hash`, REBOOT, and the new build answered.

One fault found there and fixed: the driver's first WIN_PEEK stopped Windows (a calling-convention mismatch on
`MmGetPhysicalAddress`, see driver.c).

Not run: real hardware, Windows NT 4 and XP, `/connect` and `/ID`, 16- and 24-bit colour, Ctrl+Alt+Del, Ctrl+C in
the shell. Not to be merged before a real machine.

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
| WIN_INFO | the VxD | `device` 81h, flags 4 (packs), 8 (Windows' calls), 10h (the driver answers) |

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
                               win32.c   links, files, the shell, the desktop, the service itself
                               │  DeviceIoControl, one a request (comradnt.h)
                               ▼
                            COMRADNT.SYS (ring 0)
                               physical memory, linear memory, I/O ports
```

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

- **Running it on more than one Windows 2000 in an emulator**: see "Where this stands". NT 4 and XP, then a real
  machine.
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

## Windows 2000 in QEMU, for testing this

What it took (QEMU 10): `-M pc,acpi=off -cpu pentium -accel tcg -win2k-hack`, an IDE disk, `-vga cirrus`,
`-net nic,model=pcnet`. With KVM the first start after the text part of setup hangs at "Starting up". Setup may
reset while "Installing Components" and begin its second part again (Windows 2000's disk driver and a fast disk);
it got through on a later try. Setup's text part stops twice for Enter (the partition, the file system) even
with an answer file. An answer file on a floppy (`winnt.sif`) with `[GuiRunOnce]` can copy COMRADNT's two files off
the same floppy and run `/install` at the first logon.
