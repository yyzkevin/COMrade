"""
ntcheck.py - try COMRADE's Windows NT agent (COMRADNT, doc/NT.md) on a real or emulated machine, with the
bridge's own code.

Not a unit test: it needs a Windows NT 4, 2000 or XP machine with the agent installed
(`COMRADNT /install /COM1 /listen 2001`) and a way to its link from here. Run it once for each link:

    python tests/win/ntcheck.py HOST:PORT [--out DIR]       the agent's /listen port, or a serial line on a socket
                                                            (QEMU -serial tcp:..., ser2net)

It writes, reads back and hashes a file under C:\\comrade, lists C:\\, runs `ver`, stops a running `ping` with
Ctrl+C, reads the text screen, asks which Windows it is, takes the desktop's picture, moves the mouse, presses the
Windows key (and takes the picture again: the Start menu should be in it), and asks the kernel driver for physical
memory, kernel memory, memory that isn't there and a port. It changes nothing but its own files in C:\\comrade
and four spare bytes of the BIOS data area (40:F0).

--cad also presses Ctrl+Alt+Del and takes a picture: the logon or security dialog should be in it. Close it
yourself (Esc).
"""

from __future__ import annotations

import argparse
import asyncio
import os
import pathlib
import sys
import zlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent.parent))

from comrade import keymap, protocol, screen, server, windows     # noqa: E402
from comrade.connection import ConnectionManager                    # noqa: E402

KERNEL_BASES = (0x80400000, 0x804D7000, 0x80100000)     # where the kernel image starts: Windows 2000, XP, NT 4


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("endpoint", help="HOST:PORT of the agent's link")
    ap.add_argument("--out", default=".", help="where the pictures go")
    ap.add_argument("--cad", action="store_true", help="also press Ctrl+Alt+Del")
    args = ap.parse_args()
    host, _, port = args.endpoint.rpartition(":")
    out = pathlib.Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    results = []

    cm = ConnectionManager(op_timeout=25)
    await cm.start(lambda: asyncio.open_connection(host or "127.0.0.1", int(port)))
    try:
        await asyncio.wait_for(cm.connected.wait(), 40)
    except (asyncio.TimeoutError, TimeoutError):
        print("no agent answered on", args.endpoint)
        return 2
    print("HELLO", cm.hello)
    if ((cm.hello or {}).get("windows") or {}).get("mode") != "nt":
        print("this agent isn't the Windows NT one")
        return 2
    w = windows.Windows(cm)

    async def run(cmd: str, idle: int = 1500) -> str:
        return (await server._run_command(cm, cmd, 40.0, idle))["text"]

    async def files():
        blob = os.urandom(30000) + bytes(range(256)) * 100
        await cm.write_file("C:\\comrade\\t.bin", blob)
        back, _total, _eof = await cm.read_file("C:\\comrade\\t.bin")
        h = await cm.file_hash("C:\\comrade\\t.bin")
        assert back == blob and h["crc32"] == zlib.crc32(blob), "the file came back different"
        await cm.write_file("C:\\comrade\\a long name with spaces.txt", b"long names\r\n")
        names = [e["name"] for e in await cm.list_dir("C:\\comrade\\*.txt")]
        assert "a long name with spaces.txt" in names, names
        return f"{len(blob)} bytes written, read back and hashed; a long name listed"

    async def dirs():
        return sorted(e["name"] for e in await cm.list_dir("C:\\*.*"))

    async def ver():
        t = await run("ver")
        assert "Windows" in t, t
        return " ".join(t.split())

    async def ctrl_c():
        await run("cd \\comrade")
        await cm.send_keys(keymap.parse("ping -n 60 127.0.0.1{Enter}"))
        await asyncio.sleep(3)
        await cm.send_keys(keymap.parse("{Ctrl+C}"))
        await asyncio.sleep(2)
        t = await run("echo back-again")
        assert "back-again" in t and "Reply" not in t, t
        await asyncio.sleep(3)
        head = (await cm.read_console(0xFFFFFFFF, 0))["next_seq"]
        await asyncio.sleep(3)
        assert (await cm.read_console(0xFFFFFFFF, 0))["next_seq"] == head, "the program is still printing"
        assert "comrade" in (await run("cd")).lower(), "the shell isn't where it was"
        await run("cd \\")
        return "Ctrl+C ended the shell's program; the same shell answered, where it was"

    async def text_screen():
        v = screen.render(await cm.get_screen())
        assert "back-again" in v.text, v.text[-300:]
        return [line for line in v.text.split("\n") if line.strip()][-1][:60]

    async def info():
        i = await w.info()
        assert i["driver"], "the kernel driver isn't answering"
        return i

    async def picture(name: str):
        p = await w.picture()
        (out / name).write_bytes(p["png"])
        return f"{p['width']} x {p['height']}, {p['bits']} bits -> {out / name}"

    async def mouse():
        await w.move_to(200, 200)
        await w.move_by(5, 5)
        return "moved"

    async def keys():
        await w.type(windows.scancodes([("win",)]), delay_ms=0)
        await asyncio.sleep(2.5)
        r = await picture("afterkey.png")
        await w.type(windows.scancodes([("esc",)]), delay_ms=0)
        return r

    async def mem():
        date = await cm.mem_read(0xFFFF5, 8)
        await cm.mem_write(0x4F0, b"CMRD")
        assert await cm.mem_read(0x4F0, 4) == b"CMRD", "a write to physical memory didn't read back"
        return f"BIOS date {date!r}; a write read back"

    async def peek():
        for base in KERNEL_BASES:
            try:
                if await w.peek(base, 2) == b"MZ":
                    return f"the kernel's image at {base:#x}"
            except (protocol.DosError, windows.WindowsError):
                pass
        raise AssertionError("no kernel image at the usual addresses")

    async def nomem():
        try:
            await w.peek(0x00000010, 4)
        except (protocol.DosError, windows.WindowsError) as exc:
            return f"refused ({exc})"
        raise AssertionError("an address that isn't there was read")

    async def ports():
        await cm.io_out(0x70, 0x0E)
        return f"CMOS 0Eh reads {await cm.io_in(0x71):#04x}"

    async def cad():
        await w.type(windows.scancodes([("ctrl", "alt", "del")]), delay_ms=0)
        await asyncio.sleep(6)
        return await picture("after_cad.png")

    steps = [("files", files), ("dir C:\\", dirs), ("run ver", ver), ("Ctrl+C in the shell", ctrl_c),
             ("text screen", text_screen), ("win_info", info), ("picture", lambda: picture("screen.png")),
             ("mouse", mouse), ("keys", keys), ("physical memory", mem), ("kernel memory", peek),
             ("memory that isn't there", nomem), ("ports", ports), ("still answering", cm.ping)]
    if args.cad:
        steps.append(("Ctrl+Alt+Del", cad))
    for name, fn in steps:
        try:
            r = await asyncio.wait_for(fn(), 240)
            results.append(True)
            print("PASS", name, "|", str(r)[:260])
        except Exception as exc:  # noqa: BLE001 - every check reports, whatever went wrong
            results.append(False)
            print("FAIL", name, "|", type(exc).__name__, str(exc)[:260])
    await cm.stop()
    print(f"{args.endpoint}: {sum(results)} of {len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
