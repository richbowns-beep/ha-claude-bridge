#!/usr/bin/env bash
# Save your Bright app (Glow) login in the bridge's .env, so it can bring late
# smart meter readings into Home Assistant, then restart the bridge.
#
# Run it on the Unraid server:
#   bash /mnt/user/appdata/ha-claude-bridge/glow-setup.sh
#
# The password isn't shown as you type and never leaves this server except to
# sign in to Glow. To remove it again: glow-setup.sh --remove

set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
[ -f .env ] || { echo "No .env file in $PWD: is the bridge installed here?" >&2; exit 1; }

email="" password=""
if [ "${1:-}" != "--remove" ]; then
    read -r -p "Bright app email: " email
    read -r -s -p "Bright app password (hidden): " password
    echo
    [ -n "$email" ] && [ -n "$password" ] || { echo "Nothing entered, so nothing was changed." >&2; exit 1; }
fi

# Don't overlap with the automatic update, which also restarts the bridge.
exec 9>/tmp/ha-claude-bridge-update.lock
echo "Waiting for any automatic update to finish..."
flock 9

umask 077
tmp=$(mktemp .env.XXXXXX)
trap 'rm -f "$tmp"' EXIT
{ grep -vE '^[[:space:]]*GLOW_(USERNAME|PASSWORD)=' .env || true; } > "$tmp"
[ -z "$(tail -c1 "$tmp")" ] || echo >> "$tmp"
if [ -n "$email" ]; then
    printf 'GLOW_USERNAME=%s\nGLOW_PASSWORD=%s\n' "$email" "$password" >> "$tmp"
fi
cat "$tmp" > .env   # keeps the file's owner and permissions

if [ -n "$email" ]; then echo "Login saved."; else echo "Login removed."; fi
bash ./update.sh
