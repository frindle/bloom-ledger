"""SSD write surges and where the writes came from (stdlib only).

Hourly writes per Mac come from the same counter deltas as the daily figures (bloom_ssd_store.pieces: reboots handled,
impossible jumps counted as nothing), spread over UTC hours in proportion to time. The alert `ssd-write-surge` opens when
  - 2 consecutive hours each exceed max(hour floor, hour factor x the median hourly writes of the 7 days before that hour), or
  - a UTC day exceeds max(day floor, day factor x the median daily writes of the 7 days before it).
A Mac with less than 2 days of history (48 hours for the hourly rule, 2 whole earlier days for the daily rule) is judged
on the floors only. The hour or day in progress counts once it already exceeds its limit (it can only grow).
An episode is the run of heavy hours (hours over their hourly limit, and the busy hours of a heavy day) with fewer than
`quiet_h` quiet hours between them; the alert stays open for the whole episode and closes once `quiet_h` quiet hours have
passed after its last heavy hour, so one episode is one alert and a new one after that is a new alert. The state is worked
out from the stored samples each time, nothing else is kept.

Settings (environment, defaults below; a value that is not a number in its range is ignored):
  BLOOM_SSD_SURGE_HOUR_GB 25, BLOOM_SSD_SURGE_HOUR_X 4, BLOOM_SSD_SURGE_DAY_GB 250, BLOOM_SSD_SURGE_DAY_X 2,
  BLOOM_SSD_SURGE_QUIET_H 6.

Attribution: the client sends, per sample, the bytes written since its previous sample by Darkbloom's processes, by every
process it can read, the swap-out bytes and the 3 biggest writers. split() adds them up over a window: Darkbloom, swap,
other user processes (all readable processes minus Darkbloom) and the rest (system: the part of the SSD's writes no
readable process or swap accounts for). Process counters are logical writes and can exceed the SSD's own count, so the
parts are scaled down together when they add up to more than the total. Only samples that carry attribution count."""
import math
import os
import statistics

import bloom_ssd_store as S

HOUR = 3600
DAY = S.DAY
GB = 10 ** 9
SEARCH_H = 48          # episodes older than this are over (the longest quiet time is 72 h)
HISTORY_H = 7 * 24
MIN_HISTORY_H = 48
MIN_HISTORY_DAYS = 2
FETCH_S = 10 * DAY
DEFAULTS = {"hour_gb": 25.0, "hour_x": 4.0, "day_gb": 250.0, "day_x": 2.0, "quiet_h": 6}
_ENV = {"hour_gb": ("BLOOM_SSD_SURGE_HOUR_GB", 1, 10 ** 5), "hour_x": ("BLOOM_SSD_SURGE_HOUR_X", 1, 1000),
        "day_gb": ("BLOOM_SSD_SURGE_DAY_GB", 1, 10 ** 6), "day_x": ("BLOOM_SSD_SURGE_DAY_X", 1, 1000),
        "quiet_h": ("BLOOM_SSD_SURGE_QUIET_H", 1, 72)}


def settings(env=None):
    """The surge settings from the environment (or the mapping `env`), each validated, else its default."""
    env = os.environ if env is None else env
    out = dict(DEFAULTS)
    for key, (name, lo, hi) in _ENV.items():
        try:
            v = float(str(env.get(name, "")).strip())
        except ValueError:
            continue
        if not math.isfinite(v) or not lo <= v <= hi or (key == "quiet_h" and v != int(v)):
            continue
        out[key] = int(v) if key == "quiet_h" else v
    return out


def buckets(rows, unit):
    """{bucket index: bytes} of the counter deltas between consecutive samples, spread over `unit`-second buckets by time."""
    out = {}
    for t0, t1, n in S.pieces(rows):
        i = int(t0) // unit
        while i * unit < t1:
            lo, hi = max(t0, i * unit), min(t1, (i + 1) * unit)
            if hi > lo:
                out[i] = out.get(i, 0.0) + n * (hi - lo) / (t1 - t0)
            i += 1
    return out


def _median(vals):
    return statistics.median(vals) if vals else 0


def hour_limit(hb, h, first_h, cfg):
    """The bytes an hour must exceed to count as heavy."""
    floor = cfg["hour_gb"] * GB
    if h - first_h < MIN_HISTORY_H:
        return floor
    return max(floor, cfg["hour_x"] * _median([hb.get(x, 0) for x in range(max(h - HISTORY_H, first_h), h)]))


