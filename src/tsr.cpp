/*
   tsr.cpp - find, re-arm and unload a resident COMRADE.

   A second COMRADE used to go resident beside the first.  After a laptop
   suspend the first copy's UART settings are gone, so the link dies, and
   loading again cost another ~100 KB.  Now a new COMRADE looks for a resident
   copy first (through the signature before its INT 29h / INT 28h stubs) and
   either re-arms it in place, replaces it, or unloads it (/U).
*/

#include <dos.h>
#include <conio.h>
#include <string.h>
#include "tsr.h"
#include "serial.h"
#include "dossafe.h"
#include "resident.h"
#include "net.h"

extern "C" void tsr_set_ctl( unsigned seg, unsigned off );   /* isr.asm */
extern void serial_ctl_fill( tsr_ctl __far *c );            /* serial.cpp */
extern void capture_ctl_fill( tsr_ctl __far *c );           /* capture.cpp */
extern void timer_ctl_fill( tsr_ctl __far *c );             /* serial.cpp */

extern "C" void __far int2f_stub( void );                   /* isr.asm */

static tsr_ctl g_ctl;
static TSRVEC  g_old21 = 0;                                  /* 0: INT 21h not hooked */
extern "C" void __far int21_stub( void );                   /* isr.asm */
extern "C" void kick_set( unsigned seg, unsigned off, unsigned uartBase );
static TSRVEC  g_old2f = 0;                                  /* 0: INT 2Fh not hooked */

void win_install( const char __far *file, unsigned uartBase, unsigned psp )
{
  win_blk_t __far *w = &win_blk;
  g_old2f    = _dos_getvect( 0x2F );
  w->old2f   = g_old2f;
  w->sisFile = file;
  w->uartBase = uartBase;
  w->psp     = psp;
  w->evt     = win_event_stub;
  w->sisRef  = ( (uint32_t)FP_SEG( w ) << 4 ) + FP_OFF( w );
  _dos_setvect( 0x2F, (TSRVEC)int2f_stub );
}

/* INT 21h AH=52h: segment of the first memory control block (ES:[BX-2]). */
extern unsigned first_mcb( void );
#pragma aux first_mcb =     \
  "mov ah,0x52"             \
  "int 0x21"                \
  "mov ax,es:[bx-2]"        \
  modify [ax bx es]         \
  value [ax];

/* INT 21h AX=5802h: UMB link state (AL). */
extern unsigned char umb_link_get( void );
#pragma aux umb_link_get =  \
  "mov ax,0x5802"           \
  "int 0x21"                \
  modify [ax]               \
  value [al];

/* INT 21h AX=5803h: set UMB link state (BX). */
extern void umb_link_set( unsigned on );
#pragma aux umb_link_set =  \
  "mov ax,0x5803"           \
  "int 0x21"                \
  parm [bx]                 \
  modify [ax];

/* INT 21h AH=49h: free the memory block at ES. */
extern void dos_free( unsigned seg );
#pragma aux dos_free =      \
  "mov ah,0x49"             \
  "int 0x21"                \
  parm [es]                 \
  modify [ax];

/* INT 21h AH=3Eh: close handle BX (of the current PSP). */
extern void dos_close( unsigned h );
#pragma aux dos_close =     \
  "mov ah,0x3e"             \
  "int 0x21"                \
  parm [bx]                 \
  modify [ax];

void kick_install( unsigned uartBase )
{
  g_old21 = _dos_getvect( 0x21 );
  kick_set( FP_SEG( (void __far *)g_old21 ), FP_OFF( (void __far *)g_old21 ), uartBase );
  _dos_setvect( 0x21, (TSRVEC)int21_stub );
}

void tsr_publish( unsigned psp, uint16_t divisor )
{
  tsr_ctl __far *c = &g_ctl;
  _fmemcpy( c->sig, TSR_SIG, 8 );
  c->ver     = TSR_CTL_VER;
  c->psp     = psp;
  c->divisor = divisor;
  serial_ctl_fill( c );
  capture_ctl_fill( c );
  c->serial  = g_serial_on;
  c->net     = g_net_on;
  if ( g_net_on ) {
    c->pktInt = net_pkt_int( );
    net_handles( &c->hIp, &c->hArp );
    timer_ctl_fill( c );
    c->nstat = &g_nstat;
  } else c->nstat = 0;
  c->isr2f = g_old2f ? (TSRVEC)int2f_stub : (TSRVEC)0;
  c->old2f = g_old2f;
  c->isr21 = g_old21 ? (TSRVEC)int21_stub : (TSRVEC)0;
  c->old21 = g_old21;
  tsr_set_ctl( FP_SEG( c ), FP_OFF( c ) );
}

