"""
comrade.screens - a machine's screen channel: its picture, keyboard and mouse, reached from outside
the machine (an emulator's control socket, an X display, later an IP KVM). No agent is needed on it.

An endpoint is KIND:REST, e.g. 86box:/run/vm1.sock. KIND names a driver module below, imported only when it
is used. To add one, see doc/SCREEN.md ("Writing a driver") and base.py.
"""

from __future__ import annotations

import importlib

from .base import Screen, ScreenError      # noqa: F401 -- the public names

DRIVERS = {
    "86box": ("box86", "Box86"),
    "qemu": ("qemu", "Qemu"),
    "x11": ("x11", "X11"),
    "screen": ("plug", "Plug"),
}


def is_screen(endpoint: str) -> bool:
    kind, sep, _ = endpoint.strip().partition(":")
    return bool(sep) and kind.lower() in DRIVERS


def driver(kind: str) -> type[Screen]:
    mod, cls = DRIVERS[kind]
    return getattr(importlib.import_module("." + mod, __name__), cls)


def parse(endpoint: str) -> dict:
    """'86box:/run/vm1.sock' -> {"kind": "86box", ...}, the settings its driver is made with. ValueError if it
    can't be read. Never holds a password: a driver that logs in takes that from the environment."""
    kind, _, rest = endpoint.strip().partition(":")
    kind = kind.lower()
    if not rest:
        raise ValueError(f"can't read screen endpoint {endpoint!r}: use {driver(kind).usage}")
    return {**driver(kind).parse(rest), "kind": kind}


def show(spec: dict) -> str:
    return f"{spec['kind']}:{driver(spec['kind']).show(spec)}"


def make(spec: dict) -> Screen:
    return driver(spec["kind"])(spec)
