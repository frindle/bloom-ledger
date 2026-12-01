"""Client self-update, server side: the manifest of the current Mac client (version and a SHA-256 per file), the files
themselves, and what each Mac last reported about its own update. Both reads need the machine token the Mac already holds,
sent in the Authorization header (never in a URL). Only files named in the manifest can be fetched."""
import hashlib
import json

import bloom_pairing as PA

SCHEMA = ("CREATE TABLE IF NOT EXISTS client_status (machine_id TEXT PRIMARY KEY, version TEXT, state TEXT, reason TEXT,"
          " updater INTEGER NOT NULL DEFAULT 1, at REAL NOT NULL)")
STATES = ("ok", "updating", "failed")
MAX_REASON = 200
MAX_BODY = 2048


def manifest(client_dir=None, lib_dir=None):
    """{"version", "files": [{"path", "sha256", "size", "mode"}]} for every file the client bundle carries."""
    files = []
    for name, p in PA.client_files(client_dir, lib_dir):
        data = p.read_bytes()
        files.append({"path": name, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data),
                      "mode": 0o755 if p.stat().st_mode & 0o111 or p.suffix == ".sh" else 0o644})
    return {"version": PA.client_version(client_dir, lib_dir), "files": files}


def file_bytes(name, client_dir=None, lib_dir=None):
    """The bytes of one client file, or None when `name` is not a file of the current client (no path tricks: an exact match only)."""
    for n, p in PA.client_files(client_dir, lib_dir):
        if n == name:
            return p.read_bytes()
    return None


def report(db, machine_id, body, now):
    """(status, reply) for POST /v1/client/report {version, state: ok|updating|failed, reason}. Keeps the latest per Mac."""
    if len(body) > MAX_BODY:
        return (413, {"error": "too large"})
    try:
        d = json.loads(body)
    except ValueError:
        d = None
    if not isinstance(d, dict) or d.get("state") not in STATES:
        return (400, {"error": "send {version, state: ok|updating|failed, reason}"})
    ver = d.get("version")
    ver = ver[:32] if isinstance(ver, str) else None
    reason = d.get("reason")
    reason = reason[:MAX_REASON] if isinstance(reason, str) and d["state"] == "failed" else None
    db.execute(SCHEMA)
    db.execute("INSERT OR REPLACE INTO client_status (machine_id, version, state, reason, at) VALUES (?,?,?,?,?)",
               (machine_id, ver, d["state"], reason, now))
    db.commit()
    return (200, {"ok": True, "current": ver == PA.client_version()})


def status_for(db, ids, current=None):
    """{machine_id: {"version", "current", "state", "reason", "at", "text"}} for the home page. A Mac that never reported has no
    updater yet (an install from before self-update): its text says a reinstall is needed."""
    current = current or PA.client_version()
    db.execute(SCHEMA)
    got = {m: (v, s, r, at) for m, v, s, r, at in db.execute("SELECT machine_id, version, state, reason, at FROM client_status")}
    out = {}
    for mid in ids:
        if mid not in got:
            out[mid] = {"version": None, "current": False, "state": "no-updater", "reason": None, "at": None,
                        "text": "Client updater not installed: reinstall this Mac's client once"}
            continue
        v, s, r, at = got[mid]
        cur = v == current
        if s == "updating":
            text = "Client " + (v or "unknown") + ": updating"
        elif s == "failed":
            text = "Client " + (v or "unknown") + ": update failed: " + (r or "no reason given")
        else:
            text = "Client " + (v or "unknown") + (": current" if cur else ": newer client available")
        out[mid] = {"version": v, "current": cur, "state": s, "reason": r, "at": at, "text": text}
    return out
