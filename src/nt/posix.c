/*
   posix.c - the NT agent's protocol core (core.c) on the machine that builds
   it, for the test suite (tests/test_nt.py).

   Not an agent for anything: it stands in for win32.c so that the bridge's
   own codec and tools can be run against the very core.c that goes into
   COMRADNT.EXE - frames, CRC, packing, every payload - without a Windows
   machine.  Files are real files under a directory that plays C:\, the
   shell is /bin/sh, memory and ports are arrays, the desktop is a made-up
   picture, and keys and the mouse are written to a log.

     comradnt-test PORT ROOT [8|24|124]      (124: 24 bits of noise)
*/

#define _GNU_SOURCE
#include <arpa/inet.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <fnmatch.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <pthread.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>

#include "core.h"

static pthread_mutex_t g_lock = PTHREAD_MUTEX_INITIALIZER;
static int   g_sock = -1, g_port = 0, g_bits = 8;
static const char *g_root = ".";
static FILE *g_log;

void os_link_tx( int link, const uint8_t *p, unsigned n )
{
  (void)link;
  while ( n && g_sock >= 0 ) {
    ssize_t k = send( g_sock, p, n, MSG_NOSIGNAL );
    if ( k <= 0 ) return;
    p += k; n -= (unsigned)k;
  }
}

uint32_t os_ticks_ms( void )
{
  struct timeval tv;
  gettimeofday( &tv, NULL );
  return (uint32_t)( tv.tv_sec * 1000u + tv.tv_usec / 1000u );
}

void os_info( os_info_t *i )
{
  i->serial_on = 0; i->net_on = 1; i->net_connected = (uint8_t)( g_sock >= 0 ); i->net_paired = 0;
  i->ip[0] = 127; i->ip[3] = 1;
  i->port = (uint16_t)g_port;
  i->version = 0x0500;
  i->driver = 1;
  i->machine = "COMRADNT/test";
}

/* C:\DIR\FILE -> ROOT/DIR/FILE */
static void host_path( const char *path, char *out, size_t cap )
{
  const char *p = path;
  size_t n;
  if ( p[0] && p[1] == ':' ) p += 2;
  while ( *p == '\\' || *p == '/' ) p++;
  snprintf( out, cap, "%s/%s", g_root, p );
  for ( n = strlen( g_root ); out[n]; n++ ) if ( out[n] == '\\' ) out[n] = '/';
}

static uint8_t map_err( int e )
{
  if ( e == ENOENT || e == ENOTDIR ) return ST_NOT_FOUND;
  if ( e == EACCES || e == EPERM || e == EISDIR ) return ST_ACCESS;
  return ST_OTHER;
}

uint8_t os_file_read( const char *path, uint32_t off, unsigned maxlen, uint8_t *out, unsigned *got, uint32_t *total )
{
  char hp[ 1024 ];
  struct stat st;
  int fd;
  ssize_t n;
  *got = 0; *total = 0;
  host_path( path, hp, sizeof( hp ) );
  fd = open( hp, O_RDONLY );
  if ( fd < 0 ) return map_err( errno );
  if ( fstat( fd, &st ) || S_ISDIR( st.st_mode ) ) { close( fd ); return ST_ACCESS; }
  *total = (uint32_t)st.st_size;
  if ( off < *total ) {
    n = pread( fd, out, maxlen, off );
    if ( n < 0 ) { close( fd ); return ST_OTHER; }
    *got = (unsigned)n;
  }
  close( fd );
  return ST_OK;
}

uint8_t os_file_write( const char *path, uint8_t flags, uint32_t off, const uint8_t *data, unsigned len, uint32_t *written )
{
  char hp[ 1024 ];
  int fd;
  ssize_t n = 0;
  *written = 0;
  host_path( path, hp, sizeof( hp ) );
  fd = open( hp, O_RDWR | O_CREAT | ( ( flags & WF_TRUNC ) ? O_TRUNC : 0 ), 0644 );
  if ( fd < 0 ) return map_err( errno );
  if ( flags & WF_APPEND ) off = (uint32_t)lseek( fd, 0, SEEK_END );
  if ( len ) n = pwrite( fd, data, len, off );
  close( fd );
  if ( n < 0 ) return ST_OTHER;
  *written = (uint32_t)n;
  return ST_OK;
}

