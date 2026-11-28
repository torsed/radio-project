# YouTube hybrid request integration plan

> **For Hermes:** Use subagent-driven-development skill to implement this plan task-by-task.

**Goal:** Подключить потоковые YouTube-заявки к существующему радио без перестройки станции: один порядок заявок, сохранение авторотации и файловой очереди, неизменный внешний контракт Авоськи и DJ API.

**Architecture:** `radio-queue-pump.py` остаётся единственным владельцем порядка и работает по прежней модели depth-1: за один вызов он инициирует не более одной заявки и сразу выходит. Для YouTube он не ждёт воспроизведение, а передаёт job в отдельный долгоживущий `radio-stream-feeder`, затем завершает тик. Состояние завершения stream-заявки фидер пишет в event-файл, а pump на следующем тике выполняет reconcile и освобождает слот. Авторотация, файловая очередь и Icecast остаются без изменений.

**Tech Stack:** Liquidsoap 2.3.2+dev, Icecast2, `yt-dlp`, `ffmpeg`, Python 3, systemd, Unix socket Liquidsoap, `radio_results`.

---

## Зафиксированные решения

1. Первый этап обрабатывает только явно переданные YouTube URL. Текстовые заявки остаются на текущем source cascade без изменений.
2. `radio-stream-feeder` — отдельный systemd-демон.
3. `radio-queue-pump.py` — единственный владелец порядка заявок.
4. Если YouTube-заявка уже подтверждена, но затем не воспроизвелась, Авоська отправляет отдельное короткое сообщение об ошибке. Ложное подтверждение недопустимо.
5. `Avutil.Error` косметически не устраняем. Обязательно доказать: возврат к авторотации, отсутствие зацикливания на переподключениях, приём следующей заявки.
6. Порядок смешанной очереди строго по времени поступления, без приоритета типов.

---

## Текущие факты

- `/etc/liquidsoap/radio.liq`: `playlist` авторотации, `request.queue(id="djs")`, `fallback(track_sensitive=false, [q, lib])`, `mksafe`, `metadata.map`, Icecast `/live`.
- `/usr/local/sbin/radio-dispatch.py`: direct YouTube URL обрабатывается в `process_one()` через `download_with_retry()`, затем `air_track_path()`, `validate()`, `queue_add()`.
- `/usr/local/sbin/radio-queue-pump.py`: oneshot, `User=hermes`, `Group=liquidsoap`, `root:liquidsoap 0750`; depth-1 через `ACTIVE = {"claiming","handing","handing_unknown","playing"}`; блокировка `queue.lock` снимается перед сетевым вызовом; один тик = одна заявка.
- `/var/lib/avoska/talk_watcher.js`: разовая проверка `radio_results/<id>.json`; для второго сообщения потребуется явно разрешённый playback-stage result.
- Прототип `/home/hermes/share/radio-stream-prototype/hybrid/` подтвердил непрерывный поток на несколько заявок, пропуск BAD, метаданные через `yt.meta` и возврат к авторотации.

---

## Схема смешанной очереди

Пусть заявки поступили в порядке `YouTube A → локальный файл B → YouTube C`.

1. `queue.json` содержит три item с разными `created` и полем `kind`: `youtube`, `file`, `youtube`.
2. Pump на тике 1 видит нет active. Берёт первый `pending` — YouTube A.
   - Записывает `claiming`.
   - Вызывает фидер `POST /enqueue`.
   - Получает подтверждение, записывает `handing`/`playing`, `stream_id`, `claimed_at`.
   - Выходит. Не ждёт воспроизведение.
3. Тики 2..N: pump видит active YouTube A, не берёт новый item. Он только делает reconcile stream event’ов.
4. Фидер по `END` или `SKIP` пишет event-файл для `stream_id`.
5. Следующий тик pump читает event, помечает A как `done` или `error`, снимает active.
6. Следующий тик pump берёт B, вызывает обычный `djs.push_named`, journal `PUSH/ACCEPTED/PLAY`, как сейчас.
7. После `PLAY` B pump снимает active.
8. Следующий тик pump берёт C и повторяет stream-путь.
9. После `END` C stream-поток закрывается, Liquidsoap уходит в авторотацию.
10. Новая заявка создаёт новый `/stream` без перезапуска Liquidsoap.

Приоритета нет: pump всегда выбирает первый `pending` по `created`.

---

## Изменения по файлам и функциям

### 1. `/usr/local/sbin/radio-dispatch.py`

Функции: `process_one()`, `queue_add()`, `write_result()`, вспомогательная `result_obj()`.

- В `process_one()` оставить существующее определение `extract_youtube_url()`. Прямую временную ссылку через `yt-dlp -J` на этапе добавления не получать.
- Для явного YouTube URL:
  - не вызывать `download_with_retry()`, `air_track_path()`, `validate()`;
  - сохранить исходный YouTube URL и video ID; метаданные title/artist брать только если они уже есть в заявке;
  - `queue_add(..., kind="youtube", uri=<YouTube URL>, video_id=<id>, title, artist, request_id=rid)`. Прямой URL не сохранять.
