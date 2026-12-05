"""Earnings minus electricity per model: split of each minute by tokens, buckets, reconciliation with the summary. Fake data."""
import datetime as dt
import json
import math
import random
import sqlite3

import pytest

import bloom_accounting_index as AX
import bloom_accounting_models as MD
import bloom_accounting_report as RP
import bloom_accounting_summary as AS
from server_fixture import web  # noqa: F401

SCHED = [{"months": list(range(1, 13)), "periods": [{"start": "00:00", "end": "24:00", "rate": "0.10"}]}]
S = {"rate_schedule": SCHED, "rate_adder_usd_per_kwh": "0", "universal_charge_usd_per_kwh": "0", "county_fee_pct": "0",
     "local_timezone": "UTC"}
DAY = "2026-10-15"


def utc(*a):
    return int(dt.datetime(*a, tzinfo=dt.timezone.utc).timestamp())


T0 = utc(2026, 10, 15, 12, 0)


def make():
    db = sqlite3.connect(":memory:")
    AX.create_schema(db)
    return db


def minute(db, ts, wh=1000.0, tok=0, other=0, sbx=0, ok=1, machine="m4"):
    db.execute("INSERT INTO power_minutes (machine_id, ts, wh, interval_s, power_ok, other_work, tokens_delta, sandbox_jobs)"
               " VALUES (?,?,?,60,?,?,?,?)", (machine, ts, wh, ok, other, tok, sbx))


def earn(db, ts, micro, model="alpha", tokens=100, kind="job", machine="m4", owner=None, job=None):
    n = db.execute("SELECT COUNT(*) FROM earnings").fetchone()[0]
    db.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, model, job_id, completion_tokens, source_machine, owner_machine)"
               " VALUES (?,?,?,?,?,?,?,?,?)", ("L%d" % n, ts, micro, kind, model, job or "j%d" % n, tokens, machine, owner))


def by(out):
    return {(r["machine_id"], r["bucket"] or r["model"]): r for r in out["rows"]}


def run(db, **kw):
    return MD.model_net(db, DAY, DAY, settings=kw.pop("settings", S), **kw)


def test_two_models_in_one_minute_split_by_tokens():
    db = make()
    minute(db, T0, wh=1000.0, tok=400)
    earn(db, T0 + 5, 7000, "alpha", 300)
    earn(db, T0 + 9, 3000, "beta", 100)
    r = by(run(db))
    # 1 kWh at $0.10 = 100000 micro, split 3:1
    assert (r["m4", "alpha"]["power_micro"], r["m4", "beta"]["power_micro"]) == (75000, 25000)
    assert (r["m4", "alpha"]["wh"], r["m4", "beta"]["wh"]) == (750.0, 250.0)
    assert r["m4", "alpha"]["net_micro"] == 7000 - 75000 and r["m4", "alpha"]["jobs"] == 1 and r["m4", "alpha"]["tokens"] == 300
    assert r["m4", "alpha"]["micro_per_kwh"] == int(7000 * 1000 / 750.0)
    assert r["m4", "alpha"]["minute_share"] == 0.75 and r["m4", "beta"]["minute_share"] == 0.25


def test_split_adds_up_exactly_and_zero_tokens_weigh_one():
    db = make()
    minute(db, T0, wh=333.0, tok=1)
    for m in ("a", "b", "c"):
        earn(db, T0 + 1, 10, m, 0)
    rows = [r for r in run(db)["rows"]]
    assert sum(r["power_micro"] for r in rows) == 33300 and sorted(r["power_micro"] for r in rows) == [11100] * 3
    assert MD.split_micro(10, [1, 1, 1]) == [4, 3, 3] and MD.split_micro(5, [3, 1]) == [4, 1]


def test_sandbox_minute_goes_to_the_sandbox_bucket_with_sandbox_earnings():
    db = make()
    minute(db, T0, wh=500.0, tok=50, sbx=2)
    earn(db, T0 + 3, 900, "alpha", 40)           # a GPU job in a Sandbox minute is earned, but the minute's power is Sandbox's
    earn(db, T0 + 4, 4000, "sbx-img", 0, kind="sandbox")
    r = by(run(db))
    assert r["m4", "sandbox"]["power_micro"] == 50000 and r["m4", "sandbox"]["earned_micro"] == 4000 and r["m4", "sandbox"]["wh"] == 500.0
    assert r["m4", "alpha"]["power_micro"] == 0 and r["m4", "alpha"]["earned_micro"] == 900 and r["m4", "alpha"]["minute_share"] == 0.0


def test_idle_minute_goes_to_idle_own_work_to_other_and_a_serving_minute_with_no_payment_to_unattributed():
    db = make()
    minute(db, T0, wh=100.0)
    minute(db, T0 + 60, wh=200.0, tok=30)        # served tokens, but no payment landed in that minute
    minute(db, T0 + 120, wh=50.0, other=1)
    r = by(run(db))
    assert r["m4", "idle"]["power_micro"] == 10000 and r["m4", "idle"]["wh"] == 100.0 and r["m4", "idle"]["earned_micro"] == 0
    assert r["m4", "other"]["power_micro"] == 5000
    assert r["m4", "idle"]["bucket"] == "idle" and r["m4", "idle"]["net_micro"] == -10000
    u = r["m4", "unattributed"]
    assert u["bucket"] == "unattributed" and u["wh"] == 200.0 and u["power_micro"] == 20000 and u["minutes"] == 1.0


def test_a_serving_minute_without_a_payment_is_unattributed_not_idle_and_the_totals_reconcile():
    db = make()
    minute(db, T0, wh=100.0, tok=10)                    # paid in its own minute
    earn(db, T0 + 5, 4000, "alpha", 10)
    minute(db, T0 + 60, wh=200.0, tok=30)               # served, paid only in a later minute
    minute(db, T0 + 120, wh=50.0)                       # idle
    earn(db, T0 + 600, 3000, "alpha", 30)               # lands in a minute with no meter reading
    db.commit()
    out = run(db)
    r = by(out)
    assert r["m4", "idle"]["wh"] == 50.0 and r["m4", "unattributed"]["wh"] == 200.0 and r["m4", "unattributed"]["jobs"] == 0
    assert r["m4", "alpha"]["wh"] == 100.0 and r["m4", "alpha"]["earned_micro"] == 7000
    tot = RP.totals(RP.day_rows(db, "UTC", DAY, DAY, None, S))
    assert out["totals"]["power_micro"] == tot["cost_micro"] == 35000 and out["totals"]["earned_micro"] == tot["earned_micro"] == 7000
    assert out["totals"]["wh"] == pytest.approx(350.0)


def test_base_rewards_have_no_power_and_unmetered_minutes_are_skipped():
    db = make()
    earn(db, T0, 2500, None, 0, kind="base")
    minute(db, T0, wh=900.0, ok=0)
    r = by(run(db))
    assert r["m4", "base"]["earned_micro"] == 2500 and r["m4", "base"]["power_micro"] == 0 and r["m4", "base"]["net_micro"] == 2500
    assert ("m4", "idle") not in r


def test_machine_filter_and_owner_over_uploader():
    db = make()
    for m in ("m4", "m5"):
        minute(db, T0, wh=1000.0, tok=10, machine=m)
    earn(db, T0 + 1, 1000, "alpha", 10, machine="m4")
    earn(db, T0 + 2, 2000, "alpha", 10, machine="m4", owner="m5")   # uploaded by m4, earned by m5
    both = by(run(db))
    assert both["m4", "alpha"]["earned_micro"] == 1000 and both["m5", "alpha"]["earned_micro"] == 2000
    only = run(db, machine="m5")
    assert {(r["machine_id"], r["model"]) for r in only["rows"]} == {("m5", "alpha")}
    assert only["totals"]["earned_micro"] == 2000 and only["totals"]["power_micro"] == 100000
    assert only["machine"] == "m5"


def test_rate_unset_gives_null_never_zero():
    db = make()
    minute(db, T0, wh=1000.0, tok=10)
    earn(db, T0 + 1, 1000, "alpha", 10)
    for settings in (None, {k: v for k, v in S.items() if k != "rate_schedule"}, dict(S, county_fee_pct=None)):
        out = run(db, settings=settings)
        r = by(out)["m4", "alpha"]
        assert r["power_micro"] is None and r["net_micro"] is None and r["earned_micro"] == 1000 and r["wh"] == 1000.0
        assert out["totals"]["power_micro"] is None and out["totals"]["net_micro"] is None and out["power_known"] is False
        assert out["power_reason"].startswith("UNKNOWN")
    assert "rate schedule" in run(db, settings=None)["power_reason"]
    assert run(db)["power_known"] is True and run(db)["power_reason"] is None


def test_minute_outside_the_schedule_is_null_for_the_rows_it_touches():
    db = make()
    sched = [{"months": [1], "periods": [{"start": "00:00", "end": "24:00", "rate": "0.10"}]}]
    minute(db, T0, wh=1000.0, tok=10)
    earn(db, T0 + 1, 1000, "alpha", 10)
    out = run(db, settings=dict(S, rate_schedule=sched))
    assert by(out)["m4", "alpha"]["power_micro"] is None and out["power_reason"].startswith("UNKNOWN")


def test_reconciles_with_the_summary():
    db = make()
    t = T0
    for i in range(30):
        m = "m4" if i % 2 else "m5"
        minute(db, t + 60 * i, wh=100.0 + i * 7.3, tok=5 if i % 3 else 0, other=int(i % 11 == 0), sbx=int(i % 5 == 0), machine=m)
        if i % 4 == 0:
            earn(db, t + 60 * i + 2, 1000 + i, "alpha", 10 + i, machine=m)
            earn(db, t + 60 * i + 20, 333 + i, "beta", i, machine=m)
        if i % 5 == 0:
            earn(db, t + 60 * i + 3, 777, "x", 0, kind="sandbox", machine=m)
    earn(db, T0 + 7, 55, None, 0, kind="base", machine="m4")
    earn(db, T0 + 8, 66, "alpha", 5, machine=None)         # tied to no Mac
    minute(db, T0 + 3600, wh=10.0, ok=0)
    db.commit()
    for machine in (None, "m4", "m5"):
        out = run(db, machine=machine)
        rows = RP.day_rows(db, "UTC", DAY, DAY, machine, S)
        tot = RP.totals(rows)
        assert out["totals"]["earned_micro"] == tot["earned_micro"] and out["totals"]["power_micro"] == tot["cost_micro"]
        assert out["totals"]["wh"] == pytest.approx(tot["wh"]) and out["totals"]["tokens"] == tot["tokens"]
        assert out["totals"]["net_micro"] == tot["earned_micro"] - tot["cost_micro"]
        assert sum(r["minute_share"] or 0 for r in out["rows"] if r["machine_id"] == (machine or "m4")) == pytest.approx(1.0)
    assert RP.totals(RP.day_rows(db, "UTC", DAY, DAY, None, S))["earned_micro"] == sum(r["earned_micro"] for r in run(db)["rows"])


