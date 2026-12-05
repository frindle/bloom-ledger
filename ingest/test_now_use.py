"""The home page's busy columns: /v1/status/now gives each Mac a `use` block from its reported minutes. Made-up data."""
import json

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
    NONE = {"jobs": None, "linux_used": None, "linux_total": None, "macos_used": None, "macos_total": None, "mode": None, "age_s": None, "fresh": False}
    assert use["mac-a"] == {"window_h": 24, "minutes": 10, "busy_frac": 0.3, "sandbox_frac": 0.2, "sandbox_jobs_now": None, "sandbox_now": NONE}
    assert use["mac-b"]["busy_frac"] == 0 and use["mac-b"]["sandbox_frac"] == 0 and use["mac-b"]["minutes"] == 1
    assert use["mac-c"] is None   # no minutes: the page says "No figures yet" rather than 0%


def test_unreported_minutes_do_not_count(tmp_path):
    v = NOW.view(make(tmp_path, [("mac-a", 1, 0, 50, 1), ("mac-a", 2, 1, 0, 0)]), NOW_TS, known=["mac-a"])
    assert v["machines"][0]["use"]["minutes"] == 1


def test_jobs_now_comes_from_the_fresh_snapshot(tmp_path):
    db = make(tmp_path, [("mac-a", 1, 1, 0, 1)])
    NOW.post(db, "mac-a", b'{"darkbloom": {"state": "idle"}, "sampler": {"sandbox_jobs": 2}}', NOW_TS - 10)
    assert NOW.view(db, NOW_TS, known=["mac-a"])["machines"][0]["use"]["sandbox_jobs_now"] == 2
    assert NOW.view(db, NOW_TS + 3600, known=["mac-a"])["machines"][0]["use"]["sandbox_jobs_now"] is None   # stale post: not known, not 0


def post_use(tmp_path, sandbox, sampler=2):
    tmp_path = tmp_path / str(len(list(tmp_path.glob("*"))))
    tmp_path.mkdir()
    db = make(tmp_path, [("mac-a", 1, 1, 0, 1)])
    body = {"darkbloom": {"state": "idle"}, "sampler": {"sandbox_jobs": sampler}}
    if sandbox is not None:
        body["sandbox"] = sandbox
    NOW.post(db, "mac-a", json.dumps(body).encode(), NOW_TS - 10)
    return NOW.view(db, NOW_TS, known=["mac-a"])["machines"][0]["use"]


SLOTS = {"linux": {"free": 0, "total": 3}, "macos": {"free": 2, "total": 2}}


def test_fresh_jobs_running_wins_over_the_sampler(tmp_path):
    use = post_use(tmp_path, {"jobs_running": 3, "status_age_s": 5, "mode": "accepting", "slots": SLOTS})
    assert use["sandbox_jobs_now"] == 3
    assert use["sandbox_now"] == {"jobs": 3, "linux_used": 3, "linux_total": 3, "macos_used": 0, "macos_total": 2,
                                  "mode": "accepting", "age_s": 15, "fresh": True}   # 5 s old when posted, the post 10 s old
    assert post_use(tmp_path, {"jobs_running": 0, "status_age_s": 170}, sampler=4)["sandbox_jobs_now"] == 0   # 180 s: fresh


def test_stale_or_missing_jobs_fall_back_to_the_sampler(tmp_path):
    assert post_use(tmp_path, {"jobs_running": 5, "status_age_s": 181})["sandbox_jobs_now"] == 2
    assert post_use(tmp_path, {"jobs_running": 5})["sandbox_jobs_now"] == 2   # no age: not known to be fresh
    assert post_use(tmp_path, {"jobs_running": "5", "status_age_s": 1})["sandbox_jobs_now"] == 2
    assert post_use(tmp_path, {"jobs_running": True, "status_age_s": 1})["sandbox_jobs_now"] == 2
    assert post_use(tmp_path, None)["sandbox_jobs_now"] == 2
    assert post_use(tmp_path, None, sampler=None)["sandbox_jobs_now"] is None


