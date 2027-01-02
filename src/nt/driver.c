/*
   driver.c - COMRADNT.SYS, COMRADE's kernel driver for Windows NT.

   The ring 0 half of the NT agent, as the VxD is of the Windows 3.1 / 95
   one: the service (win32.c) keeps the links and the protocol, and passes
   down the requests that only the kernel can answer (comradnt.h):

     physical memory   MEM_READ / MEM_WRITE: the machine's memory by physical
                       address - the BIOS data area, the ROMs, a card's memory
     linear memory     WIN_PEEK / WIN_POKE: memory by linear address, as the
                       system has it (the kernel's own, a driver's)
     I/O ports         IO_IN / IO_OUT

   Linear memory is reached through its physical page, mapped anew for each
   request: an address that isn't there is refused (never touched, so no
   fault), and a page the kernel has write-protected can still be written,
   as a debugger would.

   Legacy (NT 4 style) driver: no PnP, no power, loaded and unloaded by the
   service control manager.  One open at a time: the service holds it.

   Built with Open Watcom against its own DDK headers (build-nt.sh).
*/

#include <ntddk.h>
#include "comradnt.h"
#include "kdrv.h"

#define PAGE  0x1000UL

static UNICODE_STRING g_nt, g_dos;

/* MmGetPhysicalAddress returns a PHYSICAL_ADDRESS, a 64-bit structure.  The
   kernel (Microsoft's compiler) hands that back in EDX:EAX; Open Watcom
   expects a structure back through a hidden pointer it pushes as one more
   argument, so calling it by the DDK's own prototype unbalances the stack
   and asks about the wrong address - Windows 2000 stopped on the first
   WIN_PEEK.  Called as returning a 64-bit integer, both agree. */
typedef ULONGLONG ( NTAPI *PHYS_OF )( PVOID );

static NTSTATUS done( PIRP irp, NTSTATUS st, ULONG info )
{
  irp->IoStatus.Status = st;
  irp->IoStatus.Information = info;
  IoCompleteRequest( irp, IO_NO_INCREMENT );
  return st;
}

/* Copy to or from physical memory, a mapping at a time. */
NTSTATUS k_phys_copy( ULONG addr, PUCHAR buf, ULONG len, BOOLEAN write )
{
  PHYSICAL_ADDRESS pa;
  PVOID            va;

  if ( !len ) return STATUS_SUCCESS;
  if ( addr + len < addr ) return STATUS_INVALID_PARAMETER;
  pa.HighPart = 0;
  pa.LowPart  = addr;
  va = MmMapIoSpace( pa, len, MmNonCached );
  if ( !va ) return STATUS_INSUFFICIENT_RESOURCES;
  if ( write ) RtlCopyMemory( va, buf, len );
  else         RtlCopyMemory( buf, va, len );
  MmUnmapIoSpace( va, len );
  return STATUS_SUCCESS;
}

/* Copy to or from a linear address, page by page through the page's physical
   address.  Every page is checked before anything is copied, so a refused
   request has changed nothing. */
NTSTATUS k_virt_copy( ULONG addr, PUCHAR buf, ULONG len, BOOLEAN write )
{
  ULONG a, end;

  if ( !len ) return STATUS_SUCCESS;
  if ( addr + len < addr ) return STATUS_INVALID_PARAMETER;
  end = addr + len;
  for ( a = addr & ~( PAGE - 1 ); a < end; a += PAGE ) {
    if ( !MmIsAddressValid( (PVOID)a ) ) return STATUS_ACCESS_VIOLATION;
    if ( a + PAGE < a ) break;                    /* the last page of the address space */
  }
  while ( len ) {
    ULONG     in_page = PAGE - ( addr & ( PAGE - 1 ) );
    ULONG     n = len < in_page ? len : in_page;
    ULARGE_INTEGER pa;                           /* (taken apart as two halves: no 64-bit helpers in here) */
    NTSTATUS  st;

    if ( !MmIsAddressValid( (PVOID)addr ) ) return STATUS_ACCESS_VIOLATION;
    pa.QuadPart = ( (PHYS_OF)MmGetPhysicalAddress )( (PVOID)addr );
    if ( pa.HighPart || !pa.LowPart ) return STATUS_ACCESS_VIOLATION;
    st = k_phys_copy( pa.LowPart, buf, n, write );
    if ( !NT_SUCCESS( st ) ) return st;
    addr += n; buf += n; len -= n;
  }
  return STATUS_SUCCESS;
}