def test_period_edges_are_the_utc_accounting_day():
    db = make()
    first, last = utc(2026, 10, 15, 0, 0), utc(2026, 10, 15, 23, 59)
    for ts in (first - 60, first, last, last + 60):
        minute(db, ts, wh=1000.0, tok=1)
        earn(db, ts + 1, 100, "alpha", 1)
    out = run(db, settings=dict(S, local_timezone="America/Los_Angeles"))
    r = by(out)["m4", "alpha"]
    assert r["jobs"] == 2 and r["earned_micro"] == 200 and r["power_micro"] == 200000
    two = MD.model_net(db, "2026-10-14", "2026-10-15", settings=S)
    assert by(two)["m4", "alpha"]["jobs"] == 3   # the 23:59 payment on the 14th, and both on the 15th (+1s past midnight counts)


def test_rows_sorted_by_net_with_buckets_last():
    db = make()
    minute(db, T0, wh=10.0, tok=1)
    minute(db, T0 + 60, wh=5000.0, tok=1)
    minute(db, T0 + 120, wh=1.0)
    earn(db, T0 + 1, 9000, "small", 1)
    earn(db, T0 + 61, 50000, "big", 1)
    earn(db, T0 + 5, 1, None, 0, kind="base")
    assert [r["bucket"] or r["model"] for r in run(db)["rows"]] == ["small", "big", "base", "idle"]


def test_route_matches_the_arguments_of_the_summary(web):  # noqa: F811
    status, ctype, body = web("GET", "/v1/accounting/models?period=month&today=2026-10-31")
    m = json.loads(body)
    assert status == 200 and ctype == "application/json" and (m["start"], m["end"], m["period"]) == ("2026-10-01", "2026-10-31", "month")
    assert m["rows"] == [] and m["power_known"] is False
    assert web("GET", "/v1/accounting/models?period=decade&today=2026-10-31")[0] == 400
    assert web("GET", "/v1/accounting/models?today=nope")[0] == 400
    assert json.loads(web("GET", "/v1/accounting/models?period=ytd&machine=m4&today=2026-10-31")[2])["machine"] == "m4"
    assert web("POST", "/v1/accounting/models", b"{}")[0] != 200


def test_route_serves_rows_from_the_database(web):  # noqa: F811
    db = web.db
    AX.create_schema(db)
    minute(db, T0, wh=100.0, tok=3)
    earn(db, T0 + 1, 500, "alpha", 3)
    db.commit()
    m = json.loads(web("GET", "/v1/accounting/models?period=day&today=" + DAY)[2])
    assert [(r["model"], r["earned_micro"], r["power_micro"]) for r in m["rows"]] == [("alpha", 500, None)]
    assert AS.build(db, DAY, "day")["totals"]["earned_micro"] == 500


def request(db, ref, ts, joules, model="alpha", flags=None, machine="m4", dur=10.0, job=None):
    db.execute("INSERT INTO request_energy (machine_id, ref, model, start_ts, end_ts, output_tokens, energy_j, flags, job_id)"
               " VALUES (?,?,?,?,?,?,?,?,?)", (machine, ref, model, ts, ts + dur, 10, joules, flags, job))


def test_estimated_without_the_table_or_rows():
    db = make()
    minute(db, T0, wh=1000.0, tok=4)
    earn(db, T0 + 1, 1000, "alpha", 4)
    db.execute("DROP TABLE request_energy")      # an older database: no table at all
    assert run(db)["basis"] == "estimated" and by(run(db))["m4", "alpha"]["basis"] == "estimated"
    AX.create_schema(db)                         # the real schema (#65): the table exists, without rows
    assert run(db)["basis"] == "estimated" and by(run(db))["m4", "alpha"]["power_micro"] == 100000


def test_measured_energy_replaces_the_split_and_the_rest_goes_to_idle():
    db = make()
    minute(db, T0, wh=1000.0, tok=4)
    minute(db, T0 + 60, wh=500.0)
    earn(db, T0 + 1, 9000, "alpha", 4, job="J1")
    request(db, "r1", T0 + 2, 1800.0, job="J1")            # 0.5 Wh
    request(db, "r2", T0 + 20, 1800.0)                     # 0.5 Wh
    request(db, "r3", T0 + 30, 99999.0, model="gamma", flags="partial,contended")   # contended: left out
    request(db, "r4", T0 + 40, 7200.0, model="beta", flags="short")  # 2 Wh, a model with no payment here
    out = run(db)
    r = by(out)
    assert out["basis"] == "measured" and r["m4", "alpha"]["basis"] == "measured" and ("m4", "gamma") not in r
    assert r["m4", "alpha"]["wh"] == pytest.approx(1.0) and r["m4", "alpha"]["power_micro"] == 100 and r["m4", "alpha"]["earned_micro"] == 9000
    assert r["m4", "beta"]["wh"] == pytest.approx(2.0) and r["m4", "beta"]["power_micro"] == 200 and r["m4", "beta"]["earned_micro"] == 0
    # nothing is lost: the unexplained remainder of the metered power sits in idle
    assert r["m4", "idle"]["power_micro"] == 150000 - 300
    assert out["totals"]["power_micro"] == 150000 and out["totals"]["wh"] == pytest.approx(1500.0)


def test_measured_is_per_mac_and_period_and_needs_rates():
    db = make()
    for m in ("m4", "m5"):
        minute(db, T0, wh=1000.0, tok=4, machine=m)
        earn(db, T0 + 1, 1000, "alpha", 4, machine=m, job="J" + m)
    request(db, "r1", T0 + 2, 3600.0, machine="m4", job="Jm4")   # only m4 is measured
    request(db, "old", T0 - 86400 * 3, 3600.0, machine="m5", job="Jm5")   # outside the period
    r = by(run(db))
    assert r["m4", "alpha"]["basis"] == "measured" and r["m5", "alpha"]["basis"] == "estimated"
    assert run(db)["basis"] == "mixed"
    assert by(run(db, settings=None))["m4", "alpha"]["power_micro"] is None


def test_the_literal_machine_expression_matches_the_index_constant():
    import inspect
    assert AX.EARN_MACHINE_SQL in inspect.getsource(MD)


def test_a_partly_measured_period_is_mixed_and_uses_each_days_own_source():
    db = make()
    for d in (0, 1):                                      # two UTC days of the same period, the first one measured
        minute(db, T0 + 86400 * d, wh=1000.0, tok=4)
        earn(db, T0 + 86400 * d + 1, 5000, "alpha", 4, job="J%d" % d)
    request(db, "r1", T0 + 2, 7200.0, job="J0")           # 2 Wh on day one
    out = MD.model_net(db, DAY, "2026-10-16", settings=S)
    a = by(out)["m4", "alpha"]
    assert a["basis"] == "mixed" and out["basis"] == "mixed"
    assert a["wh"] == pytest.approx(2.0 + 1000.0) and a["power_micro"] == 200 + 100000     # day one measured, day two estimated
    assert by(out)["m4", "idle"]["wh"] == pytest.approx(998.0)
    assert out["totals"]["wh"] == pytest.approx(2000.0) and out["totals"]["power_micro"] == 200000
    assert by(MD.model_net(db, DAY, DAY, settings=S))["m4", "alpha"]["basis"] == "measured"
    assert by(MD.model_net(db, "2026-10-16", "2026-10-16", settings=S))["m4", "alpha"]["basis"] == "estimated"


def test_a_measured_model_with_no_jobs_is_a_row_with_zero_earnings():
    db = make()
    minute(db, T0, wh=100.0)
    request(db, "r1", T0 + 2, 3600.0, model="ghost")
    r = by(run(db))["m4", "ghost"]
    assert r["jobs"] == 0 and r["earned_micro"] == 0 and r["wh"] == pytest.approx(1.0) and r["power_micro"] == 100 and r["net_micro"] == -100


def test_the_covering_index_exists_and_is_created_twice_without_error():
    db = make()
    AX.create_schema(db)
    cols = [r[2] for r in db.execute("PRAGMA index_info(earnings_models)")]
    assert cols == ["ts", "kind", "owner_machine", "source_machine", "model", "completion_tokens", "micro_usd"]
    assert "COVERING INDEX earnings_models" in " ".join(str(r) for r in db.execute(
        "EXPLAIN QUERY PLAN SELECT COALESCE(owner_machine, source_machine), ts / 60, model, COUNT(*), SUM(completion_tokens), SUM(micro_usd)"
        " FROM earnings WHERE ts >= 0 AND ts < 9 AND COALESCE(kind, 'job') NOT IN ('sandbox', 'base') GROUP BY 1, 2, 3"))


def test_null_kind_is_a_job_and_reconciles():
    db = make()
    minute(db, T0, wh=1000.0, tok=4)
    earn(db, T0 + 1, 1000, "alpha", 4, kind=None)
    out = MD.model_net(db, DAY, DAY, settings=S)
    assert out["totals"]["earned_micro"] == RP.totals(RP.day_rows(db, "UTC", DAY, DAY, None, S))["earned_micro"] == 1000


def test_measured_energy_is_priced_at_its_own_minute():
    sched = [{"months": [10], "periods": [{"start": "00:00", "end": "12:00", "rate": "0.10"}, {"start": "12:00", "end": "24:00", "rate": "0.30"}]}]
    db = make()
    minute(db, T0, wh=1000.0, tok=4)
    earn(db, T0 + 1, 1000, "alpha", 4, job="J1")
    request(db, "r1", T0 + 2, 3600.0 * 10, job="J1")   # 10 Wh at 12:00 -> 0.30/kWh -> 3000 micro
    assert by(MD.model_net(db, DAY, DAY, settings=dict(S, rate_schedule=sched)))["m4", "alpha"]["power_micro"] == 3000


def test_an_unpriced_measured_minute_makes_power_unknown():
    sched = [{"months": [10], "periods": [{"start": "00:00", "end": "24:00", "rate": "0.10"}]}]
    db = make()
    minute(db, utc(2026, 10, 31, 12, 0), wh=1000.0, tok=4)
    minute(db, utc(2026, 11, 1, 1, 0), wh=1000.0, tok=4)
    request(db, "r1", utc(2026, 11, 1, 1, 0), 3600.0)
    assert MD.model_net(db, "2026-10-31", "2026-11-01", settings=dict(S, rate_schedule=sched))["power_known"] is False


def test_an_unpriced_estimated_minute_stays_unknown_when_a_measured_request_replaces_its_day():
    sched = [{"months": [10], "periods": [{"start": "00:00", "end": "12:00", "rate": "0.10"}]}]
    db = make()
    minute(db, utc(2026, 10, 15, 13, 0), wh=1000.0, tok=4)          # 13:00 is outside the entered schedule
    earn(db, utc(2026, 10, 15, 13, 0) + 1, 1000, "alpha", 4, job="J1")
    minute(db, utc(2026, 10, 15, 10, 0), wh=10.0, tok=4)
    request(db, "r1", utc(2026, 10, 15, 10, 0), 3600.0, job="J1")   # priced, tied to the payment in the unpriced minute
    out = run(db, settings=dict(S, rate_schedule=sched))
    assert by(out)["m4", "alpha"]["basis"] == "measured" and out["power_known"] is False and out["totals"]["power_micro"] is None


