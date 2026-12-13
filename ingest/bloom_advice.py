"""Which Darkbloom model each Mac should serve, and the switch target for a Mac set to `auto`.

Inputs: Darkbloom's public network numbers (bloom_network: what each chip earns on each model, demand, model sizes) and
what the Mac itself reports (chip, memory, the models on its disk, what it serves now). Nothing here talks to a Mac or to
Darkbloom: bloom_now_store adds `advice` to GET /v1/status/now and puts `target` in the reply to a Mac's status post.

The rule, in order:
  1. memory fit is a hard limit (the same share of memory the Mac-side guard uses)
  2. when the Mac says what is on its disk, only those models are recommended
  3. the model with the highest median earnings for this chip wins, if at least MIN_PEERS Macs reported it
  4. models within TIE_FRAC of the top are a tie: the current model wins it, then the one with more requests queued
     (a Mac with a fresh BloomGauge report is ranked by BloomGauge's own numbers instead: see gauge_candidates)
  5. a move must gain at least MIN_GAIN_FRAC and MIN_GAIN_MICRO a day, so near-equal models do not flip back and forth

A Mac that serves more than one model is priced at its best-paid model (serving_rate). The ledger recommends for it but
never switches it: `darkbloom switch` replaces everything the Mac serves, and the target is always one model. The same
goes for a Mac whose Darkbloom autopilot is on, and for one where BloomGauge's Manager is choosing or did not clearly say
it is off (switch_block). Shadow mode (bloom_shadow) uses these same functions.

The fleet: Darkbloom's medians already include our own Macs, so the Mac-by-Mac pick can herd several of them onto one
model and earn less than spreading them. target() and attach() therefore run bloom_fleet_plan.plan() over the latest
status of every Mac the ledger has and, for a Mac the ledger may move, use the plan's pick instead of choose()'s (the plan
keeping a Mac where it is means no target). A Mac that shares no model with another of ours gets exactly choose()'s pick.
The per-Mac numbers stay Darkbloom's medians; `advice.fleet` carries the plan's expected rate for the pick, after sharing.
"""
import hashlib
import json
import re

import bloom_fleet_control as FC
import bloom_network as NET

FIT_FRACTION = 0.75        # keep in step with client/bloom_control.py
MIN_PEERS = 3
TIE_FRAC = 0.10
MIN_GAIN_FRAC = 0.20
MIN_GAIN_MICRO = 20_000
MAX_CANDIDATES = 8
CHIP_RE = re.compile(r"\bM(\d)\s*(Pro|Max|Ultra)?\b", re.I)

# why the ledger leaves a Mac's model alone: the short reason in the Mac's own words (client/bloom_control.py; the tests
# compare the two) and the sentence the page shows
SEVERAL = "serving more than one model"
AUTOPILOT = "Darkbloom autopilot on"
OTHER_MANAGER = "BloomGauge is choosing this Mac's model"
MANAGER_UNKNOWN = "BloomGauge did not say whether it is choosing"
SEVERAL_TEXT = ("This Mac serves more than one model. A switch would replace them all with one, so the ledger leaves it"
                " alone.")
AUTOPILOT_TEXT = ("Darkbloom's own autopilot is choosing this Mac's models. Turn it off or pause it on this Mac"
                  " (darkbloom autopilot pause) to let the ledger switch it.")
BG_ON = ("BloomGauge's Manager is choosing this Mac's model. Turn its automatic mode off on this Mac to let the ledger"
         " switch it.")
BG_UNKNOWN = ("This Mac did not say that BloomGauge's Manager is off (no clear answer from BloomGauge, or the Mac's client"
              " is too old to ask), so the ledger leaves the model alone.")


def chip_of(status, described=None):
    """The chip as Darkbloom names it ("Apple M5 Ultra"): what the Mac reported, else read from its description."""
    host = (status or {}).get("host") if isinstance(status, dict) else None
    c = host.get("chip") if isinstance(host, dict) else None
    if isinstance(c, str) and c.strip():
        return c.strip()
    m = CHIP_RE.search(described or "")
    if not m:
        return None
    return "Apple M" + m.group(1) + (" " + m.group(2).capitalize() if m.group(2) else "")


