"""Unit tests for the KVM backend (keymap, DVC15 decoder, OCR) — no hardware."""
import io
import struct

import pytest

from comrade.kvm import keys
from comrade.kvm.avsp import USB
from comrade.kvm.dvc import DVC15Decoder, rgb555


# --- keymap (comrade.kvm.keys) ---

def test_literal_text_shift_and_symbols():
    ev = keys.parse("aB!")
    assert ev[0] == ([], USB["a"])                       # lowercase, no shift
    assert ev[1] == ([USB["LSHIFT"]], USB["b"])          # uppercase -> shift
    assert ev[2] == ([USB["LSHIFT"]], USB["1"])          # '!' == shift+1


def test_named_tokens():
    assert keys.parse("{Enter}{Esc}{F1}") == [
        ([], USB["ENTER"]), ([], USB["ESC"]), ([], USB["F1"])]


def test_modifier_combo_has_no_implied_shift():
    # 'C' in a token is a key name, not a shifted char
    assert keys.parse("{Ctrl+C}") == [([USB["LCTRL"]], USB["c"])]
    assert keys.parse("{Ctrl+Alt+Delete}") == [
        ([USB["LCTRL"], USB["LALT"]], USB["DELETE"])]


def test_newline_and_tab_map_to_keys():
    assert keys.parse("a\n\t") == [
        ([], USB["a"]), ([], USB["ENTER"]), ([], USB["TAB"])]


def test_caps_lock_compensation():
    # with Caps Lock on at the target, cases invert -> compensate to stay literal
    assert keys.parse("a", caps_on=True) == [([USB["LSHIFT"]], USB["a"])]
    assert keys.parse("A", caps_on=True) == [([], USB["a"])]


def test_resolve_one():
    assert keys.resolve_one("Up") == ([], USB["UP"])
    assert keys.resolve_one("Ctrl") == ([], USB["LCTRL"])
    assert keys.resolve_one("{Enter}") == ([], USB["ENTER"])


def test_unknown_token_raises():
    with pytest.raises(ValueError):
        keys.parse("{Nope}")


# --- DVC15 decoder (comrade.kvm.dvc) ---

def _dvc_packet(width, height, cmd_bytes, flag=0x03):
    """Build a full AVSP video packet: 8-byte header + deadbeef frame header."""
    body = (b"\xde\xad\xbe\xef"
            + struct.pack(">H", height) + struct.pack(">H", width)
            + bytes([flag, 0, 0, 0]) + cmd_bytes)
    # 8-byte AVSP header: 4-byte pattern, 2-byte type (0x0081 = DVC15), 2-byte length
    header = b"\x00\x00\x00\x00" + b"\x00\x81" + struct.pack(">H", 8 + len(body))
    return header + body


def test_dvc15_mp_cl_ca_nc():
    # 4x2 frame. Row0: MP red then copy-left x3 -> all red.
    # Row1: MP blue then copy-left x3 -> all blue.  (CL byte = 0x20 | count)
    red, blue = 0x7C00, 0x001F
    cmds = bytes([
        0x80 | (red >> 8), red & 0xFF,      # MP red  (pixel 0)
        0x20 | 3,                            # CL x3   (pixels 1-3)
        0x80 | (blue >> 8), blue & 0xFF,     # MP blue (pixel 4)
        0x20 | 3,                            # CL x3   (pixels 5-7)
    ])
    dec = DVC15Decoder()
    dec.feed_packet(_dvc_packet(4, 2, cmds))
    assert (dec.width, dec.height) == (4, 2)
    assert dec.fb == [rgb555(red)] * 4 + [rgb555(blue)] * 4


def test_dvc15_copy_above_and_skip():
    # Row0: MP white x1 + CL x3 (white row). Row1: CA x2 (copy row0) + NC x2 (keep).
    white = 0x7FFF
    cmds = bytes([
        0x80 | (white >> 8), white & 0xFF,   # MP white (pixel 0)
        0x20 | 3,                            # CL x3    (pixels 1-3)
        0x40 | 2,                            # CA x2    (pixels 4-5 <- 0-1)
        0x00 | 2,                            # NC x2    (pixels 6-7 keep prev=black)
    ])
    dec = DVC15Decoder()
    dec.feed_packet(_dvc_packet(4, 2, cmds))
    assert dec.fb[:6] == [rgb555(white)] * 6
    assert dec.fb[6:] == [(0, 0, 0)] * 2     # NC left previous-frame (black)


def test_rgb555_channel_expansion():
    assert rgb555(0x7C00) == (248, 0, 0)     # pure red
    assert rgb555(0x03E0) == (0, 248, 0)     # pure green
    assert rgb555(0x001F) == (0, 0, 248)     # pure blue


# --- OCR (comrade.kvm.ocr) ---

def test_screen_ocr_roundtrip():
    pytest.importorskip("pytesseract")
    from PIL import Image, ImageDraw
    from comrade.kvm import ocr

    img = Image.new("RGB", (200, 40), "black")          # light-on-dark, console-style
    ImageDraw.Draw(img).text((6, 12), "HELLO DOS", fill="white")
    buf = io.BytesIO(); img.save(buf, "PNG")
    try:
        text = ocr.image_to_text(buf.getvalue(), psm=7, scale=4)
    except RuntimeError as exc:                          # tesseract binary absent
        pytest.skip(str(exc))
    assert "HELLO" in text.upper()
