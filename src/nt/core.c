/*
   core.c - COMRADE's protocol, for the Windows NT agent.

   The same protocol as the DOS agent (src/resident.cpp), not one like it:
   frames [0xAB][type][reqId:2][len:2][payload][crc16:2], the same opcodes
   and payload layouts (doc/PROTOCOL.md), answers on the link the request
   came in on, big answers LZSS-packed with COMP_FLAG.  What differs is who
   does the work: os_* (core.h), which on NT is Win32 and the kernel driver.

   One caller at a time: the system layer holds its lock around core_feed,
   core_hello and core_console_put.
*/

#include <string.h>
#include "core.h"

#define SYNC          0xAB
#define COMPRESS_MIN  48u
#define FRAME_GAP_MS  5000u      /* a serial frame cut off this long ago is dropped */

static uint8_t  outbuf[ OUTBUF_SZ + 16 ];
static uint8_t  cbuf[ OUTBUF_SZ + 16 ];

typedef struct { uint8_t buf[ INBUF_SZ ]; unsigned len; uint32_t last; } linkbuf;
static linkbuf  g_lb[ LINK_COUNT ];
static int      g_link = LINK_SERIAL;
static uint32_t g_answered = 0;

/* ------------------------------------------------------------ LE accessors */

static unsigned rd16( const uint8_t *p ) { return (unsigned)p[0] | ( (unsigned)p[1] << 8 ); }
static uint32_t rd32( const uint8_t *p )
{
  return (uint32_t)p[0] | ( (uint32_t)p[1] << 8 ) | ( (uint32_t)p[2] << 16 ) | ( (uint32_t)p[3] << 24 );
}
static void wr16( uint8_t *p, unsigned v ) { p[0] = (uint8_t)v; p[1] = (uint8_t)( v >> 8 ); }
static void wr32( uint8_t *p, uint32_t v )
{
  p[0] = (uint8_t)v; p[1] = (uint8_t)( v >> 8 ); p[2] = (uint8_t)( v >> 16 ); p[3] = (uint8_t)( v >> 24 );
}

/* CRC-16-CCITT, poly 0x1021, init 0xFFFF: comrade/protocol.py crc16(). */
static uint16_t crc16( const uint8_t *p, unsigned n )
{
  uint16_t crc = 0xFFFF;
  unsigned i, b;
  for ( i = 0; i < n; i++ ) {
    crc ^= (uint16_t)( (uint16_t)p[i] << 8 );
    for ( b = 0; b < 8; b++ )
      crc = ( crc & 0x8000 ) ? (uint16_t)( ( crc << 1 ) ^ 0x1021 ) : (uint16_t)( crc << 1 );
  }
  return crc;
}

/* ------------------------------------------------------------ LZSS
   src/lzss.cpp's encoder (window 4096, matches 3..18, flag bit 1 = literal),
   with tables for a whole answer frame. */

#define LZ_WIN       4096u
#define LZ_MINM      3u
#define LZ_MAXM      18u
#define LZ_HSIZE     4096u
#define LZ_MAXCHAIN  16

static int32_t lz_head[ LZ_HSIZE ];
static int32_t lz_prev[ OUTBUF_SZ + 16 ];

static unsigned h3( const uint8_t *p )
{
  return ( ( (unsigned)p[0] << 8 ) ^ ( (unsigned)p[1] << 4 ) ^ (unsigned)p[2] ) & ( LZ_HSIZE - 1u );
}

