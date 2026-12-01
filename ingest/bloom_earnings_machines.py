"""Daily earnings per Mac: GET /v1/earnings/machines.

Darkbloom's earnings archive is account-wide (every Mac uploads the same entries), so which Mac earned an entry is worked out in
bloom_accounting_owner and stored as earnings.owner_machine. Each entry is credited to its Mac by the most direct signal, and the
answer says how sure that is:

- exact:      a base reward, keyed by the Darkbloom machine id that the Mac's own power log carries.
- matched:    a paid job whose provider connection was matched to the Mac that had tokens in the same minutes (an estimate).
- uploader:   no owner could be determined (sandbox entries, or no clear winner), so the Mac that uploaded it is credited (an estimate).

Days are UTC (the day Darkbloom accounts by), zero-filled for the last 90 days; the 7, 30 and 90 day totals end today. A Mac with
no earnings or power rows before a day reads zero there and carries first_day, so a Mac added mid-period is not misread as idle.
Money is integer micro-USD. Shaping is pure (shape) so it is tested without a database."""
import datetime as dt
import json
import urllib.parse

import bloom_accounting_config as CF
import bloom_accounting_index as IX

WINDOW = 90
PERIODS = (7, 30, 90)
BASES = ("exact", "matched", "uploader")


def basis_of(kind, owner):
    if owner is None:
        return "uploader"
    return "exact" if kind == "base" else "matched"


def shape(rows, today, names=None, seen=None):
    """rows: (epoch_ts, micro_usd, kind, owner_machine, source_machine). today: YYYY-MM-DD (UTC). names: {id: display name}.
    seen: {id: first epoch_ts the Mac appears in the power log} so a Mac with no earnings yet is still listed."""
    names = names or {}
    end = dt.date.fromisoformat(today)
    start = end - dt.timedelta(days=WINDOW - 1)
    per, first = {}, {}
    for ts, micro, kind, owner, source in rows:
        mid = owner or source
        if not mid:
            continue
        day = dt.datetime.fromtimestamp(ts, dt.timezone.utc).date()
        first[mid] = min(first.get(mid, day), day)
        if day < start or day > end:
            continue
        cell = per.setdefault((day, mid), dict.fromkeys(BASES, 0))
        cell[basis_of(kind, owner)] += micro
    for mid, ts in (seen or {}).items():
        day = dt.datetime.fromtimestamp(ts, dt.timezone.utc).date()
        first[mid] = min(first.get(mid, day), day)
    ids = sorted(first)
    days = []
    for i in range(WINDOW):
        d = start + dt.timedelta(days=i)
        by = {}
        for mid in ids:
            c = per.get((d, mid), dict.fromkeys(BASES, 0))
            by[mid] = {"earned_micro": sum(c.values()), "estimated_micro": c["matched"] + c["uploader"]}
        days.append({"date": d.isoformat(), "machines": by, "total_micro": sum(v["earned_micro"] for v in by.values())})
    totals = {}
    for n in PERIODS:
        tail = days[-n:]
        t = {}
        for mid in ids:
            e = sum(x["machines"][mid]["earned_micro"] for x in tail)
            est = sum(x["machines"][mid]["estimated_micro"] for x in tail)
            t[mid] = {"earned_micro": e, "estimated_micro": est, "exact_micro": e - est}
        totals[str(n)] = t
    machines = [{"id": m, "name": names.get(m) or m, "first_day": first[m].isoformat()} for m in ids]
    return {"basis": "estimate" if any(v["estimated_micro"] for t in totals.values() for v in t.values()) else "exact",
            "machines": machines, "days": days, "totals": totals, "today": today}


def build(db, today=None):
    import bloom_machine_profiles as MP
    today = today or CF.utc_today()
    rows = db.execute("SELECT ts, micro_usd, kind, owner_machine, source_machine FROM earnings").fetchall()
    seen = {m: ts for m, ts in db.execute("SELECT machine_id, MIN(ts) FROM power_minutes GROUP BY machine_id")}
    names = {m: p.get("display_name") for m, p in MP.list_profiles(db).items()}
    return shape(rows, today, names, seen)


def machines_response(db, path, today=None):
    """(status, content_type, body) for GET /v1/earnings/machines (no query allowed)."""
    parts = urllib.parse.urlsplit(path)
    if parts.path != "/v1/earnings/machines":
        return (404, "application/json", b'{"error": "not found"}')
    if parts.query:
        return (400, "application/json", b'{"error": "bad request"}')
    return (200, "application/json", json.dumps(build(db, today), sort_keys=True).encode())
