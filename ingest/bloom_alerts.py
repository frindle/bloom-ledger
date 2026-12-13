"""Alerts for the bloom-ledger ingest (stdlib only): a Mac went silent, a Mac stopped snapshotting the usage ring
(it rolls off after ~40 h), a runaway process, a pinned setting that drifted, or SSD trouble (far too much written in a day,
or the drive's own health flags: bloom_ssd_health.alerts), or fan trouble (bloom_fans_store.alerts)."""

import bloom_accounting_localwork as LW
import bloom_restorable as RB
import bloom_settings_pins as SP
import bloom_ssd_health as SSDH
import bloom_ssd_watch as SSDW

SILENT_S = 30 * 60
RING_S = 12 * 3600


def evaluate_alerts(db, now, silent_s=SILENT_S, ring_s=RING_S):
    """[{'alert', 'machine_id', 'age_s', ...}] of every open alert, in a stable order."""
    alerts = []
    try:
        names = {m: n for m, n in db.execute("SELECT machine_id, display_name FROM machine_profiles") if n and n.strip()}
    except Exception:   # noqa: BLE001 - no profiles table yet
        names = {}
    for mid, last in db.execute(
        "SELECT machine_id, MAX(received_at) FROM objects GROUP BY machine_id ORDER BY machine_id"
    ):
        age = now - last
        if age > silent_s:
            alerts.append({"alert": "machine-silent", "machine_id": mid, "name": names.get(mid, mid), "age_s": int(age)})
        ring = db.execute(
            "SELECT MAX(received_at) FROM objects WHERE machine_id = ? AND kind = 'archive-run'",
            (mid,)
        ).fetchone()
        ring_val = ring[0] if ring else None
        if ring_val is None:
            alerts.append({"alert": "ring-snapshot-stale", "machine_id": mid, "name": names.get(mid, mid), "age_s": None})
        elif (now - ring_val) > ring_s:
            alerts.append({"alert": "ring-snapshot-stale", "machine_id": mid, "name": names.get(mid, mid), "age_s": int(now - ring_val)})
    try:   # a macOS process that looks runaway: a note, an alert once it has lasted RUNAWAY_ALERT_MINUTES
        for (mid,) in db.execute("SELECT DISTINCT machine_id FROM power_minutes WHERE ts > ? ORDER BY machine_id", (now - 600,)).fetchall():
            for r in LW.runaways(db, now, mid):
                alerts.append({"alert": "runaway-process", "machine_id": mid, "name": names.get(mid, mid), "level": r["level"],
                               "process": r["name"], "minutes": r["minutes"], "text": LW.runaway_text(r)})
    except Exception:   # noqa: BLE001 - no minutes table yet
        pass
    try:   # a pinned setting that no longer matches what the Mac reports (nothing is pinned by default)
        auto = {}
        for d in SP.drift(db, now, silent_s):
            mid = d["machine_id"]
            who = names.get(mid, mid)
            actual = "missing" if d["actual"] is None else d["actual"]
            if mid not in auto:
                auto[mid] = SP.restore_on(db, mid)
            act = RB.action_for(d["scope"], d["key"])
            head = "%s: %s is %s, you pinned %s." % (who, d["key"], actual, d["expected"])
            hint = RB.hint(d["scope"], d["key"])
            fix = d["fix"]
            if auto[mid] and act is not None and RB.valid(d["key"], d["expected"]):
                tail = "It will be restored automatically when this Mac is idle."
                fix = None   # nothing to run by hand yet; settings-restore-failed carries the command if it comes to that
            elif hint:
                tail = "To fix it, %s." % hint
            else:
                tail = SP.RESTART_NOTE
            alerts.append({"alert": "settings-drift", "machine_id": mid, "name": who, "key": d["key"],
                           "expected": d["expected"], "actual": d["actual"], "fix": fix, "text": head + " " + tail})
            if act is not None and SP.failed_twice(db, mid, sorted(act["keys"])):
                alerts.append({"alert": "settings-restore-failed", "machine_id": mid, "name": who, "key": d["key"],
                               "expected": d["expected"], "actual": d["actual"], "fix": d["fix"],
                               "text": "%s: putting %s back failed twice in a row."
                                       % (who, d["key"]) + (" Run it on the Mac: " + d["fix"] if d["fix"] else " Change it on the Mac.")})
    except Exception:   # noqa: BLE001 - no pins or snapshot table yet
        pass
    try:   # SSD trouble: far more written in the last 24 h than the limit (something writing nonstop), or the drive's flags
        for a in SSDH.alerts(db, now):
            who = names.get(a["machine_id"], a["machine_id"])
            alerts.append(dict(a, name=who, text="%s: %s" % (who, a["text"])))
    except Exception:   # noqa: BLE001 - no SSD table yet
        pass
    try:   # an SSD write surge (2 heavy hours in a row, or a heavy day), with where the writes came from
        for a in SSDW.alerts(db, now):
            who = names.get(a["machine_id"], a["machine_id"])
            alerts.append(dict(a, name=who, text="%s: %s" % (who, a["text"])))
    except Exception:   # noqa: BLE001 - no SSD table yet
        pass
    try:   # fans: one well under the floor you set, a stalled one, or a Mac whose fan sampler stopped (bloom_fans_store)
        import bloom_fans_store as FS
        import bloom_machine_profiles as MPR
        alerts.extend(FS.alerts(db, now, MPR.fan_floors(db), names))
    except Exception:   # noqa: BLE001 - no fan table yet
        pass
    try:   # what the Sandbox watch on a Mac reports (only Macs that opted in with control.json sandbox_heal)
        import bloom_sandbox_alerts as SWA
        alerts.extend(SWA.open_alerts(db, now, names))
    except Exception:   # noqa: BLE001 - no snapshot table yet
        pass
    try:   # a Mac's models share that needs the owner (password, wrong volume) or has stayed down
        import bloom_share_alerts as SHA
        alerts.extend(SHA.open_alerts(db, now, names))
    except Exception:   # noqa: BLE001 - no snapshot table yet
        pass
    try:   # a Mac whose own provider recovery (control.json auto_recover) tried twice and the provider is still down
        alerts.extend(recover_alerts(db, now, names))
    except Exception:   # noqa: BLE001 - no snapshot table yet
        pass
    return alerts


