#!/usr/bin/env python3
"""
Stand-alone KVM->VNC bridge (no MCP): open one KVM session and mirror it as a VNC
server so you can watch and interact with a VNC viewer. Because the Avocent is
single-path, this holds the one session and re-serves it — you (and, if you also
run the MCP against the same target, the agent) share this bridge instead of
fighting over the appliance.

    python examples/vnc_bridge.py --host 192.168.86.11 --user Spark \
        --password Spark123 --index 3 --port 5900
    # then: vncviewer 127.0.0.1:5900

Bind is 127.0.0.1 by default (RFB 'None' auth is unauthenticated — tunnel it, or
--bind 0.0.0.0 only on a trusted network). Needs numpy.
"""
import argparse
import time

from comrade.kvm.session import KVMSession
from comrade.kvm.vncserver import VNCServer


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", required=True)
    ap.add_argument("--user", required=True)
    ap.add_argument("--password", required=True)
    ap.add_argument("--index", type=int, default=0)
    ap.add_argument("--port", type=int, default=5900)
    ap.add_argument("--bind", default="127.0.0.1")
    args = ap.parse_args()

    s = KVMSession(args.host, args.user, args.password, args.index,
                   idle_timeout=86400)          # keep alive while the viewer watches
    srv = VNCServer(s, bind=args.bind, port=args.port).start()
    print(f"[vnc] serving KVM target {args.index} on {args.bind}:{srv.port}")
    print(f"[vnc] connect a VNC viewer to {args.bind}:{srv.port} (Ctrl-C to stop)")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop(); s.close()
        print("[vnc] stopped")


if __name__ == "__main__":
    main()
