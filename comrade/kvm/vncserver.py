"""
vncserver.py — re-serve a KVMSession as a VNC (RFB) server.

The Avocent appliance is single-path: once we hold the KVM channel, nobody else
(not even the vendor viewer) can watch. So we make OUR session the one connection
and mirror it over RFB — the agent and a human both attach here. A standard VNC
viewer then shows the live screen full-rate and can move the mouse / type, sharing
the same KVMSession the agent drives.

Minimal but real RFB 3.3/3.8: security None, Raw encoding, honors the client's
SetPixelFormat (32/16-bpp true-colour), sends only the changed bounding box per
frame (cheap dirty-rect diff), and relays KeyEvent/PointerEvent back to the target.

Pure Python; needs numpy (frame diff/encode). Bind to 127.0.0.1 by default — RFB
"None" auth is unauthenticated, so expose it only over localhost / an SSH tunnel
unless you know what you're doing.
"""
from __future__ import annotations

import logging
import socket
import struct
import threading
import time

from .avsp import USB, char_to_usb

log = logging.getLogger("kvm.vnc")

# X11 keysym -> USB HID usage code (modifiers/specials; printable ASCII handled below)
_KEYSYM = {
    0xFF08: USB["BACKSPACE"], 0xFF09: USB["TAB"], 0xFF0D: USB["ENTER"],
    0xFF1B: USB["ESC"], 0xFFFF: USB["DELETE"], 0xFF63: USB["INSERT"],
    0xFF50: USB["HOME"], 0xFF57: USB["END"], 0xFF55: USB["PGUP"], 0xFF56: USB["PGDN"],
    0xFF51: USB["LEFT"], 0xFF52: USB["UP"], 0xFF53: USB["RIGHT"], 0xFF54: USB["DOWN"],
    0xFFE1: USB["LSHIFT"], 0xFFE2: USB["RSHIFT"], 0xFFE3: USB["LCTRL"],
    0xFFE4: USB["RCTRL"], 0xFFE9: USB["LALT"], 0xFFEA: USB["RALT"],
    0xFFEB: USB["LGUI"], 0xFFEC: USB["RGUI"], 0xFFE5: USB["CAPS"],
    0xFF8D: USB["ENTER"], 0x20: USB["SPACE"],
}
for _i in range(12):                       # F1..F12
    _KEYSYM[0xFFBE + _i] = USB[f"F{_i+1}"]


def _keysym_to_usb(keysym: int):
    if keysym in _KEYSYM:
        return _KEYSYM[keysym]
    if 0x20 <= keysym <= 0x7E:             # printable ASCII -> physical key
        try:
            return char_to_usb(chr(keysym))[0]   # ignore shift; viewer sends it separately
        except ValueError:
            return None
    return None


class _PixelFormat:
    """RFB pixel format we send in; updated if the client sends SetPixelFormat."""
    def __init__(self):
        self.bpp = 32; self.depth = 24; self.big_endian = 0; self.true_colour = 1
        self.r_max = 255; self.g_max = 255; self.b_max = 255
        self.r_shift = 16; self.g_shift = 8; self.b_shift = 0

    def to_bytes(self):
        return struct.pack(">BBBBHHHBBB3x", self.bpp, self.depth, self.big_endian,
                           self.true_colour, self.r_max, self.g_max, self.b_max,
                           self.r_shift, self.g_shift, self.b_shift)

    def load(self, b: bytes):
        (self.bpp, self.depth, self.big_endian, self.true_colour,
         self.r_max, self.g_max, self.b_max,
         self.r_shift, self.g_shift, self.b_shift) = struct.unpack(">BBBBHHHBBB3x", b)

    def encode(self, sub):
        """numpy (h,w,3) uint8 -> RFB pixel bytes in this format."""
        import numpy as np
        r = sub[:, :, 0].astype(np.uint32)
        g = sub[:, :, 1].astype(np.uint32)
        b = sub[:, :, 2].astype(np.uint32)
        if self.r_max != 255: r = r * self.r_max // 255
        if self.g_max != 255: g = g * self.g_max // 255
        if self.b_max != 255: b = b * self.b_max // 255
        val = (r << self.r_shift) | (g << self.g_shift) | (b << self.b_shift)
        if self.bpp == 32:
            dt = ">u4" if self.big_endian else "<u4"
        elif self.bpp == 16:
            dt = ">u2" if self.big_endian else "<u2"
        else:
            dt = "u1"
        return val.astype(dt).tobytes()


