#!/usr/bin/env bash
# Install the phone alerts (scripts/candle_alert.py) on one server. NOT TO BE RUN without Micah's typed go.
#   bash deploy/install_candle_alert.sh topic          once, on the PC: create the private topic file (never in git or chat)
#   bash deploy/install_candle_alert.sh <ln1|ln2>      install, send a test message, start the timer
#   bash deploy/install_candle_alert.sh remove <ln1|ln2>
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"; F="${ALERT_TOPIC_FILE:-$HOME/candle_alert_topic.txt}"; R=/opt/botsgeneral
if [ "${1:-}" = topic ]; then
  [ -s "$F" ] || echo "bots-$(head -c 12 /dev/urandom | od -An -tx1 | tr -d ' \n')" > "$F"
  echo "Topic written in $F (open the file to read it)"; exit 0
fi
if [ "${1:-}" = remove ]; then
  ssh "${2:?ln1|ln2}" "systemctl disable --now botsgeneral-candle-alert.timer; rm -f /etc/systemd/system/botsgeneral-candle-alert.{service,timer} /etc/botsgeneral/alert.env; systemctl daemon-reload"; exit 0
fi
HOST="${1:?ln1|ln2|topic|remove}"; [ -s "$F" ] || { echo "run 'topic' first"; exit 2; }
git -C "$ROOT" show HEAD:scripts/candle_alert.py | ssh "$HOST" "cat > $R/scripts/candle_alert.py"
for u in service timer; do git -C "$ROOT" show "HEAD:deploy/botsgeneral-candle-alert.$u" | ssh "$HOST" "cat > /etc/systemd/system/botsgeneral-candle-alert.$u"; done
printf 'NTFY_URL=https://ntfy.sh/%s\nALERT_HOST=%s\n' "$(tr -d '\r\n' < "$F")" "$HOST" | ssh "$HOST" "umask 077; cat > /etc/botsgeneral/alert.env"
ssh "$HOST" "cd $R && set -a && . /etc/botsgeneral/alert.env && $R/venv/bin/python scripts/candle_alert.py --test && $R/venv/bin/python scripts/candle_alert.py --dry-run && systemctl daemon-reload && systemctl enable --now botsgeneral-candle-alert.timer && systemctl is-active botsgeneral-candle-alert.timer"
