"""src/keys.cpp's queue, compiled for this computer with the BIOS buffer in an array: keys_pump() interrupted anywhere by
another one (the serial ISR during the INT 28h idle hook) must never type a key twice, lose one or change their order."""
import pathlib
import re
import shutil
import subprocess

import pytest

SRC = pathlib.Path(__file__).parent.parent / "src" / "keys.cpp"

HARNESS = r'''
#include <stdio.h>
#include <stdint.h>
#include <string.h>
static uint8_t mem[0x100]; static int off, step, at; static void isr(void);
/* An interrupt can come wherever interrupts are on: before every look at the queue or the buffer, if they are. */
static void tick(void) { if (!off && at >= 0 && step++ == at) { at = -1; isr(); } }
static void _disable(void) { tick(); off = 1; }
static void _enable(void) { off = 0; tick(); }
static unsigned peekw(unsigned o) { tick(); return mem[o] | mem[o + 1] << 8; }
static void pokew(unsigned o, unsigned v) { tick(); mem[o] = v; mem[o + 1] = v >> 8; tick(); }
#define PEEKW(s, o) peekw(o)
#define POKEW(s, o, v) pokew(o, v)
static int inp(int p) { return 0; } static void outp(int p, int v) {}
%s
static char got[4096]; static int n; static const char *next;
static void send(const char *s, int len) { uint8_t p[64]; for (int i = 0; i < len; i++) { p[2 * i] = 1; p[2 * i + 1] = s[i]; } keys_inject(p, len); }
static void isr(void) { int was = off; off = 1; const char *s = next; next = ""; send(s, strlen(s)); off = was; }
static void drain(void) { for (;;) { unsigned h = mem[0x1a], t = mem[0x1c]; if (h == t) return; got[n++] = mem[h]; h += 2; if (h >= 0x3e) h = 0x1e; mem[0x1a] = h; } }
int main() {
  const char *first = "RESCAN;CD \\GAMES\\DOOM;NE2000 0x60 10 0x300;", *late = "PDIPX AND MORE THAN FITS;"; char want[200]; int bad = 0;
  for (int i = 0; i < 120; i++) {
    memset(mem, 0, sizeof mem); mem[0x1a] = mem[0x1c] = 0x1e; deferHead = deferTail = 0; n = off = step = 0; at = -1;
    for (const char *p = first; *p; ) { int l = strlen(p) < 4 ? strlen(p) : 4; send(p, l); p += l; keys_pump(); drain(); }
    send(late, 20);                       /* more than the BIOS buffer takes: some wait in the queue */
    drain(); next = late + 20; step = 0; at = i;
    keys_pump();                          /* the idle hook, interrupted at step i */
    at = -1; isr();                       /* (it didn't come to that) */
    for (int k = 0; k < 40; k++) { drain(); keys_pump(); }
    drain(); got[n] = 0; snprintf(want, sizeof want, "%%s%%s", first, late);
    if (strcmp(got, want)) { if (!bad++) printf("interrupted at step %%d: %%s\n", i, got); }
  }
  printf("%%d bad\n", bad); return bad != 0;
}
'''


@pytest.mark.skipif(not shutil.which("g++"), reason="needs g++")
def test_an_interrupted_pump_types_every_key_once(tmp_path):
    code = re.sub(r"^#include.*$", "", SRC.read_text(), flags=re.M)
    f = tmp_path / "k.cpp"
    f.write_text(HARNESS % code)
    subprocess.run(["g++", "-w", "-o", str(tmp_path / "k"), str(f)], check=True)
    r = subprocess.run([str(tmp_path / "k")], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout
