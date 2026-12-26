#!/usr/bin/env python3
"""
exejoin.py - check the file build.sh makes: the DOS program with COMRADE's Windows device after it.

    python3 tools/exejoin.py build/COMRADE.EXE dist/COMRADE.EXE

The linker puts the DOS program (its "stub") in front of the device and rewrites its header to do so.
This makes sure that DOS still loads exactly the same program from the joined file, and that Windows
finds a device in it: an LE image for Windows/386 that exports its descriptor (DDB) as entry 1.
Exits 1, saying why, if not.
"""

import struct
import sys


def mz(d: bytes) -> dict:
    if d[:2] != b"MZ" or len(d) < 0x40:
        raise ValueError("not a DOS program")
    f = struct.unpack_from("<13H", d, 2)
    h = dict(zip("cblp cp crlc cparhdr minalloc maxalloc ss sp csum ip cs lfarlc ovno".split(), f))
    end = h["cp"] * 512 - ((512 - h["cblp"]) if h["cblp"] else 0)
    h["image"] = d[h["cparhdr"] * 16:end]
    h["relocs"] = [struct.unpack_from("<HH", d, h["lfarlc"] + 4 * i) for i in range(h["crlc"])]
    h["end"] = end
    return h


def check(dos: bytes, joined: bytes) -> str:
    a, b = mz(dos), mz(joined)
    for k in ("minalloc", "maxalloc", "ss", "sp", "ip", "cs", "relocs", "image"):
        if a[k] != b[k]:
            raise ValueError(f"the DOS program in the joined file differs ({k})")
    if b["lfarlc"] < 0x40:
        raise ValueError("no room in the header for the pointer to the device")
    le = struct.unpack_from("<I", joined, 0x3C)[0]
    if le < b["end"] or joined[le:le + 4] != b"LE\0\0":
        raise ValueError("no LE image after the DOS program")
    cpu, os_ = struct.unpack_from("<HH", joined, le + 8)
    if os_ != 4:
        raise ValueError(f"the LE image is not for Windows/386 (os type {os_})")
    ddk = struct.unpack_from("<H", joined, le + 0xC2)[0]
    objs = struct.unpack_from("<I", joined, le + 0x44)[0]
    ent = le + struct.unpack_from("<I", joined, le + 0x5C)[0]
    count, kind, obj, flags, off = struct.unpack_from("<BBHBI", joined, ent)
    if count < 1 or kind != 3 or not flags & 1:
        raise ValueError("the device does not export its descriptor as entry 1")
    pages = struct.unpack_from("<I", joined, le + 0x80)[0]
    ddb = joined[pages + off:pages + off + 0x38]            # object 1, page 1: where a small device's DDB is
    name = ddb[0x0C:0x14].decode("ascii", "replace")
    if obj != 1 or struct.unpack_from("<H", ddb, 4)[0] != 0x030A:
        raise ValueError("the descriptor (DDB) is not where entry 1 points")
    return (f"DOS program {len(dos)} bytes, unchanged; device '{name.strip()}' at {le:#x}, "
            f"{len(joined) - le} bytes, {objs} object(s), DDK {ddk >> 8}.{ddk & 255}")


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    try:
        with open(sys.argv[1], "rb") as f1, open(sys.argv[2], "rb") as f2:
            print("  " + check(f1.read(), f2.read()))
    except (OSError, ValueError, struct.error) as exc:
        print(f"exejoin: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
