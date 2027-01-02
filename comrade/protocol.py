"""
protocol.py - wire protocol codec for the DOS agent control channel.

The codec for the binary protocol spoken with the DOS resident agent
(COMRADE.EXE) over a SERIAL byte stream (COM1; a TCP socket stands in for the
COM port under QEMU).  doc/PROTOCOL.md is the authoritative human-readable spec;
this file and src/proto.h are the two codecs that must match it.

Serial wire frame: [0xAA SYNC][type:1][reqId:2 LE][len:2 LE][payload][cksum:1],
cksum = 8-bit additive sum over type..end-of-payload (see encode_serial /
SerialFramer below).  The inner 5-byte header is:

    offset  size  field
      0      1    type     opcode (see Op); reply = request | 0x80; |0x40 = compressed
      1      2    reqId    request id; 0 == unsolicited DOS->host event
      3      2    len      payload length
      5     len   payload  opcode-specific

Strings (paths, machine info, error text) are a u16 length prefix followed by
raw CP437 bytes (DOS text is CP437, not UTF-8).  All multi-byte fields are
little-endian (x86-native -> no byteswap).  Both directions are implemented here
so the test double (tests/mock_dos.py) can speak the DOS side with the same
codec.
"""

from __future__ import annotations

import binascii
import struct
from enum import IntEnum

PROTO_VER = 1

_HDR = struct.Struct("<BHH")          # type, reqId, len
HDR_LEN = _HDR.size                   # 5
MAX_PAYLOAD = 0xFFFF                   # width of the on-wire length field
# The agent never emits a payload larger than its output buffer (~4.3 KB). On a
# noisy real serial line a stray SYNC byte can be followed by a bogus length up
# to MAX_PAYLOAD; treating that as a real frame makes the de-framer stall waiting
# for ~64 KB. So the framer resyncs past any SYNC whose length exceeds this sane
# bound instead of waiting (mirrors src/proto.h PROTO_MAX_PAYLOAD = 8192).
MAX_FRAME_PAYLOAD = 8192
DEFAULT_CHUNK_MAX = 1024


class Op(IntEnum):
    # host -> DOS (requests)
    PING = 0x01
    SCREEN_GET = 0x02
    KEYS_SEND = 0x03
    FILE_READ = 0x04
    FILE_WRITE = 0x05
    DIR_LIST = 0x06
    FILE_ATTR = 0x07
    MEM_READ = 0x08
    MEM_WRITE = 0x09
    CONSOLE_GET = 0x0A
    IO_IN = 0x0B
    IO_OUT = 0x0C
    KEYS_RAW = 0x0D
    REBOOT = 0x0E
    FILE_HASH = 0x10
    STREAM = 0x11              # a file sent or taken without a request for each piece (doc/PROTOCOL.md)
    # host -> COMRADE's Windows device (386 enhanced mode; the resident agent passes them down)
    WIN_INFO = 0x20
    WIN_KEYS = 0x21
    WIN_VGA = 0x22
    WIN_DAC = 0x23
    WIN_VMEM = 0x24
    WIN_MOUSE = 0x25
    WIN_GRAB = 0x26
    WIN_PEEK = 0x27
    WIN_POKE = 0x28
    WIN_UI = 0x29
    WIN_TRIG = 0x2A
    WIN_NET = 0x2C         # the link through Windows' TCP/IP, begun and ended by a command
    WIN_WATCH = 0x30       # watches in the device that act by themselves (doc/TRIGGERS.md)
    WIN_FIND = 0x2D        # a search of memory, done on the machine (memfind.py)
    NT_INFO = 0x31         # Windows NT: how COMRADE's kernel driver stands (doc/NT.md)
    NT_MODS = 0x32         # what the kernel has loaded
    NT_REG = 0x33          # the registry
    NT_HOLD = 0x34         # hold Windows at the driver's start; let it go on (from a hold, from a stop)
    # DOS -> host (replies / events)
    HELLO = 0x80
    PONG = 0x81
    SCREEN_DATA = 0x82
    KEYS_ACK = 0x83
    FILE_DATA = 0x84
    FILE_WROK = 0x85
    DIR_DATA = 0x86
    FILE_ATTR_OK = 0x87
    MEM_DATA = 0x88
    MEM_WROK = 0x89
    CONSOLE_DATA = 0x8A
    IO_DATA = 0x8B
    IO_OK = 0x8C
    KEYS_RAW_OK = 0x8D
    ERROR = 0x8F
    FILE_HASH_OK = 0x90
    STREAM_OK = 0x91
    STREAM_END = 0x92
    WIN_INFO_OK = 0xA0
    WIN_KEYS_OK = 0xA1
    WIN_VGA_OK = 0xA2
    WIN_DAC_OK = 0xA3
    WIN_VMEM_OK = 0xA4
    WIN_MOUSE_OK = 0xA5
    WIN_GRAB_OK = 0xA6
    WIN_PEEK_OK = 0xA7
    WIN_POKE_OK = 0xA8
    WIN_UI_OK = 0xA9
    WIN_TRIG_OK = 0xAA
    WIN_WATCH_OK = 0xB0
    WIN_NET_OK = 0xAC
    WIN_FIND_OK = 0xAD
    NT_INFO_OK = 0xB1
    NT_MODS_OK = 0xB2
    NT_REG_OK = 0xB3
    NT_HOLD_OK = 0xB4
    WIN_EVENT = 0xAF       # unasked (reqId 0): the device has something to say


class Status(IntEnum):
    OK = 0
    NOT_FOUND = 1
    ACCESS_DENIED = 2
    EOF = 3
    BAD_ARGS = 4
    BUSY = 5
    CANCELLED = 6      # a stream was stopped, or the piece belongs to none
    SHORT = 7          # a stream's write took fewer bytes than given (the disk is full)
    OTHER = 0xFF


# FILE_WRITE flag bits
WF_TRUNC = 0x01    # create / truncate before writing this (first) chunk
WF_APPEND = 0x02   # open for append
WF_STREAM = 0x08   # a piece of the write begun with STREAM [1]
SF_CRC = 0x01      # STREAM's flags: the machine keeps a CRC-32 of the bytes for STREAM_END
STREAM_READ, STREAM_WRITE, STREAM_WRITE_END, STREAM_STOP = 0, 1, 2, 3
WF_KEEP = 0x04     # more chunks of this file follow: the machine may keep it open (HELLO's files.keep_open)
RF_KEEP = 0x01     # the same for FILE_READ, in its flags byte


SYNC = 0xAA       # legacy frame start byte: 8-bit additive checksum trailer (1 byte)
SYNC_CRC = 0xAB   # CRC-16 era frame start byte: CRC-16-CCITT trailer (2 bytes LE)


def crc16(data) -> int:
    """CRC-16-CCITT (poly 0x1021, init 0xFFFF, MSB-first, no reflection / final
    XOR). Must match src/resident.cpp crc16(). Replaces the old 8-bit additive
    checksum, which missed transpositions and ~1/256 of random corruption."""
    return binascii.crc_hqx(bytes(data), 0xFFFF)     # the same CRC, in C: a 4 KB frame costs microseconds, not milliseconds

# Per-frame payload compression. The 115200-baud link is the bottleneck (~11.5
# KB/s) while the DOS box can capture far faster, so the agent LZSS-compresses a
# reply payload when it helps and sets COMPRESSED_FLAG in the opcode byte. The
# payload is then [origLen:2 LE][lzss bytes]. Requests (host->DOS) are never
# compressed. Old/raw frames simply don't set the flag -> fully back-compatible.
COMPRESSED_FLAG = 0x40
LZSS_WINDOW = 4096        # max match distance
LZSS_MIN = 3              # min match length (shorter -> emit literals)
LZSS_MAX = 18             # max match length (4-bit length field, +MIN)