static tsr_ctl __far *probe( TSRVEC v )
{
  unsigned seg = FP_SEG( (void __far *)v ), off = FP_OFF( (void __far *)v );
  tsr_ctl __far *c;
  if ( off < 12 ) return 0;
  if ( _fmemcmp( MK_FP( seg, off - 12 ), TSR_SIG, 8 ) ) return 0;
  c = *(tsr_ctl __far * __far *)MK_FP( seg, off - 4 );
  if ( !c ) return 0;
  if ( _fmemcmp( c->sig, TSR_SIG, 8 ) || c->ver < 1 || c->ver > TSR_CTL_VER ) return 0;
  return c;
}

tsr_ctl __far *tsr_find( void )
{
  tsr_ctl __far *c = probe( _dos_getvect( 0x29 ) );
  if ( !c ) c = probe( _dos_getvect( 0x28 ) );
  return c;
}

static int vec_is( uint8_t n, TSRVEC v )
{
  TSRVEC cur = _dos_getvect( n );
  return FP_SEG( (void __far *)cur ) == FP_SEG( (void __far *)v ) &&
         FP_OFF( (void __far *)cur ) == FP_OFF( (void __far *)v );
}

/* Mask or unmask an IRQ.  IRQ 8-15 sit on the slave PIC, which also needs the
   cascade (IRQ 2) open on the master; the cascade is shared, so it is never
   masked here. */
static void pic_mask( uint8_t irq, int on )
{
  unsigned port = ( irq < 8 ) ? 0x21 : 0xA1;
  uint8_t  bit  = (uint8_t)( 1 << ( irq & 7 ) );
  uint8_t  m    = (uint8_t)inp( port );
  outp( port, (uint8_t)( on ? ( m | bit ) : ( m & ~bit ) ) );
  if ( irq >= 8 && !on ) outp( 0x21, (uint8_t)( inp( 0x21 ) & ~( 1 << 2 ) ) );
}

int tsr_rearm( tsr_ctl __far *c, uint16_t divisor )
{
  unsigned b = c->uartBase;
  if ( !TSR_HAS_SERIAL( c ) ) return 0;          /* nothing to re-arm */
  _disable( );
  outp( b + 1, 0x00 );                           /* IER off while we set up */
  outp( b + 3, 0x80 );                           /* DLAB=1 */
  outp( b + 0, (uint8_t)( divisor & 0xFF ) );
  outp( b + 1, (uint8_t)( divisor >> 8 ) );
  outp( b + 3, 0x03 );                           /* 8N1, DLAB=0 */
  outp( b + 2, 0x07 );                           /* enable + clear FIFOs */
  outp( b + 4, 0x0B );                           /* DTR+RTS+OUT2 */
  (void)inp( b + 5 ); (void)inp( b + 0 );
  (void)inp( b + 2 ); (void)inp( b + 6 );
  *c->rxHead = 0; *c->rxTail = 0;                /* drop half-received frames */
  *c->txHead = 0; *c->txTail = 0;                /* and stale replies */
  c->divisor = divisor;
  pic_mask( c->uartIrq, 0 );
  outp( b + 1, 0x01 );                           /* RX interrupts on */
  _enable( );
  return vec_is( c->uartVec, c->isrUart ) ? 0 : 1;
}

/* Close the handles the resident copy left open: file transfers aborted by a
   link drop leak them ("DOS error 4"), and a copy installed before the
   installer closed its standard ones still holds those (and with them the
   file-table entries of any redirection it was started with). */
static void close_handles( unsigned psp )
{
  uint8_t __far *jft = *(uint8_t __far * __far *)MK_FP( psp, 0x34 );
  unsigned n  = PEEKW( psp, 0x32 );
  unsigned me = getCurrentPSP( );
  unsigned h;
  setCurrentPSP( psp );
  for ( h = 0; h < n; h++ )
    if ( jft[ h ] != 0xFF ) dos_close( h );
  setCurrentPSP( me );
}

/* Free every memory block the resident copy owns (program, environment, any
   allocations), low memory and UMBs. */
