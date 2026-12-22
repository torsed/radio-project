#!/usr/bin/env python3
"""Staged hybrid YouTube request feeder.

One continuous MP3 HTTP stream for all adjacent YouTube requests, resolved
fresh immediately before each track.  Nothing is written to disk except JSONL
event files under HYBRID_EVENT_DIR.  No audio files, no FIFO, no Liquidsoap
request.queue, no Icecast, no diagnostics in the script directory.

Only loopback binding is used (HYBRID_BIND_HOST, default 127.0.0.1).
"""
import json
import os
import sys
import queue
import socket
import subprocess
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

# ---------------------------------------------------------------- configuration
BIND_HOST = os.environ.get("HYBRID_BIND_HOST", "127.0.0.1")
PORT = int(os.environ.get("HYBRID_PORT", "18110"))

YTDLP_BIN = os.environ.get("YTDLP_BIN", "/home/hermes/.local/bin/yt-dlp")
_FFMPEG_DEFAULT = "/usr/bin/ffmpeg" if os.path.exists("/usr/bin/ffmpeg") else "/home/hermes/.local/bin/ffmpeg"
FFMPEG_BIN = os.environ.get("FFMPEG_BIN", _FFMPEG_DEFAULT)

EVENT_DIR = os.environ.get("HYBRID_EVENT_DIR", "/var/lib/avoska/radio_dj/stream_events")
LIQ_SOCK = os.environ.get("HYBRID_LIQ_SOCK", "")       # Liquidsoap control socket for yt.meta
META_TIMEOUT = float(os.environ.get("HYBRID_META_TIMEOUT", "2"))

MAX_BUFFER = max(1, int(os.environ.get("HYBRID_MAX_BUFFER", "16")))
MIN_AUDIO_BYTES = max(1, int(os.environ.get("HYBRID_MIN_AUDIO_BYTES", "16384")))
MAX_JOBS = max(1, int(os.environ.get("HYBRID_MAX_JOBS", "100")))
MAX_BODY = max(1024, int(os.environ.get("HYBRID_MAX_BODY", str(64 * 1024))))
CHUNK = 4096
SILENCE_SEC = float(os.environ.get("HYBRID_SILENCE_SEC", "2"))
RATE = int(os.environ.get("HYBRID_RATE", "16188"))
TEST_SEC = os.environ.get("HYBRID_TEST_SEC", "")
RESOLVE_TIMEOUT = float(os.environ.get("HYBRID_RESOLVE_TIMEOUT", "40"))

# Feeder states: queued -> resolving -> playing -> done|error (absent for lookups).
TERMINAL_STATES = {"done", "error", "absent"}

# ---------------------------------------------------------------- state
jobs = deque()          # bounded queue of queued jobs (dicts)
current = None          # job being decoded right now
states = {}             # stream_id -> queued|resolving|playing|done|error (bounded)
lock = threading.RLock()
play_lock = threading.Lock()    # only one /stream consumer at a time
event_lock = threading.Lock()
SILENCE = b""


class BodyTooLarge(Exception):
    """POST Content-Length exceeds MAX_BODY."""


ID3_MODE = os.getenv("HYBRID_METADATA_MODE") == "id3"


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def safe_sid(sid):
    """Injective filesystem-safe event filename for an arbitrary stream_id.

    Percent-quoting is collision-free: 'a/b' -> 'a%2Fb', 'a%2Fb' -> 'a%252Fb',
    'a_b' -> 'a_b'.  '/' can never reach a path component.
    """
    return quote(str(sid), safe="") or "unknown"


def write_event(kind, job, error="", **extra):
    """Append one JSONL event under HYBRID_EVENT_DIR; never raise into the stream."""
    job = job or {}
    sid = str(job.get("stream_id") or job.get("id") or "unknown")
    row = {
        "ts": now(),
        "event": kind,
        "stream_id": sid,
        "id": str(job.get("id") or ""),
        "state": states.get(sid, ""),
        "error": error or "",
    }
    row.update(extra)
    try:
        line = json.dumps(row, ensure_ascii=False, default=str) + "\n"
    except (TypeError, ValueError) as exc:
        line = json.dumps({
            "ts": now(), "event": kind, "stream_id": sid,
            "error": "event serialization: " + type(exc).__name__,
        }, ensure_ascii=False) + "\n"
    try:
        path = os.path.join(EVENT_DIR, safe_sid(sid) + ".jsonl")
        with event_lock:
            os.makedirs(EVENT_DIR, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())
    except Exception:
        pass


