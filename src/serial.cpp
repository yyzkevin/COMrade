/*
   serial.cpp - interrupt-driven 16550 UART driver.

   This replaces the mTCP networking entirely.  A serial UART is hardware
   interrupt-driven and byte-oriented, so there is no cooperative polling to do
   and the ISR is tiny: on each interrupt we drain received bytes into an RX
   ring and push queued bytes from a TX ring into the transmit register.  This
   is safe to fire at any time, including during command execution, because it
   touches no DOS and no packet driver -- which is exactly what made mTCP-from-
   interrupt unworkable.

   After servicing the hardware, whoever gets the core lock runs core_service()
   (resident.cpp) to turn complete frames into responses.  Heavy work (a screen snapshot) just fills
   the TX ring; the bytes leave gradually under the transmit interrupt.
*/

#include <dos.h>
#include <conio.h>
#include "serial.h"
#include "resident.h"
#include "tsr.h"

#define RX_SZ  2048u
#define RX_MASK (RX_SZ - 1u)
#define TX_SZ  8192u
#define TX_MASK (TX_SZ - 1u)

static volatile uint8_t  rxbuf[ RX_SZ ];
static volatile unsigned rxHead = 0, rxTail = 0;   /* head=ISR writes, tail=consumer */
static volatile uint8_t  txbuf[ TX_SZ ];
static volatile unsigned txHead = 0, txTail = 0;   /* head=producer, tail=ISR writes */

static unsigned uartBase = 0x3F8;
static uint8_t  uartIrq  = 4;
static unsigned uartVec  = 0x0C;
static uint8_t  uartSlave = 0;                  /* IRQ 8-15: on the slave PIC (AT) */
static uint8_t  txBurst = 1;                    /* bytes a transmit interrupt may send: 16 with a 16550's FIFO */

typedef void ( __interrupt __far *INTVEC )( );
static INTVEC oldUartVec;

#define R_RBR (uartBase + 0)
#define R_THR (uartBase + 0)
#define R_IER (uartBase + 1)
#define R_DLL (uartBase + 0)
#define R_DLM (uartBase + 1)
#define R_FCR (uartBase + 2)
#define R_LCR (uartBase + 3)
#define R_MCR (uartBase + 4)
#define R_LSR (uartBase + 5)

#define IER_RX   0x01
#define IER_TX   0x02

/* Implemented in resident.cpp. */
extern uint8_t g_fkeep;                          /* nonzero: a file is kept open (resident.cpp) */
extern volatile uint8_t g_pend_op;               /* nonzero: a file op is waiting */
volatile uint8_t g_uart_ovr = 0;                 /* the UART lost a byte since this was last cleared */
extern uint8_t g_rs_on;                          /* nonzero: a file is being sent as a stream */
extern void keys_pump( void );                   /* drain deferred keystrokes (keys.cpp) */

static INTVEC oldInt28 = 0;
static unsigned char idle_stack[ 3072 ];         /* private stack for the INT 28h stub */

/* From isr.asm: the INT 28h stub switches to a private stack before any work
   (DOS issues INT 28h on a stack too small for Watcom's __interrupt prologue,
   which crashes the box on heavy command output). */
extern "C" void __far int28_stub( void );
extern "C" void idle_set_stack( unsigned ss, unsigned sp );
extern "C" void evt_set( unsigned ds, unsigned sp, unsigned busy );


/* A would-be "chain to the previous INT 28h handler" thunk -- retained but
   NOT invoked: idle_isr_c references it only as `(void)call_old28;` and
   int28_stub just IRETs.  We do not chain INT 28h; the e2e passes (incl. heavy
   output) on both MS-DOS 6.22 and FreeDOS without it.  (_chain_intr faults in
   this build anyway.)  Kept in case another resident's INT 28h hook must be
   chained on real hardware. */
extern void call_old28( void );
#pragma aux call_old28 =      \
    "pushf"                   \
    "call dword ptr oldInt28" \
    modify [ax bx cx dx si di es];

/* Called by int28_stub on the private stack.  INT 28h fires while DOS waits on
   console input -- the safe window to feed the BIOS type-ahead buffer (the
   foreground is idle, not mid buffer-read) and to do deferred file I/O. */
extern "C" void idle_isr_c( void )
{
  keys_pump( );                                  /* drain deferred keystrokes safely */
  if ( g_pend_op || g_fkeep || g_rs_on ) {
    _disable( );
    if ( !g_core_busy ) {
      g_core_busy = 1;
      _enable( );
      resident_idle( );                          /* drain a deferred file op */
      core_service( );                           /* + whatever arrived meanwhile */
    }
    _enable( );
  }
  (void)call_old28;
}

