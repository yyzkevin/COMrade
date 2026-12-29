;  vfind.inc - a search of memory, done on the machine.
;
;  OP_WIN_FIND (2Dh): the bridge names a range of linear addresses and what to
;  look for, the device looks, a slice at a time from a time-out so Windows
;  goes on meanwhile, and keeps the places it found (with a few bytes around
;  each).  Nothing of the memory itself crosses the link.
;
;    what is looked for
;      1  bytes under a mask: (memory AND mask) = pattern, byte for byte.  That
;         is exact bytes (mask FF), "any byte here" (mask 00), and text with
;         either case of a letter (mask DF on the letters).  Text held as
;         16-bit characters is the same with a 00 after each byte.  The bridge
;         makes the pattern and its mask.
;      2  a small program, made by the bridge from a regular expression:
;           1 c          the byte c
;           2            any byte
;           3 [32 bytes] a byte of this set (a bit for each of the 256)
;           4 x:2 y:2    go on at x; if that fails, at y with the same place
;           5 x:2        go on at x
;           6            found
;         run by going back to the last "4" when a step fails.  It is given a
;         fixed number of steps and of places to go back to for each place in
;         memory it starts at; when they run out that place counts as "no"
;         (and is counted: fj_gaveup).  A program cannot read outside its own
;         buffer or loop for ever.
;
;    what memory
;      Only pages that are there now (their page-table entry says present) are
;      read; nothing is touched to find out, so a search never faults and
;      never brings a page back from the swap file: what is paged out is not
;      searched.  A place is found when all of it lies in the page it starts in
;      and the one after (both there).  The first megabyte and the HMA are the
;      system VM's, as with MEM_READ.  The same page of memory often shows at
;      several addresses (the system VM's memory again further up, and where
;      Windows 3.1 maps it for its programs): it is looked through once, at
;      the lowest of them (start's flags bit 0: at each).  This device's own
;      buffers and the resident part's memory, which hold the pattern and the
;      places found, are left out.
;      Above that, memory is as it stands when each slice runs: in Windows 95
;      a 32-bit program's own addresses (00400000-7FFFFFFF) are those of
;      whichever program runs at that moment.

FJ_NONE         equ 0
FJ_RUN          equ 1
FJ_DONE         equ 2
FJ_STOPPED      equ 3
FJ_FULL         equ 4               ; as many places as asked for: fetch them, then go on

FJ_MAXHITS      equ 64
FJ_HITBYTES     equ 40              ; address:4 length:2 before:1 bytes:1 [32]
FJ_PATMAX       equ 128
FJ_PROGMAX      equ 2048
FJ_STACKN       equ 192             ; places to go back to
FJ_STEPS        equ 6000            ; steps for each place in memory
FJC_SLICE        equ 256             ; pages looked through in a slice (1 MB)
FJC_HOLES        equ 32768           ; pages that are not there, passed in a slice (128 MB)
FJ_TICK_MS      equ 2               ; between slices
FJ_BUDGET_MS    equ 12              ; a slice ends early after this long
FJ_BATCH        equ 1024            ; page-table entries fetched at a time
FJ_SEENFRAMES   equ 20000h          ; pages of the machine's own memory told apart (512 MB)
FJ_XMAX         equ 64              ; pages left out, whole or in part

_LDATA  segment dword public use32 'CODE'

fj_lo           label   byte                ; (from here to fj_hi is never searched)
fj_state        db      FJ_NONE
fj_kind         db      0
fj_max          db      0
fj_flags        db      0
fj_cur          dd      0                   ; the next address to try
fj_first0       dd      0                   ; where it began
fj_last         dd      0                   ; the last address to try
fj_slice        dd      0
fj_nhits        dd      0
fj_total        dd      0
fj_pages        dd      0                   ; pages passed
fj_there        dd      0                   ; of them, there and looked through
fj_gaveup       dd      0
fj_ms           dd      0                   ; time spent, without the waits for a fetch
fj_t0           dd      0
fj_ticks        dd      0
fj_rxn          dd      0                   ; slices given up in a row for bytes waiting in the port
fj_tm           dd      0
fj_req_lo       dd      0                   ; in the page in hand: not from here
fj_req_hi       dd      0                   ;   to here (the resident part's own memory)
fj_seen         dd      0                   ; -> a bit for each page of memory looked through
fj_dups         dd      0                   ; pages passed because they were seen at another address
fj_claim        dd      -1                  ; the page (as asked for) whose bit this search set last
fj_xn           dd      0
fj_xdone        dd      0
fj_plen         dd      0
fj_proglen      dd      0
fj_p            dd      0                   ; the page in hand, as asked for
fj_v            dd      0                   ;   and where it is read
fj_delta        dd      0
fj_rend         dd      0                   ; no byte is read from here on
fj_left         dd      0
fj_holes        dd      0
fj_tick0        dd      0
fj_pbase        dd      0
fj_pcount       dd      0
rx_start        dd      0
rx_len          dd      0
fo_addr         dd      0
fo_sel          dd      0
fo_base         dd      0
fo_limit        dd      0
fo_type         dd      0
fo_mod          dd      0
fj_pat          db      FJ_PATMAX dup (0)
fj_mask         db      FJ_PATMAX dup (0)
fj_firstb       db      256 dup (0)
fj_prog         db      FJ_PROGMAX + 40 dup (0)
fj_pte          dd      FJ_BATCH + 2 dup (0)
fj_stack        dd      FJ_STACKN * 2 dup (0)
fj_xtab         dd      FJ_XMAX * 2 dup (0) ; page of memory, from | to shl 16
fj_hits         db      FJ_MAXHITS * FJ_HITBYTES dup (0)
fj_hi           label   byte

_LDATA  ends

_LTEXT  segment dword public use32 'CODE'
        assume  cs:_LTEXT, ds:_LDATA, es:_LDATA, ss:_LDATA

; WIN_FIND.  EBX = VM, EDX -> request, ECX = its length, EDI -> answer, EBP =
; room.  Returns EAX = the answer's length.
;   [0][flags, 1 = every address a page shows at][start:4][length:4, 0 = to the end][places, 0 = 64][pages a slice:2, 0 = 256][kind]
;        kind 1: [n][pattern n][mask n]      kind 2: [n:2][program n][first bytes: 32]
;                                           -> [status]   (ST_BUSY while one runs)
;   [1]  how it stands -> [status][state][kind][next:4][last:4][places held][places in all:4]
;                         [pages passed:4][pages looked through:4][gave up:4][ms:4][slices:4]
;                         [pages seen before at another address:4]
;   [2]  stop          -> [status]
;   [3][from]          -> [status][count] count x [address:4][length:2][before][bytes][32 bytes]
;   [4]  go on after "full" (the places held are let go) -> [status]
;   [5][address:4]     -> [status][selector:2][base:4][limit:4][type][n][module's name]
do_find proc near
        cmp     ecx, 1
        jb      dfi_bad
        mov     al, [edx]
        or      al, al
        jz      dfi_start
        cmp     al, 1
        je      dfi_state
        cmp     al, 2
        je      dfi_stop
        cmp     al, 3
        je      dfi_hits
        cmp     al, 4
        je      dfi_more
        cmp     al, 5
        je      dfi_who
dfi_bad:
        mov     byte ptr [edi], ST_BAD_ARGS
        mov     eax, 1
        ret
dfi_busy:
        mov     byte ptr [edi], ST_BUSY
        mov     eax, 1
        ret
dfi_ok: mov     byte ptr [edi], ST_OK
        mov     eax, 1
        ret

dfi_start:
        cmp     fj_state, FJ_RUN
        je      dfi_busy
        cmp     ecx, 15
        jb      dfi_bad
        push    edi
        mov     al, [edx+13]
        cmp     al, 1
        je      dfs_k1
        cmp     al, 2
        jne     dfs_bad
        ; --- a program
        movzx   eax, word ptr [edx+14]
        or      eax, eax
        jz      dfs_bad
        cmp     eax, FJ_PROGMAX
        ja      dfs_bad
        lea     esi, [eax+16+32]
        cmp     esi, ecx
        ja      dfs_bad
        mov     fj_proglen, eax
        push    ecx
        mov     ecx, eax
        lea     esi, [edx+16]
        mov     edi, offset fj_prog
        cld
        rep     movsb
        mov     ecx, 40
        xor     al, al
        rep     stosb                           ; (what a last step may read past its end)
        xor     ecx, ecx                        ; ESI -> the first bytes' set
dfs_f2: bt      dword ptr [esi], ecx
        setc    fj_firstb[ecx]
        inc     ecx
        cmp     ecx, 256
        jb      dfs_f2
        pop     ecx
        mov     fj_kind, 2
        jmp     dfs_go
        ; --- bytes under a mask
dfs_k1: movzx   eax, byte ptr [edx+14]
        or      eax, eax
        jz      dfs_bad
        cmp     eax, FJ_PATMAX
        ja      dfs_bad
        lea     esi, [eax*2+15]
        cmp     esi, ecx
        ja      dfs_bad
        mov     fj_plen, eax
        push    ecx
        xor     ecx, ecx
dfs_c1: mov     bl, [edx+ecx+15]
        lea     esi, [edx+eax]
        mov     bh, [esi+ecx+15]
        and     bl, bh
        mov     fj_pat[ecx], bl
        mov     fj_mask[ecx], bh
        inc     ecx
        cmp     ecx, eax
        jb      dfs_c1
        xor     ecx, ecx
dfs_f1: mov     al, cl
        and     al, fj_mask
        cmp     al, fj_pat
        sete    fj_firstb[ecx]
        inc     ecx
        cmp     ecx, 256
        jb      dfs_f1
        pop     ecx
        mov     fj_kind, 1
dfs_go:
        ; --- the range
        mov     eax, [edx+2]
        mov     fj_cur, eax
        mov     fj_first0, eax
        mov     ecx, [edx+6]
        or      ecx, ecx
        jz      dfs_e1
        dec     ecx
        add     eax, ecx
        jnc     dfs_e2
dfs_e1: or      eax, -1
dfs_e2: mov     fj_last, eax
        mov     al, [edx+10]
        or      al, al
        jz      dfs_m1
        cmp     al, FJ_MAXHITS
        jbe     dfs_m2
dfs_m1: mov     al, FJ_MAXHITS
dfs_m2: mov     fj_max, al
        movzx   eax, word ptr [edx+11]
        or      eax, eax
        jnz     dfs_s1
        mov     eax, FJC_SLICE
dfs_s1: mov     fj_slice, eax
        xor     eax, eax
        mov     fj_nhits, eax
        mov     fj_total, eax
        mov     fj_pages, eax
        mov     fj_there, eax
        mov     fj_gaveup, eax
        mov     fj_ms, eax
        mov     fj_ticks, eax
        mov     fj_pcount, eax
        mov     fj_dups, eax
        mov     fj_claim, -1
        mov     al, [edx+1]
        mov     fj_flags, al
        ; --- each page of the machine's memory is looked through once, at the lowest address it shows at
        ;     (flags bit 0: at every address it shows at); the resident part's own memory, which holds the
        ;     requests and the answers, not at all
        cmp     fj_seen, 0
        jne     dfs_b1
        push    1                               ; filled with zeros
        push    FJ_SEENFRAMES / 8
        VxDcall VMM_HeapAllocate
        add     esp, 8
        mov     fj_seen, eax
dfs_b1: mov     edi, fj_seen
        or      edi, edi
        jz      dfs_b2
        mov     ecx, FJ_SEENFRAMES / 32
        xor     eax, eax
        cld
        rep     stosd
dfs_b2: call    fj_xbuild
        VxDcall VMM_Get_System_Time
        mov     fj_t0, eax
        mov     fj_state, FJ_RUN
        call    fj_arm
        pop     edi
        jmp     dfi_ok
dfs_bad:
        pop     edi
        jmp     dfi_bad

dfi_state:
        mov     byte ptr [edi], ST_OK
        mov     al, fj_state
        mov     [edi+1], al
        mov     al, fj_kind
        mov     [edi+2], al
        mov     eax, fj_cur
        mov     [edi+3], eax
        mov     eax, fj_last
        mov     [edi+7], eax
        mov     eax, fj_nhits
        mov     [edi+11], al
        mov     eax, fj_total
        mov     [edi+12], eax
        mov     eax, fj_pages
        mov     [edi+16], eax
        mov     eax, fj_there
        mov     [edi+20], eax
        mov     eax, fj_gaveup
        mov     [edi+24], eax
        mov     eax, fj_ms
        cmp     fj_state, FJ_RUN
        jne     dst_1
        push    eax
        VxDcall VMM_Get_System_Time
        sub     eax, fj_t0
        pop     ecx
        add     eax, ecx
dst_1:  mov     [edi+28], eax
        mov     eax, fj_ticks
        mov     [edi+32], eax
        mov     eax, fj_dups
        mov     [edi+36], eax
        mov     eax, 40
        ret

dfi_stop:
        cmp     fj_state, FJ_RUN
        jne     dsp_1
        call    fj_time
dsp_1:  cmp     fj_state, FJ_NONE
        je      dfi_ok
        cmp     fj_state, FJ_DONE
        je      dfi_ok
        mov     fj_state, FJ_STOPPED
        call    fj_disarm
        jmp     dfi_ok

dfi_hits:
        cmp     ecx, 2
        jb      dfi_bad
        movzx   eax, byte ptr [edx+1]           ; from this one
        mov     byte ptr [edi], ST_OK
        mov     ecx, fj_nhits
        sub     ecx, eax
        jbe     dht_0
        push    eax
        lea     eax, [ebp-2]                    ; how many fit
        xor     edx, edx
        mov     esi, FJ_HITBYTES
        div     esi
        cmp     ecx, eax
        jbe     dht_1
        mov     ecx, eax
dht_1:  pop     eax
        mov     [edi+1], cl
        imul    esi, eax, FJ_HITBYTES
        add     esi, offset fj_hits
        imul    ecx, ecx, FJ_HITBYTES
        mov     eax, ecx
        push    edi
        add     edi, 2
        cld
        rep     movsb
        pop     edi
        add     eax, 2
        ret
dht_0:  mov     byte ptr [edi+1], 0
        mov     eax, 2
        ret

dfi_more:
        cmp     fj_state, FJ_FULL
        jne     dfi_bad
        mov     fj_nhits, 0
        VxDcall VMM_Get_System_Time
        mov     fj_t0, eax
        mov     fj_state, FJ_RUN
        call    fj_arm
        jmp     dfi_ok

dfi_who:
        cmp     ecx, 5
        jb      dfi_bad
        mov     eax, [edx+1]
        call    fj_who
        mov     byte ptr [edi], ST_OK
        mov     eax, fo_sel
        mov     [edi+1], ax
        mov     eax, fo_base
        mov     [edi+3], eax
        mov     eax, fo_limit
        mov     [edi+7], eax
        mov     eax, fo_type
        mov     [edi+11], al
        mov     byte ptr [edi+12], 0
        mov     esi, fo_mod
        or      esi, esi
        jz      dwh_1
        movzx   ecx, byte ptr [esi]
        cmp     ecx, 8
        ja      dwh_1
        mov     [edi+12], cl
        inc     esi
        mov     eax, ecx
        push    edi
        add     edi, 13
        cld
        rep     movsb
        pop     edi
        add     eax, 13
        ret
dwh_1:  mov     eax, 13
        ret
do_find endp

fj_arm  proc near
        cmp     fj_tm, 0
        jne     fa_ret
        push    eax
        push    edx
        push    esi
        mov     eax, FJ_TICK_MS
        xor     edx, edx
        mov     esi, offset fj_tick
        VxDcall VMM_Set_Global_Time_Out
        mov     fj_tm, esi
        pop     esi
        pop     edx
        pop     eax
fa_ret: ret
fj_arm  endp

fj_disarm proc near
        push    esi
        mov     esi, fj_tm
        or      esi, esi
        jz      fd_ret
        VxDcall VMM_Cancel_Time_Out
        mov     fj_tm, 0
fd_ret: pop     esi
        ret
fj_disarm endp

; The time a run took is added up when it stops running.
fj_time proc near
        push    eax
        VxDcall VMM_Get_System_Time
        sub     eax, fj_t0
        add     fj_ms, eax
        pop     eax
        ret
fj_time endp

; Windows is going.
fj_exit proc near
        call    fj_disarm
        mov     fj_state, FJ_NONE
        ret
fj_exit endp

; EAX = a page as asked for -> EAX = the page it is read at.
fj_view proc near
        cmp     eax, V86_TOP shr 12
        jae     fv_ret
        push    edx
        mov     edx, sys_vm
        mov     edx, [edx+CB_High_Linear]
        shr     edx, 12
        add     eax, edx
        pop     edx
fv_ret: ret
fj_view endp

; EAX = a page (as read) -> EAX = its page-table entry, 0 if there is none.
; They are fetched a table at a time; where that is refused, one by one.
fj_pteof proc near
        push    ecx
        mov     ecx, eax
        sub     ecx, fj_pbase
        cmp     ecx, fj_pcount
        jb      fq_have
        pushad
        mov     fj_pbase, eax
        mov     ecx, 100000h
        sub     ecx, eax
        cmp     ecx, FJ_BATCH
        jbe     fq_1
        mov     ecx, FJ_BATCH
fq_1:   mov     fj_pcount, ecx
        push    0
        push    offset fj_pte
        push    ecx
        push    eax
        VxDcall VMM_CopyPageTable
        add     esp, 16
        or      eax, eax
        jnz     fq_got
        mov     ecx, fj_pcount
        cmp     ecx, 16
        jbe     fq_2
        mov     ecx, 16
        mov     fj_pcount, ecx
fq_2:   xor     esi, esi
fq_3:   mov     dword ptr fj_pte[esi*4], 0
        push    0
        lea     eax, fj_pte[esi*4]
        push    eax
        push    1
        mov     eax, fj_pbase
        add     eax, esi
        push    eax
        VxDcall VMM_CopyPageTable
        add     esp, 16
        or      eax, eax
        jnz     fq_4
        mov     dword ptr fj_pte[esi*4], 0
fq_4:   inc     esi
        cmp     esi, fj_pcount
        jb      fq_3
fq_got: popad
        xor     ecx, ecx
fq_have:
        mov     eax, fj_pte[ecx*4]
        pop     ecx
        ret
fj_pteof endp

; A slice.
;----------------------------------------------------------------------
; CF set: the serial link's port holds a byte not yet taken.  The resident
; part takes bytes in the VM, which does not run while a slice does: a slice
; of 12 ms let a request longer than the port's 16 bytes (or two short ones
; together) overrun it, and both were lost.  So a slice ends as soon as one
; is seen.  (Reading the line status changes nothing the resident part needs.)
fj_rxwait proc near
        push    eax
        push    edx
        push    esi
        mov     edx, blk_lin
        or      edx, edx
        jz      fr_no
        mov     esi, sys_vm
        add     edx, [esi+CB_High_Linear]
        movzx   edx, word ptr [edx+BLK_UART]
        or      edx, edx
        jz      fr_no
        add     edx, 5
        in      al, dx
        test    al, 1
        jz      fr_no
        stc
        jmp     short fr_ret
fr_no:  clc
fr_ret: pop     esi
        pop     edx
        pop     eax
        ret
fj_rxwait endp

fj_tick proc near
        pushad
        mov     fj_tm, 0
        cmp     fj_state, FJ_RUN
        jne     ft_end
        call    fj_rxwait                       ; bytes still waiting from before: nothing this time,
        jnc     ft_go                           ;   the resident part first (but not for ever: a port
        inc     fj_rxn                          ;   nobody empties must not stop the search)
        cmp     fj_rxn, 250
        jb      ft_yield
ft_go:  mov     fj_rxn, 0
        inc     fj_ticks
        mov     fj_pcount, 0                    ; the page tables are read afresh in each slice: between two,
                                                ; Windows runs, and a page that was there may be gone (a picture
                                                ; being taken frees and maps memory: a fault in fj_scan)
        VxDcall VMM_Get_System_Time
        mov     fj_tick0, eax
        mov     eax, fj_slice
        mov     fj_left, eax
        mov     fj_holes, FJC_HOLES
ft_page:
        mov     eax, fj_cur
        cmp     eax, fj_last
        ja      ft_done
        shr     eax, 12
        mov     fj_p, eax
        cmp     eax, V86_TOP shr 12
        jb      ft_v
        mov     edx, sys_vm                     ; the first megabyte, seen again further up?
        mov     edx, [edx+CB_High_Linear]
        shr     edx, 12
        mov     ecx, eax
        sub     ecx, edx
        cmp     ecx, V86_TOP shr 12
        jb      ft_absent
ft_v:   call    fj_view
        mov     fj_v, eax
        call    fj_pteof
        test    al, 1
        jz      ft_absent
        mov     ecx, eax
        shr     ecx, 12                         ; ECX = the page of memory behind it
        xor     edx, edx
        mov     fj_req_lo, edx
        mov     fj_req_hi, edx
        mov     edx, fj_p
        cmp     edx, fj_claim                   ; (back in a page after a find)
        je      ft_nd
        test    fj_flags, 1
        jnz     ft_nd
        mov     edx, fj_seen
        or      edx, edx
        jz      ft_nd
        cmp     ecx, FJ_SEENFRAMES
        jae     ft_nd
        bts     dword ptr [edx], ecx
        jc      ft_dup
        mov     edx, fj_p
        mov     fj_claim, edx
ft_nd:  mov     edx, fj_xn                      ; the resident part's?
        or      edx, edx
        jz      ft_x9
ft_x1:  dec     edx
        cmp     fj_xtab[edx*8], ecx
        je      ft_x2
        or      edx, edx
        jnz     ft_x1
        jmp     ft_x9
ft_x2:  mov     eax, fj_xtab[edx*8+4]
        mov     ecx, fj_v
        shl     ecx, 12
        movzx   edx, ax
        add     edx, ecx
        mov     fj_req_lo, edx
        shr     eax, 16
        add     eax, ecx
        mov     fj_req_hi, eax
ft_x9:  mov     edx, fj_v
        cmp     edx, 0FFFFFh
        jne     ft_r1
        or      edx, -1                         ; (the very last byte of all is not read)
        jmp     ft_r2
ft_r1:  inc     edx
        shl     edx, 12
ft_r2:  mov     fj_rend, edx
        mov     eax, fj_p
        cmp     eax, 0FFFFEh
        jae     ft_scan
        cmp     eax, (V86_TOP shr 12) - 1
        je      ft_scan
        mov     eax, fj_v
        inc     eax
        call    fj_pteof
        test    al, 1
        jz      ft_scan
        add     fj_rend, 1000h                  ; a place may run on into the next page
ft_scan:
        mov     eax, fj_v
        sub     eax, fj_p
        shl     eax, 12
        mov     fj_delta, eax
        mov     esi, fj_cur
        add     esi, eax
        mov     ecx, fj_p
        shl     ecx, 12
        or      ecx, 0FFFh
        cmp     ecx, fj_last
        jbe     ft_s1
        mov     ecx, fj_last
ft_s1:  sub     ecx, fj_cur
        inc     ecx
        mov     edx, fj_rend
        call    fj_scan
        jc      ft_pgdone
        call    fj_hit
        mov     eax, fj_nhits
        cmp     al, fj_max
        jb      ft_page
        call    fj_time
        mov     fj_state, FJ_FULL
        jmp     ft_end
ft_pgdone:
        inc     fj_pages
        inc     fj_there
        call    fj_nextpg
        jc      ft_done
        dec     fj_left
        jz      ft_yield
        test    fj_left, 3
        jnz     ft_page
        call    fj_rxwait                       ; a byte is waiting in the serial port: the resident part
        jc      ft_yield                        ;   must get to it before the port's 16 fill up
        test    fj_left, 15
        jnz     ft_page
        VxDcall VMM_Get_System_Time
        sub     eax, fj_tick0
        cmp     eax, FJ_BUDGET_MS
        jb      ft_page
        jmp     ft_yield
ft_dup: inc     fj_dups
ft_absent:
        inc     fj_pages
        call    fj_nextpg
        jc      ft_done
        dec     fj_holes
        jz      ft_yield
        test    fj_holes, 0FFh                  ; (a long run of pages that aren't there takes its time too)
        jnz     ft_page
        call    fj_rxwait
        jc      ft_yield
        VxDcall VMM_Get_System_Time
        sub     eax, fj_tick0
        cmp     eax, FJ_BUDGET_MS
        jb      ft_page
ft_yield:
        call    fj_arm
        jmp     ft_end
ft_done:
        call    fj_time
        mov     fj_state, FJ_DONE
ft_end: popad
        ret
fj_tick endp

; Where the resident part lies (from its PSP to the end of its block), page
; by page: the page of memory behind each, and what of it is the resident
; part's.  Its buffers hold the requests and the answers, the pattern and the
; places found among them.
fj_xbuild proc near
        pushad
        mov     fj_xn, 0
        mov     esi, blk_lin
        or      esi, esi
        jz      xb_end
        mov     ebx, sys_vm
        mov     ebx, [ebx+CB_High_Linear]
        movzx   eax, word ptr [esi+ebx+BLK_PSP]
        cmp     eax, 10h
        jb      xb_end
        mov     ecx, eax
        dec     ecx
        shl     ecx, 4                          ; its block's header
        movzx   edx, word ptr [ecx+ebx+3]       ; its size, in paragraphs
        shl     eax, 4
        shl     edx, 4
        add     edx, eax                        ; EAX..EDX: the resident part
        cmp     edx, 0A0000h
        ja      xb_end
xb_1:   cmp     eax, edx
        jae     xb_end
        mov     esi, eax
        shr     esi, 12
        mov     edi, esi
        inc     edi
        shl     edi, 12
        cmp     edi, edx
        jbe     xb_2
        mov     edi, edx                        ; EDI = where this page's piece ends
xb_2:   push    eax
        mov     eax, ebx
        shr     eax, 12
        add     eax, esi
        call    fj_pteof
        mov     ebp, eax
        pop     eax
        test    ebp, 1
        jz      xb_3
        shr     ebp, 12
        mov     ecx, fj_xn
        cmp     ecx, FJ_XMAX
        jae     xb_end
        mov     fj_xtab[ecx*8], ebp
        push    eax
        and     eax, 0FFFh
        mov     ebp, edi
        dec     ebp
        and     ebp, 0FFFh
        inc     ebp
        shl     ebp, 16
        or      eax, ebp
        mov     fj_xtab[ecx*8+4], eax
        pop     eax
        inc     fj_xn
xb_3:   mov     eax, edi
        jmp     xb_1
xb_end: ; --- and this device's own buffers, which show at a second address too
        mov     eax, offset fj_lo
        mov     edx, offset fj_hi
        xor     ebx, ebx
        cmp     ebx, fj_xdone
        jne     xb_out
        inc     fj_xdone
        jmp     xb_1
xb_out: mov     fj_xdone, 0
        popad
        ret
fj_xbuild endp

; On to the page after fj_p.  Carry if there is none.
fj_nextpg proc near
        mov     eax, fj_p
        cmp     eax, 0FFFFFh
        je      fn_end
        inc     eax
        shl     eax, 12
        mov     fj_cur, eax
        clc
        ret
fn_end: stc
        ret
fj_nextpg endp

; ESI = where to begin (as read), ECX = how many places to try, EDX = no byte
; is read from there on.  Carry clear: ESI = the place, EAX = its length.
fj_scan proc near
        push    ebx
        xor     eax, eax
fs_1:   mov     al, [esi]
        cmp     byte ptr fj_firstb[eax], 0
        jne     fs_try
fs_2:   inc     esi
        dec     ecx
        jnz     fs_1
        pop     ebx
        stc
        ret
fs_try: cmp     esi, offset fj_lo               ; not in this device's own buffers
        jb      fs_3
        cmp     esi, offset fj_hi
        jb      fs_no
fs_3:   cmp     esi, fj_req_lo                  ; nor in the resident part's memory
        jb      fs_4
        cmp     esi, fj_req_hi
        jb      fs_no
fs_4:   cmp     fj_kind, 1
        jne     fs_rx
        mov     eax, fj_plen
        add     eax, esi
        jc      fs_no
        cmp     eax, edx
        ja      fs_no
        xor     ebx, ebx
fs_5:   mov     al, [esi+ebx]
        and     al, fj_mask[ebx]
        cmp     al, fj_pat[ebx]
        jne     fs_no
        inc     ebx
        cmp     ebx, fj_plen
        jb      fs_5
        mov     eax, ebx
        pop     ebx
        clc
        ret
fs_rx:  call    rx_try
        jc      fs_no
        pop     ebx
        clc
        ret
fs_no:  xor     eax, eax
        jmp     fs_2
fj_scan endp

; The program, from ESI, reading no byte from EDX on.  Carry clear: EAX = the
; length it found (never 0).
rx_try  proc near
        pushad
        mov     rx_start, esi
        xor     ebx, ebx                        ; the step
        xor     edi, edi                        ; places to go back to
        mov     ebp, FJ_STEPS
rx_step:
        dec     ebp
        jz      rx_gave
        cmp     ebx, fj_proglen
        jae     rx_fail
        mov     al, fj_prog[ebx]
        cmp     al, 1
        je      rx_char
        cmp     al, 3
        je      rx_set
        cmp     al, 4
        je      rx_split
        cmp     al, 5
        je      rx_jmp
        cmp     al, 2
        je      rx_any
        cmp     al, 6
        jne     rx_fail
        sub     esi, rx_start
        jz      rx_back                         ; nothing at all is not a find
        mov     rx_len, esi
        popad
        mov     eax, rx_len
        clc
        ret
rx_char:
        cmp     esi, edx
        jae     rx_back
        mov     al, [esi]
        cmp     al, fj_prog[ebx+1]
        jne     rx_back
        inc     esi
        add     ebx, 2
        jmp     rx_step
rx_any: cmp     esi, edx
        jae     rx_back
        inc     esi
        inc     ebx
        jmp     rx_step
rx_set: cmp     esi, edx
        jae     rx_back
        movzx   eax, byte ptr [esi]
        bt      dword ptr fj_prog[ebx+1], eax
        jnc     rx_back
        inc     esi
        add     ebx, 33
        jmp     rx_step
rx_split:
        cmp     edi, FJ_STACKN
        jae     rx_gave
        movzx   eax, word ptr fj_prog[ebx+3]
        mov     fj_stack[edi*8], eax
        mov     fj_stack[edi*8+4], esi
        inc     edi
        movzx   ebx, word ptr fj_prog[ebx+1]
        jmp     rx_step
rx_jmp: movzx   ebx, word ptr fj_prog[ebx+1]
        jmp     rx_step
rx_back:
        or      edi, edi
        jz      rx_fail
        dec     edi
        mov     ebx, fj_stack[edi*8]
        mov     esi, fj_stack[edi*8+4]
        jmp     rx_step
rx_gave:
        inc     fj_gaveup
rx_fail:
        popad
        stc
        ret
rx_try  endp

; A place found: ESI (as read), EAX = its length.  Kept, with up to 8 bytes
; before it (of its own page) and 32 in all; the search goes on after it.
fj_hit  proc near
        pushad
        mov     ecx, fj_nhits
        imul    edi, ecx, FJ_HITBYTES
        add     edi, offset fj_hits
        mov     edx, esi
        sub     edx, fj_delta                   ; the address as asked for
        mov     [edi], edx
        mov     [edi+4], ax
        mov     ebx, fj_v
        shl     ebx, 12
        mov     ecx, esi
        sub     ecx, ebx
        cmp     ecx, 8
        jbe     fh_1
        mov     ecx, 8
fh_1:   mov     [edi+6], cl
        mov     ebx, esi
        sub     ebx, ecx
        mov     ecx, fj_rend
        sub     ecx, ebx
        cmp     ecx, 32
        jbe     fh_2
        mov     ecx, 32
fh_2:   mov     [edi+7], cl
        mov     esi, ebx
        add     edi, 8
        cld
        rep     movsb
        inc     fj_nhits
        inc     fj_total
        or      eax, eax
        jnz     fh_3
        inc     eax
fh_3:   add     edx, eax
        jnc     fh_4
        mov     fj_last, 0                      ; ran off the end: done
        mov     edx, 1
fh_4:   mov     fj_cur, edx
        popad
        ret
fj_hit  endp

; Whose is the address in EAX?  The smallest segment of the system VM's
; descriptor table that holds it (fo_sel 0: none), and
; the module (fo_mod -> its name, counted; 0 if none) whose segment that is.
fj_who  proc near
        pushad
        mov     fo_addr, eax
        xor     ecx, ecx
        mov     fo_sel, ecx
        mov     fo_base, ecx
        mov     fo_type, ecx
        mov     fo_mod, ecx
        mov     fo_limit, -1
        mov     edi, 7
fw_1:   push    0
        push    sys_vm
        push    edi
        VxDcall VMM_GetDescriptor
        add     esp, 12
        test    edx, 00008000h                  ; present
        jz      fw_2
        test    edx, 00001000h                  ; memory
        jz      fw_2
        call    fw_span                         ; EAX = base, ECX = limit
        mov     ebx, fo_addr
        sub     ebx, eax
        jb      fw_2
        cmp     ebx, ecx
        ja      fw_2
        cmp     ecx, 0FFFFFFh                   ; (not one that spans everything)
        ja      fw_2
        cmp     ecx, fo_limit
        jae     fw_2
        mov     fo_limit, ecx
        mov     fo_base, eax
        mov     fo_sel, edi
        shr     edx, 8
        and     edx, 0FFh
        mov     fo_type, edx
fw_2:   add     edi, 8
        cmp     edi, 10000h
        jb      fw_1
        cmp     fo_sel, 0
        jne     fw_3
        mov     fo_limit, 0
        jmp     fw_end
        ; --- the module with that segment
fw_3:   mov     edi, 7
fw_4:   push    0
        push    sys_vm
        push    edi
        VxDcall VMM_GetDescriptor
        add     esp, 12
        test    edx, 00008000h
        jz      fw_9
        test    edx, 00001000h
        jz      fw_9
        test    edx, 00800800h                  ; data, counted in bytes
        jnz     fw_9
        call    fw_span
        cmp     ecx, 60h
        jb      fw_9
        cmp     ecx, 0FFFFh
        ja      fw_9
        call    lin_present
        jc      fw_9
        cmp     word ptr [eax], 454Eh           ; 'NE'
        jne     fw_9
        movzx   ebx, word ptr [eax+26h]         ; its names: the first is its own
        lea     edx, [ebx+9]
        cmp     edx, ecx
        ja      fw_9
        lea     ebp, [eax+ebx]                  ; EBP -> the name
        mov     edx, fo_sel
        xor     edx, edi
        and     edx, 0FFF8h
        jz      fw_mine                         ; the module's own table
        movzx   esi, word ptr [eax+1Ch]         ; its segments
        movzx   ebx, word ptr [eax+22h]
        imul    edx, esi, 10
        add     edx, ebx
        cmp     edx, ecx
        ja      fw_9
        or      esi, esi
        jz      fw_9
        add     ebx, eax
fw_5:   movzx   edx, word ptr [ebx+8]           ; a segment's handle
        xor     edx, fo_sel
        and     edx, 0FFF8h
        jz      fw_mine
        add     ebx, 10
        dec     esi
        jnz     fw_5
        jmp     fw_9
fw_mine:
        mov     fo_mod, ebp
        jmp     fw_end
fw_9:   add     edi, 8
        cmp     edi, 10000h
        jb      fw_4
fw_end: popad
        ret
fj_who  endp

; EDX:EAX = a descriptor -> EAX = its base, ECX = its limit (in bytes).
; EDX is kept.
fw_span proc near
        push    ebx
        mov     ecx, eax
        and     ecx, 0FFFFh
        mov     ebx, edx
        and     ebx, 000F0000h
        or      ecx, ebx
        test    edx, 00800000h                  ; counted in pages
        jz      fx_1
        shl     ecx, 12
        or      ecx, 0FFFh
fx_1:   shr     eax, 16
        mov     ebx, edx
        and     ebx, 0FFh
        shl     ebx, 16
        or      eax, ebx
        mov     ebx, edx
        and     ebx, 0FF000000h
        or      eax, ebx
        pop     ebx
        ret
fw_span endp

_LTEXT  ends