- Текстовые phrase-заявки не трогать.
- `write_result()` сохраняет прежние поля `id`, `ok`, `err`, `rel`, `phrase`, `reply`, `title`, `queue_id`, `uid`, `nick`.
- Добавляются игнорируемые старыми consumer’ами поля `kind`, `stream_id`, `play_state`.

### 2. `/usr/local/sbin/radio-queue-pump.py`

Функции: `load()`, `save()`, `reconcile()`, `sock_cmd()`, `main()`.

- Добавить `kind`, `stream_id`, `created` в обработку item.
- Добавить `ACTIVE_KINDS` без изменения смысла depth-1.
- Добавить `reconcile_stream(st)`:
  - читает `/var/lib/avoska/radio_dj/stream_events/<stream_id>.jsonl`;
  - по `START` помечает `playing`;
  - по `END` помечает `done`;
  - по `SKIP` помечает `error` с коротким `err`.
- Вызвать `reconcile_stream()` в начале каждого тика до depth-1 проверки.
- Для `kind=youtube`:
  - `claiming` под блокировкой;
  - `POST /enqueue` вне lock;
  - по ACK записать `handing`/`playing`, `stream_id`;
  - сразу выйти;
  - не ждатьffmpeg и не удерживать `queue.lock`.
- Для `kind=file`: оставить прежний `djs.push_named` и journal `PUSH/ACCEPTED/PLAY`.
- `ACTIVE` по-прежнему блокирует новые claim, но не блокирует reconcile.
- Установить owner/mode `root:liquidsoap 0750` как сейчас.

### 3. `/usr/local/sbin/radio-stream-feeder.py`

Источник: `/home/hermes/share/radio-stream-prototype/hybrid/request_feeder.py`.

- Endpoint’ы `POST /enqueue`, `GET /stream`, `GET /status`.
- Каждый job получает уникальный `stream_id`.
- Один непрерывный HTTP-ответ на несколько соседних YouTube jobs.
- Между треками соединение не закрывается.
- После последнего job поток закрывается; до новой заявки `503`.
- При `SKIP`/write error создаёт event и продолжает следующий job.
- Непосредственно перед воспроизведением фидер вызывает `yt-dlp -J --no-playlist -f 140/bestaudio/best` для этого video ID или исходного URL и только затем получает прямой временный URL. При истёкшем URL один повторный resolve, затем `SKIP`.
- `ffmpeg ... pipe:1` в `stderr` только логи; аудиофайлы не создаются.

### 4. `/etc/systemd/system/radio-stream-feeder.service`

- `User=avoska`, `Group=avoska`.
- `Restart=on-failure`, `RestartSec=2`.
- `MemoryHigh=192M`, `MemoryMax=256M`. Это ограничение всей cgroup unit: Python-фидер, все дочерние `ffmpeg` и сетевые буферы, отнесённые к unit. При достижении лимита process tree завершается OOM killer, unit перезапускается по `Restart=on-failure`, pump разбирает инцидент через event-файл по правилам выше. Полные аудиофайлы на диск по-прежнему запрещены: ограничение cgroup не заменяет запрет `download()` и записи в `/srv/radio/music`.
- `TasksMax=64`.
- Bind только `127.0.0.1`.
- Нет доступа на запись в `/srv/radio/music`.

### 5. `/etc/liquidsoap/radio.liq`

- Добавить `input.http(id="yt_stream_http", ..., self_sync=true, poll_delay=10.0, timeout=10.0, max_buffer=1.0)`.
- Обернуть в `insert_metadata(id="yt_stream", ...)`.
- Зарегистрировать `yt.meta <title> <artist>` через `server.register`.
- Оставить `q`, `lib`, `fallback(track_sensitive=false, [q, lib])`, `mksafe`, `blank.skip`, `metadata.map`.
- `on_error` только лог; не skip, не повторный enqueue.

### 6. `/home/hermes/homepage.py`

- `/api/dj/queue`: показывать `kind=youtube` как метку.
- `/api/dj/control next`: через общий helper определять active kind; для YouTube вызывать `/skip` фидера, для file — `djs.skip`.
- Внешний JSON-контракт не менять.

### 7. `/var/lib/avoska/talk_watcher.js`

Функции: `waitRadioResult()`, `processRadioJob()`, `radioJobFinalText()`.

- Поддержать второй result для одного `rid` с полем `stage="playback"`.
- Отправить одно короткое сообщение: `не поставила: поток прервался: <короткая причина>`.
- Защита от повторов: marker `playback_notified` в job.

## Восстановление после перезапуска

