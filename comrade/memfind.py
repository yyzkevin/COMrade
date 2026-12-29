"""A search of a machine's memory, done on the machine (WIN_FIND, COMRADE's device in Windows) so the memory
itself never crosses the link; and the same search done here, on bytes read through the link, where the device
is not there (plain DOS, the first megabyte).

What can be looked for:
  bytes     exact bytes ("4D 5A 90 00"), with ?? for any byte and ? for any half ("A1 ?? ?? 00 8B", "4?")
  text      a string; either case of its letters with ignore_case; held as 16-bit characters with wide
  regex     a small regular expression over bytes, compiled here into a program the device runs:
              literals, \\xHH \\n \\r \\t \\0 \\d \\D \\w \\W \\s \\S and \\ before any sign, . (any byte but a
              newline; any byte at all with dotall), [sets] with ranges and ^, ( ) and (?: ) groups, | ,
              ? * + {m} {m,} {m,n} (lazy with a ? after), on single items and groups alike.
            Not there: ^ $ \\b, back-references, look-ahead and look-behind. A pattern that could match
            nothing at all (a*) is refused. For each place in memory the device gives the program 6000 steps
            and 192 places to go back to; a place that needs more counts as no match and is counted
            ("gave_up").
"""
from __future__ import annotations

import asyncio
import struct
import time

FIND_OP = 0x2D                 # WIN_FIND; its answer is 0xAD
FIND_OK = 0xAD
PAT_MAX = 128                  # bytes under a mask
PROG_MAX = 2048                # a regex's program
HIT_BYTES = 40
HITS_MAX = 64
STEPS = 6000
STACK = 192
V86_TOP = 0x110000             # the first megabyte and the HMA
STATES = {0: "none", 1: "running", 2: "done", 3: "stopped", 4: "full"}

I_CHAR, I_ANY, I_SET, I_SPLIT, I_JMP, I_MATCH = 1, 2, 3, 4, 5, 6


class PatternError(ValueError):
    pass


# ---------------------------------------------------------------- bytes under a mask

def mask_bytes(data: bytes) -> tuple[bytes, bytes]:
    return bytes(data), b"\xff" * len(data)


def mask_hex(text: str) -> tuple[bytes, bytes]:
    """'A1 ?? ?? 00 8B', '4D5A', 'B? 00': hex bytes, ?? any byte, ? any half."""
    s = "".join(str(text).split()).replace(",", "")
    if not s or len(s) % 2:
        raise PatternError("bytes are written as pairs of hex digits (?? for any byte): " + repr(text))
    pat, mask = bytearray(), bytearray()
    for i in range(0, len(s), 2):
        p = m = 0
        for ch in s[i:i + 2]:
            p, m = p << 4, m << 4
            if ch != "?":
                try:
                    p |= int(ch, 16)
                except ValueError:
                    raise PatternError(f"not a hex digit or ?: {ch!r}") from None
                m |= 0xF
        pat.append(p)
        mask.append(m)
    return bytes(pat), bytes(mask)


def mask_text(text, ignore_case: bool = False, wide: bool = False) -> tuple[bytes, bytes]:
    raw = text if isinstance(text, (bytes, bytearray)) else _latin(text)
    pat, mask = bytearray(), bytearray()
    for b in raw:
        if ignore_case and (0x41 <= (b & 0xDF) <= 0x5A):
            pat.append(b & 0xDF)
            mask.append(0xDF)
        else:
            pat.append(b)
            mask.append(0xFF)
        if wide:
            pat.append(0)
            mask.append(0xFF)
    return bytes(pat), bytes(mask)


def _latin(text: str) -> bytes:
    try:
        return str(text).encode("latin-1")
    except UnicodeEncodeError:
        raise PatternError("only characters of one byte each can be looked for (codes 0 to 255)") from None


def _check_mask(pat: bytes, mask: bytes) -> None:
    if not pat or len(pat) != len(mask):
        raise PatternError("nothing to look for")
    if len(pat) > PAT_MAX:
        raise PatternError(f"at most {PAT_MAX} bytes can be looked for at once (as 16-bit characters: {PAT_MAX // 2})")
    if not any(mask):
        raise PatternError("every byte of the pattern is 'any byte'")


# ---------------------------------------------------------------- the regular expression

