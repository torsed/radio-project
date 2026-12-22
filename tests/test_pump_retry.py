import os, tempfile, unittest
from pathlib import Path
import importlib.util
import sys
from unittest.mock import patch

STAGING = Path(__file__).resolve().parents[1] / 'staging'
TMP = tempfile.TemporaryDirectory(prefix='pump-retry-test-')
unittest.addModuleCleanup(TMP.cleanup)
ROOT = Path(TMP.name)
for folder in ('events', 'results'):
    (ROOT / folder).mkdir()
spec = importlib.util.spec_from_file_location('pump_retry', STAGING / 'radio-queue-pump.py')
m = importlib.util.module_from_spec(spec)
with patch.object(sys, 'path', [str(STAGING), *sys.path]), patch.dict(os.environ, {
    'BASE': str(ROOT), 'STREAM_EVENT_DIR': str(ROOT / 'events'),
    'SOCK': str(ROOT / 'liq.sock'), 'LOG': str(ROOT / 'pump.log'),
    'RADIO_RES_DIR': str(ROOT / 'results'),
    'RECOVERY_SEC': '0', 'SOCKET_PAUSE': '0', 'FEEDER_TIMEOUT': '0.2',
}):
    spec.loader.exec_module(m)


class PumpEventTest(unittest.TestCase):
    def test_no_event_terminal_status_is_not_false_error(self):
        it = {'id': 'DJ-x', 'state': 'claiming', 'stream_id': 'sid-1',
              'stream_attempts': 1, 'claimed_at': '2026-01-01T00:00:00+0100',
              'uri': 'https://www.youtube.com/watch?v=dQw4w9WgXcQ', 'title': 'x'}
        changed, retries = m.apply_poll_results(
            {'items': [it]},
            [{'id': 'DJ-x', 'sid': 'sid-1', 'status': 'error', 'retry_if_absent': True}])
        self.assertTrue(changed)
        self.assertEqual(it['state'], 'claiming')
        self.assertEqual(it['stream_attempts'], 2)
        self.assertEqual(len(retries), 1)

    def test_skip_event_is_terminal_without_retry(self):
        (ROOT / 'events' / 'sid-2.jsonl').write_text(
            '{"ts":"x","event":"SKIP","stream_id":"sid-2","error":"bad"}\n')
        it = {'id': 'DJ-y', 'state': 'claiming', 'stream_id': 'sid-2',
              'stream_attempts': 1, 'claimed_at': '2026-01-01T00:00:00+0100',
              'uri': 'https://www.youtube.com/watch?v=dQw4w9WgXcQ', 'title': 'y'}
        changed, retries = m.apply_poll_results(
            {'items': [it]},
            [{'id': 'DJ-y', 'sid': 'sid-2', 'status': 'error', 'retry_if_absent': True}])
        self.assertTrue(changed)
        self.assertEqual(it['state'], 'error')
        self.assertEqual(it['error'], 'stream skipped: bad')
        self.assertEqual(retries, [])


class SnapshotTests(unittest.TestCase):
    def test_same_tick_observes_replacement(self):
        m.save({"items":[]})
        cache = m.TickQueue()
        with patch.object(m, "load", wraps=m.load) as read:
            for _ in range(100):
                self.assertEqual(cache.read()["items"], [])
            self.assertEqual(read.call_count, 1)
            m.save({"items":[{"id":"DJ"}]})
            self.assertEqual(cache.read()["items"][0]["id"], "DJ")
            self.assertEqual(read.call_count, 2)


    def test_bad_file_batch(self):
        bad = ROOT / "bad.mp3"
        bad.write_bytes(b"not audio")
        empty = ROOT / "empty.mp3"
        empty.touch()
        with patch.dict(os.environ, {"RADIO_PROBE_FFMPEG":"ffmpeg"}), patch.object(
                m.subprocess, "run", return_value=m.subprocess.CompletedProcess([],1,b"")) as probe:
            for i in range(100):
                path = (bad, empty, ROOT / "missing")[i % 3]
                self.assertTrue(m.local_file_error(str(path)))
            self.assertEqual(probe.call_count, 34)


if __name__ == '__main__':
    unittest.main()
