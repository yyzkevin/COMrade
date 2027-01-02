# COMRADE on the network: what's next

Status: plan. This branch (agent-tcp) already has the hard part: COMRADE's own TCP/IP stack on a packet driver
(ARP, IPv4, ICMP echo, DHCP, one TCP connection), `/listen PORT` and `/connect A.B.C.D:PORT` with redial, mTCP's
config file reused, serial and TCP at once with each reply on the link its request came in on, and the bridge's
`--listen`. QEMU e2e 22/22. This file is the work left to make it useful with Syslop, in order, with how to test each
step. Build with Open Watcom (build.sh); test in QEMU (tests/qemu) before real hardware.

## 1. The install-over-the-cable loader can't carry a 70 KB COMRADE.EXE (blocker for merging)
**Done.** The loader writes every 32 KB ("w"), reports a 32-bit length, counts blocks for the bar; DEBUG writes
parts joined with COPY /B. MS-DOS 6.22 in QEMU: the real 73 KB EXE installed by the loader in 13 s, CRC verified.

COMRADE.EXE is 70,824 bytes on this branch. The printable loader (comrade/printable.py, stage 2) collects the whole
payload in one segment, from BUF (1000h) to FE00h: `printable.MAX_PAYLOAD` is 60,928 bytes, and bootstrap refuses
anything bigger ("too big for the loader"). So after this branch merges, installing over `CTTY COM1` fails.

Fix: the loader writes as it goes.
- Phase 2: create the file at the first kept block (DOS 3Ch), and whenever the buffer passes a threshold (say
  32 KB), write what's kept (40h) and start the buffer again at BUF; at "." write the rest and close.
- A dropped block ("n", or a speed change mid-block) only ever drops the unkept tail, as now (bp marks the kept end).
- The existing-file check at the start (main has it: "+" sum and length after ACK, "k" keeps the file) reads the
  file in chunks too, and reports a 32-bit length (eight letters instead of four for the length, or a second
  field); bootstrap compares against `len(exe)` and `sum(exe) & 0xFFFF`.
- The progress line's percentage: `total` becomes 32-bit (divide the kept count by total/100, or count blocks).
- "?" if any write fails (disk full).
- `MAX_PAYLOAD` goes away (or becomes the free disk space, checked with DIR first).
- Tests: tests/x86mini.py runs the loader on a test 8086 (tests/test_bootstrap.py); give it a 70 KB payload and a
  file that's already there (same and different). x86mini knows open/read/create/write/close; it needs nothing new
  for chunked writes.

Also check the DEBUG method (`debug_script`, `_install_with_debug`): it sets BX=0 and CX=length and loads at
CS:100h, which can't hold more than ~64 KB. Over 64 KB it needs the bytes entered across segments (E with
explicit segment addresses, or two files joined with COPY /B) and BX:CX set for the write. Same for the COPY COM path
if it has a size limit.

## 2. Pairing with Syslop: `/ID`
**Done** as below (a close within 10 s of the line waits a minute). QEMU: wrong code redialled every 60 s; right
code through a gateway shim, e2e 22/22.

Syslop's gateway (syslop.ai, plain TCP port 2323) matches a connection to a user's session by a pairing code shown
on their page (six characters from ABCDEFGHJKLMNPQRSTUVWXYZ23456789; good only while that session runs). The first
line on the connection says who it is, then the rest is the COMRADE byte stream, exactly as on a serial line:

    SYSLOP <code> LINK comrade\r\n

