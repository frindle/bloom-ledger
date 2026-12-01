"""Local work: the owner's own work on a Mac (the minutes flagged other_work), by purpose, and the business-use figure it suggests.

An optional per-Mac log of intervals {"start", "end", "purpose": "business"|"personal", "label"} says what that work was for.
An other_work minute inside a business interval is business local work, inside a personal one personal, and with no interval
it is unclassified; the per-Mac setting "untagged_local_work" (unclassified | business | personal) says how unclassified minutes
count. Where intervals of both purposes cover a minute, personal wins. Nothing here changes a stored business-use figure: the
suggestion is shown, and the owner saves it. Bookkeeping, not tax advice."""
import bisect
import datetime as dt
import json
import statistics


PURPOSES = ("business", "personal")
UNTAGGED = ("unclassified", "business", "personal")
MAX_LABEL = 80
KINDS = ("darkbloom", "sandbox", "local_business", "local_personal", "local_unclassified", "idle")
CPA_NOTE = ("The share of a Mac's depreciation that is other business use (business local work) belongs on that other "
            "business's return, not on the Darkbloom return. Confirm with your CPA.")

# macOS's own background daemons. They run on their own schedule and are not the owner's work, whatever their CPU. A client that
# predates the sampler's system-process filter still logs them as cpu>150%:name, so the server skips them by name too.
SYSTEM_DAEMONS = frozenset({
    "fileproviderd", "corespotlightd", "mds", "mds_stores", "mdworker", "mdworker_shared", "photoanalysisd", "mediaanalysisd",
    "cloudd", "bird", "softwareupdated", "backupd", "spotlightknowledged", "XProtect", "syspolicyd", "trustd", "nsurlsessiond",
    "diskimagesiod", "revisiond", "accountsd", "photolibraryd", "suggestd", "knowledgeconstructiond", "searchpartyd",
    "com.apple.photomoments", "contactsd", "homed", "apsd", "coreduetd", "biomed", "triald", "ReportCrash", "spindump", "kernel_task",
})
SYSTEM_DAEMON_SUBSTRINGS = ("corespotlightd", "backupd", "XProtect", "mds", "mdworker", "softwareupdated", "photoanalysisd",
                            "mediaanalysisd", "spotlightknowledged")   # matched anywhere in the name (as before)
PROBLEM_MIN_HEAVY = 5       # serving minutes with heavy CPU in the last window before the problem rule can speak
PROBLEM_WINDOW_S = 900
BASELINE_DAYS = 7
BASELINE_MIN_MINUTES = 30   # serving minutes without heavy CPU needed to know this Mac's normal
PROBLEM_RATIO = 0.6         # tokens per active second below this share of normal = serving is measurably worse
MAX_NOT_WANTED = 20
HEAVY_PCT = 150             # a stored busy-process entry at or above this is "heavy CPU" for the problem rule
# Runaway macOS process: above RUNAWAY_CORE_PCT (one full core) for RUNAWAY_MIN_MINUTES, or RUNAWAY_VS_NORMAL times that process's
# own 7-day median on this Mac for as long. The client records a macOS process only from 50% CPU up, so the median is of those
# recorded minutes: it can only make the "versus normal" test stricter, never looser. A short Spotlight or sync burst stays quiet.
RUNAWAY_CORE_PCT = 100
RUNAWAY_VS_NORMAL = 5
RUNAWAY_MIN_MINUTES = 30
RUNAWAY_GAP_MINUTES = 3     # a run survives this many minutes missing from the record (a ps poll can miss a spike)
RUNAWAY_BASELINE_MIN = 20   # recorded minutes of a process needed to know its normal
RUNAWAY_ALERT_MINUTES = 120  # a note until it has lasted this long, then an alert
RUNAWAY_FRESH_S = 300


def is_system_daemon(name):
    name = (name or "").strip()
    return name in SYSTEM_DAEMONS or any(d in name for d in SYSTEM_DAEMON_SUBSTRINGS)


def split_proc(p):
    """A sampler process entry -> ("system" | "real", display name). sys=<cpu%>:x and known daemons logged as cpu>150%:x are system."""
    s = str(p)
    if s.startswith("sys="):
        return "system", s.split(":", 1)[-1]
    if s.startswith("cpu>") and is_system_daemon(s.split(":", 1)[-1]):
        return "system", s.split(":", 1)[-1]
    return "real", s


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
    return {"measured": 0, "unverified": 0, **{k: 0 for k in KINDS}}