def short_chip(chip):
    return chip[6:] if isinstance(chip, str) and chip.startswith("Apple ") else (chip or "")


def usd(micro):
    v = (micro or 0) / 1e6
    if v >= 0.095:
        return "${:,.2f}".format(v)
    if v >= 0.0001:
        return "$" + "{:.4f}".format(v).rstrip("0")
    return "under $0.0001"


def local_models(status):
    """{model: memory it needs in GB, or None} for the models on the Mac's disk; None when the Mac did not say."""
    rows = (status or {}).get("local_models")
    out = {r["model"]: r.get("need_gb") for r in rows or [] if isinstance(r, dict) and isinstance(r.get("model"), str)}
    if out:
        return out
    disk = ((status or {}).get("control") or {}).get("on_disk")
    out = {m: None for m in disk or [] if isinstance(m, str)}
    return out or None


def _num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else None


def need_gb(model, local, catalog):
    """Memory the model needs: the Mac's own estimate when it gave one, else the catalog's size."""
    return _num((local or {}).get(model)) or _num(((catalog or {}).get(model) or {}).get("size_gb"))


def fits(model, need, total, catalog):
    """True, False, or None when the Mac's memory or the model's size is not known."""
    total = _num(total)
    if total is None:
        return None
    floor = _num(((catalog or {}).get(model) or {}).get("min_ram_gb"))
    if floor is not None and floor > total:
        return False
    return None if need is None else need <= total * FIT_FRACTION


def serving(status):
    """The models the Mac says it serves now."""
    dbk = (status or {}).get("darkbloom") or {}
    for key in ("serving", "advertised"):
        got = [m for m in dbk.get(key) or [] if isinstance(m, str)] if isinstance(dbk.get(key), list) else []
        if got:
            return got
    return []


def _paid(earn, chip, model):
    """Darkbloom's row for this chip on this model ({median, mean, machines}), or None."""
    want = (chip or "").lower()
    return next((r for c, r in (earn.get(model) or {}).items() if c.lower() == want), None) if want else None


def _best(values):
    got = [v for v in values if v is not None]
    return max(got) if got else None


def serving_rate(net, chip, models):
    """What a Mac of this chip serving `models` is taken to earn, in median micro-USD a machine-day: the best-paid of
    them. choose() weighs a move against the same figure and shadow mode prices both of its sides with it. 0 for no model,
    None when Darkbloom publishes no median for any of them on this chip."""
    earn = (net.get("earnings") or {}).get("models")
    if not isinstance(earn, dict) or not chip:
        return None
    if not models:
        return 0
    return _best((_paid(earn, chip, m) or {}).get("median") for m in models)


def candidates(chip, net, total_gb, local, current):
    """One row per model that pays this chip (plus what the Mac serves now), best paid first."""
    earn = ((net.get("earnings") or {}).get("models")) or {}
    catalog = net.get("catalog") or {}
    out = []
    for model in sorted(set(earn) | set(current)):
        row = _paid(earn, chip, model)
        if model not in current and (row is None or (catalog.get(model) or {}).get("active") is False):
            continue
        need = need_gb(model, local, catalog)
        out.append({"model": model, "micro_per_day": row["median"] if row else None, "machines": row["machines"] if row else 0,
                    "basis": "network", "fits": fits(model, need, total_gb, catalog),
                    "on_disk": None if local is None else model in local, "need_gb": None if need is None else round(need, 1)})
    out.sort(key=lambda c: (c["micro_per_day"] is None, -(c["micro_per_day"] or 0), c["model"]))
    return out


OWN_WARM_H = 2.0           # warm hours on this Mac before its own observed $/warm hour outranks BloomGauge's estimate
TIER_WORDS = {"own": "this Mac", "class": "Macs like yours", "network": "the network"}


