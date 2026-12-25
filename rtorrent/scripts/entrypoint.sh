#!/bin/sh
set -eu

# The image silently disables authentication when an htpasswd file is empty.
if [ ! -s /passwd/rutorrent.htpasswd ]; then
    echo "Create /passwd/rutorrent.htpasswd before starting ruTorrent (see README.md)" >&2
    exit 1
fi

# Keep the two unpublished nginx services closed to other Docker clients.
# A comment-only password file has no users and survives the image's init.
for service in rpc webdav; do
    file=/passwd/$service.htpasswd
    if [ ! -s "$file" ]; then
        printf '# No logins configured\n' > "$file"
    fi
done

if [ ! -s /homelab/rtorrent/rtorrent.rc ] || [ ! -r /homelab/scripts/move-complete.sh ]; then
    echo "Missing rTorrent configuration or completion script" >&2
    exit 1
fi

exec /init
