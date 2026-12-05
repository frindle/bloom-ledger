"""Model advice: recommendations in GET /v1/status/now, the switch target in the status reply (bloom_advice, bloom_network),
and the Mac-side pieces they rely on (chip, models on disk, the BloomGauge guard). All figures and names here are made up."""
import json
import sys
from pathlib import Path

import bloom_advice as ADV
import bloom_network as NET
import bloom_now_store as NOW_STORE
import server as SV
from server_fixture import web  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "client"))
import bloom_control as C  # noqa: E402
import bloom_now as CL  # noqa: E402

NOW = 1_800_000_000.0
SAME = {"Host": "ledger.test:8787", "Origin": "http://ledger.test:8787", "Content-Type": "application/json"}
ULTRA, MAX = "Apple M5 Ultra", "Apple M4 Max"


def row(median, machines):
    return {"median": median, "mean": median, "machines": machines}


def net(**over):
    d = {"ok": True, "as_of": NOW, "error": None,
         "earnings": {"as_of": "2027-01-15T08:00:00Z", "window": "7d", "chip_window": "24h", "models": {
             "big-payer": {ULTRA: row(4_000_000, 100), MAX: row(5_000, 9)},
             "near-tie": {ULTRA: row(3_900_000, 40)},
             "mid-payer": {ULTRA: row(3_400_000, 30)},
             "small-payer": {ULTRA: row(150_000, 20), MAX: row(70_000, 12)},
             "thin": {ULTRA: row(9_000_000, 2)},
             "huge": {ULTRA: row(8_000_000, 50)},
             "retired": {ULTRA: row(7_000_000, 50)}}},
         "capacity": {"big-payer": {"queued": 0, "warm": 90}, "near-tie": {"queued": 0, "warm": 30}},
         "catalog": {"big-payer": {"name": "Big Payer", "size_gb": 20.0, "min_ram_gb": 32, "active": True},
                     "near-tie": {"name": "Near Tie", "size_gb": 22.0, "min_ram_gb": 32, "active": True},
                     "mid-payer": {"name": "Mid Payer", "size_gb": 22.0, "min_ram_gb": 32, "active": True},
                     "small-payer": {"name": "Small Payer", "size_gb": 12.0, "min_ram_gb": 16, "active": True},
                     "thin": {"name": "Thin", "size_gb": 10.0, "min_ram_gb": 16, "active": True},
                     "huge": {"name": "Huge", "size_gb": 90.0, "min_ram_gb": 128, "active": True},
                     "retired": {"name": "Retired", "size_gb": 10.0, "min_ram_gb": 16, "active": False}}}
    d.update(over)
    return d


def status(serving=("small-payer",), chip=ULTRA, total=96, local=None, **host):
    s = {"darkbloom": {"state": "idle", "serving": list(serving)}, "memory": {"total_gb": total},
         "host": dict({"chip": chip, "bloomgauge_auto": False}, **host),     # BloomGauge said its Manager is off
         "control": {"enabled": True, "state": "idle"}}
    if local is not None:
        s["local_models"] = [{"model": m, "need_gb": g} for m, g in local]
    return s


def test_recommends_the_best_paid_model_that_fits():
    a, target = ADV.advise(status(), None, net())
    assert a["current"] == ["small-payer"] and a["recommended"] == ["big-payer"] and a["match"] is False
    assert a["gain_micro_per_day"] == 3_850_000 and a["basis"] == "network" and a["control"] == "off"
    assert "Big Payer pays M5 Ultra Macs a median $4.00 a day (100 Macs in the last 24 hours)" in a["why"] and "$0.15" in a["why"]
    assert a["names"]["big-payer"] == "Big Payer" and a["eta"]["state"] == "off" and target is None
    by = {c["model"]: c for c in a["candidates"]}
    assert by["huge"]["fits"] is False and by["big-payer"]["fits"] is True and by["big-payer"]["on_disk"] is None
    assert "retired" not in by            # no longer offered by the network
    assert a["candidates"][0]["model"] == "thin" and a["recommended"] != ["thin"]   # two Macs is not evidence


def test_the_text_names_the_period_the_per_chip_figures_cover():
    """Darkbloom's per-chip medians cover by_chip_window (24 hours), not the feed's 7-day window."""
    week = dict(net()["earnings"], chip_window=None)
    assert "(100 Macs this week)" in ADV.advise(status(), None, net(earnings=week))[0]["why"]
    assert "(100 Macs lately)" in ADV.advise(status(), None, net(earnings=dict(week, window="odd")))[0]["why"]
    none = ADV.advise(status(serving=("thin",), local=[("thin", 10.0)]), None, net())[0]["why"]
    assert none.startswith("No model has earnings from at least 3 M5 Ultra Macs in the last 24 hours")
    picked = NET.pick_stats(FEEDS["/v1/stats"])
    assert picked["window"] == "7d" and picked["chip_window"] == "24h"