uint8_t os_file_attr( const char *path, int set, uint8_t attr, uint8_t *out )
{
  char hp[ 1024 ];
  struct stat st;
  host_path( path, hp, sizeof( hp ) );
  if ( stat( hp, &st ) ) return map_err( errno );
  if ( set ) {
    chmod( hp, ( attr & 1 ) ? ( st.st_mode & ~0222u ) : ( st.st_mode | 0200 ) );
    stat( hp, &st );
  }
  *out = (uint8_t)( ( ( st.st_mode & 0200 ) ? 0 : 1 ) | ( S_ISDIR( st.st_mode ) ? 0x10 : 0x20 ) );
  return ST_OK;
}

uint8_t os_file_hash( const char *path, uint32_t *crc_out, uint32_t *len_out )
{
  char hp[ 1024 ];
  uint8_t buf[ 4096 ];
  uint32_t crc = 0xFFFFFFFFu, total = 0;
  ssize_t n, k;
  int fd, b;
  host_path( path, hp, sizeof( hp ) );
  fd = open( hp, O_RDONLY );
  if ( fd < 0 ) return map_err( errno );
  while ( ( n = read( fd, buf, sizeof( buf ) ) ) > 0 ) {
    for ( k = 0; k < n; k++ ) {
      crc ^= buf[k];
      for ( b = 0; b < 8; b++ ) crc = ( crc & 1 ) ? ( 0xEDB88320u ^ ( crc >> 1 ) ) : ( crc >> 1 );
    }
    total += (uint32_t)n;
  }
  close( fd );
  *crc_out = crc ^ 0xFFFFFFFFu; *len_out = total;
  return ST_OK;
}

unsigned os_dir_list( const char *pat, unsigned start, uint8_t *out, unsigned cap, unsigned *count, uint8_t *more )
{
  char hp[ 1024 ], *slash, *mask;
  struct dirent **list;
  unsigned di = 0, n = 0, seen = 0;
  int total, i;

  *count = 0; *more = 0;
  host_path( pat, hp, sizeof( hp ) );
  slash = strrchr( hp, '/' );
  *slash = 0; mask = slash + 1;
  if ( strcmp( mask, "*.*" ) == 0 ) mask = "*";
  total = scandir( hp, &list, NULL, alphasort );
  if ( total < 0 ) return 0;
  for ( i = 0; i < total; i++ ) {
    char full[ 2048 ];
    struct stat st;
    struct tm tm;
    unsigned nl, dd, dt;
    if ( fnmatch( mask, list[i]->d_name, FNM_CASEFOLD ) ) continue;
    if ( seen++ < start ) continue;
    snprintf( full, sizeof( full ), "%s/%s", hp, list[i]->d_name );
    if ( stat( full, &st ) ) continue;
    nl = (unsigned)strlen( list[i]->d_name );
    if ( nl > 255 ) nl = 255;
    if ( di + 10 + nl > cap ) { *more = 1; break; }
    localtime_r( &st.st_mtime, &tm );
    dd = (unsigned)( ( ( tm.tm_year - 80 ) << 9 ) | ( ( tm.tm_mon + 1 ) << 5 ) | tm.tm_mday );
    dt = (unsigned)( ( tm.tm_hour << 11 ) | ( tm.tm_min << 5 ) | ( tm.tm_sec / 2 ) );
    out[ di++ ] = (uint8_t)( S_ISDIR( st.st_mode ) ? 0x10 : 0x20 );
    out[ di++ ] = (uint8_t)dt; out[ di++ ] = (uint8_t)( dt >> 8 );
    out[ di++ ] = (uint8_t)dd; out[ di++ ] = (uint8_t)( dd >> 8 );
    out[ di++ ] = (uint8_t)st.st_size; out[ di++ ] = (uint8_t)( st.st_size >> 8 );
    out[ di++ ] = (uint8_t)( st.st_size >> 16 ); out[ di++ ] = (uint8_t)( st.st_size >> 24 );
    out[ di++ ] = (uint8_t)nl;
    memcpy( out + di, list[i]->d_name, nl ); di += nl;
    n++;
  }
  for ( i = 0; i < total; i++ ) free( list[i] );
  free( list );
  *count = n;
  return di;
}

