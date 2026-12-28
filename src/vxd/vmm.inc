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
VMM_Disable_Global_Trapping equ 00010099h   ; EDX = port: not trapped in any VM, new ones included
VMM_Disable_Local_Trapping  equ 0001009Ah   ; EBX = VM, EDX = port

VKD_Get_Version             equ 000D0000h
VKD_Force_Keys              equ 000D0007h   ; ESI -> scan codes, ECX = count -> CF: ECX left over
VKD_Get_Kbd_Owner           equ 000D0008h   ; -> EBX = VM with the keyboard

VCD_Get_Version             equ 000E0000h   ; -> EAX = version, 0 (and carry) if there is no VCD
VCD_Set_Port_Global         equ 000E0001h   ; EAX = COM port (1-4), EDX = 0 local, else global

; --- control messages (EAX on entry to the control procedure)
Sys_Critical_Init           equ 0
Device_Init                 equ 1
System_Exit                 equ 5
Create_VM                   equ 7
VM_Critical_Init            equ 8
VM_Init                     equ 9

; --- a VM's control block (EBX = VM handle points at it)
CB_High_Linear              equ 04h         ; its V86 memory, always addressable here
CB_VMID                     equ 0Ch

; --- the client's registers (EBP in a callback)
Client_EBX                  equ 10h
Client_ES                   equ 38h

; --- for files and memory (vfile.inc)
VMM_CopyPageTable           equ 00010061h   ; C: (first page, pages, buffer, 0) -> EAX = 0 if it could not
VMM_Begin_Nest_V86_Exec     equ 00010082h   ; the VM, in V86 mode, ready to run code for us
VMM_Exec_Int                equ 00010084h   ; EAX = interrupt: run it in the VM, now
VMM_End_Nest_Exec           equ 00010086h
VMM_Save_Client_State       equ 0001008Dh   ; EDI -> room for the client's registers (CLIENT_BYTES)
VMM_Restore_Client_State    equ 0001008Eh   ; ESI -> the same

Client_EDI                  equ 00h
Client_ESI                  equ 04h
Client_EDX                  equ 14h
Client_ECX                  equ 18h
Client_EAX                  equ 1Ch
Client_EFlags               equ 2Ch
Client_DS                   equ 3Ch
CLIENT_BYTES                equ 6Ch         ; the size of the client's registers
