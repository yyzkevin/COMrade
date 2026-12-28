#!/usr/bin/env python3
"""
probe.py - try COMRADE's Windows device by hand, over the agent's serial line.

    python3 tests/win/probe.py /run/com1.sock hello
    python3 tests/win/probe.py 127.0.0.1:7799 info
    ... keys 'win{Enter}'        typed with the agent's BIOS keyboard (DOS prompt)
    ... wkeys '{Alt+F}'          typed through the device (Windows)
    ... look out.png             the screen: text is printed, a picture is written to the file
    ... grab out.png             Windows' screen as GDI copies it (any display driver), with the time it took
    ... mouse X Y                the pointer to a pixel            ... mouse +DX +DY   by a distance (signs given)
    ... click [X Y] [left|right|middle] [double]
    ... drag X0 Y0 X1 Y1         with the left button
    ... peek ADDR LEN            memory by linear address (hex), as Windows' system VM has it
    ... poke ADDR HEX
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
            elif c == "grab":
                import time
                out = cmds.pop(0)
                t0 = time.monotonic()
                r = await w.picture()
                open(out, "wb").write(r["png"])
                print(f"grab: {r['width']}x{r['height']}, {r['bits']} bits, {time.monotonic() - t0:.2f} s ->", out)
            elif c == "mouse":
                a, b = cmds.pop(0), cmds.pop(0)
                if a[0] in "+-" or b[0] in "+-":
                    await w.move_by(int(a), int(b))
                else:
                    await w.move_to(int(a), int(b))
                print("mouse: sent")
            elif c == "click":
                at = [int(cmds.pop(0)), int(cmds.pop(0))] if cmds and cmds[0].isdigit() else [None, None]
                button = cmds.pop(0) if cmds and cmds[0] in windows.BUTTONS else "left"
                double = bool(cmds and cmds[0] == "double" and cmds.pop(0))
                await w.click(*at, button, double)
                print("click: sent")
            elif c == "drag":
                await w.drag(*(int(cmds.pop(0)) for _ in range(4)))
                print("drag: sent")
            elif c == "peek":
                addr, n = int(cmds.pop(0), 16), int(cmds.pop(0), 0)
                data = await w.peek(addr, n)
                for off in range(0, len(data), 16):
                    row = data[off:off + 16]
                    print(f"{addr + off:08X}  {row.hex(' '):<47}  {''.join(chr(v) if 32 <= v < 127 else '.' for v in row)}")
            elif c == "poke":
                addr, data = int(cmds.pop(0), 16), bytes.fromhex(cmds.pop(0))
                print("poke:", await w.poke(addr, data), "bytes")
            elif c == "dir":
                for e in await cm.list_dir(cmds.pop(0)):
                    print("  ", e)
            elif c == "read":
                r = await cm.read_file(cmds.pop(0))
                d = r[0] if isinstance(r, tuple) else r
                print(f"read: {len(d)} bytes, starts {bytes(d[:60])!r}")
            elif c == "write":
                path, text = cmds.pop(0), cmds.pop(0)
                print("write:", await cm.write_file(path, text.encode()))
            elif c == "screen":
                from comrade import screen
                print(screen.render(await cm.get_screen()).text)
            elif c == "sleep":
                await asyncio.sleep(float(cmds.pop(0)))
            elif c == "hook":                                   # the hook experiment (WIN_GRAB 10)
                import struct
                what = cmds.pop(0)
                if what == "on":                                # hook on <type> [next] [inst]: 5 CBT, 10 shell
                    typ = int(cmds.pop(0))
                    nxt = int(cmds.pop(0)) if cmds and cmds[0].isdigit() else 1
                    imode = int(cmds.pop(0)) if cmds and cmds[0].isdigit() else 0
                    await cm.request(0x26, bytes([10, 1, typ, nxt, imode, 0]))
                elif what == "off":
                    await cm.request(0x26, bytes([10, 2, 0, 0, 0, 0]))
                elif what == "title":
                    await cm.request(0x26, bytes([10, 3]) + struct.pack("<H", int(cmds.pop(0), 16)) + b"\0\0")
                if what != "show":
                    await asyncio.sleep(1.5)
                _, p = await cm.request(0x26, bytes([10, 0]))
                err, job, typ, tlen, h, n, inst, cb = struct.unpack_from("<BBBBIIII", p, 1)
                print(f"hook: err {err} job {job} type {typ} handle {h:08x} calls {n} instance {inst:04x} callback {cb:08x}")
                if what == "title":
                    print("  title:", p[149:149 + tlen])
                if what in ("show", "off"):
                    for i in range(min(n, 16)):
                        k = (n - min(n, 16) + i) % 16
                        code, wp, lp = struct.unpack_from("<hHI", p, 21 + k * 8)
                        print(f"  code {code} wParam {wp:04x} lParam {lp:08x}")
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
