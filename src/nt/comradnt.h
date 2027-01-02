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

#define COMRADNT_VERSION      3                   /* 2: VIRT_FRAMES, FRAME_READ; 3: the serial line, REQUEST */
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

/* For a search of memory (wfind.c).  VIRT_FRAMES: addr = a page's linear address, len = pages (1024 at
   most), value = the pages of RAM the machine has -> a ULONG a page: the number of its page of memory + 1,
   or 0 when it is below 80000000h, not in memory now, beyond the RAM, or in the hole below the first
   megabyte.  FRAME_READ: addr = a page of memory's number -> its 4096 bytes. */
#define IOCTL_COMRADNT_VIRT_FRAMES COMRADNT_CTL( 0x807 )
#define IOCTL_COMRADNT_FRAME_READ  COMRADNT_CTL( 0x808 )
#define COMRADNT_FRAMES_MAX        1024u

/* The serial line, when the driver has it (kagent.c: loaded at boot, it took the port itself).
   SER_INFO -> four ULONGs: the port's address (0: the driver hasn't one), its interrupt, the speed,
   flags (1 it has the port, 2 by interrupt, 4 the service is attached).
   SER_ATTACH: addr 1, the service takes the line (the driver stops answering on it); 0, it lets go.
   SER_READ: len = the most bytes, value = ms to wait for some -> the bytes (none: the time ran out).
   SER_WRITE: len, bytes. */
#define IOCTL_COMRADNT_SER_INFO    COMRADNT_CTL( 0x809 )
#define IOCTL_COMRADNT_SER_ATTACH  COMRADNT_CTL( 0x80A )
#define IOCTL_COMRADNT_SER_READ    COMRADNT_CTL( 0x80B )
#define IOCTL_COMRADNT_SER_WRITE   COMRADNT_CTL( 0x80C )
/* A COMRADE request the driver answers itself (NT_INFO, NT_MODS, NT_REG, NT_HOLD), passed down by the
   service: addr = its opcode, len = its payload's length, the payload -> [the answer's opcode][its payload]. */
#define IOCTL_COMRADNT_REQUEST     COMRADNT_CTL( 0x80D )
#define COMRADNT_ANSWER_MAX        4500u

typedef struct {
  unsigned long addr;
  unsigned long len;
  unsigned long value;
} COMRADNT_REQ;

#endif
