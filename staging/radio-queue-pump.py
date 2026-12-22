#!/usr/bin/env python3
# Продовый владелец файла: root:liquidsoap, режим 0750 (см. DEPLOYMENT ниже).
"""Oneshot pump for the managed DJ queue (isolated test copy).

DEPLOYMENT / owner+mode (документация; скрипт сам права не меняет):
    chown root:liquidsoap /usr/local/sbin/radio-queue-pump.py
    chmod 0750           /usr/local/sbin/radio-queue-pump.py
    # каталог статуса тоже root:liquidsoap 0750

Гарантии pump:
  * pump — единственный владелец порядка и depth-1; за тик максимум один
    новый claim, сразу exit. YouTube НЕ ждёт воспроизведения: ACK фидера
    это уже конец тика.
  * item.kind == 'file'    -> старый путь djs.push_named + журнал
                              PUSH/ACCEPTED/PLAY и контроль таймаута.
    item.kind == 'youtube' -> stream_id генерируется pump ДО POST /enqueue,
                              пишется в item, вызов фидера, ACK -> handing.
  * Итог youtube-заявки НИКОГДА не определяется одним лишь state='playing':
    reconcile_stream() читает START/END/SKIP из <stream_id>.jsonl и опрашивает
    GET /status?stream_id=... до проверки depth-1.
  * Ручные позиции пульта, затем DJ-заявки и круг слушателей.
    Файлы и потоки делят одну очередь.
  * Сеть (GET/POST/UNIX-socket) НИКОГДА не вызывается под flock: под локом
    только чтение/запись queue.json и планирование решений.

Env overrides для тестов:
    BASE, SOCK, LOG, STREAM_EVENT_DIR (alias HYBRID_EVENT_DIR),
    FEEDER_URL, FEEDER_STATUS_URL, RECOVERY_SEC, SOCKET_PAUSE, FEEDER_TIMEOUT,
    RADIO_RES_DIR (каталог одноразовых playback-результатов).
"""
import os, sys, json, time, uuid, socket, fcntl, re
import subprocess
import urllib.request, urllib.parse, urllib.error
from pathlib import Path

import radio_order

BASE = Path(os.environ.get("BASE") or "/var/lib/avoska/radio_dj")
QUEUE = BASE / "queue.json"
LOCK = BASE / "queue.lock"
JOURNAL = BASE / "journal"
ENABLED_FILE = BASE / "enabled"
RESET_FILE = BASE / "journal_reset"
SOCK = Path(os.environ.get("SOCK") or "/srv/radio/tmp/liquidsoap.sock")
LOG = Path(os.environ.get("LOG") or "/var/log/radio-queue-pump.log")
# Куда писать одноразовые playback-результаты env-переопределение RADIO_RES_DIR.
RES_DIR = Path(os.environ.get("RADIO_RES_DIR") or "/var/lib/avoska/radio_results")
STREAM_EVENT_DIR = Path(
    os.environ.get("STREAM_EVENT_DIR")
    or os.environ.get("HYBRID_EVENT_DIR")
    or str(BASE / "stream_events")
)
FEEDER_URL = os.environ.get("FEEDER_URL") or "http://127.0.0.1:18110/enqueue"
FEEDER_STATUS_URL = os.environ.get("FEEDER_STATUS_URL") or "http://127.0.0.1:18110/status"
FEEDER_TIMEOUT = float(os.environ.get("FEEDER_TIMEOUT") or "3")
SOCKET_TIMEOUT = 3.0
SOCKET_PAUSE = float(os.environ.get("SOCKET_PAUSE") or "0.3")
ACTIVE = {"claiming", "handing", "handing_unknown", "playing"}
RECOVERY_SEC = float(os.environ.get("RECOVERY_SEC") or "30")
# Одна initial enqueue + максимум один автоматический retry до START.
MAX_STREAM_ATTEMPTS = 2

# Реальный словарь состояний фидера. Терминальные: done/error (и absent в
# /status). Никакого самодельного 'active'/'absent' как исхода заявки.
STATUS_ACTIVE = {"queued", "resolving", "playing"}
STATUS_TERMINAL = {"done", "error"}
STATUS_ABSENT = {"absent", "missing", "not_found", "notfound", "gone", "none"}
FEEDER_STATES = set(STATUS_ACTIVE) | set(STATUS_TERMINAL) | {"absent"}


