"""Digest lines per model: requests, energy while running requests, earnings as a multiple of power. Fake data."""
import datetime as dt
from zoneinfo import ZoneInfo

import bloom_accounting_index as A
import bloom_accounting_models as MD
import bloom_digest as DG
import bloom_ingest as I
import bloom_machine_profiles as MPR
from test_accounting_models import REQUEST_ENERGY, SCHED

TZ = "America/Los_Angeles"
DAY = "2026-11-29"
NOW = 1796000000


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
            db.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, model, completion_tokens, source_machine) VALUES (?,?,?,?,?,?,?)",
                       ("e%d" % i, t0 + 60 * i + 1, micro, "job", name, 10, "m1"))
            i += 1
    for k in range(60):
        db.execute("INSERT INTO power_minutes (machine_id, ts, wh, interval_s, power_ok, dbk_state, other_work, tokens_delta,"
                   " sandbox_jobs) VALUES ('m1',?,?,60,1,'idle',0,0,0)", (t0 + 3600 * 5 + 60 * k, 3.0))
    if measured:
        db.execute(REQUEST_ENERGY)
    if rates:
        for k, v in (("rate_schedule", SCHED), ("rate_adder_usd_per_kwh", "0"), ("universal_charge_usd_per_kwh", "0"), ("county_fee_pct", "0")):
            import bloom_accounting_config as C
            C.set_setting(db, k, v, "2026-01-01", NOW)
    MPR.upsert_profile(db, "m1", {"display_name": "Alpha"}, NOW)
    db.commit()
    return db


def model_part(db):
    body, needs = DG.lines(DG.figures(db, TZ, DAY))
    return [ln for ln in body if "its power" in ln or ln.startswith("Check") or ln.startswith("+")], body


def test_a_line_per_model_with_ratio_energy_and_requests(tmp_path):
    # big: 20 requests, 20 Wh each at $0.10/kWh = 0.002 each -> 2000 micro power, earns 70000 each -> 35x
    db = ledger(tmp_path, {"big": (20, 70000, 20.0), "small": (10, 3000, 20.0)})
    part, body = model_part(db)
    assert part[0] == "Alpha, big: 20 requests, 0.4 kWh running requests, earns 35x its power (estimated)"
    assert part[1] == "Alpha, small: 10 requests, 0.2 kWh running requests, earns 1.5x its power (estimated)"
    assert part[2] == "Check: small on Alpha earns under 2x its power (1.5x)"
    assert all(not DG.PRIVATE_RE.search(ln) for ln in body)


def test_a_model_not_covering_its_power_is_flagged_and_idle_is_left_out(tmp_path):
    db = ledger(tmp_path, {"loser": (10, 500, 20.0)})
    part, body = model_part(db)
    assert part == ["Alpha, loser: 10 requests, 0.2 kWh running requests, earns 0.2x its power (estimated)",
                    "Check: loser on Alpha does not cover its power (0.2x)"]
    assert not any("idle" in ln.lower() and "its power" in ln for ln in body)   # the 60 idle minutes are in no model's energy
    assert all(not DG.PRIVATE_RE.search(ln) for ln in body)


def test_largest_earners_first_capped_with_a_more_line(tmp_path):
    db = ledger(tmp_path, {"m%d" % k: (1, 100000 + k * 1000, 10.0) for k in range(11)})
    part, body = model_part(db)
    names = [ln.split(",")[1].split(":")[0].strip() for ln in part[:8]]
    assert names == ["m%d" % k for k in range(10, 2, -1)] and part[8] == "+3 more models" and len(part) == 9
    assert all(not DG.PRIVATE_RE.search(ln) and len(ln) <= DG.MAX_LINE for ln in body)


def test_no_model_lines_while_the_rate_is_not_set(tmp_path):
    db = ledger(tmp_path, {"big": (5, 70000, 20.0)}, rates=False)
    assert model_part(db)[0] == []


def test_measured_basis_shows_and_uses_the_measured_energy(tmp_path):
    db = ledger(tmp_path, {"big": (20, 70000, 20.0)}, measured=True)
    t0 = midnight(DAY)
    for k in range(20):   # 2 Wh each, measured, instead of the 20 Wh the minutes drew
        db.execute("INSERT INTO request_energy (machine_id, ref, model, start_ts, end_ts, energy_j) VALUES ('m1',?,?,?,?,?)",
                   ("r%d" % k, "big", t0 + 60 * k + 5, t0 + 60 * k + 15, 7200.0))
    db.commit()
    part, body = model_part(db)
    assert part == ["Alpha, big: 20 requests, 40 Wh running requests, earns 350x its power (measured)"]
    assert all(not DG.PRIVATE_RE.search(ln) for ln in body)


def test_ratio_and_energy_text_never_trip_the_receiver_rule():
    for r in (0.0, 0.04, 0.95, 1.99, 2.0, 9.99, 10.0, 123456.0, 1e7):
        assert not DG.PRIVATE_RE.search("earns %s its power" % DG.ratio_text(r))
    for wh in (0.0, 0.4, 99.5, 100.0, 12345.6, 9e6):
        assert not DG.PRIVATE_RE.search("%s running" % DG.energy_text(wh))
    assert MD.split_micro(7, [1, 1]) == [4, 3]


def test_a_ratio_between_half_and_one_still_does_not_cover(tmp_path):
    part, _ = model_part(ledger(tmp_path, {"close": (10, 1400, 20.0)}))
    assert part[0].endswith("earns 0.7x its power (estimated)") and part[1] == "Check: close on Alpha does not cover its power (0.7x)"


def test_the_day_is_the_digests_local_day_not_utc(tmp_path):
    db = ledger(tmp_path, {})
    late = midnight(DAY) + 86400 - 1800            # 23:30 local, already the next day in UTC
    db.execute("INSERT INTO power_minutes (machine_id, ts, wh, interval_s, power_ok, dbk_state, other_work, tokens_delta, sandbox_jobs)"
               " VALUES ('m1',?,20,60,1,'serving',0,5,0)", (late,))
    db.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, model, completion_tokens, source_machine)"
               " VALUES ('late',?,70000,'job','night',10,'m1')", (late + 1,))
    db.commit()
    assert model_part(db)[0] == ["Alpha, night: 1 requests, 20 Wh running requests, earns 35x its power (estimated)"]
