"""
dsr.avsp — pure-Python AVSP client for the Avocent DSR1031 (no TLS, no Java).

Verified facts (decompiled source + live appliance 192.168.86.11):
  * Port 2068 starts with a plaintext APCP session-setup, NOT TLS.
  * APCP connectionType=1 (CLEARTEXT) is accepted -> whole session is plaintext.
  * After APCP (tcp_port==0 => same socket), send the AVSP "BEEF" login with
    user + one-time ticket (1AVCT-<sessionid> from the JNLP).
  * Then heartbeat + KB-status request, then keyboard/mouse packets.

All fields big-endian. See docs/AVSP_HANDSHAKE.md and docs/INPUT_ENCODING.md.
"""
from __future__ import annotations

import os
import socket
import ssl
import struct
import time

from .ticket import AvspTarget

# APCP
APCP_MSG_REQUEST = 0x0100
APCP_MSG_SETUP_OK = 0x8100
CONN_CLEARTEXT, CONN_RC4, CONN_SSL_ANON, CONN_SSL_CERT = 1, 2, 4, 8
PROTO_AVSP_PRIMARY = 3      # control / keyboard / mouse socket
PROTO_AVSP_SECONDARY = 4    # video socket

# AVSP
PATTERN = b"BEEF"
OP_LOGIN = 0x0100
RESP_LOGIN_STATUS = 0x8300
RESP_VIDEO_CONNECT = 0x0084

CMD_KEYBOARD = 0x0200
CMD_MOUSE_ABS = 0x0201
CMD_MOUSE_REL = 0x0209
CMD_KBLED_STATUS = 0x0204
CMD_HEARTBEAT = 0x0400

LOGIN_STATUS = {
    0: "SUCCESS", 1: "INVALID_USER_NAME", 2: "INVALID_PASSWORD",
    3: "CHANNEL_ACCESS_DENIED", 4: "CHANNEL_IN_USE", 5: "CHANNEL_NOT_FOUND",
    6: "SERVER_NOT_AVAILABLE_CAN_PREEMPT", 7: "IN_USE_BY_LOCAL_USER",
    8: "ALL_CHANNELS_IN_USE", 9: "INSUFFICIENT_ACCESS_RIGHTS",
    10: "USER_LOCKED_OUT", 22: "NETWORK_AUTH_SERVER_ERROR",
    23: "INVALID_EXPIRED_CERT", 100: "CONNECTION_FAILED_NETWORK_PROBLEM",
}

# --- USB HID usage codes (Keyboard/Keypad page) ---
USB = {
    "ENTER": 40, "ESC": 41, "BACKSPACE": 42, "TAB": 43, "SPACE": 44,
    "MINUS": 45, "EQUAL": 46, "LBRACKET": 47, "RBRACKET": 48, "BACKSLASH": 49,
    "SEMICOLON": 51, "QUOTE": 52, "GRAVE": 53, "COMMA": 54, "DOT": 55, "SLASH": 56,
    "CAPS": 57, "LCTRL": 224, "LSHIFT": 225, "LALT": 226, "LGUI": 227,
    "RCTRL": 228, "RSHIFT": 229, "RALT": 230, "RGUI": 231,
    "LEFT": 80, "RIGHT": 79, "UP": 82, "DOWN": 81,
    "HOME": 74, "END": 77, "PGUP": 75, "PGDN": 78, "INSERT": 73, "DELETE": 76,
}
for _i in range(26):  # a-z -> 4..29
    USB[chr(ord("a") + _i)] = 4 + _i
USB["1"], USB["2"], USB["3"], USB["4"], USB["5"] = 30, 31, 32, 33, 34
USB["6"], USB["7"], USB["8"], USB["9"], USB["0"] = 35, 36, 37, 38, 39
for _n in range(12):  # F1..F12 -> 58..69
    USB[f"F{_n+1}"] = 58 + _n

