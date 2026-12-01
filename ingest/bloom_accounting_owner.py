"""Which machine earned each Darkbloom entry (stdlib only).

The account-earnings archive is account-wide: every Mac uploads the same entries, so the uploader (earnings.source_machine)
says nothing about who served them. Two things in the data do:

- A base reward's provider_key is "machine:<Darkbloom machine id>", and each Mac's power log carries its own Darkbloom
  machine id per minute (power CSV column machine_id), kept in dbk_machines.
- A paid job carries provider_id, the coordinator's id for one provider connection (new on each daemon restart; nothing on
  the Mac records it). A connection's jobs land in minutes when its Mac was generating tokens, so each provider_id is
  matched to the Mac whose busy minutes hold its jobs: hit share first, then the per-minute token correlation when two
  Macs were busy at the same times. No clear winner leaves owner_machine NULL, and the queries fall back to the uploader.

- A Sandbox payment carries neither id, but its job_id holds the run's attempt id ("sandbox:sbx_<attempt id>"), and each
  Mac's Sandbox agent logs the attempt ids it served (the Mac-side collector ships them; sandbox_attempts). A payment whose
  attempt id one Mac reported goes to that Mac exactly (earnings.owner_method = "exact"). Failing that, as a fallback, it
  lands as its job ends, and each Mac's power log counts its running Sandbox jobs per minute: the payment goes to the one
  Mac whose count dropped around then, or else to the one Mac that was running Sandbox jobs just before ("timing"). Two
  candidates, or none, leave it on the uploader (owner_method NULL)."""
EXACT, TIMING = "exact", "timing"

SLACK_BEFORE_S = 5  # a power row's ts ends its interval; a job finishing at t sits in the row with ts in [t - 5, t + 70]
SLACK_AFTER_S = 70
HIT_MIN = 0.9  # the owner had tokens in at least this share of the connection's job minutes
HIT_MARGIN = 0.25  # and this much more than the runner-up, or else
R_MIN = 0.3  # the per-minute token correlation decides: at least this
R_MARGIN = 0.2  # and this much above the runner-up's
SBX_DROP = (60, 180)  # a Sandbox payment at t: a Mac's job count fell in a power row with ts in [t - 60, t + 180]
SBX_BUSY = (240, 60)  # failing that, a Mac ran Sandbox jobs in a row with ts in [t - 240, t + 60]
SBX_GAP_S = 300  # rows further apart than this are not compared (the Mac was off or not logging)


def _pearson(a, b):
    n = len(a)
    if n < 3:
        return 0.0
    ma, mb = sum(a) / n, sum(b) / n
    sa = sum((x - ma) ** 2 for x in a) ** 0.5
    sb = sum((y - mb) ** 2 for y in b) ** 0.5
    if not sa or not sb:
        return 0.0
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / (sa * sb)


def score(jobs, minutes):
    """(hit share, correlation) of one connection's jobs [(ts, tokens)] against one Mac's power rows [(ts, tokens_delta)],
    both sorted by ts. A hit is a job whose row shows tokens; a job with no row (Mac off or not logging) is a miss."""
    import bisect
    keys = [m[0] for m in minutes]
    put = {}
    hits = 0
    for t, tokens in jobs:
        i = bisect.bisect_left(keys, t - SLACK_BEFORE_S)
        if i < len(minutes) and minutes[i][0] <= t + SLACK_AFTER_S:
            put[i] = put.get(i, 0) + (tokens or 0)
            hits += 1 if (minutes[i][1] or 0) > 0 else 0
    lo = bisect.bisect_left(keys, jobs[0][0] - 60)
    hi = bisect.bisect_right(keys, jobs[-1][0] + SLACK_AFTER_S)
    a = [put.get(i, 0) for i in range(lo, hi)]
    b = [minutes[i][1] or 0 for i in range(lo, hi)]
    return hits / len(jobs), _pearson(a, b)


def decide(scores):
    """The owning machine from {machine: (hit share, correlation)}, or None when no machine clearly wins."""
    if not scores:
        return None
    by_hit = sorted(scores.items(), key=lambda kv: -kv[1][0])
    best, second = by_hit[0], (by_hit[1] if len(by_hit) > 1 else None)
    if best[1][0] >= HIT_MIN and (second is None or best[1][0] - second[1][0] >= HIT_MARGIN):
        return best[0]
    likely = sorted(((m, s) for m, s in scores.items() if s[0] >= HIT_MIN), key=lambda kv: -kv[1][1])
    others = [s[1] for m, s in scores.items() if likely and m != likely[0][0]]
    if likely and likely[0][1][1] >= R_MIN and all(likely[0][1][1] - r >= R_MARGIN for r in others):
        return likely[0][0]
    return None


