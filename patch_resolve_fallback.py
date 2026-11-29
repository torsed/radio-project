from pathlib import Path
import shutil

src = '/usr/local/sbin/radio-stream-feeder.py'
dst = '/home/hermes/share/radio-project-bundle/staging/radio-stream-feeder.py'
shutil.copyfile(src, dst)

p = Path(dst)
s = p.read_text()

old = '''    for _attempt in (1, 2):
        if job.get("_skip") and job["_skip"].is_set():
            return "", "skipped"
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE)
            with lock:
                job["_resolve_proc"] = proc
            try:
                out, err = proc.communicate(timeout=RESOLVE_TIMEOUT)
'''
new = '''    for attempt_no in (1, 2):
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
'''
assert old in s, 'resolve loop anchor missing'
s = s.replace(old, new, 1)
p.write_text(s)
print('resolve fallback patched')
