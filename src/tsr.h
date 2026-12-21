/* tsr.h - find, re-arm and unload a resident COMRADE. */
#ifndef TSR_H
#define TSR_H
#include "types.h"

/* Eight signature bytes, then a far pointer to the control block, sit right
   before int29_stub and int28_stub (isr.asm).  A new COMRADE follows the
   current INT 29h / INT 28h vector back to them. */
#define TSR_SIG      "COMRADE1"
#define TSR_CTL_VER  3               /* 2 adds the link flags + network fields; 3 the link state */

typedef void ( __interrupt __far *TSRVEC )( );

typedef struct {
  char      sig[ 8 ];                  /* TSR_SIG */
  uint16_t  ver;                       /* TSR_CTL_VER */
  uint16_t  psp;                       /* the resident copy's PSP */
  uint16_t  uartBase;
  uint8_t   uartIrq;
  uint8_t   uartVec;
  uint16_t  divisor;
  TSRVEC    isrUart, isr28, isr29;     /* our handlers */
  TSRVEC    oldUart, old28, old29;     /* the vectors they replaced */
  volatile unsigned __far *rxHead;     /* serial rings, reset on re-arm */
  volatile unsigned __far *rxTail;
  volatile unsigned __far *txHead;
  volatile unsigned __far *txTail;
  /* version 2 */
  uint8_t   serial;                    /* the serial link is installed */
  uint8_t   net;                       /* the network link is installed */
  uint8_t   pktInt;                    /* its packet driver interrupt */
  uint8_t   rsv;
  uint16_t  hIp, hArp;                 /* its packet driver handles */
  TSRVEC    isr08, old08;              /* its timer hook */
  /* version 3 */
  struct net_status_s __far *nstat;    /* the network link as it stands (0: no network) */
} tsr_ctl;

/* A version 1 copy is serial-only. */
#define TSR_HAS_SERIAL( c )  ( (c)->ver < 2 || (c)->serial )
#define TSR_HAS_NET( c )     ( (c)->ver >= 2 && (c)->net )
#define TSR_NSTAT( c )       ( (c)->ver >= 3 && (c)->net ? (c)->nstat : 0 )

/* Fill our control block and link it to the stubs (after every hook is in). */
void tsr_publish( unsigned psp, uint16_t divisor );

/* The resident copy, or 0 if none is found. */
tsr_ctl __far *tsr_find( void );

/* Reprogram the resident copy's UART and PIC mask and clear its serial rings.
   Returns 0, or 1 if its IRQ vector no longer points at it (UART re-armed
   anyway). */
int tsr_rearm( tsr_ctl __far *c, uint16_t divisor );

/* Free the install-time DOS blocks this copy owns (all but its program
   block and environment).  Call last, just before _dos_keep. */
void tsr_free_install_blocks( unsigned psp );

/* Unhook and free the resident copy.  Returns 0, or 1 with *vec = the first
   vector another program has hooked since (nothing is changed then). */
int tsr_unload( tsr_ctl __far *c, uint8_t *vec );

#endif
