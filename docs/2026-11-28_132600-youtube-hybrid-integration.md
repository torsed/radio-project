# YouTube hybrid request integration plan

> **For Hermes:** Use subagent-driven-development skill to implement this plan task-by-task.

**Goal:** Подключить потоковые YouTube-заявки к существующему радио без перестройки станции: один порядок заявок, сохранение авторотации и файловой очереди, неизменное внешнее поведение Авоськи и DJ API.

**Architecture:** Единственный планировщик — существующий `radio-queue-pump.py`. Он читает `queue.json` в порядке `created` и для каждой заявки выбирает один из двух способов: локальный файл через текущий `request.queue(id="djs")` или YouTube-поток через loopback фидер. Liquidsoap получает один дополнительный `input.http`, который живёт только во время непрерывного блока YouTube-заявок. Авторотация и текущая файловая очередь остаются на месте.

**Tech Stack:** Liquidsoap 2.3.2+dev, Icecast2, `yt-dlp`, `ffmpeg`, Python 3, systemd path/oneshot/timer, Unix socket Liquidsoap, `radio_results`.

---

## Current context

- Канонический репозиторий: `/home/hermes/server-apps/`.
- Рабочие копии:
  - `/usr/local/sbin/radio-dispatch.py`
  - `/usr/local/sbin/radio-queue-pump.py`
  - `/etc/liquidsoap/radio.liq`
  - `/home/hermes/homepage.py`
  - `/var/lib/avoska/talk_watcher.js`
- Прототип: `/home/hermes/share/radio-stream-prototype/hybrid/`.
- Подтверждено в прототипе:
  - один HTTP-поток на несколько заявок подряд;
  - пропуск недоступной ссылки без блокировки очереди;
  - метаданные `title`/`artist` через собственную команду `yt.meta`;
  - возврат к авторотации после опустошения очереди;
  - полный трек на диск не сохранялся, буфер в RAM ограничен.
- Deployment/restart — только по отдельному разрешению; mechanics: `vps-webapps-audit`.

---

## Task 1: Backup and freeze scope

**Objective:** Зафиксироватьbyte-identical исходники до любых правок.

**Files:**
- Backup: `/var/backups/youtube-hybrid/<stamp>/radio-dispatch.py`
- Backup: `/var/backups/youtube-hybrid/<stamp>/radio-queue-pump.py`
- Backup: `/var/backups/youtube-hybrid/<stamp>/radio.liq`
- Backup: `/var/backups/youtube-hybrid/<stamp>/homepage.py`
- Backup: `/var/backups/youtube-hybrid/<stamp>/talk_watcher.js`
- Backup: `/var/backups/youtube-hybrid/<stamp>/queue.json`

**Steps:**
1. Снять SHA256 перечисленных runtime-файлов.
2. Скопировать их в backup directory с исходными owner/mode.
3. Не трогать незакоммиченные UI-правки в `/home/hermes/server-apps/`; не добавлять `backups/` в коммит.
4. Записать manifest `SHA256SUMS` рядом с backup.

**Verification:** `sha256sum -c SHA256SUMS` даёт `OK` для backup-копий.

---

## Task 2: Add stream feeder service

**Objective:** Перенести проверенный прототип в отдельный долгоживущий loopback-демон.

**Files:**
- Create: `/usr/local/sbin/radio-stream-feeder.py`
- Create: `/etc/systemd/system/radio-stream-feeder.service`
- Source: `/home/hermes/share/radio-stream-prototype/hybrid/request_feeder.py`

**Steps:**
1. Копировать `request_feeder.py` в `/usr/local/sbin/radio-stream-feeder.py` без изменений архитектуры.
2. Оставить endpoint'ы `POST /enqueue`, `GET /stream`, `GET /status`.
3. Ограничить bind `127.0.0.1`.
4. Оставить bounded RAM queue `HYBRID_MAX_BUFFER`; запретить любые audio-path options.
5. Unit: `User=avoska`, `Group=avoska`, `Restart=on-failure`, `RestartSec=2`, без прав на `/srv/radio/music`.
6. Не запускать unit при подготовке плана.

**Verification:** после согласования: `python3 -m py_compile /usr/local/sbin/radio-stream-feeder.py`, `systemd-analyze verify`, `curl http://127.0.0.1:<port>/status`.

---

## Task 3: Make pump the single order owner

**Objective:** Устранить скрытый приоритет между YouTube и локальными заявками.

**Files:**
- Modify: `/usr/local/sbin/radio-queue-pump.py`
- Modify repo copy: `/home/hermes/server-apps/docs/radio/radio-queue-pump.py`

