"""The server side of auto-recover: the strict `recover` field in the status snapshot and the `provider-recover-failed` alert,
which needs two failed tries and a fresh snapshot. Fake data only."""
import json
import sqlite3

import bloom_alerts as AL
import bloom_now_store as NOW

T0 = 1_800_000_000.0


def rig():
    db = sqlite3.connect(":memory:")
    db.execute(NOW.SCHEMA)
    db.execute("CREATE TABLE machine_profiles (machine_id TEXT PRIMARY KEY, display_name TEXT)")
    db.execute("INSERT INTO machine_profiles VALUES ('m1', 'Isla Test')")
    db.execute("CREATE TABLE objects (machine_id TEXT, received_at REAL, kind TEXT)")
    db.execute("INSERT INTO objects VALUES ('m1', ?, 'archive-run')", (T0,))
    return db


def post(db, recover, at=T0):
    snap = {"darkbloom": {"state": "serving"}, "recover": recover}
    assert NOW.post(db, "m1", json.dumps(snap).encode(), at)[0] == 200


def mine(db, now):
    return [a for a in AL.evaluate_alerts(db, now) if a["alert"] == "provider-recover-failed"]


def test_the_field_is_allowlisted():
    snap = NOW.sanitize({"darkbloom": {"state": "serving"}, "recover": {
        "enabled": True, "state": "failing", "tries": 2, "failed_tries": 2, "condition": "stalled", "held_s": 310,
        "next_at": "2027-01-01T00:00:00Z", "pid": 4242, "path": "/Users/x", "last": {"at": "2027-01-01T00:00:00Z", "outcome": "failed",
                                                                                      "condition": "stalled", "seconds": 4, "log": "secret"}}})
    rc = snap["recover"]
    assert rc["failed_tries"] == 2 and rc["last"]["outcome"] == "failed"
    assert "pid" not in rc and "path" not in rc and "log" not in rc["last"]


def test_alert_after_two_failed_tries():
    db = rig()
    post(db, {"enabled": True, "state": "failing", "tries": 2, "failed_tries": 2, "condition": "disconnected"})
    out = mine(db, T0 + 30)
    assert len(out) == 1 and out[0]["machine_id"] == "m1" and "Isla Test" in out[0]["text"] and "disconnected" in out[0]["text"]
    assert AL.alert_key(out[0]) == "provider-recover-failed:m1::"


def test_no_alert_for_one_failed_try_or_a_healthy_mac():
    db = rig()
    post(db, {"enabled": True, "state": "restarted", "tries": 1, "failed_tries": 1})
    assert mine(db, T0 + 30) == []
    post(db, {"enabled": True, "state": "healthy", "tries": 2, "failed_tries": 2})
    assert mine(db, T0 + 30) == []


def test_alert_clears_when_the_snapshot_goes_stale():
    db = rig()
    post(db, {"enabled": True, "state": "failing", "tries": 2, "failed_tries": 3, "condition": "stalled"})
    assert mine(db, T0 + 30) and mine(db, T0 + 600) == []