/* ---- the shell: /bin/sh on pipes, as cmd.exe is in win32.c ---- */

static int   g_sh_in = -1;
static char  g_line[ 2048 ];
static unsigned g_line_len = 0;

static void *shell_reader( void *arg )
{
  int fd = (int)(intptr_t)arg;
  uint8_t buf[ 4096 ];
  ssize_t n;
  while ( ( n = read( fd, buf, sizeof( buf ) ) ) > 0 ) {
    pthread_mutex_lock( &g_lock );
    core_console_put( buf, (unsigned)n );
    pthread_mutex_unlock( &g_lock );
  }
  return NULL;
}

static void shell_start( void )
{
  int in[2], out[2];
  pthread_t t;
  if ( pipe( in ) || pipe( out ) ) return;
  if ( fork( ) == 0 ) {
    dup2( in[0], 0 ); dup2( out[1], 1 ); dup2( out[1], 2 );
    close( in[1] ); close( out[0] );
    if ( chdir( g_root ) ) _exit( 1 );
    execl( "/bin/sh", "sh", (char *)NULL );
    _exit( 1 );
  }
  close( in[0] ); close( out[1] );
  g_sh_in = in[1];
  pthread_create( &t, NULL, shell_reader, (void *)(intptr_t)out[0] );
  pthread_detach( t );
}

unsigned os_shell_keys( const uint8_t *pairs, unsigned count )
{
  unsigned i;
  for ( i = 0; i < count; i++ ) {
    uint8_t c = pairs[ i * 2 + 1 ];
    if ( c == '\r' || c == '\n' ) {
      g_line[ g_line_len++ ] = '\n';
      if ( write( g_sh_in, g_line, g_line_len ) < 0 ) { g_line_len = 0; return i; }
      g_line_len = 0;
    } else if ( c == '\b' ) {
      if ( g_line_len ) g_line_len--;
    } else if ( c == 0x1B ) {
      g_line_len = 0;
    } else if ( c && g_line_len + 3 <= sizeof( g_line ) ) {
      g_line[ g_line_len++ ] = (char)c;
    }
  }
  return count;
}

/* ---- the desktop: a log, and a picture made up here ---- */

uint8_t os_keys_raw( const uint8_t *codes, unsigned n, unsigned *taken )
{
  unsigned i;
  fprintf( g_log, "keys" );
  for ( i = 0; i < n; i++ ) fprintf( g_log, " %02x", codes[i] );
  fprintf( g_log, "\n" ); fflush( g_log );
  *taken = n;
  return ST_OK;
}

uint8_t os_mouse( unsigned flags, int x, int y )
{
  fprintf( g_log, "mouse %04x %d %d\n", flags, x, y ); fflush( g_log );
  return ST_OK;
}

#define PIC_W 640
#define PIC_H 480
static uint8_t  g_pix[ PIC_W * PIC_H * 3 ];
static uint8_t  g_pal[ 256 * 4 ];
static os_grab_t g_grab;

/* What the test expects back (tests/test_nt.py has the same rule): pixel
   (x, y) from the top left is colour ((x / 16) + (y / 16) * 3) & 255 in 8
   bits, whose palette entry n is (r, g, b) = (n, 255 - n, n ^ 0x55); in 24
   bits the same colour's r, g, b. */
