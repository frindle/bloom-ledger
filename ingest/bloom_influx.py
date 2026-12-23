"""Optional copy of the ledger's numbers into InfluxDB 2.x, for Grafana. Off unless BLOOM_INFLUX_URL is set.

The ledger's own database stays the record. Influx gets a copy that is written again whenever the ledger's figures
change, so both settle to the same totals. These measurements, second precision, tag `machine` = the ledger's Mac id:

  bloom_power   one point per Mac-minute: `watts` plus every per-minute column the ledger keeps (energy split by
                Darkbloom, Sandbox and your own work, tokens, Sandbox jobs, network bytes) and `state`.
  bloom_earned  one point per Mac, kind (job, sandbox, base) and model per UTC hour: micro_usd, usd, count, tokens. A
                window is deleted and written again when it changes, so a payment the ledger moves to another Mac is
                never counted twice.
  bloom_status  one point per status snapshot (about one a minute per Mac): Darkbloom state, the model it serves, warm
                models, memory, watts, `driver` (what chose the model: autopilot, bloomgauge, manual or unknown), and the Darkbloom Sandbox as `sbx_*` fields (state, mode, pause reason, session, jobs, slots
                free/total per kind, the work disk's free/floor/volume bytes and image count/bytes, the image cache, the
                workspaces). The ledger itself keeps only the latest snapshot, so this is the only history.
  bloom_sandbox_guard  one point per status post from a Mac whose write guard is on (client/bloom_sandbox_guard.py), tag `machine`:
                `gb_24h`, `window_h`, `pause_gb`, `resume_gb` as floats, `on` and `paused_by_guard` as booleans, `last_action`
                (pause, resume or error) and `last_action_at` as strings (the last two only after the guard acted).
  bloom_fans    one point per fan per sample (one per Mac per minute or more), tags `machine` and `fan`: `rpm`, `target`,
                `min`, `max`, `pct` (rpm as a percent of max, only when max is known) as floats and `mode` as an integer. A
                point is written when the sample arrives, like the status points (no rebuild from the ledger).
  bloom_ssd     one point per SSD sample (one per Mac per 4 minutes or more): the boot-relative write counter
                `bytes_written`, `boot`, and every SSD health field the Mac reported (a field it did not report is left
                out), plus the attribution fields dbk_written, user_written, swapout_bytes and top_writers when the Mac sent them. Rebuilt from the ledger's samples like power; a resent sample overwrites its point. The older
                `written_bytes` / `counter_bytes` fields on the same series are added to the same point.
  bloom_sandbox_job  one point per finished Darkbloom Sandbox allocation (parsed from the Mac's agent.log; see
                bloom_sandbox_jobs_store), tags `machine`, `profile`, `slot`, at the job's own time: `alloc`, `disk` (internal or
                external), `exit`, `worker_exit`, `setup_s`, `run_s`, `teardown_s`, `total_s`, `t_<event>` (seconds from the first
                event) and `n_<event>` (how often an event repeated). Written when the record arrives; a resent one overwrites.

Nothing is lost while Influx is down: power and earnings are rebuilt from the ledger, and status points wait in the
ledger (the newest MAX_OUTBOX). The first start copies all history.

Settings: BLOOM_INFLUX_URL (http://host:8086), BLOOM_INFLUX_ORG, BLOOM_INFLUX_BUCKET, and a token that can write that
bucket, in the file /run/secrets/influx_token (or BLOOM_INFLUX_TOKEN_FILE, or BLOOM_INFLUX_TOKEN). The token is only
sent to that URL and never logged.
"""
import datetime as dt
import gzip
import json
import math
import os
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request

import bloom_accounting_index as AX

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS influx_dirty (id INTEGER PRIMARY KEY, what TEXT NOT NULL, machine_id TEXT NOT NULL,"
    " lo INTEGER NOT NULL, hi INTEGER NOT NULL, gen INTEGER NOT NULL DEFAULT 0)",
    "CREATE UNIQUE INDEX IF NOT EXISTS influx_dirty_key ON influx_dirty (what, machine_id)",
    "CREATE TABLE IF NOT EXISTS influx_outbox (id INTEGER PRIMARY KEY, line TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS influx_state (k TEXT PRIMARY KEY, v TEXT)",
)
MAX_OUTBOX = 60000            # about two weeks of status points for three Macs
BATCH = 5000                  # lines per write request
POWER_CHUNK_S = 86400         # one Mac-day of minutes per request
EARNED_CHUNK_S = 7 * 86400    # a week of hourly earnings per delete + write
SKIP_POWER = ("machine_id", "ts", "dbk_state", "net_scope")


