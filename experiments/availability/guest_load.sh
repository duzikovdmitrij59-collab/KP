#!/bin/sh
# Runs only in the temporary Alpine guest. No packages or disk installation.
set -eu
API='__API__'
TOKEN='__TOKEN__'
OP='__OP__'
ROOT=/tmp/cw-availability-agent
mkdir "$ROOT" 2>/dev/null || exit 0
cleanup() {
    [ -z "${LOAD_PID:-}" ] || kill "$LOAD_PID" 2>/dev/null || true
    rm -f /dev/shm/cw-availability-memory.bin
    rm -rf "$ROOT"
}
trap cleanup EXIT INT TERM
get() { wget -q -T 8 -O - "$API/guest/$TOKEN/$OP/$1"; }
get connected >/dev/null
limit=$(( $(date +%s) + 900 ))
while [ "$(date +%s)" -lt "$limit" ]; do
    control=$(get control 2>/dev/null || echo STOP)
    [ "$control" != STOP ] || exit 0
    [ "$control" != RUN ] || break
    sleep 1
done
[ "${control:-STOP}" = RUN ] || exit 1
dd if=/dev/urandom of=/dev/shm/cw-availability-memory.bin bs=1048576 count=192 2>"$ROOT/dd.log"
( while :; do sha256sum /dev/shm/cw-availability-memory.bin >/dev/null; done ) &
LOAD_PID=$!
get loaded >/dev/null
limit=$(( $(date +%s) + 300 ))
while [ "$(date +%s)" -lt "$limit" ] && kill -0 "$LOAD_PID" 2>/dev/null; do
    cpu=$(awk '/^cpu /{sum=0;for(i=2;i<=9;i++)sum+=$i;print sum "," $5+$6;exit}' /proc/stat)
    mem=$(awk '/MemAvailable:/{print $2}' /proc/meminfo)
    bytes=$(wc -c </dev/shm/cw-availability-memory.bin)
    control=$(get "beat?cpu=$cpu&available_kib=$mem&bytes=$bytes" 2>/dev/null || echo STOP)
    [ "$control" != STOP ] || break
    sleep 3
done
get stopped >/dev/null 2>&1 || true
