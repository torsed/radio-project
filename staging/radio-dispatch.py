#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
radio-dispatch.py — one-shot обработчик заявок «Добавить в эфир».

Поддерживает:
  - фразу:            @avoska Поставь «сектор газа пора домой»
  - ссылку YouTube:   @avoska Поставь https://www.youtube.com/watch?v=...
  - название трека:   @avoska Поставь название трека
  - локальный rel из /srv/radio/music

Скачивание идёт через `python3 -m yt_dlp` из /opt/yt-dlp. Приоритет кук:
  1) chrome:/root/vnc-yt/profile  (/root/vnc-yt/profile/Default/Cookies)
  2) firefox
  3) edge

После успешной загрузки файл добавляется в /var/lib/avoska/radio_dj/queue.json.
Ответ пишется в /var/lib/avoska/radio_result.json, включая поле reply.

ВНИМАНИЕ: сам dispatcher не имеет socket.io-соединения с чатом. Он готовит
готовый текст ответа в `reply`; доставку в тот же чат должен сделать
/var/lib/avoska/talk_watcher.js, который уже работает с чатом.
"""

import fcntl
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, "/home/hermes")
try:
    from radio_loudness import normalize_audio
except Exception:
    def normalize_audio(path):
        return True, "нормализация недоступна: модуль не найден"

def _path_env(name, default):
    """Путь из окружения (изоляция тестов), иначе production-значение."""
    value = os.environ.get(name)
    return Path(value) if value else Path(default)


REQ_FILE = _path_env("RADIO_REQ_FILE", "/var/lib/avoska/radio_request.json")
RES_FILE = _path_env("RADIO_RES_FILE", "/var/lib/avoska/radio_result.json")
REQ_DIR = _path_env("RADIO_REQ_DIR", "/var/lib/avoska/radio_requests")
RES_DIR = _path_env("RADIO_RES_DIR", "/var/lib/avoska/radio_results")
REQ_TIMEOUT_SEC = 180


class _RequestDeadlineExceeded(TimeoutError):
    """Общий дедлайн заявки (180 с), а не таймаут отдельного источника."""


DEDUP_WINDOW_SEC = 10
_recent_requests = {}
DEDUP_FILE = _path_env("RADIO_DEDUP_FILE", "/var/lib/avoska/radio_dedup.json")
_CURRENT_RID = ""
_CURRENT_CHILD = None
_DEADLINE = None
_WRITTEN_RESULTS = set()
_PER_RID_WRITTEN = set()
SOCK = Path("/srv/radio/tmp/liquidsoap.sock")
LOCK_FILE = Path("/run/radio-dispatch.lock")

QUEUE_DIR = _path_env("RADIO_QUEUE_DIR", "/var/lib/avoska/radio_dj")
QUEUE_FILE = _path_env("RADIO_QUEUE_FILE", QUEUE_DIR / "queue.json")
QUEUE_LOCK = _path_env("RADIO_QUEUE_LOCK", QUEUE_DIR / "queue.lock")
QUEUE_ADD_LOG = _path_env("RADIO_QUEUE_ADD_LOG", QUEUE_DIR / "add-source.log")
QUEUE_FILE_OUT = _path_env("RADIO_QUEUE_FILE_OUT", "/var/lib/avoska/radio_queue.txt")

AIR_ROOT = Path("/srv/radio/music").resolve()
SOURCE_ROOT = Path("/home/hermes/share/Музыка").resolve()
YT_OUT = Path("/home/hermes/share/Музыка/Скачанные")
COOKIE_FILE = Path("/root/vnc-yt/profile/Default/Cookies")
COOKIE_TXT = Path("/var/lib/avoska/youtube_cookies.master")
COOKIE_WORK = Path("/run/radio-dispatch-cookies.txt")

SEARX = "http://127.0.0.1:8888/search"

YTDLP_ENV = {**os.environ, "PYTHONPATH": "/opt/yt-dlp:/opt/yt-dlp-plugins"}
YTDLP_BASE = [
    sys.executable, "-m", "yt_dlp",
    "--proxy", "socks5://172.17.0.1:40000",
    "--impersonate", "firefox",
    "--js-runtimes", "deno:/opt/deno/deno",
    "--remote-components", "ejs:github",
    "--extractor-args", "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416",
    "-f", "bestaudio/best/18",
    "--no-playlist",
    "--print", "after_move:filepath",
]

COOKIE_SOURCES = (
    "chrome:/root/vnc-yt/profile",
    "firefox",
    "edge",
)

YOUTUBE_RE = re.compile(
    r"https?://(?:www\.|m\.)?(?:youtube\.com/watch\?v=|youtu\.be/)([\w-]{6,})",
    re.I,
)
AUTH_ERR_RE = re.compile(
    r"sign in|authentication|authoriz|cookie|login|private video|"
    r"not a bot|from-browser|http error 401|http error 403|log in",
    re.I,
)

MAX_TRACK_SEC = 15 * 60  # длиннее — альбом/микс, не трек
MIN_TRACK_SEC = 45       # короче — почти всегда превью/обрывок

# Явно длинные/сборные формы: не короткие ремиксы, каверы и эдиты.
MIX_TITLE_RE = re.compile(
    r"promotion mix|promo mix|podcast|megamix|full mix|radio show|"
    r"mixtape|mix tape|live set|dj set|сборник|подкаст",
    re.I,
)

# Явные каверы/ремиксы Audius отсекаем; короткие edits без таких слов оставляем.
COVER_REMIX_RE = re.compile(r"\b(cover|remix|bootleg|instrumental)\b", re.I)

AUTH_HINT = "YouTube не пускает закачку: бот-проверка или куки устарели. Экспортируй заново из приватного окна"


def log(msg):
    print("[radio-dispatch] " + str(msg), flush=True)


def _monotonic():
    """Текущие монотонные часы (инъекция для изолированных тестов)."""
    return time.monotonic()


def _deadline_error():
    return _RequestDeadlineExceeded(
        "таймаут заявки: больше %d сек (%d мин)" % (
            REQ_TIMEOUT_SEC, REQ_TIMEOUT_SEC // 60))


def _check_deadline():
    """Общий дедлайн заявки: проверяется перед каждым источником/попыткой."""
    if _DEADLINE is None:
        return
    if _monotonic() >= _DEADLINE:
        _kill_current_child()
        raise _deadline_error()


def norm(text):
    s = unicodedata.normalize("NFKC", str(text)).lower().replace("ё", "е")
    return " ".join(re.sub(r"[^\w]+", " ", s).split())


def within(path, root):
    try:
        Path(os.path.abspath(str(path))).relative_to(os.path.abspath(str(root)))
        return True
    except (ValueError, OSError):
        return False


def air_track_path(path):
    """Эфирный путь свежего файла: симлинк в /srv/radio/music/youtube.

    yt-dlp пишет в файлбокс, а validate() и очередь работают с путями
    внутри /srv/radio/music. Файл не копируется — создаётся только ссылка.
    """
    p = Path(path)
    try:
        p.relative_to(AIR_ROOT)
        return p
    except ValueError:
        pass
    link = AIR_ROOT / "youtube" / p.name
    if link.is_symlink() and os.readlink(str(link)) == str(p):
        return link
    if link.exists() or link.is_symlink():
        link = AIR_ROOT / "youtube" / (p.stem + "_" + uuid.uuid4().hex[:6] + p.suffix)
    try:
        os.symlink(str(p), str(link))
    except OSError as e:
        log("symlink for %s failed: %s" % (p.name, str(e)[:100]))
    return link


VAGUE_LEADIN_RE = re.compile(
    r"^\s*(?:какую[-\s]?нибудь|какой[-\s]?нибудь|что[-\s]?нибудь(?:\s+из)?|"
    r"что[-\s]?то(?:\s+из)?|любую(?:\s+из)?|какую[-\s]?то(?:\s+из)?|"
    r"какой[-\s]?то(?:\s+из)?|any(?:\s+from)?|some(?:\s+from)?)[\s,:\-]*",
    re.I,
)
# Чатые написания жанров/исполнителей приводим к поисковому имени.
GENRE_ALIASES = {
    "храд\u6447\u6eda": "hard rock",
    "хард\u6447\u6eda": "hard rock",
    "хардрок": "hard rock",
    "хард рок": "hard rock",
    "hard rock": "hard rock",
    "энимал джазз": "Animal Jazz",
    "энимал джаз": "Animal Jazz",
    "animal джаз": "Animal Jazz",
    "animal jazz": "Animal Jazz",
    "синтпоп": "synthpop",
    "синтипоп": "synthpop",
    "синти-поп": "synthpop",
    "synthpop": "synthpop",
}
# Жанр/исполнитель без названия трека: ищем отдельную песню, не подборку.
VAGUE_TARGETS = {"hard rock", "synthpop", "Animal Jazz"}
VAGUE_SUFFIX = " song official video"
# Слова, которые не должны попадать в найденный трек по жанровому запросу.
BAD_TRACK_RE = re.compile(
    r"\b(mix|mixed|playlist|compilation|podcast|megamix|full album|radio show|"
    r"mixtape|dj set|live set|антолог|антемы|анthem|anthems|hits|best of|"
    r"top \d+|\d+ minutes|\d+ songs|original songs|сборник|подборка|"
    r"концерт|cover|remix|tribute|кавер|трибьют|karaoke|интервью|speech)\b",
    re.I,
)


def normalize_vague_phrase(text):
    """Приводит неопределённую заявку к запросу для поиска отдельного трека."""
    s = str(text or "").strip()
    for _ in range(3):
        prev = s
        s = VAGUE_LEADIN_RE.sub("", s).strip(" ,.!?:-–—")
        if s == prev:
            break
    s = re.sub(
        r"\s*(?:какой[-\s]?нибудь|какую[-\s]?нибудь|что[-\s]?нибудь|"
        r"какой[-\s]?то|какую[-\s]?то|что[-\s]?то|any|some)\s*$",
        "", s, flags=re.I,
    ).strip(" ,.!?:-–—")
    key = norm(s)
    for alias, canonical in GENRE_ALIASES.items():
        if key == norm(alias):
            s = canonical
            key = norm(s)
            break
    if key in {norm(x) for x in VAGUE_TARGETS}:
        return s + VAGUE_SUFFIX
    return s


def search_title_ok(title, phrase):
    """Отсечь подборки и явно не тот трек у жанровых/артистных запросов."""
    t = norm(title)
    if not t or BAD_TRACK_RE.search(t):
        return False
    want = norm(phrase.replace(VAGUE_SUFFIX, ""))
    words = [w for w in want.split() if len(w) > 2]
    return not words or any(w in t for w in words)


def clean_request_text(text):
    """Убирает префикс чата и кавычки, остаётся только полезная строка."""
    s = str(text or "").strip()
    s = re.sub(r"^\s*@[^\s,:]+[\s,:\-]*", "", s, flags=re.I)
    s = re.sub(r"^\s*(авоська|avoska)[\s,:\-]*", "", s, flags=re.I)
    s = re.sub(
        r"^\s*(поставь|включи|запусти|сыграй|play)[\s,:\-]*",
        "", s, flags=re.I,
    )
    s = s.strip().strip("«»\"'“”‘’").strip()
    return normalize_vague_phrase(s)[:120]


def extract_youtube_url(text):
    m = YOUTUBE_RE.search(str(text or ""))
    return m.group(0) if m else ""


def title_from_path(path):
    """Читаемое название из имени файла yt-dlp или локального трека."""
    name = Path(path).stem
    name = re.sub(r"^yt_\d{8}_\d{6}_[0-9a-f]{4}_", "", name)
    name = re.sub(r"\s*\[[^\]]{6,}\]\s*$", "", name)
    name = name.replace("_", " ").strip()
    return (name or Path(path).name)[:120]


def fit_err(err, limit=300):
    """Укладывает текст в лимит, не разрезая причину источника пополам."""
    s = " ".join(str(err or "").split())
    cap = max(40, int(limit))
    if len(s) <= cap:
        return s.rstrip("; ")
    out = ""
    for part in s.split("; "):
        cand = part if not out else out + "; " + part
        if len(cand) > cap:
            break
        out = cand
    if not out:
        out = s[:cap]
        if out.endswith(";"):
            out = out[:-1]
    return out.rstrip("; ")


def build_reply(ok, title="", err=""):
    if ok:
        return "Добавил в очередь: «%s» (готово к воспроизведению)" % title
    text = str(err or "")
    # Одиночная ошибка Youtube: полная подсказка. Сводка источников идёт
    # общим путём, чтобы были видны все проверенные источники.
    if text.startswith(AUTH_HINT):
        return fit_err("авторизация YouTube не прошла. " + AUTH_HINT, 300)
    return "Не поставил: " + fit_err(text, 300 - len("Не поставил: "))


def ensure_request_dirs():
    global _recent_requests
    for d in (REQ_DIR, RES_DIR):
        try:
            d.mkdir(parents=True, exist_ok=True)
            os.chmod(str(d), 0o771)
            try: shutil.chown(str(d), user="avoska", group="avoska")
            except OSError: pass
        except Exception as e:
            log("request dirs warn: " + str(e)[:100])
    try:
        _recent_requests = json.loads(
            DEDUP_FILE.read_text(encoding="utf-8"))
        if not isinstance(_recent_requests, dict):
            _recent_requests = {}
    except Exception:
        _recent_requests = {}


def request_key(uid, phrase, url):
    value = clean_request_text(str(phrase or url or "")).lower()[:160]
    return json.dumps([str(uid or 0), value], ensure_ascii=False)


def is_duplicate(uid, phrase, url):
    key = request_key(uid, phrase, url)
    now = time.time()
    for old, ts in list(_recent_requests.items()):
        if not isinstance(ts, (int, float)) or not now - DEDUP_WINDOW_SEC < ts <= now:
            del _recent_requests[old]
    if key in _recent_requests:
        return True
    _recent_requests[key] = now
    try:
        atomic_write(DEDUP_FILE, _recent_requests, mode=0o600)
    except OSError as exc:
        log("dedup write failed: " + str(exc)[:100])
    return False


def atomic_write(path, obj, mode=0o644, owner=("avoska", "avoska")):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    os.chmod(str(tmp), mode)
    if owner:
        try: shutil.chown(str(tmp), user=owner[0], group=owner[1])
        except OSError: pass
    os.replace(str(tmp), str(path))


def result_obj(ok, err="", rel="", phrase="", title="", extra=None,
               kind="", video_id=""):
    err = fit_err(err, 300)
    obj = {
        "id": str(_CURRENT_RID or ""),
        "ok": bool(ok),
        "err": err,
        "rel": str(rel or ""),
        "phrase": str(phrase or "")[:120],
        "reply": build_reply(ok, title, err),
    }
    if title:
        obj["title"] = title
    if kind:
        obj["kind"] = str(kind)
    if video_id:
        obj["video_id"] = str(video_id)
    if extra:
        obj.update(extra)
    return obj


def search_youtube(phrase, limit=12):
    """Ищет через SearXNG и возвращает список уникальных YouTube-ссылок.

    Приоритет: встроенный поиск YouTube -> категория видео -> общий поиск.
    Общий поиск часто пустой: внешние движки уходят в капчу или лимит.
    """
    import urllib.parse
    import urllib.request

    attempts = (
        {"q": phrase, "format": "json", "engines": "youtube"},
        {"q": phrase, "format": "json", "categories": "videos"},
        {"q": phrase, "format": "json", "engines": "youtube"},
        {"q": phrase + " youtube", "format": "json", "categories": "general"},
    )
    for attempt_no, params in enumerate(attempts):
        urls = []
        if attempt_no == 2:
            time.sleep(1)
        try:
            q = urllib.parse.urlencode(params)
            with urllib.request.urlopen(SEARX + "?" + q, timeout=15) as r:
                data = json.loads(r.read().decode("utf-8"))
            for hit in data.get("results", []):
                url = str(hit.get("url", ""))
                if not YOUTUBE_RE.search(url) or url in urls:
                    continue
                strict = phrase.endswith(VAGUE_SUFFIX) or phrase in VAGUE_TARGETS
                if strict and not search_title_ok(hit.get("title", ""), phrase):
                    log("youtube skip (подборка/не совпало): " +
                        str(hit.get("title", ""))[:80])
                    continue
                urls.append(url)
                if len(urls) >= limit:
                    break
            if urls:
                log("search ok: %d urls via %s" % (
                    len(urls), params.get("engines") or params.get("categories")))
                return urls
            unresp = data.get("unresponsive_engines") or []
            if unresp:
                log("search empty via %s: %s" % (
                    params.get("engines") or params.get("categories"),
                    str(unresp)[:120]))
        except _RequestDeadlineExceeded:  # только дедлайн заявки, не сеть
            raise
        except Exception as e:
            log("search failed via %s: %s" % (
                params.get("engines") or params.get("categories"), str(e)[:100]))
    return []


def search_soundcloud(phrase, limit=3):
    """Ищет треки на SoundCloud, отбрасывая несовпадающие по названию."""
    import unicodedata
    def norm(s):
        s = unicodedata.normalize("NFKC", str(s or "")).lower().replace("ё", "е")
        return " ".join(re.sub(r"[^\w]+", " ", s).split())
    want = norm(phrase)
    urls = []
    try:
        cmd = YTDLP_BASE + ["--simulate", "--print",
                            "%(webpage_url)s|%(title)s",
                            "scsearch%d:%s" % (limit, phrase)]
        p = subprocess.run(cmd, env=YTDLP_ENV, capture_output=True, text=True, timeout=90)
        for line in (p.stdout or "").splitlines():
            if "|" not in line:
                continue
            url, title = line.split("|", 1)
            url = url.strip()
            got = norm(title)
            if not url.startswith("https://soundcloud.com/") or url in urls:
                continue
            # Отбрасываем альбомы и явно не те версии.
            low = got
            if any(w in low for w in ("full album", "fullalbum", "альбом",
                                       "complete album")):
                log("soundcloud skip (альбом): " + title[:80])
                continue
            # Достаточно ключевого слова (последнего значащего) плюс
            # совпадение цифр, если они есть в запросе.
            # Ищем по любому значащему слову: автор может быть и впереди,
            # и после названия — порядок не важен.
            words = [x for x in want.split() if len(x) > 2]
            if words and not any(w in low for w in words):
                log("soundcloud skip (не совпало): " + title[:80])
                continue
            pnums = re.findall(r"\d+", want)
            tnums = re.findall(r"\d+", low)
            if pnums and not all(n in tnums for n in pnums):
                log("soundcloud skip (другая цифра): " + title[:80])
                continue
            urls.append(url)
        if urls:
            log("search ok: %d urls via soundcloud" % len(urls))
    except _RequestDeadlineExceeded:  # только дедлайн заявки, не сеть
        raise
    except Exception as e:
        log("soundcloud search failed: " + str(e)[:120])
    return urls


def search_videos_domain(phrase, domain, limit=4):
    """Ищет ссылки нужного домена через SearXNG (два прохода + фильтр названия)."""
    urls = []
    domain_base = domain.split("/", 1)[0].lower()
    path_part = domain.split("/", 1)[1] if "/" in domain else ""
    suffix = "/" + path_part if path_part else ""
    want = norm(phrase)
    words = [x for x in want.split() if len(x) > 2]
    attempts = (
        {"q": phrase, "format": "json", "categories": "videos"},
        {"q": phrase + " site:" + domain, "format": "json",
         "categories": "general"},
    )
    for params in attempts:
        if len(urls) >= limit:
            break
        try:
            q = urllib.parse.urlencode(params)
            with urllib.request.urlopen(SEARX + "?" + q, timeout=20) as r:
                data = json.loads(r.read().decode("utf-8"))
            for hit in data.get("results", []):
                url = str(hit.get("url", ""))
                parsed = urllib.parse.urlparse(url)
                host = parsed.netloc.lower().split(":", 1)[0]
                # Точный хост или поддомен; для домена без точки (peertube)
                # допустим хост, содержащий его имя (peerTube-инстансы).
                host_ok = (host == domain_base or
                           host.endswith("." + domain_base) or
                           ("." not in domain_base and domain_base in host))
                if not host_ok:
                    continue
                if suffix and not parsed.path.startswith(suffix):
                    continue
                title = norm(hit.get("title", ""))
                if not title or (words and not any(w in title for w in words)):
                    continue
                if url in urls:
                    continue
                urls.append(url)
                if len(urls) >= limit:
                    break
        except _RequestDeadlineExceeded:  # только дедлайн заявки, не сеть
            raise
        except Exception as e:
            log("search %s failed: %s" % (domain, str(e)[:100]))
    if urls:
        log("search ok: %d urls via %s" % (len(urls), domain))
    return urls


def search_audius(phrase, limit=4):
    """Официальный поиск Audius (без ключа): строгое совпадение title + artist."""
    urls = []
    want = norm(phrase)
    words = [w for w in want.split() if len(w) > 2]
    queries = [str(phrase or "").strip()]
    no_dash = re.sub(r"\s*[-–—]\s*", " ", queries[0]).strip()
    if no_dash and no_dash != queries[0]:
        queries.append(no_dash)

    for q in queries:
        if len(urls) >= limit:
            break
        if not q:
            continue
        try:
            params = urllib.parse.urlencode(
                {"query": q, "limit": max(int(limit) * 5, 20)})
            req = urllib.request.Request(
                "https://api.audius.co/v1/tracks/search?" + params,
                headers={
                    "User-Agent": "Mozilla/5.0",
                    "Origin": "https://audius.co",
                    "Referer": "https://audius.co/",
                },
            )
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read().decode("utf-8"))
            for track in data.get("data", []) or []:
                if not isinstance(track, dict):
                    continue
                title = str(track.get("title") or "")
                artist = str((track.get("user") or {}).get("name") or "")
                combined = norm(title + " " + artist)
                if not combined:
                    continue
                if MIX_TITLE_RE.search(combined):
                    log("audius skip (микс): " + title[:80])
                    continue
                if COVER_REMIX_RE.search(combined):
                    log("audius skip (кавер/ремикс): " + title[:80])
                    continue
                try:
                    duration = float(track.get("duration") or 0)
                except (TypeError, ValueError):
                    duration = 0.0
                if duration > 600:
                    log("audius skip (длинный): %s (%d sec)" % (
                        title[:80], int(duration)))
                    continue
                if words and not all(w in combined for w in words):
                    log("audius skip (не совпало): " + title[:80])
                    continue
                permalink = str(track.get("permalink") or "")
                if not permalink.startswith("/"):
                    continue
                url = "https://audius.co" + permalink
                if url in urls:
                    continue
                urls.append(url)
                if len(urls) >= limit:
                    break
        except _RequestDeadlineExceeded:  # только дедлайн заявки, не сеть
            raise
        except Exception as e:
            log("audius search failed: " + str(e)[:100])
    if urls:
        log("search ok: %d urls via audius" % len(urls))
    return urls


def search_bandcamp(phrase, limit=4):
    """Строгий поиск Bandcamp через SearXNG: только /track/, все слова в title."""
    urls = []
    want = norm(phrase)
    words = [w for w in want.split() if len(w) > 2]
    attempts = (
        {"q": phrase, "format": "json", "categories": "videos"},
        {"q": phrase + " site:bandcamp.com", "format": "json",
         "categories": "general"},
    )
    for params in attempts:
        if len(urls) >= limit:
            break
        try:
            q = urllib.parse.urlencode(params)
            with urllib.request.urlopen(SEARX + "?" + q, timeout=20) as r:
                data = json.loads(r.read().decode("utf-8"))
            for hit in data.get("results", []) or []:
                url = str(hit.get("url") or "")
                parsed = urllib.parse.urlparse(url)
                host = parsed.netloc.lower().split(":", 1)[0]
                if not (host == "bandcamp.com" or
                        host.endswith(".bandcamp.com")):
                    continue
                if not parsed.path.startswith("/track/"):
                    continue
                title = norm(hit.get("title", ""))
                if not title:
                    continue
                if words and not all(w in title for w in words):
                    log("bandcamp skip (не совпало): " + title[:80])
                    continue
                if url in urls:
                    continue
                urls.append(url)
                if len(urls) >= limit:
                    break
        except _RequestDeadlineExceeded:  # только дедлайн заявки, не сеть
            raise
        except Exception as e:
            log("bandcamp search failed: " + str(e)[:100])
    if urls:
        log("search ok: %d urls via bandcamp" % len(urls))
    return urls


def http_json(url, timeout=20):
    headers = {"User-Agent": "Mozilla/5.0 (compatible; radio-dispatch/1.0)"}
    try:
        p = subprocess.run(
            ["curl", "-fsSL", "-H", "User-Agent: " + headers["User-Agent"], url],
            capture_output=True, text=True, timeout=timeout,
        )
        if p.returncode == 0 and p.stdout:
            return json.loads(p.stdout)
    except _RequestDeadlineExceeded:  # только дедлайн заявки, не сеть
        raise
    except Exception as e:
        log("http_json curl failed: " + str(e)[:100])
    try:
        import requests
        r = requests.get(url, headers=headers, timeout=timeout)
        r.raise_for_status()
        return r.json()
    except ImportError:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", errors="replace"))


def search_openverse(phrase, limit=4):
    """Легальные CC/PD-треки через Openverse, коммерчески допустимые."""
    urls = []
    want = norm(phrase)
    words = [w for w in want.split() if len(w) > 2]
    params = urllib.parse.urlencode({
        "q": phrase, "category": "music", "page_size": max(limit * 5, 20),
        "license_type": "commercial",
    })
    try:
        data = http_json("https://api.openverse.org/v1/audio/?" + params)
    except _RequestDeadlineExceeded:  # только дедлайн заявки, не сеть
        raise
    except Exception as e:
        log("openverse search failed: " + str(e)[:100])
        return urls
    for track in data.get("results", []) or []:
        if not isinstance(track, dict):
            continue
        title = norm(track.get("title") or "")
        artist = norm((track.get("creator") or ""))
        combined = norm(title + " " + artist)
        if not title or not combined:
            continue
        if BAD_TRACK_RE.search(combined) or MIX_TITLE_RE.search(combined) or COVER_REMIX_RE.search(combined):
            log("openverse skip (микс/кавер): " + title[:80])
            continue
        try:
            duration = float(track.get("duration") or 0) / 1000
        except (TypeError, ValueError):
            duration = 0.0
        if duration and (duration < MIN_TRACK_SEC or duration > MAX_TRACK_SEC):
            log("openverse skip (длительность): %s (%.0f sec)" % (title[:80], duration))
            continue
        if words and not all(w in combined for w in words):
            log("openverse skip (не совпало): " + title[:80])
            continue
        url = str(track.get("foreign_landing_url") or track.get("url") or "")
        if not re.match(r"^https?://", url) or url in urls:
            continue
        urls.append(url)
        if len(urls) >= limit:
            break
    if urls:
        log("search ok: %d urls via openverse" % len(urls))
    return urls


def search_ccmixter(phrase, limit=4):
    """Полные CC-миксы с ccMixter, без стемов и подборок."""
    urls = []
    want = norm(phrase)
    words = [w for w in want.split() if len(w) > 2]
    params = urllib.parse.urlencode({"f": "json", "limit": 20, "any": phrase})
    try:
        data = http_json("https://ccmixter.org/api/query?" + params)
    except _RequestDeadlineExceeded:  # только дедлайн заявки, не сеть
        raise
    except Exception as e:
        log("ccmixter search failed: " + str(e)[:100])
        return urls
    for item in data or []:
        if not isinstance(item, dict):
            continue
        title = norm(item.get("upload_name") or "")
        artist = norm(item.get("user_real_name") or "")
        combined = norm(title + " " + artist)
        if not title or not combined:
            continue
        if BAD_TRACK_RE.search(combined) or MIX_TITLE_RE.search(combined) or COVER_REMIX_RE.search(combined):
            log("ccmixter skip (микс/кавер): " + title[:80])
            continue
        if words and not all(w in combined for w in words):
            log("ccmixter skip (не совпало): " + title[:80])
            continue
        for f in item.get("files", []) or []:
            if not isinstance(f, dict):
                continue
            if str(f.get("file_nicname") or "").lower() != "mp3":
                continue
            url = str(f.get("download_url") or "")
            if url.startswith("https://ccmixter.org/content/") and url not in urls:
                urls.append(url)
                break
        if len(urls) >= limit:
            break
    if urls:
        log("search ok: %d urls via ccmixter" % len(urls))
    return urls


def search_internet_archive(phrase, limit=4):
    """Прямые mp3/ogg из Internet Archive, в основном netlabels."""
    urls = []
    want = norm(phrase)
    words = [w for w in want.split() if len(w) > 2]
    params = urllib.parse.urlencode([
        ("q", "(title:(%s) AND mediatype:audio AND collection:netlabels)" % phrase),
        ("fl[]", "identifier"), ("fl[]", "title"),
        ("rows", max(limit * 5, 10)), ("page", 1), ("output", "json"),
    ])
    try:
        data = http_json("https://archive.org/advancedsearch.php?" + params)
    except _RequestDeadlineExceeded:  # только дедлайн заявки, не сеть
        raise
    except Exception as e:
        log("internet archive search failed: " + str(e)[:100])
        return urls
    for doc in data.get("response", {}).get("docs", []) or []:
        ident = str(doc.get("identifier") or "")
        title = norm(doc.get("title") or "")
        if not ident or not title:
            continue
        if BAD_TRACK_RE.search(title) or MIX_TITLE_RE.search(title):
            log("internet archive skip (подборка): " + title[:80])
            continue
        if words and not all(w in title for w in words):
            log("internet archive skip (не совпало): " + title[:80])
            continue
        try:
            meta = http_json("https://archive.org/metadata/" + urllib.parse.quote(ident, safe=""))
        except _RequestDeadlineExceeded:  # только дедлайн заявки, не сеть
            raise
        except Exception as e:
            log("internet archive metadata failed: " + str(e)[:100])
            continue
        for f in meta.get("files", []) or []:
            name = str(f.get("name") or "")
            fmt = str(f.get("format") or "")
            if not name.lower().endswith((".mp3", ".ogg", ".flac")):
                continue
            if fmt not in ("VBR MP3", "320Kbps MP3", "192Kbps MP3",
                            "Ogg Vorbis", "FLAC"):
                continue
            url = "https://archive.org/download/%s/%s" % (
                urllib.parse.quote(ident, safe=""), urllib.parse.quote(name))
            if url not in urls:
                urls.append(url)
                break
        if len(urls) >= limit:
            break
    if urls:
        log("search ok: %d urls via internet archive" % len(urls))
    return urls


def search_wikimedia(phrase, limit=4):
    """PD/CC-аудио из Wikimedia Commons."""
    urls = []
    want = norm(phrase)
    words = [w for w in want.split() if len(w) > 2]
    params = urllib.parse.urlencode({
        "action": "query", "format": "json", "generator": "search",
        "gsrsearch": phrase + " filetype:audio", "gsrnamespace": 6,
        "gsrlimit": max(limit * 5, 10), "iiprop": "url|size|mime|extmetadata",
        "prop": "imageinfo",
    })
    try:
        data = http_json("https://commons.wikimedia.org/w/api.php?" + params)
    except _RequestDeadlineExceeded:  # только дедлайн заявки, не сеть
        raise
    except Exception as e:
        log("wikimedia search failed: " + str(e)[:100])
        return urls
    for page in data.get("query", {}).get("pages", {}).values() or []:
        title = norm(page.get("title") or "")
        if not title:
            continue
        if BAD_TRACK_RE.search(title) or MIX_TITLE_RE.search(title):
            log("wikimedia skip (подборка): " + title[:80])
            continue
        if words and not all(w in title for w in words):
            log("wikimedia skip (не совпало): " + title[:80])
            continue
        for info in page.get("imageinfo", []) or []:
            mime = str(info.get("mime") or "")
            url = str(info.get("url") or "")
            if mime.startswith("audio/") and url.startswith("https://") and url not in urls:
                urls.append(url)
                break
        if len(urls) >= limit:
            break
    if urls:
        log("search ok: %d urls via wikimedia" % len(urls))
    return urls


NET_ERR_RE = re.compile(
    r"libcurl|could not resolve|connection|timed?\s?out|temporarily|"
    r"http error 5\d\d|curl 5",
    re.I,
)


def is_retryable(err):
    """Повтор только на сетевую ошибку; бот-проверка/куки не повторяются."""
    text = str(err or "")
    if AUTH_ERR_RE.search(text):
        return False
    return bool(NET_ERR_RE.search(text))


def download_with_retry(url):
    """Один повтор через 2 сек только на сетевую ошибку."""
    _check_deadline()
    path, err = download(url)
    if not err or not is_retryable(err):
        return path, err
    if _DEADLINE is not None and _monotonic() + 2 >= _DEADLINE:
        _kill_current_child()
        raise _deadline_error()
    time.sleep(2)
    _check_deadline()
    return download(url)


SOURCES = (
    ("youtube", lambda q, n: search_youtube(q, limit=n), 12),
    ("soundcloud", lambda q, n: search_soundcloud(q, limit=n), 4),
    ("bandcamp", lambda q, n: search_bandcamp(q, limit=n), 4),
    ("audius", lambda q, n: search_audius(q, limit=n), 4),
    ("openverse", lambda q, n: search_openverse(q, limit=n), 4),
    ("ccmixter", lambda q, n: search_ccmixter(q, limit=n), 4),
    ("internet archive", lambda q, n: search_internet_archive(q, limit=n), 4),
    ("wikimedia", lambda q, n: search_wikimedia(q, limit=n), 4),
    ("dailymotion.com", lambda q, n: search_videos_domain(q, "dailymotion.com", n), 4),
    ("rutube.ru", lambda q, n: search_videos_domain(q, "rutube.ru", n), 4),
    ("vk.com/video", lambda q, n: search_videos_domain(q, "vk.com/video", n), 4),
    ("rankett.net", lambda q, n: search_videos_domain(q, "rankett.net", n), 4),
    ("peertube", lambda q, n: search_videos_domain(q, "peertube", n), 4),
)


MAX_YOUTUBE_CANDIDATES = 4
MAX_SOURCE_CANDIDATES = 2


def candidate_limit(name, requested):
    """Ограничение кандидатов без изменения SOURCES и его порядка."""
    cap = MAX_YOUTUBE_CANDIDATES if name == "youtube" else MAX_SOURCE_CANDIDATES
    try:
        return max(1, min(int(requested), cap))
    except (TypeError, ValueError):
        return cap


def short_source_err(err):
    """Причину источника не обрезаем на середине подсказки."""
    text = str(err or "")
    return AUTH_HINT if AUTH_HINT in text else text[:80]


def fetch_from_sources(phrase):
    """Пробует все источники; возвращает (path, "") или ("", сводка ошибок)."""
    errors = []
    base = phrase.replace(VAGUE_SUFFIX, "").strip()
    for name, finder, limit in SOURCES:
        _check_deadline()
        q = phrase if name == "youtube" else base
        try:
            urls = finder(q, candidate_limit(name, limit)) or []
        except _RequestDeadlineExceeded:  # только дедлайн заявки, не сеть
            raise
        except Exception as e:
            log("source %s search failed: %s" % (name, str(e)[:100]))
            urls = []
        if not urls:
            log("source %s: нет ссылок" % name)
            continue
        last_err = ""
        _check_deadline()
        for n, found in enumerate(urls, 1):
            _check_deadline()
            log("try %d/%d [%s]: %s" % (n, len(urls), name, str(found)[:120]))
            path, err = download_with_retry(found)
            if not err:
                log("источник %s дал файл: %s" % (name, str(path)[:120]))
                return path, ""
            last_err = err
            log("download failed, trying next link")
        if last_err:
            errors.append("%s: %s" % (name, short_source_err(last_err)))
    summary = "; ".join(errors) if errors else "ссылка не найдена"
    return "", fit_err(summary, 300)


def yt_only_flags(url):
    """YouTube-specific yt-dlp flags; other sources get no foreign options."""
    try:
        host = (urllib.parse.urlparse(str(url or "")).hostname or "").lower()
    except Exception:
        return []
    if host not in ("youtube.com", "www.youtube.com", "m.youtube.com",
                    "youtu.be", "www.youtu.be"):
        return []
    return [
        "--proxy", "socks5://172.17.0.1:40000",
        "--impersonate", "firefox",
        "--js-runtimes", "deno:/opt/deno/deno",
        "--remote-components", "ejs:github",
        "--extractor-args", "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416",
    ]


def stream_candidate_playable(url):
    """Проверка доступности исходной ссылки без закачки и без сохранения URL.

    Использует yt-dlp --simulate: метаданные/формат проверяются, прямой
    stream-ссылки в очередь не пишутся и на диск ничего не сохраняется.
    """
    u = str(url or "").strip()
    if not re.match(r"^https?://", u, re.I):
        return False
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "-f", "140/bestaudio/best", "--no-playlist",
        "--simulate", "--skip-download",
        "--print", "%(id)s|%(duration)s",
    ] + yt_only_flags(u)
    cmd.append(u)
    try:
        p = subprocess.run(cmd, env=YTDLP_ENV, capture_output=True,
                           text=True, timeout=45)
    except Exception as exc:
        log("candidate probe failed %s: %s" % (u[:80], type(exc).__name__))
        return False
    if p.returncode != 0:
        err = " ".join((p.stderr or "").split())[-160:]
        log("candidate not playable %s: %s" % (u[:80], err))
        return False
    try:
        line = (p.stdout or "").strip().splitlines()[0]
        duration = float(line.split("|", 1)[1])
    except Exception:
        duration = 0.0
    if duration < 1.0:
        err = " ".join((p.stderr or "").split())[-160:]
        log("candidate has no audible duration %s: %s" % (u[:80], err))
        return False
    if duration > MAX_TRACK_SEC:
        log("candidate too long %s: %s" % (u[:80], duration))
        return False
    log("candidate playable %s" % u[:100])
    return True


def resolve_stream_from_sources(phrase):
    """Только поиск: первая подходящая исходная ссылка, без закачки.

    Возвращает (url, source_name, '') или ('', '', 'поиск: сводка').
    Ни download(), ни download_with_retry(), ни yt-dlp -J здесь не вызываются:
    прямую stream-ссылку фидер разрешит сам перед воспроизведением, поэтому
    в очередь уходит исходная ссылка найденного источника.
    Успех фиксируется на ПЕРВОЙ подходящей ссылке в порядке SOURCES.
    """
    errors = []
    base = phrase.replace(VAGUE_SUFFIX, "").strip()
    for name, finder, limit in SOURCES:
        _check_deadline()
        q = phrase if name == "youtube" else base
        try:
            urls = finder(q, candidate_limit(name, limit)) or []
        except _RequestDeadlineExceeded:  # только дедлайн заявки, не сеть
            raise
        except Exception as e:
            # Ошибка поиска источника — отдельная причина, не «закачка».
            log("source %s search failed: %s" % (name, str(e)[:100]))
            errors.append("%s: %s" % (name, short_source_err(e)))
            continue
        if not urls:
            log("source %s: нет ссылок" % name)
            continue
        for found in urls:
            u = str(found or "").strip()
            if not re.match(r"^https?://", u, re.I):
                continue
            if not stream_candidate_playable(u):
                continue
            log("источник %s дал доступную ссылку: %s" % (name, u[:120]))
            return u, name, ""
    summary = "; ".join(errors) if errors else "ссылка не найдена"
    return "", "", "поиск: " + fit_err(summary, 300)


def cookie_sources():
    """Только файл кук из расширения."""
    sources = []
    try:
        st = COOKIE_TXT.stat()
        if st.st_size > 0:
            sources.append("file:" + str(COOKIE_TXT))
            log("cookie priority 0: %s (%d bytes)" % (COOKIE_TXT, st.st_size))
    except OSError:
        pass
    # Браузерные профили на сервере пустые и только портят диагностику.
    return sources


def ensure_download_dir():
    YT_OUT.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(YT_OUT), 0o755)
    except OSError as e:
        log("chmod youtube dir warn: " + str(e)[:100])
    if not os.path.isdir(str(YT_OUT)) or not os.access(str(YT_OUT), os.W_OK):
        return "каталог %s недоступен для записи" % YT_OUT
    return ""


def check_audio_file(path):
    try:
        st = Path(path).stat()
    except OSError as e:
        return "файл недоступен: " + str(e)[:80]
    if not Path(path).is_file():
        return "файл не найден"
    if not os.access(str(path), os.R_OK):
        return "файл недоступен для чтения"
    return ""


def fix_audio_tags(path):
    """Заменяем битые ID3-теги на читаемое имя файла."""
    try:
        title = Path(path).stem.replace("_", " ")
        tmp = path.with_suffix(".tmp" + path.suffix)
        cmd = [
            "ffmpeg", "-v", "error", "-i", str(path), "-c", "copy",
            "-map_metadata", "-1", "-metadata", "title=" + title,
            "-y", str(tmp),
        ]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if p.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 1024:
            os.replace(str(tmp), str(path))
            log("audio tags fixed: " + title[:80])
        else:
            tmp.unlink(missing_ok=True)
            log("audio tags warn: " + (p.stderr or "")[:100])
    except Exception as e:
        log("audio tags failed: " + str(e)[:100])


def audio_duration(path):
    try:
        p = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "format=duration", "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=20,
        )
        return float((p.stdout or "0").strip())
    except Exception:
        return 0.0


def fix_audio_permissions(path):
    try:
        os.chmod(str(path), 0o644)
    except OSError as e:
        log("chmod audio warn: " + str(e)[:100])
    try:
        shutil.chown(str(path), user="hermes", group="liquidsoap")
    except OSError as e:
        log("chown audio warn: " + str(e)[:100])




def refresh_cookie_master():
    """Сохраняем обновлённые yt-dlp куки обратно в мастер-файл."""
    try:
        if not COOKIE_WORK.is_file() or COOKIE_WORK.stat().st_size < 100:
            return
        tmp = COOKIE_TXT.with_name(COOKIE_TXT.name + ".tmp")
        shutil.copyfile(COOKIE_WORK, tmp)
        os.chmod(str(tmp), 0o400)
        os.replace(str(tmp), str(COOKIE_TXT))
        log("cookie master refreshed: %d bytes" % COOKIE_TXT.stat().st_size)
    except Exception as e:
        log("cookie master refresh failed: " + str(e)[:120])


def cleanup_cookie_work():
    try:
        if COOKIE_WORK.exists():
            COOKIE_WORK.unlink()
    except OSError:
        pass

def download(url):
    """Скачивает аудио в /srv/radio/music/youtube, возвращает (path, err)."""
    derr = ensure_download_dir()
    if derr:
        return "", derr

    for old in list(YT_OUT.glob("*.part")) + list(YT_OUT.glob("*.ytdl")):
        try:
            old.unlink()
        except OSError:
            pass

    AUDIO_EXTS = (".mp3", ".m4a", ".webm", ".opus", ".ogg", ".wav", ".flac")
    before = {str(p) for p in YT_OUT.iterdir()
              if p.is_file() and p.suffix.lower() in AUDIO_EXTS}
    tag = time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:4]
    out = str(YT_OUT / "%(title)s.%(ext)s")
    last_err = ""

    for cookie in cookie_sources():
        _check_deadline()
        if cookie.startswith("file:"):
            # yt-dlp перезаписывает cookie-файл и портит сессию. Даём ему
            # одноразовую копию, мастер-файл остаётся нетронутым.
            try:
                shutil.copyfile(COOKIE_TXT, COOKIE_WORK)
                os.chmod(str(COOKIE_WORK), 0o600)
                cookie_arg = str(COOKIE_WORK)
            except Exception as e:
                log("cookie copy failed: " + str(e)[:100])
                continue
            cmd = YTDLP_BASE + ["--cookies", cookie_arg, "-o", out, url]
        else:
            cmd = YTDLP_BASE + ["--cookies-from-browser", cookie, "-o", out, url]
        log("download: cookie=%s url=%s" % (cookie, url[:100]))
        started = time.time()
        global _CURRENT_CHILD
        p = subprocess.Popen(
            cmd, env=YTDLP_ENV, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, start_new_session=True,
        )
        _CURRENT_CHILD = p
        try:
            out, err = p.communicate()
        except BaseException:
            # Обязательно убиваем группу до очистки ссылки: иначе main()
            # не сможет найти зависший процесс по таймауту.
            _kill_current_child()
            raise
        finally:
            _CURRENT_CHILD = None

        combined = ((err or "") + "\n" + (out or "")).strip()
        if p.returncode == 0:
            # Не перезаписываем мастер: yt-dlp портит сессию в рабочей копии.
            cleanup_cookie_work()
            new_files = [
                p for p in YT_OUT.iterdir()
                if p.is_file() and p.suffix.lower() in AUDIO_EXTS
                and str(p) not in before and p.stat().st_mtime >= started - 2
            ]
            if not new_files:
                new_files = [
                    p for p in YT_OUT.iterdir()
                    if p.is_file() and p.suffix.lower() in AUDIO_EXTS
                    and p.stat().st_mtime >= started - 2
                ]
            if not new_files:
                # Повторный заказ: yt-dlp видит файл и не перезаписывает его.
                # Берём путь из his stdout — он печатается и для существующего файла.
                for line in reversed((out or "").splitlines()):
                    cand = Path(line.strip())
                    if cand.is_file() and cand.suffix.lower() in AUDIO_EXTS:
                        new_files = [cand]
                        log("already downloaded, reuse: " + str(cand))
                        break
            if not new_files:
                return "", "аудиофайл не создан"

            target = max(new_files, key=lambda x: x.stat().st_mtime)
            ferr = check_audio_file(target)
            if ferr:
                return "", ferr
            dur = audio_duration(target)
            if dur > MAX_TRACK_SEC:
                log("too long, skip: %s (%.0f sec)" % (target.name[:80], dur))
                try: target.unlink()
                except OSError: pass
                return "", "слишком длинный трек: %d мин" % int(dur / 60)
            if dur and dur < MIN_TRACK_SEC:
                log("too short, skip preview/clip: %s (%.1f sec)" % (
                    target.name[:80], dur))
                try: target.unlink()
                except OSError: pass
                return "", ("источник дал слишком короткий фрагмент: "
                            "%d сек, пробую другой" % int(dur))
            fix_audio_tags(target)
            _loud_ok, _loud_msg = normalize_audio(target)
            log(_loud_msg)
            fix_audio_permissions(target)
            log("downloaded: %s (%d bytes)" % (target, target.stat().st_size))
            return str(target), ""

        cleanup_cookie_work()
        last_err = combined[-300:] or ("exit=%d" % p.returncode)
        if AUTH_ERR_RE.search(combined):
            log("auth failure with %s: %s" % (cookie, last_err[-160:]))
            continue
        log("download failed with %s: %s" % (cookie, last_err[-160:]))
        return "", last_err

    return "", AUTH_HINT + " (" + last_err[-120:] + ")"


def validate(path):
    """Пропускает только файлы внутри эфирного дерева и библиотеки."""
    if not within(path, AIR_ROOT):
        return "путь вне /srv/radio/music"

    yt_root = YT_OUT.resolve()
    if within(path, yt_root):
        target = Path(path)
    else:
        if not path.is_symlink():
            return "не симлинк в эфирном дереве"
        try:
            target = path.resolve(strict=True)
        except OSError:
            return "битая симлинка"

    if not within(target, SOURCE_ROOT) and not within(target, yt_root):
        return "цель вне библиотеки"
    if target.suffix.lower() not in (".wav", ".mp3", ".ogg", ".flac",
                                     ".m4a", ".webm", ".opus"):
        return "не аудио-файл"

    ferr = check_audio_file(target)
    return ferr


def socket_cmd(line):
    """Отправляет команду в control socket Liquidsoap."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5)
    s.connect(str(SOCK))
    s.sendall((line + "\n").encode())
    out = b""
    try:
        # Первый recv использует уже установленный settimeout(5).
        b = s.recv(65536)
        if b:
            out += b
            # Конец ответа не имеет маркера, досушиваем остаток коротким
            # таймаутом; тишина — нормальное завершение.
            s.settimeout(0.2)
            while True:
                b = s.recv(65536)
                if not b:
                    break
                out += b
    except (socket.timeout, BlockingIOError, ConnectionResetError):
        pass
    s.close()
    return out.decode(errors="replace").strip()