def lzss_decompress(data: bytes, orig_len: int) -> bytes:
    """Decode the agent's LZSS stream. Format: groups of [flagbyte][8 tokens];
    flag bit (LSB first) 1=literal (1 byte), 0=match (2 bytes: d&0xFF, (d>>8<<4)|
    (len-MIN)) where distance=d+1."""
    out = bytearray()
    i, n = 0, len(data)
    while i < n and len(out) < orig_len:
        flags = data[i]; i += 1
        for bit in range(8):
            if len(out) >= orig_len or i >= n:
                break
            if flags & (1 << bit):                       # literal
                out.append(data[i]); i += 1
            else:                                        # match
                if i + 1 >= n:
                    break                                # truncated match token
                b0, b1 = data[i], data[i + 1]; i += 2
                dist = (b0 | ((b1 >> 4) << 8)) + 1
                length = (b1 & 0x0F) + LZSS_MIN
                start = len(out) - dist
                if start < 0:                            # corrupt: points before output
                    raise ValueError("lzss: match distance past start of output")
                for _ in range(length):
                    out.append(out[start]); start += 1
    if len(out) != orig_len:
        # A truncated/corrupt compressed stream decodes short (or long). Never
        # return it silently -- that is exactly how a file_read loses its last
        # byte(s). Raise so the framer drops the frame and the read retries.
        raise ValueError(f"lzss: decoded {len(out)} bytes, expected {orig_len}")
    return bytes(out)


def lzss_compress(src: bytes) -> bytes:
    """Reference LZSS encoder (greedy, brute-force search). The DOS agent has its
    own faster encoder; both emit the same format that lzss_decompress reads."""
    out = bytearray()
    i, n = 0, len(src)
    while i < n:
        flag_at = len(out); out.append(0); flags = 0
        for bit in range(8):
            if i >= n:
                break
            best_len, best_dist = 0, 0
            lo = max(0, i - LZSS_WINDOW)
            for j in range(i - 1, lo - 1, -1):
                l = 0
                while l < LZSS_MAX and i + l < n and src[j + l] == src[i + l]:
                    l += 1
                if l > best_len:
                    best_len, best_dist = l, i - j
                    if l == LZSS_MAX:
                        break
            if best_len >= LZSS_MIN:
                d = best_dist - 1
                out.append(d & 0xFF)
                out.append(((d >> 8) << 4) | (best_len - LZSS_MIN))
                i += best_len
            else:
                flags |= (1 << bit)
                out.append(src[i]); i += 1
        out[flag_at] = flags
    return bytes(out)


class ProtocolError(Exception):
    """Malformed frame or value not representable on the wire."""


class DosError(Exception):
    """A DOS-side ERROR reply (status code + message)."""

    def __init__(self, code: int, msg: str = ""):
        super().__init__(f"DOS error {code}" + (f": {msg}" if msg else ""))
        self.code = code
        self.msg = msg


# --------------------------------------------------------------- CP437 strings

def enc_cp437(s: str) -> bytes:
    try:
        return s.encode("cp437")
    except UnicodeEncodeError as exc:
        raise ProtocolError(f"value not representable in CP437: {s!r}") from exc


def dec_cp437(b: bytes) -> str:
    return b.decode("cp437")


def _pack_str(s: str) -> bytes:
    raw = enc_cp437(s)
    if len(raw) > MAX_PAYLOAD:
        raise ProtocolError("string too long")
    return struct.pack("<H", len(raw)) + raw


def _unpack_str(buf: bytes, off: int):
    (n,) = struct.unpack_from("<H", buf, off)
    off += 2
    if off + n > len(buf):
        raise ProtocolError("string runs past end of payload")
    return dec_cp437(buf[off:off + n]), off + n


# ------------------------------------------------------------- frame framing

def encode_frame(op: int, req_id: int, payload: bytes = b"") -> bytes:
    if len(payload) > MAX_PAYLOAD:
        raise ProtocolError("payload too large for one frame")
    return _HDR.pack(int(op), req_id & 0xFFFF, len(payload)) + payload


def encode_serial(op: int, req_id: int, payload: bytes = b"", crc: bool = False) -> bytes:
    """Wrap a frame for the serial wire. crc=False: legacy 0xAA + 8-bit additive
    checksum. crc=True: 0xAB + CRC-16-CCITT (2 bytes LE) -- the integrity-hardened
    format. The host emits whichever the box speaks (auto-detected)."""
    inner = encode_frame(op, req_id, payload)        # type, reqId, len, payload
    if crc:
        c = crc16(inner)
        return bytes([SYNC_CRC]) + inner + bytes([c & 0xFF, (c >> 8) & 0xFF])
    return bytes([SYNC]) + inner + bytes([sum(inner) & 0xFF])


class SerialFramer:
    """Stateful de-framer for the serial byte stream.

    Feed it bytes; it yields (op, reqId, payload) for each valid frame and
    resynchronises past noise / bad checksums.
    """

    def __init__(self):
        self.buf = bytearray()
        # Last validated frame's format: True=CRC-16 (0xAB), False=additive (0xAA),
        # None=undetermined. The connection mirrors its TX format from this, so the
        # host auto-speaks whichever the box uses.
        self.peer_crc = None

    def feed(self, data: bytes):
        self.buf += data

    def frames(self):
        b = self.buf
        i = 0
        out = []
        while i < len(b):
            sb = b[i]
            if sb == SYNC:
                trailer = 1                  # additive: 1-byte checksum
            elif sb == SYNC_CRC:
                trailer = 2                  # CRC-16: 2-byte trailer
            else:
                i += 1
                continue
            if len(b) - i < 6 + trailer:     # SYNC + 5-hdr + trailer minimum
                break
            plen = b[i + 4] | (b[i + 5] << 8)
            if plen > MAX_FRAME_PAYLOAD:     # implausible length -> sync byte was noise
                i += 1
                continue
            total = 6 + plen + trailer       # SYNC(1) + hdr(5) + payload + trailer
            if len(b) - i < total:           # wait for the rest of the frame
                break
            inner = b[i + 1:i + 6 + plen]    # op, reqId, len, payload
            if trailer == 2:
                got = b[i + 6 + plen] | (b[i + 7 + plen] << 8)
                if crc16(inner) != got:
                    i += 1                   # bad CRC -> resync
                    continue
            else:
                if (sum(inner) & 0xFF) != b[i + 6 + plen]:
                    i += 1                   # bad checksum -> resync
                    continue
            op = b[i + 1]
            req_id = b[i + 2] | (b[i + 3] << 8)
            payload = bytes(b[i + 6:i + 6 + plen])
            if op & COMPRESSED_FLAG:                      # [origLen:2][lzss]
                try:
                    orig = payload[0] | (payload[1] << 8)
                    payload = lzss_decompress(payload[2:], orig)
                except (IndexError, ValueError):
                    # A checksum/CRC-passing but corrupt/short compressed frame must
                    # not kill the reader and must not be delivered truncated. Its
                    # length is known (it passed the trailer), so skip the WHOLE
                    # frame -> the request gets no reply -> it times out and retries,
                    # rather than us silently emitting a short payload.
                    i += total
                    continue
                op &= ~COMPRESSED_FLAG
            self.peer_crc = (trailer == 2)   # remember the box's wire format
            out.append((op, req_id, payload))
            i += total
        del self.buf[:i]
        return out


async def read_frame(reader):
    """Read one INNER frame ([type][reqId][len][payload], no SYNC/checksum) from
    a StreamReader.  NOTE: the live serial link is de-framed by SerialFramer
    (SYNC + checksum + resync); this helper does NOT parse the serial wrapper and
    is kept only for the unit test / a clean length-prefixed stream.

    Uses readexactly so a partial/packed read is handled correctly -- never
    assume one recv() == one frame.  Raises IncompleteReadError on EOF mid-frame.
    """
    hdr = await reader.readexactly(HDR_LEN)
    op, req_id, n = _HDR.unpack(hdr)
    payload = await reader.readexactly(n) if n else b""
    return op, req_id, payload


# ------------------------------------------------- host -> DOS payload builders

def pack_keys(pairs) -> bytes:
    """pairs: iterable of (scancode, ascii) byte tuples."""
    pairs = list(pairs)
    out = bytearray(struct.pack("<H", len(pairs)))
    for scan, ascii_ in pairs:
        out.append(scan & 0xFF)
        out.append(ascii_ & 0xFF)
    return bytes(out)


