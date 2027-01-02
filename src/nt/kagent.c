/*
   kagent.c - COMRADNT.SYS as an agent of its own: the serial line and
   COMRADE's protocol in the kernel, from the start of Windows' own start.

   Loaded as a boot driver (with the kernel, before any disk driver has run)
   the driver takes the serial port itself - the 16550 by its registers, its
   interrupt connected here - and tells Windows the port is taken the way the
   kernel debugger does (KdComPortInUse), so that Windows' serial driver
   leaves it alone.  From then on:

     - until COMRADE's service runs (and whenever it doesn't: stopped, not
       started, stuck behind whatever keeps Windows from getting there) the
       driver answers COMRADE's frames itself: PING, memory by physical and
       linear address, I/O ports, files, the modules the kernel has loaded,
       the registry, a restart.  Same frames, same CRC, same payloads as
       every COMRADE (doc/PROTOCOL.md); HELLO's "windows" byte is 4 then.
     - once the service has attached (IOCTL_COMRADNT_SER_ATTACH) the driver
       is its serial port: bytes that come in are the service's to read,
       bytes it writes go out.  When the service lets go, or ends without
       letting go, the driver answers again.
     - when Windows stops (a blue screen), the kernel calls bugcheck() below.
       It says so on the line by itself (WIN_EVENT, first byte 3: the stop
       code and its four parameters) and then goes on answering for a while
       with the machine stopped: memory that is there, ports, the stop, the
       modules as they were, a restart.  Windows' own handling (the dump,
       the restart it is set to) goes on when the host lets it, or after
       the host has been silent for the time below.
     - at its own start, before any later driver has run, it listens a
       moment for a host that wants Windows held right there (NT_HOLD): the
       registry can then be changed - a driver that stops Windows turned
       off - before that driver gets its turn.

   What runs where: the interrupt fills and empties two rings; a system
   thread takes the frames apart and answers them (the registry and files
   want a thread); in the stop and at the driver's own start the port is
   polled instead, with interrupts off.
*/

#include <ntddk.h>
#include <stdint.h>
#define TYPES_H
#include "../proto.h"
#include "comradnt.h"
#include "kdrv.h"
#include "version.h"

/* what Open Watcom's DDK headers and libraries don't have (build-nt.sh imports them by name) */
__declspec( dllimport ) extern PUCHAR KdComPortInUse;             /* the HAL's: the port the kernel debugger has */
__declspec( dllimport ) extern ULONG  KiBugCheckData[ 5 ];        /* the kernel's: the stop code and its parameters */
NTSYSAPI NTSTATUS NTAPI ZwQuerySystemInformation( ULONG, PVOID, ULONG, PULONG );
NTHALAPI VOID     NTAPI HalReturnToFirmware( ULONG );

#define SYNC         0xAB
#define K_CHUNK      4096u
#define K_INBUF      8192u
#define K_OUTPAY     4400u
#define RING         16384u
#define RMASK        ( RING - 1 )

#define MODE_THREAD  0          /* the thread, Windows running */
#define MODE_HOLD    1          /* the driver's own start: polled, Windows waits */
#define MODE_STOP    2          /* in the stop: polled, nothing of Windows' may be called */

#define TICKS        ( *(volatile ULONG *)0xFFDF0000UL )   /* the system's tick count, where every NT keeps it */

/* ---- the settings (the driver's Parameters key, written by COMRADNT /install) ---- */
static ULONG  cfg_port = 0, cfg_irq = 4, cfg_baud = 115200;
static ULONG  cfg_listen_ms = 250;          /* at the start: how long a host has to ask for a hold */
static ULONG  cfg_stop_s = 20;              /* in a stop: how long after the host's last request Windows waits */

/* ---- state ---- */
static BOOLEAN    u_on = FALSE, u_irqmode = FALSE, u_took_kd = FALSE;
static PKINTERRUPT u_int = NULL;
static KDPC       u_dpc, u_tdpc;
static KTIMER     u_timer;
static UCHAR      rx[ RING ], tx[ RING ];
static volatile ULONG rx_h = 0, rx_t = 0, tx_h = 0, tx_t = 0;
static ULONG      rx_lost = 0;
static KEVENT     k_wake;                   /* bytes came in (the thread's) */
static KEVENT     s_wake;                   /* bytes came in (the service's) */
static KMUTEX     k_mutex;                  /* one request at a time */
static volatile BOOLEAN s_attached = FALSE;
static BOOLEAN    k_stopped = FALSE, k_held = FALSE, k_release = FALSE, k_thread_on = FALSE;
static volatile BOOLEAN k_down = FALSE;     /* Windows is shutting down: nothing of its own is asked of it any more */
static ULONG      k_tick0 = 0, k_inc = 100000;
static ULONG      k_major = 0, k_minor = 0, k_build = 0;
static ULONG      k_stop[ 5 ];
static KBUGCHECK_CALLBACK_RECORD k_bug;
static UCHAR      k_bugbuf[ 32 ];
static UNICODE_STRING k_key;                /* the driver's own key */
static WCHAR      k_regbuf[ 200 ];

static UCHAR      fin[ K_INBUF ];
static ULONG      fin_len = 0;
static UCHAR      fout[ 8 + K_OUTPAY + 8 ];

typedef struct { ULONG base, size; CHAR name[ 24 ]; } KMOD;
#define KMODS 320
static KMOD       mods[ KMODS ];
static ULONG      mods_n = 0, mods_at = 0;

/* ------------------------------------------------------------ bytes */

static ULONG rd16( const UCHAR *p ) { return (ULONG)p[0] | ( (ULONG)p[1] << 8 ); }
static ULONG rd32( const UCHAR *p ) { return (ULONG)p[0] | ( (ULONG)p[1] << 8 ) | ( (ULONG)p[2] << 16 ) | ( (ULONG)p[3] << 24 ); }
static void wr16( UCHAR *p, ULONG v ) { p[0] = (UCHAR)v; p[1] = (UCHAR)( v >> 8 ); }
static void wr32( UCHAR *p, ULONG v ) { p[0] = (UCHAR)v; p[1] = (UCHAR)( v >> 8 ); p[2] = (UCHAR)( v >> 16 ); p[3] = (UCHAR)( v >> 24 ); }

static USHORT crc16( const UCHAR *p, ULONG n )
{
  USHORT crc = 0xFFFF;
  ULONG  i;
  int    k;
  for ( i = 0; i < n; i++ ) {
    crc ^= (USHORT)( (USHORT)p[i] << 8 );
    for ( k = 0; k < 8; k++ ) crc = (USHORT)( ( crc & 0x8000 ) ? ( crc << 1 ) ^ 0x1021 : ( crc << 1 ) );
  }
  return crc;
}

static ULONG crc32_more( ULONG crc, const UCHAR *p, ULONG n )
{
  ULONG i;
  int   k;
  for ( i = 0; i < n; i++ ) {
    crc ^= p[i];
    for ( k = 0; k < 8; k++ ) crc = ( crc & 1 ) ? ( crc >> 1 ) ^ 0xEDB88320UL : ( crc >> 1 );
  }
  return crc;
}

