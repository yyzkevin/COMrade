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

from . import printable
from .connection import PROMPT_PATTERN, PROMPT_RE

log = logging.getLogger("comrade.bootstrap")

PROMPT = PROMPT_RE                                         # COMMAND.COM prompt at the end of the text
DEBUG_PROMPT = re.compile(rb"\n-$")                          # DEBUG's "-" prompt at the end of the text
BYTES_PER_LINE = 24        # "E XXXX" + 24 x " HH" = 79 characters, well inside DOS's 127-char line


class BootstrapError(RuntimeError):
    pass


class NoDebug(BootstrapError):
    """This DOS has no DEBUG command (nothing was typed into it, the prompt is back)."""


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

    async def line(self, text: str, expect, timeout: float = 20.0, tries: int = 3, copycon: bool = False) -> str:
        """Type one line plus Enter, then wait for `expect` (a regex on the text after it).
        A lost character shows up as a missing echo: cancel the line with ESC and type it again
        (more slowly). Inside COPY CON (`copycon`) ESC alone: a CR after it would add an empty line
        to the file."""
        for attempt in range(tries):
            start = self.cm.console_pos
            try:
                await self._type_exact(text)
                pos = await self._type_exact("\r")
            except TimeoutError:
                self.retyped += 1
                self.window = 1
                log.warning("echo lost while typing %r; cancelling the line and retrying", text[:40])
                if copycon:
                    # ESC: DOS drops the line and echoes "\" and a line break; COPY CON keeps reading.
                    await asyncio.sleep(0.3)                     # let the line's last echoes arrive first
                    mark = self.cm.console_pos
                    await self.cm.console_write(b"\x1b")
                    try:
                        await self.cm.console_wait(re.compile(rb"\\\r?\n"), mark, 5.0)
                    except TimeoutError:
                        pass
                    continue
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


async def _install_with_debug(cm, con, exe: bytes, say):
    say("checking for DEBUG")
    out = await con.line("DEBUG", re.compile(rb"(\n-$)|(" + PROMPT_PATTERN + rb")"), 15.0)
    if not out.rstrip().endswith("-"):
        raise NoDebug("this DOS has no DEBUG command. "
                             f"DOS said: {out.strip()[:120]!r}")
    script = debug_script(exe, "COMRADE.BIN")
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
    await con.command("IF EXIST COMRADE.EXE DEL COMRADE.EXE")
    out = await con.command("REN COMRADE.BIN COMRADE.EXE")
    if re.search(r"(not found|error|denied)", out, re.I):
        raise BootstrapError(f"couldn't rename COMRADE.BIN: {out.strip()[:120]!r}")
    return {"method": "debug", "lines_typed": total}


