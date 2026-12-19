"""
session.py — a persistent, background-serviced KVM session to one DSR target.

The Avocent appliance needs constant heartbeats + video-frame confirms or it drops
the session, and a TLS socket isn't safe for concurrent read/write from multiple
threads. So ONE background thread owns all socket I/O: it heartbeats, decodes the
live DVC15 video into a framebuffer, confirms frames, and drains an input queue
(keystrokes/mouse). MCP tools only enqueue input or snapshot the framebuffer.

The session connects lazily and tears itself down after an idle timeout, so we
don't hog the appliance's single KVM path (it's a fragile 2015 box).
"""
from __future__ import annotations

import logging
import queue
import selectors
import struct
import threading
import time

from .avsp import open_session, USB, PATTERN, _be16
from .dvc import DVC15Decoder
from . import keys as keymap

log = logging.getLogger("kvm.session")
RES_TYPES = (0x8200, 0x8206)


def _frame_packets(buf):
    out = []
    while len(buf) >= 8:
        ln = struct.unpack(">H", buf[6:8])[0]
        if ln < 8 or len(buf) < ln:
            break
        out.append(buf[:ln]); buf = buf[ln:]
    return out, buf


class KVMSession:
    def __init__(self, host, user, password, index,
                 idle_timeout=90.0, depth=15):
        self.host, self.user, self.password = host, user, password
        self.index = index
        self.idle_timeout = idle_timeout
        self.depth = depth
        self._cmds: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._err: str | None = None
        self._dec = DVC15Decoder()
        self._caps = None
        self._label = ""
        self._last_activity = 0.0
        self._connected = False
        self._frame_seq = 0

    # ---- public API (called from MCP tool threads) ----
    def ensure(self, timeout=25.0):
        """Connect if not already running; block until the video session is ready."""
        with self._lock:
            if self._thread and self._thread.is_alive():
                self._last_activity = time.monotonic()
                return
            self._stop.clear(); self._ready.clear(); self._err = None
            self._dec = DVC15Decoder(); self._caps = None; self._connected = False
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
        if not self._ready.wait(timeout):
            raise RuntimeError(self._err or "KVM session did not become ready in time")
        if self._err:
            raise RuntimeError(self._err)

    def send_keys(self, keystr: str):
        self.ensure()
        events = keymap.parse(keystr, caps_on=bool(self._caps))
        self._cmds.put(("keys", events))

    def key_event(self, key: str, down: bool):
        """Hold (down=True) or release (down=False) a single key — for games /
        held keys. Real hardware make/break, no agent needed."""
        self.ensure()
        mods, code = keymap.resolve_one(key)
        self._cmds.put(("keyevent", (mods, code, down)))

    def send_key_code(self, usb_code: int, down: bool):
        """Hold/release a key by raw USB HID usage code (used by the VNC bridge,
        which already has HID codes from keysyms)."""
        self.ensure()
        self._cmds.put(("keyevent", ([], usb_code, down)))

    def mouse(self, x, y, left=False, right=False, middle=False, wheel=0):
        self.ensure()
        self._cmds.put(("mouse", (x, y, left, right, middle, wheel)))

    def click(self, x, y, button="left"):
        self.ensure()
        self._cmds.put(("click", (x, y, button)))

    def screenshot_png(self, wait: float = 8.0) -> bytes:
        """Return the current framebuffer as PNG bytes (consistent snapshot).
        Waits up to `wait` seconds for the first video frame to arrive."""
        self.ensure()
        import io
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            with self._lock:
                if self._dec.fb:
                    img = self._dec.to_pil()
                    buf = io.BytesIO(); img.save(buf, format="PNG")
                    return buf.getvalue()
            if self._err:
                break
            time.sleep(0.2)
        raise RuntimeError(self._err or
                           "no video within timeout (target may have no signal)")

    @property
    def frame_seq(self) -> int:
        """Increments each time a batch of video packets is decoded — poll it to
        know when a new frame is available without copying pixels."""
        return self._frame_seq

    def get_frame_np(self):
        """Latest framebuffer as a numpy (H, W, 3) uint8 array, or None if no
        video yet. Cheap enough for a realtime read loop."""
        self.ensure()
        with self._lock:
            if not self._dec.fb:
                return None
            return self._dec.to_np()

    def status(self) -> dict:
        alive = bool(self._thread and self._thread.is_alive())
        return {"connected": self._connected, "thread_alive": alive,
                "target_index": self.index, "label": self._label,
                "resolution": [self._dec.width, self._dec.height] if self._dec.fb else None,
                "caps_lock": self._caps, "error": self._err}

    def close(self):
        self._stop.set()
        t = self._thread
        if t:
            t.join(timeout=5)

    # ---- background worker (owns all socket I/O) ----
    def _run(self):
        tc = cli = None
        try:
            tc, cli, target = open_session(self.host, self.user, self.password,
                                           self.index, video=True)
            self._label = target.label
            self._connected = True
            cli._send_packet(0x0204)             # KB LED status (learn caps)
            cli._send_packet(0x0303)             # GETINPUTRESOLUTION
            sel = selectors.DefaultSelector()
            sel.register(cli.sock, selectors.EVENT_READ, "ctrl")
            sel.register(cli.vsock, selectors.EVENT_READ, "video")
            self._ready.set()                    # tools may proceed
            self._last_activity = time.monotonic()

            started = False
            confirm = 0
            cbuf = vbuf = b""
            last_hb = last_refresh = last_resreq = 0.0

            def start_video(w, h):
                cli._send_packet(0x0403, bytes([0, self.depth & 0xFF, 1, 0]))
                cli._send_packet(0x0302, struct.pack(">HH", w, h))
                cli._send_packet(0x0301)

            while not self._stop.is_set():
                now = time.monotonic()
                if now - self._last_activity > self.idle_timeout:
                    log.info("KVM idle timeout; disconnecting"); break
                if now - last_hb > 1.5:
                    cli.heartbeat(); last_hb = now
                if not started and now - last_resreq > 1.0:
                    cli._send_packet(0x0303); last_resreq = now    # poll for resolution
                if started and now - last_refresh > 1.0:
                    cli._send_packet(0x0301); last_refresh = now   # keep frame fresh
                if confirm:
                    p = bytearray(16); p[0:4] = PATTERN
                    p[4:6] = _be16(0); p[6:8] = _be16(16); p[8] = confirm & 0xFF
                    cli.vsock.sendall(bytes(p)); confirm = 0

                # drain queued input
                try:
                    while True:
                        kind, arg = self._cmds.get_nowait()
                        self._do_cmd(cli, kind, arg)
                        self._last_activity = time.monotonic()
                except queue.Empty:
                    pass

                for key, _ in sel.select(timeout=0.2):
                    data = key.fileobj.recv(65536)
                    if not data:
                        raise ConnectionError("appliance closed the session")
                    if key.data == "ctrl":
                        cbuf += data
                        pkts, cbuf = _frame_packets(cbuf)
                        for pk in pkts:
                            pt = struct.unpack(">H", pk[4:6])[0]
                            if pt == 0x8100 and len(pk) > 8:
                                self._caps = bool(pk[8] & 4)
                            elif pt in RES_TYPES and len(pk) >= 12 and not started:
                                w = struct.unpack(">H", pk[8:10])[0]
                                h = struct.unpack(">H", pk[10:12])[0]
                                if 0 < w <= 2400 and 0 < h <= 2400:
                                    start_video(w, h); started = True
                    else:
                        vbuf += data
                        pkts, vbuf = _frame_packets(vbuf)
                        if pkts:
                            with self._lock:
                                for pk in pkts:
                                    confirm += 1
                                    self._dec.feed_packet(pk)
                                self._frame_seq += 1
        except Exception as exc:  # noqa: BLE001
            self._err = str(exc)
            log.warning("KVM session ended: %s", exc)
            self._ready.set()
        finally:
            self._connected = False
            try:
                if cli: cli.close()
            except Exception:
                pass
            try:
                if tc: tc.logout()
            except Exception:
                pass

    def _do_cmd(self, cli, kind, arg):
        if kind == "keys":
            for mods, code in arg:
                for m in mods:
                    cli.key(m, True)
                cli.tap(code, hold=0.03)
                for m in reversed(mods):
                    cli.key(m, False)
                time.sleep(0.02)
        elif kind == "keyevent":
            mods, code, down = arg
            if down:
                for m in mods:
                    cli.key(m, True)
                cli.key(code, True)
            else:
                cli.key(code, False)
                for m in reversed(mods):
                    cli.key(m, False)
        elif kind == "mouse":
            x, y, l, r, mid, wheel = arg
            cli.mouse(x, y, left=l, right=r, middle=mid, wheel=wheel)
        elif kind == "click":
            x, y, button = arg
            cli.click(x, y, button=button)
