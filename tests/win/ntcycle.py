"""
Restart a Windows NT machine again and again through COMRADE and see that it comes back each time: the
service asked to restart, the kernel driver asked how it stands all through the shutdown and the start
(as a bridge that watches would), the service back on the line.

    python tests/win/ntcycle.py HOST:PORT [TIMES] [--settle SECONDS]
"""

import asyncio
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent.parent))
from comrade import protocol                                     # noqa: E402
from comrade.connection import ConnectionManager                 # noqa: E402
from comrade.protocol import Op                                  # noqa: E402


def mode(cm):
    return ((cm.hello or {}).get("windows") or {}).get("mode")


async def info(cm, timeout=1.0):
    try:
        return protocol.unpack_nt_info((await cm.request(Op.NT_INFO, timeout=timeout, _liveness=True))[1])
    except (TimeoutError, asyncio.TimeoutError, protocol.DosError, protocol.ProtocolError):
        return None
    except (ConnectionError, OSError):
        await asyncio.sleep(0.5)
        try:
            await asyncio.wait_for(cm._connect_attempt(), 1.0)
        except Exception:                                       # noqa: BLE001
            pass
        return None


async def main():
    host, port = sys.argv[1].rsplit(":", 1)
    times = int(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2].isdigit() else 5
    settle = float(sys.argv[sys.argv.index("--settle") + 1]) if "--settle" in sys.argv else 30.0
    cm = ConnectionManager(op_timeout=20)
    await cm.start(lambda: asyncio.open_connection(host, int(port)))
    await asyncio.wait_for(cm.connected.wait(), 120)
    good = 0
    for n in range(1, times + 1):
        t0 = time.monotonic()
        while time.monotonic() - t0 < 600:                      # the service on the line, and Windows settled
            i = await info(cm, 5.0)
            if mode(cm) == "nt" and i and i["service_attached"] and i["up_ms"] >= settle * 1000:
                break
            await asyncio.sleep(2.0)
        else:
            print(f"{n}: the service never came on the line", flush=True)
            break
        try:
            await cm.request(Op.REBOOT, b"", timeout=1.0, _liveness=True)
        except (TimeoutError, asyncio.TimeoutError, protocol.DosError, ConnectionError, OSError):
            pass
        t0, down, seen_down = time.monotonic(), None, False
        while time.monotonic() - t0 < 420:                      # asked all the way down, and up again
            i = await info(cm)
            if i and i.get("shutting_down"):
                seen_down = True
            if i and not i["service_attached"] and i["up_ms"] < 25000:
                down = round(time.monotonic() - t0, 1)
                break
            await asyncio.sleep(0.2)
        if down is None:
            i = await info(cm, 5.0)
            print(f"{n}: FAILED: no restart in 420 s; now: {i and {k: i[k] for k in ('service_attached', 'up_ms', 'shutting_down', 'modules')}}", flush=True)
            break
        good += 1
        print(f"{n}: restarted, the driver greeted after {down} s (it said 'shutting down' on the way: {seen_down})", flush=True)
    await cm.stop()
    print(f"{good} of {times} restarts came back", flush=True)
    return 0 if good == times else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
