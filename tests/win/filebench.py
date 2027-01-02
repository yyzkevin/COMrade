#!/usr/bin/env python3
"""
filebench.py - time COMRADE's file transfers, the same way every time.

    python3 tests/win/filebench.py WHERE [pace=BAUD] [sizes=100,1024] [dir=C:\\] [chunk=N] [quick]
                                         [transfer=chunk,stream] [runs=N] [delay=MS] [nospeed] [nodrop]

WHERE is a serial socket path or HOST:PORT, as for probe.py.  For each size
(in KB) a file of random bytes is written, its CRC-32 asked of the machine,
read back and compared; the times give KB/s.  pace=115200 puts a relay in
front of the link that lets bytes through no faster than that line speed
(an emulator's serial port that is not slowed by itself, such as QEMU's).
Then the checks that touch files (unless "quick"): an empty file, files of
one chunk and one chunk + 1, append, a read in the middle, a read-only file,
a missing one, attributes, the hash, and the directory list.

transfer= names the ways to move the bytes (default: chunk, and stream when the
machine offers it): each size is timed with each, runs= times (the median and
the range are printed), and the checks are run once with each - with "stream"
every read and write goes as a stream, however small - followed by the checks
only streams have (stopping one half way, other requests during one, a link
that drops - "nodrop" leaves that one out: Trumpet Winsock does not survive a link dropped in the middle
of a transfer, stream or chunks, this build or the one before).  delay=MS holds every byte back that long each way, as a link
across the internet does (a relay in front, as pace=).
"""

import asyncio
import os
import sys
import tempfile
import time
import zlib

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from comrade import protocol                            # noqa: E402
from comrade.connection import ConnectionManager, DosError   # noqa: E402


async def paced(where, baud):
    """A unix socket that relays to `where`, at `baud` (10 bits a byte) each way."""
    rate = baud / 10.0
    path = os.path.join(tempfile.mkdtemp(), "paced.sock")

    async def pump(r, w):
        t = time.monotonic()
        try:
            while True:
                d = await r.read(64)
                if not d:
                    break
                w.write(d)
                await w.drain()
                t = max(t, time.monotonic() - 0.02) + len(d) / rate
                dt = t - time.monotonic()
                if dt > 0:
                    await asyncio.sleep(dt)
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            w.close()

    async def on(r, w):
        r2, w2 = await asyncio.open_unix_connection(where)
        await asyncio.gather(pump(r, w2), pump(r2, w))

    await asyncio.start_unix_server(on, path)
    return path


async def delayed(where, ms):
    """A unix socket that relays to `where`, every byte `ms` late each way."""
    path = os.path.join(tempfile.mkdtemp(), "delayed.sock")
    loop = asyncio.get_event_loop()

    async def pump(r, w):
        try:
            while True:
                d = await r.read(65536)
                if not d:
                    break
                loop.call_later(ms / 1000.0, w.write, d)
        except (ConnectionError, asyncio.CancelledError):
            pass

    async def on(r, w):
        if "/" in where:
            r2, w2 = await asyncio.open_unix_connection(where)
        else:
            host, _, port = where.rpartition(":")
            r2, w2 = await asyncio.open_connection(host, int(port))
        await asyncio.gather(pump(r, w2), pump(r2, w))

    await asyncio.start_unix_server(on, path)
    return path