def pack_keys_raw(scancodes: bytes) -> bytes:
    """Raw make/break scancode stream for hardware (8042) injection."""
    return struct.pack("<H", len(scancodes)) + bytes(scancodes)


def unpack_keys_raw_ok(p: bytes) -> int:
    return struct.unpack_from("<H", p, 0)[0]


def pack_file_read(path: str, offset: int, max_len: int, flags: int = 0) -> bytes:
    """flags (RF_KEEP) go in a byte after the length, only when set: a machine that does not know it
    never sees it."""
    return _pack_str(path) + struct.pack("<IH", offset, max_len) + (bytes([flags & 0xFF]) if flags else b"")


def pack_stream_read(path: str, offset: int = 0, length: int | None = None, frame: int = 0,
                     flags: int = 0) -> bytes:
    """STREAM [0]: send the file from offset, length bytes (None or < 0: to its end), in pieces of at most
    `frame` bytes (0: the machine's own size for the link). The pieces come as FILE_DATA frames under the
    request's number, then one STREAM_END."""
    ln = 0xFFFFFFFF if (length is None or length < 0) else length
    p = enc_cp437(path)
    return (struct.pack("<BBHH", STREAM_READ, flags & 0xFF, frame & 0xFFFF, len(p)) + p
            + struct.pack("<II", offset, ln))


def pack_stream_write(flags: int = 0) -> bytes:
    return bytes([STREAM_WRITE, flags & 0xFF])


def pack_stream_write_end() -> bytes:
    return bytes([STREAM_WRITE_END])


def pack_stream_stop() -> bytes:
    return bytes([STREAM_STOP])


def unpack_stream_ok(p: bytes) -> dict:
    status, kind, frame, window = struct.unpack_from("<BBHH", p, 0)
    return {"status": status, "kind": kind, "frame": frame, "window": window}


def unpack_stream_end(p: bytes) -> dict:
    status, n, crc, has = struct.unpack_from("<BIIB", p, 0)
    return {"status": status, "bytes": n, "crc32": crc if has else None}


def pack_file_hash(path: str) -> bytes:
    return _pack_str(path)


def unpack_file_hash_ok(p: bytes) -> dict:
    status, length, crc32 = struct.unpack_from("<BII", p, 0)
    return {"status": status, "length": length, "crc32": crc32}


def pack_file_write(path: str, flags: int, offset: int, data: bytes) -> bytes:
    if len(data) > MAX_PAYLOAD:
        raise ProtocolError("write chunk too large")
    return _pack_str(path) + struct.pack("<BIH", flags, offset, len(data)) + data


def pack_console_get(since_seq: int, max_len: int) -> bytes:
    return struct.pack("<IH", since_seq, max_len)


def pack_dir_list(path: str, start: int = 0) -> bytes:
    return _pack_str(path) + struct.pack("<H", start & 0xFFFF)


def pack_file_attr(path: str, do_set: bool, attr: int = 0) -> bytes:
    return _pack_str(path) + struct.pack("<BB", 1 if do_set else 0, attr & 0xFF)


def unpack_file_attr_ok(p: bytes) -> dict:
    return {"status": p[0], "attr": p[1]}


# --- direct memory- and I/O-space access ---

def pack_mem_read(addr: int, length: int) -> bytes:
    return struct.pack("<IH", addr & 0xFFFFFFFF, length & 0xFFFF)


def pack_mem_data(status: int, addr: int, data: bytes) -> bytes:
    return struct.pack("<BIH", status, addr & 0xFFFFFFFF, len(data)) + data


def unpack_mem_data(p: bytes) -> dict:
    status = p[0]
    addr = p[1] | (p[2] << 8) | (p[3] << 16) | (p[4] << 24)
    n = p[5] | (p[6] << 8)
    return {"status": status, "addr": addr, "len": n, "data": p[7:7 + n]}


def pack_mem_write(addr: int, data: bytes) -> bytes:
    return struct.pack("<IH", addr & 0xFFFFFFFF, len(data)) + data


def unpack_mem_wrok(p: bytes) -> dict:
    return {"status": p[0], "written": p[1] | (p[2] << 8)}


def pack_io_in(port: int, width: int) -> bytes:
    return struct.pack("<HB", port & 0xFFFF, width & 0xFF)


def unpack_io_data(p: bytes) -> dict:
    value = p[2] | (p[3] << 8) | (p[4] << 16) | (p[5] << 24)
    return {"status": p[0], "width": p[1], "value": value}


def pack_io_out(port: int, width: int, value: int) -> bytes:
    return struct.pack("<HBI", port & 0xFFFF, width & 0xFF, value & 0xFFFFFFFF)


def unpack_io_ok(p: bytes) -> dict:
    return {"status": p[0]}


# ---- COMRADE's Windows device (src/vxd/comvxd.asm). Every answer starts with a status byte. ----

VGA_BYTES = 0x20000        # the display memory WIN_VMEM reads: A0000-BFFFF
WIN_VMEM_MAX = 4096        # bytes per WIN_VMEM request (the agent's reply buffer holds a little more)


def _win_status(p: bytes, what: str) -> None:
    if not p:
        raise ProtocolError(f"{what}: empty answer")
    if p[0] != Status.OK:
        raise DosError(p[0], what)


def unpack_win_info(p: bytes) -> dict:
    _win_status(p, "WIN_INFO")
    dev, vmm, vm, sysvm, kbvm, flags = struct.unpack_from("<BHIIIB", p, 1)
    return {"device": dev, "version": f"{vmm >> 8}.{vmm & 255:02d}", "vmm": vmm, "vm": vm, "system_vm": sysvm,
            "keyboard_vm": kbvm, "display_mapped": bool(flags & 1), "packed": bool(flags & 4),
            "windows_calls": bool(flags & 8), "windows_list": bool(flags & 16),
            "driver": bool(flags & 0x80),           # Windows NT: COMRADE's kernel driver answers (memory, ports)
            "answered": struct.unpack_from("<I", p, 18)[0] if len(p) >= 22 else None}


def pack_win_keys(scancodes: bytes) -> bytes:
    return struct.pack("<H", len(scancodes)) + bytes(scancodes)


def unpack_win_keys(p: bytes) -> int:
    _win_status(p, "WIN_KEYS")
    return struct.unpack_from("<H", p, 1)[0]


def unpack_win_vga(p: bytes) -> dict:
    _win_status(p, "WIN_VGA")
    if len(p) < 62:
        raise ProtocolError("WIN_VGA: short answer")
    return {"misc": p[1], "seq": p[2:7], "gc": p[7:16], "crtc": p[16:41], "ac": p[41:62]}


def unpack_win_dac(p: bytes) -> bytes:
    _win_status(p, "WIN_DAC")
    if len(p) < 769:
        raise ProtocolError("WIN_DAC: short answer")
    return p[1:769]


def pack_win_vmem(offset: int, length: int, plane: int | None) -> bytes:
    return struct.pack("<IHB", offset, length, 0xFF if plane is None else plane)


def unpack_win_vmem(p: bytes) -> bytes:
    _win_status(p, "WIN_VMEM")
    return p[1:]


def pack_win_vmem_packed(offset: int, length: int, plane: int | None) -> bytes:
    return pack_win_vmem(offset, length, plane) + b"\x01"


def _unpacked(p: bytes, what: str) -> bytes:
    """What a packed answer stands for: [status][bytes it stands for:2] then controls, 00-7F with that many
    bytes + 1 as they are, 81-FF with one byte to repeat (control - 7Eh) times."""
    _win_status(p, what)
    if len(p) < 3:
        raise ProtocolError(f"{what}: short answer")
    taken = struct.unpack_from("<H", p, 1)[0]
    out, i = bytearray(), 3
    while i < len(p):
        c = p[i]
        if c < 0x80:
            out += p[i + 1:i + 2 + c]
            i += 2 + c
        else:
            out += p[i + 1:i + 2] * (c - 0x7E)
            i += 2
    if len(out) != taken or not taken:
        raise ProtocolError(f"{what}: the packed answer holds {len(out)} bytes, not the {taken} it says")
    return bytes(out)