ALL = frozenset(range(256))
_DIGIT = frozenset(range(0x30, 0x3A))
_WORD = frozenset(list(range(0x30, 0x3A)) + list(range(0x41, 0x5B)) + list(range(0x61, 0x7B)) + [0x5F])
_SPACE = frozenset(b" \t\n\r\f\v")
_ESC = {"n": 10, "r": 13, "t": 9, "0": 0, "f": 12, "v": 11, "a": 7, "e": 27}
_CLS = {"d": _DIGIT, "D": ALL - _DIGIT, "w": _WORD, "W": ALL - _WORD, "s": _SPACE, "S": ALL - _SPACE}


class _Parser:
    def __init__(self, text: str, ignore_case: bool, dotall: bool):
        self.s, self.i, self.ic, self.dotall = str(text), 0, ignore_case, dotall

    def peek(self):
        return self.s[self.i] if self.i < len(self.s) else ""

    def take(self):
        c = self.peek()
        self.i += 1
        return c

    def fold(self, s: frozenset) -> frozenset:
        if not self.ic:
            return s
        out = set(s)
        for b in s:
            if 0x41 <= b <= 0x5A:
                out.add(b | 0x20)
            elif 0x61 <= b <= 0x7A:
                out.add(b & 0xDF)
        return frozenset(out)

    def alt(self):
        parts = [self.cat()]
        while self.peek() == "|":
            self.i += 1
            parts.append(self.cat())
        return parts[0] if len(parts) == 1 else ("alt", parts)

    def cat(self):
        items = []
        while self.i < len(self.s) and self.peek() not in "|)":
            items.append(self.rep())
        return ("cat", items)

    def rep(self):
        node = self.atom()
        while True:
            c = self.peek()
            if c == "?":
                self.i += 1
                lo, hi = 0, 1
            elif c == "*":
                self.i += 1
                lo, hi = 0, None
            elif c == "+":
                self.i += 1
                lo, hi = 1, None
            elif c == "{":
                j = self.s.find("}", self.i)
                body = self.s[self.i + 1:j] if j > 0 else ""
                a, comma, b = body.partition(",")
                if j < 0 or not a.strip().isdigit() or (b.strip() and not b.strip().isdigit()):
                    raise PatternError("a count is written {3}, {2,} or {2,5}; a { by itself is \\{")
                lo = int(a)
                hi = lo if not comma else (int(b) if b.strip() else None)
                if lo > 255 or (hi is not None and (hi > 255 or hi < lo)):
                    raise PatternError("a count is at most 255, and its second number is not the smaller")
                self.i = j + 1
            else:
                return node
            lazy = self.peek() == "?"
            if lazy:
                self.i += 1
            node = ("rep", node, lo, hi, lazy)

    def atom(self):
        c = self.take()
        if c == "(":
            if self.s.startswith("?:", self.i):
                self.i += 2
            elif self.peek() == "?":
                raise PatternError("(?...) groups other than (?:...) are not there (no look-ahead, no names)")
            node = self.alt()
            if self.take() != ")":
                raise PatternError("a ( is not closed")
            return node
        if c == "[":
            return ("set", self.cls())
        if c == ".":
            return ("set", ALL if self.dotall else ALL - {10})
        if c == "\\":
            return ("set", self.fold(self.esc(False)))
        if c in "^$":
            raise PatternError("^ and $ are not there: memory has no lines (write \\^ or \\$ for the sign itself)")
        if c in "*+?{":
            raise PatternError(f"{c} has nothing before it to repeat (write \\{c} for the sign itself)")
        if c == ")" or c == "":
            raise PatternError("a ) has no ( before it")
        return ("set", self.fold(frozenset(_latin(c))))

    def esc(self, in_set: bool) -> frozenset:
        c = self.take()
        if c == "":
            raise PatternError("a \\ at the end")
        if c == "x":
            h = self.s[self.i:self.i + 2]
            try:
                v = int(h, 16) if len(h) == 2 else int("zz", 16)
            except ValueError:
                raise PatternError("\\x is followed by two hex digits") from None
            self.i += 2
            return frozenset({v})
        if c in _CLS:
            return _CLS[c]
        if c in _ESC:
            return frozenset({_ESC[c]})
        if c == "b" and not in_set or c.isdigit() or c in "ABZzGkpP":
            raise PatternError(f"\\{c} is not there (no word edges, no back-references)")
        return frozenset(_latin(c))

    def cls(self) -> frozenset:
        neg = self.peek() == "^"
        if neg:
            self.i += 1
        out: set = set()
        first = True
        while True:
            c = self.take()
            if c == "":
                raise PatternError("a [ is not closed")
            if c == "]" and not first:
                break
            first = False
            lo = self.esc(True) if c == "\\" else frozenset(_latin(c))
            if self.peek() == "-" and self.s[self.i + 1:self.i + 2] not in ("]", "") and len(lo) == 1:
                self.i += 1
                d = self.take()
                hi = self.esc(True) if d == "\\" else frozenset(_latin(d))
                if len(hi) != 1 or min(hi) < min(lo):
                    raise PatternError("a range in [ ] runs from a smaller character to a larger one")
                out.update(range(min(lo), min(hi) + 1))
            else:
                out.update(lo)
        out = self.fold(frozenset(out))                         # either case first, then "not these"
        return frozenset(ALL - out if neg else out)


