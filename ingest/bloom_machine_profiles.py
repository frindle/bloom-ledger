"""Machine profiles for the ledger Settings page: display name, model and lease fields per machine id (stdlib only).

Stored in the ledger's sqlite index db. A profile is never deleted; removing a machine only sets active to 0, so
every historical row for that machine stays. Money is integer cents, dates are YYYY-MM-DD."""
import datetime as dt
import re

import bloom_ingest

ACQUISITIONS = ("leased", "purchased")
FIELDS = ("display_name", "model", "lease_start", "lease_monthly_cents", "acquisition", "in_service", "purchase_cents",
          "screen_share", "clamshell_url", "fan_min_pct")
# screen_share: optional address that replaces the detected home address in the Screen Sharing link (a host name such as
# mac-1.local, or a dotted-quad IPv4 such as 10.0.0.5). clamshell_url: optional https address of the Mac's Clamshell web
# client (its tunnel hostname or LAN certificate name, such as https://mac-1.example.com). Both empty by default and kept out
# of list_profiles; read them with reach_settings(). fan_min_pct: optional floor for the fan-low alert, a number 0 to 100 (percent
# of each fan's maximum speed); unset = no fan-low alert for that Mac. Read it with fan_floors().
HOST_RE = re.compile(r"^[A-Za-z0-9-]{1,63}(\.[A-Za-z0-9-]{1,63}){0,3}\Z")
CLAMSHELL_RE = re.compile(r"^https://[A-Za-z0-9-]{1,63}(\.[A-Za-z0-9-]{1,63}){0,6}(:\d{1,5})?(/[A-Za-z0-9._~/?=&%-]{0,120})?\Z")
IPV4_RE = re.compile(r"^(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(\.(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3}\Z")


def valid_address(v):
    """True for a dotted-quad IPv4 or a plain host name; anything made only of digits and dots must be a real IPv4."""
    if not isinstance(v, str):
        return False
    if re.fullmatch(r"[0-9.]+", v):
        return bool(IPV4_RE.match(v))
    return bool(HOST_RE.match(v))


def create_table(db):
    db.execute("CREATE TABLE IF NOT EXISTS machine_profiles (machine_id TEXT PRIMARY KEY, display_name TEXT, model TEXT,"
               " lease_start TEXT, lease_monthly_cents INTEGER, active INTEGER NOT NULL DEFAULT 1,"
               " updated_at INTEGER NOT NULL)")
    cols = [r[1] for r in db.execute("PRAGMA table_info(machine_profiles)")]
    if "acquisition" not in cols:
        db.execute("ALTER TABLE machine_profiles ADD COLUMN acquisition TEXT")
    for col, typ in (("in_service", "TEXT"), ("purchase_cents", "INTEGER"), ("screen_share", "TEXT"),
                     ("clamshell_url", "TEXT"), ("fan_min_pct", "REAL")):
        if col not in cols:
            db.execute("ALTER TABLE machine_profiles ADD COLUMN " + col + " " + typ)
    db.commit()


def validate_profile(fields):
    if not isinstance(fields, dict):
        return {"form": "not an object"}
    errors = {}
    for key in fields:
        if key not in FIELDS:
            errors[str(key)] = "unknown field"
    for key in ("display_name", "model"):
        if key in fields:
            v = fields[key]
            if v is not None and not (isinstance(v, str) and v.strip() and len(v) <= 60):
                errors[key] = key + " must be a non-blank string of at most 60 characters"
    for dkey in ("lease_start", "in_service"):
        if dkey not in fields:
            continue
        v = fields[dkey]
        if v is not None:
            try:
                if not isinstance(v, str) or len(v) != 10:
                    raise ValueError(v)
                dt.date.fromisoformat(v)
            except ValueError:
                errors[dkey] = dkey + " must be a valid date like YYYY-MM-DD"
    for ckey in ("lease_monthly_cents", "purchase_cents"):
        if ckey in fields:
            v = fields[ckey]
            if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v <= 0):
                errors[ckey] = ckey + " must be a positive integer"
    if "screen_share" in fields:
        v = fields["screen_share"]
        if v is not None and not valid_address(v):
            errors["screen_share"] = "screen_share must be a host name like mac-1.local or an IPv4 address like 10.0.0.5"
    if "clamshell_url" in fields:
        v = fields["clamshell_url"]
        if v is not None and not valid_clamshell_url(v):
            errors["clamshell_url"] = "clamshell_url must be an https address like https://mac-1.example.com"
    if "fan_min_pct" in fields:
        v = fields["fan_min_pct"]
        if v is not None and not valid_fan_pct(v):
            errors["fan_min_pct"] = "fan_min_pct must be a number from 0 to 100 (percent of the fan's maximum speed)"
    if "acquisition" in fields:
        v = fields["acquisition"]
        if v is not None and v not in ACQUISITIONS:
            errors["acquisition"] = "acquisition must be leased or purchased"
    return errors


