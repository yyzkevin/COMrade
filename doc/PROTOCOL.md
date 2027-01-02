# COMrade wire protocol

The single human-readable spec for the binary protocol spoken over the serial
line between the DOS resident agent (`COMRADE.EXE`) and the Python bridge
(`comrade`). The codecs that must match this doc:

- **DOS side:** `src/proto.h` (opcodes/constants) + the emit/parse code in
  `src/resident.cpp`, `src/fileops.cpp`, `src/dirlist.cpp`, `src/capture.cpp`,
  `src/lzss.cpp`.
- **Windows NT side:** `src/nt/core.c`, with the same `src/proto.h` (doc/NT.md).
- **Host side:** `comrade/protocol.py` (the full codec; also used by the test
  double `tests/mock_dos.py`).

All multi-byte integers are **little-endian** (x86-native, no byteswap).
Strings are a `u16` length prefix followed by raw **CP437** bytes (DOS text is
CP437, not UTF-8).

## Transport & framing

The link is a **byte stream**: a serial line (a 16550-family UART on
hardware; a TCP socket standing in for the COM port under QEMU), or a TCP
connection from the agent's own TCP/IP stack over a packet driver
(`/listen PORT` or `/connect A.B.C.D:PORT`). The frames are the same on
both, CRC and retries included. Over serial, and for `/listen`, the bridge
opens the stream; for `/connect` the agent dials the bridge (`--listen`).
On a new TCP connection the agent drops any half-received frame.

Each frame on the wire:

```
  +------+--------+----------+--------+-----------+----------+
  | 0xAB | type:1 | reqId:2  | len:2  | payload   | crc16:2  |
  | SYNC |        | (LE)     | (LE)   | (len B)   | (LE)     |
  +------+--------+----------+--------+-----------+----------+
```

- `SYNC` = `0xAB` marks a CRC-16 frame; the de-framer hunts for it and resyncs
  past line noise. (`0xAA` marks a legacy frame with a 1-byte additive-checksum
  trailer; the host de-framer accepts **both** and auto-detects which the box
  speaks, so a CRC-era agent and a legacy one are both supported on one bridge.)
- `crc16` = CRC-16-CCITT (poly `0x1021`, init `0xFFFF`, no reflection / final
  XOR) over the **inner** bytes `type, reqId, len, payload` (everything between
  SYNC and the trailer), little-endian. A bad CRC is dropped and the de-framer
  resyncs. CRC-16 replaced the old 8-bit additive sum, which was blind to byte
  transpositions and ~1/256 of random corruption — letting real-link errors pass
  as silently-wrong data (notably file_read losing its last byte).
- The agent drops a partial frame when the next byte comes after more than 5 s
  of silence, so a request cut off by a lost link doesn't swallow the next one.
- `reqId` correlates a reply to its request. `reqId == 0` marks an **unsolicited
  DOS→host event**: `HELLO`, and `WIN_EVENT` (0xAF), which COMRADE's device in Windows sends when a
  trigger set in it fires (see *Windows*).
- **Reply opcode = request opcode `| 0x80`.**
- A reply may also set bit **`0x40` (COMP_FLAG)** to mark a compressed payload
  (see *Compression*). The host clears `0x40` before dispatching.

The agent never emits a payload larger than its output buffer (~4300 bytes); the
host de-framer (`MAX_PAYLOAD`) accepts up to 65535. File/console transfers are
chunked to `chunk_max` (HELLO-negotiated, default 1024) so each op fits one
frame and one brief DOS-safe window.

## Opcodes