/* The byte-level ISR is tiny, but core_service() parses frames, builds screen
   snapshots, etc. -- far more stack than the random foreground code we may have
   interrupted can spare.  So it runs on a private stack, taken only with the
   core lock, so a nested serial or timer interrupt only buffers bytes (it
   never re-enters the heavy path). */
static unsigned char priv_stack[ 4096 ];
static void ( __far *g_fn )( void ) = 0;
static unsigned g_new_sp = 0, g_sv_ss = 0, g_sv_sp = 0;

/* g_fn may return with any DS (Watcom's large model lets DS float: compiled
   code reaches DGROUP through SS), so DS is reloaded from SS -- still DGROUP,
   on the private stack -- before g_sv_ss/g_sv_sp are read back. */
static void pump_priv( void );
#pragma aux pump_priv =              \
    "cli"                            \
    "mov  word ptr g_sv_ss, ss"      \
    "mov  word ptr g_sv_sp, sp"      \
    "mov  ax, ds"                    \
    "mov  ss, ax"                    \
    "mov  sp, word ptr g_new_sp"     \
    "sti"                            \
    "call dword ptr g_fn"            \
    "cli"                            \
    "mov  ax, ss"                    \
    "mov  ds, ax"                    \
    "mov  ss, word ptr g_sv_ss"      \
    "mov  sp, word ptr g_sv_sp"      \
    "sti"                            \
    modify [ax bx cx dx si di es];

static void __interrupt __far uart_isr( void )
{
  for ( ;; ) {
    uint8_t lsr = (uint8_t)inp( R_LSR );
    if ( lsr & 0x01 ) {                          /* received data available */
      uint8_t c = (uint8_t)inp( R_RBR );         /* read RBR to clear DR + line errors */
      if ( lsr & 0x02 ) g_uart_ovr = 1;          /* overrun: we came too late for a byte (resident.cpp holds the network back) */
      if ( !( lsr & 0x1E ) ) {                   /* no Overrun/Parity/Framing/Break -> keep */
        unsigned n = ( rxHead + 1 ) & RX_MASK;
        if ( n != rxTail ) { rxbuf[ rxHead ] = c; rxHead = n; }   /* else drop (full) */
      }                                          /* else: corrupt byte -> drop; CRC -> retry */
      continue;
    }
    if ( ( lsr & 0x20 ) && ( txTail != txHead ) ) {  /* THR empty + data queued */
      uint8_t n = txBurst;                       /* a FIFO takes 16 at once: a sixteenth of the interrupts, */
      if ( n > 1 && ( inp( R_FCR ) & 0xC0 ) != 0xC0 ) {   /* which is what a transfer costs inside Windows */
        outp( R_FCR, 0x01 );                     /* Windows can turn it off as it starts: on again, or only the */
        if ( ( inp( R_FCR ) & 0xC0 ) != 0xC0 ) n = 1;     /* last of every 16 bytes would go out */
      }
      do {
        outp( R_THR, txbuf[ txTail ] );
        txTail = ( txTail + 1 ) & TX_MASK;
      } while ( --n && txTail != txHead );
      continue;
    }
    break;
  }
  /* All off first, then what is wanted.  The PIC only sees the line RISE.  A byte that comes in after the last look above, while
     a transmit interrupt is still pending, never lets it fall: no further interrupt, the FIFO fills up, and the link is dead until
     COMRADE is run again.  With it taken down here, whatever is waiting raises it anew, and comes right after the EOI. */
  outp( R_IER, 0x00 );
  outp( R_IER, ( txTail != txHead ) ? ( IER_RX | IER_TX ) : IER_RX );
  if ( uartSlave ) outp( 0xA0, 0x20 );           /* EOI to the slave PIC first, */
  outp( 0x20, 0x20 );                            /* then the master (cascade on IRQ2) */
  if ( !g_core_busy ) {                          /* guard BEFORE the stack switch */
    g_core_busy = 1;
    g_fn = core_service;                         /* releases the lock itself */
    pump_priv( );                                /* MUST be called directly from an ISR */
  }
}

/* The Windows device's call, when it has something to say unasked: isr.asm's
   win_event_stub (a far call in V86 mode, in the system VM, when that VM may
   be interrupted) takes the core lock if it is free, and comes here on the
   private stack.  The event is fetched from the device and sent.  If the lock
   is taken the stub just returns: the device calls again. */
extern "C" void evt_isr_c( void )
{
  resident_event( );
  core_service( );                               /* + whatever arrived meanwhile; releases the lock */
}