def unpack_win_vmem_packed(p: bytes) -> bytes:
    """The bytes of display memory a packed answer stands for (it says how many it took)."""
    return _unpacked(p, "WIN_VMEM")


# WIN_MOUSE: one call of Windows' mouse_event, the entry its own mouse driver uses.
ME_MOVE = 0x0001
ME_LEFT_DOWN, ME_LEFT_UP = 0x0002, 0x0004
ME_RIGHT_DOWN, ME_RIGHT_UP = 0x0008, 0x0010
ME_MIDDLE_DOWN, ME_MIDDLE_UP = 0x0020, 0x0040
ME_ABSOLUTE = 0x8000            # x and y are a place, 0..65535 across and down the screen; else a distance


def pack_win_mouse(flags: int, x: int = 0, y: int = 0) -> bytes:
    return struct.pack("<HHH", flags & 0xFFFF, x & 0xFFFF, y & 0xFFFF)


def unpack_win_mouse(p: bytes) -> None:
    _win_status(p, "WIN_MOUSE")


# WIN_GRAB: the screen as Windows' GDI copies it, whatever the display driver.
GRAB_NONE, GRAB_COMING, GRAB_READY, GRAB_FAILED = 0, 1, 2, 3


def pack_win_grab_take() -> bytes:
    return b"\x00"


def unpack_win_grab_take(p: bytes) -> None:
    _win_status(p, "WIN_GRAB")


def pack_win_grab_state() -> bytes:
    return b"\x01"


def unpack_win_grab_state(p: bytes) -> dict:
    _win_status(p, "WIN_GRAB")
    if len(p) < 11:
        raise ProtocolError("WIN_GRAB: short answer")
    state, width, height, bits, pitch, colours = struct.unpack_from("<BHHBHH", p, 1)
    return {"state": state, "width": width, "height": height, "bits": bits, "pitch": pitch, "colours": colours}


def pack_win_grab_colours() -> bytes:
    return b"\x02"


def unpack_win_grab_colours(p: bytes) -> list:
    """The picture's colours as (r, g, b); the device sends blue, green, red and a spare byte for each."""
    _win_status(p, "WIN_GRAB")
    return [(p[i + 2], p[i + 1], p[i]) for i in range(1, len(p) - 3, 4)]


def pack_win_grab_rows(offset: int, length: int) -> bytes:
    return b"\x03" + struct.pack("<IH", offset, length)


def unpack_win_grab_rows(p: bytes) -> bytes:
    return _unpacked(p, "WIN_GRAB")


# WIN_PEEK, WIN_POKE: memory by its linear address, as Windows' system VM has it.
def pack_win_peek(addr: int, length: int) -> bytes:
    return struct.pack("<IH", addr, length)


def unpack_win_peek(p: bytes) -> bytes:
    _win_status(p, "WIN_PEEK")
    return p[1:]


def pack_win_poke(addr: int, data: bytes) -> bytes:
    return struct.pack("<I", addr) + bytes(data)


def unpack_win_poke(p: bytes) -> None:
    _win_status(p, "WIN_POKE")


# WIN_UI: Windows' windows, as USER lists them. The device makes the list when Windows may be asked
# (make), says when it is ready (state), and hands its bytes over in pieces (read).
UI_TOP, UI_INSIDE = 0, 1            # the top-level windows, front to back / every window inside one
UI_CAPTIONS = 2                     # as UI_INSIDE, but no control is asked for what it holds (captions only)
WIN_UI_PIECE = 3000                 # bytes asked for at a time
WIN_TEXT = "cp1252"                 # titles and classes are Windows' own bytes


def pack_win_ui_make(what: int, hwnd: int = 0) -> bytes:
    return struct.pack("<BBH", 0, what, hwnd & 0xFFFF)


def unpack_win_ui_make(p: bytes) -> None:
    _win_status(p, "WIN_UI")


def pack_win_ui_state() -> bytes:
    return b"\x01"


def unpack_win_ui_state(p: bytes) -> dict:
    _win_status(p, "WIN_UI")
    if len(p) < 12:
        raise ProtocolError("WIN_UI: short answer")
    state, err, count, size, active, cut = struct.unpack_from("<BBHIHB", p, 1)
    return {"state": state, "err": err, "count": count, "bytes": size, "active": active, "truncated": bool(cut)}


def pack_win_ui_read(offset: int, length: int) -> bytes:
    return b"\x02" + struct.pack("<IH", offset, length)


def unpack_win_ui_read(p: bytes) -> bytes:
    _win_status(p, "WIN_UI")
    if len(p) < 3:
        raise ProtocolError("WIN_UI: short answer")
    taken = struct.unpack_from("<H", p, 1)[0]
    if len(p) < 3 + taken:
        raise ProtocolError("WIN_UI: fewer bytes than it says")
    return p[3:3 + taken]


def parse_win_ui(data: bytes) -> list:
    """The list's records: [window:2][parent:2][id:2][flags][x:2][y:2][w:2][h:2][len][title][len][class];
    flags 1 it shows, 2 it is enabled, 4 it is the active window. x and y are screen pixels (they can be
    negative: a window partly off the screen)."""
    out, i = [], 0
    while i + 17 <= len(data):
        hwnd, parent, cid, flags, x, y, w, h, tl = struct.unpack_from("<HHHBhhhhB", data, i)
        i += 16
        title = data[i:i + tl]
        i += tl
        if i >= len(data):
            raise ProtocolError("WIN_UI: a window's record is cut off")
        cl = data[i]
        cls = data[i + 1:i + 1 + cl]
        i += 1 + cl
        if len(title) != tl or len(cls) != cl:
            raise ProtocolError("WIN_UI: a window's record is cut off")
        out.append({"hwnd": hwnd, "parent": parent, "id": cid, "title": title.decode(WIN_TEXT, "replace"),
                    "cls": cls.decode(WIN_TEXT, "replace"), "visible": bool(flags & 1), "enabled": bool(flags & 2),
                    "active": bool(flags & 4), "x": x, "y": y, "w": w, "h": h})
    if i != len(data):
        raise ProtocolError("WIN_UI: a window's record is cut off")
    return out


# WIN_TRIG: a trigger in the device. Stages are met in order; when the last is met, or the time is up, the
# device sends a WIN_EVENT by itself.
TRIG_KINDS = {"window": 1, "window_gone": 2, "control": 3}
TRIG_NONE, TRIG_ARMED, TRIG_FIRED, TRIG_TIMEOUT = 0, 1, 2, 3
TRIG_STAGES, TRIG_TEXT, TRIG_CLS = 8, 64, 32


def pack_win_trig_arm(stages, timeout_ms: int) -> bytes:
    if not 1 <= len(stages) <= TRIG_STAGES:
        raise ValueError(f"a trigger has 1 to {TRIG_STAGES} stages")
    out = bytearray(struct.pack("<BIB", 0, max(0, min(int(timeout_ms), 0xFFFFFFFF)), len(stages)))
    for st in stages:
        kind = TRIG_KINDS.get(st.get("kind"))
        if kind is None:
            raise ValueError(f"a stage's kind is one of {', '.join(TRIG_KINDS)}: {st.get('kind')!r}")
        text = (st.get("text") or "").encode(WIN_TEXT, "replace")
        cls = (st.get("cls") or "").encode(WIN_TEXT, "replace")
        if len(text) > TRIG_TEXT or len(cls) > TRIG_CLS:
            raise ValueError(f"a stage's text is {TRIG_TEXT} bytes at most, its class {TRIG_CLS}")
        out += bytes([kind, len(text)]) + text + bytes([len(cls)]) + cls
    return bytes(out)


def pack_win_trig_state() -> bytes:
    return b"\x01"


def pack_win_trig_off() -> bytes:
    return b"\x02"


def unpack_win_trig(p: bytes) -> None:
    _win_status(p, "WIN_TRIG")