def upsert_profile(db, machine_id, fields, now):
    if not isinstance(machine_id, str) or not bloom_ingest.MID_RE.match(machine_id):
        raise ValueError(f"invalid machine_id: {machine_id!r}")
    errors = validate_profile(fields)
    if errors:
        raise ValueError(str(errors))
    create_table(db)
    db.execute("INSERT OR IGNORE INTO machine_profiles (machine_id, updated_at) VALUES (?, ?)", (machine_id, int(now)))
    for key, value in fields.items():
        db.execute("UPDATE machine_profiles SET " + key + " = ? WHERE machine_id = ?",
                   (value.strip() if isinstance(value, str) else value, machine_id))
    db.execute("UPDATE machine_profiles SET active = 1, updated_at = ? WHERE machine_id = ?", (int(now), machine_id))
    db.commit()
    return list_profiles(db)[machine_id]


def deactivate_profile(db, machine_id, now):
    if not isinstance(machine_id, str) or not bloom_ingest.MID_RE.match(machine_id):
        raise ValueError(f"invalid machine_id: {machine_id!r}")
    create_table(db)
    db.execute("INSERT OR IGNORE INTO machine_profiles (machine_id, updated_at) VALUES (?, ?)", (machine_id, int(now)))
    db.execute("UPDATE machine_profiles SET active = 0, updated_at = ? WHERE machine_id = ?", (int(now), machine_id))
    db.commit()
    return None


def list_profiles(db):
    create_table(db)
    out = {}
    for mid, name, model, start, cents, active, acq, ins, pc in db.execute(
            "SELECT machine_id, display_name, model, lease_start, lease_monthly_cents, active, acquisition, in_service,"
            " purchase_cents FROM machine_profiles"):
        out[mid] = {"display_name": name, "model": model, "lease_start": start, "lease_monthly_cents": cents,
                    "acquisition": acq or "leased", "in_service": ins, "purchase_cents": pc, "active": bool(active)}
    return out


def valid_fan_pct(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and 0 <= v <= 100


def fan_floors(db):
    """{machine_id: fan_min_pct} for every Mac that has one set (a Mac with none is left out: no fan-low alert)."""
    create_table(db)
    return {mid: float(v) for mid, v in db.execute("SELECT machine_id, fan_min_pct FROM machine_profiles WHERE active = 1"
                                                    " AND fan_min_pct IS NOT NULL") if valid_fan_pct(v)}


def valid_clamshell_url(v):
    return isinstance(v, str) and len(v) <= 200 and bool(CLAMSHELL_RE.match(v))


def reach_settings(db):
    """{machine_id: {"screen_share": address or None, "clamshell_url": https address or None, "fan_min_pct": 0-100 or None}}
    for every profile."""
    create_table(db)
    return {mid: {"screen_share": a if isinstance(a, str) and valid_address(a) else None,
                  "clamshell_url": u if valid_clamshell_url(u) else None,
                  "fan_min_pct": float(f) if valid_fan_pct(f) else None}
            for mid, a, u, f in db.execute("SELECT machine_id, screen_share, clamshell_url, fan_min_pct FROM machine_profiles")}


def names(db):
    """{machine_id: display name} from Settings; a Mac with no name set is left out (callers fall back to its id)."""
    create_table(db)
    return {mid: n.strip() for mid, n in db.execute("SELECT machine_id, display_name FROM machine_profiles")
            if isinstance(n, str) and n.strip()}


def profile_post(path, body, db, machines_path, now):
    """Handle POST /v1/settings/machines/profile and /v1/settings/machines/remove; returns (status, json-able object).

    profile: body {"id": ..., plus any of FIELDS} saves the profile and answers 200 {"id", "profile"}.
    remove:  body {"id": ...} revokes the machine's ingest token and marks the profile inactive; every stored
    row for that machine stays. Answers 200 {"id", "removed": true}."""
    import json
    import bloom_settings
    if path not in ("/v1/settings/machines/profile", "/v1/settings/machines/remove"):
        return (404, {"error": "not found"})
    try:
        data = json.loads(body)
    except Exception:
        return (400, {"error": "bad request"})
    if not isinstance(data, dict):
        return (400, {"error": "bad request"})
    mid = data.get("id")
    if not isinstance(mid, str) or not bloom_ingest.MID_RE.match(mid):
        return (400, {"error": "bad request"})
    if path.endswith("/remove"):
        bloom_settings.revoke_machine(machines_path, mid)
        deactivate_profile(db, mid, now)
        return (200, {"id": mid, "removed": True})
    fields = {k: v for k, v in data.items() if k != "id"}
    errors = validate_profile(fields)
    if errors:
        return (400, {"error": "bad fields", "fields": errors})
    return (200, {"id": mid, "profile": upsert_profile(db, mid, fields, now)})
