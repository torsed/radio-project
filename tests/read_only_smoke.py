import ast, json, socket, subprocess, sys, time
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError

BASE = 'http://127.0.0.1:8090'
SOCK = '/srv/radio/tmp/liquidsoap.sock'
res = []

def check(name, ok, detail=''):
    res.append((name, bool(ok), str(detail)[:160]))

# 1. Сервисы
for unit in ('homepage.service','liquidsoap.service','radio-stream-feeder.service',
             'icecast2.service','radio-queue-pump.timer','radio-watchdog.timer'):
    p = subprocess.run(['systemctl','is-active',unit], capture_output=True, text=True, timeout=10)
    check('service '+unit, p.stdout.strip()=='active', p.stdout.strip())

# 2. Креды и /dj
env = {}
for line in Path('/home/hermes/.filebox.pass').read_text(errors='replace').splitlines():
    if '=' in line and not line.strip().startswith('#'):
        k,v = line.split('=',1); env[k.strip()] = v.strip().strip('"\'')
user, pwd = env.get('HOMEPAGE_USER',''), env.get('HOMEPAGE_PASSWORD','')
import base64
tok = base64.b64encode((user+':'+pwd).encode()).decode()
def get(path, timeout=8):
    req = Request(BASE+path, headers={'Authorization':'Basic '+tok})
    with urlopen(req, timeout=timeout) as r:
        return r.status, r.read()

try:
    st, body = get('/dj')
    check('GET /dj', st==200, st)
    for marker in ('id="libTree"','id="libUp"','Случайное воспроизведение'):
        check('page marker '+marker[:20], marker.encode() in body)
except Exception as e:
    check('GET /dj', False, repr(e)[:120])

# 3. API дерева медиатеки
try:
    st, body = get('/api/dj/library/tree?path=')
    d = json.loads(body)
    check('tree root ok', st==200 and 'items' in d and d.get('parent')=='',
          'dirs=%s files=%s' % (d.get('counts',{}).get('dirs'), d.get('counts',{}).get('files')))
except Exception as e:
    check('tree root ok', False, repr(e)[:120])

# 4. Очередь: JSON, дубли, состояния
try:
    st, body = get('/api/dj/queue')
    q = json.loads(body)
    items = q.get('items', [])
    check('queue json ok', st==200 and isinstance(items, list), 'items=%d' % len(items))
    from collections import Counter
    live = [str(i.get('uri') or '') for i in items
            if str(i.get('state') or '') not in ('done','error')]
    dup = [u for u,c in Counter(live).items() if c > 1]
    check('no live duplicates', not dup, '; '.join(dup[:2]))
    active = [i for i in items if str(i.get('state') or '') in
              ('claiming','handing','handing_unknown','playing')]
    check('active <= 1', len(active) <= 1, 'active=%d' % len(active))
    for i in active:
        check('active uri nonempty', bool(str(i.get('uri') or '').strip()), i.get('id'))
        if str(i.get('kind') or '') == 'youtube':
            check('active yt stream_id', bool(str(i.get('stream_id') or '').strip()), i.get('id'))
    # native очередь vs активные file-записи
    s = socket.socket(socket.AF_UNIX); s.settimeout(3)
    s.connect(SOCK); s.sendall(b'djs.length\n')
    raw = s.recv(1024).decode('utf-8','replace')
    s.close()
    native_len = int(raw.splitlines()[0].strip())
    file_active = [i for i in active if str(i.get('kind') or '') != 'youtube'
                   and str(i.get('rid') or '').strip()]
    check('file rids within native queue',
          all(1 <= int(i['rid']) <= max(native_len,1) for i in file_active),
          'native=%d rids=%s' % (native_len, [i.get('rid') for i in file_active]))
except Exception as e:
    check('queue checks', False, repr(e)[:120])

# 5. Эфир: Icecast отдаёт метаданные
try:
    req = Request('http://127.0.0.1:8000/status-json.xsl')
    with urlopen(req, timeout=6) as r:
        ice = json.load(r)
    src = ice['icestats'].get('source')
    srcs = src if isinstance(src, list) else [src]
    titles = [x.get('display-title','') for x in srcs if x]
    check('icecast title present', any(titles), ' / '.join(t[:40] for t in titles))
except Exception as e:
    check('icecast title', False, repr(e)[:120])

# 6. Синтаксис production homepage.py (чтение, без записи .pyc)
try:
    ast.parse(Path('/home/hermes/homepage.py').read_text())
    check('homepage.py syntax', True)
except SyntaxError as e:
    check('homepage.py syntax', False, 'line %s' % e.lineno)

# 7. Свежие ошибки в логах за 30 минут
try:
    p = subprocess.run(
        ['journalctl','-u','homepage.service','-u','radio-stream-feeder.service',
         '-u','liquidsoap.service','--since','-30min','--no-pager'],
        capture_output=True, text=True, timeout=20)
    bad = [l for l in p.stdout.splitlines()
           if ('Traceback' in l or 'ERROR' in l.upper() and 'ERR ' not in l)
           and 'Disconnected without saying goodbye' not in l
           and 'disconnected without saying goodbye' not in l]
    check('no fresh errors', not bad, (bad[0][-120:] if bad else ''))
except Exception as e:
    check('log scan', False, repr(e)[:120])

fails = [r for r in res if not r[1]]
for name, ok, detail in res:
    print(('OK   ' if ok else 'FAIL ') + name + (' :: ' + detail if detail and not ok else ''))
print('---')
print('TOTAL %d, FAIL %d' % (len(res), len(fails)))
