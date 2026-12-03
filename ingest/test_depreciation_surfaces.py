"""Frozen test: the summary, the tax report, the machine list and the per-Mac lines depreciate each Mac from the same source
(machine record, then legacy hardware, then Settings profile), and each guard in that choice is pinned. Fake numbers."""
import datetime as dt
import sqlite3

import bloom_accounting_config as CF
import bloom_accounting_depr as DP
import bloom_accounting_entries as AE
import bloom_accounting_fixed as FX
import bloom_accounting_index as AX
import bloom_accounting_summary as SM
import bloom_accounting_tax as TX
import bloom_machine_profiles as MPR

SCHED = [{"months": list(range(1, 13)), "periods": [{"start": "00:00", "end": "24:00", "rate": "0.1"}]}]
START, END, MONTH = "2026-10-01", "2026-10-31", "2026-10"
REC = {"id": "box-a", "display_name": "Box A", "ownership": "owned", "in_service": "2026-03-01", "depreciation_method": "macrs5",
       "purchase_cents": 100000}
LEASE = {"id": "box-l", "display_name": "Box L", "ownership": "leased", "lease_start": "2026-01-01", "lease_monthly_cents": 10000, "lease_months": 36}


def utc(*a):
    return int(dt.datetime(*a, tzinfo=dt.timezone.utc).timestamp())


def make(settings=None, hardware=(), profiles=None, earners=("box-a",)):
    db = sqlite3.connect(":memory:")
    AX.create_schema(db)
    for i, m in enumerate(earners):
        db.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, completion_tokens, source_machine) VALUES (?, ?, 2000000, 'job', 9, ?)",
                   ("e%d" % i, utc(2026, 10, 20, 20, 0), m))
        for k in (0, 1):
            db.execute("INSERT INTO power_minutes (machine_id, ts, wh, interval_s, power_ok, other_work, tokens_delta) VALUES (?, ?, 1000, 60, 1, 0, ?)",
                       (m, utc(2026, 10, 20, 20, k), 3 if k == 0 else 0))
    db.commit()
    vals = {"rate_schedule": SCHED, "rate_adder_usd_per_kwh": "0", "universal_charge_usd_per_kwh": "0", "county_fee_pct": "0"}
    vals.update(settings or {})
    for k, v in vals.items():
        CF.set_setting(db, k, v, "2026-01-01", 1)
    for cents, mid, date in hardware:
        AE.add_entry(db, {"kind": "cost", "date": date, "amount_cents": cents, "category": "hardware", "machine_id": mid}, 1)
    for mid, f in (profiles or {}).items():
        MPR.upsert_profile(db, mid, f, 1)
    return db


def summary(db):
    return SM.build(db, END, "month")


def tax_gross(db):
    """The tax report's depreciation for the month, grossed up from its business share (the share is 100% in fixed_by_month below)."""
    settings = CF.effective_settings(db, "2026-12-31")["values"]
    f = TX.fixed_by_month(settings, AE.current_entries(db), 2026, {MONTH: {"bp": 10000}}, END, None, MPR.list_profiles(db))
    return f[MONTH]["depreciation_business_cents"]


def agree(db, want):
    s = summary(db)
    assert s["depreciation_cents"] == want and tax_gross(db) == want
    rep = TX.build_tax(db, 2026)
    row = [m for m in rep["months"] if m["month"] == MONTH][0]
    bp = row["bp"]
    got = row["depreciation_business_micro"]   # the share is applied per Mac in the report and once on the total in the summary: within a cent
    assert (got is None and want is None) or abs(got - DP.business_cents(want, bp) * 10000) <= 10000
    return s


def test_d1_untied_hardware_does_not_replace_the_machine_records_own_basis():
    db = make({"m4_machine_id": "box-a", "machines": [REC]}, [(50000, None, "2026-08-13")])
    s = agree(db, 2027)
    assert s["machines"][0]["depreciation_cents"] == 2027
    assert FX.machine_fixed_cents(REC, [], None, START, END)["depreciation_cents"] == 2027   # the record's purchase_cents, not the 50000 entry


def test_d2_a_record_plus_another_macs_legacy_hardware_is_one_total_in_both():
    st = {"m4_machine_id": "box-a", "machines": [REC], "m4_in_service_date": "2026-01-01", "dep_method": "straight_line", "dep_life_months": 60}
    db = make(st, [(60000, "box-b", "2026-01-01")])
    legacy = FX.owned_depreciation_cents(st, AE.current_entries(db), START, END, "box-b")
    assert legacy > 0
    agree(db, 2027 + legacy)


def test_d2_a_profile_only_mac_is_in_the_tax_report_too():
    st = {"m4_machine_id": "box-a", "m4_in_service_date": "2026-01-01", "dep_method": "straight_line", "dep_life_months": 60}
    prof = {"box-c": {"acquisition": "purchased", "purchase_cents": 360000, "in_service": "2026-01-01"}}
    db = make(st, [(50000, "box-a", "2026-01-01")], prof)
    base = FX.owned_depreciation_cents(st, AE.current_entries(db), START, END, "box-a")
    own = DP.straight_line_cents(360000, 60, "2026-01-01", START, END)
    assert own > 0
    agree(db, base + own)


