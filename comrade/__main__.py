"""
comrade entry point - MCP stdio server bridged to the DOS agent.

Real hardware (DOS box on a serial cable / USB-serial):
    python3 -m comrade --serial /dev/ttyUSB0 --baud 115200
QEMU (guest COM port bridged to a host socket), a serial terminal server, or
the agent on the network with COMRADE /listen PORT:
    python3 -m comrade --tcp 127.0.0.1:7777
The agent on the network with COMRADE /connect A.B.C.D:PORT (it dials us):
    python3 -m comrade --listen 2001
Several machines at once (every tool then takes machine=NAME):
    python3 -m comrade --machine pc110=serial:/dev/ttyUSB0@115200 --machine qemu=tcp:127.0.0.1:7777
A machine's screen, keyboard and mouse from outside, with or without the agent (doc/SCREEN.md):
    python3 -m comrade --machine vm=tcp:127.0.0.1:7777+86box:/run/vm.sock --machine setup=qemu:/run/q.mon

Register with Claude Code:
    claude mcp add comrade -- python3 -m comrade --serial /dev/ttyUSB0
"""

from __future__ import annotations

import argparse
import logging
import os
import sys

from . import server


def main() -> int:
    ap = argparse.ArgumentParser(description="MCP bridge to the COMRADE MS-DOS agent")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--serial", metavar="DEVICE",
                   help="serial device to the DOS box, e.g. /dev/ttyUSB0 or COM3")
    g.add_argument("--tcp", metavar="HOST:PORT",
                   help="connect to the agent over TCP: QEMU -serial tcp:..., a "
                        "serial terminal server, or COMRADE /listen PORT")
    g.add_argument("--listen", metavar="[HOST:]PORT",
                   help="wait for the agent to connect (COMRADE /connect A.B.C.D:PORT); "
                        "HOST defaults to all interfaces")
    ap.add_argument("--machine", action="append", default=[], metavar="NAME=ENDPOINT",
                    help="add a named machine (repeatable): NAME=tcp:HOST:PORT, "
                         "NAME=listen:[HOST:]PORT, NAME=rfc2217:HOST:PORT or NAME=serial:DEVICE[@BAUD]; a network endpoint and a "
                         "serial line joined with + are one machine with two routes (NAME=listen:2001+serial:/dev/ttyUSB0). "
                         "A screen channel (86box:SOCKET, qemu:SOCKET, x11:DISPLAY/WINDOW, screen:SOCKET) goes alone or joined "
                         "with + to those. "
                         "More can be added at run time with machine_add.")
    ap.add_argument("--machines-from", metavar="COMMAND",
                    help="a command that prints the machines there are now, one NAME=ENDPOINT a line, for a host where they "
                         "come and go (emulators in a sandbox). It is run again when a tool needs to know, so a machine "
                         "started later is simply there. The link of such a machine is taken when a tool uses it and let go "
                         "when idle, so several sessions can share them.")
    ap.add_argument("--no-default-machine", action="store_true",
                    help="start with no machines (instead of a default 'dos' machine on "
                         "/dev/ttyUSB0); add them later with machine_add. For hosts where "
                         "machines come and go, like emulators in a sandbox.")
    ap.add_argument("--baud", type=int, default=115200, help="serial baud (default 115200)")
    ap.add_argument("--op-timeout", type=float, default=8.0)
    ap.add_argument("--chunk-max", type=int, default=1024)
    ap.add_argument("--link", choices=["on", "off", "auto"],
                    default=os.environ.get("COMRADE_LINK", "auto"),
                    help="link ownership at startup, for every machine. 'on'/'auto' "
                         "(default) take each machine's link if it's free; 'off' start "
                         "PARKED and take it later with the link_toggle tool. Only one "
                         "session owns a machine's link at a time; link_toggle with "
                         "force=True takes it from its owner.")
    ap.add_argument("--label", default=os.environ.get("COMRADE_SESSION", ""),
                    help="a name for THIS session, shown to other sessions as the "
                         "link holder (e.g. 'pc110-build', 'codex-repl').")
    ap.add_argument("--log-level", default="INFO")
    args = ap.parse_args()

    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO),
                        stream=sys.stderr,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")

    for item in args.machine:
        name, sep, endpoint = item.partition("=")
        if not sep or not name.strip():
            ap.error(f"--machine needs NAME=ENDPOINT, got {item!r}")
        try:
            server.MACHINES[name.strip()] = server.parse_endpoint(endpoint, args.baud)
        except ValueError as exc:
            ap.error(str(exc))
    if args.machine and (args.tcp or args.serial or args.listen):
        # --tcp/--serial/--listen alongside --machine: keep it as the machine named "dos".
        server.MACHINES.setdefault(server.DEFAULT_NAME, server.parse_endpoint(
            f"tcp:{args.tcp}" if args.tcp else f"listen:{args.listen}" if args.listen
            else f"serial:{args.serial}@{args.baud}", args.baud))

    if args.tcp:
        host, port = args.tcp.rsplit(":", 1)
        server.CONFIG.update(transport="tcp", host=host, port=int(port))
    elif args.listen:
        try:
            spec = server.parse_endpoint(f"listen:{args.listen}")
        except ValueError as exc:
            ap.error(str(exc))
        server.CONFIG.update(transport="listen", host=spec["host"], port=spec["port"])
    else:
        server.CONFIG.update(transport="serial",
                             device=args.serial or "/dev/ttyUSB0", baud=args.baud)
    server.CONFIG.update(op_timeout=args.op_timeout, chunk_max=args.chunk_max)
    server.CONFIG.update(link=args.link, label=args.label)
    server.CONFIG["machines_from"] = args.machines_from
    server.CONFIG["no_default"] = bool((args.no_default_machine or args.machines_from) and not (args.tcp or args.serial or args.listen))

    server.mcp.run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
