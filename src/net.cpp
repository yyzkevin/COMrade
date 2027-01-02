/*
   net.cpp - COMRADE's own small TCP/IP stack, on a DOS packet driver.

   Just enough to carry the control protocol over one TCP connection:
     Ethernet (DIX) + ARP, IPv4 (no fragments), ICMP echo replies,
     a DHCP client (or a static address), and TCP with a single connection
     that either listens on a port or connects out to the bridge.

   The TCP stream carries exactly the bytes a serial link would: the framed,
   CRC-checked protocol rides on top unchanged.  Received data goes straight
   into the link's parse buffer (resident.cpp link_feed), so the receive window
   is that buffer's free space; replies wait in the send ring until acked.

   Compiled into NET_TEXT (see net.h), driven from the timer interrupt under
   the core lock.  No DOS calls.  Addresses are kept as raw 32-bit values in
   network byte order, exactly as they sit in a packet.
*/

#include <dos.h>
#include <string.h>
#include <conio.h>
#include "types.h"
#include "net.h"
#include "resident.h"
#include "tsr.h"

typedef uint8_t __far *FP;

typedef struct { uint16_t ax, bx, cx, dx, si, di, ds, es, flags; } PKTREGS;

extern "C" void     pkt_api( PKTREGS __far *r );
extern "C" void     pkt_set_vec( unsigned off, unsigned seg );
extern "C" void     pkt_set_ring( unsigned off, unsigned seg, unsigned size );
extern "C" uint16_t __far *pkt_ring_state( void );   /* rx_w, rx_r, rx_used */
extern "C" uint8_t __far *pkt_probe( void );          /* rx_probe, -, rx_imr:2, rx_isr:2 */
extern "C" void __far *pkt_recv_ptr( void );

/* ------------------------------------------------------------ constants */

#define ET_IP      0x0800u
#define ET_ARP     0x0806u
#define BCAST      0xFFFFFFFFUL

#define F_FIN  0x01
#define F_SYN  0x02
#define F_RST  0x04
#define F_PSH  0x08
#define F_ACK  0x10

#define MSS_OURS     536u          /* frames within NET_TXF_BYTES, and small in the ring */
#define RX_FILLING   0x8000u       /* ring header flags: see netisr.asm */
#define RX_WRAP      0xFFFFu
#define RX_NONE      0xFFFFu
#define TICKS_S      18u           /* ~1 s of BIOS timer ticks */
#define RTO_INIT     18u
#define RTO_MAX      ( 16u * TICKS_S )
#define MAX_RETRY    8             /* data retransmits before giving up */
#define MAX_SYN      5
#define KA_IDLE      ( 30u * TICKS_S )   /* keepalive after 30 s quiet */
#define KA_EVERY     ( 10u * TICKS_S )
#define KA_MAX       4
#define BACKOFF_MAX  ( 30u * TICKS_S )

enum { T_CLOSED, T_LISTEN, T_SYN_SENT, T_SYN_RCVD, T_ESTAB, T_CLOSE_WAIT, T_LAST_ACK };
enum { D_STATIC, D_SELECT, D_REQUEST, D_BOUND, D_RENEW };

/* ------------------------------------------------------------ state */

static net_cfg  cfg;
net_status      g_nstat;
static net_mem  mem;
static uint8_t  pktInt;
static uint16_t hIp, hArp;
static uint8_t  mac[ 6 ];
static uint32_t my_ip, my_mask, my_gw;
static uint16_t ip_id;
static uint16_t __far *rxs;                /* rx_w, rx_r, rx_used (netisr.asm) */
static uint8_t  started;
static const uint8_t type_ip[ 2 ]  = { 0x08, 0x00 };
static const uint8_t type_arp[ 2 ] = { 0x08, 0x06 };

#define ARP_N 4
static struct { uint32_t ip; uint8_t mac[ 6 ]; uint8_t ok, rsv; } arpc[ ARP_N ];
static uint8_t  arp_rr;
static uint32_t arp_last_ip, arp_last_t;

static uint8_t  dh_state;
static uint32_t dh_xid, dh_server, dh_offer, dh_lease;
static uint32_t dh_next, dh_t1, dh_exp;
static uint8_t  dh_tries;

static uint32_t dh_dns;                    /* name server from DHCP (option 6) */
static uint16_t dns_qid;
static uint32_t dns_next;
#define DNS_LPORT 1053u

static uint32_t t_estab_at;                /* connect: when it came up (0: not up) */
static uint8_t  t_state, t_finsent, t_ack_owed, t_retries, t_ka;
static uint16_t t_lport, t_rport, t_wnd, t_mss, t_rto, t_backoff;
static uint32_t t_rip;
static uint32_t t_iss, t_una, t_rcv;
static unsigned t_ro, t_rlen, t_sent;      /* send ring: offset of t_una, bytes, sent */
static uint32_t t_rto_at, t_last_rx, t_ka_at, t_retry_at;

/* ------------------------------------------------------------ helpers */

/* Interrupts off, and back to how they were (callers may already have them off). */
static unsigned flags_cli( void );
#pragma aux flags_cli = "pushf" "pop ax" "cli" value [ax];
static void flags_set( unsigned f );
#pragma aux flags_set = "push ax" "popf" parm [ax];

static uint16_t g16( const uint8_t __far *p ) { return (uint16_t)( ( (uint16_t)p[0] << 8 ) | p[1] ); }
static void     p16( FP p, uint16_t v ) { p[0] = (uint8_t)( v >> 8 ); p[1] = (uint8_t)v; }
static uint32_t g32( const uint8_t __far *p ) { return ( (uint32_t)g16( p ) << 16 ) | g16( p + 2 ); }
static void     p32( FP p, uint32_t v ) { p16( p, (uint16_t)( v >> 16 ) ); p16( p + 2, (uint16_t)v ); }
static uint32_t graw( const uint8_t __far *p ) { return *(const uint32_t __far *)p; }
static void     praw( FP p, uint32_t v ) { *(uint32_t __far *)p = v; }

static uint32_t now_ticks( void ) { return core_ticks( ); }
static int      due( uint32_t now, uint32_t t ) { return (int32_t)( now - t ) >= 0; }

