"""Fan speeds over time: what each Mac's fans were doing (the Mac sends them inside its "Now" status post; client/bloom_fans.py
reads them from the Apple SMC, read only), kept so a fan that slowed down, stalled or stopped reporting is noticed.

A sample is one row per fan: rpm, the target the Mac asked for, the fan's minimum and maximum, and its mode. At most one
sample per Mac per MIN_GAP_S is kept, and samples older than KEEP_DAYS are deleted. Anything not believable is left out:
a fan number outside 0..15, more than MAX_FANS fans, or a number that is not finite or outside 0..MAX_RPM drops that fan.

Alerts (alerts()): each is open while its condition holds in the Mac's two newest stored samples, so it is one alert per
episode and it clears by itself.
  fan-low      a fan under the Mac's floor (the profile setting fan_min_pct, percent of the fan's max; unset = off) in two
               consecutive samples at least MIN_GAP_S apart; it stays open until two consecutive samples at or over the floor
               (a fan hovering at the floor is one episode), looking back HISTORY samples.
  fan-stalled  rpm under STALL_RPM while the target is over STALL_TARGET, in two consecutive samples. Always on.
  fans-missing a Mac that stored fan samples in the last 24 h and is still posting status has stored none for MISSING_S
               (the sampler broke). Always on. Not raised when its latest post has no "fans" key (an old or rolled-back client)."""
import json
import math

import bloom_influx as IFX

SCHEMA = ("CREATE TABLE IF NOT EXISTS fan_samples (machine_id TEXT NOT NULL, sampled_at REAL NOT NULL, fan INTEGER NOT NULL,"
          " rpm REAL, target REAL, min REAL, max REAL, mode INTEGER, PRIMARY KEY (machine_id, sampled_at, fan))")
MIN_GAP_S = 60
KEEP_DAYS = 30
DAY = 86400
MAX_FANS = 16
MAX_RPM = 20000
STALL_RPM = 100
STALL_TARGET = 500
MISSING_S = 15 * 60
HISTORY = 12             # fan-low looks at this many newest samples
FRESH_S = 15 * 60          # fan-low and fan-stalled read samples no older than this
STILL_POSTING_S = 10 * 60  # a Mac whose last status post is newer than this is "still posting"


def ensure(db):
    db.execute(SCHEMA)


