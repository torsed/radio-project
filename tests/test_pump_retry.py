import os, tempfile, unittest
from pathlib import Path
import importlib.util

ROOT = Path(tempfile.mkdtemp(prefix='pump-retry-test-'))
os.environ.update({
    'BASE': str(ROOT), 'STREAM_EVENT_DIR': str(ROOT / 'events'),
    'SOCK': str(ROOT / 'liq.sock'), 'LOG': str(ROOT / 'pump.log'),
    'RADIO_RES_DIR': str(ROOT / 'results'),
    'RECOVERY_SEC': '0', 'SOCKET_PAUSE': '0', 'FEEDER_TIMEOUT': '0.2',
})
for d in ('events', 'results'):
    (ROOT / d).mkdir(exist_ok=True)
spec = importlib.util.spec_from_file_location(
    'pump_retry', '/home/hermes/share/youtube-hybrid-staging/20261128-133500/staging/radio-queue-pump.py')
m = importlib.util.module_from_spec(spec)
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


if __name__ == '__main__':
    unittest.main()
