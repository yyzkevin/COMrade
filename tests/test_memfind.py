"""memfind: the patterns, the program the device runs (run here by the same rules), and the search done on this side."""
import asyncio
import re
import struct

import pytest

from comrade import memfind
from comrade.memfind import PatternError, make_spec, search_bytes


def test_bytes_and_wildcards():
    s = make_spec("A1 ?? ?? 00 8B", "bytes")
    assert s.kind == 1 and s.a == bytes([0xA1, 0, 0, 0, 0x8B]) and s.b == bytes([0xFF, 0, 0, 0xFF, 0xFF])
    data = b"\x00\xA1\x12\x34\x00\x8B\xA1\x00\x00\x01\x8B"
    hits, _ = search_bytes(data, 0x1000, s)
    assert [h["address"] for h in hits] == [0x1001]
    half = make_spec("4? 5A", "bytes")
    assert [h["address"] for h in search_bytes(b"MZ\x4f\x5aQZ", 0, half)[0]] == [0, 2]
    for bad in ("", "A", "GG", "?? ??"):
        with pytest.raises(PatternError):
            make_spec(bad, "bytes")


def test_text_case_and_wide():
    data = b"..Hello..HELLO..h\x00e\x00l\x00l\x00o\x00.."
    assert [h["address"] for h in search_bytes(data, 0, make_spec("Hello"))[0]] == [2]
    assert [h["address"] for h in search_bytes(data, 0, make_spec("hello", ignore_case=True))[0]] == [2, 9]
    w = search_bytes(data, 0, make_spec("HELLO", ignore_case=True, wide=True))[0]
    assert [(h["address"], h["length"]) for h in w] == [(16, 10)]
    assert w[0]["before"] == 8 and w[0]["bytes"].startswith(data[8:16])
    with pytest.raises(PatternError):
        make_spec("x" * 129)
    with pytest.raises(PatternError):
        make_spec("x" * 65, wide=True)
    with pytest.raises(PatternError):
        make_spec("\u20ac")


CASES = [
    r"abc", r"a.c", r"a[bc]d", r"a[^b]c", r"ab*c", r"ab+c", r"ab?c", r"a{3}", r"a{2,}", r"a{1,3}b", r"(ab)+c",
    r"(?:ab|cd)+e", r"a|bc|d", r"\d+\.\d+", r"\w+@\w+", r"[A-Fa-f0-9]{4}", r"x\x41y", r"a\.b", r"\s\S+", r"ab*?c",
    r"(a|b)*c", r"[a-c]+[x-z]", r"q(u|v){2,3}z", r"[]x]+", r"[a\-z]+",
]
TEXTS = [b"", b"abc", b"aXc a\nc abd acd aBc abbbc ac aaab aab ab", b"ababc cdabe abcde d bc a",
         b"3.14 x 10.5 .5 5.", b"me@host you@there @x", b"DEAD beef 12ab zzzz 0f0F", b"xAy a.b axb \t zz  y",
         b"abbbbc ac abc", b"ababac bbc c", b"abcz cbax", b"quuz quvuz quuuuz qz", b"]x]] a-z-a"]


def _mine(pat: str, data: bytes, **kw):
    hits, gave = search_bytes(data, 0, make_spec(pat, "regex", **kw))
    assert not gave
    return [(h["address"], h["length"]) for h in hits]


def _theirs(pat: str, data: bytes, flags=0):
    out, i = [], 0
    rx = re.compile(pat.encode("latin-1"), flags)
    while i < len(data):
        m = rx.match(data, i)
        if m and m.end() > i:
            out.append((i, m.end() - i))
            i = m.end()
        else:
            i += 1
    return out


@pytest.mark.parametrize("pat", CASES)
def test_regex_agrees_with_python(pat):
    for data in TEXTS:
        assert _mine(pat, data) == _theirs(pat, data), (pat, data)
        assert _mine(pat, data, ignore_case=True) == _theirs(pat, data, re.I), (pat, data)


def test_regex_wide_and_dot():
    wide = "".join(c + "\0" for c in "File: readme.txt").encode()
    assert _mine(r"[a-z]+\.txt", b"\x01\x02" + wide, wide=True) == [(14, 20)]
    assert _mine(r"a.b", b"a\nb a\x00b") == [(4, 3)]
    assert _mine(r"a.b", b"a\nb", dotall=True) == [(0, 3)]


@pytest.mark.parametrize("bad", [r"a*", r"(a|b?)", r"^a", r"a$", r"\bword", r"(a)\1", r"(?=a)b", r"a{3,2}", r"a{999}",
                                 r"(ab", r"ab)", r"*a", r"[abc", r"\x4", r""])