static void copy( UCHAR *d, const UCHAR *s, ULONG n ) { while ( n-- ) *d++ = *s++; }
static void fill( UCHAR *d, UCHAR v, ULONG n ) { while ( n-- ) *d++ = v; }

/* ms since the driver started (from the tick count: it stands still in a stop) */
static ULONG uptime_ms( void )
{
  ULONG t = TICKS - k_tick0, per = k_inc / 100;          /* per: a tick in 1/100 ms */
  return t * ( per / 100 ) + ( t * ( per % 100 ) ) / 100;
}

/* ------------------------------------------------------------ the 16550 */

#define UIN( r )      READ_PORT_UCHAR( (PUCHAR)( cfg_port + ( r ) ) )
#define UOUT( r, v )  WRITE_PORT_UCHAR( (PUCHAR)( cfg_port + ( r ) ), (UCHAR)( v ) )

static BOOLEAN uart_init( void )
{
  ULONG div = cfg_baud ? 115200UL / cfg_baud : 1;
  if ( !div ) div = 1;
  UOUT( 7, 0x5A ); if ( UIN( 7 ) != 0x5A ) return FALSE;       /* no chip there */
  UOUT( 7, 0xA5 ); if ( UIN( 7 ) != 0xA5 ) return FALSE;
  UOUT( 1, 0 );                                  /* its interrupts off for now */
  UOUT( 3, 0x80 ); UOUT( 0, div & 0xFF ); UOUT( 1, div >> 8 );
  UOUT( 3, 0x03 );                               /* 8 bits, no parity, 1 stop */
  UOUT( 2, 0x87 );                               /* FIFOs on and emptied, an interrupt at 8 bytes */
  UOUT( 4, 0x0B );                               /* DTR, RTS, and OUT2: the interrupt line */
  (void)UIN( 5 ); (void)UIN( 0 ); (void)UIN( 6 ); (void)UIN( 2 );
  return TRUE;
}

/* What the chip has is taken, what there is to send is given: from the
   interrupt, or (without one) from the timer.  -> bytes came in. */
static BOOLEAN uart_pump( void )
{
  BOOLEAN got = FALSE;
  ULONG   n;
  for ( n = 0; n < 256 && ( UIN( 5 ) & 0x01 ); n++ ) {
    UCHAR b = UIN( 0 );
    ULONG h = rx_h;
    if ( ( ( h + 1 ) & RMASK ) == rx_t ) rx_lost++;
    else { rx[ h ] = b; rx_h = ( h + 1 ) & RMASK; }
    got = TRUE;
  }
  if ( UIN( 5 ) & 0x20 )
    for ( n = 0; n < 16 && tx_t != tx_h; n++ ) { UOUT( 0, tx[ tx_t ] ); tx_t = ( tx_t + 1 ) & RMASK; }
  if ( u_irqmode ) {
    /* "Ready for more" is asked for anew each time, off and on again: the chip says it once, and reading
       its interrupt register takes that word away.  A reader that then stops (the interrupt routine has
       an end to its patience) would wait for ever for a word already said, with bytes still to send -
       which is what happened: an answer over a kilobyte stopped part-way, on a chip that sends at once. */
    UOUT( 1, 0x01 );
    if ( tx_t != tx_h ) UOUT( 1, 0x03 );
  }
  return got;
}

static BOOLEAN NTAPI uart_isr( PKINTERRUPT i, PVOID ctx )
{
  UCHAR   iir = UIN( 2 );
  BOOLEAN got = FALSE;
  ULONG   n;
  (void)i; (void)ctx;
  if ( iir & 1 ) return FALSE;                   /* not ours */
  /* The line is edge-triggered: every cause has to be gone before this returns, or no edge comes again. */
  for ( n = 0; n < 256 && !( iir & 1 ); n++ ) {
    if ( uart_pump( ) ) got = TRUE;
    (void)UIN( 6 );
    iir = UIN( 2 );
  }
  if ( got ) KeInsertQueueDpc( &u_dpc, NULL, NULL );
  return TRUE;
}

static VOID NTAPI uart_dpc( PKDPC d, PVOID ctx, PVOID a, PVOID b )
{
  (void)d; (void)ctx; (void)a; (void)b;
  KeSetEvent( s_attached ? &s_wake : &k_wake, 0, FALSE );
}

static VOID NTAPI uart_tick( PKDPC d, PVOID ctx, PVOID a, PVOID b )     /* no interrupt: every clock tick */
{
  (void)d; (void)ctx; (void)a; (void)b;
  if ( uart_pump( ) ) KeSetEvent( s_attached ? &s_wake : &k_wake, 0, FALSE );
}

static BOOLEAN NTAPI uart_kick( PVOID ctx )
{
  (void)ctx;
  uart_pump( );
  return TRUE;
}

/* Queue bytes to go out; waits while the ring is full.  A thread's call. */
VOID k_serial_write( const UCHAR *p, ULONG n )
{
  ULONG waited = 0;
  while ( n && u_on ) {
    ULONG h = tx_h, room = ( tx_t - h - 1 ) & RMASK, k = n < room ? n : room, i;
    for ( i = 0; i < k; i++ ) tx[ ( h + i ) & RMASK ] = p[i];
    tx_h = ( h + k ) & RMASK;
    p += k; n -= k;
    if ( u_irqmode ) KeSynchronizeExecution( u_int, uart_kick, NULL );
    if ( n ) {
      LARGE_INTEGER t;
      t.QuadPart = -20000;                       /* 2 ms */
      KeDelayExecutionThread( KernelMode, FALSE, &t );
      if ( ( waited += 2 ) > 10000 ) break;       /* nobody takes it: let it go */
    } else waited = 0;
  }
}

/* Take what has come in, for the service.  -> bytes. */
ULONG k_serial_read( UCHAR *out, ULONG cap )
{
  ULONG n = 0;
  while ( n < cap && rx_t != rx_h ) { out[ n++ ] = rx[ rx_t ]; rx_t = ( rx_t + 1 ) & RMASK; }
  return n;
}

/* polled, for the stop and the hold */
static void raw_put( UCHAR b )
{
  ULONG n;
  for ( n = 0; n < 20000 && !( UIN( 5 ) & 0x20 ); n++ ) KeStallExecutionProcessor( 10 );
  UOUT( 0, b );
}
static BOOLEAN raw_get( UCHAR *b )
{
  if ( !( UIN( 5 ) & 0x01 ) ) return FALSE;
  *b = UIN( 0 );
  return TRUE;
}

/* ------------------------------------------------------------ frames out */

#define PAYK  ( fout + 6 )

