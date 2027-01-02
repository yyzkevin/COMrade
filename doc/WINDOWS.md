# COMRADE in Windows

COMRADE stays resident and keeps its link, serial or TCP, while Windows runs. In 386 enhanced mode (Windows 3.1,
Windows 95) Windows also loads COMRADE's own virtual device, a VxD, from the same file. From then on the resident
part is only the pipe: it carries requests and answers between the link and the device, and the device does the
work from inside Windows, at ring 0, by making Windows' own calls. Nothing is installed in Windows and no file there
is changed. When Windows ends, the resident part answers for itself again.

| | DOS | Windows, standard mode | Windows 3.1, 386 enhanced | Windows 95 |
|---|---|---|---|---|
| The link stays up | yes | yes | yes | yes |
| Files, memory | by the agent | by the agent | by the device, through Windows; memory at any linear address | the same, with long file names |
| The screen | text, by the agent | no | Windows' picture as GDI copies it; a DOS box from the display itself | Windows' picture as GDI copies it |
| The keyboard | BIOS buffer, 8042 | no | typed into the VM that has it (VKD) | the same |
| The mouse | no | no | to a pixel or by a distance, with its buttons, through `mouse_event` | the same |
| Windows' windows | no | no | listed by USER: titles, classes, places; a dialog's controls with their text | the same |
| A trigger | no | no | the device watches for a window, a control, and says so by itself | the same |

**Where this stands.** What has run, all over a serial line at 115200:

- Windows 3.1 with MS-DOS 6.22, on QEMU (standard VGA) and on 86Box (Pentium, Award BIOS, Cirrus GD5446, PS/2 mouse),
  640x480 in 16 colours: the device loads, the link stays up, files and memory are answered by the device (a
  264 KB file read back byte for byte; requests while a DOS box is busy with DOS), the pointer lands on the pixel
  asked for, clicks and double clicks open menus and programs, the screen through GDI matches the emulator's own
  screenshot, a full-screen DOS box is read as text, Windows can be left and started again, and standard mode
  leaves the resident part answering by itself.
- Windows 95 (OSR2) on 86Box (Pentium, Cirrus GD5446 with Windows' own driver, 640x480 in 256 colours, PS/2
  mouse): the device loads and the link stays up; the screen through GDI matches the emulator's screenshot, colours
  included; the pointer lands on the pixel asked for; a click opens the Start menu, a double click My Computer, a
  right click the desktop's menu; typing works; directory listings show long names, a file with a long name was
  written and read back; memory by linear address; Windows shut down and the resident part answered again.
  A DOS box in a window takes typing through the device and from the keyboard while requests keep being answered
  (60 of 60), and is closed again. Not tried there: a DOS box that fills the screen, other colour depths.

- Windows' windows and the trigger, on both (Windows 3.1 on QEMU, Windows 95 on 86Box): the top-level windows are
  listed in 0.03 to 0.09 s and a dialog's controls (14 in Notepad's Open dialog on 3.1, 16 on 95, with their text
  and places) in 0.03 to 0.07 s; a button clicked at the middle of the place listed for it acts (Cancel closes the
  dialog). A trigger of two stages (the Open dialog, then its Cancel button) fired about 0.6 s after it was armed
  and the keys typed, and the event was at the bridge 5 to 20 ms after the device fired it, with nothing asked
  meanwhile; a trigger whose window never comes says so when its time is up (3.00 s asked, the event at 3.00 s on
  3.1 and 3.13 s on 95). A dialog opened and closed again by keys sent in one go (gone before any look could
  see it) was seen every time on both, by the hook itself: 12 of 12 on Windows 95, 14 of 14 on Windows 3.1. Leaving Windows with a trigger armed
  (3.1: to DOS and `win` again; 95: MS-DOS mode and `exit`) leaves the resident part answering and the device
  back afterwards with no trigger; a DOS box is found by a trigger on its title, takes keys with requests right
  behind them, and Windows' windows are still listed while it has the keyboard.
  Not tried: a program that is hung while its windows are asked about (the device's Windows calls would wait for
  it, as a picture does), triggers left armed for hours, more than one bridge at a time. On Windows 95 the text
  of an edit field or a combo box in another program's dialog came back empty; buttons and labels have theirs.