def log(msg):
    try:
        with LOG.open("a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S") + " " + msg + "\n")
    except Exception:
        pass


def enabled():
    """Файл управления из пульта /dj. Отсутствует = включено."""
    try:
        v = ENABLED_FILE.read_text(encoding="utf-8", errors="replace").strip().lower()
        return v not in ("0", "false", "off", "no")
    except Exception:
        return True


def default_state():
    return {"version": 1, "items": []}


def load():
    try:
        d = json.loads(QUEUE.read_text(encoding="utf-8"))
        if isinstance(d, dict) and isinstance(d.get("items"), list):
            return d
    except Exception as e:
        log("load failed: %s" % e)
    return default_state()


def save(st):
    tmp = QUEUE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(str(tmp), str(QUEUE))


def stamp():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def item_kind(it):
    """Неизвестный kind считаем file (старый совместимый путь)."""
    return "youtube" if str(it.get("kind") or "").strip().lower() == "youtube" else "file"


def ordered_items(st):
    """Обход событий в хронологическом порядке, без выбора нового трека."""
    pairs = list(enumerate(st.get("items") or []))
    pairs.sort(key=lambda p: (str(p[1].get("created") or "\uffff"), p[0]))
    return [it for _, it in pairs]


def claim_age(it, now=None):
    try:
        when = time.mktime(time.strptime(it.get("claimed_at") or "", "%Y-%m-%dT%H:%M:%S%z"))
    except Exception:
        return 0.0
    return max(0.0, (now if now is not None else time.time()) - when)


def journal_events():
    out = []
    # Журнал — источник истины. Метка сброса прятала старые PUSH/ACCEPTED/PLAY
    # и заставляла pump отправлять тот же трек заново с новым item/rid.
    try:
        for p in sorted(JOURNAL.glob("ev_*.txt")):
            try:
                line = p.read_text(encoding="utf-8", errors="replace").strip().splitlines()[0]
            except Exception:
                continue
            kind = line.split(" ", 1)[0]
            item = re.search(r"item=(\S+)", line)
            rid = re.search(r"rid=(\d+)", line)
            if kind in ("PUSH", "ACCEPTED", "PLAY") and item and rid:
                out.append({"kind": kind, "item": item.group(1), "rid": rid.group(1)})
    except Exception as e:
        log("journal scan failed: %s" % e)
    return out


def reconcile(st, native_len=-1):
    """Только file-заявки: журнал PUSH/ACCEPTED/PLAY и длина native-очереди."""
    if not any(item_kind(i) == "file" and i.get("state") in ACTIVE
               for i in st["items"]):
        return False
    ev = journal_events()
    played = {}
    accepted = {}
    pushed = {}
    for e in ev:
        if e["kind"] == "PLAY":
            played[e["item"]] = e["rid"]
        elif e["kind"] == "ACCEPTED":
            accepted[e["item"]] = e["rid"]
        elif e["kind"] == "PUSH":
            pushed[e["item"]] = e["rid"]

    changed = False
    for it in st["items"]:
        if item_kind(it) != "file" or it.get("state") not in ACTIVE:
            continue
        iid = it["id"]
        state = it.get("state")
        if iid in played:
            if radio_order.record_play(st, it):
                changed = True
            new = "done"
            if str(it.get("rid") or "") != played[iid]:
                it["rid"] = played[iid]
                changed = True
        elif iid in accepted or iid in pushed:
            rid_s = accepted.get(iid) or pushed.get(iid)
            # RID identifies a request, never its position in the queue.
            if str(it.get("rid") or "") != rid_s:
                it["rid"] = rid_s
                changed = True
            new = "handing_unknown"
        else:
            new = state
        if (new in ACTIVE and native_len == 0
                and claim_age(it) > FILE_GRACE):
            # A second push can duplicate an accepted track. Retire this ID.
            new = "error"
            it["error"] = "no PLAY after file handoff"
        if new != state:
            it["state"] = new
            it["updated"] = stamp()
            changed = True
    return changed


# ---------------------------------------------------------------- youtube ---

def new_stream_id():
    return "st-" + uuid.uuid4().hex


def skip_event_reason(stream_id):
    """Последняя причина SKIP для stream_id (или пустая строка)."""
    for typ, event in reversed(stream_events(stream_id)):
        if typ == "SKIP":
            return str(event.get("error") or "")
    return ""