static void send_frame( UCHAR op, ULONG reqId, ULONG plen, int mode )
{
  USHORT crc;
  ULONG  i;
  fout[0] = SYNC; fout[1] = op;
  wr16( fout + 2, reqId ); wr16( fout + 4, plen );
  crc = crc16( fout + 1, 5 + plen );
  fout[ 6 + plen ] = (UCHAR)crc; fout[ 7 + plen ] = (UCHAR)( crc >> 8 );
  if ( mode == MODE_THREAD ) k_serial_write( fout, 8 + plen );
  else for ( i = 0; i < 8 + plen; i++ ) raw_put( fout[i] );
}

static ULONG hello( UCHAR *p )
{
  static const CHAR name[] = "COMRADNT/" COMRADE_VERSION;
  ULONG ml = sizeof( name ) - 1;
  p[0] = PROTO_VER; p[1] = 80; p[2] = 25;
  wr16( p + 3, K_CHUNK );
  wr16( p + 5, ml );
  copy( p + 7, (const UCHAR *)name, ml );
  p += 7 + ml;
  fill( p, 0, 15 );
  p[0] = 1 | 4;                                  /* its own link code; serial */
  p[11] = 4;                                     /* Windows NT, the kernel driver alone */
  wr16( p + 12, ( k_major << 8 ) | ( k_minor & 0xFF ) );
  p[14] = (UCHAR)( ( k_held ? 1 : 0 ) | ( k_stopped ? 2 : 0 ) );
  return 7 + ml + 15;
}

/* ------------------------------------------------------------ memory */

static UCHAR st_of( NTSTATUS st )
{
  if ( NT_SUCCESS( st ) ) return ST_OK;
  switch ( st ) {
    case STATUS_OBJECT_NAME_NOT_FOUND: case STATUS_OBJECT_PATH_NOT_FOUND: case STATUS_NO_SUCH_FILE:
    case STATUS_NO_SUCH_DEVICE: case STATUS_OBJECT_NAME_INVALID: case STATUS_OBJECT_PATH_INVALID:
    case STATUS_ACCESS_VIOLATION:
      return ST_NOT_FOUND;
    case STATUS_ACCESS_DENIED: case STATUS_SHARING_VIOLATION: case STATUS_MEDIA_WRITE_PROTECTED:
      return ST_ACCESS;
    case STATUS_END_OF_FILE: case STATUS_NO_MORE_ENTRIES: case STATUS_NO_MORE_FILES:
      return ST_EOF;
    case STATUS_INVALID_PARAMETER:
      return ST_BAD_ARGS;
  }
  return ST_OTHER;
}

/* In a stop nothing may be mapped: memory is read where it is, if it is there. */
static UCHAR peek_stopped( ULONG addr, UCHAR *out, ULONG len )
{
  ULONG a, end = addr + len;
  if ( end < addr ) return ST_BAD_ARGS;
  for ( a = addr & ~0xFFFUL; a < end; a += 0x1000 ) {
    if ( !MmIsAddressValid( (PVOID)a ) ) return ST_NOT_FOUND;
    if ( a + 0x1000 < a ) break;
  }
  copy( out, (const UCHAR *)addr, len );
  return ST_OK;
}

/* ------------------------------------------------------------ the modules */

typedef struct {
  ULONG  reserved[ 2 ];
  PVOID  base;
  ULONG  size, flags;
  USHORT index, unknown, loads, name_at;
  CHAR   path[ 256 ];
} SYSMOD;

/* The kernel's list of what it has loaded, kept here so that a stop can still tell it. */
static void mods_refresh( void )
{
  ULONG   need = 0, n, i, k;
  PUCHAR  buf;
  SYSMOD *m;

  ZwQuerySystemInformation( 11, &need, 0, &need );            /* how much it takes */
  if ( !need || need > 0x40000 ) need = 0x10000;
  buf = (PUCHAR)ExAllocatePool( NonPagedPool, need + 4096 );     /* (never paged: nothing here may wait for the disk) */
  if ( !buf ) return;
  if ( NT_SUCCESS( ZwQuerySystemInformation( 11, buf, need + 4096, &need ) ) ) {
    n = *(PULONG)buf;
    m = (SYSMOD *)( buf + sizeof( ULONG ) );
    if ( n > KMODS ) n = KMODS;
    for ( i = 0; i < n; i++ ) {
      const CHAR *nm = m[i].path + ( m[i].name_at < 255 ? m[i].name_at : 0 );
      mods[i].base = (ULONG)m[i].base; mods[i].size = m[i].size;
      for ( k = 0; k < sizeof( mods[i].name ) - 1 && nm[k]; k++ ) mods[i].name[k] = nm[k];
      mods[i].name[k] = 0;
    }
    mods_n = n;
    mods_at = TICKS;
  }
  ExFreePool( buf );
}

/* ------------------------------------------------------------ names */

/* A path off the wire as the kernel wants it.  "C:\X" is \DosDevices\C:\X; one that begins with a
   backslash is the kernel's own name already (\SystemRoot\system32\..., \Device\Harddisk0\Partition1\...). */
static BOOLEAN nt_path( const UCHAR *p, ULONG n, WCHAR *w, ULONG cap, UNICODE_STRING *u )
{
  static const WCHAR dos[] = L"\\DosDevices\\";
  ULONG i = 0, k;
  if ( !n || n + 16 > cap ) return FALSE;
  if ( p[0] != '\\' ) for ( ; dos[i]; i++ ) w[i] = dos[i];
  for ( k = 0; k < n; k++ ) w[ i++ ] = (WCHAR)p[k];
  w[i] = 0;
  u->Buffer = w; u->Length = (USHORT)( i * 2 ); u->MaximumLength = (USHORT)( i * 2 + 2 );
  return TRUE;
}

/* A registry key off the wire: HKLM\... is \Registry\Machine\..., HKU\... \Registry\User\...;
   one that begins with a backslash is the kernel's own name. */
static BOOLEAN reg_path( const UCHAR *p, ULONG n, WCHAR *w, ULONG cap, UNICODE_STRING *u )
{
  static const WCHAR hklm[] = L"\\Registry\\Machine", hku[] = L"\\Registry\\User";
  const WCHAR *pre = NULL;
  ULONG i = 0, k = 0;
  if ( !n || n + 24 > cap ) return FALSE;
  if ( n >= 4 && ( p[0] | 0x20 ) == 'h' && ( p[1] | 0x20 ) == 'k' && ( p[2] | 0x20 ) == 'l' && ( p[3] | 0x20 ) == 'm' ) { pre = hklm; k = 4; }
  else if ( n >= 3 && ( p[0] | 0x20 ) == 'h' && ( p[1] | 0x20 ) == 'k' && ( p[2] | 0x20 ) == 'u' ) { pre = hku; k = 3; }
  else if ( p[0] != '\\' ) return FALSE;
  if ( pre ) for ( ; pre[i]; i++ ) w[i] = pre[i];
  for ( ; k < n; k++ ) w[ i++ ] = (WCHAR)p[k];
  w[i] = 0;
  u->Buffer = w; u->Length = (USHORT)( i * 2 ); u->MaximumLength = (USHORT)( i * 2 + 2 );
  return TRUE;
}