Nothing has run on real hardware or with the link over TCP yet, and the display drivers tried are the ones above.

## For the bridge's user

Nothing to set up. While Windows runs with the device in it, the machine has a screen channel by itself (`status`
shows `channels: [..., "screen"]` and `dos.windows`), and the tools go through it:

- `screen`, `screenshot`: Windows' screen is the picture GDI copies of it, so any display driver, size and number of
  colours. Windows copies it when the program in front next takes its messages; a program that is busy or hung makes
  the picture wait, and the tool says so after 20 seconds. A machine with a screen channel of its own (`86box:`, `qemu:`, an
  IP KVM) gives the picture through that one: it is there at once, where a serial line takes half a minute for it.
- Keys and the mouse go through the device first even then; the machine's own channel gets them when the device doesn't
  answer (Windows not up yet, hung), and for the next minute after a failure.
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
- `mem_find`: the machine searches its own memory for text (either case, 8-bit or 16-bit characters), bytes with
  wildcards, or a small regular expression, and only the places come back (doc: "Finding things in memory" below).
- Windows' windows by name, not by picture: `Windows.windows()` lists the top-level windows (title, class, place,
  which is in front), `Windows.controls(hwnd)` what is inside one (a dialog's buttons and fields with their text and
  places, so a button can be clicked at its middle), and `Windows.wait_for(stages, timeout_s)` waits for a window,
  then a control in it, without asking the machine anything meanwhile: the device watches and says so itself
  (comrade/windows.py; `tests/win/probe.py` has `wins`, `ctls`, `wait`).
- `triggers_arm`, `triggers_list`, `triggers_disarm`: up to eight triggers the device watches for by itself and
  *acts on* by itself, within milliseconds: a part of the screen changing or showing a colour, a window, bytes in
  memory, an I/O port; then waits, mouse moves and clicks, keys, done in the machine with nothing on the link in
  between, and reported afterwards. For what has to be quick or exactly timed (a game). See doc/TRIGGERS.md.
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
                               windows: USER lists them; a trigger watches them and tells unasked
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
  Windows 95 agrees and still shows a DOS box an imitation (every register reads FFh) while the port's interrupt
  goes to whichever VM is running, so the resident handler, run in the DOS box, waited on it for ever with
  interrupts off: the keyboard and the link were gone. The device therefore leaves the port's eight registers
  untrapped itself, in every VM and in each new one (`open_port`, `vm_ports`).
- **Windows' windows.** USER is asked what windows there are (`GetWindow` from the desktop's first child on,
  `GetWindowText`, `GetClassName`, `GetWindowRect` and so on), at the same moment a picture is taken: a program's
  own time. So the bridge can find a dialog by its title and a button by its text, and click the middle of the
  place USER gives for it, without reading a picture (`WIN_UI`; `windows()` and `controls()` in windows.py).
- **The trigger.** The bridge can leave a small table in the device: a few stages (a window with this in its
  title is there; it is gone; a control with this text is in the window found) and a time limit (`WIN_TRIG`;
  `wait_for()`). The device looks at Windows' windows itself: when a hook says a window was made, put in front
  or closed, and four times a second anyway. The hook is Windows' own kind (`SetWindowsHookEx`, the one told of
  every window), but its procedure is a callback into the device and its owner is USER's own module: there is
  no program or library of COMRADE's in Windows. It only sets a flag and passes the call on; the looking is done
  at the next moment a program may ask USER. The hook is there only while a trigger is armed.
- **The event.** When the trigger fires or its time is up, the machine speaks first. The device cannot send: the
  resident part has the link. So the device calls the resident part (a far call into V86 mode in the system VM,
  when that VM may be interrupted; `win_event_stub`, isr.asm), which takes its core lock if it is free, asks the
  device for the event and sends it as a frame with reqId 0. If the resident part is busy with a request just
  then, it returns at once and the device calls again 250 ms later. The bridge keeps such frames in a queue
  (`ConnectionManager.next_event`); `wait_for()` waits there, asks for the trigger's state only if nothing has
  come for a while, and lists the windows itself if the device has no triggers or lost this one.
