;  vfile.inc - files and memory, answered by COMRADE's Windows device.
;
;  While Windows runs, the resident COMRADE hands every request down first
;  (resident.cpp, handle); these are answered here, with the same bytes on
;  the wire as the resident part's own answers:
;
;    FILE_READ  FILE_WRITE  DIR_LIST  FILE_ATTR  FILE_HASH
;    MEM_READ   MEM_WRITE   (the first megabyte, as the system VM has it)
;    WIN_PEEK   WIN_POKE    (any linear address)
;
;  Files go through Windows: INT 21h, run in the VM the request came in on
;  (nested execution), so through whatever file system Windows has there.
;  On Windows 95 the long-file-name calls (AX=71xxh) are used, and the plain
;  ones where a drive does not know them (AX=7100h comes back).  DOS reads
;  and writes straight from and into the resident part's own buffers, which
;  are V86 memory.  The resident part has checked that DOS can be called
;  (file_safe_now, or its INT 28h hook) before it passes a file request on.
;
;  A request that is not as expected, and memory that is not there to be
;  touched from ring 0, are left to the resident part: the handler returns
;  -1 ("not mine"), and api_proc answers with no opcode.
;
;  Each handler, as in comvxd.asm: EBX = VM, EDX -> request payload, ECX =
;  its length, EDI -> answer payload, EBP = room.  Returns EAX = the
;  answer's length, or -1.

OP_FILE_READ    equ 04h
OP_FILE_WRITE   equ 05h
OP_DIR_LIST     equ 06h
OP_FILE_ATTR    equ 07h
OP_MEM_READ     equ 08h
OP_MEM_WRITE    equ 09h
OP_FILE_HASH    equ 10h
OP_WIN_PEEK     equ 27h
OP_WIN_POKE     equ 28h

ST_NOT_FOUND    equ 1
ST_ACCESS       equ 2

WF_TRUNC        equ 1
WF_APPEND       equ 2

BLK_PSP         equ 8               ; word: the resident part's PSP
VF_CHUNK        equ 4096            ; FILE_RMAX (resident.cpp)
IFSMgr_Ring0_FileIO equ 00400032h   ; Windows 95's own file service, from ring 0 (v0_*, below)
R0_OPEN         equ 0D500h          ;   BX how (as INT 21h 6Ch), CX attributes, DL what to do, DH 0, ESI -> path: EAX = handle
R0_READ         equ 0D600h          ;   EBX handle, ECX bytes, EDX position, ESI -> buffer: EAX = bytes done
R0_WRITE        equ 0D601h
R0_CLOSE        equ 0D700h          ;   EBX handle
R0_SIZE         equ 0D800h          ;   EBX handle: EAX = the file's size
J_READ          equ 1                ; a job for application time (v0_*)
J_WRITE         equ 2
J_CLOSE         equ 3
J_MAX           equ 4096
VF_PATH_MAX     equ 259
VF_RECORD         equ 320             ; room for what a search fills in (a DTA, or the long-name record)
VF_HASH         equ 4096            ; a file is hashed in pieces of this, at most
V86_TOP         equ 110000h         ; the end of a VM's first megabyte and the HMA

;----------------------------------------------------------------------
_LDATA  segment dword public use32 'CODE'

vf_frame        dd      0           ; the caller's registers (set by api_proc)
vf_blk          dd      0           ; its request block (set by api_proc)
vf_vm           dd      0
vf_outp         dd      0           ; -> answer payload
vf_room         dd      0
vf_tail         dd      0           ; -> what follows the path in the request
vf_term         dd      0           ; -> the byte made the path's end, 0 = none
vf_offset       dd      0
vf_total        dd      0
vf_crc          dd      0
vf_len          dd      0           ; bytes asked for / to write
vf_n            dd      0           ; bytes done
vf_used         dd      0           ; DIR_LIST: bytes packed
vf_cap          dd      0           ;           room for them
vf_fd           dd      0           ;           -> the search record
vf_pte          dd      0
vf_in_off       dw      0           ; the request's payload, as DOS is told
vf_in_seg       dw      0
vf_out_off      dw      0           ; the answer's
vf_out_seg      dw      0
vf_path_off     dw      0
vf_data_off     dw      0
vf_ds           dw      0           ; registers for the next DOS call (vf_dos)
vf_es           dw      0
vf_si           dw      0
vf_di           dw      0
vf_res_es       dw      0           ; ES after the last DOS call
vf_psp_old      dw      0
vf_handle       dw      0
vf_start        dw      0
vf_count        dw      0
vf_dta_off      dw      0
vf_dta_seg      dw      0
vf_term_old     db      0
vf_lfn          db      0           ; 1: Windows 95, try the long-name calls
vf_long         db      0           ; DIR_LIST: 1 the search is a long-name one
vf_flags        db      0
vf_st           db      0
vf_more         db      0
vf_attr         db      0
                db      0
vf_lfn_bx       dw      0, 2, 2             ; vf_open's modes: how to open,
vf_lfn_dx       dw      1, 11h, 12h         ; and what to do (open / open or create / truncate or create)
vf_crc_tab      dd      000000000h, 01DB71064h, 03B6E20C8h, 026D930ACh
                dd      076DC4190h, 06B6B51F4h, 04DB26158h, 05005713Ch
                dd      0EDB88320h, 0F00F9344h, 0D6D6A3E8h, 0CB61B38Ch
                dd      09B64C2B0h, 086D3D2D4h, 0A00AE278h, 0BDBDF21Ch
vf_pathp        dd      0           ; -> the path in the request, vf_plen bytes
vf_plen         dd      0
vc_vm           dd      0           ; the file kept open between chunks (doc/PROTOCOL.md, "One file kept open"):
vc_pos          dd      0           ;   the VM it was opened in, where its next byte is, how long it is,
vc_size         dd      0
vc_plen         dd      0
vc_h0           dd      0           ;   Windows 95's handle, when vc_r0 (v0_*)
vf_datap        dd      0           ; -> FILE_WRITE's bytes
vc_handle       dw      0           ;   DOS's handle (in the resident part's table)
vc_r0           db      0           ;   1: opened with Windows 95's ring 0 file service, not through DOS
vf_r0n          db      0,0,0       ; (counts, for WIN_INFO's reader: requests answered that way)
vc_mode         db      0           ;   0 none, 1 open to read, 2 to write
vf_keep         db      0           ; this request: 1 the file may stay open
vf_share        dw      0           ; 40h: open it denying nothing
vc_path         db      VF_PATH_MAX+1 dup (0)
j_state         db      0           ; 0 none, 1 waiting for application time or running, 2 done: to be fetched
j_op            db      0
j_nowait        db      0           ; a close nobody waits for
j_keep          db      0
j_flags         db      0
j_st            db      0
j_kicks         dw      0
j_offset        dd      0
j_len           dd      0
j_n             dd      0
j_total         dd      0
j_rlen          dd      0
j_plen          dd      0
j_timer         dd      0
j_path          db      VF_PATH_MAX+1 dup (0)
j_buf           db      J_MAX+16 dup (0)    ; FILE_WRITE's bytes; then the answer (FILE_READ's bytes from +11)
vf_state        db      128 dup (0)         ; the caller's registers, kept over the DOS calls

_LDATA  ends

