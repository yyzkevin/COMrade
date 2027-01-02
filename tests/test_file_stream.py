"""
test_file_stream.py - files sent and taken as streams (STREAM, doc/PROTOCOL.md), against a machine of our own
making that speaks them as COMRADE does.

A read: one request, then the pieces come by themselves (FILE_DATA under the request's number) and a
STREAM_END. A write: STREAM [1], then FILE_WRITE frames marked WF_STREAM, sent without waiting for each answer
(at most the machine's window unanswered), and STREAM [2], which the machine answers once the file is closed.
Either can be stopped (STREAM [3]). The tools choose with transfer = auto | stream | chunk, fall back to
chunks on a COMRADE that has no streams, and go on in chunks when a stream breaks off.
"""

import asyncio
import os
import struct
import zlib

import pytest

from comrade import protocol
from comrade.connection import ConnectionManager, DosError
from comrade.protocol import Op, Status
from mock_dos import MockDos


class StreamDos(MockDos):
    """MockDos with streams: frame bytes a piece, `window` written pieces unanswered at most."""

    def __init__(self, streams=True, frame=1024, window=2, **kw):
        super().__init__(chunk_max=1024, **kw)
        self.streams, self.frame, self.window = streams, frame, window
        self.seen = []                  # (op, first byte or flags) of every file request
        self.pace = 0.0                 # seconds between the pieces of a read
        self.lose_piece = None          # a read's piece (by number) that never goes out
        self.stall_after = None         # a read goes silent after that many pieces
        self.bad_crc = False
        self.disk = None                # bytes the disk takes in all
        self.hold = 0.0                 # how long a written piece's answer takes
        self.unanswered = self.most_unanswered = 0
        self.rs = None                  # the read stream's task
        self.ws = None                  # {bytes, crc, fail} of the write in hand
        self.stops = 0
        self.closed = []                # files "closed" by a STREAM [2]

    def _hello(self):
        h = protocol.pack_hello(self.cols, self.rows, self.chunk_max, "COMRADE/12345678.20270102000000")
        h += bytes([4]) + bytes(10) + bytes([0]) + struct.pack("<H", 0)
        h += struct.pack("<HHB", self.frame, self.frame, 1)
        if self.streams:
            h += struct.pack("<BHB", 3, self.frame, self.window)
        return h

    async def _read_stream(self, rid, path, off, length, frame, flags):
        data = self.fs.get(path.upper())
        if data is None:
            await self._send(Op.FILE_DATA, rid, protocol.pack_file_data(Status.NOT_FOUND, 0, off, b""))
            await self._send(Op.STREAM_END, rid, struct.pack("<BIIB", Status.NOT_FOUND, 0, 0, 0))
            return
        end = len(data) if length == 0xFFFFFFFF else min(len(data), off + length)
        sent, crc, k = 0, 0, 0
        while off + sent < end:
            piece = bytes(data[off + sent:min(end, off + sent + frame)])
            if self.stall_after is not None and k >= self.stall_after:
                await asyncio.sleep(3600)
            if k != self.lose_piece:
                await self._send(Op.FILE_DATA, rid, protocol.pack_file_data(Status.OK, len(data), off + sent, piece))
            crc = zlib.crc32(piece, crc)
            sent += len(piece)
            k += 1
            await asyncio.sleep(self.pace)
        if self.bad_crc:
            crc ^= 1
        await self._send(Op.STREAM_END, rid, struct.pack("<BIIB", Status.OK, sent, crc & 0xFFFFFFFF, flags & 1))

    async def _dispatch(self, op, rid, p):
        if op == Op.STREAM:
            self.seen.append(("stream", p[0]))
            if not self.streams:
                await self._send(Op.ERROR, rid, protocol.pack_error(Status.BAD_ARGS, ""))
            elif p[0] == protocol.STREAM_READ:
                flags, frame, pl = struct.unpack_from("<BHH", p, 1)
                path = p[6:6 + pl].decode("cp437")
                off, length = struct.unpack_from("<II", p, 6 + pl)
                self.rs = asyncio.ensure_future(self._read_stream(
                    rid, path, off, length, min(frame or self.frame, self.frame), flags))
            elif p[0] == protocol.STREAM_WRITE:
                self.ws = {"bytes": 0, "crc": 0, "fail": 0, "flags": p[1]}
                await self._send(Op.STREAM_OK, rid, struct.pack("<BBHH", Status.OK, 1, self.frame, self.window))
            elif p[0] == protocol.STREAM_WRITE_END:
                ws, self.ws = self.ws, None
                st = Status.CANCELLED if ws is None else ws["fail"]
                ws = ws or {"bytes": 0, "crc": 0, "flags": 0}
                self.closed.append(ws["bytes"])
                await self._send(Op.STREAM_END, rid, struct.pack(
                    "<BIIB", st, ws["bytes"], ws["crc"] & 0xFFFFFFFF, ws["flags"] & 1))
            elif p[0] == protocol.STREAM_STOP:
                self.stops += 1
                if self.rs is not None and not self.rs.done():
                    self.rs.cancel()
                if self.ws is not None:
                    self.ws["fail"] = Status.CANCELLED
                await self._send(Op.STREAM_END, rid, struct.pack("<BIIB", Status.CANCELLED, 0, 0, 0))
            return
        if op == Op.FILE_WRITE:
            path, flags, off, data = protocol.unpack_file_write(p)
            self.seen.append(("write", flags, off, len(data)))
            if flags & protocol.WF_STREAM:
                self.unanswered += 1
                self.most_unanswered = max(self.most_unanswered, self.unanswered)
                asyncio.ensure_future(self._piece(rid, path, flags, off, data))
                return
        elif op == Op.FILE_READ:
            self.seen.append(("read", 0))
        await super()._dispatch(op, rid, p)

    async def _piece(self, rid, path, flags, off, data):
        await asyncio.sleep(self.hold)
        self.unanswered -= 1
        ws = self.ws
        if ws is None or ws["fail"]:
            await self._send(Op.FILE_WROK, rid, protocol.pack_file_wrok(Status.CANCELLED, 0))
            return
        take = len(data)
        if self.disk is not None:
            take = max(0, min(take, self.disk - ws["bytes"]))
        key = path.upper()
        if flags & protocol.WF_TRUNC:
            self.fs[key] = bytearray()
        buf = self.fs.setdefault(key, bytearray())
        if flags & protocol.WF_APPEND:
            buf.extend(data[:take])
        else:
            buf[off:off + take] = data[:take]
        ws["bytes"] += take
        ws["crc"] = zlib.crc32(data[:take], ws["crc"])
        if take < len(data):
            ws["fail"] = Status.SHORT
        await self._send(Op.FILE_WROK, rid, protocol.pack_file_wrok(Status.OK, take))


