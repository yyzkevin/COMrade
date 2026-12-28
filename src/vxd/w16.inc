;  w16.inc - Windows' own calls, made from the device.
;
;  The mouse and the screen are not done on the hardware: the device calls the
;  same 16-bit entries a Windows program or driver would.
;
;    mouse    USER's mouse_event, the entry the mouse driver itself calls:
;             moves (also to an exact place), buttons, with any kind of mouse.
;    screen   GDI: the screen's device context copied into a bitmap (BitBlt)
;             and read out as a device-independent one (GetDIBits), so any
;             display driver, size and colour depth.
;
;  How a ring 0 device gets to call them:
;
;    * where they are: KERNEL, USER and GDI are found by their module tables in
;      the system VM's descriptor table (a module table starts 'NE' and names
;      itself), and each entry by its ordinal in that table (w16_find).
;    * the call: nested execution in the system VM, a far call with the
;      arguments on its stack (w16_call).
;    * when: mouse_event may be called at any time (it is made for interrupt
;      handlers), so that is done from an event in the system VM.  GDI may only
;      be called from a program between two of its messages.  In Windows 3.1
;      the device posts a WM_TIMER message to the running program whose
;      "timer procedure" is a callback into this device (tick_cb): Windows
;      calls it when that program takes its next message.  In Windows 95 the
;      system offers the same moment itself ("application time").  USER's
;      calls about windows (wui.inc) wait for that moment too.

; --- services (see vmm.inc for the form)
VMM_Allocate_PM_Call_Back   equ 0001000Ch   ; EDX = ref, ESI = proc -> EAX = sel:off, CF = failed
VMM_Call_Priority_VM_Event  equ 00010014h   ; EAX = boost, EBX = VM, ECX = flags, EDX = ref, ESI = proc
VMM_Get_System_Time         equ 0001003Fh   ; -> EAX = ms
VMM_Simulate_Far_Call       equ 00010048h   ; CX = segment, EDX = offset
VMM_Simulate_Far_Ret_N      equ 0001004Bh   ; EAX = bytes of arguments to drop
VMM_Simulate_Push           equ 0001004Dh   ; EAX = value
VMM_HeapFree                equ 00010051h   ; C: (address, flags)
VMM_SelectorMapFlat         equ 0001006Eh   ; C: (VM, selector, flags) -> EAX = base, -1 = no
VMM_Allocate_LDT_Selector   equ 00010078h   ; C: (VM, high, low, count, flags) -> EAX = selector, 0 = no
VMM_GetDescriptor           equ 0001007Bh   ; C: (selector, VM, flags) -> EDX:EAX
VMM_Begin_Nest_Exec         equ 00010083h
VMM_Resume_Exec             equ 00010085h
SHELL_CallAtAppyTime        equ 0017000Eh   ; C: (proc, ref, flags, timeout) -> EAX = handle, 0 = no

PEF_Wait_For_STI            equ 1
PEF_Wait_Not_Crit           equ 2
PEF_Always_Sched            equ 8

CB_VM_Status                equ 00h
CB_Client_Pointer           equ 08h
VMSTAT_PM_APP               equ 40h
VMSTAT_PM_USE32             equ 80h

CR_EDI                      equ 00h         ; the client's registers
CR_ESI                      equ 04h
CR_EBX                      equ 10h
CR_EDX                      equ 14h
CR_ECX                      equ 18h
CR_EAX                      equ 1Ch
CR_SIZE                     equ 80h         ; room to save them all in

; --- the entries used: module, ordinal
MOD_KERNEL      equ 0
MOD_USER        equ 1
MOD_GDI         equ 2
MOD_COUNT       equ 3

F_GetCurrentTask        equ 0
F_GlobalAlloc           equ 1
F_GlobalFree            equ 2
F_PostAppMessage        equ 3
F_mouse_event           equ 4
F_GetDC                 equ 5
F_ReleaseDC             equ 6
F_GetSystemMetrics      equ 7
F_CreateCompatibleDC    equ 8
F_CreateCompatibleBitmap equ 9
F_SelectObject          equ 10
F_BitBlt                equ 11
F_GetDIBits             equ 12
F_DeleteDC              equ 13
F_DeleteObject          equ 14
F_GetDeviceCaps         equ 15
F_GetSystemPaletteEntries equ 16
F_CreatePalette         equ 17
F_SelectPalette         equ 18
F_RealizePalette        equ 19
F_SetWindowsHookEx      equ 20          ; from here on: for wui.inc, and not needed
F_UnhookWindowsHookEx   equ 21          ; for the mouse and the screen (an entry that
F_CallNextHookEx        equ 22          ; is not there only switches wui.inc off)
F_GetWindowText         equ 23
F_GetClassName          equ 24
F_GetWindowRect         equ 25
F_IsWindowVisible       equ 26
F_IsWindowEnabled       equ 27
F_GetActiveWindow       equ 28
F_GetDlgCtrlID          equ 29
F_GetDesktopWindow      equ 30
F_GetWindow             equ 31
F_GetParent             equ 32
F_IsWindow              equ 33
F_GetForegroundWindow   equ 34          ; Windows 95 only
F_SendMessage           equ 35          ; for a field's own text (wui.inc); a list is made without it
F_LoadLibrary           equ 36          ; for the network left to Windows 3.1 (wnet.inc)
F_GetProcAddress        equ 37
F_SetErrorMode          equ 38
F_IsTask                equ 39
F_FindWindow            equ 40
F_GetWindowTask         equ 41
F_GetModuleHandle       equ 42
F_GetModuleFileName     equ 43
F_GetPrivateProfileStr  equ 44
F_FreeLibrary           equ 45
F_COUNT                 equ 46
F_UI_FIRST              equ F_GetWindowText
F_UI_LAST               equ F_IsWindow

WM_TIMER        equ 0113h
TICK_ID         equ 0C0DEh          ; our message's wParam
TICK_ARGS       equ 10              ; a timer procedure's arguments, in bytes

MQ_COUNT        equ 32              ; mouse events waiting (a power of two)
HDR_BYTES       equ 440h            ; a bitmap's header and 256 colours, rounded up
BAND_BYTES      equ 0C000h          ; rows fetched at a time

