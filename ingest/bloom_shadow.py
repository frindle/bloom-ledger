"""Shadow mode: what the ledger's automatic model switching would have done on each Mac, next to what the Mac served.

Nothing here switches anything, sends a `target` or needs an opt-in: it only reads the status every Mac already posts.
On each status post one step of the real decision is replayed for that Mac, as if the ledger had been choosing its model
since shadow started:

  ledger side   the same bloom_advice.advise() the real target comes from, told the Mac serves the simulated model, so
                the tie band and the minimum gain apply to the model the ledger would have it on, not to the one it is on
  Mac side      the guards of client/bloom_control.check(): idle, not already on the target, on disk, fits in memory and
                MIN_GAP_S since the last (simulated) switch. A target is acted on at the post after the one that produced
                it, as on a real Mac.

The ledger never switches a Mac that serves more than one model, or one whose Darkbloom autopilot is on
(bloom_advice.switch_block, the rule the real target uses). While either holds, the ledger's side is whatever the Mac
serves, nothing is simulated, and the record's `blocked` says why ("serving more than one model", "Darkbloom autopilot
on").

Fleet: the ledger side is the fleet plan (bloom_fleet_plan), not one Mac's choose(): every Mac shadow simulates is
planned together, each other Mac counting at its simulated models, so shadow shows what herding-aware switching would have
done. Both sides are priced twice: with the plain medians (the figures above) and fleet-adjusted, with the dilution factors
of bloom_fleet_plan.factors() from the fleet's served models against its simulated ones, so the comparison is fair. The
served side is the baseline the medians already describe (factor 1); the ledger side is diluted where the plan piles Macs
on one model and boosted where it leaves one. The fleet totals in summary() add these over the Macs.

Assumed, because shadow cannot know them: the owner opted in and set the Mac to auto, BloomGauge's Manager is off, a
switch never fails, the choice survives a Darkbloom restart, and the Mac is as busy as it really was.

Kept per Mac: its state with the latest record (shadow_state), a run-length log of the records (shadow_record: when,
the ledger's pick and why, the model served, whether they differ), 15-minute totals for the comparison (shadow_slot) and
every switch on either side (shadow_switch). Rows of those three older than KEEP_S are deleted about once an hour; the
slots and switches are first added to the Mac's running totals (shadow_total), so the figures since shadow started do
not change. GET /v1/fleet/shadow returns summary().

Money: both sides are priced with the Darkbloom medians the advice uses (micro-USD per machine-day for the Mac's chip),
so the two estimates compare the choice of model, not what this Mac really earns. A Mac serving several models is priced
at the best-paid of them (bloom_advice.serving_rate), the figure the real decision weighs a move against. Time between
two posts is credited to what the earlier post showed. A switch on either side earns nothing while the newly loaded
models load: the time Darkbloom measured on that Mac, else ASSUMED_LOAD_S each. Time when the Mac was not reporting,
Darkbloom was not running or no model was being served counts for neither side. BLOOM_SHADOW=0 turns shadow off."""
import json
import os
import re
import sqlite3

