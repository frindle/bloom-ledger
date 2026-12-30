"""The mid-quarter convention is required when over 40% of a year's machine cost lands in Oct-Dec, so it has to reach every report. Fake numbers."""
import bloom_accounting_fixed as FX
import bloom_accounting_packet as PK
import bloom_accounting_tax as TX

EARLY = {"id": "early", "ownership": "owned", "in_service": "2026-08-10", "depreciation_method": "macrs5", "purchase_cents": 100000}
LATE = {"id": "late", "ownership": "owned", "in_service": "2026-11-20", "depreciation_method": "macrs5", "purchase_cents": 200000}
SHARES = {"2026-%02d" % m: {"bp": 10000} for m in range(1, 13)}


def year_one(*machines):
    per = FX.depreciation_by_machine({"machines": list(machines), "entry_machine_links": None}, [], "2026-01-01", "2026-12-31")
    return {k: (v["depreciation_cents"] if isinstance(v, dict) else v) for k, v in per.items() if k}


def test_applied_only_when_the_last_quarter_holds_over_40_percent():
    assert year_one(EARLY, LATE) == {"early": 15000, "late": 10000}
    assert year_one(EARLY, dict(LATE, purchase_cents=60000)) == {"early": 20000, "late": 12000}
    assert year_one(dict(EARLY, convention="half_year"), LATE)["early"] == 20000, "a saved choice wins"


def test_the_tax_report_and_packet_agree_and_the_whole_cost_is_still_written_off():
    s = {"machines": [EARLY, LATE], "entry_machine_links": None}
    assert sum(r["depreciation_business_cents"] for r in TX.fixed_by_month(s, [], 2026, SHARES).values()) in range(24990, 25001)
    assert {a["convention"] for _, a in PK.machine_assets(s, [])} == {"mid_quarter"}
    whole = FX.depreciation_by_machine(s, [], "2026-01-01", "2040-12-31")
    assert sum(v["depreciation_cents"] if isinstance(v, dict) else v for k, v in whole.items() if k) == 300000


def test_one_record_taken_alone_keeps_the_answer_of_the_whole_list():
    """The monthly invoice asks for one Mac at a time; alone, any Q4 Mac is 100% of its year."""
    small = dict(LATE, purchase_cents=60000)
    filled = FX.with_conventions({"machines": [EARLY, small], "entry_machine_links": None}, [])
    assert year_one(filled["machines"][1]) == {"late": 12000}
    assert "convention" not in small, "the saved settings are not touched"
