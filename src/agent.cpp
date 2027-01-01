/*
   agent.cpp - COMRADE installer / entry point.

   Sets up the links -- a COM port, a TCP connection over a packet driver, or
   both -- hooks their interrupts, and stays resident.  All the work then
   happens in core_service() (resident.cpp), run by whichever interrupt holds
   the core lock: the UART's, or the timer's in network mode.

   Usage:
     COMRADE [/com1|/com2|/com3|/com4] [/base HEX] [/irq N] [/baud N]
                                         install + stay resident; if a copy
                                         is already resident, re-arm it
                                         instead (after a suspend), keeping
                                         its port and speed unless given
     COMRADE /listen PORT                TCP: accept the bridge on PORT
     COMRADE /connect A.B.C.D:PORT       TCP: connect out to the bridge
       [/ip A.B.C.D [/mask M] [/gw G]]   static address (default: DHCP)
       [/pkt HEX]                        packet driver interrupt (default:
                                         search 60h-80h)
       none of /ip /mask /gw /pkt:      from mTCP's configuration (the
                                         MTCPCFG file), if there is one
     COMRADE ... /R                      replace the resident copy
     COMRADE /U                          unload the resident copy
     COMRADE ... /LZ                     compress replies (~15 KB more memory;
                                         worth it on a slow serial line)
     COMRADE ... /NOWIN                  don't have Windows load COMRADE's
                                         device (see "Windows" below)
     /b N, /bN, /b:N, /baudN             same as /baud N
     COMRADE /?                          help
   Defaults: COM1, 115200 baud, 8N1.  /comN picks the standard address + IRQ
   (COM1 3F8/4, COM2 2F8/3, COM3 3E8/4, COM4 2E8/3); /base and /irq override
   either one, for cards mapped elsewhere (e.g. a PCMCIA serial card).  With
   /listen or /connect the serial link is off unless a port is also given.

   Windows.  COMRADE stays resident, and keeps its link, while Windows runs.
   In 386 enhanced mode (Windows 3.1, Windows 95) Windows also loads
   COMRADE's virtual device, which sits after the DOS program in COMRADE.EXE
   (src/vxd/comvxd.asm): the resident part hooks INT 2Fh and names its own
   file when Windows asks for devices.  The device answers the requests that
   need to be inside Windows: its keyboard, its mouse, its picture.

   Memory.  This module (with its strings, -zc) and the installer half of
   tsr.cpp are built into INIT_TEXT, the network stack into NET_TEXT; the link
   puts both after the startup stack (build.sh):

     code | DGROUP (data, startup stack) | NET_PAD | NET_TEXT | INIT_TEXT

   A copy keeps only what its links use: serial-only stops at the startup
   stack; with TCP it keeps through NET_TEXT.  INIT_TEXT is never kept.  The
   compressor's workspace goes right after what is kept, over the dropped
   part -- harmless, as it is only written once resident.  The installer
   prints with say() rather than printf, so the C library's stdio (and the
   heap behind it) is not linked in at all.
*/

#include <dos.h>
#include <stdarg.h>
#include <conio.h>          /* inp/outp (UART probe) */

#include "serial.h"
#include "resident.h"
#include "dossafe.h"
#include "tsr.h"
#include "lzss.h"
#include "net.h"

/* DGROUP's segment.  Not DS: in the large model DS floats, and a call may
   return with another (the network code loads its own), so this comes from a
   segment fixup on a DGROUP variable instead. */
static char dg_anchor;
static unsigned dgroup( void ) { return FP_SEG( (void __far *)&dg_anchor ); }

/* The network link's parse buffer is the startup stack (build.sh: option
   stack), as much of it as this: one FILE_WRITE of 4096 bytes with its path. */
#define NET_INBUF_MAX 4480UL

/* Lowest stack offset in DGROUP (Watcom startup): the startup stack sits
   above all static data. */
extern "C" unsigned _STACKLOW;

/* INT 21h AH=31h: terminate and stay resident with DX paragraphs. */
extern void dos_keep( unsigned paras );
#pragma aux dos_keep =      \
  "mov ax,0x3100"           \
  "int 0x21"                \
  parm [dx]                 \
  aborts;

/* INT 21h AH=4Ah: resize the block at ES to BX paragraphs.  Returns 1 if
   DOS agreed. */
extern int dos_resize( unsigned seg, unsigned paras );
#pragma aux dos_resize =    \
  "mov ah,0x4a"             \
  "int 0x21"                \
  "mov ax,0"                \
  "jc  short fail"          \
  "inc ax"                  \
  "fail:"                   \
  parm [es] [bx]            \
  modify [ax bx]            \
  value [ax];

/* ------------------------------------------------------------ output */

static void put_n( const char *p, unsigned n )
{
  unsigned done;
  if ( n ) _dos_write( 1, (void __far *)p, n, &done );
}

static void put( const char *s )
{
  const char *e = s;
  while ( *e ) e++;
  put_n( s, (unsigned)( e - s ) );
}

/* printf for what the installer says: %s %c %d %u %X, an optional 0 and
   width, and l for long.  '\n' goes out as CR LF. */
static void say( const char *fmt, ... )
{
  char    buf[ 96 ];
  unsigned n = 0;
  va_list ap;
  va_start( ap, fmt );
  for ( ; *fmt; fmt++ ) {
    if ( n > sizeof( buf ) - 16 ) { put_n( buf, n ); n = 0; }
    if ( *fmt == '\n' ) { buf[ n++ ] = '\r'; buf[ n++ ] = '\n'; continue; }
    if ( *fmt != '%' ) { buf[ n++ ] = *fmt; continue; }
    {
      char          t[ 12 ];
      unsigned      k = 0, width = 0, radix = 10;
      int           zero = 0, lng = 0;
      unsigned long v;
      fmt++;
      if ( *fmt == '0' ) { zero = 1; fmt++; }
      while ( *fmt >= '1' && *fmt <= '9' ) width = width * 10 + ( *fmt++ - '0' );
      if ( *fmt == 'l' ) { lng = 1; fmt++; }
      switch ( *fmt ) {
        case 's':
          put_n( buf, n ); n = 0;
          put( va_arg( ap, const char * ) );
          continue;
        case 'c':
          buf[ n++ ] = (char)va_arg( ap, int );
          continue;
        case 'd':
          if ( !lng ) {
            int d = va_arg( ap, int );
            if ( d < 0 ) { buf[ n++ ] = '-'; d = -d; }
            v = (unsigned)d;
            break;
          }                                       /* %ld: as %lu (unused) */
        case 'u': case 'X':
          if ( *fmt == 'X' ) radix = 16;
          v = lng ? va_arg( ap, unsigned long ) : va_arg( ap, unsigned );
          break;
        default:
          buf[ n++ ] = *fmt;
          continue;
      }
      do { t[ k++ ] = "0123456789ABCDEF"[ (unsigned)( v % radix ) ]; v /= radix; } while ( v );
      while ( k < width && k < sizeof( t ) ) t[ k++ ] = zero ? '0' : ' ';
      while ( k ) buf[ n++ ] = t[ --k ];
    }
  }
  put_n( buf, n );
  va_end( ap );
}

