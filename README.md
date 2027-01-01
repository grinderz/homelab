# homelab

Each service has its own Docker Compose stack. Supply deployment paths,
credentials and schedules in the private configuration for each host.
The stack definitions work independently of the host's storage layout.

    homelab/
      chezmoi/           private file templates for the selected profile
      scripts/profile.py validates host data, render and transfer lists
      scripts/deploy.py  runs deployment checks and rsync on the workstation
      scripts/remote.py  runs SSH commands, including Compose and Backrest startup
      scripts/komodo.py  registers existing projects and procedures in Komodo
      scripts/komodo-image.sh  selects a stable image tag for opted-in Komodo stacks
      scripts/komodo_check.py  verifies Periphery mounts and Compose service hashes
      deploy-root.sh     checks the destination over SSH before a transfer
      networks.sh        creates shared networks (run once per host)
      secrets-chown.sh   hands .env and config/ to each stack's PUID:PGID (make secrets.push runs it)
      <stack>/
        compose.yaml     the service
        .env.example     every host-specific value, with comments
        .env             real values, gitignored
        README.md        setup and operations for that stack

## Rules

- One directory per stack, one `compose.yaml` per directory. A stack is what
  gets started and stopped together; unrelated services do not share a file.
- Keep host-specific settings in gitignored `.env` files, rendered configs
  and `compose.override.yaml` for extra mounts. `compose.yaml` stays the same
  on every host.
- Shared networks are external, created by `networks.sh`, referenced with
  `external: true`. Only services that talk to each other join `proxy`.
- Data stays outside the repo. Config a service writes to itself (tokens,
  databases) is mounted as a directory, gitignored.
