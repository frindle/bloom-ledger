"""The Autopilot change journal: what Darkbloom's own Autopilot changed on each Mac, and whether it earned anything.

Darkbloom (not the ledger, not BloomGauge) decides which models a Mac loads once the Mac is enrolled in Autopilot. The ledger
only watches. On every status post record() compares the Mac's `darkbloom.autopilot` block with the one it kept last time and
writes one row per change:

- phase:      the Autopilot phase changed (off, waiting, shadow, active, transitioning, recovering, paused).
- operation:  one Autopilot operation, from its start to its end. A repeated post of the same operation updates its row: it is
              told apart by the operation's own id, else by (kind, started time).
- restart:    the provider restarted (its start time changed): a residency row with reason "restart" that unloads what was loaded
              before, so no earlier load is counted as resident past the restart. It has no verdict.
- residency:  the Mac's resident models changed while Autopilot was in control and no open operation was seen, so it happened
              between two posts. A change seen with an operation that is not finished yet is added to that operation's row.

Rows are kept 400 days. The earnings check is worked out when the journal is read, never stored, because its windows keep
moving. Money is integer micro-USD. Per-model earnings come from the same ledger rows as /v1/earnings/machines: which Mac earned
a paid job is matched by the ledger, not reported, so every earnings figure is an estimate and never an exact one. When the
ledger cannot say, the verdict is "unknown" or "pending", never "earned". Read only toward Darkbloom.

Times: a change is stamped with the Mac's own clock (the post's `sent_at`, kept between the previous post and the arrival), not
the arrival time. A post whose `sent_at` is not after the last accepted one is ignored (a late or repeated post). When more than
UNCERTAIN_GAP_S passed since the previous post, or the Mac's clock is not believable, the change happened somewhere inside the
gap: the row is marked `uncertain` and its verdict is "unknown"."""
import bisect
import datetime as dt
import json
import sqlite3

import bloom_advice as ADV
import bloom_network as NET

KEEP_S = 400 * 86400
PRUNE_EVERY_S = 3600
MAX_ROWS = 200
MAX_MODELS = 16
MAX_BOOTS = 16                       # earlier boots kept per Mac, to tell a late post of an old boot from a restart
DAY_S = 86400
SHORT_H, LONG_H = 6, 24              # the two windows around a change
UNCERTAIN_GAP_S = 300                # more than this between two posts: when a change in between happened is not known
CLOCK_SKEW_S = 600                   # a post time this far ahead of its arrival is not believed
LATE_S = 3600                        # nor one this far behind it (a retried post is a few minutes late, not an hour)
OP_DROP_GRACE_S = 180                # an operation with no id and no start time may drop out of a post this long without being over
ACTIVE_PHASES = ("active", "transitioning", "recovering")   # Autopilot is in control: a residency change may be its doing
UP_STATES = ("serving", "idle", "loading")                  # the provider is writing its state file
OK_RESULTS = ("succeeded", "success", "ok", "done", "completed", "complete", "loaded", "unloaded")
BAD_RESULTS = ("failed", "failure", "error", "cancelled", "canceled", "refused", "rejected", "stalled", "timeout",
               "transition_stalled", "expired", "busy", "provider_busy")
VERDICTS = ("earned", "nothing yet", "too early", "unknown")
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS autopilot_journal (id INTEGER PRIMARY KEY AUTOINCREMENT, machine_id TEXT NOT NULL, at REAL NOT NULL,"
    " kind TEXT NOT NULL, op_key TEXT, op_kind TEXT, reason TEXT, phase_from TEXT, phase_to TEXT,"
    " from_models TEXT NOT NULL DEFAULT '[]', to_models TEXT NOT NULL DEFAULT '[]', loaded TEXT NOT NULL DEFAULT '[]',"
    " unloaded TEXT NOT NULL DEFAULT '[]', result TEXT, started_at REAL, finished_at REAL, uncertain INTEGER NOT NULL DEFAULT 0,"
    " was TEXT)",
    "CREATE UNIQUE INDEX IF NOT EXISTS autopilot_journal_op ON autopilot_journal (machine_id, op_key)",
    "CREATE INDEX IF NOT EXISTS autopilot_journal_mac ON autopilot_journal (machine_id, at)",
    "CREATE TABLE IF NOT EXISTS autopilot_last (machine_id TEXT PRIMARY KEY, seen_at REAL NOT NULL, phase TEXT, resident TEXT NOT NULL,"
    " boot TEXT, op_key TEXT, pruned_at REAL, sent_at REAL, gone_at REAL, boots TEXT)",
)
MIGRATIONS = (   # columns a table made by an earlier version lacks: (table, column, the whole statement that adds it)
    ("autopilot_journal", "uncertain", "ALTER TABLE autopilot_journal ADD COLUMN uncertain INTEGER NOT NULL DEFAULT 0"),
    # was: the resident list before the post that first saw an operation (JSON, NULL = not known)
    ("autopilot_journal", "was", "ALTER TABLE autopilot_journal ADD COLUMN was TEXT"),
    ("autopilot_last", "sent_at", "ALTER TABLE autopilot_last ADD COLUMN sent_at REAL"),
    ("autopilot_last", "gone_at", "ALTER TABLE autopilot_last ADD COLUMN gone_at REAL"),
    # boots: the boots this Mac's provider had before the latest one (JSON list, newest last)
    ("autopilot_last", "boots", "ALTER TABLE autopilot_last ADD COLUMN boots TEXT"),
)
_HAVE = {"autopilot_journal": "PRAGMA table_info(autopilot_journal)", "autopilot_last": "PRAGMA table_info(autopilot_last)"}
COLS = ("id", "machine_id", "at", "kind", "op_key", "op_kind", "reason", "phase_from", "phase_to", "from_models", "to_models",
        "loaded", "unloaded", "result", "started_at", "finished_at", "uncertain", "was")
