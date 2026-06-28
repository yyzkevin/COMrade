import pytest

from comrade import keymap


def test_plain_text():
    assert keymap.parse("ab") == [(0x1E, ord("a")), (0x30, ord("b"))]


def test_uppercase_shares_scancode():
    assert keymap.parse("A") == [(0x1E, ord("A"))]


def test_named_keys():
    assert keymap.parse("{Enter}") == [(0x1C, 0x0D)]
    assert keymap.parse("{Esc}") == [(0x01, 0x1B)]
    assert keymap.parse("{Tab}") == [(0x0F, 0x09)]
    assert keymap.parse("{Up}{Down}{Left}{Right}") == [
        (0x48, 0x00), (0x50, 0x00), (0x4B, 0x00), (0x4D, 0x00)]
    assert keymap.parse("{F1}{F10}{F12}") == [(0x3B, 0x00), (0x44, 0x00), (0x86, 0x00)]


def test_ctrl_combos():
    assert keymap.parse("{Ctrl+C}") == [(0x2E, 0x03)]
    assert keymap.parse("^Z") == [(0x2C, 0x1A)]


def test_newline_becomes_enter():
    assert keymap.parse("x\n") == [(0x2D, ord("x")), (0x1C, 0x0D)]


def test_escaped_braces():
    assert keymap.parse("{{") == [(0x1A, ord("{"))]
    assert keymap.parse("}}") == [(0x1B, ord("}"))]


def test_command_line():
    pairs = keymap.parse("dir{Enter}")
    assert pairs[-1] == (0x1C, 0x0D)
    assert [a for _s, a in pairs[:3]] == [ord("d"), ord("i"), ord("r")]


def test_unknown_token_raises():
    with pytest.raises(keymap.KeyParseError):
        keymap.parse("{Wat}")
    with pytest.raises(keymap.KeyParseError):
        keymap.parse("{unterminated")