- Add `/ID <code>` (with `/connect`): after every successful connect (including redials), send that line before
  anything else. Nothing else changes; without `/ID` nothing is sent (a local bridge with `--listen` doesn't want it).
- The gateway answers a wrong or expired code with one line, `ERROR: ...`, and closes. Treat a close right after the
  line like any lost connection (redial), but back off (say a minute) so a stale code doesn't hammer it.
- Test: the bridge's `--listen` with a small shim that expects and strips the line, or Syslop's gateway itself.

## 3. A host name for `/connect` (nice to have)
**Done.** The query is resent from the stack's poll (so it keeps trying after going resident); DHCP's option 6,
mTCP's NAMESERVER or `/dns`. The address is kept for redials (not re-resolved).

`/connect` takes a dotted address. Resolve `/connect syslop.ai:2323` at install time: one DNS query (UDP 53 to the
DNS server from DHCP or mTCP's NAMESERVER), A record only, in INIT_TEXT so the resident copy doesn't keep it.
Re-resolve on redial only if it's cheap; otherwise keep the address.

## 4. The bridge: one machine, two routes
**Done:** `listen:2001+serial:/dev/ttyUSB0@115200` (comrade/routes.py). A missed request goes again on serial at
once; two misses in a row skip the network for 30 s. Every request prefers the network while it's up. QEMU: cable
cut mid-read, finished over serial byte-exact.

COMRADE already answers on whichever link a request came in on. The bridge should use both for one machine:
- A machine spec with two endpoints (e.g. `serial:/dev/ttyUSB0@115200` plus `listen:2001`).
- Send on TCP while it's up; if a request gets no answer in its timeout twice, mark TCP down, resend on serial, and
  probe TCP again later (PING).
- Bulk tools (file read/write, screen captures, mem dumps, dir lists) prefer TCP; small ones take either.
- Link ownership (link_status / link_toggle) applies to the machine, not each route.
- Test: QEMU with COM1 on a socket and an NE2000 (`-netdev user,... -device ne2k_isa`), COMRADE `/com1 /connect`,
  drop the network mid-transfer and check it finishes over serial.

## 5. Syslop side
**Done in Syslop (deployed).** COMrade itself stays a standalone MCP server: nothing below needs COMrade to know
about Syslop. `/ID` is optional and the gateway line is just a first line on the connection, so any relay of the
user's own can do the same, and a bridge with `--listen` needs none of it.

- **The retro PC's box on the page** shows the session's pairing code and both ways in: the serial cable (Web
  Serial, the default) and the network: `COMRADE /connect syslop.ai:2323 /ID <code>` (with `/COMn` added for both),
  and `HTGET -o COMRADE.EXE http://syslop.ai/comrade.exe` to get the agent onto a PC with only a network card.
- **http://syslop.ai/comrade.exe**, plain HTTP on port 80 (DOS has no TLS) as well as HTTPS: Syslop serves
  `dist/COMRADE.EXE` from this repository, from the branch set in its admin Settings (main by default; set it to
  agent-tcp to test this branch before it merges). Checked again every 10 minutes. Keep `dist/COMRADE.EXE` a clean
  build of the branch's source: whatever is there is what users download.
- **Both routes for one machine.** The gateway no longer turns a network link away while the page's Web Serial is
  up. Each route has its own relay in the sandbox (Web Serial on port 47802, the network on 47803), and the sandbox's
  bridge gets machine `retro=tcp:127.0.0.1:47803+rfc2217:127.0.0.1:47802` when it has routes.py (DualLink: the network
  first). Either route can be down at the start; DualLink picks up whichever is there.
- **Health checks on both links at once.** While no tool holds a route, its relay checks COMRADE itself every 15 s
  (PING, then a screen read; every second or two with the tile's Live view on). With both routes linked, the PC can
  get those on the serial link and the network link at the same moment. COMRADE should answer both (each on its
  own link); worth a test with both links busy, e.g. a big file_read on TCP while the serial link PINGs.
- **Stepping up from the cable** (Syslop's retro-network skill): with COMRADE answering on the cable, a co-sysop
  loads the packet driver, then runs, through COMRADE itself (`comrade_run_command`):
  `COMRADE /R /COM1 /B <the cable's speed> /connect syslop.ai:2323 /ID <code>`, expects the answer may not come back
  (the serial link restarts while COMRADE replaces itself), waits ~20 s and checks both routes. If neither answers
  within a minute it asks the user to type the line.

### Checking the pairing from DOS
`COMRADE /S` asks the resident copy: address, bridge and connected or not, and for `/ID` whether the gateway
accepted the code (still linked 5 s after the pairing line), refused it (hung up within 10 s, or sent `ERROR: ...`,
which is shown), or hasn't answered yet; it waits up to 20 s for a verdict. The installer can't wait for it itself:
TCP starts only as COMRADE goes resident. The state is in the TSR control block (version 3, `nstat`).

### Answers (COMrade, after the asks below)
1. **`COMRADE /R` through `run_command` over the serial link works.** The resident copy runs the command, unloads
   itself and the new copy goes resident; the serial link doesn't drop for long enough to matter. `run_command`
   returns in 2-5 s with the new copy's lines ("waiting for DHCP... address ... Connecting to ...") and
   `agent_restarted: true` (it notices the new copy's HELLO, reads its output from the start, and waits out a read
   lost while it loads). Serial comes back at the `/B` given; the network route connects within a second or two.
   Tested in QEMU (`/R /com1 /B 115200` and `/R /com1 /B 115200 /connect ...`) and on the PC110
   (`C:\CLAUDE\COMRADE /R /COM1 /B 115200 /connect 192.168.86.159:2001`: 5 s, both routes up 1 s later). No new tool
   needed.
2. **HELLO says what the copy has** (doc/PROTOCOL.md): `hello["network"]` = `{built_in, on, address, connected,
   peer, port, paired}` and `hello["serial"]`; an agent from before this has no `"network"` key. It's in every HELLO,
   on either link, so `status` shows it.
3. **Both links busy at once:** QEMU, three 60 KB reads over TCP while the serial link PINGs every 100 ms: all
   byte-exact, 68 PINGs answered, the slowest 56 ms. The real gateway is still untested (needs a live code).

### Asked of COMrade (for Syslop, in order)
1. **`COMRADE /R` run through COMRADE's own run_command, over the serial link.** Does it work at all (the resident
   copy is the one running the command), and what does the bridge see: the command's answer, a timeout, the link
   dropping and HELLO again? Does the serial link come back at `/B` given, and the network link come up? Test in QEMU
   (COM1 on a socket + NE2000, `/com1` only at first, then `/R /com1 /connect`) and on the PC110. If it can't be made
   clean, a better shape would be one tool, e.g. `comrade_net_up(machine, connect=..., id=..., ip=...)`, or an op
   that loads the network side into the running copy, so the serial link never drops.
2. **Telling a network build from an older one** without running it: HELLO (or `COMRADE /?`) saying whether the
   network code is in this build, and, when it's up, the link's state (address, connected to what). Syslop's skill
   now checks `COMRADE /?` for `/connect`.
3. **A test against the real gateway** (step "Not tested yet" below). It needs TCP 2323 (and 8023 for the file lane)
   open on Syslop's host. Get a code by starting a session on syslop.ai and opening "Your retro PC"; then
   `COMRADE /connect syslop.ai:2323 /ID <code>`: the box turns into "Network · comrade" with the PC's screen. Also try
   `/com1` with Web Serial connected on the page (both routes; the box shows "+ Network"), a wrong code (one
   `ERROR: unknown or expired code` line, then a close), and ending the session while linked (the gateway closes the
   link; COMRADE should back off as for a wrong code, since the code no longer works).

## Where this branch stands (for checking it, and for the Syslop side)
Built and pushed: `dist/COMRADE.EXE` is the clean build of the last source commit.

What the agent does with `/ID`, exactly:
- `COMRADE /connect syslop.ai:2323 /ID K7P2QX` (add `/com1` to keep the serial link too; `/dns A.B.C.D` if DHCP gives
  no name server). The code is upper-cased; letters and digits, up to 11.
- On every TCP connection that comes up (the first and every redial) it sends `SYSLOP K7P2QX LINK comrade\r\n`, then
  the ordinary COMrade byte stream, the same as on a serial line. Nothing else is sent before that line.
- If the gateway closes within 10 s of it (wrong or expired code, "ERROR: ..." line or not), the next dial is a
  minute later. Any other drop: redial after 1 s, doubling to 30 s.
- The host name is looked up once (A record; CNAMEs followed in the same answer) and kept for redials.

Tested:
- QEMU, MS-DOS 6.22 + NE2000 + Crynwr driver: e2e 22/22 over `/listen`, `/connect`, serial, serial+TCP; `/connect
  bridge.test:2323 /id abc234` through a local name server and a stand-in gateway that checks the line and splices
  to the bridge: 22/22; a wrong code redialled at 60 s intervals; the loader installing the 73 KB EXE over CTTY (13 s),
  DEBUG installing 70 KB in two parts (~20 min); the network cut mid-read, finished over serial.
- IBM PC110 (real hardware): CTTY install of the 73 KB EXE at 115200 in 24 s, CRC verified; checks 7/7 over serial
  and 7/7 over TCP (`/com1 /connect`, DHCP, packet driver from mTCP's config; Accton EN2216 card, PCMPD.COM); TCP
  blocked mid-read on two routes: finished over serial byte-exact, back on TCP after.
- Python unit tests 126/126.

Not tested yet:
- `/ID` against the real gateway at syslop.ai:2323 (needs a live pairing code), and the Syslop-side items in step 5.

Found on the PC110: the gateway there (192.168.1.1, MAC 02:12:34:56:78:9A, the Pico card's network bridge) answers
ARP with the target IP byte-swapped (`64 01 a8 c0` for 192.168.1.100). COMRADE now takes the reply it asked for
regardless; mTCP never checked that field. Worth fixing in the Pico firmware.

## The network inside Windows, without a packet driver (`/win`)

(Windows 95, and Windows 3.1 with a `WINSOCK.DLL` such as Trumpet Winsock's: doc/WINDOWS.md has how each is reached.)

`COMRADE /connect syslop.ai:2323 /ID K7P2QX /win` (or `/listen PORT /win`): nothing is done in DOS; COMRADE's device
makes the connection through Windows' own TCP/IP when Windows 95 runs, sends the same pairing line on every
connection that comes up, and carries the same byte stream. For a PC whose network card Windows drives. Details,
limits and what was run: doc/WINDOWS.md, "The network left to Windows".

### The same, begun later by a command

A COMRADE loaded without `/win` (serial alone, say) can be told while Windows runs to open that link: request
WIN_NET (doc/PROTOCOL.md), the bridge's `windows_network` tool, `tests/win/probe.py ... net listen 2001` or
`net connect HOST:PORT id=CODE`, `net stop`, `net status`. Rules, as Kevin set them: nothing switches by itself; the
link lasts until it is stopped or Windows ends, and then the command line holds again; the serial line stays up
beside it; a COMRADE that has the network card itself (a packet driver's link) refuses, since Windows cannot have the
card as well.

How the bridge picks the new route up. A machine is given both endpoints joined with `+` (comrade/routes.py: requests
go over the network while it answers, and fall back to the serial line):

- COMRADE told to connect out (`windows_network connect`, host = the bridge's address, port 2001): the machine is
  `serial:/dev/ttyUSB0@115200+listen:2001`. The listening route is simply not there until the command is given, and
  the serial line carries everything until then, the command itself included.
- COMRADE told to listen (`windows_network listen`, port 2001): the answer names the PC's address in Windows once a
  connection has shown it (ask Windows, or `status`, for it before that); the machine is
  `serial:/dev/ttyUSB0@115200+tcp:ADDRESS:2001`, added with `machine_add` (or given from the start, if the address
  is known: the route stays down until the PC listens).
- Through Syslop's gateway: `windows_network connect` with host `syslop.ai`, port 2323 and the session's pairing
  code; the gateway hands the connection to the session as it does for `/connect ... /id`.

The resident part has no parse buffer for a link it was not loaded for, so the device hands it whole frames only and
they are parsed in what the serial link's buffer has free at that moment: the resident part is no bigger for this.

## File transfers on a network link: streams

Chunks stop the wire for a round trip at every piece, so on a link with delay - a PC that dials the gateway
across the internet - the round trip sets the speed, not the machine: 1 KB (our own TCP) or 4 KB (`/win`) per
round trip. A stream (doc/PROTOCOL.md, "Streams"; the bridge's `transfer="auto"`) sends a file without a
request for each piece, and takes one with two pieces in flight. What it did on the test machines, and with
20 ms of delay put in each way, is in doc/WINDOWS.md ("Streams, and where the time went").

Limits that remain on the resident part's own TCP (a packet driver's link): a piece is 1024 bytes, the
segments 536, and the receive window is what the 3 KB receive ring holds, so a written stream cannot have
more than about 1.8 KB on its way whatever the delay; a read stream is held by the 5 KB send ring and the
other side's acknowledgements. More needs bigger rings, which is resident memory.

## Notes
- Plain TCP, no TLS (DOS can't): users are told; the pairing code is the only key, and it dies with the session.
- COMRADE and mTCP programs can't share the packet driver's IP and ARP types at once: unload COMRADE (or use its
  link) before running mTCP tools, or say so in the error when access_type is refused.