static unsigned lzss_compress( const uint8_t *src, unsigned slen, uint8_t *dst, unsigned dcap )
{
  unsigned di = 0, i = 0, k;

  if ( slen > OUTBUF_SZ ) return 0;
  for ( k = 0; k < LZ_HSIZE; k++ ) lz_head[k] = -1;

  while ( i < slen ) {
    unsigned flagPos, flags = 0;
    int bit;

    if ( di >= dcap ) return 0;
    flagPos = di; dst[ di++ ] = 0;

    for ( bit = 0; bit < 8 && i < slen; bit++ ) {
      unsigned bestLen = 0, bestDist = 0;

      if ( i + LZ_MINM <= slen ) {
        int32_t  cand  = lz_head[ h3( src + i ) ];
        int      chain = LZ_MAXCHAIN;
        unsigned lo    = ( i > LZ_WIN ) ? ( i - LZ_WIN ) : 0;
        while ( cand >= 0 && (unsigned)cand >= lo && chain-- > 0 ) {
          if ( src[ cand + bestLen ] == src[ i + bestLen ] ) {
            unsigned l = 0;
            while ( l < LZ_MAXM && i + l < slen && src[ cand + l ] == src[ i + l ] ) l++;
            if ( l > bestLen ) {
              bestLen = l; bestDist = i - (unsigned)cand;
              if ( l == LZ_MAXM ) break;
            }
          }
          cand = lz_prev[ cand ];
        }
      }

      if ( bestLen >= LZ_MINM ) {
        unsigned d = bestDist - 1, e = i + bestLen;
        if ( di + 2 > dcap ) return 0;
        dst[ di++ ] = (uint8_t)( d & 0xFF );
        dst[ di++ ] = (uint8_t)( ( ( d >> 8 ) << 4 ) | ( bestLen - LZ_MINM ) );
        while ( i < e ) {
          if ( i + LZ_MINM <= slen ) {
            unsigned h = h3( src + i );
            lz_prev[ i ] = lz_head[ h ]; lz_head[ h ] = (int32_t)i;
          }
          i++;
        }
      } else {
        if ( di + 1 > dcap ) return 0;
        flags |= ( 1u << bit );
        dst[ di++ ] = src[ i ];
        if ( i + LZ_MINM <= slen ) {
          unsigned h = h3( src + i );
          lz_prev[ i ] = lz_head[ h ]; lz_head[ h ] = (int32_t)i;
        }
        i++;
      }
    }
    dst[ flagPos ] = (uint8_t)flags;
  }
  return di;
}

/* ------------------------------------------------------------ frame out */

#define PAY  ( outbuf + 6 )

/* The payload is already at outbuf+6. */
static void send_payload( uint8_t op, unsigned reqId, unsigned plen )
{
  uint16_t crc;

  if ( plen >= COMPRESS_MIN ) {
    unsigned clen = lzss_compress( PAY, plen, cbuf, plen );
    if ( clen && clen + 2 < plen ) {
      wr16( PAY, plen );
      memcpy( PAY + 2, cbuf, clen );
      plen = 2 + clen;
      op |= COMP_FLAG;
    }
  }
  outbuf[0] = SYNC;
  outbuf[1] = op;
  wr16( outbuf + 2, reqId );
  wr16( outbuf + 4, plen );
  crc = crc16( outbuf + 1, 5 + plen );
  outbuf[ 6 + plen ] = (uint8_t)( crc & 0xFF );
  outbuf[ 7 + plen ] = (uint8_t)( crc >> 8 );
  os_link_tx( g_link, outbuf, 8 + plen );
}

uint8_t *core_pay( void ) { return PAY; }
void core_send( uint8_t op, unsigned reqId, unsigned plen ) { send_payload( op, reqId, plen ); }
int core_link( void ) { return g_link; }

/* An event: nobody asked, so reqId 0, and on the link it belongs to.  Sent as
   it is: it is short, and the request in hand (if any) has had its answer. */
void core_send_event( int link, unsigned plen )
{
  int      was = g_link;
  uint16_t crc;
  outbuf[0] = SYNC;
  outbuf[1] = OP_WIN_EVENT_IS;
  wr16( outbuf + 2, 0 );
  wr16( outbuf + 4, plen );
  crc = crc16( outbuf + 1, 5 + plen );
  outbuf[ 6 + plen ] = (uint8_t)( crc & 0xFF );
  outbuf[ 7 + plen ] = (uint8_t)( crc >> 8 );
  g_link = link;
  os_link_tx( link, outbuf, 8 + plen );
  g_link = was;
}

static void send_error( unsigned reqId, uint8_t code )
{
  PAY[0] = code; PAY[1] = 0; PAY[2] = 0;
  send_payload( OP_ERROR, reqId, 3 );
}

static void send_status( uint8_t op, unsigned reqId, uint8_t st )
{
  PAY[0] = st;
  send_payload( op, reqId, 1 );
}

