"""Every place that names a Mac uses the display name set in Settings, and falls back to its id only when none is set.
Names here are made up."""
import sqlite3
import time

import bloom_accounting_entries as AE
import bloom_accounting_index as AX
import bloom_accounting_live as LV
import bloom_alerts as AL
import bloom_influx as IF
import bloom_machine_profiles as MP
import bloom_summary as SM


def fresh():
    db = sqlite3.connect(":memory:")
    AX.create_schema(db)
    MP.create_table(db)
    db.execute("INSERT INTO machine_profiles (machine_id, display_name, active, updated_at) VALUES ('host-a', 'Alpha', 1, 0)")
    db.commit()
    return db


def test_names_map_skips_blank():
    db = fresh()
    db.execute("INSERT INTO machine_profiles (machine_id, display_name, active, updated_at) VALUES ('host-b', '  ', 1, 0)")
    assert MP.names(db) == {"host-a": "Alpha"}


def test_alerts_carry_the_name():
    db = fresh()
    db.execute("CREATE TABLE IF NOT EXISTS objects (machine_id TEXT, kind TEXT, received_at REAL)")
    db.execute("INSERT INTO objects VALUES ('host-a', 'log', 0)")
    db.execute("INSERT INTO objects VALUES ('host-b', 'log', 0)")
    got = {a["machine_id"]: a["name"] for a in AL.evaluate_alerts(db, time.time())}
    assert got == {"host-a": "Alpha", "host-b": "host-b"}


def test_live_mac_rows_carry_the_name():
    db = fresh()
    db.execute("INSERT INTO power_minutes (machine_id, ts, wh, interval_s, sandbox_jobs) VALUES ('host-a', 100, 1, 60, 0)")
    assert LV.mac_view(db, 120)[0]["name"] == "Alpha"


def test_summary_entries_carry_the_machine_name():
    import bloom_accounting_summary as SMY
    db = fresh()
    AE.create_entries_table(db)
    AE.add_entry(db, {"kind": "cost", "date": "2026-01-05", "amount_cents": 5, "category": "other", "machine_id": "host-a"}, 1)
    AE.add_entry(db, {"kind": "cost", "date": "2026-01-05", "amount_cents": 5, "category": "other"}, 1)
    got = SMY.build(db, "2026-01-31", "month")
    assert sorted(str(e["machine_name"]) for e in got["entries"]) == ["Alpha", "None"]


def test_influx_tags_use_the_name():
    db = fresh()
    assert IF.tag_name(db, "host-a") == "Alpha" and IF.tag_name(db, "host-z") == "host-z"
    db.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, model, source_machine) VALUES ('1', 3600, 5, 'job', 'm', 'host-a')")
    lines = IF.earned_lines(db, 0, 7200)
    assert lines and "machine=Alpha" in lines[0] and "host-a" not in lines[0]
    assert "machine=Alpha" in IF.status_line("host-a", {"darkbloom": {"state": "idle"}}, 5, "Alpha")
