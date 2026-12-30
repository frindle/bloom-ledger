"""Accounting summary for one report period: day rows, totals, entries and the inputs still not set.

Grid rates only; solar credit is not applied. Bookkeeping estimates, not tax advice."""
import bloom_accounting_config as CF
import bloom_accounting_depr as DP
import bloom_accounting_entries as AE
import bloom_accounting_fixed as FX
import bloom_accounting_periods as PR
import bloom_accounting_report as RP
import bloom_accounting_tax as TX
import bloom_accounting_writeoff as WO
import bloom_api_spend as SP

GRID_NOTE = "grid rates, solar credit not applied"
RATE_KEYS = ("rate_schedule", "rate_adder_usd_per_kwh", "universal_charge_usd_per_kwh", "county_fee_pct")


def build(db, today, period, machine=None):
    """Summary dict for report period `period` (day, week, month, quarter, ytd, last_year) ending at UTC date `today`."""
    settings = CF.effective_settings(db, today)["values"]
    start, end = PR.report_range(period, today)
    rows = RP.day_rows(db, CF.ACCOUNTING_TZ, start, end, machine, settings)
    t = RP.totals(rows)
    entries = [e for e in AE.all_entries(db, start, end) if machine is None or e["machine_id"] in (None, machine)]
    import bloom_machine_profiles as MPR
    names = MPR.names(db)
    for e in entries:   # the table shows the name set in Settings
        e["machine_name"] = names.get(e["machine_id"], e["machine_id"]) if e["machine_id"] else None
    not_set = []
    not_set.extend(k for k in RATE_KEYS if settings.get(k) is None)
    leased = machine is None or machine == settings.get("m5_machine_id")
    lease = FX.lease_cents(settings, start, end) if leased else 0
    depr = depreciation_cents(db, settings, start, end, machine)
    rules = WO.rules(settings)
    bp = WO.share_bp(rules, t["business_bp"])
    depr_biz = depr if not depr else (None if bp is None else DP.business_cents(depr, bp))
    lease_biz = WO.lease_business_cents(rules, lease)  # documented personal use can also go on the machine record
    # Deductible power follows the write-off rules (default: metered cost of paid Darkbloom/Sandbox minutes).
    power_biz = WO.power_business_micro(rules, t)
    live = [e for e in AE.current_entries(db) if machine is None or e["machine_id"] in (None, machine)]
    amt = TX.entry_amounts_micro(live, start, end, bp)
    pre = TX.pre_tracking_micro(db, start, end, settings.get("m4_in_service_date")) if machine is None else 0
    parts = (power_biz, lease_biz, depr_biz)
    net = None if None in parts else t["earned_micro"] + pre + amt["receipts_micro"] - power_biz - amt["expensed_micro"] - (lease_biz + depr_biz) * 10000
    net_missing = [k for k, v in (("lease", lease), ("depreciation", depr_biz)) if v is None]
    machines = machine_breakdown(settings, AE.current_entries(db), start, end)
    reconcile = None
    if machine is None:
        lo, hi = RP.ts_bounds(CF.ACCOUNTING_TZ, start, end)
        contrib = sum(e["amount_cents"] for e in live if e["kind"] == "contribution" and start <= e["date"] <= end)
        reconcile = SP.reconcile(db, lo, hi, contrib * 10000)
    by_machine = per_machine(db, today, period, settings, start, end, {"id": None, **mac_line(t, lease, depr_biz, net)}) if machine is None else None
    out = {"darkbloom_reconcile": reconcile, "machines": machines, "lease_cents": lease, "depreciation_cents": depr, "depreciation_business_cents": depr_biz, "net_micro": net,
            "net_missing": net_missing, "period": period, "start": start, "end": end, "machine": machine, "days": rows, "totals": t, "entries": entries,
            "power": {"basis": "metered" if t["minutes"] else "none", "estimated": False, "note": GRID_NOTE},
            "not_set": not_set, "lease_business_cents": lease_biz, "write_off": WO.describe(rules), "power_business_micro": power_biz,
            "pre_tracking_micro": pre, "receipts_micro": amt["receipts_micro"],
            "entries_business_micro": amt["expensed_micro"], "electricity_entries_micro": amt["electricity_micro"],
            "machine_name": None if machine is None else (names.get(machine) or next((m.get("display_name") for m in settings.get("machines") or [] if m.get("id") == machine), None) or machine)}
    if by_machine is not None:
        out["by_machine"] = by_machine
    return out


