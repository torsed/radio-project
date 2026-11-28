# Установка и откат (только после отдельного разрешения)

Staging: `/home/hermes/share/youtube-hybrid-staging/20261128-133500/`.
Backup: `/home/hermes/share/youtube-hybrid-staging/20261128-133500/backup/`.

Ничего из этого НЕ выполнять без отдельной команды разрешения.

## Предполётная проверка

```bash
ROOT=/home/hermes/share/youtube-hybrid-staging/20261128-133500
cd "$ROOT/backup" && sha256sum -c SHA256SUMS
cd "$ROOT" && /usr/bin/python3 -m unittest discover -s staging/tests -v
bash tests/run_checks.sh
```

Ожидаемо: `OK` для всех backup-файлов, `Ran 24 tests ... OK`, `TOTAL_FAIL=0`.

## Установка

```bash
ROOT=/home/hermes/share/youtube-hybrid-staging/20261128-133500

sudo install -o root -g root -m 0755 "$ROOT/staging/radio-dispatch.py" /usr/local/sbin/radio-dispatch.py
sudo install -o root -g liquidsoap -m 0750 "$ROOT/staging/radio-queue-pump.py" /usr/local/sbin/radio-queue-pump.py
sudo install -o root -g root -m 0755 "$ROOT/staging/radio-stream-feeder.py" /usr/local/sbin/radio-stream-feeder.py
sudo install -o root -g root -m 0644 "$ROOT/staging/radio-stream-feeder.service" /etc/systemd/system/radio-stream-feeder.service
sudo install -o root -g root -m 0644 "$ROOT/staging/radio.liq" /etc/liquidsoap/radio.liq
sudo install -o hermes -g hermes -m 0664 "$ROOT/staging/homepage.py" /home/hermes/homepage.py
sudo install -o root -g avoska -m 0640 "$ROOT/staging/talk_watcher.js" /var/lib/avoska/talk_watcher.js

sudo /usr/bin/liquidsoap --check /etc/liquidsoap/radio.liq
sudo systemd-analyze verify /etc/systemd/system/radio-stream-feeder.service
sudo systemctl daemon-reload
sudo systemctl enable --now radio-stream-feeder.service
sudo systemctl restart homepage.service avoska.service liquidsoap.service
```

Перезапуск сервисов выполнять только в разрешённое окно; это не часть staging-подготовки.

## Проверка после установки

```bash
systemctl is-active radio-stream-feeder.service
systemctl is-active liquidsoap.service homepage.service avoska.service
curl -s http://127.0.0.1:18110/status
sha256sum /usr/local/sbin/radio-dispatch.py /usr/local/sbin/radio-queue-pump.py /usr/local/sbin/radio-stream-feeder.py /etc/liquidsoap/radio.liq /home/hermes/homepage.py /var/lib/avoska/talk_watcher.js
```

## Откат

```bash
ROOT=/home/hermes/share/youtube-hybrid-staging/20261128-133500
cd "$ROOT/backup" && sha256sum -c SHA256SUMS

sudo systemctl disable --now radio-stream-feeder.service
sudo install -o root -g root -m 0755 "$ROOT/backup/radio-dispatch.py" /usr/local/sbin/radio-dispatch.py
sudo install -o root -g liquidsoap -m 0750 "$ROOT/backup/radio-queue-pump.py" /usr/local/sbin/radio-queue-pump.py
sudo install -o root -g root -m 0644 "$ROOT/backup/radio.liq" /etc/liquidsoap/radio.liq
sudo install -o hermes -g hermes -m 0664 "$ROOT/backup/homepage.py" /home/hermes/homepage.py
sudo install -o root -g avoska -m 0640 "$ROOT/backup/talk_watcher.js" /var/lib/avoska/talk_watcher.js
sudo rm -f /etc/systemd/system/radio-stream-feeder.service /usr/local/sbin/radio-stream-feeder.py
sudo systemctl daemon-reload
sudo systemctl restart homepage.service avoska.service liquidsoap.service
```

`queue.json` не восстанавливать автоматически: потоковые item’ы должны завершиться или через reconcile перейти в `error`.

## Ограничение

`radio-stream-feeder.py` не копируется при откате, а удаляется; его event-файлы остаются как журнал. Полные аудиофайлы на диск не создаются ни установкой, ни откатом.
