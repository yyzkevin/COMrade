/*
   wfind.c - COMRADE for Windows NT: a search of memory, done on the machine.

   WIN_FIND, the VxD's request (src/vxd/vfind.inc, doc/PROTOCOL.md), byte for
   byte: the bridge names a range of linear addresses and what to look for
   (bytes under a mask, or a small program made from a regular expression),
   the agent looks, a slice at a time from core_tick() so that requests go on
   being answered meanwhile, and keeps the places it found with a few bytes
   around each.  The memory itself never crosses the link.

   What memory, on NT: the system's own half of the address space (80000000h
   and up: the kernel, the drivers, the pools, the file cache, win32k), as
   WIN_PEEK reads it, and of that only pages that are in memory now and are
   the machine's RAM (the driver says which: os_frames).  Nothing is touched
   to find out, so nothing faults and nothing comes back from the page file.
   Below 80000000h every program has its own memory on NT and no request
   says whose; what the driver would see there is this agent's own, which
   holds the pattern, so it is passed over.  A page of memory that shows at
   several addresses is looked through once, at the lowest in the range
   (start's flags bit 0: at each).

   Portable, as core.c is: os_frames, os_frame_read, os_whose.
*/

#include <string.h>
#include "core.h"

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

#define PAY          ( core_pay( ) )
#define PAGE         4096u

#define FJ_NONE      0
#define FJ_RUN       1
#define FJ_DONE      2
#define FJ_STOPPED   3
#define FJ_FULL      4          /* as many places as asked for: fetch them, then go on */

#define FJ_MAXHITS   64
#define FJ_HITBYTES  40         /* address:4 length:2 before:1 bytes:1 [32] */
#define FJ_PATMAX    128
#define FJ_PROGMAX   2048
#define FJ_STACKN    192        /* places to go back to */
#define FJ_STEPS     6000       /* steps for each place in memory */
#define FJ_SLICE     256        /* pages looked through in a slice */
#define FJ_HOLES     32768u     /* pages that are not there, passed in a slice */
#define FJ_TICK_MS   2          /* between slices */
#define FJ_BUDGET_MS 12         /* a slice ends early after this long */
#define FJ_BATCH     1024       /* pages the driver is asked about at a time */
#define FJ_FRAMES    0x100000u  /* pages of the machine's memory told apart (4 GB) */

static struct {
  uint8_t  state, kind, flags, places, held;
  uint32_t next, last;          /* where it goes on, and the last address a place may begin at */
  uint32_t found, passed, looked, gaveup, slices, seenbefore;
  uint32_t t0, tend, fullms, fullat;
  unsigned slice;
  unsigned plen;
  uint8_t  pat[ FJ_PATMAX ], mask[ FJ_PATMAX ];
  unsigned proglen;
  uint8_t  prog[ FJ_PROGMAX ], first[ 32 ];
  uint8_t  hits[ FJ_MAXHITS ][ FJ_HITBYTES ];
  uint32_t claimed;             /* the page it is in, which is its own (not "seen before") */
  uint8_t  claim;
} fj;

static uint32_t fr_base;        /* the pages the driver was last asked about */
static unsigned fr_count;
static uint32_t fr[ FJ_BATCH ];
static uint8_t  seen[ FJ_FRAMES / 8 ];
static uint8_t  buf[ 2 * PAGE ];
static uint32_t buf_next;       /* the page whose bytes are in buf's second half ... */
static uint8_t  buf_has_next;   /* ... if they are */

/* The page of memory at a page's address: its number + 1, or 0 when it isn't there to be searched. */
static uint32_t frame_of( uint32_t page )
{
  if ( !fr_count || page < fr_base || page - fr_base >= fr_count * PAGE ) {
    uint32_t left = ( 0xFFFFFFFFu - page ) / PAGE + 1;
    unsigned n = left < FJ_BATCH ? (unsigned)left : FJ_BATCH;
    fr_base = page; fr_count = n;
    if ( os_frames( page, n, fr ) != ST_OK ) memset( fr, 0, sizeof( fr ) );
  }
  return fr[ ( page - fr_base ) / PAGE ];
}

