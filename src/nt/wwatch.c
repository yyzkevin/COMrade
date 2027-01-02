/*
   wwatch.c - COMRADE for Windows NT: Windows' windows, the trigger on them,
   and the watches that act by themselves.

   The three requests are the VxD's (src/vxd/wui.inc, wwatch.inc), byte for
   byte (doc/PROTOCOL.md, doc/TRIGGERS.md):

     WIN_UI     the top-level windows, or every window inside one
     WIN_TRIG   one trigger: stages met in order, a time limit; when it fires
                or runs out of time the agent says so unasked (WIN_EVENT)
     WIN_WATCH  eight watches, each a condition (a window, a rectangle of the
                screen, memory, a port) and steps done here when it is met
                (wait, mouse, keys, put a watch away), once or again and again

   What differs from the VxD is how it is done, not what is said.  The VxD has
   to wait for a moment at which Windows lets itself be asked; here the system
   can be asked at any time, so a list is ready when "make" returns.  The VxD
   hooks Windows to hear of a new window; here the trigger looks ten times a
   second.  The looking and acting is core_tick(), called by the system
   layer's ticker thread under the same lock as the requests: a wait in a
   watch's steps is a time to come back at, never a sleep.

   Portable, as core.c is: what it needs of the system is os_ui_list,
   os_screen_rect, os_peek, os_io_in, os_mouse, os_keys_raw.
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
#define after( a, b ) ( (int32_t)( (a) - (b) ) >= 0 )          /* time a is at or past time b */

/* ------------------------------------------------------------ the lists */

static uint8_t  ui_buf[ UI_LIST_MAX ];       /* the list the host asked for */
static unsigned ui_count, ui_bytes, ui_active;
static uint8_t  ui_state, ui_cut;            /* 0 none, 2 ready, 3 failed */

static uint8_t  lk_buf[ UI_LIST_MAX ];       /* the list a trigger or a watch looks through */
static unsigned lk_bytes;
static uint32_t lk_at;                       /* when the top-level windows were last listed into it */
static uint8_t  lk_top;                      /* it holds them */

typedef struct {
  unsigned win, flags, tlen, clen;
  const uint8_t *title, *cls;
} ui_rec;

/* The record at off; -> where the next one is, 0 at the end. */
static unsigned ui_next( const uint8_t *b, unsigned bytes, unsigned off, ui_rec *r )
{
  if ( off + 17 > bytes ) return 0;
  r->win = rd16( b + off ); r->flags = b[ off + 6 ];
  r->tlen = b[ off + 15 ]; r->title = b + off + 16;
  off += 16 + r->tlen;
  if ( off >= bytes ) return 0;
  r->clen = b[ off ]; r->cls = b + off + 1;
  off += 1 + r->clen;
  return off <= bytes ? off : 0;
}

static uint8_t up( uint8_t c ) { return (uint8_t)( c >= 'a' && c <= 'z' ? c - 32 : c ); }

/* Is the text in there?  Bytes, letters A-Z in either case; an empty text is in everything. */
static int has( const uint8_t *hay, unsigned hl, const uint8_t *text, unsigned tl )
{
  unsigned i, k;
  if ( !tl ) return 1;
  if ( tl > hl ) return 0;
  for ( i = 0; i + tl <= hl; i++ ) {
    for ( k = 0; k < tl && up( hay[ i + k ] ) == up( text[k] ); k++ ) ;
    if ( k == tl ) return 1;
  }
  return 0;
}

/* The first window in the looked-through list that shows and has the text and the class. */
static int lk_find( const uint8_t *text, unsigned tl, const uint8_t *cls, unsigned cl, ui_rec *found )
{
  unsigned off = 0, nx;
  ui_rec r;
  while ( ( nx = ui_next( lk_buf, lk_bytes, off, &r ) ) != 0 ) {
    if ( ( r.flags & 1 ) && has( r.title, r.tlen, text, tl ) && has( r.cls, r.clen, cls, cl ) ) {
      *found = r;
      return 1;
    }
    off = nx;
  }
  return 0;
}