static NTSTATUS NTAPI dispatch_open_close( PDEVICE_OBJECT dev, PIRP irp )
{
  (void)dev;
  /* The last handle closed (the service ended, however it ended): the line is the driver's again. */
  if ( IoGetCurrentIrpStackLocation( irp )->MajorFunction != IRP_MJ_CREATE ) k_attach( FALSE );
  return done( irp, STATUS_SUCCESS, 0 );
}

static NTSTATUS NTAPI dispatch_shutdown( PDEVICE_OBJECT dev, PIRP irp )
{
  (void)dev;
  k_shutdown( );
  return done( irp, STATUS_SUCCESS, 0 );
}

static NTSTATUS NTAPI dispatch_control( PDEVICE_OBJECT dev, PIRP irp )
{
  PIO_STACK_LOCATION sp   = IoGetCurrentIrpStackLocation( irp );
  ULONG              in   = sp->Parameters.DeviceIoControl.InputBufferLength;
  ULONG              out  = sp->Parameters.DeviceIoControl.OutputBufferLength;
  ULONG              code = sp->Parameters.DeviceIoControl.IoControlCode;
  PUCHAR             buf  = (PUCHAR)irp->AssociatedIrp.SystemBuffer;
  COMRADNT_REQ       rq;
  NTSTATUS           st;

  (void)dev;
  if ( code == IOCTL_COMRADNT_VERSION ) {
    if ( out < sizeof( ULONG ) ) return done( irp, STATUS_BUFFER_TOO_SMALL, 0 );
    *(PULONG)buf = COMRADNT_VERSION;
    return done( irp, STATUS_SUCCESS, sizeof( ULONG ) );
  }

  if ( !buf || in < sizeof( COMRADNT_REQ ) ) return done( irp, STATUS_INVALID_PARAMETER, 0 );
  rq = *(COMRADNT_REQ *)buf;                      /* the answer goes into the same buffer */

  switch ( code ) {
    case IOCTL_COMRADNT_PHYS_READ:
    case IOCTL_COMRADNT_VIRT_READ:
      if ( rq.len > COMRADNT_MAX || out < rq.len ) return done( irp, STATUS_BUFFER_TOO_SMALL, 0 );
      st = ( code == IOCTL_COMRADNT_PHYS_READ ) ? k_phys_copy( rq.addr, buf, rq.len, FALSE )
                                                : k_virt_copy( rq.addr, buf, rq.len, FALSE );
      return done( irp, st, NT_SUCCESS( st ) ? rq.len : 0 );

    case IOCTL_COMRADNT_PHYS_WRITE:
    case IOCTL_COMRADNT_VIRT_WRITE:
      if ( rq.len > COMRADNT_MAX || in < sizeof( COMRADNT_REQ ) + rq.len )
        return done( irp, STATUS_INVALID_PARAMETER, 0 );
      st = ( code == IOCTL_COMRADNT_PHYS_WRITE )
             ? k_phys_copy( rq.addr, buf + sizeof( COMRADNT_REQ ), rq.len, TRUE )
             : k_virt_copy( rq.addr, buf + sizeof( COMRADNT_REQ ), rq.len, TRUE );
      return done( irp, st, 0 );

    case IOCTL_COMRADNT_VIRT_FRAMES: {
      /* Which of these pages a search may read.  Nothing is touched: a page is asked for (is it in
         memory now) and its place in the machine's memory is looked up.  Only RAM: a device's
         registers, which can also be mapped up here, are never read by a search. */
      PULONG o = (PULONG)buf;
      ULONG  i, va = rq.addr & ~( PAGE - 1 );
      if ( rq.len > COMRADNT_FRAMES_MAX || out < rq.len * sizeof( ULONG ) ) return done( irp, STATUS_BUFFER_TOO_SMALL, 0 );
      for ( i = 0; i < rq.len; i++, va += PAGE ) {
        ULONG f = 0;
        if ( va >= 0x80000000UL && MmIsAddressValid( (PVOID)va ) ) {
          ULARGE_INTEGER pa;
          pa.QuadPart = ( (PHYS_OF)MmGetPhysicalAddress )( (PVOID)va );
          if ( !pa.HighPart ) {
            f = pa.LowPart >> 12;
            if ( !f || f >= rq.value || ( f >= 0xA0 && f < 0x100 ) ) f = 0;
            else f++;
          }
        }
        o[i] = f;
        if ( va + PAGE < va ) { for ( i++; i < rq.len; i++ ) o[i] = 0; break; }
      }
      return done( irp, STATUS_SUCCESS, rq.len * sizeof( ULONG ) );
    }

    case IOCTL_COMRADNT_FRAME_READ: {
      PHYSICAL_ADDRESS pa;
      PVOID            va;
      if ( out < PAGE || rq.addr >= 0x100000UL ) return done( irp, STATUS_INVALID_PARAMETER, 0 );
      pa.HighPart = 0; pa.LowPart = rq.addr << 12;
      va = MmMapIoSpace( pa, PAGE, MmCached );    /* RAM: mapped as the system itself has it */
      if ( !va ) return done( irp, STATUS_INSUFFICIENT_RESOURCES, 0 );
      RtlCopyMemory( buf, va, PAGE );
      MmUnmapIoSpace( va, PAGE );
      return done( irp, STATUS_SUCCESS, PAGE );
    }

    case IOCTL_COMRADNT_SER_INFO:
      if ( out < 4 * sizeof( ULONG ) ) return done( irp, STATUS_BUFFER_TOO_SMALL, 0 );
      k_serial_info( (PULONG)buf );
      return done( irp, STATUS_SUCCESS, 4 * sizeof( ULONG ) );

    case IOCTL_COMRADNT_SER_ATTACH:
      if ( !k_serial_on( ) ) return done( irp, STATUS_DEVICE_NOT_READY, 0 );
      k_attach( (BOOLEAN)( rq.addr != 0 ) );
      return done( irp, STATUS_SUCCESS, 0 );

    case IOCTL_COMRADNT_SER_READ: {
      ULONG n;
      if ( !k_serial_on( ) ) return done( irp, STATUS_DEVICE_NOT_READY, 0 );
      if ( rq.len > out ) rq.len = out;
      k_serial_wait( rq.value > 2000 ? 2000 : rq.value );
      n = k_serial_read( buf, rq.len );
      return done( irp, STATUS_SUCCESS, n );
    }

    case IOCTL_COMRADNT_SER_WRITE:
      if ( !k_serial_on( ) ) return done( irp, STATUS_DEVICE_NOT_READY, 0 );
      if ( in < sizeof( COMRADNT_REQ ) + rq.len ) return done( irp, STATUS_INVALID_PARAMETER, 0 );
      k_serial_write( buf + sizeof( COMRADNT_REQ ), rq.len );
      return done( irp, STATUS_SUCCESS, 0 );

    case IOCTL_COMRADNT_REQUEST: {
      static UCHAR rin[ 8192 ], rout[ COMRADNT_ANSWER_MAX ];
      UCHAR rop = 0;
      ULONG n;
      if ( rq.len > sizeof( rin ) || in < sizeof( COMRADNT_REQ ) + rq.len || out < COMRADNT_ANSWER_MAX )
        return done( irp, STATUS_INVALID_PARAMETER, 0 );
      k_lock( );
      RtlCopyMemory( rin, buf + sizeof( COMRADNT_REQ ), rq.len );
      n = k_handle( (UCHAR)rq.addr, rin, rq.len, rout + 1, &rop, 0 );
      rout[0] = rop;
      RtlCopyMemory( buf, rout, n + 1 );
      k_unlock( );
      return done( irp, STATUS_SUCCESS, n + 1 );
    }

    case IOCTL_COMRADNT_PORT_IN: {
      ULONG v;
      if ( out < sizeof( ULONG ) || rq.addr > 0xFFFF ) return done( irp, STATUS_INVALID_PARAMETER, 0 );
      if      ( rq.len == 1 ) v = READ_PORT_UCHAR( (PUCHAR)rq.addr );
      else if ( rq.len == 2 ) v = READ_PORT_USHORT( (PUSHORT)rq.addr );
      else if ( rq.len == 4 ) v = READ_PORT_ULONG( (PULONG)rq.addr );
      else return done( irp, STATUS_INVALID_PARAMETER, 0 );
      *(PULONG)buf = v;
      return done( irp, STATUS_SUCCESS, sizeof( ULONG ) );
    }

    case IOCTL_COMRADNT_PORT_OUT:
      if ( rq.addr > 0xFFFF ) return done( irp, STATUS_INVALID_PARAMETER, 0 );
      if      ( rq.len == 1 ) WRITE_PORT_UCHAR( (PUCHAR)rq.addr, (UCHAR)rq.value );
      else if ( rq.len == 2 ) WRITE_PORT_USHORT( (PUSHORT)rq.addr, (USHORT)rq.value );
      else if ( rq.len == 4 ) WRITE_PORT_ULONG( (PULONG)rq.addr, rq.value );
      else return done( irp, STATUS_INVALID_PARAMETER, 0 );
      return done( irp, STATUS_SUCCESS, 0 );
  }
  return done( irp, STATUS_INVALID_DEVICE_REQUEST, 0 );
}

