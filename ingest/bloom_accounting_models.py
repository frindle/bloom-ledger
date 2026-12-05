"""Earnings minus electricity per model: what each model a Mac serves earned, and the metered power it cost.

Each metered minute's Wh and price (the same price the accounting summary uses) is split across that Mac's Darkbloom
GPU job payments whose time falls in that minute, weighted by completion tokens (at least 1 per job). Minutes on the
Sandbox stream go to a "sandbox" bucket, minutes that served tokens but had no payment in that minute to a "serving,
unattributed" bucket (payments land a little after the work; they are not charged to the next payment), other minutes
with no job payment to an "idle" bucket (or "other" when the owner's own work ran), and base rewards to a "base" bucket with no power. The buckets and models of a period add up to the
summary's earnings and metered power cost for the same period and Mac. Bookkeeping estimates, not tax advice."""
import math
import sqlite3

import bloom_accounting_config as CF
import bloom_accounting_periods as PR
import bloom_accounting_report as RP

# The Mac an earning counts for; the same expression as bloom_accounting_index.EARN_MACHINE_SQL (a test keeps them equal),
# written out here because semgrep blocks SQL built by concatenation.
RATE_KEYS = ("rate_schedule", "rate_adder_usd_per_kwh", "universal_charge_usd_per_kwh", "county_fee_pct")
UNATTRIBUTED = "serving, unattributed"   # tokens were served in the minute but no payment landed in it
BUCKETS = ("sandbox", "idle", "other", "unattributed", "base")
OUT_OF_SCHEDULE = "UNKNOWN: some metered minutes fall outside the entered rate schedule"


