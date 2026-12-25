"""Digest lines per model: requests, energy while running requests, earnings as a multiple of power. Fake data."""
import datetime as dt
from zoneinfo import ZoneInfo

import bloom_accounting_index as A
import bloom_accounting_models as MD
import bloom_digest as DG
import bloom_ingest as I
import bloom_machine_profiles as MPR
from test_accounting_models import SCHED


TZ = "America/Los_Angeles"
DAY = "2026-11-29"
NOW = 1796000000


ROW = dict(machine_id="m1", model="a", bucket=None, jobs=3, earned_micro=9000, power_micro=1000, wh=10.0, basis="estimated", display_name="A")


def midnight(day):
    return int(dt.datetime.combine(dt.date.fromisoformat(day), dt.time(), ZoneInfo(TZ)).timestamp())


def ledger(tmp_path, models, rates=True, measured=False):
    """models: {name: (requests, micro each, Wh each minute)}; one served minute per request on Mac m1, and 60 idle minutes."""
    db = I.open_db(tmp_path / "i.sqlite")
    A.create_schema(db)
    t0 = midnight(DAY)
    i = 0
    for name, (n, micro, wh) in models.items():
        for _ in range(n):
            db.execute("INSERT INTO power_minutes (machine_id, ts, wh, interval_s, power_ok, dbk_state, other_work, tokens_delta,"
                       " sandbox_jobs) VALUES ('m1',?,?,60,1,'serving',0,5,0)", (t0 + 60 * i, wh))
            db.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, model, completion_tokens, source_machine, job_id)"
                       " VALUES (?,?,?,?,?,?,?,?)", ("e%d" % i, t0 + 60 * i + 1, micro, "job", name, 10, "m1", "j%d" % i))
            i += 1
    for k in range(60):
        db.execute("INSERT INTO power_minutes (machine_id, ts, wh, interval_s, power_ok, dbk_state, other_work, tokens_delta,"
                   " sandbox_jobs) VALUES ('m1',?,?,60,1,'idle',0,0,0)", (t0 + 3600 * 5 + 60 * k, 3.0))
    if rates:
        for k, v in (("rate_schedule", SCHED), ("rate_adder_usd_per_kwh", "0"), ("universal_charge_usd_per_kwh", "0"), ("county_fee_pct", "0")):
            import bloom_accounting_config as C
            C.set_setting(db, k, v, "2026-01-01", NOW)
    MPR.upsert_profile(db, "m1", {"display_name": "Alpha"}, NOW)
    db.commit()
    return db


def model_part(db):
    body, needs = DG.lines(DG.figures(db, TZ, DAY))
    return [ln for ln in body if ln.startswith("Check")], body


def test_a_normal_day_is_two_lines_and_a_weak_model_adds_a_check_line(tmp_path):
    part, body = model_part(ledger(tmp_path, {"big": (20, 70000, 20.0)}))
    assert part == [] and len(body) == 2 and body[0].startswith("Paid work ") and "Alpha " in body[0]
    (tmp_path / "b").mkdir()
    part, body = model_part(ledger(tmp_path / "b", {"loser": (10, 500, 20.0)}))
    assert part == ["Check: loser on Alpha does not cover its power (0.2x)"] and body[-1] == part[0]
    assert all(not DG.PRIVATE_RE.search(ln) for ln in body)


def test_no_check_line_while_the_rate_is_not_set(tmp_path):
    db = ledger(tmp_path, {"loser": (5, 100, 20.0)}, rates=False)
    assert model_part(db)[0] == []


def test_ratio_and_energy_text_never_trip_the_receiver_rule():
    for r in (0.0, 0.04, 0.95, 1.99, 2.0, 9.99, 10.0, 123456.0, 1e7):
        assert not DG.PRIVATE_RE.search("earns %s its power" % DG.ratio_text(r))
    assert MD.split_micro(7, [1, 1]) == [4, 3]


def test_a_ratio_between_half_and_one_still_does_not_cover(tmp_path):
    part, _ = model_part(ledger(tmp_path, {"close": (10, 1400, 20.0)}))
    assert part == ["Check: close on Alpha does not cover its power (0.7x)"]


def test_under_2x_on_a_few_jobs_is_not_flagged_but_on_a_real_days_work_it_is():
    def models(wh):
        return {"power_known": True, "rows": [dict(ROW, earned_micro=1100, power_micro=1000, wh=wh)]}
    assert DG.check_line(models(DG.CHECK_MIN_WH - 1)) == []
    assert DG.check_line(models(DG.CHECK_MIN_WH)) == ["Check: a on A earns under 2x its power (1.1x)"]
    assert DG.check_line({"power_known": True, "rows": [dict(ROW, earned_micro=500, wh=2.0)]})[0].endswith("does not cover its power (0.5x)")


def test_a_busy_day_never_goes_over_the_receivers_ten_lines_and_keeps_check_and_mac_lines(tmp_path):
    names = {"loser": (3, 100, 20.0)}
    db = ledger(tmp_path, names)
    for k in range(10):                                     # ten more Macs, each its own line, more than the limit alone
        mid = "x%d" % k
        db.execute("INSERT INTO power_minutes (machine_id, ts, wh, interval_s, power_ok, dbk_state, other_work, tokens_delta, sandbox_jobs)"
                   " VALUES (?,?,5,60,1,'idle',0,0,0)", (mid, midnight(DAY) + 3600 * 9))
        MPR.upsert_profile(db, mid, {"display_name": "Mac%d" % k}, NOW)
    db.commit()
    body = DG.lines(DG.figures(db, TZ, DAY))[0]
    assert body[0].startswith("Paid work ") and body[-1].startswith("Check:") and "Alpha " in body[0] and len(body) == 3
    assert all(not DG.PRIVATE_RE.search(ln) and len(ln) <= DG.MAX_LINE for ln in body)


def test_a_measured_model_with_no_jobs_still_gets_a_line_flagged_as_not_covering(tmp_path):
    db = ledger(tmp_path, {"big": (2, 70000, 20.0)}, measured=True)
    db.execute("INSERT INTO request_energy (machine_id, ref, model, start_ts, end_ts, energy_j) VALUES ('m1','g','ghost',?,?,7200.0)",
               (midnight(DAY) + 3600 * 5 + 5, midnight(DAY) + 3600 * 5 + 15))   # in an idle minute: 2 of its 3 Wh
    db.commit()
    part, body = model_part(db)
    assert any(ln.startswith("Check:") and "ghost on Alpha does not cover" in ln for ln in part)


def test_a_model_name_that_trips_the_receiver_rule_is_dropped(tmp_path):
    part, body = model_part(ledger(tmp_path, {"qwen-20250514": (3, 70000, 20.0)}))
    assert all(not DG.PRIVATE_RE.search(ln) for ln in body)


