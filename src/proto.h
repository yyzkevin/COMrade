/*
   proto.h - control protocol opcodes and framing for COMRADE.

   The full human-readable spec is doc/PROTOCOL.md; this header and
   comrade/protocol.py are the two codecs that must match it.

   On the serial wire each frame is:

     [u8 0xAA SYNC][u8 type][u16 reqId][u16 len][payload...][u8 cksum]

   cksum = 8-bit additive sum of the inner bytes (type..end-of-payload). The
   5-byte inner header [type][reqId][len] is little-endian (x86-native), so we
   read/write words directly. Replies echo reqId; reqId 0 marks an unsolicited
   DOS->host event. A reply may set bit 0x40 (COMP_FLAG) to mark a compressed
   payload [u16 origLen][lzss...]; see doc/PROTOCOL.md and lzss.cpp.
*/

#ifndef PROTO_H
#define PROTO_H

#include "types.h"

#define PROTO_VER       1
#define PROTO_HDR_LEN   5
#define PROTO_MAX_PAYLOAD 8192   /* we never emit a single payload larger */

#define SYNC_BYTE       0xAA     /* serial frame start byte */
#define COMP_FLAG       0x40     /* type-byte bit: payload is [u16 origLen][lzss] */

/* host -> DOS */
#define OP_PING         0x01
#define OP_SCREEN_GET   0x02
#define OP_KEYS_SEND    0x03
#define OP_FILE_READ    0x04
#define OP_FILE_WRITE   0x05
#define OP_DIR_LIST     0x06
#define OP_FILE_ATTR    0x07
#define OP_MEM_READ     0x08
#define OP_MEM_WRITE    0x09
#define OP_CONSOLE_GET  0x0A
#define OP_IO_IN        0x0B
#define OP_IO_OUT       0x0C
#define OP_KEYS_RAW     0x0D     /* raw make/break scancodes via the 8042 controller */
#define OP_REBOOT       0x0E     /* warm-boot the box (no reply; used for self-update) */
#define OP_FILE_HASH    0x10     /* CRC-32 of a whole file (end-to-end transfer verify) */
#define OP_STREAM       0x11     /* a file sent or taken without a request for each piece (doc/PROTOCOL.md):
                                    [0][flags: 1 CRC-32][frame:2, 0 = ours][path len:2][path][offset:4][length:4,
                                       FFFFFFFFh = to the end] read: FILE_DATA frames follow by themselves, under
                                       this request's number, then one STREAM_END
                                    [1][flags: 1 CRC-32] a write begins -> STREAM_OK; its pieces are FILE_WRITE
                                       frames with WF_STREAM, sent without waiting, each answered as ever
                                    [2] the write is over: the file is closed -> STREAM_END
                                    [3] stop whatever runs, either way -> STREAM_END, status ST_CANCELLED */
/* host -> DOS, answered by COMRADE's Windows device (src/vxd/comvxd.asm).  While
   the device is there the resident part passes EVERY request down to it first:
   the device also answers the file and memory requests above (vfile.inc), same
   bytes on the wire, and leaves the rest to the resident part.  Without the
   device (no Windows, standard mode) these say ST_BAD_ARGS. */
#define OP_WIN_INFO     0x20     /* which Windows, which VM has the keyboard */
#define OP_WIN_KEYS     0x21     /* [count:2][scan codes] typed into the VM with the keyboard */
#define OP_WIN_VGA      0x22     /* the display's registers */
#define OP_WIN_DAC      0x23     /* its 256 colours */
#define OP_WIN_VMEM     0x24     /* [offset:4 from A0000][len:2][plane] a piece of its memory */
#define OP_WIN_MOUSE    0x25     /* [flags:2][x:2][y:2] to Windows' mouse_event: 1 move, 2/4 left down/up,
                                    8/10h right, 20h/40h middle, 8000h x,y are 0..65535 across the screen */