def unpack_win_trig_state(p: bytes) -> dict:
    _win_status(p, "WIN_TRIG")
    if len(p) < 15:
        raise ProtocolError("WIN_TRIG: short answer")
    state, stage, stages, hwnd, ctl, ms, hook, ev, tl = struct.unpack_from("<BBBHHIBBB", p, 1)
    return {"state": state, "stage": stage, "stages": stages, "hwnd": hwnd, "control": ctl, "ms": ms,
            "hook": bool(hook & 1), "hook_refused": bool(hook & 2), "event_waiting": bool(ev & 1),
            "event_fetched": bool(ev & 2), "title": p[15:15 + tl].decode(WIN_TEXT, "replace")}


def unpack_win_event(p: bytes) -> dict:
    """A WIN_EVENT's payload. A trigger's: [1][1 fired, 2 out of time][stages met][stages][window:2][control:2]
    [ms since armed:4][len][the window's title]. A watch's (WIN_WATCH): [2][number][1 fired, 2 out of time, 3 fired
    for the last time, 4 put away: the host was silent][kind][fired:4][firings since the last event:2]
    [ms since armed of the last firing:4][steps done][steps][detail:4]."""
    if len(p) >= 20 and p[0] == 2:
        n, what, kind, fired, since, ms, done, steps, detail = struct.unpack_from("<BBBIHIBBI", p, 1)
        return {"kind": "watch", "trigger": n, "result": WATCH_RESULTS.get(what, "unknown"),
                "watching": WATCH_NAMES.get(kind, str(kind)), "fired": fired, "firings": since, "ms": ms,
                "steps_done": done, "steps": steps, "detail": detail}
    if len(p) >= 25 and p[0] == 3:                          # Windows NT stopped (a blue screen): the kernel driver says so
        code, p1, p2, p3, p4, up = struct.unpack_from("<IIIIII", p, 1)
        return {"kind": "stop", **stop_words(code, (p1, p2, p3, p4)), "up_ms": up}
    if len(p) < 13 or p[0] != 1:
        return {"kind": "unknown", "raw": bytes(p)}
    result, stage, stages, hwnd, ctl, ms, tl = struct.unpack_from("<BBBHHIB", p, 1)
    return {"kind": "trigger", "result": {1: "fired", 2: "timeout"}.get(result, "unknown"), "stage": stage,
            "stages": stages, "hwnd": hwnd, "control": ctl, "ms": ms,
            "title": p[13:13 + tl].decode(WIN_TEXT, "replace")}


# WIN_WATCH: watches in the device that act by themselves (src/vxd/wwatch.inc, doc/TRIGGERS.md). Up to WATCH_COUNT
# at once, each a condition, what to do when it is met (steps run in the device, at once), once or again and again.
WATCH_COUNT, WATCH_STEPS, WATCH_PIXELS, WATCH_BYTES = 8, 32, 4096, 16
WATCH_KINDS = {"window": 1, "window_gone": 2, "pixels_change": 10, "colour": 11, "no_colour": 12,
               "memory_is": 20, "memory_not": 21, "memory_change": 22, "port_is": 30, "port_not": 31}
WATCH_NAMES = {v: k for k, v in WATCH_KINDS.items()}
WATCH_STATES = {0: "free", 1: "armed", 2: "acting", 3: "done", 4: "timeout", 5: "stopped"}
WATCH_RESULTS = {1: "fired", 2: "timeout", 3: "fired, the last time", 4: "stopped: the host was silent"}
WS_WAIT, WS_MOUSE, WS_KEYS, WS_DISARM = 1, 2, 3, 4


def watch_step_wait(ms: int) -> bytes:
    if not 0 <= int(ms) <= 60000:
        raise ValueError("a wait is 0 to 60000 ms")
    return struct.pack("<BBH4x", WS_WAIT, 0, int(ms))


def watch_step_mouse(flags: int, x: int = 0, y: int = 0) -> bytes:
    return struct.pack("<BBHHH", WS_MOUSE, 0, flags & 0xFFFF, x & 0xFFFF, y & 0xFFFF)


def watch_step_keys(codes: bytes) -> bytes:
    if not 1 <= len(codes) <= 6:
        raise ValueError("a keys step is 1 to 6 scan codes")
    return bytes([WS_KEYS, len(codes)]) + bytes(codes).ljust(6, b"\0")


def watch_step_disarm(which: int) -> bytes:
    """which: 0 this one (no more firings after this), 0xFF all the others, or a watch's number."""
    return struct.pack("<BB6x", WS_DISARM, which & 0xFF)


def pack_win_watch_arm(number: int, kind: str, cond: dict, steps=(), repeat: bool = False, poll_ms: int = 0,
                       limit_ms: int = 0, gap_ms: int = 0, times: int = 0) -> bytes:
    """cond by kind: window, window_gone {text, cls}; pixels_change {x, y, w, h}; colour, no_colour {x, y, w, h,
    rgb: (r, g, b), tolerance, count}; memory_is, memory_not {address, bytes}; memory_change {address, length};
    port_is, port_not {port, mask, value}. steps: watch_step_*() bytes, 8 each."""
    k = WATCH_KINDS.get(kind)
    if k is None:
        raise ValueError(f"a watch's kind is one of {', '.join(WATCH_KINDS)}: {kind!r}")
    if not 1 <= int(number) <= WATCH_COUNT:
        raise ValueError(f"a watch's number is 1 to {WATCH_COUNT}")
    steps = [bytes(st) for st in steps]
    if len(steps) > WATCH_STEPS or any(len(st) != 8 for st in steps):
        raise ValueError(f"a watch does {WATCH_STEPS} steps at most")
    if repeat and not 1 <= int(times) <= 0xFFFF:
        raise ValueError("a watch that fires again and again says how many times at most (1 to 65535)")
    text = cls = b""
    if k in (1, 2):
        text = (cond.get("text") or "").encode(WIN_TEXT, "replace")
        cls = (cond.get("cls") or "").encode(WIN_TEXT, "replace")
        if not text and not cls:
            raise ValueError("a window watch needs text (of its title) or cls")
        if len(text) > TRIG_TEXT or len(cls) > TRIG_CLS:
            raise ValueError(f"the text is {TRIG_TEXT} bytes at most, the class {TRIG_CLS}")
        c = b""
    elif k in (10, 11, 12):
        x, y, w, h = (int(cond[n]) for n in ("x", "y", "w", "h"))
        if w < 1 or h < 1 or w > 256 or h > 256 or w * h > WATCH_PIXELS or x < 0 or y < 0:
            raise ValueError(f"a watched rectangle is {WATCH_PIXELS} pixels at most (64 x 64, say), 256 a side")
        r, g, b = (int(v) & 0xFF for v in (cond.get("rgb") or (0, 0, 0)))
        count = int(cond.get("count", 1))
        if k != 10 and not 1 <= count <= w * h:
            raise ValueError("count is 1 to the rectangle's pixels")
        c = struct.pack("<HHHHBBBBH", x, y, w, h, r, g, b, int(cond.get("tolerance", 0)) & 0xFF, count)
    elif k in (20, 21, 22):
        data = bytes(cond.get("bytes") or b"")
        n = len(data) if k != 22 else int(cond.get("length", 1))
        if not 1 <= n <= WATCH_BYTES:
            raise ValueError(f"watched memory is 1 to {WATCH_BYTES} bytes")
        c = struct.pack("<IB3x", int(cond["address"]) & 0xFFFFFFFF, n) + (data if k != 22 else b"")
    else:
        c = struct.pack("<HBB", int(cond["port"]) & 0xFFFF, int(cond.get("mask", 0xFF)) & 0xFF,
                        int(cond["value"]) & 0xFF)
    return (struct.pack("<BBBBHIHHB", 0, int(number), k, 1 if repeat else 0, max(0, min(int(poll_ms), 0xFFFF)),
                        max(0, min(int(limit_ms), 0xFFFFFFFF)), max(0, min(int(gap_ms), 0xFFFF)),
                        max(0, min(int(times), 0xFFFF)), len(steps))
            + c.ljust(24, b"\0") + b"".join(steps) + bytes([len(text)]) + text + bytes([len(cls)]) + cls)


def pack_win_watch_list() -> bytes:
    return b"\x01"


def pack_win_watch_off(number: int = 0) -> bytes:
    return bytes([2, number & 0xFF])


