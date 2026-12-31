/* tsr.h - find, re-arm and unload a resident COMRADE. */
#ifndef TSR_H
#define TSR_H
#include "types.h"

/* Eight signature bytes, then a far pointer to the control block, sit right
   before int29_stub and int28_stub (isr.asm).  A new COMRADE follows the
   current INT 29h / INT 28h vector back to them. */
#define TSR_SIG      "COMRADE1"
#define TSR_CTL_VER  7               /* 2 adds the link flags + network fields; 3 the link state; 4 Windows; 5 the card's line;
                                        6 the network left to Windows (win_blk's last fields); 7 the INT 21h hook */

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
  /* version 4 */
  TSRVEC    isr2f, old2f;              /* our INT 2Fh hook (Windows' start and exit), 0: none */
  /* version 5 */
  uint8_t   nicVec, rsv5;              /* the network card's interrupt vector, once hooked (0: not) */
  TSRVEC    isrNic, oldNic;            /* our hook behind the packet driver's handler */
  /* version 7 */
  TSRVEC    isr21, old21;              /* our INT 21h hook (isr.asm: the serial line's second chance), 0: none */
} tsr_ctl;

/* A version 1 copy is serial-only. */
#define TSR_HAS_SERIAL( c )  ( (c)->ver < 2 || (c)->serial )
#define TSR_HAS_NET( c )     ( (c)->ver >= 2 && (c)->net )
#define TSR_NSTAT( c )       ( (c)->ver >= 3 && (c)->net ? (c)->nstat : 0 )

/* isr.asm's block for Windows: read by COMRADE's device there, which sets
   vmm and entry.  It sits in the code segment of the INT 2Fh stub. */
#pragma pack( push, 1 )
typedef struct {
  char      sig[ 8 ];                  /* "COMRADEW" */
  uint16_t  psp;                       /* our PSP: the device opens files as us */
  uint16_t  vmm;                       /* Windows' VMM version (030Ah, 0400h); 0: our device is not there */
  uint32_t  entry;                     /* the device's entry point, 0: none */
  uint8_t   sisVer[ 2 ];               /* what Windows is handed at INT 2Fh AX=1605h: */
  void __far *sisNext;
  const char __far *sisFile;           /*   the device's file, 0: offer nothing */
  uint32_t  sisRef;                    /*   this block's linear address */
  uint32_t  sisInst;
  TSRVEC    old2f;
  uint8_t   mode;                      /* 0 no Windows, 1 standard mode, 2 386 enhanced */
  uint8_t   rsv;
  uint16_t  uartBase;                  /* the serial link's UART, 0: none */
  uint32_t  note;                      /* the device's notes on freeing that port (comvxd.asm, free_port) */
  void ( __far *evt )( void );         /* the device calls this when it has an event to send (isr.asm, win_event_stub) */
  /* the network left to Windows (/win) */
  uint8_t   net;                       /* 0 not asked for, 1 listen, 2 connect */
  uint8_t   nstate;                    /* the device's word on its link (WNS_), 0 while Windows is not running */
  uint16_t  nport;
  uint32_t  npeer;                     /* 0: by name (nhost) */
  uint16_t  nerr;                      /* Windows' last error number on it */
  uint32_t  nip;                       /* this PC's address in Windows */
  char      nid[ 12 ];                 /* NET_ID_MAX */
  char      nhost[ 48 ];               /* NET_HOST_MAX */
  uint8_t   ngen;                      /* one more with each connection the device has had */
  uint8_t   nrt;                       /* the device: 1 = these came by a command (OP_WIN_NET), until Windows ends */
} win_blk_t;

/* win_blk.nstate */
#define WNS_NONE      0   /* Windows is not running (or the device is not there) */
#define WNS_WAIT      1   /* Windows is starting: its TCP/IP has not been asked yet */
#define WNS_NEED95    2   /* this Windows cannot do it (it takes Windows 95) */
#define WNS_NOSOCK    3   /* Windows has no TCP/IP (no WINSOCK.DLL, or it would not start) */
#define WNS_LISTEN    4   /* listening on the port */
#define WNS_DIAL      5   /* connecting, or waiting to try again */
#define WNS_UP        6   /* connected */
#define WNS_NONAME    7   /* the peer's name could not be looked up (tries again) */
#define WNS_STOPPED   8   /* told to stop by a command (until told to start, or Windows starts again) */
#pragma pack( pop )
#ifdef __cplusplus
extern "C" {
#endif
extern win_blk_t __far win_blk;
#ifdef __cplusplus
}
#endif

#define TSR_NIC_VEC( c )     ( (c)->ver >= 5 && (c)->net ? (c)->nicVec : 0 )
#define TSR_HAS_21( c )      ( (c)->ver >= 7 && (c)->isr21 )
#define TSR_HAS_WIN( c )     ( (c)->ver >= 4 && (c)->isr2f )
/* The resident copy's block for Windows: at the same place in its code segment as in ours
   (version 6 on: the same layout). */
#define TSR_WIN_BLK( c )     ( (c)->ver >= 6 && (c)->isr2f \
                               ? (win_blk_t __far *)MK_FP( FP_SEG( (c)->isr2f ), FP_OFF( &win_blk ) ) : (win_blk_t __far *)0 )

/* Hook INT 2Fh, to have Windows load the device in `file` (our own EXE) when
   it starts in 386 enhanced mode.  uartBase: the serial link's UART (0: no
   serial link), which the device has Windows leave alone.  Before tsr_publish. */
void win_install( const char __far *file, unsigned uartBase, unsigned psp );

/* Hook INT 21h for the serial link on this UART.  Before tsr_publish. */
void kick_install( unsigned uartBase );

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
