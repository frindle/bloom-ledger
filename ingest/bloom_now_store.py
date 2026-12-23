"""The "Now" status view: the latest snapshot each Mac sent to POST /v1/status/now, one row per machine (no history).

The body is re-filtered against the same allowlist the Mac builds from, so an unknown or oversized field never reaches the
table or the page, whatever a client sends. GET /v1/status/now lists every known machine with its age and whether it is stale."""
import json
import re
import sqlite3

import bloom_actions as AC
import bloom_accounting_localwork as LW
import bloom_accounting_report as RP
import bloom_client_update as CU
import bloom_fans_store as FANS
import bloom_ssd_health as SSDH

STALE_S = 180
MAX_BODY = 16384
SCHEMA = """CREATE TABLE IF NOT EXISTS machine_now (machine_id TEXT PRIMARY KEY, received_at REAL NOT NULL, snapshot TEXT NOT NULL)"""

STR = "str"
NUM = "num"
BOOL = "bool"
STRS = "strs"
NSTRS = "strs?"   # a list of strings, or None when the field is absent or not a list (unknown, not empty)
_STATES = ("serving", "idle", "loading", "off", "unknown")

SPEC = {
    "v": NUM, "sent_at": STR,
    "darkbloom": {
        "state": STR, "state_file": STR, "state_age_s": NUM, "inference_active": BOOL, "load_transition_active": BOOL,
        "version": STR, "started_at": STR, "uptime_s": NUM,
        "warm_models": STRS, "serving": STRS, "advertised": STRS, "enabled_at_start": STRS,
        "models": [{"model": STR, "state": STR, "running": NUM, "waiting": NUM}],
        "coordinator": {"connected": BOOL, "since": STR, "last_request_at": STR},
        "lifecycle": STR, "model_switch": STR,
        "slots": [{"model": STR, "state": STR}],
        "autopilot": {"enabled": BOOL, "paused": BOOL, "active": BOOL, "observe_only": BOOL, "enrolled": BOOL, "phase": STR,
                      "selected_n": NUM, "resident": NSTRS,   # Darkbloom's own autopilot, from its state file
                      "operation": {"id": STR, "kind": STR, "reason": STR, "from": STRS, "to": STRS, "result": STR,
                                    "started_at": STR, "finished_at": STR}},   # (bloom_advice, bloom_autopilot_journal)
    },
    "restore": {"at": STR, "key": STR, "outcome": STR, "seconds": NUM},
    "recover": {"enabled": BOOL, "state": STR, "phase": STR, "condition": STR, "waiting_for": STR, "tries": NUM, "failed_tries": NUM,
                "held_s": NUM, "next_at": STR, "last": {"at": STR, "outcome": STR, "condition": STR, "seconds": NUM}},   # client/bloom_recover.py
    "reach": {"local_name": "local_name", "lan_ip": "ipv4", "vpn_ip": "ipv4", "screen_sharing": BOOL},
    "action": {"id": "action_id", "name": "action_name", "outcome": "action_outcome", "at": STR, "seconds": NUM},
    "control": {"enabled": BOOL, "auto_restore": BOOL, "auto_recover": BOOL, "remote_actions": BOOL, "state": STR, "waiting_for": STR, "target": STRS,
                "last": {"at": STR, "outcome": STR, "models": STRS, "seconds": NUM}, "on_disk": STRS, "slots": NUM},
    "gauge": {"mode": STR, "left_off": STR, "agent_changes": BOOL, "selected": NUM, "available": NUM, "automatic": STR, "pinned": BOOL, "blocked": NUM,
              "models": [{"model": STR, "plan": BOOL, "usd_h": NUM, "low": NUM, "high": NUM, "tier": STR, "switchable": BOOL,
                          "warm_usd_h": NUM, "warm_h": NUM, "requests": NUM}]},
    "memory": {"total_gb": NUM, "gpu_active_gb": NUM, "free_for_load_gb": NUM},
    "sampler": {"ts": STR, "watts": NUM, "gpu_pct": NUM, "state": STR, "other_procs": STRS, "sandbox_jobs": NUM},
    "sandbox": {"state": STR, "status_age_s": NUM, "mode": STR, "session": STR, "jobs_running": NUM, "version": STR,
                "updating": BOOL, "disks_online": BOOL, "pause_reason": STR, "image_fetch": STR,
                "disk": {"free_bytes": NUM, "floor_bytes": NUM, "volume_bytes": NUM, "images": NUM, "image_bytes": NUM, "root_volume": BOOL},
                "cache": {"state": STR, "used_bytes": NUM, "max_bytes": NUM, "room_bytes": NUM},
                "workspaces": {"count": NUM, "reserved_bytes": NUM, "room_bytes": NUM, "max_bytes": NUM},
                "slots": {"linux": {"free": NUM, "total": NUM}, "macos": {"free": NUM, "total": NUM}}},
    "settings": "settings",
    "trace": "trace",
    "host": {"uptime_s": NUM, "macos": STR, "bloomgauge": BOOL, "bloomgauge_auto": BOOL, "chip": STR},
    "local_models": "local_models",
    "models_share": "models_share",     # client/bloom_models_share.py status_block: an enum, a path kind, counts, ages
    "sandbox_guard": "sandbox_guard",   # client/bloom_sandbox_guard.py; None when the Mac sends none
    "sandbox_watch": "sandbox_watch",   # client/bloom_sandbox_watch.py; None when the Mac sends none
}