;----------------------------------------------------------------------
_LTEXT  segment dword public use32 'CODE'
        assume  cs:_LTEXT, ds:_LDATA, es:_LDATA, ss:_LDATA

; AL = a request's opcode: EAX = its handler here, 0 if it has none.
vf_find proc near
        cmp     al, OP_FILE_READ
        je      vff_read
        cmp     al, OP_FILE_WRITE
        je      vff_write
        cmp     al, OP_DIR_LIST
        je      vff_dir
        cmp     al, OP_FILE_ATTR
        je      vff_attr
        cmp     al, OP_FILE_HASH
        je      vff_hash
        cmp     al, OP_MEM_READ
        je      vff_mrd
        cmp     al, OP_MEM_WRITE
        je      vff_mwr
        cmp     al, OP_WIN_PEEK
        je      vff_peek
        cmp     al, OP_WIN_POKE
        je      vff_poke
        xor     eax, eax
        ret
vff_read:
        mov     eax, offset vf_do_read
        ret
vff_write:
        mov     eax, offset vf_do_write
        ret
vff_dir:
        mov     eax, offset vf_do_dir
        ret
vff_attr:
        mov     eax, offset vf_do_attr
        ret
vff_hash:
        mov     eax, offset vf_do_hash
        ret
vff_mrd:
        mov     eax, offset vf_do_mrd
        ret
vff_mwr:
        mov     eax, offset vf_do_mwr
        ret
vff_peek:
        mov     eax, offset vf_do_peek
        ret
vff_poke:
        mov     eax, offset vf_do_poke
        ret
vf_find endp

;----------------------------------------------------------------------
; The pieces the file handlers share.

; Note where everything is.  EBX = VM, EDI -> answer, EBP = room.
vf_setup proc near
        push    esi
        mov     vf_vm, ebx
        mov     vf_outp, edi
        mov     vf_room, ebp
        mov     vf_term, 0
        mov     esi, vf_blk
        mov     ax, [esi+RQ_IN]
        mov     vf_in_off, ax
        mov     ax, [esi+RQ_IN+2]
        mov     vf_in_seg, ax
        mov     ax, [esi+RQ_OUT]
        mov     vf_out_off, ax
        mov     ax, [esi+RQ_OUT+2]
        mov     vf_out_seg, ax
        mov     vf_lfn, 0
        cmp     vmm_ver, 0400h
        jb      vfs_1
        mov     vf_lfn, 1
vfs_1:  pop     esi
        ret
vf_setup endp

; The request starts [path length:2][path]; EAX = how many bytes must follow
; the path.  EDX -> payload, ECX = its length.  Carry if it is not so; else
; vf_tail -> what follows the path, vf_path_off = the path for DOS.
vf_path proc near
        push    esi
        push    ebx
        cmp     ecx, 2
        jb      vfp_bad
        movzx   ebx, word ptr [edx]
        or      ebx, ebx
        jz      vfp_bad
        cmp     ebx, VF_PATH_MAX
        ja      vfp_bad
        lea     esi, [ebx+eax+2]
        cmp     esi, ecx
        ja      vfp_bad
        lea     esi, [edx+ebx+2]
        mov     vf_tail, esi
        mov     vf_plen, ebx
        lea     esi, [edx+2]
        mov     vf_pathp, esi
        mov     ax, vf_in_off
        add     ax, 2
        mov     vf_path_off, ax
        pop     ebx
        pop     esi
        clc
        ret
vfp_bad:
        pop     ebx
        pop     esi
        stc
        ret
vf_path endp

; DOS wants the path to end in a zero: put one after it, where the next field
; of the request (already read) or the frame's check bytes are; vf_unterm
; puts back what was there.
vf_zterm proc near
        push    eax
        push    esi
        mov     esi, vf_tail
        mov     vf_term, esi
        mov     al, [esi]
        mov     vf_term_old, al
        mov     byte ptr [esi], 0
        pop     esi
        pop     eax
        ret
vf_zterm endp

vf_unterm proc near
        push    eax
        push    esi
        mov     esi, vf_term
        or      esi, esi
        jz      vfu_1
        mov     al, vf_term_old
        mov     [esi], al
        mov     vf_term, 0
vfu_1:  pop     esi
        pop     eax
        ret
vf_unterm endp

; Around a handler's DOS calls: keep the caller's registers, and have the VM
; ready to run code for us.
vf_begin proc near
        push    edi
        mov     edi, offset vf_state
        VxDcall VMM_Save_Client_State
        pop     edi
        VxDcall VMM_Begin_Nest_V86_Exec
        ret
vf_begin endp

vf_end proc near
        VxDcall VMM_End_Nest_Exec
        push    esi
        mov     esi, offset vf_state
        VxDcall VMM_Restore_Client_State
        pop     esi
        ret
vf_end endp

; INT 21h in the VM.  AX BX CX DX as DOS takes them; DS ES SI DI from vf_ds
; vf_es vf_si vf_di.  Back: AX BX CX DX as DOS left them, vf_res_es, and
; carry as DOS set it.  (The carry is set going in: a DOS that does not know
; a 71xxh call leaves it.)  The other registers are kept.
vf_dos proc near
        push    ebp
        mov     ebp, vf_frame
        mov     [ebp+Client_EAX], ax
        mov     [ebp+Client_EBX], bx
        mov     [ebp+Client_ECX], cx
        mov     [ebp+Client_EDX], dx
        mov     ax, vf_si
        mov     [ebp+Client_ESI], ax
        mov     ax, vf_di
        mov     [ebp+Client_EDI], ax
        mov     ax, vf_ds
        mov     [ebp+Client_DS], ax
        mov     ax, vf_es
        mov     [ebp+Client_ES], ax
        or      byte ptr [ebp+Client_EFlags], 1
        push    esi
        push    edi
        mov     eax, 21h
        VxDcall VMM_Exec_Int
        pop     edi
        pop     esi
        mov     ax, [ebp+Client_ES]
        mov     vf_res_es, ax
        mov     ax, [ebp+Client_EAX]
        mov     bx, [ebp+Client_EBX]
        mov     cx, [ebp+Client_ECX]
        mov     dx, [ebp+Client_EDX]
        test    byte ptr [ebp+Client_EFlags], 1
        pop     ebp
        jz      vfd_ok
        stc
vfd_ok: ret
vf_dos endp

; Open files as the resident COMRADE, not as whatever program runs: its own
; handle table, nobody else's.  vf_psp_out puts the program's PSP back.
vf_psp_in proc near
        mov     ah, 51h
        call    vf_dos
        mov     vf_psp_old, bx
        mov     eax, blk_lin
        mov     ebx, vf_vm
        add     eax, [ebx+CB_High_Linear]
        mov     bx, [eax+BLK_PSP]
        or      bx, bx
        jz      vpi_none
        mov     ah, 50h
        call    vf_dos
        ret
vpi_none:
        mov     vf_psp_old, 0
        ret
vf_psp_in endp

vf_psp_out proc near
        mov     bx, vf_psp_old
        or      bx, bx
        jz      vpo_1
        mov     ah, 50h
        call    vf_dos
vpo_1:  ret
vf_psp_out endp

; A DOS error (AX) as a status (AL): 2, 3 not found; 5 access; else other.
vf_err proc near
        cmp     ax, 2
        je      vfe_nf
        cmp     ax, 3
        je      vfe_nf
        cmp     ax, 5
        je      vfe_acc
        mov     al, ST_OTHER
        ret
