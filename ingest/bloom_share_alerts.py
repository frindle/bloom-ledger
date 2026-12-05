"""Models share on the server (stdlib only): the strictly checked copy of a Mac's `models_share` status block, and the one alert it
can raise. The Mac (client/bloom_models_share.py) reports an enum, a path kind, counts and ages, never an address or a name."""
import json
import sqlite3

STATES = ("up", "down", "remounting", "needs_password", "keychain_denied", "wrong_marker", "disabled")
PATHS = ("thunderbolt", "ethernet", "other")
STALE_S = 180
DOWN_ALERT_S = 900            # "down" or "remounting" this long is worth a page; needs_password and wrong_marker page at once
TEXT = {
    "needs_password": "the models share needs its password saved once in the login Keychain (connect to it in Finder and tick Remember this password).",
    "keychain_denied": "the Keychain refused the saved share password (an access prompt is waiting or the item is not allowed for this job); open Keychain Access, find the item, and allow access.",
    "wrong_marker": "the models share is mounted but is not the library volume (its marker does not match).",
    "down": "the models share has been down for %d min; Autopilot is held until it is back.",
    "remounting": "the models share has been down for %d min; Autopilot is held until it is back.",
}


def _num(v, hi=10 ** 9):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and 0 <= v <= hi else None


def _ts(v):
    return v[:25] if isinstance(v, str) and len(v) <= 25 and v[:2] == "20" else None


def clean(v):
    """The allowlisted models_share block, or None when the Mac sent none."""
    if not isinstance(v, dict) or v.get("state") not in STATES:
        return None
    out = {"state": v["state"]}
    if v.get("path") in PATHS:
        out["path"] = v["path"]
    for k in ("down_s", "mounts_24h", "age_s"):
        if _num(v.get(k)) is not None:
            out[k] = int(v[k])
    for k in ("since", "last_up"):
        if _ts(v.get(k)):
            out[k] = v[k][:25]
    if isinstance(v.get("paused_autopilot"), bool):
        out["paused_autopilot"] = v["paused_autopilot"]
    return out


def open_alerts(db, now, names=None):
    """[{"alert": "models-share", ...}] for every Mac whose fresh snapshot reports a share that needs the owner or has stayed down."""
    names = names or {}
    try:
        rows = db.execute("SELECT machine_id, received_at, snapshot FROM machine_now ORDER BY machine_id").fetchall()
    except sqlite3.OperationalError:
        return []
    out = []
    for mid, at, snap in rows:
        if now - at > STALE_S:
            continue
        try:
            blk = (json.loads(snap) or {}).get("models_share")
        except ValueError:
            continue
        state = blk.get("state") if isinstance(blk, dict) else None
        down_s = blk.get("down_s", 0) if isinstance(blk, dict) else 0
        if state in ("needs_password", "keychain_denied", "wrong_marker") or (state in ("down", "remounting") and down_s >= DOWN_ALERT_S):
            who = names.get(mid, mid)
            text = TEXT[state] % (down_s // 60) if "%d" in TEXT[state] else TEXT[state]
            out.append({"alert": "models-share", "machine_id": mid, "name": who, "key": state if state in ("needs_password", "keychain_denied", "wrong_marker") else "down",
                        "text": "%s: %s" % (who, text)})
    return out
