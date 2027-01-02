"""
server.py - the FastMCP stdio server exposing the DOS box as MCP tools.

Claude Code launches this over stdio; it opens (as a client) the serial stream
to the DOS resident agent -- a real serial port on hardware, or a TCP socket
standing in for the COM port under QEMU.  Tools map onto the control protocol:

  screen_read   -> SCREEN_GET     (current painted 80x25 screen + cursor)
  console_read  -> CONSOLE_GET    (lossless output stream, pull by seq)
  keys_send     -> KEYS_SEND      (inject keystrokes)
  file_read     -> FILE_READ      (out-of-band file read, chunked)
  file_write    -> FILE_WRITE     (out-of-band file write, chunked)
  dir_list      -> DIR_LIST       (out-of-band directory listing, continuation)
  file_stat     -> DIR_LIST       (find-first of an exact name)
  file_setattr  -> FILE_ATTR      (out-of-band get-modify-set of DOS attributes)
  run_command   -> KEYS_SEND + CONSOLE_GET poll loop
  status    -> connection + HELLO info / ping
  screen        -> the screen channel, or the agent (screens/look.py: press, wait, look)

A machine has channels: the agent over a network and/or a serial line, and a screen channel (its picture,
keyboard and mouse from outside, see screens/ and doc/SCREEN.md), in any mix.

Link ownership.  Every MCP client (each Claude Code / Codex window, the IDE,
the desktop app) runs its own bridge process.  So that two of them never drive
the same box at once, each machine's link is guarded by a host-wide lock keyed
on its endpoint (linklock.py): one process owns it, the others are PARKED for
that machine until it is released or taken by force (link_toggle).  Locks are
per machine, so two sessions can each own a different box.

All logging is forced to stderr (stdout is the MCP JSON-RPC channel).
"""

from __future__ import annotations

import asyncio
import re
import base64
import functools
import json
import logging
import os
import struct
import time
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ImageContent, TextContent
from pydantic import Field

from . import console as console_mod
from . import buildstamp
from . import bootstrap as bootstrap_mod
from . import keymap, protocol, screen, screens
from .connection import ConnectionManager, Listener
from .routes import DualLink
from .linklock import LinkLock
from .screens import look as look_mod
from .screens import ScreenError
from .screens import strokes as strokes_mod
from .screens import terminal as terminal_mod
from .screens.winagent import WinAgent
from . import windows as windows_mod
from . import script as script_mod

log = logging.getLogger("comrade.server")

# Set by __main__ before mcp.run(). CONFIG describes the single machine given with --serial/--tcp
# (named "dos"); MACHINES holds any given with --machine NAME=ENDPOINT. One bridge can drive several
# DOS boxes at once: every tool takes an optional `machine`.
CONFIG = {"transport": "tcp", "host": "127.0.0.1", "port": 7777,
          "device": "/dev/ttyUSB0", "baud": 115200,
          "op_timeout": 8.0, "chunk_max": 1024,
          "link": "auto", "label": ""}
MACHINES: dict[str, dict] = {}
DEFAULT_NAME = "dos"

# Forced takeover: how often an owner checks for a request (s), how long a
# requester keeps waiting past its grace period (s), and the longest grace (s).
_PREEMPT_POLL = 0.25
_TAKEOVER_MARGIN = 5.0
_MAX_GRACE = 300.0

# Listed machines (--machines-from): how long the list stands before it is asked for again (s), how long a tool waits
# for a machine another session is using, how long an agent gets to answer when its link is opened, and how long a
# link is kept after the last tool that used it.
_LIST_AGE = 2.0
_BUSY_WAIT = 25.0
_HELLO_WAIT = 1.0
_PEEK_WAIT = 1.0            # ... and for a tool that only looks at how things are
_IDLE_RELEASE = 20.0


def _describe_holder(holder: dict | None) -> str:
    if not holder:
        return "the link is currently free"
    lbl = f" '{holder['label']}'" if holder.get("label") else ""
    gone = "" if holder.get("alive", True) else " (that process looks gone)"
    return f"held by pid {holder['pid']}{lbl}{gone}"


def _who(d: dict) -> str:
    lbl = f" '{d['label']}'" if d.get("label") else ""
    return f"pid {d['pid']}{lbl}"


class NoAgent:
    """Stands in for the connection on a machine that has only a screen channel: there is no COMRADE to ask."""

    def __init__(self, name: str, terminal=lambda: False):
        self._name, self._terminal = name, terminal
        self.connected = asyncio.Event()        # never set
        self.hello = None

    def status(self) -> dict:
        return {"connected": False, "mode": "terminal" if self._terminal() else "screen", "dos": None}

    def __getattr__(self, attr):
        if attr.startswith("__"):
            raise AttributeError(attr)
        self.refuse()

    def refuse(self):
        if self._terminal():
            raise RuntimeError(f"machine {self._name!r} is an IBM midrange system, which has no COMRADE agent, so this tool can't work on "
                               "it: work it at its terminal with the screen tool (a command: fill={\"command\": \"...\"}, "
                               "keys=\"{Enter}\"), and move files with FTP or on a tape.")
        raise RuntimeError(f"machine {self._name!r} has only a screen channel, no COMRADE agent, so this tool can't work on "
                           "it. screen, keys_send, key_down, key_up, screenshot and the mouse tools do.")


def _route_kind(sp: dict) -> str:
    """"serial" for a serial line (a port, a serial server, or one reached over TCP: line:), "network" otherwise."""
    return "serial" if sp["transport"] in ("serial", "rfc2217") or sp.get("line") else "network"


class Machine:
    """One DOS box: its connection, and whether THIS process owns its link.

    `active` says whether this process holds the machine's link lock; only
    then is the cable open.  `inflight`/`critical` count running box tools
    (see _box_op), `epoch` bumps on every park, `watch` is the owner's
    takeover watcher, and `preempted_by` names the session that last took the
    link by force.  `listed` is set (to its endpoint, as listed) on a machine
    that comes from --machines-from: its link is taken when a tool uses the
    machine and let go when it hasn't been used for a while, so several
    sessions share it; `pinned` keeps one that link_toggle took."""

    def __init__(self, name: str, spec: dict, lock: bool = True, listed: str | None = None):
        self.name = name
        self.spec = spec
        new_cm = lambda: ConnectionManager(op_timeout=CONFIG["op_timeout"], chunk_max=CONFIG["chunk_max"])
        if spec["transport"] == "dual":
            # One machine, two routes (network first, then its serial line): see routes.py.
            self.routes = [(sp, new_cm()) for sp in spec["routes"]]
            (net_sp, net_cm), (ser_sp, ser_cm) = self.routes
            self.cm = DualLink(net_cm, ser_cm, self.agent_endpoint(net_sp), self.agent_endpoint(ser_sp))
        elif spec["transport"] == "none":
            self.cm, self.routes = NoAgent(name, self.is_terminal), []
        else:
            self.cm = new_cm()
            self.routes = [(spec, self.cm)]
        self.screen: look_mod.Channel | None = None
        if spec.get("screen"):
            self.set_screen(spec["screen"])
        self.win: look_mod.Channel | None = None    # Windows' screen through the agent, while it's there (see _windows)
        self.both: look_mod.Preferred | None = None  # the two together, when the machine has both (best_screen)
        self.lock: LinkLock | None = LinkLock.for_target(self.target()) if lock else None
        self.active = False
        self.inflight = 0
        self.critical = 0
        self.epoch = 0
        self.watch: asyncio.Task | None = None
        self.preempted_by: dict | None = None
        self.listener: Listener | None = None   # transport "listen": the agent dials us
        self.starting: asyncio.Task | None = None
        self.listed = listed
        self.pinned = False
        self.idle: asyncio.Task | None = None
        self.taking = asyncio.Lock()

    def serial_spec(self) -> dict:
        """The spec of the route that is a serial line (the only one, or a dual machine's second)."""
        return self.spec["routes"][1] if self.spec["transport"] == "dual" else self.spec

    def set_screen(self, spec: dict) -> None:
        self.screen = look_mod.Channel(screens.make(spec), screens.show(spec))

    def best_screen(self) -> "look_mod.Channel | None":
        """The channel inside the machine (COMRADE's device in Windows) while it is there and works; the machine's
        own (the emulator's, an IP KVM) otherwise, and behind it for whatever the first can't do."""
        if self.win is None or self.screen is None:
            self.both = None
            return self.win or self.screen
        if self.both is None or self.both.first is not self.win or self.both.second is not self.screen:
            self.both = look_mod.Preferred(self.win, self.screen)
        return self.both

    def is_terminal(self) -> bool:
        """Is the machine's screen a 5250 terminal (an IBM midrange system)? Known once its channel has been open."""
        return self.screen is not None and "fields" in self.screen.driver.can

    async def know(self) -> None:
        """Ask a machine that has only a screen what kind it is, if that isn't known yet."""
        if self.active and not self.routes and self.screen is not None and not self.screen.driver.can:
            try:
                await self.screen.can()
            except (ScreenError, OSError):
                pass                            # away: the tool says so itself

    async def terminal_status(self) -> dict:
        """What a midrange machine is and how it is, as its terminal's relay says."""
        scr = await self.screen.probe() if self.active else self.screen.status()
        return {"kind": "midrange", "connected": bool(scr.get("session")), "system": getattr(self.screen.driver, "system", "") or "IBM midrange system (AS/400 or System/38)", "screen": scr,
                "health": {"held": self.active, "route": "terminal" if self.active else None, "routes": {"terminal": {
                    "state": "lost" if not scr.get("answers") else "ok" if scr.get("session") else "none",
                    "ms": scr.get("ms")}} if self.active else {}}}

    def channels(self) -> list[str]:
        specs = self.spec["routes"] if self.spec["transport"] == "dual" else [self.spec]
        return ([_route_kind(sp) for sp in specs if sp["transport"] != "none"]
                + (["screen"] if self.screen or self.win else []))

    def health(self) -> dict:
        """Whether COMRADE answers on each of the machine's routes, and how fast: {held, route, routes}. `held` is
        whether this bridge has the machine's link now (another session's bridge may; then nothing is known
        here), `route` the one requests go over ("serial" or "network"), and `routes` each one's
        {state: ok | lost | none | console, ms, at, since, misses} (ConnectionManager.health)."""
        if not self.routes or not self.active:
            return {"held": bool(self.active), "route": None, "routes": {}}
        kinds = [(_route_kind(sp), cm) for sp, cm in self.routes]
        using = self.cm.pick() if isinstance(self.cm, DualLink) else self.cm
        return {"held": True, "route": next((k for k, cm in kinds if cm is using), None),
                "routes": {k: cm.health() for k, cm in kinds}}

    def endpoint(self) -> str:
        parts = [] if self.spec["transport"] == "none" else [self.agent_endpoint()]
        return "+".join(parts + ([self.screen.endpoint] if self.screen else []))

    def agent_endpoint(self, sp: dict | None = None) -> str:
        sp = sp or self.spec
        if sp["transport"] == "dual":
            return "+".join(self.agent_endpoint(r) for r in sp["routes"])
        if sp["transport"] in ("tcp", "listen", "rfc2217"):
            return f"{sp['transport']}:{sp['host']}:{sp['port']}"
        return f"serial:{sp['device']}@{sp['baud']}"

    def target(self) -> str:
        """A stable id for the physical link, so the lock is shared only between
        sessions pointed at the SAME box (the speed is not part of it).  A machine
        with two routes is locked by its serial line's, one with an agent and a screen
        by the agent's link."""
        sp = self.serial_spec()
        if sp["transport"] == "none":
            return f"screen:{screens.show(self.spec['screen'])}"
        if sp["transport"] == "listen":
            return f"listen:{sp['host']}:{sp['port']}"
        if sp["transport"] in ("tcp", "rfc2217"):
            return f"tcp:{sp['host']}:{sp['port']}"
        dev = sp.get("device") or ""
        try:
            dev = os.path.realpath(dev)      # collapse by-id symlinks onto /dev/ttyUSBn
        except OSError:
            pass
        return f"serial:{dev}"

    async def open_stream(self, sp: dict | None = None):
        sp = sp or self.spec
        if sp["transport"] == "tcp":
            return await asyncio.open_connection(sp["host"], sp["port"])
        if sp["transport"] == "listen":             # COMRADE /connect: the agent dials us
            if self.listener is None:
                self.listener = await Listener(sp["host"], sp["port"]).start()
            return await self.listener.open_stream()
        if sp["transport"] == "rfc2217":
            from .rfc2217 import open_rfc2217
            return await open_rfc2217(sp["host"], sp["port"])
        try:
            import serial_asyncio  # pyserial-asyncio, only needed for real hardware
        except ImportError as exc:
            raise RuntimeError(
                "the serial transport needs pyserial-asyncio: "
                "`pip install pyserial-asyncio` (or `pip install -e .`)") from exc
        dev = sp["device"]
        # exclusive=True sets TIOCEXCL (POSIX) so a second process physically cannot
        # open the same tty -- a hard backstop under the advisory link lock. Only the
        # session that holds the lock ever reaches this open.
        kw = {"exclusive": True} if os.name == "posix" else {}
        try:
            return await serial_asyncio.open_serial_connection(url=dev, baudrate=sp["baud"], **kw)
        except Exception as exc:  # noqa: BLE001 — surface a usable message, not a raw traceback
            raise RuntimeError(
                f"cannot open serial device {dev!r} at {sp['baud']} baud: {exc}. "
                f"Check the node exists (`dmesg | grep tty`) and you are in the "
                f"`dialout` group.") from exc

    # -- link ownership -------------------------------------------------------

    async def start(self, want: str | None = None):
        """Take the link if it is free (unless want is 'off') and open it;
        otherwise come up parked."""
        want = want or CONFIG.get("link", "auto")
        if self.lock is None:
            await self.go_active()
        elif want != "off" and self.lock.try_acquire(CONFIG.get("label", "")):
            await self.go_active()
            log.info("%s: DOS link acquired (%s)", self.name, self.lock.target)
        elif want == "off":
            log.info("%s: starting PARKED (--link off); take it with link_toggle", self.name)
        else:
            log.warning("%s: DOS link busy (%s); starting PARKED. Use link_toggle to take it.",
                        self.name, _describe_holder(self.lock.read_holder()))

    async def stop(self):
        if self.idle is not None:
            self.idle.cancel()
            self.idle = None
        if self.active:
            await self.go_parked()
        if self.lock is not None:
            self.lock.release()

    async def go_active(self) -> None:
        """Become the owner (the lock is already held): open the cable and start
        watching for takeover requests."""
        self.active = True
        self.preempted_by = None
        for sp, cm in self.routes:
            opener = (lambda sp=sp: self.open_stream(sp))
            if sp["transport"] == "listen":
                # The agent dials in when it will: wait for it in the background, not
                # here (start-up and machine_add would hang until it did).
                self.starting = asyncio.create_task(cm.start(opener))
            else:
                await cm.start(opener)
        if self.lock is not None:
            self.watch = asyncio.create_task(self._preempt_watch())

    async def use(self, patience: float) -> None:
        """Before a tool uses a listed machine: take its link if this session hasn't
        got it, waiting up to `patience` seconds for a session that is using it.  If
        it stays busy the tool's gate() says so."""
        if self.idle is not None:
            self.idle.cancel()
            self.idle = None
        if not self.listed or self.active:
            return
        async with self.taking:
            until = time.monotonic() + patience
            while not self.active and not self.lock.try_acquire(CONFIG.get("label", "")):
                if time.monotonic() >= until:
                    return
                self.lock.want()
                await asyncio.sleep(0.1)
            if self.active:
                return
            await self.go_active()
            until = time.monotonic() + _HELLO_WAIT
            while self.routes and time.monotonic() < until and not (
                    self.cm.connected.is_set() or self.cm.console_mode):
                await asyncio.sleep(0.05)

    def used(self) -> None:
        """After a tool: let a listed machine's link go once it has been idle a while."""
        if self.listed and self.active and not self.pinned and not self.inflight and self.idle is None:
            self.idle = asyncio.create_task(self._let_go())

    async def _let_go(self) -> None:
        await asyncio.sleep(_IDLE_RELEASE)
        self.idle = None
        if self.active and not self.inflight and not self.pinned:
            await self.go_parked()

    async def go_parked(self) -> None:
        """Stop owning the link: gate new box tools, close the cable, then drop the
        lock, in that order, so the next owner never finds the port still open."""
        self.active = False
        self.pinned = False
        self.epoch += 1
        watch, self.watch = self.watch, None
        if watch is not None and watch is not asyncio.current_task():
            watch.cancel()
            try:
                await watch
            except asyncio.CancelledError:
                pass
        starting, self.starting = self.starting, None
        if starting is not None and not starting.done():
            starting.cancel()
            try:
                await starting
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 -- cleanup
                pass
        for _sp, cm in self.routes:
            await cm.stop()
        if self.screen is not None:             # a KVM or a socket may take one client only
            await self.screen.close()
        if self.listener is not None:           # free the port for whoever owns the link next
            await self.listener.close()
            self.listener = None
        if self.lock is not None:
            self.lock.release()

    def gate(self) -> ConnectionManager:
        """The connection, for a tool that drives the box -- but only if THIS
        session owns the link."""
        if self.lock is not None and not self.active:
            pre = self.preempted_by
            who = (f"it was taken by force by {_who(pre)}" if pre
                   else _describe_holder(self.lock.read_holder()))
            raise RuntimeError(
                f"this comrade session is PARKED for machine {self.name!r} -- it does not "
                f"hold that DOS link ({who}). Call link_toggle to take it when it is free. "
                + ("It is busy there: try again in a moment. " if self.listed else "") +
                "If the user wants this session to have it now, link_toggle with "
                "force=True takes it from the holder.")
        return self.cm

    def link_info(self) -> dict:
        out = {"link_active": self.active}
        if self.lock is not None:
            out["link_target"] = self.lock.target
            if not self.active:
                holder = self.lock.read_holder()
                if not (self.listed and holder and holder["pid"] == os.getpid()):      # (let go: free)
                    out["link_held_by"] = holder
                if self.preempted_by:
                    out["link_taken_by_force"] = self.preempted_by
        return out

    async def _preempt_watch(self) -> None:
        """Runs while this session owns the link.  When another session posts a
        takeover request: let a write finish whatever it takes, let anything else
        run until the requester's grace period ends, then hand the link over.  A
        request that is withdrawn or lapses first leaves the link here."""
        lock = self.lock
        me = os.getpid()
        while self.active:
            await asyncio.sleep(_PREEMPT_POLL)
            if self.listed and not self.pinned and not self.inflight and lock.wanted():
                await self.go_parked()          # only borrowed, and another session's turn
                return
            req = lock.read_request()
            if req is None or req["pid"] == me:
                continue
            log.warning("%s: takeover requested by %s; yielding the DOS link", self.name, _who(req))
            while True:
                cur = lock.read_request()
                if cur is None or cur.get("nonce") != req["nonce"]:
                    break                       # withdrawn, lapsed or replaced
                if self.critical == 0 and (
                        self.inflight == 0 or time.time() >= req["grace_until"]):
                    self.preempted_by = {"pid": req["pid"], "label": req.get("label", ""),
                                         "since": int(time.time())}
                    await self.go_parked()
                    log.warning("%s: DOS link handed over to %s", self.name, _who(req))
                    return
                await asyncio.sleep(0.05)

    async def force_take(self, holder: dict | None, grace: float) -> dict:
        """Post a takeover request and wait for the owner to let go."""
        lock = self.lock
        label = CONFIG.get("label", "")
        grace = max(0.0, min(float(grace), _MAX_GRACE))
        req = lock.request_takeover(label, grace, _TAKEOVER_MARGIN)
        got = False
        try:
            while time.time() < req["expires"]:
                if lock.try_acquire(label):
                    got = True
                    break
                await asyncio.sleep(0.1)
        finally:
            lock.withdraw_request(req["nonce"])
        if not got:
            got = lock.try_acquire(label)       # it may have let go right at the end
        if got:
            await self.go_active()
            self.pinned = True
            return {"machine": self.name, "active": True, "action": "taken", "forced": True,
                    "from": holder, "connected": self.cm.connected.is_set(), "dos": self.cm.hello}
        now = lock.read_holder()
        pid = (now or {}).get("pid")
        return {"machine": self.name, "active": False, "action": "blocked", "forced": True,
                "held_by": now,
                "note": (f"{_describe_holder(now)} did not let go within "
                         f"{grace + _TAKEOVER_MARGIN:.0f}s. An owner always finishes a "
                         "write (file_write, mem_write, update_agent, bootstrap_agent) "
                         "before yielding, and a hung bridge, or one from before forced "
                         "takeover existed, never yields. Retry later, or end that process"
                         + (f", pid {pid}." if pid else "."))}


