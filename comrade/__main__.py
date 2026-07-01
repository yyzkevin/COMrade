"""
comrade entry point - MCP stdio server bridged to a DOS serial agent.

Real hardware (DOS box on a serial cable / USB-serial):
    python3 -m comrade --serial /dev/ttyUSB0 --baud 115200
QEMU (guest COM port bridged to a host socket):
    python3 -m comrade --tcp 127.0.0.1:7777

Register with Claude Code:
    claude mcp add comrade -- python3 -m comrade --serial /dev/ttyUSB0
"""

from __future__ import annotations

import argparse
import logging
import sys

from . import server


def main() -> int:
    ap = argparse.ArgumentParser(
        description="MCP bridge to a retro machine over a serial COMrade agent "
                    "and/or an Avocent DSR KVM. Configure either or both.")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--serial", metavar="DEVICE",
                   help="serial device to the DOS box, e.g. /dev/ttyUSB0 or COM3")
    g.add_argument("--tcp", metavar="HOST:PORT",
                   help="TCP socket carrying the serial stream (QEMU -serial tcp:...)")
    ap.add_argument("--baud", type=int, default=115200, help="serial baud (default 115200)")
    ap.add_argument("--op-timeout", type=float, default=8.0)
    ap.add_argument("--chunk-max", type=int, default=1024)
    # KVM (Avocent DSR) link — optional; gives hardware keyboard/mouse + screen grab
    ap.add_argument("--kvm-host", metavar="IP", help="Avocent DSR appliance host")
    ap.add_argument("--kvm-user", help="KVM web username")
    ap.add_argument("--kvm-password", help="KVM web password")
    ap.add_argument("--kvm-index", type=int, default=0,
                    help="KVM target device index (see kvm_targets)")
    ap.add_argument("--kvm-idle-timeout", type=float, default=90.0,
                    help="seconds of inactivity before the KVM session is dropped")
    ap.add_argument("--log-level", default="INFO")
    args = ap.parse_args()

    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO),
                        stream=sys.stderr,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")

    if args.tcp:
        host, port = args.tcp.rsplit(":", 1)
        server.CONFIG.update(serial_enabled=True, transport="tcp",
                             host=host, port=int(port))
    elif args.serial:
        server.CONFIG.update(serial_enabled=True, transport="serial",
                             device=args.serial, baud=args.baud)
    server.CONFIG.update(op_timeout=args.op_timeout, chunk_max=args.chunk_max)

    if args.kvm_host:
        if not (args.kvm_user and args.kvm_password):
            ap.error("--kvm-host also needs --kvm-user and --kvm-password")
        server.CONFIG.update(kvm_enabled=True, kvm_host=args.kvm_host,
                             kvm_user=args.kvm_user, kvm_password=args.kvm_password,
                             kvm_index=args.kvm_index,
                             kvm_idle_timeout=args.kvm_idle_timeout)

    if not (server.CONFIG["serial_enabled"] or server.CONFIG["kvm_enabled"]):
        logging.getLogger("comrade").info(
            "no link configured at startup; use the serial_connect / kvm_connect "
            "tools (and list_serial_ports / kvm_targets) to wire one up at runtime")

    server.mcp.run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
