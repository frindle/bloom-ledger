"""Darkbloom Sandbox jobs: each Mac's client sends one record per finished allocation (parsed from the Sandbox agent's own log, see
client/bloom_sandbox_jobs.py) and every record is queued for Influx as measurement `bloom_sandbox_job`: tags `machine` (the Mac's
name, as bloom_status uses), `profile` and `slot`; the timestamp is the record's own `ts` (second precision), so a resent record
overwrites its point. Fields: `alloc` and `disk` (strings), `exit` and `worker_exit` (integers), `setup_s`, `run_s`, `teardown_s`,
`total_s` and `t_<event>` (floats, seconds from the first event) and `n_<event>` (integer, how often an event repeated). Nothing is
kept in the ledger's own tables: agent.log stays the source and the Influx outbox covers a short outage.

A post is {"records": [...]}. Over MAX_RECORDS records or a body that is not that shape is a 400; a record that fails validation is
dropped and counted (one log line), the rest are queued, so one bad record never blocks the Mac's outbox."""
import json
import math
import re

import bloom_influx as IFX

MAX_BODY = 65536
MAX_RECORDS = 200
MAX_EVENTS = 40          # distinct t_ events in one record
PROFILES = ("linux_arm64", "macos_arm64")
DISKS = ("internal", "external")
_ALLOC = re.compile(r"[A-Za-z0-9-]{1,64}")
_EVENT = re.compile(r"[a-z_]{1,40}")
_KEYS = {"alloc", "profile", "slot", "disk", "ts", "exit", "worker_exit", "setup_s", "run_s", "teardown_s", "total_s"}
TS_MIN, TS_MAX_AHEAD = 1_000_000_000, 3600


def _int(v, lo, hi):
    return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi


def _float(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and abs(v) <= 1e8


def clean(r, now):
    """(tags, fields, ts) for one valid record, else None."""
    if not isinstance(r, dict) or not _int(r.get("ts"), TS_MIN, int(now) + TS_MAX_AHEAD):
        return None
    if not (isinstance(r.get("alloc"), str) and _ALLOC.fullmatch(r["alloc"]) and r.get("profile") in PROFILES
            and r.get("disk") in DISKS and _int(r.get("slot"), 0, 99)):
        return None
    fields = {"alloc": r["alloc"], "disk": r["disk"]}
    events = 0
    for k, v in r.items():
        if k in ("exit", "worker_exit"):
            if not _int(v, -2 ** 31, 2 ** 31):
                return None
            fields[k] = (v, "i")
        elif k in _KEYS:
            if k in ("setup_s", "run_s", "teardown_s", "total_s"):
                if not _float(v):
                    return None
                fields[k] = (float(v), "f")
        elif k[:2] in ("t_", "n_") and _EVENT.fullmatch(k[2:]) and "t_" + k[2:] in r:   # an n_ needs its t_: MAX_EVENTS bounds both
            events += k[:2] == "t_"
            if k[0] == "t":
                if not _float(v):
                    return None
                fields[k] = (float(v), "f")
            else:
                if not _int(v, 1, 10 ** 6):
                    return None
                fields[k] = (v, "i")
        else:
            return None
    if events > MAX_EVENTS:
        return None
    return {"profile": r["profile"], "slot": str(r["slot"])}, fields, r["ts"]


def influx_lines(machine_name, records, now):
    """(lines, dropped): one line per valid record."""
    out, dropped = [], 0
    for r in records:
        c = clean(r, now)
        ln = IFX.line("bloom_sandbox_job", dict(c[0], machine=machine_name), c[1], c[2]) if c else None
        if ln:
            out.append(ln)
        else:
            dropped += 1
    return out, dropped


def record(db, machine_id, body, now, log=print):
    """(status, reply) for POST /v1/sandbox/jobs. Queues the lines when the Influx copy is on."""
    if len(body) > MAX_BODY:
        return 413, {"error": "too large"}
    try:
        recs = json.loads(body).get("records")
    except (ValueError, AttributeError):
        recs = None
    if not isinstance(recs, list) or len(recs) > MAX_RECORDS:
        return 400, {"error": "send {records: [up to %d]}" % MAX_RECORDS}
    lines, dropped = influx_lines(IFX.tag_name(db, machine_id), recs, now)
    if dropped:
        log("sandbox jobs %s dropped %d of %d records" % (machine_id, dropped, len(recs)))
    if IFX.queue_lines(db, lines):
        # queue_status trims the outbox only now and then; a backfill is big, so trim here as well
        db.execute("DELETE FROM influx_outbox WHERE id <= (SELECT MAX(id) FROM influx_outbox) - ?", (IFX.MAX_OUTBOX,))
        db.commit()
    return 200, {"ok": True, "queued": len(lines), "dropped": dropped}
