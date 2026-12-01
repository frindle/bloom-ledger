"""Which machine earned each Darkbloom entry: base rewards by Darkbloom machine id, jobs by busy-minute match. Fake data."""
import hashlib
import json

import bloom_accounting_index as A
import bloom_accounting_owner as OWN
import bloom_accounting_report as R
import bloom_ingest as I

T0 = 1796083200  # 2026-12-01T00:00:00Z
NOW = T0 + 86400.0
HDR = "ts_utc,interval_s,samples,power_ok,avg_w,max_w,wh,dbk_up,dbk_state,tokens_delta,other_work,machine_id"


def iso(ts):
    import datetime as dt
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def db_at(tmp_path):
    db = I.open_db(tmp_path / "i.sqlite")
    A.create_schema(db)
    return db


def minute(db, machine, ts, tokens):
    db.execute("INSERT INTO power_minutes (machine_id, ts, wh, interval_s, power_ok, dbk_state, other_work, tokens_delta)"
               " VALUES (?, ?, 1, 60, 1, 'serving', 0, ?)", (machine, ts, tokens))


def job(db, lid, ts, pid, tokens=50, uploader="up"):
    db.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, model, job_id, completion_tokens, source_machine,"
               " provider_id) VALUES (?, ?, 10, 'job', 'm', ?, ?, ?, ?)", (lid, ts, "j" + lid, tokens, uploader, pid))


def owners(db):
    return dict(db.execute("SELECT ledger_id, " + A.EARN_MACHINE_SQL + " FROM earnings"))


def test_decide_takes_a_clear_hit_winner():
    assert OWN.decide({"desk": (0.02, -0.1), "rack1": (1.0, 0.8), "rack2": (0.62, 0.28)}) == "rack1"
    assert OWN.decide({"desk": (0.04, -0.2), "rack1": (0.61, 0.15), "rack2": (1.0, 0.56)}) == "rack2"
    assert OWN.decide({"rack1": (1.0, -0.2), "rack2": (0.0, 0.0)}) == "rack1"
    assert OWN.decide({"desk": (1.0, 0.1)}) == "desk"


def test_decide_falls_back_to_correlation_then_gives_up():
    assert OWN.decide({"rack1": (1.0, 0.7), "rack2": (0.95, 0.1)}) == "rack1"
    assert OWN.decide({"rack1": (1.0, 0.4), "rack2": (0.95, 0.3)}) is None  # both busy, tokens don't tell them apart
    assert OWN.decide({"a": (0.67, 0.1), "b": (0.67, 0.1), "c": (0.67, 0.1)}) is None  # nobody clearly busy
    assert OWN.decide({}) is None


def test_attribute_matches_jobs_to_the_busy_machine(tmp_path):
    db = db_at(tmp_path)
    for i in range(20):  # rack1 busy on even minutes, rack2 on odd, desk idle throughout
        ts = T0 + 60 * (i + 1)
        minute(db, "rack1", ts, 500 if i % 2 == 0 else 0)
        minute(db, "rack2", ts, 500 if i % 2 else 0)
        minute(db, "desk", ts, 0)
        job(db, "e%d" % i, ts - 30, "pid-even" if i % 2 == 0 else "pid-odd")
    job(db, "lone", T0 + 99999, "pid-gone")  # no machine logged power then
    db.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, source_machine) VALUES ('sbx', ?, 3, 'sandbox', 'up')", (T0,))
    assert OWN.attribute(db) == 2
    o = owners(db)
    assert {o["e%d" % i] for i in range(0, 20, 2)} == {"rack1"}
    assert {o["e%d" % i] for i in range(1, 20, 2)} == {"rack2"}
    assert o["lone"] == "up" and o["sbx"] == "up"  # undecided and sandbox stay on the uploader


def test_attribute_window_only_touches_nearby_connections(tmp_path):
    db = db_at(tmp_path)
    minute(db, "rack1", T0 + 60, 500)
    job(db, "near", T0 + 30, "p1")
    job(db, "far", T0 + 10 * 86400, "p2")
    db.execute("UPDATE earnings SET owner_machine = 'stale' WHERE ledger_id = 'far'")
    OWN.attribute(db, T0, T0 + 3600)
    o = owners(db)
    assert o["near"] == "rack1" and o["far"] == "stale"


def put(db, root, machine, path, offset, payload):
    body = json.dumps({"path": path, "offset": offset, "bytes": len(payload)}, sort_keys=True).encode() + b"\n" + payload.encode()
    sha = hashlib.sha256(body).hexdigest()
    I.store_object(root, machine, "log", sha, body)
    I.index_object(db, machine, "log", sha, len(body), NOW)


def test_index_new_attributes_shared_archive_entries(tmp_path):
    """Both Macs upload the same account archive; earnings follow the Mac that served them, not the first uploader."""
    root = tmp_path / "data"
    db = db_at(tmp_path)
    archive = []
    power = {"desk": [HDR], "rack": [HDR]}
    for i in range(10):
        ts = T0 + 60 * (i + 1)
        power["desk"].append("%s,60,60,1,30,40,0.5,1,serving,%d,0,dbk-desk" % (iso(ts), 0))
        power["rack"].append("%s,60,60,1,90,99,1.5,1,serving,%d,0,dbk-rack" % (iso(ts), 400))
        archive.append({"_id": "J%d" % i, "created_at": iso(ts - 20), "amount_micro_usd": 100, "job_id": "j%d" % i,
                        "model": "m", "completion_tokens": 40, "provider_id": "conn-rack", "provider_key": "k"})
    archive.append({"_id": "B1", "created_at": iso(T0 + 300), "amount_micro_usd": 7, "job_id": "floor:x",
                    "model": "base_reward", "provider_key": "machine:dbk-rack"})
    text = "".join(json.dumps(e) + "\n" for e in archive)
    put(db, root, "desk", "earnings-archive/earnings-2026-12.jsonl", 0, text)  # desk uploads first and would win
    put(db, root, "rack", "earnings-archive/earnings-2026-12.jsonl", 0, text)
    put(db, root, "desk", "power/power-log-2026-12.csv", 0, "\n".join(power["desk"]) + "\n")
    put(db, root, "rack", "power/power-log-2026-12.csv", 0, "\n".join(power["rack"]) + "\n")
    A.index_new(db, root)
    assert dict(db.execute("SELECT dbk_id, machine_id FROM dbk_machines")) == {"dbk-desk": "desk", "dbk-rack": "rack"}
    assert set(db.execute("SELECT DISTINCT source_machine FROM earnings")) == {("desk",)}
    assert set(owners(db).values()) == {"rack"}
    rack = R.day_rows(db, "UTC", "2026-12-01", "2026-12-01", machine="rack")
    desk = R.day_rows(db, "UTC", "2026-12-01", "2026-12-01", machine="desk")
    assert sum(r["earned_micro"] for r in rack) == 1007
    assert sum(r["earned_micro"] for r in desk) == 0
    # A rebuild from the raw objects lands the same way.
    A.reset(db)
    A.index_new(db, root)
    assert set(owners(db).values()) == {"rack"}