# printable char -> (usb_code, needs_shift)
_SHIFTED = {
    "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7",
    "*": "8", "(": "9", ")": "0", "_": "MINUS", "+": "EQUAL", "{": "LBRACKET",
    "}": "RBRACKET", "|": "BACKSLASH", ":": "SEMICOLON", '"': "QUOTE",
    "~": "GRAVE", "<": "COMMA", ">": "DOT", "?": "SLASH",
}
_UNSHIFTED = {
    "-": "MINUS", "=": "EQUAL", "[": "LBRACKET", "]": "RBRACKET",
    "\\": "BACKSLASH", ";": "SEMICOLON", "'": "QUOTE", "`": "GRAVE",
    ",": "COMMA", ".": "DOT", "/": "SLASH", " ": "SPACE", "\n": "ENTER",
    "\t": "TAB",
}


def char_to_usb(ch: str) -> tuple[int, bool]:
    """Return (usb_code, needs_shift) for a single character."""
    if ch.isalpha() and ch.lower() in USB:
        return USB[ch.lower()], ch.isupper()
    if ch in USB:  # digits
        return USB[ch], False
    if ch in _UNSHIFTED:
        return USB[_UNSHIFTED[ch]], False
    if ch in _SHIFTED:
        return USB[_SHIFTED[ch]], True
    raise ValueError(f"no USB mapping for {ch!r}")


def _be16(v: int) -> bytes:
    return struct.pack(">H", v & 0xFFFF)