uint8_t os_grab_take( void )
{
  unsigned x, y, row = g_bits == 8 ? PIC_W : PIC_W * 3;
  if ( g_bits == 124 ) {                         /* 24 bits of noise: a picture that doesn't pack */
    uint32_t v = 12345;
    for ( x = 0; x < PIC_W * PIC_H * 3; x++ ) { v = v * 1103515245u + 12345u; g_pix[x] = (uint8_t)( v >> 16 ); }
    g_grab.state = 2; g_grab.width = PIC_W; g_grab.height = PIC_H; g_grab.bits = 24;
    g_grab.row_bytes = PIC_W * 3; g_grab.colours = 0; g_grab.pixels = g_pix; g_grab.palette = g_pal;
    return ST_OK;
  }
  for ( x = 0; x < 256; x++ ) {
    g_pal[ x * 4 ] = (uint8_t)( x ^ 0x55 ); g_pal[ x * 4 + 1 ] = (uint8_t)( 255 - x );
    g_pal[ x * 4 + 2 ] = (uint8_t)x; g_pal[ x * 4 + 3 ] = 0;
  }
  for ( y = 0; y < PIC_H; y++ ) {
    uint8_t *r = g_pix + ( PIC_H - 1 - y ) * row;                 /* bottom row first */
    for ( x = 0; x < PIC_W; x++ ) {
      unsigned n = ( ( x / 16 ) + ( y / 16 ) * 3 ) & 255;
      if ( g_bits == 8 ) r[x] = (uint8_t)n;
      else { r[ x * 3 ] = (uint8_t)( n ^ 0x55 ); r[ x * 3 + 1 ] = (uint8_t)( 255 - n ); r[ x * 3 + 2 ] = (uint8_t)n; }
    }
  }
  g_grab.state = 2; g_grab.width = PIC_W; g_grab.height = PIC_H; g_grab.bits = (uint8_t)g_bits;
  g_grab.row_bytes = (uint16_t)row; g_grab.colours = (uint16_t)( g_bits == 8 ? 256 : 0 );
  g_grab.pixels = g_pix; g_grab.palette = g_pal;
  return ST_OK;
}

void os_grab_get( os_grab_t *g ) { *g = g_grab; }

/* ---- memory and ports: arrays.  Physical memory is the first megabyte;
   linear memory is there from 80000000h for 64 KB, and nowhere else. ---- */

static uint8_t g_phys[ 0x100000 ], g_virt[ 0x10000 ], g_ports[ 0x10000 ];
#define VIRT_BASE 0x80000000u

uint8_t os_mem_read( uint32_t a, unsigned n, uint8_t *o )
{
  if ( a > sizeof( g_phys ) || n > sizeof( g_phys ) - a ) return ST_NOT_FOUND;
  memcpy( o, g_phys + a, n ); return ST_OK;
}
uint8_t os_mem_write( uint32_t a, unsigned n, const uint8_t *d )
{
  if ( a > sizeof( g_phys ) || n > sizeof( g_phys ) - a ) return ST_NOT_FOUND;
  memcpy( g_phys + a, d, n ); return ST_OK;
}
uint8_t os_peek( uint32_t a, unsigned n, uint8_t *o )
{
  if ( a < VIRT_BASE || a - VIRT_BASE > sizeof( g_virt ) || n > sizeof( g_virt ) - ( a - VIRT_BASE ) ) return ST_NOT_FOUND;
  memcpy( o, g_virt + ( a - VIRT_BASE ), n ); return ST_OK;
}
uint8_t os_poke( uint32_t a, unsigned n, const uint8_t *d )
{
  if ( a < VIRT_BASE || a - VIRT_BASE > sizeof( g_virt ) || n > sizeof( g_virt ) - ( a - VIRT_BASE ) ) return ST_NOT_FOUND;
  memcpy( g_virt + ( a - VIRT_BASE ), d, n ); return ST_OK;
}
/* For a search: the 16 pages at VIRT_BASE are pages 100h.. of "the machine's memory", and show again
   1 MB further up; nothing else is there.  An image, "testdrv.sys", holds the first 8 of them. */
uint8_t os_frames( uint32_t addr, unsigned pages, uint32_t *frames )
{
  unsigned i;
  for ( i = 0; i < pages; i++ ) {
    uint32_t a = addr + i * 4096u, f = 0;
    if ( a >= VIRT_BASE && a - VIRT_BASE < sizeof( g_virt ) ) f = 0x100 + ( a - VIRT_BASE ) / 4096 + 1;
    else if ( a >= VIRT_BASE + 0x100000 && a - VIRT_BASE - 0x100000 < sizeof( g_virt ) ) f = 0x100 + ( a - VIRT_BASE - 0x100000 ) / 4096 + 1;
    frames[i] = a < addr ? 0 : f;
  }
  return ST_OK;
}
uint8_t os_frame_read( uint32_t frame, uint8_t *page )
{
  if ( frame < 0x100 || frame >= 0x100 + sizeof( g_virt ) / 4096 ) return ST_NOT_FOUND;
  memcpy( page, g_virt + ( frame - 0x100 ) * 4096, 4096 ); return ST_OK;
}
uint8_t os_whose( uint32_t addr, char *name, unsigned cap, uint32_t *base, uint32_t *size )
{
  if ( addr < VIRT_BASE || addr >= VIRT_BASE + 0x8000 ) return ST_NOT_FOUND;
  snprintf( name, cap, "testdrv.sys" ); *base = VIRT_BASE; *size = 0x8000;
  return ST_OK;
}

