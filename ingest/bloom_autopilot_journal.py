"""The Autopilot change journal: what Darkbloom's own Autopilot changed on each Mac, and whether it earned anything.

Darkbloom (not the ledger, not BloomGauge) decides which models a Mac loads once the Mac is enrolled in Autopilot. The ledger
only watches. On every status post record() compares the Mac's `darkbloom.autopilot` block with the one it kept last time and
writes one row per change:

- phase:      the Autopilot phase changed (off, waiting, shadow, active, transitioning, recovering, paused).
- operation:  one Autopilot operation, from its start to its end. A repeated post of the same operation updates its row: it is
              told apart by the operation's own id, else by (kind, started time).
- residency:  the Mac's resident models changed while Autopilot was in control and no operation was seen, so it happened between
              two posts. A change seen with an operation is added to that operation's row instead.

Rows are kept 400 days. The earnings check is worked out when the journal is read, never stored, because its windows keep
moving. Money is integer micro-USD. Per-model earnings come from the same ledger rows as /v1/earnings/machines: which Mac earned
a paid job is matched by the ledger, not reported, so every earnings figure here is an estimate. Read only toward Darkbloom."""
import datetime as dt
import json
import sqlite3

import bloom_advice as ADV
import bloom_network as NET

KEEP_S = 400 * 86400
PRUNE_EVERY_S = 3600
MAX_ROWS = 500
MAX_MODELS = 16
DAY_S = 86400
SHORT_H, LONG_H = 6, 24              # the two windows around a change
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
    " unloaded TEXT NOT NULL DEFAULT '[]', result TEXT, started_at REAL, finished_at REAL)",
    "CREATE UNIQUE INDEX IF NOT EXISTS autopilot_journal_op ON autopilot_journal (machine_id, op_key)",
    "CREATE INDEX IF NOT EXISTS autopilot_journal_mac ON autopilot_journal (machine_id, at)",
    "CREATE TABLE IF NOT EXISTS autopilot_last (machine_id TEXT PRIMARY KEY, seen_at REAL NOT NULL, phase TEXT, resident TEXT NOT NULL,"
    " boot TEXT, op_key TEXT, pruned_at REAL)",
)
COLS = ("id", "machine_id", "at", "kind", "op_key", "op_kind", "reason", "phase_from", "phase_to", "from_models", "to_models",
        "loaded", "unloaded", "result", "started_at", "finished_at")