import bloom_accounting_index as IX
import bloom_advice as ADV
import bloom_fleet_plan as FP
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
KEEP_S = 8 * DAY_S            # slots, switches and record rows are kept this long: a day more than the longest fixed window
PRUNE_EVERY_S = 3600          # how often one Mac's old rows are folded into its totals and deleted
WINDOWS = (("24h", DAY_S), ("7d", 7 * DAY_S), ("all", None))
SIDES = ("ledger", "served")
COUNTS = ("assumed_switches",) + tuple(side + "_switches" for side in SIDES)
FLEET_COLS = ("served_fleet_micro", "ledger_fleet_micro", "fleet_rated_s")   # fleet-adjusted pricing, added later: null on old rows
TOTAL_COLS = (("seconds", "agree_s", "rated_s", "served_micro", "ledger_micro") + FLEET_COLS
              + tuple(side + k for side in SIDES for k in ("_down_s", "_down_micro")) + COUNTS)
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS shadow_state (machine_id TEXT PRIMARY KEY, started_at REAL NOT NULL, state TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS shadow_record (id INTEGER PRIMARY KEY, machine_id TEXT NOT NULL, first_at REAL NOT NULL,"
    " last_at REAL NOT NULL, checks INTEGER NOT NULL, counted INTEGER NOT NULL, served TEXT NOT NULL, pick TEXT NOT NULL,"
    " ledger TEXT NOT NULL, differ INTEGER NOT NULL, fits INTEGER, on_disk INTEGER, pick_micro_per_day INTEGER,"
    " pick_machines INTEGER, served_micro_per_day INTEGER, ledger_micro_per_day INTEGER, why TEXT, blocked TEXT)",
    "CREATE INDEX IF NOT EXISTS shadow_record_mac ON shadow_record (machine_id, last_at)",
    "CREATE TABLE IF NOT EXISTS shadow_slot (machine_id TEXT NOT NULL, ts INTEGER NOT NULL, seconds REAL NOT NULL,"
    " agree_s REAL NOT NULL, rated_s REAL NOT NULL, served_micro REAL NOT NULL, ledger_micro REAL NOT NULL,"
    " PRIMARY KEY (machine_id, ts))",
    "CREATE TABLE IF NOT EXISTS shadow_switch (machine_id TEXT NOT NULL, at REAL NOT NULL, side TEXT NOT NULL,"
    " from_models TEXT NOT NULL, to_models TEXT NOT NULL, down_s REAL NOT NULL, down_basis TEXT NOT NULL,"
    " down_micro REAL NOT NULL, PRIMARY KEY (machine_id, at, side))",
    # what the pruned slots and switches of one Mac added up to: the part of "since shadow started" that is no longer rows
    "CREATE TABLE IF NOT EXISTS shadow_total (machine_id TEXT PRIMARY KEY, "
    + ", ".join(c + " REAL NOT NULL DEFAULT 0" for c in TOTAL_COLS) + ")",
)


def _ready(db):
    for s in SCHEMA:
        db.execute(s)
    added = {"shadow_record": (("blocked", "TEXT"), ("served_fleet_micro_per_day", "REAL"), ("ledger_fleet_micro_per_day", "REAL")),
             "shadow_slot": tuple((c, "REAL") for c in FLEET_COLS),    # null on rows from before the column
             "shadow_total": tuple((c, "REAL NOT NULL DEFAULT 0") for c in FLEET_COLS)}
    for table, cols in added.items():   # a table from before the columns
        have = {r[1] for r in db.execute("PRAGMA table_info(%s)" % table)}  # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        for col, kind in cols:
            if col not in have:
                db.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, kind))  # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query


def enabled():
    return os.environ.get("BLOOM_SHADOW", "1").strip().lower() not in ("0", "off", "false", "no")


def _strs(v):
    return [m for m in v if isinstance(m, str)] if isinstance(v, list) else []


def served_of(snap):
    """The models the Mac says it serves: the same reading bloom_advice.advise() takes as `current`."""
    return ADV.serving(snap)


def as_if(snap, sim):
    """The Mac's snapshot as it would read had the ledger been choosing its model: serving `sim`, BloomGauge's Manager
    known to be off. Everything else is the Mac's own, its Darkbloom autopilot setting included."""
    out = dict(snap)
    out["darkbloom"] = dict(snap.get("darkbloom") or {}, serving=list(sim), advertised=list(sim))
    out["host"] = dict(snap.get("host") or {}, bloomgauge_auto=False)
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
    `sim` is what it would be serving. The BloomGauge guard and the back-off after a failed switch are left out: shadow
    assumes neither applies."""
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
    if len(set(sim)) > 1:
        return ADV.SEVERAL
    if ADV.autopilot_on(snap):
        return ADV.AUTOPILOT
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
    """Median micro-USD a machine-day for this chip serving `models`: the best-paid of them, as the real decision counts
    it (bloom_advice.serving_rate). 0 for no model, None when not known."""
    return ADV.serving_rate(net, chip, models)


def load_seconds(snap, model):
    """(seconds, "measured" | "assumed"): how long this Mac takes to load `model`, by Darkbloom's own measurement."""
    for r in snap.get("local_models") or []:
        v = r.get("load_s") if isinstance(r, dict) and r.get("model") == model else None
        if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v <= MAX_LOAD_S:
            return float(v), "measured"
    return float(ASSUMED_LOAD_S), "assumed"


def switch_row(side, now, old, new, snap, net, chip, rated):
    """One switch and what it costs: the Mac earns nothing, at the rate of what it switched to, while the newly loaded
    models load."""
    down, basis = 0.0, "measured"
    for m in new:
        if m in old:
            continue
        s, b = load_seconds(snap, m)
        down += s
        basis = "assumed" if b == "assumed" else basis
    micro = down * (rate(net, chip, new) or 0) / DAY_S if rated else 0.0
    return {"side": side, "at": now, "from": list(old), "to": list(new), "down_s": down, "down_basis": basis, "down_micro": micro}


