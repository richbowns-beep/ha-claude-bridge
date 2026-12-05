#!/usr/bin/env bash
# One-time setup on Unraid: check GitHub every 10 minutes and update the
# bridge (via auto-update.sh -> update.sh) whenever main has new code.
#
#   bash /mnt/user/appdata/ha-claude-bridge/install-auto-update.sh
#
# Unraid rebuilds root's crontab from /boot/config/plugins/dynamix/*.cron at
# boot, so the schedule lives there and survives reboots. Re-running this is
# safe; to turn auto-update off, delete that .cron file and run update_cron.

set -euo pipefail

DIR="$(dirname "$(readlink -f "$0")")"
CRON_FILE=/boot/config/plugins/dynamix/ha-claude-bridge.cron
LOG=/var/log/ha-claude-bridge-update.log

[ -d /boot/config/plugins/dynamix ] || { echo "ERROR: $(dirname "$CRON_FILE") not found - is this Unraid?" >&2; exit 1; }
command -v update_cron >/dev/null || { echo "ERROR: update_cron not found - is this Unraid?" >&2; exit 1; }

cat > "$CRON_FILE" <<EOF
# ha-claude-bridge: pull and deploy new bridge code from GitHub
*/10 * * * * bash $DIR/auto-update.sh >> $LOG 2>&1
EOF
update_cron

if crontab -l | grep -qF "$DIR/auto-update.sh"; then
    echo "Auto-update is on: GitHub is checked every 10 minutes."
    echo "Log of updates: $LOG"
else
    echo "ERROR: the schedule didn't show up in crontab -l." >&2
    exit 1
fi