# the column list of COLS as whole literal statements (a test keeps them equal to COLS)
SELECT_ROWS_BY_ID = ("SELECT id, machine_id, at, kind, op_key, op_kind, reason, phase_from, phase_to, from_models, to_models,"
                     " loaded, unloaded, result, started_at, finished_at, uncertain, was FROM autopilot_journal ORDER BY id")
SELECT_ROWS_RECENT = ("SELECT id, machine_id, at, kind, op_key, op_kind, reason, phase_from, phase_to, from_models, to_models,"
                      " loaded, unloaded, result, started_at, finished_at, uncertain, was FROM autopilot_journal"
                      " WHERE machine_id = ? AND at >= ? ORDER BY at DESC, id DESC LIMIT ?")


def _ready(db):
    for s in SCHEMA:
        db.execute(s)
    have = {t: {r[1] for r in db.execute(q)} for t, q in _HAVE.items()}
    for table, col, stmt in MIGRATIONS:
        if col not in have[table]:
            db.execute(stmt)


ready = _ready   # for the server, which makes the tables on the shared connection before a read-only connection reads them


def _strs(v):
    return [m for m in v[:MAX_MODELS] if isinstance(m, str) and m] if isinstance(v, list) else []


def _epoch(v):
    """Epoch seconds from the UTC ISO text the client sends ("2027-01-15T08:00:00Z"), or None."""
    if not isinstance(v, str) or len(v.strip()) < 19:
        return None
    try:
        return dt.datetime.strptime(v.strip()[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc).timestamp()
    except ValueError:
        return None


def _j(v):
    return json.dumps(v, separators=(",", ":"))


def _load(v):
    try:
        out = json.loads(v) if v else []
    except ValueError:
        out = []
    return out if isinstance(out, list) else []


def _load_res(v):
    """The resident list kept last time, or None when none was known ("null")."""
    try:
        out = json.loads(v) if v else None
    except ValueError:
        out = None
    return out if isinstance(out, list) else None


def is_success(result):
    return isinstance(result, str) and result.strip().lower() in OK_RESULTS


def is_failure(result):
    return isinstance(result, str) and result.strip().lower() in BAD_RESULTS


def _op_key(op, started, kind, last_key):
    """The key that tells one operation from the next: its own id, else (kind, started time). With neither, the key the last
    post used while the same kind of operation is still there, else a new key from this post's time."""
    if op.get("id"):
        return "id:" + op["id"]
    if started is not None:
        return "at:%s|%d" % (kind or "", int(started))
    prefix = "seen:%s|" % (kind or "")
    return last_key if last_key and last_key.startswith(prefix) else None


def record(db, machine_id, snap, now):
    """Fold one status post into the journal. Does nothing for a post without an Autopilot block, from a provider that is not
    writing its state file (its Autopilot figures would be old) or that is not newer than the last one taken. Never raises for a
    malformed block."""
    dbk = (snap or {}).get("darkbloom") if isinstance(snap, dict) else None
    ap = dbk.get("autopilot") if isinstance(dbk, dict) else None
    if not isinstance(ap, dict) or dbk.get("state") not in UP_STATES:
        return
    _ready(db)
    phase = ap.get("phase") if isinstance(ap.get("phase"), str) and ap.get("phase") else None
    if phase is None and ap.get("enrolled") is None:   # an older client, or a Darkbloom with no Autopilot state: nothing to journal
        return
    # None: the post did not carry the resident list (autopilot_state or its resident_models missing). That is unknown, not
    # "nothing is loaded": the last known list stays and no change is written.
    resident = sorted(set(_strs(ap.get("resident")))) if isinstance(ap.get("resident"), list) else None
    boot = dbk.get("started_at") if isinstance(dbk.get("started_at"), str) else None
    last = db.execute("SELECT phase, resident, boot, op_key, pruned_at, sent_at, seen_at, gone_at, boots FROM autopilot_last"
                      " WHERE machine_id = ?", (machine_id,)).fetchone()
    last_phase, last_res, last_boot, last_key, pruned, last_sent, last_seen, gone_at = (
        (last[0], _load_res(last[1]), last[2], last[3], last[4], last[5], last[6], last[7]) if last else (None,) * 8)
    old_boots = [b for b in _load(last[8]) if isinstance(b, str)] if last else []
    sent = _epoch(snap.get("sent_at"))
    if sent is not None and last_sent is not None and sent <= last_sent and last_sent - sent < LATE_S:
        return   # a late or repeated post: an older picture than the one already taken
    if boot is not None and last_boot is not None and boot != last_boot and boot in old_boots:
        return   # a late or replayed post of an earlier boot: a provider's start time never comes back, so this is no restart
    prev = last_sent if last_sent is not None else last_seen
    # The gap is measured from the earlier of the previous post's two clocks: a Mac clock that ran ahead then could not hide
    # real silence (a fast clock of 300 s and a gap of 480 s must not read as 180 s).
    prev_gap = min(last_sent, last_seen) if last_sent is not None and last_seen is not None else prev
    skewed = sent is not None and not now - LATE_S <= sent <= now + CLOCK_SKEW_S   # a clock that cannot be believed
    t = now if sent is None or skewed else min(sent, now)
    if prev is not None:
        t = max(t, prev)   # never before the previous post
    uncertain = skewed or (prev_gap is not None and t - prev_gap > UNCERTAIN_GAP_S)
    try:
        if phase and phase != last_phase and not (last_phase is None and phase == "off"):
            db.execute("INSERT INTO autopilot_journal (machine_id, at, kind, phase_from, phase_to) VALUES (?,?,?,?,?)",
                       (machine_id, t, "phase", last_phase, phase))
        op = ap.get("operation") if isinstance(ap.get("operation"), dict) else None
        key = closed = held = None
        closing = t
        keep, gone_next = None, None
        restarted = bool(last and boot is not None and last_boot is not None and boot != last_boot and last_res != [])
        if op:
            kind = op.get("kind") if isinstance(op.get("kind"), str) else None
            started = _epoch(op.get("started_at"))
            key = _op_key(op, started, kind, last_key) or "seen:%s|%d" % (kind or "", int(t))
            keep = key
            closed = last_key if last_key and last_key != key else None
        elif last_key:
            if last_key.startswith("seen:"):   # no id, no start time: it may only have dropped out of this one post
                gone_next = gone_at if gone_at is not None else t
                if t - gone_next < OP_DROP_GRACE_S:
                    keep = held = last_key
                else:
                    closed, closing, gone_next = last_key, gone_next, None
            else:
                closed = last_key
        if restarted:
            # the provider restarted: whatever it had loaded is gone. Without this row a model loaded before the restart would look
            # resident until now, and a later reload of it would credit the old load. The old list may not be known: the row then
            # ends every earlier residency all the same. The row goes in before this post's operation row, so every row written
            # before it is an earlier boot's, and it is stamped when the new boot began (inside the gap since the previous post),
            # not when the post got here; a boot time that cannot be read puts it at the previous post and the gap is uncertain.
            born = _epoch(boot)
            at_r = min(max(born, prev), t) if born is not None and prev is not None else prev if prev is not None else t
            db.execute("INSERT INTO autopilot_journal (machine_id, at, kind, reason, unloaded, uncertain) VALUES (?,?,?,?,?,?)",
                       (machine_id, at_r, "residency", "restart", _j(sorted(last_res or [])), 1 if uncertain or born is None else 0))
            if closed:   # an operation still open from the old boot ended with it, at the last post that saw it
                closing = min(closing, prev) if prev is not None else closing
        # an operation row takes a residency change only while it was open before this post (or is new in it)
        open_before = {}
        for k in {key, last_key} - {None}:
            row = db.execute("SELECT finished_at FROM autopilot_journal WHERE machine_id = ? AND op_key = ?", (machine_id, k)).fetchone()
            open_before[k] = row is None or row[0] is None
        if op:
            _upsert_op(db, machine_id, op, key, t, last_res if boot in (None, last_boot) else None)
        if closed:   # the operation is gone: it ended since the last post and the post did not show its end
            db.execute("UPDATE autopilot_journal SET uncertain = CASE WHEN finished_at IS NULL AND ? THEN 1 ELSE uncertain END,"
                       " finished_at = COALESCE(finished_at, ?) WHERE machine_id = ? AND op_key = ?",
                       (1 if uncertain else 0, closing, machine_id, closed))
        if resident is not None and last_res is not None and boot in (None, last_boot) and set(resident) != set(last_res) and (
                ap.get("active") is True or phase in ACTIVE_PHASES or last_phase in ACTIVE_PHASES):
            loaded, unloaded = sorted(set(resident) - set(last_res)), sorted(set(last_res) - set(resident))
            target = key or closed or held
            row = db.execute("SELECT loaded, unloaded FROM autopilot_journal WHERE machine_id = ? AND op_key = ?",
                             (machine_id, target)).fetchone() if target and open_before.get(target) else None
            if row:   # an unfinished operation was seen with the change: the change belongs to its row
                db.execute("UPDATE autopilot_journal SET loaded = ?, unloaded = ? WHERE machine_id = ? AND op_key = ?",
                           (_j(sorted(set(_load(row[0])) | set(loaded))), _j(sorted(set(_load(row[1])) | set(unloaded))), machine_id, target))
            else:
                db.execute("INSERT INTO autopilot_journal (machine_id, at, kind, loaded, unloaded, uncertain) VALUES (?,?,?,?,?,?)",
                           (machine_id, t, "residency", _j(loaded), _j(unloaded), 1 if uncertain else 0))
        if pruned is None or now - pruned >= PRUNE_EVERY_S:
            db.execute("DELETE FROM autopilot_journal WHERE machine_id = ? AND at < ?", (machine_id, now - KEEP_S))
            pruned = now
        # a post with no start time keeps the boot known before it: the next real restart is still seen as one
        now_boot = boot if boot is not None else last_boot
        boots = ([b for b in old_boots if b != now_boot] + ([last_boot] if last_boot not in (None, now_boot) else []))[-MAX_BOOTS:]
        db.execute("INSERT INTO autopilot_last (machine_id, seen_at, phase, resident, boot, op_key, pruned_at, sent_at, gone_at, boots)"
                   " VALUES (?,?,?,?,?,?,?,?,?,?)"
                   " ON CONFLICT(machine_id) DO UPDATE SET seen_at = excluded.seen_at, phase = excluded.phase,"
                   " resident = excluded.resident, boot = excluded.boot, op_key = excluded.op_key, pruned_at = excluded.pruned_at,"
                   " sent_at = excluded.sent_at, gone_at = excluded.gone_at, boots = excluded.boots",
                   (machine_id, now, phase or last_phase, _j(resident if resident is not None else last_res if boot in (None, last_boot) else None), now_boot, keep, pruned,
                    last_sent if sent is None or skewed else sent, gone_next, _j(boots)))
        db.commit()
    except Exception:
        db.rollback()
        raise


def _upsert_op(db, machine_id, op, key, t, was=None):
    """Insert the operation's row, or update it when an earlier post already had it."""
    kind = op.get("kind") if isinstance(op.get("kind"), str) else None
    started, finished = _epoch(op.get("started_at")), _epoch(op.get("finished_at"))
    result = op.get("result") if isinstance(op.get("result"), str) else None
    reason = op.get("reason") if isinstance(op.get("reason"), str) else None
    frm, to = _strs(op.get("from")), _strs(op.get("to"))
    if db.execute("SELECT 1 FROM autopilot_journal WHERE machine_id = ? AND op_key = ?", (machine_id, key)).fetchone():
        db.execute("UPDATE autopilot_journal SET op_kind = COALESCE(?, op_kind), reason = COALESCE(?, reason),"
                   " from_models = CASE WHEN ? != '[]' THEN ? ELSE from_models END,"
                   " to_models = CASE WHEN ? != '[]' THEN ? ELSE to_models END, result = COALESCE(?, result),"
                   " started_at = COALESCE(started_at, ?), finished_at = COALESCE(?, finished_at)"
                   " WHERE machine_id = ? AND op_key = ?",
                   (kind, reason, _j(frm), _j(frm), _j(to), _j(to), result, started, finished, machine_id, key))
    else:
        db.execute("INSERT INTO autopilot_journal (machine_id, at, kind, op_key, op_kind, reason, from_models, to_models, result,"
                   " started_at, finished_at, was) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                   (machine_id, started if started is not None else t, "operation", key, kind, reason, _j(frm), _j(to), result,
                    started, finished, None if was is None else _j(sorted(was))))


