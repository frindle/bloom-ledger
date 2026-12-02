"""The home page's busy columns: /v1/status/now gives each Mac a `use` block from its reported minutes. Made-up data."""
import bloom_accounting_index as A
import bloom_ingest as I
import bloom_now_store as NOW

NOW_TS = 1_800_000_000


def make(tmp_path, rows):
    db = I.open_db(tmp_path / "i.sqlite")
    A.create_schema(db)
    for mid, back_min, ok, tok, sbx in rows:
        db.execute("INSERT INTO power_minutes (machine_id, ts, power_ok, tokens_delta, sandbox_jobs) VALUES (?,?,?,?,?)",
                   (mid, NOW_TS - back_min * 60, ok, tok, sbx))
    db.commit()
    return db


def test_use_is_the_share_of_reported_minutes_busy_and_in_sandbox(tmp_path):
    rows = [("mac-a", i, 1, 10 if i < 3 else 0, 2 if 3 <= i < 5 else 0) for i in range(10)]
    rows += [("mac-b", 1, 1, 0, 0), ("mac-a", 30 * 60, 1, 99, 9)]   # mac-a's old row is outside the 24 h window
    v = NOW.view(make(tmp_path, rows), NOW_TS, known=["mac-a", "mac-b", "mac-c"])
    use = {m["machine_id"]: m["use"] for m in v["machines"]}
    assert use["mac-a"] == {"window_h": 24, "minutes": 10, "busy_frac": 0.3, "sandbox_frac": 0.2, "sandbox_jobs_now": 0}
    assert use["mac-b"]["busy_frac"] == 0 and use["mac-b"]["sandbox_frac"] == 0 and use["mac-b"]["minutes"] == 1
    assert use["mac-c"] is None   # no minutes: the page says "No figures yet" rather than 0%


def test_unreported_minutes_do_not_count(tmp_path):
    v = NOW.view(make(tmp_path, [("mac-a", 1, 0, 50, 1), ("mac-a", 2, 1, 0, 0)]), NOW_TS, known=["mac-a"])
    assert v["machines"][0]["use"]["minutes"] == 1


def test_jobs_now_comes_from_the_fresh_snapshot(tmp_path):
    db = make(tmp_path, [("mac-a", 1, 1, 0, 1)])
    NOW.post(db, "mac-a", b'{"darkbloom": {"state": "idle"}, "sampler": {"sandbox_jobs": 2}}', NOW_TS - 10)
    assert NOW.view(db, NOW_TS, known=["mac-a"])["machines"][0]["use"]["sandbox_jobs_now"] == 2
    assert NOW.view(db, NOW_TS + 3600, known=["mac-a"])["machines"][0]["use"]["sandbox_jobs_now"] == 0   # stale post
