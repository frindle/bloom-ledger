"""SSD health against the Darkbloom load: the SSD's own wear figures (from smartctl on the Mac), what the Mac writes per day,
a projection of when the wear reaches 100%, and the warnings that say a Mac may need AppleCare early.

Wear projection: the drive reports wear in whole percents, so bytes per 1% is only measured from one wear step to another:
TB written per 1% of wear = (lifetime bytes at the first sample of the latest wear value - at the first sample after the first
step) / (the percents between them). It needs two steps after the first sample ("not enough data" before): one step alone
can land just after the first sample and make a healthy drive look nearly worn out. Days to 100% = remaining percent x that
figure / the 30-day write rate. Warnings: critical_warning other than 0, any media errors,
available spare below 100 and within 5 points of its threshold, 80% or more used, or a projected 100% inside 3 years.

Fleet estimate: a Mac whose own wear has not moved borrows the measured TB per 1% of wear from the Macs whose wear has, scaled
by drive capacity (TB per 1% per TB of capacity; the median over those Macs). The projection then carries basis "fleet" and
the page and the warning call it an estimate. With no Mac whose wear has moved (or an unknown drive size) there is no forecast.

Forecast: days to 100% and its date at the 30-day write rate, wear at the end of 3 years and, when BLOOM_SSD_LEASE_END names the
Mac ("machine_id=YYYY-MM-DD,machine_id=YYYY-MM-DD"; unreadable parts are ignored), at the lease end. Also the write rate today,
over 7 days and over 30 days."""
import datetime as dt
import os

import bloom_ssd_store as S

SPARE_MARGIN = 5
WEAR_WARN = 80
HORIZON_DAYS = 3 * 365
COLS = "sampled_at, " + ", ".join(S.HEALTH)


def _row(r):
    return None if r is None else dict(zip(("sampled_at",) + S.HEALTH, r))


def wear_span(db, machine_id):
    """(the first sample after the first wear step, the first sample at the latest wear value) as dicts, measured step to step;
    (None, None) until the wear has stepped twice after the first sample."""
    first, latest = first_and_latest(db, machine_id)
    if not first or not latest:
        return None, None
    q = ("SELECT %s FROM ssd_samples WHERE machine_id = ? AND percentage_used %s ? AND bytes_written_life IS NOT NULL"
         " ORDER BY sampled_at ASC LIMIT 1")
    a = _row(db.execute(q % (COLS, ">"), (machine_id, first["percentage_used"])).fetchone())
    b = _row(db.execute(q % (COLS, ">="), (machine_id, latest["percentage_used"])).fetchone())
    if not a or not b or b["percentage_used"] <= a["percentage_used"]:
        return None, None
    return a, b


def first_and_latest(db, machine_id):
    """(first sample with a wear figure, latest sample with one) as dicts, or (None, None)."""
    S.ensure(db)
    q = "SELECT %s FROM ssd_samples WHERE machine_id = ? AND percentage_used IS NOT NULL ORDER BY sampled_at %s LIMIT 1"
    return (_row(db.execute(q % (COLS, "ASC"), (machine_id,)).fetchone()),
            _row(db.execute(q % (COLS, "DESC"), (machine_id,)).fetchone()))


MIN_CAPACITY = 10 ** 11     # under 100 GB is not a believable drive size for scaling


def _per_pct(first, latest):
    """Bytes written per 1% of wear between two samples, or None while the wear has not moved."""
    if not first or not latest or first.get("percentage_used") is None or latest.get("percentage_used") is None:
        return None
    moved = latest["percentage_used"] - first["percentage_used"]
    if latest.get("bytes_written_life") is None or first.get("bytes_written_life") is None:
        return None
    wrote = latest["bytes_written_life"] - first["bytes_written_life"]
    return wrote / moved if moved > 0 and wrote > 0 else None


def capacity(db, machine_id):
    """The Mac's drive capacity in bytes from its newest sample that reports one, or None."""
    S.ensure(db)
    r = db.execute("SELECT capacity_bytes FROM ssd_samples WHERE machine_id = ? AND capacity_bytes IS NOT NULL"
                   " ORDER BY sampled_at DESC LIMIT 1", (machine_id,)).fetchone()
    return r[0] if r and r[0] >= MIN_CAPACITY else None


def fleet_estimate(db):
    """{"bytes_per_pct_per_tb", "macs"}: the median measured bytes per 1% of wear per TB of drive capacity over every Mac whose
    wear has moved and whose capacity is known, or None when there is none."""
    S.ensure(db)
    vals = []
    for (mid,) in db.execute("SELECT DISTINCT machine_id FROM ssd_samples").fetchall():
        per, cap = _per_pct(*wear_span(db, mid)), capacity(db, mid)
        if per and cap:
            vals.append(per / (cap / 1e12))
    if not vals:
        return None
    vals.sort()
    mid = len(vals) // 2
    return {"bytes_per_pct_per_tb": vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2, "macs": len(vals)}