def _ready(db):
    for s in SCHEMA:
        db.execute(s)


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
    """Fold one status post into the journal. Does nothing for a post without an Autopilot block or from a provider that is not
    writing its state file (its Autopilot figures would be old). Never raises for a malformed block."""
    dbk = (snap or {}).get("darkbloom") if isinstance(snap, dict) else None
    ap = dbk.get("autopilot") if isinstance(dbk, dict) else None
    if not isinstance(ap, dict) or dbk.get("state") not in UP_STATES:
        return
    _ready(db)
    phase = ap.get("phase") if isinstance(ap.get("phase"), str) and ap.get("phase") else None
    if phase is None and ap.get("enrolled") is None:   # an older client, or a Darkbloom with no Autopilot state: nothing to journal
        return
    known = ap.get("enabled") is not None   # autopilot_state was in the file: its resident list means something
    resident = sorted(set(_strs(ap.get("resident"))))
    boot = dbk.get("started_at") if isinstance(dbk.get("started_at"), str) else None
    last = db.execute("SELECT phase, resident, boot, op_key, pruned_at FROM autopilot_last WHERE machine_id = ?", (machine_id,)).fetchone()
    last_phase, last_res, last_boot, last_key, pruned = (last[0], _load(last[1]), last[2], last[3], last[4]) if last else (None,) * 5
    try:
        if phase and phase != last_phase and not (last_phase is None and phase == "off"):
            db.execute("INSERT INTO autopilot_journal (machine_id, at, kind, phase_from, phase_to) VALUES (?,?,?,?,?)",
                       (machine_id, now, "phase", last_phase, phase))
        op = ap.get("operation") if isinstance(ap.get("operation"), dict) else None
        key = _upsert_op(db, machine_id, op, now, last_key) if op else None
        closed = last_key if last_key and last_key != key else None
        if closed:   # the operation is gone: it ended since the last post and the post did not show its end
            db.execute("UPDATE autopilot_journal SET finished_at = COALESCE(finished_at, ?) WHERE machine_id = ? AND op_key = ?",
                       (now, machine_id, closed))
        if known and last and boot == last_boot and set(resident) != set(last_res) and (
                ap.get("active") is True or phase in ACTIVE_PHASES or last_phase in ACTIVE_PHASES):
            loaded, unloaded = sorted(set(resident) - set(last_res)), sorted(set(last_res) - set(resident))
            target = key or closed
            row = db.execute("SELECT loaded, unloaded FROM autopilot_journal WHERE machine_id = ? AND op_key = ?",
                             (machine_id, target)).fetchone() if target else None
            if row:   # an operation was seen with the change: the change belongs to its row
                db.execute("UPDATE autopilot_journal SET loaded = ?, unloaded = ? WHERE machine_id = ? AND op_key = ?",
                           (_j(sorted(set(_load(row[0])) | set(loaded))), _j(sorted(set(_load(row[1])) | set(unloaded))), machine_id, target))
            else:
                db.execute("INSERT INTO autopilot_journal (machine_id, at, kind, loaded, unloaded) VALUES (?,?,?,?,?)",
                           (machine_id, now, "residency", _j(loaded), _j(unloaded)))
        if pruned is None or now - pruned >= PRUNE_EVERY_S:
            db.execute("DELETE FROM autopilot_journal WHERE machine_id = ? AND at < ?", (machine_id, now - KEEP_S))
            pruned = now
        db.execute("INSERT INTO autopilot_last (machine_id, seen_at, phase, resident, boot, op_key, pruned_at) VALUES (?,?,?,?,?,?,?)"
                   " ON CONFLICT(machine_id) DO UPDATE SET seen_at = excluded.seen_at, phase = excluded.phase,"
                   " resident = excluded.resident, boot = excluded.boot, op_key = excluded.op_key, pruned_at = excluded.pruned_at",
                   (machine_id, now, phase or last_phase, _j(resident if known else last_res), boot, key, pruned))
        db.commit()
    except Exception:
        db.rollback()
        raise


def _upsert_op(db, machine_id, op, now, last_key):
    """Insert the operation's row, or update it when an earlier post already had it. Returns its key."""
    kind = op.get("kind") if isinstance(op.get("kind"), str) else None
    started, finished = _epoch(op.get("started_at")), _epoch(op.get("finished_at"))
    key = _op_key(op, started, kind, last_key) or "seen:%s|%d" % (kind or "", int(now))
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
                   " started_at, finished_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                   (machine_id, started if started is not None else now, "operation", key, kind, reason, _j(frm), _j(to), result,
                    started, finished))
    return key


# ---- reading --------------------------------------------------------------------------------------------------------------

def _row(r):
    d = dict(zip(COLS, r))
    for k in ("from_models", "to_models", "loaded", "unloaded"):
        d[k] = _load(d[k])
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
    new = row["loaded"] or (row["to_models"] if ok else [])
    old = row["unloaded"] or (row["from_models"] if ok else [])
    seen = bool(row["loaded"] or row["unloaded"])
    when = row["finished_at"] if row["finished_at"] is not None else (row["started_at"] if ok or seen else None)
    return when, new, old


def _window(db, mid, lo, hi):
    """Inference earnings of one Mac in [lo, hi). Base and Sandbox pay do not depend on the model, so they are left out."""
    return db.execute("SELECT COALESCE(SUM(micro_usd), 0) FROM earnings WHERE COALESCE(earnings.owner_machine, earnings.source_machine) = ?"
                      " AND ts >= ? AND ts < ? AND COALESCE(kind, '') NOT IN ('base', 'sandbox')", (mid, lo, hi)).fetchone()[0]