static VOID NTAPI unload( PDRIVER_OBJECT drv )
{
  IoDeleteSymbolicLink( &g_dos );
  if ( drv->DeviceObject ) { IoUnregisterShutdownNotification( drv->DeviceObject ); IoDeleteDevice( drv->DeviceObject ); }
}

NTSTATUS NTAPI DriverEntry( PDRIVER_OBJECT drv, PUNICODE_STRING reg )
{
  PDEVICE_OBJECT dev;
  NTSTATUS       st;

  RtlInitUnicodeString( &g_nt,  COMRADNT_DEVICE_NT );
  RtlInitUnicodeString( &g_dos, COMRADNT_DEVICE_DOS );

  /* Exclusive: one open at a time.  The service holds it for as long as it
     runs, so nothing else on the machine gets these requests meanwhile. */
  st = IoCreateDevice( drv, 0, &g_nt, FILE_DEVICE_UNKNOWN, 0, TRUE, &dev );
  if ( !NT_SUCCESS( st ) ) return st;
  st = IoCreateSymbolicLink( &g_dos, &g_nt );
  if ( !NT_SUCCESS( st ) ) { IoDeleteDevice( dev ); return st; }

  drv->MajorFunction[ IRP_MJ_CREATE ]         = dispatch_open_close;
  drv->MajorFunction[ IRP_MJ_CLOSE ]          = dispatch_open_close;
  drv->MajorFunction[ IRP_MJ_DEVICE_CONTROL ] = dispatch_control;
  drv->MajorFunction[ IRP_MJ_SHUTDOWN ]       = dispatch_shutdown;
  IoRegisterShutdownNotification( dev );

  /* The serial line and the protocol in the kernel, if the driver's settings ask for a port and it was
     loaded early enough to have it (kagent.c).  A driver that has the line stays: it can't be unloaded. */
  k_start( drv, reg );
  drv->DriverUnload = k_serial_on( ) ? NULL : unload;
  return STATUS_SUCCESS;
}