static void uname( const UCHAR *p, ULONG n, WCHAR *w, UNICODE_STRING *u )
{
  ULONG i;
  for ( i = 0; i < n; i++ ) w[i] = (WCHAR)p[i];
  w[n] = 0;
  u->Buffer = w; u->Length = (USHORT)( n * 2 ); u->MaximumLength = (USHORT)( n * 2 + 2 );
}

/* ------------------------------------------------------------ files */

static WCHAR  wbuf[ 600 ];
static UCHAR  scratch[ 4608 ];

static NTSTATUS file_open( const UCHAR *path, ULONG pl, ACCESS_MASK acc, ULONG disp, PHANDLE h )
{
  UNICODE_STRING    u;
  OBJECT_ATTRIBUTES oa;
  IO_STATUS_BLOCK   io;
  if ( !nt_path( path, pl, wbuf, sizeof( wbuf ) / 2, &u ) ) return STATUS_INVALID_PARAMETER;
  InitializeObjectAttributes( &oa, &u, OBJ_CASE_INSENSITIVE, NULL, NULL );
  return ZwCreateFile( h, acc | SYNCHRONIZE, &oa, &io, NULL, FILE_ATTRIBUTE_NORMAL,
                       FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, disp,
                       FILE_SYNCHRONOUS_IO_NONALERT | FILE_NON_DIRECTORY_FILE, NULL, 0 );
}

static ULONG file_size( HANDLE h )
{
  FILE_STANDARD_INFORMATION si;
  IO_STATUS_BLOCK           io;
  if ( !NT_SUCCESS( ZwQueryInformationFile( h, &io, &si, sizeof( si ), FileStandardInformation ) ) ) return 0;
  return si.EndOfFile.HighPart ? 0xFFFFFFFFUL : si.EndOfFile.LowPart;
}

/* FILE_READ: [len:2][path][offset:4][max:2] -> [status][total:4][offset:4][got:2][bytes] */
static ULONG k_file_read( const UCHAR *p, ULONG plen, UCHAR *out )
{
  ULONG pl, off, max, total = 0, got = 0;
  HANDLE h;
  NTSTATUS st;
  if ( plen < 2 || plen < 2 + ( pl = rd16( p ) ) + 6 ) { out[0] = ST_BAD_ARGS; return 0; }
  off = rd32( p + 2 + pl ); max = rd16( p + 6 + pl );
  if ( max > K_CHUNK ) max = K_CHUNK;
  st = file_open( p + 2, pl, FILE_READ_DATA | FILE_READ_ATTRIBUTES, FILE_OPEN, &h );
  if ( NT_SUCCESS( st ) ) {
    total = file_size( h );
    if ( off < total && max ) {
      IO_STATUS_BLOCK io;
      LARGE_INTEGER   at;
      at.HighPart = 0; at.LowPart = off;
      st = ZwReadFile( h, NULL, NULL, NULL, &io, out + 11, max, &at, NULL );
      if ( NT_SUCCESS( st ) ) got = (ULONG)io.Information;
      else if ( st == STATUS_END_OF_FILE ) st = STATUS_SUCCESS;
    }
    ZwClose( h );
  }
  out[0] = st_of( st ); wr32( out + 1, total ); wr32( out + 5, off ); wr16( out + 9, got );
  return 11 + got;
}

/* FILE_WRITE: [len:2][path][flags][offset:4][n:2][bytes] -> [status][written:4] */
static ULONG k_file_write( const UCHAR *p, ULONG plen, UCHAR *out )
{
  ULONG pl, off, n, written = 0;
  UCHAR flags;
  HANDLE h;
  NTSTATUS st;
  if ( plen < 2 || plen < 2 + ( pl = rd16( p ) ) + 7 ) { out[0] = ST_BAD_ARGS; return 0; }
  flags = p[ 2 + pl ]; off = rd32( p + 3 + pl ); n = rd16( p + 7 + pl );
  if ( plen < 2 + pl + 7 + n ) { out[0] = ST_BAD_ARGS; return 0; }
  st = file_open( p + 2, pl, FILE_WRITE_DATA | FILE_READ_ATTRIBUTES | ( ( flags & WF_APPEND ) ? FILE_APPEND_DATA : 0 ),
                  ( flags & WF_TRUNC ) ? FILE_OVERWRITE_IF : FILE_OPEN_IF, &h );
  if ( NT_SUCCESS( st ) ) {
    IO_STATUS_BLOCK io;
    LARGE_INTEGER   at;
    at.HighPart = 0; at.LowPart = ( flags & WF_APPEND ) ? file_size( h ) : off;
    if ( n ) {
      st = ZwWriteFile( h, NULL, NULL, NULL, &io, (PVOID)( p + 9 + pl ), n, &at, NULL );
      if ( NT_SUCCESS( st ) ) written = (ULONG)io.Information;
    }
    ZwClose( h );
  }
  out[0] = st_of( st ); wr32( out + 1, written );
  return 5;
}

/* FILE_HASH: [len:2][path] -> [status][length:4][crc32:4] */
static ULONG k_file_hash( const UCHAR *p, ULONG plen, UCHAR *out )
{
  ULONG pl, total = 0, at = 0, crc = 0xFFFFFFFFUL;
  HANDLE h;
  NTSTATUS st;
  if ( plen < 2 || plen < 2 + ( pl = rd16( p ) ) ) { out[0] = ST_BAD_ARGS; return 0; }
  st = file_open( p + 2, pl, FILE_READ_DATA | FILE_READ_ATTRIBUTES, FILE_OPEN, &h );
  if ( NT_SUCCESS( st ) ) {
    total = file_size( h );
    while ( at < total ) {
      IO_STATUS_BLOCK io;
      LARGE_INTEGER   o;
      o.HighPart = 0; o.LowPart = at;
      st = ZwReadFile( h, NULL, NULL, NULL, &io, scratch, 4096, &o, NULL );
      if ( !NT_SUCCESS( st ) || !io.Information ) break;
      crc = crc32_more( crc, scratch, (ULONG)io.Information );
      at += (ULONG)io.Information;
    }
    if ( st == STATUS_END_OF_FILE ) st = STATUS_SUCCESS;
    ZwClose( h );
  }
  out[0] = st_of( st ); wr32( out + 1, at ); wr32( out + 5, ~crc );
  return 9;
}

/* ------------------------------------------------------------ the registry */

static NTSTATUS key_open( const UCHAR *p, ULONG n, ACCESS_MASK acc, BOOLEAN make, PHANDLE h )
{
  UNICODE_STRING    u;
  OBJECT_ATTRIBUTES oa;
  ULONG             disp;
  if ( !reg_path( p, n, wbuf, sizeof( wbuf ) / 2, &u ) ) return STATUS_INVALID_PARAMETER;
  InitializeObjectAttributes( &oa, &u, OBJ_CASE_INSENSITIVE, NULL, NULL );
  if ( make ) return ZwCreateKey( h, acc, &oa, 0, NULL, REG_OPTION_NON_VOLATILE, &disp );
  return ZwOpenKey( h, acc, &oa );
}