static void send_hello( unsigned reqId )
{
  uint8_t *p = PAY;
  os_info_t inf;
  unsigned ml;

  memset( &inf, 0, sizeof( inf ) );
  os_info( &inf );
  ml = (unsigned)strlen( inf.machine );
  p[0] = PROTO_VER; p[1] = 80; p[2] = 25;
  wr16( p + 3, CHUNK_MAX );
  wr16( p + 5, ml );
  memcpy( p + 7, inf.machine, ml );
  p += 7 + ml;
  /* flags | ip | peer | port, as the DOS agent has them */
  p[0] = (uint8_t)( 1 | ( inf.net_on ? 2 : 0 ) | ( inf.serial_on ? 4 : 0 )
                      | ( inf.net_connected ? 8 : 0 ) | ( inf.net_paired ? 16 : 0 ) );
  memcpy( p + 1, inf.ip, 4 );
  memcpy( p + 5, inf.peer, 4 );
  wr16( p + 9, inf.port );
  /* Windows: NT, and its version */
  p[11] = WIN_MODE_NT;
  wr16( p + 12, inf.version );
  send_payload( OP_HELLO, reqId, 7 + ml + 14 );
}

/* ------------------------------------------------------------ the console
   What the agent's command shell says, kept as the DOS agent keeps what DOS
   writes to the console: a ring, read by a count of bytes ever captured.
   The same bytes also draw an 80x25 text screen, which is what SCREEN_GET
   shows (the shell's last lines; the desktop is WIN_GRAB's). */

static uint8_t  ring[ RING_SZ ];
static uint32_t ringHead = 0;

#define SCOLS 80
#define SROWS 25
static uint8_t  scr[ SROWS ][ SCOLS ];
static unsigned scrCol = 0, scrRow = 0;

static void scr_scroll( void )
{
  memmove( scr[0], scr[1], ( SROWS - 1 ) * SCOLS );
  memset( scr[ SROWS - 1 ], ' ', SCOLS );
}

static void scr_newline( void )
{
  if ( scrRow + 1 < SROWS ) scrRow++; else scr_scroll( );
}

static void scr_put( uint8_t c )
{
  switch ( c ) {
    case '\r': scrCol = 0; break;
    case '\n': scr_newline( ); break;
    case '\b': if ( scrCol ) scrCol--; break;
    case '\t': do { scr_put( ' ' ); } while ( scrCol & 7 ); break;
    case 7:    break;
    default:
      if ( scrCol >= SCOLS ) { scrCol = 0; scr_newline( ); }
      scr[ scrRow ][ scrCol++ ] = c;
  }
}

void core_console_put( const uint8_t *p, unsigned n )
{
  unsigned i;
  for ( i = 0; i < n; i++ ) {
    ring[ ringHead & ( RING_SZ - 1u ) ] = p[i];
    ringHead++;
    scr_put( p[i] );
  }
}

static void emit_console( unsigned reqId, const uint8_t *p, unsigned plen )
{
  uint32_t since, head = ringHead, lo, start;
  unsigned maxlen, n, i;
  uint8_t  ov = 0;

  if ( plen < 6 ) { send_error( reqId, ST_BAD_ARGS ); return; }
  since = rd32( p ); maxlen = rd16( p + 4 );
  if ( maxlen > CHUNK_MAX ) maxlen = CHUNK_MAX;
  lo = ( head > RING_SZ ) ? ( head - RING_SZ ) : 0;
  start = since;
  if ( start > head ) start = head;
  if ( start < lo ) { start = lo; ov = 1; }
  n = ( head - start > maxlen ) ? maxlen : (unsigned)( head - start );
  for ( i = 0; i < n; i++ ) PAY[ 11 + i ] = ring[ ( start + i ) & ( RING_SZ - 1u ) ];
  wr32( PAY, start ); wr32( PAY + 4, start + n ); PAY[8] = ov; wr16( PAY + 9, n );
  send_payload( OP_CONSOLE_DATA, reqId, 11 + n );
}

static void emit_screen( unsigned reqId )
{
  uint8_t *p = PAY;
  unsigned r, c;
  p[0] = 3; p[1] = SCOLS; p[2] = SROWS;
  p[3] = (uint8_t)( scrCol < SCOLS ? scrCol : SCOLS - 1 ); p[4] = (uint8_t)scrRow; p[5] = 1;
  p += 6;
  for ( r = 0; r < SROWS; r++ )
    for ( c = 0; c < SCOLS; c++ ) { *p++ = scr[r][c]; *p++ = 0x07; }
  send_payload( OP_SCREEN_DATA, reqId, 6 + SROWS * SCOLS * 2 );
}

