#!/usr/bin/env bash
# Update the bridge on Unraid in one go: pull the latest code, rebuild the
# image, replace the running container, and recreate the cloudflared tunnel
# container (which is tied to the old bridge container and stops working
# once that is removed).
#
# Run it from anywhere:
#   bash /mnt/user/appdata/ha-claude-bridge/update.sh
#
# The tunnel token is copied from the existing cloudflared container's own
# start command and passed straight to the new one; it is never printed.

set -euo pipefail

BRIDGE=ha-claude-bridge
TUNNEL=cloudflared
IMAGE=ha-claude-bridge:latest

cd "$(dirname "$(readlink -f "$0")")"

# Does a container's log contain this text? Reads the whole log: with
# "pipefail", `docker logs | grep -q` can report failure on a match, because
# grep stops reading early and docker logs dies of a broken pipe.
log_has() { docker logs "$1" 2>&1 | grep "$2" >/dev/null; }

step() { printf '\n==> %s\n' "$*"; }
fail() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

[ -f .env ] || fail "No .env file in $PWD — the bridge needs it to start."

step "Pulling the latest code"
# Unraid's appdata folders are owned by 'nobody', which makes git refuse to
# work there as root ("dubious ownership"); allow this folder for this run only.
git -c safe.directory="$PWD" pull --ff-only

step "Building the new image (the current bridge keeps running meanwhile)"
docker build -t "$IMAGE" .

# Copy the tunnel container's settings before anything is removed.
tunnel_image=""
tunnel_args=()
if docker inspect "$TUNNEL" >/dev/null 2>&1; then
    tunnel_image=$(docker inspect "$TUNNEL" --format '{{.Config.Image}}')
    mapfile -t tunnel_args < <(docker inspect "$TUNNEL" --format '{{range .Config.Cmd}}{{println .}}{{end}}' | sed '/^$/d')
    [ "${#tunnel_args[@]}" -gt 0 ] || fail "Couldn't read the $TUNNEL container's settings; nothing has been changed."
else
    printf '\nNote: no container named "%s" found, so the tunnel step will be skipped.\n' "$TUNNEL"
fi

step "Replacing the bridge container"
docker rm -f "$BRIDGE" >/dev/null 2>&1 || true
docker run -d --name "$BRIDGE" --restart unless-stopped \
    --env-file .env -p 8000:8000 "$IMAGE" >/dev/null

printf 'Waiting for the bridge to start'
for _ in $(seq 1 180); do
    if log_has "$BRIDGE" "Application startup complete"; then
        printf ' ok\n'; break
    fi
    if [ "$(docker inspect "$BRIDGE" --format '{{.State.Running}}')" != "true" ]; then
        printf '\n'; docker logs --tail 30 "$BRIDGE"
        fail "The bridge stopped while starting (log above)."
    fi
    printf '.'; sleep 1
done
log_has "$BRIDGE" "Application startup complete" \
    || { printf '\n'; docker logs --tail 30 "$BRIDGE"; fail "The bridge didn't finish starting within 3 minutes (log above)."; }

if [ -n "$tunnel_image" ]; then
    step "Recreating the tunnel container on the new bridge"
    docker rm -f "$TUNNEL" >/dev/null
    docker run -d --name "$TUNNEL" --restart unless-stopped \
        --network "container:$BRIDGE" "$tunnel_image" "${tunnel_args[@]}" >/dev/null \
        || fail "Couldn't start the new $TUNNEL container. See README step 4 to recreate it by hand."

    printf 'Waiting for the tunnel to connect'
    connected=""
    for _ in $(seq 1 45); do
        if log_has "$TUNNEL" "Registered tunnel connection"; then
            connected=yes; printf ' ok\n'; break
        fi
        printf '.'; sleep 1
    done
    if [ -z "$connected" ]; then
        printf '\n'; docker logs --tail 20 "$TUNNEL"
        fail "The tunnel hasn't connected after 45s (log above)."
    fi
fi

step "Done — the bridge is updated and reachable."
echo "Start a new Claude chat to pick up any new tools."
