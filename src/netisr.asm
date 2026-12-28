;  netisr.asm - packet driver glue for net.cpp (all in NET_TEXT).
;
;  pkt_recv_  : the receive upcall.  The packet driver calls it twice per
;               frame from its interrupt handler, with interrupts off: AX=0
;               asks for a buffer (CX = length; return ES:DI, or 0:0 to drop
;               the frame), AX=1 says the frame is in it.  It only hands out
;               space in the receive ring; net_poll() processes it later.
;
;  The receive ring holds frames back to back, each [hdr:2][frame][pad to
;  even]: hdr is the length, with RX_FILLING set until the AX=1 call.  A frame
;  never wraps: when it does not fit before the end, a RX_WRAP word there says
;  "go back to the start" and the tail counts as used.  The upcall moves the
;  write side (rx_w), net_poll() the read side (rx_r); rx_used, in bytes, tells
;  empty from full.  The upcall runs with interrupts off, and the reader
;  changes rx_used/rx_r with them off.
;  pkt_api_   : call the packet driver's API with a register block.
;
;  NET_PAD sits between the startup stack and NET_TEXT: the C startup code
;  copies the command line just past the stack, before main(), and it
;  shrinks our memory block to end there, so DOS writes a block header there
;  too; the pad takes both instead of the network code.  Once the installer
;  has its block back, the pad is the TCP transmit frame.  NET_END marks where NET_TEXT
;  ends, so the installer can put the network buffers right after it, and
;  INIT_END where the installer's own code ends.
;
;  State lives CS-relative here (DS is the driver's on entry to the upcall).
;  Built with `wasm -0 -ml`.

        .8086

RX_FILLING      equ     8000h           ; hdr flag: the driver is still copying
RX_WRAP         equ     0FFFFh          ; hdr: the rest of the ring is unused
RX_MAXFRAME     equ     1514            ; largest Ethernet frame (no FCS)

NET_PAD segment para public 'NETPAD'
pad_start       db      1024 dup(0)
NET_PAD ends

NET_TEXT segment para public 'NETCODE'
        assume  cs:NET_TEXT

sig             db      'NETCODE!'      ; checked by net_code_ok_

pkt_vec_off     dw      0               ; packet driver entry (its interrupt vector)
pkt_vec_seg     dw      0
r_off           dw      0               ; pkt_api_ register block
r_seg           dw      0
; Receive ring state.  net.cpp reads it through pkt_ring_state_ (this order).
rx_w            dw      0               ; write offset (next frame goes here)
rx_r            dw      0               ; read offset (oldest frame)
rx_used         dw      0               ; bytes in use, wrap tails included
rx_fill         dw      0               ; offset of the frame being filled
rx_off          dw      0               ; the ring (far)
rx_seg          dw      0
rx_size         dw      0               ; even
rx_drops        dw      0
; Finding the card's interrupt line (net.cpp, nic_find): while rx_probe is set,
; each frame leaves what the interrupt controllers showed as it came in.
rx_probe        db      1               ; 1 wanted, 2 a sample is here, 0 no more
                db      0
rx_imr          dw      0               ; the mask registers (lines 0..7 low, 8..15 high)
rx_isr          dw      0               ; the in-service registers

;-----------------------------------------------------------------------
; Receive upcall.  Preserves everything but ES:DI (AX=0 return) and AX.
        public  pkt_recv_
pkt_recv_       proc    far
        or      ax, ax
        jnz     rcv_done
        cmp     cs:rx_probe, 0
        jne     rcv_look
rcv_known:
        cmp     cx, RX_MAXFRAME         ; AX=0: CX = frame length
        ja      rcv_drop
        push    bx
        push    dx
        mov     bx, cx
        add     bx, 3
        and     bx, 0FFFEh              ; BX = need: hdr + frame, even
        mov     ax, cs:rx_used
        or      ax, ax
        jnz     rcv_busy
        mov     cs:rx_w, ax             ; empty: start over at 0
        mov     cs:rx_r, ax
rcv_busy:
        mov     di, cs:rx_w
        mov     dx, cs:rx_size
        sub     dx, ax                  ; DX = free bytes
        cmp     bx, dx
        ja      rcv_full
        cmp     di, cs:rx_r
        jb      rcv_place               ; w < r: [w, r) is free, and fits
        ja      rcv_tail
        or      ax, ax                  ; w == r: empty (else full: no room)
        jnz     rcv_full
rcv_tail:                               ; w >= r: free = [w, end) + [0, r)
        mov     ax, cs:rx_size
        sub     ax, di                  ; AX = room before the end
        cmp     bx, ax
        jbe     rcv_place
        cmp     bx, cs:rx_r             ; wrap: the start must hold it
        ja      rcv_full
        les     dx, dword ptr cs:rx_off
        push    di
        add     di, dx
        mov     word ptr es:[di], RX_WRAP
        pop     di
        add     cs:rx_used, ax          ; the skipped tail counts as used
        xor     di, di
rcv_place:                              ; DI = ring offset, BX = need
        mov     cs:rx_fill, di
        add     cs:rx_used, bx
        mov     ax, di
        add     ax, bx
        cmp     ax, cs:rx_size
        jb      rcv_nw
        xor     ax, ax
rcv_nw: mov     cs:rx_w, ax
        les     ax, dword ptr cs:rx_off
        add     di, ax
        mov     ax, cx
        or      ax, RX_FILLING
        mov     es:[di], ax             ; [hdr]
        add     di, 2                   ; ES:DI = frame
        pop     dx
        pop     bx
        ret
rcv_full:
        pop     dx
        pop     bx
rcv_drop:
        inc     word ptr cs:rx_drops
        xor     di, di
        mov     es, di                  ; 0:0 = no buffer, drop it
        ret
rcv_done:                               ; AX=1: the frame is in
        push    es
        push    di
        les     di, dword ptr cs:rx_off
        add     di, cs:rx_fill
        and     word ptr es:[di], 7FFFh  ; clear RX_FILLING
        pop     di
        pop     es
        ret
pkt_recv_       endp

; The upcall runs inside the packet driver's interrupt handler, so the card's
; line shows in the controllers now: in service (a driver that sends its EOI
; afterwards) or masked off (one that masks its line, sends the EOI and takes
; the frame with interrupts on, as Crynwr's do).  AX = 0 again on return.
rcv_look:
        in      al, 0A1h
        mov     ah, al
        in      al, 21h
        mov     cs:rx_imr, ax
        mov     al, 0Bh                 ; OCW3: read the in-service register
        out     0A0h, al
        jmp     short $+2
        in      al, 0A0h
        mov     ah, al
        mov     al, 0Bh
        out     20h, al
        jmp     short $+2
        in      al, 20h
        mov     cs:rx_isr, ax
        mov     al, 0Ah                 ; and back to the request register, as after power-on
        out     0A0h, al
        jmp     short $+2
        out     20h, al
        mov     cs:rx_probe, 2
        xor     ax, ax
        jmp     rcv_known

;-----------------------------------------------------------------------
; void pkt_api( PKTREGS __far *r )   (watcall: DX:AX = r)
; PKTREGS: ax bx cx dx si di ds es flags (words).  Emulates INT n: the flags
; pushed are the caller's, and interrupts are off on entry, as with INT.
        public  pkt_api_
pkt_api_        proc    far
        push    bx
        push    cx
        push    dx
        push    si
        push    di
        push    bp
        push    ds
        push    es
        mov     cs:r_off, ax
        mov     cs:r_seg, dx
        mov     es, dx
        mov     bx, ax
        push    word ptr es:[bx+12]     ; ds
        push    word ptr es:[bx+14]     ; es
        mov     ax, es:[bx+0]
        mov     cx, es:[bx+4]
        mov     dx, es:[bx+6]
        mov     si, es:[bx+8]
        mov     di, es:[bx+10]
        mov     bx, es:[bx+2]
        pop     es
        pop     ds
        pushf
        cli
        call    dword ptr cs:pkt_vec_off
        pushf
        push    es
        push    bx
        les     bx, dword ptr cs:r_off
        mov     es:[bx+0], ax
        pop     word ptr es:[bx+2]      ; bx
        mov     es:[bx+4], cx
        mov     es:[bx+6], dx
        mov     es:[bx+8], si
        mov     es:[bx+10], di
        mov     es:[bx+12], ds
        pop     word ptr es:[bx+14]     ; es
        pop     word ptr es:[bx+16]     ; flags
        pop     es
        pop     ds
        pop     bp
        pop     di
        pop     si
        pop     dx
        pop     cx
        pop     bx
        ret
pkt_api_        endp

;-----------------------------------------------------------------------
; Setters / getters (watcall: args AX, DX, BX; far results in DX:AX).

        public  pkt_set_vec_            ; (unsigned off, unsigned seg)
pkt_set_vec_    proc    far
        mov     cs:pkt_vec_off, ax
        mov     cs:pkt_vec_seg, dx
        ret
pkt_set_vec_    endp

        public  pkt_set_ring_           ; (unsigned off, unsigned seg, unsigned size)
pkt_set_ring_   proc    far
        mov     cs:rx_off, ax
        mov     cs:rx_seg, dx
        and     bx, 0FFFEh
        mov     cs:rx_size, bx
        xor     ax, ax
        mov     cs:rx_w, ax
        mov     cs:rx_r, ax
        mov     cs:rx_used, ax
        ret
pkt_set_ring_   endp

        public  pkt_ring_state_         ; uint16_t __far *: rx_w, rx_r, rx_used
pkt_ring_state_ proc    far
        mov     dx, cs
        mov     ax, offset rx_w
        ret
pkt_ring_state_ endp

        public  pkt_recv_ptr_           ; far pointer to pkt_recv_
pkt_recv_ptr_   proc    far
        mov     dx, cs
        mov     ax, offset pkt_recv_
        ret
pkt_recv_ptr_   endp

        public  pkt_probe_              ; uint8_t __far *: rx_probe, -, rx_imr, rx_isr
pkt_probe_      proc    far
        mov     dx, cs
        mov     ax, offset rx_probe
        ret
pkt_probe_      endp

        public  pkt_drops_              ; unsigned pkt_drops(void)
pkt_drops_      proc    far
        mov     ax, cs:rx_drops
        ret
pkt_drops_      endp

        public  net_pad_seg_
net_pad_seg_    proc    far
        mov     ax, seg pad_start
        ret
net_pad_seg_    endp

        public  net_end_seg_
net_end_seg_    proc    far
        mov     ax, seg net_end_lbl
        ret
net_end_seg_    endp

        public  init_end_seg_
init_end_seg_   proc    far
        mov     ax, seg init_end_lbl
        ret
init_end_seg_   endp

        public  net_code_ok_            ; 1 if the signature above is intact
net_code_ok_    proc    far
        xor     ax, ax
        cmp     word ptr cs:sig, 'EN'   ; 'N','E' (little-endian word)
        jne     nco_x
        cmp     word ptr cs:sig+2, 'CT'
        jne     nco_x
        cmp     word ptr cs:sig+4, 'DO'
        jne     nco_x
        cmp     word ptr cs:sig+6, '!E'
        jne     nco_x
        inc     ax
nco_x:  ret
net_code_ok_    endp

NET_TEXT ends

NET_END segment para public 'NETEND'
net_end_lbl     label   byte
NET_END ends

; After INIT_TEXT (the installer: agent.cpp, the install half of tsr.cpp),
; which no copy keeps.
INIT_END segment para public 'INITEND'
init_end_lbl    label   byte
INIT_END ends

        end