**Steps:**
1. Добавить поле `kind` в element `queue.json`: `file` по умолчанию, `youtube` для потоковых заявок.
2. Pump обрабатывает ровно одну claim за тик в порядке `created`.
3. Для `kind=file`: оставить существующий `push_named` + journal `PUSH/ACCEPTED/PLAY`.
4. Для `kind=youtube`:
   - записать `claiming`;
   - вызвать `POST /enqueue` с `id`, `uri`, `title`, `artist`;
   - дождаться ACK, записать `ACCEPTED`;
   - дождаться фидерных `START/END` или `SKIP`, записать `PLAY` или `error`;
   - не запускать следующий item, пока текущий stream активен.
5. `next`/operator skip долженCalling wrapper: для stream — `/skip` фидера, для file — `djs.skip`.
6. Не создавать вторую очередь и не добавлять `request.queue` для YouTube.

**Verification:** синтетическая проверка на копии `queue.json`: порядок `[file, youtube, file, youtube]` не меняется; в каждый момент активен ровно один item.

---

## Task 4: Dispatcher branch without download

**Objective:** YouTube-заявка попадает в общую очередь без записи файла на диск.

**Files:**
- Modify: `/usr/local/sbin/radio-dispatch.py`
- Modify repo copy: `/home/hermes/server-apps/docs/radio/radio-dispatch.py`

**Steps:**
1. В `process_one()` оставитьExisting direct URL detection.
2. Для URL, который может быть обработан потоково, заменить `download_with_retry(url)` + `air_track_path()` + `validate()` на:
   - `resolve metadata` через `yt-dlp -J` (title, artist, duration, format 140);
   - `queue_add(uri=<watch or direct URL>, title, request_id, source="radio-dispatch", kind="youtube")`.
3. Не вызывать `download()`, `fix_audio_tags()`, `normalize_audio()`, `air_track_path()`.
4. Сохранить `write_result()` и формат `radio_results/<rid>.json`.
5. При ошибке resolution записать тот же короткий `err`, что сейчас используется для «не поставила», без длинного URL.
6. Для текстовых phrase-заявок оставить текущий source cascade без изменений; потоковый режим включать только для YouTube URL, если пользователь не решит иначе.

**Verification:** unit-тесты на mocked `yt-dlp`: success produces queue item with `kind=youtube` and no file; auth failure produces failure result; no path under `/srv/radio/music` created.

---

## Task 5: Minimal Liquidsoap integration

**Objective:** Добавить один управляемый вход, сохранив текущую цепочку.

**Files:**
- Modify: `/etc/liquidsoap/radio.liq`
- Source: `/home/hermes/share/radio-stream-prototype/hybrid/liquidsoap_hybrid.liq`

**Steps:**
1. Добавить `input.http(id="yt_stream_http", "http://127.0.0.1:<port>/stream", self_sync=true, poll_delay=10.0, timeout=10.0, max_buffer=1.0)`.
2. Обернуть в `insert_metadata(id="yt_stream", ...)`.
3. Зарегистрировать команду `yt.meta <title> <artist>` через `server.register`.
4. Вставить потоковый source как равноправный источник перед текущим `q`, но только через решение pump: поток физически активен, только когда pump подал job в фидер.
5. Оставить `fallback(track_sensitive=false, [q, lib])` для файловой очереди и авторотации; не удалять `q`.
6. Добавить `on_error` для логирования `Avutil.Error` без вызова skip/next.
7. Не подключать тестовый `/dev/null` контур к Icecast.

**Verification:** `liquidsoap --check`; после согласования — journal содержит `Switch to yt_stream` только во время активного stream item и `Switch to request_queue` для file item.

---

## Task 6: Result statuses and UI compatibility

**Objective:** Авоська и DJ API продолжают работать без изменения внешнего поведения.

**Files:**
- Modify: `/usr/local/sbin/radio-dispatch.py:write_result()`
- Modify only if necessary: `/var/lib/avoska/talk_watcher.js`
- Modify only if necessary: `/home/hermes/homepage.py`

**Steps:**
1. Сохранить обязательные поля `id`, `ok`, `err`, `rel`, `phrase`, `reply`, `title`, `queue_id`, `uid`, `nick`.
2. Добавить необязательные поля `kind`, `stream_id`, `play_state`; существующие consumer'ы их игнорируют.
3. Успех = подтверждение приёма в общую очередь, как сейчас; текст `build_reply()` не менять.
4. Ошибку URL/потока до ACK писать в тот же result file; после ACK ошибку проигрывания отмечать в `queue.json` как `error`, но не менять уже отправленный chat-ответ.
5. `/api/dj/queue`, `/api/dj/status` продолжают читать `queue.json`; добавить отображение `kind=youtube` только как метку, не меняя контракт.
6. Не менять `radio_requests` / `radio_results` naming.