/* ------------------------------------------------------------ files */

/* [len:2][bytes] at p, with `after` bytes needed behind it.  The path's length, or -1. */
static int get_path( const uint8_t *p, unsigned plen, unsigned after, char *path )
{
  unsigned pl;
  if ( plen < 2 ) return -1;
  pl = rd16( p );
  if ( pl >= PATH_MAX_NT || plen < 2 + pl + after ) return -1;
  memcpy( path, p + 2, pl );
  path[pl] = 0;
  return (int)pl;
}

static void emit_file_read( unsigned reqId, const uint8_t *p, unsigned plen )
{
  char     path[ PATH_MAX_NT ];
  int      pl = get_path( p, plen, 6, path );
  uint32_t offset, total = 0;
  unsigned maxlen, got = 0;
  uint8_t  st;
  if ( pl < 0 ) { send_error( reqId, ST_BAD_ARGS ); return; }
  offset = rd32( p + 2 + pl );
  maxlen = rd16( p + 2 + pl + 4 );
  if ( maxlen > CHUNK_MAX ) maxlen = CHUNK_MAX;
  st = os_file_read( path, offset, maxlen, PAY + 11, &got, &total );
  PAY[0] = st; wr32( PAY + 1, total ); wr32( PAY + 5, offset ); wr16( PAY + 9, got );
  send_payload( OP_FILE_DATA, reqId, 11 + got );
}

static void emit_file_write( unsigned reqId, const uint8_t *p, unsigned plen )
{
  char     path[ PATH_MAX_NT ];
  int      pl = get_path( p, plen, 7, path );
  uint32_t offset, written = 0;
  unsigned dlen;
  uint8_t  flags, st;
  if ( pl < 0 ) { send_error( reqId, ST_BAD_ARGS ); return; }
  flags  = p[ 2 + pl ];
  offset = rd32( p + 2 + pl + 1 );
  dlen   = rd16( p + 2 + pl + 5 );
  if ( plen < 2 + (unsigned)pl + 7 + dlen ) { send_error( reqId, ST_BAD_ARGS ); return; }
  st = os_file_write( path, flags, offset, p + 2 + pl + 7, dlen, &written );
  PAY[0] = st; wr32( PAY + 1, written );
  send_payload( OP_FILE_WROK, reqId, 5 );
}

static void emit_dir_list( unsigned reqId, const uint8_t *p, unsigned plen )
{
  char     path[ PATH_MAX_NT ];
  int      pl = get_path( p, plen, 2, path );
  unsigned cnt = 0, blen;
  uint8_t  more = 0;
  if ( pl < 0 ) { send_error( reqId, ST_BAD_ARGS ); return; }
  /* as much as the DOS agent's frame holds: the bridge asks again from start + count */
  blen = os_dir_list( path, rd16( p + 2 + pl ), PAY + 3, 4200, &cnt, &more );
  wr16( PAY, cnt ); PAY[2] = more;
  send_payload( OP_DIR_DATA, reqId, 3 + blen );
}

static void emit_file_attr( unsigned reqId, const uint8_t *p, unsigned plen )
{
  char    path[ PATH_MAX_NT ];
  int     pl = get_path( p, plen, 2, path );
  uint8_t out = 0;
  if ( pl < 0 ) { send_error( reqId, ST_BAD_ARGS ); return; }
  PAY[0] = os_file_attr( path, p[ 2 + pl ], p[ 2 + pl + 1 ], &out );
  PAY[1] = out;
  send_payload( OP_FILE_ATTR_OK, reqId, 2 );
}

static void emit_file_hash( unsigned reqId, const uint8_t *p, unsigned plen )
{
  char     path[ PATH_MAX_NT ];
  uint32_t crc = 0, len = 0;
  if ( get_path( p, plen, 0, path ) < 0 ) { send_error( reqId, ST_BAD_ARGS ); return; }
  PAY[0] = os_file_hash( path, &crc, &len );
  wr32( PAY + 1, len ); wr32( PAY + 5, crc );
  send_payload( OP_FILE_HASH_OK, reqId, 9 );
}