_machines: dict[str, Machine] = {}
_state: dict = {"started": False, "cm": None}   # "cm": a single injected link (tests, embedding)


def parse_endpoint(text: str, baud: int = 115200) -> dict:
    """'tcp:HOST:PORT', 'HOST:PORT', 'listen:[HOST:]PORT' (wait for COMRADE /connect),
    'rfc2217:HOST:PORT' (a serial server whose speed can be changed: RFC 2217, as ser2net speaks it),
    'serial:DEVICE[@BAUD]' or a device path ('/dev/ttyUSB0', 'COM3'), or a screen channel (screens/: '86box:SOCKET',
    'qemu:SOCKET', 'x11:DISPLAY/WINDOW', 'screen:SOCKET'). Joined with + for a machine with several.
    'line:HOST:PORT' is a serial line that is reached over TCP (an emulator's COM1 behind a local port): the same as
    tcp: by itself, and the serial one of two routes ('tcp:HOST:PORT+line:HOST:PORT')."""
    t = text.strip()
    parts = [x.strip() for x in t.split("+")]
    seen = [x for x in parts if screens.is_screen(x)]
    if seen:
        if len(seen) > 1:
            raise ValueError(f"can't read endpoint {text!r}: a machine has one screen channel")
        rest = [x for x in parts if x is not seen[0]]
        agent = parse_endpoint("+".join(rest), baud) if rest else {"transport": "none"}
        return {**agent, "screen": screens.parse(seen[0])}
    if "+" in t:
        # Two routes to one machine: a network one (tcp:, listen:) and a serial line (serial:, rfc2217:).
        specs = [parse_endpoint(x, baud) for x in t.split("+")]
        net = [x for x in specs if x["transport"] in ("tcp", "listen")]
        ser = [x for x in specs if x["transport"] in ("serial", "rfc2217") or x.get("line")]
        net = [x for x in net if not x.get("line")]
        if len(specs) != 2 or len(net) != 1 or len(ser) != 1:
            raise ValueError(f"can't read endpoint {text!r}: two routes are one network endpoint (tcp:, listen:) "
                             "and one serial line (serial:, rfc2217:, line:), joined with +")
        return {"transport": "dual", "routes": [net[0], ser[0]]}
    if t.startswith("listen:"):
        host, _, port = t[7:].rpartition(":")
        if not port.isdigit():
            raise ValueError(f"can't read endpoint {text!r}: use listen:[HOST:]PORT")
        return {"transport": "listen", "host": host.strip("[]") or "0.0.0.0", "port": int(port)}
    if t.startswith("line:"):
        return {**parse_endpoint("tcp:" + t[5:], baud), "line": True}
    rfc = t.startswith("rfc2217:") or t.startswith("rfc2217://")
    if rfc:
        t = t.split(":", 1)[1].lstrip("/")
    elif t.startswith("tcp:"):
        t = t[4:]
    elif t.startswith("serial:") or t.startswith("/dev/") or t.upper().startswith("COM"):
        dev = t[7:] if t.startswith("serial:") else t
        if "@" in dev:
            dev, b = dev.rsplit("@", 1)
            baud = int(b)
        return {"transport": "serial", "device": dev, "baud": baud}
    host, _, port = t.rpartition(":")
    if not host or not port.isdigit():
        raise ValueError(f"can't read endpoint {text!r}: use tcp:HOST:PORT or serial:DEVICE[@BAUD]")
    return {"transport": "rfc2217" if rfc else "tcp", "host": host.strip("[]"), "port": int(port)}


def _machine(machine: str | None = None) -> Machine:
    if not _state["started"]:
        raise RuntimeError("bridge not started")
    if machine is None:
        if len(_machines) == 1:
            return next(iter(_machines.values()))
        if not _machines:
            raise RuntimeError("no machines: add one with machine_add")
        raise ValueError("several machines are configured; say which with machine=… "
                         f"(one of: {', '.join(sorted(_machines))})")
    m = _machines.get(machine)
    if m is None:
        raise ValueError(f"no machine named {machine!r} (have: {', '.join(sorted(_machines)) or 'none'})")
    return m


def _cm(machine: str | None = None) -> ConnectionManager:
    """The connection for a tool that drives the box -- refused (PARKED) when
    another session owns that machine's link."""
    if machine is None and _state.get("cm") is not None:
        return _state["cm"]
    return _machine(machine).gate()


def _screen(machine: str | None = None) -> look_mod.Channel | None:
    """The machine's screen channel, if it has one -- refused (PARKED) like _cm."""
    if machine is None and _state.get("cm") is not None:
        return None
    m = _machine(machine)
    m.gate()
    return m.best_screen()


# Tools that look at the screen, type or use the mouse: before one runs, the agent is asked whether Windows is there.
_SCREEN_TOOLS = frozenset({"status", "screen_read", "keys_send", "key_down", "key_up", "screen_step", "screenshot",
                           "mouse_move", "mouse_click", "windows_list", "window_controls", "window_wait", "script_run",
                           "windows_network", "triggers_arm", "triggers_list", "triggers_disarm"})


async def _windows(m: Machine) -> None:
    """While Windows runs in 386 enhanced mode with COMRADE's device in it, the agent's own screen and keyboard are
    the system VM's, which nobody sees: the machine then gets a screen channel through the device (screens/winagent.py).
    It comes before a channel the machine was given (an emulator's own, an IP KVM), which stays behind it for when the
    device doesn't answer (Machine.best_screen). One PING tells (its HELLO says how Windows stands)."""
    if not m.routes or not m.cm.connected.is_set():
        m.win = None
        return
    try:
        there = ((await m.cm.probe()).get("windows") or {}).get("device")
    except (OSError, TimeoutError, asyncio.TimeoutError, protocol.ProtocolError):
        return                                  # the tool itself says what is wrong with the link
    if not there:
        m.win = None
    elif m.win is None:
        m.win = look_mod.Channel(WinAgent(m.cm, asyncio.get_running_loop()), "windows (through COMRADE's device)")


def _need_screen(machine: str | None = None) -> look_mod.Channel:
    ch = _screen(machine)
    if ch is None:
        raise RuntimeError("this machine has no screen channel: screen_attach adds one")
    return ch


class _Listing:
    """--machines-from: a command that prints the machines there are now, one NAME=ENDPOINT a line, for a host where
    they come and go (emulators in a sandbox). It is run when a tool needs to know, not all the time."""

    def __init__(self):
        self.at = 0.0
        self.lock = asyncio.Lock()

    async def refresh(self, age: float = 0.0) -> None:
        cmd = CONFIG.get("machines_from")
        if not cmd or time.monotonic() - self.at < age:
            return
        async with self.lock:
            if time.monotonic() - self.at < age:
                return
            try:
                p = await asyncio.create_subprocess_shell(
                    cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE)
                try:
                    out, _ = await asyncio.wait_for(p.communicate(), 10)
                except asyncio.TimeoutError:
                    p.kill()
                    raise
                if p.returncode:
                    raise RuntimeError(f"exit code {p.returncode}")
            except Exception as exc:  # noqa: BLE001 -- what is known already stays
                log.warning("--machines-from gave no list: %s", exc or type(exc).__name__)
                return
            finally:
                self.at = time.monotonic()
            await self._take_over(out.decode(errors="replace"))

    @staticmethod
    async def _take_over(text: str) -> None:
        there = {}
        for line in text.splitlines():
            name, sep, endpoint = line.strip().partition("=")
            if sep and name.strip() and endpoint.strip():
                there[name.strip()] = endpoint.strip()
        for name, m in list(_machines.items()):
            if m.listed and there.get(name) != m.listed and not m.inflight:     # gone, or somewhere else now
                del _machines[name]
                await m.stop()
        for name, endpoint in there.items():
            if name not in _machines:
                try:
                    _machines[name] = Machine(name, parse_endpoint(endpoint, CONFIG.get("baud", 115200)), listed=endpoint)
                except ValueError as exc:
                    log.warning("--machines-from: %s: %s", name, exc)


_listing: _Listing | None = None


async def _look_for_machines(age: float = 0.0) -> None:
    if _listing is not None:
        await _listing.refresh(age)


def _box_op(critical: bool = False, patience: float = _BUSY_WAIT):
    """Mark a tool as driving the box.  While it runs it counts as in flight on
    its machine, so a forced takeover lets it finish within the requester's
    grace period.  A critical tool (a write) always finishes before the link is
    handed over: a write cut in half can leave a stub over a good file.
    On a listed machine it also takes the link first (see Machine.use)."""
    def deco(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            if _state.get("cm") is None:
                await _look_for_machines(_LIST_AGE)
            try:
                m = None if _state.get("cm") is not None else _machine(kwargs.get("machine"))
            except Exception:                   # noqa: BLE001 -- the tool reports it
                m = None
            if m is None:
                return await fn(*args, **kwargs)
            m.inflight += 1
            if critical:
                m.critical += 1
            epoch = m.epoch
            try:
                await m.use(patience)
                epoch = m.epoch
                await m.know()
                if fn.__name__ in _SCREEN_TOOLS:
                    await _windows(m)
                return await fn(*args, **kwargs)
            except Exception as exc:
                pre = m.preempted_by
                if pre and m.epoch != epoch:
                    raise RuntimeError(
                        f"the DOS link to {m.name!r} was taken by force by {_who(pre)} "
                        f"while {fn.__name__} was running; this session is now "
                        f"PARKED for it. Cause: {exc}") from exc
                note = _older(m.cm, exc)
                if note and note not in str(exc):
                    raise RuntimeError(f"{exc}. Likely why: {note}") from exc
                raise
            finally:
                m.inflight -= 1
                if critical:
                    m.critical -= 1
                m.used()
        return wrapper
    return deco


async def _add_machine(name: str, spec: dict, want: str | None = None) -> Machine:
    if name in _machines:
        raise ValueError(f"there is already a machine named {name!r}")
    m = Machine(name, spec)
    _machines[name] = m
    await m.start(want)
    return m


def bundled_exe() -> str | None:
    """COMRADE.EXE that ships with this bridge: $COMRADE_EXE, else dist/ next to the package,
    else dist/ in the working directory."""
    here = os.path.dirname(os.path.abspath(__file__))
    for cand in (os.environ.get("COMRADE_EXE"),
                 os.path.join(os.path.dirname(here), "dist", "COMRADE.EXE"),
                 os.path.join(here, "dist", "COMRADE.EXE"),
                 os.path.join(os.getcwd(), "dist", "COMRADE.EXE")):
        if cand and os.path.isfile(cand):
            return cand
    return None


def _build(cm) -> dict | None:
    """The machine's COMRADE beside the copy here (buildstamp.build); None before it has said HELLO."""
    return buildstamp.build((getattr(cm, "hello", None) or {}).get("machine"))


def _older(cm, exc: Exception) -> str | None:
    """A sentence to add to a refusal when the machine's COMRADE is older than the one here: a request it does
    not know is answered "bad arguments" (status 4), which says nothing of why."""
    code = getattr(exc, "code", None)
    cause = getattr(exc, "__cause__", None)
    if code is None and cause is not None:
        code = getattr(cause, "code", None)
    if code != int(protocol.Status.BAD_ARGS):
        return None
    try:
        return buildstamp.older_note((getattr(cm, "hello", None) or {}).get("machine"))
    except Exception:                               # noqa: BLE001 -- never in the way of the error itself
        return None


def _health_snapshot() -> dict:
    out = {}
    for name, m in sorted(_machines.items()):
        if not m.routes:
            continue
        h = m.health()
        b = _build(m.cm) if m.active else None
        if b:
            h = dict(h, build=b)
        out[name] = h
    return out


def _write_health(path: str, snap: dict) -> None:
    """{"at": now, "machines": {name: Machine.health()}} to `path`, whole or not at all (a rename)."""
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"at": round(time.time(), 1), "machines": snap}, f, separators=(",", ":"))
        os.replace(tmp, path)
    except OSError as exc:
        log.debug("health file %s: %s", path, exc)
        try:
            os.unlink(tmp)
        except OSError:
            pass


async def _health_file_loop(path: str, every: float = 1.0) -> None:
    """COMRADE_HEALTH_FILE: every machine's health where a host program can read it without calling a tool.
    Written when something changed, once a second at most, and at least every 30 s so its age says the bridge
    is alive; removed when the bridge stops."""
    last, last_at = None, 0.0
    try:
        while True:
            snap = _health_snapshot()
            if snap != last or time.monotonic() - last_at >= 30.0:
                _write_health(path, snap)
                last, last_at = snap, time.monotonic()
            await asyncio.sleep(every)
    except asyncio.CancelledError:
        pass
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


