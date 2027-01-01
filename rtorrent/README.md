# rTorrent and ruTorrent

The [Crazy Max image](https://github.com/crazy-max/docker-rtorrent-rutorrent/releases/tag/5.3.25-0.16.28-r0)
contains ruTorrent 5.3.25 and rTorrent/libtorrent 0.16.28. Use a published
version tag. Check [Docker Hub](https://hub.docker.com/r/crazymax/rtorrent-rutorrent/tags)
before switching, as [rTorrent 0.16.29](https://github.com/rakshasa/rtorrent/releases/tag/v0.16.29)
includes security fixes. Keep the UI private. The [Renovate rule](../renovate.json)
tracks both halves of the tag. It rejects a ruTorrent upgrade that would
downgrade rTorrent, even across minor releases. Review the rule when
rTorrent reaches 1.x.

Renovate can pick a newer ruTorrent tag before applying the downgrade
rule. If that tag is blocked, it can also miss a valid rTorrent update
in the same group. For example, from `5.3.25-0.16.28` the candidate
`5.3.26-0.16.27` can hide `5.3.25-0.16.29`. These are test candidates.
Check the published tags manually when an expected update is missing.

## Paths and behaviour

Set host paths in `.env`. Keep the paths inside the container unchanged when
moving disks or hosts. The session records absolute paths for each download.

| Host | Container | Use |
| --- | --- | --- |
| `STATE_DIR/data` | `/data` | Session, logs and ruTorrent settings |
| `STATE_DIR/passwd` | `/passwd` | nginx password files |
| `INCOMING_DIR/<category>` | `/incoming/<category>` | Drop a `.torrent` here |
| `DOWNLOADS_DIR` | `/downloads` | Work area, usually SSD |
| Category directories such as `MUSIC_DIR` | `/music`, `/ebook`, etc. | Completed downloads on HDD |
| `MUSIC_LIB_DIR`, `EBOOK_LIB_DIR`, `TV_LIB_DIR` | `/music-lib`, `/ebook-lib`, `/tv-lib` | Manual destinations |

[rtorrent.rc](config/rtorrent.rc) checks the nine inboxes every ten seconds.
It loads torrents stopped, sets the category label and removes the submitted
metafile. Session saves are asynchronous. Keep a separate copy of any
irreplaceable metafile until the session is saved. Start the download in ruTorrent.
For uploads through the UI, assign a category before starting.

After the hash check, [move-complete.sh](scripts/move-complete.sh) moves
one file or directory from `/downloads` to the matching category. The move
is synchronous. A large transfer between disks can delay UI requests.
If the label is unknown or the target already exists, the hook leaves
the original path in the session. Check both locations after an interrupted
transfer. A cross-disk move can leave a partial destination.

To move a download into a library, use ruTorrent's **Save to** action
with **Move data files**. Changing its label alone does not move an existing download.
These directories hold the actual files. **Remove** keeps the files.
Use **Remove and delete data** only when the files can be discarded.
Before a migration, check the old client for automatic deletion hooks.

The image supplies the socket, peer port, session and save timer. It reads
the repository config via `XDG_CONFIG_HOME` after that bootstrap. Keep
`system.file_name.allow_legacy_utf8` enabled for torrents with alternative
`name.utf-8` or `path.utf-8` entries. AutoTools is disabled to keep one
completion handler. HTTPS certificate verification is enabled.

## Prepare

Run Make from the workstation repository root. The examples select
profile `nas` in `~/.config/homelab/source/chezmoi.toml`. Use `HOST=nas` for each
host command in this guide. For an existing installation, leave the old
client running during preparation.

1. Set the keys from [`.env.example`](.env.example) under
   `[data.hosts.nas.rtorrent]`. The push reads the rendered settings
   directly from `~/.config/homelab/hosts/nas/rtorrent/.env`.
   For a standalone install, copy `rtorrent/.env.example` to `rtorrent/.env`
   and set `SECRETS_SOURCE := .` in `local.mk`. Skip `config.*` and omit
   `HOST` in standalone mode.
   Set the host paths, `PUID`, `PGID` and timezone. Choose a **new**
   `STATE_DIR` outside the repo.
   The example uses Unraid's `99:100`. The image adjusts ownership of its
   writable state, so leave its startup user unchanged.

   For the managed profile, review the changed paths and types locally
   before applying. The diff omits file contents.

   ```sh
   make config.status HOST=nas
   make config.diff HOST=nas
   make config.apply HOST=nas
   make config.verify HOST=nas
   ```
2. On the host, create `STATE_DIR/data` and `STATE_DIR/passwd`. Restrict
   access to the parent directory. Ensure all data mounts exist and are
   writable by the configured user. Under `INCOMING_DIR` create `tv`, `music`,
   `ebook`, `iso`, `movie`, `software`, `animation`, `ns-games` and `old-games`.
   Keep the inboxes empty during migration. The image reserves `complete`
   and `temp` in the downloads directory.
3. Check and transfer the stack, then pull the image. On a new host,
   [deploy the repository](../README.md#new-host) first so the destination
   directory and shared network exist.

   ```sh
   make lint
   make deploy.diff HOST=nas STACK=rtorrent
   make deploy HOST=nas STACK=rtorrent
   make secrets.push HOST=nas STACK=rtorrent
   make compose.rtorrent HOST=nas ARGS='config -q'
   make compose.rtorrent HOST=nas ARGS=pull
   ```

4. Create the web login once. Store the password in `passp` under
   `service/rutorrent/<docker-host>:<port>` with the password on the first
   line and `login: rtorrent` on the next line. Substitute your own host
   and port. The command bypasses the normal entrypoint and reads the
   password from stdin. Omit `-c` when changing an existing password.
   If `passp` is unavailable, substitute `pass` after running
   `export PASSWORD_STORE_DIR="${PASSWORD_STORE_DIR:-$HOME/sync/pass}"`.

   ```sh
   entry='service/rutorrent/<docker-host>:81'
   password=$(passp show "$entry" | sed -n '1p')
   test -n "$password" && printf '%s\n' "$password" |
     make compose.rtorrent HOST=nas ARGS='run --rm -T --no-deps --entrypoint htpasswd rtorrent -iBc -C 12 /passwd/rutorrent.htpasswd rtorrent'
   unset password
   ```

Only the UI and TCP peer port are published. DHT is disabled. XMLRPC and
WebDAV have no logins by default. The UI defaults to loopback. Forward the
example port with `ssh -N -L 8081:127.0.0.1:81 <docker-host>` and open
`http://127.0.0.1:8081`. For direct LAN access, set `WEB_BIND` to a host
address. An explicit `WEB_BIND=` uses Docker's default binding on all
interfaces. Keep HTTP on a trusted network and use TLS for remote access.

For a fresh installation, run `make up.rtorrent HOST=nas`. For an existing session
complete the next steps first.

## Migrate from linuxserver/rutorrent

1. Record torrent counts, active and stopped states, labels and data paths.
   Wait for moves and hash checks to finish. Pause new submissions and
   disable the legacy container's autostart. Avoid backup or update windows
   that could restart it. Stop it cleanly in the host UI and keep it for rollback.
2. Take a backup of the stopped legacy appdata. From the deployed `rtorrent/`
   directory on the host, copy the session. Substitute the actual legacy
   container name, session directory and new `STATE_DIR`.

   ```sh
   ./scripts/copy-session.sh rutorrent \
     /srv/legacy/rtorrent/session \
     /srv/appdata/rtorrent
   ```

   The helper requires Docker, rsync and GNU find and mv. It checks session
   filenames and both resume files, rejects metadata without a matching
   torrent, verifies the copy and refuses to merge sessions.
   The source directory may be a symlink. Both the source and the staged
   copy must contain only regular files.
   The result lives under `STATE_DIR/data/rtorrent/.session`. Never point
   both clients at one session. The image removes the session lock at startup.
   Leave the old web profile behind and configure ruTorrent 5 separately.

   If `rtorrent.lock` remains after a clean stop, confirm the old container
   exited and no process uses the session. Extract the session from the
   verified backup into a fresh private directory, excluding that lock.
   Pass the extracted directory to the helper. Compare the restored files
   with the stopped session, ignoring only the lock. Preserve the original.
3. Start only the new stack and check its health and logs.

   ```sh
   make up.rtorrent HOST=nas
   make compose.rtorrent HOST=nas ARGS=ps
   make logs.rtorrent HOST=nas
   ```

4. Allow time for session loading before checking the UI. Compare the counts
   with the baseline and check for invalid session data,
   missing paths and tracker errors. Include stopped torrents, non-ASCII names,
   a single file, a folder, the libraries and any completed items left in
   `/downloads`. Test a disposable torrent through an inbox, a manual move
   and ordinary removal before resuming normal activity.
5. Check the first [Backrest](../backrest/README.md) `appdata` snapshot
   after migration. Exclude the new `rtorrent` container from Unraid Appdata
   Backup.

## Backups

The [Backrest `appdata` plan](../backrest/README.md#direct-appdata-snapshots)
runs on its configured schedule or on **Backup now**.
If rTorrent is running, Quiesce stops it cleanly and restarts it after
the snapshot. Restic reads `STATE_DIR/data` and
`STATE_DIR/passwd` directly, including the hidden `data/rtorrent/.session/`
directory. A container that was already stopped stays stopped.

Keep all 14 bulk mounts, including the manual libraries, outside the
appdata sources. `make backup.configure HOST=nas` rejects overlapping paths.
For recovery, keep rTorrent stopped and
restore both directories from the same snapshot into a fresh `STATE_DIR`.
Reconnect the original data paths before starting the client, then check
the session for missing files.

## Komodo updates

With [image selection](../komodo/README.md#selecting-image-tags-from-github)
enabled, review the `rtorrent` row of `make komodo.plan HOST=nas`. The first
half of `X.Y.Z-0.A.B` identifies ruTorrent, the second identifies rTorrent.
The procedure compares both versions numerically and keeps a whole image
tag throughout `config`, `pull` and `up`.

For example, with `5.3.25-0.16.28` deployed, a GitHub candidate
`5.3.26-0.16.27` appears as ignored because rTorrent would go backwards.
The reverse conflict is handled the same way. An HTTP 404 appears as
`GitHub missing (404)`, which is expected before the first merge. In either
case the deployed tag can be used only if neither component is older than
the installed version. An unexpected tag format, including rTorrent 1.x,
requires manual review and stops the procedure.

Before changing the image, check [host autostart](../komodo/README.md#host-autostart)
and verify a recent [backup](#backups) of the
stopped session. Run **Procedures → update-rtorrent** outside the backup
window. With Backrest managed on the same host, the procedure checks
Quiesce immediately before `up`. Afterwards check container health, the
ruTorrent login prompt and the session for missing torrents. A rebuild
under the same tag can also cause Compose to recreate the container.

## Rollback and updates

For rollback, run `make down.rtorrent HOST=nas` and confirm the new client
has stopped. If Komodo manages it, first follow the maintenance checks
below and append `KOMODO_BYPASS=1` to that command. If any real
files were moved since cutover, reconcile their paths with the saved session
before restarting the old container in the host UI. Restore the previous
autostart setting. Keep the new state for diagnosis. The old deletion hook
becomes active again when the old container starts.

For an unmanaged image update, back up the stopped session, change the tag, run
`make deploy.diff HOST=nas STACK=rtorrent`, `make deploy HOST=nas STACK=rtorrent` and
`make update.rtorrent HOST=nas`. After editing
only `rtorrent.rc`, deploy it and use `make restart.rtorrent HOST=nas` to reload it
on an unmanaged host.

### Reloading the configuration under Komodo

Changing only `rtorrent.rc` can leave the Compose model and image unchanged.
An ordinary procedure can then keep the old process. For this one restart,
verify a recent [session backup](#backups), record torrent counts, rule out
concurrent deployments and keep the previous configuration for rollback.
If Backrest is present, pause schedules, wait for any active job to finish
and check that Quiesce is idle immediately before restarting. The
[explicit bypass](../komodo/README.md#routine-updates-and-recovery) skips
the automatic idle check.

```sh
make deploy.diff HOST=nas STACK=rtorrent
# Continue only if the configuration change is the intended difference.
make deploy HOST=nas STACK=rtorrent
make backup.preflight HOST=nas  # when Backrest is present, stop on failure
make restart.rtorrent HOST=nas KOMODO_BYPASS=1
```

Check the changed setting, health, ruTorrent authentication and torrent
counts before resuming schedules. A restart keeps the same container and
image. Use the [update procedure](#komodo-updates) for image changes.
