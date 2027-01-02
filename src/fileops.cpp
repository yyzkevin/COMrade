/*
   fileops.cpp - out-of-band file I/O, run only in a DOS-safe window.

   DOS (INT 21h) is not reentrant, so the resident calls these only in a DOS-safe
   window: inline when InDOS==0, otherwise deferred to the INT 28h idle hook (see
   file_safe_now / defer_file in resident.cpp).  NOTE: that gate checks the InDOS
   flag only -- it does NOT check the DOS critical-error flag (a known gap).
   Around every operation we swap the current PSP to our own so the file handles
   we open use OUR job file table and never collide with the foreground program's
   open handles, then restore the caller's PSP.

   Each request is already bounded to one chunk by the bridge, so a single
   open/seek/read-or-write/close keeps the safe window brief.
*/

#include <dos.h>           /* _dos_open, _dos_creat, _dos_read, _dos_write, _dos_close */
#include "fileops.h"
#include "proto.h"
#include "dossafe.h"

#define SEEK_BEG  0
#define SEEK_END  2

/* INT 21h AH=42h LSEEK -> 32-bit position in DX:AX (here ax=low, dx=high). */
extern uint32_t dosSeek( unsigned handle, unsigned char whence, uint32_t offset );
#pragma aux dosSeek =        \
  "mov ah,0x42"              \
  "int 0x21"                 \
  "jnc seekok"               \
  "xor ax,ax"                \
  "cwd"                      \
  "seekok:"                  \
  parm [bx] [al] [dx cx]     \
  modify [ax cx dx]          \
  value [ax dx];

static unsigned g_ourPsp = 0;

void fileops_set_psp( unsigned psp ) { g_ourPsp = psp; }

static uint8_t map_err( unsigned dos_err ) {
  /* DOS error 2 = file not found, 3 = path not found, 5 = access denied. */
  if ( dos_err == 2 || dos_err == 3 ) return ST_NOT_FOUND;
  if ( dos_err == 5 ) return ST_ACCESS;
  return ST_OTHER;
}

/* One file may stay open between the chunks of a transfer (the bridge asks
   for it with RF_KEEP / WF_KEEP, and leaves the flag off the last chunk):
   the next chunk then needs no open, no seek and no close.  It is opened so
   that it denies other programs nothing (where SHARE or Windows looks at
   that); if DOS will only open it the old way, it is not kept.  The handle
   is in our own PSP's table.  fileops_release() closes it: the resident part
   calls that before any other request, when the transfer stops coming, and
   when Windows starts. */
#define FC_READ   1
#define FC_WRITE  2
static struct {
  int      handle;
  uint32_t pos, size;
  char     path[ 81 ];
  uint8_t  mode;                 /* 0: nothing open */
} fc;

static int fc_same( const char *path, uint8_t mode )
{
  const char *q = fc.path;
  if ( fc.mode != mode ) return 0;
  while ( *path && *path == *q ) { path++; q++; }
  return *path == *q;
}

static void fc_close( void )
{
  if ( fc.mode ) { _dos_close( fc.handle ); fc.mode = 0; }
}

static void fc_note( const char *path, uint8_t mode, int handle )
{
  char *q = fc.path;
  while ( ( *q++ = *path++ ) != 0 ) ;
  fc.mode = mode; fc.handle = handle; fc.pos = 0;
}

int fileops_open( void ) { return fc.mode; }

void fileops_release( void )
{
  unsigned callerPsp;
  if ( !fc.mode ) return;
  callerPsp = getCurrentPSP( );
  if ( g_ourPsp ) setCurrentPSP( g_ourPsp );
  fc_close( );
  if ( g_ourPsp ) setCurrentPSP( callerPsp );
}

/* A handle the Windows device left open in our table (Windows went away
   under it). */
void fileops_close_handle( int handle )
{
  unsigned callerPsp = getCurrentPSP( );
  if ( g_ourPsp ) setCurrentPSP( g_ourPsp );
  _dos_close( handle );
  if ( g_ourPsp ) setCurrentPSP( callerPsp );
}

