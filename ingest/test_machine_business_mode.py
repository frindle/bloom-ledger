"""Each machine record's business mode sets its own business share for depreciation and lease. Fake numbers."""
import subprocess

import bloom_accounting_deprpage as DPG
import bloom_accounting_fixed as FX
import bloom_accounting_machines as M
import bloom_accounting_tax as T

MIXED = {"id": "desk", "ownership": "owned", "in_service": "2026-03-01", "depreciation_method": "macrs5", "purchase_cents": 100000,
         "business_mode": "auto_paid_hours"}
OFFLOAD = dict(MIXED, id="rack", business_mode="dedicated")
LEASE = {"id": "lease", "ownership": "leased", "lease_start": "2026-01-01", "lease_monthly_cents": 36500, "business_mode": "dedicated"}
FLEET = {"2026-12": {"bp": 2000}}
OWN = {"desk": {"2026-12": {"minutes": 100, "other_minutes": 0, "bp": 4000}},
       "rack": {"2026-12": {"minutes": 100, "other_minutes": 10, "bp": 500}},
       "lease": {"2026-12": {"minutes": 200, "other_minutes": 20, "bp": 100}}}


def test_machine_bp_follows_the_mode():
    own = {"minutes": 1000, "other_minutes": 50, "bp": 300}
    assert T.machine_bp({"business_mode": "dedicated"}, 2000, own) == 9500
    assert T.machine_bp({"business_mode": "personal_windows"}, 2000, own) == 9500
    assert T.machine_bp({"business_mode": "dedicated"}, 2000, None) == 10000
    assert T.machine_bp({"business_mode": "dedicated"}, 2000, {"minutes": 0, "other_minutes": 0, "bp": None}) == 10000
    assert T.machine_bp({"business_mode": "dedicated"}, 2000, {"minutes": 5, "other_minutes": 9, "bp": 0}) == 0
    assert T.machine_bp({"business_mode": "auto_paid_hours"}, 2000, own) == 300
    assert T.machine_bp({"business_mode": "auto_paid_hours"}, 2000, None) == 2000
    assert T.machine_bp({}, 2000, {"minutes": 0, "bp": None}) == 2000
    assert T.machine_bp({"business_mode": "leased_100"}, 2000, own) == 10000


def test_fixed_by_month_uses_each_machines_own_share():
    s = {"machines": [MIXED, OFFLOAD, LEASE], "entry_machine_links": None}
    r = T.fixed_by_month(s, [], 2026, FLEET, machine_shares=OWN)["2026-12"]
    dec = ("2026-12-01", "2026-12-31")
    dep = (FX.machine_fixed_cents(MIXED, [], None, *dec, 4000)["depreciation_business_cents"]
           + FX.machine_fixed_cents(OFFLOAD, [], None, *dec, 9000)["depreciation_business_cents"])
    lease = FX.machine_fixed_cents(LEASE, [], None, *dec, None, 9000)["lease_business_cents"]
    full_lease = FX.machine_fixed_cents(LEASE, [], None, *dec)["lease_business_cents"]
    assert r == {"depreciation_business_cents": dep, "lease_business_cents": lease}
    assert 0 < lease < full_lease


def test_without_machine_shares_everything_is_as_before():
    s = {"machines": [MIXED, OFFLOAD, LEASE], "entry_machine_links": None}
    r = T.fixed_by_month(s, [], 2026, FLEET)["2026-12"]
    dec = ("2026-12-01", "2026-12-31")
    dep = sum(FX.machine_fixed_cents(m, [], None, *dec, 2000)["depreciation_business_cents"] for m in (MIXED, OFFLOAD))
    assert r == {"depreciation_business_cents": dep, "lease_business_cents": FX.machine_fixed_cents(LEASE, [], None, *dec)["lease_business_cents"]}


def test_recorded_business_use_by_year_still_wins_for_a_lease():
    rec = dict(LEASE, business_use_bp={"2026": 5000})
    dec = ("2026-12-01", "2026-12-31")
    half = FX.machine_fixed_cents(rec, [], None, *dec, None, 9000)["lease_business_cents"]
    assert half == FX.machine_fixed_cents(dict(LEASE, business_use_bp={"2026": 5000}), [], None, *dec)["lease_business_cents"]


def test_own_month_shares_adds_other_minutes():
    rows = [{"date": "2026-12-03", "minutes": 10, "paid_minutes": 2, "other_minutes": 3, "earned_micro": 0, "cost_micro": 0},
            {"date": "2026-12-04", "minutes": 10, "paid_minutes": 0, "earned_micro": 0, "cost_micro": 0},
            {"date": "2026-11-04", "minutes": 10, "paid_minutes": 0, "other_minutes": 7, "earned_micro": 0, "cost_micro": 0}]
    s = T.own_month_shares(2026, rows)
    assert s["2026-12"]["other_minutes"] == 3 and s["2026-11"]["other_minutes"] == 7 and s["2026-01"]["other_minutes"] == 0
    assert "other_minutes" not in T.month_shares(2026, rows)["2026-12"]


def test_dedicated_is_a_valid_mode():
    base = {"id": "rack", "display_name": "Rack", "processor": "M5 Ultra", "ownership": "owned", "in_service": "2026-11-30",
            "business_mode": "dedicated", "purchase_cents": 650142, "depreciation_method": "macrs5"}
    assert M.validate_machine(base) == {}
    assert M.validate_machine(dict(base, ownership="leased", lease_monthly_cents=14885, lease_start="2026-11-28")) == {}


def test_page_offers_the_mode_for_owned_and_leased_and_parses(tmp_path):
    src = DPG.page()
    assert '"business_mode"' in src and "function leaseCard" in src and "Dedicated: 100%" in src
    js = src.split("<script>", 1)[1].split("</script>", 1)[0]
    p = tmp_path / "s.js"
    p.write_text(js)
    r = subprocess.run(["node", "--check", str(p)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-500:]
