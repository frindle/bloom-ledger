"""Models share on the server (stdlib only): the strictly checked copy of a Mac's `models_share` status block, and the one alert it
can raise. The Mac (client/bloom_models_share.py) reports an enum, a path kind, counts and ages, never an address or a name."""
import json
import sqlite3

STATES = ("up", "down", "remounting", "needs_password", "keychain_denied", "denied", "wrong_marker", "disabled")
WHYS = ("timeout", "locked", "error")
PATHS = ("thunderbolt", "ethernet", "other")
STALE_S = 180
DOWN_ALERT_S = 900            # "down" or "remounting" this long is worth a page; needs_password and wrong_marker page at once
TEXT = {
    "needs_password": "the models share has no saved password in the login Keychain (an internet-password item for the share account and address; see the README, Models share).",
    "keychain_denied": "the models share password cannot be read from the Keychain (locked, or the item's access list lacks /usr/bin/security; see the README, Models share, Keychain item).",
    "denied": "the library Mac refused the models share account or password; check the saved password and that the account can use the share.",
    "wrong_marker": "the models share is mounted but is not the library volume (its marker does not match).",
    "down": "the models share has been down for %d min; Autopilot and its downloads are held until it is back.",
    "remounting": "the models share has been down for %d min; Autopilot and its downloads are held until it is back.",
    "downloads_unknown": "Autopilot downloads could not be read from `darkbloom autopilot status --json` (an unexpected shape, or the command kept failing), so they were NOT turned off while the share is down; check the Darkbloom version and the client.",
    "privacy_prompt": "Darkbloom is waiting on a macOS privacy prompt (network volume access): open Screen Sharing and click Allow once.",
}
KEYED = ("needs_password", "keychain_denied", "denied", "wrong_marker")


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
    if v.get("downloads") == "unknown":
        out["downloads"] = "unknown"
    for k in ("paused_autopilot", "downloads_off", "privacy_prompt"):
        if isinstance(v.get(k), bool):
            out[k] = v[k]
    if v.get("why") in WHYS and v["state"] == "keychain_denied":
        out["why"] = v["why"]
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
        who = names.get(mid, mid)
        if state in KEYED or (state in ("down", "remounting") and down_s >= DOWN_ALERT_S):
            text = TEXT[state] % (down_s // 60) if "%d" in TEXT[state] else TEXT[state]
            if state == "keychain_denied" and blk.get("why") == "timeout":
                text = ("the Keychain read hung (an access prompt nobody can answer): the item's access list lacks /usr/bin/security; "
                        "fix it with the setup command in the README, Models share, Keychain item, then run `bloom_models_share.py --reset-keychain-hold` "
                        "with the client's own Python (the doctor prints the exact command), which tells you whether it cleared "
                        "(no Keychain read is tried again until then).")
            out.append({"alert": "models-share", "machine_id": mid, "name": who, "key": state if state in KEYED else "down",
                        "text": "%s: %s" % (who, text)})
        if isinstance(blk, dict) and blk.get("downloads") == "unknown":
            out.append({"alert": "models-share", "machine_id": mid, "name": who, "key": "downloads_unknown",
                        "text": "%s: %s" % (who, TEXT["downloads_unknown"])})
        if isinstance(blk, dict) and blk.get("privacy_prompt") is True:
            out.append({"alert": "models-share", "machine_id": mid, "name": who, "key": "privacy_prompt",
                        "text": "%s: %s" % (who, TEXT["privacy_prompt"])})
    return out