# ---- reading --------------------------------------------------------------------------------------------------------------

def _row(r):
    d = dict(zip(COLS, r))
    for k in ("from_models", "to_models", "loaded", "unloaded"):
        d[k] = _load(d[k])
    d["uncertain"] = bool(d.get("uncertain"))
    d["was"] = _load_res(d.get("was"))
    return d


def change_of(row):
    """(when, new, old) for one journal row: when the change took effect (None when it has not, or never will), the models it
    loaded and the models it unloaded. A residency row carries what was seen. An operation uses what was seen when it saw
    anything, else its own target and victims once it succeeded; one that failed changed nothing."""
    if row["kind"] == "residency":
        return row["at"], row["loaded"], row["unloaded"]
    if row["kind"] != "operation" or is_failure(row["result"]):
        return None, [], []
    ok = is_success(row["result"])
    new = row["loaded"] or ([m for m in row["to_models"] if m not in (row.get("was") or ())] if ok else [])
    old = row["unloaded"] or (row["from_models"] if ok else [])
    seen = bool(row["loaded"] or row["unloaded"])
    when = row["finished_at"] if row["finished_at"] is not None else (row["started_at"] if ok or seen else None)
    return when, new, old


def is_restart(row):
    """A residency row written because the provider restarted (a new boot): everything it had loaded is gone."""
    return row["kind"] == "residency" and row.get("reason") == "restart"