/* NT_REG (doc/PROTOCOL.md): [what][key len:2][key]...  Names and text travel as bytes (Latin-1);
   a value's data travels as the registry has it. */
static ULONG k_reg( const UCHAR *p, ULONG plen, UCHAR *out )
{
  static WCHAR vname[ 260 ];
  UNICODE_STRING vn;
  HANDLE   h;
  NTSTATUS st;
  ULONG    kl, got = 0, n, i;
  const UCHAR *q;
  UCHAR    what;

  out[0] = ST_BAD_ARGS;
  if ( plen < 3 || plen < 3 + ( kl = rd16( p + 1 ) ) ) return 1;
  what = p[0]; q = p + 3 + kl; n = plen - 3 - kl;
  switch ( what ) {
    case 0:                                      /* a value: [n][name] -> [status][type:4][len:2][data] */
    case 4:                                      /* delete a value: [n][name] -> [status] */
      if ( n < 1 || n < 1u + q[0] ) return 1;
      st = key_open( p + 3, kl, what == 0 ? KEY_QUERY_VALUE : KEY_SET_VALUE, FALSE, &h );
      if ( !NT_SUCCESS( st ) ) { out[0] = st_of( st ); return 1; }
      uname( q + 1, q[0], vname, &vn );
      if ( what == 4 ) {
        out[0] = st_of( ZwDeleteValueKey( h, &vn ) );
        ZwClose( h );
        return 1;
      }
      st = ZwQueryValueKey( h, &vn, KeyValuePartialInformation, scratch, sizeof( scratch ), &got );
      ZwClose( h );
      out[0] = st_of( st );
      if ( NT_SUCCESS( st ) ) {
        PKEY_VALUE_PARTIAL_INFORMATION v = (PKEY_VALUE_PARTIAL_INFORMATION)scratch;
        ULONG dl = v->DataLength > 4000 ? 4000 : v->DataLength;
        wr32( out + 1, v->Type ); wr16( out + 5, dl );
        copy( out + 7, v->Data, dl );
        return 7 + dl;
      }
      return 1;
    case 1: {                                    /* set: [n][name][type:4][len:2][data], [flags: 1 make the key] -> [status] */
      ULONG nl, type, dl;
      if ( n < 1 || n < 1u + ( nl = q[0] ) + 6 ) return 1;
      type = rd32( q + 1 + nl ); dl = rd16( q + 5 + nl );
      if ( n < 1 + nl + 6 + dl ) return 1;
      st = key_open( p + 3, kl, KEY_SET_VALUE, (BOOLEAN)( n > 1 + nl + 6 + dl && ( q[ 7 + nl + dl ] & 1 ) ), &h );
      if ( !NT_SUCCESS( st ) ) { out[0] = st_of( st ); return 1; }
      uname( q + 1, nl, vname, &vn );
      copy( scratch, q + 7 + nl, dl );           /* (aligned, for the kernel) */
      st = ZwSetValueKey( h, &vn, 0, type, scratch, dl );
      if ( NT_SUCCESS( st ) ) ZwFlushKey( h );
      ZwClose( h );
      out[0] = st_of( st );
      return 1;
    }
    case 2:                                      /* the n-th key inside: [index:4] -> [status][n][name] */
    case 3: {                                    /* the n-th value: [index:4] -> [status][type:4][n][name][len:2][data] */
      ULONG index;
      if ( n < 4 ) return 1;
      index = rd32( q );
      st = key_open( p + 3, kl, what == 2 ? KEY_ENUMERATE_SUB_KEYS : KEY_QUERY_VALUE, FALSE, &h );
      if ( !NT_SUCCESS( st ) ) { out[0] = st_of( st ); return 1; }
      if ( what == 2 ) {
        PKEY_BASIC_INFORMATION b = (PKEY_BASIC_INFORMATION)scratch;
        st = ZwEnumerateKey( h, index, KeyBasicInformation, scratch, sizeof( scratch ), &got );
        ZwClose( h );
        out[0] = st_of( st );
        if ( !NT_SUCCESS( st ) ) return 1;
        n = b->NameLength / 2; if ( n > 255 ) n = 255;
        out[1] = (UCHAR)n;
        for ( i = 0; i < n; i++ ) out[ 2 + i ] = (UCHAR)( b->Name[i] < 256 ? b->Name[i] : '?' );
        return 2 + n;
      } else {
        PKEY_VALUE_FULL_INFORMATION v = (PKEY_VALUE_FULL_INFORMATION)scratch;
        ULONG dl;
        st = ZwEnumerateValueKey( h, index, KeyValueFullInformation, scratch, sizeof( scratch ), &got );
        ZwClose( h );
        out[0] = st_of( st );
        if ( !NT_SUCCESS( st ) ) return 1;
        n = v->NameLength / 2; if ( n > 255 ) n = 255;
        dl = v->DataLength > 2000 ? 2000 : v->DataLength;
        wr32( out + 1, v->Type ); out[5] = (UCHAR)n;
        for ( i = 0; i < n; i++ ) out[ 6 + i ] = (UCHAR)( v->Name[i] < 256 ? v->Name[i] : '?' );
        wr16( out + 6 + n, dl );
        copy( out + 8 + n, scratch + v->DataOffset, dl );
        return 8 + n + dl;
      }
    }
  }
  return 1;
}

/* ------------------------------------------------------------ what it tells of itself */

/* NT_INFO -> [status][flags][major][minor][build:2][up ms:4][modules:2][port:2][irq][baud:4]
              [stop code:4][its four parameters:16][bytes lost:4][hold s:2]
   flags: 1 the service has the line, 2 the line has its interrupt, 4 Windows has stopped,
          8 held at its start, 16 the driver has the serial port, 32 Windows is shutting down */
static ULONG k_info( UCHAR *out )
{
  ULONG i;
  out[0] = ST_OK;
  out[1] = (UCHAR)( ( s_attached ? 1 : 0 ) | ( u_irqmode ? 2 : 0 ) | ( k_stopped ? 4 : 0 ) | ( k_held ? 8 : 0 ) | ( u_on ? 16 : 0 )
                    | ( k_down ? 32 : 0 ) );
  out[2] = (UCHAR)k_major; out[3] = (UCHAR)k_minor; wr16( out + 4, k_build );
  wr32( out + 6, uptime_ms( ) ); wr16( out + 10, mods_n );
  wr16( out + 12, cfg_port ); out[14] = (UCHAR)cfg_irq; wr32( out + 15, cfg_baud );
  for ( i = 0; i < 5; i++ ) wr32( out + 19 + i * 4, k_stop[i] );
  wr32( out + 39, rx_lost ); wr16( out + 43, cfg_stop_s );
  return 45;
}

