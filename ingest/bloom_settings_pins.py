"""Settings the owner pinned per Mac, and the check that compares them with what each Mac reports (stdlib only).

Read-only toward Darkbloom: the ledger never changes a Mac's settings. It stores the values the owner wants, compares them
with the latest now-snapshot's "settings" part, and shows the command the owner can run on the Mac to put a value back.
Nothing is pinned by default, so a new install raises no settings alerts until the owner pins."""
import json
import sqlite3

SCOPES = ("provider", "sandbox")
TABLE = ("CREATE TABLE IF NOT EXISTS pinned_settings (machine_id TEXT NOT NULL, scope TEXT NOT NULL, key TEXT NOT NULL, "
         "value_json TEXT NOT NULL, pinned_at REAL NOT NULL, PRIMARY KEY (machine_id, scope, key))")
RESTART_NOTE = ("Darkbloom applies provider.toml changes at its next restart, so a just-changed file can show the new value "
                "before the running daemon uses it.")


def create_table(db):
    db.execute(TABLE)


def _fmt_num(v):
    return str(int(v)) if isinstance(v, float) and v == int(v) else repr(v)


def fix_command(scope, key, expected):
    """The exact command that sets `key` back to `expected`, or None when it is not known from this repository.
    Only the Darkbloom cache limit is known; no Sandbox command syntax is documented here, so those stay None."""
    if (scope == "provider" and key == "cache.daily_write_gb" and isinstance(expected, (int, float))
            and not isinstance(expected, bool) and 0 <= expected < 1e15):
        return "darkbloom cache set --daily-write-gb %s && darkbloom restart" % _fmt_num(expected)
    return None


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


def drift(db, now, max_age_s):
    """One dict per pinned key that differs from, or is missing in, the latest settings a Mac reported within `max_age_s`.
    A Mac whose client reports no settings at all is skipped."""
    out = []
    try:
        pinned = pins(db)
    except sqlite3.OperationalError:
        return out
    rep = _reported(db)
    for mid in sorted(pinned):
        at, s = rep.get(mid, (None, None))
        if s is None or at is None or now - at > max_age_s:
            continue
        for sc in SCOPES:
            have = s.get(sc) or {}
            for k, want in sorted((pinned[mid].get(sc) or {}).items()):
                if k not in have or not same(want, have[k]):
                    out.append({"machine_id": mid, "scope": sc, "key": k, "expected": want,
                                "actual": have.get(k), "fix": fix_command(sc, k, want)})
    return out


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
                             "fix": fix_command(sc, k, want.get(k)) if status in ("differs", "missing") else None})
        macs.append({"id": mid, "name": names.get(mid) or mid, "reports": s is not None,
                     "age_s": None if at is None else max(0, int(now - at)), "rows": rows})
    return {"machines": macs, "note": RESTART_NOTE}


def post(path, body, db, ids, now):
    """(status, object) for POST /v1/settings/pins/keep, /all and /remove.
    Body: id for keep; id, scope and key for all and remove."""
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        data = None
    mid = data.get("id") if isinstance(data, dict) else None
    if not isinstance(mid, str):
        return (400, {"error": "bad request"})
    if mid not in ids:
        return (404, {"error": "unknown machine"})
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