- **HELLO** says how Windows stands: none, standard or enhanced, and the VMM's version once the device answers.

## The network inside Windows

COMRADE's own network link (a DOS packet driver and its own TCP/IP, `/listen` or `/connect`, README "Over Ethernet")
keeps working while Windows runs, with no handoff: the resident part goes on owning the card, and a request that comes
in over TCP is passed to the device exactly as one from the serial line is. The connection made in DOS stays up
through Windows' start and its exit (it is the same connection, not a redial).

- **Windows must leave the card alone.** Windows 3.1 has no driver of its own for it. Windows 95 with no network
  components installed never looks at a plain ISA (not Plug and Play) NE2000: nothing to set, and it stays that way
  from start to start (run over four starts). A Windows 95 that has the card installed (Control Panel, Network)
  drives it itself: COMRADE's network link is dead from Windows' start on, in MS-DOS mode afterwards too, until the
  PC is restarted; the serial line goes on. Its setup also takes the packet driver's line out of AUTOEXEC.BAT
  (`rem - By Windows 95 Network ...`), after which COMRADE used to refuse to load at all; with a serial line asked
  for too it now says so and goes resident on that alone. To give the card back to COMRADE: Control Panel, Network,
  select the adapter, Remove, OK, restart, and put the packet driver's line back. Run: it then stays that way over
  the next restarts. Not run: a Plug and Play or PCI card, which Windows 95 finds by itself at every start.
- **Windows itself has no network then.** For a Windows that needs the network, see the next section.
- **Speed.** The core now runs behind the card's own interrupt as well as from the timer (the packet driver names its
  vector, or the first frame shows which line it is), so a request is answered when it arrives, not at the next tick:
  200 requests take 0.2 s (11 s before), a 640x480 picture 0.21 s on Windows 95 in 86Box (1.34 s on its serial line).
- **Both links at once.** Each answer goes back on the link its request came in on; a trigger's event goes out on the
  link the trigger was set on.
- Run on Windows 3.1 (QEMU, NE2000 at 300h, IRQ 10, Crynwr's driver) and Windows 95 OSR2 (86Box, the same card), in a
  windowed and a full-screen DOS box too, listening and dialling out with a pairing line. Not on real hardware.

## The network left to Windows (`/win`)

The other way round: `COMRADE /listen 2001 /win`, or `COMRADE /connect HOST:PORT [/id CODE] /win` (with `/com1` too, or
not). The resident part does not touch the network card: no packet driver, none of its own TCP/IP. It keeps what was
asked for, and its device makes that connection **inside Windows 95, through Windows' own TCP/IP**, once Windows runs:
it listens on the port at Windows' address, or connects out (sending the same `SYSLOP <code> LINK comrade` line first
when there is a pairing code) and tries again when the connection is lost. The same frames go over it; when Windows
ends, so does the link. Which of the two ways a PC uses is what its command line says, never chosen by COMRADE itself.

- **Nothing reaches the PC before Windows is up with its TCP/IP** unless a serial line is asked for as well. With
  `/win` alone COMRADE loads with no link at all (that is what it is for: a PC with nothing to reach it by in DOS).
  With `/com1` the serial line works all along, each answer on the link its request came in on, a trigger's event on
  the link the trigger was set on.
- **How the device reaches TCP.** Windows Sockets, the 16-bit WINSOCK.DLL, called (on Windows 95) at "application time"
  through the system's service for calling a 16-bit library from a device (`_SHELL_CallDll` with an entry's address).
  The sockets never wait: the device looks at them from a time-out (every 20 ms while connected), and again at once
  while bytes are moving. Nothing is answered in the device itself: what came in is fetched by the resident part
  (called from an event, in V86 mode, as for a trigger's event), which answers it as a request from any link (passing
  it to the device first, as always), and hands back what is to go out. So every request works over it, DOS's too.
