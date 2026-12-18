/*
   agent.cpp - COMRADE (serial) installer / entry point.

   Sets up a COM port, hooks its interrupt, and stays resident.  All the work
   then happens in the serial ISR -> serial_on_rx() (resident.cpp).  No mTCP, no
   packet driver: the agent is a small serial TSR that the modern host drives
   over a null-modem cable (or USB-serial), exposed via the comrade MCP server.

   Usage:
     COMRADE [/com1|/com2|/com3|/com4] [/base HEX] [/irq N] [/baud N]
                                         install + stay resident; if a copy
                                         is already resident, re-arm it
                                         instead (after a suspend), keeping
                                         its port and speed unless given
     COMRADE ... /R                      replace the resident copy
     COMRADE /U                          unload the resident copy
     COMRADE /?                          help
   Defaults: COM1, 115200 baud, 8N1.  /comN picks the standard address + IRQ
   (COM1 3F8/4, COM2 2F8/3, COM3 3E8/4, COM4 2E8/3); /base and /irq override
   either one, for cards mapped elsewhere (e.g. a PCMCIA serial card).
*/

#include <dos.h>
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <conio.h>          /* inp/outp (UART probe) */

#include "serial.h"
#include "resident.h"
#include "dossafe.h"
#include "tsr.h"

static void usage( void )
{
  printf( "COMRADE - serial remote-control agent for MS-DOS\n"
          "  COMRADE [/com1|/com2|/com3|/com4] [/base HEX] [/irq N] [/baud N]\n"
          "  /comN    standard port: COM1 3F8 IRQ4, COM2 2F8 IRQ3,\n"
          "                          COM3 3E8 IRQ4, COM4 2E8 IRQ3\n"
          "  /base    UART I/O address in hex (overrides /comN), e.g. /base 2E8\n"
          "  /irq     UART IRQ 2-15 (overrides /comN), e.g. /irq 5\n"
          "  already resident: re-arm it, no new copy; port and speed stay\n"
          "           as they were unless given\n"
          "  /R       replace the resident copy    /U  unload it\n"
          "  defaults: COM1, 115200 baud, 8N1\n" );
}

/* Standard PC COM port resources (the BIOS's usual assignment). */
static const unsigned com_base[ 4 ] = { 0x3F8, 0x2F8, 0x3E8, 0x2E8 };
static const uint8_t  com_irq[ 4 ]  = { 4, 3, 4, 3 };

/* Is there a UART at `base`?  Write the line control register and read it back
   (the classic 8250-family probe: an empty I/O port reads back 0xFF).  The LCR
   is set up properly by serial_install() afterwards. */
static int uart_present( unsigned base )
{
  uint8_t old = (uint8_t)inp( base + 3 );
  int     ok;
  outp( base + 3, 0x1B );                         /* 8E1, DLAB=0: an unusual value */
  ok = ( (uint8_t)inp( base + 3 ) == 0x1B );
  outp( base + 3, 0x03 );
  ok = ok && ( (uint8_t)inp( base + 3 ) == 0x03 );
  outp( base + 3, old );
  return ok;
}

/* 1..4 if `base` is a standard COM address, else 0. */
static int com_number( unsigned base )
{
  int n;
  for ( n = 0; n < 4; n++ ) if ( com_base[ n ] == base ) return n + 1;
  return 0;
}

/* "COM2" or "UART 2A0h", for messages about the resident copy. */
static const char *port_name( unsigned base )
{
  static char name[ 12 ];
  int n = com_number( base );
  if ( n ) sprintf( name, "COM%d", n );
  else     sprintf( name, "UART %Xh", base );
  return name;
}

