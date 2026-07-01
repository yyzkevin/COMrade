#!/usr/bin/env python3
"""
Realtime control loop over the KVM — reuses the SAME library as the MCP server,
with no MCP in the path. This is the fast, tight-loop counterpart to the agentic
"screenshot -> think -> keystroke" flow: read the live framebuffer as fast as the
decoder produces frames and issue low-latency hardware keystrokes based on it
(e.g. a bot that plays a game through the KVM).

Why it's fast: KVMSession runs a background thread that continuously decodes the
live DVC15 video into an always-current framebuffer AND drains an input queue, so
there's no request/response round-trip per frame or key:
  * session.frame_seq        cheap int, bumps when a new frame is decoded
  * session.get_frame_np()   latest frame as a numpy (H, W, 3) uint8 array
  * session.key_event(k, down) / send_keys(...) / mouse(...)   enqueue input

Authentication is identical to the MCP path: pass the appliance's web credentials
(user/password); KVMSession does web-login -> one-time ticket -> AVSP login on the
first connect and holds the (heartbeated) session, so it logs in once, not per
frame.

Perf (pure Python, ballpark): ~40-100 fps decode at 320x200 (Doom), less at higher
resolution. If you need more, vectorize the decoder's framebuffer (numpy/bytearray).

Needs numpy:  pip install numpy   (or  pip install '.[realtime]')

Usage:
    python examples/realtime_bot.py --host 192.168.86.11 --user Spark \
        --password Spark123 --index 3
Plug your logic into decide().
"""
import argparse
import time

from comrade.kvm.session import KVMSession   # same class the MCP server uses


def decide(frame, state):
    """Your policy. `frame` is a numpy (H, W, 3) uint8 array. Return a list of
    actions: ("down", key) / ("up", key) / ("tap", key), where key is a name or
    token like "Left", "Space", "Ctrl", "a".

    Example (commented): hold Right while the center of the screen is dark, tap
    Ctrl (fire) when a bright blob appears center-screen — replace with real logic.

        h, w, _ = frame.shape
        center = frame[h//2-10:h//2+10, w//2-10:w//2+10].mean()
        acts = [("down" if center < 40 else "up", "Right")]
        if center > 200:
            acts.append(("tap", "Ctrl"))
        return acts
    """
    return []


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", required=True)
    ap.add_argument("--user", required=True)
    ap.add_argument("--password", required=True)
    ap.add_argument("--index", type=int, default=0)
    ap.add_argument("--seconds", type=float, default=0, help="0 = run until Ctrl-C")
    args = ap.parse_args()

    s = KVMSession(args.host, args.user, args.password, args.index,
                   idle_timeout=max(300, args.seconds + 30))
    s.ensure()
    print("[bot] session up; waiting for first frame...")
    fw = time.monotonic() + 15
    while s.get_frame_np() is None:
        if time.monotonic() > fw:
            s.close()
            raise SystemExit("no video signal on this target (nothing to react to)")
        time.sleep(0.05)
    print(f"[bot] video {s.status()['resolution']}; entering control loop")

    held: set[str] = set()
    last_seq = -1
    frames = 0
    t0 = time.monotonic()
    deadline = t0 + args.seconds if args.seconds else None
    try:
        while deadline is None or time.monotonic() < deadline:
            seq = s.frame_seq
            if seq == last_seq:                 # no new frame yet — don't busy-spin
                time.sleep(0.002)
                continue
            last_seq = seq
            frame = s.get_frame_np()
            for action, key in decide(frame, held):
                if action == "down":
                    if key not in held:
                        s.key_event(key, True); held.add(key)
                elif action == "up":
                    if key in held:
                        s.key_event(key, False); held.discard(key)
                elif action == "tap":
                    s.send_keys("{" + key + "}")
            frames += 1
            if frames % 60 == 0:
                fps = frames / (time.monotonic() - t0)
                print(f"[bot] {fps:5.1f} fps  (held: {sorted(held) or '-'})")
    except KeyboardInterrupt:
        pass
    finally:
        for k in list(held):                    # always release held keys
            s.key_event(k, False)
        s.close()
        print(f"[bot] done: {frames} frames, "
              f"{frames/(time.monotonic()-t0):.1f} fps avg")


if __name__ == "__main__":
    main()