def depreciation_cents(db, settings, start, end, machine=None):
    """Gross depreciation (cents) for one Mac, or for all of them when machine is None (the sum of the per-Mac figures plus
    hardware no Mac can be named for). None when no cost or in-service date is set for that Mac (for all: for any Mac)."""
    import bloom_machine_profiles as MPR
    by = FX.depreciation_by_machine(settings, AE.current_entries(db), start, end, MPR.list_profiles(db))
    if machine is not None:
        return by.get(machine, 0 if machine == settings.get("m5_machine_id") else None)   # the legacy lease Mac owns nothing
    vals = [v for v in by.values() if v is not None]
    return sum(vals) if vals else None


UNASSIGNED_NAME = "Not tied to one Mac"
LINE_KEYS = ("inference_micro", "sandbox_micro", "power_micro", "lease_cents", "depreciation_business_cents", "net_micro")


def mac_line(t, lease, depr_biz, net):
    """One Mac's (or the whole period's) line items, in the units the totals use: micro-USD for the margins, power and net,
    cents for lease and depreciation (business share). None where an input is not set."""
    known = t["cost_micro"] is not None
    return {"inference_micro": t["gpu_micro"] - t["gpu_cost_micro"] if known else None,
            "sandbox_micro": t["sandbox_micro"] - t["sandbox_cost_micro"] if known else None,
            "power_micro": max(0, t["cost_micro"] - t["gpu_cost_micro"] - t["sandbox_cost_micro"]) if known else None,
            "lease_cents": lease, "depreciation_business_cents": depr_biz, "net_micro": net}


def period_machine_ids(db, settings, start, end):
    """Every Mac with a machine record, earnings or power minutes in start..end, in a stable order."""
    import bloom_accounting_index as IX
    lo, hi = RP.ts_bounds(CF.ACCOUNTING_TZ, start, end)
    ids = [m["id"] for m in settings.get("machines") or []]
    ids += [r[0] for r in db.execute("SELECT DISTINCT " + IX.EARN_MACHINE_SQL + " FROM earnings WHERE ts >= ? AND ts < ?", (lo, hi))]
    ids += [r[0] for r in db.execute("SELECT DISTINCT machine_id FROM power_minutes WHERE ts >= ? AND ts < ?", (lo, hi))]
    return sorted({i for i in ids if i})


def per_machine(db, today, period, settings, start, end, whole):
    """One line per Mac, each computed by build() for that Mac alone, so it equals what picking the Mac shows.

    Costs and income that belong to no single Mac (shared entries, earnings before tracking, a lease on a Mac with no
    record) would make the Mac lines fall short of the whole; they go on one extra line (machine_id None) so the lines
    always add up to the whole period's figures exactly. The line is left out when it would be all zero."""
    import bloom_machine_profiles as MPR
    names = MPR.names(db)
    recs = {m["id"]: m.get("display_name") for m in settings.get("machines") or []}
    rows = []
    for mid in period_machine_ids(db, settings, start, end):
        one = build(db, today, period, mid)
        line = mac_line(one["totals"], one["lease_cents"], one["depreciation_business_cents"], one["net_micro"])
        rows.append({"machine_id": mid, "display_name": names.get(mid) or recs.get(mid) or mid, **line})
    rest = {}
    for k in LINE_KEYS:
        vals = [r[k] for r in rows]
        if k == "depreciation_business_cents":   # a Mac with no cost set stays "not set"; the total counts only what is set
            rest[k] = None if whole[k] is None else whole[k] - sum(v for v in vals if v is not None)
            continue
        rest[k] = None if whole[k] is None or None in vals else whole[k] - sum(vals)
    if any(v != 0 for k, v in rest.items() if k != "power_micro" and v is not None):
        rows.append({"machine_id": None, "display_name": UNASSIGNED_NAME, **rest})
    return rows


def machine_breakdown(settings, entries, start, end):
    """Per-machine fixed costs for start..end from the machine records in settings; [] when none are configured.

    Each row: {"id", "display_name", "ownership", "depreciation_cents", "lease_cents"} (gross cents, None when an owned machine has no basis)."""
    links = settings.get("entry_machine_links")
    rows = []
    for m in FX.with_conventions(settings, entries).get("machines") or []:
        c = FX.machine_fixed_cents(m, entries, links, start, end)
        rows.append({"id": m["id"], "display_name": m.get("display_name", m["id"]), "ownership": m["ownership"],
                     "depreciation_cents": c["depreciation_cents"], "lease_cents": c["lease_cents"]})
    return rows