uint8_t os_io_in( unsigned port, unsigned width, uint32_t *value )
{
  *value = g_ports[ port & 0xFFFF ] | ( width == 2 ? (uint32_t)g_ports[ ( port + 1 ) & 0xFFFF ] << 8 : 0 );
  return ST_OK;
}
uint8_t os_io_out( unsigned port, unsigned width, uint32_t value )
{
  g_ports[ port & 0xFFFF ] = (uint8_t)value;
  if ( width == 2 ) g_ports[ ( port + 1 ) & 0xFFFF ] = (uint8_t)( value >> 8 );
  return ST_OK;
}

/* ---- Windows' windows: read from ROOT/windows.txt each time, so that a test
   changes them by writing the file.  A line is, with tabs between:
     scope  window  parent  id  flags  x  y  width  height  title  class  [held]
   scope 0: a top-level window; otherwise the top-level window it is inside.
   "held" is what a text field holds: its title when the list asks the
   controls (what 1), and not when it doesn't (what 2). ---- */

uint8_t os_ui_list( unsigned what, unsigned window, uint8_t *out, unsigned cap,
                    unsigned *count, unsigned *bytes, unsigned *active, uint8_t *cut )
{
  char  name[ 1024 ], line[ 1024 ];
  FILE *f;
  *count = *bytes = *active = 0; *cut = 0;
  snprintf( name, sizeof( name ), "%s/windows.txt", g_root );
  f = fopen( name, "r" );
  if ( !f ) return ST_OK;
  while ( fgets( line, sizeof( line ), f ) ) {
    char *fld[ 12 ], *q = line;
    unsigned n = 0, tl, cl, need, scope, flags;
    uint8_t *r;
    const char *title;
    line[ strcspn( line, "\r\n" ) ] = 0;
    while ( n < 12 ) { fld[ n++ ] = q; q = strchr( q, '\t' ); if ( !q ) break; *q++ = 0; }
    if ( n < 11 ) continue;
    scope = (unsigned)atoi( fld[0] ); flags = (unsigned)atoi( fld[4] );
    if ( !scope && ( flags & 4 ) ) *active = (unsigned)atoi( fld[1] );
    if ( what == 0 ? scope != 0 : scope != window ) continue;
    title = fld[9];
    if ( what == 1 && n > 11 && !title[0] ) title = fld[11];
    tl = (unsigned)strlen( title ); cl = (unsigned)strlen( fld[10] );
    if ( tl > 100 ) tl = 100;
    if ( cl > 40 ) cl = 40;
    need = 16 + tl + 1 + cl;
    if ( *bytes + need > cap ) { *cut = 1; break; }
    r = out + *bytes;
    r[0] = (uint8_t)atoi( fld[1] ); r[1] = (uint8_t)( atoi( fld[1] ) >> 8 );
    r[2] = (uint8_t)atoi( fld[2] ); r[3] = (uint8_t)( atoi( fld[2] ) >> 8 );
    r[4] = (uint8_t)atoi( fld[3] ); r[5] = (uint8_t)( atoi( fld[3] ) >> 8 );
    r[6] = (uint8_t)flags;
    r[7] = (uint8_t)atoi( fld[5] ); r[8] = (uint8_t)( atoi( fld[5] ) >> 8 );
    r[9] = (uint8_t)atoi( fld[6] ); r[10] = (uint8_t)( atoi( fld[6] ) >> 8 );
    r[11] = (uint8_t)atoi( fld[7] ); r[12] = (uint8_t)( atoi( fld[7] ) >> 8 );
    r[13] = (uint8_t)atoi( fld[8] ); r[14] = (uint8_t)( atoi( fld[8] ) >> 8 );
    r[15] = (uint8_t)tl; memcpy( r + 16, title, tl );
    r[ 16 + tl ] = (uint8_t)cl; memcpy( r + 17 + tl, fld[10], cl );
    *bytes += need; ( *count )++;
  }
  fclose( f );
  return ST_OK;
}