def fleet_priced(net, chip, me, served, sim, others):
    """(served, ledger) micro-USD a day for this Mac priced fleet-adjusted, or (None, None) without `others`. `others` is
    the list of the other Macs as bloom_advice.fleet_mac() builds them plus their "served" models, their "current" being the
    simulated ones. Both sides use bloom_fleet_plan.factors(): the served fleet is the baseline the medians describe, the
    simulated fleet is diluted or boosted against it."""
    if others is None:
        return None, None
    now_at = {me: list(served)}
    sim_at = {me: list(sim)}
    for o in others:
        now_at[o["machine_id"]] = list(o.get("served", o["current"]))
        sim_at[o["machine_id"]] = list(o["current"])
    earn = (net.get("earnings") or {}).get("models") or {}
    median = lambda m: (ADV._paid(earn, chip, m) or {}).get("median")   # noqa: E731
    if not chip or not isinstance(earn, dict):
        return None, None
    return (FP.priced(median, served, FP.factors(net, now_at, now_at)),
            FP.priced(median, sim, FP.factors(net, now_at, sim_at)))


def step(st, snap, net, described, now, others=None, me=""):
    """One status post for one Mac. `st` is its shadow state, None on its first post. `others`: the other Macs of the
    fleet at their simulated models (see fleet_priced; None: plan this Mac alone, no fleet figures), `me`: this Mac's
    machine_id (tie-breaks in the plan). Returns (state, credit, switches):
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
        fs, fl = prev.get("served_fleet_micro_per_day"), prev.get("ledger_fleet_micro_per_day")
        fleet = fs is not None and fl is not None
        credit = {"seconds": dt, "agree_s": 0.0 if prev.get("differ") else dt, "rated_s": dt if rated else 0.0,
                  "served_micro": dt * rs / DAY_S if rated else 0.0, "ledger_micro": dt * rl / DAY_S if rated else 0.0,
                  "served_fleet_micro": dt * fs / DAY_S if fleet else 0.0, "ledger_fleet_micro": dt * fl / DAY_S if fleet else 0.0,
                  "fleet_rated_s": dt if fleet else 0.0}
    # the Mac's minute: its snapshot is built first (it shows `seen`), then it acts on the target the last reply carried
    seen, moved = list(sim), None
    pending = clean_target(st.get("pending"))
    alone = ADV.switch_block(snap, bloomgauge=False)   # the Mac as it is: several models served, or Darkbloom autopilot on
    if alone or len(set(sim)) > 1:
        # the ledger would not be choosing this Mac's model, so its side is whatever the Mac serves; nothing is simulated
        pending = None
        if up and set(sim) != set(served):
            moved = (sim, list(served))
            sim = list(served)
        seen = list(sim)
    elif pending is not None and blocked(now, snap, pending, sim, switched_at) is None:
        moved = (sim, pending["models"])
        sim, switched_at = list(pending["models"]), now
    # the ledger's reply to that snapshot: the real advice for a Mac set to auto, which is where the hysteresis lives
    entry = None
    if others is not None and not alone and len(set(seen)) <= 1 and net.get("ok"):   # the plan for the whole simulated fleet
        entry = FP.plan([ADV.fleet_mac(me, as_if(snap, seen), described, net, True, seen)] + list(others), net).get(me)
    advice, tgt = ADV.advise(as_if(snap, seen), described, net, "auto", False, entry)
    pending = None if alone else clean_target(tgt)
    alone = alone or ADV.switch_block(as_if(snap, sim))
    pick = _strs(advice.get("recommended"))
    cands = ADV.candidates(chip, net, (snap.get("memory") or {}).get("total_gb"), ADV.local_models(snap), seen) if net.get("earnings") else []
    row = next((c for c in cands if c["model"] in pick), None) or {}
    rs, rl = rate(net, chip, served), rate(net, chip, sim)
    rated = rs is not None and rl is not None
    fs, fl = fleet_priced(net, chip, me, served, sim, others)
    wait = None
    if pending is not None and set(pending["models"]) != set(sim):
        wait = blocked(now, snap, pending, sim, switched_at) or "waiting for this Mac's next check"
    rec = {"at": now, "up": up, "served": served, "ledger": sim, "pick": pick, "differ": set(sim) != set(served),
           "why": advice.get("why"), "pick_micro_per_day": row.get("micro_per_day"), "pick_machines": row.get("machines"),
           "fits": row.get("fits"), "on_disk": row.get("on_disk"), "need_gb": row.get("need_gb"), "chip": chip,
           "served_micro_per_day": rs, "ledger_micro_per_day": rl, "waiting_for": wait,
           "served_fleet_micro_per_day": fs, "ledger_fleet_micro_per_day": fl,
           "blocked": alone[0] if alone else None}
    switches = []
    if moved and any(m not in moved[0] for m in moved[1]):   # a switch is a model being loaded, on either side
        switches.append(switch_row("ledger", now, moved[0], moved[1], snap, net, chip, rated))
    before = _strs(st.get("last_served"))   # the models this Mac was last seen serving
    if up and before and any(m not in before for m in served):
        switches.append(switch_row("served", now, before, served, snap, net, chip, rated))
    out = {"started_at": st["started_at"], "last_at": now, "sim": sim, "switched_at": switched_at, "pending": pending,
           "latest": rec, "last_served": served if up else before, "row": st.get("row"), "row_key": st.get("row_key"),
           "pruned_at": st.get("pruned_at")}
    return out, credit, switches


def _flag(v):
    return None if v is None else int(bool(v))


def _sums(db, mid, op, bound):
    """Raw sums of one Mac's slots and switches at or after `bound` (op ">=") or before it (op "<")."""
    sec, agree, rated, served, ledger, sf, lf, fr = db.execute(  # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        "SELECT COALESCE(SUM(seconds), 0), COALESCE(SUM(agree_s), 0), COALESCE(SUM(rated_s), 0), COALESCE(SUM(served_micro), 0),"
        " COALESCE(SUM(ledger_micro), 0), COALESCE(SUM(served_fleet_micro), 0), COALESCE(SUM(ledger_fleet_micro), 0),"
        " COALESCE(SUM(fleet_rated_s), 0) FROM shadow_slot WHERE machine_id = ? AND ts " + op + " ?", (mid, bound)).fetchone()
    raw = {"seconds": sec, "agree_s": agree, "rated_s": rated, "served_micro": served, "ledger_micro": ledger,
           "served_fleet_micro": sf, "ledger_fleet_micro": lf, "fleet_rated_s": fr, "assumed_switches": 0}
    for side in SIDES:
        raw[side + "_switches"], raw[side + "_down_s"], raw[side + "_down_micro"] = 0, 0.0, 0.0
    for side, n, down, micro, assumed in db.execute(
            "SELECT side, COUNT(*), COALESCE(SUM(down_s), 0), COALESCE(SUM(down_micro), 0), COALESCE(SUM(down_basis = 'assumed'), 0)"
            " FROM shadow_switch WHERE machine_id = ? AND at " + op + " ? GROUP BY side", (mid, bound)).fetchall():
        if side in SIDES:
            raw[side + "_switches"], raw[side + "_down_s"], raw[side + "_down_micro"] = n, down, micro
            raw["assumed_switches"] += assumed
    return raw


