#!/bin/sh
# One-time migration on the Docker host. Never run from container startup.
set -eu

fail() {
    echo "$1" >&2
    exit 1
}

[ "$#" -eq 3 ] || fail "Usage: $0 OLD_CONTAINER OLD_SESSION_DIR NEW_STATE_DIR"
old=$1
src=$2
state=$3
dest=$state/data/rtorrent/.session

check_stopped() {
    [ "$(docker inspect --type container -f '{{.State.Status}}' "$old")" = exited ] ||
        fail "Stop the legacy container cleanly first"
    [ ! -e "$src/rtorrent.lock" ] || fail "Source session still has a lock"
}

check_stopped
[ -d "$src" ] && [ -d "$state/data" ] || fail "Missing source or new data directory"
[ ! -e "$dest" ] && [ ! -L "$dest" ] || fail "Refusing to merge or replace a session"

# Follow a symlink to the session itself, just as rsync does with a trailing
# slash. No links or subdirectories are allowed inside either copy.
check_session() {
    unexpected=$(find -H "$1" -mindepth 1 ! -type f -print -quit)
    [ -z "$unexpected" ] || fail "Only regular files are expected in the session directory"

    # rTorrent ignores filenames outside its uppercase infohash format.
    count=0
    for torrent in "$1"/*.torrent; do
        hash=${torrent##*/}
        hash=${hash%.torrent}
        [ "${#hash}" -eq 40 ] || fail "Expected a 40-character infohash for every .torrent"
        case "$hash" in
            *[!0123456789ABCDEF]*) fail "Invalid session filename. Expected uppercase hexadecimal" ;;
        esac
        [ -s "$torrent" ] && [ -s "$torrent.rtorrent" ] && [ -s "$torrent.libtorrent_resume" ] ||
            fail "Expected non-empty .torrent, .rtorrent and .libtorrent_resume files for every download"
        count=$((count + 1))
    done
    # A missing .torrent is invisible to the loop above. Its resume files
    # still indicate a download that would be lost from the new session.
    for metadata in "$1"/*.torrent.rtorrent "$1"/*.torrent.libtorrent_resume; do
        [ -f "$metadata" ] || continue
        [ -s "${metadata%.*}" ] || fail "Session metadata without its .torrent file"
    done
}

check_session "$src"
expected=$count

# Copy into a sibling first. A failed transfer must never become the session.
mkdir -p "$state/data/rtorrent"
tmp=$(mktemp -d "$state/data/rtorrent/session-copy.XXXXXXXX")
rsync -a --exclude=/rtorrent.lock "$src/" "$tmp/"
# Dry-run with deletion detection also reports entries lost from the source.
changes=$(rsync -aci --dry-run --delete --exclude=/rtorrent.lock "$src/" "$tmp/")
[ -z "$changes" ] || fail "Session changed during copy. Check $tmp before retrying"
check_session "$tmp"
[ "$count" = "$expected" ] || fail "Torrent count changed during copy. Check $tmp"
check_stopped
mv -T -n -- "$tmp" "$dest"
[ ! -d "$tmp" ] || fail "Destination appeared during copy"
printf 'Copied and checked %s torrents in %s\n' "$count" "$dest"
