"""Fleet model plan: which model each Mac the ledger may move should serve, so that all of our Macs together earn the most.

bloom_advice.choose() picks for one Mac from Darkbloom's per-chip medians. Those medians already include our own Macs, and
a model's pay is demand-limited and shared by the providers serving it: piling several of our Macs onto the one model with
the best median can earn less than spreading them. plan() looks at the whole fleet at once. Pure: nothing is read or
written, no clock.

Input: `macs`, one dict per Mac the ledger has a fresh status for:
  machine_id, chip, current (the models it serves; in shadow mode the simulated ones), candidates (bloom_advice.candidates
  rows: model, micro_per_day, machines, fits, on_disk) and movable (True only when the Mac would get a target today: set to
  auto and not switch_block'd; in shadow, every Mac shadow would simulate). `net` is bloom_network.snapshot().
Output: {machine_id: {"models", "fleet_gain_micro", "why", "rate_micro", "peers", "planned"}} for the movable Macs. `models`
is where the Mac should be (its current models when it stays), `fleet_gain_micro` the fleet's gain from moving it (0 when
it stays), `rate_micro` its expected a day there after sharing, `peers` how many of our other Macs the plan puts on the
same model and `planned` {model: our Macs on it} for the whole fleet. Macs that are not movable stay where they are but
still count: they are in the fleet total, so a move that would dilute them is paid for.

Estimate. Supply M_m is the providers serving model m: capacity warm, else routable, else the sum of the earnings
machines over chips; with none of those the dilution is unknown and the factor is 1. Delta_m = our Macs planned on m minus
our Macs on m now. A Mac's expected rate on m is its chip's median on m times f_m = M_m / max(1, M_m + Delta_m), at most
CAP_FACTOR (a model our Macs leave pays the rest more). Unmet demand: with requests queued on m, the first
U_m = ceil(queued / max(1, active / max(1, warm))) Macs we add are not diluted; past U_m only the excess dilutes.
The objective is the sum over our Macs of rate * f (a Mac serving several models is priced at its best-paid one).

Search: start from where the Macs are; repeatedly apply the single-Mac move with the largest fleet gain among moves that
pass the hysteresis of bloom_advice (MIN_GAIN_MICRO and MIN_GAIN_FRAC of that Mac's current contribution); of one Mac's
targets within TIE_FRAC of its best gain the one with more queued requests per warm provider wins, then the larger
gain. A move must gain MIN_GAIN_FRAC (20%) of the Mac's contribution, more than TIE_FRAC (10%), so the current model
always wins a tie. Ties between moves break by (machine_id, model), so the plan is deterministic. At most
MOVES_PER_MAC moves per Mac.

Limits: the medians are a 24 h or 7 d view and the supply a snapshot; the model of dilution (pay shared evenly by the
providers) is an estimate, not a measurement. A Mac whose models no other Mac of ours shares or could choose is decided
by bloom_advice.choose() alone, so a one-Mac fleet behaves exactly as before. Shadow mode (bloom_shadow) shows what the plan
would have done before any Mac is set to auto."""
import math

import bloom_advice as ADV

MIN_PEERS = ADV.MIN_PEERS            # a model needs this many Macs of the chip in Darkbloom's figures, as in choose()
MIN_GAIN_MICRO = ADV.MIN_GAIN_MICRO  # a move must add this much to the fleet a day ...
MIN_GAIN_FRAC = ADV.MIN_GAIN_FRAC    # ... and this share of the moved Mac's current contribution
TIE_FRAC = ADV.TIE_FRAC              # moves of one Mac this close to its best are a tie
CAP_FACTOR = 2.0                     # a model our Macs leave pays the rest at most this many times its median
MOVES_PER_MAC = 4                    # the search stops after this many moves for each Mac in it


def supply(net, model):
    """Providers serving `model` (M_m): warm, else routable, else the earnings machines over chips; None when unknown."""
    cap = (net.get("capacity") or {}).get(model) or {}
    for k in ("warm", "routable"):
        v = cap.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            return float(v)
    chips = ((net.get("earnings") or {}).get("models") or {}).get(model) or {}
    total = sum(r.get("machines") or 0 for r in chips.values() if isinstance(r, dict))
    return float(total) if total > 0 else None


def unmet(net, model):
    """U_m: how many Macs added to `model` find demand waiting (0 when nothing is queued)."""
    cap = (net.get("capacity") or {}).get(model) or {}
    queued = cap.get("queued") or 0
    if queued <= 0:
        return 0
    warm = max(1, cap.get("warm") or 0)
    return math.ceil(queued / max(1.0, (cap.get("active") or 0) / warm))


def factor(net, model, delta):
    """f_m for `delta` more (or fewer, when negative) of our Macs on `model`."""
    m = supply(net, model)
    if m is None:
        return 1.0
    if delta > 0:
        return m / max(1.0, m + max(0, delta - unmet(net, model)))
    return min(CAP_FACTOR, m / max(1.0, m + delta))


def counts(assign):
    out = {}
    for models in assign.values():
        for m in set(models):
            out[m] = out.get(m, 0) + 1
    return out


def factors(net, before, after):
    """{model: f} for the fleet going from `before` to `after` ({machine_id: models}). Shadow mode prices both sides with it."""
    b, a = counts(before), counts(after)
    return {m: factor(net, m, a.get(m, 0) - b.get(m, 0)) for m in set(a) | set(b)}


