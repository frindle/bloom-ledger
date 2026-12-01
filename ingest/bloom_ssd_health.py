"""SSD health against the Darkbloom load: the SSD's own wear figures (from smartctl on the Mac), what the Mac writes per day,
a projection of when the wear reaches 100%, and the warnings that say a Mac may need AppleCare early.

Wear projection: TB written per 1% of wear = (lifetime bytes written now - at the first sample) / (percentage used now - at the
first sample). It is only offered once percentage_used has moved past its first sample ("not enough data" before). Days to
100% = remaining percent x that figure / the 30-day write rate. Warnings: critical_warning other than 0, any media errors,
available spare within 5 points of its threshold, 80% or more used, or a projected 100% inside 3 years."""
import bloom_ssd_store as S

SPARE_MARGIN = 5
WEAR_WARN = 80
HORIZON_DAYS = 3 * 365
COLS = "sampled_at, " + ", ".join(S.HEALTH)


def _row(r):
    return None if r is None else dict(zip(("sampled_at",) + S.HEALTH, r))


def first_and_latest(db, machine_id):
    """(first sample with a wear figure, latest sample with one) as dicts, or (None, None)."""
    db.execute(S.SCHEMA)
    q = "SELECT %s FROM ssd_samples WHERE machine_id = ? AND percentage_used IS NOT NULL ORDER BY sampled_at %s LIMIT 1"
    return (_row(db.execute(q % (COLS, "ASC"), (machine_id,)).fetchone()),
            _row(db.execute(q % (COLS, "DESC"), (machine_id,)).fetchone()))


def projection(first, latest, bytes_per_day):
    """{"state": "not enough data" | "ok" | "no writes", "tb_per_pct", "days_to_100"}."""
    out = {"state": "not enough data", "tb_per_pct": None, "days_to_100": None}
    if not first or not latest:
        return out
    moved = latest["percentage_used"] - first["percentage_used"]
    wrote = None
    if latest.get("bytes_written_life") is not None and first.get("bytes_written_life") is not None:
        wrote = latest["bytes_written_life"] - first["bytes_written_life"]
    if moved <= 0 or wrote is None or wrote <= 0:
        return out
    per_pct = wrote / moved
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
    if sp is not None and th is not None and sp < th + SPARE_MARGIN:
        out.append("SSD spare %d%% close to its %d%% threshold" % (sp, th))
    if (latest.get("percentage_used") or 0) >= WEAR_WARN:
        out.append("SSD %d%% worn" % latest["percentage_used"])
    if proj and proj.get("days_to_100") is not None and proj["days_to_100"] < HORIZON_DAYS:
        out.append("SSD projected 100%% worn in %d days" % proj["days_to_100"])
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
    proj = projection(first, latest, rate)
    health = None
    if latest:
        health = {k: latest[k] for k in S.HEALTH if k not in ("bytes_written_life",)}
        out["lifetime_bytes"] = latest["bytes_written_life"] if latest["bytes_written_life"] is not None else out["lifetime_bytes"]
    out.update(health=health, projection=proj, warnings=warnings(latest, proj))
    return out