static uint32_t csum_add( uint32_t s, const uint8_t __far *p, unsigned n )
{
  while ( n > 1 ) { s += g16( p ); p += 2; n -= 2; }
  if ( n ) s += (uint16_t)( (uint16_t)p[0] << 8 );
  return s;
}

static uint16_t csum_fin( uint32_t s )
{
  while ( s >> 16 ) s = ( s & 0xFFFFUL ) + ( s >> 16 );
  return (uint16_t)~(uint16_t)s;
}

static int on_link( uint32_t ip )
{
  return !my_gw || ( ( ip ^ my_ip ) & my_mask ) == 0;
}

/* ------------------------------------------------------------ Ethernet */

static int eth_send( unsigned len )
{
  PKTREGS r;
  if ( len < 60 ) { _fmemset( mem.txf + len, 0, 60 - len ); len = 60; }
  r.ax = 0x0400; r.bx = 0; r.dx = 0; r.di = 0;
  r.ds = FP_SEG( mem.txf ); r.si = FP_OFF( mem.txf ); r.es = r.ds;
  r.cx = len;
  pkt_api( &r );
  return !( r.flags & 1 );
}

static void eth_hdr( const uint8_t __far *dst, uint16_t type )
{
  _fmemcpy( mem.txf, dst, 6 );
  _fmemcpy( mem.txf + 6, mac, 6 );
  p16( mem.txf + 12, type );
}

/* ------------------------------------------------------------ ARP */

static const uint8_t mac_bcast[ 6 ] = { 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF };

static void arp_learn( uint32_t ip, const uint8_t __far *m )
{
  unsigned i;
  if ( !ip || ip == BCAST ) return;
  for ( i = 0; i < ARP_N; i++ )
    if ( arpc[i].ok && arpc[i].ip == ip ) { _fmemcpy( arpc[i].mac, m, 6 ); return; }
  i = arp_rr; arp_rr = (uint8_t)( ( arp_rr + 1 ) % ARP_N );
  arpc[i].ip = ip; _fmemcpy( arpc[i].mac, m, 6 ); arpc[i].ok = 1;
}

static const uint8_t *arp_find( uint32_t ip )
{
  unsigned i;
  for ( i = 0; i < ARP_N; i++ ) if ( arpc[i].ok && arpc[i].ip == ip ) return arpc[i].mac;
  return 0;
}

static void arp_send( uint16_t op, const uint8_t __far *tha, uint32_t tpa )
{
  FP a = mem.txf + 14;
  eth_hdr( op == 1 ? mac_bcast : tha, ET_ARP );
  p16( a, 1 ); p16( a + 2, ET_IP ); a[4] = 6; a[5] = 4; p16( a + 6, op );
  _fmemcpy( a + 8, mac, 6 ); praw( a + 14, my_ip );
  if ( op == 1 ) _fmemset( a + 18, 0, 6 ); else _fmemcpy( a + 18, tha, 6 );
  praw( a + 24, tpa );
  eth_send( 42 );
}

static void arp_request( uint32_t ip )
{
  uint32_t now = now_ticks( );
  if ( ip == arp_last_ip && !due( now, arp_last_t + 9 ) ) return;   /* <= 2/s */
  arp_last_ip = ip; arp_last_t = now;
  arp_send( 1, mac_bcast, ip );
}

static void arp_in( const uint8_t __far *f, unsigned len )
{
  const uint8_t __far *a = f + 14;
  uint32_t spa, tpa;
  if ( len < 42 || g16( a ) != 1 || g16( a + 2 ) != ET_IP || a[4] != 6 || a[5] != 4 ) return;
  spa = graw( a + 14 ); tpa = graw( a + 24 );
  if ( my_ip && tpa == my_ip ) {
    arp_learn( spa, a + 8 );
    if ( g16( a + 6 ) == 1 ) arp_send( 2, a + 8, spa );
  } else if ( arp_find( spa ) ) arp_learn( spa, a + 8 );          /* refresh */
  else if ( g16( a + 6 ) == 2 && spa == arp_last_ip && !_fmemcmp( a + 18, mac, 6 ) )
    arp_learn( spa, a + 8 );     /* the answer we asked for, sent to our MAC: take it even if its target
                                    IP is wrong (a Wi-Fi bridge's ARP was seen with it byte-swapped) */
}

/* ------------------------------------------------------------ IPv4 */

/* The L4 payload is already at txf+34.  Returns 0 if not sent (no MAC yet:
   an ARP request went out instead, and the caller's retry will find it). */
static int ip_send( uint32_t dst, uint8_t proto, unsigned l4len )
{
  FP ip = mem.txf + 14;
  const uint8_t *m;
  ip[0] = 0x45; ip[1] = 0; p16( ip + 2, (uint16_t)( 20 + l4len ) );
  p16( ip + 4, ip_id++ ); p16( ip + 6, 0x4000 );        /* don't fragment */
  ip[8] = 64; ip[9] = proto; ip[10] = 0; ip[11] = 0;
  praw( ip + 12, my_ip ); praw( ip + 16, dst );
  p16( ip + 10, csum_fin( csum_add( 0, ip, 20 ) ) );
  if ( dst == BCAST ) m = mac_bcast;
  else {
    uint32_t hop = on_link( dst ) ? dst : my_gw;
    m = arp_find( hop );
    if ( !m ) { arp_request( hop ); return 0; }
  }
  eth_hdr( m, ET_IP );
  return eth_send( 34 + l4len );
}

static void icmp_in( uint32_t src, const uint8_t __far *p, unsigned n )
{
  FP o = mem.txf + 34;
  if ( n < 8 || p[0] != 8 || n > NET_TXF_BYTES - 34 ) return;   /* echo request */
  _fmemcpy( o, p, n );
  o[0] = 0; o[2] = 0; o[3] = 0;                                 /* echo reply */
  p16( o + 2, csum_fin( csum_add( 0, o, n ) ) );
  ip_send( src, 1, n );
}

/* ------------------------------------------------------------ DHCP */

#define DHCPDISCOVER 1
#define DHCPOFFER    2
#define DHCPREQUEST  3
#define DHCPACK      5
#define DHCPNAK      6