def test_each_chip_gets_its_own_answer():
    a, _ = ADV.advise(status(serving=["big-payer"], chip=None, total=64), "Mac Studio M4 Max 64GB", net())
    assert a["chip"] == MAX and a["recommended"] == ["small-payer"] and a["gain_micro_per_day"] == 65_000
    assert "$0.07" in a["why"] and "$0.005" in a["why"]


def test_chip_is_read_from_the_mac_or_its_description():
    assert ADV.chip_of({"host": {"chip": "Apple M3 Pro"}}, "Mac Studio M5 Ultra") == "Apple M3 Pro"
    assert ADV.chip_of({}, "Mac Studio m5 Ultra 96GB 1TB") == ULTRA
    assert ADV.chip_of(None, "Mac Studio M4 Max 64GB") == MAX
    assert ADV.chip_of({}, "MacBook Air M3, 24 GB") == "Apple M3"
    assert ADV.chip_of({}, "Mac mini in the closet") is None and ADV.chip_of({}, None) is None
    a, _ = ADV.advise(status(chip=None), "the spare one", net())
    assert a["recommended"] == [] and a["match"] is None and "chip is not known" in a["why"]


def test_only_models_on_disk_when_the_mac_lists_them():
    a, _ = ADV.advise(status(local=[("small-payer", 13.5), ("near-tie", 23.0)]), None, net())
    assert a["recommended"] == ["near-tie"]
    by = {c["model"]: c for c in a["candidates"]}
    assert by["big-payer"]["on_disk"] is False and by["near-tie"]["on_disk"] is True and by["near-tie"]["need_gb"] == 23.0
    a, _ = ADV.advise(status(serving=["mid-payer"], local=[("mid-payer", 23.0)]), None, net())
    assert a["match"] is True and a["recommended"] == ["mid-payer"] and "Big Payer pays $4.00 but is not downloaded here" in a["why"]
    assert ADV.advise(status(local=[("small-payer", 13.5), ("big-payer", 80.0)]), None, net())[0]["match"] is True   # 80 GB does not fit in 96


def test_ties_and_small_gains_do_not_move_a_mac():
    a, _ = ADV.advise(status(serving=["near-tie"]), None, net())          # within 10% of the top: stay
    assert a["match"] is True and a["recommended"] == ["near-tie"] and a["eta"]["state"] == "ok"
    a, _ = ADV.advise(status(serving=["mid-payer"]), None, net())         # 18% more is under the 20% a move needs
    assert a["match"] is True and "too little more" in a["why"]
    assert ADV.advise(status(serving=["unlisted"]), None, net())[0]["recommended"] == ["big-payer"]
    wanted = net(capacity={"big-payer": {"queued": 0, "warm": 90}, "near-tie": {"queued": 30, "warm": 3}})
    a, _ = ADV.advise(status(serving=["unlisted"]), None, wanted)         # a tie the Mac is not part of goes to demand
    assert a["recommended"] == ["near-tie"] and "No M5 Ultra Macs reported earnings on unlisted" in a["why"]
    a, _ = ADV.advise(status(serving=["big-payer", "small-payer"]), None, net())   # already serving the best: keep the set
    assert a["match"] is True and a["recommended"] == ["big-payer", "small-payer"]


def test_no_network_numbers_means_no_recommendation_and_no_target():
    a, target = ADV.advise(status(), None, net(ok=False, error="Darkbloom's network numbers are more than two hours old."), "auto")
    assert a["recommended"] == [] and a["match"] is None and target is None and "two hours old" in a["why"]
    a, target = ADV.advise(status(), None, {"ok": False, "error": None, "earnings": None, "capacity": None, "catalog": None}, "auto")
    assert a["candidates"] == [] and target is None and a["why"]