def projection(span, latest, bytes_per_day, fleet=None, capacity_bytes=None):
    """{"state": "not enough data" | "ok" | "no writes", "tb_per_pct", "days_to_100", "basis": "own" | "fleet" | None, "why"}.
    `span` is wear_span's pair and `latest` the newest sample. A Mac without its own span uses `fleet` (from fleet_estimate)
    scaled by its `capacity_bytes`: basis "fleet"."""
    out = {"state": "not enough data", "tb_per_pct": None, "days_to_100": None, "basis": None, "why": None}
    if not latest:
        return out
    per_pct = _per_pct(*span) if span else None
    if per_pct is not None:
        out["basis"] = "own"
    elif latest.get("percentage_used") is None:
        return out
    elif not fleet:
        out["why"] = "no Mac's wear has moved two whole percents yet"
        return out
    elif not capacity_bytes or capacity_bytes < MIN_CAPACITY:
        out["why"] = "this Mac's drive size is not known yet"
        return out
    else:
        per_pct = fleet["bytes_per_pct_per_tb"] * capacity_bytes / 1e12
        out["basis"] = "fleet"
    out.update(state="ok", tb_per_pct=round(per_pct / 1e12, 1))
    if not bytes_per_day or bytes_per_day <= 0:
        out["state"] = "no writes"
        return out
    out["days_to_100"] = int(max(0, 100 - latest["percentage_used"]) * per_pct / bytes_per_day)
    return out


def warnings(latest, proj):
    """The reasons this Mac's SSD needs a look (an empty list means none)."""
    if not latest:
        return []
    out = []
    if latest.get("critical_warning"):
        out.append("SSD critical warning flag set")
    if latest.get("media_errors"):
        out.append("SSD media errors: %d" % latest["media_errors"])
    sp, th = latest.get("available_spare"), latest.get("available_spare_threshold")
    if sp is not None and th is not None and sp < 100 and sp < th + SPARE_MARGIN:   # a full spare is never a warning, even when the drive's threshold is 99
        out.append("SSD spare %d%% close to its %d%% threshold" % (sp, th))
    if (latest.get("percentage_used") or 0) >= WEAR_WARN:
        out.append("SSD %d%% worn" % latest["percentage_used"])
    if proj and proj.get("days_to_100") is not None and proj["days_to_100"] < HORIZON_DAYS:
        out.append("SSD projected 100%% worn in %d days%s" % (proj["days_to_100"], " (estimate from other Macs' wear)" if proj.get("basis") == "fleet" else ""))
    return out


def lease_ends(env=None):
    """{machine_id: date} from BLOOM_SSD_LEASE_END ("machine_id=YYYY-MM-DD,..."); a part that is not readable is ignored."""
    out = {}
    for part in str(os.environ.get("BLOOM_SSD_LEASE_END", "") if env is None else env).split(","):
        mid, _, day = part.partition("=")
        try:
            out[mid.strip()] = dt.date.fromisoformat(day.strip())
        except ValueError:
            continue
    out.pop("", None)
    return out


def forecast(proj, latest, bytes_per_day, now, lease_end=None, rates=None):
    """What the page shows: {"basis", "days_to_100", "date_100", "wear_3y", "lease_end": {"date", "wear"} | None, "rates"}.
    Dates are UTC. Wear at a future day = percent used now + written until then / bytes per 1%, never above 100."""
    out = {"basis": proj.get("basis"), "days_to_100": proj.get("days_to_100"), "date_100": None, "wear_3y": None,
           "lease_end": None, "rates": rates or {}}
    today = dt.datetime.fromtimestamp(now, dt.timezone.utc).date()
    if proj.get("state") not in ("ok", "no writes") or not latest or proj.get("tb_per_pct") is None:
        return out
    per_pct = proj["tb_per_pct"] * 1e12
    rate = bytes_per_day if bytes_per_day and bytes_per_day > 0 else 0

    def wear_in(days):
        return round(min(100.0, (latest["percentage_used"] or 0) + rate * days / per_pct), 1)
    if proj.get("days_to_100") is not None:
        out["date_100"] = (today + dt.timedelta(days=proj["days_to_100"])).isoformat()
    out["wear_3y"] = wear_in(HORIZON_DAYS)
    if lease_end and lease_end > today:
        out["lease_end"] = {"date": lease_end.isoformat(), "wear": wear_in((lease_end - today).days)}
    return out


def overview(db, machine_id, now):
    """What the home page shows for one Mac: the write summary (30 and 90 day GB per day, lifetime bytes) plus "health" (the
    latest figures), "projection" and "warnings". None when this Mac never sent an SSD sample."""
    series = S.series(db, machine_id, now, 90)
    if not series:
        return None
    out = S.summary(series)
    first, latest = first_and_latest(db, machine_id)
    rate = (out["gb_per_day_30"] or 0) * 1e9
    cap = capacity(db, machine_id)
    span = wear_span(db, machine_id)
    own = _per_pct(*span) is not None
    proj = projection(span, latest, rate, None if own else fleet_estimate(db), cap)
    health = None
    if latest:
        health = {k: latest[k] for k in S.HEALTH if k not in ("bytes_written_life",)}
        out["lifetime_bytes"] = latest["bytes_written_life"] if latest["bytes_written_life"] is not None else out["lifetime_bytes"]
    rates = {"today_gb": out["gb_today"], "gb_per_day_7": out["gb_per_day_7"], "gb_per_day_30": out["gb_per_day_30"]}
    out.update(health=health, projection=proj, warnings=warnings(latest, proj),
               forecast=forecast(proj, latest, rate, now, lease_ends().get(machine_id), rates))
    return out
