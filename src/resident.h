/* resident.h - serial-driven control core for COMRADE. */
#ifndef RESIDENT_H
#define RESIDENT_H
#include "types.h"

void resident_setup( unsigned psp );   /* record our PSP + InDOS, send HELLO */
void serial_on_rx( void );             /* called by the serial ISR to process frames */

#define RESIDENT_CBUF_BYTES  4300u      /* = OUTBUF_SZ in resident.cpp */
void resident_set_cbuf( uint8_t __far *p );   /* LZSS scratch; 0 = no compression */

#endif
