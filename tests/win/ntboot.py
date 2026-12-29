"""
The NT agent's kernel driver as a boot driver, on a real Windows NT 4 / 2000 / XP, over its serial line:
the driver alone during Windows' start, the service taking the line over, a hold at the start, a stop.

    python tests/win/ntboot.py HOST:PORT [--crash] [--only-crash] [--settle SECONDS]

--settle: let Windows be up that long before it is asked to restart again (a slow machine asked to shut down
while it is still logging on can stay in that shutdown for good: Windows 2000 under an emulator did).

The machine is restarted (twice; three times with --crash, which also stops Windows on purpose: a blue
screen). COMRADNT must have been installed with /COM1 (and so its driver set to load at boot).
"""

import asyncio
import pathlib
import struct
import sys
import time
import zlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent.parent))
from comrade import protocol, server                             # noqa: E402
from comrade.connection import ConnectionManager                 # noqa: E402
from comrade.protocol import Op, Status                          # noqa: E402

results = []
KEY = "HKLM\\SYSTEM\\CurrentControlSet\\Services\\COMRADNT"


def check(name, ok, said=""):
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (": " + str(said) if said != "" else ""), flush=True)


def mode(cm):
    return ((cm.hello or {}).get("windows") or {}).get("mode")


async def ask(cm, op, payload=b"", timeout=20.0):
    return (await cm.request(op, payload, timeout=timeout, _liveness=True))[1]


async def ask_again(cm, op, payload=b"", tries=20):
    """ask(), across a line that went and is coming back."""
    for _ in range(tries):
        try:
            return await ask(cm, op, payload)
        except (ConnectionError, OSError):
            await asyncio.sleep(1.0)
    return await ask(cm, op, payload)


async def until(cm, want, seconds, also=None):
    """Wait for the machine's greeting to say a mode (and `also(hello)`); -> seconds it took, or None."""
    t0 = time.monotonic()
    while time.monotonic() - t0 < seconds:
        if mode(cm) == want and (also is None or also(cm.hello)):
            return round(time.monotonic() - t0, 1)
        await asyncio.sleep(0.05)
    return None


SETTLE = float(sys.argv[sys.argv.index("--settle") + 1]) if "--settle" in sys.argv else 0.0


async def restart(cm):
    """Have the machine restart, and forget who it said it was."""
    while SETTLE and mode(cm) == "nt":
        try:
            if protocol.unpack_nt_info(await ask(cm, Op.NT_INFO))["up_ms"] >= SETTLE * 1000:
                break
        except (TimeoutError, asyncio.TimeoutError, protocol.DosError):
            pass
        await asyncio.sleep(2.0)
    try:
        await cm.request(Op.REBOOT, b"", timeout=1.0, _liveness=True)
    except (TimeoutError, asyncio.TimeoutError, protocol.DosError, ConnectionError, OSError):
        pass                                        # (no answer comes; an emulator may go with the restart)
    cm.hello = dict(cm.hello or {}, windows={"mode": "restarting"})


async def fresh(cm, seconds):
    """Wait for the driver of a Windows that has just begun to start (the driver also greets alone while the
    Windows before it shuts down: that one has been up a long time). -> seconds it took, or None."""
    t0 = time.monotonic()
    while time.monotonic() - t0 < seconds:
        if mode(cm) == "nt-kernel":
            try:
                if protocol.unpack_nt_info(await ask(cm, Op.NT_INFO, timeout=0.5))["up_ms"] < 25000:
                    return round(time.monotonic() - t0, 1)
            except (TimeoutError, asyncio.TimeoutError, protocol.DosError, protocol.ProtocolError):
                pass
            except (ConnectionError, OSError):                  # the line itself went: an emulator started anew
                cm.hello = dict(cm.hello or {}, windows={"mode": "restarting"})
        await asyncio.sleep(0.2)
    return None


async def kernel_alone(cm, when):
    """What the driver answers by itself."""
    info = protocol.unpack_nt_info(await ask(cm, Op.NT_INFO))
    check(f"{when}: the driver tells how it stands", not info["service_attached"] and info["driver_has_serial"],
          {k: info[k] for k in ("version", "build", "up_ms", "modules", "serial_by_interrupt", "held", "stopped")})
    mods, start = [], 0
    while True:
        part, more = protocol.unpack_nt_mods(await ask(cm, Op.NT_MODS, protocol.pack_nt_mods(start)))
        mods += part
        start += len(part)
        if not more or not part:
            break
    names = [m["name"].lower() for m in mods]
    check(f"{when}: what the kernel has loaded", len(mods) >= 5 and "ntoskrnl.exe" in names[0] and "comradnt.sys" in names,
          f"{len(mods)} modules; the last: {', '.join(m['name'] for m in mods[-4:])}")
    kern = mods[0]
    p = await ask(cm, Op.WIN_PEEK, protocol.pack_win_peek(kern["base"], 2))
    check(f"{when}: the kernel's memory is read", p[:3] == b"\x00MZ", p[:3].hex())
    got = protocol.unpack_nt_reg_get(await ask(cm, Op.NT_REG, protocol.pack_nt_reg_get(KEY, "Start")))
    check(f"{when}: the registry is read (the driver is a boot driver)", got["value"] == 0, got)
    return info, mods


