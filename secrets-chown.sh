#!/bin/sh
# Runs on the host after secrets.push, from the repo copy. rsync created each
# <stack>/.env and config file as the ssh user with mode 600; chown them to the
# PUID:PGID the stack's .env names so the service can read them. Safe to rerun.
set -eu
for stack do
    env=$stack/.env
    [ -f "$env" ] || continue
    uid=$(sed -n 's/^PUID=//p' "$env")
    gid=$(sed -n 's/^PGID=//p' "$env")
    # Match notify/compose.yaml even when only one ID is supplied.
    default=0
    if [ "$stack" = notify ]; then default=1000; fi
    owner=${uid:-$default}:${gid:-$default}
    chown -R "$owner" "$env"
    if [ -d "$stack/config" ]; then
        chown -R "$owner" "$stack/config"
    fi
done
# End of secrets-chown.sh
