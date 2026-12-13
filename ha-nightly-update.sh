#!/usr/bin/env bash
# Keep Home Assistant up to date on its own: once a night, if a newer Home
# Assistant image is out, take a backup and then update the container.
#
# auto-update.sh runs this every 10 minutes. It does nothing until the first
# run after 04:00 each day (once a day), and prints nothing when there's
# nothing to do. The update itself is the same one Claude can request:
# ha-update-request.sh runs Unraid's own container updater, and the result
# shows up in the bridge's get_home_assistant_update_status.
#
# Safety:
#   - Skips brand-new monthly releases (x.y.0) and waits for the first fix
#     (x.y.1). Set HA_NIGHTLY_ALLOW_DOT_ZERO=1 in .env to take them anyway.
#   - Takes a Home Assistant backup first and doesn't update if it fails.
#   - Leaves a notification in Home Assistant saying what happened.
#
# See what it would do now, without changing anything (ignores the clock):
#   bash /mnt/user/appdata/ha-claude-bridge/ha-nightly-update.sh --check
#
# Turn it off: put HA_NIGHTLY_UPDATE=0 in .env (no restart needed).

set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")"
# shellcheck source=ha-update-request.sh
source ./ha-update-request.sh   # find_ha_container, image_version, BRIDGE, REQUEST

HOUR=04
STAMP=/tmp/ha-nightly-update.last
CHECK=""
[ "${1:-}" = "--check" ] && CHECK=yes

nlog() { echo "$(date '+%F %T') [ha-nightly] $*"; }

# Read one setting from .env without sourcing it (it holds secrets and
# isn't meant to be shell code). Strips stray quotes and spaces.
env_value() {
    [ -f .env ] || return 0
    sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" .env | tail -n1 \
        | sed -e 's/[[:space:]]*$//' -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/"
}

if [ "$(env_value HA_NIGHTLY_UPDATE)" = "0" ]; then
    [ -n "$CHECK" ] && echo "Nightly Home Assistant updates are turned off (HA_NIGHTLY_UPDATE=0 in .env)."
    exit 0
fi

if [ -z "$CHECK" ]; then
    [ "$(date +%H)" = "$HOUR" ] || exit 0
    [ "$(cat "$STAMP" 2>/dev/null)" = "$(date +%F)" ] && exit 0
    date +%F > "$STAMP"   # once a day, even if something below fails
fi

HA_URL=$(env_value HA_URL); HA_URL=${HA_URL%/}
HA_TOKEN=$(env_value HA_TOKEN)

# Call Home Assistant's REST API. The token goes in through a curl config
# on a file descriptor, so it never appears in the process list or the log.
ha_api() {  # method path [json-body]
    curl -fsS --max-time "${HA_API_TIMEOUT:-30}" -X "$1" \
        -K <(printf 'header = "Authorization: Bearer %s"\n' "$HA_TOKEN") \
        -H 'Content-Type: application/json' \
        ${3:+--data "$3"} "$HA_URL$2"
}

json_get() {  # key  (reads JSON on stdin, prints a top-level or "attributes" value)
    php -r '$d = json_decode(stream_get_contents(STDIN), true); $k = $argv[1];
        $v = $d[$k] ?? ($d["attributes"][$k] ?? ""); echo is_scalar($v) ? $v : json_encode($v);' "$1"
}

notify() {  # message
    local body
    body=$(php -r 'echo json_encode(["title" => "Home Assistant update", "message" => $argv[1],
        "notification_id" => "ha_nightly_update"]);' "$1")
    ha_api POST /api/services/persistent_notification/create "$body" >/dev/null 2>&1 \
        || nlog "Couldn't leave a notification in Home Assistant."
}

if ! ha=$(find_ha_container 2>&1); then
    nlog "$ha"; exit 1
fi
image=$(docker inspect -f '{{.Config.Image}}' "$ha")
running_id=$(docker inspect -f '{{.Image}}' "$ha")
current=$(image_version "$ha")