GS_NONE         equ 0
GS_COMING       equ 1
GS_READY        equ 2
GS_FAILED       equ 3

wpushi  macro   value
        mov     eax, value
        VxDcall VMM_Simulate_Push
        endm
wpushw  macro   var
        movzx   eax, word ptr var
        VxDcall VMM_Simulate_Push
        endm
w16     macro   fn
        mov     eax, fn
        call    w16_call
        endm

;----------------------------------------------------------------------
_LDATA  segment

mod_name        db      6, 'KERNEL', 0, 0       ; 9 bytes each: length, name
                db      4, 'USER', 0, 0, 0, 0
                db      3, 'GDI', 0, 0, 0, 0, 0
mod_base        dd      MOD_COUNT dup (0)
mod_lim         dd      MOD_COUNT dup (0)

fn_tab          label   byte                    ; module, 1 = may be missing, ordinal:2, offset:2, selector:2
                db      MOD_KERNEL, 0
                dw      36, 0, 0                ; GetCurrentTask
                db      MOD_KERNEL, 0
                dw      15, 0, 0                ; GlobalAlloc
                db      MOD_KERNEL, 0
                dw      17, 0, 0                ; GlobalFree
                db      MOD_USER, 0
                dw      116, 0, 0               ; PostAppMessage
                db      MOD_USER, 0
                dw      299, 0, 0               ; mouse_event
                db      MOD_USER, 0
                dw      66, 0, 0                ; GetDC
                db      MOD_USER, 0
                dw      68, 0, 0                ; ReleaseDC
                db      MOD_USER, 0
                dw      179, 0, 0               ; GetSystemMetrics
                db      MOD_GDI, 0
                dw      52, 0, 0                ; CreateCompatibleDC
                db      MOD_GDI, 0
                dw      51, 0, 0                ; CreateCompatibleBitmap
                db      MOD_GDI, 0
                dw      45, 0, 0                ; SelectObject
                db      MOD_GDI, 0
                dw      34, 0, 0                ; BitBlt
                db      MOD_GDI, 0
                dw      441, 0, 0               ; GetDIBits
                db      MOD_GDI, 0
                dw      68, 0, 0                ; DeleteDC
                db      MOD_GDI, 0
                dw      69, 0, 0                ; DeleteObject
                db      MOD_GDI, 0
                dw      80, 0, 0                ; GetDeviceCaps
                db      MOD_GDI, 0
                dw      375, 0, 0               ; GetSystemPaletteEntries
                db      MOD_GDI, 0
                dw      360, 0, 0               ; CreatePalette
                db      MOD_USER, 0
                dw      282, 0, 0               ; SelectPalette
                db      MOD_USER, 0
                dw      283, 0, 0               ; RealizePalette
                db      MOD_USER, 1
                dw      291, 0, 0               ; SetWindowsHookEx
                db      MOD_USER, 1
                dw      292, 0, 0               ; UnhookWindowsHookEx
                db      MOD_USER, 1
                dw      293, 0, 0               ; CallNextHookEx
                db      MOD_USER, 1
                dw      36, 0, 0                ; GetWindowText
                db      MOD_USER, 1
                dw      58, 0, 0                ; GetClassName
                db      MOD_USER, 1
                dw      32, 0, 0                ; GetWindowRect
                db      MOD_USER, 1
                dw      49, 0, 0                ; IsWindowVisible
                db      MOD_USER, 1
                dw      35, 0, 0                ; IsWindowEnabled
                db      MOD_USER, 1
                dw      60, 0, 0                ; GetActiveWindow
                db      MOD_USER, 1
                dw      277, 0, 0               ; GetDlgCtrlID
                db      MOD_USER, 1
                dw      286, 0, 0               ; GetDesktopWindow
                db      MOD_USER, 1
                dw      262, 0, 0               ; GetWindow
                db      MOD_USER, 1
                dw      46, 0, 0                ; GetParent
                db      MOD_USER, 1
                dw      47, 0, 0                ; IsWindow
                db      MOD_USER, 1
                dw      608, 0, 0               ; GetForegroundWindow
                db      MOD_USER, 1
                dw      111, 0, 0               ; SendMessage
                db      MOD_KERNEL, 1
                dw      95, 0, 0                ; LoadLibrary
                db      MOD_KERNEL, 1
                dw      50, 0, 0                ; GetProcAddress
                db      MOD_KERNEL, 1
                dw      107, 0, 0               ; SetErrorMode
                db      MOD_KERNEL, 1
                dw      320, 0, 0               ; IsTask
                db      MOD_USER, 1
                dw      50, 0, 0                ; FindWindow
                db      MOD_USER, 1
                dw      224, 0, 0               ; GetWindowTask
                db      MOD_KERNEL, 1
                dw      47, 0, 0                ; GetModuleHandle
                db      MOD_KERNEL, 1
                dw      49, 0, 0                ; GetModuleFileName
                db      MOD_KERNEL, 1
                dw      128, 0, 0               ; GetPrivateProfileString
                db      MOD_KERNEL, 1
                dw      96, 0, 0                ; FreeLibrary

w16_ready       db      0                       ; 1: every entry above is found
w16_err         db      0                       ; where finding them stopped (for WIN_GRAB 9)
mouse_ev        db      0                       ; 1: the mouse's event is set
mouse_head      db      0
mouse_tail      db      0
grab_state      db      GS_NONE
grab_bits       db      0
grab_err        db      0                       ; how far the last picture got
cap_busy        db      0                       ; 1: Windows' calls are being made right now (safe_work)
                align   4
pte_buf         dd      18 dup (0)
mouse_q         dw      MQ_COUNT*3 dup (0)      ; flags, x, y
pm_cb           dd      0                       ; tick_cb as a program sees it
grab_t0         dd      0                       ; when the picture was asked for
grab_store      dd      0                       ; the picture's rows
grab_room       dd      0                       ; bytes there
grab_bytes      dd      0                       ; bytes of picture in it
grab_w          dd      0
grab_h          dd      0
grab_row        dd      0                       ; bytes a row
grab_colours    dd      0
grab_pal        db      1024 dup (0)
cap_dc          dd      0
cap_mdc         dd      0
cap_bm          dd      0
cap_old         dd      0
cap_mem         dd      0
cap_lin         dd      0
cap_start       dd      0
cap_n           dd      0
cap_band        dd      0
cap_pal         dd      0
cap_opal        dd      0
cap_gdc         dd      0                       ; the context GetDIBits is given
cap_usage       dd      0                       ; and how it is to give colours
vf_answers      dd      0
mod_sel         dd      MOD_COUNT dup (0)       ; each module table's selector
safe_t          dd      0                       ; when a program's own time was asked for, 0 = not
safe_out        dd      0                       ; how often it was asked for and has not come yet

