"""
x86mini.py - just enough of an 8086 (and DOS) to run the printable loader in tests.

Real mode, one 64 KB segment (a .COM's CS=DS=ES=SS). Implements only the instructions the loader
uses; anything else raises, so a generator bug shows up as a test failure, not a silent pass.
DOS calls go to callbacks: getc() for input (AH=07h), putc() for output (AH=02h/06h), and a dict
filesystem for create/write/close.
"""

from __future__ import annotations

import asyncio


class Unsupported(Exception):
    pass


class Cpu:
    REGS16 = ["ax", "cx", "dx", "bx", "sp", "bp", "si", "di"]

    def __init__(self, image: bytes, fs: dict):
        self.mem = bytearray(0x10000)
        self.ds = 0                    # 0 = the .COM's own segment; 0xB800 = the colour text screen
        self.es = 0
        self.video = bytearray(b"\x20\x07" * 2000)   # the screen (80x25 cells), blank to start with
        for i, ch in enumerate(b"C:\\>CTTY COM1"):    # the bottom row shows the last command typed
            self.video[24 * 160 + 2 * i] = ch
        self.bar_writes = 0            # blocks the program drew straight into it
        self.row_shots = []            # the bottom row's text each time the program wrote a percentage digit
        # One 8250 UART (COM1 at 3F8h, COM2 at 2F8h, as the BIOS data area says): the program can drive the port
        # itself. Received bytes come from `rx` (an asyncio.Queue, set by whoever runs the program); sent bytes go
        # to putc. The divisor starts at 2400 baud's.
        self.rx = None
        self.divisor = 48
        self.dlab = False
        self.divisors = []             # every divisor the program set, in order
        self.uart_bases = (0x3F8, 0x2F8, 0x3E8, 0x2E8)
        self._putc = None
        self.mem[0x100:0x100 + len(image)] = image
        self.r = {n: 0 for n in self.REGS16}
        self.r["ax"] = 0xBEEF          # junk: the loader must not assume anything
        self.r["sp"] = 0xFFFE
        self.ip = 0x100
        self.cf = self.zf = False
        self.fs = fs
        self.handles = {}
        self.exit = None
        self.steps = 0

    # 8-bit register access: 0..3 = al,cl,dl,bl  4..7 = ah,ch,dh,bh
    def r8(self, i):
        v = self.r[self.REGS16[i & 3]]
        return (v >> 8) & 0xFF if i & 4 else v & 0xFF

    def w8(self, i, val):
        n = self.REGS16[i & 3]
        v = self.r[n]
        self.r[n] = ((v & 0x00FF) | ((val & 0xFF) << 8)) if i & 4 else ((v & 0xFF00) | (val & 0xFF))

    def fetch(self):
        b = self.mem[self.ip]
        self.ip = (self.ip + 1) & 0xFFFF
        return b

    def fetch16(self):
        lo = self.fetch()
        return lo | (self.fetch() << 8)

    def ea(self, modrm):
        """Effective address for the mod/rm forms the loader uses."""
        mod, rm = modrm >> 6, modrm & 7
        if mod == 1 and rm == 4:                       # [si+d8]
            d = self.fetch()
            d = d - 256 if d & 0x80 else d
            return (self.r["si"] + d) & 0xFFFF
        raise Unsupported(f"modrm {modrm:#x}")

    def rd16(self, a):
        """A word at DS:a (the .COM's segment, or 0040h: the BIOS data area)."""
        if self.ds == 0x40:
            if a == 0x6C:
                import time
                return int(time.monotonic() * 18.2) & 0xFFFF
            if 0 <= a < 8:
                return self.uart_bases[a // 2]
            raise Unsupported(f"BIOS data {a:#x}")
        if self.ds:
            raise Unsupported(f"read from segment {self.ds:#x}")
        return self.mem[a] | (self.mem[(a + 1) & 0xFFFF] << 8)

    def wr16(self, a, v):
        if self.ds:
            raise Unsupported(f"write to segment {self.ds:#x}")
        self.mem[a], self.mem[(a + 1) & 0xFFFF] = v & 0xFF, (v >> 8) & 0xFF

    def port_base(self, port):
        for b in self.uart_bases:
            if b <= port <= b + 7:
                return b, port - b
        raise Unsupported(f"port {port:#x}")

    async def port_in(self, port):
        _b, reg = self.port_base(port)
        if reg == 5:                                   # LSR: data ready? the transmitter is always empty
            if self.rx is not None and self.rx.empty():
                await asyncio.sleep(0.001)             # let the bytes come in
            ready = self.rx is not None and not self.rx.empty()
            return 0x60 | (1 if ready else 0)
        if reg == 0 and self.dlab:
            return self.divisor & 0xFF
        if reg == 1 and self.dlab:
            return self.divisor >> 8
        if reg == 0:
            return self.rx.get_nowait() if self.rx is not None and not self.rx.empty() else 0
        return 0

    def port_out(self, port, v):
        _b, reg = self.port_base(port)
        if reg == 3:
            if self.dlab and not v & 0x80:
                self.divisors.append(self.divisor)
            self.dlab = bool(v & 0x80)
        elif reg == 0 and self.dlab:
            self.divisor = (self.divisor & 0xFF00) | v
        elif reg == 1 and self.dlab:
            self.divisor = (self.divisor & 0x00FF) | (v << 8)
        elif reg == 0:
            self._putc(v)

    def flags8(self, res):
        self.zf = (res & 0xFF) == 0

    async def run(self, getc, putc, limit=50_000_000):
        self._putc = putc
        while self.exit is None:
            self.steps += 1
            if self.steps > limit:
                raise RuntimeError("too many steps")
            op = self.fetch()
            r = self.r
            if op == 0x24:                       # and al, imm8
                v = self.r8(0) & self.fetch(); self.w8(0, v); self.cf = False; self.flags8(v)
            elif op == 0x2C:                     # sub al, imm8
                a, b = self.r8(0), self.fetch(); self.cf = a < b; v = (a - b) & 0xFF; self.w8(0, v); self.flags8(v)
            elif op == 0x34:                     # xor al, imm8
                v = self.r8(0) ^ self.fetch(); self.w8(0, v); self.cf = False; self.flags8(v)
            elif op == 0x3C:                     # cmp al, imm8
                a, b = self.r8(0), self.fetch(); self.cf = a < b; self.zf = a == b
            elif op == 0x25:                     # and ax, imm16
                r["ax"] &= self.fetch16(); self.cf = False; self.zf = r["ax"] == 0
            elif op == 0x35:                     # xor ax, imm16
                r["ax"] ^= self.fetch16(); self.cf = False; self.zf = r["ax"] == 0
            elif op == 0x2D:                     # sub ax, imm16
                b = self.fetch16(); self.cf = r["ax"] < b; r["ax"] = (r["ax"] - b) & 0xFFFF; self.zf = r["ax"] == 0
            elif op == 0x0D:                     # or ax, imm16 (a COPY CON line break)
                r["ax"] |= self.fetch16(); self.cf = False; self.zf = r["ax"] == 0
            elif 0x40 <= op <= 0x47:             # inc r16
                n = self.REGS16[op - 0x40]; r[n] = (r[n] + 1) & 0xFFFF; self.zf = r[n] == 0
            elif 0x48 <= op <= 0x4F:             # dec r16
                n = self.REGS16[op - 0x48]; r[n] = (r[n] - 1) & 0xFFFF; self.zf = r[n] == 0
            elif 0x50 <= op <= 0x57:             # push r16
                r["sp"] = (r["sp"] - 2) & 0xFFFF; v = r[self.REGS16[op - 0x50]]
                self.mem[r["sp"]] = v & 0xFF; self.mem[r["sp"] + 1] = v >> 8
            elif 0x58 <= op <= 0x5F:             # pop r16
                v = self.mem[r["sp"]] | (self.mem[r["sp"] + 1] << 8); r["sp"] = (r["sp"] + 2) & 0xFFFF
                r[self.REGS16[op - 0x58]] = v
            elif op == 0x30 and self.mem[self.ip] >> 6 == 3:    # xor r8, r8 (register form)
                modrm = self.fetch(); v = self.r8(modrm & 7) ^ self.r8((modrm >> 3) & 7)
                self.w8(modrm & 7, v); self.cf = False; self.flags8(v)
            elif op in (0x30, 0x28):             # xor/sub r/m8, r8
                modrm = self.fetch(); reg = (modrm >> 3) & 7; a = self.ea(modrm); s = self.r8(reg)
                m = self.mem[a]
                v = m ^ s if op == 0x30 else (m - s) & 0xFF
                if op == 0x28:
                    self.cf = m < s
                self.mem[a] = v; self.flags8(v)
            elif op == 0xBF:                     # mov di, imm16
                r["di"] = self.fetch16()
            elif op == 0xBA:                     # mov dx, imm16
                r["dx"] = self.fetch16()
            elif op == 0xB8:                     # mov ax, imm16
                r["ax"] = self.fetch16()
            elif op == 0xB2:                     # mov dl, imm8
                self.w8(2, self.fetch())
            elif op == 0xB4:                     # mov ah, imm8
                self.w8(4, self.fetch())
            elif op == 0xE8:                     # call rel16
                d = self.fetch16(); r["sp"] = (r["sp"] - 2) & 0xFFFF
                self.mem[r["sp"]] = self.ip & 0xFF; self.mem[r["sp"] + 1] = self.ip >> 8
                self.ip = (self.ip + d) & 0xFFFF
            elif op == 0xC3:                     # ret
                self.ip = self.mem[r["sp"]] | (self.mem[r["sp"] + 1] << 8); r["sp"] = (r["sp"] + 2) & 0xFFFF
            elif op in (0x72, 0x74, 0x75, 0x77, 0xEB):
                d = self.fetch(); d = d - 256 if d & 0x80 else d
                take = {0x72: self.cf, 0x74: self.zf, 0x75: not self.zf,
                        0x77: not self.cf and not self.zf, 0xEB: True}[op]
                if take:
                    self.ip = (self.ip + d) & 0xFFFF
            elif op == 0x88 and self.mem[self.ip] == 0x26:   # mov [d16], ah (a digit into the screen)
                self.fetch(); a = self.fetch16()
                if self.ds != 0xB800:
                    raise Unsupported("88 26 segment")
                if a < len(self.video):
                    self.video[a] = self.r8(4)
            elif op == 0x88:                     # mov r/m8, r8 (register form)
                modrm = self.fetch()
                if modrm >> 6 != 3:
                    raise Unsupported("88 mem")
                self.w8(modrm & 7, self.r8((modrm >> 3) & 7))
            elif op == 0x89:                     # mov r/m16, r16 (register form)
                modrm = self.fetch()
                if modrm >> 6 != 3:
                    raise Unsupported("89 mem")
                r[self.REGS16[modrm & 7]] = r[self.REGS16[(modrm >> 3) & 7]]
            elif op == 0x08:                     # or r/m8, r8 (register form)
                modrm = self.fetch(); v = self.r8(modrm & 7) | self.r8((modrm >> 3) & 7)
                self.w8(modrm & 7, v); self.cf = False; self.flags8(v)
            elif op == 0x31:                     # xor r/m16, r16 (register form)
                modrm = self.fetch(); n = self.REGS16[modrm & 7]
                r[n] ^= r[self.REGS16[(modrm >> 3) & 7]]; self.cf = False; self.zf = r[n] == 0
            elif op == 0xD0:                     # shl / shr r/m8, 1
                modrm = self.fetch()
                v = self.r8(modrm & 7)
                if modrm & 0xF8 == 0xE0:
                    self.cf = bool(v & 0x80); self.w8(modrm & 7, (v << 1) & 0xFF)
                elif modrm & 0xF8 == 0xE8:
                    self.cf = bool(v & 1); self.w8(modrm & 7, v >> 1); self.zf = (v >> 1) == 0
                else:
                    raise Unsupported("D0")
            elif op == 0xAA:                     # stosb
                self.mem[r["di"]] = self.r8(0); r["di"] = (r["di"] + 1) & 0xFFFF
            elif op == 0xF7 and self.mem[self.ip] >> 6 == 3 and (self.mem[self.ip] >> 3) & 7 in (4, 6):   # mul / div r16
                modrm = self.fetch(); s = r[self.REGS16[modrm & 7]]
                if (modrm >> 3) & 7 == 4:
                    v = r["ax"] * s; r["ax"], r["dx"] = v & 0xFFFF, v >> 16; self.cf = r["dx"] != 0
                else:
                    n = (r["dx"] << 16) | r["ax"]
                    if s == 0 or n // s > 0xFFFF:
                        raise RuntimeError("divide overflow")
                    r["ax"], r["dx"] = n // s, n % s
            elif op == 0xF7:                     # test r/m16, imm16 (register form)
                modrm = self.fetch(); v = r[self.REGS16[modrm & 7]] & self.fetch16(); self.cf = False; self.zf = v == 0
            elif op == 0x81:                     # sub / cmp r/m16, imm16 (register form, /5 and /7)
                modrm = self.fetch()
                if (modrm >> 3) & 7 not in (5, 7) or modrm >> 6 != 3:
                    raise Unsupported("81")
                n = self.REGS16[modrm & 7]; b = self.fetch16(); self.cf = r[n] < b; v = (r[n] - b) & 0xFFFF
                self.zf = v == 0
                if (modrm >> 3) & 7 == 5:
                    r[n] = v
            elif op == 0x39:                     # cmp r/m16, r16 (register form)
                modrm = self.fetch()
                if modrm >> 6 != 3:
                    raise Unsupported("39 mem")
                a_, b_ = r[self.REGS16[modrm & 7]], r[self.REGS16[(modrm >> 3) & 7]]; self.cf = a_ < b_; self.zf = a_ == b_
            elif op == 0x73:                     # jnc rel8
                d = self.fetch(); d = d - 256 if d & 0x80 else d
                if not self.cf:
                    self.ip = (self.ip + d) & 0xFFFF
            elif op == 0xFF and self.mem[self.ip] == 0x06:   # inc word [d16]
                self.fetch(); a_ = self.fetch16(); v = (self.rd16(a_) + 1) & 0xFFFF; self.wr16(a_, v); self.zf = v == 0
            elif op == 0xB1:                     # mov cl, imm8
                self.w8(1, self.fetch())
            elif op == 0xD3:                     # shr / rol r16, cl (register form, /5 and /0)
                modrm = self.fetch(); n = self.REGS16[modrm & 7]; c = r["cx"] & 0x1F
                if modrm & 0xF8 == 0xE8:
                    r[n] >>= c; self.zf = r[n] == 0
                elif modrm & 0xF8 == 0xC0:
                    c &= 15; r[n] = ((r[n] << c) | (r[n] >> (16 - c))) & 0xFFFF
                else:
                    raise Unsupported("D3")
            elif op == 0xD1:                     # shl r16, 1 (register form, /4)
                modrm = self.fetch()
                if modrm & 0xF8 != 0xE0:
                    raise Unsupported("D1")
                n = self.REGS16[modrm & 7]; self.cf = bool(r[n] & 0x8000); r[n] = (r[n] << 1) & 0xFFFF
            elif op == 0x1E:                     # push ds
                r["sp"] = (r["sp"] - 2) & 0xFFFF; self.mem[r["sp"]] = self.ds & 0xFF; self.mem[r["sp"] + 1] = self.ds >> 8
            elif op == 0x1F:                     # pop ds
                self.ds = self.mem[r["sp"]] | (self.mem[r["sp"] + 1] << 8); r["sp"] = (r["sp"] + 2) & 0xFFFF
            elif op == 0x8E:                     # mov ds/es, r16
                modrm = self.fetch()
                if modrm & 0xF8 == 0xD8:
                    self.ds = r[self.REGS16[modrm & 7]]
                elif modrm & 0xF8 == 0xC0:
                    self.es = r[self.REGS16[modrm & 7]]
                else:
                    raise Unsupported("8E")
            elif op == 0x06:                     # push es
                r["sp"] = (r["sp"] - 2) & 0xFFFF; self.mem[r["sp"]] = self.es & 0xFF; self.mem[r["sp"] + 1] = self.es >> 8
            elif op == 0x07:                     # pop es
                self.es = self.mem[r["sp"]] | (self.mem[r["sp"] + 1] << 8); r["sp"] = (r["sp"] + 2) & 0xFFFF
            elif op == 0xBE:                     # mov si, imm16
                r["si"] = self.fetch16()
            elif op == 0xB9:                     # mov cx, imm16
                r["cx"] = self.fetch16()
            elif op == 0xF3 and self.mem[self.ip] == 0xAB:   # rep stosw (into the screen or our segment)
                self.fetch()
                dst = self.video if self.es == 0xB800 else self.mem if self.es == 0 else None
                if dst is None:
                    raise Unsupported("stosw segment")
                while r["cx"]:
                    d = r["di"]
                    if d + 1 < len(dst):
                        dst[d], dst[d + 1] = r["ax"] & 0xFF, r["ax"] >> 8
                    r["di"] = (r["di"] + 2) & 0xFFFF; r["cx"] -= 1
            elif op == 0xAB:                     # stosw
                dst = self.video if self.es == 0xB800 else self.mem
                d = r["di"]
                if d + 1 < len(dst):
                    dst[d], dst[d + 1] = r["ax"] & 0xFF, r["ax"] >> 8
                r["di"] = (r["di"] + 2) & 0xFFFF
            elif op == 0xAC:                     # lodsb (from our segment)
                if self.ds:
                    raise Unsupported("lodsb segment")
                self.w8(0, self.mem[r["si"]]); r["si"] = (r["si"] + 1) & 0xFFFF
            elif op == 0xBB:                     # mov bx, imm16
                r["bx"] = self.fetch16()
            elif op == 0x76:                     # jbe rel8
                d = self.fetch(); d = d - 256 if d & 0x80 else d
                if self.cf or self.zf:
                    self.ip = (self.ip + d) & 0xFFFF
            elif op in (0xE2, 0xE3):             # loop / jcxz rel8
                d = self.fetch(); d = d - 256 if d & 0x80 else d
                if op == 0xE2:
                    r["cx"] = (r["cx"] - 1) & 0xFFFF
                    take = r["cx"] != 0
                else:
                    take = r["cx"] == 0
                if take:
                    self.ip = (self.ip + d) & 0xFFFF
            elif op == 0xD4:                     # aam
                base = self.fetch(); al = self.r8(0); self.w8(4, al // base); self.w8(0, al % base); self.zf = al % base == 0
            elif op == 0x05:                     # add ax, imm16
                v = r["ax"] + self.fetch16(); self.cf = v > 0xFFFF; r["ax"] = v & 0xFFFF; self.zf = r["ax"] == 0
            elif op == 0x80 and self.mem[self.ip] >> 6 == 3:   # cmp r8, imm8 (register form, /7)
                modrm = self.fetch()
                if modrm >> 6 != 3 or (modrm >> 3) & 7 != 7:
                    raise Unsupported("80")
                a, b = self.r8(modrm & 7), self.fetch(); self.cf = a < b; self.zf = a == b
            elif op == 0xA2:                     # mov [d16], al
                v = self.r8(0)
                a = self.fetch16()
                if self.ds == 0xB800:
                    if a < len(self.video):
                        self.video[a] = v
                    if op == 0xA2:
                        self.row_shots.append(bytes(self.video[24 * 160:25 * 160:2]).decode('latin-1'))
                elif self.ds == 0:
                    self.mem[a] = v
                else:
                    raise Unsupported("mov [d16] segment")
            elif op == 0xF3:                     # rep movsw (between our segment and the screen)
                if self.fetch() != 0xA5:
                    raise Unsupported("F3")
                seg = lambda s_: self.video if s_ == 0xB800 else self.mem if s_ == 0 else None
                src, dst = seg(self.ds), seg(self.es)
                if src is None or dst is None:
                    raise Unsupported("movsw segment")
                while r["cx"]:
                    for k in range(2):
                        a, d = r["si"] + k, r["di"] + k
                        v = src[a] if a < len(src) else 0
                        if d < len(dst):
                            dst[d] = v
                    r["si"] = (r["si"] + 2) & 0xFFFF; r["di"] = (r["di"] + 2) & 0xFFFF; r["cx"] -= 1
            elif op == 0xC7:                     # mov word [bx(+d16)], imm16 (only into the screen)
                modrm = self.fetch()
                if modrm not in (0x87, 0x07) or self.ds != 0xB800:
                    raise Unsupported("C7")
                a = (r["bx"] + (self.fetch16() if modrm == 0x87 else 0)) & 0xFFFF; v = self.fetch16()
                if a + 1 < len(self.video):
                    self.video[a], self.video[a + 1] = v & 0xFF, v >> 8
                self.bar_writes += 1
            elif op == 0xB0:                     # mov al, imm8
                self.w8(0, self.fetch())
            elif op == 0xB5:                     # mov ch, imm8
                self.w8(5, self.fetch())
            elif op == 0x04:                     # add al, imm8
                a = self.r8(0) + self.fetch(); self.cf = a > 0xFF; self.w8(0, a); self.flags8(a)
            elif op == 0xA8:                     # test al, imm8
                v = self.r8(0) & self.fetch(); self.cf = False; self.zf = v == 0
            elif op == 0x3D:                     # cmp ax, imm16
                a, b = r["ax"], self.fetch16(); self.cf = a < b; self.zf = a == b
            elif op == 0x84:                     # test r8, r8 (register form)
                modrm = self.fetch()
                if modrm >> 6 != 3:
                    raise Unsupported("84 mem")
                v = self.r8(modrm & 7) & self.r8((modrm >> 3) & 7); self.cf = False; self.zf = v == 0
            elif op == 0xEC:                     # in al, dx
                self.w8(0, await self.port_in(r["dx"]))
            elif op == 0xEE:                     # out dx, al
                self.port_out(r["dx"], self.r8(0))
            elif op == 0x83 and self.mem[self.ip] >> 6 == 3:   # add/sub r16, imm8 (register form)
                modrm = self.fetch(); n = self.REGS16[modrm & 7]; v = self.fetch()
                v = v - 256 if v & 0x80 else v
                if modrm >> 6 != 3 or (modrm >> 3) & 7 not in (0, 5):
                    raise Unsupported("83")
                r[n] = (r[n] + v if (modrm >> 3) & 7 == 0 else r[n] - v) & 0xFFFF; self.zf = r[n] == 0
            elif op == 0x8B:                     # mov r16, [mem]: [d16] or [bx]
                modrm = self.fetch(); reg = self.REGS16[(modrm >> 3) & 7]
                if modrm & 0xC7 == 0x06:
                    r[reg] = self.rd16(self.fetch16())
                elif modrm & 0xC7 == 0x07:
                    r[reg] = self.rd16(r["bx"])
                else:
                    raise Unsupported("8B")
            elif op == 0xA1:                     # mov ax, [d16]
                r["ax"] = self.rd16(self.fetch16())
            elif op == 0xA3:                     # mov [d16], ax
                self.wr16(self.fetch16(), r["ax"])
            elif op == 0x2B:                     # sub ax, [d16]
                modrm = self.fetch()
                if modrm != 0x06:
                    raise Unsupported("2B")
                b = self.rd16(self.fetch16()); self.cf = r["ax"] < b; r["ax"] = (r["ax"] - b) & 0xFFFF; self.zf = r["ax"] == 0
            elif op == 0x01:                     # add r16, r16 (register form)
                modrm = self.fetch(); n = self.REGS16[modrm & 7]
                v = r[n] + r[self.REGS16[(modrm >> 3) & 7]]; self.cf = v > 0xFFFF; r[n] = v & 0xFFFF; self.zf = r[n] == 0
            elif op == 0x29:                     # sub r16, r16 (register form)
                modrm = self.fetch(); n = self.REGS16[modrm & 7]; b = r[self.REGS16[(modrm >> 3) & 7]]
                self.cf = r[n] < b; r[n] = (r[n] - b) & 0xFFFF; self.zf = r[n] == 0
            elif op == 0xD2:                     # shl r8, cl (register form, /4)
                modrm = self.fetch()
                if modrm & 0xF8 != 0xE0:
                    raise Unsupported("D2")
                v = (self.r8(modrm & 7) << (r["cx"] & 0x1F)) & 0xFF; self.w8(modrm & 7, v)
            elif op == 0xFE:                     # dec r8 (register form, /1)
                modrm = self.fetch()
                if modrm & 0xF8 != 0xC8:
                    raise Unsupported("FE")
                v = (self.r8(modrm & 7) - 1) & 0xFF; self.w8(modrm & 7, v); self.zf = v == 0
            elif op == 0xE9:                     # jmp rel16
                d = self.fetch16(); self.ip = (self.ip + d) & 0xFFFF
            elif op == 0xF8:
                self.cf = False
            elif op == 0xF9:
                self.cf = True
            elif op == 0x9C:                     # pushf (just CF and ZF are kept)
                r["sp"] = (r["sp"] - 2) & 0xFFFF; v = int(self.cf) | (int(self.zf) << 6)
                self.mem[r["sp"]] = v & 0xFF; self.mem[r["sp"] + 1] = 0
            elif op == 0x9D:                     # popf
                v = self.mem[r["sp"]]; r["sp"] = (r["sp"] + 2) & 0xFFFF; self.cf = bool(v & 1); self.zf = bool(v & 0x40)
            elif op == 0xC6 and self.mem[self.ip] == 0x06:   # mov byte [d16], imm8
                self.fetch(); a = self.fetch16(); v = self.fetch()
                if self.ds:
                    raise Unsupported("C6 segment")
                self.mem[a] = v
            elif op == 0x80 and self.mem[self.ip] == 0x3E:   # cmp byte [d16], imm8
                self.fetch(); a = self.fetch16(); b = self.fetch()
                if self.ds:
                    raise Unsupported("80 3E segment")
                m = self.mem[a]; self.cf = m < b; self.zf = m == b
            elif op == 0x83 and self.mem[self.ip] == 0x3E:   # cmp word [d16], imm8
                self.fetch(); a = self.fetch16(); b = self.fetch(); b = b - 256 if b & 0x80 else b
                m = self.rd16(a); self.cf = m < (b & 0xFFFF); self.zf = m == (b & 0xFFFF)
            elif op == 0xCD:
                if self.fetch() != 0x21:
                    raise Unsupported("int")
                await self.dos(getc, putc)
            else:
                raise Unsupported(f"opcode {op:#04x} at {self.ip - 1:#06x}")
        return self.exit

    async def dos(self, getc, putc):
        r = self.r
        ah = self.r8(4)
        if ah == 0x07:
            self.w8(0, await getc())
        elif ah in (0x02, 0x06):
            putc(self.r8(2))
        elif ah == 0x3C:
            name = bytes(self.mem[r["dx"]:self.mem.index(0, r["dx"])]).decode()
            self.fs[name.upper()] = bytearray()
            h = 5 + len(self.handles)
            self.handles[h] = name.upper()
            r["ax"] = h; self.cf = False
        elif ah == 0x3D:                    # open (to read)
            name = bytes(self.mem[r["dx"]:self.mem.index(0, r["dx"])]).decode().upper()
            if name not in self.fs:
                r["ax"] = 2; self.cf = True
            else:
                h = 5 + len(self.handles) + 10
                self.handles[h] = name; self.reads = getattr(self, 'reads', {}); self.reads[h] = 0
                r["ax"] = h; self.cf = False
        elif ah == 0x3F:                    # read
            data = self.fs[self.handles[r["bx"]]]; at = self.reads[r["bx"]]
            chunk = bytes(data[at:at + r["cx"]]); self.reads[r["bx"]] = at + len(chunk)
            self.mem[r["dx"]:r["dx"] + len(chunk)] = chunk
            r["ax"] = len(chunk); self.cf = False
        elif ah == 0x40:
            f = self.fs[self.handles[r["bx"]]]
            room = getattr(self, "disk_room", None)
            n = r["cx"] if room is None else max(0, min(r["cx"], room - len(f)))
            f.extend(self.mem[r["dx"]:r["dx"] + n])
            self.writes = getattr(self, "writes", []) + [r["cx"]]
            r["ax"] = n; self.cf = False
        elif ah == 0x3E:
            self.handles.pop(r["bx"], None); self.cf = False
        elif ah == 0x4C:
            self.exit = self.r8(0)
        else:
            raise Unsupported(f"int 21h ah={ah:#x}")