unsigned fileops_read( const char *path, uint32_t offset, unsigned maxlen,
                       uint8_t *out, uint32_t *total, uint8_t *status, int keep )
{
  unsigned callerPsp = getCurrentPSP( );
  int      handle;
  unsigned rc, done = 0;

  *total = 0;
  if ( g_ourPsp ) setCurrentPSP( g_ourPsp );

  if ( !fc_same( path, FC_READ ) ) {
    fc_close( );
    rc = _dos_open( path, 0x40 /* read, deny none */, &handle );
    if ( rc != 0 ) { rc = _dos_open( path, 0 /* read */, &handle ); keep = 0; }
    if ( rc != 0 ) {
      *status = map_err( rc );
      if ( g_ourPsp ) setCurrentPSP( callerPsp );
      return 0;
    }
    fc_note( path, FC_READ, handle );
    fc.size = dosSeek( handle, SEEK_END, 0 );     /* file size */
    fc.pos  = fc.size;
  }
  if ( fc.pos != offset ) fc.pos = dosSeek( fc.handle, SEEK_BEG, offset );

  *status = ST_OK;
  if ( offset < fc.size || keep ) {               /* (kept open: the file may have grown) */
    rc = _dos_read( fc.handle, out, maxlen, &done );
    if ( rc != 0 ) { *status = map_err( rc ); done = 0; keep = 0; }
    fc.pos += done;
    if ( done < maxlen ) {                        /* the end, as it is now */
      if ( done || offset < fc.size ) fc.size = offset + done;
      keep = 0;
    } else if ( fc.pos > fc.size ) {              /* it grew: ask again how long it is */
      fc.size = dosSeek( fc.handle, SEEK_END, 0 );
      dosSeek( fc.handle, SEEK_BEG, fc.pos );
    }
    if ( fc.pos >= fc.size ) keep = 0;            /* that was the last of it */
  } else keep = 0;
  *total = fc.size;

  if ( !keep ) fc_close( );
  if ( g_ourPsp ) setCurrentPSP( callerPsp );
  return done;
}

/* Get/set the DOS attribute byte.  No handle and no DTA -- just a path -- so (like
   the directory listing) we don't swap the PSP: relative paths then resolve in
   the foreground's current drive/dir.  Settable bits only on a set. */
void fileops_attr( const char *path, int doSet, uint8_t newAttr,
                   uint8_t *outAttr, uint8_t *status )
{
  unsigned attr = 0, rc;
  *outAttr = 0;
  if ( doSet ) {
    rc = _dos_setfileattr( path,
           (unsigned)( newAttr & ( _A_RDONLY | _A_HIDDEN | _A_SYSTEM | _A_ARCH ) ) );
    if ( rc != 0 ) { *status = map_err( rc ); return; }
  }
  rc = _dos_getfileattr( path, &attr );
  if ( rc != 0 ) { *status = map_err( rc ); return; }
  *outAttr = (uint8_t)attr;
  *status = ST_OK;
}

unsigned fileops_write( const char *path, uint8_t flags, uint32_t offset,
                        const uint8_t *data, unsigned len, uint8_t *status )
{
  unsigned callerPsp = getCurrentPSP( );
  int      handle;
  unsigned rc, done = 0;
  int      keep = ( flags & WF_KEEP ) != 0;

  if ( g_ourPsp ) setCurrentPSP( g_ourPsp );

  if ( ( flags & WF_TRUNC ) || !fc_same( path, FC_WRITE ) ) {
    fc_close( );
    rc = 1;
    if ( flags & WF_TRUNC ) {
      rc = _dos_creat( path, 0 /* _A_NORMAL */, &handle );
      if ( rc == 0 && keep ) {                    /* open again, denying nothing */
        _dos_close( handle );
        rc = _dos_open( path, 0x42, &handle );
        if ( rc != 0 ) { rc = _dos_open( path, 2, &handle ); keep = 0; }
      }
    } else {
      if ( keep ) rc = _dos_open( path, 0x42 /* read/write, deny none */, &handle );
      if ( rc != 0 ) {
        rc = _dos_open( path, 2 /* read/write */, &handle );
        if ( keep ) keep = 0;
        if ( rc != 0 ) {                          /* not there yet -> create it */
          rc = _dos_creat( path, 0, &handle );
        }
      }
    }
    if ( rc != 0 ) {
      *status = map_err( rc );
      if ( g_ourPsp ) setCurrentPSP( callerPsp );
      return 0;
    }
    fc_note( path, FC_WRITE, handle );
  }

  if ( flags & WF_APPEND ) {
    fc.pos = dosSeek( fc.handle, SEEK_END, 0 );
  } else if ( fc.pos != offset || !keep ) {
    fc.pos = dosSeek( fc.handle, SEEK_BEG, offset );
  }

  if ( len > 0 ) {
    rc = _dos_write( fc.handle, (void *)data, len, &done );
    *status = ( rc == 0 ) ? ST_OK : map_err( rc );
    fc.pos += done;
    if ( rc != 0 || done < len ) keep = 0;        /* refused, or the disk is full */
  } else {
    *status = ST_OK;                            /* empty write = create/truncate */
  }

  if ( !keep ) fc_close( );                       /* the last chunk: on the disk before we say OK */
  if ( g_ourPsp ) setCurrentPSP( callerPsp );
  return done;
}

