# gatus

[Gatus](https://github.com/TwiN/gatus) runs uptime checks and serves
a status page. The `nas` profile in `~/.config/homelab/source/chezmoi.toml` defines
the checks in `[data.hosts.nas.gatus_monitor]`. The workstation renders
`~/.config/homelab/hosts/nas/gatus/config/config.yaml`. The push reads it
directly alongside `.env`, keeping LAN hosts and personal names out of
the checkout. History is SQLite under `DATA_DIR`.

    gatus/
      compose.yaml          Gatus, UI on PORT, SQLite in DATA_DIR
      config/config.yaml    checks + alerting (rendered, see above)

## Backups

Gatus stays online during [Backrest appdata snapshots](../backrest/README.md#direct-appdata-snapshots).
Restore the deployed `gatus/` directory, including `.env` and
`config/config.yaml`. The dedicated `DATA_DIR` holds disposable SQLite
history and is excluded from new snapshots. Use an empty data directory
on a fresh host. Rerun `make backup.configure HOST=nas` after moving the mount.

## Checks

Configure at least one active check. Each entry has a `name`, `group`,
optional `interval` (1m) and `conditions`. The profile checks for duplicate
keys across active and external endpoints after expanding DoH addresses.
Gatus [normalizes names and groups](https://github.com/TwiN/gatus/blob/v5.38.0/config/key/key.go)
so `DNS_1` and `dns-1` in the same group collide.
Set a `url` for these checks:

- `icmp://host`, `tcp://host:port` — default condition `[CONNECTED] == true`
- `http(s)://…` — default `[STATUS] == 200`
- `url` = a DNS server plus `dns = { query_name, query_type }` — default
  `[DNS_RCODE] == NOERROR`

For [DNS over HTTPS](#dns-over-https), use a `doh` table in place of `url`.

Producers POST their results to external endpoints. An explicit failure
or recovery takes effect on the first report. For example:

    curl -X POST -H "Authorization: Bearer $TOKEN" \
        "http://gatus:8080/api/v1/endpoints/cloud-sync_yandex/external?success=true"

The endpoint key is `<group>_<name>`. Set a shared bearer token using a
`passp` reference in the private TOML. For active checks only, omit both
`external` and `token`. Cloud-sync reports after every run.

Use the remote name in the group specified by `HEARTBEAT_URL` (`cloud-sync`
in the example) and `<host>-<plan ID>` in the `backrest` group.
Gatus lowercases each part and turns punctuation
such as `_` and `.` into hyphens. The sender and daily report check use
the same key. For example, host `NAS_1` and plan `My.Cloud` report to
`backrest_nas-1-my-cloud`. Keep the original plan ID and display name.
The profile rejects duplicate sender keys even when Gatus runs elsewhere.

The Backrest seed sets these URLs on first start. For existing plans,
check both success and error hooks in the Backrest UI. If an old URL uses
an unnormalized name, replace just its endpoint key, preserving the token,
query parameters and hook conditions. Pushing a new seed leaves existing
hook URLs in place. Check the next scheduled report in Gatus.

### Daily reports

Set `heartbeat = "daily"` on each daily job in the private profile.
Keep the existing name, group, token and producer URL.

```toml
[[data.hosts.nas.gatus_monitor.external]]
group = "backrest"
name = "nas-appdata"
heartbeat = "daily"
```

The profile adds `nas-appdata-report` in the same group. Every 15 minutes
Gatus checks its own [24-hour history](https://github.com/TwiN/gatus/blob/v5.38.0/api/chart.go#L130-L185)
over loopback. A failure or partial backup counts as a report. In that case
`nas-appdata` is DOWN and `nas-appdata-report` can be UP. A report alone
cannot confirm that a snapshot exists.

The history window starts on the hour and covers 24–25 hours. Nine
consecutive empty or failed checks add two hours of grace plus up to
15 minutes until the first poll. Expect an alert after about 26–27h15m
of silence. The first poll with data resolves it. The dashboard can show
failed polls during the grace period.

The profile omits the native heartbeat for daily jobs because its synthetic
timeouts would count as reports. Old timeouts can remain visible for up to
25 hours. On a fresh database the check can alert after two hours without a
first report. Restarting Gatus resets the pending failure count. SQLite
preserves history and triggered alerts for unchanged checks.

For other schedules use a duration such as `8h` for a six-hour sync. The
[native timer](https://github.com/TwiN/gatus/blob/v5.38.0/watchdog/external_endpoint.go#L14-L65)
checks once per interval. With `26h`, detection can take nearly 52 hours
and a later report can hide a single missed run.

### DNS over HTTPS

The [example profile](../chezmoi.example.toml) runs six independent checks
in the single Gatus container. Each IP has its own status, history and alert.
The `internet` group uses `<provider>-<protocol>-<ip>` names so the dashboard
and notifications show `dns` for ordinary DNS and `doh` for DNS over HTTPS.
The total is six requests per ten minutes. With the example alert thresholds,
a failure needs three consecutive failed checks and recovery needs two
successful checks on that IP.

| Provider | Addresses | Check every 10 minutes |
| --- | --- | --- |
| Yandex | `77.88.8.8`, `77.88.8.1` | DNS on UDP port 53, NOERROR and a nonempty answer |
| Google | `8.8.8.8`, `8.8.4.4` | HTTPS GET with an encoded A query |
| Cloudflare | `1.1.1.1`, `1.0.0.1` | HTTPS GET with an encoded A query |

On the test host both Yandex addresses returned HTTP 200 over HTTP/2
and closed HTTP/1.1 connections without sending a response. The
[Gatus 5.38.0 client](https://github.com/TwiN/gatus/blob/v5.38.0/client/config.go#L218-L243)
uses a custom TLS configuration without enabling HTTP/2 in
[Go's transport](https://github.com/golang/go/blob/go1.26.3/src/net/http/transport.go#L464-L488).
The two Yandex checks test ordinary unencrypted DNS. They cannot detect an
outage confined to Yandex DoH. Check HTTP/1.1 support before adding providers.

```toml
[data.hosts.nas.gatus_monitor.doh]
query_name = "example.com"
timeout_ms = 6000

[[data.hosts.nas.gatus_monitor.endpoints]]
name = "google-doh"
group = "internet"
doh = { provider = "google", ips = ["8.8.8.8", "8.8.4.4"] }
interval = "10m"
```

The profile renderer encodes one [RFC 8484](https://www.rfc-editor.org/rfc/rfc8484#section-4.1)
GET query at render time and appends the IP to each check name. Use distinct
IPv4 addresses per provider, a unique lowercase provider ID and an ASCII
hostname without a trailing dot. The settings above are the defaults.
The timeout accepts 1–9000 ms. Ordinary HTTP and DNS entries still use
their own `url`, headers and conditions.

For standalone installations, the equivalent entry for one address in
`config/config.yaml` is shown below. The encoded question is `example.com IN A`
with ID zero. Each provider needs a separate entry for each address.

```yaml
endpoints:
  - name: google-doh-8.8.8.8
    group: internet
    url: "https://8.8.8.8/dns-query?dns=AAABAAABAAAAAAAAB2V4YW1wbGUDY29tAAABAAE"
    interval: 10m
    headers:
      Accept: application/dns-message
    client:
      timeout: 6000ms
      ignore-redirect: true
    conditions:
      - "[STATUS] == 200"
      - "len([BODY]) > 29"
    alerts:
      - type: custom
```

Gatus verifies TLS, refuses redirects and checks for HTTP 200 and a body
longer than the question. A DNS error can also arrive with HTTP 200.
The HTTPS checks do not decode the binary response, validate the MIME
type or verify the returned A records. The native DNS checks use
`[DNS_RCODE]` and the response body. Run `make test` from the repository
root to test the generated checks offline.

## Choosing a Gatus image in Komodo

For an existing managed Stack, enable [image selection](../komodo/README.md#selecting-image-tags-from-github)
for `gatus`. Keep the literal `image: twinproduction/gatus:vX.Y.Z` format.
After merging a tag-only update, check [host autostart](../komodo/README.md#host-autostart)
and run **Procedures → update-gatus**.
Use the normal scoped deployment for changes to checks, mounts and ports.
See the [shared setup and rollback instructions](../komodo/README.md#selecting-image-tags-from-github)
before using the emergency bypass.

## Health checks

### Gatus

The [Gatus health endpoint](https://github.com/TwiN/gatus/blob/v5.38.0/api/api.go#L94-L99)
returned HTTP 200 and `{"status":"UP"}` on port 8080 inside the Docker
network. Check monitored services separately on the dashboard.
The [5.38.0 image](https://github.com/TwiN/gatus/blob/v5.38.0/Dockerfile#L12-L21)
uses `scratch` and contains no shell or HTTP client. The
[Gatus binary](https://github.com/TwiN/gatus/blob/v5.38.0/main.go#L23-L55)
starts the server even with a `healthcheck` argument. Leave the Docker
healthcheck unset for this image.

For an optional independent check, open **Network Monitors → Add Monitor**
in Beszel, select the Docker host and choose HTTP. With the default
published port and the agent on the host network, use
`http://127.0.0.1:8083/health`. Change the port to match `PORT`.
The [Network Monitor Loss alert](https://beszel.dev/guide/network-monitors#alerts)
uses the failure rate over the last hour. Probes pause while Backrest
stops Beszel for an appdata snapshot.

### Syncthing

For a Syncthing instance managed outside this repository, point Gatus at
the [unauthenticated health endpoint](https://docs.syncthing.net/rest/noauth-health-get.html)
on the GUI port, for example `http://192.0.2.10:8384/rest/noauth/health`.
HTTP 200 with `{"status":"OK"}` confirms the API responds. Check device
connections and folder sync status in Syncthing.

For a future Docker healthcheck, this shell probe passed inside
`linuxserver/syncthing` build `v2.2.0-ls241` with HTTP on the default port.
It rejects redirects. For HTTPS, use the configured scheme and a hostname
that matches the certificate.

```sh
code=$(/usr/bin/curl -qfsS --noproxy '*' --max-time 5 -o /dev/null \
  -w '%{http_code}' http://127.0.0.1:8384/rest/noauth/health) && test "$code" = 200
```

## Alerts

For an always-on [Komodo](../komodo/README.md#monitoring-and-alerts), enable
the optional `komodo` check in the [example profile](../chezmoi.example.toml).
Point it at Core's `/version` endpoint using an address reachable from
Gatus. Core is on its own Docker network. A successful response confirms
the API is reachable. Komodo monitors its connection to Periphery separately.

The `notify` check uses `http://notify:8000/status` on the shared `proxy`
network. Keep one check per service. With the default one-minute interval
and example thresholds, Gatus alerts after three failures and resolves
after two successes. The dashboard can report a failed gateway even when
that same gateway cannot deliver the outage notification.

`alerting.custom` posts to the notify stack (tag `primary`) on failure and on
recovery: title `DOWN|UP group/name`, body with the failing conditions.
Set the default `failure_threshold` and `success_threshold` in
`[data.hosts.nas.gatus_monitor]`. To tolerate short outages during backups,
override `failure_threshold` on an individual check in the private TOML.
For example, this check alerts on the fifth consecutive failure and keeps
the default recovery threshold.

```toml
[[data.hosts.nas.gatus_monitor.endpoints]]
name = "reader"
group = "apps"
url = "http://reader:8080/health"
interval = "1m"
failure_threshold = 5
```

External heartbeats keep their own thresholds of one failure and one
success. After a change, repeat the local configuration steps below and
run `make secrets.push HOST=nas STACK=gatus`.

## Setup

Run Make from the workstation repository root and use `HOST=nas` for
each host command. Follow the [new host instructions](../README.md#new-host)
for the first deployment.

1. Set the [environment keys](.env.example) in `[data.hosts.nas.gatus]`.
   Run `make config.apply HOST=nas` and `make config.verify HOST=nas`.
   For standalone settings, set `SECRETS_SOURCE := .` in `local.mk` and
   prepare `gatus/.env` and `gatus/config/config.yaml` in the checkout.
   Skip `config.*` and omit `HOST` in that mode.
2. On an existing host, run `make deploy HOST=nas STACK=gatus`,
   `make secrets.push HOST=nas STACK=gatus` and `make networks HOST=nas`.
   Start Gatus with `make up.gatus HOST=nas`.
3. Open the UI on `PORT`. Check startup errors with `make logs.gatus HOST=nas`.

After a change to the checks, apply and verify the profile and run
`make secrets.push HOST=nas STACK=gatus`. Check the status page for all
six IPs. For a Compose change, preview and deploy the stack first and
run `make up.gatus HOST=nas` after pushing its settings.
