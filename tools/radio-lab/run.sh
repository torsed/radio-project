#!/bin/bash
set -eu
if [ -n "${LAB_LIBS:-}" ]; then export DYLD_LIBRARY_PATH="$LAB_LIBS"; fi
here="$(cd "$(dirname "$0")" && pwd)"
export PYTHONDONTWRITEBYTECODE=1 SOCKET_PAUSE=0.01 LAB_PORT=29800
python3 "$here/prepare.py" "$1" "$2"
cd "$1"
icecast -c lab.xml >ice.log 2>&1 &
ic=$!
cleanup() {
    if [ -n "${liq:-}" ]; then kill "$liq" 2>/dev/null || true; fi
    kill "$ic" 2>/dev/null || true
}
trap cleanup EXIT
sleep 2
kill -0 "$ic"
args=()
if [ -n "${LIQUIDSOAP_LIB_DIR:-}" ]; then args=(--stdlib "$LIQUIDSOAP_LIB_DIR/stdlib.liq"); fi
liquidsoap "${args[@]}" test.liq >ls.log 2>&1 &
liq=$!
sleep 8
kill -0 "$ic" "$liq"
python3 "$here/measure.py" 100 >measure.log
python3 "$here/analyze.py" "$(head -1 measure.log)" 100