def _num(v, hi=MAX_RPM):
    """The value as a float when it is a finite number in 0..hi, else None."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = float(v)
    return v if math.isfinite(v) and 0 <= v <= hi else None


def clean(fans):
    """[{"fan", "rpm", "target", "min", "max", "mode"}] of the believable fans in a snapshot's "fans" part, at most MAX_FANS.
    A fan with a bad fan number, a missing or bad rpm, or any other value present but not believable is dropped."""
    if not isinstance(fans, list):
        return []
    out, seen = [], set()
    for f in fans[:MAX_FANS]:
        if not isinstance(f, dict):
            continue
        n = f.get("fan")
        if isinstance(n, bool) or not isinstance(n, int) or not 0 <= n <= 15 or n in seen:
            continue
        rpm = _num(f.get("rpm"))
        vals = {k: (None if f.get(k) is None else _num(f.get(k))) for k in ("target", "min", "max")}
        mode = f.get("mode")
        if rpm is None or any(f.get(k) is not None and vals[k] is None for k in vals):
            continue
        if mode is not None and (isinstance(mode, bool) or not isinstance(mode, int) or not 0 <= mode <= 255):
            continue
        seen.add(n)
        out.append({"fan": n, "rpm": rpm, "target": vals["target"], "min": vals["min"], "max": vals["max"], "mode": mode})
    return out


def record(db, machine_id, fans, now):
    """Keep one sample (one row per fan) from a status post. Returns the stored rows, or None when nothing was stored (no
    usable fans, or the Mac's last sample is less than MIN_GAP_S old)."""
    rows = clean(fans)
    if not rows:
        return None
    ensure(db)
    last = db.execute("SELECT MAX(sampled_at) FROM fan_samples WHERE machine_id = ?", (machine_id,)).fetchone()[0]
    if last is not None and now - last < MIN_GAP_S:
        return None
    for r in rows:
        db.execute("INSERT OR REPLACE INTO fan_samples (machine_id, sampled_at, fan, rpm, target, min, max, mode)"
                   " VALUES (?,?,?,?,?,?,?,?)", (machine_id, now, r["fan"], r["rpm"], r["target"], r["min"], r["max"], r["mode"]))
    db.execute("DELETE FROM fan_samples WHERE machine_id = ? AND sampled_at < ?", (machine_id, now - KEEP_DAYS * DAY))
    db.commit()
    return rows


def pct(row):
    """rpm as a percent of the fan's max (rounded to 0.1), or None when the max is not known."""
    mx, rpm = row.get("max"), row.get("rpm")
    return round(rpm / mx * 100.0, 1) if mx and rpm is not None and mx > 0 else None


def influx_lines(machine_name, rows, ts):
    """Line protocol, one point per fan: tags machine and fan; fields rpm, target, min, max, pct (floats; pct only when max > 0)
    and mode (integer)."""
    out = []
    for r in rows:
        f = {k: (r[k], "f") for k in ("rpm", "target", "min", "max") if r.get(k) is not None}
        p = pct(r)
        if p is not None:
            f["pct"] = (r["rpm"] / r["max"] * 100.0, "f")
        if r.get("mode") is not None:
            f["mode"] = (r["mode"], "i")
        ln = IFX.line("bloom_fans", {"machine": machine_name, "fan": str(r["fan"])}, f, ts)
        if ln:
            out.append(ln)
    return out


def _dict(r):
    return dict(zip(("sampled_at", "fan", "rpm", "target", "min", "max", "mode"), r))


def latest(db, machine_id):
    """{"sampled_at", "fans": [{"fan", "rpm", "target", "min", "max", "mode", "pct"}]} from the Mac's newest sample, or None."""
    ensure(db)
    at = db.execute("SELECT MAX(sampled_at) FROM fan_samples WHERE machine_id = ?", (machine_id,)).fetchone()[0]
    if at is None:
        return None
    fans = []
    for r in db.execute("SELECT sampled_at, fan, rpm, target, min, max, mode FROM fan_samples WHERE machine_id = ? AND sampled_at = ?"
                        " ORDER BY fan", (machine_id, at)):
        d = _dict(r)
        d.pop("sampled_at")
        d["pct"] = pct(d)
        fans.append(d)
    return {"sampled_at": at, "fans": fans}


def _recent(db, machine_id, n):
    """[(sampled_at, {fan: row dict})] for the Mac's n newest samples, newest first (indexed on the primary key)."""
    times = [r[0] for r in db.execute("SELECT DISTINCT sampled_at FROM fan_samples WHERE machine_id = ?"
                                      " ORDER BY sampled_at DESC LIMIT ?", (machine_id, n))]
    if not times:
        return []
    by = {t: {} for t in times}
    for r in db.execute("SELECT sampled_at, fan, rpm, target, min, max, mode FROM fan_samples WHERE machine_id = ? AND sampled_at >= ?",
                        (machine_id, times[-1])):
        by[r[0]][r[1]] = _dict(r)
    return [(t, by[t]) for t in times]


def _machines(db):
    """Every machine_id with samples, in order, one indexed probe per Mac (no scan of the whole table)."""
    cur = ""
    while True:
        r = db.execute("SELECT machine_id FROM fan_samples WHERE machine_id > ? ORDER BY machine_id LIMIT 1", (cur,)).fetchone()
        if r is None:
            return
        cur = r[0]
        yield cur


def _low_open(samples, n, floor):
    """True when fan n's fan-low episode is open: newest first, take consecutive sample pairs; a pair both under the floor
    opens it, a pair both at or over the floor closes it, a mixed pair decides nothing (look one sample further back), and a
    sample without the fan ends the look. Two samples more than FRESH_S apart also end it: what came before a gap does not
    count toward "low for a while"."""
    for i in range(len(samples) - 1):
        if samples[i][0] - samples[i + 1][0] > FRESH_S:
            return False
        a, b = samples[i][1].get(n), samples[i + 1][1].get(n)
        if a is None or b is None:
            return False
        pa, pb = pct(a), pct(b)
        if pa is None or pb is None:
            return False
        if pa < floor and pb < floor:
            return True
        if pa >= floor and pb >= floor:
            return False
    return False


def _posts_fans(db, mid):
    """False when the Mac's latest status post came from a client that does not send fans at all (an old or rolled-back
    client), True otherwise (a new client sends "fans": a list, or null when its read failed). bloom_now_store.sanitize
    records that as the snapshot's "fans_sent" marker (the fans themselves are not kept in the snapshot); a snapshot
    stored before the marker existed counts as not sent until the Mac's next post."""
    try:
        got = db.execute("SELECT snapshot FROM machine_now WHERE machine_id = ?", (mid,)).fetchone()
        return json.loads(got[0]).get("fans_sent") is True
    except Exception:   # noqa: BLE001 - unreadable status: keep the old behaviour
        return True


def _fmt(v):
    return ("%.1f" % v).rstrip("0").rstrip(".")


def alerts(db, now, floors, names=None):
    """Open fan alerts: [{"alert", "machine_id", "name", "key", "text", ...}]. `floors` is {machine_id: fan_min_pct} (a Mac
    without an entry has no fan-low alert). Each fan has its own alert (its key is "fan<n>")."""
    ensure(db)
    names = names or {}
    out = []
    for mid in _machines(db):
        who = names.get(mid, mid)
        samples = _recent(db, mid, HISTORY)
        if len(samples) >= 2 and now - samples[0][0] <= FRESH_S and samples[0][0] - samples[1][0] >= MIN_GAP_S:
            new, old = samples[0][1], samples[1][1]
            floor = floors.get(mid)
            for n in sorted(new):
                if n not in old:
                    continue
                a, b = new[n], old[n]
                if floor is not None and _low_open(samples, n, floor):
                    pa = pct(a)
                    if pa < floor:
                        text = ("%s: fan %d is at %d rpm (%s%% of its maximum), under the %s%% you set. "
                                "Check that a fan-control app still holds the fans up." % (who, n, round(a["rpm"]), _fmt(pa), _fmt(floor)))
                    else:
                        text = ("%s: fan %d is back at %d rpm (%s%% of its maximum), at or over the %s%% you set, but it was under it "
                                "a moment ago and has not held there for two samples." % (who, n, round(a["rpm"]), _fmt(pa), _fmt(floor)))
                    out.append({"alert": "fan-low", "machine_id": mid, "name": who, "key": "fan%d" % n, "fan": n,
                                "rpm": a["rpm"], "pct": pa, "floor_pct": floor, "text": text})
                if all(r["rpm"] is not None and r["target"] is not None and r["rpm"] < STALL_RPM and r["target"] > STALL_TARGET for r in (a, b)):
                    out.append({"alert": "fan-stalled", "machine_id": mid, "name": who, "key": "fan%d" % n, "fan": n,
                                "rpm": a["rpm"], "target": a["target"],
                                "text": "%s: fan %d is at %d rpm but its target is %d rpm. The fan may have stalled or failed."
                                        % (who, n, round(a["rpm"]), round(a["target"]))})
        last = samples[0][0] if samples else None
        if last is not None and now - DAY < last <= now - MISSING_S:
            try:
                got = db.execute("SELECT received_at FROM machine_now WHERE machine_id = ?", (mid,)).fetchone()
            except Exception:   # noqa: BLE001 - no status table yet
                got = None
            if got and now - got[0] <= STILL_POSTING_S and _posts_fans(db, mid):
                out.append({"alert": "fans-missing", "machine_id": mid, "name": who,
                            "text": "%s: no fan speeds have been stored for %d minutes although the Mac is still posting. "
                                    "The fan sampler on the Mac may have broken." % (who, MISSING_S // 60)})
    return out
