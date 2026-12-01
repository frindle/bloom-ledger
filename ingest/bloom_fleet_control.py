"""Per-Mac automatic model switching, ledger side: POST /v1/fleet/control stores `auto` or `off` for one Mac.

Off is the default for every Mac. `advice.control` is `unavailable` when the Mac's own status post does not say it turned
switching on at install time (`install.sh --auto-switch`), otherwise the stored mode. `auto` cannot be stored for a Mac
that is `unavailable`, so the switch in the page never promises something the Mac will not do."""
import json

SCHEMA = """CREATE TABLE IF NOT EXISTS fleet_control (machine_id TEXT PRIMARY KEY, mode TEXT NOT NULL, updated_at REAL NOT NULL)"""
MODES = ("auto", "off")
HOW = "install it with --auto-switch to allow automatic switching"


def modes(db):
    db.execute(SCHEMA)
    return {m: mode for m, mode in db.execute("SELECT machine_id, mode FROM fleet_control") if mode in MODES}


def enabled_on_mac(snapshot):
    """True when the Mac's last status post reported switching turned on at install time."""
    ctl = snapshot.get("control") if isinstance(snapshot, dict) else None
    return isinstance(ctl, dict) and ctl.get("enabled") is True


def control_for(db, machine_id, snapshot):
    """auto | off | unavailable for one Mac (snapshot = its latest sanitized status post, or None)."""
    if not enabled_on_mac(snapshot):
        return "unavailable"
    return modes(db).get(machine_id, "off")


def _snapshot(db, machine_id):
    import bloom_now_store as NOW
    db.execute(NOW.SCHEMA)
    row = db.execute("SELECT snapshot FROM machine_now WHERE machine_id = ?", (machine_id,)).fetchone()
    try:
        return json.loads(row[0]) if row else None
    except ValueError:
        return None


def post(db, body, known, now):
    """(status, reply) for a body {"machine_id", "mode"}. `known` is the set of paired machine ids."""
    try:
        req = json.loads(body)
    except ValueError:
        req = None
    mid = req.get("machine_id") if isinstance(req, dict) else None
    mode = req.get("mode") if isinstance(req, dict) else None
    if not isinstance(mid, str) or mode not in MODES:
        return (400, {"error": 'send {"machine_id": ..., "mode": "auto" or "off"}'})
    if mid not in known:
        return (404, {"error": "unknown machine"})
    snap = _snapshot(db, mid)
    if mode == "auto" and not enabled_on_mac(snap):
        return (409, {"error": "this Mac has not turned automatic switching on: " + HOW,
                      "advice": {"control": "unavailable"}})
    db.execute(SCHEMA)
    db.execute("INSERT INTO fleet_control (machine_id, mode, updated_at) VALUES (?,?,?) "
               "ON CONFLICT(machine_id) DO UPDATE SET mode = excluded.mode, updated_at = excluded.updated_at",
               (mid, mode, now))
    db.commit()
    return (200, {"ok": True, "mode": mode, "advice": {"control": control_for(db, mid, snap)}})
