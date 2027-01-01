# backrest

[Backrest](https://github.com/garethgeorge/backrest) schedules restic snapshots
of application data, cloud mirrors, rclone history and the Unraid boot
configuration. The local repository lives on a separate disk.

    backrest/
      compose.yaml          backrest, UI on PORT, state in DATA_DIR
      quiesce.yaml          appdata targets, dependencies and backup owner
      scripts/up.sh         install the Quiesce client and start the stack on the host
      bin/quiesce           hook client installed on the host, excluded from rsync
      bin/.quiesce.plan     daemon ID, start time and plan checksum, excluded from rsync
      scripts/configure.py  merge hooks and paths into the active config
      config/config.json    private seed for repositories, plans and hooks

## How the config flows

Run Make on the workstation from the repository root. The examples use
profile `nas` in `~/.config/homelab/source/chezmoi.toml`. Keep shared settings in
`[data.defaults]`. Set `deploy_host` and `deploy_path` under
`[data.hosts.nas]`, then use `HOST=nas` on each host
command. For a standalone checkout, set `SECRETS_SOURCE := .` in `local.mk`,
prepare the stack's `.env`, seed and any Compose override in `backrest/`,
skip `config.*` and omit `HOST`.

`make config.apply HOST=nas` renders the seed from
`[data.hosts.nas.backrest_seed]`. The private TOML references the repository
password and Gatus token using `{{passp:NAME}}`. Use `passp` or the personal
`pass` store selected by `PASSWORD_STORE_DIR` (default `~/sync/pass`).
`make secrets.push HOST=nas STACK=backrest` reads the seed directly from
`~/.config/homelab/hosts/nas/backrest/config/config.json` and ships it
alongside the stack settings. The container copies the seed into
`DATA_DIR` **only when no config exists there**. Backrest then owns the
active configuration, including UI edits, repository GUIDs and `modno`.
The first startup requires a nonempty seed. The seed directory is mounted
read-only so that later template updates are visible to the configuration
command without replacing the active settings.

The managed seed keeps the configured schedule and blocks `appdata` with
a fatal start hook until `make backup.configure HOST=nas` succeeds. This
also protects a fresh installation if setup is interrupted. The start
hook reports the missing setup step before restic reads live databases.
Keep this hook in place on failure. Fix the issue and repeat the command.
An existing active configuration keeps its own hooks when the seed changes.
For a standalone seed, copy the same start hook from the
[template](../chezmoi/backrest/config/private_config.json.tmpl) or pause
the plan until setup is complete.

`make backup.configure HOST=nas` merges paths, exclusions and stop/start
hooks into the running `appdata` plan via the container's local API. It
replaces the exact seed blocker with the Quiesce hooks in the same update.
Before replacing the blocker, it queries the running Quiesce daemon over
its Unix socket. Backrest must own the hook. The live plan must include
Beszel, its agent, rTorrent, Miniflux, the dump service and PostgreSQL.
Both database clients must stop before PostgreSQL and start only after
it is healthy. Additional targets are allowed. If the running plan differs
from the deployed file, follow the [plan update steps](#upgrades-and-rollback)
and repeat the check.

The command also adds `cloud` from `/seed/config.json` if the seed defines it and
the active plan is missing.
For plans matching the seed by repository and plan ID, it also
[enables warning notifications](#snapshot-notifications) on the stock
failure hooks. It preserves schedules, repositories and custom actions.

## Built-in admin login

Set `admin_entry = "homelab/nas/backrest/admin"` under
`[data.hosts.nas.backrest_seed]`. Use the password-store entry name
directly, without a `{{passp:...}}` wrapper. The entry must have the
password on the first line and these two metadata lines.

```text
<password>
login: admin
passwordBcrypt: <Base64 of the bcrypt hash of the first line>
```

Generate the hash once per password. Backrest's
[`HashPassword` API](https://github.com/garethgeorge/backrest/blob/v1.15.1/internal/api/authenticationhandler.go#L45-L51)
returns the encoded value. The renderer checks the format and writes
the hash to the seed. It cannot verify that the password matches. Use a
nonempty password of at most 72 UTF-8 bytes. Omitting `admin_entry` disables
authentication on a fresh install. Keep any unauthenticated UI isolated.

On a trusted workstation with a terminal, use a running Backrest instance
to generate the metadata line. Replace `nas-example` with its SSH alias.
Enter the password at the hidden prompt. Only the encoded hash is printed.
Keep that output private. This command leaves the account unchanged.

```sh
python3 -Ic 'import getpass, json
p = getpass.getpass()
if not 1 <= len(p.encode()) <= 72:
    raise SystemExit("Check the password length")
print(json.dumps({"value": p}))' |
  ssh -T nas-example "docker exec -i backrest curl -q --noproxy '*' -fsS --max-time 20 \
    -H 'Content-Type: application/json' --data-binary @- \
    http://127.0.0.1:9898/v1.Authentication/HashPassword" |
  python3 -Ic 'import json, sys; print("passwordBcrypt:", json.load(sys.stdin)["value"])'
```

For an **existing installation**, enable authentication for `admin` in
Backrest with the same password before exposing any additional sources.
Changing the seed or running `make backup.configure HOST=nas` leaves live
accounts unchanged. In a private browser window, check that Backrest
requires login and accepts the password. Verify API access with
`make backup.preflight HOST=nas` before updating the stack.

The `backup.preflight`, `backup.configure` and `update.backrest` targets
read the password on the workstation and send a Basic authorization
header over SSH to Backrest's local API.
The server needs no plaintext password file. **HTTP does not encrypt
browser logins or sessions.** Restrict HTTP to a trusted network or use
an SSH tunnel or HTTPS.

For standalone deployments, supply the entry name to these targets on
the command line, e.g. `make backup.preflight BACKREST_ADMIN_ENTRY=homelab/nas/backrest/admin`.
Managed hosts use the selected profile and ignore an inherited entry.

To rotate a password, keep the current session open. Generate the new
hash, change the live password in Backrest and verify the new login in a
private window. Update the password and hash together in the password
store. Apply and verify the profile, push the Backrest seed, then run
`make backup.preflight HOST=nas`. An outdated password blocks the API
checks. An outdated hash can leave a future fresh install using the old login.

## Plans

Use a unique ID for every plan. Only `appdata` can include
`/userdata/appdata`, its parents, subdirectories or other binds exposing
the same data, including the Miniflux dumps. The [optional Komodo
sources](#komodo-dumps-and-periphery-key) also belong to `appdata` alone.
Keep cloud and flash sources separate. Managed profiles check the seed
before rendering. The `backup.configure` command checks the running
configuration and Docker binds before saving changes. These checks cover
declared paths and visible binds. Verify host symlinks and physical
mounts separately.

Declare all sources in `paths`. The check inspects `backup_flags` and
the selected repository's `flags` for every active plan, including a cloud
plan being imported. Positional paths, `--`, `--files-from*`, `--stdin` and
`--stdin-from-command` can hide sources from the mount check and are
rejected. Independent plans can still use their own exclusions.
After a UI edit, rerun `make backup.configure HOST=nas` before the next
snapshot. The check runs at configuration time.

For existing notification hooks, verify the [Gatus endpoint keys](../gatus/README.md#checks)
if host or plan names contain underscores or dots. Changing the seed
preserves live hook URLs.

For a new plan the seed defaults to 7 daily, 4 weekly and 6 monthly
snapshots. Set `daily`, `weekly` and `monthly` to nonnegative integers.
An explicit zero is preserved. Changing the seed leaves retention on
existing plans untouched.

Set the schedule and retention of each plan in its Backrest settings.
Schedule repository maintenance separately. `prune` reclaims space after
snapshots expire. `check` verifies repository integrity. Review how much
data each check reads. The `local` repository uses `REPO_DIR`.

- `cloud` covers `/userdata/cloud` and `/userdata/cloud-history`.
- `appdata` covers `/userdata/appdata` and `/data/config.json`. It includes
  the deployed homelab tree, PostgreSQL and Beszel databases, rTorrent
  state and available logical dumps. Schedule it after the daily dump.
- `flash` covers `/userdata/boot/config` on Unraid, including the licence key,
  array assignments (`super.dat`), shares, plugins and Compose Manager pointers.
  Supply the host's `/boot` mount through `compose.override.yaml`, rendered
  from `[data.hosts.nas.backrest_mounts]`.

For example, two daily plans could keep the following snapshots.

| Plan | Daily | Weekly | Monthly |
| --- | ---: | ---: | ---: |
| `appdata` | 7 | 4 | 6 |
| `flash` | 14 | 8 | 12 |

In this example, run `prune` weekly and `check` monthly on the repository.
Adjust retention and maintenance to the available space and recovery needs.

### Snapshot notifications

Backrest 1.15.1 reports a [partial backup](https://github.com/garethgeorge/backrest/blob/v1.15.1/internal/orchestrator/tasks/taskbackup.go#L232-L305)
as `SNAPSHOT_WARNING`. Some source files may be missing from the snapshot.
The stock hooks send both warnings and errors directly to `notify`
(Shoutrrr `generic+http`, tag `primary`) with the event and reason.
They also report failure to Gatus. The first failure can produce two
messages. Gatus reports recovery on the next success. The direct message
still works during a Gatus outage. Both hooks use `ON_ERROR_IGNORE`.

To upgrade an existing managed installation, run these steps from the
workstation with the current checkout. Run the final step between backups.

```sh
make config.apply HOST=nas
make config.verify HOST=nas
make secrets.push HOST=nas STACK=backrest
make backup.configure HOST=nas
```

In Backrest, check the conditions on each plan's notify and negative
Gatus hooks. The command adds `SNAPSHOT_WARNING` only to a unique match
for the previous hook in the seed. It leaves edited hooks untouched
and skips a channel if a plan or repository hook of the same action
type already handles warnings. Review these cases manually. Keep
Quiesce end first on `appdata`.

For each daily `backrest_<host>-<plan>` endpoint, replace `heartbeat = "26h"`
with [`heartbeat = "daily"`](../gatus/README.md#daily-reports) in the private
profile. Allow for the job's runtime and scheduling delays. The separate
`-report` check expects a result within roughly 26 hours.

## Cloud mirrors and history

In the private TOML under `data.hosts.nas`, add two read-only mounts to
`backrest_mounts` using the host directories from [cloud-sync](../cloud-sync/README.md).
Keep the existing mounts.

| Host directory | Backrest path |
| --- | --- |
| `DATA_DIR` | `/userdata/cloud` |
| `HISTORY_DIR` | `/userdata/cloud-history` |

Add `cloud` to `backrest_seed.plans` with both paths and register the
`backrest_<host>-cloud` heartbeat in `gatus_monitor.external` following the
existing plan entries. Render and deploy Backrest and Gatus, then run
`make backup.configure HOST=nas`. Check the first snapshot for files from both trees.
The `cloud` schedule and retention are independent of rclone's `HISTORY_DAYS`.
On every run, the configuration command compares the standard cloud mounts
with the current `cloud-sync` container. Keep the mirror, history and local
restic repository in separate, non-overlapping directories.

## Komodo dumps and Periphery key

This option requires a host-specific `backrest_seed.admin_entry`.
First [configure the admin login](#built-in-admin-login). Then set
`backrest_komodo = true` for each participating host, for example under
`[data.hosts.nas]`. The profile adds two read-only binds from
Komodo and adds the following paths to the `appdata` seed. Leave these out
of manual `backrest_mounts` and plan entries.

| Komodo source | Path saved in the snapshot |
| --- | --- |
| `BACKUP_DIR` | `/userdata/komodo/dumps` |
| `DATA_DIR/agent-keys` | `/userdata/komodo/agent-keys/periphery.key` |

Mounting the directory lets Backrest see the new key after an atomic rename.
Backrest can read the adjacent public keys, but only `periphery.key` goes
into the snapshot. Keep the directory dedicated to the agent. Core keys,
live MongoDB files and the parent share stay outside both binds. Restic
reads the sources directly. Komodo stays online.

Every `backup.configure` with this option needs Core, MongoDB and Periphery
running. It checks the live binds, current key and newest completed dump.
It rejects visible aliases of the live database and Core keys, missing
nonempty collections listed in `COMPLETE` and exclusions matching those
collection names, including collections currently at zero records.
For on-demand Komodo, start it first. Scheduled snapshots read the
mounted files even while Komodo is stopped.

On an existing host managed by Komodo, verify a complete dump and choose a
quiet [upgrade window](#upgrades-and-rollback). Apply the profile and
transfer the Backrest settings from the workstation.

```sh
make config.diff HOST=nas
make config.apply HOST=nas
make config.verify HOST=nas
make deploy.diff HOST=nas STACK=backrest
make deploy HOST=nas STACK=backrest
make secrets.push HOST=nas STACK=backrest
make backup.preflight HOST=nas
```

If preflight passes, immediately run **Procedures → update-backrest** in
Komodo. Once Backrest is healthy, run `make backup.configure HOST=nas` to
update the active plan. The seed alone changes only new installations.

Schedule the dump before `appdata` and rotate keys after both jobs.
For example, dump at 01:00 and run `appdata` at 03:00. In the next
[real snapshot](#first-appdata-snapshot), verify the dated folder's
[`COMPLETE` marker and collections](../komodo/README.md#backups) and check
that the only file under `agent-keys` is `periphery.key`. Keep the matching
[recovery keys](../komodo/README.md#restore) separately.

**A successful snapshot does not confirm a fresh Komodo export.** The
collection checks run during configuration. Restic copies the dump tree,
including interrupted folders. Monitor **Backup Core Database** separately
and check timestamps and collection counts before restoring. Matching
older keys remain in retained snapshots after a rotation.

### Disable Komodo backups

1. Between jobs, remove only the two paths listed above from the **live**
   `appdata` plan in Backrest. Keep authentication enabled.
2. Remove `backrest_komodo` from the host profile. Apply, verify and transfer
   the Backrest files as above. Run preflight and recreate Backrest while
   Komodo is still available. For stacks outside Komodo use
   `make update.backrest HOST=nas`.
3. Rerun `make backup.configure HOST=nas`. Verify the live plan and the
   absence of the two binds before retiring Komodo. Existing snapshots
   retain their contents according to the plan's retention policy.

## Direct appdata snapshots

Backrest uses the same [hooks](https://garethgeorge.github.io/backrest/docs/hooks)
for scheduled jobs, **Backup now** and **Dry Run Backup**.
**Even a dry run of `appdata` stops services.** To preview the stop and
start order without downtime, use [`quiesce plan appdata`](#quiesce-state-and-recovery).
The independent `cloud` and `flash` plans leave all services running.

On any plan, a dry run can pass a nonempty snapshot ID to a hook and send
a success heartbeat to Gatus without saving a snapshot. A run skipped
because nothing changed (`SNAPSHOT_SKIPPED`) can also report success.
Check the latest snapshot ID and time in the repository and test a restore.

1. The last start hook runs `quiesce begin appdata`. Quiesce checks Compose
   labels, records the running container IDs and stops the services in
   [quiesce.yaml](quiesce.yaml). Both Miniflux clients stop before
   PostgreSQL. A failed shutdown aborts the snapshot and triggers rollback.
2. Restic reads the original directories directly from read-only mounts.
   Backrest stays up and includes its active configuration as a separate
   file. Operation history, its internal databases, JWT secret, logs and
   cache stay out of the snapshot. Keep the restic password in `passp`.
3. The first end hook runs `quiesce end appdata` with the original ticket.
   Quiesce starts only the recorded containers and waits for a healthy
   PostgreSQL before starting its clients. Other services need to reach
   `running`. Their minute-long Docker health checks proceed independently.
   If `end` exits nonzero, the hook attempts to alert `notify` directly
   and blocks the success heartbeat. Restic may already have written the
   snapshot by then.

Backrest runs repository hooks before plan hooks. Keep the Quiesce commands
on the `appdata` plan alone. A duplicate `begin` at repository level can
stop the services and prevent the plan from reaching `end`. Backrest dispatches
the snapshot result and the end event together. A fatal error, cancellation or
retry in an earlier hook can skip recovery. Keep repository notifications
for those events nonfatal. Run `make backup.configure HOST=nas` after editing hooks
to check this order.

If `begin` fails, inspect the start hook log. Backrest 1.15.1 skips
restic and the end hook after a fatal start error. The common error
notification can show only exit 1. Cancellation during startup can
skip that notification too. On a lost reply, an updated Quiesce client
tries one matching `end` before returning the failure. Look for its
acknowledgement and check [recovery](#quiesce-state-and-recovery)
if a ticket remains.
Never add an unconditional `end` to an error notification.

| Quiesce `end` exit | What to check |
| --- | --- |
| 0 | Recovery and ticket cleanup succeeded. Check the Backrest job result. |
| 3 | Services resumed and the ticket was removed. Inspect the consistency warning and take a fresh snapshot. |
| 1 | Check Quiesce status, the original ticket and container health before retrying. |

Gatus and `notify` (Apprise) stay online throughout the snapshot. Their
deployed settings are backed up with the homelab tree. When Gatus stores
its SQLite history under appdata, `make backup.configure HOST=nas` excludes its
dedicated `/data` mount, including SQLite sidecar files. Gatus can report
an outage if a planned stop exceeds a monitored service's alert threshold.

These example snapshot paths assume the layout in the stack examples.
`make backup.configure HOST=nas` resolves bind mounts from Docker. After moving a
stack, recreate its containers and rerun that target. Keep application
directories under `APPDATA_DIR` or map them read-only into a subdirectory
of `/userdata/appdata` through the host's Compose override.
Give each additional bind a distinct target. The managed profile rejects
mounts over the appdata root and over or inside Backrest's other built-in
mounts, including its repository, configuration and Quiesce hooks.

Place the deployed checkout inside that tree too. The default example
uses `/srv/appdata/homelab`. The configuration check locates the checkout
from the `backrest/bin` and `backrest/config` binds. When both use the
standard layout they must identify the same checkout. If both are custom,
the running Backrest container's `com.docker.compose.project.working_dir`
label must point to the `backrest` directory under the selected `DEPLOY_PATH`.
Gatus can move separately. Its config alone cannot identify Backrest.
If the checkout is unknown or differs from `DEPLOY_PATH`, the command stops
before updating the plan. Check the host, mounts and project directory.

The check rejects overlap between any appdata source and either `REPO_DIR`
or a torrent payload mount. It also rejects
nested mounts that hide required data. If PostgreSQL uses a separate bind
for `pg_wal`, mount that same directory read-only in Backrest at the
matching location in the cluster.
External WAL or tablespace symlinks are unsupported. The physical snapshot
would keep the links and omit their targets. The check rejects such layouts.
Keep additional sources in the plan's path list. File lists supplied via
restic flags bypass mount checks and are rejected. The check excludes all
visible bind aliases for Backrest state, cache and Gatus history and rejects
direct access to private ticket and socket directories.

The check compares case-sensitive and case-insensitive patterns
in the plan and in restic flags, including grouped switches such as `-ve`,
against the database, client state, dumps and configuration.
It covers each stack's Compose files, `.env` and scripts, plus the service
settings, rclone tokens and standard PostgreSQL directories. Optional
Compose overrides, service configuration files and rclone filters are
checked by their deployed names.
Some paths use representative names. A rule targeting an individual data
file can still escape detection.
External pattern files, `--exclude-if-present`, size exclusions and
patterns with escapes, `[!` or `..` path components require manual review.
Use `--exclude=-name` for a pattern starting with a dash. Avoid backslash
escapes inside double quotes in saved flags.
Avoid `--one-file-system` (`-x`) because it can skip the mounted dump directory.
Keep `*`, `?`, `[`, `]` and backslashes out of the paths used to generate
exclusions for runtime data, the temporary dump and the rTorrent lock.
Restic interprets these exclusions as glob patterns.

Keep `--dry-run` (`-n`) and `--help` (`-h`) out of the saved plan and repository flags.
After editing flags or exclusions in the UI, rerun `make backup.configure HOST=nas`
before the next job. The UI's **Dry Run Backup** bypasses the saved flag check.

| What to restore | Example snapshot path |
| --- | --- |
| Compose files, host settings, rclone tokens and scripts | `/userdata/appdata/homelab/<stack>/` |
| Beszel databases, key and agent | `/userdata/appdata/beszel/` |
| Gatus checks and Apprise channels | `/userdata/appdata/homelab/gatus/config/` and `/userdata/appdata/homelab/notify/config/` |
| Miniflux `DATA_DIR` and optional logical dumps | `/userdata/appdata/miniflux/db/` and `/userdata/appdata/miniflux/dumps/` |
| rTorrent session, ruTorrent profile and web logins | `/userdata/appdata/rtorrent/data/` and `/userdata/appdata/rtorrent/passwd/` |
| Backrest active settings | `/data/config.json` |
| [Optional Komodo backup](#komodo-dumps-and-periphery-key) | `/userdata/komodo/dumps/` and `/userdata/komodo/agent-keys/periphery.key` |

For a [physical Miniflux restore](../miniflux/README.md#recovery), stop
the stack and restore the entire contents of `db/` into an empty `DATA_DIR` with
the original ownership and permissions. Preserve the layout for the same
major version. PostgreSQL 19 expects `DATA_DIR/19/docker/PG_VERSION`.
With the database running, `make backup.configure HOST=nas` resolves `PGDATA` through
the container's bind mounts and checks that Backrest can read `PG_VERSION`.
Keep the path to this file free of symlinks inside Backrest. Restic saves a
symlink itself and can miss the cluster it points to.

### Quiesce state and recovery

The `quiesce` daemon runs without a network. It is the only service in
this stack with the Docker socket. That socket grants privileged access
even with a read-only mount. Restrict changes to the deployment and
access to the Backrest UI.

| Compose volume | Mount | Access |
| --- | --- | --- |
| `quiesce-control` | `/run/quiesce` | Unix socket shared with Backrest, read-only on the client |
| `quiesce-state` | `/var/lib/quiesce` | Daemon only, durable recovery journal and last receipt |
| `quiesce-tickets` | `/var/lib/backup-hooks` | Backrest only, private ticket for the current hook pair |

Keep all three volumes outside the snapshot. Run one `appdata` job at a
time. Avoid deployments and container replacement during the snapshot.
Check the daemon, look for outstanding tickets and preview the plan
without stopping services. On a Komodo-managed stack, first rule out
concurrent deployments and add `KOMODO_BYPASS=1` to each `make compose.backrest`
command below. The log command needs no override.

```sh
make compose.backrest HOST=nas ARGS='exec -T backrest /opt/quiesce/quiesce status --socket /run/quiesce/control.sock --json'
make compose.backrest HOST=nas ARGS='exec -T backrest ls -A /var/lib/backup-hooks'
make compose.backrest HOST=nas ARGS='exec -T backrest /opt/quiesce/quiesce plan appdata --socket /run/quiesce/control.sock'
make logs.backrest HOST=nas ARGS=quiesce
```

An interrupted preparation rolls back. During `backing_up` the daemon
waits for the matching end hook or evidence that the original Backrest
process exited or restarted. A lost connection alone keeps the reservation.
During `backup_ended` the end is durable and inspection has yet to start.
The daemon can proceed even if Backrest is still running. A restart from
`verifying` repeats the snapshot checks and flags the snapshot because a
temporary change could have escaped detection. During `resuming`
the daemon retries recovery of the original IDs. A renamed or replaced
container needs review before its dependents can restart.

If you cancel while restic is reading, Backrest 1.15.1 skips error hooks
and gives all end hooks 30 seconds in total. The timeout can kill the
shell before it alerts `notify`, even while the Quiesce client continues.
Cancellation during startup or just as restic finishes can prevent
`end` from reaching the daemon at all.

**After any cancellation**, check Quiesce status and the ticket directory.
Use `make compose.miniflux HOST=nas ARGS='ps --all'` and repeat for `beszel` and
`rtorrent` to see stopped containers too. Compare with the services that
were running before the job. A lost reply can leave a ticket that
blocks the next `begin` even when the daemon reports `idle`.
If a ticket remains, identify its job. Verify in Backrest and on the host
that the job, restic process and Quiesce clients have finished and no hook
is running or pending. Only then retry `end` with the original ticket.

```sh
make compose.backrest HOST=nas ARGS='exec -T backrest /opt/quiesce/quiesce end appdata --ticket /var/lib/backup-hooks/appdata.ticket'
```

If recovery is pending and the ticket is missing or a recorded container
was replaced, inspect the journal and follow the Quiesce manual recovery
procedure. Never delete the journal, ticket or volumes to clear a pending
operation.

### Missing Compose file or hook client

Keep schedules paused and leave a stopped Backrest stopped. If the deployed
Compose file is incomplete, a new container could see a different or empty
volume. Use `make shell HOST=nas` and inspect the original containers in Bash on the
host. Keep other deployments off the stack throughout recovery.

```bash
guard=$(docker inspect --type container -f '{{.Id}}' quiesce)
owner=$(docker inspect --type container -f '{{.Id}}' backrest)
docker inspect -f '{{.Name}} {{.State.Status}} {{index .Config.Labels "com.docker.compose.project"}} {{.Image}}
{{range .Mounts}}{{println .Destination .Type .Name .RW}}{{end}}' "${guard:?}" "${owner:?}"
```

Verify the original project, running daemon, image that started the job
and all three named volumes against the [mounts above](#quiesce-state-and-recovery).
Both containers must share the same control volume. Only Backrest mounts
the writable ticket volume. Stop on any mismatch, missing container or
failed check. Do not start a replacement scheduler to inspect tickets.

```bash
(
  set -euo pipefail
  docker exec "${guard:?}" /quiesce status --socket /run/quiesce/control.sock --json
  docker cp "${owner:?}:/var/lib/backup-hooks" - | tar -tf -
)
```

This lists the archive even for a stopped container without printing ticket
contents. Docker can recreate a missing host `bin/` directory while mounting
the stopped container for this check. The directory alone does not restore
the client. Only a successful listing with just the archive directory header
means the ticket volume is empty. If it is empty and the daemon is idle,
skip the retry.

If only `appdata.ticket` remains, identify its job and confirm that all
jobs, restic readers and hooks have finished and none are pending. A lost
reply can leave a ticket even after the daemon returns to idle. If the
Compose file or installed client is unusable, retry `end` once with the
running daemon's exact image and original mounts. This assumes the stack's
default root user. Stop if ownership differs or you cannot confirm the job ended.

```bash
(
  set -euo pipefail
  volume() {
    docker inspect -f '{{range .Mounts}}{{if eq .Type "volume"}}{{println .Destination .Name}}{{end}}{{end}}' "$1" |
      awk -v dest="$2" '$1 == dest {print $2}'
  }
  image=$(docker inspect -f '{{.Image}}' "$guard")
  control=$(volume "$guard" /run/quiesce)
  client_control=$(volume "$owner" /run/quiesce)
  tickets=$(volume "$owner" /var/lib/backup-hooks)
  [[ ${control:?} == "${client_control:?}" && $control != "${tickets:?}" ]] || exit 1
  docker volume inspect "$control" "$tickets" >/dev/null
  docker run --rm --pull=never --network none --read-only --cap-drop ALL \
    --security-opt no-new-privileges \
    --mount "type=volume,src=$control,dst=/run/quiesce,readonly" \
    --mount "type=volume,src=$tickets,dst=/var/lib/backup-hooks" \
    "${image:?}" end appdata --ticket /var/lib/backup-hooks/appdata.ticket
)
```

Check the exit code immediately. Exit 3 requires a snapshot review even
if the ticket is gone. Repeat the status and archive checks and verify
the original services. Require `idle` and an empty directory before
continuing. If recovery is still pending or a ticket is unaccounted for,
stop and follow Quiesce manual recovery with the original state. Never
delete a ticket to bypass the startup check.

## Database dumps

When Miniflux dumps live outside appdata, mount the host's `DUMP_DIR` read-only
at `/userdata/appdata/miniflux/dumps` inside Backrest. This keeps the existing
`appdata` plan and snapshot paths. The original directory under appdata serves
as an empty mount point. Use a disk separate from `REPO_DIR` when available.

For example, add these values to the private homelab profile and keep
the existing entries in both sections.

```toml
[data.hosts.nas.miniflux]
DUMP_DIR = "/srv/dumps/miniflux"

[data.hosts.nas.backrest_mounts]
"/srv/dumps/miniflux" = "/userdata/appdata/miniflux/dumps"
```

After rendering and verifying the profile, run
`make secrets.push HOST=nas STACK=miniflux` and
`make secrets.push HOST=nas STACK=backrest`. These pushes include
`miniflux/.env` and `backrest/compose.override.yaml`. Recreate both services
as described in
[Miniflux setup](../miniflux/README.md#setup). Check the new mount with
`make compose.backrest HOST=nas ARGS='exec -T backrest ls -ln /userdata/appdata/miniflux/dumps'`
and verify the next snapshot contains the latest dump.

## Setup

Verify that the intended disks are mounted and pre-create each source
directory, including `DATA_DIR`, `CACHE_DIR` and `REPO_DIR`. Compose
refuses missing paths. An empty mount point can still exist after the
disk disappears. Check the filesystem and the repository identity.

For a **new repository only**, set `auto_initialize = true` under the
selected host's `backrest_seed` table before rendering the first seed.
Shared defaults cannot enable initialization. In a manual seed the
corresponding field is `repos[0].autoInitialize`.

For **recovery**, leave the setting off and verify the existing restic
repository and password. Backrest copies the seed only when there is
no runtime configuration. After creating a new repository, disable
automatic initialization in the running repository settings and remove
the opt-in from the private profile to protect future restores. Pushing
a new seed alone does not change the running setting.

With the Komodo mounts present, the entrypoint checks the effective
configuration before starting Backrest. A disabled login or missing
`admin` blocks startup, even if the previous container passed preflight.
For recovery from a snapshot taken before authentication was enabled,
first restore Backrest on an isolated network with `backrest_komodo`
omitted. Enable and verify the login, then [attach the Komodo sources](#komodo-dumps-and-periphery-key).
Keep the recovered configuration and its repository credentials intact.

On [Unraid](https://docs.unraid.net/unraid-os/using-unraid-to/manage-storage/shares/),
a new top-level directory on an array disk or pool creates a user share
with default settings. For both `REPO_DIR` and Miniflux's `DUMP_DIR`, check
the share's primary storage, secondary storage and Mover direction. To
keep writes off the SSD pool, select the intended HDD storage up front.
Verify where the first snapshot and dump actually landed.

1. Set `APPDATA_DIR`, `DATA_DIR`, `CACHE_DIR` and `REPO_DIR` in `.env` or
   render them from `[data.hosts.nas.backrest]`. Use a separate disk for the
   repository. Set the bind sources as described above.
   For a managed installation, run `make config.apply HOST=nas` and
   `make config.verify HOST=nas` before deployment.
   The Docker host needs Linux, Bash, flock, tar, Docker Engine and Compose. On
   Proxmox the Docker host can be a guest VM. Only Unraid needs the
   optional flash mount and plan.
2. Start the other stacks with their Compose names first. The plan needs
   Miniflux (including `db` and `db-dump`), rTorrent and Beszel. Configuration
   also checks Gatus mounts and, for the standard cloud plan, cloud-sync.
   If `backrest_komodo` is enabled, start Komodo and verify a complete
   dump first.
   Handle any [PostgreSQL major upgrade](../miniflux/README.md#major-postgresql-upgrades)
   separately before starting the new database image. Follow the
   [workstation requirements](../README.md#new-host). Run these commands
   on the workstation with Python 3.14+ and Docker with Compose.
   `make backup.validate` checks the plan locally using the published Quiesce
   image. The container reads the YAML on stdin and has no network or Docker
   socket. Configure the active plan before its first run.

   ```sh
   make backup.validate
   make deploy.diff HOST=nas STACK=backrest
   make deploy HOST=nas STACK=backrest
   make secrets.push HOST=nas STACK=backrest
   make up.backrest HOST=nas ARGS='--wait'
   make backup.configure HOST=nas
   ```

3. On Unraid, skip homelab containers in Appdata Backup, including
   `backrest` and `quiesce`. Run `appdata`
   with **Backup now** and complete the [first snapshot checks](#first-appdata-snapshot).
4. When migrating from the former staging setup, retire the old staging job
   and its staging mount after the direct snapshot passes these checks.
   Old snapshots retain their original paths until they expire.

### First appdata snapshot

- [ ] Confirm that the services running before the job are back and healthy.
      Check that Quiesce is [idle with no outstanding ticket](#quiesce-state-and-recovery).
- [ ] Check the `appdata` success heartbeat in Gatus. Verify the new snapshot
      ID and time in the repository too. A dry run can send a success heartbeat.
- [ ] Browse the [snapshot paths](#direct-appdata-snapshots). Check the time of
      the most recent Miniflux dump, the physical cluster's `PG_VERSION` and
      Backrest's `/data/config.json`. A successful snapshot can still lack a
      fresh dump.
- [ ] [Restore one file](#restore) to an empty private directory and compare
      it with the original. Keep restored databases separate from live data.
- [ ] Test the physical copy in an isolated PostgreSQL instance. Check a
      restored logical dump with `pg_restore -f /dev/null` and run
      `PRAGMA integrity_check` on restored SQLite databases.
- [ ] Check rTorrent session infohashes and both resume files.

### First upgrade to Quiesce

1. Pick a maintenance window and suspend the schedules in Backrest. Wait
   for all jobs to finish before deploying. For the former Python guard,
   check that `/run/backup-control/stopped.json` is absent and all managed
   services have recovered. Complete any pending recovery with the old
   stack before replacing its scripts. Stop Backrest and recheck the stop
   list before retiring the old guard. Keep the `backup-control` volume.
2. Follow [Setup](#setup), including the full `make up.backrest HOST=nas ARGS='--wait'`.
   The script checks for active restic processes and inspects the existing
   mounts. If the previous container is absent or has no ticket mount,
   a temporary container lists the target volume without starting Backrest.
   This also catches tickets retained after `make down.backrest HOST=nas`.
   For a former Python guard the script also checks the old stop list
   through the existing Backrest mount.
3. The `make backup.configure HOST=nas` step previews the plan through the socket
   and replaces the two legacy commands. Resume schedules only after the
   snapshot and restore checks pass, the daemon is idle and no ticket remains.

## Operations

### Upgrades and rollback

On hosts with Komodo backup sources, confirm the target Backrest image
supports `/backrest --validate-config` and includes `awk`. The startup
check requires both, including when rolling back.

Before updating a running pair, run this read-only check on the workstation.

```sh
make backup.preflight HOST=nas
```

It verifies both containers, the recovery volumes, the installed client
against the running daemon, idle status, tickets and processes. It reads
the entire Backrest operation queue over SSH, including repository jobs.
It fails if a job is running, overdue or due in **less than 30 minutes**
by the Docker host's clock, or if it cannot verify the result. A job
exactly 30 minutes away passes.

Compare the pending count with the enabled schedules before and after the
restart. For example, three plans plus prune and check give five pending
jobs. An empty queue can pass when schedules are disabled. If a job is
missing or overdue, inspect the queue in Backrest before proceeding.

If `backrest_komodo` is enabled, keep all three Komodo services running
for the post-upgrade `backup.configure` check.

The workstation uses Python 3.14+.
The host uses Bash, flock, tar, sha256sum, grep, wc and GNU date.
Backrest's own curl queries its local API. No API port needs to be opened.

`make update.backrest HOST=nas` runs this check after pulling the images
and rechecks the deadline when SSH reconnects. A failed check can leave
downloaded images in the cache. It stops before running the startup script.
Use `make up.backrest` for first start or recovery after the checks below.
It does not require a live Backrest queue.

For a [Komodo-managed stack](../komodo/README.md#register-running-projects),
keep the file transfer steps below. Run `make backup.preflight HOST=nas`
immediately before **Procedures → update-backrest** in place of
`make update.backrest`. **Komodo does not check the queue or the 30-minute
window.** Its full deploy goes through
`scripts/komodo-up.sh` and the same `scripts/up.sh --wait` as the Make workflow.
This stops and starts Backrest even when the image IDs are unchanged.
Neither workflow reserves the scheduler. Keep manual jobs and other
deployments out of the window and repeat the check after any delay.
Direct Start, Stop, Restart and Destroy actions bypass this guard. Avoid them.
For manual inspection and [interrupted upgrades](#interrupted-upgrade)
append `KOMODO_BYPASS=1` to an individual Make command after ruling out
concurrent deployments. For example, use
`make compose.backrest HOST=nas KOMODO_BYPASS=1 ARGS='ps --all'`.
The override does not make arbitrary Compose commands safe.

`make restart.backrest` calls Compose directly and skips the Quiesce checks
and client installation. It can interrupt an active backup. Use the upgrade
steps below for image changes. If an upgrade stopped partway through, follow
[Interrupted upgrade](#interrupted-upgrade) before starting the scheduler.

The `quiesce` image in [Compose](compose.yaml) sets the Quiesce version.
Renovate opens a separate PR for Quiesce, including patch updates.
`make up.backrest HOST=nas` and `make update.backrest HOST=nas` run
`scripts/up.sh` on the host.
It stages the client from the image, checks the current stack, stops Backrest
and repeats the checks. Once the new daemon is idle and its image ID matches,
the script installs the client atomically and starts Backrest. An ordinary
deploy leaves the installed client and plan record in `bin/` untouched.

Quiesce loads its plan at startup. Compose tracks the bind path and can
reuse the running daemon after `quiesce.yaml` changes. The startup script
records the plan checksum, container ID and start time in `bin/.quiesce.plan`
after checking the daemon. **The first guarded update of an existing
installation recreates Quiesce once** to establish this record. A changed
plan, a missing or stale record or a restart outside the script also
requires recreation. If the plan changes during startup, leave Backrest
stopped and follow [Interrupted upgrade](#interrupted-upgrade).

**Deploy the new Compose file or plan only during the upgrade window.** A full
`make deploy HOST=nas` also copies Backrest. Unraid Compose Manager
autostart or a manual `docker compose up` can then replace the daemon
without checking for outstanding work or updating the client. Until the
window, limit deployments to other stacks, for example
`make deploy HOST=nas STACK=gatus`.

To roll back Quiesce, keep the current stack and select the previous
image tag in step 2. Current deployments keep extra files. A full
`make deploy HOST=nas` using the old Makefile from a revision predating
Quiesce can delete the installed client, its plan, the startup script
and the deployment marker. It can also remove files added later in other
stacks, including the rTorrent Compose file and its session migration scripts.
If the marker is gone and only host settings remain for a stack,
`make deploy.init HOST=nas` will reject the incomplete layout. Follow
[Recover an incomplete deployment](../README.md#recover-an-incomplete-deployment).
Returning to the former Python guard requires a separate migration.

Use the same procedure in both directions. Quiesce 0.1.0 and 0.2.0 use
different journal and receipt formats. Finish pending recovery and any
`end` retry with the version that started the job.

1. Disable plan schedules and repository maintenance schedules (prune
   and check) for the duration of a Quiesce version or plan change. Record the
   previous settings so you can restore them. A temporary plan pause in
   Backrest 1.15.1 does not survive a scheduler restart. Wait for jobs,
   restic readers and hooks to finish. Verify the original project and volumes. Run the
   [status, ticket and plan checks](#quiesce-state-and-recovery) with the
   current version. Resolve pending work with that version. Require `idle`
   and an empty ticket directory before switching.
2. Select the target image tag locally (the previous tag for rollback).
   Run `make backup.validate` and review `make deploy.diff HOST=nas STACK=backrest`.
   Run `make deploy HOST=nas STACK=backrest` before
   `make update.backrest HOST=nas`. The latter
   pulls both images using the Compose file **on the host**.
3. Repeat the checks with the installed client and run `make backup.configure HOST=nas`.
   It updates changed settings and rejects conflicting custom hooks. Run one
   manual `appdata` backup. Verify a new snapshot, `end` exit 0, healthy
   services, an idle daemon and no tickets before resuming schedules.

For a **plan-only change**, keep the same tag and follow all three steps.
After the file transfer in step 2, run `make backup.preflight HOST=nas`
on the workstation. If it passes, choose the appropriate startup path.

- **Managed by Komodo** — run **Procedures → update-backrest** as usual.
  The procedure pulls both images and applies the plan through the startup script.
- **Unmanaged** — use
  `make up.backrest HOST=nas ARGS='--force-recreate --no-deps --wait quiesce'`
  in place of `make update.backrest`. This restarts Backrest only if it was running.

In step 3 compare the live `quiesce plan appdata` output with the intended
targets and their stop and start order. Check any added targets explicitly.
`backup.configure` requires the original six and permits extra targets.

`make up.backrest HOST=nas` accepts `--wait`, `--force-recreate`, `--no-deps` and
at most one service name. Test the hook configuration with
`python3 -IB -m unittest discover -s backrest/tests`.

### Interrupted upgrade

If the Compose file is missing or outdated, or the client is missing, use the
[original containers](#missing-compose-file-or-hook-client) to check
for outstanding tickets. The commands below assume an intact stack
definition and require the installed client for a retry.

Check `make compose.backrest HOST=nas ARGS='ps --all'` and
`make logs.backrest HOST=nas ARGS=quiesce`.
An error can occur before Backrest stops or after it restarts. Keep schedules
paused. If Backrest is running, follow [recovery](#quiesce-state-and-recovery)
with the matching client and daemon, then retry the failed step.

If Backrest is stopped, leave it stopped and verify the original project and
volumes. If the daemon is missing or cannot read the original journal or
receipt, select the image that started the job. Review
`make deploy.diff HOST=nas STACK=backrest` and run `make deploy HOST=nas STACK=backrest` to
restore that Compose definition on the host. Start only that daemon with
`make compose.backrest HOST=nas ARGS='up -d --wait --no-deps quiesce'`.
Inspect the daemon and ticket volume without starting the scheduler.

```sh
make compose.backrest HOST=nas ARGS='exec -T quiesce /quiesce status --socket /run/quiesce/control.sock --json'
make compose.backrest HOST=nas ARGS='run --rm --no-deps -T --entrypoint ls backrest -A /var/lib/backup-hooks'
```

Retry a lost `end` only with the original ticket and matching client and
daemon, after confirming no job, reader or hook is running or pending.

```sh
make compose.backrest HOST=nas ARGS='run --rm --no-deps -T --entrypoint /opt/quiesce/quiesce backrest end appdata --ticket /var/lib/backup-hooks/appdata.ticket'
```

Once idle with no tickets, retry the full `make up.backrest HOST=nas ARGS='--wait'`
to install the matching client before starting Backrest. Repeat step 3 of
[upgrades and rollback](#upgrades-and-rollback).

### Restore

In Backrest, select a plan and snapshot by date, browse its files and
restore the selected items to an empty private directory. The destination
is inside the container. Use a separate writable mount for files you need
on the host. The backup sources under `/userdata` are read-only.

If the UI is unavailable, use [restic](https://restic.readthedocs.io/en/stable/050_restore.html)
on a host with access to the repository. Set `REPO_DIR` to the actual host
path. Enter the repository password from `passp` at each prompt. Several
plans share this repository, so choose the snapshot by its time and paths.

```sh
REPO_DIR=/srv/backups/restic
restic -r "$REPO_DIR" snapshots
```

Replace the example ID with an `appdata` snapshot and confirm the exact
[snapshot path](#direct-appdata-snapshots) before restoring.

```sh
snapshot=1234abcd
restic -r "$REPO_DIR" ls "$snapshot" /userdata/appdata/homelab/miniflux
```

For a single-file test, run this from a private directory outside the
repository and the live data. Inspect the result under the printed path.

```sh
target=$(mktemp -d "$PWD/restore.XXXXXXXX") &&
  restic -r "$REPO_DIR" restore "$snapshot" --target "$target" \
    --include /userdata/appdata/homelab/miniflux/compose.yaml &&
  ls -l "$target/userdata/appdata/homelab/miniflux/compose.yaml"
```

Stop the affected service before replacing its state. Keep old SQLite files
and sidecars together outside the target. Restore the physical PostgreSQL
copy with the same PostgreSQL major version. Use an empty data directory
owned by the image's postgres user. Alternatively,
import a logical dump into a fresh database. Restore rTorrent's `data/`
and `passwd/` together under `STATE_DIR`. Downloaded files are separate.