def pack_win_watch_silence(seconds: int) -> bytes:
    return struct.pack("<BH", 3, max(0, min(int(seconds), 0xFFFF)))


def unpack_win_watch(p: bytes) -> None:
    _win_status(p, "WIN_WATCH")


def unpack_win_watch_list(p: bytes) -> dict:
    _win_status(p, "WIN_WATCH")
    if len(p) < 4:
        raise ProtocolError("WIN_WATCH: short answer")
    n, cost = struct.unpack_from("<BH", p, 1)
    out = []
    for i in range(n):
        if len(p) < 4 + (i + 1) * 25:
            break
        state, kind, flags, done, steps, fired, last, armed, looks, detail = struct.unpack_from("<BBBBBIIIII", p, 4 + i * 25)
        out.append({"trigger": i + 1, "state": WATCH_STATES.get(state, str(state)),
                    "watching": WATCH_NAMES.get(kind, "") if state else "", "repeat": bool(flags & 1),
                    "steps_done": done, "steps": steps, "fired": fired, "last_ms": last, "armed_ms": armed,
                    "looks": looks, "detail": detail})
    return {"screen_look_ms": cost, "triggers": out}


# ---- Windows NT's kernel driver (src/nt/kagent.c): NT_INFO, NT_MODS, NT_REG, NT_HOLD, and a stop's words ----

STOP_NAMES = {
    0x0A: "IRQL_NOT_LESS_OR_EQUAL", 0x1E: "KMODE_EXCEPTION_NOT_HANDLED", 0x24: "NTFS_FILE_SYSTEM",
    0x2E: "DATA_BUS_ERROR", 0x3F: "NO_MORE_SYSTEM_PTES", 0x44: "MULTIPLE_IRP_COMPLETE_REQUESTS",
    0x4E: "PFN_LIST_CORRUPT", 0x50: "PAGE_FAULT_IN_NONPAGED_AREA", 0x51: "REGISTRY_ERROR",
    0x58: "FTDISK_INTERNAL_ERROR", 0x69: "IO1_INITIALIZATION_FAILED", 0x6B: "PROCESS1_INITIALIZATION_FAILED",
    0x73: "CONFIG_LIST_FAILED", 0x74: "BAD_SYSTEM_CONFIG_INFO", 0x76: "PROCESS_HAS_LOCKED_PAGES",
    0x77: "KERNEL_STACK_INPAGE_ERROR", 0x79: "MISMATCHED_HAL", 0x7A: "KERNEL_DATA_INPAGE_ERROR",
    0x7B: "INACCESSIBLE_BOOT_DEVICE", 0x7F: "UNEXPECTED_KERNEL_MODE_TRAP", 0x80: "NMI_HARDWARE_FAILURE",
    0x8E: "KERNEL_MODE_EXCEPTION_NOT_HANDLED", 0x9C: "MACHINE_CHECK_EXCEPTION", 0x9F: "DRIVER_POWER_STATE_FAILURE",
    0xBE: "ATTEMPTED_WRITE_TO_READONLY_MEMORY", 0xC2: "BAD_POOL_CALLER", 0xC4: "DRIVER_VERIFIER_DETECTED_VIOLATION",
    0xC5: "DRIVER_CORRUPTED_EXPOOL", 0xCE: "DRIVER_UNLOADED_WITHOUT_CANCELLING_PENDING_OPERATIONS",
    0xD1: "DRIVER_IRQL_NOT_LESS_OR_EQUAL", 0xD8: "DRIVER_USED_EXCESSIVE_PTES", 0xE2: "MANUALLY_INITIATED_CRASH",
    0xEA: "THREAD_STUCK_IN_DEVICE_DRIVER", 0xED: "UNMOUNTABLE_BOOT_VOLUME", 0xF2: "HARDWARE_INTERRUPT_STORM",
    0xF4: "CRITICAL_OBJECT_TERMINATION", 0xC000021A: "STATUS_SYSTEM_PROCESS_TERMINATED",
    0xDEADDEAD: "MANUALLY_INITIATED_CRASH1 (asked for: nt_hold crash_test)",
    0xC0000218: "STATUS_CANNOT_LOAD_REGISTRY_FILE", 0xC0000221: "STATUS_IMAGE_CHECKSUM_MISMATCH",
}
REG_TYPES = {0: "none", 1: "string", 2: "expand_string", 3: "binary", 4: "dword", 7: "multi_string"}
REG_KINDS = {v: k for k, v in REG_TYPES.items()}


def stop_words(code: int, params) -> dict:
    """A stop (a blue screen) as it is written: *** STOP: 0x0000007B (0x..., 0x..., 0x..., 0x...) NAME."""
    name = STOP_NAMES.get(code, "")
    return {"code": code, "params": list(params), "name": name,
            "text": "*** STOP: 0x%08X (%s)%s" % (code, ", ".join("0x%08X" % v for v in params), " " + name if name else "")}


def unpack_nt_info(p: bytes) -> dict:
    """[status][flags][major][minor][build:2][up ms:4][modules:2][port:2][irq][baud:4][stop code:4][4 x param:4]
    [bytes lost:4][stop wait s:2]"""
    _win_status(p, "NT_INFO")
    if len(p) < 45:
        raise ProtocolError("NT_INFO: short answer")
    flags, major, minor, build, up, nmod, port, irq, baud = struct.unpack_from("<BBBHIHHBI", p, 1)
    code, p1, p2, p3, p4, lost, wait = struct.unpack_from("<IIIIIIH", p, 19)
    out = {"service_attached": bool(flags & 1), "serial_by_interrupt": bool(flags & 2), "stopped": bool(flags & 4),
           "held": bool(flags & 8), "driver_has_serial": bool(flags & 16), "shutting_down": bool(flags & 32),
           "version": f"{major}.{minor:02d}",
           "build": build, "up_ms": up, "modules": nmod, "port": port, "irq": irq, "baud": baud,
           "bytes_lost": lost, "stop_wait_s": wait}
    if flags & 4:
        out["stop"] = stop_words(code, (p1, p2, p3, p4))
    return out


def pack_nt_mods(start: int = 0) -> bytes:
    return struct.pack("<H", start)


def unpack_nt_mods(p: bytes) -> tuple:
    """-> ([{base, size, name}], more)"""
    _win_status(p, "NT_MODS")
    if len(p) < 4:
        raise ProtocolError("NT_MODS: short answer")
    count, more = struct.unpack_from("<HB", p, 1)
    out, o = [], 4
    for _ in range(count):
        base, size, n = struct.unpack_from("<IIB", p, o)
        out.append({"base": base, "size": size, "name": p[o + 9:o + 9 + n].decode("latin-1")})
        o += 9 + n
    return out, bool(more)


def _reg_key(key: str) -> bytes:
    k = key.replace("/", "\\").encode("latin-1", "replace")
    if not k or len(k) > 500:
        raise ValueError("a registry key is HKLM\\... (or HKU\\...), 500 characters at most")
    return struct.pack("<H", len(k)) + k


def _reg_name(name: str) -> bytes:
    n = (name or "").encode("latin-1", "replace")
    if len(n) > 255:
        raise ValueError("a value's name is 255 characters at most")
    return bytes([len(n)]) + n


def reg_data(kind: str, value) -> tuple:
    """A value as a tool gives it -> (the registry's type, its bytes). string / expand_string: text; dword: a
    number; multi_string: a list of texts; binary: bytes or hex."""
    t = REG_KINDS.get(kind)
    if t is None:
        raise ValueError(f"a registry value's kind is one of {', '.join(REG_KINDS)}")
    if t in (1, 2):
        return t, (str(value) + "\0").encode("utf-16-le")
    if t == 4:
        return t, struct.pack("<I", int(value, 0) if isinstance(value, str) else int(value))
    if t == 7:
        return t, ("".join(str(v) + "\0" for v in value) + "\0").encode("utf-16-le")
    return t, (bytes.fromhex(value) if isinstance(value, str) else bytes(value or b""))