MAX_LOCAL_MODELS = 64


def _local_models(v):
    """[{"model", "need_gb"}] for the models on the Mac's disk (what the model advice may recommend); [] when not sent.
    A row also carries "load_s" when Darkbloom measured how long the model takes to load on that Mac (bloom_shadow)."""
    out = []
    for r in v[:MAX_LOCAL_MODELS] if isinstance(v, list) else []:
        if isinstance(r, dict) and isinstance(r.get("model"), str) and 0 < len(r["model"]) <= 120:
            row = {"model": r["model"], "need_gb": _clean(r.get("need_gb"), NUM)}
            load = _clean(r.get("load_s"), NUM)
            if load is not None and 0 < load <= 3600:
                row["load_s"] = load
            out.append(row)
    return out


GUARD_SPEC = {"on": BOOL, "gb_24h": NUM, "window_h": NUM, "paused_by_guard": BOOL, "last_action": STR, "last_action_at": STR,
              "pause_gb": NUM, "resume_gb": NUM}


def _guard(v):
    """The write guard's part, or None unless it is a valid one from a Mac with the guard on."""
    g = _clean(v, GUARD_SPEC)
    if not g or g["on"] is not True or not all(isinstance(g[k], (int, float)) and 0 <= g[k] < 1e7 for k in ("gb_24h", "window_h")):
        return None
    if g["last_action"] not in ("pause", "resume", "error"):
        g["last_action"] = g["last_action_at"] = None
    return g


SETTING_KEY = re.compile(r"^[a-z0-9_.]{1,64}$")
MAX_SETTING_KEYS = 40


def _flat(v):
    """A flat map of short key -> bool, number or short string; anything else is dropped."""
    out = {}
    for k, x in (v.items() if isinstance(v, dict) else ()):
        if len(out) >= MAX_SETTING_KEYS:
            break
        if not isinstance(k, str) or not SETTING_KEY.match(k):
            continue
        if isinstance(x, bool) or (isinstance(x, (int, float)) and x == x and abs(x) < 1e15) or (isinstance(x, str) and len(x) <= 40):
            out[k] = x
    return out


HOSTNAME = re.compile(r"^[A-Za-z0-9-]{1,63}\.local\Z")
IPV4 = re.compile(r"^(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(\.(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3}\Z")
_STRICT = {"local_name": HOSTNAME, "ipv4": IPV4}


def _clean(v, spec):
    if isinstance(spec, dict):
        return {k: _clean(v.get(k), s) for k, s in spec.items()} if isinstance(v, dict) else None
    if isinstance(spec, list):
        return [r for r in (_clean(x, spec[0]) for x in v[:16]) if r] if isinstance(v, list) else []
    if spec in _STRICT:   # a name or address: exactly the expected shape, else dropped
        return v if isinstance(v, str) and _STRICT[spec].match(v) else None
    if spec in ("action_id", "action_name", "action_outcome"):
        ok = (AC.ID_RE.match(v or "") if spec == "action_id" else v in AC.ACTIONS if spec == "action_name"
              else AC.OUTCOME_RE.match(v or "")) if isinstance(v, str) else False
        return v if ok else None
    if spec == "models_share":
        import bloom_share_alerts as SHA
        return SHA.clean(v)
    if spec == "sandbox_watch":
        import bloom_sandbox_alerts as SWA   # late: it imports the Pushover module
        return SWA.clean(v)
    if spec == "sandbox_guard":
        return _guard(v)
    if spec == "local_models":
        return _local_models(v)
    if spec == "settings":   # {"provider": flat, "sandbox": flat}; None when the Mac's client reports no settings
        return {sc: _flat(v.get(sc)) for sc in ("provider", "sandbox")} if isinstance(v, dict) else None
    if spec == STR:
        return v[:120] if isinstance(v, str) else None
    if spec == NUM:
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) < 1e15 else None
    if spec == "trace":
        rows = []
        for r in v[-60:] if isinstance(v, list) else []:
            if isinstance(r, list):
                rows.append([_clean(x, NUM) for x in (r + [None, None, None])[:3]])
        return rows
    if spec == BOOL:
        return v if isinstance(v, bool) else None
    if spec == NSTRS:
        return [x[:120] for x in v[:16] if isinstance(x, str)] if isinstance(v, list) else None
    return [x[:120] for x in v[:16] if isinstance(x, str)] if isinstance(v, list) else []


