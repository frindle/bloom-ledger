"""Sandbox watch alerts and pushes on the server (stdlib only).

A Mac whose control.json has {"sandbox_heal": true} adds a `sandbox_watch` block to its status post (client/bloom_sandbox_watch.py):
{"enabled", "alerts": [{"key", "severity", "title", "message"}], "reenroll": {"state", "tries_24h", "code"?, "link"?},
"maintenance"?, "last_fix"?}. This module
  - keeps only a strictly checked copy of that block in the snapshot (clean),
  - turns it into open alerts for /status, the Home page and /v1/alerts (open_alerts), one per key, nothing for a Mac whose
    snapshot is stale (machine-silent covers that) or whose self-heal is off,
  - sends the phone pushes (tick): a new alert once, again at most every 6 h while it stays open, one short "cleared" push for an
    alert that paged (not for a "notice"; held while the Mac reports a maintenance marker or lists the key as held), and a re-enroll device link once per
    code with the link as the Pushover URL. The title starts with the Mac's display name. Pushes go through bloom_pushover
    (saved keys, the send_alerts switch, the per-hour cap); a push that is not sent is tried again on the next pass.
State is in the ledger database (tables sandbox_watch_open and sandbox_watch_links), so a restart does not repeat a push."""
import json
import re
import sqlite3
import contextlib

import bloom_pushover as PO

KIND = "sandbox-watch"
STALE_S = 180
REPEAT_S = 6 * 3600
KEEP_LINK_S = 7 * 86400
MAX_ALERTS = 12
SANDBOX_CAP = 6          # sandbox pushes per hour per Mac; own budget, never the shared PO.ALERT_CAP
_budget = {}             # machine_id -> push times (last hour)
# The keys a Mac can raise (client/bloom_sandbox_watch.py CONDS): the server's own severity and title. Anything else is dropped.
KNOWN = {
    "slots_recovery": ("warning", "Sandbox slots need recovery"),
    "slots_stuck": ("warning", "Sandbox has no free slots"),
    "host_id_changed": ("notice", "Sandbox host ID changed"),
    "app_attest": ("critical", "Sandbox App Attest failing"),
    "agent_down": ("critical", "Sandbox agent is down"),
    "status_stale": ("warning", "Sandbox status file is stale"),
    "disconnected": ("warning", "Sandbox agent is disconnected"),
    "disk_offline": ("critical", "Sandbox image disk offline"),
    "no_jobs": ("warning", "No sandbox job for a long time"),
    "autofix_failed": ("critical", "Sandbox slot auto-fix failed"),
    "autofix_limit": ("critical", "Sandbox slot auto-fix limit reached"),
    "reenroll_cap": ("critical", "Sandbox re-enroll gave up"),
    "reenroll_nosession": ("critical", "Sandbox re-enrolled but no session"),
    "reenroll_stuck": ("critical", "Sandbox re-enroll is stuck"),
    "ramdisk_failed": ("warning", "Sandbox RAM disk failed"),    # client/bloom_sandbox_ram.py
}
KEY_RE = re.compile(r"^[a-z0-9_]{1,40}$")
CODE_RE = re.compile(r"^[A-Za-z0-9-]{4,32}$")
REENROLL_STATES = ("off", "idle", "holding", "claimed", "held", "cooldown", "capped", "running", "approval", "enrolled")
FIX_WHAT = ("slot-recovery", "re-enroll")
FIX_OUTCOMES = ("ok", "ok-slots-differ", "failed")
TABLES = ("CREATE TABLE IF NOT EXISTS sandbox_watch_open (machine_id TEXT NOT NULL, key TEXT NOT NULL, title TEXT NOT NULL, "
          "severity TEXT NOT NULL, first_at REAL NOT NULL, last_push REAL, paged INTEGER NOT NULL DEFAULT 0, "
          "PRIMARY KEY (machine_id, key))",
          "CREATE TABLE IF NOT EXISTS sandbox_watch_links (machine_id TEXT NOT NULL, code TEXT NOT NULL, at REAL NOT NULL, "
          "PRIMARY KEY (machine_id, code))")


# ---------------------------------------------------------------- the snapshot field
def _text(v, n):
    return v[:n] if isinstance(v, str) and v.strip() else None


_HOST_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-.")


def _darkbloom_host(netloc):
    """darkbloom.dev or a subdomain of it. Lower-case letters, digits, dots and dashes only, so userinfo (@) and a port (:)
    never pass; no regex, so no slow match on long input."""
    if not netloc or any(c not in _HOST_CHARS for c in netloc):
        return False
    if netloc == "darkbloom.dev":
        return True
    head = netloc[:-len("darkbloom.dev") - 1]
    return netloc.endswith(".darkbloom.dev") and all(head.split("."))


def _url_like(tok):
    """A whitespace-free token that a phone would turn into a tappable link: scheme://..., www.... or host.tld/... (no regex)."""
    t = tok.lower()
    if "://" in t or t.startswith("www."):
        return True
    host, slash, _rest = t.partition("/")
    return bool(slash) and "." in host.strip("(<[\"'") and host.rstrip(".")[-1:].isalnum() and not host.startswith(".")