/* NT_MODS [from:2] -> [status][count:2][more]{[base:4][size:4][n][name]}: what the kernel has loaded, in its order */
static ULONG k_mods( const UCHAR *p, ULONG plen, UCHAR *out, int mode )
{
  ULONG from = plen >= 2 ? rd16( p ) : 0, o = 4, cnt = 0, i, k;
  if ( mode != MODE_STOP && !k_down ) mods_refresh( );
  out[0] = ST_OK; out[3] = 0;
  for ( i = from; i < mods_n; i++ ) {
    for ( k = 0; mods[i].name[k]; k++ ) ;
    if ( o + 9 + k > K_OUTPAY - 16 ) { out[3] = 1; break; }
    wr32( out + o, mods[i].base ); wr32( out + o + 4, mods[i].size ); out[ o + 8 ] = (UCHAR)k;
    copy( out + o + 9, (const UCHAR *)mods[i].name, k );
    o += 9 + k; cnt++;
  }
  wr16( out + 1, cnt );
  return o;
}

/* ------------------------------------------------------------ a request */

/* The answer's payload into out; -> its length, and its opcode in *rop. */
ULONG k_handle( UCHAR op, const UCHAR *p, ULONG plen, UCHAR *out, UCHAR *rop, int mode )
{
  *rop = (UCHAR)( op | 0x80 );
  switch ( op ) {
    case OP_PING:
      *rop = OP_HELLO;
      return hello( out );

    case OP_MEM_READ: {                          /* [addr:4][len:2] -> [status][addr:4][len:2][bytes] */
      ULONG addr, len;
      if ( plen < 6 ) break;
      addr = rd32( p ); len = rd16( p + 4 );
      if ( len > K_CHUNK ) len = K_CHUNK;
      out[0] = mode == MODE_STOP ? ST_ACCESS : st_of( k_phys_copy( addr, out + 7, len, FALSE ) );
      if ( out[0] != ST_OK ) len = 0;
      wr32( out + 1, addr ); wr16( out + 5, len );
      return 7 + len;
    }
    case OP_MEM_WRITE: {                         /* [addr:4][len:2][bytes] -> [status][len:2] */
      ULONG len;
      if ( plen < 6 || plen < 6 + ( len = rd16( p + 4 ) ) ) break;
      out[0] = mode == MODE_STOP ? ST_ACCESS : st_of( k_phys_copy( rd32( p ), (PUCHAR)( p + 6 ), len, TRUE ) );
      wr16( out + 1, out[0] == ST_OK ? len : 0 );
      return 3;
    }
    case OP_WIN_PEEK: {                          /* [addr:4][len:2] -> [status][bytes] */
      ULONG len;
      if ( plen < 6 ) { out[0] = ST_BAD_ARGS; return 1; }
      len = rd16( p + 4 );
      if ( len > K_CHUNK ) len = K_CHUNK;
      out[0] = mode == MODE_STOP ? peek_stopped( rd32( p ), out + 1, len )
                                 : st_of( k_virt_copy( rd32( p ), out + 1, len, FALSE ) );
      return out[0] == ST_OK ? 1 + len : 1;
    }
    case OP_WIN_POKE:                            /* [addr:4][bytes] -> [status] */
      if ( plen < 4 ) { out[0] = ST_BAD_ARGS; return 1; }
      out[0] = mode == MODE_STOP ? ST_ACCESS : st_of( k_virt_copy( rd32( p ), (PUCHAR)( p + 4 ), plen - 4, TRUE ) );
      return 1;

    case OP_IO_IN: {                             /* [port:2][width] -> [status][width][value:4] */
      ULONG v = 0;
      if ( plen < 3 ) break;
      out[0] = ST_OK; out[1] = p[2];
      if ( p[2] == 1 ) v = READ_PORT_UCHAR( (PUCHAR)rd16( p ) );
      else if ( p[2] == 2 ) v = READ_PORT_USHORT( (PUSHORT)rd16( p ) );
      else out[0] = ST_BAD_ARGS;
      wr32( out + 2, v );
      return 6;
    }
    case OP_IO_OUT:                              /* [port:2][width][value:4] -> [status] */
      if ( plen < 7 ) break;
      out[0] = ST_OK;
      if ( p[2] == 1 ) WRITE_PORT_UCHAR( (PUCHAR)rd16( p ), (UCHAR)rd32( p + 3 ) );
      else if ( p[2] == 2 ) WRITE_PORT_USHORT( (PUSHORT)rd16( p ), (USHORT)rd32( p + 3 ) );
      else out[0] = ST_BAD_ARGS;
      return 1;

    case OP_WIN_INFO:                            /* as the service's, with 40h: the driver alone */
      fill( out, 0, 22 );
      out[0] = ST_OK; out[1] = 0x82;
      wr16( out + 2, ( k_major << 8 ) | ( k_minor & 0xFF ) );
      out[16] = 0x80 | 0x40;
      return 22;

    case OP_FILE_READ:
      if ( mode == MODE_STOP || k_down ) { *rop = OP_FILE_DATA; fill( out, 0, 11 ); out[0] = ST_ACCESS; return 11; }
      *rop = OP_FILE_DATA;
      { ULONG n = k_file_read( p, plen, out ); if ( !n ) break; return n; }
    case OP_FILE_WRITE:
      *rop = OP_FILE_WROK;
      if ( mode == MODE_STOP || k_down ) { fill( out, 0, 5 ); out[0] = ST_ACCESS; return 5; }
      { ULONG n = k_file_write( p, plen, out ); if ( !n ) break; return n; }
    case OP_FILE_HASH:
      *rop = OP_FILE_HASH_OK;
      if ( mode == MODE_STOP || k_down ) { fill( out, 0, 9 ); out[0] = ST_ACCESS; return 9; }
      { ULONG n = k_file_hash( p, plen, out ); if ( !n ) break; return n; }

    case OP_NT_INFO:
      return k_info( out );
    case OP_NT_MODS:
      return k_mods( p, plen, out, mode );
    case OP_NT_REG:
      if ( mode == MODE_STOP || k_down ) { out[0] = ST_ACCESS; return 1; }
      return k_reg( p, plen, out );
    case OP_NT_HOLD:                             /* [0] how it stands, [1] hold (at the start), [2] let Windows go on,
                                                    [3][seconds:2] how long a stop waits for the host -> [status][held][stopped] */
      if ( plen >= 1 && p[0] == 1 && mode == MODE_HOLD ) k_held = TRUE;
      if ( plen >= 1 && p[0] == 2 ) k_release = TRUE;
      if ( plen >= 3 && p[0] == 3 ) cfg_stop_s = rd16( p + 1 );
      /* [9]"STOP": stop Windows on purpose, to try what a stop looks like from the host's side */
      if ( plen >= 5 && p[0] == 9 && p[1] == 'S' && p[2] == 'T' && p[3] == 'O' && p[4] == 'P' && mode == MODE_THREAD )
        KeBugCheckEx( 0xDEADDEADUL, 0x524D4F43UL, 0, 0, 0 );
      out[0] = ST_OK; out[1] = k_held; out[2] = k_stopped;
      return 3;

    case OP_REBOOT:                              /* no answer: the machine restarts (as a reset would: nothing is put away) */
      HalReturnToFirmware( 3 );
      return 0;
  }
  *rop = OP_ERROR;
  out[0] = ST_BAD_ARGS; out[1] = 0; out[2] = 0;
  return 3;
}

