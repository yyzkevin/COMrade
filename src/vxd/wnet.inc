;  wnet.inc - the network left to Windows (COMRADE /listen or /connect ... /win).
;
;  The resident part did not touch the network card: no packet driver, no
;  stack of its own.  It only keeps what was asked for (isr.asm, win_blk: listen
;  on a port, or connect to a peer, with a pairing code or not).  The device
;  makes that connection here, through Windows' own TCP/IP, and carries the
;  same frames on it.
;
;    * how: Windows Sockets, the 16-bit WINSOCK.DLL of Windows 95, called
;      through the system's own service for calling a 16-bit library from a
;      device (_SHELL_CallDll with an entry's address).  Not nested
;      execution, as w16.inc does for USER and GDI: these calls go on into
;      32-bit code and to the disk, and nested execution in application time
;      does not survive that (it stopped Windows in the first try).  The
;      sockets are never waited on: every call returns at once, and the
;      device asks again at its next look.
;    * when: Windows 95's "application time", asked for from a time-out, and
;      again at once while bytes are moving.
;    * the frames: nothing is answered here.  What came in is handed to the
;      resident part (it fetches it: OP_WIN_LINK with no payload, from
;      resident_event), which answers it as it answers a request from any
;      link - passing it to this device first, as always - and hands back
;      what is to go out (OP_WIN_LINK with the frame).
;
;  Windows 3.1 has no TCP/IP of its own, but one that was added and brings a
;  WINSOCK.DLL (Trumpet Winsock, Microsoft's TCP/IP-32) serves: see "Windows
;  3.1" below for how its entries are reached there.

VMM_RegOpenKey          equ 00010148h   ; C: (key, name, &key) -> EAX = 0 if fine      (Windows 95)
VMM_RegCloseKey         equ 00010149h   ; C: (key)
VMM_RegQueryValueEx     equ 00010151h   ; C: (key, name, 0, &kind, room, &its size) -> EAX = 0 if fine
HKLM                    equ 80000002h
; all three: C procedures, in application time only
SHELL_LoadLibrary       equ 00170015h   ; (the file's name) -> EAX = the module, below 32 = no
SHELL_FreeLibrary       equ 00170016h   ; (module)
SHELL_GetProcAddress    equ 00170017h   ; (module, an entry's number) -> EAX = selector:offset, 0 = no
SHELL_CallDll           equ 00170018h   ; (0, selector:offset, bytes of arguments, the arguments as they
                                        ; lie on the stack: the last one first) -> EAX = its DX:AX
WL_ARGS         equ     64

; the resident part's block (isr.asm)
BLK_NET         equ     50              ; byte: 0 no, 1 listen, 2 connect
BLK_NSTATE      equ     51              ; byte: ours to set (WNS_)
BLK_NPORT       equ     52              ; word
BLK_NPEER       equ     54              ; dword, as on the wire; 0: by name
BLK_NERR        equ     58              ; word: ours
BLK_NIP         equ     60              ; dword: ours
BLK_NID         equ     64              ; 12 bytes
BLK_NHOST       equ     76              ; 48 bytes
BLK_NGEN        equ     124             ; byte: ours, one more with each connection
BLK_NRT         equ     125             ; byte: ours, 1 = these settings came by a command (OP_WIN_NET), not
                                        ; from the command line; they go when Windows goes
BLK_NFIRST      equ     50              ; all of the above: what a command changes and Windows' end puts back
BLK_NBYTES      equ     76

WNS_NONE        equ     0
WNS_WAIT        equ     1
WNS_NEED95      equ     2
WNS_NOSOCK      equ     3
WNS_LISTEN      equ     4
WNS_DIAL        equ     5
WNS_UP          equ     6
WNS_NONAME      equ     7
WNS_STOPPED     equ     8               ; told to stop by a command

; OP_WIN_NET's answer, its first byte
NR_OK           equ     0
NR_BAD          equ     4               ; not a request this is
NR_HAVE         equ     3               ; there is such a link already (or it is still closing)
NR_NOTHING      equ     5               ; "as the command line said": it said nothing
NR_NONE         equ     6               ; stop: there is no such link
WM_QUERYEND     equ     0011h
WM_ENDSESSION   equ     0016h
WH_CALLWNDPROC  equ     4

; the buffer Windows Sockets is given (ours, with a selector, as cap_buf's)
WL_BYTES        equ     8000h
WL_NAME         equ     0               ; "WINSOCK.DLL"
WL_ONE          equ     20h             ; a 1, or a length
WL_TV           equ     28h             ; no time at all
WL_ADDR         equ     30h             ; an address: family, port, four bytes, eight more
WL_WSET         equ     40h             ; a set of sockets: count, then the sockets
WL_DATA         equ     100h            ; what WSAStartup tells (400 bytes)
WL_HOST         equ     300h            ; the peer's name
WL_ESET         equ     340h
WL_RX           equ     400h            ; what came in
WL_RXMAX        equ     1000h
WL_TX           equ     1400h           ; what is to go out
WL_TXMAX        equ     6800h
WL_QRY          equ     7C00h           ; a question for the name server (256 bytes): its length, then it
WL_ANS          equ     7D00h           ; and its answer (768)
WL_ANSMAX       equ     300h

; our state
WL_OFF          equ     0
WL_LOAD         equ     1               ; WINSOCK.DLL is to be loaded and started
WL_NAME_ST      equ     2               ; the peer's name is to be looked up
WL_SOCK         equ     3               ; a socket is to be made: listen, or connect
WL_LISTEN       equ     4
WL_DIAL         equ     5
WL_UP           equ     6
WL_REST         equ     7               ; until wl_until, then again
WL_NAMEW        equ     8               ; the name is being looked up: the answer is awaited
WL_NAMEC        equ     9               ; ... the name server is being connected to

NET_ID          equ     0C0DFh          ; Windows 3.1: our message's wParam
WS_N            equ     15
WS_Startup      equ     0
WS_socket       equ     1
WS_ioctl        equ     2
WS_bind         equ     3
WS_listen       equ     4
WS_accept       equ     5
WS_connect      equ     6
WS_peername     equ     7
WS_recv         equ     8
WS_send         equ     9
WS_close        equ     10
WS_error        equ     11
WS_setopt       equ     12
WS_sockname     equ     13
WS_cleanup      equ     14

ws      macro   fn
        mov     eax, fn
        call    ws_call
        endm
apush   macro   value                   ; an argument (a word), left to right as the call is written
        mov     eax, value
        call    wl_push
        endm
apushw  macro   var
        movzx   eax, word ptr var
        call    wl_push
        endm

;----------------------------------------------------------------------
_LDATA  segment

ws_ord          dw      115, 23, 12, 2, 13, 1, 4, 5, 16, 19, 3, 111, 21, 6, 116
ws_dll          db      'WINSOCK.DLL', 0
rg_tcp          db      'System\CurrentControlSet\Services\VxD\MSTCP', 0
rg_ns           db      'NameServer', 0
rg_dhcp         db      'System\CurrentControlSet\Services\VxD\DHCP\DhcpInfo0'
rg_dhcpn        db      '0', 0
rg_opt          db      'OptionInfo', 0
s31_shell       db      'Progman', 0
s31_mod         db      'WINSOCK', 0
s31_ini         db      'TRUMPWSK.INI', 0
s31_sec         db      'Trumpet Winsock', 0
s31_key         db      'dns', 0
s31_sys         db      'SYSTEM.INI', 0
s31_sec2        db      'DNS', 0
s31_key2        db      'DNSServers', 0
ws_line1        db      'SYSLOP '
ws_line2        db      ' LINK comrade', 13, 10
                align   4
ws_fn           dd      WS_N dup (0)            ; each entry: offset, selector
wl_lin          dd      0                       ; the buffer
wl_sel          dd      0                       ; and its selector
wl_hinst        dd      0
wl_u            dd      0FFFFh                  ; the socket a name is asked with
wl_dns          dd      0                       ; the name server
wl_hk           dd      0
wl_rgn          dd      0
wl_rgt          dd      0
wl_qn           dd      0                       ; the question's length
wl_an           dd      0                       ; bytes of answer so far
                align   4
wl_rg           db      256 dup (0)
wl_s            dd      0FFFFh                  ; the socket that listens
wl_c            dd      0FFFFh                  ; the connection
wl_rxn          dd      0
wl_txn          dd      0
wl_timer        dd      0
wl_fast         dd      0                       ; the millisecond's time-out (wl_more)
wl_until        dd      0
wl_upat         dd      0                       ; when the connection came up
wl_hot          dd      0                       ; when bytes last moved
wl_peer         dd      0
wl_looks        dd      0                       ; (for finding faults) looks, bytes in and out, frames dropped
wl_in           dd      0
wl_out          dd      0
wl_lost         dd      0
wl_aerr         dd      0                       ; accept's last error
wl_port         dw      0
wl_mode         db      0
wl_st           db      WL_OFF
wl_asked        db      0                       ; application time is asked for
wl_busy         db      0
wl_started      db      0                       ; WSAStartup is done
wl_moved        db      0
wl_last         db      0                       ; (for finding faults) the last call made
wl_gen          db      0
wl_evq          db      0                       ; the event that calls the resident part is set
wl_rxwas        dd      0                       ; what had come in when recv() was called
wl_pump         db      0                       ; the resident part has a stream to send: it is called when there is room
wl_inask        db      0                       ; wl_more is asking
wl_sync         db      0                       ; and was answered inside the asking
wl_mark         db      0                       ; (for finding faults) how far the last look got
                align   4
wl_crs          dd      0                       ; Windows 3.1: the program's registers, for a call
wl_task         dd      0                       ; ... the program whose time is borrowed (a task)
wl_cb31         dd      0                       ; ... net_cb as a program sees it
wl_askt         dd      0                       ; ... when its time was asked for
wl_31           db      0                       ; this is Windows 3.1
wl_rt           db      0                       ; the link was asked for by a command (OP_WIN_NET)
wl_shutq        db      0                       ; 1: everything is to be closed at the next look, and the link is off
wl_ending       db      0                       ; Windows 3.1: Windows was asked to end (wl_q31)
wl_savedok      db      0
wl_inq          db      0                       ; inside wl_q31
                align   4
wl_hk31         dd      0                       ; Windows 3.1: the hook on the borrowed program's messages
wl_hkcb         dd      0                       ; ... wl_q31 as a program sees it
wl_rxat         dd      0                       ; when bytes last came in
wl_saved        db      BLK_NBYTES dup (0)      ; the block's network part as the command line left it
                align   4
wl_ap           dd      offset wl_args+WL_ARGS  ; where the next argument goes: downwards, as a stack
wl_args         db      WL_ARGS dup (0)
                align   4

_LDATA  ends

;----------------------------------------------------------------------
_LTEXT  segment

; Tell the resident part how the link stands: AL = WNS_.  Its block is in
; every VM's memory; the system VM's view of it is used.
wl_note proc near
        push    esi
        push    ebx
        mov     esi, blk_lin
        or      esi, esi
        jz      wn_ret
        mov     ebx, sys_vm
        add     esi, [ebx+CB_High_Linear]
        mov     [esi+BLK_NSTATE], al
wn_ret: pop     ebx
        pop     esi
        ret
wl_note endp

; AX = Windows' error number, for the resident part's status.
wl_err  proc near
        push    esi
        push    ebx
        mov     esi, blk_lin
        or      esi, esi
        jz      we_ret
        mov     ebx, sys_vm
        add     esi, [ebx+CB_High_Linear]
        mov     [esi+BLK_NERR], ax
we_ret: pop     ebx
        pop     esi
        ret
wl_err  endp

; Device_Init, after the resident part's block is found: was the network
; left to us?  EBX = the system VM.
wl_init proc near
        pushad
        mov     esi, blk_lin
        or      esi, esi
        jz      wi_ret
        add     esi, [ebx+CB_High_Linear]
        cmp     byte ptr [esi+BLK_NRT], 0       ; a command's settings from a Windows that did not end as it
        je      wi_0                            ; should: they went with it
        push    edi
        lea     edi, [esi+BLK_NFIRST]
        mov     ecx, BLK_NBYTES
        xor     eax, eax
        cld
        rep     stosb
        pop     edi
wi_0:   mov     al, [esi+BLK_NET]
        or      al, al
        jz      wi_ret
        mov     byte ptr wl_mode, al
        mov     ax, [esi+BLK_NPORT]
        mov     wl_port, ax
        mov     eax, [esi+BLK_NPEER]
        mov     wl_peer, eax
        cmp     vmm_ver, 0400h
        jae     wi_95
        mov     byte ptr wl_31, 1               ; Windows 3.1: with whatever WINSOCK.DLL it was given
wi_95:
        mov     byte ptr wl_st, WL_LOAD
        mov     eax, 3000
        call    wl_arm
        mov     al, WNS_WAIT
wi_say: call    wl_note
wi_ret: popad
        ret
wl_init endp

; System_Exit.  The sockets go with Windows.
wl_exit proc near
        push    esi
        mov     byte ptr wl_st, WL_OFF
        mov     byte ptr wl_mode, 0
        mov     byte ptr wl_shutq, 0
        call    wl_unrt
        xor     al, al
        call    wl_note
        mov     esi, wl_timer
        or      esi, esi
        jz      wx_1
        VxDcall VMM_Cancel_Time_Out
        mov     wl_timer, 0
wx_1:   mov     esi, wl_fast
        or      esi, esi
        jz      wx_2
        VxDcall VMM_Cancel_Time_Out
        mov     wl_fast, 0
wx_2:   pop     esi
        ret
wl_exit endp

; Have wl_tick called in EAX ms, if no such call is set.
wl_arm  proc near
        cmp     wl_timer, 0
        jne     wa_ret
        push    esi
        push    edx
        xor     edx, edx
        mov     esi, offset wl_tick
        VxDcall VMM_Set_Global_Time_Out
        mov     wl_timer, esi
        pop     edx
        pop     esi
wa_ret: ret
wl_arm  endp

; Ask for a program's own time, if it is not asked for already.
wl_ask  proc near
        cmp     byte ptr wl_asked, 0
        jne     wk_ret
        cmp     byte ptr wl_31, 0
        je      wk_95
        mov     byte ptr wl_asked, 1            ; Windows 3.1: a message to a program, posted from an event
        pushad
        VxDcall VMM_Get_System_Time
        mov     wl_askt, eax
        mov     esi, offset wl_post31
        call    sys_event
        popad
        ret
wk_95:
        mov     byte ptr wl_asked, 1            ; (before asking: the answer can come inside the asking)
        push    0
        push    0
        push    0
        push    offset wl_appy
        VxDcall SHELL_CallAtAppyTime
        add     esp, 16
        or      eax, eax
        jnz     wk_ret
        mov     byte ptr wl_asked, 0            ; Windows is not that far yet
wk_ret: ret
wl_ask  endp

; The same from inside that time itself (wl_appy, while bytes are moving).
; Windows may then call wl_appy at once, inside the asking - while it starts
; it does - and that must not go on to ask again from there (it did, to no
; end, and Windows stopped): wl_appy only notes it, and a time-out of a
; millisecond does the asking.
wl_more proc near
        mov     byte ptr wl_inask, 1
        call    wl_ask
        mov     byte ptr wl_inask, 0
        cmp     byte ptr wl_sync, 0
        je      wo_ret
        mov     byte ptr wl_sync, 0
        cmp     wl_fast, 0
        jne     wo_ret
        push    esi
        push    edx
        mov     eax, 1
        xor     edx, edx
        mov     esi, offset wl_soon
        VxDcall VMM_Set_Global_Time_Out
        mov     wl_fast, esi
        pop     edx
        pop     esi
wo_ret: ret
wl_more endp

wl_soon proc near
        mov     wl_fast, 0
        cmp     byte ptr wl_st, WL_OFF
        je      wq_ret
        call    wl_ask
wq_ret: ret
wl_soon endp

; The time-out.
wl_tick proc near
        mov     wl_timer, 0
        cmp     byte ptr wl_st, WL_OFF
        je      wt_ret
        cmp     byte ptr wl_31, 0
        je      wt_ask
        cmp     byte ptr wl_asked, 0
        je      wt_ask
        VxDcall VMM_Get_System_Time             ; Windows 3.1: the program did not get to our message (busy,
        sub     eax, wl_askt                    ; or gone): ask again after a while
        cmp     eax, 3000
        jb      wt_ask
        mov     byte ptr wl_asked, 0
wt_ask:
        call    wl_ask
        mov     eax, 20
        cmp     byte ptr wl_st, WL_UP
        je      wlt_1
        mov     eax, 100
        cmp     byte ptr wl_st, WL_LISTEN
        je      wlt_1
        cmp     byte ptr wl_st, WL_DIAL
        je      wlt_1
        cmp     byte ptr wl_st, WL_NAMEW
        je      wlt_1
        cmp     byte ptr wl_st, WL_NAMEC
        je      wlt_1
        mov     eax, 500
wlt_1:   call    wl_arm
wt_ret: ret
wl_tick endp

; Windows 95: application time.  A C procedure: (ref, flags).
wl_appy proc near
        push    ebx
        push    esi
        push    edi
        push    ebp
        mov     byte ptr wl_asked, 0
        cmp     byte ptr wl_inask, 0            ; called from inside our own asking (wl_more): not from
        je      wy_in                           ; here
        mov     byte ptr wl_sync, 1
        jmp     wy_ret
wy_in:  cmp     byte ptr wl_st, WL_OFF
        je      wy_ret
        cmp     byte ptr wl_busy, 0
        jne     wy_ret
        cmp     cap_busy, 0                     ; a picture or a list is being made: next time
        jne     wy_ret
        call    wl_look
wy_ret: pop     ebp
        pop     edi
        pop     esi
        pop     ebx
        ret
wl_appy endp

; One look: what is to go out, the sockets, what came in.  In application
; time (Windows 95), or inside a program's own time in nested execution
; (Windows 3.1, net_cb).
wl_look proc near
        mov     byte ptr wl_busy, 1
        mov     byte ptr wl_moved, 0
        inc     wl_looks
        VxDcall VMM_Get_Cur_VM_Handle
        cmp     byte ptr wl_shutq, 0            ; told to stop (OP_WIN_NET): everything closed, and off
        je      wy_go
        mov     al, 1
        call    wl_shut
        mov     byte ptr wl_shutq, 0
        mov     byte ptr wl_st, WL_OFF
        mov     byte ptr wl_mode, 0
        mov     byte ptr wl_ending, 0
        call    wl_unrt
        mov     byte ptr wl_busy, 0
        ret
wy_go:
        cmp     byte ptr wl_st, WL_LOAD         ; WINSOCK.DLL, loaded
        jne     wy_0
        cmp     wl_hinst, 0
        jne     wy_0
        mov     byte ptr wl_mark, 24
        cmp     byte ptr wl_31, 0
        je      wy_l95
        call    wl_load31
        jmp     wy_l
wy_l95: push    offset ws_dll
        VxDcall SHELL_LoadLibrary
        add     esp, 4
wy_l:
        mov     byte ptr wl_mark, 25
        or      eax, eax
        jnz     wy_00
        inc     eax                             ; (0: "out of memory"; kept apart from "not tried")
wy_00:  mov     wl_hinst, eax
wy_0:   cmp     wl_txn, 0                       ; what is to go out
        je      wy_1
        call    wl_send
wy_1:   call    wl_step                         ; the sockets: what came in
        cmp     wl_rxn, 0                       ; the resident part is to fetch it and answer: called
        jne     wy_2                            ; from an event (wl_ev), not from here (it takes nested
        cmp     byte ptr wl_pump, 0             ; execution, which application time does not allow)
        je      wy_3                            ; (or a stream of its has more, and there is room for two
        cmp     byte ptr wl_st, WL_UP           ; pieces)
        jne     wy_3
        cmp     wl_txn, WL_TXMAX-2400h
        ja      wy_3
wy_2:   cmp     byte ptr wl_evq, 0
        jne     wy_3
        mov     byte ptr wl_evq, 1
        mov     esi, offset wl_ev
        call    sys_event
wy_3:
        mov     byte ptr wl_busy, 0
        cmp     byte ptr wl_moved, 0
        je      wy_5
        VxDcall VMM_Get_System_Time
        mov     wl_hot, eax
wy_5:   cmp     byte ptr wl_st, WL_UP           ; bytes moved a moment ago: look again at once
        jne     wo_done
        VxDcall VMM_Get_System_Time
        sub     eax, wl_hot
        cmp     eax, 60
        ja      wo_done
        call    wl_more
wo_done:
        ret
wl_look endp

; ---------------------------------------------------------------- Windows 3.1
; There is no "application time" there, and no service that calls a library
; for a device.  The same is had as the pictures have it (w16.inc): a
; WM_TIMER message with a procedure's address is posted to a program, whose
; DispatchMessage calls it - net_cb, a call-back into here - and from inside
; that call WINSOCK.DLL's entries are called by nested execution, in a real
; program's own time, which is what Windows Sockets expects.  Sockets belong
; to the program that started Windows Sockets, so it is always the same
; program: Program Manager if it is there, else whichever was running; when
; it is gone, another is taken and the link starts over.

; The program whose time is borrowed -> ESI = its task, 0 = none.  Inside
; nested execution, EBP = the registers.  Not just "whichever is running":
; that may be a program that cannot take it (Trumpet's TCPMAN, which is
; running most of the time, faulted when a list was made in its time), and
; Windows Sockets wants its calls from one and the same program.  So:
; Program Manager, found by its window's class; kept while it lives; the
; running program only when there is no Program Manager.
w31_host proc near
        mov     esi, wl_task
        or      esi, esi
        jz      h3_find
        cmp     word ptr fn_tab[F_IsTask*8+6], 0
        je      h3_find
        wpushi  esi
        w16     F_IsTask
        or      ax, ax
        jnz     h3_ret
h3_find:
        cmp     wl_sel, 0
        je      h3_cur
        cmp     word ptr fn_tab[F_FindWindow*8+6], 0
        je      h3_cur
        cmp     word ptr fn_tab[F_GetWindowTask*8+6], 0
        je      h3_cur
        mov     esi, wl_lin                     ; "Progman", where a program can read it
        mov     eax, dword ptr s31_shell
        mov     [esi+WL_NAME+10h], eax
        mov     eax, dword ptr s31_shell+4
        mov     [esi+WL_NAME+14h], eax
        wpushw  wl_sel                          ; FindWindow("Progman", 0)
        wpushi  WL_NAME+10h
        wpushi  0
        wpushi  0
        w16     F_FindWindow
        or      ax, ax
        jz      h3_cur
        movzx   eax, ax
        VxDcall VMM_Simulate_Push
        w16     F_GetWindowTask
        or      ax, ax
        jnz     h3_got
h3_cur: w16     F_GetCurrentTask
h3_got: movzx   esi, ax
        cmp     esi, wl_task
        je      h3_ret
        mov     wl_task, esi                    ; another program: what the old one had is gone with it
        cmp     byte ptr wl_st, WL_OFF
        je      h3_ret
        mov     byte ptr wl_started, 0
        mov     wl_hinst, 0
        mov     wl_hk31, 0
        mov     wl_s, 0FFFFh
        mov     wl_c, 0FFFFh
        mov     wl_u, 0FFFFh
        mov     wl_rxn, 0
        mov     wl_txn, 0
        mov     byte ptr wl_st, WL_LOAD
h3_ret: ret
w31_host endp

; The event (EBX = the system VM, EBP = its registers): post the message.
wl_post31 proc near
        cmp     byte ptr wl_st, WL_OFF
        je      p3_no
        cmp     cap_busy, 0
        jne     p3_no
        cmp     byte ptr wl_busy, 0
        jne     p3_no
        call    w16_ok
        jc      p3_no
        cmp     word ptr fn_tab[F_LoadLibrary*8+6], 0   ; (the entries this takes)
        je      p3_no
        cmp     word ptr fn_tab[F_GetProcAddress*8+6], 0
        je      p3_no
        cmp     word ptr fn_tab[F_IsTask*8+6], 0
        je      p3_no
        cmp     wl_cb31, 0
        jne     p3_1
        xor     edx, edx
        mov     esi, offset net_cb
        VxDcall VMM_Allocate_PM_Call_Back
        jc      p3_no
        mov     wl_cb31, eax
p3_1:   call    wl_mem
        jc      p3_no
        sub     esp, CR_SIZE
        mov     edi, esp
        VxDcall VMM_Save_Client_State
        VxDcall VMM_Begin_Nest_Exec
        call    w31_host
        or      esi, esi
        jz      p3_2
        wpushi  esi                             ; PostAppMessage(task, WM_TIMER, id, procedure)
        wpushi  WM_TIMER
        wpushi  NET_ID
        wpushw  wl_cb31+2
        wpushw  wl_cb31
        w16     F_PostAppMessage
        movzx   esi, ax
p3_2:   VxDcall VMM_End_Nest_Exec
        push    esi
        lea     esi, [esp+4]
        VxDcall VMM_Restore_Client_State
        pop     esi
        add     esp, CR_SIZE
        or      esi, esi
        jnz     p3_ret
p3_no:  mov     byte ptr wl_asked, 0
p3_ret: ret
wl_post31 endp

; The program's DispatchMessage calls this (EBX = the VM, EBP = its
; registers): a timer procedure, (window, message, id, time).
net_cb  proc near
        mov     byte ptr wl_asked, 0
        cmp     byte ptr wl_st, WL_OFF
        je      nc_ret
        cmp     byte ptr wl_busy, 0
        jne     nc_ret
        cmp     cap_busy, 0
        jne     nc_ret
        sub     esp, CR_SIZE
        mov     edi, esp
        VxDcall VMM_Save_Client_State
        VxDcall VMM_Begin_Nest_Exec
        mov     wl_crs, ebp
        w16     F_GetCurrentTask                ; only in the program the sockets belong to
        movzx   eax, ax
        cmp     eax, wl_task
        jne     nc_1
        call    wl_look
        mov     ebp, wl_crs
nc_1:   VxDcall VMM_End_Nest_Exec
        mov     esi, esp
        VxDcall VMM_Restore_Client_State
        add     esp, CR_SIZE
nc_ret: mov     eax, TICK_ARGS
        VxDcall VMM_Simulate_Far_Ret_N
        ret
net_cb  endp

; LoadLibrary("WINSOCK.DLL") -> EAX = the module (below 32: no).  Without
; Windows' own "cannot find" box when there is none.
wl_load31 proc near
        push    ebp
        push    esi
        push    edi
        mov     ebp, wl_crs
        call    wl_mem
        jc      l3_no
        mov     edi, wl_lin
        mov     eax, dword ptr ws_dll
        mov     [edi+WL_NAME], eax
        mov     eax, dword ptr ws_dll+4
        mov     [edi+WL_NAME+4], eax
        mov     eax, dword ptr ws_dll+8
        mov     [edi+WL_NAME+8], eax
        wpushi  8001h                           ; no boxes for a file that is not there
        w16     F_SetErrorMode
        movzx   edi, ax
        wpushw  wl_sel
        wpushi  WL_NAME
        w16     F_LoadLibrary
        movzx   esi, ax
        wpushi  edi
        w16     F_SetErrorMode
        mov     eax, esi
        jmp     l3_ret
l3_no:  mov     eax, 8
l3_ret: pop     edi
        pop     esi
        pop     ebp
        ret
wl_load31 endp

; Entry EAX of ws_fn, the arguments given: by nested execution.
ws_call31 proc near
        push    ecx
        push    edx
        push    esi
        push    ebp
        mov     byte ptr wl_last, al
        mov     esi, eax
        mov     ebp, wl_crs
        mov     edx, offset wl_args+WL_ARGS
c3_1:   cmp     edx, wl_ap
        jbe     c3_2
        sub     edx, 2
        movzx   eax, word ptr [edx]
        VxDcall VMM_Simulate_Push
        jmp     c3_1
c3_2:   mov     wl_ap, offset wl_args+WL_ARGS
        mov     edx, ws_fn[esi*4]
        mov     ecx, edx
        shr     ecx, 16
        movzx   edx, dx
        VxDcall VMM_Simulate_Far_Call
        VxDcall VMM_Resume_Exec
        movzx   eax, word ptr [ebp+CR_EDX]
        shl     eax, 16
        mov     ax, [ebp+CR_EAX]
        pop     ebp
        pop     esi
        pop     edx
        pop     ecx
        ret
ws_call31 endp

; Windows 3.1's name server -> EAX, 0 = none known.  Trumpet Winsock keeps
; it in TRUMPWSK.INI beside its WINSOCK.DLL ("dns="), Microsoft's TCP/IP-32
; in SYSTEM.INI ([DNS] DNSServers=).  The strings a program must be able to
; read go into the answer's room in our buffer.
S3_SEC  equ     WL_ANS
S3_KEY  equ     WL_ANS+20h
S3_NUL  equ     WL_ANS+3Fh
S3_FILE equ     WL_ANS+40h
S3_OUT  equ     WL_ANS+100h
wl_put31 proc near                              ; ESI -> a string, EDI = where in the buffer
        push    eax
        add     edi, wl_lin
pu_1:   mov     al, [esi]
        mov     [edi], al
        inc     esi
        inc     edi
        or      al, al
        jnz     pu_1
        pop     eax
        ret
wl_put31 endp
wl_ini31 proc near                              ; the strings are in place: read it -> EAX
        wpushw  wl_sel
        wpushi  S3_SEC
        wpushw  wl_sel
        wpushi  S3_KEY
        wpushw  wl_sel
        wpushi  S3_NUL
        wpushw  wl_sel
        wpushi  S3_OUT
        wpushi  60
        wpushw  wl_sel
        wpushi  S3_FILE
        w16     F_GetPrivateProfileStr
        mov     esi, wl_lin
        add     esi, S3_OUT
        mov     byte ptr [esi+60], 0
i3_1:   cmp     byte ptr [esi], ' '
        jne     i3_2
        inc     esi
        jmp     i3_1
i3_2:   call    wl_dotted
        ret
wl_ini31 endp
wl_server31 proc near
        push    ebp
        push    esi
        push    edi
        mov     ebp, wl_crs
        xor     eax, eax
        cmp     word ptr fn_tab[F_GetPrivateProfileStr*8+6], 0
        je      s3_ret
        mov     edi, wl_lin
        mov     byte ptr [edi+S3_NUL], 0
        cmp     word ptr fn_tab[F_GetModuleFileName*8+6], 0
        je      s3_ms
        wpushw  wl_hinst                        ; where WINSOCK.DLL is: its TRUMPWSK.INI is beside it
        wpushw  wl_sel
        wpushi  S3_FILE
        wpushi  100
        w16     F_GetModuleFileName
        movzx   ecx, ax
        jecxz   s3_ms
        mov     edi, wl_lin
        add     edi, S3_FILE
s3_1:   cmp     byte ptr [edi+ecx-1], '\'
        je      s3_2
        dec     ecx
        jnz     s3_1
s3_2:   mov     esi, offset s31_ini
        lea     edi, [ecx+S3_FILE]
        call    wl_put31
        mov     esi, offset s31_sec
        mov     edi, S3_SEC
        call    wl_put31
        mov     esi, offset s31_key
        mov     edi, S3_KEY
        call    wl_put31
        call    wl_ini31
        or      eax, eax
        jnz     s3_ret
s3_ms:  mov     esi, offset s31_sys
        mov     edi, S3_FILE
        call    wl_put31
        mov     esi, offset s31_sec2
        mov     edi, S3_SEC
        call    wl_put31
        mov     esi, offset s31_key2
        mov     edi, S3_KEY
        call    wl_put31
        call    wl_ini31
s3_ret: pop     edi
        pop     esi
        pop     ebp
        ret
wl_server31 endp

; The event: the resident part fetches what came in (as often as it takes
; some), and what it answered goes out at the next look, asked for at once.
; EBX = the system VM.
wl_ev   proc near
        mov     byte ptr wl_evq, 0
        mov     ecx, 4
        cmp     wl_rxn, 0                       ; nothing came in, but a stream has more to send
        jne     wv_1
        cmp     byte ptr wl_pump, 0
        je      wv_2
        call    wl_tsr
        jmp     wv_2
wv_1:   mov     eax, wl_rxn
        or      eax, eax
        jz      wv_2
        push    eax
        push    ecx
        call    wl_tsr
        pop     ecx
        pop     eax
        cmp     eax, wl_rxn                     ; none taken (it is busy): at the next look
        je      wv_2
        loop    wv_1
wv_2:   cmp     wl_txn, 0
        je      wv_3
        call    wl_ask
wv_3:   ret
wl_ev   endp

; Call the resident part (its entry for events, isr.asm win_event_stub): a
; far call in V86 mode.  It asks back for what came in (do_link).  EBX = VM.
wl_tsr  proc near
        mov     esi, blk_lin
        or      esi, esi
        jz      ws_ret
        add     esi, [ebx+CB_High_Linear]
        mov     eax, [esi+BLK_EVT]
        or      eax, eax
        jz      ws_ret
        sub     esp, CR_SIZE
        mov     edi, esp
        VxDcall VMM_Save_Client_State
        VxDcall VMM_Begin_Nest_V86_Exec
        mov     esi, blk_lin
        add     esi, [ebx+CB_High_Linear]
        movzx   ecx, word ptr [esi+BLK_EVT+2]
        movzx   edx, word ptr [esi+BLK_EVT]
        VxDcall VMM_Simulate_Far_Call
        VxDcall VMM_Resume_Exec
        VxDcall VMM_End_Nest_Exec
        mov     esi, esp
        VxDcall VMM_Restore_Client_State
        add     esp, CR_SIZE
ws_ret: ret
wl_tsr  endp

; OP_WIN_LINK, from the resident part only.
;   no payload:  -> what came in on our connection, as much as there is room for
;   a payload:   a frame to send on it
; EDX -> payload, ECX = its length, EDI -> answer, EBP = room.  Returns EAX =
; the answer's length, -1 = the network was not left to us.
do_link proc near
        cmp     byte ptr wl_mode, 0
        je      dl_no
        cmp     wl_lin, 0
        je      dl_no
        cld
        push    esi                             ; a stream is being sent: the resident part wants to be
        mov     esi, vf_blk                     ; called whenever there is room for more of it
        mov     al, [esi+RQ_WANT]
        mov     wl_pump, al
        pop     esi
        call    dl_room
        or      ecx, ecx
        jz      dl_pull
        cmp     byte ptr wl_st, WL_UP           ; nobody there to send it to
        jne     dl_lost
        mov     eax, wl_txn
        add     eax, ecx
        cmp     eax, WL_TXMAX
        ja      dl_lost
        push    esi
        push    edi
        mov     esi, edx
        mov     edi, wl_lin
        add     edi, WL_TX
        add     edi, wl_txn
        rep     movsb
        pop     edi
        pop     esi
        mov     wl_txn, eax
        call    dl_room
        xor     eax, eax
        ret
; Tell the resident part what the send buffer has free (its block, RQ_ROOM).
dl_room: push    eax
        push    esi
        mov     eax, WL_TXMAX
        sub     eax, wl_txn
        cmp     byte ptr wl_st, WL_UP
        je      dr_1
        xor     eax, eax
dr_1:   mov     esi, vf_blk
        mov     [esi+RQ_ROOM], ax
        pop     esi
        pop     eax
        ret
dl_lost:
        inc     wl_lost
        xor     eax, eax
        ret
dl_pull:
        ; Whole frames only, as many as there is room for: the resident part
        ; may be parsing them in what its serial link's buffer has free (a
        ; link begun by a command has no buffer of its own there), where a
        ; half frame cannot stay.  A frame: [AAh or ABh][type][id:2][length:2]
        ; [payload][sum: 1 byte after AAh, 2 after ABh].  What is no frame
        ; is dropped.
        push    esi
        push    ebx
        push    edx
        mov     esi, wl_lin
        add     esi, WL_RX
        xor     ebx, ebx                        ; EBX = how far in, EDX = bytes handed over
        xor     edx, edx
dp_1:   mov     ecx, wl_rxn
        sub     ecx, ebx
        jbe     dp_9
        mov     al, [esi+ebx]
        cmp     al, 0AAh
        je      dp_2
        cmp     al, 0ABh
        je      dp_2
dp_sk:  inc     ebx
        jmp     dp_1
dp_2:   cmp     ecx, 6
        jb      dp_half
        movzx   eax, word ptr [esi+ebx+4]
        cmp     eax, WL_RXMAX-16
        ja      dp_sk
        add     eax, 7
        cmp     byte ptr [esi+ebx], 0ABh
        jne     dp_3
        inc     eax
dp_3:   cmp     eax, ecx
        ja      dp_half
        mov     ecx, ebp
        sub     ecx, edx
        cmp     eax, ecx                        ; no room for it now: next time
        ja      dp_9
        push    esi
        push    edi
        add     esi, ebx
        add     edi, edx
        mov     ecx, eax
        cld
        rep     movsb
        pop     edi
        pop     esi
        add     edx, eax
        add     ebx, eax
        jmp     dp_1
dp_half:
        or      ebx, ebx                        ; half a frame: its rest is awaited - for three seconds,
        jnz     dp_9                            ; then it was none (its first byte goes)
        or      edx, edx
        jnz     dp_9
        VxDcall VMM_Get_System_Time
        sub     eax, wl_rxat
        cmp     eax, 3000
        jb      dp_9
        inc     ebx
dp_9:   mov     ecx, wl_rxn                     ; what was handed over or dropped goes, the rest moves down
        sub     ecx, ebx
        jae     dp_a
        xor     ecx, ecx
dp_a:   mov     wl_rxn, ecx
        or      ebx, ebx
        jz      dp_b
        push    edi
        mov     edi, esi
        add     esi, ebx
        cld
        rep     movsb
        pop     edi
dp_b:   mov     eax, edx
        pop     edx
        pop     ebx
        pop     esi
        ret
dl_no:  mov     eax, -1
        ret
do_link endp

; An argument for the next call: AX.
wl_push proc near
        push    edi
        mov     edi, wl_ap
        sub     edi, 2
        mov     [edi], ax
        mov     wl_ap, edi
        pop     edi
        ret
wl_push endp

; Call entry EAX of ws_fn with the arguments given (apush).  Application time
; only.  Returns EAX = its DX:AX.
ws_call proc near
        cmp     byte ptr wl_31, 0
        jne     ws_call31
        push    ecx
        push    edx
        mov     byte ptr wl_last, al
        mov     edx, wl_ap
        mov     ecx, offset wl_args+WL_ARGS
        sub     ecx, edx
        push    edx
        push    ecx
        push    dword ptr ws_fn[eax*4]
        push    0
        VxDcall SHELL_CallDll
        add     esp, 16
        mov     wl_ap, offset wl_args+WL_ARGS
        pop     edx
        pop     ecx
        ret
ws_call endp

; Our buffer, with a selector a 16-bit program can use.  Carry: none.
wl_mem  proc near
        cmp     wl_sel, 0
        jne     wm_have
        cmp     wl_lin, 0
        jne     wm_sel
        push    0
        push    WL_BYTES
        VxDcall VMM_HeapAllocate
        add     esp, 8
        or      eax, eax
        jz      wm_no
        mov     wl_lin, eax
wm_sel: mov     eax, wl_lin
        mov     edx, eax
        shl     edx, 16
        or      edx, WL_BYTES-1                 ; low: base 0-15, limit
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
        jz      wm_no
        mov     wl_sel, eax
wm_have:
        clc
        ret
wm_no:  stc
        ret
wl_mem  endp

; Try again in EAX ms.
wl_pause proc near
        push    eax
        VxDcall VMM_Get_System_Time
        pop     ecx
        add     eax, ecx
        mov     wl_until, eax
        mov     byte ptr wl_st, WL_REST
        ret
wl_pause endp

; ESI = a socket: its calls are to come back at once.
wl_nowait proc near
        mov     edi, wl_lin
        mov     dword ptr [edi+WL_ONE], 1
        apush   esi                             ; ioctlsocket(s, FIONBIO, &1)
        apush   8004h
        apush   667Eh
        apushw  wl_sel
        apush   WL_ONE
        ws      WS_ioctl
        ret
wl_nowait endp

; The address at WL_ADDR: EAX = the four bytes, the port is ours.
wl_setaddr proc near
        mov     edi, wl_lin
        mov     word ptr [edi+WL_ADDR], 2
        mov     [edi+WL_ADDR+4], eax
        mov     ax, wl_port
        xchg    al, ah
        mov     [edi+WL_ADDR+2], ax
        xor     eax, eax
        mov     [edi+WL_ADDR+8], eax
        mov     [edi+WL_ADDR+12], eax
        ret
wl_setaddr endp

; The connection is there (wl_c).
wl_isup proc near
        mov     esi, wl_c
        call    wl_nowait
        mov     edi, wl_lin
        mov     dword ptr [edi+WL_ONE], 32767
        apush   wl_c                            ; setsockopt(c, SOL_SOCKET, SO_RCVBUF, &32767, 2): room for
        apush   0FFFFh                          ; the pieces of a written stream that are on their way
        apush   1002h                           ; (Windows 95's own 8 KB filled up with four of them, and
        apushw  wl_sel                          ; the link stalled)
        apush   WL_ONE
        apush   2
        ws      WS_setopt
        mov     edi, wl_lin
        mov     dword ptr [edi+WL_ONE], 1
        apush   wl_c                            ; setsockopt(c, IPPROTO_TCP, TCP_NODELAY, &1, 2): an
        apush   6                               ; answer leaves at once
        apush   1
        apushw  wl_sel
        apush   WL_ONE
        apush   2
        ws      WS_setopt
        mov     edi, wl_lin
        mov     dword ptr [edi+WL_ONE], 16
        apush   wl_c                            ; getsockname(c, &address, &16): this PC's address
        apushw  wl_sel
        apush   WL_ADDR
        apushw  wl_sel
        apush   WL_ONE
        ws      WS_sockname
        mov     edi, wl_lin
        mov     eax, [edi+WL_ADDR+4]
        mov     esi, blk_lin
        mov     ecx, sys_vm
        add     esi, [ecx+CB_High_Linear]
        mov     [esi+BLK_NIP], eax
        inc     byte ptr wl_gen
        mov     al, byte ptr wl_gen
        mov     [esi+BLK_NGEN], al
        xor     eax, eax
        mov     wl_rxn, eax
        mov     wl_txn, eax
        VxDcall VMM_Get_System_Time
        mov     wl_upat, eax
        mov     wl_hot, eax
        mov     byte ptr wl_st, WL_UP
        mov     al, WNS_UP
        call    wl_note
        cmp     byte ptr wl_mode, 2             ; connected out, with a pairing code: the gateway's line first
        jne     wu_ret
        mov     esi, blk_lin
        mov     ecx, sys_vm
        add     esi, [ecx+CB_High_Linear]
        cmp     byte ptr [esi+BLK_NID], 0
        je      wu_ret
        push    esi
        mov     edi, wl_lin
        add     edi, WL_TX
        mov     esi, offset ws_line1
        mov     ecx, 7
        cld
        rep     movsb
        pop     esi
        add     esi, BLK_NID
        mov     ecx, 11
wu_1:   lodsb
        or      al, al
        jz      wu_2
        stosb
        loop    wu_1
wu_2:   mov     esi, offset ws_line2
        mov     ecx, 15
        rep     movsb
        sub     edi, wl_lin
        sub     edi, WL_TX
        mov     wl_txn, edi
wu_ret: ret
wl_isup endp

; The connection is gone (or never came): close it.  Listening goes on;
; connecting out starts again after a rest.
wl_drop proc near
        mov     eax, wl_c
        cmp     eax, 0FFFFh
        je      wd_1
        apush   eax
        ws      WS_close
wd_1:   mov     wl_c, 0FFFFh
        xor     eax, eax
        mov     wl_pump, al
        mov     wl_rxn, eax
        mov     wl_txn, eax
        cmp     byte ptr wl_mode, 1
        jne     wd_2
        mov     byte ptr wl_st, WL_LISTEN
        mov     al, WNS_LISTEN
        call    wl_note
        ret
wd_2:   mov     al, WNS_DIAL
        call    wl_note
        VxDcall VMM_Get_System_Time             ; hung up on soon after it answered (a pairing code
        sub     eax, wl_upat                    ; refused): no hurry
        cmp     eax, 10000
        mov     eax, 5000
        ja      wd_3
        mov     eax, 30000
wd_3:   call    wl_pause
        ret
wl_drop endp

; The name server's answer at WL_ANS+2, ECX bytes -> EAX = the first address in
; it (as its bytes came), 0 = none.
wl_answer proc near
        push    ebx
        push    edx
        push    esi
        mov     esi, wl_lin
        add     esi, WL_ANS+2
        xor     eax, eax
        cmp     word ptr [esi], 0DEC0h          ; our number
        jne     an_ret
        test    byte ptr [esi+3], 0Fh           ; refused, or no such name
        jnz     an_ret
        movzx   edx, word ptr [esi+6]           ; answers in it
        xchg    dl, dh
        or      edx, edx
        jz      an_ret
        mov     ebx, 12
        call    an_name                         ; past the question: its name, kind and class
        jc      an_ret
        add     ebx, 4
an_1:   call    an_name                         ; an answer: name, kind:2, class:2, time:4, length:2, data
        jc      an_ret
        lea     eax, [ebx+10]
        cmp     eax, ecx
        ja      an_no
        mov     ax, [esi+ebx+8]
        xchg    al, ah
        movzx   eax, ax                         ; EAX = its data's length
        cmp     word ptr [esi+ebx], 0100h       ; an address (kind 1)
        jne     an_2
        cmp     eax, 4
        jne     an_2
        lea     eax, [ebx+14]
        cmp     eax, ecx
        ja      an_no
        mov     eax, [esi+ebx+10]
        jmp     an_ret
an_2:   lea     ebx, [ebx+eax+10]
        dec     edx
        jnz     an_1
an_no:  xor     eax, eax
an_ret: pop     esi
        pop     edx
        pop     ebx
        ret
; EBX = where a name starts -> EBX past it; carry if it runs out of the answer
an_name: cmp     ebx, ecx
        jae     an_bad
        movzx   eax, byte ptr [esi+ebx]
        or      eax, eax
        jz      an_end
        cmp     eax, 0C0h                       ; "the rest is at...": two bytes, and that ends it
        jae     an_ptr
        lea     ebx, [ebx+eax+1]
        jmp     an_name
an_ptr: inc     ebx
an_end: inc     ebx
        cmp     ebx, ecx
        ja      an_bad
        clc
        ret
an_bad: xor     eax, eax
        stc
        ret
wl_answer endp

; The name server Windows uses -> EAX (as its bytes go on the wire), 0 = none
; known.  From the registry: MSTCP's NameServer ("a.b.c.d,..."), or option 6
; of what DHCP's leases keep (DhcpInfo00.., OptionInfo: kind, length, data).
wl_server proc near
        cmp     byte ptr wl_31, 0
        jne     wl_server31
        push    ebx
        push    esi
        push    edi
        mov     edx, offset rg_tcp
        mov     ecx, offset rg_ns
        call    wl_regget
        jc      sv_dhcp
        mov     esi, offset wl_rg
        call    wl_dotted
        or      eax, eax
        jnz     sv_ret
sv_dhcp:
        mov     byte ptr rg_dhcpn, '0'
sv_1:   mov     edx, offset rg_dhcp
        mov     ecx, offset rg_opt
        call    wl_regget                       ; -> EAX = bytes there
        jc      sv_3
        mov     esi, offset wl_rg
        lea     edi, [esi+eax]
sv_2:   lea     eax, [esi+2]
        cmp     eax, edi
        ja      sv_3
        movzx   eax, byte ptr [esi+1]           ; this option's length
        cmp     byte ptr [esi], 0FFh
        je      sv_3
        cmp     byte ptr [esi], 6
        jne     sv_2a
        cmp     eax, 4
        jb      sv_2a
        lea     ebx, [esi+6]
        cmp     ebx, edi
        ja      sv_3
        mov     eax, [esi+2]
        or      eax, eax
        jnz     sv_ret
        jmp     sv_3
sv_2a:  lea     esi, [esi+eax+2]
        jmp     sv_2
sv_3:   inc     byte ptr rg_dhcpn
        cmp     byte ptr rg_dhcpn, '7'
        jbe     sv_1
        xor     eax, eax
sv_ret: pop     edi
        pop     esi
        pop     ebx
        ret
wl_server endp

; EDX -> a key's name under HKEY_LOCAL_MACHINE, ECX -> a value's name: the
; value into wl_rg (255 bytes at most, a zero after it).  Returns EAX = its
; length; carry if it is not there.
wl_regget proc near
        push    ebx
        mov     ebx, ecx
        push    offset wl_hk
        push    edx
        push    HKLM
        VxDcall VMM_RegOpenKey
        add     esp, 12
        or      eax, eax
        jnz     rg_no
        mov     wl_rgn, 255
        push    offset wl_rgn
        push    offset wl_rg
        push    offset wl_rgt
        push    0
        push    ebx
        push    dword ptr wl_hk
        VxDcall VMM_RegQueryValueEx
        add     esp, 24
        push    eax
        push    dword ptr wl_hk
        VxDcall VMM_RegCloseKey
        add     esp, 4
        pop     eax
        or      eax, eax
        jnz     rg_no
        mov     eax, wl_rgn
        cmp     eax, 255
        ja      rg_no
        mov     byte ptr wl_rg[eax], 0
        pop     ebx
        clc
        ret
rg_no:  pop     ebx
        stc
        ret
wl_regget endp

; ESI -> "a.b.c.d" -> EAX = the four bytes in that order, 0 if it is not one.
wl_dotted proc near
        push    ebx
        push    ecx
        push    edx
        xor     ebx, ebx                        ; the address so far
        mov     ecx, 4
dt_1:   xor     edx, edx
        xor     eax, eax
        mov     al, [esi]
        cmp     al, '0'
        jb      dt_no
        cmp     al, '9'
        ja      dt_no
dt_2:   mov     al, [esi]
        cmp     al, '0'
        jb      dt_3
        cmp     al, '9'
        ja      dt_3
        imul    edx, 10
        sub     al, '0'
        add     edx, eax
        inc     esi
        cmp     edx, 255
        ja      dt_no
        jmp     dt_2
dt_3:   shrd    ebx, edx, 8                     ; this byte in at the top: the first ends up lowest
        dec     ecx
        jz      dt_ok
        cmp     al, '.'
        jne     dt_no
        inc     esi
        jmp     dt_1
dt_ok:  mov     eax, ebx
        pop     edx
        pop     ecx
        pop     ebx
        ret
dt_no:  xor     eax, eax
        pop     edx
        pop     ecx
        pop     ebx
        ret
wl_dotted endp

; One look at the sockets.  In application time.
wl_step proc near
        movzx   eax, byte ptr wl_st
        cmp     al, WL_LOAD
        je      st_load
        cmp     al, WL_NAME_ST
        je      st_name
        cmp     al, WL_SOCK
        je      st_sock
        cmp     al, WL_LISTEN
        je      st_listen
        cmp     al, WL_DIAL
        je      st_dial
        cmp     al, WL_UP
        je      st_up
        cmp     al, WL_NAMEW
        je      st_namew
        cmp     al, WL_NAMEC
        je      st_namec
        cmp     al, WL_REST
        jne     st_ret
        VxDcall VMM_Get_System_Time
        sub     eax, wl_until
        js      st_ret
        mov     al, WL_SOCK
        cmp     byte ptr wl_started, 0
        jne     st_r1
        mov     al, WL_LOAD
st_r1:  mov     byte ptr wl_st, al
st_ret: ret

; --- WINSOCK.DLL: loaded, its entries found, started
st_load:
        mov     byte ptr wl_mark, 20
        call    wl_mem
        jc      st_later
        mov     byte ptr wl_mark, 22
        movzx   eax, word ptr wl_hinst          ; loaded before this look (wl_appy), or not there
        cmp     eax, 32
        jae     st_l3
        call    wl_err
        mov     wl_hinst, 0
        jmp     st_nosock
st_l3:  xor     esi, esi                        ; its entries, by number
st_l4:  cmp     byte ptr wl_31, 0
        je      st_l495
        push    ebp                             ; Windows 3.1: GetProcAddress(module, 0:number)
        mov     ebp, wl_crs
        wpushw  wl_hinst
        wpushi  0
        movzx   eax, word ptr ws_ord[esi*2]
        VxDcall VMM_Simulate_Push
        w16     F_GetProcAddress
        pop     ebp
        jmp     st_l4a
st_l495:
        movzx   eax, word ptr ws_ord[esi*2]
        push    eax
        movzx   eax, word ptr wl_hinst
        push    eax
        VxDcall SHELL_GetProcAddress
        add     esp, 8
st_l4a:
        or      eax, eax
        jz      st_nosock
        mov     ws_fn[esi*4], eax
        inc     esi
        cmp     esi, WS_N
        jb      st_l4
        mov     byte ptr wl_mark, 27
        apush   0101h                           ; WSAStartup(1.1, &data)
        apushw  wl_sel
        apush   WL_DATA
        ws      WS_Startup
        or      ax, ax
        jz      st_l5
        call    wl_err
        jmp     st_nosock
st_l5:  mov     byte ptr wl_started, 1
        mov     byte ptr wl_mark, 28
        call    wl_hook31
        cmp     byte ptr wl_mode, 2             ; (listening is said once the socket listens, st_sock: a
        jne     st_l6                           ; bridge told so a moment early was refused)
        mov     al, WNS_DIAL
        call    wl_note
st_l6:  mov     byte ptr wl_st, WL_SOCK
        ret
st_later:
        mov     eax, 2000
        call    wl_pause
        ret
st_nosock:                                      ; no TCP/IP in this Windows (yet): look again now and then
        mov     al, WNS_NOSOCK
        call    wl_note
        mov     eax, 30000
        call    wl_pause
        ret

; --- the peer's name.  Not through Windows Sockets' own lookups: they wait
;     for the answer (the one that "answers later" does its waiting in the
;     program that asked), Windows Sockets lets other programs run meanwhile,
;     and a call from application time does not survive that - select and
;     the lookup both stopped Windows.  So the device asks the name server
;     itself: the server Windows was told (MSTCP's NameServer) or got from
;     DHCP (option 6 in what it keeps of the lease), both in the registry.
;     Over TCP, with the same calls the link itself uses and that never
;     wait (a datagram's sendto does: it hung here).
st_name:
        call    wl_server
        mov     wl_dns, eax
        or      eax, eax
        jnz     st_n1
        mov     eax, 1                          ; (error "1": no name server known)
        call    wl_err
        jmp     st_n9
st_n1:  apush   2                               ; socket(AF_INET, SOCK_STREAM, 0)
        apush   1
        apush   0
        ws      WS_socket
        movzx   esi, ax
        cmp     esi, 0FFFFh
        je      st_n8
        mov     wl_u, esi
        call    wl_nowait
        ; the question: its length, then number, "recursion wanted", one
        ; question; the name as counted labels; its address (1), on the
        ; Internet (1)
        mov     edi, wl_lin
        add     edi, WL_QRY+2
        mov     dword ptr [edi], 0001DEC0h      ; C0 DE, 01 00
        mov     dword ptr [edi+4], 00000100h    ; 00 01, 00 00
        mov     dword ptr [edi+8], 0
        add     edi, 12
        mov     esi, blk_lin
        mov     ecx, sys_vm
        add     esi, [ecx+CB_High_Linear]
        add     esi, BLK_NHOST
        mov     ecx, 47
        cld
st_n2:  mov     edx, edi                        ; EDX -> this label's count
        inc     edi
        xor     ah, ah
st_n3:  lodsb
        or      al, al
        jz      st_n4
        cmp     al, '.'
        je      st_n4
        stosb
        inc     ah
        loop    st_n3
        xor     al, al
st_n4:  mov     [edx], ah
        or      al, al
        jz      st_n5
        jecxz   st_n5
        loop    st_n2
st_n5:  cmp     byte ptr [edx], 0               ; (a name that ends in a dot: its last label is the root)
        je      st_n6
        mov     byte ptr [edi], 0
        inc     edi
st_n6:  mov     dword ptr [edi], 01000100h      ; 00 01, 00 01
        add     edi, 4
        sub     edi, wl_lin
        sub     edi, WL_QRY+2
        mov     eax, edi
        mov     edx, wl_lin
        xchg    al, ah
        mov     [edx+WL_QRY], ax
        add     edi, 2
        mov     wl_qn, edi
        mov     edi, wl_lin
        mov     word ptr [edi+WL_ADDR], 2
        mov     word ptr [edi+WL_ADDR+2], 3500h ; port 53
        mov     eax, wl_dns
        mov     [edi+WL_ADDR+4], eax
        xor     eax, eax
        mov     [edi+WL_ADDR+8], eax
        mov     [edi+WL_ADDR+12], eax
        apush   wl_u                            ; connect(u, &the name server, 16)
        apushw  wl_sel
        apush   WL_ADDR
        apush   16
        ws      WS_connect
        or      ax, ax
        jz      st_n7
        ws      WS_error
        cmp     ax, 10035
        jne     st_n8a
st_n7:  VxDcall VMM_Get_System_Time
        add     eax, 8000
        mov     wl_until, eax
        mov     wl_an, 0
        mov     byte ptr wl_st, WL_NAMEC
        mov     al, WNS_DIAL
        call    wl_note
        ret
st_n8:  ws      WS_error
st_n8a: call    wl_err
st_n9:  mov     eax, wl_u
        cmp     eax, 0FFFFh
        je      st_n9a
        apush   eax
        ws      WS_close
        mov     wl_u, 0FFFFh
st_n9a: mov     al, WNS_NONAME
        call    wl_note
        mov     eax, 30000
        call    wl_pause
        ret

; connected to the name server?  Then the question goes.
st_namec:
        mov     edi, wl_lin
        mov     dword ptr [edi+WL_ONE], 16
        apush   wl_u                            ; getpeername(u, &address, &16)
        apushw  wl_sel
        apush   WL_WSET
        apushw  wl_sel
        apush   WL_ONE
        ws      WS_peername
        or      ax, ax
        jnz     st_nt
        apush   wl_u                            ; send(u, question, its length, 0)
        apushw  wl_sel
        apush   WL_QRY
        apush   wl_qn
        apush   0
        ws      WS_send
        cmp     ax, word ptr wl_qn
        jne     st_n8
        mov     byte ptr wl_st, WL_NAMEW
        ret

; the answer: its length, then the answer
st_namew:
        mov     ecx, WL_ANSMAX
        sub     ecx, wl_an
        jbe     st_nw8
        mov     esi, wl_an
        add     esi, WL_ANS
        apush   wl_u                            ; recv(u, room, its size, 0)
        apushw  wl_sel
        apush   esi
        apush   ecx
        apush   0
        ws      WS_recv
        movzx   eax, ax
        or      eax, eax
        jz      st_nw8                          ; closed before it was all there
        cmp     eax, 0FFFFh
        je      st_nw5
        add     eax, wl_an
        mov     wl_an, eax
        cmp     eax, 2
        jb      st_nwr
        mov     edi, wl_lin
        mov     cx, [edi+WL_ANS]
        xchg    cl, ch
        movzx   ecx, cx                         ; ECX = the answer's length
        sub     eax, 2
        cmp     eax, ecx
        jb      st_nwr                          ; not all there yet
        cmp     ecx, 12
        jb      st_nw8
        call    wl_answer                       ; -> EAX = the address, 0 = none in it
        or      eax, eax
        jz      st_nw8
        mov     wl_peer, eax
        apush   wl_u
        ws      WS_close
        mov     wl_u, 0FFFFh
        mov     byte ptr wl_st, WL_SOCK
        ret
st_nw5: ws      WS_error
        cmp     ax, 10035
        jne     st_n8a
st_nt:  VxDcall VMM_Get_System_Time             ; nothing yet: for eight seconds in all
        sub     eax, wl_until
        js      st_nwr
st_nw8: mov     eax, 2                          ; (error "2": the name server gave no address for it)
        call    wl_err
        jmp     st_n9
st_nwr: ret

; --- a socket: to listen on, or to connect with
st_sock:
        cmp     byte ptr wl_mode, 2
        jne     st_s0
        cmp     wl_peer, 0                      ; by name: looked up first (and again each time)
        jne     st_s0
        mov     byte ptr wl_st, WL_NAME_ST
        ret
st_s0:  apush   2                               ; socket(AF_INET, SOCK_STREAM, 0)
        apush   1
        apush   0
        ws      WS_socket
        movzx   esi, ax
        cmp     esi, 0FFFFh
        jne     st_s1
        ws      WS_error                        ; no socket to be had: Windows Sockets is there, TCP/IP is not
        call    wl_err
        mov     byte ptr wl_started, 0          ; (started anew at the next try: it may have been closed)
        jmp     st_nosock
st_s1:  push    esi
        call    wl_nowait
        pop     esi
        cmp     byte ptr wl_mode, 2
        je      st_out
        mov     wl_s, esi
        mov     edi, wl_lin
        mov     dword ptr [edi+WL_ONE], 1
        apush   wl_s                            ; setsockopt(s, SOL_SOCKET, SO_REUSEADDR, &1, 2)
        apush   0FFFFh
        apush   4
        apushw  wl_sel
        apush   WL_ONE
        apush   2
        ws      WS_setopt
        xor     eax, eax
        call    wl_setaddr
        apush   wl_s                            ; bind(s, &address, 16)
        apushw  wl_sel
        apush   WL_ADDR
        apush   16
        ws      WS_bind
        or      ax, ax
        jnz     st_s9
        apush   wl_s                            ; listen(s, 1)
        apush   1
        ws      WS_listen
        or      ax, ax
        jnz     st_s9
        mov     byte ptr wl_st, WL_LISTEN
        mov     al, WNS_LISTEN
        call    wl_note
        ret
st_s9:  ws      WS_error
        call    wl_err
        apush   wl_s
        ws      WS_close
        mov     wl_s, 0FFFFh
        mov     eax, 5000
        call    wl_pause
        ret
st_out: mov     wl_c, esi
        mov     eax, wl_peer
        call    wl_setaddr
        apush   wl_c                            ; connect(c, &address, 16): "would wait" is the usual answer
        apushw  wl_sel
        apush   WL_ADDR
        apush   16
        ws      WS_connect
        or      ax, ax
        jz      st_o2
        ws      WS_error
        cmp     ax, 10035
        je      st_o1
        call    wl_err
        mov     wl_upat, 0
        call    wl_drop
        ret
st_o1:  VxDcall VMM_Get_System_Time
        add     eax, 10000
        mov     wl_until, eax
        mov     byte ptr wl_st, WL_DIAL
        mov     al, WNS_DIAL
        call    wl_note
        ret
st_o2:  call    wl_isup
        ret

; --- listening: has somebody come?
st_listen:
        call    wl_accept
        ret

; --- connecting: is it there, or refused?
st_dial:
        ; Not select: it is one of the calls that may wait, Windows Sockets
        ; then lets other programs run, and that stopped Windows.  Nor
        ; getsockopt's SO_ERROR for a connection refused: asked of a refused
        ; socket it ended Windows.  So: connected once it has a peer; given
        ; up after ten seconds.
        mov     edi, wl_lin
        mov     dword ptr [edi+WL_ONE], 16
        apush   wl_c                            ; getpeername(c, &address, &16): there is one once connected
        apushw  wl_sel
        apush   WL_WSET
        apushw  wl_sel
        apush   WL_ONE
        ws      WS_peername
        or      ax, ax
        jz      st_d1
st_dw:  VxDcall VMM_Get_System_Time
        sub     eax, wl_until
        js      st_d0
        jmp     st_d9
st_d0:  ret
st_d1:  call    wl_isup
        ret
st_d9:  VxDcall VMM_Get_System_Time
        sub     eax, 20000                      ; (so that the rest is the short one)
        mov     wl_upat, eax
        call    wl_drop
        ret

; --- connected: what came in
st_up:  cmp     byte ptr wl_mode, 1             ; a bridge that comes again takes the old one's place
        jne     st_u0
        test    byte ptr wl_looks, 7
        jnz     st_u0
        call    wl_accept
st_u0:  mov     ecx, WL_RXMAX
        sub     ecx, wl_rxn
        jbe     st_u9
        mov     esi, wl_rxn
        mov     wl_rxwas, esi
        add     esi, WL_RX
        apush   wl_c                            ; recv(c, room, its size, 0)
        apushw  wl_sel
        apush   esi
        apush   ecx
        apush   0
        ws      WS_recv
        movzx   eax, ax
        or      eax, eax
        jz      st_u8                           ; the other side closed
        cmp     eax, 0FFFFh
        je      st_u5
        ; Windows Sockets lets events and this VM's interrupts through while
        ; it works, and the resident part may have fetched frames meanwhile
        ; (do_link): what was here moved down, and what recv() brought lies
        ; where the end was when it was called.  Down with it too - or the
        ; next frame has a hole, fails its CRC and is never answered (seen as
        ; soon as frames came without waiting for answers: a stream's pieces).
        mov     ecx, wl_rxwas
        cmp     ecx, wl_rxn
        je      st_u1
        push    eax
        mov     esi, wl_lin
        add     esi, WL_RX
        mov     edi, esi
        add     esi, ecx
        add     edi, wl_rxn
        mov     ecx, eax
        cld
        rep     movsb
        pop     eax
st_u1:  add     wl_rxn, eax
        add     wl_in, eax
        mov     byte ptr wl_moved, 1
        VxDcall VMM_Get_System_Time
        mov     wl_rxat, eax
        ret
st_u5:  ws      WS_error
        cmp     ax, 10035                       ; nothing there now
        je      st_u9
        call    wl_err
st_u8:  call    wl_drop
st_u9:  ret
wl_step endp

; Take a connection, if one waits at the socket that listens.
wl_accept proc near
        apush   wl_s                            ; accept(s, 0, 0)
        apush   0
        apush   0
        apush   0
        apush   0
        ws      WS_accept
        movzx   esi, ax
        cmp     esi, 0FFFFh
        jne     wla_0
        ws      WS_error                        ; "would wait" is the usual answer
        mov     wl_aerr, eax
        cmp     ax, 10093                       ; Windows Sockets is not started any more, or its network is
        je      wla_gone                        ; down, or the socket is no socket: the program that is the
        cmp     ax, 10050                       ; TCP/IP was closed (Trumpet's TCPMAN).  Start over, now
        je      wla_gone                        ; and then
        cmp     ax, 10038
        je      wla_gone
        ret
wla_gone:
        call    wl_err
        mov     byte ptr wl_started, 0
        mov     wl_s, 0FFFFh
        mov     wl_c, 0FFFFh
        mov     al, WNS_NOSOCK
        call    wl_note
        mov     eax, 120000                     ; somebody closed it, most likely by hand: not back in a moment
        call    wl_pause
        ret
wla_0:
        push    esi
        mov     eax, wl_c
        cmp     eax, 0FFFFh
        je      wla_1
        apush   eax
        ws      WS_close
wla_1:   pop     esi
        mov     wl_c, esi
        call    wl_isup
wc_ret: ret
wl_accept endp

; What is to go out.  In application time.
wl_send proc near
        cmp     byte ptr wl_st, WL_UP
        jne     sn_none
        mov     ecx, wl_txn
        or      ecx, ecx
        jz      sn_ret
        cmp     ecx, 4000h
        jbe     sn_1
        mov     ecx, 4000h
sn_1:   apush   wl_c                            ; send(c, bytes, count, 0)
        apushw  wl_sel
        apush   WL_TX
        apush   ecx
        apush   0
        ws      WS_send
        movzx   eax, ax
        cmp     eax, 0FFFFh
        je      sn_err
        or      eax, eax
        jz      sn_ret
        add     wl_out, eax
        mov     byte ptr wl_moved, 1
        mov     ecx, wl_txn
        sub     ecx, eax
        mov     wl_txn, ecx
        jz      sn_ret
        mov     esi, wl_lin                     ; the rest moves down
        add     esi, WL_TX
        mov     edi, esi
        add     esi, eax
        cld
        rep     movsb
        ret
sn_err: ws      WS_error
        cmp     ax, 10035
        je      sn_ret
        call    wl_err
        call    wl_drop
        ret
sn_none:
        mov     wl_txn, 0
sn_ret: ret
wl_send endp

; Everything closed and Windows Sockets let go of.  In a look (or wl_q31):
; where its calls can be made.  AL = 1: the hook on the borrowed program
; goes too (not from inside that hook).
wl_shut proc near
        push    esi
        push    edi
        push    ebx
        mov     bl, al
        cmp     byte ptr wl_started, 0
        je      sh_3
        mov     eax, wl_c
        cmp     eax, 0FFFFh
        je      sh_0
        apush   eax
        ws      WS_close
sh_0:   mov     eax, wl_s
        cmp     eax, 0FFFFh
        je      sh_1
        apush   eax
        ws      WS_close
sh_1:   mov     eax, wl_u
        cmp     eax, 0FFFFh
        je      sh_2
        apush   eax
        ws      WS_close
sh_2:   ws      WS_cleanup                      ; WSACleanup()
sh_3:   cmp     byte ptr wl_31, 0
        je      sh_95
        or      bl, bl
        jz      sh_4
        cmp     wl_hk31, 0
        je      sh_4
        push    ebp
        mov     ebp, wl_crs
        wpushw  wl_hk31+2
        wpushw  wl_hk31
        w16     F_UnhookWindowsHookEx
        pop     ebp
        mov     wl_hk31, 0
sh_4:   movzx   eax, word ptr wl_hinst
        cmp     eax, 32
        jb      sh_5
        cmp     word ptr fn_tab[F_FreeLibrary*8+6], 0
        je      sh_5
        push    ebp
        mov     ebp, wl_crs
        VxDcall VMM_Simulate_Push               ; FreeLibrary(module)
        w16     F_FreeLibrary
        pop     ebp
        jmp     sh_5
sh_95:  movzx   eax, word ptr wl_hinst
        cmp     eax, 32
        jb      sh_5
        push    eax
        VxDcall SHELL_FreeLibrary
        add     esp, 4
sh_5:   mov     byte ptr wl_started, 0
        mov     wl_hinst, 0
        mov     wl_c, 0FFFFh
        mov     wl_s, 0FFFFh
        mov     wl_u, 0FFFFh
        xor     eax, eax
        mov     wl_rxn, eax
        mov     wl_txn, eax
        pop     ebx
        pop     edi
        pop     esi
        ret
wl_shut endp

; A command's settings go and the command line's are back in the resident
; part's block (after a stop, and when Windows ends).  The state it shows:
; "stopped" if the command line asked for a link, else none.
wl_unrt proc near
        push    esi
        push    edi
        push    ecx
        push    ebx
        mov     byte ptr wl_rt, 0
        mov     edi, blk_lin
        or      edi, edi
        jz      ur_ret
        mov     ebx, sys_vm
        add     edi, [ebx+CB_High_Linear]
        cmp     byte ptr wl_savedok, 0
        je      ur_1
        push    edi
        add     edi, BLK_NFIRST
        mov     esi, offset wl_saved
        mov     ecx, BLK_NBYTES
        cld
        rep     movsb
        pop     edi
ur_1:   mov     byte ptr [edi+BLK_NRT], 0
        mov     dword ptr [edi+BLK_NIP], 0
        mov     byte ptr [edi+BLK_NSTATE], 0
        cmp     byte ptr [edi+BLK_NET], 0
        je      ur_ret
        mov     byte ptr [edi+BLK_NSTATE], WNS_STOPPED
ur_ret: pop     ebx
        pop     ecx
        pop     edi
        pop     esi
        ret
wl_unrt endp

; OP_WIN_NET: the link through Windows' TCP/IP, begun and ended by a command.
;   [0]                                   how it stands
;   [1][0]                                begin it as the command line said (after a stop)
;   [1][1 listen][port:2][0:4][n][pairing code][0]
;   [1][2 connect][port:2][peer:4, 0: by name][n][pairing code][m][name]
;   [2]                                   end it
; -> [NR_][how: 0 none, 1 the command line's, 2 a command's][1 listen, 2 connect][state: WNS_]
;    [Windows' error:2][this PC's address:4][port:2][peer:4]
; A command's link lasts until it is ended or Windows is: then what the
; command line said holds again.  EDX -> payload, ECX = its length, EDI ->
; answer.
do_net  proc near
        push    esi
        push    ebx
        push    ebp
        xor     ebp, ebp                        ; EBP = the answer's first byte
        mov     esi, blk_lin
        or      esi, esi
        jz      nq_bad
        mov     ebx, sys_vm
        add     esi, [ebx+CB_High_Linear]       ; ESI -> the resident part's block
        or      ecx, ecx
        jz      nq_say
        mov     al, [edx]
        or      al, al
        jz      nq_say
        cmp     al, 2
        je      nq_stop
        cmp     al, 1
        jne     nq_bad
        ; --- begin
        cmp     ecx, 2
        jb      nq_bad
        cmp     byte ptr wl_shutq, 0
        jne     nq_have
        cmp     byte ptr wl_mode, 0
        jne     nq_have
        cmp     byte ptr wl_savedok, 0          ; what the command line said is kept, once
        jne     nq_1
        push    esi
        push    edi
        push    ecx
        add     esi, BLK_NFIRST
        mov     edi, offset wl_saved
        mov     ecx, BLK_NBYTES
        cld
        rep     movsb
        pop     ecx
        pop     edi
        pop     esi
        mov     byte ptr wl_saved+BLK_NSTATE-BLK_NFIRST, 0
        mov     byte ptr wl_saved+BLK_NRT-BLK_NFIRST, 0
        mov     byte ptr wl_savedok, 1
nq_1:   mov     al, [edx+1]
        or      al, al
        jnz     nq_new
        call    wl_unrt                         ; as the command line said
        cmp     byte ptr [esi+BLK_NET], 0
        je      nq_nothing
        jmp     nq_go
nq_new: cmp     al, 2
        ja      nq_bad
        cmp     ecx, 9
        jb      nq_bad
        push    edi
        push    ecx
        lea     edi, [esi+BLK_NFIRST]
        mov     ecx, BLK_NBYTES
        xor     eax, eax
        cld
        rep     stosb
        pop     ecx
        pop     edi
        mov     al, [edx+1]
        mov     [esi+BLK_NET], al
        mov     ax, [edx+2]
        mov     [esi+BLK_NPORT], ax
        mov     eax, [edx+4]
        mov     [esi+BLK_NPEER], eax
        movzx   eax, byte ptr [edx+8]           ; the pairing code
        cmp     eax, 11
        ja      nq_undo
        lea     ebx, [eax+10]
        cmp     ebx, ecx
        ja      nq_undo
        push    esi
        push    edi
        push    ecx
        lea     edi, [esi+BLK_NID]
        lea     esi, [edx+9]
        mov     ecx, eax
        rep     movsb
        pop     ecx
        pop     edi
        pop     esi
        movzx   eax, byte ptr [edx+ebx-1]       ; the peer's name
        cmp     eax, 47
        ja      nq_undo
        push    eax
        add     eax, ebx
        cmp     eax, ecx
        pop     eax
        ja      nq_undo
        push    esi
        push    edi
        push    ecx
        lea     edi, [esi+BLK_NHOST]
        lea     esi, [edx+ebx]
        mov     ecx, eax
        rep     movsb
        pop     ecx
        pop     edi
        pop     esi
        cmp     byte ptr [esi+BLK_NET], 2       ; connect: to whom?
        jne     nq_2
        cmp     dword ptr [esi+BLK_NPEER], 0
        jne     nq_2
        cmp     byte ptr [esi+BLK_NHOST], 0
        je      nq_undo
nq_2:   cmp     word ptr [esi+BLK_NPORT], 0
        je      nq_undo
        mov     byte ptr [esi+BLK_NRT], 1
        mov     byte ptr wl_rt, 1
nq_go:  mov     al, [esi+BLK_NET]
        mov     byte ptr wl_mode, al
        mov     ax, [esi+BLK_NPORT]
        mov     wl_port, ax
        mov     eax, [esi+BLK_NPEER]
        mov     wl_peer, eax
        mov     word ptr [esi+BLK_NERR], 0
        mov     byte ptr wl_31, 0
        cmp     vmm_ver, 0400h
        jae     nq_3
        mov     byte ptr wl_31, 1
nq_3:   mov     byte ptr wl_ending, 0
        mov     byte ptr wl_st, WL_LOAD
        mov     byte ptr [esi+BLK_NSTATE], WNS_WAIT
        mov     eax, 100
        call    wl_arm
        jmp     nq_say
nq_undo:
        call    wl_unrt
        mov     byte ptr [esi+BLK_NSTATE], 0
        cmp     byte ptr [esi+BLK_NET], 0
        je      nq_bad
        mov     byte ptr [esi+BLK_NSTATE], WNS_STOPPED
        jmp     nq_bad
        ; --- end
nq_stop:
        cmp     byte ptr wl_mode, 0
        je      nq_none
        mov     byte ptr wl_shutq, 1
        cmp     byte ptr wl_st, WL_OFF          ; (nothing to close: off at once)
        jne     nq_s1
        mov     byte ptr wl_shutq, 0
        mov     byte ptr wl_mode, 0
        call    wl_unrt
        jmp     nq_say
nq_s1:  mov     eax, 20
        call    wl_arm
        jmp     nq_say
nq_none:
        mov     ebp, NR_NONE
        jmp     nq_say
nq_nothing:
        mov     ebp, NR_NOTHING
        jmp     nq_say
nq_have:
        mov     ebp, NR_HAVE
        jmp     nq_say
nq_bad: mov     ebp, NR_BAD
nq_say: mov     eax, ebp
        mov     [edi], al
        xor     eax, eax
        mov     [edi+1], eax
        mov     [edi+5], eax
        mov     [edi+9], eax
        mov     [edi+12], eax
        or      esi, esi
        jz      nq_ret
        cmp     blk_lin, 0
        je      nq_ret
        mov     al, 2
        cmp     byte ptr [esi+BLK_NRT], 0
        jne     nq_h
        mov     al, 1
        cmp     byte ptr [esi+BLK_NET], 0
        jne     nq_h
        xor     al, al
nq_h:   mov     [edi+1], al
        mov     al, [esi+BLK_NET]
        mov     [edi+2], al
        mov     al, [esi+BLK_NSTATE]
        mov     [edi+3], al
        mov     ax, [esi+BLK_NERR]
        mov     [edi+4], ax
        mov     eax, [esi+BLK_NIP]
        mov     [edi+6], eax
        mov     ax, [esi+BLK_NPORT]
        mov     [edi+10], ax
        mov     eax, [esi+BLK_NPEER]
        mov     [edi+12], eax
nq_ret: mov     eax, 16
        pop     ebp
        pop     ebx
        pop     esi
        ret
do_net  endp

; Windows 3.1: a hook on the messages sent to the program whose time is
; borrowed.  When Windows is being left that program is asked first whether
; it may end (WM_QUERYENDSESSION: Program Manager is where one leaves
; Windows), before the program that is the TCP/IP (Trumpet's TCPMAN) is
; asked - and that one puts a question on the screen, and holds Windows up
; until it is answered, if a program still has its Windows Sockets open.
; So ours are closed there and then, in that very call.  If Windows is not
; left after all (WM_ENDSESSION says so) the link starts again.
; In nested execution in that program's time (st_load).
wl_hook31 proc near
        cmp     byte ptr wl_31, 0
        je      hk_ret
        cmp     wl_hk31, 0
        jne     hk_ret
        cmp     word ptr fn_tab[F_SetWindowsHookEx*8+6], 0
        je      hk_ret
        cmp     word ptr fn_tab[F_CallNextHookEx*8+6], 0
        je      hk_ret
        cmp     wl_hkcb, 0
        jne     hk_1
        push    esi
        push    edx
        xor     edx, edx
        mov     esi, offset wl_q31
        VxDcall VMM_Allocate_PM_Call_Back
        pop     edx
        pop     esi
        jc      hk_ret
        mov     wl_hkcb, eax
hk_1:   push    ebp
        mov     ebp, wl_crs
        wpushi  WH_CALLWNDPROC                  ; SetWindowsHookEx(kind, procedure, owner, the program)
        wpushw  wl_hkcb+2
        wpushw  wl_hkcb
        wpushw  mod_sel+MOD_USER*4
        wpushw  wl_task
        w16     F_SetWindowsHookEx
        pop     ebp
        mov     wl_hk31, eax
hk_ret: ret
wl_hook31 endp

; The hook: (code, wParam, lParam -> [lParam:4][wParam:2][message:2][window:2]).
; EBX = the VM, EBP = its registers.
wl_q31  proc near
        push    0
        movzx   eax, word ptr [ebp+CR_SS]
        push    eax
        push    ebx
        VxDcall VMM_SelectorMapFlat
        add     esp, 12
        xor     ecx, ecx
        cmp     eax, -1
        je      q3_ret
        movzx   edx, word ptr [ebp+CR_ESP]
        lea     esi, [eax+edx]                  ; [return:4][lParam:4][wParam:2][code:2]
        cmp     wl_hk31, 0
        je      q3_ret
        cmp     byte ptr wl_inq, 0
        jne     q3_ret
        mov     byte ptr wl_inq, 1
        push    esi
        test    word ptr [esi+10], 8000h
        jnz     q3_next
        mov     eax, [esi+4]
        call    far_lin
        jz      q3_next
        movzx   edx, word ptr [eax+6]           ; the message
        movzx   eax, word ptr [eax+4]           ; its wParam
        cmp     edx, WM_QUERYEND
        je      q3_ask
        cmp     edx, WM_ENDSESSION
        jne     q3_next
        or      eax, eax                        ; Windows is not left after all: again in a moment
        jnz     q3_next
        cmp     byte ptr wl_ending, 0
        je      q3_next
        mov     byte ptr wl_ending, 0
        cmp     byte ptr wl_st, WL_OFF
        je      q3_next
        mov     eax, 3000
        call    wl_pause
        jmp     q3_next
q3_ask: cmp     byte ptr wl_st, WL_OFF
        je      q3_next
        cmp     byte ptr wl_ending, 0
        jne     q3_next
        cmp     byte ptr wl_busy, 0             ; (inside a call of ours: nothing can be closed from here)
        jne     q3_next
        mov     byte ptr wl_ending, 1
        mov     byte ptr wl_busy, 1
        sub     esp, CR_SIZE
        mov     edi, esp
        VxDcall VMM_Save_Client_State
        VxDcall VMM_Begin_Nest_Exec
        push    wl_crs
        mov     wl_crs, ebp
        xor     al, al
        call    wl_shut
        pop     wl_crs
        VxDcall VMM_End_Nest_Exec
        mov     esi, esp
        VxDcall VMM_Restore_Client_State
        add     esp, CR_SIZE
        mov     byte ptr wl_busy, 0
        mov     eax, 60000                      ; if nothing more is heard: again after a minute
        call    wl_pause
        mov     al, WNS_WAIT
        call    wl_note
q3_next:
        pop     esi
        sub     esp, CR_SIZE
        mov     edi, esp
        VxDcall VMM_Save_Client_State
        VxDcall VMM_Begin_Nest_Exec
        wpushw  wl_hk31+2                       ; CallNextHookEx(hook, code, wParam, lParam)
        wpushw  wl_hk31
        wpushw  [esi+10]
        wpushw  [esi+8]
        wpushw  [esi+6]
        wpushw  [esi+4]
        w16     F_CallNextHookEx
        mov     ecx, eax
        VxDcall VMM_End_Nest_Exec
        push    ecx
        lea     esi, [esp+4]
        VxDcall VMM_Restore_Client_State
        pop     ecx
        add     esp, CR_SIZE
        mov     byte ptr wl_inq, 0
q3_ret: mov     [ebp+CR_EAX], cx
        shr     ecx, 16
        mov     [ebp+CR_EDX], cx
        mov     eax, HOOK_ARGS
        VxDcall VMM_Simulate_Far_Ret_N
        ret
wl_q31  endp

; WIN_GRAB [8] -> [status][mode][state][last call][started][looks:4][in:4][out:4]
;                 [lost:4][waiting in:4][waiting out:4][module:4][connection:2][listener:2]
; (for finding faults)
wl_dbg  proc near
        mov     byte ptr [edi], ST_OK
        mov     al, byte ptr wl_mode
        mov     [edi+1], al
        mov     al, byte ptr wl_st
        mov     [edi+2], al
        mov     al, byte ptr wl_last
        mov     [edi+3], al
        mov     al, byte ptr wl_started
        mov     [edi+4], al
        mov     eax, wl_looks
        mov     [edi+5], eax
        mov     eax, wl_in
        mov     [edi+9], eax
        mov     eax, wl_out
        mov     [edi+13], eax
        mov     eax, wl_lost
        mov     [edi+17], eax
        mov     eax, wl_rxn
        mov     [edi+21], eax
        mov     eax, wl_txn
        mov     [edi+25], eax
        mov     eax, wl_hinst
        mov     [edi+29], eax
        mov     eax, wl_c
        mov     [edi+33], ax
        mov     eax, wl_s
        mov     [edi+35], ax
        mov     al, byte ptr wl_mark
        mov     [edi+37], al
        mov     eax, wl_aerr
        mov     [edi+38], ax
        mov     eax, 40
        ret
wl_dbg  endp

_LTEXT  ends