def _message(v):
    """The Mac's message as plain text: control characters and newlines become single spaces, links become [link removed]."""
    if not isinstance(v, str):
        return None
    words = "".join(" " if (c.isspace() or ord(c) < 32 or ord(c) == 127) else c for c in v).split()
    text = " ".join("[link removed]" if _url_like(w) else w for w in words)[:400].strip()
    return text or None


def _link(v):
    """https on darkbloom.dev or one of its subdomains only (the device link is on api-sandbox.darkbloom.dev): it becomes a
    Pushover URL, so nothing else is accepted. Userinfo, a port, backslashes,
    whitespace and control characters are refused first (a browser and urlsplit read `evil\\@darkbloom.dev` differently)."""
    from urllib.parse import urlsplit
    if not isinstance(v, str) or len(v) > 300:
        return None
    if any(c == "\\" or c.isspace() or ord(c) < 32 or ord(c) >= 127 for c in v):
        return None
    try:
        u = urlsplit(v)
    except ValueError:
        return None
    return v if u.scheme == "https" and _darkbloom_host(u.netloc) else None


def clean(v):
    """The allowlisted sandbox_watch block, or None when the Mac sent none."""
    if not isinstance(v, dict):
        return None
    alerts = []
    for a in v.get("alerts")[:MAX_ALERTS] if isinstance(v.get("alerts"), list) else []:
        if not isinstance(a, dict) or not isinstance(a.get("key"), str) or a["key"] not in KNOWN:
            continue
        msg = _message(a.get("message"))
        if not msg:
            continue
        sev, title = KNOWN[a["key"]]               # severity and title are the server's, never the Mac's
        row = {"key": a["key"], "severity": sev, "title": title, "message": msg}
        if _link(a.get("url")):
            row["url"] = a["url"]
        alerts.append(row)
    re_in = v.get("reenroll") if isinstance(v.get("reenroll"), dict) else {}
    tries = re_in.get("tries_24h")
    re_out = {"state": re_in.get("state") if re_in.get("state") in REENROLL_STATES else "idle",
              "tries_24h": tries if isinstance(tries, int) and not isinstance(tries, bool) and 0 <= tries <= 1000 else 0}
    if isinstance(re_in.get("code"), str) and CODE_RE.match(re_in["code"]) and _link(re_in.get("link")):
        re_out["code"], re_out["link"] = re_in["code"], re_in["link"]
    out = {"enabled": v.get("enabled") is True, "alerts": alerts, "reenroll": re_out}
    if v.get("maintenance") is True:
        out["maintenance"] = True
    held = [k for k in (v.get("held") if isinstance(v.get("held"), list) else []) if isinstance(k, str) and k in KNOWN]
    if held:
        out["held"] = held[:MAX_ALERTS]
    fx = v.get("last_fix")
    if isinstance(fx, dict) and fx.get("what") in FIX_WHAT and fx.get("outcome") in FIX_OUTCOMES:
        out["last_fix"] = {"what": fx["what"], "outcome": fx["outcome"], "at": _text(fx.get("at"), 30) or ""}
    return out


# ---------------------------------------------------------------- reading the stored snapshots
def _snapshots(db, now):
    """[(machine_id, block)] for every Mac whose latest snapshot is fresh and carries a sandbox_watch block."""
    try:
        rows = db.execute("SELECT machine_id, received_at, snapshot FROM machine_now ORDER BY machine_id").fetchall()
    except sqlite3.OperationalError:
        return []
    out = []
    for mid, at, snap in rows:
        if now - at > STALE_S:
            continue
        try:
            blk = (json.loads(snap) or {}).get("sandbox_watch")
        except ValueError:
            continue
        if isinstance(blk, dict):
            out.append((mid, blk))
    return out


def open_alerts(db, now, names=None):
    """Open alerts for /status, Home and /v1/alerts. alert_key() adds the key, so each Sandbox condition is its own alert."""
    names = names or {}
    out = []
    for mid, blk in _snapshots(db, now):
        if blk.get("enabled") is not True:
            continue
        who = names.get(mid, mid)
        for a in blk.get("alerts") or []:
            out.append({"alert": KIND, "machine_id": mid, "name": who, "key": a["key"], "severity": a["severity"],
                        "title": a["title"], "text": "%s: %s. %s." % (who, a["title"], a["message"].rstrip("."))})
    return out


def machine_note(db, now):
    """{machine_id: text} for the /status Macs table: what the Sandbox watch says about each Mac that has open alerts."""
    notes = {}
    for a in open_alerts(db, now):
        notes.setdefault(a["machine_id"], []).append(a["title"])
    return {m: "Sandbox: " + "; ".join(t) + "." for m, t in notes.items()}


# ---------------------------------------------------------------- pushes
def _names(db):
    try:
        return {m: n.strip() for m, n in db.execute("SELECT machine_id, display_name FROM machine_profiles") if n and n.strip()}
    except sqlite3.OperationalError:
        return {}


def _title(who, text):
    return ("%s: %s" % (who, text))[:250]


