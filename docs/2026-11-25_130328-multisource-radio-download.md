# План: закачка треков из нескольких источников без ручных кук

**Цель:** одна и та же заявка должна доиграть трек, даже если YouTube не пустил бота; куки YouTube остаются как есть и больше не обновляются вручную.

**Подход:** заменить жёсткую цепочку «YouTube → стоп» на общий перебор источников. Каждый источник даёт список ссылок; каждая ссылка скачивается через существующий `download()` с ограниченным повтором только на сетевые ошибки. Первый успех идёт в существующую медиатеку и DJ-очередь.

---

## Что есть сейчас

- Рабочий загрузчик: `/usr/local/sbin/radio-dispatch.py`.
- Каноническая копия: `/home/hermes/server-apps/docs/radio/radio-dispatch.py`. Сейчас идентичны.
- Поток для текстовой заявки (`phrase`):
  1. `search_youtube(phrase, limit=12)`;
  2. если ссылок нет — сразу `write_result(False, "ссылка не найдена")`;
  3. перебор 12 YouTube-ссылок через `download()`;
  4. при ошибке — `search_soundcloud(phrase, limit=4)`;
  5. при ошибке — `search_videos_domain()` для `rankett.net`, `peertube`, `dailymotion.com`;
  6. успех → `fix_audio_tags()`, `fix_audio_permissions()`, `validate()`, `queue_add()`, `write_result()`.

**Что сломалось 25 ноября:** куки YouTube протухли, все 12 ссылок дали bot-check; запасной Dailymotion нашёл ролик, но первое обращение к API упало с libcurl 5, и заявка завершилась ошибкой. Одна сетевая ошибка запасного источника оборвала всю обработку.

**Дополнительные дыры:**
- пустой результат `search_youtube()` завершает заявку, не пробуя остальные источники;
- прямая YouTube-ссылка при ошибке тоже завершает заявку сразу;
- повторных попыток нет вообще;
- `rankett.net` и `peertube` в проверке по «Виагра» ссылок не дали, `dailymotion.com` дал одну.

---

## Источники установленной yt-dlp 2026.11.23

Поддерживаются: `youtube`, `soundcloud`, `dailymotion`, `rutube`, `vk`, `vimeo`, `bandcamp`, `mixcloud`, `coub`, `tiktok` и другие.

Практически полезные для нашего эфира:

| Источник | Статус | Почему |
|---|---|---|
| YouTube | уже первый | основной каталог, но требует валидные куки |
| SoundCloud | уже в коде | треки, короткие версии, хорошее совпадение по названию |
| Dailymotion | уже в коде | нашёл ролик по «Виагра», нужен повтор на сетевую ошибку |
| Rutube | добавить | через SearX находятся клипы; yt-dlp прочитал тестовый ролик «ВИА Гра — Видеоальбом» без кук |
| VK | добавить | через SearX находятся `vk.com/video`; yt-dlp прочитал тестовый ролик без кук |

`vimeo`, `bandcamp`, `mixcloud`, `coub`, `tiktok` в эту минимальную правку не берём.

---

## Схема работы после изменения

```
заявка phrase
  │
  ├─ 1. YouTube: search_youtube(phrase, 12) → download_with_retry() по каждой ссылке
  │       bot-check / auth → sourced_done, переход дальше, без ручных кук
  │
  ├─ 2. SoundCloud: search_soundcloud(phrase, 4) → download_with_retry()
  │
  ├─ 3. Dailymotion: search_videos_domain(phrase, "dailymotion.com", 4)
  │       сетевая ошибка → 1 повтор через 2 с, ещё одна → 1 повтор через 5 с
  │
  ├─ 4. Rutube: search_videos_domain(phrase, "rutube.ru", 4)
  │
  ├─ 5. VK: search_videos_domain(phrase, "vk.com/video", 4)
  │
  ├─ первый успех → fix_audio_tags → fix_audio_permissions → validate → queue_add → write_result(ok)
  │
  └─ все источники отказали → один write_result(False) со списком ошибок по источникам
```

`rankett.net` и `peertube` оставляем в конце списка как есть — удалять их в этой правке не обязательно.

---

## Необходимые изменения

Файл: `/home/hermes/server-apps/docs/radio/radio-dispatch.py` (затем скопировать в `/usr/local/sbin/radio-dispatch.py`).

### 1. Один перебор источников вместо трёх разрозненных блоков

Заменить участок `elif phrase:` в `main()` на вызов нового `fetch_from_sources(phrase)`:

