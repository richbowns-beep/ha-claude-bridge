# ha-claude-bridge

A small MCP server that lets Claude read and control your Home Assistant
instance — including creating and editing **schedules, scenes and
automations**, not just toggling devices. Built to run as a Docker container
next to Home Assistant on Unraid.

Why this exists instead of Home Assistant's built-in MCP/Assist support:
that integration is designed for controlling devices you've already exposed
to voice assistants, not for authoring new automations or scenes. This
bridge talks to Home Assistant's config API directly, so Claude can actually
write automation/scene definitions on your behalf.

## What it gives Claude

- `ha_status` — connectivity/version check
- `list_entities`, `get_state` — look things up
- `list_todo_items` — read the items on a to-do list, such as the Alexa shopping
  list. Read-only; ticking off or removing items goes through `call_service`
- `call_service` — general immediate control (turn on/off, set brightness,
  activate a scene, anything `domain.service`)
- `schedule_entity` — the common case: "turn X on at 07:00 and off at
  23:00[, on weekdays]". Re-running it for the same entity replaces the old
  schedule rather than duplicating it.
- `get_automation` / `set_automation` / `delete_automation` — full
  automation authoring for anything schedule_entity can't express
- `get_scene` / `set_scene` / `delete_scene` — scene authoring
- `get_script` / `set_script` — script authoring (scripts can be run by Alexa/Google voice, unlike automations)
- `list_devices`, `list_registry_entities`, `remove_device` — read and
  manage Home Assistant's **device/entity registry** (over its WebSocket
  API, since the REST API doesn't expose this at all). This is the data
  behind Settings -> Devices & Services -> Devices — useful for finding
  dead/leftover devices, understanding what an automation's "device
  action" actually points at, and cleaning up entries that have gone
  stale (e.g. after a Zigbee device is re-paired or removed).
