#!/usr/bin/env python3
"""
ntimports.py - does a Windows have everything COMRADNT.SYS asks of it?

A driver that imports a name the kernel or the HAL doesn't export is not loaded; a boot driver that
isn't loaded can keep Windows from starting. So before a build goes onto a kind of Windows it hasn't
been on, its imports are checked against that Windows' own ntoskrnl.exe and hal.dll (copied off the
machine: %SystemRoot%\\system32). COMRADNT /install makes the same check on the machine itself.

    ntimports.py COMRADNT.SYS DIR [DIR...]      each DIR holds an ntoskrnl.exe and a hal.dll
"""

from __future__ import annotations

import pathlib
import struct
import sys


def _sections(d: bytes):
    pe = struct.unpack_from("<I", d, 0x3C)[0]
    n = struct.unpack_from("<H", d, pe + 6)[0]
    opt = pe + 24
    first = opt + struct.unpack_from("<H", d, pe + 20)[0]
    secs = [struct.unpack_from("<IIII", d, first + i * 40 + 8) for i in range(n)]

    def off(rva: int) -> int:
        for vs, va, rs, ro in secs:
            if va <= rva < va + max(vs, rs):
                return rva - va + ro
        return rva
    return opt, off


def _str(d: bytes, o: int) -> str:
    return d[o:d.index(b"\0", o)].decode("latin-1")


def exports(d: bytes) -> set:
    opt, off = _sections(d)
    rva = struct.unpack_from("<I", d, opt + 96)[0]
    if not rva:
        return set()
    e = off(rva)
    n = struct.unpack_from("<I", d, e + 24)[0]
    names = off(struct.unpack_from("<I", d, e + 32)[0])
    return {_str(d, off(struct.unpack_from("<I", d, names + 4 * i)[0])) for i in range(n)}


def imports(d: bytes) -> dict:
    """{dll name in lower case: {names}}"""
    opt, off = _sections(d)
    rva = struct.unpack_from("<I", d, opt + 104)[0]
    out: dict = {}
    if not rva:
        return out
    i = off(rva)
    while True:
        lookup, _t, _f, name, thunk = struct.unpack_from("<IIIII", d, i)
        if not name:
            break
        dll = _str(d, off(name)).lower()
        t = off(lookup or thunk)
        while True:
            v = struct.unpack_from("<I", d, t)[0]
            if not v:
                break
            out.setdefault(dll, set()).add(f"#{v & 0xFFFF}" if v & 0x80000000 else _str(d, off(v) + 2))
            t += 4
        i += 20
    return out


def missing(sys_file: bytes, kernel: bytes, hal: bytes) -> list:
    have = {"ntoskrnl.exe": exports(kernel), "hal.dll": exports(hal)}
    out = []
    for dll, names in imports(sys_file).items():
        if dll not in have:
            out.append(f"{dll}: not the kernel or the HAL")
            continue
        out += [f"{dll}: {n}" for n in sorted(names) if n not in have[dll]]
    return out


def main(argv: list) -> int:
    if len(argv) < 3:
        print(__doc__)
        return 2
    drv = pathlib.Path(argv[1]).read_bytes()
    bad = 0
    for d in argv[2:]:
        p = pathlib.Path(d)
        files = {f.name.lower(): f for f in p.iterdir()}
        if "ntoskrnl.exe" not in files or "hal.dll" not in files:
            print(f"{d}: no ntoskrnl.exe and hal.dll in it")
            bad += 1
            continue
        gone = missing(drv, files["ntoskrnl.exe"].read_bytes(), files["hal.dll"].read_bytes())
        n = sum(len(v) for v in imports(drv).values())
        print(f"{d}: " + (f"all {n} imports are there" if not gone else "MISSING " + ", ".join(gone)))
        bad += bool(gone)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
