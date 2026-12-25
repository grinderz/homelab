# miniflux

[Miniflux](https://miniflux.app) runs with a dedicated PostgreSQL database
and a daily dump service. PostgreSQL stores its data in `DATA_DIR/19/docker` and uses
only the stack's internal network. The app also joins `proxy` for the Gatus
check at `http://miniflux:8080/healthcheck`.

    miniflux/
      compose.yaml          miniflux 2.3 + postgres 19 + daily pg_dump sidecar
      scripts/dump.sh       the dump loop
      .env                  PORT, DATA_DIR, DUMP_DIR, DUMP_MARKER, DUMP_KEEP, TZ, DB_PASSWORD

## Setup

The deployment host needs Docker Engine 25+ (API 1.44+) and Docker Compose
2.24.0+ for `healthcheck.start_interval`. On a new host, check the versions
with `docker version` and `docker compose version` before deployment.

Docker probes PostgreSQL every two seconds during the first 30 seconds
until it is healthy, then every 30 seconds. This lets Quiesce resume
the clients promptly after a backup.

1. For a managed profile such as `HOST=nas`, set the keys from
   [`.env.example`](.env.example) under `[data.hosts.nas.miniflux]` in the
   private TOML and reference the database password through `passp`.
   Alternatively, run `cp .env.example .env` in the stack directory.
   See [Passwords](#passwords) for quoting.
   For standalone settings in the checkout, set `SECRETS_SOURCE := .` in `local.mk`.
2. Create `DATA_DIR` before starting the database. The image mounts this
   directory at `/var/lib/postgresql` and initializes the cluster below it.
   Set `DUMP_DIR` independently of `DATA_DIR`. Create it on the disk that will
   hold the dumps and set its owner to the account that should own new files.
   Both Compose stacks require the directory to exist. If the mount point
   itself survives an unmount, create an empty `.miniflux-volume` file on
   the mounted disk under `DUMP_DIR` and set `DUMP_MARKER=.miniflux-volume`
   in the private Miniflux settings. The loop then checks for that file
   before each attempt. Leave the setting empty for an ordinary subdirectory.
   If it is outside appdata, [mount it in Backrest](../backrest/README.md).
   After changing the path, copy the existing dumps, verify the copies and
   push the verified settings for both affected stacks. For a profile
   outside Komodo use `make up.miniflux HOST=nas ARGS='--no-deps db-dump'`
   and `make up.backrest HOST=nas`. Omit `HOST` for standalone commands.
   For registered stacks use **update-miniflux** and then **update-backrest**
   with the [Backrest preflight](../komodo/README.md#routine-updates-and-recovery).
   Verify the new dump mount with `make backup.configure HOST=nas`.
3. Fresh install: `CREATE_ADMIN=1` with `ADMIN_USERNAME`/`ADMIN_PASSWORD` for the
   first `make up.miniflux`, then back to 0.
4. If migrating from a backup, [restore the database](#recovery) before
   starting Miniflux.

## Passwords

Use the same `DB_PASSWORD` for all three services. PostgreSQL gets
`POSTGRES_PASSWORD`, and Miniflux and the dump client get `PGPASSWORD`.
The [Miniflux database driver](https://github.com/lib/pq/blob/v1.12.3/connector.go#L285-L286)
reads the password separately from `DATABASE_URL`, so characters such as
`@`, `/`, `?` and `#` need no URL encoding.

With chezmoi, store the literal password on the first line of the pass
entry. The template handles Compose escaping for both `DB_PASSWORD` and
`ADMIN_PASSWORD`. In a **manual** `.env`, plain alphanumeric values still
work. For special characters, wrap the value in double quotes, write
`$$` for each dollar sign, `\\` for a backslash and `\"` for a double
quote. For example, this represents the literal value `a$B # "c"\d`.

```dotenv
DB_PASSWORD="a$$B # \"c\"\\d"
```

[Miniflux 2.3.6 strips leading and trailing whitespace](https://github.com/miniflux/v2/blob/2.3.6/internal/config/parser.go#L143-L153)
from `ADMIN_PASSWORD` when creating the first admin. Use spaces only
inside that password.

## Operations

- `TZ` sets the application and dump schedule timezone. Compose also passes
  it to PostgreSQL for client sessions and server logs, including clusters
  initialized in a different timezone.

- The `db-dump` service checks for today's dump on startup and hourly in
  `TZ`. It normally runs within an hour of midnight. Allow time for the
  dump to finish when scheduling the `appdata` snapshot.
  A restart skips today's dump if it is nonempty and still fresh. A stale
  file is replaced only after successful validation. A failed dump retries after
  five minutes. The container is unhealthy without a nonempty dump from the
  last 26 hours. Both the health check and retention count only files named
  `miniflux-YYYY-MM-DD.dump`. Give manual archives a different name such as
  `miniflux-before-upgrade.dump` and manage their retention separately.
  Empty and future-dated archives do not count toward retention or freshness.
- The service reads each `pg_dump -Fc` archive with `pg_restore` before
  publishing it and keeps the last `DUMP_KEEP` files. Each command has a
  15-minute timeout. A stop interrupts either wait and discards the
  temporary file. A failed, missing or
  stale dump does not block the [Backrest](../backrest/README.md) `appdata`
  plan. Monitor the `db-dump` health check separately.
- For scheduled and manual snapshots, the [Backrest hooks](../backrest/README.md#direct-appdata-snapshots)
  ask Quiesce to stop Miniflux and `db-dump` before PostgreSQL. Restic reads
  `DATA_DIR` and `DUMP_DIR` directly. Quiesce restarts only the containers it
  stopped and waits for PostgreSQL to be healthy before starting its clients.
  Unraid Appdata Backup skips all three containers.
- Check for PostgreSQL major releases manually. Renovate skips them
  (`renovate.json`).
- Logs: `make logs.miniflux`; feed polling errors show up per feed in the UI.

## Komodo updates

With [image selection](../komodo/README.md#selecting-image-tags-from-github)
enabled, review all three rows from `make komodo.plan HOST=nas` and check
[host autostart](../komodo/README.md#host-autostart). Use the
manual `update-miniflux` procedure outside the backup window. Check that
the latest dump is readable before changing PostgreSQL. With Backrest
managed on the same host, the procedure checks Quiesce immediately before
`up` and stops if it cannot confirm the idle state.

Miniflux uses exact `X.Y.Z` releases. For PostgreSQL, `db` and `db-dump`
must use the same `postgres:M.N-alpine` image in the deployed project and
the same image as each other in the running stack. Only a higher minor
release within the installed major can advance the pair. For example, with
`19.0-alpine` deployed and installed, GitHub can select `19.1-alpine`.
Matching GitHub tags such as `16-alpine` or `20.0-alpine` are ignored, so
Miniflux can still advance. If a previous image-only update put the running
pair ahead of the deployed file, an ignored GitHub pair keeps that newer
installed version. If GitHub is unavailable, the deployed version must
still be at least as new as the installed version.
Mismatched tags in any pair, even ignored tags,
or a downgrade stop the procedure. Follow the [manual migration](#major-postgresql-upgrades)
for a major release.

After the run, check all three containers, the Miniflux `/healthcheck`
endpoint and the next scheduled dump. Compose may recreate services in
sequence. If an update fails partway through, inspect the database and
dump client versions before retrying.

## Recovery

Keep the original data intact. Use a fresh `DATA_DIR` and leave Miniflux
and `db-dump` stopped until you have checked the restored database.

- Use the **physical copy** to recover the entire cluster as of the
  snapshot. With PostgreSQL stopped, restore the contents of the backed-up
  `DATA_DIR`, preserving ownership and permissions. Start only `db` with
  the same PostgreSQL major version and mount layout. A version 16 snapshot
  has `PG_VERSION` at the root of `DATA_DIR` and needs the old bind target
  `/var/lib/postgresql/data`.
- Use a **logical dump** to recover the Miniflux database as of the dump
  or upgrade to a newer PostgreSQL major version. Start only `db` with the
  target image and an empty data directory. From the deployed `miniflux/`
  directory, import the chosen archive into the new, empty database with
  `docker compose exec -T db pg_restore --exit-on-error --single-transaction -U miniflux -d miniflux --no-owner < dump`.

### Major PostgreSQL upgrades

The commands below assume a Komodo-managed `nas` profile. The image
procedure deliberately refuses a major switch. Use the one-command
`KOMODO_BYPASS=1` only for the listed Compose operations. Omit it for
unregistered stacks. For standalone installations also omit `HOST` and
use your explicit deployment and settings locations.

Schedule downtime. Check `make komodo.plan HOST=nas` before changing
files and reconcile any image overrides, including the Miniflux image.
Prevent concurrent deployments and host restarts. When Backrest is present,
pause schedules, wait for running jobs to finish and run
`make backup.preflight HOST=nas`. Stop on failure. The bypass skips the
Quiesce guard. Keep backups paused until the restored stack is verified.

1. Rehearse a restore on the target version. Stop Miniflux and the dump
   service with `make compose.miniflux HOST=nas KOMODO_BYPASS=1 ARGS='stop miniflux db-dump'`.
   Take a final custom-format dump and record row counts before stopping
   `db` with `make compose.miniflux HOST=nas KOMODO_BYPASS=1 ARGS='stop db'`.
   Keep the old Compose files, settings, cluster and dump for rollback.
2. Set both PostgreSQL images to the same target version. Check the
   [image's volume layout](https://hub.docker.com/_/postgres#pgdata).
   Prepare a new empty `DATA_DIR` and update the private profile.
   [Apply and verify the profile](../README.md#managed-profiles), review
   `make deploy.diff HOST=nas STACK=miniflux`, then run
   `make deploy HOST=nas STACK=miniflux` and
   `make secrets.push HOST=nas STACK=miniflux`. Start only the database
   with `make up.miniflux HOST=nas KOMODO_BYPASS=1 ARGS='--no-deps --wait db'`.
3. Import the final dump as above, run `ANALYZE` and compare the restored
   tables and sequences before starting the app. Miniflux applies its own
   schema migrations at startup.
4. Start the clients with
   `make up.miniflux HOST=nas KOMODO_BYPASS=1 ARGS='--no-deps miniflux db-dump'`.
   Verify the web health check and a fresh logical dump. Recheck
   `make komodo.plan HOST=nas` for registered stacks. With Backrest, run
   `make backup.configure HOST=nas`, resume schedules and check the next snapshot
   for the active cluster and dump before retiring the rollback files.
   To roll back, stop the stack and restore both the previous stack
   definition and its matching cluster. Reconcile any subsequent writes.
