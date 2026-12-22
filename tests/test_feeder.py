#!/usr/bin/env python3
"""Изолированные тесты staging-фидера YouTube-потока.

Запуск: python3 -m unittest discover -s tests -p 'test_feeder.py' -v
Все временные файлы и stubs живут в tempdir; production не трогается.
"""
import importlib.util
import json
import os
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import urllib.error
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
STAGING = HERE.parent / "staging"
FEEDER = STAGING / "radio-stream-feeder.py"
TMP_ROOT = Path(tempfile.gettempdir())

RESOLVER = '''import json
print(json.dumps({
  "formats": [{"format_id": "140", "url": "http://127.0.0.1/fake.mp3"}],
  "title": "Res_Title", "artist": "Res_Artist"}))
'''

ENCODER = '''import os, sys, time
open(os.environ["ENCODER_PID"], "w").write(str(os.getpid()))
for _ in range(200):
    sys.stdout.buffer.write(b"X" * 1024); sys.stdout.buffer.flush()
    time.sleep(0.05)
'''


class StubLiquidsoap:
    """UNIX-socket stub, принимающий команды yt.meta."""

    def __init__(self, path):
        self.path = str(path)
        self.lines = []
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                try:
                    line = self.rfile.readline().decode("utf-8", "replace").strip()
                    outer.lines.append(line)
                    self.wfile.write(b"OK\n")
                    self.wfile.flush()
                except Exception:
                    pass

        self.server = socketserver.ThreadingUnixStreamServer(self.path, Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        try:
            os.unlink(self.path)
        except OSError:
            pass


class FeederTest(unittest.TestCase):
    def setUp(self):
        TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.work = Path(tempfile.mkdtemp(prefix="f-", dir=str(TMP_ROOT)))
        self.events = self.work / "events"
        self.events.mkdir(parents=True)
        # AF_UNIX path limit is 108 bytes; keep this short under tempdir.
        self.liq_path = self.work / "s"
        self.liq = StubLiquidsoap(self.liq_path)
        self.pid_file = self.work / "encoder.pid"

        self.saved_env = {}
        overrides = {
            "HYBRID_EVENT_DIR": str(self.events),
            "HYBRID_METADATA_MODE": "socket",
            "HYBRID_LIQ_SOCK": str(self.liq_path),
            "HYBRID_SILENCE_SEC": "0",
            "HYBRID_RATE": "0",
            "HYBRID_MAX_JOBS": "3",
            "HYBRID_TEST_RESOLVER": str(self._script("resolver.py", RESOLVER)),
            "HYBRID_TEST_ENCODER": str(self._script("encoder.py", ENCODER)),
            "ENCODER_PID": str(self.pid_file),
        }
        for k, v in overrides.items():
            self.saved_env[k] = os.environ.get(k)
            os.environ[k] = v
        self.addCleanup(self._restore_env)

        name = "_staged_feeder_%s" % id(self)
        spec = importlib.util.spec_from_file_location(name, FEEDER)
        self.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.mod)
        self.addCleanup(self.liq.stop)
        self.addCleanup(lambda: shutil.rmtree(str(self.work), ignore_errors=True))

    def _restore_env(self):
        for k, v in self.saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _script(self, name, body):
        p = self.work / name
        p.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
        p.chmod(0o755)
        return p

    # ----- helpers -------------------------------------------------------
    def event_rows(self, sid):
        p = self.events / (self.mod.safe_sid(sid) + ".jsonl")
        if not p.exists():
            return []
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]

    def start_http(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self.mod.H)
        self.http_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.http_thread.start()
        self.addCleanup(self._stop_http)
        return "http://127.0.0.1:%d" % self.httpd.server_port

    def _stop_http(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.http_thread.join(timeout=3)

    def request(self, url, data=None):
        if data is None:
            req = urllib.request.Request(url)
        else:
            raw = json.dumps(data).encode("utf-8")
            req = urllib.request.Request(url, data=raw,
                                         headers={"Content-Type": "application/json"},
                                         method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read().decode("utf-8", "replace") or "{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8", "replace") or "{}")

    # ----- tests ---------------------------------------------------------
    def test_id3_one_response_per_track_without_socket_metadata(self):
        self.mod.ID3_MODE = True
        self.mod.MIN_AUDIO_BYTES = 1
        # A slow response must still start with ID3, not keepalive MP3 frames.
        self.mod.SILENCE = b"keepalive"
        self._script("encoder.py", "import sys,time; time.sleep(0.3); "
                     "sys.stdout.buffer.write(b'ID3' + b'x'*4096)")
        base = self.start_http()
        for sid in ("first", "second"):
            self.assertEqual(self.request(base + "/enqueue", {
                "url": "http://127.0.0.1/sample", "stream_id": sid, "title": sid
            })[0], 200)
        for sid in ("first", "second"):
            with urllib.request.urlopen(base + "/stream", timeout=5) as response:
                self.assertEqual(response.read(), b"ID3" + b"x"*4096)
            self.assertEqual([e["event"] for e in self.event_rows(sid)],
                             ["RESOLVING", "START", "END"])
        self.assertEqual(self.liq.lines, [])

    def test_default_metadata_follows_audio_write(self):
        self.assertFalse(self.mod.ID3_MODE)
        self.mod.MIN_AUDIO_BYTES = 1
        self._script("encoder.py", "import sys; sys.stdout.buffer.write(b'x'*4096)")
        base = self.start_http()
        sid = "legacy"
        self.request(base + "/enqueue", {
            "url": "http://127.0.0.1/sample", "stream_id": sid, "title": "Track A"
        })
        written = []
        lines = self.liq.lines

        class Sink:
            def write(self, data):
                written.append((len(data), list(lines)))

        handler = self.mod.H.__new__(self.mod.H)
        handler.wfile = Sink()
        handler._stream()
        self.assertEqual(written[0][1], [])
        self.assertEqual(len(lines), 1)
        self.assertEqual([e["event"] for e in self.event_rows(sid)],
                         ["RESOLVING", "START", "META_SENT", "END"])

    def test_repeat_and_atomic_expiry(self):
        base = self.start_http()
        for i in range(100):
            sid = "test-" + str(i)
            for _ in range(2):
                self.assertEqual(self.request(base + "/enqueue", {"url":"local", "stream_id":sid})[0], 200)
            self.assertEqual(len(self.mod.jobs), 1)
            self.assertTrue(self.request(base + "/expire?stream_id=" + sid, {})[1]["expired"])
            self.assertFalse(self.mod.jobs)
        self.mod.current = {"stream_id":"live"}
        self.assertFalse(self.request(base + "/expire?stream_id=live", {})[1]["expired"])

    def test_a_safe_sid_is_collision_free(self):
        self.assertNotEqual(self.mod.safe_sid("a/b"), self.mod.safe_sid("a_b"))
        self.assertNotEqual(self.mod.safe_sid("a%2Fb"), self.mod.safe_sid("a/b"))
        self.assertNotIn("/", self.mod.safe_sid("a/b"))
        self.assertEqual(self.mod.safe_sid(""), "unknown")

    def test_b_event_writer_fsync_and_typeerror(self):
        job = {"id": "J1", "stream_id": "sid/one"}
        self.mod.write_event("META_SENT", job, error="", payload=object())
        rows = self.event_rows("sid/one")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["event"], "META_SENT")
        self.assertEqual(rows[0]["stream_id"], "sid/one")
        self.assertFalse(list(STAGING.glob("feeder-errors.jsonl")))

    def test_c_status_states_queued_resolving_done_error_absent(self):
        base = self.start_http()
        code, ack = self.request(base + "/enqueue", {"url": "https://yt/x", "stream_id": "status-1"})
        self.assertEqual(code, 200)
        self.assertTrue(ack["ok"])
        job = {"stream_id": "status-1", "id": ack["id"]}
        self.assertEqual(self.request(base + "/status?stream_id=status-1")[1]["state"], "queued")
        self.mod.set_state(job, "resolving")
        self.mod.write_event("RESOLVING", job, error="", state="resolving")
        self.assertEqual(self.request(base + "/status?stream_id=status-1")[1]["state"], "resolving")
        self.assertEqual(self.event_rows("status-1")[-1]["state"], "resolving")
        for st in ("playing", "done", "error"):
            self.mod.set_state(job, st)
            self.assertEqual(self.request(base + "/status?stream_id=status-1")[1]["state"], st)
        self.assertEqual(self.request(base + "/status?stream_id=never")[1]["state"], "absent")

    def test_d_body_cap_and_max_jobs(self):
        base = self.start_http()
        code, ack = self.request(base + "/enqueue", {"url": "u" * (70 * 1024)})
        self.assertEqual(code, 413)
        self.assertFalse(ack["ok"])
        for i in range(3):
            code, ack = self.request(base + "/enqueue",
                                     {"url": "https://yt/x", "stream_id": "lim-%d" % i})
            self.assertEqual(code, 200, ack)
        code, ack = self.request(base + "/enqueue", {"url": "https://yt/x", "stream_id": "lim-3"})
        self.assertEqual(code, 503)
        self.assertEqual(len(self.mod.jobs), 3)
        self.assertLessEqual(self.request(base + "/status")[1]["queue"], 3)
        for i in range(30):
            self.mod.set_state({"stream_id": "old-%d" % i}, "done")
        with self.mod.lock:
            self.mod.prune_states_locked()
        self.assertLessEqual(len(self.mod.states), self.mod.MAX_JOBS)

    def test_e_yt_meta_caller_success_and_error(self):
        job = {"id": "M1", "stream_id": "meta-1", "title": "My Title", "artist": "My Artist"}
        self.assertTrue(self.mod.send_yt_meta(job))
        self.assertEqual(self.liq.lines, ["yt.meta My_Title My_Artist"])
        sent = [r for r in self.event_rows("meta-1") if r["event"] == "META_SENT"]
        self.assertEqual(len(sent), 1)
        self.assertIn("yt.meta", sent[0]["cmd"])
        self.liq.stop()
        self.assertFalse(self.mod.send_yt_meta(job))
        errs = [r for r in self.event_rows("meta-1") if r["event"] == "META_ERROR"]
        self.assertEqual(len(errs), 1)

    def test_f_client_disconnect_kills_encoder_and_logs_skip(self):
        job = {
            "id": "D1", "stream_id": "dc-1", "url": "https://yt/dc",
            "title": "D_Title", "artist": "D_Artist", "request_id": "",
            "_skip": threading.Event(), "_skip_logged": False, "_resolve_proc": None,
        }
        self.mod.jobs.append(job)
        self.mod.states["dc-1"] = "queued"

        class DeadWfile:
            def write(self, data):
                raise BrokenPipeError("client gone")

        fake = self.mod.H.__new__(self.mod.H)
        fake.wfile = DeadWfile()
        fake._write_silence = lambda seconds: None
        fake._stream()

        rows = self.event_rows("dc-1")
        kinds = [r["event"] for r in rows]
        self.assertNotIn("META_SENT", kinds)
        self.assertNotIn("START", kinds)
        self.assertEqual(kinds[-1], "SKIP")
        self.assertIn("client disconnect", rows[-1]["error"])
        self.assertEqual(self.mod.states["dc-1"], "error")

        pid = int(self.pid_file.read_text(encoding="utf-8"))
        deadline = time.monotonic() + 4
        dead = False
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                dead = True
                break
            time.sleep(0.05)
        self.assertTrue(dead, "ffmpeg/encoder left orphaned after disconnect")


if __name__ == "__main__":
    unittest.main(verbosity=2)
