"""
bootstrap.py - install and start COMRADE.EXE on a DOS box that only has a plain console on its
serial port.

The user redirects the DOS console to the serial line (``MODE COM1:9600,N,8,1`` then ``CTTY COM1``).
From then on the bridge can type at the DOS prompt like a person and read back what DOS prints.
That is all this needs: no disk access, no network, so it works over nothing but a serial cable.

How it gets the binary across: it types a DEBUG script (DEBUG ships with MS-DOS 2-6.22, PC DOS,
Windows 9x and FreeDOS) that enters the EXE's bytes with ``E`` commands and writes them out with
``W``. Every character typed is checked against DOS's echo before the next is sent, so a byte lost
on the wire is noticed and its line retyped. DEBUG won't write a file named .EXE, so it writes
COMRADE.BIN and DOS renames it. Then a two-line batch file hands the console back to the keyboard
(``CTTY CON``) and loads ``COMRADE /COMn``, which announces itself with HELLO on the same line.
"""

from __future__ import annotations

import asyncio
import logging
import re

log = logging.getLogger("comrade.bootstrap")

PROMPT = re.compile(rb"[A-Za-z]:\\[^\r\n>]{0,64}>\s*$")   # COMMAND.COM prompt at the end of the text
DEBUG_PROMPT = re.compile(rb"\n-$")                          # DEBUG's "-" prompt at the end of the text
BYTES_PER_LINE = 24        # "E XXXX" + 24 x " HH" = 79 characters, well inside DOS's 127-char line


class BootstrapError(RuntimeError):
    pass


def debug_script(data: bytes, name: str = "COMRADE.BIN", base: int = 0x100) -> list[str]:
    """DEBUG commands that recreate `data` as file `name` (DEBUG writes CX bytes from CS:100).
    Memory is zero-filled first, so all-zero lines are skipped."""
    if base + len(data) > 0xFFF0:
        raise BootstrapError(f"{len(data)} bytes is too big for one DEBUG segment")
    lines = [f"F {base:X} L{len(data):X} 0"]
    for off in range(0, len(data), BYTES_PER_LINE):
        chunk = data[off:off + BYTES_PER_LINE]
        if any(chunk):
            lines.append(f"E {base + off:X} " + " ".join(f"{b:02X}" for b in chunk))
    lines += ["RBX", "0", "RCX", f"{len(data):X}", f"N {name}", "W", "Q"]
    return lines


class Console:
    """Types at the DOS console over a ConnectionManager in console mode, checking DOS's echo."""

    def __init__(self, cm, window: int = 4, char_timeout: float = 3.0, progress=None):
        self.cm = cm
        self.window = max(1, window)
        self.char_timeout = char_timeout
        self.progress = progress or (lambda msg: None)
        self.retyped = 0

    async def _type_exact(self, text: str):
        """Send text in small groups, waiting for each group's echo before the next."""
        pos = self.cm.console_pos
        i = 0
        while i < len(text):
            group = text[i:i + self.window]
            await self.cm.console_write(group.encode("latin-1"))
            for ch in group:
                o = ord(ch)
                # DOS echoes control characters as caret pairs (Ctrl-Z -> "^Z"); CR comes back as CR.
                echo = b"\r" if ch == "\r" else (b"^" + bytes([o + 64]) if o < 32 else ch.encode("latin-1"))
                pos, _ = await self.cm.console_wait(echo, pos, self.char_timeout)
            i += len(group)
        return pos

    async def line(self, text: str, expect, timeout: float = 20.0, tries: int = 3) -> str:
        """Type one line plus Enter, then wait for `expect` (a regex on the text after it).
        A lost character shows up as a missing echo: cancel the line with ESC and type it again
        (more slowly)."""
        for attempt in range(tries):
            start = self.cm.console_pos
            try:
                await self._type_exact(text)
                pos = await self._type_exact("\r")
            except TimeoutError:
                self.retyped += 1
                self.window = 1
                log.warning("echo lost while typing %r; cancelling the line and retrying", text[:40])
                await self.cm.console_write(b"\x1b\r")      # ESC: DOS drops the line; CR: fresh prompt
                try:
                    await self.cm.console_wait(re.compile(rb"(\n-|>)\s*$"), start, 5.0)
                except TimeoutError:
                    pass
                continue
            if expect is None:
                return ""
            _end, _m = await self.cm.console_wait(expect, pos, timeout)
            return self.cm.console_text(pos)
        raise BootstrapError(f"couldn't type {text[:40]!r} reliably over the serial console")

    async def command(self, text: str, timeout: float = 30.0) -> str:
        """Run a COMMAND.COM command and return what it printed."""
        return await self.line(text, PROMPT, timeout)


