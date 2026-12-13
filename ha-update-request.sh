#!/usr/bin/env bash
# Carry out a Home Assistant update that Claude requested through the
# bridge's request_home_assistant_update tool. auto-update.sh runs this every
# 10 minutes; it does nothing and prints nothing when there's no request.
#
# The bridge has no Docker access: it only leaves a request file inside its
# own container. This script reads that file with `docker exec`, runs
# Unraid's own container updater (what the Docker tab's "Update" button
# runs: pull the newest image, then recreate the container from its saved
# template) and writes the result back for the bridge to report.
#
# Check what it would do, without changing anything:
#   bash /mnt/user/appdata/ha-claude-bridge/ha-update-request.sh --check
#
# The Home Assistant container is found automatically (the Unraid-managed
# container whose image name contains "home-assistant" or "homeassistant");
# set HA_CONTAINER to override.

set -euo pipefail

BRIDGE=ha-claude-bridge
STATE_DIR=/srv/state
REQUEST="$STATE_DIR/ha-update-request.json"
STATUS="$STATE_DIR/ha-update-status.json"
UPDATER=${UNRAID_UPDATER:-/usr/local/emhttp/plugins/dynamix.docker.manager/scripts/update_container}

log() { echo "$(date '+%F %T') [ha-update] $*"; }

find_ha_container() {
    if [ -n "${HA_CONTAINER:-}" ]; then
        echo "$HA_CONTAINER"; return
    fi
    local matches
    matches=$(docker ps -a --filter label=net.unraid.docker.managed=dockerman \
        --format '{{.Names}}\t{{.Image}}' | awk -F'\t' 'tolower($2) ~ /home-?assistant/ {print $1}')
    if [ "$(printf '%s\n' "$matches" | sed '/^$/d' | wc -l)" -ne 1 ]; then
        echo "Expected exactly one Unraid-managed Home Assistant container, found: ${matches:-none}. Set HA_CONTAINER." >&2
        return 1
    fi
    echo "$matches"
}

image_version() {
    docker inspect -f '{{index .Config.Labels "org.opencontainers.image.version"}}' "$1" 2>/dev/null || true
}

# Write the status file inside the bridge container. Values are our own
# (container names, versions, fixed messages), so plain printf is safe.
write_status() {  # state message [version_before version_after]
    local now; now=$(date -u +%FT%TZ)
    printf '{"state":"%s","message":"%s","container":"%s","version_before":"%s","version_after":"%s","updated_at":"%s"}\n' \
        "$1" "$2" "${ha:-}" "${3:-}" "${4:-}" "$now" \
        | docker exec -i "$BRIDGE" sh -c "mkdir -p '$STATE_DIR' && cat > '$STATUS.tmp' && mv '$STATUS.tmp' '$STATUS'"
}

# ha-nightly-update.sh sources this file for the helpers above; stop here
# when sourced.
if [ "${BASH_SOURCE[0]}" != "$0" ]; then
    return 0
fi

if [ "${1:-}" = "--check" ]; then
    echo "Bridge container: $(docker inspect -f '{{.State.Status}}' "$BRIDGE" 2>/dev/null || echo 'NOT FOUND')"
    if ha=$(find_ha_container); then
        echo "Home Assistant container: $ha ($(docker inspect -f '{{.Config.Image}}' "$ha"), version $(image_version "$ha"))"
    fi
    [ -x "$UPDATER" ] && echo "Unraid updater: found" || echo "Unraid updater: NOT FOUND at $UPDATER"
    if docker exec "$BRIDGE" test -f "$REQUEST" 2>/dev/null; then
        echo "Pending request: yes"
    else
        echo "Pending request: none"
    fi
    exit 0
fi

docker exec "$BRIDGE" test -f "$REQUEST" 2>/dev/null || exit 0

# Take the request first, so a failure below can't make it repeat every run.
docker exec "$BRIDGE" rm -f "$REQUEST"
log "Update requested (${HA_UPDATE_SOURCE:-through the bridge})."

if ! ha=$(find_ha_container 2>&1); then
    log "$ha"; ha=""
    write_status failed "Couldn't identify the Home Assistant container; see the update log on Unraid."
    exit 1
fi
if [ ! -x "$UPDATER" ]; then
    log "Unraid's updater isn't at $UPDATER."
    write_status failed "This Unraid version doesn't have the container updater this script uses."
    exit 1
fi

before=$(image_version "$ha")
write_status in_progress "Downloading the new image and recreating the container." "$before"
log "Updating $ha (currently ${before:-unknown version})."

name_arg=$(php -r 'echo rawurlencode($argv[1]);' "$ha")
if ! "$UPDATER" "$name_arg" >/dev/null 2>&1; then
    after=$(image_version "$ha")
    log "Unraid's updater reported a failure."
    write_status failed "Unraid's updater reported a failure; check the Docker tab." "$before" "$after"
    exit 1
fi

# Give the recreated container a moment, then make sure it's running.
for _ in $(seq 1 30); do
    [ "$(docker inspect -f '{{.State.Running}}' "$ha" 2>/dev/null)" = "true" ] && break
    sleep 2
done
after=$(image_version "$ha")
if [ "$(docker inspect -f '{{.State.Running}}' "$ha" 2>/dev/null)" != "true" ]; then
    log "$ha isn't running after the update."
    write_status failed "The container was updated but isn't running; check the Docker tab." "$before" "$after"
    exit 1
fi

if [ "$before" = "$after" ]; then
    msg="Already on the newest image; the container was recreated anyway."
else
    msg="Updated; Home Assistant is starting up."
fi
log "$msg (${before:-?} -> ${after:-?})"
write_status done "$msg" "$before" "$after"
