"""Darkbloom Sandbox jobs, Mac side (stdlib only). Off unless control.json says {"sandbox_jobs": true} (install with
--sandbox-jobs). Reads the Sandbox agent's own agent.log (the folder of status.json) read-only, a few MB per run, and turns each
allocation into one record: profile, slot, disk (internal or external: never the path), the time of every worker event and the
setup, run and teardown times derived from them. Finished records are POSTed to <ingest>/v1/sandbox/jobs with the machine token
and the ledger copies them to Influx. Nothing else is read or sent: no path, host id, digest or key.

State (ledger-sandbox-jobs.json in the client's home folder, written atomically): the log's inode and read offset, the open
allocations and the outbox of finished records. A record leaves the outbox only after a 2xx. When the log's inode changes or the
file shrinks, reading starts again at 0: a record sent twice is harmless (Influx overwrites the same point)."""
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

import bloom_power_lib as P

CONFIG_NAME = "control.json"
STATE_NAME = "ledger-sandbox-jobs.json"
READ_CAP = 4 << 20             # bytes of log read per run: the first run backfills a big log over a few runs
EXPIRE_S = 24 * 3600           # an allocation never released this long after its last event goes out as incomplete
MAX_OPEN = 200
MAX_OUTBOX = 3000              # finished records waiting for the ledger; a full outbox pauses the reading of the log
MAX_EVENTS = 40
POST_LIMIT = 60000             # bytes in one post (the ledger refuses over 65,536)
MAX_PER_POST = 100
MAX_POSTS = 5                  # per run
TIMEOUT_S = 15
PROFILES = ("linux_arm64", "macos_arm64")
INTERNAL = ("/", "/System/Volumes/Data")
_LINE = re.compile(r"darkbloom-sandbox \w+ (\w+) (.*)")
_KV = re.compile(r"(\w+)=(\S+)")
_DIAG = re.compile(r"worker=(\S+) line=(\{.*\})\s*")
_EVENT = re.compile(r"[a-z_]{1,40}")
_DISK = re.compile(r"disk=(.*?) pid=")


def enabled(client_dir):
    """True only when control.json next to the client says {"sandbox_jobs": true}."""
    try:
        cfg = json.loads((Path(client_dir) / CONFIG_NAME).read_text())
    except (OSError, ValueError):
        return False
    return isinstance(cfg, dict) and cfg.get("sandbox_jobs") is True