- **What had to be left alone** (each of these stopped or ended Windows when called from there, so none is used):
  nested execution for these calls (WINSOCK.DLL goes on into 32-bit code); `select`, `gethostbyname` and
  `WSAAsyncGetHostByName` (calls that wait, during which Windows Sockets lets other programs run); a datagram's
  `sendto` (it hung); `getsockopt` for `SO_ERROR` on a refused socket (Windows ended). A connection attempt therefore
  counts as failed after ten seconds without a peer, and a host name is looked up by the device itself: one question
  to the name server over TCP, the server being the one Windows was told (the registry's `MSTCP\NameServer`) or got
  from DHCP (option 6 in `DHCP\DhcpInfo0x\OptionInfo`). The HOSTS file is not read.
- **Windows 3.1** (enhanced mode) has no TCP/IP of its own, but any that was added and brings a `WINSOCK.DLL` serves:
  tried with plain Windows 3.1 and Trumpet Winsock 2.1F on a packet driver (with WINPKT). Windows 3.1 has neither
  "application time" nor the service that calls a library for a device, so the device borrows a program's own time, as
  it does for pictures and lists: a `WM_TIMER` message with a procedure's address is posted to a program, whose
  `DispatchMessage` calls it, and from inside that call `WINSOCK.DLL`'s entries are called by nested execution. Windows
  Sockets wants its calls from one and the same program, so it is always Program Manager (found by its window's class;
  the running program only if there is none); if that program ends, another is taken and the link starts over.
  - The link moves only while that program takes its messages; the serial line goes on regardless.
  - Leaving Windows with the link up. Trumpet's TCPMAN asks "Closing Trumpet Winsock may cause instability... Do you
    really want to do this?" when it is told to close while a program still has Windows Sockets open, and Windows
    does not end until someone answers. So the device lets go first: it keeps a hook on the messages sent to the
    program whose time it borrows (`WH_CALLWNDPROC`, that program only), and when that program is asked whether
    Windows may end (`WM_QUERYENDSESSION`: Program Manager is asked before TCPMAN, being where one leaves Windows)
    it closes its sockets, calls `WSACleanup` and frees the library there and then. TCPMAN then has nobody to ask
    about. If Windows is not left after all (another program said no: `WM_ENDSESSION` with 0) the link starts again
    three seconds later; if nothing more is heard, after a minute. Tried: File > Exit Windows 6 times, Alt+F4 5
    times, with a bridge connected: no question, the DOS prompt, the resident part answering on serial, and the link
    back after `win`; an exit cancelled at Notepad's "save changes?": listening again 4 s later.
  - Trumpet's TCP/IP is a program (TCPMAN). Its `WINSOCK.DLL` starts it by itself when the device loads the library, so
    it need not be in `load=`. Closed while the link is up (by hand, most likely), the link notices (error 10093) and
    leaves it alone for two minutes before it starts over, which brings TCPMAN back (tried: back after 121 s). There is
    no telling a person's closing it from its dying; a `stop` (WIN_NET) is how to keep it closed.
  - A peer's name is looked up at the name server in Trumpet's `TRUMPWSK.INI` beside its `WINSOCK.DLL` (`dns=`), or
    `SYSTEM.INI`'s `[DNS] DNSServers=` (where Microsoft's TCP/IP-32 for Windows for Workgroups is believed to keep it:
    not tried, there was no Workgroups to try it on).
  - No `WINSOCK.DLL` to be found: no box from Windows, a look every 30 s, the serial line as ever.
  - Lists and pictures on Windows 3.1 now borrow Program Manager's time too, not "whichever program is running":
    TCPMAN, which runs most of the time, faulted when a list was made in its time.
- **A Windows 95 with no TCP/IP installed** (no WINSOCK.DLL, or no socket to be had): nothing happens but a look every
  30 s; `COMRADE /S` says "Windows has no TCP/IP to use".
- **`COMRADE /S`** (also from a DOS box in Windows) says that the network is left to Windows, what was asked for, and
  how the device's link stands: waiting for a bridge, connected, trying, or why not. HELLO says so too (bridge:
  `network.in_windows`), with Windows' address once there is a connection.
