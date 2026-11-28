#!/bin/bash
set -euo pipefail
ROOT=/home/hermes/share/youtube-hybrid-staging/20261128-133500
BK="$ROOT/production-backup-20261128-144000"
mkdir -p "$BK"
cp -p /usr/local/sbin/radio-dispatch.py "$BK/radio-dispatch.py"
cp -p /usr/local/sbin/radio-queue-pump.py "$BK/radio-queue-pump.py"
cp -p /etc/liquidsoap/radio.liq "$BK/radio.liq"
cp -p /home/hermes/homepage.py "$BK/homepage.py"
cp -p /var/lib/avoska/talk_watcher.js "$BK/talk_watcher.js"
cd "$BK"
sha256sum homepage.py radio-dispatch.py radio-queue-pump.py radio.liq talk_watcher.js > SHA256SUMS
chown -R hermes:hermes "$BK"
echo "BACKUP=$BK"
cat SHA256SUMS