def _window_sums(db, mid, specs):
    """{position: inference micro-USD this Mac earned in [lo, hi)} for specs [(lo, hi)], in one query. Base and
    Sandbox pay do not depend on the model, so they are left out. A Mac's earnings are the rows the ledger matched to it (the
    owner, else the uploader)."""
    out = {}
    specs = [(i,) + s for i, s in enumerate(specs) if s[1] > s[0]]
    if not specs:
        return out
    for k, v in db.execute(
            "WITH w(k, lo, hi) AS MATERIALIZED (SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]'), json_extract(value, '$[2]')"
            " FROM json_each(?)) SELECT w.k, COALESCE(SUM(e.micro_usd), 0)"
            " FROM w LEFT JOIN earnings e ON e.ts >= w.lo AND e.ts < w.hi AND COALESCE(e.owner_machine, e.source_machine) = ?"
            " AND COALESCE(e.kind, '') NOT IN ('base', 'sandbox') GROUP BY w.k", (json.dumps(specs), mid)):
        out[k] = v
    return out


def _piece_sums(db, mid, specs):
    """{position: (credited, unattributed)} micro-USD of one model in [lo, hi) for specs [(model, lo, hi)]. Credited counts only the
    rows the ledger says this Mac owns; a row with no owner that this Mac uploaded is only "unattributed" (it may be this Mac's, so
    a zero credit then is not a finding), and a row of another Mac counts for nothing."""
    out = {}
    specs = [(i,) + s for i, s in enumerate(specs) if s[2] > s[1]]
    if not specs:
        return out
    for k, cred, una in db.execute(
            "WITH w(k, model, lo, hi) AS MATERIALIZED (SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]'),"
            " json_extract(value, '$[2]'), json_extract(value, '$[3]') FROM json_each(?)) SELECT w.k,"
            " COALESCE(SUM(CASE WHEN e.owner_machine = ? THEN e.micro_usd END), 0),"
            " COALESCE(SUM(CASE WHEN e.owner_machine IS NULL THEN e.micro_usd END), 0)"
            " FROM w LEFT JOIN earnings e ON e.model = w.model AND e.ts >= w.lo AND e.ts < w.hi"
            " AND (e.owner_machine = ? OR (e.owner_machine IS NULL AND e.source_machine = ?)) GROUP BY w.k",
            (json.dumps(specs), mid, mid, mid)):
        out[k] = (cred, una)
    return out