def _model_earned(db, mid, models, lo, hi):
    """What `models` earned on this Mac in [lo, hi): one query per model (a Mac holds a handful)."""
    if hi <= lo:
        return 0
    return sum(db.execute("SELECT COALESCE(SUM(micro_usd), 0) FROM earnings WHERE COALESCE(earnings.owner_machine, earnings.source_machine) = ?"
                          " AND ts >= ? AND ts < ? AND model = ?", (mid, lo, hi, m)).fetchone()[0] for m in models)


def _data(db):
    """(latest earnings ts, {Macs that have any earnings row}); (None, set()) when the earnings table does not exist yet."""
    try:
        through = db.execute("SELECT MAX(ts) FROM earnings").fetchone()[0]
        macs = {r[0] for r in db.execute("SELECT DISTINCT COALESCE(earnings.owner_machine, earnings.source_machine) FROM earnings")}
    except sqlite3.OperationalError:
        return None, set()
    return through, macs


def _rate(net, chip, models):
    """The network median micro-USD a day for the best-paid of `models` on this chip, or None."""
    if not models or not chip or not net:
        return None
    return ADV.serving_rate(net, chip, models)


def check(db, mid, rows, now, data=None, net=None, chip=None):
    """{journal row id: earnings check} for the rows of one Mac (any order). A row with no model change has no entry.

    - new_models: what each newly loaded model earned on this Mac while it stayed resident (from the change until a later
      row unloaded it, else now), counting only the paid jobs the ledger credited to this Mac.
    - windows: the Mac's inference earnings the 6 and 24 hours after the change against the same time before it. A window is
      over once the whole span has passed.
    - expect: Darkbloom's network median micro-USD a day on this Mac's chip for the unloaded and for the loaded models,
      as the advice reads them now.
    - verdict: "earned" (the new models earned more than 0 while resident), "too early" (nothing yet, and the short window is
      not over while they are still resident), "unknown" (the ledger has no earnings for this Mac, or none yet covering the
      window) or "nothing yet" (the window is over and they earned nothing). A change that only unloaded models has no new
      model to credit: its verdict reads the Mac's own earnings in the short window after it ("mac" basis)."""
    through, macs = data if data is not None else _data(db)
    changes = []
    for r in sorted(rows, key=lambda x: (x["at"], x["id"])):
        when, new, old = change_of(r)
        if when is not None and (new or old):
            changes.append((r["id"], when, new, old))
    out = {}
    for rid, when, new, old in changes:
        end = {}
        for m in new:   # resident until a later change unloaded it
            end[m] = min((w for _i, w, _n, o in changes if w > when and m in o), default=now)
            end[m] = min(end[m], now)
        wins = {}
        for h in (SHORT_H, LONG_H):
            span = h * 3600
            over = now >= when + span
            row = {"hours": h, "over": over, "before_micro": None, "after_micro": None, "delta_micro": None}
            if mid in macs:
                try:
                    row["before_micro"] = _window(db, mid, when - span, when)
                    row["after_micro"] = _window(db, mid, when, min(when + span, now))
                    row["delta_micro"] = row["after_micro"] - row["before_micro"]
                except sqlite3.OperationalError:
                    pass
            wins["%dh" % h] = row
        per = []
        try:
            for m in new:
                per.append({"model": m, "resident_until": end[m], "earned_micro": _model_earned(db, mid, [m], when, end[m])}
                           if mid in macs else {"model": m, "resident_until": end[m], "earned_micro": None})
        except sqlite3.OperationalError:
            per = [{"model": m, "resident_until": end[m], "earned_micro": None} for m in new]
        basis = "model" if new else "mac"
        have = mid in macs and through is not None
        earned = sum(p["earned_micro"] or 0 for p in per) if basis == "model" else (wins["%dh" % SHORT_H]["after_micro"] or 0)
        still = basis == "mac" or any(end[m] >= now for m in new)
        window_end = when + SHORT_H * 3600 if basis == "mac" else min(when + SHORT_H * 3600, max(end.values()))
        if have and earned > 0:
            verdict = "earned"
        elif now < when + SHORT_H * 3600 and still:
            verdict = "too early"
        elif not have or through < window_end:
            verdict = "unknown"
        else:
            verdict = "nothing yet"
        out[rid] = {"at": when, "new_models": per, "old_models": old, "basis": basis, "model_earned_micro":
                    sum(p["earned_micro"] or 0 for p in per) if per and have else None, "windows": wins,
                    "expect": {"old_micro_per_day": _rate(net, chip, old), "new_micro_per_day": _rate(net, chip, new),
                               "basis": "network median now, this Mac's chip"},
                    "verdict": verdict, "estimated": True}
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
            "resident": _strs(ap.get("resident")), "selected": _strs(ap.get("selected")), "selected_n": ap.get("selected_n"),
            "operation": ap.get("operation") if isinstance(ap.get("operation"), dict) else None,
            "downloads": dl if isinstance(dl, bool) else None, "downloads_default": dl is None and enrolled is True}