static void say_ip( uint32_t ip )
{
  uint8_t *b = (uint8_t *)&ip;
  say( "%u.%u.%u.%u", b[0], b[1], b[2], b[3] );
}

/* ------------------------------------------------------------ parsing */

static char lower( char c ) { return ( c >= 'A' && c <= 'Z' ) ? (char)( c + 32 ) : c; }

/* Case-insensitive: does s start with p (whole string, if exact)? */
static int opt_is( const char *s, const char *p, int exact )
{
  while ( *p ) if ( lower( *s++ ) != *p++ ) return 0;
  return !exact || !*s;
}

/* The number at s in the radix, up to the first non-digit, which *end is set
   to.  Returns 0, and leaves *v alone, if there are no digits or it does not
   fit in 32 bits. */
static int num( const char *s, unsigned radix, unsigned long *v, const char **end )
{
  unsigned long r = 0;
  int digits = 0;
  for ( ;; s++ ) {
    char     c = lower( *s );
    unsigned d = ( c >= '0' && c <= '9' ) ? c - '0'
               : ( c >= 'a' && c <= 'f' ) ? c - 'a' + 10 : 99;
    if ( d >= radix ) break;
    if ( r > ( 0xFFFFFFFFUL - d ) / radix ) return 0;
    r = r * radix + d;
    digits++;
  }
  if ( end ) *end = s;
  if ( !digits ) return 0;
  *v = r;
  return 1;
}

/* A whole-argument number within [lo, hi].  *v is set only if it is one. */
static int num_arg( const char *s, unsigned radix, unsigned long lo, unsigned long hi,
                    unsigned long *v )
{
  const char   *e;
  unsigned long n;
  if ( !num( s, radix, &n, &e ) || *e || n < lo || n > hi ) return 0;
  *v = n;
  return 1;
}

/* "/b57600", "/b:57600", "/b=57600" and the same with /baud.  Returns 1 and
   sets *baud if arg is one of those. */
static int baud_inline( const char *arg, unsigned long *baud )
{
  const char *p;
  if ( arg[0] != '/' || lower( arg[1] ) != 'b' ) return 0;
  p = arg + 2;
  if ( opt_is( p, "aud", 0 ) ) p += 3;
  if ( *p == ':' || *p == '=' ) p++;
  return num_arg( p, 10, 1, 115200UL, baud );
}

/* "a.b.c.d" -> address in network byte order (as in a packet).  Stops at
   ':' (for /connect).  Returns the char after it, or 0 if malformed. */
static const char *parse_ip( const char *p, uint32_t *ip )
{
  uint8_t      *b = (uint8_t *)ip;
  unsigned      i;
  unsigned long v;
  for ( i = 0; i < 4; i++ ) {
    if ( !num( p, 10, &v, &p ) || v > 255 ) return 0;
    b[ i ] = (uint8_t)v;
    if ( i < 3 ) { if ( *p != '.' ) return 0; p++; }
  }
  return p;
}

static void usage( void )
{
  put( "COMRADE - remote-control agent for MS-DOS\r\n"
       "  COMRADE [/com1|/com2|/com3|/com4] [/base HEX] [/irq N] [/baud N]\r\n"
       "  /comN    standard port: COM1 3F8 IRQ4, COM2 2F8 IRQ3,\r\n"
       "                          COM3 3E8 IRQ4, COM4 2E8 IRQ3\r\n"
       "  /base    UART I/O address in hex (overrides /comN), e.g. /base 2E8\r\n"
       "  /irq     UART IRQ 2-15 (overrides /comN), e.g. /irq 5\r\n"
       "  already resident: re-arm it, no new copy; port and speed stay\r\n"
       "           as they were unless given\r\n"
       "  /b N     short for /baud N; /b57600 and /b:57600 work too\r\n"
       "  /LZ      compress replies: faster on serial, ~15 KB more memory\r\n"
       "  /R  replace the resident copy   /U  unload it   /S  show its links\r\n"
       "  defaults: COM1, 115200 baud, 8N1\r\n"
       "  TCP over a packet driver (serial off unless a port is given):\r\n"
       "  /listen PORT          accept the bridge on PORT\r\n"
       "  /connect [HOST:PORT]  connect out to the bridge (default syslop.ai:2323)\r\n"
       "  /id CODE              pairing code for Syslop's gateway (with /connect)\r\n"
       "  /win                  with /listen or /connect: no packet driver; the connection is\r\n"
       "                        made inside Windows 95, through Windows' own TCP/IP\r\n"
       "  /dns A.B.C.D          name server (default: DHCP's, or mTCP's)\r\n"
       "  /ip A.B.C.D [/mask M] [/gw G]   static address (default DHCP)\r\n"
       "  /pkt HEX              packet driver interrupt (default: search)\r\n"
       "  none of /ip /mask /gw /pkt: taken from mTCP's MTCPCFG file if set\r\n"
       "  /NOWIN   don't have Windows (386 enhanced mode) load COMRADE's device\r\n" );
}

/* ------------------------------------------------------------ ports */

/* Standard PC COM port resources (the BIOS's usual assignment). */
static const unsigned com_base[ 4 ] = { 0x3F8, 0x2F8, 0x3E8, 0x2E8 };
static const uint8_t  com_irq[ 4 ]  = { 4, 3, 4, 3 };

/* Is there a UART at `base`?  Write the line control register and read it back
   (the classic 8250-family probe: an empty I/O port reads back 0xFF).  The LCR
   is set up properly by serial_install() afterwards. */
