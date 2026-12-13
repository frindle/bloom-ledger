"""Accounting report rows: per UTC day earnings and tokens from the indexed earnings table.

Days are UTC dates (Darkbloom's accounting day; callers pass tz="UTC"); money is integer micro-USD. Bookkeeping estimates, not tax advice."""
import datetime as dt
import hashlib
import json
import sqlite3
import threading
import time
from zoneinfo import ZoneInfo

import bloom_accounting_rates as RT
import bloom_accounting_index as IX
import bloom_accounting_writeoff as WO
from bloom_accounting_index import NET_COLUMNS, USAGE_COLUMNS


def rate_zone(settings):
    """The zone electricity prices are read in: the settings' local_timezone (the meter's wall clock), else UTC."""
    return (settings or {}).get("local_timezone") or "UTC"


def ts_bounds(day_tz, start, end):
    """(first_ts, end_ts) UTC epoch seconds covering dates start..end inclusive in `day_tz` (end_ts is exclusive).

    Callers pass CF.ACCOUNTING_TZ (UTC), the accounting day. It is never the electricity-rate zone."""
    zone = ZoneInfo(day_tz)
    s = dt.datetime.combine(dt.date.fromisoformat(start), dt.time(), zone)
    e = dt.datetime.combine(dt.date.fromisoformat(end) + dt.timedelta(days=1), dt.time(), zone)
    return int(s.timestamp()), int(e.timestamp())


def minute_stream(ok, tok, other, sbx):
    """Which stream a power minute belongs to: "sandbox", "gpu", "other" (the owner's own work), "idle", or "gap" (no reading)."""
    if not ok:
        return "gap"
    if other:
        return "other"
    if (sbx or 0) > 0:
        return "sandbox"
    if (tok or 0) > 0:
        return "gpu"
    return "idle"


def business_share(stream, state, frac):
    """Business-use share (0..1) of one power minute: only paid work counts. A Darkbloom GPU or Sandbox minute counts
    whole; idle (online or not), your own work (even with inference running alongside) and unmeasured minutes count
    nothing. So the business share is paid minutes / measured minutes, a figure each minute of which is backed by
    served tokens or a running Sandbox job. Pay earned while idle (base rewards) is still income. state and frac are
    accepted for older callers and ignored."""
    return 1.0 if stream in ("gpu", "sandbox") else 0.0


def stream_of_kind(kind):
    """Earnings kind -> stream. Base rewards come from serving Darkbloom GPU inference, so they count as GPU."""
    return "sandbox" if kind == "sandbox" else "gpu"


def add_net_bytes(row, net, scope=None):
    """Add one minute's byte counts (values in NET_COLUMNS order; None = not measured) to the day row.

    Data moved is internet traffic only. Only minutes the sampler recorded as internet-only (scope
    'internet', since 2026-11-19) add bytes. An older minute counted all traffic, LAN included (Time Machine, file
    shares), and can't be split, so its bytes are left out and it counts in net_legacy_minutes instead.
    Bytes count whether or not the power reading was good. net_minutes counts internet minutes with a measured
    total_bytes_in."""
    measured = net[NET_COLUMNS.index("total_bytes_in")] is not None
    if scope != "internet":
        if measured:
            row["net_legacy_minutes"] += 1
        return
    for c, n in zip(NET_COLUMNS, net):
        row[c] += n or 0
    if measured:
        row["net_minutes"] += 1


def _blank_row(d, settings):
    return {"date": d, "earned_micro": 0, "gpu_micro": 0, "sandbox_micro": 0,
            "gpu_cost_micro": 0, "sandbox_cost_micro": 0, "gpu_minutes": 0, "sandbox_minutes": 0, "other_minutes": 0,
            "tokens": 0, "wh": 0.0, "minutes": 0, "paid_minutes": 0, "business_minutes": 0.0, "business_cost_micro": 0, "cost_micro": 0 if settings else None,
            **{c: 0 for c in NET_COLUMNS}, "net_minutes": 0, "net_legacy_minutes": 0, "usage_minutes": 0, "dbk_mj": 0, "sbx_mj": 0, "own_mj": 0}


