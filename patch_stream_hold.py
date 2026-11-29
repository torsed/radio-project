from pathlib import Path

p = Path('/home/hermes/share/radio-project-bundle/staging/radio-stream-feeder-production-current.py')
s = p.read_text()

# 1) убрать короткую тишину 0.5с с закрытием соединения;
#    соединение остаётся открытым, но без передачи данных.
old = '''            self.end_headers()
            with lock:
                have_job = bool(jobs) or current is not None
            if not have_job:
                # Короткая тишина вместо 503, затем конец HTTP-ответа.
                self._write_silence(0.5)
                return
            self._stream()
'''
new = '''            self.end_headers()
            # При пустой очереди остаёмся в этом HTTP-соединении, но не
            # пишем байты: input.http висит в "starting", fallback спокойно
            # играет lib. Никакой короткой тишины и закрытия соединения.
            self._stream()
'''
assert old in s, 'A: short silence block not found'
s = s.replace(old, new, 1)

# 2) job is None -> удержать соединение без данных (вместо return и вместо тишины)
old = '''            if job is None:
                # Заявки больше нет: корректно завершить HTTP-поток,
                # чтобы fallback в Liquidsoap ушёл на обычную ротацию lib.
                return
            if fresh:
'''
new = '''            if job is None:
                # Нет заявки — соединение держим открытым без записи байтов.
                # Liquidsoap видит источник в "starting" и берёт звук из lib.
                time.sleep(0.25)
                continue
            if fresh:
'''
assert old in s, 'B: job is None block not found'
s = s.replace(old, new, 1)

p.write_text(s)
print('patch applied: 2 hunks')