def split_micro(total, weights):
    """Split integer `total` over `weights` (ints > 0) so the parts add up to it exactly: floors, then the leftover
    micro-USD go to the largest remainders (ties to the earlier weight)."""
    w = sum(weights)
    parts = [total * x // w for x in weights]
    left = total - sum(parts)
    order = sorted(range(len(weights)), key=lambda i: (-(total * weights[i] % w), i))
    for i in order[:left]:
        parts[i] += 1
    return parts


def _acc(accs, machine, label, bucket):
    a = accs.get((machine, label))
    if a is None:
        # power_micro is the sum of the priced minutes; _unp counts the unpriced ones (any makes the power unknown);
        # _ne / _nm count the days of this Mac's estimate / measurement behind the row (for its basis).
        a = accs[(machine, label)] = {"machine_id": machine, "model": label, "bucket": bucket, "jobs": 0, "tokens": 0,
                                      "earned_micro": 0, "wh": 0.0, "power_micro": 0, "minutes": 0.0, "basis": "estimated",
                                      "_unp": 0, "_ne": 0, "_nm": 0}
    return a


def _request_minutes(start, end):
    """The minutes (ts // 60) a request touches: start's minute up to the minute of its last second."""
    first = int(start) // 60
    return first, max(first, math.ceil(end / 60.0) - 1)


def _outside_ok(db, machine, mn, cache):
    """Whether minute `mn` of `machine`, outside the period being read, would count as metered for request energy
    (a good reading; not a Sandbox minute; an own-work minute only when a payment landed in it)."""
    key = (machine, mn)
    if key not in cache:
        row = db.execute("SELECT tokens_delta, other_work, sandbox_jobs FROM power_minutes WHERE machine_id = ?"
                         " AND ts >= ? AND ts < ? AND power_ok", (machine, mn * 60, mn * 60 + 60)).fetchone()
        ok = row is not None
        if ok:
            stream = RP.minute_stream(1, row[0], row[1], row[2])
            if stream == "sandbox":
                ok = False
            elif stream == "other":
                ok = db.execute("SELECT 1 FROM earnings WHERE ts >= ? AND ts < ? AND COALESCE(kind, 'job') NOT IN ('sandbox', 'base')"
                                " AND COALESCE(earnings.owner_machine, earnings.source_machine) = ?",
                                (mn * 60, mn * 60 + 60, machine)).fetchone() is not None
        cache[key] = ok
    return cache[key]


def _measured(db, lo, hi, machine, cost, qual, minute_wh):
    """{machine: {day: {"models": {model: [wh, power_micro, unpriced_minutes, seconds]}, "minutes": {minute}}}}
    (day = ts // 86400) from the request_energy table (measured whole-system energy per request, owned by the energy
    branch) for requests that started in [lo, hi); {} when the table is missing or has no row there. Contended requests are
    left out. Energy is added up per (Mac, minute of the start), capped at that minute's metered Wh, priced once at that
    minute's rate with the same price the summary uses and split over the models by energy; a minute that is unpriced (or
    any minute when `cost` is None) is counted in unpriced_minutes and adds nothing to power_micro. A request counts only
    when every minute it touches is in `qual` (a set of (Mac, minute): a good reading, not Sandbox, an own-work minute only
    with a payment in it); otherwise it has no metered energy to be taken from and stays out (its model keeps its estimate)."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'request_energy'").fetchone() is None:
        return {}
    args = [lo, hi, machine, machine]   # the Mac filter is a parameter, so the SQL stays literal
    per_min = {}   # (Mac, minute) -> {model: [joules, seconds]}

    def add(m, model, mn, joules, secs):
        cur = per_min.get((m, mn))
        if cur is None:
            per_min[m, mn] = {model: [joules or 0.0, secs or 0.0]}
        else:
            e = cur.get(model)
            if e is None:
                cur[model] = [joules or 0.0, secs or 0.0]
            else:
                e[0] += joules or 0.0
                e[1] += secs or 0.0

    # requests that end in the minute they start: grouped in SQL
    sql = ("SELECT machine_id, COALESCE(NULLIF(model, ''), 'unknown'), CAST(start_ts AS INTEGER) / 60, SUM(energy_j),"
           " SUM(MAX(end_ts - start_ts, 0)) FROM request_energy WHERE start_ts >= ? AND start_ts < ? AND energy_j IS NOT NULL"
           " AND COALESCE(',' || flags || ',', '') NOT LIKE '%,contended,%' AND (? IS NULL OR machine_id = ?)"
           " AND CAST(end_ts AS INTEGER) / 60 <= CAST(start_ts AS INTEGER) / 60 GROUP BY 1, 2, 3")
    for m, model, mn, joules, secs in db.execute(sql, args):
        if (m, mn) in qual:
            add(m, model, mn, joules, secs)
    # requests that run into later minutes: one by one, counted only when all their minutes are metered
    sql = ("SELECT machine_id, COALESCE(NULLIF(model, ''), 'unknown'), CAST(start_ts AS INTEGER) / 60,"
           " (CAST(end_ts AS INTEGER) - (end_ts = CAST(end_ts AS INTEGER))) / 60, MAX(end_ts - start_ts, 0), energy_j"
           " FROM request_energy WHERE start_ts >= ? AND start_ts < ? AND energy_j IS NOT NULL"
           " AND COALESCE(',' || flags || ',', '') NOT LIKE '%,contended,%' AND (? IS NULL OR machine_id = ?)"
           " AND CAST(end_ts AS INTEGER) / 60 > CAST(start_ts AS INTEGER) / 60")
    for m, model, first, last, secs, joules in db.execute(sql, args):
        if (m, first) not in qual:
            continue
        if last > first and (last - first > 1440 or not all((m, k) in qual for k in range(first + 1, last + 1))):
            continue
        add(m, model, first, joules, secs)
    out = {}
    cells = {}
    for (m, mn), models in per_min.items():
        day = mn * 60 // 86400
        cell = cells.get((m, day))
        if cell is None:
            cell = cells[m, day] = out.setdefault(m, {}).setdefault(day, {"models": {}, "minutes": set()})
        cell["minutes"].add(mn)
        cm = cell["models"]
        cap = minute_wh.get((m, mn), 0.0)
        if len(models) == 1:
            for model, (joules, secs) in models.items():
                f = min(1.0, cap * 3600.0 / joules) if joules > 0 else 1.0   # a minute cannot give away more than it metered
                pc = cost(mn * 60, joules * f / 3600.0) if cost is not None else None
                cur = cm.get(model)
                if cur is None:
                    cur = cm[model] = [0.0, 0, 0, 0.0]
                cur[0] += joules * f / 3600.0
                if pc is None:
                    cur[2] += 1
                else:
                    cur[1] += pc
                cur[3] += secs
            continue
        wh_all = sum(v[0] for v in models.values()) / 3600.0
        f = min(1.0, cap / wh_all) if wh_all > 0 else 1.0
        c = cost(mn * 60, wh_all * f) if cost is not None else None
        names = sorted(models)
        costs = [None] * len(names) if c is None else split_micro(c, [max(1, int(round(models[k][0] * f))) for k in names])
        for model, pc in zip(names, costs):
            cur = cm.get(model)
            if cur is None:
                cur = cm[model] = [0.0, 0, 0, 0.0]
            cur[0] += models[model][0] * f / 3600.0
            if pc is None:
                cur[2] += 1
            else:
                cur[1] += pc
            cur[3] += models[model][1]
    return out


def _paid_by_measured(db, lo, hi, machine, qual):
    """{(Mac, minute, model): weight} of job payments in [lo, hi) whose request was measured (it counts as in _measured)
    on a different UTC day than the one the payment landed on. Such a payment's minute is not charged to it: the request
    already took its energy on its own day. Requests are matched to payments by job id; only requests that started in the last six hours of a UTC day (and
    up to two days before the period) are looked for, so a payment more than six hours late over midnight is not caught."""
    try:
        sql = ("SELECT r.machine_id, r.start_ts, r.end_ts, e.ts, COALESCE(e.model, ''), MAX(COALESCE(e.completion_tokens, 0), 1)"
               " FROM request_energy AS r CROSS JOIN earnings AS e ON e.job_id = r.job_id"
               " WHERE r.start_ts >= ? AND r.start_ts < ? AND r.job_id IS NOT NULL AND r.energy_j IS NOT NULL"
               " AND COALESCE(',' || r.flags || ',', '') NOT LIKE '%,contended,%' AND e.ts >= ? AND e.ts < ?"
               " AND COALESCE(e.kind, 'job') NOT IN ('sandbox', 'base')"
               " AND r.machine_id = COALESCE(e.owner_machine, e.source_machine)"
               " AND CAST(r.start_ts AS INTEGER) / 86400 != e.ts / 86400"
               " AND CAST(r.start_ts AS INTEGER) % 86400 >= 64800 AND (? IS NULL OR r.machine_id = ?)")   # only the last 6 hours of a day can be paid on the next
        rows = db.execute(sql, [lo - 2 * 86400, hi, lo, hi, machine, machine]).fetchall()
    except sqlite3.OperationalError:   # no request_energy table (or no job id in it)
        return {}
    out, cache = {}, {}
    for m, st, en, pts, model, weight in rows:
        first, last = _request_minutes(st, en)
        if last - first > 1440:
            continue
        if all(((m, k) in qual) if k * 60 >= lo else _outside_ok(db, m, k, cache) for k in range(first, last + 1)):
            key = (m, int(pts) // 60, model or "unknown")
            out[key] = out.get(key, 0) + weight
    return out


def _apply_measured(accs, day_est, measured, est_min):
    """For every (Mac, day) that has measured request energy, replace the estimated power of the models that were measured
    that day by the measured one; the days without measurement keep their estimate. A model with no measured request that
    day (its requests were left out) keeps its estimate, except in the minutes whose energy the measurement took.
    What the estimate gave away and the measurement does not use is moved to the Mac's idle row, so the rows still add up
    to its metered power."""
    for m, days in measured.items():
        for day, cell in days.items():
            per_model = cell["models"]
            gone_wh, gone_power, gone_unp = 0.0, 0, 0
            for a, wh, power, unp, mins in day_est.pop((m, day), {}).values():
                if a["bucket"] is None and a["model"] not in per_model:
                    wh, power, unp, mins = 0.0, 0, 0, 0.0
                    for mn in cell["minutes"]:
                        for ent in est_min.get((m, mn), ()):
                            if ent[0] is a:
                                wh += ent[1]
                                power += ent[2] or 0
                                unp += ent[2] is None
                                mins += ent[3]
                    a["wh"] -= wh
                    a["power_micro"] -= power
                    a["_unp"] -= unp
                    a["minutes"] -= mins
                else:
                    a["wh"] -= wh
                    a["power_micro"] -= power
                    a["_unp"] -= unp
                    a["minutes"] -= mins
                    a["_ne"] -= 1
                gone_wh += wh
                gone_power += power
                gone_unp += unp
            new_wh, new_power, new_unp = 0.0, 0, 0
            for model, (wh, power, unp, secs) in per_model.items():
                a = _acc(accs, m, model, None)
                a["wh"] += wh
                a["power_micro"] += power
                a["_unp"] += unp
                a["minutes"] += secs / 60.0
                a["_nm"] += 1
                new_wh += wh
                new_power += power
                new_unp += unp
            idle = _acc(accs, m, "idle", "idle")
            idle["wh"] += gone_wh - new_wh
            idle["power_micro"] += gone_power - new_power
            idle["_unp"] += gone_unp + new_unp


def _rate_reason(settings):
    for k in RATE_KEYS:
        if (settings or {}).get(k) is None:
            return CF.FLAGGED[k]
    return OUT_OF_SCHEDULE


def model_net(db, start, end, machine=None, settings=None, cost=None, tz=None):
    """Per (Mac, model) earnings, attributed power and net for the UTC dates start..end (inclusive).

    Returns {"start", "end", "machine", "rows", "totals", "power_known", "power_reason"}. A row has machine_id, model,
    bucket (None for a model, else "sandbox"/"idle"/"other"/"unattributed"/"base"), basis ("estimated", "measured", or "mixed" when part of the period
    is measured and the rest estimated), jobs, tokens, earned_micro, wh, power_micro,
    net_micro, micro_per_kwh (earned micro-USD per kWh drawn, None without Wh) and minute_share (the part of that
    Mac's metered minutes it took). power_micro and net_micro are None, never 0, while the rate schedule is unset or a
    minute it covers is unpriced. Earnings count for the Mac that earned them (IX.EARN_MACHINE_SQL), else the one that
    uploaded them; a payment tied to no Mac has machine_id None and no power."""
    lo, hi = RP.ts_bounds(tz or CF.ACCOUNTING_TZ, start, end)
    cost = cost or RP.minute_costs(settings)
    rates_set = bool(settings) and all(settings.get(k) is not None for k in RATE_KEYS)
    accs = {}
    # Job payments, one SQL group per Mac, minute and model. A job's weight is its completion tokens, at least 1.
    sql = ("SELECT COALESCE(earnings.owner_machine, earnings.source_machine), ts / 60, COALESCE(model, ''), COUNT(*),"
           " SUM(MAX(COALESCE(completion_tokens, 0), 1)), SUM(COALESCE(completion_tokens, 0)), SUM(micro_usd)"
           " FROM earnings WHERE ts >= ? AND ts < ? AND COALESCE(kind, 'job') NOT IN ('sandbox', 'base')")
    args = [lo, hi]
    if machine:
        sql += " AND COALESCE(earnings.owner_machine, earnings.source_machine) = ?"
        args.append(machine)
    jobs = {}   # (Mac, minute) -> [(row, weight)]; earnings are credited here, the minute's power below
    sql += " GROUP BY 1, 2, 3"
    for m, mn, model, n, weight, tokens, micro in db.execute(sql, args):
        a = accs.get((m, model or "unknown")) or _acc(accs, m, model or "unknown", None)
        a["jobs"] += n
        a["tokens"] += tokens or 0
        a["earned_micro"] += micro or 0
        jobs.setdefault((m, mn), []).append((a, weight))
    # Sandbox and base payments are bucket earnings whatever the minute.
    sql = ("SELECT COALESCE(earnings.owner_machine, earnings.source_machine), kind, COUNT(*), SUM(COALESCE(completion_tokens, 0)), SUM(micro_usd)"
           " FROM earnings WHERE ts >= ? AND ts < ? AND kind IN ('sandbox', 'base')")
    if machine:
        sql += " AND COALESCE(earnings.owner_machine, earnings.source_machine) = ?"
    sql += " GROUP BY 1, 2"
    for m, kind, n, tokens, micro in db.execute(sql, args):
        a = _acc(accs, m, kind, kind)
        a["jobs"] += n
        a["tokens"] += tokens or 0
        a["earned_micro"] += micro or 0
    metered = {}   # minutes per Mac with a good reading
    minute_wh = {}   # (Mac, minute) -> its metered Wh
    qual = set()   # (Mac, minute) a measured request may take energy from: a good reading that is not a Sandbox minute,
    # and, when it is an own-work minute, has a payment in it (that is where its energy sits as a model's estimate)
    day_est = {}   # (Mac, day) -> {id(row): [row, wh, priced power, unpriced minutes, minutes]}: the estimate behind model rows
    psql = ("SELECT machine_id, ts, wh, tokens_delta, other_work, sandbox_jobs FROM power_minutes"
            " WHERE ts >= ? AND ts < ? AND power_ok")
    pargs = [lo, hi]
    if machine:
        psql += " AND machine_id = ?"
        pargs.append(machine)
    power = db.execute(psql, pargs).fetchall()
    for m, ts, wh, tok, other, sbx in power:
        metered[m] = metered.get(m, 0) + 1
        minute_wh[(m, ts // 60)] = minute_wh.get((m, ts // 60), 0.0) + (wh or 0.0)
        stream = RP.minute_stream(1, tok, other, sbx)
        if stream != "sandbox" and (stream != "other" or (m, ts // 60) in jobs):
            qual.add((m, ts // 60))
    measured = _measured(db, lo, hi, machine, cost if rates_set else None, qual, minute_wh)
    paid = _paid_by_measured(db, lo, hi, machine, qual)
    meas_min = {(m, mn) for m, days in measured.items() for cell in days.values() for mn in cell["minutes"]}
    est_min = {}   # (Mac, measured minute) -> [(row, wh, priced power or None, minutes)] behind model rows
    for m, ts, wh, tok, other, sbx in power:
        wh = wh or 0.0
        c = cost(ts, wh) if cost is not None else None
        stream = RP.minute_stream(1, tok, other, sbx)
        here = None if stream == "sandbox" else jobs.pop((m, ts // 60), None)
        label = {"sandbox": "sandbox", "other": "other", "gpu": UNATTRIBUTED}.get(stream, "idle")
        ents = []   # (row, weight) this minute is split over
        if here is None:
            # serving tokens with no payment in this minute is "serving, unattributed", never idle
            ents.append((_acc(accs, m, label, "unattributed" if label == UNATTRIBUTED else label), 1))
        else:
            gone = 0   # weight of payments whose request a measured day already charged: their minute is not theirs
            for a, weight in here:
                ew = paid.pop((m, ts // 60, a["model"]), 0) if paid else 0
                ew = min(ew, weight)
                gone += ew
                if weight > ew:
                    ents.append((a, weight - ew))
            if gone:
                ents.append((_acc(accs, m, label, "unattributed" if label == UNATTRIBUTED else label), gone))
        if len(ents) == 1:
            parts, costs = [(ents[0][0], 1.0)], [c]
        else:
            total_w = sum(w for _a, w in ents)
            parts = [(a, w / total_w) for a, w in ents]
            costs = [None] * len(parts) if c is None else split_micro(c, [w for _a, w in ents])
        for (a, frac), pc in zip(parts, costs):
            a["wh"] += wh * frac
            a["minutes"] += frac
            if pc is None:
                a["_unp"] += 1
            else:
                a["power_micro"] += pc
            if a["bucket"] in (None, "unattributed"):   # the estimate a measured day replaces
                rec = day_est.setdefault((m, ts // 86400), {})
                e = rec.get(id(a))
                if e is None:
                    e = rec[id(a)] = [a, 0.0, 0, 0, 0.0]
                    a["_ne"] += 1
                e[1] += wh * frac
                e[4] += frac
                if pc is None:
                    e[3] += 1
                else:
                    e[2] += pc
                if (m, ts // 60) in meas_min:
                    est_min.setdefault((m, ts // 60), []).append((a, wh * frac, pc, frac))
    _apply_measured(accs, day_est, measured, est_min)
    power_known = rates_set and not any(a["_unp"] for a in accs.values())
    rows = []
    for a in accs.values():
        if a["bucket"] == "unattributed" and not (a["jobs"] or a["earned_micro"] or a["minutes"] > 1e-9 or a["wh"] > 1e-9):
            continue   # a measured day took all of it
        if not rates_set or a["_unp"]:
            a["power_micro"] = None
        a["basis"] = "mixed" if a["_nm"] and a["_ne"] else "measured" if a["_nm"] else "estimated"
        for k in ("_unp", "_ne", "_nm"):
            del a[k]
        a["net_micro"] = None if a["power_micro"] is None else a["earned_micro"] - a["power_micro"]
        a["micro_per_kwh"] = int(a["earned_micro"] * 1000 / a["wh"]) if a["wh"] > 0 else None
        total = metered.get(a["machine_id"])
        a["minute_share"] = round(min(max(a["minutes"] / total, 0.0), 1.0), 6) if total else None   # request seconds can overlap
        a["wh"] = round(a["wh"], 6) + 0.0
        a["minutes"] = round(a["minutes"], 6) + 0.0
        rows.append(a)
    rows.sort(key=lambda r: (r["bucket"] is not None, r["net_micro"] is None, -(r["net_micro"] or 0), -r["earned_micro"],
                             r["machine_id"] or "", r["model"]))
    t = {"jobs": sum(r["jobs"] for r in rows), "tokens": sum(r["tokens"] for r in rows),
         "earned_micro": sum(r["earned_micro"] for r in rows), "wh": round(sum(r["wh"] for r in rows), 6),
         "power_micro": None if any(r["power_micro"] is None for r in rows) else sum(r["power_micro"] for r in rows)}
    t["net_micro"] = None if t["power_micro"] is None else t["earned_micro"] - t["power_micro"]
    bases = {r["basis"] for r in rows if r["bucket"] is None}
    basis = "measured" if bases == {"measured"} else "mixed" if bases & {"measured", "mixed"} else "estimated"
    return {"start": start, "end": end, "machine": machine, "basis": basis, "rows": rows, "totals": t, "power_known": power_known,
            "power_reason": None if power_known else _rate_reason(settings)}


def build(db, today, period, machine=None):
    """model_net for report period `period` ending at UTC date `today`, with each Mac's display name (the same
    arguments as the accounting summary); ValueError for a bad period or date."""
    import bloom_machine_profiles as MPR
    settings = CF.effective_settings(db, today)["values"]
    start, end = PR.report_range(period, today)
    out = model_net(db, start, end, machine, settings)
    names = MPR.names(db)
    recs = {m["id"]: m.get("display_name") for m in settings.get("machines") or []}
    for r in out["rows"]:
        mid = r["machine_id"]
        r["display_name"] = None if mid is None else names.get(mid) or recs.get(mid) or mid
    out["period"] = period
    return out
