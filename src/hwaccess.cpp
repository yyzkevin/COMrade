/*
   hwaccess.cpp - direct memory-space and I/O-space access.

   memory: a 20-bit linear address is split into a normalised far pointer
   MK_FP(addr>>4, addr&0x0F) so the offset is always 0..15; since the bridge
   bounds each request to one chunk (<= ~1 KB), offset+len never wraps the 64 KB
   segment, so a contiguous physical range reads/writes correctly.  Covers the
   whole real-mode space (IVT, BIOS data area, video B000/B800/A000, option/BIOS
   ROMs C000-F000, RAM/UMBs).  Extended memory (>1 MB) is not reachable from real
   mode and is out of scope.

   I/O: byte (inp/outp) and word (inpw/outpw) -- the ISA widths.  32-bit port I/O
   (inpd/outpd) needs a 386+ build and has no use on a 16-bit ISA bus, so it is
   not supported.
*/

#include <conio.h>          /* inp, inpw, outp, outpw */
#include <i86.h>            /* MK_FP */
#include "hwaccess.h"

static uint8_t far *farptr( uint32_t addr )
{
  return (uint8_t far *)MK_FP( (unsigned)( addr >> 4 ), (unsigned)( addr & 0x0F ) );
}

void mem_read( uint32_t addr, unsigned len, uint8_t *out )
{
  uint8_t far *p = farptr( addr );
  unsigned i;
  for ( i = 0; i < len; i++ ) out[i] = p[i];
}

void mem_write( uint32_t addr, unsigned len, const uint8_t *data )
{
  uint8_t far *p = farptr( addr );
  unsigned i;
  for ( i = 0; i < len; i++ ) p[i] = data[i];
}

uint32_t io_in( unsigned port, unsigned width )
{
  if ( width == 2 ) return (uint32_t)inpw( port );
  return (uint32_t)inp( port );                  /* width 1 */
}

void io_out( unsigned port, unsigned width, uint32_t value )
{
  if ( width == 2 ) outpw( port, (unsigned)( value & 0xFFFFu ) );
  else outp( port, (int)( value & 0xFFu ) );     /* width 1 */
}