def _nullable(n) -> bool:
    k = n[0]
    if k == "set":
        return False
    if k == "cat":
        return all(_nullable(x) for x in n[1])
    if k == "alt":
        return any(_nullable(x) for x in n[1])
    return n[2] == 0 or _nullable(n[1])                        # rep


def _first(n) -> frozenset:
    k = n[0]
    if k == "set":
        return n[1]
    if k == "alt":
        return frozenset().union(*[_first(x) for x in n[1]])
    if k == "rep":
        return _first(n[1])
    out: set = set()
    for x in n[1]:
        out |= _first(x)
        if not _nullable(x):
            break
    return frozenset(out)


class _Gen:
    def __init__(self, wide: bool):
        self.code: list = []                                    # ("op", args...) with labels as ints in a table
        self.labels: dict = {}
        self.n = 0
        self.wide = wide

    def label(self) -> int:
        self.n += 1
        return self.n

    def here(self, lab: int) -> None:
        self.labels[lab] = len(self.code)

    def emit(self, node) -> None:
        k = node[0]
        if k == "set":
            self.code.append(("set", node[1]))
            if self.wide:
                self.code.append(("set", frozenset({0})))
        elif k == "cat":
            for x in node[1]:
                self.emit(x)
        elif k == "alt":
            end = self.label()
            for i, x in enumerate(node[1]):
                if i < len(node[1]) - 1:
                    a, b = self.label(), self.label()
                    self.code.append(("split", a, b))
                    self.here(a)
                    self.emit(x)
                    self.code.append(("jmp", end))
                    self.here(b)
                else:
                    self.emit(x)
            self.here(end)
        else:
            _, sub, lo, hi, lazy = node
            for _i in range(lo):
                self.emit(sub)
            if hi is None:
                top, body, out = self.label(), self.label(), self.label()
                self.here(top)
                self.code.append(("split", out, body) if lazy else ("split", body, out))
                self.here(body)
                self.emit(sub)
                self.code.append(("jmp", top))
                self.here(out)
            else:
                out = self.label()
                for _i in range(hi - lo):
                    body = self.label()
                    self.code.append(("split", out, body) if lazy else ("split", body, out))
                    self.here(body)
                    self.emit(sub)
                    if len(self.code) > PROG_MAX:
                        raise PatternError("the pattern is too big once its counts are written out")
                self.here(out)

    def program(self) -> bytes:
        self.code.append(("match",))
        # sizes, then addresses
        size = []
        for ins in self.code:
            if ins[0] == "set":
                s = ins[1]
                size.append(1 if len(s) == 256 else 2 if len(s) == 1 else 33)
            else:
                size.append({"split": 5, "jmp": 3, "match": 1}[ins[0]])
        at = [0]
        for s in size:
            at.append(at[-1] + s)
        if at[-1] > PROG_MAX:
            raise PatternError(f"the pattern is too big ({at[-1]} bytes of program, {PROG_MAX} at most): "
                               "smaller counts, fewer sets")
        where = {lab: at[i] for lab, i in self.labels.items()}
        out = bytearray()
        for ins in self.code:
            if ins[0] == "set":
                s = ins[1]
                if len(s) == 256:
                    out.append(I_ANY)
                elif len(s) == 1:
                    out += bytes([I_CHAR, next(iter(s))])
                else:
                    out.append(I_SET)
                    out += bitmap(s)
            elif ins[0] == "split":
                out += struct.pack("<BHH", I_SPLIT, where[ins[1]], where[ins[2]])
            elif ins[0] == "jmp":
                out += struct.pack("<BH", I_JMP, where[ins[1]])
            else:
                out.append(I_MATCH)
        return bytes(out)


