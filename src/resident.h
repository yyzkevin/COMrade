/* resident.h - control core for COMRADE (serial and network links). */
#ifndef RESIDENT_H
#define RESIDENT_H
#include "types.h"

void resident_setup( unsigned psp );
void resident_announce( void );        /* HELLO on the serial line */   /* record our PSP + InDOS, send HELLO */

#define RESIDENT_CBUF_BYTES  4300u      /* = OUTBUF_SZ in resident.cpp */
void resident_set_cbuf( uint8_t __far *p );   /* LZSS scratch; 0 = no compression */

/* Links.  Each has its own parse buffer; a reply goes back on the link its
   request came in on (including a file op deferred to DOS idle time). */
#define LINK_SERIAL  0
#define LINK_NET     1
extern uint8_t g_serial_on, g_net_on;
/* The network left to Windows (/win): the network link's bytes come from and go to COMRADE's
   device there, which keeps the connection through Windows' TCP/IP (resident_event). */
extern uint8_t g_net_win;

unsigned link_room( uint8_t link );                         /* free parse-buffer space */
void     link_feed( uint8_t link, const uint8_t __far *p, unsigned n );  /* append + dispatch */
void     link_reset( uint8_t link );                        /* drop a half-received frame */
uint8_t __far *resident_serial_inbuf( unsigned *size );   /* idle without serial: lent to TCP */
void     resident_set_net_inbuf( uint8_t __far *p, unsigned size );

/* The core lock.  Whoever takes it (the serial ISR, the timer ISR, the DOS
   idle hook) runs core_service(), which handles everything pending on every
   link and returns with the lock released and interrupts OFF, having checked
   with interrupts off that nothing new arrived meanwhile. */
extern volatile uint8_t g_core_busy;
void core_service( void );
void resident_idle( void );            /* a deferred file op (lock held) */
void resident_event( void );           /* fetch the Windows device's event and send it (lock held) */

/* serial.cpp: BIOS ticks counted by our timer hook (network mode only). */
uint32_t core_ticks( void );
void     core_timer_install( void );
void     core_nic_hook( uint8_t vec );     /* the card's interrupt vector (0: unknown): run the core behind it too */

#endif