def log_skip(job, error):
    """Write SKIP at most once per job (skip endpoint and stream thread race)."""
    with lock:
        if job.get("_skip_logged"):
            return
        job["_skip_logged"] = True
    write_event("SKIP", job, error=error)


def set_state(job, state):
    sid = str(job.get("stream_id") or job.get("id") or "unknown")
    with lock:
        states[sid] = state


def prune_states_locked():
    """Bound the states dict; keep active/current entries, evict old terminal ones."""
    if len(states) <= MAX_JOBS:
        return
    protected = {str(j.get("stream_id")) for j in jobs}
    if current is not None:
        protected.add(str(current.get("stream_id")))
    while len(states) > MAX_JOBS:
        victim = None
        for sid, st in states.items():
            if sid not in protected and st in TERMINAL_STATES:
                victim = sid
                break
        if victim is None:
            for sid in states:
                if sid not in protected:
                    victim = sid
                    break
        if victim is None:
            return
        states.pop(victim, None)


def meta_token(value):
    """Liquidsoap yt.meta uses '_' as an intra-argument space separator."""
    return " ".join(str(value or "").split()).replace(" ", "_")


def send_yt_meta(job):
    """Send `yt.meta <title> <artist>` to the Liquidsoap control socket.

    Called only after writing the first encoded chunk to the consumer.
    This is not a playback confirmation from Liquidsoap. Never raises;
    emits META_SENT / META_ERROR through the event writer.
    """
    path = os.environ.get("HYBRID_LIQ_SOCK") or LIQ_SOCK
    title = str(job.get("title") or "").strip()
    artist = str(job.get("artist") or "").strip()
    # Liquidsoap/Icecast уже показывает «artist — title». Если title от
    # поиска начинается с исполнителя, убираем дубль префикс.
    if title and artist:
        for sep in (" - ", " – ", " — ", ": "):
            prefix = artist + sep
            if title.lower().startswith(prefix.lower()):
                title = title[len(prefix):].strip()
                break
        else:
            # Title от поиска уже имеет вид «Исполнитель - Трек».
            # Uploader/source (например Acedia Mundi с кавера) не исполнитель.
            if any(s in title for s in (" - ", " – ", " — ")):
                artist = ""
    cmd = "yt.meta %s %s" % (meta_token(title), meta_token(artist))
    if not path:
        write_event("META_ERROR", job, error="HYBRID_LIQ_SOCK not set", cmd=cmd)
        return False
    sock = None
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(META_TIMEOUT)
        sock.connect(path)
        sock.sendall((cmd + "\n").encode("utf-8"))
        try:
            sock.recv(4096)          # Liquidsoap answers OK/ERR; ignore content
        except (socket.timeout, OSError):
            pass
        write_event("META_SENT", job, error="", cmd=cmd)
        return True
    except Exception as exc:
        write_event("META_ERROR", job,
                    error=type(exc).__name__ + ": " + str(exc)[:160], cmd=cmd)
        return False
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


def is_youtube_url(url):
    """YouTube-specific flags must never be applied to other sources."""
    try:
        host = (urlparse(str(url or "")).hostname or "").lower()
    except Exception:
        return False
    return host in ("youtube.com", "www.youtube.com", "m.youtube.com",
                    "youtu.be", "www.youtu.be")


def _phone_socks_alive():
    """Телефон-туннель жив (SOCKS на 127.0.0.1:1080)?"""
    try:
        with socket.create_connection(("127.0.0.1", 1080), timeout=1.5):
            return True
    except OSError:
        return False