/* ------------------------------------------------------------ frames in */

/* One more byte; a whole frame is answered.  -> a frame was. */
static BOOLEAN k_byte( UCHAR b, int mode )
{
  ULONG plen;
  USHORT crc;
  UCHAR rop;

  if ( fin_len == 0 && b != SYNC ) return FALSE;
  if ( fin_len >= K_INBUF ) fin_len = 0;
  fin[ fin_len++ ] = b;
  for ( ;; ) {
    ULONG i;
    if ( fin_len < 8 ) return FALSE;
    plen = rd16( fin + 4 );
    if ( plen <= K_INBUF - 8 ) {
      if ( fin_len < 8 + plen ) return FALSE;
      crc = crc16( fin + 1, 5 + plen );
      if ( fin[ 6 + plen ] == (UCHAR)crc && fin[ 7 + plen ] == (UCHAR)( crc >> 8 ) ) {
        ULONG n;
        UCHAR op = fin[1];
        ULONG id = rd16( fin + 2 );
        fin_len = 0;
        if ( mode == MODE_THREAD ) KeWaitForSingleObject( &k_mutex, Executive, KernelMode, FALSE, NULL );
        n = k_handle( op, fin + 6, plen, PAYK, &rop, mode );
        if ( op != OP_REBOOT ) send_frame( rop, id, n, mode );
        if ( mode == MODE_THREAD ) KeReleaseMutex( &k_mutex, FALSE );
        return TRUE;
      }
    }
    /* no frame begins here: on from the next SYNC */
    for ( i = 1; i < fin_len && fin[i] != SYNC; i++ ) ;
    copy( fin, fin + i, fin_len - i );
    fin_len -= i;
  }
}

/* ------------------------------------------------------------ the thread */

static VOID NTAPI k_thread( PVOID ctx )
{
  BOOLEAN was = FALSE;
  ULONG   n = 0;
  (void)ctx;
  for ( ;; ) {
    LARGE_INTEGER t;
    UCHAR b;
    t.QuadPart = -2500000;                       /* 250 ms */
    KeWaitForSingleObject( &k_wake, Executive, KernelMode, FALSE, &t );
    if ( s_attached ) { was = TRUE; continue; }
    if ( was ) {                                 /* the service let go: say who answers now */
      was = FALSE; fin_len = 0;
      KeWaitForSingleObject( &k_mutex, Executive, KernelMode, FALSE, NULL );
      send_frame( OP_HELLO, 0, hello( PAYK ), MODE_THREAD );
      KeReleaseMutex( &k_mutex, FALSE );
    }
    while ( !s_attached && rx_t != rx_h ) {
      b = rx[ rx_t ]; rx_t = ( rx_t + 1 ) & RMASK;
      k_byte( b, MODE_THREAD );
    }
    if ( !k_down && ( ++n & 7 ) == 0 && ( !mods_n || TICKS - mods_at > 300 ) ) {   /* now and then: what is loaded, for a stop */
      KeWaitForSingleObject( &k_mutex, Executive, KernelMode, FALSE, NULL );
      mods_refresh( );
      KeReleaseMutex( &k_mutex, FALSE );
    }
  }
}

/* ------------------------------------------------------------ polled: the hold and the stop */

/* The seconds of the machine's own clock (the CMOS).  Inside a stop it is the one measure of time that can
   be trusted: the tick count stands still, and a counted delay runs at whatever speed the machine has
   (under an emulator, several times too fast: a stop that should have waited 20 s waited under 6). */
static UCHAR clock_seconds( void )
{
  WRITE_PORT_UCHAR( (PUCHAR)0x70, 0x00 );
  return READ_PORT_UCHAR( (PUCHAR)0x71 );
}

/* Answer from the port itself for as long as the host goes on asking: `first_ms` for its first
   frame, `after_ms` after each one, until it says to go on.  At the driver's start the time is kept
   by KeStallExecutionProcessor; in a stop by the clock's seconds (and by a count many times as long,
   should that clock not be going). */
static void polled( int mode, ULONG first_ms, ULONG after_ms )
{
  ULONG left = first_ms * 10;                    /* in 100 us */
  ULONG secs = first_ms / 1000 + 2, n = 0;       /* a stop: seconds left */
  UCHAR was = mode == MODE_STOP ? clock_seconds( ) : 0;
  if ( mode == MODE_STOP ) left *= 30;
  fin_len = 0;
  k_release = FALSE;
  while ( left && !k_release ) {
    UCHAR b;
    if ( raw_get( &b ) ) {
      if ( k_byte( b, mode ) ) {
        if ( mode == MODE_HOLD && !k_held ) continue;      /* (a frame, but not "hold": the moment isn't lengthened) */
        left = after_ms * 10;
        if ( mode == MODE_STOP ) { left *= 30; secs = after_ms / 1000 + 2; }
      }
      continue;
    }
    KeStallExecutionProcessor( 100 );
    left--;
    if ( mode == MODE_STOP && ( ++n & 255 ) == 0 ) {
      UCHAR now = clock_seconds( );
      if ( now != was ) { was = now; if ( !--secs ) break; }
    }
  }
}

/* Windows has stopped.  Called by the kernel with everything else at a standstill. */
static VOID NTAPI bugcheck( PVOID buffer, ULONG length )
{
  ULONG i;
  (void)buffer; (void)length;
  if ( !u_on ) return;
  k_stopped = TRUE;
  for ( i = 0; i < 5; i++ ) k_stop[i] = KiBugCheckData[i];
  UOUT( 1, 0 );                                  /* the port is polled from here on */
  PAYK[0] = 3;                                   /* WIN_EVENT: Windows stopped */
  for ( i = 0; i < 5; i++ ) wr32( PAYK + 1 + i * 4, k_stop[i] );
  wr32( PAYK + 21, uptime_ms( ) );
  send_frame( OP_WIN_EVENT_IS, 0, 25, MODE_STOP );
  send_frame( OP_HELLO, 0, hello( PAYK ), MODE_STOP );
  polled( MODE_STOP, 3000, cfg_stop_s * 1000 );
}

/* ------------------------------------------------------------ the service's side */

VOID k_attach( BOOLEAN on )
{
  if ( !u_on ) return;
  if ( on ) { fin_len = 0; KeClearEvent( &s_wake ); s_attached = TRUE; }
  else if ( s_attached ) { s_attached = FALSE; KeSetEvent( &k_wake, 0, FALSE ); }
}

/* Wait up to ms for bytes to have come in. */
VOID k_serial_wait( ULONG ms )
{
  LARGE_INTEGER t;
  if ( rx_t != rx_h ) return;
  if ( !ms ) return;
  if ( ms > 2000 ) ms = 2000;
  t.LowPart = (ULONG)( -(LONG)( ms * 10000 ) ); t.HighPart = -1;       /* (relative: negative, in 100 ns) */
  KeWaitForSingleObject( &s_wake, Executive, KernelMode, FALSE, &t );
}