def _model_sums(db, mid, specs):
    """The same as _piece_sums, but intervals of one model that overlap (a model loaded again and again and never unloaded gives
    intervals that all run to now) are cut at each other's ends into pieces that do not overlap, each piece is summed once, and an
    interval is the sum of its pieces."""
    live = [(i,) + s for i, s in enumerate(specs) if s[2] > s[1]]
    cuts = {}
    for _i, m, lo, hi in live:
        cuts.setdefault(m, set()).update((lo, hi))
    cuts = {m: sorted(b) for m, b in cuts.items()}
    pieces, pos = [], {}
    for _i, m, lo, hi in live:
        b = cuts[m]
        j = bisect.bisect_left(b, lo)
        while b[j] < hi:
            if (m, b[j]) not in pos:
                pos[m, b[j]] = len(pieces)
                pieces.append((m, b[j], b[j + 1]))
            j += 1
    sums = _piece_sums(db, mid, pieces)
    out = {}
    for i, m, lo, hi in live:
        b = cuts[m]
        j = bisect.bisect_left(b, lo)
        cred = una = 0
        while b[j] < hi:
            c, u = sums.get(pos[m, b[j]], (0, 0))
            cred += c
            una += u
            j += 1
        out[i] = (cred, una)
    return out


def _data(db, mids=()):
    """(latest earnings ts, {Mac: its latest earnings ts}) for the Macs that have any earnings row; (None, {}) when the earnings
    table does not exist yet. The latest ts is how far the ledger's archive reaches: a window that ends later is not over."""
    try:
        through = db.execute("SELECT MAX(ts) FROM earnings").fetchone()[0]
        latest = {}
        for mid in mids:
            r = db.execute("SELECT ts FROM earnings WHERE COALESCE(owner_machine, source_machine) = ? ORDER BY ts DESC LIMIT 1", (mid,)).fetchone()
            if r:
                latest[mid] = r[0]
    except sqlite3.OperationalError:
        return None, {}
    return through, latest


