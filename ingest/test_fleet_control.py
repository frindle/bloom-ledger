"""Automatic model switching: POST /v1/fleet/control (ledger side) and the Mac-side guards in client/bloom_control.py."""
import json
import sys
import time
from pathlib import Path

import bloom_fleet_control as FC
from server_fixture import web  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "client"))
import bloom_control as C  # noqa: E402

NOW = 1_800_000_000.0
SAME = {"Host": "ledger.test:8787", "Origin": "http://ledger.test:8787", "Content-Type": "application/json"}   # a same-origin write from the page


def snap(**over):
    d = {"darkbloom": {"state": "idle", "state_file": "ok", "inference_active": False, "load_transition_active": False,
                       "serving": ["old-model"], "models": [{"model": "old-model", "state": "ready", "running": 0, "waiting": 0}],
                       "slots": [{"model": "old-model"}]},
         "memory": {"total_gb": 128}}
    d["darkbloom"].update(over)
    return d


TARGET = {"id": "t1", "models": ["new-model"], "why": "pays more", "need_gb": 40}


def fixture(tmp_path, enabled=True, target=TARGET):
    home, client = tmp_path / "home", tmp_path / "client"
    home.mkdir(parents=True)
    client.mkdir(parents=True)
    (home / "models" / "new-model").mkdir(parents=True)
    if enabled:
        (client / "control.json").write_text('{"auto_switch": true}')
    if target:
        C.remember_target(home, target)
    return home, client


def run_step(home, client, s=None, rc=0, now=NOW):
    cmds = []
    out = C.step(home, client, s or snap(), now=now, run=lambda c: cmds.append(c) or rc, binary="/x/darkbloom")
    return out, cmds


def test_off_without_control_json_never_runs_anything(tmp_path):
    home, client = fixture(tmp_path, enabled=False)
    out, cmds = run_step(home, client)
    assert out == {"enabled": False, "state": "off"} and cmds == []


def test_switches_with_darkbloom_switch_only(tmp_path):
    home, client = fixture(tmp_path)
    out, cmds = run_step(home, client)
    assert cmds == [["/x/darkbloom", "switch", "--model", "new-model"]]
    assert out["state"] == "switching" and out["last"]["outcome"] == "switched"
    flat = " ".join(cmds[0])
    assert "start" not in cmds[0] and "--force" not in flat and "provider.toml" not in flat


def test_each_guard_blocks(tmp_path):
    cases = {
        "requests in flight": snap(models=[{"model": "old-model", "running": 1, "waiting": 0}]),
        "a model is loading": snap(load_transition_active=True),
        "Darkbloom state is not fresh": snap(state_file="stale"),
    }
    for why, s in cases.items():
        home, client = fixture(tmp_path / why.replace(" ", "_"))
        out, cmds = run_step(home, client, s)
        assert cmds == [] and out["waiting_for"] == why, why
    home, client = fixture(tmp_path / "busy2")
    out, cmds = run_step(home, client, snap(inference_active=True))
    assert cmds == [] and out["waiting_for"] == "requests in flight"


def test_disk_and_memory_guards(tmp_path):
    home, client = fixture(tmp_path / "a", target=dict(TARGET, models=["absent"]))
    out, cmds = run_step(home, client)
    assert cmds == [] and out["state"] == "blocked" and out["waiting_for"] == "model not on disk"
    home, client = fixture(tmp_path / "b", target=dict(TARGET, need_gb=120))
    out, cmds = run_step(home, client)
    assert cmds == [] and out["waiting_for"] == "does not fit in memory"
    home, client = fixture(tmp_path / "c", target=dict(TARGET, need_gb=None))
    assert run_step(home, client)[0]["waiting_for"] == "memory fit unknown"


def test_gap_and_daily_cap(tmp_path):
    home, client = fixture(tmp_path)
    assert run_step(home, client)[1]
    C.remember_target(home, TARGET)
    out, cmds = run_step(home, client, now=NOW + 29 * 60)
    assert cmds == [] and out["waiting_for"] == "less than 30 minutes since the last switch"
    for i in range(1, 6):   # five more switches 31 minutes apart: six in all
        assert run_step(home, client, now=NOW + i * 31 * 60)[1], i
        C.remember_target(home, TARGET)
    out, cmds = run_step(home, client, now=NOW + 6 * 31 * 60)
    assert cmds == [] and out["waiting_for"] == "6 switches already in the last 24 hours"
    assert run_step(home, client, now=NOW + 25 * 3600)[1]   # the window rolls