def requested_skip(reason):
    """SKIP по команде «Следующий» — не ошибка воспроизведения."""
    s = str(reason or "").lower()
    return ("skipped by request" in s or "skipped before resolve" in s
            or "skipped by request" in s)


def client_disconnect(reason):
    """Обрыв клиента после START — нормальный переход Liquidsoap, не отказ."""
    s = str(reason or "").lower()
    return ("client disconnect" in s or "brokenpipe" in s
            or "connectionreset" in s)


def stream_events(stream_id):
    """Читает HYBRID_EVENT_DIR/<stream_id>.jsonl: START / END / SKIP."""
    p = STREAM_EVENT_DIR / (str(stream_id) + ".jsonl")
    out = []
    try:
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except Exception:
                d = {"type": line}
            if not isinstance(d, dict):
                continue
            t = (d.get("type") or d.get("event") or d.get("kind") or d.get("name") or "")
            t = str(t).strip().upper()
            if t:
                out.append((t, d))
    except FileNotFoundError:
        pass  # The feeder creates the journal on the first event.
    except Exception as e:
        log("stream events read failed %s: %s" % (stream_id, e))
    return out


def feeder_enqueue(it, stream_id):
    """POST /enqueue. None означает потерю ответа, False — явный отказ."""
    payload = {
        "stream_id": stream_id,
        "item": str(it.get("id") or ""),
        "item_id": str(it.get("id") or ""),
        "uri": str(it.get("uri") or ""),
        "url": str(it.get("uri") or ""),
        "title": str(it.get("title") or ""),
    }
    req = urllib.request.Request(
        FEEDER_URL,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=FEEDER_TIMEOUT) as r:
            code = getattr(r, "status", 200)
            raw = r.read().decode("utf-8", "replace").strip()
    except urllib.error.HTTPError as e:
        try:
            raw = e.read().decode("utf-8", "replace").strip()
        except Exception:
            raw = ""
        code = e.code
    except Exception as e:
        return None, "ERR feeder: %s" % e
    if code >= 400:
        return False, "ERR feeder HTTP %d %s" % (code, raw[:120])
    d = None
    try:
        parsed = json.loads(raw) if raw else {}
        if isinstance(parsed, dict):
            d = parsed
    except Exception:
        pass  # текстовый ACK ('OK') тоже допустим
    if isinstance(d, dict):
        ok_val = d.get("ok", d.get("ack", True))
        if isinstance(ok_val, str):
            ack = ok_val.strip().lower() not in ("", "0", "false", "no", "nack", "err", "error")
        else:
            ack = bool(ok_val)
        if not ack:
            return False, "ERR feeder nack: %s" % (str(d.get("error") or raw)[:120])
    return True, raw[:120] or "OK"


def feeder_stream_status(stream_id):
    """Одно из FEEDER_STATES или None, если фидер недоступен/ответ неизвестен."""
    sep = "&" if "?" in FEEDER_STATUS_URL else "?"
    url = FEEDER_STATUS_URL + sep + urllib.parse.urlencode({"stream_id": stream_id})
    try:
        with urllib.request.urlopen(url, timeout=FEEDER_TIMEOUT) as r:
            raw = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return "absent" if e.code == 404 else None
    except Exception:
        return None
    try:
        d = json.loads(raw)
    except Exception:
        return None
    if not isinstance(d, dict):
        return None
    val = d.get("state", d.get("status", d.get("stream_state", "")))
    if isinstance(val, dict):
        val = val.get("state", "")
    s = str(val or "").strip().lower()
    if s in FEEDER_STATES:
        return s
    if s in STATUS_ABSENT:
        return "absent"
    if s == "active":                       # legacy-stub совместимость
        return "playing"
    if not s:
        if isinstance(d.get("active"), bool):
            return "playing" if d["active"] else "absent"
        if isinstance(d.get("exists"), bool):
            return "playing" if d["exists"] else "absent"
    return None                             # неизвестно: НЕ absent, НЕ retry


QUEUE_TIMEOUT = float(os.getenv("RADIO_QUEUE_TIMEOUT", "300"))