@asynccontextmanager
async def _lifespan(_server: FastMCP):
    _state["started"] = True
    specs = dict(MACHINES)
    if not specs and not CONFIG.get("no_default"):
        specs[DEFAULT_NAME] = {k: CONFIG[k] for k in ("transport", "host", "port", "device", "baud")}
    for name, spec in specs.items():
        await _add_machine(name, spec)
    global _listing
    _listing = _Listing() if CONFIG.get("machines_from") else None
    await _look_for_machines()
    health_path = os.environ.get("COMRADE_HEALTH_FILE", "").strip()
    health_task = asyncio.create_task(_health_file_loop(health_path)) if health_path else None
    try:
        yield {"machines": _machines}
    finally:
        if health_task is not None:
            health_task.cancel()
            try:
                await health_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        for m in list(_machines.values()):
            await m.stop()
        _machines.clear()
        _listing = None
        _state["started"] = False


MachineArg = Annotated[str | None, Field(
    description="Which machine (a name from machines_list). Leave out when only one is connected.")]


mcp = FastMCP("comrade", lifespan=_lifespan)


@mcp.tool(name="status",
          description="Connection status to the machine (DOS, Windows 3.1 or 95, Windows NT) plus its HELLO info "
                      "(screen size, protocol version, machine). Includes a "
                      "round-trip ping when connected. `channels` says how the "
                      "machine is reached (network, serial, screen), and `screen` whether its "
                      "screen channel answers; for an IBM midrange system whether its terminal has a session and its keyboard is "
                      "locked. `build` is which COMRADE the machine runs (source commit, when "
                      "it was built) beside the copy this bridge has ($COMRADE_EXE): `older: true` means the "
                      "machine's was built before the one here, so newer requests are refused there until the "
                      "new file is copied on and COMRADE restarted (`note` says it in a sentence).")
@_box_op(patience=_PEEK_WAIT)
async def status(machine: MachineArg = None) -> dict:
    if machine is None and _state.get("cm") is not None:
        cm, m = _state["cm"], None
    else:
        m = _machine(machine)
        cm = m.cm
    st = cm.status()
    if m is None and _build(cm):
        st["build"] = _build(cm)
    if m is not None:
        st["channels"] = m.channels()
        st["health"] = m.health()
        if m.active and _build(cm):
            st["build"] = _build(cm)
        if m.best_screen() is not None:
            st["screen"] = m.best_screen().status()
    if m is not None and m.lock is not None:
        st.update(m.link_info())
        if not m.active:                  # parked: can't ping a cable we don't own
            st["note"] = ("this session is PARKED for this machine -- link_toggle takes "
                          "the DOS link when it's free; force=True takes it from the holder")
            return st
    win = (st.get("dos") or {}).get("windows") or {}
    if win.get("mode") == "nt-kernel":              # Windows NT: only COMRADE's kernel driver is on the line
        st["note"] = ("Windows NT's kernel driver alone answers" + (", from inside a STOP (a blue screen)" if win.get("stopped")
                      else ", with Windows HELD at its start" if win.get("held") else
                      ": Windows is still starting, or its COMRADE service isn't running") +
                      ". What works: nt_status, nt_drivers, nt_registry, nt_hold, mem_read / mem_write, io_in / "
                      "io_out, file_read / file_write (a path, or \\SystemRoot\\...), reboot.")
    last = getattr(cm, "nt_stop", None) if st.get("connected") else None    # (a machine with only a screen has no link to ask)
    if last:
        st["last_stop"] = {"text": last.get("text"), "seconds_ago": round(time.time() - last.get("at", 0))}
    if st["connected"]:
        try:
            st["rtt_ms"] = round(await cm.ping(timeout=5), 1)
        except Exception as exc:  # noqa: BLE001
            st["rtt_ms"] = None
            st["ping_error"] = str(exc)
    if m is not None and m.is_terminal():
        st.update(await m.terminal_status())
    elif m is not None and m.screen is not None:
        st["screen"] = await m.screen.probe()
    return st


def _nt(machine) -> ConnectionManager:
    """The machine's link, if it is a Windows NT one (the service, or its kernel driver alone)."""
    cm = _cm(machine)
    if isinstance(cm, NoAgent):
        cm.refuse()
    mode = ((cm.hello or {}).get("windows") or {}).get("mode")
    if mode not in ("nt", "nt-kernel"):
        raise RuntimeError("this is for Windows NT 4 / 2000 / XP with COMRADE's NT agent (COMRADNT): this machine "
                           f"says it is {mode or 'plain DOS'}")
    return cm


async def _nt_ask(cm, op, payload: bytes = b"", timeout: float | None = None) -> bytes:
    try:
        _op, p = await cm.request(op, payload, timeout=timeout)
    except protocol.DosError as exc:
        if exc.code == protocol.Status.ACCESS_DENIED:
            raise RuntimeError("COMRADE's kernel driver isn't there on this machine (COMRADNT.SYS not loaded, or the "
                               "service runs with /nodriver)") from exc
        raise RuntimeError("this machine's COMRADNT is older than this request: copy the new COMRADNT.EXE and "
                           f"COMRADNT.SYS onto it and install again ({exc})") from exc
    return p


@mcp.tool(name="nt_status",
          description="Windows NT 4 / 2000 / XP: how COMRADE's kernel driver stands. The driver is loaded at boot, "
                      "before any disk driver, and keeps the serial line itself: `answering` says who is on the line "
                      "now: 'service' (Windows is up: every tool works), 'kernel driver' (Windows is still starting, "
                      "or never gets as far as the service, or the service is stopped: only status, memory, ports, "
                      "files, nt_drivers, nt_registry, nt_hold and reboot work), or 'kernel driver, Windows STOPPED' "
                      "(a blue screen, held for up to ten minutes while this bridge is connected: `stop` has the code, its four "
                      "parameters, its name and the driver the "
                      "parameters point into; the driver answers from inside the stop: mem_read above 0x80000000, "
                      "io_in / io_out, nt_drivers, and reboot or nt_hold release). `last_stop` is the last blue "
                      "screen this bridge was told of, also after the machine restarted. `up_s` is the time since "
                      "the driver started (seconds into Windows' start).")
@_box_op()
async def nt_status(machine: MachineArg = None) -> dict:
    cm = _nt(machine)
    hello = await cm.probe()
    win = hello.get("windows") or {}
    info = protocol.unpack_nt_info(await _nt_ask(cm, protocol.Op.NT_INFO))
    out = {"answering": ("kernel driver, Windows STOPPED" if info["stopped"] else
                         "kernel driver, Windows HELD at its start" if info["held"] else
                         "kernel driver, Windows is shutting down" if info.get("shutting_down") and win.get("mode") == "nt-kernel" else
                         "kernel driver" if win.get("mode") == "nt-kernel" else "service"),
           "windows": info["version"], "build": info["build"], "up_s": round(info["up_ms"] / 1000.0, 1),
           "modules_loaded": info["modules"], "driver_has_serial": info["driver_has_serial"],
           "serial": {"port": f"0x{info['port']:X}", "irq": info["irq"], "baud": info["baud"],
                      "by_interrupt": info["serial_by_interrupt"], "bytes_lost": info["bytes_lost"]}
                     if info["driver_has_serial"] else None,
           "stop_wait_s": info["stop_wait_s"]}
    if not info["driver_has_serial"]:
        out["note"] = ("the driver doesn't have the serial port: it wasn't loaded at boot (installed since the last "
                       "restart, or with /noboot, or without /COMn), so nothing answers before the service runs")
    stop = info.get("stop") or None
    if stop:
        out["stop"] = await _stop_owner(cm, stop)
    last = getattr(cm, "nt_stop", None)
    if last:
        out["last_stop"] = {k: last[k] for k in ("text", "name", "code", "params") if k in last}
        out["last_stop"]["seconds_ago"] = round(time.time() - last.get("at", time.time()))
        out["last_stop"]["up_s"] = round(last.get("up_ms", 0) / 1000.0, 1)
    return out


async def _nt_modules(cm) -> list:
    out, start = [], 0
    while True:
        part, more = protocol.unpack_nt_mods(await _nt_ask(cm, protocol.Op.NT_MODS, protocol.pack_nt_mods(start)))
        out += part
        start += len(part)
        if not more or not part:
            return out


async def _stop_owner(cm, stop: dict) -> dict:
    """A stop with the modules its parameters point into (the faulting driver is usually one of them)."""
    out = dict(stop)
    try:
        mods = await _nt_modules(cm)
    except Exception:                               # noqa: BLE001 -- the stop is told without them
        return out
    hits = []
    for v in stop.get("params", []):
        for m in mods:
            if m["base"] <= v < m["base"] + m["size"]:
                hits.append(f"0x{v:08X} is in {m['name']} (+0x{v - m['base']:X})")
    if hits:
        out["points_into"] = hits
    return out


@mcp.tool(name="nt_drivers",
          description="Windows NT 4 / 2000 / XP: what the kernel has loaded, in the order it loaded it (the kernel, "
                      "the HAL, then every driver): name, base address, size. During Windows' start the list grows: "
                      "the last entries are where the start has got to, and a start that hangs or stops shows its "
                      "last driver here. Works with the kernel driver alone and inside a stop (the list as it was). "
                      "`find` keeps only names that contain it. To keep a driver from loading next time: "
                      "nt_registry set HKLM\\SYSTEM\\CurrentControlSet\\Services\\NAME, value Start, dword 4.")
@_box_op()
async def nt_drivers(find: Annotated[str, Field(description="Only names containing this")] = "",
                     machine: MachineArg = None) -> dict:
    cm = _nt(machine)
    mods = await _nt_modules(cm)
    rows = [{"n": i + 1, "name": m["name"], "base": f"0x{m['base']:08X}", "size": f"0x{m['size']:X}"}
            for i, m in enumerate(mods) if find.lower() in m["name"].lower()]
    return {"count": len(mods), "drivers": rows}


@mcp.tool(name="nt_registry",
          description="Windows NT 4 / 2000 / XP: read and change the registry through COMRADE's kernel driver, also "
                      "before Windows is up (the SYSTEM hive is there from the first moment; SOFTWARE and the users' "
                      "come later). action: 'get' a value; 'list' a key's subkeys and values; 'set' a value (kind: "
                      "dword, string, expand_string, multi_string, binary as hex; create=true makes the key); "
                      "'delete' a value. key: HKLM\\SYSTEM\\CurrentControlSet\\Services\\Foo (or HKU\\...). "
                      "The usual repair: a driver or service that stops Windows is turned off with action='set', "
                      "name='Start', kind='dword', value=4 (0 boot, 1 system, 2 automatic, 3 on demand, 4 disabled) "
                      "under its Services key, then reboot. Changing the wrong value here can keep Windows from "
                      "starting: read before you write, and say what you change.")
@_box_op()
async def nt_registry(action: Annotated[Literal["get", "list", "set", "delete"], Field(description="What to do")],
                      key: Annotated[str, Field(description="The key: HKLM\\... or HKU\\...")],
                      name: Annotated[str, Field(description="The value's name ('' is the key's default value)")] = "",
                      kind: Annotated[str, Field(description="set: dword, string, expand_string, multi_string, binary")] = "dword",
                      value: Annotated[Any, Field(description="set: the number, text, list of texts, or hex")] = None,
                      create: Annotated[bool, Field(description="set: make the key if it isn't there")] = False,
                      machine: MachineArg = None) -> dict:
    cm = _nt(machine)
    try:
        if action == "get":
            p = await _nt_ask(cm, protocol.Op.NT_REG, protocol.pack_nt_reg_get(key, name))
            return {"key": key, "name": name, **protocol.unpack_nt_reg_get(p)}
        if action == "delete":
            protocol._win_status(await _nt_ask(cm, protocol.Op.NT_REG, protocol.pack_nt_reg_delete(key, name)), "NT_REG")
            return {"key": key, "name": name, "deleted": True}
        if action == "set":
            if value is None:
                raise ValueError("set needs a value")
            type_, data = protocol.reg_data(kind, value)
            before = None
            try:
                before = protocol.unpack_nt_reg_get(await _nt_ask(cm, protocol.Op.NT_REG, protocol.pack_nt_reg_get(key, name)))
            except protocol.DosError:
                pass
            protocol._win_status(await _nt_ask(cm, protocol.Op.NT_REG, protocol.pack_nt_reg_set(key, name, type_, data, create)),
                                 "NT_REG")
            after = protocol.unpack_nt_reg_get(await _nt_ask(cm, protocol.Op.NT_REG, protocol.pack_nt_reg_get(key, name)))
            return {"key": key, "name": name, "was": before and before["value"], "now": after["value"],
                    "type": after["type"]}
        keys, values = [], []
        for i in range(2000):
            k = protocol.unpack_nt_reg_key(await _nt_ask(cm, protocol.Op.NT_REG, protocol.pack_nt_reg_key(key, i)))
            if k is None:
                break
            keys.append(k)
        for i in range(500):
            v = protocol.unpack_nt_reg_value(await _nt_ask(cm, protocol.Op.NT_REG, protocol.pack_nt_reg_value(key, i)))
            if v is None:
                break
            values.append(v)
        return {"key": key, "keys": keys, "values": values}
    except protocol.DosError as exc:
        why = {protocol.Status.NOT_FOUND: "there is no such key or value", protocol.Status.ACCESS_DENIED: "Windows refused it (or Windows "
               "has stopped: the registry can't be reached from inside a stop)", protocol.Status.BAD_ARGS: "the key's name "
               "isn't one (HKLM\\... or HKU\\...)"}.get(exc.code, str(exc))
        raise RuntimeError(f"nt_registry {action} {key}\\{name}: {why}") from exc


@mcp.tool(name="nt_hold",
          description="Windows NT 4 / 2000 / XP, with COMRADE's kernel driver on the serial line: hold Windows or let "
                      "it go on. action 'release': from a stop (a blue screen) the driver keeps Windows there while "
                      "this bridge talks to it; release lets Windows finish (its memory dump, its restart if it is "
                      "set to restart). From a hold, Windows' start goes on. action 'catch': hold Windows at the very "
                      "beginning of its NEXT start, before any later driver has run: call reboot first (or have the "
                      "machine restart), then this; it asks every 100 ms for up to wait_s and comes back when the "
                      "driver holds. While held: nt_registry (turn the driver that stops Windows off), nt_drivers, "
                      "files under \\SystemRoot\\..., memory; then nt_hold release. This is how a machine that "
                      "stops at every start is repaired. action 'stop_wait': how many seconds a stop waits for "
                      "this bridge's next request before Windows goes on by itself (seconds; default 20). "
                      "action 'status': held or stopped. action 'crash_test': stop Windows on purpose (a blue "
                      "screen, code 0xDEADDEAD), to see the stop reported and answered: whatever is open in "
                      "Windows is lost, so only on a machine where that is fine.")
@_box_op(patience=200.0)
async def nt_hold(action: Annotated[Literal["status", "release", "catch", "stop_wait", "crash_test"], Field(description="What to do")] = "status",
                  wait_s: Annotated[float, Field(description="catch: how long to go on asking")] = 120.0,
                  seconds: Annotated[int, Field(description="stop_wait: seconds")] = 20,
                  machine: MachineArg = None) -> dict:
    cm = _cm(machine)
    if action == "catch":
        t0 = time.monotonic()
        while time.monotonic() - t0 < max(1.0, min(float(wait_s), 180.0)):
            try:
                _op, p = await cm.request(protocol.Op.NT_HOLD, b"\x01", timeout=0.15, _liveness=True)
            except (TimeoutError, asyncio.TimeoutError, protocol.DosError, ConnectionError):
                await asyncio.sleep(0.02)
                continue
            st = protocol.unpack_nt_hold(p)
            if st["held"]:
                return {"held": True, "after_s": round(time.monotonic() - t0, 1),
                        "note": "Windows is held at the start of its start. nt_hold release lets it go on."}
            await asyncio.sleep(0.1)                # Windows is running (not restarted yet, or already past it)
        return {"held": False, "note": "the machine didn't come by its start in that time (did it restart? is the "
                                       "driver loaded at boot? nt_status tells)"}
    cm = _nt(machine)
    if action == "crash_test":                      # Windows is stopped on purpose: what is open in it is lost
        cm.drop_events()
        try:
            await cm.request(protocol.Op.NT_HOLD, b"\x09STOP", timeout=3.0, _liveness=True)
        except (TimeoutError, asyncio.TimeoutError, protocol.DosError):
            pass
        for _ in range(100):
            if getattr(cm, "nt_stop", None) and time.time() - cm.nt_stop.get("at", 0) < 30:
                return {"stopped": True, "stop": cm.nt_stop.get("text"),
                        "note": "Windows is stopped and the driver answers from inside the stop: nt_status, then "
                                "nt_hold release (Windows goes on to its dump and restart) or reboot."}
            await asyncio.sleep(0.1)
        return {"stopped": False, "note": "no stop was told of: is the driver loaded at boot with the serial port (nt_status)?"}
    payload = {"status": b"\x00", "release": b"\x02"}.get(action) or struct.pack("<BH", 3, max(1, min(int(seconds), 3600)))
    return protocol.unpack_nt_hold(await _nt_ask(cm, protocol.Op.NT_HOLD, payload))