def test_slot_math_and_missing_slots(tmp_path):
    sn = post_use(tmp_path, {"jobs_running": 1, "status_age_s": 1, "slots": {"linux": {"free": 5, "total": 3}, "macos": {"total": 2}}})["sandbox_now"]
    assert (sn["linux_used"], sn["linux_total"]) == (0, 3)   # clamped at 0
    assert (sn["macos_used"], sn["macos_total"]) == (None, None)
    sn = post_use(tmp_path, {"jobs_running": 1, "status_age_s": 1})["sandbox_now"]
    assert sn["linux_used"] is None and sn["macos_total"] is None and sn["mode"] is None and sn["jobs"] == 1


def test_busy_slots_count_when_the_agent_reports_no_jobs(tmp_path):
    # The agent can say jobs_running 0 while two Linux slots are taken: the Mac is running work, so it is not Idle.
    slots = {"linux": {"free": 2, "total": 4}, "macos": {"free": 1, "total": 1}}
    use = post_use(tmp_path, {"jobs_running": 0, "status_age_s": 5, "slots": slots}, sampler=0)
    assert use["sandbox_jobs_now"] == 2 and use["sandbox_now"]["jobs"] == 2
    # Slots alone (no jobs_running) still give a live count; a higher jobs_running still wins.
    assert post_use(tmp_path, {"status_age_s": 5, "slots": slots}, sampler=0)["sandbox_jobs_now"] == 2
    assert post_use(tmp_path, {"jobs_running": 4, "status_age_s": 5, "slots": slots}, sampler=0)["sandbox_jobs_now"] == 4
    # All slots free and no jobs: Idle.
    free = {"linux": {"free": 4, "total": 4}, "macos": {"free": 1, "total": 1}}
    assert post_use(tmp_path, {"jobs_running": 0, "status_age_s": 5, "slots": free}, sampler=3)["sandbox_jobs_now"] == 0


def test_a_stale_reading_shows_no_jobs_or_slots(tmp_path):
    # The agent stopped 15 min ago: its last slots (2 of 2 Linux busy) say nothing about now.
    stale = {"state": "off", "status_age_s": 900, "jobs_running": None, "slots": {"linux": {"free": 0, "total": 2}}}
    use = post_use(tmp_path, stale, sampler=0)
    assert use["sandbox_jobs_now"] == 0
    sn = use["sandbox_now"]
    assert sn["jobs"] == 0 and sn["linux_used"] is None and sn["linux_total"] is None and sn["age_s"] == 910   # jobs: the sampler value, as in sandbox_jobs_now
    assert sn["mode"] is None   # a stopped agent's last mode is not its mode now
    use = post_use(tmp_path, {"jobs_running": 3, "status_age_s": 250, "slots": SLOTS}, sampler=1)
    assert use["sandbox_jobs_now"] == 1 and use["sandbox_now"]["jobs"] == 1 and use["sandbox_now"]["macos_used"] is None


def test_negative_numbers_count_as_missing(tmp_path):
    sn = post_use(tmp_path, {"jobs_running": -3, "status_age_s": 5,
                             "slots": {"linux": {"free": 1, "total": 2}, "macos": {"free": -5, "total": -2}}}, sampler=0)["sandbox_now"]
    assert (sn["macos_used"], sn["macos_total"]) == (None, None)
    assert sn["jobs"] == 1   # the one busy Linux slot; -3 is ignored
    assert post_use(tmp_path, {"jobs_running": 2, "status_age_s": -1}, sampler=4)["sandbox_jobs_now"] == 4


def test_the_posts_own_age_counts(tmp_path):
    # 175 s old when posted, the post 10 s old: 185 s, no longer "now"; the sampler value is used.
    use = post_use(tmp_path, {"jobs_running": 2, "status_age_s": 175, "mode": "accepting", "slots": SLOTS}, sampler=1)
    assert use["sandbox_jobs_now"] == 1
    assert use["sandbox_now"]["jobs"] == 1 and use["sandbox_now"]["mode"] is None and use["sandbox_now"]["age_s"] == 185
