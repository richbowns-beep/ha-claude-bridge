#!/usr/bin/env bash
# Run update.sh when GitHub's main branch has moved on. Meant to run from
# cron every few minutes (install-auto-update.sh sets that up); it does
# nothing and prints nothing when there's no new code.
#
# Every change merged into main goes live on its own, so only merge code
# you'd be happy to have controlling the house.

set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")"

# Never run two updates at once (e.g. if a slow build overlaps the next run).
exec 9>/tmp/ha-claude-bridge-update.lock
flock -n 9 || exit 0

# Carry out any Home Assistant update requested through the bridge. Its
# failures are logged but mustn't stop the bridge's own update below.
bash ./ha-update-request.sh || true
# Once a night (first run after 04:00): update Home Assistant if a new
# version is out, after taking a backup. Same rule about failures.
bash ./ha-nightly-update.sh || true

git() { command git -c safe.directory="$PWD" "$@"; }

branch=$(git rev-parse --abbrev-ref HEAD)
git fetch -q origin "$branch"
local_rev=$(git rev-parse HEAD)
remote_rev=$(git rev-parse "origin/$branch")
[ "$local_rev" = "$remote_rev" ] && exit 0

if ! git merge-base --is-ancestor "$local_rev" "$remote_rev"; then
    echo "$(date '+%F %T') Not updating: local $branch has changes GitHub doesn't ($local_rev vs $remote_rev). Sort this out by hand."
    exit 1
fi

echo "$(date '+%F %T') Updating ${local_rev:0:7} -> ${remote_rev:0:7}: $(git log -1 --format=%s "$remote_rev")"
bash ./update.sh
echo "$(date '+%F %T') Update finished."