@mcp.tool(name="machines_list",
          description="List the machines this bridge is connected to (or trying to reach): name, "
                      "endpoint, and mode -- 'comrade' (COMRADE.EXE answering: every tool works), "
                      "'console' (a plain DOS prompt is on the line after CTTY COMx: use "
                      "bootstrap_agent to install and start COMRADE), or 'waiting' (nothing "
                      "answering yet), or 'parked' (another session owns that machine's link: "
                      "see link_toggle), or 'screen' (a screen channel only, no agent), or 'terminal' (an IBM midrange system, AS/400 or "
                      "System/38: work it with the screen tool; `system` is its model and `health` whether it is up). `channels` lists "
                      "how each is reached: network, serial, screen; `build` which COMRADE each runs and "
                      "whether it is older than the copy here (see status). Pass a name as `machine` to the "
                      "other tools.")
async def machines_list() -> dict:
    if not _state["started"]:
        raise RuntimeError("bridge not started")
    await _look_for_machines()
    listed = [m for m in _machines.values() if m.listed and m.routes]
    await asyncio.gather(*(m.use(_PEEK_WAIT) for m in listed))      # to see which have COMRADE answering
    for m in listed:
        m.used()
    out = []
    for name, m in sorted(_machines.items()):
        st = m.cm.status()
        st.update(name=name, endpoint=m.endpoint(), channels=m.channels(), **m.link_info())
        st["health"] = m.health()
        if m.active and _build(m.cm):
            st["build"] = _build(m.cm)
        if m.screen is not None:
            await m.know()
            st["screen"] = m.screen.status()
        if m.is_terminal():
            st.update(m.cm.status())
            st.update(await m.terminal_status())
        if not m.active and (m.routes or not m.listed):
            st["mode"] = "parked"
        out.append(st)
    return {"machines": out}


@mcp.tool(name="machine_add",
          description="Connect to another machine. endpoint is tcp:HOST:PORT (an emulator's COM "
                      "port, a ser2net/Wi-Fi serial relay, an agent started with COMRADE /listen PORT), "
                      "listen:[HOST:]PORT (wait for an agent started with COMRADE /connect), rfc2217:HOST:PORT "
                      "(a serial server whose speed can be changed, e.g. ser2net) or "
                      "serial:DEVICE[@BAUD] (e.g. serial:/dev/ttyUSB0@115200), or a network endpoint and a serial line joined "
                      "with + for one machine with two routes (e.g. listen:2001+serial:/dev/ttyUSB0@115200: requests "
                      "go over the network while it answers, and on the serial line when it doesn't). A screen "
                      "channel (the machine's picture, keyboard and mouse from outside: 86box:SOCKET, qemu:SOCKET, "
                      "x11:DISPLAY/WINDOW or screen:SOCKET, see screen_attach) goes alone, for a machine without an agent, or "
                      "joined with + to the others. The link comes up in the background and "
                      "reconnects by itself; check it with machines_list. If another session "
                      "owns that link, the machine is added parked (see link_toggle).")
async def machine_add(name: str, endpoint: str) -> dict:
    if not _state["started"]:
        raise RuntimeError("bridge not started")
    await _look_for_machines()
    name = name.strip()
    if not name or len(name) > 40:
        raise ValueError("give the machine a short name")
    spec = parse_endpoint(endpoint, CONFIG.get("baud", 115200))
    m = await _add_machine(name, spec, "auto")
    if m.active:
        await asyncio.sleep(0.5)      # let a quick HELLO or DOS prompt arrive before reporting
    st = m.cm.status()
    st.update(name=name, endpoint=m.endpoint(), channels=m.channels(), **m.link_info())
    if m.screen is not None:
        st["screen"] = await m.screen.probe() if m.active else m.screen.status()
        if m.is_terminal():
            st.update(m.cm.status())
            st.update(await m.terminal_status())
    return st


@mcp.tool(name="screen_attach",
          description="Give a connected machine a screen channel: its picture, keyboard and mouse from outside, "
                      "so BIOS setup, boot menus, Windows and games can be seen and driven, agent or not. endpoint: "
                      "86box:SOCKET (86Box's --automation socket), qemu:SOCKET (QEMU's -monitor or -qmp socket), "
                      "x11:DISPLAY/WINDOW NAME (a window on an X display, e.g. x11::1/dosbox) or screen:SOCKET (a "
                      "program that offers a screen itself, such as the 5250 terminal of an IBM midrange system); SOCKET is a path or HOST:PORT. Replaces the one it has. For "
                      "a machine that has nothing else, use machine_add with this endpoint.")
@_box_op()
async def screen_attach(endpoint: str, machine: MachineArg = None) -> dict:
    m = _machine(machine)
    if not screens.is_screen(endpoint):
        raise ValueError(f"{endpoint!r} isn't a screen endpoint: use 86box:, qemu:, x11: or screen:")
    spec = screens.parse(endpoint)
    m.gate()
    old = m.screen
    m.set_screen(spec)
    m.spec = {**m.spec, "screen": spec}
    if old is not None:
        await old.close()
    return {"machine": m.name, "channels": m.channels(), "screen": await m.screen.probe()}


@mcp.tool(name="screen_detach",
          description="Take a machine's screen channel away; its agent link stays. (A machine that has only a "
                      "screen channel is let go with machine_remove.)")
@_box_op()
async def screen_detach(machine: MachineArg = None) -> dict:
    m = _machine(machine)
    m.gate()
    if m.screen is None:
        return {"machine": m.name, "action": "noop", "channels": m.channels()}
    if m.spec["transport"] == "none":
        raise ValueError(f"machine {m.name!r} has nothing but its screen channel: use machine_remove")
    ch, m.screen = m.screen, None
    m.spec = {k: v for k, v in m.spec.items() if k != "screen"}
    await ch.close()
    return {"machine": m.name, "action": "detached", "channels": m.channels()}


@mcp.tool(name="machine_remove",
          description="Disconnect from a machine and forget it (nothing on the DOS side changes).")
async def machine_remove(name: str) -> dict:
    m = _machines.pop(name, None)
    if m is None:
        raise ValueError(f"no machine named {name!r}")
    await m.stop()
    return {"removed": name}


@mcp.tool(name="link_status",
          description="Does THIS comrade session own the link to a DOS machine? Several "
                      "sessions (Claude/Codex windows, the IDE, the app) each run their own "
                      "bridge, but only one can drive a given machine at a time. Reports who "
                      "holds it if this session doesn't.")
async def link_status(machine: MachineArg = None) -> dict:
    m = _machine(machine)
    if m.lock is None:
        return {"machine": m.name, "managed": False, "active": True,
                "note": "link ownership not enabled for this machine"}
    out = {"machine": m.name, "managed": True, "active": m.active, "target": m.lock.target}
    if not m.active:
        out["held_by"] = m.lock.read_holder()
        if m.preempted_by:
            out["taken_by_force"] = m.preempted_by
    return out


@mcp.tool(name="link_toggle",
          description="Toggle whether THIS session owns the link to a DOS machine. If active, "
                      "RELEASE it so another session can take it. If parked, TAKE it when it's "
                      "free; when another session holds it, report who. With force=True a parked "
                      "session takes it from the holder: the holder gets up to `grace` seconds "
                      "(default 10) to finish its current tool call, always finishes a write "
                      "first, then hands over, and its own tools for that machine start "
                      "reporting PARKED. Force interrupts the other session's work, so use it "
                      "when the user asks for the link or the holder is idle. force=True on a "
                      "session that already owns the link changes nothing.")
async def link_toggle(machine: MachineArg = None, force: bool = False, grace: float = 10.0) -> dict:
    m = _machine(machine)
    if m.lock is None:
        return {"machine": m.name, "managed": False, "active": True,
                "note": "link ownership not enabled for this machine"}
    if m.active and m.listed and not m.pinned:          # borrowed for a tool: now kept
        m.pinned = True
        return {"machine": m.name, "active": True, "action": "acquired",
                "connected": m.cm.connected.is_set(), "dos": m.cm.hello}
    if m.active:
        if force:
            return {"machine": m.name, "active": True, "action": "noop",
                    "note": "this session already owns the link"}
        await m.go_parked()
        return {"machine": m.name, "active": False, "action": "released",
                "note": "link freed; another session can take it now"}
    if m.lock.try_acquire(CONFIG.get("label", "")):
        await m.go_active()
        m.pinned = True
        return {"machine": m.name, "active": True, "action": "acquired",
                "connected": m.cm.connected.is_set(), "dos": m.cm.hello}
    holder = m.lock.read_holder()
    if force:
        return await m.force_take(holder, grace)
    return {"machine": m.name, "active": False, "action": "blocked", "held_by": holder,
            "note": _describe_holder(holder) +
                    " -- release it there first, or link_toggle with force=True takes it"}


@mcp.tool(name="link_release",
          description="Release the link to a DOS machine if THIS session holds it "
                      "(idempotent). Call it when you're done so another session can take it. "
                      "A no-op if this session is already parked for that machine.")
async def link_release(machine: MachineArg = None) -> dict:
    m = _machine(machine)
    if m.lock is None:
        return {"machine": m.name, "managed": False, "active": True,
                "note": "link ownership not enabled for this machine"}
    if not m.active:
        return {"machine": m.name, "active": False, "action": "noop", "note": "already parked"}
    await m.go_parked()
    return {"machine": m.name, "active": False, "action": "released"}


@mcp.tool(name="bootstrap_agent",
          description="Install and start COMRADE.EXE on a DOS machine that only has a plain DOS "
                      "prompt on its serial port -- no disk or network access needed. First, on "
                      "the DOS machine: CTTY COM1 (its port; DOS runs it at 2400 baud unless MODE set "
                      "another speed: pass that as `baud`, and the bridge's link must be at it too). "
                      "machines_list then shows the machine in 'console' mode. By default "
                      "(method='auto') it sends a ~2.4 KB printable loader with COPY COMn (DOS reads "
                      "the port itself: no DEBUG needed, and it works on real MS-DOS, where COPY CON "
                      "reads the keyboard; ~10 s at 2400), runs it, and sends the EXE to it in checked "
                      "blocks. With `speed` (e.g. 115200) and a link whose speed can be changed (a "
                      "serial port, or rfc2217:HOST:PORT) the loader moves the PC's port to that speed "
                      "for the transfer (seconds instead of minutes), stepping down if blocks keep "
                      "failing; COMRADE then runs at the speed it ended at. If the loader can't run it "
                      "types the EXE in with DEBUG (slow), and without DEBUG it tries COPY CON "
                      "(method='loader' or 'debug' forces one). Then a batch file gives the console back "
                      "to the keyboard (CTTY CON) and loads COMRADE on the same port. Writes COMRADE.EXE "
                      "and CGO.BAT in `directory` (default: the current one), which must be writable.")
@_box_op(critical=True)
async def bootstrap_agent(machine: MachineArg = None, com: int = 1, directory: str = "",
                          agent_args: str = "", host_path: str | None = None,
                          window: int = 4, method: str = "auto", baud: int = 0, speed: int = 0) -> dict:
    cm = _cm(machine)
    m = _machine(machine)
    path = host_path or bundled_exe()
    if not path:
        raise RuntimeError("no COMRADE.EXE to install: build it (./build.sh) or set COMRADE_EXE")
    with open(path, "rb") as f:
        exe = f.read()
    if not 1 <= com <= 4:
        raise ValueError("com is 1-4")
    if method not in ("auto", "loader", "debug"):
        raise ValueError("method is auto, loader or debug")
    # The console's speed now: what the caller says, else a serial link's own, else DOS's default (2400).
    ssp = m.serial_spec()
    console = baud or (ssp["baud"] if ssp["transport"] == "serial" else 2400)
    can = cm.can_set_speed()
    if can and baud and ssp["transport"] == "rfc2217":
        await cm.set_speed(console)            # the far end follows the speed the caller says DOS is at
    args = agent_args
    if ssp["transport"] == "serial" and "/b" not in args.lower():
        args = f"{args} /B {ssp['baud']}".strip()    # keep the speed the bridge is using
    steps: list[str] = []
    result = await bootstrap_mod.bootstrap(cm, exe, com=com, agent_args=args, directory=directory,
                                           window=window, progress=steps.append, method=method,
                                           baud=console, speed=speed, set_speed=cm.set_speed if can else None)
    result["steps"] = steps
    try:
        h = await cm.file_hash(result["installed"])
        import zlib
        result["verified"] = (h.get("length") == len(exe) and h.get("crc32") == (zlib.crc32(exe) & 0xFFFFFFFF))
    except Exception as exc:  # noqa: BLE001 — verification is a bonus, the agent is already running
        result["verified"] = f"couldn't check ({exc})"
    return result


@mcp.tool(name="screen_read",
          description="Read the current DOS text screen (the painted 80x25 "
                      "window) and cursor. Use this for full-screen / TUI "
                      "programs (editors). For scrolling command output use "
                      "console_read instead. On a 5250 terminal (an IBM midrange system): its text, "
                      "the cursor and the keyboard's state, and the input fields with label and value.")
@_box_op()
async def screen_read(annotate_cursor: bool = False, include_cells: bool = False, machine: MachineArg = None) -> dict:
    cm = _cm(machine)
    ch = _screen(machine)
    if await _terminal(ch):
        form = await ch.call("form")
        out = terminal_mod.as_dict(form)
        if annotate_cursor:
            lines, (r, c) = [x.ljust(c0) for x in form["text"] for c0 in [form["cols"]]], form["cursor"]
            lines[r - 1] = lines[r - 1][:c - 1] + "\u2588" + lines[r - 1][c:]
            out["text"] = "\n".join(x.rstrip() for x in lines)
        if include_cells:
            out["attrs"] = form.get("attrs")
        return out
    in_windows = ch is not None and isinstance(ch.driver, WinAgent)     # the agent's own screen is the system VM's there
    if ch is not None and (in_windows or not cm.connected.is_set()):
        lines = await ch.call("text") if "text" in await ch.can() else None
        if lines is None:
            raise RuntimeError("Windows is showing graphics: use the screen tool, which gives the picture" if in_windows else
                               "no COMRADE agent answers, and the screen channel has no text to read now: "
                               "use the screen tool, which gives the picture")
        return {"rows": len(lines), "text": "\n".join(lines), "from": "screen"}
    payload = await cm.get_screen()
    view = screen.render(payload)
    return view.to_dict(include_cells=include_cells, annotate_cursor=annotate_cursor)


@mcp.tool(name="console_read",
          description="Read newly captured console output as a lossless text "
                      "stream. Pass since=next_seq from the previous call to "
                      "get only new output (start with since=0). This captures "
                      "fast-scrolling output (compilers, DIR, build logs) that "
                      "a screen snapshot would miss.")
@_box_op()
async def console_read(since: int = 0, max_bytes: int = 0, machine: MachineArg = None) -> dict:
    cm = _cm(machine)
    max_len = max_bytes if max_bytes > 0 else (cm.chunk_max or 1024)
    chunk = await cm.read_console(since, max_len)
    return console_mod.format_chunk(chunk)


# Keystrokes are injected in small, buffer-respecting batches at roughly a human
# typing rate, so we never dump more than the ~15-slot BIOS type-ahead buffer can
# hold (which silently drops keys, especially in hardware mode where INT 9 fills
# the buffer) and never outrun programs that process input per keypress. Tune via
# COMRADE_KEY_DELAY_MS (per-key ms) / COMRADE_KEY_BATCH (keys per frame).
_KEY_DELAY_MS = float(os.environ.get("COMRADE_KEY_DELAY_MS", "40"))
_KEY_BATCH = int(os.environ.get("COMRADE_KEY_BATCH", "4"))

# One typist per machine. Keystrokes go out in paced batches, so two tool calls typing at once (an agent's parallel
# run_command / keys_send calls) would interleave their batches in the type-ahead buffer: "DIR /W" then
# "Z:\CONFIG.COM" came out as "DIR Z:\C/W" and "ONFIG.COM". A run_command also keeps the machine until its output
# has gone idle, so the next command isn't typed into a running one.
_typing_locks: dict[int, asyncio.Lock] = {}