def sanitize(obj):
    """The allowlisted snapshot, or None when the body is not a snapshot object."""
    if not isinstance(obj, dict) or not isinstance(obj.get("darkbloom"), dict):
        return None
    snap = _clean(obj, SPEC)
    if snap["darkbloom"].get("state") not in _STATES:
        snap["darkbloom"]["state"] = "unknown"
    snap["fans_sent"] = "fans" in obj   # the fans go to bloom_fans_store; only whether the client sends them is kept (fans-missing)
    return snap


def post(db, machine_id, body, now):
    """(status, reply) for one POST from an already-authenticated machine. Keeps only the latest snapshot."""
    if len(body) > MAX_BODY:
        return (413, {"error": "too large"})
    try:
        snap = sanitize(json.loads(body))
    except ValueError:
        snap = None
    if snap is None:
        return (400, {"error": "send a status snapshot object"})
    db.execute(SCHEMA)
    db.execute("INSERT INTO machine_now (machine_id, received_at, snapshot) VALUES (?,?,?) "
               "ON CONFLICT(machine_id) DO UPDATE SET received_at = excluded.received_at, snapshot = excluded.snapshot",
               (machine_id, now, json.dumps(snap, sort_keys=True)))
    db.commit()
    reply = {"ok": True}
    try:   # an auto-restore attempt the Mac reports, and the drifted settings it may put back (only when switched on for it)
        import bloom_settings_pins as SP
        SP.record_restore(db, machine_id, snap.get("restore"), now)
        items = SP.restore_items(db, machine_id, now, STALE_S)
        if items:
            reply["restore"] = items
    except Exception:   # noqa: BLE001 - never fail a status post over this
        pass
    try:   # the result of a control-panel action the Mac ran, and the one queued action it may run next (only when switched on)
        import bloom_remote as RMT
        RMT.record(db, machine_id, snap.get("action"), now)
        act = RMT.reply_action(db, machine_id, now)
        if act:
            reply["action"] = act
    except Exception:   # noqa: BLE001
        pass
    try:   # the model this Mac should switch to: only for a Mac that opted in and is set to `auto` (bloom_advice)
        import bloom_advice as ADV
        tgt = ADV.target(db, machine_id, snap, now)
        if tgt:
            reply["target"] = tgt
    except Exception:   # noqa: BLE001
        pass
    try:   # the Autopilot change journal: what Darkbloom's Autopilot changed on this Mac (bloom_autopilot_journal)
        import bloom_autopilot_journal as APJ
        APJ.record(db, machine_id, snap, now)
    except Exception:   # noqa: BLE001
        pass
    try:   # shadow mode: what automatic switching would have done, kept for every Mac. Nothing of it goes in the reply.
        import bloom_shadow as SH
        if SH.enabled():
            SH.record(db, machine_id, snap, now)
    except Exception:   # noqa: BLE001
        pass
    return (200, reply)


def earned_today(db, ids, today, settings, day_tz="UTC"):
    """{machine_id: {earned_micro, gpu_micro, sandbox_micro, cost_micro, net_micro}} for the accounting day `today`, from the
    same day_rows the report uses (earnings split GPU / Sandbox by kind; power cost from the minutes x the rate settings).
    cost_micro and net_micro are None when no price is set."""
    cost = RP.minute_costs(settings)
    out = {}
    for mid in ids:
        rows = RP.day_rows(db, day_tz, today, today, machine=mid, settings=settings, cost=cost)
        r = rows[0] if rows else {}
        earned, c = r.get("earned_micro", 0), r.get("cost_micro", 0 if settings and not rows else None)
        out[mid] = {"earned_micro": earned, "gpu_micro": r.get("gpu_micro", 0), "sandbox_micro": r.get("sandbox_micro", 0),
                    "cost_micro": c, "net_micro": None if c is None else earned - c}
    return out


USE_WINDOW_H = 24


