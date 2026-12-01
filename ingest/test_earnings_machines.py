"""Daily earnings per Mac: attribution basis, 7/30/90 totals, empty days, a Mac added mid-period, the route. Fake numbers."""
import datetime as dt
import json
import sqlite3

import bloom_accounting_index as AX
import bloom_earnings_machines as EM
from server_fixture import web  # noqa: F401

TODAY = "2026-11-30"


def utc(*a):
    return int(dt.datetime(*a, tzinfo=dt.timezone.utc).timestamp())


def day_ts(offset, hour=12):
    d = dt.date.fromisoformat(TODAY) - dt.timedelta(days=offset)
    return utc(d.year, d.month, d.day, hour)


ROWS = [
    (day_ts(0), 3_000_000, "base", "a", "up"),       # exact: base reward owned by a
    (day_ts(0), 1_000_000, "job", "b", "up"),        # matched to b: estimate
    (day_ts(0), 500_000, "sandbox", None, "a"),      # no owner: uploader a, estimate
    (day_ts(6), 2_000_000, "job", "a", "up"),        # last day of the 7 day window
    (day_ts(7), 4_000_000, "job", "a", "up"),        # first day outside 7, inside 30
    (day_ts(29), 1_000_000, "job", "a", "up"),
    (day_ts(30), 8_000_000, "job", "a", "up"),       # outside 30, inside 90
    (day_ts(89), 16_000_000, "job", "a", "up"),
    (day_ts(90), 99_000_000, "job", "a", "up"),      # outside the window
]


def test_basis_of():
    assert EM.basis_of("base", "a") == "exact"
    assert EM.basis_of("job", "a") == "matched"
    assert EM.basis_of("job", None) == "uploader" and EM.basis_of("sandbox", None) == "uploader"


def test_each_day_is_split_per_mac_and_marks_estimates():
    s = EM.shape(ROWS, TODAY)
    last = s["days"][-1]
    assert last["date"] == TODAY
    assert last["machines"]["a"] == {"earned_micro": 3_500_000, "estimated_micro": 500_000}
    assert last["machines"]["b"] == {"earned_micro": 1_000_000, "estimated_micro": 1_000_000}
    assert last["total_micro"] == 4_500_000
    assert s["basis"] == "estimate"
    assert [m["id"] for m in s["machines"]] == ["a", "b"]   # the uploader "up" owns nothing and is not a Mac


def test_totals_over_7_30_90_days():
    t = EM.shape(ROWS, TODAY)["totals"]
    assert t["7"]["a"]["earned_micro"] == 3_500_000 + 2_000_000
    assert t["30"]["a"]["earned_micro"] == 5_500_000 + 4_000_000 + 1_000_000
    assert t["90"]["a"]["earned_micro"] == 10_500_000 + 8_000_000 + 16_000_000   # the row 90 days back is out
    assert t["7"]["b"]["earned_micro"] == t["90"]["b"]["earned_micro"] == 1_000_000
    assert t["7"]["a"]["exact_micro"] == 3_000_000   # only the base reward; the matched job and the uploader row are estimates
    assert t["7"]["a"]["estimated_micro"] == 2_000_000 + 500_000


def test_all_exact_when_only_base_rewards():
    s = EM.shape([(day_ts(1), 5, "base", "a", "up")], TODAY)
    assert s["basis"] == "exact" and s["totals"]["7"]["a"]["estimated_micro"] == 0


def test_days_without_data_are_zero_and_window_is_90_days():
    s = EM.shape(ROWS, TODAY)
    assert len(s["days"]) == 90 and s["days"][0]["date"] == "2026-09-02"
    quiet = s["days"][-3]
    assert quiet["total_micro"] == 0 and quiet["machines"]["a"] == {"earned_micro": 0, "estimated_micro": 0}
    empty = EM.shape([], TODAY)
    assert empty["machines"] == [] and len(empty["days"]) == 90 and empty["basis"] == "exact"
    assert all(d["total_micro"] == 0 and d["machines"] == {} for d in empty["days"])


def test_mac_added_mid_period_reads_zero_before_and_carries_first_day():
    rows = [(day_ts(40), 7, "job", "a", "up"), (day_ts(3), 9, "job", "new", "up")]
    s = EM.shape(rows, TODAY, {"new": "Box New"})
    new = next(m for m in s["machines"] if m["id"] == "new")
    assert new["first_day"] == (dt.date.fromisoformat(TODAY) - dt.timedelta(days=3)).isoformat() and new["name"] == "Box New"
    assert all(d["machines"]["new"]["earned_micro"] == 0 for d in s["days"] if d["date"] < new["first_day"])
    assert s["totals"]["90"]["new"]["earned_micro"] == 9 and s["totals"]["30"]["a"]["earned_micro"] == 0
    assert s["totals"]["90"]["a"]["earned_micro"] == 7


def test_a_mac_seen_only_in_the_power_log_is_listed_with_zero():
    s = EM.shape([], TODAY, seen={"idle": day_ts(2)})
    assert [m["id"] for m in s["machines"]] == ["idle"]
    assert s["totals"]["7"]["idle"]["earned_micro"] == 0


def test_build_reads_the_ledger_and_prefers_owner_over_uploader():
    db = sqlite3.connect(":memory:")
    AX.create_schema(db)
    db.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, completion_tokens, source_machine, owner_machine) VALUES ('e1', ?, 5, 'job', 1, 'up', 'a')", (day_ts(0),))
    db.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, completion_tokens, source_machine) VALUES ('e2', ?, 3, 'job', 1, 'up')", (day_ts(0),))
    db.execute("INSERT INTO power_minutes (machine_id, ts, wh, interval_s, power_ok) VALUES ('c', ?, 1, 60, 1)", (day_ts(4),))
    db.commit()
    s = EM.build(db, TODAY)
    assert [m["id"] for m in s["machines"]] == ["a", "c", "up"]
    assert s["totals"]["7"]["a"]["earned_micro"] == 5 and s["totals"]["7"]["up"]["earned_micro"] == 3
    assert s["totals"]["7"]["c"]["earned_micro"] == 0


def test_route_serves_json_and_rejects_queries_and_writes(web):  # noqa: F811
    code, ctype, body = web("GET", "/v1/earnings/machines")
    assert code == 200 and ctype == "application/json"
    out = json.loads(body)
    assert out["machines"] == [] and len(out["days"]) == 90 and set(out["totals"]) == {"7", "30", "90"}
    assert web("GET", "/v1/earnings/machines?x=1")[0] == 400
    assert web("POST", "/v1/earnings/machines", body=b"{}")[0] in (404, 405, 501)


def test_home_page_has_the_per_mac_section():
    import bloom_accounting_page as PG
    html = PG.render_page()
    assert 'id="mach-days"' in html and "/v1/earnings/machines" in html and html.count("<script>") == 1
