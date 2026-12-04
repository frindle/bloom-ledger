"""Settings the owner pinned per Mac, and the check that compares them with what each Mac reports (stdlib only).

The ledger itself never touches a Mac. It stores the values the owner wants, compares them with the latest now-snapshot's
"settings" part, and shows the command the owner can run on the Mac to put a value back. Only for a Mac that has auto-restore
on (its own control.json AND the per-Mac switch here) does it also list the drifted keys from the restore table
(lib/bloom_restorable.py) in the reply to that Mac's status post; the Mac's client re-checks them and runs the commands.
Nothing is pinned by default, so a new install raises no settings alerts until the owner pins."""
import json
import re
import sqlite3

import bloom_restorable as RB

SCOPES = ("provider", "sandbox")
TABLE = ("CREATE TABLE IF NOT EXISTS pinned_settings (machine_id TEXT NOT NULL, scope TEXT NOT NULL, key TEXT NOT NULL, "
         "value_json TEXT NOT NULL, pinned_at REAL NOT NULL, PRIMARY KEY (machine_id, scope, key))")
MODE_TABLE = ("CREATE TABLE IF NOT EXISTS restore_mode (machine_id TEXT PRIMARY KEY, mode TEXT NOT NULL, updated_at REAL NOT NULL)")
EVENT_TABLE = ("CREATE TABLE IF NOT EXISTS restore_events (machine_id TEXT NOT NULL, at TEXT NOT NULL, key TEXT NOT NULL, "
               "outcome TEXT NOT NULL, seconds REAL, received_at REAL NOT NULL, PRIMARY KEY (machine_id, at, key))")
EVENT_KEEP_S = 90 * 86400
OUTCOME = re.compile(r"^(ok|failed|skipped:[a-z-]{1,40})$")
HOW = "install it with --auto-restore to allow automatic restore"
RESTART_NOTE = ("Darkbloom applies provider.toml changes at its next restart, so a just-changed file can show the new value "
                "before the running daemon uses it.")


def create_table(db):
    db.execute(TABLE)
    db.execute(MODE_TABLE)
    db.execute(EVENT_TABLE)


def fix_command(scope, key, values):
    """The exact command that sets `key` back, or None when the restore table has none. It comes from the same table the
    Mac's client runs from, so the command shown and the command run cannot differ. `values` is {key: value} for this scope
    (a row that sets several keys together, like the egress caps, needs all of them)."""
    return RB.fix_command(scope, key, values if isinstance(values, dict) else {})


def _values(have, want):
    """What a Mac would be set to: its reported values with the pinned ones on top."""
    v = dict(have or {})
    v.update(want or {})
    return v


