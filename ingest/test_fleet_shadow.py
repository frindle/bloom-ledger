"""Shadow mode (bloom_shadow): the record kept for every Mac, the estimate maths with the switch downtime, the same
hysteresis and dwell as real automatic switching, and the promise that shadow never sends a target. All figures and names
here are made up."""
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import bloom_accounting_index as AX
import bloom_accounting_page as PA
import bloom_advice as ADV
import bloom_fleet_control as FC
import bloom_network as NET
import bloom_now_store as NOW_STORE
import bloom_shadow as SH
import server as SV
from server_fixture import web  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "client"))
import bloom_control as C  # noqa: E402
import bloom_now as CL  # noqa: E402

HERE = Path(__file__).resolve().parent
NOW = 1_800_000_000.0                      # on a 15-minute step
ULTRA = "Apple M5 Ultra"
SAME = {"Host": "ledger.test:8787", "Origin": "http://ledger.test:8787", "Content-Type": "application/json"}
# micro-USD a day, chosen so a second is a round number: 10,000, 20,000 and 5,000 micro-USD a second
RATES = {"model-a": 864_000_000, "model-b": 1_728_000_000, "model-c": 432_000_000}
LOCAL = (("model-a", 20.0, None), ("model-b", 20.0, 20.0), ("model-c", 20.0, None))   # only model-b has a measured load time


def net(rates=None, ok=True):
    rates = RATES if rates is None else rates
    return {"ok": ok, "as_of": NOW, "error": None if ok else "Darkbloom's network numbers are more than two hours old.",
            "earnings": {"window": "7d", "chip_window": "24h",
                         "models": {m: {ULTRA: {"median": v, "mean": v, "machines": 50}} for m, v in rates.items()}},
            "capacity": {}, "catalog": {m: {"name": m.title(), "size_gb": 20.0, "min_ram_gb": 32, "active": True} for m in rates}}


def raw_feeds(rates=None):
    """The three Darkbloom answers bloom_network reads, for these rates."""
    rates = RATES if rates is None else rates
    return {"/v1/stats": {"model_earnings": {"as_of": "2027-01-15T08:00:00Z", "window": "7d", "by_chip_window": "24h", "models": [
                {"id": m, "by_chip": [{"chip": ULTRA, "machines": 50, "median_micro_usd_per_machine_day": str(v),
                                       "mean_micro_usd_per_machine_day": str(v)}]} for m, v in rates.items()]}},
            "/v1/models/capacity": {"models": [{"id": m, "can_accept": True, "warm_providers": 9, "routable_providers": 9,
                                                "queued_requests": 0, "active_requests": 1, "queue_limit": 64} for m in rates]},
            "/v1/models/catalog": {"models": [{"id": m, "display_name": m.title(), "total_size_bytes": 20_000_000_000,
                                               "min_ram_gb": 32, "active": True} for m in rates]}}


def load_feeds(db, now=NOW, rates=None):
    feeds = raw_feeds(rates)
    return NET.refresh(db, SV.DB_LOCK, now=now, fetch=lambda url: feeds[url[len(NET.BASE):]])


def snap(serving=("model-a",), busy=False, state_file="ok", local=LOCAL, total=96, control=None, **host):
    rows = []
    for m, need, load in local:
        rows.append(dict({"model": m, "need_gb": need}, **({"load_s": load} if load else {})))
    s = {"darkbloom": {"state": "serving" if busy else "idle", "state_file": state_file, "inference_active": busy,
                       "load_transition_active": False, "serving": list(serving), "models": [], "slots": []},
         "memory": {"total_gb": total}, "host": dict({"chip": ULTRA}, **host), "local_models": rows}
    if control is not None:
        s["control"] = control
    return s


# ---- the record

