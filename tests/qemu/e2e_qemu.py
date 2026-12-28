#!/usr/bin/env python3
"""
e2e_qemu.py - end-to-end test of COMRADE in QEMU (serial, or TCP with --net).

QEMU bridges the guest COM1 to a host TCP socket (the serial stream); we connect
the bridge to it and drive the COMMAND.COM prompt: probe (HELLO), read the
screen, inject "DIR" + Enter and confirm it ran, and round-trip a file.
"""

import argparse
import asyncio
import logging
import sys

from comrade import keymap, screen
from comrade.connection import ConnectionManager, Listener


def within(seconds):
    """Loop for at most this long.  (A count of reads says nothing about time: over a fast link, with the core
    run from the card's interrupt, 200 reads take a fifth of a second and DOS has hardly begun to print.)"""
    import time
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        yield None


async def run(args):
    results = []

    def check(name, ok, detail=""):
        results.append((name, ok, detail))
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" - {detail}" if detail else ""),
              file=sys.stderr, flush=True)

    sock = f"tcp:127.0.0.1:{args.port},server,nowait"
    listener = None
    if args.net:
        # TCP over an emulated NE2000 (QEMU user networking: DHCP gives the guest
        # 10.0.2.15; the host is 10.0.2.2).  listen: QEMU forwards our port to
        # the agent's port 2001.  connect: we listen, the agent connects out.
        netdev = "user,id=n0"
        if args.net == "listen":
            netdev += f",hostfwd=tcp:127.0.0.1:{args.port}-:2001"
        else:
            listener = await Listener("127.0.0.1", args.port).start()   # the bridge's --listen
        data = ["-serial", "null", "-serial", f"file:{args.serial}",
                "-netdev", netdev, "-device", "ne2k_isa,netdev=n0,iobase=0x300,irq=10"]
    elif args.data_uart:
        # Data port on a non-COM1 UART, e.g. "iobase=0x3e8,irq=5": COM1 unused.
        data = ["-serial", "null", "-serial", f"file:{args.serial}",
                "-chardev", f"socket,id=data,host=127.0.0.1,port={args.port},server=on,wait=off",
                "-device", f"isa-serial,chardev=data,{args.data_uart}"]
    else:
        data = ["-serial", sock, "-serial", f"file:{args.serial}"]  # COM1 = data, COM2 = log
    qemu = await asyncio.create_subprocess_exec(
        "qemu-system-i386", "-m", "16", "-fda", args.img, "-boot", "a", *data,
        "-display", "none", "-monitor", "none", "-no-reboot",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )

    cm = ConnectionManager(op_timeout=6, chunk_max=512)

    async def open_stream():
        if listener is not None:
            return await listener.open_stream()
        last = None
        for _ in range(int(args.boot_timeout)):
            try:
                return await asyncio.open_connection("127.0.0.1", args.port)
            except OSError as exc:
                last = exc
                await asyncio.sleep(1.0)
        raise last or OSError("could not connect to QEMU serial socket")

    try:
        await cm.start(open_stream)

        # Probe until the resident agent answers (it boots a few seconds in).
        for _ in range(int(args.boot_timeout)):
            try:
                await cm.probe(timeout=3)
                if cm.connected.is_set():
                    break
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(1.0)

        check("HELLO (agent responds on serial)", cm.connected.is_set(), str(cm.hello))
        if not cm.connected.is_set():
            return results
        check("HELLO machine id",
              str((cm.hello or {}).get("machine", "")).startswith("COMRADE"),
              (cm.hello or {}).get("machine", ""))

        rtt = await cm.ping(timeout=4)
        check("PING round-trip", True, f"{rtt:.0f} ms")

        view = screen.render(await cm.get_screen())
        check("screen.read non-empty", bool(view.text.strip()),
              repr(view.text.split(chr(10))[0][:40]))

        # Drive the prompt: type DIR + Enter, confirm it ran (listing on screen).
        injected = await cm.send_keys(keymap.parse("dir{Enter}"))
        check("keys.send DIR{Enter}", injected == 4, f"injected {injected} pairs")
        await asyncio.sleep(2.5)
        after = screen.render(await cm.get_screen()).text.upper()
        check("program ran (DIR output on screen)",
              ("COMRADE" in after) or ("BYTES" in after) or ("<DIR>" in after),
              repr(" ".join(after.split())[-120:]))

        # File round-trip (out of band).
        payload = "hello from the serial bridge\r\n"
        written = await cm.write_file("A:\\BR.TXT", payload.encode("cp437"),
                                      mode="overwrite", timeout=12)
        data, total, eof = await cm.read_file("A:\\BR.TXT", timeout=12)
        check("file.write/read round-trip", data.decode("cp437") == payload,
              f"wrote {written}, read {len(data)}/{total}, eof={eof}")

        # A multi-KB chunked file write+read (proves out-of-band file I/O at size).
        big = ("".join(f"LINE {i:04d} " + "." * 40 + "\r\n" for i in range(1, 301))).encode("cp437")
        await cm.write_file("A:\\BIG.TXT", big, mode="overwrite", timeout=25)
        rb, rbt, _e = await cm.read_file("A:\\BIG.TXT", timeout=25)
        check("big file write+read integrity", rb == big, f"wrote {len(big)}, read {len(rb)}/{rbt}")

        # Whole-file CRC-32 (OP_FILE_HASH): the agent's C crc32 must match zlib's.
        import zlib
        fh = await cm.file_hash("A:\\BIG.TXT", timeout=25)
        check("file_hash CRC-32 matches zlib (agent C crc32 == Python)",
              fh["status"] == 0 and fh["length"] == len(big)
              and fh["crc32"] == (zlib.crc32(big) & 0xFFFFFFFF),
              f"agent crc={fh.get('crc32'):#010x} len={fh.get('length')} "
              f"zlib={zlib.crc32(big) & 0xFFFFFFFF:#010x}")

        # Direct disk->disk transfer with end-to-end verification (no model context).
        import tempfile, os as _os
        _dst = _os.path.join(tempfile.gettempdir(), "comrade_e2e_xfer.bin")
        xfer = await cm.read_file_to("A:\\BIG.TXT", _dst, timeout=25)
        with open(_dst, "rb") as _f:
            got = _f.read()
        try:
            _os.remove(_dst)
        except OSError:
            pass
        check("direct read_file_to (verified disk->disk transfer)",
              xfer.get("verified") is True and got == big,
              f"verified={xfer.get('verified')} bytes={xfer.get('bytes')} match={got == big}")

        # THE point of INT 29h: capture a fast multi-page scroll losslessly.
        # DIR /S of the seeded tree scrolls ~6 screens past the 80x25 window;
        # console.read must return every line, pulled live during the scroll.
        head0 = (await cm.read_console(0xFFFFFFFF, 0))["next_seq"]
        await cm.send_keys(keymap.parse("dir /s{Enter}"))
        collected = bytearray()
        seq = head0
        overflow = 0
        idle = 0
        for _ in within(60):
            chunk = await cm.read_console(seq, 1024)
            overflow |= chunk["overflow"]
            if chunk["data"]:
                collected += chunk["data"]
                seq = chunk["next_seq"]
                idle = 0
            else:
                idle += 1
                if idle >= 5:
                    break
                await asyncio.sleep(0.1)
        text = collected.decode("cp437", "replace")
        crashed = ("ivide error" in text) or ("halted" in text) or ("nvalid Op" in text)
        files_seen = text.count("FILE")
        check("console.read lossless multi-page scroll (dir /s)",
              (not crashed) and (not overflow) and files_seen >= 60
              and "Total files listed" in text,
              f"files={files_seen} bytes={len(collected)} overflow={overflow} crashed={crashed}")

        # Lossless capture of a single LARGE BLOCK write (INT 21h AH=40h, ~15 KB)
        # -- the path `type`/compilers use -- pulled live during the write.
        head1 = (await cm.read_console(0xFFFFFFFF, 0))["next_seq"]
        await cm.send_keys(keymap.parse("BIG40{Enter}"))
        blk = bytearray()
        seq = head1
        ov2 = 0
        idle = 0
        for _ in within(60):
            chunk = await cm.read_console(seq, 1024)
            ov2 |= chunk["overflow"]
            if chunk["data"]:
                blk += chunk["data"]
                seq = chunk["next_seq"]
                idle = 0
            else:
                idle += 1
                if idle >= 5:
                    break
                await asyncio.sleep(0.1)
        bt = blk.decode("cp437", "replace")
        check("console.read lossless large block write (15 KB AH=40h)",
              bt.count("BIG40 line") >= 300 and not ov2,
              f"lines={bt.count('BIG40 line')}/300 bytes={len(blk)} overflow={ov2}")

        # Long injected command (>15 keys exercises the deferred-key path, which
        # used to race the BIOS buffer read and crash the box).  `type` the 300-
        # line BIG.TXT written earlier and confirm lossless capture, no crash.
        head2 = (await cm.read_console(0xFFFFFFFF, 0))["next_seq"]
        await cm.send_keys(keymap.parse("type A:\\BIG.TXT{Enter}"))
        ty = bytearray()
        seq = head2
        ov3 = 0
        idle = 0
        for _ in within(90):
            chunk = await cm.read_console(seq, 1024)
            ov3 |= chunk["overflow"]
            if chunk["data"]:
                ty += chunk["data"]
                seq = chunk["next_seq"]
                idle = 0
            else:
                idle += 1
                if idle >= 5:
                    break
                await asyncio.sleep(0.1)
        tyt = ty.decode("cp437", "replace")
        check("long injected command (type, deferred keys) captured losslessly",
              tyt.count("LINE ") >= 300 and not ov3 and "ivide" not in tyt,
              f"lines={tyt.count('LINE ')}/300 bytes={len(ty)} overflow={ov3}")

        # Out-of-band directory listing (INT 21h find-first/next + DTA swap) --
        # no console, no keystrokes.
        root = await cm.list_dir("A:\\*.*")
        rootnames = {e["name"] for e in root}
        check("dir_list root (out of band)",
              "COMRADE.EXE" in rootnames and "AUTOEXEC.BAT" in rootnames
              and any(e["is_dir"] and e["name"] == "SUB1" for e in root),
              f"{len(root)} entries incl {sorted(rootnames)[:5]}")
        sub = await cm.list_dir("A:\\SUB1\\*.*")
        subfiles = [e for e in sub if not e["is_dir"]]
        check("dir_list subdir entries + sizes",
              len(subfiles) >= 18 and all(e["size"] == 1 for e in subfiles),
              f"SUB1: {len(subfiles)} files, sizes ok")
        st = await cm.list_dir("A:\\COMRADE.EXE")          # exact name = stat
        check("file_stat exact file (out of band)",
              len(st) == 1 and st[0]["name"] == "COMRADE.EXE" and st[0]["size"] > 1000,
              f"{(st[0]['name'], st[0]['size'], st[0]['mtime']) if st else None}")

        # Out-of-band attribute edit (INT 21h AH=43h): set +hidden +readonly on
        # BR.TXT, confirm via dir_list, then clear -- no console / ATTRIB command.
        a0 = await cm.file_attr("A:\\BR.TXT")
        await cm.file_attr("A:\\BR.TXT", do_set=True, attr=(a0 | 0x03))   # +hidden +readonly
        e1 = {e["name"]: e for e in await cm.list_dir("A:\\BR.TXT")}.get("BR.TXT")
        set_ok = e1 is not None and e1["is_hidden"] and e1["is_readonly"]
        await cm.file_attr("A:\\BR.TXT", do_set=True, attr=(a0 & ~0x03))  # clear again
        e2 = {e["name"]: e for e in await cm.list_dir("A:\\BR.TXT")}.get("BR.TXT")
        cleared = e2 is not None and not e2["is_hidden"] and not e2["is_readonly"]
        check("file_setattr +hidden/+readonly then clear (out of band)",
              set_ok and cleared, f"set={set_ok} cleared={cleared} attr0=0x{a0:02X}")

        # Direct memory + I/O space (pure CPU ops, no DOS).
        mode = await cm.mem_read(0x449, 1)            # BIOS data 0040:0049 = video mode
        check("mem_read BIOS video mode byte (0040:0049)",
              mode[0] in (0x03, 0x07), f"mode=0x{mode[0]:02X}")
        await cm.mem_write(0x4F0, b"\xDE\xAD\xBE\xEF")  # 0040:00F0 inter-app scratch (safe)
        rb = await cm.mem_read(0x4F0, 4)
        check("mem_write/read round-trip (scratch 0040:00F0)",
              rb == b"\xDE\xAD\xBE\xEF", rb.hex())
        # The agent's own IRQ must be unmasked: on the master PIC (0x21) for IRQ
        # 2-7; for IRQ 8-15 on the slave PIC (0xA1) plus the cascade (IRQ2).
        irq = 10 if args.net else 4                  # net: the NE2000's IRQ (driver's setup)
        for prop in args.data_uart.split(","):
            if prop.startswith("irq="):
                irq = int(prop[4:])
        imr = await cm.io_in(0x21, 1)                 # master PIC interrupt mask register
        if irq < 8:
            ok = (imr & (1 << irq)) == 0
            detail = f"IMR=0x{imr:02X}, bit{irq}(IRQ{irq})={'SET' if imr & (1 << irq) else 'clear'}"
        else:
            simr = await cm.io_in(0xA1, 1)            # slave PIC interrupt mask register
            ok = (simr & (1 << (irq - 8))) == 0 and (imr & 0x04) == 0
            detail = f"IMR=0x{imr:02X} (cascade bit2), slave IMR=0x{simr:02X} bit{irq - 8}"
        check(f"io_in PIC mask shows the agent's IRQ{irq} unmasked (agent's own setup)",
              ok, detail)

        # Hardware keystroke injection: raw make/break scancodes via the 8042
        # controller (cmd 0xD2 -> a real INT 9), driving COMMAND.COM.
        hhead = (await cm.read_console(0xFFFFFFFF, 0))["next_seq"]
        await cm.send_keys_raw(keymap.to_scancodes("ver\r"))
        await asyncio.sleep(1.5)
        hv = bytearray()
        seq = hhead
        for _ in range(20):
            c = await cm.read_console(seq, 1024)
            if c["data"]:
                hv += c["data"]
                seq = c["next_seq"]
            else:
                break
        hvt = hv.decode("cp437", "replace")
        check("hardware keystroke injection (8042 0xD2) drives COMMAND.COM",
              ("Version" in hvt or "MS-DOS" in hvt), repr(hvt[-70:]))

        # Versioning: the running agent (booted from dist/COMRADE.EXE) reports the
        # same build version embedded in that binary -> check_update sees a match.
        from comrade.server import _exe_version
        running_ver = (cm.hello or {}).get("machine")
        dist_ver = _exe_version("dist/COMRADE.EXE")
        check("version: running agent matches its dist binary (check_update basis)",
              bool(running_ver) and running_ver == dist_ver
              and running_ver.startswith("COMRADE/"),
              f"running={running_ver} dist={dist_ver}")

        return results
    finally:
        try:
            qemu.terminate()
            await asyncio.wait_for(qemu.wait(), timeout=5)
        except Exception:
            try:
                qemu.kill()
            except Exception:
                pass
        await cm.stop()
        if listener is not None:
            await listener.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--img", required=True)
    ap.add_argument("--port", type=int, default=7799)
    ap.add_argument("--serial", default="serial.txt")
    ap.add_argument("--boot-timeout", type=float, default=25.0)
    ap.add_argument("--data-uart", default="",
                    help="put the data port on an extra QEMU isa-serial with these "
                         "properties (e.g. iobase=0x3e8,irq=5) instead of COM1")
    ap.add_argument("--net", default="", choices=["", "listen", "connect"],
                    help="TCP over an emulated NE2000 instead of a serial port: "
                         "the agent listens (QEMU forwards --port), or connects "
                         "out to us on --port")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(relativeCreated)6.0f %(name)s %(message)s")
    results = asyncio.run(run(args))
    passed = sum(1 for _n, ok, _d in results if ok)
    total = len(results)
    print(f"\n==== {args.net or 'serial'} COMRADE QEMU e2e: {passed}/{total} passed ====",
          file=sys.stderr, flush=True)
    return 0 if (total > 0 and passed == total) else 1


if __name__ == "__main__":
    raise SystemExit(main())
