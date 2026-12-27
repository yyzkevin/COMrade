# COMRADE in Windows

COMRADE stays resident and keeps its link, serial or TCP, while Windows runs. In 386 enhanced mode (Windows 3.1,
Windows 95) Windows also loads COMRADE's own virtual device, a VxD, from the same file. From then on the resident
part is only the pipe: it carries requests and answers between the link and the device, and the device does the
work from inside Windows, at ring 0, by making Windows' own calls. Nothing is installed in Windows and no file there
is changed. When Windows ends, the resident part answers for itself again.

| | DOS | Windows, standard mode | Windows 3.1, 386 enhanced | Windows 95 |
|---|---|---|---|---|
| The link stays up | yes | yes | yes | not tried yet |
| Files, memory | by the agent | by the agent | by the device, through Windows; memory at any linear address | not tried yet |
| The screen | text, by the agent | no | Windows' picture as GDI copies it; a DOS box from the display itself | not tried yet |
| The keyboard | BIOS buffer, 8042 | no | typed into the VM that has it (VKD) | not tried yet |
| The mouse | no | no | to a pixel or by a distance, with its buttons, through `mouse_event` | not tried yet |

**Where this stands.** The first version of the device read the VGA's registers and memory for the screen and fed
bytes to the keyboard controller for the mouse. That ran on QEMU and on 86Box (Pentium, Award BIOS, Cirrus GD5446)
with MS-DOS 6.22 and Windows 3.1 over a serial line: the link, typing and the 16-colour screen worked, the mouse only
on QEMU. The screen through GDI, the mouse through `mouse_event`, and files and memory answered by the device are
the design described here and are being put in; this table will say what has run where. Nothing has run on
real hardware, on Windows 95, or with the link over TCP yet.

## For the bridge's user

Nothing to set up. While Windows runs with the device in it, the machine has a screen channel by itself (`dos_status`
shows `channels: [..., "screen"]` and `dos.windows`), and the tools go through it:

- `screen`, `screenshot`: Windows' screen is the picture GDI copies of it, so any display driver, size and number of
  colours. Windows copies it when the program in front next takes its messages; a program that is busy or hung makes
  the picture wait, and the tool says so after 20 seconds. A screen channel of the machine's own (`86box:`, `qemu:`,
  an IP KVM) comes first.
- `screen_read`, and the same tools when a DOS box fills the screen: read from the display itself. A text screen comes
  as text; DOS's graphics modes (16 colours, 320x200 in 256) as a picture.
- `keys_send`, `key_down`, `key_up`, and the keys of `screen`: typed into whichever VM has the keyboard, Windows or a DOS
  box, as scan codes, so `{Alt+F}` and `{Alt+Tab}` work.
- `mouse_move`, `mouse_click`: to a pixel of the picture, exactly, or with `relative=true` by a distance (Windows
  speeds a distance up as it does a real mouse's; a pixel is exact). They go in through `mouse_event`, where Windows'
  own mouse driver puts what the mouse does, so it doesn't matter which mouse the machine has, or whether it has one.
- `file_*`, `dir_*` and the rest of the file tools are the same tools; the device answers them through Windows.
- `mem_read`, `mem_write`, `mem_dump`: up to `0xFFFFF` as always. Above that the address is a linear address as
  Windows' system VM has it (Windows' own memory, its programs'), read and written by the device.
- `run_command`, `console_read` and `keys_send(via="agent")` are DOS's: they don't reach Windows.

`COMRADE /NOWIN` keeps Windows from loading the device. Windows still starts and the link still stays up in standard
mode; in 386 enhanced mode Windows' serial driver then takes a COM1-COM4 link away from COMRADE.

## How it works

```
 bridge ── serial / TCP ──► COMRADE (DOS TSR, loaded before Windows: global, in every VM)
                               │  while the device is there: the pipe. Each request goes down
                               │  with a far call to the device's entry, the answer comes back up
                               ▼
                            COMRADE's VxD (ring 0), the second half of COMRADE.EXE
                               keys:   VKD_Force_Keys, into the VM with the keyboard
                               mouse:  USER's mouse_event, called in the system VM
                               screen: GDI copies it to a bitmap; the device reads the bits
                               files:  through Windows' file system      memory: by linear address
```

- **One file.** `COMRADE.EXE` is the DOS program followed by the device (an LE image), the way a Windows program
  carries a DOS stub: `build.sh` links the device with the DOS program as its stub, and `tools/exejoin.py` checks that
  DOS still loads the same program from the joined file. DOS never loads the second half.
- **Loading.** The resident part hooks INT 2Fh. When Windows starts (AX=1605h) and it is 386 enhanced mode, it
  adds its own file to the list of devices Windows loads, with the address of a small block (`win_blk`, isr.asm)
  as reference data. Windows' exit (AX=1606h) clears what the device left there.
- **The entry.** At `Device_Init` the device finds the block, allocates a V86 callback and stores its address in it.
  A request is put in a request block and passed down with a far call to that address; the device
  writes the answer's payload straight into the agent's reply buffer, and the agent frames and sends it as any other.
  Without the device (DOS, standard mode, `/NOWIN`) the agent answers what it can itself, and a request that is the
  device's own (`OP_WIN_*`) is answered `ERROR BAD_ARGS`.
- **Windows' own calls.** The device finds `mouse_event` in USER and the GDI calls by reading the module tables
  Windows keeps in memory, and calls them in the system VM as a driver's interrupt would. `mouse_event` is made to
  be called that way. GDI is not: it may only be called while a program is between messages, so the device asks
  for that moment (Windows 95 has a service for it; on Windows 3.1 the device posts a message whose answer
  comes back to it) and copies the screen then. That is why a picture is asked for first and fetched when it is
  ready (`WIN_GRAB`, doc/PROTOCOL.md).
- **The link.** Nothing is handed over: the resident part keeps the UART or the packet driver. Windows' serial
  device (VCD) would give a COM port to one VM and show the others an imitation; the device has VCD declare the link's
  port global (`VCD_Set_Port_Global`), as VMD does for a serial mouse, and its interrupts and ports stay as they were.
- **HELLO** says how Windows stands: none, standard or enhanced, and the VMM's version once the device answers.

## Not done yet

- **Running it**: see "Where this stands" above. Windows 95 and real hardware come before this is merged.
- **Handing the link over**, in both directions: the device taking the serial port or the network card for itself
  while Windows runs (talking through Windows' own stack), and giving it back to the resident part when Windows
  ends. Planned, not started.
- **A DOS box that fills the screen in a mode of its card's own** (SVGA games) can't be read; text and the
  standard VGA modes can.
- **OS/2**: no.
