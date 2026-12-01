"""Local work: the owner's own work on a Mac (the minutes flagged other_work), by purpose, and the business-use figure it suggests.

An optional per-Mac log of intervals {"start", "end", "purpose": "business"|"personal", "label"} says what that work was for.
An other_work minute inside a business interval is business local work, inside a personal one personal, and with no interval
it is unclassified; the per-Mac setting "untagged_local_work" (unclassified | business | personal) says how unclassified minutes
count. Where intervals of both purposes cover a minute, personal wins. Nothing here changes a stored business-use figure: the
suggestion is shown, and the owner saves it. Bookkeeping, not tax advice."""
import bisect
import datetime as dt
import json


PURPOSES = ("business", "personal")
UNTAGGED = ("unclassified", "business", "personal")
MAX_LABEL = 80
KINDS = ("darkbloom", "sandbox", "local_business", "local_personal", "local_unclassified", "idle")
CPA_NOTE = ("The share of a Mac's depreciation that is other business use (business local work) belongs on that other "
            "business's return, not on the Darkbloom return. Confirm with your CPA.")

DDL = ("CREATE TABLE IF NOT EXISTS local_work (machine_id TEXT NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL,"
       " purpose TEXT NOT NULL, label TEXT, PRIMARY KEY (machine_id, start, end))",)


def parse_line(line):
    """One log line -> (start, end, purpose, label), or None when it is not a well-formed interval (epoch seconds, 0 < start < end)."""
    try:
        r = json.loads(line)
        start, end, purpose = r["start"], r["end"], r["purpose"]
    except (ValueError, KeyError, TypeError):
        return None
    if purpose not in PURPOSES or any(isinstance(v, bool) or not isinstance(v, (int, float)) or v != v for v in (start, end)):
        return None
    if not 0 < start < end < 1e11:
        return None
    label = r.get("label")
    label = label.strip()[:MAX_LABEL] if isinstance(label, str) and label.strip() else None
    return (int(start), int(end) if end == int(end) else int(end) + 1, purpose, label)


def store(db, machine_id, payload):
    """Log lines -> local_work for one Mac (the same start and end again replaces that interval). Returns (stored, bad)."""
    for ddl in DDL:
        db.execute(ddl)
    stored = bad = 0
    for ln in payload.splitlines():
        if not ln.strip():
            continue
        r = parse_line(ln)
        if r is None:
            bad += 1
            continue
        db.execute("INSERT OR REPLACE INTO local_work (machine_id, start, end, purpose, label) VALUES (?, ?, ?, ?, ?)", (machine_id, *r))
        stored += 1
    db.commit()
    return stored, bad


def _merged(spans):
    """Sorted, disjoint [(start, end)] covering the same seconds as spans."""
    out = []
    for s, e in sorted(spans):
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return out


class Cover:
    """Which purpose covers a minute for each Mac: personal over business."""

    def __init__(self, db):
        for ddl in DDL:
            db.execute(ddl)
        by = {}
        for mid, s, e, p in db.execute("SELECT machine_id, start, end, purpose FROM local_work"):
            by.setdefault(mid, {"business": [], "personal": []})[p].append((s, e))
        self.by = {m: {p: (lambda mg: ([x[0] for x in mg], [x[1] for x in mg]))(_merged(v)) for p, v in d.items()} for m, d in by.items()}

    def purpose(self, machine_id, ts):
        d = self.by.get(machine_id)
        if d:
            for p in ("personal", "business"):
                starts, ends = d[p]
                i = bisect.bisect_right(starts, ts) - 1
                if i >= 0 and ts < ends[i]:
                    return p
        return None


def _blank():
    return {"measured": 0, **{k: 0 for k in KINDS}}


