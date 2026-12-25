#!/bin/sh
# Run once on the Docker host. Never read or modify the log contents.
set -eu
export LC_ALL=C

log_bytes() {
    case "$1" in
        none) echo 0; return ;;
        json-file) ;;
        *) return 1 ;;
    esac
    if [ "$2" = created ] && [ -z "$3" ]; then
        echo 0
        return
    fi
    # stat can succeed without permission to list rotations in the directory.
    [ -n "$3" ] && [ -r "${3%/*}/" ] || return 1
    total=0
    for file in "$3" "$3".[0-9]*; do
        if [ "$file" != "$3" ]; then
            suffix=${file#"$3".}
            case "${suffix%.gz}" in *[!0-9]*) continue ;; esac
        fi
        [ -f "$file" ] && [ ! -L "$file" ] || return 1
        bytes=$(stat -c %s -- "$file" 2>/dev/null) || return 1
        total=$((total + bytes))
    done
    echo "$total"
}

ids=$(docker container ls --all --quiet --no-trunc)
if [ -z "$ids" ]; then
    echo 'No containers.'
    exit 0
fi

# Request only the fields needed here. Docker may emit partial results on error.
format='{{.Name}}|{{.State.Status}}|{{.SizeRootFs}}|{{.SizeRw}}|{{.HostConfig.LogConfig.Type}}|{{.LogPath}}'
# shellcheck disable=SC2086 # One argument per hex container ID.
records=$(docker container inspect --size --format "$format" $ids)
rows=$(
    while IFS='|' read -r name state root writable driver path; do
        if ! [ "$root" -ge "$writable" ] || ! [ "$writable" -ge 0 ]; then
            echo "Invalid Docker sizes for $name" >&2
            exit 1
        fi
        logs=$(log_bytes "$driver" "$state" "$path") || logs='?'
        extra=$writable
        if [ "$logs" != '?' ]; then extra=$((extra + logs)); fi
        echo "$extra ${name#/} $state $((root - writable)) $writable $logs"
    done <<EOF
$records
EOF
)

sorted=$(printf '%s\n' "$rows" | sort -k1,1nr -k2,2)
awk '
function size(bytes, i) {
    for (i = 1; bytes >= 1024 && i < 6; i++) bytes /= 1024
    return sprintf(i == 1 ? "%d%s" : "%.1f%s", bytes, unit[i])
}
BEGIN {
    split("B KiB MiB GiB TiB PiB", unit)
    fmt = "%-25s %-10s %10s %10s %10s %11s\n"
    printf fmt, "CONTAINER", "STATE", "IMAGE", "WRITABLE", "LOGS", "EXTRA"
}
{
    unknown = ($6 == "?")
    printf fmt, $2, $3, size($4), size($5), unknown ? "?" : size($6), (unknown ? ">=" : "") size($1)
    writable += $5
    logs += $6
    if (unknown) prefix = ">="
}
END {
    printf fmt, "TOTAL", NR, "-", size(writable), prefix size(logs), prefix size(writable + logs)
}
' <<EOF
$sorted
EOF

# Keep the following line last. Make checks it before running this script.
# End of docker-usage.sh
