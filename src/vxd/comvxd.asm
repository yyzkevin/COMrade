;  comvxd.asm - COMRADE's Windows side: a virtual device (VxD) for the 386
;  enhanced mode of Windows 3.1 and for Windows 95.
;
;  The resident COMRADE (the DOS TSR) keeps the link, serial or TCP, while
;  Windows runs; nothing is handed over.  Windows loads this device because
;  the TSR names it when Windows starts (INT 2Fh AX=1605h, isr.asm); it lives
;  in COMRADE.EXE itself, after the DOS program.  At start it gives the TSR an
;  address to call (a V86 callback).  A request the TSR does not know (the
;  OP_WIN_* ones, proto.h) is passed down through that address and answered
;  here, in ring 0:
;
;    WIN_INFO   which Windows, which VM has the keyboard
;    WIN_KEYS   scan codes, typed into the VM that has the keyboard
;    WIN_VGA    the display's registers (mode, palette)
;    WIN_DAC    its 256 colours
;    WIN_VMEM   a piece of its memory (A0000-BFFFF), one plane at a time,
;               as it is or run-length packed
;    WIN_MOUSE  the mouse, through Windows' mouse_event      (w16.inc)
;    WIN_GRAB   the screen, through GDI                       (w16.inc)
;    WIN_UI     Windows' windows and what is in them          (wui.inc)
;    WIN_TRIG   a trigger: tell when a window, a control is there, unasked
;
;  WIN_VGA, WIN_DAC and WIN_VMEM read the display itself: that is for a DOS
;  box that fills the screen, where there is no Windows picture to ask for.
;
;  Built with `wasm -3p -mf`, linked `system win_vxd` (build.sh).

        .386p

include vmm.inc

; requests (proto.h)
OP_WIN_INFO     equ 20h
OP_WIN_KEYS     equ 21h
OP_WIN_VGA      equ 22h
OP_WIN_DAC      equ 23h
OP_WIN_VMEM     equ 24h
OP_WIN_MOUSE    equ 25h
OP_WIN_GRAB     equ 26h
OP_WIN_UI       equ 29h
OP_WIN_TRIG     equ 2Ah
OP_WIN_LINK     equ 2Eh             ; from the resident part only (wnet.inc)
OP_WIN_NET      equ 2Ch             ; the link through Windows' TCP/IP, begun and ended by a command (wnet.inc)
OP_WIN_EVENT    equ 2Fh
OP_WIN_FIND     equ 2Dh             ; a search of memory, done here (vfind.inc)
ST_OK           equ 0
ST_BAD_ARGS     equ 4
ST_BUSY         equ 5
ST_OTHER        equ 0FFh

VXD_VERSION     equ 1

; The TSR's block (isr.asm), found through the reference data it gives Windows.
BLK_VMM         equ 10              ; word: VMM version, 0 = no VxD
BLK_ENTRY       equ 12              ; dword: the callback's seg:off, 0 = none
BLK_UART        equ 40              ; word: the serial link's UART, 0 = none
BLK_NOTE        equ 42              ; dword: how freeing its port went (free_port)

; The request block the TSR passes in ES:BX (resident.cpp).
RQ_OP           equ 0               ; word
RQ_PLEN         equ 2               ; word
RQ_IN           equ 4               ; far pointer: the request's payload
RQ_OUT          equ 8               ; far pointer: where the answer's payload goes
RQ_CAP          equ 12              ; word: room there
RQ_ROP          equ 14              ; word: the answer's opcode, 0 = not ours
RQ_RLEN         equ 16              ; word: the answer's length
RQ_FH           equ 18              ; word: a file the device keeps open (vfile.inc, vc_tell)
RQ_HOLD         equ 20              ; word, the TSR's: 1 = it can keep this request waiting for an answer later
RQ_LATER        equ 22              ; word, ours: 1 = the answer comes later (vfile.inc, v0_later); 2, 3: v0_fetch
RQ_ROOM         equ 24              ; word, ours, with OP_WIN_LINK: what the send buffer has free (wnet.inc)
RQ_WANT         equ 26              ; word, the TSR's, with OP_WIN_LINK: 1 = call again when there is room (a stream)