def period_counts(db, lo, hi, untagged=None):
    """{machine_id: {"YYYY-MM": counts}} for the power minutes with lo <= ts < hi (epoch seconds, UTC months).

    counts: measured (minutes with a power reading) = darkbloom (paid GPU) + sandbox + local_business + local_personal +
    local_unclassified + idle. A local-work minute is one the sampler flagged other_work; the log decides its purpose, and
    `untagged` ({machine_id: "unclassified"|"business"|"personal"}) what a minute outside every interval counts as."""
    cover = Cover(db)
    untagged = untagged or {}
    out = {}
    for mid, ts, ok, tok, other, sbx in db.execute("SELECT machine_id, ts, power_ok, tokens_delta, other_work, sandbox_jobs"
                                                   " FROM power_minutes WHERE ts >= ? AND ts < ?", (lo, hi)):
        if not ok:
            continue
        if other:
            p = cover.purpose(mid, ts) or untagged.get(mid) or "unclassified"
            kind = "local_" + p
        else:
            kind = "sandbox" if (sbx or 0) > 0 else "darkbloom" if (tok or 0) > 0 else "idle"   # as bloom_accounting_report.minute_stream
        c = out.setdefault(mid, {}).setdefault(dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m"), _blank())
        c["measured"] += 1
        c[kind] += 1
    return out


def add_counts(a, b):
    return {k: a[k] + b[k] for k in a}


def suggest(c):
    """The suggested business use of one count dict, in basis points: {"darkbloom_bp", "other_business_bp", "total_bp"}, or None
    with no measured minutes. total = (darkbloom + sandbox + business local work) / measured, rounded down; darkbloom_bp is the
    paid part, other_business_bp the rest, so the two always add up to the total."""
    n = c["measured"]
    if not n:
        return None
    paid = c["darkbloom"] + c["sandbox"]
    total = (paid + c["local_business"]) * 10000 // n
    dbk = paid * 10000 // n
    return {"darkbloom_bp": dbk, "other_business_bp": total - dbk, "total_bp": total}


def usage_data(db, year, settings, names=None):
    """The /v1/accounting/usage figures for calendar `year`: per Mac, its 12 months and the year as counts, the suggested
    business use and what the machine record says now. A Mac with minutes but no machine record is listed too."""
    machines = {m["id"]: m for m in settings.get("machines") or [] if m.get("id")}
    untagged = {mid: m["untagged_local_work"] for mid, m in machines.items() if m.get("untagged_local_work") in UNTAGGED}
    lo = int(dt.datetime(year, 1, 1, tzinfo=dt.timezone.utc).timestamp())
    hi = int(dt.datetime(year + 1, 1, 1, tzinfo=dt.timezone.utc).timestamp())
    got = period_counts(db, lo, hi, untagged)
    out = []
    for mid in sorted(set(machines) | set(got)):
        months = got.get(mid, {})
        tot = _blank()
        for c in months.values():
            tot = add_counts(tot, c)
        m = machines.get(mid, {})
        out.append({"machine_id": mid, "name": (names or {}).get(mid) or m.get("display_name") or mid,
                    "untagged_local_work": untagged.get(mid, "unclassified"),
                    "months": {k: months[k] for k in sorted(months)}, "year": tot, "suggested": suggest(tot),
                    "current_bp": (m.get("business_use_bp") or {}).get(str(year))})
    return {"year": year, "machines": out, "note": CPA_NOTE}


def local_state(db, now, ids, today_lo, procs_by_id=None):
    """{machine_id: {"running", "kinds", "minutes_today", "hours_today"}} for the home page: running when the Mac's fresh live snapshot lists
    processes (procs_by_id has its id), else when its latest stored minute (under 30 minutes old) is other_work; minutes_today = other_work minutes since
    today_lo (epoch seconds, the UTC day start)."""
    out = {}
    for mid in ids:
        row = db.execute("SELECT ts, other_work FROM power_minutes WHERE machine_id = ? ORDER BY ts DESC LIMIT 1", (mid,)).fetchone()
        n = db.execute("SELECT COUNT(*) FROM power_minutes WHERE machine_id = ? AND ts >= ? AND power_ok AND other_work",
                       (mid, today_lo)).fetchone()[0]
        if procs_by_id is not None and mid in procs_by_id:   # a fresh live snapshot is newer than any stored minute
            procs = list(procs_by_id[mid] or [])
            live = bool(procs)
        else:
            procs = []
            live = bool(row and row[1] and now - row[0] <= 1800)
        out[mid] = {"running": live, "kinds": kinds(procs), "minutes_today": n, "hours_today": round(n / 60, 1)}
    return out


def kinds(procs):
    """Short, generic labels for the sampler's process names (ollama-worker.py -> Ollama, cpu>150%:name -> name), unique, in order."""
    out = []
    for p in procs or []:
        s = str(p)
        low = s.lower()
        if low.startswith("local-endpoint-client:"):
            k = "Local endpoint client (" + s.split(":", 1)[1] + ")"
        elif "ollama" in low:
            k = "Ollama"
        elif "mlx" in low:
            k = "MLX"
        elif low.startswith("cpu>"):
            k = "Heavy CPU (" + s.split(":", 1)[-1] + ")"
        else:
            k = s
        if k not in out:
            out.append(k)
    return out
