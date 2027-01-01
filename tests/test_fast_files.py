"""File transfers: the file kept open between chunks (RF_KEEP / WF_KEEP), and the chunk sizes the
machine names per link in HELLO."""

import asyncio
import struct

from comrade import protocol
from comrade.connection import ConnectionManager
from comrade.protocol import Op, Status


def hello(files=None, mode=0):
    p = protocol.pack_hello(80, 25, 1024, "COMRADE/12345678.20270101000000")
    p += bytes([4]) + bytes(10) + bytes([mode]) + struct.pack("<H", 0)
    if files:
        p += struct.pack("<HHB", *files)
    return p


def test_hello_names_the_sizes():
    h = protocol.unpack_hello(hello((4096, 3584, 1)))
    assert h["files"] == {"read_max": 4096, "write_max": 3584, "keep_open": True}
    assert h["chunk_max"] == 1024


def test_older_hello_has_no_files():
    assert "files" not in protocol.unpack_hello(hello())


def test_nt_kernel_byte_is_not_taken_for_sizes():
    p = hello(mode=protocol.WIN_MODE_NT_KERNEL) + bytes([1, 0, 0, 0, 0])
    h = protocol.unpack_hello(p)
    assert "files" not in h and h["windows"]["held"]


def test_read_flags_only_when_set():
    plain = protocol.pack_file_read("C:\\A", 5, 100)
    assert protocol.pack_file_read("C:\\A", 5, 100, 0) == plain
    assert protocol.pack_file_read("C:\\A", 5, 100, protocol.RF_KEEP) == plain + b"\x01"


class Machine:
    """Answers FILE_READ / FILE_WRITE from a dict of files, and notes every request."""

    def __init__(self, cm, files=None):
        self.files = dict(files or {})
        self.seen = []
        cm._request_retry_busy = self.request

    async def request(self, op, payload, timeout=None, **kw):
        n = struct.unpack_from("<H", payload)[0]
        path = payload[2:2 + n].decode()
        rest = payload[2 + n:]
        if op == Op.FILE_READ:
            off, want = struct.unpack_from("<IH", rest)
            flags = rest[6] if len(rest) > 6 else 0
            self.seen.append(("r", off, want, flags))
            data = self.files[path]
            return Op.FILE_DATA, protocol.pack_file_data(Status.OK, len(data), off, data[off:off + want])
        flags, off, ln = struct.unpack_from("<BIH", rest)
        self.seen.append(("w", off, ln, flags))
        cur = b"" if flags & protocol.WF_TRUNC else self.files.get(path, b"")
        if flags & protocol.WF_APPEND:
            off = len(cur)
        self.files[path] = cur[:off] + rest[7:7 + ln]
        return Op.FILE_WROK, protocol.pack_file_wrok(Status.OK, ln)


def make(files=None, **how):
    cm = ConnectionManager()
    cm.hello = protocol.unpack_hello(hello(how.get("sizes")))
    cm._note_hello()
    return cm, Machine(cm, files)


def test_sizes_and_keep_from_hello():
    cm, m = make({"F": bytes(range(256)) * 40}, sizes=(4096, 3584, 1))       # 10240 bytes
    data, total, eof = asyncio.run(cm.read_file("F"))
    assert data == m.files["F"] and eof
    assert [s[2] for s in m.seen] == [4096, 4096, 4096]
    assert all(s[3] == protocol.RF_KEEP for s in m.seen)          # to the end: the machine closes at the end itself
    m.seen.clear()
    asyncio.run(cm.write_file("G", bytes(8000)))
    assert [(s[1], s[2]) for s in m.seen] == [(0, 3584), (3584, 3584), (7168, 832)]
    assert [s[3] for s in m.seen] == [protocol.WF_TRUNC | protocol.WF_KEEP, protocol.WF_KEEP, 0]   # the last closes


def test_a_read_of_a_part_ends_without_keep():
    cm, m = make({"F": bytes(5000)}, sizes=(1024, 1024, 1))
    asyncio.run(cm.read_file("F", offset=10, length=2500))
    assert [(s[1], s[2], s[3]) for s in m.seen] == [(10, 1024, 1), (1034, 1024, 1), (2058, 452, 0)]


def test_append_keeps_and_closes():
    cm, m = make({"F": b"ab"}, sizes=(1024, 1024, 1))
    asyncio.run(cm.write_file("F", bytes(1500), mode="append"))
    assert [s[3] for s in m.seen] == [protocol.WF_APPEND | protocol.WF_KEEP, protocol.WF_APPEND]
    assert len(m.files["F"]) == 1502


def test_an_older_machine_sees_nothing_new():
    cm, m = make({"F": bytes(3000)})                               # no sizes in HELLO
    asyncio.run(cm.read_file("F"))
    asyncio.run(cm.write_file("G", bytes(3000)))
    assert all(s[2] <= 1024 for s in m.seen)
    assert all(s[3] in (0, protocol.WF_TRUNC) for s in m.seen)     # no keep flags, no flags byte on reads