def _rate(net, chip, models):
    """The network median micro-USD a day for the best-paid of `models` on this chip, or None."""
    if not models or not chip or not net:
        return None
    return ADV.serving_rate(net, chip, models)


def check(db, mid, rows, now, data=None, net=None, chip=None):
    """{journal row id: earnings check} for the rows of one Mac (any order). A row with no model change has no entry. Every
    figure is an estimate (`estimated` is always true).

    - new_models: what each newly loaded model earned on this Mac while it stayed resident (from the change until a later
      row unloaded it, else now), counting only the paid jobs the ledger says this Mac owns (a job with no owner is never
      credited to it: `unattributed_micro` shows what that was).
    - windows: the Mac's inference earnings the 6 and 24 hours after the change against the same time before it. A window is
      over (`over`) only when the clock has passed its end AND the earnings archive reaches its end; until then it is
      `pending`.
    - expect: Darkbloom's network median micro-USD a day on this Mac's chip for the unloaded and for the loaded models,
      as the advice reads them now.
    - verdict: "earned" (the new models earned more than 0 while resident), "too early" (nothing yet, and the short window is
      not over while they are still resident), "unknown" (the ledger has no earnings for this Mac, or none yet covering the
      window, or part of what the model earned is not matched to a Mac, or the change time is not known) or "nothing yet"
      (the window is over and they earned nothing). A change that only unloaded models has no new model to credit: its verdict
      reads the Mac's own earnings in the short window after it against the same time before it (`basis` "mac"): more is
      "earned", the same or less "nothing yet". That is a comparison of two stretches of time, not proof that the unload paid.
    - reason: why a row has no verdict when it is `uncertain`: "gap" (the change time is not known), "prior_unknown" (what was
      loaded before the operation is not known) or "restart" (the provider restarted); None for a row that is judged."""
    through, latest = data if data is not None else _data(db, [mid])
    have = mid in latest and through is not None
    changes, restarts = [], []
    for r in sorted(rows, key=lambda x: (x["at"], x["id"])):
        if is_restart(r):   # every model was unloaded: it ends the time each earlier load stayed resident, and has no verdict
            restarts.append((r["id"], r["at"]))   # (write order, when it took effect)
            continue
        when, new, old = change_of(r)
        if when is not None and (new or old):
            # an operation whose change was not seen and that cannot say what was loaded before it: which of its target models are
            # new is not known, so it is never judged "earned"
            guess = r["kind"] == "operation" and not (r["loaded"] or r["unloaded"]) and bool(new) and r.get("was") is None
            changes.append((r["id"], when, new, old, bool(r.get("uncertain")) or guess, "gap" if r.get("uncertain") else "prior_unknown" if guess else None))
    if not changes and not restarts:
        return {}
    ends, wpos, mpos = {}, {}, {}
    wspecs, mspecs = [], []
    for rid, when, new, _old, _unc, _why in changes:
        for m in new:   # resident until a later change unloaded it, or the provider restarted
            # the restart ends every row written before it (by write order: a restart can be stamped no later than the change)
            ends[rid, m] = min(min([w for _i, w, _n, o, _u, _y in changes if w > when and m in o]
                                   + [max(a, when) for i, a in restarts if i > rid], default=now), now)
            mpos[rid, m] = len(mspecs)
            mspecs.append((m, when, ends[rid, m]))
        for h in (SHORT_H, LONG_H):
            span = h * 3600
            wpos[rid, h, "before"] = len(wspecs)
            wspecs.append((when - span, when))
            wpos[rid, h, "after"] = len(wspecs)
            wspecs.append((when, min(when + span, now)))
    wsum = _window_sums(db, mid, wspecs) if have and wspecs else {}
    msum = _model_sums(db, mid, mspecs) if have and mspecs else {}
    out = {}
    for rid, when, new, old, unc, why in changes:
        wins = {}
        for h in (SHORT_H, LONG_H):
            end_w = when + h * 3600
            over = now >= end_w and have and through >= end_w
            row = {"hours": h, "over": over, "pending": not over, "before_micro": None, "after_micro": None, "delta_micro": None}
            if have:
                row["before_micro"] = wsum.get(wpos[rid, h, "before"], 0)
                row["after_micro"] = wsum.get(wpos[rid, h, "after"], 0)
                row["delta_micro"] = row["after_micro"] - row["before_micro"]
            wins["%dh" % h] = row
        per = []
        for m in new:
            end = ends[rid, m]
            cred, una = msum.get(mpos[rid, m], (0, 0))
            per.append({"model": m, "resident_until": end, "earned_micro": cred if have else None,
                        "unattributed_micro": una if have else None})
        basis = "model" if new else "mac"
        earned = sum(p["earned_micro"] or 0 for p in per)
        unattributed = sum(p["unattributed_micro"] or 0 for p in per)
        still = basis == "mac" or any(p["resident_until"] >= now for p in per)
        short_end = when + SHORT_H * 3600
        window_end = short_end if basis == "mac" else min(short_end, max(p["resident_until"] for p in per))
        if unc:   # the change happened somewhere inside a gap between two posts: no window around it can be trusted
            verdict = "unknown"
        elif basis == "model":
            if have and earned > 0:
                verdict = "earned"
            elif now < short_end and still:
                verdict = "too early"
            elif not have or through < window_end or unattributed > 0:
                verdict = "unknown"
            else:
                verdict = "nothing yet"
        elif now < short_end:
            verdict = "too early"
        elif not have or through < short_end:
            verdict = "unknown"
        else:
            verdict = "earned" if wins["%dh" % SHORT_H]["delta_micro"] > 0 else "nothing yet"
        out[rid] = {"at": when, "new_models": per, "old_models": old, "basis": basis, "uncertain": unc, "reason": why, "model_earned_micro":
                    earned if per and have else None, "windows": wins,
                    "expect": {"old_micro_per_day": _rate(net, chip, old), "new_micro_per_day": _rate(net, chip, new),
                               "basis": "network median now, this Mac's chip"},
                    "verdict": verdict, "estimated": True}
    for rid, when in restarts:
        windows = {"%dh" % h: {"hours": h, "over": False, "pending": True, "before_micro": None, "after_micro": None, "delta_micro": None}
                   for h in (SHORT_H, LONG_H)}
        out[rid] = {"at": when, "new_models": [], "old_models": [], "basis": "mac", "uncertain": True, "reason": "restart",
                    "model_earned_micro": None, "windows": windows,
                    "expect": {"old_micro_per_day": None, "new_micro_per_day": None, "basis": "network median now, this Mac's chip"},
                    "verdict": "unknown", "estimated": True}
    return out


