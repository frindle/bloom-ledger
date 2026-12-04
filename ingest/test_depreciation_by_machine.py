"""Frozen test: FX.depreciation_by_machine gives each owned Mac its own depreciation, counting every cost once. Fake numbers."""
import bloom_accounting_fixed as FX

LEGACY = {"m4_in_service_date": "2026-01-01", "dep_method": "straight_line", "dep_life_months": 60, "m4_machine_id": "box-a"}
RANGE = ("2026-06-01", "2026-06-30")


def hw(i, cents, machine=None, date="2026-01-01"):
    return {"id": i, "kind": "cost", "category": "hardware", "amount_cents": cents, "date": date, "machine_id": machine}


def test_legacy_settings_cover_the_m4_mac_and_untied_hardware():
    by = FX.depreciation_by_machine(LEGACY, [hw(1, 365000 * 5)], *RANGE)
    assert by["box-a"] is not None and by["box-a"] > 0 and None not in by       # untied hardware belongs to the legacy M4 Mac
    whole = FX.owned_depreciation_cents(LEGACY, [hw(1, 365000 * 5)], *RANGE)
    assert sum(v for v in by.values() if v is not None) == whole


def test_a_tied_entry_gets_its_own_row_and_nothing_is_counted_twice():
    es = [hw(1, 100000, "box-a"), hw(2, 200000, "box-b", "2026-03-01")]
    by = FX.depreciation_by_machine(LEGACY, es, *RANGE)
    assert set(by) == {"box-a", "box-b"} and all(v > 0 for v in by.values())
    assert sum(by.values()) == FX.owned_depreciation_cents(LEGACY, es, *RANGE)


def test_machine_record_wins_over_legacy_and_entry_over_purchase_price():
    rec = {"id": "box-b", "ownership": "owned", "in_service": "2026-02-01", "depreciation_method": "straight_line", "purchase_cents": 999999}
    s = dict(LEGACY, machines=[rec])
    es = [hw(2, 120000, "box-b", "2026-02-01")]
    by = FX.depreciation_by_machine(s, es, *RANGE)
    assert by["box-b"] == FX.machine_fixed_cents(rec, es, None, *RANGE)["depreciation_cents"]
    assert by["box-b"] == FX.machine_fixed_cents(dict(rec, purchase_cents=120000), [], None, *RANGE)["depreciation_cents"]   # purchase_cents not added on top
    assert by["box-a"] is None                                                                                          # legacy Mac, no cost anywhere


def test_profile_cost_and_date_cover_a_mac_with_no_entry_and_missing_stays_not_set():
    profiles = {"box-c": {"acquisition": "purchased", "purchase_cents": 365000 * 5, "in_service": "2026-01-01"},
                "box-d": {"acquisition": "purchased", "purchase_cents": None, "in_service": None}}
    by = FX.depreciation_by_machine(LEGACY, [], *RANGE, profiles)
    assert by["box-c"] > 0 and "box-d" not in by and by["box-a"] is None


def test_no_in_service_date_anywhere_is_none_not_zero():
    by = FX.depreciation_by_machine({"m4_machine_id": "box-a"}, [hw(1, 100000, "box-a")], *RANGE)
    assert by == {"box-a": None}
