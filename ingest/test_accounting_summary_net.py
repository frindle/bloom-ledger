"""Frozen test: summary lease, depreciation and net figures."""
import datetime as dt
import sqlite3

import bloom_accounting_config as CF
import bloom_accounting_depr as DP
import bloom_accounting_entries as AE
import bloom_accounting_index as AX
import bloom_accounting_summary as SM

SCHED = [{"months": list(range(1, 13)), "periods": [{"start": "00:00", "end": "24:00", "rate": "0.1"}]}]


def utc(*a):
    return int(dt.datetime(*a, tzinfo=dt.timezone.utc).timestamp())


def make(lease=True, hardware=True):
    db = sqlite3.connect(":memory:")
    AX.create_schema(db)
    db.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, completion_tokens, source_machine) VALUES ('e', ?, 2000000, 'job', 9, 'm4')",
               (utc(2026, 10, 20, 20, 0),))
    for m in (0, 1):
        db.execute("INSERT INTO power_minutes (machine_id, ts, wh, interval_s, power_ok, other_work, tokens_delta) VALUES ('m4', ?, 1000, 60, 1, 0, ?)",
                   (utc(2026, 10, 20, 20, m), 3 if m == 0 else 0))
    db.commit()
    vals = {"rate_schedule": SCHED, "rate_adder_usd_per_kwh": "0", "universal_charge_usd_per_kwh": "0", "county_fee_pct": "0",
            "m4_machine_id": "m4", "m5_machine_id": "m5", "m4_in_service_date": "2026-10-01", "dep_life_months": 60, "dep_method": "straight_line"}
    if lease:
        vals.update({"m5_lease_monthly_cents": 10000, "m5_lease_months": 36, "m5_lease_start": "2026-10-01"})
    for k, v in vals.items():
        CF.set_setting(db, k, v, "2026-10-01", 1)
    if hardware:
        AE.add_entry(db, {"kind": "cost", "date": "2026-08-13", "amount_cents": 182600, "category": "hardware", "machine_id": "m4"}, 1)
    return db


def test_net_all_machines():
    s = SM.build(make(), "2026-10-31", "month")
    assert s["totals"]["business_bp"] == 5000
    assert s["lease_cents"] == 10000 * 12 * 31 // 365
    assert s["depreciation_cents"] == 182600 * 31 // 1826 and s["depreciation_business_cents"] == s["depreciation_cents"] // 2
    assert s["net_missing"] == []
    assert s["lease_business_cents"] == s["lease_cents"], "lease is all business" 
    assert s["power_business_micro"] == 100000
    assert s["net_micro"] == 2000000 - 100000 - (s["lease_business_cents"] + s["depreciation_business_cents"]) * 10000


def test_missing_inputs_give_no_net():
    s = SM.build(make(lease=False, hardware=False), "2026-10-31", "month")
    assert s["net_micro"] is None and s["net_missing"] == ["lease", "depreciation"]
    assert s["lease_cents"] is None and s["depreciation_cents"] is None


def test_machine_filters_split_lease_and_depreciation():
    owned = SM.build(make(), "2026-10-31", "month", machine="m4")
    assert owned["lease_cents"] == 0 and owned["depreciation_cents"] == 182600 * 31 // 1826 and owned["net_micro"] is not None
    leased = SM.build(make(), "2026-10-31", "month", machine="m5")
    assert leased["depreciation_cents"] == 0 and leased["lease_cents"] == 10000 * 12 * 31 // 365


def make_two():
    db = make()
    db.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, completion_tokens, source_machine) VALUES ('e2', ?, 700000, 'sandbox', 0, 'm5')",
               (utc(2026, 10, 21, 20, 0),))
    db.execute("INSERT INTO power_minutes (machine_id, ts, wh, interval_s, power_ok, other_work, tokens_delta) VALUES ('m5', ?, 500, 60, 1, 0, 0)",
               (utc(2026, 10, 21, 20, 0),))
    db.commit()
    AE.add_entry(db, {"kind": "cost", "date": "2026-10-05", "amount_cents": 1234, "category": "software", "machine_id": None}, 1)
    return db


def test_by_machine_matches_single_machine_and_sums_to_net():
    db = make_two()
    s = SM.build(db, "2026-10-31", "month")
    rows = {r["machine_id"]: r for r in s["by_machine"]}
    assert {"m4", "m5"} <= set(rows)
    for mid in ("m4", "m5"):
        one = SM.build(db, "2026-10-31", "month", machine=mid)
        r = rows[mid]
        assert r["net_micro"] == one["net_micro"] and r["lease_cents"] == one["lease_cents"]
        assert r["depreciation_business_cents"] == one["depreciation_business_cents"]
        assert r["inference_micro"] == one["totals"]["gpu_micro"] - one["totals"]["gpu_cost_micro"]
        assert r["sandbox_micro"] == one["totals"]["sandbox_micro"] - one["totals"]["sandbox_cost_micro"]
    assert rows["m5"]["lease_cents"] == s["lease_cents"] and rows["m4"]["lease_cents"] == 0
    assert s["net_micro"] is not None and sum(r["net_micro"] for r in s["by_machine"]) == s["net_micro"]
    assert sum(r["lease_cents"] for r in s["by_machine"]) == s["lease_cents"]
    assert None in rows, "the shared software entry sits on the line for costs no one Mac owns"
    assert all(isinstance(r["display_name"], str) and r["display_name"] for r in s["by_machine"])


def test_one_machine_has_no_by_machine_but_a_name():
    s = SM.build(make_two(), "2026-10-31", "month", machine="m4")
    assert "by_machine" not in s and s["machine_name"] == "m4"
    assert "machine_name" in SM.build(make_two(), "2026-10-31", "month") and SM.build(make_two(), "2026-10-31", "month")["machine_name"] is None


def _stub_per_machine(monkeypatch, whole, mac):
    import bloom_machine_profiles as MPR
    totals = {"cost_micro": 0, "gpu_micro": 0, "gpu_cost_micro": 0, "sandbox_micro": 0, "sandbox_cost_micro": 0}
    monkeypatch.setattr(SM, "period_machine_ids", lambda *a: ["m1"])
    monkeypatch.setattr(SM, "build", lambda *a, **k: {"totals": totals, "lease_cents": mac["lease_cents"],
                                                      "depreciation_business_cents": mac["depreciation_business_cents"], "net_micro": mac["net_micro"]})
    monkeypatch.setattr(MPR, "names", lambda db: {})
    monkeypatch.setattr(SM, "mac_line", lambda t, l, d, n: dict(mac))
    return SM.per_machine(None, "2026-10-31", "month", {}, None, None, whole)


def test_unset_whole_values_do_not_add_a_blank_unassigned_row(monkeypatch):
    mac = {"inference_micro": 5, "sandbox_micro": 5, "power_micro": 1, "lease_cents": 0, "depreciation_business_cents": 0, "net_micro": 10}
    whole = dict(mac, lease_cents=None, depreciation_business_cents=None, net_micro=None)
    assert [r["machine_id"] for r in _stub_per_machine(monkeypatch, whole, dict(mac, lease_cents=None, depreciation_business_cents=None, net_micro=None))] == ["m1"]


def test_real_remainder_still_adds_the_unassigned_row(monkeypatch):
    mac = {"inference_micro": 5, "sandbox_micro": 5, "power_micro": 1, "lease_cents": 0, "depreciation_business_cents": 0, "net_micro": 10}
    whole = dict(mac, sandbox_micro=9, lease_cents=None)
    assert [r["machine_id"] for r in _stub_per_machine(monkeypatch, whole, dict(mac, lease_cents=None))] == ["m1", None]