/* The top-level windows, listed once for everything that looks in the same instant. */
static int lk_tops( uint32_t now )
{
  unsigned count, active;
  uint8_t  cut;
  if ( lk_top && lk_at == now ) return 1;
  lk_top = 0;
  if ( os_ui_list( 0, 0, lk_buf, sizeof( lk_buf ), &count, &lk_bytes, &active, &cut ) != ST_OK ) { lk_bytes = 0; return 0; }
  lk_top = 1; lk_at = now;
  return 1;
}

static int lk_inside( unsigned window )
{
  unsigned count, active;
  uint8_t  cut;
  lk_top = 0;
  if ( os_ui_list( 1, window, lk_buf, sizeof( lk_buf ), &count, &lk_bytes, &active, &cut ) != ST_OK ) { lk_bytes = 0; return 0; }
  return 1;
}

static void do_ui( unsigned reqId, const uint8_t *p, unsigned plen )
{
  if ( plen >= 1 ) switch ( p[0] ) {
    case 0: {                                    /* make it: here it is made at once */
      unsigned what, window;
      if ( plen < 4 || p[1] > 2 ) { PAY[0] = ST_BAD_ARGS; core_send( OP_WIN_UI_OK, reqId, 1 ); return; }
      what = p[1]; window = rd16( p + 2 );
      ui_count = ui_bytes = ui_active = 0; ui_cut = 0;
      ui_state = (uint8_t)( os_ui_list( what, window, ui_buf, sizeof( ui_buf ), &ui_count, &ui_bytes, &ui_active,
                                        &ui_cut ) == ST_OK ? 2 : 3 );
      if ( ui_state != 2 ) ui_count = ui_bytes = 0;
      PAY[0] = ST_OK;
      core_send( OP_WIN_UI_OK, reqId, 1 );
      return;
    }
    case 1:
      PAY[0] = ST_OK; PAY[1] = ui_state; PAY[2] = (uint8_t)( ui_state == 3 ? 2 : 0 );
      wr16( PAY + 3, ui_count ); wr32( PAY + 5, ui_bytes ); wr16( PAY + 9, ui_active ); PAY[11] = ui_cut;
      core_send( OP_WIN_UI_OK, reqId, 12 );
      return;
    case 2: {
      uint32_t off;
      unsigned len;
      if ( plen < 7 ) break;
      off = rd32( p + 1 ); len = rd16( p + 5 );
      if ( ui_state != 2 || off > ui_bytes ) break;
      if ( len > ui_bytes - off ) len = ui_bytes - (unsigned)off;
      if ( len > OUTBUF_SZ - 3 ) len = OUTBUF_SZ - 3;
      PAY[0] = ST_OK; wr16( PAY + 1, len );
      memcpy( PAY + 3, ui_buf + off, len );
      core_send( OP_WIN_UI_OK, reqId, 3 + len );
      return;
    }
  }
  PAY[0] = ST_BAD_ARGS;
  core_send( OP_WIN_UI_OK, reqId, 1 );
}

/* ------------------------------------------------------------ the trigger */

#define TR_STAGES   8
#define TR_TEXT     64
#define TR_CLS      32
#define TR_LOOK_MS  100u

typedef struct { uint8_t kind, tlen, clen, text[ TR_TEXT ], cls[ TR_CLS ]; } stage_t;

static struct {
  uint8_t  state;              /* 0 none, 1 armed, 2 fired, 3 out of time */
  uint8_t  met, n, link, told;
  stage_t  st[ TR_STAGES ];
  uint32_t t0, limit, next, ms;
  unsigned window, control;
  uint8_t  title[ 100 ], tl;
} tr;

/* A stage as it comes off the wire: [kind][len][text][len][class].  -> bytes taken, 0: not one. */
static unsigned stage_take( const uint8_t *p, unsigned left, stage_t *s )
{
  unsigned tl, cl;
  if ( left < 3 ) return 0;
  s->kind = p[0]; tl = p[1];
  if ( tl > TR_TEXT || left < 3 + tl ) return 0;
  cl = p[ 2 + tl ];
  if ( cl > TR_CLS || left < 3 + tl + cl ) return 0;
  s->tlen = (uint8_t)tl; s->clen = (uint8_t)cl;
  memcpy( s->text, p + 2, tl ); memcpy( s->cls, p + 3 + tl, cl );
  return 3 + tl + cl;
}