/* ------------------------------------------------------------ memory, ports */

static void emit_mem_read( unsigned reqId, const uint8_t *p, unsigned plen )
{
  uint32_t addr;
  unsigned len;
  uint8_t  st;
  if ( plen < 6 ) { send_error( reqId, ST_BAD_ARGS ); return; }
  addr = rd32( p ); len = rd16( p + 4 );
  if ( len > CHUNK_MAX ) len = CHUNK_MAX;
  st = os_mem_read( addr, len, PAY + 7 );
  if ( st != ST_OK ) len = 0;
  PAY[0] = st; wr32( PAY + 1, addr ); wr16( PAY + 5, len );
  send_payload( OP_MEM_DATA, reqId, 7 + len );
}

static void emit_mem_write( unsigned reqId, const uint8_t *p, unsigned plen )
{
  unsigned len;
  uint8_t  st;
  if ( plen < 6 ) { send_error( reqId, ST_BAD_ARGS ); return; }
  len = rd16( p + 4 );
  if ( plen < 6 + len ) { send_error( reqId, ST_BAD_ARGS ); return; }
  st = os_mem_write( rd32( p ), len, p + 6 );
  PAY[0] = st; wr16( PAY + 1, st == ST_OK ? len : 0 );
  send_payload( OP_MEM_WROK, reqId, 3 );
}

static void emit_io_in( unsigned reqId, const uint8_t *p, unsigned plen )
{
  uint32_t v = 0;
  uint8_t  width;
  if ( plen < 3 ) { send_error( reqId, ST_BAD_ARGS ); return; }
  width = p[2];
  PAY[0] = ( width == 1 || width == 2 ) ? os_io_in( rd16( p ), width, &v ) : ST_BAD_ARGS;
  PAY[1] = width; wr32( PAY + 2, PAY[0] == ST_OK ? v : 0 );
  send_payload( OP_IO_DATA, reqId, 6 );
}

static void emit_io_out( unsigned reqId, const uint8_t *p, unsigned plen )
{
  uint8_t width;
  if ( plen < 7 ) { send_error( reqId, ST_BAD_ARGS ); return; }
  width = p[2];
  send_status( OP_IO_OK, reqId,
               ( width == 1 || width == 2 ) ? os_io_out( rd16( p ), width, rd32( p + 3 ) ) : ST_BAD_ARGS );
}

static void emit_peek( unsigned reqId, const uint8_t *p, unsigned plen )
{
  unsigned len;
  if ( plen < 6 ) { send_status( OP_WIN_PEEK_OK, reqId, ST_BAD_ARGS ); return; }
  len = rd16( p + 4 );
  if ( len > CHUNK_MAX ) len = CHUNK_MAX;
  PAY[0] = os_peek( rd32( p ), len, PAY + 1 );
  send_payload( OP_WIN_PEEK_OK, reqId, PAY[0] == ST_OK ? 1 + len : 1 );
}

static void emit_poke( unsigned reqId, const uint8_t *p, unsigned plen )
{
  if ( plen < 4 ) { send_status( OP_WIN_POKE_OK, reqId, ST_BAD_ARGS ); return; }
  send_status( OP_WIN_POKE_OK, reqId, os_poke( rd32( p ), plen - 4, p + 4 ) );
}

/* ------------------------------------------------------------ the desktop */

static void emit_win_info( unsigned reqId )
{
  os_info_t inf;
  memset( &inf, 0, sizeof( inf ) );
  os_info( &inf );
  PAY[0] = ST_OK;
  PAY[1] = NT_DEVICE;
  wr16( PAY + 2, inf.version );
  wr32( PAY + 4, 0 ); wr32( PAY + 8, 0 ); wr32( PAY + 12, 0 );   /* no VMs here: all the system VM */
  PAY[16] = (uint8_t)( WINF_PACK | WINF_CALLS | WINF_LIST | WINF_WATCH | ( inf.driver ? WINF_DRIVER : 0 ) );
  PAY[17] = 0;
  wr32( PAY + 18, g_answered );
  send_payload( OP_WIN_INFO_OK, reqId, 22 );
}