#define OP_WIN_GRAB     0x26     /* the screen through GDI: [0] take a picture (answers at once, the picture
                                    comes later), [1] its state -> [state:1 0 none 1 coming 2 ready 3 failed]
                                    [width:2][height:2][bits:1 8 or 24][row bytes:2][colours:2],
                                    [2] its colours -> [B G R 0]..., [3][offset:4][len:2] -> its rows,
                                    bottom row first, packed as WIN_VMEM's */
#define OP_WIN_PEEK     0x27     /* [linear address:4][len:2] -> memory as Windows' system VM sees it */
#define OP_WIN_POKE     0x28     /* [linear address:4][bytes] */
#define OP_WIN_UI       0x29     /* Windows' windows, as USER lists them: [0][what:1][window:2] make the list
                                    (what 0: the top-level windows, 1: every window inside that one), [1] its
                                    state, [2][offset:4][len:2] its bytes: see doc/PROTOCOL.md */
#define OP_WIN_TRIG     0x2A     /* a trigger: [0][timeout ms:4][stages:1]{[kind:1][len:1][text][len:1][class]}
                                    arm (kind 1 a window is there, 2 it is gone, 3 a control in the window
                                    found), [1] its state, [2] disarm.  When it fires or runs out of time the
                                    device says so by itself: a WIN_EVENT frame with reqId 0 */
#define OP_WIN_WATCH    0x30     /* watches, up to 8, that act by themselves (src/vxd/wwatch.inc, doc/TRIGGERS.md):
                                    [0][number 1-8][kind][flags: 1 again][poll ms:2][limit ms:4][gap ms:2][times:2]
                                    [steps][condition: 24 bytes]{step: 8 bytes}[len][text][len][class] arm;
                                    [1] list; [2][number, 0 all] put away; [3][seconds:2] put all away when the
                                    host has been silent that long (0: never).  Each firing: a WIN_EVENT, first byte 2 */
#define OP_WIN_EVENT    0x2F     /* never sent by the host: the resident part asks the device with it for the
                                    event the device said it has (resident_event) */
/* Windows NT only (doc/NT.md, doc/PROTOCOL.md): answered by COMRADE's kernel driver there (src/nt/kagent.c),
   by itself while it is alone on the serial line (before the service runs, and in a stop), through the
   service otherwise. */
#define OP_NT_INFO      0x31     /* how the driver stands: the line, the service, a stop and its code */
#define OP_NT_MODS      0x32     /* [from:2] what the kernel has loaded: base, size, name */
#define OP_NT_REG       0x33     /* the registry: [0] a value, [1] set one, [2] the n-th key inside, [3] the n-th
                                    value, [4] delete a value; [key len:2][key]... */
#define OP_NT_HOLD      0x34     /* [0] how it stands, [1] hold Windows at the driver's start, [2] let it go on
                                    (from a hold, or from a stop), [3][seconds:2] how long a stop waits */
#define OP_NT_INFO_OK   0xB1
#define OP_NT_MODS_OK   0xB2
#define OP_NT_REG_OK    0xB3
#define OP_NT_HOLD_OK   0xB4
/* On Windows NT the agent is a service with a kernel driver (src/nt, doc/NT.md) and answers the
   requests above itself, in the same form (WIN_UI, WIN_TRIG, WIN_WATCH, WIN_NET and WIN_FIND included);
   HELLO's "windows" byte is 3 there. */
