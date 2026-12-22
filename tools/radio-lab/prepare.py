"""Generate disposable loopback-only configs for Liquidsoap 2.4 and Icecast 2.4."""
import argparse
import os
import secrets
from pathlib import Path
from xml.sax.saxutils import escape

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("directory", type=Path)
parser.add_argument("icecast_share", type=Path, help="directory containing admin and web")
args = parser.parse_args()
os.umask(0o077)
base = args.directory.resolve()
share = args.icecast_share.resolve()
if not (share / 'web/status-json.xsl').is_file():
    parser.error("Expected Icecast share directory")
if any(c in str(base) for c in ('"', '\\', '\n', '#', '\r')):
    parser.error("Choose a plain directory path")
base.mkdir(mode=0o700)
for sub in ('voice', 'music', 'journal'):
    (base / sub).mkdir()
password = secrets.token_hex(24)
assets = escape(str(share))
import subprocess
if "LAB_LIBS" in os.environ: os.environ["DYLD_LIBRARY_PATH"]=os.environ["LAB_LIBS"]
subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","sine=frequency=250:duration=5",
                "-metadata","title=Rotation","-codec:a","libmp3lame",str(base/"rotation.mp3")],check=True)
template = Path(__file__).with_name("lab.liq").read_text()
if os.getenv("LAB_STREAMS") == "1":
    rotation = 'radio = fallback(track_sensitive=true,[q,voices,single("LAB_ROOT/rotation.mp3")])'
    if template.count(rotation) != 1 or template.count("delay=0.50") != 1:
        parser.error("Unexpected Liquidsoap template, check the stream input and ICY delay")
    # Keep network reads on a separate clock. A short HTTP response may
    # otherwise finish decoding before the ICY timer has a chance to run.
    source = ('radio = buffer(buffer=0.15, max=10., '
              'input.http(poll_delay=0.1, timeout=30., "http://127.0.0.1:29809/stream"))')
    template = template.replace(rotation, source).replace("delay=0.50", "delay=0.56")
(base/"test.liq").write_text(template.replace("LAB_PASSWORD", password).replace("LAB_ROOT", str(base)))
(base / 'lab.xml').write_text(f"""<icecast>
<location>Local</location><admin>lab@localhost</admin>
<limits><clients>12</clients><sources>2</sources><burst-size>0</burst-size><queue-size>256000</queue-size></limits>
<authentication><source-password>{password}</source-password>
<relay-password>{secrets.token_hex()}</relay-password><admin-user>lab</admin-user>
<admin-password>{secrets.token_hex()}</admin-password></authentication>
<hostname>127.0.0.1</hostname><listen-socket><port>29800</port>
<bind-address>127.0.0.1</bind-address></listen-socket>
<mount><charset>UTF-8</charset><mount-name>/live</mount-name>
<mp3-metadata-interval>2048</mp3-metadata-interval><burst-size>0</burst-size></mount>
<fileserve>1</fileserve><paths><basedir>{assets}</basedir><logdir>{escape(str(base))}</logdir>
<webroot>{assets}/web</webroot><adminroot>{assets}/admin</adminroot></paths>
<logging><accesslog>access.log</accesslog><errorlog>error.log</errorlog><loglevel>3</loglevel></logging>
</icecast>""")