def run(body, **kw):
    """body(cm, dos) with a bridge connected to a StreamDos."""
    async def go():
        dos = await StreamDos(**kw).start_server()
        cm = ConnectionManager(op_timeout=2.0)
        await cm.start(dos.open_stream)
        await cm.probe(2)
        try:
            return await body(cm, dos)
        finally:
            await cm.stop()
            await dos.close()
    return asyncio.run(go())


DATA = os.urandom(10 * 1024 + 77)


def test_hello_tells_of_streams():
    async def body(cm, dos):
        return cm.hello["files"], cm.stream_read, cm.stream_write, cm.stream_frame, cm.stream_window
    files, r, w, frame, window = run(body)
    assert r and w and frame == 1024 and window == 2
    assert files["stream_read"] and files["stream_write"]


def test_read_as_a_stream_is_one_request():
    async def body(cm, dos):
        dos.fs["C:\\A.BIN"] = bytearray(DATA)
        data, total, eof = await cm.read_file("C:\\A.BIN")
        return data, total, eof, dos.seen, cm.last_transfer
    data, total, eof, seen, lt = run(body)
    assert data == DATA and total == len(DATA) and eof
    assert seen == [("stream", 0)]                       # no FILE_READ at all
    assert lt["transfer"] == "stream" and lt["bytes"] == len(DATA) and lt["kb_per_s"] > 0