def test_each_step_records_the_pick_why_the_served_model_and_whether_they_differ():
    st, credit, switches = SH.step(None, snap(), net(), None, NOW)
    r = st["latest"]
    assert (r["at"], r["served"], r["ledger"], r["pick"], r["differ"]) == (NOW, ["model-a"], ["model-a"], ["model-b"], False)
    assert (r["pick_micro_per_day"], r["pick_machines"], r["fits"], r["on_disk"], r["need_gb"]) == (RATES["model-b"], 50, True, True, 20.0)
    assert "Model-B pays M5 Ultra Macs a median $1,728.00 a day (50 Macs in the last 24 hours)" in r["why"]
    assert r["waiting_for"] == "waiting for this Mac's next check" and credit is None and switches == []
    st, credit, switches = SH.step(st, snap(), net(), None, NOW + 60)       # the Mac acts on the target one post later
    r = st["latest"]
    assert (r["served"], r["ledger"], r["pick"], r["differ"], r["waiting_for"]) == (["model-a"], ["model-b"], ["model-b"], True, None)
    assert [(s["side"], s["from"], s["to"]) for s in switches] == [("ledger", ["model-a"], ["model-b"])]
    off = SH.step(st, snap(serving=()), net(), None, NOW + 120)[0]["latest"]
    assert off["up"] is False and off["served"] == [] and off["ledger"] == ["model-b"]


def test_no_network_numbers_means_no_pick_and_no_rate():
    st = SH.step(None, snap(), dict(net(), ok=False, earnings=None, error="not loaded"), None, NOW)[0]
    r = st["latest"]
    assert r["pick"] == [] and r["why"] == "not loaded" and r["served_micro_per_day"] is None and st["pending"] is None
    credit = SH.step(st, snap(), net(), None, NOW + 60)[1]
    assert credit["seconds"] == 60 and credit["rated_s"] == 0 and credit["served_micro"] == 0 and credit["ledger_micro"] == 0


def test_status_posts_are_recorded_for_every_mac_and_run_lengths_are_joined(web):  # noqa: F811
    load_feeds(web.db, now=None)
    for _ in range(3):
        assert web("POST", "/v1/status/now", json.dumps(snap()).encode(), "mac1-token")[0] == 200
    assert web("POST", "/v1/status/now", json.dumps(snap(serving=("model-c",))).encode(), "mac1-token")[0] == 200
    code, ctype, raw = web("GET", "/v1/fleet/shadow")
    d = json.loads(raw)
    assert code == 200 and ctype.startswith("application/json") and d["on"] is True
    assert d["assumed_load_s"] == 60 and d["min_gap_s"] == 1800 and set(d["total"]) == {"24h", "7d", "all"}
    (m,) = d["machines"]
    assert m["machine_id"] == "mac1" and m["started_at"] == d["started_at"] and set(m["windows"]) == {"24h", "7d", "all"}
    assert m["names"] == {"model-b": "Model-B", "model-c": "Model-C"}
    newest, middle, first = m["recent"]
    assert (first["checks"], first["served"], first["pick"], first["ledger"], first["differ"]) == (1, ["model-a"], ["model-b"], ["model-a"], False)
    assert (middle["checks"], middle["served"], middle["ledger"], middle["differ"]) == (2, ["model-a"], ["model-b"], True)
    assert middle["first_at"] < middle["last_at"] and middle["fits"] is True and middle["on_disk"] is True
    assert middle["pick_micro_per_day"] == RATES["model-b"] and middle["pick_machines"] == 50 and "Model-B pays" in middle["why"]
    assert (newest["checks"], newest["served"], newest["ledger"], newest["differ"]) == (1, ["model-c"], ["model-b"], True)
    assert m["latest"]["served"] == ["model-c"] and m["latest"]["at"] == newest["last_at"]
    w = m["windows"]["all"]
    assert (w["ledger_switches"], w["served_switches"], w["assumed_switches"]) == (1, 1, 1)


# ---- the estimate

def run_day(db, mid, posts):
    for off, s in posts:
        SH.record(db, mid, NOW_STORE.sanitize(s), NOW + off)


def books(tmp_path):
    db = sqlite3.connect(str(tmp_path / "shadow.sqlite"))
    AX.create_schema(db)
    load_feeds(db)
    return db


