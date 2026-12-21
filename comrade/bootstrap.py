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


DEBUG_PART = 0xF000        # bytes per file DEBUG writes (one segment from CS:100); bigger files go in parts


def debug_parts(data: bytes, name: str = "COMRADE.BIN") -> list[tuple[str, bytes]]:
    """`data` cut into pieces DEBUG can write: one file `name` if it fits a segment, else COMRADE.B1, .B2, ...
    (joined with COPY /B afterwards)."""
    if len(data) <= DEBUG_PART:
        return [(name, data)]
    stem = name.rsplit(".", 1)[0]
    return [(f"{stem}.B{i + 1}", data[o:o + DEBUG_PART]) for i, o in enumerate(range(0, len(data), DEBUG_PART))]


def debug_script(data: bytes, name: str = "COMRADE.BIN", base: int = 0x100, quit: bool = True) -> list[str]:
    """DEBUG commands that recreate `data` as file `name` (DEBUG writes CX bytes from CS:100).
    Memory is zero-filled first, so all-zero lines are skipped."""
    if base + len(data) > 0xFFF0:
        raise BootstrapError(f"{len(data)} bytes is too big for one DEBUG segment")
    lines = [f"F {base:X} L{len(data):X} 0"]
    for off in range(0, len(data), BYTES_PER_LINE):
        chunk = data[off:off + BYTES_PER_LINE]
        if any(chunk):
            lines.append(f"E {base + off:X} " + " ".join(f"{b:02X}" for b in chunk))
    lines += ["RBX", "0", "RCX", f"{len(data):X}", f"N {name}", "W"] + (["Q"] if quit else [])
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
    parts = debug_parts(exe, "COMRADE.BIN")
    script = []
    for i, (pname, pdata) in enumerate(parts):
        script += [(cmd, len(pdata)) for cmd in debug_script(pdata, pname, quit=i == len(parts) - 1)]
    total = len(script)
    say(f"typing COMRADE.EXE in with DEBUG ({len(exe)} bytes, {total} lines"
        + (f", in {len(parts)} parts" if len(parts) > 1 else "") + ")")
    for n, (cmd, plen) in enumerate(script, 1):
        if cmd == "Q":
            await con.line(cmd, PROMPT, 15.0)
        elif cmd in ("RBX", "RCX"):
            await con.line(cmd, re.compile(rb":$"), 10.0)
        elif cmd == "W":
            out = await con.line(cmd, DEBUG_PROMPT, 60.0)
            if not re.search(rf"Writing\s+0*{plen:X}\s+bytes".encode(), out.encode("latin-1"), re.I):
                raise BootstrapError(f"DEBUG didn't write the file: {out.strip()[:160]!r}")
        else:
            out = await con.line(cmd, DEBUG_PROMPT, 15.0)
            if "Error" in out or "^" in out:
                raise BootstrapError(f"DEBUG rejected {cmd[:30]!r}: {out.strip()[:120]!r}")
        if n % 100 == 0:
            say(f"{n}/{total} lines typed")
    await con.command("IF EXIST COMRADE.EXE DEL COMRADE.EXE")
    if len(parts) == 1:
        say("renaming to COMRADE.EXE")
        out = await con.command("REN COMRADE.BIN COMRADE.EXE")
        if re.search(r"(not found|error|denied)", out, re.I):
            raise BootstrapError(f"couldn't rename COMRADE.BIN: {out.strip()[:120]!r}")
    else:
        say("joining the parts into COMRADE.EXE")
        out = await con.command("COPY /B " + "+".join(p for p, _ in parts) + " COMRADE.EXE", 60.0)
        if not re.search(r"1\s+file", out, re.I):
            raise BootstrapError(f"couldn't join the parts: {out.strip()[:120]!r}")
        for p, _ in parts:
            await con.command(f"DEL {p}")
    return {"method": "debug", "lines_typed": total}


async def _dir_size(con, name: str):
    """The size DIR shows for `name`, or None if it can't be read."""
    out = await con.command(f"DIR {name}")
    base, _, ext = name.partition(".")
    m = re.search(rf"{base}\s+{ext}\s+([\d,.]+)\s", out, re.I)
    return int(re.sub(r"[,.]", "", m.group(1))) if m else None