VGA_BYTES       equ 20000h          ; A0000-BFFFF
RLE_BYTES       equ 8192            ; display memory packed in one request, at most

;----------------------------------------------------------------------
_LDATA  segment dword public use32 'CODE'

        public  COMRADE_DDB
COMRADE_DDB     dd      0                       ; DDB_Next
                dw      030Ah                   ; DDB_SDK_Version
                dw      0                       ; DDB_Req_Device_Number (none)
                db      VXD_VERSION, 0          ; DDB_Dev_Major/Minor_Version
                dw      0                       ; DDB_Flags
                db      'COMRADE '              ; DDB_Name
                dd      80000000h               ; DDB_Init_Order: last
                dd      offset COMRADE_Control  ; DDB_Control_Proc
                dd      0                       ; DDB_V86_API_Proc
                dd      0                       ; DDB_PM_API_Proc
                dd      0                       ; DDB_V86_API_CSIP
                dd      0                       ; DDB_PM_API_CSIP
ddb_ref         dd      0                       ; DDB_Reference_Data
                dd      0                       ; DDB_Service_Table_Ptr
                dd      0                       ; DDB_Service_Table_Size

blk_lin         dd      0                       ; the TSR's block, as a V86 linear address
vga_lin         dd      0                       ; the display's memory, mapped
sys_vm          dd      0
vmm_ver         dw      0
crtc_port       dw      3D4h

rle_buf         dd      0                       ; RLE_BYTES to copy display memory into before packing it
rle_ctl         dd      0
sv_idx          db      0
sv_r4           db      0
sv_r5           db      0

_LDATA  ends

;----------------------------------------------------------------------
_LTEXT  segment dword public use32 'CODE'
        assume  cs:_LTEXT, ds:_LDATA, es:_LDATA, ss:_LDATA

; Windows' messages to the device.  EAX = message, EBX = VM; carry clear = fine.
COMRADE_Control proc near
        cmp     eax, Device_Init
        je      dev_init
        cmp     eax, System_Exit
        je      sys_exit
        cmp     eax, Create_VM
        je      vm_ports
        cmp     eax, VM_Critical_Init
        je      vm_ports
        cmp     eax, VM_Init
        je      vm_ports
        clc
        ret
COMRADE_Control endp

; Device_Init: EBX = the system VM, EDX = the TSR's reference data (the linear
; address of its block).  Never fails: without a TSR to talk to, the device
; just does nothing.
dev_init proc near
        pushad
        mov     sys_vm, ebx
        mov     esi, edx
        call    blk_check
        jz      di_found
        mov     esi, ddb_ref                    ; the loader keeps it here too
        call    blk_check
        jnz     di_done
di_found:
        mov     blk_lin, esi
        VxDcall VMM_Get_VMM_Version
        mov     vmm_ver, ax

        push    0
        push    VGA_BYTES
        push    0A0000h
        VxDcall VMM_MapPhysToLinear
        add     esp, 12
        cmp     eax, -1
        je      di_novga
        mov     vga_lin, eax
di_novga:
        push    0
        push    RLE_BYTES
        VxDcall VMM_HeapAllocate
        add     esp, 8
        mov     rle_buf, eax                    ; 0: no packing
        call    free_port
        call    open_port
        xor     edx, edx
        mov     esi, offset api_proc
        VxDcall VMM_Allocate_V86_Call_Back
        jc      di_done
        mov     ebx, sys_vm
        mov     edi, blk_lin
        add     edi, [ebx+CB_High_Linear]
        mov     [edi+BLK_ENTRY], eax
        mov     ax, vmm_ver
        mov     [edi+BLK_VMM], ax
        mov     ebx, sys_vm
        call    wl_init                         ; the network, if it was left to Windows (wnet.inc)
di_done:
        popad
        clc
        ret
dev_init endp