SANDBOX_FRESH_S = 180   # a Sandbox agent reading older than this is not "now"; the per-minute sampler value is used instead


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _count(v):
    return _num(v) and v >= 0


def _used(slots, kind):
    """(used, total) for one slot kind from {"free", "total"}; (None, None) when either number is missing or negative."""
    s = slots.get(kind) if isinstance(slots, dict) else None
    if not isinstance(s, dict) or not _count(s.get("total")) or not _count(s.get("free")):
        return None, None
    return max(0, int(s["total"] - s["free"])), int(s["total"])


def sandbox_now(snap, post_age=0):
    """{jobs, linux_used, linux_total, macos_used, macos_total, mode, age_s} from the snapshot's sandbox block; None for
    any part that is missing. used = total - free, never below 0. jobs is the larger of the agent's jobs_running and the
    slots in use: the agent can report 0 jobs while its slots are busy, and busy slots are what the Sandbox page shows.
    age_s is how old the agent's reading is now: its age when the Mac posted plus post_age, the post's own age. fresh is
    the one freshness rule for every view (age_s known and at most SANDBOX_FRESH_S). jobs,
    the slot figures and the mode are given only for a fresh reading (age_s known and at most SANDBOX_FRESH_S): an older
    one says nothing about now. Negative numbers count as missing."""
    sb = snap.get("sandbox") if isinstance(snap, dict) else None
    sb = sb if isinstance(sb, dict) else {}
    age = int(sb["status_age_s"]) + max(0, int(post_age or 0)) if _count(sb.get("status_age_s")) else None
    fresh = age is not None and age <= SANDBOX_FRESH_S
    slots = sb.get("slots") if fresh else None
    lu, lt = _used(slots, "linux")
    mu, mt = _used(slots, "macos")
    counts = [int(sb["jobs_running"])] if fresh and _count(sb.get("jobs_running")) else []
    if lu is not None or mu is not None:
        counts.append((lu or 0) + (mu or 0))
    return {"jobs": max(counts) if counts else None,
            "linux_used": lu, "linux_total": lt, "macos_used": mu, "macos_total": mt,
            "mode": sb["mode"] if fresh and isinstance(sb.get("mode"), str) and sb["mode"] else None,
            "age_s": age, "fresh": fresh}


def sandbox_state(snap, post_age=0):
    """The one place that works out the Sandbox figures for a Mac, for the full view (use_for, view) and the light one
    (sandbox_light): sandbox_now's fields plus jobs, settled. snap is the parsed snapshot while the Mac's own post is fresh,
    else None (never posted, or offline): then every figure is None, never 0. jobs is the live count for a fresh agent
    reading, else the per-minute sampler value while the post is fresh, else None."""
    live = sandbox_now(snap, post_age if snap is not None else 0)
    jobs = live["jobs"]
    sa = snap.get("sampler") if isinstance(snap, dict) else None
    if jobs is None and isinstance(sa, dict) and _count(sa.get("sandbox_jobs")):
        jobs = int(sa["sandbox_jobs"])
    return {**live, "jobs": jobs}


def use_for(db, mid, now, snap=None, post_age=0):
    """{"window_h", "minutes", "busy_frac", "sandbox_frac", "sandbox_jobs_now", "sandbox_now"} from the Mac's reported minutes
    in the last 24 h: busy_frac = share of minutes in which Darkbloom produced tokens, sandbox_frac = share with a Sandbox job
    running. sandbox_jobs_now and sandbox_now come from sandbox_state (None when not known). None when the Mac has no
    reported minute in the window (the page then says "No figures yet"; view() still carries sandbox_now)."""
    lo = int(now) - USE_WINDOW_H * 3600
    n, busy, sbx = db.execute("SELECT COUNT(*), COALESCE(SUM(COALESCE(tokens_delta, 0) > 0), 0), COALESCE(SUM(sandbox_jobs > 0), 0)"
                              " FROM power_minutes WHERE machine_id = ? AND ts >= ? AND power_ok", (mid, lo)).fetchone()
    if not n:
        return None
    live = sandbox_state(snap, post_age)
    return {"window_h": USE_WINDOW_H, "minutes": n, "busy_frac": round(busy / n, 4), "sandbox_frac": round(sbx / n, 4),
            "sandbox_jobs_now": live["jobs"], "sandbox_now": live}