def test_d3_the_profile_path_uses_the_configured_life_not_the_default():
    st = {"m4_machine_id": "box-a", "m4_in_service_date": "2026-01-01", "dep_method": "straight_line", "dep_life_months": 36}
    prof = {"box-c": {"acquisition": "purchased", "purchase_cents": 360000, "in_service": "2026-01-01"}}
    db = make(st, [], prof)
    legacy = FX.owned_depreciation_cents(st, [{"id": 1, "kind": "cost", "category": "hardware", "amount_cents": 360000,
                                               "date": "2026-01-01", "machine_id": "box-c"}], START, END, "box-c")
    assert legacy == DP.straight_line_cents(360000, 36, "2026-01-01", START, END) != DP.straight_line_cents(360000, 60, "2026-01-01", START, END)
    assert FX.depreciation_by_machine(st, [], START, END, MPR.list_profiles(db))["box-c"] == legacy
    agree(db, legacy)


def test_d4_a_leased_record_with_tied_hardware_depreciates_zero_everywhere():
    db = make({"machines": [LEASE]}, [(50000, "box-l", "2026-01-01")], earners=("box-l",))
    s = agree(db, 0)
    assert FX.depreciation_by_machine({"machines": [LEASE]}, AE.current_entries(db), START, END) == {"box-l": 0}   # the leased-record filter
    assert s["machines"][0]["depreciation_cents"] == 0


def test_an_unset_in_service_date_stays_missing_not_zero_with_the_m5_lease_set():
    st = {"m4_machine_id": "box-a", "m5_machine_id": "box-m", "m5_lease_monthly_cents": 10000, "m5_lease_months": 36, "m5_lease_start": "2026-01-01"}
    db = make(st, [(50000, "box-a", "2026-01-01")])
    s = summary(db)
    assert s["depreciation_cents"] is None and "depreciation" in s["net_missing"] and s["net_micro"] is None
    assert tax_gross(db) is None
    assert SM.build(db, END, "month", "box-m")["depreciation_cents"] == 0     # the lease Mac itself owns nothing
    assert SM.build(db, END, "month", "box-a")["depreciation_cents"] is None


def test_unassigned_hardware_is_counted_once_on_its_own_line():
    st = {"machines": [REC], "m4_in_service_date": "2026-01-01", "dep_method": "straight_line", "dep_life_months": 60}
    db = make(st, [(60000, None, "2026-01-01")], earners=("box-a", "box-b"))
    by = FX.depreciation_by_machine(st, AE.current_entries(db), START, END)
    loose = DP.straight_line_cents(60000, 60, "2026-01-01", START, END)
    assert by == {"box-a": 2027, None: loose} and loose > 0
    s = agree(db, 2027 + loose)
    rows = {r["machine_id"]: r for r in s["by_machine"]}
    assert rows[None]["display_name"] == SM.UNASSIGNED_NAME and rows[None]["depreciation_business_cents"] == s["depreciation_business_cents"] - rows["box-a"]["depreciation_business_cents"]
    assert rows["box-b"]["depreciation_business_cents"] is None                  # a Mac with no cost stays "not set" ...
    assert rows[None]["depreciation_business_cents"] > 0                         # ... and adds 0 to the lines, so the rest is the loose hardware
    assert sum(r["depreciation_business_cents"] or 0 for r in s["by_machine"]) == s["depreciation_business_cents"]


def test_profile_guards():
    st = {"m4_in_service_date": "2026-01-01", "dep_method": "straight_line", "dep_life_months": 60}
    pur = {"acquisition": "purchased", "purchase_cents": 360000, "in_service": "2026-01-01"}
    prof = {"box-leased": dict(pur, acquisition="leased"), "box-nodate": dict(pur, in_service=None), "box-nocost": dict(pur, purchase_cents=None),
            "box-owned": dict(pur), "box-named": dict(pur, purchase_cents=999000)}
    db = make(st, [(50000, "box-named", "2026-01-01")], prof)
    by = FX.depreciation_by_machine(st, AE.current_entries(db), START, END, MPR.list_profiles(db))
    sl = lambda c: DP.straight_line_cents(c, 60, "2026-01-01", START, END)    # noqa: E731
    assert by == {"box-named": sl(50000), "box-owned": sl(360000)}              # the entry wins over the profile's cost; no cost, no date or a lease adds nothing
    assert summary(db)["depreciation_cents"] == sl(50000) + sl(360000)         # the summary passes the profiles in
    assert by["box-owned"] == FX.machine_fixed_cents({"id": "x", "ownership": "owned", "in_service": "2026-01-01", "purchase_cents": 360000,
                                                      "depreciation_method": "straight_line", "life_months": 60}, [], None, START, END)["depreciation_cents"]


def test_profile_depreciation_follows_the_legacy_method():
    st = {"m4_in_service_date": "2026-01-01", "dep_method": "macrs5", "dep_life_months": 60}
    prof = {"box-c": {"acquisition": "purchased", "purchase_cents": 360000, "in_service": "2026-01-01"}}
    db = make(st, [], prof)
    assert FX.depreciation_by_machine(st, [], START, END, MPR.list_profiles(db))["box-c"] == DP.macrs5_cents(360000, "2026-01-01", START, END)
    st["dep_method"] = "straight_line"
    assert FX.depreciation_by_machine(st, [], START, END, MPR.list_profiles(db))["box-c"] == DP.straight_line_cents(360000, 60, "2026-01-01", START, END)