def test_read_a_part_and_an_empty_file():
    async def body(cm, dos):
        dos.fs["C:\\A.BIN"] = bytearray(DATA)
        dos.fs["C:\\E.BIN"] = bytearray()
        part, _, eof = await cm.read_file("C:\\A.BIN", offset=1000, length=5000, transfer="stream")
        empty, total, eof2 = await cm.read_file("C:\\E.BIN", transfer="stream")
        return part, eof, empty, total, eof2
    part, eof, empty, total, eof2 = run(body)
    assert part == DATA[1000:6000] and not eof
    assert empty == b"" and total == 0 and eof2


def test_small_reads_stay_chunks_in_auto():
    async def body(cm, dos):
        dos.fs["C:\\A.BIN"] = bytearray(DATA)
        data, _, _ = await cm.read_file("C:\\A.BIN", offset=0, length=1500)
        return data, dos.seen, cm.last_transfer["transfer"]
    data, seen, how = run(body)
    assert data == DATA[:1500] and how == "chunk" and ("stream", 0) not in seen


def test_chunk_when_asked_for():
    async def body(cm, dos):
        dos.fs["C:\\A.BIN"] = bytearray(DATA)
        data, _, _ = await cm.read_file("C:\\A.BIN", transfer="chunk")
        n = await cm.write_file("C:\\B.BIN", DATA, transfer="chunk")
        return data, n, bytes(dos.fs["C:\\B.BIN"]), dos.seen
    data, n, b, seen = run(body)
    assert data == DATA and n == len(DATA) and b == DATA
    assert not [s for s in seen if s[0] == "stream"]
    assert not [s for s in seen if s[0] == "write" and s[1] & protocol.WF_STREAM]


def test_an_older_comrade_gets_chunks():
    async def body(cm, dos):
        dos.fs["C:\\A.BIN"] = bytearray(DATA)
        data, _, _ = await cm.read_file("C:\\A.BIN")
        n = await cm.write_file("C:\\B.BIN", DATA)
        with pytest.raises(DosError):
            await cm.read_file("C:\\A.BIN", transfer="stream")
        return data, n, bytes(dos.fs["C:\\B.BIN"]), dos.seen, cm.last_transfer["transfer"]
    data, n, b, seen, how = run(body, streams=False)
    assert data == DATA and b == DATA and how == "chunk"
    assert not [s for s in seen if s[0] == "stream"]     # not even tried


def test_missing_file_is_the_machines_status():
    async def body(cm, dos):
        with pytest.raises(DosError) as e:
            await cm.read_file("C:\\NONE.BIN", transfer="stream")
        return e.value.code
    assert run(body) == Status.NOT_FOUND


def test_a_lost_piece_is_noticed_and_auto_goes_on_in_chunks():
    async def body(cm, dos):
        dos.fs["C:\\A.BIN"] = bytearray(DATA)
        dos.lose_piece = 3
        data, _, _ = await cm.read_file("C:\\A.BIN")
        lt = dict(cm.last_transfer)
        with pytest.raises(protocol.ProtocolError):
            await cm.read_file("C:\\A.BIN", transfer="stream")
        return data, lt, dos.stops, dos.seen
    data, lt, stops, seen = run(body)
    assert data == DATA                                   # not a byte wrong or missing
    assert lt["transfer"] == "chunk" and "broke off" in lt["note"]
    assert stops == 2                                     # the machine was told to stop, both times
    assert ("read", 0) in seen


