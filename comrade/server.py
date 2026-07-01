"""
server.py - the FastMCP stdio server exposing the DOS box as MCP tools.

Claude Code launches this over stdio; it opens (as a client) the serial stream
to the DOS resident agent -- a real serial port on hardware, or a TCP socket
standing in for the COM port under QEMU.  Tools map onto the control protocol:

  screen_read   -> SCREEN_GET     (current painted 80x25 screen + cursor)
  console_read  -> CONSOLE_GET    (lossless output stream, pull by seq)
  keys_send     -> KEYS_SEND      (inject keystrokes)
  file_read     -> FILE_READ      (out-of-band file read, chunked)
  file_write    -> FILE_WRITE     (out-of-band file write, chunked)
  dir_list      -> DIR_LIST       (out-of-band directory listing, continuation)
  file_stat     -> DIR_LIST       (find-first of an exact name)
  file_setattr  -> FILE_ATTR      (out-of-band get-modify-set of DOS attributes)
  run_command   -> KEYS_SEND + CONSOLE_GET poll loop
  dos_status    -> connection + HELLO info / ping

All logging is forced to stderr (stdout is the MCP JSON-RPC channel).
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
from contextlib import asynccontextmanager

from mcp.server.fastmcp import FastMCP, Image

from . import console as console_mod
from . import keymap, protocol, screen
from .connection import ConnectionManager
from .kvm.session import KVMSession
from .kvm.ticket import TicketClient as KVMTicketClient

log = logging.getLogger("comrade.server")

# Set by __main__ before mcp.run(). Either transport may be absent; at least one
# of (serial/tcp) and KVM must be configured.
CONFIG = {"serial_enabled": False,
          "transport": "tcp", "host": "127.0.0.1", "port": 7777,
          "device": "/dev/ttyUSB0", "baud": 115200,
          "op_timeout": 8.0, "chunk_max": 1024,
          # KVM (Avocent DSR) transport
          "kvm_enabled": False,
          "kvm_host": "", "kvm_user": "", "kvm_password": "",
          "kvm_index": 0, "kvm_idle_timeout": 90.0, "kvm_depth": 15}

# One machine per bridge: an optional serial agent link and/or an optional KVM link
# (plus an optional VNC mirror of the KVM screen).
_state: dict = {"cm": None, "kvm": None, "vnc": None}


def _cm() -> ConnectionManager:
    cm = _state["cm"]
    if cm is None:
        raise RuntimeError("no serial/COMrade link configured "
                           "(start with --serial or --tcp)")
    return cm


def _kvm() -> KVMSession:
    kv = _state["kvm"]
    if kv is None:
        raise RuntimeError("no KVM link configured (start with --kvm-host ...)")
    return kv


def _have_kvm() -> bool:
    return _state["kvm"] is not None


def _have_serial() -> bool:
    return _state["cm"] is not None


async def _open_stream():
    if CONFIG["transport"] == "tcp":
        return await asyncio.open_connection(CONFIG["host"], CONFIG["port"])
    try:
        import serial_asyncio  # pyserial-asyncio, only needed for real hardware
    except ImportError as exc:
        raise RuntimeError(
            "the --serial transport needs pyserial-asyncio: "
            "`pip install pyserial-asyncio` (or `pip install -e .`)") from exc
    dev = CONFIG["device"]
    try:
        return await serial_asyncio.open_serial_connection(
            url=dev, baudrate=CONFIG["baud"])
    except Exception as exc:  # noqa: BLE001 — surface a usable message, not a raw traceback
        raise RuntimeError(
            f"cannot open serial device {dev!r} at {CONFIG['baud']} baud: {exc}. "
            f"Check the node exists (`dmesg | grep tty`) and you are in the "
            f"`dialout` group.") from exc


async def _start_serial():
    """(Re)start the serial/COMrade link from CONFIG. Stops any existing one."""
    await _stop_serial()
    cm = ConnectionManager(op_timeout=CONFIG["op_timeout"],
                           chunk_max=CONFIG["chunk_max"])
    await cm.start(_open_stream)
    _state["cm"] = cm
    CONFIG["serial_enabled"] = True


async def _stop_serial():
    cm = _state["cm"]
    if cm is not None:
        await cm.stop()
        _state["cm"] = None
    CONFIG["serial_enabled"] = False


def _make_kvm():
    """(Re)create the KVM link object from CONFIG (connects lazily on first use)."""
    old = _state["kvm"]
    if old is not None:
        old.close()
    _state["kvm"] = KVMSession(
        CONFIG["kvm_host"], CONFIG["kvm_user"], CONFIG["kvm_password"],
        CONFIG["kvm_index"], idle_timeout=CONFIG["kvm_idle_timeout"],
        depth=CONFIG["kvm_depth"])
    CONFIG["kvm_enabled"] = True


@asynccontextmanager
async def _lifespan(_server: FastMCP):
    # Links configured at launch start now; otherwise the agent wires them at
    # runtime via serial_connect / kvm_connect.
    if CONFIG["serial_enabled"]:
        try:
            await _start_serial()
        except Exception as exc:  # noqa: BLE001 — don't abort the whole bridge
            log.warning("serial link failed to start: %s", exc)
    if CONFIG["kvm_enabled"]:
        _make_kvm()
    try:
        yield {}
    finally:
        if _state["vnc"] is not None:
            await asyncio.to_thread(_state["vnc"].stop)
            _state["vnc"] = None
        await _stop_serial()
        if _state["kvm"] is not None:
            await asyncio.to_thread(_state["kvm"].close)
            _state["kvm"] = None


mcp = FastMCP("comrade", lifespan=_lifespan)


@mcp.tool(name="dos_status",
          description="Status of both links to the machine: the serial COMrade "
                      "agent (screen size, protocol version, HELLO, ping) and the "
                      "KVM (session/target/resolution). Either may be absent "
                      "depending on how the bridge was started.")
async def dos_status() -> dict:
    # Backward-compatible: the serial agent's status stays at the top level
    # (connected, dos, ...); the KVM link is added under "kvm", plus a "links"
    # summary and per-link "config".
    if _have_serial():
        cm = _cm()
        out = cm.status()
        if out.get("connected"):
            try:
                out["rtt_ms"] = round(await cm.ping(timeout=5), 1)
            except Exception as exc:  # noqa: BLE001
                out["rtt_ms"] = None
                out["ping_error"] = str(exc)
    else:
        out = {"connected": False}
    out["kvm"] = _kvm().status() if _have_kvm() else None
    out["vnc"] = _state["vnc"].status() if _state.get("vnc") else None
    out["links"] = {"serial": _have_serial(), "kvm": _have_kvm()}
    out["config"] = {
        "serial": ({"transport": CONFIG["transport"], "device": CONFIG["device"],
                    "port": CONFIG["port"], "baud": CONFIG["baud"]}
                   if _have_serial() else None),
        "kvm": ({"host": CONFIG["kvm_host"], "user": CONFIG["kvm_user"],
                 "index": CONFIG["kvm_index"]} if _have_kvm() else None),
    }
    return out


# ---- runtime connection management (configure links from the agent) ----

@mcp.tool(name="list_serial_ports",
          description="List serial ports available on the bridge HOST (this "
                      "machine running the MCP), with device path, description, "
                      "and hardware id. Use a device path with serial_connect. "
                      "(Lists local ports; a QEMU/remote serial stream is reached "
                      "with serial_connect tcp=... instead.)")
async def list_serial_ports() -> dict:
    def _ports():
        try:
            from serial.tools import list_ports
        except ImportError:
            return None
        return [{"device": p.device, "description": p.description,
                 "hwid": p.hwid} for p in list_ports.comports()]
    ports = await asyncio.to_thread(_ports)
    if ports is None:
        return {"error": "pyserial not installed (pip install pyserial-asyncio)"}
    return {"ports": ports}


@mcp.tool(name="serial_connect",
          description="Connect (or reconnect) the serial COMrade agent link at "
                      "runtime. Give device=/dev/ttyUSB0 (or COM3) for a real port, "
                      "or tcp=HOST:PORT for a QEMU/relayed stream. Replaces any "
                      "existing serial link. Returns dos_status afterward.")
async def serial_connect(device: str | None = None, tcp: str | None = None,
                         baud: int = 115200) -> dict:
    if bool(device) == bool(tcp):
        raise ValueError("give exactly one of device= or tcp=")
    if tcp:
        host, port = tcp.rsplit(":", 1)
        CONFIG.update(transport="tcp", host=host, port=int(port))
    else:
        CONFIG.update(transport="serial", device=device, baud=baud)
    await _start_serial()
    return await dos_status()


@mcp.tool(name="serial_disconnect",
          description="Disconnect the serial COMrade agent link (KVM link, if any, "
                      "stays up).")
async def serial_disconnect() -> dict:
    await _stop_serial()
    return {"ok": True, "serial": "disconnected"}


@mcp.tool(name="kvm_connect",
          description="Connect (or reconfigure) the Avocent DSR KVM link at "
                      "runtime: host, web user/password, and target index (see "
                      "kvm_targets to discover indices). Verifies by opening the "
                      "session. Replaces any existing KVM link. Returns dos_status.")
async def kvm_connect(host: str, user: str, password: str, index: int = 0,
                      idle_timeout: float = 90.0) -> dict:
    CONFIG.update(kvm_host=host, kvm_user=user, kvm_password=password,
                  kvm_index=index, kvm_idle_timeout=idle_timeout)
    _make_kvm()
    try:
        await asyncio.to_thread(_kvm().ensure)     # confirm it actually connects
    except Exception as exc:  # noqa: BLE001 — report, keep link configured
        return {"ok": False, "error": str(exc), "status": await dos_status()}
    return await dos_status()


@mcp.tool(name="kvm_disconnect",
          description="Disconnect the KVM link (serial link, if any, stays up).")
async def kvm_disconnect() -> dict:
    if _state["kvm"] is not None:
        await asyncio.to_thread(_state["kvm"].close)
        _state["kvm"] = None
    CONFIG["kvm_enabled"] = False
    return {"ok": True, "kvm": "disconnected"}


@mcp.tool(name="screen_read",
          description="Read the current DOS text screen (the painted 80x25 "
                      "window) and cursor. Use this for full-screen / TUI "
                      "programs (editors). For scrolling command output use "
                      "console_read instead.")
async def screen_read(annotate_cursor: bool = False, include_cells: bool = False) -> dict:
    cm = _cm()
    payload = await cm.get_screen()
    view = screen.render(payload)
    return view.to_dict(include_cells=include_cells, annotate_cursor=annotate_cursor)


@mcp.tool(name="console_read",
          description="Read newly captured console output as a lossless text "
                      "stream. Pass since=next_seq from the previous call to "
                      "get only new output (start with since=0). This captures "
                      "fast-scrolling output (compilers, DIR, build logs) that "
                      "a screen snapshot would miss.")
async def console_read(since: int = 0, max_bytes: int = 0) -> dict:
    cm = _cm()
    max_len = max_bytes if max_bytes > 0 else (cm.chunk_max or 1024)
    chunk = await cm.read_console(since, max_len)
    return console_mod.format_chunk(chunk)


# Keystrokes are injected in small, buffer-respecting batches at roughly a human
# typing rate, so we never dump more than the ~15-slot BIOS type-ahead buffer can
# hold (which silently drops keys, especially in hardware mode where INT 9 fills
# the buffer) and never outrun programs that process input per keypress. Tune via
# COMRADE_KEY_DELAY_MS (per-key ms) / COMRADE_KEY_BATCH (keys per frame).
_KEY_DELAY_MS = float(os.environ.get("COMRADE_KEY_DELAY_MS", "40"))
_KEY_BATCH = int(os.environ.get("COMRADE_KEY_BATCH", "4"))


@mcp.tool(name="keys_send",
          description="Type into the target. via='auto' (default) uses the KVM "
                      "(a real hardware keyboard: works at BIOS/boot menus, in "
                      "games/full-screen apps, on any OS, before any agent is "
                      "loaded) when a KVM link exists, else the serial COMrade "
                      "agent. Force with via='kvm' or via='serial'. Plain text is "
                      "typed literally; brace tokens for special keys: {Enter} "
                      "{Esc} {Tab} {Up} {F1} {Ctrl+C} {Ctrl+Alt+Delete}. Newlines "
                      "map to Enter. For the serial path, method='bios' (default) "
                      "stuffs the BIOS type-ahead buffer; method='hardware' feeds "
                      "raw scancodes (games). delay_ms sets the per-key rate.")
async def keys_send(keys: str, via: str = "auto", method: str = "bios",
                    delay_ms: float | None = None) -> dict:
    use = "kvm" if (via == "kvm" or (via == "auto" and _have_kvm())) else "serial"
    if use == "kvm":
        if not _have_kvm():
            raise RuntimeError("via='kvm' but no KVM link configured")
        await asyncio.to_thread(_kvm().send_keys, keys)
        return {"ok": True, "via": "kvm", "sent": keys}
    cm = _cm()
    d = _KEY_DELAY_MS if delay_ms is None else float(delay_ms)
    if method == "hardware":
        key_seqs = keymap.to_scancode_keys(keys)
        sent = await cm.type_scancode_keys(key_seqs, d, _KEY_BATCH)
        return {"ok": True, "via": "serial", "method": "hardware",
                "keys": len(key_seqs), "scancodes_sent": sent, "delay_ms": d}
    pairs = keymap.parse(keys)
    sent = await cm.type_pairs(pairs, d, _KEY_BATCH)
    return {"ok": True, "via": "serial", "method": "bios",
            "pairs_parsed": len(pairs), "pairs_injected": sent, "delay_ms": d}


@mcp.tool(name="key_down",
          description="Press and HOLD a key (no release) -- for games / held keys. "
                      "via='auto' (default) uses the KVM's real hardware make/break "
                      "when available (no 8042 0xD2 / resident-agent dependency), "
                      "else the serial agent. key is a name like 'Up', 'Left', "
                      "'Space', 'Ctrl', or a single character. Release with key_up.")
async def key_down(key: str, via: str = "auto") -> dict:
    if via == "kvm" or (via == "auto" and _have_kvm()):
        await asyncio.to_thread(_kvm().key_event, key, True)
        return {"ok": True, "via": "kvm", "key": key, "event": "down"}
    cm = _cm()
    n = await cm.send_keys_raw(keymap.key_make(key))
    return {"ok": True, "via": "serial", "key": key, "event": "down",
            "scancodes_sent": n}


@mcp.tool(name="key_up",
          description="Release a key previously held with key_down. via as in "
                      "key_down (defaults to the same backend preference).")
async def key_up(key: str, via: str = "auto") -> dict:
    if via == "kvm" or (via == "auto" and _have_kvm()):
        await asyncio.to_thread(_kvm().key_event, key, False)
        return {"ok": True, "via": "kvm", "key": key, "event": "up"}
    cm = _cm()
    n = await cm.send_keys_raw(keymap.key_break(key))
    return {"ok": True, "via": "serial", "key": key, "event": "up",
            "scancodes_sent": n}


# ---- KVM-only capabilities (hardware video + mouse) ----

@mcp.tool(name="screenshot",
          description="Capture the target's live VGA screen as a PNG image via the "
                      "KVM (real pixels -- works at BIOS/boot, graphics mode, any "
                      "OS, even with no agent). For DOS *text*, prefer screen_read / "
                      "console_read (structured + token-cheap); use this when the "
                      "screen isn't text (graphics/BIOS/non-DOS) or no agent is up.")
async def screenshot() -> Image:
    png = await asyncio.to_thread(_kvm().screenshot_png)
    return Image(data=png, format="png")


@mcp.tool(name="screen_ocr",
          description="OCR the KVM's live VGA screen to text (local Tesseract, no "
                      "cloud). Token-cheap alternative to `screenshot` for text "
                      "screens, and works with no agent / in graphics modes. "
                      "Approximate (bitmap fonts) — for exact DOS text prefer the "
                      "serial `screen_read` when available. Tune with psm (Tesseract "
                      "page-seg mode; 6=uniform block) and scale (upscale factor). "
                      "Needs the tesseract binary installed on the bridge host.")
async def screen_ocr(psm: int = 6, scale: int = 2) -> dict:
    png = await asyncio.to_thread(_kvm().screenshot_png)
    from .kvm import ocr as kvm_ocr
    try:
        text = await asyncio.to_thread(kvm_ocr.image_to_text, png, "eng", psm, scale)
    except Exception as exc:  # noqa: BLE001 — return a usable message, not a crash
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "text": text, "psm": psm, "scale": scale}


@mcp.tool(name="mouse_move",
          description="Move the mouse to an absolute position in target video "
                      "pixels (top-left origin) via the KVM. Screenshot first to "
                      "see the layout/resolution.")
async def mouse_move(x: int, y: int) -> dict:
    await asyncio.to_thread(_kvm().mouse, x, y)
    return {"ok": True, "x": x, "y": y}


@mcp.tool(name="mouse_click",
          description="Click at an absolute position in target video pixels via the "
                      "KVM. button = left|right|middle.")
async def mouse_click(x: int, y: int, button: str = "left") -> dict:
    await asyncio.to_thread(_kvm().click, x, y, button)
    return {"ok": True, "x": x, "y": y, "button": button}


@mcp.tool(name="vnc_start",
          description="Start a VNC (RFB) server that mirrors the live KVM screen so "
                      "a human can WATCH and interact alongside the agent — the "
                      "appliance is single-path, so this shares our one session "
                      "rather than opening a second. Attach any VNC viewer to "
                      "<bind>:<port>. Bind defaults to 127.0.0.1 (RFB 'None' auth is "
                      "unauthenticated — use localhost or an SSH tunnel). Needs numpy.")
async def vnc_start(port: int = 5900, bind: str = "127.0.0.1") -> dict:
    if not _have_kvm():
        raise RuntimeError("no KVM link configured")
    if _state.get("vnc") and _state["vnc"].status()["running"]:
        return {"ok": True, "already_running": True, **_state["vnc"].status()}
    from .kvm.vncserver import VNCServer
    try:
        srv = VNCServer(_kvm(), bind=bind, port=port)
        await asyncio.to_thread(srv.start)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
    _state["vnc"] = srv
    return {"ok": True, **srv.status(),
            "hint": f"connect a VNC viewer to {bind}:{port}"}


@mcp.tool(name="vnc_stop", description="Stop the VNC server started by vnc_start.")
async def vnc_stop() -> dict:
    srv = _state.get("vnc")
    if srv:
        await asyncio.to_thread(srv.stop)
        _state["vnc"] = None
    return {"ok": True, "stopped": True}


@mcp.tool(name="kvm_targets",
          description="List the KVM appliance's target devices (index, label, port) "
                      "and switch which one the KVM drives. Pass index to switch; "
                      "omit to just list. Only relevant when a KVM link is configured.")
async def kvm_targets(index: int | None = None) -> dict:
    if not _have_kvm():
        raise RuntimeError("no KVM link configured")
    def _list():
        tc = KVMTicketClient(CONFIG["kvm_host"], CONFIG["kvm_user"],
                             CONFIG["kvm_password"])
        tc.login()
        try:
            out = []
            for i in tc.list_targets():
                try:
                    t = tc.get_ticket(i)
                    out.append({"index": i, "label": t.label, "port": t.port})
                except Exception as exc:  # noqa: BLE001
                    out.append({"index": i, "error": str(exc)})
            return out
        finally:
            tc.logout()
    targets = await asyncio.to_thread(_list)
    if index is not None:
        await asyncio.to_thread(_kvm().close)
        CONFIG["kvm_index"] = index
        _state["kvm"] = KVMSession(
            CONFIG["kvm_host"], CONFIG["kvm_user"], CONFIG["kvm_password"], index,
            idle_timeout=CONFIG["kvm_idle_timeout"], depth=CONFIG["kvm_depth"])
    return {"current_index": CONFIG["kvm_index"], "targets": targets}


# Direct disk<->disk transfers read/write the BRIDGE HOST's filesystem, so the
# model-chosen path is confined to an allow-root (default: the bridge's working
# dir; widen via COMRADE_HOST_FS_ROOT, set it to "/" to disable confinement).
_HOST_FS_ROOT = os.path.realpath(os.environ.get("COMRADE_HOST_FS_ROOT", os.getcwd()))


def _host_path(p: str, must_exist: bool = False) -> str:
    rp = os.path.realpath(p)
    try:
        inside = os.path.commonpath([_HOST_FS_ROOT, rp]) == _HOST_FS_ROOT
    except ValueError:                      # different drive / unrelated root
        inside = False
    if not inside:
        raise ValueError(f"host path {p!r} is outside the allowed root "
                         f"{_HOST_FS_ROOT!r} (set COMRADE_HOST_FS_ROOT to widen it)")
    if must_exist and not os.path.isfile(rp):
        raise ValueError(f"host file not found: {p!r}")
    return rp


@mcp.tool(name="file_read",
          description="Read a file from the DOS filesystem out-of-band (fast, no "
                      "screen capture). path is a DOS path e.g. C:\\\\SRC\\\\X.C. "
                      "By default returns CP437 text (or base64 if encoding='base64'). "
                      "Set dest_path to stream the file straight to a file on the "
                      "BRIDGE HOST instead -- bytes bypass the model context and the "
                      "transfer is verified end-to-end (CRC-32) with retry; the "
                      "result is metadata only (size, crc32, sha256), no content.")
async def file_read(path: str, offset: int = 0, length: int = -1,
                    encoding: str = "text", dest_path: str | None = None) -> dict:
    cm = _cm()
    if dest_path is not None:
        meta = await cm.read_file_to(path, _host_path(dest_path),
                                     offset, None if length < 0 else length)
        return {"ok": True, "mode": "direct", "path": path, **meta}
    data, total, eof = await cm.read_file(path, offset, length)
    if encoding == "base64":
        payload = base64.b64encode(data).decode("ascii")
    else:
        payload = data.decode("cp437")
    return {"path": path, "total_size": total, "offset": offset,
            "bytes_returned": len(data), "eof": eof,
            "encoding": encoding, "data": payload}


@mcp.tool(name="file_write",
          description="Write a file on the DOS filesystem out-of-band. "
                      "mode='overwrite' (default) or 'append'. data is CP437 text, "
                      "or base64 when encoding='base64'. Set src_path to stream a "
                      "file from the BRIDGE HOST straight to the box instead "
                      "(overwrites; bytes bypass the model context; verified "
                      "end-to-end with CRC-32 + retry); data is then ignored.")
async def file_write(path: str, data: str = "", mode: str = "overwrite",
                     encoding: str = "text", src_path: str | None = None) -> dict:
    cm = _cm()
    if src_path is not None:
        meta = await cm.write_file_from(path, _host_path(src_path, must_exist=True))
        return {"ok": True, "mode": "direct", "path": path, **meta}
    raw = base64.b64decode(data) if encoding == "base64" else data.encode("cp437")
    written = await cm.write_file(path, raw, mode)
    return {"path": path, "bytes_written": written, "ok": True, "mode": mode}


@mcp.tool(name="file_hash",
          description="Checksum a file ON THE DOS BOX (CRC-32 + length) without "
                      "transferring it -- a fast way to verify integrity or that "
                      "two copies are in sync. Returns {length, crc32, crc32_hex}. "
                      "Optionally pass host_path (a file on the bridge host): it's "
                      "hashed too and {match: bool} is returned, so you can confirm "
                      "a DOS file and a host file are byte-identical. The agent "
                      "reads the whole file in a DOS-safe window.")
async def file_hash(path: str, host_path: str | None = None) -> dict:
    cm = _cm()
    h = await cm.file_hash(path)
    if h["status"] != protocol.Status.OK:
        raise protocol.DosError(h["status"], f"file_hash failed for {path}")
    out = {"path": path, "length": h["length"], "crc32": h["crc32"],
           "crc32_hex": f"{h['crc32']:08x}"}
    if host_path is not None:
        import zlib
        with open(_host_path(host_path, must_exist=True), "rb") as fh:
            data = fh.read()
        hc = zlib.crc32(data) & 0xFFFFFFFF
        out.update(host_path=host_path, host_length=len(data), host_crc32=hc,
                   host_crc32_hex=f"{hc:08x}",
                   match=(hc == h["crc32"] and len(data) == h["length"]))
    return out


@mcp.tool(name="dir_list",
          description="List a directory on the DOS filesystem out-of-band (no "
                      "console/keystrokes). path is a DOS wildcard, e.g. "
                      "'A:\\\\*.*', 'C:\\\\DOS\\\\*.EXE', or a drive root 'C:\\\\'. "
                      "Returns entries with name, size, attributes and mtime. "
                      "Hidden, system and subdirectory entries are included.")
async def dir_list(path: str) -> dict:
    cm = _cm()
    if path.endswith("\\") or path.endswith(":"):
        path = path + "*.*"                          # 'C:\' -> 'C:\*.*'
    entries = await cm.list_dir(path)
    return {"path": path, "count": len(entries), "entries": entries}


@mcp.tool(name="file_stat",
          description="Stat a single file or directory on the DOS filesystem "
                      "out-of-band. Give an exact path (e.g. 'C:\\\\FOO.TXT'). "
                      "Returns {exists, entry:{name,size,attr,mtime,is_dir,...}}.")
async def file_stat(path: str) -> dict:
    cm = _cm()
    entries = await cm.list_dir(path)
    match = entries[0] if entries else None
    return {"path": path, "exists": match is not None, "entry": match}


@mcp.tool(name="file_setattr",
          description="Change a file's DOS attributes out-of-band (like ATTRIB). "
                      "Pass hidden/system/readonly/archive as true to set, false "
                      "to clear, or omit to leave unchanged. Returns the resulting "
                      "attributes.")
async def file_setattr(path: str, hidden: bool | None = None,
                       system: bool | None = None, readonly: bool | None = None,
                       archive: bool | None = None) -> dict:
    cm = _cm()
    attr = await cm.file_attr(path, do_set=False)        # current, to preserve unset flags

    def apply(bit, val):
        nonlocal attr
        if val is True:
            attr |= bit
        elif val is False:
            attr &= ~bit

    apply(protocol.A_HIDDEN, hidden)
    apply(protocol.A_SYSTEM, system)
    apply(protocol.A_RDONLY, readonly)
    apply(protocol.A_ARCH, archive)
    new = await cm.file_attr(path, do_set=True, attr=attr)
    return {"path": path, "attr": new,
            "is_hidden": bool(new & protocol.A_HIDDEN),
            "is_system": bool(new & protocol.A_SYSTEM),
            "is_readonly": bool(new & protocol.A_RDONLY),
            "is_archive": bool(new & protocol.A_ARCH)}


def _parse_addr(a) -> int:
    """Linear 20-bit address from an int, a 'SEG:OFF' hex string, or a hex
    string ('0xB8000' / 'B8000'). String forms are HEX; pass an int for decimal."""
    if isinstance(a, int):
        addr = a
    else:
        s = str(a).strip()
        if ":" in s:
            seg, off = s.split(":", 1)
            addr = (int(seg, 16) << 4) + int(off, 16)
        else:
            addr = int(s, 16)
    if not (0 <= addr <= 0xFFFFF):
        raise ValueError(f"address {addr:#x} out of real-mode range (0..0xFFFFF)")
    return addr


def _hexdump(data: bytes, base: int) -> str:
    """DEBUG-style hex+ASCII dump: 16 bytes/row, dash after the 8th, linear addr."""
    lines = []
    for off in range(0, len(data), 16):
        row = data[off:off + 16]
        cells = [f"{row[i]:02X}" if i < len(row) else "  " for i in range(16)]
        hexpart = " ".join(cells[:8]) + "-" + " ".join(cells[8:])
        ascii_part = "".join(chr(b) if 32 <= b < 127 else "." for b in row)
        lines.append(f"{base + off:05X}  {hexpart}  {ascii_part}")
    return "\n".join(lines)


@mcp.tool(name="mem_read",
          description="Read raw bytes from the DOS box's memory (real-mode space "
                      "0..0xFFFFF). address is a linear int (0xB8000), a SEG:OFF "
                      "hex string ('B800:0000'), or a hex string. Returns the bytes "
                      "as hex (or base64 if encoding='base64'). E.g. read the BIOS "
                      "data area, video RAM, or ROMs.")
async def mem_read(address, length: int, encoding: str = "hex") -> dict:
    cm = _cm()
    addr = _parse_addr(address)
    if not (0 < length <= 0x10000) or addr + length > 0x100000:
        raise ValueError("length must be 1..65536 and stay within 0..0xFFFFF")
    data = await cm.mem_read(addr, length)
    payload = data.hex() if encoding == "hex" else base64.b64encode(data).decode("ascii")
    return {"address": addr, "length": len(data), "encoding": encoding, "data": payload}


@mcp.tool(name="mem_write",
          description="Write raw bytes into the DOS box's memory. DANGER: this can "
                      "corrupt DOS/the agent or crash the box -- it is an unguarded "
                      "hardware/debug poke. address as in mem_read; data is hex "
                      "(or base64 if encoding='base64').")
async def mem_write(address, data: str, encoding: str = "hex") -> dict:
    cm = _cm()
    addr = _parse_addr(address)
    raw = bytes.fromhex(data) if encoding == "hex" else base64.b64decode(data)
    if addr + len(raw) > 0x100000:
        raise ValueError("write would run past 0xFFFFF")
    written = await cm.mem_write(addr, raw)
    return {"address": addr, "bytes_written": written, "ok": True}


@mcp.tool(name="mem_dump",
          description="Hex + ASCII dump of DOS memory, DEBUG 'D'-style (16 bytes "
                      "per row). address as in mem_read; length defaults to 128. "
                      "Returns {text} ready to read, plus the raw hex.")
async def mem_dump(address, length: int = 128) -> dict:
    cm = _cm()
    addr = _parse_addr(address)
    if not (0 < length <= 0x10000) or addr + length > 0x100000:
        raise ValueError("length must be 1..65536 and stay within 0..0xFFFFF")
    data = await cm.mem_read(addr, length)
    return {"address": addr, "length": len(data),
            "text": _hexdump(data, addr), "hex": data.hex()}


@mcp.tool(name="io_in",
          description="Read an I/O port (IN instruction). width 1 (byte) or 2 "
                      "(word). Returns the value. Reading some ports has side "
                      "effects -- know the hardware.")
async def io_in(port: int, width: int = 1) -> dict:
    cm = _cm()
    val = await cm.io_in(port, width)
    return {"port": port, "width": width, "value": val, "hex": f"0x{val:0{width * 2}x}"}


@mcp.tool(name="io_out",
          description="Write an I/O port (OUT instruction). width 1 (byte) or 2 "
                      "(word). DANGER: writing ports reprograms hardware (PIC, "
                      "PIT, disk, video, ...) and can hang/damage the box.")
async def io_out(port: int, value: int, width: int = 1) -> dict:
    cm = _cm()
    await cm.io_out(port, value, width)
    return {"port": port, "value": value, "width": width, "ok": True}


@mcp.tool(name="reboot",
          description="Warm-boot the DOS box; it reloads COMRADE.EXE from "
                      "AUTOEXEC and the bridge auto-reconnects. Running programs "
                      "are lost.")
async def reboot() -> dict:
    cm = _cm()
    await cm.reboot()
    return {"ok": True, "rebooting": True,
            "note": "box is restarting; the bridge will auto-reconnect"}


async def _wait_for_reboot(cm, timeout: float):
    """After a reboot, wait for the agent to go silent then come back. Returns
    (went_down, new_machine | None)."""
    loop = asyncio.get_event_loop()
    went_down = False
    t0 = loop.time()
    while loop.time() - t0 < 12:                  # phase 1: agent stops answering
        try:
            await cm.probe(timeout=2)
            await asyncio.sleep(0.5)
        except Exception:                         # ConnectionError (drop) or timeout (silent)
            went_down = True
            break
    t1 = loop.time()
    while loop.time() - t1 < timeout:             # phase 2: agent comes back
        try:
            h = await cm.probe(timeout=3)
            if h.get("machine"):
                return went_down, h["machine"]
        except Exception:
            pass
        await asyncio.sleep(1)
    return went_down, None


@mcp.tool(name="update_agent",
          description="Push a new COMRADE.EXE to the DOS box and reboot into it. "
                      "Reads host_path (default dist/COMRADE.EXE on the bridge "
                      "host), backs up the on-disk copy to a .BAK, writes + "
                      "verifies the new binary, reboots, and waits for the new "
                      "agent to come back -- reporting old vs new version. DANGER: "
                      "a broken build leaves the box needing physical recovery "
                      "(the .BAK helps); test the build under QEMU first.")
async def update_agent(host_path: str = "dist/COMRADE.EXE",
                       dos_path: str = "C:\\COMRADE.EXE", backup: bool = True,
                       timeout: float = 90.0) -> dict:
    cm = _cm()
    with open(host_path, "rb") as f:
        new_bytes = f.read()
    old_version = (cm.hello or {}).get("machine")
    bak = None
    if backup:
        try:
            cur, _t, _e = await cm.read_file(dos_path)
            bak = dos_path.rsplit(".", 1)[0] + ".BAK"
            await cm.write_file(bak, cur)
        except Exception as exc:                  # noqa: BLE001
            bak = f"(skipped: {exc})"
    await cm.write_file(dos_path, new_bytes)
    back, _t, _e = await cm.read_file(dos_path)
    if back != new_bytes:
        raise RuntimeError("write verification failed; did NOT reboot")
    await cm.reboot()
    went_down, new_version = await _wait_for_reboot(cm, timeout)
    return {"ok": new_version is not None, "old_version": old_version,
            "new_version": new_version, "rebooted": went_down,
            "bytes_written": len(new_bytes), "backup": bak,
            "dos_path": dos_path}


def _exe_version(path: str):
    """Extract the 'COMRADE/<git-hash>' build tag embedded in a COMRADE.EXE."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None
    i = data.find(b"COMRADE/")
    if i < 0:
        return None
    end = i
    while end < len(data) and 32 <= data[end] < 127:
        end += 1
    return data[i:end].decode("ascii", "replace")


