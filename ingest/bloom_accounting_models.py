"""Earnings minus electricity per model: what each model a Mac serves earned, and the metered power it cost.

Each metered minute's Wh and price (the same price the accounting summary uses) is split across that Mac's Darkbloom
GPU job payments whose time falls in that minute, weighted by completion tokens (at least 1 per job). Minutes on the
Sandbox stream go to a "sandbox" bucket, minutes with no job payment to an "idle" bucket (or "other" when the owner's
own work ran), and base rewards to a "base" bucket with no power. The buckets and models of a period add up to the
summary's earnings and metered power cost for the same period and Mac. Bookkeeping estimates, not tax advice."""
import bloom_accounting_config as CF
import bloom_accounting_periods as PR
import bloom_accounting_report as RP

# The Mac an earning counts for; the same expression as bloom_accounting_index.EARN_MACHINE_SQL (a test keeps them equal),
# written out here because semgrep blocks SQL built by concatenation.
RATE_KEYS = ("rate_schedule", "rate_adder_usd_per_kwh", "universal_charge_usd_per_kwh", "county_fee_pct")
BUCKETS = ("sandbox", "idle", "other", "base")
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
        a = accs[(machine, label)] = {"machine_id": machine, "model": label, "bucket": bucket, "jobs": 0, "tokens": 0,
                                      "earned_micro": 0, "wh": 0.0, "power_micro": 0, "minutes": 0.0, "basis": "estimated"}
    return a


def _measured(db, lo, hi, machine, cost):
    """{machine: {model: [wh, power_micro, seconds]}} from the request_energy table (measured whole-system energy per
    request, owned by the energy branch) for requests that started in [lo, hi); {} when the table is missing or has no
    row there. Contended requests are left out. Energy is added up per (Mac, model, minute) and priced at that minute's
    rate with the same price the summary uses; power_micro is None when a minute is unpriced or `cost` is None."""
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
        wh = (joules or 0.0) / 3600.0
        c = cost(mn * 60, wh) if cost is not None else None
        cur = out.setdefault(m, {}).setdefault(model, [0.0, 0, 0.0])
        cur[0] += wh
        cur[1] = None if c is None or cur[1] is None else cur[1] + c
        cur[2] += secs or 0.0
    return out


def _apply_measured(accs, m, per_model, metered_minutes, rates_set):
    """Replace one Mac's estimated model power by the measured one. What the estimate gave its models and the
    measurement does not is moved to that Mac's idle row, so the rows still add up to its metered power."""
    est = [a for (mid, _label), a in accs.items() if mid == m and a["bucket"] is None]
    est_wh = sum(a["wh"] for a in est)
    est_power = None if any(a["power_micro"] is None for a in est) else sum(a["power_micro"] for a in est)
    for a in est:
        a["wh"], a["power_micro"], a["minutes"] = 0.0, 0, 0.0
    new_wh, new_power = 0.0, 0
    for model, (wh, power, secs) in per_model.items():
        a = _acc(accs, m, model, None)
        a["wh"], a["power_micro"], a["minutes"] = wh, power, secs / 60.0
        new_wh += wh
        new_power = None if power is None or new_power is None else new_power + power
    for a in list(accs.values()):
        if a["machine_id"] == m and a["bucket"] is None:
            a["basis"] = "measured"
    idle = _acc(accs, m, "idle", "idle")
    idle["wh"] += est_wh - new_wh
    idle["power_micro"] = None if None in (idle["power_micro"], est_power, new_power) else idle["power_micro"] + est_power - new_power



def _rate_reason(settings):
    for k in RATE_KEYS:
        if (settings or {}).get(k) is None:
            return CF.FLAGGED[k]
    return OUT_OF_SCHEDULE


def model_net(db, start, end, machine=None, settings=None, cost=None, tz=None):
    """Per (Mac, model) earnings, attributed power and net for the UTC dates start..end (inclusive).

    Returns {"start", "end", "machine", "rows", "totals", "power_known", "power_reason"}. A row has machine_id, model,
    bucket (None for a model, else "sandbox"/"idle"/"other"/"base"), jobs, tokens, earned_micro, wh, power_micro,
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
    unpriced = False
    metered = {}   # minutes per Mac with a good reading
    psql = ("SELECT machine_id, ts, wh, tokens_delta, other_work, sandbox_jobs FROM power_minutes"
            " WHERE ts >= ? AND ts < ? AND power_ok")
    pargs = [lo, hi]
    if machine:
        psql += " AND machine_id = ?"
        pargs.append(machine)
    for m, ts, wh, tok, other, sbx in db.execute(psql, pargs):
        wh = wh or 0.0
        metered[m] = metered.get(m, 0) + 1
        c = cost(ts, wh) if cost is not None else None
        stream = RP.minute_stream(1, tok, other, sbx)
        here = None if stream == "sandbox" else jobs.pop((m, ts // 60), None)
        if here is None:
            label = "sandbox" if stream == "sandbox" else "other" if stream == "other" else "idle"
            parts = [(_acc(accs, m, label, label), 1, 1.0)]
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
                unpriced = True
                a["power_micro"] = None
            elif a["power_micro"] is not None:
                a["power_micro"] += pc
    measured = _measured(db, lo, hi, machine, cost) if rates_set else _measured(db, lo, hi, machine, None)
    for m, per_model in measured.items():
        _apply_measured(accs, m, per_model, metered.get(m), rates_set)
        unpriced = unpriced or any(v[1] is None for v in per_model.values() if rates_set)
    power_known = rates_set and not unpriced
    rows = []
    for a in accs.values():
        if not rates_set:
            a["power_micro"] = None
        a["net_micro"] = None if a["power_micro"] is None else a["earned_micro"] - a["power_micro"]
        a["micro_per_kwh"] = int(a["earned_micro"] * 1000 / a["wh"]) if a["wh"] > 0 else None
        total = metered.get(a["machine_id"])
        a["minute_share"] = round(a["minutes"] / total, 6) if total else None
        a["wh"] = round(a["wh"], 6)
        a["minutes"] = round(a["minutes"], 6)
        rows.append(a)
    rows.sort(key=lambda r: (r["bucket"] is not None, r["net_micro"] is None, -(r["net_micro"] or 0), -r["earned_micro"],
                             r["machine_id"] or "", r["model"]))
    t = {"jobs": sum(r["jobs"] for r in rows), "tokens": sum(r["tokens"] for r in rows),
         "earned_micro": sum(r["earned_micro"] for r in rows), "wh": round(sum(r["wh"] for r in rows), 6),
         "power_micro": None if any(r["power_micro"] is None for r in rows) else sum(r["power_micro"] for r in rows)}
    t["net_micro"] = None if t["power_micro"] is None else t["earned_micro"] - t["power_micro"]
    bases = {r["basis"] for r in rows if r["bucket"] is None}
    basis = "measured" if bases == {"measured"} else "mixed" if "measured" in bases else "estimated"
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