| Code | Name | Dir | Reply |
|------|------|-----|-------|
| 0x01 | PING        | host→DOS | HELLO |
| 0x02 | SCREEN_GET  | host→DOS | SCREEN_DATA |
| 0x03 | KEYS_SEND   | host→DOS | KEYS_ACK |
| 0x04 | FILE_READ   | host→DOS | FILE_DATA |
| 0x05 | FILE_WRITE  | host→DOS | FILE_WROK |
| 0x06 | DIR_LIST    | host→DOS | DIR_DATA |
| 0x07 | FILE_ATTR   | host→DOS | FILE_ATTR_OK |
| 0x08 | MEM_READ    | host→DOS | MEM_DATA |
| 0x09 | MEM_WRITE   | host→DOS | MEM_WROK |
| 0x0A | CONSOLE_GET | host→DOS | CONSOLE_DATA |
| 0x0B | IO_IN       | host→DOS | IO_DATA |
| 0x0C | IO_OUT      | host→DOS | IO_OK |
| 0x0D | KEYS_RAW    | host→DOS | KEYS_RAW_OK |
| 0x0E | REBOOT      | host→DOS | *(none — the box warm-boots; no reply)* |
| 0x10 | FILE_HASH   | host→DOS | FILE_HASH_OK |
| 0x11 | STREAM      | host→DOS | a file without a request for each piece: see *Streams* |
| 0x20 | WIN_INFO    | host→DOS | WIN_INFO_OK (0x20-0x25: answered by COMRADE's device in Windows, see below) |
| 0x21 | WIN_KEYS    | host→DOS | WIN_KEYS_OK |
| 0x22 | WIN_VGA     | host→DOS | WIN_VGA_OK |
| 0x23 | WIN_DAC     | host→DOS | WIN_DAC_OK |
| 0x24 | WIN_VMEM    | host→DOS | WIN_VMEM_OK |
| 0x25 | WIN_MOUSE   | host→DOS | WIN_MOUSE_OK |
| 0x26 | WIN_GRAB    | host→DOS | WIN_GRAB_OK |
| 0x27 | WIN_PEEK    | host→DOS | WIN_PEEK_OK |
| 0x28 | WIN_POKE    | host→DOS | WIN_POKE_OK |
| 0x29 | WIN_UI      | host→DOS | WIN_UI_OK |
| 0x2A | WIN_TRIG    | host→DOS | WIN_TRIG_OK |
| 0x2C | WIN_NET     | host→DOS | WIN_NET_OK (0xAC) |
| 0x2D | WIN_FIND    | host→DOS | WIN_FIND_OK (0xAD) |
| 0x30 | WIN_WATCH   | host→DOS | WIN_WATCH_OK (0xB0) |
| 0x31 | NT_INFO     | host→NT  | NT_INFO_OK (0xB1): Windows NT's kernel driver, see "Windows NT's kernel driver" |
| 0x32 | NT_MODS     | host→NT  | NT_MODS_OK (0xB2) |
| 0x33 | NT_REG      | host→NT  | NT_REG_OK (0xB3) |
| 0x34 | NT_HOLD     | host→NT  | NT_HOLD_OK (0xB4) |
| 0x2E | (WIN_LINK) | agent↔device, never on the wire (answered with an error if it comes in on a link) | |
| 0x2F | (WIN_EVENT's fetch) | agent→device, never on the wire | |
| 0x80 | HELLO       | DOS→host | (reply to PING; also unsolicited reqId 0 on connect) |
| 0x81 | PONG        | DOS→host | (reserved) |
| 0x82 | SCREEN_DATA | DOS→host | |
| 0x83 | KEYS_ACK    | DOS→host | |
| 0x84 | FILE_DATA   | DOS→host | |
| 0x85 | FILE_WROK   | DOS→host | |
| 0x86 | DIR_DATA    | DOS→host | |
| 0x87 | FILE_ATTR_OK| DOS→host | |
| 0x88 | MEM_DATA    | DOS→host | |
| 0x89 | MEM_WROK    | DOS→host | |
| 0x8A | CONSOLE_DATA| DOS→host | |
| 0x8B | IO_DATA     | DOS→host | |
| 0x8C | IO_OK       | DOS→host | |
| 0x8D | KEYS_RAW_OK | DOS→host | |
| 0x8F | ERROR       | DOS→host | (any request can fail with this) |
| 0x90 | FILE_HASH_OK| DOS→host | |
| 0x91 | STREAM_OK   | DOS→host | a written stream may begin |
| 0x92 | STREAM_END  | DOS→host | a stream is over (or was stopped) |
| 0xA0-0xAD, 0xB0 | WIN_*_OK | DOS→host | the request's opcode \| 0x80 |
| 0xAF | WIN_EVENT | DOS→host | unsolicited (reqId 0): the device has something to say |

## Status codes (in FILE_DATA / FILE_WROK / FILE_ATTR_OK / ERROR)

| Code | Name | Meaning |
|------|------|---------|
| 0 | OK | success |
| 1 | NOT_FOUND | file/path not found (DOS err 2/3) |
| 2 | ACCESS | access denied (DOS err 5) |
| 3 | EOF | at/after end of file |
| 4 | BAD_ARGS | malformed request / unknown opcode |
| 5 | BUSY | DOS not in a safe window for this op — **retry** (see *DOS-safe window*) |
| 6 | CANCELLED | a stream was stopped, or the piece belongs to no stream |
| 7 | SHORT | a stream's write took fewer bytes than it was given: the disk is full |
| 0xFF | OTHER | other DOS error |

## Payload layouts

Notation: `name:N` = N little-endian bytes; `str` = `u16 len` + CP437 bytes.

- **PING** → *(empty)*. Agent answers with **HELLO**.
- **HELLO** `ver:1 | cols:1 | rows:1 | chunk_max:2 | machine:str`. Sent
  unsolicited (reqId 0) on every connect, and as the reply to PING. `machine` is
  the build tag `COMRADE/<git-hash>[-dirty].<UTC>` (stamped by `build.sh`); the
  host's `check_update` extracts the same string from a `COMRADE.EXE` on disk to
  decide whether the running agent is up to date.
  After the Windows fields (below: `windows:1 | vmm:2`), agents that know it add `read_max:2 | write_max:2 |
  filecaps:1` (the bridge's `files`): the most bytes a FILE_READ may ask for and a FILE_WRITE may carry on
  this link, and bit 0 of `filecaps`: a file is kept open between chunks when asked ("One file kept open").
  And after those, agents that have streams: `streamcaps:1 | stream_frame:2 | stream_window:1` - bit 0 a file
  is sent as a stream, bit 1 taken as one; the most bytes a piece has on this link; how many written pieces
  may be unanswered at a time ("Streams"). An agent that ends before them has no streams, and the bridge
  moves files in chunks.
  (Not when `windows` is 3 or 4, Windows NT's agents: the byte there is the kernel driver's.)
  Newer agents add, after `machine`, `flags:1 | ip:4 | peer:4 | port:2` (older
  bridges stop reading at `machine`; an older agent ends there). flags: 1 the
  network code is in this build, 2 the network link is on, 4 the serial link is
  on, 8 TCP connected, 16 a pairing code (`/ID`) set, 32 the network link is
  not the agent's own but Windows' (`/win`: its device there keeps the
  connection through Windows' TCP/IP; `ip` is Windows' address then, known
  once there is a connection; the bridge's `network.in_windows`). `ip` is ours, `peer` the
  address `/connect` dials (0 while listening, or before a host name is looked
  up), `port` ours (`/listen`) or the peer's. The bridge shows them as
  `hello["network"]` and `hello["serial"]`.
- **SCREEN_GET** → *(empty)*.
- **SCREEN_DATA** `mode:1 | cols:1 | rows:1 | curCol:1 | curRow:1 | curVis:1 |
  cells[cols*rows × (char:1, attr:1)]` — a B800 snapshot of the live screen.
- **KEYS_SEND** `count:2 | count × (scancode:1, ascii:1)` — cooked keys into the
  BIOS type-ahead buffer (read by INT 16h / DOS input).
- **KEYS_ACK** `injected:2` — pairs accepted into the BIOS type-ahead path.
- **KEYS_RAW** `count:2 | count × scancode:1` — raw Set-1 make/break scancodes
  (0xE0 prefix for grey keys; break = make|0x80) fed to the 8042 controller via
  command 0xD2, so each raises a real INT 9 — reaches INT 9-hookers (games,
  full-screen apps) the BIOS buffer can't.
- **KEYS_RAW_OK** `injected:2` — scancode bytes written.
- **REBOOT** *(empty)* — warm-boots the box (BDA reset flag + 8042 `0xFE`). No
  reply (the machine resets); the bridge auto-reconnects when the agent reloads.
- **FILE_READ** `path:str | offset:4 | maxlen:2`.
- **FILE_DATA** `status:1 | total:4 | offset:4 | dlen:2 | data[dlen]` — `total`
  is the file size; `eof` when `offset+dlen >= total`.
- **FILE_WRITE** `path:str | flags:1 | offset:4 | dlen:2 | data[dlen]`. Flags:
  `WF_TRUNC 0x01` (create/truncate — set on the first chunk), `WF_APPEND 0x02`
  (append at EOF, offset ignored). Both clear ⇒ seek to `offset`.
- **FILE_WROK** `status:1 | written:4`.

  **One file kept open.** Without more, every chunk is an open, a seek, a read or write and a close on the
  machine. An agent whose HELLO says so (`files.keep_open`, below) keeps the file open between the chunks of
  one transfer when the bridge marks every chunk but the last: `WF_KEEP 0x04` in FILE_WRITE's flags, and for
  FILE_READ one more byte after `maxlen`, `RF_KEEP 0x01` (sent only when set: an older agent never sees it).
  The next chunk of the same file then costs one DOS call (a seek more if it is not where the last one
  ended). The agent closes the file: on a chunk without the flag; at the end of the file on a read; when a
  write fails or comes up short (disk full); before it answers any other request; when Windows starts; when
  the network link drops; and when no chunk has come for 2 s. So a write is closed, and on the disk, before
  the last chunk's FILE_WROK goes, and a transfer that stops half way leaves nothing open. The file is
  opened denying other programs nothing; if DOS will only open it the old way, it is not kept. The size a
  FILE_DATA reports is the one the file has at that chunk (asked again if the file grows under the read).
  Where it cannot close at once (DOS busy inside a program that makes no idle call, no request coming), the
  file stays open until the next request or idle call: the bridge's idle PING (15 s) is one.

  **Sizes.** `chunk_max` (1024) stays what it was, for every request. HELLO's `files` names what FILE_READ
  may ask for and FILE_WRITE may carry on the link the HELLO came over: 1024 on the serial line (the wire is
  what is slow there: 115200 baud is 11 KB/s whatever the chunk) and on the agent's own TCP (a packet
  driver's link: its 536-byte segments made larger requests slower, not faster); 4096 to read and 3584 to
  write on the link Windows' TCP/IP carries (`/win`). The bridge uses them per route. A FILE_READ may ask
  for up to 4096 on any link.

  **Streams.** Chunks cost a request and an answer for each piece: the wire stands still for a round trip
  every kilobyte or four, which is most of a transfer's time as soon as the link has some delay (a machine
  that dials a gateway across the internet). An agent whose HELLO says so (`files.stream_read`,
  `files.stream_write`) also moves a file as a stream, with the same frames and no new kind of data frame:

  - **STREAM** `0 | flags:1 | frame:2 | path len:2 | path | offset:4 | length:4` — *send the file*. `frame`:
    the most bytes a piece (0, or more than the link takes: the agent's own size for the link, HELLO's
    `files.stream_frame`); `length` FFFFFFFFh: to the end; `flags` bit 0 (`SF_CRC`): keep a CRC-32 of the
    bytes. There is no answer as such: **FILE_DATA** frames follow by themselves, under this request's
    number, each as a FILE_READ's answer is (`total`, `offset` and all, so a piece that went missing shows),
    and then one **STREAM_END** `status:1 | bytes:4 | crc32:4 | has crc:1`. A file that cannot be read gives
    one FILE_DATA with its status and a STREAM_END with the same. The agent sends the next piece whenever it
    comes by, DOS can be called and the link has room for it (the serial TX ring, its TCP's send ring, the
    device's buffer for Windows' TCP/IP): nothing is sent that the link cannot take. A path longer than 128
    bytes is refused (BAD_ARGS): the bridge reads that file in chunks. One read stream at a time; a new one
    on the same link takes the old one's place.
  - **STREAM** `1 | flags:1` — *a write begins*; answered **STREAM_OK** `status:1 | 1 | frame:2 | window:2`.
    Its pieces are plain **FILE_WRITE** frames with `WF_STREAM 0x08` and `WF_KEEP` in their flags (and
    `WF_TRUNC` on the first, or `WF_APPEND` on all), each with its own offset, sent **without waiting for the
    answers** - at most `window` of them unanswered at a time: that is the flow control. On a network link 2
    (one being written, one waiting behind it in TCP's window), or 6 on Windows 95's own TCP/IP, where the
    device asks for a 32 KB receive buffer (with the 8 KB it has by itself, four 3.5 KB pieces in flight
    stalled the link); on the serial line 1 (a piece arriving while the last is
    written to the disk overran the UART inside Windows 3.1), which makes a written stream there a chunked
    write under another name: the wire is the limit on that line either way. Each is answered with FILE_WROK as ever. Once a piece
    fails or comes up short, every later piece is answered `CANCELLED` and writes nothing, so what is on the
    disk is a clean prefix of what was sent.
  - **STREAM** `2` — *the write is over*: the file is closed first, then **STREAM_END** `status | bytes |
    crc32 | has crc` (the bytes written, the first failure's status, `SHORT` for a full disk). An OK here
    means the bytes are in a closed file on the machine's disk.
  - **STREAM** `3` — *stop*, either way: answered at once with STREAM_END `CANCELLED`, DOS free or not. A read
    stream sends nothing more (what already lies in the link's buffer still arrives: up to 8 KB on the serial
    line, under a second); a written one refuses the pieces still on their way. The file is closed at the
    agent's next chance. A stop frame waits behind a piece that is being written, for as long as that takes.

  Other requests are answered while a stream runs, between its pieces; a request that is not a file's closes
  the stream's file under it (as for chunks), which the next piece opens again. A link that drops ends its
  streams. The bridge (`file_read` / `file_write`, `transfer`): `auto` streams when the agent offers it and
  the transfer is more than two pieces long, and goes on in chunks - from the byte it had reached - when a
  stream breaks off (a piece out of place, nothing for the request's timeout); `stream` and `chunk` force
  one or the other. When nothing has come for 1.5 s it sends a PING: an agent that waits for DOS with an
  empty line does not come by unless a byte arrives. The bridge's idle PING keeps off a link with a stream
  on it.
- **DIR_LIST** `path:str | start:2` — wildcard path (e.g. `A:\*.*`); `start` is
  the continuation index (see below). An exact name is a stat.
- **DIR_DATA** `count:2 | more:1 | count × entry`, where
  `entry = attr:1 | wr_time:2 | wr_date:2 | size:4 | namelen:1 | name[namelen]`.
  `more=1` means the buffer filled — re-request with `start += count` until
  `more=0`. `wr_time`/`wr_date` are packed DOS fields (see below).
- **FILE_ATTR** `path:str | set:1 | attr:1` — `set=1` writes `attr` (masked to
  the settable bits), `set=0` just reads. Always replies with the resulting attr.
- **FILE_ATTR_OK** `status:1 | attr:1`.
- **FILE_HASH** `path:str` — compute a whole-file digest.
- **FILE_HASH_OK** `status:1 | length:4 | crc32:4` — CRC-32 (IEEE/zlib:
  reflected poly `0xEDB88320`, init/final `0xFFFFFFFF`) and byte length of the
  whole file. Used to verify a direct disk↔disk transfer end-to-end with retry
  (`file_read dest_path` / `file_write src_path`). The agent reads the file once
  in a DOS-safe window; a large file holds that window for the duration of the read.
- **MEM_READ** `addr:4 | len:2` — `addr` is a 20-bit linear address (0..0xFFFFF).
- **MEM_DATA** `status:1 | addr:4 | len:2 | data[len]`.
- **MEM_WRITE** `addr:4 | len:2 | data[len]`.
- **MEM_WROK** `status:1 | written:2`.
- **IO_IN** `port:2 | width:1` — `width` 1 (byte) or 2 (word); else `BAD_ARGS`.
- **IO_DATA** `status:1 | width:1 | value:4` (value uses the low `width` bytes).
- **IO_OUT** `port:2 | width:1 | value:4`.
- **IO_OK** `status:1`.
- **CONSOLE_GET** `sinceSeq:4 | maxLen:2` — `maxLen=0` is a cheap "where's the
  head?" query (returns 0 bytes).
- **CONSOLE_DATA** `baseSeq:4 | nextSeq:4 | overflow:1 | dlen:2 | data[dlen]`.
- **ERROR** `code:1 | msg:str`.

MEM_* and IO_* are pure CPU operations (real-mode far-pointer load/store, IN/OUT)
— no DOS calls, so the agent serves them immediately (no `BUSY`/safe-window).
Memory covers the real-mode space only (extended memory >1 MB is unreachable from
real mode). 32-bit port I/O is not supported (no use on a 16-bit ISA bus).

### DOS attribute byte

`RDONLY 0x01 · HIDDEN 0x02 · SYSTEM 0x04 · VOLID 0x08 · SUBDIR 0x10 · ARCH 0x20`.
`FILE_ATTR` set masks to the settable bits `RDONLY|HIDDEN|SYSTEM|ARCH` (0x27);
DOS owns the dir/volume bits. `DIR_LIST` includes hidden/system/subdir entries.

### DOS packed date/time (`wr_date` / `wr_time`)

`date`: bits 0-4 day(1-31), 5-8 month(1-12), 9-15 year-1980.
`time`: bits 0-4 seconds/2, 5-10 minutes, 11-15 hours.

## Windows (0x20-0x30, and the event 0xAF)

While Windows runs in 386 enhanced mode, the agent is the pipe: it passes requests down to COMRADE's device there
(doc/WINDOWS.md). The file, directory and memory requests above keep their form on the wire and are answered by
the device. The requests below are the device's own; it answers them with the request's opcode | 0x80 and a payload
that starts with a status byte. Without the device the agent answers `ERROR BAD_ARGS`. HELLO says whether it is there: after
`flags | ip | peer | port` come `windows:1` (0 none, 1 standard mode, 2 386 enhanced, 3 Windows NT, 4 Windows NT's kernel
driver alone) and `vmm:2` (the VMM's version,
030Ah or 0400h, once the device answers; else 0).

**Windows NT** (`windows` = 3, and the word after it the system's version: 0400h NT 4, 0500h 2000, 0501h XP). The
agent there is a service with a kernel driver (doc/NT.md) and speaks this protocol as it stands: no request or
answer has a different form. What differs is what stands behind a few of them: KEYS_SEND, CONSOLE_GET and SCREEN_GET
are the agent's own command shell (cmd.exe) where on DOS they are the prompt and the console; KEYS_RAW types on the
desktop, as WIN_KEYS does; MEM_READ / MEM_WRITE are physical memory; WIN_PEEK / WIN_POKE go by the kernel's linear
addresses; WIN_GRAB's picture is ready at once; WIN_VGA, WIN_DAC and WIN_VMEM answer with status `BAD_ARGS`;
WIN_INFO's `device` is 81h and its flags can have 80h (the kernel driver answers; without it memory and ports answer
with status `ACCESS`). It says a `chunk_max` of 4096 in HELLO; no answer's payload is over 8192 bytes, the
bound the bridge's de-framer holds a frame to. WIN_UI, WIN_TRIG and WIN_WATCH are answered as below (WIN_INFO's
flags 10h and 20h are set): a list is ready when "make" returns, a window's 16-bit handle is the low word of NT's,
and the trigger looks ten times a second instead of being told by a hook (its state's `hook` is 0). WIN_NET is
the service's own network link (the one `/listen` and `/connect` set), ended and begun while it runs: codes 0, 3,
4, 5, 6 and states 0, 4 to 8 mean what they mean below; a link that is ended goes 300 ms after the answer, so it
can be ended over itself. WIN_FIND searches the system's half of the address space (80000000h and up), the pages
that are in memory and are RAM; "whose is it" answers with selector 8 and the image (the kernel, a driver) that
holds the address, its base and size.

- **WIN_INFO** → `status:1 | device:1 | vmm:2 | vm:4 | system_vm:4 | keyboard_vm:4 | flags:1`. The VM the
  agent was called in, the system VM, and the VM that has the keyboard, by their ids. flags: 1 the display's memory is
  mapped, 4 WIN_VMEM can pack.
- **WIN_KEYS** `count:2 | scancodes` → `status:1 | taken:2`. Set-1 makes and breaks, typed into the VM with the keyboard.
  `taken` may be less: send the rest again. A DOS box takes them into the BIOS's 15-key buffer, so pace them.
- **WIN_VGA** → `status:1 | misc:1 | sequencer 0-4 | graphics 0-8 | CRTC 0-18h | attribute 0-14h` (62 bytes).
- **WIN_DAC** → `status:1 | 256 x (r, g, b)`, 6 bits each.
- **WIN_VMEM** `offset:4 | length:2 | plane:1` → `status:1 | bytes`. Display memory from A0000 + offset (up to BFFFF);
  plane 0-3 of a planar mode, or FFh for the memory as it reads (text, 256 colours).
  With a fourth field `1`: → `status:1 | taken:2 | packed`, the first `taken` bytes (8192 at most, fewer when the answer
  is full), run-length packed as control bytes: 00-7F, that many + 1 bytes follow as they are; 81-FF, the next byte
  repeats (control - 7Eh) times.
- **WIN_MOUSE** `flags:2 | x:2 | y:2` → `status:1`. One call of Windows' `mouse_event`, the entry its own mouse
  driver uses. flags: 1 move, 2 / 4 left button down / up, 8 / 10h right, 20h / 40h middle, 8000h x and y are a
  place, 0..65535 across and down the screen (Windows turns it into a pixel as place x size / 65536); without
  8000h they are a signed distance, which Windows speeds up as it does a real mouse's.
- **WIN_GRAB** the screen through GDI, whatever the display driver. The first byte says what:
  - `0` take a picture → `status:1` at once. Windows copies its screen when the program in front next takes its
    messages; ask for the state until it is ready.
  - `1` → `status:1 | state:1 | width:2 | height:2 | bits:1 | row_bytes:2 | colours:2`. state: 0 no picture, 1 coming,
    2 ready, 3 failed. bits is 8 (a byte a pixel, into the colours) or 24 (blue, green, red).
  - `2` → `status:1 | colours x (blue, green, red, 0)`.
  - `3 | offset:4 | length:2` → `status:1 | taken:2 | packed`, packed as WIN_VMEM's fourth field has it. The picture
    is a Windows DIB: the bottom row first, each row `row_bytes` long (padded to a multiple of four).
- **WIN_PEEK** `address:4 | length:2` → `status:1 | bytes`. Memory by linear address, as Windows' system VM has it: any
  address, not only the first megabyte. Memory that isn't there is refused with a status.
- **WIN_POKE** `address:4 | bytes` → `status:1`.
- **WIN_UI** Windows' windows, as USER lists them (the device calls USER at a moment a program may, as for a
  picture, so: make, ask until it is ready, read). The first byte says what:
  - `0 | what:1 | window:2` make the list → `status:1` at once (`BUSY`: it is in the middle of one, ask again).
    what 0: the top-level windows, the one in front first (dialogs are among them). what 1: every window inside
    `window` (a dialog's controls, and what is inside those), each before what it holds. A control with no
    caption whose class is Edit, ComboBox, RichEdit or ListBox is asked itself (SendMessage: WM_GETTEXT, or a
    list's chosen line) and that is its title; this waits for the program that owns it. what 2: the same list
    with nothing asked of the program (captions only).
  - `1` → `status:1 | state:1 | reason:1 | count:2 | bytes:4 | active:2 | cut_short:1`. state as WIN_GRAB's;
    reason, if it failed: 1 Windows gave no such moment, 2 this USER lacks a call, 3 and 4 no memory. `active` is the
    window the user works in. `cut_short`: the list was full (24000 bytes) before every window was in it.
  - `2 | offset:4 | length:2` → `status:1 | taken:2 | bytes`, a piece of the list. The list is `count` records:
    `window:2 | parent:2 | id:2 | flags:1 | x:2 | y:2 | width:2 | height:2 | len:1 | title | len:1 | class`.
    flags: 1 it shows, 2 it is enabled, 4 it is the active window. x and y are screen pixels, signed. `parent` is
    its parent, or for a top-level window its owner (0: none); `id` is a control's id (0 for a top-level window).
    A title is cut at 100 bytes, a class at 40; both are Windows' own bytes (its ANSI code page).
- **WIN_TRIG** a trigger, as a logic analyser has one: stages, met in order, and a time limit. One at a time.
  - `0 | timeout_ms:4 | stages:1 | stages x (kind:1 | len:1 | text | len:1 | class)` arm → `status:1` (`BUSY`: the
    one before is being looked at this instant, ask again). 1 to 8 stages, text up to 64 bytes, class up to 32.
    kind 1: a top-level window that shows, with `text` in its title and `class` in its class (an empty one fits
    all). kind 2: no such window (any more). kind 3: a control that shows, with `text` in its text and `class` in
    its class, inside the window the last kind 1 stage found. Letters A-Z match in either case.
  - `1` → `status:1 | state:1 | met:1 | stages:1 | window:2 | control:2 | ms:4 | hook:1 | event:1 | len:1 | title`.
    state: 0 none, 1 armed, 2 fired, 3 out of time. `met`: stages met so far. `window`, `title`: what the last kind
    1 stage found; `control`: what the last kind 3 stage found. `ms`: since it was armed (until it fired). hook: 1
    Windows calls the device when windows come and go, 2 Windows refused that (the device then only looks four
    times a second). event: 1 the event waits to be sent, 2 it was sent.
  - `2` disarm → `status:1`.
  - `9` → counters, for finding faults (wui.inc, `dt_dbg`).
- **WIN_EVENT** (0xAF, reqId 0, from the device by itself): `1 | result:1 | met:1 | stages:1 | window:2 |
  control:2 | ms:4 | len:1 | title`. The first byte says what kind of event: 1 a trigger's (this one), 2 a watch's. result:
  1 it fired, 2 its time ran out. The other fields are WIN_TRIG state's. It goes out on the link the last request
  came in on. Should the agent be busy when the device has it, the device offers it again every 250 ms, for 20
  seconds; the trigger's state tells the same afterwards.
  A first byte of 2 is a watch's event (WIN_WATCH, below).
- **WIN_WATCH** (0x30) triggers that act by themselves: eight at once, each a condition and a list of steps the
  device does itself when the condition is met. What they are for and how quick they are: doc/TRIGGERS.md.
  A device that has them sets bit 5 (0x20) in WIN_INFO's flags.
  - `0 | number:1 | kind:1 | flags:1 | poll_ms:2 | limit_ms:4 | gap_ms:2 | times:2 | steps:1 | condition (24 bytes)
    | steps x 8 bytes | len:1 | text | len:1 | class` arm → `status:1` (`BUSY`: a look at the screen is under way
    this instant, ask again; the device then holds its looks back for 150 ms so that the next asking gets in).
    number 1 to 8; one that was there is replaced. flags bit 0: fire again and again, `times` at most (1 to 65535,
    needed then), `gap_ms` apart at least (10 at least). poll_ms: how often it looks; 0 is 20; at least 2 for
    memory and ports, 5 for the screen, 50 for windows. limit_ms: put away after that long (0: never). steps: 0 to
    32. The text and class (as WIN_TRIG's, up to 64 and 32 bytes) are only used by kinds 1 and 2.
    kind and condition (the rest of the 24 bytes is 0):
    - 1 a top-level window that shows with the text in its title and the class is there; 2 none is.
    - 10 the rectangle changed; 11 at least `count` of its pixels have the colour; 12 fewer have:
      `x:2 | y:2 | width:2 | height:2 | red:1 | green:1 | blue:1 | tolerance:1 | count:2`. Screen pixels; at most
      4096 pixels and 256 a side. A pixel has the colour when each of the three is within `tolerance` of it.
    - 20 memory is these bytes; 21 is not; 22 changed: `address:4 | bytes:1 | 0:3 | up to 16 bytes`. A linear
      address as WIN_PEEK takes it (below 10FFF0h: the system VM's own first megabyte).
    - 30 a port is the value; 31 is not: `port:2 | mask:1 | value:1` (read as a byte, ANDed with the mask).

    Kinds 1, 2, 11, 12, 20, 21, 30, 31 fire when the condition begins to hold; 10 and 22 on each change.
    A step is 8 bytes: `1 | 0 | ms:2 | 0:4` wait; `2 | 0 | flags:2 | x:2 | y:2` what WIN_MOUSE takes;
    `3 | n:1 | n scan codes (6 at most)` what WIN_KEYS takes; `4 | which:1 | 0:6` put a watch away: its number,
    FFh all the others, 0 this one (its steps go on; it does not fire again).
  - `1` → `status:1 | watches:1 (8) | look_ms:2 | 8 x (state:1 | kind:1 | flags:1 | steps_done:1 | steps:1 |
    fired:4 | last_ms:4 | armed_ms:4 | looks:4 | detail:4)`. state: 0 free, 1 armed, 2 doing its steps, 3 done,
    4 out of time, 5 stopped (the host was silent). `last_ms`: when it last fired, in ms since it was armed;
    `armed_ms`: how long ago it was armed. `look_ms`: what the last look at the screen took. detail: the count of
    pixels (11, 12), a checksum (10), the first byte (20-22), the port's value, the window.
  - `2 | number:1` put one away (0: all) → `status:1`.
  - `3 | seconds:2` → `status:1`: put all away when no request of any kind has come from the host for that long
    (0, as it starts: never).
  - Its event, WIN_EVENT with a first byte of 2: `2 | number:1 | what:1 | kind:1 | fired:4 | firings:2 | ms:4 |
    steps_done:1 | steps:1 | detail:4` (20 bytes). what: 1 fired, 2 out of time, 3 fired for the last time (its
    `times` are used up, or it only fires once), 4 stopped: the host was silent. `fired`: firings in all;
    `firings`: how many of them this event stands for (more than 1 when they come faster than events go out: some tens a
    second at best, fewer on a slow line); `ms`: the last one's time since arming. A firing's event goes out when its steps are done.
    It goes out on the link the watch was armed on. Windows ending puts all watches away without an event.

- **WIN_NET** (0x2C) the network link through Windows' own TCP/IP, begun and ended by a command: for a COMRADE that
  was loaded without `/win`. The device then makes the connection as `/win` has it make it from Windows' start. It
  lasts until it is ended or Windows is (then what the command line said holds again); the link the request came in
  on is left as it is.
  - `0` how it stands. `2` end it. `1 | 0` begin it as the command line said (after an end).
  - `1 | 1 | port:2 | 0:4 | n:1 | pairing code | 0` listen on the port.
  - `1 | 2 | port:2 | peer:4 | n:1 | pairing code | m:1 | name` connect: `peer` as its four bytes go on the wire, or 0
    and a host name (47 bytes at most), looked up in Windows. A pairing code is 11 bytes at most.
  - → WIN_NET_OK: `code:1 | how:1 | mode:1 | state:1 | error:2 | address:4 | port:2 | peer:4`.
    code: 0 fine; 1 Windows is not running with the device (the agent itself answers so); 2 the network card is
    COMRADE's own, a packet driver's link (the agent answers so); 3 there is such a link already, or one is still
    closing; 4 not a request the device knows (a port of 0, nobody to connect to, a code or name too long); 5 "as
    the command line said", and it asked for none; 6 there is none to end.
    how: 0 none, 1 the command line's (`/win`), 2 a command's. mode: 1 listen, 2 connect.
    state: 0 none, 1 waiting for Windows' TCP/IP, 2 this Windows cannot do it, 3 Windows has no TCP/IP to use (no
    `WINSOCK.DLL`, or it would not start; looked for again every 30 s), 4 listening, 5 connecting, 6 connected, 7
    the name could not be looked up, 8 stopped by a command (a `/win` link; it comes back with `1 | 0`, or when
    Windows starts again). error: Windows Sockets' last error number. address: this PC's in Windows, once a
    connection has shown it.
  - An older COMRADE.EXE answers ERROR with BAD_ARGS.

- **WIN_FIND** (0x2D) a search of memory done by the device (src/vxd/vfind.inc; the bridge's side is
  comrade/memfind.py): the memory itself never crosses the link. One search at a time; it runs in slices from a
  time-out (256 pages that are there, or 32768 that are not, or 12 ms, then 2 ms to Windows), so the machine goes on
  meanwhile, and it holds the places it finds until they are fetched. First byte:
  - `0 | flags:1 (bit 0: every address a page shows at) | start:4 | length:4 (0: to the end of the address space) | places:1 (0: 64) | pages a slice:2
    (0: 256) | kind:1 | ...` begin. → `status:1` (BUSY while one runs; BAD_ARGS for a pattern it cannot take).
    - kind 1, bytes under a mask: `n:1 (1..128) | pattern[n] | mask[n]`: a place matches where `(memory AND mask) =
      pattern` for each byte. Mask FF is the exact byte, 00 any byte, DF either case of a letter (the pattern's byte in
      upper case); text held as 16-bit characters is the same with `00` after each byte.
    - kind 2, a program made from a regular expression: `n:2 (1..2048) | program[n] | first:32`. `first` has a bit
      for each byte a match may begin with. The program's steps: `1 c` the byte c; `2` any byte; `3 set:32` a byte
      whose bit is set; `4 x:2 y:2` go on at x, and at y with the same place if that fails; `5 x:2` go on at x; `6`
      found (a find of no bytes is not one). For each place it starts at the device allows 6000 steps and 192 places
      to go back to; beyond that the place is "no" and counted (gave up). A step it does not know, or one outside the
      program, is "no".
  - `1` how it stands. → `status:1 | state:1 | kind:1 | next:4 | last:4 | held:1 | found:4 | pages passed:4 | pages
    looked through:4 | gave up:4 | ms:4 | slices:4 | pages seen before:4` (40 bytes). state: 0 none, 1 running, 2 done, 3 stopped, 4 full (it holds as
    many places as were asked for: fetch them and send `4`). `ms` is the time from its start to now or to its end, less the time it stood full.
  - `2` stop. → `status:1`.
  - `3 | from:1` the places held, from that one, as many as fit the answer. → `status:1 | count:1 | count x (address:4
    | length:2 | before:1 | n:1 | bytes[32])`: `n` bytes of memory beginning `before` bytes ahead of the place (up to
    8 before, of the place's own page; 32 in all).
  - `4` go on after "full": the places held are let go. → `status:1` (BAD_ARGS unless it is full).
  - `5 | address:4` whose is it. → `status:1 | selector:2 | base:4 | limit:4 | type:1 | n:1 | name[n]`: the smallest
    segment in the system VM's descriptor table that holds the address (selector 0: none), its descriptor's type
    byte (bit 3: code), and the name of the 16-bit module whose segment (or module table) it is, if it is one's.
  - What is searched: pages that are there (present in the page tables) and nothing else; nothing is touched to find
    out, so no fault and nothing read back from the swap file. A place must lie within its page and the next. The
    first megabyte and the HMA are the system VM's (as MEM_READ has them); that same memory seen again at the system
    VM's high address is left out. Windows shows the same page of memory at more than one address (3.1 shows nearly
    all of it two or three times), so each page of memory is looked through once, at the lowest address in the range
    that shows it, and the others are counted (pages seen before); flag bit 0 has every address looked through. The
    table for this covers the first 512 MB of memory. The pages that hold the device's own buffers and COMRADE's
    resident part (the pattern, earlier places and the link's packets are in them) are left out by the page of
    memory, at whatever address they show. On
    Windows 95 the addresses 00400000-7FFFFFFF are the memory of whichever 32-bit program runs when a slice runs.
  - An older COMRADE.EXE answers ERROR with BAD_ARGS.

## Windows NT's kernel driver

On Windows NT the agent's kernel driver (COMRADNT.SYS, src/nt/kagent.c, doc/NT.md) is loaded at boot and keeps the
serial line itself. It speaks this protocol by itself whenever the service isn't on the line: during Windows' start
before the service runs, when the service is stopped or never comes up, and inside a stop (a blue screen). Its
HELLO has `windows` = 4 ("the kernel driver alone") and one more byte after `vmm`: bit 0 Windows is held at the
driver's start, bit 1 Windows has stopped. Alone it answers PING, MEM_READ / MEM_WRITE (physical memory), WIN_PEEK /
WIN_POKE (linear), IO_IN / IO_OUT, FILE_READ / FILE_WRITE / FILE_HASH (a path as on the wire is `\DosDevices\` + it;
one that begins with a backslash is the kernel's own name, `\SystemRoot\system32\...`), WIN_INFO (`device` 82h,
flags C0h), REBOOT (as a reset: nothing is put away), and the four requests below; to anything else, ERROR BAD_ARGS.
It sends no packed answers. Once the service attaches, the service answers everything (it greets with `windows` = 3)
and passes these four down to the driver; when it lets go or ends, the driver greets again.

- **NT_INFO** (0x31) → `status:1 | flags:1 | major:1 | minor:1 | build:2 | up_ms:4 | modules:2 | port:2 | irq:1 |
  baud:4 | stop_code:4 | 4 x param:4 | bytes_lost:4 | stop_wait_s:2` (45 bytes). flags: 1 the service has the line, 2
  the line is run by its interrupt (else polled each clock tick), 4 Windows has stopped, 8 it is held at the
  driver's start, 16 the driver has the serial port (it was loaded at boot), 32 Windows is shutting down (files and
  the registry then say `ACCESS`, and the list of modules is as it was). `up_ms`: since the driver started.
  `bytes_lost`: received bytes the driver had no room for.
- **NT_MODS** (0x32) `from:2` → `status:1 | count:2 | more:1 | count x (base:4 | size:4 | len:1 | name)`: what the
  kernel has loaded (itself, the HAL, every driver), in its order, from the `from`-th. Inside a stop: as it was
  when last looked at (every few seconds).
- **NT_REG** (0x33) the registry. Every form begins `what:1 | key_len:2 | key`; the key is `HKLM\...`, `HKU\...`
  or the kernel's own name (`\Registry\Machine\...`). Names travel as bytes (Latin-1); a value's data as the
  registry holds it (text is 16-bit).
  - `0 | key | n:1 | name` → `status:1 | type:4 | len:2 | data` (up to 4000 bytes).
  - `1 | key | n:1 | name | type:4 | len:2 | data | [flags:1]` set → `status:1`. flags bit 0: make the key if it
    isn't there. The key is written through to the disk at once.
  - `2 | key | index:4` → `status:1 | n:1 | name`: the index-th key inside. `EOF` past the last.
  - `3 | key | index:4` → `status:1 | type:4 | n:1 | name | len:2 | data` (up to 2000 bytes): the index-th value.
  - `4 | key | n:1 | name` delete a value → `status:1`.
  - `NOT_FOUND`: no such key or value. `ACCESS`: refused, or asked inside a stop.
- **NT_HOLD** (0x34) → `status:1 | held:1 | stopped:1`.
  - `0` how it stands.
  - `1` hold. Only heeded in the moment the driver listens at its own start (250 ms, `ListenMs`): Windows then
    waits right there, before any later driver has run, and the driver answers (polling the port) until it is let
    go, or the host has been silent for two minutes.
  - `2` let Windows go on: from a hold, or from a stop (Windows then does what it does after a stop: its dump, its
    restart).
  - `3 | seconds:2` how long a stop waits for the host's next request before Windows goes on by itself (20).
  - `9 | "STOP"` stop Windows on purpose (code DEADDEADh), to try the next point.
- **A stop**: WIN_EVENT (0xAF, reqId 0) with first byte 3: `3 | code:4 | 4 x param:4 | up_ms:4`, sent by the
  driver from inside the stop, followed by its HELLO (stopped). It then answers, with the machine at a standstill:
  PING, WIN_PEEK (memory that is there), IO_IN / IO_OUT, NT_INFO, NT_MODS, NT_HOLD, REBOOT; MEM_READ, WIN_POKE, files
  and NT_REG say `ACCESS`. It waits 3 s for a first request, then `stop_wait_s` after each.

## Console capture cursor model

The agent keeps an 8 KB ring of every console byte ever emitted (INT 29h hook).
`seq` is a **monotonic count of total bytes ever captured** (the ring head), not
a ring offset. To pull losslessly:

1. Send `CONSOLE_GET sinceSeq=<last next_seq>` (start at 0, or use `maxLen=0` to
   read the current head).
2. The reply's `baseSeq` is the first seq actually returned; **`nextSeq` is what
   you pass as the next `sinceSeq`.**
3. `overflow=1` means data between your `sinceSeq` and `baseSeq` fell off the
   ring before you read it (you fell >8 KB behind) — a gap, not silent loss.

## Compression (COMP_FLAG = 0x40)

The 115200-baud link (~11.2 KB/s) is the bottleneck. When a reply payload
compresses smaller, the agent LZSS-compresses it and sets bit `0x40` in the type
byte; the payload then becomes `origLen:2 | lzss[...]`. Requests are never
compressed; if compression wouldn't help, the payload is sent raw (flag clear) —
so old/raw frames stay fully compatible. The host de-framer transparently
decompresses and clears the flag before dispatch.

**LZSS stream format** (stateless per frame): groups of `flagByte:1` + up to 8
tokens. Flag bit (LSB first): `1` = literal (next 1 byte), `0` = match (next 2
bytes `b0,b1`): `distance = (b0 | ((b1>>4)<<8)) + 1`, `length = (b1 & 0x0F) + 3`.
Window 4096, min match 3, max match 18. Copy `length` bytes from `distance` back
in the output. Encoder: `src/lzss.cpp`; decoder: `lzss_decompress` in
`comrade/protocol.py`.
