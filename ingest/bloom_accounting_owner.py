"""Which machine earned each Darkbloom entry (stdlib only).

The account-earnings archive is account-wide: every Mac uploads the same entries, so the uploader (earnings.source_machine)
says nothing about who served them. Two things in the data do:

- A base reward's provider_key is "machine:<Darkbloom machine id>", and each Mac's power log carries its own Darkbloom
  machine id per minute (power CSV column machine_id), kept in dbk_machines.
- A paid job carries provider_id, the coordinator's id for one provider connection (new on each daemon restart; nothing on
  the Mac records it). A connection's jobs land in minutes when its Mac was generating tokens, so each provider_id is
  matched to the Mac whose busy minutes hold its jobs: hit share first, then the per-minute token correlation when two
  Macs were busy at the same times. No clear winner leaves owner_machine NULL, and the queries fall back to the uploader.

Sandbox entries carry neither id and stay on the uploader."""

SLACK_BEFORE_S = 5  # a power row's ts ends its interval; a job finishing at t sits in the row with ts in [t - 5, t + 70]
SLACK_AFTER_S = 70
HIT_MIN = 0.9  # the owner had tokens in at least this share of the connection's job minutes
HIT_MARGIN = 0.25  # and this much more than the runner-up, or else
R_MIN = 0.3  # the per-minute token correlation decides: at least this
R_MARGIN = 0.2  # and this much above the runner-up's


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


def attribute(db, lo=None, hi=None, pause=None):
    """Set earnings.owner_machine for every provider connection with an entry in [lo, hi] (all of them when lo is None),
    and for base rewards whose Darkbloom machine id a power log has named. Returns the number of connections decided.
    `pause` (optional) is called between connections, with everything so far committed, so a caller can let go of its
    lock for a moment."""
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