def write_result(obj, rid=""):
    """Один и тот же rid даёт ровно один результат, даже при гонке таймера."""
    global _WRITTEN_RESULTS, _PER_RID_WRITTEN
    rid = str(rid or (obj or {}).get("id") or "")
    keys = ()
    per_rid_path = None
    if rid:
        per_rid_path = RES_DIR / (str(rid) + ".json")
        keys = (rid, str(per_rid_path))
        if any(k in _WRITTEN_RESULTS for k in keys):
            log("result already written: " + rid[:40])
            return False
    # Помечаем rid записанным только после успеха ОБОИХ файлов: прерванная
    # посреди записи заявка должна иметь возможность дописать общий result.
    if per_rid_path is not None:
        ensure_request_dirs()
        key = str(per_rid_path)
        if key not in _PER_RID_WRITTEN:
            atomic_write(per_rid_path, obj, 0o644)
            _PER_RID_WRITTEN.add(key)
    atomic_write(RES_FILE, obj, 0o644)
    if rid:
        _WRITTEN_RESULTS.update(keys)
    log("result: " + json.dumps(obj, ensure_ascii=False)[:240])
    return True


def queue_load():
    try:
        d = json.loads(QUEUE_FILE.read_text(encoding="utf-8"))
        if isinstance(d, dict) and isinstance(d.get("items"), list):
            return d
    except Exception:
        pass
    return {"version": 1, "items": []}