def source_flags(url):
    """Только для YouTube: proxy, cookies-совместимые и POT-аргументы.

    Приоритет выхода: телефон-туннель (домашний IP) -> WARP. YouTube флапами
    банит датацентровые IP; домашний адрес стабильно проходит.
    """
    if not is_youtube_url(url):
        return []
    proxy = ("socks5://127.0.0.1:1080"
             if _phone_socks_alive() else "socks5://172.17.0.1:40000")
    return [
        "--proxy", proxy,
        "--impersonate", "firefox",
        "--js-runtimes", "deno:/opt/deno/deno",
        "--remote-components", "ejs:github",
        "--extractor-args", "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416",
    ]


def make_silence():
    """~2 s of MP3 silence kept in RAM; fallback to empty on any failure."""
    cmd = [
        FFMPEG_BIN, "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
        "-t", str(SILENCE_SEC), "-c:a", "libmp3lame", "-b:a", "128k",
        "-f", "mp3", "pipe:1",
    ]
    try:
        return subprocess.run(cmd, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=20).stdout
    except Exception:
        return b""


def resolve(job):
    """Return (direct_url, error).  One refresh on failure, then SKIP.

    A fresh direct URL is obtained for every track via
        yt-dlp -J --no-playlist -f 140/bestaudio/best <original url>
    No direct URL is ever accepted or persisted at enqueue time.
    """
    url = str(job.get("url") or "")
    if not url:
        return "", "empty youtube url"
    binary = os.environ.get("HYBRID_TEST_RESOLVER") or ""
    cmd = ([binary] if binary else [sys.executable, "-m", "yt_dlp"]) + [
        "-J", "--no-playlist", "-f", "140/bestaudio/best",
    ] + source_flags(url)
    cmd.append(url)
    last_error = ""

    for attempt_no in (1, 2):
        if job.get("_skip") and job["_skip"].is_set():
            return "", "skipped"
        # Вторая попытка — через альтернативный канал: если ПК-туннель
        # подзавис, WARP может отдать URL, и наоборот.
        attempt_cmd = list(cmd)
        if attempt_no == 2 and is_youtube_url(url):
            attempt_cmd = [
                "--proxy" if x == "--proxy" else x
                for x in attempt_cmd
            ]
            i = attempt_cmd.index("--proxy")
            attempt_cmd[i + 1] = (
                "socks5://172.17.0.1:40000"
                if "--proxy" in cmd and "127.0.0.1:1080" in cmd[i + 1]
                else "socks5://127.0.0.1:1080"
            )
        try:
            proc = subprocess.Popen(attempt_cmd, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE)
            with lock:
                job["_resolve_proc"] = proc
            try:
                out, err = proc.communicate(timeout=RESOLVE_TIMEOUT)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                with lock:
                    job["_resolve_proc"] = None
                last_error = "resolver timeout"
                time.sleep(0.1)
                continue
            finally:
                with lock:
                    job["_resolve_proc"] = None

            if proc.returncode != 0:
                last_error = (err or b"").decode("utf-8", "replace").strip()[-300:] \
                    or "resolver rc=%d" % proc.returncode
            else:
                info = json.loads(out.decode("utf-8", "replace") or "{}")
                fmt_list = list(info.get("formats", []) or [])
                chosen = None
                for fmt in fmt_list:
                    if fmt.get("format_id") == "140" and fmt.get("url"):
                        chosen = fmt
                        break
                if chosen is None:
                    # Bandcamp/Audius/Dailymotion/etc. have no YouTube 140.
                    # Pick the best audio-only direct stream yt-dlp exposed.
                    for fmt in fmt_list:
                        if (fmt.get("url")
                                and str(fmt.get("acodec") or "") not in ("", "none")
                                and str(fmt.get("vcodec") or "none") in ("none", "")):
                            chosen = fmt
                            break
                if chosen is None:
                    req = list(info.get("requested_downloads", []) or [])
                    for fmt in req:
                        if fmt.get("url"):
                            chosen = fmt
                            break
                if chosen is None:
                    chosen = next((f for f in fmt_list
                                   if f.get("url") and
                                   str(f.get("acodec") or "") not in ("", "none")),
                                  None)
                if chosen is None and info.get("url"):
                    chosen = {"url": info.get("url")}
                if chosen is None:
                    last_error = "no audio stream in resolver JSON"
                else:
                    if not job.get("title"):
                        job["title"] = info.get("title") or ""
                    if not job.get("artist"):
                        job["artist"] = (info.get("artist") or
                                         info.get("uploader") or
                                         info.get("channel") or "")
                    return str(chosen["url"]), ""
        except Exception as exc:
            last_error = type(exc).__name__ + ": " + str(exc)[:200]
        time.sleep(0.1)

    return "", last_error or "resolver error"


