#!/usr/bin/env bash
# Install the collector's whole-lookback backfill, the hole flag and candle_check.py (LLM2 OPEN-083) on ONE server.
# NOT TO BE RUN with "apply" without Micah's typed go. Restarts only the candle collector; no bot, no order.
#   bash deploy/deploy_candle_window.sh check    <ln1|ln2>            read only
#   bash deploy/deploy_candle_window.sh apply    <ln1|ln2>            backup, copy, restart the collector, candle_check
#   bash deploy/deploy_candle_window.sh rollback <ln1|ln2> <stamp>
set -euo pipefail
MODE="${1:?check|apply|rollback}"; HOST="${2:?ln1|ln2}"
case "$HOST" in ln1) IP=94.156.189.76 ;; ln2) IP=212.73.150.178 ;; *) echo "unknown host"; exit 2 ;; esac
ROOT="$(cd "$(dirname "$0")/.." && pwd)"; BASE="${BASE_REF:-9889292}"; R=/opt/botsgeneral   # BASE = main before OPEN-083: what the servers hold
SSH="ssh -o BatchMode=yes -o ConnectTimeout=20 $HOST"
UNIT="botsgeneral-collector@$IP"
CHANGED="botsgeneral/collect.py botsgeneral/db.py packages/live_candles/src/live_candles/reader.py"
# the dashboard file only where the dashboard is served (ln1 hub); ln2 holds an older unused copy, left alone
[ "$HOST" = ln1 ] && CHANGED="$CHANGED botsgeneral/hmi/static/app.js"
sum_lf() { tr -d '\r' | md5sum | awk '{print $1}'; }

preflight() {   # the server must hold the old or the new version of each file, line ends aside
  local f have
  for f in $CHANGED; do
    have="$($SSH "cat $R/$f" | sum_lf)"
    if [ "$have" != "$(git -C "$ROOT" show "$BASE:$f" | sum_lf)" ] && [ "$have" != "$(git -C "$ROOT" show "HEAD:$f" | sum_lf)" ]; then
      echo "REFUSED: $R/$f on $HOST is neither $BASE nor HEAD ($have)"; exit 2
    fi
  done
  local used
  used="$($SSH "cd $R && env \$(systemctl show -p Environment --value $UNIT) PYTHONDONTWRITEBYTECODE=1 $R/venv/bin/python -c 'import os, live_candles.reader as r; print(os.path.realpath(r.__file__))'")"
  case "$used" in $R/packages/*) ;; *) echo "REFUSED: the collector's venv loads live_candles from $used, not from $R/packages"; exit 2 ;; esac
  echo "$HOST $UNIT $($SSH "systemctl is-active $UNIT")"
}

case "$MODE" in
check) preflight; echo "check only: nothing changed" ;;
apply)
  m=$((10#$(date -u +%M))); [ $((m % 15)) -ge 2 ] && [ $((m % 15)) -le 9 ] || { echo "REFUSED: minute $m too close to a candle close"; exit 4; }
  preflight
  STAMP="$(date -u +%Y%m%dT%H%M%SZ)"; B="$R/backups/candle-window-$STAMP"
  $SSH "set -e; mkdir -p $B; cd $R; for f in $CHANGED; do mkdir -p $B/\$(dirname \$f); cp -p \$f $B/\$f; done"
  echo "BACKUP stamp=$STAMP rollback: bash deploy/deploy_candle_window.sh rollback $HOST $STAMP"
  git -C "$ROOT" archive HEAD $CHANGED scripts/candle_check.py | $SSH "tar -x -C $R"
  if ! $SSH "cd $R && env \$(systemctl show -p Environment --value $UNIT) PYTHONDONTWRITEBYTECODE=1 $R/venv/bin/python -c 'import botsgeneral.collect'"; then
    $SSH "set -e; cd $R; for f in $CHANGED; do cp -p $B/\$f \$f; done"; echo "REFUSED: new code does not import; old files put back, nothing restarted"; exit 5
  fi
  $SSH "systemctl restart $UNIT; sleep 90; systemctl is-active $UNIT; journalctl -u $UNIT --since '-90 s' --no-pager | grep -E 'History completed|CANDLE_HOLE|Traceback|Error' | tail -20 || true"
  $SSH "cd $R && env \$(systemctl show -p Environment --value $UNIT) $R/venv/bin/python scripts/candle_check.py" ;;
rollback)
  STAMP="${3:?stamp}"; B="$R/backups/candle-window-$STAMP"
  $SSH "set -e; cd $R; for f in $CHANGED; do cp -p $B/\$f \$f; done; systemctl restart $UNIT; sleep 10; systemctl is-active $UNIT" ;;
*) echo "usage: check|apply|rollback <host> [stamp]"; exit 2 ;;
esac