static void free_blocks( unsigned psp )
{
  unsigned list[ 16 ];
  unsigned n = 0, i, seg;
  unsigned char link = umb_link_get( );
  umb_link_set( 1 );
  seg = first_mcb( );
  for ( ;; ) {
    uint8_t sig = PEEKB( seg, 0 );
    if ( sig != 'M' && sig != 'Z' ) break;
    if ( PEEKW( seg, 1 ) == psp && n < 16 ) list[ n++ ] = seg + 1;
    if ( sig == 'Z' ) break;
    seg += PEEKW( seg, 3 ) + 1;
  }
  for ( i = 0; i < n; i++ ) dos_free( list[ i ] );
  umb_link_set( link );
}

/* Before going resident: free the DOS blocks the C library allocated during
   install (its far heap grows in 8K blocks above the program).  Nothing
   resident uses them, and left in place they split off the memory the
   smaller _dos_keep gives back.  Keeps the program block and environment. */
void tsr_free_install_blocks( unsigned psp )
{
  unsigned list[ 16 ];
  unsigned n = 0, i, seg;
  unsigned env = PEEKW( psp, 0x2C );
  unsigned char link = umb_link_get( );
  umb_link_set( 1 );
  seg = first_mcb( );
  for ( ;; ) {
    uint8_t sig = PEEKB( seg, 0 );
    if ( sig != 'M' && sig != 'Z' ) break;
    if ( PEEKW( seg, 1 ) == psp && seg + 1 != psp && seg + 1 != env && n < 16 )
      list[ n++ ] = seg + 1;
    if ( sig == 'Z' ) break;
    seg += PEEKW( seg, 3 ) + 1;
  }
  for ( i = 0; i < n; i++ ) dos_free( list[ i ] );
  umb_link_set( link );
}

int tsr_unload( tsr_ctl __far *c, uint8_t *vec )
{
  unsigned b   = c->uartBase;
  unsigned psp = c->psp;
  uint8_t  irq = c->uartIrq, uv = c->uartVec;
  TSRVEC   oU = c->oldUart, o28 = c->old28, o29 = c->old29;

  int      ser = TSR_HAS_SERIAL( c ), net = TSR_HAS_NET( c );

  if ( ser && !vec_is( uv, c->isrUart ) ) { *vec = uv;   return 1; }
  if ( net && !vec_is( 0x08, c->isr08 ) ) { *vec = 0x08; return 1; }
  if ( TSR_NIC_VEC( c ) && !vec_is( TSR_NIC_VEC( c ), c->isrNic ) ) { *vec = TSR_NIC_VEC( c ); return 1; }
  if ( TSR_HAS_21( c ) && !vec_is( 0x21, c->isr21 ) ) { *vec = 0x21; return 1; }
  if ( TSR_HAS_WIN( c ) && !vec_is( 0x2F, c->isr2f ) ) { *vec = 0x2F; return 1; }
  if ( !vec_is( 0x28, c->isr28 ) ) { *vec = 0x28; return 1; }
  if ( !vec_is( 0x29, c->isr29 ) ) { *vec = 0x29; return 1; }

  if ( net ) {
    /* Stop its timer first (so it no longer drives the packet driver), then
       give its packet types back (so no more frames are handed to it). */
    _disable( );
    _dos_setvect( 0x08, c->old08 );
    if ( TSR_NIC_VEC( c ) ) _dos_setvect( TSR_NIC_VEC( c ), c->oldNic );
    _enable( );
    net_release_handles( c->pktInt, c->hIp, c->hArp );
  }
  if ( ser ) {
    _disable( );
    outp( b + 1, 0x00 );                         /* UART interrupts off */
    outp( b + 4, 0x00 );                         /* OUT2 off: IRQ line released */
    pic_mask( irq, 1 );                          /* mask its IRQ */
    _enable( );
    if ( oU ) _dos_setvect( uv, oU );
  }
  if ( TSR_HAS_WIN( c ) ) _dos_setvect( 0x2F, c->old2f );
  if ( TSR_HAS_21( c ) ) _dos_setvect( 0x21, c->old21 );
  if ( o28 ) _dos_setvect( 0x28, o28 );
  if ( o29 ) _dos_setvect( 0x29, o29 );

  close_handles( psp );
  free_blocks( psp );
  return 0;
}