def test_target_only_in_auto_and_never_while_bloomgauge_is_choosing():
    a, target = ADV.advise(status(), None, net(), "auto")
    assert target == {"models": ["big-payer"], "why": a["why"], "need_gb": 20.0} and a["eta"]["state"] == "waiting"
    assert C.clean_target(dict(target, id="abc")) is not None
    for mode in ("off", "unavailable"):
        assert ADV.advise(status(), None, net(), mode)[1] is None
    assert ADV.advise(status(), None, net(), "auto", stale=True)[1] is None
    a, target = ADV.advise(status(bloomgauge=True, bloomgauge_auto=True), None, net(), "auto")
    assert target is None and a["eta"] == {"state": "blocked", "text": ADV.BG_ON, "seconds": None} and a["recommended"] == ["big-payer"]
    # no clear answer is not "off": BloomGauge seen running and silent, not seen running and silent, a client too old to ask
    for host in ({"bloomgauge": True, "bloomgauge_auto": None}, {"bloomgauge": False, "bloomgauge_auto": None}, {"bloomgauge": True}, {}):
        s = status()
        s["host"] = dict({"chip": ULTRA}, **host)
        a, target = ADV.advise(s, None, net(), "auto")
        assert target is None and a["eta"] == {"state": "blocked", "text": ADV.BG_UNKNOWN, "seconds": None}, host
        assert a["recommended"] == ["big-payer"] and ADV.switch_block(s)[0] == ADV.MANAGER_UNKNOWN
        assert ADV.advise(s, None, net(), "off")[0]["eta"]["state"] == "off"         # only a Mac set to auto is told so
    for seen in (True, False):                                                      # "off" is the one answer that lets a switch through
        assert ADV.advise(status(bloomgauge=seen, bloomgauge_auto=False), None, net(), "auto")[1] is not None
    assert ADV.advise(status(total=None), None, net(), "auto")[1] is None           # memory not known: nothing fits
    assert (ADV.OTHER_MANAGER, ADV.MANAGER_UNKNOWN, ADV.SEVERAL, ADV.AUTOPILOT) == (C.OTHER_MANAGER, C.MANAGER_UNKNOWN, C.SEVERAL, C.AUTOPILOT)


def test_a_mac_serving_several_models_gets_advice_but_never_a_target():
    """`darkbloom switch` replaces everything a Mac serves and the target is one model: recommend, never switch."""
    s = status(serving=("small-payer", "unlisted"))
    a, target = ADV.advise(s, None, net(), "auto")
    assert a["recommended"] == ["big-payer"] and a["match"] is False and a["gain_micro_per_day"] == 3_850_000
    assert target is None and a["eta"] == {"state": "blocked", "text": ADV.SEVERAL_TEXT, "seconds": None}
    assert ADV.switch_block(s) == (ADV.SEVERAL, ADV.SEVERAL_TEXT) and ADV.switch_block(s, bloomgauge=False)[0] == "serving more than one model"
    assert ADV.advise(s, None, net(), "off")[0]["eta"]["state"] == "off"
    assert ADV.advise(status(serving=("small-payer", "small-payer")), None, net(), "auto")[1] is not None   # one model named twice
    adv = status(serving=())
    adv["darkbloom"]["advertised"] = ["small-payer", "unlisted"]                  # no serving selection: what it advertises
    assert ADV.advise(adv, None, net(), "auto")[1] is None and ADV.serving(adv) == C.serving(adv) == ["small-payer", "unlisted"]
    # it is priced at its best-paid model, and a move is weighed against that one
    assert ADV.serving_rate(net(), ULTRA, ["small-payer", "mid-payer"]) == 3_400_000
    assert ADV.serving_rate(net(), ULTRA, []) == 0 and ADV.serving_rate(net(), ULTRA, ["unlisted"]) is None
    assert ADV.serving_rate(net(), None, ["small-payer"]) is None and ADV.serving_rate({"earnings": None}, ULTRA, ["small-payer"]) is None
    a, target = ADV.advise(status(serving=("small-payer", "mid-payer")), None, net(), "auto")
    assert a["match"] is True and target is None and "too little more" in a["why"]  # 18% over mid-payer, its best-paid: no move


