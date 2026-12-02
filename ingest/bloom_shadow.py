"""Shadow mode: what the ledger's automatic model switching would have done on each Mac, next to what the Mac served.

Nothing here switches anything, sends a `target` or needs an opt-in: it only reads the status every Mac already posts.
On each status post one step of the real decision is replayed for that Mac, as if the ledger had been choosing its model
since shadow started:

  ledger side   the same bloom_advice.advise() the real target comes from, told the Mac serves the simulated model, so
                the tie band and the minimum gain apply to the model the ledger would have it on, not to the one it is on
  Mac side      the guards of client/bloom_control.check(): idle, not already on the target, on disk, fits in memory and
                MIN_GAP_S since the last (simulated) switch. A target is acted on at the post after the one that produced
                it, as on a real Mac.

Assumed, because shadow cannot know them: the owner opted in and set the Mac to auto, BloomGauge's Manager is off, a
switch never fails, the choice survives a Darkbloom restart, and the Mac is as busy as it really was.

Kept per Mac: its state with the latest record (shadow_state), a run-length log of the records (shadow_record: when,
the ledger's pick and why, the model served, whether they differ), 15-minute totals for the comparison (shadow_slot) and
every switch on either side (shadow_switch). GET /v1/fleet/shadow returns summary().

Money: both sides are priced with the Darkbloom medians the advice uses (micro-USD per machine-day for the Mac's chip),
so the two estimates compare the choice of model, not what this Mac really earns. Time between two posts is credited to
what the earlier post showed. A switch on either side costs each newly loaded model its load time: the time Darkbloom
measured on that Mac, else ASSUMED_LOAD_S. Time when the Mac was not reporting, Darkbloom was not running or no model was
being served counts for neither side. BLOOM_SHADOW=0 turns shadow off."""
import json
import os
import re
import sqlite3

import bloom_accounting_index as IX
import bloom_advice as ADV
import bloom_network as NET

