# notify

The [Apprise API](https://github.com/caronc/apprise-api) gateway receives
text and a tag, then sends the alert to channels carrying that tag.
The `nas` profile in `~/.config/homelab/source/chezmoi.toml` defines each channel
under `[[data.hosts.nas.notify_channels]]`. Adding Discord or email later
takes one more channel entry.

    notify/
      compose.yaml          apprise-api, key "homelab"
      config/homelab.yml    channels and tags, private to the host

For [Komodo image selection](../komodo/README.md#selecting-image-tags-from-github),
check [host autostart](../komodo/README.md#host-autostart) and use
**Procedures → update-notify** after merging a tag change. Recreating
the gateway briefly interrupts notification delivery. Check `/status`
afterwards.

## Tags

- `primary` — the default delivery channel.
- `fallback` — tried by the senders when `primary` reports a delivery failure.
- `critical` — attached to every channel: one post reaches them all.

Apprise itself does not retry: one attempt per channel, HTTP 424 when any
channel failed or no channel carries the tag. The `primary → fallback` order is
the sender's job (see `notify()` in cloud-sync).

## Sending

Inside docker (every stack on the `proxy` network):

    curl -sS --data-urlencode "body=disk 95%" --data-urlencode "title=[host] cloud" \
        --data-urlencode "tag=primary" http://notify:8000/notify/homelab

From a workstation, use the server address and published `PORT` with the
same `/notify/homelab` path. An optional desktop `notify` client can post
to that endpoint using `notify -t "title" text`, `notify -g critical text`
or stdin.
Optional fields: `type=info|success|warning|failure`, `format=text|markdown|html`.

## Config

Run Make from the workstation repository root. Pass `HOST=nas` to each
command for this profile. For a standalone installation, set
`SECRETS_SOURCE := .` in `local.mk` and prepare `notify/.env` and
`notify/config/homelab.yml` in the checkout. Skip `config.*` and omit
`HOST` for standalone commands.

`make deploy HOST=nas` protects the remote channel file.
`make config.apply HOST=nas` resolves `{{passp:NAME}}` placeholders from
the password store and writes the channel list to
`~/.config/homelab/hosts/nas/notify/config/homelab.yml`.
`make secrets.push HOST=nas STACK=notify` sends this file and the rendered
`.env` directly to the host. Both files keep mode `0600`. The transfer sets
ownership to the same `PUID` and `PGID` as Apprise. Each defaults to `1000`
when omitted or empty. For a standalone installation use plain numeric
assignments such as `PUID=99` and `PGID=100` in `.env`.
`APPRISE_CONFIG_LOCK=yes` hides the config from the web UI. The container
never writes it.

To add a channel, store the secret, then add a `[[data.hosts.nas.notify_channels]]`
entry with `name`, Apprise `url` and `tags`. Repeat the local apply and
verification steps and push the settings. For a channel-only change, use
`make restart.notify HOST=nas` to reload the file. On a Komodo-managed stack,
a normal update can leave the same process running. After ruling out
concurrent deployments, use `make restart.notify HOST=nas KOMODO_BYPASS=1`
for this one restart. Check `/status` and verify delivery to the intended
channel. The gateway briefly stops accepting messages during the restart.

### Worker count

The stack defaults to two Gunicorn workers for occasional alerts. This
leaves capacity for requests while one worker recycles. On Unraid with
eight logical CPUs, [Apprise's default](https://github.com/caronc/apprise-api)
of `2 × CPU + 1` started 17 workers. With Apprise API 2.4.0, reducing that
to two lowered container memory in `docker stats` from about 1,050 MiB to
275 MiB after the first health check. Four concurrent `GET /status` requests
returned HTTP 200. This measures idle usage and readiness. It does not
measure delivery latency or memory under sustained load.

Set `APPRISE_WORKER_COUNT = 2` in the existing `[data.hosts.nas.notify]`
table or `APPRISE_WORKER_COUNT=2` in the standalone `.env`. Use a positive
integer. Increase it if simultaneous alerts start timing out. After changing
the count, apply and verify the profile, push the settings and run
**Procedures → update-notify** if managed by Komodo. Otherwise run
`make up.notify HOST=nas ARGS='--wait'`. A restart keeps the old environment.
Allow for a brief interruption while Compose recreates the gateway.

## Setup

1. Set the [environment keys](.env.example) in `[data.hosts.nas.notify]`.
   For standalone setup, start from the same example and configure each
   URL and tag in the private channel file.
2. For Telegram, create a bot via @BotFather and add it to a private channel
   or group. Store its token at the prompt using an unused entry name.
   The examples use `passp`. If it is unavailable, substitute `pass` after
   running `export PASSWORD_STORE_DIR="${PASSWORD_STORE_DIR:-$HOME/sync/pass}"`.

   ```sh
   passp insert service/telegram/example
   ```

   Post in the channel or send a command addressed to the bot in the group.
   For a new bot without a webhook or another poller, read the chat IDs with
   [getUpdates](https://core.telegram.org/bots/api#getupdates). This passes
   the URL to curl on stdin and prints only IDs.

   ```sh
   passp show service/telegram/example |
     awk 'NR == 1 && /^[0-9]+:[A-Za-z0-9_-]+$/ { print "url = https://api.telegram.org/bot" $0 "/getUpdates" }' |
     curl -qfsS --config - |
     jq -er '[.result[] | .message.chat.id // .channel_post.chat.id // empty] | unique[]'
   ```

   Use the intended chat ID and the matching `{{passp:service/telegram/example}}`
   reference in the `tgram://` URL in the private TOML. For manual
   configuration, supply the final URL in the protected YAML file.
   Standalone pushes do not expand placeholders.
3. Follow the [new host instructions](../README.md#new-host) on first
   deployment. For the managed profile run `make config.apply HOST=nas` and
   `make config.verify HOST=nas`. On an existing host, run
   `make deploy HOST=nas STACK=notify`,
   `make secrets.push HOST=nas STACK=notify`, `make networks HOST=nas` and
   `make up.notify HOST=nas`. For a registered Komodo stack, replace the
   final `up` with **Procedures → update-notify**. For channel-only changes
   follow [Config](#config). Send a test post as above.