def queue_save(d):
    QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = QUEUE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(str(tmp), 0o644)
    try:
        shutil.chown(str(tmp), user="hermes", group="liquidsoap")
    except OSError as e:
        log("queue chown warn: " + str(e)[:100])
    os.replace(str(tmp), str(QUEUE_FILE))


def queue_identity(uri):
    s = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", str(uri or "").strip())
    s = re.sub(r"(?:_\d{1,2}|\.loudnorm)$", "", s, flags=re.I)
    return re.sub(r"[\W_]+", " ", s.lower()).strip()


def queue_add_log(uri, ident, request_id, source, res):
    try:
        p = QUEUE_ADD_LOG
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "request_id": str(request_id or ""),
                "source": str(source or "radio-dispatch"),
                "uri": str(uri or "")[:300],
                "identity": str(ident or ""),
                "id": str(res.get("id") or ""),
                "duplicate": bool(res.get("duplicate")),
                "ok": bool(res.get("ok")),
            }, ensure_ascii=False) + "\n")
    except Exception:
        pass


def queue_add(uri, title="", request_id="", source="radio-dispatch",
              kind="", video_id="", artist="", requester_uid=0, origin="chat",
              announcement_name=""):
    """Добавляет заявку в формате dj_q_add из homepage.py.

    Старый вызов (uri, title, request_id, source) работает как раньше.
    kind='youtube' — в очередь идёт исходная ссылка без закачки; identity
    строится по video_id, если он известен. Прямая stream-ссылка не пишется.
    """
    uri = str(uri or "").strip()
    if len(uri) < 1 or len(uri) > 4096:
        res = {"ok": False, "err": "пустая или слишком длинная ссылка"}
        queue_add_log(uri, "", request_id, source, res)
        return res
    rid = str(request_id or "").strip()
    kind = str(kind or "").strip().lower()
    video_id = str(video_id or "").strip()
    is_youtube = kind == "youtube"
    ident = "youtube:" + video_id if is_youtube and video_id else queue_identity(uri)
    fp = QUEUE_LOCK.open("a+")
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
        d = queue_load()
        for it in d.get("items", []):
            if rid and str(it.get("request_id") or "") == rid:
                res = {"ok": True, "id": str(it.get("id", "")),
                       "duplicate": True, "duplicate_reason": "request_id"}
                queue_add_log(uri, ident, request_id, source, res)
                return res
            existing = str(it.get("identity") or queue_identity(it.get("uri", "")))
            st = str(it.get("state") or "")
            same_video = is_youtube and video_id and it.get("video_id") == video_id
            if (same_video or existing == ident) and st in (
                    "pending", "claiming", "handing", "handing_unknown", "playing"):
                res = {"ok": True, "id": str(it.get("id", "")),
                       "duplicate": True, "duplicate_reason": "identity"}
                queue_add_log(uri, ident, request_id, source, res)
                return res
        item = {
            "id": "DJ-" + uuid.uuid4().hex[:12],
            "uri": uri,
            "title": str(title or Path(uri).name)[:120],
            "request_id": rid,
            "identity": ident,
            "state": "pending",
            "rid": "",
            "error": "",
            "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "updated": "",
        }
        if origin == "pult":
            item["origin"] = "pult"
        elif requester_uid:
            item["requester_uid"] = str(requester_uid)
            if announcement_name and is_youtube and origin == "chat":
                item["announcement_name"] = announcement_name
        if is_youtube:
            item["kind"] = "youtube"
            item["video_id"] = video_id
            if artist:
                item["artist"] = str(artist)[:120]
            # uri — исходная ссылка YouTube; stream URL сознательно не пишем.
        d["items"].append(item)
        queue_save(d)
        res = {"ok": True, "id": item["id"]}
        queue_add_log(uri, ident, request_id, source, res)
        return res
    except Exception as e:
        res = {"ok": False, "err": str(e)[:160]}
        queue_add_log(uri, ident, request_id, source, res)
        return res
    finally:
        fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        fp.close()