def period_counts(db, lo, hi, untagged=None):
    """{machine_id: {"YYYY-MM": counts}} for the power minutes with lo <= ts < hi (epoch seconds, UTC months).

    counts: measured (minutes with a power reading) = darkbloom (paid GPU) + sandbox + local_business + local_personal +
    local_unclassified + idle. A local-work minute is one the sampler flagged other_work; the log decides its purpose, and
    `untagged` ({machine_id: "unclassified"|"business"|"personal"}) what a minute outside every interval counts as."""
    cover = Cover(db)
    untagged = untagged or {}
    out = {}
    for mid, ts, ok, tok, other, sbx, hp in db.execute("SELECT machine_id, ts, power_ok, tokens_delta, other_work, sandbox_jobs, heavy_procs"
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
        if other and hp is None:      # the row never said which process caused it (an old client): may include macOS work
            c["unverified"] += 1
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
    """{machine_id: {"running", "kinds", "minutes_today", "hours_today", "unverified_minutes_today"}} for the home page: running when
    the Mac's fresh live snapshot lists processes that are the owner's work (macOS system processes never are), else when its latest
    stored minute (under 30 minutes old) is other_work; minutes_today = other_work minutes since today_lo (epoch seconds, the UTC
    day start). unverified_minutes_today: those minutes whose row never said which process caused them (an old client), so they
    may include macOS work and be overstated."""
    out = {}
    for mid in ids:
        row = db.execute("SELECT ts, other_work FROM power_minutes WHERE machine_id = ? ORDER BY ts DESC LIMIT 1", (mid,)).fetchone()
        n, unv = db.execute("SELECT COUNT(*), COALESCE(SUM(heavy_procs IS NULL), 0) FROM power_minutes"
                            " WHERE machine_id = ? AND ts >= ? AND power_ok AND other_work", (mid, today_lo)).fetchone()
        if procs_by_id is not None and mid in procs_by_id:   # a fresh live snapshot is newer than any stored minute
            procs = [p for p in (procs_by_id[mid] or []) if split_proc(p)[0] == "real"]
            live = bool(procs)
        else:
            procs = []
            live = bool(row and row[1] and now - row[0] <= 1800)
        out[mid] = {"running": live, "kinds": kinds(procs), "minutes_today": n, "hours_today": round(n / 60, 1),
                    "unverified_minutes_today": int(unv)}
    return out


def _rate(r):
    """Tokens per active second of one minute row (interval_s, active_frac, tokens_delta), or None."""
    ivl, frac, tok = r
    if not ivl or not frac or frac < 0.2 or tok is None:
        return None
    return tok / (ivl * frac)


def parse_heavy(text):
    """A stored heavy_procs value -> [(kind, name, pct)]: kind "sys" (a macOS process, pct = its CPU %) or "cpu" (pct None)."""
    out = []
    for e in (text or "").split(";"):
        kind, _, rest = e.partition(":")
        if kind == "sys" and "=" in rest:
            name, _, pct = rest.rpartition("=")
            if pct.isdigit():
                out.append(("sys", name, int(pct)))
        elif kind == "cpu" and rest:
            out.append(("cpu", rest, None))
    return out


def _is_heavy(entries):
    return any(k == "cpu" or pct >= HEAVY_PCT for k, _n, pct in entries)


def problem_notice(db, now, mid):
    """The "slowing Darkbloom" rule: heavy non-Darkbloom CPU (macOS processes included) for at least PROBLEM_MIN_HEAVY serving
    minutes in the last PROBLEM_WINDOW_S, while that Mac's tokens per active second are below PROBLEM_RATIO of its own normal (the
    median of its serving minutes without heavy CPU over the last BASELINE_DAYS days, needing BASELINE_MIN_MINUTES of them).
    Tokens per active second is the signal because the ledger stores no failure counts and no per-request figures, only tokens and
    active share. With no baseline yet there is no notice (no guessing). Returns a string or None."""
    rows = db.execute("SELECT ts, interval_s, active_frac, tokens_delta, heavy_procs FROM power_minutes WHERE machine_id = ? AND ts > ?"
                      " AND power_ok AND dbk_state = 'serving'", (mid, now - BASELINE_DAYS * 86400)).fetchall()
    rr, base, names = [], [], set()
    for ts, ivl, frac, tok, hp in rows:
        entries = parse_heavy(hp)
        heavy = _is_heavy(entries)
        rate = _rate((ivl, frac, tok))
        if rate is None:
            continue
        if ts > now - PROBLEM_WINDOW_S:
            if heavy:
                rr.append(rate)
                names.update(n for _k, n, _p in entries)
        elif not heavy and hp is not None:
            base.append(rate)
    if len(rr) < PROBLEM_MIN_HEAVY or len(base) < BASELINE_MIN_MINUTES:
        return None
    normal, cur = statistics.median(base), statistics.median(rr)
    if normal <= 0 or cur >= PROBLEM_RATIO * normal:
        return None
    return ("Heavy CPU from " + ", ".join(sorted(names)[:3]) + " is slowing serving: about " + str(round(100 * (1 - cur / normal)))
            + "% fewer tokens per second than this Mac's normal. Wait for it to finish, or quit it if it is not needed.")


def runaways(db, now, mid):
    """macOS processes that look runaway on one Mac: [{"name", "cores", "minutes", "level": "note"|"alert"}]. A process is runaway
    when its recorded CPU stays above RUNAWAY_CORE_PCT, or above RUNAWAY_VS_NORMAL times its own 7-day median here, for
    RUNAWAY_MIN_MINUTES up to now (gaps of up to RUNAWAY_GAP_MINUTES allowed). Needs a recorded minute in the last RUNAWAY_FRESH_S."""
    per = {}    # name -> {minute index: pct}
    for ts, hp in db.execute("SELECT ts, heavy_procs FROM power_minutes WHERE machine_id = ? AND ts > ? AND power_ok"
                             " AND heavy_procs LIKE '%sys:%'", (mid, now - BASELINE_DAYS * 86400)):
        for k, n, pct in parse_heavy(hp):
            if k == "sys":
                per.setdefault(n, {})[ts // 60] = pct
    out = []
    now_m = int(now) // 60
    for name, mins in per.items():
        if max(mins) * 60 < now - RUNAWAY_FRESH_S:
            continue
        old = [p for m, p in mins.items() if m < now_m - RUNAWAY_MIN_MINUTES]
        limit = RUNAWAY_CORE_PCT
        if len(old) >= RUNAWAY_BASELINE_MIN:
            limit = min(limit, RUNAWAY_VS_NORMAL * statistics.median(old))
            limit = max(limit, 1)
        run = [m for m in sorted(mins, reverse=True) if mins[m] >= limit]
        # walk back from the newest qualifying minute, allowing short gaps
        if not run:
            continue
        cur, hit = run[0], [mins[run[0]]]
        for m in run[1:]:
            if cur - m - 1 > RUNAWAY_GAP_MINUTES:
                break
            cur = m
            hit.append(mins[m])
        length = run[0] - cur + 1
        if length >= RUNAWAY_MIN_MINUTES:
            out.append({"name": name, "cores": round(sum(hit) / len(hit) / 100, 1), "minutes": length,
                        "level": "alert" if length >= RUNAWAY_ALERT_MINUTES else "note"})
    return sorted(out, key=lambda r: r["name"])


def runaway_text(r):
    return (r["name"] + " has used about " + str(r["cores"]) + " cores for " + str(r["minutes"]) + " min: runaway? Check Activity "
            "Monitor (or run sample on it); if it does not settle, restart the Mac or sign out and back in. It does not count as local work.")


def clean_not_wanted(v):
    """A per-Mac not-wanted list (list or comma/newline text) -> unique non-empty names, each at most 60 characters, at most MAX_NOT_WANTED."""
    if isinstance(v, str):
        v = v.replace("\n", ",").split(",")
    out = []
    for x in v if isinstance(v, list) else []:
        x = x.strip() if isinstance(x, str) else ""
        if x and len(x) <= 60 and x.lower() not in [o.lower() for o in out]:
            out.append(x)
    return out[:MAX_NOT_WANTED]


def not_wanted_notice(procs, listed):
    """The "not wanted" rule: any live process whose name contains an entry of the Mac's not-wanted list (case-insensitive).
    Only processes the sampler reports can match: heavy ones, local model tools and local-endpoint clients."""
    hits = []
    for p in procs or []:
        raw = str(p).split(":", 1)[-1] if str(p).startswith(("cpu>", "sys=", "local-endpoint-client:")) else str(p)
        for w in listed or []:
            if w.lower() in raw.lower() and raw not in hits:
                hits.append(raw)
    if not hits:
        return None
    return ", ".join(hits[:3]) + " is running while this Mac is serving, and it is on this Mac's not-wanted list. Quit it, or change the list in Settings."


def notices(db, now, mid, serving, live_procs, listed):
    """Notices for a Mac's row: [{"kind": "runaway" | "problem" | "not_wanted", "text"}]. problem and not_wanted need the Mac to be serving now; runaway does not."""
    out = [{"kind": "runaway", "level": r["level"], "text": runaway_text(r)} for r in runaways(db, now, mid)]   # serving or not
    if not serving:
        return out
    t = not_wanted_notice(live_procs, listed)
    if t:
        out.append({"kind": "not_wanted", "text": t})
    t = problem_notice(db, now, mid)
    if t:
        out.append({"kind": "problem", "text": t})
    return out


def kinds(procs):
    """Short, generic labels for the sampler's process names (ollama-worker.py -> Ollama, cpu>150%:name -> name), unique, in order."""
    out = []
    for p in procs or []:
        if split_proc(p)[0] == "system":
            continue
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