; --- wui.inc: Windows' windows, the trigger, the event
T_OFF           equ     0               ; in the buffer GDI is given too (cap_buf): a window's text,
C_OFF           equ     100h            ; its class,
R_OFF           equ     200h            ; its place
T_MAX           equ     100
C_MAX           equ     40
UI_ROOM         equ     24000           ; bytes of list kept
UI_REC          equ     160             ; the most one window takes there
TR_MAX          equ     8               ; stages a trigger can have
TR_TEXT         equ     64
TR_CLS          equ     32
TR_SIZE         equ     100             ; [kind][len][text 64][len][class 32]
TR_T            equ     1
TR_C            equ     66
TS_NONE         equ     0
TS_ARMED        equ     1
TS_FIRED        equ     2
TS_TIMEOUT      equ     3
TICK_MS         equ     250             ; how often an armed trigger looks again by itself
SOON_MS         equ     60              ; and how soon after the hook told of a window,
SOON_LOOKS      equ     2               ; this many times
EV_OFFERS        equ     80              ; how often an event is offered to the resident part
BLK_EVT         equ     46              ; dword: the resident part's entry for events
NW_N            equ     8               ; top-level windows remembered from their making (a power of two)
NW_SIZE         equ     100             ; [window:2][len][len][title 64][class 32]
NW_T            equ     4
NW_C            equ     68
WH_CBT          equ     5               ; the hook told of windows made, shown, put in front, closed
HOOK_LOOK       equ     023Ah           ; its codes that make a trigger look: 1 a window made small or
                                        ; large, 3 made, 4 closed, 5 put in front, 9 given the keyboard
HOOK_ARGS       equ     8               ; a hook procedure's arguments, in bytes
CR_ESP          equ     30h
CR_SS           equ     34h

ui_buf          dd      0                       ; the list
ui_bytes        dd      0
ui_count        dd      0
ui_root         dd      0                       ; what 1: the window whose inside is listed
ui_active       dd      0
wi_hwnd         dd      0                       ; the window being looked at
wi_tlen         dd      0
wi_clen         dd      0
wi_guard        dd      0
wk_root         dd      0
hook_h          dd      0                       ; the shell hook's handle
hook_cbaddr     dd      0                       ; hook_cb as a program sees it
hook_calls      dd      0
w16_last        db      0
w16_in          db      0
dbg_where       db      0                       ; 1 a picture, 2 a list, 3 the trigger's look
nw_next         db      0
hs_skipped      db      0                       ; (for finding faults) put in front while a look was under way,
hs_unknown      db      0                       ; ... a window not kept, ... one that is not the stage's
hs_nomatch      db      0
                align   4
nw_tab          db      NW_N*NW_SIZE dup (0)    ; the top-level windows made last (hook_see)
HK_MAX          equ     40
hk_n            dd      0
hk_log          dd      HK_MAX dup (0)          ; wParam:2, code:2 of the hook's calls since the trigger was armed
hook_met        dd      0                       ; stages met in the hook itself
tm_handle       dd      0                       ; the time-out that is set, 0 = none
tm2_handle      dd      0                       ; and the short one after the hook's word
trig_t0         dd      0
trig_ms         dd      0
trig_hwnd       dd      0
trig_ctl        dd      0
trig_elapsed    dd      0
trig_tlen       dd      0
ev_len          dd      0
tm_ticks        dd      0
trig_looks      dd      0
ev_dbg          db      0
                align   4
ui_state        db      GS_NONE
ui_err          db      0
ui_what         db      0
ui_trunc        db      0
hook_bad        db      0                       ; 1: Windows would not take the hook
trig_state      db      TS_NONE
trig_n          db      0
trig_stage      db      0                       ; stages met so far
trig_check      db      0                       ; 1: look, at the next moment Windows may be called
trig_again      db      0                       ; looks still to come after the hook's word
ev_pending      db      0                       ; 1: an event waits for the resident part to fetch it
ev_sent         db      0                       ; 1: the last one was fetched
ev_tries        db      0
                align   4
trig_tab        db      TR_MAX*TR_SIZE dup (0)
trig_title      db      T_MAX+4 dup (0)
ev_buf          db      T_MAX+20 dup (0)

_LDATA  ends

;----------------------------------------------------------------------
_LTEXT  segment

; EAX = linear address, ECX = bytes - 1: carry clear if every page there is in
; memory now (so that reading it cannot fault).
lin_present proc near
        pushad
        lea     edx, [eax+ecx]
        shr     edx, 12
        shr     eax, 12
        sub     edx, eax
        inc     edx
        cmp     edx, 17
        ja      lp_no
        mov     esi, edx
        push    0
        push    offset pte_buf
        push    edx
        push    eax
        VxDcall VMM_CopyPageTable
        add     esp, 16
        or      eax, eax
        jz      lp_no
        xor     ecx, ecx
lp_1:   test    byte ptr pte_buf[ecx*4], 1
        jz      lp_no
        inc     ecx
        cmp     ecx, esi
        jb      lp_1
        popad
        clc
        ret
lp_no:  popad
        stc
        ret
lin_present endp

; Find KERNEL, USER and GDI and the entries in fn_tab.  Carry clear = all
; found (and kept: w16_ready).  To be called in the system VM, not from an
; interrupt.
w16_find proc near
        cmp     w16_ready, 1
        jne     wf_go
        clc
        ret
wf_go:  pushad
        cld
        mov     w16_err, 1
        xor     eax, eax
        mov     mod_base, eax
        mov     mod_base+4, eax
        mov     mod_base+8, eax
        mov     edi, 7                          ; the first selector of the VM's own table