def config(env=None):
    """{url, org, bucket, token, missing} when BLOOM_INFLUX_URL is set, else None. `missing` names what is not set."""
    env = os.environ if env is None else env
    url = (env.get("BLOOM_INFLUX_URL") or "").strip().rstrip("/")
    if not url:
        return None
    token = (env.get("BLOOM_INFLUX_TOKEN") or "").strip()
    if not token:
        try:
            with open(env.get("BLOOM_INFLUX_TOKEN_FILE") or "/run/secrets/influx_token", encoding="utf-8") as f:
                token = f.read().strip()
        except OSError:
            token = ""
    cfg = {"url": url, "org": (env.get("BLOOM_INFLUX_ORG") or "").strip(),
           "bucket": (env.get("BLOOM_INFLUX_BUCKET") or "").strip(), "token": token}
    missing = [k for k in ("org", "bucket", "token") if not cfg[k]]
    if not url.startswith(("http://", "https://")):
        missing.insert(0, "url (must start with http:// or https://)")
    cfg["missing"] = missing
    return cfg


def ensure(db):
    for s in SCHEMA:
        db.execute(s)


# ---- line protocol ----

def _tag(v):
    return str(v).replace("\\", "\\\\").replace(",", "\\,").replace("=", "\\=").replace(" ", "\\ ")


def _value(v, kind=None):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
    if kind == "i" or (kind is None and isinstance(v, int)):
        return "%di" % int(v)
    v = float(v)
    return repr(v) if math.isfinite(v) else None


def line(measurement, tags, fields, ts):
    """One line of line protocol, or None when no field has a value. `fields` maps name -> value or (value, "i"|"f")."""
    parts = []
    for k in sorted(fields):
        v = fields[k]
        v, kind = v if isinstance(v, tuple) else (v, None)
        if v is None:
            continue
        s = _value(v, kind)
        if s is not None:
            parts.append(_tag(k) + "=" + s)
    if not parts:
        return None
    head = measurement + "".join("," + _tag(k) + "=" + _tag(tags[k]) for k in sorted(tags) if tags[k] not in (None, ""))
    return "%s %s %d" % (head, ",".join(parts), int(ts))


# ---- what changed ----

def mark(db, what, machine_id, lo, hi):
    """Remember that `what` ("power", "earned" or "ssd") changed for this Mac between lo and hi (unix seconds). One row per
    (what, Mac) grows to cover every change; `gen` moves on each mark so a send in flight never skips a new change."""
    if lo is None or hi is None:
        return
    ensure(db)
    db.execute("INSERT INTO influx_dirty (what, machine_id, lo, hi) VALUES (?, ?, ?, ?) ON CONFLICT(what, machine_id)"
               " DO UPDATE SET lo = MIN(lo, excluded.lo), hi = MAX(hi, excluded.hi), gen = gen + 1",
               (what, machine_id or "", int(lo), int(hi)))
    db.commit()


def marker(db, env=None):
    """The `on_change` hook for index_new, or None when the copy is off."""
    if config(env) is None:
        return None
    return lambda what, machine_id, lo, hi: mark(db, what, machine_id, lo, hi)


def _seed_ssd(db):
    import bloom_ssd_store as SS
    SS.ensure(db)
    for mid, lo, hi in db.execute("SELECT machine_id, MIN(sampled_at), MAX(sampled_at) FROM ssd_samples GROUP BY machine_id").fetchall():
        mark(db, "ssd", mid, lo, hi)
    db.execute("INSERT OR REPLACE INTO influx_state (k, v) VALUES ('seeded_ssd', '1')")


