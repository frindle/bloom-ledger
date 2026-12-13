"""Earnings minus electricity per model: what each model a Mac serves earned, and the metered power it cost.

One ledger per (Mac, minute). Each minute with a good power reading is priced once (the same price the accounting
summary uses) and its Wh is shared out once, in this order:
  1. A Sandbox minute goes whole to the "sandbox" bucket, and an own-work minute with no job payment in it whole to
     "other". Measured requests get nothing from them.
  2. Estimates: each Darkbloom job payment that lands in the minute takes its share of the minute, weighted by its
     completion tokens (at least 1 per job), unless its own request (same job id, same Mac, same model) was measured, on any day.
     The share such a payment would have taken is free.
  3. Measured requests take their measured Wh from the free part. A request's energy is split over the minutes it ran
     by seconds of overlap; when the requests in a minute want more than is free, they are all scaled down together.
  4. The rest of the free part is "idle", or "serving, unattributed" when the minute served tokens and nothing above
     took any of it (payments land a little after the work; they are not charged to the next payment).
Nothing takes more than what is left of its minute, so no row can go negative and no Wh is counted twice; where the
measurement and the estimate disagree, the cap decides. A minute without a good reading has no power to share, and
base rewards are a "base" bucket with no power.

Measured energy comes from the request_energy table (measured whole-system energy per request, owned by the energy
branch). A request is left out when it is contended, partial or sandbox, is tied only to payments of another model, has no energy, crosses a UTC midnight, or touches a
minute without a good reading. A (Mac, model, UTC day) is measured only when it has a request that is not left out, none
that is (a left-out request counts on every day it touches), and every job payment of that Mac and model that day is
tied by job id to a request that counts (same Mac, same model); otherwise the whole key keeps its estimate, so no payment's energy is dropped
for lack of a request. Whether a day is measured depends on that day's data alone, so daily reports add up to the report
of their range.

The buckets and models of a period add up to the summary's earnings and metered power cost for the same period and
Mac. Bookkeeping estimates, not tax advice."""
import itertools
import math

import bloom_accounting_config as CF
import bloom_accounting_periods as PR
import bloom_accounting_report as RP

# The Mac an earning counts for is the same expression as bloom_accounting_index.EARN_MACHINE_SQL (a test keeps them
# equal), written out in the SQL below because semgrep blocks SQL built by concatenation.
RATE_KEYS = ("rate_schedule", "rate_adder_usd_per_kwh", "universal_charge_usd_per_kwh", "county_fee_pct")
UNATTRIBUTED = "serving, unattributed"   # tokens were served in the minute but no payment landed in it
BUCKETS = ("sandbox", "idle", "other", "unattributed", "base")
OUT_OF_SCHEDULE = "UNKNOWN: some metered minutes fall outside the entered rate schedule"
DAY_S = 86400
DAY_MIN = 1440
_NO_DAYS = frozenset()

# Every request of one Mac that overlaps [first, end) of the window: (Mac, model, start, end, joules, flagged), flagged being
# contended (your own work ran during it), partial (its energy is known to miss part of the request), sandbox (the
# Sandbox VM's load is in its energy) or tied by job id (same Mac) only to payments of another model.
_REQUESTS_MAC_SQL = ("SELECT machine_id, COALESCE(NULLIF(model, ''), 'unknown'), start_ts, end_ts, energy_j,"
                     " COALESCE(',' || flags || ',', '') LIKE '%,contended,%' OR COALESCE(',' || flags || ',', '') LIKE '%,partial,%'"
                 " OR COALESCE(',' || flags || ',', '') LIKE '%,sandbox,%'"
                     " OR (job_id IS NOT NULL AND EXISTS (SELECT 1 FROM earnings AS e WHERE e.job_id = request_energy.job_id"
                     " AND COALESCE(e.owner_machine, e.source_machine) = request_energy.machine_id"
                     " AND COALESCE(e.kind, 'job') NOT IN ('sandbox', 'base')"
                     " AND COALESCE(NULLIF(e.model, ''), 'unknown') <> COALESCE(NULLIF(request_energy.model, ''), 'unknown'))"
                     " AND NOT EXISTS (SELECT 1 FROM earnings AS e WHERE e.job_id = request_energy.job_id"
                     " AND COALESCE(e.owner_machine, e.source_machine) = request_energy.machine_id"
                     " AND COALESCE(e.kind, 'job') NOT IN ('sandbox', 'base')"
                     " AND COALESCE(NULLIF(e.model, ''), 'unknown') = COALESCE(NULLIF(request_energy.model, ''), 'unknown')))"
                     " FROM request_energy WHERE start_ts < ? AND end_ts >= ? AND machine_id = ?")