wf_next:
        push    0
        push    sys_vm
        push    edi
        VxDcall VMM_GetDescriptor
        add     esp, 12
        test    edx, 00008000h                  ; present
        jz      wf_skip
        test    edx, 00001000h                  ; memory, not a gate
        jz      wf_skip
        test    edx, 00800800h                  ; data, counted in bytes
        jnz     wf_skip
        mov     ecx, eax
        and     ecx, 0FFFFh
        test    edx, 000F0000h
        jnz     wf_skip
        cmp     ecx, 60h                        ; ECX = its limit
        jb      wf_skip
        shr     eax, 16
        mov     ebx, edx
        and     ebx, 0FFh
        shl     ebx, 16
        or      eax, ebx
        and     edx, 0FF000000h
        or      eax, edx                        ; EAX = its base
        call    lin_present
        jc      wf_skip
        cmp     word ptr [eax], 454Eh           ; 'NE'
        jne     wf_skip
        movzx   ebx, word ptr [eax+26h]         ; its names: the first is its own
        lea     edx, [ebx+9]
        cmp     edx, ecx
        ja      wf_skip
        xor     edx, edx
wf_mod: imul    esi, edx, 9
        add     esi, offset mod_name
        push    ecx
        push    edi
        movzx   ecx, byte ptr [esi]
        inc     ecx
        lea     edi, [eax+ebx]
        repe    cmpsb
        pop     edi
        pop     ecx
        jne     wf_modn
        mov     mod_base[edx*4], eax
        mov     mod_sel[edx*4], edi
        mov     mod_lim[edx*4], ecx
wf_modn:
        inc     edx
        cmp     edx, MOD_COUNT
        jb      wf_mod
wf_skip:
        add     edi, 8
        cmp     edi, 10000h
        jb      wf_next

        mov     w16_err, 2
        mov     esi, offset fn_tab
        mov     ecx, F_COUNT
wf_fn:  movzx   edx, byte ptr [esi]
        mov     eax, mod_base[edx*4]
        or      eax, eax
        jz      wf_fail
        mov     edx, mod_lim[edx*4]
        movzx   ebx, word ptr [esi+2]
        call    ne_entry
        jnc     wf_got
        cmp     byte ptr [esi+1], 1
        jne     wf_fail
        xor     eax, eax
        xor     edx, edx
wf_got: mov     [esi+4], ax
        mov     [esi+6], dx
        add     esi, 8
        inc     w16_err                         ; 3 + the entry's number, if it stops
        loop    wf_fn
        mov     w16_err, 0
        mov     w16_ready, 1
        popad
        clc
        ret
wf_fail:
        popad
        stc
        ret
w16_find endp

; EAX = a module table, EDX = its limit, EBX = ordinal -> AX = offset,
; DX = selector; carry if it has no such entry.
; In memory the entries are in bundles: [first - 1:2][last:2][next bundle:2],
; then five bytes an entry: type, flags, segment number, offset:2.  The
; segment table has ten bytes a segment, the last two its handle.
ne_entry proc near
        push    esi
        push    edi
        push    ecx
        push    ebp
        mov     ebp, 400
        mov     edi, edx
        movzx   esi, word ptr [eax+4]
ne_1:   or      esi, esi
        jz      ne_no
        dec     ebp
        jz      ne_no
        lea     ecx, [esi+6]
        cmp     ecx, edi
        ja      ne_no
        movzx   ecx, word ptr [eax+esi]
        movzx   edx, word ptr [eax+esi+2]
        cmp     ebx, ecx
        jbe     ne_nx
        cmp     ebx, edx
        ja      ne_nx
        sub     ebx, ecx
        dec     ebx
        lea     ebx, [ebx+ebx*4]
        lea     esi, [esi+ebx+6]
        lea     ecx, [esi+5]
        cmp     ecx, edi
        ja      ne_no
        movzx   ecx, byte ptr [eax+esi+2]       ; segment number
        or      ecx, ecx
        jz      ne_no
        cmp     ecx, 0FEh
        jae     ne_no
        movzx   ebx, word ptr [eax+esi+3]       ; offset
        movzx   esi, word ptr [eax+22h]         ; segment table
        dec     ecx
        lea     ecx, [ecx+ecx*4]
        shl     ecx, 1
        add     esi, ecx
        lea     ecx, [esi+10]
        cmp     ecx, edi
        ja      ne_no
        movzx   edx, word ptr [eax+esi+8]       ; handle
        or      edx, edx
        jz      ne_no
        or      edx, 1                          ; -> selector
        mov     eax, ebx
        pop     ebp
        pop     ecx
        pop     edi
        pop     esi
        clc
        ret
ne_nx:  movzx   esi, word ptr [eax+esi+4]
        jmp     ne_1
ne_no:  pop     ebp
        pop     ecx
        pop     edi
        pop     esi
        stc
        ret
ne_entry endp

; Call entry EAX of fn_tab; its arguments are on the client's stack already
; (wpushi/wpushw, left to right), or in its registers.  Inside nested
; execution only.  EBP = the client's registers.  Returns EAX = its DX:AX.
w16_call proc near
        push    ecx
        push    edx
        mov     byte ptr w16_last, al           ; (for finding faults: the call made last,
        inc     byte ptr w16_in                 ;  and how many have not come back)
        movzx   ecx, word ptr fn_tab[eax*8+6]
        movzx   edx, word ptr fn_tab[eax*8+4]
        VxDcall VMM_Simulate_Far_Call
        VxDcall VMM_Resume_Exec
        dec     byte ptr w16_in
        movzx   eax, word ptr [ebp+CR_EDX]
        shl     eax, 16
        mov     ax, [ebp+CR_EAX]
        pop     edx
        pop     ecx
        ret
w16_call endp

; Carry clear if Windows (a 16-bit protected mode program) runs in VM EBX and
; its entries are found.
w16_ok  proc near
        mov     eax, [ebx+CB_VM_Status]
        and     eax, VMSTAT_PM_APP or VMSTAT_PM_USE32
        cmp     eax, VMSTAT_PM_APP
        jne     wo_no
        call    w16_find
        ret
wo_no:  stc
        ret
w16_ok  endp