def no_negative(out):
    bad = [(r["machine_id"], r["model"], r["wh"], r["power_micro"]) for r in out["rows"]
           if r["wh"] < -1e-9 or (r["power_micro"] is not None and r["power_micro"] < 0)]
    assert not bad, bad


def test_a_measured_day_replaces_the_unattributed_bucket_and_idle_stays_non_negative():
    db = make()
    minute(db, T0, wh=1000.0, tok=4)                    # served, but the payment landed a minute later
    minute(db, T0 + 60, wh=0.0)
    earn(db, T0 + 61, 5000, "alpha", 4, job="J1")
    request(db, "r1", T0 + 2, 3600.0 * 900, job="J1")   # 900 Wh measured in the first minute
    out = run(db)
    r = by(out)
    assert r["m4", "alpha"]["wh"] == pytest.approx(900.0) and r["m4", "alpha"]["basis"] == "measured"
    assert r["m4", "idle"]["wh"] == pytest.approx(100.0) and r["m4", "idle"]["power_micro"] == 10000
    assert ("m4", "unattributed") not in r             # the measurement took the whole bucket
    no_negative(out)
    assert out["totals"]["wh"] == pytest.approx(1000.0) and out["totals"]["power_micro"] == 100000


def test_a_request_in_a_minute_without_a_good_reading_is_not_charged():
    db = make()
    minute(db, T0, wh=100.0)                            # idle, metered
    minute(db, T0 + 60, wh=500.0, ok=0)                 # a gap
    request(db, "gap", T0 + 62, 3600.0 * 30)            # 30 Wh started in the gap
    out = run(db)
    assert ("m4", "alpha") not in by(out)
    assert by(out)["m4", "idle"]["wh"] == pytest.approx(100.0)
    no_negative(out)
    request(db, "nopower", T0 + 5, 3600.0 * 5, machine="m5")   # a Mac with no power data at all
    out = run(db)
    assert not [r for r in out["rows"] if r["machine_id"] == "m5"]
    no_negative(out)


def test_requests_outside_metered_minutes_leave_the_row_estimated_or_mixed():
    db = make()
    minute(db, T0, wh=1000.0, tok=4)
    earn(db, T0 + 1, 1000, "alpha", 4)
    request(db, "gap", T0 + 600, 3600.0 * 5)            # no reading in that minute
    out = run(db)
    assert by(out)["m4", "alpha"]["basis"] == "estimated" and by(out)["m4", "alpha"]["power_micro"] == 100000
    minute(db, T0 + 86400, wh=1000.0, tok=4)
    earn(db, T0 + 86400 + 1, 1000, "alpha", 4, job="J2")
    request(db, "ok", T0 + 86400 + 2, 3600.0, job="J2")  # day two measured, day one stays an estimate
    assert by(MD.model_net(db, DAY, "2026-10-16", settings=S))["m4", "alpha"]["basis"] == "mixed"


def test_a_payment_in_an_own_work_minute_is_a_job_earning_and_the_minute_is_charged_to_it():
    db = make()
    minute(db, T0, wh=100.0, tok=4, other=1)
    earn(db, T0 + 3, 800, "alpha", 4)
    out = run(db)
    r = by(out)
    assert r["m4", "alpha"]["earned_micro"] == 800 and r["m4", "alpha"]["wh"] == 100.0 and r["m4", "alpha"]["power_micro"] == 10000
    assert ("m4", "other") not in r and ("m4", "idle") not in r


def test_idle_is_unpriced_on_a_measured_day_when_a_replaced_minute_was_unpriced():
    sched = [{"months": [10], "periods": [{"start": "00:00", "end": "12:00", "rate": "0.10"}]}]
    db = make()
    t13 = utc(2026, 10, 15, 13, 0)
    minute(db, t13, wh=1000.0, tok=4)                   # outside the schedule
    earn(db, t13 + 1, 1000, "alpha", 4, job="J1")
    request(db, "r1", t13 + 2, 3600.0, job="J1")
    out = run(db, settings=dict(S, rate_schedule=sched))
    r = by(out)
    assert r["m4", "idle"]["power_micro"] is None and r["m4", "idle"]["net_micro"] is None
    assert r["m4", "alpha"]["power_micro"] is None and out["power_known"] is False


def kinds_db(kind):
    """One 100 Wh minute of the given kind with a 85 Wh request starting in it, and a quiet idle minute after it."""
    db = make()
    minute(db, T0, wh=100.0, tok=4 if kind in ("plain", "sbx") else 0, other=int(kind in ("own", "ownpay")), sbx=int(kind == "sbx"),
           ok=int(kind != "gap"))
    minute(db, T0 + 60, wh=10.0)
    if kind in ("plain", "ownpay"):
        earn(db, T0 + 5, 700, "alpha", 4, job="J1")
    request(db, "r1", T0 + 2, 3600.0 * 85, job="J1")
    return db


@pytest.mark.parametrize("kind,charged", [("plain", 85.0), ("ownpay", 85.0), ("own", 0.0), ("sbx", 0.0), ("gap", 0.0)])
def test_a_request_is_charged_only_from_a_minute_whose_energy_is_a_models_to_give(kind, charged):
    db = kinds_db(kind)
    out = run(db)
    r = by(out)
    no_negative(out)
    got = r["m4", "alpha"]["wh"] if ("m4", "alpha") in r else 0.0
    assert got == pytest.approx(charged)
    assert got <= 100.0 + 1e-9
    assert out["totals"]["wh"] == pytest.approx(10.0 if kind == "gap" else 110.0)
    if charged == 0.0 and kind != "gap":     # the minute's energy stays where it was booked, once
        assert r["m4", {"own": "other", "sbx": "sandbox"}[kind]]["wh"] == pytest.approx(100.0)


def test_a_request_never_takes_more_than_its_minute_metered():
    db = make()
    minute(db, T0, wh=100.0, tok=4)
    earn(db, T0 + 5, 700, "alpha", 4, job="J1")
    request(db, "r1", T0 + 2, 3600.0 * 300, job="J1")
    request(db, "r2", T0 + 3, 3600.0 * 100, model="beta")
    out = run(db)
    r = by(out)
    no_negative(out)
    assert r["m4", "alpha"]["wh"] + r["m4", "beta"]["wh"] == pytest.approx(100.0)
    assert r["m4", "alpha"]["power_micro"] + r["m4", "beta"]["power_micro"] == 10000
    assert ("m4", "idle") not in r                       # nothing is left, so no empty idle row
    assert r["m4", "alpha"]["wh"] == pytest.approx(75.0)


def test_a_model_whose_requests_were_left_out_keeps_its_estimate_on_a_measured_day():
    db = make()
    minute(db, T0, wh=100.0, tok=4)                       # alpha is measured here
    minute(db, T0 + 120, wh=60.0, tok=4)                  # beta only has a contended request
    minute(db, T0 + 180, wh=40.0, tok=4)                  # beta's payment with no request row at all
    earn(db, T0 + 5, 700, "alpha", 4, job="J1")
    earn(db, T0 + 125, 500, "beta", 4)
    earn(db, T0 + 185, 400, "beta", 4)
    request(db, "a", T0 + 2, 3600.0 * 30, job="J1")
    request(db, "b", T0 + 122, 3600.0 * 9, model="beta", flags="contended")
    out = run(db)
    r = by(out)
    no_negative(out)
    assert r["m4", "beta"]["wh"] == pytest.approx(100.0) and r["m4", "beta"]["power_micro"] == 10000
    assert r["m4", "beta"]["basis"] == "estimated" and r["m4", "beta"]["net_micro"] == 900 - 10000
    assert r["m4", "alpha"]["wh"] == pytest.approx(30.0) and r["m4", "alpha"]["basis"] == "measured"
    assert r["m4", "idle"]["wh"] == pytest.approx(70.0)
    assert out["totals"]["wh"] == pytest.approx(200.0)
    # a model that is measured on one day and only estimated on another is mixed
    minute(db, T0 + 86400, wh=50.0, tok=4)
    earn(db, T0 + 86400 + 5, 100, "beta", 4, job="J2")
    m = by(MD.model_net(db, DAY, "2026-10-16", settings=S))
    assert m["m4", "beta"]["basis"] == "estimated"
    request(db, "b2", T0 + 86400 + 2, 3600.0 * 5, model="beta", job="J2")
    m = by(MD.model_net(db, DAY, "2026-10-16", settings=S))
    assert m["m4", "beta"]["basis"] == "mixed" and m["m4", "beta"]["wh"] == pytest.approx(105.0)


def test_an_estimate_comes_before_a_measured_request_in_its_minute():
    db = make()
    minute(db, T0, wh=100.0, tok=4)                       # alpha's request runs here, beta's payment (no request rows) lands here
    minute(db, T0 + 60, wh=100.0, tok=4)                  # half beta's payment, half alpha's (measured, so free)
    earn(db, T0 + 5, 700, "beta", 4)
    earn(db, T0 + 65, 700, "beta", 4)
    earn(db, T0 + 66, 700, "alpha", 4, job="J1")
    request(db, "a", T0 + 2, 3600.0 * 80, model="alpha")
    request(db, "a2", T0 + 62, 3600.0 * 80, model="alpha", job="J1")
    out = run(db)
    r = by(out)
    no_negative(out)
    assert r["m4", "beta"]["wh"] == pytest.approx(150.0) and r["m4", "beta"]["basis"] == "estimated"
    assert r["m4", "alpha"]["wh"] == pytest.approx(50.0) and r["m4", "alpha"]["basis"] == "measured"   # capped at what is left
    assert ("m4", "idle") not in r and out["totals"]["wh"] == pytest.approx(200.0)


def test_a_request_that_runs_into_a_minute_without_a_reading_is_left_out_whole():
    db = make()
    minute(db, T0, wh=100.0, tok=4)
    minute(db, T0 + 60, wh=50.0, ok=0)
    earn(db, T0 + 5, 700, "alpha", 4)
    request(db, "long", T0 + 40, 3600.0 * 80, dur=50.0)   # ends in the gap minute
    out = run(db)
    r = by(out)
    no_negative(out)
    assert r["m4", "alpha"]["basis"] == "estimated" and r["m4", "alpha"]["wh"] == pytest.approx(100.0)
    assert ("m4", "idle") not in r or r["m4", "idle"]["wh"] == pytest.approx(0.0)
    minute(db, T0 + 120, wh=100.0, tok=4)                 # a request over two good minutes is measured
    minute(db, T0 + 180, wh=20.0)
    request(db, "ok", T0 + 130, 3600.0 * 30, model="beta", dur=70.0)
    out = run(db)
    no_negative(out)
    assert by(out)["m4", "beta"]["wh"] == pytest.approx(30.0)


