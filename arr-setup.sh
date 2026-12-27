#!/usr/bin/env bash
# Let the bridge talk to Sonarr and Radarr: find their addresses and API keys
# on this server, save them in the bridge's .env, then restart the bridge.
#
# Run it on the Unraid server:
#   bash /mnt/user/appdata/ha-claude-bridge/arr-setup.sh
#
# The keys are read from each app's own config.xml, are never printed, and
# stay on this server. If one can't be found, it asks for it instead.
# To remove them again: arr-setup.sh --remove

set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
[ -f .env ] || { echo "No .env file in $PWD: is the bridge installed here?" >&2; exit 1; }

# The server's own address, as the bridge already uses it for Home Assistant.
host=$(sed -nE "s#^[[:space:]]*HA_URL=[\"' ]*https?://([^/:\"' ]+).*#\1#p" .env | tail -n1)

xml() { sed -nE "s#.*<$2>([^<]*)</$2>.*#\1#p" "$1" 2>/dev/null | head -n1; }

lines=()
setup() {  # setup Sonarr 8989
    local app=$1 port=$2 up=${1^^} name dir config="" key="" base="" mapped url answer
    printf '\n%s\n' "$app"
    name=$(docker ps -a --format '{{.Names}}' | grep -i "$app" | head -n1 || true)
    if [ -n "$name" ]; then
        dir=$(docker inspect "$name" --format '{{range .Mounts}}{{if eq .Destination "/config"}}{{.Source}}{{end}}{{end}}' || true)
        if [ -n "$dir" ] && [ -f "$dir/config.xml" ]; then
            config="$dir/config.xml"
            key=$(xml "$config" ApiKey)
            base=$(xml "$config" UrlBase)
            port=$(xml "$config" Port); port=${port:-$2}
        fi
        mapped=$(docker port "$name" "$port/tcp" 2>/dev/null | head -n1 | sed 's/.*://' || true)
        port=${mapped:-$port}
    fi
    base=${base#/}
    url="http://${host:-localhost}:$port${base:+/$base}"

    read -r -p "  Address [$url] (Enter to accept, or type 'skip'): " answer
    [ "$answer" != "skip" ] || { echo "  Skipped."; return 0; }
    url=${answer:-$url}
    if [ -n "$key" ]; then
        echo "  API key found on this server."
    else
        read -r -s -p "  API key (Settings > General > Security in $app; hidden): " key; echo
        [ -n "$key" ] || { echo "  No key entered, so $app is skipped."; return 0; }
    fi

    # The key goes to curl on stdin so it doesn't show in the process list.
    if printf 'header = "X-Api-Key: %s"\n' "$key" \
        | curl -fsS -m 10 -K - -o /dev/null "${url%/}/api/v3/system/status"; then
        echo "  Connected."
    else
        echo "  Couldn't connect to $app at $url, so it is skipped. Check the address and run this again."
        return 0
    fi
    lines+=("${up}_URL=$url" "${up}_API_KEY=$key")
}

if [ "${1:-}" != "--remove" ]; then
    setup Sonarr 8989
    setup Radarr 7878
    [ "${#lines[@]}" -gt 0 ] || { printf '\nNothing to save, so nothing was changed.\n'; exit 1; }
fi

# Don't overlap with the automatic update, which also restarts the bridge.
exec 9>/tmp/ha-claude-bridge-update.lock
printf '\nWaiting for any automatic update to finish...\n'
flock 9

# Replace only the settings we have new values for (all of them on --remove).
drop='(SONARR|RADARR)_(URL|API_KEY)'
if [ "${#lines[@]}" -gt 0 ]; then
    drop=$(printf '%s\n' "${lines[@]}" | cut -d= -f1 | paste -sd'|' -)
fi
umask 077
tmp=$(mktemp .env.XXXXXX)
trap 'rm -f "$tmp"' EXIT
{ grep -vE "^[[:space:]]*($drop)=" .env || true; } > "$tmp"
[ -z "$(tail -c1 "$tmp")" ] || echo >> "$tmp"
[ "${#lines[@]}" -eq 0 ] || printf '%s\n' "${lines[@]}" >> "$tmp"
cat "$tmp" > .env   # keeps the file's owner and permissions

if [ "${#lines[@]}" -gt 0 ]; then echo "Saved."; else echo "Removed."; fi
bash ./update.sh