RECOVER_STALE_S = 180
RECOVER_ALERT_AFTER = 2


def recover_alerts(db, now, names):
    """One `provider-recover-failed` alert per Mac whose fresh snapshot says auto-recover has failed twice and still sees the
    provider broken. Counts and enums only: the text names the Mac and the condition, never anything else."""
    import json
    out = []
    for mid, got_at, raw in db.execute("SELECT machine_id, received_at, snapshot FROM machine_now ORDER BY machine_id"):
        if now - got_at > RECOVER_STALE_S:
            continue
        try:
            rc = json.loads(raw).get("recover") or {}
        except ValueError:
            continue
        failed = rc.get("failed_tries")
        if rc.get("state") != "failing" or not isinstance(failed, (int, float)) or failed < RECOVER_ALERT_AFTER:
            continue
        who = names.get(mid, mid)
        cond = rc.get("condition") if isinstance(rc.get("condition"), str) else "a problem"
        out.append({"alert": "provider-recover-failed", "machine_id": mid, "name": who, "tries": rc.get("tries"),
                    "failed_tries": int(failed), "condition": cond,
                    "text": "%s: restarting Darkbloom did not fix it (%s), %d tries failed. It keeps trying with longer waits; "
                            "check the Mac." % (who, cond, int(failed))})
    return out


def alert_key(a):
    base = f"{a['alert']}:{a['machine_id']}:{a.get('manifest', '')}{a.get('process', '')}:{a.get('level', '')}"
    return base + (":" + a["key"] if a.get("key") else "")
