;  wui.inc - Windows' windows, a trigger on them, and the event that tells.
;
;  USER is asked, as a Windows program would ask it (w16.inc: its 16-bit
;  entries, called from here at a moment a program may call them):
;
;    WIN_UI     the top-level windows, front to back, or every window inside
;               one (a dialog's controls): handle, title, class, place,
;               whether it shows, is enabled, is the active one
;    WIN_TRIG   a trigger, as a logic analyser has one: a few stages, met in
;               order (a window with this in its title is there; it is gone;
;               a control with this text is in the window found), and a time
;               limit.  The device watches by itself:
;                 - a look (trig_eval: USER is asked, at a moment a program
;                   may ask) when it is armed, every TICK_MS, and when the
;                   hook says a window was made, put in front or closed,
;                   and again SOON_MS after that (a window made now shows
;                   a moment later);
;                 - the hook itself (hook_see), which is handed a new
;                   window's title as it is made and told when it is put
;                   in front: a dialog closed again at once is seen there.
;    the event  when the trigger fires or runs out of time the device says
;               so unasked: it calls the resident part (which has the link),
;               the resident part asks back for the event (OP_WIN_EVENT) and
;               sends it as a frame with reqId 0.  If the resident part is
;               busy just then, the device offers it again, TICK_MS later.
;
;  The hook is Windows' own (SetWindowsHookEx, the kind told of every
;  window), its procedure a callback into this device, its owner USER's own
;  module: no program or library of ours is in Windows.  It is there only
;  while a trigger is armed.  It asks Windows nothing: it reads what it is
;  handed, sets flags, and passes the call on.
;
;  Text is compared as bytes, letters A-Z in either case.

_LTEXT  segment

; Carry clear if USER's calls about windows are all found.
ui_have proc near
        push    eax
        mov     eax, F_UI_FIRST
uh_1:   cmp     word ptr fn_tab[eax*8+6], 0
        je      uh_no
        inc     eax
        cmp     eax, F_UI_LAST
        jbe     uh_1
        pop     eax
        clc
        ret
uh_no:  pop     eax
        stc
        ret
ui_have endp

;----------------------------------------------------------------------
; WIN_UI (see proto.h, doc/PROTOCOL.md)
do_ui proc near
        cmp     ecx, 1
        jb      bad_args
        mov     al, [edx]
        or      al, al
        jz      du_make
        cmp     al, 1
        je      du_state
        cmp     al, 2
        je      du_read
        jmp     bad_args

du_make:                                        ; [0][what][window:2] -> [status]
        cmp     ecx, 4
        jb      bad_args
        mov     al, [edx+1]
        cmp     al, 2
        ja      bad_args
        cmp     cap_busy, 0                     ; a list may be half made right now
        je      du_m1
        cmp     ui_state, GS_COMING
        je      du_busy
du_m1:  mov     ui_what, al
        movzx   eax, word ptr [edx+2]
        mov     ui_root, eax
        mov     ui_err, 0
        mov     ui_state, GS_COMING
        push    edi
        mov     esi, offset ev_post
        call    sys_event
        pop     edi
        mov     byte ptr [edi], ST_OK
        mov     eax, 1
        ret
du_busy:
        mov     byte ptr [edi], ST_BUSY
        mov     eax, 1
        ret

du_state:                                       ; [1] -> [status][state][err][count:2][bytes:4][active:2][cut short]
        mov     byte ptr [edi], ST_OK
        mov     al, ui_state
        mov     [edi+1], al
        mov     al, ui_err
        mov     [edi+2], al
        mov     eax, ui_count
        mov     [edi+3], ax
        mov     eax, ui_bytes
        mov     [edi+5], eax
        mov     eax, ui_active
        mov     [edi+9], ax
        mov     al, ui_trunc
        mov     [edi+11], al
        mov     eax, 12
        ret

du_read:                                        ; [2][offset:4][len:2] -> [status][taken:2][bytes]
        cmp     ecx, 7
        jb      bad_args
        cmp     ui_state, GS_READY
        jne     du_no
        mov     eax, [edx+1]
        movzx   ecx, word ptr [edx+5]
        cmp     eax, ui_bytes
        jae     bad_args
        mov     esi, ui_bytes
        sub     esi, eax
        cmp     ecx, esi
        jbe     du_r1
        mov     ecx, esi
du_r1:  lea     esi, [ebp-3]
        cmp     ecx, esi
        jbe     du_r2
        mov     ecx, esi
du_r2:  mov     byte ptr [edi], ST_OK
        mov     [edi+1], cx
        mov     esi, ui_buf
        add     esi, eax
        lea     eax, [ecx+3]
        push    edi
        add     edi, 3
        cld
        rep     movsb
        pop     edi
        ret
du_no:  mov     byte ptr [edi], ST_OTHER
        mov     eax, 1
        ret
do_ui endp

; Make the list.  In a program's own time, inside nested execution; EBX = the
; VM, EBP = its registers (so for everything below, down to trig_eval).
ui_list proc near
        mov     ui_err, 2
        call    ui_have
        jc      ul_fail
        mov     ui_err, 3
        call    cap_buf
        jc      ul_fail
        cmp     ui_buf, 0
        jne     ul_1
        mov     ui_err, 4
        push    0
        push    UI_ROOM
        VxDcall VMM_HeapAllocate
        add     esp, 8
        or      eax, eax
        jz      ul_fail
        mov     ui_buf, eax
ul_1:   xor     eax, eax
        mov     ui_bytes, eax
        mov     ui_count, eax
        mov     ui_trunc, al
        call    active_win
        mov     ui_active, eax
        mov     wi_guard, 2000
        cmp     ui_what, 0
        jne     ul_in
        call    top_first
ul_t:   cmp     wi_hwnd, 0
        je      ul_done
        call    ui_emit
        jc      ul_done
        call    top_next
        jmp     ul_t