def day_limit(days_b, d, first_d, cfg):
    """The bytes a UTC day must exceed to count as heavy (the first, partial day never counts as history)."""
    floor = cfg["day_gb"] * GB
    days = range(max(d - 7, first_d + 1), d)
    if len(days) < MIN_HISTORY_DAYS:
        return floor
    return max(floor, cfg["day_x"] * _median([days_b.get(x, 0) for x in days]))


def _rows(db, mid, now):
    S.ensure(db)
    first = db.execute("SELECT MIN(sampled_at) FROM ssd_samples WHERE machine_id = ?", (mid,)).fetchone()[0]
    rows = [tuple(r) for r in db.execute("SELECT sampled_at, boot, bytes_written FROM ssd_samples WHERE machine_id = ?"
                                          " AND sampled_at >= ? AND sampled_at <= ? ORDER BY sampled_at", (mid, now - FETCH_S, now))]
    return first, rows


def episode(db, mid, now, env=None):
    """The latest surge episode that is still open for this Mac, or None:
    {"first_h", "last_h", "gb", "peak_gb", "usual_gb", "split"} (hour numbers are UTC hours since the epoch)."""
    cfg = settings(env)
    first, rows = _rows(db, mid, now)
    if first is None or len(rows) < 2:
        return None
    hb, days_b = buckets(rows, HOUR), buckets(rows, DAY)
    cur_h, first_h, cur_d, first_d = int(now) // HOUR, int(first) // HOUR, int(now) // DAY, int(first) // DAY
    hot = {h for h in range(cur_h - SEARCH_H, cur_h + 1) if hb.get(h, 0) > hour_limit(hb, h, first_h, cfg)}
    active = set(hot)
    trig = {h for h in hot if h - 1 in hot}
    for d in range(cur_d - 2, cur_d + 1):
        lim = day_limit(days_b, d, first_d, cfg)
        if days_b.get(d, 0) > lim:
            busy = {h for h in range(d * 24, min((d + 1) * 24, cur_h + 1)) if hb.get(h, 0) > lim / 24}
            active |= busy
            trig |= busy
    clusters, cur = [], []
    for h in sorted(active):
        if cur and h - cur[-1] - 1 >= cfg["quiet_h"]:
            clusters.append(cur)
            cur = []
        cur.append(h)
    if cur:
        clusters.append(cur)
    real = [c for c in clusters if any(h in trig for h in c)]
    if not real:
        return None
    c = real[-1]
    if now - (c[-1] + 1) * HOUR >= cfg["quiet_h"] * HOUR:
        return None
    span = range(c[0], c[-1] + 1)
    before = [hb.get(x, 0) for x in range(max(c[0] - HISTORY_H, first_h), c[0])] if c[0] - first_h >= MIN_HISTORY_H else []
    return {"first_h": c[0], "last_h": c[-1], "gb": sum(hb.get(h, 0) for h in span) / GB, "peak_gb": max(hb.get(h, 0) for h in span) / GB,
            "usual_gb": _median(before) / GB if before else None, "split": split(db, mid, c[0] * HOUR, (c[-1] + 1) * HOUR)}