def _snapshots(db):
    try:
        return {m: (at, json.loads(s)) for m, at, s in db.execute("SELECT machine_id, received_at, snapshot FROM machine_now")}
    except (sqlite3.OperationalError, ValueError):
        return {}


def state_of(snap, at, now):
    """What the Mac's latest post says about Autopilot, for the page. All None for a Mac that never posted or whose client does
    not send the Autopilot block yet."""
    ap = ((snap or {}).get("darkbloom") or {}).get("autopilot") if isinstance(snap, dict) else None
    ap = ap if isinstance(ap, dict) else {}
    prov = ((snap or {}).get("settings") or {}).get("provider") if isinstance(snap, dict) else None
    prov = prov if isinstance(prov, dict) else {}
    dl = prov.get("backend.autopilot_downloads.enabled")
    enrolled = ap.get("enrolled") if isinstance(ap.get("enrolled"), bool) else ap.get("enabled") if isinstance(ap.get("enabled"), bool) else None
    return {"posted": at is not None, "age_s": None if at is None else max(0, int(now - at)), "enrolled": enrolled,
            "phase": ap.get("phase"), "paused": ap.get("paused"), "active": ap.get("active"), "observe_only": ap.get("observe_only"),
            "resident": _strs(ap.get("resident")) if isinstance(ap.get("resident"), list) else None, "selected_n": ap.get("selected_n"),
            "operation": ap.get("operation") if isinstance(ap.get("operation"), dict) else None,
            "downloads": dl if isinstance(dl, bool) else None, "downloads_default": dl is None and enrolled is True}