static void dhcp_send( uint8_t type )
{
  FP u = mem.txf + 34, b = u + 8, o;
  _fmemset( b, 0, 300 );
  b[0] = 1; b[1] = 1; b[2] = 6;
  praw( b + 4, dh_xid );
  p16( b + 10, 0x8000 );                          /* reply by broadcast: no IP yet */
  if ( dh_state == D_RENEW ) praw( b + 12, my_ip );   /* ciaddr */
  _fmemcpy( b + 28, mac, 6 );
  b[236] = 99; b[237] = 130; b[238] = 83; b[239] = 99;   /* magic cookie */
  o = b + 240;
  *o++ = 53; *o++ = 1; *o++ = type;
  *o++ = 57; *o++ = 2; *o++ = 0x02; *o++ = 0x40;          /* max message 576 */
  if ( type == DHCPREQUEST && dh_state == D_REQUEST ) {
    *o++ = 50; *o++ = 4; praw( o, dh_offer );  o += 4;
    *o++ = 54; *o++ = 4; praw( o, dh_server ); o += 4;
  }
  *o++ = 55; *o++ = 6; *o++ = 1; *o++ = 3; *o++ = 6; *o++ = 51; *o++ = 54; *o++ = 58;
  *o = 255;
  p16( u, 68 ); p16( u + 2, 67 ); p16( u + 4, 8 + 300 ); p16( u + 6, 0 );
  ip_send( BCAST, 17, 8 + 300 );
}

static void dhcp_restart( uint32_t now )
{
  dh_state = D_SELECT;
  dh_tries = 0;
  dh_xid  ^= now * 2654435761UL;
  dh_next  = now;
}

static void dhcp_in( const uint8_t __far *b, unsigned n )
{
  const uint8_t __far *o, *end;
  uint8_t  type = 0;
  uint32_t server = 0, mask = 0, router = 0, lease = 0, t1 = 0, now;

  if ( n < 240 || b[0] != 2 || graw( b + 4 ) != dh_xid || _fmemcmp( b + 28, mac, 6 ) ) return;
  if ( b[236] != 99 || b[237] != 130 || b[238] != 83 || b[239] != 99 ) return;
  o = b + 240; end = b + n;
  while ( o < end && *o != 255 ) {
    uint8_t k, l;
    if ( *o == 0 ) { o++; continue; }
    if ( o + 2 > end ) break;
    k = o[0]; l = o[1];
    if ( o + 2 + l > end ) break;
    if ( k == 53 && l >= 1 ) type = o[2];
    else if ( k == 54 && l >= 4 ) server = graw( o + 2 );
    else if ( k == 1  && l >= 4 ) mask   = graw( o + 2 );
    else if ( k == 3  && l >= 4 ) router = graw( o + 2 );
    else if ( k == 6  && l >= 4 && dh_state != D_BOUND && dh_state != D_RENEW ) dh_dns = graw( o + 2 );
    else if ( k == 51 && l >= 4 ) lease  = g32( o + 2 );
    else if ( k == 58 && l >= 4 ) t1     = g32( o + 2 );
    o += 2 + l;
  }
  now = now_ticks( );
  if ( dh_state == D_SELECT && type == DHCPOFFER ) {
    dh_offer  = graw( b + 16 );                   /* yiaddr */
    dh_server = server;
    dh_state  = D_REQUEST;
    dh_tries  = 0;
    dhcp_send( DHCPREQUEST );
    dh_next   = now + 4u * TICKS_S;
  }
  else if ( ( dh_state == D_REQUEST || dh_state == D_RENEW ) && type == DHCPACK ) {
    my_ip   = graw( b + 16 );
    my_mask = mask ? mask : 0x00FFFFFFUL;         /* 255.255.255.0 */
    my_gw   = router;
    if ( !lease || lease > 604800UL ) lease = 604800UL;    /* cap at 7 days */
    if ( !t1 || t1 >= lease ) t1 = lease / 2;
    dh_lease = lease;
    dh_t1    = now + t1 * 182UL / 10UL;
    dh_exp   = now + lease * 182UL / 10UL;
    dh_state = D_BOUND;
  }
  else if ( type == DHCPNAK && dh_state != D_BOUND ) {
    my_ip = 0;
    dhcp_restart( now );
  }
}

static void dhcp_tick( uint32_t now )
{
  switch ( dh_state ) {
    case D_SELECT:
      if ( due( now, dh_next ) ) {
        dhcp_send( DHCPDISCOVER );
        dh_next = now + ( dh_tries < 3 ? 2u : 8u ) * TICKS_S;
        if ( dh_tries < 255 ) dh_tries++;
      }
      break;
    case D_REQUEST:
      if ( due( now, dh_next ) ) {
        if ( ++dh_tries > 3 ) dhcp_restart( now );
        else { dhcp_send( DHCPREQUEST ); dh_next = now + 4u * TICKS_S; }
      }
      break;
    case D_BOUND:
      if ( due( now, dh_t1 ) ) { dh_state = D_RENEW; dh_next = now; }
      break;
    case D_RENEW:                                 /* rebinding-style, by broadcast */
      if ( due( now, dh_exp ) ) dhcp_restart( now );   /* keep the address meanwhile */
      else if ( due( now, dh_next ) ) {
        dhcp_send( DHCPREQUEST );
        dh_next = now + 60u * TICKS_S;
      }
      break;
  }
}

/* ------------------------------------------------------------ DNS */

/* /connect HOST:PORT: one A query for the host, resent every 2 s until it is
   answered (before and after going resident).  The address found is kept for
   redials. */
static uint32_t dns_server( void ) { return cfg.dns ? cfg.dns : dh_dns; }