def _g(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None


def gauge_models(status):
    """{model: BloomGauge's per-model numbers} from the Mac's gauge report, {} when it sent none."""
    rows = ((status or {}).get("gauge") or {}).get("models")
    return {r["model"]: r for r in rows or [] if isinstance(r, dict) and isinstance(r.get("model"), str)}


def gauge_candidates(status, cands, chip, total_gb, local, current, catalog):
    """`cands` re-ranked by BloomGauge's numbers for this Mac. Each model is priced by, in order: this Mac's own observed
    $/warm hour once it has OWN_WARM_H warm hours; else BloomGauge's expected $/hour with its tier; else the network median
    (the old figure). Only a model in BloomGauge's plan with expected.switchable true can be recommended ("pickable").
    The rows keep the old fields; "src" and "g" say where the number came from."""
    g = gauge_models(status)
    by = {c["model"]: dict(c) for c in cands}
    for model, r in g.items():
        if model not in by:
            need = need_gb(model, local, catalog)
            by[model] = {"model": model, "micro_per_day": None, "machines": 0, "basis": "network",
                         "fits": fits(model, need, total_gb, catalog), "on_disk": None if local is None else model in local,
                         "need_gb": None if need is None else round(need, 1)}
    out = []
    for model, c in by.items():
        r = g.get(model)
        c["src"], c["g"] = "network", None
        c["pickable"] = bool(r and r.get("plan") is True and r.get("switchable") is True)
        if r:
            own, est = _g(r.get("warm_usd_h")), _g(r.get("usd_h"))
            if own is not None and (_g(r.get("warm_h")) or 0) >= OWN_WARM_H:
                c.update(micro_per_day=own * 24e6, machines=MIN_PEERS, basis="bloomgauge", src="own", g=r)
            elif est is not None:
                c.update(micro_per_day=est * 24e6, machines=MIN_PEERS, basis="bloomgauge", src="estimate", g=r)
        out.append(c)
    out.sort(key=lambda c: (c["micro_per_day"] is None, -(c["micro_per_day"] or 0), c["model"]))
    return out


def source_text(c):
    """The sentence naming where a model's figure came from, for a model priced by BloomGauge, else None."""
    r = c.get("g")
    if not r:
        return None
    if c["src"] == "own":
        return "BloomGauge: %s/warm h on this Mac over %.1f h" % (usd((r.get("warm_usd_h") or 0) * 1e6), r.get("warm_h") or 0)
    return "BloomGauge estimate (%s) %s/h" % (TIER_WORDS.get(r.get("tier"), "Macs like yours"), usd((r.get("usd_h") or 0) * 1e6))


def _pressure(model, capacity):
    c = (capacity or {}).get(model) or {}
    return (c.get("queued") or 0) / max(1, c.get("warm") or 0)


def choose(cands, current, capacity):
    """(the candidate to serve or None, the better-paid candidate held back by the minimum gain or None)."""
    ok = [c for c in cands if c["micro_per_day"] is not None and c["machines"] >= MIN_PEERS and c["fits"] is True
          and c["on_disk"] is not False and c.get("pickable", True)]
    if not ok:
        return None, None
    near = [c for c in ok if c["micro_per_day"] >= ok[0]["micro_per_day"] * (1 - TIE_FRAC)]
    best = next((c for c in near if c["model"] in current), None) or max(
        near, key=lambda c: (_pressure(c["model"], capacity), c["micro_per_day"]))
    if best["model"] in current or not current:
        return best, None
    cur = _best(c["micro_per_day"] for c in cands if c["model"] in current)   # the best-paid of what it serves now
    if cur is not None:
        if best["micro_per_day"] - cur < MIN_GAIN_MICRO or best["micro_per_day"] < cur * (1 + MIN_GAIN_FRAC):
            return next(c for c in cands if c["model"] in current and c["micro_per_day"] == cur), best
    return best, None


def autopilot_on(status):
    """True when Darkbloom's own autopilot is choosing this Mac's models: enabled and not paused, by its settings file
    (settings.provider, from provider.toml) or by the daemon's state (darkbloom.autopilot). Either one saying so is
    enough. Keep in step with client/bloom_control.py."""
    prov = ((status or {}).get("settings") or {}).get("provider") or {}
    live = ((status or {}).get("darkbloom") or {}).get("autopilot") or {}
    said = ((prov.get("backend.model_autopilot.enabled"), prov.get("backend.model_autopilot.paused")),
            (live.get("enabled"), live.get("paused")))
    return any(on is True and paused is not True for on, paused in said)


def bloomgauge_block(status):
    """(short reason, sentence) when the ledger must not switch this Mac because BloomGauge may be doing it, or None.
    Only a clear "Manager off" from the Mac (host.bloomgauge_auto is false) lets a switch through."""
    auto = ((status or {}).get("host") or {}).get("bloomgauge_auto")
    if auto is False:
        return None
    return (OTHER_MANAGER, BG_ON) if auto is True else (MANAGER_UNKNOWN, BG_UNKNOWN)


def switch_block(status, bloomgauge=True):
    """(short reason, sentence) for the first standing reason the ledger must leave this Mac's model alone, or None: it
    serves more than one model, Darkbloom's autopilot is on, or BloomGauge's Manager is not known to be off. The real
    target (advise) and shadow mode both ask here; shadow passes bloomgauge=False, because it assumes that Manager off."""
    if len(set(serving(status))) > 1:
        return SEVERAL, SEVERAL_TEXT
    if autopilot_on(status):
        return AUTOPILOT, AUTOPILOT_TEXT
    return bloomgauge_block(status) if bloomgauge else None


PERIODS = {"24h": "in the last 24 hours", "7d": "this week", "30d": "in the last 30 days"}


def period_text(earnings):
    """The period Darkbloom's per-chip medians cover, in words: its by_chip_window, else the feed's window."""
    e = earnings or {}
    return PERIODS.get(e.get("chip_window") or e.get("window"), "lately")


def _eta(match, mode, stale, status, blocked):
    def e(state, text=None):
        return {"state": state, "text": text, "seconds": None}
    if stale:
        return e("offline")
    if match is not False:
        return e("ok")
    if mode != "auto":
        return e("off")
    if blocked:
        return e("blocked", blocked)
    ctl = (status or {}).get("control") or {}
    state, wf = ctl.get("state"), ctl.get("waiting_for")
    if state == "switching":
        return e("switching")
    if state == "blocked":
        return e("blocked", "Can't switch on its own: " + wf + "." if wf else None)
    if state == "waiting" and wf:
        return e("dwell") if wf.startswith("less than 30 minutes") else e("waiting", "Waiting on this Mac: " + wf + ".")
    return e("waiting", "Switches at this Mac's next check, once it is idle.")


def _fleet_pick(cands, current, fleet, best, held):
    """(candidate, held) after the fleet plan: its pick if it names a candidate row, else what choose() said."""
    models = fleet.get("models") or []
    if set(models) == set(current) and current:
        rows = [c for c in cands if c["model"] in current and c["micro_per_day"] is not None]
        return (max(rows, key=lambda c: c["micro_per_day"]), None) if rows else (best, held)
    row = next((c for c in cands if len(models) == 1 and c["model"] == models[0]), None)
    return (row, None) if row else (best, held)


def advise(status, described, net, mode="off", stale=False, fleet=None):
    """(advice, target): the `advice` block for one Mac and, when it should be switched now, {"models", "why", "need_gb"}.
    `fleet` is this Mac's entry from bloom_fleet_plan.plan() (None: choose the Mac's model on its own). With it the pick is
    the plan's: it may be a model other than the best-paid one, and a plan that keeps the Mac where it is gives no target."""
    status = status if isinstance(status, dict) else {}
    current = serving(status)
    chip, local = chip_of(status, described), local_models(status)
    total = (status.get("memory") or {}).get("total_gb")
    catalog = net.get("catalog") or {}
    cands = candidates(chip, net, total, local, current) if net.get("earnings") else []
    names = {c["model"]: (catalog.get(c["model"]) or {}).get("name") or c["model"] for c in cands}
    for m in current:
        names.setdefault(m, (catalog.get(m) or {}).get("name") or m)
    gauged = bool(not stale and gauge_models(status))     # a fresh BloomGauge report: its numbers rank the models
    if gauged and net.get("earnings"):
        cands = gauge_candidates(status, cands, chip, total, local, current, catalog)
        for c in cands:
            names.setdefault(c["model"], (catalog.get(c["model"]) or {}).get("name") or c["model"])
    shown = [c for i, c in enumerate(cands) if i < MAX_CANDIDATES or c["model"] in current]
    out = {"current": current, "recommended": [], "match": None, "names": names, "why": None, "gain_micro_per_day": None,
           "basis": "bloomgauge" if gauged else "network", "candidates": shown, "control": mode, "chip": chip, "fleet": None}

    def done(why, target=None, blocked=None):
        out["why"] = why
        out["eta"] = _eta(out["match"], mode, stale, status, blocked)
        return out, target

    if not net.get("ok"):
        return done(net.get("error") or "Darkbloom's network numbers are not available.")
    if not chip:
        return done("This Mac's chip is not known yet. Update its client, or put the chip (for example \"M4 Max\") in its"
                    " description in Settings.")
    best, held = choose(cands, current, net.get("capacity"))
    alone_pick = best
    if best is not None and fleet:
        best, held = _fleet_pick(cands, current, fleet, best, held)
        out["fleet"] = {"micro_per_day": fleet.get("rate_micro"), "gain_micro": fleet.get("fleet_gain_micro"),
                        "peers": fleet.get("peers")}
    who, span = short_chip(chip) + " Macs", period_text(net.get("earnings"))
    if best is None and gauged:
        return done("No model in BloomGauge's plan that it can switch to fits this Mac%s." % ("" if local is None else " and is on its disk"))
    if best is None:
        return done("No model has earnings from at least %d %s %s that also fits this Mac%s."
                    % (MIN_PEERS, who, span, "" if local is None else " and is on its disk"))

    def pays(c):
        if source_text(c):
            return "%s (%s)" % (names[c["model"]], source_text(c))
        return "%s pays %s a median %s a day (%d Macs %s)" % (names[c["model"]], who, usd(c["micro_per_day"]), c["machines"], span)

    def spread(text):
        """The sentence that says the pick is the fleet plan's, when it is not the one-Mac pick."""
        if not fleet or alone_pick is None or alone_pick["model"] == best["model"]:
            return text
        peers = (fleet.get("planned") or {}).get(alone_pick["model"], 0)
        return "%s Spreads the fleet: %d of our Macs would serve %s, so %s%s." % (
            text, peers, names[alone_pick["model"]], "this Mac keeps " if best["model"] in current else "it moves to ",
            names[best["model"]]) + (" Expected %s a day after sharing." % usd(fleet.get("rate_micro")) if fleet.get("rate_micro") else "")

    if best["model"] in current:
        out["recommended"], out["match"] = list(current), True
        if fleet and alone_pick["model"] != best["model"]:
            return done(spread(pays(best) + "."))
        if held:
            return done("%s. %s pays %s, too little more to be worth a move." % (pays(best), names[held["model"]], usd(held["micro_per_day"])))
        skipped = next((c for c in cands if c["micro_per_day"] is not None and c["micro_per_day"] > best["micro_per_day"]
                        and c["machines"] >= MIN_PEERS and c["fits"] is True and c["on_disk"] is False), None)
        return done(pays(best) + ", the most of the models " + ("on this Mac's disk" if skipped else "that fit this Mac") + "."
                    + (" %s pays %s but is not downloaded here." % (names[skipped["model"]], usd(skipped["micro_per_day"])) if skipped else ""))
    out["recommended"], out["match"] = [best["model"]], False
    paid = [c for c in cands if c["model"] in current and c["micro_per_day"] is not None]
    if paid:
        cur = max(paid, key=lambda c: c["micro_per_day"])
        out["gain_micro_per_day"] = best["micro_per_day"] - cur["micro_per_day"]
        why = "%s. %s pays %s." % (pays(best), names[cur["model"]], usd(cur["micro_per_day"]))
    elif current:
        why = "%s. No %s reported earnings on %s %s." % (pays(best), who, " or ".join(names[m] for m in current), span)
    else:
        why = pays(best) + ". This Mac is not serving a model now."
    why = spread(why)
    block = switch_block(status) if mode == "auto" else None
    target = None
    if mode == "auto" and not stale and not block and best["need_gb"]:
        target = {"models": [best["model"]], "why": why[:200], "need_gb": best["need_gb"]}
    return done(why, target, block[1] if block else None)


def described_for(db, machine_id):
    """The Mac's description from Settings (where the chip is read from when the Mac did not report one), or None."""
    try:
        import bloom_machine_profiles as MPR
        return (MPR.list_profiles(db).get(machine_id) or {}).get("model")
    except Exception:   # noqa: BLE001 - a missing description only means the chip must come from the Mac
        return None


def _stamp(db, skip, now):
    """[(machine_id, status, described, stale)] for every Mac the ledger has a fresh status for, from machine_now."""
    import bloom_now_store as NOW
    db.execute(NOW.SCHEMA)
    names = {}
    try:
        import bloom_machine_profiles as MPR
        names = {m: p.get("model") for m, p in MPR.list_profiles(db).items()}
    except Exception:   # noqa: BLE001 - a missing description only means the chip must come from the Mac
        pass
    out = []
    for mid, at, raw in db.execute("SELECT machine_id, received_at, snapshot FROM machine_now"):
        try:
            st = json.loads(raw)
        except ValueError:
            continue
        if mid not in skip and isinstance(st, dict):
            out.append((mid, st, names.get(mid), now - at > NOW.STALE_S))
    return out


def fleet_mac(machine_id, status, described, net, movable, current=None):
    """One Mac as bloom_fleet_plan.plan() takes it. `current`: the models to treat it as serving (default: what it reports)."""
    current = serving(status) if current is None else list(current)
    chip = chip_of(status, described)
    total = (status.get("memory") or {}).get("total_gb")
    cands = candidates(chip, net, total, local_models(status), current) if chip and net.get("earnings") else []
    return {"machine_id": machine_id, "chip": chip, "current": current, "candidates": cands, "movable": bool(movable and chip)}


def fleet_plan(items, net, modes):
    """The fleet plan for [(machine_id, status, described, stale)], `modes` being FC.modes(db). A Mac is movable when it
    would get a target today: fresh, opted in, set to auto and not switch_block'd. A stale Mac is not serving, so it is left out."""
    import bloom_fleet_plan as FP
    if not net.get("ok") or not net.get("earnings"):
        return {}
    macs = []
    for mid, st, described, stale in items:
        if stale or not isinstance(st, dict):
            continue
        auto = FC.enabled_on_mac(st) and modes.get(mid, "off") == "auto"
        macs.append(fleet_mac(mid, st, described, net, auto and not switch_block(st), None))
    return FP.plan(macs, net)


def target(db, machine_id, status, now, described=None):
    """The `target` for the reply to this Mac's status post, or None. Only for a Mac that opted in and is set to `auto`,
    and only while Darkbloom's numbers are fresh. The pick comes from the fleet plan (the latest status of every other Mac)."""
    if FC.control_for(db, machine_id, status) != "auto":
        return None
    net = NET.snapshot(db, now)
    if not net["ok"]:
        return None
    desc = described_for(db, machine_id) if described is None else described
    items = [(machine_id, status, desc, False)] + _stamp(db, {machine_id}, now)
    entry = fleet_plan(items, net, FC.modes(db)).get(machine_id)
    t = advise(status, desc, net, "auto", False, entry)[1]
    if t:
        t["id"] = hashlib.sha256((machine_id + "|" + "|".join(t["models"])).encode()).hexdigest()[:16]
    return t


def attach(db, now, machines):
    """Add `advice` to each row of GET /v1/status/now and return the top-level `fleet` block."""
    net = NET.snapshot(db, now)
    modes = FC.modes(db)
    plan = fleet_plan([(m["machine_id"], m.get("status"), m.get("chip"), bool(m.get("stale"))) for m in machines], net, modes)
    families = {}
    for m in machines:
        st = m.get("status") if isinstance(m.get("status"), dict) else None
        if st is None:
            m["advice"] = None
            continue
        m["advice"] = advise(st, m.get("chip"), net, FC.control_for(db, m["machine_id"], st), bool(m.get("stale")),
                             plan.get(m["machine_id"]))[0]
        if m["advice"]["chip"]:
            families.setdefault(m["advice"]["chip"], []).append(m["machine_id"])
    return {"network": {"ok": net["ok"], "as_of": net["as_of"], "error": net["error"]},
            "families": [{"chip": c, "machines": ids, "spread": None, "note": None} for c, ids in sorted(families.items())]}