async def _send_loader_with_copy_com(cm, con, lines, com: int, say):
    """COPY COMn CLOAD.COM reads the serial port itself, raw: it works on real MS-DOS, where COPY CON reads the
    keyboard. Nothing is echoed, so DIR checks the size, and a short file is sent again with gaps between the
    bytes (DOS reads the port through the BIOS, one byte at a time, with no buffer). False if this DOS can't."""
    body = "".join(t + "\r\n" for t in lines).encode("latin-1")
    # First at the line's own pace (DOS takes each byte as it arrives); if bytes go missing, again with gaps.
    for attempt, gap in enumerate((0, 0.004, 0.012, 0.03)):
        say(f"sending a {len(body)}-byte loader with COPY COM{com}" + (" (slower)" if attempt else ""))
        await con.command("IF EXIST CLOAD.COM DEL CLOAD.COM")
        typed = cm.console_pos
        await con.line(f"COPY COM{com} CLOAD.COM", None)
        try:                                       # reading the port, COPY says nothing; DOS saying anything = no
            await cm.console_wait(PROMPT, typed, 0.15)
            return False
        except TimeoutError:
            pass
        start = cm.console_pos
        if gap:
            for b in body:
                await cm.console_write(bytes([b]))
                await asyncio.sleep(gap)
        else:
            await cm.console_write(body)
        await cm.console_write(b"\x1a")
        try:
            await cm.console_wait(PROMPT, start, 15.0)
        except TimeoutError:
            text = cm.console_text(start)
            if re.search(r"abort|retry|fail", text, re.I):     # "Read fault error reading device COM1": give up
                await cm.console_write(b"F")
                await asyncio.sleep(0.5)
                await cm.console_write(b"A")
            await cm.console_write(b"\x1a\r")
            try:
                await cm.console_wait(PROMPT, start, 5.0)
            except TimeoutError:
                return False
            continue
        out = cm.console_text(start)
        if not re.search(r"1\s+file", out, re.I):
            if re.search(r"invalid|not found|bad command|cannot", out, re.I):
                return False
            continue
        size = await _dir_size(con, "CLOAD.COM")
        if size is None or size in (len(body), len(body) + 1):   # COPY may add a closing Ctrl-Z
            return True
        say(f"the loader arrived as {size} bytes, not {len(body)}: some were lost")
    return False


async def _install_with_copy_con(cm, con, exe: bytes, say, ack_timeout: float = 10.0, com: int = 1,
                                 baud: int = 2400, speed: int = 0, set_speed=None):
    """Type the printable loader in with COPY CON (only where COPY CON reads the serial console), then run it."""
    lines = printable.build("COMRADE.EXE", total=len(exe))
    await con.command("IF EXIST CLOAD.COM DEL CLOAD.COM")
    say(f"typing the {sum(map(len, lines))}-character loader in with COPY CON")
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
    return await _run_loader(cm, con, exe, say, ack_timeout, via="COPY CON", com=com, baud=baud, speed=speed,
                             set_speed=set_speed)


# Speeds the loader may switch to for the transfer, fastest first. If blocks keep failing at one, it steps down.
LADDER = (115200, 57600, 38400, 19200, 9600, 4800, 2400, 1200)