static void tr_tell( uint8_t result )
{
  uint8_t *e = PAY;
  e[0] = 1; e[1] = result; e[2] = tr.met; e[3] = tr.n;
  wr16( e + 4, tr.window ); wr16( e + 6, tr.control ); wr32( e + 8, tr.ms );
  e[12] = tr.tl; memcpy( e + 13, tr.title, tr.tl );
  core_send_event( tr.link, 13u + tr.tl );
  tr.told = 2;
}

static void tr_look( uint32_t now )
{
  ui_rec r;
  while ( tr.met < tr.n ) {
    stage_t *s = &tr.st[ tr.met ];
    if ( s->kind == 3 ) {                        /* a control in the window found */
      if ( !tr.window || !lk_inside( tr.window ) || !lk_find( s->text, s->tlen, s->cls, s->clen, &r ) ) break;
      tr.control = r.win;
    } else {
      int there;
      if ( !lk_tops( now ) ) break;
      there = lk_find( s->text, s->tlen, s->cls, s->clen, &r );
      if ( there != ( s->kind == 1 ) ) break;
      if ( s->kind == 1 ) {
        tr.window = r.win; tr.control = 0;
        tr.tl = (uint8_t)( r.tlen > sizeof( tr.title ) ? sizeof( tr.title ) : r.tlen );
        memcpy( tr.title, r.title, tr.tl );
      }
    }
    tr.met++;
  }
  tr.ms = now - tr.t0;
  if ( tr.met == tr.n ) { tr.state = 2; tr_tell( 1 ); }
  else if ( tr.ms >= tr.limit ) { tr.state = 3; tr_tell( 2 ); }
  else tr.next = now + TR_LOOK_MS;
}

static void do_trig( unsigned reqId, const uint8_t *p, unsigned plen )
{
  uint8_t st = ST_BAD_ARGS;
  if ( plen >= 1 ) switch ( p[0] ) {
    case 0: {
      unsigned i, n, off = 6, k;
      stage_t stages[ TR_STAGES ];
      if ( plen < 6 || ( n = p[5] ) < 1 || n > TR_STAGES ) break;
      for ( i = 0; i < n; i++ ) {
        k = stage_take( p + off, plen - off, &stages[i] );
        if ( !k || stages[i].kind < 1 || stages[i].kind > 3 ) break;
        off += k;
      }
      if ( i < n ) break;
      memset( &tr, 0, sizeof( tr ) );
      memcpy( tr.st, stages, sizeof( stages ) );
      tr.n = (uint8_t)n; tr.limit = rd32( p + 1 ); tr.link = (uint8_t)core_link( );
      tr.t0 = tr.next = os_ticks_ms( );
      tr.state = 1;
      os_tick_soon( );
      st = ST_OK;
      break;
    }
    case 1: {
      uint8_t *a = PAY;
      a[0] = ST_OK; a[1] = tr.state; a[2] = tr.met; a[3] = tr.n;
      wr16( a + 4, tr.window ); wr16( a + 6, tr.control );
      wr32( a + 8, tr.state == 1 ? os_ticks_ms( ) - tr.t0 : tr.ms );
      a[12] = 0;                                 /* no hook: it looks, ten times a second */
      a[13] = tr.told;
      a[14] = tr.tl; memcpy( a + 15, tr.title, tr.tl );
      core_send( OP_WIN_TRIG_OK, reqId, 15u + tr.tl );
      return;
    }
    case 2:
      tr.state = 0;
      st = ST_OK;
      break;
  }
  PAY[0] = st;
  core_send( OP_WIN_TRIG_OK, reqId, 1 );
}

/* ------------------------------------------------------------ the watches */

#define WW_N        8
#define WW_STEPS    32
#define WS_FREE     0
#define WS_ARMED    1
#define WS_ACTING   2
#define WS_DONE     3
#define WS_TIMEOUT  4
#define WS_STOPPED  5
#define EV_GAP_MS   50u         /* an event at most this often: a slow line has to carry them */
#define WW_PIXELS   4096u

typedef struct {
  uint8_t  state, kind, flags, link;
  uint8_t  was;                /* the condition held at the last look */
  uint8_t  have;               /* what it was is kept (kinds 10, 22) */
  uint8_t  nsteps, pc, waiting, done;
  uint8_t  rep, what;          /* something to tell, and what */
  uint16_t poll, gap, cap, unrep;
  uint32_t limit, t0, next, until, fired, last, detail, looks, base;
  uint8_t  cond[ 24 ];
  uint8_t  steps[ WW_STEPS ][ 8 ];
  stage_t  win;                /* the text and class of kinds 1 and 2 */
} watch_t;