def pending_queue_count():
    return sum(
        1 for i in queue_load()["items"] if i.get("state") == "pending"
    )


def update_queue_counter():
    try:
        QUEUE_FILE_OUT.write_text(
            "в очереди: " + str(pending_queue_count()), encoding="utf-8"
        )
    except Exception as e:
        log("queue counter warn: " + str(e)[:100])


def read_request_files():
    ensure_request_dirs()
    out = []
    for p in sorted(REQ_DIR.glob("*.json"), key=lambda x: x.name):
        try:
            req = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(req, dict):
                out.append((p, req))
        except Exception:
            try: p.unlink()
            except OSError: pass
    if REQ_FILE.is_file():
        try:
            req = json.loads(REQ_FILE.read_text(encoding="utf-8"))
            if isinstance(req, dict):
                rid = str(req.get("id") or ("legacy_" + str(int(time.time() * 1000))))
                p = REQ_DIR / (rid + ".json")
                atomic_write(p, req)
                out.append((p, req))
        except Exception: pass
        REQ_FILE.unlink(missing_ok=True)
    return out


def process_one(req, rid):
    global _CURRENT_RID, _DEADLINE
    _CURRENT_RID = str(rid or "")
    # Один дедлайн на всю заявку: все источники, ссылки и повторы.
    _DEADLINE = _monotonic() + REQ_TIMEOUT_SEC
    _check_deadline()
    uid = req.get("uid") or 0
    phrase = str(req.get("phrase") or "")
    url = str(req.get("url") or "")
    if not req.get("skip") and is_duplicate(uid, phrase, url or req.get("rel")):
        write_result(result_obj(
            False, err="дубль заявки: повтори через 10 секунд",
            phrase=phrase[:120],
        ), rid)
        return 0

    owner = {"requester_uid": uid, "origin": req.get("origin", "chat")}
    if (QUEUE_DIR / "announce_requests.json").is_file():
        import radio_announcements as speech
        if speech.enabled(QUEUE_DIR):
            owner["announcement_name"] = speech.public_name(req)
    target_hint = {
        k: req.get(k)
        for k in ("uid", "nick", "priv", "quote", "chat_id")
        if req.get(k) is not None
    }

    # Skip не трогаем: команда остаётся прежней.
    if req.get("skip"):
        resp = socket_cmd("djs.skip")
        first = resp.splitlines()[0] if resp else ""
        ok = first.startswith("OK skip")
        err = "" if ok else (
            "команда не подтверждена: " + (first or "пустой ответ")
        )[:160]
        write_result(result_obj(
            ok, err=err, rel="skip", extra=target_hint,
        ), rid)
        return 0

    phrase = clean_request_text(req.get("phrase", ""))
    display_phrase = phrase.replace(VAGUE_SUFFIX, "").strip()
    url = extract_youtube_url(req.get("url", "")) or extract_youtube_url(phrase)
    rel = str(req.get("rel", "")).strip()

    downloaded_path = ""
    if url:
        # Явная YouTube-ссылка: проверяем доступность аудио ДО постановки
        # в очередь (yt-dlp --simulate, без закачки). YouTube сейчас массово
        # режет извлечение bot-check'ом: заявка часами висела «ждёт
        # обработки», а падала уже на воспроизведении. Честный отказ сразу,
        # с подсказкой рабочих источников.
        log("direct youtube url: " + url[:120])
        if not stream_candidate_playable(url):
            log("direct youtube rejected (bot-check/unavailable): " + url[:120])
            write_result(result_obj(
                ok=False,
                err="ютуб сейчас не отдаёт аудио (антибот-блокировка); "
                    "дай ссылку с rutube/peertube или название текстом",
                title="YouTube"),
                rid)
            return
        m = YOUTUBE_RE.search(url)
        video_id = m.group(1) if m else ""
        yt_title = str(req.get("title") or "").strip()
        yt_artist = str(req.get("artist") or "").strip()
        display_title = " — ".join(x for x in (yt_artist, yt_title) if x)
        if not display_title:
            # Без title/artist build_reply давал бы «Добавил в очередь: «»».
            display_title = ("YouTube " + video_id) if video_id else url
        added = queue_add(
            url,
            display_title,
            request_id=rid,
            source="radio-dispatch",
            **owner,
            kind="youtube",
            video_id=video_id,
            artist=yt_artist,
        ) or {}
        queue_id = str(added.get("id") or "").strip()
        ok = bool(added.get("ok")) and bool(queue_id)
        if ok:
            update_queue_counter()
        err = "" if ok else (str(added.get("err") or "") or
                            "очередь не подтвердила номер заявки")
        extra = {
            "kind": "youtube",
            "video_id": video_id,
            "queue_id": queue_id,
            "uri": url,
        }
        extra.update(target_hint)
        write_result(result_obj(
            ok,
            err=err[:200],
            rel="",
            phrase=display_phrase,
            title=display_title,
            extra=extra,
        ), rid)
        log("queued youtube=%s video_id=%s queue_id=%s" % (
            ok, video_id, queue_id))
        return 0
    elif rel:
        # Уже существующий файл из эфирного дерева.
        log("local rel: " + rel[:120])
    elif phrase:
        # Текстовая заявка: ТОЛЬКО поиск исходной ссылки, без закачки.
        # Прямую stream-ссылку фидер разрешит перед воспроизведением, поэтому
        # в очередь уходит исходная ссылка и video_id — как для явной ссылки.
        stream_url, source_name, err = resolve_stream_from_sources(phrase)
        if err:
            # Ошибка поиска — отдельный класс причины, никогда не «закачка».
            write_result(result_obj(
                False, err=err, phrase=display_phrase,
                extra=target_hint,
            ), rid)
            return 0
        m = YOUTUBE_RE.search(stream_url)
        video_id = m.group(1) if m else ""
        added = queue_add(
            stream_url,
            display_phrase,
            request_id=rid,
            source="radio-dispatch",
            **owner,
            kind="youtube",
            video_id=video_id,
        ) or {}
        queue_id = str(added.get("id") or "").strip()
        ok = bool(added.get("ok")) and bool(queue_id)
        if ok:
            update_queue_counter()
        err = "" if ok else (str(added.get("err") or "") or
                            "очередь не подтвердила номер заявки")
        extra = {
            "kind": "youtube",
            "source": source_name,
            "uri": stream_url,
            "queue_id": queue_id,
        }
        extra.update(target_hint)
        write_result(result_obj(
            ok,
            err=err[:200],
            rel="",
            phrase=display_phrase,
            title=display_phrase,
            extra=extra,
        ), rid)
        log("queued phrase=%s source=%s video_id=%s queue_id=%s" % (
            ok, source_name, video_id, queue_id))
        return 0
    else:
        write_result(result_obj(False, err="пустая заявка", extra=target_hint), rid)
        return 0

    cand = AIR_ROOT / rel
    verr = validate(cand)
    if verr:
        write_result(result_obj(
            False, err=verr, rel=rel, phrase=display_phrase, extra=target_hint,
        ), rid)
        return 0

    title = title_from_path(cand)
    added = queue_add(str(cand), title, request_id=rid, source="radio-dispatch", **owner) or {}
    queue_id = str(added.get("id") or "").strip()
    # Успех объявляем только при ok=true И реальном подтверждённом queue_id.
    ok = bool(added.get("ok")) and bool(queue_id)
    if ok:
        update_queue_counter()
    err = "" if ok else (str(added.get("err") or "") or
                         "очередь не подтвердила номер заявки")

    extra = {
        "uri": str(cand),
        "queue_id": queue_id,
    }
    extra.update(target_hint)

    write_result(result_obj(
        ok,
        err=err[:200],
        rel=rel,
        phrase=display_phrase,
        title=title,
        extra=extra,
    ), rid)
    log("queued=%s title=%s uri=%s" % (ok, title, cand))
    return 0