def test_a_stream_that_goes_quiet_times_out_and_is_stopped():
    async def body(cm, dos):
        dos.fs["C:\\A.BIN"] = bytearray(DATA)
        dos.stall_after = 2
        with pytest.raises(TimeoutError):
            await cm.read_file("C:\\A.BIN", transfer="stream", timeout=1.5)
        return dos.stops
    assert run(body) == 1


def test_read_stopped_by_whoever_waits():
    async def body(cm, dos):
        dos.fs["C:\\A.BIN"] = bytearray(DATA)
        dos.pace = 0.05
        got = bytearray()
        task = asyncio.ensure_future(cm._stream_read("C:\\A.BIN", 0, None, got.extend, 5))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.1)
        dos.pace = 0
        data, _, _ = await cm.read_file("C:\\A.BIN")      # and a new transfer at once
        return len(got), dos.stops, data, cm._streams
    n, stops, data, streams = run(body)
    assert 0 < n < len(DATA) and stops == 1 and data == DATA and not streams


def test_other_requests_are_answered_during_a_stream():
    async def body(cm, dos):
        dos.fs["C:\\A.BIN"] = bytearray(DATA)
        dos.pace = 0.02
        got = bytearray()
        task = asyncio.ensure_future(cm._stream_read("C:\\A.BIN", 0, None, got.extend, 5))
        await asyncio.sleep(0.05)
        h = await cm.probe(1)
        mid = len(got)
        await task
        return h, mid, bytes(got)
    h, mid, got = run(body)
    assert h["machine"].startswith("COMRADE/") and 0 < mid < len(DATA) and got == DATA


def test_the_health_ping_keeps_off_a_stream():
    async def body(cm, dos):
        dos.fs["C:\\A.BIN"] = bytearray(DATA)
        dos.pace = 0.1
        cm.health_idle, cm.health_wait, cm.health_retry = 0.05, 0.3, 0.2
        before = cm.health_pings
        data, _, _ = await cm.read_file("C:\\A.BIN", transfer="stream")
        return data, cm.health_pings - before, cm.health()["state"]
    data, pings, state = run(body)
    assert data == DATA and pings == 0 and state == "ok"


def test_read_to_a_file_takes_the_streams_crc(tmp_path=None):
    import tempfile
    d = tempfile.mkdtemp()

    async def body(cm, dos):
        dos.fs["C:\\A.BIN"] = bytearray(DATA)
        meta = await cm.read_file_to("C:\\A.BIN", os.path.join(d, "a.bin"))
        hashes = [s for s in dos.seen if s[0] == "stream"]
        dos.bad_crc = True
        with pytest.raises(IOError):
            await cm.read_file_to("C:\\A.BIN", os.path.join(d, "b.bin"), attempts=2)
        return meta, hashes
    meta, hashes = run(body)
    assert meta["verified"] is True and meta["transfer"] == "stream" and meta["bytes"] == len(DATA)
    assert open(os.path.join(d, "a.bin"), "rb").read() == DATA
    assert hashes == [("stream", 0)]


def test_write_as_a_stream():
    async def body(cm, dos):
        n = await cm.write_file("C:\\B.BIN", DATA)
        return n, bytes(dos.fs["C:\\B.BIN"]), dos.seen, dos.closed, cm.last_transfer["transfer"]
    n, b, seen, closed, how = run(body)
    assert n == len(DATA) and b == DATA and how == "stream"
    assert seen[0] == ("stream", 1) and seen[-1] == ("stream", 2)      # begun, and closed at the end
    pieces = [s for s in seen if s[0] == "write"]
    assert len(pieces) == 11 and all(s[1] & protocol.WF_STREAM and s[1] & protocol.WF_KEEP for s in pieces)
    assert pieces[0][1] & protocol.WF_TRUNC and not any(s[1] & protocol.WF_TRUNC for s in pieces[1:])
    assert closed == [len(DATA)]


