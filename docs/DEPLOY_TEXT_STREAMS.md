# Внедрение текстовых заявок в потоковую очередь

Staging: `/home/hermes/share/youtube-hybrid-staging/20261128-133500/staging/`
Backup текущих production-файлов: `/home/hermes/share/youtube-hybrid-staging/20261128-133500/production-backup-before-text-stream-20261128-152500/`

Production НЕ установлен. commands ниже — только после отдельного разрешения.

## Что меняется

Только два файла:

- `radio-dispatch.py` — текстовые заявки идут через `resolve_stream_from_sources()`, затем в общую очередь `kind=youtube`; закачка и `yt-dlp -J` на этапе enqueue не вызываются.
- `radio-queue-pump.py` — при терминальной ошибке потока пишет один `<rid>.playback.json` с отдельным сообщением «поток прервался».

Остальные файлы гибридной схемы не меняются.

## SHA256 новых файлов

```text
1abc51a68eee6182ae002647477c7106938492258468a58c44c67995581546c3  radio-dispatch.py
a13b77fde3e6cf9a6b523ee78e7ba64bce042e314e8586f05e5a696d57f96eee  radio-queue-pump.py
```

## Предполётная проверка

```bash
ROOT=/home/hermes/share/youtube-hybrid-staging/20261128-133500
cd "$ROOT" && /usr/bin/python3 -m unittest discover -s staging/tests -v
```

Ожидаемо: `Ran 26 tests ... OK`.

## Установка

```bash
ROOT=/home/hermes/share/youtube-hybrid-staging/20261128-133500
BK="$ROOT/production-backup-before-text-stream-20261128-152500"
cd "$BK" && sha256sum -c SHA256SUMS

ssh -o BatchMode=yes -i /home/hermes/.ssh/hermes_vps root@127.0.0.1 \
  "install -o root -g root -m 0755 '$ROOT/staging/radio-dispatch.py' /usr/local/sbin/radio-dispatch.py && \
   install -o root -g liquidsoap -m 0750 '$ROOT/staging/radio-queue-pump.py' /usr/local/sbin/radio-queue-pump.py"

sha256sum /usr/local/sbin/radio-dispatch.py /usr/local/sbin/radio-queue-pump.py
```

Перезапуск служб не требуется: `radio-dispatch.path` реагирует на новые request-файлы, `radio-queue-pump.timer` подхватывает обновлённый скрипт на следующем тике.

## Откат

```bash
ROOT=/home/hermes/share/youtube-hybrid-staging/20261128-133500
BK="$ROOT/production-backup-before-text-stream-20261128-152500"

ssh -o BatchMode=yes -i /home/hermes/.ssh/hermes_vps root@127.0.0.1 \
  "install -o root -g root -m 0755 '$BK/radio-dispatch.py' /usr/local/sbin/radio-dispatch.py && \
   install -o root -g liquidsoap -m 0750 '$BK/radio-queue-pump.py' /usr/local/sbin/radio-queue-pump.py"
```
