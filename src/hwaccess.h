/* hwaccess.h - direct memory-space and I/O-space access for the resident agent.

   These are pure CPU operations (real-mode far-pointer load/store, IN/OUT) that
   never touch DOS, so they run immediately in the dispatch -- no DOS-safe window
   needed.  Powerful and unguarded by design (a hardware bring-up/debug tool):
   writing memory or ports can alter device state or crash the box. */
#ifndef HWACCESS_H
#define HWACCESS_H
#include "types.h"

/* Read/write `len` bytes at the 20-bit linear address `addr` (0..0xFFFFF).
   Addressed via a normalised far pointer; len is bounded to one chunk by the
   bridge so the segment offset never wraps. */
void mem_read( uint32_t addr, unsigned len, uint8_t *out );
void mem_write( uint32_t addr, unsigned len, const uint8_t *data );

/* IN/OUT on an I/O port.  width is 1 (byte) or 2 (word); other widths are
   rejected by the caller. */
uint32_t io_in( unsigned port, unsigned width );
void     io_out( unsigned port, unsigned width, uint32_t value );

#endif