async def _run_loader(cm, con, exe: bytes, say, ack_timeout: float, via: str = "COPY COM", com: int = 1,
                      baud: int = 2400, speed: int = 0, set_speed=None):
    """Run CLOAD.COM and send it COMRADE.EXE.

    `baud` is the console's speed now (what DOS's MODE left, 2400 if it wasn't run). With `speed` above it and
    `set_speed` (an async function that moves our end of the line to a new speed), the transfer goes at `speed`:
    the loader switches the PC's port when we ask, and we follow. Blocks of printable.BLOCK bytes come back with
    their sum and length; a bad one is sent again, and two in a row (or none at all) step one speed down. If the
    line goes quiet after a change, the loader goes back to `baud`, and so do we. Returns the method and the
    speed the line was left at (DOS's console keeps it)."""
    loop = asyncio.get_running_loop()
    port = chr(64 + com)
    letters = lambda b_: chr(65 + (printable.divisor(b_) >> 4)) + chr(65 + (printable.divisor(b_) & 15))
    cur = baud

    await con._type_exact("CLOAD")
    start = cm.console_pos
    await cm.console_write(b"\r")
    end, got = await cm.console_wait(re.compile(rb"\x06|" + PROMPT_PATTERN), start, 20.0)
    if got != "\x06":
        raise BootstrapError(f"the loader didn't start: {cm.console_text(start).strip()[:120]!r}")
    # The loader says whether COMRADE.EXE is already there: "+" its byte sum and length, or "-". The same file
    # (a user typing CTTY COM1 again, say) isn't sent again.
    have = False
    try:
        # Reading a 70 KB file off a floppy takes a few seconds.
        _e, m = await cm.console_wait(re.compile(rb"\+[A-P]{12}|-"), end, 30.0)
        if m.startswith("+"):
            v = 0
            for c in m[1:]:
                v = (v << 4) | (ord(c) - 65)
            have = (v >> 32) == sum(exe) & 0xFFFF and (v & 0xFFFFFFFF) == len(exe)
    except TimeoutError:
        pass                                   # an older loader says nothing: send it

    async def sync(seconds: float) -> bool:
        """Z until the loader answers = (it listens for Z after every speed change)."""
        stop = loop.time() + seconds
        while loop.time() < stop:
            pos = cm.console_pos
            await cm.console_write(b"Z")
            try:
                await cm.console_wait(b"=", pos, 0.4)
                return True
            except TimeoutError:
                pass
        return False

    async def back_to_console_speed():
        """The line is lost: the loader goes back to the console's speed after ~5 s of quiet, and so do we."""
        nonlocal cur
        say(f"lost the line at {cur} baud; going back to {baud}")
        await asyncio.sleep(printable.TICKS_IDLE / 18.2 + 1.0)
        if cur != baud and set_speed:
            await set_speed(baud)
        cur = baud
        if not await sync(8.0):
            raise BootstrapError(f"lost the loader: it doesn't answer at {baud} baud any more")
        await cm.console_write(b"n")

    async def change(new: int) -> bool:
        """Ask the loader for `new` baud and follow it. False: it's back at the console's speed."""
        nonlocal cur
        pos = cm.console_pos
        await cm.console_write(("S" + port + letters(new)).encode())
        try:
            await cm.console_wait(b"=", pos, 5.0)
        except TimeoutError:
            await back_to_console_speed()
            return False
        if new != cur and set_speed:
            await set_speed(new)
        cur = new
        if await sync(4.0):
            return True
        say(f"no answer at {new} baud")
        if new != baud and set_speed:          # the loader goes back to the console's speed after ~3 s
            await set_speed(baud)
        cur = baud
        if not await sync(8.0):
            raise BootstrapError(f"lost the loader: it doesn't answer at {baud} baud any more")
        return False

    want = speed if (speed and set_speed) else baud
    if want not in LADDER and want != baud:
        raise BootstrapError(f"{want} baud isn't a speed the loader can use")
    ladder = [b_ for b_ in LADDER if baud < b_ <= want] + [baud]
    for s_ in ladder:
        if s_ != baud:
            say(f"switching to {s_} baud for the transfer")
        if await change(s_):
            break
        ladder = [x for x in ladder if x < s_] or [baud]
    if have:
        say("COMRADE.EXE is already on the PC, the same as this one: not sending it again")
        pos = cm.console_pos
        await cm.console_write(b"k")
        end, got = await cm.console_wait(re.compile(rb"[!?]"), pos, 20.0)
        await cm.console_wait(PROMPT, end, 20.0)
        if cur > baud:
            con.window = 1
        await con.command("DEL CLOAD.COM")
        return {"method": "loader", "loader_via": via, "speed": cur, "already_there": True,
                "loader_chars": sum(map(len, printable.build("COMRADE.EXE", total=len(exe))))}
    say(f"sending COMRADE.EXE ({len(exe)} bytes) at {cur} baud")

    pos_ = 0
    fails = 0
    while pos_ < len(exe):
        blk = exe[pos_:pos_ + printable.BLOCK]
        mark = cm.console_pos
        await cm.console_write((printable.encode(blk) + "#").encode("ascii"))
        good = False
        try:
            _e, m = await cm.console_wait(re.compile(rb"\+[A-P]{8}|\?"), mark, ack_timeout + len(blk) * 20 / cur)
            if m == "?":
                raise BootstrapError("DOS couldn't write COMRADE.EXE (disk full or write-protected? "
                                     "pick a writable directory)")
            v = [ord(c) - 65 for c in m[1:]]
            total = (v[0] << 12) | (v[1] << 8) | (v[2] << 4) | v[3]
            count = (v[4] << 12) | (v[5] << 8) | (v[6] << 4) | v[7]
            good = total == sum(blk) & 0xFFFF and count == len(blk)
        except TimeoutError:
            pass
        if good:
            mark = cm.console_pos
            await cm.console_write(b"y")
            pos_ += len(blk)
            fails = 0
            if pos_ % printable.FLUSH == 0:
                # The loader writes the file every FLUSH bytes and doesn't read the port meanwhile: wait for "w".
                _e, m = await cm.console_wait(re.compile(rb"[w?]"), mark, 60.0)
                if m == "?":
                    raise BootstrapError("DOS couldn't write COMRADE.EXE (disk full or write-protected? "
                                         "pick a writable directory)")
            if pos_ % (printable.BLOCK * 16) == 0:
                say(f"{pos_} of {len(exe)} bytes sent")
            continue
        await cm.console_write(b"n")
        fails += 1
        if fails < 2:
            continue
        fails = 0
        lower = [b_ for b_ in LADDER if b_ < cur and b_ >= baud]
        if not lower:
            raise BootstrapError(f"blocks keep failing even at {cur} baud: check the cable")
        say(f"blocks keep failing at {cur} baud; stepping down")
        for s_ in lower:
            # The request itself may have been lost on the bad line: then we're back at the console's speed, and
            # the same speed is asked for again from there before going lower.
            if await change(s_) or (cur == baud and s_ != baud and await change(s_)):
                break
    pos = cm.console_pos
    await cm.console_write(b".")
    end, got = await cm.console_wait(re.compile(rb"[!?]"), pos, 60.0)
    if got == "?":
        raise BootstrapError("DOS couldn't write COMRADE.EXE (disk full or write-protected? "
                             "pick a writable directory)")
    await cm.console_wait(PROMPT, end, 20.0)
    if cur > baud:
        con.window = 1                         # DOS reads the faster line through the BIOS: one key at a time
    await con.command("DEL CLOAD.COM")
    return {"method": "loader", "loader_via": via, "speed": cur,
            "loader_chars": sum(map(len, printable.build("COMRADE.EXE", total=len(exe))))}