# How many job payments each (Mac, model, UTC day) has (whole days: lo and hi are UTC midnights).
_PAY_COUNT_SQL = ("SELECT COALESCE(owner_machine, source_machine), COALESCE(NULLIF(model, ''), 'unknown'), ts / 86400, COUNT(*)"
                  " FROM earnings WHERE ts >= ? AND ts < ? AND COALESCE(kind, 'job') NOT IN ('sandbox', 'base') GROUP BY 1, 2, 3")
_PAY_COUNT_MAC_SQL = ("SELECT COALESCE(owner_machine, source_machine), COALESCE(NULLIF(model, ''), 'unknown'), ts / 86400, COUNT(*)"
                      " FROM earnings WHERE ts >= ? AND ts < ? AND COALESCE(kind, 'job') NOT IN ('sandbox', 'base')"
                      " AND COALESCE(owner_machine, source_machine) = ? GROUP BY 1, 2, 3")
# Job payments in [lo, hi) of one Mac tied by job id to a request of that Mac and of the payment's model (the request's
# model, start, then the payment's row id, time, model and weight). Two plans with the same parameters (Mac, Mac, lo, hi,
# Mac): walk the Mac's payments in the period, or walk its requests, whichever has fewer rows. Both are bounded to
# the one Mac; the payment walk is covered by earnings_tie and request_energy_job2, so no table row is read. The unary
# plus keeps the request walk from picking earnings_tie, which would rescan the Mac's payments for every request.
_PAID_BY_PAYMENT_SQL = ("SELECT COALESCE(NULLIF(r.model, ''), 'unknown'), r.start_ts, e.rowid, e.ts,"
                        " COALESCE(NULLIF(e.model, ''), 'unknown'), MAX(COALESCE(e.completion_tokens, 0), 1)"
                        " FROM earnings AS e CROSS JOIN request_energy AS r ON r.job_id = e.job_id"
                        " WHERE COALESCE(e.owner_machine, e.source_machine) = ? AND e.ts >= ? AND e.ts < ? AND e.job_id IS NOT NULL"
                        " AND COALESCE(e.kind, 'job') NOT IN ('sandbox', 'base') AND r.machine_id = ?"
                        " AND COALESCE(NULLIF(r.model, ''), 'unknown') = COALESCE(NULLIF(e.model, ''), 'unknown')")
_PAID_BY_REQUEST_SQL = ("SELECT COALESCE(NULLIF(r.model, ''), 'unknown'), r.start_ts, e.rowid, e.ts,"
                        " COALESCE(NULLIF(e.model, ''), 'unknown'), MAX(COALESCE(e.completion_tokens, 0), 1)"
                        " FROM request_energy AS r CROSS JOIN earnings AS e ON e.job_id = r.job_id"
                        " WHERE r.machine_id = ? AND +e.ts >= ? AND +e.ts < ? AND r.job_id IS NOT NULL"
                        " AND COALESCE(e.kind, 'job') NOT IN ('sandbox', 'base') AND +COALESCE(e.owner_machine, e.source_machine) = ?"
                        " AND COALESCE(NULLIF(r.model, ''), 'unknown') = COALESCE(NULLIF(e.model, ''), 'unknown')")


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
        # power_micro is the sum of the priced minute shares; _unp counts the unpriced ones (any makes the power
        # unknown); _ne / _nm the days its row got an estimate / was measured (for its basis).
        a = accs[(machine, label)] = {"machine_id": machine, "model": label, "bucket": bucket, "jobs": 0, "tokens": 0,
                                      "earned_micro": 0, "wh": 0.0, "power_micro": 0, "minutes": 0.0, "basis": "estimated",
                                      "_unp": 0, "_ne": set(), "_nm": set()}
    return a