static void dns_send( void )
{
  FP u = mem.txf + 34, d = u + 8, o = d + 12;
  const char *h = cfg.host;
  unsigned n;
  p16( d, dns_qid ); p16( d + 2, 0x0100 );      /* recursion desired */
  p16( d + 4, 1 ); p16( d + 6, 0 ); p16( d + 8, 0 ); p16( d + 10, 0 );
  while ( *h ) {                                /* labels: "syslop.ai" -> 6 syslop 2 ai 0 */
    FP len = o++;
    n = 0;
    while ( *h && *h != '.' ) { *o++ = (uint8_t)*h++; n++; }
    *len = (uint8_t)n;
    if ( *h ) h++;
  }
  *o++ = 0;
  p16( o, 1 ); p16( o + 2, 1 ); o += 4;         /* type A, class IN */
  n = (unsigned)( o - u );
  p16( u, DNS_LPORT ); p16( u + 2, 53 ); p16( u + 4, (uint16_t)n ); p16( u + 6, 0 );
  ip_send( dns_server( ), 17, n );
}

/* Past a name (labels or a compression pointer). */
static const uint8_t __far *dns_skip( const uint8_t __far *o, const uint8_t __far *end )
{
  while ( o < end ) {
    if ( *o == 0 ) return o + 1;
    if ( ( *o & 0xC0 ) == 0xC0 ) return o + 2;
    o += 1 + *o;
  }
  return end;
}

static void dns_in( const uint8_t __far *d, unsigned n )
{
  const uint8_t __far *o, *end = d + n;
  unsigned an;
  if ( cfg.peer || !cfg.host[0] || n < 12 || g16( d ) != dns_qid ) return;
  if ( !( d[2] & 0x80 ) || ( d[3] & 0x0F ) || g16( d + 4 ) != 1 ) return;   /* a good answer to our one question */
  an = g16( d + 6 );
  o = dns_skip( d + 12, end ) + 4;
  while ( an-- && o + 10 <= end ) {
    unsigned rl;
    o = dns_skip( o, end );
    if ( o + 10 > end ) break;
    rl = g16( o + 8 );
    if ( g16( o ) == 1 && g16( o + 2 ) == 1 && rl == 4 && o + 14 <= end ) { cfg.peer = graw( o + 10 ); return; }
    o += 10 + rl;                               /* a CNAME first, say: next record */
  }
}

static void dns_tick( uint32_t now )
{
  if ( cfg.peer || !cfg.host[0] || !my_ip || !dns_server( ) || !due( now, dns_next ) ) return;
  dns_qid++;
  dns_send( );
  dns_next = now + 2u * TICKS_S;
}

/* ------------------------------------------------------------ UDP */

static void udp_in( const uint8_t __far *p, unsigned n )
{
  unsigned ul;
  if ( n < 8 ) return;
  ul = g16( p + 4 );
  if ( ul < 8 || ul > n ) return;
  if ( g16( p + 2 ) == 68 && dh_state != D_STATIC ) dhcp_in( p + 8, ul - 8 );
  else if ( g16( p + 2 ) == DNS_LPORT && g16( p ) == 53 ) dns_in( p + 8, ul - 8 );
}

/* ------------------------------------------------------------ TCP */

static uint32_t t_nxt( void ) { return t_una + t_sent + ( t_finsent ? 1 : 0 ); }

/* Build and send one TCP segment.  dlen bytes of data come from the send ring
   at offset roff (wrapping). */
static void tcp_out( uint32_t rip, uint16_t lport, uint16_t rport, uint32_t seq,
                     uint32_t ack, uint8_t flags, unsigned roff, unsigned dlen )
{
  FP t = mem.txf + 34;
  unsigned hl = ( flags & F_SYN ) ? 24 : 20, i;
  uint8_t ph[ 12 ];
  uint32_t s;
  unsigned room = link_room( LINK_NET );

  /* Never offer more than the receive ring holds as frames of our MSS with
     two to spare: a peer that sends a whole large request at once (a
     FILE_WRITE of several kilobytes) would lose the ring's overflow and wait
     out a retransmission. */
  if ( room > mem.rxsize - 1200u ) room = mem.rxsize - 1200u;

  p16( t, lport ); p16( t + 2, rport );
  p32( t + 4, seq ); p32( t + 8, ( flags & F_ACK ) ? ack : 0 );
  t[12] = (uint8_t)( ( hl / 4 ) << 4 ); t[13] = flags;
  p16( t + 14, (uint16_t)room );
  t[16] = 0; t[17] = 0; t[18] = 0; t[19] = 0;
  if ( flags & F_SYN ) { t[20] = 2; t[21] = 4; p16( t + 22, MSS_OURS ); }
  for ( i = 0; i < dlen; i++ ) {
    unsigned k = roff + i;
    if ( k >= mem.sndsize ) k -= mem.sndsize;
    t[ hl + i ] = mem.sndring[ k ];
  }
  praw( ph, my_ip ); praw( ph + 4, rip ); ph[8] = 0; ph[9] = 6;
  p16( ph + 10, (uint16_t)( hl + dlen ) );
  s = csum_add( 0, ph, 12 );
  s = csum_add( s, t, hl + dlen );
  p16( t + 16, csum_fin( s ) );
  ip_send( rip, 6, hl + dlen );
}

static void tcp_seg( uint8_t flags, uint32_t seq, unsigned roff, unsigned dlen )
{
  tcp_out( t_rip, t_lport, t_rport, seq, t_rcv, flags, roff, dlen );
}

static void tcp_reset_stream( void )
{
  t_ro = 0; t_rlen = 0; t_sent = 0; t_finsent = 0; t_ack_owed = 0;
  t_retries = 0; t_rto = RTO_INIT; t_rto_at = 0; t_ka = 0;
  link_reset( LINK_NET );
}

/* The connection is gone: listen again, or reconnect after a backoff. */
static void tcp_closed( uint32_t now )
{
  tcp_reset_stream( );
  if ( cfg.peer || cfg.host[0] ) {
    t_state    = T_CLOSED;
    t_retry_at = now + t_backoff;
    t_backoff  = (uint16_t)( t_backoff * 2u > BACKOFF_MAX ? BACKOFF_MAX : t_backoff * 2u );
    /* Closed right after the pairing line: the gateway refused the code
       (wrong or expired).  Don't hammer it: a minute before trying again. */
    if ( cfg.id[0] && t_estab_at && now - t_estab_at < 10u * TICKS_S ) {
      t_retry_at = now + 60u * TICKS_S;
      if ( g_nstat.pair == NETP_WAITING ) { g_nstat.pair = NETP_REFUSED; g_nstat.refusals++; }
    }
    t_estab_at = 0;
  } else {
    t_state = T_LISTEN;
  }
}