def _typing_lock(cm) -> asyncio.Lock:
    lock = _typing_locks.get(id(cm))
    if lock is None:
        lock = _typing_locks[id(cm)] = asyncio.Lock()
    return lock


@mcp.tool(name="keys_send",
          description="Inject keystrokes into the foreground DOS program. "
                      "Plain text is typed literally; use brace tokens for "
                      "special keys, e.g. {Enter} {Esc} {Tab} {Up} {F1} "
                      "{Ctrl+C}. Newlines map to Enter. method='bios' (default) "
                      "stuffs the BIOS type-ahead buffer (works for DOS/INT 16h "
                      "input); method='hardware' feeds raw make/break scancodes "
                      "to the keyboard controller (a real INT 9) so it also "
                      "reaches games and full-screen apps that bypass the BIOS. "
                      "Keys are paced at ~human speed in buffer-safe batches; pass "
                      "delay_ms to change the per-key rate (0 = send all at once). "
                      "On a machine with a screen channel the keys go in on its own "
                      "keyboard (via='auto'), which works everywhere -- BIOS setup, "
                      "Windows, before the agent runs -- and takes {Alt+N} {Ctrl+Alt+Del} "
                      "too; via='agent' or 'screen' picks one. To see what comes of the "
                      "keys in the same step, use the screen tool. On a 5250 terminal "
                      "(an IBM midrange system) the keys are its own: see the screen tool.")
@_box_op()
async def keys_send(keys: str, method: str = "bios",
                    delay_ms: float | None = None, via: str = "auto", machine: MachineArg = None) -> dict:
    cm = _cm(machine)
    ch = await _keyboard(machine, via, "keys")
    if await _terminal(ch):
        steps = terminal_mod.parse(keys)
        async with _typing_lock(cm):
            w = terminal_mod.Work(ch, _beat(machine))
            await w.look()
            try:
                await w.act({}, "", steps, time.monotonic() + terminal_mod.LIMIT)
            except terminal_mod._Stop as exc:
                raise RuntimeError(str(exc)) from exc
        return {"ok": True, "method": "terminal", "keys": len(steps), "keyboard": terminal_mod.says(w.form)}
    async with _typing_lock(cm):
        if ch is not None:
            st = strokes_mod.parse(keys)
            await ch.call("keys", st)
            return {"ok": True, "method": "screen", "keys": len(st)}
        return await _keys_send(cm, keys, method, delay_ms)


async def _terminal(ch: look_mod.Channel | None) -> bool:
    """Is this channel a terminal with input fields (a 5250)?"""
    return ch is not None and "fields" in await ch.can()


async def _keyboard(machine: str | None, via: str, what: str) -> look_mod.Channel | None:
    """The screen channel, when keys are to go through it; None for the agent."""
    if via not in ("auto", "agent", "screen"):
        raise ValueError("via is auto, agent or screen")
    ch = _need_screen(machine) if via == "screen" else _screen(machine) if via == "auto" else None
    if ch is None:
        return None
    if via == "auto" and what not in await ch.can() and _cm(machine).connected.is_set():
        return None
    await ch.need(what, "press keys" if what == "keys" else "hold a key down")
    return ch


async def _keys_send(cm, keys: str, method: str, delay_ms: float | None) -> dict:
    d = _KEY_DELAY_MS if delay_ms is None else float(delay_ms)
    if method == "hardware":
        key_seqs = keymap.to_scancode_keys(keys)
        sent = await cm.type_scancode_keys(key_seqs, d, _KEY_BATCH)
        return {"ok": True, "method": "hardware", "keys": len(key_seqs),
                "scancodes_sent": sent, "delay_ms": d}
    pairs = keymap.parse(keys)
    sent = await cm.type_pairs(pairs, d, _KEY_BATCH)
    return {"ok": True, "method": "bios", "pairs_parsed": len(pairs),
            "pairs_injected": sent, "delay_ms": d}


@mcp.tool(name="key_down",
          description="Press and HOLD a key down (hardware injection, no release) "
                      "-- for games / held keys. key is a name like 'Up', 'Left', "
                      "'Space', 'Ctrl', or a single character. Release it with "
                      "key_up. (8042 controller; needs the box to accept cmd 0xD2.) On a "
                      "machine with a screen channel it is held on that keyboard, unless "
                      "via='agent'.")
@_box_op()
async def key_down(key: str, via: str = "auto", machine: MachineArg = None) -> dict:
    cm = _cm(machine)
    ch = await _keyboard(machine, via, "hold")
    if ch is not None:
        for k in strokes_mod.name(key):
            await ch.call("key", k, True)
        return {"ok": True, "key": key, "event": "down", "method": "screen"}
    n = await cm.send_keys_raw(keymap.key_make(key))
    return {"ok": True, "key": key, "event": "down", "scancodes_sent": n}


@mcp.tool(name="key_up",
          description="Release a key previously held with key_down (hardware "
                      "injection). key as in key_down.")
@_box_op()
async def key_up(key: str, via: str = "auto", machine: MachineArg = None) -> dict:
    cm = _cm(machine)
    ch = await _keyboard(machine, via, "hold")
    if ch is not None:
        for k in reversed(strokes_mod.name(key)):
            await ch.call("key", k, False)
        return {"ok": True, "key": key, "event": "up", "method": "screen"}
    n = await cm.send_keys_raw(keymap.key_break(key))
    return {"ok": True, "key": key, "event": "up", "scancodes_sent": n}


# ---- the screen: press, wait, look, in one step ----------------------------------

async def _press(cm, ch, text: str, keys: str) -> None:
    if ch is not None:
        await ch.call("keys", strokes_mod.text(text) + strokes_mod.parse(keys))
    else:
        await cm.type_pairs(keymap.literal(text) + keymap.parse(keys), _KEY_DELAY_MS, _KEY_BATCH)


def _beat(machine: str | None):
    """While a tool waits: stop if the link is taken away, and give a sign of life every 5 s to a client that
    gives up on a quiet tool."""
    t0 = last = time.monotonic()

    async def beat():
        nonlocal last
        _cm(machine)
        if time.monotonic() - last >= 5:
            last = time.monotonic()
            try:
                await mcp.get_context().report_progress(round(last - t0))
            except Exception:  # noqa: BLE001 -- called outside a request, or the client doesn't want it
                pass
    return beat


def _picture(png: bytes) -> ImageContent:
    return ImageContent(type="image", mimeType="image/png", data=base64.b64encode(png).decode())


@mcp.tool(name="screen",
          description="Look at a machine's screen, after typing or pressing keys and waiting for what comes, in one step: use "
                      "it instead of keys_send, a pause and a second look. Text screens come back as text, others as the "
                      "picture. `text` is typed as it is (a line break is Enter), then `keys` are pressed, in keys_send's "
                      "notation: {Enter} {Alt+N} {Ctrl+Alt+Del} {F8}. `until` is what to wait for: a text on the screen "
                      "(\"Finish|Restart\": either one), \"change\", or \"settle\" (nothing moves). By default it waits until "
                      "the screen has settled after keys, and not at all without them. `gone`: wait until this text is no "
                      "longer there. It returns as soon as that happens, so give `seconds` generously (default 15 after keys, 120 with "
                      "until or gone; at most 600). Waiting for words, it also comes back when nothing on the screen has "
                      "changed for a minute (`stall`): then look at what it shows before you wait again. On a picture, wait for whole words, not for C:\\>. picture=true gives the "
                      "picture of a text screen too; words=true adds the words read from a picture; fast=true runs an "
                      "emulator that can (86Box) at full speed while waiting. "
                      "On a 5250 terminal (an IBM midrange system: AS/400, System/38) it gives the exact text, the cursor, the "
                      "keyboard's state and the input fields with their numbers, labels and values. There `fill` fills in fields first "
                      "(each is cleared, so nothing old stays), by label, by number, or by the text on their line in a list: "
                      "fill={\"Library\": \"TEST\", \"Text\": \"My library\"}, keys=\"{Enter}\"; a CL command: "
                      "fill={\"command\": \"WRKACTJOB\"}, keys=\"{Enter}\"; option 5 beside QGPL in a list: fill={\"QGPL\": \"5\"}; a value of several lines fills the "
                      "fields under each other (an editor's lines). "
                      "Keys: {Enter} {F1}..{F24} {PageUp} {PageDown} {FieldExit} {Tab} {Reset} {Attn} {SysReq} {Help}. It waits by "
                      "itself until the system has answered and unlocked the keyboard, between keys too (\"{F3}{F3}\" leaves two screens), so "
                      "`until` is seldom needed; `pages` reads a long list to its bottom in one step. Works through the machine's screen "
                      "channel, and on text screens through the COMRADE agent alone.")
@_box_op()
async def screen_step(
        text: Annotated[str, Field(description="Text to type, e.g. \"VER\\n\" (a line break is Enter)")] = "",
        keys: Annotated[str, Field(description="Keys to press after the text, e.g. \"{Alt+N}{Enter}\"")] = "",
        until: Annotated[str, Field(description="What to wait for: words on the screen, \"change\" or \"settle\"")] = "",
        gone: Annotated[str, Field(description="Wait until these words are no longer on the screen")] = "",
        seconds: Annotated[float | None, Field(description="The longest to wait, at most 600")] = None,
        still: Annotated[float | None, Field(description="Seconds without movement that count as settled")] = None,
        stall: Annotated[float | None, Field(description="Waiting for words: come back after this many seconds without "
                                                         "any change (default 60; 0: never)")] = None,
        picture: Annotated[bool, Field(description="The picture of a text screen too")] = False,
        words: Annotated[bool, Field(description="Also the words read from a picture")] = False,
        fast: Annotated[bool, Field(description="Full speed while waiting, on an emulator that can")] = False,
        fill: Annotated[dict[str, str | int | None] | None, Field(description="5250 terminal: values for input fields, by label, number, \"row,column\" or "
                                                                  "the text on their line, filled in before text and keys")] = None,
        at: Annotated[str, Field(description="5250 terminal: put the cursor in this field (label or number as a word), or at \"row,column\", "
                                             "before text and keys")] = "",
        pages: Annotated[int, Field(description="5250 terminal: read a list on with Page Down, at most this many pages in all")] = 1,
        machine: MachineArg = None):
    cm = _cm(machine)
    ch = _screen(machine)
    if await _terminal(ch):
        steps = terminal_mod.text(text) + terminal_mod.parse(keys)
        async with _typing_lock(cm):
            _ok, what, form, read = await terminal_mod.step(ch, fill, at, steps, until, gone, seconds, still, stall, max(1, min(int(pages), 50)),
                                                            _beat(machine))
        out = [TextContent(type="text", text="\n".join([f"{what}.", *(f"(page {n + 1})\n{p}" for n, p in enumerate(read)),
                                                        *(["(last page read)"] if read else []), terminal_mod.show(form)]))]
        return out + [_picture(await ch.call("grab"))] if picture and "picture" in await ch.can() else out
    if fill or at or pages != 1:
        raise ValueError("fill, at and pages are for a 5250 terminal (an IBM midrange system); this machine isn't one. Nothing was done")
    agent = cm if cm.connected.is_set() else None
    source = look_mod.Source(ch, agent, picture)
    press = None
    if text or keys:
        kb = await _keyboard(machine, "auto", "keys")
        strokes_mod.text(text), strokes_mod.parse(keys)     # a key that isn't there is said before anything is typed
        press = lambda: _press(cm, kb, text, keys)          # noqa: E731
    args = dict(until=until, gone=gone, seconds=seconds, still=still, stall=stall, beat=_beat(machine))
    fast = fast and ch is not None and "fast" in await ch.can()
    if press is None:
        return _shown(*await _looking(ch, fast, source, None, args), words)
    async with _typing_lock(cm):            # kept while waiting, so the next keys aren't typed into this
        return _shown(*await _looking(ch, fast, source, press, args), words)


async def _looking(ch, fast: bool, source, press, args) -> tuple:
    if not fast:
        return await look_mod.wait(source, press, **args)
    await ch.call("fast", True)
    try:
        return await look_mod.wait(source, press, **args)
    finally:
        try:
            await ch.call("fast", False)
        except Exception as exc:  # noqa: BLE001 -- it may have been switched off meanwhile
            log.warning("couldn't set the machine back to its own speed: %s", exc)


def _shown(ok: bool, what: str, look: look_mod.Look, words: bool) -> list:
    if look.lines is not None:
        by = " (read by the agent)" if look.by_agent else ""
        return [TextContent(type="text", text=f"{what}. Text screen{by}:\n" + ("\n".join(look.lines).rstrip() or "(blank)"))]
    text = f"{what}. The picture ({look_mod.size(look.png)}):"
    if words:
        text += "\nWords on it:\n" + "\n".join(look.words())
    return [TextContent(type="text", text=text), _picture(look.png)]


@mcp.tool(name="screenshot",
          description="The machine's screen now as a picture (PNG), from its screen channel, text mode or not. The screen "
                      "tool does the same after pressing keys and waiting.")
@_box_op()
async def screenshot(machine: MachineArg = None):
    ch = _need_screen(machine)
    await ch.need("picture", "give a picture")
    return [_picture(await ch.call("grab"))]


@mcp.tool(name="mouse_move",
          description="Move the mouse through the machine's screen channel: to a pixel of the picture, or with "
                      "relative=true by a distance (an ordinary PC mouse only knows distances, and the system it is on may "
                      "speed them up: move, look, correct).")
@_box_op()
async def mouse_move(x: int, y: int, relative: bool = False, machine: MachineArg = None) -> dict:
    ch = _need_screen(machine)
    if relative:
        await ch.need("mouse-relative", "move the mouse by a distance")
        await ch.call("mouse", dx=x, dy=y)
    else:
        await ch.need("mouse", "put the mouse on a pixel")
        await ch.call("mouse", x, y)
    return {"ok": True, "x": x, "y": y, "relative": relative}


@mcp.tool(name="mouse_click",
          description="Click through the machine's screen channel: at a pixel of the picture, or where the mouse is when "
                      "x and y are left out. button: left, right or middle.")
@_box_op()
async def mouse_click(x: int | None = None, y: int | None = None, button: str = "left", double: bool = False,
                      machine: MachineArg = None) -> dict:
    if button not in ("left", "right", "middle"):
        raise ValueError("button is left, right or middle")
    if (x is None) != (y is None):
        raise ValueError("give both x and y, or neither")
    ch = _need_screen(machine)
    if x is None:
        if not {"mouse", "mouse-relative"} & await ch.can():
            await ch.need("mouse", "use the mouse")
    else:
        await ch.need("mouse", "put the mouse on a pixel")
    await ch.call("click", x, y, button, double)
    return {"ok": True, "x": x, "y": y, "button": button, "double": double}


# ---- Windows by name: its windows and their controls, waiting for one, and whole scripts (comrade/script.py) ----
def _win_helper(machine: str | None = None, *need: str):
    """The Windows helper (windows.Windows) of a machine whose COMRADE has its device in Windows, with the calls a
    tool needs; a clear refusal otherwise."""
    if machine is None and _state.get("cm") is not None:
        w = _state.get("win_helper")
        if w is None or w.cm is not _state["cm"]:
            w = _state["win_helper"] = windows_mod.Windows(_state["cm"])
    else:
        m = _machine(machine)
        m.gate()
        if m.is_terminal():
            m.cm.refuse()
        if m.win is None:
            raise RuntimeError("Windows isn't running with COMRADE's device on this machine (status says how it "
                               "stands): these tools work in Windows 3.1 in 386 enhanced mode and in Windows 95, with "
                               "COMRADE loaded from AUTOEXEC.BAT before Windows, and on Windows NT 4 / 2000 / XP with "
                               "the NT agent. Use screen and mouse_click instead.")
        w = m.win.driver.w
    for name in need:
        if getattr(w, name, None) is None:
            raise RuntimeError(f"this bridge's Windows helper has no {name}(): it is older than window scripts")
    return w


async def _win_ask(coro):
    try:
        return await coro
    except protocol.DosError as exc:
        raise RuntimeError(f"COMRADE in Windows refused ({exc}): Windows has ended, or the COMRADE.EXE on the machine "
                           "does not know this request (status: build says whether it is older than the one "
                           "here)") from exc
    except windows_mod.WindowsError as exc:
        raise RuntimeError(str(exc)) from exc


def _slim(d: dict, keys: tuple) -> dict:
    return {k: d[k] for k in keys if d.get(k) not in (None, "")}