def _summary(rows, checks, now):
    """Counts for the page. A change counts as judged only once its 6 hour window is over (the clock is past it and the earnings
    archive reaches it); only a model change judged "earned" counts as earned. A change that only unloaded a model is compared
    on the Mac's total earnings, which proves nothing about the unload, so it is left out of earned_*."""
    out = {}
    for label, days in (("7d", 7), ("30d", 30)):
        cut = now - days * DAY_S
        mine = [r for r in rows if r["kind"] in ("operation", "residency") and not is_restart(r) and r["at"] >= cut]
        judged = [r for r in mine if (checks.get(r["id"]) or {}).get("windows", {}).get("%dh" % SHORT_H, {}).get("over")]
        out["changes_" + label] = len(mine)
        out["judged_" + label] = len(judged)
        out["earned_" + label] = sum(1 for r in judged if checks[r["id"]]["basis"] == "model" and checks[r["id"]]["verdict"] == "earned")
    deltas = [c["windows"]["%dh" % LONG_H]["delta_micro"] for r in rows if r["at"] >= now - 30 * DAY_S
              for c in [checks.get(r["id"])] if c and not c["uncertain"] and c["windows"]["%dh" % LONG_H]["over"]
              and c["windows"]["%dh" % LONG_H]["delta_micro"] is not None]
    out["measured_30d"] = len(deltas)
    out["rate_change_micro_per_day"] = round(sum(deltas) / len(deltas)) if deltas else None   # a 24 h window is one day
    return out


def view(db, now, ids, names=None, mac=None, days=30):
    """GET /v1/autopilot/journal: {"at", "days", "truncated", "total", "machines": [state + summary per Mac], "journal": [rows,
    newest first]}. Each journal row of a model change carries its earnings check. `ids`: the Macs to list; `mac` limits to one.
    At most MAX_ROWS rows per Mac are read; when a Mac has more, `truncated` is true and `total` says how many there are.
    `db` may be a read-only connection of its own: nothing here writes, and the server makes the tables first (`ready`)."""
    days = max(1, min(int(days), KEEP_S // DAY_S))
    snaps = _snapshots(db)
    try:
        net = NET.snapshot(db, now)
    except sqlite3.Error:
        net = None
    machines, journal = [], []
    total = 0
    cut = now - max(days, 30) * DAY_S
    mids = sorted(set(ids)) if mac is None else [mac]
    data = _data(db, mids)
    for mid in mids:
        at, snap = snaps.get(mid, (None, None))
        try:
            rows = [_row(r) for r in db.execute(SELECT_ROWS_RECENT, (mid, cut, MAX_ROWS))]
            count = db.execute("SELECT COUNT(*) FROM autopilot_journal WHERE machine_id = ? AND at >= ?", (mid, cut)).fetchone()[0]
        except sqlite3.OperationalError:
            rows, count = [], 0
        total += count
        chip = ADV.chip_of(snap, ADV.described_for(db, mid))
        try:
            checks = check(db, mid, rows, now, data, net, chip)
        except sqlite3.OperationalError:   # an earnings table that lacks a column
            checks = check(db, mid, rows, now, (None, {}), net, chip)
        for r in rows:
            r["check"] = checks.get(r["id"])
            r.pop("op_key", None)
            r.pop("was", None)
        state = state_of(snap, at, now)
        state.update({"machine_id": mid, "name": (names or {}).get(mid) or mid, "summary": _summary(rows, checks, now),
                      "truncated": count > len(rows), "total": count})
        machines.append(state)
        journal += [r for r in rows if r["at"] >= now - days * DAY_S]
    journal.sort(key=lambda r: (r["at"], r["id"]), reverse=True)
    return {"at": now, "days": days, "truncated": any(m["truncated"] for m in machines), "limit": MAX_ROWS, "total": total, "machines": machines,
            "journal": journal,
            "basis": "Every earnings figure here is an estimate: the ledger matches each paid job to the Mac that served it. Only"
                     " inference jobs are compared (base and Sandbox pay do not depend on the model). Windows are 6 and 24 hours."
                     " A window is pending until its time has passed and the earnings archive reaches it. A verdict is unknown"
                     " when the ledger has no earnings for the Mac or the window, when some earnings are not matched to a Mac, or"
                     " when the change happened in a gap between two status posts. Network medians are Darkbloom's figures now,"
                     " for this Mac's chip."}