def sandbox_owner(t, drops, busy):
    """The Mac that earned a Sandbox payment at t, or None. drops / busy: {Mac: sorted row ts where its Sandbox job count
    fell / was above zero}."""
    import bisect

    def hits(marks, a, b):
        return [m for m, rows in marks.items() if bisect.bisect_left(rows, a) < len(rows) and rows[bisect.bisect_left(rows, a)] <= b]
    for got in (hits(drops, t - SBX_DROP[0], t + SBX_DROP[1]), hits(busy, t - SBX_BUSY[0], t + SBX_BUSY[1])):
        if got:
            return got[0] if len(got) == 1 else None
    return None


def exact_owner(db, job_id):
    """The one Mac whose Sandbox agent logged the attempt id in a Sandbox payment's job_id, or None (not logged, no id, or two
    Macs claim it)."""
    if not isinstance(job_id, str) or not job_id.startswith("sandbox:sbx_"):
        return None
    rows = db.execute("SELECT DISTINCT machine_id FROM sandbox_attempts WHERE attempt_id = ?",
                      (job_id[len("sandbox:sbx_"):].lower(),)).fetchall()
    return rows[0][0] if len(rows) == 1 else None


def attribute_sandbox(db, lo=None, hi=None, pause=None):
    """Set owner_machine (and owner_method) on every Sandbox payment in [lo, hi] (all when lo is None), a UTC day at a time:
    exactly when a Mac's agent log names the run, else by timing. Also the backfill for payments already in the ledger.
    Returns how many were placed on a Mac."""
    win = "" if lo is None else " AND ts BETWEEN ? AND ?"
    args = () if lo is None else (lo, hi)
    days = [r[0] for r in db.execute("SELECT DISTINCT ts / 86400 FROM earnings WHERE kind = 'sandbox'" + win + " ORDER BY 1",
                                     args)]
    placed = 0
    for day in days:
        if pause is not None:
            pause()
        a, b = day * 86400, day * 86400 + 86399
        pays = db.execute("SELECT ledger_id, ts, job_id FROM earnings WHERE kind = 'sandbox' AND ts BETWEEN ? AND ?" + win,
                          (a, b, *args)).fetchall()
        drops, busy, last = {}, {}, {}
        for mid, ts, jobs in db.execute("SELECT machine_id, ts, COALESCE(sandbox_jobs, 0) FROM power_minutes"
                                        " WHERE ts BETWEEN ? AND ? ORDER BY machine_id, ts",
                                        (a - SBX_BUSY[0] - SBX_GAP_S, b + SBX_DROP[1])):
            prev = last.get(mid)
            if prev is not None and ts - prev[0] <= SBX_GAP_S and jobs < prev[1]:
                drops.setdefault(mid, []).append(ts)
            if jobs > 0:
                busy.setdefault(mid, []).append(ts)
            last[mid] = (ts, jobs)
        for lid, ts, jid in pays:
            owner = exact_owner(db, jid)
            method = EXACT
            if owner is None:
                owner, method = sandbox_owner(ts, drops, busy), TIMING
            db.execute("UPDATE earnings SET owner_machine = ?, owner_method = ? WHERE ledger_id = ?",
                       (owner, method if owner else None, lid))
            placed += owner is not None
        db.commit()
    return placed


def attribute(db, lo=None, hi=None, pause=None):
    """Set earnings.owner_machine for every provider connection with an entry in [lo, hi] (all of them when lo is None),
    for the Sandbox payments in that window, and for base rewards whose Darkbloom machine id a power log has named. Returns
    the number of connections decided. `pause` (optional) is called between connections and Sandbox days, with everything
    so far committed, so a caller can let go of its lock for a moment."""
    attribute_sandbox(db, lo, hi, pause)
    win = "" if lo is None else " AND ts BETWEEN ? AND ?"
    args = () if lo is None else (lo, hi)
    # Base rewards: one cheap statement over all of them, so a Mac's first power upload also claims its older rewards.
    db.execute("UPDATE earnings SET owner_machine = (SELECT d.machine_id FROM dbk_machines d"
               " WHERE earnings.provider_key = 'machine:' || d.dbk_id) WHERE provider_key LIKE 'machine:%'")
    pids = [r[0] for r in db.execute("SELECT DISTINCT provider_id FROM earnings WHERE provider_id IS NOT NULL" + win, args)]
    machines = [r[0] for r in db.execute("SELECT DISTINCT machine_id FROM power_minutes")]
    decided = 0
    db.commit()
    for pid in pids:
        if pause is not None:
            pause()
        jobs = db.execute("SELECT ts, completion_tokens FROM earnings WHERE provider_id = ? AND completion_tokens > 0"
                          " ORDER BY ts", (pid,)).fetchall()
        owner = None
        if jobs:
            scores = {}
            for mid in machines:
                minutes = db.execute("SELECT ts, tokens_delta FROM power_minutes WHERE machine_id = ? AND ts BETWEEN ? AND ?"
                                     " ORDER BY ts", (mid, jobs[0][0] - 120, jobs[-1][0] + 120)).fetchall()
                if minutes:
                    scores[mid] = score(jobs, minutes)
            owner = decide(scores)
        db.execute("UPDATE earnings SET owner_machine = ? WHERE provider_id = ?", (owner, pid))
        db.commit()
        decided += owner is not None
    db.commit()
    return decided
