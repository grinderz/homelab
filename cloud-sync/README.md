# cloud-sync

Mirrors configured cloud drives into a local tree using rclone in one
container. The examples below use Yandex Disk and Google Drive. Set
remote names, paths and transfer settings in `.env`.

    cloud-sync/
      compose.yaml          container definition
      scripts/loop.sh       entrypoint: sync every remote, sleep INTERVAL, repeat
      scripts/sync.sh       one remote: rclone sync + backup-dir + prune + ping
      config/rclone.conf    remotes and tokens (gitignored)
      .env                  host paths, uid/gid, interval (gitignored)

Layout on disk:

    $DATA_DIR/<remote>/                 current mirror, browse it as files
    $HISTORY_DIR/<remote>/<YYYY-MM-DD>/ what that day's run deleted or overwrote
    $HISTORY_DIR/<remote>/sync.log      rclone log

## Setup

Run Make from the workstation repository root. The examples select
profile `nas` in `~/.config/homelab/source/chezmoi.toml`. Use `HOST=nas` for every
host command. To manage files manually, set `SECRETS_SOURCE := .` in
`local.mk`, prepare `cloud-sync/.env` from [the example](.env.example)
and put any filters in `cloud-sync/config/`. Skip `config.*` and omit
`HOST` for standalone commands.

1. For the managed profile, set paths, UID, GID and transfer settings under
   `[data.hosts.nas.cloud_sync]`. Each optional filter key must match a
   remote in `REMOTES`. Use a list of single-line rclone rules per remote.

   ```toml
   [data.hosts.nas.cloud_sync_filters]
   yandex = ["- /Some folder/**"]
   gdrive = []
   ```

   **Migrating an older profile.** If `REMOTES = "yandex"`, remove the
   old `gdrive = []` placeholder from `cloud_sync_filters`. Check shared
   defaults too. Keep any Yandex rules and omit the table if it is empty.
   Run `make config.check HOST=nas`. It rejects every filter key outside
   `REMOTES`, even when the rule list is empty.

   To clear a deployed filter for an active remote, set its list to `[]`
   and push the update while the remote still exists.
   Removing a key or renaming a remote leaves the old file on both the
   workstation and the host. Review `make config.diff HOST=nas` and move
   obsolete `unmanaged` files outside the local profile before applying,
   verifying or pushing. Check the host separately before reusing a name.
   Run `make config.apply HOST=nas` and `make config.verify HOST=nas`.
   Pushes read `.env` and each `config/<remote>.filter` directly from
   `~/.config/homelab/hosts/nas/cloud-sync/`.

   On the Docker host, verify the intended disks are mounted. Create separate
   `DATA_DIR` and `HISTORY_DIR` directories before the first run. Give
   `PUID:PGID` write access to both and to any restored remote directories.
   The sync creates a lock and log in the history tree before invoking rclone.