def _push(mid, root, title, body, url, env_token, env_user, now, sender, log):
    return PO.push_one(root, title, body, url, env_token, env_user, now, sender, log, budget=(_budget.setdefault(mid, []), SANDBOX_CAP))


def tick(db, root, now, env_token="", env_user="", sender=None, log=lambda m: None, lock=None):
    """One pass: push what is due, clear what ended. Returns the number of pushes sent. Never raises.
    `lock` (the ledger's DB_LOCK) is held only around database work, never around a Pushover call."""
    lock = lock or contextlib.nullcontext()
    sent = 0
    try:
        with lock:
            for ddl in TABLES:
                db.execute(ddl)
            snaps = _snapshots(db, now)
            names = _names(db)
            rows = {(m, k): (t, s, fa, lp, pg) for m, k, t, s, fa, lp, pg in
                    db.execute("SELECT machine_id, key, title, severity, first_at, last_push, paged FROM sandbox_watch_open")}
            known = {(m, c) for m, c in db.execute("SELECT machine_id, code FROM sandbox_watch_links")}
            db.execute("DELETE FROM sandbox_watch_links WHERE at < ?", (now - KEEP_LINK_S,))
        todo = []   # (kind, mid, key, who, title, severity, body, url)
        drop = []
        seen_macs = set()
        for mid, blk in snaps:
            seen_macs.add(mid)
            who = names.get(mid, mid)
            if blk.get("enabled") is not True:   # switched off on the Mac: forget its alerts without a "cleared" push
                drop += [(m, k) for (m, k) in rows if m == mid]
                continue
            cur = {a["key"]: a for a in blk.get("alerts") or []}
            for key, a in cur.items():
                row = rows.get((mid, key))
                if row is None:
                    todo.append(("new", mid, key, who, a["title"], a["severity"], a["message"], None))
                elif not row[4] or (row[3] is None or now - row[3] >= REPEAT_S):
                    todo.append(("repeat", mid, key, who, a["title"], a["severity"], a["message"], None))
            held = set(blk.get("held") or [])      # active on the Mac but hidden there (grace, memory): never "cleared"
            if not blk.get("maintenance"):
                for (m, key), (title, sev, _fa, _lp, paged) in rows.items():
                    if m == mid and key not in cur and key not in held:
                        todo.append(("clear", mid, key, who, title, sev, "", None))
            re_blk = blk.get("reenroll") or {}
            code, link = re_blk.get("code"), re_blk.get("link")
            if re_blk.get("state") == "approval" and code and link and (mid, code) not in known:
                todo.append(("link", mid, code, who, "Approve the Sandbox re-enroll in your browser",
                             "warning", "Open the link, check the Mac shown, press Approve. Code %s." % code, link))
        done_open, done_clear, done_link = [], [], []
        for kind, mid, key, who, title, sev, body, url in todo:
            if kind == "clear":
                row = rows.get((mid, key))
                if not row[4] or sev == "notice":     # never paged, or a one-off notice: forget it quietly
                    done_clear.append((mid, key))
                    continue
                res = _push(mid, root, _title(who, "cleared"), "%s is clear again." % title, None, env_token, env_user, now, sender, log)
                if res in ("sent", "off"):
                    done_clear.append((mid, key))
                sent += res == "sent"
            elif kind == "link":
                res = _push(mid, root, _title(who, title), body, url, env_token, env_user, now, sender, log)
                if res in ("sent", "off"):
                    done_link.append((mid, key))
                sent += res == "sent"
            else:
                res = _push(mid, root, _title(who, "%s%s" % ("Sandbox: " if not title.lower().startswith("sandbox") else "", title)),
                                  body, None, env_token, env_user, now, sender, log)
                done_open.append((mid, key, title, sev, res == "sent", kind))
                sent += res == "sent"
        with lock:
            for mid, key in set(drop):
                db.execute("DELETE FROM sandbox_watch_open WHERE machine_id = ? AND key = ?", (mid, key))
            for mid, key in done_clear:
                db.execute("DELETE FROM sandbox_watch_open WHERE machine_id = ? AND key = ?", (mid, key))
            for mid, code in done_link:
                db.execute("INSERT OR IGNORE INTO sandbox_watch_links (machine_id, code, at) VALUES (?,?,?)", (mid, code, now))
            for mid, key, title, sev, ok, kind in done_open:
                if kind == "new":
                    db.execute("INSERT OR IGNORE INTO sandbox_watch_open (machine_id, key, title, severity, first_at, last_push, paged) "
                               "VALUES (?,?,?,?,?,?,?)", (mid, key, title, sev, now, now if ok else None, 1 if ok else 0))
                elif ok:
                    db.execute("UPDATE sandbox_watch_open SET last_push = ?, paged = 1, title = ?, severity = ? "
                               "WHERE machine_id = ? AND key = ?", (now, title, sev, mid, key))
            if hasattr(db, "commit"):
                db.commit()
    except Exception as e:  # noqa: BLE001 - a push problem must never break the scheduler or a status post
        log("sandbox watch push error %s" % type(e).__name__)
    return sent