```python
SOURCES = (
    ("youtube", lambda q, n: search_youtube(q, limit=n), 12),
    ("soundcloud", lambda q, n: search_soundcloud(q, limit=n), 4),
    ("dailymotion.com", lambda q, n: search_videos_domain(q, "dailymotion.com", n), 4),
    ("rutube.ru", lambda q, n: search_videos_domain(q, "rutube.ru", n), 4),
    ("vk.com/video", lambda q, n: search_videos_domain(q, "vk.com/video", n), 4),
    ("rankett.net", lambda q, n: search_videos_domain(q, "rankett.net", n), 4),
    ("peertube", lambda q, n: search_videos_domain(q, "peertube", n), 4),
)
```

`fetch_from_sources()`:
- для каждого источника получить ссылки; пустой список не считается фатальным;
- для каждой ссылки вызвать `download_with_retry()`;
- при успехе вернуть `(path, "")`;
- при ошибке записать `source_name: error[:120]` и идти дальше;
- после всех источников вернуть последний текст ошибки и полный список.

Прямую YouTube-ссылку (`url`) оставить отдельным путём. Если она есть и `phrase` пуст, альтернативного «того же трека» нет — честно вернуть ошибку. Если `phrase` есть, при ошибке прямой ссылки вызвать `fetch_from_sources(phrase)`.

### 2. Ограниченный повтор только на сетевые ошибки

```python
NET_ERR_RE = re.compile(
    r"libcurl|could not resolve|connection|timed?\s?out|temporarily|"
    r"http error 5\d\d|curl 5", re.I)

def is_retryable(err):
    text = str(err or "")
    if AUTH_ERR_RE.search(text):
        return False
    return bool(NET_ERR_RE.search(text))

def download_with_retry(url, delays=(2, 5)):
    last = ""
    for attempt, pause in enumerate((0,) + delays):
        if pause:
            time.sleep(pause)
        path, last = download(url)
        if not last:
            return path, ""
        if not is_retryable(last):
            break
    return "", last
```

`AUTH_ERR_RE` уже есть в файле — bot-check и «sign in» не попадут в повтор.

### 3. Расширить поиск по домену

В `search_videos_domain()` сделать два прохода:
1. как сейчас: `categories=videos`;
2. если пусто: `q=phrase + " site:" + domain`, `categories=general`.

Объединить результаты, убрать дубли, оставить только ссылки с нужным хостом. Для `vk.com/video` проверять, что путь начинается с `/video`.

Добавить дешёвое совпадение по названию из `hit["title"]`: использовать те же `norm()` и набор значащих слов, что уже есть в `search_soundcloud()`. Это уменьшит риск скачать сборник вместо песни.

### 4. Не трогать куки и рабочую схему

- `cookie_sources()`, `COOKIE_TXT`, `COOKIE_WORK`, `refresh_cookie_master()` не менять.
- `YTDLP_BASE` не менять: прокси, impersonate, JS-runtime и POT-провайдер остаются как есть.
- `fix_audio_tags()`, `fix_audio_permissions()`, `validate()`, `queue_add()`, `write_result()` не менять.
- Liquidsoap, `/radio`, существующую очередь и работающие службы не трогать.

---

## Тесты

Создать `tools/test/test_radio_dispatch_sources.py` (без сети и без записи в прод) с подменой `download()` и функций поиска:

1. `search_youtube()` отдаёт `[]` → вызывается `search_soundcloud()`.
2. YouTube отдаёт bot-check → вызывается следующий источник, повтор не делается.
3. Dailymotion отдаёт `libcurl 5`, затем успех → ровно 2 вызова `download()`, паусы подменены.
4. Ошибка авторизации → 1 вызов `download()`, паузы нет.
5. Все источники отказали → один `write_result(False)` и ни одного `queue_add()`.
6. Успех с Rutube или VK → `queue_add()` вызван один раз, путь внутри `AIR_ROOT`.

Запуск:

```bash
cd /home/hermes/server-apps
python3 tools/test/test_radio_dispatch_sources.py
python3 -m py_compile docs/radio/radio-dispatch.py
diff -q docs/radio/radio-dispatch.py /usr/local/sbin/radio-dispatch.py
```

После deploy (по отдельной команде) проверить journal во время реальной заявки: порядок источников, повтор Dailymotion, один финальный результат и трек в очереди.

---

## Риски

- Худший случай — больше попыток и до нескольких минут ожидания. Ограничивается количеством ссылок (12 + 4 на источник) и существующим таймаутом `download()`.
- Поиск по домену может вернуть сборник вместо песни. Частично решается фильтром по названию; окончательно — только ручная проверка результата в эфире.
- Прямая YouTube-ссылка без текста заявки остаётся одноисточниковой: нечем однозначно описать «тот же трек» для другого сайта.

---

## Что НЕ делать

- Не делать куки бессрочными и не перезаписывать мастер-файл.
- Не включать Vimeo, Bandcamp, Mixcloud, Coub, TikTok в эту правку.
- Не менять бота, homepage, плеер и Liquidsoap.
- Не внедрять без отдельной команды.
