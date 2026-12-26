# COMRADE in Windows

COMRADE stays resident and keeps its link, serial or TCP, while Windows runs. In 386 enhanced mode (Windows 3.1,
Windows 95) Windows also loads COMRADE's own virtual device, a VxD, and the bridge gets Windows' screen, keyboard and
mouse through it. Nothing is installed in Windows and no file there is changed.

| | DOS | Windows, standard mode | Windows 3.1, 386 enhanced | Windows 95 |
|---|---|---|---|---|
| The link stays up | yes | yes | yes | not tried yet |
| Files, memory, ports | yes | yes | yes | not tried yet |
| The screen | text, by the agent | no | text and 16-colour VGA pictures, by the device | not tried yet |
| The keyboard | BIOS buffer, 8042 | no | typed into the VM that has it, by the device | not tried yet |
| The mouse | no | no | PS/2 packets, by the device: works in QEMU, not in 86Box | not tried yet |

Tried on QEMU and on 86Box (Pentium, Award BIOS, Cirrus GD5446) with MS-DOS 6.22 and Windows 3.1, over a serial
line. Not yet on real hardware, not yet with Windows 95, and not yet with the link over TCP.

## For the bridge's user

Nothing to set up. While Windows runs with the device in it, the machine has a screen channel by itself (`dos_status`
shows `channels: [..., "screen"]` and `dos.windows`), and the tools go through it:

- `screen`, `screenshot`, `screen_read`: what the monitor shows. A text screen (a DOS box that fills the screen)
  comes as text; Windows comes as a picture when its display driver is plain VGA (640x480 or 800x600 in 16 colours).
  A picture takes about 3 seconds over a 115200 baud line. Other display drivers (256 colours and up) can't be read:
  the tool says so. A screen channel of the machine's own (`86box:`, `qemu:`, an IP KVM) comes first, and has no such limit.
- `keys_send`, `key_down`, `key_up`, and the keys of `screen`: typed into whichever VM has the keyboard, Windows or a DOS
  box, as scan codes, so `{Alt+F}` and `{Alt+Tab}` work.
- `mouse_move(relative=true)`, `mouse_click()` without a place: where a PS/2 mouse is in use. Windows scales and speeds up
  what the mouse sends, so move, look, and correct.
- Files, memory and I/O ports are the agent's as always. `run_command`, `console_read` and `keys_send(via="agent")` are DOS's:
  they don't reach Windows.

`COMRADE /NOWIN` keeps Windows from loading the device. Windows still starts and the link still stays up in standard
mode; in 386 enhanced mode Windows' serial driver then takes a COM1-COM4 link away from COMRADE.

## How it works

```
 bridge ── serial / TCP ──► COMRADE (DOS TSR, loaded before Windows: global, in every VM)
                               │  a request it doesn't know (OP_WIN_*): far call to the device's entry
                               ▼
                            COMRADE's VxD (ring 0), the second half of COMRADE.EXE
                               keys: VKD_Force_Keys      screen: the VGA's registers and memory
                               mouse: bytes to the keyboard controller as "from the mouse"
```

- **One file.** `COMRADE.EXE` is the DOS program followed by the device (an LE image), the way a Windows program
  carries a DOS stub: `build.sh` links the device with the DOS program as its stub, and `tools/exejoin.py` checks that
  DOS still loads the same program from the joined file. DOS never loads the second half.
- **Loading.** The resident part hooks INT 2Fh. When Windows starts (AX=1605h) and it is 386 enhanced mode, it
  adds its own file to the list of devices Windows loads, with the address of a small block (`win_blk`, isr.asm)
  as reference data. Windows' exit (AX=1606h) clears what the device left there.
- **The entry.** At `Device_Init` the device finds the block, allocates a V86 callback and stores its address in it.
  A request the resident part doesn't know is put in a request block and passed down with a far call to that address; the device
  writes the answer's payload straight into the agent's reply buffer, and the agent frames and sends it as any other.
  Without the device (DOS, standard mode, `/NOWIN`) such a request is answered `ERROR BAD_ARGS`, as before.
- **The link.** Nothing is handed over: the resident part keeps the UART or the packet driver. Windows' serial
  device (VCD) would give a COM port to one VM and show the others an imitation; the device has VCD declare the link's
  port global (`VCD_Set_Port_Global`), as VMD does for a serial mouse, and its interrupts and ports stay as they were.
- **HELLO** says how Windows stands: none, standard or enhanced, and the VMM's version once the device answers.

## Not done yet

- **Windows 95**: the same device should load there (it is built to the 3.1 interface), but it hasn't been run.
- **The mouse** needs another way in for machines whose keyboard controller or Windows driver doesn't take the D3h
  command (86Box's Pentium board among them), and for serial mice. No pixel to go to yet: only distances.
- **Other display drivers**: 256 colours and up need the card's banking or a linear frame buffer.
- **Handing the link over** (letting Windows have the network card or the port, the device talking through
  Windows' own stack) is planned, not started.
- **OS/2**: no.