ul_in:  mov     eax, ui_root
        mov     wk_root, eax
        call    desc_first
ul_d:   cmp     wi_hwnd, 0
        je      ul_done
        call    ui_emit
        jc      ul_done
        call    desc_next
        jmp     ul_d
ul_done:
        mov     ui_err, 0
        mov     ui_state, GS_READY
        ret
ul_fail:
        mov     ui_state, GS_FAILED
        ret
ui_list endp

; -> EAX = the window the user works in.
active_win proc near
        cmp     vmm_ver, 0400h
        jb      aw_1
        cmp     word ptr fn_tab[F_GetForegroundWindow*8+6], 0
        je      aw_1
        w16     F_GetForegroundWindow
        movzx   eax, ax
        ret
aw_1:   w16     F_GetActiveWindow
        movzx   eax, ax
        ret
active_win endp

; The top-level windows, front to back: wi_hwnd = the first / the next, 0 = no more.
top_first proc near
        w16     F_GetDesktopWindow
        movzx   eax, ax
        VxDcall VMM_Simulate_Push
        wpushi  5                               ; GW_CHILD
        w16     F_GetWindow
        movzx   eax, ax
        mov     wi_hwnd, eax
        ret
top_first endp

top_next proc near
        dec     wi_guard
        jz      tn_end
        wpushw  wi_hwnd
        wpushi  2                               ; GW_HWNDNEXT
        w16     F_GetWindow
        movzx   eax, ax
        mov     wi_hwnd, eax
        ret
tn_end: mov     wi_hwnd, 0
        ret
top_next endp

; Every window inside wk_root, each before what is inside it.
desc_first proc near
        wpushw  wk_root
        wpushi  5
        w16     F_GetWindow
        movzx   eax, ax
        mov     wi_hwnd, eax
        ret
desc_first endp

desc_next proc near
        dec     wi_guard
        jz      dn_end
        wpushw  wi_hwnd
        wpushi  5
        w16     F_GetWindow
        movzx   eax, ax
        or      eax, eax
        jnz     dn_set
dn_1:   wpushw  wi_hwnd
        wpushi  2
        w16     F_GetWindow
        movzx   eax, ax
        or      eax, eax
        jnz     dn_set
        wpushw  wi_hwnd
        w16     F_GetParent
        movzx   eax, ax
        or      eax, eax
        jz      dn_end
        cmp     eax, wk_root
        je      dn_end
        mov     wi_hwnd, eax
        dec     wi_guard
        jnz     dn_1
dn_end: xor     eax, eax
dn_set: mov     wi_hwnd, eax
        ret
desc_next endp

; wi_hwnd's text -> the buffer (T_OFF), ECX = wi_tlen = its length.
win_text proc near
        wpushw  wi_hwnd
        wpushw  cap_mem
        wpushi  T_OFF
        wpushi  T_MAX
        w16     F_GetWindowText
        movzx   ecx, ax
        cmp     ecx, T_MAX
        jbe     wt_1
        xor     ecx, ecx
wt_1:   mov     wi_tlen, ecx
        ret
win_text endp