def test_minute_share_stays_within_one_when_requests_overlap():
    db = make()
    minute(db, T0, wh=100.0, tok=4)
    earn(db, T0 + 5, 700, "alpha", 4, job="J1")
    for k in range(5):
        request(db, "r%d" % k, T0 + 2 + k, 3600.0 * 1, dur=50.0, job="J1" if k == 0 else None)    # five requests of 50 s inside one 60 s minute
    out = run(db)
    r = by(out)
    assert r["m4", "alpha"]["minutes"] == pytest.approx(0.05) and r["m4", "idle"]["minutes"] == pytest.approx(0.95)
    assert sum(x["minutes"] for x in out["rows"]) == pytest.approx(1.0)
    assert all(0 <= x["minute_share"] <= 1 for x in out["rows"])


def test_a_payment_after_midnight_for_a_measured_request_is_not_charged_again():
    db = make()
    t = utc(2026, 10, 15, 23, 59)
    minute(db, t, wh=100.0, tok=4)
    minute(db, t + 60, wh=100.0, tok=4)                    # 00:00 on the 16th
    earn(db, t + 61, 900, "alpha", 4)
    db.execute("UPDATE earnings SET job_id = 'J1'")
    request(db, "r1", t + 2, 3600.0 * 95)
    db.execute("UPDATE request_energy SET job_id = 'J1'")
    out = MD.model_net(db, DAY, "2026-10-16", settings=S)
    r = by(out)
    no_negative(out)
    assert r["m4", "alpha"]["wh"] == pytest.approx(95.0) and r["m4", "alpha"]["earned_micro"] == 900
    assert out["totals"]["wh"] == pytest.approx(200.0) and out["totals"]["power_micro"] == 20000
    # the second day alone: the payment's minute is not the model's, the request was charged on the first day
    out2 = MD.model_net(db, "2026-10-16", "2026-10-16", settings=S)
    r2 = by(out2)
    assert r2["m4", "alpha"]["wh"] == pytest.approx(0.0) and r2["m4", "alpha"]["earned_micro"] == 900
    assert out2["totals"]["wh"] == pytest.approx(100.0)
    assert r2["m4", "unattributed"]["wh"] == pytest.approx(100.0)


def test_a_payment_in_the_next_month_for_a_measured_request_is_not_charged_again():
    db = make()
    t = utc(2026, 10, 31, 23, 59)
    minute(db, t, wh=100.0, tok=4)
    minute(db, t + 60, wh=100.0, tok=4)                    # 00:00 on 1 November
    earn(db, t + 61, 900, "alpha", 4)
    db.execute("UPDATE earnings SET job_id = 'J1'")
    request(db, "r1", t + 2, 3600.0 * 95)
    db.execute("UPDATE request_energy SET job_id = 'J1'")
    oct_ = MD.model_net(db, "2026-10-01", "2026-10-31", settings=S)
    nov = MD.model_net(db, "2026-11-01", "2026-11-30", settings=S)
    assert by(oct_)["m4", "alpha"]["wh"] == pytest.approx(95.0)
    assert by(nov)["m4", "alpha"]["wh"] == pytest.approx(0.0) and by(nov)["m4", "alpha"]["earned_micro"] == 900
    assert oct_["totals"]["wh"] + nov["totals"]["wh"] == pytest.approx(200.0)
    assert oct_["totals"]["power_micro"] + nov["totals"]["power_micro"] == 20000
    # a request that was not measured (a gap in its minute) is still estimated against its payment
    db.execute("UPDATE power_minutes SET power_ok = 0 WHERE ts = ?", (t,))
    nov = MD.model_net(db, "2026-11-01", "2026-11-30", settings=S)
    assert by(nov)["m4", "alpha"]["wh"] == pytest.approx(100.0)


# The minute ledger. The first tests are the re-check's probes (the 280 Wh request, and findings 2-4), then the cases its
# mutants showed untested, then a property test over random fleets around a month end.

def test_a_request_longer_than_a_minute_is_charged_in_full_over_the_minutes_it_ran():
    db = make()
    for k in range(3):
        minute(db, T0 + 60 * k, wh=100.0, tok=4)
    earn(db, T0 + 125, 700, "alpha", 4, job="J1")
    request(db, "r1", T0 + 1, 3600.0 * 280, dur=170.0, job="J1")     # 280 Wh over 59, 60 and 51 s of three 100 Wh minutes
    out = run(db)
    r = by(out)
    no_negative(out)
    assert r["m4", "alpha"]["wh"] == pytest.approx(280.0) and r["m4", "alpha"]["basis"] == "measured"
    assert r["m4", "idle"]["wh"] == pytest.approx(20.0) and out["totals"]["power_micro"] == 30000


def test_a_long_request_is_split_by_seconds_of_overlap_and_each_minute_is_capped():
    db = make()
    minute(db, T0, wh=100.0, tok=4)
    minute(db, T0 + 60, wh=30.0, tok=4)
    minute(db, T0 + 120, wh=100.0, tok=4)
    request(db, "r1", T0 + 30, 3600.0 * 120, dur=120.0)    # 30, 60 and 30 s: wants 30, 60 and 30 Wh
    out = run(db)
    r = by(out)
    no_negative(out)
    assert r["m4", "alpha"]["wh"] == pytest.approx(90.0)  # the middle minute only had 30
    assert r["m4", "alpha"]["power_micro"] == 9000 and r["m4", "alpha"]["minutes"] == pytest.approx(1.6)
    assert r["m4", "idle"]["wh"] == pytest.approx(140.0)


def test_a_model_with_a_contended_request_keeps_its_estimate_for_the_whole_day():
    db = make()
    minute(db, T0, wh=100.0, tok=4)
    minute(db, T0 + 120, wh=100.0, tok=4)
    earn(db, T0 + 5, 700, "alpha", 4)
    earn(db, T0 + 125, 700, "alpha", 4)
    request(db, "a1", T0 + 2, 3600.0 * 50)
    request(db, "a2", T0 + 122, 3600.0 * 50, flags="contended")
    out = run(db)
    r = by(out)
    assert r["m4", "alpha"]["wh"] == pytest.approx(200.0) and r["m4", "alpha"]["basis"] == "estimated"
    assert ("m4", "idle") not in r
    request(db, "a3", T0 + 86400 + 2, 3600.0 * 50)       # a measured next day does not change this one
    assert by(MD.model_net(db, DAY, "2026-10-16", settings=S))["m4", "alpha"]["wh"] == pytest.approx(200.0)


def test_a_late_payment_in_an_own_work_minute_with_another_measured_request_leaves_no_negative():
    db = make()
    t = utc(2026, 10, 15, 23, 59)
    minute(db, t, wh=100.0, tok=4)
    minute(db, t + 60, wh=100.0, other=1)                 # 00:00 on the 16th, own work
    earn(db, t + 65, 900, "alpha", 4, job="J1")
    request(db, "r1", t + 2, 3600.0 * 50, job="J1")
    request(db, "r2", t + 70, 3600.0 * 90, model="beta")
    day2 = MD.model_net(db, "2026-10-16", "2026-10-16", settings=S)
    both = MD.model_net(db, DAY, "2026-10-16", settings=S)
    no_negative(day2)
    no_negative(both)
    r = by(day2)
    assert r["m4", "alpha"]["wh"] == 0.0 and r["m4", "alpha"]["earned_micro"] == 900 and r["m4", "beta"]["wh"] == pytest.approx(90.0)
    assert r["m4", "idle"]["wh"] == pytest.approx(10.0) and ("m4", "other") not in r
    r = by(both)
    assert (r["m4", "alpha"]["wh"], r["m4", "beta"]["wh"], r["m4", "idle"]["wh"]) == pytest.approx((50.0, 90.0, 60.0))


def test_a_request_across_midnight_is_never_measured_and_the_days_add_up():
    db = make()
    t = utc(2026, 10, 15, 23, 59)
    minute(db, t, wh=100.0, tok=4)
    minute(db, t + 60, wh=100.0, tok=4)
    earn(db, t + 100, 900, "alpha", 4, job="J1")
    request(db, "r1", t + 30, 3600.0 * 60, dur=50.0, job="J1")
    d1 = by(MD.model_net(db, DAY, DAY, settings=S))
    d2 = by(MD.model_net(db, "2026-10-16", "2026-10-16", settings=S))
    both = by(MD.model_net(db, DAY, "2026-10-16", settings=S))
    assert ("m4", "alpha") not in d1 and d1["m4", "unattributed"]["wh"] == pytest.approx(100.0)
    assert d2["m4", "alpha"]["wh"] == pytest.approx(100.0) and d2["m4", "alpha"]["basis"] == "estimated"
    assert both["m4", "alpha"]["wh"] == pytest.approx(100.0)


def test_a_long_request_that_starts_in_a_minute_without_a_reading_is_left_out():
    db = make()
    minute(db, T0, wh=100.0, ok=0)
    minute(db, T0 + 60, wh=100.0, tok=4)
    minute(db, T0 + 120, wh=100.0, tok=4)
    earn(db, T0 + 65, 700, "alpha", 4)
    request(db, "r1", T0 + 30, 3600.0 * 90, dur=100.0)
    r = by(run(db))
    assert r["m4", "alpha"]["wh"] == pytest.approx(100.0) and r["m4", "alpha"]["basis"] == "estimated"
    assert r["m4", "unattributed"]["wh"] == pytest.approx(100.0)


def test_a_request_measured_in_an_own_work_minute_before_the_period_is_not_estimated_again():
    db = make()
    t = utc(2026, 10, 14, 20, 0)
    minute(db, t, wh=100.0, other=1)                      # own work and no payment: the whole minute stays "other"
    request(db, "r1", t + 2, 3600.0 * 40, job="J1")
    minute(db, T0, wh=100.0, tok=4)
    earn(db, T0 + 5, 900, "alpha", 4, job="J1")
    r = by(run(db))
    assert r["m4", "alpha"]["wh"] == 0.0 and r["m4", "alpha"]["earned_micro"] == 900 and r["m4", "alpha"]["basis"] == "measured"
    assert r["m4", "unattributed"]["wh"] == pytest.approx(100.0)
    before = by(MD.model_net(db, "2026-10-14", "2026-10-14", settings=S))
    assert before["m4", "other"]["wh"] == pytest.approx(100.0) and ("m4", "alpha") not in before