@mcp.tool(name="windows_list",
          description="The windows on a Windows machine's screen, asked of Windows itself through COMRADE's device: each "
                      "one's title, class, handle (hwnd), place and size, and which is active. Use it instead of a picture "
                      "to find out what is open or whether a dialog has come: it is a few hundred bytes and exact, where "
                      "a picture takes seconds and has to be read. Windows 3.1 (386 enhanced mode), Windows 95, and NT 4 / 2000 / XP.")
@_box_op()
async def windows_list(all: Annotated[bool, Field(description="Hidden and untitled windows too")] = False,
                       machine: MachineArg = None) -> dict:
    w = _win_helper(machine, "windows")
    wins = await _win_ask(w.windows())
    if not all:
        wins = [x for x in wins if x.get("visible", True) and x.get("title")]
    return {"windows": [_slim(x, ("hwnd", "title", "cls", "active", "visible", "x", "y", "w", "h")) for x in wins]}


@mcp.tool(name="window_controls",
          description="What is in a window: its buttons, check boxes, text fields, lists and labels, each with its text, "
                      "class, number (id), whether it is greyed out, and its place on the screen (x, y, w, h in pixels of "
                      "the picture: click the middle with mouse_click, or let script_run click it by name). Name the "
                      "window by its title (part of it is enough) or its hwnd from windows_list; none means the active "
                      "window. Use it instead of a picture to read a dialog and to find where to click. A text field's "
                      "text is what is typed in it. An & in a text marks the Alt key (&Apply is Alt+A).")
@_box_op()
async def window_controls(window: Annotated[str, Field(description="The window's title, or part of it")] = "",
                          hwnd: Annotated[int | None, Field(description="Or its handle from windows_list")] = None,
                          machine: MachineArg = None) -> dict:
    w = _win_helper(machine, "windows", "controls")
    if hwnd is None:
        eng = script_mod.Engine(w)
        try:
            win = await (eng._window(window) if window else eng._active())
        except script_mod._Stuck as exc:
            raise RuntimeError(exc.why) from exc
        if win is None:
            titles = [x["title"] for x in await _win_ask(w.windows()) if x.get("visible", True) and x.get("title")]
            raise RuntimeError(f"there is no window titled {window!r} (on the screen: {', '.join(map(repr, titles)) or 'none'})")
        hwnd, title = win["hwnd"], win.get("title")
    else:
        title = None
    ctls = await _win_ask(w.controls(hwnd))
    out = {"hwnd": hwnd, "controls": [_slim(c, ("hwnd", "id", "title", "cls", "x", "y", "w", "h"))
                                      | ({} if c.get("enabled", True) else {"enabled": False})
                                      | ({} if c.get("visible", True) else {"visible": False}) for c in ctls]}
    if title is not None:
        out["window"] = title
    return out


@mcp.tool(name="window_wait",
          description="Wait inside the machine for something to happen in Windows, without looking again and again: a "
                      "window with a title to appear (kind window), to go away (window_gone), or a control with some "
                      "text to appear (control). COMRADE's device watches and answers once, when it happens or when the "
                      "time is up, with nothing on the link in between. Several stages are waited for in order (a window "
                      "titled Copying, then that window gone). Use it after starting something slow (an installer, a "
                      "copy, a dialog that takes its time) instead of pictures in a loop.")
@_box_op()
async def window_wait(
        stages: Annotated[list[dict], Field(description="What to wait for, in order: [{\"kind\": \"window\", \"text\": "
                                                        "\"Display Properties\"}]. kind is window, window_gone or "
                                                        "control; text is the title or the control's words (part is "
                                                        "enough); cls narrows it to a window class")],
        seconds: Annotated[float, Field(description="The longest to wait, at most 600")] = 30.0,
        machine: MachineArg = None) -> dict:
    w = _win_helper(machine, "windows")
    try:
        script_mod.validate([{"do": "wait", "stages": stages}])
    except script_mod.ScriptError as exc:
        raise ValueError(str(exc).replace("step 1: ", "")) from exc
    seconds = max(0.1, min(float(seconds), 600.0))
    stages = [{k: v for k, v in sg.items() if v is not None} for sg in stages]
    if getattr(w, "wait_for", None) is not None:
        return await _win_ask(w.wait_for(stages, seconds))
    eng = script_mod.Engine(w)
    try:
        return await eng._poll(stages, seconds)
    except script_mod._Stuck as exc:
        raise RuntimeError(exc.why) from exc

def _watch_cond(kind: str, cond: dict) -> dict:
    """A trigger's condition as the tool is given it, as the helper takes it."""
    c = dict(cond or {})
    rgb = c.pop("colour", c.pop("color", c.get("rgb")))
    if isinstance(rgb, str):
        t = rgb.lstrip("#")
        if len(t) != 6:
            raise ValueError("a colour is \"#RRGGBB\" or [r, g, b]")
        rgb = [int(t[i:i + 2], 16) for i in (0, 2, 4)]
    if rgb is not None:
        c["rgb"] = [int(v) for v in rgb]
    elif kind in ("colour", "no_colour"):
        raise ValueError("this trigger needs a colour: \"#RRGGBB\" or [r, g, b]")
    if kind == "pixel":                                             # one pixel of a colour
        c.update(w=1, h=1, count=1)
    if isinstance(c.get("bytes"), str):
        c["bytes"] = bytes.fromhex(c["bytes"])
    elif c.get("bytes") is not None:
        c["bytes"] = bytes(c["bytes"])
    for k in ("address", "port", "mask", "value"):
        if isinstance(c.get(k), str):
            c[k] = int(c[k], 16)
    return c


@mcp.tool(name="triggers_arm",
          description="Set a trigger inside the machine (Windows 3.1 in 386 enhanced mode, Windows 95, NT 4 / 2000 / "
                      "XP) that watches by "
                      "itself and ACTS by itself the moment its condition is met, faster than looking and answering "
                      "from here could be: within some tens of milliseconds, with nothing on the link in between. Up "
                      "to 8 at once (number 1 to 8), each with its own condition and its own steps, so that different "
                      "parts of the screen can be watched for different (or the same) actions. Use it when the "
                      "reaction has to be quick or exactly timed: a game (click where the ball shows), a dialog that "
                      "must be answered at once, a value in memory that must be caught. For a slow thing (an "
                      "installer's next window) window_wait is simpler.\n"
                      "kind and condition:\n"
                      "  pixels_change {x, y, w, h}: anything in the rectangle changes from how it was when armed\n"
                      "  colour {x, y, w, h, colour: \"#RRGGBB\", tolerance: 0-255, count: N}: at least N pixels of "
                      "the rectangle have that colour (each of red, green, blue within tolerance)\n"
                      "  no_colour: the same, but fewer than N pixels have it (it went away)\n"
                      "  pixel {x, y, colour, tolerance}: one pixel has the colour\n"
                      "  window {text, cls} / window_gone {text, cls}: a top-level window with text in its title shows "
                      "/ is gone\n"
                      "  memory_is / memory_not {address, bytes: hex}: 1 to 16 bytes at a linear address (below 1 MB: "
                      "the DOS memory Windows runs on) are / are not these; memory_change {address, length}\n"
                      "  port_is / port_not {port, mask, value}: an I/O port read, masked, is / is not the value\n"
                      "A rectangle is at most 4096 pixels (64 x 64, or 256 x 16) and 256 a side, in screen pixels as "
                      "screenshot shows them. colour, pixel, window, memory_is and port conditions fire when they "
                      "BEGIN to hold (not again while they go on holding); the change kinds fire on each change.\n"
                      "steps, done in the machine one after the other when it fires (at most 32 device steps: a click "
                      "is 3 or 4, a key 1): {do: wait, ms}, {do: move, x, y}, {do: click, x, y, button, double}, "
                      "{do: button, button, down}, {do: keys, keys: \"{Enter}\"} (keys_send's notation), {do: key, "
                      "key, down}, {do: disarm, trigger: N | \"self\" | \"others\"}. Example: when the area "
                      "changes, wait 2 ms, click at 200,200, wait 30 ms, click at 300,300.\n"
                      "Every firing is reported: triggers_list returns the events (which trigger, how often, when, "
                      "how many steps were done). A trigger fires once unless repeat is given (then again and again, "
                      "at least gap_ms apart, times at most). It is put away after limit_s whatever happened.\n"
                      "Limits: the screen is looked at through Windows every poll_ms (default 20; asking for less "
                      "gives a look every 12 ms or so at best), so something on screen for less than that can be "
                      "missed, and the first step comes one look and 2 to 6 ms after the pixels are there; waits are "
                      "right to 2 to 6 ms, never early; a full-screen DOS box is not seen at all, a game drawing "
                      "past Windows (DirectDraw full screen) may not be; keys and clicks sent in the instant a menu "
                      "is just opening can be lost, so put a wait of 30 ms or more before them. A trigger "
                      "can only move the mouse, press keys and disarm triggers: it cannot run programs or touch files.")
@_box_op()
async def triggers_arm(
        number: Annotated[int, Field(description="Which of the 8 triggers (1 to 8); one already there is replaced", ge=1, le=8)],
        kind: Annotated[str, Field(description="pixels_change, colour, no_colour, pixel, window, window_gone, "
                                               "memory_is, memory_not, memory_change, port_is or port_not")],
        condition: Annotated[dict, Field(description="What is watched, by kind: {\"x\": 300, \"y\": 200, \"w\": 40, "
                                                     "\"h\": 40, \"colour\": \"#FF0000\", \"tolerance\": 24, "
                                                     "\"count\": 20}")],
        steps: Annotated[list[dict] | None, Field(description="What it does by itself when it fires, in order; leave "
                                                              "out to only report: [{\"do\": \"wait\", \"ms\": 2}, "
                                                              "{\"do\": \"click\", \"x\": 200, \"y\": 200}]")] = None,
        repeat: Annotated[int, Field(description="0: fire once. N: fire again after each time, N times at most", ge=0, le=65535)] = 0,
        gap_ms: Annotated[int, Field(description="With repeat: the least time between two firings (10 at least)", ge=0, le=60000)] = 100,
        poll_ms: Annotated[int, Field(description="How often it looks: 0 for the default (20), least 5 for the screen, "
                                                  "50 for windows, 2 for memory and ports", ge=0, le=60000)] = 0,
        limit_s: Annotated[float, Field(description="Put away after this long, fired or not (0: never; default ten minutes)", ge=0)] = 600.0,
        stop_if_silent_s: Annotated[int | None, Field(description="For ALL triggers: put them away if nothing is heard "
                                                                  "from this bridge for so many seconds (0: never, "
                                                                  "which is how it starts). Leave out to keep it as it is")] = None,
        machine: MachineArg = None) -> dict:
    w = _win_helper(machine, "triggers_arm")
    cond = _watch_cond(kind, condition)
    low = {"pixel": "colour"}.get(kind, kind)
    if stop_if_silent_s is not None:
        await _win_ask(w.triggers_silence(int(stop_if_silent_s)))
    try:
        out = await _win_ask(w.triggers_arm(number, low, cond, steps or [], bool(repeat), poll_ms, limit_s, gap_ms, repeat))
    except KeyError as exc:
        raise ValueError(f"the condition of {kind} needs {exc.args[0]}") from exc
    return {"armed": out["trigger"], "device_steps": out["steps"]}


@mcp.tool(name="triggers_list",
          description="What the triggers set with triggers_arm have done: the events since the last call (one for each "
                      "firing: which trigger, result fired / fired, the last time / timeout / stopped, how many times "
                      "it has fired in all, how many firings this event stands for when they came faster than they "
                      "could be told, the time in ms since it was armed, how many of its steps were done) and the "
                      "state of all 8 (free, armed, acting, done, timeout, stopped; firings; looks so far). wait_s "
                      "waits here for the next event, with nothing asked of the machine meanwhile.")
@_box_op()
async def triggers_list(
        wait_s: Annotated[float, Field(description="Wait up to this long for an event if there is none yet (at most 600)", ge=0)] = 0.0,
        machine: MachineArg = None) -> dict:
    w = _win_helper(machine, "triggers_list")
    events = await _win_ask(w.trigger_events(min(float(wait_s), 600.0)))
    st = await _win_ask(w.triggers_list())
    events += await _win_ask(w.trigger_events(0.0))
    return {"events": events, "triggers": [t for t in st["triggers"] if t["state"] != "free"],
            "screen_look_ms": st["screen_look_ms"]}


@mcp.tool(name="triggers_disarm",
          description="Put a trigger set with triggers_arm away (number 1 to 8), or all of them at once (number 0). "
                      "Steps that were being done stop where they are. Do this when the triggers are no longer "
                      "wanted: an armed one goes on clicking and typing by itself.")
@_box_op()
async def triggers_disarm(
        number: Annotated[int, Field(description="1 to 8, or 0 for all", ge=0, le=8)] = 0,
        machine: MachineArg = None) -> dict:
    w = _win_helper(machine, "triggers_disarm")
    await _win_ask(w.triggers_disarm(number))
    return {"disarmed": "all" if not number else number}


@mcp.tool(name="windows_network",
          description="The network link through Windows' own TCP/IP, for a machine whose COMRADE was loaded without it "
                      "(on its serial line, say): status tells how it stands; listen has COMRADE's device wait on a TCP "
                      "port in Windows for a bridge on the same network; connect has it dial out to host:port (a bridge "
                      "that listens, or a gateway, with its pairing code); stop ends it; resume begins it again as "
                      "COMRADE's command line said (/win) after a stop. Use it when Windows 95 (or Windows 3.1 with a "
                      "WINSOCK.DLL, Trumpet's for one) has working TCP/IP and the serial line is too slow for the work: "
                      "pictures and files are several times faster over it. Nothing switches by itself: the link this "
                      "request came over stays, the new one is one more route to the same machine, and it lasts only "
                      "until it is stopped or Windows ends. Not for a machine whose COMRADE has the network card itself "
                      "(a packet driver's link is there in Windows already). On Windows NT 4 / 2000 / XP it is the NT "
                      "agent's own network link, ended and begun the same way while its service runs.")
@_box_op()
async def windows_network(
        action: Annotated[Literal["status", "listen", "connect", "stop", "resume"], Field(description="What to do")] = "status",
        port: Annotated[int, Field(description="listen: the port to wait on. connect: the port to dial")] = 0,
        host: Annotated[str, Field(description="connect: the bridge's or gateway's address or name")] = "",
        pairing: Annotated[str, Field(description="connect: a gateway's pairing code, if it wants one")] = "",
        machine: MachineArg = None) -> dict:
    w = _win_helper(machine, "net_status", "net_start", "net_stop")
    try:
        if action == "status":
            st = await w.net_status()
        elif action == "stop":
            st = await w.net_stop()
        elif action == "resume":
            st = await w.net_start(wait_s=8.0)
        elif action == "listen":
            st = await w.net_start(port=port, listen=True, wait_s=8.0)
        else:
            st = await w.net_start(port=port, host=host, pairing=pairing, wait_s=15.0)
    except (windows_mod.WindowsError, ValueError) as exc:
        raise RuntimeError(str(exc)) from exc
    out = {"link": st["how"], "state": st["state"]}
    if st.get("code"):
        out["refused"] = st["refused"]
    for k in ("mode", "address", "port", "peer"):
        if st.get(k):
            out[k] = st[k]
    if st.get("error"):
        out["windows_error"] = st["error"]
    if st["state_code"] == 4 and st.get("address"):
        out["next"] = f"connect a bridge to {st['address']}:{st['port']} (machine_add with tcp:{st['address']}:{st['port']})"
    elif st["state_code"] == 4:
        out["next"] = f"connect a bridge to this PC's address in Windows, port {st['port']}"
    return out


@mcp.tool(name="script_run",
          description="Run a whole sequence in Windows in one call, and hear back once: at the end, or at the step it got "
                      "stuck on. Use it whenever you know the next few steps (open a dialog, click a button by its name, "
                      "wait for the next window, fill a field): each step you would otherwise take with a picture and a "
                      "thought in between runs here in a fraction of a second. `steps` is a JSON list; each step has "
                      "\"do\": keys {keys: \"{Alt+F}o\"}; click {window, control} (a control by its text; & marks are "
                      "ignored) or {x, y}, with button and double; set {window, control | after: \"label before the "
                      "field\" | id, text} (click the field, clear it, type); wait {for: window | window_gone | control, "
                      "text, timeout, else: [steps] | fail: \"message\"}; check {window, control, then: [...], else: "
                      "[...]}; read {window, as} (its controls into the report); sleep {seconds}; label {name}; goto "
                      "{label, max}; stop {message, ok}. Titles and texts match on a part, without case. The report says "
                      "finished or stuck, the step (like 4 or 4.else.1), why, the last window it matched and the titles "
                      "on the screen then. `file` runs a script kept as a JSON file on the bridge's host (a skill's) "
                      "instead of `steps`. picture=true adds the screen when it is stuck. Windows 3.1 (386 enhanced "
                      "mode) and Windows 95 with COMRADE loaded, NT 4 / 2000 / XP with the NT agent; doc/SCRIPTS.md has "
                      "the format and examples.")
