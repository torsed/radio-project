"""Loopback HTTP origin, simulated resolver, real staging feeder and FFmpeg."""
import http.server
import os
import shutil
import threading
import time


def serve(handler, port=0):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}"


def start(run, load):
    class Origin(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            data = samples.get(self.path)
            if data is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            for offset in range(0, len(data), 4096):
                self.wfile.write(data[offset:offset+4096])
                time.sleep(0.01)

        def log_message(self, *args):
            pass

    samples = {}
    origin = serve(Origin)
    resolver = run / "resolver"
    resolver.write_text('#!/usr/bin/env python3\nimport json,sys\nprint(json.dumps({"url":sys.argv[-1]}))\n')
    resolver.chmod(0o700)
    os.environ.update(HYBRID_TEST_RESOLVER=str(resolver), HYBRID_METADATA_MODE="id3",
                      HYBRID_EVENT_DIR=str(run/"events"), FFMPEG_BIN=shutil.which("ffmpeg"),
                      NO_PROXY="127.0.0.1", no_proxy="127.0.0.1")
    feeder = load("stream-feeder")
    url = serve(feeder.H, 29809)
    os.environ.update(FEEDER_URL=url+"/enqueue", FEEDER_STATUS_URL=url+"/status")
    return origin, samples
