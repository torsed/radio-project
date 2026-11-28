#!/bin/bash
set -euo pipefail
ROOT=/home/hermes/share/youtube-hybrid-staging/20261128-133500
BK="$ROOT/production-backup-before-stream-start-fix-20261128-160500"
mkdir -p "$BK"
for f in /usr/local/sbin/radio-stream-feeder.py /usr/local/sbin/radio-queue-pump.py /etc/systemd/system/radio-stream-feeder.service; do
  cp -p "$f" "$BK/$(basename "$f")"
done
cd "$BK"
sha256sum radio-stream-feeder.py radio-queue-pump.py radio-stream-feeder.service > SHA256SUMS
chown -R hermes:hermes "$BK"
echo "BACKUP=$BK"
cat SHA256SUMS
