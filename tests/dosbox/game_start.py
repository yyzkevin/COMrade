#!/usr/bin/env python3
"""Does COMRADE's serial link live through the start of a DOS/4GW game (Doom)?  A fresh DOSBox-X each time, asked for a PING now and then.
python3 tests/dosbox/game_start.py <COMRADE.EXE> <folder with DOOM.EXE and its WAD> [starts] [at once] [seconds between pings]
Needs dosbox-x and Xvfb."""
import os, random, shutil, socket, subprocess, sys, tempfile, threading, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..'))
from comrade import protocol as P
exe, doom = sys.argv[1:3]; starts, par, gap = int(sys.argv[3]) if len(sys.argv) > 3 else 24, int(sys.argv[4]) if len(sys.argv) > 4 else 6, float(sys.argv[5]) if len(sys.argv) > 5 else 0.25
game = os.environ.get('GAME', 'DOOM -warp 1 1'); before = os.environ.get('BEFORE', '')
CFG = 'sfx_volume\t\t8\r\nmusic_volume\t\t8\r\nsnd_channels\t\t3\r\nsnd_musicdevice\t\t3\r\nsnd_sfxdevice\t\t3\r\nsnd_sbport\t\t544\r\nsnd_sbirq\t\t7\r\nsnd_sbdma\t\t1\r\nsnd_mport\t\t816\r\n'
out = []; lock = threading.Lock(); left = list(range(starts))
def one(n):
    d = tempfile.mkdtemp(); rnd = random.Random(n)
    for f in os.listdir(doom):
        if f.upper().endswith(('.EXE', '.WAD')) and f != 'all.exe': os.link(os.path.join(doom, f), os.path.join(d, f)) if os.stat(doom).st_dev == os.stat(d).st_dev else shutil.copy(os.path.join(doom, f), d)
    open(d + '/DEFAULT.CFG', 'w', newline='').write(CFG); shutil.copy(exe, d + '/COMRADE.EXE')
    l = socket.socket(); l.bind(('127.0.0.1', 0)); l.listen(1)
    log = open(d + '/log', 'w')
    vm = subprocess.Popen(['xvfb-run', '-a', 'dosbox-x', '-fastlaunch', '-set', 'cycles=max', '-set', f'serial1=nullmodem server:127.0.0.1 port:{l.getsockname()[1]} transparent:1',
        '-c', f'mount c {d}', '-c', 'c:', '-c', 'COMRADE /COM1', *(['-c', before] if before else []), '-c', game], env=dict(os.environ, SDL_AUDIODRIVER='dummy', HOME=d), stdout=log, stderr=log, start_new_session=True)
    try:
        l.settimeout(60); s, _ = l.accept(); s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        fr = P.SerialFramer(); first = last = None; t0 = time.time(); sent = got = 0; raw = b''
        while True:
            s.sendall(P.encode_serial(P.Op.PING, sent & 0xFFFF, crc=True)); sent += 1
            s.settimeout(rnd.uniform(0.4, 1.6) * gap)
            try: b = s.recv(4096); raw += b; fr.feed(b)
            except socket.timeout: pass
            n = len(fr.frames()); now = time.time()
            if n: got += n; last = now; first = first or now
            if not first:
                if now - t0 > 60: return 'never answered'
                continue
            if now - last > 8: return 'DEAD %.1f s after its first answer (%d answers)%s' % (last - first, got, ' ' + raw[raw.rfind(b'DIAG') + 4:][:10].hex(' ') if b'DIAG' in raw else '')
            if now - first > float(os.environ.get('SECS', '35')): return 'alive (%d asked, %d answers)' % (sent, got)
    finally:
        os.killpg(vm.pid, 9); vm.wait(); keep = os.environ.get('KEEP'); shutil.rmtree(d, ignore_errors=True)
def worker():
    while True:
        with lock:
            if not left: return
            n = left.pop(0)
        try: r = one(n)
        except Exception as e: r = 'error: %r' % e
        with lock: out.append(r); print(n, r, flush=True)
ts = [threading.Thread(target=worker) for _ in range(par)]
for t in ts: t.start(); time.sleep(0.7)
for t in ts: t.join()
dead = sum(r.startswith('DEAD') for r in out)
print('%d starts: %d dead, %d alive' % (len(out), dead, sum(r.startswith('alive') for r in out))); sys.exit(bool(dead))