; Set an event in the system VM: ESI = its procedure.
sys_event proc near
        push    ebx
        push    edi
        xor     eax, eax
        mov     ebx, sys_vm
        mov     ecx, PEF_Wait_For_STI or PEF_Wait_Not_Crit or PEF_Always_Sched
        xor     edx, edx
        xor     edi, edi
        VxDcall VMM_Call_Priority_VM_Event
        pop     edi
        pop     ebx
        ret
sys_event endp

;----------------------------------------------------------------------
; WIN_MOUSE [flags:2][x:2][y:2] -> [status]
;   What Windows' mouse driver would tell USER: flags 1 moved, 2/4 left
;   button down/up, 8/10h right, 20h/40h middle, 8000h x and y are a place
;   (0..65535 across the screen) rather than a distance.
do_mouse proc near
        cmp     ecx, 6
        jb      bad_args
        movzx   eax, mouse_head
        mov     ecx, eax
        inc     ecx
        and     ecx, MQ_COUNT-1
        cmp     cl, mouse_tail
        je      dm_full
        lea     eax, [eax+eax*2]
        mov     esi, [edx]
        mov     dword ptr mouse_q[eax*2], esi
        mov     si, [edx+4]
        mov     word ptr mouse_q[eax*2+4], si
        mov     mouse_head, cl
        cmp     mouse_ev, 0
        jne     dm_ok
        mov     mouse_ev, 1
        push    edi
        mov     esi, offset ev_mouse
        call    sys_event
        pop     edi
dm_ok:  mov     byte ptr [edi], ST_OK
        mov     eax, 1
        ret
dm_full:
        mov     byte ptr [edi], ST_BUSY
        mov     eax, 1
        ret
do_mouse endp

; The event: hand what waits to mouse_event.  EBX = the system VM, EBP = its
; registers.  Each one is taken off the list before the call: while Windows
; runs it, another request can come in and set this event again, and that one
; must not see the same entry.
ev_mouse proc near
        call    w16_ok
        jc      em_drop
        sub     esp, CR_SIZE
        mov     edi, esp
        VxDcall VMM_Save_Client_State
        VxDcall VMM_Begin_Nest_Exec
em_1:   movzx   esi, mouse_tail
        mov     eax, esi
        cmp     al, mouse_head
        je      em_end
        inc     al
        and     al, MQ_COUNT-1
        mov     mouse_tail, al
        lea     esi, [esi+esi*2]
        mov     ax, word ptr mouse_q[esi*2]
        mov     [ebp+CR_EAX], ax
        mov     ax, word ptr mouse_q[esi*2+2]
        mov     [ebp+CR_EBX], ax
        mov     ax, word ptr mouse_q[esi*2+4]
        mov     [ebp+CR_ECX], ax
        mov     word ptr [ebp+CR_EDX], 2        ; buttons the "mouse" has
        mov     word ptr [ebp+CR_ESI], 0
        mov     word ptr [ebp+CR_EDI], 0
        w16     F_mouse_event
        jmp     em_1
em_end: VxDcall VMM_End_Nest_Exec
        mov     esi, esp
        VxDcall VMM_Restore_Client_State
        add     esp, CR_SIZE
        mov     mouse_ev, 0
        ret
em_drop:
        mov     al, mouse_head
        mov     mouse_tail, al
        mov     mouse_ev, 0
        ret
ev_mouse endp

;----------------------------------------------------------------------
; WIN_GRAB: the screen, through GDI (see proto.h).
do_grab proc near
        cmp     ecx, 1
        jb      bad_args
        mov     al, [edx]
        or      al, al
        jz      dg_take
        cmp     al, 1
        je      dg_state
        cmp     al, 2
        je      dg_pal
        cmp     al, 3
        je      dg_rows
        cmp     al, 9
        je      dg_dbg
        cmp     al, 8
        je      wl_dbg                          ; (wnet.inc) how the network link in Windows stands
        jmp     bad_args

dg_take:                                        ; [0] -> [status]
        VxDcall VMM_Get_System_Time
        cmp     grab_state, GS_COMING
        jne     dg_t1
        mov     ecx, eax
        sub     ecx, grab_t0
        cmp     ecx, 3000                       ; asked again: only if the first got lost
        jb      dg_t2
dg_t1:  mov     grab_t0, eax
        mov     grab_state, GS_COMING
        push    edi
        mov     esi, offset ev_post
        call    sys_event
        pop     edi
dg_t2:  mov     byte ptr [edi], ST_OK
        mov     eax, 1
        ret

dg_state:                                       ; [1] -> [status][state][w:2][h:2][bits][row:2][colours:2]
        mov     byte ptr [edi], ST_OK
        mov     al, grab_state
        mov     [edi+1], al
        mov     eax, grab_w
        mov     [edi+2], ax
        mov     eax, grab_h
        mov     [edi+4], ax
        mov     al, grab_bits
        mov     [edi+6], al
        mov     eax, grab_row
        mov     [edi+7], ax
        mov     eax, grab_colours
        mov     [edi+9], ax
        mov     al, grab_err
        mov     [edi+11], al
        mov     eax, 12
        ret

dg_pal:                                         ; [2] -> [status][B G R 0]...
        cmp     grab_state, GS_READY
        jne     dg_no
        mov     ecx, grab_colours
        shl     ecx, 2
        lea     eax, [ecx+1]
        cmp     eax, ebp
        ja      bad_args
        mov     byte ptr [edi], ST_OK
        push    eax
        push    edi
        inc     edi
        mov     esi, offset grab_pal
        cld
        rep     movsb
        pop     edi
        pop     eax
        ret

dg_rows:                                        ; [3][offset:4][len:2] -> [status][taken:2][packed]
        cmp     ecx, 7
        jb      bad_args
        cmp     grab_state, GS_READY
        jne     dg_no
        mov     eax, [edx+1]
        movzx   ecx, word ptr [edx+5]
        cmp     eax, grab_bytes
        jae     bad_args
        mov     esi, grab_bytes
        sub     esi, eax
        cmp     ecx, esi
        jbe     dg_r1
        mov     ecx, esi
dg_r1:  mov     byte ptr [edi], ST_OK
        push    edi
        mov     esi, grab_store
        add     esi, eax
        lea     edx, [ebp-3]
        add     edi, 3
        call    rle_pack                        ; EAX = taken, EDI = end
        pop     esi
        mov     [esi+1], ax
        mov     eax, edi
        sub     eax, esi
        ret

