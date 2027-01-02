"""
connection.py - serial transport to the DOS resident agent.

The DOS agent is a TSR; we open a byte stream to it (a real serial port via
pyserial; a TCP socket to QEMU's COM-port bridge, a serial terminal server, or
the agent's own TCP stack in /listen mode; or, with the agent in /connect mode,
a TCP connection it makes to us -- see Listener) and speak the framed protocol.  Requests
are correlated to replies by reqId.  Unsolicited frames (reqId 0: HELLO) go to
an event cache.  A PING elicits a HELLO from the agent, which we use to probe.

Dead links are noticed even when they drop silently (a Wi-Fi serial card that
loses power never closes its socket): TCP links get keepalive, and a request
that times out triggers a quick PING -- which the agent answers from its ISR
whatever DOS is doing -- so if that goes unanswered too the link is torn down
and the usual reconnect loop takes over.

All logging goes to stderr -- stdout is the MCP JSON-RPC channel.
"""

from __future__ import annotations

import asyncio
import os
import time
import logging
import re
import socket

from . import protocol
from .protocol import Op, Status, DosError

log = logging.getLogger("comrade.connection")


class Listener:
    """Accept the agent's own connection (COMRADE /connect HOST:PORT).

    open_stream() is the ConnectionManager's opener: the first call starts
    listening, every call returns the newest connection.  A newer connection
    replaces the current one -- the agent only dials again once it has given
    the old link up (or rebooted), so that is the live one -- by closing the
    current stream, which makes the manager reconnect and pick it up.
    """

    def __init__(self, host: str = "0.0.0.0", port: int = 2001):
        self.host, self.port = host, port
        self._server = None
        self._queue: asyncio.Queue = asyncio.Queue()
        self._current = None

    async def start(self):
        if self._server is None:
            self._server = await asyncio.start_server(self._on_conn, self.host, self.port)
            self.port = self._server.sockets[0].getsockname()[1]
            log.info("listening for the DOS agent on %s:%d", self.host, self.port)
        return self

    async def _on_conn(self, reader, writer):
        log.info("DOS agent connected from %s", writer.get_extra_info("peername"))
        await self._queue.put((reader, writer))
        cur, self._current = self._current, None
        if cur is not None:                       # the agent gave that one up
            cur.close()

    async def open_stream(self):
        await self.start()
        reader, writer = await self._queue.get()
        while not self._queue.empty():            # several waiting: newest wins
            writer.close()
            reader, writer = self._queue.get_nowait()
        self._current = writer
        return reader, writer

    async def close(self):
        if self._current is not None:
            self._current.close()
        while not self._queue.empty():
            self._queue.get_nowait()[1].close()
        if self._server is not None:
            self._server.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), 1.0)
            except Exception:  # noqa: BLE001
                pass
            self._server = None


# TCP keepalive: start probing after 10 s idle, every 5 s, give up after 3 misses
# (so a silently dead peer is noticed in ~25 s instead of the OS default ~2 h).
KEEPALIVE_IDLE, KEEPALIVE_INTVL, KEEPALIVE_CNT = 10, 5, 3


def _tune_socket(writer: asyncio.StreamWriter):
    """Enable keepalive + no-delay on a TCP stream (no-op for a serial port)."""
    sock = writer.get_extra_info("socket")
    if sock is None or sock.family not in (socket.AF_INET, socket.AF_INET6):
        return
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        idle = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE", None)
        if idle is not None:                         # Linux/Windows / macOS spelling
            sock.setsockopt(socket.IPPROTO_TCP, idle, KEEPALIVE_IDLE)
        if hasattr(socket, "TCP_KEEPINTVL"):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, KEEPALIVE_INTVL)
        if hasattr(socket, "TCP_KEEPCNT"):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, KEEPALIVE_CNT)
    except OSError as exc:                           # best effort: never block the link
        log.debug("could not tune TCP socket: %s", exc)


# A bare DOS prompt on the line ("C:\\>", "A:\\DOS>") means the box's console has been redirected
# to the serial port with CTTY instead of COMRADE running there.
# A COMMAND.COM prompt at the end of the text: "C:\>" / "A:\GAMES>" ($P$G, the MS-DOS 6 default), or a bare
# "A>" at the start of a line (the default before DOS 6, when PROMPT isn't set).
PROMPT_PATTERN = rb"(?:[A-Za-z]:\\[^\r\n>]{0,64}|(?:^|(?<=[\r\n]))[A-Za-z])>\s*$"
PROMPT_RE = re.compile(PROMPT_PATTERN)
CONSOLE_BUF_MAX = 16384          # raw bytes kept for console mode (bootstrap reads its echoes from here)


EVENTS_KEPT = 64
STOP_HOLD_S = 600.0             # a Windows NT stop is held this long for whoever is looking (ConnectionManager._keep_stop)
STOP_KEEP_EVERY_S = 5.0


# Health: whether the agent answers on this link and how fast, kept from the requests the tools make and, when the
# link has been quiet for HEALTH_IDLE seconds with nothing in flight, from one PING of our own (answered from
# interrupt level: nothing is typed, nothing wakes). A miss is asked again after HEALTH_RETRY; two in a row and
# the link is taken for dead and dropped, so the reconnect loop takes over (it is what asks a link that doesn't
# answer, every 15 s at most, and never types into a DOS prompt).
HEALTH_IDLE = 15.0
HEALTH_WAIT = 3.0
HEALTH_RETRY = 5.0
HEALTH_MISSES = 2
HEALTH_PING_FRESH = 30.0     # a PING's round trip is the figure shown while it is this recent