2. Keep the token file separate from the rendered settings. On a new
   workstation, use this path for the managed profile. For standalone
   setup, replace the first line with `token_dir=cloud-sync/config`.
   Keep any existing configuration.

   ```sh
   token_dir="${XDG_STATE_HOME:-$HOME/.local/state}/homelab/hosts/nas/pulled/cloud-sync/config"
   mkdir -p -m 700 "$token_dir"
   if [ ! -e "$token_dir/rclone.conf" ] && [ ! -L "$token_dir/rclone.conf" ]; then
     install -m 600 cloud-sync/config/rclone.conf.example "$token_dir/rclone.conf"
   fi
   ```

   Fill in `rclone.conf` with the tokens for each remote.
   - Yandex: on a machine with a browser run `rclone authorize yandex`, copy the
     token line.
   - Google: create an OAuth client (Desktop app) in Google Cloud Console with the
     Drive API enabled. Set the OAuth app to "In production" (Branding needs a
     name, support email and any URL you own; verification is not required) —
     in "Testing" the refresh token dies after 7 days. Then

         rclone authorize drive $(printf '%s' '{"client_id":"ID","client_secret":"SECRET","scope":"drive.readonly"}' | base64 | tr -d '\n=')

     (rclone 1.75 takes the JSON only as unpadded base64). The output is a
     base64 blob too: `base64 -d` it, take the `token` value. `scope =
     drive.readonly` keeps the token unable to touch the drive. In the browser
     expect "Google hasn't verified this app" → Advanced → continue.
   Optional `config/<remote>.filter` (rclone `--filter-from` syntax, host-side
   like `.env`, gitignored) excludes paths, e.g. shared files the owner forbids
   downloading:

       - /Some shared file.docx
       - /Some folder/**
3. For a [new remote host](../README.md#new-host), run `make deploy HOST=nas`
   and `make networks HOST=nas` first. Run `make secrets.push HOST=nas STACK=cloud-sync`
   and then `make secrets.seed-rclone HOST=nas`. The seed reads the private
   `rclone.conf` from step 2 and skips an existing host file. Routine pushes
   only send settings and filters. After rclone refreshes a token,
   `make secrets.pull HOST=nas STACK=cloud-sync` retrieves the host files
   under `~/.local/state/homelab/hosts/nas/pulled/cloud-sync/` on the
   workstation by default. A custom `XDG_STATE_HOME` replaces `~/.local/state`.
   Standalone commands use `cloud-sync/` in the checkout.
4. Dry run from the deployed directory:

       docker compose run --rm --entrypoint rclone cloud-sync sync yandex: /data/yandex --dry-run --config /config/rclone/rclone.conf

5. `docker compose up -d`.

## Host notes

- **Unraid**: Compose Manager plugin (Community Applications) runs compose.yaml
  and starts it with the array (autostart flag in the plugin's project dir).
- **Proxmox**: run it inside an LXC or VM that has docker; point DATA_DIR at the
  mounted datastore.

## Backups

The [Backrest `cloud` plan](../backrest/README.md)
reads the local mirror (`DATA_DIR`) at `/userdata/cloud` and the dated
history (`HISTORY_DIR`) at `/userdata/cloud-history`. Configure the snapshot
schedule and retention in the Backrest plan.
The sync script prunes dated history older than `HISTORY_DAYS` only after
a successful sync of that remote. A failed or skipped run leaves the history
in place until the next successful run.
Restore files to a separate directory so the next sync leaves them intact.

## Operations

With [Komodo image selection](../komodo/README.md#selecting-image-tags-from-github),
check [host autostart](../komodo/README.md#host-autostart) and use
**Procedures → update-cloud-sync** for tag changes. Wait for the loop
to log `sleeping` first. Recreating the container starts another sync cycle
immediately. The separate helper transfer leaves the running loop and
rclone configuration untouched.

Omit `NOTIFY_URL` to use the local notify gateway, set an explicit URL
to change it, or use `NOTIFY_URL = ""` in TOML to disable delivery.
The Gatus heartbeat is independent. A failed run posts to notify (tag `primary`,
then `fallback` when the gateway reports a delivery failure) with the exit code
and the last `ERROR` line; `NOTIFY_OK=1` adds one line per successful run with
the transfer stats. The gateway being down costs one log line, never the sync.
With `HEARTBEAT_URL` and `HEARTBEAT_TOKEN` set, every run also reports
`success=true|false` to the [Gatus external endpoint](../gatus/README.md#checks).
In a Gatus URL ending in `/api/v1/endpoints/cloud-sync_%s/external`,
`Dot_Photos.1` becomes `cloud-sync_dot-photos-1`. The rclone remote,
filter filename and storage directories keep the original spelling.
Other callback formats such as `https://monitor.example/%s` receive the
original name. Leave `HEARTBEAT_URL` empty to disable reports.

For a 24-hour interval, set [`heartbeat = "daily"`](../gatus/README.md#daily-reports)
on each remote if the full sync cycle fits within two hours. The loop sleeps
after all remotes finish. The six-hour example uses an eight-hour heartbeat.

- Logs: `docker logs cloud-sync` (summary) and `$HISTORY_DIR/<remote>/sync.log`.
- Force a run now: `docker compose exec cloud-sync /scripts/sync.sh yandex`.
- Restore a file: it is a plain file under `$DATA_DIR`, or under the dated
  history directory if it was deleted.
- Token refresh: rclone rewrites `config/rclone.conf` itself; that is why the
  directory, not the file, is mounted.
