#!/bin/bash
set -euo pipefail
ROOT=/home/hermes/share/youtube-hybrid-staging/20261128-133500
BK="$ROOT/production-backup-before-text-stream-20261128-152500"
mkdir -p "$BK"
cp -p /usr/local/sbin/radio-dispatch.py "$BK/radio-dispatch.py"
cp -p /usr/local/sbin/radio-queue-pump.py "$BK/radio-queue-pump.py"
cd "$BK"
sha256sum radio-dispatch.py radio-queue-pump.py > SHA256SUMS
chown -R hermes:hermes "$BK"
echo "BACKUP=$BK"
cat SHA256SUMS