async def main():
    host, port = sys.argv[1].rsplit(":", 1)
    cm = ConnectionManager(op_timeout=20)
    await cm.start(lambda: asyncio.open_connection(host, int(port)))
    await asyncio.wait_for(cm.connected.wait(), 90)
    print(cm.hello["machine"], cm.hello.get("windows"), flush=True)
    if mode(cm) != "nt":
        check("the service answers to begin with", await until(cm, "nt", 240) is not None, cm.hello.get("windows"))
    info = protocol.unpack_nt_info(await ask(cm, Op.NT_INFO))
    print("before:", {k: info[k] for k in ("service_attached", "driver_has_serial", "serial_by_interrupt", "up_ms")}, flush=True)

    if "--only-crash" not in sys.argv:
        # 1. a restart: the driver alone, from the first moments
        t0 = time.monotonic()
        await restart(cm)
        took = await fresh(cm, 240)
        check("after a restart the kernel driver greets by itself", took is not None, {"seconds after the restart": took})
        if took is None:
            print(f"{sum(results)} of {len(results)} passed", flush=True)
            return 1
        info, mods = await kernel_alone(cm, "during Windows' start")
        early = len(mods)
        # a file, written and read back by the driver (only once the disk can be written; Windows may not be that far)
        mark = b"written by COMRADE's kernel driver %d\r\n" % int(time.time())
        for _ in range(40):
            if mode(cm) != "nt-kernel":
                break
            try:
                # (a write asked for while Windows is checking its disk waits until that is done, and the driver
                # answers nothing else meanwhile: be as patient)
                p = await ask(cm, Op.FILE_WRITE, protocol.pack_file_write("\\SystemRoot\\comrade_boot.txt", 1, 0, mark), 90.0)
            except (TimeoutError, asyncio.TimeoutError, ConnectionError, OSError):
                await asyncio.sleep(2.0)
                continue
            if p[0] == Status.OK:
                back = await ask(cm, Op.FILE_READ, protocol.pack_file_read("\\SystemRoot\\comrade_boot.txt", 0, 200))
                h = await ask(cm, Op.FILE_HASH, protocol.pack_file_hash("\\SystemRoot\\comrade_boot.txt"))
                check("the driver alone writes and reads a file", back[11:11 + len(mark)] == mark and
                      struct.unpack_from("<I", h, 5)[0] == zlib.crc32(mark), {"up_ms": protocol.unpack_nt_info(await ask(cm, Op.NT_INFO))["up_ms"]})
                break
            await asyncio.sleep(1.0)
        else:
            check("the driver alone writes and reads a file", False, "the disk never took a write while the driver was alone")
        took = await until(cm, "nt", 300)
        check("the service takes the line over when it starts", took is not None, {"seconds": round(time.monotonic() - t0, 1)})
        info = protocol.unpack_nt_info(await ask(cm, Op.NT_INFO))
        check("through the service the driver says the same", info["service_attached"] and info["driver_has_serial"],
              {"by_interrupt": info["serial_by_interrupt"], "modules": info["modules"], "early": early, "lost": info["bytes_lost"]})
        blob = bytes((i * 7 + (i >> 8)) & 0xFF for i in range(60000))
        t1 = time.monotonic()
        await cm.write_file("C:\\COMRADE_T.BIN", blob)
        h = await cm.file_hash("C:\\COMRADE_T.BIN")
        out = await server._run_command(cm, "ver", 20.0, 1500)
        lost = protocol.unpack_nt_info(await ask(cm, Op.NT_INFO))["bytes_lost"]
        check("60 KB over the driver's line arrive whole, and the shell answers", h["crc32"] == zlib.crc32(blob) and "Windows" in str(out) and lost == 0,
              {"seconds": round(time.monotonic() - t1, 1), "bytes_lost": lost})

        # 2. held at its start: the registry changed before anything later runs
        await restart(cm)
        t0, held = time.monotonic(), False
        while time.monotonic() - t0 < 240 and not held:
            try:
                held = protocol.unpack_nt_hold(await ask(cm, Op.NT_HOLD, b"\x01", 0.15))["held"]
            except (TimeoutError, asyncio.TimeoutError, protocol.DosError, protocol.ProtocolError):
                await asyncio.sleep(0.02)
            except (ConnectionError, OSError):
                # The line itself went (an emulator that is started anew for each restart): have it back at once,
                # not after the bridge's own patient wait - the driver listens for a quarter of a second.
                await asyncio.sleep(0.2)
                try:
                    await asyncio.wait_for(cm._connect_attempt(), 1.0)
                except Exception:                                   # noqa: BLE001
                    pass
            if not held and mode(cm) == "nt":
                await asyncio.sleep(0.2)
        check("Windows is caught and held at the driver's start", held, {"seconds after the restart": round(time.monotonic() - t0, 1)})
        if held:
            info, mods = await kernel_alone(cm, "held")
            check("held: only what the loader brought is there", info["up_ms"] < 5000 and len(mods) < early + 1, {"modules": len(mods), "up_ms": info["up_ms"]})
            t, d = protocol.reg_data("dword", int(time.time()) & 0xFFFF)
            key = KEY + "\\Parameters"
            st = await ask(cm, Op.NT_REG, protocol.pack_nt_reg_set(key, "TestMark", t, d))
            got = protocol.unpack_nt_reg_get(await ask(cm, Op.NT_REG, protocol.pack_nt_reg_get(key, "TestMark")))
            check("held: a registry value is set and read back", st == b"\x00" and got["value"] == struct.unpack("<I", d)[0], got)
            await asyncio.sleep(3.0)
            up = protocol.unpack_nt_info(await ask(cm, Op.NT_INFO))
            check("held: Windows stands still meanwhile", up["held"] and up["modules"] == len(mods), {"modules": up["modules"]})
            await ask(cm, Op.NT_HOLD, b"\x02")
            took = await until(cm, "nt", 300)
            check("let go, Windows starts and the service takes over", took is not None, {"seconds": took})
            if took is not None:
                got = protocol.unpack_nt_reg_get(await ask(cm, Op.NT_REG, protocol.pack_nt_reg_get(key, "TestMark")))
                check("what was set while held is there in the running Windows", got["value"] == struct.unpack("<I", d)[0], got)

    # 3. a stop
    if "--crash" in sys.argv and mode(cm) == "nt":
        cm.nt_stop = None
        try:
            await ask(cm, Op.NT_HOLD, b"\x09STOP", 0.5)
        except (TimeoutError, asyncio.TimeoutError, protocol.DosError):
            pass
        took = await until(cm, "nt-kernel", 60, lambda h: h["windows"].get("stopped"))
        check("a stop is told by the driver itself", took is not None and cm.nt_stop is not None, cm.nt_stop and cm.nt_stop["text"])
        if took is not None:
            info = protocol.unpack_nt_info(await ask(cm, Op.NT_INFO))
            check("inside the stop: its code and parameters", info["stopped"] and info["stop"]["code"] == 0xDEADDEAD, info.get("stop", {}).get("text"))
            part, _more = protocol.unpack_nt_mods(await ask(cm, Op.NT_MODS, protocol.pack_nt_mods(0)))
            p = await ask(cm, Op.WIN_PEEK, protocol.pack_win_peek(part[0]["base"], 2)) if part else b""
            q = await ask(cm, Op.WIN_PEEK, protocol.pack_win_peek(0x00001000, 2))
            r = await ask(cm, Op.NT_REG, protocol.pack_nt_reg_get(KEY, "Start"))
            io = await cm.io_in(0x3FD, 1) if hasattr(cm, "io_in") else None
            check("inside the stop: the modules as they were, memory that is there, and not what can't be had",
                  len(part) > 5 and p[:3] == b"\x00MZ" and q[:1] != b"\x00" and r[:1] == bytes([Status.ACCESS_DENIED]),
                  {"modules": len(part), "peek": p[:3].hex(), "low memory": q[:1].hex(), "registry": r[:1].hex(), "port 3FD": io})
            await asyncio.sleep(6.0)
            check("the stop is held while the host goes on asking", (await ask(cm, Op.NT_HOLD, b"\x00"))[2:3] == b"\x01")
            await restart(cm)
            took = await fresh(cm, 240)
            check("a restart asked for inside the stop restarts the machine", took is not None, {"seconds": took})
            took = await until(cm, "nt", 400)
            check("and Windows comes up again", took is not None, {"seconds": took})
            check("the bridge still knows of the stop", cm.nt_stop is not None and cm.nt_stop["code"] == 0xDEADDEAD)

    await cm.stop()
    print(f"{sum(results)} of {len(results)} passed", flush=True)
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
