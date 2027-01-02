;  isr.asm - assembly interrupt stubs.
;
;  INT 29h (console output, very hot): a MINIMAL stub that appends AL to the
;  capture ring and then TAIL-CHAINS to the original handler for native-speed
;  display.  It runs on whatever stack DOS issued INT 29h on -- it only needs a
;  few register saves plus a tiny C call, far less than DOS's native INT 29h
;  handler already uses, and it pops everything before chaining so the original
;  handler sees the full stack and the original registers.  Keeping this tiny is
;  what lets big block writes (a 15 KB `type`) stay fast and not starve serial.
;
;  INT 28h (DOS idle, for deferred file I/O): switches SS:SP to a private stack
;  before any work, because DOS issues it from deep inside itself on a stack
;  with no headroom (Watcom's __interrupt prologue would overflow it).
;
;  Built with `wasm -0 -ml`.  Explicit 'segment ... CODE' + 'assume cs:' so the
;  scratch words below are addressed CS-relative (DS is not valid on entry).

        .8086

        extrn   cap_ring_write_ : far   ; void cap_ring_write(unsigned char al)
        extrn   idle_isr_c_     : far   ; void idle_isr_c(void)
        extrn   evt_isr_c_      : far   ; void evt_isr_c(void)

ISR_TEXT segment byte public 'CODE'
        assume  cs:ISR_TEXT

cap_old29_off   dw      0               ; original INT 29h vector (off, then seg)
cap_old29_seg   dw      0

idle_ss_save    dw      0
idle_sp_save    dw      0
idle_ss_priv    dw      0
idle_sp_priv    dw      0
evt_ds          dw      0               ; DGROUP
evt_sp          dw      0               ; the top of the core's private stack there
evt_busy        dw      0               ; the core lock's offset there (g_core_busy)
evt_ss_save     dw      0
evt_sp_save     dw      0

;-----------------------------------------------------------------------
; Signature + far pointer to the control block (tsr.cpp), 12 bytes before
; each stub, so a later COMRADE can find this copy from the INT 29h / 28h
; vector.  Layout is fixed: 8 signature bytes, then offset, then segment.
                db      'COMRADE1'
ctl29_off       dw      0
ctl29_seg       dw      0

;-----------------------------------------------------------------------
; INT 29h: AL = character.  Capture it, then jump to the original handler.
        public  int29_stub_
int29_stub_     proc    far
        push    ax                     ; AL = char; keep it for the native handler
        push    bx
        push    cx
        push    dx
        push    si
        push    di
        push    bp
        push    ds
        push    es
        call    cap_ring_write_        ; cap_ring_write(AL) -- ring/ringHead are far
        pop     es
        pop     ds
        pop     bp
        pop     di
        pop     si
        pop     dx
        pop     cx
        pop     bx
        pop     ax                     ; restore caller's AX (= char)
        jmp     dword ptr cs:cap_old29_off    ; native display + IRET to caller
int29_stub_     endp

;-----------------------------------------------------------------------
                db      'COMRADE1'
ctl28_off       dw      0
ctl28_seg       dw      0

; INT 28h: drain a deferred file op on a private stack.
        public  int28_stub_
int28_stub_     proc    far
        mov     cs:idle_ss_save, ss
        mov     cs:idle_sp_save, sp
        cli
        mov     ss, cs:idle_ss_priv
        mov     sp, cs:idle_sp_priv
        sti
        push    ax
        push    ds
        push    es
        push    bx
        push    cx
        push    dx
        push    si
        push    di
        push    bp
        mov     ax, ss
        mov     ds, ax
        call    idle_isr_c_
        pop     bp
        pop     di
        pop     si
        pop     dx
        pop     cx
        pop     bx
        pop     es
        pop     ds
        pop     ax
        cli
        mov     ss, cs:idle_ss_save
        mov     sp, cs:idle_sp_save
        sti
        iret
int28_stub_     endp

;-----------------------------------------------------------------------
; INT 21h: not to do anything with DOS, but to be called now and then.  A game
; that looks for its sound card (Doom and others with DMX) takes over the IRQs
; one could be on, ours among them, for a moment.  A byte that arrives just
; then is acknowledged by the game's test handler and never read, so the UART
; holds its line up, and the PIC, which only sees a line RISE, never calls us
; again.  So: if a byte is waiting here, take the line down and up again.  If
; all is well that does no harm (the interrupt was about to come anyway).
; Not while Windows runs: the port is its device's business then, and there
; "interrupts off" isn't what it says.
old21           dd      0
kick_lsr        dw      0               ; the UART's line status register, 0: no serial link
        public  int21_stub_
int21_stub_     proc    far
        cmp     cs:win_mode, 0
        jne     k_out
        push    ax
        push    dx
        mov     dx, cs:kick_lsr
        in      al, dx
        test    al, 1
        jz      k_done
        pushf
        cli
        sub     dx, 4                   ; the interrupt enable register
        in      al, dx
        mov     ah, al
        xor     al, al
        out     dx, al
        mov     al, ah
        out     dx, al
        popf
k_done: pop     dx
        pop     ax
k_out:  jmp     dword ptr cs:old21
int21_stub_     endp

        public  kick_set_               ; (uint16 seg, uint16 off of the old INT 21h, uint16 the UART's base)
kick_set_       proc    far
        mov     word ptr cs:old21, dx
        mov     word ptr cs:old21+2, ax
        add     bx, 5
        mov     cs:kick_lsr, bx
        ret
kick_set_       endp

;-----------------------------------------------------------------------
; Windows (386 enhanced mode).  COMRADE keeps its link while Windows runs.
; When Windows starts it asks every resident program, with INT 2Fh AX=1605h,
; for devices to load; we name our own file, whose second half is COMRADE's
; virtual device (src/vxd/comvxd.asm).  The device finds this block through
; the reference data, and stores in it the address we call to pass a request
; down (resident.cpp, vxd_pass).  Layout fixed: the device reads it, and C
; does too (win_blk in tsr.h).
        public  _win_blk
_win_blk        label   byte
                db      'COMRADEW'
                dw      0               ; +8  our PSP, for the device: it opens files as us
win_vmm         dw      0               ; +10 Windows' VMM version, set by the device (0: no device)
win_entry       dd      0               ; +12 the device's entry (a V86 callback), 0: none
win_sis         db      3, 10           ; +16 Win386_Startup_Info_Struc: version 3.10
win_sis_next    dd      0               ;     the next program's
win_sis_file    dd      0               ;     the device's file, 0: nothing to offer
win_sis_ref     dd      0               ;     reference data: this block's linear address
win_sis_inst    dd      0               ;     no instance data
old2f           dd      0
win_mode        db      0               ; +38 0 no Windows, 1 standard mode, 2 386 enhanced
                db      0
win_uart        dw      0               ; +40 the serial link's UART (0: none), for the device:
                                        ;     Windows has to leave that port to us
win_note        dd      0               ; +42 the device's notes on how that went (comvxd.asm)
win_evt         dd      0               ; +46 where the device calls us when it has something to say
                                        ;     unasked (win_event_stub below); 0: nowhere
; The network left to Windows (/win): the device keeps the connection itself,
; through Windows' own TCP/IP, and says here how it stands.
win_net         db      0               ; +50 0 not asked for, 1 listen on the port, 2 connect to the peer
win_nstate      db      0               ; +51 the device's word on it (WNS_ in tsr.h); 0: Windows is not running
win_nport       dw      0               ; +52 the port
win_npeer       dd      0               ; +54 the peer's address (as its bytes go on the wire), 0: by name
win_nerr        dw      0               ; +58 the device: Windows' last error number on it
win_nip         dd      0               ; +60 the device: this PC's address in Windows, once known
win_nid         db      12 dup (0)      ; +64 the pairing code
win_nhost       db      48 dup (0)      ; +76 the peer's name
win_ngen        db      0               ; +124 the device: one more with each connection it has had
win_nrt         db      0               ; +125 the device: 1 = the settings above came by a command, not from
                                        ;      our command line; they last until Windows ends

        public  int2f_stub_
int2f_stub_     proc    far
        cmp     ah, 16h
        jne     i2f_chain
        cmp     al, 05h
        je      i2f_start
        cmp     al, 06h
        jne     i2f_chain
        call    win_gone                ; Windows is leaving
i2f_chain:
        jmp     dword ptr cs:old2f
i2f_start:
        pushf
        call    dword ptr cs:old2f      ; the others first: ES:BX = their list
        or      cx, cx
        jnz     i2f_ret                 ; one of them refused: Windows won't start
        call    win_gone
        mov     cs:win_mode, 1
        test    dl, 1
        jnz     i2f_ret                 ; standard mode loads no devices
        mov     cs:win_mode, 2
        cmp     word ptr cs:win_sis_file+2, 0
        je      i2f_ret
        mov     word ptr cs:win_sis_next, bx
        mov     word ptr cs:win_sis_next+2, es
        push    cs
        pop     es
        mov     bx, offset win_sis
i2f_ret:
        iret
int2f_stub_     endp

win_gone        proc    near
        mov     cs:win_mode, 0
        mov     cs:win_nstate, 0
        cmp     cs:win_nrt, 0           ; a command's settings the device did not take back (Windows
        je      i2f_nrt                 ; ended without telling it): they end here
        mov     cs:win_nrt, 0
        mov     cs:win_net, 0
i2f_nrt:
        mov     word ptr cs:win_nip, 0
        mov     word ptr cs:win_nip+2, 0
        mov     cs:win_vmm, 0
        mov     word ptr cs:win_entry, 0
        mov     word ptr cs:win_entry+2, 0
        ret
win_gone        endp

; int vxd_call( void far *request ): pass a request block (DX:AX) down to the
; device.  Returns 0 if there is none.  The entry only means something while
; Windows runs: should Windows have gone without saying so, the processor is
; back in real mode, and the entry is dropped instead of called.
        public  vxd_call_
vxd_call_       proc    far
        mov     cx, word ptr cs:win_entry
        or      cx, word ptr cs:win_entry+2
        jz      vc_none
        push    ax
        db      0Fh, 01h, 0E0h          ; smsw ax (a device set the entry: a 386 at least)
        test    al, 1
        pop     ax
        jz      vc_gone
        push    es
        push    bx
        mov     es, dx
        mov     bx, ax
        call    dword ptr cs:win_entry
        pop     bx
        pop     es
        mov     ax, 1
        ret
vc_gone:
        call    win_gone
vc_none:
        xor     ax, ax
        ret
vxd_call_       endp

;-----------------------------------------------------------------------
; The device's call when it has an event to send (comvxd.asm, ev_tsr): a far
; call, in V86 mode.  As the interrupt handlers do: take the core lock if it
; is free, and do the work on the core's private stack (evt_isr_c fetches the
; event from the device, sends it, and releases the lock).  If the lock is
; taken, return at once: the device calls again a little later.
        public  win_event_stub_
