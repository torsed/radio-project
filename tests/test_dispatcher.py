# -*- coding: utf-8 -*-
"""Изолированные тесты staging-ветки radio-dispatch для явных YouTube URL.

Запуск:
    /usr/bin/python3 -m unittest discover -s tests -v
    /usr/bin/python3 -m pytest tests/test_dispatcher.py   # если pytest установлен

Все пути подменены через env overrides + monkeypatch; production-файлы не
трогаются, dispatcher как сервис не запускается.
"""
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
STAGING = HERE.parent / "staging"
DISPATCH = STAGING / "radio-dispatch.py"

URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
VIDEO_ID = "dQw4w9WgXcQ"

DOWNLOAD_PATH = (
    "download", "download_with_retry", "fetch_from_sources",
    "air_track_path", "validate", "fix_audio_tags", "normalize_audio",
    "socket_cmd", "search_youtube",
)


class MonkeyPatch:
    """Минимальный monkeypatch с тем же контрактом, что pytest.monkeypatch."""

    def __init__(self):
        self._undo = []

    def setattr(self, obj, name, value):
        old = getattr(obj, name)
        setattr(obj, name, value)
        self._undo.append(lambda: setattr(obj, name, old))

    def setenv(self, name, value):
        old = os.environ.get(name)
        os.environ[name] = str(value)
        if old is None:
            self._undo.append(lambda: os.environ.pop(name, None))
        else:
            self._undo.append(lambda: os.environ.__setitem__(name, old))

    def undo(self):
        while self._undo:
            self._undo.pop()()


def forbid(mod, monkeypatch, names):
    """Любой вызов из списка считается провалом теста."""
    calls = []
    for name in names:
        def forbidden(*_a, _name=name, **_kw):
            calls.append(_name)
            raise AssertionError("forbidden call in youtube branch: " + _name)
        monkeypatch.setattr(mod, name, forbidden)
    return calls


class DispatcherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="radio-dispatch-test-")
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.queue_dir = root / "radio_dj"
        self.req_dir = root / "radio_requests"
        self.res_dir = root / "radio_results"
        self.air_root = root / "music"
        for d in (self.queue_dir, self.req_dir, self.res_dir, self.air_root):
            d.mkdir(parents=True, exist_ok=True)

        self.mp = MonkeyPatch()
        self.addCleanup(self.mp.undo)
        for name, value in (
            ("RADIO_QUEUE_DIR", self.queue_dir),
            ("RADIO_QUEUE_FILE", self.queue_dir / "queue.json"),
            ("RADIO_REQ_DIR", self.req_dir),
            ("RADIO_RES_DIR", self.res_dir),
            ("RADIO_RES_FILE", root / "radio_result.json"),
            ("RADIO_REQ_FILE", root / "radio_request.json"),
            ("RADIO_DEDUP_FILE", root / "radio_dedup.json"),
            ("RADIO_QUEUE_FILE_OUT", root / "radio_queue.txt"),
        ):
            self.mp.setenv(name, str(value))

        # importlib + monkeypatch: свежий экземпляр модуля для каждого теста.
        name = "_staged_dispatch_%s" % id(self)
        spec = importlib.util.spec_from_file_location(name, DISPATCH)
        self.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.mod)
        self.mp.setattr(self.mod, "AIR_ROOT", self.air_root)
        self.mp.setattr(self.mod.shutil, "chown", lambda *a, **kw: None)
        self.mp.setattr(self.mod, "stream_candidate_playable", lambda url: True)

    def queue_items(self):
        p = self.queue_dir / "queue.json"
        if not p.is_file():
            return []
        return json.loads(p.read_text(encoding="utf-8")).get("items", [])

    def result(self, rid):
        p = self.res_dir / (rid + ".json")
        return json.loads(p.read_text(encoding="utf-8"))

    def test_dedup_reload_and_expiry(self):
        from unittest.mock import patch
        d = self.mod
        with patch.object(d.time, "time", return_value=100):
            self.assertFalse(d.is_duplicate(42, "Song", ""))
        d._recent_requests.clear()
        d.ensure_request_dirs()
        with patch.object(d.time, "time", return_value=109):
            self.assertTrue(d.is_duplicate(42, "Song", ""))
            self.assertFalse(d.is_duplicate(43, "Song", ""))
        with patch.object(d.time, "time", return_value=110):
            self.assertFalse(d.is_duplicate(42, "Song", ""))

    def test_only_public_request_stores_announcement_name(self):
        import sys
        from unittest.mock import patch
        (self.queue_dir / "announce_requests.json").write_text('{"enabled":true}')
        with patch.object(sys, "path", [str(STAGING), *sys.path]):
            for i, flag in enumerate([False, True, None, "0"]):
                req = dict(uid=i+1, nick="Listener", title="Song", priv=flag, url=URL)
                self.mod.process_one(req, "req-" + str(i))
                rows = self.queue_items()
                self.assertEqual(rows[-1].get("announcement_name"), "Listener" if i == 0 else None)
                rows[-1]["state"] = "done"
                self.mod.queue_save({"items": rows})

    def test_booth_origin_and_active_video_duplicate(self):
        d = self.mod
        req = {"origin": "pult", "uid": 0, "title": "Song", "url": URL}
        d.process_one(req, "dj")
        queued = self.queue_items()
        self.assertEqual(queued[0]["origin"], "pult")
        other = d.queue_add(URL, request_id="other", kind="youtube", video_id=VIDEO_ID)
        self.assertTrue(other["duplicate"])
        self.assertEqual(other["id"], queued[0]["id"])
        queued[0]["state"] = "done"
        d.queue_save({"items": queued})
        again = d.queue_add(URL, request_id="again", kind="youtube", video_id=VIDEO_ID)
        self.assertNotEqual(again["id"], queued[0]["id"])

    def test_explicit_youtube_url_queues_link_without_download(self):
        calls = forbid(self.mod, self.mp, DOWNLOAD_PATH)
        # Никакого subprocess (в т.ч. yt-dlp -J) в YouTube-ветке.
        forbid(self.mod.subprocess, self.mp, ("run", "Popen"))
        rid = "yt-ok"
        req = {
            "id": rid,
            "uid": 42,
            "nick": "tester",
            "phrase": "@avoska Поставь " + URL,
            "url": URL,
            "title": "Never Gonna Give You Up",
            "artist": "Rick Astley",
        }
        self.assertEqual(0, self.mod.process_one(req, rid))

        self.assertEqual([], calls)
        items = self.queue_items()
        self.assertEqual(1, len(items))
        item = items[0]
        self.assertEqual("youtube", item["kind"])
        self.assertEqual(VIDEO_ID, item["video_id"])
        self.assertEqual(URL, item["uri"])
        self.assertEqual("Rick Astley", item["artist"])
        self.assertIn("Never Gonna Give You Up", item["title"])
        self.assertEqual("youtube:" + VIDEO_ID, item["identity"])
        self.assertEqual("42", item["requester_uid"])
        self.assertEqual(rid, item["request_id"])
        self.assertEqual("pending", item["state"])
        blob = json.dumps(item, ensure_ascii=False).lower()
        self.assertNotIn("googlevideo", blob)
        self.assertNotIn("stream", blob)
        # Ни файлов, ни симлинков не создано в эфирном дереве.
        self.assertEqual([], list(self.air_root.rglob("*")))

        res = self.result(rid)
        for key in ("id", "ok", "err", "rel", "phrase", "reply", "title",
                    "queue_id", "uid", "nick", "kind", "video_id"):
            self.assertIn(key, res, key)
        self.assertTrue(res["ok"])
        self.assertEqual("", res["err"])
        self.assertEqual("", res["rel"])
        self.assertEqual("youtube", res["kind"])
        self.assertEqual(VIDEO_ID, res["video_id"])
        self.assertEqual(item["id"], res["queue_id"])
        self.assertEqual(42, res["uid"])
        self.assertEqual("tester", res["nick"])
        self.assertIn("Добавил в очередь", res["reply"])

    def test_text_phrase_queues_stream_without_download(self):
        calls = forbid(self.mod, self.mp, (
            "download", "download_with_retry", "fetch_from_sources",
            "air_track_path", "validate", "fix_audio_tags", "normalize_audio",
        ))
        # Никакого subprocess (в т.ч. yt-dlp -J) в текстовой ветке.
        forbid(self.mod.subprocess, self.mp, ("run", "Popen"))
        self.mp.setattr(self.mod, "stream_candidate_playable", lambda u: True)
        # Поиск: YouTube отдаёт несколько исходных ссылок, остальные источники пусты.
        self.mp.setattr(self.mod, "search_youtube",
                        lambda q, limit=12: [URL, "https://www.youtube.com/watch?v=other"])
        for name in (
            "search_soundcloud", "search_bandcamp", "search_audius",
            "search_openverse", "search_ccmixter", "search_internet_archive",
            "search_wikimedia", "search_videos_domain",
        ):
            self.mp.setattr(self.mod, name, lambda *a, **kw: [])

        rid = "text-2"
        req = {"id": rid, "uid": 7, "nick": "textuser",
               "phrase": "Поставь сектор газа пора домой"}
        self.assertEqual(0, self.mod.process_one(req, rid))

        self.assertEqual([], calls)
        items = self.queue_items()
        self.assertEqual(1, len(items))
        item = items[0]
        # Исходная ссылка с kind=youtube; прямую stream-ссылку разрешит фидер.
        self.assertEqual("youtube", item["kind"])
        self.assertEqual(VIDEO_ID, item["video_id"])
        self.assertEqual(URL, item["uri"])
        self.assertEqual(rid, item["request_id"])
        self.assertEqual("pending", item["state"])
        self.assertNotIn("googlevideo", json.dumps(item, ensure_ascii=False).lower())
        # Закачки не было: в эфирном дереве нет ни файла, ни симлинка.
        self.assertEqual([], list(self.air_root.rglob("*")))

        res = self.result(rid)
        self.assertTrue(res["ok"])
        self.assertEqual("", res["err"])
        self.assertEqual("", res["rel"])
        self.assertEqual("youtube", res["kind"])
        self.assertEqual("youtube", res["source"])
        self.assertEqual(URL, res["uri"])
        self.assertIn("title", res)
        self.assertEqual(item["id"], res["queue_id"])

    def test_text_search_failure_separate_error(self):
        calls = forbid(self.mod, self.mp, (
            "download", "download_with_retry", "fetch_from_sources",
            "air_track_path", "validate", "fix_audio_tags", "normalize_audio",
        ))
        forbid(self.mod.subprocess, self.mp, ("run", "Popen"))
        # Все поисковики пусты: ошибка поиска, а не закачки.
        for name in (
            "search_youtube", "search_soundcloud", "search_bandcamp",
            "search_audius", "search_openverse", "search_ccmixter",
            "search_internet_archive", "search_wikimedia",
            "search_videos_domain",
        ):
            self.mp.setattr(self.mod, name, lambda *a, **kw: [])

        rid = "text-fail"
        req = {"id": rid, "uid": 8, "nick": "textuser",
               "phrase": "совсем неизвестная песня"}
        self.assertEqual(0, self.mod.process_one(req, rid))

        self.assertEqual([], calls)
        self.assertEqual([], self.queue_items())
        res = self.result(rid)
        self.assertFalse(res["ok"])
        self.assertTrue(res["err"].startswith("поиск:"), res["err"])
        self.assertNotIn("закачка", res["err"])

    def test_youtube_queue_failure_keeps_result_schema(self):
        calls = forbid(self.mod, self.mp, DOWNLOAD_PATH)

        def fail(*_a, **_kw):
            return {"ok": False, "err": "очередь недоступна"}

        self.mp.setattr(self.mod, "queue_add", fail)
        rid = "yt-fail"
        req = {"id": rid, "uid": 9, "nick": "failuser",
               "phrase": "@avoska Поставь " + URL, "url": URL}
        self.assertEqual(0, self.mod.process_one(req, rid))

        self.assertEqual([], calls)
        self.assertEqual([], self.queue_items())
        res = self.result(rid)
        for key in ("id", "ok", "err", "rel", "phrase", "reply",
                    "queue_id", "uid", "nick", "kind", "video_id"):
            self.assertIn(key, res, key)
        self.assertFalse(res["ok"])
        self.assertIn("очередь недоступна", res["err"])
        self.assertEqual("", res["queue_id"])
        self.assertEqual("youtube", res["kind"])
        self.assertEqual(VIDEO_ID, res["video_id"])
        self.assertTrue(res["reply"].startswith("Не поставил:"))


    def test_youtube_without_title_uses_video_id_in_reply(self):
        calls = forbid(self.mod, self.mp, DOWNLOAD_PATH)
        rid = "yt-no-title"
        req = {
            "id": rid, "uid": 11, "nick": "notitle",
            "phrase": "@avoska Поставь " + URL, "url": URL,
        }
        self.assertEqual(0, self.mod.process_one(req, rid))

        self.assertEqual([], calls)
        want = "YouTube " + VIDEO_ID
        res = self.result(rid)
        self.assertTrue(res["ok"])
        self.assertEqual(want, res["title"])
        self.assertIn("«" + want + "»", res["reply"])
        self.assertNotIn("«»", res["reply"])
        self.assertNotIn("stream_id", res)
        items = self.queue_items()
        self.assertEqual(1, len(items))
        self.assertEqual(want, items[0]["title"])
        self.assertEqual("youtube", items[0]["kind"])

    def test_result_obj_has_no_dead_stream_id_param(self):
        import inspect
        params = inspect.signature(self.mod.result_obj).parameters
        self.assertNotIn("stream_id", params)
        self.assertIn("video_id", params)


if __name__ == "__main__":
    unittest.main()