def same(a, b):
    """Equal values of the same kind (True is not 1)."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    return a == b


def _reported(db):
    """Per Mac: (received_at, {scope: {key: value}} or None), from the latest now-snapshots."""
    out = {}
    try:
        rows = db.execute("SELECT machine_id, received_at, snapshot FROM machine_now").fetchall()
    except sqlite3.OperationalError:
        return out
    for mid, at, snap in rows:
        try:
            s = (json.loads(snap) or {}).get("settings")
        except ValueError:
            s = None
        if isinstance(s, dict):
            s = {sc: s[sc] for sc in SCOPES if isinstance(s.get(sc), dict)}
        else:
            s = None
        out[mid] = (at, s)
    return out


def pins(db):
    """Per Mac: {scope: {key: value}}."""
    create_table(db)
    out = {}
    for mid, sc, k, vj in db.execute("SELECT machine_id, scope, key, value_json FROM pinned_settings ORDER BY machine_id, scope, key"):
        try:
            out.setdefault(mid, {}).setdefault(sc, {})[k] = json.loads(vj)
        except ValueError:
            continue
    return out


def _put(db, mid, scope, key, value, now):
    db.execute("INSERT INTO pinned_settings (machine_id, scope, key, value_json, pinned_at) VALUES (?,?,?,?,?) "
               "ON CONFLICT(machine_id, scope, key) DO UPDATE SET value_json = excluded.value_json, pinned_at = excluded.pinned_at",
               (mid, scope, key, json.dumps(value), now))


def keep_all(db, mid, now):
    """Pin every setting this Mac reports right now. Returns how many."""
    create_table(db)
    rep = _reported(db).get(mid, (None, None))[1] or {}
    n = 0
    for sc in SCOPES:
        for k, v in (rep.get(sc) or {}).items():
            _put(db, mid, sc, k, v, now)
            n += 1
    db.commit()
    return n


def use_everywhere(db, mid, scope, key, now):
    """Pin `key` at the value `mid` reports on every Mac that reports the key. Returns how many Macs, or 0 when `mid`
    does not report it."""
    create_table(db)
    rep = _reported(db)
    mine = (rep.get(mid, (None, None))[1] or {}).get(scope) or {}
    if key not in mine:
        return 0
    n = 0
    for other, (_, s) in rep.items():
        if key in ((s or {}).get(scope) or {}):
            _put(db, other, scope, key, mine[key], now)
            n += 1
    db.commit()
    return n


def unpin(db, mid, scope, key):
    create_table(db)
    cur = db.execute("DELETE FROM pinned_settings WHERE machine_id = ? AND scope = ? AND key = ?", (mid, scope, key))
    db.commit()
    return cur.rowcount > 0


def drift(db, now, max_age_s, only=None):
    """One dict per pinned key that differs from, or is missing in, the latest settings a Mac reported within `max_age_s`.
    A Mac whose client reports no settings at all is skipped. `only` limits it to one machine id."""
    out = []
    try:
        pinned = pins(db)
    except sqlite3.OperationalError:
        return out
    rep = _reported(db)
    for mid in sorted(pinned):
        if only is not None and mid != only:
            continue
        at, s = rep.get(mid, (None, None))
        if s is None or at is None or now - at > max_age_s:
            continue
        for sc in SCOPES:
            have = s.get(sc) or {}
            for k, want in sorted((pinned[mid].get(sc) or {}).items()):
                if k not in have or not same(want, have[k]):
                    out.append({"machine_id": mid, "scope": sc, "key": k, "expected": want,
                                "actual": have.get(k), "scope": sc,
                                "fix": fix_command(sc, k, _values(have, pinned[mid].get(sc)))})
    return out


# ---- automatic restore: the per-Mac switch, what is sent, and what came back ----

def _snapshot(db, mid):
    try:
        row = db.execute("SELECT snapshot FROM machine_now WHERE machine_id = ?", (mid,)).fetchone()
        snap = json.loads(row[0]) if row else None
    except (sqlite3.OperationalError, ValueError):
        return None
    return snap if isinstance(snap, dict) else None


def mac_allows_restore(snap):
    """True when the Mac's last status post says its control.json allows auto-restore."""
    ctl = snap.get("control") if isinstance(snap, dict) else None
    return isinstance(ctl, dict) and ctl.get("auto_restore") is True


def restore_mode(db, mid):
    """'on' or 'off' for one Mac (off by default)."""
    create_table(db)
    row = db.execute("SELECT mode FROM restore_mode WHERE machine_id = ?", (mid,)).fetchone()
    return "on" if row and row[0] == "on" else "off"


def restore_on(db, mid):
    """Auto-restore is on for this Mac only when the owner switched it on here AND the Mac's own control.json allows it."""
    return restore_mode(db, mid) == "on" and mac_allows_restore(_snapshot(db, mid))


def restore_items(db, mid, now, max_age_s=180):
    """The reply for a status post: [{"key", "expected"}] for the Mac's drifted pinned keys that are in the restore table
    with a value that passes the table's check. A row that sets several keys together is sent with all of them (pinned
    value, else the Mac's own). Empty unless auto-restore is on for this Mac."""
    if not restore_on(db, mid):
        return []
    pinned = pins(db).get(mid, {})
    rep = (_reported(db).get(mid) or (None, None))[1] or {}
    out, seen = [], set()
    for d in drift(db, now, max_age_s, only=mid):
        a = RB.action_for(d["scope"], d["key"])
        if a is None or a["id"] in seen:
            continue
        seen.add(a["id"])
        vals = _values(rep.get(d["scope"]), pinned.get(d["scope"]))
        items = [{"key": k, "expected": vals[k]} for k in sorted(a["keys"]) if k in vals]
        if RB.build(items):
            out += items
    return out


def set_restore(db, mid, mode, now):
    """(status, object) for the per-Mac switch. 'on' needs a Mac that has allowed it in its own control.json."""
    if mode not in ("on", "off"):
        return (400, {"error": "bad request"})
    if mode == "on" and not mac_allows_restore(_snapshot(db, mid)):
        return (409, {"error": "this Mac has not turned automatic restore on: " + HOW})
    create_table(db)
    db.execute("INSERT INTO restore_mode (machine_id, mode, updated_at) VALUES (?,?,?) "
               "ON CONFLICT(machine_id) DO UPDATE SET mode = excluded.mode, updated_at = excluded.updated_at", (mid, mode, now))
    db.commit()
    return (200, {"id": mid, "restore": mode})