/* DOS -> host */
#define OP_HELLO        0x80
#define OP_PONG         0x81
#define OP_SCREEN_DATA  0x82
#define OP_KEYS_ACK     0x83
#define OP_FILE_DATA    0x84
#define OP_FILE_WROK    0x85
#define OP_DIR_DATA     0x86
#define OP_FILE_ATTR_OK 0x87
#define OP_MEM_DATA     0x88
#define OP_MEM_WROK     0x89
#define OP_CONSOLE_DATA 0x8A
#define OP_IO_DATA      0x8B
#define OP_IO_OK        0x8C
#define OP_KEYS_RAW_OK  0x8D
#define OP_ERROR        0x8F
#define OP_FILE_HASH_OK 0x90     /* [status:1][length:4][crc32:4] */
#define OP_STREAM_OK    0x91     /* [status][1][most bytes a piece:2][pieces that may be unanswered:2] */
#define OP_STREAM_END   0x92     /* [status][bytes:4][crc32:4][1: the CRC was kept] */
/* the Windows device's answers: the request's opcode | 0x80, payload [status:1]... */
#define OP_WIN_INFO_OK  0xA0
#define OP_WIN_KEYS_OK  0xA1
#define OP_WIN_VGA_OK   0xA2
#define OP_WIN_DAC_OK   0xA3
#define OP_WIN_VMEM_OK  0xA4
#define OP_WIN_MOUSE_OK 0xA5
#define OP_WIN_GRAB_OK  0xA6
#define OP_WIN_PEEK_OK  0xA7
/* Not a request: between the resident part and its device only (never taken off a link).
   With the network left to Windows (/win) the device keeps that connection itself, through
   Windows' TCP/IP: the resident part fetches what came in on it (no payload: the bytes come
   back) and hands over what is to go out (the payload). */
#define OP_WIN_LINK     0x2E
/* The network link through Windows' own TCP/IP, begun and ended by a command (for a
   COMRADE loaded without /win; with /win it is there from Windows' start):
     [0] how it stands   [1][0] begin it as the command line said (after an end)
     [1][1 listen][port:2][0:4][n][pairing code][0]
     [1][2 connect][port:2][peer:4, as on the wire; 0: by name][n][pairing code][m][name]
     [2] end it
   -> [0 fine, 1 no Windows (or not ours to reach), 2 the network card is COMRADE's own
       (a packet driver's link), 3 there is such a link already, 4 not a request, 5 the
       command line asked for none, 6 there is none to end]
      [how: 0 none, 1 the command line's, 2 a command's][1 listen, 2 connect][state: WNS_ in tsr.h]
      [Windows' error:2][this PC's address in Windows:4][port:2][peer:4]
   A command's link lasts until it is ended or Windows is; serial goes on beside it. */
#define OP_WIN_NET      0x2C
#define OP_WIN_NET_OK   0xAC
/* A search of memory, done by the device (src/vxd/vfind.inc; doc/PROTOCOL.md): [0] begin, [1] how it stands,
   [2] stop, [3] the places found, [4] go on, [5] whose an address is. */
#define OP_WIN_FIND     0x2D
#define OP_WIN_FIND_OK  0xAD
#define OP_WIN_POKE_OK  0xA8
#define OP_WIN_UI_OK    0xA9
#define OP_WIN_WATCH_OK 0xB0
#define OP_WIN_TRIG_OK  0xAA
#define OP_WIN_EVENT_IS 0xAF     /* unasked (reqId 0): [1 a trigger][1 fired, 2 out of time][stage reached]
                                    [stages][window:2][control:2][ms since armed:4][len:1][the window's title] */

/* status codes */
#define ST_OK            0
#define ST_NOT_FOUND     1
#define ST_ACCESS        2
#define ST_EOF           3
#define ST_BAD_ARGS      4
#define ST_BUSY          5
#define ST_CANCELLED     6     /* a stream was stopped, or the piece belongs to none */
#define ST_SHORT         7     /* a stream's write took fewer bytes than given (the disk is full) */
#define ST_OTHER       0xFF

/* FILE_WRITE flag bits */
#define WF_TRUNC   0x01
#define WF_APPEND  0x02
#define WF_KEEP    0x04     /* more chunks follow: the machine may keep the file open (FILE_READ: a
                               flags byte after the length, RF_KEEP) */
#define RF_KEEP    0x01
#define WF_STREAM  0x08     /* a piece of the write begun with OP_STREAM [1]: refused once that one failed or was stopped */
#define SF_CRC     0x01     /* OP_STREAM's flags: keep a CRC-32 of the bytes (zlib's) for STREAM_END */

#endif