def seed(db, now):
    """First start: mark all history once."""
    ensure(db)
    if db.execute("SELECT 1 FROM influx_state WHERE k = 'seeded'").fetchone():
        if not db.execute("SELECT 1 FROM influx_state WHERE k = 'seeded_ssd'").fetchone():
            _seed_ssd(db)   # a copy started before bloom_ssd existed: copy the SSD history once
            db.commit()
        return False
    for mid, lo, hi in db.execute("SELECT machine_id, MIN(ts), MAX(ts) FROM power_minutes GROUP BY machine_id").fetchall():
        mark(db, "power", mid, lo, hi)
    lo, hi = db.execute("SELECT MIN(ts), MAX(ts) FROM earnings").fetchone()
    mark(db, "earned", "", lo, hi)
    _seed_ssd(db)
    db.execute("INSERT OR REPLACE INTO influx_state (k, v) VALUES ('seeded', ?)", (str(int(now)),))
    db.commit()
    return True


# ---- building points ----

def _power_columns(db):
    cols = []
    for _, name, typ, *_ in db.execute("PRAGMA table_info(power_minutes)"):
        typ = (typ or "").upper()
        if name in SKIP_POWER or "TEXT" in typ:
            continue
        cols.append((name, "i" if "INT" in typ else "f"))
    return cols


def tag_name(db, machine_id):
    """The Mac's display name from Settings (its id when none is set): the `machine` tag, so Grafana shows names."""
    import bloom_machine_profiles as MPR
    return MPR.names(db).get(machine_id, machine_id)


def power_lines(db, machine_id, a, b):
    cols = _power_columns(db)
    q = ("SELECT ts, dbk_state, %s FROM power_minutes WHERE machine_id = ? AND ts >= ? AND ts < ? ORDER BY ts"
         % ", ".join(c for c, _ in cols))
    out = []
    for row in db.execute(q, (machine_id, a, b)):
        fields = {name: (v, kind) for (name, kind), v in zip(cols, row[2:]) if v is not None}
        wh, iv = fields.get("wh", (None,))[0], fields.get("interval_s", (None,))[0]
        if wh is not None and iv:
            fields["watts"] = (wh * 3600.0 / iv, "f")
        if row[1]:
            fields["state"] = row[1]
        ln = line("bloom_power", {"machine": tag_name(db, machine_id)}, fields, row[0])
        if ln:
            out.append(ln)
    return out


def ssd_lines(db, machine_id, a, b):
    """One point per ssd_samples row with a <= sampled_at < b. NULL health columns are left out."""
    import bloom_ssd_store as SS
    SS.ensure(db)
    cols = ("boot", "bytes_written") + tuple(SS.HEALTH) + tuple(SS.ATTR)
    q = "SELECT sampled_at, %s FROM ssd_samples WHERE machine_id = ? AND sampled_at >= ? AND sampled_at < ? ORDER BY sampled_at" % ", ".join(cols)
    name, out = tag_name(db, machine_id), []
    for row in db.execute(q, (machine_id, a, b)):
        fields = {c: (v, "i") for c, v in zip(cols, row[1:]) if v is not None and c != "top_writers"}
        if row[-1]:
            fields["top_writers"] = row[-1]
        ln = line("bloom_ssd", {"machine": name}, fields, row[0])
        if ln:
            out.append(ln)
    return out


def earned_lines(db, a, b):
    """Hourly sums per Mac, kind and model for a <= ts < b. A job's model is its tag; Sandbox and base payments are
    tagged with their kind, so their per-job names do not each become a series."""
    sums = {}
    q = ("SELECT %s, kind, model, (ts / 3600) * 3600, micro_usd, COALESCE(completion_tokens, 0) FROM earnings"
         " WHERE ts >= ? AND ts < ?" % AX.EARN_MACHINE_SQL)
    for mid, kind, model, hour, micro, tokens in db.execute(q, (a, b)):
        kind = kind or "job"
        key = (mid or "unknown", kind, (model or "unknown") if kind == "job" else kind, hour)
        s = sums.setdefault(key, [0, 0, 0])
        s[0] += micro or 0
        s[1] += 1
        s[2] += tokens or 0
    out = []
    import bloom_machine_profiles as MPR
    names = MPR.names(db)
    for (mid, kind, model, hour), (micro, n, tokens) in sorted(sums.items(), key=lambda kv: (kv[0][3], kv[0][:3])):
        out.append(line("bloom_earned", {"machine": names.get(mid, mid), "kind": kind, "model": model},
                         {"micro_usd": (micro, "i"), "usd": (micro / 1e6, "f"), "count": (n, "i"), "tokens": (tokens, "i")},
                         hour))
    return out