def _alarm_handler(signum, frame):
    raise _RequestDeadlineExceeded("таймаут заявки")


def _kill_current_child():
    """Завершить yt-dlp и всю его процессную группу (TERM, затем KILL)."""
    p = _CURRENT_CHILD
    if p is None:
        return
    try:
        pgid = os.getpgid(p.pid)
    except Exception:
        pgid = None
    if pgid is not None:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except Exception:
            try: p.terminate()
            except Exception: pass
    else:
        try: p.terminate()
        except Exception: pass
    try:
        p.wait(timeout=2)
    except Exception:
        pass
    # Дети могут игнорировать SIGTERM: добиваем всю группу принудительно.
    if pgid is not None:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except Exception:
            pass
    try:
        if p.poll() is None:
            p.kill()
    except Exception:
        pass


def main():
    global _CURRENT_RID, _CURRENT_CHILD, _DEADLINE
    ensure_request_dirs()
    signal.signal(signal.SIGALRM, _alarm_handler)
    lock_path = LOCK_FILE
    try:
        fp = lock_path.open("a+")
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        return 0
    try:
        seen_rids = set()
        while True:
            items = read_request_files()
            if not items:
                break
            # Приоритет до поиска. Стабильная сортировка сохраняет FIFO
            # внутри каждого источника, команда skip не ждёт поиска.
            items.sort(key=lambda pair: (not pair[1].get("skip"),
                                         pair[1].get("origin") != "pult"))
            for path, req in items:
                rid = str(req.get("id") or path.stem)
                try: path.unlink()
                except OSError: pass
                if rid in seen_rids:
                    log("уже обработано: " + rid[:40])
                    continue
                seen_rids.add(rid)
                _CURRENT_RID = rid
                try:
                    signal.setitimer(signal.ITIMER_REAL, REQ_TIMEOUT_SEC)
                    process_one(req, rid)
                except _RequestDeadlineExceeded:
                    _kill_current_child()
                    log("request timeout: " + rid[:40])
                    write_result(result_obj(
                        False, err="таймаут заявки: больше %d сек (%d мин)" % (
                            REQ_TIMEOUT_SEC, REQ_TIMEOUT_SEC // 60),
                        phrase=str(req.get("phrase") or "")[:120],
                    ), rid)
                except Exception as e:
                    log("request fatal: " + str(e)[:160])
                    write_result(result_obj(
                        False, err="ошибка диспетчера: " + str(e)[:120],
                        phrase=str(req.get("phrase") or "")[:120],
                    ), rid)
                finally:
                    signal.setitimer(signal.ITIMER_REAL, 0)
                    _DEADLINE = None
                    _CURRENT_CHILD = None
    finally:
        try: fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        except Exception: pass
        fp.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