/* A program run at one place: -> the length found, 0 for none. */
static unsigned run_prog( const uint8_t *d, unsigned pos, unsigned limit, int *gave )
{
  static struct { uint16_t pc, sp; } st[ FJ_STACKN ];
  const uint8_t *g = fj.prog;
  unsigned n = fj.proglen, pc = 0, sp = pos, steps = FJ_STEPS, depth = 0;

  for ( ;; ) {
    int ok = 0;
    if ( --steps == 0 ) { *gave = 1; return 0; }
    if ( pc >= n ) return 0;
    switch ( g[ pc ] ) {
      case 1:
        if ( pc + 1 >= n ) return 0;
        if ( sp < limit && d[ sp ] == g[ pc + 1 ] ) { sp++; pc += 2; ok = 1; }
        break;
      case 2:
        if ( sp < limit ) { sp++; pc++; ok = 1; }
        break;
      case 3:
        if ( pc + 32 >= n ) return 0;
        if ( sp < limit && ( g[ pc + 1 + ( d[ sp ] >> 3 ) ] >> ( d[ sp ] & 7 ) ) & 1 ) { sp++; pc += 33; ok = 1; }
        break;
      case 4:
        if ( pc + 4 >= n ) return 0;
        if ( depth >= FJ_STACKN ) { *gave = 1; return 0; }
        st[ depth ].pc = (uint16_t)rd16( g + pc + 3 ); st[ depth ].sp = (uint16_t)sp; depth++;
        pc = rd16( g + pc + 1 ); ok = 1;
        break;
      case 5:
        if ( pc + 2 >= n ) return 0;
        pc = rd16( g + pc + 1 ); ok = 1;
        break;
      case 6:
        if ( sp > pos ) return sp - pos;
        break;
      default:
        return 0;
    }
    if ( ok ) continue;
    if ( !depth ) return 0;
    depth--; pc = st[ depth ].pc; sp = st[ depth ].sp;
  }
}

static unsigned match_at( const uint8_t *d, unsigned pos, unsigned limit, int *gave )
{
  unsigned k;
  if ( fj.kind == 2 ) {
    if ( !( ( fj.first[ d[ pos ] >> 3 ] >> ( d[ pos ] & 7 ) ) & 1 ) ) return 0;
    return run_prog( d, pos, limit, gave );
  }
  if ( ( d[ pos ] & fj.mask[0] ) != fj.pat[0] ) return 0;
  if ( pos + fj.plen > limit ) return 0;
  for ( k = 1; k < fj.plen; k++ ) if ( ( d[ pos + k ] & fj.mask[k] ) != fj.pat[k] ) return 0;
  return fj.plen;
}

static void finish( uint8_t state )
{
  fj.state = state;
  fj.tend = os_ticks_ms( );
}

