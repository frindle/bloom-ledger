"""Alerts for the bloom-ledger ingest (stdlib only): a Mac went silent, or a Mac stopped snapshotting the usage ring
(it rolls off after ~40 h)."""

import bloom_accounting_localwork as LW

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
    return alerts


def alert_key(a):
    return f"{a['alert']}:{a['machine_id']}:{a.get('manifest', '')}{a.get('process', '')}:{a.get('level', '')}"
