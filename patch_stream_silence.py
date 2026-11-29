from pathlib import Path

p = Path('/home/hermes/share/radio-project-bundle/staging/radio-stream-feeder-production-current.py')
s = p.read_text()

# 1) do_GET: 503 "queue empty" -> 200 + тишина (Liquidsoap не должен видеть 5XX)
old = '''            if not ready:
                self.send_error(503, "queue empty")
                return
            self.send_response(200)
'''
new = '''            if not ready:
                # 5XX заставляет Liquidsoap решить "Decoding failed" и
                # отключиться от input.http. Держим соединение тишиной.
                pass
            self.send_response(200)
'''
assert old in s, 'A'
s = s.replace(old, new, 1)

# 2) BrokenPipe при реальном отключении клиента — штатно, без ERROR/SKIP
old = '''        except OSError:
            pass                                  # client gone before/during headers
        except Exception as exc:
'''
new = '''        except (BrokenPipeError, ConnectionResetError):
            pass                                  # client gone: no ERROR, no SKIP
        except OSError:
            pass                                  # client gone before/during headers
        except Exception as exc:
'''
assert old in s, 'B'
s = s.replace(old, new, 1)

# 3) Нет заявки: не закрывать соединение, а слать тишину до появления jobs
old = '''            if job is None:
                return
            if fresh:
'''
new = '''            if job is None:
                # Вместо return — тишина в том же HTTP-ответе.
                self._write_silence(0.25)
                continue
            if fresh:
'''
assert old in s, 'C'
s = s.replace(old, new, 1)

# 4) RESOLVING: реально передавать тишину, пока ждём probe (до 15 сек)
old = '''            worker.join(timeout=15)
            if worker.is_alive():
'''
new = '''            _deadline = time.monotonic() + 15
            while worker.is_alive() and time.monotonic() < _deadline:
                self._write_silence(0.25)   # тот же MP3-формат, что и звук
                worker.join(timeout=0.25)
            if worker.is_alive():
'''
assert old in s, 'D'
s = s.replace(old, new, 1)

p.write_text(s)
print('patch applied: 4 hunks')
