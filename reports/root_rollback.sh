#!/bin/bash
set -Eeuo pipefail
ROOT=/home/hermes/share/youtube-hybrid-staging/20261128-133500
BK="$ROOT/production-backup-20261128-144000"

systemctl disable --now radio-stream-feeder.service >/dev/null 2>&1 || true
install -o root -g root -m 0755 "$BK/radio-dispatch.py" /usr/local/sbin/radio-dispatch.py
install -o root -g liquidsoap -m 0750 "$BK/radio-queue-pump.py" /usr/local/sbin/radio-queue-pump.py
install -o root -g root -m 0644 "$BK/radio.liq" /etc/liquidsoap/radio.liq
install -o hermes -g hermes -m 0664 "$BK/homepage.py" /home/hermes/homepage.py
install -o root -g avoska -m 0640 "$BK/talk_watcher.js" /var/lib/avoska/talk_watcher.js
rm -f /etc/systemd/system/radio-stream-feeder.service /usr/local/sbin/radio-stream-feeder.py
systemctl daemon-reload
systemctl restart homepage.service avoska.service liquidsoap.service >/dev/null 2>&1 || true
echo ROLLBACK_DONE
