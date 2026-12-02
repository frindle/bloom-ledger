"""Machine names on the accounting pages come from the machines table, not from a copy saved in the accounting records."""
import json

import bloom_accounting_config as CF
import bloom_accounting_deprpage as DP
import bloom_accounting_summary as SM
import bloom_ingest as I
import bloom_machine_profiles as MP

RECORDS = [{"id": "mac-a", "display_name": "Old name A", "processor": "M4", "ownership": "owned", "in_service": "2026-01-01",
            "business_mode": "auto_paid_hours", "purchase_cents": 200000, "depreciation_method": "macrs5"},
           {"id": "mac-b", "display_name": "Old name B", "ownership": "leased", "lease_start": "2026-01-01", "lease_monthly_cents": 5000},
           {"id": "mac-c", "display_name": "Saved only", "ownership": "owned", "in_service": "2026-01-01"}]


def db_with(tmp_path):
    db = I.open_db(tmp_path / "i.sqlite")
    CF.create_settings_table(db)
    db.execute("INSERT INTO acct_settings (key, value_json, effective_from, created_at) VALUES ('machines', ?, '2026-01-01', 1)",
               (json.dumps(RECORDS),))
    MP.create_table(db)
    db.execute("INSERT INTO machine_profiles (machine_id, display_name, updated_at) VALUES ('mac-a', 'Studio A', 1), ('mac-b', 'Studio B', 1)")
    db.commit()
    return db


def test_settings_overlay_names_from_the_machines_table(tmp_path):
    ms = CF.effective_settings(db_with(tmp_path), "2026-06-01")["values"]["machines"]
    assert [m["display_name"] for m in ms] == ["Studio A", "Studio B", "Saved only"]   # no profile name: keeps the saved one
    assert ms[0]["purchase_cents"] == 200000


def test_depreciation_page_and_summary_show_the_current_names(tmp_path):
    db = db_with(tmp_path)
    assert [m["display_name"] for m in DP.depreciation_data(db)["machines"]][:2] == ["Studio A", "Studio B"]
    st = CF.effective_settings(db, "2026-06-01")["values"]
    rows = SM.machine_breakdown(st, [], "2026-01-01", "2026-12-31")
    assert [r["display_name"] for r in rows][:2] == ["Studio A", "Studio B"]