/* One slice of the search. */
static void slice( void )
{
  uint32_t t = os_ticks_ms( );
  unsigned pages = 0, holes = 0;

  fj.slices++;
  while ( fj.state == FJ_RUN ) {
    uint32_t page, f, inpage, limit, end;
    unsigned i;

    if ( fj.next > fj.last ) { finish( FJ_DONE ); return; }
    page = fj.next & ~( PAGE - 1 );
    f = frame_of( page );
    if ( f && !( fj.flags & 1 ) && !( fj.claim && fj.claimed == page ) ) {
      uint32_t n = f - 1;
      if ( n < FJ_FRAMES ) {
        if ( seen[ n >> 3 ] & ( 1u << ( n & 7 ) ) ) { fj.seenbefore++; f = 0; }
        else seen[ n >> 3 ] |= (uint8_t)( 1u << ( n & 7 ) );
      }
    }
    if ( f ) {
      if ( buf_has_next && buf_next == page ) memcpy( buf, buf + PAGE, PAGE );
      else if ( os_frame_read( f - 1, buf ) != ST_OK ) f = 0;
      buf_has_next = 0;
    }
    if ( !f ) {                                  /* not there: on to the next page */
      fj.passed++; fj.claim = 0;
      if ( page + PAGE < page ) { finish( FJ_DONE ); return; }
      fj.next = page + PAGE;
      if ( ++holes >= FJ_HOLES ) return;
      if ( !( holes & 1023 ) && os_ticks_ms( ) - t >= FJ_BUDGET_MS ) return;
      continue;
    }
    fj.claim = 1; fj.claimed = page;
    limit = PAGE;                                /* a place may run on into the page after, if that is there */
    if ( page + PAGE > page ) {
      uint32_t nf = frame_of( page + PAGE );
      if ( nf && os_frame_read( nf - 1, buf + PAGE ) == ST_OK ) { limit = 2 * PAGE; buf_has_next = 1; buf_next = page + PAGE; }
      (void)frame_of( page );                    /* (the batch that has this page, should the next be in another) */
    }
    end = PAGE;
    if ( fj.last - page < PAGE - 1 ) end = fj.last - page + 1;
    if ( fj.last - page < limit - 1 ) limit = fj.last - page + 1;
    i = (unsigned)( fj.next - page );
    inpage = page;
    while ( i < end ) {
      int      gave = 0;
      unsigned ln = match_at( buf, i, limit, &gave );
      if ( gave ) fj.gaveup++;
      if ( !ln ) { i++; continue; }
      {
        uint8_t *h = fj.hits[ fj.held ];
        unsigned before = i < 8 ? i : 8, n = limit - ( i - before );
        if ( n > 32 ) n = 32;
        memset( h, 0, FJ_HITBYTES );
        wr32( h, inpage + i ); wr16( h + 4, ln > 0xFFFF ? 0xFFFF : ln );
        h[6] = (uint8_t)before; h[7] = (uint8_t)n;
        memcpy( h + 8, buf + i - before, n );
      }
      fj.found++; fj.held++;
      i += ln;
      if ( fj.held >= fj.places ) {              /* full: it goes on from here when told to */
        if ( inpage + i < inpage ) { finish( FJ_DONE ); return; }
        fj.next = inpage + i;
        if ( i >= PAGE ) fj.claim = 0;
        fj.state = FJ_FULL; fj.fullat = os_ticks_ms( );
        return;
      }
    }
    fj.looked++;
    if ( i < PAGE ) i = PAGE;                    /* (a place that ran over the end: the next page from past it) */
    if ( page + i < page ) { finish( FJ_DONE ); return; }
    fj.next = page + i; fj.claim = 0;
    if ( ++pages >= fj.slice || os_ticks_ms( ) - t >= FJ_BUDGET_MS ) return;
  }
}

int wf_running( void ) { return fj.state == FJ_RUN; }

uint32_t wf_tick( void )
{
  if ( fj.state != FJ_RUN ) return 1000;
  slice( );
  return fj.state == FJ_RUN ? FJ_TICK_MS : 1000;
}

static uint8_t begin( const uint8_t *p, unsigned plen )
{
  unsigned n;
  uint32_t start, length;

  if ( fj.state == FJ_RUN ) return ST_BUSY;
  if ( plen < 14 ) return ST_BAD_ARGS;
  if ( p[13] == 1 ) {
    if ( plen < 15 || ( n = p[14] ) < 1 || n > FJ_PATMAX || plen < 15 + 2 * n ) return ST_BAD_ARGS;
  } else if ( p[13] == 2 ) {
    if ( plen < 16 || ( n = rd16( p + 14 ) ) < 1 || n > FJ_PROGMAX || plen < 16 + n + 32 ) return ST_BAD_ARGS;
  } else return ST_BAD_ARGS;
  {
    uint32_t probe[ 1 ];
    if ( os_frames( 0x80000000u, 1, probe ) != ST_OK ) return ST_ACCESS;   /* no driver, or one that can't say */
  }
  memset( &fj, 0, sizeof( fj ) );
  memset( seen, 0, sizeof( seen ) );
  fr_count = 0; buf_has_next = 0;
  fj.flags = p[1];
  start = rd32( p + 2 ); length = rd32( p + 6 );
  fj.next = start;
  fj.last = ( !length || start + length - 1 < start ) ? 0xFFFFFFFFu : start + length - 1;
  fj.places = (uint8_t)( !p[10] || p[10] > FJ_MAXHITS ? FJ_MAXHITS : p[10] );
  fj.slice = rd16( p + 11 ) ? rd16( p + 11 ) : FJ_SLICE;
  fj.kind = p[13];
  if ( fj.kind == 1 ) {
    unsigned k;
    fj.plen = n;
    memcpy( fj.mask, p + 15 + n, n );
    for ( k = 0; k < n; k++ ) fj.pat[k] = (uint8_t)( p[ 15 + k ] & fj.mask[k] );
  } else {
    fj.proglen = n;
    memcpy( fj.prog, p + 16, n );
    memcpy( fj.first, p + 16 + n, 32 );
  }
  fj.t0 = os_ticks_ms( );
  fj.state = FJ_RUN;
  os_tick_soon( );
  return ST_OK;
}

