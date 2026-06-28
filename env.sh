# Source this to put OpenWatcom (DOS 16-bit cross target) on PATH.
#   . ./env.sh
export WATCOM=/root/watcom
export PATH="$WATCOM/binl64:$PATH"
export INCLUDE="$WATCOM/h"
export EDPATH="$WATCOM/eddat"
export WIPFC="$WATCOM/wipfc"