async def main(argv):
    where = argv[0]
    opt = dict(a.split("=", 1) for a in argv[1:] if "=" in a)
    quick = "quick" in argv
    sizes = [int(s) for s in opt.get("sizes", "100,1024").split(",") if s]
    d = opt.get("dir", "C:\\")
    if "pace" in opt:
        where = await paced(where, int(opt["pace"]))
    if "delay" in opt:
        where = await delayed(where, float(opt["delay"]))
    runs = int(opt.get("runs", "1"))

    async def open_stream():
        if "/" in where:
            return await asyncio.open_unix_connection(where)
        host, _, port = where.rpartition(":")
        return await asyncio.open_connection(host, int(port))

    cm = ConnectionManager(op_timeout=20.0)
    await cm.start(open_stream)
    bad = 0
    try:
        h = await cm.probe(10)
        w = h.get("windows") or {}
        vmm = int(float(w["version"])) << 8 if w.get("version") else 0
        if "chunk" in opt:
            cm.chunk_max = int(opt["chunk"])
            for k in ("read_max", "write_max"):
                if hasattr(cm, k):
                    setattr(cm, k, int(opt["chunk"]))
        print("machine", h.get("machine"), "windows", w,
              "chunk", cm.chunk_max, "read", getattr(cm, "read_max", None), "write", getattr(cm, "write_max", None))
        ways = [t for t in opt.get("transfer", "chunk,stream").split(",") if t]
        if not (cm.stream_read and cm.stream_write):
            ways = [t for t in ways if t != "stream"] or ["chunk"]
        print("streams", "read" if cm.stream_read else "-", "write" if cm.stream_write else "-",
              "piece", cm.stream_frame, "window", cm.stream_window, "| ways:", ",".join(ways))

        def med(v):
            v = sorted(v)
            f = "%.1f" if v[-1] < 100 else "%.0f"
            return ("%7.1f (" + f + "-" + f + ")") % (v[len(v) // 2], v[0], v[-1]) if len(v) > 1 else "%7.1f" % v[0]

        for kb in ([] if "nospeed" in argv else sizes):
            data = os.urandom(kb * 1024)
            crc = zlib.crc32(data)
            name = d + "%s%d.BIN" % (opt.get("name", "FB"), kb)
            for way in ways:
                ws, rs, ok = [], [], True
                for _ in range(runs):
                    t = time.monotonic()
                    await cm.write_file(name, data, transfer=way)
                    tw = time.monotonic() - t
                    ok = ok and cm.last_transfer["transfer"] == way
                    hh = await cm.file_hash(name)
                    t = time.monotonic()
                    got, total, eof = await cm.read_file(name, transfer=way)
                    tr = time.monotonic() - t
                    ok = ok and cm.last_transfer["transfer"] == way
                    ok = ok and hh["crc32"] == crc and hh["length"] == len(data) and got == data
                    ws.append(kb / tw)
                    rs.append(kb / tr)
                bad += not ok
                print("%5d KB %-6s write %s KB/s  read %s KB/s  %s" % (
                    kb, way, med(ws), med(rs), "crc ok" if ok else "CRC BAD"), flush=True)
            await cm.write_file(name, b"")             # leave no megabyte behind

        for way in ([] if quick else ways):
            cm.transfer_default = way                  # every read and write below goes this way
            print("checks, transfer=%s" % way)
            def check(what, cond):
                nonlocal bad
                bad += not cond
                print("  %-34s %s" % (what, "ok" if cond else "FAILED"), flush=True)

            ck = getattr(cm, "write_max", None) or cm.chunk_max
            rk = getattr(cm, "read_max", None) or cm.chunk_max
            n = d + opt.get("name", "FB") + "T.BIN"
            await cm.write_file(n, b"")
            g, tot, _ = await cm.read_file(n)
            hh = await cm.file_hash(n)
            check("empty file", g == b"" and tot == 0 and hh["length"] == 0)
            for size in sorted({ck, ck + 1, rk, rk + 1, 2 * rk}):
                data = os.urandom(size)
                await cm.write_file(n, data)
                g, tot, _ = await cm.read_file(n)
                check("file of %d bytes" % size, g == data and tot == size)
            await cm.write_file(n, b"tail-1", mode="append")
            await cm.write_file(n, b"tail-2", mode="append")
            g2, tot, _ = await cm.read_file(n)
            check("append twice", g2 == data + b"tail-1tail-2")
            g3, _, _ = await cm.read_file(n, offset=rk - 3, length=10)
            check("read in the middle", g3 == g2[rk - 3:rk + 7])
            g3, _, _ = await cm.read_file(n, offset=5, length=3)
            g4, _, _ = await cm.read_file(n, offset=5, length=3)
            check("same piece twice", g3 == g4 == g2[5:8])
            await cm.write_file(n, b"short")           # overwrite makes it shorter
            g, tot, _ = await cm.read_file(n)
            check("overwrite shortens", g == b"short" and tot == 5)
            # a write then a read of the same file, at once: the read sees the write
            await cm.write_file(n, b"abcdefgh")
            g, _, _ = await cm.read_file(n)
            await cm.write_file(n, b"XY", mode="append")
            g5, _, _ = await cm.read_file(n)
            check("read after write", g == b"abcdefgh" and g5 == b"abcdefghXY")
            _op, p = await cm.request(protocol.Op.FILE_ATTR, protocol.pack_file_attr(n, True, 1))
            a = protocol.unpack_file_attr_ok(p)
            try:
                await cm.write_file(n, b"no")
                ro = False
            except DosError as e:
                ro = True
            g, _, _ = await cm.read_file(n)
            check("read-only file refuses a write", ro and g == b"abcdefghXY" and (a["attr"] & 1))
            _op, p = await cm.request(protocol.Op.FILE_ATTR, protocol.pack_file_attr(n, True, 0))
            await cm.write_file(n, b"again")
            g, _, _ = await cm.read_file(n)
            check("writable again", g == b"again")
            try:
                await cm.read_file(d + "NOSUCH.FIL")
                miss = False
            except DosError as e:
                miss = e.code == protocol.Status.NOT_FOUND
            check("missing file", miss)
            try:
                await cm.write_file("Q:\\NODRIVE\\X.BIN", b"x")
                nd = False
            except DosError:
                nd = True
            check("write to a drive that is not there", nd)
            hh = await cm.file_hash(n)
            check("hash", hh["crc32"] == zlib.crc32(b"again") and hh["length"] == 5)
            # transfers that stop half way: the machine holds the file open, and must let go of it
            # for whatever comes next (at once, and after its two seconds)
            big = os.urandom(3 * rk + 100)
            m = d + opt.get("name", "FB") + "U.BIN"
            await cm.write_file(m, big)
            keepr = protocol.pack_file_read(m, 0, rk, protocol.RF_KEEP)
            await cm.request(protocol.Op.FILE_READ, keepr)
            hh = await cm.file_hash(m)
            check("half a read, then its hash", hh["crc32"] == zlib.crc32(big))
            await cm.request(protocol.Op.FILE_READ, keepr)
            await cm.write_file(m, big[:50])
            g, tot, _ = await cm.read_file(m)
            check("half a read, then written over", g == big[:50] and tot == 50)
            await cm.request(protocol.Op.FILE_WRITE, protocol.pack_file_write(
                m, protocol.WF_TRUNC | protocol.WF_KEEP, 0, big[:ck]))
            hh = await cm.file_hash(m)
            check("half a write, then its hash", hh["length"] == ck and hh["crc32"] == zlib.crc32(big[:ck]))
            await cm.request(protocol.Op.FILE_WRITE, protocol.pack_file_write(
                m, protocol.WF_TRUNC | protocol.WF_KEEP, 0, big[:ck]))
            g, tot, _ = await cm.read_file(m)
            check("half a write, then read", g == big[:ck])
            await cm.request(protocol.Op.FILE_WRITE, protocol.pack_file_write(m, protocol.WF_KEEP, ck, big[ck:2 * ck]))
            await asyncio.sleep(3.5)
            g, tot, _ = await cm.read_file(n)
            g2, tot, _ = await cm.read_file(m)
            check("half a write, left for 3 s", g == b"again" and g2 == big[:2 * ck])
            await cm.request(protocol.Op.FILE_READ, keepr)
            await cm.request(protocol.Op.FILE_READ, protocol.pack_file_read(m, rk, rk, protocol.RF_KEEP))
            g, _, _ = await cm.read_file(m, offset=7, length=20)          # not where the last one ended
            check("a read from elsewhere", g == big[7:27])
            await cm.probe(10)
            if vmm >= 0x400:
                ln = d + "Fast Files long name.text"
                await cm.write_file(ln, b"long" * 700)
                g, _, _ = await cm.read_file(ln)
                check("long file name", g == b"long" * 700)
            if hasattr(cm, "list_dir"):
                ents = await cm.list_dir(d + "*.*")
                names = [e["name"].upper() for e in ents]
                check("directory list", "FBT.BIN" in names and (vmm < 0x400
                      or "FAST FILES LONG NAME.TEXT" in names))

            if way != "stream":
                continue
            # --- what only streams have
            rk = cm.stream_frame or rk
            big = os.urandom(40 * rk + 123)
            m = d + opt.get("name", "FB") + "S.BIN"
            await cm.write_file(m, big)
            check("stream used", cm.last_transfer["transfer"] == "stream")
            # its own CRC, and a read of a part
            tmp = os.path.join(tempfile.mkdtemp(), "s.bin")
            meta = await cm.read_file_to(m, tmp)
            check("read to a file, the stream's CRC", meta["verified"] is True and meta["transfer"] == "stream"
                  and open(tmp, "rb").read() == big)
            g, _, _ = await cm.read_file(m, offset=rk + 5, length=5 * rk + 7)
            check("a part of the file as a stream", g == big[rk + 5:6 * rk + 12])
            # other requests while a stream runs
            got = bytearray()
            task = asyncio.ensure_future(cm._stream_read(m, 0, None, got.extend, 20))
            pings = 0
            for _ in range(5):
                await asyncio.sleep(0)
                if task.done():
                    break
                try:
                    await cm.request(protocol.Op.PING, b"", 10)
                    pings += 1
                except TimeoutError:
                    pass
            await task
            check("requests answered during a stream", bytes(got) == big and pings >= 1)
            # stopped half way: the read
            got = bytearray()
            task = asyncio.ensure_future(cm._stream_read(m, 0, None, got.extend, 20))
            while len(got) < 3 * rk and not task.done():
                await asyncio.sleep(0.001)
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            g, _, _ = await cm.read_file(m)
            check("read stopped half way, then read", 0 < len(got) < len(big) and g == big)
            # ... and the write
            cm._stream_put = 0
            task = asyncio.ensure_future(cm._stream_write(m, big, False, 20))
            while cm._stream_put < 3 * rk and not task.done():
                await asyncio.sleep(0.001)
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            hh = await cm.file_hash(m)
            okp = 0 < hh["length"] < len(big) and hh["crc32"] == zlib.crc32(big[:hh["length"]])
            check("write stopped half way: a prefix", okp)
            if not okp:
                print("    (the file has %d of %d bytes, %d were answered; its CRC %s a prefix's)" % (
                    hh["length"], len(big), cm._stream_put,
                    "is" if hh["crc32"] == zlib.crc32(big[:hh["length"]]) else "is not"))
            await cm.write_file(m, big[:7 * rk])
            g, tot, _ = await cm.read_file(m)
            check("... then written and read at once", g == big[:7 * rk] and tot == 7 * rk)
            end = await cm.stream_stop()
            check("stop with nothing running", end["status"] == protocol.Status.CANCELLED)
            # a piece that belongs to no stream is refused, and writes nothing
            _op, p = await cm.request(protocol.Op.FILE_WRITE, protocol.pack_file_write(
                m, protocol.WF_STREAM | protocol.WF_TRUNC, 0, b"stray"))
            g, tot, _ = await cm.read_file(m)
            check("a stray piece is refused", protocol.unpack_file_wrok(p)["status"] == protocol.Status.CANCELLED
                  and tot == 7 * rk)
            # chunks still work beside it
            await cm.write_file(m, big[:3 * rk], transfer="chunk")
            g, _, _ = await cm.read_file(m, transfer="chunk")
            check("chunks after streams", g == big[:3 * rk] and cm.last_transfer["transfer"] == "chunk")
            # the link drops in the middle of a stream (network links: the machine takes the next connection)
            if "/" not in argv[0] and "pace" not in opt and "nodrop" not in argv:
                await cm.write_file(m, big)
                got = bytearray()
                task = asyncio.ensure_future(cm._stream_read(m, 0, None, got.extend, 20))
                while len(got) < 2 * rk and not task.done():
                    await asyncio.sleep(0.001)
                cm._drop_link()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
                for _ in range(40):
                    await asyncio.sleep(0.5)
                    if cm.connected.is_set():
                        break
                    try:
                        await cm.probe(3)
                    except Exception:  # noqa: BLE001
                        pass
                await cm.write_file(m, big[:5 * rk])       # the file is not held open by the dead stream
                g, tot, _ = await cm.read_file(m)
                check("link dropped in a read stream", g == big[:5 * rk])
                cm._stream_put = 0
                task = asyncio.ensure_future(cm._stream_write(m, big, False, 20))
                while cm._stream_put < 3 * rk and not task.done():
                    await asyncio.sleep(0.001)
                cm._drop_link()
                try:
                    await task
                    part = False
                except (asyncio.CancelledError, Exception):
                    part = True
                for _ in range(40):
                    await asyncio.sleep(0.5)
                    if cm.connected.is_set():
                        break
                    try:
                        await cm.probe(3)
                    except Exception:  # noqa: BLE001
                        pass
                await asyncio.sleep(2.5)
                hh = await cm.file_hash(m)
                check("link dropped in a write stream", part and 0 < hh["length"] < len(big)
                      and hh["crc32"] == zlib.crc32(big[:hh["length"]]))
                await cm.write_file(m, b"after")
                g, _, _ = await cm.read_file(m)
                check("... and files work after", g == b"after")
    finally:
        await cm.stop()
    print("FAILED: %d" % bad if bad else "all ok")
    return 1 if bad else 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    sys.exit(asyncio.run(main(sys.argv[1:])))
