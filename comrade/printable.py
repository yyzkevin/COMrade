"""
printable.py - a tiny DOS loader made only of printable characters, sent with COPY COMn (or typed in with COPY CON).

Getting a binary onto a DOS box whose only link is its console on a serial port (CTTY COMx) needs
some program on the box that can receive bytes. DEBUG can be scripted to do it, but not every DOS
has DEBUG (DOSBox-X's Debian build doesn't, DR-DOS has SID instead). COPY CON can create a file from
typed text on any DOS, but only from characters that can be typed: no control characters, no
bytes above 0x7E. So the loader is built in two stages:

Stage 1 (printable machine code): a straight run of 8086 instructions that only use printable
  opcodes and operands. It sets SI near stage 2 and patches stage 2 in place, one byte at a time,
  with `xor [si+d8],al` / `sub [si+d8],al`, adjusting AL with `xor/sub/and al,imm8` in between.
Stage 2 (ordinary 8086 code, stored in printable form until stage 1 fixes it): sends ACK (06h) when it's
  ready, then reads the payload
  from the serial port as letters A-P, one per nibble, in checked blocks, and writes the file as it goes
  (every FLUSH bytes, so the payload may be any size), then on "." writes the rest and prints "!" (or "?"
  if DOS refused the file).

COPY CON adds CR LF at every line end. In stage 1 a line break executes as `or ax,imm16` (0D 0A
plus the first byte of the next line, a filler), which only changes AL, and the generator tracks
that. In stage 2 the CR LF bytes are just more stored bytes that stage 1 patches.

Every instruction used runs on an 8088. Stage 1 leaves a gap of several harmless bytes before
stage 2 so an 8086's prefetch queue never holds a byte from before it was patched.
"""

from __future__ import annotations

from collections import deque

PRINTABLE = list(range(0x20, 0x7F))
READY = 0x06          # stage 2 says it's ready with an ASCII ACK (never part of a DOS prompt or message)
BUF = 0x2000          # where stage 2 collects the payload (the .COM's own segment, past the code)
LINE = 100            # characters per COPY CON line (DOS takes up to 127)
FILLER = ord("A")     # `inc cx`: harmless where it runs, and the imm byte after a line break
VIDEO_ROW = 24        # the bottom row of an 80x25 colour text screen (segment B800h): stage 2's progress bar
SAVED_ROW = 0x1F00    # where stage 2 keeps what that row showed, to put it back at the end (below BUF)
# The progress line on that row (white on blue): " Installing COMrade", then a 50-cell bar (2% a cell) and the
# percentage. Column positions:
BAR_COL, BAR_CELLS, PCT_COL = 21, 50, 73
ROW_ATTR, TRACK_ATTR = 0x1F, 0x17
S2_LINE = 125         # stage 2 bytes on its first line (after the filler); then 126 a line


class LoaderError(RuntimeError):
    pass


# ----------------------------------------------------------------------------- stage 2

BLOCK = 512           # payload bytes per checked block in phase 2
FLUSH = 0x8000        # stage 2 writes the file every FLUSH bytes kept (then says "w"), so any size fits
TICKS_SYNC = 55       # ~3 s (BIOS ticks, 18.2 a second): no "Z" after a speed change -> back to the first speed
TICKS_IDLE = 91       # ~5 s of silence in the middle of the transfer -> the same


def divisor(baud: int) -> int:
    """The 8250's divisor for `baud` (115200 / baud)."""
    d = 115200 // baud
    if not 1 <= d <= 255 or 115200 % baud:
        raise LoaderError(f"no divisor for {baud} baud")
    return d