static watch_t  ww[ WW_N ];
static uint32_t ww_seen_at;     /* when a request last came from the host */
static uint32_t ww_dead;        /* ms without one after which all are put away, 0 never */
static uint32_t ww_offer;       /* when an event last went out */
static uint32_t ww_rest;        /* no look at the screen before then */
static unsigned ww_cost;        /* ms the last look at the screen took */
static unsigned ww_rr;
static uint8_t  ww_fine;
static uint8_t  px[ WW_PIXELS * 3 ];

static void ww_free( unsigned i ) { memset( &ww[i], 0, sizeof( ww[i] ) ); }

static void ww_event( unsigned i )
{
  watch_t *w = &ww[i];
  uint8_t *e = PAY;
  e[0] = 2; e[1] = (uint8_t)( i + 1 ); e[2] = w->what; e[3] = w->kind;
  wr32( e + 4, w->fired ); wr16( e + 8, w->unrep ); wr32( e + 10, w->last );
  e[14] = w->done; e[15] = w->nsteps; wr32( e + 16, w->detail );
  core_send_event( w->link, 20 );
  w->rep = 0; w->unrep = 0;
  ww_offer = os_ticks_ms( );
}

/* Put away for a reason the host is told of (out of time, the host was
   silent).  Firings not told of yet go out first, as what they were. */
static void ww_end( unsigned i, uint8_t state, uint8_t what )
{
  watch_t *w = &ww[i];
  if ( w->rep && w->unrep ) ww_event( i );
  w->state = state; w->waiting = 0;
  w->what = what; w->rep = 1;
}

/* What it does is done (or there was nothing to do): tell, and arm again or not. */
static void ww_finish( watch_t *w, uint32_t now )
{
  w->rep = 1;
  if ( w->unrep != 0xFFFF ) w->unrep++;
  if ( !( w->flags & 1 ) ) { w->what = 1; w->state = WS_DONE; return; }
  if ( w->fired >= w->cap ) { w->what = 3; w->state = WS_DONE; return; }
  w->what = 1; w->state = WS_ARMED;
  w->next = now + w->gap;
}

static void ww_act( unsigned i, uint32_t now )
{
  watch_t *w = &ww[i];
  while ( w->state == WS_ACTING ) {
    const uint8_t *s;
    if ( w->waiting ) {
      if ( !after( now, w->until ) ) return;
      w->waiting = 0; w->pc++; w->done++;
      continue;
    }
    if ( w->pc >= w->nsteps ) { ww_finish( w, now ); return; }
    s = w->steps[ w->pc ];
    switch ( s[0] ) {
      case 1:                                    /* wait */
        if ( rd16( s + 2 ) ) { w->waiting = 1; w->until = now + rd16( s + 2 ); continue; }
        break;
      case 2: {                                  /* what WIN_MOUSE takes */
        unsigned flags = rd16( s + 2 );
        int x = (int)rd16( s + 4 ), y = (int)rd16( s + 6 );
        if ( !( flags & 0x8000 ) ) {
          if ( x & 0x8000 ) x -= 0x10000;
          if ( y & 0x8000 ) y -= 0x10000;
        }
        os_mouse( flags, x, y );
        break;
      }
      case 3: {                                  /* what WIN_KEYS takes */
        unsigned taken, n = s[1] > 6 ? 6 : s[1];
        os_keys_raw( s + 2, n, &taken );
        break;
      }
      case 4: {                                  /* put a watch away */
        unsigned k;
        if ( s[1] == 0 ) w->flags &= (uint8_t)~1u;               /* this one: no more firings */
        else if ( s[1] == 0xFF ) { for ( k = 0; k < WW_N; k++ ) if ( k != i ) ww_free( k ); }
        else if ( s[1] <= WW_N && s[1] - 1u != i ) ww_free( s[1] - 1u );
        break;
      }
    }
    w->pc++; w->done++;
  }
}

