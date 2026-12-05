"""Earnings minus electricity per model: split of each minute by tokens, buckets, reconciliation with the summary. Fake data."""
import datetime as dt
import json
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


def earn(db, ts, micro, model="alpha", tokens=100, kind="job", machine="m4", owner=None):
    n = db.execute("SELECT COUNT(*) FROM earnings").fetchone()[0]
    db.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, model, job_id, completion_tokens, source_machine, owner_machine)"
               " VALUES (?,?,?,?,?,?,?,?,?)", ("L%d" % n, ts, micro, kind, model, "j%d" % n, tokens, machine, owner))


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


REQUEST_ENERGY = ("CREATE TABLE request_energy (machine_id TEXT NOT NULL, ref TEXT NOT NULL, model TEXT, start_ts REAL NOT NULL,"
                  " end_ts REAL NOT NULL, output_tokens INTEGER, energy_j REAL, incr_j REAL, gpu_j REAL, samples INTEGER,"
                  " max_concurrency INTEGER, flags TEXT, job_id TEXT, PRIMARY KEY (machine_id, ref, start_ts))")


def request(db, ref, ts, joules, model="alpha", flags=None, machine="m4", dur=10.0):
    db.execute("INSERT INTO request_energy (machine_id, ref, model, start_ts, end_ts, output_tokens, energy_j, flags)"
               " VALUES (?,?,?,?,?,?,?,?)", (machine, ref, model, ts, ts + dur, 10, joules, flags))


def test_estimated_without_the_table_or_rows():
    db = make()
    minute(db, T0, wh=1000.0, tok=4)
    earn(db, T0 + 1, 1000, "alpha", 4)
    assert run(db)["basis"] == "estimated" and by(run(db))["m4", "alpha"]["basis"] == "estimated"
    db.execute(REQUEST_ENERGY)
    assert run(db)["basis"] == "estimated" and by(run(db))["m4", "alpha"]["power_micro"] == 100000


def test_measured_energy_replaces_the_split_and_the_rest_goes_to_idle():
    db = make()
    db.execute(REQUEST_ENERGY)
    minute(db, T0, wh=1000.0, tok=4)
    minute(db, T0 + 60, wh=500.0)
    earn(db, T0 + 1, 9000, "alpha", 4)
    request(db, "r1", T0 + 2, 1800.0)                      # 0.5 Wh
    request(db, "r2", T0 + 20, 1800.0)                     # 0.5 Wh
    request(db, "r3", T0 + 30, 99999.0, flags="partial,contended")   # contended: left out
    request(db, "r4", T0 + 40, 7200.0, model="beta", flags="short")  # 2 Wh, a model with no payment here
    out = run(db)
    r = by(out)
    assert out["basis"] == "measured" and r["m4", "alpha"]["basis"] == "measured"
    assert r["m4", "alpha"]["wh"] == pytest.approx(1.0) and r["m4", "alpha"]["power_micro"] == 100 and r["m4", "alpha"]["earned_micro"] == 9000
    assert r["m4", "beta"]["wh"] == pytest.approx(2.0) and r["m4", "beta"]["power_micro"] == 200 and r["m4", "beta"]["earned_micro"] == 0
    # nothing is lost: the unexplained remainder of the metered power sits in idle
    assert r["m4", "idle"]["power_micro"] == 150000 - 300
    assert out["totals"]["power_micro"] == 150000 and out["totals"]["wh"] == pytest.approx(1500.0)


def test_measured_is_per_mac_and_period_and_needs_rates():
    db = make()
    db.execute(REQUEST_ENERGY)
    for m in ("m4", "m5"):
        minute(db, T0, wh=1000.0, tok=4, machine=m)
        earn(db, T0 + 1, 1000, "alpha", 4, machine=m)
    request(db, "r1", T0 + 2, 3600.0, machine="m4")        # only m4 is measured
    request(db, "old", T0 - 86400 * 3, 3600.0, machine="m5")   # outside the period
    r = by(run(db))
    assert r["m4", "alpha"]["basis"] == "measured" and r["m5", "alpha"]["basis"] == "estimated"
    assert run(db)["basis"] == "mixed"
    assert by(run(db, settings=None))["m4", "alpha"]["power_micro"] is None