def stage2(base: int, name: str, total: int = 0) -> bytes:
    """Stage 2 assembled for address `base` (in the .COM's segment).

    It says it's ready with ACK (06h) through DOS, at the speed of the CTTY console, then reads one command
    through DOS: "S" + port letter (A-D = COM1-4) + divisor as two letters (A-P per nibble). From then on it drives
    the 8250 itself (DOS reading the port through the BIOS can't keep up past a few thousand baud): it answers
    "=", waits for the last bit of that to leave, sets the new divisor (8N1), and waits for "Z" at the new speed,
    answering "=". If no "Z" comes within ~3 s it goes back to the speed the console had, and waits for "Z" there.

    Then the payload, in blocks: letters A-P (two per byte, high nibble first), then "#". On "#" it sends "+" and
    the block's 16-bit byte sum and length as four letters each, and waits: "y" keeps the block, "n" drops it (the
    sender sends it again), "S..." changes the speed as above (the current block is dropped), "k" keeps the file
    that's already there (it reported its 16-bit byte sum and 32-bit length at the start, right after ACK: "+" and
    twelve letters), "." writes the rest of the file and ends ("!" when written, "?" if DOS refused it). Every FLUSH
    bytes kept it writes what it has to the file (creating it the first time) and says "w" ("?" if DOS refused):
    the sender waits for that before the next block, since the port isn't read while DOS writes. ~5 s of silence mid-transfer also drops the block and goes
    back to the console's speed. While it receives, the bottom row of the colour text screen is a progress line:
    "Installing COMrade", a bar and the percentage of `total` bytes (the payload's size) kept so far.
    """
    blocks = max(1, -(-(total or BLOCK) // BLOCK))      # the payload's blocks, for the percentage
    row = VIDEO_ROW * 160
    code = bytearray()
    labels: dict[str, int] = {}
    fix: list[tuple[int, str, str]] = []   # (position, label, kind)

    def b(*xs):
        code.extend(xs)

    def label(n):
        labels[n] = base + len(code)

    def rel8(op, target):
        b(op, 0); fix.append((len(code) - 1, target, "rel8"))

    def jmp(target):
        b(0xE9, 0, 0); fix.append((len(code) - 2, target, "rel16"))

    def call(target):
        b(0xE8, 0, 0); fix.append((len(code) - 2, target, "rel16"))

    def abs16(*prefix, target):
        b(*prefix, 0, 0); fix.append((len(code) - 2, target, "abs16"))

    def ldx(off=0):                            # mov dx,[base] / add dx,off
        abs16(0x8B, 0x16, target="base")
        if off:
            b(0x83, 0xC2, off)

    # ---- phase 1: through DOS, at the console's speed
    b(0xB2, READY, 0xB4, 0x06, 0xCD, 0x21)     # mov dl,ACK / mov ah,6 / int 21h: "ready"
    # Is the file already here? "+" and its byte sum and length (four letters each), or "-". The sender skips the
    # transfer ("k") when they match what it has.
    b(0xB8, 0x00, 0x3D); abs16(0xBA, target="name"); b(0xCD, 0x21)   # mov ax,3D00h / mov dx,name / int 21h (open)
    rel8(0x72, "nof")
    b(0x89, 0xC3, 0x31, 0xED, 0x31, 0xFF)      # mov bx,ax / xor bp,bp (sum) / xor di,di (length, low word)
    label("fr1")                               # read it in chunks: any size
    b(0xB4, 0x3F, 0xB9, 0x00, 0x80, 0xBA, BUF & 0xFF, BUF >> 8, 0xCD, 0x21)   # mov ah,3Fh / mov cx,8000h / mov dx,BUF / int 21h
    rel8(0x72, "fr3")
    b(0x89, 0xC1)                              # mov cx,ax
    rel8(0xE3, "fr2")                          # jcxz: the end
    b(0x01, 0xCF)                              # add di,cx
    rel8(0x73, "fr4")                          # jnc
    abs16(0xFF, 0x06, target="lhi")            # inc word [lhi]
    label("fr4")
    b(0xBE, BUF & 0xFF, BUF >> 8, 0x31, 0xC0)  # mov si,BUF / xor ax,ax
    label("fs1")
    b(0xAC, 0x01, 0xC5)                        # lodsb / add bp,ax
    rel8(0xE2, "fs1")                          # loop
    rel8(0xEB, "fr1")
    label("fr3")
    b(0xB4, 0x3E, 0xCD, 0x21)                  # close
    rel8(0xEB, "nof")
    label("fr2")
    b(0xB4, 0x3E, 0xCD, 0x21)                  # close
    b(0xB0, ord("+")); call("putc")
    b(0x89, 0xE8); call("putw")                # mov ax,bp (sum)
    abs16(0xA1, target="lhi"); call("putw")    # mov ax,[lhi] (length, high word)
    b(0x89, 0xF8); call("putw")                # mov ax,di (length, low word)
    rel8(0xEB, "fs3")
    label("nof")
    b(0xB0, ord("-")); call("putc")
    label("fs3")
    b(0xBF, BUF & 0xFF, BUF >> 8)              # mov di, BUF
    b(0x89, 0xFD)                              # mov bp, di          (start of the block being received)
    label("cmd")
    b(0xB4, 0x07, 0xCD, 0x21)                  # mov ah,7 / int 21h  (input, no echo)
    b(0x3C, ord("S"))                          # cmp al,'S'
    rel8(0x75, "cmd")                          # jne cmd
    b(0xB4, 0x07, 0xCD, 0x21, 0x2C, ord("A"))  # port letter -> 0..3
    b(0x30, 0xE4, 0xD1, 0xE0)                  # xor ah,ah / shl ax,1
    b(0x89, 0xC3)                              # mov bx, ax
    b(0x1E, 0xB8, 0x40, 0x00, 0x8E, 0xD8)      # push ds / mov ax,40h / mov ds,ax
    b(0x8B, 0x07, 0x1F)                        # mov ax,[bx] (BIOS data area: COMn's I/O address) / pop ds
    abs16(0xA3, target="base")                 # mov [base], ax
    call("rddiv")                              # the console's divisor, to fall back to
    abs16(0xA3, target="orig")                 # mov [orig], ax
    # Keep the bottom row of the screen, which the progress bar draws over, to put it back at the end.
    b(0x1E, 0xB8, 0x00, 0xB8, 0x8E, 0xD8)      # push ds / mov ax,0B800h / mov ds,ax
    b(0xBE, (VIDEO_ROW * 160) & 0xFF, (VIDEO_ROW * 160) >> 8)   # mov si, row
    b(0xBF, SAVED_ROW & 0xFF, SAVED_ROW >> 8)  # mov di, SAVED_ROW   (es = our segment)
    b(0xB9, 80, 0x00, 0xF3, 0xA5)              # mov cx,80 / rep movsw
    b(0x1F)                                    # pop ds
    # Draw the progress line: the row in white on blue, the words, an empty bar and "0%".
    b(0x06, 0xB8, 0x00, 0xB8, 0x8E, 0xC0)      # push es / mov ax,0B800h / mov es,ax
    b(0xBF, row & 0xFF, row >> 8)              # mov di, row
    b(0xB8, 0x20, ROW_ATTR, 0xB9, 80, 0x00, 0xF3, 0xAB)   # mov ax,1F20h / mov cx,80 / rep stosw
    b(0xBF, (row + 2) & 0xFF, (row + 2) >> 8)  # mov di, row+2
    abs16(0xBE, target="words"); call("puts")  # mov si, words / call puts
    bar0 = row + BAR_COL * 2
    b(0xBF, bar0 & 0xFF, bar0 >> 8)            # mov di, the bar
    b(0xB8, 0xB0, TRACK_ATTR, 0xB9, BAR_CELLS, 0x00, 0xF3, 0xAB)   # mov ax,17B0h ('░') / mov cx,50 / rep stosw
    pct = row + PCT_COL * 2
    b(0xBF, pct & 0xFF, pct >> 8)              # mov di, the percentage
    abs16(0xBE, target="zero"); call("puts")   # " 0%"
    b(0x07, 0x89, 0xEF)                        # pop es / mov di,bp
    b(0xB4, 0x07, 0xCD, 0x21, 0x2C, ord("A"))  # divisor: high nibble
    b(0xB1, 0x04, 0xD2, 0xE0, 0x88, 0xC3)      # mov cl,4 / shl al,cl / mov bl,al
    b(0xB4, 0x07, 0xCD, 0x21, 0x2C, ord("A"))  # low nibble
    b(0x08, 0xD8, 0x30, 0xE4)                  # or al,bl / xor ah,ah
    call("speed")
    jmp("sync")

    # ---- the speed command in phase 2: "S" + port letter (ignored now) + divisor
    label("scmd")
    call("getc"); rel8(0x72, "lost")
    call("getc"); rel8(0x72, "lost")
    b(0x2C, ord("A"), 0xB1, 0x04, 0xD2, 0xE0, 0x88, 0xC3)    # sub al,'A' / mov cl,4 / shl al,cl / mov bl,al
    call("getc"); rel8(0x72, "lost")
    b(0x2C, ord("A"), 0x08, 0xD8, 0x30, 0xE4)  # sub al,'A' / or al,bl / xor ah,ah
    call("speed")
    jmp("sync")

    label("lost")                              # silence: back to the console's speed
    abs16(0xA1, target="orig")                 # mov ax,[orig]
    call("setdiv")
    label("sync")                              # wait for "Z" at the current speed (~3 s, then the console's)
    b(0x89, 0xEF)                              # mov di, bp   (the unfinished block is dropped)
    call("ticks"); abs16(0xA3, target="t0")
    label("sy1")
    ldx(5); b(0xEC, 0xA8, 0x01)                # in al,dx / test al,1
    rel8(0x74, "sy2")                          # jz sy2
    b(0x83, 0xEA, 0x05, 0xEC)                  # sub dx,5 / in al,dx
    b(0x3C, ord("Z"))
    rel8(0x74, "synced")
    label("sy2")
    call("ticks"); abs16(0x2B, 0x06, target="t0")   # sub ax,[t0]
    b(0x3D, TICKS_SYNC, 0x00)                  # cmp ax, TICKS_SYNC
    rel8(0x72, "sy1")                          # jb sy1
    jmp("lost")
    label("synced")
    b(0xB0, ord("="))
    call("putc")

    # ---- phase 2: the payload, in checked blocks
    label("blk")
    b(0x31, 0xF6, 0xB5, 0x00)                  # xor si,si (sum) / mov ch,0 (no high nibble yet)
    label("next")
    call("getc")
    rel8(0x72, "lost")                         # jc lost   (~5 s of silence)
    b(0x3C, ord("A"))
    rel8(0x72, "ctl")                          # below 'A': not a letter
    b(0x3C, ord("P"))
    rel8(0x77, "ctl")                          # above 'P': not a letter
    b(0x2C, ord("A"))                          # sub al,'A'
    b(0x84, 0xED)                              # test ch,ch
    rel8(0x75, "lo")
    b(0xB1, 0x04, 0xD2, 0xE0, 0x88, 0xC1)      # mov cl,4 / shl al,cl / mov cl,al  (high nibble kept in cl)
    b(0xB5, 0x01)                              # mov ch,1
    rel8(0xEB, "next")
    label("lo")
    b(0x08, 0xC8, 0xAA)                        # or al,cl / stosb
    b(0x30, 0xE4, 0x01, 0xC6)                  # xor ah,ah / add si,ax
    b(0xB5, 0x00)                              # mov ch,0
    rel8(0xEB, "next")
    label("ctl")
    b(0x3C, ord("#")); rel8(0x74, "endb")
    b(0x3C, ord("y")); rel8(0x74, "keep")
    b(0x3C, ord("n")); rel8(0x74, "drop")
    b(0x3C, ord("S")); rel8(0x74, "scmd2")
    b(0x3C, ord(".")); rel8(0x74, "done2")
    b(0x3C, ord("k")); rel8(0x74, "keep2")     # keep the file that's already here: no transfer (not "K": A-P are data)
    rel8(0xEB, "next")                         # anything else: ignored
    label("scmd2"); jmp("scmd")
    label("done2"); jmp("done")
    label("keep2")
    abs16(0xC6, 0x06, target="kept"); b(0x01)  # mov byte [kept],1
    jmp("done")
    label("drop")
    b(0x89, 0xEF)                              # mov di, bp
    rel8(0xEB, "blk")
    label("endb")                              # "+" sum length
    call("prog")                               # the progress line first, while nothing is coming in
    b(0xB0, ord("+")); call("putc")
    b(0x89, 0xF0); call("putw")                # mov ax,si
    b(0x89, 0xF8, 0x29, 0xE8); call("putw")    # mov ax,di / sub ax,bp
    rel8(0xEB, "next")
    label("keep")
    b(0x89, 0xFD)                              # mov bp, di
    abs16(0xFF, 0x06, target="nblk")           # inc word [nblk]
    fl = BUF + FLUSH
    b(0x81, 0xFF, fl & 0xFF, fl >> 8)          # cmp di, BUF+FLUSH
    rel8(0x72, "nofl")                         # jb: not yet
    call("flush")                              # write what's kept, start the buffer again
    b(0xB0, ord("w")); call("putc")            # "w": written, send on
    label("nofl")
    jmp("blk")

    # The progress line on the PC's own screen (under CTTY its screen is otherwise quiet): bar and percentage. Drawn
    # when a block has come in and before answering it ("+"), while the sender waits: drawn after "y", it overlapped
    # the next block's first bytes, and a UART without a FIFO lost one at 115200 on a slow-video PC (the PC110), so
    # the transfer stepped down to 57600.
    label("prog")
    abs16(0xA1, target="nblk")                 # mov ax,[nblk]
    b(0x40)                                    # inc ax  (counting the block that just came in)
    b(0xB9, 100, 0x00, 0xF7, 0xE1)             # mov cx,100 / mul cx
    b(0xB9, blocks & 0xFF, blocks >> 8, 0xF7, 0xF1)   # mov cx,blocks / div cx   (ax = percent)
    b(0x1E, 0x50, 0xB8, 0x00, 0xB8, 0x8E, 0xD8, 0x58)  # push ds / push ax / mov ax,0B800h / mov ds,ax / pop ax
    b(0x3C, 99); rel8(0x76, "pb0"); b(0xB0, 99)     # cmp al,99 / jbe / mov al,99   (100% only shows as 99)
    label("pb0")
    b(0x50, 0xD0, 0xE8, 0x30, 0xED, 0x88, 0xC1)     # push ax / shr al,1 / xor ch,ch / mov cl,al  (cells)
    b(0xBB, bar0 & 0xFF, bar0 >> 8)            # mov bx, the bar
    rel8(0xE3, "pb2")                          # jcxz
    label("pb1")
    b(0xC7, 0x07, 0xDB, ROW_ATTR, 0x43, 0x43)  # mov word [bx],1FDBh ('█') / inc bx / inc bx
    rel8(0xE2, "pb1")                          # loop
    label("pb2")
    b(0x58, 0xD4, 0x0A, 0x05, 0x30, 0x30)      # pop ax / aam / add ax,3030h   (ah tens, al ones)
    b(0x80, 0xFC, 0x30); rel8(0x75, "pb3"); b(0xB4, 0x20)   # cmp ah,'0' / jne / mov ah,' '
    label("pb3")
    b(0x88, 0x26, pct & 0xFF, pct >> 8)        # mov [tens], ah
    b(0xA2, (pct + 2) & 0xFF, (pct + 2) >> 8)  # mov [ones], al
    b(0x1F, 0xC3)                              # pop ds / ret

    # ---- "." : write the file
    label("done")
    call("restore")                            # the bottom row as it was before the progress bar
    abs16(0x80, 0x3E, target="kept"); b(0x01)  # cmp byte [kept],1
    rel8(0x74, "kept1")                        # the file stays as it is
    call("flush")                              # the rest (creates the file if nothing was written yet)
    abs16(0x8B, 0x1E, target="hnd")            # mov bx,[hnd]
    b(0xB4, 0x3E, 0xCD, 0x21)                  # close
    label("kept1")
    b(0xB0, ord("!"))
    rel8(0xEB, "out")
    label("fail")
    b(0xB0, ord("?"))
    label("out")
    call("putc")
    ldx(5)                                     # let it leave before DOS takes the line back
    label("drain")
    b(0xEC, 0xA8, 0x40)                        # in al,dx / test al,40h
    rel8(0x74, "drain")
    b(0xB8, 0x00, 0x4C, 0xCD, 0x21)            # mov ax,4C00h / int 21h

    # ---- subroutines
    label("flush")                             # write BUF..bp to the file (created the first time); empty the buffer
    abs16(0x83, 0x3E, target="hnd"); b(0x00)   # cmp word [hnd],0
    rel8(0x75, "fl1")
    b(0xB4, 0x3C, 0x31, 0xC9)                  # mov ah,3Ch / xor cx,cx  (create, normal attributes)
    abs16(0xBA, target="name"); b(0xCD, 0x21)  # mov dx,name / int 21h
    rel8(0x72, "ffail")
    abs16(0xA3, target="hnd")                  # mov [hnd],ax
    label("fl1")
    abs16(0x8B, 0x1E, target="hnd")            # mov bx,[hnd]
    b(0x89, 0xE9, 0x81, 0xE9, BUF & 0xFF, BUF >> 8)   # mov cx,bp / sub cx,BUF  (length)
    b(0xBA, BUF & 0xFF, BUF >> 8, 0xB4, 0x40, 0xCD, 0x21)   # mov dx,BUF / mov ah,40h / int 21h  (write)
    rel8(0x72, "ffail")
    b(0x39, 0xC8)                              # cmp ax,cx   (all of it: else the disk is full)
    rel8(0x75, "ffail")
    b(0xBF, BUF & 0xFF, BUF >> 8, 0x89, 0xFD, 0xC3)   # mov di,BUF / mov bp,di / ret
    label("ffail")
    call("restore")
    jmp("fail")

    label("restore")                           # put the bottom row back as it was before the progress bar
    b(0x06, 0xB8, 0x00, 0xB8, 0x8E, 0xC0)      # push es / mov ax,0B800h / mov es,ax
    b(0xBE, SAVED_ROW & 0xFF, SAVED_ROW >> 8)  # mov si, SAVED_ROW
    b(0xBF, (VIDEO_ROW * 160) & 0xFF, (VIDEO_ROW * 160) >> 8)   # mov di, row
    b(0xB9, 80, 0x00, 0xF3, 0xA5, 0x07, 0xC3)  # mov cx,80 / rep movsw / pop es / ret

    label("getc")                              # al = next byte from the port; CF = ~5 s of nothing
    call("ticks"); abs16(0xA3, target="t0")
    label("gc1")
    ldx(5); b(0xEC, 0xA8, 0x01)                # in al,dx / test al,1
    rel8(0x75, "gc2")
    call("ticks"); abs16(0x2B, 0x06, target="t0")
    b(0x3D, TICKS_IDLE, 0x00)
    rel8(0x72, "gc1")
    b(0xF9, 0xC3)                              # stc / ret
    label("gc2")
    b(0x83, 0xEA, 0x05, 0xEC, 0xF8, 0xC3)      # sub dx,5 / in al,dx / clc / ret

    label("putc")                              # send al (through DOS until the port is known)
    abs16(0x83, 0x3E, target="base"); b(0x00)  # cmp word [base],0
    rel8(0x75, "pc0")
    b(0x88, 0xC2, 0xB4, 0x06, 0xCD, 0x21, 0xC3)   # mov dl,al / mov ah,6 / int 21h / ret
    label("pc0")
    b(0x50)                                    # push ax
    ldx(5)
    label("pc1")
    b(0xEC, 0xA8, 0x20)                        # in al,dx / test al,20h (room to send)
    rel8(0x74, "pc1")
    b(0x83, 0xEA, 0x05, 0x58, 0xEE, 0xC3)      # sub dx,5 / pop ax / out dx,al / ret

    label("putw")                              # send ax as four letters, high nibble first
    b(0x51, 0x89, 0xC3, 0xB5, 0x04)            # push cx / mov bx,ax / mov ch,4
    label("pw1")
    b(0xB1, 0x04, 0xD3, 0xC3)                  # mov cl,4 / rol bx,cl
    b(0x88, 0xD8, 0x24, 0x0F, 0x04, ord("A"))  # mov al,bl / and al,0Fh / add al,'A'
    b(0x53); call("putc"); b(0x5B)             # push bx / call putc / pop bx
    b(0xFE, 0xCD)                              # dec ch
    rel8(0x75, "pw1")
    b(0x59, 0xC3)                              # pop cx / ret

    label("puts")                              # write the 0-ended string at ds:si to es:di, white on blue
    b(0xB4, ROW_ATTR)                          # mov ah,1Fh
    label("pu1")
    b(0xAC, 0x08, 0xC0)                        # lodsb / or al,al
    rel8(0x74, "pu2")
    b(0xAB)                                    # stosw
    rel8(0xEB, "pu1")
    label("pu2")
    b(0xC3)

    label("ticks")                             # ax = the BIOS tick count (0040:006C)
    b(0x1E, 0xB8, 0x40, 0x00, 0x8E, 0xD8)      # push ds / mov ax,40h / mov ds,ax
    b(0xA1, 0x6C, 0x00, 0x1F, 0xC3)            # mov ax,[6Ch] / pop ds / ret

    label("speed")                             # "=" at the old speed, then the new divisor (ax)
    b(0x50, 0xB0, ord("="))                    # push ax / mov al,'='
    call("putc")
    ldx(5)
    label("sp1")
    b(0xEC, 0xA8, 0x40)                        # in al,dx / test al,40h (all sent)
    rel8(0x74, "sp1")
    b(0x58)                                    # pop ax
    label("setdiv")                            # divisor ax, 8N1
    b(0x89, 0xC3)                              # mov bx, ax
    ldx(3); b(0xB0, 0x83, 0xEE)                # LCR: DLAB on
    b(0x83, 0xEA, 0x03, 0x88, 0xD8, 0xEE)      # sub dx,3 / mov al,bl / out dx,al
    b(0x42, 0x88, 0xF8, 0xEE)                  # inc dx / mov al,bh / out dx,al
    b(0x83, 0xC2, 0x02, 0xB0, 0x03, 0xEE)      # add dx,2 / mov al,3 / out dx,al  (8N1, DLAB off)
    b(0xC3)

    label("rddiv")                             # ax = the divisor the port has now
    ldx(3); b(0xB0, 0x83, 0xEE)                # DLAB on
    b(0x83, 0xEA, 0x03, 0xEC, 0x88, 0xC3)      # sub dx,3 / in al,dx / mov bl,al
    b(0x42, 0xEC, 0x88, 0xC7)                  # inc dx / in al,dx / mov bh,al
    b(0x83, 0xC2, 0x02, 0xB0, 0x03, 0xEE)      # add dx,2 / mov al,3 / out dx,al
    b(0x89, 0xD8, 0xC3)                        # mov ax,bx / ret

    label("base"); b(0, 0)
    label("orig"); b(0, 0)
    label("t0"); b(0, 0)
    label("kept"); b(0)
    label("lhi"); b(0, 0)
    label("hnd"); b(0, 0)
    label("nblk"); b(0, 0)
    label("words"); code.extend(b"Installing COMrade\x00")
    label("zero"); code.extend(b" 0%\x00")
    label("name")
    code.extend(name.encode("ascii") + b"\x00")

    for pos, target, kind in fix:
        t = labels[target]
        if kind == "rel8":
            d = t - (base + pos + 1)
            if not -128 <= d <= 127:
                raise LoaderError(f"stage 2 jump to {target} out of range")
            code[pos] = d & 0xFF
        elif kind == "rel16":
            d = (t - (base + pos + 2)) & 0xFFFF
            code[pos], code[pos + 1] = d & 0xFF, d >> 8
        else:
            code[pos], code[pos + 1] = t & 0xFF, t >> 8
    return bytes(code)


# ----------------------------------------------------------------------------- AL arithmetic

def _al_paths():
    """For every AL value, the shortest printable-immediate op sequence to every other value."""
    ops = []
    for p in PRINTABLE:
        ops.append(((0x34, p), lambda a, p=p: a ^ p))          # xor al, p
        ops.append(((0x2C, p), lambda a, p=p: (a - p) & 0xFF))  # sub al, p
        ops.append(((0x24, p), lambda a, p=p: a & p))          # and al, p
    table = {}
    for start in range(256):
        prev = {start: None}
        q = deque([start])
        while q:
            a = q.popleft()
            for code, f in ops:
                n = f(a)
                if n not in prev:
                    prev[n] = (a, code)
                    q.append(n)
        table[start] = prev
    return table


_PATHS = None


def _path(a: int, b: int) -> list[tuple[int, int]]:
    global _PATHS
    if _PATHS is None:
        _PATHS = _al_paths()
    prev = _PATHS[a]
    if b not in prev:
        raise LoaderError(f"can't reach AL={b:#x} from {a:#x}")
    seq = []
    while b != a:
        pa, code = prev[b]
        seq.append(code)
        b = pa
    return list(reversed(seq))


def _ax_to(target: int) -> bytes | None:
    """From AX=0, two printable-immediate ops reaching `target`: `xor ax,A` or `sub ax,A`, then `xor ax,B` or
    `sub ax,B`."""
    ok = lambda w: 0x20 <= (w & 0xFF) <= 0x7E and 0x20 <= (w >> 8) <= 0x7E
    for first in (0x35, 0x2D):
        for hi in range(0x20, 0x7F):
            for lo in range(0x20, 0x7F):
                a = (hi << 8) | lo
                ax = a if first == 0x35 else (-a) & 0xFFFF
                bx = ax ^ target
                if ok(bx):
                    return bytes([first, lo, hi, 0x35, bx & 0xFF, bx >> 8])
                bs = (ax - target) & 0xFFFF
                if ok(bs):
                    return bytes([first, lo, hi, 0x2D, bs & 0xFF, bs >> 8])
    return None


# ----------------------------------------------------------------------------- the whole loader

def build(name: str = "COMRADE.EXE", line: int = LINE, total: int = 0) -> list[str]:
    """The loader as COPY CON lines (printable text only). Run it as a .COM. `total`: the payload's size in bytes,
    for the percentage the loader shows on the PC's screen."""
    # Stage 1 needs room; lay it out with a generous budget, then place stage 2 at the start of the
    # next line (after one filler byte), padding stage 1 to exactly fill its lines.
    for budget_lines in range(2, 40):
        try:
            return _build(name, line, budget_lines, total)
        except _TooBig:
            continue
    raise LoaderError("loader doesn't fit")


class _TooBig(Exception):
    pass


def _build(name: str, line: int, s1_lines: int, total: int = 0) -> list[str]:
    # File layout: stage 1 fills lines 0..s1_lines-1 (each followed by CR LF). Stage 2 is the next
    # line on its own: one filler byte (the immediate of the `or ax` that the line break becomes),
    # then stage 2's bytes, stored in printable form.
    a2 = 0x100 + s1_lines * (line + 2) + 1
    want = stage2(a2, name, total)
    # Stage 2 longer than one line goes on two: the line break between them puts CR LF into stage 2's bytes, so those
    # two bytes are fixed (0Dh 0Ah) and get patched like any other.
    # Stage 2 runs over several lines: each line break puts CR LF into stage 2's bytes, so those bytes are fixed
    # (0Dh 0Ah) and get patched like any other.
    breaks = list(range(S2_LINE, len(want), 128))      # where each CR LF falls (126 stored bytes between them)
    forced = {}
    for p_ in breaks:
        forced[p_], forced[p_ + 1] = 0x0D, 0x0A
    stored = {o: v for o, v in enumerate(want) if 0x20 <= v <= 0x7E and o not in forced}
    stored.update({o: v for o, v in forced.items() if want[o] == v})
    todo = [(o, v) for o, v in enumerate(want) if (o in forced and want[o] != forced[o]) or (o not in forced and not 0x20 <= v <= 0x7E)]

    lines: list[bytearray] = [bytearray()]
    al = None            # AL's value, once known

    def newline():
        nonlocal al
        lines[-1].extend(bytes([FILLER]) * (line - len(lines[-1])))   # every stage 1 line is exactly `line` long
        lines.append(bytearray([FILLER]))      # CR LF + filler run as `or ax, 410Ah`
        if al is not None:
            al |= 0x0A
        if len(lines) > s1_lines:
            raise _TooBig()

    def emit(ins: bytes):
        if len(lines[-1]) + len(ins) > line:
            newline()
        lines[-1].extend(ins)

    def set_si(lo_addr: int, hi_addr: int) -> int:
        """Point SI so [si+0x20, si+0x7E] covers lo_addr..hi_addr. Returns SI."""
        nonlocal al
        for si in range(hi_addr - 0x7E, lo_addr - 0x20 + 1):
            seq = _ax_to(si)
            if seq:
                # and ax,4040h / and ax,2020h (AX=0), two xors to reach si, push ax / pop si
                emit(bytes([0x25, 0x40, 0x40, 0x25, 0x20, 0x20]) + seq + bytes([0x50, 0x5E]))
                al = si & 0xFF
                return si
        raise LoaderError("no reachable SI")

    si_val = None
    k = 0
    while k < len(todo):
        o, v = todo[k]
        addr = a2 + o
        if si_val is None or not 0x20 <= addr - si_val <= 0x7E:
            # the window: as many of the remaining patches as fit in 95 bytes from this one
            last = addr
            for o2, _v2 in todo[k:]:
                if a2 + o2 - addr <= 0x40:
                    last = a2 + o2
            si_val = set_si(addr, last)
        d = addr - si_val
        best = None
        for _attempt in range(2):
            best = None
            for s_ in ([forced[o]] if o in forced else PRINTABLE):
                for op, need in ((0x30, s_ ^ v), (0x28, (s_ - v) & 0xFF)):
                    path = _path(al, need)
                    cost = 2 * len(path)
                    if best is None or cost < best[0]:
                        best = (cost, s_, op, path, need)
            ins = b"".join(bytes(p) for p in best[3]) + bytes([best[2], 0x44, d])
            if len(lines[-1]) + len(ins) <= line:
                break
            newline()                     # breaking the line changes AL: choose again from the new AL
        _cost, s_, op, path, need = best
        lines[-1].extend(ins)
        al = need
        stored[o] = s_
        k += 1

    # Pad stage 1 out to its full lines with `inc cx` (harmless; also keeps 8+ bytes between the
    # last patch and stage 2, for the 8086 prefetch queue).
    while len(lines) < s1_lines:
        lines[-1].extend(bytes([FILLER]) * (line - len(lines[-1])))
        lines.append(bytearray([FILLER]))
    if line - len(lines[-1]) < 8:
        raise _TooBig()
    lines[-1].extend(bytes([FILLER]) * (line - len(lines[-1])))

    s2 = bytes(stored[i] for i in range(len(want)))
    cuts = [0] + [p_ + 2 for p_ in breaks]
    ends = breaks + [len(want)]
    s2_lines = [bytes([FILLER]) + s2[cuts[0]:ends[0]]] + [s2[c:e] for c, e in zip(cuts[1:], ends[1:])]
    if 0x100 + sum(len(l) + 2 for l in [*lines, *s2_lines]) > SAVED_ROW:
        raise LoaderError("the loader runs into its own buffer")
    out = [bytes(l) for l in lines] + s2_lines
    for l in out:
        if any(not 0x20 <= c <= 0x7E for c in l):
            raise LoaderError("non-printable byte in the loader")
        if len(l) > 126:
            raise LoaderError("loader line too long for COPY CON")
    return [l.decode("ascii") for l in out]


def encode(data: bytes) -> str:
    """The payload as stage 2 reads it: two letters per byte (A-P, high nibble first)."""
    return "".join(chr(65 + (c >> 4)) + chr(65 + (c & 15)) for c in data)
