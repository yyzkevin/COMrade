#!/usr/bin/env python3
"""
omfclass.py - move a segment of an OMF object file to another class.

    omfclass.py FILE.obj SEGMENT FROM_CLASS TO_CLASS

build.sh uses it for the installer's INIT_TEXT: with -zc, Watcom puts a
module's strings in a second segment of the code segment's name but always of
class CODE (ignoring -nc), which would keep them resident.  This rewrites the
class of every SEGMENT/FROM_CLASS segment definition to TO_CLASS -- a name the
object already has (the code segment's class) -- so the linker merges the
strings into the code and places them with it.  Fails if there is nothing to
do: then the compiler changed, and the build should say so.
"""

import sys


def index(b, i):
    """An OMF index field at b[i]: (value, position after it)."""
    if b[i] & 0x80:
        return ((b[i] & 0x7F) << 8) | b[i + 1], i + 2
    return b[i], i + 1


def main(path, seg, frm, to):
    d = bytearray(open(path, "rb").read())
    names = [None]
    patched = 0
    i = 0
    while i < len(d):
        rtype = d[i]
        rlen = d[i + 1] | d[i + 2] << 8
        body = i + 3
        end = body + rlen - 1                       # the checksum byte is at end
        if rtype == 0x96:                            # LNAMES
            j = body
            while j < end:
                n = d[j]
                names.append(d[j + 1:j + 1 + n].decode("ascii"))
                j += 1 + n
        elif rtype in (0x98, 0x99):                  # SEGDEF (16/32-bit)
            j = body + 1
            if (d[body] >> 5) == 0:                  # absolute: frame + offset
                j += 3
            j += 2 if rtype == 0x98 else 4           # segment length
            s, j = index(d, j)
            c_at = j
            c, j = index(d, j)
            if names[s] == seg and names[c] == frm:
                if to not in names:
                    sys.exit(f"omfclass: {path}: no name {to!r} to use as the class")
                new = names.index(to)
                if new >= 0x80 or c >= 0x80:
                    sys.exit(f"omfclass: {path}: long name index, not handled")
                d[c_at] = new
                d[end] = (-sum(d[i:end])) & 0xFF     # record checksum
                patched += 1
        i = end + 1
    if not patched:
        sys.exit(f"omfclass: {path}: no {seg} segment of class {frm}")
    open(path, "wb").write(d)


if __name__ == "__main__":
    if len(sys.argv) != 5:
        sys.exit(__doc__)
    main(*sys.argv[1:])