def test_the_literal_machine_expression_matches_the_index_constant():
    import inspect
    assert AX.EARN_MACHINE_SQL in inspect.getsource(MD)


def test_a_partly_measured_period_is_mixed_and_uses_each_days_own_source():
    db = make()
    db.execute(REQUEST_ENERGY)
    for d in (0, 1):                                      # two UTC days of the same period, the first one measured
        minute(db, T0 + 86400 * d, wh=1000.0, tok=4)
        earn(db, T0 + 86400 * d + 1, 5000, "alpha", 4)
    request(db, "r1", T0 + 2, 7200.0)                     # 2 Wh on day one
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
    db.execute(REQUEST_ENERGY)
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
    db.execute(REQUEST_ENERGY)
    minute(db, T0, wh=1000.0, tok=4)
    earn(db, T0 + 1, 1000, "alpha", 4)
    request(db, "r1", T0 + 2, 3600.0 * 10)   # 10 Wh at 12:00 -> 0.30/kWh -> 3000 micro
    assert by(MD.model_net(db, DAY, DAY, settings=dict(S, rate_schedule=sched)))["m4", "alpha"]["power_micro"] == 3000


def test_an_unpriced_measured_minute_makes_power_unknown():
    sched = [{"months": [10], "periods": [{"start": "00:00", "end": "24:00", "rate": "0.10"}]}]
    db = make()
    db.execute(REQUEST_ENERGY)
    minute(db, utc(2026, 10, 31, 12, 0), wh=1000.0, tok=4)
    minute(db, utc(2026, 11, 1, 1, 0), wh=1000.0, tok=4)
    request(db, "r1", utc(2026, 11, 1, 1, 0), 3600.0)
    assert MD.model_net(db, "2026-10-31", "2026-11-01", settings=dict(S, rate_schedule=sched))["power_known"] is False


def test_an_unpriced_estimated_minute_stays_unknown_when_a_measured_request_replaces_its_day():
    sched = [{"months": [10], "periods": [{"start": "00:00", "end": "12:00", "rate": "0.10"}]}]
    db = make()
    db.execute(REQUEST_ENERGY)
    minute(db, utc(2026, 10, 15, 13, 0), wh=1000.0, tok=4)          # 13:00 is outside the entered schedule
    earn(db, utc(2026, 10, 15, 13, 0) + 1, 1000, "alpha", 4)
    minute(db, utc(2026, 10, 15, 10, 0), wh=10.0, tok=4)
    request(db, "r1", utc(2026, 10, 15, 10, 0), 3600.0)             # priced
    out = run(db, settings=dict(S, rate_schedule=sched))
    assert by(out)["m4", "alpha"]["basis"] == "measured" and out["power_known"] is False and out["totals"]["power_micro"] is None


def no_negative(out):
    bad = [(r["machine_id"], r["model"], r["wh"], r["power_micro"]) for r in out["rows"]
           if r["wh"] < -1e-9 or (r["power_micro"] is not None and r["power_micro"] < 0)]
    assert not bad, bad


def test_a_measured_day_replaces_the_unattributed_bucket_and_idle_stays_non_negative():
    db = make()
    db.execute(REQUEST_ENERGY)
    minute(db, T0, wh=1000.0, tok=4)                    # served, but the payment landed a minute later
    minute(db, T0 + 60, wh=0.0)
    earn(db, T0 + 61, 5000, "alpha", 4)
    request(db, "r1", T0 + 2, 3600.0 * 900)             # 900 Wh measured in the first minute
    out = run(db)
    r = by(out)
    assert r["m4", "alpha"]["wh"] == pytest.approx(900.0) and r["m4", "alpha"]["basis"] == "measured"
    assert r["m4", "idle"]["wh"] == pytest.approx(100.0) and r["m4", "idle"]["power_micro"] == 10000
    assert ("m4", "unattributed") not in r             # the measurement took the whole bucket
    no_negative(out)
    assert out["totals"]["wh"] == pytest.approx(1000.0) and out["totals"]["power_micro"] == 100000