def driver(snap):
    """What chose this Mac's model: autopilot (wins), bloomgauge, manual, or unknown when the signals are missing.
    Same reading as bloom_advice.autopilot_on / bloomgauge_block (client/bloom_control.py)."""
    prov = (snap.get("settings") or {}).get("provider") or {}
    live = (snap.get("darkbloom") or {}).get("autopilot") or {}
    said = ((prov.get("backend.model_autopilot.enabled"), prov.get("backend.model_autopilot.paused")),
            (live.get("enabled"), live.get("paused")))
    if any(on is True and paused is not True for on, paused in said):
        return "autopilot"
    auto = (snap.get("host") or {}).get("bloomgauge_auto")
    if auto is True:
        return "bloomgauge"
    return "manual" if auto is False else "unknown"


def status_line(machine_id, snap, ts, name=None):
    d = snap.get("darkbloom") or {}
    m = snap.get("memory") or {}
    s = snap.get("sampler") or {}
    models = d.get("models") or []

    def num(v, kind):
        return (v, kind) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    def flag(v):
        return v if isinstance(v, bool) else None
    sb = snap.get("sandbox") or {}
    sl = sb.get("slots") or {}
    disk, cache, ws = sb.get("disk") or {}, sb.get("cache") or {}, sb.get("workspaces") or {}
    sbx = {"state": sb.get("state"), "mode": sb.get("mode"), "pause_reason": sb.get("pause_reason"), "session": sb.get("session"),
           "image_fetch": sb.get("image_fetch"), "version": sb.get("version"), "updating": flag(sb.get("updating")),
           "disks_online": flag(sb.get("disks_online")), "jobs_running": num(sb.get("jobs_running"), "i"),
           "status_age_s": num(sb.get("status_age_s"), "i"), "cache_state": cache.get("state"),
           "disk_root_volume": flag(disk.get("root_volume"))}
    for kind in ("linux", "macos"):
        for k in ("free", "total"):
            sbx["%s_%s" % (kind, k)] = num((sl.get(kind) or {}).get(k), "i")
    for pre, src, keys in (("disk", disk, ("free_bytes", "floor_bytes", "volume_bytes", "images", "image_bytes")),
                           ("cache", cache, ("used_bytes", "max_bytes", "room_bytes")),
                           ("ws", ws, ("count", "reserved_bytes", "room_bytes", "max_bytes"))):
        for k in keys:
            sbx["%s_%s" % (pre, k)] = num(src.get(k), "i")
    fields = {"sbx_" + k: v for k, v in sbx.items()}
    fields.update({
        "state": d.get("state"), "lifecycle": d.get("lifecycle"), "model_switch": d.get("model_switch"),
        "serving": ",".join(d.get("serving") or []), "warm": ",".join(d.get("warm_models") or []),
        "inference_active": flag(d.get("inference_active")), "loading": flag(d.get("load_transition_active")),
        "coordinator_connected": flag((d.get("coordinator") or {}).get("connected")),
        "running": (sum(int(r.get("running") or 0) for r in models), "i"),
        "waiting": (sum(int(r.get("waiting") or 0) for r in models), "i"),
        "mem_total_gb": num(m.get("total_gb"), "f"), "gpu_active_gb": num(m.get("gpu_active_gb"), "f"),
        "free_for_load_gb": num(m.get("free_for_load_gb"), "f"),
        "watts": num(s.get("watts"), "f"), "gpu_pct": num(s.get("gpu_pct"), "f"),
        "sandbox_jobs": num(s.get("sandbox_jobs"), "i"), "driver": driver(snap),
    })
    return line("bloom_status", {"machine": name or machine_id}, fields, ts)


def guard_line(g, ts, name):
    """The write guard's point from a snapshot's (already validated) sandbox_guard part, or None."""
    if not isinstance(g, dict) or g.get("on") is not True:
        return None
    f = {k: (g.get(k), "f") for k in ("gb_24h", "window_h", "pause_gb", "resume_gb")}
    f.update({k: g.get(k) for k in ("on", "paused_by_guard", "last_action", "last_action_at")})
    return line("bloom_sandbox_guard", {"machine": name}, f, ts)


