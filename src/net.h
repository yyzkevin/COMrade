/*
   net.h - COMRADE's own small TCP/IP stack, on a DOS packet driver.

   Everything in net.cpp and netisr.asm is linked into NET_TEXT, a code segment
   placed after the startup stack (build.sh), so a serial-only COMRADE goes
   resident without it.  Calls into it are only made when the network link is
   on (g_net_on), so the serial-only copy never jumps into freed memory.

   The stack is driven from the timer interrupt (serial.cpp) under the core
   lock, and from the packet driver's receive upcall (netisr.asm), which only
   copies frames into the receive ring.  Nothing here calls DOS.
*/
#ifndef NET_H
#define NET_H
#include "types.h"

#define NET_HOST_MAX    48     /* host name for /connect, with its NUL */
#define NET_ID_MAX      12     /* /ID pairing code, with its NUL */

/* Static configuration (agent.cpp fills it from the command line). */
typedef struct {
  uint32_t  ip, mask, gw;      /* network byte order (as in a packet); ip 0 = DHCP */
  uint32_t  peer;              /* connect: the peer's address (0 = listen) */
  uint16_t  port;              /* listen: our port; connect: the peer's port */
  uint8_t   pktInt;            /* packet driver interrupt; 0 = search 60h-80h */
  uint8_t   rsv;
  uint32_t  dns;               /* name server (0 = the one DHCP names) */
  char      host[ NET_HOST_MAX ];   /* connect: the peer's name, looked up (DNS); "" = peer given */
  char      id[ NET_ID_MAX ];  /* connect: pairing code for Syslop's gateway; "" = none */
} net_cfg;

/* Memory for the stack (agent.cpp lays it out). */
typedef struct {
  uint8_t __far *rxring;       /* receive ring: frames back to back (netisr.asm) */
  unsigned       rxsize;       /* even; >= NET_RX_MIN */
  uint8_t __far *txf;          /* one transmit frame, NET_TXF_BYTES */
  uint8_t __far *sndring;      /* TCP send ring: replies until acknowledged */
  unsigned       sndsize;
} net_mem;

/* The ring takes any Ethernet frame: we ask peers for 536-byte segments
   (590-byte frames), but one that ignores that still gets through.  The
   minimum holds two full-size frames. */
#define NET_RX_MIN      3036u
#define NET_TXF_BYTES   600u   /* we send at most 536 bytes of TCP data */

/* Errors from net_open. */
#define NETE_NODRIVER   1      /* no packet driver found */
#define NETE_NOTETHER   2      /* the driver is not Ethernet (DIX) */
#define NETE_ACCESS     3      /* access_type refused (another program has IP/ARP?) */

/* Install-time: find the packet driver, take the IP + ARP types, read our MAC.
   The receive upcall is live from here on. */
int  net_open( const net_cfg *cfg, const net_mem *mem );
void net_close( void );                 /* give the types back (failed install) */
uint8_t net_pkt_int( void );            /* the interrupt actually used */
void net_handles( uint16_t *ip, uint16_t *arp );
void net_mac( uint8_t *mac6 );

/* DHCP state, for the installer to wait on. */
#define NETD_STATIC     0
#define NETD_WAITING    1
#define NETD_BOUND      2
int  net_dhcp_state( void );
void net_addr( uint32_t *ip, uint32_t *mask, uint32_t *gw, uint32_t *lease_s );
uint32_t net_dns_server( void );        /* the name server in use (0: none yet) */
uint32_t net_peer( void );              /* connect: the peer's address (0: host not looked up yet) */
uint16_t net_port( void );              /* listen: our port; connect: the peer's */
int      net_connected( void );         /* the TCP connection is up */
int      net_paired( void );            /* a pairing code (/ID) is set */

/* The link as it stands, kept up to date by the stack: the installer waits on
   it, and a later COMRADE /S reads the resident copy's (tsr_ctl.nstat). */
#define NETS_OFF        0
#define NETS_LISTENING  1      /* waiting for a bridge to connect */
#define NETS_CONNECTING 2      /* dialling (or waiting to redial) */
#define NETS_CONNECTED  3
#define NETP_NONE       0      /* no /ID */
#define NETP_WAITING    1      /* pairing line sent, no verdict yet */
#define NETP_ACCEPTED   2      /* still linked 5 s after it */
#define NETP_REFUSED    3      /* the gateway hung up straight away */
typedef struct net_status_s {
  uint8_t   state, pair;
  uint16_t  port;              /* listen: ours; connect: the peer's */
  uint32_t  ip, peer;          /* ours; the peer's (0: not looked up yet) */
  uint16_t  links, refusals;   /* connections made; pairings refused */
  uint16_t  rx, txerr;         /* frames received; sends the packet driver refused */
  uint16_t  dhsent, dhheard;   /* DHCP requests sent; DHCP answers heard */
  char      host[ NET_HOST_MAX ];
  char      id[ NET_ID_MAX ];
  char      msg[ 64 ];         /* the gateway's last ERROR line, if any */
} net_status;
extern net_status g_nstat;

/* Go: listen or start connecting (the installer, once it has an address).
   Until net_resident, what comes in is read for the gateway's verdict only. */
void net_start( void );
unsigned net_unacked( void );            /* bytes sent but not yet acknowledged */
void net_resident( uint8_t __far *sndring, unsigned sndsize );   /* 0: the ring stays */

/* Point the receive ring elsewhere (interrupts off; frames in it are dropped):
   the installer's final move of a ring it needed before its place was free. */
void net_move_rx( uint8_t __far *ring, unsigned size );

/* Driven under the core lock (resident.cpp core_service). */
void     net_poll( void );
int      net_rx_pending( void );        /* a received frame is waiting */
unsigned net_tx( const uint8_t __far *p, unsigned n );   /* queue reply bytes */

/* For unloading a resident copy from another COMRADE: give its packet driver
   types back through that driver's interrupt. */
void net_release_handles( uint8_t pktInt, uint16_t hIp, uint16_t hArp );

/* netisr.asm: the far pointers / segments the layout needs. */
extern "C" unsigned net_pad_seg( void );
extern "C" unsigned init_end_seg( void );    /* after INIT_TEXT (agent.cpp) */     /* NET_PAD: free once argv is parsed */
extern "C" unsigned net_end_seg( void );     /* first paragraph after NET_TEXT */
extern "C" int      net_code_ok( void );     /* NET_TEXT signature intact */

#endif