def test_darkblooms_own_autopilot_is_never_overridden(tmp_path):
    """Autopilot enabled and not paused, by provider.toml or by the daemon's state: recommend, never send a target."""
    def by_settings(enabled, paused):
        return dict(status(), settings={"provider": {"backend.model_autopilot.enabled": enabled, "backend.model_autopilot.paused": paused},
                                        "sandbox": {}})

    def by_state(enabled, paused):
        s = status()
        s["darkbloom"]["autopilot"] = {"enabled": enabled, "paused": paused}
        return s
    go = {"state": "waiting", "text": "Switches at this Mac's next check, once it is idle.", "seconds": None}
    for make in (by_settings, by_state):
        for enabled, paused, on in ((True, False, True), (True, None, True), (True, True, False), (False, False, False), (None, None, False)):
            s = NOW_STORE.sanitize(make(enabled, paused))                         # as the ledger stores it
            assert ADV.autopilot_on(s) is on and C.autopilot_on(s) is on, (make.__name__, enabled, paused)
            a, target = ADV.advise(s, None, net(), "auto")
            assert a["recommended"] == ["big-payer"] and (target is None) is on
            assert a["eta"] == ({"state": "blocked", "text": ADV.AUTOPILOT_TEXT, "seconds": None} if on else go)
    assert ADV.switch_block(by_state(True, False), bloomgauge=False) == (ADV.AUTOPILOT, ADV.AUTOPILOT_TEXT)
    assert "autopilot on" in ADV.AUTOPILOT and "darkbloom autopilot pause" in ADV.AUTOPILOT_TEXT
    both = by_settings(False, False)                                              # either one saying "on" is enough
    both["darkbloom"]["autopilot"] = {"enabled": True, "paused": False}
    assert ADV.autopilot_on(both) and C.autopilot_on(both) and ADV.advise(both, None, net(), "auto")[1] is None
    old = NOW_STORE.sanitize(status())                                            # a client that sends neither: not "on"
    assert old["darkbloom"]["autopilot"] is None and old["settings"] is None and ADV.autopilot_on(old) is False
    two = by_state(True, False)                                                   # several models is the reason given first
    two["darkbloom"]["serving"] = ["small-payer", "mid-payer"]
    assert ADV.switch_block(two)[0] == ADV.SEVERAL
    # the Mac reads the live state from Darkbloom's own state file (bools only)
    (tmp_path / "daemon-state.json").write_text(json.dumps({"written_at": NOW, "autopilot_state": {"enabled": True, "paused": False, "active": True}}))
    assert {k: CL.darkbloom_part(tmp_path, NOW)[0]["autopilot"][k] for k in ("enabled", "paused")} == {"enabled": True, "paused": False}
    (tmp_path / "daemon-state.json").write_text(json.dumps({"written_at": NOW, "autopilot_state": {"enabled": "yes"}}))
    assert {k: CL.darkbloom_part(tmp_path, NOW)[0]["autopilot"][k] for k in ("enabled", "paused")} == {"enabled": None, "paused": None}
    (tmp_path / "daemon-state.json").write_text(json.dumps({"written_at": NOW}))
    assert {k: CL.darkbloom_part(tmp_path, NOW)[0]["autopilot"][k] for k in ("enabled", "paused")} == {"enabled": None, "paused": None}


def test_eta_follows_what_the_mac_reports():
    def eta(**ctl):
        s = status()
        s["control"].update(ctl)
        return ADV.advise(s, None, net(), "auto")[0]["eta"]
    assert eta(state="switching")["state"] == "switching"
    assert eta(state="waiting", waiting_for="requests in flight") == {"state": "waiting", "text": "Waiting on this Mac: requests in flight.", "seconds": None}
    assert eta(state="waiting", waiting_for="less than 30 minutes since the last switch")["state"] == "dwell"
    assert eta(state="blocked", waiting_for="the last switch failed")["text"] == "Can't switch on its own: the last switch failed."
    assert ADV.advise(status(), None, net(), "auto", stale=True)[0]["eta"]["state"] == "offline"


FEEDS = {
    "/v1/stats": {"model_earnings": {"as_of": "2027-01-15T08:00:00Z", "window": "7d", "by_chip_window": "24h", "models": [
        {"id": "big-payer", "by_chip": [{"chip": ULTRA, "machines": 100, "median_micro_usd_per_machine_day": "4000000",
                                        "mean_micro_usd_per_machine_day": "4100000"}]},
        {"id": "small-payer", "by_chip": [{"chip": ULTRA, "machines": 20, "median_micro_usd_per_machine_day": "150000",
                                          "mean_micro_usd_per_machine_day": "160000"}]}]}},
    "/v1/models/capacity": {"models": [{"id": "big-payer", "can_accept": True, "warm_providers": 90, "routable_providers": 95,
                                        "queued_requests": 0, "active_requests": 12, "queue_limit": 64}]},
    "/v1/models/catalog": {"models": [{"id": "big-payer", "display_name": "Big Payer", "total_size_bytes": 20_000_000_000, "min_ram_gb": 32, "active": True},
                                      {"id": "small-payer", "display_name": "Small Payer", "total_size_bytes": 12_000_000_000, "min_ram_gb": 16, "active": True}]},
}


def load_feeds(db, now=None):
    return NET.refresh(db, SV.DB_LOCK, now=now, fetch=lambda url: FEEDS[url[len(NET.BASE):]])


def post_status(web, **over):  # noqa: F811
    body = status(local=[("small-payer", 13.5), ("big-payer", 20.1)])
    body.update(over)
    code, _, raw = web("POST", "/v1/status/now", json.dumps(body).encode(), "mac1-token")
    assert code == 200
    return json.loads(raw)