def split(db, mid, lo, hi):
    """Who wrote what between `lo` and `hi` (epoch seconds), from the samples that end inside it:
    {"gb" (all internal writes), "attributed_gb" (the part from samples that carry attribution), "darkbloom_pct", "swap_pct",
    "other_pct", "system_pct" (whole percents of the attributed part; None without attribution), "top": [(name, gb)]}."""
    S.ensure(db)
    prev = db.execute("SELECT sampled_at, boot, bytes_written, dbk_written, user_written, swapout_bytes, top_writers"
                      " FROM ssd_samples WHERE machine_id = ? AND sampled_at <= ? ORDER BY sampled_at DESC LIMIT 1",
                      (mid, lo)).fetchone()
    after = db.execute("SELECT sampled_at, boot, bytes_written, dbk_written, user_written, swapout_bytes, top_writers"
                       " FROM ssd_samples WHERE machine_id = ? AND sampled_at > ? ORDER BY sampled_at ASC", (mid, lo))
    rows = ([tuple(prev)] if prev else []) + [tuple(r) for r in after if r[0] <= hi]
    total = cov = dbk = user = swap = 0
    names = {}
    for a, b in zip(rows, rows[1:]):
        n = sum(x for _t0, _t1, x in S.pieces([a[:3], b[:3]]))
        total += n
        if b[3] is None or b[4] is None:
            continue
        cov += n
        dbk, user, swap = dbk + b[3], user + b[4], swap + (b[5] or 0)
        for part in (b[6] or "").split(","):
            nm, _eq, v = part.rpartition("=")
            if nm and v.isdigit():
                names[nm] = names.get(nm, 0) + int(v)
    out = {"gb": total / GB, "attributed_gb": cov / GB, "darkbloom_pct": None, "swap_pct": None, "other_pct": None, "system_pct": None,
           "top": [(k, v / GB) for k, v in sorted(names.items(), key=lambda kv: (-kv[1], kv[0]))[:3]]}
    if cov > 0:
        other = max(0, user - dbk)
        den = max(cov, dbk + swap + other)
        d, s, o = (round(100 * x / den) for x in (dbk, swap, other))
        out.update(darkbloom_pct=d, swap_pct=s, other_pct=o, system_pct=max(0, 100 - d - s - o))
    return out


def _gb(n):
    return ("%.1f" % n).rstrip("0").rstrip(".") if n < 10 else "%d" % round(n)


def surge_text(ep):
    """The alert text (the caller puts the Mac's name in front): GB, hours, the usual level, the shares and top writers."""
    h = ep["last_h"] - ep["first_h"] + 1
    t = "SSD write surge: %s GB over %d h (busiest hour %s GB%s)." % (
        _gb(ep["gb"]), h, _gb(ep["peak_gb"]), "" if ep["usual_gb"] is None else ", usual %s GB per hour" % _gb(ep["usual_gb"]))
    sp = ep["split"]
    if sp["darkbloom_pct"] is None:
        return t + " Where the writes came from is not known (this Mac sends no attribution yet)."
    t += " Darkbloom %d%%, swap %d%%, other user processes %d%%, system %d%%." % (
        sp["darkbloom_pct"], sp["swap_pct"], sp["other_pct"], sp["system_pct"])
    if sp["top"]:
        t += " Top writers: " + ", ".join("%s %s GB" % (n, _gb(g)) for n, g in sp["top"]) + "."
    return t


def alerts(db, now, env=None):
    """[{"alert": "ssd-write-surge", "machine_id", "level", "text", ...}] for each Mac whose surge episode is open."""
    S.ensure(db)
    out = []
    for (mid,) in db.execute("SELECT DISTINCT machine_id FROM ssd_samples ORDER BY machine_id").fetchall():
        ep = episode(db, mid, now, env)
        if ep:
            out.append({"alert": "ssd-write-surge", "machine_id": mid, "level": "surge", "gb": round(ep["gb"], 1),
                        "hours": ep["last_h"] - ep["first_h"] + 1, "text": surge_text(ep)})
    return out


def attribution_view(db, mid, now):
    """GET /v1/ssd: the split for today (UTC) and for the last 7 days, GB with one decimal and whole percents."""
    def one(lo):
        sp = split(db, mid, lo, now)
        return {"gb": round(sp["gb"], 1), "attributed_gb": round(sp["attributed_gb"], 1), "darkbloom_pct": sp["darkbloom_pct"],
                "swap_pct": sp["swap_pct"], "other_pct": sp["other_pct"], "system_pct": sp["system_pct"],
                "top_writers": [{"name": n, "gb": round(g, 1)} for n, g in sp["top"]]}
    return {"today": one(int(now) // DAY * DAY), "last_7_days": one(now - 7 * DAY)}


def digest_line(name, day_bytes, week_bytes, sp, wear):
    """One digest line: "SSD <name>: 130 GB yesterday (7-day 127/day), Darkbloom 4%, swap 9%, wear 3%". Whole GB and whole
    percents only; a part with no figure is left out."""
    t = "SSD %s: %d GB yesterday (7-day %d/day)" % (name, round(day_bytes / GB), round(week_bytes / 7 / GB))
    if sp and sp["darkbloom_pct"] is not None:
        t += ", Darkbloom %d%%, swap %d%%" % (sp["darkbloom_pct"], sp["swap_pct"])
    if wear is not None:
        t += ", wear %d%%" % wear
    return t