/* ---------------------------------------------------------- timer (network)

   In network mode the stack is driven from the timer: after the BIOS has had
   its tick (and sent the EOI), take the core lock if it is free and run
   core_service() -- retransmits, DHCP, and frames the packet driver handed
   us.  Installed only in network mode. */
static INTVEC oldInt08 = 0;
static volatile uint32_t g_ticks = 0;

/* Chain through a vector given by address: ES:BX comes from a segment fixup,
   so this works before the __interrupt function has loaded DS (Watcom loads
   it lazily, at the first C access -- an inline "call dword ptr oldInt08"
   would go through the interrupted program's DS). */
extern void call_vec( INTVEC __far *v );
#pragma aux call_vec =        \
    "pushf"                   \
    "call dword ptr es:[bx]"  \
    parm [es bx]              \
    modify [ax bx cx dx si di es];

static void __interrupt __far timer_isr( void )
{
  call_vec( &oldInt08 );                         /* BIOS tick + EOI */
  g_ticks++;
  if ( !g_core_busy ) {
    g_core_busy = 1;
    g_fn = core_service;
    pump_priv( );
  }
}

/* Leaves the interrupt flag as it found it: called with interrupts off too. */
static unsigned flags_cli( void );
#pragma aux flags_cli = "pushf" "pop ax" "cli" value [ax];
static void flags_set( unsigned f );
#pragma aux flags_set = "push ax" "popf" parm [ax];

/* The network card's own interrupt.  The timer alone would answer a frame at
   the next tick, up to 55 ms late; behind the packet driver's handler (which
   takes the frame and sends the EOI) the core runs at once.  Hooked when the
   vector is known: the driver names it (net_irq_vec) or a frame shows it
   (net.cpp, nic_find).  A direct write: this runs where DOS can't be called. */
static INTVEC  oldNic = 0;
static uint8_t nicVec = 0;
static tsr_ctl __far *g_tc = 0;

static void __interrupt __far nic_isr( void )
{
  call_vec( &oldNic );                           /* the packet driver: frame taken, EOI sent */
  if ( !g_core_busy ) {
    g_core_busy = 1;
    g_fn = core_service;
    pump_priv( );
  }
}

static void nic_ctl_fill( void )
{
  if ( !g_tc ) return;
  g_tc->nicVec = nicVec;
  g_tc->isrNic = (TSRVEC)nic_isr;
  g_tc->oldNic = oldNic;
}

void core_nic_hook( uint8_t vec )
{
  INTVEC __far *v = (INTVEC __far *)MK_FP( 0, 4 * vec );
  unsigned f;
  if ( nicVec || !vec ) return;
  f = flags_cli( );
  oldNic = *v;
  if ( oldNic ) {                                /* (nothing on that vector: not the card's after all) */
    nicVec = vec;
    *v = (INTVEC)nic_isr;
    nic_ctl_fill( );
  }
  flags_set( f );
}

void timer_ctl_fill( tsr_ctl __far *c )
{
  c->isr08 = (TSRVEC)timer_isr;
  c->old08 = oldInt08;
  g_tc = c;
  nic_ctl_fill( );
}


uint32_t core_ticks( void )
{
  uint32_t t;
  unsigned f = flags_cli( );
  t = g_ticks;
  flags_set( f );
  return t;
}

void core_timer_install( void )
{
  g_new_sp = (unsigned)( priv_stack + sizeof( priv_stack ) - 2 );
  oldInt08 = _dos_getvect( 0x08 );
  _dos_setvect( 0x08, (INTVEC)timer_isr );
}

/* INT 28h: DOS issues this while idle/waiting for console input -- the one safe
   window to call the file functions.  Drain any deferred file op here, on the
   private stack.  pump_priv() must be invoked directly from this __interrupt
   handler (routing it through a normal function corrupts the stack switch). */
void serial_hook_idle( void )
{
  idle_set_stack( FP_SEG( (void __far *)idle_stack ),            /* DGROUP (DS floats) */
                  FP_OFF( (void __far *)( idle_stack + sizeof( idle_stack ) - 2 ) ) );
  evt_set( FP_SEG( (void __far *)priv_stack ),                   /* for win_event_stub: the core's stack and lock */
           FP_OFF( (void __far *)( priv_stack + sizeof( priv_stack ) - 2 ) ),
           FP_OFF( (void __far *)&g_core_busy ) );
  oldInt28 = _dos_getvect( 0x28 );
  _dos_setvect( 0x28, (INTVEC)int28_stub );
}