static void ww_fire( unsigned i, uint32_t now, uint32_t detail )
{
  watch_t *w = &ww[i];
  if ( w->state != WS_ARMED ) return;
  w->detail = detail;
  w->fired++;
  w->last = now - w->t0;
  w->done = 0; w->pc = 0; w->waiting = 0;
  if ( !w->nsteps ) { ww_finish( w, now ); return; }
  w->state = WS_ACTING;
  ww_act( i, now );
}

/* A condition that holds for a while fires when it begins to hold. */
static void ww_level( unsigned i, uint32_t now, int holds, uint32_t detail )
{
  uint8_t was = ww[i].was;
  ww[i].was = (uint8_t)( holds != 0 );
  if ( holds && !was ) ww_fire( i, now, detail );
}

static int is_screen( unsigned kind ) { return kind >= 10 && kind <= 12; }

static void ww_look( unsigned i, uint32_t now )
{
  watch_t *w = &ww[i];
  const uint8_t *c = w->cond;

  if ( w->kind == 1 || w->kind == 2 ) {
    ui_rec r;
    int there;
    if ( !lk_tops( now ) ) return;
    w->looks++;
    there = lk_find( w->win.text, w->win.tlen, w->win.cls, w->win.clen, &r );
    ww_level( i, now, there == ( w->kind == 1 ), there ? r.win : 0 );
  } else if ( is_screen( w->kind ) ) {
    unsigned x = rd16( c ), y = rd16( c + 2 ), wd = rd16( c + 4 ), ht = rd16( c + 6 ), n = wd * ht, k;
    uint32_t t = os_ticks_ms( );
    uint8_t st = os_screen_rect( x, y, wd, ht, px );
    ww_cost = (unsigned)( os_ticks_ms( ) - t );
    if ( st != ST_OK ) return;
    w->looks++;
    if ( w->kind == 10 ) {                       /* it changed: by a checksum of the rectangle */
      uint32_t sum = 2166136261u;
      for ( k = 0; k < n * 3; k++ ) sum = ( sum ^ px[k] ) * 16777619u;
      if ( !w->have ) { w->have = 1; w->base = sum; return; }
      if ( sum == w->base ) return;
      w->base = sum;
      ww_fire( i, now, sum );
    } else {                                     /* so many pixels have the colour, or fewer */
      unsigned count = 0, tol = c[11], want = rd16( c + 12 );
      int r = c[8], g = c[9], b = c[10];
      for ( k = 0; k < n; k++ ) {
        int db = (int)px[ k * 3 ] - b, dg = (int)px[ k * 3 + 1 ] - g, dr = (int)px[ k * 3 + 2 ] - r;
        if ( db < 0 ) db = -db;
        if ( dg < 0 ) dg = -dg;
        if ( dr < 0 ) dr = -dr;
        if ( (unsigned)db <= tol && (unsigned)dg <= tol && (unsigned)dr <= tol ) count++;
      }
      ww_level( i, now, w->kind == 11 ? count >= want : count < want, count );
    }
  } else if ( w->kind >= 20 && w->kind <= 22 ) {
    uint8_t  m[ 16 ];
    unsigned n = c[4], k, differ = 0;
    w->looks++;
    if ( os_peek( rd32( c ), n, m ) != ST_OK ) return;          /* not there now: no look */
    for ( k = 0; k < n; k++ ) if ( m[k] != c[ 8 + k ] ) differ = 1;
    if ( w->kind != 22 ) { ww_level( i, now, w->kind == 20 ? !differ : (int)differ, m[0] ); return; }
    if ( !w->have ) { w->have = 1; memcpy( w->cond + 8, m, n ); return; }
    if ( !differ ) return;
    memcpy( w->cond + 8, m, n );
    ww_fire( i, now, m[0] );
  } else {
    uint32_t v = 0;
    w->looks++;
    if ( os_io_in( rd16( c ), 1, &v ) != ST_OK ) return;
    ww_level( i, now, ( ( (uint8_t)v & c[2] ) == c[3] ) == ( w->kind == 30 ), (uint8_t)v );
  }
}

static int ww_any( void )
{
  unsigned i;
  for ( i = 0; i < WW_N; i++ ) if ( ww[i].state == WS_ARMED || ww[i].state == WS_ACTING ) return 1;
  return 0;
}