def prune(db, mid, now):
    """Fold this Mac's slots and switches older than KEEP_S into its shadow_total row and delete them, along with the
    record rows that ended before then. Does not commit: record() does it in the step's own transaction, so the sums move
    and the rows go together and the figures since shadow started stay what they were."""
    cut = int(now - KEEP_S) // SLOT_S * SLOT_S   # on a 15-minute step, like every window
    old = _sums(db, mid, "<", cut)
    if old["seconds"] or any(old[c] for c in COUNTS):
        db.execute("INSERT INTO shadow_total (machine_id, " + ", ".join(TOTAL_COLS) + ") VALUES (?" + ",?" * len(TOTAL_COLS)
                   + ") ON CONFLICT(machine_id) DO UPDATE SET " + ", ".join("%s = %s + excluded.%s" % (c, c, c) for c in TOTAL_COLS),
                   (mid,) + tuple(old[c] for c in TOTAL_COLS))
    db.execute("DELETE FROM shadow_slot WHERE machine_id = ? AND ts < ?", (mid, cut))
    db.execute("DELETE FROM shadow_switch WHERE machine_id = ? AND at < ?", (mid, cut))
    db.execute("DELETE FROM shadow_record WHERE machine_id = ? AND last_at < ?", (mid, cut))


def others_of(db, machine_id, net, now):
    """The other Macs with a fresh status, as bloom_advice.fleet_mac() builds them, at their simulated models (shadow_state;
    what they serve when they have none yet). Movable: every Mac shadow would simulate (bloom_advice.switch_block, with
    BloomGauge assumed off)."""
    sims = {}
    for mid, raw in db.execute("SELECT machine_id, state FROM shadow_state").fetchall():
        try:
            sims[mid] = _strs(json.loads(raw).get("sim"))
        except (ValueError, AttributeError):
            pass
    out = []
    for mid, st, described, stale in ADV._stamp(db, {machine_id}, now):
        if stale or not isinstance(st, dict):
            continue
        served = served_of(st)
        mac = ADV.fleet_mac(mid, st, described, net, ADV.switch_block(st, bloomgauge=False) is None, sims.get(mid, served))
        mac["served"] = served
        out.append(mac)
    return out