def priced(median_of, models, f):
    """Best of median * f over `models` (median_of: model -> median or None); 0 for no model, None when no median is known."""
    if not models:
        return 0
    got = [median_of(m) * f.get(m, 1.0) for m in models if median_of(m) is not None]
    return max(got) if got else None


def _eligible(mac, net):
    catalog = net.get("catalog") or {}
    return {c["model"] for c in mac["candidates"]
            if c["micro_per_day"] is not None and c["machines"] >= MIN_PEERS and c["fits"] is True
            and c["on_disk"] is not False and (catalog.get(c["model"]) or {}).get("active") is not False}


def _pressure(net, model):
    c = (net.get("capacity") or {}).get(model) or {}
    return (c.get("queued") or 0) / max(1, c.get("warm") or 0)


def _components(reach):
    """Groups of Macs (by index) that share a model, one they serve or could be moved to."""
    parent = list(range(len(reach)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    seen = {}
    for i, models in enumerate(reach):
        for m in models:
            if m in seen:
                parent[find(i)] = find(seen[m])
            else:
                seen[m] = i
    groups = {}
    for i in range(len(reach)):
        groups.setdefault(find(i), []).append(i)
    return [groups[k] for k in sorted(groups)]


def _single(mac, net):
    """What choose() alone says for a Mac that shares no model with another of ours."""
    cur = mac["current"]
    best, _held = ADV.choose(mac["candidates"], cur, net.get("capacity"))
    base = ADV.serving_rate(net, mac["chip"], cur)
    if best is None or best["model"] in cur:
        return {"models": list(cur), "fleet_gain_micro": 0, "why": "", "rate_micro": base, "peers": 0,
                "planned": {m: 1 for m in cur}}
    gain = best["micro_per_day"] - (base or 0)
    return {"models": [best["model"]], "fleet_gain_micro": gain, "why": "no other Mac of ours shares these models",
            "rate_micro": best["micro_per_day"], "peers": 0, "planned": {best["model"]: 1}}


def _search(macs, net):
    """The greedy search over one group of Macs; returns {machine_id: models} and {machine_id: summed fleet gain}."""
    ids = [m["machine_id"] for m in macs]
    median = {m["machine_id"]: {c["model"]: c["micro_per_day"] for c in m["candidates"]} for m in macs}
    elig = {m["machine_id"]: _eligible(m, net) for m in macs}
    start = {m["machine_id"]: tuple(m["current"]) for m in macs}
    assign, gained = dict(start), {i: 0 for i in ids}
    base_counts = counts(start)

    def rates(a):
        c = counts(a)
        f = {m: factor(net, m, c.get(m, 0) - base_counts.get(m, 0)) for m in set(c) | set(base_counts)}
        return {i: priced(median[i].get, a[i], f) or 0 for i in ids}

    for _ in range(MOVES_PER_MAC * len(macs)):
        before = rates(assign)
        total = sum(before.values())
        found = []
        for mac in sorted(macs, key=lambda m: m["machine_id"]):
            i = mac["machine_id"]
            if not mac["movable"] or len(set(assign[i])) > 1:
                continue
            cur_known = bool(assign[i]) and priced(median[i].get, assign[i], {}) is not None
            options = []
            for t in sorted(elig[i] - set(assign[i])):
                after = rates(dict(assign, **{i: (t,)}))
                gain = sum(after.values()) - total
                if gain <= 0:
                    continue
                if cur_known and (gain < MIN_GAIN_MICRO or gain < before[i] * MIN_GAIN_FRAC):
                    continue
                options.append((gain, t))
            if options:
                top = max(g for g, _ in options)
                near = [(g, t) for g, t in options if g >= top * (1 - TIE_FRAC)]
                g, t = sorted(near, key=lambda o: (-_pressure(net, o[1]), -o[0], o[1]))[0]
                found.append((g, i, t))
        if not found:
            break
        g, i, t = sorted(found, key=lambda o: (-o[0], o[1], o[2]))[0]
        assign[i] = (t,)
        gained[i] += g
    return assign, gained, rates(assign)


def plan(macs, net):
    """{machine_id: {"models", "fleet_gain_micro", "why", "rate_micro", "peers", "planned"}} for every movable Mac."""
    macs = [m for m in macs if isinstance(m, dict) and m.get("machine_id")]
    if not macs or not net.get("earnings"):
        return {}
    macs = sorted(macs, key=lambda m: m["machine_id"])
    reach = [set(m["current"]) | (_eligible(m, net) if m["movable"] else set()) for m in macs]
    out, rest = {}, []
    for comp in _components(reach):
        group = [macs[i] for i in comp]
        if len(group) == 1:
            if group[0]["movable"]:
                out[group[0]["machine_id"]] = _single(group[0], net)
        else:
            rest.extend(group)
    if rest:
        assign, gained, rates = _search(rest, net)
        planned = counts(assign)
        for m in rest:
            i = m["machine_id"]
            if not m["movable"]:
                continue
            to = list(assign[i])
            moved = set(to) != set(m["current"])
            peers = max(0, planned.get(to[0], 1) - 1) if to else 0
            why = ("moving here lifts the fleet by %d micro-USD a day; %d of our other Macs serve it" % (gained[i], peers)
                   if moved else "")
            out[i] = {"models": to, "fleet_gain_micro": gained[i] if moved else 0, "why": why,
                      "rate_micro": rates[i], "peers": peers, "planned": dict(planned)}
    return out