static int uart_present( unsigned base )
{
  uint8_t old = (uint8_t)inp( base + 3 );
  int     ok;
  outp( base + 3, 0x1B );                         /* 8E1, DLAB=0: an unusual value */
  ok = ( (uint8_t)inp( base + 3 ) == 0x1B );
  outp( base + 3, 0x03 );
  ok = ok && ( (uint8_t)inp( base + 3 ) == 0x03 );
  outp( base + 3, old );
  return ok;
}

/* 1..4 if `base` is a standard COM address, else 0. */
static int com_number( unsigned base )
{
  int n;
  for ( n = 0; n < 4; n++ ) if ( com_base[ n ] == base ) return n + 1;
  return 0;
}

/* "COM2" or "UART 2A0h", for messages about the resident copy. */
static void say_port( unsigned base )
{
  int n = com_number( base );
  if ( n ) say( "COM%d", n );
  else     say( "UART %Xh", base );
}

static const char *net_error( int e )
{
  switch ( e ) {
    case NETE_NODRIVER: return "no packet driver found.\n  Load one first, or give /pkt";
    case NETE_NOTETHER: return "the packet driver is not an Ethernet driver";
    case NETE_ACCESS:   return "the packet driver refused IP/ARP.\n  Is another TCP/IP program loaded?";
  }
  return "packet driver error";
}

/* ------------------------------------------------------------ status */

#define BIOS_TICKS ( *(volatile uint32_t __far *)MK_FP( 0x40, 0x6C ) )

/* What the resident copy's network link is doing.  If it has not got
   anywhere yet (still dialling, or the gateway has not judged the pairing
   code), wait up to 20 s for that first. */
static void show_status( tsr_ctl __far *old )
{
  volatile net_status __far *s = TSR_NSTAT( old );
  int      dial;
  uint32_t t0;
  win_blk_t __far *w = TSR_WIN_BLK( old );
  if ( TSR_HAS_SERIAL( old ) ) { say( "  Serial       " ); say_port( old->uartBase ); say( "\n" ); }
  if ( w && w->net ) {
    say( w->nrt ? "  Network      through Windows, by a command (until Windows ends): "
                : "  Network      left to Windows (/win): " );
    if ( w->net == 1 ) say( "listens on TCP port %u there\n", w->nport );
    else {
      say( "connects to " );
      if ( w->nhost[0] ) say( "%s", (const char __far *)w->nhost ); else say_ip( w->npeer );
      say( ":%u from there\n", w->nport );
    }
    if ( w->nid[0] ) say( "  Pairing      %s\n", (const char __far *)w->nid );
    say( "  In Windows   %s",
         w->nstate == WNS_UP     ? "connected"
       : w->nstate == WNS_LISTEN ? "waiting for a bridge"
       : w->nstate == WNS_DIAL   ? "not connected, trying"
       : w->nstate == WNS_NONAME ? "the name could not be looked up, trying again"
       : w->nstate == WNS_NOSOCK ? "Windows has no TCP/IP to use (is it installed?)"
       : w->nstate == WNS_NEED95 ? "this Windows cannot do it: it takes Windows 95"
       : w->nstate == WNS_WAIT   ? "waiting for Windows' TCP/IP"
       : w->nstate == WNS_STOPPED ? "stopped by a command"
       : "Windows is not running (with COMRADE's device)" );
    if ( w->nstate >= WNS_NOSOCK && w->nerr ) say( " (Windows' error %u)", w->nerr );
    say( "\n" );
    if ( w->nip ) { say( "  Address      " ); say_ip( w->nip ); say( "\n" ); }
    return;
  }
  if ( !s ) { if ( TSR_HAS_NET( old ) ) say( "  Network      on (an older copy: no details)\n" ); return; }
  dial = s->host[0] || s->peer;
  if ( dial && ( ( s->state != NETS_CONNECTED && !s->links ) || s->pair == NETP_WAITING ) ) {
    say( "  Waiting for the %s...\n", s->links ? "gateway's answer" : "connection" );
    t0 = BIOS_TICKS;
    while ( ( ( s->state != NETS_CONNECTED && !s->links ) || s->pair == NETP_WAITING )
            && BIOS_TICKS - t0 < 20u * 18u ) ;
  }
  say( "  Address      " );
  if ( s->ip ) say_ip( s->ip ); else say( "none yet (waiting for DHCP)" );
  say( "\n" );
  if ( !dial ) {
    say( "  TCP port     %u, %s\n", s->port,
         s->state == NETS_CONNECTED ? "a bridge is connected" : "waiting for a bridge" );
    return;
  }
  say( "  Bridge       " );
  if ( s->host[0] ) say( "%s", (const char __far *)s->host ); else say_ip( s->peer );
  say( ":%u, %s\n", s->port,
       s->state == NETS_CONNECTED ? "connected"
       : s->pair == NETP_REFUSED ? "not connected (redials every minute)"
       : s->links ? "connection lost, redialling" : "not connected yet, still trying" );
  if ( !s->id[0] ) return;
  say( "  Pairing      %s: %s\n", (const char __far *)s->id,
       s->pair == NETP_ACCEPTED ? "accepted"
       : s->pair == NETP_REFUSED ? ( s->msg[0] ? "REFUSED" : "REFUSED (the gateway hung up at once)" )
       : s->links ? "no answer from the gateway yet" : "not tried yet (no connection)" );
  if ( s->pair == NETP_REFUSED && s->msg[0] ) say( "  Gateway said %s\n", (const char __far *)s->msg );
  if ( s->pair == NETP_REFUSED ) say( "  Get a new code, then: COMRADE /R ... /ID <code>\n" );
}

/* ------------------------------------------------------------ main */

/* Network buffers.  TCP-only: the serial link's buffers are idle, so the
   receive and send rings share its 8 KB transmit ring and TCP parses in its
   parse buffer -- nothing extra.  TCP + serial: both rings go right after
   NET_TEXT, and TCP parses in the startup stack (dead once resident).  The
   transmit frame is NET_PAD either way (dead once argv is parsed). */
#define NET_RXRING   3072u
#define NET_SNDRING  5120u
#define NET_WS_BYTES ( NET_RXRING + NET_SNDRING )

/* Split the command tail (PSP:80h) into words, in place in a copy.  main()
   takes no argc/argv: the C startup would malloc an argv array for those,
   which links the heap code into the resident part. */