def minute_costs(settings):
    """The price of one metered minute for day_rows: total micro-USD from (ts, wh), or None when it has no price. It
    remembers each minute it priced, so a caller that runs day_rows over the same minutes more than once with the same
    settings (all machines, then each machine) prices every minute once. None without settings (no power cost at all)."""
    if not settings:
        return None
    price = RT.cost_function(settings, rate_zone(settings))
    if price is None:
        return lambda ts, wh: None
    seen = {}

    def cost(ts, wh):
        k = (ts, wh)
        if k not in seen:
            seen[k] = price(ts, wh)
        return seen[k]
    return cost


GRACE_S = 86400   # a day is frozen only once it ended this long ago, so the indexer's late fills (bridge columns) have landed


class FrozenDays:
    """Closed days' report rows kept in memory, so a month is rebuilt from them plus the days still open.

    Key (database file, settings digest, machine or None for all, day number) -> (fingerprint of that day's input rows, row or None).
    A day is reused only while its fingerprint (row counts, newest rowid, sums) is unchanged, so a row landing in a closed day, an
    owner re-attribution or any setting or price change makes it be computed again; the figure always equals a fresh build."""
    LIMIT = 50000

    def __init__(self):
        self._d = {}
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            return self._d.get(key)

    def put_many(self, items):
        with self._lock:
            if len(self._d) + len(items) > self.LIMIT:
                self._d.clear()
            self._d.update(items)

    def clear(self):
        with self._lock:
            self._d.clear()


FROZEN = FrozenDays()


def _settings_digest(settings, zone):
    return hashlib.sha256(json.dumps([settings, zone], sort_keys=True, default=str).encode()).hexdigest()


def _db_path(db):
    try:
        return db.execute("PRAGMA database_list").fetchone()[2] or ""
    except sqlite3.Error:
        return ""


_FP_EARN_SQL = ("SELECT " + IX.EARN_MACHINE_SQL + ", ts / 86400, COUNT(*), COALESCE(SUM(micro_usd), 0), COALESCE(SUM(owner_machine IS NOT NULL), 0),"
               " MAX(rowid) FROM earnings WHERE ts >= ? AND ts < ? GROUP BY 1, 2")
_EARN_ROWS_SQL = "SELECT ts, micro_usd, completion_tokens, kind, " + IX.EARN_MACHINE_SQL + " FROM earnings WHERE ts >= ? AND ts < ?"
_POWER_ROWS_SQL = ("SELECT machine_id, ts, wh, power_ok, tokens_delta, other_work, sandbox_jobs, dbk_state, active_frac, "
                   + ", ".join(("net_scope",) + NET_COLUMNS + USAGE_COLUMNS) + " FROM power_minutes WHERE ts >= ? AND ts < ? ORDER BY rowid")   # stored order: float sums add in the order an unindexed scan gives