- У каждой YouTube-заявки есть стабильный `stream_id` и event-файл `/var/lib/avoska/radio_dj/stream_events/<stream_id>.jsonl`.
- Pump пишет `stream_id` до вызова фидера; фидер пишет `START` только при фактическом начале декодирования и обязательно пишет `END` или `SKIP` как итог.
- Перезапуск фидера до `START`: следующий тик pump видит нет `START`, закрывает claim как прерванный и допускает один повторный enqueue with new `stream_id`; счётчик `stream_attempts` не даёт повторять бесконечно.
- Перезапуск фидера после `START`, но без `END`/`SKIP`: заявка помечается `error` с причиной «поток прерван»; автоматический replay не допускается, чтобы не воспроизвести трек дважды.
- Перезапуск pump: на старте `reconcile_stream()` читает event-файлы и опрашивает `GET /status?stream_id=...`; `END` → `done`, `SKIP` → `error`, `START` без terminal и активный stream → оставить в active, `START` без terminal и нет активного stream → `error`, нет `START` и claim старше `RECOVERY_SEC` → один повторный enqueue.
- Итоговый статус определяется event-файлом и ответом фидера, а не только состоянием `playing` в `queue.json`.
- Ни одна заявка не может навсегда остаться `playing`: `RECOVERY_SEC` и terminal event-ы создают выход в `done`, `error` или контролируемый повтор до `START`.
- Первое сообщение «поставила в очередь» остаётся прежним.

---

## Границы RAM

Жёсткая граница — cgroup демона `MemoryMax=256M`; она покрывает сам фидер и все дочерние `ffmpeg`.

Оценочные составляющие на одну активную заявку:

- Python queue фидера: `HYBRID_MAX_BUFFER=16` × 4096 байт = 64 КиБ.
- Silence-буфер: около 32 КиБ.
- `requests.iter_content`: 4 КиБ на чтение.
- MP3 pipe chunk: 4 КиБ.
- Ядро TCP на соединение: `tcp_rmem` по умолчанию 128 КиБ, `tcp_wmem` по умолчанию 16 КиБ; теоретический максимум autotuning 6 МиБ / 4 МиБ, но темп 16 КБ/с и cgroup не дают уйти выше лимита.
- `ffmpeg`: не имеет отдельного жёсткого внутреннего лимита, поэтому граница задаётся cgroup и ограничением потоков: `-threads 1`, `-filter_threads 1`, `-thread_queue_size 2`.

Полные аудиофайлы на диск не сохраняются ни при каких обстоятельствах: нет `download()`, нет temp-файлов, нет symlink’ов в `/srv/radio/music/youtube`, только pipe и RAM.

---

## Конфликты

1. Pump root-owned по owner/mode, но запускается как `hermes:liquidsoap`; правки должны сохранить `root:liquidsoap 0750`.
2. Текущий pump oneshot каждые 5 с; ожидание в нём недопустимо — поэтому только event-reconcile на следующем тике.
3. `queue_identity()` может считать повтор YouTube URL дублем; identity должна быть `(kind, video_id, request_id)`.
4. `/api/dj/control next` сейчас всегда `djs.skip`; нужен выбор по `kind`.
5. Первый result от диспетчера уже может быть прочитан Авоськой; нужен второй playback-stage result с идемпотентностью.
6. `mksafe` и `blank.skip` могут скрыть мёртвый поток; проверять journal и event-файлы.
7. `radio-dispatch.service` имеет предел 180 с; разрешение URL должно укладываться.
8. Право публичной ретрансляции не проверялось.

---

## Откат

- Backup: `/var/backups/youtube-hybrid/<stamp>/` для:
  - `radio-dispatch.py`
  - `radio-queue-pump.py`
  - `radio.liq`
  - `homepage.py`
  - `talk_watcher.js`
  - `queue.json`
- Восстановить побайтово с исходными owner/mode.
- Остановить `radio-stream-feeder.service` только по отдельной команде.
- Откатить коммиты в `/home/hermes/server-apps/`, не трогая чужие UI-правки и `backups/`.
- Перезапуск сервисов только после отдельного разрешения.
- Сверить SHA с backup manifest и `liquidsoap --check`.

---

## План проверки после согласования

1. На копии `queue.json`: `YouTube A → file B → YouTube C` — порядок по `created`, без приоритета.
2. Pump не блокируется на время YouTube: один тик быстро выходит, active снимается reconcile.
3. BAD YouTube пропускается, следующий item продолжается.
4. После последнего YouTube Liquidsoap возвращается к авторотации, не зацикливается, принимает следующую заявку.
5. Второй playback-stage result даёт одно короткое сообщение об ошибке.
6. `find` и `lsof` подтверждают отсутствие аудиофайлов на диске.
7. `MemoryMax` не превышается; при превышении демон перезапускается и заявка помечается `error`, не блокируя очередь.

Deploy/restart mechanics: `vps-webapps-audit`. Без отдельного разрешения production не трогать.