#define MAX_ARGS 24
static int split_args( unsigned psp, char *buf, char **argv )
{
  const char __far *t = (const char __far *)MK_FP( psp, 0x81 );
  unsigned n = *(const uint8_t __far *)MK_FP( psp, 0x80 ), i;
  int argc = 0;
  for ( i = 0; i < n && t[ i ] != '\r'; i++ ) buf[ i ] = t[ i ];
  buf[ i ] = 0;
  for ( i = 0; buf[ i ] && argc < MAX_ARGS; ) {
    while ( buf[ i ] == ' ' || buf[ i ] == '\t' ) buf[ i++ ] = 0;
    if ( !buf[ i ] ) break;
    argv[ argc++ ] = buf + i;
    while ( buf[ i ] && buf[ i ] != ' ' && buf[ i ] != '\t' ) i++;
  }
  return argc;
}

/* ------------------------------------------------------------ mTCP config */

/* The environment variable `name` (lower case) into out, without spaces
   around it; 1 if it is set and not blank. */
static int env_get( unsigned psp, const char *name, char *out, unsigned size )
{
  unsigned          seg = PEEKW( psp, 0x2C );
  const char __far *e   = (const char __far *)MK_FP( seg, 0 );
  if ( !seg ) return 0;
  while ( *e ) {
    const char       *n = name;
    const char __far *v = e;
    while ( *n && lower( *v ) == *n ) { v++; n++; }
    if ( !*n && *v == '=' ) {
      unsigned i = 0;
      for ( v++; *v == ' ' || *v == '\t'; v++ ) ;
      while ( *v && i < size - 1 ) out[ i++ ] = *v++;
      while ( i && ( out[ i - 1 ] == ' ' || out[ i - 1 ] == '\t' ) ) i--;
      out[ i ] = 0;
      return i > 0;
    }
    while ( *e ) e++;
    e++;
  }
  return 0;
}

/* What COMRADE takes from an mTCP configuration file. */
typedef struct {
  uint32_t ip, mask, gw;
  uint32_t dns;        /* NAMESERVER */
  uint8_t  pkt;
  uint8_t  dhcp;       /* mTCP's DHCP client wrote the address (a lease) */
} mtcp_cfg;

/* One "KEYWORD value" line of the file. */
static void mtcp_line( char *k, mtcp_cfg *m )
{
  char         *v, *e;
  const char   *q;
  unsigned long x;
  uint32_t      a;
  while ( *k == ' ' || *k == '\t' ) k++;
  for ( v = k; *v && *v != ' ' && *v != '\t'; v++ ) ;
  if ( *v ) *v++ = 0;
  while ( *v == ' ' || *v == '\t' ) v++;
  for ( e = v; *e && *e != ' ' && *e != '\t'; e++ ) ;
  *e = 0;
  if ( opt_is( k, "packetint", 1 ) ) {
    if ( v[0] == '0' && lower( v[1] ) == 'x' ) v += 2;
    if ( num_arg( v, 16, 0x60, 0x80, &x ) ) m->pkt = (uint8_t)x;
  }
  else if ( opt_is( k, "ipaddr", 1 ) || opt_is( k, "netmask", 1 ) || opt_is( k, "gateway", 1 ) ||
            opt_is( k, "nameserver", 1 ) ) {
    q = parse_ip( v, &a );
    if ( !q || *q ) return;
    if ( opt_is( k, "nameserver", 1 ) ) m->dns = a;
    else if ( opt_is( k, "ipaddr", 1 ) ) m->ip = a;
    else if ( opt_is( k, "netmask", 1 ) ) m->mask = a;
    else m->gw = a;
  }
  else if ( opt_is( k, "dhcpver", 1 ) || opt_is( k, "lease_time", 1 ) ) m->dhcp = 1;
}

/* Read the file MTCPCFG names.  0 if the variable is not set; -1 (having
   said so) if the file cannot be read. */
static int mtcp_read( unsigned psp, mtcp_cfg *m, char *path, unsigned pathsize )
{
  char     buf[ 128 ], line[ 100 ];
  int      h;
  unsigned n, i, k = 0;
  if ( !env_get( psp, "mtcpcfg", path, pathsize ) ) return 0;
  if ( _dos_open( path, 0, &h ) ) {
    say( "COMRADE: cannot read %s (MTCPCFG); not using it.\n", path );
    return -1;
  }
  while ( !_dos_read( h, (void __far *)buf, sizeof( buf ), &n ) && n )
    for ( i = 0; i < n; i++ ) {
      if ( buf[ i ] == '\r' || buf[ i ] == '\n' ) { line[ k ] = 0; mtcp_line( line, m ); k = 0; }
      else if ( k < sizeof( line ) - 1 ) line[ k++ ] = buf[ i ];
    }
  line[ k ] = 0;
  mtcp_line( line, m );
  _dos_close( h );
  return 1;
}

/* ------------------------------------------------------------ Windows */

/* INT 21h AX=4200h: move handle BX's file pointer to CX:DX.  1 if it went. */
extern int dos_seek( int h, unsigned hi, unsigned lo );
#pragma aux dos_seek =      \
  "mov ax,0x4200"           \
  "int 0x21"                \
  "mov ax,0"                \
  "jc  short fail"          \
  "inc ax"                  \
  "fail:"                   \
  parm [bx] [cx] [dx]       \
  modify [ax dx]            \
  value [ax];

/* The full path this program was started from: DOS 3+ puts it after the
   environment's strings.  It stays where it is (the environment is kept). */
static const char __far *own_path( unsigned psp )
{
  unsigned          seg = PEEKW( psp, 0x2C );
  const char __far *e   = (const char __far *)MK_FP( seg, 0 );
  unsigned          i   = 0;
  if ( !seg ) return 0;
  while ( e[ i ] || e[ i + 1 ] ) if ( ++i > 0x7FF0u ) return 0;
  i += 2;
  if ( *(const uint16_t __far *)( e + i ) != 1 || !e[ i + 2 ] ) return 0;
  return e + i + 2;
}

/* Does that file carry COMRADE's Windows device after the DOS program (an
   "LE" image where the EXE header says the new header is)? */