win_event_stub_ proc    far
        push    ds
        push    bx
        push    ax
        cli
        mov     bx, cs:evt_busy
        mov     ax, cs:evt_ds
        or      ax, ax
        jz      wes_no
        mov     ds, ax
        cmp     byte ptr [bx], 0
        jne     wes_no
        mov     byte ptr [bx], 1
        mov     cs:evt_ss_save, ss
        mov     cs:evt_sp_save, sp
        mov     ss, ax
        mov     sp, cs:evt_sp
        sti
        push    es
        push    cx
        push    dx
        push    si
        push    di
        push    bp
        call    evt_isr_c_              ; returns with interrupts off, the lock released
        pop     bp
        pop     di
        pop     si
        pop     dx
        pop     cx
        pop     es
        cli
        mov     ss, cs:evt_ss_save
        mov     sp, cs:evt_sp_save
wes_no: sti
        pop     ax
        pop     bx
        pop     ds
        retf
win_event_stub_ endp

;-----------------------------------------------------------------------
; Setters (watcall: 1st arg in AX, 2nd in DX).
        public  cap_set_old29_         ; (uint16 seg, uint16 off)
cap_set_old29_  proc    far
        mov     cs:cap_old29_off, dx
        mov     cs:cap_old29_seg, ax
        ret
cap_set_old29_  endp

        public  tsr_set_ctl_           ; (uint16 seg, uint16 off)
tsr_set_ctl_    proc    far
        mov     cs:ctl29_off, dx
        mov     cs:ctl29_seg, ax
        mov     cs:ctl28_off, dx
        mov     cs:ctl28_seg, ax
        ret
tsr_set_ctl_    endp

        public  evt_set_               ; (uint16 ds, uint16 sp, uint16 the lock's offset)
evt_set_        proc    far
        mov     cs:evt_ds, ax
        mov     cs:evt_sp, dx
        mov     cs:evt_busy, bx
        ret
evt_set_        endp

        public  idle_set_stack_        ; (uint16 ss, uint16 sp)
idle_set_stack_ proc    far
        mov     cs:idle_ss_priv, ax
        mov     cs:idle_sp_priv, dx
        ret
idle_set_stack_ endp

ISR_TEXT ends
        end
