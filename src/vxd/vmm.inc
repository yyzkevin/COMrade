;  vmm.inc - the few Windows VMM/VxD numbers and layouts COMRADE's VxD uses.
;
;  Written for COMrade from the published interface (the service numbers and
;  structure offsets are the ones every VxD is built against); it is not a
;  copy of the DDK's include files, and the build needs nothing else.

; --- services: "int 20h" followed by (device id shl 16) + service number
VxDcall macro   service
        int     20h
        dd      service
        endm

VMM_Get_VMM_Version         equ 00010000h   ; -> AX = version (030Ah, 0400h)
VMM_Get_Cur_VM_Handle       equ 00010001h   ; -> EBX
VMM_Get_Sys_VM_Handle       equ 00010003h   ; -> EBX
VMM_Allocate_V86_Call_Back  equ 0001000Bh   ; EDX = ref, ESI = proc -> EAX = seg:off, CF = failed
VMM_Set_Global_Time_Out     equ 0001003Ch   ; EAX = ms, EDX = ref, ESI = proc -> ESI = handle
VMM_Cancel_Time_Out         equ 0001003Eh   ; ESI = handle
VMM_Simulate_Far_Ret        equ 0001004Ah
VMM_HeapAllocate            equ 0001004Fh   ; C: (bytes, flags) -> EAX = address, 0 = none
VMM_MapPhysToLinear         equ 0001006Ch   ; C: (phys, bytes, 0) -> EAX = linear, -1 = no

VKD_Get_Version             equ 000D0000h
VKD_Force_Keys              equ 000D0007h   ; ESI -> scan codes, ECX = count -> CF: ECX left over
VKD_Get_Kbd_Owner           equ 000D0008h   ; -> EBX = VM with the keyboard

VCD_Get_Version             equ 000E0000h   ; -> EAX = version, 0 (and carry) if there is no VCD
VCD_Set_Port_Global         equ 000E0001h   ; EAX = COM port (1-4), EDX = 0 local, else global

; --- control messages (EAX on entry to the control procedure)
Sys_Critical_Init           equ 0
Device_Init                 equ 1
System_Exit                 equ 5

; --- a VM's control block (EBX = VM handle points at it)
CB_High_Linear              equ 04h         ; its V86 memory, always addressable here
CB_VMID                     equ 0Ch

; --- the client's registers (EBP in a callback)
Client_EBX                  equ 10h
Client_ES                   equ 38h