POSTS = [(0, snap()), (60, snap()), (120, snap()), (180, snap()),
         (780, snap()),                                   # ten minutes with no post: not counted
         (840, snap()), (900, snap(state_file="stale")),  # Darkbloom not running: the minute after it is not counted
         (960, snap(serving=("model-c",))), (1020, snap(serving=("model-c",)))]


def test_estimates_count_reported_time_at_the_median_rates_and_charge_each_switch(tmp_path):
    db = books(tmp_path)
    run_day(db, "mac1", POSTS)
    run_day(db, "mac2", [(0, snap(serving=("model-b",))), (60, snap(serving=("model-b",)))])
    earned = [("e1", NOW + 100, 700_000, "job", "up", "mac1"), ("e2", NOW + 200, 50_000, "base", "up", "mac1"),
              ("e3", NOW + 300, 90_000, "sandbox", "up", "mac1"), ("e4", NOW + 400, 300_000, "inference", "mac1", None),
              ("e5", NOW - 5000, 999, "job", "up", "mac1"), ("e6", NOW + 100, 123_000, "job", "up", "mac2")]
    db.executemany("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, completion_tokens, source_machine, owner_machine)"
                   " VALUES (?, ?, ?, ?, 1, ?, ?)", earned)
    d = SH.summary(db, NOW + 1020, ["mac1", "mac2", "mac3"], {"mac1": "Studio One"})
    one, two, three = d["machines"]
    assert (one["name"], two["name"], three["name"], three["windows"], three["latest"]) == ("Studio One", "mac2", "mac3", None, None)
    w = one["windows"]["24h"]
    # six counted minutes. Served: five on model-a and one on model-c. Ledger: one on model-a, then five on model-b.
    assert (w["hours"], w["rated_hours"], w["agree_pct"]) == (0.1, 0.1, 16.7)
    assert (w["ledger_switches"], w["ledger_down_s"], w["ledger_down_micro"]) == (1, 20.0, 400_000)     # measured: 20 s of model-b
    assert (w["served_switches"], w["served_down_s"], w["served_down_micro"]) == (1, 60.0, 300_000)     # assumed: 60 s of model-c
    assert w["assumed_switches"] == 1
    assert w["served_est_micro"] == 5 * 600_000 + 300_000 - 300_000
    assert w["ledger_est_micro"] == 600_000 + 5 * 1_200_000 - 400_000
    assert (w["diff_micro"], w["diff_pct"]) == (3_200_000, 106.7)
    assert (w["actual_micro"], w["actual_estimated"]) == (1_000_000, True)                              # paid jobs only, in the window
    assert one["windows"]["7d"] == w and one["windows"]["all"] == w
    t = d["total"]["24h"]                                                                              # the sum of the lines
    assert (t["hours"], t["agree_pct"]) == (round(420 / 3600, 2), round(100 * 120 / 420, 1))
    assert t["served_est_micro"] == w["served_est_micro"] + 1_200_000 and t["ledger_est_micro"] == w["ledger_est_micro"] + 1_200_000
    assert (t["actual_micro"], t["actual_estimated"], t["ledger_switches"], t["served_switches"]) == (1_123_000, False, 1, 1)
    later = SH.summary(db, NOW + 3 * 86400, ["mac1"])
    gone, kept = later["machines"][0]["windows"]["24h"], later["machines"][0]["windows"]["all"]
    assert (gone["hours"], gone["agree_pct"], gone["served_est_micro"], gone["ledger_switches"], gone["actual_micro"]) == (0, None, None, 0, 0)
    assert kept["ledger_est_micro"] == w["ledger_est_micro"] and later["machines"][0]["windows"]["7d"] == kept
    assert later["started_at"] == NOW and later["network"]["ok"] is False


