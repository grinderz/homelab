# beszel

[beszel](https://github.com/henrygd/beszel): lightweight server monitoring. The
hub keeps history in sqlite under `DATA_DIR` and serves the UI on `PORT`; the
agent runs on the host network, reads docker stats from the socket and reports
to the hub over ssh (the hub's key, `AGENT_KEY`).

    beszel/
      compose.yaml          hub + agent for this host
      .env                  DATA_DIR, PORT, AGENT_PORT, AGENT_KEY, TZ, ZONEINFO_DIR

## Setup

Run Make from the workstation repository root. The examples use profile
`nas` in `~/.config/homelab/source/chezmoi.toml`. Pass `HOST=nas` on each
host command.
For a standalone installation, set `SECRETS_SOURCE := .` in `local.mk`,
prepare `beszel/.env` from [the example](.env.example) and supply any
Compose override there. Omit `HOST` and skip the `config.*` commands.

1. For a managed installation, set the [environment keys](.env.example)
   under `[data.hosts.nas.beszel]`. On a fresh host leave `AGENT_KEY` empty
   for the first hub start. Run `make config.apply HOST=nas` and
   `make config.verify HOST=nas`. The push reads the files directly from
   `~/.config/homelab/hosts/nas/beszel/`.
2. Follow the [new host instructions](../README.md#new-host) on first
   deployment. On an existing host, run `make deploy HOST=nas STACK=beszel`,
   `make secrets.push HOST=nas STACK=beszel` and `make networks HOST=nas`.
   With an existing hub and key, start both
   services with `make up.beszel HOST=nas`.
3. For a fresh install, start only the hub with
   `make up.beszel HOST=nas ARGS=beszel`. Open the UI, create the admin and
   read the public key under *Add system*. Set `AGENT_KEY` in the private
   TOML and repeat the local apply and verify commands, or update the
   standalone settings. Then run `make secrets.push HOST=nas STACK=beszel`
   and `make up.beszel HOST=nas`. Add the system in the UI with the host
   address and `AGENT_PORT`.

## Alerts

Hub → Settings → Notifications, one shoutrrr URL through the notify stack
(`generic+http` = plain http to the gateway, `template=json`, `$tag` becomes a
field of the JSON body; verified with the shoutrrr fork beszel embeds):

    generic+http://notify:8000/notify/homelab?template=json&messagekey=body&titlekey=title&$tag=primary

Set CPU, memory, disk and status thresholds per system in the UI.
Configure delivery channels in [notify](../notify/README.md) and keep
their credentials in `passp`.
For a single container, use **All Containers** to inspect CPU, memory
and network history. Beszel 0.21.2 [retains](https://github.com/henrygd/beszel/blob/v0.21.2/internal/records/records_deletion.go#L59-L75)
minute samples for an hour and eight-hour averages for 30 days.
Short spikes can disappear in the averages.

### Container health

Keep `ContainerHealth` enabled with a 10-minute delay during migration to
[Komodo](../komodo/README.md#monitoring-and-alerts). This alert applies to
the entire Docker host. It fires when one or more containers stay
`unhealthy` and resolves when none are unhealthy. It relies on Docker
healthchecks. A stopped container alone cannot trigger it.

Before disabling it, finish migrating the stacks and verify that Komodo
reports unhealthy services through `notify`. Compare coverage with every
container that has a Docker healthcheck, including the management services
themselves. Keep the alert if any would lose coverage. During the overlap,
both services may report the same failure.

## Operations

### Komodo updates

Add once to the [image selection](../komodo/README.md#selecting-image-tags-from-github)
list as `beszel`. The two lines in `make komodo.plan HOST=nas` refer to
the Hub and the agent on the Docker host. Each uses its own exact tag.
The agents installed on other systems stay outside this Compose project.

Check [host autostart](../komodo/README.md#host-autostart) and run
**Procedures → update-beszel** once for the local stack. The helper
uses the original Compose file and disk override together. When Backrest
is included, it requires an idle Quiesce status immediately before startup.
Avoid the backup window. Check both container healthchecks, then confirm
that each system reports fresh data in the Hub. This setup was tested
with Hub 0.21.2 and agents on 0.21.0 and 0.21.2. Review release notes
before upgrading across versions with protocol changes.

### Host settings

The hub and agent resolve `TZ` using the host's read-only timezone database.
Set `ZONEINFO_DIR` if the host stores it outside `/usr/share/zoneinfo`.
The directory must contain the selected zone.

- To run the agent on another host, copy the top-level `x-zoneinfo` block
  and the `beszel-agent` service to its Compose file. Use the same `KEY`,
  make `LISTEN` reachable from the hub and add the system in the UI.
- Extra disks: the agent only sees docker's backing device as "root", so real
  disks are extra filesystems — `compose.override.yaml` (host-side like `.env`,
  rendered from `[data.hosts.nas.beszel_extra_fs]`, label = a directory on the
  disk, mounted read-only at `/extra-filesystems/<label>`). Docker Compose and
  Compose Manager both pick the file up on their own. Use an existing
  absolute directory for each disk. A label is a single directory name.
  Quote it in TOML if needed, e.g. `"disk #1" = "/mnt/archive #1"`.
  The agent will fail to start if a source directory is absent. Verify
  the disk itself is mounted even if its mount point still exists.
- Data is tiny (a few MB, hub + agent cache under `DATA_DIR`); it is part of the appdata backup, nothing else to do.