int main( int argc, char **argv )
{
  int           com  = 1;                          /* 1..4, or 0 = custom /base */
  unsigned      base = 0;                          /* 0 = from /comN */
  int           irq  = -1;                         /* -1 = from /comN */
  unsigned long baud = 115200UL;
  unsigned long v;
  unsigned      psp, paras;
  uint16_t      divisor;
  char         *end;
  int           i;
  int           unload = 0, replace = 0, baudSet = 0, portSet = 0;
  tsr_ctl __far *old;
  uint8_t       vec;

  for ( i = 1; i < argc; i++ ) {
    char *a = argv[i];
    if ( ( a[0] == '/' || a[0] == '-' ) && !strnicmp( a + 1, "com", 3 )
         && a[4] >= '1' && a[4] <= '4' && a[5] == 0 ) {
      com = a[4] - '0';
      portSet = 1;
    }
    else if ( !stricmp( a, "/baud" ) && i + 1 < argc ) {
      baud = strtoul( argv[++i], 0, 10 );
      baudSet = 1;
    }
    else if ( !stricmp( a, "/base" ) && i + 1 < argc ) {
      v = strtoul( argv[++i], &end, 16 );
      if ( *end || v < 0x100 || v > 0xFFF8 ) {
        printf( "COMRADE: bad /base '%s' (hex I/O address, e.g. 2E8)\n", argv[i] );
        return 1;
      }
      base = (unsigned)v;
      portSet = 1;
    }
    else if ( !stricmp( a, "/irq" ) && i + 1 < argc ) {
      v = strtoul( argv[++i], &end, 10 );
      if ( *end || v < 2 || v > 15 ) {
        printf( "COMRADE: bad /irq '%s' (2-15)\n", argv[i] );
        return 1;
      }
      irq = (int)v;
    }
    else if ( !stricmp( a, "/u" ) ) unload = 1;
    else if ( !stricmp( a, "/r" ) ) replace = 1;
    else if ( !stricmp( a, "/?" ) || !stricmp( a, "-h" ) ) { usage( ); return 0; }
    else {
      printf( "COMRADE: unknown option '%s'\n", a );
      usage( );
      return 1;
    }
  }

  old = tsr_find( );
  if ( unload ) {
    if ( !old ) { printf( "COMRADE is not resident.\n" ); return 1; }
    base = old->uartBase;
    if ( tsr_unload( old, &vec ) ) {
      printf( "Cannot unload: INT %02Xh was hooked by another program "
              "after COMRADE.\n", vec );
      return 1;
    }
    printf( "COMRADE unloaded from %s.\n", port_name( base ) );
    return 0;
  }
  if ( old && !portSet ) {                        /* keep what was not given */
    base = old->uartBase;
    com  = com_number( base );
    if ( !com ) com = 1;                          /* custom: cleared again below */
    if ( irq < 0 ) irq = old->uartIrq;
  }
  if ( base == 0 ) base = com_base[ com - 1 ];
  else if ( base != com_base[ com - 1 ] ) com = 0;   /* custom address: not a COMn */
  if ( irq < 0 ) irq = com_irq[ ( com ? com : 1 ) - 1 ];
  if ( irq == 2 ) irq = 9;                          /* AT: IRQ2 is cascaded, arrives as IRQ9 */
  if ( baud == 0 ) baud = 115200UL;
  divisor = (uint16_t)( 115200UL / baud );
  if ( divisor == 0 ) divisor = 1;
  if ( old && !baudSet && old->divisor ) {
    divisor = old->divisor;
    baud    = 115200UL / divisor;
  }

  if ( !uart_present( base ) ) {
    printf( "COMRADE: no UART found at %Xh -- check /com, /base (card enabled?)\n", base );
    return 1;
  }

  if ( old && !replace && old->uartBase == base && old->uartIrq == irq ) {
    if ( tsr_rearm( old, divisor ) )
      printf( "Warning: INT %02Xh was hooked by another program after "
              "COMRADE.\n", old->uartVec );
    printf( "COMRADE already resident: %s re-armed at %lu baud.\n",
            port_name( base ), baud );
    return 0;
  }
  if ( old ) {                                    /* /R, or another port or IRQ */
    unsigned was = old->uartBase;
    if ( tsr_unload( old, &vec ) ) {
      printf( "Cannot replace: INT %02Xh was hooked by another program "
              "after COMRADE.\n", vec );
      return 1;
    }
    printf( "Resident COMRADE on %s unloaded.\n", port_name( was ) );
  }

  if ( com ) printf( "COMRADE (serial) starting on COM%d (%Xh, IRQ %d), %lu baud...\n",
                     com, base, irq, baud );
  else       printf( "COMRADE (serial) starting on UART %Xh, IRQ %d, %lu baud...\n",
                     base, irq, baud );

  psp = getCurrentPSP( );
  serial_install( base, (uint8_t)irq, divisor );
  resident_setup( psp );
  tsr_publish( psp, divisor );

  paras = PEEKW( psp - 1, 3 );                     /* program block size (paragraphs) */
  printf( "COMRADE resident (~%u KB). Listening on %Xh IRQ %d.\n",
          (unsigned)( ( paras + 63 ) / 64 ), base, irq );
  fflush( stdout );
  _dos_keep( 0, paras );
  return 0;   /* not reached */
}