async def bootstrap(cm, exe: bytes, com: int = 1, agent_args: str = "", directory: str = "",
                    window: int = 4, progress=None, connect_timeout: float = 30.0,
                    char_timeout: float = 3.0) -> dict:
    """Install COMRADE.EXE through a CTTY console and start it. `cm` must be in console mode."""
    say = progress or (lambda msg: None)
    if not cm.console_mode:
        raise BootstrapError("no plain DOS prompt on this line: on the DOS machine run "
                             "MODE COM1:9600,N,8,1 then CTTY COM1 (use your COM port), then try again")
    con = Console(cm, window=window, char_timeout=char_timeout, progress=say)
    d = directory.rstrip("\\")
    if d:
        d += "\\"

    # A clean prompt: ESC cancels any half-typed line (e.g. bytes left in the UART), CR asks for a prompt.
    start = cm.console_pos
    await cm.console_write(b"\x1b\r")
    await cm.console_wait(PROMPT, start, 10.0)

    say("checking for DEBUG")
    out = await con.line("DEBUG", re.compile(rb"(\n-$)|([A-Za-z]:\\[^\r\n>]{0,64}>\s*$)"), 15.0)
    if not out.rstrip().endswith("-"):
        raise BootstrapError("this DOS has no DEBUG command (needed to type the EXE in). "
                             f"DOS said: {out.strip()[:120]!r}")

    script = debug_script(exe, f"{d}COMRADE.BIN")
    total = len(script)
    say(f"typing COMRADE.EXE in with DEBUG ({len(exe)} bytes, {total} lines)")
    for n, cmd in enumerate(script, 1):
        if cmd == "Q":
            await con.line(cmd, PROMPT, 15.0)
        elif cmd in ("RBX", "RCX"):
            await con.line(cmd, re.compile(rb":$"), 10.0)
        elif cmd == "W":
            out = await con.line(cmd, DEBUG_PROMPT, 60.0)
            if not re.search(rf"Writing\s+0*{len(exe):X}\s+bytes".encode(), out.encode("latin-1"), re.I):
                raise BootstrapError(f"DEBUG didn't write the file: {out.strip()[:160]!r}")
        else:
            out = await con.line(cmd, DEBUG_PROMPT, 15.0)
            if "Error" in out or "^" in out:
                raise BootstrapError(f"DEBUG rejected {cmd[:30]!r}: {out.strip()[:120]!r}")
        if n % 100 == 0:
            say(f"{n}/{total} lines typed")

    say("renaming to COMRADE.EXE")
    await con.command(f"IF EXIST {d}COMRADE.EXE DEL {d}COMRADE.EXE")
    out = await con.command(f"REN {d}COMRADE.BIN COMRADE.EXE")
    if re.search(r"(not found|error|denied)", out, re.I):
        raise BootstrapError(f"couldn't rename COMRADE.BIN: {out.strip()[:120]!r}")

    # A batch file gives the console back to the keyboard and loads the agent on the same port.
    load = f"{d}COMRADE /COM{com}" + (f" {agent_args.strip()}" if agent_args.strip() else "")
    say("writing CGO.BAT")
    await con.line(f"COPY CON {d}CGO.BAT", None)
    await con.line("CTTY CON", None)
    await con.line(load, None)
    await con.line("\x1a", PROMPT, 15.0)                 # Ctrl-Z ends COPY CON

    say(f"starting it: {load}")
    await con._type_exact(f"{d}CGO")
    cm.leave_console_mode()
    await cm.console_write(b"\r")
    try:
        await asyncio.wait_for(cm.connected.wait(), connect_timeout)
    except asyncio.TimeoutError:
        raise BootstrapError("COMRADE was started but didn't answer on the serial line; check the "
                             "DOS screen (wrong COM port, or another driver on that port?)") from None
    return {"installed": f"{d or ''}COMRADE.EXE", "started_with": load, "lines_typed": total,
            "lines_retyped": con.retyped, "hello": cm.hello}
