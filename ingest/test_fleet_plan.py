"""Fleet planning (bloom_fleet_plan): spreading our Macs when piling them on one model earns less, undiluted joins while
demand is waiting, the hysteresis, Macs that never move but still count, unknown supply, and the plan behind the real
target and the status view (bloom_advice). All figures and names here are made up."""
import json

import bloom_advice as ADV
import bloom_fleet_control as FC
import bloom_fleet_plan as FP
import bloom_network as NET
import bloom_now_store as NOW_STORE
import server as SV
from server_fixture import web  # noqa: F401

NOW = 1_800_000_000.0
ULTRA = "Apple M5 Ultra"
M = 1_000_000
MEDIANS = {"old": 1 * M, "x": 3 * M, "y": 2 * M}      # micro-USD a day for one Mac of the chip: x pays the most


def net(warm=None, queued=None, medians=None, active=None, **over):
    """Darkbloom's numbers for three models; `warm` {model: providers}, `queued` {model: requests waiting}."""
    medians = MEDIANS if medians is None else medians
    warm = {"old": 50, "x": 500, "y": 100} if warm is None else warm
    cap = {m: {"warm": w, "queued": (queued or {}).get(m, 0), "active": (active or {}).get(m, 0)} for m, w in warm.items()}
    d = {"ok": True, "as_of": NOW, "error": None,
         "earnings": {"window": "7d", "chip_window": "24h",
                      "models": {m: {ULTRA: {"median": v, "mean": v, "machines": 40}} for m, v in medians.items()}},
         "capacity": cap, "catalog": {m: {"name": m.title(), "size_gb": 20.0, "min_ram_gb": 32, "active": True} for m in medians}}
    d.update(over)
    return d


def cands(n, current, **flags):
    return ADV.candidates(ULTRA, n, 96, None, current) if not flags else [
        dict(c, **flags.get(c["model"], {})) for c in ADV.candidates(ULTRA, n, 96, None, current)]


def mac(mid, current, n, movable=True, **flags):
    return {"machine_id": mid, "chip": ULTRA, "current": list(current), "candidates": cands(n, current, **flags),
            "movable": movable}


def picks(result):
    return {mid: tuple(e["models"]) for mid, e in sorted(result.items())}


def three(n, **kw):
    return [mac(i, ["old"], n, **kw) for i in "abc"]


# ---- herding

def test_when_x_is_small_the_plan_spreads_the_macs_the_per_mac_pick_would_herd():
    n = net(warm={"old": 50, "x": 2, "y": 100})
    alone = [ADV.choose(c, ["old"], n["capacity"])[0]["model"] for c in (m["candidates"] for m in three(n))]
    assert alone == ["x", "x", "x"]                       # one Mac at a time, all three would pile onto x
    got = FP.plan(three(n), n)
    assert picks(got) == {"a": ("x",), "b": ("y",), "c": ("y",)}
    # and that is worth more than the pile: x diluted three ways (2/5 of 3M each) against 1 on x and 2 on y
    piled = 3 * MEDIANS["x"] * 2 / 5
    spread = MEDIANS["x"] * 2 / 3 + 2 * MEDIANS["y"] * 100 / 102
    assert spread > piled * 1.5
    assert got["a"]["rate_micro"] == MEDIANS["x"] * 2 / 3 and got["a"]["peers"] == 0 and got["b"]["peers"] == 1
    assert got["a"]["planned"] == {"x": 1, "y": 2} and got["a"]["fleet_gain_micro"] > 0


def test_when_x_is_large_the_plan_piles_on_because_dilution_is_negligible():
    n = net(warm={"old": 50, "x": 500, "y": 100})
    got = FP.plan(three(n), n)
    assert picks(got) == {"a": ("x",), "b": ("x",), "c": ("x",)}
    assert got["a"]["rate_micro"] == MEDIANS["x"] * 500 / 503 and got["a"]["peers"] == 2


def test_leaving_a_model_pays_the_macs_that_stay_but_never_more_than_double():
    n = net(warm={"old": 4, "x": 500, "y": 100})
    f = FP.factors(n, {"a": ["old"], "b": ["old"], "c": ["old"]}, {"a": ["x"], "b": ["old"], "c": ["old"]})
    assert f["old"] == 4 / 3 and f["x"] == 500 / 501
    f = FP.factors(n, {"a": ["old"], "b": ["old"], "c": ["old"]}, {"a": ["x"], "b": ["x"], "c": ["x"]})
    assert f["old"] == 2.0          # 4 / max(1, 4 - 3) = 4, capped