- **Run** on Windows 95 OSR2 in 86Box (NE2000 installed in Windows, Microsoft TCP/IP, DHCP): listening (200 requests
  0.17 s, a 640x480 picture 0.18 s, a 20 KB file written and read back 0.15 s; the serial line beside it 1.5 s and
  1.4 s), connecting out through a stand-in gateway with a pairing code, by address and by name, the gateway going
  away and coming back (connected again within 10 s), Windows left for MS-DOS mode and entered again (the link back
  7 s after), windows, controls, triggers with their events on the right link, a script, keys in a DOS box with
  requests behind them, both links at once, `/win` with no serial line, 250 connect-and-close cycles. Not run: real
  hardware, a real gateway, a network with delay or loss, hours of use.
- **Known**: when a pairing code is refused the gateway's `ERROR:` line is not kept for `/S` (the packet-driver link
  keeps it); the device tries again after 30 s when it is hung up on within 10 s, else after 5 s.

## The link through Windows, begun later by a command

A COMRADE loaded without `/win` can be told to open the same link while Windows runs (request WIN_NET in
doc/PROTOCOL.md; the bridge's `windows_network` tool; doc/NETWORK.md has how the bridge takes the new route up). The
device does exactly what it does for `/win`, from the settings the request brings instead of the command line's. It
lasts until it is stopped or Windows ends: then the resident part's block holds what the command line said again (the
device keeps a copy and puts it back at System_Exit; the resident part clears a command's settings itself if Windows
went without that). A `/win` link can be stopped the same way ("stopped" until it is begun again or Windows starts
again). The resident part was not loaded with a parse buffer for such a link, so the device hands it whole frames
only (it does so for every link through Windows now) and they are parsed in what the serial link's buffer has free.

Tried on Windows 95 OSR2 and on Windows 3.1 with Trumpet Winsock, COMRADE loaded as `/COM1` alone: listen, connect
with a pairing line (by address and by name), stop, start again; 200 requests on it and on serial beside it; pictures,
a 20 KB file, lists, a trigger's event, keys in a DOS box with requests behind them; leaving Windows ends it and it is
not there after `win` (or after MS-DOS mode and `exit`). Refused, each with its reason: in DOS (no Windows), with a
packet driver's link (the card is COMRADE's), a second link while one is there, a stop with none. A Windows 3.1 with no
`WINSOCK.DLL`: begun, and its state says Windows has no TCP/IP to use.

## Finding things in memory