def bitmap(s) -> bytes:
    b = bytearray(32)
    for v in s:
        b[v >> 3] |= 1 << (v & 7)
    return bytes(b)


def compile_regex(pattern: str, ignore_case: bool = False, wide: bool = False, dotall: bool = False) -> tuple[bytes, bytes]:
    """-> (the program, the set of bytes a match can begin with: 32 bytes, a bit each)."""
    if not pattern:
        raise PatternError("nothing to look for")
    p = _Parser(pattern, ignore_case, dotall)
    tree = p.alt()
    if p.i < len(p.s):
        raise PatternError("a ) has no ( before it")
    if _nullable(tree):
        raise PatternError("this pattern can match nothing at all (every part of it may be left out): "
                           "it would be found everywhere")
    g = _Gen(wide)
    g.emit(tree)
    return g.program(), bitmap(_first(tree))


def run_program(prog: bytes, data, pos: int, limit: int) -> tuple[int, bool]:
    """The device's own way of running a program, step for step: -> (length found or 0, gave up)."""
    pc, sp, stack, steps = 0, pos, [], STEPS
    n = len(prog)
    while True:
        steps -= 1
        if steps == 0:
            return 0, True
        if pc >= n:
            return 0, False
        op = prog[pc]
        ok = True
        if op == I_CHAR:
            if sp < limit and data[sp] == prog[pc + 1]:
                sp += 1
                pc += 2
                continue
            ok = False
        elif op == I_ANY:
            if sp < limit:
                sp += 1
                pc += 1
                continue
            ok = False
        elif op == I_SET:
            if sp < limit and prog[pc + 1 + (data[sp] >> 3)] >> (data[sp] & 7) & 1:
                sp += 1
                pc += 33
                continue
            ok = False
        elif op == I_SPLIT:
            if len(stack) >= STACK:
                return 0, True
            x, y = struct.unpack_from("<HH", prog, pc + 1)
            stack.append((y, sp))
            pc = x
            continue
        elif op == I_JMP:
            pc = struct.unpack_from("<H", prog, pc + 1)[0]
            continue
        elif op == I_MATCH:
            if sp > pos:
                return sp - pos, False
            ok = False
        else:
            return 0, False
        if not ok:
            if not stack:
                return 0, False
            pc, sp = stack.pop()


# ---------------------------------------------------------------- what to look for, made ready

class Spec:
    """A search made ready: kind 1 (bytes under a mask) or 2 (a program)."""

    def __init__(self, kind: int, a: bytes, b: bytes, what: str):
        self.kind, self.a, self.b, self.what = kind, a, b, what
        if kind == 1:
            self.first = frozenset(v for v in range(256) if v & b[0] == a[0] & b[0])
        else:
            self.first = frozenset(v for v in range(256) if b[v >> 3] >> (v & 7) & 1)

    def body(self) -> bytes:
        if self.kind == 1:
            return bytes([1, len(self.a)]) + bytes(x & m for x, m in zip(self.a, self.b)) + self.b
        return struct.pack("<BH", 2, len(self.a)) + self.a + self.b

    def at(self, data, pos: int, limit: int) -> tuple[int, bool]:
        """Is it at data[pos] (reading nothing from `limit` on)? -> (its length or 0, gave up)."""
        if data[pos] not in self.first:
            return 0, False
        if self.kind == 1:
            n = len(self.a)
            if pos + n > limit:
                return 0, False
            for i in range(n):
                if data[pos + i] & self.b[i] != self.a[i] & self.b[i]:
                    return 0, False
            return n, False
        return run_program(self.a, data, pos, limit)


