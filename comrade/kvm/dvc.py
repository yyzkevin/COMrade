"""
dsr.dvc — Dambrackas Video Compression (DVC15, 15-bit) decoder, pure Python.

Reverse-engineered from the Avocent viewer's PacketVideoDVC.java. Decodes the
appliance's video packets into an RGB framebuffer. See docs/DVC15_DECODE.md.

Pixel = RGB555 (bit15 = literal-pixel flag, stripped). Commands are byte-packed:
  b0 & 0x80         -> MP : literal 15-bit pixel (2 bytes), write 1 px
  else b0 & 0xE0:
    0x00 NC  skip count px (keep previous-frame pixels)
    0x20 CL  copy-left run (fill from pixel to the left)
    0x40 CA  copy-above (copy from row y-1)
    0x60 MS  unused in DVC15
count = consecutive same-top-3-bit bytes, low-5-bits each, little-endian, raw.

The decoder keeps a persistent framebuffer (frames are deltas) and a pixel cursor
+ pending state that survive across packets (a frame spans many packets).
"""
from __future__ import annotations

import struct

NONE, MP, MS, NC, CL, CA = 0, 1, 2, 3, 4, 5

# AVSP video sub-type @ byte 5
SUB_AVC, SUB_DVC15, SUB_DVC7, SUB_STOP = 0x80, 0x81, 0x82, 0x85


def rgb555(p: int) -> tuple[int, int, int]:
    return (((p >> 10) & 0x1F) << 3, ((p >> 5) & 0x1F) << 3, (p & 0x1F) << 3)


class DVC15Decoder:
    """Stateful DVC15 decoder. Feed raw AVSP video packets (full bytes incl the
    8-byte header) via feed_packet(); read .fb (list of (r,g,b)) any time."""

    def __init__(self, width: int = 0, height: int = 0):
        self.width = width
        self.height = height
        self.fb: list[tuple[int, int, int]] = []
        self.cur = 0
        # pending cross-packet state
        self._pend_cmd = NONE
        self._pend_val = 0
        self._pend_cnt = 0
        self._pend_mp_hi = None        # first MP byte awaiting its second
        self.frames_completed = 0
        if width and height:
            self._alloc()

    def _alloc(self):
        self.fb = [(0, 0, 0)] * (self.width * self.height)

    # --- framebuffer ops ---
    def _write_px(self, p15: int):
        if 0 <= self.cur < len(self.fb):
            self.fb[self.cur] = rgb555(p15)
        self.cur += 1

    def _copy_left(self, count: int):
        w, n, fb = self.width, len(self.fb), self.fb
        for _ in range(count):
            if self.cur >= n:
                self.cur += count  # past end; just advance conceptually
                return
            x = self.cur % w
            src = self.cur - 1 if x > 0 else self.cur - 1  # left neighbor (wraps to last px of prev row)
            if src < 0:
                src = 0
            fb[self.cur] = fb[src]
            self.cur += 1

    def _copy_above(self, count: int):
        w, n, fb = self.width, len(self.fb), self.fb
        for _ in range(count):
            if self.cur >= n:
                self.cur += count
                return
            src = self.cur - w
            if src >= 0:
                fb[self.cur] = fb[src]
            self.cur += 1

    # --- packet feed ---
    def feed_packet(self, pkt: bytes):
        """pkt = full AVSP packet bytes (8-byte header + payload)."""
        if len(pkt) < 20 or pkt[8:12] != b"\xde\xad\xbe\xef":
            return
        h = struct.unpack(">H", pkt[12:14])[0]
        w = struct.unpack(">H", pkt[14:16])[0]
        flag = pkt[16]
        if (w and w != self.width) or (h and h != self.height) or not self.fb:
            self.width, self.height = w, h
            self._alloc()
            self.cur = 0
            self._pend_cmd = NONE; self._pend_val = 0; self._pend_cnt = 0
            self._pend_mp_hi = None
        if flag & 0x01:                 # start of frame: reset cursor + pending
            self.cur = 0
            self._pend_cmd = NONE; self._pend_val = 0; self._pend_cnt = 0
            self._pend_mp_hi = None
        data = pkt
        off = 20
        L = len(pkt)

        def read_run(prefix, val, cnt):
            nonlocal off
            while off < L and cnt < 5 and (data[off] & 0xE0) == prefix:
                val |= (data[off] & 0x1F) << (cnt * 5)
                cnt += 1
                off += 1
            return val, cnt

        # resume a pending command that straddled the previous packet boundary
        if self._pend_mp_hi is not None:
            if off < L:
                b1 = data[off]; off += 1
                self._write_px((((self._pend_mp_hi & 0x7F) << 8) | b1) & 0x7FFF)
                self._pend_mp_hi = None
        elif self._pend_cmd in (NC, CL, CA):
            prefix = {NC: 0x00, CL: 0x20, CA: 0x40}[self._pend_cmd]
            val, cnt = read_run(prefix, self._pend_val, self._pend_cnt)
            if off < L or True:          # buffer end here means finalize at packet end anyway
                self._dispatch(self._pend_cmd, val)
                self._pend_cmd = NONE; self._pend_val = 0; self._pend_cnt = 0

        while off < L:
            b0 = data[off]
            if b0 & 0x80:                # MP literal
                off += 1
                if off >= L:
                    self._pend_mp_hi = b0
                    break
                b1 = data[off]; off += 1
                self._write_px((((b0 & 0x7F) << 8) | b1) & 0x7FFF)
                continue
            sel = b0 & 0xE0
            cmd = {0x00: NC, 0x20: CL, 0x40: CA, 0x60: MS}[sel]
            prefix = sel
            val, cnt = read_run(prefix, 0, 0)
            if off >= L and not (flag & 0x02):
                # ran off the end mid-run (not end-of-frame): carry to next packet
                self._pend_cmd = cmd; self._pend_val = val; self._pend_cnt = cnt
                break
            if cmd == MS:
                raise ValueError("DVC15 MS command (unsupported)")
            self._dispatch(cmd, val)

        if flag & 0x02:                  # end of frame
            self.frames_completed += 1

    def _dispatch(self, cmd: int, count: int):
        if cmd == NC:
            self.cur += count
        elif cmd == CL:
            self._copy_left(count)
        elif cmd == CA:
            self._copy_above(count)

    # --- output ---
    def to_np(self):
        """Current framebuffer as a numpy (H, W, 3) uint8 array — cheap for a
        realtime loop (no PNG encode)."""
        import numpy as np
        return np.array(self.fb, dtype=np.uint8).reshape(self.height, self.width, 3)

    def to_pil(self):
        from PIL import Image
        img = Image.new("RGB", (self.width, self.height))
        img.putdata(self.fb)
        return img