def _summary(rows, checks, now):
    out = {}
    for label, days in (("7d", 7), ("30d", 30)):
        cut = now - days * DAY_S
        mine = [r for r in rows if r["kind"] in ("operation", "residency") and r["at"] >= cut]
        out["changes_" + label] = len(mine)
        out["earned_" + label] = sum(1 for r in mine if (checks.get(r["id"]) or {}).get("verdict") == "earned")
    deltas = [c["windows"]["%dh" % LONG_H]["delta_micro"] for r in rows if r["at"] >= now - 30 * DAY_S
              for c in [checks.get(r["id"])] if c and c["windows"]["%dh" % LONG_H]["over"]
              and c["windows"]["%dh" % LONG_H]["delta_micro"] is not None]
    out["measured_30d"] = len(deltas)
    out["rate_change_micro_per_day"] = round(sum(deltas) / len(deltas)) if deltas else None   # a 24 h window is one day
    return out


def view(db, now, ids, names=None, mac=None, days=30):
    """GET /v1/autopilot/journal: {"at", "days", "machines": [state + summary per Mac], "journal": [rows, newest first]}. Each
    journal row of a model change carries its earnings check. `ids`: the Macs to list; `mac` limits to one."""
    _ready(db)
    days = max(1, min(int(days), KEEP_S // DAY_S))
    snaps = _snapshots(db)
    data = _data(db)
    try:
        net = NET.snapshot(db, now)
    except sqlite3.Error:
        net = None
    machines, journal = [], []
    for mid in sorted(set(ids)) if mac is None else [mac]:
        at, snap = snaps.get(mid, (None, None))
        rows = [_row(r) for r in db.execute("SELECT id, machine_id, at, kind, op_key, op_kind, reason, phase_from, phase_to, from_models, to_models, loaded, unloaded,"
                                            " result, started_at, finished_at FROM autopilot_journal WHERE machine_id = ? AND at >= ?"
                                            " ORDER BY at DESC, id DESC LIMIT ?",
                                            (mid, now - max(days, 30) * DAY_S, MAX_ROWS))]
        chip = ADV.chip_of(snap, ADV.described_for(db, mid))
        checks = check(db, mid, rows, now, data, net, chip)
        for r in rows:
            r["check"] = checks.get(r["id"])
            r.pop("op_key", None)
        state = state_of(snap, at, now)
        state.update({"machine_id": mid, "name": (names or {}).get(mid) or mid, "summary": _summary(rows, checks, now)})
        machines.append(state)
        journal += [r for r in rows if r["at"] >= now - days * DAY_S]
    journal.sort(key=lambda r: (r["at"], r["id"]), reverse=True)
    return {"at": now, "days": days, "machines": machines, "journal": journal,
            "basis": "Earnings are estimates: the ledger matches each paid job to the Mac that served it. Only inference jobs are"
                     " compared (base and Sandbox pay do not depend on the model). Windows are 6 and 24 hours; changes close"
                     " together share their windows. Network medians are Darkbloom's figures now, for this Mac's chip."}
