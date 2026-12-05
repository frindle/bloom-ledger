"""SSD writes over time: how much each Mac writes to its internal SSD per day (what Darkbloom model loads and switches wear).

Each Mac sends, inside its "Now" status post, the internal SSD's cumulative "Bytes (Write)" counter and its boot time. The
counter restarts at zero on every boot, so the ledger keeps the raw samples (machine, time, boot, counter and the SSD's own health
fields) and works the daily figures out from consecutive pairs:
  same boot, counter up   -> the difference, spread over the time between the two samples (a gap spreads over its days)
  new boot (or counter down with no reboot: a wrap or a bad reading) -> the counter is what was written since boot, spread
                             from the boot time (or the previous sample, if later) to this sample; the unseen end of the
                             previous boot is not guessed
  an impossible jump (above MAX_RATE_BPS for the time between samples) -> counted as nothing
Nothing is ever negative and no sample is counted twice. Days are UTC."""
import datetime as dt

HEALTH = ("percentage_used", "available_spare", "available_spare_threshold", "critical_warning", "media_errors",
          "unsafe_shutdowns", "bytes_written_life", "bytes_read_life", "capacity_bytes")
ATTR_INT = ("dbk_written", "user_written", "swapout_bytes")   # bytes since the previous client sample, by who wrote them
ATTR = ATTR_INT + ("top_writers",)                            # top_writers: "name=bytes,name=bytes" (3 at most)
SCHEMA = ("CREATE TABLE IF NOT EXISTS ssd_samples (machine_id TEXT NOT NULL, sampled_at REAL NOT NULL, boot INTEGER NOT NULL,"
          " bytes_written INTEGER NOT NULL, " + ", ".join(h + " INTEGER" for h in HEALTH) + ", "
          + ", ".join(a + " INTEGER" for a in ATTR_INT) + ", top_writers TEXT, PRIMARY KEY (machine_id, sampled_at))")
LIMITS = {"percentage_used": 255, "available_spare": 100, "available_spare_threshold": 100, "critical_warning": 255, "capacity_bytes": 10 ** 15}


# Plain SQL text, no formatting at run time (the column lists above are fixed; test_ssd_writes checks these stay in step).
_ADD_ATTR = {"dbk_written": "ALTER TABLE ssd_samples ADD COLUMN dbk_written INTEGER",
             "user_written": "ALTER TABLE ssd_samples ADD COLUMN user_written INTEGER",
             "swapout_bytes": "ALTER TABLE ssd_samples ADD COLUMN swapout_bytes INTEGER",
             "top_writers": "ALTER TABLE ssd_samples ADD COLUMN top_writers TEXT"}
INSERT_COLS = ("machine_id", "sampled_at", "boot", "bytes_written", "percentage_used", "available_spare",
               "available_spare_threshold", "critical_warning", "media_errors", "unsafe_shutdowns", "bytes_written_life",
               "bytes_read_life", "capacity_bytes", "dbk_written", "user_written", "swapout_bytes", "top_writers")
_INSERT = ("INSERT OR REPLACE INTO ssd_samples (machine_id, sampled_at, boot, bytes_written, percentage_used, available_spare,"
           " available_spare_threshold, critical_warning, media_errors, unsafe_shutdowns, bytes_written_life, bytes_read_life,"
           " capacity_bytes, dbk_written, user_written, swapout_bytes, top_writers)"
           " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)")


def ensure(db):
    """Create the table, and add any health column an older database lacks (existing rows get NULL there)."""
    db.execute(SCHEMA)
    have = {r[1] for r in db.execute("PRAGMA table_info(ssd_samples)")}
    for h in HEALTH:
        if h not in have:
            db.execute("ALTER TABLE ssd_samples ADD COLUMN %s INTEGER" % h)
    for a in ATTR:
        if a not in have:
            db.execute(_ADD_ATTR[a])


MIN_GAP_S = 240           # keep at most one sample per 4 minutes per Mac (the Mac posts every minute)
KEEP_DAYS = 400
BOOT_TOLERANCE_S = 120    # kern.boottime moves by a few seconds when the clock is corrected: not a reboot
MAX_COUNTER = 10 ** 18
MAX_RATE_BPS = 20 * 10 ** 9   # no internal SSD writes faster than this for a whole interval: a bigger jump is a bad reading
DAY = 86400


def _int(v, lo=0, hi=MAX_COUNTER):
    return v if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi else None


MAX_ATTR = 10 ** 13          # 10 TB between two samples is not a believable figure
_NAME_OK = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._- ")


def clean_writers(v):
    """The top_writers string re-built from its valid "name=bytes" parts (3 at most, a safe basename each), or None."""
    if not isinstance(v, str):
        return None
    out = []
    for part in v[:400].split(",")[:3]:
        name, eq, n = part.rpartition("=")
        if eq and name and len(name) <= 40 and all(c in _NAME_OK for c in name) and n.isdigit() and len(n) <= 14:
            out.append("%s=%d" % (name, int(n)))
    return ",".join(out) or None


def clean(ssd, now):
    """{"boot", "bytes_written", <health fields>} from a snapshot's "ssd" part (a health field that is not believable becomes
    None), or None when the counter or the boot time is missing or not believable."""
    if not isinstance(ssd, dict):
        return None
    boot, written = _int(ssd.get("boot"), 1, int(now) + DAY), _int(ssd.get("bytes_written"))
    if boot is None or written is None:
        return None
    out = {"boot": boot, "bytes_written": written}
    for k in HEALTH:
        out[k] = _int(ssd.get(k), 0, LIMITS.get(k, MAX_COUNTER))
    for k in ATTR_INT:   # absent from an older client: None
        out[k] = _int(ssd.get(k), 0, MAX_ATTR)
    out["top_writers"] = clean_writers(ssd.get("top_writers"))
    return out