def test_downtime_is_darkblooms_measurement_or_the_stated_assumption():
    assert SH.load_seconds(snap(), "model-b") == (20.0, "measured")
    assert SH.load_seconds(snap(), "model-a") == (SH.ASSUMED_LOAD_S, "assumed") == (60, "assumed")
    assert SH.load_seconds(snap(local=(("model-b", 20.0, 99999),)), "model-b") == (60, "assumed")
    two = SH.switch_row("served", NOW, ["model-a"], ["model-a", "model-b", "model-c"], snap(), net(), ULTRA, True)
    assert (two["down_s"], two["down_basis"], two["down_micro"]) == (80.0, "assumed", 20 * 20_000 + 60 * 5_000)
    assert SH.switch_row("ledger", NOW, ["model-a"], ["model-b"], snap(), net(), ULTRA, False)["down_micro"] == 0


def test_the_mac_reports_darkblooms_measured_load_times(tmp_path):
    home = tmp_path / "home"
    (home / "bin").mkdir(parents=True)
    (home / "bin" / "darkbloom").write_text("#!/bin/sh\n")
    (home / "bin" / "darkbloom").chmod(0o755)
    (home / "daemon-state.json").write_text(json.dumps({"autopilot_state": {"load_history": [
        {"model_id": "org/model-b", "load_ms": 9000, "measured_at_ms": 1000}, {"model_id": "org/model-b", "load_ms": 20547, "measured_at_ms": 2000},
        {"model_id": "org/model-c", "load_ms": "soon"}, {"model_id": 7, "load_ms": 5}, "junk"]}}))
    listed = {"models": [{"id": "org/model-a", "estimated_memory_gb": 20.04}, {"id": "org/model-b", "estimated_memory_gb": 20.0},
                         {"id": "org/model-c", "estimated_memory_gb": 9}]}
    rows = CL.local_models_part(home, NOW, run=lambda cmd: (0, json.dumps(listed)))
    assert rows == [{"model": "org/model-a", "need_gb": 20.0}, {"model": "org/model-b", "need_gb": 20.0, "load_s": 20.5},
                    {"model": "org/model-c", "need_gb": 9.0}]
    assert CL.load_times(tmp_path / "nowhere") == {}
    kept = NOW_STORE.sanitize({"darkbloom": {"state": "idle"}, "local_models": rows + [{"model": "x", "need_gb": 1, "load_s": 99999},
                                                                                        {"model": "y", "need_gb": 1, "load_s": "9"}]})
    assert kept["local_models"] == rows + [{"model": "x", "need_gb": 1}, {"model": "y", "need_gb": 1}]


# ---- the same rules as real automatic switching

BUSY = {30, 31, 32, 33}
STALE = set(range(40, 46))


def net_at(i):
    """Darkbloom's numbers minute by minute: a better model appears, then a small gain, a stale spell and a near tie."""
    rates = {"small": 1_000_000, "big": 2_000_000, "nodisk": 50_000_000, "toobig": 60_000_000}
    if i >= 3:
        rates["bigger"] = 2_300_000        # 15% more than big: under the minimum gain, never worth a move
    if i >= 5:
        rates["best"] = 3_000_000          # worth a move, but big has been on for 4 minutes
    if i >= 40:
        rates["ultra"] = 9_000_000         # appears while the numbers are stale
    if i >= 66:
        rates["tie"] = 9_500_000           # within the tie band of ultra
    n = net(rates, ok=i not in STALE)
    n["catalog"]["toobig"]["size_gb"] = 90.0
    return n


def mac(serving, i, **host):
    local = tuple((m, 90.0 if m == "toobig" else 20.0, None) for m in ("small", "big", "bigger", "best", "ultra", "tie", "toobig"))
    return snap(serving=serving, busy=i in BUSY, local=local, **host)