class AVSPClient:
    def __init__(self, target: AvspTarget, conn_type: int = CONN_SSL_CERT,
                 debug: bool = False):
        self.t = target
        self.conn_type = conn_type
        self.debug = debug
        self.sock: socket.socket | None = None
        self.vsock: socket.socket | None = None
        self.client_random = struct.unpack(">i", os.urandom(4))[0] & 0x7FFFFFFF
        self.appliance_random = 0
        self.video_socket_used = False
        self.video_encrypted = False
        self._last_ctrl = 0.0      # last control-socket send (for heartbeat pacing)

    def _log(self, *a):
        if self.debug:
            print("[avsp]", *a)

    # --- low-level io ---
    def _recv_exact(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError(f"peer closed (wanted {n}, got {len(buf)})")
            buf += chunk
        return buf

    # --- generic APCP + TLS channel setup (used for control AND video) ---
    @staticmethod
    def _recv_n(sock, n):
        buf = b""
        while len(buf) < n:
            c = sock.recv(n - len(buf))
            if not c:
                raise ConnectionError("peer closed during APCP")
            buf += c
        return buf

    def _open_channel(self, protocol: int):
        """Connect 2068, do plaintext APCP session-setup (the appliance requires
        this BEFORE TLS), honor any reconnect port, then TLS-wrap. Returns a
        ready socket. protocol = PRIMARY (control) or SECONDARY (video)."""
        sock = socket.create_connection((self.t.appliance_ip, 2068), timeout=15)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        req = (b"APCP" + struct.pack(">i", 53) + _be16(APCP_MSG_REQUEST)
               + _be16(0) + bytes([protocol, 0, 0, 0])
               + struct.pack(">i", self.conn_type) + bytes([32]) + os.urandom(32))
        sock.sendall(req)
        head = self._recv_n(sock, 8)
        if head[0:4] != b"APCP":
            raise ConnectionError(f"bad APCP reply: {head[:8].hex()}")
        length = struct.unpack(">i", head[4:8])[0]
        body = head + self._recv_n(sock, max(0, length - 8))
        mtype = struct.unpack(">H", body[8:10])[0]
        if mtype != APCP_MSG_SETUP_OK:
            raise ConnectionError(f"APCP setup rejected, type=0x{mtype:04x}")
        # caps = the transport the APPLIANCE chose for this channel (may differ
        # from what we requested): 0x1 cleartext, 0x2 rc4, 0x4 ssl-anon, 0x8 ssl-cert.
        caps = struct.unpack(">i", body[14:18])[0]
        tcp_port = struct.unpack(">H", body[18:20])[0]
        self._log(f"APCP proto={protocol} ok caps=0x{caps:x} reconnect_port={tcp_port}")
        if tcp_port:
            sock.close()
            sock = socket.create_connection((self.t.appliance_ip, tcp_port), timeout=15)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if caps in (CONN_SSL_CERT, CONN_SSL_ANON):
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            try:
                ctx.minimum_version = ssl.TLSVersion.TLSv1
            except Exception:
                pass
            ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
            sock = ctx.wrap_socket(sock, server_hostname=None,
                                   do_handshake_on_connect=True)
            self._log(f"TLS up ({'video' if protocol == PROTO_AVSP_SECONDARY else 'ctrl'}): "
                      f"{sock.version()} {sock.cipher()[0]}")
        elif caps == CONN_RC4:
            raise NotImplementedError("appliance chose RC4 transport (not implemented)")
        # caps == cleartext -> use the raw socket as-is
        return sock

    # --- AVSP login ---
    def _login(self):
        user = self.t.user.encode("utf-8")
        pw = self.t.ticket.encode("utf-8")
        body = bytearray()
        body += PATTERN
        body += _be16(OP_LOGIN)
        body += _be16(216)
        body += bytes([len(user)]) + user + b"\x00" * (96 - len(user))
        body += bytes([len(pw)]) + pw + b"\x00" * (96 - len(pw))
        body += b"\x00" * 8                       # RIP ID (use port instead)
        body += bytes([self.t.port & 0xFF])       # JNLP p:
        body += bytes([self.t.channel & 0xFF])    # JNLP c:
        body += struct.pack(">i", self.client_random)
        assert len(body) == 216, len(body)
        self.sock.sendall(bytes(body))

        # response: skip until recognition word "BEEF"
        recog = 0
        for _ in range(64):
            recog = struct.unpack(">I", self._recv_exact(4))[0]
            if recog != 0:
                break
        if recog != 0x42454546:
            raise ConnectionError(f"login: bad recognition word 0x{recog:08x}")
        mtype = struct.unpack(">H", self._recv_exact(2))[0]
        if mtype != RESP_LOGIN_STATUS:
            raise ConnectionError(f"login: unexpected resp type 0x{mtype:04x}")
        self._recv_exact(2)                        # length (discard)
        status = self._recv_exact(1)[0]
        self._recv_exact(2)                        # skip 2
        flags = self._recv_exact(1)[0]
        self.appliance_random = struct.unpack(">i", self._recv_exact(4))[0]
        ulen = self._recv_exact(1)[0]
        uname = self._recv_exact(96)[:ulen].split(b"\x00")[0]
        self.video_socket_used = (flags & 1) == 0
        self.video_encrypted = (flags & 2) != 0
        self._log(f"login status={status} ({LOGIN_STATUS.get(status, '?')}) "
                  f"flags=0x{flags:02x} appliance_user={uname!r} "
                  f"appliance_random={self.appliance_random}")
        if status != 0:
            raise PermissionError(
                f"AVSP login failed: {status} {LOGIN_STATUS.get(status, 'UNKNOWN')}")

    # --- packets ---
    def _send_packet(self, ptype: int, payload: bytes = b""):
        body = bytearray(16)            # min len 16, zeroed
        body[0:4] = PATTERN
        body[4:6] = _be16(ptype)
        total = max(16, 8 + len(payload))
        body[6:8] = _be16(total)
        if len(payload) > 8:
            body += b"\x00" * (len(payload) - 8)
        body[8:8 + len(payload)] = payload
        self.sock.sendall(bytes(body[:total]))
        self._last_ctrl = time.monotonic()

    def maybe_heartbeat(self, interval: float = 2.0):
        """Send a control-socket heartbeat if it has been idle. The appliance
        drops the session after ~5s of control-channel silence, so call this
        from any long-running read loop (e.g. while sampling video)."""
        if time.monotonic() - self._last_ctrl > interval:
            self._send_packet(CMD_HEARTBEAT)

    def start_session(self):
        """Send the two session-start packets the real client emits AFTER both
        channels are connected: heartbeat then keyboard-LED status request."""
        self._send_packet(CMD_HEARTBEAT)
        self._send_packet(CMD_KBLED_STATUS)
        self._last_ctrl = time.monotonic()

    # --- public api ---
    def connect(self, start: bool = True):
        """Open control channel + AVSP login. With start=True also fires the
        session-start packets (correct for keyboard-only use, no video). For a
        full session, call connect(start=False), then connect_video(), then
        start_session() — matching the official client's ordering."""
        self.sock = self._open_channel(PROTO_AVSP_PRIMARY)
        self._login()
        if start:
            self.start_session()
        return self

    def connect_video(self):
        """Open the secondary (video) channel and complete the video handshake.
        Must be called after connect() (needs client/appliance randoms)."""
        self.vsock = self._open_channel(PROTO_AVSP_SECONDARY)
        # video-connect handshake: 00 00 00 00 | 01 | 01 | u16(16) | cR | aR
        msg = (b"\x00\x00\x00\x00" + bytes([1, 1]) + _be16(16)
               + struct.pack(">i", self.client_random)
               + struct.pack(">i", self.appliance_random))
        self.vsock.sendall(msg)
        recog = struct.unpack(">I", self._vrecv(4))[0]
        mtype = struct.unpack(">h", self._vrecv(2))[0]
        if mtype != RESP_VIDEO_CONNECT:
            raise ConnectionError(f"video connect bad type 0x{mtype & 0xFFFF:04x}")
        self._vrecv(2)                          # length
        status = self._vrecv(1)[0]
        self._vrecv(7)                          # skip
        self._log(f"video connect status={status}")
        if status != 0:
            raise ConnectionError(f"video connect failed status={status}")
        return self

    def _vrecv(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            c = self.vsock.recv(n - len(buf))
            if not c:
                raise ConnectionError("video peer closed")
            buf += c
        return buf

    def vrecv_packet(self) -> tuple[int, bytes]:
        head = self._vrecv(8)
        ptype = struct.unpack(">H", head[4:6])[0]
        plen = struct.unpack(">H", head[6:8])[0]
        rest = self._vrecv(plen - 8) if plen > 8 else b""
        return ptype, head + rest

    def video_send(self, ptype: int, payload: bytes = b""):
        body = bytearray(16)
        body[0:4] = PATTERN
        body[4:6] = _be16(ptype)
        total = max(16, 8 + len(payload))
        body[6:8] = _be16(total)
        if len(payload) > 8:
            body += b"\x00" * (len(payload) - 8)
        body[8:8 + len(payload)] = payload
        self.vsock.sendall(bytes(body[:total]))

    def recv_packet(self) -> tuple[int, bytes]:
        """Read one AVSP packet; return (type, full_packet_bytes)."""
        head = self._recv_exact(8)
        ptype = struct.unpack(">H", head[4:6])[0]
        plen = struct.unpack(">H", head[6:8])[0]
        rest = self._recv_exact(plen - 8) if plen > 8 else b""
        return ptype, head + rest

    def wait_for(self, want_type: int, timeout: float = 3.0):
        """Read packets until one of want_type arrives; return its bytes or None."""
        self.sock.settimeout(timeout)
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                ptype, data = self.recv_packet()
            except (socket.timeout, TimeoutError):
                return None
            if ptype == want_type:
                return data
        return None

    def request_led_status(self):
        self._send_packet(CMD_KBLED_STATUS)

    @staticmethod
    def parse_leds(pkt: bytes) -> dict:
        """Decode a RESPONSE_KEYBOARD_LEDSTATUS (0x8100) packet (byte 8 bitmap)."""
        b = pkt[8] if len(pkt) > 8 else 0
        return {"scroll": bool(b & 1), "num": bool(b & 2),
                "caps": bool(b & 4), "kana": bool(b & 8), "raw": b}

    def get_caps_state(self, timeout: float = 3.0):
        """Query the target's Caps Lock LED state. Returns True/False, or None if
        no LED status came back. Only reliable on a control-only session where
        nothing else is concurrently reading the control socket."""
        self.request_led_status()
        pkt = self.wait_for(0x8100, timeout)
        return self.parse_leds(pkt)["caps"] if pkt else None

    def heartbeat(self):
        self._send_packet(CMD_HEARTBEAT)

    def key(self, usb_code: int, down: bool):
        """Send one keyboard make(down)/break(up) event by USB HID usage code."""
        payload = bytes([1, 0 if down else 1, (usb_code >> 8) & 0xFF, usb_code & 0xFF])
        self._send_packet(CMD_KEYBOARD, payload)

    def tap(self, usb_code: int, hold: float = 0.01):
        self.key(usb_code, True)
        time.sleep(hold)
        self.key(usb_code, False)

    def type_text(self, text: str, cps: float = 20.0, respect_caps: bool = True):
        """Type a string, handling shift for capitals/symbols.

        With respect_caps=True the target's current Caps Lock state is read once
        and compensated for, so letters land in their literal case regardless of
        whether Caps Lock is on at the target (Caps inverts letter case only —
        digits/symbols are unaffected)."""
        caps_on = False
        if respect_caps:
            caps_on = bool(self.get_caps_state())
        delay = 1.0 / cps if cps else 0
        for ch in text:
            code, shift = char_to_usb(ch)
            if ch.isalpha() and caps_on:
                shift = not shift            # Caps Lock already inverts letter case
            if shift:
                self.key(USB["LSHIFT"], True)
            self.tap(code)
            if shift:
                self.key(USB["LSHIFT"], False)
            if delay:
                time.sleep(delay)

    def press(self, *names: str, hold: float = 0.02):
        """Press a key combo by name, e.g. press('LCTRL','LALT','DELETE').
        Names resolve via the USB table (case-insensitive)."""
        codes = [USB[n] if n in USB else USB[n.upper()] for n in names]
        for c in codes:
            self.key(c, True)
        time.sleep(hold)
        for c in reversed(codes):
            self.key(c, False)

    # --- mouse ---
    def mouse(self, x: int, y: int, left=False, right=False, middle=False, wheel=0):
        """Send an absolute mouse event (coordinates in target video pixels)."""
        buttons = (1 if left else 0) | (2 if right else 0) | (4 if middle else 0)
        payload = bytes([0, buttons]) + _be16(x) + _be16(y) + _be16(wheel)
        self._send_packet(CMD_MOUSE_ABS, payload)

    def move(self, x: int, y: int):
        self.mouse(x, y)

    def click(self, x: int, y: int, button: str = "left", hold: float = 0.05):
        b = {"left": "left", "right": "right", "middle": "middle"}[button]
        self.mouse(x, y)                          # position first
        self.mouse(x, y, **{b: True})             # button down
        time.sleep(hold)
        self.mouse(x, y)                          # button up
        time.sleep(0.02)

    def double_click(self, x: int, y: int, button: str = "left"):
        self.click(x, y, button)
        time.sleep(0.08)
        self.click(x, y, button)

    def drag(self, x1: int, y1: int, x2: int, y2: int, button: str = "left",
             steps: int = 10):
        b = {"left": "left", "right": "right", "middle": "middle"}[button]
        self.mouse(x1, y1)
        self.mouse(x1, y1, **{b: True})
        for i in range(1, steps + 1):
            x = x1 + (x2 - x1) * i // steps
            y = y1 + (y2 - y1) * i // steps
            self.mouse(x, y, **{b: True})
            time.sleep(0.01)
        self.mouse(x2, y2)                         # release

    def close(self):
        for s in (self.vsock, self.sock):
            try:
                if s:
                    s.close()
            except Exception:
                pass


def open_session(host: str, user: str, password: str, index: int,
                 video: bool = True):
    """Convenience: web-login, fetch ticket, open control (+video) channels and
    start the session. Returns (TicketClient, AVSPClient, AvspTarget).
    Remember to cli.close() and tc.logout() when done."""
    from .ticket import TicketClient
    tc = TicketClient(host, user, password)
    tc.login()
    t = tc.get_ticket(index)
    cli = AVSPClient(t)
    if video:
        cli.connect(start=False)
        cli.connect_video()
        cli.start_session()
    else:
        cli.connect(start=True)
    return tc, cli, t