def expire_queued(sid):
    # Old feeders lack /expire. Never use /skip here, it can stop live audio.
    url = urllib.parse.urljoin(FEEDER_STATUS_URL, "expire") + "?" + urllib.parse.urlencode({"stream_id": sid})
    try:
        with urllib.request.urlopen(url, data=b"", timeout=FEEDER_TIMEOUT) as response:
            result = json.load(response)
        return result.get("expired") is True and result.get("stream_id") == sid
    except (OSError, ValueError, AttributeError):
        return False


def reconcile_stream(st, now=None):
    """Под flock: собрать решения, НЕ вызывать сеть.

    Возвращает (changed, polls). poll — описание GET /status:
      {"id", "sid", "retry_if_absent"}.  Повторный enqueue выполняется только
      после того, как снят flock, и только при absent/404.
    """
    changed = False
    now = time.time() if now is None else now
    polls = []
    for it in ordered_items(st):
        if item_kind(it) != "youtube":
            continue
        state = str(it.get("state") or "")
        sid = str(it.get("stream_id") or "")
        attempts = int(it.get("stream_attempts") or 0)

        # Legacy-строка: stream_id уже выдан, а счётчика нет => initial уже был.
        # Без этого третий enqueue возможен после двух ретраев.
        if sid and not it.get("stream_attempts"):
            it["stream_attempts"] = 1
            attempts = 1
            changed = True

        # Исчерпание попыток — терминальный исход даже без событий фидера.
        if state == "pending" and attempts >= MAX_STREAM_ATTEMPTS:
            it["state"] = "error"
            it["error"] = "attempts exhausted"
            it["updated"] = stamp()
            changed = True
            continue
        if state not in ACTIVE or not sid:
            continue

        new, err = state, str(it.get("error") or "")
        types = {t for t, _ in stream_events(sid)}
        if ("START" in types or "END" in types) and radio_order.record_play(st, it):
            changed = True
        if "END" in types:
            new, err = "done", ""
        elif "SKIP" in types:
            reason = skip_event_reason(sid)
            if requested_skip(reason) or ("START" in types and client_disconnect(reason)):
                new, err = "done", ""
            else:
                new, err = "error", "stream skipped: " + reason[:120]
        elif "START" in types:
            polls.append({"id": it["id"], "sid": sid, "retry_if_absent": False})
            continue
        else:
            # START ещё не было: ждём RECOVERY_SEC, затем статус фидера решает.
            if claim_age(it, now) <= RECOVERY_SEC:
                continue
            polls.append({"id": it["id"], "sid": sid, "retry_if_absent": True,
                          "expire": QUEUE_TIMEOUT > 0 and claim_age(it, now) >= QUEUE_TIMEOUT})
            continue

        if new != state:
            it["state"] = new
            it["updated"] = stamp()
            changed = True
        if str(it.get("error") or "") != err:
            it["error"] = err
            changed = True
    return changed, polls


def apply_poll_results(st, polls):
    """Под flock: применить результаты GET и подготовить ретраи (без POST).

    Возвращает (changed, retries); каждый retry содержит данные для POST.
    """
    changed = False
    retries = []
    by_id = {str(i.get("id")): i for i in st.get("items") or []}
    for p in polls or []:
        it = by_id.get(p.get("id"))
        if it is None:
            continue
        state = str(it.get("state") or "")
        sid = str(it.get("stream_id") or "")
        if state not in ACTIVE or sid != p.get("sid"):
            continue
        status = p.get("status")
        types = {t for t, _ in stream_events(sid)}
        if ("START" in types or "END" in types) and radio_order.record_play(st, it):
            changed = True
        if "END" in types:
            new, err = "done", ""
        elif status == "expired":
            new, err = "error", "queue timeout"
        elif "SKIP" in types:
            reason = skip_event_reason(sid)
            if requested_skip(reason) or ("START" in types and client_disconnect(reason)):
                new, err = "done", ""
            else:
                new, err = "error", "stream skipped: " + reason[:120]
        elif "START" in types:
            # START уже был: заявка реально звучала. Штатный переход
            # Liquidsoap на файловую очередь закрывает её без отказа.
            if status in STATUS_ABSENT or status in STATUS_TERMINAL:
                new, err = "done", ""
            else:
                new, err = "playing", ""
        else:
            attempts = int(it.get("stream_attempts") or 0)
            retryable = (
                (p.get("retry_if_absent") and status == "absent")
                or (status in STATUS_TERMINAL and state != "handing_unknown"
                    and not types.intersection(("SKIP", "ERROR")))
            )
            if retryable and attempts < MAX_STREAM_ATTEMPTS:
                new_sid = new_stream_id()
                it["stream_id"] = new_sid
                it["stream_attempts"] = attempts + 1
                it["claimed_at"] = stamp()
                it["updated"] = it["claimed_at"]
                it["error"] = ""
                retries.append({
                    "id": it["id"], "sid": new_sid, "attempt": attempts + 1,
                    "uri": str(it.get("uri") or ""), "title": str(it.get("title") or ""),
                })
                new, err = "claiming", ""
                changed = True
            elif status == "absent" and attempts >= MAX_STREAM_ATTEMPTS:
                new, err = "error", "attempts exhausted"
            elif "ERROR" in types:
                ev = next((d for t, d in stream_events(sid) if t == "ERROR"), {})
                new, err = "error", "stream error: " + str(ev.get("error") or str(status))[:160]
            elif status in STATUS_TERMINAL:
                new, err = "error", "stream %s without START" % status
            else:
                # STATUS_ACTIVE (queued/resolving/playing) или неизвестный
                # ответ: второго enqueue НЕТ.
                new, err = state, str(it.get("error") or "")

        if new != state:
            it["state"] = new
            it["updated"] = stamp()
            changed = True
        if str(it.get("error") or "") != err:
            it["error"] = err
            changed = True
    return changed, retries


