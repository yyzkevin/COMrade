#!/bin/sh
# run-bridge-test.sh - QEMU end-to-end test of the SERIAL COMRADE.
#
# Boots DOS, installs COMRADE on COM1, drops to the command prompt.  QEMU
# bridges the guest COM1 to a host TCP socket; the Python bridge connects to it
# and drives the box (screen / keys / files / lossless scroll).  COM2 = boot log.
#
#   DOS=msdos   ./run-bridge-test.sh    (default: real MS-DOS 6.22)
#   DOS=freedos ./run-bridge-test.sh    (FreeDOS)
#
# To test a non-COM1 data port, give the agent's options and the matching QEMU
# UART (COM1 is then left unused):
#   COMRADE_ARGS="/com3 /irq 5" DATA_UART="iobase=0x3e8,irq=5" ./run-bridge-test.sh
#
# TCP instead of serial, over an emulated NE2000 and the Crynwr packet driver
# (fetched once into cache/):
#   NET=listen  ./run-bridge-test.sh    agent: /listen 2001 (DHCP); QEMU forwards
#   NET=connect ./run-bridge-test.sh    agent: /connect 10.0.2.2:PORT (DHCP)
# COMRADE_ARGS replaces the agent's options in either mode (e.g. a static /ip).
set -e

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
CACHE="$HERE/cache"
EXE="$ROOT/dist/COMRADE.EXE"
PORT="${BRIDGE_PORT:-7799}"
DOS="${DOS:-msdos}"
PY="$ROOT/.venv/bin/python"
export MTOOLS_SKIP_CHECK=1

[ -f "$EXE" ] || { echo "Build first: (cd $ROOT && . ./env.sh && ./build.sh)"; exit 1; }
[ -x "$PY" ] || PY="python3"
NET="${NET:-}"
case "$NET" in
  "")      DEFARGS="/com1" ;;
  listen)  DEFARGS="/listen 2001" ;;
  connect) DEFARGS="/connect 10.0.2.2:$PORT" ;;
  *) echo "NET must be listen or connect"; exit 1 ;;
esac
COMRADE_ARGS="${COMRADE_ARGS:-$DEFARGS}"
DATA_UART="${DATA_UART:-}"
mkdir -p "$CACHE"

# --- packet driver for NET= (Crynwr NE2000, GPL, loaded as a separate TSR) ---
if [ -n "$NET" ] && [ ! -f "$CACHE/NE2000.COM" ]; then
  echo "Fetching the Crynwr packet driver collection..."
  curl -fsSL -o "$CACHE/pktd11.zip" "http://crynwr.com/drivers/pktd11.zip"
  echo "5dbf0d465c612c0750ad41368dc1d66876edc66f8471c9981a375779622b240c  $CACHE/pktd11.zip" \
    | sha256sum -c - >/dev/null || { echo "pktd11.zip: checksum mismatch"; exit 1; }
  "$PY" -I -c "import sys, zipfile; open(sys.argv[2], 'wb').write(zipfile.ZipFile(sys.argv[1]).read('NE2000.COM'))" \
    "$CACHE/pktd11.zip" "$CACHE/NE2000.COM"
fi

# --- pick a bootable base floppy --------------------------------------------
if [ "$DOS" = "msdos" ]; then
  BASE="$CACHE/md622/MSDOS_6.22/Disk1.img"
  if [ ! -f "$BASE" ]; then
    echo "Fetching MS-DOS 6.22 install disks..."
    curl -fsSL -o "$CACHE/msdos622.zip" \
      "https://archive.org/download/msdos-6.22/MSDOS_6.22.zip"
    "$PY" -c "import zipfile; zipfile.ZipFile('$CACHE/msdos622.zip').extractall('$CACHE/md622')"
  fi
else
  BASE="$CACHE/freedos144.img"
  SIB="/root/dos/test/qemu/cache"
  [ -f "$BASE" ] || { [ -f "$SIB/freedos144.img" ] && cp "$SIB/freedos144.img" "$BASE"; }
  [ -f "$BASE" ] || curl -fsSL -o "$BASE" \
    "https://raw.githubusercontent.com/codercowboy/freedosbootdisks/master/bootdisks/freedos.boot.disk.1.4MB.img"
fi

# --- build the test floppy (keep the base's boot files; swap AUTOEXEC) ------
IMG="$HERE/test.img"
cp "$BASE" "$IMG"
NETDRV="REM"
[ -n "$NET" ] && NETDRV="NE2000 0x60 10 0x300 > COM2"
sed -e "s|/com1|$COMRADE_ARGS|" -e "s|^REM NETDRV|$NETDRV|" -e 's/$/\r/' \
  "$HERE/autoexec.bat" > "$HERE/autoexec.crlf"               # DOS needs CRLF
mcopy -o -i "$IMG" "$HERE/autoexec.crlf" ::AUTOEXEC.BAT
mcopy -o -i "$IMG" "$EXE"                ::COMRADE.EXE
[ -n "$NET" ] && mcopy -o -i "$IMG" "$CACHE/NE2000.COM" ::NE2000.COM

# Seed a small tree of files so the `dir /s` scroll test spans several pages.
printf x > "$HERE/.seed"
for d in SUB1 SUB2 SUB3 SUB4 SUB5; do
  mmd -i "$IMG" "::$d" 2>/dev/null || true
  for n in $(seq 1 18); do mcopy -o -i "$IMG" "$HERE/.seed" "::$d/FILE$n.TXT" 2>/dev/null || true; done
done
rm -f "$HERE/.seed" "$HERE/autoexec.crlf"

# A tiny program that block-writes ~15 KB to stdout via INT 21h AH=40h, for the
# lossless large-output capture test (this is the path `type`/compilers use).
"$PY" - "$HERE/big40.com" <<'PYEOF'
import sys
msg = b"".join(b"BIG40 line %03d block-write-marker ............\r\n" % i for i in range(300))
dx = 0x0111
code = bytes([0xB4,0x40,0xBB,0x01,0x00,0xB9,len(msg)&0xFF,(len(msg)>>8)&0xFF,
              0xBA,dx&0xFF,dx>>8,0xCD,0x21,0xB4,0x4C,0xCD,0x21])
open(sys.argv[1],"wb").write(code+msg)
PYEOF
mcopy -o -i "$IMG" "$HERE/big40.com" ::BIG40.COM
rm -f "$HERE/big40.com"

rm -f "$HERE/serial.txt"
echo "Running ${NET:-serial} bridge e2e (QEMU, DOS=$DOS) COMRADE $COMRADE_ARGS <-> tcp:$PORT ..."
cd "$ROOT"
PYTHONPATH="$ROOT" "$PY" "$HERE/e2e_qemu.py" --img "$IMG" --port "$PORT" --serial "$HERE/serial.txt" \
  --data-uart "$DATA_UART" --net "$NET"
rc=$?

echo
echo "================= DOS boot log (COM2) ================="
tr -d '\r' < "$HERE/serial.txt" 2>/dev/null || true
echo "======================================================"
exit $rc