dg_dbg:                                         ; [9] -> [status][ready][err][state][grab err]
        mov     byte ptr [edi], ST_OK           ;        [3 module tables:4][entries: off:2 sel:2]
        mov     al, w16_ready
        mov     [edi+1], al
        mov     al, w16_err
        mov     [edi+2], al
        mov     al, grab_state
        mov     [edi+3], al
        mov     al, grab_err
        mov     [edi+4], al
        mov     eax, [ebx+CB_VM_Status]
        mov     [edi+5], eax
        mov     eax, pm_cb
        mov     [edi+9], eax
        push    edi
        add     edi, 13
        mov     esi, offset mod_base
        mov     ecx, MOD_COUNT
        cld
        rep     movsd
        mov     esi, offset fn_tab
        mov     ecx, F_COUNT
dg_d1:  mov     eax, [esi+4]
        stosd
        add     esi, 8
        loop    dg_d1
        mov     eax, edi
        pop     edi
        sub     eax, edi
        ret

dg_no:  mov     byte ptr [edi], ST_OTHER
        mov     eax, 1
        ret
do_grab endp

; The event after WIN_GRAB [0]: ask for a moment when GDI may be called.
; EBX = the system VM, EBP = its registers.
ev_post proc near
        call    jobs_any
        jz      ep_ret
        cmp     cap_busy, 0
        jne     ep_ret
        VxDcall VMM_Get_System_Time             ; asked already, and not long ago: it will come
        mov     ecx, safe_t
        jecxz   ep_0
        sub     eax, ecx
        cmp     eax, 1500
        jb      ep_ret
        cmp     safe_out, 2                     ; asked twice and neither has come (a program that is
        jb      ep_0                            ; busy, or gone): no third for a while, its queue of
        cmp     eax, 10000                      ; messages is short
        jb      ep_ret
        mov     safe_out, 0
ep_0:   mov     grab_err, 1
        call    w16_ok
        jc      ep_fail
        VxDcall VMM_Get_System_Time             ; asked, as of now (before asking: Windows 95 may
        or      eax, 1                          ; give the moment at once, inside the asking)
        mov     safe_t, eax
        inc     safe_out
        cmp     vmm_ver, 0400h
        jae     ep_95
        mov     grab_err, 2
        cmp     pm_cb, 0
        jne     ep_1
        xor     edx, edx
        mov     esi, offset tick_cb
        VxDcall VMM_Allocate_PM_Call_Back
        jc      ep_fail
        mov     pm_cb, eax
ep_1:   call    wl_mem                          ; (room for a name a program can read; without it the
                                                ;  running program is taken)
        sub     esp, CR_SIZE
        mov     edi, esp
        VxDcall VMM_Save_Client_State
        VxDcall VMM_Begin_Nest_Exec
        mov     grab_err, 3
        call    w31_host                        ; (wnet.inc: Program Manager if it is there)
        or      esi, esi
        jz      ep_2
        mov     grab_err, 4
        wpushi  esi                             ; PostAppMessage(task, WM_TIMER, id, procedure)
        wpushi  WM_TIMER
        wpushi  TICK_ID
        wpushw  pm_cb+2
        wpushw  pm_cb
        w16     F_PostAppMessage
        movzx   esi, ax
ep_2:   VxDcall VMM_End_Nest_Exec
        push    esi
        lea     esi, [esp+4]
        VxDcall VMM_Restore_Client_State
        pop     esi
        add     esp, CR_SIZE
        or      esi, esi
        jz      ep_fail
        mov     grab_err, 5                     ; posted; tick_cb goes on from here
ep_ok:
ep_ret: ret
ep_95:  mov     grab_err, 6
        push    0
        push    0
        push    0
        push    offset appy_cb
        VxDcall SHELL_CallAtAppyTime
        add     esp, 16
        or      eax, eax
        jz      ep_fail
        mov     grab_err, 7
        jmp     ep_ok
ep_fail:                                        ; no such moment to be had
        mov     safe_t, 0
        cmp     safe_out, 0
        je      ep_f0
        dec     safe_out
ep_f0:  cmp     grab_state, GS_COMING
        jne     ep_f1
        mov     grab_state, GS_FAILED
ep_f1:  cmp     byte ptr ui_state, GS_COMING
        jne     ep_f2
        mov     byte ptr ui_state, GS_FAILED
        mov     byte ptr ui_err, 1
ep_f2:  ret
ev_post endp

; Zero flag clear if something waits for a program's own time.
jobs_any proc near
        cmp     byte ptr ww_due, 0              ; (wwatch.inc) a watch's look at the screen is due
        jne     ja_yes
        cmp     grab_state, GS_COMING
        je      ja_yes
        cmp     byte ptr ui_state, GS_COMING
        je      ja_yes
        cmp     byte ptr trig_state, TS_ARMED
        jne     ja_1
        cmp     byte ptr trig_check, 0
        jne     ja_yes
        cmp     dword ptr hook_h, 0             ; armed: the hook is to be there
        jne     ja_no
        cmp     byte ptr hook_bad, 0
        jne     ja_no
        jmp     ja_yes
ja_1:   cmp     dword ptr hook_h, 0             ; not armed: and gone
        jne     ja_yes
ja_no:  xor     eax, eax                        ; ZF set
        ret
ja_yes: or      eax, -1                         ; ZF clear
        ret
jobs_any endp

; What waits for a program's own time.  Inside nested execution.  EBX = the
; VM, EBP = its registers.  One at a time: a call of Windows' can let another
; program run, and that one can bring us here again.
safe_work proc near
        cmp     cap_busy, 0
        jne     sw_ret
        mov     cap_busy, 1
        cmp     grab_state, GS_COMING
        jne     sw_1
        mov     dbg_where, 1
        call    capture
sw_1:   cmp     byte ptr ui_state, GS_COMING
        jne     sw_2
        mov     dbg_where, 2
        call    ui_list
sw_2:   mov     dbg_where, 3
        call    trig_work
        mov     dbg_where, 4
        call    watch_work
        mov     dbg_where, 0
        mov     cap_busy, 0
        call    jobs_any                        ; asked for meanwhile: once more
        jz      sw_ret
        mov     esi, offset ev_post
        call    sys_event