def test_shadow_switches_exactly_when_a_real_auto_mac_would(tmp_path):
    """Two Macs, minute by minute. One is opted in, set to auto and run by the real client code. The other is run by
    BloomGauge, which keeps it on `small`; its shadow must follow the first Mac switch for switch."""
    home, client = tmp_path / "home", tmp_path / "client"
    home.mkdir()
    client.mkdir()
    (client / "control.json").write_text('{"auto_switch": true}')
    real, real_switches, shadow_switches, st = ["small"], [], [], None
    for i in range(100):
        now, numbers = NOW + 60 * i, net_at(i)
        # the real Mac's minute: snapshot, act on the remembered target, post, remember the reply's target
        s = mac(real, i)
        ctl = C.step(home, client, s, now=now, run=lambda cmd: 0, binary="/x/darkbloom")
        if ctl["state"] == "switching":
            real = list(ctl["last"]["models"])
            real_switches.append((i, real[0]))
        s["control"] = ctl
        target = ADV.advise(s, None, numbers, "auto", False)[1]
        C.remember_target(home, dict(target, id="t-" + target["models"][0]) if target else None)
        # the shadowed Mac's minute: BloomGauge is choosing, so a real target would never be sent to it
        gauge = mac(["small"], i, bloomgauge=True, bloomgauge_auto=True)
        assert ADV.advise(gauge, None, numbers, "auto", False)[1] is None
        st, _, switches = SH.step(st, gauge, numbers, None, now)
        shadow_switches += [(i, sw["to"][0]) for sw in switches if sw["side"] == "ledger"]
        assert st["sim"] == real, i
        assert st["latest"]["served"] == ["small"] and st["latest"]["differ"] is (real != ["small"])
    # 1: the first target, one post after it was sent. 34: 30 minutes after that, held four more minutes by requests.
    # 64: ultra was first seen fresh at minute 46 and waits out the 30 minutes since minute 34. bigger and tie never win.
    assert real_switches == shadow_switches == [(1, "big"), (34, "best"), (64, "ultra")]


def test_the_guards_and_limits_are_the_macs_own():
    assert (SH.MIN_GAP_S, SH.FIT_FRACTION, SH.MODEL_RE.pattern) == (C.MIN_GAP_S, C.FIT_FRACTION, C.MODEL_RE.pattern)
    assert SH.FIT_FRACTION == ADV.FIT_FRACTION
    for t in ({"models": ["model-b"], "need_gb": 20.0}, {"models": ["bad name"], "need_gb": 1}, {"models": [], "need_gb": 1},
              {"models": ["a", "b", "c", "d", "e"]}, {"models": ["model-b"], "need_gb": True}, {"models": "model-b"}, None):
        mine, theirs = SH.clean_target(t), C.clean_target(dict(t, id="x") if isinstance(t, dict) else t)
        assert mine == (theirs and {"models": theirs["models"], "need_gb": theirs["need_gb"]})
    target = {"models": ["model-b"], "need_gb": 20.0}
    cases = [snap(), snap(state_file="stale"), snap(busy=True), snap(serving=("model-b",)), snap(local=(("model-a", 20.0, None),)),
             snap(total=None), snap(total=24), snap(bloomgauge=True)]
    cases[0]["darkbloom"]["load_transition_active"] = True
    cases.append(snap())
    cases[-1]["darkbloom"]["models"] = [{"model": "model-a", "running": 0, "waiting": 2}]
    cases.append(snap())
    seen = set()
    for s in cases:
        for switched_at in (None, NOW - 1799, NOW - 1800):
            for tgt in (target, dict(target, need_gb=None), dict(target, need_gb=80.0)):
                plain = dict(s, host={"chip": ULTRA})                 # the Mac's own check with BloomGauge out of the picture
                ok, why = C.check(NOW, plain, tgt, {"switches": [] if switched_at is None else [switched_at]},
                                  C.models_on_disk("/nowhere", plain))
                assert SH.blocked(NOW, s, tgt, s["darkbloom"]["serving"], switched_at) == why
                seen.add(why)
    assert seen == {None, "Darkbloom state is not fresh", "a model is loading", "requests in flight", "already serving the target",
                    "model not on disk", "memory fit unknown", "does not fit in memory", "less than 30 minutes since the last switch"}


# ---- shadow never switches anything

def post(web, body):  # noqa: F811
    code, _, raw = web("POST", "/v1/status/now", json.dumps(body).encode(), "mac1-token")
    assert code == 200
    return json.loads(raw)


