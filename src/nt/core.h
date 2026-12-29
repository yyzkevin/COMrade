/*
   core.h - COMRADE for Windows NT: the protocol core and what it asks of the
   system under it.

   The wire protocol is the DOS agent's, byte for byte (doc/PROTOCOL.md,
   src/proto.h): same frames, same CRC, same opcodes, same payloads.  core.c
   is that protocol and nothing else; everything it needs done is one of the
   os_* calls below, answered by win32.c on Windows NT (and by posix.c, which
   exists so that the bridge's own codec can be run against this core on the
   machine that builds it).
*/

#ifndef NT_CORE_H
#define NT_CORE_H

#include <stdint.h>
#define TYPES_H                 /* proto.h's own integer types: stdint has them */
#include "../proto.h"

#define LINK_SERIAL  0
#define LINK_NET     1
#define LINK_COUNT   2

#define CHUNK_MAX    4096u      /* file and memory chunk, said in HELLO */
#define PATH_MAX_NT  520u       /* a path as it comes off the wire, bytes */
#define INBUF_SZ     16384u     /* one request frame and a little more */
/* The largest payload of an answer: proto.h's PROTO_MAX_PAYLOAD, which is also
   where the bridge's de-framer stops believing a length (MAX_FRAME_PAYLOAD in
   comrade/protocol.py: on a noisy line a longer one is taken for noise).  The
   first cut sent up to 40000 bytes; a picture that didn't pack (Windows XP's
   photograph of a desktop, in 24 bits) then never arrived. */
#define OUTBUF_SZ    PROTO_MAX_PAYLOAD
#define RING_SZ      65536u     /* the shell's output kept for CONSOLE_GET */
#define GRAB_TAKE    8192u      /* picture bytes packed into one WIN_GRAB answer, at most: the VxD's figure */

/* HELLO's "windows" byte: 0 none, 1 standard mode, 2 386 enhanced (the VxD),
   3 Windows NT (this program).  The word after it is the system's version,
   0400h NT 4, 0500h 2000, 0501h XP. */
#define WIN_MODE_NT  3

/* WIN_INFO: "device" has its high bit set for this program (the VxD says its
   own version, 1..); flags as the VxD's (10h: it lists windows and has the
   trigger on them, 20h: it has the watches), and 80h: the kernel driver answers. */
#define NT_DEVICE        0x81
#define WINF_PACK        0x04
#define WINF_CALLS       0x08
#define WINF_LIST        0x10
#define WINF_WATCH       0x20
#define WINF_DRIVER      0x80

#define UI_LIST_MAX      24000u     /* a list of windows, bytes at most: the VxD's figure */

/* ---- core.c ---- */
void core_init( void );
void core_feed( int link, const uint8_t *p, unsigned n );   /* bytes off a link: parse, answer */
void core_reset( int link );                                 /* drop a half-received frame */
void core_hello( int link );                                 /* the unsolicited HELLO of a new link */
void core_console_put( const uint8_t *p, unsigned n );       /* the shell said this */
uint32_t core_tick( void );     /* the trigger and the watches look and act (wwatch.c); -> ms until it wants
                                   calling again.  Called by the system layer's ticker, under its lock. */

/* core.c, for wwatch.c: the answer's payload is written at core_pay() and sent */
uint8_t *core_pay( void );
void     core_send( uint8_t op, unsigned reqId, unsigned plen );
void     core_send_event( int link, unsigned plen );         /* WIN_EVENT, unasked, as it is (not packed) */
int      core_link( void );                                  /* the link the request in hand came in on */

/* wwatch.c: Windows' windows, the trigger on them, the watches */
void ww_init( void );
void ww_request( uint8_t op, unsigned reqId, const uint8_t *p, unsigned plen );   /* WIN_UI, WIN_TRIG, WIN_WATCH */
void ww_seen( void );                                        /* a request came from the host */

/* wfind.c: a search of memory done here (WIN_FIND) */
void     wf_init( void );
void     wf_request( unsigned reqId, const uint8_t *p, unsigned plen );
uint32_t wf_tick( void );                                    /* a slice of it; -> ms until the next */
int      wf_running( void );

/* ---- answered by the system layer.  A status is one of proto.h's ST_*. ---- */

/* the links */
void     os_link_tx( int link, const uint8_t *p, unsigned n );
uint32_t os_ticks_ms( void );

typedef struct {
  uint8_t  serial_on, net_on, net_connected, net_paired;
  uint8_t  ip[4], peer[4];
  uint16_t port;
  uint16_t version;             /* 0400h, 0500h, 0501h */
  uint8_t  driver;              /* the kernel driver answers */
  const char *machine;          /* "COMRADNT/<build>" */
} os_info_t;
void os_info( os_info_t *i );

/* files; paths are the wire's bytes (the OEM code page), NUL-terminated */
uint8_t  os_file_read( const char *path, uint32_t off, unsigned maxlen,
                       uint8_t *out, unsigned *got, uint32_t *total );