static void tcp_abort( uint32_t now )
{
  if ( t_state >= T_SYN_RCVD ) tcp_seg( F_RST | F_ACK, t_nxt( ), 0, 0 );
  tcp_closed( now );
}

static uint16_t peer_mss( const uint8_t __far *t, unsigned hl )
{
  unsigned i = 20;
  while ( i + 1 < hl ) {
    uint8_t k = t[i];
    if ( k == 0 ) break;
    if ( k == 1 ) { i++; continue; }
    if ( t[ i + 1 ] < 2 ) break;
    if ( k == 2 && t[ i + 1 ] == 4 && i + 4 <= hl ) {
      uint16_t m = g16( t + i + 2 );
      return m < MSS_OURS ? ( m < 64 ? 64 : m ) : MSS_OURS;
    }
    i += t[ i + 1 ];
  }
  return MSS_OURS;
}

static void tcp_connect( uint32_t now )
{
  if ( !my_ip ) { t_retry_at = now + TICKS_S; return; }    /* no address yet */
  tcp_reset_stream( );
  t_rip   = cfg.peer;
  t_rport = cfg.port;
  t_lport = (uint16_t)( 49152u + ( (uint16_t)now & 0x3FFFu ) );
  t_iss   = now * 64013UL + graw( mac + 2 );
  t_una   = t_iss;
  t_rcv   = 0;
  t_mss   = MSS_OURS;
  t_wnd   = 0;
  t_state = T_SYN_SENT;
  tcp_seg( F_SYN, t_iss, 0, 0 );
  t_rto_at = now + t_rto;
}

static void tcp_accept( uint32_t src, uint16_t sport, uint32_t seq, uint16_t win,
                        const uint8_t __far *t, unsigned hl, uint32_t now )
{
  tcp_reset_stream( );
  t_rip   = src;
  t_rport = sport;
  t_rcv   = seq + 1;
  t_iss   = now * 64013UL + seq;
  t_una   = t_iss;
  t_wnd   = win;
  t_mss   = peer_mss( t, hl );
  t_state = T_SYN_RCVD;
  t_last_rx = now;
  tcp_seg( F_SYN | F_ACK, t_iss, 0, 0 );
  t_rto_at = now + t_rto;
}

static void tcp_in( uint32_t src, const uint8_t __far *t, unsigned tl )
{
  uint8_t  ph[ 12 ], flags;
  uint16_t sport, dport, win;
  uint32_t seq, ack, now;
  unsigned hl, dlen;
  const uint8_t __far *data;

  if ( tl < 20 ) return;
  praw( ph, src ); praw( ph + 4, my_ip ); ph[8] = 0; ph[9] = 6; p16( ph + 10, (uint16_t)tl );
  if ( csum_fin( csum_add( csum_add( 0, ph, 12 ), t, tl ) ) != 0 ) return;

  sport = g16( t ); dport = g16( t + 2 );
  seq = g32( t + 4 ); ack = g32( t + 8 );
  hl = ( t[12] >> 4 ) * 4u; flags = t[13]; win = g16( t + 14 );
  if ( hl < 20 || hl > tl ) return;
  data = t + hl; dlen = tl - hl;
  now = now_ticks( );

  if ( !started || dport != t_lport ||
       !( t_state >= T_SYN_SENT && src == t_rip && sport == t_rport ) ) {
    /* Not our connection.  In listen mode a SYN to our port takes over: the
       bridge reconnecting after a dead link must not be locked out by the
       old, half-open one. */
    if ( started && !cfg.peer && dport == t_lport &&
         ( flags & ( F_SYN | F_ACK | F_RST ) ) == F_SYN ) {
      if ( t_state >= T_SYN_RCVD ) tcp_seg( F_RST | F_ACK, t_nxt( ), 0, 0 );
      tcp_accept( src, sport, seq, win, t, hl, now );
      return;
    }
    if ( !( flags & F_RST ) ) {                   /* refuse it */
      if ( flags & F_ACK ) tcp_out( src, dport, sport, ack, 0, F_RST, 0, 0 );
      else tcp_out( src, dport, sport, 0,
                    seq + dlen + ( ( flags & F_SYN ) ? 1 : 0 ) + ( ( flags & F_FIN ) ? 1 : 0 ),
                    F_RST | F_ACK, 0, 0 );
    }
    return;
  }

  t_last_rx = now;
  t_ka = 0;

  if ( flags & F_RST ) {
    if ( t_state == T_SYN_SENT ? ( ( flags & F_ACK ) && ack == t_iss + 1 ) : seq == t_rcv )
      tcp_closed( now );
    return;
  }

  if ( t_state == T_SYN_SENT ) {
    if ( ( flags & ( F_SYN | F_ACK ) ) == ( F_SYN | F_ACK ) && ack == t_iss + 1 ) {
      t_rcv = seq + 1; t_una = ack; t_wnd = win; t_mss = peer_mss( t, hl );
      t_state = T_ESTAB; t_rto_at = 0; t_retries = 0; t_rto = RTO_INIT;
      t_backoff = TICKS_S;
      t_ack_owed = 1;
      t_estab_at = now ? now : 1;
      g_nstat.links++;
      if ( cfg.id[0] ) {
        g_nstat.pair = NETP_WAITING;                         /* Syslop's gateway: who we are, before anything else */
        static const char a[] = "SYSLOP ", b[] = " LINK comrade\r\n";
        unsigned k = 0;
        while ( cfg.id[ k ] ) k++;
        net_tx( (const uint8_t __far *)a, sizeof( a ) - 1 );
        net_tx( (const uint8_t __far *)cfg.id, k );
        net_tx( (const uint8_t __far *)b, sizeof( b ) - 1 );
      }
    } else if ( flags & F_ACK ) tcp_out( src, dport, sport, ack, 0, F_RST, 0, 0 );
    return;
  }

  if ( t_state == T_SYN_RCVD ) {
    if ( flags & F_SYN ) { tcp_seg( F_SYN | F_ACK, t_iss, 0, 0 ); return; }   /* lost SYN-ACK */
    if ( !( flags & F_ACK ) ) return;
    if ( ack != t_iss + 1 ) { tcp_out( src, dport, sport, ack, 0, F_RST, 0, 0 ); return; }
    t_una = ack; t_wnd = win; t_state = T_ESTAB;
    t_rto_at = 0; t_retries = 0; t_rto = RTO_INIT;
  }

  if ( flags & F_SYN ) { t_ack_owed = 1; return; }
  if ( !( flags & F_ACK ) ) return;

  /* ACK: release what the peer has */
  if ( (int32_t)( ack - t_una ) > 0 && (int32_t)( ack - t_nxt( ) ) <= 0 ) {
    unsigned d = (unsigned)( ack - t_una );
    int finacked = t_finsent && ack == t_nxt( );
    if ( finacked ) d--;
    t_ro += d; if ( t_ro >= mem.sndsize ) t_ro -= mem.sndsize;
    t_rlen -= d; t_sent -= d; t_una += d;
    t_retries = 0; t_rto = RTO_INIT;
    t_rto_at = ( t_sent || ( t_finsent && !finacked ) ) ? now + t_rto : 0;
    if ( finacked && t_state == T_LAST_ACK ) { tcp_closed( now ); return; }
  }
  t_wnd = win;

  /* Data (in order only: anything else is dropped and re-acked) */
  if ( dlen || ( flags & F_FIN ) ) {
    if ( seq == t_rcv && t_state == T_ESTAB ) {
      unsigned room = link_room( LINK_NET );
      unsigned take = dlen < room ? dlen : room;
      if ( take && g_nstat.pair == NETP_WAITING && data[0] == 'E' ) {   /* "ERROR: ..." from the gateway */
        unsigned k = 0;
        while ( k < take && k < sizeof( g_nstat.msg ) - 1 && data[k] >= ' ' ) { g_nstat.msg[k] = data[k]; k++; }
        g_nstat.msg[k] = 0;
        if ( k >= 5 && !_fmemcmp( g_nstat.msg, "ERROR", 5 ) ) { g_nstat.pair = NETP_REFUSED; g_nstat.refusals++; }
      }
      if ( take ) { t_rcv += take; link_feed( LINK_NET, data, take ); }
      if ( take == dlen && ( flags & F_FIN ) ) { t_rcv++; t_state = T_CLOSE_WAIT; }
    }
    t_ack_owed = 1;
  }
}