# ---- unmet demand

def test_queued_requests_let_macs_join_undiluted_up_to_the_unmet_demand():
    # 10 queued, 4 running on 2 warm providers: 5 Macs' worth of waiting work, so three joining x are not diluted
    n = net(warm={"old": 50, "x": 2, "y": 100}, queued={"x": 10}, active={"x": 4})
    assert FP.unmet(n, "x") == 5
    assert picks(FP.plan(three(n), n)) == {"a": ("x",), "b": ("x",), "c": ("x",)}
    # 2 queued: only the first Mac is undiluted, then x is shared and y takes the rest
    n = net(warm={"old": 50, "x": 2, "y": 100}, queued={"x": 2}, active={"x": 4})
    assert FP.unmet(n, "x") == 1
    assert picks(FP.plan(three(n), n)) == {"a": ("x",), "b": ("y",), "c": ("y",)}
    assert FP.factor(n, "x", 1) == 1.0 and FP.factor(n, "x", 3) == 2 / 4     # past it, the excess dilutes


# ---- hysteresis

def test_a_fleet_gain_under_the_minimum_does_not_move_a_mac():
    cur = 10 * M
    for better, moves in ((cur + 10_000, False),         # under MIN_GAIN_MICRO
                          (int(cur * 1.15), False),      # over it, under MIN_GAIN_FRAC of what the Mac earns now
                          (int(cur * 1.30), True)):
        n = net(warm={"old": 500, "x": 500, "y": 500}, medians={"old": cur, "x": better, "y": 1})
        got = FP.plan([mac("a", ["old"], n)], n)
        assert got["a"]["models"] == (["x"] if moves else ["old"])
    # the same on a shared model, where the fleet gain is what counts
    n = net(warm={"old": 500, "x": 500, "y": 500}, medians={"old": cur, "x": int(cur * 1.15), "y": 1})
    assert picks(FP.plan([mac("a", ["old"], n), mac("b", ["old"], n)], n)) == {"a": ("old",), "b": ("old",)}


# ---- Macs that do not move

def test_a_mac_serving_several_models_or_blocked_never_moves_but_still_counts():
    n = net(warm={"old": 50, "x": 2, "y": 100})
    # alone, a movable Mac joins x
    assert picks(FP.plan([mac("a", ["old"], n)], n)) == {"a": ("x",)}
    # with another of ours already on x (blocked: set to off, autopilot ...) joining would dilute it, so it stays
    got = FP.plan([mac("a", ["old"], n), mac("z", ["x"], n, movable=False)], n)
    assert set(got) == {"a"} and got["a"]["models"] == ["y"]       # the Mac that cannot move is not in the plan
    # a Mac on several models is never moved, whatever it could earn, and is priced at its best model
    both = mac("b", ["old", "y"], n)
    got = FP.plan([both, mac("a", ["old"], n)], n)
    assert got["b"]["models"] == ["old", "y"] and got["b"]["fleet_gain_micro"] == 0
    assert got["b"]["rate_micro"] == MEDIANS["y"]


def test_a_mac_that_shares_no_model_with_another_of_ours_gets_the_per_mac_pick():
    n = net(warm={"old": 50, "x": 2, "y": 100})
    for cur in (["old"], ["x"], ["y"], ["gone"], []):
        solo = mac("a", cur, n)
        want, _ = ADV.choose(solo["candidates"], cur, n["capacity"])
        for others in ([], [mac("b", ["elsewhere"], n, movable=False)]):
            got = FP.plan([solo] + others, n)["a"]
            assert got["models"] == [want["model"]], (cur, others)
    # x pays the lone Mac its median, not the share a second Mac would get: no self-dilution
    assert FP.plan([mac("a", ["old"], n)], n)["a"]["rate_micro"] == MEDIANS["x"]


def test_the_plan_never_picks_what_the_per_mac_rules_forbid():
    n = net(warm={"old": 50, "x": 500, "y": 100})
    nope = {"x": {"fits": False}, "y": {"on_disk": False}}
    assert picks(FP.plan([mac("a", ["old"], n, **nope), mac("b", ["old"], n, **nope)], n)) == {"a": ("old",), "b": ("old",)}
    few = {"x": {"machines": 2}}
    assert FP.plan([mac("a", ["old"], n, **few)], n)["a"]["models"] == ["y"]
    n["catalog"]["x"]["active"] = False
    assert FP.plan([mac("a", ["old"], n), mac("b", ["old"], n)], n)["a"]["models"] == ["y"]