; A field's text is what it holds, not a caption: GetWindowText gives nothing
; for one in another program (Windows 95: a 32-bit program's), so the control
; is asked itself, with SendMessage.  That waits for the program that owns it,
; so it is done only for a list of controls that was asked for (never for the
; trigger, never in the hook), and only for the classes below.  wi_hwnd's text
; -> the buffer (T_OFF), ECX = wi_tlen = its length (0: none).
WM_GETTEXT      equ     0Dh
LB_GETCURSEL    equ     409h
LB_GETTEXT      equ     40Ah
LB_GETTEXTLEN   equ     40Bh
cls_edit        db      4, 'EDIT'
cls_combo       db      8, 'COMBOBOX'
cls_rich        db      8, 'RICHEDIT'
cls_list        db      7, 'LISTBOX'
field_text proc near
        push    esi
        push    edx
        mov     wi_tlen, 0
        cmp     word ptr fn_tab[F_SendMessage*8+6], 0
        je      ft_none
        call    win_class
        mov     esi, offset cls_edit
        call    cls_is
        jnc     ft_text
        mov     esi, offset cls_combo
        call    cls_is
        jnc     ft_text
        mov     esi, offset cls_rich
        call    cls_is
        jnc     ft_text
        mov     esi, offset cls_list
        call    cls_is
        jc      ft_none
        wpushw  wi_hwnd                         ; a list: the line that is chosen
        wpushi  LB_GETCURSEL
        wpushi  0
        wpushi  0
        wpushi  0
        w16     F_SendMessage
        cmp     ax, 0FFFFh
        je      ft_none
        movzx   edx, ax
        wpushw  wi_hwnd
        wpushi  LB_GETTEXTLEN
        mov     eax, edx
        VxDcall VMM_Simulate_Push
        wpushi  0
        wpushi  0
        w16     F_SendMessage
        or      eax, eax
        jz      ft_none
        cmp     eax, T_MAX
        jae     ft_none
        mov     eax, cap_lin
        mov     byte ptr [eax+T_OFF], 0
        wpushw  wi_hwnd
        wpushi  LB_GETTEXT
        mov     eax, edx
        VxDcall VMM_Simulate_Push
        wpushw  cap_mem
        wpushi  T_OFF
        w16     F_SendMessage
        jmp     ft_len
ft_text:
        mov     eax, cap_lin
        mov     byte ptr [eax+T_OFF], 0
        wpushw  wi_hwnd                         ; SendMessage(window, WM_GETTEXT, room, where)
        wpushi  WM_GETTEXT
        wpushi  T_MAX
        wpushw  cap_mem
        wpushi  T_OFF
        w16     F_SendMessage
ft_len: mov     esi, cap_lin                    ; its length is counted here: what came back is not trusted,
        add     esi, T_OFF                      ; and a text with other than letters in it (a list that keeps
        xor     ecx, ecx                        ; numbers, not texts) is none
ft_1:   cmp     ecx, T_MAX
        jae     ft_2
        mov     al, [esi+ecx]
        or      al, al
        jz      ft_2
        cmp     al, 20h
        jb      ft_none
        inc     ecx
        jmp     ft_1
ft_2:   mov     wi_tlen, ecx
        pop     edx
        pop     esi
        ret
ft_none:
        xor     ecx, ecx
        mov     wi_tlen, ecx
        pop     edx
        pop     esi
        ret
field_text endp

; Is the class in the buffer (C_OFF, wi_clen) the one at ESI ([len][capitals])?
; Carry clear if so.
cls_is  proc near
        push    eax
        push    ecx
        push    edi
        movzx   ecx, byte ptr [esi]
        cmp     ecx, wi_clen
        jne     ci_no
        mov     edi, cap_lin
        add     edi, C_OFF
ci_1:   mov     al, [edi+ecx-1]
        cmp     al, 'a'
        jb      ci_2
        cmp     al, 'z'
        ja      ci_2
        sub     al, 20h
ci_2:   cmp     al, [esi+ecx]
        jne     ci_no
        dec     ecx
        jnz     ci_1
        pop     edi
        pop     ecx
        pop     eax
        clc
        ret
ci_no:  pop     edi
        pop     ecx
        pop     eax
        stc
        ret
cls_is  endp

; wi_hwnd's class -> the buffer (C_OFF), ECX = wi_clen.
win_class proc near
        wpushw  wi_hwnd
        wpushw  cap_mem
        wpushi  C_OFF
        wpushi  C_MAX
        w16     F_GetClassName
        movzx   ecx, ax
        cmp     ecx, C_MAX
        jbe     wc_1
        xor     ecx, ecx
wc_1:   mov     wi_clen, ecx
        ret
win_class endp

; wi_hwnd into the list: [window:2][parent:2][id:2][flags][x:2][y:2][w:2][h:2]
; [len][title][len][class].  flags: 1 shows, 2 enabled, 4 the active one.
; Carry: the list is full.
ui_emit proc near
        mov     eax, ui_bytes
        add     eax, UI_REC
        cmp     eax, UI_ROOM
        jbe     ue_1
        mov     ui_trunc, 1
        stc
        ret
ue_1:   mov     edi, ui_buf
        add     edi, ui_bytes
        mov     eax, wi_hwnd
        mov     [edi], ax
        wpushw  wi_hwnd
        w16     F_GetParent
        mov     [edi+2], ax
        xor     eax, eax
        cmp     ui_what, 0
        je      ue_2
        wpushw  wi_hwnd
        w16     F_GetDlgCtrlID
ue_2:   mov     [edi+4], ax
        xor     esi, esi
        wpushw  wi_hwnd
        w16     F_IsWindowVisible
        or      ax, ax
        jz      ue_3
        or      esi, 1
ue_3:   wpushw  wi_hwnd
        w16     F_IsWindowEnabled
        or      ax, ax
        jz      ue_4
        or      esi, 2
ue_4:   mov     eax, wi_hwnd
        cmp     eax, ui_active
        jne     ue_5
        or      esi, 4
ue_5:   mov     eax, esi
        mov     [edi+6], al
        mov     eax, cap_lin
        mov     dword ptr [eax+R_OFF], 0
        mov     dword ptr [eax+R_OFF+4], 0
        wpushw  wi_hwnd                         ; GetWindowRect(window, rectangle): left, top, right, bottom
        wpushw  cap_mem
        wpushi  R_OFF
        w16     F_GetWindowRect
        mov     esi, cap_lin
        mov     ax, [esi+R_OFF]
        mov     [edi+7], ax
        mov     ax, [esi+R_OFF+2]
        mov     [edi+9], ax
        mov     ax, [esi+R_OFF+4]
        sub     ax, [esi+R_OFF]
        mov     [edi+11], ax
        mov     ax, [esi+R_OFF+6]
        sub     ax, [esi+R_OFF+2]
        mov     [edi+13], ax
        add     edi, 15
        call    win_text
        or      ecx, ecx
        jnz     ue_6
        cmp     ui_what, 1                      ; (what 2: captions only, nothing is asked of the program)
        jne     ue_6
        call    field_text
ue_6:   mov     [edi], cl
        inc     edi
        mov     esi, cap_lin
        add     esi, T_OFF
        cld
        rep     movsb
        call    win_class
        mov     [edi], cl
        inc     edi
        mov     esi, cap_lin
        add     esi, C_OFF
        cld
        rep     movsb
        sub     edi, ui_buf
        mov     ui_bytes, edi
        inc     ui_count
        clc
        ret
ui_emit endp

; ESI -> a text, ECX = its length, EDI -> what to find in it, EDX = its
; length: carry clear if it is in there (nothing is in everything).
ci_has proc near
        pushad
        or      edx, edx
        jz      ch_yes
ch_1:   cmp     ecx, edx
        jb      ch_no
        xor     ebx, ebx
ch_2:   mov     al, [esi+ebx]
        call    ci_up
        mov     ah, al
        mov     al, [edi+ebx]
        call    ci_up
        cmp     al, ah
        jne     ch_3
        inc     ebx
        cmp     ebx, edx
        jb      ch_2
ch_yes: popad
        clc
        ret
ch_3:   inc     esi
        dec     ecx
        jmp     ch_1
ch_no:  popad
        stc
        ret
ci_has endp

ci_up   proc near
        cmp     al, 'a'
        jb      cu_1
        cmp     al, 'z'
        ja      cu_1
        sub     al, 20h
cu_1:   ret
ci_up   endp

;----------------------------------------------------------------------
; WIN_TRIG (see proto.h, doc/PROTOCOL.md)
do_trig proc near
        cmp     ecx, 1
        jb      bad_args
        mov     al, [edx]
        or      al, al
        jz      dt_arm
        cmp     al, 1
        je      dt_state
        cmp     al, 2
        je      dt_off
        cmp     al, 9
        je      dt_dbg
        jmp     bad_args

dt_dbg: mov     byte ptr [edi], ST_OK           ; [9] -> for finding faults
        mov     al, ev_dbg
        mov     [edi+1], al
        mov     al, ev_tries
        mov     [edi+2], al
        mov     eax, hook_calls
        mov     [edi+3], eax
        mov     eax, tm_ticks
        mov     [edi+7], eax
        mov     esi, blk_lin
        add     esi, [ebx+CB_High_Linear]
        mov     eax, [esi+BLK_EVT]
        mov     [edi+11], eax
        mov     eax, trig_looks
        mov     [edi+15], eax
        mov     eax, hook_met
        mov     [edi+19], eax
        mov     al, dbg_where
        mov     [edi+23], al
        mov     al, w16_last
        mov     [edi+24], al
        mov     al, w16_in
        mov     [edi+25], al
        mov     al, cap_busy
        mov     [edi+26], al
        mov     eax, wi_hwnd
        mov     [edi+27], ax
        mov     al, hs_skipped
        mov     [edi+29], al
        mov     al, hs_unknown
        mov     [edi+30], al
        mov     al, hs_nomatch
        mov     [edi+31], al
        push    edi
        add     edi, 32
        mov     esi, offset nw_tab
        mov     ecx, NW_N
dg9_1:  mov     eax, [esi]
        mov     [edi], eax
        mov     eax, [esi+NW_T]
        mov     [edi+4], eax
        add     esi, NW_SIZE
        add     edi, 8
        dec     ecx
        jnz     dg9_1
        mov     esi, offset hk_log
        mov     ecx, HK_MAX
        cld
        rep     movsd
        pop     edi
        mov     eax, 32+NW_N*8+HK_MAX*4
        ret

dt_off:                                         ; [2] -> [status]
        mov     trig_state, TS_NONE
        mov     ev_pending, 0
        push    edi
        mov     esi, offset ev_post             ; the hook goes, at the next such moment
        call    sys_event
        call    tm_start
        pop     edi
        mov     byte ptr [edi], ST_OK
        mov     eax, 1
        ret

dt_state:                                       ; [1] -> [status][state][stages met][stages][window:2][control:2]
        mov     byte ptr [edi], ST_OK           ;        [ms:4][hook: 1 set, 2 refused][event: 1 waits, 2 fetched]
        mov     al, trig_state                  ;        [len][title]
        mov     [edi+1], al
        mov     ah, al
        mov     al, trig_stage
        mov     [edi+2], al
        mov     al, trig_n
        mov     [edi+3], al
        mov     ecx, trig_hwnd
        mov     [edi+4], cx
        mov     ecx, trig_ctl
        mov     [edi+6], cx
        mov     ecx, trig_elapsed
        cmp     ah, TS_ARMED
        jne     ds_1
        VxDcall VMM_Get_System_Time
        sub     eax, trig_t0
        mov     ecx, eax
ds_1:   mov     [edi+8], ecx
        xor     al, al
        cmp     hook_h, 0
        je      ds_2
        or      al, 1
ds_2:   cmp     hook_bad, 0
        je      ds_3
        or      al, 2
ds_3:   mov     [edi+12], al
        mov     al, ev_sent
        shl     al, 1
        or      al, ev_pending
        mov     [edi+13], al
        mov     ecx, trig_tlen
        mov     [edi+14], cl
        lea     eax, [ecx+15]
        push    edi
        add     edi, 15
        mov     esi, offset trig_title
        cld
        rep     movsb
        pop     edi
        ret

dt_arm:                                         ; [0][ms:4][stages]{[kind][len][text][len][class]} -> [status]
        cmp     ecx, 6
        jb      bad_args
        cmp     cap_busy, 0                     ; the old one may be being looked at right now
        jne     dt_busy
        movzx   eax, byte ptr [edx+5]
        or      eax, eax
        jz      bad_args
        cmp     eax, TR_MAX
        ja      bad_args
        mov     trig_state, TS_NONE
        push    edi
        push    ebx
        push    ebp
        lea     ebp, [edx+ecx]                  ; EBP -> the request's end
        mov     ecx, eax                        ; ECX = stages to go
        mov     trig_n, al
        mov     eax, [edx+1]
        mov     trig_ms, eax
        lea     esi, [edx+6]                    ; ESI -> the stage in the request
        mov     ebx, offset trig_tab            ; EBX -> the stage kept
        cld
da_1:   lea     eax, [esi+3]
        cmp     eax, ebp
        ja      da_bad
        mov     al, [esi]
        cmp     al, 1
        jb      da_bad
        cmp     al, 3
        ja      da_bad
        mov     [ebx], al
        movzx   eax, byte ptr [esi+1]           ; the text
        cmp     eax, TR_TEXT
        ja      da_bad
        add     esi, 2
        lea     edx, [esi+eax]
        cmp     edx, ebp
        jae     da_bad                          ; (the class's length has to follow)
        mov     [ebx+TR_T], al
        lea     edi, [ebx+TR_T+1]
        push    ecx
        mov     ecx, eax
        rep     movsb
        pop     ecx
        movzx   eax, byte ptr [esi]             ; the class
        cmp     eax, TR_CLS
        ja      da_bad
        inc     esi
        lea     edx, [esi+eax]
        cmp     edx, ebp
        ja      da_bad
        mov     [ebx+TR_C], al
        lea     edi, [ebx+TR_C+1]
        push    ecx
        mov     ecx, eax
        rep     movsb
        pop     ecx
        add     ebx, TR_SIZE
        dec     ecx
        jnz     da_1
        pop     ebp
        pop     ebx
        xor     eax, eax
        mov     trig_stage, al
        mov     trig_hwnd, eax
        mov     trig_ctl, eax
        mov     trig_tlen, eax
        mov     trig_elapsed, eax
        mov     ev_pending, al
        mov     ev_sent, al
        mov     hook_bad, al
        mov     hk_n, eax
        VxDcall VMM_Get_System_Time
        mov     trig_t0, eax
        mov     trig_check, 1
        mov     trig_state, TS_ARMED
        mov     esi, offset ev_post
        call    sys_event
        call    tm_start
        pop     edi
        mov     byte ptr [edi], ST_OK
        mov     eax, 1
        ret
da_bad: pop     ebp
        pop     ebx
        pop     edi
        jmp     bad_args
dt_busy:
        mov     byte ptr [edi], ST_BUSY
        mov     eax, 1
        ret
do_trig endp

; The trigger's part of a program's own time: the hook set or taken away, and
; a look if one is due.
trig_work proc near
        cmp     trig_state, TS_ARMED
        jne     tw_un
        cmp     hook_h, 0
        jne     tw_1
        cmp     hook_bad, 0
        jne     tw_1
        call    hook_on
tw_1:   cmp     trig_check, 0
        je      tw_ret
        mov     trig_check, 0
        call    ui_have
        jc      tw_ret
        call    cap_buf
        jc      tw_ret
        call    trig_eval
tw_un:  cmp     trig_state, TS_ARMED
        je      tw_ret
        cmp     hook_h, 0
        je      tw_ret
        call    hook_off
tw_ret: ret
trig_work endp

; The stages not yet met, in order, as far as they are met now.
trig_eval proc near
        inc     trig_looks
te_loop:
        cmp     trig_state, TS_ARMED
        jne     te_ret
        movzx   eax, trig_stage
        cmp     al, trig_n
        jae     te_fire
        imul    esi, eax, TR_SIZE
        add     esi, offset trig_tab            ; ESI -> the stage
        mov     wi_guard, 2000
        cmp     byte ptr [esi], 3
        je      te_ctl
        call    top_first
te_w1:  cmp     wi_hwnd, 0
        je      te_wnone
        call    match_cur
        jnc     te_wyes
        call    top_next
        jmp     te_w1
te_wyes:
        cmp     byte ptr [esi], 1
        jne     te_ret                          ; to be gone, and there it is: wait
        mov     eax, wi_hwnd
        mov     trig_hwnd, eax
        mov     trig_ctl, 0
        push    esi
        mov     ecx, wi_tlen
        mov     trig_tlen, ecx
        mov     esi, cap_lin
        add     esi, T_OFF
        mov     edi, offset trig_title
        cld
        rep     movsb
        pop     esi
        jmp     te_adv
te_wnone:
        cmp     byte ptr [esi], 2
        jne     te_ret                          ; to be there, and it is not: wait
        jmp     te_adv
te_ctl: mov     eax, trig_hwnd                  ; a control in the window an earlier stage found
        or      eax, eax
        jz      te_ret
        mov     wk_root, eax
        wpushw  trig_hwnd
        w16     F_IsWindow
        or      ax, ax
        jz      te_ret
        call    desc_first
te_c1:  cmp     wi_hwnd, 0
        je      te_ret
        call    match_cur
        jnc     te_cyes
        call    desc_next
        jmp     te_c1
te_cyes:
        mov     eax, wi_hwnd
        mov     trig_ctl, eax
te_adv: cmp     trig_state, TS_ARMED            ; (disarmed, or out of time, while Windows was asked)
        jne     te_ret
        inc     trig_stage
        jmp     te_loop
te_fire:
        VxDcall VMM_Get_System_Time
        sub     eax, trig_t0
        mov     trig_elapsed, eax
        mov     trig_state, TS_FIRED
        mov     al, 1
        call    ev_make
te_ret: ret
trig_eval endp

; Is wi_hwnd what the stage at ESI asks for: showing, the text in its title,
; the class in its class?  Carry clear if so; its title is in the buffer then.
match_cur proc near
        wpushw  wi_hwnd
        w16     F_IsWindowVisible
        or      ax, ax
        jnz     match_text
        stc
        ret
match_cur endp

; The same without asking whether it shows.
match_text proc near
        call    win_text
        push    esi
        movzx   edx, byte ptr [esi+TR_T]
        lea     edi, [esi+TR_T+1]
        mov     esi, cap_lin
        add     esi, T_OFF
        call    ci_has
        pop     esi
        jc      mc_no
        cmp     byte ptr [esi+TR_C], 0
        je      mc_yes
        call    win_class
        push    esi
        movzx   edx, byte ptr [esi+TR_C]
        lea     edi, [esi+TR_C+1]
        mov     esi, cap_lin
        add     esi, C_OFF
        call    ci_has
        pop     esi
        jc      mc_no
mc_yes: clc
        ret
mc_no:  stc
        ret
match_text endp

;----------------------------------------------------------------------
; The hook.

hook_on proc near
        cmp     word ptr fn_tab[F_SetWindowsHookEx*8+6], 0
        je      ho_bad
        cmp     word ptr fn_tab[F_UnhookWindowsHookEx*8+6], 0
        je      ho_bad
        cmp     word ptr fn_tab[F_CallNextHookEx*8+6], 0
        je      ho_bad
        cmp     hook_cbaddr, 0
        jne     ho_1
        xor     edx, edx
        mov     esi, offset hook_cb
        VxDcall VMM_Allocate_PM_Call_Back
        jc      ho_bad
        mov     hook_cbaddr, eax
ho_1:   wpushi  WH_CBT                          ; SetWindowsHookEx(kind, procedure, owner, task: all)
        wpushw  hook_cbaddr+2
        wpushw  hook_cbaddr
        wpushw  mod_sel+MOD_USER*4
        wpushi  0
        w16     F_SetWindowsHookEx
        or      eax, eax
        jz      ho_bad
        mov     hook_h, eax
        mov     edi, offset nw_tab              ; nothing kept from before is to be trusted
        mov     ecx, NW_N
ho_2:   mov     word ptr [edi], 0
        add     edi, NW_SIZE
        dec     ecx
        jnz     ho_2
        ret
ho_bad: mov     hook_bad, 1
        ret
hook_on endp

hook_off proc near
        wpushw  hook_h+2
        wpushw  hook_h
        mov     hook_h, 0
        w16     F_UnhookWindowsHookEx
        ret
hook_off endp

; USER calls the hook: (code, wParam, lParam), far, the arguments on the
; caller's stack above the return address.  EBX = the VM, EBP = its
; registers.  A window is made, shown, put in front or closed (the codes in
; HOOK_LOOK): an armed trigger looks, as soon as Windows may be asked.  The
; call is passed on to the next hook, and what that says is what we say
; (a hook of this kind can forbid what it is told of; this one never does).
hook_cb proc near
        inc     hook_calls
        push    0
        movzx   eax, word ptr [ebp+CR_SS]
        push    eax
        push    ebx
        VxDcall VMM_SelectorMapFlat
        add     esp, 12
        xor     ecx, ecx                        ; ECX = what is returned
        cmp     eax, -1
        je      hc_ret
        movzx   edx, word ptr [ebp+CR_ESP]
        lea     esi, [eax+edx]                  ; [return:4][lParam:4][wParam:2][code:2]
        cmp     trig_state, TS_ARMED
        jne     hc_0
        movzx   ecx, word ptr [esi+10]
        cmp     ecx, 31
        ja      hc_0
        mov     eax, 1
        shl     eax, cl
        test    eax, HOOK_LOOK
        jz      hc_0
        mov     trig_again, SOON_LOOKS          ; a window made now shows a moment later: look then too
        call    tm2_start
        cmp     trig_check, 0
        jne     hc_0
        mov     trig_check, 1
        push    esi
        mov     esi, offset ev_post
        call    sys_event
        pop     esi
hc_0:   xor     ecx, ecx
        cmp     hook_h, 0
        je      hc_ret
        push    esi
        call    hook_see
        pop     esi
        sub     esp, CR_SIZE
        mov     edi, esp
        VxDcall VMM_Save_Client_State
        VxDcall VMM_Begin_Nest_Exec
        wpushw  hook_h+2                        ; CallNextHookEx(hook, code, wParam, lParam)
        wpushw  hook_h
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
hc_ret: mov     [ebp+CR_EAX], cx
        shr     ecx, 16
        mov     [ebp+CR_EDX], cx
        mov     eax, HOOK_ARGS
        VxDcall VMM_Simulate_Far_Ret_N
        ret
hook_cb endp

;----------------------------------------------------------------------
; What the hook itself can tell, with no question asked of Windows (a
; question from inside the hook can wait for ever in Windows 95: the hook
; is called on whichever thread puts a window in front, and a window's title
; is asked of the window's own thread, which is waiting for this one).
;
; When a top-level window is made the hook is handed how: its title and
; class are kept here, for the last NW_N of them.  When one of those is put
; in front (which Windows tells before it shows), and the stage waited for
; is a window's, and this is one, the stage is met there and then.  So a
; dialog that is closed again the moment it opens, gone before any look,
; is still seen.  A window whose title is set after it is made is not seen
; this way; the looks see it.
; ESI -> the hook call's arguments.  EBX = the VM.
hook_see proc near
        mov     eax, hk_n                       ; (for finding faults: the calls since it was armed)
        cmp     eax, HK_MAX
        jae     hs_0
        mov     ecx, [esi+8]                    ; wParam, code
        mov     dword ptr hk_log[eax*4], ecx
        inc     hk_n
hs_0:   movzx   eax, word ptr [esi+10]
        cmp     eax, 3
        je      hs_made
        cmp     eax, 4
        je      hs_gone
        cmp     eax, 5
        je      hs_front
        ret

hs_gone:                                        ; wParam: the window being closed
        movzx   eax, word ptr [esi+8]
        call    nw_find
        or      edi, edi
        jz      hs_ret
        mov     word ptr [edi], 0
hs_ret: ret

hs_made:                                        ; wParam: the window; lParam -> [-> how it is made][...]
        mov     eax, [esi+4]
        call    far_lin
        jz      hs_ret
        mov     eax, [eax]
        call    far_lin
        jz      hs_ret
        mov     edx, eax                        ; EDX -> a CREATESTRUCT: +18 style, +22 -> title, +26 -> class
        test    dword ptr [edx+18], 40000000h   ; a window inside another: not ours to keep
        jnz     hs_ret
hm_old: movzx   eax, word ptr [esi+8]           ; what was kept under this handle is of a window long
        call    nw_find                         ; gone (closed while there was no hook to tell)
        or      edi, edi
        jz      hm_new
        mov     word ptr [edi], 0
        jmp     hm_old
hm_new: movzx   edi, nw_next
        inc     nw_next
        and     nw_next, NW_N-1
        imul    edi, edi, NW_SIZE
        add     edi, offset nw_tab              ; EDI -> where it is kept: [window:2][len][len][title][class]
        mov     ax, [esi+8]
        mov     [edi], ax
        mov     word ptr [edi+2], 0
        mov     eax, [edx+22]
        call    far_lin
        jz      hm_cls
        push    edi
        add     edi, NW_T
        mov     ecx, TR_TEXT-1
        call    str_copy
        pop     edi
        mov     [edi+2], cl
hm_cls: mov     eax, [edx+26]
        test    eax, 0FFFF0000h
        jnz     hm_name
        or      eax, eax                        ; a class by number: "#32770"
        jz      hs_ret
        push    edi
        add     edi, NW_C
        mov     byte ptr [edi], '#'
        inc     edi
        call    dec_out                         ; ECX = digits
        pop     edi
        inc     ecx
        mov     [edi+3], cl
        ret
hm_name:
        call    far_lin
        jz      hs_ret
        push    edi
        add     edi, NW_C
        mov     ecx, TR_CLS-1
        call    str_copy
        pop     edi
        mov     [edi+3], cl
        ret

hs_front:                                       ; wParam: the window about to be the active one
        cmp     trig_state, TS_ARMED
        jne     hs_ret
        cmp     cap_busy, 0                     ; a look is under way: it will see for itself
        jne     hs_busy
        movzx   eax, trig_stage
        cmp     al, trig_n
        jae     hs_ret
        imul    eax, eax, TR_SIZE
        add     eax, offset trig_tab
        cmp     byte ptr [eax], 1
        jne     hs_ret
        mov     edx, eax                        ; EDX -> the stage
        movzx   eax, word ptr [esi+8]
        call    nw_find                         ; EDI -> what was kept of it
        or      edi, edi
        jz      hs_none
        push    esi
        push    edi
        push    edx
        lea     esi, [edi+NW_T]
        movzx   ecx, byte ptr [edi+2]
        lea     edi, [edx+TR_T+1]
        movzx   edx, byte ptr [edx+TR_T]
        call    ci_has
        pop     edx
        pop     edi
        jc      hf_no
        push    edi
        push    edx
        lea     esi, [edi+NW_C]
        movzx   ecx, byte ptr [edi+3]
        lea     edi, [edx+TR_C+1]
        movzx   edx, byte ptr [edx+TR_C]
        call    ci_has
        pop     edx
        pop     edi
        jc      hf_no
        movzx   eax, word ptr [edi]
        mov     trig_hwnd, eax
        mov     trig_ctl, 0
        movzx   ecx, byte ptr [edi+2]
        mov     trig_tlen, ecx
        lea     esi, [edi+NW_T]
        mov     edi, offset trig_title
        cld
        rep     movsb
        inc     trig_stage
        inc     hook_met
        mov     trig_check, 1                   ; the stages after it, and the firing: at the next look
        mov     esi, offset ev_post
        call    sys_event
        pop     esi
        ret
hf_no:  pop     esi
        inc     hs_nomatch
        ret
hs_busy:
        inc     hs_skipped
        ret
hs_none:
        inc     hs_unknown
        ret
hook_see endp

; AX = a window: EDI -> what is kept of it, 0 if nothing.
nw_find proc near
        push    ecx
        mov     edi, offset nw_tab
        mov     ecx, NW_N
nf_1:   cmp     [edi], ax
        je      nf_ok
        add     edi, NW_SIZE
        dec     ecx
        jnz     nf_1
        xor     edi, edi
nf_ok:  pop     ecx
        ret
nw_find endp

; EAX = a far pointer as a 16-bit program has it (offset, selector): EAX =
; where that is, and the zero flag set if it is nowhere.  EBX = the VM.
far_lin proc near
        push    ecx
        push    edx
        movzx   ecx, ax
        shr     eax, 16
        jz      fl_no
        push    ecx
        push    0
        push    eax
        push    ebx
        VxDcall VMM_SelectorMapFlat
        add     esp, 12
        pop     ecx
        cmp     eax, -1
        je      fl_no2
        add     eax, ecx
        pop     edx
        pop     ecx
        or      eax, eax
        ret
fl_no2: xor     eax, eax
fl_no:  pop     edx
        pop     ecx
        ret
far_lin endp

; EAX -> a text ending in 0, EDI -> where to, ECX = the most bytes: ECX = bytes copied.
str_copy proc near
        push    esi
        push    edx
        mov     esi, eax
        mov     edx, ecx
        xor     ecx, ecx
sc_1:   cmp     ecx, edx
        jae     sc_end
        mov     al, [esi+ecx]
        or      al, al
        jz      sc_end
        mov     [edi+ecx], al
        inc     ecx
        jmp     sc_1
sc_end: pop     edx
        pop     esi
        ret
str_copy endp

; EAX = a number (up to 65535), EDI -> where its digits go: ECX = how many.
dec_out proc near
        push    edx
        push    esi
        xor     ecx, ecx
        mov     esi, 10
do_1:   xor     edx, edx
        div     esi
        push    edx
        inc     ecx
        or      eax, eax
        jnz     do_1
        mov     esi, ecx
do_2:   pop     edx
        add     dl, '0'
        mov     [edi], dl
        inc     edi
        dec     esi
        jnz     do_2
        pop     esi
        pop     edx
        ret
dec_out endp

;----------------------------------------------------------------------
; Time.

tm_start proc near
        cmp     tm_handle, 0
        jne     ts_ret
        push    eax
        push    edx
        push    esi
        mov     eax, TICK_MS
        xor     edx, edx
        mov     esi, offset tm_proc
        VxDcall VMM_Set_Global_Time_Out
        mov     tm_handle, esi
        pop     esi
        pop     edx
        pop     eax
ts_ret: ret
tm_start endp

; SOON_MS after the hook told of a window, and once more after that: look.
tm2_start proc near
        cmp     tm2_handle, 0
        jne     t2_ret
        push    eax
        push    edx
        push    esi
        mov     eax, SOON_MS
        xor     edx, edx
        mov     esi, offset tm2_proc
        VxDcall VMM_Set_Global_Time_Out
        mov     tm2_handle, esi
        pop     esi
        pop     edx
        pop     eax
t2_ret: ret
tm2_start endp

tm2_proc proc near
        pushad
        mov     tm2_handle, 0
        cmp     trig_state, TS_ARMED
        jne     t2_end
        cmp     trig_again, 0
        je      t2_end
        dec     trig_again
        mov     trig_check, 1
        mov     esi, offset ev_post
        call    sys_event
        cmp     trig_again, 0
        je      t2_end
        call    tm2_start
t2_end: popad
        ret
tm2_proc endp

; Every TICK_MS while there is something to watch: an armed trigger looks
; again or runs out of time, an event not yet fetched is offered again, a
; hook no longer wanted is taken away.
tm_proc proc near
        pushad
        mov     tm_handle, 0
        inc     tm_ticks
        cmp     trig_state, TS_ARMED
        jne     tp_1
        VxDcall VMM_Get_System_Time
        sub     eax, trig_t0
        cmp     eax, trig_ms
        jb      tp_look
        mov     trig_elapsed, eax
        mov     trig_state, TS_TIMEOUT
        mov     al, 2
        call    ev_make
        jmp     tp_2
tp_look:
        mov     trig_check, 1
        mov     esi, offset ev_post
        call    sys_event
        jmp     tp_2
tp_1:   cmp     ev_pending, 0
        je      tp_2
        inc     ev_tries
        cmp     ev_tries, EV_OFFERS
        jb      tp_1a
        mov     ev_pending, 0                   ; nobody takes it: the state still tells
        jmp     tp_2
tp_1a:  mov     esi, offset ev_tsr
        call    sys_event
tp_2:   cmp     trig_state, TS_ARMED
        je      tp_go
        cmp     hook_h, 0
        je      tp_3
        mov     esi, offset ev_post
        call    sys_event
        jmp     tp_go
tp_3:   cmp     ev_pending, 0
        je      tp_end
tp_go:  call    tm_start
tp_end: popad
        ret
tm_proc endp

;----------------------------------------------------------------------
; The event.

; AL = 1 fired, 2 out of time: make the event and offer it.
ev_make proc near
        pushad
        mov     edi, offset ev_buf
        mov     byte ptr [edi], 1               ; a trigger's
        mov     [edi+1], al
        mov     al, trig_stage
        mov     [edi+2], al
        mov     al, trig_n
        mov     [edi+3], al
        mov     eax, trig_hwnd
        mov     [edi+4], ax
        mov     eax, trig_ctl
        mov     [edi+6], ax
        mov     eax, trig_elapsed
        mov     [edi+8], eax
        mov     ecx, trig_tlen
        mov     [edi+12], cl
        add     edi, 13
        mov     esi, offset trig_title
        cld
        rep     movsb
        sub     edi, offset ev_buf
        mov     ev_len, edi
        mov     ev_tries, 0
        mov     ev_sent, 0
        mov     ev_pending, 1
        mov     esi, offset ev_tsr
        call    sys_event
        call    tm_start
        popad
        ret
ev_make endp

; In the system VM, when it may be interrupted: call the resident part, in
; V86 mode, at the address it left in its block.  If its core is free it
; asks back for the event (do_event) and sends it; if not it returns at
; once, and tm_proc comes here again.  EBX = the VM, EBP = its registers.
ev_tsr proc near
        cmp     byte ptr tsr_in, 0              ; one at a time: while the resident part runs, the next
        jne     et_ret                          ; event of ours can come up inside it (and so on, deeper
        mov     ev_dbg, 1                       ; each time, until the stack is gone)
        cmp     ev_pending, 0
        jne     et_go
        cmp     j_state, 2                      ; (vfile.inc) a file request's answer is ready
        je      et_go
        call    ww_rep_any                      ; (wwatch.inc) or a watch has something to tell
        jz      et_ret
et_go:
        mov     ev_dbg, 2
        mov     esi, blk_lin
        or      esi, esi
        jz      et_ret
        add     esi, [ebx+CB_High_Linear]
        movzx   ecx, word ptr [esi+BLK_EVT+2]
        movzx   edx, word ptr [esi+BLK_EVT]
        mov     eax, ecx
        or      eax, edx
        jz      et_ret
        mov     ev_dbg, 3
        sub     esp, CR_SIZE
        mov     edi, esp
        mov     byte ptr tsr_in, 1
        VxDcall VMM_Save_Client_State
        VxDcall VMM_Begin_Nest_V86_Exec
        mov     esi, blk_lin
        add     esi, [ebx+CB_High_Linear]
        movzx   ecx, word ptr [esi+BLK_EVT+2]
        movzx   edx, word ptr [esi+BLK_EVT]
        VxDcall VMM_Simulate_Far_Call
        VxDcall VMM_Resume_Exec
        mov     ev_dbg, 4
        VxDcall VMM_End_Nest_Exec
        mov     esi, esp
        VxDcall VMM_Restore_Client_State
        add     esp, CR_SIZE
        mov     byte ptr tsr_in, 0
et_ret: ret
ev_tsr endp

; OP_WIN_EVENT, from the resident part: the event that waits, -1 if none.
do_event proc near
        cmp     ev_pending, 0
        je      ww_event                        ; (wwatch.inc) a watch's, if it has one
        mov     ecx, ev_len
        cmp     ecx, ebp
        ja      de_none
        mov     esi, offset ev_buf
        push    edi
        cld
        rep     movsb
        pop     edi
        mov     ev_pending, 0
        mov     ev_sent, 1
        mov     eax, ev_len
        ret
de_none:
        mov     eax, -1
        ret
do_event endp

; Windows is going.
wui_exit proc near
        mov     trig_state, TS_NONE
        mov     hook_h, 0
        mov     ev_pending, 0
        mov     ui_state, GS_NONE
        mov     cap_busy, 0
        mov     safe_t, 0
        mov     safe_out, 0
        mov     esi, tm_handle
        or      esi, esi
        jz      we_1
        VxDcall VMM_Cancel_Time_Out
        mov     tm_handle, 0
we_1:   mov     esi, tm2_handle
        or      esi, esi
        jz      we_2
        VxDcall VMM_Cancel_Time_Out
        mov     tm2_handle, 0
we_2:   ret
wui_exit endp

_LTEXT  ends