def apply_retry_results(st, retries):
    """Под flock: записать исход повторных POST (сеть уже вне лока)."""
    changed = False
    by_id = {str(i.get("id")): i for i in st.get("items") or []}
    for r in retries or []:
        it = by_id.get(r.get("id"))
        if it is None or str(it.get("stream_id") or "") != r.get("sid"):
            continue
        if it.get("state") != "claiming":
            continue
        if r["ok"] is None:
            it["state"] = "handing_unknown"
            it["error"] = str(r.get("detail", ""))[:160]
        elif r["ok"]:
            it["state"] = "handing"
            it["error"] = ""
            log("reenqueued %s sid=%s attempt=%d" % (it.get("id"), r["sid"], r["attempt"]))
        else:
            it["state"] = "error"           # терминально: повтора больше нет
            it["error"] = ("reenqueue failed: %s" % (r.get("detail") or ""))[:160]
            it["stream_id"] = ""
        it["updated"] = stamp()
        changed = True
    return changed


def notify_playback_errors(st):
    """Одноразовый playback-результат для youtube-заявок в терминальной ошибке.

    Пишется только после ACK/START (состояние error), никогда для done.
    Защита от повтора: флаг playback_notified в item и marker-файл
    <rid>.playback.json (переживает рестарт pump). reconcile/depth-1/порядок
    не трогаем — функция только дописывает результат для чата.
    """
    changed = False
    for it in st.get("items") or []:
        if item_kind(it) != "youtube" or str(it.get("state") or "") != "error":
            continue
        rid = str(it.get("request_id") or "").strip()
        if not rid or it.get("playback_notified"):
            continue
        path = RES_DIR / (rid + ".playback.json")
        try:
            if path.exists():
                it["playback_notified"] = True
                changed = True
                continue
            short = " ".join(str(it.get("error") or "причина не указана").split())[:200]
            if requested_skip(short) or client_disconnect(short):
                it["playback_notified"] = True
                changed = True
                continue
            if short.startswith("stream skipped:"):
                detail = short.split(":", 1)[1].strip()
                low = detail.lower()
                if any(x in low for x in ("sign in", "not a bot", "cookie",
                                          "authentication", "resolver", "youtube",
                                          "error:", "failed to perform",
                                          "no audio stream", "client challenge",
                                          "unable to download")):
                    err = "не удалось получить URL потока"
                elif "ffmpeg spawn" in low:
                    err = "не удалось открыть поток"
                else:
                    err = "ошибка передачи аудио"
            elif short.startswith("поток прервался:"):
                err = short
            else:
                err = "поток прервался: " + short
            obj = {
                "stage": "playback",
                "ok": False,
                "err": err,
                "reply": "не поставила: " + err,
                "id": rid,
                "title": str(it.get("title") or ""),
                "uri": str(it.get("uri") or ""),
                "queue_id": str(it.get("id") or ""),
            }
            RES_DIR.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
            os.replace(str(tmp), str(path))
            it["playback_notified"] = True
            changed = True
            log("playback result %s: %s" % (rid, err[:80]))
        except Exception as e:
            log("playback notify failed %s: %s" % (rid, e))
    return changed


