from pathlib import Path

src = '/usr/local/sbin/radio-stream-feeder.py'
dst = '/home/hermes/share/radio-project-bundle/staging/radio-stream-feeder.py'
p = Path(dst)
p.write_text(Path(src).read_text())

s = p.read_text()
old = '''            worker = threading.Thread(target=_resolve_async, daemon=True)
            worker.start()
            while worker.is_alive():
                if skip_ev.is_set():
                    break
                if SILENCE:
                    self._write_silence(0.25)
                else:
                    time.sleep(0.25)
            worker.join(timeout=1)
            direct = str(result.get("direct") or "")
            err = str(result.get("err") or "")
'''
new = '''            worker = threading.Thread(target=_resolve_async, daemon=True)
            worker.start()
            # Резолв нужен только как проверка доступности: реальный звук
            # всё равно идёт из build_fetch_cmd (yt-dlp -o -). Раньше ждали
            # полного -J (до 90с + ретрай), и заявка умирала по таймауту
            # ещё до того, как начинался сам поток. 15 сек максимум.
            worker.join(timeout=15)
            if worker.is_alive():
                log("resolve probe slow (>15s), starting stream anyway")
                direct = "probe-pending"
                err = ""
            else:
                direct = str(result.get("direct") or "")
                err = str(result.get("err") or "")
'''
assert old in s, 'wait-loop anchor missing'
s = s.replace(old, new, 1)

old2 = '''            if not direct:
                log_skip(job, err or "resolver error")
                set_state(job, "error")'''
new2 = '''            if not direct:
                if is_youtube_url(str(job.get("url") or "")):
                    # Для YouTube -J может упираться в bot-check, но сам
                    # yt-dlp -o - через тот же прокси часто работает.
                    # Не отказываем, пока не попробовали реальный поток.
                    direct = "probe-unavailable"
                    err = ""
                else:
                    log_skip(job, err or "resolver error")
                    set_state(job, "error")'''
assert old2 in s, 'no-direct anchor missing'
s = s.replace(old2, new2, 1)
p.write_text(s)
print('resolve probe no longer blocks stream')