; The serial link's COM port.  Windows' own serial device (VCD) gives a COM
; port to one VM at a time and shows the others an imitation, which cuts the
; resident COMRADE off: its interrupt handler runs in whichever VM is there.
; Declared "global" (as a serial mouse's port is), the port and its
; interrupts are left as they are.  A UART that is not one of COM1-4 is not
; VCD's to begin with.
free_port proc near
        mov     ebx, sys_vm
        mov     esi, blk_lin
        add     esi, [ebx+CB_High_Linear]       ; ESI -> the TSR's block
        mov     dword ptr [esi+BLK_NOTE], 0
        movzx   edx, word ptr [esi+BLK_UART]
        or      edx, edx
        jz      fp_ret
        or      byte ptr [esi+BLK_NOTE], 1      ; 1: there is a serial link
        mov     edi, [ebx+CB_High_Linear]
        xor     ecx, ecx
fp_1:   cmp     dx, [edi+ecx*2+400h]            ; the BIOS's list of COM ports
        je      fp_found
        inc     ecx
        cmp     ecx, 4
        jb      fp_1
        ret
fp_found:
        or      byte ptr [esi+BLK_NOTE], 2      ; 2: it is COM<n>, n in the second byte
        inc     ecx
        mov     [esi+BLK_NOTE+1], cl
        push    ecx
        push    esi
        VxDcall VCD_Get_Version
        pop     esi
        pop     ecx
        jc      fp_ret
        or      eax, eax
        jz      fp_ret
        or      byte ptr [esi+BLK_NOTE], 4      ; 4: VCD is there, its version in the high word
        mov     [esi+BLK_NOTE+2], ax
        mov     eax, ecx
        xor     edx, edx
        push    esi
        VxDcall VCD_Set_Port_Global
        pop     esi
        jc      fp_ret
        or      byte ptr [esi+BLK_NOTE], 8      ; 8: VCD made the port global
fp_ret: ret
free_port endp

; Windows 95 calls the port global and still shows a DOS box an imitation of
; it (every register reads FFh), while the port's interrupt goes to whichever
; VM is running: the resident COMRADE's handler, run in the DOS box, then
; reads "a byte has arrived" for ever, with interrupts off, and the keyboard
; and the link are gone.  So the port's eight registers are left untrapped:
; in every VM here, and (vm_ports) in each new one, after the other devices
; have set it up (this device is the last to hear of it).
open_port proc near
        mov     ebx, sys_vm
        mov     esi, blk_lin
        add     esi, [ebx+CB_High_Linear]
        movzx   edx, word ptr [esi+BLK_UART]
        or      edx, edx
        jz      op_ret
        mov     ecx, 8
op_1:   push    ecx
        push    edx
        VxDcall VMM_Disable_Global_Trapping
        pop     edx
        pop     ecx
        inc     edx
        dec     ecx
        jnz     op_1
op_ret: ret
open_port endp

; A VM is being made (EBX): the port is the real one there too.
vm_ports proc near
        pushad
        mov     esi, blk_lin
        or      esi, esi
        jz      vp_ret
        mov     eax, sys_vm
        add     esi, [eax+CB_High_Linear]
        movzx   edx, word ptr [esi+BLK_UART]
        or      edx, edx
        jz      vp_ret
        mov     ecx, 8
vp_1:   push    ecx
        push    edx
        VxDcall VMM_Disable_Local_Trapping
        pop     edx
        pop     ecx
        inc     edx
        dec     ecx
        jnz     vp_1
vp_ret: popad
        clc
        ret
vm_ports endp

; ESI = a V86 linear address: ZF set if the TSR's block is there (EBX = VM).
blk_check proc near
        or      esi, esi
        jz      bc_no
        cmp     esi, 0FFFF0h
        jae     bc_no
        mov     edi, esi
        add     edi, [ebx+CB_High_Linear]
        cmp     dword ptr [edi], 524D4F43h      ; 'COMR'
        jne     bc_ret
        cmp     dword ptr [edi+4], 57454441h    ; 'ADEW'
bc_ret: ret
bc_no:  or      esi, -1                         ; ZF clear
        ret
blk_check endp

; System_Exit: Windows is going.  The callback dies with it, so take it back.
sys_exit proc near
        pushad
        mov     byte ptr w16_ready, 0
        mov     byte ptr grab_state, 0
        call    wui_exit
        call    ww_exit
        call    fj_exit
        call    wl_exit
        mov     edi, blk_lin
        or      edi, edi
        jz      se_2
        add     edi, [ebx+CB_High_Linear]
        mov     dword ptr [edi+BLK_ENTRY], 0
        mov     word ptr [edi+BLK_VMM], 0
se_2:   popad
        clc
        ret
sys_exit endp

;----------------------------------------------------------------------
; The TSR's call.  EBX = the VM it runs in, EBP = its registers; ES:BX there
; points at the request block.
api_proc proc near
        mov     vf_frame, ebp                   ; (vfile.inc) the caller's registers
        push    ebp
        movzx   esi, word ptr [ebp+Client_ES]
        shl     esi, 4
        movzx   eax, word ptr [ebp+Client_EBX]
        add     esi, eax
        add     esi, [ebx+CB_High_Linear]       ; ESI -> request block
        mov     vf_blk, esi                     ; (vfile.inc)

        movzx   edi, word ptr [esi+RQ_OUT+2]
        shl     edi, 4
        movzx   eax, word ptr [esi+RQ_OUT]
        add     edi, eax
        add     edi, [ebx+CB_High_Linear]       ; EDI -> answer payload

        movzx   edx, word ptr [esi+RQ_IN+2]
        shl     edx, 4
        movzx   eax, word ptr [esi+RQ_IN]
        add     edx, eax
        add     edx, [ebx+CB_High_Linear]       ; EDX -> request payload

        movzx   ecx, word ptr [esi+RQ_PLEN]     ; ECX = its length
        movzx   ebp, word ptr [esi+RQ_CAP]      ; EBP = room for the answer
        mov     ax, [esi+RQ_OP]
        push    ebx
        push    esi
        push    eax
        cmp     al, OP_WIN_EVENT                ; (wwatch.inc) when the host was last heard: not the
        je      ap_seen                         ; resident part's own questions
        cmp     al, OP_WIN_LINK
        je      ap_seen
        push    eax
        VxDcall VMM_Get_System_Time
        mov     dword ptr ww_seen, eax
        pop     eax
ap_seen:
        cmp     ebp, 64
        jb      ap_none
        cmp     al, OP_WIN_INFO
        je      ap_info
        cmp     al, OP_WIN_KEYS
        je      ap_keys
        cmp     al, OP_WIN_VGA
        je      ap_vga
        cmp     al, OP_WIN_DAC
        je      ap_dac
        cmp     al, OP_WIN_VMEM
        je      ap_vmem
        cmp     al, OP_WIN_MOUSE
        je      ap_mouse
        cmp     al, OP_WIN_GRAB
        je      ap_grab
        cmp     al, OP_WIN_UI
        je      ap_ui
        cmp     al, OP_WIN_TRIG
        je      ap_trig
        cmp     al, OP_WIN_EVENT
        je      ap_event
        cmp     al, OP_WIN_LINK
        je      ap_link
        cmp     al, OP_WIN_NET
        je      ap_net
        cmp     al, 30h                         ; OP_WIN_WATCH (wwatch.inc)
        je      ap_watch
        cmp     al, OP_WIN_FIND
        je      ap_findm
        ; --- files and memory (vfile.inc): a handler there answers, or
        ;     returns -1 to leave the request to the resident part
        call    vf_find
        or      eax, eax
        jz      ap_none
        call    eax
        cmp     eax, -1
        je      ap_none
        inc     dword ptr vf_answers
        jmp     ap_done
        ; ---
ap_none:                                        ; "not mine": no answer opcode
        pop     eax
        pop     esi
        pop     ebx
        mov     word ptr [esi+RQ_ROP], 0
        jmp     ap_ret
ap_info:
        call    do_info
        jmp     ap_done
ap_keys:
        call    do_keys
        jmp     ap_done
ap_vga: call    do_vga
        jmp     ap_done
ap_dac: call    do_dac
        jmp     ap_done
ap_vmem:
        call    do_vmem
        jmp     ap_done
ap_mouse:
        call    do_mouse
        jmp     ap_done
ap_ui:  call    do_ui
        jmp     ap_done
ap_trig:
        call    do_trig
        jmp     ap_done
ap_event:
        call    do_event
        cmp     eax, -1
        je      ap_none
        jmp     ap_done
ap_net:
        call    do_net
        jmp     ap_done
ap_watch:
        call    do_watch
        jmp     ap_done
ap_findm:
        call    do_find
        jmp     ap_done
ap_link:
        call    do_link
        cmp     eax, -1
        je      ap_none
        jmp     ap_done
ap_grab:
        call    do_grab
ap_done:                                        ; EAX = the answer's length
        pop     edx
        pop     esi
        pop     ebx
        or      dl, 80h
        movzx   edx, dl
        mov     [esi+RQ_ROP], dx
        mov     [esi+RQ_RLEN], ax
ap_ret: pop     ebp
        VxDcall VMM_Simulate_Far_Ret
        ret
api_proc endp

; Each handler: EBX = VM, EDX -> request payload, ECX = its length, EDI ->
; answer payload, EBP = room.  Returns EAX = the answer's length.

; WIN_INFO -> [status][vxd version][VMM version:2][this VM's id:4]
;             [system VM's id:4][keyboard VM's id:4][flags][mouse events waiting]
;             [file and memory requests answered by the device:4]
;   flags: 1 the display's memory is mapped, 4 display memory can be had
;          packed, 8 the mouse and the screen go through Windows' own calls
;          10h Windows' windows can be listed and a trigger set on them
do_info proc near
        mov     byte ptr [edi], ST_OK
        mov     byte ptr [edi+1], VXD_VERSION
        mov     ax, vmm_ver
        mov     [edi+2], ax
        mov     eax, [ebx+CB_VMID]
        mov     [edi+4], eax
        push    ebx
        mov     ebx, sys_vm
        mov     eax, [ebx+CB_VMID]
        mov     [edi+8], eax
        VxDcall VKD_Get_Kbd_Owner
        mov     eax, [ebx+CB_VMID]
        mov     [edi+12], eax
        pop     ebx
        xor     al, al
        cmp     vga_lin, 0
        je      in_1
        or      al, 1
in_1:   or      al, 38h                         ; 10h: windows, triggers, events (wui.inc)
        cmp     rle_buf, 0
        je      in_3
        or      al, 4
in_3:   mov     [edi+16], al
        mov     al, mouse_head
        sub     al, mouse_tail
        and     al, MQ_COUNT-1
        mov     [edi+17], al
        mov     eax, vf_answers                 ; file and memory requests answered here
        mov     [edi+18], eax
        mov     eax, 22
        ret
do_info endp

; WIN_KEYS [count:2][scan codes] -> [status][taken:2]
do_keys proc near
        cmp     ecx, 2
        jb      bad_args
        movzx   eax, word ptr [edx]
        sub     ecx, 2
        cmp     eax, ecx
        ja      bad_args
        push    ebx
        push    edi
        push    eax
        lea     esi, [edx+2]
        mov     ecx, eax
        jecxz   dk_none
        VxDcall VKD_Force_Keys
        jc      dk_some                   ; ECX = how many did not fit
dk_none:
        xor     ecx, ecx
dk_some:
        pop     eax
        sub     eax, ecx
        pop     edi
        pop     ebx
        mov     byte ptr [edi], ST_OK
        mov     [edi+1], ax
        mov     eax, 3
        ret
do_keys endp

bad_args proc near
        mov     byte ptr [edi], ST_BAD_ARGS
        mov     eax, 1
        ret
bad_args endp

; WIN_VGA -> [status][misc][sequencer 0-4][graphics 0-8][CRTC 0-18h]
;            [attribute 0-14h]                                   62 bytes
do_vga proc near
        push    edi
        mov     byte ptr [edi], ST_OK
        inc     edi
        pushfd
        cli
        mov     dx, 3CCh
        in      al, dx
        stosb
        mov     dx, 3D4h
        test    al, 1
        jnz     vg_1
        mov     dx, 3B4h
vg_1:   mov     crtc_port, dx

        mov     dx, 3C4h                        ; sequencer
        mov     ecx, 5
        call    read_indexed
        mov     dx, 3CEh                        ; graphics controller
        mov     ecx, 9
        call    read_indexed
        mov     dx, crtc_port
        mov     ecx, 19h
        call    read_indexed

        ; The attribute controller: one port for index and data, and the
        ; palette can only be read with the screen off for that instant.
        mov     dx, crtc_port
        add     dx, 6                           ; status: sets "index next"
        in      al, dx
        mov     dx, 3C0h
        in      al, dx
        mov     ah, al                          ; the index as it was
        xor     ecx, ecx
vg_ac:  mov     dx, crtc_port
        add     dx, 6
        in      al, dx
        mov     dx, 3C0h
        mov     al, cl
        out     dx, al
        inc     dx
        in      al, dx
        stosb
        inc     ecx
        cmp     ecx, 15h
        jb      vg_ac
        mov     dx, crtc_port
        add     dx, 6
        in      al, dx
        mov     dx, 3C0h
        mov     al, ah
        or      al, 20h                         ; screen on
        out     dx, al
        mov     dx, crtc_port
        add     dx, 6
        in      al, dx
        popfd
        pop     edi
        mov     eax, 62
        ret
do_vga endp

; DX = an index port (data at DX+1), ECX = how many registers from 0: their
; values to EDI, the index put back.
read_indexed proc near
        in      al, dx
        mov     ah, al
        xor     bl, bl
ri_1:   mov     al, bl
        out     dx, al
        inc     dx
        in      al, dx
        dec     dx
        stosb
        inc     bl
        loop    ri_1
        mov     al, ah
        out     dx, al
        ret
read_indexed endp

; WIN_DAC -> [status][256 x red, green, blue (6 bits each)]
do_dac proc near
        cmp     ebp, 769
        jb      bad_args
        push    ebx
        push    edi
        mov     byte ptr [edi], ST_OK
        inc     edi
        pushfd
        cli
        mov     dx, 3C8h
        in      al, dx
        mov     bl, al                          ; the write index as it was
        mov     dx, 3C7h
        xor     al, al
        out     dx, al
        mov     dx, 3C9h
        mov     ecx, 768
dd_1:   in      al, dx
        stosb
        loop    dd_1
        mov     dx, 3C8h
        mov     al, bl
        out     dx, al
        popfd
        pop     edi
        pop     ebx
        mov     eax, 769
        ret
do_dac endp

; WIN_VMEM [offset:4 from A0000][length:2][plane] -> [status][bytes]
;   plane 0-3: that plane of a planar mode; FFh: as the memory reads
; WIN_VMEM [offset:4][length:2][plane][1] -> [status][taken:2][packed bytes]
;   the same, run-length packed: `taken` bytes of the memory (RLE_BYTES at
;   most, fewer if the answer is full) as control bytes, each followed by
;   00-7F: that many + 1 bytes as they are;  81-FF: one byte, to repeat
;   (control - 7Eh) times, 3 to 129.
do_vmem proc near
        cmp     ecx, 7
        jb      bad_args
        cmp     vga_lin, 0
        je      vm_no
        xor     bh, bh                          ; BH = 1: packed
        cmp     ecx, 8
        jb      vm_0
        mov     bh, [edx+7]
        cmp     bh, 1
        ja      bad_args
vm_0:   mov     eax, [edx]                      ; offset
        movzx   ecx, word ptr [edx+4]           ; length
        mov     bl, [edx+6]                     ; plane
        cmp     bl, 0FFh
        je      vm_1
        cmp     bl, 3
        ja      bad_args
vm_1:   or      bh, bh
        jz      vm_2
        cmp     rle_buf, 0
        je      vm_no
        cmp     ecx, RLE_BYTES
        jbe     vm_2
        mov     ecx, RLE_BYTES
vm_2:   cmp     eax, VGA_BYTES
        jae     bad_args
        lea     esi, [eax+ecx]
        cmp     esi, VGA_BYTES
        ja      bad_args
        or      bh, bh
        jnz     vm_pack
        lea     esi, [ecx+1]
        cmp     esi, ebp
        ja      bad_args
        push    edi
        push    ecx
        mov     byte ptr [edi], ST_OK
        inc     edi
        call    vga_copy
        pop     eax
        inc     eax
        pop     edi
        ret
vm_pack:
        push    edi                             ; the answer
        push    ecx
        mov     edi, rle_buf
        call    vga_copy
        pop     ecx
        pop     edi
        mov     byte ptr [edi], ST_OK
        push    edi
        mov     esi, rle_buf
        lea     edx, [ebp-3]
        add     edi, 3
        call    rle_pack                        ; EAX = taken, EDI = end
        pop     esi
        mov     [esi+1], ax
        mov     eax, edi
        sub     eax, esi
        ret
vm_no:  mov     byte ptr [edi], ST_OTHER
        mov     eax, 1
        ret
do_vmem endp

; ECX bytes of display memory from offset EAX to EDI; BL = the plane, or FFh.
; The graphics controller is set to read that plane for the copy only, with
; interrupts off, and put back as it was.
vga_copy proc near
        mov     esi, vga_lin
        add     esi, eax
        pushfd
        cli
        cmp     bl, 0FFh
        je      vc_copy
        mov     dx, 3CEh
        in      al, dx
        mov     sv_idx, al
        mov     al, 4                           ; read map select
        out     dx, al
        inc     dx
        in      al, dx
        mov     sv_r4, al
        mov     al, bl
        out     dx, al
        dec     dx
        mov     al, 5                           ; mode: read mode 0
        out     dx, al
        inc     dx
        in      al, dx
        mov     sv_r5, al
        and     al, 0F7h
        out     dx, al
vc_copy:
        cld
        rep     movsb
        cmp     bl, 0FFh
        je      vc_end
        mov     dx, 3CEh
        mov     al, 5
        out     dx, al
        inc     dx
        mov     al, sv_r5
        out     dx, al
        dec     dx
        mov     al, 4
        out     dx, al
        inc     dx
        mov     al, sv_r4
        out     dx, al
        dec     dx
        mov     al, sv_idx
        out     dx, al
vc_end: popfd
        ret
vga_copy endp

; Pack ECX bytes at ESI into EDI, EDX bytes of room (see WIN_VMEM).
; Returns EAX = bytes taken, EDI past what was written.
rle_pack proc near
        push    ebx
        push    ebp
        mov     ebp, esi
rp_next:
        or      ecx, ecx
        jz      rp_done
        cmp     edx, 2
        jb      rp_done
        mov     al, [esi]                       ; how long a run starts here?
        mov     ebx, 1
rp_run: cmp     ebx, ecx
        jae     rp_runend
        cmp     ebx, 129
        jae     rp_runend
        cmp     al, [esi+ebx]
        jne     rp_runend
        inc     ebx
        jmp     rp_run
rp_runend:
        cmp     ebx, 3
        jb      rp_lit
        mov     ah, bl
        add     ah, 7Eh                         ; 3..129 -> 81h..FFh
        mov     [edi], ah
        mov     [edi+1], al
        add     edi, 2
        sub     edx, 2
        add     esi, ebx
        sub     ecx, ebx
        jmp     rp_next
rp_lit: mov     rle_ctl, edi                    ; bytes as they are, until a run of 3 starts
        inc     edi
        dec     edx
        xor     ebx, ebx
rp_l1:  cmp     ebx, 128
        jae     rp_lend
        cmp     ebx, ecx
        jae     rp_lend
        or      edx, edx
        jz      rp_lend
        lea     eax, [ebx+2]
        cmp     eax, ecx
        jae     rp_lcopy
        mov     al, [esi+ebx]
        cmp     al, [esi+ebx+1]
        jne     rp_lcopy
        cmp     al, [esi+ebx+2]
        jne     rp_lcopy
        or      ebx, ebx
        jnz     rp_lend
rp_lcopy:
        mov     al, [esi+ebx]
        mov     [edi], al
        inc     edi
        dec     edx
        inc     ebx
        jmp     rp_l1
rp_lend:
        mov     eax, rle_ctl
        mov     [eax], bl
        dec     byte ptr [eax]                  ; count - 1
        add     esi, ebx
        sub     ecx, ebx
        jmp     rp_next
rp_done:
        mov     eax, esi
        sub     eax, ebp
        pop     ebp
        pop     ebx
        ret
rle_pack endp


_LTEXT  ends

include w16.inc
include wui.inc
include wwatch.inc
include vfile.inc
include vfind.inc
include wnet.inc

        end