def test_a_request_in_a_minute_without_a_good_reading_is_not_charged():
    db = make()
    db.execute(REQUEST_ENERGY)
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
    db.execute(REQUEST_ENERGY)
    minute(db, T0, wh=1000.0, tok=4)
    earn(db, T0 + 1, 1000, "alpha", 4)
    request(db, "gap", T0 + 600, 3600.0 * 5)            # no reading in that minute
    out = run(db)
    assert by(out)["m4", "alpha"]["basis"] == "estimated" and by(out)["m4", "alpha"]["power_micro"] == 100000
    minute(db, T0 + 86400, wh=1000.0, tok=4)
    earn(db, T0 + 86400 + 1, 1000, "alpha", 4)
    request(db, "ok", T0 + 86400 + 2, 3600.0)           # day two measured, day one stays an estimate
    assert by(MD.model_net(db, DAY, "2026-10-16", settings=S))["m4", "alpha"]["basis"] == "mixed"


def build_random(rnd):
    db = make()
    db.execute(REQUEST_ENERGY)
    for d in range(3):
        base = T0 + 86400 * d
        for k in range(8):
            wh = rnd.choice([0.0, 50.0, 200.0])
            kind = rnd.choice(["idle", "gpu", "gpu", "other", "sbx", "gap"])
            minute(db, base + 60 * k, wh=wh, tok=4 if kind in ("gpu", "sbx") else 0, other=int(kind == "other"),
                   sbx=int(kind == "sbx"), ok=int(kind != "gap"))
            if rnd.random() < 0.5:
                earn(db, base + 60 * k + rnd.choice([1, 61]), 1000, rnd.choice(["a", "b"]), 4)
            if rnd.random() < 0.5 and d != 1:      # day two stays an estimate
                request(db, "r%d_%d" % (d, k), base + 60 * k + 2, 3600.0 * rnd.choice([0.0, 20.0, 40.0, 500.0]),
                        model=rnd.choice(["a", "b", "c"]), dur=rnd.choice([10.0, 10.0, 100.0, 200.0]),
                        flags=rnd.choice([None, None, "contended"]))
    return db


