from pathlib import Path

p = Path('/home/hermes/share/radio-project-bundle/staging/radio-stream-feeder-production-current.py')
s = p.read_text()

# 1) do_GET: пустая очередь -> 200 + ~0.5с тишины, затем корректное завершение
#    (вместо вечного соединения и вместо 503)
old = '''            if not ready:
                # 5XX заставляет Liquidsoap решить "Decoding failed" и
                # отключиться от input.http. Держим соединение тишиной.
                pass
            self.send_response(200)
'''
new = '''            if not ready:
                # 5XX = "Decoding failed" у Liquidsoap. Отдаём 200 + короткую
                # тишину и затемNormally завершаем ответ: fallback переключится
                # на lib. Connection: close уже выставлен ниже.
                pass
            self.send_response(200)
'''
assert old in s, 'A'
s = s.replace(old, new, 1)

# 2) after end_headers: if no job, send ~0.5 s silence and close
old = '''            self.end_headers()
            self._stream()
'''
new = '''            self.end_headers()
            with lock:
                have_job = bool(jobs) or current is not None
            if not have_job:
                # Короткая тишина вместо 503, затем конец HTTP-ответа.
                self._write_silence(0.5)
                return
            self._stream()
'''
assert old in s, 'B'
s = s.replace(old, new, 1)

# 3) job is None inside _stream: вернуть исходное завершение连接池
old = '''            if job is None:
                # Вместо return — тишина в том же HTTP-ответе.
                self._write_silence(0.25)
                continue
            if fresh:
'''
new = '''            if job is None:
                # Заявки больше нет: корректно завершить HTTP-поток,
                # чтобы fallback в Liquidsoap ушёл на обычную ротацию lib.
                return
            if fresh:
'''
assert old in s, 'C'
s = s.replace(old, new, 1)

p.write_text(s)
print('patch applied: 3 hunks')
