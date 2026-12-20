"""
x86mini.py - just enough of an 8086 (and DOS) to run the printable loader in tests.

Real mode, one 64 KB segment (a .COM's CS=DS=ES=SS). Implements only the instructions the loader
uses; anything else raises, so a generator bug shows up as a test failure, not a silent pass.
DOS calls go to callbacks: getc() for input (AH=07h), putc() for output (AH=02h/06h), and a dict
filesystem for create/write/close.
"""

from __future__ import annotations


class Unsupported(Exception):
    pass


class Cpu:
    REGS16 = ["ax", "cx", "dx", "bx", "sp", "bp", "si", "di"]

    def __init__(self, image: bytes, fs: dict):
        self.mem = bytearray(0x10000)
        self.ds = 0                    # 0 = the .COM's own segment; 0xB800 = the colour text screen
        self.video = bytearray(4000)   # what the program wrote to the screen (80x25 cells)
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

    def flags8(self, res):
        self.zf = (res & 0xFF) == 0

    async def run(self, getc, putc, limit=50_000_000):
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
            elif op == 0xD0:                     # shl r/m8, 1
                modrm = self.fetch()
                if modrm & 0xF8 != 0xE0:
                    raise Unsupported("D0")
                v = self.r8(modrm & 7); self.cf = bool(v & 0x80); self.w8(modrm & 7, (v << 1) & 0xFF)
            elif op == 0xAA:                     # stosb
                self.mem[r["di"]] = self.r8(0); r["di"] = (r["di"] + 1) & 0xFFFF
            elif op == 0xF7:                     # test r/m16, imm16 (register form)
                modrm = self.fetch(); v = r[self.REGS16[modrm & 7]] & self.fetch16(); self.cf = False; self.zf = v == 0
            elif op == 0x81:                     # sub r/m16, imm16 (register form, /5)
                modrm = self.fetch()
                if (modrm >> 3) & 7 != 5 or modrm >> 6 != 3:
                    raise Unsupported("81")
                n = self.REGS16[modrm & 7]; b = self.fetch16(); self.cf = r[n] < b; r[n] = (r[n] - b) & 0xFFFF
            elif op == 0xB1:                     # mov cl, imm8
                self.w8(1, self.fetch())
            elif op == 0xD3:                     # shr r16, cl (register form, /5)
                modrm = self.fetch()
                if modrm & 0xF8 != 0xE8:
                    raise Unsupported("D3")
                n = self.REGS16[modrm & 7]; c = r["cx"] & 0x1F; r[n] >>= c; self.zf = r[n] == 0
            elif op == 0xD1:                     # shl r16, 1 (register form, /4)
                modrm = self.fetch()
                if modrm & 0xF8 != 0xE0:
                    raise Unsupported("D1")
                n = self.REGS16[modrm & 7]; self.cf = bool(r[n] & 0x8000); r[n] = (r[n] << 1) & 0xFFFF
            elif op == 0x1E:                     # push ds
                r["sp"] = (r["sp"] - 2) & 0xFFFF; self.mem[r["sp"]] = self.ds & 0xFF; self.mem[r["sp"] + 1] = self.ds >> 8
            elif op == 0x1F:                     # pop ds
                self.ds = self.mem[r["sp"]] | (self.mem[r["sp"] + 1] << 8); r["sp"] = (r["sp"] + 2) & 0xFFFF
            elif op == 0x8E:                     # mov ds, r16
                modrm = self.fetch()
                if modrm & 0xF8 != 0xD8:
                    raise Unsupported("8E")
                self.ds = r[self.REGS16[modrm & 7]]
            elif op == 0xC7:                     # mov word [bx+d16], imm16 (only into the screen)
                modrm = self.fetch()
                if modrm != 0x87 or self.ds != 0xB800:
                    raise Unsupported("C7")
                a = (r["bx"] + self.fetch16()) & 0xFFFF; v = self.fetch16()
                if a + 1 < len(self.video):
                    self.video[a], self.video[a + 1] = v & 0xFF, v >> 8
            elif op == 0xF8:
                self.cf = False
            elif op == 0xF9:
                self.cf = True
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
        elif ah == 0x40:
            self.fs[self.handles[r["bx"]]].extend(self.mem[r["dx"]:r["dx"] + r["cx"]])
            r["ax"] = r["cx"]; self.cf = False
        elif ah == 0x3E:
            self.handles.pop(r["bx"], None); self.cf = False
        elif ah == 0x4C:
            self.exit = self.r8(0)
        else:
            raise Unsupported(f"int 21h ah={ah:#x}")