def now_view(web):  # noqa: F811
    return json.loads(web("GET", "/v1/status/now")[2])


def test_feeds_are_cached_and_refreshed_when_due(web):  # noqa: F811
    assert load_feeds(web.db, NOW) == {"earnings": "ok", "capacity": "ok", "catalog": "ok"}
    assert load_feeds(web.db, NOW + 60) == {}                                   # nothing due yet
    assert load_feeds(web.db, NOW + 130) == {"capacity": "ok"}
    snap = NET.snapshot(web.db, NOW + 130)
    assert snap["ok"] and snap["earnings"]["models"]["big-payer"][ULTRA] == {"median": 4_000_000, "mean": 4_100_000, "machines": 100}
    assert snap["catalog"]["big-payer"] == {"name": "Big Payer", "size_gb": 20.0, "min_ram_gb": 32, "active": True}

    def down(url):
        raise OSError("no route")
    assert NET.refresh(web.db, SV.DB_LOCK, now=NOW + 1000, fetch=down)["earnings"].startswith("OSError")
    assert NET.snapshot(web.db, NOW + 1000)["ok"] is True                      # the last good copy still serves
    old = NET.snapshot(web.db, NOW + 3 * 3600)
    assert old["ok"] is False and "two hours old" in old["error"]


def test_a_failed_fetch_is_not_recorded_as_a_fetch_and_is_retried_soon(web):  # noqa: F811
    import sqlite3

    def down(url):
        raise OSError("no route")

    def row(name):
        return web.db.execute("SELECT fetched_at, ok_at, failed_at, error FROM net_feed WHERE name = ?", (name,)).fetchone()
    # nothing fetched yet and every fetch fails: none is marked fetched, each is tried again after the retry time
    assert set(NET.refresh(web.db, SV.DB_LOCK, now=NOW, fetch=down)) == {"earnings", "capacity", "catalog"}
    assert row("catalog")[:3] == (0, None, NOW) and row("catalog")[3].startswith("OSError")
    assert NET.due(web.db, NOW + 60) == []
    assert NET.due(web.db, NOW + 120) == ["capacity"]                           # its own 2 minutes is shorter than the retry time
    assert NET.due(web.db, NOW + NET.RETRY_S - 1) == ["capacity"] and NET.RETRY_S == 600
    assert NET.due(web.db, NOW + NET.RETRY_S) == ["earnings", "capacity", "catalog"]
    assert NET.snapshot(web.db, NOW + NET.RETRY_S)["ok"] is False
    t1 = NOW + NET.RETRY_S
    assert load_feeds(web.db, t1) == {"earnings": "ok", "capacity": "ok", "catalog": "ok"}
    assert row("catalog") == (t1, t1, None, None)
    # a good copy exists and the next fetch of the 6-hour catalog fails: its time stays, and it is asked again 10 minutes
    # later, not 6 hours later
    t2 = t1 + 6 * 3600
    assert NET.refresh(web.db, SV.DB_LOCK, now=t2, fetch=down, names=["catalog"])["catalog"].startswith("OSError")
    assert row("catalog")[:3] == (t1, t1, t2) and row("catalog")[3].startswith("OSError")
    assert "catalog" not in NET.due(web.db, t2 + NET.RETRY_S - 1) and "catalog" in NET.due(web.db, t2 + NET.RETRY_S)
    assert NET.snapshot(web.db, t2)["catalog"]["big-payer"]["name"] == "Big Payer"           # the last good copy still serves
    t3 = t2 + NET.RETRY_S
    assert load_feeds(web.db, t3)["catalog"] == "ok" and row("catalog") == (t3, t3, None, None)
    assert "catalog" not in NET.due(web.db, t3 + 6 * 3600 - 1) and "catalog" in NET.due(web.db, t3 + 6 * 3600)
    # a table from before the failed_at column gains it
    old = sqlite3.connect(":memory:")
    old.execute("CREATE TABLE net_feed (name TEXT PRIMARY KEY, fetched_at REAL NOT NULL, ok_at REAL, body TEXT, error TEXT)")
    old.execute("INSERT INTO net_feed VALUES ('catalog', ?, ?, '{}', NULL)", (NOW, NOW))
    assert NET.due(old, NOW + 60) == ["earnings", "capacity"]
    assert set(NET.refresh(old, SV.DB_LOCK, now=NOW + 60, fetch=down)) == {"earnings", "capacity"}
    assert NET.due(old, NOW + 61) == [] and NET.snapshot(old, NOW + 61)["catalog"] == {}


