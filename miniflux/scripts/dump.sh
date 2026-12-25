#!/bin/sh
# dump.sh: pg_dump the miniflux database once a day into /dumps, keep the last
# $KEEP files. This logical backup runs while PostgreSQL is online,
# independently of Backrest's snapshot of the stopped database.
set -eu
umask 077
[ -d /dumps ] || { echo "Missing dump directory" >&2; exit 1; }
# Use the bind mount's owner for new archives.
if [ "$(id -u)" = 0 ] && [ "$(stat -c %u /dumps)" != 0 ]; then
    exec gosu "$(stat -c '%u:%g' /dumps)" "$0" "$@"
fi

# Only the daily job owns these names. Manual archives must neither count
# towards retention nor mask a stale daily dump.
daily_dumps() {
    # A clock correction can leave dates in the future. Preserve them for
    # inspection without letting them displace today's verified archive.
    latest=$1
    shift
    find /dumps -maxdepth 1 -type f -size +0c \
        -name 'miniflux-[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].dump' "$@" |
        LC_ALL=C awk -v latest="$latest" '$0 <= latest'
}

fresh_dumps() {
    daily_dumps "$1" -mmin -1560 ! -mmin -0
}

if [ "${1:-}" = --healthcheck ]; then
    fresh_dumps "/dumps/miniflux-$(date +%F).dump" | grep -q .
    exit
fi

[ "$KEEP" -gt 0 ] || { echo "KEEP must be positive" >&2; exit 1; }

# The postgres image sends SIGINT on stop. As PID 1, use interruptible
# waits so stopping the container doesn't have to time out and kill it.
tmp=/dumps/.miniflux.dump.tmp
child=
writing=0
cleanup() {
    if [ -n "$child" ]; then
        kill -TERM "$child" 2>/dev/null || :
    fi
    if [ "$writing" = 1 ]; then
        rm -f "$tmp"
    fi
}

run() {
    "$@" &
    child=$!
    rc=0
    wait "$child" || rc=$?
    child=
    return "$rc"
}

trap 'exit 0' INT TERM
trap cleanup EXIT

while :; do
    if [ -n "${DUMP_MARKER:-}" ] && [ ! -f "/dumps/$DUMP_MARKER" ]; then
        echo "Dump volume marker missing" >&2
        exit 1
    fi
    f=/dumps/miniflux-$(date +%F).dump
    delay=1h
    for path in "$f" "$tmp"; do
        if [ -L "$path" ] || { [ -e "$path" ] && [ ! -f "$path" ]; }; then
            echo "Unexpected dump file type at $path" >&2
            exit 1
        fi
    done
    if fresh_dumps "$f" | grep -Fxq "$f"; then
        echo "$(date '+%F %T') found $f, checking again in $delay"
    else
        writing=1
        if run timeout -k 10 900 pg_dump -w -h db -U miniflux -Fc -f "$tmp" miniflux &&
            run timeout -k 10 900 pg_restore -f /dev/null "$tmp"; then
            mv "$tmp" "$f"
            echo "$(date '+%F %T') dumped $(du -h "$f" | cut -f1) $f"
            # Compare as decimal even when KEEP has leading zeros.
            daily_dumps "$f" | LC_ALL=C sort -r | awk -v keep="$KEEP" 'NR > keep' | xargs -r rm -f
        else
            rm -f "$tmp"
            delay=5m
            echo "$(date '+%F %T') dump failed, retrying in $delay" >&2
        fi
        writing=0
    fi
    run sleep "$delay"
done
