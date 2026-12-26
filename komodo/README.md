# Komodo

This optional Compose project runs [Komodo Core](https://komo.do/docs/setup),
MongoDB and a local Periphery agent. Starting Komodo leaves applications
under Make until you explicitly [register running projects](#register-running-projects).
Make always manages Komodo itself and delivers the application files.

## Before starting

- **Periphery can control the Docker host.** It mounts the
  [Docker socket](https://docs.docker.com/engine/security/#docker-daemon-attack-surface).
  Both terminal features are disabled, but a user who can deploy arbitrary
  containers still has host-level access. Only grant access to trusted admins.
- Core listens on the host's loopback interface by default. MongoDB and
  Periphery publish no ports. Only Core and MongoDB join the internal
  database network. The agent connects to Core over the project network.
  **On Docker Engine versions before 28.0.0**, machines on the same
  layer-2 network can reach [ports published to loopback](https://docs.docker.com/engine/network/port-publishing/#publishing-ports).
  Check firewall rules and network isolation before starting Core.
  An SSH tunnel alone does not close this path.
- Check [MongoDB CPU requirements](https://www.mongodb.com/docs/manual/administration/production-notes/#x86-64).
  A successful startup on an older processor does not establish support.
  The WiredTiger cache is 256 MiB. Allow additional memory for the database
  process, filesystem cache, health checks and the management services.
- Keep all three Komodo directories private, persistent and separate from
  `DEPLOY_PATH`, other stacks' data, cloud mirrors, the restic repository
  and other Backrest sources, including `APPDATA_DIR` and manual
  `backrest_mounts`. Use the [dedicated option](#backups) for Komodo.
  The managed profile checks path names. Check the actual mounts and
  aliases on the host.
  Keep the agent workspace clear of its container's `/config/keys` and
  Docker socket. Only Periphery needs access to the socket.

On a **fresh host**, verify the data and backup disks are mounted first. Create the
directories as root on the Docker host. Adapt these paths to the profile.
The MongoDB entrypoint sets the ownership of its own data directories.

```sh
test -S /var/run/docker.sock &&
  install -d -m 0700 /srv/komodo/data /srv/komodo/agent &&
  install -d -m 0700 /srv/komodo/data/mongo /srv/komodo/data/mongo-config \
    /srv/komodo/data/core-keys /srv/komodo/data/agent-keys /srv/db-dumps/komodo
```

Compose refuses to create missing bind sources. If a directory disappears
on an existing installation, check the disk and recover the original data
before starting. Creating empty directories can bootstrap a different
database and new keys.

## Setup

1. Copy the `[data.hosts.nas.komodo]` section of the
   [example](../chezmoi.example.toml) to the selected host's private TOML.
   Set `DATA_DIR`, `BACKUP_DIR`, `PERIPHERY_ROOT_DIRECTORY`, `TZ` and `SERVER_NAME`.
   Core writes logical dumps directly to `BACKUP_DIR`, mounted as `/backups`.
   Use a dedicated directory on a different physical disk from MongoDB.
   The database and keys remain under `DATA_DIR`.
   Use an IANA time zone such as `Europe/Istanbul`. Compose passes it to
   Core as `KOMODO_TIMEZONE` for schedules and to its
   [backup CLI](https://github.com/moghtech/komodo/blob/v2.4.0/bin/cli/src/timezone.rs)
   as `TZ` for dated folders. The stack defaults to UTC. Changing the zone
   requires recreating Core and leaves existing folder names unchanged.
   The server name identifies the **same** server in Core and Periphery.
   Keep it stable after first login. The agent sees its working directory
   at the same absolute path as Docker on the host.
2. Generate three independent random values, e.g. with `openssl rand -hex 32`
   for each, and save them in the referenced password entries. Use a JWT
   secret of at least 32 bytes. For the [initial administrator](https://komo.do/docs/setup/authentication#local-login),
   use a password of at least 8 characters and at most 72 UTF-8 bytes.
   The managed template validates these limits after reading the secrets.
   The database and initial admin passwords only bootstrap empty
   installations. Rotate existing accounts in MongoDB
   and Komodo respectively, then update the store and render again.
   Leave `KOMODO_HOST` equal to the exact browser origin, including the
   scheme and any non-default port.
3. Use the [profile workflow](../README.md#managed-profiles) on the workstation.
   For [standalone use](../README.md#standalone-checkout) prepare a private
   `komodo/.env` from [.env.example](.env.example), replace every placeholder,
   skip the configuration targets and omit `HOST`.

```sh
make config.check HOST=nas
make config.diff HOST=nas
make config.apply HOST=nas
make config.verify HOST=nas
make deploy.diff HOST=nas STACK=komodo
make deploy HOST=nas STACK=komodo
make secrets.push HOST=nas STACK=komodo
make up.komodo HOST=nas ARGS='--wait'
make compose.komodo HOST=nas ARGS=ps
```

For managed Komodo, put only the variables used by the Compose file in
the profile. Make clears conflicting settings from the SSH shell before
running Compose, including during `make ps` and both steps of
`make update.komodo`. It preserves Docker connection settings. An old
Compose override or a `COMPOSE_*` entry in the deployed `.env` stops the
command. Review the old files and push the verified profile. This guard
applies to Komodo with `HOST`. When a profile has `komodo_stacks`, Make also
clears inherited Compose project and file selection for other stacks before
running `ps`, `logs`, `up`, `down`, `restart`, `update` or `compose`. Remove `COMPOSE_FILE`,
`COMPOSE_PROJECT_NAME` and `COMPOSE_ENV_FILES` from those deployed `.env` files.
Explicit Compose arguments remain under your control.
Standalone and direct Compose commands
follow the [usual variable precedence](https://docs.docker.com/compose/how-tos/environment-variables/variable-interpolation/#ways-to-set-variables-with-interpolation).

With the example settings, run `ssh -N -L 127.0.0.1:9120:127.0.0.1:9120 nas-example`
and open <http://127.0.0.1:9120>. Use the initial administrator account.
Keep access restricted until you have verified that the expected administrator
can log in. [Registration closes after the first account](https://komo.do/docs/setup/authentication#registration).
If initial account creation fails, stop Core and check the settings and logs.
Before adding resources, check the local server connection and compare the
container list with Docker on the host. A healthy agent confirms a Core
connection, but Docker access can still fail. For remote browser access
use HTTPS and a trusted reverse proxy.

On first startup Periphery generates its key pair and retries the connection
while Core starts. Core reads the public key from the read-only agent key
directory. Starting Core before the key exists can cache an empty trust list
and leave the agent unhealthy. The startup command waits for the file.
Periphery pins the first Core public key on the private project network.
Keep this network isolated. Core's private and encryption keys live in
a separate directory with no bind mount in the agent.

## Register running projects

Start and verify the applications with Make first. Choose a quiet window
outside backups and upgrades. Finish any pending Compose changes first.
The host needs `sha256sum` and `realpath`. Use a canonical deployment path
made of ASCII letters, numbers, slashes, dots, underscores and hyphens.
In the private TOML add the selection directly to the host table.

```toml
[data.hosts.nas]
# Keep deploy_host, deploy_path and other existing fields.
komodo_stacks = ["backrest", "beszel", "cloud-sync", "gatus", "miniflux", "notify", "rtorrent"]
```

The selection is per host. Defaults do not grant access. If the profile
includes Backrest, select it alongside any of its Quiesce targets.
Periphery sees these directories at their original paths, including credentials
and tokens, read-only except for `backrest/bin` where the startup script
installs the client. The private overlay is supplied explicitly to Komodo
Compose commands. Unexpected default overrides are still rejected.
Keep the original project names and the two extra Compose files
for Beszel and Backrest. Review both transfer previews before sending.

```sh
make config.diff HOST=nas
make config.apply HOST=nas
make config.verify HOST=nas
make deploy.diff HOST=nas STACK=backrest
make deploy.diff HOST=nas STACK=komodo
make deploy HOST=nas STACK=backrest
make deploy HOST=nas STACK=komodo
make secrets.push HOST=nas STACK=komodo
make up.komodo HOST=nas ARGS='--no-deps --wait periphery'
make komodo.plan HOST=nas
make komodo.import HOST=nas
make komodo.plan HOST=nas
```

Skip the Backrest transfers if it is absent. Recreating Periphery may
briefly interrupt monitoring. Wait for the agent to reconnect. The plan
checks the verified render, deployed files, actual mounts, project labels,
container IDs and service configuration hashes on the host, in Periphery
and on the running containers. Resolve any differences before proceeding.
Authentication uses the selected local administrator and curl inside Core
over SSH. A password change in the UI also requires updating the password
store and rendering the profile. Use printable characters for this login.
The registration helper reads quoted values as JSON and rejects Go-only
control escapes such as `\x01` before making API calls. No API key is created.

An application can still be on an earlier revision. If the plan lists
different files, check each one privately for unexpected settings or inline
secrets. To adopt the reviewed files without deploying the newer revision,
append the exact `KOMODO_REVIEWED=…` printed by the plan to the import
command. The fingerprint covers the whole checked set. Changes invalidate
it. This cannot override differences in Backrest or Komodo, incorrect mounts,
or a service model that differs from the running container. Reconcile
those first. For normal updates after adoption, use the procedure below.

Import creates missing Stack and Procedure records only. Before writing,
it previews image selection for new Stacks listed in `komodo_images`.
Retries skip previews for existing Stacks. Import never deploys,
overwrites or deletes resources. Correct conflicts manually. If a request fails,
check the plan again before retrying. Keep the existing server name.
Core stores Compose YAML, including host paths in overrides, and command
logs in MongoDB and its backups. Leave the Stack environment and tracked
config file lists empty. Never track `.env` or put secrets in Compose YAML.
The config wrapper suppresses variable interpolation and env file resolution
in the model Komodo saves. Review command errors as potentially private.

### Selecting image tags from GitHub

For a subset of managed stacks, add this setting
directly to the host table. Keep the corresponding names in `komodo_stacks`.

```toml
[data.hosts.nas]
# Keep the existing deployment and management settings.
komodo_images = { repo = "example/homelab", stacks = ["gatus", "notify", "cloud-sync", "beszel", "miniflux", "rtorrent"] }
```

Choose a trusted public repository. Anyone who can change `master` can
influence the next manual update. The profile setting is host-specific.
It does not change the rendered application settings or Periphery mounts.
Use the following commands when enabling selection on existing Stacks.
For a new Stack, install the helper with the same transfer steps before
registration. `komodo.import` sets up its wrapper during creation.

If one profile adds a new Stack and enables image selection on an existing
Stack, keep both names in the profile. After the helper transfer, review
`make komodo.plan HOST=nas` and run `make komodo.import HOST=nas` first.
It creates the missing resources and leaves existing wrappers unchanged.
Review the plan again, then run `make komodo.images HOST=nas` and recheck
the plan. Neither command starts an application.

```sh
make config.verify HOST=nas
make deploy.images.diff HOST=nas
make deploy.images HOST=nas
make komodo.plan HOST=nas
make komodo.images HOST=nas
make komodo.plan HOST=nas
```

Review the transfer preview and the plan before each write. The transfer
installs the same [helper](../scripts/komodo-image.sh) in each selected
project as `scripts/komodo-image.sh`. Ordinary full and scoped deployments
protect these copies. To update the helper, repeat the two transfer steps.
The cloud-sync, Miniflux dump and rTorrent containers can see this script
through their read-only scripts mounts. The script contains no credentials.
No application files are replaced by this transfer. The host must already
have a verified deployment marker. If the plan lists different application
files, use the [review steps above](#register-running-projects) and pass
the reviewed `KOMODO_REVIEWED` value to `komodo.images`. A helper mismatch
always blocks registration. The command updates only the wrapper and its
selected steps on existing Stacks. It does not execute a procedure.

After a tag-only merge, run **Procedures → update-<stack>** for one stack.
If the host runs Compose at startup, follow [Host autostart](#host-autostart)
before launching the procedure.
Periphery fetches `<stack>/compose.yaml` from GitHub `master` over HTTPS
without credentials. Both the plan and the procedure compare the deployed
tag with the single literal image under the matching service. Keep the
existing indentation and the exact image format.

| Stack | Required image format | Procedure |
| --- | --- | --- |
| Gatus | `twinproduction/gatus:vX.Y.Z` | `update-gatus` |
| notify | `caronc/apprise:X.Y.Z` | `update-notify` |
| cloud-sync | `rclone/rclone:X.Y.Z` | `update-cloud-sync` |
| Beszel Hub | `henrygd/beszel:X.Y.Z` | `update-beszel` |
| Beszel local agent | `henrygd/beszel-agent:X.Y.Z` | `update-beszel` |
| Miniflux | `miniflux/miniflux:X.Y.Z` | `update-miniflux` |
| Miniflux database and dump client | `postgres:M.N-alpine` | `update-miniflux` |
| ruTorrent and rTorrent | `crazymax/rtorrent-rutorrent:X.Y.Z-0.A.B` | `update-rtorrent` |

Select `beszel` once for both services. One fetch supplies the two tags
for [the Hub and its local agent](../beszel/README.md#komodo-updates).
Each can advance independently. A downgrade of either blocks the whole
procedure. The host's disk override remains in effect, and any Quiesce
guard already required for Beszel runs immediately before `up`.

Select `miniflux` once for all three services. The application can advance
independently. The database and dump client must agree on one tag in each
source. GitHub tags like `19-alpine` and tags for other PostgreSQL majors
appear as ignored. In that case the newer of the deployed and installed
pairs stays selected. See
[Miniflux updates](../miniflux/README.md#komodo-updates) for the checks
before and after a run.

For [rTorrent updates](../rtorrent/README.md#komodo-updates), compare
the ruTorrent and rTorrent versions separately. If one goes up and the
other goes down relative to the deployed tag, the plan marks the GitHub
tag as ignored. The deployed tag must still pass both downgrade checks.
Only a complete tag from one source can be selected.

The higher stable version wins. For notify, cloud-sync, Beszel and the
Miniflux application a floating
GitHub tag such as `1.76` appears as `1.76 (ignored)` and the deployed
tag is used. Both the deployed and installed tags must be exact.
Temporary connection failures, HTTP 408, 429 and server errors are logged
and allow the deployed tag. A missing manifest normally stops the update.
The exception allows rTorrent updates before the first manifest reaches
`master`. Only a complete HTTP 404 response for that stack counts as
`GitHub missing (404)`. In that case the helper uses the deployed
tag if neither component would go backwards. This also applies if the file
is later removed. Check the repository and path if 404 is unexpected.
TLS errors, invalid tags and any selection below the installed version
stop the update.
Raw GitHub responses may briefly be cached after a merge.

The plan reports deployed, GitHub, installed and selected tags without
pulling an image. Use the full procedure to run `config`, `pull` and `up`
in order. The helper pins the selected images for the three steps
and rejects changes to the Compose files or environment in between.
Only the validated image override goes to Compose via stdin. Host paths,
ports, credentials and settings stay local to the server. The plan checks
the running model against those files with the actual image override.

For emergency rollback, check data compatibility and the host tag first.
When no deployment is active, `make up.gatus HOST=nas KOMODO_BYPASS=1`
uses the host manifest directly and can downgrade Gatus. Substitute the
affected stack name for other projects. For Beszel, Miniflux and rTorrent, confirm Quiesce is
idle first. The Make bypass skips that guard. Revert the bad tag on GitHub too
before the next procedure or it may be selected again.

Removing a name from `komodo_images` does not edit the Stack in Core.
Before opting out, reconcile the deployed manifest with the installed
version and verify the container uses only the host Compose file. If its
Compose file label still ends in `,-`, recreate it from the verified host
manifest during a maintenance window. In the Stack settings, Beszel,
Miniflux and rTorrent with Backrest need `bash ../backrest/scripts/komodo-up.sh [[COMPOSE_COMMAND]]`
for `config` and `up` to preserve the Quiesce guard. For the other cases
restore `[[COMPOSE_COMMAND]] --no-interpolate --no-env-resolution` for
`config` alone. Remove the name from the private selection (or remove
`komodo_images` for the last stack), then check `make komodo.plan HOST=nas`.

### Host autostart

The GitHub override lasts for the procedure. The container keeps the
selected image across ordinary restarts, but the file on the host still
names the earlier tag. A later `docker compose up -d` from that file can
undo the upgrade. On the tested Unraid installation, Compose Manager runs
this command at Docker startup. It stops registered projects at shutdown
even with autostart disabled, so disabling autostart can leave services
with `restart: unless-stopped` offline.

For example, after a tag-only Gatus merge, keep autostart enabled and
work outside the backup window.

1. Run `make komodo.plan HOST=nas` **before** transferring files. It warns
   when a selection would be temporary or the running image already
   differs from the deployed tag. Selection still uses both sources.
2. From the reviewed revision, compare the actual changes and run
   `make deploy.diff HOST=nas STACK=gatus`. This previews a whole stack.
   For a tag-only update, stop if paths, ports, scripts or other settings
   would change. Confirm the new tag matches the selection.
3. Run `make deploy HOST=nas STACK=gatus` and immediately run
   **Procedures → update-gatus**. Between these steps the service hash
   can differ from the new file, so `komodo.plan` can refuse the preview.
   Avoid restarting Docker in that window. Autostart skips the procedure's
   checks. If the procedure fails, inspect the running versions before
   retrying or restoring a compatible revision through the same transfer.
4. Repeat `make komodo.plan HOST=nas`. Check that `installed` matches
   `deployed` for each service. If GitHub moved again or you already ran a
   GitHub-only update, use the same reviewed transfer to align the host
   with the running version. Recheck the plan. A matching version does
   not require another pull just to persist the tag.

### Routine updates and recovery

Use the usual scoped `deploy.diff`, `deploy` and, when needed, `secrets.push`
commands. Then run **Procedures → update-<stack>** for one stack at a time.
The procedure pulls images and deploys the entire project. Webhooks,
schedules and automatic updates are disabled. Keep deployments outside
the backup window. Beszel, Miniflux and rTorrent check that Quiesce is
idle immediately before startup when Backrest is included. This check
cannot prevent a new snapshot from starting a moment later.

For **update-backrest**, follow the [Backrest upgrade and recovery steps](../backrest/README.md#upgrades-and-rollback).
Run `make backup.preflight HOST=nas` on the workstation immediately before
starting the procedure. Stop if it fails. Komodo retains the startup
lock and Quiesce checks but cannot enforce the workstation's queue check
or 30-minute window. Even a same-image deploy restarts Backrest.
Direct Start, Stop, Restart and Destroy actions bypass the wrapper. Limit
administrative access and use the procedures.

The selection blocks `up`, `down`, `restart`, `update` and arbitrary `compose`
Make commands for those projects. Logs, status and file transfers remain
available. If Komodo is down, rule out concurrent operations, then use
an explicit one-command override such as
`make up.backrest HOST=nas KOMODO_BYPASS=1 ARGS='--wait'`.
Never set it in the shell environment. It preserves the Backrest startup
checks on `up` and `update`. Raw Compose commands bypass those checks.

**Do not delete a connected Stack to undo an import.** Komodo can run
`compose down` even before the first procedure run. For retirement, stop
deployments, disable the server resource in Core, verify that it is disabled,
then retire the relevant procedures and stacks. Review remaining resources
before enabling the server again. Remove the retired names from the profile,
review stale local and remote settings, and recreate Periphery via Make
to revoke the old mounts. Do not remove the application directories.

## Monitoring and alerts

Leave all three services running for scheduled backups and alerting.
Compose uses `restart: unless-stopped`. Configure [Gatus](../gatus/README.md#alerts)
to check Core and the notification gateway. Leave host CPU, memory and disk
thresholds to [Beszel](../beszel/README.md#alerts).

In Komodo, create a disabled Alerter named `homelab-notify`. Select **Slack**
as the message format and use the local [Apprise](../notify/README.md)
endpoint below. Replace the example address and port with the gateway
reachable from Core on a trusted network.

```text
http://192.0.2.10:8000/notify/homelab?:text=body&title=Komodo&tag=primary
```

Komodo 2.4.0 puts the severity and headline in
[`text`](https://github.com/moghtech/komodo/blob/v2.4.0/bin/core/src/alert/slack.rs).
[Apprise field mapping](https://github.com/caronc/apprise-api#nested--subfield-mapping)
uses it as the message body. The request goes directly to Apprise. No
Slack account, token or extra service is required.

Select these alert types before enabling the Alerter. An empty list sends
every alert, including scheduled starts.

| Alert type | When to expect it |
| --- | --- |
| `ServerUnreachable` | Periphery disconnects or reconnects. Keep unreachable alerts enabled on the server. |
| `ServerDockerUnavailable` | Periphery answers but fails to list containers twice in a row, leaving a managed stack or deployment in an unknown state. |
| `ProcedureFailed` | A procedure with failure alerts enabled fails, including **Backup Core Database**. |
| `StackStateChange`, `StackUnhealthy` | A managed stack changes state unexpectedly or a service fails its Docker healthcheck for the configured duration. |

Select a server and open **Stats → Containers** to see live Docker metrics
even before you import a stack. Import enables
[`send_unhealthy_alerts`](https://komo.do/docs/configuration/alerting) on
every stack. Keep `ignore_services` empty on all managed Stacks so Komodo
checks every service. With Backrest selected it disables state-change alerts only
for Beszel, Miniflux and rTorrent because Quiesce stops them during snapshots.
This also suppresses unexpected stops there. Keep Gatus coverage and check
which services define a Docker healthcheck. A slow recovery can still
trigger an unhealthy alert after a scheduled backup. Review
[Beszel coverage](../beszel/README.md#container-health) after migration.

Use **Test Alerter** once to verify delivery to `primary`. This sends a
real notification even while disabled. Enable the Alerter after the test.
Komodo stores it in MongoDB. Check for an existing one after a restore.

For deployment failure notifications, run deployments through a Komodo
procedure with failure alerts enabled. The direct deploy and database
backup commands bypass `ProcedureFailed`. Make deployments remain independent.

## On-demand operation

For intentional downtime, pause the Core check in Gatus. Finish running
operations and back up changes before stopping. Keep this project out of
any host autostart job if you want it to remain stopped. Resume the check
after starting Core.

```sh
make compose.komodo HOST=nas ARGS=stop
make up.komodo HOST=nas ARGS='--wait'
```

Running application containers keep their own restart policies. The Komodo
UI, API, monitoring, webhooks, schedules and database backup procedure are
unavailable while Core is down. When running, Core polls the server every
minute and keeps update history for 30 days. The agent has its own workspace.
The agent also sees the selected project binds while it is running.
Keep Komodo under Make so it can be recovered independently.

With [Komodo backups in Backrest](../backrest/README.md#komodo-dumps-and-periphery-key),
start the full Komodo stack before each `make backup.configure HOST=nas`.
Backrest can still snapshot existing dumps while Core is stopped. Check
the export time separately.

The [first server](https://github.com/moghtech/komodo/blob/v2.4.0/bin/core/src/startup/mod.rs#L409-L415)
keeps [Auto Prune enabled](https://github.com/moghtech/komodo/blob/v2.4.0/client/core/rs/src/entities/server.rs#L212-L218)
by default. While connected, the daily job can [remove unused images](https://docs.docker.com/reference/cli/docker/image/prune/)
across the host, including pre-pulled and rollback tags without containers.
Be prepared to pull them again. Review Core and Periphery major upgrades
together even when Renovate opens separate pull requests.

Before retiring Komodo, [disconnect its Backrest sources](../backrest/README.md#disable-komodo-backups)
if enabled. Then finish any operations, export the backup and keys, disable
host autostart and run `make down.komodo HOST=nas` before removing the
profile section. Removing a table leaves deployed settings on the host.
Review and retire the old credentials and files separately.

## Test on Unraid

Komodo 2.4.0 with MongoDB 9.0.9 ran on a Xeon E3-1265L v2 with Docker
27.5.1 and Compose 5.7.0. This Ivy Bridge CPU predates the Haswell
requirement in the MongoDB production notes. Treat this as a functional
test on that hardware. The test used temporary bind mounts, isolated
networks, no published ports and no Docker socket. It covered a fresh
start, admin login, agent status, stop/start and container recreation.
The database marker and keys survived recreation. This test preceded the
addition of `init: true` and strict bind mounts.

Three idle samples after recreation gave 71 MiB for Core, 417 MiB for
MongoDB and 27–29 MiB for Periphery (515–517 MiB total). Combined CPU
usage was 0.8–1.3% in `docker stats`. The first run after login reached
about 631 MiB across the three containers. The three image sizes summed to
2.34 GB before layer sharing. The new MongoDB directory used 203 MiB.
MongoDB created its data directories as UID 999, GID 0. The keys were
owned by root with mode `0600`.

A second run with strict bind mounts, `init: true` and Docker access verified
the initial admin login before publishing Core's port. All 30 container
names, IDs and states matched Docker, including stopped containers.
The three services used 622–626 MiB after login and the first backup.
Over 106 seconds they averaged 4.4% of one logical CPU in total.
The UI endpoint responded from a different subnet. Unauthenticated
inventory requests returned HTTP 401 and registration stayed disabled.
No application stacks were imported or restarted in that run.

A subsequent handover registered seven running projects and seven update
procedures. Only Periphery was recreated. Compose 5.8.1 in the agent and
5.7.0 on the host agreed with Docker's configuration hashes for all eleven
application containers. Their IDs and start times stayed unchanged. The
agent saw the host's Backrest directory lock, could write to the client
directory and had read-only access to the scripts. The config wrappers
ran for all seven projects. A second plan required no new resources.
No update procedure was executed during the handover.

An isolated restore into an empty MongoDB on tmpfs reproduced all 18
documents across 27 collections when exported again, including statistics.
After passing `TZ=Europe/Istanbul` to the CLI, a second backup used local
time and restored all 24 documents. Every field outside `Stats` matched.
Two `Stats.disk_used_gb` values changed by one floating-point step
(about 2.84 × 10⁻¹⁴ GB) in the restored database. Compare parsed records
by ID as well as counts when testing recovery. Browser interaction,
application deployment, recovery of encrypted values and long-term
stability remain untested.

## Backups

Run **Backup Core Database** after changes when using Komodo on demand.
New installations schedule it daily and retain 14 completed backups by
default. Backrest covers deployed settings by default. To include dumps
and the local Periphery private key directly in `appdata`, enable
[`backrest_komodo`](../backrest/README.md#komodo-dumps-and-periphery-key)
on that host. MongoDB stays online. Keep Core keys outside Backrest.

For example, on Komodo 2.4.0 with `Europe/Istanbul`, run **Backup Core
Database** at 01:00 and Backrest `appdata` at 03:00. In **Rotate Server
Keys**, the cron expression `0 0 6 26 3,6,9,12 ?` runs at 06:00 on March,
June, September and December 26. This is quarterly (90–92 days). It changes
the Periphery identity. Until the next successful dump and snapshot, the
last matching backup contains the previous identity. To shorten that gap,
run both backups in order after the rotation, allowing for the usual
`appdata` downtime.

1. If using Backrest, verify the full dated folder in the snapshot.
   Otherwise copy it from `BACKUP_DIR` to separate storage.
   Check its [COMPLETE marker](https://komo.do/docs/setup/backup#completion)
   and compare the listed collections with the saved files. A folder with
   only `STARTED` is incomplete. The optional latest `Stats.gz` lives one
   level above the dated folders. Backrest includes it. For matching
   statistics, snapshot or copy it before the next backup replaces it.
2. Store the matching `DATA_DIR/core-keys` (especially `encryption.key` and
   `core.key`), `DATA_DIR/agent-keys` and
   [`PERIPHERY_ROOT_DIRECTORY/keys/core.pq`](https://komo.do/docs/setup/connect-servers#komodo-core-public-key)
   securely and separately from the dumps. Preserve permissions. Keep each
   set with its backup date, including across key rotations. Repeat the
   backup if a rotation overlapped it. Save any local agent workspace files
   you need to recover separately.

### Moving existing dumps

`BACKUP_DIR` is required. Before upgrading an existing deployment, check
the current Core mount for `/backups` and pick a window between jobs.
On installations that used `DATA_DIR/backups`, copy that directory's
contents, including the shared statistics file, to the new private
directory. Preserve ownership and permissions. Verify the copy before
switching mounts.

Apply the profile, review and deploy the Komodo stack, then send its
settings as in [Setup](#setup). Recreate only Core with
`make up.komodo HOST=nas ARGS='--no-deps --wait core'`. Check the
actual mount and run **Backup Core Database**. Verify the new completed
dump includes the expected stacks and procedures. The new backup replaces
the shared `Stats.gz`. If `backrest_komodo` is enabled,
[refresh the Backrest binds](../backrest/README.md#komodo-dumps-and-periphery-key)
and verify the next snapshot. Retire the old copy only after these checks.

### Restore

Use an isolated host and a fresh **empty** database. The
[restore operation](https://komo.do/docs/setup/backup#restore) merges documents
and leaves unrelated ones in place. Restore the same stack versions, host
settings, matching keys and a complete dated directory under
`BACKUP_DIR`. Follow Setup through `secrets.push`. Leave Core and
Periphery stopped.

If only `core-keys/encryption.key`, `core-keys/core.key` and
`agent-keys/periphery.key` survive, restore them under `DATA_DIR` on
the isolated host. Use `km key compute --format json file:/path/to/key`
on each identity key (`core.key` and `periphery.key`). Keep the output
private. Save only Core's public part in both `core-keys/core.pub` and
`agent-keys/core.pub`, and Periphery's in `agent-keys/periphery.pub`.
Use Core's full `public.fingerprint` pair in
`PERIPHERY_ROOT_DIRECTORY/keys/core.pq`. Before starting the agent,
compare Periphery's full pair with its registration in the dump
(`Server.info.public_key` and `Server.info.public_key_post_quantum`
joined by a dot). If they differ, recover the key matching that dump.

From the workstation, start only MongoDB and open a
one-off shell in the Core image on the internal database network.

```sh
make up.komodo HOST=nas ARGS='--no-deps --wait mongo'
make compose.komodo HOST=nas ARGS='run --rm --no-deps core sh'
```

In that shell, substitute the verified folder name. The bundled CLI uses
separate destination variables. Confirm the target is `mongo:27017`, database
`komodo`, and the selected folder is correct before accepting the prompt.

```sh
folder=2026-12-01_01-00-00
test -s "/backups/$folder/COMPLETE" || exit 1
export KOMODO_CLI_DATABASE_TARGET_ADDRESS="$KOMODO_DATABASE_ADDRESS"
export KOMODO_CLI_DATABASE_TARGET_USERNAME="$KOMODO_DATABASE_USERNAME"
export KOMODO_CLI_DATABASE_TARGET_PASSWORD="$KOMODO_DATABASE_PASSWORD"
export KOMODO_CLI_DATABASE_TARGET_DB_NAME=komodo
exec km database restore --restore-folder "$folder"
```

Only after a successful import, run `make up.komodo HOST=nas ARGS='--wait'`
from the workstation. Verify login, restored resources, agent trust and
access to encrypted values before reconnecting production workloads.