def test_regex_refusals(bad):
    with pytest.raises(PatternError):
        make_spec(bad, "regex")


def test_regex_is_bounded():
    with pytest.raises(PatternError):
        make_spec(r"([a-z]{200}){20}", "regex")                # too big written out
    s = make_spec(r"(a*)*b", "regex")                          # the classic: it gives up, it does not hang
    hits, gave = search_bytes(b"a" * 400, 0, s)
    assert hits == [] and gave > 0
    assert len(s.a) <= memfind.PROG_MAX


def test_program_form():
    prog, first = memfind.compile_regex("a[bc]+")
    assert prog[0] == memfind.I_CHAR and prog[1] == ord("a") and prog[-1] == memfind.I_MATCH
    assert first == memfind.bitmap({ord("a")})
    assert memfind.run_program(prog, b"abcbx", 0, 5) == (4, False)
    assert memfind.run_program(prog, b"abcbx", 0, 2) == (2, False)      # nothing is read from the limit on
    assert memfind.run_program(b"\x09", b"a", 0, 1) == (0, False)       # an unknown step: no
    assert memfind.run_program(b"\x05\xff\xff", b"a", 0, 1) == (0, False)   # a jump out of the program: no


def test_wire():
    s = make_spec("AB", ignore_case=True)
    p = memfind.pack_start(0x400000, 0x1000, s, 10, 64)
    assert p[:14] == struct.pack("<BBIIBHB", 0, 0, 0x400000, 0x1000, 10, 64, 1)
    assert p[14:] == bytes([2, 0x41, 0x42, 0xDF, 0xDF])
    r = make_spec("a+", "regex")
    q = memfind.pack_start(0, 0, r)
    assert q[13] == 2 and struct.unpack_from("<H", q, 14)[0] == len(r.a) and len(q) == 16 + len(r.a) + 32
    st = memfind.unpack_state(bytes([0, 4, 1]) + struct.pack("<IIBIIIIII", 0x1234, 0xFFFFFFFF, 2, 9, 100, 40, 1, 250, 7))
    assert st["state"] == "full" and st["next"] == 0x1234 and st["held"] == 2 and st["found"] == 9 and st["ms"] == 250
    assert st["pages_seen_before"] == 0 and memfind.pack_start(0, 0, s, every_view=True)[1] == 1
    hit = struct.pack("<IHBB", 0x80001234, 5, 3, 8) + b"xyzHello" + bytes(24)
    assert memfind.unpack_hits(bytes([0, 1]) + hit) == [{"address": 0x80001234, "length": 5, "before": 3, "bytes": b"xyzHello"}]
    who = memfind.unpack_who(bytes([0]) + struct.pack("<HIIBB", 0x127, 0x80500000, 0x1FFF, 0xF3, 7) + b"NOTEPAD")
    assert who == {"selector": 0x127, "base": 0x80500000, "limit": 0x1FFF, "code": False, "module": "NOTEPAD"}
    assert memfind.show({"address": 0x1008, "length": 2, "before": 8, "bytes": b"\x00abc"})["bytes_from"] == "0x00001000"
    assert "32-bit" in memfind.where(0x00410000, 0x400) and "shared" in memfind.where(0x80001000, 0x400)
    assert memfind.where(0x500, None) == "the first megabyte"


