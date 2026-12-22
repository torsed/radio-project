"""Optional, local-only TTS. Never schedule an independent voice track."""
import json
import re
import socket
import uuid
import wave
from pathlib import Path


def enabled(directory):
    try:
        data = json.loads((Path(directory) / "announce_requests.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get("enabled") is True


def public_name(req):
    # Пропущенный priv не доказывает, что запрос пришёл публично.
    priv = req.get("priv")
    if not (priv is False or (type(priv) is int and priv == 0)):
        return ""
    if req.get("origin", "chat") != "chat" or not req.get("uid"):
        return ""
    nick = req.get("nick")
    if not isinstance(nick, str) or not re.fullmatch(r"[а-яА-ЯёЁІіЎўa-zA-Z0-9 _-]{1,32}", nick):
        return ""
    name = " ".join(nick.replace("_", " ").split())
    return name if any(c.isalpha() for c in name) else ""


def announcement(directory, item):
    """Повторно проверить перед синтезом и перед воспроизведением."""
    if item.get("state") not in ("pending", "claiming", "handing", "handing_unknown") or item.get("cancel_requested"):
        return ""
    if item.get("origin", "chat") != "chat" or not item.get("request_id"):
        return ""
    name = item.get("announcement_name")
    if not name or not enabled(directory):
        return ""
    return f"Заявка от слушателя с ником {name}. Слушаем!"


def prepare_voice(directory, item):
    """Fail open for music if local speech synthesis is unavailable."""
    text = announcement(directory, item)
    if not text:
        return None
    base = Path(directory)
    path = base / "voice" / ("request-" + uuid.uuid4().hex + ".wav")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(1)
            client.connect(str(base / "voice.sock"))
            payload = json.dumps({"text": text, "path": str(path)}, ensure_ascii=False)
            client.sendall((payload + "\n").encode())
            with client.makefile("rb") as stream:
                reply = json.loads(stream.readline(4096))
        if (isinstance(reply, dict) and reply.get("ok") is True
                and path.is_file() and path.stat().st_size > 44
                and announcement(base, item) == text):
            with wave.open(str(path), "rb") as audio:
                if 0 < audio.getnframes() <= 10 * audio.getframerate():
                    return path
    except (OSError, ValueError, EOFError, wave.Error):
        pass
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
    return None


def current_request(directory, sid):
    try:
        queue = json.loads((Path(directory) / "queue.json").read_text())
        for item in queue["items"]:
            if item.get("stream_id") == sid and item.get("state") in (
                    "claiming", "handing", "handing_unknown"):
                return item
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return {}


def discard(path):
    if path:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def stream_intro(directory, sid):
    # The HTTP caller cannot supply a path, text or nickname.
    if not directory or not sid or not enabled(directory):
        return None
    item = current_request(directory, sid)
    text = announcement(directory, item)
    if not text:
        return None
    path = prepare_voice(directory, item)
    if path and announcement(directory, current_request(directory, sid)) != text:
        discard(path)
        return None
    return path