**Verification:** старый JSON consumer читает result без KeyError; chat reply前缀 remains «поставила в очередь» / «не поставила».

---

## Task 7: End, reconnect and failure rules

**Objective:** Завершение потока и ошибки не вызывают зависания или постоянных reconnection cycles.

**Files:**
- Modify: `/usr/local/sbin/radio-stream-feeder.py`
- Modify: `/etc/liquidsoap/radio.liq`

**Steps:**
1. Feeder держит соединение открытым между соседними YouTube items и закрывает его только когда pump confirm: нет следующих stream items.
2. После закрытия feeder отвечает `503` на `/stream` до появления новой заявки, с cooldown не менее 5 s.
3. Liquidsoap `poll_delay=10.0` и `on_error` только пишут лог; `djs.skip` не вызывается автоматически.
4. Pump на `SKIP` помечает item `error` и продолжает следующий.
5. Для expired URL feeder повторно вызывает `yt-dlp`; одна попытка refresh, затем `SKIP`.
6. Проверить, что повторного playback одного трека нет: у каждого job уникальный `id`, `seen` set в pump.

**Verification:** bounded scenario on isolated copy: `file → youtube → bad youtube → youtube → file → auto-rotation`; no queue stall, no repeated connection loop.

---

## Task 8: Disk-write guarantee

**Objective:** Подтвердить, что полные аудиофайлы не появляются на диске.

**Files:**
- Runtime only, no new production file writes for audio.

**Steps:**
1. В dispatcher's YouTube branch запретить `download()`, `air_track_path()`, temporary `.part`, `.mp3`, `.m4a`, `.webm`.
2. Feeder uses `ffmpeg ... pipe:1`; allowed RAM buffers only.
3. Before/after validation: snapshot `find /srv/radio/music /var/lib/avoska /run -type f` with mtime and size.
4. Verification during approved integration only: `lsof -p <feeder pid>` must show no write descriptors to audio files.
5. `df` delta and `find ... -newer` checks.

**Verification:** no new audio file, no `.part`, no symlink under `/srv/radio/music/youtube` for streamed items.

---

## Task 9: Rollback

**Objective:** Вернуть production к точному previous state без потери чужих правок.

**Files:**
- Restore from `/var/backups/youtube-hybrid/<stamp>/`.

**Steps:**
1. Stop newly added `radio-stream-feeder.service` only on explicit approval.
2. Restore byte-identical `/usr/local/sbin/radio-dispatch.py`, `/usr/local/sbin/radio-queue-pump.py`, `/etc/liquidsoap/radio.liq`, `/home/hermes/homepage.py`, `/var/lib/avoska/talk_watcher.js`.
3. Restore original owner/mode with `install -o -g -m`.
4. Restore `queue.json` only if schema was migrated; otherwise leave runtime queue untouched.
5. Revert repo commits in `/home/hermes/server-apps/`; do not stage unrelated `backups/`.
6. Restart services only with separate explicit user command.
7. Verify SHA matches backup manifest and `liquidsoap --check` passes.

---

## Potential conflicts

1. Pump is currently depth-1 and root-owned; changing it is the highest-risk step.
2. `queue_identity()` dedupe can treat repeated YouTube URL as duplicate; stream item needs new identity semantics by `(kind, video_id, request_id)`.
3. `/api/dj/control next` currently sends `djs.skip`; it must learn active kind without changing response shape.
4. Acceptance result is written before stream playback; failures after ACK cannot be reported through the current one-shot watcher poll.
5. `mksafe` and `blank.skip` can mask a dead stream; logs must be checked, not only Icecast title.
6. Existing backlog of 18 pending file items can delay observation of new stream items if pump order is not tested first.
7. `radio-dispatch.path` is oneshot and has a 180 s in-script deadline; resolution must finish inside it.
8. Authorization/licensing for public retransmission was not checked and is outside this technical plan.

---

## Open decisions

1. Restrict streaming to explicit YouTube URLs only, or also to text phrase requests that resolve to YouTube?
2. Should a YouTube stream failure after ACK send a second chat message, or stay silent to preserve current external behavior?
3. Keep one feeder daemon, or run it inside the existing pump process?
4. Accept one `Avutil.Error` log line at stream close, or add a metadata-driven switch to avoid it?