vfe_nf: mov     al, ST_NOT_FOUND
        ret
vfe_acc:
        mov     al, ST_ACCESS
        ret
vf_err endp

; Open the path.  AL = 0 to read, 1 to write (made if not there), 2 to write
; afresh.  Carry clear: vf_handle.  Carry: AX = DOS's error.
vf_open proc near
        push    esi
        movzx   esi, al
        cmp     vf_lfn, 0
        je      vfo_plain
        mov     ax, vf_in_seg
        mov     vf_ds, ax
        mov     ax, vf_path_off
        mov     vf_si, ax
        mov     vf_di, 0
        mov     bx, vf_lfn_bx[esi*2]
        or      bx, vf_share
        mov     dx, vf_lfn_dx[esi*2]
        xor     cx, cx
        mov     ax, 716Ch
        call    vf_dos
        jnc     vfo_got
        cmp     ax, 7100h
        jne     vfo_fail
vfo_plain:
        mov     ax, vf_in_seg
        mov     vf_ds, ax
        mov     dx, vf_path_off
        cmp     esi, 2
        je      vfo_make
        mov     ax, 3D00h
        cmp     esi, 0
        je      vfo_p1
        mov     ax, 3D02h
vfo_p1: or      ax, vf_share
        call    vf_dos
        jnc     vfo_got
        cmp     esi, 0
        je      vfo_fail
vfo_make:
        mov     vf_keep, 0                      ; (made the old way: not one to keep)
        mov     dx, vf_path_off
        xor     cx, cx
        mov     ah, 3Ch
        call    vf_dos
        jc      vfo_fail
vfo_got:
        mov     vf_handle, ax
        pop     esi
        clc
        ret
vfo_fail:
        pop     esi
        stc
        ret
vf_open endp

;----------------------------------------------------------------------
; One file kept open between the chunks of a transfer.  All of these run
; between vf_psp_in and vf_psp_out.

; vf_open for a request that may keep its file (vf_keep): opened denying
; nothing, and if DOS will not have that, the old way and not kept.
vf_open_k proc near
        push    ecx
        movzx   ecx, al
        mov     vf_share, 0
        cmp     vf_keep, 0
        je      vok_1
        mov     vf_share, 40h
vok_1:  call    vf_open
        jnc     vok_ok
        cmp     vf_share, 0
        je      vok_bad
        mov     vf_share, 0
        mov     vf_keep, 0
        mov     eax, ecx
        call    vf_open
        jnc     vok_ok
vok_bad:
        pop     ecx
        stc
        ret
vok_ok: pop     ecx
        clc
        ret
vf_open_k endp

; AL = 1 to read, 2 to write.  Zero flag: the open file is this request's
; (same way, same VM, same path), and vf_handle is its handle.
vc_same proc near
        push    esi
        push    edi
        push    ecx
        cmp     vc_r0, 0
        jne     vcs_x
        cmp     al, vc_mode
        jne     vcs_x
        mov     ecx, vf_vm
        cmp     ecx, vc_vm
        jne     vcs_x
        mov     ecx, vf_plen
        cmp     ecx, vc_plen
        jne     vcs_x
        mov     esi, vf_pathp
        mov     edi, offset vc_path
        cld
        repe    cmpsb
        jne     vcs_x
        mov     cx, vc_handle
        mov     vf_handle, cx
        cmp     al, al
vcs_x:  pop     ecx
        pop     edi
        pop     esi
        ret
vc_same endp

; The file just opened (vf_handle) is the one kept: AL = 1 or 2.
vc_note proc near
        push    esi
        push    edi
        push    ecx
        mov     vc_mode, al
        mov     vc_r0, 0
        mov     cx, vf_handle
        mov     vc_handle, cx
        mov     ecx, vf_vm
        mov     vc_vm, ecx
        mov     vc_pos, 0
        mov     ecx, vf_plen
        mov     vc_plen, ecx
        mov     esi, vf_pathp
        mov     edi, offset vc_path
        cld
        rep     movsb
        pop     ecx
        pop     edi
        pop     esi
        ret
vc_note endp

; Close the kept file, if there is one.
vc_drop proc near
        cmp     vc_mode, 0
        je      vcd_x
        mov     vc_mode, 0
        cmp     vc_r0, 0
        jne     v0_close
        mov     bx, vc_handle
        mov     ah, 3Eh
        call    vf_dos
vcd_x:  ret
vc_drop endp

; Tell the resident part what is kept (RQ_FH): 0 nothing; on Windows 3.1
; the handle + 1, which is DOS's own and the resident part can close when
; Windows has gone; FFFFh on Windows 95, whose handles end with it.
vc_tell proc near
        push    eax
        push    esi
        xor     eax, eax
        cmp     vc_mode, 0
        je      vct_1
        mov     ax, 0FFFFh
        cmp     vmm_ver, 0400h
        jae     vct_1
        mov     ax, vc_handle
        inc     ax
vct_1:  mov     esi, vf_blk
        mov     [esi+RQ_FH], ax
        pop     esi
        pop     eax
        ret
vc_tell endp

