"""Fixed machine costs in integer cents for a date range: lease expense and depreciation.

Accrual is cumulative by day so periods add up exactly. Bookkeeping estimates, not tax advice."""
import datetime as dt
import bloom_accounting_depr as DP
import bloom_accounting_schedule as SC


def _cum_lease(monthly, months, start, day):
    days = (day - start).days + 1
    if days <= 0:
        return 0
    total = monthly * months
    return min(total, monthly * 12 * days // 365)


def lease_cents(settings, start, end):
    """Lease expense (cents) for the inclusive range start..end, or None when the lease amount, term or start date is not set."""
    monthly, months, begin = (settings.get(k) for k in ("m5_lease_monthly_cents", "m5_lease_months", "m5_lease_start"))
    if monthly is None or months is None or begin is None:
        return None
    b, s, e = (dt.date.fromisoformat(x) for x in (begin, start, end))
    return _cum_lease(monthly, months, b, e) - _cum_lease(monthly, months, b, s - dt.timedelta(days=1))

def entry_business_cents(e):
    """The business-use part of one entry in cents: amount_cents * business_pct // 100 (business_pct missing or None = 100)."""
    pct = e.get("business_pct")
    return e["amount_cents"] * (100 if pct is None else pct) // 100


def depreciation_basis_cents(entries, machine=None):
    """Sum hardware costs from cost entries; None when nothing matches."""
    total = 0
    found = False
    for e in entries:
        if e.get("kind") == "cost" and e.get("category") == "hardware":
            if machine is not None and e.get("machine_id") != machine:
                continue
            total += entry_business_cents(e)
            found = True
    return total if found else None


def owned_depreciation_cents(settings, entries, start, end, machine=None):
    """Depreciation (cents) for owned hardware under `settings` for the range start..end.

    Each hardware entry is its own asset placed in service on the later of its date
    and the setting.
    """
    basis = depreciation_basis_cents(entries, machine)
    in_service = settings.get("m4_in_service_date")
    if basis is None or not in_service:
        return None
    method = settings.get("dep_method")
    life = settings.get("dep_life_months")
    total = 0
    for e in entries:
        if e.get("kind") != "cost" or e.get("category") != "hardware":
            continue
        if machine is not None and e.get("machine_id") != machine:
            continue
        placed = max(e.get("date") or in_service, in_service)
        total += DP.depreciation_cents(method, entry_business_cents(e), placed, life, start, end)
    return total


def machine_basis_cents(machine, entries, links=None):
    """Depreciable basis (cents) of one owned machine record: its live hardware cost entries, else its purchase_cents, else None.

    An entry belongs to the machine when links maps str(entry id) to the machine id, or (no link) its machine_id is the machine id."""
    links = links or {}
    total, found = 0, False
    for e in entries:
        if e.get("kind") == "cost" and e.get("category") == "hardware" and links.get(str(e["id"]), e.get("machine_id")) == machine["id"]:
            total += entry_business_cents(e)
            found = True
    return total if found else machine.get("purchase_cents")


ASSET_KEYS = ("class", "convention", "section179_cents", "bonus_bp", "business_use_bp", "life_months", "salvage_cents",
              "disposed_on", "disposal_price_cents", "manual_schedule_cents", "state")


def machine_asset(machine, basis_cents):
    """The depreciation asset record (bloom_accounting_depr) for an owned machine record with the given basis."""
    return {"basis_cents": basis_cents, "placed_in_service": machine["in_service"],
            "method": machine.get("depreciation_method", "macrs5"), **{k: machine[k] for k in ASSET_KEYS if k in machine}}


def with_conventions(settings, entries):
    """settings with the MACRS convention written on each owned machine record: mid-quarter when over 40% of that year's machine
    cost was placed in service in October-December (it is required then, not a choice), else half-year. A convention saved on the
    record wins, so a report that then takes one record alone still gets the answer the whole list gave.
    shortcut: the 40% test counts machine records only, add other depreciated purchases once they can exist outside a record."""
    links, assets = settings.get("entry_machine_links"), {}
    for m in settings.get("machines") or []:
        basis = machine_basis_cents(m, entries, links) if m.get("ownership") == "owned" else None
        if basis is not None:
            assets[m["id"]] = machine_asset(m, basis)
    if not assets:
        return settings
    required = {y for y in {a["placed_in_service"][:4] for a in assets.values()} if SC.mid_quarter_test(assets.values(), y)["required"]}
    return dict(settings, machines=[
        {"convention": "mid_quarter" if assets[m["id"]]["placed_in_service"][:4] in required else "half_year", **m} if m["id"] in assets else m
        for m in settings["machines"]])


def machine_fixed_cents(machine, entries, links, start, end, default_bp=None, lease_bp=None):
    """Fixed costs (cents) of one machine record for the inclusive range start..end, gross and at business share.

    Returns {"depreciation_cents", "depreciation_business_cents", "lease_cents", "lease_business_cents"}; depreciation is None
    when an owned machine has no basis. default_bp (basis points, None = 10000) is the business share for years the machine
    record gives no business_use_bp. default_bp applies to owned depreciation only; a lease is 100% business (or lease_bp when
    given) unless the record's business_use_bp lists that year."""
    bp = 10000 if default_bp is None else default_bp
    dep = dep_biz = None
    lease = 0
    if machine["ownership"] == "owned":
        basis = machine_basis_cents(machine, entries, links)
        if basis is not None:
            asset = machine_asset(machine, basis)
            dep = DP.asset_depreciation_cents(asset, start, end)
            dep_biz = DP.asset_business_cents(asset, start, end, bp)
        lease_biz = 0
    else:
        b, s, e = (dt.date.fromisoformat(x) for x in (machine["lease_start"], start, end))
        months = machine.get("lease_months") or 1200
        lease = _cum_lease(machine["lease_monthly_cents"], months, b, e) - _cum_lease(machine["lease_monthly_cents"], months, b, s - dt.timedelta(days=1))
        # A leased machine is assumed all business. Documented personal use is recorded on the machine record as
        # business_use_bp[year] (e.g. 9500 after logging 5% personal use) and lowers that year's deductible lease.
        lease_biz = DP.business_cents(lease, (machine.get("business_use_bp") or {}).get(start[:4], 10000 if lease_bp is None else lease_bp))
        dep = dep_biz = 0
    return {"depreciation_cents": dep, "depreciation_business_cents": dep_biz, "lease_cents": lease, "lease_business_cents": lease_biz}


def _hardware_owner(e, links, default_id):
    """The machine a hardware entry belongs to: its link, else its machine_id, else the legacy M4 machine (default_id, may be None)."""
    return links.get(str(e["id"]), e.get("machine_id")) or default_id


def depreciation_by_machine(settings, entries, start, end, profiles=None):
    """Gross depreciation (cents) per owned Mac for start..end, {machine_id: cents or None}; the key None holds hardware that no
    Mac can be named for. Every cost is counted once, under exactly one key, so the values add up to the total.

    Where each Mac's cost and in-service date come from, first match wins:
      1. its machine record in settings["machines"] (its live hardware entries are the basis, else its purchase_cents);
      2. the legacy settings (m4_in_service_date, dep_method, dep_life_months) applied to its hardware entries; hardware with
         no machine at all belongs to the legacy M4 machine (settings m4_machine_id) when that is set;
      3. its Settings profile (acquisition purchased/owned, purchase_cents, in_service), only when no entry names the Mac.
    None means the Mac has no cost or no in-service date anywhere (shown as "not set"). A leased machine record is 0;
    the legacy M5 lease Mac has no key (the caller treats it as 0)."""
    settings = with_conventions(settings, entries)
    links = settings.get("entry_machine_links") or {}
    m4 = settings.get("m4_machine_id")
    hardware = [e for e in entries if e.get("kind") == "cost" and e.get("category") == "hardware"]
    owned_of = {e["id"]: _hardware_owner(e, links, m4) for e in hardware}
    tied = [dict(e, machine_id=owned_of[e["id"]]) for e in hardware]
    records = {m["id"]: m for m in settings.get("machines") or []}
    out = {}
    for mid, m in records.items():   # a record sees the raw entries, as the tax report and the machine list do; a lease gives 0
        out[mid] = machine_fixed_cents(m, hardware, links, start, end)["depreciation_cents"]
    for mid in sorted({o for o in owned_of.values() if o} - set(records)):
        out[mid] = owned_depreciation_cents(settings, tied, start, end, mid)
    if any(o is None for o in owned_of.values()):
        out[None] = owned_depreciation_cents(settings, [e for e in tied if e["machine_id"] is None], start, end)
    for mid, p in sorted((profiles or {}).items()):
        if mid in out or mid in records or p.get("acquisition") not in ("purchased", "owned"):
            continue
        if p.get("purchase_cents") and p.get("in_service"):
            rec = {"id": mid, "ownership": "owned", "in_service": p["in_service"], "purchase_cents": p["purchase_cents"],
                   "depreciation_method": settings.get("dep_method") or "macrs5"}
            if settings.get("dep_life_months"):
                rec["life_months"] = settings["dep_life_months"]
            out[mid] = machine_fixed_cents(rec, [], None, start, end)["depreciation_cents"]
    if m4 and m4 not in out:
        out[m4] = None
    return out