def test_the_plan_is_the_same_whatever_order_the_macs_come_in():
    n = net(warm={"old": 50, "x": 2, "y": 100})
    a = FP.plan(three(n), n)
    assert FP.plan(list(reversed(three(n))), n) == a


# ---- supply unknown

def test_supply_falls_back_from_warm_to_routable_to_earnings_and_unknown_means_no_dilution():
    n = net(warm={"old": 50, "x": 7, "y": 100})
    assert FP.supply(n, "x") == 7.0
    n["capacity"]["x"] = {"warm": 0, "routable": 9}
    assert FP.supply(n, "x") == 9.0
    n["capacity"] = {}
    assert FP.supply(n, "x") == 40.0                       # the earnings machines of every chip
    n["earnings"]["models"]["x"]["Apple M4 Max"] = {"median": 1, "mean": 1, "machines": 10}
    assert FP.supply(n, "x") == 50.0
    assert FP.supply(n, "ghost") is None and FP.factor(n, "ghost", 5) == 1.0 and FP.factor(n, "ghost", -5) == 1.0
    # no capacity and nothing known about the model: three Macs on it earn exactly the median each
    n["earnings"]["models"]["x"] = {ULTRA: {"median": 3 * M, "mean": 3 * M, "machines": 0}}
    assert FP.supply(n, "x") is None


# ---- the plan behind the target and the status view

def advice(status_models, n, entry, mode="auto"):
    st = {"darkbloom": {"state": "idle", "serving": list(status_models)}, "memory": {"total_gb": 96},
          "host": {"chip": ULTRA, "bloomgauge_auto": False}, "control": {"enabled": True, "state": "idle"}}
    return ADV.advise(st, None, n, mode, False, entry)


def test_advise_uses_the_plan_pick_and_says_why_when_it_differs():
    n = net(warm={"old": 50, "x": 2, "y": 100})
    plan = FP.plan(three(n), n)
    a, target = advice(["old"], n, plan["b"])                 # b goes to y, where choose() alone said x
    assert a["recommended"] == ["y"] and target["models"] == ["y"] and a["match"] is False
    assert "Spreads the fleet: 1 of our Macs would serve X, so it moves to Y" in a["why"]
    assert a["fleet"] == {"micro_per_day": plan["b"]["rate_micro"], "gain_micro": plan["b"]["fleet_gain_micro"], "peers": 1}
    assert a["gain_micro_per_day"] == MEDIANS["y"] - MEDIANS["old"]       # the per-Mac figures stay the medians
    a, target = advice(["old"], n, plan["a"])                 # a goes to x, as choose() says: no extra sentence
    assert a["recommended"] == ["x"] and "Spreads" not in a["why"] and target["models"] == ["x"]
    # a Mac the plan keeps where it is gets no target although choose() alone would move it
    keep = {"models": ["old"], "fleet_gain_micro": 0, "why": "", "rate_micro": M, "peers": 0, "planned": {"x": 1, "old": 1}}
    a, target = advice(["old"], n, keep)
    assert target is None and a["match"] is True and a["recommended"] == ["old"] and "Spreads the fleet" in a["why"]
    assert "keeps" in a["why"] and ADV.advise({"darkbloom": {"serving": ["old"]}, "memory": {"total_gb": 96},
                                                 "host": {"chip": ULTRA}}, None, n, "auto")[1] is None
    # without a plan entry nothing changes
    a, target = advice(["old"], n, None)
    assert a["recommended"] == ["x"] and a["fleet"] is None


def post(web, mid, serving, mode="auto", **over):  # noqa: F811
    st = {"darkbloom": {"state": "idle", "state_file": "ok", "serving": list(serving)}, "memory": {"total_gb": 96},
          "host": {"chip": ULTRA, "bloomgauge_auto": False}, "control": {"enabled": True, "state": "idle"},
          "local_models": [{"model": m, "need_gb": 20.0} for m in MEDIANS]}
    st.update(over)
    web.db.execute(NOW_STORE.SCHEMA)
    web.db.execute("INSERT OR REPLACE INTO machine_now (machine_id, received_at, snapshot) VALUES (?,?,?)", (mid, NOW, json.dumps(st)))
    web.db.execute(FC.SCHEMA)
    web.db.execute("INSERT OR REPLACE INTO fleet_control VALUES (?,?,?)", (mid, mode, NOW))
    web.db.commit()
    return st