def make_spec(pattern, kind: str = "text", ignore_case: bool = False, wide: bool = False, dotall: bool = False) -> Spec:
    kind = (kind or "text").lower()
    if kind in ("bytes", "hex"):
        if isinstance(pattern, (bytes, bytearray)):
            pat, mask = mask_bytes(pattern)
        else:
            pat, mask = mask_hex(pattern)
        _check_mask(pat, mask)
        return Spec(1, pat, mask, "bytes")
    if kind == "text":
        pat, mask = mask_text(pattern, ignore_case, wide)
        _check_mask(pat, mask)
        return Spec(1, pat, mask, "text")
    if kind in ("regex", "re", "regexp"):
        prog, first = compile_regex(pattern, ignore_case, wide, dotall)
        return Spec(2, prog, first, "regex")
    raise PatternError("kind is text, bytes or regex")


# ---------------------------------------------------------------- the device's requests

def pack_start(start: int, length: int, spec: Spec, places: int = HITS_MAX, slice_pages: int = 0,
               every_view: bool = False) -> bytes:
    """length 0: to the end of the address space. every_view: a page of memory that shows at several addresses
    is looked through at each (the device's default: once, at the lowest)."""
    return struct.pack("<BBIIBH", 0, 1 if every_view else 0, start & 0xFFFFFFFF, length & 0xFFFFFFFF, max(1, min(HITS_MAX, places)),
                       max(0, min(0xFFFF, slice_pages))) + spec.body()


def unpack_state(p: bytes) -> dict:
    if len(p) < 36 or p[0]:
        raise ValueError(f"WIN_FIND state: status {p[0] if p else '?'}")
    st, kind, cur, last, held, total, pages, there, gave, ms, ticks = struct.unpack_from("<BBIIBIIIIII", p, 1)
    return {"state": STATES.get(st, str(st)), "state_code": st, "kind": kind, "next": cur, "last": last, "held": held,
            "found": total, "pages": pages, "pages_there": there, "gave_up": gave, "ms": ms, "slices": ticks,
            "pages_seen_before": struct.unpack_from("<I", p, 36)[0] if len(p) >= 40 else 0}


def unpack_hits(p: bytes) -> list:
    if len(p) < 2 or p[0]:
        raise ValueError(f"WIN_FIND places: status {p[0] if p else '?'}")
    out = []
    for i in range(p[1]):
        o = 2 + i * HIT_BYTES
        addr, ln, before, n = struct.unpack_from("<IHBB", p, o)
        out.append({"address": addr, "length": ln, "before": before, "bytes": bytes(p[o + 8:o + 8 + n])})
    return out


def unpack_who(p: bytes) -> dict:
    if len(p) < 13 or p[0]:
        raise ValueError(f"WIN_FIND whose: status {p[0] if p else '?'}")
    sel, base, limit, typ, n = struct.unpack_from("<HIIBB", p, 1)
    return {"selector": sel, "base": base, "limit": limit, "code": bool(typ & 8) if sel else None,
            "module": p[13:13 + n].decode("latin-1") if n else ""}


def where(addr: int, win_version: int | None, nt: bool = False) -> str:
    """In plain words, what kind of memory an address is (from the address alone)."""
    if nt:
        return ("the system's memory (the kernel, drivers, pools, the file cache)" if addr >= 0x80000000
                else "the NT agent's own memory")
    if addr < 0x100000:
        return "the first megabyte (DOS's, as the Windows system VM has it)" if win_version else "the first megabyte"
    if addr < V86_TOP:
        return "the HMA"
    if win_version and win_version >= 0x400:
        if addr < 0x400000:
            return "below 4 MB (DOS and 16-bit Windows memory)"
        if addr < 0x80000000:
            return "a 32-bit program's own memory (whichever program was running at that instant)"
        if addr < 0xC0000000:
            return "shared memory (16-bit programs, system DLLs, mapped files)"
        return "the system's own (VxDs)"
    return "Windows' memory" if win_version else "extended memory"


def show(hit: dict) -> dict:
    """A place found, for a person or a model to read."""
    b = hit["bytes"]
    return {"address": f"0x{hit['address']:08X}", "length": hit["length"],
            "bytes_from": f"0x{hit['address'] - hit['before']:08X}", "hex": b.hex(" "),
            "text": "".join(chr(v) if 32 <= v < 127 else "." for v in b)}


