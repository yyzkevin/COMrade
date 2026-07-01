"""RFB/VNC server smoke test — a fake KVM session + a tiny in-process RFB client.
Validates the handshake, a framebuffer update (pixels round-trip), and that
KeyEvent/PointerEvent reach the session. No hardware, no real viewer."""
import socket
import struct
import time

import pytest

np = pytest.importorskip("numpy")

from comrade.kvm.vncserver import VNCServer
from comrade.kvm.avsp import USB


class FakeSession:
    def __init__(self, frame):
        self._frame = frame
        self.frame_seq = 1
        self.keys = []
        self.mice = []

    def ensure(self):
        pass

    def get_frame_np(self):
        return self._frame

    def send_key_code(self, code, down):
        self.keys.append((code, down))

    def mouse(self, x, y, **kw):
        self.mice.append((x, y, kw))


def _recvall(sock, n):
    buf = b""
    while len(buf) < n:
        c = sock.recv(n - len(buf))
        assert c, "server closed early"
        buf += c
    return buf


def test_vnc_handshake_framebuffer_and_input():
    # 4x8 frame: row 0 red, rest black (RGB)
    frame = np.zeros((4, 8, 3), dtype=np.uint8)
    frame[0, :, 0] = 255                              # red row
    sess = FakeSession(frame)
    srv = VNCServer(sess, bind="127.0.0.1", port=0).start()
    try:
        c = socket.create_connection(("127.0.0.1", srv.port), timeout=5)
        c.settimeout(5)
        assert _recvall(c, 12) == b"RFB 003.008\n"   # ProtocolVersion
        c.sendall(b"RFB 003.008\n")
        assert _recvall(c, 2) == bytes([1, 1])        # 1 sec type: None
        c.sendall(bytes([1]))                         # choose None
        assert _recvall(c, 4) == struct.pack(">I", 0)  # SecurityResult OK
        c.sendall(bytes([1]))                         # ClientInit (shared)

        w, h = struct.unpack(">HH", _recvall(c, 4))   # ServerInit
        assert (w, h) == (8, 4)
        _recvall(c, 16)                               # pixel format
        nlen = struct.unpack(">I", _recvall(c, 4))[0]
        _recvall(c, nlen)                             # name

        # non-incremental full-frame request
        c.sendall(struct.pack(">BBHHHH", 3, 0, 0, 0, w, h))
        mtype, nrect = struct.unpack(">BxH", _recvall(c, 4))
        assert mtype == 0 and nrect == 1
        rx, ry, rw, rh, enc = struct.unpack(">HHHHi", _recvall(c, 12))
        assert (rx, ry, rw, rh, enc) == (0, 0, 8, 4, 0)   # Raw, full frame
        px = _recvall(c, rw * rh * 4)                 # default 32bpp
        # default format: value = R<<16|G<<8|B, little-endian -> bytes B,G,R,0
        first = px[0:4]
        assert first == bytes([0, 0, 255, 0])         # red pixel (0,0)
        black = px[4 * 8:4 * 8 + 4]                   # row 1, col 0
        assert black == bytes([0, 0, 0, 0])

        # KeyEvent 'a' down -> USB 'a'
        c.sendall(struct.pack(">BBHI", 4, 1, 0, 0x61))
        # PointerEvent left button at (3,2)
        c.sendall(struct.pack(">BBHH", 5, 1, 3, 2))
        time.sleep(0.3)
        assert (USB["a"], True) in sess.keys
        assert sess.mice and sess.mice[-1][0:2] == (3, 2)
        assert sess.mice[-1][2].get("left") is True
        c.close()
    finally:
        srv.stop()