def feeds(web, warm):  # noqa: F811
    raw = {"/v1/stats": {"model_earnings": {"as_of": "2027-01-15T08:00:00Z", "window": "7d", "by_chip_window": "24h", "models": [
        {"id": m, "by_chip": [{"chip": ULTRA, "machines": 40, "median_micro_usd_per_machine_day": str(v),
                               "mean_micro_usd_per_machine_day": str(v)}]} for m, v in MEDIANS.items()]}},
        "/v1/models/capacity": {"models": [{"id": m, "can_accept": True, "warm_providers": warm[m], "routable_providers": warm[m],
                                            "queued_requests": 0, "active_requests": 1, "queue_limit": 64} for m in MEDIANS]},
        "/v1/models/catalog": {"models": [{"id": m, "display_name": m.title(), "total_size_bytes": 20_000_000_000, "min_ram_gb": 32,
                                           "active": True} for m in MEDIANS]}}
    NET.refresh(web.db, SV.DB_LOCK, now=NOW, fetch=lambda url: raw[url[len(NET.BASE):]])


def test_the_real_target_and_the_status_view_plan_the_whole_fleet(web):  # noqa: F811
    feeds(web, {"old": 50, "x": 2, "y": 100})
    sts = {mid: post(web, mid, ["old"]) for mid in ("m1", "m2", "m3")}
    got = {mid: ADV.target(web.db, mid, st, NOW + 1) for mid, st in sts.items()}
    assert [(mid, t and t["models"]) for mid, t in got.items()] == [("m1", ["x"]), ("m2", ["y"]), ("m3", ["y"])]
    view = NOW_STORE.view(web.db, NOW + 1)
    adv = {m["machine_id"]: m["advice"] for m in view["machines"]}
    assert {mid: a["recommended"] for mid, a in adv.items()} == {"m1": ["x"], "m2": ["y"], "m3": ["y"]}
    assert "Spreads the fleet" in adv["m2"]["why"] and adv["m1"]["fleet"]["peers"] == 0
    # a Mac set to off is shown the per-Mac pick, but counts: m2 and m3 off, so only m1 is planned and takes x
    post(web, "m2", ["old"], mode="off")
    post(web, "m3", ["old"], mode="off")
    assert ADV.target(web.db, "m1", sts["m1"], NOW + 1)["models"] == ["x"]
    assert ADV.target(web.db, "m2", sts["m2"], NOW + 1) is None
    # a Mac whose status is stale is not serving and is left out
    web.db.execute("UPDATE machine_now SET received_at = ? WHERE machine_id = 'm3'", (NOW - 1000,))
    post(web, "m2", ["old"], mode="auto")
    assert [ADV.target(web.db, mid, sts[mid], NOW + 1)["models"] for mid in ("m1", "m2")] == [["x"], ["y"]]


def test_a_one_mac_fleet_or_unmovable_neighbours_on_other_models_keep_the_old_per_mac_target(web):  # noqa: F811
    feeds(web, {"old": 50, "x": 2, "y": 100})
    mine = post(web, "m1", ["old"])
    alone = ADV.advise(mine, None, NET.snapshot(web.db, NOW + 1), "auto")[1]
    assert alone["models"] == ["x"]
    assert ADV.target(web.db, "m1", mine, NOW + 1)["models"] == alone["models"]
    # neighbours that serve several models, are blocked or are off, none of them on a model m1 could pick
    post(web, "m2", ["gone-1", "gone-2"])
    post(web, "m3", ["gone-3"], mode="off")
    post(web, "m4", ["gone-4"], darkbloom={"state": "idle", "state_file": "ok", "serving": ["gone-4"],
                                          "autopilot": {"enabled": True, "paused": False}})
    t = ADV.target(web.db, "m1", mine, NOW + 1)
    assert t["models"] == alone["models"] and t["why"] == alone["why"] and t["id"] == ADV.target(web.db, "m1", mine, NOW + 2)["id"]
    a = {m["machine_id"]: m["advice"] for m in NOW_STORE.view(web.db, NOW + 1)["machines"]}["m1"]
    assert a["why"] == ADV.advise(mine, None, NET.snapshot(web.db, NOW + 1), "auto")[0]["why"] and "Spreads" not in a["why"]
