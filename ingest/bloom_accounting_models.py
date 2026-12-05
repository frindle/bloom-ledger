"""Earnings minus electricity per model: what each model a Mac serves earned, and the metered power it cost.

Each metered minute's Wh and price (the same price the accounting summary uses) is split across that Mac's Darkbloom
GPU job payments whose time falls in that minute, weighted by completion tokens (at least 1 per job). Minutes on the
Sandbox stream go to a "sandbox" bucket, minutes that served tokens but had no payment in that minute to a "serving,
unattributed" bucket (payments land a little after the work; they are not charged to the next payment), other minutes
with no job payment to an "idle" bucket (or "other" when the owner's own work ran), and base rewards to a "base" bucket with no power. The buckets and models of a period add up to the
summary's earnings and metered power cost for the same period and Mac. Bookkeeping estimates, not tax advice."""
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


def _measured(db, lo, hi, machine, cost, metered_minutes):
    """{machine: {day: {model: [wh, power_micro, unpriced_minutes, seconds]}}} (day = ts // 86400) from the request_energy
    table (measured whole-system energy per request, owned by the energy branch) for requests that started in [lo, hi);
    {} when the table is missing or has no row there. Contended requests are left out. Energy is added up per
    (Mac, model, minute) and priced at that minute's rate with the same price the summary uses; a minute that is unpriced
    (or any minute when `cost` is None) is counted in unpriced_minutes and adds nothing to power_micro. Only requests whose
    start minute has a good power reading for that Mac (`metered_minutes`, a set of (Mac, ts // 60)) count; the others have
    no metered energy to be taken from and stay out."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'request_energy'").fetchone() is None:
        return {}
    sql = ("SELECT machine_id, COALESCE(NULLIF(model, ''), 'unknown'), CAST(start_ts AS INTEGER) / 60, SUM(energy_j),"
           " SUM(MAX(end_ts - start_ts, 0)) FROM request_energy WHERE start_ts >= ? AND start_ts < ?"
           " AND energy_j IS NOT NULL AND COALESCE(',' || flags || ',', '') NOT LIKE '%,contended,%'")
    args = [lo, hi]
    if machine:
        sql += " AND machine_id = ?"
        args.append(machine)
    out = {}
    sql += " GROUP BY 1, 2, 3"
    for m, model, mn, joules, secs in db.execute(sql, args):
        if (m, mn) not in metered_minutes:
            continue
        wh = (joules or 0.0) / 3600.0
        c = cost(mn * 60, wh) if cost is not None else None
        cur = out.setdefault(m, {}).setdefault(mn * 60 // 86400, {}).setdefault(model, [0.0, 0, 0, 0.0])
        cur[0] += wh
        if c is None:
            cur[2] += 1
        else:
            cur[1] += c
        cur[3] += secs or 0.0
    return out


def _apply_measured(accs, day_est, measured):
    """For every (Mac, day) that has measured request energy, replace that Mac-day's estimated model power by the
    measured one; the days without measurement keep their estimate. What the estimate gave the models on that day and
    the measurement does not is moved to the Mac's idle row, so the rows still add up to its metered power."""
    for m, days in measured.items():
        for day, per_model in days.items():
            gone_wh, gone_power, gone_unp = 0.0, 0, 0
            for a, wh, power, unp, mins in day_est.pop((m, day), {}).values():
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
    metered_minutes = set()   # (Mac, minute) with a good reading
    day_est = {}   # (Mac, day) -> {id(row): [row, wh, priced power, unpriced minutes, minutes]}: the estimate behind model rows
    psql = ("SELECT machine_id, ts, wh, tokens_delta, other_work, sandbox_jobs FROM power_minutes"
            " WHERE ts >= ? AND ts < ? AND power_ok")
    pargs = [lo, hi]
    if machine:
        psql += " AND machine_id = ?"
        pargs.append(machine)
    for m, ts, wh, tok, other, sbx in db.execute(psql, pargs):
        wh = wh or 0.0
        metered[m] = metered.get(m, 0) + 1
        metered_minutes.add((m, ts // 60))
        c = cost(ts, wh) if cost is not None else None
        stream = RP.minute_stream(1, tok, other, sbx)
        here = None if stream == "sandbox" else jobs.pop((m, ts // 60), None)
        if here is None:
            # serving tokens with no payment in this minute is "serving, unattributed", never idle
            label = {"sandbox": "sandbox", "other": "other", "gpu": UNATTRIBUTED}.get(stream, "idle")
            bucket = "unattributed" if label == UNATTRIBUTED else label
            parts = [(_acc(accs, m, label, bucket), 1, 1.0)]
            costs = [c]
        elif len(here) == 1:
            parts = [(here[0][0], 1, 1.0)]
            costs = [c]
        else:
            total_w = sum(h[1] for h in here)
            parts = [(a, weight, weight / total_w) for a, weight in here]
            costs = [None] * len(parts) if c is None else split_micro(c, [p[1] for p in parts])
        for (a, _w, frac), pc in zip(parts, costs):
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
    _apply_measured(accs, day_est, _measured(db, lo, hi, machine, cost if rates_set else None, metered_minutes))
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
        a["minute_share"] = round(a["minutes"] / total, 6) if total else None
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