def test_status_now_carries_advice_and_fleet(web):  # noqa: F811
    post_status(web)
    d = now_view(web)                                                          # before any network numbers arrived
    assert d["fleet"]["network"]["ok"] is False and d["machines"][0]["advice"]["recommended"] == []
    load_feeds(web.db)
    d = now_view(web)
    a = d["machines"][0]["advice"]
    assert d["fleet"]["network"] == {"ok": True, "as_of": d["fleet"]["network"]["as_of"], "error": None}
    assert d["fleet"]["families"] == [{"chip": ULTRA, "machines": ["mac1"], "spread": None, "note": None}]
    assert a["current"] == ["small-payer"] and a["recommended"] == ["big-payer"] and a["match"] is False
    assert a["control"] == "off" and a["candidates"][0]["on_disk"] is True and a["why"]


def test_status_reply_carries_the_target_only_when_auto(web):  # noqa: F811
    load_feeds(web.db)
    assert "target" not in post_status(web)                                    # opted in on the Mac, still off in the ledger
    code, _, _ = web("POST", "/v1/fleet/control", json.dumps({"machine_id": "mac1", "mode": "auto"}).encode(), headers=SAME)
    assert code == 200
    t = post_status(web)["target"]
    assert t["models"] == ["big-payer"] and t["need_gb"] == 20.1 and len(t["id"]) == 16 and t["why"]
    assert post_status(web)["target"]["id"] == t["id"]                         # the same target keeps its id
    assert C.clean_target(t)["models"] == ["big-payer"]                        # and the Mac accepts it as sent
    assert now_view(web)["machines"][0]["advice"]["eta"]["state"] == "waiting"
    assert "target" not in post_status(web, darkbloom={"state": "serving", "serving": ["big-payer"]})   # already on it
    assert "target" not in post_status(web, control={"enabled": False, "state": "off"})                  # opt-in removed on the Mac
    busy = status(local=[("small-payer", 13.5), ("big-payer", 20.1)], bloomgauge=True, bloomgauge_auto=True)
    assert "target" not in post_status(web, host=busy["host"])
    assert "target" not in post_status(web, host={"chip": ULTRA, "bloomgauge": False})               # BloomGauge was never asked, or did not say
    eta = now_view(web)["machines"][0]["advice"]["eta"]
    assert eta == {"state": "blocked", "text": ADV.BG_UNKNOWN, "seconds": None}
    assert "target" not in post_status(web, settings={"provider": {"backend.model_autopilot.enabled": True}, "sandbox": {}})
    assert now_view(web)["machines"][0]["advice"]["eta"]["text"] == ADV.AUTOPILOT_TEXT
    assert "target" not in post_status(web, darkbloom={"state": "idle", "serving": ["small-payer"], "autopilot": {"enabled": True, "paused": False}})
    assert "target" not in post_status(web, darkbloom={"state": "idle", "serving": ["small-payer", "unlisted"]})   # serving two models
    a = now_view(web)["machines"][0]["advice"]
    assert a["recommended"] == ["big-payer"] and a["eta"]["text"] == ADV.SEVERAL_TEXT
    assert post_status(web)["target"]["id"] == t["id"]                         # none of those turned auto off: it resumes


def test_store_keeps_the_new_fields_and_bounds_them():
    snap = NOW_STORE.sanitize({"darkbloom": {"state": "idle"}, "host": {"chip": ULTRA, "bloomgauge": True, "bloomgauge_auto": False, "x": 1},
                               "local_models": [{"model": "a", "need_gb": 3.5, "path": "/secret"}, {"model": 5}, "junk"]
                               + [{"model": "m%d" % i, "need_gb": "big"} for i in range(200)]})
    assert snap["host"]["chip"] == ULTRA and snap["host"]["bloomgauge_auto"] is False and "x" not in snap["host"]
    assert snap["local_models"][0] == {"model": "a", "need_gb": 3.5} and snap["local_models"][1] == {"model": "m0", "need_gb": None}
    assert len(snap["local_models"]) <= NOW_STORE.MAX_LOCAL_MODELS
    assert NOW_STORE.sanitize({"darkbloom": {"state": "idle"}})["local_models"] == []


# ---- the Mac side

def client_snap(**host):
    return {"darkbloom": {"state": "idle", "state_file": "ok", "inference_active": False, "load_transition_active": False,
                          "serving": ["old-model"], "models": [], "slots": []},
            "memory": {"total_gb": 96}, "host": host, "local_models": [{"model": "org/new-model", "need_gb": 20.1}]}