sw_ret: ret
safe_work endp

; Windows 3.1: the program that got our WM_TIMER message is between two
; messages and "calls its timer procedure", which is this.  EBX = the VM,
; EBP = its registers.  Returns to it as a timer procedure does.
tick_cb proc near
        mov     safe_t, 0
        cmp     safe_out, 0
        je      tc_0
        dec     safe_out
tc_0:
        call    jobs_any
        jz      tc_ret
        sub     esp, CR_SIZE
        mov     edi, esp
        VxDcall VMM_Save_Client_State
        VxDcall VMM_Begin_Nest_Exec
        call    safe_work
        VxDcall VMM_End_Nest_Exec
        mov     esi, esp
        VxDcall VMM_Restore_Client_State
        add     esp, CR_SIZE
tc_ret: mov     eax, TICK_ARGS
        VxDcall VMM_Simulate_Far_Ret_N
        ret
tick_cb endp

; Windows 95: application time.  A C procedure: (ref, flags).
appy_cb proc near
        push    ebx
        push    esi
        push    edi
        push    ebp
        mov     safe_t, 0
        cmp     safe_out, 0
        je      ac_0
        dec     safe_out
ac_0:   call    jobs_any
        jz      ac_ret
        VxDcall VMM_Get_Cur_VM_Handle
        mov     ebp, [ebx+CB_Client_Pointer]
        sub     esp, CR_SIZE
        mov     edi, esp
        VxDcall VMM_Save_Client_State
        VxDcall VMM_Begin_Nest_Exec
        call    safe_work
        VxDcall VMM_End_Nest_Exec
        mov     esi, esp
        VxDcall VMM_Restore_Client_State
        add     esp, CR_SIZE
ac_ret: pop     ebp
        pop     edi
        pop     esi
        pop     ebx
        ret
appy_cb endp