def _requests(rows, good, d_lo, d_hi):
    """(ok, measured) for request rows (Mac, model, start, end, joules, flagged), looking at UTC days d_lo..d_hi.

    good is {Mac: {minute with a good reading}} covering those days. A request is left out when it is contended,
    partial or sandbox (the Sandbox VM's load is in its energy), is tied by job id only to job payments of another model
    on the same Mac (the flag _REQUESTS_MAC_SQL sets), has no (or negative) energy, crosses a UTC midnight, or touches a minute without a good reading; it makes
    its model unmeasured on every day it touches. ok lists the others: (Mac, model, day, start, end, first minute, last
    minute, Wh); measured is the set of (Mac, model, day) with at least one ok request and none left out (judged by the
    requests alone: _settle also asks for the payments)."""
    ok, bad, seen = [], set(), set()
    for m, label, st, en, joules, contended in rows:
        first = int(st // 60)   # the minutes it touches; an end exactly on a minute boundary stays in the minute before
        last = math.ceil(en / 60.0) - 1
        if last < first:
            last = first
        d0, d1 = first // DAY_MIN, last // DAY_MIN
        g = good.get(m, _NO_DAYS)
        if contended or joules is None or joules < 0 or d0 != d1 or first not in g or (
                last > first and not all(k in g for k in range(first + 1, last + 1))):
            for d in range(max(d0, d_lo), min(d1, d_hi) + 1):
                bad.add((m, label, d))
        elif d_lo <= d0 <= d_hi:
            ok.append((m, label, d0, st, en, first, last, joules / 3600.0))
            seen.add((m, label, d0))
    return ok, seen - bad


def _requests_day(db, m, day, cache):
    """The (Mac, model, day) keys of Mac `m` on UTC day `day` that its requests alone leave measured."""
    key = ("req", m, day)
    if key not in cache:
        lo = day * DAY_S
        good = {m: {ts // 60 for (ts,) in db.execute(
            "SELECT ts FROM power_minutes WHERE machine_id = ? AND ts >= ? AND ts < ? AND power_ok", (m, lo, lo + DAY_S))}}
        rows = db.execute(_REQUESTS_MAC_SQL, (lo + DAY_S, lo, m)).fetchall()
        cache[key] = _requests(rows, good, day, day)[1]
    return cache[key]


def _pay_counts(db, machine, lo, hi, into):
    """Adds the job payments in [lo, hi) to `into`: {(Mac, model, UTC day): count}."""
    for m, label, d, n in db.execute(*((_PAY_COUNT_MAC_SQL, (lo, hi, machine)) if machine else (_PAY_COUNT_SQL, (lo, hi)))):
        into[(m, label, d)] = into.get((m, label, d), 0) + n
    return into