def test_shadow_never_sends_a_target_or_touches_control(web, tmp_path, monkeypatch):  # noqa: F811
    load_feeds(web.db, now=None)
    home, client = tmp_path / "home", tmp_path / "client"
    home.mkdir()
    client.mkdir()
    ran = []
    for body in (snap(), snap(), snap(bloomgauge=True, bloomgauge_auto=True), snap(control={"enabled": True, "state": "idle"})):
        reply = post(web, body)                                  # not opted in, then opted in but never set to auto
        assert reply == {"ok": True}
        C.remember_target(home, reply.get("target"))             # what the Mac does with the reply
        assert C.step(home, client, body, run=lambda cmd: ran.append(cmd) or 0, binary="/x/darkbloom")["state"] in ("off", "idle")
    m = json.loads(web("GET", "/v1/fleet/shadow")[2])["machines"][0]
    assert m["latest"]["ledger"] == ["model-b"] and m["latest"]["served"] == ["model-a"]      # the dry run did switch
    assert m["windows"]["all"]["ledger_switches"] == 1
    assert ran == [] and not (client / "control.json").exists() and not (home / C.STATE_NAME).exists()
    assert FC.modes(web.db) == {} and web.db.execute("SELECT COUNT(*) FROM fleet_control").fetchone()[0] == 0
    # a Mac that really is on auto gets the real target for the model it serves, whatever its shadow has simulated
    assert web("POST", "/v1/fleet/control", json.dumps({"machine_id": "mac1", "mode": "auto"}).encode(), headers=SAME)[0] == 200
    opted = snap(control={"enabled": True, "state": "idle"})
    with_shadow = post(web, opted)
    assert with_shadow["target"]["models"] == ["model-b"] and set(with_shadow) == {"ok", "target"}
    assert "target" not in post(web, snap(control={"enabled": True, "state": "idle"}, bloomgauge=True, bloomgauge_auto=True))
    checks = web.db.execute("SELECT SUM(checks) FROM shadow_record").fetchone()[0]
    monkeypatch.setenv("BLOOM_SHADOW", "0")                      # off: the reply is the same and nothing more is recorded
    assert post(web, opted) == with_shadow
    assert web.db.execute("SELECT SUM(checks) FROM shadow_record").fetchone()[0] == checks
    assert json.loads(web("GET", "/v1/fleet/shadow")[2])["on"] is False


def test_the_shadow_module_writes_only_its_own_tables():
    src = (HERE / "bloom_shadow.py").read_text()
    written = set(re.findall(r"\b(?:INSERT(?: OR REPLACE)? INTO|UPDATE|DELETE FROM)\s+([a-z_]+)", src))
    assert written == {"shadow_slot", "shadow_switch", "shadow_record", "shadow_state"}
    assert "fleet_control" not in src and "control.json" not in src and "machine_now" not in src


def test_a_shadow_failure_never_fails_a_status_post(web, monkeypatch):  # noqa: F811
    def boom(*a, **k):
        raise RuntimeError("shadow broke")
    monkeypatch.setattr(SH, "record", boom)
    assert post(web, snap()) == {"ok": True}


# ---- the page

def run_home(tmp_path, shadow, steps=()):
    page = tmp_path / "home.html"
    page.write_text(PA.render_page())
    sp = tmp_path / "s.json"
    sp.write_text(json.dumps({"fetch": {"/v1/fleet/shadow": {"status": 200, "body": shadow},
                                        "/v1/status/now": {"status": 200, "body": {"at": NOW, "stale_after_s": 180, "machines": []}}},
                              "steps": list(steps)}))
    res = subprocess.run(["node", str(HERE / "dom_harness.js"), str(page), str(sp)], capture_output=True, text=True, timeout=60,
                         env={**{k: v for k, v in os.environ.items() if k != "NODE_V8_COVERAGE"}, "TZ": "UTC"})
    assert res.returncode == 0 and res.stdout, res.stderr[-600:]
    out = json.loads(res.stdout)
    assert out["errors"] == [], out["errors"]
    return out["dom"]


def find(node, id_):
    if node["id"] == id_:
        return node
    for c in node["children"]:
        hit = find(c, id_)
        if hit:
            return hit
    return None