/* Windows is shutting down (driver.c is told so before the registry and the disks are put away).  From
   here on the driver asks Windows for nothing that could wait on them: no files, no registry, no new
   list of modules.  Left to go on asking, its thread could be waiting for a page that never comes while
   holding what the shutdown itself needs next - and Windows would never finish shutting down. */
VOID k_shutdown( VOID ) { k_down = TRUE; }

VOID k_lock( VOID )   { KeWaitForSingleObject( &k_mutex, Executive, KernelMode, FALSE, NULL ); }
VOID k_unlock( VOID ) { KeReleaseMutex( &k_mutex, FALSE ); }

VOID k_serial_info( PULONG out )
{
  out[0] = u_on ? cfg_port : 0; out[1] = cfg_irq; out[2] = cfg_baud;
  out[3] = ( u_on ? 1 : 0 ) | ( u_irqmode ? 2 : 0 ) | ( s_attached ? 4 : 0 );
}

BOOLEAN k_serial_on( VOID ) { return u_on; }

/* ------------------------------------------------------------ the start */

static ULONG param( HANDLE h, PCWSTR name, ULONG deflt )
{
  UNICODE_STRING u;
  ULONG got = 0;
  UCHAR buf[ 64 ];
  PKEY_VALUE_PARTIAL_INFORMATION v = (PKEY_VALUE_PARTIAL_INFORMATION)buf;
  RtlInitUnicodeString( &u, name );
  if ( !NT_SUCCESS( ZwQueryValueKey( h, &u, KeyValuePartialInformation, buf, sizeof( buf ), &got ) ) ) return deflt;
  if ( v->Type != REG_DWORD || v->DataLength != 4 ) return deflt;
  return *(PULONG)v->Data;
}

/* Was this driver loaded at boot, or later, on demand?  Later, Windows' own serial driver has the port
   and it is not this driver's to take.  The sign: the SOFTWARE part of the registry, which Windows only
   brings in well after every boot driver has started. */
static BOOLEAN loaded_late( void )
{
  UNICODE_STRING    u;
  OBJECT_ATTRIBUTES oa;
  HANDLE            h;
  RtlInitUnicodeString( &u, L"\\Registry\\Machine\\SOFTWARE" );
  InitializeObjectAttributes( &oa, &u, OBJ_CASE_INSENSITIVE, NULL, NULL );
  if ( !NT_SUCCESS( ZwOpenKey( &h, KEY_QUERY_VALUE, &oa ) ) ) return FALSE;
  ZwClose( h );
  return TRUE;
}

VOID k_start( PDRIVER_OBJECT drv, PUNICODE_STRING reg )
{
  static const WCHAR tail[] = L"\\Parameters";
  OBJECT_ATTRIBUTES oa;
  HANDLE h, th;
  ULONG  i, n;
  KIRQL  irql;
  KAFFINITY aff;
  ULONG  vector;

  (void)drv;
  KeInitializeEvent( &k_wake, SynchronizationEvent, FALSE );
  KeInitializeEvent( &s_wake, SynchronizationEvent, FALSE );
  KeInitializeMutex( &k_mutex, 0 );
  k_tick0 = TICKS;
  k_inc = KeQueryTimeIncrement( );
  PsGetVersion( &k_major, &k_minor, &k_build, NULL );

  n = reg->Length / 2;
  if ( n + sizeof( tail ) / 2 >= sizeof( k_regbuf ) / 2 ) return;
  for ( i = 0; i < n; i++ ) k_regbuf[i] = reg->Buffer[i];
  for ( i = 0; tail[i]; i++ ) k_regbuf[ n + i ] = tail[i];
  k_regbuf[ n + i ] = 0;
  k_key.Buffer = k_regbuf; k_key.Length = (USHORT)( ( n + i ) * 2 ); k_key.MaximumLength = (USHORT)( k_key.Length + 2 );
  InitializeObjectAttributes( &oa, &k_key, OBJ_CASE_INSENSITIVE, NULL, NULL );
  if ( !NT_SUCCESS( ZwOpenKey( &h, KEY_QUERY_VALUE, &oa ) ) ) return;
  cfg_port = param( h, L"Port", 0 );
  cfg_irq = param( h, L"Irq", 4 );
  cfg_baud = param( h, L"Baud", 115200 );
  cfg_listen_ms = param( h, L"ListenMs", 250 );
  cfg_stop_s = param( h, L"StopSeconds", 20 );
  ZwClose( h );
  if ( !cfg_port || cfg_port > 0xFFF8 ) return;                  /* no serial port asked for */
  if ( KdComPortInUse == (PUCHAR)cfg_port ) return;             /* the kernel debugger has it */
  if ( loaded_late( ) ) return;                                 /* not loaded at boot: Windows has the port */
  if ( !uart_init( ) ) return;

  /* Taken, the way the kernel debugger's port is: Windows' serial driver passes it over. */
  if ( !KdComPortInUse ) { KdComPortInUse = (PUCHAR)cfg_port; u_took_kd = TRUE; }
  u_on = TRUE;

  /* Before anything else of Windows' runs: is there a host that wants it held here? */
  send_frame( OP_HELLO, 0, hello( PAYK ), MODE_HOLD );
  if ( cfg_listen_ms ) {
    polled( MODE_HOLD, cfg_listen_ms, 120000 );
    if ( k_held ) { k_held = FALSE; send_frame( OP_HELLO, 0, hello( PAYK ), MODE_HOLD ); }
  }

  KeInitializeDpc( &u_dpc, uart_dpc, NULL );
  vector = HalGetInterruptVector( Isa, 0, cfg_irq, cfg_irq, &irql, &aff );
  if ( NT_SUCCESS( IoConnectInterrupt( &u_int, uart_isr, NULL, NULL, vector, irql, irql, Latched, FALSE, aff, FALSE ) ) ) {
    u_irqmode = TRUE;
    KeSynchronizeExecution( u_int, uart_kick, NULL );            /* (its interrupts on) */
  } else {
    LARGE_INTEGER due;
    u_int = NULL;
    KeInitializeDpc( &u_tdpc, uart_tick, NULL );
    KeInitializeTimerEx( &u_timer, NotificationTimer );
    due.QuadPart = -10000;
    KeSetTimerEx( &u_timer, due, 1, &u_tdpc );                   /* every clock tick */
  }

  KeInitializeCallbackRecord( &k_bug );
  KeRegisterBugCheckCallback( &k_bug, bugcheck, k_bugbuf, sizeof( k_bugbuf ), (PUCHAR)"COMRADNT" );

  if ( NT_SUCCESS( PsCreateSystemThread( &th, 0, NULL, NULL, NULL, k_thread, NULL ) ) ) { k_thread_on = TRUE; ZwClose( th ); }
}