def sandbox_light(db, now, ids):
    """GET /v1/now/sandbox: {"at", "fresh_s", "machines": [{machine_id, jobs, fresh, linux_used, linux_total, macos_used,
    macos_total, mode, age_s}]}, one row per id, from the stored snapshots only (no minutes, no earnings, no advice), so it is
    cheap enough for the pages to poll every few seconds. Each row is sandbox_state, the same figures the full view carries
    as sandbox_now. A Mac that never posted, or posted longer ago than STALE_S, has every figure None. Only a missing table
    means nothing has reported; any other database error is raised (the route answers 503)."""
    try:
        got = {m: (at, snap) for m, at, snap in db.execute("SELECT machine_id, received_at, snapshot FROM machine_now")}
    except sqlite3.OperationalError as e:
        if "no such table" not in str(e):
            raise
        got = {}
    out = []
    for mid in sorted(ids):
        out.append({"machine_id": mid, **mac_sandbox(got.get(mid, (None, None)), now)})
    return {"at": now, "fresh_s": SANDBOX_FRESH_S, "machines": out}


def mac_sandbox(row, now):
    """sandbox_state for one (received_at, snapshot text) row of machine_now, as the full view and the light view both read it."""
    at, raw = row
    try:
        snap = json.loads(raw) if raw and at is not None and now - at <= STALE_S else None
    except ValueError:
        snap = None
    return sandbox_state(snap, max(0, int(now - at)) if snap is not None else 0)


def view(db, now, known=(), profiles=None, today=None, settings=None):
    """Every machine in `known` (with none given, every machine that has reported), with its latest snapshot (None when
    it never reported), its display name and, when `today` is given, what it earned that day."""
    db.execute(SCHEMA)
    got = {m: (at, snap) for m, at, snap in db.execute("SELECT machine_id, received_at, snapshot FROM machine_now")}
    ids = sorted(set(known) or set(got))
    money = earned_today(db, ids, today, settings) if today else {}
    fresh = {}
    for mid in ids:
        at, snap = got.get(mid, (None, None))
        if at is not None and now - at <= STALE_S and snap:
            try:
                sa = (json.loads(snap) or {}).get("sampler")
            except ValueError:
                sa = None
            if isinstance(sa, dict):
                fresh[mid] = sa.get("other_procs") or []
    day0 = int(now) // 86400 * 86400
    try:
        local = LW.local_state(db, now, ids, day0, fresh)
    except sqlite3.OperationalError:   # no minutes table yet
        local = {}
    try:
        client = CU.status_for(db, ids)
    except sqlite3.OperationalError:
        client = {}
    ssd = {}
    for mid in ids:
        try:
            ssd[mid] = SSDH.overview(db, mid, now)
        except sqlite3.OperationalError:
            ssd[mid] = None
    fans = {}
    for mid in ids:
        try:
            fans[mid] = FANS.latest(db, mid)
        except sqlite3.OperationalError:
            fans[mid] = None
    out = []
    for mid in ids:
        at, snap = got.get(mid, (None, None))
        try:
            snap = json.loads(snap) if snap else None
        except ValueError:
            snap = None
        age = None if at is None else max(0, int(now - at))
        prof = (profiles or {}).get(mid) or {}
        notes = []
        if mid in local and not (at is None or now - at > STALE_S):
            cfg = next((m for m in (settings or {}).get("machines") or [] if m.get("id") == mid), {})
            serving = bool(isinstance(snap, dict) and (snap.get("darkbloom") or {}).get("state") == "serving")
            try:
                notes = LW.notices(db, now, mid, serving, fresh.get(mid), LW.clean_not_wanted(cfg.get("not_wanted_while_serving")))
            except sqlite3.OperationalError:
                notes = []
        live_snap = snap if at is not None and now - at <= STALE_S else None
        sbx = sandbox_state(live_snap, age or 0)   # carried even when the Mac has no minutes yet (use is None)
        try:
            use = use_for(db, mid, now, live_snap, post_age=age or 0)
        except sqlite3.OperationalError:   # no minutes table yet
            use = None
        out.append({"machine_id": mid, "name": prof.get("display_name") or mid, "chip": prof.get("model"),
                    "received_at": at, "age_s": age, "stale": age is None or age > STALE_S, "status": snap,
                    "today": money.get(mid), "local_work": local.get(mid), "notices": notes, "client": client.get(mid),
                    "ssd": ssd.get(mid), "fans": fans.get(mid), "use": use, "sandbox_now": sbx})
    res = {"at": now, "stale_after_s": STALE_S, "machines": out}
    try:   # each Mac's current against recommended model, and the fleet block (bloom_advice)
        import bloom_advice as ADV
        res["fleet"] = ADV.attach(db, now, out)
    except Exception:   # noqa: BLE001 - the status view must answer even if the advice cannot be worked out
        for m in out:
            m.setdefault("advice", None)
    return res