def queue_status(db, machine_id, now, env=None):
    """After a status post (caller holds the lock): queue that snapshot as a point. No-op when the copy is off."""
    if config(env) is None:
        return False
    row = db.execute("SELECT snapshot FROM machine_now WHERE machine_id = ?", (machine_id,)).fetchone()
    if not row:
        return False
    try:
        snap = json.loads(row[0])
        name = tag_name(db, machine_id)
        ln = status_line(machine_id, snap, now, name)
        guard = guard_line(snap.get("sandbox_guard"), now, name)
    except (ValueError, TypeError, AttributeError):
        return False
    if not ln:
        return False
    ensure(db)
    cur = db.execute("INSERT INTO influx_outbox (line) VALUES (?)", (ln,))
    if guard:
        cur = db.execute("INSERT INTO influx_outbox (line) VALUES (?)", (guard,))
    if cur.lastrowid % 500 == 0:
        db.execute("DELETE FROM influx_outbox WHERE id <= ?", (cur.lastrowid - MAX_OUTBOX,))
    db.commit()
    return True


def queue_line(db, ln):
    """Queue one prepared line (caller holds the lock). No-op when the copy is off or the line is empty."""
    if not ln or config() is None:
        return False
    ensure(db)
    db.execute("INSERT INTO influx_outbox (line) VALUES (?)", (ln,))
    db.commit()
    return True


def queue_lines(db, lines):
    """Queue several prepared lines (caller holds the lock). No-op when the copy is off."""
    lines = [ln for ln in lines if ln]
    if not lines or config() is None:
        return False
    ensure(db)
    db.executemany("INSERT INTO influx_outbox (line) VALUES (?)", [(ln,) for ln in lines])
    db.commit()   # one commit for the whole post
    return True


# ---- sending ----

class InfluxError(Exception):
    code = None   # HTTP status when Influx answered


