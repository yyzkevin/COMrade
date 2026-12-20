"""
printable.py - a tiny DOS loader made only of printable characters, typed in with COPY CON.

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
  from standard input (the serial console) as letters A-P, one per nibble, writes an ack "+"
  after every 8 bytes so the sender never overruns the UART, then on "." writes the file and
  prints "!" (or "?" if DOS refused the file).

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
BUF = 0x0400          # where stage 2 collects the payload (the .COM's own segment, past the code)
LINE = 100            # characters per COPY CON line (DOS takes up to 127)
FILLER = ord("A")     # `inc cx`: harmless where it runs, and the imm byte after a line break
VIDEO_ROW = 24        # the bottom row of an 80x25 colour text screen (segment B800h): stage 2's progress bar
S2_LINE = 125         # stage 2 bytes on its first line (after the filler); the rest go on a second line


class LoaderError(RuntimeError):
    pass


# ----------------------------------------------------------------------------- stage 2

def stage2(base: int, name: str) -> bytes:
    """Stage 2 assembled for address `base` (in the .COM's segment). See the module docstring."""
    code = bytearray()
    labels: dict[str, int] = {}
    fix: list[tuple[int, str, str]] = []   # (position, label, kind)

    def b(*xs):
        code.extend(xs)

    def label(n):
        labels[n] = base + len(code)

    def rel8(op, target):
        b(op, 0); fix.append((len(code) - 1, target, "rel8"))

    def call(target):
        b(0xE8, 0, 0); fix.append((len(code) - 2, target, "rel16"))

    b(0xB2, READY, 0xB4, 0x06, 0xCD, 0x21)     # mov dl,ACK / mov ah,6 / int 21h: "ready, send"
    b(0xBF, BUF & 0xFF, BUF >> 8)              # mov di, BUF
    label("loop")
    call("getn")                               # high nibble
    rel8(0x72, "done")                         # jc done ('.')
    b(0x88, 0xC3)                              # mov bl, al
    b(0xD0, 0xE3, 0xD0, 0xE3, 0xD0, 0xE3, 0xD0, 0xE3)   # shl bl,1 (x4)
    call("getn")                               # low nibble
    rel8(0x72, "done")
    b(0x08, 0xD8)                              # or al, bl
    b(0xAA)                                    # stosb
    b(0xF7, 0xC7, 0x07, 0x00)                  # test di, 7
    rel8(0x75, "loop")                         # jnz loop
    # A progress bar on the PC's own screen (CTTY sends DOS's output down the serial line, so the screen is quiet):
    # one block on the bottom row of the colour text screen per 512 bytes received.
    b(0x89, 0xFB)                              # mov bx, di
    b(0xB1, 0x09, 0xD3, 0xEB)                  # mov cl, 9 / shr bx, cl
    b(0xD1, 0xE3)                              # shl bx, 1  (two bytes a character cell)
    b(0x1E, 0xB8, 0x00, 0xB8, 0x8E, 0xD8)      # push ds / mov ax, 0B800h / mov ds, ax
    bar = (VIDEO_ROW * 160 - (BUF >> 9) * 2) & 0xFFFF
    b(0xC7, 0x87, bar & 0xFF, bar >> 8, 0xDB, 0x0F)    # mov word [bx+bar], 0FDBh  (bright white block)
    b(0x1F)                                    # pop ds
    b(0xB2, ord("+"))                          # mov dl, '+'  (ack every 8 bytes)
    b(0xB4, 0x06, 0xCD, 0x21)                  # mov ah,6 / int 21h (direct output, no ^C check)
    rel8(0xEB, "loop")                         # jmp loop
    label("getn")
    b(0xB4, 0x07, 0xCD, 0x21)                  # mov ah,7 / int 21h (input, no echo, no ^C check)
    b(0x3C, ord("."))                          # cmp al, '.'
    rel8(0x74, "term")                         # je term
    b(0x2C, ord("A"))                          # sub al, 'A'
    b(0x3C, 0x0F)                              # cmp al, 15
    rel8(0x77, "getn")                         # ja getn (skip anything that isn't A-P)
    b(0xF8, 0xC3)                              # clc / ret
    label("term")
    b(0xF9, 0xC3)                              # stc / ret
    label("done")
    b(0xB4, 0x3C, 0x31, 0xC9)                  # mov ah,3Ch / xor cx,cx  (create, normal attributes)
    b(0xBA, 0, 0); fix.append((len(code) - 2, "name", "abs16"))   # mov dx, name
    b(0xCD, 0x21)
    rel8(0x72, "fail")
    b(0x89, 0xC3)                              # mov bx, ax (handle)
    b(0x89, 0xF9)                              # mov cx, di
    b(0x81, 0xE9, BUF & 0xFF, BUF >> 8)        # sub cx, BUF (length)
    b(0xBA, BUF & 0xFF, BUF >> 8)              # mov dx, BUF
    b(0xB4, 0x40, 0xCD, 0x21)                  # write
    rel8(0x72, "fail")
    b(0xB4, 0x3E, 0xCD, 0x21)                  # close
    b(0xB2, ord("!"))                          # mov dl, '!'
    rel8(0xEB, "out")
    label("fail")
    b(0xB2, ord("?"))                          # mov dl, '?'
    label("out")
    b(0xB4, 0x06, 0xCD, 0x21)                  # report
    b(0xB8, 0x00, 0x4C, 0xCD, 0x21)            # mov ax,4C00h / int 21h
    label("name")
    code.extend(name.encode("ascii") + b"\x00")

    for pos, target, kind in fix:
        t = labels[target]
        if kind == "rel8":
            d = t - (base + pos + 1)
            if not -128 <= d <= 127:
                raise LoaderError("stage 2 jump out of range")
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
    """From AX=0, two printable-immediate ops reaching `target`: `xor ax,A` then `xor ax,B` or
    `sub ax,B`."""
    ok = lambda w: 0x20 <= (w & 0xFF) <= 0x7E and 0x20 <= (w >> 8) <= 0x7E
    for hi in range(0x20, 0x7F):
        for lo in range(0x20, 0x7F):
            a = (hi << 8) | lo
            bx = a ^ target
            if ok(bx):
                return bytes([0x35, lo, hi, 0x35, bx & 0xFF, bx >> 8])
            bs = (a - target) & 0xFFFF
            if ok(bs):
                return bytes([0x35, lo, hi, 0x2D, bs & 0xFF, bs >> 8])
    return None


# ----------------------------------------------------------------------------- the whole loader

def build(name: str = "COMRADE.EXE", line: int = LINE) -> list[str]:
    """The loader as COPY CON lines (printable text only). Run it as a .COM."""
    # Stage 1 needs room; lay it out with a generous budget, then place stage 2 at the start of the
    # next line (after one filler byte), padding stage 1 to exactly fill its lines.
    for budget_lines in range(2, 12):
        try:
            return _build(name, line, budget_lines)
        except _TooBig:
            continue
    raise LoaderError("loader doesn't fit")


class _TooBig(Exception):
    pass


def _build(name: str, line: int, s1_lines: int) -> list[str]:
    # File layout: stage 1 fills lines 0..s1_lines-1 (each followed by CR LF). Stage 2 is the next
    # line on its own: one filler byte (the immediate of the `or ax` that the line break becomes),
    # then stage 2's bytes, stored in printable form.
    a2 = 0x100 + s1_lines * (line + 2) + 1
    want = stage2(a2, name)
    # Stage 2 longer than one line goes on two: the line break between them puts CR LF into stage 2's bytes, so those
    # two bytes are fixed (0Dh 0Ah) and get patched like any other.
    if len(want) > S2_LINE + 2 + 126:
        raise LoaderError("stage 2 doesn't fit on two COPY CON lines")
    forced = {S2_LINE: 0x0D, S2_LINE + 1: 0x0A} if len(want) > S2_LINE else {}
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
    s2_lines = [bytes([FILLER]) + s2[:S2_LINE]] + ([s2[S2_LINE + 2:]] if forced else [])
    out = [bytes(l) for l in lines] + s2_lines
    for l in out:
        if any(not 0x20 <= c <= 0x7E for c in l):
            raise LoaderError("non-printable byte in the loader")
        if len(l) > 126:
            raise LoaderError("loader line too long for COPY CON")
    return [l.decode("ascii") for l in out]


MAX_PAYLOAD = 0xFE00 - BUF    # what fits in the .COM's segment above the buffer start


def encode(data: bytes) -> str:
    """The payload as stage 2 reads it: two letters per byte (A-P, high nibble first)."""
    return "".join(chr(65 + (c >> 4)) + chr(65 + (c & 15)) for c in data)