/* ---- the screen, for a watch: ROOT/screen.txt, read each time.  Its first
   line is the whole screen's colour, "r g b"; each further line a rectangle
   painted over it, "x y width height r g b".  No file: black. ---- */

uint8_t os_screen_rect( unsigned x, unsigned y, unsigned w, unsigned h, uint8_t *bgr )
{
  char  name[ 1024 ], line[ 256 ];
  FILE *f;
  unsigned i, n = w * h, first = 1;
  memset( bgr, 0, n * 3 );
  snprintf( name, sizeof( name ), "%s/screen.txt", g_root );
  f = fopen( name, "r" );
  if ( !f ) return ST_OK;
  while ( fgets( line, sizeof( line ), f ) ) {
    unsigned rx = 0, ry = 0, rw = 100000, rh = 100000, r, g, b;
    if ( first ) { if ( sscanf( line, "%u %u %u", &r, &g, &b ) != 3 ) continue; }
    else if ( sscanf( line, "%u %u %u %u %u %u %u", &rx, &ry, &rw, &rh, &r, &g, &b ) != 7 ) continue;
    first = 0;
    for ( i = 0; i < n; i++ ) {
      unsigned px = x + i % w, py = y + i / w;
      if ( px >= rx && px < rx + rw && py >= ry && py < ry + rh ) {
        bgr[ i * 3 ] = (uint8_t)b; bgr[ i * 3 + 1 ] = (uint8_t)g; bgr[ i * 3 + 2 ] = (uint8_t)r;
      }
    }
  }
  fclose( f );
  return ST_OK;
}

/* ---- WIN_NET: no link is made here; what was asked for is kept and told, and
   logged.  The stand-in was started as if with no network on its command line. ---- */

static os_net_t g_net;

void os_net_state( os_net_t *n ) { *n = g_net; n->ip[0] = 10; n->ip[3] = 7; }

uint8_t os_net_begin( int mode, unsigned port, const uint8_t *peer, const char *name, const char *code )
{
  if ( g_net.mode ) return 3;
  if ( mode == 0 ) return 5;
  if ( !port || ( mode == 2 && !( peer[0] | peer[1] | peer[2] | peer[3] ) && !name[0] ) ) return 4;
  memset( &g_net, 0, sizeof( g_net ) );
  g_net.how = 2; g_net.mode = (uint8_t)mode; g_net.state = (uint8_t)( mode == 1 ? 4 : 5 ); g_net.port = (uint16_t)port;
  if ( mode == 2 ) memcpy( g_net.peer, peer, 4 );
  fprintf( g_log, "net %s %u %u.%u.%u.%u name=%s code=%s\n", mode == 1 ? "listen" : "connect", port,
           peer[0], peer[1], peer[2], peer[3], name, code );
  fflush( g_log );
  return 0;
}

uint8_t os_net_end( void )
{
  if ( !g_net.mode ) return 6;
  memset( &g_net, 0, sizeof( g_net ) );
  fprintf( g_log, "net end\n" ); fflush( g_log );
  return 0;
}

/* ---- the kernel driver's own requests (NT_INFO, NT_MODS, NT_REG, NT_HOLD), as kagent.c answers
   them: here a made-up machine, enough for the bridge's side to be run.  One registry key,
   HKLM\SYSTEM\CurrentControlSet\Services\BadDrv, with what is put into it. ---- */

static struct { char name[ 32 ]; uint32_t type; uint8_t data[ 64 ]; unsigned len; int used; } g_vals[ 8 ] = {
  { "Start", 4, { 1, 0, 0, 0 }, 4, 1 },
  { "ImagePath", 2, { 'b', 0, 'a', 0, 'd', 0, '.', 0, 's', 0, 'y', 0, 's', 0, 0, 0 }, 16, 1 },
};