def record(db, machine_id, ssd, now):
    """Keep one sample from a status post. Returns the bytes written since the previous sample when a row was stored with
    one before it, else None (nothing usable, the first sample, or too soon after the last one)."""
    c = clean(ssd, now)
    if c is None:
        return None
    ensure(db)
    last = db.execute("SELECT sampled_at, boot, bytes_written FROM ssd_samples WHERE machine_id = ? ORDER BY sampled_at DESC LIMIT 1",
                      (machine_id,)).fetchone()
    if last and now - last[0] < MIN_GAP_S:
        return None
    db.execute(_INSERT, (machine_id, now, c["boot"], c["bytes_written"]) + tuple(c[k] for k in HEALTH + ATTR))
    db.execute("DELETE FROM ssd_samples WHERE machine_id = ? AND sampled_at < ?", (machine_id, now - KEEP_DAYS * DAY))
    db.commit()
    if not last:
        return None
    return sum(b for _t0, _t1, b in pieces([(last[0], last[1], last[2]), (now, c["boot"], c["bytes_written"])]))


def pieces(rows):
    """[(t0, t1, bytes)] for each consecutive pair of samples (time, boot, counter, units), oldest first."""
    out = []
    for a, b in zip(rows, rows[1:]):
        (t0, b0, w0), (t1, b1, w1) = a[:3], b[:3]
        if t1 <= t0:
            continue
        if abs(b1 - b0) <= BOOT_TOLERANCE_S and w1 >= w0:
            n, start = w1 - w0, t0
        else:   # a reboot, or the counter went down by itself: the new counter is what was written since it started
            n, start = w1, max(t0, float(b1))
            if start >= t1:
                start = t0
        if n > MAX_RATE_BPS * (t1 - start):
            n = 0
        if n:
            out.append((start, t1, n))
    return out


def per_day(rows):
    """{"YYYY-MM-DD" (UTC): bytes} from the samples, each piece spread over the days it covers in proportion to time."""
    days = {}
    for t0, t1, n in pieces(rows):
        span = t1 - t0
        d = int(t0) // DAY
        while d * DAY < t1:
            lo, hi = max(t0, d * DAY), min(t1, (d + 1) * DAY)
            if hi > lo:
                key = dt.datetime.fromtimestamp(d * DAY, dt.timezone.utc).strftime("%Y-%m-%d")
                days[key] = days.get(key, 0.0) + n * (hi - lo) / span
            d += 1
    return {k: int(round(v)) for k, v in days.items()}


def series(db, machine_id, now, days=90):
    """{"days": [{"day", "bytes"}] oldest first for the last `days` UTC days (0 for a day with no writes seen),
    "lifetime_bytes", "last_sample_at"}; None when this Mac never sent a sample."""
    ensure(db)
    start = (int(now) // DAY - days) * DAY
    rows = db.execute("SELECT sampled_at, boot, bytes_written FROM ssd_samples WHERE machine_id = ? AND sampled_at >= ?"
                      " ORDER BY sampled_at", (machine_id, start - DAY)).fetchall()
    if not rows:
        return None
    got = per_day([tuple(r) for r in rows])
    out = []
    for i in range(days, -1, -1):
        key = dt.datetime.fromtimestamp((int(now) // DAY - i) * DAY, dt.timezone.utc).strftime("%Y-%m-%d")
        out.append({"day": key, "bytes": got.get(key, 0)})
    life = db.execute("SELECT bytes_written_life FROM ssd_samples WHERE machine_id = ? AND bytes_written_life IS NOT NULL"
                      " ORDER BY sampled_at DESC LIMIT 1", (machine_id,)).fetchone()
    return {"days": out, "lifetime_bytes": life[0] if life else None, "last_sample_at": rows[-1][0]}


def summary(s):
    """Per-Mac figures for the page from a `series` result (90 days): GB per day over the last 30 and 90 days, and the lifetime.
    The current partial day is left out of the averages; a window counts only the days since the first sample."""
    if not s:
        return None
    days = s["days"][:-1]
    first = next((i for i, d in enumerate(days) if d["bytes"]), None)

    def avg(n):
        w = [d["bytes"] for d in days[max(first, len(days) - n):]] if first is not None else []
        return round(sum(w) / len(w) / 1e9, 2) if w else None
    return {"gb_today": round(s["days"][-1]["bytes"] / 1e9, 2), "gb_per_day_7": avg(7), "gb_per_day_30": avg(30), "gb_per_day_90": avg(90), "lifetime_bytes": s["lifetime_bytes"],
            "last_sample_at": s["last_sample_at"]}


def view(db, ids, now, days=30):
    """GET /v1/ssd: {"machines": [{"machine_id", "days", "summary", ...}]} for every machine in `ids`."""
    import bloom_ssd_health as H
    import bloom_ssd_watch as W
    days = max(1, min(int(days), 365))
    out = []
    for mid in ids:
        s = series(db, mid, now, days)
        out.append({"machine_id": mid, "series": s, "summary": H.overview(db, mid, now) if s else None,
                    "attribution": W.attribution_view(db, mid, now) if s else None})
    return {"at": now, "machines": out}


def influx_line(machine_id, written_since_last, counter, ts, name=None, attr=None):
    """The per-sample point; `attr` (a `clean` result) adds the attribution fields it has."""
    import bloom_influx as IFX
    fields = {"written_bytes": (written_since_last, "i"), "counter_bytes": (counter, "i")}
    fields.update({k: (attr[k], "i") for k in ATTR_INT if attr and attr.get(k) is not None})
    if attr and attr.get("top_writers"):
        fields["top_writers"] = attr["top_writers"]
    return IFX.line("bloom_ssd", {"machine": name or machine_id}, fields, ts)