/* CRC-32 (IEEE/zlib: reflected poly 0xEDB88320, init 0xFFFFFFFF, final XOR
   0xFFFFFFFF) via a 16-entry nibble table -- small + fast.  Matches Python
   zlib.crc32().  Used to verify a whole-file transfer end-to-end. */
static const uint32_t crc32_tab[16] = {
  0x00000000UL, 0x1DB71064UL, 0x3B6E20C8UL, 0x26D930ACUL,
  0x76DC4190UL, 0x6B6B51F4UL, 0x4DB26158UL, 0x5005713CUL,
  0xEDB88320UL, 0xF00F9344UL, 0xD6D6A3E8UL, 0xCB61B38CUL,
  0x9B64C2B0UL, 0x86D3D2D4UL, 0xA00AE278UL, 0xBDBDF21CUL
};

/* The same, for bytes as they pass (a stream's, resident.cpp): begin with
   FFFFFFFFh, and the result's complement is the CRC. */
uint32_t fileops_crc32_more( uint32_t crc, const uint8_t __far *p, unsigned n )
{
  while ( n-- ) {
    crc ^= *p++;
    crc = ( crc >> 4 ) ^ crc32_tab[ crc & 0x0F ];
    crc = ( crc >> 4 ) ^ crc32_tab[ crc & 0x0F ];
  }
  return crc;
}

#define HASH_BUF 1024u
static uint8_t hashbuf[ HASH_BUF ];

/* CRC-32 + byte length of an ENTIRE file, read in chunks in the DOS-safe window
   (PSP swapped like the other ops).  Returns 1 on success, 0 on error. */
unsigned fileops_crc32( const char *path, uint32_t *out_crc, uint32_t *out_len,
                        uint8_t *status )
{
  unsigned callerPsp = getCurrentPSP( );
  int      handle;
  unsigned rc, done, k;
  uint32_t crc = 0xFFFFFFFFUL, total = 0;

  *out_crc = 0;
  *out_len = 0;
  if ( g_ourPsp ) setCurrentPSP( g_ourPsp );

  rc = _dos_open( path, 0 /* read */, &handle );
  if ( rc != 0 ) {
    *status = map_err( rc );
    if ( g_ourPsp ) setCurrentPSP( callerPsp );
    return 0;
  }
  do {
    rc = _dos_read( handle, hashbuf, HASH_BUF, &done );
    if ( rc != 0 ) {
      *status = map_err( rc );
      _dos_close( handle );
      if ( g_ourPsp ) setCurrentPSP( callerPsp );
      return 0;
    }
    for ( k = 0; k < done; k++ ) {
      crc ^= hashbuf[k];
      crc = ( crc >> 4 ) ^ crc32_tab[ crc & 0x0F ];
      crc = ( crc >> 4 ) ^ crc32_tab[ crc & 0x0F ];
    }
    total += done;
  } while ( done == HASH_BUF );          /* short read => EOF */

  _dos_close( handle );
  if ( g_ourPsp ) setCurrentPSP( callerPsp );
  *out_crc = crc ^ 0xFFFFFFFFUL;
  *out_len = total;
  *status  = ST_OK;
  return 1;
}