def _iso(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Client:
    def __init__(self, cfg, timeout=20):
        self.cfg, self.timeout = cfg, timeout

    def _post(self, path, params, body, ctype, gz=False):
        url = self.cfg["url"] + path + "?" + urllib.parse.urlencode(params)
        headers = {"Authorization": "Token " + self.cfg["token"], "Content-Type": ctype, "User-Agent": "bloom-ledger"}
        if gz:
            body = gzip.compress(body)
            headers["Content-Encoding"] = "gzip"
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:  # noqa: S310 - the operator's own Influx URL
                r.read(4096)
        except urllib.error.HTTPError as e:
            msg = e.read(400).decode("utf-8", "replace")
            try:
                msg = json.loads(msg).get("message") or msg
            except (ValueError, AttributeError):
                pass
            err = InfluxError("HTTP %d: %s" % (e.code, str(msg)[:200]))
            err.code = e.code
            raise err from None
        except (urllib.error.URLError, OSError) as e:
            raise InfluxError("%s: %s" % (type(e).__name__, str(getattr(e, "reason", e))[:200])) from None

    def write(self, lines):
        q = {"org": self.cfg["org"], "bucket": self.cfg["bucket"], "precision": "s"}
        for i in range(0, len(lines), BATCH):
            self._post("/api/v2/write", q, "\n".join(lines[i:i + BATCH]).encode(), "text/plain; charset=utf-8", gz=True)

    def delete(self, measurement, start, stop):
        body = json.dumps({"start": _iso(start), "stop": _iso(stop), "predicate": '_measurement="%s"' % measurement})
        self._post("/api/v2/delete", {"org": self.cfg["org"], "bucket": self.cfg["bucket"]}, body.encode(),
                   "application/json")


def _set_state(db, **kv):
    for k, v in kv.items():
        db.execute("INSERT OR REPLACE INTO influx_state (k, v) VALUES (?, ?)", (k, None if v is None else str(v)))
    db.commit()


def _chunk(what, lo, hi):
    """[a, b): the next piece of a dirty range. Earnings pieces are whole UTC hours."""
    if what == "earned":
        a = lo // 3600 * 3600
        return a, min(a + EARNED_CHUNK_S, (hi // 3600 + 1) * 3600)
    return lo, min(lo + POWER_CHUNK_S, hi + 1)


def _send_dirty(db, lock, client):
    """Send one piece of the oldest dirty range. Returns lines sent, or None when nothing is dirty."""
    with lock:
        row = db.execute("SELECT id, what, machine_id, lo, hi, gen FROM influx_dirty ORDER BY id LIMIT 1").fetchone()
        if row is None:
            return None
        rid, what, mid, lo, hi, gen = row
        a, b = _chunk(what, lo, hi)
        lines = (earned_lines(db, a, b) if what == "earned" else ssd_lines(db, mid, a, b) if what == "ssd"
                 else power_lines(db, mid, a, b))
    if what == "earned":
        client.delete("bloom_earned", a, b - 1)
    if lines:
        client.write(lines)
    with lock:
        if b > hi:
            db.execute("DELETE FROM influx_dirty WHERE id = ? AND gen = ?", (rid, gen))
        else:
            db.execute("UPDATE influx_dirty SET lo = ? WHERE id = ? AND gen = ?", (b, rid, gen))
        db.commit()
    return len(lines)


def _send_outbox(db, lock, client):
    with lock:
        rows = db.execute("SELECT id, line FROM influx_outbox ORDER BY id LIMIT ?", (BATCH,)).fetchall()
    if not rows:
        return None
    try:
        client.write([r[1] for r in rows])
    except InfluxError as e:
        if e.code not in (400, 422):   # auth, bucket, rate or server trouble: keep the points and retry
            raise
        # Influx refused these lines as bad data: retrying forever would block every later point, so drop the batch
        print("influx: dropped %d queued lines rejected by Influx (%s)" % (len(rows), e))
    with lock:
        db.execute("DELETE FROM influx_outbox WHERE id <= ?", (rows[-1][0],))
        db.commit()
    return len(rows)


def flush(db, lock, now=None, client=None, env=None, budget_s=45.0):
    """Send waiting status points, then changed power and earnings, for up to `budget_s`. Database reads and writes
    happen in short holds of `lock`; the HTTP calls run outside it. Returns None when the copy is off, else
    {state: ok|error|not_configured, sent, more, error}."""
    cfg = config(env)
    if cfg is None:
        return None
    now = time.time() if now is None else now
    with lock:
        ensure(db)
        db.commit()
        if cfg["missing"]:
            err = "not set: " + ", ".join(cfg["missing"])
            _set_state(db, last_error=err, last_error_at=int(now))
            return {"state": "not_configured", "sent": 0, "more": False, "error": err}
        seed(db, now)
    client = client or Client(cfg)
    t0, sent, more = time.monotonic(), 0, False
    try:
        for step in (_send_outbox, _send_dirty):
            while True:
                if time.monotonic() - t0 > budget_s:
                    more = True
                    break
                n = step(db, lock, client)
                if n is None:
                    break
                sent += n
            if more:
                break
    except InfluxError as e:
        with lock:
            _set_state(db, last_error=str(e), last_error_at=int(now))
        return {"state": "error", "sent": sent, "more": False, "error": str(e)}
    with lock:
        _set_state(db, last_ok_at=int(now), last_error=None, last_error_at=None)
    return {"state": "ok", "sent": sent, "more": more, "error": None}


def health(db, now, env=None):
    """For doctor: None when off, else {state, detail}."""
    cfg = config(env)
    if cfg is None:
        return None
    if cfg["missing"]:
        return {"state": "error", "detail": "not set: " + ", ".join(cfg["missing"])}
    try:   # read only: doctor opens the live database
        st = dict(db.execute("SELECT k, v FROM influx_state"))
        waiting = db.execute("SELECT COUNT(*) FROM influx_outbox").fetchone()[0]
        dirty = db.execute("SELECT COUNT(*) FROM influx_dirty").fetchone()[0]
    except sqlite3.OperationalError:
        return {"state": "waiting", "detail": "no write yet (the server has not started the copy)"}
    tail = "%d status point%s waiting, %d range%s to copy" % (waiting, "" if waiting == 1 else "s", dirty, "" if dirty == 1 else "s")
    if st.get("last_error"):
        return {"state": "error", "detail": "%s (%s)" % (st["last_error"], tail)}
    if not st.get("last_ok_at"):
        return {"state": "waiting", "detail": "no write yet (%s)" % tail}
    return {"state": "ok", "detail": "last write %d min ago (%s)" % (max(0, now - int(st["last_ok_at"])) // 60, tail)}