def _at(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and 1e9 < v < 1e11 else None


def feed(st, line, now):
    """Apply one log line to the state `st` ({"open": {alloc: rec}, "out": [finished records]}). Unknown lines are ignored."""
    m = _LINE.fullmatch(line.strip())
    if not m:
        return
    kind, rest = m.groups()
    opn = st["open"]
    if kind == "worker_diagnostic":
        d = _DIAG.fullmatch(rest)
        a = opn.get(d.group(1)) if d else None
        try:
            ev = json.loads(d.group(2)) if a else None
        except (ValueError, RecursionError):   # the line comes from inside the job's VM: a deep nest must not stall the log
            return
        name, at = (ev.get("event"), _at(ev.get("at"))) if isinstance(ev, dict) else (None, None)
        if not (isinstance(name, str) and _EVENT.fullmatch(name) and at is not None):
            return
        e = a["ev"].setdefault(name, [at, 0]) if len(a["ev"]) < MAX_EVENTS or name in a["ev"] else None
        if e:
            e[1] += 1
        return
    kv = dict(_KV.findall(rest))
    if kind == "worker_started":
        disk = _DISK.search(rest)
        slot = kv.get("slot", "")
        if kv.get("allocation_id") and kv.get("profile") in PROFILES and re.fullmatch(r"\d{1,2}", slot):   # isdigit() takes "²", which int() refuses
            opn[kv["allocation_id"]] = {"alloc": kv["allocation_id"], "profile": kv["profile"], "slot": int(slot), "seen": now,
                                        "disk": "internal" if disk and disk.group(1) in INTERNAL else "external", "ev": {}}
            while len(opn) > MAX_OPEN:   # send the stalest out as incomplete rather than lose it
                finish(st, opn.pop(min(opn, key=lambda k: _last(opn[k]))))
    elif kind == "worker_exited" and kv.get("worker") in opn and re.fullmatch(r"-?\d{1,9}", kv.get("exit_code", "")):
        opn[kv["worker"]]["worker_exit"] = int(kv["exit_code"])
    elif kind == "allocation_released" and kv.get("allocation_id") in opn:
        a = opn.pop(kv["allocation_id"])
        if re.fullmatch(r"-?\d{1,9}", kv.get("exit_code", "")):
            a["exit"] = int(kv["exit_code"])
        finish(st, a)


def finish(st, a):
    """Move an allocation to the outbox as a record."""
    ev = a["ev"]
    t0 = min((e[0] for e in ev.values()), default=None)
    r = {k: a[k] for k in ("alloc", "profile", "slot", "disk", "exit", "worker_exit") if k in a}
    r["ts"] = int(ev["job_started"][0] if "job_started" in ev else t0 if t0 is not None else a["seen"])
    for name, (at, n) in ev.items():
        r["t_" + name] = round(at - t0, 3)
        if n > 1:
            r["n_" + name] = n

    def gap(k, x, y):
        if x in ev and y in ev:
            r[k] = round(ev[y][0] - ev[x][0], 3)
    gap("setup_s", "worker_ready", "job_started")
    gap("run_s", "job_started", "job_finished")
    gap("teardown_s", "job_finished", "clone_destroyed")
    if ev:
        r["total_s"] = round(max(e[0] for e in ev.values()) - t0, 3)
    st["out"] = (st["out"] + [r])[-MAX_OUTBOX:]


def read_log(st, path, now):
    """Feed the complete new lines of the log (at most READ_CAP bytes, and none once the outbox is full) to `st`; restart at 0 on
    a new inode or a shorter file. True when the read reached the end of the log (or there is no log)."""
    try:
        with open(path, "rb") as f:
            stat = os.fstat(f.fileno())
            if st.get("inode") != stat.st_ino or stat.st_size < st.get("offset", 0):
                st["inode"], st["offset"] = stat.st_ino, 0
            f.seek(st["offset"])
            data = f.read(READ_CAP)
    except OSError:
        return True
    end = data.rfind(b"\n") + 1
    if end == 0 and len(data) >= READ_CAP:
        end = len(data)    # one line longer than the cap: skip it rather than stall
    pos = 0
    while pos < end and len(st["out"]) < MAX_OUTBOX:   # a full outbox stops the read: the rest waits in the log, not lost
        nl = data.find(b"\n", pos, end) + 1 or end
        feed(st, data[pos:nl].decode("utf-8", "replace"), now)
        pos = nl
    st["offset"] += pos
    return pos == end and len(data) < READ_CAP


def _last(a):
    """When an open allocation was last heard of: its newest event, else when its worker_started line was read."""
    return max((e[0] for e in a["ev"].values()), default=a["seen"])


def expire(st, now):
    for k in [k for k, a in st["open"].items() if now - _last(a) > EXPIRE_S]:
        finish(st, st["open"].pop(k))


def load(path):
    try:
        st = json.loads(Path(path).read_text())
        if isinstance(st, dict) and isinstance(st.get("open"), dict) and isinstance(st.get("out"), list):
            return st
    except (OSError, ValueError):
        pass
    return {"inode": None, "offset": 0, "open": {}, "out": []}


def save(path, st):
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(st, sort_keys=True, separators=(",", ":")))
    os.replace(tmp, path)


def batch(out):
    """The first records of the outbox that fit in one post: (records, body)."""
    recs, size = [], 16
    for r in out[:MAX_PER_POST]:
        n = len(json.dumps(r, separators=(",", ":"))) + 1
        if recs and size + n > POST_LIMIT:
            break
        recs.append(r)
        size += n
    return recs, json.dumps({"records": recs}, separators=(",", ":")).encode()


def post(url, token, body, opener):
    req = urllib.request.Request(url.rstrip("/") + "/v1/sandbox/jobs", data=body, method="POST",
                                 headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        with opener(req, timeout=TIMEOUT_S) as resp:
            return resp.status in (200, 201, 204)
    except (OSError, urllib.error.URLError):   # refused, 4xx/5xx or unreachable: the outbox keeps the records
        return False


def step(home, url, token, opener, now=None, env=None, plist=P.SANDBOX_PLIST):
    """Read the new log lines, then send what is in the outbox (up to MAX_POSTS posts). Never raises."""
    try:
        now = time.time() if now is None else now
        path, _ = P.resolve_sandbox_status(env, plist)
        if path is None:
            return
        sp = Path(home) / STATE_NAME
        st = load(sp)
        before = json.dumps(st, sort_keys=True, separators=(",", ":"))
        if read_log(st, path.parent / "agent.log", now):
            expire(st, now)   # only once caught up: in a backfill, old events are unread, not stale
        for _ in range(MAX_POSTS):
            if not st["out"]:
                break
            recs, body = batch(st["out"])
            if not post(url, token, body, opener):
                break
            st["out"] = st["out"][len(recs):]
        if json.dumps(st, sort_keys=True, separators=(",", ":")) != before:
            save(sp, st)
    except Exception:  # noqa: BLE001 - this must never stop the status post
        pass