def test_written_pieces_keep_within_the_window():
    async def body(cm, dos):
        dos.hold = 0.01
        await cm.write_file("C:\\B.BIN", DATA, transfer="stream")
        return dos.most_unanswered, bytes(dos.fs["C:\\B.BIN"])
    most, b = run(body, window=2)
    assert most == 2 and b == DATA                       # two on their way, never three
    most, b = run(body, window=1)
    assert most == 1 and b == DATA


def test_an_empty_file_and_an_append():
    async def body(cm, dos):
        dos.fs["C:\\B.BIN"] = bytearray(b"old")
        await cm.write_file("C:\\B.BIN", b"", transfer="stream")
        empty = bytes(dos.fs["C:\\B.BIN"])
        dos.hold = 0.005
        await cm.write_file("C:\\B.BIN", DATA[:3000], transfer="stream")
        await cm.write_file("C:\\B.BIN", DATA[3000:9000], mode="append", transfer="stream")
        return empty, bytes(dos.fs["C:\\B.BIN"]), dos.most_unanswered
    empty, b, most = run(body)
    assert empty == b"" and b == DATA[:9000]
    assert most <= 2


def test_a_full_disk_is_said_and_nothing_more_is_written():
    async def body(cm, dos):
        dos.disk = 2500
        with pytest.raises(DosError) as e:
            await cm.write_file("C:\\B.BIN", DATA, transfer="stream")
        return e.value.code, str(e.value), bytes(dos.fs["C:\\B.BIN"]), dos.closed
    code, msg, b, closed = run(body)
    assert code == Status.SHORT and "2500 of" in msg and "full" in msg
    assert b == DATA[:2500] and closed == [2500]         # a clean prefix, and the file was closed


def test_write_stopped_half_way_leaves_a_prefix():
    async def body(cm, dos):
        dos.hold = 0.03
        task = asyncio.ensure_future(cm._stream_write("C:\\B.BIN", DATA, False, 5))
        await asyncio.sleep(0.12)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.1)
        part = bytes(dos.fs["C:\\B.BIN"])
        dos.hold = 0
        n = await cm.write_file("C:\\B.BIN", DATA)        # and a new transfer at once
        return part, dos.stops, n, bytes(dos.fs["C:\\B.BIN"]), cm._pending
    part, stops, n, b, pending = run(body)
    assert 0 < len(part) < len(DATA) and DATA.startswith(part)
    assert stops == 1 and n == len(DATA) and b == DATA and not pending


def test_write_from_a_file_is_checked_on_the_disk():
    import tempfile
    src = os.path.join(tempfile.mkdtemp(), "src.bin")
    open(src, "wb").write(DATA)

    async def body(cm, dos):
        meta = await cm.write_file_from("C:\\B.BIN", src)
        return meta, bytes(dos.fs["C:\\B.BIN"])
    meta, b = run(body)
    assert meta["verified"] is True and meta["transfer"] == "stream" and b == DATA


def test_transfer_must_be_one_of_three():
    async def body(cm, dos):
        with pytest.raises(ValueError):
            await cm.read_file("C:\\A.BIN", transfer="fast")
        return True
    assert run(body)


def test_packing():
    p = protocol.pack_stream_read("C:\\A.BIN", 5, None, 0, protocol.SF_CRC)
    assert p == bytes([0, 1, 0, 0, 8, 0]) + b"C:\\A.BIN" + struct.pack("<II", 5, 0xFFFFFFFF)
    assert protocol.pack_stream_write(1) == b"\x01\x01"
    assert protocol.pack_stream_write_end() == b"\x02" and protocol.pack_stream_stop() == b"\x03"
    assert protocol.unpack_stream_end(struct.pack("<BIIB", 0, 10, 0xDEADBEEF, 1)) == {
        "status": 0, "bytes": 10, "crc32": 0xDEADBEEF}
    assert protocol.unpack_stream_end(struct.pack("<BIIB", 6, 10, 0, 0))["crc32"] is None
    assert protocol.crc16(b"123456789") == 0x29B1        # the frame CRC, whoever computes it