async def bootstrap(cm, exe: bytes, com: int = 1, agent_args: str = "", directory: str = "",
                    window: int = 4, progress=None, connect_timeout: float = 30.0,
                    char_timeout: float = 3.0, method: str = "auto", ack_timeout: float = 10.0,
                    baud: int = 2400, speed: int = 0, set_speed=None) -> dict:
    """Install COMRADE.EXE through a CTTY console and start it. `cm` must be in console mode. `baud` is the
    console's speed now; with `speed` and `set_speed` the loader's transfer (and COMRADE after it) goes faster
    (see _run_loader)."""
    say = progress or (lambda msg: None)
    # A bridge that has only just connected may still be finding the prompt (its first probes are being echoed):
    # give it a few seconds before calling the line not a DOS prompt.
    for _ in range(40):
        if cm.console_mode or cm.connected.is_set():
            break
        await asyncio.sleep(0.25)
    if cm.connected.is_set():
        raise BootstrapError("COMRADE is already running on this machine: nothing to install")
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

    # 1. The printable loader through COPY COMn: about a minute and a half at 9600 baud, no DEBUG needed, and it
    #    reads the port itself (on real MS-DOS, CTTY moves only the standard handles: COPY CON reads the keyboard).
    # 2. DEBUG: reads the serial console on every DOS that has it; a few minutes at 9600.
    # 3. The loader through COPY CON: only where COPY CON reads the serial console (it checks first).
    how = None
    if method in ("auto", "loader"):
        if await _send_loader_with_copy_com(cm, con, printable.build("COMRADE.EXE", total=len(exe)), com, say):
            try:
                how = await _run_loader(cm, con, exe, say, ack_timeout, com=com, baud=baud, speed=speed,
                                        set_speed=set_speed)
            except BootstrapError as exc:
                if method == "loader":
                    raise
                say(f"the loader didn't work ({exc}); trying DEBUG")
        else:
            say(f"COPY COM{com} didn't work on this DOS; trying DEBUG")
    if how is None and method in ("auto", "debug"):
        try:
            how = await _install_with_debug(cm, con, exe, say)
        except NoDebug:
            if method == "debug":
                raise
            say("no DEBUG on this DOS; trying COPY CON")
    if how is None:
        how = await _install_with_copy_con(cm, con, exe, say, ack_timeout, com=com, baud=baud, speed=speed,
                                           set_speed=set_speed)
    d = ""                                             # we're in the target directory now

    # A batch file gives the console back to the keyboard and loads the agent on the same port. Written with ECHO:
    # COPY CON would read the PC's keyboard on real MS-DOS.
    # COMRADE runs at the speed the line was left at (it starts at 115200 without /B).
    args = agent_args.strip()
    if how.get("speed"):
        args = (re.sub(r"(?i)/B\s*\d+", "", args).strip() + f" /B {how['speed']}").strip()
    elif not re.search(r"(?i)/B\s*\d", args):
        args = f"{args} /B {baud}".strip()
    load = f"{d}COMRADE /COM{com}" + (f" {args}" if args else "")
    say("writing CGO.BAT")
    await con.command(f"ECHO CTTY CON>{d}CGO.BAT")
    await con.command(f"ECHO {load}>>{d}CGO.BAT")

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