def test_failure_backs_off_one_hour(tmp_path):
    home, client = fixture(tmp_path)
    out, cmds = run_step(home, client, rc=1)
    assert len(cmds) == 1 and out["last"]["outcome"] == "failed" and out["state"] == "blocked"
    out, cmds = run_step(home, client, now=NOW + 59 * 60)
    assert cmds == [] and out["waiting_for"] == "backing off after a failed switch"
    assert len(run_step(home, client, now=NOW + 61 * 60)[1]) == 1


def test_already_serving_target_and_cleared_target(tmp_path):
    home, client = fixture(tmp_path)
    out, cmds = run_step(home, client, snap(serving=["new-model"]))
    assert cmds == [] and out["waiting_for"] == "already serving the target"
    C.remember_target(home, None)
    out, cmds = run_step(home, client)
    assert cmds == [] and out["target"] == []


def test_bad_targets_are_dropped():
    for bad in (None, {}, {"id": "x", "models": []}, {"id": "x", "models": ["a b; rm"]}, {"id": 5, "models": ["a"]}):
        assert C.clean_target(bad) is None


def test_status_control_block_is_kept_and_unknown_fields_dropped():
    import bloom_now_store as NOW_STORE
    ctl = {"enabled": True, "state": "waiting", "waiting_for": "requests in flight", "target": ["m"],
           "last": {"at": "2026-11-30T21:04:00Z", "outcome": "switched", "models": ["m"], "seconds": 9, "x": 1},
           "on_disk": ["m"], "slots": 2, "secret": "no"}
    got = NOW_STORE.sanitize({"darkbloom": {"state": "idle"}, "control": ctl})["control"]
    assert got["enabled"] is True and got["last"]["outcome"] == "switched" and "secret" not in got and "x" not in got["last"]


def post_now(web, enabled):  # noqa: F811
    body = {"darkbloom": {"state": "idle"}}
    if enabled is not None:
        body["control"] = {"enabled": enabled, "state": "idle"}
    assert web("POST", "/v1/status/now", json.dumps(body).encode(), "mac1-token")[0] == 200


def control(web, mid, mode):  # noqa: F811
    code, _, raw = web("POST", "/v1/fleet/control", json.dumps({"machine_id": mid, "mode": mode}).encode(), headers=SAME)
    return code, json.loads(raw)


def test_route_validates_and_defaults_off(web):  # noqa: F811
    assert web("POST", "/v1/fleet/control", b"nope", headers=SAME)[0] == 400
    assert control(web, "mac1", "maybe")[0] == 400
    assert control(web, "ghost", "off")[0] == 404
    assert FC.modes(web.db) == {}


def test_route_auto_needs_mac_opt_in(web):  # noqa: F811
    code, obj = control(web, "mac1", "auto")          # never reported
    assert code == 409 and obj["advice"]["control"] == "unavailable"
    post_now(web, None)                               # old client: no control block
    assert control(web, "mac1", "auto")[0] == 409
    post_now(web, False)
    assert control(web, "mac1", "auto")[0] == 409
    assert FC.modes(web.db) == {}


def test_route_stores_auto_and_off_when_mac_opted_in(web):  # noqa: F811
    post_now(web, True)
    assert control(web, "mac1", "auto") == (200, {"ok": True, "mode": "auto", "advice": {"control": "auto"}})
    assert FC.modes(web.db) == {"mac1": "auto"}
    assert control(web, "mac1", "off") == (200, {"ok": True, "mode": "off", "advice": {"control": "off"}})
    assert FC.modes(web.db) == {"mac1": "off"}


def test_route_off_is_allowed_for_unavailable_mac_and_reports_it(web):  # noqa: F811
    assert control(web, "mac1", "off") == (200, {"ok": True, "mode": "off", "advice": {"control": "unavailable"}})


def test_route_refuses_cross_origin_writes(web):  # noqa: F811
    code = web("POST", "/v1/fleet/control", b'{"machine_id":"mac1","mode":"off"}', None, {"Origin": "http://evil.example"})[0]
    assert code == 403


def test_control_for_defaults():
    import sqlite3
    db = sqlite3.connect(":memory:")
    assert FC.control_for(db, "m", None) == "unavailable"
    assert FC.control_for(db, "m", {"control": {"enabled": True}}) == "off"