static void tcp_output( uint32_t now )
{
  if ( t_state == T_ESTAB || t_state == T_CLOSE_WAIT ) {
    for ( ;; ) {
      unsigned unsent = t_rlen - t_sent, n;
      if ( !unsent || t_sent >= t_wnd ) break;
      n = unsent;
      if ( n > t_mss ) n = t_mss;
      if ( n > t_wnd - t_sent ) n = t_wnd - t_sent;
      tcp_seg( F_ACK | F_PSH, t_una + t_sent, ( t_ro + t_sent ) % mem.sndsize, n );
      t_sent += n;
      t_ack_owed = 0;
      if ( !t_rto_at ) t_rto_at = now + t_rto;
    }
    if ( t_rlen > t_sent && !t_sent && !t_wnd && !t_rto_at )
      t_rto_at = now + t_rto;                     /* zero window: probe later */
    if ( t_state == T_CLOSE_WAIT && t_sent == t_rlen && !t_finsent ) {
      tcp_seg( F_FIN | F_ACK, t_una + t_sent, 0, 0 );
      t_finsent = 1; t_state = T_LAST_ACK; t_ack_owed = 0;
      if ( !t_rto_at ) t_rto_at = now + t_rto;
    }
  }
  if ( t_ack_owed && t_state >= T_ESTAB ) {
    tcp_seg( F_ACK, t_nxt( ), 0, 0 );
    t_ack_owed = 0;
  }
}

static void tcp_tick( uint32_t now )
{
  if ( t_state == T_CLOSED ) {
    if ( cfg.peer && due( now, t_retry_at ) ) tcp_connect( now );
    return;
  }
  if ( t_state == T_LISTEN ) return;

  if ( t_rto_at && due( now, t_rto_at ) ) {
    t_retries++;
    if ( t_retries > ( t_state <= T_SYN_RCVD ? MAX_SYN : MAX_RETRY ) ) { tcp_abort( now ); return; }
    t_rto = (uint16_t)( t_rto * 2u > RTO_MAX ? RTO_MAX : t_rto * 2u );
    t_rto_at = now + t_rto;
    if ( t_state == T_SYN_SENT ) tcp_seg( F_SYN, t_iss, 0, 0 );
    else if ( t_state == T_SYN_RCVD ) tcp_seg( F_SYN | F_ACK, t_iss, 0, 0 );
    else if ( !t_wnd && !t_sent && t_rlen ) {      /* window probe: one byte */
      tcp_seg( F_ACK, t_una, t_ro, 1 );
      t_sent = 1;
    } else {                                       /* go back: resend from t_una */
      t_sent = 0;
      if ( t_finsent ) { t_finsent = 0; t_state = T_CLOSE_WAIT; }
      if ( !t_rlen ) t_rto_at = 0;
      tcp_output( now );
      if ( !t_rto_at && ( t_sent || t_finsent ) ) t_rto_at = now + t_rto;
    }
    return;
  }

  /* Keepalive: notice a peer that vanished without a word. */
  if ( t_state == T_ESTAB && !t_rlen && due( now, t_last_rx + KA_IDLE ) ) {
    if ( !t_ka || due( now, t_ka_at ) ) {
      if ( t_ka >= KA_MAX ) { tcp_abort( now ); return; }
      tcp_seg( F_ACK, t_una - 1, 0, 0 );
      t_ka++;
      t_ka_at = now + KA_EVERY;
    }
  }
}

/* ------------------------------------------------------------ input */