def _fingerprints(db, lo, hi, mset):
    """{key: {day number: fingerprint}} for the days in [lo, hi), key None = all machines. One grouped scan per table."""
    earn, power = {}, {}
    # constant SQL built at import, parameters bound with ?
    for mk, day, n, micro, owned, top in db.execute(  # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
            _FP_EARN_SQL, (lo, hi)):
        v = (n, micro, owned, top)
        if mk in mset:
            earn.setdefault(mk, {})[day] = v
        a = earn.setdefault(None, {}).get(day)
        earn[None][day] = v if a is None else (a[0] + n, a[1] + micro, a[2] + owned, max(a[3], top))
    for mid, day, n, top, bottom in db.execute(
            "SELECT machine_id, ts / 86400, COUNT(*), MAX(rowid), MIN(rowid) FROM power_minutes WHERE ts >= ? AND ts < ? GROUP BY 1, 2", (lo, hi)):
        v = (n, top, bottom)
        if mid in mset:
            power.setdefault(mid, {})[day] = v
        a = power.setdefault(None, {}).get(day)
        power[None][day] = v if a is None else (a[0] + n, max(a[1], top), min(a[2], bottom))
    out = {}
    for k in [None, *mset]:
        out[k] = {d: (earn.get(k, {}).get(d), power.get(k, {}).get(d)) for d in range(lo // 86400, hi // 86400)}
    return out


def _compute(db, zone, rlo, rhi, want, keys, settings, cost):
    """One pass over the earnings and power minutes of [rlo, rhi) building the rows of the days in `want` for every key at once
    (None = all machines, else a machine id). Every row accumulates in the order a lone pass over the same rows would use."""
    rules = WO.rules(settings)
    mset = {k for k in keys if k}
    out = {k: {} for k in keys}

    def row_for(k, d):
        rows = out[k]
        row = rows.get(d)
        if row is None:
            row = rows[d] = _blank_row(d, settings)
        return row

    def day_of(ts):
        return dt.datetime.fromtimestamp(ts, zone).date().isoformat()
    # constant SQL built at import, parameters bound with ?
    for ts, micro, tokens, kind, mk in db.execute(  # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
            _EARN_ROWS_SQL, (rlo, rhi)):
        d = day_of(ts)
        if d not in want:
            continue
        for k in ((None, mk) if mk in mset else (None,)):
            row = row_for(k, d)
            row["earned_micro"] += micro
            row[stream_of_kind(kind) + "_micro"] += micro
            row["tokens"] += tokens or 0
    nnet = len(NET_COLUMNS)
    # constant SQL built at import, parameters bound with ?
    for mid, ts, wh, ok, tok, other, sbx, state, frac, scope, *rest in db.execute(_POWER_ROWS_SQL, (rlo, rhi)):  # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        d = day_of(ts)
        if d not in want:
            continue
        rows = [row_for(None, d)] + ([row_for(mid, d)] if mid in mset else [])
        for row in rows:
            add_net_bytes(row, rest[:nnet], scope)
        if not ok:
            continue
        usage = dict(zip(USAGE_COLUMNS, rest[nnet:]))
        st = minute_stream(ok, tok, other, sbx)
        e = WO.usage_energy(usage)
        biz = WO.minute_business(rules, st, state, (tok or 0) > 0 or (sbx or 0) > 0, usage)
        priced = None
        for row in rows:
            row["wh"] += wh or 0.0
            row["minutes"] += 1
            c = None
            if cost is not None and row["cost_micro"] is not None:
                if priced is None:
                    priced = (cost(ts, wh or 0.0),)
                c = priced[0]
                row["cost_micro"] = None if c is None else row["cost_micro"] + c
            if e is not None:
                row["usage_minutes"] += 1
                for kk, col in (("darkbloom", "dbk_mj"), ("sandbox", "sbx_mj"), ("own", "own_mj")):
                    row[col] += int(round(e[kk]))
            row["business_minutes"] += biz
            if biz and c is not None:
                row["business_cost_micro"] += int(round(c * biz))
            if st == "other":
                row["other_minutes"] += 1
            elif st in ("gpu", "sandbox"):
                row["paid_minutes"] += 1
                row[st + "_minutes"] += 1
                if c is not None:
                    row[st + "_cost_micro"] += c
    return out


def day_rows_multi(db, day_tz, start, end, machines=(), settings=None, cost=None, store=None, frozen_before=None):
    """{key: rows} where key None is every machine and each id in `machines` is that machine alone: what day_rows returns for each,
    from one pass over the minutes. Days that ended before `frozen_before` (epoch seconds, default a day ago) are kept in `store`
    (default FROZEN for a database file, none for an in-memory one) and reused while their input rows and the settings are unchanged."""
    lo, hi = ts_bounds(day_tz, start, end)
    cost = cost or minute_costs(settings)
    mset = sorted({m for m in machines if m})
    keys = [None, *mset]
    zone = ZoneInfo(day_tz)
    days = [(dt.date.fromisoformat(start) + dt.timedelta(days=i)).isoformat()
            for i in range((dt.date.fromisoformat(end) - dt.date.fromisoformat(start)).days + 1)]
    path = _db_path(db)
    if store is None and path:
        store = FROZEN
    cached = {}   # (key, day) -> row or None, for the closed days whose fingerprint still matches
    fps = {}
    if store is not None and day_tz == "UTC":
        cut = ((time.time() - GRACE_S) if frozen_before is None else frozen_before) // 86400 * 86400
        clo, chi = lo, min(hi, int(cut))
        if chi > clo:
            digest = _settings_digest(settings, rate_zone(settings))
            fps = _fingerprints(db, clo, chi, set(mset))
            for i, d in enumerate(days):
                dn = clo // 86400 + i
                if dn >= chi // 86400:
                    break
                hit = {}
                for k in keys:
                    got = store.get((path, digest, k, dn))
                    if got is None or got[0] != fps[k][dn]:
                        break
                    hit[k] = got[1]
                else:
                    for k in keys:
                        cached[(k, d)] = hit[k]
    todo = [d for d in days if (None, d) not in cached]
    fresh = {k: {} for k in keys}
    if todo:
        runs, cur = [], []
        for d in todo:
            if cur and (dt.date.fromisoformat(d) - dt.date.fromisoformat(cur[-1])).days != 1:
                runs.append(cur)
                cur = []
            cur.append(d)
        runs.append(cur)
        for run in runs:
            rlo, rhi = ts_bounds(day_tz, run[0], run[-1])
            got = _compute(db, zone, rlo, rhi, set(run), keys, settings, cost)
            for k in keys:
                fresh[k].update(got[k])
        if fps:
            digest = _settings_digest(settings, rate_zone(settings))
            put = {}
            for d in todo:
                dn = ts_bounds(day_tz, d, d)[0] // 86400
                if dn in fps[None]:
                    for k in keys:
                        put[(path, digest, k, dn)] = (fps[k][dn], fresh[k].get(d))
            store.put_many(put)
    out = {}
    for k in keys:
        rows = []
        for d in days:
            row = cached[(k, d)] if (None, d) in cached else fresh[k].get(d)
            if row is not None:
                rows.append(dict(row))
        out[k] = rows[::-1]
    return out


def day_rows(db, day_tz, start, end, machine=None, settings=None, cost=None, store=None, frozen_before=None):
    """Per day totals, split into the Darkbloom GPU and Sandbox streams, newest first.

    Days are cut in `day_tz` (normally UTC); each minute's price is read in rate_zone(settings), the local clock.

    `machine` (optional) limits to earnings that machine earned (IX.EARN_MACHINE_SQL: its owner, else its uploader). A stream's power cost is the cost of the
    minutes that stream was working; idle and other-work minutes stay in the day's total cost only.
    `cost` (optional) is minute_costs(settings), shared by calls over the same minutes with the same settings.
    Closed days come from the frozen-day store (see day_rows_multi); the figures are those of a fresh pass."""
    return day_rows_multi(db, day_tz, start, end, [machine] if machine else [], settings, cost, store, frozen_before)[machine or None]


def day_detail(db, day_tz, date, machine=None, settings=None):
    """One day's individual logs: every earnings entry, every power minute, and hourly roll-ups.

    Times and hour buckets are in `day_tz` (UTC), so the page needs no time-zone code; each minute's cost still uses the
    local-clock price (rate_zone(settings))."""
    lo, hi = ts_bounds(day_tz, date, date)
    zone = ZoneInfo(day_tz)
    rate_tz = rate_zone(settings)
    sql = "SELECT ts, micro_usd, completion_tokens, kind, model, job_id FROM earnings WHERE ts >= ? AND ts < ?"
    args = [lo, hi]
    if machine:
        sql += " AND " + IX.EARN_MACHINE_SQL + " = ?"
        args.append(machine)
    hours = [{"hour": h, "wh": 0.0, "cost_micro": 0 if settings else None, "earned_micro": 0, "gpu_micro": 0,
              "sandbox_micro": 0, "gpu": 0, "sandbox": 0, "other": 0, "idle": 0, "gap": 0} for h in range(24)]
    earnings = []
    for ts, micro, tokens, kind, model, job_id in db.execute(sql + " ORDER BY ts", args):
        local = dt.datetime.fromtimestamp(ts, zone)
        st = stream_of_kind(kind)
        earnings.append({"ts": ts, "time": local.strftime("%H:%M:%S"), "stream": st, "kind": kind or "job",
                         "model": model or "", "job_id": job_id or "", "micro_usd": micro, "tokens": tokens or 0})
        h = hours[local.hour]
        h["earned_micro"] += micro
        h[st + "_micro"] += micro
    psql = ("SELECT ts, wh, power_ok, tokens_delta, other_work, sandbox_jobs, dbk_state FROM power_minutes"
            " WHERE ts >= ? AND ts < ?")
    pargs = [lo, hi]
    if machine:
        psql += " AND machine_id = ?"
        pargs.append(machine)
    minutes = []
    for ts, wh, ok, tok, other, sbx, state in db.execute(psql + " ORDER BY ts", pargs):
        local = dt.datetime.fromtimestamp(ts, zone)
        st = minute_stream(ok, tok, other, sbx)
        c = RT.interval_cost(settings, ts, wh or 0.0, rate_tz) if settings and ok else None
        cost = None if c is None else c["total_micro"]
        minutes.append({"ts": ts, "time": local.strftime("%H:%M"), "slot": local.hour * 60 + local.minute,
                        "stream": st, "wh": round(wh or 0.0, 3) if ok else 0.0, "cost_micro": cost,
                        "tokens": tok or 0, "sandbox_jobs": sbx or 0, "state": state or ""})
        h = hours[local.hour]
        h[st] += 1
        if ok:
            h["wh"] += wh or 0.0
            if h["cost_micro"] is not None:
                h["cost_micro"] = None if cost is None else h["cost_micro"] + cost
    for h in hours:
        h["wh"] = round(h["wh"], 3)
    return {"date": date, "tz": day_tz, "earnings": earnings, "minutes": minutes,
            "hours": [h for h in hours if h["earned_micro"] or any(h[k] for k in ("gpu", "sandbox", "other", "idle", "gap"))]}


def totals(rows):
    """Aggregate day_rows into period figures."""
    earned_micro = 0
    split = {k: 0 for k in ("gpu_micro", "sandbox_micro", "gpu_cost_micro", "sandbox_cost_micro", "gpu_minutes",
                            "sandbox_minutes", "other_minutes", *NET_COLUMNS, "net_minutes", "net_legacy_minutes",
                            "usage_minutes", "dbk_mj", "sbx_mj", "own_mj")}
    business_cost = 0
    tokens = 0
    wh = 0.0
    minutes = 0
    paid_minutes = 0
    business_minutes = 0.0
    cost_micro = 0
    cost_none = False
    for r in rows:
        earned_micro += r["earned_micro"]
        for k in split:
            split[k] += r.get(k, 0)
        tokens += r["tokens"]
        wh += r["wh"]
        minutes += r["minutes"]
        paid_minutes += r["paid_minutes"]
        business_minutes += r.get("business_minutes", r["paid_minutes"])
        business_cost += r.get("business_cost_micro", r.get("gpu_cost_micro", 0) + r.get("sandbox_cost_micro", 0))
        c = r["cost_micro"]
        if c is None:
            cost_none = True
        else:
            cost_micro += c
    if cost_none:
        cost_micro = None
    kwh = round(wh / 1000, 3)
    total_hours = round(minutes / 60, 2)
    paid_hours = round(paid_minutes / 60, 2)
    business_bp = None if minutes == 0 else min(10000, int(business_minutes * 10000 / minutes + 1e-9))
    return {
        "earned_micro": earned_micro,
        **split,
        "tokens": tokens,
        "wh": wh,
        "minutes": minutes,
        "paid_minutes": paid_minutes,
        "business_minutes": round(business_minutes, 3),
        "business_cost_micro": business_cost,
        "cost_micro": cost_micro,
        "kwh": kwh,
        "total_hours": total_hours,
        "paid_hours": paid_hours,
        "business_bp": business_bp,
    }