def record_restore(db, mid, rs, now):
    """Keep one row per reported attempt (the same attempt reported twice is one row). Returns True when one was added."""
    if not isinstance(rs, dict):
        return False
    at, key, out, sec = rs.get("at"), rs.get("key"), rs.get("outcome"), rs.get("seconds")
    if not (isinstance(at, str) and 0 < len(at) <= 40 and key in RB.RESTORABLE and isinstance(out, str) and OUTCOME.match(out)):
        return False
    sec = sec if isinstance(sec, (int, float)) and not isinstance(sec, bool) and 0 <= sec < 1e6 else None
    create_table(db)
    cur = db.execute("INSERT OR IGNORE INTO restore_events (machine_id, at, key, outcome, seconds, received_at) VALUES (?,?,?,?,?,?)",
                     (mid, at, key, out, sec, now))
    db.execute("DELETE FROM restore_events WHERE received_at < ?", (now - EVENT_KEEP_S,))
    db.commit()
    return cur.rowcount > 0


def last_restore(db, mid):
    create_table(db)
    row = db.execute("SELECT at, key, outcome, seconds FROM restore_events WHERE machine_id = ? ORDER BY received_at DESC, rowid DESC LIMIT 1",
                     (mid,)).fetchone()
    return None if row is None else {"at": row[0], "key": row[1], "outcome": row[2], "seconds": row[3]}


def failed_twice(db, mid, keys):
    """True when the last two real attempts (ok or failed, not skipped) for any of `keys` both failed."""
    create_table(db)
    marks = ",".join("?" * len(keys))
    rows = db.execute("SELECT outcome FROM restore_events WHERE machine_id = ? AND key IN (%s) AND outcome IN ('ok','failed') "
                      "ORDER BY at DESC LIMIT 2" % marks, (mid, *keys)).fetchall()
    return len(rows) == 2 and all(r[0] == "failed" for r in rows)


def _sandbox_heal(snap):
    """Read-only: whether this Mac's own control.json has sandbox_heal on (None when its client does not report it yet)."""
    blk = snap.get("sandbox_watch") if isinstance(snap, dict) else None
    if not isinstance(blk, dict):
        return {"reported": False, "enabled": False, "state": None, "last_fix": None}
    return {"reported": True, "enabled": blk.get("enabled") is True, "state": (blk.get("reenroll") or {}).get("state"),
            "last_fix": blk.get("last_fix")}


def view(db, now, ids, names):
    """What the Machines page shows: per Mac, one row per reported or pinned setting."""
    pinned = pins(db)
    rep = _reported(db)
    macs = []
    for mid in ids:
        at, s = rep.get(mid, (None, None))
        mine = pinned.get(mid, {})
        rows = []
        for sc in SCOPES:
            have = (s or {}).get(sc) or {}
            want = mine.get(sc) or {}
            for k in sorted(set(have) | set(want)):
                status = ("unchecked" if k not in want else "missing" if k not in have
                          else "matches" if same(want[k], have[k]) else "differs")
                rows.append({"scope": sc, "key": k, "value": have.get(k), "reported": k in have, "pinned": k in want,
                             "pinned_value": want.get(k), "status": status,
                             "fix": fix_command(sc, k, _values(have, want)) if status in ("differs", "missing") else None,
                             "hint": RB.hint(sc, k) if status in ("differs", "missing") else None})
        snap = _snapshot(db, mid)
        macs.append({"id": mid, "name": names.get(mid) or mid, "reports": s is not None,
                     "age_s": None if at is None else max(0, int(now - at)), "rows": rows,
                     "restore": {"mac_allows": mac_allows_restore(snap), "mode": restore_mode(db, mid), "last": last_restore(db, mid)},
                     "sandbox_heal": _sandbox_heal(snap)})
    return {"machines": macs, "note": RESTART_NOTE}


def post(path, body, db, ids, now):
    """(status, object) for POST /v1/settings/pins/keep, /all and /remove, and /v1/settings/restore.
    Body: id for keep; id, scope and key for all and remove; id and mode (on or off) for restore."""
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        data = None
    mid = data.get("id") if isinstance(data, dict) else None
    if not isinstance(mid, str):
        return (400, {"error": "bad request"})
    if mid not in ids:
        return (404, {"error": "unknown machine"})
    if path == "/v1/settings/restore":
        return set_restore(db, mid, data.get("mode"), now)
    if path == "/v1/settings/pins/keep":
        n = keep_all(db, mid, now)
        return (200, {"id": mid, "pinned": n}) if n else (409, {"error": "this Mac reports no settings yet"})
    scope, key = data.get("scope"), data.get("key")
    if scope not in SCOPES or not isinstance(key, str) or not key:
        return (400, {"error": "bad request"})
    if path == "/v1/settings/pins/all":
        n = use_everywhere(db, mid, scope, key, now)
        return (200, {"id": mid, "macs": n}) if n else (409, {"error": "this Mac does not report that setting"})
    if path == "/v1/settings/pins/remove":
        return (200, {"id": mid, "removed": unpin(db, mid, scope, key)})
    return (404, {"error": "not found"})
