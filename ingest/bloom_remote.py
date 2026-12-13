"""The per-Mac control panel on the Machines view (stdlib only): the Screen Sharing links.

The ledger never touches a Mac. Screen Sharing links are built from what each Mac reports about how it can be reached
(snapshot "reach"), plus an optional per-Mac address the owner typed in the machine profile. The addresses are shown only on
the owner's own Settings page and are never logged.

Actions travel like the auto-switch target and the restore list: the owner queues one for a Mac, the server puts it in the
reply to that Mac's next POST /v1/status/now (only when the owner switched remote actions on for the Mac here AND the Mac's own
control.json allows them), the Mac runs it from the table in lib/bloom_actions.py and reports the outcome in its next snapshot.
One action waits per Mac at a time, and it expires after 10 minutes if the Mac has not reported it."""
import json
import secrets

import bloom_actions as AC

SCREEN_OFF = "Screen Sharing is off on this Mac. Turn it on in System Settings > General > Sharing."
SCREEN_NOTE = ("Screen Sharing links open the Screen Sharing app on a Mac. Choose High Performance in the app for the smoothest "
               "picture (both Macs need Apple silicon).")
CLAMSHELL_NOTE = "The Clamshell link opens this Mac in Clamshell's web client in a browser, at home or away."


def _snapshot(db, mid):
    import bloom_settings_pins as SP
    return SP._snapshot(db, mid)


def screen_links(snap, override=None, clamshell=None):
    """{"state": "links" | "off" | "unknown", "links": [{"label", "href"}], "text"}: Screen Sharing links from the Mac's
    reported reach (`override`, the profile's screen_share, replaces the detected home address) plus the Clamshell link
    when the profile has the Mac's Clamshell https address."""
    reach = snap.get("reach") if isinstance(snap, dict) else None
    reach = reach if isinstance(reach, dict) else {}
    sharing = reach.get("screen_sharing")
    links, text = [], []
    if sharing is True:
        home = override or reach.get("lan_ip") or reach.get("local_name")
        if home:
            links.append({"label": "Screen Sharing (home)", "href": "vnc://" + home})
        if reach.get("vpn_ip"):
            links.append({"label": "Screen Sharing (away)", "href": "vnc://" + reach["vpn_ip"]})
        if links:
            text.append(SCREEN_NOTE)
    elif sharing is False:
        text.append(SCREEN_OFF)
    if clamshell:
        links.append({"label": "Clamshell", "href": clamshell})
        text.append(CLAMSHELL_NOTE)
    state = "links" if links else "off" if sharing is False else "unknown"
    return {"state": state, "links": links, "text": " ".join(text)}


MODE_TABLE = "CREATE TABLE IF NOT EXISTS remote_mode (machine_id TEXT PRIMARY KEY, mode TEXT NOT NULL, updated_at REAL NOT NULL)"
ACTION_TABLE = ("CREATE TABLE IF NOT EXISTS remote_actions (id TEXT PRIMARY KEY, machine_id TEXT NOT NULL, name TEXT NOT NULL, "
                "arg INTEGER, queued_at REAL NOT NULL, state TEXT NOT NULL, outcome TEXT, seconds REAL, done_at REAL)")
KEEP_S = 90 * 86400
OPEN = ("pending", "sent")      # not reported back yet
HOW = "install it with --remote-actions to allow the control panel"


def create_table(db):
    db.execute(MODE_TABLE)
    db.execute(ACTION_TABLE)


def mac_allows(snap):
    """True when the Mac's last status post says its control.json allows remote actions."""
    ctl = snap.get("control") if isinstance(snap, dict) else None
    return isinstance(ctl, dict) and ctl.get("remote_actions") is True


def mode(db, mid):
    """'on' or 'off' for one Mac (off by default)."""
    create_table(db)
    row = db.execute("SELECT mode FROM remote_mode WHERE machine_id = ?", (mid,)).fetchone()
    return "on" if row and row[0] == "on" else "off"


def remote_on(db, mid):
    """Remote actions are on for this Mac only when the owner switched them on here AND the Mac's own control.json allows it."""
    return mode(db, mid) == "on" and mac_allows(_snapshot(db, mid))


def _expire(db, now):
    db.execute("UPDATE remote_actions SET state = 'expired' WHERE state IN ('pending','sent') AND queued_at < ?", (now - AC.EXPIRE_S,))
    db.execute("DELETE FROM remote_actions WHERE queued_at < ?", (now - KEEP_S,))
    db.commit()


def _row(r):
    return None if r is None else {"id": r[0], "name": r[1], "arg": r[2], "state": r[3], "outcome": r[4], "seconds": r[5],
                                   "queued_at": r[6]}


COLS = "id, name, arg, state, outcome, seconds, queued_at"


def waiting(db, mid, now):
    """The Mac's one queued action that no Mac has reported back yet and that has not expired, or None."""
    create_table(db)
    _expire(db, now)
    return _row(db.execute("SELECT " + COLS + " FROM remote_actions WHERE machine_id = ? AND state IN ('pending','sent') "
                           "ORDER BY queued_at DESC LIMIT 1", (mid,)).fetchone())