static void emit_win_keys( unsigned reqId, const uint8_t *p, unsigned plen )
{
  unsigned count, taken = 0;
  if ( plen < 2 || plen < 2 + ( count = rd16( p ) ) ) { send_status( OP_WIN_KEYS_OK, reqId, ST_BAD_ARGS ); return; }
  PAY[0] = os_keys_raw( p + 2, count, &taken );
  wr16( PAY + 1, taken );
  send_payload( OP_WIN_KEYS_OK, reqId, 3 );
}

static void emit_win_mouse( unsigned reqId, const uint8_t *p, unsigned plen )
{
  unsigned flags;
  int x, y;
  if ( plen < 6 ) { send_status( OP_WIN_MOUSE_OK, reqId, ST_BAD_ARGS ); return; }
  flags = rd16( p ); x = (int)rd16( p + 2 ); y = (int)rd16( p + 4 );
  if ( !( flags & 0x8000 ) ) {                    /* a distance: signed */
    if ( x & 0x8000 ) x -= 0x10000;
    if ( y & 0x8000 ) y -= 0x10000;
  }
  send_status( OP_WIN_MOUSE_OK, reqId, os_mouse( flags, x, y ) );
}

/* The run-length packing of WIN_VMEM and WIN_GRAB (doc/PROTOCOL.md): control
   00-7F, that many + 1 bytes follow as they are; 81-FF, the next byte repeats
   (control - 7Eh) times.  Packs src until dst is full; says how many it took. */
static unsigned rle_pack( const uint8_t *src, unsigned n, uint8_t *dst, unsigned cap, unsigned *out_len )
{
  unsigned i = 0, o = 0;
  while ( i < n ) {
    unsigned run = 1;
    while ( i + run < n && run < 129 && src[ i + run ] == src[i] ) run++;
    if ( run >= 3 ) {
      if ( o + 2 > cap ) break;
      dst[ o++ ] = (uint8_t)( run + 0x7E );
      dst[ o++ ] = src[i];
      i += run;
    } else {
      unsigned lit = 0, j = i;
      while ( j < n && lit < 128 ) {              /* literals up to the next run of three */
        if ( j + 2 < n && src[j] == src[ j + 1 ] && src[j] == src[ j + 2 ] ) break;
        j++; lit++;
      }
      if ( o + 1 + lit > cap ) {
        if ( o + 2 > cap ) break;
        lit = cap - o - 1;
      }
      dst[ o++ ] = (uint8_t)( lit - 1 );
      memcpy( dst + o, src + i, lit );
      o += lit; i += lit;
    }
  }
  *out_len = o;
  return i;
}

static void emit_win_grab( unsigned reqId, const uint8_t *p, unsigned plen )
{
  os_grab_t g;
  if ( plen < 1 ) { send_status( OP_WIN_GRAB_OK, reqId, ST_BAD_ARGS ); return; }
  memset( &g, 0, sizeof( g ) );
  switch ( p[0] ) {
    case 0:
      send_status( OP_WIN_GRAB_OK, reqId, os_grab_take( ) );
      return;
    case 1:
      os_grab_get( &g );
      PAY[0] = ST_OK; PAY[1] = g.state;
      wr16( PAY + 2, g.width ); wr16( PAY + 4, g.height ); PAY[6] = g.bits;
      wr16( PAY + 7, g.row_bytes ); wr16( PAY + 9, g.colours );
      send_payload( OP_WIN_GRAB_OK, reqId, 11 );
      return;
    case 2:
      os_grab_get( &g );
      if ( g.state != 2 || !g.palette ) { send_status( OP_WIN_GRAB_OK, reqId, ST_OTHER ); return; }
      PAY[0] = ST_OK;
      memcpy( PAY + 1, g.palette, (unsigned)g.colours * 4 );
      send_payload( OP_WIN_GRAB_OK, reqId, 1 + (unsigned)g.colours * 4 );
      return;
    case 3: {
      uint32_t off, total;
      unsigned len, took, packed = 0;
      if ( plen < 7 ) break;
      os_grab_get( &g );
      if ( g.state != 2 || !g.pixels ) { send_status( OP_WIN_GRAB_OK, reqId, ST_OTHER ); return; }
      off = rd32( p + 1 ); len = rd16( p + 5 );
      total = (uint32_t)g.row_bytes * g.height;
      if ( off >= total || !len ) { send_status( OP_WIN_GRAB_OK, reqId, ST_BAD_ARGS ); return; }
      if ( len > total - off ) len = (unsigned)( total - off );
      if ( len > GRAB_TAKE ) len = GRAB_TAKE;
      took = rle_pack( g.pixels + off, len, PAY + 3, OUTBUF_SZ - 3, &packed );
      PAY[0] = ST_OK; wr16( PAY + 1, took );
      send_payload( OP_WIN_GRAB_OK, reqId, 3 + packed );
      return;
    }
  }
  send_status( OP_WIN_GRAB_OK, reqId, ST_BAD_ARGS );
}

