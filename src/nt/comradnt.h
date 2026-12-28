/*
   comradnt.h - what COMRADE's NT service asks of its kernel driver
   (driver.c, COMRADNT.SYS), through DeviceIoControl on \\.\COMRADNT.

   The driver has no protocol of its own.  The service keeps the links and
   COMRADE's wire protocol; the requests that need ring 0 - memory by
   physical or linear address, I/O ports - it passes down here, one
   DeviceIoControl a request, and frames the answer as any other.

   Every request is METHOD_BUFFERED and starts with a COMRADNT_REQ; a write's
   bytes follow it.  A read's answer is the bytes; a port read's, a ULONG.
*/

#ifndef COMRADNT_H
#define COMRADNT_H

#define COMRADNT_DEVICE_NT    L"\\Device\\COMRADNT"
#define COMRADNT_DEVICE_DOS   L"\\DosDevices\\COMRADNT"
#define COMRADNT_DEVICE_WIN32 "\\\\.\\COMRADNT"
#define COMRADNT_SERVICE      "COMRADNT"          /* the driver's service name */

#define COMRADNT_VERSION      1
#define COMRADNT_MAX          4096u               /* bytes in one memory request */

/* CTL_CODE( FILE_DEVICE_UNKNOWN (22h), function, METHOD_BUFFERED (0),
             FILE_READ_DATA | FILE_WRITE_DATA (3) ) */
#define COMRADNT_CTL( fn )    ( ( 0x22UL << 16 ) | ( 3UL << 14 ) | ( (unsigned long)( fn ) << 2 ) )

#define IOCTL_COMRADNT_VERSION     COMRADNT_CTL( 0x800 )   /* -> ULONG */
#define IOCTL_COMRADNT_PHYS_READ   COMRADNT_CTL( 0x801 )   /* addr, len -> bytes of physical memory */
#define IOCTL_COMRADNT_PHYS_WRITE  COMRADNT_CTL( 0x802 )   /* addr, len, bytes */
#define IOCTL_COMRADNT_VIRT_READ   COMRADNT_CTL( 0x803 )   /* addr, len -> bytes at a linear address */
#define IOCTL_COMRADNT_VIRT_WRITE  COMRADNT_CTL( 0x804 )   /* addr, len, bytes */
#define IOCTL_COMRADNT_PORT_IN     COMRADNT_CTL( 0x805 )   /* addr = port, len = width 1/2/4 -> ULONG */
#define IOCTL_COMRADNT_PORT_OUT    COMRADNT_CTL( 0x806 )   /* addr = port, len = width, value */

typedef struct {
  unsigned long addr;
  unsigned long len;
  unsigned long value;
} COMRADNT_REQ;

#endif
