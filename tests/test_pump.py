#!/usr/bin/env python3
"""Task C tests: staged radio-queue-pump, unified order + stream recovery.

Запуск: python3 -m unittest discover -s tests -p 'test_pump.py' -v
Временные файлы размещаются в системном каталоге для тестов.
"""
import json
import os
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
STAGING = HERE.parent
PUMP = Path(os.environ.get("PUMP_PATH") or str(STAGING / "radio-queue-pump.py"))
if not PUMP.exists():
    PUMP = STAGING / "staging" / "radio-queue-pump.py"
TMP_ROOT = Path(tempfile.gettempdir())


def item(iid, kind, created, **kw):
    d = {
        "id": iid, "kind": kind, "uri": ("https://yt/%s" % iid) if kind == "youtube" else ("/srv/radio/music/%s.mp3" % iid),
        "title": iid, "request_id": "", "identity": iid, "state": "pending",
        "rid": "", "error": "", "created": created, "updated": "",
    }
    d.update(kw)
    return d


def make_feeder_handler(feeder):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, code, obj):
            raw = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except Exception:
                pass

        def do_POST(self):
            if self.path.startswith("/expire?"):
                sid = self.path.partition("stream_id=")[2]
                if getattr(feeder, "expire", False):
                    return self.reply(200, {"stream_id": sid, "expired": True})
                return self.reply(404, {})
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n).decode("utf-8", "replace")
            try:
                d = json.loads(body or "{}")
            except Exception:
                d = {}
            feeder.enqueues.append(d)
            feeder.order.append(("enqueue", d.get("item")))
            sid = d.get("stream_id")
            if feeder.drop_reply:
                feeder.active.add(sid)
                self.close_connection = True
                return
            if feeder.nack:
                self.reply(503, {"ok": False, "error": "feeder down"})
            elif feeder.ack_response is not None:
                self.reply(200, feeder.ack_response)
            else:
                feeder.active.add(sid)
                self.reply(200, {"ok": True, "stream_id": sid})

        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            sid = (q.get("stream_id") or [""])[0]
            feeder.status_polls.append(sid)
            if sid in feeder.status_404:
                self.reply(404, {"error": "not found"})
                return
            state = feeder.status_overrides.get(
                sid, "playing" if sid in feeder.active else "absent")
            self.reply(200, {"stream_id": sid, "state": state})
    return H


class FakeFeeder:
    def __init__(self, order):
        self.enqueues = []
        self.status_polls = []
        self.active = set()
        self.status_overrides = {}
        self.status_404 = set()
        self.drop_reply = False
        self.ack_response = None
        self.order = order
        self.nack = False
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_feeder_handler(self))
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:%d" % self.httpd.server_port

    def restart(self):
        """Потеря всех stream после рестарта фидера."""
        self.active.clear()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)


class FakeLiquidsoap:
    def __init__(self, sock_path, journal_dir, order):
        self.sock_path = sock_path
        self.journal_dir = journal_dir
        self.order = order
        self.commands = []
        self.length = "0"
        self.rid = 10
        self.seq = 0
        outer = self

        class H(socketserver.StreamRequestHandler):
            def send(self, text):
                try:
                    self.wfile.write(text.encode())
                except Exception:
                    pass

            def handle(self):
                try:
                    line = self.rfile.readline().decode("utf-8", "replace").strip()
                except Exception:
                    return
                outer.commands.append(line)
                if line == "djs.length":
                    self.send(outer.length + "\n")
                elif line.startswith("djs.push_named "):
                    parts = line.split(" ", 2)
                    iid = parts[1] if len(parts) > 1 else ""
                    outer.rid += 1
                    outer.order.append(("push", iid))
                    outer.write_journal("PUSH", iid, outer.rid)
                    outer.write_journal("ACCEPTED", iid, outer.rid)
                    self.send("OK queued %d\n" % outer.rid)
                else:
                    self.send("ERR unknown\n")

        self.server = socketserver.ThreadingUnixStreamServer(str(sock_path), H)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def write_journal(self, kind, iid, rid):
        self.seq += 1
        p = self.journal_dir / ("ev_%010d_%06d.txt" % (int(time.time()), self.seq))
        p.write_text("%s item=%s rid=%d uri=dummy\n" % (kind, iid, rid), encoding="utf-8")

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        try:
            self.sock_path.unlink()
        except Exception:
            pass


