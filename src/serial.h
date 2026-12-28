/* serial.h - interrupt-driven 16550 UART driver for COMRADE. */
#ifndef SERIAL_H
#define SERIAL_H
#include "types.h"

/* Initialize a COM port (8N1) at the given divisor and hook its IRQ.
   base: UART I/O address (COM1 0x3F8, COM2 0x2F8, COM3 0x3E8, COM4 0x2E8).
   irq: 2-7 on the master PIC, 8-15 on the slave (AT) PIC.
   divisor: 115200/baud (1=115200, 6=19200, 12=9600). */
void serial_install( unsigned base, uint8_t irq, uint16_t divisor );
void serial_uninstall( void );

/* Consumer side (called from frame processing). */
unsigned serial_rx_count( void );     /* bytes available in the RX ring */
uint8_t __far *serial_tx_buffer( unsigned *size );   /* idle without serial: lent to TCP */
int      serial_rx_get( void );       /* next byte, or -1 if empty */

/* Queue bytes for transmission (drained by the TX interrupt).
   Returns bytes accepted (may be < len if the TX ring is full). */
unsigned serial_tx( const uint8_t *buf, unsigned len );

/* Called by COMRADE's Windows device (a far call, in V86 mode) when it has
   something to say unasked.  If the core is free, the event is fetched from
   the device and sent (resident_event); if not, nothing: the device calls
   again. */
void __far __loadds win_event( void );

/* Hook INT 28h (DOS idle) so deferred file ops drain in a DOS-safe window. */
void serial_hook_idle( void );

#endif
