;  wwatch.inc - watches: triggers that act by themselves.
;
;  WIN_WATCH (see proto.h, doc/PROTOCOL.md, doc/TRIGGERS.md).  Up to WW_N of
;  them at once, each with:
;    - a condition: a window there or gone (as WIN_TRIG's stages 1 and 2); a
;      small rectangle of the screen whose pixels change, or that holds (does
;      not hold) a colour in so many pixels; bytes of memory that are, are not
;      or stop being what they were; an I/O port's value;
;    - what to do when it is met, at once, here: wait so many milliseconds,
;      a mouse event, keys, another watch (or all) put away;
;    - once, or again and again (a gap between, and so many times at most);
;    - a time limit.
;  Each firing is told of unasked (the event of wui.inc, its first byte 2),
;  after what it did is done; firings that come faster than they are fetched
;  are counted into one event.
;
;  Who looks:
;    - memory and ports: the time-out itself (ww_tick), every poll period:
;      nothing of Windows' is called for them;
;    - the screen and the windows: a program's own time (safe_work), asked for
;      by the time-out when a look is due.  The screen is read as the picture
;      is (w16.inc), through GDI, the rectangle only.
;  What acts: an event in the system VM (ev_wact): mouse_event as WIN_MOUSE
;  does, the keys as WIN_KEYS does (VKD), waits by time-outs of their own.
;
;  While any is armed the timer's period is asked down to a millisecond (VTD),
;  so that a wait of 2 ms is about that.

VTD_Begin_Min_Int_Period    equ 00050003h   ; EAX = ms; carry = no
VTD_End_Min_Int_Period      equ 00050004h   ; EAX = the same

OP_WIN_WATCH    equ 30h

WW_N            equ     8
WW_ACTS         equ     32
WS_FREE         equ     0
WS_ARMED        equ     1
WS_ACTING       equ     2
WS_DONE         equ     3
WS_TIMEOUT      equ     4
WS_STOPPED      equ     5

W_STATE         equ     0
W_KIND          equ     1
W_FLAGS         equ     2               ; 1: again after each firing
W_WAS           equ     3               ; the condition held at the last look
W_NACT          equ     4
W_PC            equ     5
W_AWAIT         equ     6               ; 1: a wait runs
W_REP           equ     7               ; 1: something to tell
W_POLL          equ     8
W_GAP           equ     10
W_CAP           equ     12
W_UNREP         equ     14
W_TMO           equ     16
W_T0            equ     20
W_NEXT          equ     24
W_LOOK          equ     28
W_FIRED         equ     32
W_LAST          equ     36
W_DETAIL        equ     40
W_BASE          equ     44
W_HAVE          equ     48
W_WHAT          equ     49
W_DONE          equ     50
W_DUE           equ     51
W_LOOKS         equ     52
W_ATMO          equ     56
W_COND          equ     60              ; 24 bytes, as in the request
W_ACT           equ     84              ; WW_ACTS * 8
W_STAGE         equ     340             ; TR_SIZE: [kind][len][text][len][class]
W_SIZE          equ     440

;----------------------------------------------------------------------
_LDATA  segment
                align   4
ww_tab          db      WW_N*W_SIZE dup (0)
ww_timer        dd      0               ; the time-out that is set
ww_seen         dd      0               ; when a request last came from the host
ww_dead         dd      0               ; ms without one after which all are put away, 0 = never
ww_offer        dd      0               ; when an event was last offered
ww_cur          dd      0
ww_now          dd      0
wr_dc           dd      0
wr_mdc          dd      0
wr_bm           dd      0
wr_old          dd      0
wr_hpal         dd      0
wr_opal         dd      0
wr_gdc          dd      0
wr_usage        dd      0
wr_palp         dd      0               ; -> 256 colours, B G R 0
wr_stride       dd      0
wr_count        dd      0
wr_hash         dd      0
wr_cost         dd      0               ; ms the last look at the screen took (for WIN_WATCH [1])
wr_looks        dd      0
ww_intick       db      0               ; ww_tick is running
tsr_in          db      0               ; ev_tsr (wui.inc) is in the resident part right now
                align   4
ww_rest         dd      0               ; no look at the screen before then: Windows gets two parts in three
wr_pal          db      1024 dup (0)
wr_bits         db      0
wr_open_f       db      0               ; 1: the contexts are there, 2: could not be had
ww_due          db      0               ; 1: a look at the screen or the windows is due
ww_fast         db      0               ; 1: the timer's period was asked down
wa_busy         db      0
wa_again        db      0
ww_rr           db      0
                align   4
_LDATA  ends

;----------------------------------------------------------------------
_LTEXT  segment

; EAX = a watch's number (1..WW_N) -> ESI -> it.
ww_slot proc near
        dec     eax
        imul    esi, eax, W_SIZE
        add     esi, offset ww_tab
        ret
ww_slot endp

; Zero flag clear if a watch has something to tell.
ww_rep_any proc near
        push    esi
        push    ecx
        mov     esi, offset ww_tab
        mov     ecx, WW_N
wra_1:  cmp     byte ptr [esi+W_REP], 0
        jne     wra_y
        add     esi, W_SIZE
        dec     ecx
        jnz     wra_1
        pop     ecx
        pop     esi
        xor     eax, eax
        ret
wra_y:  pop     ecx
        pop     esi
        or      eax, -1
        ret
ww_rep_any endp

; Put the watch at ESI away (its wait too).
ww_drop proc near
        push    eax
        push    esi
        mov     byte ptr [esi+W_STATE], WS_FREE
        mov     byte ptr [esi+W_REP], 0
        mov     byte ptr [esi+W_AWAIT], 0
        mov     eax, [esi+W_ATMO]
        or      eax, eax
        jz      wdr_1
        mov     dword ptr [esi+W_ATMO], 0
        mov     esi, eax
        VxDcall VMM_Cancel_Time_Out
wdr_1:   pop     esi
        pop     eax
        ret
ww_drop endp

;----------------------------------------------------------------------
; WIN_WATCH
do_watch proc near
        cmp     ecx, 1
        jb      bad_args
        mov     al, [edx]
        or      al, al
        jz      dw_arm
        cmp     al, 1
        je      dw_list
        cmp     al, 2
        je      dw_off
        cmp     al, 3
        je      dw_dead
        jmp     bad_args

dw_dead:                                        ; [3][seconds:2] -> [status]
        cmp     ecx, 3
        jb      bad_args
        movzx   eax, word ptr [edx+1]
        imul    eax, 1000
        mov     ww_dead, eax
        mov     byte ptr [edi], ST_OK
        mov     eax, 1
        ret

dw_off:                                         ; [2][number, 0 = all] -> [status]
        cmp     ecx, 2
        jb      bad_args
        movzx   eax, byte ptr [edx+1]
        cmp     eax, WW_N
        ja      bad_args
        or      eax, eax
        jz      dwo_all
        call    ww_slot
        call    ww_drop
        jmp     dwo_ok
dwo_all: mov     esi, offset ww_tab
        mov     ecx, WW_N
dwo_1:   call    ww_drop
        add     esi, W_SIZE
        dec     ecx
        jnz     dwo_1
dwo_ok:  mov     byte ptr [edi], ST_OK
        mov     eax, 1
        ret

dw_list:                                        ; [1] -> [status][watches][ms a look at the screen took:2]
        mov     byte ptr [edi], ST_OK           ;        then each: [state][kind][flags][steps done][steps]
        mov     byte ptr [edi+1], WW_N          ;        [fired:4][ms of the last firing:4][ms armed:4]
        mov     eax, wr_cost                    ;        [looks:4][detail:4]
        mov     [edi+2], ax
        push    edi
        add     edi, 4
        mov     esi, offset ww_tab
        mov     ecx, WW_N
        VxDcall VMM_Get_System_Time
        mov     edx, eax
dl_1:   mov     al, [esi+W_STATE]
        mov     [edi], al
        mov     al, [esi+W_KIND]
        mov     [edi+1], al
        mov     al, [esi+W_FLAGS]
        mov     [edi+2], al
        mov     al, [esi+W_DONE]
        mov     [edi+3], al
        mov     al, [esi+W_NACT]
        mov     [edi+4], al
        mov     eax, [esi+W_FIRED]
        mov     [edi+5], eax
        mov     eax, [esi+W_LAST]
        mov     [edi+9], eax
        mov     eax, edx
        sub     eax, [esi+W_T0]
        cmp     byte ptr [esi+W_STATE], WS_FREE
        jne     dl_2
        xor     eax, eax
dl_2:   mov     [edi+13], eax
        mov     eax, [esi+W_LOOKS]
        mov     [edi+17], eax
        mov     eax, [esi+W_DETAIL]
        mov     [edi+21], eax
        add     edi, 25
        add     esi, W_SIZE
        dec     ecx
        jnz     dl_1
        pop     edi
        mov     eax, 4+WW_N*25
        ret

dw_arm: ; [0][number][kind][flags][poll ms:2][limit ms:4][gap ms:2][times:2][steps][condition: 24 bytes]
        ; {step: 8 bytes}[len][text][len][class] -> [status]
        cmp     ecx, 41
        jb      bad_args
        cmp     cap_busy, 0
        jne     da2_busy
        cmp     wa_busy, 0
        jne     da2_busy
        movzx   eax, byte ptr [edx+1]
        or      eax, eax
        jz      bad_args
        cmp     eax, WW_N
        ja      bad_args
        movzx   esi, byte ptr [edx+14]          ; steps
        cmp     esi, WW_ACTS
        ja      bad_args
        lea     esi, [esi*8+41]
        cmp     ecx, esi
        jb      bad_args
        mov     al, [edx+2]                     ; the kind
        cmp     al, 1
        je      da2_k
        cmp     al, 2
        je      da2_k
        cmp     al, 10
        jb      bad_args
        cmp     al, 12
        jbe     da2_rect
        cmp     al, 20
        jb      bad_args
        cmp     al, 22
        jbe     da2_mem
        cmp     al, 30
        jb      bad_args
        cmp     al, 31
        ja      bad_args
        jmp     da2_k
da2_rect:
        movzx   eax, word ptr [edx+15+4]        ; width, height: at least 1, 4096 pixels at most
        movzx   esi, word ptr [edx+15+6]
        or      eax, eax
        jz      bad_args
        or      esi, esi
        jz      bad_args
        cmp     eax, 256
        ja      bad_args
        cmp     esi, 256
        ja      bad_args
        imul    eax, esi
        cmp     eax, 4096
        ja      bad_args
        jmp     da2_k
da2_mem:
        movzx   eax, byte ptr [edx+15+4]
        or      eax, eax
        jz      bad_args
        cmp     eax, 16
        ja      bad_args
da2_k:  test    byte ptr [edx+3], 1             ; again and again: only so many times
        jz      da2_go
        cmp     word ptr [edx+12], 0
        je      bad_args
da2_go: push    edi
        push    ebx
        push    ebp
        mov     ebp, ecx                        ; EBP = the request's length
        mov     ebx, edx                        ; EBX -> the request
        movzx   eax, byte ptr [ebx+1]
        call    ww_slot
        call    ww_drop
        push    esi
        mov     edi, esi                        ; all of it zero
        mov     ecx, W_SIZE/4
        xor     eax, eax
        cld
        rep     stosd
        pop     esi
        mov     al, [ebx+2]
        mov     [esi+W_KIND], al
        mov     al, [ebx+3]
        mov     [esi+W_FLAGS], al
        movzx   eax, word ptr [ebx+4]           ; how often it looks: 20 ms if not said, 2 at the least
        or      eax, eax                        ; (5 for the screen, 50 for the windows)
        jnz     da2_p1
        mov     eax, 20
da2_p1: mov     ecx, 2
        cmp     byte ptr [esi+W_KIND], 20
        jae     da2_p2
        mov     ecx, 5
        cmp     byte ptr [esi+W_KIND], 10
        jae     da2_p2
        mov     ecx, 50
da2_p2: cmp     eax, ecx
        jae     da2_p3
        mov     eax, ecx
da2_p3: mov     [esi+W_POLL], ax
        mov     eax, [ebx+6]
        mov     [esi+W_TMO], eax
        movzx   eax, word ptr [ebx+10]          ; the gap between firings: 10 ms at the least
        cmp     eax, 10
        jae     da2_g1
        mov     eax, 10
da2_g1: mov     [esi+W_GAP], ax
        mov     ax, [ebx+12]
        mov     [esi+W_CAP], ax
        mov     al, [ebx+14]
        mov     [esi+W_NACT], al
        push    esi
        lea     edi, [esi+W_COND]               ; the condition
        lea     esi, [ebx+15]
        mov     ecx, 24
        rep     movsb
        pop     esi
        movzx   ecx, byte ptr [ebx+14]          ; the steps
        shl     ecx, 3
        push    esi
        lea     edi, [esi+W_ACT]
        lea     esi, [ebx+39]
        mov     edx, ecx
        rep     movsb
        pop     esi
        lea     edx, [ebx+edx+39]               ; EDX -> [len][text][len][class]
        add     ebp, ebx                        ; EBP -> the request's end
        mov     byte ptr [esi+W_STAGE], 1
        movzx   ecx, byte ptr [edx]
        cmp     ecx, TR_TEXT
        ja      da2_bad
        inc     edx
        lea     eax, [edx+ecx]
        cmp     eax, ebp
        jae     da2_bad
        mov     [esi+W_STAGE+TR_T], cl
        push    esi
        lea     edi, [esi+W_STAGE+TR_T+1]
        mov     esi, edx
        rep     movsb
        mov     edx, esi
        pop     esi
        movzx   ecx, byte ptr [edx]
        cmp     ecx, TR_CLS
        ja      da2_bad
        inc     edx
        lea     eax, [edx+ecx]
        cmp     eax, ebp
        ja      da2_bad
        mov     [esi+W_STAGE+TR_C], cl
        push    esi
        lea     edi, [esi+W_STAGE+TR_C+1]
        mov     esi, edx
        rep     movsb
        pop     esi
        VxDcall VMM_Get_System_Time
        mov     [esi+W_T0], eax
        mov     [esi+W_LOOK], eax
        mov     [esi+W_NEXT], eax
        mov     ww_rest, eax
        mov     ww_seen, eax
        mov     byte ptr [esi+W_DUE], 1
        mov     byte ptr [esi+W_STATE], WS_ARMED
        cmp     byte ptr [esi+W_KIND], 20
        jae     da2_t
        mov     ww_due, 1                       ; the first look (what the screen holds now) at once
        mov     esi, offset ev_post
        call    sys_event
da2_t:  call    ww_start
        pop     ebp
        pop     ebx
        pop     edi
        mov     byte ptr [edi], ST_OK
        mov     eax, 1
        ret
da2_bad:
        mov     byte ptr [esi+W_STATE], WS_FREE
        pop     ebp
        pop     ebx
        pop     edi
        jmp     bad_args
da2_busy:                                       ; a look is under way: none for a moment, so that
        VxDcall VMM_Get_System_Time             ; the one who asks again gets in
        add     eax, 150
        mov     ww_rest, eax
        mov     byte ptr [edi], ST_BUSY
        mov     eax, 1
        ret
do_watch endp

;----------------------------------------------------------------------
; Time.

ww_start proc near
        pushad
        cmp     ww_fast, 0
        jne     wst_1
        mov     eax, 1
        VxDcall VTD_Begin_Min_Int_Period
        jc      wst_1
        mov     ww_fast, 1
wst_1:   cmp     ww_timer, 0
        jne     wst_ret
        cmp     ww_intick, 0                    ; from inside the tick (a watch fired there): the tick
        jne     wst_ret                         ; sets its own next one.  A second chain of ticks for
                                                ; each firing brought Windows down within seconds
        mov     eax, 2
        xor     edx, edx
        mov     esi, offset ww_tick
        VxDcall VMM_Set_Global_Time_Out
        mov     ww_timer, esi
wst_ret: popad
        ret
ww_start endp

; Every poll period while a watch is armed, acts, or has something to tell.
ww_tick proc near
        pushad
        mov     ww_timer, 0
        mov     ww_intick, 1
        VxDcall VMM_Get_System_Time
        mov     ww_now, eax
        mov     ecx, ww_dead                    ; the host silent for too long: all put away
        or      ecx, ecx
        jz      wt2_0
        sub     eax, ww_seen
        cmp     eax, ecx
        jb      wt2_0
        mov     esi, offset ww_tab
        mov     ecx, WW_N
wt2_d:  mov     al, [esi+W_STATE]
        cmp     al, WS_ARMED
        je      wt2_d1
        cmp     al, WS_ACTING
        jne     wt2_d2
wt2_d1: call    ww_drop
        mov     byte ptr [esi+W_STATE], WS_STOPPED
        mov     byte ptr [esi+W_WHAT], 4
        mov     byte ptr [esi+W_REP], 1
wt2_d2: add     esi, W_SIZE
        dec     ecx
        jnz     wt2_d
wt2_0:  xor     edi, edi                        ; EDI = something still goes on
        mov     ebp, 50                         ; EBP = the next period
        mov     esi, offset ww_tab
        mov     ecx, WW_N
wt2_1:  mov     al, [esi+W_STATE]
        cmp     al, WS_ACTING
        je      wt2_on
        cmp     al, WS_ARMED
        jne     wt2_nx
        movzx   eax, word ptr [esi+W_POLL]
        cmp     eax, ebp
        jae     wt2_2
        mov     ebp, eax
wt2_2:  mov     eax, [esi+W_TMO]                ; out of time
        or      eax, eax
        jz      wt2_3
        mov     edx, ww_now
        sub     edx, [esi+W_T0]
        cmp     edx, eax
        jb      wt2_3
        mov     byte ptr [esi+W_STATE], WS_TIMEOUT
        mov     byte ptr [esi+W_WHAT], 2
        mov     byte ptr [esi+W_REP], 1
        jmp     wt2_nx
wt2_3:  mov     eax, ww_now                     ; not before the gap is over
        sub     eax, [esi+W_NEXT]
        js      wt2_on
        mov     eax, ww_now
        sub     eax, [esi+W_LOOK]
        movzx   edx, word ptr [esi+W_POLL]
        cmp     eax, edx
        jb      wt2_on
        mov     eax, ww_now
        mov     [esi+W_LOOK], eax
        cmp     byte ptr [esi+W_KIND], 30
        jae     wt2_port
        cmp     byte ptr [esi+W_KIND], 20
        jae     wt2_mem
        mov     eax, ww_now                     ; the screen, the windows: in a program's time,
        sub     eax, ww_rest                    ; and not before Windows had its share
        jns     wt2_go
        sub     [esi+W_LOOK], edx               ; (as soon as it had)
        jmp     wt2_on
wt2_go:
        mov     byte ptr [esi+W_DUE], 1         ; the screen, the windows: in a program's time
        mov     ww_due, 1
        jmp     wt2_on
wt2_port:
        call    ww_port
        jmp     wt2_on
wt2_mem:
        call    ww_mem
wt2_on: inc     edi
wt2_nx: cmp     byte ptr [esi+W_REP], 0
        je      wt2_n2
        inc     edi
wt2_n2: add     esi, W_SIZE
        dec     ecx
        jnz     wt2_1
        cmp     ww_due, 0
        je      wt2_4
        mov     esi, offset ev_post
        call    sys_event
wt2_4:  call    ww_rep_any                      ; something to tell: offered, and again
        jz      wt2_5
        cmp     tsr_in, 0                       ; (not while the resident part is at the one before)
        jne     wt2_5
        mov     eax, ww_now
        sub     eax, ww_offer
        cmp     eax, 50
        jb      wt2_5
        mov     eax, ww_now
        mov     ww_offer, eax
        mov     esi, offset ev_tsr
        call    sys_event
wt2_5:  or      edi, edi
        jz      wt2_end
        mov     eax, ebp
        cmp     eax, 2
        jae     wt2_6
        mov     eax, 2
wt2_6:  xor     edx, edx
        mov     esi, offset ww_tick
        VxDcall VMM_Set_Global_Time_Out
        mov     ww_timer, esi
        mov     ww_intick, 0
        popad
        ret
wt2_end:
        mov     ww_intick, 0
        cmp     ww_fast, 0
        je      wt2_e1
        mov     ww_fast, 0
        mov     eax, 1
        VxDcall VTD_End_Min_Int_Period
wt2_e1: popad
        ret
ww_tick endp

; A condition that holds for a while (a level) fires when it begins to hold.
; ESI -> the watch, AL = 1 if it holds now, EDX = what to tell of it.
ww_level proc near
        mov     ah, [esi+W_WAS]
        mov     [esi+W_WAS], al
        or      al, al
        jz      wl2_ret
        or      ah, ah
        jnz     wl2_ret
        mov     [esi+W_DETAIL], edx
        call    ww_fire
wl2_ret: ret
ww_level endp

; An I/O port: [port:2][mask][value].
ww_port proc near
        push    eax
        push    edx
        inc     dword ptr [esi+W_LOOKS]
        mov     dx, [esi+W_COND]
        in      al, dx
        movzx   edx, al
        and     al, [esi+W_COND+2]
        cmp     al, [esi+W_COND+3]
        sete    al
        cmp     byte ptr [esi+W_KIND], 30
        je      wp_1
        xor     al, 1
wp_1:   call    ww_level
        pop     edx
        pop     eax
        ret
ww_port endp

; Memory: [linear address:4][bytes][0 0 0][up to 16 bytes].
ww_mem  proc near
        pushad
        inc     dword ptr [esi+W_LOOKS]
        mov     eax, [esi+W_COND]
        cmp     eax, 0010FFF0h                  ; the first megabyte: the system VM's
        jae     wm_1
        mov     ebx, sys_vm
        add     eax, [ebx+CB_High_Linear]
wm_1:   movzx   ecx, byte ptr [esi+W_COND+4]
        mov     ebx, eax                        ; EBX -> the bytes
        mov     edx, ecx                        ; EDX = how many
        dec     ecx
        call    lin_present
        jc      wm_ret                          ; not in memory now: no look
        lea     edi, [esi+W_COND+8]
        xor     ecx, ecx
        xor     ah, ah                          ; AH = 1: they differ
wm_2:   mov     al, [ebx+ecx]
        cmp     al, [edi+ecx]
        je      wm_3
        mov     ah, 1
wm_3:   inc     ecx
        cmp     ecx, edx
        jb      wm_2
        cmp     byte ptr [esi+W_KIND], 22
        je      wm_chg
        mov     al, ah
        cmp     byte ptr [esi+W_KIND], 21
        je      wm_4
        xor     al, 1
wm_4:   movzx   edx, byte ptr [ebx]
        call    ww_level
        jmp     wm_ret
wm_chg: cmp     byte ptr [esi+W_HAVE], 0        ; what they were: kept the first time
        jne     wm_5
        mov     byte ptr [esi+W_HAVE], 1
        mov     ah, 2
wm_5:   or      ah, ah
        jz      wm_ret
        xor     ecx, ecx
wm_6:   mov     al, [ebx+ecx]
        mov     [edi+ecx], al
        inc     ecx
        cmp     ecx, edx
        jb      wm_6
        cmp     ah, 2
        je      wm_ret
        movzx   eax, byte ptr [ebx]
        mov     [esi+W_DETAIL], eax
        call    ww_fire
wm_ret: popad
        ret
ww_mem  endp

;----------------------------------------------------------------------
; Fired: count it, and do what it says.  ESI -> the watch.
ww_fire proc near
        pushad
        cmp     byte ptr [esi+W_STATE], WS_ARMED
        jne     wf_ret
        inc     dword ptr [esi+W_FIRED]
        VxDcall VMM_Get_System_Time
        sub     eax, [esi+W_T0]
        mov     [esi+W_LAST], eax
        mov     byte ptr [esi+W_DONE], 0
        mov     byte ptr [esi+W_PC], 0
        cmp     byte ptr [esi+W_NACT], 0
        jne     wf_act
        call    ww_finish
        jmp     wf_ret
wf_act: mov     byte ptr [esi+W_AWAIT], 0
        mov     byte ptr [esi+W_STATE], WS_ACTING
        mov     esi, offset ev_wact
        call    sys_event
        call    ww_start
wf_ret: popad
        ret
ww_fire endp

; What it does is done (or there was nothing to do): tell, and arm again or not.
ww_finish proc near
        pushad
        mov     byte ptr [esi+W_REP], 1
        cmp     word ptr [esi+W_UNREP], 0FFFFh
        je      wn_1
        inc     word ptr [esi+W_UNREP]
wn_1:   test    byte ptr [esi+W_FLAGS], 1
        jz      wn_done
        movzx   eax, word ptr [esi+W_CAP]
        cmp     [esi+W_FIRED], eax
        jae     wn_cap
        VxDcall VMM_Get_System_Time
        movzx   ecx, word ptr [esi+W_GAP]
        add     eax, ecx
        mov     [esi+W_NEXT], eax
        mov     byte ptr [esi+W_WHAT], 1
        mov     byte ptr [esi+W_STATE], WS_ARMED
        jmp     wn_tell
wn_cap: mov     byte ptr [esi+W_WHAT], 3
        mov     byte ptr [esi+W_STATE], WS_DONE
        jmp     wn_tell
wn_done:
        mov     byte ptr [esi+W_WHAT], 1
        mov     byte ptr [esi+W_STATE], WS_DONE
wn_tell:
        VxDcall VMM_Get_System_Time
        mov     ww_offer, eax
        mov     esi, offset ev_tsr
        call    sys_event
        call    ww_start
        popad
        ret
ww_finish endp

; A wait is over.  EDX -> the watch.
wa_timer proc near
        pushad
        mov     dword ptr [edx+W_ATMO], 0
        mov     byte ptr [edx+W_AWAIT], 0
        mov     esi, offset ev_wact
        call    sys_event
        popad
        ret
wa_timer endp

; The event: the steps of every watch that acts, up to its next wait.
; EBX = the system VM, EBP = its registers.
ev_wact proc near
        cmp     wa_busy, 0
        je      wa_0
        mov     wa_again, 1
        ret
wa_0:   mov     wa_busy, 1
wa_top: mov     wa_again, 0
        mov     esi, offset ww_tab
        mov     ecx, WW_N
wa_1:   push    ecx
wa_2:   cmp     byte ptr [esi+W_STATE], WS_ACTING
        jne     wa_nx
        cmp     byte ptr [esi+W_AWAIT], 0
        jne     wa_nx
        movzx   eax, byte ptr [esi+W_PC]
        cmp     al, [esi+W_NACT]
        jae     wa_fin
        lea     edi, [esi+eax*8+W_ACT]          ; EDI -> the step
        inc     byte ptr [esi+W_PC]
        inc     byte ptr [esi+W_DONE]
        mov     al, [edi]
        cmp     al, 1
        je      wa_wait
        cmp     al, 2
        je      wa_mouse
        cmp     al, 3
        je      wa_keys
        cmp     al, 4
        je      wa_off
        jmp     wa_2
wa_wait:
        movzx   eax, word ptr [edi+2]
        or      eax, eax
        jz      wa_2
        mov     byte ptr [esi+W_AWAIT], 1
        push    esi
        mov     edx, esi
        mov     esi, offset wa_timer
        VxDcall VMM_Set_Global_Time_Out
        mov     eax, esi
        pop     esi
        mov     [esi+W_ATMO], eax
        jmp     wa_nx
wa_mouse:                                       ; [2][0][flags:2][x:2][y:2], as WIN_MOUSE
        movzx   eax, mouse_head
        mov     ecx, eax
        inc     ecx
        and     ecx, MQ_COUNT-1
        cmp     cl, mouse_tail
        je      wa_2
        lea     eax, [eax+eax*2]
        mov     edx, [edi+2]
        mov     dword ptr mouse_q[eax*2], edx
        mov     dx, [edi+6]
        mov     word ptr mouse_q[eax*2+4], dx
        mov     mouse_head, cl
        pushad
        call    ev_mouse
        popad
        jmp     wa_2
wa_keys:                                        ; [3][count, 6 at most][scan codes]
        movzx   ecx, byte ptr [edi+1]
        cmp     ecx, 6
        ja      wa_2
        or      ecx, ecx
        jz      wa_2
        pushad
        lea     esi, [edi+2]
        VxDcall VKD_Force_Keys
        popad
        jmp     wa_2
wa_off:                                         ; [4][number; 0 = this one, FFh = all the others]
        movzx   eax, byte ptr [edi+1]
        or      eax, eax
        jnz     wa_o1
        and     byte ptr [esi+W_FLAGS], 0FEh    ; this one: no more after this firing
        jmp     wa_2
wa_o1:  cmp     eax, 0FFh
        je      wa_o2
        cmp     eax, WW_N
        ja      wa_2
        push    esi
        mov     edx, esi
        call    ww_slot
        cmp     esi, edx
        je      wa_o1a
        call    ww_drop
wa_o1a: pop     esi
        jmp     wa_2
wa_o2:  push    esi
        mov     edx, esi
        mov     esi, offset ww_tab
        mov     ecx, WW_N
wa_o3:  cmp     esi, edx
        je      wa_o4
        call    ww_drop
wa_o4:  add     esi, W_SIZE
        dec     ecx
        jnz     wa_o3
        pop     esi
        jmp     wa_2
wa_fin: call    ww_finish
wa_nx:  pop     ecx
        add     esi, W_SIZE
        dec     ecx
        jnz     wa_1
        cmp     wa_again, 0
        jne     wa_top
        mov     wa_busy, 0
        ret
ev_wact endp

;----------------------------------------------------------------------
; In a program's own time (safe_work): the looks that are due at the screen
; and the windows.  Inside nested execution.  EBX = the VM, EBP = its registers.
watch_work proc near
        cmp     ww_due, 0
        je      ww_ret
        mov     ww_due, 0
        call    cap_buf
        jc      ww_ret
        mov     wr_open_f, 0
        VxDcall VMM_Get_System_Time
        mov     ww_now, eax
        mov     esi, offset ww_tab
        mov     ecx, WW_N
ww_1:   push    ecx
        cmp     byte ptr [esi+W_STATE], WS_ARMED
        jne     ww_nx
        cmp     byte ptr [esi+W_DUE], 0
        je      ww_nx
        mov     byte ptr [esi+W_DUE], 0
        cmp     byte ptr [esi+W_KIND], 20
        jae     ww_nx
        mov     ww_cur, esi
        inc     dword ptr [esi+W_LOOKS]
        cmp     byte ptr [esi+W_KIND], 10
        jae     ww_rect
        call    ww_win
        jmp     ww_nx0
ww_rect:
        call    ww_pix
ww_nx0: mov     esi, ww_cur
ww_nx:  pop     ecx
        add     esi, W_SIZE
        dec     ecx
        jnz     ww_1
        cmp     wr_open_f, 1
        jne     ww_ret
        call    wr_close
        VxDcall VMM_Get_System_Time
        sub     eax, ww_now
        mov     wr_cost, eax
        inc     wr_looks
        lea     eax, [eax*2+8]                  ; twice as long as the look took and 8 ms, for everything
                                                ; else (with less, Windows 3.1 took up to half a second
                                                ; to get to a key that was pressed meanwhile)
        cmp     eax, 200
        jbe     ww_rs
        mov     eax, 200
ww_rs:  add     eax, ww_now
        add     eax, wr_cost
        mov     edx, eax                        ; (unless someone asked for a longer one meanwhile:
        sub     edx, ww_rest                    ;  dw_arm, when it found a look under way)
        js      ww_ret
        mov     ww_rest, eax
ww_ret: ret
watch_work endp

; A window with the text in its title (and of the class) is there, or is not.
ww_win  proc near
        call    ui_have
        jc      wi2_ret
        mov     wi_guard, 2000
        mov     esi, ww_cur
        add     esi, W_STAGE
        call    top_first
wi2_1:  cmp     wi_hwnd, 0
        je      wi2_no
        call    match_cur
        jnc     wi2_yes
        call    top_next
        jmp     wi2_1
wi2_yes:
        mov     esi, ww_cur
        mov     edx, wi_hwnd
        mov     al, 1
        cmp     byte ptr [esi+W_KIND], 1
        je      wi2_set
        xor     al, al
        jmp     wi2_set
wi2_no: mov     esi, ww_cur
        xor     edx, edx
        mov     al, 1
        cmp     byte ptr [esi+W_KIND], 2
        je      wi2_set
        xor     al, al
wi2_set:
        cmp     byte ptr [esi+W_STATE], WS_ARMED
        jne     wi2_ret
        call    ww_level
wi2_ret: ret
ww_win  endp

; The screen's context, a memory one, and (a display with a palette) its
; colours and a palette that leaves the numbers as they are.
wr_open proc near
        xor     eax, eax
        mov     wr_dc, eax
        mov     wr_mdc, eax
        mov     wr_hpal, eax
        mov     wr_opal, eax
        mov     wr_usage, eax
        mov     wr_open_f, 2
        wpushi  0
        w16     F_GetDC
        movzx   eax, ax
        mov     wr_dc, eax
        or      eax, eax
        jz      wo2_ret
        mov     wr_open_f, 1
        mov     wr_gdc, eax
        wpushw  wr_dc
        wpushi  12                              ; BITSPIXEL
        w16     F_GetDeviceCaps
        movzx   esi, ax
        wpushw  wr_dc
        wpushi  14                              ; PLANES
        w16     F_GetDeviceCaps
        movzx   eax, ax
        imul    esi, eax
        mov     al, 8
        cmp     esi, 8
        jbe     wo2_1
        mov     al, 24
wo2_1:  mov     wr_bits, al
        wpushw  wr_dc
        w16     F_CreateCompatibleDC
        movzx   eax, ax
        mov     wr_mdc, eax
        or      eax, eax
        jz      wo2_bad
        cmp     wr_bits, 8
        jne     wo2_ret
        wpushw  wr_dc
        wpushi  38                              ; RASTERCAPS
        w16     F_GetDeviceCaps
        test    ax, 0100h
        jz      wo2_ret
        wpushw  wr_dc
        wpushi  0
        wpushi  256
        wpushw  cap_mem
        wpushi  HDR_BYTES+500h
        w16     F_GetSystemPaletteEntries
        or      ax, ax
        jz      wo2_bad
        mov     esi, cap_lin
        add     esi, HDR_BYTES+500h
        mov     edi, offset wr_pal
        mov     ecx, 256
wo2_p1: mov     al, [esi+2]                     ; R G B flags -> B G R 0
        mov     [edi], al
        mov     al, [esi+1]
        mov     [edi+1], al
        mov     al, [esi]
        mov     [edi+2], al
        mov     byte ptr [edi+3], 0
        add     esi, 4
        add     edi, 4
        dec     ecx
        jnz     wo2_p1
        mov     edi, cap_lin
        add     edi, HDR_BYTES
        mov     dword ptr [edi], 01000300h
        add     edi, 4
        xor     eax, eax
wo2_p2: mov     [edi], eax
        mov     byte ptr [edi+3], 2
        add     edi, 4
        inc     eax
        cmp     eax, 256
        jb      wo2_p2
        wpushw  cap_mem
        wpushi  HDR_BYTES
        w16     F_CreatePalette
        movzx   eax, ax
        mov     wr_hpal, eax
        or      eax, eax
        jz      wo2_bad
        wpushw  wr_mdc
        wpushw  wr_hpal
        wpushi  0
        w16     F_SelectPalette
        movzx   eax, ax
        mov     wr_opal, eax
        wpushw  wr_mdc
        w16     F_RealizePalette
        mov     eax, wr_mdc
        mov     wr_gdc, eax
        mov     wr_usage, 1                     ; DIB_PAL_COLORS
wo2_ret: ret
wo2_bad:
        call    wr_close
        mov     wr_open_f, 2
        ret
wr_open endp

wr_close proc near
        cmp     wr_hpal, 0
        je      wc2_1
        cmp     wr_opal, 0
        je      wc2_0
        wpushw  wr_mdc
        wpushw  wr_opal
        wpushi  0
        w16     F_SelectPalette
wc2_0:  wpushw  wr_hpal
        w16     F_DeleteObject
        mov     wr_hpal, 0
wc2_1:  cmp     wr_mdc, 0
        je      wc2_2
        wpushw  wr_mdc
        w16     F_DeleteDC
        mov     wr_mdc, 0
wc2_2:  cmp     wr_dc, 0
        je      wc2_3
        wpushi  0
        wpushw  wr_dc
        w16     F_ReleaseDC
        mov     wr_dc, 0
wc2_3:  mov     wr_open_f, 0
        ret
wr_close endp

; The rectangle of the watch at ww_cur, read and weighed: wr_hash = a sum of
; its pixels, wr_count = how many are the colour asked for.  Then the
; condition.
ww_pix  proc near
        cmp     wr_open_f, 0
        jne     wpx_0
        call    wr_open
wpx_0:   cmp     wr_open_f, 1
        jne     wpx_ret
        mov     esi, ww_cur
        wpushw  wr_dc
        wpushw  [esi+W_COND+4]
        wpushw  [esi+W_COND+6]
        w16     F_CreateCompatibleBitmap
        movzx   eax, ax
        mov     wr_bm, eax
        or      eax, eax
        jz      wpx_ret
        wpushw  wr_mdc
        wpushw  wr_bm
        w16     F_SelectObject
        movzx   eax, ax
        mov     wr_old, eax
        or      eax, eax
        jz      wpx_del
        wpushw  wr_mdc                          ; BitBlt(mem, 0, 0, w, h, screen, x, y, SRCCOPY)
        wpushi  0
        wpushi  0
        wpushw  [esi+W_COND+4]
        wpushw  [esi+W_COND+6]
        wpushw  wr_dc
        wpushw  [esi+W_COND]
        wpushw  [esi+W_COND+2]
        wpushi  00CCh
        wpushi  0020h
        w16     F_BitBlt
        mov     edi, eax
        wpushw  wr_mdc
        wpushw  wr_old
        w16     F_SelectObject
        or      di, di
        jz      wpx_del
        mov     edi, cap_lin
        mov     ecx, HDR_BYTES/4
        xor     eax, eax
        cld
        rep     stosd
        mov     eax, cap_lin
        mov     dword ptr [eax], 40
        movzx   ecx, word ptr [esi+W_COND+4]
        mov     [eax+4], ecx
        movzx   ecx, word ptr [esi+W_COND+6]
        mov     [eax+8], ecx
        mov     word ptr [eax+12], 1
        movzx   ecx, wr_bits
        mov     [eax+14], cx
        wpushw  wr_gdc                          ; GetDIBits(dc, bitmap, 0, h, bits, header, colours)
        wpushw  wr_bm
        wpushi  0
        wpushw  [esi+W_COND+6]
        wpushw  cap_mem
        wpushi  HDR_BYTES
        wpushw  cap_mem
        wpushi  0
        wpushw  wr_usage
        w16     F_GetDIBits
        mov     edi, eax
        wpushw  wr_bm
        w16     F_DeleteObject
        mov     wr_bm, 0
        or      di, di
        jz      wpx_ret
        call    wr_weigh
        mov     esi, ww_cur
        cmp     byte ptr [esi+W_STATE], WS_ARMED
        jne     wpx_ret
        cmp     byte ptr [esi+W_KIND], 10
        je      wpx_chg
        movzx   eax, word ptr [esi+W_COND+12]   ; so many pixels of the colour, or fewer
        mov     edx, wr_count
        cmp     edx, eax
        setae   al
        cmp     byte ptr [esi+W_KIND], 11
        je      wpx_1
        xor     al, 1
wpx_1:   call    ww_level
        ret
wpx_chg: mov     eax, wr_hash
        cmp     byte ptr [esi+W_HAVE], 0
        jne     wpx_2
        mov     byte ptr [esi+W_HAVE], 1
        mov     [esi+W_BASE], eax
        ret
wpx_2:   cmp     eax, [esi+W_BASE]
        je      wpx_ret
        mov     [esi+W_BASE], eax
        mov     [esi+W_DETAIL], eax
        call    ww_fire
wpx_ret: ret
wpx_del: wpushw  wr_bm
        w16     F_DeleteObject
        mov     wr_bm, 0
        ret
ww_pix  endp

; The rows GetDIBits gave (at cap_lin+HDR_BYTES; 8 bits with 256 colours, or
; 24) -> wr_hash, wr_count.  Uses everything but EBX and EBP.
wr_weigh proc near
        push    ebx
        push    ebp
        mov     esi, ww_cur
        mov     eax, offset wr_pal              ; whose colours: the display's palette, or the bitmap's table
        cmp     wr_usage, 0
        jne     wg_0
        mov     eax, cap_lin
        add     eax, 40
wg_0:   mov     wr_palp, eax
        movzx   eax, word ptr [esi+W_COND+4]
        movzx   ecx, wr_bits
        imul    eax, ecx
        add     eax, 31
        shr     eax, 5
        shl     eax, 2
        mov     wr_stride, eax
        mov     wr_hash, 0
        mov     wr_count, 0
        movzx   ebp, word ptr [esi+W_COND+6]    ; EBP = rows to go
        mov     edi, cap_lin
        add     edi, HDR_BYTES                  ; EDI -> the row
wg_row: movzx   ecx, word ptr [esi+W_COND+4]    ; ECX = pixels to go
        push    edi
wg_px:  cmp     wr_bits, 8
        jne     wg_24
        movzx   eax, byte ptr [edi]
        inc     edi
        mov     ebx, wr_palp
        mov     eax, [ebx+eax*4]
        and     eax, 00FFFFFFh
        jmp     wg_have
wg_24:  mov     eax, [edi]
        and     eax, 00FFFFFFh
        add     edi, 3
wg_have:                                        ; EAX = 00 R G B (B the low byte)
        mov     ebx, wr_hash
        rol     ebx, 5
        xor     ebx, eax
        add     ebx, 9E3779B1h
        mov     wr_hash, ebx
        mov     edx, eax                        ; the colour asked for, each part within the tolerance
        mov     bl, [esi+W_COND+10]             ; blue
        sub     dl, bl
        jae     wg_a1
        neg     dl
wg_a1:  cmp     dl, [esi+W_COND+11]
        ja      wg_nx
        mov     dl, dh
        mov     bl, [esi+W_COND+9]              ; green
        sub     dl, bl
        jae     wg_a2
        neg     dl
wg_a2:  cmp     dl, [esi+W_COND+11]
        ja      wg_nx
        shr     eax, 16
        mov     bl, [esi+W_COND+8]              ; red
        sub     al, bl
        jae     wg_a3
        neg     al
wg_a3:  cmp     al, [esi+W_COND+11]
        ja      wg_nx
        inc     wr_count
wg_nx:  dec     ecx
        jnz     wg_px
        pop     edi
        add     edi, wr_stride
        dec     ebp
        jnz     wg_row
        pop     ebp
        pop     ebx
        ret
wr_weigh endp

;----------------------------------------------------------------------
; A watch's event, for do_event: EDI -> room, EBP = how much.  -> EAX = its
; length, -1 if there is none.
;   [2][number][1 fired, 2 out of time, 3 fired for the last time, 4 put away:
;   the host was silent][kind][fired:4][firings since the last event:2]
;   [ms since armed of the last firing:4][steps done][steps][detail:4]
ww_event proc near
        cmp     ebp, 20
        jb      we2_no
        movzx   eax, ww_rr
        mov     ecx, WW_N
we2_1:  inc     eax
        cmp     eax, WW_N
        jbe     we2_2
        mov     eax, 1
we2_2:  push    eax
        call    ww_slot
        pop     eax
        cmp     byte ptr [esi+W_REP], 0
        jne     we2_3
        dec     ecx
        jnz     we2_1
we2_no: mov     eax, -1
        ret
we2_3:  mov     ww_rr, al
        mov     byte ptr [edi], 2
        mov     [edi+1], al
        mov     al, [esi+W_WHAT]
        mov     [edi+2], al
        mov     al, [esi+W_KIND]
        mov     [edi+3], al
        mov     eax, [esi+W_FIRED]
        mov     [edi+4], eax
        mov     ax, [esi+W_UNREP]
        mov     [edi+8], ax
        mov     eax, [esi+W_LAST]
        mov     [edi+10], eax
        mov     al, [esi+W_DONE]
        mov     [edi+14], al
        mov     al, [esi+W_NACT]
        mov     [edi+15], al
        mov     eax, [esi+W_DETAIL]
        mov     [edi+16], eax
        mov     byte ptr [esi+W_REP], 0
        mov     word ptr [esi+W_UNREP], 0
        mov     eax, 20
        ret
ww_event endp

; Windows is going.
ww_exit proc near
        pushad
        mov     esi, offset ww_tab
        mov     ecx, WW_N
wq_1:   call    ww_drop
        add     esi, W_SIZE
        dec     ecx
        jnz     wq_1
        mov     esi, ww_timer
        or      esi, esi
        jz      wq_2
        VxDcall VMM_Cancel_Time_Out
        mov     ww_timer, 0
wq_2:   cmp     ww_fast, 0
        je      wq_3
        mov     ww_fast, 0
        mov     eax, 1
        VxDcall VTD_End_Min_Int_Period
wq_3:   mov     ww_due, 0
        mov     wa_busy, 0
        mov     tsr_in, 0
        mov     ww_intick, 0
        popad
        ret
ww_exit endp

_LTEXT  ends
