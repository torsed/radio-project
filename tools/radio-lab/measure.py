"""Loopback-only test. Run in an isolated lab containing lab.sock and journal/."""
import os, sys, json, time, subprocess, threading, http.client, importlib.util
from pathlib import Path
from uuid import uuid4

if "LAB_LIBS" in os.environ: os.environ["DYLD_LIBRARY_PATH"]=os.environ["LAB_LIBS"]
root = Path(__file__).resolve().parents[2]
base = Path.cwd()
sys.path.insert(0,str(root/'staging'))
assert (base/'lab.sock').is_socket() and (base/'journal').is_dir()
n = int(sys.argv[1]) if len(sys.argv)>1 else 100
run = base / ('test-'+uuid4().hex[:8])
run.mkdir()
print(run.name, flush=True)
(run/'journal').symlink_to(base/'journal',target_is_directory=True)
os.environ.update(BASE=str(run), SOCK='lab.sock', LOG=str(run/'pump.log'),
                  RADIO_QUEUE_DIR=str(run), RADIO_QUEUE_FILE=str(run/'queue.json'),
                  RADIO_QUEUE_LOCK=str(run/'queue.lock'), RADIO_QUEUE_ADD_LOG=str(run/'add.log'),
                  RADIO_RES_DIR=str(run/'results'),RADIO_TRACE_FILE=str(run/'trace'),
                  STREAM_EVENT_DIR=str(run/'events'))
def load(name):
    spec=importlib.util.spec_from_file_location(name,root/'staging'/f'radio-{name}.py')
    m=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m
d=load('dispatch')
# The lab has no service accounts. Keep generated files owned by this user.
import types
d.shutil=types.SimpleNamespace(chown=lambda *args,**kwargs: None)
external = os.getenv("LAB_STREAMS") == "1"
if external:
    import streams
    origin, samples = streams.start(run, load)
p=load('queue-pump')
assert p.sock_cmd('djs.length').splitlines()[0]=='0'
for uid in range(4):
    for i in range(uid+1,n+1,4):
        title=f'Lab {i:03d}'
        path=run/f'track{i:03d}.mp3'
        subprocess.run(['ffmpeg','-loglevel','error','-f','lavfi','-i',
                        f'sine=frequency={400+20*i}:duration=1.2',
                        '-metadata','title='+('Origin' if external else title),'-codec:a','libmp3lame',str(path)],check=True)
        if external:
            samples['/'+path.name] = path.read_bytes()
        uri = origin+'/'+path.name if external else str(path)
        a=d.queue_add(uri,title,request_id=f'r{i}',requester_uid=uid+1,
                      kind='youtube' if external else 'file')
        assert a["ok"] and not a.get("duplicate"), a
stop=threading.Event()
def pump():
    end=time.monotonic()+n*6+30
    while not stop.is_set() and time.monotonic()<end:
        p.main()
        if all(x['state']=='done' for x in p.load()['items']):
            return
        time.sleep(.06)
port=int(os.environ.get('LAB_PORT','29800'))
assert port in (29800,29801)
h=http.client.HTTPConnection('127.0.0.1',port,timeout=8)
h.request('GET','/live',headers={'Icy-MetaData':'1'})
r=h.getresponse()
if r.status != 200 or not r.getheader("icy-metaint"):
    raise RuntimeError(f"Icecast /live unavailable or missing ICY metadata (HTTP {r.status})")
size=int(r.getheader('icy-metaint'))
worker=threading.Thread(target=pump,daemon=True)
worker.start()
limit=time.monotonic()+n*6+30
finish=None
with (run/'capture.mp3').open('wb') as audio,(run/'titles.jsonl').open('w') as log:
    while time.monotonic()<limit:
        block=r.read(size)
        assert len(block)==size
        audio.write(block)
        tags=r.read(16*r.read(1)[0])
        if tags:
            title=tags.decode('utf-8','replace').partition("StreamTitle='")[2].partition("';")[0]
            print(json.dumps([audio.tell(),title]),file=log,flush=True)
            print(audio.tell(),title,flush=True)
            if title==f'Lab {n:03d}' and finish is None:
                finish=time.monotonic()+4
        if finish and time.monotonic()>finish: break
stop.set()
worker.join(5)
h.close()
print('done',sum(x['state']=='done' for x in p.load()['items']))
