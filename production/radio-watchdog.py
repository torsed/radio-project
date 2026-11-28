#!/usr/bin/python3
"""External watchdog for liquidsoap.service."""

import argparse
import json
import os
import re
import socket
import subprocess
import time

SOCKET_PATH = "/srv/radio/tmp/liquidsoap.sock"
STATE_PATH = "/run/radio-watchdog.json"
INCIDENT_LOG = "/var/log/radio-watchdog-incidents.log"
SAMPLE_GAP = 10.0
MIN_FAILS = 2
RESTART_COOLDOWN = 300.0
NUMBER_RE = re.compile(r"^\s*[-+]?\d+(?:\.\d+)?\s*$")


def log(msg):
    print("radio-watchdog: " + msg, flush=True)


def service_active():
    try:
        r = subprocess.run(
            ["systemctl", "is-active", "liquidsoap.service"],
            capture_output=True, text=True, timeout=5,
        )
        return r.returncode == 0 and r.stdout.strip() == "active"
    except Exception:
        return False


def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        return {
            "fails": int(d.get("fails", 0)),
            "last_restart_ts": float(d.get("last_restart_ts", 0.0)),
        }
    except Exception:
        return {"fails": 0, "last_restart_ts": 0.0}


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, sort_keys=True)
        f.write("\n")
    os.replace(tmp, STATE_PATH)


def sample():
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(5.0)
        s.connect(SOCKET_PATH)
        s.sendall(b"output.icecast.remaining\nquit\n")
        buf = b""
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                chunk = s.recv(65536)
            except socket.timeout:
                break
            if not chunk:
                break
            buf += chunk
            if b"END" in buf or buf.count(b"\n") >= 2:
                break
        s.close()
        text = buf.decode("utf-8", "replace").replace("\r", "")
        for line in text.splitlines():
            line = line.strip()
            if NUMBER_RE.match(line):
                return float(line), None
        # Живой поток не имеет конечной длительности, Liquidsoap отвечает
        # (undef). Это норма для YouTube/Stream-источника, а не зависание.
        if "(undef)" in text:
            return float("inf"), None
        return None, "no numeric response: " + repr(text[:160])
    except Exception as e:
        return None, "socket error: %s" % e


def journal_tail():
    try:
        r = subprocess.run(
            ["journalctl", "--no-pager", "-q", "-u", "liquidsoap", "-n", "50"],
            capture_output=True, text=True, timeout=10,
        )
        return r.stdout.strip()
    except Exception as e:
        return "journalctl failed: %s" % e


def dump_incident(reason, r1, r2, fails, dry_run):
    ts = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())
    try:
        with open(INCIDENT_LOG, "a", encoding="utf-8") as f:
            f.write("===== %s =====\n" % ts)
            f.write("reason: %s\n" % reason)
            f.write("r1: %r\nr2: %r\n" % (r1, r2))
            f.write("fails: %d\n" % fails)
            f.write("dry_run: %s\n" % dry_run)
            f.write("--- journalctl -u liquidsoap -n 50 ---\n")
            f.write(journal_tail())
            f.write("\n")
    except Exception as e:
        log("incident dump failed: %s" % e)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if not service_active():
        return 0

    state = load_state()
    r1, e1 = sample()
    time.sleep(SAMPLE_GAP)
    r2, e2 = sample()

    reason = ""
    if r1 == float("inf") or r2 == float("inf"):
        reason = ""
    elif e1:
        reason = "r1: " + e1
    elif e2:
        reason = "r2: " + e2
    elif r2 < r1 - 0.5:
        reason = ""
    elif r2 > r1 + 1.0:
        reason = ""
    else:
        reason = "remaining frozen: r1=%r r2=%r" % (r1, r2)

    if not reason:
        state["fails"] = 0
        save_state(state)
        log("OK r1=%s r2=%s" % (r1, r2))
        return 0

    state["fails"] = int(state.get("fails", 0)) + 1
    now = time.time()
    since = now - float(state.get("last_restart_ts", 0.0))
    log("FAIL fails=%d reason=%s" % (state["fails"], reason))

    if state["fails"] >= MIN_FAILS and since >= RESTART_COOLDOWN:
        dump_incident(reason, r1, r2, state["fails"], args.dry_run)
        if args.dry_run:
            log("DRY-RUN restart suppressed")
        else:
            try:
                r = subprocess.run(
                    ["systemctl", "restart", "liquidsoap.service"],
                    capture_output=True, text=True, timeout=30,
                )
                if r.returncode == 0:
                    state["last_restart_ts"] = time.time()
                    state["fails"] = 0
                    log("RESTART ok")
                else:
                    log("RESTART failed rc=%d" % r.returncode)
            except Exception as e:
                log("RESTART failed: %s" % e)

    save_state(state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