def test_no_row_goes_negative_across_estimated_measured_and_mixed_days():
    import random
    seeds = 300
    for seed in range(seeds):
        db = build_random(random.Random(seed))
        out = MD.model_net(db, DAY, "2026-10-17", settings=S)
        no_negative(out)
        assert all(r["minute_share"] is None or 0 <= r["minute_share"] <= 1 for r in out["rows"]), seed
        assert out["totals"]["wh"] == pytest.approx(sum(r[0] or 0 for r in db.execute("SELECT wh FROM power_minutes WHERE power_ok"))), seed
        assert out["totals"]["power_micro"] == pytest.approx(round(out["totals"]["wh"] * 100)), seed
        # a model with no request row that day, none of whose payment minutes has a request start in it, keeps its estimate
        for d in range(3):
            day = "2026-10-%d" % (15 + d)
            lo = utc(2026, 10, 15 + d, 0, 0)
            reqs = db.execute("SELECT model, CAST(start_ts AS INTEGER) / 60 FROM request_energy WHERE start_ts >= ? AND start_ts < ?",
                              (lo, lo + 86400)).fetchall()
            starts = {mn for _m, mn in reqs}
            with_req = {m for m, _mn in reqs}
            measured_day = MD.model_net(db, day, day, settings=S)
            plain = build_random(random.Random(seed))
            plain.execute("DELETE FROM request_energy")
            estimate = by(MD.model_net(plain, day, day, settings=S))
            for model in ("a", "b"):
                pays = {ts // 60 for (ts,) in db.execute("SELECT ts FROM earnings WHERE model = ? AND ts >= ? AND ts < ?", (model, lo, lo + 86400))}
                if model in with_req or pays & starts or ("m4", model) not in estimate:
                    continue
                assert by(measured_day)["m4", model]["wh"] == pytest.approx(estimate["m4", model]["wh"]), (seed, day, model)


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
    db.execute(REQUEST_ENERGY)
    t13 = utc(2026, 10, 15, 13, 0)
    minute(db, t13, wh=1000.0, tok=4)                   # outside the schedule
    earn(db, t13 + 1, 1000, "alpha", 4)
    request(db, "r1", t13 + 2, 3600.0)
    out = run(db, settings=dict(S, rate_schedule=sched))
    r = by(out)
    assert r["m4", "idle"]["power_micro"] is None and r["m4", "idle"]["net_micro"] is None
    assert r["m4", "alpha"]["power_micro"] is None and out["power_known"] is False


def kinds_db(kind):
    """One 100 Wh minute of the given kind with a 85 Wh request starting in it, and a quiet idle minute after it."""
    db = make()
    db.execute(REQUEST_ENERGY)
    minute(db, T0, wh=100.0, tok=4 if kind in ("plain", "sbx") else 0, other=int(kind in ("own", "ownpay")), sbx=int(kind == "sbx"),
           ok=int(kind != "gap"))
    minute(db, T0 + 60, wh=10.0)
    if kind in ("plain", "ownpay"):
        earn(db, T0 + 5, 700, "alpha", 4)
    request(db, "r1", T0 + 2, 3600.0 * 85)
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
    db.execute(REQUEST_ENERGY)
    minute(db, T0, wh=100.0, tok=4)
    earn(db, T0 + 5, 700, "alpha", 4)
    request(db, "r1", T0 + 2, 3600.0 * 300)
    request(db, "r2", T0 + 3, 3600.0 * 100, model="beta")
    out = run(db)
    r = by(out)
    no_negative(out)
    assert r["m4", "alpha"]["wh"] + r["m4", "beta"]["wh"] == pytest.approx(100.0)
    assert r["m4", "alpha"]["power_micro"] + r["m4", "beta"]["power_micro"] == 10000
    assert r["m4", "idle"]["wh"] == pytest.approx(0.0)
    assert r["m4", "alpha"]["wh"] == pytest.approx(75.0)


def test_a_model_whose_requests_were_left_out_keeps_its_estimate_on_a_measured_day():
    db = make()
    db.execute(REQUEST_ENERGY)
    minute(db, T0, wh=100.0, tok=4)                       # alpha is measured here
    minute(db, T0 + 120, wh=60.0, tok=4)                  # beta only has a contended request
    minute(db, T0 + 180, wh=40.0, tok=4)                  # beta's payment with no request row at all
    earn(db, T0 + 5, 700, "alpha", 4)
    earn(db, T0 + 125, 500, "beta", 4)
    earn(db, T0 + 185, 400, "beta", 4)
    request(db, "a", T0 + 2, 3600.0 * 30)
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
    earn(db, T0 + 86400 + 5, 100, "beta", 4)
    m = by(MD.model_net(db, DAY, "2026-10-16", settings=S))
    assert m["m4", "beta"]["basis"] == "estimated"
    request(db, "b2", T0 + 86400 + 2, 3600.0 * 5, model="beta")
    m = by(MD.model_net(db, DAY, "2026-10-16", settings=S))
    assert m["m4", "beta"]["basis"] == "mixed" and m["m4", "beta"]["wh"] == pytest.approx(105.0)


def test_a_model_left_out_loses_only_the_minutes_the_measurement_took():
    db = make()
    db.execute(REQUEST_ENERGY)
    minute(db, T0, wh=100.0, tok=4)                       # alpha's request starts here, beta's payment lands here too
    earn(db, T0 + 5, 700, "beta", 4)
    request(db, "a", T0 + 2, 3600.0 * 80, model="alpha")
    out = run(db)
    r = by(out)
    no_negative(out)
    assert r["m4", "alpha"]["wh"] == pytest.approx(80.0) and r["m4", "beta"]["wh"] == pytest.approx(0.0)
    assert r["m4", "idle"]["wh"] == pytest.approx(20.0)


def test_a_request_that_runs_into_a_minute_without_a_reading_is_left_out_whole():
    db = make()
    db.execute(REQUEST_ENERGY)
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
    db.execute(REQUEST_ENERGY)
    minute(db, T0, wh=100.0, tok=4)
    earn(db, T0 + 5, 700, "alpha", 4)
    for k in range(5):
        request(db, "r%d" % k, T0 + 2 + k, 3600.0 * 1, dur=55.0)    # five requests of 55 s inside one 60 s minute
    out = run(db)
    r = by(out)["m4", "alpha"]
    assert 0 <= r["minute_share"] <= 1 and r["minutes"] > 1


def test_a_payment_after_midnight_for_a_measured_request_is_not_charged_again():
    db = make()
    db.execute(REQUEST_ENERGY)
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
    db.execute(REQUEST_ENERGY)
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
