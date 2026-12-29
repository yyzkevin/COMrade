/*
   kdrv.h - between the two halves of COMRADNT.SYS: driver.c (what the service asks of ring 0)
   and kagent.c (the serial line and COMRADE's protocol in the kernel).
*/

#ifndef KDRV_H
#define KDRV_H

/* driver.c */
NTSTATUS k_phys_copy( ULONG addr, PUCHAR buf, ULONG len, BOOLEAN write );
NTSTATUS k_virt_copy( ULONG addr, PUCHAR buf, ULONG len, BOOLEAN write );

/* kagent.c */
VOID    k_start( PDRIVER_OBJECT drv, PUNICODE_STRING reg );
BOOLEAN k_serial_on( VOID );                 /* the driver has the serial port */
VOID    k_serial_info( PULONG out );         /* port, irq, baud, flags: 1 on, 2 by interrupt, 4 the service has it */
VOID    k_attach( BOOLEAN on );              /* the service takes the line, or lets go */
VOID    k_serial_wait( ULONG ms );
ULONG   k_serial_read( UCHAR *out, ULONG cap );
VOID    k_serial_write( const UCHAR *p, ULONG n );
ULONG   k_handle( UCHAR op, const UCHAR *p, ULONG plen, UCHAR *out, UCHAR *rop, int mode );
VOID    k_shutdown( VOID );                  /* Windows is shutting down */
VOID    k_lock( VOID );
VOID    k_unlock( VOID );

#endif