def _settle(db, machine, keys, lo, hi, cache, want_links=True, counts=None):
    """(measured, links) for the whole UTC days [lo, hi).

    keys is what the requests alone leave measured on those days. A (Mac, model, day) stays measured only when every job
    payment of that Mac and model that day is tied by job id (same Mac) to a request of a key in `keys`, on any day:
    otherwise the payments with no measured request would lose their energy to idle, so the whole key keeps its
    estimate. links lists every such tie: ((Mac, model, day) of the request, payment row id, ts, model, weight), unless
    want_links is False. counts is {(Mac, model, day): job payments} for those days when the caller already has it."""
    if not keys and not want_links:
        return set(), []
    d_lo, d_hi = lo // DAY_S, hi // DAY_S - 1
    if counts is None:
        counts = _pay_counts(db, machine, lo, hi, {})
    total = {k: counts.get(k, 0) for k in keys}
    links, covered, seen = [], {}, set()
    macs = [machine] if machine else sorted({k[0] for k in counts if k[0] is not None})
    for m in macs:
        n_win = sum(n for k, n in counts.items() if k[0] == m)
        if not n_win:
            continue
        # the Mac's request rows, counted from the index alone (rows with no job id are few; the count only picks a plan)
        n_req = db.execute("SELECT COUNT(*) FROM request_energy WHERE machine_id = ?", (m,)).fetchone()[0]
        if not n_req:
            continue
        sql = _PAID_BY_REQUEST_SQL if n_req * 3 < n_win else _PAID_BY_PAYMENT_SQL
        for label, st, rowid, ts, plabel, weight in db.execute(sql, (m, lo, hi, m)):
            day = int(st // DAY_S)
            rk = (m, label, day)
            links.append((rk, rowid, ts, plabel, weight))
            if rowid not in seen and rk in (keys if d_lo <= day <= d_hi else _requests_day(db, m, day, cache)):
                seen.add(rowid)
                pk = (m, plabel, ts // DAY_S)
                covered[pk] = covered.get(pk, 0) + 1
    return {k for k in keys if covered.get(k, 0) >= total.get(k, 0)}, links


def _measured_day(db, m, day, cache):
    """The measured (Mac, model, day) keys of Mac `m` on UTC day `day`, a day outside the period's own days."""
    key = ("day", m, day)
    if key not in cache:
        cache[key] = _settle(db, m, _requests_day(db, m, day, cache), day * DAY_S, (day + 1) * DAY_S, cache, False)[0]
    return cache[key]


def _paid(db, links, lo, hi, measured, d_lo, d_hi, cache):
    """{(Mac, minute, model): weight} of the job payments in [lo, hi) whose own request (same Mac, same job id) was
    measured, on any day: such a payment is never estimated, its request already took its energy. A request on a day
    outside the period has that day's status worked out on its own (_measured_day), so there is no lookback limit."""
    out, seen = {}, set()
    for rk, rowid, ts, plabel, weight in links:
        if rowid in seen or not lo <= ts < hi:
            continue
        m, _label, day = rk
        if rk in (measured if d_lo <= day <= d_hi else _measured_day(db, m, day, cache)):
            seen.add(rowid)
            k = (m, ts // 60, plabel)
            out[k] = out.get(k, 0) + weight
    return out


def _book(a, wh, frac, pc):
    a["wh"] += wh
    a["minutes"] += frac
    if pc is None:
        a["_unp"] += 1
    else:
        a["power_micro"] += pc


def _rate_reason(settings):
    for k in RATE_KEYS:
        if (settings or {}).get(k) is None:
            return CF.FLAGGED[k]
    return OUT_OF_SCHEDULE


def model_net(db, start, end, machine=None, settings=None, cost=None, tz=None):
    """Per (Mac, model) earnings, attributed power and net for the dates start..end (inclusive), cut in `tz` (UTC by
    default; the digest passes its local zone).

    Returns {"start", "end", "machine", "basis", "rows", "totals", "power_known", "power_reason"}. A row has machine_id,
    model, bucket (None for a model, else "sandbox"/"idle"/"other"/"unattributed"/"base"), basis ("estimated",
    "measured", or "mixed" when some of its days are measured and some estimated), jobs, tokens, earned_micro, wh,
    power_micro, net_micro, micro_per_kwh (earned micro-USD per kWh drawn, None without Wh), minutes and minute_share
    (the part of that Mac's metered minutes it took). power_micro and net_micro are None, never 0, while the rate
    schedule is unset or a minute it covers is unpriced. Earnings count for the Mac that earned them
    (IX.EARN_MACHINE_SQL), else the one that uploaded them; a payment tied to no Mac has machine_id None and no power."""
    lo, hi = RP.ts_bounds(tz or CF.ACCOUNTING_TZ, start, end)
    cost = cost or RP.minute_costs(settings)
    rates_set = bool(settings) and all(settings.get(k) is not None for k in RATE_KEYS)
    has_req = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'request_energy'").fetchone() is not None
    # The whole UTC days around the period: a day's measured status needs all of that day's requests and readings.
    wlo, whi = (lo - lo % DAY_S, hi + (-hi) % DAY_S) if has_req else (lo, hi)
    psql = "SELECT machine_id, ts, wh, tokens_delta, other_work, sandbox_jobs FROM power_minutes WHERE ts >= ? AND ts < ? AND power_ok"
    pargs = [wlo, whi]
    if machine:
        psql += " AND machine_id = ?"
        pargs.append(machine)
    power = db.execute(psql, pargs).fetchall()
    ok, keys = [], set()   # the requests that count, and the (Mac, model, day) keys they leave measured
    if has_req:
        good = {}
        for row in power:
            g = good.get(row[0])
            if g is None:
                g = good[row[0]] = set()
            g.add(row[1] // 60)
        # one Mac at a time (the index leads with it); a Mac with no good reading in the window has nothing to measure
        reqs = itertools.chain.from_iterable(db.execute(_REQUESTS_MAC_SQL, (whi, wlo, m)) for m in good)
        ok, keys = _requests(reqs, good, wlo // DAY_S, whi // DAY_S - 1)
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
    n_pay = 0
    counts = {}   # (Mac, model, UTC day) -> job payments, for the measured-day check
    sql += " GROUP BY 2, 1, 3"
    for m, mn, model, n, weight, tokens, micro in db.execute(sql, args):
        a = accs.get((m, model or "unknown")) or _acc(accs, m, model or "unknown", None)
        a["jobs"] += n
        a["tokens"] += tokens or 0
        a["earned_micro"] += micro or 0
        n_pay += n
        ck = (m, model or "unknown", mn // DAY_MIN)
        counts[ck] = counts.get(ck, 0) + n
        cell = jobs.get((m, mn))
        if cell is None:
            jobs[(m, mn)] = [(a, weight)]
        else:
            cell.append((a, weight))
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
    measured, paid, need = set(), {}, {}   # need: (Mac, minute) -> {model: Wh its measured requests want from that minute}
    if has_req and (keys or n_pay):
        cache = {}
        if wlo < lo:   # the part of the first UTC day before the period, and of the last after it
            _pay_counts(db, machine, wlo, lo, counts)
        if hi < whi:
            _pay_counts(db, machine, hi, whi, counts)
        measured, links = _settle(db, machine, keys, wlo, whi, cache, True, counts)
        if n_pay:
            paid = _paid(db, links, lo, hi, measured, wlo // DAY_S, whi // DAY_S - 1, cache)
        for m, label, day, st, en, first, last, wh in ok:
            if (m, label, day) not in measured:
                continue
            if first == last:
                parts = ((first, wh),)
            else:   # split by seconds of overlap with each minute
                dur = en - st
                parts = [(k, wh * (min(en, k * 60 + 60) - max(st, k * 60)) / dur) for k in range(first, last + 1)]
            for k, v in parts:
                cell = need.get((m, k))
                if cell is None:
                    need[(m, k)] = {label: v}
                else:
                    cell[label] = cell.get(label, 0.0) + v
    metered = {}   # minutes per Mac with a good reading in the period
    buckets = {}   # (Mac, bucket label) -> row, a cache of _acc
    for m, ts, wh, tok, other, sbx in power:
        if ts < lo or ts >= hi:
            continue
        metered[m] = metered.get(m, 0) + 1
        wh = wh or 0.0
        c = cost(ts, wh) if cost is not None else None
        mn = ts // 60
        stream = RP.minute_stream(1, tok, other, sbx)
        if stream == "sandbox":   # 1. fixed: the whole minute
            a = buckets.get((m, "sandbox")) or buckets.setdefault((m, "sandbox"), _acc(accs, m, "sandbox", "sandbox"))
            _book(a, wh, 1.0, c)
            continue
        here = jobs.pop((m, mn), None)
        want = need.pop((m, mn), None) if need else None
        if here is None and (want is None or stream == "other"):   # 1. fixed, or nothing measured ran: the whole minute
            label = {"other": "other", "gpu": UNATTRIBUTED}.get(stream, "idle")
            a = buckets.get((m, label)) or buckets.setdefault(
                (m, label), _acc(accs, m, label, "unattributed" if label == UNATTRIBUTED else label))
            _book(a, wh, 1.0, c)
            continue
        day = mn // DAY_MIN
        ests, free_w = [], 0   # 2. estimates: (row, weight); free_w is the weight of payments that are not estimated
        if here is not None:
            if paid:
                for a, w in here:
                    # a budget per (Mac, minute, model): "no name" and "unknown" are two rows of one model
                    pk = (m, mn, a["model"])
                    pw = min(paid.get(pk, 0), w)
                    if pw:
                        paid[pk] -= pw
                        a["_nm"].add(day)
                        free_w += pw
                        w -= pw
                    if w:
                        ests.append((a, w))
                        a["_ne"].add(day)
            else:
                ests = here
                for a, _w in here:
                    a["_ne"].add(day)
            if not free_w:   # every payment is estimated: the token split, as without measurement
                if len(ests) == 1:
                    _book(ests[0][0], wh, 1.0, c)
                    continue
                total_w = sum(w for _a, w in ests)
                costs = [None] * len(ests) if c is None else split_micro(c, [w for _a, w in ests])
                for (a, w), pc in zip(ests, costs):
                    _book(a, wh * w / total_w, w / total_w, pc)
                continue
        if ests:
            all_w = free_w + sum(w for _a, w in ests)
            costs = [None] * (len(ests) + 1) if c is None else split_micro(c, [w for _a, w in ests] + [free_w])
            for (a, w), pc in zip(ests, costs):
                _book(a, wh * w / all_w, w / all_w, pc)
            f_free, c_free = free_w / all_w, costs[-1]
        else:
            f_free, c_free = 1.0, c
        free_wh = wh * f_free
        # 3. measured requests take from the free part, all scaled down together when they want more than it has
        takes = []
        rem = free_wh
        if want:
            total = sum(want.values())
            scale = free_wh / total if total > free_wh else 1.0
            rem = 0.0 if total > free_wh else free_wh - total
            takes = [(lab, v * scale) for lab, v in want.items() if v * scale > 0]
        # 4. the rest
        shares = []
        for lab, v in takes:
            a = accs.get((m, lab)) or _acc(accs, m, lab, None)
            a["_nm"].add(day)
            shares.append((a, v))
        if rem > 0 or not shares:
            label = UNATTRIBUTED if stream == "gpu" and not ests and not takes else "idle"
            racc = buckets.get((m, label)) or buckets.setdefault(
                (m, label), _acc(accs, m, label, "unattributed" if label == UNATTRIBUTED else label))
            shares.append((racc, rem))
        fracs = [f_free * v / free_wh if free_wh > 0 else 0.0 for _a, v in shares]
        fracs[-1] = max(0.0, f_free - sum(fracs[:-1]))
        if c_free is None:
            costs = [None] * len(shares)
        else:
            weights = [int(round(v * 1e6)) for _a, v in shares]
            if sum(weights) > 0:
                costs = split_micro(c_free, weights)
            else:
                costs = [0] * (len(shares) - 1) + [c_free]
        for (a, v), f, pc in zip(shares, fracs, costs):
            _book(a, v, f, pc)
    power_known = rates_set and not any(a["_unp"] for a in accs.values())
    rows = []
    for a in accs.values():
        if a["bucket"] == "unattributed" and not (a["jobs"] or a["earned_micro"] or a["minutes"] > 1e-9 or a["wh"] > 1e-9):
            continue
        if not rates_set or a["_unp"]:
            a["power_micro"] = None
        a["basis"] = "mixed" if a["_nm"] and a["_ne"] else "measured" if a["_nm"] else "estimated"
        for k in ("_unp", "_ne", "_nm"):
            del a[k]
        a["net_micro"] = None if a["power_micro"] is None else a["earned_micro"] - a["power_micro"]
        a["micro_per_kwh"] = int(a["earned_micro"] * 1000 / a["wh"]) if a["wh"] > 0 else None
        total = metered.get(a["machine_id"])
        a["minute_share"] = round(min(max(a["minutes"] / total, 0.0), 1.0), 6) if total else None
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