void wf_request( unsigned reqId, const uint8_t *p, unsigned plen )
{
  uint8_t st = ST_BAD_ARGS;
  if ( plen >= 1 ) switch ( p[0] ) {
    case 0:
      st = begin( p, plen );
      break;
    case 1: {
      uint8_t *a = PAY;
      uint32_t ms = 0;
      if ( fj.state != FJ_NONE ) {
        uint32_t to = fj.state == FJ_RUN ? os_ticks_ms( ) : fj.state == FJ_FULL ? fj.fullat : fj.tend;
        ms = to - fj.t0 - fj.fullms;
      }
      a[0] = ST_OK; a[1] = fj.state; a[2] = fj.kind;
      wr32( a + 3, fj.next ); wr32( a + 7, fj.last ); a[11] = fj.held;
      wr32( a + 12, fj.found ); wr32( a + 16, fj.passed ); wr32( a + 20, fj.looked ); wr32( a + 24, fj.gaveup );
      wr32( a + 28, ms ); wr32( a + 32, fj.slices ); wr32( a + 36, fj.seenbefore );
      core_send( OP_WIN_FIND_OK, reqId, 40 );
      return;
    }
    case 2:
      if ( fj.state == FJ_RUN || fj.state == FJ_FULL ) {
        if ( fj.state == FJ_FULL ) fj.fullms += os_ticks_ms( ) - fj.fullat;
        finish( FJ_STOPPED );
      }
      st = ST_OK;
      break;
    case 3: {
      uint8_t *a = PAY;
      unsigned from = plen >= 2 ? p[1] : 0, k = 0;
      a[0] = ST_OK;
      for ( ; from + k < fj.held && 2 + ( k + 1 ) * FJ_HITBYTES <= OUTBUF_SZ; k++ )
        memcpy( a + 2 + k * FJ_HITBYTES, fj.hits[ from + k ], FJ_HITBYTES );
      a[1] = (uint8_t)k;
      core_send( OP_WIN_FIND_OK, reqId, 2 + k * FJ_HITBYTES );
      return;
    }
    case 4:
      if ( fj.state != FJ_FULL ) break;
      fj.held = 0;
      fj.fullms += os_ticks_ms( ) - fj.fullat;
      fj.state = FJ_RUN;
      os_tick_soon( );
      st = ST_OK;
      break;
    case 5: {                                    /* whose is it: the driver or kernel image that holds the address */
      uint8_t *a = PAY;
      char     name[ 64 ];
      uint32_t base = 0, size = 0;
      unsigned n = 0;
      if ( plen < 5 ) break;
      name[0] = 0;
      memset( a, 0, 13 );
      a[0] = ST_OK;
      if ( os_whose( rd32( p + 1 ), name, sizeof( name ), &base, &size ) == ST_OK && size ) {
        n = (unsigned)strlen( name );
        wr16( a + 1, 8 );                        /* the kernel's code selector: every image up there is in it */
        wr32( a + 3, base ); wr32( a + 7, size - 1 ); a[11] = 0x9B;
        a[12] = (uint8_t)n; memcpy( a + 13, name, n );
      }
      core_send( OP_WIN_FIND_OK, reqId, 13 + n );
      return;
    }
  }
  PAY[0] = st;
  core_send( OP_WIN_FIND_OK, reqId, 1 );
}

void wf_init( void )
{
  memset( &fj, 0, sizeof( fj ) );
  fr_count = 0; buf_has_next = 0;
}