static int has_device( const char __far *path )
{
  uint8_t  hdr[ 0x40 ];
  char     name[ 80 ];
  int      h, ok = 0;
  unsigned n, i;
  for ( i = 0; path[ i ] && i < sizeof( name ) - 1; i++ ) name[ i ] = path[ i ];
  name[ i ] = 0;
  if ( path[ i ] || _dos_open( name, 0, &h ) ) return 0;
  if ( !_dos_read( h, (void __far *)hdr, sizeof( hdr ), &n ) && n == sizeof( hdr )
       && hdr[ 0 ] == 'M' && hdr[ 1 ] == 'Z'
       && dos_seek( h, *(uint16_t *)( hdr + 0x3E ), *(uint16_t *)( hdr + 0x3C ) )
       && !_dos_read( h, (void __far *)hdr, 2, &n ) && n == 2
       && hdr[ 0 ] == 'L' && hdr[ 1 ] == 'E' )
    ok = 1;
  _dos_close( h );
  return ok;
}

static int fail( const char *what, const char *arg, const char *hint )
{
  say( "COMRADE: bad %s '%s' (%s)\n", what, arg, hint );
  return 1;
}

int main( void )
{
  char          cmd[ 128 ];
  char         *argv[ MAX_ARGS ];
  int           argc;
  int           com  = 1;                          /* 1..4, or 0 = custom /base */
  unsigned      base = 0;                          /* 0 = from /comN */
  int           irq  = -1;                         /* -1 = from /comN */
  unsigned long baud = 115200UL;
  unsigned long v;
  unsigned      psp, paras, top, keep;
  uint16_t      divisor;
  const char   *q;
  int           i, e;
  int           unload = 0, replace = 0, baudSet = 0, portSet = 0, nolz = 1, status = 0;
  int           nowin = 0, netwin = 0;
  unsigned      wbuf = 0;                          /* /win with serial: the network link's parse buffer */
  int           serial = 1, net = 0, addrSet = 0;
  unsigned      lzseg, lzparas;
  tsr_ctl __far *old;
  uint8_t       vec;
  net_cfg       nc;
  net_mem       nm;

  /* The C startup shrinks our memory block to end at its stack, which leaves
     NET_PAD, NET_TEXT and this code (INIT_TEXT) outside it, in memory DOS
     counts as free, with DOS's header for that free block written over the
     start of NET_PAD.  Take it all back before anything else: the free block
     merges into ours again (its header becomes plain padding). */
  psp = getCurrentPSP( );
  if ( !dos_resize( psp, init_end_seg( ) - psp ) ) {
    put( "COMRADE: not enough memory.\r\n" );
    return 1;
  }
  { char *z = (char *)&nc; for ( i = 0; i < (int)sizeof( nc ); i++ ) z[ i ] = 0; }

  argc = split_args( psp, cmd, argv );
  for ( i = 0; i < argc; i++ ) {
    char *a = argv[i];
    char *next = ( i + 1 < argc ) ? argv[ i + 1 ] : 0;
    if ( ( a[0] == '/' || a[0] == '-' ) && opt_is( a + 1, "com", 0 )
         && a[4] >= '1' && a[4] <= '4' && a[5] == 0 ) {
      com = a[4] - '0';
      portSet = 1;
    }
    else if ( ( opt_is( a, "/baud", 1 ) || opt_is( a, "/b", 1 ) ) && next ) {
      if ( !num_arg( next, 10, 1, 115200UL, &baud ) ) return fail( "/baud", next, "1-115200" );
      baudSet = 1; i++;
    }
    else if ( baud_inline( a, &baud ) ) baudSet = 1;   /* /b57600, /baud:57600 */
    else if ( opt_is( a, "/base", 1 ) && next ) {
      if ( !num_arg( next, 16, 0x100, 0xFFF8, &v ) )
        return fail( "/base", next, "hex I/O address, e.g. 2E8" );
      base = (unsigned)v; portSet = 1; i++;
    }
    else if ( opt_is( a, "/irq", 1 ) && next ) {
      if ( !num_arg( next, 10, 2, 15, &v ) ) return fail( "/irq", next, "2-15" );
      irq = (int)v; portSet = 1; i++;
    }
    else if ( opt_is( a, "/listen", 1 ) && next ) {
      if ( !num_arg( next, 10, 1, 65535UL, &v ) ) return fail( "/listen", next, "a TCP port, 1-65535" );
      nc.port = (uint16_t)v; nc.peer = 0; net = 1; i++;
    }
    else if ( opt_is( a, "/connect", 1 ) && ( !next || next[0] == '/' ) ) {
      /* Nothing given: Syslop's gateway (pair it with /ID CODE). */
      static const char dflt[] = "syslop.ai";
      unsigned k;
      for ( k = 0; k < sizeof( dflt ); k++ ) nc.host[ k ] = dflt[ k ];
      nc.peer = 0; nc.port = 2323; net = 1;
    }
    else if ( opt_is( a, "/connect", 1 ) && next ) {
      /* A.B.C.D:PORT, or HOST:PORT (looked up with DNS once there's an address) */
      nc.host[0] = 0;
      q = parse_ip( next, &nc.peer );
      if ( !q || *q != ':' || !nc.peer ) {
        unsigned k = 0;
        nc.peer = 0;
        for ( q = next; *q && *q != ':'; q++ ) {
          char c = lower( *q );
          if ( k >= NET_HOST_MAX - 1 ||
               !( ( c >= 'a' && c <= 'z' ) || ( c >= '0' && c <= '9' ) || c == '-' || c == '.' ) ) break;
          nc.host[ k++ ] = c;
        }
        nc.host[ k ] = 0;
        if ( *q != ':' || !k ) return fail( "/connect", next, "A.B.C.D:PORT or HOST:PORT" );
      }
      if ( !num_arg( q + 1, 10, 1, 65535UL, &v ) ) return fail( "/connect", next, "A.B.C.D:PORT or HOST:PORT" );
      nc.port = (uint16_t)v; net = 1; i++;
    }
    else if ( opt_is( a, "/id", 1 ) && next ) {
      unsigned k;
      for ( k = 0; next[ k ]; k++ ) {
        char c = next[ k ];
        if ( c >= 'a' && c <= 'z' ) c = (char)( c - 32 );
        if ( k >= NET_ID_MAX - 1 || !( ( c >= 'A' && c <= 'Z' ) || ( c >= '0' && c <= '9' ) ) )
          return fail( "/id", next, "the pairing code, letters and digits" );
        nc.id[ k ] = c;
      }
      nc.id[ k ] = 0;
      i++;
    }
    else if ( opt_is( a, "/dns", 1 ) && next ) {
      q = parse_ip( next, &nc.dns );
      if ( !q || *q ) return fail( "/dns", next, "A.B.C.D" );
      i++;
    }
    else if ( ( opt_is( a, "/ip", 1 ) || opt_is( a, "/mask", 1 ) || opt_is( a, "/gw", 1 ) ) && next ) {
      uint32_t *dst = opt_is( a, "/ip", 1 ) ? &nc.ip : opt_is( a, "/mask", 1 ) ? &nc.mask : &nc.gw;
      q = parse_ip( next, dst );
      if ( !q || *q ) return fail( a, next, "A.B.C.D" );
      addrSet = 1; i++;
    }
    else if ( opt_is( a, "/pkt", 1 ) && next ) {
      if ( !num_arg( next, 16, 0x60, 0x80, &v ) ) return fail( "/pkt", next, "hex interrupt, 60-80" );
      nc.pktInt = (uint8_t)v; addrSet = 1; i++;
    }
    else if ( opt_is( a, "/u", 1 ) ) unload = 1;
    else if ( opt_is( a, "/r", 1 ) ) replace = 1;
    else if ( opt_is( a, "/s", 1 ) ) status = 1;
    else if ( opt_is( a, "/lz", 1 ) ) nolz = 0;
    else if ( opt_is( a, "/nolz", 1 ) ) nolz = 1;        /* the old default's off switch: still taken */
    else if ( opt_is( a, "/nowin", 1 ) ) nowin = 1;
    else if ( opt_is( a, "/win", 1 ) ) netwin = 1;
    else if ( opt_is( a, "/?", 1 ) || opt_is( a, "-h", 1 ) ) { usage( ); return 0; }
    else {
      say( "COMRADE: unknown option '%s'\n", a );
      usage( );
      return 1;
    }
  }
  if ( netwin && !net ) {
    say( "COMRADE: /win goes with /listen or /connect\n  (it leaves that connection to Windows' own TCP/IP)\n" );
    return 1;
  }
  if ( netwin && ( addrSet || nowin ) ) {
    say( nowin ? "COMRADE: /win and /nowin do not go together\n"
               : "COMRADE: /ip, /mask, /gw, /dns and /pkt are for a packet driver; with /win the\n  network is Windows' own\n" );
    return 1;
  }
  if ( net && !netwin && !addrSet ) {
    /* No /ip, /mask, /gw or /pkt: take them from mTCP's configuration, if
       there is one -- but not an address mTCP's DHCP client leased, which may
       have run out: ask DHCP afresh instead. */
    mtcp_cfg m;
    char     path[ 80 ];
    { char *z = (char *)&m; for ( i = 0; i < (int)sizeof( m ); i++ ) z[ i ] = 0; }
    if ( mtcp_read( psp, &m, path, sizeof( path ) ) > 0 ) {
      say( "COMRADE: mTCP settings from %s\n", path );
      if ( m.pkt ) { nc.pktInt = m.pkt; say( "  Packet driver  INT %02Xh\n", m.pkt ); }
      if ( m.ip && m.mask && !m.dhcp ) {
        nc.ip = m.ip; nc.mask = m.mask; nc.gw = m.gw;
        say( "  Address        " ); say_ip( m.ip ); say( "\n" );
      }
      else if ( m.ip ) say( "  Address        a DHCP lease there: asking DHCP again\n" );
      if ( m.dns && !nc.dns && nc.host[0] ) { nc.dns = m.dns; say( "  Name server    " ); say_ip( m.dns ); say( "\n" ); }
      if ( !m.pkt && !m.ip && !( m.dns && nc.host[0] ) ) say( "  (nothing there to use)\n" );
    }
  }
  if ( nc.id[0] && !( net && ( nc.peer || nc.host[0] ) ) ) {
    say( "COMRADE: /id goes with /connect\n  (it is the pairing code for the gateway COMRADE connects to)\n" );
    return 1;
  }
  if ( netwin ) {
    /* The network left to Windows: no packet driver, no stack of ours.  The
       settings stay with the resident part (win_blk), and COMRADE's device
       makes the connection through Windows' TCP/IP once Windows runs. */
    serial = portSet;
    net = 0;
  }
  if ( net ) {
    serial = portSet;                             /* serial too only if asked */
    if ( nc.ip && !nc.mask ) nc.mask = 0x00FFFFFFUL;    /* 255.255.255.0 */
    if ( !nc.ip && ( nc.mask || nc.gw ) ) {
      say( "COMRADE: /mask and /gw need /ip\n  (or leave all three out for DHCP)\n" );
      return 1;
    }
  }

  old = tsr_find( );
  if ( status ) {
    if ( !old ) { say( "COMRADE is not resident.\n" ); return 1; }
    say( "COMRADE is resident.\n" );
    show_status( old );
    return 0;
  }
  if ( unload ) {
    if ( !old ) { say( "COMRADE is not resident.\n" ); return 1; }
    base = old->uartBase;
    e = ( TSR_HAS_SERIAL( old ) ? 1 : 0 ) | ( TSR_HAS_NET( old ) ? 2 : 0 );
    if ( tsr_unload( old, &vec ) ) {
      say( "Cannot unload: INT %02Xh was hooked by another program after COMRADE.\n", vec );
      return 1;
    }
    say( "COMRADE unloaded" );
    if ( e & 1 ) { say( " from " ); say_port( base ); }
    say( e == 3 ? " and the network.\n" : e == 2 ? " (network).\n" : ".\n" );
    return 0;
  }
  if ( old && !net && !portSet && !replace && TSR_HAS_NET( old ) ) {
    /* A network copy is resident and nothing new was asked for. */
    if ( TSR_HAS_SERIAL( old ) ) (void)tsr_rearm( old, old->divisor );
    say( "COMRADE already resident%s.\n", TSR_HAS_SERIAL( old ) ? " (serial re-armed)" : "" );
    show_status( old );
    return 0;
  }
  if ( old && !portSet && TSR_HAS_SERIAL( old ) ) {   /* keep what was not given */
    base = old->uartBase;
    com  = com_number( base );
    if ( !com ) com = 1;                          /* custom: cleared again below */
    if ( irq < 0 ) irq = old->uartIrq;
  }
  if ( base == 0 ) base = com_base[ com - 1 ];
  else if ( base != com_base[ com - 1 ] ) com = 0;   /* custom address: not a COMn */
  if ( irq < 0 ) irq = com_irq[ ( com ? com : 1 ) - 1 ];
  if ( irq == 2 ) irq = 9;                          /* AT: IRQ2 is cascaded, arrives as IRQ9 */
  divisor = (uint16_t)( 115200UL / baud );
  if ( divisor == 0 ) divisor = 1;
  if ( old && !baudSet && old->divisor ) {
    divisor = old->divisor;
    baud    = 115200UL / divisor;
  }

  if ( serial && !uart_present( base ) ) {
    say( "COMRADE: no UART found at %Xh -- check /com, /base (card enabled?)\n", base );
    return 1;
  }
  if ( net && !net_code_ok( ) ) {                 /* see NET_PAD in netisr.asm */
    say( "COMRADE: network code damaged at startup -- not installing.\n" );
    return 1;
  }

  if ( netwin ) {
    const char __far *me = own_path( psp );
    if ( !me || !has_device( me ) ) {
      say( "COMRADE: /win needs COMRADE's Windows device, and this file has none.\n" );
      return 1;
    }
  }
  if ( old && !replace && !net && !netwin && !TSR_HAS_NET( old ) && TSR_HAS_SERIAL( old )
       && old->uartBase == base && old->uartIrq == irq ) {
    if ( tsr_rearm( old, divisor ) )
      say( "Warning: INT %02Xh was hooked by another program after COMRADE.\n", old->uartVec );
    say( "COMRADE already resident: " ); say_port( base );
    say( " re-armed at %lu baud.\n", baud );
    return 0;
  }
  if ( old ) {                                    /* /R, or another configuration */
    if ( tsr_unload( old, &vec ) ) {
      say( "Cannot replace: INT %02Xh was hooked by another program after COMRADE.\n", vec );
      return 1;
    }
    say( "Resident COMRADE unloaded.\n" );
  }

  /* What this copy keeps: up to the startup stack, or with TCP through
     NET_TEXT (and with TCP + serial the network buffers after it). */
  top  = psp + PEEKW( psp - 1, 3 );               /* end of our memory block */
  keep = !net ? dgroup( ) + ( _STACKLOW + 15u ) / 16u
       : serial ? net_end_seg( ) + ( NET_WS_BYTES + 15u ) / 16u
       : net_end_seg( );
  if ( netwin && serial ) {
    /* With serial too, the network link's parse buffer is the startup stack
       (dead once resident), kept as far as it is needed. */
    unsigned long st = (unsigned long)dgroup( ) * 16UL + _STACKLOW;
    unsigned long pd = (unsigned long)net_pad_seg( ) * 16UL;
    wbuf = pd - st > NET_INBUF_MAX ? (unsigned)NET_INBUF_MAX : (unsigned)( pd - st );
    keep = dgroup( ) + ( _STACKLOW + wbuf + 15u ) / 16u;
  }

  if ( net ) {
    nm.txf = (uint8_t __far *)MK_FP( net_pad_seg( ), 0 );
    if ( serial ) {
      /* The receive ring is live from now on (DHCP), but its place after
         NET_TEXT is still this code, INIT_TEXT: it starts after INIT_TEXT and
         moves down just before going resident. */
      unsigned tmp = init_end_seg( );
      unsigned need = tmp + ( NET_RXRING + 15u ) / 16u;
      if ( need < keep ) need = keep;
      if ( need > top && !dos_resize( psp, need - psp ) ) {
        say( "COMRADE: not enough memory for the network buffers.\n" );
        return 1;
      }
      nm.rxring  = (uint8_t __far *)MK_FP( tmp, 0 );
      nm.sndring = (uint8_t __far *)MK_FP( net_end_seg( ), NET_RXRING );
      nm.sndsize = NET_SNDRING;
    } else {
      unsigned n;
      uint8_t __far *tx = serial_tx_buffer( &n );   /* 8 KB, idle without serial */
      nm.rxring  = tx;
      nm.sndring = tx + NET_RXRING;
      nm.sndsize = n - NET_RXRING;
    }
    nm.rxsize = NET_RXRING;
    e = net_open( &nc, &nm );
    if ( e ) {
      say( "COMRADE: %s.\n", net_error( e ) );
      if ( !serial ) return 1;
      /* With a serial line asked for too, that one alone is better than no
         COMRADE at all: Windows 95's network setup, for one, takes a packet
         driver's line out of AUTOEXEC.BAT without asking. */
      say( "COMRADE: going on with the serial line alone.\n" );
      net  = 0;
      keep = dgroup( ) + ( _STACKLOW + 15u ) / 16u;
    } else say( "COMRADE: packet driver at INT %02Xh.\n", net_pkt_int( ) );
  }

  if ( serial ) {
    say( "COMRADE: serial on " ); say_port( base );
    say( " (%Xh, IRQ %d), %lu baud.\n", base, irq, baud );
    g_serial_on = 1;
    serial_install( base, (uint8_t)irq, divisor );
    kick_install( base );
  }
  resident_setup( psp );
  if ( !nowin ) {
    /* Windows: name our own file as a device for it to load (isr.asm). */
    const char __far *me = own_path( psp );
    if ( me && has_device( me ) ) {
      win_install( me, serial ? base : 0, psp );
      say( "COMRADE: stays reachable in Windows (386 enhanced mode).\n" );
      if ( netwin ) {
        unsigned k;
        win_blk.net   = ( nc.peer || nc.host[0] ) ? 2 : 1;
        win_blk.nport = nc.port;
        win_blk.npeer = nc.peer;
        for ( k = 0; k < sizeof( win_blk.nid ); k++ ) win_blk.nid[ k ] = nc.id[ k ];
        for ( k = 0; k < sizeof( win_blk.nhost ); k++ ) win_blk.nhost[ k ] = nc.host[ k ];
        g_net_win = 1;
      }
    }
  }

  if ( net ) {
    uint32_t t0, ip, mask, gw, lease;
    g_net_on = 1;
    {
      uint8_t nv = net_irq_vec( );                /* (asked before the timer can be in the driver too) */
      core_timer_install( );                      /* the stack runs from here on, */
      if ( nv ) {                                 /* and behind the card's own interrupt: the driver names it, */
        core_nic_hook( nv );
        net_irq_known( );
      }                                           /* or its first frame shows it (net.cpp, nic_find) */
    }
    if ( net_dhcp_state( ) == NETD_WAITING ) {
      say( "COMRADE: waiting for DHCP..." );
      t0 = core_ticks( );
      while ( net_dhcp_state( ) == NETD_WAITING && core_ticks( ) - t0 < 15u * 18u ) ;
      say( net_dhcp_state( ) == NETD_WAITING ? " no answer yet.\n  Going resident; still asking.\n"
                                            : " done.\n" );
    }
    net_addr( &ip, &mask, &gw, &lease );
    if ( ip ) {
      say( "  Address      " ); say_ip( ip ); say( "\n" );
      say( "  Mask         " ); say_ip( mask ); say( "\n" );
      if ( gw ) { say( "  Gateway      " ); say_ip( gw ); say( "\n" ); }
      if ( net_dhcp_state( ) == NETD_BOUND ) say( "  Lease        %lu s\n", lease );
    }
    if ( nc.host[0] ) {
      say( "COMRADE: looking up %s...", nc.host );
      t0 = core_ticks( );
      while ( !net_peer( ) && core_ticks( ) - t0 < 10u * 18u ) ;
      if ( net_peer( ) ) { say( " " ); say_ip( net_peer( ) ); say( "\n" ); }
      else say( net_dns_server( ) ? " no answer yet.\n  Going resident; still asking.\n"
                                  : " no name server.\n  DHCP gave none: add /dns A.B.C.D\n" );
    }
  }
  resident_announce( );
  tsr_publish( psp, divisor );

  /* The compressor's workspace (tables + scratch) goes right after what is
     kept, in the same block (grown if need be), with /LZ. */
  lzseg   = keep;
  lzparas = ( LZSS_TABLE_BYTES + RESIDENT_CBUF_BYTES + 15u ) / 16u;
  tsr_free_install_blocks( psp );     /* first: they may sit right above us */
  if ( !nolz && lzseg + lzparas > psp + PEEKW( psp - 1, 3 ) )
    (void)dos_resize( psp, lzseg + lzparas - psp );   /* grow into free memory */
  if ( !nolz && lzseg + lzparas > psp + PEEKW( psp - 1, 3 ) ) {
    say( "Not enough memory for compression: running without it.\n" );
    nolz = 1;
  }
  paras = lzseg - psp + ( nolz ? 0 : lzparas );
  say( "COMRADE resident (~%u KB%s).", (unsigned)( ( paras + 63 ) / 64 ),
       nolz ? "" : ", compressing replies" );
  if ( serial && !net ) say( " Listening on %Xh IRQ %d.", base, irq );
  say( "\n" );
  if ( netwin ) {
    say( "  Network left to Windows: once Windows 95 runs with its TCP/IP, COMRADE\n" );
    if ( nc.host[0] ) say( "  connects to %s:%u from there", nc.host, nc.port );
    else if ( nc.peer ) { say( "  connects to " ); say_ip( nc.peer ); say( ":%u from there", nc.port ); }
    else say( "  listens on TCP port %u there", nc.port );
    say( nc.id[0] ? " (pairing code %s).\n" : ".\n", nc.id );
    if ( !serial ) say( "  Nothing reaches this PC before that: no serial line was asked for.\n" );
  }
  if ( net ) {
    if ( nc.host[0] ) say( "  Connecting to %s:%u\n", nc.host, nc.port );
    else if ( nc.peer ) { say( "  Connecting to " ); say_ip( nc.peer ); say( ":%u\n", nc.port ); }
    else say( "  Listening on TCP port %u\n", nc.port );
    if ( serial ) { say( "  Listening on " ); say_port( base ); say( " too\n" ); }
    if ( nc.id[0] ) say( "  Pairing code %s: COMRADE /S shows if it was accepted.\n", nc.id );
  }

  /* Close stdin/out/err/aux/prn: going resident closes no handles, so the
     copy would hold their file-table entries -- a "> COM2" or "> LOG.TXT"
     redirection's for good, and every reinstall another (FILES=8 runs out:
     "Cannot execute").  Nothing resident writes to them.  No output after this. */
  for ( i = 0; i < 5; i++ ) _dos_close( i );

  /* Hand the dropped part over (it holds this code, and the startup stack we
     are running on) with interrupts off, and go resident at once: INT 21h
     switches to DOS's own stack before it enables interrupts again. */
  _disable( );
  if ( !nolz ) {
    lzss_set_tables( MK_FP( lzseg, 0 ) );
    resident_set_cbuf( (uint8_t __far *)MK_FP( lzseg, LZSS_TABLE_BYTES ) );
  }
  if ( net ) {
    if ( serial ) {
      unsigned long st = (unsigned long)dgroup( ) * 16UL + _STACKLOW;
      unsigned long pd = (unsigned long)net_pad_seg( ) * 16UL;
      net_move_rx( (uint8_t __far *)MK_FP( net_end_seg( ), 0 ), NET_RXRING );
      resident_set_net_inbuf( (uint8_t __far *)MK_FP( dgroup( ), _STACKLOW ),
                              pd - st > NET_INBUF_MAX ? (unsigned)NET_INBUF_MAX : (unsigned)( pd - st ) );
    } else {
      /* Without serial too: the startup stack lies below the network code,
         so it is kept anyway, and is the larger buffer. */
      unsigned long st = (unsigned long)dgroup( ) * 16UL + _STACKLOW;
      unsigned long pd = (unsigned long)net_pad_seg( ) * 16UL;
      resident_set_net_inbuf( (uint8_t __far *)MK_FP( dgroup( ), _STACKLOW ),
                              pd - st > NET_INBUF_MAX ? (unsigned)NET_INBUF_MAX : (unsigned)( pd - st ) );
    }
    net_start( );
  }
  if ( netwin ) {
    if ( serial ) resident_set_net_inbuf( (uint8_t __far *)MK_FP( dgroup( ), _STACKLOW ), wbuf );
    else {
      unsigned n;
      uint8_t __far *p = resident_serial_inbuf( &n );   /* idle without serial */
      resident_set_net_inbuf( p, n );
    }
  }
  dos_keep( paras );
  return 0;   /* not reached */
}