class PumpTest(unittest.TestCase):
    def setUp(self):
        TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.work = Path(tempfile.mkdtemp(prefix="pump-", dir=str(TMP_ROOT)))
        self.base = self.work / "radio_dj"
        self.journal = self.base / "journal"
        self.events = self.base / "stream_events"
        self.res_dir = self.work / "radio_results"
        self.journal.mkdir(parents=True)
        self.events.mkdir(parents=True)
        self.res_dir.mkdir(parents=True)
        self.queue = self.base / "queue.json"
        self.sock_path = self.work / "liquidsoap.sock"
        self.order = []
        self.feeder = FakeFeeder(self.order)
        self.liq = FakeLiquidsoap(self.sock_path, self.journal, self.order)
        self.env = os.environ.copy()
        self.env.update({
            "BASE": str(self.base),
            "SOCK": str(self.sock_path),
            "LOG": str(self.base / "pump.log"),
            "STREAM_EVENT_DIR": str(self.events),
            "FEEDER_URL": self.feeder.url + "/enqueue",
            "FEEDER_STATUS_URL": self.feeder.url + "/status",
            "SOCKET_PAUSE": "0.01",
            "RECOVERY_SEC": "30",
            "RADIO_RES_DIR": str(self.res_dir),
        })

    def tearDown(self):
        self.liq.close()
        self.feeder.close()
        shutil.rmtree(str(self.work), ignore_errors=True)

    # ----- helpers -------------------------------------------------------
    def write_state(self, items):
        for row in items:
            if row["uri"].startswith("/srv/radio/music/"):
                path = self.work / Path(row["uri"]).name
                path.write_bytes(b"fixture")
                row["uri"] = str(path)
        self.queue.write_text(json.dumps({"version": 1, "items": items}, ensure_ascii=False, indent=2), encoding="utf-8")

    def read_state(self):
        return json.loads(self.queue.read_text(encoding="utf-8"))

    def find(self, iid):
        return next(i for i in self.read_state()["items"] if i["id"] == iid)

    def tick(self):
        r = subprocess.run([sys.executable, str(PUMP)], env=self.env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, "pump failed: %s\n%s" % (r.stdout, r.stderr))
        return r

    def stream_event(self, sid, etype):
        with (self.events / (sid + ".jsonl")).open("a", encoding="utf-8") as f:
            f.write(json.dumps({"event": etype, "type": etype, "stream_id": sid, "ts": time.time()}) + "\n")

    def old_claim(self, iid):
        st = self.read_state()
        for it in st["items"]:
            if it["id"] == iid:
                it["claimed_at"] = "2020-01-01T00:00:00+0000"
        self.write_state(st["items"])

    # ----- scenarios -----------------------------------------------------
    def test_booth_first_then_round_robin_across_100_restarts(self):
        tracks = []
        for name, uid in (("A", "1"), ("B", "2")):
            tracks.extend(item(name + str(i), "file", "", requester_uid=uid)
                          for i in range(25))
        for i in range(25):
            tracks.append(item("text" + str(i), "youtube", "", origin="pult"))
            tracks.append(item("file" + str(i), "file", "", origin="pult"))
        self.write_state(tracks)
        expected = [name + str(i) for pair in (("text", "file"), ("A", "B"))
                    for i in range(25) for name in pair]
        for n, iid in enumerate(expected, 1):
            self.tick()
            self.assertEqual(len(self.order), n)
            self.assertEqual(self.order[-1][1], iid)
            if iid.startswith("text"):
                self.stream_event(self.find(iid)["stream_id"], "END")
            else:
                self.liq.write_journal("PLAY", iid, self.liq.rid)
        self.tick()
        self.assertTrue(all(x["state"] == "done" for x in self.read_state()["items"]))

    def test_new_dj_request_preserves_active_song_and_next_chat_turn(self):
        self.write_state([item("A1", "file", "", requester_uid=1),
                          item("A2", "file", "", requester_uid=1),
                          item("B", "file", "", requester_uid=2)])
        self.tick()
        state = self.read_state()
        state["items"].append(item("DJ", "file", "", origin="pult"))
        self.write_state(state["items"])
        self.tick()
        self.assertEqual(self.order, [("push", "A1")])
        for iid in ("A1", "DJ", "B"):
            self.liq.write_journal("PLAY", iid, self.liq.rid)
            self.tick()
        self.assertEqual([x[1] for x in self.order], ["A1", "DJ", "B", "A2"])

    def test_lost_reply_keeps_stream_id_until_confirmed(self):
        self.feeder.drop_reply = True
        self.write_state([item("T", "youtube", "", requester_uid=3)])
        self.tick()
        sid = self.feeder.enqueues[0]["stream_id"]
        self.assertEqual(self.find("T")["state"], "handing_unknown")
        self.old_claim("T")
        self.tick()
        self.assertEqual(self.find("T")["stream_id"], sid)
        self.stream_event(sid, "START")
        self.tick()
        self.assertEqual(self.read_state()["last_listener"], "3")
        self.stream_event(sid, "END")
        self.tick()
        self.assertEqual(self.find("T")["state"], "done")
        self.assertEqual(len(self.feeder.enqueues), 1)

    def test_a_youtube_file_youtube_strict_created_order(self):
        self.write_state([
            item("YT1", "youtube", "2026-11-28T10:00:00+0000"),
            item("FILE1", "file", "2026-11-28T10:00:01+0000"),
            item("YT2", "youtube", "2026-11-28T10:00:02+0000"),
        ])
        self.tick()  # only YT1 claimed, ACK -> handing; no waiting for playback
        self.assertEqual([x["item"] for x in self.feeder.enqueues], ["YT1"])
        self.assertEqual(self.order, [("enqueue", "YT1")])
        self.assertEqual(self.find("FILE1")["state"], "pending")
        self.assertEqual(self.find("YT2")["state"], "pending")

        sid1 = self.find("YT1")["stream_id"]
        self.assertTrue(sid1)
        self.assertEqual(self.find("YT1")["stream_attempts"], 1)
        self.stream_event(sid1, "END")
        self.tick()  # YT1 done -> FILE1 pushed strictly next
        self.assertEqual(self.find("YT1")["state"], "done")
        self.assertEqual(self.order, [("enqueue", "YT1"), ("push", "FILE1")])

        self.liq.write_journal("PLAY", "FILE1", self.liq.rid)
        self.tick()  # FILE1 done -> YT2 enqueued strictly next
        self.assertEqual(self.order, [
            ("enqueue", "YT1"), ("push", "FILE1"), ("enqueue", "YT2"),
        ])
        self.assertEqual([x["item"] for x in self.feeder.enqueues], ["YT1", "YT2"])

    def test_b_bad_youtube_skip_then_next_item(self):
        self.write_state([
            item("BAD", "youtube", "2026-11-28T10:00:00+0000"),
            item("NEXT", "file", "2026-11-28T10:00:01+0000"),
        ])
        self.tick()
        self.stream_event(self.find("BAD")["stream_id"], "SKIP")
        self.tick()
        bad = self.find("BAD")
        self.assertEqual(bad["state"], "error")
        self.assertIn("skip", bad["error"].lower())
        self.assertEqual(self.order, [("enqueue", "BAD"), ("push", "NEXT")])

    def test_c_feeder_restart_before_start_one_retry(self):
        self.write_state([item("YT1", "youtube", "2026-11-28T10:00:00+0000")])
        self.tick()
        sid1 = self.find("YT1")["stream_id"]
        self.assertEqual(len(self.feeder.enqueues), 1)

        self.feeder.restart()  # restart до START: нет событий, stream absent
        self.old_claim("YT1")
        self.tick()
        it = self.find("YT1")
        sid2 = it["stream_id"]
        self.assertEqual(len(self.feeder.enqueues), 2)
        self.assertNotEqual(sid1, sid2)
        self.assertEqual(it["stream_attempts"], 2)
        self.assertEqual(it["state"], "handing")
        self.assertEqual(self.feeder.enqueues[1]["stream_id"], sid2)

        # Второй раз автоматически не ретраим: попытки исчерпаны.
        self.feeder.restart()
        self.old_claim("YT1")
        self.tick()
        self.assertEqual(len(self.feeder.enqueues), 2)
        self.assertEqual(self.find("YT1")["state"], "error")

    def test_d_start_without_end_and_feeder_absent_error_no_reenqueue(self):
        self.write_state([item("YT1", "youtube", "2026-11-28T10:00:00+0000")])
        self.tick()
        sid = self.find("YT1")["stream_id"]
        self.stream_event(sid, "START")
        self.feeder.restart()
        self.tick()
        it = self.find("YT1")
        self.assertEqual(it["state"], "done")
        self.assertEqual(it["error"], "")
        self.assertEqual(len(self.feeder.enqueues), 1)
        self.old_claim("YT1")
        self.tick()
        self.assertEqual(len(self.feeder.enqueues), 1)

    def test_e_pump_restart_reconcile_without_repeated_play(self):
        self.write_state([
            item("YT1", "youtube", "2026-11-28T10:00:00+0000"),
            item("FILE0", "file", "2026-11-27T10:00:00+0000", state="handing", rid="7"),
        ])
        self.liq.write_journal("PLAY", "FILE0", 7)
        self.tick()  # YT1 -> handing; FILE0 -> done по PLAY из журнала
        sid = self.find("YT1")["stream_id"]
        self.stream_event(sid, "START")
        self.assertEqual(len(self.feeder.enqueues), 1)

        self.tick()  # новый процесс pump: reconcile START+active -> playing
        self.assertEqual(self.find("YT1")["state"], "playing")
        self.tick()  # ещё один рестарт pump: ничего не повторяем
        self.assertEqual(len(self.feeder.enqueues), 1)
        self.assertEqual([c for c in self.liq.commands if c.startswith("djs.push_named")], [])
        self.assertEqual(self.find("FILE0")["state"], "done")

    def test_f_active_stream_does_not_block_reconcile(self):
        self.write_state([
            item("ACTIVE", "youtube", "2026-11-28T10:00:00+0000", state="handing",
                 stream_id="st-active", stream_attempts=1, claimed_at="2026-11-28T10:00:00+0000"),
            item("SKIPPED", "youtube", "2026-11-28T10:00:01+0000", state="handing",
                 stream_id="st-skipped", stream_attempts=1, claimed_at="2026-11-28T10:00:01+0000"),
            item("NEXT", "file", "2026-11-28T10:00:02+0000"),
        ])
        self.feeder.active.add("st-active")
        self.stream_event("st-active", "START")
        self.stream_event("st-skipped", "SKIP")
        self.tick()
        # Активный поток НЕ должен помешать разбору соседней заявки.
        self.assertEqual(self.find("ACTIVE")["state"], "playing")
        self.assertEqual(self.find("SKIPPED")["state"], "error")
        self.assertEqual(len(self.feeder.enqueues), 0)
        self.assertEqual(self.feeder.status_polls, ["st-active"])

        self.stream_event("st-active", "END")
        self.tick()
        self.assertEqual(self.find("ACTIVE")["state"], "done")
        self.assertEqual(self.order, [("push", "NEXT")])


    # ----- status-vocabulary / retry-safety regressions ------------------
    def handing(self, sid, attempts=1, iid="YT1", with_start=True):
        kw = {
            "state": "handing", "stream_id": sid,
            "claimed_at": "2020-01-01T00:00:00+0000",
        }
        if attempts is not None:
            kw["stream_attempts"] = attempts
        self.write_state([item(iid, "youtube", "2026-11-28T10:00:00+0000", **kw)])
        if with_start:
            self.stream_event(sid, "START")

    def test_g_feeder_status_vocabulary(self):
        expected = {
            "done": "done", "error": "done", "absent": "done",
            "queued": "playing", "resolving": "playing", "playing": "playing",
        }
        for status, want in expected.items():
            with self.subTest(status=status):
                sid = "st-vocab-" + status
                self.feeder.enqueues.clear()
                self.feeder.status_overrides.clear()
                self.feeder.status_404.clear()
                self.handing(sid)
                self.feeder.status_overrides[sid] = status
                self.tick()
                it = self.find("YT1")
                self.assertEqual(it["state"], want, status)
                self.assertEqual(len(self.feeder.enqueues), 0)
                if status in ("done", "error", "absent"):
                    self.assertEqual(it["error"], "")

    def test_h_start_with_status_error_no_retry(self):
        sid = "st-start-error"
        self.handing(sid)
        self.feeder.status_overrides[sid] = "error"
        self.tick()
        it = self.find("YT1")
        self.assertEqual(it["state"], "done")
        self.assertEqual(len(self.feeder.enqueues), 0)
        self.old_claim("YT1")
        self.tick()
        self.assertEqual(len(self.feeder.enqueues), 0)
        self.assertEqual(self.find("YT1")["state"], "done")

    def test_second_attempt_waits_for_confirmed_expiry(self):
        sid = "waiting"
        self.handing(sid, attempts=2, with_start=False)
        self.feeder.status_overrides[sid] = "queued"
        self.tick()
        self.assertEqual(self.find("YT1")["state"], "handing")
        self.feeder.expire = True
        self.tick()
        self.assertEqual(self.find("YT1")["error"], "queue timeout")
        self.assertFalse(self.feeder.enqueues)

    def test_files_and_lost_play(self):
        rows = [item(name, "file", "") for name in ("missing","empty","broken","next")]
        for row in rows[:2]:
            row["uri"] = str(self.work / row["id"])
        (self.work / "empty").touch()
        self.write_state(rows)
        for _ in range(3):
            self.tick()
        self.assertEqual(self.order, [("push", "broken")])
        self.old_claim("broken")
        self.liq.length = "1"
        self.tick()
        self.assertEqual(len(self.order), 1)
        self.liq.length = "0"
        self.tick()
        self.assertEqual(self.order[-1], ("push","next"))
        for row in rows[:3]:
            self.assertEqual(self.find(row["id"])["state"], "error")

    def test_i_no_start_status_queued_no_second_enqueue(self):
        sid = "st-nostart-queued"
        self.handing(sid, with_start=False)
        self.feeder.status_overrides[sid] = "queued"
        self.tick()
        it = self.find("YT1")
        self.assertEqual(len(self.feeder.enqueues), 0)
        self.assertEqual(it["stream_id"], sid)
        self.assertEqual(it["stream_attempts"], 1)
        self.assertIn(it["state"], ("handing", "playing"))

    def test_j_no_start_other_live_states_no_second_enqueue(self):
        for status, want in (("resolving", "handing"), ("playing", "handing"),
                             ("done", "handing"), ("error", "handing")):
            with self.subTest(status=status):
                sid = "st-nostart-" + status
                self.feeder.enqueues.clear()
                self.feeder.status_overrides.clear()
                self.handing(sid, with_start=False)
                self.feeder.status_overrides[sid] = status
                self.tick()
                self.assertEqual(len(self.feeder.enqueues),
                                 1 if status in ("done", "error") else 0)
                self.assertEqual(self.find("YT1")["state"], want)

    def test_k_404_retry_failure_is_terminal_without_third_enqueue(self):
        sid = "st-404-retry"
        self.handing(sid, with_start=False)
        self.feeder.status_404.add(sid)
        self.feeder.nack = True          # повторный POST /enqueue провалился
        self.tick()
        it = self.find("YT1")
        self.assertEqual(it["state"], "error")
        self.assertEqual(it["stream_id"], "")
        self.assertEqual(it["stream_attempts"], 2)
        self.assertEqual(len(self.feeder.enqueues), 1)
        self.tick()
        self.assertEqual(len(self.feeder.enqueues), 1)

    def test_l_legacy_item_without_attempts_gets_no_third_enqueue(self):
        sid = "st-legacy"
        self.handing(sid, attempts=None, with_start=False)
        self.feeder.status_404.add(sid)
        self.tick()
        it = self.find("YT1")
        sid2 = it["stream_id"]
        self.assertEqual(len(self.feeder.enqueues), 1)
        self.assertEqual(it["stream_attempts"], 2)
        self.assertNotEqual(sid2, sid)
        self.feeder.status_404.add(sid2)
        self.old_claim("YT1")
        self.tick()
        self.assertEqual(len(self.feeder.enqueues), 1)
        self.assertEqual(self.find("YT1")["state"], "error")

    def test_m_falsy_ack_not_treated_as_success(self):
        for ack in ({"ok": 0}, {"ok": "false"}, {"ack": False}):
            with self.subTest(ack=ack):
                self.write_state([
                    item("YT1", "youtube", "2026-11-28T10:00:00+0000")
                ])
                self.feeder.enqueues.clear()
                self.feeder.ack_response = ack
                self.tick()
                it = self.find("YT1")
                self.assertEqual(it["state"], "pending")
                self.assertIn("nack", it["error"])
                self.assertEqual(len(self.feeder.enqueues), 1)
                self.feeder.ack_response = None


    def test_n_start_skip_writes_single_playback_result(self):
        rid = "r123_7_abcd"
        self.write_state([
            item("YT1", "youtube", "2026-11-28T10:00:00+0000",
                 request_id=rid, title="Трек"),
        ])
        self.tick()                       # ACK -> handing
        sid = self.find("YT1")["stream_id"]
        self.stream_event(sid, "START")
        self.stream_event(sid, "SKIP")
        self.tick()                       # SKIP -> error + playback result
        it = self.find("YT1")
        self.assertEqual("error", it["state"])

        files = sorted(self.res_dir.glob("*.playback.json"))
        self.assertEqual(1, len(files))
        self.assertEqual(rid + ".playback.json", files[0].name)
        d = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertEqual("playback", d["stage"])
        self.assertFalse(d["ok"])
        self.assertTrue(any(x in d["err"] for x in
                            ("поток прервался", "ошибка передачи аудио",
                             "не удалось получить URL потока", "не удалось открыть поток")))
        self.assertTrue(any(x in d["reply"] for x in
                            ("поток прервался", "ошибка передачи аудио",
                             "не удалось получить URL потока", "не удалось открыть поток")))
        self.assertIn("не поставила", d["reply"])
        self.assertEqual(rid, d["id"])
        self.assertEqual("Трек", d["title"])
        self.assertEqual("YT1", d["queue_id"])

        blob = files[0].read_bytes()
        self.tick()                       # второй тик не должен дублировать
        self.assertEqual(1, len(list(self.res_dir.glob("*.playback.json"))))
        self.assertEqual(blob, files[0].read_bytes())


if __name__ == "__main__":
    unittest.main(verbosity=2)