def reg_value(type_: int, data: bytes):
    """The registry's bytes -> what a person reads: a number, a text, a list of texts, hex."""
    if type_ == 4 and len(data) >= 4:
        return struct.unpack_from("<I", data)[0]
    if type_ in (1, 2):
        return data.decode("utf-16-le", "replace").split("\0")[0]
    if type_ == 7:
        return [x for x in data.decode("utf-16-le", "replace").split("\0") if x]
    return data.hex(" ")


def pack_nt_reg_get(key: str, name: str) -> bytes:
    return b"\x00" + _reg_key(key) + _reg_name(name)


def pack_nt_reg_set(key: str, name: str, type_: int, data: bytes, create: bool = False) -> bytes:
    if len(data) > 3500:
        raise ValueError("a value set from here is 3500 bytes at most")
    return (b"\x01" + _reg_key(key) + _reg_name(name) + struct.pack("<IH", type_, len(data)) + data
            + (b"\x01" if create else b""))


def pack_nt_reg_key(key: str, index: int) -> bytes:
    return b"\x02" + _reg_key(key) + struct.pack("<I", index)


def pack_nt_reg_value(key: str, index: int) -> bytes:
    return b"\x03" + _reg_key(key) + struct.pack("<I", index)


def pack_nt_reg_delete(key: str, name: str) -> bytes:
    return b"\x04" + _reg_key(key) + _reg_name(name)


def unpack_nt_reg_get(p: bytes) -> dict:
    _win_status(p, "NT_REG")
    type_, n = struct.unpack_from("<IH", p, 1)
    data = bytes(p[7:7 + n])
    return {"type": REG_TYPES.get(type_, str(type_)), "value": reg_value(type_, data), "bytes": len(data)}


def unpack_nt_reg_key(p: bytes):
    """-> the key's name, or None past the last."""
    if p and len(p) == 1 and p[0] == Status.EOF:
        return None
    _win_status(p, "NT_REG")
    return p[2:2 + p[1]].decode("latin-1")


def unpack_nt_reg_value(p: bytes):
    if p and len(p) == 1 and p[0] == Status.EOF:
        return None
    _win_status(p, "NT_REG")
    type_, n = struct.unpack_from("<IB", p, 1)
    name = p[6:6 + n].decode("latin-1")
    dl = struct.unpack_from("<H", p, 6 + n)[0]
    data = bytes(p[8 + n:8 + n + dl])
    return {"name": name, "type": REG_TYPES.get(type_, str(type_)), "value": reg_value(type_, data)}


def unpack_nt_hold(p: bytes) -> dict:
    _win_status(p, "NT_HOLD")
    return {"held": bool(p[1]) if len(p) > 1 else False, "stopped": bool(p[2]) if len(p) > 2 else False}


# WIN_NET: the network link through Windows' own TCP/IP, begun and ended by a command. For a COMRADE that was
# loaded without /win (on its serial line, say): the device then makes the connection itself, as /win has it
# make it from Windows' start. It lasts until it is ended or Windows is; the serial line goes on beside it.
NET_ID_MAX = 11
NET_HOST_MAX = 47
WIN_NET_CODES = {
    0: None,
    1: "Windows is not running with COMRADE's device in it (386 enhanced mode, COMRADE loaded before Windows)",
    2: "COMRADE has the network card itself (a packet driver's link): Windows cannot have it as well",
    3: "there is a link through Windows already (or it is still closing): end it first",
    4: "the device did not understand the request (an older COMRADE.EXE, or a bad port, address or name)",
    5: "COMRADE's command line asked for no link through Windows (/win): give a port, or an address and port",
    6: "there is no link through Windows to end",
}
WIN_NET_STATES = {0: "none", 1: "waiting for Windows' TCP/IP", 2: "this Windows cannot do it",
                  3: "Windows has no TCP/IP to use (no WINSOCK.DLL, or it would not start)", 4: "listening",
                  5: "connecting", 6: "connected", 7: "the name could not be looked up", 8: "stopped"}


def pack_win_net_state() -> bytes:
    return b"\x00"


def pack_win_net_stop() -> bytes:
    return b"\x02"


def pack_win_net_start(port: int = 0, host: str = "", pairing: str = "", listen: bool = False) -> bytes:
    """Listen on `port` (listen=True), or connect to host:port (an address or a name), with a pairing code or
    not. With nothing given: as COMRADE's command line said (/win), after a stop."""
    if not listen and not host and not port:
        return b"\x01\x00"
    if not 0 < int(port) < 65536:
        raise ValueError("the port is 1 to 65535")
    code = pairing.encode("ascii")
    if len(code) > NET_ID_MAX:
        raise ValueError(f"a pairing code is {NET_ID_MAX} characters at most")
    if listen:
        if host:
            raise ValueError("listening takes a port alone")
        return struct.pack("<BBHI", 1, 1, port, 0) + bytes([len(code)]) + code + b"\x00"
    if not host:
        raise ValueError("connect to whom? give the bridge's or gateway's address or name")
    peer, name = b"\x00\x00\x00\x00", b""
    parts = host.split(".")
    if len(parts) == 4 and all(x.isdigit() and int(x) < 256 for x in parts):
        peer = bytes(int(x) for x in parts)
    else:
        name = host.encode("ascii")
        if not name or len(name) > NET_HOST_MAX:
            raise ValueError(f"a host name is {NET_HOST_MAX} characters at most")
    return struct.pack("<BBH", 1, 2, port) + peer + bytes([len(code)]) + code + bytes([len(name)]) + name


def unpack_win_net(p: bytes) -> dict:
    """[code][how][mode][state][Windows' error:2][this PC's address:4][port:2][peer:4]"""
    if len(p) == 1 and p[0] != 0:
        # an older COMRADE.EXE answers a request it does not know with a bare status
        return {"code": 4, "refused": WIN_NET_CODES[4], "how": "none", "mode": None, "state": "none", "state_code": 0,
                "error": 0, "address": None, "port": 0, "peer": None, "up": False}
    if len(p) < 16:
        raise ProtocolError("WIN_NET: short answer")
    code, how, mode, state, err = struct.unpack_from("<BBBBH", p, 0)
    ip, port, peer = p[6:10], struct.unpack_from("<H", p, 10)[0], p[12:16]
    dotted = lambda b: ".".join(str(x) for x in b) if any(b) else None
    return {"code": code, "refused": WIN_NET_CODES.get(code, f"refused ({code})"),
            "how": {0: "none", 1: "command line", 2: "command"}.get(how, str(how)),
            "mode": {1: "listen", 2: "connect"}.get(mode), "state": WIN_NET_STATES.get(state, str(state)),
            "state_code": state, "error": err, "address": dotted(ip), "port": port, "peer": dotted(peer),
            "up": state == 6}


# DOS file-attribute bits
A_RDONLY = 0x01
A_HIDDEN = 0x02
A_SYSTEM = 0x04
A_VOLID = 0x08
A_SUBDIR = 0x10
A_ARCH = 0x20


def _dos_datetime(date: int, time: int) -> str:
    """Decode the packed DOS wr_date/wr_time words to 'YYYY-MM-DD HH:MM:SS'."""
    day = date & 0x1F
    month = (date >> 5) & 0x0F
    year = 1980 + ((date >> 9) & 0x7F)
    sec = (time & 0x1F) * 2
    minute = (time >> 5) & 0x3F
    hour = (time >> 11) & 0x1F
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return ""
    return f"{year:04d}-{month:02d}-{day:02d} {hour:02d}:{minute:02d}:{sec:02d}"


def unpack_dir_data(p: bytes) -> dict:
    """DIR_DATA: [count:2][more:1][entries], each entry
       [attr:1][wr_time:2][wr_date:2][size:4][namelen:1][name]."""
    count = p[0] | (p[1] << 8)
    more = bool(p[2])
    entries = []
    off = 3
    for _ in range(count):
        attr = p[off]
        wtime = p[off + 1] | (p[off + 2] << 8)
        wdate = p[off + 3] | (p[off + 4] << 8)
        size = p[off + 5] | (p[off + 6] << 8) | (p[off + 7] << 16) | (p[off + 8] << 24)
        nl = p[off + 9]
        off += 10
        name = dec_cp437(p[off:off + nl])
        off += nl
        entries.append({
            "name": name, "size": size, "attr": attr,
            "is_dir": bool(attr & A_SUBDIR),
            "is_hidden": bool(attr & A_HIDDEN),
            "is_system": bool(attr & A_SYSTEM),
            "is_readonly": bool(attr & A_RDONLY),
            "mtime": _dos_datetime(wdate, wtime),
        })
    return {"count": count, "more": more, "entries": entries}


