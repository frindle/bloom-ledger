"""Frozen test: local work (own-work minutes) by purpose, the suggested business use, the log intake and the usage endpoint. Made-up data."""
import json
import sys
from pathlib import Path

import bloom_accounting_index as A
import bloom_accounting_localwork as LW
import bloom_accounting_machines as MA
import bloom_now_store as NOW
import bloom_ingest as I

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "client"))
import bloom_archive as AR  # noqa: E402

T0 = 1790812800   # 2026-10-01T00:00:00Z


def db_with(tmp_path, minutes):
    """minutes: [(machine, offset_min, tokens, other, sandbox)]"""
    db = I.open_db(tmp_path / "i.sqlite")
    A.create_schema(db)
    for mid, off, tok, other, sbx in minutes:
        db.execute("INSERT INTO power_minutes (machine_id, ts, power_ok, tokens_delta, other_work, sandbox_jobs) VALUES (?,?,1,?,?,?)",
                   (mid, T0 + off * 60, tok, other, sbx))
    db.commit()
    return db


MIN = [("m1", 0, 5, 0, 0), ("m1", 1, 0, 0, 2), ("m1", 2, 0, 1, 0), ("m1", 3, 0, 1, 0), ("m1", 4, 0, 1, 0), ("m1", 5, 0, 0, 0)]


def test_parse_line_and_store():
    assert LW.parse_line('{"start": 10, "end": 20, "purpose": "business", "label": " x "}') == (10, 20, "business", "x")
    for bad in ("nope", '{"start": 20, "end": 10, "purpose": "business"}', '{"start": 1, "end": 2, "purpose": "other"}', '{"start": true, "end": 2, "purpose": "personal"}'):
        assert LW.parse_line(bad) is None


def test_default_is_unchanged_and_suggestion_equals_paid_share(tmp_path):
    db = db_with(tmp_path, MIN)
    c = LW.period_counts(db, T0, T0 + 86400)["m1"]["2026-10"]
    assert c == {"measured": 6, "darkbloom": 1, "sandbox": 1, "local_business": 0, "local_personal": 0, "local_unclassified": 3, "idle": 1, "unverified": 3}
    assert LW.suggest(c) == {"darkbloom_bp": 3333, "other_business_bp": 0, "total_bp": 3333}


def test_log_intervals_and_untagged_setting(tmp_path):
    db = db_with(tmp_path, MIN)
    log = ('{"start": %d, "end": %d, "purpose": "business"}\n{"start": %d, "end": %d, "purpose": "personal"}\n'
           % (T0 + 120, T0 + 180, T0 + 180, T0 + 240))
    assert LW.store(db, "m1", log + "junk\n") == (2, 1)
    c = LW.period_counts(db, T0, T0 + 86400)["m1"]["2026-10"]
    assert (c["local_business"], c["local_personal"], c["local_unclassified"]) == (1, 1, 1)
    c = LW.period_counts(db, T0, T0 + 86400, {"m1": "business"})["m1"]["2026-10"]
    assert (c["local_business"], c["local_unclassified"]) == (2, 0)
    s = LW.suggest(c)
    assert s["total_bp"] == 6666 and s["darkbloom_bp"] == 3333 and s["darkbloom_bp"] + s["other_business_bp"] == s["total_bp"]


def test_usage_data_never_changes_stored_use(tmp_path):
    db = db_with(tmp_path, MIN)
    settings = {"machines": [{"id": "m1", "untagged_local_work": "business", "business_use_bp": {"2026": 2500}}]}
    out = LW.usage_data(db, 2026, settings, {"m1": "Mac A"})
    [m] = out["machines"]
    assert m["name"] == "Mac A" and m["current_bp"] == 2500 and m["suggested"]["total_bp"] == 10000 * 5 // 6
    assert list(m["months"]) == ["2026-10"] and "CPA" in out["note"]


def test_machine_setting_validates():
    base = {"id": "mac-a", "display_name": "A", "processor": "Apple M4", "ownership": "owned", "in_service": "2026-10-01",
            "business_mode": "auto_paid_hours", "purchase_cents": 100000, "depreciation_method": "straight_line"}
    for ok in (None, "unclassified", "business", "personal"):
        assert MA.validate_machine(dict(base, untagged_local_work=ok)) == {}
    assert list(MA.validate_machine(dict(base, untagged_local_work="work"))) == ["untagged_local_work"]


def test_index_routes_the_log_to_local_work(tmp_path):
    import hashlib
    root = tmp_path / "data"
    db = I.open_db(tmp_path / "i.sqlite")
    A.create_schema(db)
    payload = '{"start": 100, "end": 200, "purpose": "business", "label": "x"}\n'
    body = json.dumps({"path": "local-work/log.jsonl", "offset": 0, "bytes": len(payload)}, sort_keys=True).encode() + b"\n" + payload.encode()
    sha = hashlib.sha256(body).hexdigest()
    I.store_object(root, "m1", "log", sha, body)
    I.index_object(db, "m1", "log", sha, len(body), 1793300000.0)
    A.index_new(db, root)
    assert db.execute("SELECT machine_id, start, end, purpose, label FROM local_work").fetchall() == [("m1", 100, 200, "business", "x")]


def test_now_view_has_local_work(tmp_path):
    db = db_with(tmp_path, MIN)
    out = NOW.view(db, T0 + 6 * 60, ["m1"], {})
    lw = out["machines"][0]["local_work"]
    assert lw["minutes_today"] == 3 and lw["hours_today"] == 0.1 and lw["running"] is False


def test_client_rows_and_archive(tmp_path):
    raw = b'{"start": 1, "end": 2, "purpose": "business", "label": "' + b"x" * 200 + b'"}\nbad\n{"start": 3, "end": 2, "purpose": "personal"}\n'
    rows = AR.local_work_rows(raw).decode().splitlines()
    assert len(rows) == 1 and len(json.loads(rows[0])["label"]) == 80
    log, home, spool = tmp_path / "w.jsonl", tmp_path / "h", tmp_path / "spool"
    home.mkdir()
    log.write_bytes(raw)
    state = {}
    assert AR.archive_once(home, spool, state, 1793300000.0, "m1", agent_logs=[], local_work_log=log)["log"] == 1
    assert AR.archive_once(home, spool, state, 1793300060.0, "m1", agent_logs=[], local_work_log=log)["log"] == 0
