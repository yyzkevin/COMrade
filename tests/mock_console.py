"""
mock_console.py - a DOS box whose console has been redirected to the serial line (CTTY COM1).

It starts as a plain console: everything typed is echoed the way DOS does it, a few COMMAND.COM
commands work (DEBUG, IF EXIST ... DEL, REN, COPY CON, running a .BAT), and DEBUG understands the
handful of commands bootstrap.py uses (F, E, RBX, RCX, N, W, Q). Running a batch file that does
CTTY CON and then loads COMRADE switches it into the ordinary MockDos agent on the same stream,
which announces itself with HELLO, exactly like the real thing.
"""

from __future__ import annotations

import asyncio
import re

from comrade import protocol
from mock_dos import MockDos
from x86mini import Cpu


class MockConsoleDos(MockDos):
    def __init__(self, *a, has_debug: bool = True, drop_every: int = 0, drop_at=(), dosbox_x: bool = False,
                 copy_gap: float = 0.3, **kw):
        super().__init__(*a, **kw)
        # DOSBox-X: VER says so; CTTY only moves the standard handles, so COPY CON reads its keyboard (here:
        # nothing ever arrives); COPY COMn reads the port raw until it's been quiet a moment (1 s on DOSBox-X).
        self.dosbox_x = dosbox_x
        self.copy_gap = copy_gap
        self.dev_buf = bytearray()
        self.dev_timer = None
        self.drop_at = set(drop_at)      # test hook: lose these received bytes (by count)
        self.prog_in: asyncio.Queue | None = None
        self.programs_run: list[str] = []
        self.has_debug = has_debug
        self.drop_every = drop_every     # test hook: lose every Nth received byte (like a UART overrun)
        self.mode = "command"            # command | debug | copycon | agent
        self.line = bytearray()
        self.mem = bytearray(0x10000)
        self.reg = {"BX": 0, "CX": 0}
        self.pending_reg = None
        self.debug_name = ""
        self.copy_target = ""
        self.copy_lines: list[str] = []
        self.loaded_with = None
        self.received = 0
        self.typed_garbage = 0

    async def _on_client(self, reader, writer):
        self._writer = writer
        self.connections += 1
        framer = protocol.SerialFramer()
        try:
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                if self.mode == "agent":
                    framer.feed(data)
                    for op, rid, payload in framer.frames():
                        await self._dispatch(op, rid, payload)
                    continue
                for b in data:
                    self.received += 1
                    if self.drop_every and self.received % self.drop_every == 0:
                        continue
                    if self.received in self.drop_at:
                        continue
                    if self.mode == "program":
                        self.prog_in.put_nowait(b)          # a running .COM reads stdin itself (no echo)
                        continue
                    if self.mode == "devcopy":
                        self.dev_buf.append(b)
                        self._arm_devcopy()
                        continue
                    if self.mode == "keyboard_copy":         # DOSBox-X COPY CON: waiting on its own keyboard
                        continue
                    await self._key(b)
                    if self.mode == "agent":
                        break
        except (ConnectionError, asyncio.CancelledError):
            pass

    # ------------------------------------------------------------ console

    def _out(self, text: str):
        self._writer.write(text.encode("latin-1"))

    def _prompt(self):
        self._out("-" if self.mode == "debug" else
                  ("" if self.mode in ("copycon", "devcopy", "keyboard_copy") else "C:\\>"))

    async def _key(self, b: int):
        if b == 0x1B:                                  # ESC: drop the line
            self.line.clear()
            self._out("\\\r\n")
            return
        if b == 0x0D:
            self._out("\r")
            text = self.line.decode("latin-1")
            self.line.clear()
            self._out("\n")
            await self._enter(text)
            await self._writer.drain()
            return
        if b == 0x1A:
            self._out("^Z")
            self.line.append(b)
            return
        if b < 0x20:
            self._out("^" + chr(b + 64))
            return
        if b >= 0x80:
            self.typed_garbage += 1
        self.line.append(b)
        self._out(chr(b))

    async def _enter(self, text: str):
        if self.mode == "debug":
            if not self._debug(text):
                return                                 # waiting for a register value after "RCX"
        elif self.mode == "copycon":
            if "\x1a" in text:
                before = text.split("\x1a", 1)[0]
                if before:
                    self.copy_lines.append(before)
                self.fs[self.copy_target] = bytearray("\r\n".join(self.copy_lines).encode() + b"\r\n")
                self.mode = "command"
                self._out("        1 file(s) copied\r\n\r\n")
            else:
                self.copy_lines.append(text)
                return
        else:
            await self._command(text.strip())
            if self.mode == "agent":
                return
        self._out("\r\n" if self.mode == "command" else "")
        self._prompt()

    async def _command(self, cmd: str):
        up = cmd.upper()
        if not up:
            return
        if up == "DEBUG":
            if not self.has_debug:
                self._out("Bad command or file name\r\n")
                return
            self.mode = "debug"
            self.mem = bytearray(0x10000)
            return
        m = re.fullmatch(r"IF EXIST (\S+) DEL (\S+)", up)
        if m:
            self.fs.pop(m.group(2), None)
            return
        m = re.fullmatch(r"REN (\S+) (\S+)", up)
        if m:
            if m.group(1) not in self.fs:
                self._out("File not found\r\n")
                return
            self.fs[m.group(2)] = self.fs.pop(m.group(1))
            return
        if up == "VER":
            self._out("\r\nDOSBox-X version 2025.02.01 SDL2. Reported DOS version 7.10.\r\n" if self.dosbox_x
                      else "\r\nMS-DOS Version 6.22\r\n")
            return
        m = re.fullmatch(r"ECHO (.*?)(>>?)(\S+)", cmd, re.I)
        if m:
            text, op, name = m.group(1).rstrip(), m.group(2), m.group(3).upper()
            old = self.fs.get(name, bytearray()) if op == ">>" else bytearray()
            self.fs[name] = bytearray(old) + (text + "\r\n").encode("latin-1")
            return
        m = re.fullmatch(r"DIR (\S+)", up)
        if m:
            f = self.fs.get(m.group(1))
            if f is None:
                self._out("File not found\r\n")
            else:
                base, _, ext = m.group(1).partition(".")
                self._out(f"\r\n{base:<8} {ext:<3} {len(f):>10,} 12-20-26  3:00a\r\n        1 file(s)\r\n")
            return
        m = re.fullmatch(r"COPY (COM\d) (\S+)", up)
        if m and self.dosbox_x:
            self.mode = "devcopy"
            self.copy_target = m.group(2)
            self.dev_buf = bytearray()
            self._arm_devcopy()
            return
        m = re.fullmatch(r"COPY CON (\S+)", up)
        if m and self.dosbox_x:
            self.mode = "keyboard_copy"
            return
        if m:
            self.mode = "copycon"
            self.copy_target = m.group(1)
            self.copy_lines = []
            return
        m = re.fullmatch(r"DEL (\S+)", up)
        if m:
            self.fs.pop(m.group(1), None)
            return
        if up + ".COM" in self.fs:                     # run a .COM: the test x86 runs it on our stdin/stdout
            self.programs_run.append(up)
            self.mode = "program"
            self.prog_in = asyncio.Queue()
            image = bytes(self.fs[up + ".COM"])
            asyncio.ensure_future(self._run_program(image))
            return
        bat = up + ".BAT"
        if bat in self.fs:
            for line in self.fs[bat].decode().splitlines():
                line = line.strip().upper()
                if line == "CTTY CON":
                    self.mode = "console_gone"
                elif line.startswith("COMRADE") and self.mode == "console_gone":
                    self.loaded_with = line
                    self.mode = "agent"
                    await self._send(protocol.Op.HELLO, 0, protocol.pack_hello(
                        self.cols, self.rows, self.chunk_max, self.machine))
            return
        self._out("Bad command or file name\r\n")

    def _arm_devcopy(self):
        if self.dev_timer:
            self.dev_timer.cancel()
        self.dev_timer = asyncio.get_running_loop().call_later(self.copy_gap, self._end_devcopy)

    def _end_devcopy(self):
        self.fs[self.copy_target] = bytearray(self.dev_buf)
        self.mode = "command"
        self._out("        1 File(s) copied.\r\n\r\n")
        self._prompt()

    async def _run_program(self, image: bytes):
        async def getc():
            return await self.prog_in.get()

        def putc(c):
            self._writer.write(bytes([c]))
        try:
            await Cpu(image, self.fs).run(getc, putc)
        except Exception as exc:  # noqa: BLE001 — a crash in the loader shows as DOS output, like a hang would
            self._out(f"\r\n[program crashed: {exc}]\r\n")
        self.mode = "command"
        self._out("\r\n")
        self._prompt()
        await self._writer.drain()

    def _debug(self, text: str) -> bool:
        """Run one DEBUG command; False if DEBUG is now waiting for a register value."""
        t = text.strip().upper()
        if self.pending_reg:
            if t:
                self.reg[self.pending_reg] = int(t, 16)
            self.pending_reg = None
            return True
        if not t:
            return True
        try:
            if t[0] == "F":
                m = re.fullmatch(r"F ([0-9A-F]+) L([0-9A-F]+) ([0-9A-F]+)", t)
                a, n, v = (int(x, 16) for x in m.groups())
                self.mem[a:a + n] = bytes([v]) * n
            elif t[0] == "E":
                parts = t[1:].split()
                a = int(parts[0], 16)
                vals = bytes(int(x, 16) for x in parts[1:])
                if any(len(x) > 2 for x in parts[1:]):
                    raise ValueError
                self.mem[a:a + len(vals)] = vals
            elif t in ("RBX", "RCX"):
                r = t[1:]
                self.pending_reg = r
                self._out(f"{r} {self.reg[r]:04X}\r\n:")
                return False
            elif t.startswith("N "):
                self.debug_name = t[2:].strip()
            elif t == "W":
                if self.debug_name.endswith(".EXE"):
                    self._out("EXE and HEX files cannot be written\r\n")
                    return True
                n = (self.reg["BX"] << 16) | self.reg["CX"]
                self.fs[self.debug_name] = bytearray(self.mem[0x100:0x100 + n])
                self._out(f"Writing {n:05X} bytes\r\n")
            elif t == "Q":
                self.mode = "command"
            else:
                raise ValueError
        except (ValueError, AttributeError, IndexError):
            self._out("  ^ Error\r\n")
        return True
