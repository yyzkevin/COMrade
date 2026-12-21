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

## 5. Syslop side (done or simple once the above lands)
Done already in Syslop:
- The gateway: `SYSLOP <code> LINK <via>` relays the stream into the session's retro-relay, so the PC is COMrade
  machine `retro` there; `SYSLOP <code> PUT NAME` uploads a file; HTTP port 8023 `GET /<code>/<NAME>` downloads
  from the sandbox's ~/work/dos (mTCP's HTGET can fetch COMRADE.EXE that way, so a PC with only a network card
  needs no cable at all).
- The page's retro PC box shows the code and the commands; `netlink` in the sandbox prints them.
To do there after this branch merges: show `COMRADE /connect <gateway>:2323 /ID <code>` in the box and in netlink;
put COMRADE.EXE in ~/work/dos for HTGET; rebuild the sandbox images; and, after step 4, let retro-relay take a second
route for the same machine (today one link at a time: a network link is refused while Web Serial is connected).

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

## Notes
- Plain TCP, no TLS (DOS can't): users are told; the pairing code is the only key, and it dies with the session.
- COMRADE and mTCP programs can't share the packet driver's IP and ARP types at once: unload COMRADE (or use its
  link) before running mTCP tools, or say so in the error when access_type is refused.
