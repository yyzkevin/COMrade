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
    ... wins                     Windows' top-level windows, front to back
    ... ctls HWND                what is inside window HWND (hex or decimal)
    ... net status | listen PORT | connect HOST:PORT [id=CODE] | stop | resume    the link through Windows' TCP/IP
    ... wait SECONDS STAGE...    a trigger: stages are  window:TEXT[:CLASS]  gone:TEXT[:CLASS]  control:TEXT[:CLASS]
    ... arm SECONDS STAGE...     only set the trigger (then, say: wkeys ... events 10)
    ... trig                     the trigger's state            ... disarm
    ... events SECONDS           print what the machine says unasked for that long
    ... raw OP HEX               any request

Several commands can follow each other, e.g.:  hello info look /tmp/a.png
"""

import asyncio
import os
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
    armed_at = __import__("time").monotonic()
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
            elif c == "find":                               # find <kind[,i][,w][,a]> <pattern> <start hex> <length hex, 0 = to the end> [max]
                from comrade import memfind
                kinds = cmds.pop(0).split(",")
                pat, start, length = cmds.pop(0), int(cmds.pop(0), 16), int(cmds.pop(0), 16)
                mx = int(cmds.pop(0)) if cmds and cmds[0].isdigit() else 64
                clk = __import__("time").monotonic
                t0 = clk()
                r = await w.mem_find(pat, kinds[0], start, length, "i" in kinds, "w" in kinds, max_matches=mx,
                                     timeout_s=float(os.environ.get("FIND_TIMEOUT", "120")), every_view="a" in kinds,
                                     whose=int(os.environ.get("FIND_SHOW", "12")))
                st = r["state"]
                print(f"find: {len(r['matches'])} places, {r['stopped']}, {clk() - t0:.2f} s; device "
                      f"{st.get('ms')} ms in {st.get('slices')} slices, {st.get('pages')} pages passed, "
                      f"{st.get('pages_there')} there ({st.get('pages_there', 0) / 256:.1f} MB), next "
                      f"{st.get('next', 0):08X}, gave up {st.get('gave_up')}, seen before {st.get('pages_seen_before')}")
                for h in r["matches"][:int(os.environ.get("FIND_SHOW", "12"))]:
                    m = memfind.show(h)
                    own = h.get("owner") or {}
                    print(f"  {m['address']} +{m['length']:<3} {m['text']!r:38} "
                          f"{('sel %04X %s' % (own['selector'], own.get('module') or '-')) if own.get('selector') else ''}")
            elif c == "findraw":                            # findraw <hex payload>: one WIN_FIND request
                _, p = await cm.request(0x2D, bytes.fromhex(cmds.pop(0)))
                print("findraw:", p.hex())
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
            elif c == "net":
                a = cmds.pop(0)
                if a == "status":
                    print("net:", await w.net_status())
                elif a == "stop":
                    print("net:", await w.net_stop())
                elif a == "resume":
                    print("net:", await w.net_start(wait_s=float(cmds.pop(0)) if cmds and cmds[0][:1].isdigit() else 8.0))
                elif a == "listen":
                    print("net:", await w.net_start(port=int(cmds.pop(0)), listen=True, wait_s=8.0))
                elif a == "connect":
                    host, _, port = cmds.pop(0).rpartition(":")
                    code = cmds.pop(0) if cmds and cmds[0].startswith("id=") else ""
                    print("net:", await w.net_start(port=int(port), host=host, pairing=code[3:], wait_s=15.0))
                else:
                    raise SystemExit("net status | listen PORT | connect HOST:PORT [id=CODE] | stop | resume")
            elif c == "wins":
                import time
                t0 = time.monotonic()
                ws = await w.windows()
                print(f"wins: {len(ws)} in {time.monotonic() - t0:.2f} s")
                for x in ws:
                    print(f"  {x['hwnd']:04X} {'V' if x['visible'] else '-'}{'E' if x['enabled'] else '-'}"
                          f"{'A' if x['active'] else '-'} {x['x']:5d},{x['y']:5d} {x['w']:4d}x{x['h']:<4d} "
                          f"{x['cls']!r:22} {x['title']!r}")
            elif c == "ctls":
                import time
                h = int(cmds.pop(0), 0)
                t0 = time.monotonic()
                cs = await w.controls(h)
                print(f"ctls: {len(cs)} in {time.monotonic() - t0:.2f} s")
                for x in cs:
                    print(f"  {x['hwnd']:04X} in {x['parent']:04X} id {x['id']:5d} {'V' if x['visible'] else '-'}"
                          f"{'E' if x['enabled'] else '-'} {x['x']:5d},{x['y']:5d} {x['w']:4d}x{x['h']:<4d} "
                          f"{x['cls']!r:18} {x['title']!r}")
            elif c in ("wait", "arm"):
                import time
                secs, stages = float(cmds.pop(0)), []
                kinds = {"window": "window", "gone": "window_gone", "control": "control"}
                while cmds and cmds[0].split(":")[0] in kinds:
                    k, _, rest = cmds.pop(0).partition(":")
                    text, _, cls = rest.partition(":")
                    stages.append({"kind": kinds[k], "text": text, "cls": cls})
                t0 = armed_at = time.monotonic()
                if c == "arm":                                  # only set it: "events" shows what it then says
                    _, p = await cm.request(Op.WIN_TRIG, protocol.pack_win_trig_arm(stages, int(secs * 1000)))
                    print("arm: status", p[0])
                else:
                    r = await w.wait_for(stages, secs)
                    print(f"wait: {r} after {time.monotonic() - t0:.3f} s here")
            elif c == "trig":
                print("trig:", await w.trigger_state())
            elif c == "disarm":
                await w.disarm()
                print("disarm: done")
            elif c == "events":
                import time
                end = time.monotonic() + float(cmds.pop(0))
                while time.monotonic() < end:
                    try:
                        op, p = await cm.next_event(end - time.monotonic())
                    except TimeoutError:
                        break
                    print(f"event: {op:#x} at {time.monotonic() - armed_at:.3f} s",
                          protocol.unpack_win_event(p) if op == Op.WIN_EVENT else p.hex())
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
