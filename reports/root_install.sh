#!/bin/bash
set -Eeuo pipefail
ROOT=/home/hermes/share/youtube-hybrid-staging/20261128-133500
BK="$ROOT/production-backup-20261128-144000"
ROLLBACK="$ROOT/root_rollback.sh"

trap 'echo INSTALL_FAILED; bash "$ROLLBACK"' ERR

if ! diff -u "$ROOT/backup/SHA256SUMS" "$BK/SHA256SUMS"; then
  echo "PRODUCTION_DRIFT: backup differs from prepared baseline"
  exit 1
fi

install -o root -g root -m 0755 "$ROOT/staging/radio-dispatch.py" /usr/local/sbin/radio-dispatch.py
install -o root -g liquidsoap -m 0750 "$ROOT/staging/radio-queue-pump.py" /usr/local/sbin/radio-queue-pump.py
install -o root -g root -m 0755 "$ROOT/staging/radio-stream-feeder.py" /usr/local/sbin/radio-stream-feeder.py
install -o root -g root -m 0644 "$ROOT/staging/radio-stream-feeder.service" /etc/systemd/system/radio-stream-feeder.service
install -o root -g root -m 0644 "$ROOT/staging/radio.liq" /etc/liquidsoap/radio.liq
install -o hermes -g hermes -m 0664 "$ROOT/staging/homepage.py" /home/hermes/homepage.py
install -o root -g avoska -m 0640 "$ROOT/staging/talk_watcher.js" /var/lib/avoska/talk_watcher.js

liquidsoap --check /etc/liquidsoap/radio.liq
systemd-analyze verify /etc/systemd/system/radio-stream-feeder.service
systemctl daemon-reload
systemctl enable --now radio-stream-feeder.service
systemctl restart homepage.service avoska.service liquidsoap.service

echo INSTALL_DONE