def skip_job(sid, reason="skipped by request", queued_only=False):
    """Skip a queued or currently playing job with this stream_id."""
    proc = None
    with lock:
        target = None
        for job in jobs:
            if str(job.get("stream_id")) == sid:
                target = job
                break
        if target is not None:
            jobs.remove(target)
            states[sid] = "error"
            target["_skip"].set()
            write_target = target
        elif not queued_only and current is not None and str(current.get("stream_id")) == sid:
            write_target = current
            states[sid] = "error"
            current["_skip"].set()
            proc = current.get("_resolve_proc")
        else:
            return False

    if proc is not None:
        try:
            proc.terminate()
        except Exception:
            pass
    log_skip(write_target, reason)
    return True


def build_fetch_cmd(job):
    """yt-dlp → stdout: доступ через тот же proxy/cookie, без файлов на диске."""
    url = str(job.get("url") or "")
    cmd = [sys.executable, "-m", "yt_dlp",
           "--no-playlist", "-f", "140/bestaudio/best",
           "-o", "-"] + source_flags(url)
    cmd.append(url)
    return cmd


def build_encoder_cmd(job, direct, use_stdin=True, intro=None):
    binary = os.environ.get("HYBRID_TEST_ENCODER") or FFMPEG_BIN
    cmd = [
        binary, "-hide_banner", "-loglevel", "error",
    ]
    if use_stdin:
        cmd += ["-i", "pipe:0"]
    else:
        # Dailymotion/Bandcamp/Audius: прямой HLS/аудио URL уже получен,
        # дополнительный yt-dlp не нужен и создавал temp-фрагменты на диске.
        cmd += ["-i", str(direct)]
    if intro:
        cmd += ["-i", str(intro), "-filter_complex",
                "[1:a][0:a]concat=n=2:v=0:a=1[out]", "-map", "[out]"]
    cmd += [
        "-metadata", "title=" + str(job.get("title") or ""),
        "-metadata", "artist=" + str(job.get("artist") or ""),
        "-id3v2_version", "3",
        "-vn", "-ac", "2", "-ar", "44100",
        "-c:a", "libmp3lame", "-b:a", "128k",
        "-f", "mp3", "pipe:1",
    ]
    if TEST_SEC:
        pos = cmd.index("-vn")
        cmd[pos:pos] = ["-t", TEST_SEC]
    return cmd


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    # ------------------------------------------------------------ helpers
    def _json_body(self):
        data, _ = self._json_body_checked()
        return data

    def _json_body_checked(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length < 0 or length > MAX_BODY:
            raise BodyTooLarge()
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:
            data = {}
        return (data if isinstance(data, dict) else {}), length

    def _q(self):
        return parse_qs(urlparse(self.path).query, keep_blank_values=True)

    def _respond(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    # ------------------------------------------------------------ endpoints
    def do_POST(self):
        if self.path.split("?", 1)[0] == "/enqueue":
            try:
                data = self._json_body_checked()[0]
            except BodyTooLarge:
                self._respond({"ok": False, "error": "body too large"}, 413)
                return
            url = str(data.get("url") or "").strip()
            if not url:
                self._respond({"ok": False, "error": "url required"}, 400)
                return
            sid = str(data.get("stream_id") or data.get("id") or
                      "SID-" + uuid.uuid4().hex[:10])
            job = {
                "id": str(data.get("id") or "YR-" + uuid.uuid4().hex[:10]),
                "stream_id": sid,
                "url": url,                      # original YouTube URL only
                "video_id": str(data.get("video_id") or ""),
                "title": str(data.get("title") or ""),
                "artist": str(data.get("artist") or ""),
                "request_id": str(data.get("request_id") or ""),
                "_skip": threading.Event(),
                "_skip_logged": False,
                "_resolve_proc": None,
            }
            # NB: 'direct'/'direct_url' from the caller are deliberately ignored.
            full = False
            with lock:
                if sid in states:
                    # An ACK can be lost even after the consumer took the job.
                    depth = len(jobs)
                elif len(jobs) >= MAX_JOBS:
                    full = True
                else:
                    jobs.append(job)
                    states[sid] = "queued"
                    prune_states_locked()
                    depth = len(jobs)
            if full:
                self._respond({"ok": False, "error": "queue full"}, 503)
                return
            self._respond({"ok": True, "id": job["id"],
                           "stream_id": sid, "queue": depth})
            return

        if self.path.split("?", 1)[0] == "/expire":
            self.close_connection = True
            sid = (self._q().get("stream_id") or [""])[0]
            removed = bool(sid) and skip_job(sid, "queue timeout", queued_only=True)
            self._respond({"expired": removed, "stream_id": sid})
            return

        if self.path.split("?", 1)[0] == "/skip":
            sid = (self._q().get("stream_id") or [""])[0]
            if not sid:
                try:
                    sid = str(self._json_body_checked()[0].get("stream_id") or "")
                except BodyTooLarge:
                    self._respond({"ok": False, "error": "body too large"}, 413)
                    return
            if not sid:
                self._respond({"ok": False, "error": "stream_id required"}, 400)
                return
            ok = skip_job(sid)
            with lock:
                depth = len(jobs)
                state = states.get(sid, "absent")
            self._respond({"ok": ok, "stream_id": sid,
                           "state": state, "queue": depth})
            return

        self._respond({"ok": False, "error": "not found"}, 404)

    def do_GET(self):
        global current
        path = self.path.split("?", 1)[0]

        if path == "/status":
            sid = (self._q().get("stream_id") or [""])[0]
            with lock:
                body = {
                    "stream_id": sid,
                    "state": states.get(sid, "absent"),
                    "queue": len(jobs),
                    "current": (str(current.get("stream_id"))
                                if current is not None else None),
                }
            self._respond(body)
            return

        if path == "/skip":
            self.do_POST()
            return

        if path != "/stream":
            self._respond({"ok": False, "error": "not found"}, 404)
            return

        if not play_lock.acquire(blocking=False):
            self.send_error(503, "stream busy")
            return
        try:
            with lock:
                ready = bool(jobs) or current is not None
            if not ready:
                self.send_error(503, "queue empty")
                return
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.send_header("icy-name", "radio-stream-hybrid")
            self.send_header("icy-br", "128")
            self.send_header("icy-metaint", "0")
            self.end_headers()
            self._stream()
        except OSError:
            pass                                  # client gone before/during headers
        except Exception as exc:
            # A stream-level failure must never take the server down and must
            # never be written into the script directory.
            sid = str(current.get("stream_id")) if current is not None else ""
            write_event("ERROR", {"stream_id": sid},
                        error=type(exc).__name__ + ": " + str(exc)[:200])
        finally:
            with lock:
                if current is not None:
                    states[str(current.get("stream_id") or
                               current.get("id") or "unknown")] = "error"
                    current = None
            play_lock.release()

    # ------------------------------------------------------------ streaming
    def _write_silence(self, seconds):
        if not SILENCE or seconds <= 0:
            return
        end = time.monotonic() + seconds
        pos = 0
        while time.monotonic() < end:
            chunk = SILENCE[pos:pos + CHUNK]
            if not chunk:
                pos = 0
                continue
            pos += len(chunk)
            self.wfile.write(chunk)
            if RATE > 0:
                time.sleep(len(chunk) / float(RATE))

    def _stream(self):
        global current
        while True:
            with lock:
                if current is None and jobs:
                    job = jobs.popleft()
                    current = job
                    states[str(job.get("stream_id") or
                               job.get("id") or "unknown")] = "resolving"
                    fresh = True
                else:
                    job = current
                    fresh = False
            if job is None:
                return
            if fresh:
                write_event("RESOLVING", job, error="", state="resolving")

            skip_ev = job.setdefault("_skip", threading.Event())
            if skip_ev.is_set():
                log_skip(job, "skipped before resolve")
                with lock:
                    current = None
                continue

            # Liquidsoap отключается через ~10 с молчания. Резолв через proxy
            # занимает дольше, поэтому держим HTTP-поток тишиной, пока
            # получаем свежую прямую ссылку. START пишется только после
            # первого реально декодированного аудиоблока.
            result = {}

            def _resolve_async():
                try:
                    result["direct"], result["err"] = resolve(job)
                except Exception as exc:
                    result["direct"], result["err"] = "", (
                        type(exc).__name__ + ": " + str(exc)[:160])

            worker = threading.Thread(target=_resolve_async, daemon=True)
            worker.start()
            # Резолв нужен только как проверка доступности: реальный звук
            # всё равно идёт из build_fetch_cmd (yt-dlp -o -). Раньше ждали
            # полного -J (до 90с + ретрай), и заявка умирала по таймауту
            # ещё до того, как начинался сам поток. 15 сек максимум.
            worker.join(timeout=15)
            if worker.is_alive():
                pass  # probe medlen, no log helper in feeder
                direct = "probe-pending"
                err = ""
            else:
                direct = str(result.get("direct") or "")
                err = str(result.get("err") or "")
            if skip_ev.is_set():
                log_skip(job, "skipped by request")
                with lock:
                    current = None
                continue
            if not direct:
                if is_youtube_url(str(job.get("url") or "")):
                    # Для YouTube -J может упираться в bot-check, но сам
                    # yt-dlp -o - через тот же прокси часто работает.
                    # Не отказываем, пока не попробовали реальный поток.
                    direct = "probe-unavailable"
                    err = ""
                else:
                    log_skip(job, err or "resolver error")
                    set_state(job, "error")
                with lock:
                    current = None
                continue

            needs_fetch = is_youtube_url(str(job.get("url") or ""))
            intro = None
            if os.environ.get("RADIO_QUEUE_DIR"):
                from radio_announcements import discard, stream_intro
                intro = stream_intro(os.environ["RADIO_QUEUE_DIR"], job["stream_id"])
            cmd = build_encoder_cmd(job, direct, use_stdin=needs_fetch, intro=intro)
            fetch = None
            try:
                if needs_fetch:
                    fetch = subprocess.Popen(build_fetch_cmd(job), stdout=subprocess.PIPE,
                                             stderr=subprocess.PIPE)
                proc = subprocess.Popen(cmd, stdin=(fetch.stdout if fetch else None),
                                        stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE)
            except Exception as exc:
                if fetch is not None:
                    try:
                        fetch.terminate()
                    except Exception:
                        pass
                if intro:
                    discard(intro)
                log_skip(job, "ffmpeg spawn: " + type(exc).__name__ + ": " + str(exc)[:200])
                set_state(job, "error")
                with lock:
                    current = None
                continue
            if fetch is not None:
                try:
                    fetch.stdout.close()
                except Exception:
                    pass

            chunks = queue.Queue(maxsize=MAX_BUFFER)
            stop = threading.Event()

            def reader():
                try:
                    # read1 returns as soon as any decoded bytes are available;
                    # read(CHUNK) would wait for a full 4096-byte block.
                    read = getattr(proc.stdout, "read1", proc.stdout.read)
                    while not stop.is_set():
                        data = read(CHUNK)
                        if not data:
                            break
                        while not stop.is_set():
                            try:
                                chunks.put(data, timeout=0.2)
                                break
                            except queue.Full:
                                continue
                except Exception:
                    pass
                finally:
                    while True:
                        try:
                            chunks.put(None, timeout=0.2)
                            break
                        except queue.Full:
                            if stop.is_set():
                                break

            thread = threading.Thread(target=reader, daemon=True)
            thread.start()

            started = False
            sent = 0
            disconnect = ""
            keepalive_pos = 0
            try:
                while True:
                    if skip_ev.is_set():
                        log_skip(job, "skipped by request")
                        break
                    try:
                        data = chunks.get(timeout=0.2)
                    except queue.Empty:
                        if proc.poll() is not None and chunks.empty():
                            data = None
                        else:
                            # yt-dlp ещё открывает поток: держим Liquidsoap
                            # тишиной, чтобы не было таймаута до START.
                            # A keepalive MP3 would hide the real ID3 header.
                            if SILENCE and not ID3_MODE:
                                chunk = SILENCE[keepalive_pos:keepalive_pos + CHUNK]
                                if not chunk:
                                    keepalive_pos = 0
                                    chunk = SILENCE[:CHUNK]
                                keepalive_pos += len(chunk)
                                self.wfile.write(chunk)
                                if RATE > 0:
                                    time.sleep(len(chunk) / float(RATE))
                            else:
                                time.sleep(0.2)
                            continue
                    if data is None:
                        break
                    if skip_ev.is_set():
                        log_skip(job, "skipped by request")
                        break
                    self.wfile.write(data)
                    if not started:
                        started = True
                        set_state(job, "playing")
                        write_event("START", job, error="",
                                    title=str(job.get("title") or ""),
                                    artist=str(job.get("artist") or ""),
                                    bounded=TEST_SEC or "full")
                        if not ID3_MODE:
                            send_yt_meta(job)
                    sent += len(data)
                    if RATE > 0:
                        time.sleep(len(data) / float(RATE))
            except Exception as exc:
                # BrokenPipeError / ConnectionResetError / socket.error are
                # OSError subclasses; catching all failures here guarantees
                # the encoder is reaped instead of becoming an orphan.
                disconnect = type(exc).__name__ + ": " + str(exc)[:120]
            finally:
                stop.set()
                try:
                    proc.terminate()
                except Exception:
                    pass
                try:
                    rc = proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    try:
                        rc = proc.wait(timeout=5)
                    except Exception:
                        rc = None
                thread.join(timeout=2)
                if intro:
                    discard(intro)
                if fetch is not None:
                    try:
                        fetch.terminate()
                    except Exception:
                        pass
                    try:
                        fetch.wait(timeout=1)
                    except Exception:
                        pass
                try:
                    ferr = proc.stderr.read().decode("utf-8", "replace")[-300:]
                except Exception:
                    ferr = ""
                for pipe in (proc.stdout, proc.stderr):
                    try:
                        if pipe is not None:
                            pipe.close()
                    except Exception:
                        pass

                if disconnect:
                    log_skip(job, "client disconnect: " + disconnect)
                    set_state(job, "error")
                elif job.get("_skip_logged") or skip_ev.is_set():
                    pass                          # SKIP already written
                elif rc == 0 and started and sent >= MIN_AUDIO_BYTES:
                    write_event("END", job, error="", bytes=sent, rc=0)
                    set_state(job, "done")
                elif rc == 0 and started:
                    # Wikimedia/другие источники могут отдать HTML/заглушку;
                    # ffmpeg иногда «успешно» декодирует её в пару KB MP3.
                    log_skip(job, "audio stream too short: %d bytes" % sent)
                    set_state(job, "error")
                else:
                    log_skip(job, ferr or
                             ("ffmpeg rc=%s" % rc if rc is not None else "ffmpeg error"))
                    set_state(job, "error")
                with lock:
                    current = None

            if ID3_MODE:
                return  # New connection and decoder for the next ID3 header.


def main():
    global SILENCE
    SILENCE = make_silence()
    server = ThreadingHTTPServer((BIND_HOST, PORT), H)
    server.daemon_threads = True
    server.serve_forever()


if __name__ == "__main__":
    main()