static void ww_clock( void )
{
  uint8_t want = (uint8_t)( ww_any( ) || wf_running( ) );      /* (a search waits 2 ms between its slices) */
  if ( want != ww_fine ) { ww_fine = want; os_tick_fine( want ); }
}

static uint8_t ww_arm( const uint8_t *p, unsigned plen )
{
  watch_t  n;
  unsigned number, steps, off, k;
  stage_t  nothing;

  if ( plen < 39 ) return ST_BAD_ARGS;
  memset( &n, 0, sizeof( n ) );
  number = p[1]; n.kind = p[2]; n.flags = (uint8_t)( p[3] & 1 );
  n.poll = (uint16_t)rd16( p + 4 ); n.limit = rd32( p + 6 ); n.gap = (uint16_t)rd16( p + 10 );
  n.cap = (uint16_t)rd16( p + 12 ); steps = p[14];
  memcpy( n.cond, p + 15, 24 );
  if ( number < 1 || number > WW_N || steps > WW_STEPS || plen < 39 + steps * 8 + 2 ) return ST_BAD_ARGS;
  if ( n.flags & 1 ) {
    if ( !n.cap ) return ST_BAD_ARGS;
    if ( n.gap < 10 ) n.gap = 10;
  }
  if ( !n.poll ) n.poll = 20;
  switch ( n.kind ) {
    case 1: case 2:
      if ( n.poll < 50 ) n.poll = 50;
      break;
    case 10: case 11: case 12: {
      unsigned wd = rd16( n.cond + 4 ), ht = rd16( n.cond + 6 );
      if ( wd < 1 || ht < 1 || wd > 256 || ht > 256 || wd * ht > WW_PIXELS ) return ST_BAD_ARGS;
      if ( n.poll < 5 ) n.poll = 5;
      break;
    }
    case 20: case 21: case 22:
      if ( n.cond[4] < 1 || n.cond[4] > 16 ) return ST_BAD_ARGS;
      if ( n.poll < 2 ) n.poll = 2;
      break;
    case 30: case 31:
      if ( n.poll < 2 ) n.poll = 2;
      break;
    default:
      return ST_BAD_ARGS;
  }
  off = 39;
  for ( k = 0; k < steps; k++, off += 8 ) {
    if ( p[off] < 1 || p[off] > 4 ) return ST_BAD_ARGS;
    memcpy( n.steps[k], p + off, 8 );
  }
  n.nsteps = (uint8_t)steps;
  /* the text and class: as a stage without its kind */
  {
    uint8_t  tmp[ 3 + 255 + 255 ];
    unsigned left = plen - off;
    if ( left > sizeof( tmp ) - 1 ) left = sizeof( tmp ) - 1;
    tmp[0] = 1; memcpy( tmp + 1, p + off, left );
    if ( !stage_take( tmp, left + 1, n.kind <= 2 ? &n.win : &nothing ) ) return ST_BAD_ARGS;
  }
  n.link = (uint8_t)core_link( );
  n.t0 = n.next = os_ticks_ms( );
  n.state = WS_ARMED;
  ww[ number - 1 ] = n;
  ww_clock( );
  os_tick_soon( );
  return ST_OK;
}

static void do_watch( unsigned reqId, const uint8_t *p, unsigned plen )
{
  uint8_t st = ST_BAD_ARGS;
  if ( plen >= 1 ) switch ( p[0] ) {
    case 0:
      st = ww_arm( p, plen );
      break;
    case 1: {
      uint8_t *a = PAY;
      uint32_t now = os_ticks_ms( );
      unsigned i;
      a[0] = ST_OK; a[1] = WW_N; wr16( a + 2, ww_cost );
      for ( i = 0; i < WW_N; i++ ) {
        watch_t *w = &ww[i];
        uint8_t *r = a + 4 + i * 25;
        memset( r, 0, 25 );
        if ( w->state == WS_FREE ) continue;
        r[0] = w->state; r[1] = w->kind; r[2] = w->flags; r[3] = w->done; r[4] = w->nsteps;
        wr32( r + 5, w->fired ); wr32( r + 9, w->last ); wr32( r + 13, now - w->t0 );
        wr32( r + 17, w->looks ); wr32( r + 21, w->detail );
      }
      core_send( OP_WIN_WATCH_OK, reqId, 4 + WW_N * 25 );
      return;
    }
    case 2:
      if ( plen < 2 || p[1] > WW_N ) break;
      if ( p[1] ) ww_free( p[1] - 1u );
      else memset( ww, 0, sizeof( ww ) );
      ww_clock( );
      st = ST_OK;
      break;
    case 3:
      if ( plen < 3 ) break;
      ww_dead = (uint32_t)rd16( p + 1 ) * 1000u;
      st = ST_OK;
      break;
  }
  PAY[0] = st;
  core_send( OP_WIN_WATCH_OK, reqId, 1 );
}