; The buffer GDI is given for a bitmap's header and a band of its rows: this
; device's own memory, with a selector in the system VM's table so that a
; 16-bit program can address it.  (Not GlobalAlloc: KERNEL wants to know which
; program calls that, from the return address, and ours is not a program's.)
; Returns EAX = cap_lin, cap_mem = the selector; carry if there is none.
cap_buf proc near
        cmp     cap_mem, 0
        jne     cb_have
        push    0
        push    HDR_BYTES+BAND_BYTES
        VxDcall VMM_HeapAllocate
        add     esp, 8
        or      eax, eax
        jz      cb_no
        mov     cap_lin, eax
        mov     edx, eax
        shl     edx, 16
        or      edx, HDR_BYTES+BAND_BYTES-1     ; low: base 0-15, limit
        mov     ecx, eax
        shr     ecx, 16
        and     ecx, 0FFh                       ; base 16-23
        and     eax, 0FF000000h                 ; base 24-31
        or      eax, ecx
        or      eax, 0000F200h                  ; present, ring 3, data, writable, 16-bit
        push    0
        push    1
        push    edx
        push    eax
        push    sys_vm
        VxDcall VMM_Allocate_LDT_Selector
        add     esp, 20
        movzx   eax, ax
        or      eax, eax
        jz      cb_no
        mov     cap_mem, eax
cb_have:
        mov     eax, cap_lin
        clc
        ret
cb_no:  stc
        ret
cap_buf endp

; Take the picture.  Inside nested execution, in a program's own time.
; EBX = the VM, EBP = its registers.  Sets grab_state.
capture proc near
        xor     eax, eax
        mov     cap_dc, eax
        mov     cap_mdc, eax
        mov     cap_bm, eax
        mov     cap_pal, eax
        mov     cap_opal, eax
        mov     cap_usage, eax
        mov     grab_err, 10
        wpushi  0
        w16     F_GetDC
        movzx   eax, ax
        mov     cap_dc, eax
        or      eax, eax
        jz      cp_end
        wpushi  0                               ; SM_CXSCREEN
        w16     F_GetSystemMetrics
        movzx   eax, ax
        mov     grab_w, eax
        wpushi  1                               ; SM_CYSCREEN
        w16     F_GetSystemMetrics
        movzx   eax, ax
        mov     grab_h, eax
        wpushw  cap_dc
        wpushi  12                              ; BITSPIXEL
        w16     F_GetDeviceCaps
        movzx   esi, ax
        wpushw  cap_dc
        wpushi  14                              ; PLANES
        w16     F_GetDeviceCaps
        movzx   eax, ax
        imul    esi, eax
        mov     al, 8
        cmp     esi, 8
        jbe     cp_1
        mov     al, 24
cp_1:   mov     grab_bits, al
        movzx   eax, al
        imul    eax, grab_w
        add     eax, 31
        shr     eax, 5
        shl     eax, 2
        mov     grab_row, eax
        mov     grab_err, 11
        or      eax, eax
        jz      cp_end
        cmp     eax, BAND_BYTES
        ja      cp_end
        mov     ecx, eax
        mov     eax, BAND_BYTES
        xor     edx, edx
        div     ecx
        mov     cap_band, eax                   ; rows at a time
        mov     eax, grab_row
        imul    eax, grab_h
        mov     grab_bytes, eax
        or      eax, eax
        jz      cp_end
        cmp     eax, grab_room
        jbe     cp_2
        mov     grab_err, 12
        mov     esi, eax
        mov     eax, grab_store
        or      eax, eax
        jz      cp_1a
        push    0
        push    eax
        VxDcall VMM_HeapFree
        add     esp, 8
        mov     grab_store, 0
        mov     grab_room, 0
cp_1a:  push    0
        push    esi
        VxDcall VMM_HeapAllocate
        add     esp, 8
        or      eax, eax
        jz      cp_end
        mov     grab_store, eax
        mov     grab_room, esi
cp_2:   mov     grab_err, 13
        wpushw  cap_dc
        w16     F_CreateCompatibleDC
        movzx   eax, ax
        mov     cap_mdc, eax
        or      eax, eax
        jz      cp_end
        mov     grab_err, 14
        wpushw  cap_dc
        wpushw  grab_w
        wpushw  grab_h
        w16     F_CreateCompatibleBitmap
        movzx   eax, ax
        mov     cap_bm, eax
        or      eax, eax
        jz      cp_end
        mov     grab_err, 15
        wpushw  cap_mdc
        wpushw  cap_bm
        w16     F_SelectObject
        movzx   eax, ax
        mov     cap_old, eax
        or      eax, eax
        jz      cp_end
        wpushw  cap_mdc                         ; BitBlt(mem, 0, 0, w, h, screen, 0, 0, SRCCOPY)
        wpushi  0
        wpushi  0
        wpushw  grab_w
        wpushw  grab_h
        wpushw  cap_dc
        wpushi  0
        wpushi  0
        wpushi  00CCh
        wpushi  0020h
        w16     F_BitBlt
        mov     esi, eax
        wpushw  cap_mdc
        wpushw  cap_old
        w16     F_SelectObject
        mov     grab_err, 16
        or      si, si
        jz      cp_end
        mov     grab_err, 17
        call    cap_buf                         ; EAX -> the buffer, cap_mem its selector
        jc      cp_end
        mov     edi, eax
        mov     ecx, HDR_BYTES/4
        xor     eax, eax
        cld
        rep     stosd
        mov     eax, cap_lin
        mov     dword ptr [eax], 40             ; the header GetDIBits fills the bits in for
        mov     ecx, grab_w
        mov     [eax+4], ecx
        mov     ecx, grab_h
        mov     [eax+8], ecx
        mov     word ptr [eax+12], 1
        movzx   ecx, grab_bits
        mov     [eax+14], cx
        mov     eax, cap_dc
        mov     cap_gdc, eax
        cmp     grab_bits, 8
        jne     cp_nopal
        wpushw  cap_dc
        wpushi  38                              ; RASTERCAPS
        w16     F_GetDeviceCaps
        test    ax, 0100h                       ; a display with a palette of its own
        jz      cp_nopal
        ; There the bitmap holds palette numbers, and GDI would turn them into
        ; the nearest of 20 fixed colours.  So: the palette's colours as the
        ; display has them now, and the bits through a palette that names
        ; each number as itself, which leaves them as they are.
        mov     grab_err, 20
        wpushw  cap_dc
        wpushi  0
        wpushi  256
        wpushw  cap_mem
        wpushi  HDR_BYTES+500h
        w16     F_GetSystemPaletteEntries
        or      ax, ax
        jz      cp_end
        mov     esi, cap_lin
        add     esi, HDR_BYTES+500h
        mov     edi, offset grab_pal
        mov     ecx, 256
cp_p1:  mov     al, [esi+2]                     ; R G B flags -> B G R 0
        mov     [edi], al
        mov     al, [esi+1]
        mov     [edi+1], al
        mov     al, [esi]
        mov     [edi+2], al
        mov     byte ptr [edi+3], 0
        add     esi, 4
        add     edi, 4
        loop    cp_p1
        mov     edi, cap_lin
        add     edi, HDR_BYTES
        mov     dword ptr [edi], 01000300h      ; version 3.0, 256 entries
        add     edi, 4
        xor     eax, eax
cp_p2:  mov     [edi], eax                      ; entry: the number itself, "explicit"
        mov     byte ptr [edi+3], 2
        add     edi, 4
        inc     eax
        cmp     eax, 256
        jb      cp_p2
        mov     grab_err, 21
        wpushw  cap_mem
        wpushi  HDR_BYTES
        w16     F_CreatePalette
        movzx   eax, ax
        mov     cap_pal, eax
        or      eax, eax
        jz      cp_end
        wpushw  cap_mdc
        wpushw  cap_pal
        wpushi  0
        w16     F_SelectPalette
        movzx   eax, ax
        mov     cap_opal, eax
        wpushw  cap_mdc
        w16     F_RealizePalette
        mov     eax, cap_mdc
        mov     cap_gdc, eax
        mov     cap_usage, 1                    ; DIB_PAL_COLORS
cp_nopal:
        mov     cap_start, 0
cp_band:
        mov     eax, grab_h
        sub     eax, cap_start
        jbe     cp_got
        cmp     eax, cap_band
        jbe     cp_3
        mov     eax, cap_band
cp_3:   mov     cap_n, eax
        mov     grab_err, 19
        wpushw  cap_gdc                         ; GetDIBits(dc, bitmap, first, count, bits, header, colours)
        wpushw  cap_bm
        wpushw  cap_start
        wpushw  cap_n
        wpushw  cap_mem
        wpushi  HDR_BYTES
        wpushw  cap_mem
        wpushi  0
        wpushw  cap_usage
        w16     F_GetDIBits
        or      ax, ax
        jz      cp_end
        mov     esi, cap_lin
        add     esi, HDR_BYTES
        mov     edi, cap_start
        imul    edi, grab_row
        add     edi, grab_store
        mov     ecx, cap_n
        imul    ecx, grab_row
        cld
        rep     movsb
        mov     eax, cap_n
        add     cap_start, eax
        jmp     cp_band
cp_got: xor     eax, eax
        cmp     grab_bits, 8
        jne     cp_4
        mov     eax, 256
        cmp     cap_pal, 0
        jne     cp_4
        mov     esi, cap_lin
        add     esi, 40
        mov     edi, offset grab_pal
        mov     ecx, 256
        cld
        rep     movsd
        mov     eax, 256
cp_4:   mov     grab_colours, eax
        mov     grab_err, 0
cp_end: cmp     cap_pal, 0
        je      cp_e0
        cmp     cap_opal, 0
        je      cp_e00
        wpushw  cap_mdc
        wpushw  cap_opal
        wpushi  0
        w16     F_SelectPalette
cp_e00: wpushw  cap_pal
        w16     F_DeleteObject
cp_e0:
cp_e1:  cmp     cap_bm, 0
        je      cp_e2
        wpushw  cap_bm
        w16     F_DeleteObject
cp_e2:  cmp     cap_mdc, 0
        je      cp_e3
        wpushw  cap_mdc
        w16     F_DeleteDC
cp_e3:  cmp     cap_dc, 0
        je      cp_e4
        wpushi  0
        wpushw  cap_dc
        w16     F_ReleaseDC
cp_e4:  mov     al, GS_READY
        cmp     grab_err, 0
        je      cp_e5
        mov     al, GS_FAILED
cp_e5:  mov     grab_state, al
        ret
capture endp

_LTEXT  ends