class ConnectionManager:
    def __init__(self, op_timeout: float = 8.0, chunk_max: int = protocol.DEFAULT_CHUNK_MAX,
                 liveness_timeout: float = 4.0):
        self.op_timeout = op_timeout
        self.liveness_timeout = liveness_timeout   # PING deadline after a request times out
        self.chunk_max = chunk_max
        self.read_max = None            # FILE_READ / FILE_WRITE sizes, when the machine names them (HELLO)
        self.write_max = None
        self.file_keep = False          # it keeps a file open between chunks when asked
        # Streams (STREAM): what the machine offers on this link, and how the last transfer went.
        self.stream_read = self.stream_write = False
        self.stream_frame = 0
        self.stream_window = 1
        self.transfer_default = os.environ.get("COMRADE_TRANSFER", "auto")   # auto | stream | chunk
        self.last_transfer: dict | None = None
        self._streams: dict[int, asyncio.Queue] = {}   # request number -> what came under it
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task | None = None
        self._framer = protocol.SerialFramer()
        self._tx_crc = None        # box's wire format: None=unknown, True=CRC-16, False=additive
        self._pending: dict[int, asyncio.Future] = {}
        self._next_req = 1
        self.connected = asyncio.Event()
        self.hello: dict | None = None
        self._open_stream = None
        self._closing = False
        self._reconnect_task: asyncio.Task | None = None
        self._liveness_task: asyncio.Task | None = None
        self.drops = 0             # links torn down because the agent went silent
        # Console mode: the line carries a plain DOS console (CTTY COMx), not COMRADE. While it does,
        # we stop sending PING probes (they'd be typed at the DOS prompt) and keep the raw text instead.
        self.console_mode = False
        self.console_prompt: str | None = None
        self.hellos = 0                  # unsolicited HELLOs seen: an agent that (re)started (COMRADE /R, say)
        self._raw = bytearray()          # recent non-frame bytes from the line (while not connected)
        self._raw_base = 0               # stream offset of _raw[0]
        self._raw_event = asyncio.Event()
        self._poked = False              # sent one ESC+CR to make a silent console show its prompt
        # What the machine said unasked (reqId 0), other than HELLO: (op, payload), oldest first. Only the
        # last EVENTS_KEPT are kept, so that nobody reading them costs nothing.
        self.events: asyncio.Queue = asyncio.Queue()
        self.nt_stop: dict | None = None        # Windows NT's last stop (a blue screen), as its kernel driver told it
        self._stop_keeper: asyncio.Task | None = None
        self.stop_hold_s = STOP_HOLD_S          # how long a stop is held for whoever is looking
        # Health (see HEALTH_IDLE above)
        self.health_idle, self.health_wait, self.health_retry = HEALTH_IDLE, HEALTH_WAIT, HEALTH_RETRY
        self._health_task: asyncio.Task | None = None
        self._last_io = time.monotonic()   # the last request sent or frame heard
        self._ever = False                 # it has answered on this link at some time
        self._heard_at = 0.0               # when it last did (time.time())
        self._ms: float | None = None      # the last request's round trip
        self._ping_ms: float | None = None  # the last PING's, and when
        self._ping_at = 0.0
        self._misses = 0                   # our own PINGs unanswered in a row
        self._state_since = time.time()
        self._state_was = "none"
        self.health_pings = 0              # PINGs sent because the link was idle

    # ------------------------------------------------------------- lifecycle

    async def start(self, open_stream):
        """Bring the link up. open_stream() -> (StreamReader, StreamWriter).

        TOLERANT: if the box/relay isn't reachable yet, this does NOT raise -- it
        logs and keeps retrying in the background, so the MCP server still starts
        and `status` reports the (dis)connected state.  The link also
        auto-reconnects if it later drops.
        """
        self._open_stream = open_stream
        self._closing = False
        if self.health_idle and (self._health_task is None or self._health_task.done()):
            self._health_task = asyncio.create_task(self._health_loop())
        if not await self._connect_attempt():
            self._schedule_reconnect()

    async def _connect_attempt(self) -> bool:
        """Ensure the stream is open, then (re)probe. Returns True iff a HELLO
        came back (fully connected). Opens a fresh stream only when none is live,
        so it re-probes harmlessly when the socket is up but the box is silent
        (e.g. ser2net accepts the TCP connection before the 486 is powered)."""
        if self._reader_task is None or self._reader_task.done():
            try:
                self._reader, self._writer = await asyncio.wait_for(
                    self._open_stream(), timeout=10.0)
            except Exception as exc:  # noqa: BLE001 — unreachable box must not kill us
                log.warning("DOS link not up yet (%s)", exc)
                return False
            _tune_socket(self._writer)
            self._framer = protocol.SerialFramer()   # fresh framer for the new stream
            self._tx_crc = None                      # re-detect the box's format on this link
            self._reader_task = asyncio.create_task(self._reader_loop())
            log.info("serial stream open; probing the DOS agent")
        if self.console_mode:
            return False                             # a DOS prompt is on the line: don't type PINGs into it
        try:
            await self.probe(timeout=max(self.op_timeout, 6.0))
        except Exception as exc:  # noqa: BLE001
            log.warning("probe failed (%s); will keep trying", exc)
        return self.connected.is_set()

    def _schedule_reconnect(self):
        if self._closing or self._open_stream is None:
            return
        if self._reconnect_task is None or self._reconnect_task.done():
            self._reconnect_task = asyncio.create_task(self._reconnect_loop())

    async def _reconnect_loop(self):
        delay = 1.0
        while not self._closing and not self.connected.is_set():
            await asyncio.sleep(delay)
            delay = min(delay * 2, 15.0)
            if self._closing or self.connected.is_set():
                return
            if await self._connect_attempt():
                return

    def can_set_speed(self) -> bool:
        """True if this link's speed can be changed from here (a serial port, or an RFC 2217 server)."""
        w = self._writer
        return w is not None and (hasattr(w, "set_baud")
                                  or getattr(getattr(w, "transport", None), "serial", None) is not None)

    async def set_speed(self, baud: int) -> bool:
        """Move our end of the line to `baud`. False if this link can't."""
        w = self._writer
        if w is None:
            return False
        if hasattr(w, "set_baud"):
            await w.set_baud(baud)
            return True
        ser = getattr(getattr(w, "transport", None), "serial", None)
        if ser is not None:
            ser.baudrate = baud
            return True
        return False

    async def stop(self):
        self._closing = True
        for task in (self._health_task, self._liveness_task, self._reconnect_task, self._reader_task, self._stop_keeper):
            if task:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):  # cleanup: swallow either
                    pass
        writer, self._writer, self._reader = self._writer, None, None
        if writer:
            # Drop the writer first so any request still in flight fails at once
            # ("serial stream not open") instead of waiting out op_timeout, then
            # wait for the port to really close: whoever takes the link next
            # opens it exclusive (TIOCEXCL) and would otherwise hit EBUSY.
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=2.0)
            except Exception:  # noqa: BLE001 — cleanup: a slow or failed close is not fatal
                pass

    def _check_alive(self):
        """A request timed out: confirm the agent is still there (once at a time).
        Only while connected -- before that, the reconnect loop is already probing."""
        if self._closing or not self.connected.is_set():
            return
        if self._liveness_task is None or self._liveness_task.done():
            self._liveness_task = asyncio.create_task(self._liveness_check())

    async def _liveness_check(self):
        """PING the agent; if it doesn't answer, the link is dead even though the
        stream may look open (half-open TCP, unplugged card): drop it so the
        reconnect loop opens a fresh one.  A slow op (e.g. a file op deferred
        until DOS is idle) times out harmlessly: the ISR still answers the PING."""
        try:
            await self.request(Op.PING, b"", self.liveness_timeout, _liveness=True)
            return
        except Exception as exc:  # noqa: BLE001 — timeout or a closed stream
            if self._closing or not self.connected.is_set():
                return
            log.warning("DOS agent not answering (%s); dropping the link to reconnect", exc)
        self.drops += 1
        self._drop_link()

    def _drop_link(self):
        """Close the stream; the reader loop's cleanup then schedules a reconnect."""
        writer, self._writer = self._writer, None
        if writer is not None:
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass
        if self._reader_task is not None and not self._reader_task.done():
            self._reader_task.cancel()

    async def _reader_loop(self):
        try:
            while True:
                data = await self._reader.read(4096)
                if not data:
                    break
                if not self.connected.is_set():
                    self._note_raw(data)
                self._framer.feed(data)
                try:
                    frames = self._framer.frames()
                except Exception:  # noqa: BLE001 — a parse bug must not kill the reader
                    log.exception("frame parse error; dropping buffered input")
                    self._framer.buf.clear()
                    frames = []
                if self._framer.peer_crc is not None:    # mirror the box's wire format
                    self._tx_crc = self._framer.peer_crc
                if frames:
                    self._heard()
                for op, req_id, payload in frames:
                    log.debug("rx frame op=%#x reqId=%d len=%d", op, req_id, len(payload))
                    if req_id == 0:
                        self._handle_event(op, payload)
                        continue
                    sq = self._streams.get(req_id)
                    if sq is not None:                       # a piece of a stream, or its end
                        sq.put_nowait((op, payload))
                        continue
                    fut = self._pending.pop(req_id, None)
                    if fut is None or fut.done():
                        continue
                    if op == Op.ERROR:
                        code, msg = protocol.unpack_error(payload)
                        fut.set_exception(DosError(code, msg))
                    else:
                        fut.set_result((op, payload))
        except (asyncio.CancelledError, ConnectionError, OSError):
            pass
        finally:
            self.connected.clear()
            self.hello = None
            self.console_mode = False        # a fresh stream is re-examined from scratch
            self._poked = False
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(ConnectionError("serial stream closed"))
            self._pending.clear()
            for sq in self._streams.values():
                sq.put_nowait((None, b""))    # (None: the link went)
            self._schedule_reconnect()        # the link dropped -> try to bring it back

    # ------------------------------------------------------------- console mode

    def _note_raw(self, data: bytes):
        """Keep bytes seen while COMRADE isn't connected, and spot a bare DOS prompt."""
        self._raw += data
        if len(self._raw) > CONSOLE_BUF_MAX:
            cut = len(self._raw) - CONSOLE_BUF_MAX
            del self._raw[:cut]
            self._raw_base += cut
        self._raw_event.set()
        if not self.console_mode:
            tail = bytes(self._raw[-200:])
            m = PROMPT_RE.search(tail)
            if m:
                self.console_mode = True
                self.console_prompt = m.group(0).decode("latin-1").strip()
                log.info("plain DOS console on the line (prompt %r): CTTY mode, not probing",
                         self.console_prompt)
                for fut in self._pending.values():       # an outstanding PING won't be answered
                    if not fut.done():
                        fut.set_exception(ConnectionError("a plain DOS console is on the line"))
            elif not self._poked and sum(32 <= b < 127 for b in tail[-64:]) >= 3:
                # (counted over what's come lately: a real PC echoes a byte or two at a time)
                # Text but no prompt yet (e.g. DOS echoing our probe): ESC cancels the line and CR
                # asks for a fresh prompt. Harmless to COMRADE, which ignores bytes outside frames.
                self._poked = True
                if self._writer is not None:
                    self._writer.write(b"\x1b\r")

    @property
    def console_pos(self) -> int:
        """Stream offset just past the last raw byte received."""
        return self._raw_base + len(self._raw)

    def console_text(self, since: int = 0) -> str:
        start = max(0, since - self._raw_base)
        return bytes(self._raw[start:]).decode("latin-1")

    async def console_write(self, data: bytes):
        if self._writer is None:
            raise ConnectionError("serial stream not open")
        self._writer.write(data)
        await self._writer.drain()

    async def console_wait(self, pattern, since: int, timeout: float) -> tuple[int, str]:
        """Wait until raw text after stream offset `since` matches `pattern` (bytes regex or
        literal bytes). Returns (offset just past the match, matched text)."""
        rx = re.compile(re.escape(pattern)) if isinstance(pattern, bytes) else pattern
        loop = asyncio.get_event_loop()
        deadline = loop.time() + timeout
        while True:
            start = max(0, since - self._raw_base)
            m = rx.search(bytes(self._raw), start)
            if m:
                return self._raw_base + m.end(), m.group(0).decode("latin-1")
            left = deadline - loop.time()
            if left <= 0:
                tail = self.console_text(since)[-120:]
                raise TimeoutError(f"no {pattern!r} from the DOS console (last: {tail!r})")
            self._raw_event.clear()
            try:
                await asyncio.wait_for(self._raw_event.wait(), left)
            except asyncio.TimeoutError:
                pass

    def leave_console_mode(self):
        """COMRADE is about to load: go back to probing for its HELLO."""
        self.console_mode = False
        self._poked = True
        self._schedule_reconnect()

    def _handle_event(self, op: int, payload: bytes):
        if op == Op.HELLO:
            self.hellos += 1                      # an agent announcing itself: (re)started on this line
            self.hello = protocol.unpack_hello(payload)
            self._note_hello()
            self.console_mode = False
            self.connected.set()
            log.info("HELLO: %s", self.hello)
            return
        if op == Op.WIN_EVENT and payload[:1] == b"\x03":      # Windows NT stopped (a blue screen): kept, for status
            ev = protocol.unpack_win_event(payload)
            if ev.get("kind") == "stop":
                ev["at"] = time.time()
                self.nt_stop = ev
                log.warning("the machine stopped: %s", ev.get("text"))
                # The driver holds Windows in the stop only while a host goes on asking (3 s for the first
                # word, then its stop_wait after each).  Whoever uses this bridge needs longer than that to
                # look: keep asking for them.
                if self._stop_keeper is None or self._stop_keeper.done():
                    self._stop_keeper = asyncio.create_task(self._keep_stop())
        while self.events.qsize() >= EVENTS_KEPT:
            self.events.get_nowait()
        self.events.put_nowait((op, payload))

    async def _keep_stop(self):
        """Hold Windows NT in its stop (a blue screen) by asking its kernel driver how it stands every few
        seconds, for stop_hold_s at most; ends when the driver no longer answers from inside a stop (it was
        told to let Windows go on, or to restart)."""
        t0, missed = time.monotonic(), 0
        while not self._closing and time.monotonic() - t0 < self.stop_hold_s and missed < 3:
            try:
                _op, p = await self.request(Op.NT_HOLD, b"\x00", timeout=2.0, _liveness=True)
                if len(p) < 3 or not p[2]:
                    return                                  # not stopped any more: a new Windows answers
                missed = 0
            except (TimeoutError, asyncio.TimeoutError, DosError, ConnectionError, OSError):
                missed += 1
            await asyncio.sleep(STOP_KEEP_EVERY_S)

    async def next_event(self, timeout: float | None = None):
        """The next thing the machine said unasked: (op, payload). TimeoutError if nothing comes in time."""
        try:
            return await asyncio.wait_for(self.events.get(), timeout)
        except asyncio.TimeoutError:
            raise TimeoutError("no event from the machine") from None

    def drop_events(self) -> int:
        """Forget the events not read yet (before waiting for a new one). Returns how many there were."""
        n = 0
        while not self.events.empty():
            self.events.get_nowait()
            n += 1
        return n

    # ------------------------------------------------------------- health

    def _heard(self, ms: float | None = None, ping: bool = False):
        """The agent said something on this link (an answer, with its round trip, or anything unasked)."""
        self._last_io = time.monotonic()
        self._heard_at = time.time()
        self._ever = True
        self._misses = 0
        if ms is not None:
            self._ms = ms
            if ping:
                self._ping_ms, self._ping_at = ms, self._heard_at

    def _health_state(self) -> str:
        if self.console_mode:
            return "console"                       # a DOS prompt has the line
        if self.connected.is_set():
            return "ok" if self._misses < HEALTH_MISSES else "lost"
        return "lost" if self._ever else "none"    # it answered before / it never has

    def health(self) -> dict:
        """{state: ok | lost | none | console, ms, at, since, misses}: ms is the last round trip (a PING's while
        one is recent, since a file request's says more about DOS than about the link), at when it last answered
        and since when the state began (both time.time(); at is None if it never answered)."""
        state = self._health_state()
        if state != self._state_was:
            self._state_was, self._state_since = state, time.time()
        ms = self._ping_ms if (self._ping_ms is not None and time.time() - self._ping_at <= HEALTH_PING_FRESH) else self._ms
        return {"state": state, "ms": None if ms is None else round(ms, 1),
                "at": round(self._heard_at, 1) if self._ever else None,
                "since": round(self._state_since, 1), "misses": self._misses}

    async def _health_loop(self):
        """Ask the agent when nobody else has for a while. Only on a link that is up and answering COMRADE's
        protocol, with no request in flight: never into a DOS prompt, never beside a tool's work."""
        try:
            while not self._closing:
                await asyncio.sleep(min(1.0, max(0.05, self.health_idle / 5)))
                if (self._closing or not self.connected.is_set() or self.console_mode
                        or self._writer is None or self._pending or self._streams):
                    continue
                wait = self.health_retry if self._misses else self.health_idle
                if time.monotonic() - self._last_io < wait:
                    continue
                self.health_pings += 1
                try:
                    await self.request(Op.PING, b"", self.health_wait, _liveness=True)
                except TimeoutError as exc:
                    if self._closing or not self.connected.is_set():
                        continue
                    self._misses += 1
                    self._last_io = time.monotonic()
                    if self._misses >= HEALTH_MISSES:
                        log.warning("DOS agent not answering on an idle link (%s); dropping it to reconnect", exc)
                        self.health()                      # (the state is noted as lost from now)
                        self.drops += 1
                        self._drop_link()
                except (ConnectionError, OSError, DosError):
                    continue                               # the link went, or a console took the line
        except asyncio.CancelledError:
            pass

    # ------------------------------------------------------------- request core

    def _alloc_req(self) -> int:
        for _ in range(0x10000):
            rid = self._next_req
            self._next_req = 1 if self._next_req >= 0xFFFF else self._next_req + 1
            if rid not in self._pending:
                return rid
        raise RuntimeError("no free request ids")

    def _wire(self, op: int, rid: int, payload: bytes) -> bytes:
        """Encode a frame in the box's wire format. Until we've decoded a reply
        and learned which checksum the box uses, send BOTH encodings: the box
        validates the one it understands and drops the other (different SYNC +
        trailer), so a single round-trip auto-detects the format."""
        if self._tx_crc is None:
            old = protocol.encode_serial(op, rid, payload, crc=False)
            # A box that speaks the CRC format takes its sync byte for a frame's start wherever it sees it: one
            # inside the other copy (in the request's number, or as its checksum) starts a "frame" that only
            # completes when more bytes come, and the real frame behind it waits with it (on TCP, where no
            # silence ends a half frame, until the next request).  So that copy is left out when it holds one;
            # a box of the old format answers the request after this one instead.
            if protocol.SYNC_CRC in old[1:]:
                old = b""
            return old + protocol.encode_serial(op, rid, payload, crc=True)
        return protocol.encode_serial(op, rid, payload, crc=self._tx_crc)

    async def send_oneway(self, op: int, payload: bytes = b""):
        """Send a frame and do NOT await a reply (e.g. REBOOT, where the box
        resets before it could answer)."""
        if self._writer is None:
            raise ConnectionError("serial stream not open")
        self._writer.write(self._wire(op, self._alloc_req(), payload))
        await self._writer.drain()

    async def reboot(self):
        """Warm-boot the DOS box (it will reload COMRADE.EXE from AUTOEXEC)."""
        await self.send_oneway(Op.REBOOT)

    async def request(self, op: int, payload: bytes = b"", timeout: float | None = None,
                      *, _liveness: bool = False):
        timeout = self.op_timeout if timeout is None else timeout
        if self._writer is None:
            raise ConnectionError("serial stream not open")
        rid = self._alloc_req()
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        self._pending[rid] = fut
        t0 = self._last_io = time.monotonic()
        try:
            self._writer.write(self._wire(op, rid, payload))
            await self._writer.drain()
            res = await asyncio.wait_for(fut, timeout=timeout)
            self._heard((time.monotonic() - t0) * 1000.0, ping=(op == Op.PING))
            return res
        except DosError:
            self._heard((time.monotonic() - t0) * 1000.0)      # an error is an answer too
            raise
        except asyncio.TimeoutError:
            self._pending.pop(rid, None)
            if not _liveness:
                self._check_alive()                   # silent link? find out, then reconnect
            raise TimeoutError(f"DOS request op={op:#x} timed out after {timeout}s")
        finally:
            self._pending.pop(rid, None)

    def _note_hello(self):
        """What the machine said it takes: per link and mode, so every HELLO is looked at."""
        h = self.hello or {}
        if h.get("chunk_max"):
            self.chunk_max = h["chunk_max"]
        f = h.get("files") or {}
        self.read_max = f.get("read_max") or None          # None: chunk_max
        self.write_max = f.get("write_max") or None
        self.file_keep = bool(f.get("keep_open"))
        self.stream_read = bool(f.get("stream_read"))
        self.stream_write = bool(f.get("stream_write"))
        self.stream_frame = f.get("stream_frame") or 0
        self.stream_window = max(1, f.get("stream_window") or 1)

    async def probe(self, timeout: float | None = None) -> dict:
        op, payload = await self.request(Op.PING, b"", timeout)   # agent replies HELLO
        if op == Op.HELLO:
            self.hello = protocol.unpack_hello(payload)
            self._note_hello()
            self.connected.set()
        return self.hello or {}

    # ------------------------------------------------------------- high-level ops

    async def ping(self, timeout: float | None = None) -> float:
        loop = asyncio.get_event_loop()
        t0 = loop.time()
        await self.probe(timeout)
        return (loop.time() - t0) * 1000.0

    async def get_screen(self, timeout: float | None = None) -> bytes:
        _op, payload = await self.request(Op.SCREEN_GET, b"", timeout)
        return payload

    async def send_keys(self, pairs, timeout: float | None = None) -> int:
        _op, payload = await self.request(Op.KEYS_SEND, protocol.pack_keys(pairs), timeout)
        return protocol.unpack_keys_ack(payload)

    async def send_keys_raw(self, scancodes: bytes, timeout: float | None = None) -> int:
        """Inject raw make/break scancodes via the 8042 controller (hardware-level
        keystrokes that reach INT 9-hookers). Returns the byte count injected."""
        _op, payload = await self.request(
            Op.KEYS_RAW, protocol.pack_keys_raw(scancodes), timeout)
        return protocol.unpack_keys_raw_ok(payload)

    async def type_pairs(self, pairs, delay_ms: float, batch: int = 4,
                         timeout: float | None = None) -> int:
        """Inject (scancode,ascii) pairs in small batches with a per-key delay, so
        we never dump more than the ~15-slot BIOS buffer can hold at once and never
        type faster than a human. delay_ms<=0 or a short input sends in one frame."""
        pairs = list(pairs)
        if delay_ms <= 0 or len(pairs) <= batch:
            return await self.send_keys(pairs, timeout)
        total = 0
        for i in range(0, len(pairs), batch):
            grp = pairs[i:i + batch]
            total += await self.send_keys(grp, timeout)
            if i + batch < len(pairs):
                await asyncio.sleep(delay_ms * len(grp) / 1000.0)
        return total

    async def type_scancode_keys(self, key_seqs, delay_ms: float, batch: int = 4,
                                 timeout: float | None = None) -> int:
        """Hardware-inject a list of per-key make/break byte sequences, batched +
        paced like type_pairs so the BIOS buffer (filled via INT 9) is drained
        between batches instead of overflowing."""
        key_seqs = list(key_seqs)
        if delay_ms <= 0 or len(key_seqs) <= batch:
            return await self.send_keys_raw(b"".join(key_seqs), timeout)
        total = 0
        for i in range(0, len(key_seqs), batch):
            grp = key_seqs[i:i + batch]
            total += await self.send_keys_raw(b"".join(grp), timeout)
            if i + batch < len(key_seqs):
                await asyncio.sleep(delay_ms * len(grp) / 1000.0)
        return total

    async def read_console(self, since_seq: int, max_len: int | None = None,
                           timeout: float | None = None) -> dict:
        if max_len is None:
            max_len = self.chunk_max or protocol.DEFAULT_CHUNK_MAX
        _op, payload = await self.request(
            Op.CONSOLE_GET, protocol.pack_console_get(since_seq, max_len), timeout)
        return protocol.unpack_console_data(payload)

    async def _request_retry_busy(self, op, payload, timeout, tries=20):
        """Retry while the agent reports BUSY (DOS not safe for file I/O yet)."""
        for _ in range(tries):
            try:
                return await self.request(op, payload, timeout)
            except DosError as exc:
                if exc.code != Status.BUSY:
                    raise
                await asyncio.sleep(0.1)
        raise TimeoutError("DOS stayed busy (no safe window for file I/O)")

    async def _read_chunk(self, path, off, want, timeout, tries=3, more=False):
        """Fetch one FILE_READ chunk, retrying a corrupt/dropped reply. A frame
        damaged on a real serial link is rejected by the framer (-> request
        timeout) or by unpack (-> ProtocolError); FILE_READ is idempotent, so we
        simply re-request the same offset rather than ever returning a chunk that
        is silently short its last byte(s)."""
        last = None
        for attempt in range(tries):
            try:
                _op, payload = await self._request_retry_busy(
                    Op.FILE_READ, protocol.pack_file_read(
                        path, off, want, protocol.RF_KEEP if (more and self.file_keep) else 0), timeout)
                return protocol.unpack_file_data(payload)
            except (TimeoutError, protocol.ProtocolError) as exc:
                last = exc
                log.warning("file_read chunk @%d failed (attempt %d/%d): %s",
                            off, attempt + 1, tries, exc)
        raise last

    # --- how a transfer goes: "chunk" (a request and an answer for each piece) or "stream" (STREAM: the
    # pieces follow each other without one).  "auto" takes the stream when the machine offers it and the
    # transfer is more than a few pieces long, and goes on in chunks if a stream breaks off.

    def _how(self, transfer: str | None, size: int | None, write: bool = False) -> str:
        t = (transfer or self.transfer_default or "auto").lower()
        if t not in ("auto", "stream", "chunk"):
            raise ValueError("transfer must be auto, stream or chunk")
        can = self.stream_write if write else self.stream_read
        if t == "stream" and not can:
            raise DosError(Status.BAD_ARGS, "this COMRADE has no streams (an older copy): use transfer=chunk or auto")
        if t == "chunk" or not can:
            return "chunk"
        if t == "auto" and size is not None and size <= 2 * (self.stream_frame or self.chunk_max or 1024):
            return "chunk"
        return "stream"

    def _note_transfer(self, how: str, n: int, t0: float, **more):
        dt = max(time.monotonic() - t0, 1e-6)
        self.last_transfer = {"transfer": how, "bytes": n, "seconds": round(dt, 3),
                              "kb_per_s": round(n / 1024.0 / dt, 1), **more}

    async def stream_stop(self, timeout: float = 5.0):
        """Stop whatever stream runs on the machine (either way). Its answer: {status, bytes}."""
        _op, payload = await self.request(Op.STREAM, protocol.pack_stream_stop(), timeout)
        return protocol.unpack_stream_end(payload)

    async def _stream_read(self, path, offset, length, sink, timeout, crc=False):
        """STREAM [0]: the machine sends the file's pieces by itself. sink(bytes) takes them. Returns
        (bytes received, the file's size, the machine's CRC-32 or None). Raises DosError (the machine's status),
        TimeoutError (nothing came for `timeout`) or ProtocolError (a piece out of place) - after having told
        the machine to stop. `self._stream_got` says how far it came."""
        timeout = self.op_timeout if timeout is None else timeout
        if self._writer is None:
            raise ConnectionError("serial stream not open")
        rid = self._alloc_req()
        q: asyncio.Queue = asyncio.Queue()
        self._streams[rid] = q
        got = total = 0
        self._stream_got = 0
        done = False
        try:
            self._last_io = time.monotonic()
            self._writer.write(self._wire(Op.STREAM, rid, protocol.pack_stream_read(
                path, offset, length, 0, protocol.SF_CRC if crc else 0)))
            await self._writer.drain()
            quiet = 0.0
            while True:
                try:
                    op, payload = await asyncio.wait_for(q.get(), 1.5)
                except asyncio.TimeoutError:
                    quiet += 1.5
                    if quiet >= timeout:
                        raise TimeoutError(f"stream of {path} went quiet for {timeout}s after {got} bytes")
                    # (A machine that waits for DOS with nothing on the line does not come by: a byte wakes it.)
                    try:
                        await self.request(Op.PING, b"", 1.0, _liveness=True)
                    except (TimeoutError, DosError):
                        pass
                    continue
                quiet = 0.0
                if op is None:
                    raise ConnectionError("the link went during a stream")
                if op == Op.ERROR:
                    done = True
                    code, msg = protocol.unpack_error(payload)
                    raise DosError(code, msg or "stream refused")
                if op == Op.FILE_DATA:
                    info = protocol.unpack_file_data(payload)
                    if info["status"] not in (Status.OK, Status.EOF):
                        continue                               # its STREAM_END follows, with the same status
                    if info["offset"] != offset + got:
                        raise protocol.ProtocolError(
                            f"stream piece at {info['offset']}, expected {offset + got}")
                    total = info["total"]
                    if info["data"]:
                        sink(info["data"])
                        got += len(info["data"])
                        self._stream_got = got
                    continue
                if op == Op.STREAM_END:
                    done = True
                    end = protocol.unpack_stream_end(payload)
                    if end["status"] != Status.OK:
                        raise DosError(end["status"], "file read failed")
                    if end["bytes"] != got:
                        raise protocol.ProtocolError(f"stream ended at {end['bytes']} bytes, {got} came")
                    return got, total, end["crc32"]
        finally:
            self._streams.pop(rid, None)
            if not done and self._writer is not None and self.connected.is_set():
                try:                                           # (also when whoever waited for it gave up)
                    await asyncio.shield(self.stream_stop(3.0))
                except Exception:  # noqa: BLE001
                    pass

    async def read_file(self, path: str, offset: int = 0, length: int | None = None,
                        timeout: float | None = None, transfer: str | None = None):
        """Read a file (length<0 = to EOF). transfer: auto | stream | chunk (see _how). Returns
        (data, total_size, eof); self.last_transfer says how it went."""
        t0 = time.monotonic()
        want = None if (length is None or length < 0) else length
        how = self._how(transfer, want)
        if how == "chunk":
            data, total, eof = await self._read_file_chunks(path, offset, length, timeout)
            self._note_transfer("chunk", len(data), t0)
            return data, total, eof
        buf = bytearray()
        try:
            _n, total, _crc = await self._stream_read(path, offset, length, buf.extend, timeout)
        except (TimeoutError, protocol.ProtocolError) as exc:
            if (transfer or self.transfer_default) == "stream":
                raise
            log.warning("stream of %s broke off after %d bytes (%s): going on in chunks", path, len(buf), exc)
            rest = None if want is None else want - len(buf)
            data, total, eof = await self._read_file_chunks(path, offset + len(buf), rest, timeout)
            buf += data
            self._note_transfer("chunk", len(buf), t0, note=f"began as a stream, which broke off: {exc}")
            return bytes(buf), total, offset + len(buf) >= total
        self._note_transfer("stream", len(buf), t0)
        return bytes(buf), total, offset + len(buf) >= total

    async def _read_file_chunks(self, path: str, offset: int = 0, length: int | None = None,
                                timeout: float | None = None):
        """Read a file (length<0 = to EOF), reassembling chunk_max-sized FILE_READ
        replies. Retries on BUSY (DOS not in a safe window). Returns
        (data, total_size, eof)."""
        chunk = self.read_max or self.chunk_max or protocol.DEFAULT_CHUNK_MAX
        buf = bytearray()
        off = offset
        remaining = -1 if (length is None or length < 0) else length
        total = 0
        while remaining != 0:
            want = chunk if remaining < 0 else min(chunk, remaining)
            info = await self._read_chunk(path, off, want, timeout, more=remaining < 0 or remaining > want)
            if info["status"] not in (Status.OK, Status.EOF):
                raise DosError(info["status"], "file read failed")
            total = info["total"]
            data = info["data"]
            if not data:
                break
            buf += data
            off += len(data)
            if remaining > 0:
                remaining -= len(data)
            if off >= total:
                break
        return bytes(buf), total, off >= total

    def _send(self, op: int, payload: bytes):
        """A request sent and not waited for: (its number, the future its answer fulfils)."""
        if self._writer is None:
            raise ConnectionError("serial stream not open")
        rid = self._alloc_req()
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        self._pending[rid] = fut
        self._last_io = time.monotonic()
        self._writer.write(self._wire(op, rid, payload))
        return rid, fut

    async def _stream_write(self, path, data, append, timeout, crc=False):
        """STREAM [1]: the pieces go as FILE_WRITE frames without waiting for each answer - at most the
        machine's window unanswered - and STREAM [2] closes the file. Returns bytes written. Raises DosError
        (the machine's status; SHORT = the disk is full), TimeoutError or ProtocolError; self._stream_put says
        how many bytes were answered as written, in order."""
        import collections
        import zlib
        timeout = self.op_timeout if timeout is None else timeout
        self._stream_put = 0
        _op, payload = await self._request_retry_busy(
            Op.STREAM, protocol.pack_stream_write(protocol.SF_CRC if crc else 0), timeout)
        ok = protocol.unpack_stream_ok(payload)
        if ok["status"] != Status.OK:
            raise DosError(ok["status"], "stream refused")
        frame = min(ok["frame"] or 1024, self.write_max or self.chunk_max or protocol.DEFAULT_CHUNK_MAX)
        window = 1 if append else max(1, ok["window"])     # (appended pieces must land in order, whatever happens)
        if os.environ.get("COMRADE_STREAM_WINDOW"):        # (a test's knob)
            window = max(1, min(window, int(os.environ["COMRADE_STREAM_WINDOW"])))
        flying: collections.deque = collections.deque()    # (offset, piece, flags, rid, future)
        failed = None
        finished = False

        async def settle():
            nonlocal failed
            off, piece, flags, rid, fut = flying.popleft()
            try:
                for _ in range(40):
                    try:
                        _o, pl = await asyncio.wait_for(fut, timeout)
                    except asyncio.TimeoutError:
                        raise TimeoutError(f"stream piece at {off} not answered in {timeout}s")
                    except DosError as exc:
                        if exc.code != Status.BUSY:
                            raise
                        await asyncio.sleep(0.1)               # DOS was busy: the same piece again
                        rid, fut = self._send(Op.FILE_WRITE, protocol.pack_file_write(path, flags, off, piece))
                        await self._writer.drain()
                        continue
                    info = protocol.unpack_file_wrok(pl)
                    self._heard()
                    if info["status"] != Status.OK:
                        failed = failed or info["status"]
                    elif info["written"] < len(piece):
                        failed = failed or Status.SHORT
                    if failed is None:
                        self._stream_put = off + len(piece) if not append else self._stream_put + len(piece)
                    return
                raise TimeoutError("DOS stayed busy (no safe window for file I/O)")
            finally:
                self._pending.pop(rid, None)

        try:
            off = 0
            first = True
            while (first or off < len(data)) and failed is None:
                first = False
                piece = data[off:off + frame]
                flags = protocol.WF_STREAM | protocol.WF_KEEP | (
                    protocol.WF_APPEND if append else (protocol.WF_TRUNC if off == 0 else 0))
                while len(flying) >= window:
                    await settle()
                if failed is not None:
                    break
                rid, fut = self._send(Op.FILE_WRITE, protocol.pack_file_write(path, flags, off, piece))
                flying.append((off, piece, flags, rid, fut))
                await self._writer.drain()
                off += len(piece)
            while flying:
                await settle()
            _op, payload = await self.request(Op.STREAM, protocol.pack_stream_write_end(), max(timeout, 15.0))
            finished = True
            end = protocol.unpack_stream_end(payload)
            status = end["status"] or failed or Status.OK
            if status != Status.OK:
                raise DosError(status, f"file write failed after {end['bytes']} of {len(data)} bytes"
                               + (" (the disk is full)" if status == Status.SHORT else ""))
            if end["bytes"] != len(data):
                raise protocol.ProtocolError(f"stream wrote {end['bytes']} bytes of {len(data)}")
            if end["crc32"] is not None and end["crc32"] != (zlib.crc32(data) & 0xFFFFFFFF):
                raise protocol.ProtocolError("stream's CRC-32 does not match what was sent")
            return end["bytes"]
        finally:
            for _off, _piece, _flags, rid, fut in flying:
                self._pending.pop(rid, None)
                if not fut.done():
                    fut.cancel()
                elif not fut.cancelled():
                    fut.exception()                            # (seen: nobody else will look at it)
            if not finished and self._writer is not None and self.connected.is_set():
                try:                                           # the machine closes the file and forgets the stream
                    await asyncio.shield(self.stream_stop(3.0))
                except Exception:  # noqa: BLE001
                    pass

    async def write_file(self, path: str, data: bytes, mode: str = "overwrite",
                         timeout: float | None = None, transfer: str | None = None) -> int:
        """Write data to a file. mode: overwrite | append. transfer: auto | stream | chunk (see _how);
        self.last_transfer says how it went. Returns bytes written."""
        t0 = time.monotonic()
        how = self._how(transfer, len(data), write=True)
        if how == "chunk":
            n = await self._write_file_chunks(path, data, mode, timeout)
            self._note_transfer("chunk", n, t0)
            return n
        append = (mode == "append")
        try:
            n = await self._stream_write(path, data, append, timeout)
        except (TimeoutError, protocol.ProtocolError) as exc:
            if (transfer or self.transfer_default) == "stream" or append:
                raise                                      # (an append cannot be taken up where it stopped)
            done = self._stream_put
            log.warning("stream to %s broke off after %d bytes (%s): going on in chunks", path, done, exc)
            n = done + await self._write_file_chunks(path, data, mode, timeout, start=done)
            self._note_transfer("chunk", n, t0, note=f"began as a stream, which broke off: {exc}")
            return n
        self._note_transfer("stream", n, t0)
        return n

    async def _write_file_chunks(self, path: str, data: bytes, mode: str = "overwrite",
                                 timeout: float | None = None, start: int = 0) -> int:
        """Write data in chunk_max-sized FILE_WRITE chunks. mode='overwrite' sets
        WF_TRUNC on the FIRST chunk only (truncate, then plain seeked writes for
        the rest); mode='append' sets WF_APPEND on every chunk. Retries on BUSY.
        start: go on from that offset (after a stream that broke off), truncating nothing."""
        chunk = self.write_max or self.chunk_max or protocol.DEFAULT_CHUNK_MAX
        append = (mode == "append")
        written = 0
        off = start
        first = start == 0
        while first or off < len(data):
            first = False
            piece = data[off:off + chunk]
            flags = protocol.WF_APPEND if append else (protocol.WF_TRUNC if off == 0 else 0)
            if start and off >= len(data):
                break
            if self.file_keep and off + len(piece) < len(data):
                flags |= protocol.WF_KEEP          # more follows: the last chunk goes without, and closes the file
            _op, payload = await self._request_retry_busy(
                Op.FILE_WRITE, protocol.pack_file_write(path, flags, off, piece), timeout)
            info = protocol.unpack_file_wrok(payload)
            if info["status"] != Status.OK:
                raise DosError(info["status"], "file write failed")
            written += info["written"]
            off += len(piece)
            if not piece:
                break
        return written

    async def file_hash(self, path: str, timeout: float | None = None) -> dict:
        """Ask the agent for the CRC-32 + length of a whole file on the box."""
        _op, payload = await self._request_retry_busy(
            Op.FILE_HASH, protocol.pack_file_hash(path), timeout)
        return protocol.unpack_file_hash_ok(payload)

    async def read_file_to(self, path: str, dest_path: str, offset: int = 0,
                           length: int | None = None, timeout: float | None = None,
                           attempts: int = 3, transfer: str | None = None) -> dict:
        """Stream a DOS file straight to a host file (no model context). For a
        full-file read (offset 0, to EOF) the bytes are verified end-to-end against
        the agent's CRC-32 and the whole transfer is retried on mismatch. transfer:
        auto | stream | chunk; a stream brings the machine's CRC-32 with it (of the bytes
        as it read them), chunks ask for it afterwards (FILE_HASH)."""
        import hashlib
        import zlib
        full = (offset == 0 and (length is None or length < 0))
        want = None if (length is None or length < 0) else length
        how = self._how(transfer, want)
        last = None
        t0 = time.monotonic()
        for attempt in range(1, attempts + 1):
            st = {"crc": 0, "n": 0}
            sha = hashlib.sha256()
            total = 0
            mcrc = None
            note = {}
            with open(dest_path, "wb") as fh:
                def sink(data):
                    fh.write(data)
                    st["crc"] = zlib.crc32(data, st["crc"])
                    sha.update(data)
                    st["n"] += len(data)

                off = offset
                remaining = -1 if want is None else want
                if how == "stream":
                    try:
                        _n, total, mcrc = await self._stream_read(path, offset, length, sink, timeout, crc=full)
                        remaining = 0
                    except (TimeoutError, protocol.ProtocolError) as exc:
                        if (transfer or self.transfer_default) == "stream":
                            raise
                        log.warning("stream of %s broke off after %d bytes (%s): going on in chunks",
                                    path, st["n"], exc)
                        note = {"note": f"began as a stream, which broke off: {exc}"}
                        how = "chunk"
                        off = offset + st["n"]
                        if remaining > 0:
                            remaining -= st["n"]
                chunk = self.read_max or self.chunk_max or protocol.DEFAULT_CHUNK_MAX
                while remaining != 0:
                    ask = chunk if remaining < 0 else min(chunk, remaining)
                    info = await self._read_chunk(path, off, ask, timeout,
                                                  more=remaining < 0 or remaining > ask)
                    if info["status"] not in (Status.OK, Status.EOF):
                        raise DosError(info["status"], "file read failed")
                    total = info["total"]
                    data = info["data"]
                    if not data:
                        break
                    sink(data)
                    off += len(data)
                    if remaining > 0:
                        remaining -= len(data)
                    if off >= total:
                        break
            crc = st["crc"] & 0xFFFFFFFF
            written = st["n"]
            used = "stream" if (mcrc is not None or (how == "stream" and not note)) else how
            meta = {"dest_path": dest_path, "bytes": written, "total": total,
                    "crc32": crc, "sha256": sha.hexdigest(), "attempts": attempt}
            self._note_transfer(used, written, t0, **note)
            meta.update(transfer=used, kb_per_s=self.last_transfer["kb_per_s"], **note)
            if not full:
                meta["verified"] = None      # can't whole-file-verify a partial read
                return meta
            if mcrc is not None:             # the stream's own: the machine's CRC of the file as it read it
                if mcrc == crc and written == total:
                    meta["verified"] = True
                    return meta
                last = (f"integrity mismatch: host crc={crc:08x} len={written} vs "
                        f"agent crc={mcrc:08x} len={total}")
            else:
                dh = await self.file_hash(path, timeout)
                if dh["status"] == Status.OK and dh["length"] == written and dh["crc32"] == crc:
                    meta["verified"] = True
                    return meta
                last = (f"integrity mismatch: host crc={crc:08x} len={written} vs "
                        f"agent crc={dh.get('crc32'):08x} len={dh.get('length')}")
            log.warning("read_file_to %s attempt %d/%d: %s", path, attempt, attempts, last)
        raise IOError(f"read_file_to {path}: {last} (after {attempts} attempts)")

    async def write_file_from(self, path: str, src_path: str,
                              timeout: float | None = None, attempts: int = 3,
                              transfer: str | None = None) -> dict:
        """Stream a host file straight to the DOS box (no model context), verified
        end-to-end against the agent's CRC-32 (of the file as it lies on the disk) with
        retry. Always overwrites. transfer: auto | stream | chunk."""
        import hashlib
        import zlib
        with open(src_path, "rb") as fh:
            data = fh.read()
        crc = zlib.crc32(data) & 0xFFFFFFFF
        sha = hashlib.sha256(data).hexdigest()
        last = None
        for attempt in range(1, attempts + 1):
            written = await self.write_file(path, data, mode="overwrite", timeout=timeout, transfer=transfer)
            lt = dict(self.last_transfer or {})
            dh = await self.file_hash(path, timeout)
            if dh["status"] == Status.OK and dh["length"] == len(data) and dh["crc32"] == crc:
                return {"src_path": src_path, "bytes": written, "crc32": crc,
                        "sha256": sha, "verified": True, "attempts": attempt,
                        "transfer": lt.get("transfer"), "kb_per_s": lt.get("kb_per_s"),
                        **({"note": lt["note"]} if lt.get("note") else {})}
            last = (f"integrity mismatch: src crc={crc:08x} len={len(data)} vs "
                    f"agent crc={dh.get('crc32'):08x} len={dh.get('length')}")
            log.warning("write_file_from %s attempt %d/%d: %s", path, attempt, attempts, last)
        raise IOError(f"write_file_from {path}: {last} (after {attempts} attempts)")

    async def list_dir(self, path: str, timeout: float | None = None) -> list:
        """Enumerate a directory on the DOS box (wildcard path), following the
        agent's continuation if the listing spans multiple frames."""
        entries = []
        start = 0
        for _ in range(4096):                       # safety bound
            _op, payload = await self._request_retry_busy(
                Op.DIR_LIST, protocol.pack_dir_list(path, start), timeout)
            info = protocol.unpack_dir_data(payload)
            entries.extend(info["entries"])
            if not info["more"] or info["count"] == 0:
                break
            start += info["count"]
        return entries

    async def file_attr(self, path: str, do_set: bool = False, attr: int = 0,
                        timeout: float | None = None) -> int:
        """Get (do_set=False) or set a file's DOS attribute byte; returns the
        resulting attribute."""
        _op, payload = await self._request_retry_busy(
            Op.FILE_ATTR, protocol.pack_file_attr(path, do_set, attr), timeout)
        info = protocol.unpack_file_attr_ok(payload)
        if info["status"] != Status.OK:
            raise DosError(info["status"], "file attr failed")
        return info["attr"]

    async def mem_read(self, addr: int, length: int, timeout: float | None = None) -> bytes:
        """Read `length` bytes from linear address `addr`, reassembling chunks."""
        chunk = self.chunk_max or protocol.DEFAULT_CHUNK_MAX
        buf = bytearray()
        while len(buf) < length:
            want = min(chunk, length - len(buf))
            _op, payload = await self.request(
                Op.MEM_READ, protocol.pack_mem_read(addr + len(buf), want), timeout)
            info = protocol.unpack_mem_data(payload)
            if info["status"] != Status.OK:
                raise DosError(info["status"], "mem read failed")
            if not info["data"]:
                break
            buf += info["data"]
        return bytes(buf)

    async def mem_write(self, addr: int, data: bytes, timeout: float | None = None) -> int:
        """Write `data` to linear address `addr`, chunked."""
        chunk = self.chunk_max or protocol.DEFAULT_CHUNK_MAX
        off = 0
        while off < len(data):
            piece = data[off:off + chunk]
            _op, payload = await self.request(
                Op.MEM_WRITE, protocol.pack_mem_write(addr + off, piece), timeout)
            if protocol.unpack_mem_wrok(payload)["status"] != Status.OK:
                raise DosError(Status.OTHER, "mem write failed")
            off += len(piece)
        return off

    async def io_in(self, port: int, width: int = 1, timeout: float | None = None) -> int:
        _op, payload = await self.request(Op.IO_IN, protocol.pack_io_in(port, width), timeout)
        info = protocol.unpack_io_data(payload)
        if info["status"] != Status.OK:
            raise DosError(info["status"], f"io_in width {width} unsupported")
        return info["value"]

    async def io_out(self, port: int, value: int, width: int = 1,
                     timeout: float | None = None) -> None:
        _op, payload = await self.request(
            Op.IO_OUT, protocol.pack_io_out(port, width, value), timeout)
        if protocol.unpack_io_ok(payload)["status"] != Status.OK:
            raise DosError(Status.BAD_ARGS, f"io_out width {width} unsupported")

    def status(self) -> dict:
        mode = "comrade" if self.connected.is_set() else ("console" if self.console_mode else "waiting")
        out = {"connected": self.connected.is_set(), "mode": mode, "dos": self.hello,
               "chunk_max": self.chunk_max, "silent_drops": self.drops, "health": self.health()}
        if self.console_mode:
            out["console_prompt"] = self.console_prompt
            out["hint"] = ("A plain DOS prompt (CTTY) is on this line, not COMRADE: "
                           "bootstrap_agent can install and start COMRADE over it.")
        return out