def client_dirs(tmp_path):
    home, client = tmp_path / "home", tmp_path / "client"
    home.mkdir(parents=True)
    client.mkdir(parents=True)
    (client / "control.json").write_text('{"auto_switch": true}')
    C.remember_target(home, {"id": "t1", "models": ["org/new-model"], "why": "pays more", "need_gb": 20.1})
    return home, client


def run_step(home, client, s):
    cmds = []
    return C.step(home, client, s, now=NOW, run=lambda c: cmds.append(c) or 0, binary="/x/darkbloom"), cmds


def test_mac_finds_models_from_darkbloom_list_not_a_models_folder(tmp_path):
    home, client = client_dirs(tmp_path)                                       # no <home>/models folder at all
    out, cmds = run_step(home, client, client_snap(bloomgauge_auto=False))
    assert cmds == [["/x/darkbloom", "switch", "--model", "org/new-model"]] and out["on_disk"] == ["org/new-model"]
    assert C.models_on_disk(home, {"local_models": []}) == []
    (home / "models" / "folder-model").mkdir(parents=True)
    assert C.models_on_disk(home, {}) == ["folder-model"]                      # older Darkbloom: the folder still counts


def test_mac_never_switches_unless_bloomgauge_said_its_manager_is_off(tmp_path):
    """Only "off" (or nothing listening, which bloom_now reports as False) lets a switch through. Whether a BloomGauge
    process was seen does not matter: the process list can miss a build."""
    cases = (({"bloomgauge": True, "bloomgauge_auto": True}, C.OTHER_MANAGER), ({"bloomgauge": False, "bloomgauge_auto": True}, C.OTHER_MANAGER),
             ({"bloomgauge": True, "bloomgauge_auto": None}, C.MANAGER_UNKNOWN), ({"bloomgauge": False, "bloomgauge_auto": None}, C.MANAGER_UNKNOWN),
             ({"bloomgauge": True}, C.MANAGER_UNKNOWN), ({}, C.MANAGER_UNKNOWN), ({"bloomgauge_auto": "off"}, C.MANAGER_UNKNOWN))
    for i, (host, why) in enumerate(cases):
        home, client = client_dirs(tmp_path / str(i))
        out, cmds = run_step(home, client, client_snap(**host))
        assert cmds == [] and out["state"] == "blocked" and out["waiting_for"] == why, host
        assert ADV.switch_block(client_snap(**host))[0] == why                 # the ledger reads the same answer the same way
    for i, host in enumerate(({"bloomgauge": True, "bloomgauge_auto": False}, {"bloomgauge": False, "bloomgauge_auto": False})):
        home, client = client_dirs(tmp_path / ("ok%d" % i))
        assert len(run_step(home, client, client_snap(**host))[1]) == 1, host
        assert ADV.switch_block(client_snap(**host)) is None


def test_host_part_reports_chip_and_any_bloomgauge_build():
    asked = []

    def run(cmd):
        asked.append(cmd)
        if "pgrep" in cmd[0]:
            return 0, "123"
        return (0, "Apple M5 Ultra") if cmd[-1] == "machdep.cpu.brand_string" else (1, "")
    h = CL.host_part(NOW, run, gauge=lambda: True)
    assert h["chip"] == "Apple M5 Ultra" and h["bloomgauge"] is True and h["bloomgauge_auto"] is True
    pg = next(c for c in asked if "pgrep" in c[0])
    assert "-f" in pg and "-x" not in pg       # by app path: the app's process is not always called BloomGauge
    import re
    assert re.search(pg[-1], "/Applications/BloomGauge Beta.app/Contents/MacOS/BloomDashboardBeta")
    assert re.search(pg[-1], "/Applications/BloomGauge.app/Contents/MacOS/BloomGauge")
    assert not re.search(pg[-1], "/Applications/Other.app/Contents/MacOS/Other")
    for answer in (True, False, None):                                         # no process found: BloomGauge is asked all the same
        quiet = CL.host_part(NOW, lambda cmd: (1, ""), gauge=lambda: answer)
        assert quiet["bloomgauge"] is False and quiet["bloomgauge_auto"] is answer and quiet["chip"] is None
    assert CL.host_part(NOW, run)["bloomgauge_auto"] is None                   # a stand-in run never opens a socket