def record(db, machine_id, snap, now, described=None):
    """One status post from one Mac: advance its shadow one step and store it. Returns the record. Never part of the
    reply to the Mac: the caller sends nothing of this back."""
    _ready(db)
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
    net = NET.snapshot(db, now)
    new, credit, switches = step(st, snap, net, described, now, others_of(db, machine_id, net, now), machine_id)
    rec = new["latest"]
    key = json.dumps([rec["up"], rec["served"], rec["pick"], rec["ledger"], rec["fits"], rec["on_disk"], rec["blocked"]])
    rates = (rec["pick_micro_per_day"], rec["pick_machines"], rec["served_micro_per_day"], rec["ledger_micro_per_day"],
             (rec["why"] or "")[:300], rec["served_fleet_micro_per_day"], rec["ledger_fleet_micro_per_day"])
    try:
        if credit:
            db.execute("INSERT INTO shadow_slot (machine_id, ts, seconds, agree_s, rated_s, served_micro, ledger_micro,"
                       " served_fleet_micro, ledger_fleet_micro, fleet_rated_s) VALUES (?,?,?,?,?,?,?,?,?,?)"
                       " ON CONFLICT(machine_id, ts) DO UPDATE SET seconds = seconds + excluded.seconds,"
                       " agree_s = agree_s + excluded.agree_s, rated_s = rated_s + excluded.rated_s,"
                       " served_micro = served_micro + excluded.served_micro, ledger_micro = ledger_micro + excluded.ledger_micro,"
                       " served_fleet_micro = COALESCE(served_fleet_micro, 0) + excluded.served_fleet_micro,"
                       " ledger_fleet_micro = COALESCE(ledger_fleet_micro, 0) + excluded.ledger_fleet_micro,"
                       " fleet_rated_s = COALESCE(fleet_rated_s, 0) + excluded.fleet_rated_s",
                       (machine_id, int(now) // SLOT_S * SLOT_S, credit["seconds"], credit["agree_s"], credit["rated_s"],
                        credit["served_micro"], credit["ledger_micro"], credit["served_fleet_micro"],
                        credit["ledger_fleet_micro"], credit["fleet_rated_s"]))
        for sw in switches:
            db.execute("INSERT OR REPLACE INTO shadow_switch (machine_id, at, side, from_models, to_models, down_s, down_basis,"
                       " down_micro) VALUES (?,?,?,?,?,?,?,?)", (machine_id, sw["at"], sw["side"], json.dumps(sw["from"]),
                                                                 json.dumps(sw["to"]), sw["down_s"], sw["down_basis"], sw["down_micro"]))
        if joined and new.get("row") and new.get("row_key") == key:   # the same answer as the last check: one longer row
            db.execute("UPDATE shadow_record SET last_at = ?, checks = checks + 1, pick_micro_per_day = ?, pick_machines = ?,"
                       " served_micro_per_day = ?, ledger_micro_per_day = ?, why = ?, served_fleet_micro_per_day = ?,"
                       " ledger_fleet_micro_per_day = ? WHERE id = ?", (now,) + rates + (new["row"],))
        else:
            cur = db.execute("INSERT INTO shadow_record (machine_id, first_at, last_at, checks, counted, served, pick, ledger,"
                             " differ, fits, on_disk, pick_micro_per_day, pick_machines, served_micro_per_day,"
                             " ledger_micro_per_day, why, served_fleet_micro_per_day, ledger_fleet_micro_per_day, blocked)"
                             " VALUES (?,?,?,1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                             (machine_id, now, now, int(rec["up"]), json.dumps(rec["served"]), json.dumps(rec["pick"]),
                              json.dumps(rec["ledger"]), int(rec["differ"]), _flag(rec["fits"]), _flag(rec["on_disk"])) + rates
                             + (rec["blocked"],))
            new["row"], new["row_key"] = cur.lastrowid, key
        if now - (new.get("pruned_at") or 0) >= PRUNE_EVERY_S:
            prune(db, machine_id, now)
            new["pruned_at"] = now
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
    raw = dict(_sums(db, mid, ">=", lo), **{"from": lo})
    if span is None:   # since shadow started: the rows still kept, plus what the pruned ones added up to
        kept = db.execute("SELECT " + ", ".join(TOTAL_COLS) + " FROM shadow_total WHERE machine_id = ?", (mid,)).fetchone()
        for c, v in zip(TOTAL_COLS, kept or ()):
            raw[c] += v
    for c in COUNTS:
        raw[c] = int(raw[c])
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
    fleet = raw["fleet_rated_s"] > 0   # null on rows from before fleet pricing
    out["fleet_rated_hours"] = round(raw["fleet_rated_s"] / 3600, 2)
    out["served_fleet_est_micro"] = round(raw["served_fleet_micro"] - raw["served_down_micro"]) if fleet else None
    out["ledger_fleet_est_micro"] = round(raw["ledger_fleet_micro"] - raw["ledger_down_micro"]) if fleet else None
    for side in SIDES:
        out[side + "_switches"] = raw[side + "_switches"]
        out[side + "_down_s"] = round(raw[side + "_down_s"], 1)
        out[side + "_down_micro"] = round(raw[side + "_down_micro"])
    return out


