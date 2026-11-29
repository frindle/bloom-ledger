"""The minute price day_rows uses equals interval_cost's total, minute for minute, and each minute is priced once. Fake rates."""
import datetime as dt

import bloom_accounting_rates as RT
import bloom_accounting_report as RP

SCHED = [{"months": [6, 7, 8, 9], "periods": [{"start": "00:00", "end": "16:00", "rate": "0.1"}, {"start": "16:00", "end": "21:00", "rate": "0.42"},
                                              {"start": "21:00", "end": "24:00", "rate": "0.1"}]},
         {"months": [1, 2, 3, 4, 5, 10, 11, 12], "periods": [{"start": "00:00", "end": "15:00", "rate": "0.09"}, {"start": "17:00", "end": "24:00", "rate": "0.2"}]}]
SET = {"rate_schedule": SCHED, "rate_adder_usd_per_kwh": "0.00096", "universal_charge_usd_per_kwh": "0.00039", "county_fee_pct": "5",
       "local_timezone": "America/Los_Angeles"}


def utc(*a):
    return int(dt.datetime(*a, tzinfo=dt.timezone.utc).timestamp())


def test_same_total_as_interval_cost_across_seasons_dst_and_unpriced_hours():
    for zone in (None, "America/New_York", "UTC"):
        f = RT.cost_function(SET, zone)
        for start in (utc(2026, 3, 7), utc(2026, 6, 30), utc(2026, 10, 31)):   # spring DST, summer to fall season, fall DST
            for i in range(0, 3 * 24 * 60, 7):
                ts, wh = start + 60 * i, (i % 13) * 0.731 + 0.004
                want = RT.interval_cost(SET, ts, wh, zone)
                assert f(ts, wh) == (None if want is None else want["total_micro"]), (zone, ts, wh)
    assert RT.cost_function(SET)(utc(2026, 1, 5, 23, 30), 1.0) is None   # 15:30 local: no rate, so no price


def test_no_price_without_rates_or_settings():
    for k in ("rate_schedule", "rate_adder_usd_per_kwh", "universal_charge_usd_per_kwh", "county_fee_pct"):
        assert RT.cost_function({**SET, k: None}) is None
        assert RP.minute_costs({**SET, k: None})(utc(2026, 1, 5), 1.0) is None
    assert RP.minute_costs(None) is None and RP.minute_costs({}) is None


def test_each_minute_is_priced_once(monkeypatch):
    calls = []
    monkeypatch.setattr(RT, "cost_function", lambda s, tz=None: lambda ts, wh: calls.append((ts, wh)) or 7)
    cost = RP.minute_costs(SET)
    assert [cost(60, 1.5), cost(60, 1.5), cost(60, 2.5), cost(120, 1.5)] == [7, 7, 7, 7]
    assert calls == [(60, 1.5), (60, 2.5), (120, 1.5)]
