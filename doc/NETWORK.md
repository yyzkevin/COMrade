# COMrade over the network (design)

Status: design. The serial link stays the reference; this adds a network link next to it.

## Why not mTCP inside COMRADE.EXE
STATUS.md explains it: a DOS TCP/IP stack is cooperative and has to be driven constantly. From a TSR that means a
timer pump (crashes while DOS is busy) or an idle pump (never runs under a busy program). The serial link works
because the UART is interrupt-driven and byte-oriented. The network link has to keep that property.

## The idea: the packet driver's receive upcall is our "UART interrupt"
A packet driver calls the TSR's receiver (a far call, interrupts off, on the driver's stack) twice per frame: once to
ask for a buffer (AX=0) and once when it's filled (AX=1). That is interrupt context, exactly like the UART ISR:
- Upcall 0: hand back one of a few fixed frame buffers (no allocation; refuse with ES:DI=0 when full).
- Upcall 1: mark the buffer full and return. The parse runs where frames are parsed today (the private-stack worker),
  never inside the upcall.
- Sending: `send_pkt` (AH=4) from the worker, never from inside the upcall (packet drivers aren't re-entrant).
- No IP stack: our own frames inside UDP/IPv4 over Ethernet, built from a template (MAC, IP, UDP header filled once).
  ARP: answer requests for our IP; resolve the gateway's MAC (the default router) once at start and on failure.

## UDP, not TCP
- The gateway is on the internet; the PC is behind a home router. The PC sends first, so NAT opens the way back;
  a keepalive every ~20 s keeps it open.
- COMrade's frames already have sequence numbers, checksums and acknowledgements on the serial line (the window).
  Carried in UDP datagrams (one or more frames each), the same resend logic covers loss and reordering. A full TCP
  (segmentation, congestion control, retransmit timers in a TSR) isn't needed for one peer.
- MTU: datagrams of at most ~1400 bytes; screen captures and file blocks already come in chunks.

## Pairing
`COMRADE /NET <host>[:port] /ID <code>` (with or without `/COMn`):
1. Finds the packet driver (INT 60h-80h, "PKT DRVR"), gets its MAC, and its IP from mTCP's config (MTCPCFG:
   IPADDR, NETMASK, GATEWAY, or the address DHCP left there) or `/IP a.b.c.d /GW e.f.g.h`.
2. Sends HELLO with the pairing code to the gateway (Syslop: the same code as the raw TCP link, a UDP port next to
   it), repeats until answered.
3. The gateway answers with a session token (random, per link) that every later datagram carries; datagrams with a
   wrong token are dropped. The code is only good for the session it belongs to.

## Serial and network together
- One COMrade, two links. The bridge (comrade/connection.py) sees one machine with two paths.
- Requests go over the network when it's up; acknowledgements come back the way the request went.
- If the network stops answering (no ack within the window's timeout, twice), the bridge resends on serial and
  marks the network down; HELLO probes bring it back.
- Bulk (file reads/writes, screen grabs, memory dumps) prefers the network; small requests can use either.
- On a PC with only the network link, it's the same minus the fallback.

## Gateway side (Syslop)
- A UDP listener beside the raw TCP one (web/src/netlink.js): code -> session, token -> link.
- It speaks to the session's retro-relay with a new frame type ("network datagram") so the relay's COMrade
  connection can use both paths, or, simpler first step, as a second TCP-like byte stream for a network-only PC.

## Order of work
1. Network-only link, no serial (the simpler case), proven in QEMU with an NE2000 and a packet driver
   (`-netdev user -device ne2k_isa`), then on real hardware.
2. Serial and network together with fallback.
3. Bulk over the network by default.

## Risks to check early
- Packet drivers that enable interrupts inside the upcall, or call it with little stack: copy only, switch stacks
  in the worker.
- Drivers that need the receiver registered per packet type: register IPv4 (0800h) and ARP (0806h).
- DOS programs that use the same packet driver at the same time (mTCP's own tools): a packet driver serves one
  owner per type; COMrade must release its handles before the user runs mTCP programs (or the fast lane uses
  COMrade's link instead of mTCP).