uint8_t os_kernel( uint8_t op, const uint8_t *p, unsigned plen, uint8_t *out, unsigned *outlen, uint8_t *rop )
{
  static const char key[] = "HKLM\\SYSTEM\\CurrentControlSet\\Services\\BadDrv";
  static const struct { uint32_t base, size; const char *name; } mods[] = {
    { 0x80100000u, 0x00120000u, "ntoskrnl.exe" }, { 0x80010000u, 0x0000C000u, "hal.dll" }, { 0xF7400000u, 0x00003000u, "baddrv.sys" } };
  unsigned i, k, o;
  *rop = (uint8_t)( op | 0x80 );
  memset( out, 0, 64 );
  out[0] = ST_OK;
  switch ( op ) {
    case OP_NT_INFO:
      out[1] = 1 | 2 | 16; out[2] = 5; out[3] = 1; out[4] = 0x28; out[5] = 0x0A;          /* 5.01, build 2600 */
      out[6] = 0x10; out[7] = 0x27;                                                        /* up 10000 ms */
      out[10] = 3; out[12] = 0xF8; out[13] = 0x03; out[14] = 4; out[16] = 0xC2; out[17] = 0x01;  /* 3F8, 4, 115200 */
      out[43] = 20;
      *outlen = 45;
      return ST_OK;
    case OP_NT_MODS:
      out[1] = 3; o = 4;
      for ( i = 0; i < 3; i++ ) {
        k = (unsigned)strlen( mods[i].name );
        memcpy( out + o, &mods[i].base, 4 ); memcpy( out + o + 4, &mods[i].size, 4 ); out[ o + 8 ] = (uint8_t)k;
        memcpy( out + o + 9, mods[i].name, k ); o += 9 + k;
      }
      *outlen = o;
      return ST_OK;
    case OP_NT_HOLD:
      *outlen = 3;
      return ST_OK;
    case OP_NT_REG: {
      unsigned kl, n;
      const uint8_t *q;
      *outlen = 1;
      if ( plen < 3 || plen < 3 + ( kl = p[1] | ( p[2] << 8 ) ) ) { out[0] = ST_BAD_ARGS; return ST_OK; }
      if ( kl != sizeof( key ) - 1 || strncasecmp( (const char *)p + 3, key, kl ) ) { out[0] = ST_NOT_FOUND; return ST_OK; }
      q = p + 3 + kl; n = plen - 3 - kl;
      if ( p[0] == 2 ) { out[0] = ST_EOF; return ST_OK; }                                   /* no keys inside it */
      if ( p[0] == 3 ) {
        unsigned index = q[0] | ( q[1] << 8 ), seen = 0;
        for ( i = 0; i < 8; i++ ) if ( g_vals[i].used && seen++ == index ) break;
        if ( i == 8 ) { out[0] = ST_EOF; return ST_OK; }
        k = (unsigned)strlen( g_vals[i].name );
        memcpy( out + 1, &g_vals[i].type, 4 ); out[5] = (uint8_t)k; memcpy( out + 6, g_vals[i].name, k );
        out[ 6 + k ] = (uint8_t)g_vals[i].len; out[ 7 + k ] = 0; memcpy( out + 8 + k, g_vals[i].data, g_vals[i].len );
        *outlen = 8 + k + g_vals[i].len;
        return ST_OK;
      }
      if ( n < 1 || n < 1u + q[0] || q[0] > 31 ) { out[0] = ST_BAD_ARGS; return ST_OK; }
      for ( i = 0; i < 8; i++ )
        if ( g_vals[i].used && strlen( g_vals[i].name ) == q[0] && !strncasecmp( g_vals[i].name, (const char *)q + 1, q[0] ) ) break;
      if ( p[0] == 0 || p[0] == 4 ) {
        if ( i == 8 ) { out[0] = ST_NOT_FOUND; return ST_OK; }
        if ( p[0] == 4 ) { g_vals[i].used = 0; return ST_OK; }
        memcpy( out + 1, &g_vals[i].type, 4 ); out[5] = (uint8_t)g_vals[i].len; out[6] = 0;
        memcpy( out + 7, g_vals[i].data, g_vals[i].len );
        *outlen = 7 + g_vals[i].len;
        return ST_OK;
      }
      if ( p[0] == 1 ) {
        unsigned nl = q[0], dl;
        if ( n < 1 + nl + 6 || ( dl = q[ 5 + nl ] | ( q[ 6 + nl ] << 8 ) ) > 64 || n < 1 + nl + 6 + dl ) { out[0] = ST_BAD_ARGS; return ST_OK; }
        if ( i == 8 ) for ( i = 0; i < 8 && g_vals[i].used; i++ ) ;
        if ( i == 8 ) { out[0] = ST_OTHER; return ST_OK; }
        memcpy( g_vals[i].name, q + 1, nl ); g_vals[i].name[ nl ] = 0;
        memcpy( &g_vals[i].type, q + 1 + nl, 4 ); memcpy( g_vals[i].data, q + 7 + nl, dl );
        g_vals[i].len = dl; g_vals[i].used = 1;
        return ST_OK;
      }
      out[0] = ST_BAD_ARGS;
      return ST_OK;
    }
  }
  return ST_BAD_ARGS;
}