# --------------------------------------------- host -> DOS payload parsers (DOS side)

def unpack_keys(p: bytes):
    (n,) = struct.unpack_from("<H", p, 0)
    out = []
    off = 2
    for _ in range(n):
        out.append((p[off], p[off + 1]))
        off += 2
    return out


def unpack_file_read(p: bytes):
    path, off = _unpack_str(p, 0)
    offset, max_len = struct.unpack_from("<IH", p, off)
    return path, offset, max_len


def unpack_file_write(p: bytes):
    path, off = _unpack_str(p, 0)
    flags, offset, dlen = struct.unpack_from("<BIH", p, off)
    off += 7
    return path, flags, offset, p[off:off + dlen]


def unpack_console_get(p: bytes):
    return struct.unpack("<IH", p)


def unpack_dir_list(p: bytes):
    """DOS-side parse of DIR_LIST: [path:str][start:2]. Returns (path, start)."""
    path, off = _unpack_str(p, 0)
    (start,) = struct.unpack_from("<H", p, off)
    return path, start


# ----------------------------------------------- DOS -> host payload builders (DOS side)

def pack_hello(cols: int, rows: int, chunk_max: int, machine: str,
               ver: int = PROTO_VER) -> bytes:
    return struct.pack("<BBBH", ver, cols, rows, chunk_max) + _pack_str(machine)


def pack_pong(uptime_ticks: int = 0) -> bytes:
    return struct.pack("<I", uptime_ticks)


def pack_screen_data(mode: int, cols: int, rows: int, cur_col: int,
                     cur_row: int, cur_vis: int, cells: bytes) -> bytes:
    return struct.pack("<BBBBBB", mode, cols, rows, cur_col, cur_row, cur_vis) + cells


def pack_keys_ack(injected: int) -> bytes:
    return struct.pack("<H", injected)


def pack_file_data(status: int, total: int, offset: int, data: bytes) -> bytes:
    return struct.pack("<BIIH", status, total, offset, len(data)) + data


def pack_file_wrok(status: int, written: int) -> bytes:
    return struct.pack("<BI", status, written)


def pack_console_data(base_seq: int, next_seq: int, overflow: int,
                      data: bytes) -> bytes:
    return struct.pack("<IIBH", base_seq, next_seq, overflow, len(data)) + data


def pack_error(code: int, msg: str = "") -> bytes:
    return struct.pack("<B", code) + _pack_str(msg)


# -------------------------------------------------- DOS -> host payload parsers (host side)

WIN_MODES = ("none", "standard", "enhanced", "nt", "nt-kernel")      # HELLO's "windows" byte
WIN_MODE_NT = 3
WIN_MODE_NT_KERNEL = 4      # Windows NT, COMRADE's kernel driver alone on the line: before its service runs, or in a stop


def unpack_hello(p: bytes):
    ver, cols, rows, chunk_max = struct.unpack_from("<BBBH", p, 0)
    machine, off = _unpack_str(p, 5)
    out = {"proto_ver": ver, "cols": cols, "rows": rows,
           "chunk_max": chunk_max, "machine": machine}
    if len(p) >= off + 11:
        # Newer agents: what the copy has (older ones end at the name: no "network" key then).
        flags = p[off]
        ip, peer = p[off + 1:off + 5], p[off + 5:off + 9]
        port = struct.unpack_from("<H", p, off + 9)[0]
        # 32: the network link is not the resident part's own (a packet driver) but Windows' (COMRADE /win):
        # its device there keeps the connection, through Windows' TCP/IP.
        net = {"built_in": bool(flags & 1), "on": bool(flags & 2)}
        if flags & 32:
            net["in_windows"] = True
        if flags & 2:
            net.update(address=".".join(map(str, ip)) if any(ip) else None, connected=bool(flags & 8),
                       peer=".".join(map(str, peer)) if any(peer) else None, port=port, paired=bool(flags & 16))
        out["network"] = net
        out["serial"] = bool(flags & 4)
    if len(p) >= off + 14:
        # Newer still: Windows. mode 0 none, 1 standard, 2 386 enhanced; vmm is set once COMRADE's
        # device is loaded there and answers the WIN_* requests. mode 3 is Windows NT (COMRADNT, src/nt): the
        # agent is a service there and answers them itself, and the version is the system's (4.00, 5.00, 5.01).
        mode, vmm = p[off + 11], struct.unpack_from("<H", p, off + 12)[0]
        out["windows"] = {"mode": WIN_MODES[mode] if mode < len(WIN_MODES) else str(mode),
                          "device": bool(vmm), "version": f"{vmm >> 8}.{vmm & 255:02d}" if vmm else None}
        if mode == WIN_MODE_NT_KERNEL:
            # The kernel driver alone: no desktop, no shell. Memory, ports, files, the registry, the modules, a
            # restart (NT_* and the plain requests). One more byte: 1 Windows is held at the driver's start, 2 it
            # has stopped (a blue screen) and the driver answers from inside the stop.
            k = p[off + 14] if len(p) > off + 14 else 0
            out["windows"].update(device=False, kernel=True, held=bool(k & 1), stopped=bool(k & 2))
        elif mode < WIN_MODE_NT and len(p) >= off + 19:
            # Newer still: file transfers. The most bytes a FILE_READ may ask for and a FILE_WRITE may carry on the
            # link this answer came over (in the mode the machine is in now), and bit 0: it keeps a file open
            # between chunks when asked (RF_KEEP / WF_KEEP).
            rmax, wmax, caps = struct.unpack_from("<HHB", p, off + 14)
            out["files"] = {"read_max": rmax, "write_max": wmax, "keep_open": bool(caps & 1)}
            if len(p) >= off + 23:
                # And streams (STREAM): a file is sent as one / taken as one, the most bytes a piece has on this
                # link, and how many written pieces may be on their way unanswered.
                scaps, sframe, swin = struct.unpack_from("<BHB", p, off + 19)
                out["files"].update(stream_read=bool(scaps & 1), stream_write=bool(scaps & 2),
                                    stream_frame=sframe, stream_window=swin)
    return out


def unpack_pong(p: bytes):
    return struct.unpack_from("<I", p, 0)[0] if len(p) >= 4 else 0


def unpack_screen_data(p: bytes):
    mode, cols, rows, cur_col, cur_row, cur_vis = struct.unpack_from("<BBBBBB", p, 0)
    cells = p[6:]
    return {"mode": mode, "cols": cols, "rows": rows,
            "cursor": {"col": cur_col, "row": cur_row, "visible": bool(cur_vis)},
            "cells": cells}


def unpack_keys_ack(p: bytes):
    return struct.unpack_from("<H", p, 0)[0]


def unpack_file_data(p: bytes):
    status, total, offset, dlen = struct.unpack_from("<BIIH", p, 0)
    if len(p) < 11 + dlen:                # short payload -> corrupt frame, don't
        raise ProtocolError(             # silently return a truncated tail
            f"FILE_DATA short: have {len(p)} bytes, header claims {11 + dlen}")
    data = p[11:11 + dlen]
    return {"status": status, "total": total, "offset": offset, "data": data}


def unpack_file_wrok(p: bytes):
    status, written = struct.unpack_from("<BI", p, 0)
    return {"status": status, "written": written}


def unpack_console_data(p: bytes):
    base_seq, next_seq, overflow, dlen = struct.unpack_from("<IIBH", p, 0)
    data = p[11:11 + dlen]
    return {"base_seq": base_seq, "next_seq": next_seq,
            "overflow": bool(overflow), "data": data}


def unpack_error(p: bytes):
    (code,) = struct.unpack_from("<B", p, 0)
    msg, _ = _unpack_str(p, 1)
    return code, msg