- Use versioned image tags. [Renovate](https://docs.renovatebot.com/docker/#preservation-of-version-precision)
  keeps the tag precision, so use a full patch tag for stacks like Backrest
  where each patch should appear in review. Every Quiesce update gets its
  own PR. Follow the [Backrest upgrade procedure](backrest/README.md#upgrades-and-rollback)
  to switch the daemon and hook client together. Other minor and patch
  updates share the weekly `container images` PR. Major updates get separate
  PRs, except for [PostgreSQL major upgrades](miniflux/README.md#major-postgresql-upgrades),
  which require a manual migration. Deploy routine
  updates one stack at a time. For example, run
  `make deploy.diff HOST=nas STACK=gatus`, `make deploy HOST=nas STACK=gatus`
  and `make update.gatus HOST=nas`. For [Komodo-managed projects](komodo/README.md#register-running-projects)
  review and transfer the files, then run the `update-gatus` procedure for the last step.
  With [image selection](komodo/README.md#selecting-image-tags-from-github)
  enabled for Gatus, notify, cloud-sync, Beszel, Miniflux or rTorrent, a supported
  tag-only change in GitHub master can run through the matching procedure.
  On hosts that run Compose at startup, [keep the deployed tags in sync](komodo/README.md#host-autostart)
  to avoid reverting the update.

## New host

Run the commands below on a workstation with GNU Make 4.4.1+, Bash, SSH
and `sort -V`. On macOS use Homebrew's `gmake` or put its `gnubin` directory
first on `PATH` so `make` uses that version. Use a current rsync. Both ends
need rsync 3.0+ with `-s` so paths containing spaces stay intact over SSH.
Use Python 3.14+ on the workstation for remote Make commands in both
configuration modes, local profile commands and tests. The deployment
scripts use the standard library and the installed SSH and rsync clients.
They do not require Python on the Docker host.
Managed profiles need chezmoi and password store access. Backrest setup
also needs Docker with Compose locally.

The host needs SSH, a POSIX shell, `find`, `cmp` and Docker with the Compose
plugin. For [Miniflux](miniflux/README.md#setup) use Docker Engine 25+
and Compose 2.24+ for [startup health checks](https://docs.docker.com/reference/dockerfile/#healthcheck).
The host receives a deployment copy without Git metadata.

Set `DEPLOY_PATH` to a dedicated directory such as `/srv/appdata/homelab`.
**Never use `APPDATA_DIR` or its parent.** Deploy overwrites files with
matching paths. Use an absolute path.
Spaces are supported. Avoid `.` and `..` path components,
wildcards, quotes, backslashes, dollar signs and backticks. Use real directories
for the destination, stacks and their `config` and `bin` subdirectories.
For an [existing deployment](#existing-deployments), check the marker first.

Full and single-stack deployments keep files that exist only on the host.
Only `make deploy.diff` uses `rsync --dry-run --delete` to list these
paths as `host only (kept)`. Before removing an obsolete path manually,
check the running mounts and the previous settings on the host. A new
profile can point to a different location while the old one still holds data.

The preview omits protected files and host-only entries under `config/`,
where containers keep runtime state. Deploy still updates versioned files
there. It skips local copies of Apprise's `store/`, `.scheduler.pid` and
`*.guard` files. Review removed configuration files separately.

### Managed profiles

Make reads `$XDG_CONFIG_HOME/homelab/source/chezmoi.toml` for local
rendering and deployment. An unset or empty `XDG_CONFIG_HOME` defaults to
`~/.config`. Set `HOMELAB_CONFIG` to select a different TOML file. Keep
[the example](chezmoi.example.toml) in Git and the private TOML outside
the checkout so a deployment cannot transfer it.

On trusted workstations with dotfiles, use a separate Syncthing folder
for the TOML alone. Dotfiles links `~/.config/homelab/source` to
`~/sync/homelab/` once the TOML exists. With a custom `XDG_CONFIG_HOME`,
create the link under that base or set `HOMELAB_CONFIG`. Keep rendered
files, state and credentials outside the synced folder. The example uses
the profile name `nas`. Choose lowercase letters, digits, hyphens and
underscores, starting with a letter or digit.

1. For a fresh installation, run `umask 077`. With dotfiles, wait for
   synchronization, then set `private="$HOME/sync/homelab"`. For a local
   setup without dotfiles, use
   `private="${XDG_CONFIG_HOME:-$HOME/.config}/homelab/source"`.
   Run `mkdir -p "$private"`. Only if no file exists, copy the example
   with `cp -n chezmoi.example.toml "$private/chezmoi.toml"`.
   If using dotfiles, apply the link before running the profile commands.
2. Set `deploy_host` (an SSH alias) and `deploy_path` under
   `[data.hosts.nas]`. Each profile must declare its own destination.
   The controller merges tables in `[data.defaults]` recursively and
   replaces lists in full. A stack table in defaults enables the stack
   everywhere. For an optional stack, keep the table under its host.
3. Review the stack sections, paths and schedules. Omit the optional
   [Komodo](komodo/README.md) table unless you want to grant its agent
   access to the host's Docker socket. Put each secret
   on the first line of its password entry. Leading and trailing spaces
   are preserved. Use a random hexadecimal token for Gatus and its
   producers because it also appears in YAML and shell commands.
   The templates resolve
   `{{passp:entry}}` via `passp show entry`. Without that executable they
   use `pass show entry`, with `PASSWORD_STORE_DIR` defaulting to
   `~/sync/pass`. Missing or empty values stop the render. The server
   needs neither the password store nor chezmoi.
4. Use literal absolute host paths for service data, including rTorrent's
   `STATE_DIR` and every download directory. Compose resolves `./data` inside
   the stack, where a deployment could overwrite it. Profile checks
   and deployment reject relative paths and overlaps in either direction
   between writable data directories and `deploy_path`.
   Backrest's read-only `APPDATA_DIR` can contain the deployment.
   Give cloud-sync separate mirror and history trees, outside each other
   and other services' data. The first sync can move unrelated files into
   history before Backrest is configured. The profile checks both trees
   before rendering and deployment. Backrest and Beszel can still mount
   them for reading through `backrest_mounts` and `beszel_extra_fs`. Check real
   mounts and aliases on the host as the workstation compares path names only.
5. Check the render, then apply interactively on the workstation.

```sh
make config.check HOST=nas    # validate fields and render without installing files
make config.status HOST=nas   # changed filenames only
make config.diff HOST=nas     # missing, contents, mode or unmanaged
make config.apply HOST=nas    # explicit local write
make config.verify HOST=nas   # fail on any difference
```

All configuration commands use this repository's `chezmoi/` and the selected
profile. The previews never print file contents. Review any interactive
conflicts locally because a raw diff can contain secrets. The configuration
targets ignore `args` and `ARGS`. **Passing `--dry-run` through either
variable to `config.apply` still writes files.** Use `config.diff` to preview.

| Local data for `nas` | Default location |
| --- | --- |
| Applied files, mode `0600` | `~/.config/homelab/hosts/nas/` |
| Chezmoi state | `~/.local/state/homelab/hosts/nas/chezmoi.boltdb` |
| Optional copies from the server | `~/.local/state/homelab/hosts/nas/pulled/` |

The first location follows `XDG_CONFIG_HOME`. The latter two follow
`XDG_STATE_HOME`. Keep both bases separate. Repeat the checks and apply on
each workstation. Changing a password used only on the workstation requires
no action in homelab. When a host profile references the changed entry,
check the selected store, then render, apply and verify the profile before
pushing its settings.

**Removing a stack from a profile** leaves existing files on disk.
`config.diff` lists files outside the current render as `unmanaged`.
Review those files, move them outside the profile if appropriate, then
verify again. Apply and push refuse unexpected files. Review server-side
copies separately. In particular, an old rTorrent setting `WEB_BIND=`
can still publish the UI on all interfaces.

### Rotating the shared Gatus token

The example profile uses one `passp` entry for `gatus_monitor.token`,
`cloud_sync.HEARTBEAT_TOKEN` and `backrest_seed.gatus_token`.

1. After changing the entry, run `make config.diff HOST=nas` **before**
   `config.apply`. Expect changes to the Gatus checks, cloud-sync environment
   and Backrest seed. This compares local files only.
2. Between syncs and backups, apply and verify the profile. Run
   `make secrets.push HOST=nas STACK=gatus` and repeat for `cloud-sync` and
   `backrest`. Check that Gatus loaded the new settings. Recreate cloud-sync
   with `make up.cloud-sync HOST=nas` or the [Komodo procedure](komodo/README.md#routine-updates-and-recovery)
   `update-cloud-sync` for a managed stack.
3. **Existing Backrest plans keep their old token.** In the Backrest UI,
   replace the bearer token in both success and failure hooks for each
   affected plan. Run [`make backup.configure HOST=nas`](backrest/README.md#plans)
   before the next backup. It preserves the hook commands. Confirm the next
   cloud-sync and Backrest reports arrive in [Gatus](gatus/README.md#checks).

### Migrating an existing workstation

If you already use `~/sync/homelab/chezmoi.toml`, leave it in place.
Check `make dotfiles.status` and run `make dotfiles.apply` in the dotfiles
checkout. Verify that only `source` points into the synced directory.
Keep `~/.config/homelab/` and `hosts/` as real local directories.
Until the link exists, pass `HOMELAB_CONFIG="$HOME/sync/homelab/chezmoi.toml"`
to Make. Run `make config.check HOST=nas` and `make config.diff HOST=nas`
with your profile before applying any changes.

For older workstations using shared desktop settings, copy the former
server settings into `[data.hosts.nas]`, preserving nested
tables and password references. Move the gateway channel list to
`[[data.hosts.nas.notify_channels]]`. Keep the desktop client's URL in its
own configuration. Check all profiles before retiring the previous private
settings on the last workstation. The former shared `config.mk` and
unscoped renders are never selected automatically. Keep them available
for comparison until the new files and permissions are verified. Then
remove the obsolete local copies, including the former `config.mk`,
after checking for any secrets that still need to be migrated. Keep
the new `hosts/` directory and the `source` link intact.

### Standalone checkout

For manual configuration without a profile, run `umask 077`, then
`cp local.mk.example local.mk` in a new checkout. Set `DEPLOY_HOST`,
`DEPLOY_PATH` and `SECRETS_SOURCE := .` explicitly. Prepare the gitignored
files from the examples and instructions for each stack. Supply the
[Backrest](backrest/README.md) seed, [Gatus](gatus/README.md) checks and
[notify](notify/README.md) channels yourself. Backrest requires a nonempty
seed on first startup. Skip the `config.*` targets and omit `HOST` from the
deployment examples below. For an external directory of prepared stack
settings, set `SECRETS_SOURCE` to its path. Verify that it belongs to
the same host before a push.

### Deploying

Pass `HOST=nas` on the command line for every managed remote operation,
including Compose commands and backup configuration. Keep `DEPLOY_SSH`
in `local.mk` for workstation-specific SSH options. The selected host
supplies both deployment coordinates and the source of settings. Mixing
`HOST` with standalone destination or source arguments is rejected.

The full deployment below is for a new host. Review the destination and
selected files first. On an existing host with a pending Quiesce upgrade,
**keep the new Backrest Compose file off the server until the maintenance
window**. Use `STACK=<name>` for unrelated stacks and follow the
[Backrest upgrade procedure](backrest/README.md#upgrades-and-rollback)
when ready to switch versions.

    make deploy.diff HOST=nas           # preview transfers and retained host-only files
    make deploy HOST=nas                # rsync the repo to DEPLOY_HOST:DEPLOY_PATH
    make secrets.push HOST=nas          # send settings from the verified host profile
    make secrets.seed-rclone HOST=nas   # once, if using cloud-sync and the host has no token
    make networks HOST=nas              # shared docker networks, once
    make up.<stack> HOST=nas            # start the other stacks before Backrest

For [Backrest](backrest/README.md#setup), verify the storage mounts and create
the data, cache and repository directories before starting the stack. The
seed defaults to opening an existing repository. Enable `auto_initialize`
on the selected host only for a new repository. Check the plan with Docker
on the workstation, then start the stack on the host. Both `make up.backrest` and
`make update.backrest` install the hook client from the same Quiesce image
that runs the daemon. Only update while both services are idle and the
ticket directory is empty.

    make backup.validate
    make up.backrest HOST=nas ARGS='--wait'
    make backup.configure HOST=nas

Start new projects with Make before selecting them in `komodo_stacks`.
With the optional [Komodo handover](komodo/README.md#register-running-projects),
Make still deploys files, verifies settings, configures Backrest and runs
Komodo itself. Run application updates from **Procedures**. The first
procedure run can recreate containers. Importing projects does not run it.

Managed `make secrets.push HOST=nas` compares the complete local render and
file modes with the profile. It sends selected, verified files directly
to the host by checksum with mode `0600`. It never uses the checkout
as an intermediate copy. A standalone external source uses the same
file list for the checkout and host. With `SECRETS_SOURCE=.` the checkout
itself supplies the files. Review obsolete overrides on the host separately.

Rclone refreshes its own tokens. Ordinary pushes leave them alone.
`make secrets.pull HOST=nas STACK=cloud-sync` saves a separate local copy
under the host's `pulled/` directory, including the live rclone token.
Pull keeps previous copies of files missing on the server. Check the
token and destination before seeding, especially after changing hosts.
To bootstrap a host, prepare or restore the
[rclone configuration](cloud-sync/README.md#setup) under
`pulled/cloud-sync/config/rclone.conf`, then run
`make secrets.seed-rclone HOST=nas`. It skips any existing token file.
In standalone mode pull and seed use the gitignored paths in the checkout by
default. To keep them separate, pass the same `PULL_DIR` on the command
line to both `make secrets.pull` and `make secrets.seed-rclone`. Managed
profiles always use their own state directory.

### Unraid example

Compose Manager keeps one project directory per stack under
`/boot/config/plugins/compose.manager/projects/`. The project's `indirect`
setting points to the deployed stack directory. For example, with
`DEPLOY_PATH=/mnt/user/appdata/homelab`, the `cloud-sync` project points
to `/mnt/user/appdata/homelab/cloud-sync`.

With autostart enabled, Compose Manager can run `docker compose up -d`
from the deployed files when Docker starts. This can revert an image
selected only through GitHub. Follow the [Komodo autostart steps](komodo/README.md#host-autostart).
For Backrest this can replace
the Quiesce daemon while leaving the old client installed. Follow the
[Backrest upgrade procedure](backrest/README.md#upgrades-and-rollback).
`make update.backrest HOST=nas` checks the queue after pulling images.
For a managed stack, run `make backup.preflight HOST=nas` on the workstation
immediately before `update-backrest`. Komodo does not enforce the 30-minute
window. Both workflows install the matching client.

Match `PUID` and `PGID` to the share's ownership. For a share where SMB
users and containers write as `nobody:users`, use `PUID=99` and `PGID=100`.
Check that SMB users can edit files created by the containers. Rclone
also needs write access to the directory containing `rclone.conf` so it
can replace the file when refreshing a token.

## Existing deployments

The first `make deploy` creates a `.homelab-deploy` marker automatically
only in a new or empty destination. `make deploy.diff` never writes it.
The same marker protects the whole deployment when using `STACK`.
Settings transfers also stop on an invalid marker. They can still read
and write settings on an unmarked installation without adopting it.

If a previous deployment has no marker, verify the host and directory
and check that all application data lives outside the deployment tree.
Run `make deploy.init` once, then review `make deploy.diff`. Initialization
checks the existing stack layout and writes only the marker. It cannot
detect application data inside a recognized stack directory. If it refuses
the directory, check for unrelated files or a missing stack definition.
Keep the marker managed by Make.

### Recover an incomplete deployment

If an older deploy removed a stack definition but left its settings,
leave the original tree and live bind mounts in place. Never create the
marker by hand.

1. Pause Backrest schedules and wait for jobs, restic readers and hooks
   to finish. If Backrest is stopped, leave it stopped. Record the original
   Compose projects, volumes and bind sources. Preserve the remaining
   settings and service data.
2. Verify the original [Quiesce state and tickets](backrest/README.md#quiesce-state-and-recovery).
   If the Compose file is missing or outdated, or the client is missing, follow
   [recovery with the original containers](backrest/README.md#missing-compose-file-or-hook-client).
   This also covers a stopped Backrest. Stop unless you can confirm
   `idle` and an empty ticket directory. A fresh deploy does not install
   the hook client.
3. Use a known good revision with the same Quiesce version. Set
   `DEPLOY_PATH` to a new, empty directory under `APPDATA_DIR`, outside
   the old deployment. Review `make deploy.diff`, then run `make deploy`
   and `make secrets.push`. Check for missing overrides. Restore service
   state separately, including [rclone tokens](cloud-sync/README.md#setup).
   For `komodo_images`, restore the [image helper](komodo/README.md#selecting-image-tags-from-github)
   with `make deploy.images.diff HOST=nas` and, after review,
   `make deploy.images HOST=nas`. Ordinary deployments skip these copies.
4. Verify the original project names, Quiesce volumes and data paths,
   including rTorrent's `STATE_DIR`. Update any Unraid Compose Manager
   pointers. Recreate the other stacks with the new bind paths before
   [setting up Backrest](backrest/README.md#setup). Resume schedules only
   after the manual snapshot and restore checks pass.

## Makefile

Use `make help` for the full list. Add `HOST=nas` to remote commands for a
managed host. The following references also apply to standalone installations.
Set `DEPLOY_SSH` to the SSH command and its options. For example, in
`local.mk` use `DEPLOY_SSH := ssh -F "$(HOME)/.ssh/host config"`.
Make expands its variables first. Python splits the result into arguments
and expands a leading `~` in paths. No local shell runs here. Replace
shell variables such as `$$HOME` with `$(HOME)` and use `env NAME=value ssh`
for environment assignments. Both checks and rsync use the same arguments
and resolve relative paths from the checkout, overriding any inherited
`RSYNC_RSH`.

To reuse a connection between checks and transfers, optionally set
`ControlMaster auto`, `ControlPersist 60s` and `ControlPath ~/.ssh/homelab-%C`
for the deployment alias in your SSH client config. Keep the socket in a
directory accessible only to your user. This can reduce hardware key prompts.

    make deploy.diff                          preview transfers and retained host-only files over SSH
    make deploy                               rsync the repo to the host (.env, rclone.conf untouched)
    make ps                                   list containers, reporting stacks without a host .env as not configured
    make docker.usage                         rank all host containers by writable layer and log size
    make komodo.plan HOST=nas                 check running projects and preview registration
    make komodo.import HOST=nas               create missing stacks and procedures without deployment
    make deploy.images.diff HOST=nas          preview helper transfers for selected stacks
    make deploy.images HOST=nas               transfer just the common image selection script
    make komodo.images HOST=nas               enable image selection on existing Stacks
    make up.<stack> / logs.<stack> / update.<stack>   docker compose on the host
    make lint                                 Compose config, ShellCheck, Ruff and pre-commit
    make lint.ruff                            Python checks and formatting validation
    make test                                 offline deployment, Docker usage, backup, rTorrent and DNS tests
    make secrets.pull                         fetch host settings and rclone.conf to a separate local copy
    make secrets.push                         deploy settings for the selected stacks
    make secrets.seed-rclone                  install a missing rclone.conf once

Use a stack listed by `make stacks`. Compose targets check the name before
opening SSH. Treat `ARGS` as trusted shell input. Make expands variables
first, so use `$$` to pass a dollar sign to the remote shell. For example,
`make compose.backrest HOST=nas ARGS="exec -T backrest sh -c 'id -u'"`
passes `id -u` as one argument to the container shell.

`make docker.usage HOST=nas` runs once over SSH, including stopped containers
and those outside this repository. It reads Docker size information and file
metadata on the Linux host, without reading log contents or installing a service.

- `EXTRA` is the writable layer plus the current `json-file` log and its
  numbered rotations (including compressed files). Rows are sorted by known
  bytes before rounding. For other log drivers or inaccessible files, `?`
  means unknown and `>=` marks a lower bound. The `none` driver counts as zero.
- `IMAGE` is the logical root filesystem size minus the writable layer.
  Images can share layers, so there is no image total. Volumes, bind mounts,
  build cache and filesystem overhead are outside this report. Use
  `docker system df -v` on the host for Docker's shared and unique image sizes.

Pass `STACK=rtorrent` to `make deploy.diff`, `make deploy`, `make secrets.push`
or `make secrets.pull` to limit the transfer to that stack. Omit `STACK` for
the whole repository.

`make deploy.diff` excludes the settings sent by `make secrets.push`.
There is no preview for the secrets transfer. **`make deploy` and
`make secrets.push` ignore `args` and `ARGS`.** Passing `--dry-run` through
either variable still runs the transfer.

GitHub Actions runs `make lint`, `make test` and `make backup.validate` on
pull requests and pushes to `master`. The offline tests use Python 3.14 and
chezmoi in CI. Run the full suite on Linux with rsync, flock and GNU
coreutils. Tests invoke `make` by name, so put GNU Make 4.4.1+ first on `PATH`.
On macOS put Homebrew's GNU coreutils and findutils `libexec/gnubin`
directories on `PATH` before the system utilities. The dump health tests
use GNU find's minute rounding for newly written archives. Tests that
simulate the Linux Docker host are skipped on macOS.
The plan check pulls the Quiesce image from GHCR.

### Adding a stack

Make discovers directories with a `compose.yaml`. For managed profiles,
add the environment template and an entry in `STACKS` in
[`scripts/profile.py`](scripts/profile.py). The profile renderer supplies
that list to chezmoi. A host enables the stack through its settings.
Grant Periphery access and image selection separately in the host profile.

For an appdata target, choose whether Komodo should report state changes
during scheduled stops in `QUIESCE_GUARD` in
[`scripts/komodo_check.py`](scripts/komodo_check.py). Keep the idle check
in every supported update path. Health alerts stay enabled. For GitHub
tag selection, specify the trusted image repositories and tag rules in
the Python checks and the Bash helper. `make test` compares these rules
with Compose and the Quiesce plan using public examples and simulated
updates. The live plan check still requires the six original containers.

## Stacks

- `cloud-sync` — mirrors configured rclone remotes to local storage.
- `backrest` — backups of the server itself (restic + web UI) into a local
  repository. It sends alerts via `notify` and heartbeats to `gatus`.
- `beszel` — host and container monitoring with a hub (UI and SQLite
  history) and an agent on the Docker host.
- `gatus` — uptime checks, status page and heartbeats from cloud-sync and Backrest.
- [`komodo`](komodo/README.md) — optional management UI with a local
  Periphery agent and MongoDB. Keep it running for scheduled database backups
  and [alerts through notify](komodo/README.md#monitoring-and-alerts).
  Existing deployments and Backrest hooks work independently.
- `miniflux` — feed reader with its own postgres.
- `notify` — Apprise gateway for service and workstation alerts. Configure
  delivery channels in the private TOML.
- [`rtorrent`](rtorrent/README.md) — rTorrent with the ruTorrent web UI,
  category inboxes and manual library moves. Follow the session migration
  guide before the first start on an existing host.

## Monitoring

All three services send alerts through [notify](notify/README.md).

| Service | What to check |
| --- | --- |
| [Beszel](beszel/README.md#alerts) | Host resource thresholds and per-container CPU, memory and network history. |
| [Komodo](komodo/README.md#monitoring-and-alerts) | Periphery connectivity, managed stack state and health, failed procedures including deployments and database backups. |
| [Gatus](gatus/README.md#alerts) | Endpoint availability from the Gatus network and missing or failed job heartbeats. |

Keep Beszel's `ContainerHealth` alert enabled during migration. Follow the
[coverage check](beszel/README.md#container-health) before turning it off
on a host. Komodo can display live metrics for containers outside its
managed stacks.

## Backups

The [Backrest `appdata` plan](backrest/README.md#direct-appdata-snapshots)
runs on its configured schedule or when you select **Backup now**.
Its hooks contact Quiesce over a private Unix socket. The Compose service
and container are both named `quiesce`. On Unraid, set **Skip** for
`backrest` and `quiesce` in Appdata Backup. Exclusions follow container
names, so an exclusion for the old name does not cover the new container.

Quiesce stops only the running containers among `rtorrent`, `miniflux-db-dump`,
`miniflux`, `miniflux-db`, `beszel-agent` and `beszel`. They stay offline
while restic reads the source directories directly. The end hook asks
Quiesce to restart those containers, waiting for PostgreSQL to be healthy
before starting its clients. Gatus and the Apprise gateway (`notify`) stay
online. The snapshot includes their deployed configuration and skips Gatus
check history.

Store the local restic repository on a separate disk. Snapshots include
the stopped PostgreSQL cluster, any available Miniflux dumps, Beszel's
SQLite databases and rTorrent state. Backrest contributes only `/data/config.json`
from its runtime directory. The 14 torrent data mounts stay excluded.
Set Komodo's required `BACKUP_DIR` to a dedicated directory on the backup
disk. To include [Komodo dumps and the Periphery key](backrest/README.md#komodo-dumps-and-periphery-key)
in `appdata`, first [enable the Backrest admin login](backrest/README.md#built-in-admin-login),
then set `backrest_komodo = true` under `[data.hosts.nas]`.
Komodo stays online. Keep the [Core recovery keys](komodo/README.md#backups)
separately.

The separate `cloud` plan covers the local mirrors and dated history
from [cloud-sync](cloud-sync/README.md).

| Job | Source | Scheduling and retention |
| --- | --- | --- |
| Miniflux `db-dump` | Running PostgreSQL database | First hourly check after midnight. Keep `DUMP_KEEP` successful dumps (default 7). |
| Backrest `cloud` | Local cloud mirrors and rclone history | Configure the plan independently of rclone's `HISTORY_DAYS`. |
| Backrest `appdata` | Deployed configuration and the application data listed above | Allow time for the database dump before the snapshot. |
| Backrest `flash` | Unraid boot configuration | Configure the plan only on hosts with the boot mount. |
| Unraid Appdata Backup | Containers outside homelab | Exclude stacks covered by `appdata` and avoid overlapping jobs. |

Set the schedule and retention for each Backrest plan in the private seed
before first startup. For an existing installation, review and edit the
active plans in Backrest. Match the Gatus heartbeat deadlines to the intervals.

Set `DUMP_DIR` and `DUMP_KEEP` in `miniflux/.env` and `REPO_DIR` in
`backrest/.env`. For a profile, edit `[data.hosts.nas.miniflux]` and
`[data.hosts.nas.backrest]` in the private TOML before rendering those files.

Backrest sees the dumps read-only at `/userdata/appdata/miniflux/dumps`
and the repository at `/repos/local`.
When moving the dumps, update the [Backrest mount](backrest/README.md)
to match `DUMP_DIR`. See [Miniflux operations](miniflux/README.md#operations)
for retries and [recovery](miniflux/README.md#recovery) for restore options.