def test_gauge_answer_is_read_from_its_own_page_only():
    """True: it is choosing. False: it said "off", or nothing is listening. None, which never lets a switch through:
    anything else."""
    import socket
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, HTTPServer
    off = b'{"automatic": {"mode": "off"}, "manager": {"active": false}}'
    pages = {"code": 200, "wait": 0, "body": off}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            time.sleep(pages["wait"])
            try:
                self.send_response(pages["code"])
                self.send_header("Content-Length", str(len(pages["body"])))
                self.end_headers()
                self.wfile.write(pages["body"])
            except OSError:   # the asker gave up waiting
                pass

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d/api/optimizer/control" % srv.server_address[1]
    try:
        for body, want in ((b'{"automatic": {"mode": "on"}, "manager": {"active": true}}', True),
                           (off, False), (b'{"automatic": {"mode": "off"}}', False),
                           (b'{"manager": {"active": true}}', True),
                           (b'{"automatic": {"mode": "off"}, "manager": {"active": true}}', True),      # it is acting: believe that
                           (b'{"automatic": {"mode": "paused"}}', None), (b'{"automatic": {"mode": "OFF"}}', None),
                           (b'{"automatic": "off"}', None), (b'{"manager": {"active": false}}', None),
                           (b'{"something": "else"}', None), (b'[]', None), (b'"off"', None), (b'not json', None), (b'', None)):
            pages["body"] = body
            assert CL.gauge_auto(url) is want, body
        pages["body"] = off
        for code in (500, 404, 401):                                           # an error page, whatever it says
            pages["code"] = code
            assert CL.gauge_auto(url) is None, code
        pages.update(code=200, wait=0.8)                                       # no answer in time
        assert CL.gauge_auto(url, timeout=0.2) is None
        pages["wait"] = 0
        assert CL.gauge_auto(url) is False
    finally:
        srv.shutdown()
        srv.server_close()
    assert CL.gauge_auto(url, timeout=1) is False                              # nothing listening: no BloomGauge, so no Manager
    odd = socket.socket()                                                      # something else on the port, not speaking HTTP
    odd.bind(("127.0.0.1", 0))
    odd.listen(1)

    def garbage():
        conn = odd.accept()[0]
        conn.recv(4096)
        conn.sendall(b"hello, not http\r\n\r\n")
        conn.close()
    threading.Thread(target=garbage, daemon=True).start()
    try:
        assert CL.gauge_auto("http://127.0.0.1:%d/api/optimizer/control" % odd.getsockname()[1], timeout=2) is None
    finally:
        odd.close()
    assert CL.GAUGE_URL.startswith("http://127.0.0.1:")


def test_local_models_come_from_the_cli_and_are_kept(tmp_path):
    (tmp_path / "bin").mkdir()
    exe = tmp_path / "bin" / "darkbloom"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    calls = []

    def run(cmd):
        calls.append(cmd)
        return 0, json.dumps({"models": [{"id": "org/new-model", "estimated_memory_gb": 20.1234, "size_bytes": 1},
                                         {"id": "plain", "estimated_memory_gb": None}, {"nope": 1}]})
    want = [{"model": "org/new-model", "need_gb": 20.1}, {"model": "plain", "need_gb": None}]
    assert CL.local_models_part(tmp_path, NOW, run) == want
    assert calls == [[str(exe), "models", "list", "--json", "--all"]]
    assert CL.local_models_part(tmp_path, NOW + 60, run) == want and len(calls) == 1          # kept, not asked again
    # a Mac serving a model the kept list lacks asks again, but not every minute
    assert CL.local_models_part(tmp_path, NOW + 120, run, serving=["just-loaded"]) == want and len(calls) == 1
    t = NOW + CL.MODELS_RETRY_S
    assert CL.local_models_part(tmp_path, t, run, serving=["just-loaded"]) == want and len(calls) == 2
    assert CL.local_models_part(tmp_path, t + 60, run, fresh=True) == want and len(calls) == 3   # right before a switch: asked now
    # kept for hours, so a normal post does not wait for the CLI
    t += 60
    assert CL.MODELS_KEEP_S >= 6 * 3600 and CL.MODELS_RETRY_S <= 900 and CL.MODELS_TIMEOUT_S <= 15
    assert CL.local_models_part(tmp_path, t + CL.MODELS_KEEP_S - 1, run, serving=["plain"]) == want and len(calls) == 3
    t += CL.MODELS_KEEP_S
    assert CL.local_models_part(tmp_path, t, lambda cmd: (1, "")) == []        # a failed list is empty, not an error
    assert CL.local_models_part(tmp_path, t + CL.MODELS_RETRY_S - 1, run) == [] and len(calls) == 3   # ... and is not asked again at once
    assert CL.local_models_part(tmp_path, t + CL.MODELS_RETRY_S, run) == want and len(calls) == 4
    assert CL.build(tmp_path, t + 2 * CL.MODELS_KEEP_S, lambda cmd: (0, "{}"))["local_models"] == []