async def _install_with_loader(cm, con, exe: bytes, say, ack_timeout: float = 10.0):
    """Type the printable loader in with COPY CON, run it, and stream the EXE to it as letters,
    one ack per 8 bytes so the sender never gets ahead of DOS."""
    if len(exe) > printable.MAX_PAYLOAD:
        raise BootstrapError(f"{len(exe)} bytes is too big for the loader")
    lines = printable.build("COMRADE.EXE")
    say(f"typing a {sum(map(len, lines))}-character loader in with COPY CON")
    await con.line("COPY CON CLOAD.COM", None)
    # On real MS-DOS, CTTY moves the standard handles only: COPY CON still reads the PC's own keyboard, so nothing
    # typed here is echoed. Say so at once instead of retrying.
    # ESC is the probe: an empty line cancelled, so nothing goes into the file; DOS echoes "\" and a line break.
    await asyncio.sleep(0.3)
    mark = cm.console_pos
    await cm.console_write(b"\x1b")
    try:
        await cm.console_wait(re.compile(rb"\\\r?\n"), mark, 4.0)
    except TimeoutError:
        raise BootstrapError("COPY CON on this DOS reads the PC's own keyboard, not the serial console, so the "
                             "loader can't be typed in. On the PC press Ctrl-Z then Enter to end COPY CON. This "
                             "DOS needs DEBUG, or COMRADE.EXE copied over another way (a floppy, say).") from None
    for text in lines:
        await con.line(text, None, copycon=True)
    out = await con.line("\x1a", PROMPT, 15.0, copycon=True)
    if not re.search(r"1\s+file", out, re.I):
        raise BootstrapError(f"COPY CON didn't save the loader: {out.strip()[:120]!r}")

    data = printable.encode(exe)
    for attempt in range(2):
        await con._type_exact("CLOAD")
        start = cm.console_pos
        await cm.console_write(b"\r")
        end, got = await cm.console_wait(re.compile(rb"\x06|" + PROMPT_PATTERN), start, 20.0)
        if got != "\x06":
            raise BootstrapError(f"the loader didn't start: {cm.console_text(start).strip()[:120]!r}")
        say(f"sending COMRADE.EXE ({len(exe)} bytes)")
        try:
            for i in range(0, len(data), 16):
                chunk = data[i:i + 16]
                pos = cm.console_pos
                await cm.console_write(chunk.encode("ascii"))
                if len(chunk) == 16:
                    await cm.console_wait(b"+", pos, ack_timeout)
                if i and i % (16 * 512) == 0:
                    say(f"{i // 2} of {len(exe)} bytes sent")
        except TimeoutError:
            # A lost character: stage 2 is waiting for one more. End it, and try once more.
            say("a character was lost on the line; sending again")
            pos = cm.console_pos
            await cm.console_write(b"A.")
            try:
                await cm.console_wait(PROMPT, pos, 20.0)
            except TimeoutError:
                pass
            if attempt:
                raise BootstrapError("characters keep getting lost on the serial line; try a lower "
                                     "speed (MODE COM1:2400,N,8,1)") from None
            continue
        pos = cm.console_pos
        await cm.console_write(b".")
        end, got = await cm.console_wait(re.compile(rb"[!?]"), pos, 60.0)
        if got == "?":
            raise BootstrapError("DOS couldn't write COMRADE.EXE (disk full or write-protected? "
                                 "pick a writable directory)")
        await cm.console_wait(PROMPT, end, 20.0)
        await con.command("DEL CLOAD.COM")
        return {"method": "loader", "loader_chars": sum(map(len, lines))}


async def bootstrap(cm, exe: bytes, com: int = 1, agent_args: str = "", directory: str = "",
                    window: int = 4, progress=None, connect_timeout: float = 30.0,
                    char_timeout: float = 3.0, method: str = "auto", ack_timeout: float = 10.0) -> dict:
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
    # An earlier attempt cut off midway can leave DOS inside COPY CON (Ctrl-Z ends it) or DEBUG (Q quits it).
    for nudge in (b"\x1b\r", b"\x1b\x1a\r", b"\x1bQ\r"):
        start = cm.console_pos
        await cm.console_write(nudge)
        try:
            await cm.console_wait(PROMPT, start, 5.0)
            break
        except TimeoutError:
            pass
    else:
        raise BootstrapError("no DOS prompt came back on the serial console: on the DOS machine check it's at a "
                             "prompt after CTTY COMn")

    if d:
        drive, rest = (d[:2], d[2:]) if d[1:2] == ":" else ("", d)
        if drive:
            await con.command(drive)
        if rest.strip("\\"):
            out = await con.command(f"CD {rest.rstrip(chr(92)) or chr(92)}")
            if re.search(r"invalid|not found", out, re.I):
                raise BootstrapError(f"can't change to {directory!r}: {out.strip()[:120]!r}")

    # DEBUG first: it reads the serial console on every DOS. The COPY CON loader is for a DOS without DEBUG, and
    # works only where COPY CON reads the serial console too (not real MS-DOS, where it reads the keyboard).
    how = None
    if method in ("auto", "debug"):
        try:
            how = await _install_with_debug(cm, con, exe, say)
        except NoDebug:
            if method == "debug":
                raise
            say("no DEBUG on this DOS; trying the COPY CON loader")
    if how is None:
        how = await _install_with_loader(cm, con, exe, say, ack_timeout)
    d = ""                                             # we're in the target directory now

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
    where = (directory.rstrip("\\") + "\\") if directory else ""
    return {"installed": f"{where}COMRADE.EXE", "started_with": load, **how,
            "lines_retyped": con.retyped, "hello": cm.hello}