# ------------------------------------------------------------------ socket ---

def sock_cmd(line):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(SOCKET_TIMEOUT)
    try:
        s.connect(str(SOCK))
        s.sendall((line + "\n").encode())
        if SOCKET_PAUSE > 0:
            time.sleep(SOCKET_PAUSE)
        # Read with a real (short) timeout instead of a single non-blocking
        # recv: a slow Liquidsoap answer must not be mistaken for no answer.
        s.settimeout(0.5)
        deadline = time.monotonic() + SOCKET_TIMEOUT
        out = b""
        while time.monotonic() < deadline:
            try:
                b = s.recv(65536)
            except (socket.timeout, BlockingIOError, ConnectionResetError, OSError):
                break
            if not b:
                break
            out += b
            if b"\n" in out:
                break
        return out.decode("utf-8", "replace").replace("\r", "").strip()
    finally:
        s.close()


def lock_open():
    fp = LOCK.open("a+")
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
    except Exception:
        fp.close()
        raise
    return fp


def lock_close(fp):
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
    finally:
        fp.close()


FILE_GRACE = float(os.getenv("RADIO_FILE_GRACE", "180"))


def local_file_error(uri):
    if not uri or any(c in uri for c in ("\r", "\n", "\0")):
        return "invalid path"
    if not uri.startswith("/"):
        return ""  # Leave remote URIs and Liquidsoap protocols to the player.
    try:
        path = Path(uri)
        if not path.is_file() or not path.stat().st_size:
            return "missing or empty file"
    except OSError:
        return "unreadable file"
    binary = os.environ.get("RADIO_PROBE_FFMPEG")
    if binary:
        # Decode a short audio sample outside flock. Never follow network URLs.
        try:
            result = subprocess.run(
                [binary, "-nostdin", "-v", "error", "-protocol_whitelist", "file",
                 "-i", uri, "-map", "0:a:0", "-t", "0.1", "-ac", "1",
                 "-ar", "8000", "-f", "s16le", "pipe:1"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=4)
        except (OSError, subprocess.TimeoutExpired):
            return ""  # An unavailable probe must not disable the music library.
        if result.returncode or not result.stdout:
            return "cannot decode audio"
    return ""


class TickQueue:
    """Reuse the snapshot only under flock and only until another writer saves."""
    def __init__(self):
        self.key = None

    def version(self):
        try:
            f = QUEUE.stat()
            return f.st_ino, f.st_size, f.st_mtime_ns, f.st_ctime_ns
        except FileNotFoundError:
            return None

    def read(self):
        key = self.version()
        if key is None or key != self.key:
            self.data = load()
            self.key = key
        return self.data

    def write(self, data):
        save(data)
        self.data, self.key = data, self.version()


def _run_tick(cache):
    if not enabled():
        return 0
    fp = None
    try:
        fp = LOCK.open("a+")
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another pump running, exit")
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass
        return 0

    polls = []
    retries = []
    native_len = -1
    cand = None
    kind = "file"
    sid = ""

    # 1) Под локом: stream-reconcile только планирует GET/POST.
    try:
        st = cache.read()
        if not any(i.get("state") in ACTIVE or i.get("state") == "pending"
                   for i in st["items"]):
            return 0
        changed, polls = reconcile_stream(st)
        if changed:
            cache.write(st)
    finally:
        lock_close(fp)

    # 2) Без flock: сетевые GET /status и local socket djs.length.
    for p in polls:
        p["status"] = feeder_stream_status(p["sid"])
        if p.get("expire") and p["status"] == "queued" and expire_queued(p["sid"]):
            p["status"] = "expired"
    try:
        native_len = int(sock_cmd("djs.length").splitlines()[0])
    except Exception:
        native_len = -1

    # 3) Под локом: применить статусы и подготовить ретраи.
    if polls:
        fp = lock_open()
        try:
            st = cache.read()
            changed, retries = apply_poll_results(st, polls)
            if changed:
                cache.write(st)
        finally:
            lock_close(fp)

    # 4) Без flock: повторные POST /enqueue.
    for r in retries:
        r["ok"], r["detail"] = feeder_enqueue(r, r["sid"])

    # 5) Под локом: записать исход ретраев, старый file-путь, depth-1, claim.
    fp = lock_open()
    try:
        st = cache.read()
        changed = apply_retry_results(st, retries)
        if reconcile(st, native_len) or changed:
            cache.write(st)
        if any(i.get("state") in ACTIVE for i in st["items"]):
            return 0
        if native_len != 0:
            return 0
        radio_order.arrange(st)
        for it in st["items"]:
            if it.get("state") != "pending":
                continue
            if (item_kind(it) == "youtube"
                    and int(it.get("stream_attempts") or 0) >= MAX_STREAM_ATTEMPTS):
                it["state"] = "error"
                it["error"] = "attempts exhausted"
                it["updated"] = stamp()
                cache.write(st)
                continue
            cand = it
            break
        if cand is None:
            return 0
        cand["state"] = "claiming"
        cand["claimed_at"] = stamp()
        cand["updated"] = cand["claimed_at"]
        kind = item_kind(cand)
        sid = ""
        if kind == "youtube":
            cand["stream_attempts"] = int(cand.get("stream_attempts") or 0) + 1
            sid = new_stream_id()
            cand["stream_id"] = sid
            cand["error"] = ""
        cache.write(st)
    finally:
        lock_close(fp)

    # 6) Сетевой вызов БЕЗ flock. Только один вызов за тик, сразу exit.
    if kind == "youtube":
        ok, detail = feeder_enqueue(cand, sid)
    else:
        try:
            uri = cand.get("uri") or ""
            error = local_file_error(uri)
            if error:
                resp = "ERR " + error
            else:
                resp = sock_cmd("djs.push_named %s %s" % (cand["id"], uri))
        except Exception as e:
            resp = "ERR socket: %s" % e
        first = resp.splitlines()[0] if resp else ""
        # Liquidsoap возвращает "OK queued <rid> DUP", если item уже известен.
        # Такой ответ НЕ означает, что трек реально поставлен в native queue.
        m = re.match(r"OK queued (\d+)$", first) if "DUP" not in first else None
        rid = m.group(1) if m else ""
        ok = None
        if rid:
            ok = True
        elif first.startswith("ERR ") and not first.startswith("ERR socket"):
            ok = False
        detail = rid or first

    # 7) Под локом: записать результат network-вызова.
    fp = lock_open()
    try:
        st = cache.read()
        it = next((i for i in st["items"] if i["id"] == cand["id"]), None)
        if it is not None and it.get("state") == "claiming" and (
                kind != "youtube" or it.get("stream_id") == sid):
            if ok is None:
                # Фидер мог принять трек. Проверяем журнал и статус по тому же sid.
                it["state"] = "handing_unknown"
                it["error"] = str(detail)[:160]
            elif ok:
                it["state"] = "handing"
                if kind == "file":
                    it["rid"] = detail
                it["error"] = ""
                log("pushed %s %s=%s" % (it["id"], "sid" if kind == "youtube" else "rid", detail))
            else:
                attempts = int(it.get("stream_attempts") or 0)
                if kind == "file":
                    it["state"] = "error"
                    it["error"] = str(detail)[:160]
                elif attempts >= MAX_STREAM_ATTEMPTS:
                    it["state"] = "error"
                    it["error"] = ("attempts exhausted: %s" % detail)[:160]
                else:
                    it["state"] = "pending"
                    it["error"] = str(detail)[:160]
                it["rid"] = ""
                if kind == "youtube" and it["state"] == "pending":
                    it["stream_id"] = ""
                log("push failed %s: %s" % (it["id"], str(detail)[:120]))
            it["updated"] = stamp()
            cache.write(st)
    finally:
        lock_close(fp)
    return 0


def main():
    """Один тик + финальная одноразовая публикация playback-ошибок."""
    cache = TickQueue()
    try:
        return _run_tick(cache)
    finally:
        # Все переходы состояния уже записаны внутри тика; здесь только
        # дописываем результат для чата, под тем же локом очереди.
        try:
            fp = lock_open()
            try:
                st = cache.read()
                if notify_playback_errors(st):
                    cache.write(st)
            finally:
                lock_close(fp)
        except Exception as e:
            log("playback finalize failed: %s" % e)


if __name__ == "__main__":
    sys.exit(main())