class VNCServer:
    def __init__(self, session, bind="127.0.0.1", port=5900, name="comrade-kvm"):
        self.session = session
        self.bind = bind
        self.port = port
        self.name = name
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.clients = 0

    def start(self):
        import numpy  # noqa: F401 — fail fast with a clear error if missing
        self.session.ensure()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((self.bind, self.port))
        self.port = self._sock.getsockname()[1]   # resolve if port=0 (ephemeral)
        self._sock.listen(4)
        self._stop.clear()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        log.info("VNC server on %s:%d", self.bind, self.port)
        return self

    def stop(self):
        self._stop.set()
        try:
            if self._sock:
                self._sock.close()
        except Exception:
            pass

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, addr = self._sock.accept()
            except OSError:
                break
            threading.Thread(target=self._client, args=(conn, addr),
                             daemon=True).start()

    # --- per-client ---
    @staticmethod
    def _recvall(conn, n):
        buf = b""
        while len(buf) < n:
            c = conn.recv(n - len(buf))
            if not c:
                raise ConnectionError("client closed")
            buf += c
        return buf

    def _client(self, conn, addr):
        self.clients += 1
        log.info("VNC client %s connected", addr)
        try:
            conn.sendall(b"RFB 003.008\n")
            client_ver = self._recvall(conn, 12)
            # security: offer only None(1)
            if client_ver >= b"RFB 003.007":
                conn.sendall(bytes([1, 1]))                 # count=1, type None
                self._recvall(conn, 1)                       # client picks
                conn.sendall(struct.pack(">I", 0))           # SecurityResult OK
            else:  # 3.3: server dictates
                conn.sendall(struct.pack(">I", 1))
            self._recvall(conn, 1)                            # ClientInit (shared flag)

            pf = _PixelFormat()
            # wait for a frame so we know the size
            frame = self._wait_frame(2.0)
            h, w = frame.shape[:2]
            name = self.name.encode()
            conn.sendall(struct.pack(">HH", w, h) + pf.to_bytes()
                         + struct.pack(">I", len(name)) + name)

            prev = None
            while not self._stop.is_set():
                mtype = self._recvall(conn, 1)[0]
                if mtype == 0:                               # SetPixelFormat
                    pf.load(self._recvall(conn, 3 + 16)[3:])
                    prev = None                              # force full redraw
                elif mtype == 2:                             # SetEncodings
                    n = struct.unpack(">H", self._recvall(conn, 3)[1:])[0]
                    self._recvall(conn, 4 * n)               # we only use Raw
                elif mtype == 3:                             # FramebufferUpdateRequest
                    incr = self._recvall(conn, 9)[0]
                    prev = self._send_update(conn, pf, prev, bool(incr))
                elif mtype == 4:                             # KeyEvent
                    body = self._recvall(conn, 7)
                    down = body[0]
                    keysym = struct.unpack(">I", body[3:7])[0]
                    code = _keysym_to_usb(keysym)
                    if code:
                        self.session.send_key_code(code, bool(down))
                elif mtype == 5:                             # PointerEvent
                    mask, x, y = struct.unpack(">BHH", self._recvall(conn, 5))
                    self.session.mouse(
                        x, y, left=bool(mask & 1), middle=bool(mask & 2),
                        right=bool(mask & 4),
                        wheel=(1 if mask & 8 else -1 if mask & 16 else 0))
                elif mtype == 6:                             # ClientCutText (ignore)
                    ln = struct.unpack(">I", self._recvall(conn, 7)[3:])[0]
                    self._recvall(conn, ln)
                else:
                    break
        except (ConnectionError, OSError):
            pass
        finally:
            self.clients -= 1
            try:
                conn.close()
            except Exception:
                pass
            log.info("VNC client %s disconnected", addr)

    def _wait_frame(self, timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            f = self.session.get_frame_np()
            if f is not None:
                return f
            time.sleep(0.05)
        raise ConnectionError("no video frame available")

    def _send_update(self, conn, pf, prev, incremental):
        import numpy as np
        # for incremental requests, wait briefly for a new frame
        if incremental:
            start_seq = self.session.frame_seq
            end = time.monotonic() + 1.0
            while self.session.frame_seq == start_seq and time.monotonic() < end:
                time.sleep(0.005)
        cur = self.session.get_frame_np()
        if cur is None:
            conn.sendall(struct.pack(">BxH", 0, 0))          # 0 rectangles
            return prev
        h, w = cur.shape[:2]
        if prev is None or prev.shape != cur.shape or not incremental:
            x0, y0, x1, y1 = 0, 0, w, h                      # full frame
        else:
            mask = np.any(cur != prev, axis=2)
            if not mask.any():
                conn.sendall(struct.pack(">BxH", 0, 0))      # nothing changed
                return cur
            ys = np.where(mask.any(axis=1))[0]
            xs = np.where(mask.any(axis=0))[0]
            x0, y0, x1, y1 = int(xs[0]), int(ys[0]), int(xs[-1]) + 1, int(ys[-1]) + 1
        sub = cur[y0:y1, x0:x1]
        data = pf.encode(sub)
        hdr = struct.pack(">BxH", 0, 1)                       # FramebufferUpdate, 1 rect
        rect = struct.pack(">HHHHi", x0, y0, x1 - x0, y1 - y0, 0)  # Raw
        conn.sendall(hdr + rect + data)
        return cur

    def status(self) -> dict:
        return {"running": bool(self._thread and self._thread.is_alive()),
                "bind": self.bind, "port": self.port, "clients": self.clients}