void os_tick_soon( void ) { }
void os_tick_fine( int on ) { fprintf( g_log, "clock %s\n", on ? "fine" : "coarse" ); fflush( g_log ); }

/* The ticker: every few milliseconds, or sooner when the core says so. */
static void *tick_thread( void *arg )
{
  (void)arg;
  for ( ;; ) {
    uint32_t next;
    pthread_mutex_lock( &g_lock );
    next = core_tick( );
    pthread_mutex_unlock( &g_lock );
    usleep( ( next > 5 ? 5 : next ) * 1000 );
  }
  return NULL;
}

void os_reboot( void )
{
  fprintf( g_log, "reboot\n" ); fflush( g_log );
}

int main( int argc, char **argv )
{
  struct sockaddr_in sa;
  char logname[ 1024 ];
  int ls, on = 1;

  if ( argc < 3 ) { fprintf( stderr, "comradnt-test PORT ROOT [8|24]\n" ); return 2; }
  g_port = atoi( argv[1] ); g_root = argv[2];
  if ( argc > 3 ) g_bits = atoi( argv[3] );
  snprintf( logname, sizeof( logname ), "%s/desktop.log", g_root );
  g_log = fopen( logname, "w" );
  if ( !g_log ) return 2;
  signal( SIGPIPE, SIG_IGN );
  signal( SIGCHLD, SIG_IGN );
  core_init( );
  shell_start( );
  { pthread_t t; pthread_create( &t, NULL, tick_thread, NULL ); }

  ls = socket( AF_INET, SOCK_STREAM, 0 );
  setsockopt( ls, SOL_SOCKET, SO_REUSEADDR, &on, sizeof( on ) );
  memset( &sa, 0, sizeof( sa ) );
  sa.sin_family = AF_INET; sa.sin_port = htons( (uint16_t)g_port ); sa.sin_addr.s_addr = htonl( INADDR_LOOPBACK );
  if ( bind( ls, (struct sockaddr *)&sa, sizeof( sa ) ) || listen( ls, 1 ) ) { perror( "listen" ); return 2; }
  for ( ;; ) {
    uint8_t buf[ 8192 ];
    ssize_t n;
    int s = accept( ls, NULL, NULL );
    if ( s < 0 ) continue;
    setsockopt( s, IPPROTO_TCP, TCP_NODELAY, &on, sizeof( on ) );
    pthread_mutex_lock( &g_lock );
    core_reset( LINK_NET );
    g_sock = s;
    core_hello( LINK_NET );
    pthread_mutex_unlock( &g_lock );
    while ( ( n = recv( s, buf, sizeof( buf ), 0 ) ) > 0 ) {
      pthread_mutex_lock( &g_lock );
      core_feed( LINK_NET, buf, (unsigned)n );
      pthread_mutex_unlock( &g_lock );
    }
    pthread_mutex_lock( &g_lock );
    g_sock = -1;
    pthread_mutex_unlock( &g_lock );
    close( s );
  }
}