MIN_GAP_S = 30 * 60           # keep in step with client/bloom_control.py (test_fleet_shadow compares the two)
FIT_FRACTION = ADV.FIT_FRACTION
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,119}\Z")   # what the Mac accepts in a target (clean_target there)
MAX_GAP_S = 180               # posts further apart than this: the Mac was not reporting, the time between is not counted
SLOT_S = 900
DAY_S = 86400
ASSUMED_LOAD_S = 60           # charged for a switch when Darkbloom has no measured load time for the model on that Mac
MAX_LOAD_S = 3600
RECENT = 5                    # run-length rows per Mac in the summary
WINDOWS = (("24h", DAY_S), ("7d", 7 * DAY_S), ("all", None))
SIDES = ("ledger", "served")
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS shadow_state (machine_id TEXT PRIMARY KEY, started_at REAL NOT NULL, state TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS shadow_record (id INTEGER PRIMARY KEY, machine_id TEXT NOT NULL, first_at REAL NOT NULL,"
    " last_at REAL NOT NULL, checks INTEGER NOT NULL, counted INTEGER NOT NULL, served TEXT NOT NULL, pick TEXT NOT NULL,"
    " ledger TEXT NOT NULL, differ INTEGER NOT NULL, fits INTEGER, on_disk INTEGER, pick_micro_per_day INTEGER,"
    " pick_machines INTEGER, served_micro_per_day INTEGER, ledger_micro_per_day INTEGER, why TEXT)",
    "CREATE INDEX IF NOT EXISTS shadow_record_mac ON shadow_record (machine_id, last_at)",
    "CREATE TABLE IF NOT EXISTS shadow_slot (machine_id TEXT NOT NULL, ts INTEGER NOT NULL, seconds REAL NOT NULL,"
    " agree_s REAL NOT NULL, rated_s REAL NOT NULL, served_micro REAL NOT NULL, ledger_micro REAL NOT NULL,"
    " PRIMARY KEY (machine_id, ts))",
    "CREATE TABLE IF NOT EXISTS shadow_switch (machine_id TEXT NOT NULL, at REAL NOT NULL, side TEXT NOT NULL,"
    " from_models TEXT NOT NULL, to_models TEXT NOT NULL, down_s REAL NOT NULL, down_basis TEXT NOT NULL,"
    " down_micro REAL NOT NULL, PRIMARY KEY (machine_id, at, side))",
)


def enabled():
    return os.environ.get("BLOOM_SHADOW", "1").strip().lower() not in ("0", "off", "false", "no")


def _strs(v):
    return [m for m in v if isinstance(m, str)] if isinstance(v, list) else []


def served_of(snap):
    """The models the Mac says it serves: the same reading bloom_advice.advise() takes as `current`."""
    dbk = snap.get("darkbloom") or {}
    return _strs(dbk.get("serving")) or _strs(dbk.get("advertised"))


def as_if(snap, sim):
    """The Mac's snapshot as it would read had the ledger been choosing its model: serving `sim`, BloomGauge's Manager off."""
    out = dict(snap)
    out["darkbloom"] = dict(snap.get("darkbloom") or {}, serving=list(sim), advertised=list(sim))
    host = dict(snap.get("host") or {})
    if host.get("bloomgauge") is True or host.get("bloomgauge_auto") is True:
        host["bloomgauge_auto"] = False
    out["host"] = host
    return out


def clean_target(t):
    """A target as the Mac would keep it (client/bloom_control.clean_target), or None."""
    if not isinstance(t, dict):
        return None
    models = [m for m in _strs(t.get("models")) if MODEL_RE.match(m)]
    if not models or len(models) > 4:
        return None
    need = t.get("need_gb")
    need = float(need) if isinstance(need, (int, float)) and not isinstance(need, bool) and 0 < need < 1e5 else None
    return {"models": models, "need_gb": need}


def blocked(now, snap, target, sim, switched_at):
    """Why the Mac would not switch to `target` now, in the words of client/bloom_control.check(), or None when it would.
    The BloomGauge guard and the back-off after a failed switch are left out: shadow assumes neither applies."""
    dbk = snap.get("darkbloom") or {}
    if dbk.get("state_file") != "ok":
        return "Darkbloom state is not fresh"
    if dbk.get("load_transition_active") or dbk.get("state") == "loading":
        return "a model is loading"
    if dbk.get("inference_active") or any((m.get("running") or 0) + (m.get("waiting") or 0) > 0
                                          for m in dbk.get("models") or [] if isinstance(m, dict)):
        return "requests in flight"
    if set(target["models"]) == set(sim):
        return "already serving the target"
    on_disk = ADV.local_models(snap) or {}
    if any(m not in on_disk for m in target["models"]):
        return "model not on disk"
    total, need = (snap.get("memory") or {}).get("total_gb"), target.get("need_gb")
    if not total or not need:
        return "memory fit unknown"
    if need > total * FIT_FRACTION:
        return "does not fit in memory"
    if switched_at is not None and now - switched_at < MIN_GAP_S:
        return "less than 30 minutes since the last switch"
    return None


def rate(net, chip, models):
    """Median micro-USD a machine-day for this chip serving `models` (summed), 0 for no model, None when not known."""
    earn = (net.get("earnings") or {}).get("models")
    if not isinstance(earn, dict) or not chip:
        return None
    if not models:
        return 0
    got = [r["median"] for m in models for c, r in (earn.get(m) or {}).items() if c.lower() == chip.lower()]
    return sum(got) if got else None


def load_seconds(snap, model):
    """(seconds, "measured" | "assumed"): how long this Mac takes to load `model`, by Darkbloom's own measurement."""
    for r in snap.get("local_models") or []:
        v = r.get("load_s") if isinstance(r, dict) and r.get("model") == model else None
        if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v <= MAX_LOAD_S:
            return float(v), "measured"
    return float(ASSUMED_LOAD_S), "assumed"


def switch_row(side, now, old, new, snap, net, chip, rated):
    """One switch and what it costs: each newly loaded model earns nothing for its load time."""
    down, basis, micro = 0.0, "measured", 0.0
    for m in new:
        if m in old:
            continue
        s, b = load_seconds(snap, m)
        down += s
        basis = "assumed" if b == "assumed" else basis
        micro += s * (rate(net, chip, [m]) or 0) / DAY_S if rated else 0.0
    return {"side": side, "at": now, "from": list(old), "to": list(new), "down_s": down, "down_basis": basis, "down_micro": micro}


def step(st, snap, net, described, now):
    """One status post for one Mac. `st` is its shadow state, None on its first post. Returns (state, credit, switches):
    credit is what the time since the previous post adds to the totals (None when that time is not counted), switches
    are the ledger's simulated switch and any switch the Mac really made. Pure: nothing is read or written."""
    snap = snap if isinstance(snap, dict) else {}
    served = served_of(snap)
    up = (snap.get("darkbloom") or {}).get("state_file") == "ok" and bool(served)   # running and serving: this time counts
    chip = ADV.chip_of(snap, described)
    if st is None:
        st = {"started_at": now, "last_at": None, "sim": list(served), "switched_at": None, "pending": None, "latest": None}
    prev, sim, switched_at = st.get("latest"), _strs(st.get("sim")), st.get("switched_at")
    dt = now - st["last_at"] if st.get("last_at") is not None else 0
    credit = None
    if isinstance(prev, dict) and 0 < dt <= MAX_GAP_S and prev.get("up") is True:
        rs, rl = prev.get("served_micro_per_day"), prev.get("ledger_micro_per_day")
        rated = rs is not None and rl is not None
        credit = {"seconds": dt, "agree_s": 0.0 if prev.get("differ") else dt, "rated_s": dt if rated else 0.0,
                  "served_micro": dt * rs / DAY_S if rated else 0.0, "ledger_micro": dt * rl / DAY_S if rated else 0.0}
    # the Mac's minute: its snapshot is built first (it shows `seen`), then it acts on the target the last reply carried
    seen, moved = list(sim), None
    pending = clean_target(st.get("pending"))
    if pending is not None and blocked(now, snap, pending, sim, switched_at) is None:
        moved = (sim, pending["models"])
        sim, switched_at = list(pending["models"]), now
    # the ledger's reply to that snapshot: the real advice for a Mac set to auto, which is where the hysteresis lives
    advice, tgt = ADV.advise(as_if(snap, seen), described, net, "auto", False)
    pending = clean_target(tgt)
    pick = _strs(advice.get("recommended"))
    cands = ADV.candidates(chip, net, (snap.get("memory") or {}).get("total_gb"), ADV.local_models(snap), seen) if net.get("earnings") else []
    row = next((c for c in cands if c["model"] in pick), None) or {}
    rs, rl = rate(net, chip, served), rate(net, chip, sim)
    rated = rs is not None and rl is not None
    wait = None
    if pending is not None and set(pending["models"]) != set(sim):
        wait = blocked(now, snap, pending, sim, switched_at) or "waiting for this Mac's next check"
    rec = {"at": now, "up": up, "served": served, "ledger": sim, "pick": pick, "differ": set(sim) != set(served),
           "why": advice.get("why"), "pick_micro_per_day": row.get("micro_per_day"), "pick_machines": row.get("machines"),
           "fits": row.get("fits"), "on_disk": row.get("on_disk"), "need_gb": row.get("need_gb"), "chip": chip,
           "served_micro_per_day": rs, "ledger_micro_per_day": rl, "waiting_for": wait}
    switches = []
    if moved:
        switches.append(switch_row("ledger", now, moved[0], moved[1], snap, net, chip, rated))
    before = _strs(st.get("last_served"))   # the models this Mac was last seen serving
    if up and before and any(m not in before for m in served):
        switches.append(switch_row("served", now, before, served, snap, net, chip, rated))
    out = {"started_at": st["started_at"], "last_at": now, "sim": sim, "switched_at": switched_at, "pending": pending,
           "latest": rec, "last_served": served if up else before, "row": st.get("row"), "row_key": st.get("row_key")}
    return out, credit, switches


def _flag(v):
    return None if v is None else int(bool(v))


def record(db, machine_id, snap, now, described=None):
    """One status post from one Mac: advance its shadow one step and store it. Returns the record. Never part of the
    reply to the Mac: the caller sends nothing of this back."""
    for s in SCHEMA:
        db.execute(s)
    got = db.execute("SELECT state FROM shadow_state WHERE machine_id = ?", (machine_id,)).fetchone()
    try:
        st = json.loads(got[0]) if got else None
    except ValueError:
        st = None
    st = st if isinstance(st, dict) and isinstance(st.get("started_at"), (int, float)) else None
    if st is not None and st.get("last_at") is not None and now <= st["last_at"]:
        return st.get("latest")   # a post out of order: time only moves forward here
    if described is None:
        described = ADV.described_for(db, machine_id)
    joined = st is not None and st.get("last_at") is not None and now - st["last_at"] <= MAX_GAP_S
    new, credit, switches = step(st, snap, NET.snapshot(db, now), described, now)
    rec = new["latest"]
    key = json.dumps([rec["up"], rec["served"], rec["pick"], rec["ledger"], rec["fits"], rec["on_disk"]])
    rates = (rec["pick_micro_per_day"], rec["pick_machines"], rec["served_micro_per_day"], rec["ledger_micro_per_day"],
             (rec["why"] or "")[:300])
    try:
        if credit:
            db.execute("INSERT INTO shadow_slot (machine_id, ts, seconds, agree_s, rated_s, served_micro, ledger_micro)"
                       " VALUES (?,?,?,?,?,?,?) ON CONFLICT(machine_id, ts) DO UPDATE SET seconds = seconds + excluded.seconds,"
                       " agree_s = agree_s + excluded.agree_s, rated_s = rated_s + excluded.rated_s,"
                       " served_micro = served_micro + excluded.served_micro, ledger_micro = ledger_micro + excluded.ledger_micro",
                       (machine_id, int(now) // SLOT_S * SLOT_S, credit["seconds"], credit["agree_s"], credit["rated_s"],
                        credit["served_micro"], credit["ledger_micro"]))
        for sw in switches:
            db.execute("INSERT OR REPLACE INTO shadow_switch (machine_id, at, side, from_models, to_models, down_s, down_basis,"
                       " down_micro) VALUES (?,?,?,?,?,?,?,?)", (machine_id, sw["at"], sw["side"], json.dumps(sw["from"]),
                                                                 json.dumps(sw["to"]), sw["down_s"], sw["down_basis"], sw["down_micro"]))
        if joined and new.get("row") and new.get("row_key") == key:   # the same answer as the last check: one longer row
            db.execute("UPDATE shadow_record SET last_at = ?, checks = checks + 1, pick_micro_per_day = ?, pick_machines = ?,"
                       " served_micro_per_day = ?, ledger_micro_per_day = ?, why = ? WHERE id = ?", (now,) + rates + (new["row"],))
        else:
            cur = db.execute("INSERT INTO shadow_record (machine_id, first_at, last_at, checks, counted, served, pick, ledger,"
                             " differ, fits, on_disk, pick_micro_per_day, pick_machines, served_micro_per_day,"
                             " ledger_micro_per_day, why) VALUES (?,?,?,1,?,?,?,?,?,?,?,?,?,?,?,?)",
                             (machine_id, now, now, int(rec["up"]), json.dumps(rec["served"]), json.dumps(rec["pick"]),
                              json.dumps(rec["ledger"]), int(rec["differ"]), _flag(rec["fits"]), _flag(rec["on_disk"])) + rates)
            new["row"], new["row_key"] = cur.lastrowid, key
        db.execute("INSERT INTO shadow_state (machine_id, started_at, state) VALUES (?,?,?) ON CONFLICT(machine_id) DO UPDATE"
                   " SET state = excluded.state", (machine_id, new["started_at"], json.dumps(new, sort_keys=True)))
        db.commit()
    except Exception:   # all of one step or none of it: half a step would count the same minute twice
        db.rollback()
        raise
    return rec


def _window(db, mid, started_at, now, span):
    """Raw sums for one Mac over one window. Windows start on a 15-minute step, at or just before the asked-for time."""
    lo = int(started_at if span is None else max(started_at, now - span)) // SLOT_S * SLOT_S
    sec, agree, rated, served, ledger = db.execute(
        "SELECT COALESCE(SUM(seconds), 0), COALESCE(SUM(agree_s), 0), COALESCE(SUM(rated_s), 0), COALESCE(SUM(served_micro), 0),"
        " COALESCE(SUM(ledger_micro), 0) FROM shadow_slot WHERE machine_id = ? AND ts >= ?", (mid, lo)).fetchone()
    raw = {"from": lo, "seconds": sec, "agree_s": agree, "rated_s": rated, "served_micro": served, "ledger_micro": ledger,
           "assumed_switches": 0}
    for side in SIDES:
        raw[side + "_switches"], raw[side + "_down_s"], raw[side + "_down_micro"] = 0, 0.0, 0.0
    for side, n, down, micro, assumed in db.execute(
            "SELECT side, COUNT(*), COALESCE(SUM(down_s), 0), COALESCE(SUM(down_micro), 0), COALESCE(SUM(down_basis = 'assumed'), 0)"
            " FROM shadow_switch WHERE machine_id = ? AND at >= ? GROUP BY side", (mid, lo)).fetchall():
        if side in SIDES:
            raw[side + "_switches"], raw[side + "_down_s"], raw[side + "_down_micro"] = n, down, micro
            raw["assumed_switches"] += assumed
    try:   # paid inference jobs only: Darkbloom's medians leave out base rewards, and Sandbox pay does not depend on the model
        raw["actual_micro"] = db.execute(
            "SELECT COALESCE(SUM(micro_usd), 0) FROM earnings WHERE ts >= ? AND ts <= ? AND COALESCE(kind, '') NOT IN"
            " ('base', 'sandbox') AND " + IX.EARN_MACHINE_SQL + " = ?", (lo, int(now), mid)).fetchone()[0]
    except sqlite3.OperationalError:   # no earnings table yet
        raw["actual_micro"] = None
    return raw


def _add(rows):
    out = {}
    for r in rows:
        for k, v in r.items():
            if k == "from":
                out[k] = v if out.get(k) is None else min(out[k], v)
            elif v is not None:
                out[k] = (out.get(k) or 0) + v
            else:
                out.setdefault(k, None)
    return out


def figures(raw, actual_estimated):
    """One window as the page and the JSON show it. Every *_est_* figure, diff_micro and diff_pct is an estimate from
    Darkbloom's medians, net of the switch downtime; actual_micro is what the ledger recorded for paid inference jobs."""
    known = raw["rated_s"] > 0
    served = raw["served_micro"] - raw["served_down_micro"]
    ledger = raw["ledger_micro"] - raw["ledger_down_micro"]
    out = {"from": raw["from"], "hours": round(raw["seconds"] / 3600, 2), "rated_hours": round(raw["rated_s"] / 3600, 2),
           "agree_pct": round(100 * raw["agree_s"] / raw["seconds"], 1) if raw["seconds"] else None,
           "actual_micro": raw["actual_micro"], "actual_estimated": bool(actual_estimated and raw["actual_micro"]),
           "served_est_micro": round(served) if known else None, "ledger_est_micro": round(ledger) if known else None,
           "diff_micro": round(ledger - served) if known else None,
           "diff_pct": round(100 * (ledger - served) / served, 1) if known and served > 0 else None,
           "assumed_switches": raw["assumed_switches"]}
    for side in SIDES:
        out[side + "_switches"] = raw[side + "_switches"]
        out[side + "_down_s"] = round(raw[side + "_down_s"], 1)
        out[side + "_down_micro"] = round(raw[side + "_down_micro"])
    return out


def _recent(db, mid):
    """The newest run-length rows of the record for one Mac, newest first."""
    cols = ("first_at", "last_at", "checks", "counted", "served", "pick", "ledger", "differ", "fits", "on_disk",
            "pick_micro_per_day", "pick_machines", "served_micro_per_day", "ledger_micro_per_day", "why")
    out = []
    for r in db.execute("SELECT " + ", ".join(cols) + " FROM shadow_record WHERE machine_id = ? ORDER BY id DESC LIMIT ?",
                        (mid, RECENT)).fetchall():
        d = dict(zip(cols, r))
        for k in ("served", "pick", "ledger"):
            d[k] = json.loads(d[k])
        for k in ("counted", "differ", "fits", "on_disk"):
            d[k] = None if d[k] is None else bool(d[k])
        out.append(d)
    return out


def summary(db, now, ids=None, names=None):
    """The comparison for GET /v1/fleet/shadow: per Mac and in total, over the last 24 hours, the last 7 days and since
    shadow started. `ids`: the Macs to list (default: every Mac with a shadow record)."""
    for s in SCHEMA:
        db.execute(s)
    states = {}
    for mid, started, raw in db.execute("SELECT machine_id, started_at, state FROM shadow_state").fetchall():
        try:
            states[mid] = (started, json.loads(raw).get("latest"))
        except (ValueError, AttributeError):
            states[mid] = (started, None)
    net = NET.snapshot(db, now)
    catalog = net.get("catalog") or {}
    machines, raws = [], {k: [] for k, _ in WINDOWS}
    for mid in sorted(set(ids) if ids else set(states)):
        row = {"machine_id": mid, "name": (names or {}).get(mid) or mid, "started_at": None, "latest": None, "names": {},
               "recent": [], "windows": None}
        if mid in states:
            started, rec = states[mid]
            row["started_at"], row["latest"], row["windows"], row["recent"] = started, rec, {}, _recent(db, mid)
            for m in [x for k in ("served", "ledger", "pick") for x in _strs((rec or {}).get(k))]:
                row["names"][m] = (catalog.get(m) or {}).get("name") or m
            for k, span in WINDOWS:
                raw = _window(db, mid, started, now, span)
                raws[k].append(raw)
                row["windows"][k] = figures(raw, True)   # which Mac earned a paid job is matched, not reported: an estimate
        machines.append(row)
    total = {}
    for k, _ in WINDOWS:   # the sum of the lines above; exact when every line covers the same time
        total[k] = figures(_add(raws[k]), len({r["from"] for r in raws[k]}) > 1) if raws[k] else None
    try:
        through = db.execute("SELECT MAX(ts) FROM earnings").fetchone()[0]
    except sqlite3.OperationalError:
        through = None
    started = [m["started_at"] for m in machines if m["started_at"] is not None]
    return {"at": now, "on": enabled(), "started_at": min(started) if started else None, "machines": machines, "total": total,
            "earnings_through": through, "network": {"ok": net["ok"], "as_of": net["as_of"], "error": net["error"]},
            "assumed_load_s": ASSUMED_LOAD_S, "min_gap_s": MIN_GAP_S, "step_s": SLOT_S,
            "basis": "Estimates use Darkbloom's public median earnings a day for each Mac's chip and model. Each switch is"
                     " charged the model's load time as Darkbloom measured it on that Mac, or %d seconds where it has no"
                     " measurement." % ASSUMED_LOAD_S}