def table_rows(dom):
    return [[c["text"].strip() for c in tr["children"]] for tr in find(dom, "shadow-rows")["children"]]


def test_home_page_shows_the_comparison_per_mac_and_in_total(tmp_path):
    db = books(tmp_path)
    run_day(db, "mac1", POSTS)
    run_day(db, "mac2", [(0, snap(serving=("model-b",))), (60, snap(serving=("model-b",)))])
    db.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, completion_tokens, source_machine, owner_machine)"
               " VALUES ('e1', ?, 1000000, 'job', 1, 'up', 'mac1')", (NOW + 100,))
    d = SH.summary(db, NOW + 1020, ["mac1", "mac2", "mac3"], {"mac1": "Studio One"})
    html = PA.render_page()
    assert 'id="shadow-h">Shadow vs BloomGauge</h2>' in html and "/v1/fleet/shadow" in html
    assert html.index('id="mach-h"') < html.index('id="shadow-h"') < html.index('id="period"')
    dom = run_home(tmp_path, d)
    heads = [c["text"] for c in find(dom, "shadow-head")["children"][0]["children"]]
    assert heads == ["Mac", "Same model (hours compared)", "Switches: ledger / as served", "Inference earned", "As served (est.)",
                     "Ledger's picks (est.)", "Difference (est.)"]
    one, two, three, total = table_rows(dom)
    assert one == ["Studio One", "16.7% (0.1 h)", "1 / 1", "~$1.00", "$3.00", "$6.20", "+$3.20 (+106.7%)"]
    assert two == ["mac2", "100% (0.02 h)", "0 / 0", "$0.00", "$1.20", "$1.20", "$0.00 (0%)"]
    assert three[:2] == ["mac3", "No status yet"]
    assert total == ["Total", "28.6% (0.12 h)", "1 / 1", "$1.00", "$4.20", "$7.40", "+$3.20 (+76.2%)"]
    assert find(dom, "shadow-rows")["children"][-1]["class"] == "total"
    now_lines = [li["text"] for li in find(dom, "shadow-now")["children"]]
    assert now_lines[0] == ("Studio One: the ledger would be serving Model-B (median $1,728.00 a day); the Mac is serving Model-C"
                            " (median $432.00 a day). The ledger's pick: Model-B (median $1,728.00 a day across 50 Macs with this"
                            " chip, fits in memory, on this Mac's disk).")
    assert now_lines[1].startswith("mac2: both are on Model-B") and now_lines[2] == "mac3: no status yet."
    assert find(dom, "shadow-cap")["text"] == "Shadow has run since 2027-01-15 08:00 UTC. Showing the last 24 hours."
    basis = find(dom, "shadow-basis")["text"]
    assert "estimates" in basis and "60 seconds where it has no measurement" in basis and "once every 30 minutes" in basis
    assert find(dom, "shadow-note")["text"] == ""
    later = SH.summary(db, NOW + 3 * 86400, ["mac1"])                      # the period buttons redraw from the same answer
    dom = run_home(tmp_path, later)
    assert table_rows(dom)[0][1:] == ["n/a", "0 / 0", "$0.00", "n/a", "n/a", "n/a"]
    assert find(dom, "shadow-note")["text"] == "Darkbloom's network numbers are more than two hours old."
    dom = run_home(tmp_path, later, [{"do": "click", "id": "shadow-all"}])
    assert [find(dom, "shadow-" + w)["attrs"]["aria-pressed"] for w in ("24h", "7d", "all")] == ["false", "false", "true"]
    assert table_rows(dom)[0] == ["mac1"] + one[1:] and "Showing the whole time shadow has run." in find(dom, "shadow-cap")["text"]
    empty = SH.summary(sqlite3.connect(":memory:"), NOW, ["mac1"])
    dom = run_home(tmp_path, empty)
    assert find(dom, "shadow-note")["text"] == "Nothing to compare yet. It starts with each Mac's next status report."
    assert table_rows(dom) == [["mac1", "No status yet", "", "", "", "", ""]]
