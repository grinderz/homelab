#!/bin/sh
# Called by rTorrent with d.data_path, the ruTorrent label and d.name.
set -eu

fail() {
    echo "rTorrent move skipped: $1" >&2
    exit 1
}

source_path=${1%/}
label=$2
case "$label" in
    tv|music|ebook|iso|movie|software|animation|ns-games|old-games) ;;
    *) fail "missing or unsupported category" ;;
esac

# Only direct children of the staging area are eligible. ruTorrent manages
# manual moves, including favourites, independently of this hook.
case "$source_path" in
    /downloads/*) name=${source_path#/downloads/} ;;
    *) fail "outside /downloads" ;;
esac
case "$name" in
    ''|.|..|*/*|complete|temp) fail "invalid or reserved name" ;;
esac
# d.directory.set appends the original name even if a folder was renamed.
[ "$name" = "$3" ] || fail "renamed torrent root"
[ ! -L "$source_path" ] || fail "source is a symlink"
[ -d "/$label" ] && [ ! -L "/$label" ] || fail "destination unavailable"

# GNU mv must return failure on any collision, including an empty directory.
exec mv -T --update=none-fail -- "$source_path" "/$label/$name"