def test_a_request_ending_exactly_on_a_minute_boundary_does_not_touch_the_next_minute():
    db = make()
    minute(db, T0, wh=100.0, tok=4)
    minute(db, T0 + 60, wh=100.0, ok=0)                   # a gap right after the end
    earn(db, T0 + 5, 700, "alpha", 4, job="J1")
    request(db, "r1", T0 + 30, 3600.0 * 20, dur=30.0, job="J1")     # ends at T0 + 60
    minute(db, T0 + 120, wh=100.0, tok=4)
    minute(db, T0 + 180, wh=100.0, tok=4)
    minute(db, T0 + 240, wh=100.0, ok=0)
    request(db, "r2", T0 + 150, 3600.0 * 60, dur=90.0)    # 30 s and 60 s, ends at T0 + 240
    out = run(db)
    r = by(out)
    no_negative(out)
    assert r["m4", "alpha"]["basis"] == "measured" and r["m4", "alpha"]["wh"] == pytest.approx(20.0 + 20.0 + 40.0)


def test_a_request_over_a_priced_and_an_unpriced_minute_makes_only_its_rows_unknown():
    sched = [{"months": [10], "periods": [{"start": "00:00", "end": "12:00", "rate": "0.10"}]}]
    db = make()
    t = utc(2026, 10, 15, 11, 59)
    minute(db, t - 60, wh=100.0, tok=4)
    earn(db, t - 55, 700, "beta", 4)                      # beta only in a priced minute
    minute(db, t, wh=100.0, tok=4)                        # priced
    minute(db, t + 60, wh=100.0, tok=4)                   # 12:00, outside the schedule
    request(db, "r1", t + 30, 3600.0 * 60, dur=60.0)      # 30 Wh from each
    out = run(db, settings=dict(S, rate_schedule=sched))
    r = by(out)
    assert r["m4", "alpha"]["wh"] == pytest.approx(60.0) and r["m4", "alpha"]["power_micro"] is None
    assert r["m4", "beta"]["power_micro"] == 10000 and r["m4", "idle"]["power_micro"] is None
    assert out["power_known"] is False and out["totals"]["power_micro"] is None


def test_a_payment_long_after_its_measured_request_is_never_estimated():
    db = make()
    t = utc(2026, 10, 15, 18, 0)                          # six hours before midnight
    minute(db, t, wh=100.0, tok=4)
    request(db, "r1", t + 2, 3600.0 * 40, job="J1")
    request(db, "r2", t + 20, 3600.0 * 10, job="J2")
    for ts, job in ((utc(2026, 10, 16, 0, 30), "J1"), (utc(2026, 10, 18, 9, 0), "J2")):   # the next day, three days later
        minute(db, ts, wh=100.0, tok=4)
        earn(db, ts + 5, 900, "alpha", 4, job=job)
    for day in ("2026-10-16", "2026-10-18"):
        r = by(MD.model_net(db, day, day, settings=S))
        assert r["m4", "alpha"]["wh"] == 0.0 and r["m4", "alpha"]["earned_micro"] == 900, day
        assert r["m4", "unattributed"]["wh"] == pytest.approx(100.0)
    r = by(MD.model_net(db, DAY, "2026-10-18", settings=S))
    assert r["m4", "alpha"]["wh"] == pytest.approx(50.0) and r["m4", "alpha"]["basis"] == "measured"


def test_a_contended_request_paid_the_next_day_leaves_the_payment_estimated():
    db = make()
    t = utc(2026, 10, 15, 22, 0)
    minute(db, t, wh=100.0, tok=4)
    request(db, "r1", t + 2, 3600.0 * 40, job="J1", flags="short,contended")
    ts = utc(2026, 10, 16, 1, 0)
    minute(db, ts, wh=100.0, tok=4)
    earn(db, ts + 5, 900, "alpha", 4, job="J1")
    r = by(MD.model_net(db, "2026-10-16", "2026-10-16", settings=S))
    assert r["m4", "alpha"]["wh"] == pytest.approx(100.0) and r["m4", "alpha"]["basis"] == "estimated"


def test_a_measured_request_on_another_mac_frees_no_payment():
    db = make()
    minute(db, T0, wh=100.0, machine="m5")
    request(db, "r1", T0 + 2, 3600.0 * 40, machine="m5", job="J1")   # measured on m5
    ts = utc(2026, 10, 16, 1, 0)
    for m in ("m4", "m5"):
        minute(db, ts, wh=100.0, tok=4, machine=m)
    earn(db, ts + 5, 900, "alpha", 4, machine="m4", job="J1")        # the job id came back on m4
    earn(db, ts + 7, 900, "alpha", 4, machine="m5")                  # m5's own payment, not linked
    r = by(MD.model_net(db, "2026-10-16", "2026-10-16", settings=S))
    assert r["m4", "alpha"]["wh"] == pytest.approx(100.0) and r["m5", "alpha"]["wh"] == pytest.approx(100.0)


def test_a_payment_with_no_model_for_a_measured_request_with_no_model_is_not_estimated_again():
    db = make()
    minute(db, T0, wh=100.0, tok=4)
    request(db, "r1", T0 + 2, 3600.0 * 40, model=None, job="J1")
    ts = utc(2026, 10, 16, 1, 0)
    minute(db, ts, wh=100.0, tok=4)
    earn(db, ts + 5, 900, None, 4, job="J1")
    r = by(run(db))
    assert r["m4", "unknown"]["wh"] == pytest.approx(40.0) and r["m4", "unknown"]["basis"] == "measured"
    r = by(MD.model_net(db, "2026-10-16", "2026-10-16", settings=S))
    assert r["m4", "unknown"]["wh"] == 0.0 and r["m4", "unknown"]["earned_micro"] == 900
    assert r["m4", "unattributed"]["wh"] == pytest.approx(100.0)


def test_a_request_with_negative_energy_is_left_out_and_the_model_keeps_its_estimate():
    db = make()
    minute(db, T0, wh=100.0, tok=4)
    earn(db, T0 + 5, 900, "alpha", 4)
    request(db, "r1", T0 + 2, -3600.0 * 40)
    out = run(db)
    no_negative(out)
    r = by(out)
    assert r["m4", "alpha"]["wh"] == pytest.approx(100.0) and r["m4", "alpha"]["basis"] == "estimated"


def test_a_payment_tied_to_two_measured_requests_is_freed_once():
    db = make()
    minute(db, T0, wh=100.0, tok=4)
    request(db, "r1", T0 + 2, 3600.0 * 20, job="J1")
    request(db, "r2", T0 + 20, 3600.0 * 20, job="J1")   # the same job id twice, a retry
    ts = utc(2026, 10, 16, 1, 0)
    minute(db, ts, wh=100.0, tok=8)
    earn(db, ts + 5, 900, "alpha", 4, job="J1")          # paid the next day: its requests took its energy
    earn(db, ts + 7, 900, "alpha", 4)                    # not linked: estimated
    r = by(MD.model_net(db, "2026-10-16", "2026-10-16", settings=S))
    assert r["m4", "alpha"]["wh"] == pytest.approx(50.0) and r["m4", "idle"]["wh"] == pytest.approx(50.0)


def test_payments_with_no_model_and_named_unknown_share_one_freed_weight():
    db = make()
    minute(db, T0, wh=100.0, tok=4)
    request(db, "r1", T0 + 2, 3600.0 * 40, model=None, job="J1")
    ts = utc(2026, 10, 16, 1, 0)
    minute(db, ts, wh=100.0, tok=8)
    earn(db, ts + 5, 900, None, 4)                       # no model, not linked: estimated
    earn(db, ts + 7, 900, "unknown", 4, job="J1")        # the measured request's payment, named "unknown"
    r = by(MD.model_net(db, "2026-10-16", "2026-10-16", settings=S))
    assert r["m4", "unknown"]["wh"] == pytest.approx(50.0) and r["m4", "idle"]["wh"] == pytest.approx(50.0)


def test_a_local_day_takes_its_measured_status_from_the_whole_utc_days_it_overlaps():
    db = make()
    request(db, "c", utc(2026, 10, 15, 3, 0), 3600.0 * 5, flags="contended")   # 14 October in Los Angeles, 15th in UTC
    minute(db, T0, wh=100.0, tok=4)
    earn(db, T0 + 5, 700, "alpha", 4, job="J1")
    request(db, "a", T0 + 2, 3600.0 * 40, job="J1")
    r = by(MD.model_net(db, DAY, DAY, settings=S, tz="America/Los_Angeles"))
    assert r["m4", "alpha"]["wh"] == pytest.approx(100.0) and r["m4", "alpha"]["basis"] == "estimated"


def test_both_plans_of_the_payment_match_return_the_same_rows():
    db = make()
    for k in range(6):
        request(db, "r%d" % k, T0 + 60 * k, 3600.0, model=("a", "b", None)[k % 3], machine=("m4", "m5")[k % 2], job="J%d" % k)
        earn(db, T0 + 86400 + 60 * k, 900, ("a", "b", "")[k % 3], 4, machine=("m4", "m5")[k % 3 % 2], job="J%d" % k)
    for mac in ("m4", "m5"):
        args = (mac, T0, T0 + 3 * 86400, mac)
        one = sorted(db.execute(MD._PAID_BY_REQUEST_SQL, args), key=repr)
        assert one and one == sorted(db.execute(MD._PAID_BY_PAYMENT_SQL, args), key=repr)


def test_a_payment_with_no_request_row_keeps_its_whole_model_day_estimated():
    db = make()
    for k in range(10):                                   # the morning: the sampler was not running yet, 10 paid minutes
        t = utc(2026, 10, 15, 2, 0) + 60 * k
        minute(db, t, wh=100.0, tok=4)
        earn(db, t + 5, 900, "alpha", 4)
    minute(db, T0, wh=100.0, tok=4)                       # the afternoon: one measured request, 10 Wh
    earn(db, T0 + 15, 900, "alpha", 4, job="J1")
    request(db, "r1", T0 + 2, 3600.0 * 10, job="J1")
    out = run(db)
    r = by(out)
    no_negative(out)
    assert r["m4", "alpha"]["wh"] == pytest.approx(1100.0) and r["m4", "alpha"]["basis"] == "estimated"
    assert ("m4", "unattributed") not in r and ("m4", "idle") not in r and r["m4", "alpha"]["earned_micro"] == 9900


def test_a_model_day_is_measured_only_when_every_payment_has_a_measured_request():
    def fleet(linked):
        db = make()
        for k in range(3):
            minute(db, T0 + 120 * k, wh=100.0, tok=4)
            earn(db, T0 + 120 * k + 5, 900, "alpha", 4, job="J%d" % k)
            if k < linked:
                request(db, "r%d" % k, T0 + 120 * k + 2, 3600.0 * 10, job="J%d" % k)
        request(db, "r9", T0 + 1000, 3600.0 * 10, job="J9")        # a request that no payment belongs to: still alpha's
        minute(db, T0 + 960, wh=100.0, tok=4)
        return by(run(db))
    two = fleet(2)                                        # the third payment has no row: the day stays estimated
    assert two["m4", "alpha"]["wh"] == pytest.approx(300.0) and two["m4", "alpha"]["basis"] == "estimated"
    three = fleet(3)                                      # every payment has one: measured, 10 Wh each from its 4 requests
    assert three["m4", "alpha"]["wh"] == pytest.approx(40.0) and three["m4", "alpha"]["basis"] == "measured"
    assert three["m4", "alpha"]["earned_micro"] == 2700