# Pulling only downloads; the running container is untouched until the
# Unraid updater recreates it (which then finds the image already here).
if ! docker pull -q "$image" >/dev/null 2>&1; then
    nlog "Couldn't download $image to check for a new version."; exit 1
fi
latest_id=$(docker image inspect -f '{{.Id}}' "$image")
latest=$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.version"}}' "$image" 2>/dev/null || true)

if [ "$latest_id" = "$running_id" ]; then
    [ -n "$CHECK" ] && echo "Home Assistant $current ($ha) is up to date."
    exit 0
fi

if [[ "$latest" =~ ^[0-9]+\.[0-9]+\.0$ ]] && [ "$(env_value HA_NIGHTLY_ALLOW_DOT_ZERO)" != "1" ]; then
    msg="Home Assistant $latest is out; waiting for its first fix release before updating from $current."
    if [ -n "$CHECK" ]; then echo "$msg"; else nlog "$msg"; fi
    exit 0
fi

if [ -n "$CHECK" ]; then
    echo "Would update $ha from $current to ${latest:-a newer image}, after taking a backup."
    [ -n "$HA_URL" ] && [ -n "$HA_TOKEN" ] || echo "WARNING: HA_URL/HA_TOKEN missing from .env; the backup would fail and the update be skipped."
    exit 0
fi

nlog "Home Assistant ${latest:-update} is available (running $current). Taking a backup first."

if [ -z "$HA_URL" ] || [ -z "$HA_TOKEN" ]; then
    nlog "HA_URL or HA_TOKEN missing from .env, so no backup could be taken. Not updating."; exit 1
fi

# Start an automatic backup (stored wherever the backup settings say), then
# wait for the backup manager to go idle and check it actually succeeded.
started=$(date -u +%s)
if ! HA_API_TIMEOUT=1800 ha_api POST /api/services/backup/create_automatic '{}' >/dev/null 2>&1; then
    nlog "Home Assistant didn't accept the backup request at $HA_URL. Not updating."
    notify "Home Assistant $latest is available, but the backup before updating failed, so it wasn't installed."
    exit 1
fi
sleep 15   # let the backup get going before watching for it to finish
for _ in $(seq 1 180); do   # up to 30 minutes
    state=$(ha_api GET /api/states/sensor.backup_backup_manager_state 2>/dev/null | json_get state || true)
    [ "$state" = "idle" ] && break
    sleep 10
done
last_ok=$(ha_api GET /api/states/sensor.backup_last_successful_automatic_backup 2>/dev/null | json_get state || true)
last_ok_s=$(date -u -d "$last_ok" +%s 2>/dev/null || echo 0)
if [ "$state" != "idle" ] || [ "$last_ok_s" -lt "$((started - 60))" ]; then
    nlog "The backup didn't finish successfully (manager: ${state:-unknown}, last good backup: ${last_ok:-unknown}). Not updating."
    notify "Home Assistant $latest is available, but the backup before updating didn't succeed, so it wasn't installed."
    exit 1
fi
nlog "Backup done ($last_ok). Updating."

# Hand over to the same path as an update requested through the bridge.
printf '{"requested_at":"%s","version_before":"%s","source":"nightly"}\n' "$(date -u +%FT%TZ)" "$current" \
    | docker exec -i "$BRIDGE" sh -c "mkdir -p '$(dirname "$REQUEST")' && cat > '$REQUEST'"
if ! HA_UPDATE_SOURCE="by the nightly update" bash ./ha-update-request.sh; then
    notify "The nightly update to Home Assistant $latest failed. Check the Docker tab on Unraid."
    exit 1
fi

# Wait for Home Assistant to answer again, then say what happened.
for _ in $(seq 1 60); do   # up to 10 minutes
    now=$(ha_api GET /api/config 2>/dev/null | json_get version || true)
    [ -n "$now" ] && break
    sleep 10
done
if [ -z "$now" ]; then
    nlog "Home Assistant hasn't come back after 10 minutes. Check the Docker tab."; exit 1
fi
nlog "Home Assistant is back, running $now."
notify "Updated overnight from $current to $now. A backup was taken first."