def _recent(db, mid):
    """The newest run-length rows of the record for one Mac, newest first."""
    cols = ("first_at", "last_at", "checks", "counted", "served", "pick", "ledger", "differ", "fits", "on_disk",
            "pick_micro_per_day", "pick_machines", "served_micro_per_day", "ledger_micro_per_day", "why", "blocked",
            "served_fleet_micro_per_day", "ledger_fleet_micro_per_day")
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


def fleet_totals(w):
    """The fleet's money over one window, from the summed figures `w`: what the Macs served, what the ledger's plan would
    have earned priced with the same fleet adjustment on both sides, and the same plan priced with the plain medians. The
    adjusted pair covers only the time fleet pricing was recorded (fleet_rated_hours), None before that. diff_micro is the
    adjusted ledger minus served."""
    if not w or w["served_fleet_est_micro"] is None:
        return {"served_micro": None, "ledger_micro": None, "ledger_unadjusted_micro": w["ledger_est_micro"] if w else None,
                "diff_micro": None, "diff_pct": None, "hours": w["fleet_rated_hours"] if w else None}
    s, l = w["served_fleet_est_micro"], w["ledger_fleet_est_micro"]
    return {"served_micro": s, "ledger_micro": l, "ledger_unadjusted_micro": w["ledger_est_micro"], "diff_micro": l - s,
            "diff_pct": round(100 * (l - s) / s, 1) if s > 0 else None, "hours": w["fleet_rated_hours"]}


def summary(db, now, ids=None, names=None):
    """The comparison for GET /v1/fleet/shadow: per Mac and in total, over the last 24 hours, the last 7 days and since
    shadow started. `ids`: the Macs to list (default: every Mac with a shadow record)."""
    _ready(db)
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
            "fleet": {k: fleet_totals(total[k]) for k, _ in WINDOWS},
            "earnings_through": through, "network": {"ok": net["ok"], "as_of": net["as_of"], "error": net["error"]},
            "assumed_load_s": ASSUMED_LOAD_S, "min_gap_s": MIN_GAP_S, "step_s": SLOT_S, "keep_s": KEEP_S,
            "basis": "Estimates use Darkbloom's public median earnings a day for each Mac's chip and model (the fleet totals also"
                     " adjust both sides for how many of our Macs share a model); a Mac serving"
                     " several models counts as its best-paid one. Each switch is charged the model's load time as Darkbloom"
                     " measured it on that Mac, or %d seconds where it has no measurement. The ledger leaves a Mac alone"
                     " while it serves more than one model or Darkbloom's autopilot is on." % ASSUMED_LOAD_S}
