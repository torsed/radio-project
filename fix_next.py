from pathlib import Path

p = Path('/home/hermes/homepage.py')
s = p.read_text()

anchor = 'def dj_control(cmd):\n'
assert anchor in s

helper = '''def dj_q_finish_active():
    """Close the active queue item after skip so the pump takes the next one."""
    fp = dj_q_lock()
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
        d = dj_q_load()
        now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        n = 0
        for it in d.get("items", []):
            if str(it.get("state") or "") in ("claiming", "handing", "handing_unknown", "playing"):
                it["state"] = "done"
                it["error"] = ""
                it["updated"] = now
                n += 1
        if n:
            dj_q_save(d)
        return n
    except Exception:
        return 0
    finally:
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        finally:
            fp.close()


'''
s = s.replace(anchor, helper + anchor, 1)

old = '''            if ok:
                return {"ok": True, "msg": "\u043f\u0435\u0440\u0435\u043a\u043b\u044e\u0447\u0438\u043b\u0430: YouTube-\u043f\u043e\u0442\u043e\u043a",
                        "title": "YouTube-\u043f\u043e\u0442\u043e\u043a", "err": ""}
'''
new = '''            if ok:
                dj_q_finish_active()
                return {"ok": True, "msg": "\u043f\u0435\u0440\u0435\u043a\u043b\u044e\u0447\u0438\u043b\u0430: YouTube-\u043f\u043e\u0442\u043e\u043a",
                        "title": "YouTube-\u043f\u043e\u0442\u043e\u043a", "err": ""}
'''
assert old in s
s = s.replace(old, new, 1)

old2 = '''        resp = dj_command("djs.skip")
        ok = resp.startswith("OK skip")
        title = ""
'''
new2 = '''        resp = dj_command("djs.skip")
        ok = resp.startswith("OK skip")
        if ok:
            dj_q_finish_active()
        title = ""
'''
assert old2 in s
s = s.replace(old2, new2, 1)

p.write_text(s)
print('patched')
