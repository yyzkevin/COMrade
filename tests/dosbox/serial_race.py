#!/usr/bin/env python3
"""COMRADE.EXE in DOSBox-X, asked again and again with requests that run into its answers, while a program in front holds interrupts off now and
then, as games do.  The serial link has to survive all of it.   python3 tests/dosbox/serial_race.py <COMRADE.EXE> [seconds]
Needs dosbox-x and Xvfb.  (The line that must fall for the PIC to see it rise: src/serial.cpp, uart_isr.)"""
import os, random, shutil, socket, subprocess, sys, tempfile, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..'))
from comrade import protocol as P
exe, secs = sys.argv[1], float(sys.argv[2]) if len(sys.argv) > 2 else 60
d = tempfile.mkdtemp(); shutil.copy(exe, d + '/COMRADE.EXE')
# BUSY.COM: cli, about n loops, sti, the same again; for good.
open(d + '/BUSY.COM', 'wb').write(bytes([0xFA, 0xB9, 0x00, 0x08, 0xE2, 0xFE, 0xFB, 0xB9, 0x00, 0x20, 0xE2, 0xFE, 0xEB, 0xF2]))
l = socket.socket(); l.bind(('127.0.0.1', 0)); l.listen(1); port = l.getsockname()[1]
env = dict(os.environ, SDL_AUDIODRIVER='dummy', HOME=d); log = open(d + '/log', 'w')
vm = subprocess.Popen(['xvfb-run', '-a', 'dosbox-x', '-fastlaunch', '-set', 'cycles=fixed 30000', '-set', f'serial1=nullmodem server:127.0.0.1 port:{port} transparent:1',
    '-c', f'mount c {d}', '-c', 'c:', '-c', 'COMRADE /COM1', '-c', 'BUSY'], env=env, stdout=log, stderr=log)
random.seed(1)
try:
    l.settimeout(60); s, _ = l.accept(); s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1); s.settimeout(0.002)
    fr = P.SerialFramer(); sent = got = 0; last = None; t0 = time.time(); start = None; nxt = 0
    while True:
        now = time.time()
        if now >= nxt:
            s.sendall(P.encode_serial(P.Op.PING, sent & 0xFFFF, crc=True)); sent += 1
            nxt = now + (0.5 if last is None else random.uniform(0.0005, 0.006))
        try: fr.feed(s.recv(4096))
        except socket.timeout: pass
        n = len(fr.frames())
        if n: got += n; last = time.time(); start = start or last
        if last is None and now - t0 > 60: print('it never answered'); print(open(d + '/log').read()[-1500:]); sys.exit(2)
        if last and now - last > 5:   # silent: does it come back once it's left alone?
            time.sleep(3)
            try:
                while s.recv(4096): pass
            except socket.timeout: pass
            back = 0
            for i in range(10):
                s.sendall(P.encode_serial(P.Op.PING, 7, crc=True)); time.sleep(0.5)
                try: fr.feed(s.recv(4096)); back += len(fr.frames())
                except socket.timeout: pass
            print('DEAD after %.1f s: %d asked, %d answers; asked 10 times more, one at a time: %d answers' % (last - start, sent, got, back)); sys.exit(1)
        if start and now - start > secs: print('alive after %.0f s: %d asked, %d answers' % (secs, sent, got)); sys.exit(0)
finally:
    vm.terminate(); subprocess.run(['pkill', '-x', 'dosbox-x'])