static void ip_in( const uint8_t __far *f, unsigned len )
{
  const uint8_t __far *ip = f + 14;
  unsigned hl, tot;
  uint32_t src, dst;
  int forme, bcast;

  if ( len < 34 || ( ip[0] & 0xF0 ) != 0x40 ) return;
  hl = ( ip[0] & 15 ) * 4u;
  tot = g16( ip + 2 );
  if ( hl < 20 || tot < hl || 14u + tot > len ) return;
  if ( csum_fin( csum_add( 0, ip, hl ) ) != 0 ) return;
  if ( g16( ip + 6 ) & 0x3FFF ) return;           /* a fragment: not for us */
  src = graw( ip + 12 ); dst = graw( ip + 16 );
  forme = my_ip && dst == my_ip;
  bcast = dst == BCAST || ( my_ip && dst == ( my_ip | ~my_mask ) );
  if ( !forme && !bcast && my_ip ) return;

  if ( forme && src ) {                           /* learn who to send replies to */
    if ( on_link( src ) ) arp_learn( src, f + 6 );
    else arp_learn( my_gw, f + 6 );
  }
  switch ( ip[9] ) {
    case 1:  if ( forme ) icmp_in( src, ip + hl, tot - hl ); break;
    case 6:  if ( forme ) tcp_in( src, ip + hl, tot - hl );  break;
    case 17: udp_in( ip + hl, tot - hl );                    break;
  }
}

/* ------------------------------------------------------------ API */

/* The oldest complete frame in the receive ring: its length, and in *off
   where its header is; RX_NONE if there is none yet.  Steps over the wrap
   marker.  The upcall shares rx_r/rx_used, so they change with interrupts off. */
static unsigned rx_peek( unsigned *off )
{
  unsigned h, f = flags_cli( );
  for ( ;; ) {
    if ( !rxs[2] ) { h = RX_NONE; break; }
    h = *(uint16_t __far *)( mem.rxring + rxs[1] );
    if ( h == RX_WRAP ) { rxs[2] -= mem.rxsize - rxs[1]; rxs[1] = 0; continue; }
    if ( h & RX_FILLING ) h = RX_NONE;           /* the driver is still on it */
    break;
  }
  *off = rxs[1];
  flags_set( f );
  return h;
}

static void rx_free( unsigned off, unsigned len )
{
  unsigned need = ( len + 3u ) & ~1u, f = flags_cli( );
  off += need;
  if ( off >= mem.rxsize ) off = 0;
  rxs[1] = off;
  rxs[2] -= need;
  flags_set( f );
}

int net_rx_pending( void )
{
  unsigned off;
  return rxs && rx_peek( &off ) != RX_NONE;
}

/* Which interrupt line is the card on?  Few packet drivers say (net_irq_vec),
   but a frame's arrival shows it (netisr.asm, rcv_look): the one line in
   service then, or the one line masked then and not now.  With it the core is
   run behind the card's own interrupt, and a request is answered when it
   comes instead of at the next timer tick.  Unclear (two lines, none): the
   next frame is looked at.  Not while Windows runs: a vector written inside
   one virtual machine is that machine's alone. */
static uint8_t __far *nicp;

static void nic_find( void )
{
  uint16_t imr, isr, d;
  uint8_t irq = 0;
  if ( win_blk.mode ) return;
  imr = *(uint16_t __far *)( nicp + 2 );
  isr = *(uint16_t __far *)( nicp + 4 ) & 0xFFFBu;          /* without the cascade */
  if ( isr && !( isr & 3 ) ) d = isr;
  else d = imr & ~( (uint16_t)inp( 0x21 ) | ( (uint16_t)inp( 0xA1 ) << 8 ) ) & 0xFFF8u;
  if ( !d || ( d & ( d - 1 ) ) ) { *nicp = 1; return; }
  while ( !( d & 1 ) ) { d >>= 1; irq++; }
  *nicp = 0;
  core_nic_hook( ( irq < 8 ) ? ( 0x08 + irq ) : ( 0x70 + irq - 8 ) );
}

void net_irq_known( void ) { *nicp = 0; }

void net_poll( void )
{
  uint32_t now;
  unsigned off, len;
  while ( ( len = rx_peek( &off ) ) != RX_NONE ) {
    FP f = mem.rxring + off + 2;
    if ( len >= 14 ) {
      uint16_t et = g16( f + 12 );
      if ( et == ET_IP ) ip_in( f, len );
      else if ( et == ET_ARP ) arp_in( f, len );
    }
    rx_free( off, len );
  }
  if ( *nicp == 2 ) nic_find( );
  now = now_ticks( );
  if ( dh_state != D_STATIC ) dhcp_tick( now );
  dns_tick( now );
  if ( started ) { tcp_tick( now ); tcp_output( now ); }
  g_nstat.ip   = my_ip;
  g_nstat.peer = cfg.peer;
  g_nstat.state = !started ? NETS_OFF : ( t_state == T_ESTAB || t_state == T_CLOSE_WAIT ) ? NETS_CONNECTED
                : ( cfg.peer || cfg.host[0] ) ? NETS_CONNECTING : NETS_LISTENING;
  if ( g_nstat.pair == NETP_WAITING && g_nstat.state == NETS_CONNECTED && now - t_estab_at >= 5u * TICKS_S ) {
    g_nstat.pair = NETP_ACCEPTED; g_nstat.msg[0] = 0;
  }
}

unsigned net_tx_room( void )
{
  if ( t_state != T_ESTAB && t_state != T_CLOSE_WAIT ) return 0;
  return mem.sndsize - t_rlen;
}

unsigned net_tx( const uint8_t __far *p, unsigned n )
{
  unsigned i, k;
  if ( t_state != T_ESTAB && t_state != T_CLOSE_WAIT ) return 0;
  if ( n > mem.sndsize - t_rlen ) n = mem.sndsize - t_rlen;
  k = t_ro + t_rlen;
  if ( k >= mem.sndsize ) k -= mem.sndsize;
  for ( i = 0; i < n; i++ ) {
    mem.sndring[ k ] = p[i];
    if ( ++k == mem.sndsize ) k = 0;
  }
  t_rlen += n;
  return n;
}