/* WIN_NET: a network link begun and ended by a command.  On Windows 3.1 and 95
   it is the device's link through Windows' TCP/IP beside the resident part's
   own; here it is the service's one network link, the same that /listen and
   /connect set, begun and ended while the service runs. */
static void emit_win_net( unsigned reqId, const uint8_t *p, unsigned plen )
{
  os_net_t n;
  uint8_t  code = 4;
  if ( plen >= 1 && p[0] == 0 ) code = 0;
  else if ( plen >= 1 && p[0] == 2 ) code = os_net_end( );
  else if ( plen >= 2 && p[0] == 1 && p[1] == 0 ) code = os_net_begin( 0, 0, 0, 0, 0 );
  else if ( plen >= 9 && p[0] == 1 && ( p[1] == 1 || p[1] == 2 ) ) {
    char     id[ 16 ], name[ 64 ];
    unsigned nl = p[8], ml;
    if ( nl <= 11 && plen >= 10 + nl && ( ml = p[ 9 + nl ] ) <= 47 && plen >= 10 + nl + ml ) {
      memcpy( id, p + 9, nl ); id[ nl ] = 0;
      memcpy( name, p + 10 + nl, ml ); name[ ml ] = 0;
      code = os_net_begin( p[1], rd16( p + 2 ), p + 4, name, id );
    }
  }
  os_net_state( &n );
  PAY[0] = code; PAY[1] = n.how; PAY[2] = n.mode; PAY[3] = n.state;
  wr16( PAY + 4, n.error );
  memcpy( PAY + 6, n.ip, 4 ); wr16( PAY + 10, n.port ); memcpy( PAY + 12, n.peer, 4 );
  send_payload( OP_WIN_NET_OK, reqId, 16 );
}

/* ------------------------------------------------------------ dispatch */

