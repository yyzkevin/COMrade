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