@mcp.tool(name="check_update",
          description="Is the agent running on the DOS box up to date? Compares "
                      "the version it reports in HELLO against the build version "
                      "embedded in the binary on the bridge host (default "
                      "dist/COMRADE.EXE). Returns {running, available, "
                      "update_available}. Apply with update_agent.")
async def check_update(host_path: str = "dist/COMRADE.EXE") -> dict:
    cm = _cm()
    running = (cm.hello or {}).get("machine")
    available = _exe_version(host_path)
    return {"running": running, "available": available,
            "update_available": (available is not None and running is not None
                                 and running != available),
            "host_path": host_path}


@mcp.tool(name="run_command",
          description="Type a command at the DOS prompt, run it, and return "
                      "its console output. Polls the output stream until it "
                      "goes idle or the timeout elapses. Requires a shell "
                      "prompt (COMMAND.COM) to be the foreground program.")
async def run_command(command: str, timeout: float = 30.0,
                      idle_ms: int = 700) -> dict:
    cm = _cm()
    loop = asyncio.get_event_loop()
    # Learn the current head of the capture stream (max_bytes=0 -> probe only).
    head = (await cm.read_console(0xFFFFFFFF, 0))["next_seq"]
    await cm.type_pairs(keymap.parse(command + "{Enter}"), _KEY_DELAY_MS, _KEY_BATCH)

    seq = head
    collected: list[str] = []
    overflow = False
    deadline = loop.time() + timeout
    last_change = loop.time()
    idle = False
    while loop.time() < deadline:
        await asyncio.sleep(0.2)
        # Drain everything available this round.
        got_any = False
        while True:
            chunk = await cm.read_console(seq, cm.chunk_max or 1024)
            overflow = overflow or chunk["overflow"]
            if not chunk["data"]:
                seq = chunk["next_seq"]
                break
            collected.append(console_mod.to_text(chunk["data"]))
            seq = chunk["next_seq"]
            got_any = True
        if got_any:
            last_change = loop.time()
        elif (loop.time() - last_change) * 1000 >= idle_ms:
            idle = True
            break

    return {
        "command": command,
        "idle": idle,
        "timed_out": not idle,
        "elapsed_ms": round((loop.time() - (deadline - timeout)) * 1000),
        "overflow": overflow,
        "text": "".join(collected),
    }