static void handle( uint8_t op, unsigned reqId, const uint8_t *p, unsigned plen )
{
  g_answered++;
  ww_seen( );
  switch ( op ) {
    case OP_PING:        send_hello( reqId );                  break;
    case OP_SCREEN_GET:  emit_screen( reqId );                 break;
    case OP_KEYS_SEND: {                 /* cooked keys: to the agent's shell, as to DOS's prompt */
      unsigned count;
      if ( plen < 2 || plen < 2 + 2 * ( count = rd16( p ) ) ) { send_error( reqId, ST_BAD_ARGS ); break; }
      wr16( PAY, os_shell_keys( p + 2, count ) );
      send_payload( OP_KEYS_ACK, reqId, 2 );
      break;
    }
    case OP_KEYS_RAW: {                  /* scan codes: the machine's keyboard, so the desktop */
      unsigned count, taken = 0;
      if ( plen < 2 || plen < 2 + ( count = rd16( p ) ) ) { send_error( reqId, ST_BAD_ARGS ); break; }
      if ( os_keys_raw( p + 2, count, &taken ) != ST_OK ) taken = 0;
      wr16( PAY, taken );
      send_payload( OP_KEYS_RAW_OK, reqId, 2 );
      break;
    }
    case OP_CONSOLE_GET: emit_console( reqId, p, plen );       break;
    case OP_FILE_READ:   emit_file_read( reqId, p, plen );     break;
    case OP_FILE_WRITE:  emit_file_write( reqId, p, plen );    break;
    case OP_DIR_LIST:    emit_dir_list( reqId, p, plen );      break;
    case OP_FILE_ATTR:   emit_file_attr( reqId, p, plen );     break;
    case OP_FILE_HASH:   emit_file_hash( reqId, p, plen );     break;
    case OP_MEM_READ:    emit_mem_read( reqId, p, plen );      break;
    case OP_MEM_WRITE:   emit_mem_write( reqId, p, plen );     break;
    case OP_IO_IN:       emit_io_in( reqId, p, plen );         break;
    case OP_IO_OUT:      emit_io_out( reqId, p, plen );        break;
    case OP_REBOOT:      os_reboot( );                         break;   /* no answer, as on DOS */
    case OP_WIN_INFO:    emit_win_info( reqId );               break;
    case OP_WIN_KEYS:    emit_win_keys( reqId, p, plen );      break;
    case OP_WIN_MOUSE:   emit_win_mouse( reqId, p, plen );     break;
    case OP_WIN_GRAB:    emit_win_grab( reqId, p, plen );      break;
    case OP_WIN_PEEK:    emit_peek( reqId, p, plen );          break;
    case OP_WIN_POKE:    emit_poke( reqId, p, plen );          break;
    case OP_WIN_UI:
    case OP_WIN_TRIG:
    case OP_WIN_WATCH:   ww_request( op, reqId, p, plen );     break;
    case OP_WIN_NET:     emit_win_net( reqId, p, plen );       break;
    case OP_WIN_FIND:    wf_request( reqId, p, plen );         break;
    case OP_NT_INFO:
    case OP_NT_MODS:
    case OP_NT_REG:
    case OP_NT_HOLD: {                   /* the kernel driver's own: it answers them alone, too, before this service runs */
      unsigned n = 0;
      uint8_t  rop = 0, st = os_kernel( op, p, plen, PAY, &n, &rop );
      if ( st != ST_OK ) send_error( reqId, st );
      else send_payload( rop, reqId, n );
      break;
    }
    /* the display's own registers and memory: a DOS box's, on Windows 3.1 and 95.
       NT keeps the display to its driver; the picture is WIN_GRAB's. */
    case OP_WIN_VGA:
    case OP_WIN_DAC:
    case OP_WIN_VMEM:    send_status( (uint8_t)( op | 0x80 ), reqId, ST_BAD_ARGS ); break;
    default:             send_error( reqId, ST_BAD_ARGS );     break;
  }
}

static void parse_frames( int link )
{
  linkbuf *lb = &g_lb[ link ];
  uint8_t *b = lb->buf;
  unsigned i = 0;
  g_link = link;
  while ( i < lb->len ) {
    unsigned plen, framelen;
    uint16_t crc, got;

    if ( b[i] != SYNC ) { i++; continue; }
    if ( lb->len - i < 8 ) break;
    plen = rd16( b + i + 4 );
    if ( plen > INBUF_SZ - 8 ) { i++; continue; }
    framelen = 8 + plen;
    if ( lb->len - i < framelen ) break;
    crc = crc16( b + i + 1, 5 + plen );
    got = (uint16_t)( b[ i + 6 + plen ] | ( (uint16_t)b[ i + 7 + plen ] << 8 ) );
    if ( crc != got ) { i++; continue; }
    handle( b[ i + 1 ], rd16( b + i + 2 ), b + i + 6, plen );
    i += framelen;
  }
  if ( i > 0 ) {
    lb->len -= i;
    if ( lb->len ) memmove( b, b + i, lb->len );
  }
}

void core_feed( int link, const uint8_t *p, unsigned n )
{
  linkbuf *lb = &g_lb[ link ];
  uint32_t now = os_ticks_ms( );
  /* A serial frame cut off by a dropped line is not the start of the next
     one.  (TCP: a new connection drops it, core_reset.) */
  if ( link == LINK_SERIAL && lb->len && now - lb->last > FRAME_GAP_MS ) lb->len = 0;
  lb->last = now;
  while ( n ) {
    unsigned room = INBUF_SZ - lb->len, k = n < room ? n : room;
    if ( !k ) { lb->len = 0; continue; }          /* full of what is no frame: start again */
    memcpy( lb->buf + lb->len, p, k );
    lb->len += k; p += k; n -= k;
    parse_frames( link );
  }
}

void core_reset( int link )
{
  g_lb[ link ].len = 0;
}

void core_hello( int link )
{
  g_link = link;
  send_hello( 0 );
}

void core_init( void )
{
  memset( g_lb, 0, sizeof( g_lb ) );
  memset( scr, ' ', sizeof( scr ) );
  scrCol = scrRow = 0;
  ringHead = 0;
  ww_init( );
  wf_init( );
}
