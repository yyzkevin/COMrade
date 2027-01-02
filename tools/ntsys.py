#!/usr/bin/env python3
"""
ntsys.py - finish and check COMRADNT.SYS after the link (build-nt.sh).

wlink makes a Windows NT kernel driver as a DLL of the "native" subsystem.  Windows wants three more things
of a driver, which this sets or checks:

  - the "this is a DLL" mark off (a .sys built by Microsoft's linker doesn't carry it),
  - a true checksum in the header: the kernel refuses a driver whose checksum is wrong,
  - relocations present (a driver is loaded wherever the kernel has room), the native subsystem, 32-bit x86,
    and no import from anything but the kernel and the HAL (a driver that imports from a Win32 DLL doesn't load).

    ntsys.py COMRADNT.SYS            fix and check, in place
    ntsys.py --check COMRADNT.SYS    check only
"""

from __future__ import annotations

import struct
import sys

ALLOWED = {"ntoskrnl.exe", "hal.dll"}
IMAGE_FILE_DLL = 0x2000


class Bad(Exception):
    pass


def pe_offset(d: bytes) -> int:
    if d[:2] != b"MZ":
        raise Bad("not an executable (no MZ)")
    pe = struct.unpack_from("<I", d, 0x3C)[0]
    if d[pe:pe + 4] != b"PE\0\0":
        raise Bad("not a PE image")
    return pe


def checksum(d: bytes, field: int) -> int:
    """The PE checksum: the 16-bit one's-complement sum of the file with the checksum field as zero, plus its length."""
    b = bytearray(d)
    b[field:field + 4] = b"\0\0\0\0"
    if len(b) & 1:
        b.append(0)
    total = 0
    for (w,) in struct.iter_unpack("<H", bytes(b)):
        total += w
        total = (total & 0xFFFF) + (total >> 16)
    total = (total & 0xFFFF) + (total >> 16)
    return (total + len(d)) & 0xFFFFFFFF


def sections(d: bytes, pe: int) -> list:
    n = struct.unpack_from("<H", d, pe + 6)[0]
    opt = struct.unpack_from("<H", d, pe + 20)[0]
    out = []
    for i in range(n):
        o = pe + 24 + opt + i * 40
        vsize, va, rsize, raw = struct.unpack_from("<IIII", d, o + 8)
        out.append((d[o:o + 8].rstrip(b"\0").decode("ascii", "replace"), va, max(vsize, rsize), raw))
    return out


def rva(d: bytes, pe: int, addr: int) -> int:
    for _name, va, size, raw in sections(d, pe):
        if va <= addr < va + size:
            return raw + addr - va
    raise Bad(f"address {addr:#x} is in no section")


def imports(d: bytes, pe: int) -> dict:
    imp = struct.unpack_from("<I", d, pe + 24 + 96 + 8)[0]
    out: dict = {}
    if not imp:
        return out
    o = rva(d, pe, imp)
    while True:
        thunks, _t, _f, name, first = struct.unpack_from("<IIIII", d, o)
        if not name:
            break
        n = rva(d, pe, name)
        dll = d[n:d.index(b"\0", n)].decode("ascii")
        names = []
        t = rva(d, pe, thunks or first)
        while True:
            v = struct.unpack_from("<I", d, t)[0]
            if not v:
                break
            if v & 0x80000000:
                names.append(f"#{v & 0xFFFF}")
            else:
                s = rva(d, pe, v) + 2
                names.append(d[s:d.index(b"\0", s)].decode("ascii"))
            t += 4
        out[dll] = names
        o += 20
    return out


def check(d: bytes) -> list:
    """What is wrong with this driver image; [] when nothing is."""
    pe = pe_offset(d)
    wrong = []
    machine, _n, _t, _s, _c, optsize, chars = struct.unpack_from("<HHIIIHH", d, pe + 4)
    if machine != 0x14C:
        wrong.append(f"machine {machine:#x}, not 32-bit x86")
    if struct.unpack_from("<H", d, pe + 24)[0] != 0x10B:
        wrong.append("not a 32-bit (PE32) image")
    if chars & IMAGE_FILE_DLL:
        wrong.append("marked as a DLL")
    if struct.unpack_from("<H", d, pe + 24 + 68)[0] != 1:
        wrong.append("subsystem is not native")
    if not struct.unpack_from("<I", d, pe + 24 + 96 + 5 * 8 + 4)[0]:
        wrong.append("no relocations")
    if not struct.unpack_from("<I", d, pe + 24 + 16)[0]:
        wrong.append("no entry point")
    have = struct.unpack_from("<I", d, pe + 24 + 64)[0]
    if have != checksum(d, pe + 24 + 64):
        wrong.append(f"checksum {have:#x}, should be {checksum(d, pe + 24 + 64):#x}")
    for dll, names in imports(d, pe).items():
        if dll.lower() not in ALLOWED:
            wrong.append(f"imports from {dll} ({', '.join(names[:4])}): a driver may call the kernel and the HAL only")
    return wrong


def fix(d: bytes) -> bytes:
    pe = pe_offset(d)
    b = bytearray(d)
    chars = struct.unpack_from("<H", b, pe + 22)[0]
    struct.pack_into("<H", b, pe + 22, chars & ~IMAGE_FILE_DLL)
    struct.pack_into("<I", b, pe + 24 + 64, checksum(bytes(b), pe + 24 + 64))
    return bytes(b)


def main(argv: list) -> int:
    only = "--check" in argv
    paths = [a for a in argv if not a.startswith("--")]
    if len(paths) != 1:
        print(__doc__)
        return 2
    with open(paths[0], "rb") as f:
        d = f.read()
    try:
        if not only:
            d = fix(d)
        wrong = check(d)
    except (Bad, struct.error, ValueError) as exc:
        print(f"  ntsys: {paths[0]}: {exc}")
        return 1
    if wrong:
        for w in wrong:
            print(f"  ntsys: {paths[0]}: {w}")
        return 1
    if not only:
        with open(paths[0], "wb") as f:
            f.write(d)
    pe = pe_offset(d)
    imps = imports(d, pe)
    print(f"  ntsys: {paths[0]}: a native driver, {len(d)} bytes, checksum {struct.unpack_from('<I', d, pe + 24 + 64)[0]:#x}, "
          + ", ".join(f"{len(v)} from {k}" for k, v in imps.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
