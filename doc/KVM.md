# KVM link (Avocent DSR KVM-over-IP)

COMrade can drive a retro machine over **two** links, independently or together:

- **Serial COMrade agent** (`--serial` / `--tcp`) — deep, structured, token-cheap:
  screen text, lossless console, files, memory, I/O ports. Needs `COMRADE.EXE`
  resident and the box booted & cooperating.
- **KVM** (`--kvm-host …`) — hardware level, no agent: a real keyboard/mouse and
  the raw VGA screen, via an Avocent DSR KVM-over-IP switch. Works at BIOS/boot
  menus, in games/full-screen apps, on any OS, and on a hung box.

Configure either or both — or **neither**, and wire them up from the agent at
runtime (see "Configure from the agent" below).

```bash
# both links (recommended for a machine that has both)
comrade --serial /dev/ttyUSB0 \
        --kvm-host 192.168.86.11 --kvm-user Spark --kvm-password secret --kvm-index 3

# KVM only (e.g. before the agent is installed, or a non-DOS target)
comrade --kvm-host 192.168.86.11 --kvm-user Spark --kvm-password secret --kvm-index 3
```

## Capability routing (built into the tools)

Input prefers the KVM (a real hardware keyboard/mouse); structured state prefers
the serial agent. This is deterministic in the tools, not just advisory:

| Tool | Behavior |
|---|---|
| `keys_send`, `key_down`, `key_up` | `via="auto"` (default) → **KVM if a KVM link exists, else serial**. Force with `via="kvm"` / `via="serial"`. |
| `screenshot` | KVM: live VGA as PNG (graphics/BIOS/any-OS). |
| `screen_ocr` | KVM: OCR that screen to text (local Tesseract) — token-cheap; prefer `screen_read` for exact DOS text when serial is up. |
| `mouse_move`, `mouse_click` | KVM: absolute mouse (target pixels). |
| `vnc_start`, `vnc_stop` | Mirror the live screen as a VNC server (watch/type alongside the agent — shares the one session). |
| `screen_read`, `console_read` | Serial: structured DOS text (prefer for text — cheaper & lossless). |
| `file_*`, `mem_*`, `io_*`, `reboot`, `update_agent` | Serial agent only. |
| `kvm_targets` | List/switch the KVM's target devices. |
| `dos_status` | Reports both links. |

Typical play: use the KVM to drive the boot menu and **type the line that loads
`COMRADE.EXE`**, then use the rich serial tools; if serial dies, fall back to the
KVM to recover.

## Configure from the agent (runtime)

You can start the bridge with no `--serial`/`--kvm-host` at all and let the agent
discover and connect:

| Tool | Purpose |
|---|---|
| `dos_status` | current links + live status + active config |
| `list_serial_ports` | enumerate serial ports on the bridge host (device, description, hwid) |
| `serial_connect` | connect/reconnect the serial agent — `device=/dev/ttyUSB0` or `tcp=HOST:PORT` |
| `serial_disconnect` | drop the serial link |
| `kvm_connect` | connect/reconfigure the KVM — `host`, `user`, `password`, `index` (verifies by opening the session) |
| `kvm_disconnect` | drop the KVM link |
| `kvm_targets` | list the KVM's target devices / switch which one it drives |

Example agent flow: `list_serial_ports` → `serial_connect(device=…)`;
`kvm_connect(host,user,password)` → `kvm_targets` to pick an index →
`kvm_targets(index=N)` to select it → `dos_status` to confirm both links.

## Watch alongside the agent (VNC mirror)

The appliance is single-path: while the bridge holds the KVM channel, the vendor
viewer can't also connect. So instead of a second connection, `vnc_start` re-serves
OUR live session as a VNC (RFB) server — attach any VNC viewer to watch full-rate
and move the mouse / type, sharing the exact session the agent drives.

```
vnc_start(port=5900)          # then: vncviewer 127.0.0.1:5900
```

Minimal RFB 3.3/3.8: security None, Raw encoding, honors the client's pixel format,
sends only the changed bounding box per frame, and relays keyboard/mouse to the
target. Binds to 127.0.0.1 by default — RFB "None" auth is unauthenticated, so use
localhost or an SSH tunnel (or `--bind 0.0.0.0` only on a trusted network). Needs
numpy. Stand-alone (no MCP): `examples/vnc_bridge.py`.

## Programmatic / realtime use (beyond the MCP)

The MCP tools are request/response — fine for agentic "look, think, act". For a
tight loop (e.g. a bot that plays a game through the KVM), skip the MCP and use the
same library directly: `KVMSession` already runs a background thread that keeps an
always-current framebuffer and drains an input queue, so there's no round-trip per
frame or key:

```python
from comrade.kvm.session import KVMSession

s = KVMSession(host, user, password, index)   # same auth as the MCP (see below)
s.ensure()                                     # connect + start video once
while True:
    if s.frame_seq == last: continue           # cheap poll; new frame?
    frame = s.get_frame_np()                   # numpy (H, W, 3) uint8
    ... decide ...
    s.key_event("Left", True)                  # hold / release / tap, hardware level
```

A ready template is in **[examples/realtime_bot.py](../examples/realtime_bot.py)**.
Needs numpy (`pip install '.[realtime]'`). Pure-Python decode runs ~40-100 fps at
320x200; vectorize the decoder's framebuffer if you need more.

**Authentication** is the same in every path (MCP tools, screenshots, the realtime
bot): you supply the appliance's **web credentials** (the user/password you'd use
in its web page or the Java viewer). On the first connect, `KVMSession` does an
HTTPS web login (the only place the password is sent), the appliance mints a
**one-time `1AVCT-` ticket**, and the KVM session authenticates with that ticket —
so the password never touches the KVM data channel. The session is held and
heartbeated, so it logs in once, not per frame.

## Implementation

`comrade/kvm/` is a self-contained pure-Python client for the DSR protocol
(web-ticket → APCP → TLS → AVSP login → keyboard/mouse + DVC15 video), reverse-
engineered from the appliance's own viewer. A single background thread owns the
KVM session (heartbeat + live DVC15 decode + input queue); it connects lazily and
idle-disconnects so it doesn't hog the appliance's single, fragile KVM path.
Deps: `Pillow` (PNG), `pytesseract` + the `tesseract` binary for `screen_ocr`
(optional — the tool returns a clear "install tesseract" message if it's absent).
No Java, no vendor client.