`mem_find` (the bridge's tool; `Windows.mem_find()`; `probe.py find`) has the device look through memory itself
(WIN_FIND, doc/PROTOCOL.md), so that megabytes of memory need not be read over the link to find one string.

- **What**: text (`ignore_case` for either case of its letters, `wide` for text held as 16-bit characters, as
  Windows 95's own programs hold some of theirs), bytes in hex with `??` for any byte and `?` for any half, or a
  regular expression over bytes: literals, `\xHH \n \r \t \0 \d \D \w \W \s \S`, `.` (any byte but a
  newline), `[sets]` with ranges and `^`, groups `( )` `(?: )`, `|`, and `? * + {m} {m,} {m,n}` (lazy with a `?`
  after) on single items and groups. Not there: `^ $ \b`, back-references, look-ahead and look-behind. The bridge
  turns the expression into a small program that the device runs with a fixed number of steps for each place, so no
  pattern can hold the machine up: a place that needs more counts as no match, and the answer says how many did.
- **Where**: any range of linear addresses, the whole 4 GB if none is named. Only memory that is there at that
  moment is looked through; what is not mapped is passed over a table at a time. Memory that Windows has paged out
  to disk is **not** searched (the device never touches a page that is not present, so it cannot fault or make
  Windows read the swap file).
- **Each page once**: Windows shows the same memory at several addresses (on 3.1 a program's text shows at its
  place in the first megabyte or the heap, and again twice further up). The device looks through each page of
  memory once, at the lowest address that shows it, so a string that is there once is found once.
  `Windows.mem_find(every_view=True)` (`probe.py find text,a`) gives every address instead. COMRADE's own memory
  (the device's buffers and the resident part, where the pattern itself and the link's packets are) is left out.
- **While it runs** Windows goes on: the search works in slices of at most 1 MB or 12 ms from a time-out. It holds
  up to 64 places at a time; the bridge fetches them and has it go on.
- **Whose a place is**: each place comes with the bytes around it, and for the first few the segment of the system
  VM's descriptor table that holds it and, when that is a segment of a 16-bit module (a program's code or its data
  segment with its local heap, a DLL's), the module's name. Memory a program got with GlobalAlloc has a segment but
  no module in this answer; a 32-bit program's memory has neither.
- **Windows 95**: the addresses `0x00400000`-`0x7FFFFFFF` belong to whichever 32-bit program is running at the
  instant a slice runs, and that changes while a search goes on. A find there is a lead, not a fact: it says the
  bytes were there in some program. `0x80000000`-`0xBFFFFFFF` (16-bit programs, system DLLs, mapped files),
  `0xC0000000` and up (the system) and the first megabyte are the same for every program and hold still. Searching
  one named 32-bit program's memory dependably is not there yet (the device would have to switch to that program's
  memory first).
- **Plain DOS, or a COMRADE without this**: the tool reads the first megabyte over the link and searches it on the
  bridge's side, by the same rules.

## Files inside Windows

FILE_READ and FILE_WRITE keep one file open between the chunks of a transfer (doc/PROTOCOL.md, "One file
kept open"), in the device as in the resident part.

- **Windows 3.1**: DOS is the file system, so the device calls it (INT 21h run in the VM the request came in
  on, as before), with the handle in the resident part's own table. If Windows ends with a file still open,
  the resident part closes that handle itself.
- **Windows 95**: the device uses Windows' own file service for ring 0 (`IFSMgr_Ring0_FileIO`: open or
  create, read, write, close, size) in place of INT 21h in the VM: no VM's registers to save and no switch
  into the VM and back for each call, long names as they are. That service may block, and a request arrives
  on an interrupt, in the middle of whatever the VM was doing (called from there it stopped Windows within a
  minute), so the device only notes the request and says "later"; the work is done at application time (the
  shell's `CallAtAppyTime`, as for the link through Windows' TCP/IP), and the resident part, called as for
  an event, fetches the answer and sends it. Meanwhile it keeps the request's frame where it came in, parses
  nothing more on that link, and answers `BUSY` to file requests on the other (the bridge tries those again).
  The way through ring 0 is taken for whole paths (`X:\...`) on C: and above, in plain ASCII; a path without
  a drive, a floppy, and a name with other characters go the INT 21h way as before, and so do FILE_HASH,
  FILE_ATTR and the directory list. If application time does not come (Windows itself is stuck), the request
  gets no answer until it does.
- A request that has to wait for DOS (the resident part asks the InDOS flag) no longer waits for DOS's idle
  call alone, which a VM of Windows may never make: it is run as soon as the resident part is called again
  and DOS is free.

Measured on the test machines (86Box Pentium, QEMU), 1 MB of random bytes, KB/s write / read:

| | before | file kept open | + larger chunks | + ring 0 (95) |
|---|---|---|---|---|
| Windows 95, link through Windows (`/win`) | 186 / 186 | 205 / 203 | 221 / 219 | 287 / 284 |
| Windows 3.1 + Trumpet, `/win` | 58 / 96 | | 75 / 177 | |
| Windows 95, serial 115200 (100 KB) | 9.8 / 9.9 | 10.1 / 10.1 | | 10.2 / 10.1 |

The serial line is the wire's speed (11.5 KB/s at most) before and after. With two links in use at once,
the serial one loses incoming bytes while Windows is busy with the other (a 1000-byte request of any kind:
7 of 60 went unanswered): the UART overruns; that is the link, not the files.

### Streams, and where the time went

A 4 KB FILE_READ on Windows 95's `/win` link took 10.9 ms (86Box Pentium), taken apart by timing requests
of different sizes:

| | ms |
|---|---|
| a request and its answer with nothing in them (PING): the bridge, the wire, Windows' turn for the device, Windows Sockets | 0.65 |
| the file call (ring 0, at application time) | 0.25 |
| the frame's CRC-16 on the machine, a bit at a time | about 2.5 |
| the same CRC in the bridge, a bit at a time in Python | about 2.7 |
| the 4 KB themselves through the machine: two copies, Windows Sockets, TCP/IP, the NE2000 | about 4.8 |

So the waiting for Windows was never the limit, nor Nagle (TCP_NODELAY is set on both ends): half of every
chunk was the two CRC loops. They are now a byte at a time on the machine (no table: the shifts of the
polynomial) and C's in the bridge, which alone took that chunk from 10.9 to 5.7 ms and a 3.5 KB write from
8.8 to 3.2 ms, on every link and system.

A stream (doc/PROTOCOL.md, "Streams") then takes away the request and the answer for each piece. The
resident part makes the pieces itself: whenever it is called, DOS can be called and the link has room, it
runs a FILE_READ of its own making through the same path a chunk takes (the device's, and ring 0 on
Windows 95), and the answer goes out under the stream's request number. On the `/win` link the device
calls the resident part for more whenever its send buffer (26 KB) has room for two pieces, and says how
much room there is with every frame it takes. A written stream is FILE_WRITE frames sent without waiting,
two in flight on a network link.

Found on the way, in the device: the resident part could fetch frames out of the receive buffer while
Windows Sockets was inside `recv()` with the place after them as its buffer (it lets events through while
it works); what `recv()` brought then lay where the end had been, the next frame had a hole, failed its
CRC and was never answered. It needed frames arriving without a pause to show (the second megabyte of a
written stream, every time). What `recv()` brings is now moved to where the end is.

Measured (1 MB of random bytes, three runs, the median; KB/s write / read; every file compared byte for
byte and by the machine's CRC-32):

| system and link | chunks, before | chunks, now | stream |
|---|---|---|---|
| Windows 95, through Windows (`/win`), 86Box | 287 / 284 | 1013 / 676 | 1134 / 1073 |
| the same, 10 MB (one run) | | 944 / 692 | 1069 / 1076 |
| Windows 3.1 + Trumpet, `/win`, QEMU | 75 / 177 | 163 / 480 | 157 / 595 |
| Windows 3.1, packet driver (the resident part's TCP), QEMU | 97 / 64 | 136 / 205 | 165 / 211 |
| DOS, packet driver, QEMU | 204 / 157 | 206 / 270 | 202 / 345 |
| Windows 95, serial 115200 (100 KB) | 10.2 / 10.1 | 10.6 / 10.4 | 10.6 / 11.1 |
| DOS, serial (100 KB; QEMU, held to 115200 by a relay) | 9.9 / 11.0 | 11.0 / 11.1 | 11.0 / 11.1 |
| Windows 3.1, serial (the same way) | 10.9 / 10.8 | 5.4 / 11.1 | 5.4 / 11.1 |

("Before" is the build this began from, as measured then. The chunks' gain is the CRC. Windows 3.1's serial
write under QEMU swings between boots with that emulator's receive side - 3.3, 8.6 and 10.9 were measured
on one build before; on the boot measured here this build gave 5.5 and the build before it 5.1, and chunk
and stream were the same.)

The serial line is the wire, before and after: a stream saves the requests, a few percent of a read. A
written stream there is one piece at a time, which is a chunked write.

With 20 ms put into the link each way (a relay in front of it: `filebench.py ... delay=20`), Windows 95,
`/win`, 1 MB:

| | chunks | stream |
|---|---|---|
| 20 ms each way | 80 / 90 | 394 / 1034 |
| 50 ms each way | 32 / 36 | 172 / 961 |

(DOS on the resident part's own TCP, 300 KB, 20 ms each way: chunks 22 / 23, stream 41 / 327.)

What it costs: the resident part is 52,624 bytes with the serial link alone (49,712 before) and 77,664
with a packet driver's link as well (74,720); COMRADE.EXE is 161,505 bytes (158,140).

That is the case streams are for: with chunks the round trip is the speed (4 KB per 40 ms), a read stream
does not notice it, and a written one has its window's worth of pieces in flight per round trip: six on
Windows 95, where the device asks for a 32 KB receive buffer for the connection (with Windows 95's own 8 KB,
four pieces in flight stalled the link, and two gave 148 KB/s at 20 ms); two on Windows 3.1 and on the
resident part's own TCP.

## Not done yet

- **Running it**: see "Where this stands" above. Windows 95 and real hardware come before this is merged.
- **Handing a link over while it is in use**, on a command: the device taking the serial port for itself, or a
  network link changing hands between the resident part's packet driver and Windows' TCP/IP without a restart.
  Nothing switches by itself, by design: the command line says who has the network (`/win` or not).
- **A DOS box that fills the screen in a mode of its card's own** (SVGA games) can't be read; text and the
  standard VGA modes can.
- **`window_wait`'s trigger on more than windows**: the text of a field changing. It is one at a time; a window
  is matched by its title and class only, and the hook's own quick match only when the title is the one the window
  was made with. (Pixels, memory, ports, eight at once and acting by themselves: the triggers of doc/TRIGGERS.md.)
- **The serial link while another link is busy** (Windows 95, measured on 86Box at 115200): the serial port's
  interrupt is answered by the resident part in V86 mode, and Windows holds that off while it works in ring 0.
  With the `/win` link carrying a file transfer at the same time, the UART's 16-byte FIFO overran now and then
  (14 overruns, 11 requests of 1000 bytes unanswered out of 180; 5 of 180 with the build before the faster
  transfers, 4 of 180 with this one held to 1 KB chunks). Serial by itself loses nothing: its bytes only come
  while COMRADE waits for them. The cure is the device taking the port's interrupt in ring 0 and filling the
  resident part's ring from there; not built. Until then a request lost that way times out at the bridge.
  The loss grows with what the network carries: with transfers four times as fast it was 17 of 180 under
  chunks and 67 of 180 under a stream. So the resident part now **holds the link through Windows back while
  the serial line is in use** (heard from within the last second, or for ten seconds after the UART reported
  an overrun): one fetch of what came in, and one piece of a stream, a timer tick - about 70 KB/s in place
  of 1 MB/s. Held back, none of 180 serial requests was lost under chunks; under a stream none while the
  serial line was in steady use. What stays: a serial request of more than 16 bytes that arrives cold, in
  the middle of a transfer at full speed, can still be damaged (about one in three under a stream); the
  ten seconds are there so that it gets through when it is sent again. A bridge that keeps both routes to
  one machine PINGs the idle serial one every 15 s, which is eight bytes and holds the network back for a
  second each time.
- **Trumpet Winsock and a link dropped in the middle of a transfer** (Windows 3.1, `/win`): when the other side
  closes the connection while file data is moving (the bridge restarted, say), Trumpet's TCPMAN stops with
  "Runtime error 202" and the link does not come back until Trumpet is started again. Chunks or a stream, this
  build or the one before it (a 600 KB transfer cut off half a second in: gone after the first to the fourth
  cut, every time it was tried). A link dropped while nothing moves is taken up again as before. Not looked
  into further; Windows 95's own TCP/IP and the resident part's TCP take the same cuts without harm.
- **Triggers under plain DOS**, in the resident part: thought through in doc/TRIGGERS.md, not built.
- **OS/2**: no.

### A field's own text

In the list of a window's controls, a control with no caption whose class is Edit, ComboBox, RichEdit or ListBox is
asked itself (SendMessage: WM_GETTEXT; a list box's chosen line with LB_GETCURSEL and LB_GETTEXT), since
GetWindowText gives nothing for a field in another program on Windows 95. Seen on Windows 95 (Notepad's Open
dialog: `hello.txt`, `Text Documents`; the Run box; Display Properties' lists: `(None)`; Network's logon box) and on
Windows 3.1 (the Run box and the Open dialog's File Name). This waits for the program that owns the control: a
program that has hung holds the device's Windows calls until it answers. So it is done only for a list of controls
that was asked for, never for a trigger and never in the hook, and `controls(hwnd, fields=False)` (what 2) asks
nothing. Not tried: a hung program, a list box that keeps numbers and not texts (its line is dropped unless it
reads as text), the four-part address field of TCP/IP Properties (the rig has no network card).
