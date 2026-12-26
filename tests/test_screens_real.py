"""
The screen channel on real emulators, each tried only where it is installed: QEMU by both its monitors, DOSBox-X on
an X display, 86Box by its automation socket (COMRADE_TEST_86BOX names the endpoint of one that has booted
echo_boot_sector(), or stands at any text screen).
"""

import asyncio
import os
import shutil
import subprocess
import time

import pytest

from comrade import server
from comrade.screens import look as look_mod

have = shutil.which


def echo_boot_sector() -> bytes:
    """A floppy that shows what is typed (INT 16h, INT 10h, again); ~ goes to graphics mode 13h."""
    code = bytes.fromhex("b400cd163c7e7507b81300cd10ebf1b40ebb0700cd10ebe8")
    return (code.ljust(510, b"\0") + b"\x55\xaa").ljust(1440 * 1024, b"\0")


def text_of(out) -> str:
    return out[0].text


async def on(endpoint, do):
    server.MACHINES.clear()
    server.MACHINES["vm"] = server.parse_endpoint(endpoint)
    async with server._lifespan(server.mcp):
        try:
            for _ in range(60):
                st = (await server.dos_status())["screen"]
                if st.get("answers"):
                    break
                await asyncio.sleep(0.5)
            assert st["answers"], st
            await do()
        finally:
            server.MACHINES.clear()


@pytest.mark.skipif(not have("qemu-system-i386") or not have("tesseract"), reason="needs QEMU and tesseract")
@pytest.mark.parametrize("kind", ["monitor", "qmp"])
async def test_qemu(tmp_path, kind):
    (tmp_path / "boot.img").write_bytes(echo_boot_sector())
    vm = subprocess.Popen(["qemu-system-i386", "-display", "none", "-m", "16", "-boot", "a", "-net", "none",
                           "-drive", f"file={tmp_path}/boot.img,format=raw,if=floppy", "-usb", "-device", "usb-tablet",
                           f"-{kind}", f"unix:{tmp_path}/s,server=on,wait=off"])

    async def do():
        out = await server.screen_step(until="Booting from Floppy", seconds=60)
        assert "is there" in text_of(out), text_of(out)
        out = await server.screen_step(text="\nHELLO Screen (channel): 'works' {again}", until="hello screen", seconds=20, words=True)
        assert "is there" in text_of(out) and out[1].type == "image", text_of(out)
        out = await server.screen_step(until="works", seconds=20, words=True)
        assert "is there" in text_of(out) and "again" in text_of(out), text_of(out)
        out = await server.screen_step(keys="{Enter}{F1}", still=0.5)
        assert "settled" in text_of(out) or "nothing changed" in text_of(out)
        if kind == "qmp":
            out = await asyncio.gather(server.screen_step(until="change", seconds=10), _tap())
            assert "changed" in text_of(out[0]), text_of(out[0])
            await server.mouse_move(x=10, y=10)
        else:
            with pytest.raises(look_mod.ScreenError, match="QMP"):
                await server.key_down(key="a")

    async def _tap():
        await asyncio.sleep(1)
        for k in "xyz":
            await server.key_down(key=k)
            await server.key_up(key=k)
    try:
        await on(f"qemu:{tmp_path}/s", do)
    finally:
        vm.kill()
        vm.wait()


@pytest.mark.skipif(not all(map(have, ("dosbox-x", "Xvfb", "xdotool", "import", "tesseract"))),
                    reason="needs DOSBox-X, Xvfb, xdotool, ImageMagick and tesseract")
async def test_dosbox_x(tmp_path):
    n = next(n for n in range(60, 90) if not os.path.exists(f"/tmp/.X11-unix/X{n}"))
    x = subprocess.Popen(["Xvfb", f":{n}", "-screen", "0", "1024x768x24"])
    while not os.path.exists(f"/tmp/.X11-unix/X{n}"):
        time.sleep(0.1)
    db = subprocess.Popen(["dosbox-x", "-defaultconf", "-nomenu", "-fastlaunch", "-set", "sdl output=surface"], cwd=tmp_path,
                          env={**os.environ, "DISPLAY": f":{n}", "SDL_AUDIODRIVER": "dummy", "HOME": str(tmp_path)},
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    async def do():
        out = await server.screen_step(until="settle", still=2, seconds=60)
        assert "settled" in text_of(out) or "nothing changed" in text_of(out)
        out = await server.screen_step(text="CLS\nECHO Typed: Hello, \"Screen Channel\"\n", until="command|hello, \"screen", seconds=30, words=True)
        assert "is there" in text_of(out), text_of(out)
        out = await server.screen_step(text="CLS\n", gone="hello, \"screen", seconds=20)
        assert "is gone" in text_of(out), text_of(out)
        await server.key_down(key="b")
        await asyncio.sleep(0.2)
        await server.key_up(key="b")
        await server.mouse_click(x=100, y=100)
        assert (await server.screenshot())[0].type == "image"
    try:
        await on(f"x11::{n}/dosbox", do)
    finally:
        for p in (db, x):
            p.kill()
            p.wait()


@pytest.mark.skipif("COMRADE_TEST_86BOX" not in os.environ, reason="needs COMRADE_TEST_86BOX, a running 86Box's endpoint")
async def test_86box():
    async def do():
        out = await server.screen_step(text="Hello, (86Box) \\ World", until="hello, (86box) \\ world", seconds=30)
        assert "is there" in text_of(out) and "Text screen" in text_of(out), text_of(out)
        out = await server.screen_step(picture=True, fast=True)
        assert out[1].type == "image"
        out = await server.screen_step(text="~", until="change", seconds=20)        # text to graphics
        assert "changed" in text_of(out) and out[1].type == "image", text_of(out)
        await server.mouse_move(x=5, y=5, relative=True)
    await on(os.environ["COMRADE_TEST_86BOX"], do)