class FakeDevice:
    """The device's side of WIN_FIND over a made-up memory: pages that are there, searched by the same rules."""

    def __init__(self, pages: dict):
        self.pages, self.job, self.asked = pages, None, []

    async def request(self, op, payload=b"", timeout=None):
        assert op == memfind.FIND_OP
        self.asked.append(payload[0])
        sub = payload[0]
        if sub == 0:
            if self.job and self.job["state"] == 1:
                return memfind.FIND_OK, bytes([5])
            _, _, start, length, places, _slice, kind = struct.unpack_from("<BBIIBHB", payload, 0)
            if kind == 1:
                n = payload[14]
                spec = memfind.Spec(1, payload[15:15 + n], payload[15 + n:15 + 2 * n], "")
            else:
                n = struct.unpack_from("<H", payload, 14)[0]
                spec = memfind.Spec(2, payload[16:16 + n], payload[16 + n:16 + n + 32], "")
            last = 0xFFFFFFFF if not length else min(0xFFFFFFFF, start + length - 1)
            self.job = {"state": 1, "cur": start, "last": last, "max": places, "hits": [], "total": 0, "spec": spec}
            return memfind.FIND_OK, b"\0"
        j = self.job
        if sub == 1:
            self._slice()
            return memfind.FIND_OK, bytes([0, j["state"], j["spec"].kind]) + struct.pack(
                "<IIBIIIIII", j["cur"] & 0xFFFFFFFF, j["last"], len(j["hits"]), j["total"], 0, 0, 0, 5, 1)
        if sub == 2:
            if j["state"] in (1, 4):
                j["state"] = 3
            return memfind.FIND_OK, b"\0"
        if sub == 3:
            part = j["hits"][payload[1]:payload[1] + 3]                 # a few at a time, as a small answer would
            return memfind.FIND_OK, bytes([0, len(part)]) + b"".join(
                struct.pack("<IHBB", h["address"], h["length"], h["before"], len(h["bytes"])) + h["bytes"].ljust(32, b"\0")
                for h in part)
        if sub == 4:
            j["hits"], j["state"] = [], 1
            return memfind.FIND_OK, b"\0"
        if sub == 5:
            return memfind.FIND_OK, bytes([0]) + struct.pack("<HIIBB", 0x127, 0, 0xFFFF, 0xF3, 4) + b"TEST"
        raise AssertionError(sub)

    def _slice(self):
        j = self.job
        if j["state"] != 1:
            return
        for page in sorted(self.pages):
            base = page << 12
            if base + 4096 <= j["cur"] or base > j["last"]:
                continue
            data = self.pages[page] + self.pages.get(page + 1, b"")
            off = max(0, j["cur"] - base)
            got, _ = search_bytes(data, base, j["spec"], 1 << 30, min(4096, j["last"] - base + 1))
            for h in got:
                if h["address"] < base + off:
                    continue
                j["hits"].append(h)
                j["total"] += 1
                j["cur"] = h["address"] + h["length"]
                if len(j["hits"]) >= j["max"]:
                    j["state"] = 4
                    return
            j["cur"] = base + 4096
        j["state"] = 2


def _mem():
    a = bytearray(4096)
    a[100:105] = b"Hello"
    a[4090:4096] = b"Hello "[:6]
    b = bytearray(4096)
    b[0:1] = b"!"
    b[200:205] = b"hello"
    return {0x400: bytes(a), 0x401: bytes(b), 0x80000: bytes(a)}


@pytest.mark.asyncio
async def test_find_on_machine_collects_and_goes_on():
    dev = FakeDevice(_mem())
    r = await memfind.find_on_machine(dev, make_spec("hello", ignore_case=True), 0, 0, 64)
    assert [h["address"] for h in r["matches"]] == [0x400064, 0x400FFA, 0x4010C8, 0x80000064, 0x80000FFA]
    assert r["stopped"] == "done" and r["matches"][0]["owner"]["module"] == "TEST"
    dev = FakeDevice({0x10: b"ab" * 2048})
    r = await memfind.find_on_machine(dev, make_spec("ab"), 0, 0, 150)   # more than the device holds at once
    assert len(r["matches"]) == 150 and r["stopped"] == "enough" and 4 in dev.asked and dev.job["state"] == 3
    assert r["matches"][149]["address"] == 0x10000 + 298


@pytest.mark.asyncio
async def test_find_on_machine_time_and_busy():
    class Slow(FakeDevice):
        def _slice(self):
            pass
    dev = Slow(_mem())
    r = await memfind.find_on_machine(dev, make_spec("zz"), 0, 0, 5, timeout_s=0.2)
    assert r["stopped"] == "time" and dev.job["state"] == 3              # it was told to stop
    dev = FakeDevice(_mem())
    dev.job = {"state": 1, "cur": 0, "last": 0, "max": 1, "hits": [], "total": 0, "spec": make_spec("q")}
    r = await memfind.find_on_machine(dev, make_spec("Hello"), 0x400000, 0x1000, 5)   # one left running: stopped first
    assert [h["address"] for h in r["matches"]] == [0x400064, 0x400FFA] and dev.asked[:3] == [0, 2, 0]


@pytest.mark.asyncio
async def test_find_by_reading():
    mem = bytearray(0x110000)
    mem[0xB8000:0xB8005] = b"READY"
    mem[0x3FFE:0x4003] = b"ready"                                       # across two pieces
    mem[0x9000:0x9005] = b"Ready"

    async def read(addr, n):
        return bytes(mem[addr:addr + n])

    r = await memfind.find_by_reading(read, make_spec("ready", ignore_case=True), 0, 0x100000, 64, chunk=0x4000)
    assert [h["address"] for h in r["matches"]] == [0x3FFE, 0x9000, 0xB8000] and r["stopped"] == "done"
    r = await memfind.find_by_reading(read, make_spec(r"[Rr]ea+dy", "regex"), 0, 0x100000, 2, chunk=0x4000)
    assert [h["address"] for h in r["matches"]] == [0x3FFE, 0x9000] and r["stopped"] == "enough"
    assert r["state"]["next"] == 0x9005