@_box_op()
async def script_run(
        steps: Annotated[list[dict] | None, Field(description="The steps, as a JSON list")] = None,
        file: Annotated[str | None, Field(description="Or a JSON file of steps on the bridge's host")] = None,
        max_seconds: Annotated[float, Field(description="The longest the whole script may run (default 120, at most 1800)")] = script_mod.MAX_SECONDS,
        max_steps: Annotated[int, Field(description="The most steps it may run, loops counted (default 200)")] = script_mod.MAX_STEPS,
        picture: Annotated[bool, Field(description="Add a picture of the screen when it gets stuck")] = False,
        machine: MachineArg = None):
    if (steps is None) == (file is None):
        raise ValueError("give steps or file, one of them")
    if file is not None:
        path = _host_path(file, must_exist=True)
        if os.path.getsize(path) > 256 * 1024:
            raise ValueError("that file is too big to be a script")
        with open(path, "r", encoding="utf-8") as fh:
            steps = fh.read()
    try:
        steps = script_mod.load(steps)
        script_mod.validate(steps)
    except script_mod.ScriptError as exc:
        raise ValueError(str(exc)) from exc
    w = _win_helper(machine, "windows", "controls", "type", "click")
    report = await script_mod.Engine(w).run(steps, max_steps=max_steps, max_seconds=max_seconds, picture=picture)
    png = report.pop("png", None)
    if png:
        import json as _json
        return [TextContent(type="text", text=_json.dumps(report)), _picture(png)]
    return report


# Direct disk<->disk transfers read/write the BRIDGE HOST's filesystem, so the
# model-chosen path is confined to an allow-root (default: the bridge's working
# dir; widen via COMRADE_HOST_FS_ROOT, set it to "/" to disable confinement).
_HOST_FS_ROOT = os.path.realpath(os.environ.get("COMRADE_HOST_FS_ROOT", os.getcwd()))


def _host_path(p: str, must_exist: bool = False) -> str:
    rp = os.path.realpath(p)
    try:
        inside = os.path.commonpath([_HOST_FS_ROOT, rp]) == _HOST_FS_ROOT
    except ValueError:                      # different drive / unrelated root
        inside = False
    if not inside:
        raise ValueError(f"host path {p!r} is outside the allowed root "
                         f"{_HOST_FS_ROOT!r} (set COMRADE_HOST_FS_ROOT to widen it)")
    if must_exist and not os.path.isfile(rp):
        raise ValueError(f"host file not found: {p!r}")
    return rp


@mcp.tool(name="file_read",
          description="Read a file from the DOS filesystem out-of-band (fast, no "
                      "screen capture). path is a DOS path e.g. C:\\\\SRC\\\\X.C. "
                      "By default returns CP437 text (or base64 if encoding='base64'). "
                      "Set dest_path to stream the file straight to a file on the "
                      "BRIDGE HOST instead -- bytes bypass the model context and the "
                      "transfer is verified end-to-end (CRC-32) with retry; the "
                      "result is metadata only (size, crc32, sha256), no content. "
                      "transfer: 'auto' (default), 'stream' or 'chunk'. A stream asks once and the "
                      "machine sends the file's pieces one after another (much the faster on a "
                      "network link, above all one with some delay); chunks ask for each piece and "
                      "wait for it. auto streams when the machine's COMRADE can and the read is more "
                      "than a few pieces, and goes on in chunks if a stream breaks off. The result "
                      "says which it was (transfer) and the speed (kb_per_s).")
@_box_op()
async def file_read(path: str, offset: int = 0, length: int = -1,
                    encoding: str = "text", dest_path: str | None = None, transfer: str = "auto",
                    machine: MachineArg = None) -> dict:
    cm = _cm(machine)
    transfer = None if transfer in (None, "", "auto") else transfer    # (auto: the bridge's own default)
    if dest_path is not None:
        meta = await cm.read_file_to(path, _host_path(dest_path),
                                     offset, None if length < 0 else length, transfer=transfer)
        return {"ok": True, "mode": "direct", "path": path, **meta}
    data, total, eof = await cm.read_file(path, offset, length, transfer=transfer)
    lt = cm.last_transfer or {}
    if encoding == "base64":
        payload = base64.b64encode(data).decode("ascii")
    else:
        payload = data.decode("cp437")
    return {"path": path, "total_size": total, "offset": offset,
            "bytes_returned": len(data), "eof": eof,
            "transfer": lt.get("transfer"), "kb_per_s": lt.get("kb_per_s"),
            **({"note": lt["note"]} if lt.get("note") else {}),
            "encoding": encoding, "data": payload}


@mcp.tool(name="file_write",
          description="Write a file on the DOS filesystem out-of-band. "
                      "mode='overwrite' (default) or 'append'. data is CP437 text "
                      "(its line breaks are written as DOS's, CR LF), "
                      "or base64, byte for byte, when encoding='base64'. Set src_path to stream a "
                      "file from the BRIDGE HOST straight to the box instead "
                      "(overwrites; bytes bypass the model context; verified "
                      "end-to-end with CRC-32 + retry); data is then ignored. "
                      "transfer: 'auto' (default), 'stream' or 'chunk', as for file_read: a stream "
                      "sends the pieces without waiting for each answer and the machine says OK once "
                      "the file is closed on its disk; it can be stopped half way (the file then "
                      "holds what had arrived). The result says which it was and the speed.")
@_box_op(critical=True)
async def file_write(path: str, data: str = "", mode: str = "overwrite",
                     encoding: str = "text", src_path: str | None = None, transfer: str = "auto",
                     machine: MachineArg = None) -> dict:
    cm = _cm(machine)
    transfer = None if transfer in (None, "", "auto") else transfer
    if src_path is not None:
        meta = await cm.write_file_from(path, _host_path(src_path, must_exist=True), transfer=transfer)
        return {"ok": True, "mode": "direct", "path": path, **meta}
    # DOS's own line breaks: COMMAND.COM and Windows misread a batch or INI file with bare line feeds.
    raw = base64.b64decode(data) if encoding == "base64" else re.sub("\r?\n", "\r\n", data).encode("cp437")
    written = await cm.write_file(path, raw, mode, transfer=transfer)
    lt = cm.last_transfer or {}
    return {"path": path, "bytes_written": written, "ok": True, "mode": mode,
            "transfer": lt.get("transfer"), "kb_per_s": lt.get("kb_per_s"),
            **({"note": lt["note"]} if lt.get("note") else {})}


@mcp.tool(name="file_hash",
          description="Checksum a file ON THE DOS BOX (CRC-32 + length) without "
                      "transferring it -- a fast way to verify integrity or that "
                      "two copies are in sync. Returns {length, crc32, crc32_hex}. "
                      "Optionally pass host_path (a file on the bridge host): it's "
                      "hashed too and {match: bool} is returned, so you can confirm "
                      "a DOS file and a host file are byte-identical. The agent "
                      "reads the whole file in a DOS-safe window.")
@_box_op()
async def file_hash(path: str, host_path: str | None = None, machine: MachineArg = None) -> dict:
    cm = _cm(machine)
    h = await cm.file_hash(path)
    if h["status"] != protocol.Status.OK:
        raise protocol.DosError(h["status"], f"file_hash failed for {path}")
    out = {"path": path, "length": h["length"], "crc32": h["crc32"],
           "crc32_hex": f"{h['crc32']:08x}"}
    if host_path is not None:
        import zlib
        with open(_host_path(host_path, must_exist=True), "rb") as fh:
            data = fh.read()
        hc = zlib.crc32(data) & 0xFFFFFFFF
        out.update(host_path=host_path, host_length=len(data), host_crc32=hc,
                   host_crc32_hex=f"{hc:08x}",
                   match=(hc == h["crc32"] and len(data) == h["length"]))
    return out


@mcp.tool(name="dir_list",
          description="List a directory on the DOS filesystem out-of-band (no "
                      "console/keystrokes). path is a DOS wildcard, e.g. "
                      "'A:\\\\*.*', 'C:\\\\DOS\\\\*.EXE', or a drive root 'C:\\\\'. "
                      "Returns entries with name, size, attributes and mtime. "
                      "Hidden, system and subdirectory entries are included.")
@_box_op()
async def dir_list(path: str, machine: MachineArg = None) -> dict:
    cm = _cm(machine)
    if path.endswith("\\") or path.endswith(":"):
        path = path + "*.*"                          # 'C:\' -> 'C:\*.*'
    entries = await cm.list_dir(path)
    return {"path": path, "count": len(entries), "entries": entries}


@mcp.tool(name="file_stat",
          description="Stat a single file or directory on the DOS filesystem "
                      "out-of-band. Give an exact path (e.g. 'C:\\\\FOO.TXT'). "
                      "Returns {exists, entry:{name,size,attr,mtime,is_dir,...}}.")
@_box_op()
async def file_stat(path: str, machine: MachineArg = None) -> dict:
    cm = _cm(machine)
    entries = await cm.list_dir(path)
    match = entries[0] if entries else None
    return {"path": path, "exists": match is not None, "entry": match}


@mcp.tool(name="file_setattr",
          description="Change a file's DOS attributes out-of-band (like ATTRIB). "
                      "Pass hidden/system/readonly/archive as true to set, false "
                      "to clear, or omit to leave unchanged. Returns the resulting "
                      "attributes.")
@_box_op()
async def file_setattr(path: str, hidden: bool | None = None,
                       system: bool | None = None, readonly: bool | None = None,
                       archive: bool | None = None, machine: MachineArg = None) -> dict:
    cm = _cm(machine)
    attr = await cm.file_attr(path, do_set=False)        # current, to preserve unset flags

    def apply(bit, val):
        nonlocal attr
        if val is True:
            attr |= bit
        elif val is False:
            attr &= ~bit

    apply(protocol.A_HIDDEN, hidden)
    apply(protocol.A_SYSTEM, system)
    apply(protocol.A_RDONLY, readonly)
    apply(protocol.A_ARCH, archive)
    new = await cm.file_attr(path, do_set=True, attr=attr)
    return {"path": path, "attr": new,
            "is_hidden": bool(new & protocol.A_HIDDEN),
            "is_system": bool(new & protocol.A_SYSTEM),
            "is_readonly": bool(new & protocol.A_RDONLY),
            "is_archive": bool(new & protocol.A_ARCH)}


def _parse_addr(a) -> int:
    """Linear address from an int, a 'SEG:OFF' hex string, or a hex string ('0xB8000' / 'B8000'). String forms
    are HEX; pass an int for decimal. Up to 0xFFFFF is DOS's real-mode memory; above it is Windows' (see _mem)."""
    if isinstance(a, int):
        addr = a
    else:
        s = str(a).strip()
        if ":" in s:
            seg, off = s.split(":", 1)
            addr = (int(seg, 16) << 4) + int(off, 16)
        else:
            addr = int(s, 16)
    if not (0 <= addr <= 0xFFFFFFFF):
        raise ValueError(f"address {addr:#x} out of range (0..0xFFFFFFFF)")
    return addr


def _mem_span(addr: int, length: int) -> bool:
    """Checks a piece of memory and says whether it is Windows' (above the first megabyte, by linear address)
    rather than DOS's real-mode memory."""
    if not (0 < length <= 0x10000):
        raise ValueError("length must be 1..65536")
    if addr + length <= 0x100000:
        return False
    if addr < 0x100000 or addr + length > 0x100000000:
        raise ValueError("a piece of memory stays within 0..0xFFFFF (DOS's) or within 0x100000..0xFFFFFFFF (Windows')")
    return True


async def _win_mem(cm, addr: int, length: int = 0, data: bytes | None = None):
    """Memory above the first megabyte: through COMRADE's device in Windows, by linear address."""
    w = windows_mod.Windows(cm)
    try:
        return await (w.peek(addr, length) if data is None else w.poke(addr, data))
    except (protocol.DosError, windows_mod.WindowsError) as exc:
        raise RuntimeError(f"memory at {addr:#x} can't be {'read' if data is None else 'written'} ({exc}). Above "
                           "0xFFFFF it is reached through COMRADE's device in Windows: Windows has to be running "
                           "in 386 enhanced mode (status says), and the address has to be memory that is "
                           "there") from exc


def _hexdump(data: bytes, base: int) -> str:
    """DEBUG-style hex+ASCII dump: 16 bytes/row, dash after the 8th, linear addr."""
    lines = []
    for off in range(0, len(data), 16):
        row = data[off:off + 16]
        cells = [f"{row[i]:02X}" if i < len(row) else "  " for i in range(16)]
        hexpart = " ".join(cells[:8]) + "-" + " ".join(cells[8:])
        ascii_part = "".join(chr(b) if 32 <= b < 127 else "." for b in row)
        lines.append(f"{base + off:05X}  {hexpart}  {ascii_part}")
    return "\n".join(lines)


@mcp.tool(name="mem_read",
          description="Read raw bytes from the DOS box's memory (real-mode space "
                      "0..0xFFFFF). address is a linear int (0xB8000), a SEG:OFF "
                      "hex string ('B800:0000'), or a hex string. Returns the bytes "
                      "as hex (or base64 if encoding='base64'). E.g. read the BIOS "
                      "data area, video RAM, or ROMs. While Windows runs in 386 enhanced mode "
                      "(status: windows.device), an address above 0xFFFFF is a linear address "
                      "as Windows' system VM has it: Windows' own memory and its programs'.")
@_box_op()
async def mem_read(address, length: int, encoding: str = "hex", machine: MachineArg = None) -> dict:
    cm = _cm(machine)
    addr = _parse_addr(address)
    data = await (_win_mem(cm, addr, length) if _mem_span(addr, length) else cm.mem_read(addr, length))
    payload = data.hex() if encoding == "hex" else base64.b64encode(data).decode("ascii")
    return {"address": addr, "length": len(data), "encoding": encoding, "data": payload}


@mcp.tool(name="mem_write",
          description="Write raw bytes into the DOS box's memory. DANGER: this can "
                      "corrupt DOS/the agent or crash the box -- it is an unguarded "
                      "hardware/debug poke. address as in mem_read; data is hex "
                      "(or base64 if encoding='base64').")
@_box_op(critical=True)
async def mem_write(address, data: str, encoding: str = "hex", machine: MachineArg = None) -> dict:
    cm = _cm(machine)
    addr = _parse_addr(address)
    raw = bytes.fromhex(data) if encoding == "hex" else base64.b64decode(data)
    written = await (_win_mem(cm, addr, data=raw) if _mem_span(addr, len(raw)) else cm.mem_write(addr, raw))
    return {"address": addr, "bytes_written": written, "ok": True}


@mcp.tool(name="mem_dump",
          description="Hex + ASCII dump of DOS memory, DEBUG 'D'-style (16 bytes "
                      "per row). address as in mem_read; length defaults to 128. "
                      "Returns {text} ready to read, plus the raw hex.")
@_box_op()
async def mem_dump(address, length: int = 128, machine: MachineArg = None) -> dict:
    cm = _cm(machine)
    addr = _parse_addr(address)
    data = await (_win_mem(cm, addr, length) if _mem_span(addr, length) else cm.mem_read(addr, length))
    return {"address": addr, "length": len(data),
            "text": _hexdump(data, addr), "hex": data.hex()}


@mcp.tool(name="mem_find",
          description="Find a string, bytes or a pattern in the machine's memory WITHOUT bringing the memory over the "
                      "link: with COMRADE's device in Windows (3.1 in 386 enhanced mode, 95) the machine searches "
                      "itself, a megabyte or more a slice while Windows goes on, and only the places come back. Use "
                      "it to find where a value, a name, a file's contents or a piece of code lies before mem_read / "
                      "mem_write, never by dumping memory to look through. kind 'text' (ignore_case for either case "
                      "of letters; wide for text held as 16-bit characters, as Windows 95's programs hold some), "
                      "'bytes' (hex, ?? for any byte: 'A1 ?? ?? 00 8B'), or 'regex' (a small one over bytes: "
                      "literals, \\xHH \\d \\w \\s, ., [sets], groups, |, ? * + {m,n}; no ^ $ \\b, no "
                      "back-references; prefer {m,n} to * so a match stays short). start and length name the range "
                      "(length left out: to the end of memory in Windows; the first megabyte in DOS). Only memory "
                      "that is there at that moment is searched: what Windows has paged out to disk is skipped, and "
                      "in Windows 95 the addresses 0x00400000-0x7FFFFFFF are whichever 32-bit program is running at "
                      "each instant, so a find there is a lead to check, not a fact; 0x80000000 and up (16-bit "
                      "programs, DLLs) and the first megabyte hold still. Each match has its address, the bytes "
                      "around it, and where known the module whose segment it is in. With more matches than "
                      "max_matches it says where to go on (next). On Windows NT 4 / 2000 / XP the machine searches the "
                      "system's memory (0x80000000 and up: kernel, drivers, file cache), not a program's own. "
                      "In plain DOS (no device) the first megabyte is "
                      "read over the link and searched here instead: the same answer, slowly.")