uint8_t  os_file_write( const char *path, uint8_t flags, uint32_t off,
                        const uint8_t *data, unsigned len, uint32_t *written );
uint8_t  os_file_attr( const char *path, int set, uint8_t attr, uint8_t *out );
uint8_t  os_file_hash( const char *path, uint32_t *crc, uint32_t *len );
unsigned os_dir_list( const char *pat, unsigned start, uint8_t *out, unsigned cap,
                      unsigned *count, uint8_t *more );

/* the agent's own command shell: cooked keys go to its input (KEYS_SEND),
   what it says comes back through core_console_put */
unsigned os_shell_keys( const uint8_t *pairs, unsigned count );

/* the desktop: scan codes (set 1), the mouse, the picture */
uint8_t  os_keys_raw( const uint8_t *codes, unsigned n, unsigned *taken );
uint8_t  os_mouse( unsigned flags, int x, int y );

typedef struct {
  uint8_t  state;               /* GRAB_*: 0 none, 2 ready, 3 failed */
  uint16_t width, height;
  uint8_t  bits;                /* 8 or 24 */
  uint16_t row_bytes;
  uint16_t colours;
  const uint8_t *pixels;        /* height * row_bytes, bottom row first */
  const uint8_t *palette;       /* colours * (blue, green, red, 0) */
} os_grab_t;
uint8_t  os_grab_take( void );
void     os_grab_get( os_grab_t *g );

/* memory and ports: the kernel driver's work.  mem is the machine's physical
   memory (MEM_READ / MEM_WRITE: the first megabyte, as on DOS); peek and poke
   go by linear address, as the system itself has it (WIN_PEEK / WIN_POKE). */
uint8_t  os_mem_read( uint32_t addr, unsigned len, uint8_t *out );
uint8_t  os_mem_write( uint32_t addr, unsigned len, const uint8_t *data );
uint8_t  os_peek( uint32_t addr, unsigned len, uint8_t *out );
uint8_t  os_poke( uint32_t addr, unsigned len, const uint8_t *data );
uint8_t  os_io_in( unsigned port, unsigned width, uint32_t *value );
uint8_t  os_io_out( unsigned port, unsigned width, uint32_t value );

/* Windows' windows, as WIN_UI's list has them (doc/PROTOCOL.md): records
   window:2 | parent:2 | id:2 | flags:1 | x:2 | y:2 | width:2 | height:2 | len:1 | title | len:1 | class.
   what 0: the top-level windows, front to back; 1: every window inside `window`, the text fields asked
   for what they hold; 2: the same, captions only.  A window that isn't there: an empty list. */
uint8_t  os_ui_list( unsigned what, unsigned window, uint8_t *out, unsigned cap,
                     unsigned *count, unsigned *bytes, unsigned *active, uint8_t *cut );
/* a rectangle of the screen (4096 pixels at most), top row first, blue green red a pixel */
uint8_t  os_screen_rect( unsigned x, unsigned y, unsigned w, unsigned h, uint8_t *bgr );
void     os_tick_soon( void );  /* something was armed: call core_tick now */
void     os_tick_fine( int on ); /* while a watch is armed the ticker wants the clock in milliseconds */

/* A search of memory (wfind.c).  For `pages` pages from a page's linear address: each one's page of the
   machine's memory + 1, or 0 when it is not in memory now, is not RAM, or is not the system's (below
   80000000h); then a page of memory by its number, 4096 bytes; and the image (the kernel, a driver) that
   holds a linear address.  ACCESS without the driver. */
uint8_t  os_frames( uint32_t addr, unsigned pages, uint32_t *frames );
uint8_t  os_frame_read( uint32_t frame, uint8_t *page );
uint8_t  os_whose( uint32_t addr, char *name, unsigned cap, uint32_t *base, uint32_t *size );

/* WIN_NET: the network link begun and ended by a command (doc/PROTOCOL.md).  begin and end answer with
   WIN_NET's code: 0 fine, 3 there is one already, 4 not a request, 5 the command line asked for none,
   6 none to end.  mode 0: as the command line said; 1 listen; 2 connect (peer, or all 0 and a name). */
typedef struct {
  uint8_t  how, mode, state;
  uint16_t error, port;
  uint8_t  ip[4], peer[4];
} os_net_t;
void     os_net_state( os_net_t *n );
uint8_t  os_net_begin( int mode, unsigned port, const uint8_t *peer, const char *name, const char *code );
uint8_t  os_net_end( void );

/* The requests the kernel driver answers itself (NT_INFO, NT_MODS, NT_REG, NT_HOLD): passed down to it.
   The answer's payload into out (4500 bytes at most), its opcode into *rop.  ACCESS without the driver. */
uint8_t  os_kernel( uint8_t op, const uint8_t *p, unsigned plen, uint8_t *out, unsigned *outlen, uint8_t *rop );

void     os_reboot( void );

#endif