def test_one_payment_tied_to_two_requests_covers_only_itself():
    db = make()
    for k in range(2):
        minute(db, T0 + 120 * k, wh=100.0, tok=4)
    earn(db, T0 + 5, 900, "alpha", 4, job="J1")
    earn(db, T0 + 125, 900, "alpha", 4, job="J2")                       # J2 has no request row
    request(db, "r1", T0 + 2, 3600.0 * 10, job="J1")
    request(db, "r2", T0 + 20, 3600.0 * 10, job="J1")                   # the same job id twice, a retry
    r = by(run(db))
    assert r["m4", "alpha"]["wh"] == pytest.approx(200.0) and r["m4", "alpha"]["basis"] == "estimated"


def test_a_sandbox_payment_on_the_edge_of_a_utc_day_does_not_unmeasure_the_day():
    db = make()
    minute(db, T0, wh=100.0, tok=4)
    earn(db, T0 + 5, 700, "alpha", 4, job="J1")
    request(db, "a", T0 + 2, 3600.0 * 40, job="J1")
    earn(db, utc(2026, 10, 15, 3, 0), 50, "alpha", 4, kind="sandbox")   # before the period (a local day), same UTC day
    r = by(MD.model_net(db, DAY, DAY, settings=S, tz="America/Los_Angeles"))
    assert r["m4", "alpha"]["basis"] == "measured" and r["m4", "alpha"]["wh"] == pytest.approx(40.0)


def test_a_payment_whose_request_is_not_measured_is_estimated_not_lost():
    db = make()
    t = utc(2026, 10, 15, 22, 0)
    minute(db, t, wh=100.0, tok=4)
    request(db, "r1", t + 2, 3600.0 * 40, job="J1")                    # fine by itself
    request(db, "r2", t + 20, 3600.0 * 40, flags="contended")         # but its model's day is estimated
    ts = utc(2026, 10, 16, 1, 0)
    minute(db, ts, wh=100.0, tok=4)
    earn(db, ts + 5, 900, "alpha", 4, job="J1")
    out = MD.model_net(db, DAY, "2026-10-16", settings=S)
    r = by(out)
    assert r["m4", "alpha"]["wh"] == pytest.approx(100.0) and r["m4", "alpha"]["earned_micro"] == 900
    assert r["m4", "unattributed"]["wh"] == pytest.approx(100.0) and out["totals"]["wh"] == pytest.approx(200.0)


def test_a_partial_request_is_left_out_like_a_contended_one():
    db = make()
    minute(db, T0, wh=100.0, tok=4)
    minute(db, T0 + 60, wh=100.0, tok=4)
    earn(db, T0 + 65, 900, "alpha", 4, job="J1")
    request(db, "r1", T0 + 2, 3600.0 * 5, dur=90.0, flags="partial", job="J1")
    r = by(run(db))
    assert r["m4", "alpha"]["basis"] == "estimated" and r["m4", "alpha"]["wh"] == pytest.approx(100.0)
    db.execute("UPDATE request_energy SET flags = 'estimated,short'")      # these flags do not leave it out
    assert by(run(db))["m4", "alpha"]["basis"] == "measured"
    db.execute("UPDATE request_energy SET flags = 'estimated,partial,short'")
    assert by(run(db))["m4", "alpha"]["basis"] == "estimated"


def test_a_request_counts_for_a_payment_only_when_their_models_are_the_same():
    db = make()
    minute(db, T0, wh=100.0, tok=4)
    minute(db, T0 + 60, wh=100.0, tok=4)
    request(db, "r1", T0 + 2, 3600.0 * 30, model=None, job="J1")      # the request row has no model
    earn(db, T0 + 65, 900, "alpha", 4, job="J1")                      # the payment is alpha's: not tied, the request is left out
    out = run(db)
    no_negative(out)
    r = by(out)
    assert r["m4", "alpha"]["basis"] == "estimated" and r["m4", "alpha"]["wh"] == pytest.approx(100.0)
    assert ("m4", "unknown") not in r and r["m4", "unattributed"]["wh"] == pytest.approx(100.0)   # left out, not measured
    assert out["totals"]["wh"] == pytest.approx(200.0)
    db.execute("UPDATE request_energy SET model = 'alpha'")           # the same model: tied, so measured
    r = by(run(db))
    assert r["m4", "alpha"]["basis"] == "measured" and r["m4", "alpha"]["wh"] == pytest.approx(30.0)


def test_a_request_tied_only_to_another_models_payment_is_left_out_and_the_day_is_estimated():
    db = make()
    for d in (15, 16):
        t = utc(2026, 10, d, 12, 0)
        minute(db, t, wh=100.0, tok=4)
        minute(db, t + 60, wh=100.0, tok=4)
        earn(db, t + 65, 900, "alpha", 4, job="J%d" % d)                  # alpha's payment, a minute later ...
        request(db, "r%d" % d, t + 2, 3600.0 * 50, model="beta", job="J%d" % d)   # ... for a request logged under beta
    whole = MD.model_net(db, "2026-10-15", "2026-10-16", settings=S)
    r = by(whole)
    no_negative(whole)
    assert r["m4", "alpha"]["wh"] == pytest.approx(200.0) and r["m4", "alpha"]["basis"] == "estimated"
    assert r["m4", "alpha"]["earned_micro"] == 1800 and r["m4", "unattributed"]["wh"] == pytest.approx(200.0)
    assert ("m4", "beta") not in r or (r["m4", "beta"]["wh"] == 0 and r["m4", "beta"]["earned_micro"] == 0)
    assert whole["totals"]["wh"] == pytest.approx(400.0)
    check_sum([MD.model_net(db, "2026-10-%d" % d, "2026-10-%d" % d, settings=S) for d in (15, 16)], whole, "mismatch")
    db.execute("UPDATE request_energy SET model = 'alpha'")               # the same model: tied, so measured
    assert by(run(db))["m4", "alpha"]["basis"] == "measured"


def test_a_request_with_a_payment_of_its_own_model_is_kept_whatever_else_the_job_paid():
    db = make()
    minute(db, T0, wh=100.0, tok=4)
    earn(db, T0 + 5, 900, "alpha", 4, job="J1")
    earn(db, T0 + 6, 100, "beta", 4, job="J1")                            # a second payment of the job, another model
    request(db, "r1", T0 + 2, 3600.0 * 30, model="alpha", job="J1")
    r = by(MD.model_net(db, DAY, DAY, settings=S))
    assert r["m4", "alpha"]["wh"] == pytest.approx(30.0) and r["m4", "alpha"]["basis"] == "measured"


def test_the_two_tie_plans_never_tie_a_request_to_a_payment_of_another_model():
    db = make()
    request(db, "r1", T0, 1.0, model="beta", job="J1")
    request(db, "r2", T0 + 60, 1.0, model="alpha", job="J2")
    earn(db, T0 + 5, 900, "alpha", 4, job="J1")
    earn(db, T0 + 65, 900, "alpha", 4, job="J2")
    for sql in (MD._PAID_BY_REQUEST_SQL, MD._PAID_BY_PAYMENT_SQL):
        rows = db.execute(sql, ("m4", T0 - 100, T0 + 1000, "m4")).fetchall()
        assert [(r[0], r[4]) for r in rows] == [("alpha", "alpha")]


