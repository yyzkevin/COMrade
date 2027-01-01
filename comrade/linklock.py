"""
linklock.py - cross-process advisory lock for the single DOS serial link.

Every MCP client (each Claude Code / Codex session, the IDE, the desktop app)
launches its OWN ``python -m comrade`` process over stdio.  Left alone, each one
opens the same serial port and drives the box concurrently -- their SYNC-framed
requests interleave on the wire and corrupt each other (this is the "sessions
fight over the link" / "many processes, one tty" problem).

This is a whole-host mutex keyed on the transport target (the serial device
path, or the relay host:port), so at most one comrade process "owns" the link at
a time; the others park until it is handed off.  ``try_acquire`` never blocks
and never steals.  To take the link from a live owner, a session posts a
takeover request in a file next to the lock (``request_takeover``); the owner's
bridge polls for it, lets its current operation finish within the requester's
grace period, then releases.  A request names no PID to signal, so a stale or
stray request can only ever make a comrade bridge yield, nothing else.

POSIX only (``fcntl.flock``); the OS drops the lock automatically if the holder
crashes, so a dead session never wedges the cable.  On a platform without
``fcntl`` (Windows) the lock degrades to a no-op -- coordination is unavailable,
matching the pre-lock behaviour -- which is fine because native serial there goes
through a single-client relay anyway.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import tempfile
import time
import zlib

log = logging.getLogger("comrade.linklock")

try:
    import fcntl
except ImportError:                       # non-POSIX (Windows): no real locking
    fcntl = None


def _slug(target: str) -> str:
    """A filesystem-safe, stable slug for a transport target."""
    s = re.sub(r"[^A-Za-z0-9]+", "_", target).strip("_").lower()
    if len(s) > 64:                     # two long paths with one beginning are two machines
        s = f"{s[:55]}_{zlib.crc32(target.encode()):08x}"
    return s or "default"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:               # exists, just not ours to signal
        return True
    except OSError:
        return False
    return True


class LinkLock:
    """Advisory whole-host lock for one transport target.

    ``try_acquire`` is non-blocking (take-if-free); ``release`` frees the link
    for another session.  While held, the lock file records who owns it so a
    parked session can report the holder.
    """

    def __init__(self, target: str, path: str):
        self.target = target
        self.path = path
        self._fd: int | None = None

    @classmethod
    def for_target(cls, target: str) -> "LinkLock":
        d = os.environ.get("COMRADE_LOCK_DIR") or tempfile.gettempdir()
        path = os.path.join(d, f"comrade-link-{_slug(target)}.lock")
        return cls(target, path)

    @property
    def held(self) -> bool:
        return self._fd is not None

    def try_acquire(self, label: str = "") -> bool:
        """Grab the link if it is free.  Returns False *without blocking* when
        another live session holds it.  On a non-POSIX host, always succeeds."""
        if self._fd is not None:
            return True
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        if fcntl is None:                 # no locking available -> best effort
            self._fd = fd
            self._write_info(label)
            return True
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:                   # EAGAIN / EACCES: someone else holds it
            os.close(fd)
            return False
        self._fd = fd
        self._write_info(label)
        return True

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(self._fd)
        finally:
            self._fd = None

    def read_holder(self) -> dict | None:
        """Best-effort: who does the lock file say owns the link?  Returns
        ``{pid, label, target, since, alive}`` or None when free/unknown.  Reads
        a separate fd, so it does not disturb the lock."""
        try:
            with open(self.path, "r", encoding="utf-8", errors="replace") as fh:
                line = fh.readline().strip()
        except OSError:
            return None
        if not line:
            return None
        parts = line.split("\t")
        try:
            pid = int(parts[0])
        except (ValueError, IndexError):
            return None
        return {
            "pid": pid,
            "label": parts[1] if len(parts) > 1 else "",
            "target": parts[2] if len(parts) > 2 else self.target,
            "since": int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else None,
            "alive": _pid_alive(pid),
        }

    # -- takeover requests (force) ------------------------------------------

    @property
    def req_path(self) -> str:
        return self.path + ".req"

    def request_takeover(self, label: str = "", grace: float = 10.0,
                         margin: float = 5.0) -> dict:
        """Ask the current owner to hand over the link.  The owner may let an
        in-flight operation run until ``grace`` seconds from now; the request
        lapses ``margin`` seconds after that.  Returns the request; pass its
        ``nonce`` to ``withdraw_request``."""
        now = time.time()
        req = {"pid": os.getpid(), "label": label, "nonce": secrets.token_hex(8),
               "grace_until": now + grace, "expires": now + grace + margin}
        tmp = f"{self.req_path}.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(req, fh)
        os.replace(tmp, self.req_path)     # atomic: never seen half-written
        return req

    def read_request(self) -> dict | None:
        """The pending takeover request, or None if there is none or it lapsed."""
        req = self._load_request()
        if req is None or req.get("expires", 0) < time.time():
            return None
        return req

    def withdraw_request(self, nonce: str) -> None:
        """Remove our own request (matched by nonce); leave anyone else's."""
        req = self._load_request()
        if req is not None and req.get("nonce") == nonce:
            try:
                os.remove(self.req_path)
            except OSError:
                pass

    # -- waiting in turn (listed machines, server.py) ------------------------

    def want(self) -> None:
        """Say that this session waits for the link: an owner that only borrows it
        lets go as soon as it is idle.  Repeated while waiting; it lapses in 2 s."""
        try:
            with open(self.path + ".want", "w", encoding="ascii") as fh:
                fh.write(str(os.getpid()))
        except OSError:
            pass

    def wanted(self) -> bool:
        """Is another session waiting for the link now?"""
        try:
            with open(self.path + ".want", encoding="ascii") as fh:
                return time.time() - os.fstat(fh.fileno()).st_mtime < 2 and fh.read() not in ("", str(os.getpid()))
        except OSError:
            return False

    # -- internal ---------------------------------------------------------

    def _load_request(self) -> dict | None:
        try:
            with open(self.req_path, "r", encoding="utf-8") as fh:
                req = json.load(fh)
        except (OSError, ValueError):
            return None
        if not isinstance(req, dict) or not isinstance(req.get("pid"), int):
            return None
        return req

    def _write_info(self, label: str) -> None:
        if self._fd is None:
            return
        info = f"{os.getpid()}\t{label}\t{self.target}\t{int(time.time())}\n"
        try:
            os.ftruncate(self._fd, 0)
            os.lseek(self._fd, 0, os.SEEK_SET)
            os.write(self._fd, info.encode("utf-8", "replace"))
        except OSError:
            pass
