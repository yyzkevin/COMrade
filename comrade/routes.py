"""
routes.py - one DOS machine over two routes at once: the network (COMRADE /connect or /listen) and its serial line.

COMRADE answers on whichever link a request came in on, so the bridge may use both. DualLink looks like one
ConnectionManager to the tools: requests go over the network while it answers (it's the fast one: bulk reads and
writes, screen grabs and memory dumps all go that way), and when a request there gets no answer (or the connection
is gone) it is sent again on the serial line. Two misses in a row and the network is left alone for a while
(DOWN_FOR seconds), then tried again. With only one route up, that one is used.

The high-level operations (read_file, mem_read, ...) are ConnectionManager's own, run against this object: they
only use request(), op_timeout, chunk_max and hello, which follow the route in use.
"""

from __future__ import annotations

import logging
import time

from .connection import ConnectionManager

log = logging.getLogger("comrade.routes")

FAIL_LIMIT = 2          # network misses in a row before it's left alone
DOWN_FOR = 30.0         # ... for this long (s), then tried again


class DualLink:
    def __init__(self, net: ConnectionManager, serial: ConnectionManager, net_name: str = "network",
                 serial_name: str = "serial"):
        self.net, self.serial = net, serial
        self.names = {id(net): net_name, id(serial): serial_name}
        self.fails = 0
        self.down_until = 0.0
        self.failovers = 0

    # -- which route ----------------------------------------------------------

    def net_ok(self) -> bool:
        return self.net.connected.is_set() and time.monotonic() >= self.down_until

    def pick(self) -> ConnectionManager:
        if self.net_ok():
            return self.net
        if self.serial.connected.is_set():
            return self.serial
        if self.net.connected.is_set():
            return self.net                     # marked down, but it's all there is
        return self.serial                      # neither: serial (a CTTY console shows up there)

    def route(self) -> str:
        return self.names[id(self.pick())]

    # -- what the high-level operations read ----------------------------------

    @property
    def op_timeout(self):
        return self.pick().op_timeout

    @property
    def chunk_max(self):
        return self.pick().chunk_max

    @property
    def read_max(self):
        return self.pick().read_max

    @property
    def write_max(self):
        return self.pick().write_max

    @property
    def file_keep(self):
        return self.pick().file_keep

    @property
    def hello(self):
        return self.pick().hello

    @property
    def connected(self):
        return self.pick().connected

    @property
    def hellos(self):
        return self.net.hellos + self.serial.hellos

    @property
    def drops(self):
        return self.net.drops + self.serial.drops

    # -- requests ---------------------------------------------------------------

    async def _either(self, call):
        """`call(route)` on the route in use; on no answer there, on the other one."""
        first = self.pick()
        try:
            res = await call(first)
        except (TimeoutError, ConnectionError) as exc:
            other = self.serial if first is self.net else self.net
            if first is self.net:
                self.fails += 1
                if self.fails >= FAIL_LIMIT:
                    self.down_until = time.monotonic() + DOWN_FOR
                    self.fails = 0
                    log.warning("network route missed %d requests in a row: serial only for %.0fs",
                                FAIL_LIMIT, DOWN_FOR)
            if not other.connected.is_set():
                raise
            self.failovers += 1
            log.info("%s route: %s; sending it again on the %s route", self.names[id(first)], exc,
                     self.names[id(other)])
            return await call(other)
        if first is self.net:
            self.fails = 0
        return res

    async def request(self, op: int, payload: bytes = b"", timeout: float | None = None, **kw):
        return await self._either(lambda r: r.request(op, payload, timeout, **kw))

    async def send_oneway(self, op: int, payload: bytes = b""):
        await self.pick().send_oneway(op, payload)

    async def probe(self, timeout: float | None = None) -> dict:
        return await self._either(lambda r: r.probe(timeout))

    # -- the serial line's own business (speed, a CTTY console, bootstrap) ----------

    def can_set_speed(self) -> bool:
        return self.serial.can_set_speed()

    async def set_speed(self, baud: int) -> bool:
        return await self.serial.set_speed(baud)

    def __getattr__(self, name):
        # console_mode, console_pos/text/write/wait, leave_console_mode, console_prompt: the serial line's
        if name.startswith("console") or name == "leave_console_mode":
            return getattr(self.serial, name)
        raise AttributeError(name)

    def status(self) -> dict:
        cur = self.pick()
        out = cur.status()
        out["route"] = self.names[id(cur)]
        out["routes"] = {self.names[id(c)]: {"connected": c.connected.is_set(), "mode": c.status()["mode"],
                                             "health": c.health()} for c in (self.net, self.serial)}
        if time.monotonic() < self.down_until:
            out["routes"][self.names[id(self.net)]]["skipped_for_s"] = round(self.down_until - time.monotonic())
        out["failovers"] = self.failovers
        if not out["connected"] and self.serial.console_mode:
            out["mode"] = "console"
        return out


# The operations built on request(): ConnectionManager's own, run against a DualLink.
for _name in ("reboot", "ping", "get_screen", "send_keys", "send_keys_raw", "type_pairs", "type_scancode_keys",
              "read_console", "_request_retry_busy", "_read_chunk", "read_file", "write_file", "file_hash",
              "read_file_to", "write_file_from", "list_dir", "file_attr", "mem_read", "mem_write", "io_in", "io_out"):
    setattr(DualLink, _name, getattr(ConnectionManager, _name))