@_box_op()
async def mem_find(pattern: str, kind: str = "text", start=0, length: int | None = None, ignore_case: bool = False,
                   wide: bool = False, max_matches: int = 32, timeout: float = 60.0,
                   machine: MachineArg = None) -> dict:
    from . import memfind
    cm = _cm(machine)
    addr = _parse_addr(start)
    try:
        spec = memfind.make_spec(pattern, kind, ignore_case, wide)
    except memfind.PatternError as exc:
        raise RuntimeError(f"mem_find: {exc}") from exc
    max_matches = max(1, min(1024, int(max_matches)))
    win = (getattr(cm, "hello", None) or {}).get("windows") or {}
    ver = None
    if win.get("device") and win.get("version"):
        major, _, minor = str(win["version"]).partition(".")
        ver = int(major) * 256 + int(minor or 0)
    if length is not None and (length <= 0 or addr + length > 0x100000000):
        raise ValueError("length is a number of bytes within 0..0xFFFFFFFF from start")
    res = how = None
    if win.get("device"):
        try:
            res = await memfind.find_on_machine(cm, spec, addr, length or 0, max_matches, float(timeout))
            how = "the machine searched itself"
        except (protocol.DosError, ValueError) as exc:
            if addr + (length or 1) > 0x100000:
                raise RuntimeError(f"this machine's COMRADE has no memory search ({exc}): copy a newer COMRADE.EXE "
                                   "onto it, or search the first megabyte only (start 0, length 0x100000)") from exc
    if res is None:
        if addr >= 0x100000 or addr + (length or 1) > 0x100000:
            raise RuntimeError("without COMRADE's device in Windows only the first megabyte can be searched "
                               "(start below 0x100000, length within it)")
        res = await memfind.find_by_reading(cm.mem_read, spec, addr, length or (0x100000 - addr), max_matches,
                                            float(timeout))
        how = "read over the link and searched here"
    st = res["state"]
    out = []
    for h in res["matches"]:
        m = memfind.show(h)
        m["where"] = memfind.where(h["address"], ver, win.get("mode") == "nt")
        own = h.get("owner")
        if own and own.get("selector") and win.get("mode") == "nt":     # an image (the kernel, a driver), not a segment
            m["module"] = own.get("module") or ""
            m["image"] = f"0x{own['base']:08X}+{own['limit'] + 1:#x}"
        elif own and own.get("selector"):
            m["segment"] = f"selector {own['selector']:04X}, {'code' if own['code'] else 'data'}, " \
                           f"0x{own['base']:08X}+{own['limit'] + 1:#x}"
            if own.get("module"):
                m["module"] = own["module"]
        out.append(m)
    done = res["stopped"] == "done"
    ans = {"matches": out, "count": len(out), "complete": done, "how": how, "seconds": res["seconds"],
           "searched_to": f"0x{min(st.get('next', 0), 0xFFFFFFFF):08X}"}
    if not done:
        ans["next"] = ans["searched_to"]
        ans["note"] = ("max_matches reached: go on from next" if res["stopped"] == "enough"
                       else "the time ran out: go on from next, or name a smaller range")
    if "pages_there" in st:
        ans["memory_searched_mb"] = round(st["pages_there"] * 4096 / 1048576, 1)
    if st.get("gave_up"):
        ans["gave_up"] = st["gave_up"]
        ans["gave_up_note"] = "places where the pattern needed more steps than the machine allows: counted as no match"
    return ans


@mcp.tool(name="io_in",
          description="Read an I/O port (IN instruction). width 1 (byte) or 2 "
                      "(word). Returns the value. Reading some ports has side "
                      "effects -- know the hardware.")
@_box_op()
async def io_in(port: int, width: int = 1, machine: MachineArg = None) -> dict:
    cm = _cm(machine)
    val = await cm.io_in(port, width)
    return {"port": port, "width": width, "value": val, "hex": f"0x{val:0{width * 2}x}"}


@mcp.tool(name="io_out",
          description="Write an I/O port (OUT instruction). width 1 (byte) or 2 "
                      "(word). DANGER: writing ports reprograms hardware (PIC, "
                      "PIT, disk, video, ...) and can hang/damage the box.")
@_box_op()
async def io_out(port: int, value: int, width: int = 1, machine: MachineArg = None) -> dict:
    cm = _cm(machine)
    await cm.io_out(port, value, width)
    return {"port": port, "value": value, "width": width, "ok": True}


@mcp.tool(name="reboot",
          description="Warm-boot the DOS box; it reloads COMRADE.EXE from "
                      "AUTOEXEC and the bridge auto-reconnects. Running programs "
                      "are lost.")
@_box_op()
async def reboot(machine: MachineArg = None) -> dict:
    cm = _cm(machine)
    await cm.reboot()
    return {"ok": True, "rebooting": True,
            "note": "box is restarting; the bridge will auto-reconnect"}


async def _wait_for_reboot(cm, timeout: float):
    """After a reboot, wait for the agent to go silent then come back. Returns
    (went_down, new_machine | None)."""
    loop = asyncio.get_event_loop()
    went_down = False
    t0 = loop.time()
    while loop.time() - t0 < 12:                  # phase 1: agent stops answering
        try:
            await cm.probe(timeout=2)
            await asyncio.sleep(0.5)
        except Exception:                         # ConnectionError (drop) or timeout (silent)
            went_down = True
            break
    t1 = loop.time()
    while loop.time() - t1 < timeout:             # phase 2: agent comes back
        try:
            h = await cm.probe(timeout=3)
            if h.get("machine"):
                return went_down, h["machine"]
        except Exception:
            pass
        await asyncio.sleep(1)
    return went_down, None


@mcp.tool(name="update_agent",
          description="Push a new COMRADE.EXE to the DOS box and reboot into it. "
                      "Reads host_path (default dist/COMRADE.EXE on the bridge "
                      "host), backs up the on-disk copy to a .BAK, writes + "
                      "verifies the new binary, reboots, and waits for the new "
                      "agent to come back -- reporting old vs new version. DANGER: "
                      "a broken build leaves the box needing physical recovery "
                      "(the .BAK helps); test the build under QEMU first.")
@_box_op(critical=True)
async def update_agent(host_path: str | None = None,
                       dos_path: str = "C:\\COMRADE.EXE", backup: bool = True,
                       timeout: float = 90.0, machine: MachineArg = None) -> dict:
    cm = _cm(machine)
    _not_on_nt(cm, "update_agent")
    host_path = host_path or bundled_exe() or "dist/COMRADE.EXE"
    with open(host_path, "rb") as f:
        new_bytes = f.read()
    old_version = (cm.hello or {}).get("machine")
    bak = None
    if backup:
        try:
            cur, _t, _e = await cm.read_file(dos_path)
            bak = dos_path.rsplit(".", 1)[0] + ".BAK"
            await cm.write_file(bak, cur)
        except Exception as exc:                  # noqa: BLE001
            bak = f"(skipped: {exc})"
    await cm.write_file(dos_path, new_bytes)
    back, _t, _e = await cm.read_file(dos_path)
    if back != new_bytes:
        raise RuntimeError("write verification failed; did NOT reboot")
    await cm.reboot()
    went_down, new_version = await _wait_for_reboot(cm, timeout)
    return {"ok": new_version is not None, "old_version": old_version,
            "new_version": new_version, "rebooted": went_down,
            "bytes_written": len(new_bytes), "backup": bak,
            "dos_path": dos_path}


def _not_on_nt(cm, tool: str) -> None:
    """COMRADE.EXE is the DOS agent. A Windows NT machine runs COMRADNT.EXE, a service with a driver beside it
    (doc/NT.md): writing the DOS program there and rebooting would update nothing."""
    if ((cm.hello or {}).get("windows") or {}).get("mode") == "nt":
        raise RuntimeError(f"{tool} is for the DOS agent (COMRADE.EXE); this machine runs the Windows NT one "
                           "(COMRADNT.EXE and COMRADNT.SYS), which has no update tool yet (doc/NT.md)")


def _exe_version(path: str):
    """Extract the 'COMRADE/<git-hash>' build tag embedded in a COMRADE.EXE."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None
    i = data.find(b"COMRADE/")
    if i < 0:
        return None
    end = i
    while end < len(data) and 32 <= data[end] < 127:
        end += 1
    return data[i:end].decode("ascii", "replace")


@mcp.tool(name="check_update",
          description="Is the COMRADE on the machine up to date? Compares the build it reports in HELLO with the "
                      "one inside the file on the bridge host ($COMRADE_EXE, default dist/COMRADE.EXE; for a "
                      "Windows NT machine COMRADNT.EXE). Returns {running, available, update_available, build}: "
                      "`build` has each one's source commit and build time, `older: true` when the machine's was "
                      "built before the one here, and a sentence saying so. status and machines_list carry "
                      "the same `build`. Apply with update_agent (DOS agent).")
@_box_op()
async def check_update(host_path: str | None = None, machine: MachineArg = None) -> dict:
    cm = _cm(machine)
    if isinstance(cm, NoAgent):
        cm.refuse()
    running = (cm.hello or {}).get("machine")
    nt = ((cm.hello or {}).get("windows") or {}).get("mode") == "nt"
    if nt:
        host_path = host_path or buildstamp.file_for("COMRADNT")
        b = buildstamp.build(running, host_path)
        available = (b or {}).get("here", None)
        return {"running": running, "available": available["text"] if available else None,
                "update_available": bool(b and b["older"]), "host_path": host_path, "build": b}
    host_path = host_path or bundled_exe() or "dist/COMRADE.EXE"
    available = _exe_version(host_path)
    b = buildstamp.build(running, host_path)
    return {"running": running, "available": available,
            "update_available": (bool(b["older"]) if b and b["here"] else
                                 (available is not None and running is not None and running != available)),
            "host_path": host_path, "build": b}


@mcp.tool(name="run_command",
          description="Type a command at the DOS prompt, run it, and return "
                      "its console output. Polls the output stream until it "
                      "goes idle or the timeout elapses (a console that can't be captured, "
                      "such as DOSBox-X's own DOS: read off the screen, from_screen: true). Requires a shell "
                      "prompt (COMMAND.COM) to be the foreground program. A command "
                      "that replaces the agent (COMRADE /R ..., e.g. to add /connect) "
                      "works too: the link may drop for a moment, the result then has "
                      "agent_restarted: true and the new copy's output.")
@_box_op()
async def run_command(command: str, timeout: float = 30.0,
                      idle_ms: int = 700, machine: MachineArg = None) -> dict:
    cm = _cm(machine)
    async with _typing_lock(cm):
        return await _run_command(cm, command, timeout, idle_ms)


async def _run_command(cm, command: str, timeout: float, idle_ms: int) -> dict:
    loop = asyncio.get_event_loop()
    # Learn the current head of the capture stream (max_bytes=0 -> probe only).
    head = (await cm.read_console(0xFFFFFFFF, 0))["next_seq"]
    hellos = getattr(cm, "hellos", 0)
    await cm.type_pairs(keymap.parse(command + "{Enter}"), _KEY_DELAY_MS, _KEY_BATCH)

    seq = head
    collected: list[str] = []
    overflow = False
    restarted = False
    deadline = loop.time() + timeout
    last_change = loop.time()
    idle = False
    while loop.time() < deadline:
        await asyncio.sleep(0.2)
        # The command replaced the agent (COMRADE /R ...): the new copy's capture starts again from 0, and the
        # link may have been away for a moment meanwhile.
        if getattr(cm, "hellos", 0) != hellos:
            hellos, seq, restarted = cm.hellos, 0, True
            last_change = loop.time()
        # Drain everything available this round.
        got_any = False
        while True:
            try:
                chunk = await cm.read_console(seq, cm.chunk_max or 1024)
            except (TimeoutError, ConnectionError):
                if not restarted and getattr(cm, "hellos", 0) == hellos and not _looks_like_reload(command):
                    raise
                chunk = {"overflow": False, "data": b"", "next_seq": seq}   # the agent is being replaced: wait
                last_change = loop.time()
            overflow = overflow or chunk["overflow"]
            if not chunk["data"]:
                seq = chunk["next_seq"]
                break
            collected.append(console_mod.to_text(chunk["data"]))
            seq = chunk["next_seq"]
            got_any = True
        if got_any:
            last_change = loop.time()
        elif (loop.time() - last_change) * 1000 >= idle_ms:
            idle = True
            break

    # Some consoles never reach the capture hook (INT 29h): DOSBox-X's built-in DOS writes straight to the screen, and
    # so do programs that use the BIOS. Nothing captured: take what the command left on the screen instead.
    from_screen = False
    if not collected and not restarted:
        try:
            said, idle = await _screen_output(cm, command, deadline, idle_ms)
        except (TimeoutError, ConnectionError):
            said = ""
        if said:
            collected, from_screen = [said], True

    return {
        "command": command,
        "idle": idle,
        "timed_out": not idle,
        "elapsed_ms": round((loop.time() - (deadline - timeout)) * 1000),
        "overflow": overflow,
        "text": "".join(collected),
        **({"from_screen": True} if from_screen else {}),
        **({"agent_restarted": True} if restarted else {}),
    }


_PROMPT = re.compile(r"^[A-Za-z]:\\[^<>|\"]*>$")


async def _screen_output(cm, command: str, deadline: float, idle_ms: int) -> tuple[str, bool]:
    """What the command printed, read off the text screen once it's quiet: the lines under the last "...>command", without
    the prompt after them (all of the screen when that line has scrolled away). (text, idle); "" when it isn't in text mode."""
    loop = asyncio.get_event_loop()
    before, since = None, loop.time()
    while True:
        view = screen.render(await cm.get_screen())
        lines = [x.rstrip() for x in view.text.split("\n")]
        while lines and not lines[-1]:
            lines.pop()
        now = "\n".join(lines)
        if now != before:
            before, since = now, loop.time()
        # Back at a prompt that was there a moment ago too, or a program that waits for something: nothing changes any more.
        quiet = (loop.time() - since) * 1000
        at_prompt = bool(lines) and bool(_PROMPT.match(lines[-1]))
        idle = quiet >= (200 if at_prompt else idle_ms)
        if idle or loop.time() >= deadline:
            break
        await asyncio.sleep(0.2)
    typed = command.strip()[:40].lower()
    for i in range(len(lines) - 1, -1, -1):
        head, sep, rest = lines[i].partition(">")
        if sep and typed and rest.strip().lower().startswith(typed[: max(1, view.cols - len(head) - 1)]):
            wrapped = (len(head) + 1 + len(command) + view.cols - 1) // view.cols     # a long command takes several lines
            lines = lines[i + max(1, wrapped):]
            break
    if at_prompt and lines and _PROMPT.match(lines[-1]):
        lines.pop()
    return "\n".join(lines).strip("\n"), idle


def _looks_like_reload(command: str) -> bool:
    """A command that replaces or unloads the resident agent (COMRADE /R, /U): its link may drop meanwhile."""
    c = command.upper()
    return "COMRADE" in c and ("/R" in c or "/U" in c)


def _refuse_unknown_arguments() -> None:
    """A tool called with an argument it doesn't have says so and does nothing. FastMCP drops such arguments, and then a
    misspelt one looks like a tool that does nothing: a model that wrote `type_` saw the screen, but nothing was typed."""
    tools = mcp._tool_manager
    call = tools.call_tool

    async def checked(name, arguments, *args, **kwargs):
        tool = tools.get_tool(name)
        known = list((tool.parameters.get("properties") or {}) if tool else {})
        extra = [a for a in (arguments or {}) if a not in known]
        if tool and extra:
            raise ValueError(f"{name} has no argument {', '.join(map(repr, extra))}; it takes "
                             f"{', '.join(known) or 'none'}. Nothing was done.")
        return await call(name, arguments, *args, **kwargs)
    tools.call_tool = checked


_refuse_unknown_arguments()
