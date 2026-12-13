"""Frozen closed days: a month built from kept day rows plus the open days equals a fresh build, byte for byte. Fake data."""
import json

import bloom_accounting_config as CF
import bloom_accounting_report as RP
import bloom_accounting_tally as TL
import bloom_invoice as INV
from test_tally_monthly import NOW, make, utc


def fresh(db, month, now=NOW):
    """No store: every day computed in the pass."""
    return json.dumps(TL.build_month(db, month, now), sort_keys=True)


def frozen(db, month, store, now=NOW):
    return json.dumps(TL.build_month(db, month, now, store=store), sort_keys=True)


def calls(monkeypatch):
    seen = []
    real = RP._compute

    def spy(db, zone, rlo, rhi, want, *a):
        seen.append(set(want))
        return real(db, zone, rlo, rhi, want, *a)
    monkeypatch.setattr(RP, "_compute", spy)
    return seen


def test_frozen_equals_fresh_across_a_month_boundary_and_is_reused(monkeypatch):
    db, store = make(), RP.FrozenDays()
    seen = calls(monkeypatch)
    for m in ("2026-10", "2026-11"):
        assert frozen(db, m, store) == fresh(db, m)
    first = len(seen)
    for m in ("2026-10", "2026-11"):
        assert frozen(db, m, store) == fresh(db, m)
    assert len(seen) == first + 2   # only the two fresh() passes; the frozen builds computed no day
    assert all(len(s) == 30 or len(s) == 31 for s in seen[first:])


def test_settings_change_mid_month_refreshes_the_days(monkeypatch):
    db, store = make(), RP.FrozenDays()
    before = frozen(db, "2026-11", store)
    CF.set_setting(db, "rate_adder_usd_per_kwh", "0.5", "2026-11-04", 9)
    after = frozen(db, "2026-11", store)
    assert after == fresh(db, "2026-11") and after != before
    seen = calls(monkeypatch)
    assert frozen(db, "2026-11", store) == after
    assert seen == []


def test_a_row_landing_in_a_closed_day_unfreezes_it():
    db, store = make(), RP.FrozenDays()
    before = frozen(db, "2026-11", store)
    db.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, completion_tokens, source_machine) VALUES ('late', ?, 5000000, 'job', 7, 'm4')",
               (utc(2026, 11, 5, 3, 0),))
    db.execute("INSERT INTO power_minutes (machine_id, ts, wh, interval_s, power_ok, other_work, tokens_delta) VALUES ('m4', ?, 900.5, 60, 1, 0, 2)",
               (utc(2026, 11, 6, 9, 30),))
    db.commit()
    after = frozen(db, "2026-11", store)
    assert after == fresh(db, "2026-11") and after != before


def test_owner_reattribution_unfreezes_the_day():
    db, store = make(), RP.FrozenDays()
    before = frozen(db, "2026-11", store)
    db.execute("UPDATE earnings SET owner_machine = 'm5', owner_method = 'test' WHERE source_machine = 'm4' AND ts >= ?", (utc(2026, 11, 1),))
    db.commit()
    after = frozen(db, "2026-11", store)
    assert after == fresh(db, "2026-11") and after != before


def test_day_rollover_the_open_day_is_never_kept():
    db, store = make(), RP.FrozenDays()
    day = utc(2026, 11, 5, 20, 30)
    for now, kept in ((day, False), (day + 86400 + 3600, False), (day + 2 * 86400, True)):
        assert frozen(db, "2026-11", store, now) == fresh(db, "2026-11", now)
        stored = [k for k in store._d if k[3] == utc(2026, 11, 5) // 86400]
        assert bool(stored) == kept, now
    # the day that had data when it was still open now equals a fresh pass: fill it in late and check again
    db.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, completion_tokens, source_machine) VALUES ('x', ?, 123456, 'job', 1, 'm5')", (day + 60,))
    db.commit()
    assert frozen(db, "2026-11", store, day + 3 * 86400) == fresh(db, "2026-11", day + 3 * 86400)


def test_invoice_and_months_index_identical_with_and_without_the_store():
    db, store = make(), RP.FrozenDays()
    for m in ("2026-10", "2026-11"):
        a = INV.build_invoice(db, m, NOW)
        for _ in range(2):
            b = INV.build_invoice(db, m, NOW, store=store)
            assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True) and a["hash"] == b["hash"]
    a = INV.build_invoice_months(db, NOW)
    assert json.dumps(a, sort_keys=True) == json.dumps(INV.build_invoice_months(db, NOW, store=store), sort_keys=True)


def test_one_pass_rows_equal_the_lone_passes():
    db = make()
    settings = CF.effective_settings(db, "2026-11-30")["values"]
    multi = RP.day_rows_multi(db, "UTC", "2026-10-01", "2026-11-30", ["m4", "m5", "nobody"], settings, store=RP.FrozenDays(), frozen_before=NOW)
    again = RP.day_rows_multi(db, "UTC", "2026-10-01", "2026-11-30", ["m4", "m5", "nobody"], settings, store=RP.FrozenDays(), frozen_before=NOW)
    assert multi == again and multi["nobody"] == [] and multi[None]
    assert {r["date"] for r in multi[None]} == {r["date"] for k in ("m4", "m5") for r in multi[k]}
    assert RP.day_rows(db, "UTC", "2026-10-01", "2026-11-30", "m4", settings) == multi["m4"]
