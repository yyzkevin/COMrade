#!/usr/bin/env python3
"""
filebench.py - time COMRADE's file transfers, the same way every time.

    python3 tests/win/filebench.py WHERE [pace=BAUD] [sizes=100,1024] [dir=C:\\] [chunk=N] [quick]

WHERE is a serial socket path or HOST:PORT, as for probe.py.  For each size
(in KB) a file of random bytes is written, its CRC-32 asked of the machine,
read back and compared; the times give KB/s.  pace=115200 puts a relay in
front of the link that lets bytes through no faster than that line speed
(an emulator's serial port that is not slowed by itself, such as QEMU's).
Then the checks that touch files (unless "quick"): an empty file, files of
one chunk and one chunk + 1, append, a read in the middle, a read-only file,
a missing one, attributes, the hash, and the directory list.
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


async def main(argv):
    where = argv[0]
    opt = dict(a.split("=", 1) for a in argv[1:] if "=" in a)
    quick = "quick" in argv
    sizes = [int(s) for s in opt.get("sizes", "100,1024").split(",") if s]
    d = opt.get("dir", "C:\\")
    if "pace" in opt:
        where = await paced(where, int(opt["pace"]))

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
        for kb in sizes:
            data = os.urandom(kb * 1024)
            crc = zlib.crc32(data)
            name = d + "%s%d.BIN" % (opt.get("name", "FB"), kb)
            t = time.monotonic()
            await cm.write_file(name, data)
            tw = time.monotonic() - t
            hh = await cm.file_hash(name)
            t = time.monotonic()
            got, total, eof = await cm.read_file(name)
            tr = time.monotonic() - t
            ok = hh["crc32"] == crc and hh["length"] == len(data) and got == data
            bad += not ok
            print("%5d KB  write %7.1f KB/s  read %7.1f KB/s  %s" % (kb, kb / tw, kb / tr, "crc ok" if ok else "CRC BAD"))
            await cm.write_file(name, b"")             # leave no megabyte behind

        if not quick:
            def check(what, cond):
                nonlocal bad
                bad += not cond
                print("  %-34s %s" % (what, "ok" if cond else "FAILED"))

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
    finally:
        await cm.stop()
    print("FAILED: %d" % bad if bad else "all ok")
    return 1 if bad else 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    sys.exit(asyncio.run(main(sys.argv[1:])))
