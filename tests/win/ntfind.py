"""
The NT agent's memory search (WIN_FIND) and its network link by command (WIN_NET), on a real Windows
NT 4 / 2000 / XP. Run it over the link that is to stay: the serial line.

    python tests/win/ntfind.py HOST:PORT [--tcp HOST:PORT] [--dial ADDRESS:PORT]

--tcp: where the machine's /listen port is reached from here (it is stopped and begun again, and tried).
--dial: an address of this host as the machine sees it and a free port here: the machine is told to
        connect to it, and its greeting is waited for.
"""

import asyncio
import pathlib
import random
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent.parent))
from comrade import windows                                      # noqa: E402
from comrade.connection import ConnectionManager                 # noqa: E402

results = []


def check(name, ok, said=""):
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (": " + str(said) if said != "" else ""), flush=True)


def arg(name):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else None


async def greets(host, port, seconds=6.0) -> bool:
    """Does a COMRADE answer there? (Its HELLO comes by itself.)"""
    try:
        r, wr = await asyncio.wait_for(asyncio.open_connection(host, port), seconds)
    except (OSError, asyncio.TimeoutError):
        return False
    try:
        data = await asyncio.wait_for(r.read(64), seconds)
        return b"COMRADNT" in data or (len(data) > 8 and data[0] == 0xAB)
    except (OSError, asyncio.TimeoutError):
        return False
    finally:
        wr.close()


async def main():
    host, port = sys.argv[1].rsplit(":", 1)
    cm = ConnectionManager(op_timeout=25)
    await cm.start(lambda: asyncio.open_connection(host, int(port)))
    await asyncio.wait_for(cm.connected.wait(), 60)
    w = windows.Windows(cm)
    print(cm.hello["machine"], cm.hello.get("windows"), flush=True)

    # ---- the search ----
    needle = "COMRADE-NEEDLE-%08X" % random.getrandbits(32)
    await cm.write_file("C:\\NEEDLE.TXT", (needle + "\r\n").encode() * 3)
    await cm.file_hash("C:\\NEEDLE.TXT")                         # read back: it is in the file cache now
    t0 = time.monotonic()
    got = await w.mem_find(needle, timeout_s=180)
    st = got["state"]
    check("a text just written to a file is found in the system's memory",
          got["stopped"] == "done" and len(got["matches"]) >= 1 and all(m["address"] >= 0x80000000 for m in got["matches"]),
          {"places": [hex(m["address"]) for m in got["matches"][:6]], "seconds": got["seconds"],
           "mb": round(st["pages_there"] * 4096 / 1048576, 1), "seen_before": st["pages_seen_before"],
           "slices": st["slices"], "gave_up": st["gave_up"]})
    full = time.monotonic() - t0
    got = await w.mem_find("This program cannot be run in DOS mode", max_matches=6, timeout_s=120)
    owners = [(hex(m["address"]), (m.get("owner") or {}).get("module", "")) for m in got["matches"]]
    check("the images' own text is found, and whose each place is", len(got["matches"]) == 6 and any(o[1] for o in owners), owners)
    got = await w.mem_find(r"COMRADE-NEEDLE-[0-9A-F]{8}\r\n", kind="regex", timeout_s=180)
    check("a regular expression finds it too", got["stopped"] == "done" and len(got["matches"]) >= 1,
          {"places": len(got["matches"]), "seconds": got["seconds"], "gave_up": got["state"]["gave_up"]})
    got = await w.mem_find(needle[:10], ignore_case=True, wide=True, start=0x80000000, length=0x01000000, timeout_s=60)
    check("a range alone is searched", got["stopped"] == "done" and got["state"]["last"] == 0x80FFFFFF,
          {"places": len(got["matches"]), "seconds": got["seconds"]})
    rtt = await cm.ping()
    check("the agent answers after it searched", rtt >= 0, {"ping": round(rtt, 1), "whole search s": round(full, 1)})

    # ---- the network link by command ----
    st = await w.net_status()
    print("network:", st, flush=True)
    tcp, dial = arg("--tcp"), arg("--dial")
    if tcp:
        th, tp = tcp.rsplit(":", 1)
        was = (st["how"], st["mode"], st["state"])
        check("the command line's link listens", st["how"] == "command line" and st["mode"] == "listen" and
              await greets(th, int(tp)), was)
        st = await w.net_stop()
        await asyncio.sleep(1.0)
        check("stopped by a command: nobody answers on the port", st["state_code"] == 8 and not await greets(th, int(tp), 3.0), st["state"])
        if dial:
            dh, dp = dial.rsplit(":", 1)
            seen = asyncio.Event()
            said = {}

            async def caller(r, wr):
                try:
                    said["data"] = await asyncio.wait_for(r.read(64), 8)
                except (OSError, asyncio.TimeoutError):
                    said["data"] = b""
                seen.set()
                wr.close()
            srv = await asyncio.start_server(caller, "0.0.0.0", int(dp))
            st = await w.net_start(port=int(dp), host=dh, pairing="TEST42", wait_s=15)
            try:
                await asyncio.wait_for(seen.wait(), 20)
            except asyncio.TimeoutError:
                pass
            srv.close()
            check("told to connect, it dials out and says who it is",
                  said.get("data", b"").startswith(b"SYSLOP TEST42 LINK comrade\r\n") and st["how"] == "command", (st, said))
            st = await w.net_stop()
            check("and that link is ended again", st["state_code"] in (0, 8), st["state"])
        st = await w.net_start(wait_s=8)
        await asyncio.sleep(1.0)
        check("begun again as the command line said", st["how"] == "command line" and st["state_code"] in (4, 6) and
              await greets(th, int(tp)), st["state"])
    else:                                                        # no network to try it over: the states alone
        try:
            was = st["how"]
            if st["mode"]:
                st = await w.net_stop()
            a = await w.net_start(port=2002, listen=True, wait_s=5)
            b = await w.net_stop()
            c = await w.net_start(wait_s=5) if was == "command line" else None
            check("a listening link is begun and ended by command, and the command line's begun again",
                  a["how"] == "command" and a["state_code"] == 4 and a["port"] == 2002 and b["state_code"] in (0, 8)
                  and (c is None or (c["how"] == "command line" and c["state_code"] == 4)), (a["state"], b["state"], c and c["state"]))
        except windows.WindowsError as exc:
            check("a listening link is begun and ended by command, and the command line's begun again", False, exc)
    check("the serial link was left as it is", await cm.ping() >= 0)
    await cm.stop()
    print(f"{sum(results)} of {len(results)} passed", flush=True)
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