;----------------------------------------------------------------------
; Windows 95 only: FILE_READ and FILE_WRITE with Windows' own file service
; for ring 0 (IFSMgr_Ring0_FileIO) in place of INT 21h run in the VM: no
; VM's registers to keep and no switch into it and back for every call,
; long names as they are, and a handle that is no VM's, so the file kept
; between chunks is there wherever the next request comes in.
;
; The service may block, and a request comes in on an interrupt in whatever
; the VM was doing - possibly a file call of its own, half done.  (Called
; from there it stopped Windows within a minute.)  So the request is only
; noted here (v0_queue) and the resident part told "later" (RQ_LATER); the
; work is done at application time (v0_appy, through the shell, as wnet.inc
; gets its own), and the resident part, called as for an event (ev_tsr),
; fetches the answer with FILE_READ and a payload of one byte (v0_fetch).
; It keeps the request's frame where it is meanwhile and answers nothing
; else that touches files.  The handle is closed the same way (a job with
; no answer); a request that must wait for that is run again when it is
; done (RQ_LATER = 2).
;
; Tried when the resident part can wait (RQ_HOLD), the path is a whole one
; ("X:\..."; ring 0 has no current drive or directory), on C: or above (a
; floppy with no disk in it asks questions better asked in the VM), and
; plain ASCII (the service takes Windows' character set, the request has
; DOS's).  Everything else goes the INT 21h way as before.


; Carry clear: this request may go to ring 0.  (vf_len is set.)
v0_ok   proc near
        push    esi
        push    ecx
        cmp     vmm_ver, 0400h
        jb      v0k_no
        cmp     j_state, 0
        jne     v0k_no
        mov     esi, vf_blk
        cmp     word ptr [esi+RQ_HOLD], 0
        je      v0k_no
        cmp     vf_len, J_MAX
        ja      v0k_no
        cmp     vc_mode, 0                      ; a file kept open through DOS: that way goes on
        je      v0k_1
        cmp     vc_r0, 0
        je      v0k_no
v0k_1:  mov     esi, vf_pathp
        mov     ecx, vf_plen
        cmp     ecx, 4
        jb      v0k_no
        mov     al, [esi]
        and     al, 0DFh
        cmp     al, 'C'
        jb      v0k_no
        cmp     al, 'Z'
        ja      v0k_no
        cmp     word ptr [esi+1], 5C3Ah         ; ":\"
        jne     v0k_no
v0k_2:  test    byte ptr [esi], 80h
        jnz     v0k_no
        inc     esi
        loop    v0k_2
        pop     ecx
        pop     esi
        clc
        ret
v0k_no: pop     ecx
        pop     esi
        stc
        ret
v0_ok   endp

; Ask for application time for the job.  Carry: Windows gives none (yet).
v0_ask  proc near
        pushad
        mov     j_state, 1
        push    0
        push    0
        push    0
        push    offset v0_appy
        VxDcall SHELL_CallAtAppyTime
        add     esp, 16
        or      eax, eax
        popad
        jnz     v0a_ok
        mov     j_state, 0
        stc
        ret
v0a_ok: clc
        ret
v0_ask  endp

; Note the request (AL = J_READ or J_WRITE) and ask for its time.  Carry:
; not taken.
v0_queue proc near
        push    esi
        push    edi
        push    ecx
        mov     j_op, al
        mov     j_nowait, 0
        mov     cl, vf_keep
        mov     j_keep, cl
        mov     cl, vf_flags
        mov     j_flags, cl
        mov     ecx, vf_offset
        mov     j_offset, ecx
        mov     ecx, vf_len
        mov     j_len, ecx
        mov     ecx, vf_plen
        mov     j_plen, ecx
        mov     esi, vf_pathp
        mov     edi, offset j_path
        cld
        rep     movsb
        mov     byte ptr [edi], 0
        cmp     al, J_WRITE
        jne     v0q_1
        mov     ecx, vf_len
        mov     esi, vf_datap
        mov     edi, offset j_buf
        rep     movsb
v0q_1:  pop     ecx
        pop     edi
        pop     esi
        call    v0_ask
        ret
v0_queue endp

; The answer to a request that was queued, or must wait for a close: none
; now (RQ_LATER = 1).
v0_later proc near
        push    esi
        mov     esi, vf_blk
        mov     word ptr [esi+RQ_LATER], 1
        pop     esi
        call    vc_tell
        or      eax, -1
        ret
v0_later endp

; A request for the INT 21h way finds a file open the ring 0 way: that is
; closed first, at its time, and the request run again (or, if the resident
; part cannot wait, left to its own DOS calls).
v0_bump proc near
        cmp     j_state, 0
        jne     v0b_no
        mov     esi, vf_blk
        cmp     word ptr [esi+RQ_HOLD], 0
        je      v0b_no
        mov     j_op, J_CLOSE
        mov     j_nowait, 0
        call    v0_ask
        jc      v0b_no
        jmp     v0_later
v0b_no: call    vc_tell
        or      eax, -1
        ret
v0_bump endp

; Application time (the shell's call: C, our registers kept).
v0_appy proc near
        pushad
        cmp     j_state, 1
        jne     v0y_x
        cmp     j_op, J_READ
        je      v0y_r
        cmp     j_op, J_WRITE
        je      v0y_w
        call    vc_drop                         ; J_CLOSE
        mov     j_rlen, 0
        cmp     j_nowait, 0
        je      v0y_d
        mov     j_state, 0
        jmp     v0y_x
v0y_r:  mov     j_n, 0
        mov     j_total, 0
        call    v0_read
        mov     edi, offset j_buf
        mov     al, j_st
        mov     [edi], al
        mov     eax, j_total
        mov     [edi+1], eax
        mov     eax, j_offset
        mov     [edi+5], eax
        mov     eax, j_n
        mov     [edi+9], ax
        add     eax, 11
        mov     j_rlen, eax
        jmp     v0y_d
v0y_w:  mov     j_n, 0
        call    v0_write
        mov     edi, offset j_buf
        mov     al, j_st
        mov     [edi], al
        mov     eax, j_n
        mov     [edi+1], eax
        mov     j_rlen, 5
v0y_d:  mov     j_kicks, 0
        mov     j_state, 2
        call    v0_kick
v0y_x:  popad
        ret
v0_appy endp

; Have the resident part come for the answer; and again every 10 ms until it
; has (its core may be busy when we call).
v0_kick proc near
        pushad
        mov     esi, offset ev_tsr
        call    sys_event
        cmp     j_timer, 0
        jne     v0i_x
        mov     eax, 10
        xor     edx, edx
        mov     esi, offset v0_tick
        VxDcall VMM_Set_Global_Time_Out
        mov     j_timer, esi
v0i_x:  popad
        ret
v0_kick endp

v0_tick proc near
        mov     j_timer, 0
        cmp     j_state, 2
        jne     v0t_x
        inc     j_kicks
        call    v0_kick
v0t_x:  ret
v0_tick endp

; FILE_READ with a payload of one byte, from the resident part alone: the
; job's answer, if it is done.  RQ_LATER = 3 with an answer to send, 2 with
; none (a close: the request that waited is to be run again).
v0_fetch proc near
        cmp     j_state, 2
        jne     v0f_no
        mov     ecx, j_rlen
        cmp     ecx, ebp
        ja      v0f_no
        push    esi
        mov     esi, vf_blk
        mov     word ptr [esi+RQ_LATER], 3
        or      ecx, ecx
        jnz     v0f_1
        mov     word ptr [esi+RQ_LATER], 2
v0f_1:  mov     esi, offset j_buf
        cld
        rep     movsb
        pop     esi
        mov     j_state, 0
        call    vc_tell
        mov     eax, j_rlen
        ret
v0f_no: or      eax, -1
        ret
v0_fetch endp

; (vc_drop's other half) close Windows 95's handle.  Application time only.
v0_close proc near
        mov     vc_r0, 0
        push    ebx
        mov     eax, R0_CLOSE
        mov     ebx, vc_h0
        VxDcall IFSMgr_Ring0_FileIO
        pop     ebx
        ret
v0_close endp

; AL = 1 or 2.  Zero flag: the file kept open is the job's, opened this way.
v0_same proc near
        push    esi
        push    edi
        push    ecx
        cmp     vc_r0, 1
        jne     v0s_x
        cmp     al, vc_mode
        jne     v0s_x
        mov     ecx, j_plen
        cmp     ecx, vc_plen
        jne     v0s_x
        mov     esi, offset j_path
        mov     edi, offset vc_path
        cld
        repe    cmpsb
v0s_x:  pop     ecx
        pop     edi
        pop     esi
        ret
v0_same endp

; Open the job's path: BX = how, DX = what to do, AL = 1 or 2.  Carry if
; Windows would not (AX = why).
v0_open proc near
        push    esi
        push    edi
        push    ecx
        push    eax
        call    vc_drop
        mov     eax, R0_OPEN
        xor     ecx, ecx
        mov     esi, offset j_path
        VxDcall IFSMgr_Ring0_FileIO
        jc      v0o_no
        mov     vc_h0, eax
        pop     eax
        mov     vc_mode, al
        mov     vc_r0, 1
        mov     ecx, j_plen
        mov     vc_plen, ecx
        mov     esi, offset j_path
        mov     edi, offset vc_path
        cld
        rep     movsb
        pop     ecx
        pop     edi
        pop     esi
        clc
        ret
v0o_no: pop     ecx                             ; (the mode; AX is the error)
        pop     ecx
        pop     edi
        pop     esi
        stc
        ret
v0_open endp

; EAX = the open file's size now.
v0_size proc near
        push    ebx
        mov     eax, R0_SIZE
        mov     ebx, vc_h0
        VxDcall IFSMgr_Ring0_FileIO
        jnc     v0z_1
        xor     eax, eax
v0z_1:  pop     ebx
        ret
v0_size endp

; The job's FILE_READ: j_st, j_total, j_n, and the bytes at j_buf + 11.
v0_read proc near
        mov     al, 1
        call    v0_same
        je      v0r_1
        mov     al, 1
        mov     bx, 0040h                       ; to read, denying nothing
        mov     dx, 0001h                       ; it must be there
        call    v0_open
        jc      v0r_bad
        call    v0_size
        mov     vc_size, eax
v0r_1:  mov     j_st, ST_OK
        mov     eax, R0_READ
        mov     ebx, vc_h0
        mov     ecx, j_len
        mov     edx, j_offset
        mov     esi, offset j_buf + 11
        VxDcall IFSMgr_Ring0_FileIO
        jc      v0r_err
        mov     j_n, eax                        ; (the count comes back in EAX)
        cmp     eax, j_len
        jae     v0r_full
        or      eax, eax                        ; fewer than asked: the end, as it is now
        jnz     v0r_2
        mov     ecx, j_offset
        cmp     ecx, vc_size
        jae     v0r_nk
v0r_2:  add     eax, j_offset
        mov     vc_size, eax
        jmp     v0r_nk
v0r_full:
        add     eax, j_offset
        cmp     eax, vc_size
        jb      v0r_cl
        je      v0r_nk                          ; that was the last of it
        push    eax
        call    v0_size                         ; it grew
        mov     vc_size, eax
        pop     ecx
        cmp     ecx, eax
        jae     v0r_nk
        jmp     v0r_cl
v0r_err:
        call    vf_err
        mov     j_st, al
v0r_nk: mov     j_keep, 0
v0r_cl: mov     eax, vc_size
        mov     j_total, eax
        cmp     j_keep, 0
        jne     v0r_ok
        call    vc_drop
v0r_ok: ret
v0r_bad:
        call    vf_err
        mov     j_st, al
        ret
v0_read endp

; The job's FILE_WRITE: j_st and j_n.
v0_write proc near
        test    j_flags, WF_TRUNC
        jnz     v0w_new
        mov     al, 2
        call    v0_same
        je      v0w_1
        mov     dx, 0011h                       ; open it, or make it
        jmp     v0w_op
v0w_new:
        mov     dx, 0012h                       ; cut it, or make it
v0w_op: mov     al, 2
        mov     bx, 0042h                       ; to read and write, denying nothing
        call    v0_open
        jc      v0w_bad
v0w_1:  mov     j_st, ST_OK
        mov     edx, j_offset
        test    j_flags, WF_APPEND
        jz      v0w_2
        call    v0_size
        mov     edx, eax
v0w_2:  cmp     j_len, 0
        je      v0w_cl
        mov     eax, R0_WRITE
        mov     ebx, vc_h0
        mov     ecx, j_len
        mov     esi, offset j_buf
        VxDcall IFSMgr_Ring0_FileIO
        jc      v0w_err
        mov     j_n, eax
        cmp     eax, j_len
        jae     v0w_cl
        mov     j_keep, 0                       ; the disk is full
        jmp     v0w_cl
v0w_err:
        call    vf_err
        mov     j_st, al
        mov     j_keep, 0
v0w_cl: cmp     j_keep, 0
        jne     v0w_ok
        call    vc_drop                         ; the last chunk: closed, so on the disk, before the answer goes
v0w_ok: ret
v0w_bad:
        call    vf_err
        mov     j_st, al
        ret
v0_write endp

vf_close proc near
        mov     bx, vf_handle
        mov     ah, 3Eh
        call    vf_dos
        ret
vf_close endp

; FILE_READ with no payload at all, from the resident part alone: close the
; kept file (the transfer stopped coming, or another request is here).
vf_release proc near
        call    vf_setup
        cmp     vc_mode, 0
        je      vrl_1
        cmp     vc_r0, 0
        je      vrl_0
        cmp     j_state, 0                      ; Windows 95's own handle: closed at application time
        jne     vrl_1
        mov     j_op, J_CLOSE
        mov     j_nowait, 1
        mov     esi, vf_blk
        cmp     word ptr [esi+RQ_HOLD], 0
        je      vrl_9
        mov     j_nowait, 0
vrl_9:  call    v0_ask
        jc      vrl_1
        cmp     j_nowait, 0
        jne     vrl_1
        mov     word ptr [esi+RQ_LATER], 1      ; and whoever asked waits for that
        jmp     vrl_1
vrl_0:  call    vf_begin
        call    vf_psp_in
        call    vc_drop
        call    vf_psp_out
        call    vf_end
vrl_1:  call    vc_tell
        xor     eax, eax
        ret
vf_release endp

; Move the file's position: AL = from where (0 start, 2 end), EDX = offset.
; EAX = the new position, 0 if DOS refused.
vf_seek proc near
        mov     ah, 42h
        mov     ecx, edx
        shr     ecx, 16
        mov     bx, vf_handle
        call    vf_dos
        jc      vsk_0
        shl     edx, 16
        mov     dx, ax
        mov     eax, edx
        ret
vsk_0:  xor     eax, eax
        ret
vf_seek endp

;----------------------------------------------------------------------
; FILE_READ [path length:2][path][offset:4][max:2]
;        -> [status][file size:4][offset:4][n:2][n bytes]
vf_do_read proc near
        or      ecx, ecx
        jz      vf_release
        cmp     ecx, 1
        je      v0_fetch
        call    vf_setup
        mov     eax, 6
        call    vf_path
        jc      vf_not_mine
        mov     esi, vf_tail
        mov     vf_keep, 0
        lea     eax, [esi+7]
        sub     eax, edx
        cmp     eax, ecx
        ja      vrd_0                           ; no flags byte: an older bridge
        mov     al, [esi+6]
        and     al, 1                           ; RF_KEEP
        mov     vf_keep, al
vrd_0:  mov     eax, [esi]
        mov     vf_offset, eax
        movzx   eax, word ptr [esi+4]
        cmp     eax, VF_CHUNK
        jbe     vrd_1
        mov     eax, VF_CHUNK
vrd_1:  mov     ecx, vf_room
        sub     ecx, 11
        cmp     eax, ecx
        jbe     vrd_2
        mov     eax, ecx
vrd_2:  mov     vf_len, eax
        mov     vf_total, 0
        mov     vf_n, 0
        call    vf_zterm
        call    v0_ok
        jc      vrd_dos
        mov     al, J_READ
        call    v0_queue
        jc      vrd_dos
        call    vf_unterm
        jmp     v0_later
vrd_dos:
        cmp     vc_mode, 0
        je      vrd_go
        cmp     vc_r0, 0
        je      vrd_go
        call    vf_unterm
        jmp     v0_bump
vrd_go:
        call    vf_begin
        call    vf_psp_in
        mov     al, 1
        call    vc_same
        je      vrd_have
        call    vc_drop
        xor     al, al
        call    vf_open_k
        jnc     vrd_3
        call    vf_err
        mov     vf_st, al
        jmp     vrd_out
vrd_3:  mov     al, 1
        call    vc_note
        mov     al, 2
        xor     edx, edx
        call    vf_seek                         ; the end: the file's size
        mov     vc_size, eax
        mov     vc_pos, eax
vrd_have:
        mov     eax, vf_offset
        cmp     eax, vc_pos
        je      vrd_5
        xor     al, al
        mov     edx, vf_offset
        call    vf_seek
        mov     vc_pos, eax
vrd_5:  mov     vf_st, ST_OK
        mov     eax, vf_offset
        cmp     eax, vc_size
        jb      vrd_6
        cmp     vf_keep, 0
        je      vrd_nk                          ; at or past the end: no bytes (kept open, it may have grown: ask)
vrd_6:  mov     ax, vf_out_seg
        mov     vf_ds, ax
        mov     dx, vf_out_off
        add     dx, 11
        mov     ecx, vf_len
        mov     bx, vf_handle
        mov     ah, 3Fh
        call    vf_dos
        jc      vrd_err
        movzx   eax, ax
        mov     vf_n, eax
        add     vc_pos, eax
        cmp     eax, vf_len
        jae     vrd_full
        or      eax, eax                        ; fewer than asked: the end, as it is now
        jnz     vrd_7
        mov     ecx, vf_offset
        cmp     ecx, vc_size
        jae     vrd_nk
vrd_7:  add     eax, vf_offset
        mov     vc_size, eax
        jmp     vrd_nk
vrd_full:
        mov     eax, vc_pos
        cmp     eax, vc_size
        jb      vrd_cl
        je      vrd_nk                          ; that was the last of it
        mov     al, 2                           ; it grew: how long is it now
        xor     edx, edx
        call    vf_seek
        mov     vc_size, eax
        xor     al, al
        mov     edx, vc_pos
        call    vf_seek
        mov     eax, vc_pos
        cmp     eax, vc_size
        jae     vrd_nk
        jmp     vrd_cl
vrd_err:
        call    vf_err
        mov     vf_st, al
vrd_nk: mov     vf_keep, 0
vrd_cl: mov     eax, vc_size
        mov     vf_total, eax
        cmp     vf_keep, 0
        jne     vrd_out
        call    vc_drop
vrd_out:
        call    vf_psp_out
        call    vf_end
        call    vf_unterm
        call    vc_tell
        mov     edi, vf_outp
        mov     al, vf_st
        mov     [edi], al
        mov     eax, vf_total
        mov     [edi+1], eax
        mov     eax, vf_offset
        mov     [edi+5], eax
        mov     eax, vf_n
        mov     [edi+9], ax
        add     eax, 11
        ret
vf_do_read endp

; Anything a handler will not answer.
vf_not_mine proc near
        call    vf_unterm
        or      eax, -1
        ret
vf_not_mine endp

; FILE_WRITE [path length:2][path][flags][offset:4][n:2][n bytes]
;         -> [status][written:4]
vf_do_write proc near
        call    vf_setup
        mov     eax, 7
        call    vf_path
        jc      vf_not_mine
        mov     esi, vf_tail
        mov     al, [esi]
        mov     vf_flags, al
        mov     eax, [esi+1]
        mov     vf_offset, eax
        movzx   eax, word ptr [esi+5]
        mov     vf_len, eax
        add     esi, 7
        sub     esi, edx                        ; where the bytes start in the payload
        add     eax, esi
        cmp     eax, ecx
        ja      vf_not_mine                     ; fewer bytes than it says
        mov     ax, vf_in_off
        add     ax, si
        mov     vf_data_off, ax
        add     esi, edx
        mov     vf_datap, esi
        mov     vf_n, 0
        mov     al, vf_flags
        shr     al, 2
        and     al, 1                           ; WF_KEEP
        mov     vf_keep, al
        call    vf_zterm
        call    v0_ok
        jc      vwr_dos
        mov     al, J_WRITE
        call    v0_queue
        jc      vwr_dos
        call    vf_unterm
        jmp     v0_later
vwr_dos:
        cmp     vc_mode, 0
        je      vwr_go
        cmp     vc_r0, 0
        je      vwr_go
        call    vf_unterm
        jmp     v0_bump
vwr_go:
        call    vf_begin
        call    vf_psp_in
        test    vf_flags, WF_TRUNC
        jnz     vwr_new
        mov     al, 2
        call    vc_same
        je      vwr_have
vwr_new:
        call    vc_drop
        mov     al, 1
        test    vf_flags, WF_TRUNC
        jz      vwr_1
        mov     al, 2
vwr_1:  call    vf_open_k
        jnc     vwr_2
        call    vf_err
        mov     vf_st, al
        jmp     vwr_out
vwr_2:  mov     al, 2
        call    vc_note
vwr_have:
        test    vf_flags, WF_APPEND
        jz      vwr_3
        mov     al, 2
        xor     edx, edx
        jmp     vwr_4
vwr_3:  mov     edx, vf_offset
        cmp     edx, vc_pos
        je      vwr_5
        xor     al, al
vwr_4:  call    vf_seek
        mov     vc_pos, eax
vwr_5:  mov     vf_st, ST_OK
        cmp     vf_len, 0
        je      vwr_cl                          ; no bytes: the file is made, or cut, and that is all
        mov     ax, vf_in_seg
        mov     vf_ds, ax
        mov     dx, vf_data_off
        mov     ecx, vf_len
        mov     bx, vf_handle
        mov     ah, 40h
        call    vf_dos
        jc      vwr_err
        movzx   eax, ax
        mov     vf_n, eax
        add     vc_pos, eax
        cmp     eax, vf_len
        jae     vwr_cl
        mov     vf_keep, 0                      ; the disk is full
        jmp     vwr_cl
vwr_err:
        call    vf_err
        mov     vf_st, al
        mov     vf_keep, 0
vwr_cl: cmp     vf_keep, 0
        jne     vwr_out
        call    vc_drop                         ; the last chunk: on the disk before the answer goes
vwr_out:
        call    vf_psp_out
        call    vf_end
        call    vf_unterm
        call    vc_tell
        mov     edi, vf_outp
        mov     al, vf_st
        mov     [edi], al
        mov     eax, vf_n
        mov     [edi+1], eax
        mov     eax, 5
        ret
vf_do_write endp

; FILE_ATTR [path length:2][path][set][attributes] -> [status][attributes]
;   No handle, so no change of PSP: a path without a drive or directory is
;   the running program's, as with the resident part.
vf_do_attr proc near
        call    vf_setup
        mov     eax, 2
        call    vf_path
        jc      vf_not_mine
        mov     esi, vf_tail
        mov     al, [esi]
        mov     vf_flags, al
        mov     al, [esi+1]
        and     al, 27h                         ; read-only, hidden, system, archive
        mov     vf_attr, al
        call    vf_zterm
        call    vf_begin
        mov     ax, vf_in_seg
        mov     vf_ds, ax
        cmp     vf_flags, 0
        je      vat_get
        mov     bl, 1
        movzx   cx, vf_attr
        call    vf_attr_call
        jc      vat_err
vat_get:
        xor     bl, bl
        xor     cx, cx
        call    vf_attr_call
        jc      vat_err
        mov     vf_attr, cl
        mov     vf_st, ST_OK
        jmp     vat_out
vat_err:
        call    vf_err
        mov     vf_st, al
        mov     vf_attr, 0
vat_out:
        call    vf_end
        call    vf_unterm
        mov     edi, vf_outp
        mov     al, vf_st
        mov     [edi], al
        mov     al, vf_attr
        mov     [edi+1], al
        mov     eax, 2
        ret
vf_do_attr endp

; BL = 0 get, 1 set (CX = the attributes).  Back: CX, carry and AX as DOS's.
vf_attr_call proc near
        push    ebx
        push    ecx
        cmp     vf_lfn, 0
        je      vac_plain
        mov     dx, vf_path_off
        mov     ax, 7143h
        call    vf_dos
        jnc     vac_ok
        cmp     ax, 7100h
        jne     vac_fail
        mov     ecx, [esp]
        mov     ebx, [esp+4]
vac_plain:
        mov     al, bl
        mov     ah, 43h
        mov     dx, vf_path_off
        call    vf_dos
        jc      vac_fail
vac_ok: add     esp, 8
        clc
        ret
vac_fail:
        add     esp, 8
        stc
        ret
vf_attr_call endp

; FILE_HASH [path length:2][path] -> [status][length:4][CRC-32:4]
;   The whole file, read through the answer's buffer a piece at a time.
vf_do_hash proc near
        call    vf_setup
        xor     eax, eax
        call    vf_path
        jc      vf_not_mine
        mov     vf_total, 0
        mov     vf_crc, 0
        mov     eax, vf_room
        cmp     eax, VF_HASH
        jbe     vha_1
        mov     eax, VF_HASH
vha_1:  mov     vf_len, eax
        call    vf_zterm
        call    vf_begin
        call    vf_psp_in
        xor     al, al
        call    vf_open
        jnc     vha_2
        call    vf_err
        mov     vf_st, al
        jmp     vha_out
vha_2:  or      vf_crc, -1
vha_next:
        mov     ax, vf_out_seg
        mov     vf_ds, ax
        mov     dx, vf_out_off
        mov     ecx, vf_len
        mov     bx, vf_handle
        mov     ah, 3Fh
        call    vf_dos
        jc      vha_err
        movzx   ecx, ax
        add     vf_total, ecx
        push    ecx
        mov     esi, vf_outp
        mov     edx, vf_crc
        jecxz   vha_4
vha_3:  movzx   eax, byte ptr [esi]
        inc     esi
        xor     edx, eax
        mov     eax, edx
        and     eax, 0Fh
        shr     edx, 4
        xor     edx, vf_crc_tab[eax*4]
        mov     eax, edx
        and     eax, 0Fh
        shr     edx, 4
        xor     edx, vf_crc_tab[eax*4]
        dec     ecx
        jnz     vha_3
vha_4:  mov     vf_crc, edx
        pop     ecx
        cmp     ecx, vf_len
        je      vha_next                        ; a full piece: there may be more
        not     vf_crc
        mov     vf_st, ST_OK
        jmp     vha_cl
vha_err:
        call    vf_err
        mov     vf_st, al
        mov     vf_total, 0
        mov     vf_crc, 0
vha_cl: call    vf_close
vha_out:
        call    vf_psp_out
        call    vf_end
        call    vf_unterm
        mov     edi, vf_outp
        mov     al, vf_st
        mov     [edi], al
        mov     eax, vf_total
        mov     [edi+1], eax
        mov     eax, vf_crc
        mov     [edi+5], eax
        mov     eax, 9
        ret
vf_do_hash endp

; DIR_LIST [path length:2][pattern][start:2]
;       -> [count:2][more][entries: [attributes][time:2][date:2][size:4]
;                                   [name length][name]]
;   What the search fills in (a DTA, or Windows 95's record with the long
;   name) sits at the end of the answer's buffer; the entries fill the rest.
vf_do_dir proc near
        call    vf_setup
        mov     eax, 2
        call    vf_path
        jc      vf_not_mine
        mov     esi, vf_tail
        mov     ax, [esi]
        mov     vf_start, ax
        mov     eax, vf_room
        sub     eax, VF_RECORD+3
        jbe     vf_not_mine
        mov     vf_cap, eax
        add     eax, 3                          ; = room - VF_RECORD: the record's place
        add     ax, vf_out_off
        mov     vf_di, ax                       ; for DOS: ES:DI, or the DTA
        mov     eax, vf_room
        sub     eax, VF_RECORD
        add     eax, vf_outp
        mov     vf_fd, eax
        mov     vf_used, 0
        mov     vf_count, 0
        mov     vf_more, 0
        mov     vf_long, 0
        call    vf_zterm
        call    vf_begin

        cmp     vf_lfn, 0
        je      vdi_plain
        mov     ax, vf_in_seg
        mov     vf_ds, ax
        mov     ax, vf_out_seg
        mov     vf_es, ax
        mov     vf_si, 1                        ; dates and times as DOS has them
        mov     dx, vf_path_off
        mov     cx, 0016h                       ; hidden, system and directories too
        mov     ax, 714Eh
        call    vf_dos
        jc      vdi_l1
        mov     vf_handle, ax
        mov     vf_long, 1
        jmp     vdi_skip
vdi_l1: cmp     ax, 7100h
        jne     vdi_done                        ; nothing found
vdi_plain:
        mov     ah, 2Fh                         ; the program's DTA, to put back
        call    vf_dos
        mov     vf_dta_off, bx
        mov     ax, vf_res_es
        mov     vf_dta_seg, ax
        mov     ax, vf_out_seg
        mov     vf_ds, ax
        mov     dx, vf_di
        mov     ah, 1Ah
        call    vf_dos
        mov     ax, vf_in_seg
        mov     vf_ds, ax
        mov     dx, vf_path_off
        mov     cx, 0016h
        mov     ah, 4Eh
        call    vf_dos
        jc      vdi_end
vdi_skip:                                       ; pass over the first `start` entries
        cmp     vf_start, 0
        je      vdi_take
        dec     vf_start
        call    vf_dir_next
        jc      vdi_end
        jmp     vdi_skip
vdi_take:
        mov     esi, vf_fd
        lea     ebx, [esi+1Eh]                  ; a DTA's name
        cmp     vf_long, 0
        je      vdi_t1
        lea     ebx, [esi+2Ch]                  ; the record's long name
vdi_t1: xor     ecx, ecx
vdi_t2: cmp     byte ptr [ebx+ecx], 0
        je      vdi_t3
        inc     ecx
        cmp     ecx, 255
        jb      vdi_t2
vdi_t3: mov     eax, vf_used
        lea     edx, [eax+ecx+10]
        cmp     edx, vf_cap
        jbe     vdi_t4
        mov     vf_more, 1                      ; full: the rest another time
        jmp     vdi_end
vdi_t4: mov     edi, vf_outp
        lea     edi, [edi+eax+3]
        cmp     vf_long, 0
        jne     vdi_t5
        mov     al, [esi+15h]
        mov     [edi], al
        mov     eax, [esi+16h]                  ; time, date
        mov     [edi+1], eax
        mov     eax, [esi+1Ah]
        mov     [edi+5], eax
        jmp     vdi_t6
vdi_t5: mov     al, [esi]
        mov     [edi], al
        mov     eax, [esi+14h]                  ; time, date (asked for in DOS's form)
        mov     [edi+1], eax
        mov     eax, [esi+20h]
        mov     [edi+5], eax
vdi_t6: mov     [edi+9], cl
        add     edi, 10
        mov     esi, ebx
        mov     vf_used, edx
        cld
        rep     movsb
        inc     vf_count
        call    vf_dir_next
        jnc     vdi_take
vdi_end:
        cmp     vf_long, 0
        je      vdi_e1
        mov     bx, vf_handle
        mov     ax, 71A1h
        call    vf_dos
        jmp     vdi_done
vdi_e1: mov     ax, vf_dta_seg
        mov     vf_ds, ax
        mov     dx, vf_dta_off
        mov     ah, 1Ah
        call    vf_dos
vdi_done:
        call    vf_end
        call    vf_unterm
        mov     edi, vf_outp
        mov     ax, vf_count
        mov     [edi], ax
        mov     al, vf_more
        mov     [edi+2], al
        mov     eax, vf_used
        add     eax, 3
        ret
vf_do_dir endp

; The next entry of the search; carry when there is none.
vf_dir_next proc near
        cmp     vf_long, 0
        je      vdn_1
        mov     ax, vf_out_seg
        mov     vf_es, ax
        mov     vf_si, 1
        mov     bx, vf_handle
        mov     ax, 714Fh
        call    vf_dos
        ret
vdn_1:  mov     ah, 4Fh
        call    vf_dos
        ret
vf_dir_next endp

;----------------------------------------------------------------------
; Memory.

; EAX = a linear address, ECX = bytes (not 0), DL = 2 to write there, 0 to
; read.  Carry unless every page of it is there now (and may be written).
; Nothing is touched: the page tables are asked.
vf_mem_ok proc near
        pushad
        mov     esi, eax
        shr     esi, 12
        lea     edi, [eax+ecx-1]
        shr     edi, 12
        movzx   ebx, dl
        or      bl, 1                           ; present
vmo_1:  mov     vf_pte, 0
        push    0
        push    offset vf_pte
        push    1
        push    esi
        VxDcall VMM_CopyPageTable
        add     esp, 16
        or      eax, eax
        jz      vmo_no
        mov     eax, vf_pte
        and     eax, ebx
        cmp     eax, ebx
        jne     vmo_no
        inc     esi
        cmp     esi, edi
        jbe     vmo_1
        popad
        clc
        ret
vmo_no: popad
        stc
        ret
vf_mem_ok endp

; EAX = an address, ECX = bytes: where to find it from here.  The first
; megabyte (and the HMA) is the system VM's; the rest is as it stands.
; Carry if the range runs off the end of the address space.
vf_mem_at proc near
        push    edx
        mov     edx, eax
        add     edx, ecx
        jc      vma_bad
        cmp     edx, V86_TOP
        ja      vma_ok
        mov     edx, sys_vm
        add     eax, [edx+CB_High_Linear]
vma_ok: pop     edx
        clc
        ret
vma_bad:
        pop     edx
        stc
        ret
vf_mem_at endp

; MEM_READ [address:4][n:2] -> [status][address:4][n:2][n bytes]
;   The resident part's request: an address in the first megabyte.
vf_do_mrd proc near
        cmp     ecx, 6
        jb      vmr_no
        mov     eax, [edx]
        movzx   ecx, word ptr [edx+4]
        cmp     ecx, VF_CHUNK
        jbe     vmr_1
        mov     ecx, VF_CHUNK
vmr_1:  lea     esi, [ebp-7]
        cmp     ecx, esi
        ja      vmr_no
        mov     byte ptr [edi], ST_OK
        mov     [edi+1], eax
        mov     [edi+5], cx
        jecxz   vmr_2
        lea     esi, [eax+ecx]
        cmp     esi, V86_TOP
        ja      vmr_no
        cmp     eax, V86_TOP
        jae     vmr_no
        call    vf_mem_at
        xor     dl, dl
        call    vf_mem_ok
        jc      vmr_no
        mov     esi, eax
        mov     edx, ecx
        add     edi, 7
        cld
        rep     movsb
        mov     ecx, edx
vmr_2:  lea     eax, [ecx+7]
        ret
vmr_no: or      eax, -1
        ret
vf_do_mrd endp

; MEM_WRITE [address:4][n:2][n bytes] -> [status][n:2]
vf_do_mwr proc near
        cmp     ecx, 6
        jb      vmw_no
        mov     eax, [edx]
        movzx   ebx, word ptr [edx+4]
        lea     esi, [ebx+6]
        cmp     esi, ecx
        ja      vmw_no
        mov     ecx, ebx
        jecxz   vmw_1
        lea     esi, [eax+ecx]
        cmp     esi, V86_TOP
        ja      vmw_no
        cmp     eax, V86_TOP
        jae     vmw_no
        call    vf_mem_at
        lea     esi, [edx+6]
        mov     dl, 2
        call    vf_mem_ok
        jc      vmw_no
        push    edi
        mov     edi, eax
        cld
        rep     movsb
        pop     edi
vmw_1:  mov     byte ptr [edi], ST_OK
        mov     [edi+1], bx
        mov     eax, 3
        ret
vmw_no: or      eax, -1
        ret
vf_do_mwr endp

; WIN_PEEK [linear address:4][n:2] -> [status][n bytes]
;   Any address, as the system VM has it.  ST_ACCESS if a page of it is not
;   there now (never mapped, or paged out).
vf_do_peek proc near
        cmp     ecx, 6
        jb      vpk_bad
        mov     eax, [edx]
        movzx   ecx, word ptr [edx+4]
        lea     esi, [ebp-1]
        cmp     ecx, esi
        jbe     vpk_1
        mov     ecx, esi
vpk_1:  jecxz   vpk_ok
        call    vf_mem_at
        jc      vpk_bad
        xor     dl, dl
        call    vf_mem_ok
        jc      vpk_acc
        mov     esi, eax
        mov     edx, ecx
        push    edi
        inc     edi
        cld
        rep     movsb
        pop     edi
        mov     ecx, edx
vpk_ok: mov     byte ptr [edi], ST_OK
        lea     eax, [ecx+1]
        ret
vpk_acc:
        mov     byte ptr [edi], ST_ACCESS
        mov     eax, 1
        ret
vpk_bad:
        mov     byte ptr [edi], ST_BAD_ARGS
        mov     eax, 1
        ret
vf_do_peek endp

; WIN_POKE [linear address:4][bytes] -> [status]
;   ST_ACCESS if a page of it is not there, or is not to be written.
vf_do_poke proc near
        cmp     ecx, 4
        jb      vpo_bad
        mov     eax, [edx]
        sub     ecx, 4
        jz      vpo_ok
        call    vf_mem_at
        jc      vpo_bad
        lea     esi, [edx+4]
        mov     dl, 2
        call    vf_mem_ok
        jc      vpo_acc
        push    edi
        mov     edi, eax
        cld
        rep     movsb
        pop     edi
vpo_ok: mov     byte ptr [edi], ST_OK
        mov     eax, 1
        ret
vpo_acc:
        mov     byte ptr [edi], ST_ACCESS
        mov     eax, 1
        ret
vpo_bad:
        mov     byte ptr [edi], ST_BAD_ARGS
        mov     eax, 1
        ret
vf_do_poke endp

_LTEXT  ends
