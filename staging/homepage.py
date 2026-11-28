#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Домашняя страница: ссылки на сервисы сервера + поиск + живой статус."""
import os
import sys
import socket
from pathlib import Path
import uuid
import fcntl
import threading

# ── порт открывается ДО тяжёлой инициализации ───────────────────────────
# Гонка при перезапуске страницы: пока грузится модуль и поднимается
# сервер (250–380 мс), порт 8090 ещё не слушает — nginx отдавал клиенту
# «502 Bad Gateway», и первый запрос после рестарта приходил оборванным.
#
# Лечится это двумя способами, по убыванию надёжности:
#   1. systemd отдаёт приложению готовый сокет (socket activation,
#      юнит homepage.socket): порт открыт ДО старта процесса, клиент
#      ждёт в очереди и получает целый ответ. Основной путь;
#   2. если сокета от systemd нет — приложение открывает порт само,
#      в самом начале модуля, до тяжёлой инициализации (запасной путь:
#      без него окно гонки ~250–380 мс, с ним ~80 мс).
#
# Ошибки запуска не маскируются: если модуль упадёт, процесс умрёт и
# порт закроется.
def _inherited_socket():
    """Сокет, переданный systemd (socket activation).

    systemd при старте сервиса отдаёт процессу listening-сокет как fd 3
    и выставляет LISTEN_FDS=1, LISTEN_PID=pid процесса."""
    try:
        n = int(os.environ.get("LISTEN_FDS", "0"))
        pid = int(os.environ.get("LISTEN_PID", "0"))
    except (TypeError, ValueError):
        return None
    if n < 1 or pid != os.getpid():
        return None
    try:
        return socket.socket(fileno=3)
    except OSError:
        return None


def _early_listen(argv):
    """Занять порт заранее. None — если не вышло, тогда обычный запуск."""
    s = _inherited_socket()
    if s is not None:
        return s
    host, port = "127.0.0.1", 8090
    try:
        for i, a in enumerate(argv):
            if a == "--host" and i + 1 < len(argv):
                host = argv[i + 1]
            elif a.startswith("--host="):
                host = a.split("=", 1)[1]
            elif a == "--port" and i + 1 < len(argv):
                port = int(argv[i + 1])
            elif a.startswith("--port="):
                port = int(a.split("=", 1)[1])
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((host, port))
        s.listen(128)
        return s
    except (OSError, ValueError):
        return None


_early_sock = _early_listen(sys.argv[1:]) if __name__ == "__main__" else None

import argparse
import base64
import calendar
import datetime
import difflib
import hashlib
import hmac
import json
import re
import subprocess
import time
from collections import deque
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

try:
    from ui_style import (UI_TOKENS_THEME_ALL, UI_TOKENS_DARK_ALL, UI_THEME_JS, UI_THEME_BTN)
except ImportError:  # модуль стиля не найден — страницы работают без темы
    UI_TOKENS_THEME_ALL = UI_TOKENS_DARK_ALL = UI_THEME_JS = UI_THEME_BTN = ""

try:
    from radio_loudness import normalize_audio
except Exception:
    def normalize_audio(path):
        return True, "нормализация недоступна: модуль не найден"

# Свой пароль главной страницы. FILEBOX_* остаются как fallback для старых
# env-файлов, где был только общий пароль на все сервисы.
STATUS_PASSWORD = (os.environ.get("HOMEPAGE_PASSWORD")
                    or os.environ.get("FILEBOX_PASSWORD", "")).strip()
STATUS_USER = (os.environ.get("HOMEPAGE_USER")
               or os.environ.get("FILEBOX_USER", "hermes")).strip()

# Порт -> (имя в карточке, короткое имя). Проверяется TCP-connect на localhost.
SERVICES = [
    (8100, "mail", "Почта"),
    (8093, "clipboard", "Буфер"),
    (8092, "fetcher", "Качалка"),
    (8081, "filebox", "Файлбокс"),
    (8444, "searxng", "SearXNG"),
    (8445, "wiki", "Вики-прокси"),
    (8091, "notes", "Заметки"),
    (8080, "calc", "Калькулятор+"),
    (4533, "music", "Музыка"),
    (3000, "gitea", "Gitea"),
    (8000, "radio", "Радио"),
    (80, "nginx", "Главная nginx"),
    (3010, "oneapi", "one-api шлюз"),
    (19999, "netdata", "Netdata"),
    (3001, "kuma", "Uptime Kuma"),
    (19374, "aimem", "ai-memory"),
    (49374, "opencode", "OpenCode"),
    (8222, "vaultwarden", "Пароли"),
    (8443, "xui", "VPN-панель"),
]

# key -> (иконка, название, url, описание). Порядок = порядок в SERVICES.
CARDS = [
    ("mail", "📧", "Почта", "https://mail.torsed.online/",
     "Свой почтовый сервер @torsed.online"),
    ("clipboard", "📋", "Буфер", "https://torsed.online/clipboard",
     "Обмен текстом ПК↔телефон"),
    ("fetcher", "📥", "Качалка", "https://torsed.online/fetcher",
     "Скачать файл по ссылке на сервер"),
    ("filebox", "📁", "Файлбокс", "https://filebox.torsed.online",
     "Файлы, загрузка, правка"),
    ("searxng", "🔍", "SearXNG", "https://search.torsed.online",
     "Приватный поиск"),
    ("wiki", "📚", "Вики-прокси", "https://torsed.online/wiki/",
     "Википедия без блокировок"),
    ("notes", "📝", "Заметки", "https://torsed.online/notes",
     "Блокнот ПК↔телефон"),
    ("calc", "🧮", "Калькулятор+", "https://torsed.online/calc",
     "Калькулятор, графики, химия"),
    ("music", "🎵", "Музыка", "https://music.torsed.online",
     "Стриминг своей музыки"),
    ("gitea", "📦", "Gitea", "https://torsed.online/gitea/",
     "Git-сервер: история кода"),
    ("avoska", "🦊", "Авоська", "https://torsed.online/bot",
     "Чат-бот на talk.grodno.by"),
    ("radio", "📻", "Радио", "https://torsed.online/listen",
     "Эфир talk.grodno.by — слушать онлайн"),
]

CARD_HTML = """<a class="card" href="{url}">
 <span class="icon">{icon}</span>
 <span class="head"><span class="dot pulse" id="dot-{key}"></span><b>{name}</b></span>
 <span>{desc}</span></a>"""

CARD_BLOCK = "\n".join(
    CARD_HTML.format(url=u, icon=i, name=n, desc=d, key=k) for k, i, n, u, d in CARDS
)

# --- Инфраструктура: то, что не видно глазами, но живёт на сервере ---
# Ссылки на 127.0.0.1 работают только при поднятом SSH-туннеле с ПК,
# поэтому у карточек туннельных сервисов есть кнопка «копировать команду».

INFRA_HTML = """<div class="card infra" {href}>
 <span class="icon">{icon}</span>
 <span class="head">{dot}<b>{name}</b></span>
 <span>{desc}</span>
{copy}</div>"""

INFRA_ITEMS = [
    # key, icon, name, url(или None), desc, ssh-форвард для кнопки копирования
    ("oneapi", "🚪", "one-api", "http://127.0.0.1:3010",
     "LLM-шлюз: единый вход к моделям, журнал расхода токенов. Админка: root, пароль на сервере в ~/.one-api.pass",
     "-L 3010:127.0.0.1:3010"),
    ("netdata", "📊", "Netdata", "http://127.0.0.1:19999",
     "Посекундный мониторинг: CPU, память, диски, сеть, сервисы. Аномалии подсвечивает ML",
     "-L 19999:127.0.0.1:19999"),
    ("kuma", "🔔", "Uptime Kuma", "http://127.0.0.1:3001",
     "Сторож сервисов: 16 мониторов, алерты в Telegram (бот Hermes). Админка: admin, пароль на сервере в ~/.uptime-kuma.pass",
     "-L 3001:127.0.0.1:3001"),
    ("aimem", "🧠", "ai-memory", None,
     "Общая память агентов (MCP :19374): OpenCode и Hermes на сервере уже подключены, ПК — через PC-Kit",
     "-L 19374:127.0.0.1:19374"),
    ("hermes", "🤖", "Hermes", None,
     "Агент с Telegram-шлюзом: бот на сервере, ходит в модели через one-api",
     None),
    ("opencode", "🌈", "OpenCode", None,
     "Фоновый сервис OpenCode (:49374) — сессии, MCP, агенты",
     None),
    ("vaultwarden", "🔐", "Vaultwarden", "https://127.0.0.1:8222",
     "Свой менеджер паролей (Bitwarden-совместимый): веб-хранилище, /admin — токен в apps/vaultwarden/secrets/admin_token. Самоподписанный серт — принять предупреждение браузера",
     "-L 8222:127.0.0.1:8222"),
    ("maint", "🛠", "Обслуживание", None,
     "Бэкапы ежедневно (homelab-backup, notes, avoska), etckeeper, certbot — TLS сам обновляется",
     None),
    ("xui", "🔒", "VPN (x-ui)", None,
     "xray-панель на :8443 — управление своим прокси",
     None),
]

def _infra_card(key, icon, name, url, desc, fwd):
    href = f'href="{url}" target="_blank" rel="noopener"' if url else ""
    dot = f'<span class="dot pulse" id="dot-{key}"></span>' if key != "maint" else ""
    if fwd:
        cmd = f"ssh -N {fwd} hermes@109.199.104.188"
        copy = ('<button class="tunnel" onclick="copyCmd(this)" '
                f'data-cmd="{cmd}">📋 туннель</button>')
    else:
        copy = ""
    return INFRA_HTML.format(key=key, icon=icon, name=name, desc=desc,
                             href=href, copy=copy, dot=dot)

INFRA_BLOCK = "\n".join(_infra_card(*item) for item in INFRA_ITEMS)

_status_cache = {"ts": 0.0, "data": {}}


def probe(port, timeout=0.35):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def get_status(force=False):
    """Статусы с кэшем на 15 секунд — иначе 9 коннектов на каждый запрос."""
    now = time.time()
    if not force and now - _status_cache["ts"] < 15:
        return _status_cache["data"]
    data = {key: probe(port) for port, key, _ in SERVICES}
    # Авоська — не порт: живость watcher'а проверяем отдельно, для точки в сетке.
    data["_avoska"] = bot_ok_for_grid()
    # Hermes-шлюз (Telegram) — тоже процесс, не порт: порт меняется от запуска.
    data["_hermes"] = bool(_pgrep(r"gateway run"))
    _status_cache["ts"] = now
    _status_cache["data"] = data
    return data


def sys_stats():
    """Память/диск/uptime/load из /proc — без единой внешней зависимости."""
    out = {}
    try:
        with open("/proc/meminfo") as f:
            info = {}
            for line in f:
                k, _, v = line.partition(":")
                info[k] = int(v.split()[0])
        total = info["MemTotal"]
        avail = info.get("MemAvailable", info.get("MemFree", 0))
        out["mem"] = round(100 * (1 - avail / total))
        with open("/proc/uptime") as f:
            sec = int(float(f.read().split()[0]))
        d, rem = divmod(sec, 86400)
        h, rem = divmod(rem, 3600)
        out["up"] = f"{d}д {h}ч" if d else f"{h}ч {rem // 60}м"
        out["load"] = os.getloadavg()[0].__round__(2)
    except (OSError, ValueError, IndexError):
        pass
    try:
        st = os.statvfs("/home")
        out["disk"] = round(100 * (1 - st.f_bavail / st.f_blocks))
    except OSError:
        pass
    return out


# ---------------------------------------------------------------- бот Авоська
# рантайм бота вынесен из share: filebox раздавал эту папку по своему паролю
BOT_DIR = os.environ.get("AVOSKA_DIR", "/var/lib/avoska")
BOT_LOG = os.path.join(BOT_DIR, "talk_bot.log")
PAUSE_FILE = os.path.join(BOT_DIR, "talk_pause")
NO_SEARCH_FILE = os.path.join(BOT_DIR, "talk_no_search")
# выключатели пересказа/шёпота/настроения/аналитики: тот же механизм
# «файл существует = выключено», что у поиска и картинок
NO_RECAP_FILE = os.path.join(BOT_DIR, "talk_no_recap")
NO_WHISPER_FILE = os.path.join(BOT_DIR, "talk_no_whisper")
NO_MOOD_FILE = os.path.join(BOT_DIR, "talk_no_mood")
NO_STATS_FILE = os.path.join(BOT_DIR, "talk_no_stats")
# качество ответов: голос+переспрос, смайл-шаблоны, щит реплик ко всем
NO_VOICE_FILE = os.path.join(BOT_DIR, "talk_no_voice")
NO_SMILE_FILE = os.path.join(BOT_DIR, "talk_no_smile")
NO_GUARD_FILE = os.path.join(BOT_DIR, "talk_no_guard")
# выключатель картинок: файл создаёт пульт на странице /bot
NO_IMAGES_FILE = os.path.join(BOT_DIR, "talk_no_images")
# выключатель личности: при наличии файла бот работает как прямой Gemini
# без образа Авоськи (поиск/картинки/цензура остаются на уровне кода)
NO_PERSONA_FILE = os.path.join(BOT_DIR, "talk_no_persona")
# память о собеседниках: заметки из разговора. Пульт пишет только очередь
# правок — сам файл принадлежит watcher'у (иначе гонка записи)
MEMORY_FILE = os.path.join(BOT_DIR, "talk_memory.json")
MEMORY_EDIT_FILE = os.path.join(BOT_DIR, "talk_memory_edit.json")
MEMORY_STATE_FILE = os.path.join(BOT_DIR, "talk_memory_state.json")
# самообучение: кандидаты уроков пишет watcher, решения принимает пульт
FEEDBACK_CANDIDATES_FILE = os.path.join(BOT_DIR, "talk_feedback_candidates.jsonl")
FEEDBACK_DECISIONS_FILE = os.path.join(BOT_DIR, "talk_feedback_decisions.jsonl")
PROACTIVE_FILE = os.path.join(BOT_DIR, "talk_proactive.json")
PROACTIVE_BLOCK_FILE = os.path.join(BOT_DIR, "talk_proactive_block.json")
NO_MEMORY_FILE = os.path.join(BOT_DIR, "talk_no_memory")
# настроение Авоськи: пульт пишет только очередь, watcher разбирает её в тике
MOOD_FILE = os.path.join(BOT_DIR, "talk_mood.json")
MOOD_EDIT_FILE = os.path.join(BOT_DIR, "talk_mood_edit.json")
MOOD_NAMES = {
    "calm": "спокойная", "prickly": "колючая", "cheerful": "весёлая",
    "bored": "скучающая", "curious": "заинтересованная",
}
# аватар Авоськи: раздаётся без пароля на /avoska.jpg — бот показывает его
# в чате ссылкой, а чат фетчит картинку без Basic-auth. Файл не секрет:
# это публичная аватарка аккаунта бота.
AVATAR_JPG = os.path.join(BOT_DIR, "avoska_avatar.jpg")
# фото профилей участников (пишет watcher в share/avoska-profiles/<uid>/…)
PROFILES_SHARE_DIR = "/home/hermes/share/avoska-profiles"
LLM_CFG = os.path.join(BOT_DIR, "talk_llm.json")
LLM_LAST = os.path.join(BOT_DIR, "talk_last_llm.json")
# расход модели за сутки: вызовы, токены, последние вызовы (пишет watcher)
USAGE_FILE = os.path.join(BOT_DIR, "talk_usage.json")
# рисование картинок: квота Cloudflare и самопредел watcher'а (см. DRAW_CAP_PER_DAY)
CF_DAILY_NEURONS = 10000
DRAW_DAILY_CAP = 20
DRAW_USAGE_FILE = os.path.join(BOT_DIR, "talk_draw_usage.json")
# цена миллиона токенов (USD). Если не задана — показываем только токены:
# цену Gemini меняли уже несколько раз, выдумывать её нельзя.
PRICE_IN = float(os.environ.get("AVOSKA_PRICE_IN_PER_MILLION", "0") or 0)
PRICE_OUT = float(os.environ.get("AVOSKA_PRICE_OUT_PER_MILLION", "0") or 0)
CHAT_STATE = os.path.join(BOT_DIR, "talk_chat_state.json")
CHAT_AUTH = "/usr/local/sbin/avoska-chat-auth.js"
# флаг «пользователь вышел из аккаунта намеренно»: пока он есть,
# health-check не пытается входить сам и не шлёт тревогу
AUTOLOGIN_OFF = os.path.join(BOT_DIR, "talk_autologin_off")
LLM_KEY_FILE = "/var/lib/avoska/or.key"
OC_KEY_FILE = "/var/lib/avoska/oc.key"
PROVIDER_MODELS_CACHE = "/home/hermes/.hermes/provider_models_cache.json"
HERMES_CONFIG = "/home/hermes/.hermes/config.yaml"
CTL = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                   "scripts", "avoska_ctl.sh")
BOT_CMD_TIMEOUT = 120

_bot_cache = {"ts": 0.0, "data": {}}
or_models_cache = {"ts": 0.0, "data": None}
oc_models_cache = {"ts": 0.0, "data": None}


_proc_cache = {"at": 0.0, "list": []}


def _proc_cmdlines():
    """Команды всех процессов из /proc — замена pgrep -f.

    pgrep стоил 46 мс на вызов, а он дёргался дважды на каждый запрос пульта
    (это ещё и два fork'а под MemoryMax=256M). Чтение /proc занимает
    единицы миллисекунд; список кэшируем на пару секунд, чтобы два вызова
    подряд (watcher и chromium) не читали /proc дважды."""
    now = time.time()
    if now - _proc_cache["at"] < 2:
        return _proc_cache["list"]
    out = []
    try:
        names = os.listdir("/proc")
    except OSError:
        return out
    for n in names:
        if not n.isdigit():
            continue
        try:
            with open("/proc/%s/cmdline" % n, "rb") as f:
                raw = f.read()
        except (OSError, IOError):
            continue     # чужой процесс или уже умер — не наш
        if not raw:
            continue
        out.append((int(n), raw.replace(b"\0", b" ").decode("utf-8", "replace")))
    _proc_cache["at"] = now
    _proc_cache["list"] = out
    return out


def _pgrep(pattern):
    """pids процессов, чья командная строка подходит под регулярку."""
    try:
        rx = re.compile(pattern)
    except re.error:
        return []
    return [pid for pid, cmd in _proc_cmdlines() if rx.search(cmd)]


def proc_uptime(pid):
    """Строка вида '2д 3ч' — из /proc, без ps.

    Время старта процесса лежит в 22-м поле /proc/<pid>/stat (в тактах от
    загрузки). Имя процесса (comm) может содержать пробелы и скобки, поэтому
    поля разбираем после последней ')'."""
    try:
        with open("/proc/%d/stat" % int(pid), "rb") as f:
            raw = f.read().decode("utf-8", "replace")
        rest = raw[raw.rindex(")") + 2:].split()
        start_ticks = int(rest[19])          # поле 22 целиком, минус 3 первых
        hz = os.sysconf("SC_CLK_TCK")
        with open("/proc/uptime", "rb") as f:
            up = float(f.read().split()[0])
        total = int(up - start_ticks / float(hz))
        if total < 0:
            return "?"
        dd, rem = divmod(total, 86400)
        h, rem = divmod(rem, 3600)
        m = rem // 60
        if dd:
            return "%dд %dч" % (dd, h)
        if h:
            return "%dч %dм" % (h, m)
        return "%dм" % m
    except (OSError, ValueError, IndexError):
        return "?"


def bot_procs():
    """Жив ли watcher и chromium (номинально — их pid'ы)."""
    w = _pgrep(r"node .*(/)?talk_watcher\.js")
    c = _pgrep(r"chrom(ium)? .*remote-debugging-port=('|\")?9222")
    return w, c


def bot_ok_for_grid():
    """Точка на главной: бот считается живым, когда watcher отвечает."""
    w, _ = bot_procs()
    return bool(w)


# строки, которые пишет watcher: первая — «вижу DOM комнаты», вторая — «DOM пуст»
RE_DOM = re.compile(r"^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}):\d{2} DOM: строк")
RE_NOROOM = re.compile(r"^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}):\d{2} WAIT: DOM чата пуст")


def bot_in_room_log(max_age=900):
    """Бот сейчас в чате?

    Источник — состояние инкрементального разбора лога (см. _LogIncr):
    watcher пишет строку «DOM: строк N», когда тик увидел DOM комнаты, и
    «WAIT: DOM чата пуст», когда вкладка уехала с комнаты. Побеждает более
    свежая из двух.

    True — в комнате, False — не в комнате, None — в логе нет ни одной из
    этих строк (нечем судить).

    Раньше здесь читался хвост файла (300 КБ) при каждом вызове — теперь
    нужные метки времени уже посчитаны при разборе.

    Файл talk_chat_state.json для этого не годится: его пишет только
    auth-скрипт по запросу, и без запроса он может лежать сутками.
    """
    last_room = _log_state.last_dom
    last_empty = _log_state.last_empty
    if last_room is None and last_empty is None:
        return None
    newest = max(x for x in (last_room, last_empty) if x is not None)
    if (time.time() - newest) > max_age:
        return None          # обе строки протухли — судить нечем
    # строки WAIT может не быть в окне лога вообще (например, вкладка ни разу
    # не уезжала с комнаты). Раньше тут было last_room >= last_empty, и при
    # last_empty = None страница /bot падала с TypeError на каждом запросе
    if last_room is None:
        return False
    if last_empty is None:
        return True
    return last_room >= last_empty


def bot_draw_usage():
    """Расход рисунков за сутки: счётчик и нейронов Cloudflare.

    Файл talk_draw_usage.json пишет watcher после каждого нарисованного
    рисунка (cf-ai-neurons из ответа). Квота CF — 10 000 нейронов/день,
    сброс в 00:00 UTC; счётчик дня watcher ведёт тоже по UTC.
    """
    try:
        with open(os.path.join(BOT_DIR, "talk_draw_usage.json"),
                  encoding="utf-8") as f:
            j = json.load(f)
    except Exception:
        j = {}
    if not isinstance(j, dict):
        j = {}
    today_utc = time.strftime("%Y-%m-%d", time.gmtime())
    if j.get("day") != today_utc:
        return {"day": today_utc, "count": 0, "neurons": 0,
                "left": CF_DAILY_NEURONS, "cap": DRAW_DAILY_CAP}
    try:
        neurons = round(float(j.get("neurons") or 0), 1)
    except Exception:
        neurons = 0.0
    return {"day": today_utc, "count": int(j.get("count") or 0),
            "neurons": neurons, "left": max(0, CF_DAILY_NEURONS - neurons),
            "cap": DRAW_DAILY_CAP}


REFRESH_STATE_FILE = os.path.join(BOT_DIR, "talk_profile_refresh_state.json")


def bot_memory_delete(uid, text, clear=False):
    """Заявка watcher'у на удаление заметки (или всей памяти)."""
    uid = str(uid or "").strip()
    if not clear and not (uid.isdigit() and 1 <= int(uid) < 10**7):
        return False, "некорректный ID"
    text = str(text or "").strip()[:200]
    if not clear and not text:
        return False, "не указано, что удалить"
    ops = [] if clear else [{"uid": uid, "text": text}]
    try:
        tmp = MEMORY_EDIT_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"at": time.time() * 1000, "clear": clear, "ops": ops}, f)
        os.chmod(tmp, 0o644)
        os.replace(tmp, MEMORY_EDIT_FILE)
    except OSError as e:
        return False, "не удалось записать очередь: %s" % e
    _bot_cache["ts"] = 0.0
    return True, "заявка принята — watcher удалит в течение 5 секунд"


def bot_feedback_list():
    """Кандидаты уроков: watcher только предлагает, пульт решает."""
    decisions = {}
    try:
        with open(FEEDBACK_DECISIONS_FILE, encoding="utf-8") as f:
            for line in f:
                try:
                    d = json.loads(line)
                    decisions[str(d.get("key", ""))] = d.get("decision", "")
                except (ValueError, AttributeError):
                    continue
    except OSError:
        pass
    out = []
    try:
        with open(FEEDBACK_CANDIDATES_FILE, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except (ValueError, AttributeError):
                    continue
                key = str(r.get("ts", "")) + ":" + str(r.get("id", ""))
                r["key"] = key
                r["decision"] = decisions.get(key, "")
                out.append(r)
    except OSError:
        pass
    out.reverse()
    return out[:30]


def bot_outcomes_summary(hours=72):
    """Сводка по talk_outcomes.jsonl за последние hours часов."""
    path = os.path.join(BOT_DIR, "talk_outcomes.jsonl")
    try:
        window = float(hours) * 3600
    except (TypeError, ValueError):
        window = 72 * 3600
    cutoff = time.time() - window
    groups = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except (ValueError, AttributeError):
                    continue
                if not isinstance(r, dict):
                    continue
                ts = r.get("ts", r.get("at"))
                if ts is not None:
                    try:
                        v = float(ts)
                    except (TypeError, ValueError):
                        continue
                    if v > 1e12:
                        v /= 1000.0
                    if v < cutoff:
                        continue
                kind = str(r.get("kind") or "?")
                g = groups.setdefault(kind, {"n": 0, "ok": 0, "fb": 0,
                                             "chars_sum": 0})
                g["n"] += 1
                if r.get("ok"):
                    g["ok"] += 1
                if r.get("fallback"):
                    g["fb"] += 1
                try:
                    g["chars_sum"] += int(r.get("chars") or 0)
                except (TypeError, ValueError):
                    pass
    except OSError:
        pass
    out = {}
    for kind, g in groups.items():
        n = g["n"]
        out[kind] = {
            "n": n,
            "ok": g["ok"],
            "fb": g["fb"],
            "avg_chars": round(g["chars_sum"] / n, 1) if n else 0,
        }
    return {"hours": hours, "kinds": out}


def bot_feedback_decide(key, decision):
    """Записать решение оператора; само применение — отдельный шаг."""
    key = str(key or "").strip()[:80]
    decision = str(decision or "").strip().lower()
    if decision not in ("approve", "reject"):
        return False, "неизвестное решение"
    if not key or ":" not in key:
        return False, "некорректный ключ"
    try:
        with open(FEEDBACK_DECISIONS_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": time.time() * 1000, "key": key,
                                "decision": decision}, ensure_ascii=False) + "\n")
    except OSError as e:
        return False, "не удалось записать решение: %s" % e
    _bot_cache["ts"] = 0.0
    return True, "решение записано"


PROACTIVE_DEFAULT = {"enabled": False, "intervalMin": 15, "quietMin": 1,
                     "minLines": 1, "nickCooldownH": 4}


def bot_proactive_get():
    cfg = dict(PROACTIVE_DEFAULT)
    try:
        with open(PROACTIVE_FILE, encoding="utf-8") as f:
            j = json.load(f)
        if isinstance(j, dict):
            cfg.update({k: j[k] for k in cfg if k in j})
    except (OSError, ValueError):
        pass
    return cfg


def bot_proactive_status():
    """Активные кулдауны и счётчики proactive за последние 24 часа."""
    cfg = bot_proactive_get()
    try:
        hours = max(1, min(168, int(cfg.get("nickCooldownH", 4))))
    except (TypeError, ValueError):
        hours = 4
    cooldowns = []
    path = os.path.join(BOT_DIR, "talk_proactive_state.json")
    try:
        with open(path, encoding="utf-8") as f:
            j = json.load(f)
        last = j.get("lastByNick", {}) if isinstance(j, dict) else {}
        if isinstance(last, dict):
            now_ms = time.time() * 1000
            span = hours * 3600000
            for nick, raw in last.items():
                try:
                    ts = float(raw)
                except (TypeError, ValueError):
                    continue
                left_ms = span - (now_ms - ts)
                if left_ms <= 0:
                    continue
                cooldowns.append({"nick": str(nick)[:40],
                                  "left_min": int(left_ms / 60000 + 0.999)})
    except (OSError, ValueError, AttributeError):
        pass
    cooldowns.sort(key=lambda x: x.get("left_min", 0), reverse=True)
    cooldowns = cooldowns[:10]
    sent = skip = err = 0
    try:
        ts_now = time.time()
        cutoff = time.strftime("%Y-%m-%dT%H:%M:%S",
                               time.gmtime(ts_now + 3 * 3600 - 24 * 3600))
        with open(BOT_LOG, encoding="utf-8", errors="replace") as f:
            for line in f:
                if line[:19] < cutoff:
                    continue
                if "PROACTIVE to " in line:
                    sent += 1
                elif "PROACTIVE skip:" in line:
                    skip += 1
                elif "PROACTIVE LLM ERR:" in line:
                    err += 1
    except OSError:
        pass
    return {"cooldowns": cooldowns, "sent": sent, "skip": skip,
            "err": err, "hours": 24}


def bot_proactive_set(form):
    cfg = bot_proactive_get()
    cfg["enabled"] = form.get("enabled", [""])[0] == "1"
    bounds = {"intervalMin": (5, 1440), "quietMin": (0, 60),
              "minLines": (1, 10), "nickCooldownH": (1, 168)}
    for key, (lo, hi) in bounds.items():
        raw = form.get(key, [""])[0]
        try:
            cfg[key] = max(lo, min(hi, int(raw)))
        except (TypeError, ValueError):
            return False, "некорректное число: %s" % key
    try:
        tmp = PROACTIVE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False)
        os.chmod(tmp, 0o644)
        os.replace(tmp, PROACTIVE_FILE)
    except OSError as e:
        return False, "не удалось сохранить: %s" % e
    _bot_cache["ts"] = 0.0
    return True, "настройки сохранены"


def bot_proactive_blocks():
    out = []
    try:
        with open(PROACTIVE_BLOCK_FILE, encoding="utf-8") as f:
            j = json.load(f)
        for nick, rec in (j or {}).items():
            if isinstance(rec, dict):
                out.append({"nick": nick, "at": rec.get("at", 0),
                            "reason": str(rec.get("reason", ""))[:140]})
    except (OSError, ValueError, AttributeError):
        pass
    return sorted(out, key=lambda x: x.get("at", 0), reverse=True)[:20]


def bot_proactive_unblock(nick):
    nick = str(nick or "").strip()[:40]
    if not nick:
        return False, "не указан ник"
    try:
        try:
            with open(PROACTIVE_BLOCK_FILE, encoding="utf-8") as f:
                j = json.load(f)
        except (OSError, ValueError):
            j = {}
        if not isinstance(j, dict):
            j = {}
        j.pop(nick, None)
        tmp = PROACTIVE_BLOCK_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(j, f, ensure_ascii=False)
        os.chmod(tmp, 0o644)
        os.replace(tmp, PROACTIVE_BLOCK_FILE)
    except OSError as e:
        return False, "не удалось сохранить: %s" % e
    _bot_cache["ts"] = 0.0
    return True, "разблокирован: " + nick


def bot_mood_set(mode, key, hours):
    """Заявка watcher'у на настроение: 'auto' или ручное на N часов."""
    mode = str(mode or "").strip().lower()
    if mode not in ("auto", "manual"):
        return False, "неизвестный режим"
    if mode == "manual" and str(key) not in MOOD_NAMES:
        return False, "неизвестное настроение"
    try:
        h = max(1, min(24, int(round(float(hours or 4)))))
    except (OSError, ValueError, TypeError):
        h = 4
    q = {"at": time.time() * 1000, "mode": mode, "hours": h}
    if mode == "manual":
        q["key"] = str(key)
    try:
        tmp = MOOD_EDIT_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(q, f)
        os.chmod(tmp, 0o644)
        os.replace(tmp, MOOD_EDIT_FILE)
    except OSError as e:
        return False, "не удалось записать очередь: %s" % e
    _bot_cache["ts"] = 0.0
    if mode == "auto":
        return True, "настроение вернётся к авто в течение 5 секунд"
    return True, ("заявка принята: %s на %d ч — watcher применит в течение 5 секунд"
                  % (MOOD_NAMES[str(key)], h))


def bot_mood_state():
    """Что сейчас в talk_mood.json (файл пишет watcher)."""
    st = {"mode": "auto", "current": "calm", "key": "calm", "until": 0,
          "label": "спокойная", "manual_label": "спокойная"}
    try:
        with open(MOOD_FILE, encoding="utf-8") as f:
            j = json.load(f) or {}
    except (OSError, ValueError):
        j = {}
    if isinstance(j, dict):
        cur = str(j.get("current") or "calm")
        key = str(j.get("key") or cur)
        st["current"] = cur if cur in MOOD_NAMES else "calm"
        st["key"] = key if key in MOOD_NAMES else st["current"]
        st["mode"] = "manual" if j.get("mode") == "manual" else "auto"
        try:
            st["until"] = int(float(j.get("until") or 0))
        except (OSError, ValueError, TypeError):
            st["until"] = 0
    st["label"] = MOOD_NAMES[st["current"]]
    st["manual_label"] = MOOD_NAMES[st["key"]]
    return st


def bot_profile_refresh(uid):
    """Заявка «↻» с карточки анкеты: пишем uid в файл-очередь, его
    разбирает watcher (по одной за тик, кулдаун 60 с у него же).
    Файл делаем 0644: у сервиса пульта UMASK 0077, а читать должен avoska."""
    uid = str(uid or "").strip()
    if not uid.isdigit() or not 1 <= int(uid) < 10**7:
        return False, "некорректный ID"
    qpath = os.path.join(BOT_DIR, "talk_profile_refresh.json")
    state = {}
    try:
        with open(REFRESH_STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    st = state.get(uid) or {}
    if time.time() - (st.get("ts") or 0) / 1000 < 55:
        return False, "только что обновляли — подожди минуту"
    uids = []
    try:
        with open(qpath, encoding="utf-8") as f:
            j = json.load(f)
        if time.time() - (j.get("at") or 0) < 600:
            uids = [u for u in j.get("uids", []) if str(u).isdigit()]
    except (OSError, ValueError):
        uids = []
    if int(uid) not in uids:
        uids.append(int(uid))
    uids = uids[-20:]
    try:
        tmp = qpath + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"at": time.time() * 1000, "uids": uids}, f)
        os.chmod(tmp, 0o644)
        os.replace(tmp, qpath)
    except OSError as e:
        return False, "не удалось записать очередь: %s" % e
    _bot_cache["ts"] = 0.0
    return True, "поставил в очередь — обновится в течение минуты"


SAY_FILE = os.path.join(BOT_DIR, "talk_say.json")
SAY_STATE_FILE = os.path.join(BOT_DIR, "talk_say_state.json")
DRY_REQ_FILE = os.path.join(BOT_DIR, "talk_dry_req.json")
DRY_RES_FILE = os.path.join(BOT_DIR, "talk_dry_res.json")
NO_AMBIENT_FILE = os.path.join(BOT_DIR, "talk_no_ambient")
# тон реплик: байт (провокации) или нейтральные
NO_BAIT_FILE = os.path.join(BOT_DIR, "talk_no_bait")
AMBIENT_INFO_FILE = os.path.join(BOT_DIR, "talk_ambient.json")


STATS_SAY_FILE = os.path.join(BOT_DIR, "talk_statssay.json")
OPERATOR_FILE = os.path.join(BOT_DIR, "talk_operator.json")


def operator_info():
    st = {}
    try:
        with open(OPERATOR_FILE, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    return st


# Ключи блоков аналитики, которые понимает watcher (statsAnswer/statsBlocks
# в talk_watcher.js; список — тот же, что в выпадающем меню «Блок в чат»).
# Раньше проверка была регуляркой [a-z]{2,12} — она отвергала camelCase-ключи
# «toBot» и «smileStorm», и два блока из 24 не работали вовсе («неизвестный
# блок статистики»). Теперь сверка идёт по списку, а расхождение списков
# ловит автотест tools/test-p0-fixes.sh.
STATS_BLOCK_KEYS = (
    "core", "top", "words", "smiles", "first", "gap", "dyads", "marathon",
    "media", "toBot", "hist", "busiest", "writer", "longest", "questions",
    "caps", "owl", "early", "veteran", "smileStorm", "visits", "personal",
    "flash", "newcomer",
)


def bot_statssay(want=""):
    """Кнопка «Аналитика в чат» и выпадающий список «Блок в чат»: заявка в
    файл-очередь, watcher считает статистику кодом (без модели) и постит
    в чат. want — ключ одного блока (см. STATS_BLOCK_KEYS), пусто —
    полная случайная сводка. Файл 0644 — читать должен avoska."""
    if os.path.exists(PAUSE_FILE):
        return False, "бот на паузе — сними паузу"
    if os.path.exists(NO_STATS_FILE):
        return False, "аналитика выключена — включи в карточке «Инструменты»"
    want = (want or "").strip()[:24]
    if want and want not in STATS_BLOCK_KEYS:
        return False, "неизвестный блок статистики: %s" % want
    try:
        tmp = STATS_SAY_FILE + ".tmp"
        payload = {"at": time.time() * 1000, "mode": "manual"}
        if want:
            payload["want"] = want
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        os.chmod(tmp, 0o644)
        os.replace(tmp, STATS_SAY_FILE)
    except OSError as e:
        return False, "не удалось записать заявку: %s" % e
    _bot_cache["ts"] = 0.0
    if want:
        return True, "поставил в очередь — блок «%s» появится в течение минуты" % want
    return True, "поставил в очередь — сводка появится в течение минуты"


def bot_say():
    """Кнопка «Сказать всем»: заявка в файл-очередь, watcher в тике
    генерирует реплику по мотивам последних сообщений и отправляет её
    в общий чат (без адресата). Файл 0644 — читать должен avoska."""
    if os.path.exists(PAUSE_FILE):
        return False, "бот на паузе — сними паузу"
    if os.path.exists(NO_AMBIENT_FILE):
        return False, "реплики ко всем выключены — включи кнопкой «💬 Включить»"
    st = {}
    try:
        with open(SAY_STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    if st.get("mode") != "dry" and \
            time.time() - (st.get("ts") or 0) / 1000 < 55:
        return False, "только что писали — подожди минуту"
    try:
        tmp = SAY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"at": time.time() * 1000, "mode": "manual"}, f)
        os.chmod(tmp, 0o644)
        os.replace(tmp, SAY_FILE)
    except OSError as e:
        return False, "не удалось записать заявку: %s" % e
    _bot_cache["ts"] = 0.0
    return True, "поставил в очередь — реплика появится в течение минуты"


def bot_dry_run(text, nick=""):
    """Пробный прогон ответа: заявка в файл для watcher'а, в чат не уходит."""
    text = str(text or "").strip()[:300]
    if not text:
        return False, "пустой текст"
    nick = str(nick or "").strip()[:40] or "не очень умный друг"
    try:
        tmp = DRY_REQ_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"at": time.time() * 1000, "text": text, "nick": nick}, f)
        os.chmod(tmp, 0o644)
        os.replace(tmp, DRY_REQ_FILE)
    except OSError as e:
        return False, "не удалось записать заявку: %s" % e
    return True, "заявка принята — ответ появится через ~5 сек"


def bot_ambient_save(args):
    """Настройки частоты ambient-реплик: файл читает watcher (0644),
    значения зажимаются ещё и здесь, чтобы в файл не попал мусор."""
    def num(key, lo, hi, dflt):
        try:
            v = int(str(args.get(key, [""])[0]).strip())
        except (TypeError, ValueError, IndexError):
            return dflt
        return max(lo, min(hi, v))
    mn = num("min", 5, 720, 40)
    mx = num("max", 5, 1440, max(90, mn))
    per = num("perday", 0, 100, 10)

    def clock(key):
        v = str(args.get(key, [""])[0]).strip()
        if not re.match(r"^\d{1,2}:\d{2}$", v):
            return ""
        h, m = (int(x) for x in v.split(":"))
        return v if h <= 23 and m <= 59 else ""
    qf, qt = clock("quietfrom"), clock("quietto")
    # окно только парой: одно поле без другого отключает тишину
    if not (qf and qt) or qf == qt:
        qf = qt = ""
    cfg = {"minMin": mn, "maxMin": max(mx, mn), "perDay": per,
           "quietFrom": qf, "quietTo": qt}
    path = os.path.join(BOT_DIR, "talk_ambient_cfg.json")
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except OSError as e:
        return False, "не удалось записать настройки: %s" % e
    _bot_cache["ts"] = 0.0
    return True, ("настройки сохранены: интервал %d–%d мин, до %d в сутки%s"
                  % (cfg["minMin"], cfg["maxMin"], cfg["perDay"],
                     (", тихие часы %s–%s" % (qf, qt)) if qf else ""))


PERSONA_SECTION_NAMES = (
    "IDENTITY", "VOICE", "STYLE", "MOODS",
    "AMBIENCE", "AMBIENCE_DEFAULT", "AMBIENCE_NEUTRAL",
    "AMBIENCE_NEUTRAL_DEFAULT", "SMILE", "DOWN",
)

def persona_path():
    return os.path.join(BOT_DIR, "talk_persona.txt")

def persona_read_raw():
    try:
        with open(persona_path(), encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""

def persona_parse(txt):
    parts = {}
    cur = "MAIN"
    for raw in str(txt or "").replace("\r", "").split("\n"):
        m = re.match(r"^\[([A-Z_]+)\]$", raw.strip())
        if m and m.group(1) in PERSONA_SECTION_NAMES:
            cur = m.group(1); parts[cur] = []; continue
        parts.setdefault(cur, []).append(raw)
    return {k: "\n".join(v).strip() for k, v in parts.items()}

def persona_compose(parts):
    out = str(parts.get("MAIN", "") or "").strip()
    for name in PERSONA_SECTION_NAMES:
        sec = str(parts.get(name, "") or "").strip()
        if sec:
            out += "\n\n[" + name + "]\n" + sec
    return out + "\n"

def persona_write_raw(txt):
    dst = persona_path()
    tmp = dst + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(txt)
    os.chmod(tmp, 0o644)
    os.replace(tmp, dst)
    _bot_cache["ts"] = 0.0

def bot_ambience_save(text):
    """Промпт реплик «ко всем»: раздел [AMBIENCE] / [AMBIENCE_NEUTRAL]
    единственного файла персоны. Пустой текст = вернуть дефолт-раздел."""
    bait = not os.path.exists(NO_BAIT_FILE)
    active = "AMBIENCE" if bait else "AMBIENCE_NEUTRAL"
    default = active + "_DEFAULT"
    t = str(text or "").replace("\r", "")
    t = re.sub(r"[\x00-\x09\x0b\x0c\x0e-\x1f\x7f]", "", t).strip()
    parts = persona_parse(persona_read_raw())
    if not t:
        parts[active] = parts.get(default, "")
        persona_write_raw(persona_compose(parts))
        return True, ("промпт %s сброшен — вернулся дефолт из персоны"
                      % ("байта" if bait else "нейтральных реплик")), parts[active]
    if len(t) < 10:
        return False, "слишком короткий текст (минимум 10 символов)", ""
    if len(t) > 5000:
        return False, "слишком длинный текст (максимум 5000 символов)", ""
    parts[active] = t
    persona_write_raw(persona_compose(parts))
    return True, ("промпт %s сохранён в talk_persona.txt — подхватится со следующей реплики "
                  "(%d символов)" % ("байта" if bait else "нейтральных реплик", len(t))), t


def _info_fields(info):
    """«Имя: Денис, Пол: муж, …» → {имя поля: значение}. Значения с запятой
    могут делиться неточно — поэтому watcher хранит структурные fields,
    а это запасной разбор для старых записей."""
    fields = {}
    for part in str(info or "").split(", "):
        if ": " in part:
            k, v = part.split(": ", 1)
            if k and v:
                fields[k] = v
    return fields


_img_arch_cache = {"at": 0.0, "data": None}


def img_archive_stats():
    """Архив картинок бота: /home/hermes/share/avoska/<день-Минска>/файлы.

    Домашняя страница работает от hermes, каталог принадлежит avoska —
    чтение свободное (r-x всем). Считаем *.jpg/*.png по всем дням.
    """
    root = "/home/hermes/share/avoska"
    # обход каталога с stat() на каждый файл стоил 68 мс на каждый запрос
    # пульта; архив меняется медленно, поэтому кэшируем на 5 минут
    now = time.time()
    if _img_arch_cache["data"] is not None and now - _img_arch_cache["at"] < 300:
        return dict(_img_arch_cache["data"])
    # подкаталоги названы по минской дате (UTC+3), как пишет watcher
    today = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 3 * 3600))
    out = {"days": 0, "total": 0, "today": 0, "mb": 0.0}
    try:
        with os.scandir(root) as days:
            for d in days:
                if not d.is_dir(follow_symlinks=False):
                    continue
                out["days"] += 1
                with os.scandir(d.path) as files:
                    for f in files:
                        if not f.is_file(follow_symlinks=False):
                            continue
                        if not f.name.lower().endswith((".jpg", ".jpeg", ".png")):
                            continue
                        out["total"] += 1
                        out["mb"] += f.stat(follow_symlinks=False).st_size / 1048576.0
                        if d.name == today:
                            out["today"] += 1
    except OSError:
        out["error"] = True
    out["mb"] = round(out["mb"], 1)
    _img_arch_cache["at"] = now
    _img_arch_cache["data"] = dict(out)
    return out


def bot_usage():
    """Расход модели за сутки: вызовы, токены, последние вызовы.

    Данные пишет watcher в talk_usage.json после каждого вызова Gemini
    (обычный ответ и отбор картинки глазами модели — отдельно).
    """
    try:
        with open(USAGE_FILE, "r", encoding="utf-8") as f:
            j = json.load(f)
    except Exception:
        j = {}
    if not isinstance(j, dict):
        j = {}
    now = time.time()
    recent = j.get("recent") or []
    min_calls = 0
    min_tokens = 0
    for r in recent:
        if not isinstance(r, dict):
            continue
        t = (r.get("t") or 0) / 1000.0
        if now - t < 60:
            min_calls += 1
            min_tokens += int(r.get("p") or 0)
    lim = j.get("limits") or {}

    def num(k):
        try:
            return int(j.get(k) or 0)
        except Exception:
            return 0

    out = {
        "day": j.get("day") or "",
        "calls": num("calls"), "prompt": num("prompt"), "out": num("out"),
        "main": num("main"), "vision": num("vision"),
        "min_calls": min_calls, "min_tokens": min_tokens,
        "limits": {
            "per_min": int(lim.get("perMin") or 0),
            "per_day": int(lim.get("perDay") or 0),
            "tokens_per_min": int(lim.get("tokensPerMin") or 0),
        },
        "recent": [
            {"t": int(r.get("t") or 0), "k": r.get("k") or "main",
             "p": int(r.get("p") or 0), "o": int(r.get("o") or 0)}
            for r in recent[-20:] if isinstance(r, dict)
        ],
        "updated": int(j.get("updated") or 0),
    }
    if PRICE_IN or PRICE_OUT:
        out["money"] = round(out["prompt"] / 1e6 * PRICE_IN +
                             out["out"] / 1e6 * PRICE_OUT, 4)
    return out


# Регулярки разбора боевого лога — на уровне модуля, чтобы их можно было
# проверять автотестом (tools/test/test_homepage_p0.py) и не терять правку
# внутри функции.
RE_EVENT = re.compile(
    # 30.10.2026 лог сменил формат: раньше был UTC (…Z), теперь — Минск.
    # Поэтому хвост «Z» важен: без него время считается минским (UTC+3).
    r"^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}):\d{2}(?:\.\d+)?(Z)? "
    # (.+?) — НЕЖАДНО: ник отделяется ПЕРВЫМ «: », иначе жадная группа
    # съедала текст сообщения: «IN from святой ветер: → давай баттл: каждый
    # пишет…» давал ник «святой ветер: → давай баттл» и обрезанный текст
    # (146 строк в логе, из них 14 за день). Ники с двоеточием внутри
    # («гадость :/») не ломаются: разделитель — это «: » с пробелом.
    r"(IN from|OUT to) (.+?): (.*)$")
# для задержки IN→OUT нужны СЕКУНДЫ: RE_EVENT берёт только минуты,
# из-за чего все ответы в одной минуте давали 0, а в следующей — 60
RE_LAT = re.compile(
    r"^(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d+)?(Z)? "
    r"(IN from|OUT to) ")
# успешный поиск: SEARCH: "запрос" → N рез. (881 мс)
# (skip/ERR сюда не попадают); время есть не во всех старых строках
RE_SEARCH = re.compile(
    r'^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}):\d{2}(?:\.\d+)?(Z)? '
    r'SEARCH: "([^"]*)" → (\d+) рез\.(?: \((\d+) мс\))?')
# успешный поиск картинки: IMAGE: "запрос" → N фото (1027 мс, по глазам модели)
# N — не всегда 1: в логе есть «→ 2 фото» и «→ 3 фото», поэтому число
# («N фото») берём из группы, а не жёстко пишем 1. Время идёт в скобках
# вместе с пометкой отбора («5066 мс, по глазам модели»), из-за чего прежняя
# регулярка теряла и число фото, и время: 42 строки из 124 (34 %).
RE_IMAGE = re.compile(
    r'^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}):\d{2}(?:\.\d+)?(Z)? '
    r'IMAGE: "([^"]*)" → (\d+) фото(?: \((\d+) мс(?:, [^)]*)?\))?')
# ответы в стиле Авоськи («Главное, …») — считаются за сутки. Регулярка
# на уровне модуля: re.search() в цикле компилировал шаблон на каждой строке
RE_STYLE = re.compile(r"(?i)главное[, —]")


def _log_ts(d, hm, ss=0, zulu=False):
    """Время строки лога в UNIX-секундах. Лог пишется в Минске (UTC+3),
    старые строки помечены «Z» — это UTC.

    Считаем вручную, а не time.strptime: тот стоил 38 мкс на строку, и на
    четырёх тысячах строк хвоста это была четверть секунды на каждый запрос
    пульта. calendar.timegm с кортежем — тот же результат, что и strptime
    (считает от эпохи Unix), а datetime.date проверяет дату, как это делал
    strptime (29 февраля и 13-й месяц — отказ)."""
    try:
        y = int(d[0:4]); mo = int(d[5:7]); da = int(d[8:10])
        hh = int(hm[0:2]); mi = int(hm[3:5])
        if len(hm) > 6:
            ss = int(hm[6:8])
    except (ValueError, IndexError):
        return None
    if not (1 <= mo <= 12 and 1 <= da <= 31 and hh < 24 and mi < 60 and ss < 60):
        return None
    try:
        datetime.date(y, mo, da)
        t = calendar.timegm((y, mo, da, hh, mi, ss, 0, 0, 0))
    except (ValueError, OverflowError):
        return None
    return t if zulu else t - 3 * 3600


def _count_llm_errors(data):
    """Сколько СТРОК лога содержат маркер ошибки LLM.

    Считаем строки, а не вхождения: в одной строке могут быть оба маркера
    («LLM Error: … LLM failed …»), и подсчёт вхождений дал бы 14 вместо 13.
    Оставлено как эталон: инкрементальный разбор (_LogIncr._line) считает
    те же строки по одной при разборе."""
    starts = set()
    for marker in (b"LLM Error", b"LLM failed"):
        pos = 0
        while True:
            p = data.find(marker, pos)
            if p < 0:
                break
            starts.add(data.rfind(b"\n", 0, p) + 1)
            pos = p + 1
    return len(starts)


# ─────────────────────── инкрементальный разбор боевого лога ──────────────
# Лог бота растёт (4+ МБ, 50+ тысяч строк) и меняется каждые несколько
# секунд. Прежний разбор на каждый промах кэша пульта читал файл целиком:
# 77–100 мс и ~4,5 МБ на каждый запрос. Теперь держим состояние разбора
# (смещение в файле + накопленные счётчики + окно последних событий) и
# читаем только НОВЫЕ байты — обычно это несколько килобайт.
#
# Значения пульта при этом не меняются (проверяет tools/test/test_logparse.py
# и tools/test/test_logincr.py):
#   * вход/исход/ошибки LLM — счётчики за весь лог;
#   * спарклайн за 14 дней — счётчики по дням;
#   * «за 24 часа» — топ болтунов, реплики, поиски и картинки;
#   * задержка IN→OUT — только за текущий день (Минск);
#   * хвост лога и «бот в комнате» — последние строки.
#
# Перечитываем лог целиком в трёх случаях: файл сменился (ротация
# logrotate) или усечён; состояние на диске не подходит (другой лог,
# другая версия, битый файл); файл не читается.

LOG_STATE_DIR = os.environ.get("AVOSKA_LOG_STATE_DIR", "/home/hermes/.cache")
LOG_STATE_VERSION = 2


def _log_state_path(log_path):
    """Файл состояния разбора — свой на каждый путь лога (чтобы тесты и
    боевой лог не мешали друг другу)."""
    tag = hashlib.sha1(log_path.encode("utf-8")).hexdigest()[:12]
    return os.path.join(LOG_STATE_DIR, "avoska-logstate-%s.json" % tag)


class _LogIncr:
    """Состояние разбора лога и сам разбор — по смещению в файле.

    Между вызовами живёт в памяти процесса пульта, а на диск кладётся
    снимок: после перезапуска страницы полный переразбор не нужен.
    """

    def __init__(self, path=None):
        self.path = path or BOT_LOG
        self.reset()
        self._restored = False
        self._saved_at = 0.0

    # ── состояние ────────────────────────────────────────────────────────
    def reset(self):
        self.dev = 0
        self.ino = 0
        self.offset = 0
        self.head = b""           # первые байты файла — детект усечения
        self.partial = b""        # недописанная последняя строка
        self.cnt_in = 0           # « IN from » за весь лог
        self.cnt_out = 0          # « OUT to » за весь лог
        self.cnt_err = 0          # строк с ошибкой LLM за весь лог
        self.daily = {}           # дата -> [вход, исход]
        self.style = {}           # дата -> ответов «Главное, …»
        self.imgfail = {}         # дата -> ошибок поиска картинок
        self.events = deque(maxlen=8000)     # реплики IN/OUT
        self.searches = deque(maxlen=2000)   # поиски и картинки
        self.lat = deque(maxlen=5000)        # (дата, задержка IN→OUT)
        self.tail = deque(maxlen=60)         # последние непустые строки
        self.lat_in = None                   # (дата, ts) непарсенный IN
        self.last_search = None              # последний успешный поиск
        self.last_dom = None                 # ts последней «DOM: строк N»
        self.last_empty = None               # ts последней «DOM чата пуст»

    def restart(self):
        """Забыть состояние целиком (тесты, ручная смена лога)."""
        self.reset()
        self._restored = True

    # ── чтение новых байтов ─────────────────────────────────────────────
    def update(self):
        """Дочитать лог до конца. True — если разобраны новые строки."""
        try:
            st = os.stat(self.path)
            with open(self.path, "rb") as f:
                head = f.read(64)          # «голова» файла — для детекта усечения
        except OSError:
            return False
        if not self._restored:
            self._restore(st)
            self._restored = True
        if self.ino and (st.st_dev != self.dev or st.st_ino != self.ino
                         or st.st_size < self.offset):
            # файл переехал (ротация) или усечён — разбор заново
            self.reset()
        elif (self.head and len(head) >= 16 and len(self.head) >= 16
                and head != self.head):
            # logrotate у нас с copytruncate: файл обрезают на месте (inode
            # тот же), и к следующему чтению он может уже вырасти выше
            # прежнего смещения. Тогда размер не поможет — сверяем «голову».
            self.reset()
        self.head = head
        try:
            with open(self.path, "rb") as f:
                if self.offset:
                    f.seek(self.offset)
                data = f.read()
        except OSError:
            return False
        self.dev = st.st_dev
        self.ino = st.st_ino
        if not data:
            return False
        old_partial = len(self.partial)
        buf = self.partial + data
        cut = buf.rfind(b"\n")
        if cut < 0:
            # целых строк ещё нет — ждём дописывания. Прочитанные байты
            # уже лежат в partial, поэтому смещение двигаем вперёд: иначе
            # при следующем чтении они попадут в файл второй раз.
            self.partial = buf
            self.offset += len(data)
            return False
        complete = buf[:cut + 1]
        self.partial = buf[cut + 1:]
        # смещение сдвигаем на число НОВЫХ байт (partial был уже прочитан)
        self.offset += len(complete) - old_partial
        for line in complete.decode("utf-8", "replace").split("\n"):
            if line:
                self._line(line)
        self._save()
        return True

    # ── разбор строки ───────────────────────────────────────────────────
    def _line(self, line):
        """Разобрать одну строку лога и обновить состояние."""
        d = line[:10]
        if len(d) != 10 or d[4] != "-" or d[7] != "-":
            d = ""
        # 24.11: считать надо ТОЛЬКО настоящие строки реплик (RE_EVENT),
        # а не любое вхождение « OUT to » где угодно. Иначе служебные строки
        # «MUSIC OUT to …» завышают счётчик на 2 и расходятся с полным разбором.
        ev = RE_EVENT.match(line)
        nin = 1 if ev and ev.group(4) == "IN from" else 0
        nout = 1 if ev and ev.group(4) == "OUT to" else 0
        if nin or nout:
            self.cnt_in += nin
            self.cnt_out += nout
            if d:
                rec = self.daily.get(d)
                if rec is None:
                    rec = self.daily[d] = [0, 0]
                rec[0] += nin
                rec[1] += nout
        if "LLM Error" in line or "LLM failed" in line:
            # строки, а не вхождения: в одной строке могут быть оба маркера,
            # и подсчёт вхождений дал бы 14 вместо 13
            self.cnt_err += 1
        if "IMAGE ERR:" in line and d:
            self.imgfail[d] = self.imgfail.get(d, 0) + 1
        if nin or nout:
            # задержка ответа IN→OUT (нужны секунды, а не минуты)
            lm = RE_LAT.match(line)
            if lm:
                dd, hh, mm, ss, zulu, kind = lm.groups()
                tss = _log_ts(dd, hh + ":" + mm, int(ss), bool(zulu))
                if tss is not None:
                    if kind == "IN from":
                        self.lat_in = (dd, tss)
                    elif self.lat_in is not None:
                        din, tin = self.lat_in
                        self.lat_in = None
                        # пара засчитывается внутри одного дня: прежний разбор
                        # брал только строки текущего дня
                        if din == dd:
                            dt = tss - tin
                            if 0 <= dt <= 120:
                                self.lat.append((dd, dt))
            # реплики: ev уже разобран выше для счётчиков — переиспользуем
            if ev:
                dd, hm, zulu, kind, nick, text = ev.groups()
                if kind == "OUT to" and RE_STYLE.search(text):
                    self.style[dd] = self.style.get(dd, 0) + 1
                self.events.append({
                    "dir": "in" if kind == "IN from" else "out",
                    "d": dd, "t": hm, "ts": _log_ts(dd, hm, 0, bool(zulu)) or 0,
                    "nick": nick, "text": text})
        # поиск и картинки
        if "IMAGE:" in line or "SEARCH:" in line:
            im = RE_IMAGE.match(line)
            if im:
                dd, hm, zulu, iq, imn, imsec = im.groups()
                self.searches.append({
                    "q": iq[:160], "n": int(imn or 1), "k": "img",
                    "ms": int(imsec) if imsec else None,
                    "ts": _log_ts(dd, hm, 0, bool(zulu)), "d": dd, "t": hm})
            else:
                sv = RE_SEARCH.match(line)
                if sv:
                    dd, hm, zulu, sq, nres, msec = sv.groups()
                    self.searches.append({
                        "q": sq[:160], "n": int(nres), "k": "txt",
                        "ms": int(msec) if msec else None,
                        "ts": _log_ts(dd, hm, 0, bool(zulu)), "d": dd, "t": hm})
        # «бот в комнате»: метки времени последних строк про DOM
        if " DOM: строк" in line:
            m = RE_DOM.match(line)
            if m:
                dd, hm = m.groups()
                ts = _log_ts(dd, hm)
                if ts is not None:
                    self.last_dom = ts
        elif " WAIT: DOM чата пуст" in line:
            m = RE_NOROOM.match(line)
            if m:
                dd, hm = m.groups()
                ts = _log_ts(dd, hm)
                if ts is not None:
                    self.last_empty = ts
        if not line.isspace():
            self.tail.append(line)

    # ── сводка для пульта ───────────────────────────────────────────────
    def view(self, now, msk_date):
        """Значения, которые раньше считались по всему логу."""
        day_before = time.strftime("%Y-%m-%d",
                                   time.gmtime(now + 3 * 3600 - 86400))
        # «за 24 часа» — скользящие сутки, как и прежде
        win = [m for m in self.events if (m.get("ts") or 0) >= now - 86400]
        top = {}
        for m in win:
            if m["dir"] == "in":
                top[m["nick"]] = top.get(m["nick"], 0) + 1
        # последние реплики: вчера + сегодня (как было — из хвоста лога)
        last_msgs = [m for m in self.events
                     if (m.get("d") or "") >= day_before][-12:]
        sitems = [s for s in self.searches
                  if (s.get("ts") or 0) >= now - 86400]
        # 24.11: «последний поиск» — all-time, как и в прежнем полном разборе;
        # фильтр по вчерашнему дню здесь отрезал старый поиск и расходился
        # с тестом test_logparse.py
        last_search = None
        for s in self.searches:
            if last_search is None or (s.get("ts") or 0) > \
                    (last_search.get("ts") or 0):
                last_search = s
        return {
            "in": self.cnt_in,
            "out": self.cnt_out,
            "err": self.cnt_err,
            "in_today": sum(1 for m in win if m["dir"] == "in"),
            "out_today": sum(1 for m in win if m["dir"] == "out"),
            "top": sorted(top.items(), key=lambda kv: -kv[1])[:8],
            "daily": dict((d, v[0] + v[1]) for d, v in self.daily.items()),
            "lat": [dt for (d, dt) in self.lat if d == msk_date],
            "style_hits": self.style.get(msk_date, 0),
            "img_fail": self.imgfail.get(msk_date, 0),
            "search_today": len(sitems),
            "search_items": sitems[-300:][::-1],
            "last_search": last_search,
            "last": last_msgs,
            "today": win[-400:],
            "tail": list(self.tail),
        }

    # ── состояние на диске ──────────────────────────────────────────────
    def _state_file(self):
        return _log_state_path(self.path)

    def _restore(self, st):
        """Восстановить состояние после перезапуска пульта."""
        try:
            with open(self._state_file(), encoding="utf-8") as f:
                j = json.load(f)
        except (OSError, ValueError):
            return
        if not isinstance(j, dict) or j.get("v") != LOG_STATE_VERSION:
            return
        if j.get("dev") != st.st_dev or j.get("ino") != st.st_ino:
            return          # лог сменился — состояние не подходит
        off = j.get("offset")
        if not isinstance(off, int) or off < 0 or off > st.st_size:
            return
        try:
            self.dev = st.st_dev
            self.ino = st.st_ino
            self.offset = off
            self.head = base64.b64decode(j.get("head") or "")
            self.partial = base64.b64decode(j.get("partial") or "")
            self.cnt_in = int(j.get("cnt_in") or 0)
            self.cnt_out = int(j.get("cnt_out") or 0)
            self.cnt_err = int(j.get("cnt_err") or 0)
            self.daily = dict((str(k), [int(v[0]), int(v[1])])
                              for k, v in (j.get("daily") or {}).items())
            self.style = dict((str(k), int(v))
                               for k, v in (j.get("style") or {}).items())
            self.imgfail = dict((str(k), int(v))
                                 for k, v in (j.get("imgfail") or {}).items())
            self.events = deque(list(j.get("events") or [])[-self.events.maxlen:],
                                maxlen=self.events.maxlen)
            self.searches = deque(
                list(j.get("searches") or [])[-self.searches.maxlen:],
                maxlen=self.searches.maxlen)
            self.lat = deque([tuple(x) for x in (j.get("lat") or [])][-self.lat.maxlen:],
                             maxlen=self.lat.maxlen)
            self.tail = deque(list(j.get("tail") or [])[-self.tail.maxlen:],
                              maxlen=self.tail.maxlen)
            li = j.get("lat_in")
            self.lat_in = (str(li[0]), int(li[1])) \
                if isinstance(li, list) and len(li) == 2 else None
            ls = j.get("last_search")
            self.last_search = ls if isinstance(ls, dict) else None
            self.last_dom = j.get("last_dom")
            self.last_empty = j.get("last_empty")
        except (TypeError, ValueError, KeyError, IndexError):
            self.reset()

    def _save(self):
        """Снимок состояния на диск: перезапуск пульта не потребует полного
        переразбора лога. Пишем не чаще раза в две минуты.

        На диск кладём не всё: окно событий и поисков обрезаем (за сутки их
        сотни, а не тысячи) — иначе JSON-снимок на 8000 реплик писался бы
        дольше, чем весь разбор новых строк."""
        now = time.time()
        if now - self._saved_at < 120:
            return
        self._saved_at = now
        try:
            payload = {
                "v": LOG_STATE_VERSION, "dev": self.dev, "ino": self.ino,
                "offset": self.offset,
                "head": base64.b64encode(self.head).decode("ascii"),
                "partial": base64.b64encode(self.partial).decode("ascii"),
                "cnt_in": self.cnt_in, "cnt_out": self.cnt_out,
                "cnt_err": self.cnt_err,
                "daily": self.daily, "style": self.style,
                "imgfail": self.imgfail,
                "events": list(self.events)[-1000:],
                "searches": list(self.searches)[-300:],
                "lat": [list(x) for x in list(self.lat)[-1000:]],
                "tail": list(self.tail),
                "lat_in": list(self.lat_in) if self.lat_in else None,
                "last_search": self.last_search,
                "last_dom": self.last_dom, "last_empty": self.last_empty,
            }
            path = self._state_file()
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            os.replace(tmp, path)
        except (OSError, TypeError, ValueError):
            pass


_log_state = _LogIncr()


def bot_stats():
    """Всё, что вытащено из talk_bot.log и соседних файлов. Кэш 25 сек."""
    now = time.time()
    # Кэш 90 секунд: фронтенд опрашивает /api/bot раз в 30 с, поэтому при
    # TTL 25 с каждый опрос был промахом и полным пересчётом. Теперь
    # пересчёт — примерно каждый третий опрос; кнопки на пульте сбрасывают
    # кэш принудительно (_bot_cache["ts"] = 0.0), так что свежесть
    # там, где она нужна, не теряется.
    if now - _bot_cache["ts"] < 90 and _bot_cache["data"]:
        return _bot_cache["data"]

    # дата «сегодня» по Минску: лог пишет дату в Europe/Minsk (UTC+3)
    msk_date = time.strftime("%Y-%m-%d", time.gmtime(now + 3 * 3600))
    # Лог: инкрементальный разбор по смещению. Читаются только новые байты
    # с прошлого вызова (обычно несколько килобайт вместо всех 4+ МБ).
    # Счётчики, окно событий и «хвост» берутся из накопленного состояния.
    _log_state.update()
    lv = _log_state.view(now, msk_date)
    # НЕ называем этот список `c`: ниже `c` переиспользуется под временные
    # JSON-конфиги, и в конце `bool(c)` врал про «chromium жив» даже когда
    # браузер остановлен (API-транспорт). Держим отдельное имя.
    w, chrome_pids = bot_procs()

    state, age = "off", None
    chat = bot_chat_state()
    in_room = chat.get("in_room") if isinstance(chat.get("in_room"), bool) else None
    # лог watcher'а надёжнее файла состояния: он доказывает, что бот
    # СЕЙЧАС читает DOM комнаты
    logroom = bot_in_room_log()
    if logroom is not None:
        in_room = logroom
        # лог — источник истины, но ник и «в аккаунте» берём из файла
        chat = dict(chat)
        chat["in_room"] = logroom
    if w:
        if os.path.exists(BOT_LOG):
            age = int(now - os.path.getmtime(BOT_LOG))
        state = "hang" if (age is not None and age > 400) else "ok"
        # процесс жив и лог свежий, но бота в чате нет — это не «работает»,
        # а отдельное состояние: раньше тут стояло «ok», и пульт врал
        if state == "ok" and in_room is False:
            state = "out"

    # здоровье: свежесть бэкапа (последний архив в daily)
    backup_age_h = None
    try:
        bdir = "/var/backups/avoska/daily"
        arcs = [os.path.join(bdir, f) for f in os.listdir(bdir)
                if f.startswith("avoska-") and f.endswith(".tar.gz")]
        if arcs:
            newest = max(arcs, key=os.path.getmtime)
            backup_age_h = max(0, int((now - os.path.getmtime(newest)) / 3600))
    except OSError:
        pass

    # ── лог: инкрементальный разбор по смещению ─────────────────────────────
    # Счётчики и окно событий накоплены разбором новых байтов лога (lv).
    # Значения те же, что и прежний полный разбор: вход/исход/ошибки за весь
    # лог, спарклайн по дням, «за 24 часа» — топ, реплики, поиски, задержки.
    daily = lv["daily"]
    cnt_in = lv["in"]
    cnt_out = lv["out"]
    cnt_err = lv["err"]
    in_today = lv["in_today"]
    out_today = lv["out_today"]
    lat_samples = lv["lat"]          # IN→OUT в секундах, за текущий день
    style_hits = lv["style_hits"]    # «Главное, …» в ответах за сутки
    img_fail = lv["img_fail"]        # IMAGE ERR за сутки
    search_today = lv["search_today"]
    last_search = lv["last_search"]
    search_items = lv["search_items"]   # новые сверху, потолок — 300
    top_today = dict(lv["top"])
    last_msgs = lv["last"]
    today_msgs = lv["today"]
    # последние 60 непустых строк лога
    tail = lv["tail"]
    tail_err = [l for l in tail
                if any(w2 in l for w2 in ("LLM attempt", "LLM failed",
                                          "LLM Error", "OR ", "WARN",
                                          "FATAL", "RECONN", "TICK",
                                          "WATCHDOG", "PARSE"))]

    # 14 дней под спарклайн, с нулями. День считаем по Минску (UTC+3):
    # индекс дня = floor((now+3ч)/86400), метка = gmtime(индекс*86400).
    spark = []
    try:
        dayno = int((now + 3 * 3600) // 86400)
        for i in range(13, -1, -1):
            d = time.strftime("%Y-%m-%d", time.gmtime((dayno - i) * 86400))
            spark.append({"d": d[5:], "n": daily.get(d, 0)})
    except (OverflowError, ValueError):
        pass

    prof = {}
    try:
        with open(os.path.join(BOT_DIR, "talk_profiles.json"),
                  encoding="utf-8", errors="replace") as f:
            prof = json.load(f)
    except (OSError, ValueError):
        pass
    refresh_state = {}
    try:
        with open(REFRESH_STATE_FILE, encoding="utf-8") as f:
            refresh_state = json.load(f)
    except (OSError, ValueError):
        refresh_state = {}
    say_state = {}
    try:
        with open(SAY_STATE_FILE, encoding="utf-8") as f:
            say_state = json.load(f)
    except (OSError, ValueError):
        say_state = {}
    dry_res = {}
    try:
        with open(DRY_RES_FILE, encoding="utf-8") as f:
            dry_res = json.load(f)
    except (OSError, ValueError):
        dry_res = {}
    bait = not os.path.exists(NO_BAIT_FILE)
    _pp = persona_parse(persona_read_raw())
    _active = "AMBIENCE" if bait else "AMBIENCE_NEUTRAL"
    ambience = _pp.get(_active, "")
    ambience_custom = bool(ambience) and ambience != _pp.get(_active + "_DEFAULT", "")
    if not ambience.strip():
        ambience = ""
    ambient_info = {}
    try:
        with open(AMBIENT_INFO_FILE, encoding="utf-8") as f:
            ambient_info = json.load(f)
    except (OSError, ValueError):
        ambient_info = {}
    # настройки частоты — те же зажимы, что и в watcher'е (talk_watcher.js
    # перепроверяет при чтении, тут зеркалим для отображения)
    cfg = {}
    try:
        with open(os.path.join(BOT_DIR, "talk_ambient_cfg.json"),
                  encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        cfg = {}
    mn = cfg.get("minMin") if isinstance(cfg.get("minMin"), int) else 40
    qf = cfg.get("quietFrom") or ""
    qt = cfg.get("quietTo") or ""
    if not (re.match(r"^\d{1,2}:\d{2}$", str(qf)) and
            re.match(r"^\d{1,2}:\d{2}$", str(qt))):
        qf = qt = ""
    ambient_cfg = {
        "min": max(5, min(720, mn)),
        "max": max(mn, min(1440, cfg.get("maxMin")
                           if isinstance(cfg.get("maxMin"), int) else 90)),
        "perday": max(0, min(100, cfg.get("perDay")
                             if isinstance(cfg.get("perDay"), int) else 10)),
        "quietfrom": qf, "quietto": qt,
    }
    known = {}
    # карточки людей: файл теперь с ключами-userId (ник меняется — запись
    # та же, прежние ники в nicknames); поля структурированы, история
    # изменений («было/стало») приходит от watcher'а
    people_cards = []
    people_empty = 0
    for key, p in prof.items():
        if not isinstance(p, dict):
            continue
        person = str(key if str(key).isdigit() else (p.get("userId") or key))
        nicknames = [n for n in (p.get("nicknames") or [key]) if n]
        info = str(p.get("info") or "").strip()
        if info == "анкета не найдена":
            info = ""
        history = p.get("history") if isinstance(p.get("history"), list) else []
        if not info and not history and not p.get("photo"):
            people_empty += 1
            continue
        fields = p.get("fields") if isinstance(p.get("fields"), dict) \
            else _info_fields(info)
        for n in nicknames:
            known[n] = info
        people_cards.append({
            "uid": person,
            "nicks": nicknames,
            "fields": fields,
            "photo": bool(p.get("photo")),
            "updated": int(p.get("updated") or 0),
            "history": history[-10:],
        })
    people_cards.sort(key=lambda c: (c["nicks"][0].lower() if c["nicks"] else ""))

    persona = persona_parse(persona_read_raw()).get("MAIN", "")
    persona_history = []
    try:
        with open(os.path.join(BOT_DIR, "talk_persona_history.jsonl"),
                  encoding="utf-8", errors="replace") as f:
            for line in f:
                r = json.loads(line)
                if isinstance(r, dict):
                    persona_history.append(r)
    except (OSError, ValueError):
        pass
    persona_history = persona_history[-5:][::-1]

    # память о собеседниках: читаем только для отображения на пульте
    memory = []
    try:
        with open(MEMORY_FILE, encoding="utf-8", errors="replace") as f:
            raw_mem = json.load(f)
        for uid, rec in (raw_mem or {}).items():
            if not isinstance(rec, dict):
                continue
            notes = rec.get("notes") or []
            nick = ""
            pr = prof.get(str(uid))
            if isinstance(pr, dict):
                nn = pr.get("nicknames") or []
                nick = str(nn[0]) if nn else ""
            for n in notes[:8]:
                if isinstance(n, dict):
                    memory.append({"uid": str(uid), "nick": nick,
                                   "text": str(n.get("text") or "")[:120],
                                   "hits": int(n.get("hits") or 1),
                                   "source": str(n.get("source") or "auto")})
    except (OSError, ValueError):
        pass
    memory_state = {}
    try:
        with open(MEMORY_STATE_FILE, encoding="utf-8") as f:
            memory_state = json.load(f)
    except (OSError, ValueError):
        pass

    llm = {"mode": "hermes", "model": "", "default": agent_default_model()}
    try:
        with open(LLM_CFG, encoding="utf-8") as f:
            c = json.load(f)
        if isinstance(c, dict) and c.get("mode") in (
                "cli", "hermes", "gemini", "openrouter", "opencode-go"):
            mode = "hermes" if c["mode"] == "cli" else c["mode"]
            llm = {"mode": mode, "default": agent_default_model(),
                   "model": str(c.get("model") or "")[:128]}
    except (OSError, ValueError):
        pass

    last_llm = {}
    try:
        with open(LLM_LAST, encoding="utf-8") as f:
            c = json.load(f)
        if isinstance(c, dict) and c.get("mode"):
            last_llm = {"mode": str(c["mode"])[:16],
                        "model": str(c.get("model") or "")[:128],
                        "fallback": bool(c.get("fallback")),
                        "ts": int(c.get("ts") or 0)}
    except (OSError, ValueError):
        pass

    # лента обращений: если watcher оставил свежий снимок из API чата —
    # берём его (там точное время и адресат, ничего не теряется), иначе лог
    feed = []
    feed_from = 0
    try:
        with open(os.path.join(BOT_DIR, "talk_feed.json"),
                  encoding="utf-8", errors="replace") as f:
            fd = json.load(f)
        if (isinstance(fd, dict) and isinstance(fd.get("items"), list)
                and now - float(fd.get("updated") or 0) < 900):
            for it in fd["items"]:
                if not isinstance(it, dict):
                    continue
                try:
                    ts = int(it.get("ts") or 0)
                except (TypeError, ValueError):
                    continue
                if ts <= 0:
                    continue
                feed.append({
                    "dir": "in" if it.get("dir") == "in" else "out",
                    "d": time.strftime("%Y-%m-%d", time.gmtime(ts + 3 * 3600)),
                    "t": time.strftime("%H:%M", time.gmtime(ts + 3 * 3600)),
                    "ts": ts,
                    # исходящая реплика без адресата — это «ко всем»
                    # (ручная кнопка или ambient): иначе в ленте рисуется
                    # пустая стрелка «Авоська →»
                    "nick": (str(it.get("nick") or "").strip()
                             or ("ко всем"
                                 if it.get("dir") != "in" else ""))[:80],
                    "text": str(it.get("text") or "")[:4000],
                })
        try:
            feed_from = int(fd.get("fromTs") or 0)
        except (TypeError, ValueError):
            feed_from = 0
    except (OSError, ValueError, TypeError):
        feed = []
    if feed and not feed_from:
        feed_from = feed[0]["ts"]
    if feed:
        today_msgs = [m for m in feed if m["ts"] >= now - 86400][-400:]
        in_today = sum(1 for m in today_msgs if m["dir"] == "in")
        out_today = sum(1 for m in today_msgs if m["dir"] == "out")
        # лента из API надёжнее лога (лог может терять строки) — топ считаем оттуда
        top_today = {}
        for m in today_msgs:
            if m.get("dir") == "in" and m.get("nick"):
                top_today[m["nick"]] = top_today.get(m["nick"], 0) + 1
        top_today = dict(sorted(top_today.items(),
                                key=lambda kv: -kv[1])[:20])

    def _pct(vals, q):
        if not vals:
            return None
        s = sorted(vals)
        return s[min(int(len(s) * q), len(s) - 1)]

    health = {
        "lat": {"n": len(lat_samples), "p50": _pct(lat_samples, 0.5),
                "p90": _pct(lat_samples, 0.9), "p99": _pct(lat_samples, 0.99)},
        "style_hits": style_hits, "img_fail": img_fail,
        "backup_age_h": backup_age_h,
    }

    data = {
        "state": state, "pause": os.path.exists(PAUSE_FILE),
        "watcher": bool(w), "chromium": bool(chrome_pids),
        "transport": ("api" if os.path.exists(os.path.join(
            BOT_DIR, "talk_api_mode")) else "cdp"),
        "watcher_pid": (w[0] if w else 0), "age": age,
        "uptime": proc_uptime(w[0]) if w else "",
        "in": cnt_in, "out": cnt_out,
        "in_today": in_today, "out_today": out_today,
        "err": cnt_err, "known": known,
        "refresh_state": refresh_state,
        "say": say_state,
        "dry": dry_res,
        "ambient_on": not os.path.exists(NO_AMBIENT_FILE),
        "ambient_today": int(ambient_info.get("count") or 0),
        "ambient_next": int(ambient_info.get("nextAt") or 0),
        "ambient_cfg": ambient_cfg,
        "ambience": ambience, "ambience_len": len(ambience),
        "ambience_custom": ambience_custom,
        "bait_on": bait,
        "people": len(people_cards), "people_list": people_cards,
        "people_empty": people_empty,
        "feed_from": feed_from,
        # «Топ собеседников» — за сутки, иначе цифры копятся за весь лог
        # и перестают соответствовать соседнему блоку «за 24 часа»
        "top": sorted(top_today.items(), key=lambda kv: -kv[1])[:8],
        # «top_all» (топ за весь лог) убран: он требовал разбора всех 52 тысяч
        # строк и при этом не читался фронтендом ни разу.
        "last": last_msgs[-12:],
        "today": today_msgs[-400:],
        "daily": spark,
        "tail": tail, "tail_err": tail_err,
        "outcomes": bot_outcomes_summary(72),
        "persona": persona, "persona_len": len(persona),
        "persona_history": persona_history,
        "mood": bot_mood_state(),
        "memory": memory,
        "memory_on": not os.path.exists(NO_MEMORY_FILE),
        "memory_state": memory_state,
        # выключатели пересказа/шёпота/настроения/аналитики
        "recap_on": not os.path.exists(NO_RECAP_FILE),
        "whisper_on": not os.path.exists(NO_WHISPER_FILE),
        "mood_on": not os.path.exists(NO_MOOD_FILE),
        "stats_on": not os.path.exists(NO_STATS_FILE),
        "voice_on": not os.path.exists(NO_VOICE_FILE),
        "smile_on": not os.path.exists(NO_SMILE_FILE),
        "guard_on": not os.path.exists(NO_GUARD_FILE),
        # оператор бота (uid 95937): когда последний раз писал в чат
        "operator": operator_info(),
        # личность включена или выключена с пульта
        "persona_on": not os.path.exists(NO_PERSONA_FILE),
        "llm": llm, "last_llm": last_llm,
        # расход модели: вызовы и токены за сутки (файл пишет watcher)
        "usage": bot_usage(),
        "chat": chat,
        "chat_in_room": in_room,
        "autologin_off": os.path.exists(AUTOLOGIN_OFF),
        "search": {"enabled": not os.path.exists(NO_SEARCH_FILE),
                   "today": search_today, "last": last_search,
                   "date": msk_date, "items": search_items},
        # картинки: отдельный выключатель, поиск при этом работает
        "images": {"enabled": not os.path.exists(NO_IMAGES_FILE),
                   "archive": img_archive_stats(),
                   "draw": bot_draw_usage()},
        # жёсткий фильтр 18+ в коде бота, отключить его с пульта нельзя
        "filters": {"nsfw": True},
        # shadow-обучение: кандидаты уроков и решения оператора
        "feedback": bot_feedback_list(),
        "proactive": bot_proactive_get(),
        "proactive_block": bot_proactive_blocks(),
        "proactive_status": bot_proactive_status(),
        "health": health,
    }
    _bot_cache["ts"] = now
    _bot_cache["data"] = data
    return data


def bot_persona_save(text):
    """Атомарная запись основного текста персоны; разделы не перезаписываем."""
    t = str(text or "").replace("\r", "")
    t = re.sub(r"[\x00-\x09\x0b\x0c\x0e-\x1f\x7f]", "", t).strip()
    if len(t) < 10:
        return False, "слишком короткий текст (минимум 10 символов)", ""
    if len(t) > 10000:
        return False, "слишком длинный текст (максимум 10000 символов)", ""
    old_raw = persona_read_raw()
    parts = persona_parse(old_raw)
    parts["MAIN"] = t
    new_raw = persona_compose(parts)
    # журнал правок: diff всего файла (включая разделы), сбой журнала не роняет запись
    try:
        if old_raw.strip() != new_raw.strip():
            diff = "".join(difflib.unified_diff(
                old_raw.splitlines(True), new_raw.splitlines(True),
                fromfile="было", tofile="стало", n=1))
            if len(diff) > 4000:
                diff = diff[:4000] + "\n… (обрезано)"
            hist = os.path.join(BOT_DIR, "talk_persona_history.jsonl")
            rows = []
            try:
                with open(hist, encoding="utf-8", errors="replace") as f:
                    rows = [r for r in f if r.strip()]
            except OSError:
                pass
            rows.append(json.dumps({"ts": int(time.time() * 1000),
                                    "len": len(t), "diff": diff},
                                   ensure_ascii=False) + "\n")
            tmp_h = hist + ".tmp"
            with open(tmp_h, "w", encoding="utf-8") as f:
                f.writelines(rows[-100:])
            os.chmod(tmp_h, 0o644)
            os.replace(tmp_h, hist)
    except (OSError, ValueError):
        pass
    persona_write_raw(new_raw)
    return True, ("персону сохранил, бот подхватит со следующего ответа (%d символов)"
                  % len(t)), t


def agent_default_model():
    """Дефолтная модель hermes-агента из config.yaml (для подписи «Гермес»)."""
    try:
        with open(HERMES_CONFIG, encoding="utf-8", errors="replace") as f:
            for line in f:
                ls = line.strip()
                if ls.startswith("default:"):
                    return str(ls.split(":", 1)[1].strip())[:80]
    except OSError:
        pass
    return "?"


def provider_models(provider):
    """Список моделей для switchера: hermes/gemini/openrouter.
    gemini — из кэша агента, openrouter — живой с OR, hermes — пусто
    (агент берёт свою дефолтную модель, см. agent_default_model())."""
    if provider == "gemini":
        try:
            with open(PROVIDER_MODELS_CACHE, encoding="utf-8",
                      errors="replace") as f:
                c = json.load(f)
            ms = (c.get("gemini") or {}).get("models") or []
            out = []
            for m in ms:
                mid = m if isinstance(m, str) else str(m.get("id", ""))[:96]
                if mid:
                    out.append([mid, ""])
            return out
        except (OSError, ValueError):
            return None
    if provider == "openrouter":
        return or_model_list()
    if provider == "opencode-go":
        return oc_model_list()
    return []  # hermes: модель не выбирается — дефолт агента


def bot_model_save(mode, model):
    """Записывает talk_llm.json: {"mode":..., "model":...}. Watcher читает
    конфиг на каждый ответ — смена подействует без рестарта.
    hermes = дефолт агента; gemini = hermes CLI c -m/--provider gemini;
    openrouter = прямой fetch с ключом."""
    if mode == "cli":
        mode = "hermes"  # старое имя режима
    if mode not in ("hermes", "gemini", "openrouter", "opencode-go"):
        return False, "режим должен быть hermes, gemini, openrouter или opencode-go"
    m = (model or "").strip()[:128]
    if mode == "gemini":
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{2,96}", m):
            return False, ("неверный формат модели gemini — без слэша, "
                           "пример: gemini-3.7-flash")
    elif mode == "opencode-go":
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{2,96}", m):
            return False, "неверный формат id модели Go (пример: hy4-flash-free)"
        if not os.path.exists(OC_KEY_FILE):
            return False, "не нашелся ключ OpenCode Go (%s)" % OC_KEY_FILE
    elif mode == "openrouter":
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._~:-]*/[A-Za-z0-9.]"
                            r"(?:[A-Za-z0-9._~:/-]{1,120})?", m) \
                or ".." in m:
            return False, ("неверный формат id модели "
                           "(пример: z-ai/glm-5.3-flash)")
        if not os.path.exists(LLM_KEY_FILE):
            return False, "не нашелся ключ OpenRouter (%s)" % LLM_KEY_FILE
    else:
        m = ""  # hermes: модель не задаём, дефолт агента
    data = {"mode": mode, "model": m}
    tmp = LLM_CFG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    # как в bot_persona_save: без явного chmod temp-файл остаётся 0600
    # (umask 0027 у homepage.service), и ежедневный бэкап от root без
    # CAP_DAC_READ_SEARCH падает на cp: cannot open talk_llm.json
    os.chmod(tmp, 0o644)
    os.replace(tmp, LLM_CFG)
    _bot_cache["ts"] = 0.0
    msg = {"hermes": "перевёл Авоську на дефолт агента hermes "
                     "(%s), без рестарта" % agent_default_model(),
           "gemini": "модель Google: %s — со следующего ответа, "
                     "без рестарта" % m,
           "openrouter": "модель OpenRouter: %s — со следующего ответа, "
                         "без рестарта (поиск и картинки всё равно через Gemini)" % m,
           "opencode-go": "модель OpenCode Go: %s — со следующего ответа, "
                          "без рестарта (поиск и картинки всё равно через Gemini)" % m}[mode]
    return True, msg


def or_model_list():
    """Список моделей OpenRouter (сервером, с кэшем 30 мин): [ [id, цена], ... ]"""
    import urllib.request
    now = time.time()
    if or_models_cache["data"] and now - or_models_cache["ts"] < 1800:
        return or_models_cache["data"]
    key = ""
    try:
        with open(LLM_KEY_FILE, encoding="utf-8", errors="replace") as f:
            key = f.read().strip()
    except OSError:
        pass
    if not key:
        return None
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/models",
        headers={"Authorization": "Bearer " + key})
    out = None
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            data = json.load(r)
        out = []
        for mo in data.get("data", []):
            p = (mo.get("pricing") or {}).get("prompt", "")
            price = "free" if str(p) in ("0", "0.0", "") else \
                "$" + (("%f" % float(p)).rstrip("0").rstrip("."))
            if mo.get("id"):
                out.append([mo["id"], price])
        # бесплатные сверху, далее по алфавиту
        out.sort(key=lambda x: (x[1] != "free", x[0].lower()))
        or_models_cache["ts"] = now
        or_models_cache["data"] = out
    except (OSError, ValueError):
        return None
    if not out:
        return None
    return out


def oc_model_list():
    """Список моделей OpenCode Go (сервером, кэш 30 мин): [ [id, цена], ... ]"""
    import urllib.request
    now = time.time()
    if oc_models_cache["data"] and now - oc_models_cache["ts"] < 1800:
        return oc_models_cache["data"]
    key = ""
    try:
        with open(OC_KEY_FILE, encoding="utf-8", errors="replace") as f:
            key = f.read().strip()
    except OSError:
        pass
    if not key:
        return None
    req = urllib.request.Request(
        "https://opencode.ai/inference/go/v1/models",
        headers={"Authorization": "Bearer " + key,
                 "User-Agent": "avoska-pult/1.0"})
    out = None
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            data = json.load(r)
        out = []
        for mo in data.get("data", []):
            price = "Go"
            cost = ((mo.get("cost") or {}).get("text") or {})
            p = (cost.get("input") or {}).get("price", "")
            if str(p) in ("0", "0.0", ""):
                price = "free"
            if mo.get("id"):
                out.append([mo["id"], price])
        out.sort(key=lambda x: (x[1] != "free", x[0].lower()))
        oc_models_cache["ts"] = now
        oc_models_cache["data"] = out
    except (OSError, ValueError):
        return None
    if not out:
        return None
    return out


def bot_chat_state():
    """Последнее известное состояние входа в чат (пишет avoska-chat-auth.js)."""
    try:
        with open(CHAT_STATE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def bot_chat_auth(cmd):
    """Вход/выход аккаунта Авоськи через CDP. Пароль достаёт root-скрипт
    из vault, страница его не видит."""
    if cmd not in ("login", "logout", "status"):
        return False, "неизвестная команда"
    try:
        p = subprocess.run(["sudo", "-n", CHAT_AUTH, cmd],
                           capture_output=True, text=True, timeout=70)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, "не удалось выполнить: %s" % e
    lines = (p.stdout or "").strip().splitlines()
    try:
        j = json.loads(lines[-1]) if lines else {}
    except ValueError:
        return False, "некорректный ответ скрипта"
    ok = bool(j.get("ok"))
    # флаг автовхода: пока пользователь сам не вошёл обратно, health-check
    # не должен входить в аккаунт сам (иначе «Выйти из аккаунта» отменяется)
    try:
        if cmd == "logout" and ok:
            open(AUTOLOGIN_OFF, "w").close()
        elif cmd == "login":
            try:
                os.remove(AUTOLOGIN_OFF)
            except OSError:
                pass
    except OSError:
        pass
    return ok, str(j.get("msg") or
                   ("готово" if ok else "ошибка"))


def bot_cmd(cmd):
    """Пауза можно прямо отсюда, вкл/выкл — через ctl-скрипт (в фоне)."""
    if cmd == "pause_on":
        open(PAUSE_FILE, "w").close()
        return True, "пауза: бот следит, но молчит"
    if cmd == "pause_off":
        try:
            os.unlink(PAUSE_FILE)
        except FileNotFoundError:
            pass
        return True, "пауза снята"
    if cmd == "search_off":
        open(NO_SEARCH_FILE, "w").close()
        return True, "поиск выключен — бот ответит по своим знаниям"
    if cmd == "search_on":
        try:
            os.unlink(NO_SEARCH_FILE)
        except FileNotFoundError:
            pass
        return True, "поиск включён"
    if cmd == "images_off":
        open(NO_IMAGES_FILE, "w").close()
        return True, "картинки выключены — бот больше не присылает фото"
    if cmd == "images_on":
        try:
            os.unlink(NO_IMAGES_FILE)
        except FileNotFoundError:
            pass
        return True, "картинки включены"
    if cmd == "persona_off":
        open(NO_PERSONA_FILE, "w").close()
        return True, "личность выключена — бот отвечает как прямой Gemini, без образа Авоськи"
    if cmd == "persona_on":
        try:
            os.unlink(NO_PERSONA_FILE)
        except FileNotFoundError:
            pass
        return True, "личность включена"
    if cmd == "ambient_off":
        open(NO_AMBIENT_FILE, "w").close()
        return True, "реплики ко всем выключены — бот отвечает только по делу"
    if cmd == "ambient_on":
        try:
            os.unlink(NO_AMBIENT_FILE)
        except FileNotFoundError:
            pass
        return True, "реплики ко всем включены"
    if cmd == "bait_off":
        open(NO_BAIT_FILE, "w").close()
        return True, "байт выключен — реплики нейтральные"
    if cmd == "bait_on":
        try:
            os.unlink(NO_BAIT_FILE)
        except FileNotFoundError:
            pass
        return True, "байт включен — реплики провокационные"
    if cmd == "memory_off":
        open(NO_MEMORY_FILE, "w").close()
        return True, "память выключена — заметки не извлекаются и не подставляются"
    if cmd == "memory_on":
        try:
            os.unlink(NO_MEMORY_FILE)
        except FileNotFoundError:
            pass
        return True, "память включена"
    if cmd == "recap_off":
        open(NO_RECAP_FILE, "w").close()
        return True, "пересказ выключен — «что я пропустил?» уйдёт обычным ответом"
    if cmd == "recap_on":
        try:
            os.unlink(NO_RECAP_FILE)
        except FileNotFoundError:
            pass
        return True, "пересказ включён"
    if cmd == "whisper_off":
        open(NO_WHISPER_FILE, "w").close()
        return True, "шёпот выключен — приватные сообщения молча игнорируются"
    if cmd == "whisper_on":
        try:
            os.unlink(NO_WHISPER_FILE)
        except FileNotFoundError:
            pass
        return True, "шёпот включён"
    if cmd == "mood_off":
        open(NO_MOOD_FILE, "w").close()
        return True, "настроение выключено — бот отвечает ровно, без стиля"
    if cmd == "mood_on":
        try:
            os.unlink(NO_MOOD_FILE)
        except FileNotFoundError:
            pass
        return True, "настроение включено"
    if cmd == "stats_off":
        open(NO_STATS_FILE, "w").close()
        return True, "аналитика выключена — статистику чата не показываем"
    if cmd == "stats_on":
        try:
            os.unlink(NO_STATS_FILE)
        except FileNotFoundError:
            pass
        return True, "аналитика включена"
    if cmd == "voice_off":
        open(NO_VOICE_FILE, "w").close()
        return True, "голос и переспрос выключены — без примеров тона и DRY-проверки"
    if cmd == "voice_on":
        try:
            os.unlink(NO_VOICE_FILE)
        except FileNotFoundError:
            pass
        return True, "голос и переспрос включены"
    if cmd == "smile_off":
        open(NO_SMILE_FILE, "w").close()
        return True, "смайл-шаблоны выключены — на смайлы без слов бот молчит"
    if cmd == "smile_on":
        try:
            os.unlink(NO_SMILE_FILE)
        except FileNotFoundError:
            pass
        return True, "смайл-шаблоны включены"
    if cmd == "guard_off":
        open(NO_GUARD_FILE, "w").close()
        return True, "щит реплик выключен — грубость и повторы не отсекаются"
    if cmd == "guard_on":
        try:
            os.unlink(NO_GUARD_FILE)
        except FileNotFoundError:
            pass
        return True, "щит реплик включён"
    if cmd in ("on", "off", "restart"):
        try:
            subprocess.Popen([CTL, cmd],
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except OSError as e:
            return False, "не удалось запустить ctl: %s" % e
        return True, {"on": "запускаю бота…",
                      "off": "выключаю бота…",
                      "restart": "перезапускаю бота…"}[cmd]
    return False, "неизвестная команда"

PAGE = """<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Домашняя</title>
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<style>
__UI_TOKENS__
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--txt);font-family:var(--font);
 min-height:100vh;display:flex;flex-direction:column;align-items:center;padding:40px 16px}
h1{font-size:28px;margin-bottom:28px;font-weight:600}
.search{width:100%;max-width:620px;display:flex;margin-bottom:36px}
.search input{flex:1;padding:14px 18px;font-size:17px;border:none;border-radius:12px 0 0 12px;
 background:var(--card);color:var(--txt);outline:none;border:1px solid var(--border-soft)}
.search button{padding:14px 22px;font-size:16px;border:none;background:var(--accent);color:var(--accent-on);
 border-radius:0 12px 12px 0;cursor:pointer}
/* фокус с клавиатуры виден, пульсация уважает reduced-motion */
a:focus-visible,input:focus-visible,button:focus-visible{outline:2px solid var(--acc);outline-offset:2px}
textarea.off{opacity:.55}
@media (prefers-reduced-motion: reduce){.dot.pulse{animation:none}}
.srch-note{width:100%;max-width:620px;color:var(--dim);font-size:12px;margin:-26px 0 30px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:16px;width:100%;max-width:720px}
.card{background:var(--card);border:1px solid var(--border-soft);border-radius:14px;padding:20px;
 text-decoration:none;color:var(--txt);display:flex;flex-direction:column;gap:6px;transition:.15s}
.card:hover{border-color:var(--acc);transform:translateY(-2px)}
.card b{font-size:18px}.card span{color:var(--dim);font-size:13px}
.icon{font-size:26px}
.head{display:flex;align-items:baseline;gap:12px}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;background:var(--border);flex:none}
.dot.up{background:var(--ok)}.dot.down{background:var(--err)}
.dot.pulse{animation:pl 1.4s ease-in-out infinite}
.dot.locked{background:var(--surface-2);animation:none}
@keyframes pl{0%,100%{opacity:1}50%{opacity:.25}}
.stats{width:100%;max-width:720px;display:flex;flex-wrap:wrap;gap:18px;color:var(--dim);
 font-size:13px;margin-top:26px;padding-top:20px;border-top:1px solid var(--border-soft)}
.stats b{color:var(--acc);font-weight:600}
.legend{width:100%;max-width:720px;color:var(--dim);font-size:12px;margin-top:10px}
.infra-title{width:100%;max-width:720px;color:var(--dim);font-size:13px;
 letter-spacing:.06em;text-transform:uppercase;margin-top:44px}
.card.infra{cursor:default}
a.card.infra{cursor:pointer}
.card.infra .head{margin-bottom:2px}
button.tunnel{margin-top:8px;align-self:flex-start;padding:7px 12px;font-size:12px;
 border:none;border-radius:8px;background:var(--surface-2,var(--card));color:var(--txt);
 border:1px solid var(--border-soft);cursor:pointer;font-family:inherit}
button.tunnel:hover{border-color:var(--acc)}
@media (max-width:760px){
 button.tunnel,.search button,.search input{min-height:44px}
 button.tunnel{padding:10px 14px}
}
footer{margin-top:auto;padding-top:40px;color:var(--dim);font-size:12px}
.radio-box{margin:18px 0;padding:16px 20px;background:var(--card);border:1px solid var(--border-soft);border-radius:14px}
.radio-head{display:flex;align-items:center;gap:8px;margin-bottom:10px;font-size:16px}
.radio-now{color:var(--dim);font-size:13px}
.radio-box audio{width:100%;height:42px}
.radio-note{margin-top:8px;color:var(--dim);font-size:12px}
.radio-note a{color:var(--acc);text-decoration:none}
</style></head><body>__UI_THEME__
<h1>🖥️ Мой сервер</h1>
<form class="search" action="javascript:void(0)" onsubmit="goSearch()">
 <input id="q" placeholder="Поиск в SearXNG…" aria-label="поиск в SearXNG" autofocus>
 <button>Найти</button>
</form>
<div class="srch-note">поиск через твой SearXNG (откроется в новой вкладке)</div>

<div class="grid" id="grid">{{CARDS}}</div>
<div class="radio-box">
 <div class="radio-head"><span class="dot pulse" id="dot-radio"></span><b>📻 Радио ИнаяРеальность</b> <span class="radio-now" id="radio-now">эфир talk.grodno.by</span></div>
 <audio id="radio-player" controls preload="none" src="/radio"></audio>
 <div class="radio-note"><a href="/listen" target="_blank" rel="noopener">страница слушателя</a> · <a href="/dj" target="_blank" rel="noopener">диджейский пульт</a> · <a href="/radio" target="_blank" rel="noopener">сырой поток</a></div>
</div>
<div class="stats" id="stats"></div>
<div class="legend">точка = сервис отвечает. Обновляется каждые 15 секунд.</div>

<div class="infra-title">⚙️ Инфраструктура сервера</div>
<div class="grid" id="infragrid">{{INFRA}}</div>
<div class="legend">ссылки на 127.0.0.1 работают только при SSH-туннеле: кнопка «📋 туннель» копирует команду (поднять на своём ПК).</div>

<footer>torsed.online · домашняя страница сервера</footer>

<script>
function goSearch(){
 var q=document.getElementById('q').value.trim();
 if(q) window.open('https://search.torsed.online/search?q='+encodeURIComponent(q),'_blank');
}
// Живой статус: дёргаем /api/status, пока вкладка открыта.
function copyCmd(btn){
 var cmd=btn.getAttribute('data-cmd');
 if(navigator.clipboard){ navigator.clipboard.writeText(cmd).then(function(){
   btn.textContent='✅ скопировано'; setTimeout(function(){btn.textContent='📋 туннель';},1500);
 }); }
 else { /* fallback для http без clipboard-прав */
   var ta=document.createElement('textarea'); ta.value=cmd; document.body.appendChild(ta);
   ta.select(); document.execCommand('copy'); document.body.removeChild(ta);
   btn.textContent='✅ скопировано'; setTimeout(function(){btn.textContent='📋 туннель';},1500);
 }
}
function paint(st){
 var down=0;
 st.services.forEach(function(s){
  var el=document.getElementById('dot-'+s.key); if(!el) return;
  el.className='dot '+(s.up?'up':'down');
  el.title=s.name+(s.up?': отвечает':' молчит — порт '+s.port);
  if(!s.up) down++;
 });
 document.getElementById('stats').innerHTML =
  '<span>🟢 <b>'+(st.services.length-down)+'</b>/'+st.services.length+' сервисов</span>'+
  (down?'<span>🔴 <b>'+down+'</b> лежит</span>':'')+
  (st.mem!=null?'<span>🧠 Память <b>'+st.mem+'%</b></span>':'')+
  (st.disk!=null?'<span>💾 Диск <b>'+st.disk+'%</b></span>':'')+
  (st.up?'<span>⏱ В работе <b>'+st.up+'</b></span>':'')+
  (st.load!=null?'<span>📈 Нагрузка <b>'+st.load+'</b></span>':'');
}
// 401 = пароль не введён. Раньше это молча глоталось: точки пульсировали
// вечно, строка статуса оставалась пустой, а выглядело это как «всё ок».
var API=location.origin; // см. комментарий на странице бота: креды в URL
function statusLocked(){
 var st=document.getElementById('stats');
 st.innerHTML='<span>🔒 статус скрыт — нужен пароль</span>';
 var dots=document.querySelectorAll('.dot');
 for(var i=0;i<dots.length;i++){
  dots[i].classList.remove('pulse');
  dots[i].classList.add('locked');
  dots[i].title='статус скрыт: введите пароль на странице сервиса';
 }
}
function poll(){ fetch(API+'/api/status',{cache:'no-store'}).then(function(r){
  if(r.status===401){ statusLocked(); return null; }
  if(!r.ok) throw new Error('http '+r.status);
  return r.json();
 }).then(function(st){ if(st) paint(st); })
 .catch(function(){ /* сеть молчит — следующая попытка через 15 с */ }); }
poll(); setInterval(function(){ if(!document.hidden) poll(); }, 15000);
</script>
</body></html>"""
PAGE = PAGE.replace("__UI_TOKENS__", UI_TOKENS_THEME_ALL).replace("__UI_THEME__", UI_THEME_JS + UI_THEME_BTN)


BOT_PAGE = """<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Авоська</title>
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<style>
__UI_TOKENS__
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--txt);font-family:var(--font);
 min-height:100vh;display:flex;flex-direction:column;align-items:center;padding:40px 16px}
a{color:var(--acc);text-decoration:none}
a:hover{text-decoration:underline}
a:focus-visible,button:focus-visible{outline:2px solid var(--acc);outline-offset:2px}
textarea.off{opacity:.55}
h1{font-size:28px;margin-bottom:20px;font-weight:600}
.foxmark{display:inline-flex;width:30px;height:30px;border-radius:50%;
 align-items:center;justify-content:center;background:var(--acc);color:var(--acc-on);
 font-size:17px;font-weight:700;vertical-align:2px;margin-right:6px}
.top{width:100%;max-width:720px;font-size:13px;margin-bottom:14px}
.state{width:100%;max-width:720px;background:var(--card);border:1px solid var(--border-soft);
 border-radius:14px;padding:16px 20px;display:flex;flex-direction:column;gap:0}
.staterow{display:flex;align-items:center;gap:14px;width:100%}
.dot{display:inline-block;width:10px;height:10px;border-radius:50%;background:var(--border);flex:none}
.dot.up{background:var(--ok)}.dot.hang{background:var(--warn)}
.dot.down{background:var(--bad)}
.dot.pulse{animation:pl 1.4s ease-in-out infinite}
@keyframes pl{0%,100%{opacity:1}50%{opacity:.25}}
@media (prefers-reduced-motion: reduce){.dot.pulse{animation:none}}
.state .name{font-weight:600;font-size:17px}
.state .sub{color:var(--dim);font-size:13px}
.badge{margin-left:auto;color:var(--warn);font-size:13px;border:1px solid var(--warn);
 border-radius:8px;padding:3px 9px}
/* карточки-секции пульта: одна ширина, ровные отступы, заголовок-кикер */
.card{width:100%;max-width:720px;background:var(--card);border:1px solid var(--border-soft);
 border-radius:14px;padding:14px 18px;margin-top:14px}
.kick{font-size:11px;letter-spacing:.08em;text-transform:uppercase;
 color:var(--dim);margin-bottom:10px}
.btnrow{display:flex;flex-wrap:wrap;gap:10px;align-items:center}
.btnrow+.btnrow{margin-top:10px}
button{padding:10px 18px;font-size:15px;border:none;border-radius:10px;
 background:var(--accent);color:var(--accent-on);cursor:pointer;font-family:inherit}
button.gray{background:var(--card);border:1px solid var(--border);color:var(--txt)}
button.gray:hover:not(:disabled){background:var(--surface-2-hover);
 border-color:var(--acc)}
button.red{background:var(--danger);color:var(--accent-on)}
button:disabled{opacity:.45;cursor:default}
.btnrow select{min-width:0;background:var(--surface-2);color:var(--txt);
 border:1px solid var(--border);border-radius:10px;padding:10px 12px;
 font-family:inherit;font-size:14px}
.btnrow #bmodel{flex:1;min-width:230px}
.btnrow select:disabled{opacity:.55}
/* таблица возможностей: имя · статус · кнопка, цифры — строкой под рядом */
.feat{display:flex;align-items:center;gap:12px;flex-wrap:wrap;padding:9px 0}
.feat+.feat{border-top:1px solid var(--border-soft)}
.feat .fname{font-size:14px;font-weight:600;width:130px;flex:none}
.feat .fstate{font-size:13px;flex:1;min-width:110px}
.feat button{padding:7px 14px;font-size:13px;border-radius:9px}
/* блок «Реплики ко всем»: инпуты частоты компактнее обычных кнопок */
.fnum input[type=number]{width:64px;padding:5px 8px;font-size:13px;
 border:1px solid var(--border);border-radius:8px;background:var(--surface-2);
 color:var(--txt);font-family:inherit}
.fnum input[type=number]:focus{outline:2px solid var(--acc);outline-offset:-2px}
#bambientcfg{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.fnum{width:100%;padding:2px 0 8px 130px;color:var(--dim);font-size:12px}
#barch,#bdrawcnt{color:var(--txt);font-weight:600}
@media (max-width:560px){.fnum{padding-left:0}}
/* мета-строки в карточке состояния: чат и мозг — по одной строке */
.statemeta{margin-top:12px;padding-top:10px;border-top:1px solid var(--border-soft);
 display:flex;flex-direction:column;gap:5px;font-size:13px;color:var(--dim);line-height:1.5}
.statemeta b{color:var(--txt);font-weight:600}
.note{color:var(--dim);font-size:12px;margin-top:10px;min-height:16px}
/* пояснение под блоком провайдера: свой класс, потому что .srch-note есть
   только в CSS главной страницы и на /bot не применяется */
.pnote{color:var(--dim);font-size:12px;margin-top:10px;line-height:1.5}
.stats{width:100%;max-width:720px;display:flex;flex-wrap:wrap;gap:8px 18px;
 color:var(--dim);font-size:13px}
.stats b{color:var(--acc);font-weight:600}
.spark{width:100%;max-width:720px;margin-top:12px;color:var(--dim);font-size:12px}
.spark svg{display:block;margin-top:6px}
/* лог расходов модели */
.usage{width:100%;max-width:720px;background:var(--card);border:1px solid var(--border-soft);
 border-radius:14px;padding:14px 18px;font-size:13px;color:var(--dim);line-height:1.7}
.usage b{color:var(--txt);font-weight:600}
.usage .bar{height:8px;background:var(--surface-2);border-radius:6px;overflow:hidden;margin:9px 0 3px}
.usage .bar i{display:block;height:100%;background:var(--acc)}
.usage .bar.warn i{background:var(--warn)}
.usage .bar.bad i{background:var(--bad)}
.usage table{width:100%;border-collapse:collapse;font-size:12px;margin-top:12px}
.usage td{padding:4px 0;border-bottom:1px solid var(--border-soft);color:var(--dim)}
.usage tr:last-child td{border-bottom:none}
.usage td.n{text-align:right;white-space:nowrap;color:var(--txt)}
.usage .tblwrap{max-height:260px;overflow:auto;overscroll-behavior:contain;
 margin:12px -4px 0;padding:0 4px}
/* сводка в заголовке спойлера — чтобы видеть расход, не раскрывая блок */
summary .ushort{color:var(--txt);font-weight:600;margin-left:8px}
summary .ushort.warn{color:var(--warn)}
summary .ushort.bad{color:var(--bad)}
.msgs{background:var(--inset);border:1px solid var(--border-soft);border-radius:12px;padding:6px 16px}
.msgs.day{max-height:420px;overflow:auto;overscroll-behavior:contain}
.msgs div{padding:8px 0;border-bottom:1px solid var(--border-soft);font-size:14px}
.msgs div:last-child{border-bottom:none}
.msgs .t{color:var(--dim);font-size:12px;margin-right:8px}
.msgs .n{font-weight:600}
.msgs .dir-in .n{color:var(--header-link)}
.msgs .dir-out .n{color:var(--ok)}
details{width:100%;max-width:720px;background:var(--card);border:1px solid var(--border-soft);
 border-radius:14px;padding:12px 18px;margin-top:16px}
/* сгруппированные свёрнутые разделы внутри карточки (Анкеты, Журнал):
   без отдельных рамок, разделитель сверху, у первого — без него */
details.flat{max-width:none;border:none;border-radius:0;padding:10px 2px;margin:0;
 border-top:1px solid var(--border-soft)}
details.flat:first-of-type{border-top:none}
summary{cursor:pointer;color:var(--dim);font-size:14px}
summary::-webkit-details-marker{display:none}
details .body{margin-top:10px;font-size:14px}
pre{white-space:pre-wrap;word-break:break-word;color:var(--dim);font-size:12px;
 background:var(--inset);border:1px solid var(--border-soft);border-radius:10px;padding:10px 12px;
 max-height:340px;overflow:auto;margin-top:8px}
ol.top-list li{margin:4px 0 4px 18px}
/* карточки анкет: фото, ники, поля таблицей, история «было/стало» */
.pcard{display:flex;gap:10px;margin:8px 0;padding:8px;border:1px solid var(--dim);
 border-radius:8px;align-items:flex-start}
.pava{width:56px;height:56px;border-radius:8px;object-fit:cover;flex:none}
.pbody{min-width:0;flex:1}
.pnick{font-weight:600;color:var(--txt)}
.pnicks-dim{font-size:.85em;color:var(--dim)}
.ptable{border-collapse:collapse;margin:4px 0;font-size:.9em}
.ptable td{padding:1px 10px 1px 0;vertical-align:top}
.ptable td:first-child{color:var(--dim);white-space:nowrap}
.phist{font-size:.85em;color:var(--dim);margin:2px 0}
.prefresh{border:1px solid var(--dim);background:none;color:var(--dim);
 border-radius:6px;padding:1px 7px;cursor:pointer;font-size:.9em;flex:none}
.prefresh:hover{color:var(--txt);border-color:var(--txt)}
.known div{margin:4px 0}
.known b{color:var(--txt)}
.sbox{width:100%;max-width:720px;max-height:150px;overflow-y:scroll;overflow-x:hidden;
 background:var(--inset);border:1px solid var(--border-soft);border-radius:10px;padding:8px 6px 8px 10px;
 font-size:12px;line-height:1.5;margin-top:8px;scrollbar-gutter:stable}
/* Chromium: свои ползунки (нативные сюда не подмешиваются) */
.sbox::-webkit-scrollbar{width:10px}
.sbox::-webkit-scrollbar-track{background:var(--inset);border-radius:8px}
.sbox::-webkit-scrollbar-thumb{background:var(--acc);border-radius:8px;
 border:2px solid var(--inset);min-height:28px}
.sbox::-webkit-scrollbar-thumb:hover{background:var(--accent-hover)}
.sbox::-webkit-scrollbar-button{display:none}
/* Firefox: стандартные свойства (::-webkit-* он не понимает) */
@supports (-moz-appearance:none){
 .sbox{scrollbar-width:thin;scrollbar-color:var(--acc) var(--inset)}
}
.sbox .stime{color:var(--dim);font-variant-numeric:tabular-nums;margin-right:4px}
.sbox .sms{color:var(--dim);font-variant-numeric:tabular-nums;white-space:nowrap}
.sbox .sn{color:var(--acc)}
.sbox .dim{color:var(--dim)}
textarea{width:100%;min-height:260px;background:var(--inset);color:var(--txt);
 border:1px solid var(--border-soft);border-radius:10px;padding:10px 12px;
 font:12px/1.5 var(--font-mono);resize:vertical}
textarea:focus{outline:2px solid var(--acc);outline-offset:-2px}
textarea.dirty{border-color:var(--warn)}
.pbar{display:flex;gap:10px;align-items:center;margin-top:8px;flex-wrap:wrap}
.pbar .dim{color:var(--dim);font-size:12px}
footer{margin-top:auto;padding-top:40px;color:var(--dim);font-size:12px}
@media (max-width:760px){
 .feat button,.prefresh,summary,.btnrow select,.btnrow button{min-height:44px}
 .feat button,.prefresh{padding:10px 14px}
 .fnum input[type=number]{min-height:44px;font-size:16px}
 .top a{display:inline-flex;align-items:center;min-height:44px}
}
</style></head>
<body>__UI_THEME__
<div class="top"><a href="/">← на главную</a> · <a
 href="https://talk.grodno.by/chat" target="_blank" rel="noopener">→ сам чат</a> · <a
 href="/rainbow">🌈 радуга для чата</a></div>
<h1><span class="foxmark">A</span>Авоська</h1>

<div class="state">
 <div class="staterow">
  <span class="dot pulse" id="bdot"></span>
  <span><span class="name" id="bname">…</span><br>
   <span class="sub" id="bsub">проверяю</span></span>
  <span class="badge" id="bpause" style="display:none">⏸ пауза</span>
 </div>
 <div class="statemeta">
  <span id="bchatline">чат: проверяю…</span>
  <span id="bllm">🧠 …</span>
 </div>
</div>

<div class="card">
 <div class="kick">Управление</div>
 <div class="btnrow">
  <button id="b-on">▶ Вкл</button>
  <button id="b-off" class="red">⏹ Откл</button>
  <button id="b-restart" class="red">🔄 Перезапуск</button>
  <button id="b-pause" class="gray">⏸ Пауза</button>
 </div>
 <div class="btnrow" id="bchatrow">
  <button id="b-login" class="gray">🔑 Войти в чат</button>
  <button id="b-logout" class="red">🚪 Выйти из аккаунта</button>
 </div>
 <div class="note" id="btransport"></div>
 <div class="note" id="bnote"></div>
</div>

<div class="card">
 <div class="kick">Реплики ко всем</div>
 <div class="feat">
  <span class="fname">💬 Реплики</span>
  <span class="fstate" id="bambient">…</span>
  <button id="b-ambient-toggle" class="gray">…</button>
 </div>
 <div class="feat">
  <span class="fname">🔥 Байт</span>
  <span class="fstate" id="bbait">…</span>
  <button id="b-bait-toggle" class="gray">…</button>
 </div>
 <div class="fnum" id="bambientcfg">
  авто: <span id="b-anext">…</span> · каждые
  <input type="number" id="b-amin" min="5" max="720" step="5" aria-label="минимум минут между репликами">–
  <input type="number" id="b-amax" min="5" max="1440" step="5" aria-label="максимум минут между репликами"> мин,
  не более <input type="number" id="b-aper" min="0" max="100" step="1" aria-label="реплик в сутки"> в сутки
  <button id="b-asave" class="gray" title="сохранить частоту">💾 Сохранить частоту</button>
 </div>
 <div class="fnum" id="bquietrow" style="margin-top:6px">
  <label><input type="checkbox" id="bquieton"> Тихие часы</label>
  <span id="bquietoff">не задано — реплики и ночью</span>
  <span id="bquietfields" style="display:none">
   с <input type="time" id="b-aquietfrom" aria-label="тихие часы: начало">
   до <input type="time" id="b-aquietto" aria-label="тихие часы: конец"> (Минск)
  </span>
 </div>
 <textarea id="bambience" spellcheck="false" style="min-height:110px"
  placeholder="промпт реплик…"></textarea>
 <div class="pbar">
  <span class="dim" id="bamblen"></span>
  <button id="b-amsave">💾 Сохранить промпт</button>
  <span class="dim" id="bambhint">…</span>
 </div>
 <div class="btnrow">
  <button id="b-say" title="сказать что-нибудь ко всем прямо сейчас">💬 СКАЗАТЬ РЕПЛИКУ</button>
  <button id="b-statssay" class="gray" title="посчитать статистику чата и постить сводку ко всем">📊 АНАЛИТИКА В ЧАТ</button>
  <span class="dim" id="bsaystate"></span>
 </div>
 <div class="btnrow">
  <select id="b-statsblock" title="выбери блок — при наведении и внизу подсказка, что он значит"></select>
  <button id="b-statsone" class="gray" title="посчитать выбранный блок и отправить его в чат ко всем">➡️ БЛОК В ЧАТ</button>
  <span class="dim" id="bstatshint"></span>
 </div>
</div>

<div class="card">
 <div class="kick">Пробный прогон (dry-run)</div>
 <div class="note">Генерация ответа без отправки в чат. Затрагивает дневной лимит вызовов модели.</div>
 <div class="btnrow">
  <input type="text" id="bdrytext" placeholder="вопрос для проверки" style="flex:1;min-width:180px">
  <button id="b-dry-go" class="gray">🧪 Проверить</button>
 </div>
 <div class="sbox body" id="bdryres" style="margin-top:8px"><div>— ответа пока нет —</div></div>
</div>

<div class="card">
 <div class="kick">Возможности</div>
 <div class="feat">
  <span class="fname">🔍 Поиск</span>
  <span class="fstate" id="bsearch">…</span>
  <button id="b-search-toggle" class="gray">…</button>
 </div>
 <div class="feat">
  <span class="fname">📷 Картинки</span>
  <span class="fstate" id="bimages">…</span>
  <button id="b-images-toggle" class="gray">…</button>
 </div>
 <div class="feat">
  <span class="fname">📊 Аналитика чата</span>
  <span class="fstate" id="bstats">…</span>
  <span class="fstate" id="boutcomes">…</span>
  <button id="b-stats-toggle" class="gray">…</button>
 </div>
 <div class="fnum">18+ фильтр включён всегда · 🖼 архив:
  <span id="barch">…</span> · нарисовано за сутки:
  <span id="bdrawcnt">…</span> · нейронов CF: потрачено <span id="bdrawused">…</span> · осталось <span id="bdrawleft">…</span></div>
</div>

<div class="card">
 <div class="kick">Качество ответов</div>
 <div class="feat">
  <span class="fname">🗣 Голос и переспрос</span>
  <span class="fstate" id="bvoice">…</span>
  <button id="b-voice-toggle" class="gray">…</button>
 </div>
 <div class="fnum">примеры тона в промпте; сухой ответ ассистента переспрашивается живее (лог DRY)</div>
 <div class="feat">
  <span class="fname">😊 Смайл-шаблоны</span>
  <span class="fstate" id="bsmile">…</span>
  <button id="b-smile-toggle" class="gray">…</button>
 </div>
 <div class="fnum">на смайл без слов отвечает коротким шаблоном, модель не зовётся</div>
 <div class="feat">
  <span class="fname">🛡 Щит реплик</span>
  <span class="fstate" id="bguard">…</span>
  <button id="b-guard-toggle" class="gray">…</button>
 </div>
 <div class="fnum">реплики ко всем: без мата и оскорблений, без «хватит/опять», без повторов тем</div>
</div>

<div class="card">
 <div class="kick">Модель ответов</div>
 <div class="btnrow">
  <select id="bmode">
   <option value="gemini">Google Gemini</option>
   <option value="openrouter">OpenRouter (вручную)</option>
   <option value="opencode-go">OpenCode Go</option>
  </select>
  <select id="bmodel"><option value="">— выбери модель —</option></select>
  <button id="b-mset">Применить</button>
 </div>
 <div class="pnote">Выбор касается только первого ответа. Поиск, картинки и
 распознавание присланных картинок — всегда Google Gemini
 (gemini-3.5-flash-lite), автоматически не переключаются.</div>
</div>

<div class="card">
 <div class="kick">Личность — промпт</div>
 <span class="dim" id="bdirt" style="display:none">изменено — не сохранено!</span>
 <textarea id="bpersona" spellcheck="false"></textarea>
 <div class="pbar">
  <span class="dim" id="blen">символов: …</span>
  <button id="b-psave">💾 Сохранить</button>
  <button id="b-prevert" class="gray">↩ Отменить</button>
  <span class="dim">Ctrl+Enter — сохранить</span>
 </div>
 <details class="flat" id="bphistBox"><summary>История правок персоны<span class="ushort" id="bphistShort"></span></summary>
  <div class="sbox body" id="bphist"><div>— правок пока нет —</div></div>
 </details>
</div>

<div class="card">
 <div class="kick">Характер</div>
 <div class="feat">
  <span class="fname">🎭 Личность</span>
  <span class="fstate" id="bpersonastate">…</span>
  <button id="b-persona-toggle" class="gray">…</button>
 </div>
 <div class="fnum" id="bperhint">выключишь — бот отвечает как прямой Gemini, без образа</div>
 <div class="feat">
  <span class="fname">🎭 Настроение</span>
  <span class="fstate" id="bmood">…</span>
  <button id="b-mood-toggle" class="gray">…</button>
 </div>
 <div class="feat">
  <span class="fname">Сейчас</span>
  <span class="fstate" id="bmoodnow">…</span>
 </div>
 <div class="fnum" id="bmoodhint">авто — меняется сама по последним сообщениям чата</div>
 <div class="btnrow">
  <select id="bmoodkey" aria-label="настроение">
   <option value="calm">спокойная</option>
   <option value="prickly">колючая</option>
   <option value="cheerful">весёлая</option>
   <option value="bored">скучающая</option>
   <option value="curious">заинтересованная</option>
  </select>
  <input type="number" id="bmoodhours" min="1" max="24" step="1" value="4"
   aria-label="часов">
  <button id="bmoodset" class="gray">Задать</button>
  <button id="bmoodauto" class="gray">Вернуть авто</button>
 </div>
 <div class="note">Настроение меняет только стиль ответов, не характер и не правила личности. Дополнительных вызовов модели нет.</div>
</div>

<div class="card">
 <div class="kick">Общение один на один</div>
 <div class="feat">
  <span class="fname">🤫 Шёпот</span>
  <span class="fstate" id="bwhisper">…</span>
  <button id="b-whisper-toggle" class="gray">…</button>
 </div>
 <div class="fnum" id="bwhisperhint">приватные сообщения и их ответы — только между вами</div>
 <div class="feat">
  <span class="fname">📜 Пересказ</span>
  <span class="fstate" id="brecap">…</span>
  <button id="b-recap-toggle" class="gray">…</button>
 </div>
 <div class="fnum" id="brecaphint">«что я пропустил?» — сводка потока чата</div>
 <div class="feat">
  <span class="fname">🧠 Память</span>
  <span class="fstate" id="bmemory">…</span>
  <button id="b-memory-toggle" class="gray">…</button>
 </div>
 <div class="note">Только то, что говорилось в разговоре: темы, шутки, музыка. Возраст, город, внешность, работа и имена отсекаются. Подставляется по запросу о человеке или по теме сообщения, не чаще двух заметок.</div>
 <div class="sbox body" id="bmemorylist"><div>— заметок пока нет —</div></div>
 <div class="btnrow">
  <button id="bmemoryclear" class="red">Очистить всю память</button>
 </div>
</div>

<div class="card">
 <div class="kick">Самообучение — кандидаты уроков</div>
 <div class="note">Бот только предлагает. Ни один урок не меняет промпт, персону или код без твоего одобрения.</div>
 <div class="sbox body" id="bfeedbacklist"><div>— кандидатов пока нет —</div></div>
</div>

<div class="card">
 <div class="kick">Проактивность — вступление в беседу</div>
 <div class="feat">
  <span class="fname">💬 Режим</span>
  <span class="fstate" id="bproactivestate">…</span>
  <button id="b-proactive-toggle" class="gray">…</button>
 </div>
 <div class="note">По умолчанию выключено. Бот сам коротко вступает в разговор с тем, кто пишет в общей комнате, — только по контексту и с кулдауном.</div>
 <div class="btnrow">
  <label>раз в <input type="number" id="bprointerval" min="5" max="1440" style="width:64px"> мин</label>
  <label>тишина <input type="number" id="bproquiet" min="0" max="60" style="width:56px"> мин</label>
  <label>реплик от цели <input type="number" id="bprolines" min="1" max="10" style="width:48px"></label>
  <label>кулдаун ника <input type="number" id="bprocooldown" min="1" max="168" style="width:56px"> ч</label>
 </div>
 <div class="btnrow"><button id="bprosave" class="gray">💾 Сохранить настройки</button></div>
 <div class="note" id="bprostatus" style="margin-top:8px"></div>
 <div class="sbox body" id="bproblocked" style="margin-top:8px"><div>— заблокированных нет —</div></div>
</div>

<div class="card">
 <div class="kick">Пульс и здоровье</div>
 <div class="feat">
  <span class="fname">👤 Оператор</span>
  <span class="fstate" id="boperator">…</span>
 </div>
 <div class="stats" id="bstats"></div>
 <div class="spark" id="bspark"></div>
 <details class="flat" id="bhealthBox" style="margin-top:10px"><summary>Здоровье бота<span class="ushort" id="bhealthShort"></span></summary>
  <div class="usage body" id="bhealth"><div>— нет данных —</div></div>
 </details>
</div>

<div class="card">
 <div class="kick">Анкеты собеседников</div>
 <details class="flat"><summary>Известные собеседники
   <span class="ushort" id="bknickt"></span></summary>
  <input id="bknowq" placeholder="поиск по нику…" autocomplete="off"
   style="width:100%;max-width:280px;margin:6px 0;padding:4px 8px">
  <div class="known body" id="bknown"></div></details>
</div>

<div class="card journal">
 <div class="kick">Журнал</div>
 <details class="flat">
  <summary>🔍 Поиски за сутки <span class="ushort" id="bsearchlast"></span></summary>
  <div class="sbox body" id="bsearchlist"><span class="dim">за сутки поисков не было</span></div>
 </details>
 <details class="flat" id="busageBox"><summary>Расход модели за сутки<span class="ushort" id="busageShort"></span></summary>
  <div class="usage body" id="busage"><div>— нет данных —</div></div>
 </details>
 <details class="flat" id="bmsgsbox">
  <summary>Обращения к Авоське за 24 часа <span class="ushort" id="bmsgt"></span></summary>
  <div class="msgs day body" id="bmsgs"><div>— нет данных —</div></div>
 </details>
 <details class="flat"><summary>Топ собеседников <span class="ushort" id="btopt"></span></summary>
  <ol class="top-list body" id="btop"></ol></details>
 <details class="flat" id="bdet"><summary>Хвост лога <label style="margin-left:14px">
  <input type="checkbox" id="berr"> только ошибки</label></summary>
  <pre id="btail"></pre></details>
</div>

<footer><a href="/">torsed.online</a> · обновляется каждые 30 секунд</footer>

<script>
var $=id=>document.getElementById(id);
// запросы на чистый origin: если страница открыта как https://user:pass@…,
// браузер запрещает fetch с такой страницы — origin без кредов спасает
var API=location.origin;
function esc(s){return (''+s).replace(/[&<>"]/g,function(c){
 return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c];});}
// служебные маркеры бота в ленте для людей — мусор: [img=токен],
// [SEARCH:…] и т.п. вырезаем перед показом
function cleanMsg(s){
 return (''+(s||'')).replace(/\\[(?:img=[^\\]]{1,140}|(?:SEARCH|IMAGE|PFP|DRAW):[^\\]]{1,240})\\]/g,'').trim();
}

var ST=null, holdUntil=0, fastTimer=null, personaDirty=false, ambDirty=false,
 // отказ кнопки «Сказать реплику» («только что писали…») держим у кнопки:
 // состояние в talk_say_state его не содержит, и обычный опрос затёр бы
 sayHold=null;
 modelTouched=false, modelsCache={};

function agoShort(sec){
 // «298 с назад» не читается: до минуты — секунды, дальше минуты/часы
 if(sec<60) return Math.max(0,Math.round(sec))+' с назад';
 if(sec<5400) return Math.round(sec/60)+' мин назад';
 if(sec<172800) return Math.round(sec/3600)+' ч назад';
 return Math.round(sec/86400)+' дн назад';
}
function fmtTok(n){
 n=Number(n||0);
 if(n>=1e6) return (n/1e6).toFixed(n>=1e7?0:1)+'M';
 if(n>=1000) return (n/1000).toFixed(n>=1e5?0:1)+'K';
 return String(n);
}
function paintUsage(u){
 var e=$('busage'); if(!e) return;
 var sh=$('busageShort');
 if(!u||!u.calls){
  if(sh) sh.textContent='';
  e.innerHTML='<div>сегодня вызовов модели ещё не было</div>'; return;
 }
 var L=u.limits||{};
 var pct=L.per_day?Math.min(100,Math.round(u.calls*100/L.per_day)):0;
 var cls=pct>=90?'bad':(pct>=70?'warn':'');
 var mpct=L.per_min?Math.min(100,Math.round(u.min_calls*100/L.per_min)):0;
 var mcls=mpct>=90?'bad':(mpct>=70?'warn':'');
 // краткая сводка в заголовке спойлера: расход виден, не раскрывая блок
 if(sh){
  sh.textContent='· '+u.calls+' вызовов · '+fmtTok(u.prompt+u.out)+' токенов'+
   (pct>=70?' ⚠':'');
  sh.className='ushort '+(pct>=90?'bad':(pct>=70?'warn':''));
 }
 var s='';
 s+='<div>вызовов <b>'+u.calls+'</b>'+(L.per_day?' из '+L.per_day:'')+
   ' · токенов промпта <b>'+fmtTok(u.prompt)+'</b> · токенов ответа <b>'+fmtTok(u.out)+'</b>'+
   (u.money!==undefined&&u.money!==null?' · ≈ <b>$'+u.money.toFixed(3)+'</b>':'')+'</div>';
 s+='<div>из них: обычных ответов <b>'+u.main+'</b>, отбор картинок глазами модели <b>'+
   u.vision+'</b></div>';
 s+='<div class="bar '+cls+'"><i style="width:'+pct+'%"></i></div>';
 s+='<div>дневной бюджет вызовов: <b>'+(pct>0&&pct<1?u.calls+' из '+L.per_day:pct+'%')+'</b>'+
   (pct>=90?' ⚠ близко к лимиту':'')+'</div>';
 s+='<div class="bar '+mcls+'"><i style="width:'+mpct+'%"></i></div>';
 s+='<div>эта минута: вызовов <b>'+u.min_calls+'</b>'+(L.per_min?' из '+L.per_min:'')+
   ' · токенов <b>'+fmtTok(u.min_tokens)+'</b>'+
   (L.tokens_per_min?' из '+fmtTok(L.tokens_per_min):'')+'</div>';
 if(u.recent&&u.recent.length){
  s+='<div class="tblwrap"><table>';
  for(var i=u.recent.length-1;i>=0;i--){
   var r=u.recent[i], d=new Date(r.t);
   var hh=String(d.getHours()).padStart(2,'0')+':'+String(d.getMinutes()).padStart(2,'0')+
    ':'+String(d.getSeconds()).padStart(2,'0');
   s+='<tr><td>'+hh+'</td><td>'+(r.k==='vision'?'отбор картинки':'ответ')+
    '</td><td class="n">промпт '+r.p+' · ответ '+r.o+'</td></tr>';
  }
  s+='</table></div>';
 }
 e.innerHTML=s;
}
function paintHealth(h){
 var e=$('bhealth'); if(!e) return;
 var sh=$('bhealthShort');
 if(!h){ if(sh) sh.textContent=''; e.innerHTML='<div>— нет данных —</div>'; return; }
 var L=h.lat||{};
 var v=function(x){ return (x===null||x===undefined)?'—':x+' с'; };
 if(sh) sh.textContent='· '+L.n+' ответов'+(L.p90?' · p90 '+L.p90+' с':'');
 var s='';
 s+='<div>Задержка ответа за сутки: <b>'+v(L.p50)+'</b> медиана · <b>'+v(L.p90)+
   '</b> p90 · <b>'+v(L.p99)+'</b> p99 ('+L.n+' замеров)</div>';
 s+='<div>«Главное, …» в ответах: <b>'+h.style_hits+'</b>'+
   (h.style_hits>2?' ⚠':'')+'</div>';
 s+='<div>Неудачных поисков картинок: <b>'+h.img_fail+'</b></div>';
 s+='<div>Последний бэкап: <b>'+(h.backup_age_h===null?'—':h.backup_age_h+' ч назад')+
   '</b>'+(h.backup_age_h!==null&&h.backup_age_h>26?' ⚠ проверь таймер':'')+'</div>';
 e.innerHTML=s;
}
function quietUI(on, from, to){
 var cb=$('bquieton'), f=$('bquietfields'), off=$('bquietoff');
 if(cb && document.activeElement!==cb) cb.checked=!!on;
 if(f) f.style.display=on?'':'none';
 if(off) off.style.display=on?'none':'';
 var a=$('b-aquietfrom'), b=$('b-aquietto');
 if(a && from!==undefined && document.activeElement!==a) a.value=from||'';
 if(b && to!==undefined && document.activeElement!==b) b.value=to||'';
}
function paintPersonaHistory(h){
 var e=$('bphist'); if(!e) return;
 var sh=$('bphistShort');
 if(!h||!h.length){ if(sh) sh.textContent='';
  e.innerHTML='<div>— правок пока нет —</div>'; return; }
 if(sh) sh.textContent='· '+h.length;
 var s='';
 for(var i=0;i<h.length;i++){
  var r=h[i], d=new Date(r.ts);
  var hh=String(d.getHours()).padStart(2,'0')+':'+String(d.getMinutes()).padStart(2,'0');
  s+='<div><span class="stime">'+esc(d.toLocaleDateString('ru-RU'))+' '+hh+
   '</span> · '+(r.len||0)+' симв.</div>';
  if(r.diff) s+='<pre style="white-space:pre-wrap;font-size:11px;margin:4px 0 10px;'+
   'color:var(--dim)">'+esc(String(r.diff).slice(0,1500))+'</pre>';
 }
 e.innerHTML=s;
}
function paintMemory(st){
 var e=$('bmemorylist'); if(!e) return;
 var on=st.memory_on!==false;
 var sl=$('bmemory'); if(sl) sl.textContent=on?'вкл':'выкл';
 var btn=$('b-memory-toggle');
 if(btn){ btn.textContent=on?'Выключить':'Включить'; btn.className=on?'gray':''; }
 var list=st.memory||[];
 var clr=$('bmemoryclear');
 if(clr){ clr.disabled=!list.length; clr.style.opacity=list.length?'':'0.45'; }
 if(!list.length){ e.innerHTML='<div>— заметок пока нет —</div>'; return; }
 var s='';
 for(var i=0;i<list.length;i++){
  var r=list[i];
  s+='<div><span class="stime">'+esc(r.nick||('#'+r.uid))+'</span> · '+esc(r.text)+
   (r.hits>1?' <span class="sn">×'+r.hits+'</span>':'')+
   ' <button data-memory-del="1" data-uid="'+esc(r.uid)+'" data-text="'+esc(r.text)+
   '" class="gray" style="padding:2px 6px;font-size:11px">✕</button></div>';
 }
 e.innerHTML=s;
}
function paintFeedback(st){
 var e=$('bfeedbacklist'); if(!e) return;
 if(!e._wired){ e._wired=true; e.addEventListener('click',function(ev){
  var b=ev.target && ev.target.closest && ev.target.closest('[data-fb-key]');
  if(!b || b.disabled) return;
  ev.preventDefault();
  b.disabled=true; var old=b.textContent; b.textContent='…';
  fetch(API+'/api/bot/feedback',{method:'POST',cache:'no-store',
   headers:{'Content-Type':'application/x-www-form-urlencoded',
    'X-Requested-With':'fetch'},
   body:'key='+encodeURIComponent(b.dataset.fbKey||'')+
        '&decision='+encodeURIComponent(b.dataset.fbDecision||'')
  }).then(function(r){ if(r.status===401){ note('🔒 нужен пароль'); return null; }
   if(!r.ok) throw new Error('http '+r.status); return r.json(); })
  .then(function(j){ if(!j) return; note(j.msg||''); poll(); })
  .catch(function(err){ note('ошибка: '+err.message); b.disabled=false; b.textContent=old; });
 });}
 var list=st.feedback||[];
 if(!list.length){ e.innerHTML='<div>— кандидатов пока нет —</div>'; return; }
 var s='';
 for(var i=0;i<list.length;i++){
  var r=list[i], dec=r.decision||'';
  s+='<div style="margin-bottom:10px;padding-bottom:8px;border-bottom:1px solid var(--line)">';
  s+='<div><span class="stime">'+esc(r.nick||('uid '+r.uid))+'</span> · conf '+esc(r.confidence||1)+'</div>';
  s+='<div class="fnum">Вопрос: '+esc(r.question||'')+'</div>';
  s+='<div class="fnum">Ответ: '+esc(r.answer||'')+'</div>';
  s+='<div class="fnum">Правка: '+esc(r.followup||'')+'</div>';
  s+='<div><b>Правило:</b> '+esc(r.rule||'')+'</div>';
  if(dec){ s+='<div class="sn">решение: '+esc(dec)+'</div>'; }
  else {
   s+='<div class="btnrow">'+
    '<button data-fb-key="'+esc(r.key)+'" data-fb-decision="approve" class="gray">Принять</button>'+
    '<button data-fb-key="'+esc(r.key)+'" data-fb-decision="reject" class="gray">Отклонить</button>'+
    '</div>';
  }
  s+='</div>';
 }
 e.innerHTML=s;
}
function paintProactive(st){
 var c=st.proactive||{};
 var e=$('bproactivestate'); if(e) e.textContent=c.enabled?'вкл':'выкл';
 var btn=$('b-proactive-toggle');
 if(btn){ btn.textContent=c.enabled?'Выключить':'Включить'; btn.className=c.enabled?'':'gray'; }
 var f=function(id,v){ var x=$(id); if(x && document.activeElement!==x) x.value=v; };
 f('bprointerval',c.intervalMin); f('bproquiet',c.quietMin);
 f('bprolines',c.minLines); f('bprocooldown',c.nickCooldownH);
 var ps=st.proactive_status, pe=$('bprostatus');
 if(pe){
  if(!ps){ pe.innerHTML=''; }
  else {
   var line='За 24ч: отправлено <b>'+(ps.sent||0)+'</b> · скипов <b>'+(ps.skip||0)+'</b>';
   if((ps.err||0)>0) line+=' · ошибок <b style="color:var(--err)">' + ps.err + '</b>';
   var cds=ps.cooldowns||[];
   if(cds.length){
    var parts=[];
    cds.forEach(function(c){
     var m=Number(c.left_min)||0, h=Math.floor(m/60), mm=m%60;
     parts.push(esc(c.nick)+' ('+h+'ч '+mm+'м)');
    });
    line+='<br>На кулдауне: '+parts.join(', ');
   }
   pe.innerHTML=line;
  }
 }
 var box=$('bprosave');
 if(box && !box._wired){
  box._wired=true;
  var send=function(on){
   var v=function(id){ var x=$(id); return x?x.value:''; };
   var body='enabled='+(on?1:0)+
    '&intervalMin='+encodeURIComponent(v('bprointerval'))+
    '&quietMin='+encodeURIComponent(v('bproquiet'))+
    '&minLines='+encodeURIComponent(v('bprolines'))+
    '&nickCooldownH='+encodeURIComponent(v('bprocooldown'));
   busy(true); note('сохраняю…');
   fetch(API+'/api/bot/proactive',{method:'POST',cache:'no-store',
    headers:{'Content-Type':'application/x-www-form-urlencoded',
     'X-Requested-With':'fetch'},body:body})
   .then(function(r){ if(r.status===401){ note('🔒 нужен пароль'); return null; }
    if(!r.ok) throw new Error('http '+r.status); return r.json(); })
   .then(function(j){ if(!j) return; note(j.msg||''); busy(false); poll(); })
   .catch(function(err){ note('ошибка: '+err.message); busy(false); });
  };
  box.onclick=function(){ send(true); };
  if(btn) btn.onclick=function(){ send(!(ST&&ST.proactive&&ST.proactive.enabled)); };
 }
 var box2=$('bproblocked');
 if(box2){
  if(!box2._wired){ box2._wired=true; box2.addEventListener('click',function(ev){
   var b=ev.target && ev.target.closest && ev.target.closest('[data-pro-unblock]');
   if(!b || b.disabled) return;
   ev.preventDefault(); b.disabled=true; b.textContent='…';
   fetch(API+'/api/bot/proactive-block',{method:'POST',cache:'no-store',
    headers:{'Content-Type':'application/x-www-form-urlencoded',
     'X-Requested-With':'fetch'},
    body:'nick='+encodeURIComponent(b.dataset.proUnblock||'')})
   .then(function(r){ if(r.status===401){ note('🔒 нужен пароль'); return null; }
    if(!r.ok) throw new Error('http '+r.status); return r.json(); })
   .then(function(j){ if(!j) return; note(j.msg||''); poll(); })
   .catch(function(err){ note('ошибка: '+err.message); b.disabled=false; b.textContent='✕'; });
  });}
  var bl=st.proactive_block||[];
  if(!bl.length){ box2.innerHTML='<div>— заблокированных нет —</div>'; }
  else {
   var h='';
   for(var i=0;i<bl.length;i++){
    var r=bl[i];
    h+='<div><span class="stime">'+esc(r.nick)+'</span> · '+esc(r.reason||'')+
     ' <button data-pro-unblock="'+esc(r.nick)+'" class="gray" '+
     'style="padding:2px 6px;font-size:11px">✕</button></div>';
   }
   box2.innerHTML=h;
  }
 }
}
// оператор: свежесть его последней реплики (файл пишет watcher)
function paintOperator(op){
 var e=$('boperator'); if(!e) return;
 op=op||{};
 if(!op.ts){ e.textContent='ещё не писал'; e.style.color='var(--text-muted)'; return; }
 var mins=Math.round((Date.now()-op.ts*1000)/60000);
 if(mins<180){
  var p=function(n){return (n<10?'0':'')+n;};
  var d=new Date(op.ts*1000);
  e.textContent='на связи ('+p(d.getHours())+':'+p(d.getMinutes())+')';
  e.style.color='var(--ok)';
 } else {
  e.textContent='не видно '+(mins>=1440?Math.round(mins/1440)+' д':Math.round(mins/60)+' ч');
  e.style.color='var(--warn)';
 }
}
// переключатели «имя · состояние · кнопка»: пересказ, шёпот, настроение,
// аналитика — единый вид с поиском/картинками/личностью
function paintToggles(st){
 var rows=[
  ['recap_on','brecap','b-recap-toggle','📜 Выключить пересказ','📜 Включить пересказ'],
  ['whisper_on','bwhisper','b-whisper-toggle','🤫 Выключить шёпот','🤫 Включить шёпот'],
  ['mood_on','bmood','b-mood-toggle','🎭 Выключить настроение','🎭 Включить настроение'],
  ['stats_on','bstats','b-stats-toggle','📊 Выключить аналитику','📊 Включить аналитику'],
  ['voice_on','bvoice','b-voice-toggle','🗣 Выключить голос','🗣 Включить голос'],
  ['smile_on','bsmile','b-smile-toggle','😊 Выключить смайл-шаблоны','😊 Включить смайл-шаблоны'],
  ['guard_on','bguard','b-guard-toggle','🛡 Выключить щит реплик','🛡 Включить щит реплик'],
 ];
 for(var i=0;i<rows.length;i++){
  var on=st[rows[i][0]]!==false;
  var sl=$(rows[i][1]); if(sl){ sl.textContent=on?'вкл':'выкл';
   sl.style.color=on?'var(--ok)':'var(--warn)'; }
  var b=$(rows[i][2]); if(b){ b.textContent=on?rows[i][3]:rows[i][4];
   b.className=on?'gray':''; }
 }
}
function paintMood(st){
 var m=st.mood||{}; if(!$('bmoodnow')) return;
 var now=$('bmoodnow');
 now.textContent=(m.mode==='manual'?m.manual_label:m.label)+' ('+
  (m.mode==='manual'?'вручную':'авто')+')';
 now.style.color=(m.mode==='manual'?'var(--warn)':'var(--ok)');
 var h=$('bmoodhint');
 if(h) h.textContent=m.mode==='manual'
  ? ('задано вручную — вернётся к авто через '+
     Math.max(0,Math.ceil(((m.until||0)-Date.now()/1000)/3600))+' ч')
  : 'авто — меняется сама по последним сообщениям чата';
}
function paint(st){
 ST=st;
 // поиск по анкетам: перерисовываем последний срез сразу при наборе
 var bq=$('bknowq');
 if(bq && !bq._wired){ bq._wired=true; bq.oninput=function(){ if(ST) paint(ST); }; }
 // кнопка «↻» на карточке анкеты: заявка в очередь watcher'у
 var bk=$('bknown');
 if(bk && !bk._wired){ bk._wired=true; bk.addEventListener('click',function(e){
  var b=e.target && e.target.closest && e.target.closest('.prefresh');
  if(!b || b.disabled) return;
  e.preventDefault();
  b.disabled=true; b.textContent='…';
  fetch(API+'/api/bot/profile-refresh',{method:'POST',cache:'no-store',
   headers:{'Content-Type':'application/x-www-form-urlencoded',
    'X-Requested-With':'fetch'},
   body:'uid='+encodeURIComponent(b.dataset.uid||'')})
  .then(function(r){return r.json();})
  .then(function(j){
   b.disabled=false; b.textContent='↻'; b.title=(j && j.msg)||b.title; })
  .catch(function(){ b.disabled=false; b.textContent='↻'; });
 });}
 var d=$('bdot'), cls, txt, parts=[];
 if(st.state==='ok'){
  cls='up pulse'; txt='работает';
  parts.push('watcher живы · '+(st.transport==='api'?'транспорт API (без браузера)':'транспорт CDP/браузер'));
  if(st.uptime) parts.push('аптайм '+st.uptime);
  if(st.age!=null) parts.push('лог '+agoShort(st.age).replace(' назад',''));
 } else if(st.state==='hang'){
  cls='hang pulse'; txt='завис или молчит';
  parts.push('процесс жив, но лог молчит '+(st.age!=null?agoShort(st.age):'?')+
   ' — попробуй «Перезапуск»');
 } else if(st.state==='out'){
  cls='hang pulse'; txt='не в чате';
  parts.push('процесс жив и лог свежий, но бота в комнате нет'+
   (st.autologin_off?' — вход отключён вручную':' — жми «Войти в чат»'));
 } else { cls='down'; txt='выключен';
  parts.push('watcher не запущен — кнопка «Вкл» выше'); }
 d.className='dot '+cls;
 $('bname').textContent=txt;
 $('bsub').textContent=parts.join(' · ');
 $('bpause').style.display=st.pause?'':'none';
 $('b-pause').textContent=st.pause?'▶ Продолжить':'⏸ Пауза';
 paintChat(st.chat);
 // API-транспорт: браузер/вход через CDP не нужны — прячем кнопки входа,
 // чтобы пульт не предлагал бессмысленное действие
 var cr=$('bchatrow'); if(cr) cr.style.display=st.transport==='api'?'none':'';
 var bt=$('btransport'); if(bt) bt.textContent=st.transport==='api'
  ?'Транспорт: API — браузер и вход в чат не нужны.':'';
 paintSearch(st.search);
 paintImages(st.images);
 // новые блоки не должны блокировать отрисовку остального (топ, ленту)
 try { paintUsage(st.usage); } catch (e) {}
 try { paintHealth(st.health); } catch (e) {}
 try { paintPersonaHistory(st.persona_history); } catch (e) {}
 try { paintMemory(st); } catch (e) {}
 try { paintFeedback(st); } catch (e) {}
 try { paintProactive(st); } catch (e) {}
 try { paintMood(st); } catch (e) {}
 // новые переключатели: пересказ / шёпот / настроение / аналитика
 try { paintToggles(st); } catch (e) {}
 try { paintOperator(st.operator); } catch (e) {}
 // реплики ко всем: переключатель + результат последней реплики
 var amb=$('bambient');
 if(amb){ amb.textContent=st.ambient_on===false?'выключены'
  :('включены'+(st.ambient_today?' · сегодня '+st.ambient_today:''));
  amb.style.color=st.ambient_on===false?'var(--warn)':'var(--ok)'; }
 var ab=$('b-ambient-toggle');
 if(ab){ ab.textContent=st.ambient_on===false?'💬 Включить':'💬 Выключить';
  ab.className=st.ambient_on===false?'gray':''; }
 var sbig=$('b-say');
 if(sbig){ sbig.disabled=(st.ambient_on===false);
  sbig.title=st.ambient_on===false?'реплики ко всем выключены — включи их выше':'сказать что-нибудь ко всем прямо сейчас'; }
 var bt=$('bbait');
 if(bt){ bt.textContent=st.bait_on===false?'выкл — нейтральные':'вкл — провокации';
  bt.style.color=st.bait_on===false?'var(--warn)':'var(--ok)'; }
 var bb=$('b-bait-toggle');
 if(bb){ bb.textContent=st.bait_on===false?'🔥 Включить байт':'🔥 Выключить байт';
  bb.className=st.bait_on===false?'gray':''; }
 var bh=$('bambhint');
 if(bh) bh.textContent='в редакторе — промпт '+(st.bait_on===false?'нейтральных реплик':'байта')+
  ' · очистишь и сохранишь — вернётся дефолт · личность и фильтры добавляются всегда';
 // промпт реплик: предзаполнен тем, что реально активно (свой или
 // дефолт); не затираем, пока правится
 var ba=$('bambience');
 if(ba){
  if(!ambDirty && document.activeElement!==ba &&
     ba.value!==(st.ambience||'')) ba.value=st.ambience||'';
  var bl=$('bamblen');
  if(bl) bl.textContent='символов: '+
    (ambDirty?ba.value.length+' (правка, не сохранена)':(st.ambience_len||0))+
    (st.ambience_custom?' · свой':' · дефолт (сохрани свой — применится он)');
 }
 // частота: инпуты не переписываем, пока в них печатают
 var ac=st.ambient_cfg||{};
 [['b-amin',ac.min],['b-amax',ac.max],['b-aper',ac.perday]].forEach(function(p){
  var i=$(p[0]);
  if(i && document.activeElement!==i && String(i.value)!==String(p[1])) i.value=p[1]; });
 quietUI(!!(ac.quietfrom&&ac.quietto), ac.quietfrom, ac.quietto);
 var an=$('b-anext');
 if(an){
  if(st.ambient_on===false) an.textContent='—';
  else if(st.ambient_next){
   var leftm=Math.max(0,Math.round((st.ambient_next-Date.now())/60000));
   an.textContent=leftm?('через ~'+leftm+' мин'):'с минуты на минуту';
  } else an.textContent='первая через ~10 мин';
 }
 var ss=$('bsaystate');
 if(ss){
  // отказ кнопки показываем приоритетно, 2 минуты — иначе его сразу
  // затирает статус последней реплики из talk_say_state
  if(sayHold && Date.now()<sayHold.until){
   var hd=new Date(sayHold.at), hp=function(n){return (n<10?'0':'')+n;};
   ss.innerHTML='⚠ '+esc(sayHold.text)+' · '+hp(hd.getHours())+':'+hp(hd.getMinutes());
  } else {
   var sy=st.say||{};
   if(sy.ts){
    var syd=new Date(sy.ts), syp=function(n){return (n<10?'0':'')+n;};
    var symark=sy.mode==='auto'?'🤖 ':'💬 ';
    var syc=symark+(sy.ok?'':'⚠ ')+esc(String(sy.msg||'').replace(/^dry: /,'dry: '))+
     ' · '+syp(syd.getHours())+':'+syp(syd.getMinutes());
    ss.innerHTML=syc;
   } else ss.textContent='';
  }
 }
 var dr=$('bdryres');
 if(dr){
  var d=st.dry||{};
  if(!d.ts){ dr.innerHTML='<div>— ответа пока нет —</div>'; }
  else {
   var dt=new Date(d.ts), dp=function(n){return (n<10?'0':'')+n;};
   var out='<span class="t">'+dp(dt.getHours())+':'+dp(dt.getMinutes())+
    '</span> · вход: '+esc(String(d.text||''))+'<br>';
   if(d.ok) out+='<b>Ответ:</b> '+esc(String(d.answer||''))+
    ' <span class="t">('+(d.ms||0)+' мс)</span>';
   else out+='⚠ '+esc(String(d.err||'ошибка'));
   dr.innerHTML=out;
  }
 }
 // чем отвечает: настроено + реально использовано последним ответом
 var L=st.llm||{}, LL=st.last_llm||{};
 var mn={hermes:'Гермес (дефолт агента)',gemini:'Google Gemini',
  openrouter:'OpenRouter',cli:'Гермес (дефолт агента)',
  'opencode-go':'OpenCode Go'};
 var lcur=mn[L.mode]||L.mode||'?';
 var mcur=(L.mode==='hermes'||L.mode==='cli')?(L.default||'?'):(L.model||'?');
 var s='🧠 Настроено: <b>'+esc(lcur)+'</b> · модель <b>'+esc(mcur)+'</b>';
 if(LL.ts){
  var age=Date.now()/1000-LL.ts;
  var ago=agoShort(age);
  var lln=mn[LL.mode]||LL.mode;
  var lmm=(LL.mode==='hermes'||LL.mode==='cli')?(LL.model?'':'дефолт агента'):
   (LL.model||'?');
  s+='<br>💬 Последний ответ: <b>'+esc(lln)+'</b>'+ (lmm?' · <b>'+esc(lmm)+'</b>':'')+
   ' ('+ago+')'+(LL.failed?' <span style="color:var(--warn)">⚠ модель не ответила</span>':'');
 }
 $('bllm').innerHTML=s;
 // модель ответов — показываем актуальную, пока пользователь ничего
 // сам не выбрал (modelTouched)
  if(st.llm&&!modelTouched){
   var wantMode=st.llm.mode||'hermes';
   if($('bmode').value!==wantMode){
    $('bmode').value=wantMode;
    loadModels(wantMode);   // раньше список моделей не перезагружался
   }
   $('bmode').disabled=false;
   renderModelInput(st.llm);
  }

 $('bstats').innerHTML =
  '<span title="по talk_bot.log; лог может терять строки — точные свежие цифры ниже">💬 Всего (по логу): вход <b>'+st.in+'</b> · исх <b>'+st.out+'</b></span>'+
  '<span>🕒 За 24 часа: вход <b>'+st.in_today+'</b> · исх <b>'+st.out_today+'</b></span>'+
  '<span>❌ Ошибки LLM: <b>'+st.err+'</b></span>'+
  '<span>👥 Анкет: <b>'+(st.people!=null?st.people:Object.keys(st.known||{}).length)+'</b>'+
   (st.people_empty?' <span class="t">(ещё '+st.people_empty+' пустых)</span>':'')+'</span>';

 (function(){
  var box=$('boutcomes'); if(!box) return;
  var oc=(st.outcomes && st.outcomes.kinds) ? st.outcomes.kinds : null;
  var keys=oc ? Object.keys(oc).sort() : [];
  if(!keys.length){ box.innerHTML='<span class="t">📊 Исходы: нет данных</span>'; return; }
  var parts=[];
  keys.forEach(function(k){
   var v=oc[k]||{};
   var p=esc(k)+' '+(v.n||0)+' (~'+(v.avg_chars||0)+'зн)';
   if((v.fb||0)>0) p+=' <span style="color:var(--err)">fb:'+v.fb+'</span>';
   parts.push(p);
  });
  box.innerHTML='<span>📊 Исходы ('+((st.outcomes&&st.outcomes.hours)||72)+'ч): '+parts.join(' · ')+'</span>';
 })();

 var mx=1; st.daily.forEach(function(p){ if(p.n>mx)mx=p.n; });
 if(st.daily.length){
  var w=620,bh=46,step=w/st.daily.length,
   svg='<svg width="100%" viewBox="0 0 '+w+' '+(bh+22)+'" preserveAspectRatio="none">';
  st.daily.forEach(function(p,i){
   var h=Math.round(bh*p.n/mx), y=bh-h;
   svg+='<rect x="'+(i*step+1).toFixed(1)+'" y="'+y+'" width="'+(step-3).toFixed(1)+
    '" height="'+(h||0)+'" rx="2" fill="'+(p.n?'var(--accent)':'var(--border-soft)')+'"><title>'+
    p.d+': '+p.n+' сообщ.</title></rect>';
   svg+='<text x="'+(i*step+step/2-9).toFixed(0)+'" y="'+(bh+16)+
    '" fill="var(--text-muted)" font-size="9" text-anchor="middle">'+p.d+'</text>';
  });
  svg+='</svg>';
  $('bspark').innerHTML='активность за 14 дней · максимум в день: '+mx+svg;
 }

 var ml=$('bmsgs');
 var td=st.today||[];
 // время показываем по поясу браузера: после смены пояса старые записи
 // не должны выглядеть «свежими» только из-за ЧЧ:ММ
 function fmtWhen(m){
  if(!m.ts) return m.t||'';
  var d=new Date(m.ts*1000), p=function(n){return (n<10?'0':'')+n;};
  return p(d.getDate())+'.'+p(d.getMonth()+1)+' '+p(d.getHours())+':'+p(d.getMinutes());
 }
 function agoText(m){
  if(!m.ts) return '';
  var s=Math.max(0, Math.floor(Date.now()/1000)-m.ts);
  if(s<60) return 'только что';
  if(s<3600) return Math.floor(s/60)+' мин назад';
  if(s<86400) return Math.floor(s/3600)+' ч назад';
  return Math.floor(s/86400)+' дн назад';
 }
 // не перерисовываем, если ничего нового — иначе каждые 30 сек сбрасывается
 // прокрутка и читать середину дня невозможно
 var sig=td.length+'|'+(td.length? td[td.length-1].ts+'|'+td[td.length-1].text : '');
 if(ml.dataset.sig!==sig){
  var wasBottom=(ml.scrollHeight-ml.scrollTop-ml.clientHeight)<30;
  var prevTop=ml.scrollTop;
  ml.innerHTML = td.length? td.map(function(m){
   return '<div class="dir-'+m.dir+'"><span class="t">'+fmtWhen(m)+'</span><span class="n">'+
    (m.dir==='in'? esc(m.nick):'Авоська')+'</span><span class="t">'+
    (m.dir==='in'?'→ бот':'→ '+esc(m.nick))+'</span> '+
    esc(cleanMsg(m.text))+'</div>';
  }).join('') : '<div>— за 24 часа пусто —</div>';
  if(!ml.dataset.sig || wasBottom) ml.scrollTop=ml.scrollHeight; // первый показ и «читал низ» — к низу
  else ml.scrollTop=prevTop; // читал середину — остаюсь на месте
  ml.dataset.sig=sig;
 }
 var lastM=td.length? td[td.length-1] : null;
 // если API не отдаёт всю глубину 24 часов — честно пишем, с какого времени
 var cov=(st.feed_from && (Date.now()/1000-st.feed_from)<86400-120)?
  ' · история с '+fmtWhen({ts:st.feed_from}) : '';
  $('bmsgt').textContent='· '+td.length+
   (lastM? ' · последнее '+fmtWhen(lastM)+' ('+agoText(lastM)+')' : '')+cov;

 var tp=st.top||[];
 var n=tp.length, mod10=n%10, mod100=n%100;
 var word=(mod10===1&&mod100!==11)?'ник':
   ((mod10>=2&&mod10<=4)&&(mod100<12||mod100>14))?'ника':'ников';
 var ts=$('btopt'); if(ts) ts.textContent='· за 24 ч'+(n?' · '+n+' '+word:'');
 $('btop').innerHTML = tp.length? tp.map(function(t){
  return '<li><b>'+esc(t[0])+'</b> — '+t[1]+'</li>';}).join('')
  : '<li>— за сутки обращений не было —</li>';

 var kk=(st.people_list||[]);
 $('bknickt').textContent=kk.length?('· '+kk.length):'';
 $('bknown').innerHTML = kk.length? (function(){
  var q=($('bknowq')&&$('bknowq').value||'').trim().toLowerCase();
  var shown=kk.filter(function(p){
   return !q || (p.nicks||[]).join(' ').toLowerCase().indexOf(q)>=0;});
  var when=function(ms){
   var d=new Date(ms), p2=function(n){return (n<10?'0':'')+n;};
   return p2(d.getDate())+'.'+p2(d.getMonth()+1)+' '+p2(d.getHours())+':'+p2(d.getMinutes());};
  var ago=function(ms){
   var s=Math.max(0,Math.floor(Date.now()/1000)-Math.floor(ms/1000));
   if(s<60) return 'только что';
   if(s<3600) return Math.floor(s/60)+' мин назад';
   if(s<86400) return Math.floor(s/3600)+' ч назад';
   return Math.floor(s/86400)+' дн назад';};
  return shown.map(function(p){
   var rows=Object.keys(p.fields||{}).map(function(f){
    return '<tr><td>'+esc(f)+'</td><td>'+esc(p.fields[f])+'</td></tr>';}).join('');
   var hist=(p.history||[]).map(function(h){
    // фото: вместо путей файлов — человеческие слова
    var line=(h.was?esc(h.was):'—')+' → '+(h.became?esc(h.became):'—');
    if(h.f==='фото') line=h.was?'обновлено':'появилось';
    if(h.f==='фото'&&!h.became) line='удалено';
    return '<div class="phist">'+when(h.ts)+' · <b>'+esc(h.f)+'</b>: '+
     line+'</div>';}).join('');
   var nicks=(p.nicks||[]);
   var rst=(st.refresh_state||{})[p.uid];
   return '<div class="pcard">'+
    (p.photo?'<img class="pava" src="/avoska-profile/'+encodeURIComponent(p.uid)+
     '.jpg" alt="" onerror="this.hidden=true">':'')+
    '<div class="pbody"><span class="pnick">'+esc(nicks[0]||p.uid)+'</span>'+
    ' <span class="pnicks-dim">/people/'+esc(p.uid)+' · '+ago(p.updated)+'</span>'+
    ' <button class="prefresh" data-uid="'+esc(p.uid)+
     '" title="обновить анкету: перечитать поля и фото">↻</button>'+
    (nicks.length>1?'<div class="pnicks-dim">также известен как: '+
     esc(nicks.slice(1).join(', '))+'</div>':'')+
    (rows?'<table class="ptable">'+rows+'</table>'
        :'<div class="pnicks-dim">анкета пустая</div>')+
    (rst?'<div class="phist">↻ '+esc(rst.msg)+' · '+ago(rst.ts)+'</div>':'')+
    (hist?'<details><summary class="pnicks-dim">история изменений ('+
     (p.history||[]).length+')</summary>'+hist+'</details>':'')+
    '</div></div>';
  }).join('') || '<div>— по запросу никого —</div>';
 })() : '<div>— пока никого —</div>';

 var ta=$('bpersona');
 if(!personaDirty && ta.value!==st.persona) ta.value=st.persona;
 $('blen').textContent='символов: '+st.persona_len+
  (personaDirty?' (текущая версия: '+ta.value.length+' симв., не сохранена)':'');
 $('bdirt').style.display=personaDirty?'':'none';
 ta.classList.toggle('dirty',personaDirty);
 // личность: включена/выключена с пульта
 var pon=(st.persona_on!==false);
 var pt=$('bpersonastate');
 if(pt){ pt.textContent=pon?'включена':'выключена — прямой Gemini (без образа)';
  pt.style.color=pon?'var(--dim)':'var(--warn)'; }
 // хинт «сухо и по делу» имеет смысл только при включённой личности
 var ph=$('bperhint');
 if(ph) ph.style.display=pon?'':'none';
 var pb=$('b-persona-toggle');
 if(pb){ pb.textContent=pon?'🎭 Выключить личность':'🎭 Включить личность';
  pb.className=pon?'gray':''; }
 ta.classList.toggle('off', !pon);

 var rows=$('berr').checked? st.tail_err : st.tail;
 $('btail').textContent=rows.length?rows.join('\\n'):'— в выбранном фильтре пусто —';
}

// лента обращений свёрнута: при первом открытии — к низу (свежие внизу),
// иначе после раскрытия пользователь видит верх утра, а не «сейчас»
(function(){
 var mbox=$('bmsgsbox'); if(!mbox) return;
 mbox.addEventListener('toggle',function(){
  if(!mbox.open) return;
  var ml=$('bmsgs');
  if(ml&&ml.dataset.sig) ml.scrollTop=ml.scrollHeight;
 });
})();
// после трёх 401 подряд опрос останавливается: иначе открытая вкладка
// сама долбит сервер неверным паролем каждые 30 с, и fail2ban банит
// IP за «подбор пароля» — 16.11 страница так забанила собственный IP
var authFail=0, pollRetry=null;
function poll(){
 if(authFail>=3) return; // нужен пароль — жди, пока обновишь страницу
 fetch(API+'/api/bot',{cache:'no-store'}).then(function(r){
  if(r.status===401){
   authFail++;
   if(authFail>=3){
    $('bname').textContent='🔒 статус скрыт';
    $('bsub').textContent='5 неверных паролей = бан IP на час. Обнови страницу и введи пароль один раз';
   }
   throw new Error('lock');
  }
  authFail=0;
  if(!r.ok) throw new Error('http '+r.status);
  return r.json();
 }).then(paint).catch(function(e){
  if(e.message==='lock'){
   $('bname').textContent='🔒 статус скрыт';
   $('bsub').textContent='нужен пароль — обнови страницу с авторизацией';
  } else if(/credentials/i.test(e.message)){
   $('bname').textContent='🔒 запросы блокируются';
   $('bsub').textContent='в адресе страницы зашит логин:пароль — браузер запрещает '+
    'fetch с такой страницы. Открой чистый адрес и введи пароль в окне браузера '+
    '(или пересохрани закладку без логина)';
  } else if(!pollRetry&&!document.hidden){
   // Сервис перезапускается — пару сотен миллисекунд nginx отдаёт 502.
   // Подождём и попробуем ещё раз, чтобы страница не осталась со старыми
   // данными до следующего опроса (30 с).
   pollRetry=setTimeout(function(){ pollRetry=null; poll(); },2000);
  }
 });
}
poll();
loadModels($('bmode').value);
chatStatus();
setInterval(function(){ if(!document.hidden&&Date.now()>=holdUntil) poll(); }, 30000);

function note(msg){ $('bnote').textContent=msg; }
function busy(b){ ['b-on','b-off','b-restart','b-pause','b-mset','b-login','b-logout','b-search-toggle','b-images-toggle','b-persona-toggle','b-say','b-dry-go','b-ambient-toggle','b-asave','b-amsave','b-bait-toggle','b-memory-toggle','b-recap-toggle','b-whisper-toggle','b-mood-toggle','b-stats-toggle','b-voice-toggle','b-smile-toggle','b-guard-toggle','b-statssay','b-statsone','bmemoryclear','bmoodset','bmoodauto'].forEach(function(i){
 $(i).disabled=b; }); }
function fastPoll(){
 if(fastTimer) clearInterval(fastTimer);
 holdUntil=Date.now()+120000;
 fastTimer=setInterval(function(){
  poll();
  if(Date.now()>=holdUntil){ clearInterval(fastTimer); fastTimer=null; }
 },5000);
}
function act(cmd,confirmText){
 if(confirmText&&!confirm(confirmText)) return;
 busy(true); note('отправляю…');
 fetch(API+'/api/bot/cmd',{method:'POST',cache:'no-store',
  headers:{'Content-Type':'application/x-www-form-urlencoded',
   'X-Requested-With':'fetch'},
  body:'cmd='+encodeURIComponent(cmd)
 }).then(function(r){
  if(r.status===401){ note('🔒 нужен пароль (браузер его не помнит)');
   busy(false); return null; }
  if(!r.ok) throw new Error('http '+r.status);
  return r.json();
 }).then(function(j){ if(!j) return;
  note(j.msg||''); busy(false);
  poll(); // сразу свежий статус: строка «Настроено/Последний ответ» и ST.pause
  if(cmd!=='pause_off'&&cmd!=='pause_on') fastPoll();
 }).catch(function(e){ note('ошибка: '+e.message); busy(false); });
}
function paintChat(c){
 var e=$('bchat'), e2=$('bchatline'); if(!e&&!e2) return;
 var t='чат: статус неизвестен', col='var(--dim)';
 if(c){
  if(c.in_room===true){ t='чат: в комнате'+(c.nickname?' · '+c.nickname:''); col='var(--ok)'; }
  else if(c.in_room===false&&c.logged_in){ t='чат: в аккаунте, но не в комнате'; col='var(--warn)'; }
  else if(c.in_room===false){ t='чат: не в аккаунте'; col='var(--bad)'; }
 }
 if(e){ e.textContent=t; e.style.color=col; }
 if(e2){ e2.textContent=t; e2.style.color=col; }
}
function paintImages(im){
 im=im||{};
 var on=im.enabled!==false;
 var e=$('bimages');
 if(e){ e.textContent=on?'включены':'выключены';
  e.style.color=on?'var(--ok)':'var(--warn)'; }
 var b=$('b-images-toggle');
 if(b){ b.textContent=on?'📷 Выключить картинки':'📷 Включить картинки';
  b.className=on?'gray':''; }
 // архив на файлбоксе и расход рисунков (квота Cloudflare 10000 нейронов/день)
 var a=im.archive||{};
 var ar=$('barch');
 if(ar){ ar.textContent=a.error?'недоступен'
  :(a.total||0)+' шт'+(a.mb?' · '+a.mb+' МБ':'')
  +(a.today?', сегодня '+(a.today||0):''); }
 var d=im.draw||{};
 var dc=$('bdrawcnt');
 if(dc) dc.textContent=(d.count||0)+' / '+(d.cap!=null?d.cap:20);
 var du=$('bdrawused');
 if(du) du.textContent=(d.neurons!=null?d.neurons:'…')+' / 10000';
 var dl=$('bdrawleft');
 if(dl){ var left=(d.left!=null?d.left:null);
  dl.textContent=left==null?'…':(left+' из 10000');
  dl.style.color=left!=null&&left<2000?'var(--warn)':'var(--ok)'; }
}
function paintSearch(s){
 s=s||{};
 var on=s.enabled!==false;
 var e=$('bsearch');
 if(e){ e.textContent=on?'включён':'выключен';
  e.style.color=on?'var(--ok)':'var(--warn)'; }
 var b=$('b-search-toggle');
 if(b){ b.textContent=on?'🔍 Выключить поиск':'🔍 Включить поиск';
  b.className=on?'gray':''; }
 var l=$('bsearchlast');
 if(l) l.textContent='· '+(s.today||0);
 var box=$('bsearchlist');
 if(box){
  var items=s.items||[];
  if(!items.length){
   box.innerHTML='<span class="dim">за сутки поисков не было</span>';
  } else {
   box.innerHTML=items.map(function(it){
    var when=it.t||'';
    if(it.d&&s.date&&it.d!==s.date) when=it.d.slice(8,10)+'.'+it.d.slice(5,7)+' '+when;
    var took=(it.ms===null||it.ms===undefined)?'':' <span class="sms">('+it.ms+' мс)</span>';
    var icon=it.k==='img'?'📷 ':'';
    return '<div><span class="stime">'+esc(when)+'</span>'+icon+esc(it.q)+took+'</div>';
   }).join('');
  }
 }
}
function chatAct(cmd,confirmText){
 if(confirmText&&!confirm(confirmText)) return;
 busy(true); note(cmd==='login'?'вхожу в чат…':'выхожу из аккаунта…');
 fetch(API+'/api/bot/chat',{method:'POST',cache:'no-store',
  headers:{'Content-Type':'application/x-www-form-urlencoded',
   'X-Requested-With':'fetch'},
  body:'cmd='+encodeURIComponent(cmd)
 }).then(function(r){
  if(r.status===401){ note('🔒 нужен пароль (браузер его не помнит)');
   busy(false); return null; }
  if(!r.ok) throw new Error('http '+r.status);
  return r.json();
 }).then(function(j){ if(!j) return;
  note(j.msg||''); busy(false);
  if(j.chat) paintChat(j.chat);
  poll(); fastPoll();
 }).catch(function(e){ note('ошибка: '+e.message); busy(false); });
}
function chatStatus(){
 fetch(API+'/api/bot/chat',{method:'POST',cache:'no-store',
  headers:{'Content-Type':'application/x-www-form-urlencoded',
   'X-Requested-With':'fetch'},body:'cmd=status'
 }).then(function(r){ return r.ok?r.json():null; })
 .then(function(j){ if(j&&j.chat) paintChat(j.chat); }).catch(function(){});
}
$('b-login').onclick=function(){ chatAct('login'); };
$('b-logout').onclick=function(){
 chatAct('logout','Выйти из аккаунта? Бот перестанет отвечать, пока вы не нажмёте «Войти».'); };
$('b-on').onclick=function(){ act('on'); };
$('b-off').onclick=function(){
 act('off','Точно выключить Авоську? Она перестанет отвечать в чате.'); };
$('b-restart').onclick=function(){
 act('restart','Перезапустить бота? Займёт около минуты.'); };
$('b-pause').onclick=function(){
 act(ST&&ST.pause?'pause_off':'pause_on'); };
$('b-search-toggle').onclick=function(){
 if(!ST||!ST.search) return;
 act(ST.search.enabled?'search_off':'search_on'); };
$('b-images-toggle').onclick=function(){
 if(!ST||!ST.images) return;
 act(ST.images.enabled?'images_off':'images_on'); };
$('b-persona-toggle').onclick=function(){
 if(!ST) return;
 act(ST.persona_on===false?'persona_on':'persona_off'); };
$('b-ambient-toggle').onclick=function(){
 if(!ST) return;
 act(ST.ambient_on===false?'ambient_on':'ambient_off'); };
$('b-bait-toggle').onclick=function(){
 if(!ST) return;
 act(ST.bait_on===false?'bait_on':'bait_off'); };
$('b-memory-toggle').onclick=function(){
 if(!ST) return;
 act(ST.memory_on===false?'memory_on':'memory_off'); };
$('b-recap-toggle').onclick=function(){
 if(!ST) return;
 act(ST.recap_on===false?'recap_on':'recap_off'); };
$('b-whisper-toggle').onclick=function(){
 if(!ST) return;
 act(ST.whisper_on===false?'whisper_on':'whisper_off'); };
$('b-mood-toggle').onclick=function(){
 if(!ST) return;
 act(ST.mood_on===false?'mood_on':'mood_off'); };
$('b-stats-toggle').onclick=function(){
 if(!ST) return;
 act(ST.stats_on===false?'stats_on':'stats_off'); };
$('b-voice-toggle').onclick=function(){
 if(!ST) return;
 act(ST.voice_on===false?'voice_on':'voice_off'); };
$('b-smile-toggle').onclick=function(){
 if(!ST) return;
 act(ST.smile_on===false?'smile_on':'smile_off'); };
$('b-guard-toggle').onclick=function(){
 if(!ST) return;
 act(ST.guard_on===false?'guard_on':'guard_off'); };
function moodRequest(mode){
 var key=($('bmoodkey')||{}).value||'calm';
 var hours=($('bmoodhours')||{}).value||'4';
 busy(true); note('заявляю настроение…');
 fetch(API+'/api/bot/mood',{method:'POST',cache:'no-store',
  headers:{'Content-Type':'application/x-www-form-urlencoded',
   'X-Requested-With':'fetch'},
  body:'mode='+encodeURIComponent(mode)+'&key='+encodeURIComponent(key)+
       '&hours='+encodeURIComponent(hours)})
 .then(function(r){ if(r.status===401){note('🔒 нужен пароль');busy(false);return null;}
  if(!r.ok) throw new Error('http '+r.status); return r.json(); })
 .then(function(j){ if(!j) return; note(j.msg||''); busy(false); poll(); })
 .catch(function(e){ note('ошибка: '+e.message); busy(false); });
}
$('bmoodset').onclick=function(){ moodRequest('manual'); };
$('bmoodauto').onclick=function(){ moodRequest('auto'); };
(function(){
 var box=$('bmemorylist'); if(!box||box._wired) return; box._wired=true;
 box.addEventListener('click',function(ev){
  var b=ev.target.closest?ev.target.closest('button[data-memory-del]'):null;
  if(!b) return;
  busy(true); note('удаляю заметку…');
  fetch(API+'/api/bot/memory',{method:'POST',cache:'no-store',
   headers:{'Content-Type':'application/x-www-form-urlencoded',
    'X-Requested-With':'fetch'},
   body:'uid='+encodeURIComponent(b.dataset.uid)+'&text='+encodeURIComponent(b.dataset.text)})
  .then(function(r){ if(r.status===401){note('🔒 нужен пароль');busy(false);return null;}
   if(!r.ok) throw new Error('http '+r.status); return r.json(); })
  .then(function(j){ if(!j) return; note(j.msg||''); busy(false); poll(); })
  .catch(function(e){ note('ошибка: '+e.message); busy(false); });
 });
 var clr=$('bmemoryclear');
 if(clr) clr.onclick=function(){
  if(!confirm('Удалить ВСЕ заметки о собеседниках?')) return;
  busy(true); note('очищаю память…');
  fetch(API+'/api/bot/memory',{method:'POST',cache:'no-store',
   headers:{'Content-Type':'application/x-www-form-urlencoded',
    'X-Requested-With':'fetch'}, body:'clear=1'})
  .then(function(r){ if(r.status===401){note('🔒 нужен пароль');busy(false);return null;}
   if(!r.ok) throw new Error('http '+r.status); return r.json(); })
  .then(function(j){ if(!j) return; note(j.msg||''); busy(false); poll(); })
  .catch(function(e){ note('ошибка: '+e.message); busy(false); });
 };
})();
$('bambience').oninput=function(){ ambDirty=true; if(ST) paint(ST); };
$('b-amsave').onclick=function(){
 var ta=$('bambience'), btn=$('b-amsave');
 btn.disabled=true; note('сохраняю промпт реплик…');
 fetch(API+'/api/bot/ambience',{method:'POST',cache:'no-store',
  headers:{'Content-Type':'application/x-www-form-urlencoded',
   'X-Requested-With':'fetch'},
  body:'text='+encodeURIComponent(ta.value)})
 .then(function(r){
  if(r.status===401){ note('🔒 нужен пароль (браузер его не помнит)');
   btn.disabled=false; return null; }
  if(!r.ok) throw new Error('http '+r.status);
  return r.json();
 }).then(function(j){ if(!j) return;
  note(j.msg||'');
  if(j.ok){ ambDirty=false; if(j.ambience!=null) ta.value=j.ambience; }
  btn.disabled=false; if(j.ok) fastPoll();
 }).catch(function(e){ note('ошибка: '+e.message); btn.disabled=false; });
};
(function(){ var cb=$('bquieton');
 if(cb && !cb._wired){ cb._wired=true;
  cb.onchange=function(){ quietUI(this.checked); }; } })();
$('b-asave').onclick=function(){
 var mn=parseInt($('b-amin').value,10), mx=parseInt($('b-amax').value,10),
     pd=parseInt($('b-aper').value,10);
 var qon=!!($('bquieton')&&$('bquieton').checked);
 var qf=qon?$('b-aquietfrom').value:'', qt=qon?$('b-aquietto').value:'';
 if(qon&&(!qf||!qt)){ note('заполни оба времени тихих часов'); return; }
 if(![mn,mx,pd].every(Number.isFinite)){
  note('заполни все три числа'); return; }
 busy(true); note('сохраняю частоту…');
 fetch(API+'/api/bot/ambient',{method:'POST',cache:'no-store',
  headers:{'Content-Type':'application/x-www-form-urlencoded',
   'X-Requested-With':'fetch'},
  body:'min='+encodeURIComponent(mn)+'&max='+encodeURIComponent(mx)+
   '&perday='+encodeURIComponent(pd)+
   '&quietfrom='+encodeURIComponent(qf)+
   '&quietto='+encodeURIComponent(qt)})
 .then(function(r){
  if(r.status===401){ note('🔒 нужен пароль (браузер его не помнит)');
   busy(false); return null; }
  if(!r.ok) throw new Error('http '+r.status);
  return r.json();
 }).then(function(j){ if(!j) return;
  note(j.msg||''); busy(false); if(j.ok) fastPoll();
 }).catch(function(e){ note('ошибка: '+e.message); busy(false); });
};
$('b-say').onclick=function(){
 if(!ST) return;
 var b=$('b-say');
 b.disabled=true; note('ставлю заявку…');
 fetch(API+'/api/bot/say',{method:'POST',cache:'no-store',
  headers:{'Content-Type':'application/x-www-form-urlencoded',
   'X-Requested-With':'fetch'},body:'go=1'})
 .then(function(r){
  if(r.status===401){ note('🔒 нужен пароль (браузер его не помнит)');
   b.disabled=false; return null; }
  if(!r.ok) throw new Error('http '+r.status);
  return r.json();
 }).then(function(j){ if(!j) return;
  note(j.msg||'');
  b.disabled=false;
  if(j.ok){ sayHold=null; fastPoll(); }
  else {
   // отказ виден РЯДОМ с кнопкой (на телефоне строка note в другой
   // карточке не видна), держим 2 минуты, даже после перерисовки
   var d=new Date();
   sayHold={text:(j.msg||'отказано'), at:d.getTime(), until:d.getTime()+120000};
   var ss=$('bsaystate');
   if(ss){
    var p=function(n){return (n<10?'0':'')+n;};
    ss.innerHTML='⚠ '+esc(sayHold.text)+' · '+p(d.getHours())+':'+p(d.getMinutes());
   }
  }
 }).catch(function(e){ note('ошибка: '+e.message); b.disabled=false; });
};
$('b-dry-go').onclick=function(){
 if(!ST) return;
 var b=$('b-dry-go'), inp=$('bdrytext');
 var text=inp?String(inp.value||'').trim():'';
 if(!text){ note('введи текст'); return; }
 b.disabled=true; note('прогоняю…');
 fetch(API+'/api/bot/dry',{method:'POST',cache:'no-store',
  headers:{'Content-Type':'application/x-www-form-urlencoded',
   'X-Requested-With':'fetch'},body:'text='+encodeURIComponent(text)})
 .then(function(r){
  if(r.status===401){ note('🔒 нужен пароль'); b.disabled=false; return null; }
  if(!r.ok) throw new Error('http '+r.status); return r.json();
 }).then(function(j){ if(!j) return; note(j.msg||''); b.disabled=false; if(j.ok) fastPoll(); })
 .catch(function(e){ note('ошибка: '+e.message); b.disabled=false; });
};
// «Аналитика в чат»: тот же паттерн очереди, сводку считает код
// выпадающий список «Блок в чат»: [ключ, подпись, подсказка]
var STATS_BLOCKS=[
 ['core','Объём дня','сколько сегодня сообщений и от скольких людей, топ-3 болтуна'],
 ['top','Топ болтунов','кто больше всех писал сегодня (до 5 ников)'],
 ['words','Слово дня','самое частое слово чата, без служебных и ссылок'],
 ['smiles','Любимые смайлы','какие смайлы сегодня ставят чаще всего'],
 ['first','Открыл/закрыл день','кто написал первым с утра и последним вечером'],
 ['gap','Долгая тишина','самый большой перерыв между сообщениями за день'],
 ['dyads','Пара дня','кому чаще всех пишут (без обращений к боту)'],
 ['marathon','Марафонец','максимум реплик одним человеком за один час'],
 ['media','Длина и картинки','средняя длина реплики и сколько скинули картинок'],
 ['toBot','Я и чат','сколько раз ко мне обращались и что я ответила, моя доля в %'],
 ['hist','Профиль суток','палочками ▁▂▃█: в какие часы чат живее'],
 ['busiest','Живой час','самый активный час дня'],
 ['writer','Писатель дня','у кого больше всего символов, а не сообщений'],
 ['longest','Рекорд реплики','самое длинное сообщение дня и его автор'],
 ['questions','Вопрос дня','кто чаще всех спрашивает (больше знаков «?»)'],
 ['caps','Капс-мастер','кто громче всех пишет ЗАГЛАВНЫМИ БУКВАМИ'],
 ['owl','Ночная сова','кто пишет ночью (00:00–05:59 по Минску)'],
 ['early','Ранняя пташка','кто начал день раньше всех'],
 ['veteran','Ветеран дня','у кого самый длинный разрыв от первого до последнего сообщения'],
 ['smileStorm','Смайлопад','рекорд смайлов в одном сообщении'],
 ['visits','Ходки','сколько раз каждый заходил в чат (по системным строкам входа)'],
 ['personal','Любимое слово каждого','личный топ-слово у главных болтунов дня'],
 ['flash','Флешмоб-минута','самая плотная минута дня: сколько сообщений влетело'],
 ['newcomer','Новичок дня','ник, которого не было в предыдущие дни']
];
(function(){
 var sel=$('b-statsblock'); if(!sel) return;
 for (var i=0;i<STATS_BLOCKS.length;i++){
  var o=document.createElement('option');
  o.value=STATS_BLOCKS[i][0]; o.textContent=STATS_BLOCKS[i][1];
  o.title=STATS_BLOCKS[i][2];
  sel.appendChild(o);
 }
 var paint=function(){
  var v=sel.value, h=$('bstatshint');
  for (var j=0;j<STATS_BLOCKS.length;j++)
   if (STATS_BLOCKS[j][0]===v){ h.textContent=STATS_BLOCKS[j][2]; return; }
 };
 sel.onchange=paint; paint();
})();
$('b-statsone').onclick=function(){
 if(!ST) return;
 var b=$('b-statsone'), v=$('b-statsblock').value;
 b.disabled=true; note('считаю блок «'+v+'»…');
 fetch(API+'/api/bot/statssay',{method:'POST',cache:'no-store',
  headers:{'Content-Type':'application/x-www-form-urlencoded',
   'X-Requested-With':'fetch'},body:'go=1&want='+encodeURIComponent(v)})
 .then(function(r){
  if(r.status===401){ note('🔒 нужен пароль (браузер его не помнит)');
   b.disabled=false; return null; }
  if(!r.ok) throw new Error('http '+r.status);
  return r.json();
 }).then(function(j){ if(!j) return;
  note(j.msg||'');
  b.disabled=false;
  if(j.ok){ fastPoll(); }
 }).catch(function(e){ note('ошибка: '+e.message); b.disabled=false; });
};
$('b-statssay').onclick=function(){
 if(!ST) return;
 var b=$('b-statssay');
 b.disabled=true; note('считаю статистику…');
 fetch(API+'/api/bot/statssay',{method:'POST',cache:'no-store',
  headers:{'Content-Type':'application/x-www-form-urlencoded',
   'X-Requested-With':'fetch'},body:'go=1'})
 .then(function(r){
  if(r.status===401){ note('🔒 нужен пароль (браузер его не помнит)');
   b.disabled=false; return null; }
  if(!r.ok) throw new Error('http '+r.status);
  return r.json();
 }).then(function(j){ if(!j) return;
  note(j.msg||'');
  b.disabled=false;
  if(j.ok){ fastPoll(); }
 }).catch(function(e){ note('ошибка: '+e.message); b.disabled=false; });
};
$('berr').onchange=function(){ if(ST) paint(ST); };

// --- смена провайдера/модели --- (modelTouched, modelsCache объявлены наверху)
function renderModelInput(llm){
 // llm = {mode, model, default}; селект моделей уже заполнен под текущий
 // провайдер — тут только синхронизация выбора и блокировка для hermes
 var s=$('bmodel'), hermes=($('bmode').value==='hermes');
 s.disabled=hermes;
 if(hermes){
  s.innerHTML='<option value="">— дефолт агента: '+esc((llm&&llm.default)||'?')+' —</option>';
  return;
 }
 if(!s.options.length || (s.options.length===1 && !s.options[0].value))
  s.innerHTML='<option value="">— выбери модель —</option>';
 var want=(llm&&llm.model)||'';
 if(!modelTouched){
  var found=false;
  for(var i=0;i<s.options.length;i++)
   if(s.options[i].value===want){ found=true; break; }
  s.value=found?want:'';
 }
}
function loadModels(prov){
 // <select> один на все провайдеры — при каждом переключении перерисовываем
 // из кэша, иначе после визита в Google в OpenRouter остаются гугловские
 // модели и выбор «ломается»
 var s=$('bmodel');
 if(prov==='hermes'){ renderModelInput((ST&&ST.llm)||{}); return; }
 var fill=function(html){ modelsCache[prov]=html;
  if($('bmode').value===prov){ s.innerHTML=html; renderModelInput(ST&&ST.llm); } };
 if(modelsCache[prov]){ s.innerHTML=modelsCache[prov]; renderModelInput(ST&&ST.llm); return; }
 s.innerHTML='<option value="">— загружаю модели… —</option>';
 fetch(API+'/api/bot/models?provider='+encodeURIComponent(prov),{cache:'no-store'})
 .then(function(r){ return r.json(); })
 .then(function(j){
  if(!j.ok){ s.innerHTML='<option value="">— список недоступен —</option>'; return; }
  fill('<option value="">— выбери модель —</option>'+
   j.models.slice(0,600).map(function(m){
    var lbl=m[0]+(m[1]?(m[1]==='free'?' — free':' — '+m[1]):'');
    return '<option value="'+esc(m[0])+'">'+esc(lbl)+'</option>';
   }).join(''));
 }).catch(function(){
  s.innerHTML='<option value="">— список недоступен —</option>';
 });
}
$('bmode').onchange=function(){
 modelTouched=true;
 loadModels(this.value);
};
$('bmodel').onchange=function(){ modelTouched=true; };
$('b-mset').onclick=function(){
 var mode=$('bmode').value, m=$('bmodel').value.trim();
 if((mode==='openrouter'||mode==='gemini'||mode==='opencode-go')&&!m){ note('Сначала выбери модель из списка:'); return; }
 var btn=this; btn.disabled=true; note('меняю…');
 fetch(API+'/api/bot/model',{method:'POST',cache:'no-store',
  headers:{'Content-Type':'application/x-www-form-urlencoded',
   'X-Requested-With':'fetch'},
  body:'mode='+encodeURIComponent(mode)+'&model='+encodeURIComponent(m)
 }).then(function(r){
  if(r.status===401){ note('🔒 нужен пароль'); return null; }
  if(!r.ok) throw new Error('http '+r.status);
  return r.json();
 }).then(function(j){ if(!j) return;
  note(j.msg||'');
  if(j.ok){ modelTouched=false; if(j.llm&&ST){ ST.llm=j.llm; renderModelInput(j.llm); } }
  poll(); // свежая строка «Настроено…» без ожидания следующего тика
 }).catch(function(e){ note('ошибка: '+e.message); })
 .then(function(){ btn.disabled=false; });
};

function personaMarkDirty(){ personaDirty=true; if(ST) paint(ST); }
$('bpersona').oninput=personaMarkDirty;
function savePersona(){
 var ta=$('bpersona'), btn=$('b-psave'), rev=$('b-prevert');
 btn.disabled=true; rev.disabled=true;
 note('сохраняю персону…');
 fetch(API+'/api/bot/persona',{method:'POST',cache:'no-store',
  headers:{'Content-Type':'application/x-www-form-urlencoded',
   'X-Requested-With':'fetch'},
  body:'persona='+encodeURIComponent(ta.value)
 }).then(function(r){
  if(r.status===401){ note('🔒 нужен пароль (браузер его не помнит)'); return null; }
  if(r.status===400){ return r.json().then(function(j){
   throw new Error(j.msg||'некорректный текст'); }); }
  if(!r.ok) throw new Error('http '+r.status);
  return r.json();
 }).then(function(j){
  note(j.msg||'персону сохранил');
  if(j.ok&&j.persona){ // сервер прислал то, что реально записал
   ST.persona=j.persona; personaDirty=false; ta.value=j.persona; paint(ST);
  }
 }).catch(function(e){ note('ошибка сохранения: '+e.message); })
 .then(function(){ btn.disabled=false; rev.disabled=false; });
}
$('b-psave').onclick=savePersona;
$('b-prevert').onclick=function(){
 var ta=$('bpersona');
 ta.value=(ST&&ST.persona)||''; personaDirty=false; paint(ST);
 note('правку откатил — показываю сохранённую персону');
};
$('bpersona').addEventListener('keydown',function(e){
 if((e.ctrlKey||e.metaKey)&&(e.key==='Enter'||e.keyCode===13)){
  e.preventDefault(); savePersona();
 }
});
</script>
</body></html>"""
BOT_PAGE = BOT_PAGE.replace("__UI_TOKENS__", UI_TOKENS_THEME_ALL).replace("__UI_THEME__", UI_THEME_JS + UI_THEME_BTN)
# ── /rainbow: конвертер BBCode-расцветок для чата talk.grodno.by ────────────
# Чат понимает теги [c=#RRGGBB]…[/c], [b], [i], [u], [s] (парсер стековый,
# вложенность работает — см. справку в его фронтенде). Страница публичная:
# секретов на ней нет, это просто генератор разметки. Лимит сообщения чата —
# 500 символов, поэтому по буквам красятся только короткие фразы.
RAINBOW_PAGE = r"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Радуга для чата</title>
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<style>
__UI_TOKENS__
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--txt);font-family:var(--font);
 min-height:100vh;display:flex;flex-direction:column;align-items:center;padding:40px 16px}
a{color:var(--acc);text-decoration:none}
a:hover{text-decoration:underline}
h1{font-size:26px;margin:14px 0 6px;font-weight:600}
.sub{color:var(--dim);font-size:13px;margin-bottom:18px}
.wrap{width:100%;max-width:720px;display:flex;flex-direction:column;gap:14px}
textarea,input[type=text]{width:100%;background:var(--surface-2);color:var(--txt);
 border:1px solid var(--border);border-radius:10px;padding:12px;font-family:inherit;
 font-size:15px;resize:vertical}
textarea:focus,input:focus{outline:2px solid var(--acc);outline-offset:1px}
.modes{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px}
.modes button{padding:10px 8px;font-size:14px;border:1px solid var(--border);border-radius:10px;
 background:var(--surface-2);color:var(--txt);cursor:pointer;font-family:inherit}
.modes button.on{background:var(--accent);border-color:var(--accent);color:var(--accent-on);font-weight:600}
.row{display:flex;flex-wrap:wrap;gap:12px;align-items:center;font-size:14px}
.row label{display:flex;align-items:center;gap:6px;cursor:pointer;color:var(--dim)}
.row input[type=color]{width:34px;height:26px;border:none;background:none;cursor:pointer;padding:0}
.row input[type=checkbox]{accent-color:var(--acc);width:16px;height:16px}
#duo2,#duo1{display:none}
body.duo #duo1,body.duo #duo2{display:inline-block}
.out{width:100%}
.out textarea{min-height:110px;font-size:13px;font-family:var(--font-mono)}
.cnt{font-size:13px;color:var(--dim)}
.cnt.warn{color:var(--warn)}.cnt.bad{color:var(--bad)}
button.act{padding:10px 18px;font-size:15px;border:none;border-radius:10px;
 background:var(--accent);color:var(--accent-on);cursor:pointer;font-family:inherit}
button.act.gray{background:var(--surface-2)}
.prev{background:var(--inset);border:1px solid var(--border-soft);border-radius:12px;padding:14px;
 font-size:17px;line-height:1.6;min-height:54px;word-break:break-word}
.prev b{font-weight:700}
.note{color:var(--dim);font-size:12.5px;line-height:1.6}
footer{margin-top:auto;padding-top:36px;color:var(--dim);font-size:12px}
@media (max-width:760px){
 .modes button,button.act,button.theme-btn{min-height:44px}
 button.theme-btn{min-width:44px}
 .wrap a{display:inline-flex;align-items:center;min-height:44px}
 .row input[type=color]{width:44px;height:44px}
 .row input[type=checkbox]{width:44px;height:44px;min-width:44px}
 .row label{min-height:44px}
}
</style></head>
<body>__UI_THEME__
<div class="wrap">
<div style="width:100%"><a href="/bot">← к пульту Авоськи</a></div>
<h1>🌈 Радужный текст для чата</h1>
<div class="sub">talk.grodno.by понимает <code>[c=#RRGGBB]текст[/c]</code>.
 Получился код — скопируй и вставь в поле чата.</div>

<textarea id="src" rows="3" placeholder="Напиши фразу, которую покрасить…"></textarea>

<div class="modes" id="modes">
 <button data-m="rl" class="on">Радуга · по буквам</button>
 <button data-m="rw">Радуга · по словам</button>
 <button data-m="gl">Плавный градиент</button>
 <button data-m="duo">Два цвета</button>
 <button data-m="fire">Огонь</button>
 <button data-m="sea">Море</button>
 <button data-m="neon">Неон</button>
 <button data-m="rnd">Случайный</button>
</div>

<div class="row">
 <span id="duo1">от <input type="color" id="c1" value="#ff0000"></span>
 <span id="duo2">до <input type="color" id="c2" value="#0000ff"></span>
 <label><input type="checkbox" id="bold"> жирный [b]</label>
</div>

<div class="out">
 <textarea id="out" readonly placeholder="…тут появится BBCode"></textarea>
 <div class="row" style="margin-top:8px">
  <span class="cnt" id="cnt">0 / 500</span>
  <button class="act" id="copy">Скопировать</button>
  <button class="act gray" id="clear">Очистить</button>
 </div>
</div>

<div class="prev" id="prev"><span style="color:var(--dim)">предпросмотр…</span></div>
<div class="note">Лимит сообщения в чате — 500 символов. Одна покрашенная буква
 стоит ~16 символов, слово — ~20, поэтому для фраз длиннее пары слов бери
 «по словам» или «плавный градиент». «Два цвета» плавно идёт от первого ко
 второму; «случайный» — свой цвет каждой букве/слову.</div>
</div>
<footer>https://torsed.online/rainbow</footer>
<script>
(function(){
'use strict';
var PAL={
 rl:['FF0000','FF7F00','FFFF00','00C000','0080FF','4B0082','9400D3'],
 fire:['FF2000','FF6A00','FFB300','FFD500','FF8500'],
 sea:['00C2A8','00BFFF','0066FF','00E5FF','0090FF'],
 neon:['FF00FF','00FF7F','00FFFF','FFFF00','FF3366','7F5CFF','39FF14']};
var mode='rl',src=document.getElementById('src'),out=document.getElementById('out'),
 cnt=document.getElementById('cnt'),prev=document.getElementById('prev');
function hslHex(h,s,l){s/=100;l/=100;var k=function(n){return(n+h/30)%12},
 a=s*Math.min(l,1-l),f=function(n){return l-a*Math.max(-1,Math.min(k(n)-3,Math.min(9-k(n),1)))};
 return[f(0),f(8),f(4)].map(function(v){
  return Math.round(255*v).toString(16).padStart(2,'0')}).join('').toUpperCase();}
function rndHex(){return hslHex(Math.floor(Math.random()*360),95,55)}
function units(s,byWord){
 if(!byWord)return Array.from(s);
 return s.split(/(\s+)/).filter(function(x){return x.length});}
function build(){
 var s=src.value;if(!s.trim()){out.value='';upd('');return;}
 var byWord=(mode==='rw'),res=[],i=0,n=0,j;
 var us=units(s,byWord);
 // n — число КРАСИМЫХ единиц (пробелы не считаются)
 for(j=0;j<us.length;j++)if(!/^\s+$/.test(us[j]))n++;
 var c1=document.getElementById('c1').value.slice(1).toUpperCase(),
  c2=document.getElementById('c2').value.slice(1).toUpperCase();
 for(j=0;j<us.length;j++){
  var u=us[j];
  if(/^\s+$/.test(u)){res.push(u);continue;}
  var col;
  if(mode==='rl'||mode==='rw')col=PAL.rl[i%7];
  else if(mode==='fire')col=PAL.fire[i%5];
  else if(mode==='sea')col=PAL.sea[i%5];
  else if(mode==='neon')col=PAL.neon[i%7];
  else if(mode==='rnd')col=rndHex();
  else if(mode==='gl')col=hslHex(n>1?i*300/(n-1):0,95,52);
  else if(mode==='duo'){var t=n>1?i/(n-1):0;
   col=[0,1,2].map(function(k){
    var v=Math.round(parseInt(c1.substr(k*2,2),16)*(1-t)+
     parseInt(c2.substr(k*2,2),16)*t);
    return v.toString(16).padStart(2,'0')}).join('').toUpperCase();}
  i++;
  res.push('[c=#'+col+']'+u+'[/c]');
 }
 var o=res.join('');
 if(document.getElementById('bold').checked)o='[b]'+o+'[/b]';
 out.value=o;upd(o);
}
function upd(o){
 var L=o.length;
 cnt.textContent=L+' / 500'+(L>500?' — НЕ влезет в чат':'');
 cnt.className='cnt'+(L>500?' bad':(L>450?' warn':''));
 prev.innerHTML=o?esc(o).replace(/\[c=#([0-9a-fA-F]{6})\]/g,
  '<span style="color:#$1">').replace(/\[\/c\]/g,'</span>')
  .replace(/\[b\]/g,'<b>').replace(/\[\/b\]/g,'</b>')
  .replace(/\n/g,'<br>'):'<span style="color:var(--dim)">предпросмотр…</span>';
}
function esc(s){return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')}
document.getElementById('modes').addEventListener('click',function(e){
 var b=e.target.closest('button');if(!b)return;
 mode=b.dataset.m;
 [].forEach.call(this.querySelectorAll('button'),function(x){
  x.classList.toggle('on',x===b)});
 document.body.classList.toggle('duo',mode==='duo');
 build();});
['src','bold','c1','c2'].forEach(function(id){
 document.getElementById(id).addEventListener('input',build);});
document.getElementById('copy').addEventListener('click',function(){
 var t=out.value;if(!t)return;
 function done(){this.textContent='Скопировано ✓';var b=this;
  setTimeout(function(){b.textContent='Скопировать'},1500);}
 if(navigator.clipboard&&navigator.clipboard.writeText){
  navigator.clipboard.writeText(t).then(done.bind(this),function(){fb()});
 }else fb();
 function fb(){out.removeAttribute('readonly');out.select();
  try{document.execCommand('copy');done.call(document.getElementById('copy'));}
  catch(e){}out.setAttribute('readonly','');}});
document.getElementById('clear').addEventListener('click',function(){
 src.value='';out.value='';upd('');src.focus();});
upd('');
})();
</script>
</body></html>"""
RAINBOW_PAGE = RAINBOW_PAGE.replace("__UI_TOKENS__", UI_TOKENS_THEME_ALL).replace("__UI_THEME__", UI_THEME_JS + UI_THEME_BTN)

DJ_PAGE = r"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>RADIO — DJ пульт</title>
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<style>
__UI_TOKENS__

:root{color-scheme:dark;
 --bg:#0e1116;--panel:#171b21;--panel2:#1d222a;--line:#2b323c;--line2:#3a4350;
 --text:#e9edf2;--dim:#c5ced9;--muted:#aab6c4;--accent:#6aa9ff;--ok:#54c88a;--warn:#e2b463;--danger:#ec7a82;
 --shadow:0 1px 2px rgba(0,0,0,.35)}
body.light{color-scheme:dark;--bg:#0e1116;--panel:#171b21;--panel2:#1d222a;--line:#2b323c;--line2:#3a4350;
 --text:#e9edf2;--dim:#c5ced9;--muted:#aab6c4;--accent:#6aa9ff;--ok:#54c88a;--warn:#e2b463;--danger:#ec7a82;
 --shadow:0 1px 2px rgba(0,0,0,.35)}
*{box-sizing:border-box}
[hidden]{display:none!important}
html,body{margin:0;min-height:100%}
body{background:var(--bg);color:var(--text);font:16px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,sans-serif}
.topbar{max-width:1560px;margin:0 auto;padding:20px;display:flex;align-items:center;gap:16px;flex-wrap:wrap}
.brand{display:flex;align-items:center;gap:12px;min-width:0}
.mark{width:42px;height:42px;border-radius:10px;border:1px solid var(--line2);background:var(--panel2);
 display:grid;place-items:center;flex:0 0 42px}
.mark svg{width:22px;height:22px;stroke:var(--accent)}
.brand h1{font-size:18px;letter-spacing:.12em;margin:0;text-transform:uppercase}
.brand .sub{font-size:14px;color:var(--dim)}
.top-right{margin-left:auto;display:flex;align-items:center;gap:16px;flex-wrap:wrap}
.mobile-menu{display:contents}
.menu-btn{display:none}
/* компактные иконки статусов в шапке (мобильный вариант) */
.mstatus{display:none;align-items:center;gap:6px}
.ms-chip{display:inline-flex;align-items:center;justify-content:center;width:32px;height:32px;flex:none;
 border:1px solid var(--line2);border-radius:8px;background:var(--panel);color:var(--muted)}
.ms-chip svg{width:16px;height:16px;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
.ms-chip.on,.ms-chip.ok{color:var(--ok)}
.ms-chip.off,.ms-chip.bad{color:var(--danger)}
.status-strip{display:flex;gap:8px;flex-wrap:wrap}
.status-chip{display:inline-flex;align-items:center;gap:7px;min-height:36px;padding:5px 11px;border:1px solid var(--line2);
 border-radius:8px;background:var(--panel);color:var(--dim);font-size:14px}
.status-chip b{color:var(--text);font-weight:600}
.chip-ico{display:none;width:18px;height:18px;flex:none;stroke:currentColor;fill:none;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
.clock{font-variant-numeric:tabular-nums;color:var(--dim);font-size:15px}
.nav{display:flex;gap:14px;font-size:15px}
.nav a{display:inline-flex;align-items:center;min-height:36px}
.nav a{color:var(--accent);text-decoration:none}
.nav a:hover{text-decoration:underline}

/* --- Раскладка страницы ---
   Панели — прямые дети .layout, порядок задаётся grid-template-areas.
   Медиатека занимает всю ширину: в ней длинные названия треков и
   пути, которые в узкой колонке переносились по одному слову. */
.layout{max-width:1560px;margin:0 auto;padding:0 20px 24px;display:grid;gap:16px;align-items:start;
 grid-template-columns:minmax(0,1fr);
 grid-template-areas:"status" "now" "queue" "add" "lib" "air" "cheats"}
.status-panel{grid-area:status}
#nowPanel{grid-area:now}
#requestsPanel{grid-area:add}
#queuePanel{grid-area:queue}
#libraryPanel{grid-area:lib}
#airPanel{grid-area:air}
#cheatsPanel{grid-area:cheats}

/* Строка состояния: одна полоса вместо дублей в шапке и в панели управления. */
.status-panel{display:flex;align-items:center;gap:10px 18px;flex-wrap:wrap;padding:12px 18px}
.status-rail{display:flex;gap:8px;flex-wrap:wrap;flex:1 1 auto;min-width:0}
.stat{display:inline-flex;align-items:baseline;gap:6px;padding:5px 11px;border:1px solid var(--line2);
 border-radius:8px;background:var(--panel2);white-space:nowrap}
.stat-k{font-size:13px;color:var(--muted)}
.stat-v{font-size:14px;color:var(--text);font-weight:650}
.status-side{font-size:13px;color:var(--muted);white-space:nowrap}

/* Блок добавления: два пути рядом, каждый со своим заголовком и пояснением. */
.add-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}
.add-cell{min-width:0;padding:14px;border:1px solid var(--line);border-radius:10px;background:var(--panel2)}
.add-cell .group-label{display:flex;align-items:baseline;gap:8px;flex-wrap:wrap;margin-bottom:10px}
.add-cell .hint{font-size:13px;color:var(--muted);text-transform:none;letter-spacing:0;font-weight:400}
.add-cell .request-composer{margin-bottom:0}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:18px;min-width:0}
.panel-head{display:flex;align-items:center;gap:10px;margin-bottom:14px}
.panel-head h2{font-size:13px;text-transform:uppercase;letter-spacing:.12em;color:var(--dim);margin:0;font-weight:700}
.panel-head .line{flex:1;height:1px;background:var(--line)}
.tag{font-size:12px;text-transform:uppercase;letter-spacing:.08em;border:1px solid var(--line2);border-radius:99px;padding:3px 8px;color:var(--muted)}
#qstate{color:var(--text);font-size:12px;letter-spacing:.04em;border-color:var(--line2)}
.muted{color:var(--muted)}
.dim{color:var(--dim)}
.small{font-size:14px}

.now-grid{display:grid;grid-template-columns:88px minmax(0,1fr);gap:16px;align-items:center}
.cover{width:72px;height:72px;border-radius:10px;background:transparent;border:none;display:grid;place-items:center;overflow:visible}
.vinyl{width:72px;height:72px;border-radius:10px;background:transparent;border:1px solid var(--line2);display:grid;place-items:center;position:relative;box-shadow:none}
.vinyl svg{width:28px;height:28px;stroke:var(--dim);fill:none;stroke-width:1.6}
.vinyl::before{content:none}
.vinyl::after{content:none}
.vinyl i{display:none}
.vinyl.spin svg{animation:cover-pulse 1.8s ease-in-out infinite}
@keyframes cover-pulse{50%{opacity:.55}}
@keyframes vinyl-spin{to{transform:rotate(360deg)}}
.now-state{display:inline-flex;align-items:center;gap:8px;font-size:13px;text-transform:uppercase;letter-spacing:.1em;color:var(--muted);margin-bottom:6px}
.now-state .dot{display:none}
.state-ico{display:inline-grid;place-items:center;width:14px;height:14px}
.state-ico svg{width:12px;height:12px;fill:currentColor}
.ico-stop{display:none}
.now-state.live{color:var(--ok)}
.now-state.live .ico-play{display:block}
.now-state.off{color:var(--muted)}
.now-state.off .ico-play{display:none}
.now-state.off .ico-stop{display:block}
#track{font-size:30px;line-height:1.2;margin:0 0 4px;font-weight:680;overflow-wrap:anywhere}
#artist{font-size:17px;color:var(--dim);margin-bottom:10px}
.meta-row{display:flex;gap:8px;flex-wrap:wrap}
.meta{padding:4px 9px;border:1px solid var(--line2);border-radius:8px;background:var(--panel2);font-size:14px;color:var(--dim)}
.progress-block{margin-top:16px;margin-bottom:28px;border-top:1px solid var(--line);padding-top:14px}
.progress-line{height:12px;background:#0b0f14;border:1px solid var(--line2);border-radius:99px;box-shadow:inset 0 1px 3px rgba(0,0,0,.6)}
.progress-line span{display:block;position:relative;height:100%;width:0;min-width:12px;background:linear-gradient(90deg,var(--accent),#43d9ff);border-radius:99px}
.progress-line span::after{content:"";position:absolute;right:-5px;top:50%;width:13px;height:13px;transform:translateY(-50%);border-radius:50%;background:#f2f8ff;border:2px solid var(--accent);box-shadow:0 0 0 2px rgba(106,169,255,.25),0 0 10px rgba(106,169,255,.8)}
.progress-line.live span{width:100%}
.progress-line[data-state="known"] span{transition:width .35s ease}
.progress-line[data-state="unknown"] span,.progress-line[data-state="off"] span{width:0;background:transparent;animation:none}
.progress-line[data-state="unknown"] span::after,.progress-line[data-state="off"] span::after{display:none}
.progress-line[data-state="unknown"],.progress-line[data-state="off"]{background:var(--panel2);border-color:var(--line);box-shadow:none}
@keyframes progress-unknown{from{background-position:-160px 0}to{background-position:160px 0}}
.progress-meta{display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-top:8px;font-size:14px;color:var(--muted)}
.next-track{margin-top:8px;border:1px solid var(--line);border-radius:10px;padding:12px 14px;background:var(--panel2)}
.next-label{font-size:13px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);margin-bottom:4px}
.player-actions{display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin-top:16px}
.btn{font:inherit;font-size:15px;font-weight:650;min-height:46px;padding:11px 17px;border-radius:9px;border:1px solid var(--line2);
 background:var(--panel2);color:var(--text);cursor:pointer;opacity:1}
.btn.primary{background:var(--accent);border-color:var(--accent);color:#0b1524;opacity:1}
.btn.state-on{background:var(--ok);border-color:var(--ok);color:#071a10;opacity:1;box-shadow:0 0 0 1px rgba(84,200,138,.25)}
.empty-state{display:flex;align-items:center;gap:16px;min-height:120px;padding:18px;border:1px dashed var(--line);border-radius:11px;background:var(--panel2)}
@media(max-width:767px){.empty-state{min-height:104px;padding:13px;gap:11px}.empty-state svg{width:36px;height:36px}.empty-state b{font-size:14px}.empty-state span{font-size:12px}}
.empty-state svg{width:46px;height:46px;flex:none;stroke:var(--accent);fill:none;stroke-width:1.6}
.empty-state b{display:block;font-size:16px;margin-bottom:4px}
.empty-state span{font-size:14px;color:var(--muted);line-height:1.5}
.btn.state-off{background:var(--panel2);border-color:var(--line2);color:var(--muted);opacity:.8}
.btn.state-on:hover{background:var(--ok);opacity:.94}
.btn-toggle{min-height:44px}
.fold-panel{border-top:1px solid var(--line);margin-top:12px;padding-top:10px}
/* Блоки больше не сворачиваются: содержимое видно всегда, а длинные списки
   прокручиваются внутри своей карточки, чтобы страница не росла на десятки
   тысяч пикселей. */
.fold-panel>summary{display:none}
.debug-log{margin-top:10px;border-top:1px solid var(--line);padding-top:8px}
.debug-log summary{display:none}
/* Выполненные заявки — свёрнутый блок. Список без маркеров: раньше ul
   получал стандартные буллеты, а бейдж с названием слипались в строку. */
.qdone{margin-top:12px;border-top:1px solid var(--line);padding-top:8px}
.qdone>summary{min-height:34px;display:flex;align-items:center;font-size:13px;color:var(--muted);
 cursor:pointer;list-style:none}
.qdone>summary::-webkit-details-marker{display:none}
.qdone>summary::before{content:"▸";margin-right:7px;font-size:11px;transition:transform .15s ease}
.qdone[open]>summary::before{transform:rotate(90deg)}
.qdone .qlist{max-height:260px;overflow:auto;list-style:none;margin:8px 0 0;padding:0;
 display:flex;flex-direction:column;gap:6px}
.qdone .qlist li{display:flex;align-items:center;gap:10px;padding:6px 8px;border-radius:8px;background:var(--panel2)}
.qdone .qlist li .t{min-width:0;flex:1;overflow-wrap:anywhere;font-size:14px;color:var(--dim)}
/* Очередь плеера (Icecast) — что реально стоит в эфире после текущего трека. */
.airq{margin-top:12px;border-top:1px solid var(--line);padding-top:8px}
.airq>summary{min-height:34px;display:flex;align-items:center;gap:8px;font-size:13px;color:var(--muted);
 cursor:pointer;list-style:none}
.airq>summary::-webkit-details-marker{display:none}
.airq>summary::before{content:"▸";margin-right:7px;font-size:11px;transition:transform .15s ease}
.airq[open]>summary::before{transform:rotate(90deg)}
.airq-n{color:var(--muted);font-variant-numeric:tabular-nums}
.airq-list{max-height:220px;overflow:auto;list-style:none;margin:8px 0 0;padding:0;
 display:flex;flex-direction:column;gap:4px}
.airq-list li{padding:5px 9px;border-radius:8px;background:var(--panel2);font-size:14px;color:var(--dim);
 overflow-wrap:anywhere}
/* Памятка команд: три уровня, прокрутка внутри карточки. */
.cheats{margin-top:2px}
.cheats .cheat-grid{max-height:420px;overflow:auto;scrollbar-width:thin;
 scrollbar-color:var(--line2) var(--panel)}
/* Диагностика ограничена по высоте — раньше она растягивала колонку. */
.debug-log .log-lines{max-height:220px;overflow:auto;scrollbar-width:thin;
 scrollbar-color:var(--line2) var(--panel)}
.debug-log .log-lines{font:12px/1.6 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;color:var(--dim);white-space:pre-wrap;
 overflow-wrap:anywhere;padding:10px 12px;border:1px solid var(--line);border-radius:8px;background:var(--panel2)}
.btn.danger{color:var(--danger);border-color:#6d3b40}
.btn:disabled{cursor:not-allowed;opacity:.52;filter:grayscale(.45);border-style:dashed;
 background:var(--panel2);color:var(--muted);box-shadow:none}
.btn.primary:disabled{background:#2a3545;border-color:#3c4b60;color:#9fb2cc}
.btn.danger:disabled{border-color:#4c3a40;color:#9c777d}
input:disabled,select:disabled{opacity:.58;cursor:not-allowed}
.file-drop.disabled{opacity:.58}
.file-drop.disabled span{color:var(--muted)}
.vol{display:inline-flex;align-items:center;gap:8px;font-size:14px;color:var(--dim)}
.vol input{width:120px;height:28px;accent-color:var(--accent)}
/* Громкость — отдельный блок, не второй прогресс-бар */
.vol-row{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-top:14px;padding-top:12px;border-top:1px solid var(--line)}
.vol-ico{display:grid;place-items:center;flex:none;width:34px;height:34px;border:1px solid var(--line2);border-radius:8px;background:var(--panel2);color:var(--dim);cursor:pointer;padding:0}
.vol-ico svg{width:17px;height:17px;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
.vol-ico:hover{color:var(--accent);border-color:var(--accent)}
.vol-ico.muted{color:var(--danger);border-color:#6d3b40}
.vol-track{position:relative;display:flex;align-items:center;gap:10px;flex:1 1 200px;min-width:140px}
.vol-track input[type=range]{flex:1 1 auto;width:100%;min-width:0;height:34px;accent-color:var(--accent);cursor:pointer}
.vol-num{flex:none;min-width:46px;text-align:right;font-variant-numeric:tabular-nums;font-size:14px;color:var(--text)}
a.stream-link{color:var(--accent);text-decoration:none;font-size:14px;min-height:24px;display:inline-flex;align-items:center}
.stream-stopped{font-size:13px;color:var(--muted)}
/* пустое состояние плеера: одна нейтральная полоса вместо пустых элементов */
.stopped-box{margin-top:14px;padding:12px 14px;border:1px dashed var(--line2);border-radius:10px;background:var(--panel2);
 display:flex;align-items:center;gap:10px;color:var(--muted);font-size:14px}
.stopped-box svg{width:18px;height:18px;flex:none;fill:none;stroke:var(--muted);stroke-width:1.7}
.stopped-line{height:6px;margin-top:10px;border-radius:99px;background:var(--panel2);border:1px solid var(--line)}
.now-panel-off .progress-block,.now-panel-off .player-actions,.now-panel-off .next-track{display:none}

.request-composer{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:10px;margin-bottom:14px}
input[type=text],select{width:100%;min-height:44px;padding:10px 12px;border:1px solid var(--line2);border-radius:9px;
 background:var(--panel2);color:var(--text);font:inherit;font-size:15px;opacity:.85}
input::placeholder{color:var(--muted)}
.list{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:8px}
.row{display:flex;gap:12px;align-items:center;padding:12px;border:1px solid var(--line);border-radius:10px;background:var(--panel2);min-width:0}
.row .num{min-width:30px;font-variant-numeric:tabular-nums;color:var(--muted);font-size:15px}
.row .body{min-width:0;flex:1}
.row strong{display:block;font-size:15px;font-weight:650;white-space:normal;overflow-wrap:anywhere;line-height:1.3}
.row small{display:block;font-size:14px;color:var(--muted);white-space:normal;overflow-wrap:anywhere}
.row-actions{display:flex;gap:8px;flex-wrap:wrap;justify-content:flex-end}
.row-actions .btn{min-height:42px;padding:8px 12px;font-size:14px}
.queue-summary{display:flex;align-items:baseline;gap:10px;margin-bottom:14px}
.queue-summary b{font-size:30px;line-height:1;color:var(--accent)}
.queue-summary span{font-size:15px;color:var(--dim)}
.control-status{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px}
.control-status .meta{flex:1 1 120px;text-align:left}
.control-groups{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}
.control-group{border:1px solid var(--line);border-radius:10px;padding:16px;background:var(--panel2);min-width:0}
.group-label{font-size:14px;color:var(--dim);margin-bottom:8px}
/* Кнопки в группе: минимум 108px на кнопку, иначе в узкой колонке подпись
   переносится по одной букве в столбик. auto-fit уводит их в одну колонку. */
.group-actions{display:grid;grid-template-columns:repeat(auto-fit,minmax(108px,1fr));gap:8px}
.group-actions .btn{width:100%;min-width:0;white-space:normal;text-align:center;line-height:1.25;overflow-wrap:break-word}
.transition-actions{grid-template-columns:1fr}
/* Медиатека: загрузка и фильтры делят верхний ряд, список файлов занимает
   отдельную строку во всю ширину панели. В трёх колонках список сжимался
   до ~216px, и названия треков не помещались. */
/* Медиатека во всю ширину: панель инструментов, загрузка, сетка файлов. */
.lib-toolbar{display:flex;gap:12px;flex-wrap:wrap;align-items:center;margin-bottom:12px}
.lib-search{display:flex;gap:8px;flex:1 1 420px;min-width:0}
.lib-search input{flex:1 1 auto;min-width:0}
.lib-search select{flex:0 0 auto;width:auto;min-width:150px}
.lib-upload{display:flex;gap:12px;flex-wrap:wrap;align-items:center;padding:12px 14px;margin-bottom:10px;
 border:1px dashed var(--line2);border-radius:10px;background:var(--panel2)}
.lib-upload .file-drop{flex:1 1 260px;min-width:0}
.lib-upload .group-actions{flex:0 1 auto}
.lib-status{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:8px}
.lib-status .dim{font-size:14px}
.check{display:flex;align-items:center;gap:8px;min-height:44px;font-size:15px;color:var(--dim)}
.filters{display:flex;gap:6px;flex-wrap:wrap}
.filters .btn{min-height:38px;padding:7px 11px;font-size:14px}
.file-list-note{font-size:15px;color:var(--muted);margin:0 0 12px}
/* Медиатека: широкая сетка колонок. Внутренняя разметка элемента описана
   ниже через #libList (id важнее класса), здесь только раскладка. */
.lib-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(330px,100%),1fr));gap:8px;
 align-content:start;max-height:560px;overflow:auto;margin:0;padding:2px;
 scrollbar-width:thin;scrollbar-color:var(--line2) var(--panel)}
.file-drop{border:1px dashed var(--line2);border-radius:10px;padding:16px;text-align:center;display:flex;flex-direction:column;gap:4px;color:var(--text);min-height:74px;justify-content:center}
.file-drop span{font-size:15px;font-weight:650}
.file-drop small{font-size:14px;color:var(--muted)}
#libList li{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:12px;align-items:center;
 padding:14px 16px;border:1px solid var(--line);border-radius:9px;background:var(--panel)}
#libList li .t{min-width:0;overflow-wrap:break-word;word-break:normal;line-height:1.4;display:flex;align-items:flex-start;gap:16px;overflow:visible}
/* Кнопки действий по ширине не задаём: фиксированные 240px выдавливали
   колонку с названием в ноль, когда список оказывался в узком контейнере.
   Теперь блок действий занимает ровно столько, сколько нужно кнопкам,
   а название забирает остаток. */
#libList li .rowact{display:flex;gap:8px;justify-content:flex-end;flex-wrap:wrap;width:auto;max-width:none;padding-left:8px}
#libList li .rowact .btn{min-width:0;white-space:nowrap;min-height:44px;padding:9px 12px;width:auto;text-align:center;box-sizing:border-box}
.row .n,.list li .n{min-width:30px;color:var(--muted);font-variant-numeric:tabular-nums;font-size:15px}
.row .t,.list li .t{min-width:0;flex:1;overflow-wrap:anywhere}
#qlist li{display:grid;grid-template-columns:28px minmax(0,1fr) auto auto;gap:12px;align-items:center}
.list li{display:flex;gap:12px;align-items:flex-start}
.libbadge{display:inline-flex;align-items:center;gap:6px;margin-right:0;flex:none;font-size:12px;line-height:1.2;padding:3px 8px;border-radius:999px;border:1px solid var(--line2);color:var(--dim);background:var(--panel)}
.libbadge::before{content:"";width:9px;height:9px;flex:none;background:var(--muted)}
.libbadge.youtube::before{background:var(--danger);clip-path:polygon(0 0,100% 50%,0 100%)}
.libbadge.upload::before{background:var(--accent);clip-path:polygon(50% 0,100% 100%,0 100%)}
.libbadge.harvester::before{background:var(--warn);border-radius:50%}
.libbadge.mastered::before{background:var(--ok);clip-path:polygon(14% 50%,38% 76%,88% 22%,100% 36%,38% 100%,0 62%)}
.libbadge.folder::before{background:var(--dim);border-radius:2px 2px 0 0}
.libbadge.filebox::before{background:var(--accent);border-radius:2px}
/* компактный статус-тег «В очереди» рядом с названием */
.libtag{display:inline-flex;align-items:center;gap:4px;flex:none;width:auto;align-self:center;
 margin-left:8px;padding:2px 8px;border-radius:999px;border:1px solid var(--line2);
 background:var(--panel);color:var(--muted);font-size:12px;line-height:1.2;white-space:nowrap}
.libtag::before{content:"✓";font-size:11px;color:var(--muted)}
/* Total Commander-style library table */
.lib-tree{width:100%;border-collapse:collapse;table-layout:fixed;font-size:14px}
.lib-tree th,.lib-tree td{padding:7px 8px;border-bottom:1px solid var(--line);text-align:left;vertical-align:middle;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.lib-tree th{color:var(--muted);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.03em;position:sticky;top:0;background:var(--panel);z-index:1}
.lib-tree td.name{white-space:normal;overflow-wrap:anywhere}
.lib-tree tr{cursor:pointer}
.lib-tree tbody tr:hover{background:var(--line2)}
.lib-tree tr.is-dir td.name{font-weight:650}
.lib-tree tr.is-playing td.name{color:var(--ok);font-weight:650}
.lib-tree tr.is-queued td.name{color:var(--accent)}
.lib-tree tr.selected{outline:1px solid var(--accent);outline-offset:-1px}
.lib-tree .cell-type{color:var(--dim)}
.lib-tree .cell-num{font-variant-numeric:tabular-nums;color:var(--dim)}
.lib-pathbar{display:flex;align-items:center;gap:8px;margin:6px 0 10px;flex-wrap:wrap}
.lib-pathbar .crumb{font-family:ui-monospace,monospace;font-size:13px;color:var(--dim);overflow-wrap:anywhere;min-width:0}
.lib-pathbar .btn{min-height:34px;padding:5px 10px}
.lib-actions{display:flex;gap:8px;flex-wrap:wrap;margin:6px 0 10px}
@media(max-width:767px){.lib-tree th:nth-child(3),.lib-tree td:nth-child(3),.lib-tree th:nth-child(4),.lib-tree td:nth-child(4){display:none}.lib-tree{font-size:13px}}
html{scrollbar-width:thin;scrollbar-color:var(--line2) var(--bg)}
html::-webkit-scrollbar{width:10px}
html::-webkit-scrollbar-track{background:var(--bg)}
html::-webkit-scrollbar-thumb{background:var(--line2);border-radius:8px}
details summary{cursor:pointer;font-size:15px;color:var(--accent);min-height:28px}
.cheat-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px;margin-top:12px}
.cheat-grid h3{font-size:14px;margin:0 0 8px;color:var(--dim);text-transform:uppercase;letter-spacing:.08em}
.cheat-grid code{display:inline-block;font-size:14px;padding:3px 7px;margin:0 4px 6px 0;border:1px solid var(--line);border-radius:6px;background:var(--panel2);color:var(--text)}

/* Десктоп: 12 колонок. «Сейчас в эфире» и «Очередь» стоят рядом — их
   читают вместе; медиатека занимает всю ширину, потому что там длинные
   названия и пути. Управление и памятка — внизу, отдельно от кнопок
   добавления, чтобы DIRECT не стоял рядом с «В очередь». */
@media(min-width:1100px){
 .layout{grid-template-columns:repeat(12,minmax(0,1fr));
  grid-template-areas:
  "status status status status status status status status status status status status"
  "now now now now now queue queue queue queue queue queue queue"
  "add add add add add add add add add add add add"
  "lib lib lib lib lib lib lib lib lib lib lib lib"
  "air air air air air air air cheats cheats cheats cheats cheats"}
 #qlist{max-height:320px;overflow:auto}
 .cheats .cheat-grid{max-height:460px;overflow:auto}
 .debug-log .log-lines{max-height:200px;overflow:auto}
}
@media(min-width:768px) and (max-width:1099px){
 /* Планшет: всё в одну колонку, порядок чтения сохраняется. */
 .layout{grid-template-columns:minmax(0,1fr);
  grid-template-areas:"status" "now" "queue" "add" "lib" "air" "cheats"}
 .add-grid{grid-template-columns:1fr}
 .cheat-grid{grid-template-columns:1fr}
 .lib-grid{grid-template-columns:repeat(auto-fill,minmax(min(300px,100%),1fr));max-height:460px}
}
@media(max-width:767px){
 body{font-size:15px;line-height:1.45}
 .layout{grid-template-columns:minmax(0,1fr);gap:8px;padding:0 8px 12px;
  grid-template-areas:"status" "now" "queue" "add" "lib" "air" "cheats"}
 .topbar{position:sticky;top:0;z-index:20;display:grid;
  grid-template-columns:minmax(0,1fr) auto auto auto;
  grid-template-areas:"brand status menu theme" "menuPanel menuPanel menuPanel menuPanel";
  gap:6px;padding:8px;background:var(--bg)}
 .brand{grid-area:brand;gap:6px;min-width:0}
 .mstatus{grid-area:status;display:flex}
 .ms-chip{width:30px;height:30px}
 .ms-chip svg{width:15px;height:15px}
 .mark{display:none}
 .brand h1{font-size:13px;letter-spacing:.06em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
 .brand .sub,.clock{display:none}
 .top-right{display:contents}
 .mobile-menu{grid-area:menuPanel;display:none;flex-direction:column;gap:8px;padding-top:8px;border-top:1px solid var(--line)}
 .mobile-menu.open{display:flex}
 .status-strip{display:flex;gap:8px;flex-wrap:wrap}
 .status-chip{font-size:13px;min-height:30px;padding:4px 9px;display:inline-flex;align-items:center;gap:6px;border-radius:8px;color:var(--muted)}
 .chip-label,.status-chip b{display:inline}
 .chip-ico{display:block;width:15px;height:15px}
 .status-chip.on,.status-chip.ok{color:var(--ok)}
 .status-chip.off,.status-chip.bad{color:var(--danger)}
 .nav{gap:12px;font-size:12px;margin-left:0;justify-self:start}
 .nav a{min-height:30px}
 .menu-btn{grid-area:menu;display:grid;place-items:center;min-width:44px;height:44px;padding:0;border:1px solid var(--line2);border-radius:9px;background:var(--panel2);color:var(--text);cursor:pointer}
 .menu-btn svg{width:20px;height:20px;fill:none;stroke:currentColor;stroke-width:1.9;stroke-linecap:round}
 .menu-btn:hover{border-color:var(--accent)}
 .theme-btn{grid-area:theme;background:var(--panel2);border:1px solid var(--line2);font-weight:700;letter-spacing:.02em;min-height:44px;padding:8px 10px;font-size:13px}
 .panel{padding:12px;border-radius:9px}
 .panel-head{gap:6px;margin-bottom:8px}
 .panel-head h2,.tag{font-size:11px;letter-spacing:.05em}
 .panel-head .line{min-width:8px}
 .now-grid{grid-template-columns:48px minmax(0,1fr);gap:8px;align-items:start}
 .cover{width:48px;height:48px;border-radius:8px}
 .cover{width:48px;height:48px}
 .cover .vinyl{width:48px;height:48px;border-radius:8px}
 .cover .vinyl svg{width:22px;height:22px}
 .now-state{font-size:10px;margin-bottom:2px;letter-spacing:.06em}
 #track{font-size:20px;line-height:1.2;margin:0 0 2px}
 #artist{font-size:14px;line-height:1.3;margin-bottom:6px}
 /* Эквалайзер на мобильном лишний, а вот метаданные, прогресс и следующий
    трек нужны — они возвращаются ниже явными правилами. */
 .eq{display:none}
 .player-actions{gap:5px;margin-top:7px}
 .btn,.player-actions .btn{min-height:44px;padding:8px 10px;font-size:13px;border-radius:8px}
 .vol{display:none}
 .vol-row{margin-top:8px;padding-top:8px;gap:8px}
 .vol-ico{width:44px;height:44px}
 .vol-track{min-width:0;flex:1 1 100%}
 .vol-num{min-width:40px}
 .request-composer{grid-template-columns:minmax(0,1fr) auto;gap:5px;margin-bottom:7px}
 /* Поле и кнопка в одну строку не должны наезжать друг на друга:
    у input по умолчанию min-width:auto, из-за чего он шире своей колонки. */
 .request-composer input{min-width:0;width:100%}
 input[type=text],select{min-height:34px;padding:5px 7px;font-size:16px}
 .row,.list li{gap:7px;padding:8px;border-radius:7px}
 .row .num,.row .n,.list li .n{min-width:18px;font-size:11px}
 #qlist li .t{display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:2;overflow:hidden;overflow-wrap:anywhere;line-height:1.3}
 .row strong,.row .t,.list li .t{font-size:13px;line-height:1.3}
 .row small,.file-list-note,.group-label{font-size:12px}
 .row-actions{width:auto;margin-left:auto;gap:4px}
 .row-actions .btn{min-height:44px;padding:8px 10px;font-size:13px}
 .list .rowact .btn{min-width:44px;min-height:44px;padding:8px 10px;font-size:15px}
 .queue-summary{display:none}
 .fold-panel>summary{min-height:44px;font-size:16px;color:var(--text)}
 .debug-log summary{min-height:44px;font-size:14px;color:var(--text)}
 .debug-log .log-lines{font-size:11px;padding:8px 10px}
 .control-groups,.cheat-grid{grid-template-columns:1fr;gap:8px}
 /* Две колонки групп только там, где кнопки остаются читаемыми: на 390px
    в двух колонках кнопка сжимается до 71px и подпись разбивается на 6 строк. */
 @media(min-width:520px) and (max-width:767px){.control-groups{grid-template-columns:repeat(2,minmax(0,1fr))}}
 .lib-grid{min-width:0;max-width:100%}
 #libList{max-width:100%;overflow-x:hidden}
 .control-group{padding:10px;border-radius:8px}
 .group-actions{gap:7px}
 .group-actions .btn,.filters .btn{min-height:44px;padding:8px 10px;font-size:13px}
 .file-drop{min-height:42px;padding:7px}
 .file-drop span,.file-drop small{font-size:12px}
 /* --- Новые блоки на мобильном --- */
 .status-panel{padding:10px 12px;gap:8px 10px}
 .status-rail{gap:6px}
 .stat{padding:4px 9px}
 .stat-k{font-size:12px}
 .stat-v{font-size:13px}
 .status-side{font-size:12px;white-space:normal;flex:1 1 100%}
 .add-grid{grid-template-columns:1fr;gap:10px}
 .add-cell{padding:11px}
 .add-cell .hint{font-size:12px}
 .lib-toolbar{gap:8px;margin-bottom:10px}
 .lib-search{flex:1 1 100%;gap:6px}
 .lib-search select{min-width:120px;flex:0 0 auto}
 .lib-upload{gap:9px;padding:10px}
 .lib-upload .file-drop{flex:1 1 100%}
 .lib-upload .group-actions{flex:1 1 100%}
 .lib-status{margin-bottom:6px}
 .lib-status .dim{font-size:13px}
 #libList{max-height:340px}
 #libList li{grid-template-columns:minmax(0,1fr);gap:5px;padding:6px 7px}
 #libList li .rowact{display:flex;align-items:center;justify-content:flex-end;gap:6px;width:100%;max-width:none;padding-left:0}
 #libList li .rowact .btn.libAdd{width:auto;flex:1 1 auto;max-width:180px;min-height:44px;padding:9px 10px;font-size:13px}
 #libList li .rowact .btn.libAdd.state-on{width:auto;flex:0 0 auto;max-width:none;min-height:44px;padding:8px 10px;font-size:13px}
 #libList li .rowact .btn.libAdd.state-on::before{content:none}
 #libList li .t{flex-wrap:wrap;row-gap:4px}
 .libtag{margin-left:0;font-size:11px;padding:2px 7px}
 #libList li .rowact .btn.libDel{width:auto;flex:0 0 auto;min-width:44px;min-height:44px;padding:8px 10px;font-size:13px}
 #qlist li{grid-template-columns:24px minmax(0,1fr);grid-template-areas:"num title" "num badge" "num actions";gap:4px 8px;align-items:start}
 #qlist li .n{grid-area:num;min-width:24px;padding-top:2px}
 #qlist li .t{grid-area:title;display:block;-webkit-line-clamp:none;max-width:100%}
 #qlist li .state-badge{grid-area:badge;justify-self:start}
 #qlist li .rowact{grid-area:actions;display:flex;gap:6px;margin-top:2px;width:100%}
 #qlist li .rowact{gap:7px}
 #qlist li .rowact .btn{width:36px;min-width:36px;max-width:36px;height:36px;min-height:36px;flex:0 0 36px;padding:0;display:grid;place-items:center;font-size:13px;line-height:1}
 .cheat-grid{max-height:320px;overflow:auto}
 .theme-btn{position:static;right:auto;bottom:auto;top:auto;min-width:0;min-height:44px;margin-left:4px;padding:8px 10px;font-size:13px;gap:6px}
 .theme-btn::after{content:none}
 /* Плеер на мобильном: раньше .stream-audio был скрыт, .stream-link тоже,
    и слайдер громкости управлял невидимым элементом. Теперь сам плеер
    занимает строку целиком, ссылка на поток переносится под ним. */
 .stream-audio{display:block;flex:1 1 100%;min-width:0;width:100%;height:44px}
 .stream-link{flex:1 1 100%;justify-content:center;min-height:32px}
 .next-track{display:block}
 .meta-row{display:flex}
 .progress-block{display:block}
}

.theme-btn{position:static;right:auto;bottom:auto;top:auto;z-index:auto;min-width:0;min-height:44px;display:inline-flex;align-items:center;justify-content:center;padding:5px 10px;font-size:12px;background:var(--panel2);color:var(--muted);border:1px solid var(--line2);border-radius:9px;opacity:1}
.theme-btn::after{content:none}
.theme-ico{width:14px;height:14px;flex:none;stroke:currentColor;fill:none;stroke-width:1.8}
.theme-btn{gap:6px}
.stream-audio{flex:1 1 260px;min-width:220px;height:44px}
#now .player-actions .btn{opacity:1}

/* Состояния действий и уведомления */
.msg{display:block;min-height:20px;margin-top:8px;font-size:13px;color:var(--muted);line-height:1.4;overflow-wrap:anywhere}
.msg:empty{margin-top:0;min-height:0}
.msg.ok{color:var(--ok)}.msg.err{color:var(--danger)}.msg.wait{color:var(--accent)}
.v.good{color:var(--ok)}.v.bad{color:var(--danger)}
.eq{display:inline-flex;align-items:flex-end;gap:3px;height:14px}
.eq span{display:block;width:3px;height:3px;background:var(--muted);border-radius:2px}
.eq span:nth-child(2){animation-delay:.12s}.eq span:nth-child(3){animation-delay:.24s}.eq span:nth-child(4){animation-delay:.36s}.eq span:nth-child(5){animation-delay:.48s}
.eq.playing span{background:var(--accent);animation:eq 1s ease-in-out infinite alternate}
.eq.paused span{animation:none;height:3px;background:var(--muted)}
@keyframes eq{from{height:3px}to{height:14px}}
.state-badge{display:inline-flex;align-items:center;gap:6px;flex:none;min-height:26px;padding:4px 10px;border:1px solid var(--line2);border-radius:99px;background:var(--panel2);font-size:12px;line-height:1.2;color:var(--text);white-space:nowrap}
.state-badge::before{content:"";width:6px;height:6px;border-radius:50%;background:var(--muted)}
.state-pending::before{background:var(--warn)}.state-claiming::before,.state-handing::before,.state-handing_unknown::before{background:var(--accent)}
.state-playing::before{background:var(--ok)}.state-error::before{background:var(--danger)}.state-done::before{background:var(--dim)}
.btn.active,.libf.active{border-color:var(--accent);color:var(--accent)}
.btn[data-busy="1"]{position:relative;overflow:hidden;color:var(--dim)}
.btn[data-busy="1"]::after{content:"";position:absolute;inset:auto 0 0 0;height:2px;background:var(--accent);animation:busy-line 1s linear infinite}
.btn:hover:not(:disabled){border-color:var(--line2);background:var(--panel2)}
.btn.primary:hover:not(:disabled){filter:brightness(1.06)}
.btn:active:not(:disabled){transform:translateY(1px)}
.btn:disabled{cursor:not-allowed;opacity:.55}
.btn.state-on:disabled{opacity:1}
.btn.libAdd.state-on,.btn.libAdd.state-on:disabled{background:transparent;border-color:var(--line);color:var(--muted);box-shadow:none;opacity:.65}
.btn.libAdd.state-on::before{content:"✓ ";color:var(--muted)}
@keyframes busy-line{from{transform:translateX(-100%)}to{transform:translateX(100%)}}
.btn:focus-visible,input:focus-visible,select:focus-visible,summary:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.toast-stack{position:fixed;right:18px;bottom:18px;z-index:80;display:flex;flex-direction:column;gap:8px;max-width:min(380px,calc(100vw - 36px));pointer-events:none}
.toast{display:flex;align-items:flex-start;gap:10px;padding:11px 13px;border:1px solid var(--line2);border-radius:9px;background:var(--panel);color:var(--text);font-size:13px;line-height:1.45;box-shadow:var(--shadow);opacity:0;transform:translateY(8px);transition:opacity .18s ease,transform .18s ease;pointer-events:auto;cursor:pointer;overflow-wrap:anywhere}
.toast.show{opacity:1;transform:translateY(0)}
.toast-dot{width:8px;height:8px;flex:none;margin-top:5px;border-radius:50%;background:var(--muted)}
.toast[data-kind="success"]{border-color:var(--ok)}.toast[data-kind="success"] .toast-dot{background:var(--ok)}
.toast[data-kind="error"]{border-color:var(--danger)}.toast[data-kind="error"] .toast-dot{background:var(--danger)}
.toast[data-kind="warn"]{border-color:var(--warn)}.toast[data-kind="warn"] .toast-dot{background:var(--warn)}
.toast[data-kind="info"]{border-color:var(--accent)}.toast[data-kind="info"] .toast-dot{background:var(--accent)}
.group-wide{grid-column:1/-1}
.next-title{display:block;font-size:15px;line-height:1.35;overflow-wrap:anywhere}
@media(max-width:767px){
 .toast-stack{right:8px;bottom:8px;max-width:calc(100vw - 16px)}
 .toast{padding:9px 10px;font-size:12px}
 .state-badge{min-height:26px;font-size:12px;padding:4px 10px}
}

@keyframes fresh-row{0%{background:rgba(106,169,255,.22);border-color:var(--accent);opacity:0}100%{background:var(--panel2);border-color:var(--line);opacity:1}}
.list li.fresh{animation:fresh-row .9s ease-out}
@keyframes soft-in{from{opacity:.35;transform:translateY(3px)}to{opacity:1;transform:none}}
.track-swap #track,.track-swap #artist,.track-swap #srcChip{animation:soft-in .32s ease-out}
@media(prefers-reduced-motion:reduce){
 *,*::before,*::after{animation-duration:.01ms!important;animation-iteration-count:1!important;transition-duration:.01ms!important;scroll-behavior:auto!important}
}
</style></head><body>__UI_THEME__

<header class="topbar">
 <div class="brand">
  <div class="mark" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke-width="2"><path d="M4 14v-2a8 8 0 0 1 16 0v2"/><rect x="2" y="14" width="4" height="6" rx="1.5"/><rect x="18" y="14" width="4" height="6" rx="1.5"/></svg></div>
  <div><h1>Radio / DJ</h1><div class="sub">talk.grodno.by · рабочая консоль эфира</div></div>
 </div>
 <div class="top-right">
  <div class="mstatus" id="mstatus" aria-label="Состояние">
   <span class="ms-chip" id="msConn" title="Соединение" aria-label="Соединение: —"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 20v-7M8 16a6 6 0 0 1 8 0M5 13a10 10 0 0 1 14 0"/></svg></span>
   <span class="ms-chip" id="msLive" title="Эфир" aria-label="Эфир: —"><svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="9" width="18" height="11" rx="2"/><path d="M7 9l10-5"/><circle cx="8" cy="15" r="2"/></svg></span>
   <span class="ms-chip" id="msQueue" title="Заявки" aria-label="Заявок: —"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 6h16M4 12h16M4 18h10"/></svg></span>
  </div>
  <div class="mobile-menu" id="mobileMenu">
   <span class="clock" id="clock">--:--:--</span>
   <nav class="nav"><a href="/listen">слушателям</a><a href="/">главная</a></nav>
  </div>
  <button class="menu-btn" id="menuBtn" onclick="toggleMobileMenu()" aria-expanded="false" aria-controls="mobileMenu" aria-label="Меню"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M4 12h16M4 17h16"/></svg></button>
  <button class="theme-btn" onclick="toggleTheme()" aria-label="Сменить тему" title="Сменить тему"><svg class="theme-ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M21 14.5A8.5 8.5 0 1 1 9.5 3 7 7 0 0 0 21 14.5z"/></svg>Тема</button>
 </div>
</header>

<main class="layout">
<section class="panel status-panel" aria-label="Состояние эфира">
 <div class="status-rail">
  <span class="stat"><span class="stat-k">соединение</span><span class="stat-v"><span id="stConn">—</span></span></span>
  <span class="stat"><span class="stat-k">поток</span><span class="stat-v"><span id="stAir">—</span></span></span>
  <span class="stat"><span class="stat-k">слушателей</span><span class="stat-v"><span id="stListeners">—</span></span></span>
  <span class="stat"><span class="stat-k">очередь</span><span class="stat-v"><span id="stQueue">—</span></span></span>
  <span class="stat"><span class="stat-k">заявки</span><span class="stat-v"><span id="stRequests">—</span></span></span>
  <span class="stat"><span class="stat-k">управление</span><span class="stat-v"><span id="stControl">—</span></span></span>
 </div>
 <div class="status-side"><span id="updated">обновление: —</span></div>
</section>
<section class="panel" id="nowPanel" aria-labelledby="nowHead">
  <div class="panel-head"><h2 id="nowHead">Сейчас в эфире</h2><div class="line"></div></div>
  <div class="now-grid">
   <div class="cover" aria-hidden="true"><div class="vinyl" id="vinyl"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg></div></div>
   <div>
    <div class="now-state" id="live" role="status" aria-live="polite"><span class="state-ico" aria-hidden="true"><svg class="ico-play" viewBox="0 0 24 24"><path d="M8 5v14l11-7z"/></svg><svg class="ico-stop" viewBox="0 0 24 24"><rect x="6" y="6" width="12" height="12" rx="2"/></svg></span><span id="liveText">—</span></div>
    <h1 id="track" role="status" aria-live="polite">загрузка…</h1>
    <div class="artist" id="artist">исполнитель не сообщается</div>
    <div class="meta-row">
     <span class="meta" id="srcChip">источник: —</span>
     <span class="meta" id="listenChip">слушателей: —</span>
     <span class="eq" id="eq" aria-hidden="true"><span></span><span></span><span></span><span></span><span></span></span>
    </div>
   </div>
  </div>
  <div class="progress-block">
   <div class="progress-meta"><span>Поток</span><span id="timeLeft">время неизвестно</span></div>
   <div class="progress-line" id="progressLine" aria-hidden="true"><span id="progressBar"></span></div>
  </div>
  <div class="next-track" id="nextTrack" role="status" aria-live="polite" hidden></div>
  <div class="stopped-box" id="stoppedBox" hidden>
   <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>
   <span>Эфир остановлен</span>
  </div>
  <div class="stopped-line" id="stoppedLine" hidden></div>
  <div class="vol-row" id="volRow">
   <button class="vol-ico" id="volMute" type="button" onclick="toggleMute()" title="Выключить звук" aria-label="Выключить звук" aria-pressed="false">
    <svg id="volIcoOn" viewBox="0 0 24 24" aria-hidden="true"><path d="M11 5 6 9H3v6h3l5 4z"/><path d="M16 9a4 4 0 0 1 0 6"/><path d="M19 6a8 8 0 0 1 0 12"/></svg>
    <svg id="volIcoOff" viewBox="0 0 24 24" aria-hidden="true" hidden><path d="M11 5 6 9H3v6h3l5 4z"/><path d="M16 9l5 6M21 9l-5 6"/></svg>
   </button>
   <div class="vol-track">
    <input id="volRange" type="range" min="0" max="100" step="1" value="80" oninput="setVolume(this.value)" aria-label="Громкость">
    <span class="vol-num" id="volNum">80%</span>
   </div>
  </div>
  <div class="player-actions">
   <audio id="audio" class="stream-audio" controls preload="none" src="/radio" aria-label="Поток радио"></audio>
   <a class="stream-link" href="/radio" target="_blank" rel="noopener">открыть поток ↗</a>
    <span class="stream-stopped" id="streamStopped" hidden>поток остановлен</span>
  </div>
 </section>
<section class="panel" id="queuePanel" aria-labelledby="queueHead">
  <div class="panel-head"><h2 id="queueHead">Очередь</h2><div class="line"></div><span class="tag" id="qstate">—</span></div>
  <div class="queue-summary"><b id="qnum">—</b><span id="qnumLabel">заявок в работе</span></div>
  <div class="empty-state qempty" id="qempty">
   <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 6h16M4 12h16M4 18h10"/><circle cx="18" cy="18" r="3"/></svg>
   <div><b>Очередь пуста</b><span>Добавь трек в блоке «Добавить в эфир» или отправь заявку в чат.</span></div>
  </div>
  <ol class="list" id="qlist" hidden></ol>
  <details class="qdone" id="doneBox" hidden open>
   <summary id="doneSummary">Выполнено: 0</summary>
   <ul class="qlist" id="doneList"></ul>
  </details>
  <details class="airq" id="airQueueBox">
   <summary>Подготовлено к эфиру <span class="airq-n" id="airQueueLen"></span></summary>
   <ul class="airq-list" id="airQueue"></ul>
   <p class="small muted" id="airQueueNote">Это подготовленные треки, фактический порядок воспроизведения может отличаться</p>
  </details>
  <p class="small muted" id="qnote">Активные заявки и последние выполненные треки.</p>
 </section>
<section class="panel" id="requestsPanel" aria-labelledby="reqHead">
  <div class="panel-head"><h2 id="reqHead">Добавить в эфир</h2><div class="line"></div><span class="tag">2 способа</span></div>
  <div class="add-grid">
   <div class="add-cell">
    <div class="group-label">По названию или ссылке <span class="hint">YouTube — бот сам найдёт и скачает</span></div>
    <div class="request-composer">
     <input id="q" type="text" maxlength="120" autocomplete="off" placeholder="Название композиции или YouTube-ссылка" aria-label="Название композиции или ссылка YouTube">
     <button class="btn primary" id="sendBtn" onclick="send()">В очередь</button>
    </div>
    <div class="msg" id="msg" role="status" aria-live="polite"></div>
   </div>
   <div class="add-cell">
    <div class="group-label">Точный путь или URI <span class="hint">файл уже на сервере</span></div>
    <div class="request-composer">
     <input id="mqUri" type="text" aria-label="Готовый URI или путь к файлу" placeholder="URI или путь к файлу">
     <button class="btn" onclick="mqAdd()">В очередь</button>
    </div>
    <div class="msg" id="mqMsg" role="status" aria-live="polite"></div>
   </div>
  </div>
 </section>
<section class="panel" id="libraryPanel" aria-labelledby="libHead">
  <div class="panel-head"><h2 id="libHead">Медиатека</h2><div class="line"></div><span class="tag" id="libCount">—</span></div>
  <div class="lib-toolbar">
   <div class="lib-search">
    <input id="libQ" type="text" maxlength="120" autocomplete="off" placeholder="Поиск по названию или пути" aria-label="Поиск по медиатеке">
    <select id="libSort" aria-label="Сортировка медиатеки"><option value="title">По названию</option><option value="source">По источнику</option><option value="path">По пути</option></select>
   </div>
   <div class="filters" id="libFilters">
    <button class="btn libf" data-src="all">Все</button>
    <button class="btn libf" data-src="youtube">Скачанные</button>
    <button class="btn libf" data-src="upload">Загруженные</button>
    <button class="btn libf" data-src="harvester">Харвестер</button>
    <button class="btn libf" data-src="mastered">Мастеринг</button>
    <button class="btn libf" data-src="folder">Папка</button>
    <button class="btn libf" data-src="filebox">Файлбокс</button>
   </div>
  </div>
  <div class="lib-upload">
   <label class="file-drop" for="upFile" id="upFileLabel"><input id="upFile" type="file" accept=".mp3,.wav,.ogg,.flac" hidden><span id="upFileText">Выбрать файл</span><small>MP3, WAV, OGG, FLAC · до 100 МБ</small></label>
   <label class="check"><input id="upEnqueue" type="checkbox" checked> Сразу в очередь</label>
   <div class="group-actions">
    <button class="btn" id="upBtn" onclick="uploadTrack()">Загрузить файл</button>
    <button class="btn" id="upCancelBtn" onclick="cancelUpload()">Очистить выбор</button>
   </div>
   <span class="msg" id="upMsg" role="status" aria-live="polite" hidden></span>
  </div>
  <div class="lib-pathbar"><button class="btn ghost" id="libUp" type="button" onclick="libGoUp()">↑ Выше</button><span class="crumb" id="libPath">/srv/radio/music</span></div>
  <div class="lib-actions"><button class="btn" id="libRandom" type="button" onclick="libRandom()">Случайное воспроизведение</button><button class="btn ghost" id="libRefresh" type="button" onclick="libReload()">Обновить</button></div>
  <table class="lib-tree" id="libTree"><thead><tr><th style="width:44%">Название</th><th style="width:12%">Тип</th><th style="width:14%">Длительность</th><th style="width:14%">Размер</th><th style="width:16%">Очередь</th></tr></thead><tbody id="libTreeBody"></tbody></table>
  <div class="lib-status"><span class="dim small" id="libFound">—</span><button class="btn ghost" id="libMore" type="button" onclick="libMore()" hidden>Показать ещё</button></div>
  <ul class="list lib-grid" id="libList" hidden></ul>
  <div class="file-list-note" id="libEmpty">введите запрос или листайте первые совпадения</div>
 </section>
<section class="panel" id="airPanel" aria-labelledby="ctlHead">
  <div class="panel-head"><h2 id="ctlHead">Управление эфиром</h2><div class="line"></div><span class="tag">DIRECT</span></div>
  <div class="fold-panel" id="airFold">
  <div class="control-groups">
   <div class="control-group"><div class="group-label">Трансляция</div><div class="group-actions">
    <button class="btn" id="airOffBtn" onclick="airControl('off')">Выкл эфир</button>
    <button class="btn" id="airOnBtn" onclick="airControl('on')">Вкл эфир</button>
   </div><span class="msg" id="airMsg" role="status" aria-live="polite"></span></div>
   <div class="control-group"><div class="group-label">Очередь</div><div class="group-actions">
    <button class="btn" id="ctlOnBtn" onclick="djControl('on')">Вкл очередь</button>
    <button class="btn" id="ctlOffBtn" onclick="djControl('off')">Выкл очередь</button>
    <button class="btn" id="ctlRecoverBtn" onclick="djControl('recover')" title="Сбросить заявки, которых уже нет в эфире">Сбросить зависшие</button>
    <button class="btn ghost" id="ctlClearDoneBtn" onclick="djControl('clear_done')" title="Удалить выполненные заявки из списка">Очистить выполненные</button>
   </div><span class="msg" id="ctlMsg2" role="status" aria-live="polite"></span></div>
   <div class="control-group"><div class="group-label">Заявки из чата</div><div class="group-actions">
    <button class="btn" id="reqOnBtn" onclick="requestsControl('on')">Вкл заявки</button>
    <button class="btn" id="reqOffBtn" onclick="requestsControl('off')">Выкл заявки</button>
   </div><span class="msg" id="reqMsg" role="status" aria-live="polite"></span></div>
   <div class="control-group"><div class="group-label">Переход</div><div class="group-actions transition-actions">
    <button class="btn" id="ctlPrevBtn" onclick="djControl('prev')">Предыдущий</button>
    <button class="btn" id="ctlNextBtn" onclick="djControl('next')">Следующий</button>
   </div></div>
   <div class="control-group group-wide"><div class="group-label">Сообщения</div>
    <span class="msg" id="ctrlMsg" role="status" aria-live="polite"></span>
   </div>
  </div>
  <div class="qnote" style="margin-top:8px">Доверенные DJ (только музыка):</div>
  <div id="trustedList" class="rowact" style="flex-wrap:wrap;gap:6px">—</div>
  <div class="debug-log" id="diagBox"><button class="btn" type="button" id="diagLoadBtn" onclick="loadDiagnostics()">Показать диагностику</button><div class="log-lines" id="logLines">диагностика не загружена</div>
   <div class="log-lines"><span id="ctrlState">управление: —</span> · <span id="botState">Авоська: —</span></div>
  </div>
 </section>
<section class="panel" id="cheatsPanel" aria-labelledby="cheatHead">
  <div class="panel-head"><h2 id="cheatHead">Памятка команд</h2><div class="line"></div><span class="tag">3 уровня</span></div>
  <div class="cheats">
   <div class="cheat-grid">
    <div><h3>Публичные</h3><div class="small muted">Заявки «поставь …» доступны всем в чате, пока приём включён.</div><code>что играет</code><code>что сейчас играет</code><code>что за трек</code><code>какой трек</code><code>радио</code><code>эфир</code><code>очередь</code><code>очередь радио</code><code>что в очереди</code><code>что дальше</code><div class="small muted">Можно с префиксом «авоська,» — например: <code>авоська, что играет</code>.</div></div>
    <div><h3>Модераторы радио</h3><code>поставь название или ссылку</code><code>включи ...</code><code>запусти ...</code><code>сыграй ...</code><div class="small muted">Ссылка YouTube или название трека. Работает и в привате.</div></div>
    <div><h3>Только оператору</h3><code>статус</code><code>жива?</code><code>стоп</code><code>замолчи</code><code>молчи 30 минут</code><code>молчи час</code><code>поехали</code><code>оживай</code><code>работай</code><code>отвечай</code><code>сводку</code><code>статистику</code><code>аналитику</code><div class="small muted">Свободные вопросы по аналитике тоже идут только от оператора: <code>сколько сегодня сообщений</code>, <code>топ активности</code>.</div></div>
   </div>
  </div>
 </section>
</main>

<div class="toast-stack" id="toastStack" aria-live="polite" aria-atomic="true"></div>

<script>
(function(){
 "use strict";
 var $=function(id){return document.getElementById(id)};
 var busy=false, waitingSince=0, pendingQ="", pendingId="", djDeadline=0;
 var activeUris=Object.create(null), busyUris=Object.create(null), actionLocks=Object.create(null);
 var freshUris=Object.create(null), lastTrackKey="";

 function esc(s){return String(s==null?"":s).replace(/[&<>"']/g,function(c){
  return {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]})}

 function request(url,opt,timeoutMs){
  var o=Object.assign({headers:{"X-Requested-With":"fetch","Content-Type":"application/json"}},opt||{});
  var ctrl=new (window.AbortController||function(){return {signal:null,abort:function(){}}})();
  o.signal=ctrl.signal;
  var timer=setTimeout(function(){try{ctrl.abort()}catch(e){}},timeoutMs||15000);
  return fetch(url,o)
   .then(function(r){
    if(!r.ok)return r.json().catch(function(){return {}}).then(function(d){
     var e=new Error((d&&d.err)||("HTTP "+r.status)); e.detail=d; throw e;
    });
    return r.json().catch(function(){return {}});
   })
   .then(function(d){if(d&&d.ok===false){var e=new Error(d.err||"операция не выполнена");e.detail=d;throw e}return d})
   .catch(function(e){
    if(e&&e.name==="AbortError"){var t=new Error("таймаут запроса");t.name="TimeoutError";throw t}
    throw e;
   })
   .finally(function(){clearTimeout(timer)});
 }
 var lastQueue=null;
 function api(p,opt){return request(p,opt,20000)}
 function errText(e){return e&&e.message?e.message:"ошибка"}

 function notify(text,kind,ttl){
  var stack=$("toastStack"); if(!stack)return;
  kind=kind||"info";
  var t=document.createElement("div");
  t.className="toast"; t.setAttribute("data-kind",kind); t.setAttribute("role","status");
  t.innerHTML='<span class="toast-dot"></span><span class="toast-text">'+esc(text)+'</span>';
  stack.appendChild(t);
  requestAnimationFrame(function(){t.classList.add("show")});
  setTimeout(function(){t.classList.remove("show");setTimeout(function(){if(t.parentNode)t.parentNode.removeChild(t)},220)},ttl||4200);
  t.addEventListener("click",function(){if(t.parentNode)t.parentNode.removeChild(t)});
 }

 function setBusy(btn,label){
  if(!btn)return function(){};
  var original=btn.getAttribute("data-label")||btn.textContent;
  btn.setAttribute("data-label",original);
  btn.setAttribute("data-busy","1");
  btn.setAttribute("aria-busy","true");
  btn.disabled=true;
  btn.textContent=label||"Работаю…";
  return function restore(){releaseBusy(btn)};
 }
 function releaseBusy(btn){
  if(!btn)return;
  var original=btn.getAttribute("data-label");
  if(original!==null)btn.textContent=original;
  btn.removeAttribute("data-label");btn.removeAttribute("data-busy");btn.removeAttribute("aria-busy");
  btn.disabled=false;
 }
 function markQueued(uri,btn,title){
  if(!uri)return;
  freshUris[uri]=Date.now()+4000;
  activeUris[uri]=true;
  if(btn){btn.classList.add("state-on");btn.setAttribute("data-added","1");btn.disabled=true;btn.textContent="В очереди";btn.title=title||"В очереди"}
  var tag=btn&&btn.parentNode?btn.parentNode.querySelector(".libtag"):null;
  if(!tag&&btn&&btn.parentNode){
   tag=document.createElement("span");tag.className="libtag";tag.textContent="В очереди";
   var host=btn.closest("li");var t=host?host.querySelector(".t"):null;
   if(t)t.appendChild(tag);
  }
  syncLibraryButtons();
 }
 function syncLibraryButtons(){
  var list=$("libList"); if(!list)return;
  Array.prototype.forEach.call(list.querySelectorAll(".libAdd"),function(b){
   var uri="";try{uri=decodeURIComponent(b.getAttribute("data-u")||"")}catch(e){}
   if(busyUris[uri])return;
   if(activeUris[uri]){
    b.classList.add("state-on");b.setAttribute("data-added","1");b.disabled=true;b.textContent="В очереди";
    var li=b.closest("li"),host=li?li.querySelector(".t"):null;
    if(host&&!host.querySelector(".libtag")){
     var tag=document.createElement("span");tag.className="libtag";tag.textContent="В очереди";host.appendChild(tag);
    }
   } else {
    b.classList.remove("state-on");b.removeAttribute("data-added");b.disabled=false;b.textContent="+ В очередь";
    var li2=b.closest("li"),h2=li2?li2.querySelector(".t"):null;
    var old=h2?h2.querySelector(".libtag"):null;if(old&&old.parentNode)old.parentNode.removeChild(old);
   }
  });
 }
 function getQueue(){return api("/api/dj/queue")}
 function queueItemFor(uri,q){
  var items=(q&&q.managed)||[];
  for(var i=0;i<items.length;i++){
   var s=String(items[i].state||"");
   if(String(items[i].uri||"")===uri && s!=="done" && s!=="error") return items[i];
  }
  return null;
 }
 function addToQueue(uri,btn,title){
  uri=String(uri||"").trim();
  if(!uri){notify("Введите URI или путь к файлу","error");return}
  if(busyUris[uri]){notify("Добавление уже выполняется","info");return}
  busyUris[uri]=true;
  var restore=setBusy(btn,"Добавляем…");
  var note=$("libFound");
  if(note){note.textContent="добавляем: "+(title||uri.slice(-40));note.className="small dim"}
  request("/api/dj/queue/add",{method:"POST",body:JSON.stringify({uri:uri})},15000)
   .then(function(r){
    if(!r||!r.ok)throw new Error((r&&r.err)||"не удалось добавить");
    restore();markQueued(uri,btn,title);
    notify("Добавлено в очередь"+(title?": "+title:""),"success");
    if(note){note.textContent="✓ добавлено: "+(title||uri.slice(-40));note.className="small"}
    return refresh();
   })
   .catch(function(e){
    if(e&&e.name==="TimeoutError"){
     if(btn)btn.textContent="Проверяю…";
     return new Promise(function(res){setTimeout(res,3000)})
      .then(function(){return getQueue()})
      .then(function(q){
       var item=queueItemFor(uri,q);
       restore();
       if(item){markQueued(uri,btn,title);notify("Добавлено в очередь — подтверждено проверкой","success")}
       else {notify("Время ожидания истекло. Добавление не подтверждено — проверьте очередь","warn")}
       if(note){note.textContent=item?"✓ добавлено (подтверждено)":"! результат не подтверждён";note.className="small "+(item?"":"muted")}
       return refresh();
      }).catch(function(){restore();notify("Время ожидания истекло, очередь недоступна для проверки","warn")});
    }
    restore();
    notify("Не удалось добавить: "+errText(e),"error");
    if(note){note.textContent="✗ "+errText(e);note.className="small"}
   })
   .finally(function(){delete busyUris[uri]});
 }
 function mqAdd(){
  var u=$("mqUri").value.trim();
  if(!u){notify("Введите URI или путь к файлу","error");return}
  addToQueue(u,$("mqUri").parentNode.querySelector('button[onclick="mqAdd()"]'),u);
 }
 function mqPost(p,body,okText){
  var key=p+":"+JSON.stringify(body);
  if(actionLocks[key]){notify("Действие уже выполняется","info");return Promise.resolve()}
  actionLocks[key]=true;
  var msg=$("mqMsg"), before=msg?msg.textContent:"";
  if(msg){msg.textContent="выполняю…";msg.className="msg wait"}
  return request(p,{method:"POST",body:JSON.stringify(body)},15000)
   .then(function(r){if(r&&r.ok===false)throw new Error(r.err||"операция не выполнена");
    if(msg){msg.textContent="✓ "+(r.msg||okText||"готово");msg.className="msg ok"}
    notify(r.msg||okText||"Готово","success");return refresh()})
   .catch(function(e){if(msg){msg.textContent="✗ "+errText(e);msg.className="msg err"}notify(errText(e),"error")})
   .finally(function(){delete actionLocks[key]});
 }
 function mqRemove(id,btn){
  if(!window.confirm("Удалить заявку из очереди?"))return;
  var restore=setBusy(btn,"Удаляю…");
  request("/api/dj/queue/remove",{method:"POST",body:JSON.stringify({id:id})},15000)
   .then(function(r){restore();notify(r.msg||"Заявка удалена","success");return refresh()})
   .catch(function(e){restore();notify("Не удалось удалить: "+errText(e),"error")});
 }
 function mqMove(id,dir,btn){
  var restore=setBusy(btn,"Переставляю…");
  request("/api/dj/queue/move",{method:"POST",body:JSON.stringify({id:id,direction:dir})},15000)
   .then(function(r){restore();notify(r.msg||"Порядок обновлён","success");return refresh()})
   .catch(function(e){restore();notify("Не удалось переместить: "+errText(e),"error")});
 }

 /* Громкость: только audio.volume, логика регулировки не меняется */
 var lastVol=80;
 function applyVolume(v){
  var n=Math.max(0,Math.min(100,Number(v)||0));
  var a=$("audio"); if(a){try{a.volume=n/100}catch(e){}}
  var r=$("volRange"); if(r&&String(r.value)!==String(n))r.value=String(n);
  var num=$("volNum"); if(num)num.textContent=n+"%";
  var btn=$("volMute"),on=$("volIcoOn"),off=$("volIcoOff");
  var muted=n===0;
  if(btn){btn.classList.toggle("muted",muted);btn.setAttribute("aria-pressed",muted?"true":"false");
   btn.title=muted?"Включить звук":"Выключить звук";
   btn.setAttribute("aria-label",muted?"Включить звук":"Выключить звук")}
  if(on)on.hidden=muted; if(off)off.hidden=!muted;
  return n;
 }
 function setVolume(v){lastVol=Number(v)||0;applyVolume(lastVol)}
 function toggleMute(){
  var n=Number($("volRange")?$("volRange").value:lastVol)||0;
  if(n>0){lastVol=n;applyVolume(0)} else {applyVolume(lastVol||80)}
 }
 window.setVolume=setVolume;window.toggleMute=toggleMute;
 applyVolume(80);
 function fmtSec(sec){
  if(!isFinite(sec)||sec<0) return "--:--";
  var v=Math.floor(sec);
  return String(Math.floor(v/60)).padStart(2,"0")+":"+String(v%60).padStart(2,"0");
 }
 function tickSrc(){
  if(!djDeadline)return;
  var left=(djDeadline-Date.now())/1000;
  if(left<=0){djDeadline=0;$("timeLeft").textContent="прогресс недоступен";return}
  $("timeLeft").textContent="осталось "+fmtSec(left);
 }
 function paintProgress(p,has){
  var pl=$("progressLine"),tl=$("timeLeft"),bar=$("progressBar");
  if(!pl||!tl)return;
  if(has&&p&&p.available){
   var pct=Number(p.percent);
   if(!isFinite(pct)){
    var dur=Number(p.duration_sec),el=Number(p.elapsed_sec);
    pct=(isFinite(dur)&&isFinite(dur)&&dur>0&&isFinite(el))?Math.max(0,Math.min(100,el/dur*100)):0;
   }
   var remain=Number(p.remaining_sec);
   if(!isFinite(remain)){
    var d=Number(p.duration_sec),e=Number(p.elapsed_sec);
    remain=(isFinite(d)&&isFinite(e))?Math.max(0,d-e):null;
   }
   pl.setAttribute("data-state","known");
   if(bar)bar.style.width=(Math.max(0,Math.min(100,pct||0)))+"%";
   tl.textContent=remain!==null?"осталось "+fmtSec(remain):"прогресс недоступен";
   return;
  }
  pl.setAttribute("data-state",has?"unknown":"off");
  if(bar)bar.style.width="0%";
  tl.textContent=has?"прогресс недоступен":"эфир остановлен";
 }
 function setPlaybackState(active){
  var v=$("vinyl"),e=$("eq"),l=$("live"),lt=$("liveText");
  if(v)v.className="vinyl"+(active?" spin":"");
  if(e)e.className="eq"+(active?" playing":" paused");
  if(l)l.className="now-state live"+(active?"":" off");
  if(lt)lt.textContent=active?"В ЭФИРЕ":"ЭФИР ОСТАНОВЛЕН";
  var a=$("audio");
  if(a){try{a.controls=!!active}catch(e){}a.setAttribute("aria-label",active?"Поток радио — воспроизведение":"Поток радио — остановлен");if(!active){try{a.pause()}catch(e){}}}
  var ss=$("streamStopped");if(ss)ss.hidden=!!active;
  /* пустое состояние: вместо пустых полос — «Эфир остановлен» и одна нейтральная полоса */
  var panel=$("nowPanel");
  if(panel)panel.classList.toggle("now-panel-off",!active);
  var sb=$("stoppedBox"),sl=$("stoppedLine");
  if(sb)sb.hidden=!!active;
  if(sl)sl.hidden=!!active;
  var vr=$("volRow");if(vr)vr.hidden=!active;
 }
 var STATE_LABELS={pending:"ожидает",claiming:"обрабатывается",handing:"передаётся",
                   handing_unknown:"проверяется",playing:"воспроизводится",
                   done:"завершено",error:"ошибка"};
 function renderQueue(q){
  lastQueue=q;
  if($("libTreeBody")&&libPath)libLoadTree(libPath);
  var all=q.managed||[];
  var mg=all.filter(function(it){return ["pending","claiming","handing","handing_unknown","playing","error"].indexOf(it.state)>=0});
  var done=all.filter(function(it){return it.state==="done"});
  var n=mg.length;
  // «В работе» — только реально обрабатываемые заявки. Ожидающие считаем
  // отдельно: раньше pending попадал в этот счётчик и пульт писал
  // «2 заявки в работе» при пустом эфире.
  var work=mg.filter(function(it){return it.state!=="pending"}).length;
  var wait=mg.length-work;
  activeUris=Object.create(null);
  mg.forEach(function(it){if(it.uri)activeUris[it.uri]=true});
  $("qnum").textContent=String(work);
  if($("qnumTop"))$("qnumTop").textContent=String(work);
  var mod10=work%10,mod100=work%100;
  var word=(mod10===1&&mod100!==11)?"заявка":(mod10>=2&&mod10<=4&&(mod100<12||mod100>14))?"заявки":"заявок";
  $("qnumLabel").textContent=word+" в работе"+(wait>0?" · "+wait+" ожидают":"");
  $("qstate").textContent="обновлено "+new Date().toLocaleTimeString("ru-RU");
  if(mg.length){
   $("qlist").innerHTML=mg.map(function(it,i){
    var id=String(it.id||""), ctl="";
    if(it.state==="pending"){
     ctl='<span class="rowact"><button class="btn ghost" title="Выше" onclick="mqMove(\''+id+'\',\'up\',this)">↑</button>'+
         '<button class="btn ghost" title="Ниже" onclick="mqMove(\''+id+'\',\'down\',this)">↓</button>'+
         '<button class="btn ghost" title="Удалить" onclick="mqRemove(\''+id+'\',this)">✕</button></span>';
    }
    var label=STATE_LABELS[it.state]||it.state||"неизвестно";
    var full=String(it.title||it.uri||"");
    var fresh=(freshUris[it.uri]||0)>Date.now()?" fresh":"";
    return '<li class="'+fresh.trim()+'" title="'+esc(full).replace(/"/g,"&quot;")+'"><span class="n">'+(i+1)+'</span>'+
      '<span class="t">'+esc(full)+(it.rid?' <small>в очереди эфира #'+esc(it.rid)+'</small>':"")+'</span>'+
      '<span class="state-badge state-'+esc(it.state)+'">'+esc(label)+'</span>'+ctl+'</li>';
   }).join("");
   $("qlist").hidden=false;
  } else {$("qlist").innerHTML="";$("qlist").hidden=true}
  if(done.length){
   $("doneBox").hidden=false;
   $("doneSummary").textContent="Завершено: "+done.length;
   // Показываем последние 20: полный список выполненных раздувает DOM и
   // заставляет панель очереди тянуться на сотни строк.
   var tail=done.slice(-20).reverse();
   $("doneList").innerHTML=tail.map(function(it){return '<li><span class="state-badge state-done">завершено</span><span class="t">'+esc(it.title||it.uri)+'</span></li>'}).join("");
  } else {$("doneBox").hidden=true;$("doneList").innerHTML=""}
  $("qempty").hidden=n>0;
  /* Подготовленные запросы Liquidsoap. Это не гарантированный порядок эфира. */
  var up=(q.upcoming||[]).filter(function(t){return !!t});
  var aq=$("airQueue"), aql=$("airQueueLen");
  if(aql)aql.textContent=up.length?String(up.length):"пусто";
  if(aq)aq.innerHTML=up.length?up.map(function(t){return '<li>'+esc(t)+'</li>'}).join(""):'<li>подготовленных треков нет</li>';
  var next=mg.filter(function(it){return it.state==="pending"})[0];
  var nextTitle=next?(next.title||next.uri):"";
  var nt=$("nextTrack");
  if(nt){nt.hidden=!nextTitle;if(nextTitle)nt.innerHTML='<span class="next-label">Следующая заявка</span><span class="next-title">'+esc(nextTitle)+'</span>'}
  paintProgress(q.progress,!!q.current);
  var rem=q.remaining_sec;
  if(rem!==null&&typeof rem==="number"&&isFinite(rem)){djDeadline=Date.now()+rem*1000;tickSrc()}
  else djDeadline=0;
  $("stQueue").textContent="активных: "+n;
  $("stListeners").textContent=String(q.listeners||0);
  $("updated").textContent="обновление: "+new Date().toLocaleTimeString("ru-RU");
  syncLibraryButtons();
  setPlaybackState(!!q.current&&!q.error);
 }

 function paint(st){
  var t=String(st.title||"").trim(), has=!!t;
  var track=String(st.track||t).trim(), artist=String(st.artist||"").trim(), source=String(st.source||"").trim();
  $("track").textContent=has?track:"нет данных о треке";
  $("track").className=has?"":"empty";
  $("artist").textContent=artist?"исполнитель: "+artist:"исполнитель не сообщается";
  $("srcChip").textContent=source?"источник: "+source:"источник не сообщается";
  var key=track+"|"+artist;
  if(lastTrackKey&&key!==lastTrackKey){
   var now=$("nowPanel");
   if(now){now.classList.remove("track-swap");void now.offsetWidth;now.classList.add("track-swap");setTimeout(function(){now.classList.remove("track-swap")},450)}
   var pl0=$("progressLine"),bar0=$("progressBar");
   if(pl0)pl0.setAttribute("data-state","off");
   if(bar0)bar0.style.width="0%";
  }
  lastTrackKey=key;
  setPlaybackState(has);
  var ls=Number(st.listeners||0);
  $("listenChip").innerHTML="слушателей: <b>"+ls+"</b>";
  setToggleState($("airOnBtn"),$("airOffBtn"),has);
  var pl=$("progressLine"),tl=$("timeLeft");
  if(pl){pl.classList.remove("live");pl.setAttribute("data-state",has?"unknown":"off")}
  if(tl)tl.textContent=has?"прогресс недоступен":"эфир остановлен";
  $("stConn").textContent="OK";$("stConn").className="v good";
  if($("stConnTop")){$("stConnTop").textContent="OK";$("stConnTop").parentNode.className="status-chip ok"}
  if($("liveTextTop")){$("liveTextTop").textContent=has?"В ЭФИРЕ":"СТОП";$("liveTextTop").parentNode.className="status-chip "+(has?"on":"off")}
  $("stAir").textContent=has?"есть трек":"нет трека";$("stAir").className="v "+(has?"good":"");
  $("stListeners").textContent=String(ls);
  var lr=st.lastResult,lat=Number(st.lastResultAt||0);
  if(lr&&typeof lr==="object"&&waitingSince>0&&lat*1000>=waitingSince-2000){
   var m=$("msg");
   if(lr.ok===false){m.textContent="✗ «"+(pendingQ||lr.phrase||"заявка")+"»: "+(lr.err||"не выполнена");m.className="msg err";notify("Заявка не выполнена: "+(lr.err||"неизвестная причина"),"error")}
   else if(lr.ok===true){m.textContent="✓ «"+(pendingQ||lr.phrase||"заявка")+"» добавлено в очередь";m.className="msg ok";notify("Добавлено в очередь","success")}
   else {m.textContent="✓ «"+(pendingQ||lr.phrase||"заявка")+"» принято";m.className="msg ok"}
   waitingSince=0;
  }
  $("updated").textContent="обновление: "+new Date().toLocaleTimeString("ru-RU");
 }
 function fail(e){
  $("stConn").textContent="нет связи";$("stConn").className="v bad";
  if($("stConnTop")){$("stConnTop").textContent="нет";$("stConnTop").parentNode.className="status-chip bad"}
  if($("liveTextTop")){$("liveTextTop").textContent="СТОП";$("liveTextTop").parentNode.className="status-chip off"}
  $("stAir").textContent="—";$("stQueue").textContent="—";$("stListeners").textContent="—";
  $("live").className="now-state live off";$("liveText").textContent="ЭФИР ОСТАНОВЛЕН";
  setPlaybackState(false);
  $("vinyl").className="vinyl";$("eq").className="eq paused";
  $("updated").textContent="ошибка: "+errText(e)+" · "+new Date().toLocaleTimeString("ru-RU");
 }

 var upAbort=null;
 function cancelUpload(){
  if(upAbort){try{upAbort.abort()}catch(e){}upAbort=null}
  var fi=$("upFile");if(fi)fi.value="";
  var lt=$("upFileText");if(lt)lt.textContent="Выбрать файл";
  var btn=$("upBtn");if(btn){releaseBusy(btn)}
  var msg=$("upMsg");if(msg){msg.hidden=false;msg.textContent="Загрузка отменена";msg.className="msg"}
  notify("Загрузка отменена","info");
 }
 function uploadTrack(){
  var f=$("upFile").files[0],btn=$("upBtn"),msg=$("upMsg");
  if(!f){notify("Выберите файл","error");if(msg){msg.hidden=false;msg.textContent="выберите файл";msg.className="msg err"}return}
  if(upAbort){notify("Загрузка уже идёт","info");return}
  var restore=setBusy(btn,"Загружаю…");
  var ctrl=new (window.AbortController||function(){return {signal:null,abort:function(){}}})();
  upAbort=ctrl;
  if(msg){msg.hidden=false;msg.textContent="Загрузка…";msg.className="msg wait"}
  fetch("/api/dj/upload",{method:"POST",credentials:"same-origin",body:f,signal:ctrl.signal,headers:{
   "X-Requested-With":"fetch","Content-Type":"application/octet-stream",
   "X-Filename":encodeURIComponent(f.name),"X-Enqueue":$("upEnqueue").checked?"1":"0"
  }}).then(function(res){return res.text().then(function(text){var data={};try{data=JSON.parse(text)}catch(e){}return {res:res,data:data,text:text}})})
   .then(function(x){
    if(!x.res.ok)throw new Error(x.data.err||("HTTP "+x.res.status));
    if(x.data.ok===false)throw new Error(x.data.err||x.text.slice(0,160));
    var text=x.data.queued?"Загружено и добавлено в очередь":"Загружено";
    if(msg){msg.textContent=text;msg.className="msg ok"}
    notify(text,"success");
    $("upFile").value="";var upt=$("upFileText");if(upt)upt.textContent="Выбрать файл";
    return Promise.all([libSearch(),refresh()]);
   })
   .catch(function(e){
    if(e&&e.name==="AbortError"){if(msg){msg.textContent="Загрузка отменена";msg.className="msg"}}
    else {if(msg){msg.textContent="✗ "+errText(e);msg.className="msg err"}notify("Ошибка загрузки: "+errText(e),"error")}
   })
   .finally(function(){restore();upAbort=null});
 }
 $("upFile").addEventListener("change",function(){var f=this.files[0],t=$("upFileText");if(t)t.textContent=f?f.name:"Выбрать файл"});

 var libTimer=null,libSeq=0,libSource="all",libLimit=200;
 var libPath="",libSelected=null;
 function libEsc(value){var d=document.createElement("div");d.textContent=value||"";return d.innerHTML}
 function libFmtDur(v){if(v===null||v===undefined||v==="")return "—";
  var n=Number(v);if(!isFinite(n)||n<0)return "—";n=Math.floor(n);
  var h=Math.floor(n/3600),m=Math.floor((n%3600)/60),sec=n%60;
  return (h?String(h)+":":"")+String(m).padStart(h?2:1,"0")+":"+String(sec).padStart(2,"0")}
 function libFmtSize(v){if(v===null||v===undefined||v==="")return "—";
  var n=Number(v);if(!isFinite(n)||n<0)return "—";
  if(n<1024)return n+" B";if(n<1024*1024)return (n/1024).toFixed(1)+" KB";
  return (n/1024/1024).toFixed(1)+" MB"}
 function libQueueMap(){
  var map={};
  var q=lastQueue||null;
  if(q&&Array.isArray(q.managed))q.managed.forEach(function(it){
   var k=String(it.uri||"");if(!k)return;
   var st=String(it.state||"");
   if(st==="done"||st==="error")return;
   map[k]=st==="playing"?"играет":"в очереди";
  });
  return map;
 }
 function libReload(){libLoadTree(libPath)}
 function libGoUp(){libLoadTree(libUpPath(libPath))}
 function libUpPath(p){p=String(p||"");if(!p)return null;
  if(p==="filebox:")return "";
  var parts=p.split(":"),tail=parts.pop(),sl=tail.split("/");sl.pop();
  var up=sl.join("/");return parts.length?(parts.join(":")+":"+up):up}
 function libLoadTree(path){
  path=path||"";libPath=path;libSelected=null;
  var seq=++libSeq;
  request("/api/dj/library/tree?path="+encodeURIComponent(path),null,20000)
   .then(function(data){
    if(seq!==libSeq)return;
    if(data&&data.error){notify(data.error,"error");return}
    libRenderTree(data||{items:[]});
   })
   .catch(function(e){notify("Не удалось загрузить медиатеку: "+errText(e),"error")});
 }
 function libRenderTree(data){
  var items=data.items||[],qmap=libQueueMap();
  var pb=$("libPath");if(pb)pb.textContent=libPath?"Медиатека / "+libPath:"Медиатека / корень";
  var up=$("libUp");if(up)up.disabled=!libPath;
  var body=$("libTreeBody");if(!body)return;
  var found=$("libFound");if(found)found.textContent=(data.counts?("папок: "+data.counts.dirs+", файлов: "+data.counts.files):items.length+" записей");
  if(!items.length){body.innerHTML='<tr><td colspan="5">пусто</td></tr>';return}
  body.innerHTML=items.map(function(x,i){
   var dir=x.type==="dir",qs=qmap[String(x.uri||"")]||"";
   var cls=dir?"is-dir":"", state="—";
   if(qs==="играет"){cls+=" is-playing";state="играет"}
   else if(qs){cls+=" is-queued";state="в очереди"}
   var icon=dir?"📁":"♫";
   return '<tr data-i="'+i+'" class="'+cls+'" title="'+libEsc(x.path)+'">'+
    '<td class="name">'+icon+' '+libEsc(x.name)+'</td>'+
    '<td class="cell-type">'+(dir?"папка":"аудио")+'</td>'+
    '<td class="cell-num">'+(dir?"—":libFmtDur(x.duration))+'</td>'+
    '<td class="cell-num">'+(dir?"—":libFmtSize(x.size))+'</td>'+
    '<td>'+(state==="—"?"<span class=dim>—</span>":'<span class="libtag">'+state+'</span>')+'</td></tr>';
  }).join("");
  Array.prototype.forEach.call(body.querySelectorAll("tr[data-i]"),function(tr){
   tr.onclick=function(){
    var x=items[Number(this.getAttribute("data-i"))];if(!x)return;
    Array.prototype.forEach.call(body.querySelectorAll("tr"),function(t){t.classList.remove("selected")});
    this.classList.add("selected");libSelected=x;
    if(x.type==="dir"){libLoadTree(x.path);return}
    addToQueue(x.uri,this.querySelector("td.name"),x.name);
   };
  });
 }
 function libRandom(){
  request("/api/dj/library/tree?path="+encodeURIComponent(libPath),null,20000)
   .then(function(data){
    var qm=libQueueMap();
    var files=(data.items||[]).filter(function(x){
     return x.type==="file"&&x.uri&&!qm[String(x.uri)];
    });
    if(!files.length){notify("В этой папке нет свободных аудиофайлов","warn");return}
    var pick=files[Math.floor(Math.random()*files.length)];
    libSelected=pick;
    addToQueue(pick.uri,null,pick.name);
    notify("Случайный трек: "+pick.name,"info");
   })
   .catch(function(e){notify("Не удалось выбрать случайный трек: "+errText(e),"error")});
 }
 window.libReload=libReload;window.libGoUp=libGoUp;window.libRandom=libRandom;
 /* Показываем медиатеку порциями: в базе больше тысячи файлов, а полный
    список раздувал DOM до тысячи с лишним узлов и подтормаживал пульт. */
 function libMore(){libLimit+=200;libSearch()}
 function renderLibrary(data){
  $("libCount").textContent=String(data.total||0)+" в базе";
  var allItems=data.items||[],counts=data.counts||{};
  counts.all=data.total||allItems.length;
  var labels={all:"Все",youtube:"Скачанные",upload:"Загруженные",harvester:"Харвестер",mastered:"Мастеринг",folder:"Папка",filebox:"Файлбокс"};
  Array.prototype.forEach.call(document.querySelectorAll(".libf"),function(b){
   var s=b.getAttribute("data-src");
   b.textContent=labels[s]+" "+(counts[s]||0);
   b.className="btn ghost libf"+(libSource===s?" active":"");
  });
  var items=allItems;
  var matched=typeof data.matched==="number"?data.matched:items.length;
  var found=$("libFound");
  if(found)found.textContent=matched>items.length
   ? "показано "+items.length+" из "+matched+" · в базе "+data.total
   : "показано "+items.length+" · в базе "+data.total;
  var more=$("libMore");
  if(more){more.hidden=!(matched>items.length);more.textContent="Показать ещё "+(matched-items.length)}
  if(!items.length){$("libList").hidden=true;$("libList").innerHTML="";$("libEmpty").hidden=false;$("libEmpty").textContent="совпадений нет";return}
  $("libEmpty").hidden=true;$("libList").hidden=false;
  $("libList").innerHTML=items.map(function(x){
   var src=x.source||"folder";
   var badge=src==="youtube"?"YouTube":src==="upload"?"Загрузка":src==="harvester"?"Харвестер":src==="mastered"?"Мастеринг":src==="filebox"?"Файлбокс":"Папка";
   var del=(src==="youtube"||src==="upload")?'<button class="btn ghost libDel" data-u="'+encodeURIComponent(x.uri)+'">Удалить</button>':'';
   return '<li><span class="t"><span class="libbadge '+src+'">'+badge+'</span>'+libEsc(x.title)+'</span>'+
    '<span class="rowact"><button class="btn ghost libAdd" data-u="'+encodeURIComponent(x.uri)+'" data-title="'+encodeURIComponent(x.title||"")+'">+ В очередь</button>'+del+'</span></li>';
  }).join("");
  Array.prototype.forEach.call($("libList").querySelectorAll(".libAdd"),function(b){
   b.onclick=function(){
    var uri="";try{uri=decodeURIComponent(this.getAttribute("data-u")||"")}catch(e){}
    var title="";try{title=decodeURIComponent(this.getAttribute("data-title")||"")}catch(e){}
    addToQueue(uri,this,title);
   };
  });
  Array.prototype.forEach.call($("libList").querySelectorAll(".libDel"),function(b){
   b.onclick=function(){
    var uri="";try{uri=decodeURIComponent(this.getAttribute("data-u")||"")}catch(e){}
    if(!window.confirm("Удалить файл из медиатеки?\n"+uri))return;
    var restore=setBusy(this,"Удаляю…");
    request("/api/dj/library/delete",{method:"POST",body:JSON.stringify({uri:uri})},15000)
     .then(function(r){restore();notify(r.msg||"Файл удалён","success");return Promise.all([libSearch(),refresh()])})
     .catch(function(e){restore();notify("Не удалось удалить: "+errText(e),"error")});
   };
  });
  syncLibraryButtons();
 }
 function libSearch(){
  var q=$("libQ").value.trim(),seq=++libSeq,sort=$("libSort")?$("libSort").value:"title";
  request("/api/dj/library?q="+encodeURIComponent(q)+"&source="+encodeURIComponent(libSource)+"&sort="+encodeURIComponent(sort)+"&limit="+libLimit,null,20000)
   .then(function(data){if(seq===libSeq)renderLibrary(data)})
   .catch(function(e){
    if(seq!==libSeq)return;
    var found=$("libFound");if(found)found.textContent="ошибка поиска: "+errText(e);
    $("libList").hidden=true;$("libEmpty").hidden=false;$("libEmpty").textContent="не удалось загрузить медиатеку";
   });
 }
 $("libQ").addEventListener("input",function(){clearTimeout(libTimer);libTimer=setTimeout(libSearch,250)});
 $("libSort").addEventListener("change",libSearch);
 Array.prototype.forEach.call(document.querySelectorAll(".libf"),function(b){b.onclick=function(){libSource=this.getAttribute("data-src");libSearch()}});

 function setToggleState(onBtn,offBtn,on){
  if(onBtn){onBtn.classList.toggle("state-on",!!on);onBtn.classList.toggle("state-off",!on);onBtn.setAttribute("aria-pressed",on?"true":"false")}
  if(offBtn){offBtn.classList.toggle("state-on",!on);offBtn.classList.toggle("state-off",!!on);offBtn.setAttribute("aria-pressed",on?"false":"true")}
 }
 function refresh(){
  return api("/api/dj/status").then(paint).catch(fail)
   .then(function(){return getQueue().then(renderQueue).catch(function(e){
     $("qnum").textContent="?";$("stQueue").textContent="недоступно";$("qstate").textContent="ошибка";
   })})
   .then(function(){return api("/api/dj/control").then(function(c){
     setToggleState($("ctlOnBtn"),$("ctlOffBtn"),!!c.enabled);
     setToggleState($("reqOnBtn"),$("reqOffBtn"),!!c.requests_enabled);
     var st=$("ctrlState");
     if(st)st.textContent="очередь "+(c.enabled?"вкл":"выкл")+"; pend "+(c.pending||0)+"; в native q "+(c.queued||0)+"; залипло "+(c.stuck||0);
     var rq=$("stRequests");if(rq)rq.textContent=(c.requests_enabled?"вкл":"выкл");
     var sc=$("stControl");if(sc)sc.textContent=c.enabled?"очередь вкл":"очередь выкл";
     renderTrusted(c.trusted||[]);
   }).catch(function(){})})
   .then(function(){return api("/api/dj/bot-status").then(function(b){
     var el=$("botState");
     if(el)el.textContent="Авоська: "+(b.alive?"жива":"не отвечает")+(b.server_up?" · сервер "+b.server_up:"")+
       " · очередь "+String(b.queue||0)+" · эфир: "+String(b.air||"—");
   }).catch(function(){})});
 }
 function runAction(btn,msgEl,url,body,label,okText){
  var key=url+":"+JSON.stringify(body);
  if(actionLocks[key]){notify("Действие уже выполняется","info");return Promise.resolve()}
  actionLocks[key]=true;
  var restore=setBusy(btn,label);
  if(msgEl){msgEl.hidden=false;msgEl.textContent=label+"…";msgEl.className="msg wait"}
  return request(url,{method:"POST",body:JSON.stringify(body)},15000)
   .then(function(r){
    restore();
    var text=r.msg||okText||"готово";
    if(msgEl){msgEl.textContent="✓ "+text;msgEl.className="msg ok"}
    notify(text,"success");
    return refresh();
   })
   .catch(function(e){
    restore();
    if(e&&e.name==="TimeoutError"){
     notify("Время ожидания истекло. Проверяю фактическое состояние","warn");
     return refresh();
    }
    if(msgEl){msgEl.textContent="✗ "+errText(e);msgEl.className="msg err"}
    notify(errText(e),"error");
   })
   .finally(function(){delete actionLocks[key]});
 }
 function airControl(cmd){
  var btn=$(cmd==="on"?"airOnBtn":"airOffBtn");
  return runAction(btn,$("airMsg"),"/api/dj/air",{cmd:cmd},cmd==="on"?"Включаю":"Выключаю",cmd==="on"?"Эфир включён":"Эфир выключен");
 }
 function renderTrusted(ids){
  var el=$("trustedList");if(!el)return;
  ids=ids||[];
  if(!ids.length){el.textContent="нет доверенных";return}
  el.innerHTML=ids.map(function(x){var v=Number(x),uid=Math.abs(v),on=v>0;
   return '<button class="btn ghost'+(on?" state-on":"")+'" onclick="toggleTrusted('+uid+')" title="Вкл/выкл">'+(on?"✓ ":"✗ ")+uid+'</button>'}).join(" ");
 }
 function toggleTrusted(uid){
  return runAction(null,$("ctrlMsg"),"/api/dj/trusted",{uid:uid},"Обновляю","Права обновлены");
 }
 function djControl(cmd){
  var labels={on:["Включаю","Очередь включена"],off:["Выключаю","Очередь выключена"],
              prev:["Возвращаю","Предыдущий трек поставлен"],next:["Переключаю","Трек переключён"],
              recover:["Сбрасываю зависшие","Зависшие заявки сброшены"],
              clear_done:["Очищаю","Выполненные заявки удалены"]};
  var pair=labels[cmd]||["Выполняю","Готово"];
  var btn=$(cmd==="on"?"ctlOnBtn":cmd==="off"?"ctlOffBtn":cmd==="next"?"ctlNextBtn":
            cmd==="prev"?"ctlPrevBtn":cmd==="recover"?"ctlRecoverBtn":
            cmd==="clear_done"?"ctlClearDoneBtn":null);
  // Сообщение «Очереди» и «Перехода» живёт в разных строках группы.
  var msg=cmd==="recover"||cmd==="clear_done"?$("ctlMsg2"):$("ctrlMsg");
  return runAction(btn,msg,"/api/dj/control",{cmd:cmd},pair[0],pair[1]);
 }
 function requestsControl(cmd){
  return runAction($(cmd==="on"?"reqOnBtn":"reqOffBtn"),$("reqMsg"),"/api/dj/requests",
                   {cmd:cmd},cmd==="on"?"Включаю":"Выключаю",cmd==="on"?"Приём заявок включён":"Приём заявок выключен");
 }
 function resetSendBtn(){busy=false;var b=$("sendBtn");if(b){b.disabled=false;b.textContent="В очередь"}}
 function send(){
  if(busy)return;
  var q=$("q").value.trim();
  if(q.length<2){notify("Введите название или ссылку (от 2 символов)","error");return}
  busy=true;
  var btn=$("sendBtn");if(btn){btn.disabled=true;btn.textContent="Отправляю…"}
  pendingQ=q;waitingSince=Date.now();pendingId="";
  var out=$("msg");out.textContent="ищу и скачиваю трек…";out.className="msg wait";
  request("/api/dj/request",{method:"POST",body:JSON.stringify({q:q})},15000)
   .then(function(r){
    if(!r||!r.ok)throw new Error((r&&r.err)||"заявка не принята");
    pendingId=r.id||"";$("q").value="";
    notify("Заявка принята, ожидаем результат","info");
    var started=Date.now(),timer=setInterval(function(){
     if(Date.now()-started>180000){clearInterval(timer);resetSendBtn();
      api("/api/dj/request/status?id="+encodeURIComponent(pendingId||"")).then(function(st){
       if(st&&st.done){notify("Заявка обработана — проверьте результат","info")}
       else notify("Диспетчер не ответил. Добавление не подтверждено","warn");
      }).catch(function(){notify("Диспетчер не ответил, статус недоступен","warn")});
      out.textContent="! результат не подтверждён";out.className="msg err";return}
     api("/api/dj/request/status?id="+encodeURIComponent(pendingId||"")).then(function(st){
      if(!st||!st.done)return;
      clearInterval(timer);resetSendBtn();
      var res=st.result||{};
      if(res.ok){out.textContent="Добавлено в очередь: "+(res.title||res.rel||pendingQ);out.className="msg ok";notify("Добавлено в очередь","success")}
      else {out.textContent="✗ "+(res.err||"не удалось поставить трек");out.className="msg err";notify("Заявка не выполнена: "+(res.err||"неизвестная причина"),"error")}
      return refresh();
     }).catch(function(){});
    },1500);
   })
   .catch(function(e){resetSendBtn();out.textContent="✗ "+errText(e);out.className="msg err";notify("Ошибка заявки: "+errText(e),"error")});
 }
 function skip(){
  return runAction(null,$("ctrlMsg"),"/api/dj/request",{skip:true},"Переключаю","Трек переключён");
 }
 $("q").addEventListener("keydown",function(e){if(e.key==="Enter")send()});
 setInterval(function(){$("clock").textContent=new Date().toLocaleTimeString("ru-RU")},1000);
 $("clock").textContent=new Date().toLocaleTimeString("ru-RU");
 function loadDiagnostics(){
  var box=$("logLines"),btn=$("diagLoadBtn");if(!box)return;
  box.textContent="загружаю диагностику…";
  if(btn){btn.disabled=true;btn.textContent="Загружаю…"}
  var done=function(){if(btn){btn.disabled=false;btn.textContent="Показать диагностику"}};
  api("/api/dj/diagnostics").then(function(r){
   if(!r||!r.ok){box.textContent="✗ "+(r&&r.err||"диагностика недоступна");return}
   if(!r.items||!r.items.length){box.textContent="свежих записей диагностики нет";return}
   box.textContent=r.items.map(function(x){return "["+new Date((x.ts||0)*1000).toLocaleTimeString("ru-RU")+"] "+x.text}).join("\n");
  }).catch(function(e){box.textContent="✗ диагностика: "+errText(e)}).finally(done);
 }
 function toggleMobileMenu(){
  var m=$("mobileMenu"),b=$("menuBtn");if(!m||!b)return;
  var open=!m.classList.contains("open");
  m.classList.toggle("open",open);
  b.setAttribute("aria-expanded",open?"true":"false");
 }
 libSearch();refresh();setInterval(refresh,5000);setInterval(tickSrc,1000);
 window.toggleMobileMenu=toggleMobileMenu;
 window.djRefresh=refresh;window.djSend=send;
 window.send=send;window.uploadTrack=uploadTrack;window.cancelUpload=cancelUpload;
 window.mqAdd=mqAdd;window.mqRemove=mqRemove;window.mqMove=mqMove;
 window.djControl=djControl;window.airControl=airControl;
 window.requestsControl=requestsControl;window.toggleTrusted=toggleTrusted;
 window.addToQueue=addToQueue;window.notify=notify;window.libMore=libMore;
})();

</script>
 <script>
 (function(){
  function setText(id,value){var el=document.getElementById(id);if(el&&el.textContent!==value)el.textContent=value}
  function setChip(id,cls,label){
   var el=document.getElementById(id);if(!el)return;
   if(el.className!==cls)el.className=cls;
   if(label)el.setAttribute("aria-label",label);
  }
  function syncTop(){
   var conn=document.getElementById("stConn"),live=document.getElementById("liveText"),
       qnum=document.getElementById("qnum");
   var cv=conn?conn.textContent:"—", lv=live?live.textContent:"—", qv=qnum?qnum.textContent:"—";
   var connBad=conn&&conn.className.indexOf("bad")>=0;
   var liveOn=live&&(live.className.indexOf("live")>=0)&&(live.className.indexOf("off")<0);
   setChip("msConn","ms-chip "+(connBad?"bad":"ok"),"Соединение: "+cv);
   setChip("msLive","ms-chip "+(liveOn?"on":"off"),"Эфир: "+lv);
   setChip("msQueue","ms-chip","Заявок: "+qv);
   var mq=document.getElementById("msQueue");
   if(mq)mq.title="Заявок: "+qv;
  }
  setInterval(syncTop,500);syncTop();
 })();
 </script>
</body></html>
"""
DJ_PAGE = DJ_PAGE.replace("__UI_TOKENS__", UI_TOKENS_THEME_ALL).replace("__UI_THEME__", UI_THEME_JS)

ICON = None
try:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "favicon.svg"), "rb") as _f:
        ICON = _f.read()
except OSError:
    ICON = None



# --- Диджейский пульт: заявки в эфир ---
DJ_REQ = "/var/lib/avoska/radio_request.json"
DJ_RES = "/var/lib/avoska/radio_result.json"
DJ_REQ_DIR = Path("/var/lib/avoska/radio_requests")
DJ_RES_DIR = Path("/var/lib/avoska/radio_results")
DJ_SOCK = os.environ.get("DJ_SOCK", "/srv/radio/tmp/liquidsoap.sock")
# Loopback-фидер YouTube (Task D staging). Skip отдельный от djs.skip: этот
# поток живёт вне native request.queue Liquidsoap.
YT_FEED_BASE = os.environ.get("YT_FEED_BASE", "http://127.0.0.1:18110")
# Тип заявки определяется ТОЛЬКО авторитетной меткой item.kind: подстроки в
# uri/пути (youtube, youtu.be, 18110, префикс yt) признаком не являются.
# Устаревший файл-маркер фидера (YT_ACTIVE_MARKER) удалён как неавторитетный.
# Активные состояния совпадают с ACTIVE в radio-queue-pump.py.
YT_ACTIVE_STATES = ("claiming", "handing", "handing_unknown", "playing")
DJ_ENABLED_FILE = Path("/var/lib/avoska/radio_dj/enabled")
DJ_TRUST_FILE = Path("/var/lib/avoska/talk_radio_djs.json")
DJ_REQUESTS_FILE = Path("/var/lib/avoska/talk_radio_requests.json")
_DJ_TRUST_LOCK = threading.Lock()
DJ_JOURNAL_RESET = Path("/var/lib/avoska/radio_dj/journal_reset")
DJ_JOURNAL_DIR = Path("/var/lib/avoska/radio_dj/journal")

DJ_QUEUE_FILE = Path(os.environ.get("DJ_QUEUE_FILE", "/var/lib/avoska/radio_dj/queue.json"))
# Последний прогон авто-подчистки призраков (см. dj_q_sweep_ghosts).
_DJ_SWEEP_TS = 0.0

def dj_q_load():
    try:
        d = json.loads(DJ_QUEUE_FILE.read_text(encoding="utf-8"))
        if isinstance(d, dict) and isinstance(d.get("items"), list):
            return d
    except Exception:
        pass
    return {"version": 1, "items": []}

def dj_q_save(d):
    DJ_QUEUE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = DJ_QUEUE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(str(tmp), str(DJ_QUEUE_FILE))

def dj_q_lock():
    DJ_QUEUE_FILE.parent.mkdir(parents=True, exist_ok=True)
    return DJ_QUEUE_FILE.with_suffix(".lock").open("a+")

def request_kind_of(item):
    """Тип заявки: 'youtube' ТОЛЬКО по авторитетной метке item.kind.

    URI, путь файла и любые подстроки ('youtube', 'youtu.be', '18110',
    префикс 'yt') не являются признаком. Локальный файл из
    /srv/radio/music/youtube/ без kind обязан остаться file и идти через
    djs.skip.
    """
    kind = str((item or {}).get("kind") or "").strip().lower()
    return "youtube" if kind == "youtube" else "file"


def dj_q_view():
    out = []
    for i in dj_q_load()["items"]:
        uri = str(i.get("uri") or "")
        kind = request_kind_of(i)
        out.append({"id": i.get("id"), "uri": uri,
                    "title": clean_track_title(str(i.get("title") or Path(uri).name)),
                    "state": str(i.get("state") or "pending"),
                    "rid": str(i.get("rid") or ""),
                    "kind": kind,
                    "kind_label": "YouTube" if kind == "youtube" else "Файл"})
    return out


def active_request_kind():
    """Что сейчас в эфире: 'youtube' (фидер :18110) или 'file' (djs-очередь).

    Единственный источник — авторитетная метка kind в активной строке
    managed-очереди. Устаревший файл-маркер фидера удалён: локальный файл с
    «youtube» в пути не должен уводить «дальше» на фидер. Ошибки чтения не
    ломают команду — возвращаем старый путь djs.skip.
    """
    try:
        for it in dj_q_load()["items"]:
            if str(it.get("state") or "") not in YT_ACTIVE_STATES:
                continue
            if request_kind_of(it) == "youtube":
                return "youtube"
    except Exception:
        pass
    return "file"


def active_youtube_stream_id():
    """stream_id активной YouTube-заявки из managed-очереди или ''.

    Читаем всё тот же путь DJ_QUEUE_FILE (env override для изолированных
    проверок), что и active_request_kind(). Фидер отклоняет /skip без
    stream_id (400), поэтому при отсутствии активной youtube-строки или
    stream_id возвращаем '' — вызывать фидер бессмысленно.
    """
    try:
        for it in dj_q_load()["items"]:
            if str(it.get("state") or "") not in YT_ACTIVE_STATES:
                continue
            if request_kind_of(it) != "youtube":
                continue
            sid = str(it.get("stream_id") or "").strip()
            if sid:
                return sid
    except Exception:
        pass
    return ""


def yt_feed_skip():
    """Пропустить текущий трек YouTube-фидера; POST JSON + GET query fallback.

    stream_id берётся из активной YouTube-заявки в очереди: фидер требует его
    и в POST body, и в GET query. Без stream_id честно возвращаем ok=False,
    не отправляя /skip (иначе гарантированный 400 от фидера).

    Успех — только JSON ответ фидера с ok=true. HTTP 200 c ok:false (или без
    поля ok) успехом НЕ считается: возвращаем ok=False и причину, чтобы
    вызывающая сторона не говорила «переключила YouTube-поток».
    """
    import urllib.parse
    import urllib.request
    sid = active_youtube_stream_id()
    if not sid:
        return False, "нет активного YouTube-потока со stream_id"
    base = YT_FEED_BASE.rstrip("/")
    post_url = base + "/skip"
    get_url = base + "/skip?" + urllib.parse.urlencode({"stream_id": sid})
    detail = ""
    for method, url in (("POST", post_url), ("GET", get_url)):
        try:
            if method == "POST":
                body = json.dumps({"stream_id": sid}).encode("utf-8")
                req = urllib.request.Request(
                    url, data=body, method=method,
                    headers={"X-Requested-With": "fetch",
                             "Content-Type": "application/json"})
            else:
                req = urllib.request.Request(
                    url, data=None, method=method,
                    headers={"X-Requested-With": "fetch"})
            with urllib.request.urlopen(req, timeout=2) as r:
                raw = r.read(512).decode("utf-8", "replace").strip()
            try:
                payload = json.loads(raw) if raw else {}
            except Exception:
                payload = {}
            if isinstance(payload, dict) and "ok" in payload:
                if payload.get("ok") is True:
                    confirmed = str(payload.get("state") or
                                    payload.get("stream_id") or "").strip()
                    return True, (confirmed[:80] or method)
                # Явный отказ фидера даже при HTTP 200: повторять GET бессмысленно.
                reason = str(payload.get("error") or payload.get("err") or
                             payload.get("state") or "").strip()
                return False, (reason[:100] or "ok=false")
            # Нет JSON или нет поля ok — успехом не считаем; пробуем GET fallback.
            detail = "непонятный ответ фидера: " + (raw[:70] or "пусто")
        except Exception as e:
            detail = str(e)[:100]
    return False, detail

DJ_ADD_LOG = Path("/var/lib/avoska/radio_dj/add-source.log")
DJ_ADD_DEDUP_WINDOW_SEC = 600


def track_identity(uri, title=""):
    """Нормализованная идентичность композиции по пути файла.

    Не использует только название: разные файлы с одинаковым названием
    не должны сливаться. Суффиксы копий (_1, _2) и loudnorm снимаются.
    """
    s = str(uri or "").strip()
    if not s:
        s = str(title or "")
    s = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", s)
    s = re.sub(r"(?:_\d{1,2}|\.loudnorm)$", "", s, flags=re.I)
    return re.sub(r"[\W_]+", " ", s.lower()).strip()


def dj_q_log_add(uri, ident, request_id, source, res):
    """Минимальный журнал вызовов dj_q_add — кто и когда добавил."""
    try:
        DJ_ADD_LOG.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "request_id": str(request_id or ""),
            "source": str(source or ""),
            "uri": str(uri or "")[:300],
            "identity": str(ident or ""),
            "id": str(res.get("id") or ""),
            "duplicate": bool(res.get("duplicate")),
            "ok": bool(res.get("ok")),
        }, ensure_ascii=False)
        with DJ_ADD_LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def dj_q_add(uri, title="", request_id="", source=""):
    uri = str(uri or "").strip()
    if len(uri) < 1 or len(uri) > 4096:
        res = {"ok": False, "err": "пустая или слишком длинная ссылка"}
        dj_q_log_add(uri, "", request_id, source, res)
        return res
    rid = str(request_id or "").strip()
    ident = track_identity(uri, title)
    fp = dj_q_lock()
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
        d = dj_q_load()
        now_ts = time.time()
        for it in d.get("items", []):
            if rid and str(it.get("request_id") or "") == rid:
                res = {"ok": True, "id": str(it.get("id") or ""),
                       "duplicate": True, "duplicate_reason": "request_id"}
                dj_q_log_add(uri, ident, request_id, source, res)
                return res
            existing_ident = str(it.get("identity") or
                                 track_identity(it.get("uri", ""), it.get("title", "")))
            if not existing_ident or existing_ident != ident:
                continue
            st = str(it.get("state") or "")
            recent = st in ("pending", "claiming", "handing", "handing_unknown", "playing")
            if not recent and st == "done":
                try:
                    stamp = str(it.get("updated") or it.get("created") or "")[:19]
                    recent = (now_ts - time.mktime(time.strptime(stamp, "%Y-%m-%dT%H:%M:%S"))) \
                             <= DJ_ADD_DEDUP_WINDOW_SEC
                except Exception:
                    recent = False
            if recent:
                res = {"ok": True, "id": str(it.get("id") or ""),
                       "duplicate": True, "duplicate_reason": "identity"}
                dj_q_log_add(uri, ident, request_id, source, res)
                return res
        item = {"id": "DJ-" + uuid.uuid4().hex[:12], "uri": uri,
                "title": str(title or Path(uri).name)[:120],
                "request_id": rid, "identity": ident,
                "state": "pending", "rid": "", "error": "",
                "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "updated": ""}
        d["items"].append(item)
        dj_q_save(d)
        res = {"ok": True, "id": item["id"]}
        dj_q_log_add(uri, ident, request_id, source, res)
        return res
    except Exception as e:
        res = {"ok": False, "err": str(e)[:120]}
        dj_q_log_add(uri, ident, request_id, source, res)
        return res
    finally:
        fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        fp.close()

def dj_q_find(d, iid):
    for n, it in enumerate(d["items"]):
        if it.get("id") == iid:
            return n, it
    return -1, None

def dj_q_remove(iid):
    fp = dj_q_lock()
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
        d = dj_q_load()
        n, it = dj_q_find(d, str(iid or ""))
        if it is None:
            return {"ok": False, "err": "заявка не найдена"}
        if it.get("state") != "pending":
            return {"ok": False, "err": "можно удалять только ожидающие заявки"}
        d["items"].pop(n)
        dj_q_save(d)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "err": str(e)[:120]}
    finally:
        fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        fp.close()

def dj_q_move(iid, direction):
    fp = dj_q_lock()
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
        d = dj_q_load()
        n, it = dj_q_find(d, str(iid or ""))
        if it is None:
            return {"ok": False, "err": "заявка не найдена"}
        if it.get("state") != "pending":
            return {"ok": False, "err": "можно перемещать только ожидающие заявки"}
        if direction not in ("up", "down"):
            return {"ok": False, "err": "направление up или down"}
        step = -1 if direction == "up" else 1
        j = n + step
        # В интерфейсе показаны только активные заявки. Пропускаем завершённые
        # и уже переданные в Liquidsoap, иначе видимый порядок может не измениться.
        while 0 <= j < len(d["items"]) and d["items"][j].get("state") != "pending":
            j += step
        if j < 0 or j >= len(d["items"]):
            return {"ok": False, "err": "уже крайняя среди ожидающих"}
        d["items"][n], d["items"][j] = d["items"][j], d["items"][n]
        dj_q_save(d)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "err": str(e)[:120]}
    finally:
        fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        fp.close()



def dj_command(text):
    """Отправляет команду в сокет Liquidsoap, возвращает ответ."""
    import socket as _sock
    try:
        sk = _sock.socket(_sock.AF_UNIX, _sock.SOCK_STREAM)
        sk.settimeout(4)
        sk.connect(DJ_SOCK)
        sk.sendall((text + "\n").encode())
        out = b""
        try:
            # Первый recv использует уже установленный settimeout(4): ждём ответ,
            # а не фиксированные 0.4 с.
            b = sk.recv(65536)
            if b:
                out += b
                # Конец ответа не имеет маркера, поэтому остаток досушиваем
                # коротким таймаутом; тишина — нормальное завершение.
                sk.settimeout(0.2)
                while True:
                    b = sk.recv(65536)
                    if not b:
                        break
                    out += b
        except (_sock.timeout, BlockingIOError, ConnectionResetError):
            pass
        sk.close()
        return out.decode("utf-8", "replace").strip()
    except Exception as e:
        return "ERR " + str(e)[:100]


def dj_enabled():
    """Флаг включения DJ-очереди. Файл отсутствует = очередь включена."""
    try:
        v = DJ_ENABLED_FILE.read_text(encoding="utf-8", errors="replace").strip().lower()
        return v not in ("0", "false", "off", "no")
    except Exception:
        return True


def dj_set_enabled(on):
    DJ_ENABLED_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = DJ_ENABLED_FILE.with_suffix(".tmp")
    tmp.write_text("1" if on else "0", encoding="ascii")
    os.chmod(str(tmp), 0o644)
    try:
        shutil.chown(str(tmp), user="hermes", group="liquidsoap")
    except Exception:
        pass
    os.replace(str(tmp), str(DJ_ENABLED_FILE))


def dj_q_recover():
    """Сбрасывает зависшие handing/claiming/handing_unknown обратно в pending."""
    fp = dj_q_lock()
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
        d = dj_q_load()
        now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        n = 0
        skipped = 0
        # Записи с rid лежат в native-очереди Liquidsoap, но она конечна:
        # трек уходит из неё сам, а запись остаётся в handing_unknown навсегда
        # и очередь показывает «заявки в работе» при пустом эфире. Сверяем rid
        # с фактической длиной native-очереди: если очередь пуста или rid за
        # её пределами — запись уже не в эфире, её можно сбросить без дубля.
        native_len = -1
        try:
            native_len = int((dj_command("djs.length").splitlines() or [""])[0].strip())
        except Exception:
            native_len = -1
        for it in d["items"]:
            st = str(it.get("state") or "")
            rid = str(it.get("rid") or "")
            err = str(it.get("error") or "")
            if st in ("handing", "handing_unknown", "playing") and rid and not err:
                # rid нумеруются с 1 в порядке native-очереди.
                try:
                    rid_n = int(rid)
                except ValueError:
                    rid_n = 0
                if native_len >= 0 and 1 <= rid_n <= native_len:
                    skipped += 1
                    continue
                # Иначе — призрак: в native-очереди его уже нет.
            if st in ("claiming", "handing") or (st == "pending" and err):
                # id НЕ меняем: смена id отключала запись от её PUSH/ACCEPTED/PLAY
                # в журнале, и pump отправлял тот же трек повторно.
                it["state"] = "pending"
                it["rid"] = ""
                it["error"] = ""
                it["updated"] = now
                n += 1
        if n:
            dj_q_save(d)
        return {"ok": True, "recovered": n, "skipped": skipped}
    except Exception as e:
        return {"ok": False, "err": str(e)[:120]}
    finally:
        fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        fp.close()


def dj_q_sweep_ghosts(min_age_sec=90):
    """Сбрасывает заявки, которых уже нет в native-очереди Liquidsoap.

    Запись в handing/handing_unknown/playing с rid остаётся в очереди навсегда,
    если трек ушёл из native-очереди сам: штатная проверка «rid есть — значит
    в эфире» считает её живой, и пульт показывает работу при пустом эфире.
    Здесь rid сверяется с фактической длиной native-очереди.

    Только чтение, пока нет призраков. Частота ограничена: очередь опрашивается
    каждые 5 секунд, а писать файл нужно не чаще раза в минуту.
    """
    global _DJ_SWEEP_TS
    now_ts = time.time()
    if now_ts - _DJ_SWEEP_TS < 30:
        return {"ok": True, "recovered": 0, "skipped": 0, "throttled": True}
    native_len = -1
    try:
        native_len = int((dj_command("djs.length").splitlines() or [""])[0].strip())
    except Exception:
        # Сокет недоступен — гадать нельзя, иначе сбросим живой трек.
        return {"ok": False, "err": "native-очередь недоступна", "recovered": 0}
    fp = dj_q_lock()
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
        d = dj_q_load()
        now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        n = 0
        for it in d["items"]:
            st = str(it.get("state") or "")
            rid = str(it.get("rid") or "")
            if st not in ("handing", "handing_unknown", "playing") or not rid:
                continue
            try:
                rid_n = int(rid)
            except ValueError:
                rid_n = 0
            if native_len >= 1 and 1 <= rid_n <= native_len:
                continue
            # Свежая передача может ещё не появиться в request.all — даём запас
            # по возрасту самой заявки, а не файла очереди (файл пишется часто).
            if not str(it.get("error") or ""):
                updated = str(it.get("updated") or "")
                try:
                    ts = time.mktime(time.strptime(updated[:19], "%Y-%m-%dT%H:%M:%S"))
                except Exception:
                    ts = now_ts
                if now_ts - ts < min_age_sec:
                    continue
            it["old_id"] = str(it.get("id") or "")
            it["id"] = "DJ-" + uuid.uuid4().hex[:12]
            it["state"] = "pending"
            it["rid"] = ""
            it["error"] = ""
            it["updated"] = now
            n += 1
        if n:
            dj_q_save(d)
        _DJ_SWEEP_TS = now_ts
        return {"ok": True, "recovered": n, "skipped": 0}
    except Exception as e:
        return {"ok": False, "err": str(e)[:120]}
    finally:
        fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        fp.close()


def dj_q_clear_done():
    fp = dj_q_lock()
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
        d = dj_q_load()
        before = len(d["items"])
        d["items"] = [i for i in d["items"]
                      if str(i.get("state") or "") not in ("done", "error")]
        removed = before - len(d["items"])
        if removed:
            dj_q_save(d)
        return {"ok": True, "removed": removed}
    except Exception as e:
        return {"ok": False, "err": str(e)[:120]}
    finally:
        fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        fp.close()


def dj_q_prev():
    """Повторно ставит предыдущий done-трек в начало очереди и переключает эфир."""
    cur = ""
    try:
        cur = clean_track_title(str(dj_status().get("title") or ""))
    except Exception:
        pass
    fp = dj_q_lock()
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
        d = dj_q_load()
        items = d["items"]
        done_idx = [n for n, it in enumerate(items)
                    if str(it.get("state") or "") == "done"]
        if not done_idx:
            return {"ok": False, "err": "в истории нет предыдущего трека"}
        match = None
        for n in done_idx:
            t = clean_track_title(str(items[n].get("title") or ""))
            if cur and t and (t == cur or cur in t or t in cur):
                match = n
                break
        if match is None:
            match = done_idx[-1]
        prev = None
        for n in reversed(done_idx):
            if n < match:
                prev = n
                break
        if prev is None:
            prev = done_idx[-1] if len(done_idx) > 1 else done_idx[0]
        item = items.pop(prev)
        item["state"] = "pending"
        item["rid"] = ""
        item["error"] = ""
        item["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        pos = next((n for n, it in enumerate(items)
                    if str(it.get("state") or "") == "pending"), len(items))
        items.insert(pos, item)
        dj_q_save(d)
        title = clean_track_title(str(item.get("title") or ""))
    except Exception as e:
        return {"ok": False, "err": str(e)[:120]}
    finally:
        fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        fp.close()
    resp = dj_command("djs.skip")
    ok = resp.startswith("OK skip")
    return {"ok": ok, "title": title,
            "err": "" if ok else ("команда не подтверждена: " + resp)[:120]}




def dj_bot_status():
    """Статус Авоськи для пульта: жива ли, последняя заявка, очередь, эфир."""
    alive = False
    try:
        p = subprocess.run(["/usr/bin/systemctl", "is-active", "avoska.service"],
                           capture_output=True, text=True, timeout=5)
        alive = p.stdout.strip() == "active"
    except Exception:
        pass
    server_up = ""
    try:
        raw = Path("/proc/uptime").read_text().split()[0]
        sec = int(float(raw))
        server_up = "%dд %dч" % (sec // 86400, (sec % 86400) // 3600)
    except Exception:
        pass
    last = "нет данных"
    try:
        r = json.loads(Path(DJ_RES).read_text(encoding="utf-8", errors="replace"))
        phrase = str(r.get("phrase") or r.get("rel") or "")[:50]
        last = ("ok " if r.get("ok") else "err ") + phrase
        if not r.get("ok") and r.get("err"):
            last += ": " + str(r.get("err"))[:50]
    except Exception:
        pass
    active = 0
    try:
        active = sum(1 for i in dj_q_load()["items"]
                     if str(i.get("state") or "") in
                     ("claiming", "handing", "handing_unknown", "playing", "pending"))
    except Exception:
        pass
    air = ""
    try:
        air = str(dj_status().get("title") or "")[:60]
    except Exception:
        pass
    return {"alive": alive, "server_up": server_up, "last": last,
            "queue": active, "air": air}



def diag_clean_line(text, limit=240):
    """Убирает бинарные блоки из journal и ограничивает длину строки."""
    s = str(text or "")
    s = "".join(ch if ch.isprintable() else " " for ch in s)
    parts = [p.strip() for p in s.split(" | ") if p.strip()]
    parts = [p for p in parts
             if not re.match(r"(?i)^(apic|image|pic|cover|data)=", p)]
    s = " | ".join(parts)
    s = re.sub(r"apic=.*?(?=\s(?:artist|title|filename|encoder|album|genre|year|initial_uri|rid|item)=|$)", "[apic]", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit]


def dj_diagnostics(limit=100):
    """Последние записи из журнала очереди, без произвольного доступа к файлам."""
    try:
        limit = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        limit = 100
    items = []
    if DJ_JOURNAL_DIR.is_dir():
        paths = []
        try:
            paths = sorted(DJ_JOURNAL_DIR.glob("ev_*.txt"),
                           key=lambda x: x.stat().st_mtime, reverse=True)
        except OSError:
            paths = []
        for p in paths[:limit]:
            try:
                text = diag_clean_line(p.read_text(encoding="utf-8", errors="replace").strip())
                ts = int(p.stat().st_mtime)
            except OSError as e:
                text = diag_clean_line("не удалось прочитать запись: " + str(e)[:80])
                ts = 0
            items.append({"ts": ts, "text": text})
        items.reverse()
    return {"ok": True, "items": items, "source": "radio_dj/journal", "limit": limit}


def dj_public_requests_enabled():
    """Приём публичных заявок из чата. Файл отсутствует = включено."""
    try:
        v = json.loads(DJ_REQUESTS_FILE.read_text(encoding="utf-8")).get("enabled")
        return v is not False and v != 0 and str(v).lower() not in ("0", "false", "no")
    except Exception:
        return True


def dj_public_requests_set(on):
    DJ_REQUESTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = DJ_REQUESTS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"enabled": bool(on)}), encoding="utf-8")
    os.chmod(str(tmp), 0o664)
    try:
        shutil.chown(str(tmp), group="avoska")
    except Exception:
        pass
    os.replace(str(tmp), str(DJ_REQUESTS_FILE))


def dj_trusted_load():
    """Signed UIDs: positive = enabled, negative = disabled but kept in list."""
    try:
        j = json.loads(DJ_TRUST_FILE.read_text(encoding="utf-8"))
        a = j.get("djs") if isinstance(j, dict) else j
        return [abs(int(x)) * (1 if int(x) >= 0 else -1) for x in (a or []) if int(x) != 0]
    except Exception:
        return []


def dj_trusted_save(uids):
    with _DJ_TRUST_LOCK:
        DJ_TRUST_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = DJ_TRUST_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"djs": sorted(set(int(x) for x in uids))}),
                       encoding="utf-8")
        os.chmod(str(tmp), 0o644)
        try:
            shutil.chown(str(tmp), user="avoska", group="avoska")
        except Exception:
            pass
        os.replace(str(tmp), str(DJ_TRUST_FILE))


def dj_trusted_toggle(uid):
    try:
        uid = abs(int(uid))
    except Exception:
        return {"ok": False, "err": "неверный uid"}
    if uid <= 0:
        return {"ok": False, "err": "неверный uid"}
    uids = dj_trusted_load()
    if uid in uids:
        uids = [x for x in uids if x != uid]
        uids.append(-uid)
        action = "отключён"
        enabled = False
    elif -uid in uids:
        uids = [x for x in uids if x != -uid]
        uids.append(uid)
        action = "включён"
        enabled = True
    else:
        uids.append(uid)
        action = "включён"
        enabled = True
    try:
        dj_trusted_save(uids)
    except Exception as e:
        return {"ok": False, "err": str(e)[:120]}
    return {"ok": True, "msg": "UID %d %s" % (uid, action),
            "enabled": enabled}

def dj_control_state():
    d = dj_q_load()
    items = d["items"]
    qlen = ""
    try:
        qlen = dj_command("djs.length").splitlines()[0]
    except Exception:
        pass
    return {
        "enabled": dj_enabled(),
        "requests_enabled": dj_public_requests_enabled(),
        "trusted": dj_trusted_load(),
        "pending": sum(1 for i in items if str(i.get("state") or "") == "pending"),
        "active": sum(1 for i in items
                      if str(i.get("state") or "") in
                      ("claiming", "handing", "handing_unknown", "playing", "pending")),
        "queued": sum(1 for i in items
                      if str(i.get("state") or "") in ("handing", "handing_unknown", "playing")
                      and str(i.get("rid") or "") and not str(i.get("error") or "")),
        "stuck": sum(1 for i in items
                     if (str(i.get("state") or "") in ("claiming", "handing", "handing_unknown", "playing")
                         and str(i.get("error") or ""))
                     or str(i.get("state") or "") == "error"),
        "done": sum(1 for i in items if str(i.get("state") or "") == "done"),
        "djs_length": qlen,
    }


def dj_control(cmd):
    cmd = str(cmd or "").strip()
    if cmd == "on":
        dj_set_enabled(True)
        r = dj_q_recover()
        return {"ok": True, "msg": "очередь включена, сброшено зависших: %d" %
                int(r.get("recovered") or 0)}
    if cmd == "off":
        dj_set_enabled(False)
        return {"ok": True, "msg": "очередь выключена, текущий трек продолжит играть"}
    if cmd == "recover":
        r = dj_q_recover()
        return {"ok": bool(r.get("ok")), "msg": "сброшено зависших: %d" %
                int(r.get("recovered") or 0), "err": r.get("err", "")}
    if cmd == "clear_done":
        r = dj_q_clear_done()
        return {"ok": bool(r.get("ok")), "msg": "удалено выполненных: %d" %
                int(r.get("removed") or 0), "err": r.get("err", "")}
    if cmd == "next":
        old_title = str(dj_status().get("title") or "")
        if active_request_kind() == "youtube":
            # YouTube-поток не лежит в native request.queue: djs.skip его
            # не коснётся. Пропускаем фидер через loopback (POST, затем GET).
            ok, detail = yt_feed_skip()
            if ok:
                return {"ok": True, "msg": "переключила: YouTube-поток",
                        "title": "YouTube-поток", "err": ""}
            return {"ok": False, "msg": "", "title": "",
                    "err": ("фидер не подтвердил skip: " + detail)[:120]}
        resp = dj_command("djs.skip")
        ok = resp.startswith("OK skip")
        title = ""
        if ok:
            # Ждём короткую смену метаданных Icecast: skip подтверждается сразу.
            for _ in range(24):
                time.sleep(0.25)
                title = str(dj_status().get("title") or "")
                if title and title != old_title:
                    break
            else:
                title = ""
        if ok and not title:
            return {"ok": False, "msg": "Ожидание подтверждения", "title": "",
                    "err": "смена метаданных не подтверждена за 6 секунд"}
        if ok:
            msg = "переключила: " + title
            return {"ok": True, "msg": msg,
                    "title": title, "err": ""}
        return {"ok": False, "msg": "", "title": "",
                "err": ("команда не подтверждена: " + resp)[:120]}
    if cmd == "prev":
        r = dj_q_prev()
        if r.get("ok"):
            return {"ok": True, "msg": "предыдущий трек в очереди: " + str(r.get("title") or "")}
        return {"ok": False, "err": str(r.get("err") or "не удалось")[:120]}
    return {"ok": False, "err": "неизвестная команда"}


def dj_air_control(cmd):
    """Реально останавливает/запускает эфир через systemctl."""
    unit = "liquidsoap.service"
    cmd = str(cmd or "").strip()
    if cmd not in ("on", "off"):
        return {"ok": False, "err": "неизвестная команда эфира"}
    action = "start" if cmd == "on" else "stop"
    try:
        p = subprocess.run(
            ["sudo", "-n", "/usr/bin/systemctl", action, unit],
            capture_output=True, text=True, timeout=20,
        )
        err = ((p.stderr or "") + (p.stdout or "")).strip()[-200:]
        ok = p.returncode == 0
    except Exception as e:
        return {"ok": False, "err": str(e)[:160]}
    try:
        st = subprocess.run(
            ["/usr/bin/systemctl", "is-active", unit],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
    except Exception:
        st = ""
    return {
        "ok": ok,
        "status": st,
        "msg": ("эфир включён" if cmd == "on" else "эфир выключен"),
        "err": "" if ok else err,
    }


def dj_status():
    """Текущий трек и длина очереди из Icecast status-json."""
    title, artist, track, source = "", "", "", ""
    listeners = 0
    try:
        import urllib.request
        with urllib.request.urlopen("http://127.0.0.1:8000/status-json.xsl", timeout=3) as r:
            d = json.loads(r.read().decode("utf-8"))
        src = d.get("icestats", {}).get("source")
        if isinstance(src, list):
            src = src[0] if src else None
        if isinstance(src, dict):
            title = clean_track_title(str(src.get("title") or src.get("display-title") or ""))
            listeners = int(src.get("listeners") or 0)
        if title:
            artist, track = parse_track_query(title)
            for it in dj_q_load()["items"]:
                if clean_track_title(str(it.get("title") or "")) != title:
                    continue
                uri = str(it.get("uri") or "")
                if "/youtube/" in uri:
                    source = "Скачанные"
                elif "/uploads/" in uri:
                    source = "Загруженные"
                elif "/flowmusic-harvester/" in uri:
                    source = "Харвестер"
                elif "/mastered" in uri:
                    source = "Мастеринг"
                elif "/home/hermes/share/Музыка" in uri:
                    source = "Файлбокс"
                else:
                    source = "Папка"
                break
    except Exception:
        pass
    # Прямой сокет недоступен homepage (hermes не в группе liquidsoap).
    # Очередь читаем из ответа dispetcher'а, если он её записал.
    qtext = ""
    try:
        qf = Path("/var/lib/avoska/radio_queue.txt")
        if qf.is_file():
            qtext = qf.read_text(encoding="utf-8", errors="replace")[:400]
    except Exception:
        pass
    # Реальный результат последней заявки от dispetcher'а — чтобы пульт
    # показывал, что произошло после постановки в очередь.
    last = None
    last_at = 0
    try:
        rf = Path(DJ_RES)
        if rf.is_file():
            last = json.loads(rf.read_text(encoding="utf-8", errors="replace"))
            last_at = int(rf.stat().st_mtime)
    except Exception:
        pass
    return {"title": title, "track": track, "artist": artist,
            "source": source, "listeners": listeners,
            "queueText": qtext or "(информация об очереди недоступна)",
            "lastResult": last, "lastResultAt": last_at}


_DJ_DURATION_CACHE = {}
_DJ_DURATION_LOCK = threading.Lock()

def dj_file_duration(path):
    """Длительность локального аудиофайла в секундах; 0 — если данных нет."""
    try:
        p = Path(path)
        st = p.stat()
    except OSError:
        return 0.0
    key = str(p)
    with _DJ_DURATION_LOCK:
        hit = _DJ_DURATION_CACHE.get(key)
        if hit and hit[0] == st.st_mtime_ns:
            return hit[1]
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", key],
            capture_output=True, text=True, timeout=5,
        )
        dur = float((proc.stdout or "0").strip())
    except Exception:
        dur = 0.0
    with _DJ_DURATION_LOCK:
        _DJ_DURATION_CACHE[key] = (st.st_mtime_ns, dur)
    return dur


def dj_upcoming_from_requests(req_ids, metadata_fn, current=""):
    """Reальные подготовленные треки Liquidsoap из request.all/metadata.

    Icecast trackList — это история проигранного, а не будущие треки.
    Здесь берём только запросы со статусом, отличным от done, сортируем
    по rid (порядок подготовки в Liquidsoap) и убираем текущий трек.
    """
    rows = []
    for raw_id in req_ids or []:
        rid = str(raw_id or "").strip()
        if not rid.isdigit():
            continue
        meta = ""
        try:
            meta = str(metadata_fn(rid) or "")
        except Exception:
            continue
        fn = ""
        st = ""
        title = ""
        for line in meta.splitlines():
            if line.startswith("filename="):
                fn = line.split("=", 1)[1].strip('"')
            elif line.startswith("status="):
                st = line.split("=", 1)[1].strip('"')
            elif line.startswith("title="):
                title = line.split("=", 1)[1].strip('"')
        if not fn or st == "done":
            continue
        label = clean_track_title(title or Path(fn).name)
        if not label or label == current:
            continue
        rows.append((int(rid), label))
    rows.sort(key=lambda r: r[0])
    return [title for _, title in rows[:20]]


def dj_queue():
    """Реальная очередь: подготовленные запросы Liquidsoap + состояние эфира.

    Только чтение. Никаких команд изменения очереди.
    """
    import socket as _sock
    info = {"current": "", "remaining_sec": None, "upcoming": [],
            "queue_len": 0, "listeners": 0, "stream_start": "",
            "error": ""}

    # 1) Icecast: текущий трек, слушатели, время старта, trackList
    try:
        import urllib.request
        with urllib.request.urlopen("http://127.0.0.1:8000/status-json.xsl", timeout=3) as r:
            d = json.loads(r.read().decode("utf-8"))
        src = d.get("icestats", {}).get("source")
        if isinstance(src, list):
            src = src[0] if src else None
        if isinstance(src, dict):
            info["current"] = clean_track_title(str(src.get("title") or src.get("display-title") or ""))
            info["listeners"] = int(src.get("listeners") or 0)
            info["stream_start"] = str(src.get("stream_start_iso8601") or src.get("stream_start") or "")
            # Icecast playlist.trackList — это история последних метаданных,
            # а не будущие треки. Не используем её как upcoming.
    except Exception as e:
        info["error"] = "icecast: " + str(e)[:80]

    # 2) Control socket: длина DJ-очереди, remaining, request metadata
    def sock_cmd(text):
        sk = _sock.socket(_sock.AF_UNIX, _sock.SOCK_STREAM)
        sk.settimeout(2)
        try:
            sk.connect(DJ_SOCK)
            sk.sendall((text + "\n").encode())
            time.sleep(0.25)
            out = b""
            sk.setblocking(False)
            try:
                while True:
                    b = sk.recv(65536)
                    if not b:
                        break
                    out += b
            except (BlockingIOError, ConnectionResetError):
                pass
            return out.decode("utf-8", "replace").strip()
        finally:
            sk.close()

    try:
        ans = sock_cmd("djs.length")
        first = ans.splitlines()[0] if ans else ""
        if first.isdigit():
            info["queue_len"] = int(first)
        rem = sock_cmd("output.icecast.remaining")
        rfirst = rem.splitlines()[0] if rem else ""
        try:
            info["remaining_sec"] = round(float(rfirst), 1)
        except ValueError:
            info["remaining_sec"] = None
        # Источник истины для "дальше" — подготовленные запросы Liquidsoap.
        all_ans = sock_cmd("request.all")
        ids = all_ans.splitlines()[0].split() if all_ans else []
        info["upcoming"] = dj_upcoming_from_requests(
            ids[:40],
            lambda rid: sock_cmd("request.metadata " + rid),
            current=info["current"])
    except Exception as e:
        info["error"] = (info["error"] + " | " if info["error"] else "") + "socket: " + str(e)[:80]

    # NOTE: авто-свип отключён: он менял id живого трека и pump пушил его заново.
    info["managed"] = dj_q_view()

    # Прогресс строим только по реальному файлу и оставшемуся времени потока.
    current = info["current"]
    cur_path = ""
    for it in info["managed"]:
        if clean_track_title(str(it.get("title") or "")) != current:
            continue
        cur_path = str(it.get("uri") or "")
        break
    if not cur_path:
        try:
            for x in library_items():
                if clean_track_title(Path(x["uri"]).name) == current:
                    cur_path = str(x["uri"])
                    break
        except Exception:
            cur_path = ""
    duration = dj_file_duration(cur_path) if cur_path else 0.0
    remaining = info.get("remaining_sec")
    progress = {"available": False, "percent": None,
                "duration_sec": None, "elapsed_sec": None}
    if duration > 0 and remaining is not None:
        elapsed = duration - remaining
        if 0 <= elapsed <= duration:
            progress.update({
                "available": True,
                "percent": round((elapsed / duration) * 100, 1),
                "duration_sec": round(duration, 1),
                "elapsed_sec": round(elapsed, 1),
            })
    info["progress"] = progress
    return info


def dj_request_status(rid=""):
    rid = str(rid or "").strip()
    if rid and re.fullmatch(r"[A-Za-z0-9_\-]+", rid):
        path = DJ_RES_DIR / (rid + ".json")
    else:
        path = Path(DJ_RES)
    if not path.is_file():
        return {"done": False}
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception as e:
        return {"done": True, "result": {"ok": False, "err": "не удалось прочитать ответ диспетчера: " + str(e)[:80]}}
    if not isinstance(data, dict):
        return {"done": True, "result": {"ok": False, "err": "некорректный ответ диспетчера"}}
    for key in ("title", "rel", "uri", "path", "filename", "file"):
        value = data.get(key)
        if isinstance(value, str) and value:
            if "/" in value or "\\" in value:
                value = Path(value).name
            data[key] = clean_track_title(value)
    return {"done": True, "result": data}


def dj_new_id(uid=0):
    return "r%d_%d_%s" % (int(time.time() * 1000), int(uid or 0), uuid.uuid4().hex[:4])


def dj_write_request(payload, rid):
    DJ_REQ_DIR.mkdir(parents=True, exist_ok=True)
    tmp = DJ_REQ_DIR / (rid + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.chmod(str(tmp), 0o644)
    try: shutil.chown(str(tmp), user="avoska", group="avoska")
    except Exception: pass
    os.replace(str(tmp), DJ_REQ_DIR / (rid + ".json"))


def dj_request(q, skip, uid=0):
    """Пишет заявку для dispetcher'а или шлёт skip напрямую."""
    if skip:
        try:
            Path(DJ_RES).unlink(missing_ok=True)
            rid = dj_new_id(uid)
            dj_write_request({"skip": True, "id": rid, "uid": uid}, rid)
            return {"ok": True, "id": rid, "rel": "переключаю трек…"}
        except Exception as e:
            return {"ok": False, "err": str(e)[:100]}
    q = str(q or "").strip()
    if len(q) < 2 or len(q) > 120:
        return {"ok": False, "err": "пустой или слишком длинный запрос"}
    try:
        Path(DJ_RES).unlink(missing_ok=True)
        rid = dj_new_id(uid)
        dj_write_request({"phrase": q, "id": rid, "uid": uid}, rid)
    except Exception as e:
        return {"ok": False, "err": "не могу записать заявку: " + str(e)[:80]}
    return {"ok": True, "id": rid, "rel": "принял, заявка %s" % rid}



# Публичная страница прослушивания: только плеер и текущий трек, без пароля.
def clean_track_title(name):
    s = str(name or "")
    s = re.sub(r"\.(wav|mp3|ogg|flac|m4a|webm|opus)$", "", s, flags=re.I)
    s = re.sub(r"^yt_\d{8}_\d{6}_[0-9a-f]{4}_", "", s)
    s = re.sub(r"\s*\[[A-Za-z0-9_-]{11}\]\s*$", "", s)
    return s.replace("_", " ")


# ── Текст песни: фоновый поиск и общий кэш ──────────────────────────────
# Поиск идёт в фоновом потоке и кладётся в кэш: страница не должна ждать
# сторонний API, а повторные запросы не должны ходить в сеть зря.
LYRICS_TTL = 12 * 3600            # найденный текст
LYRICS_NEG_TTL = 30 * 60          # подтверждённое «не найдено»
LYRICS_RETRY_TTL = 60             # сбой API — короткий TTL, не полчаса
LYRICS_MAX_ENTRIES = 500          # потолок размера, чтобы память не росла
LYRICS_UA = "InayaRealnostListener/1.0 (https://torsed.online/listen)"
LYRICS_CACHE = {}
LYRICS_LOCK = threading.Lock()
LYRICS_INFLIGHT = set()


def parse_track_query(raw):
    s = str(raw or "")
    s = re.sub(r"\s*[\[(](?:official\s*)?(?:video|audio|lyrics?|hd|hq|clip)\b[^\])]*[\])]\s*$", "", s, flags=re.I)
    parts = re.split(r"\s+[-—–]\s+", s, maxsplit=1)
    if len(parts) == 2 and parts[0].strip() and parts[1].strip():
        return parts[0].strip(), parts[1].strip()
    return "", s.strip()


def norm_lyrics(s):
    s = str(s or "").lower().replace("⧸", "/").replace("／", "/")
    s = re.sub(r"feat\.?\s*", "", s)
    s = re.sub(r"[^0-9a-zа-яё]+", " ", s, flags=re.I)
    return re.sub(r"\s+", " ", s).strip()


def pick_lyrics(items, artist, track):
    want_a, want_t = norm_lyrics(artist), norm_lyrics(track)
    ranked = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        plain = str(it.get("plainLyrics") or "").strip()
        synced = str(it.get("syncedLyrics") or "").strip()
        if not plain and not synced:
            continue
        a, t = norm_lyrics(it.get("artistName")), norm_lyrics(it.get("trackName"))
        score = 0
        if want_t and t == want_t: score += 4
        elif want_t and want_t in t: score += 2
        if want_a and a == want_a: score += 4
        elif want_a and want_a in a: score += 2
        # Только точное совпадение исполнителя или названия (score>=4) годится:
        # одно подстроковое совпадение (score=2) — почти наверняка чужой текст.
        if score < 4:
            continue
        text = plain
        synced_only = False
        if not text and synced:
            text = re.sub(r"\[\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?\]", "", synced)
            text = re.sub(r"^\[(?:ar|ti|al|by|offset|length|re|ve|tt?):[^\]]*\]\s*$",
                          "", text, flags=re.M | re.I)
            text = re.sub(r"\n{3,}", "\n\n", text).strip()
            synced_only = True
        ranked.append((score, it, text, synced_only))
    if not ranked:
        return None
    ranked.sort(key=lambda row: -row[0])
    score, it, text, synced_only = ranked[0]
    rid = it.get("id")
    return {"state": "ok", "text": text, "track": str(it.get("trackName") or track),
            "artist": str(it.get("artistName") or artist), "synced": synced_only,
            "source_url": ("https://lrclib.net/api/get/%s" % rid) if rid else "https://lrclib.net/"}


def _lyrics_cached(key):
    hit = LYRICS_CACHE.get(key)
    if not hit: return None
    if time.monotonic() - hit["ts"] >= hit["ttl"]: return None
    return dict(hit["value"])


def _lyrics_store(key, value, ttl):
    with LYRICS_LOCK:
        now = time.monotonic()
        expired = [k for k, v in LYRICS_CACHE.items() if now - v["ts"] >= v["ttl"]]
        for k in expired:
            LYRICS_CACHE.pop(k, None)
        while len(LYRICS_CACHE) >= LYRICS_MAX_ENTRIES:
            LYRICS_CACHE.pop(next(iter(LYRICS_CACHE)))
        LYRICS_CACHE[key] = {"ts": now, "ttl": ttl, "value": dict(value)}


def fetch_lyrics(title):
    key = norm_lyrics(title)
    if not key:
        return {"state": "none", "title": str(title or ""), "reason": "empty"}
    hit = _lyrics_cached(key)
    if hit: return hit
    artist, track = parse_track_query(title)
    if not track:
        value = {"state": "none", "title": str(title or ""), "reason": "no track"}
        _lyrics_store(key, value, LYRICS_NEG_TTL)
        return value
    import urllib.parse
    import urllib.request
    import urllib.error
    params = {"track_name": track}
    if artist: params["artist_name"] = artist
    url = "https://lrclib.net/api/search?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": LYRICS_UA})
    try:
        with urllib.request.urlopen(req, timeout=4) as r:
            items = json.loads(r.read().decode("utf-8", "replace"))
        picked = pick_lyrics(items, artist, track)
        if picked:
            picked["title"] = str(title or "")
            value, ttl = picked, LYRICS_TTL
        else:
            value = {"state": "none", "title": str(title or ""), "reason": "not found"}
            ttl = LYRICS_NEG_TTL
    except urllib.error.HTTPError as e:
        # 429/503 значат «перезвоните», а не «песни нет»: держим запись
        # считанные секунды, иначе настоящий текст пропадёт на полчаса.
        if e.code in (429, 503):
            delay = 60
            raw = e.headers.get("Retry-After") if e.headers else None
            try:
                delay = max(60, min(600, int(raw)))
            except (TypeError, ValueError):
                pass
            value = {"state": "none", "title": str(title or ""),
                     "reason": "retry after %d s" % delay}
            ttl = delay
        else:
            value = {"state": "none", "title": str(title or ""),
                     "reason": "fetch error: %s" % type(e).__name__}
            ttl = LYRICS_RETRY_TTL
    except Exception as e:
        value = {"state": "none", "title": str(title or ""), "reason": "fetch error: %s" % type(e).__name__}
        ttl = LYRICS_RETRY_TTL
    _lyrics_store(key, value, ttl)
    return dict(value)


def lyrics_snapshot(title):
    key = norm_lyrics(title)
    hit = _lyrics_cached(key) if key else None
    if hit: return hit
    return {"state": "pending", "title": str(title or "")}


def schedule_lyrics_fetch(title):
    key = norm_lyrics(title)
    if not key: return
    with LYRICS_LOCK:
        hit = _lyrics_cached(key)
        if hit or key in LYRICS_INFLIGHT: return
        LYRICS_INFLIGHT.add(key)
    def work():
        try: fetch_lyrics(title)
        finally:
            with LYRICS_LOCK: LYRICS_INFLIGHT.discard(key)
    try:
        threading.Thread(target=work, name="lyrics-" + key[:16], daemon=True).start()
    except Exception:
        # Поток не стартовал: снимаем метку, иначе ключ зависнет в INFLIGHT
        # и поиск для него больше никогда не запланируется.
        with LYRICS_LOCK:
            LYRICS_INFLIGHT.discard(key)


LIBRARY_ROOT = Path("/srv/radio/music")
# Файлбокс — второй источник. Файлы не копируем: читаем их прямо из папки.
FILEBOX_MUSIC_ROOT = Path("/home/hermes/share/Музыка")
LIBRARY_ROOTS = ((LIBRARY_ROOT, None), (FILEBOX_MUSIC_ROOT, "filebox"))
LIBRARY_EXTS = {".wav", ".mp3", ".ogg", ".flac", ".m4a", ".webm", ".opus"}
LIBRARY_CACHE = {"ts": 0.0, "items": []}
LIBRARY_LOCK = threading.Lock()


LIBRARY_SOURCES = ("folder", "filebox", "harvester", "mastered", "upload", "youtube")


def library_source(rel, root_label=None):
    if root_label == "filebox":
        return "filebox"
    low = str(rel or "").replace("\\", "/").lower()
    if low.startswith("youtube/") or low.startswith("скачанные/"):
        return "youtube"
    if low.startswith("uploads/"):
        return "upload"
    if low.startswith("flowmusic-harvester/"):
        return "harvester"
    if low.startswith("mastered/") or low.startswith("mastered_industrial/"):
        return "mastered"
    return "folder"


def library_items():
    now = time.monotonic()
    with LIBRARY_LOCK:
        if LIBRARY_CACHE["items"] and now - LIBRARY_CACHE["ts"] < 10.0:
            return list(LIBRARY_CACHE["items"])
    rows = []
    seen_inodes = set()
    try:
        for root, root_label in LIBRARY_ROOTS:
            for dirpath, _dirnames, filenames in os.walk(str(root), followlinks=True):
                for fn in filenames:
                    if Path(fn).suffix.lower() not in LIBRARY_EXTS:
                        continue
                    path = Path(dirpath) / fn
                    try:
                        st = path.stat()
                        rel = str(path.relative_to(root))
                    except (OSError, ValueError):
                        continue
                    # Один и тот же hardlink не показываем дважды из двух корней.
                    key = (st.st_dev, st.st_ino)
                    if key in seen_inodes:
                        continue
                    seen_inodes.add(key)
                    src = library_source(rel, root_label)
                    rows.append({"title": clean_track_title(fn),
                                 "rel": rel, "uri": str(path), "source": src})
    except Exception:
        pass
    rows.sort(key=lambda x: (x["title"].lower(), x["rel"].lower()))
    with LIBRARY_LOCK:
        LIBRARY_CACHE["ts"] = time.monotonic()
        LIBRARY_CACHE["items"] = rows
    return list(rows)


def library_search(q, source=None, sort=None, limit=None):
    all_items = library_items()
    counts = {name: 0 for name in LIBRARY_SOURCES}
    for x in all_items:
        src = x.get("source") or "folder"
        counts[src] = counts.get(src, 0) + 1
    needle = str(q or "").strip().lower()
    items = all_items
    if needle:
        items = [x for x in items
                 if needle in x["title"].lower() or needle in x["rel"].lower()]
    src_filter = str(source or "")
    if src_filter in LIBRARY_SOURCES:
        items = [x for x in items if (x.get("source") or "folder") == src_filter]
    order = str(sort or "title")
    if order == "source":
        rank = {name: i for i, name in enumerate(LIBRARY_SOURCES)}
        items.sort(key=lambda x: (rank.get(x.get("source") or "folder", 99),
                                  x["title"].lower(), x["rel"].lower()))
    elif order == "path":
        items.sort(key=lambda x: x["rel"].lower())
    else:
        items.sort(key=lambda x: (x["title"].lower(), x["rel"].lower()))
    # Совпадений может быть больше тысячи — отдаём порциями, чтобы пульт не
    # строил DOM на весь файлбокс. matched показывает реальное число.
    matched = len(items)
    try:
        lim = int(limit) if limit not in (None, "") else 0
    except (TypeError, ValueError):
        lim = 0
    if lim > 0:
        items = items[:lim]
    return {"total": len(all_items), "matched": matched, "items": items, "counts": counts,
            "sources": list(LIBRARY_SOURCES)}


def library_tree(path=""):
    """Постраничное содержимое одной папки медиатеки.

    Возвращает папки и аудиофайлы с размером/длительностью. Длительность
    читается локально из тега mutagen, без загрузки файла целиком.
    """
    import urllib.parse
    raw = str(path or "").replace("\\", "/").strip("/")
    roots = [(LIBRARY_ROOT, ""), (FILEBOX_MUSIC_ROOT, "filebox:")]
    target = None
    prefix = ""
    for root, pre in roots:
        if pre and raw.startswith(pre):
            target = root / raw[len(pre):]
            prefix = pre
            break
    if target is None:
        target = LIBRARY_ROOT / raw
    try:
        base = target.resolve()
    except Exception:
        base = target
    if not str(base).startswith(str(LIBRARY_ROOT)) and not str(base).startswith(str(FILEBOX_MUSIC_ROOT)):
        return {"error": "вне медиатеки", "path": raw, "parent": "", "items": []}
    parent = ""
    if pre == "filebox:":
        rest = raw[len("filebox:"):]
        if "/" in rest:
            parent = "filebox:" + rest.rsplit("/", 1)[0]
        else:
            parent = "filebox:" if rest else ""
    else:
        parent = raw.rsplit("/", 1)[0] if "/" in raw else ""
    dirs, files = [], []
    try:
        with os.scandir(str(base)) as it:
            for ent in it:
                try:
                    if ent.is_dir(follow_symlinks=True):
                        rel = ((raw + "/" if raw and not raw.endswith(":") else raw) + ent.name) if raw else ((prefix + ent.name) if prefix else ent.name)
                        dirs.append({"name": ent.name, "path": rel, "type": "dir",
                                     "duration": None, "size": None, "uri": ""})
                    elif ent.is_file() and Path(ent.name).suffix.lower() in LIBRARY_EXTS:
                        rel = ((raw + "/" if raw and not raw.endswith(":") else raw) + ent.name) if raw else ((prefix + ent.name) if prefix else ent.name)
                        st = ent.stat()
                        dur = None
                        try:
                            from mutagen import File as _MFile
                            mf = _MFile(ent.path)
                            if mf and mf.info and getattr(mf.info, "length", None):
                                dur = round(float(mf.info.length), 1)
                        except Exception:
                            dur = None
                        files.append({"name": clean_track_title(ent.name), "path": rel,
                                      "type": "file", "duration": dur, "size": st.st_size,
                                      "uri": str(ent.path), "source": library_source(rel)})
                except OSError:
                    continue
    except OSError:
        return {"error": "папка недоступна", "path": raw, "parent": "", "items": []}
    dirs.sort(key=lambda x: x["name"].lower())
    files.sort(key=lambda x: x["name"].lower())
    return {"path": raw, "parent": parent, "items": dirs + files,
            "counts": {"dirs": len(dirs), "files": len(files)}}


MAX_UPLOAD_BYTES = 100 * 1024 * 1024


def dj_library_delete(uri):
    """Удаляет трек из медиатеки. Обычные файлы — только в youtube/uploads."""
    raw = str(uri or "").strip()
    if not raw or len(raw) > 4096:
        return {"ok": False, "err": "пустой или слишком длинный путь"}
    p = Path(raw)
    if not p.is_absolute():
        return {"ok": False, "err": "нужен абсолютный путь"}
    air = Path("/srv/radio/music").resolve()
    fb = FILEBOX_MUSIC_ROOT.resolve()
    parent = p.parent.resolve()
    allowed = ((air / "youtube").resolve(), UPLOAD_DIR.resolve(),
               (fb / "Скачанные").resolve())
    if not any(parent == root or root in parent.parents for root in (air, fb)):
        return {"ok": False, "err": "путь вне медиатеки"}
    try:
        if p.is_symlink():
            p.resolve(strict=True)
            # Симлинк удаляем только из разрешённых каталогов: чужой родитель
            # запрещён, даже если цель лежит внутри медиатеки.
            if not any(parent == root or root in parent.parents for root in allowed):
                return {"ok": False, "err": "можно удалять только загрузки и youtube"}
            target = p
        else:
            target = p.resolve(strict=True)
            if not any(root == target or root in target.parents for root in allowed):
                return {"ok": False, "err": "можно удалять только загрузки и youtube"}
    except Exception as e:
        return {"ok": False, "err": "файл недоступен: " + str(e)[:80]}
    if target.suffix.lower() not in LIBRARY_DELETE_EXTS:
        return {"ok": False, "err": "разрешены только mp3, wav, ogg, flac, m4a, webm, opus"}
    try:
        target.unlink()
    except Exception as e:
        return {"ok": False, "err": "не удалось удалить: " + str(e)[:80]}
    with LIBRARY_LOCK:
        LIBRARY_CACHE["ts"] = 0.0
    return {"ok": True, "msg": "удалено: " + target.name}

UPLOAD_DIR = Path("/srv/radio/music/uploads")
UPLOAD_EXTS = {".mp3", ".wav", ".ogg", ".flac"}
LIBRARY_DELETE_EXTS = UPLOAD_EXTS | {".m4a", ".webm", ".opus"}


def dj_upload(raw, filename, enqueue):
    if not raw:
        return {"ok": False, "err": "пустой файл"}
    if len(raw) > MAX_UPLOAD_BYTES:
        return {"ok": False, "err": "файл больше 100 МБ"}
    import urllib.parse
    name = urllib.parse.unquote(str(filename or "")).strip()
    name = Path(name).name
    name = re.sub(r'[\x00-\x1f<>:"\\|?*]', "_", name).strip(" .")
    ext = Path(name).suffix.lower()
    if ext not in UPLOAD_EXTS:
        return {"ok": False, "err": "разрешены только mp3, wav, ogg, flac"}
    if not name or name in (".", ".."):
        name = "track" + ext
    base = name[:-len(ext)] if ext else name
    try:
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True, mode=0o755)
        os.chmod(str(UPLOAD_DIR), 0o755)
        target = UPLOAD_DIR / name
        i = 1
        while target.exists():
            target = UPLOAD_DIR / (base + "_" + str(i) + ext)
            i += 1
        tmp = target.with_name(target.name + ".tmp")
        with open(str(tmp), "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(str(tmp), 0o644)
        os.replace(str(tmp), str(target))
        _loud_ok, _loud_msg = normalize_audio(target)
        print("RADIO loudness: " + _loud_msg, flush=True)
        os.chmod(str(target), 0o644)
    except Exception as e:
        return {"ok": False, "err": str(e)[:120]}
    with LIBRARY_LOCK:
        LIBRARY_CACHE["ts"] = 0.0
        LIBRARY_CACHE["items"] = []
    queued = False
    if enqueue:
        try:
            queued = bool(dj_q_add(str(target)).get("ok"))
        except Exception:
            queued = False
    return {"ok": True, "title": clean_track_title(target.name),
            "uri": str(target), "queued": queued}


LISTEN_CACHE_TTL = 3.0
LISTEN_CACHE = {"ts": 0.0, "data": None}
LISTEN_HISTORY = []
LISTEN_LOCK = threading.Lock()


def _listen_socket_line(cmd):
    sk = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sk.settimeout(2)
    try:
        sk.connect(DJ_SOCK)
        sk.sendall((cmd + "\nquit\n").encode())
        buf = b""
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                chunk = sk.recv(65536)
            except socket.timeout:
                break
            if not chunk:
                break
            buf += chunk
            if b"END" in buf or buf.count(b"\n") >= 2:
                break
        text = buf.decode("utf-8", "replace").replace("\r", "")
        for line in text.splitlines():
            line = line.strip()
            try:
                return float(line)
            except ValueError:
                pass
        return None
    finally:
        sk.close()


def listen_now():
    now = time.monotonic()
    with LISTEN_LOCK:
        cached = LISTEN_CACHE["data"]
        if cached is not None and now - LISTEN_CACHE["ts"] < LISTEN_CACHE_TTL:
            return dict(cached)

    title, listeners = "", 0
    try:
        import urllib.request
        with urllib.request.urlopen("http://127.0.0.1:8000/status-json.xsl", timeout=3) as r:
            d = json.loads(r.read().decode("utf-8"))
        src = d.get("icestats", {}).get("source")
        if isinstance(src, list):
            src = src[0] if src else None
        if isinstance(src, dict):
            title = str(src.get("title") or src.get("display-title") or "")
            listeners = int(src.get("listeners") or 0)
    except Exception:
        pass

    remaining = None
    try:
        remaining = _listen_socket_line("output.icecast.remaining")
    except Exception:
        remaining = None

    up_next_raw = []
    try:
        for item in dj_q_load()["items"]:
            st = str(item.get("state") or "")
            if st not in ("pending", "handing", "handing_unknown", "playing"):
                continue
            t = clean_track_title(item.get("title") or Path(str(item.get("uri") or "")).name)
            if t:
                up_next_raw.append(t)
            if len(up_next_raw) >= 8:
                break
    except Exception:
        pass

    with LISTEN_LOCK:
        clean_title = clean_track_title(title)
        try:
            schedule_lyrics_fetch(clean_title)
        except Exception:
            pass  # текст песни необязателен — эфир важнее
        up_next = [t for t in up_next_raw if t and t != clean_title][:5]
        last = LISTEN_HISTORY[0]["title"] if LISTEN_HISTORY else ""
        if clean_title and clean_title != last:
            LISTEN_HISTORY.insert(0, {"title": clean_title, "ts": time.strftime("%H:%M")})
            del LISTEN_HISTORY[10:]
        history = []
        for h in LISTEN_HISTORY:
            if h.get("title") != clean_title:
                history.append(dict(h))
            if len(history) >= 10:
                break
        data = {"title": clean_title, "listeners": listeners,
                "remaining_sec": remaining, "up_next": up_next,
                "history": history, "lyrics": lyrics_snapshot(clean_title)}
        LISTEN_CACHE["ts"] = time.monotonic()
        LISTEN_CACHE["data"] = data
        return dict(data)


LISTEN_PAGE = r"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Радио ИнаяРеальность — слушать</title>
<link rel="icon" href="/favicon.svg" type="image/svg">
<style>
__UI_TOKENS__
:root{color-scheme:dark;--bg:#0d1117;--card:#161b22;--txt:#e6edf3;--dim:#b9c2cd;--acc:#58a6ff;--ok:#3fb950;--border:#3a444f}
*{box-sizing:border-box}
body{margin:0;padding:28px 16px;background:var(--bg);color:var(--txt);font:16px/1.6 system-ui,-apple-system,sans-serif}
.wrap{max-width:720px;margin:0 auto;min-height:calc(100vh - 56px);display:flex;flex-direction:column;justify-content:flex-start;justify-content:safe center}
.head{text-align:center;margin-bottom:22px}
h1{font-size:25px;margin:0 0 4px}
.sub{color:var(--dim);font-size:14px}
.card{background:var(--card);border:1px solid var(--border);border-radius:14px;padding:20px;margin:18px 0}
.now{text-align:center;padding:24px 20px}
.badges{display:flex;justify-content:center;gap:8px;flex-wrap:wrap;margin-bottom:12px}
.chip{border:1px solid var(--border);border-radius:999px;padding:3px 10px;font-size:12px;color:var(--dim)}
.live{color:var(--ok);border-color:var(--ok)}
.title{font-size:25px;font-weight:650;min-height:30px;word-break:break-word}
.timer{font-variant-numeric:tabular-nums;color:var(--txt);font-size:19px;font-weight:550;margin-top:8px}
.hint{color:var(--dim);font-size:13px;margin-top:6px}
details.lyrics{margin-top:14px;border-top:1px solid var(--border);padding-top:12px}
details.lyrics summary{cursor:pointer;color:var(--acc);font-size:14px}
.lyrics-text{max-height:45vh;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere;font-size:15px;line-height:1.55;padding:12px;background:var(--bg);border-radius:10px;margin-top:10px}
audio{width:100%}
.stream{display:inline-flex;align-items:center;min-height:24px;margin-top:12px;color:var(--acc);font-size:14px;text-decoration:underline;text-underline-offset:3px}
.stream:hover{color:#8cc4ff}
.section h2{font-size:13px;margin:0 0 12px;color:var(--dim);font-weight:600;text-transform:uppercase;letter-spacing:.06em}
ul{list-style:none;margin:0;padding:0}
li{display:flex;gap:10px;padding:7px 0;border-bottom:1px solid var(--border);font-size:14px}
li:last-child{border-bottom:0}
.n{color:var(--dim);min-width:22px;font-variant-numeric:tabular-nums}
.t{flex:1;word-break:break-word}
.dim{color:var(--dim)}
@media(max-width:520px){body{padding:18px 12px}.card{padding:16px}.title{font-size:18px}.timer{font-size:24px}}
</style></head><body><div class="wrap">
<div class="head"><h1>Радио ИнаяРеальность</h1><div class="sub">эфир talk.grodno.by</div></div>

<div class="card now">
 <div class="badges"><span class="chip live" id="live" role="status" aria-live="polite">LIVE</span><span class="chip" id="listeners">слушателей: —</span></div>
 <div class="title" id="title" role="status" aria-live="polite">загрузка…</div>
 <div class="timer" id="timer">--:--</div>
 <div class="hint" id="timerHint">до конца трека</div>
</div>

<div class="card"><audio id="audio" controls preload="none" src="/radio" aria-label="Поток радио"></audio>
 <a class="stream" href="/radio">прямая ссылка на поток ↗</a>
 <div class="hint" style="margin-top:8px">Живой эфир: нажми ▶, чтобы слушать. Перемотка недоступна — 0:00 в плеере не означает, что эфир остановлен.</div>
</div>

<details class="lyrics" id="lyricsBlock" hidden><summary id="lyricsSummary">Текст песни</summary><div class="lyrics-text" id="lyricsText"></div><div class="hint" id="lyricsHint"></div></details>

<div class="card section" id="upBlock" hidden>
 <h2>Дальше в очереди</h2><ul id="upList"></ul>
</div>

<div class="card section" id="histBlock" hidden>
 <h2>Недавно в эфире</h2><ul id="histList"></ul>
</div>

<script>
(function(){
 var lastTitle="", deadline=0, lastStatus=null;
 var $=function(id){return document.getElementById(id)};
 function fmt(sec){
  if(sec===null||!isFinite(sec)||sec<0) return "--:--";
  var s=Math.max(0,Math.floor(sec));
  return String(Math.floor(s/60)).padStart(2,"0")+":"+String(s%60).padStart(2,"0");
 }
 function esc(s){var d=document.createElement("div");d.textContent=s||"";return d.innerHTML}
 function setMedia(title){
  if(!("mediaSession" in navigator)||typeof MediaMetadata==="undefined") return;
  try{
   navigator.mediaSession.metadata=new MediaMetadata({
    title:title||"Радио ИнаяРеальность",artist:"Радио ИнаяРеальность",album:"talk.grodno.by"
   });
   navigator.mediaSession.playbackState="playing";
  }catch(e){}
 }
 function fillList(el,items){
  el.innerHTML=items.map(function(t,i){
   return '<li><span class="n">'+(i+1)+'</span><span class="t">'+esc(t)+'</span></li>';
  }).join("");
 }
 function paintLyrics(l){
  var b=$("lyricsBlock");
  var text=l&&String(l.text||"");
  b.hidden=!text;
  if(!text)return;
  $("lyricsSummary").textContent="Текст песни"+(l.track?" · "+l.track:"");
  $("lyricsText").textContent=text;
  var h=$("lyricsHint");
  h.textContent="";
  if(l.source_url){
   var a=document.createElement("a");
   a.href=l.source_url;
   a.textContent="источник: LRCLIB ↗";
   a.target="_blank";
   a.rel="noopener";
   h.appendChild(a);
  }
 }
 function paint(st){
  var title=String(st.title||"").trim();
  $("title").textContent=title||"эфир идёт";
  var lc=Number(st.listeners)||0;
 $("listeners").textContent=lc===1?"1 слушатель":lc+" слушателей";
  $("live").textContent=title?"LIVE":"OFF AIR";
  $("live").style.color=title?"var(--ok)":"var(--dim)";
  if(title&&title!==lastTitle){lastTitle=title;setMedia(title)}
  var rem=st.remaining_sec;
  deadline=(typeof rem==="number"&&isFinite(rem))?Date.now()+rem*1000:0;
  $("timerHint").textContent=deadline?"до конца трека":"потоковый эфир";
  var up=Array.isArray(st.up_next)?st.up_next:[];
  $("upBlock").hidden=up.length===0;
  if(up.length) fillList($("upList"),up.slice(0,5));
  var hist=Array.isArray(st.history)?st.history:[];
  $("histBlock").hidden=hist.length===0;
  if(hist.length) fillList($("histList"),hist.map(function(h){return typeof h==="string"?h:(h&&h.title)||""}).filter(Boolean).slice(0,10));
  paintLyrics(st.lyrics);
  lastStatus=st;
 }
 function tick(){
  if(!deadline){$("timer").textContent="--:--";return}
  $("timer").textContent=fmt((deadline-Date.now())/1000);
 }
 function poll(){
  fetch("/api/listen/now").then(function(r){return r.json()}).then(paint)
   .catch(function(){$("live").textContent="OFF AIR";$("live").style.color="var(--dim)"});
 }
 $("audio").addEventListener("play",function(){setMedia(lastTitle)});
 setInterval(tick,250);
 setInterval(poll,6000);
 poll();
})();
</script></div></body></html>
"""
LISTEN_PAGE = LISTEN_PAGE.replace("__UI_TOKENS__", UI_TOKENS_DARK_ALL)


class Handler(BaseHTTPRequestHandler):
    def _authed(self):
        """/api/status отдаёт карту сервера: какие сервисы живы, сколько
        памяти и диска. Это разведка цели — закрываем тем же Basic, что и
        остальные сервисы."""
        if not STATUS_PASSWORD:
            # fail-closed: без пароля в окружении страница и API закрыты,
            # иначе утечка env-файла открывала /bot и POST-правку персоны всем
            return False
        h = self.headers.get("Authorization", "")
        if not h.startswith("Basic "):
            return False
        try:
            user, _, pw = base64.b64decode(h[6:]).decode().partition(":")
        except Exception:  # noqa: BLE001
            return False
        # compare_digest по str падает с TypeError на не-ASCII пароле
        # (кириллица → 500 вместо 401). Сравниваем байты: constant-time
        # и без исключений на любом вводе.
        try:
            return (hmac.compare_digest(pw.encode("utf-8"),
                                        STATUS_PASSWORD.encode("utf-8"))
                    and hmac.compare_digest(user.encode("utf-8"),
                                            STATUS_USER.encode("utf-8")))
        except (AttributeError, UnicodeError):
            return False

    def _send_icon(self):
        if not ICON:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/svg+xml")
        self.send_header("Content-Length", str(len(ICON)))
        self.send_header("Cache-Control", "max-age=86400")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(ICON)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_page(self, head_only=False, page=PAGE):
        body = page.replace("{{CARDS}}", CARD_BLOCK).replace("{{INFRA}}", INFRA_BLOCK).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        # без no-store браузер держал старую версию страницы часами:
        # пользователь видел прежний интерфейс и решал, что «не работает»
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        if not head_only:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # клиент закрыл вкладку — это не поломка

    def do_OPTIONS(self):
        # Предполётный запрос нужен только если чат добавит свои заголовки.
        path = self.path.split("?", 1)[0]
        if path != "/api/listen/now":
            self.send_response(501); self.send_header("Content-Length", "0")
            self.send_header("Connection", "close"); self.end_headers()
            return
        origin = self.headers.get("Origin", "")
        allow = "https://talk.grodno.by" if origin == "https://talk.grodno.by" else None
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.send_header("Vary", "Origin")
        if allow:
            self.send_header("Access-Control-Allow-Origin", allow)
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Connection", "close"); self.end_headers()

    def _send_json(self, payload, code=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_avatar(self, head_only=False):
        # /avoska.jpg — публичный маршрут без Basic-auth (см. AVATAR_JPG):
        # чат фетчит картинку из сообщения бота без пароля
        try:
            with open(AVATAR_JPG, "rb") as f:
                data = f.read()
        except OSError:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=604800")
        self.end_headers()
        if not head_only:
            self.wfile.write(data)

    def _send_profile_photo(self, uid, head_only=False):
        """Фото профиля участника из share/avoska-profiles/<uid>/…;
        актуальное имя файла берём из talk_profiles.json (пишет watcher).
        Путь из записи валидируем: только <uid>/<ЧЧММСС>-photo.<ext>."""
        rel = ""
        try:
            with open(os.path.join(BOT_DIR, "talk_profiles.json"),
                      encoding="utf-8", errors="replace") as f:
                prof = json.load(f)
            rel = str((prof.get(uid) or {}).get("photo") or "")
        except (OSError, ValueError):
            rel = ""
        ctype = "image/jpeg"
        if rel.endswith(".png"):
            ctype = "image/png"
        elif rel.endswith(".gif"):
            ctype = "image/gif"
        elif rel.endswith(".webp"):
            ctype = "image/webp"
        data = b""
        if re.fullmatch(r"\d+/\d{6}-photo\.(?:jpe?g|png|gif|webp)", rel):
            try:
                with open(os.path.join(PROFILES_SHARE_DIR, rel), "rb") as f:
                    data = f.read()
            except OSError:
                data = b""
        if not data:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        # файл неизменяем (новая версия = новое имя), но json мог обновиться
        self.send_header("Cache-Control", "max-age=600")
        self.end_headers()
        if not head_only:
            self.wfile.write(data)

    def do_GET(self):
        import urllib.parse
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/radio/control":
            if self.client_address[0] not in ("127.0.0.1", "::1"):
                self.send_response(403); self.send_header("Content-Length", "0")
                self.send_header("Connection", "close"); self.end_headers()
                return
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            cmd = str((q.get("cmd") or [""])[0])
            res = dj_control(cmd)
            body = json.dumps(res, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close"); self.end_headers()
            self.wfile.write(body)
            return
        # Эфир из чата: только локальный вызов вотчера. nginx всегда ставит
        # X-Real-IP, поэтому внешний запрос через прокси сюда не попадёт.
        if path == "/api/radio/air":
            if (self.client_address[0] not in ("127.0.0.1", "::1") or
                    self.headers.get("X-Real-IP")):
                self.send_response(403); self.send_header("Content-Length", "0")
                self.send_header("Connection", "close"); self.end_headers()
                return
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            cmd = str((q.get("cmd") or [""])[0])
            if cmd not in ("on", "off"):
                res = {"ok": False, "err": "неизвестная команда эфира"}
            else:
                res = dj_air_control(cmd)
            body = json.dumps(res, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close"); self.end_headers()
            self.wfile.write(body)
            return
        # Локальный пульт управления приёмом публичных заявок: только с
        # петли и без X-Real-IP (nginx всегда его ставит), как /api/radio/air.
        if path == "/api/radio/requests":
            if (self.client_address[0] not in ("127.0.0.1", "::1") or
                    self.headers.get("X-Real-IP")):
                self.send_response(403); self.send_header("Content-Length", "0")
                self.send_header("Connection", "close"); self.end_headers()
                return
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            cmd = str((q.get("cmd") or [""])[0])
            if cmd == "status":
                res = {"ok": True, "enabled": dj_public_requests_enabled()}
            elif cmd == "on":
                dj_public_requests_set(True)
                res = {"ok": True, "msg": "приём публичных заявок включён"}
            elif cmd == "off":
                dj_public_requests_set(False)
                res = {"ok": True, "msg": "приём публичных заявок выключен"}
            else:
                res = {"ok": False, "err": "неизвестная команда заявок"}
            body = json.dumps(res, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close"); self.end_headers()
            self.wfile.write(body)
            return
        if path == "/avoska.jpg":
            return self._send_avatar()
        m = re.fullmatch(r"/avoska-profile/(\d+)\.jpg", path)
        if m:
            if not self._authed():
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            return self._send_profile_photo(m.group(1))
        # /rainbow — публичный конвертер BBCode-расцветок для чата (секретов
        # на странице нет; пароль не просим, чтобы работал и с телефона)
        if path == "/rainbow":
            return self._send_page(page=RAINBOW_PAGE)
        if path in ("/", "/index.html"):
            if not self._authed():
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="home"')
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            return self._send_page()
        if path == "/listen":
            return self._send_page(page=LISTEN_PAGE)
        if path == "/bot":
            if not self._authed():
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="home"')
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            return self._send_page(page=BOT_PAGE)
        if path == "/dj":
            if not self._authed():
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="home"')
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            return self._send_page(page=DJ_PAGE)
        if path == "/api/bot":
            if not self._authed():
                self.send_response(401)
                # как у /api/status: без WWW-Authenticate, чтобы браузер
                # не выкидывал диалог пароля над уже открытой страницей
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            try:
                return self._send_json(bot_stats())
            except Exception as e:
                # раньше исключение просто рвало соединение (curl видел
                # http=000, страница оставалась пустой) — теперь отдаём
                # понятный ответ, чтобы сбой был виден сразу
                return self._send_json({"error": str(e)[:200]}, code=500)
        if path == "/api/bot/models":
            if not self._authed():
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            prov = urllib.parse.parse_qs(urllib.parse.urlparse(
                self.path).query).get("provider", ["hermes"])[0][:16]
            lst = provider_models(prov)
            return self._send_json({
                "ok": (lst is not None),
                "provider": prov,
                "default": agent_default_model() if prov == "hermes" else "",
                "models": lst or [],
                "err": None if lst is not None else
                "список моделей недоступен"})
        if path == "/api/listen/now":
            st = listen_now()
            body = json.dumps(st, ensure_ascii=False).encode("utf-8")
            origin = self.headers.get("Origin", "")
            # Разрешаем только страницу чата: остальные домены не получают CORS.
            allow = ("https://talk.grodno.by" if origin == "https://talk.grodno.by" else None)
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Vary", "Origin")
            if allow:
                self.send_header("Access-Control-Allow-Origin", allow)
                self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Connection", "close"); self.end_headers()
            self.wfile.write(body); return
        if path == "/api/dj/queue":
            if not self._authed():
                self.send_response(401); self.send_header("Content-Length", "0")
                self.send_header("Connection", "close"); self.end_headers(); return
            body = json.dumps(dj_queue(), ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close"); self.end_headers()
            self.wfile.write(body); return
        if path == "/api/dj/library":
            if not self._authed():
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="home"')
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close"); self.end_headers(); return
            import urllib.parse
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            q = query.get("q", [""])[0]
            source = query.get("source", [""])[0]
            sort = query.get("sort", [""])[0]
            limit = query.get("limit", [""])[0]
            return self._send_json(library_search(q, source=source, sort=sort, limit=limit))
        if path == "/api/dj/library/tree":
            if not self._authed():
                self.send_response(401); self.send_header("Content-Length", "0")
                self.send_header("Connection", "close"); self.end_headers(); return
            import urllib.parse
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            fp = query.get("path", [""])[0]
            return self._send_json(library_tree(fp))
        if path == "/api/dj/request/status":
            if not self._authed():
                self.send_response(401); self.send_header("Content-Length", "0")
                self.send_header("Connection", "close"); self.end_headers(); return
            import urllib.parse
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            rid = query.get("id", [""])[0]
            return self._send_json(dj_request_status(rid))
        if path == "/api/dj/bot-status":
            if not self._authed():
                self.send_response(401); self.send_header("Content-Length", "0")
                self.send_header("Connection", "close"); self.end_headers(); return
            return self._send_json(dj_bot_status())
        if path == "/api/dj/diagnostics":
            if not self._authed():
                self.send_response(401); self.send_header("Content-Length", "0")
                self.send_header("Connection", "close"); self.end_headers(); return
            return self._send_json(dj_diagnostics())
        if path == "/api/dj/control":
            if not self._authed():
                self.send_response(401); self.send_header("Content-Length", "0")
                self.send_header("Connection", "close"); self.end_headers(); return
            return self._send_json(dj_control_state())
        if path == "/api/dj/status":
            if not self._authed():
                self.send_response(401); self.send_header("Content-Length", "0")
                self.send_header("Connection", "close"); self.end_headers(); return
            body = json.dumps(dj_status(), ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close"); self.end_headers()
            self.wfile.write(body); return
        if path == "/api/status":
            if not self._authed():
                self.send_response(401)
                # Без WWW-Authenticate: иначе браузер поверх домашней страницы
                # выкидывает парольный диалог, а отмена диалога оставляла
                # точки пульсирующими вечно. 401 без этого заголовка доходит
                # до JS как обычный ответ — рисуем «🔒 статус скрыт».
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            st = get_status()
            services = [
                {"key": key, "name": name, "port": port,
                 "up": bool(st.get(key))}
                for port, key, name in SERVICES
            ]
            # Авоська живёт не на порту, а процессами chromium+node —
            # точка для её карточки красится из того же /api/status.
            services.append({"key": "avoska", "name": "Авоська",
                             "port": 9222, "up": bool(st.get("_avoska"))})
            services.append({"key": "hermes", "name": "Hermes",
                             "port": 0, "up": bool(st.get("_hermes"))})
            return self._send_json({
                "services": services,
                **sys_stats(),
            })
        # Раньше на любой путь отдавалась главная: и на /favicon.ico, и на
        # опечатку. Браузер тянул всю страницу ради иконки, а ошибочный
        # адрес молча выглядел как рабочий.
        if path in ("/favicon.ico", "/favicon.svg"):
            return self._send_icon()
        self.send_response(404)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", "9")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(b"not found")

    def do_POST(self):
        """/api/bot/cmd и /api/bot/persona: команды Авоськи (вкл/выкл/пауза)
        и правка тхта персоны. CSFR защиты: браузер сам прикладывает Basic
        к любому запросу в том же protection space — чужая страница могла бы
        POST'нуть команду. Простой форме кастомный заголовок не поставить →
        требуем X-Requested-With."""
        import urllib.parse
        path = urllib.parse.urlparse(self.path).path
        if path not in ("/api/bot/cmd", "/api/bot/persona",
                        "/api/bot/model", "/api/bot/chat",
                        "/api/bot/profile-refresh", "/api/bot/say",
                        "/api/bot/dry", "/api/bot/statssay",
                        "/api/bot/ambient", "/api/bot/ambience",
                        "/api/bot/memory", "/api/bot/mood",
                        "/api/bot/feedback", "/api/bot/proactive",
                        "/api/bot/proactive-block", "/api/dj/request",
                        "/api/dj/queue/add", "/api/dj/queue/remove",
                        "/api/dj/queue/move", "/api/dj/upload", "/api/dj/control", "/api/dj/library/delete", "/api/dj/air", "/api/dj/trusted", "/api/dj/requests"):
            self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", "9")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                self.wfile.write(b"not found")
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if self.headers.get("X-Requested-With") != "fetch":
            self.send_response(400)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return
        if not self._authed():
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return
        if path == "/api/dj/upload":
            try:
                size = int(self.headers.get("Content-Length", "0"))
            except Exception:
                size = 0
            if size <= 0 or size > MAX_UPLOAD_BYTES:
                return self._send_json({"ok": False, "err": "размер файла должен быть от 1 байта до 100 МБ"}, 413)
            raw = self.rfile.read(size)
            if len(raw) != size:
                return self._send_json({"ok": False, "err": "неполное тело запроса"}, 400)
            fname = self.headers.get("X-Filename", "")
            enqueue = str(self.headers.get("X-Enqueue", "")) == "1"
            return self._send_json(dj_upload(raw, fname, enqueue))
        if path == "/api/dj/request":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(min(n, 4096)).decode("utf-8", "replace")
                data = json.loads(raw or "{}")
                res = dj_request(data.get("q", ""), bool(data.get("skip")))
            except Exception as e:
                res = {"ok": False, "err": str(e)[:100]}
            body = json.dumps(res, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close"); self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/dj/requests":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(min(n, 4096)).decode("utf-8", "replace")
                data = json.loads(raw or "{}")
                cmd = str(data.get("cmd", "")).strip()
                if cmd == "on":
                    dj_public_requests_set(True)
                    res = {"ok": True, "msg": "приём публичных заявок включён"}
                elif cmd == "off":
                    dj_public_requests_set(False)
                    res = {"ok": True, "msg": "приём публичных заявок выключен"}
                elif cmd == "status":
                    res = {"ok": True, "enabled": dj_public_requests_enabled()}
                else:
                    res = {"ok": False, "err": "неизвестная команда заявок"}
            except Exception as e:
                res = {"ok": False, "err": str(e)[:120]}
            body = json.dumps(res, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close"); self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/dj/trusted":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(min(n, 4096)).decode("utf-8", "replace")
                data = json.loads(raw or "{}")
                res = dj_trusted_toggle(data.get("uid", ""))
            except Exception as e:
                res = {"ok": False, "err": str(e)[:120]}
            body = json.dumps(res, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close"); self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/dj/control":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(min(n, 4096)).decode("utf-8", "replace")
                data = json.loads(raw or "{}")
                res = dj_control(data.get("cmd", ""))
            except Exception as e:
                res = {"ok": False, "err": str(e)[:120]}
            body = json.dumps(res, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close"); self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/dj/air":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(min(n, 4096)).decode("utf-8", "replace")
                data = json.loads(raw or "{}")
                res = dj_air_control(data.get("cmd", ""))
            except Exception as e:
                res = {"ok": False, "err": str(e)[:120]}
            body = json.dumps(res, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close"); self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/dj/library/delete":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(min(n, 8192)).decode("utf-8", "replace")
                data = json.loads(raw or "{}")
                res = dj_library_delete(data.get("uri", ""))
            except Exception as e:
                res = {"ok": False, "err": str(e)[:120]}
            body = json.dumps(res, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close"); self.end_headers()
            self.wfile.write(body)
            return
        if path in ("/api/dj/queue/add", "/api/dj/queue/remove", "/api/dj/queue/move"):
            try:
                n = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(min(n, 8192)).decode("utf-8", "replace")
                data = json.loads(raw or "{}")
                if path == "/api/dj/queue/add":
                    res = dj_q_add(data.get("uri", ""),
                                   request_id=data.get("request_id", ""),
                                   source=data.get("source") or self.client_address[0])
                elif path == "/api/dj/queue/remove":
                    res = dj_q_remove(data.get("id", ""))
                else:
                    direction = str(data.get("direction", ""))
                    if direction not in ("up", "down"):
                        res = {"ok": False, "err": "направление up или down"}
                    else:
                        res = dj_q_move(data.get("id", ""), direction)
            except Exception as e:
                res = {"ok": False, "err": str(e)[:120]}
            body = json.dumps(res, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close"); self.end_headers()
            self.wfile.write(body)
            return
        # Тело приходит urlencoded: кириллица в encodeURIComponent раздувается
        # до 6 байт на символ. Персона ~4.7k символов = ~25k байт, а старый
        # кап был 16384 — тело обрезалось посреди %XX, parse_qs выдавал текст
        # с хвостом «%2», и пульт показывал «сохранил», хотя файл был битым.
        # Держим запас на максимум 10000 символов × 6 байт и не обрезаем
        # молча: при превышении лимита — явная ошибка, файл не трогаем.
        cap = 65536 if path in ("/api/bot/persona", "/api/bot/ambience") \
            else 256
        try:
            declared = int(self.headers.get("Content-Length", "0") or 0)
        except (OSError, ValueError):
            declared = 0
        if declared < 0 or declared > cap:
            self._send_json({"ok": False, "msg":
                             "слишком большой запрос: %d байт при лимите %d — "
                             "сократи текст" % (declared, cap)}, 400)
            return
        try:
            raw = self.rfile.read(declared)
            if len(raw) != declared:
                raise OSError("short read")
            body = raw.decode("utf-8")
        except (OSError, ValueError, UnicodeDecodeError):
            self._send_json({"ok": False,
                             "msg": "не удалось прочитать запрос"}, 400)
            return
        if path == "/api/bot/persona":
            text = urllib.parse.parse_qs(
                body, keep_blank_values=True).get("persona", [""])[0]
            ok, msg, saved = bot_persona_save(text)
            self._send_json(
                {"ok": ok, "msg": msg, "persona": saved})
            return
        if path == "/api/bot/chat":
            cmd = (urllib.parse.parse_qs(body).get("cmd", [""])[0]
                   [:16].strip().lower())
            ok, msg = bot_chat_auth(cmd)
            _bot_cache["ts"] = 0.0
            self._send_json({"ok": ok, "msg": msg,
                             "chat": bot_chat_state()})
            return
        if path == "/api/bot/profile-refresh":
            uid = (urllib.parse.parse_qs(body).get("uid", [""])[0]
                   [:16].strip())
            ok, msg = bot_profile_refresh(uid)
            self._send_json({"ok": ok, "msg": msg})
            return
        if path == "/api/bot/say":
            ok, msg = bot_say()
            self._send_json({"ok": ok, "msg": msg})
            return
        if path == "/api/bot/dry":
            form = urllib.parse.parse_qs(body)
            ok, msg = bot_dry_run(form.get("text", [""])[0],
                                  form.get("nick", [""])[0])
            self._send_json({"ok": ok, "msg": msg})
            return
        if path == "/api/bot/statssay":
            form = urllib.parse.parse_qs(body)
            ok, msg = bot_statssay(form.get("want", [""])[0])
            self._send_json({"ok": ok, "msg": msg})
            return
        if path == "/api/bot/ambient":
            args = urllib.parse.parse_qs(body)
            ok, msg = bot_ambient_save(args)
            self._send_json({"ok": ok, "msg": msg})
            return
        if path == "/api/bot/memory":
            form = urllib.parse.parse_qs(body)
            ok, msg = bot_memory_delete(
                form.get("uid", [""])[0], form.get("text", [""])[0],
                clear=form.get("clear", [""])[0] == "1")
            self._send_json({"ok": ok, "msg": msg})
            return
        if path == "/api/bot/mood":
            form = urllib.parse.parse_qs(body)
            ok, msg = bot_mood_set(
                form.get("mode", [""])[0], form.get("key", [""])[0],
                form.get("hours", ["4"])[0])
            self._send_json({"ok": ok, "msg": msg, "mood": bot_mood_state()})
            return
        if path == "/api/bot/feedback":
            form = urllib.parse.parse_qs(body)
            ok, msg = bot_feedback_decide(
                form.get("key", [""])[0], form.get("decision", [""])[0])
            self._send_json({"ok": ok, "msg": msg,
                             "feedback": bot_feedback_list()})
            return
        if path == "/api/bot/proactive":
            form = urllib.parse.parse_qs(body)
            ok, msg = bot_proactive_set(form)
            self._send_json({"ok": ok, "msg": msg,
                             "proactive": bot_proactive_get()})
            return
        if path == "/api/bot/proactive-block":
            form = urllib.parse.parse_qs(body)
            ok, msg = bot_proactive_unblock(form.get("nick", [""])[0])
            self._send_json({"ok": ok, "msg": msg,
                             "proactive_block": bot_proactive_blocks()})
            return
        if path == "/api/bot/ambience":
            text = urllib.parse.parse_qs(
                body, keep_blank_values=True).get("text", [""])[0]
            ok, msg, saved = bot_ambience_save(text)
            self._send_json({"ok": ok, "msg": msg, "ambience": saved})
            return
        if path == "/api/bot/model":
            form = urllib.parse.parse_qs(body)
            mode = form.get("mode", [""])[0][:16].strip().lower()
            model = form.get("model", [""])[0][:128].strip()
            ok, msg = bot_model_save(mode, model)
            resp = {"ok": ok, "msg": msg}
            if ok:
                resp["llm"] = {"mode": "hermes" if mode == "cli" else mode,
                               "model": model if mode != "hermes" else "",
                               "default": agent_default_model()}
            return self._send_json(resp)
        cmd = (urllib.parse.parse_qs(body).get("cmd", [""])[0]
               [:32].strip().lower())
        ok, msg = bot_cmd(cmd)
        # чтобы страница после команды сразу увидела новое состояние,
        # не ждём остатка 25-секундного кэша
        _bot_cache["ts"] = 0.0
        self._send_json({"ok": ok, "msg": msg})

    def do_HEAD(self):
        import urllib.parse
        path = urllib.parse.urlparse(self.path).path
        if path == "/avoska.jpg":
            return self._send_avatar(head_only=True)
        m = re.fullmatch(r"/avoska-profile/(\d+)\.jpg", path)
        if m:
            if not self._authed():
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            return self._send_profile_photo(m.group(1), head_only=True)
        if path == "/rainbow":
            return self._send_page(head_only=True, page=RAINBOW_PAGE)
        # Раньше do_HEAD отдавал защищённые страницы без проверки пароля:
        # в отличие от do_GET, здесь не было _authed(). HEAD не отдаёт тело,
        # но по коду ответа и заголовкам всё равно видно, что страница
        # существует и какая она — а /bot показывает состояние бота.
        if path in ("/", "/index.html", "/bot"):
            if not self._authed():
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="home"')
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            if path == "/bot":
                return self._send_page(head_only=True, page=BOT_PAGE)
            if path == "/dj":
                return self._send_page(head_only=True, page=DJ_PAGE)
            return self._send_page(head_only=True)
        if path in ("/favicon.ico", "/favicon.svg"):
            return self._send_icon()
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8090)
    args = ap.parse_args()
    print(f"home page on {args.host}:{args.port}")
    if _early_sock is not None:
        # Порт уже слушает (открыли в самом начале модуля) — сервер
        # поднимаем на том же сокете: повторный bind дал бы EADDRINUSE.
        srv = ThreadingHTTPServer((args.host, args.port), Handler,
                                  bind_and_activate=False)
        srv.socket.close()              # сокет, который создал HTTPServer
        srv.socket = _early_sock
        srv.server_address = _early_sock.getsockname()
        srv.server_name = socket.getfqdn(args.host)
        srv.server_port = srv.server_address[1]
        srv.request_queue_size = 128
        srv.server_activate()
    else:
        srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.serve_forever()
