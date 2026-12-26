#!/usr/bin/env python3
"""
probe.py - try COMRADE's Windows device by hand, over the agent's serial line.

    python3 tests/win/probe.py /run/com1.sock hello
    python3 tests/win/probe.py 127.0.0.1:7799 info
    ... keys 'win{Enter}'        typed with the agent's BIOS keyboard (DOS prompt)
    ... wkeys '{Alt+F}'          typed through the device (Windows)
    ... look out.png             the screen: text is printed, a picture is written to the file
    ... mouse DX DY [left]       move the mouse; "left" clicks there
    ... regs                     the display's registers
    ... raw OP HEX               any request

Several commands can follow each other, e.g.:  hello info look /tmp/a.png
"""

import asyncio
import sys

sys.path.insert(0, __import__("os").path.join(__import__("os").path.dirname(__file__), "..", ".."))

from comrade import keymap, protocol, windows          # noqa: E402
from comrade.connection import ConnectionManager       # noqa: E402
from comrade.protocol import Op                        # noqa: E402


async def main(argv):
    where, cmds = argv[0], argv[1:]

    async def open_stream():
        if "/" in where:
            return await asyncio.open_unix_connection(where)
        host, _, port = where.rpartition(":")
        return await asyncio.open_connection(host, int(port))

    cm = ConnectionManager(op_timeout=15.0)
    await cm.start(open_stream)
    w = windows.Windows(cm)
    try:
        while cmds:
            c = cmds.pop(0)
            if c == "hello":
                print("hello:", await cm.probe())
            elif c == "info":
                print("info:", await w.info())
            elif c == "keys":
                pairs = keymap.parse(cmds.pop(0))
                print("keys:", await cm.type_pairs(pairs, 30.0))
            elif c == "wkeys":
                from comrade.screens import strokes
                print("wkeys:", await w.type(windows.scancodes(strokes.parse(cmds.pop(0)))))
            elif c == "regs":
                r = await w.registers()
                print("regs:", {k: (v.hex() if isinstance(v, bytes) else hex(v)) for k, v in r.items()})
                print("mode:", windows.mode(r))
            elif c == "look":
                out = cmds.pop(0)
                r = await w.look()
                m = r["mode"]
                print(f"look: {m.kind} {m.width}x{m.height}")
                if "lines" in r:
                    print("\n".join(r["lines"]))
                else:
                    open(out, "wb").write(r["png"])
                    print("  ->", out, len(r["png"]), "bytes")
            elif c == "mouse":
                dx, dy = int(cmds.pop(0)), int(cmds.pop(0))
                click = cmds and cmds[0] in ("left", "right", "middle") and cmds.pop(0)
                await w.mouse(dx, dy)
                if click:
                    await asyncio.sleep(0.3)
                    await w.mouse(0, 0, (click,))
                    await asyncio.sleep(0.1)
                    await w.mouse(0, 0)
                print("mouse: sent")
            elif c == "drain":                  # how long the device takes to pass on N mouse bytes
                import time
                n = int(cmds.pop(0))
                t0 = time.monotonic()
                _, p = await cm.request(Op.WIN_MOUSE, protocol.pack_win_mouse(bytes([0x08, 0, 0] * (n // 3))))
                while (await w.info())["mouse_waiting"]:
                    await asyncio.sleep(0.01)
                print(f"drain: {protocol.unpack_win_mouse(p)} bytes in {time.monotonic() - t0:.2f} s")
            elif c == "screen":
                from comrade import screen
                print(screen.render(await cm.get_screen()).text)
            elif c == "sleep":
                await asyncio.sleep(float(cmds.pop(0)))
            elif c == "raw":
                op, data = int(cmds.pop(0), 0), bytes.fromhex(cmds.pop(0))
                try:
                    rop, p = await cm.request(op, data)
                    print(f"raw: {rop:#x} {p.hex()}")
                except Exception as exc:                        # noqa: BLE001 -- shown, the next command goes on
                    print("raw: refused:", exc)
            else:
                print(__doc__)
                return 2
    finally:
        await cm.stop()
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(2)
    sys.exit(asyncio.run(main(sys.argv[1:])))
