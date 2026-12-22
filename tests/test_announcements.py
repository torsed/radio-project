import importlib.util
import json
import socket
import tempfile
import threading
import unittest
import wave
from pathlib import Path

STAGING = Path(__file__).resolve().parents[1] / "staging"
spec = importlib.util.spec_from_file_location("speech", STAGING / "radio_announcements.py")
speech = importlib.util.module_from_spec(spec)
spec.loader.exec_module(speech)


class Announcements(unittest.TestCase):
    def test_public_only(self):
        for i in range(100):
            request = dict(uid=i+1, nick="Listener", priv=bool(i % 2))
            self.assertEqual(speech.public_name(request), "" if i % 2 else "Listener")
        for value in (None, "0", "false", 1, True):
            self.assertFalse(speech.public_name(dict(uid=1, nick="Test", priv=value)))
        self.assertFalse(speech.public_name(dict(uid=1, nick="Test", priv=0, origin="pult")))

    def test_local_service_and_cancel(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "voice").mkdir()
            item = dict(request_id="r", stream_id="s", announcement_name="Listener", state="handing")
            self.assertFalse(speech.announcement(root, item))
            (root / "announce_requests.json").write_text('{"enabled":true}')
            item["cancel_requested"] = True
            self.assertFalse(speech.announcement(root, item))
            item["cancel_requested"] = False
            (root / "queue.json").write_text(json.dumps({"items":[item]}))
            self.assertIsNone(speech.stream_intro(root,"unrelated"))
            with socket.socket(socket.AF_UNIX) as server:
                server.bind(str(root / "voice.sock"))
                server.listen()
                server.settimeout(3)

                def serve():
                    with server.accept()[0] as client:
                        payload = json.loads(client.makefile("rb").readline())
                        with wave.open(payload["path"], "wb") as w:
                            w.setparams((1,2,16000,0,"NONE",""))
                            w.writeframes(bytes(3200))
                        client.sendall(b'{"ok":true}\n')

                worker = threading.Thread(target=serve)
                worker.start()
                result = speech.stream_intro(root,"s")
                worker.join()
                self.assertTrue(result.is_file())