void serial_install( unsigned base, uint8_t irq, uint16_t divisor )
{
  uint8_t mask;
  uartBase = base;
  uartIrq  = irq;
  uartVec  = ( irq < 8 ) ? ( 0x08 + irq ) : ( 0x70 + irq - 8 );
  uartSlave = ( irq >= 8 );

  outp( R_IER, 0x00 );                           /* interrupts off while we set up */
  outp( R_LCR, 0x80 );                           /* DLAB=1 */
  outp( R_DLL, (uint8_t)( divisor & 0xFF ) );
  outp( R_DLM, (uint8_t)( divisor >> 8 ) );
  outp( R_LCR, 0x03 );                           /* 8N1, DLAB=0 */
  outp( R_FCR, 0x07 );                           /* enable + clear FIFOs, 1-byte trigger */
  txBurst = ( ( inp( R_FCR ) & 0xC0 ) == 0xC0 ) ? 16 : 1;   /* IIR says whether there is a working FIFO */
  outp( R_MCR, 0x0B );                           /* DTR+RTS+OUT2 (OUT2 gates IRQ to PIC) */
  (void)inp( R_LSR ); (void)inp( R_RBR );        /* clear any pending state */
  (void)inp( uartBase + 2 ); (void)inp( uartBase + 6 );

  g_new_sp = (unsigned)( priv_stack + sizeof( priv_stack ) - 2 );

  oldUartVec = _dos_getvect( uartVec );
  _dos_setvect( uartVec, (INTVEC)uart_isr );

  _disable( );
  if ( uartSlave ) {
    mask = (uint8_t)inp( 0xA1 );
    outp( 0xA1, (uint8_t)( mask & ~( 1 << ( uartIrq - 8 ) ) ) );  /* unmask our IRQ */
    mask = (uint8_t)inp( 0x21 );
    outp( 0x21, (uint8_t)( mask & ~( 1 << 2 ) ) );                /* + the cascade */
  } else {
    mask = (uint8_t)inp( 0x21 );
    outp( 0x21, (uint8_t)( mask & ~( 1 << uartIrq ) ) );          /* unmask our IRQ */
  }
  _enable( );

  outp( R_IER, IER_RX );                          /* enable RX interrupts */
}

void serial_uninstall( void )
{
  uint8_t mask;
  outp( R_IER, 0x00 );
  _disable( );
  if ( uartSlave ) {                              /* leave the cascade alone: shared */
    mask = (uint8_t)inp( 0xA1 );
    outp( 0xA1, (uint8_t)( mask | ( 1 << ( uartIrq - 8 ) ) ) );
  } else {
    mask = (uint8_t)inp( 0x21 );
    outp( 0x21, (uint8_t)( mask | ( 1 << uartIrq ) ) );
  }
  _enable( );
  if ( oldUartVec ) _dos_setvect( uartVec, oldUartVec );
}

/* The transmit ring, for the network stack to use when there is no serial
   link (TCP-only): it is idle then. */
uint8_t __far *serial_tx_buffer( unsigned *size )
{
  *size = TX_SZ;
  return (uint8_t __far *)txbuf;
}

unsigned serial_rx_count( void )
{
  return ( rxHead - rxTail ) & RX_MASK;
}

int serial_rx_get( void )
{
  int c;
  if ( rxTail == rxHead ) return -1;
  c = rxbuf[ rxTail ];
  rxTail = ( rxTail + 1 ) & RX_MASK;
  return c;
}

/* Room in the TX ring (a stream sends its next piece when there is some). */
unsigned serial_tx_room( void )
{
  return ( TX_SZ - 1u ) - ( ( txHead - txTail ) & TX_MASK );
}

unsigned serial_tx( const uint8_t *buf, unsigned len )
{
  unsigned i;
  for ( i = 0; i < len; i++ ) {
    unsigned n = ( txHead + 1 ) & TX_MASK;
    if ( n == txTail ) break;                     /* TX ring full -> drop rest */
    txbuf[ txHead ] = buf[i];
    txHead = n;
  }
  outp( R_IER, IER_RX | IER_TX );                 /* (re)enable transmit interrupt */
  return i;
}

/* For tsr.cpp: describe this copy so a later COMRADE can find, re-arm or
   unload it. */
void serial_ctl_fill( tsr_ctl __far *c )
{
  c->uartBase = uartBase;
  c->uartIrq  = uartIrq;
  c->uartVec  = (uint8_t)uartVec;
  c->isrUart  = (TSRVEC)uart_isr;
  c->oldUart  = oldUartVec;
  c->isr28    = (TSRVEC)int28_stub;
  c->old28    = oldInt28;
  c->rxHead   = &rxHead;
  c->rxTail   = &rxTail;
  c->txHead   = &txHead;
  c->txTail   = &txTail;
}
