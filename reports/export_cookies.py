#!/usr/bin/python3
"""Export browser cookies for yt-dlp without printing secrets."""
import sqlite3, shutil, time
from pathlib import Path

SRC = Path("/root/vnc-yt/profile/Default/Cookies")
TMP = Path("/run/avoska-cookies-src.db")
OUT = Path("/run/feeder-cookies-full.txt")
shutil.copyfile(SRC, TMP)
con = sqlite3.connect(str(TMP))
rows = con.execute(
    "select host_key, path, expires_utc, name, value from cookies"
).fetchall()
con.close()
TMP.unlink(missing_ok=True)
lines = ["# Netscape HTTP Cookie File", "# Generated locally", ""]
count = 0
for host, path, expires, name, value in rows:
    try:
        exp = int(expires / 1000000 - 11644473600)
    except Exception:
        exp = 0
    if exp <= 0:
        exp = int(time.time()) + 30 * 86400
    domain = host if host.startswith(".") else "." + str(host)
    lines.append("\t".join([domain, "TRUE", str(path or "/"), "FALSE", str(exp), str(name), str(value)]))
    count += 1
OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
OUT.chmod(0o600)
print("EXPORTED", count)