def test_the_tie_follows_the_owner_not_the_uploader_in_every_query():
    db = make()
    request(db, "r1", T0, 1.0, model="alpha", machine="m5", job="J1")
    earn(db, T0 + 5, 900, "alpha", 4, machine="m4", owner="m5", job="J1")       # uploaded by m4, earned by m5
    for sql in (MD._PAID_BY_REQUEST_SQL, MD._PAID_BY_PAYMENT_SQL):
        assert len(db.execute(sql, ("m5", T0 - 100, T0 + 1000, "m5")).fetchall()) == 1
        assert db.execute(sql, ("m4", T0 - 100, T0 + 1000, "m4")).fetchall() == []
    assert MD._pay_counts(db, None, T0 - 100, T0 + 1000, {}) == {("m5", "alpha", T0 // 86400): 1}
    assert MD._pay_counts(db, "m5", T0 - 100, T0 + 1000, {}) == {("m5", "alpha", T0 // 86400): 1}
    assert MD._pay_counts(db, "m4", T0 - 100, T0 + 1000, {}) == {}
    minute(db, T0, wh=100.0, tok=4, machine="m5")
    for kw in ({}, {"machine": "m5"}):
        r = by(run(db, **kw))
        assert r["m5", "alpha"]["basis"] == "measured" and r["m5", "alpha"]["wh"] == pytest.approx(0.0, abs=1e-3)


def test_the_model_mismatch_follows_the_owner_not_the_uploader():
    db = make()
    minute(db, T0, wh=100.0, tok=4, machine="m5")
    minute(db, T0 + 60, wh=100.0, tok=4, machine="m5")
    earn(db, T0 + 65, 900, "alpha", 4, machine="m4", owner="m5", job="J1")      # uploaded by m4, earned by m5, paid a minute later
    request(db, "r1", T0 + 2, 3600.0 * 50, model="beta", machine="m5", job="J1")
    r = by(run(db))
    assert r["m5", "alpha"]["wh"] == pytest.approx(100.0) and r["m5", "alpha"]["basis"] == "estimated"
    assert ("m5", "beta") not in r
    db.execute("DELETE FROM request_energy")                                      # the job's own-model request, with a stray beta payment
    request(db, "r2", T0 + 62, 3600.0 * 30, model="alpha", machine="m5", job="J1")
    earn(db, T0 + 66, 100, "beta", 4, machine="m5", job="J1")
    r = by(run(db))
    assert r["m5", "alpha"]["wh"] == pytest.approx(30.0) and r["m5", "alpha"]["basis"] == "measured"


def test_a_mac_with_payments_and_no_requests_does_not_stop_the_ties_of_the_next_mac():
    db = make()
    for m in ("m1", "m4"):                                                # m1 sorts first and has no request at all
        minute(db, T0, wh=100.0, tok=4, machine=m)
        earn(db, T0 + 5, 900, "alpha", 4, machine=m, job="J" + m)
    request(db, "r1", T0 + 2, 3600.0 * 30, job="Jm4")
    r = by(run(db))
    assert r["m1", "alpha"]["basis"] == "estimated" and r["m1", "alpha"]["wh"] == pytest.approx(100.0)
    assert r["m4", "alpha"]["basis"] == "measured" and r["m4", "alpha"]["wh"] == pytest.approx(30.0)


def test_a_sandbox_flagged_request_is_left_out_so_it_cannot_crowd_out_a_clean_one():
    db = make()
    minute(db, T0, wh=100.0, tok=4)                                   # a plain minute
    minute(db, T0 + 60, wh=300.0, tok=4, sbx=1)                       # the Sandbox VM ran here
    minute(db, T0 + 120, wh=10.0, tok=4)
    earn(db, T0 + 125, 900, "alpha", 4, job="J1")
    earn(db, T0 + 126, 900, "beta", 4, job="J2")
    request(db, "r1", T0, 3600.0 * 300, dur=120.0, flags="sandbox", job="J1")   # the VM's load is in its 300 Wh
    request(db, "r2", T0 + 10, 3600.0 * 50, model="beta", job="J2")             # clean: 50 Wh, all in the plain minute
    out = run(db)
    no_negative(out)
    r = by(out)
    assert r["m4", "beta"]["wh"] == pytest.approx(50.0) and r["m4", "beta"]["basis"] == "measured"
    assert r["m4", "alpha"]["basis"] == "estimated"


def test_estimated_models_get_their_own_cost_and_the_free_part_gets_the_rest():
    db = make()
    minute(db, T0, wh=100.0, tok=4)
    minute(db, T0 + 60, wh=100.0, tok=4)
    request(db, "a", T0 + 2, 3600.0 * 5, model="alpha", job="J1")      # alpha is measured that day
    earn(db, T0 + 65, 900, "alpha", 4, job="J1")                       # freed, weight 4
    earn(db, T0 + 66, 900, "beta", 40)                                 # beta is estimated, weight 40
    r = by(run(db))
    assert r["m4", "beta"]["wh"] == pytest.approx(100.0 * 40 / 44)
    assert r["m4", "beta"]["power_micro"] == round(10000 * 40 / 44)


def test_two_payments_of_no_model_and_unknown_cannot_claim_the_same_freed_weight_twice():
    def case():
        db = make()
        minute(db, utc(2026, 10, 15, 12, 0), wh=100.0, tok=4)
        request(db, "r1", T0 + 2, 3600.0 * 20, model=None, job="J1")
        request(db, "r2", T0 + 20, 3600.0 * 20, model=None, job="J2")
        ts = utc(2026, 10, 16, 1, 0)
        minute(db, ts, wh=100.0, tok=8)
        earn(db, ts + 5, 900, None, 4, job="J1")
        earn(db, ts + 7, 900, "unknown", 4, job="J2")
        return by(MD.model_net(db, "2026-10-16", "2026-10-16", settings=S))
    r = case()
    assert r["m4", "unknown"]["wh"] == 0.0 and r["m4", "unknown"]["basis"] == "measured"
    assert r["m4", "unattributed"]["wh"] == pytest.approx(100.0)


def test_an_unrequested_payment_in_the_utc_day_before_the_local_day_keeps_the_day_estimated():
    """A Los Angeles day starts in the middle of a UTC day: the payment with no request row, in the early hours of that UTC
    day, is outside the report's period but inside the UTC day, so the model's day is estimated whichever way it is cut."""
    for model in ("alpha", ""):                           # "" is a payment and a request with no model
        db = make()
        early = utc(2026, 10, 15, 2, 0)                   # 19:00 the day before in Los Angeles, the same UTC day
        minute(db, early, wh=100.0, tok=4)
        earn(db, early + 5, 500, model, 4, job="X1")      # no request row
        t = utc(2026, 10, 15, 10, 0)
        minute(db, t, wh=100.0, tok=4)
        request(db, "r1", t + 2, 3600.0 * 10, model=model, job="J1")
        earn(db, t + 30, 900, model or None, 4, job="J1")
        label = model or "unknown"
        day = by(MD.model_net(db, DAY, DAY, settings=S, tz="America/Los_Angeles"))
        assert day["m4", label]["basis"] == "estimated" and day["m4", label]["wh"] == pytest.approx(100.0)
        parts = [MD.model_net(db, d, d, settings=S, tz="America/Los_Angeles") for d in ("2026-10-14", DAY)]
        check_sum(parts, MD.model_net(db, "2026-10-14", DAY, settings=S, tz="America/Los_Angeles"), model)


def test_a_day_outside_the_period_is_settled_through_a_tie_to_a_third_day():
    db = make()
    for d, job in ((14, "JA"), (15, "JB")):
        t = utc(2026, 10, d, 23, 59)
        minute(db, t, wh=100.0, tok=4)
        minute(db, t + 60, wh=100.0, tok=4)
        request(db, "r" + job, t + 2, 3600.0 * 10, job=job)
        earn(db, t + 90, 900, "alpha", 4, job=job)         # paid just after UTC midnight, on the next day
    parts = [MD.model_net(db, d, d, settings=S) for d in ("2026-10-15", "2026-10-16")]
    check_sum(parts, MD.model_net(db, "2026-10-15", "2026-10-16", settings=S), "third day")


def check_sum(parts, whole, ctx):
    """The reports of the parts add up, row by row, to the report of the whole."""
    acc = {}
    for out in parts:
        for k, r in by(out).items():
            for f in ("wh", "power_micro", "earned_micro", "jobs"):
                acc[(k, f)] = acc.get((k, f), 0) + r[f]
    w = by(whole)
    for lab in {k for k, _f in acc} | set(w):
        for f in ("wh", "power_micro", "earned_micro", "jobs"):
            assert acc.get((lab, f), 0) == pytest.approx(w[lab][f] if lab in w else 0, abs=1e-4), (ctx, lab, f)


def _other_model_tie(pay, req_machine="m4"):
    """Mac m4, two good minutes; alpha's request of 50 Wh (job J1) and one payment of beta's on J1 described by `pay` (kwargs
    of earn). Returns the report rows by (Mac, label)."""
    db = make()
    for mac in ("m4", "m5"):
        minute(db, T0, wh=100.0, tok=0, machine=mac)
        minute(db, T0 + 60, wh=100.0, tok=0, machine=mac)
    request(db, "r1", T0 + 2, 3600.0 * 50, model="alpha", machine=req_machine, job="J1")
    earn(db, T0 + 65, 900, "beta", 0, job="J1", **pay)
    return by(run(db))


@pytest.mark.parametrize("kind", ["sandbox", "base"])
def test_a_sandbox_or_base_payment_of_another_model_does_not_leave_the_request_out(kind):
    r = _other_model_tie({"kind": kind})
    assert r["m4", "alpha"]["basis"] == "measured" and r["m4", "alpha"]["wh"] == pytest.approx(50.0)


@pytest.mark.parametrize("kind", ["job", None])
def test_a_job_payment_of_another_model_on_the_same_mac_leaves_the_request_out(kind):
    r = _other_model_tie({"kind": kind})
    assert ("m4", "alpha") not in r and r["m4", "beta"]["basis"] == "estimated"
    assert sum(v["wh"] for k, v in r.items() if k[0] == "m4") == pytest.approx(200.0)      # nothing measured, all estimated


def test_a_payment_of_another_model_on_another_mac_does_not_leave_the_request_out():
    for pay in ({"machine": "m5"}, {"machine": "m5", "owner": "m5"}):
        r = _other_model_tie(pay)
        assert r["m4", "alpha"]["basis"] == "measured" and r["m4", "alpha"]["wh"] == pytest.approx(50.0), pay


def test_the_other_model_rule_reads_the_owner_before_the_uploader():
    r = _other_model_tie({"machine": "m5", "owner": "m4"})        # uploaded by m5, owned by m4: this Mac's payment
    assert ("m4", "alpha") not in r
    r = _other_model_tie({"machine": "m4", "owner": "m5"})        # uploaded by m4, owned by m5: the other Mac's payment
    assert r["m4", "alpha"]["basis"] == "measured" and r["m4", "alpha"]["wh"] == pytest.approx(50.0)


def fleet(rnd):
    """Two Macs over 30 hours from 20:00 on 30 October: gaps, Sandbox minutes, requests of 3 s to 5 min (with another
    model or none, flagged, with a duplicate row for the job or on the other Mac) tied to payments that land from a second to
    eight hours later, some paid on the other Mac or under another model, and payments with no request."""
    db = make()
    n = 0
    base = utc(2026, 10, 30, 20, 0)
    for mac, other in (("m4", "m5"), ("m5", "m4")):
        for k in range(0, 60 * 30, 7):
            ts = base + 60 * k
            kind = rnd.choice(("gpu", "gpu", "gpu", "idle", "other", "sbx", "gap"))
            minute(db, ts, wh=rnd.choice((0.0, 10.0, 100.0)), tok=4 if kind in ("gpu", "sbx") else 0, other=int(kind == "other"),
                   sbx=int(kind == "sbx"), ok=int(kind != "gap"), machine=mac)
            for j in range(1, 7):                          # neighbours, so a long request can be clean
                minute(db, ts + 60 * j, wh=rnd.choice((5.0, 50.0)), tok=rnd.choice((0, 4)), machine=mac)
            if rnd.random() < 0.6:
                n += 1
                st = ts + rnd.randint(0, 50)
                dur = rnd.choice((3.0, 30.0, 100.0, 330.0))
                model = rnd.choice(("a", "a", "b", None))
                request(db, "r%d" % n, st, rnd.choice((0.0, 3600.0 * 5, 3600.0 * 80)), model=model, dur=dur,
                        flags=rnd.choice((None, None, None, None, "partial", "contended", "short", "estimated", "sandbox")),
                        machine=mac, job="J%d" % n)
                if rnd.random() < 0.15:
                    request(db, "d%d" % n, st + 1, 3600.0 * 3, model=model, dur=10.0, machine=rnd.choice((mac, other)), job="J%d" % n)
                if rnd.random() < 0.85:
                    late = rnd.choice((1, 20, 90, 4000, 30000))
                    earn(db, int(st + dur + late), 1000, model if rnd.random() < 0.9 else rnd.choice(("a", "b", "", None)),
                         rnd.choice((0, 4, 40)), machine=mac if rnd.random() < 0.85 else other,
                         owner=rnd.choice((None, None, mac, other)), job="J%d" % n)
            if rnd.random() < 0.12:
                earn(db, ts + rnd.randint(0, 59), 500, rnd.choice(("a", "b", None, "unknown")), 4, machine=mac)
            if rnd.random() < 0.04:
                earn(db, ts + 3, 70, None, 0, kind=rnd.choice(("sandbox", "base")), machine=mac)
    return db


@pytest.mark.parametrize("seed", range(30))
def test_local_days_and_months_add_up_to_their_range_and_a_mac_filter_agrees_on_random_fleets(seed):
    db = fleet(random.Random(1000 + seed))
    days = ["2026-10-30", "2026-10-31", "2026-11-01", "2026-11-02"]
    for tz in ("UTC", "America/Los_Angeles", "Asia/Kolkata"):
        parts = [MD.model_net(db, d, d, settings=S, tz=tz) for d in days]
        whole = MD.model_net(db, days[0], days[-1], settings=S, tz=tz)
        for o in parts + [whole]:
            no_negative(o)
        check_sum(parts, whole, (seed, tz))
        check_sum([MD.model_net(db, days[0], days[1], settings=S, tz=tz), MD.model_net(db, days[2], days[3], settings=S, tz=tz)],
                  whole, (seed, tz, "months"))
        for mac in ("m4", "m5"):
            one = by(MD.model_net(db, days[0], days[-1], machine=mac, settings=S, tz=tz))
            mine = {k: r for k, r in by(whole).items() if k[0] == mac}
            assert {k: (round(r["wh"], 5), r["power_micro"], r["earned_micro"], r["jobs"], r["basis"]) for k, r in one.items()} == \
                {k: (round(r["wh"], 5), r["power_micro"], r["earned_micro"], r["jobs"], r["basis"]) for k, r in mine.items()}, (seed, tz, mac)


@pytest.mark.parametrize("seed", range(10))
def test_both_plans_give_the_same_report_on_random_fleets(seed, monkeypatch):
    db = fleet(random.Random(1000 + seed))
    ref = MD.model_net(db, "2026-10-30", "2026-11-02", settings=S)
    monkeypatch.setattr(MD, "_PAID_BY_REQUEST_SQL", MD._PAID_BY_PAYMENT_SQL)
    assert MD.model_net(db, "2026-10-30", "2026-11-02", settings=S) == ref
    monkeypatch.undo()
    monkeypatch.setattr(MD, "_PAID_BY_PAYMENT_SQL", MD._PAID_BY_REQUEST_SQL)
    assert MD.model_net(db, "2026-10-30", "2026-11-02", settings=S) == ref


PROP_EARLY = utc(2026, 10, 30, 18, 0)
PROP_T = utc(2026, 10, 31, 23, 50)                        # ten minutes before a month end
PROP_DAYS = ("2026-10-30", "2026-10-31", "2026-11-01")
PROP_SPANS = (("2026-10-30", "2026-11-01"), ("2026-10-01", "2026-10-31"), ("2026-11-01", "2026-11-30"))


def prop_db(rnd, template):
    """Two Macs: four minutes on 30 October, then 23:50 on the 31st to 00:12 on 1 November, with every kind of minute;
    requests of 4 s to 5 min (over gaps and midnight, contended, without energy or model, wanting more than a minute has)
    tied by job id to payments that land up to a day and a half later, now and then on the other Mac or under another
    model; and (in about half the fleets) payments of no request, Sandbox runs and base rewards."""
    db = sqlite3.connect(":memory:")
    template.backup(db)
    n = 0
    tidy = rnd.random() < 0.5          # a tidy fleet pays only for requests, so whole days can be measured
    for mac, other in (("m4", "m5"), ("m5", "m4")):
        for ts in [PROP_EARLY + 60 * k for k in range(4)] + [PROP_T + 60 * k for k in range(22)]:
            kind = rnd.choice(("idle", "gpu", "gpu", "gpu", "other", "sbx", "gap"))
            minute(db, ts, wh=rnd.choice((0.0, 40.0, 100.0, 200.0)), tok=4 if kind in ("gpu", "sbx") else 0,
                   other=int(kind == "other"), sbx=int(kind == "sbx"), ok=int(kind != "gap"), machine=mac)
            if kind == "sbx" and rnd.random() < 0.5:
                earn(db, ts + 3, 300, "img", 0, kind="sandbox", machine=mac)
            if rnd.random() < 0.6:
                n += 1
                st = ts + rnd.randint(0, 59) + rnd.choice((0.0, 0.5))
                dur = rnd.choice((4.0, 30.0, 61.0, 150.0, 300.0))
                model = rnd.choice(("a", "a", "b", "c", None))
                request(db, "r%d" % n, st, rnd.choice((None, 0.0, 3600.0 * 10, 3600.0 * 60, 3600.0 * 400)), model=model, dur=dur,
                        flags=rnd.choice((None, None, None, None, None, "contended", "short,contended", "partial", "estimated,partial", "sandbox")),
                        machine=mac, job="J%d" % n)
                if rnd.random() < 0.8:
                    late = rnd.choice((1, 30, 200, 700)) if ts >= PROP_T else 30 * 3600 + rnd.randint(0, 600)
                    earn(db, int(st + dur + late), 1000, model if rnd.random() < 0.9 else "b", rnd.choice((0, 4, 40)),
                         machine=mac if rnd.random() < 0.85 else other, job="J%d" % n)
            if not tidy and rnd.random() < 0.35:
                earn(db, ts + rnd.randint(0, 59), 500, rnd.choice(("a", "b", None)), rnd.choice((0, 4, 40)), machine=mac)
            if rnd.random() < 0.05:
                earn(db, ts + 1, 50, None, 0, kind="base", machine=mac)
    db.commit()                                           # a copy waits on an open transaction
    return db


def got(rows, key, k):
    return rows[key][k] if key in rows else 0


def prop_oracle(db):
    """Worked out from the rules, apart from the module: the measured (Mac, model, UTC day) keys, the Wh their requests
    measured, and the payment keys (Mac, model, day) with a payment whose own request was measured (so never estimated)."""
    good = set(db.execute("SELECT machine_id, ts / 60 FROM power_minutes WHERE power_ok"))
    status, req_wh, tied = {}, {}, {}
    job_models = {}                                    # (Mac, job id) -> the models of its job payments on that Mac
    for m, model, job in db.execute("SELECT COALESCE(owner_machine, source_machine), COALESCE(NULLIF(model, ''), 'unknown'), job_id"
                                    " FROM earnings WHERE COALESCE(kind, 'job') NOT IN ('sandbox', 'base') AND job_id IS NOT NULL"):
        job_models.setdefault((m, job), set()).add(model)
    for m, model, st, en, joules, flags, job in db.execute(
            "SELECT machine_id, COALESCE(NULLIF(model, ''), 'unknown'), start_ts, end_ts, energy_j, flags, job_id FROM request_energy"):
        first = int(st // 60)
        last = max(first, math.ceil(en / 60) - 1)
        # tied by job id only to job payments of this Mac that are all of other models
        theirs = job_models.get((m, job), set()) if job is not None else set()
        left_out = (bool({"contended", "partial", "sandbox"} & set((flags or "").split(","))) or joules is None or joules < 0
                    or (bool(theirs) and model not in theirs)
                    or first // 1440 != last // 1440 or any((m, k) not in good for k in range(first, last + 1)))
        for d in range(first // 1440, last // 1440 + 1):
            status[(m, model, d)] = not left_out and status.get((m, model, d), True)
        if not left_out:
            req_wh[(m, model, first // 1440)] = req_wh.get((m, model, first // 1440), 0.0) + joules / 3600.0
        tied.setdefault((m, job), []).append((m, model, first // 1440))
    clean = {k for k, v in status.items() if v and k in req_wh}
    total, covered = {}, {}
    pays = db.execute("SELECT COALESCE(owner_machine, source_machine), COALESCE(NULLIF(model, ''), 'unknown'), ts, job_id FROM earnings"
                      " WHERE COALESCE(kind, 'job') NOT IN ('sandbox', 'base')").fetchall()
    for m, model, ts, job in pays:
        k = (m, model, ts // 86400)
        total[k] = total.get(k, 0) + 1
        covered[k] = covered.get(k, 0) + any(r in clean and r[1] == model for r in tied.get((m, job), ()))
    measured = {k for k in clean if covered.get(k, 0) == total.get(k, 0)}
    freed = {(m, model, ts // 86400) for m, model, ts, job in pays if any(r in measured and r[1] == model for r in tied.get((m, job), ()))}
    return measured, req_wh, freed


def test_the_minute_ledger_holds_on_random_fleets_around_a_month_end():
    template = make()
    keys = ("wh", "power_micro", "earned_micro", "jobs")   # (rows round Wh to 1e-6, so sums agree to 1e-5)
    n_measured = n_freed = 0
    for seed in range(300):
        db = prop_db(random.Random(seed), template)
        plain = sqlite3.connect(":memory:")
        db.backup(plain)
        plain.execute("DELETE FROM request_energy")        # the estimate alone
        measured, req_wh, freed = prop_oracle(db)
        n_measured, n_freed = n_measured + len(measured), n_freed + len(freed)
        metered = {}
        for m, ts, wh in db.execute("SELECT machine_id, ts, wh FROM power_minutes WHERE power_ok"):
            metered[(m, ts // 86400)] = metered.get((m, ts // 86400), 0.0) + wh
        summed = {}
        for day in PROP_DAYS:
            d = utc(*map(int, day.split("-"))) // 86400
            out = MD.model_net(db, day, day, settings=S)
            est = by(MD.model_net(plain, day, day, settings=S))
            rows = by(out)
            for (m, label), r in rows.items():
                for k in keys:
                    summed[(m, label, k)] = summed.get((m, label, k), 0) + r[k]
                # nothing negative, nothing over the minute
                assert r["wh"] >= -1e-9 and r["power_micro"] >= 0 and r["minutes"] >= -1e-9, (seed, day, m, label)
                assert r["minute_share"] is None or 0 <= r["minute_share"] <= 1, (seed, day, m, label)
                if r["bucket"] is not None:
                    continue
                if (m, label, d) in measured:                 # a measured model takes at most what its requests measured
                    assert r["wh"] <= req_wh.get((m, label, d), 0.0) + 1e-5, (seed, day, m, label)
                elif (m, label, d) not in freed:              # an unmeasured one keeps exactly its estimate
                    assert r["wh"] == pytest.approx(got(est, (m, label), "wh"), abs=1e-5), (seed, day, m, label)
            for m in ("m4", "m5"):
                mine = [r for (mm, _l), r in rows.items() if mm == m]
                # each minute's Wh is shared out exactly once, and priced once
                assert sum(r["wh"] for r in mine) == pytest.approx(metered.get((m, d), 0.0), abs=1e-5), (seed, day, m)
                assert sum(r["power_micro"] for r in mine) == round(metered.get((m, d), 0.0) * 100), (seed, day, m)
                for b in ("sandbox", "other"):                # the fixed buckets are what the estimate alone gives them
                    assert got(rows, (m, b), "wh") == pytest.approx(got(est, (m, b), "wh"), abs=1e-5), (seed, day, m, b)
        # the days add up to their range, and the months to the same, row by row
        spans = [by(MD.model_net(db, a, b, settings=S)) for a, b in PROP_SPANS]
        for k in keys:
            labels = {(m, label) for m, label, kk in summed if kk == k} | set(spans[0]) | set(spans[1]) | set(spans[2])
            for m, label in labels:
                day_sum = summed.get((m, label, k), 0)
                whole = got(spans[0], (m, label), k)
                months = got(spans[1], (m, label), k) + got(spans[2], (m, label), k)
                assert day_sum == pytest.approx(whole, abs=1e-5) and months == pytest.approx(whole, abs=1e-5), (seed, m, label, k)
    assert n_measured > 150 and n_freed > 150      # the generator really makes measured days and freed payments