static int find_driver( uint8_t n )
{
  uint16_t __far *v = (uint16_t __far *)MK_FP( 0, n * 4u );
  const char __far *p = (const char __far *)MK_FP( v[1], v[0] );
  if ( !v[1] ) return 0;
  if ( _fmemcmp( p + 3, "PKT DRVR", 8 ) ) return 0;
  pkt_set_vec( v[0], v[1] );
  return 1;
}

static int access_type( const uint8_t *type, uint16_t *h )
{
  PKTREGS r;
  void __far *rcv = pkt_recv_ptr( );
  r.ax = 0x0201; r.bx = 0xFFFF; r.dx = 0;
  r.ds = FP_SEG( type ); r.si = FP_OFF( type ); r.cx = 2;
  r.es = FP_SEG( rcv ); r.di = FP_OFF( rcv );
  pkt_api( &r );
  if ( r.flags & 1 ) return 0;
  *h = r.ax;
  return 1;
}

static void release_type( uint16_t h )
{
  PKTREGS r;
  r.ax = 0x0300; r.bx = h; r.cx = 0; r.dx = 0; r.si = 0; r.di = 0;
  r.ds = 0; r.es = 0;
  pkt_api( &r );
}

int net_open( const net_cfg *c, const net_mem *m )
{
  nicp = pkt_probe( );
  PKTREGS r;
  uint8_t n;
  cfg = *c;
  mem = *m;
  _fmemcpy( g_nstat.host, cfg.host, sizeof( g_nstat.host ) );
  _fmemcpy( g_nstat.id, cfg.id, sizeof( g_nstat.id ) );
  g_nstat.port = cfg.port;

  if ( cfg.pktInt ) { if ( !find_driver( cfg.pktInt ) ) return NETE_NODRIVER; pktInt = cfg.pktInt; }
  else {
    for ( n = 0x60; n <= 0x80; n++ ) if ( find_driver( n ) ) break;
    if ( n > 0x80 ) return NETE_NODRIVER;
    pktInt = n;
  }

  r.ax = 0x01FF; r.bx = 0; r.cx = 0; r.dx = 0; r.si = 0; r.di = 0; r.ds = 0; r.es = 0;
  pkt_api( &r );                                  /* driver_info: CH = class */
  if ( !( r.flags & 1 ) && ( r.cx >> 8 ) != 1 ) return NETE_NOTETHER;

  pkt_set_ring( FP_OFF( mem.rxring ), FP_SEG( mem.rxring ), mem.rxsize );
  rxs = pkt_ring_state( );
  if ( !access_type( type_ip, &hIp ) ) return NETE_ACCESS;
  if ( !access_type( type_arp, &hArp ) ) { release_type( hIp ); return NETE_ACCESS; }

  r.ax = 0x0600; r.bx = hIp; r.cx = 6; r.dx = 0; r.si = 0; r.ds = 0;
  r.es = FP_SEG( (void __far *)mac ); r.di = FP_OFF( (void __far *)mac );
  pkt_api( &r );

  ip_id = (uint16_t)now_ticks( );
  if ( cfg.ip ) {
    my_ip = cfg.ip; my_mask = cfg.mask; my_gw = cfg.gw;
    dh_state = D_STATIC;
  } else {
    my_ip = 0;
    dh_xid = graw( mac + 2 );
    dhcp_restart( now_ticks( ) );
  }
  t_state = T_CLOSED;
  t_rto = RTO_INIT;
  t_backoff = TICKS_S;
  return 0;
}

void net_close( void )
{
  release_type( hArp );
  release_type( hIp );
}

uint8_t net_pkt_int( void ) { return pktInt; }

/* The card's hardware interrupt vector, as the packet driver gives it for just
   this ("interrupt to hook for post-EOI processing", get_parameters); 0: the
   driver doesn't say.  Asked once, before going resident. */
uint8_t net_irq_vec( void )
{
  PKTREGS r;
  uint16_t v;
  r.ax = 0x0A00; r.bx = 0; r.cx = 0; r.dx = 0; r.si = 0; r.di = 0; r.ds = 0; r.es = 0;
  pkt_api( &r );
  if ( ( r.flags & 1 ) || !r.es ) return 0;
  if ( *(uint8_t __far *)MK_FP( r.es, r.di + 2 ) < 14 ) return 0;        /* the list stops short of it */
  v = *(uint16_t __far *)MK_FP( r.es, r.di + 12 );
  return ( ( v >= 0x0A && v <= 0x0F ) || ( v >= 0x70 && v <= 0x77 ) ) ? (uint8_t)v : 0;
}
void net_handles( uint16_t *ip, uint16_t *arp ) { *ip = hIp; *arp = hArp; }
void net_mac( uint8_t *m ) { _fmemcpy( m, mac, 6 ); }

int net_dhcp_state( void )
{
  if ( dh_state == D_STATIC ) return NETD_STATIC;
  return ( dh_state == D_BOUND || dh_state == D_RENEW ) ? NETD_BOUND : NETD_WAITING;
}

void net_addr( uint32_t *ip, uint32_t *mask, uint32_t *gw, uint32_t *lease_s )
{
  *ip = my_ip; *mask = my_mask; *gw = my_gw; *lease_s = dh_lease;
}

uint32_t net_dns_server( void ) { return dns_server( ); }
uint32_t net_peer( void ) { return cfg.peer; }
uint16_t net_port( void ) { return cfg.port; }
int      net_connected( void ) { return t_state == T_ESTAB || t_state == T_CLOSE_WAIT; }
int      net_paired( void ) { return cfg.id[0] != 0; }

void net_move_rx( uint8_t __far *ring, unsigned size )
{
  unsigned f = flags_cli( );
  mem.rxring = ring;
  mem.rxsize = size;
  pkt_set_ring( FP_OFF( ring ), FP_SEG( ring ), size );
  flags_set( f );
}

void net_start( void )
{
  uint32_t now = now_ticks( );
  started = 1;
  if ( cfg.peer || cfg.host[0] ) { t_state = T_CLOSED; t_retry_at = now; }
  else { t_state = T_LISTEN; t_lport = cfg.port; }
}

void net_release_handles( uint8_t n, uint16_t ip, uint16_t arp )
{
  if ( !find_driver( n ) ) return;
  release_type( arp );
  release_type( ip );
}