async def find_on_machine(cm, spec: Spec, start: int = 0, length: int = 0, max_matches: int = HITS_MAX,
                          timeout_s: float = 60.0, slice_pages: int = 0, whose: int = 8,
                          progress=None, every_view: bool = False) -> dict:
    """Run the search in COMRADE's device and bring back the places. Raises protocol.DosError / ValueError when
    the device has no WIN_FIND (an older COMRADE, no Windows): the caller then searches on this side."""
    async def ask(payload: bytes) -> bytes:
        _, p = await cm.request(FIND_OP, payload)
        return p

    p = await ask(pack_start(start, length, spec, min(HITS_MAX, max_matches), slice_pages, every_view))
    if not p or p[0] == 5:
        await ask(b"\x02")                                      # one left running by a caller that went away
        p = await ask(pack_start(start, length, spec, min(HITS_MAX, max_matches), slice_pages, every_view))
    if not p or p[0]:
        raise ValueError(f"WIN_FIND refused the search (status {p[0] if p else '?'})")
    t0 = time.monotonic()
    hits: list = []
    st: dict = {}
    why = "done"
    try:
        while True:
            st = unpack_state(await ask(b"\x01"))
            if progress:
                progress(st)
            if st["state_code"] in (2, 3, 4):
                got, at = [], 0
                while at < st["held"]:
                    part = unpack_hits(await ask(bytes([3, at])))
                    if not part:
                        break
                    got += part
                    at += len(part)
                hits += got
                if st["state_code"] != 4:
                    break
                if len(hits) >= max_matches:
                    why = "enough"
                    break
                await ask(b"\x04")
                continue
            if time.monotonic() - t0 > timeout_s:
                why = "time"
                break
            await asyncio.sleep(0.05 if time.monotonic() - t0 < 1 else 0.25)
    finally:
        if why != "done":
            try:
                await ask(b"\x02")
                st = unpack_state(await ask(b"\x01"))
            except Exception:
                pass
    hits = hits[:max_matches]
    for h in hits[:max(0, whose)]:
        try:
            h["owner"] = unpack_who(await ask(struct.pack("<BI", 5, h["address"])))
        except Exception:
            break
    return {"matches": hits, "stopped": why, "state": st, "seconds": round(time.monotonic() - t0, 2)}


def search_bytes(data: bytes, base: int, spec: Spec, max_matches: int = HITS_MAX, first_only_until: int | None = None):
    """The same search over bytes that are here. Places begin before `first_only_until` (an index; default: all)."""
    out, gave = [], 0
    n = len(data)
    end = n if first_only_until is None else min(n, first_only_until)
    i = 0
    while i < end and len(out) < max_matches:
        ln, g = spec.at(data, i, n)
        gave += g
        if ln:
            b = min(8, i)
            out.append({"address": base + i, "length": ln, "before": b, "bytes": bytes(data[i - b:i - b + 32])})
            i += ln
        else:
            i += 1
    return out, gave


async def find_by_reading(read, spec: Spec, start: int, length: int, max_matches: int = HITS_MAX,
                          timeout_s: float = 120.0, chunk: int = 16384) -> dict:
    """The search done here: `read(addr, n)` brings the bytes over the link. Slow (the memory crosses the
    link), for a machine without COMRADE's device: DOS, the first megabyte."""
    t0 = time.monotonic()
    hits, gave, at, end, why = [], 0, start, start + length, "done"
    keep = 4096                                                 # a place may run on into the next piece
    while at < end and len(hits) < max_matches:
        if time.monotonic() - t0 > timeout_s:
            why = "time"
            break
        n = min(chunk + keep, end - at)
        data = await read(at, n)
        if not data:
            break
        got, g = search_bytes(data, at, spec, max_matches - len(hits), min(len(data), chunk))
        hits += got
        gave += g
        at += min(len(data), chunk)
    if len(hits) >= max_matches and at < end:
        why = "enough"
    return {"matches": hits, "stopped": why, "seconds": round(time.monotonic() - t0, 2),
            "state": {"next": hits[-1]["address"] + hits[-1]["length"] if why == "enough" and hits else min(at, end),
                      "last": end - 1, "gave_up": gave, "found": len(hits)}}