- `rename_device` — rename a device and/or move it to another area (the
  device page's "Edit" button). Entity IDs are left alone, so nothing that
  uses them breaks.
- `rename_entity` — change an entity's friendly name and/or entity_id. A new
  entity_id is **not** carried into automations, scenes or dashboards that
  use the old one; Claude is told to check for those first.
- `update_core_settings` — change Home Assistant's general settings
  (Settings -> System -> General): unit system (metric / US customary,
  optionally converting existing sensors' units), location, time zone,
  currency, country, language, home zone and internal/external URLs.
- `get_voice_exposure` / `set_voice_exposure` — check and change which
  voice assistants (Alexa via Home Assistant Cloud, Google Assistant, HA
  Assist) can see an entity: the toggles in Settings -> Voice assistants ->
  Expose. `get_voice_exposure` also reports whether an entity is exposed
  only because "expose new entities" is on.
- `set_expose_new_entities` — turn an assistant's "Expose new entities"
  default on or off.
- `set_entity_unit` — set the unit a sensor is displayed in (the unit
  picker in its settings dialog), e.g. °F -> °C, or clear the override.
- `get_backup_config` / `set_backup_config` — read and change automatic
  backups (Settings -> System -> Backups): schedule, how many to keep,
  where to store them, and whether to include the history database.
- `get_energy_dashboard` / `set_energy_meter` / `set_energy_dashboard` —
  read and change the Energy dashboard (Settings -> Dashboards -> Energy):
  add an electricity, gas or water meter with its cost, or replace the
  sources and tracked devices wholesale. Reading also returns Home
  Assistant's own warnings about the settings.
- `list_dashboards` / `get_dashboard` / `set_dashboard` — read and edit
  dashboards (Settings -> Dashboards) over the WebSocket API.
  `set_dashboard` replaces a dashboard's whole config.
- `check_dashboards` — find cards pointing at entities that no longer
  exist (the ones showing "Entity not available").
- `replace_entity_in_dashboards` — repoint cards from an old entity_id to
  a new one across every dashboard, e.g. after `rename_entity`. A dry run
  unless called with `apply=true`; matches whole ids only, inside
  templates too. YAML-mode dashboards are reported but not changed.

### Unraid server tools (optional)

The same bridge can also look after the Unraid server it runs on, through
the [Unraid API](https://docs.unraid.net/API/). These only read:

- `unraid_check_health` — the maintenance check: a list of anything that
  needs attention, worst first. Covers the array not started, disabled or
  missing disks, disk read/write errors, hot disks, full disks (using each
  disk's own Unraid thresholds), SMART status, overdue, failed or paused
  parity checks, autostart containers that aren't running, unread Unraid
  warnings and alerts, high memory use and UPS problems. Also lists
  containers with updates waiting.
- `unraid_status` — overview: version, uptime, CPU/memory, array capacity,
  parity check, notification counts, containers, VMs, UPS.
- `unraid_list_disks` — every array slot (temperature, errors, space) and
  physical disk (SMART, model, serial).
- `unraid_list_containers`, `unraid_container_logs` — Docker containers,
  their update status, and the end of a container's log.
- `unraid_list_notifications` — Unraid's own notifications (the bell).
- `unraid_parity_history`, `unraid_list_shares`, `unraid_list_vms`.
- `unraid_list_logs`, `unraid_read_log` — the syslog and other logs.

And these change the server (only if the API key is allowed to, see below):

- `unraid_restart_container` — restart (or start) containers.
- `unraid_update_containers` — update containers to their newest image
  with Unraid's own updater (the Docker tab's "Update" button), by name
  or every one with an update waiting. Updates can take minutes, so they
  run in the background: the tool waits ~45 s, then hands back a job id.
- `unraid_container_jobs` — how those restarts/updates went.
- `unraid_parity_check` — start, pause, resume or cancel a parity check
  (Main → Array Operation). Starts a read-only check unless you ask for
  one that also corrects parity.
- `unraid_auto_update_status` — the nightly automatic container updates
  (below): on or off, next run, what they skip, and what the last run did.

The bridge refuses to restart or update itself and its `cloudflared`
tunnel (that would cut off the chat that asked, and the bridge's image is
built locally, so `update.sh` updates it). Set
`UNRAID_PROTECTED_CONTAINERS` in `.env` to change that list.

See [Set up Unraid access](#set-up-unraid-access-optional) to switch these on.

### Sonarr and Radarr tools (optional)

- `arr_status` — checks the bridge can reach both apps, and which folder and
  quality profile new titles would get. Read-only.
- `arr_send_watchlist` — adds series to Sonarr and films to Radarr. By
  default it's a dry run that only shows what each title matched. It adds a
  title only on a clear match of name and year, skips ones already in the
  library, and doesn't start searching for downloads unless asked to.

See [Set up Sonarr and Radarr](#set-up-sonarr-and-radarr-optional).

Every write tool applies immediately to your real devices — there's no
staging/approval step inside the bridge itself. Claude has been instructed
to describe what it's about to do and check with you first, but you're
relying on that instruction, not a technical safeguard. Don't hand the
`BRIDGE_TOKEN` to anyone/anything you wouldn't trust with direct control of
your house.

## 1. Set up Home Assistant

1. Create a long-lived access token: your HA profile (bottom-left) →
   **Security** tab → **Long-lived access tokens** → **Create Token**. This
   token has whatever permissions your HA user account has — consider
   creating a dedicated non-admin HA user for this if you want to limit
   blast radius, though admin is required for the config API to work fully.
2. Note the address the bridge will use to reach HA. If HA runs with host
   networking on your Unraid box (the common default), this is just the
   box's LAN IP, e.g. `http://192.168.1.50:8123`.

## 2. Configure the bridge

```
cp .env.example .env
```

Fill in `HA_URL`, `HA_TOKEN`, and generate a `BRIDGE_TOKEN`:

```
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

`BRIDGE_TOKEN` is a second, separate secret — it's what protects *this*
bridge from anyone who finds its URL; `HA_TOKEN` is what the bridge uses to
talk to Home Assistant. Keep `.env` out of git (already in `.gitignore`).

## 3. Run it on Unraid

If you have the `docker compose` plugin:

```
docker compose up -d --build
```

Otherwise (e.g. a plain Unraid install without the compose plugin), build
and run the container directly:

```
docker build -t ha-claude-bridge:latest .
docker run -d --name ha-claude-bridge --restart unless-stopped \
  --env-file .env -p 8000:8000 ha-claude-bridge:latest
```

Note: `docker restart` does **not** re-read `--env-file` — if you change
`.env` later, you need to `docker rm -f ha-claude-bridge` and re-run the
`docker run` command above, not just restart it. If you're running
`cloudflared` attached via `--network container:ha-claude-bridge` (see
below), recreating this container gives it a new container ID, which
breaks that attachment — recreate `cloudflared` the same way afterwards.

This starts the bridge on port 8000. Check the logs, then confirm it's
reachable:

```
curl -H "Authorization: Bearer <your BRIDGE_TOKEN>" http://<unraid-ip>:8000/mcp \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"test","version":"0"}}}'
```

A 401 without the header and a real JSON-RPC response with it means it's
working.

## 4. Expose it so Claude's cloud servers can reach it

Claude connects over the public internet, so `http://<unraid-ip>:8000`
alone isn't reachable from outside your network. Your Nabu Casa and UniFi
Teleport setups don't help here — Teleport is a personal VPN for *your*
devices to join the home network, not a way for a third party (Claude) to
reach in.

**Recommended: Cloudflare Tunnel.** No port forwarding, no exposed firewall
rules — `cloudflared` makes an outbound connection to Cloudflare and gives
you a stable HTTPS URL (needs a domain added to a free Cloudflare account).
Unraid has a `cloudflared` Community App template, or run it as a sibling
container:

```yaml
  cloudflared:
    image: cloudflare/cloudflared:latest
    command: tunnel run
    environment:
      - TUNNEL_TOKEN=<from the Cloudflare Zero Trust dashboard>
    restart: unless-stopped
```

Point the tunnel's public hostname (e.g. `ha-bridge.yourdomain.com`) at
`ha-claude-bridge:8000` inside the tunnel config.

**Alternative:** a reverse proxy (e.g. Nginx Proxy Manager, which you may
already run on Unraid) with a port-forward and a real TLS certificate. More
moving parts, and opens a port on your router — Cloudflare Tunnel is less
work and doesn't require that.

## Updating

On the Unraid box, run:

```
bash /mnt/user/appdata/ha-claude-bridge/update.sh
```

It pulls the latest code, rebuilds the image, replaces the bridge
container, and recreates the `cloudflared` container on the new one (a
`cloudflared` attached with `--network container:ha-claude-bridge` stops
working once the old bridge container is removed). The tunnel token is
copied from the existing `cloudflared` container's start command and never
printed. It waits for the bridge to start and the tunnel to reconnect, and
stops with the relevant log if either doesn't. Start a new Claude chat
afterwards to pick up any new tools.

### Automatic updates

To have new code on GitHub's `main` branch go live on its own, run this
once on the Unraid box:

```
bash /mnt/user/appdata/ha-claude-bridge/install-auto-update.sh
```

Every 10 minutes it runs `auto-update.sh`, which checks GitHub and runs
`update.sh` only when `main` has moved on. Updates are logged to
`/var/log/ha-claude-bridge-update.log`. The schedule is kept in
`/boot/config/plugins/dynamix/ha-claude-bridge.cron`, so it survives
reboots. To turn it off, delete that file and run `update_cron`.

Anything merged into `main` then reaches your house within about 10
minutes, so only merge code you'd trust with control of your devices.

### Updating Home Assistant itself

Home Assistant runs as an Unraid Docker container, so it can't update
itself, and the bridge deliberately has no Docker access. Instead Claude's
`request_home_assistant_update` tool leaves a request inside the bridge
container. `auto-update.sh` (every 10 minutes) runs `ha-update-request.sh`,
which picks the request up with `docker exec`, runs Unraid's own container
updater (the Docker tab's "Update" button: pull the newest image, recreate
the container from its template) and writes the result back, which
`get_home_assistant_update_status` reports. Claude is told to ask before
requesting an update and to suggest a backup first.

To see what it would do, without changing anything:

```
bash /mnt/user/appdata/ha-claude-bridge/ha-update-request.sh --check
```

Updates are logged to `/var/log/ha-claude-bridge-update.log`.

### Nightly container updates

The bridge also keeps your other Unraid containers up to date by itself.
Once a night, in the hour set by `UNRAID_AUTO_UPDATE_HOUR` (default 05:00,
in Home Assistant's time zone, so after the 04:00 Home Assistant update),
it asks Unraid which containers have a newer image and updates them one
at a time with Unraid's own updater, as `unraid_update_containers` does.
It then leaves a notification in Home Assistant listing what it updated,
or what failed.

It never touches the bridge, its `cloudflared` tunnel or Home Assistant
(which has its own nightly update with a backup first, below). It runs
inside the bridge, so it needs the API key's **Docker → Update** permission
and nothing on the Unraid host. Settings in `.env` (run `update.sh` after
changing them):

- `UNRAID_AUTO_UPDATE=0` turns it off.
- `UNRAID_AUTO_UPDATE_HOUR=3` changes the hour (0–23).
- `UNRAID_AUTO_UPDATE_EXCLUDE=Plex-Media-Server,Radarr` leaves those
  containers alone; update them by hand or by asking Claude.

Ask Claude "what did the container auto-update do?" to see the last run
(`unraid_auto_update_status`).

### Nightly Home Assistant updates

`auto-update.sh` also runs `ha-nightly-update.sh`, so once a night (the
first run after 04:00) Home Assistant updates itself if a new version is
out. It:

1. downloads the newest image for the container's tag and compares it with
   the one running; if they match it stops there;
2. skips brand-new monthly releases (`x.y.0`) and waits for the first fix
   (`x.y.1`), since `.0` releases are the ones most likely to break things;
3. takes a Home Assistant backup and doesn't update unless it succeeds;
4. updates through `ha-update-request.sh` (so
   `get_home_assistant_update_status` shows the result), waits for Home
   Assistant to come back and leaves a notification there saying what
   changed, or why it didn't update.

It needs nothing beyond the auto-update setup above, and talks to Home
Assistant using `HA_URL`/`HA_TOKEN` from `.env`, so `HA_URL` must work from
the Unraid host itself (a LAN address does; a Docker container name
doesn't). Settings in `.env`, read each night, no restart needed:

- `HA_NIGHTLY_UPDATE=0` turns it off.
- `HA_NIGHTLY_ALLOW_DOT_ZERO=1` takes `.0` releases straight away.

To see what it would do right now, without changing anything:

```
bash /mnt/user/appdata/ha-claude-bridge/ha-nightly-update.sh --check
```

Its log is `/var/log/ha-claude-bridge-update.log`, with the bridge's own.

## Set up Unraid access (optional)

1. Check the Unraid API is there. It's built into Unraid OS 7.2 and later.
   On older versions, install the **Unraid Connect** plugin from Community
   Apps (you don't need to sign in to Unraid Connect for this).
2. Create a read-only API key: Unraid web UI → **Settings** → **Management
   Access** → **API Keys** → **Create**. Name it e.g. `claude-bridge` and
   give it the **Viewer** role. A Viewer key can't change anything on the
   server, whatever the bridge asks for.

   To let Claude restart and update containers too, also add the
   permission **Docker → Update** to the key (under Permissions → Add
   Permission). That allows starting, stopping, restarting and updating
   containers, but not deleting them or touching anything else. You can
   edit an existing key to add it.

   To let Claude start, pause and cancel parity checks, also add
   **Array → Update**. Be aware this permission covers the whole array
   API, which includes starting and stopping the array; the bridge only
   uses it for parity checks.
3. Add to `.env` on the Unraid box
   (`/mnt/user/appdata/ha-claude-bridge/.env`):

   ```
   UNRAID_URL=http://<unraid-ip>
   UNRAID_API_KEY=<the key>
   ```

   If opening `http://<unraid-ip>` in your browser redirects you to an
   `https://…myunraid.net` address (SSL set to "Strict"), use that address
   instead; the tools say so if this is the problem.
4. Run `update.sh` (see [Updating](#updating)) so the container picks up
   the new settings: a plain `docker restart` doesn't re-read `.env`.
5. Start a new Claude chat and ask "is my Unraid server healthy?".

The thresholds the health check uses for disk temperatures, parity check
age and memory are in `.env.example`.

## Late smart meter readings (optional)

If your meter readings reach the Bright app late, the Glow integration's
"today" sensors stay near zero and the Energy dashboard misses the real
figures. The bridge can read the last 10 days from Glow every two hours and
write them into Home Assistant's long-term statistics against the hour the
energy was used (`glow:electricity_consumption`, `glow:electricity_cost`,
`glow:gas_consumption`, `glow:gas_cost`). The first run goes back 90 days.

1. On the Unraid server, run:

   ```
   bash /mnt/user/appdata/ha-claude-bridge/glow-setup.sh
   ```

   It asks for your Bright app login, saves it in `.env` and restarts the bridge.
2. Ask Claude to check `glow_import_status`, then to point the Energy
   dashboard at the `glow:` statistics **instead of** the "today" sensors
   (using both would count everything twice).

## Set up Sonarr and Radarr (optional)

1. On the Unraid server, open the terminal and run:

   ```
   bash /mnt/user/appdata/ha-claude-bridge/arr-setup.sh
   ```

   It finds both apps' addresses and API keys on the server, checks they
   work, saves them in `.env` and restarts the bridge. The keys are never
   shown. `arr-setup.sh --remove` takes them out again.
2. Ask Claude to check Sonarr and Radarr (`arr_status`).

To do it by hand instead, fill in the Sonarr and Radarr lines from
`.env.example` in `.env` (use the server's LAN IP, not `localhost`), then
run `update.sh`. The keys stay in `.env`; no tool returns them.

## 5. Add it to Claude as a custom connector

In Claude's connector settings, add a custom connector with your public URL,
e.g. `https://ha-bridge.yourdomain.com/mcp`.

Claude supports fixed request-header auth for custom connectors
(`static_headers`) as a beta feature — as the admin of your own account you
should be able to set header `Authorization` to `Bearer <your BRIDGE_TOKEN>`
when adding the connector. If that option isn't available yet on your
account, let me know in a chat with this project open and we can add a
minimal OAuth shim instead (more code, but works everywhere).

## 6. Try it

Once connected, in a Claude chat with this connector enabled:

> Turn the hallway light on at 7am and off at 11pm every day.

> Create a scene called "movie night" that dims the living room lights to
> 20% and turns off the hallway light.

> What's the current state of the bedroom light?

> Is my Unraid server healthy?

> Why did the Plex container stop?

## Notes / limitations

- `set_automation`/`set_scene` fully replace an automation or scene by id —
  there's no partial-patch tool, so Claude reads the current config first
  when editing something that already exists.
- Finding an existing automation/scene's `id`: it's the last segment of the
  URL when editing it in the HA UI (`/config/automation/edit/<id>`).
  Anything created via `schedule_entity` uses ids like
  `bridge_<entity_slug>_on`.
- This bridge doesn't do OAuth; treat `BRIDGE_TOKEN` and `HA_TOKEN` like
  passwords. Rotate them (regenerate + update `.env` + restart) if you ever
  suspect either leaked. The same goes for `UNRAID_API_KEY`: revoke it under
  Settings → Management Access → API Keys and create a new one.
- `list_devices` / `list_registry_entities` / `remove_device` use Home
  Assistant's WebSocket API (`/api/websocket`), opening a short-lived
  connection per call rather than holding one open. `remove_device` detaches
  a device from every config entry it belongs to — the same effect as the
  HA UI's "Delete" button — but a device still actively provided by a live
  integration connection may be recreated automatically; it's intended for
  dead/leftover devices.