/* ------------------------------------------------------------ the tick */

uint32_t core_tick( void )
{
  uint32_t now = os_ticks_ms( ), next = 1000;
  unsigned i;
  int      screen_due = 0;

  uint32_t find_next = wf_tick( );

  if ( tr.state == 1 && after( now, tr.next ) ) tr_look( now );

  if ( ww_dead && ww_any( ) && now - ww_seen_at >= ww_dead )
    for ( i = 0; i < WW_N; i++ )
      if ( ww[i].state == WS_ARMED || ww[i].state == WS_ACTING ) ww_end( i, WS_STOPPED, 4 );

  for ( i = 0; i < WW_N; i++ ) {
    watch_t *w = &ww[i];
    if ( w->state != WS_ARMED && w->state != WS_ACTING ) continue;
    if ( w->limit && now - w->t0 >= w->limit ) { ww_end( i, WS_TIMEOUT, 2 ); continue; }
    if ( w->state == WS_ACTING ) { ww_act( i, now ); continue; }
    if ( !after( now, w->next ) ) continue;
    if ( is_screen( w->kind ) ) {
      if ( !after( now, ww_rest ) ) continue;    /* the system gets its share between looks */
      screen_due = 1;
    }
    w->next = now + w->poll;                     /* (a firing that arms again moves it on by its gap) */
    ww_look( i, now );
  }
  if ( screen_due ) ww_rest = os_ticks_ms( ) + 2 * ww_cost + 2;

  /* what there is to tell: one event at a time, in turn */
  if ( now - ww_offer >= EV_GAP_MS )
    for ( i = 0; i < WW_N; i++ ) {
      unsigned k = ( ww_rr + i ) % WW_N;
      if ( ww[k].rep ) { ww_event( k ); ww_rr = k + 1; break; }
    }
  ww_clock( );

  /* when to come back */
  now = os_ticks_ms( );
  if ( tr.state == 1 ) { uint32_t d = after( now, tr.next ) ? 1 : tr.next - now; if ( d < next ) next = d; }
  for ( i = 0; i < WW_N; i++ ) {
    watch_t *w = &ww[i];
    uint32_t at, d;
    if ( w->rep ) { at = ww_offer + EV_GAP_MS; d = after( now, at ) ? 1 : at - now; if ( d < next ) next = d; }
    if ( w->state == WS_ARMED ) at = is_screen( w->kind ) && !after( w->next, ww_rest ) ? ww_rest : w->next;
    else if ( w->state == WS_ACTING ) at = w->waiting ? w->until : now;
    else continue;
    d = after( now, at ) ? 1 : at - now;
    if ( d < next ) next = d;
    if ( w->limit ) { at = w->t0 + w->limit; d = after( now, at ) ? 1 : at - now; if ( d < next ) next = d; }
  }
  if ( ww_dead && ww_any( ) && next > 250 ) next = 250;
  if ( find_next < next ) next = find_next;
  return next ? next : 1;
}

/* ------------------------------------------------------------ in and out */

void ww_seen( void ) { ww_seen_at = os_ticks_ms( ); }

void ww_request( uint8_t op, unsigned reqId, const uint8_t *p, unsigned plen )
{
  if ( op == OP_WIN_UI ) do_ui( reqId, p, plen );
  else if ( op == OP_WIN_TRIG ) do_trig( reqId, p, plen );
  else do_watch( reqId, p, plen );
}

void ww_init( void )
{
  memset( &tr, 0, sizeof( tr ) );
  memset( ww, 0, sizeof( ww ) );
  ui_state = 0; lk_top = 0;
  ww_dead = 0; ww_fine = 0; ww_cost = 0; ww_rr = 0;
  ww_seen_at = ww_offer = ww_rest = os_ticks_ms( );
}