def last(db, mid):
    """The newest action for the Mac that has a result or has expired, or None."""
    create_table(db)
    return _row(db.execute("SELECT " + COLS + " FROM remote_actions WHERE machine_id = ? AND state IN ('done','expired') "
                           "ORDER BY queued_at DESC, rowid DESC LIMIT 1", (mid,)).fetchone())


def reply_action(db, mid, now):
    """The reply for a status post: {"id", "name", "arg"} for the queued action, only while remote actions are on for this
    Mac (the owner's switch here AND its own control.json), else None. It is sent again until the Mac reports the result; the
    client runs each id once."""
    if not remote_on(db, mid):
        return None
    w = waiting(db, mid, now)
    if w is None or not AC.valid(w["name"], w["arg"]):
        return None
    db.execute("UPDATE remote_actions SET state = 'sent' WHERE id = ? AND state = 'pending'", (w["id"],))
    db.commit()
    return {"id": w["id"], "name": w["name"], "arg": w["arg"]}


def record(db, mid, act, now):
    """Mark a queued action done from the result a Mac reported. Returns True when one was marked."""
    if not isinstance(act, dict):
        return False
    aid, out, sec = act.get("id"), act.get("outcome"), act.get("seconds")
    if not (isinstance(aid, str) and AC.ID_RE.match(aid) and isinstance(out, str) and AC.OUTCOME_RE.match(out)):
        return False
    sec = sec if isinstance(sec, (int, float)) and not isinstance(sec, bool) and 0 <= sec < 1e6 else None
    create_table(db)
    cur = db.execute("UPDATE remote_actions SET state = 'done', outcome = ?, seconds = ?, done_at = ? "
                     "WHERE id = ? AND machine_id = ? AND state != 'done'", (out, sec, now, aid, mid))
    db.commit()
    return cur.rowcount > 0


def queue(db, mid, name, arg, now):
    """(status, object): queue one action for a Mac. The name must be in the table and the number in range; the Mac must have
    remote actions on (here and in its own control.json) and nothing else waiting."""
    if not AC.valid(name, arg):
        return (400, {"error": "that action is not available"})
    if not remote_on(db, mid):
        return (409, {"error": "remote actions are not on for this Mac"})
    if waiting(db, mid, now) is not None:
        return (409, {"error": "this Mac already has an action waiting"})
    aid = secrets.token_hex(8)
    db.execute("INSERT INTO remote_actions (id, machine_id, name, arg, queued_at, state) VALUES (?,?,?,?,?, 'pending')",
               (aid, mid, name, arg, now))
    db.commit()
    return (200, {"id": mid, "action": {"id": aid, "name": name, "arg": arg}})


def set_mode(db, mid, new, now):
    """(status, object) for the per-Mac switch. 'on' needs a Mac that has allowed it in its own control.json."""
    if new not in ("on", "off"):
        return (400, {"error": "bad request"})
    if new == "on" and not mac_allows(_snapshot(db, mid)):
        return (409, {"error": "this Mac has not turned remote actions on: " + HOW})
    create_table(db)
    db.execute("INSERT INTO remote_mode (machine_id, mode, updated_at) VALUES (?,?,?) "
               "ON CONFLICT(machine_id) DO UPDATE SET mode = excluded.mode, updated_at = excluded.updated_at", (mid, new, now))
    if new == "off":     # nothing queued before is run later
        db.execute("UPDATE remote_actions SET state = 'expired' WHERE machine_id = ? AND state IN ('pending','sent')", (mid,))
    db.commit()
    return (200, {"id": mid, "remote": new})


def view(db, now, ids, names, reach_settings):
    """What the control panel shows: per Mac its Screen Sharing links and remote-action state, plus the action catalog."""
    macs = []
    for mid in ids:
        snap = _snapshot(db, mid)
        rs = reach_settings.get(mid) or {}
        macs.append({"id": mid, "name": names.get(mid) or mid, "reports": snap is not None,
                     "screen": screen_links(snap, rs.get("screen_share"), rs.get("clamshell_url")),
                     "screen_share": rs.get("screen_share") or "", "clamshell_url": rs.get("clamshell_url") or "", "fan_min_pct": rs.get("fan_min_pct"),
                     "gauge": (snap or {}).get("gauge") or None,
                     "remote": {"mac_allows": mac_allows(snap), "mode": mode(db, mid), "waiting": waiting(db, mid, now),
                                "last": last(db, mid)}})
    return {"machines": macs, "screen_note": SCREEN_NOTE, "actions": AC.catalog(), "how": HOW}


def post(path, body, db, ids, now):
    """(status, object) for POST /v1/settings/remote (body: id, mode on|off) and /v1/settings/remote/run (body: id, name and,
    for a numbered action, arg)."""
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        data = None
    mid = data.get("id") if isinstance(data, dict) else None
    if not isinstance(mid, str):
        return (400, {"error": "bad request"})
    if mid not in ids:
        return (404, {"error": "unknown machine"})
    if path == "/v1/settings/remote":
        return set_mode(db, mid, data.get("mode"), now)
    if path == "/v1/settings/remote/run":
        return queue(db, mid, data.get("name"), data.get("arg"), now)
    return (404, {"error": "not found"})
