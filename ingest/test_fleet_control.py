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
         "memory": {"total_gb": 128}, "host": {"bloomgauge_auto": False}}   # BloomGauge said its Manager is off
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


def test_a_mac_serving_several_models_is_never_switched(tmp_path):
    """`darkbloom switch` replaces everything the Mac serves, and the target is one model."""
    for i, two in enumerate((snap(serving=["old-model", "other-model"]), snap(serving=[], advertised=["old-model", "other-model"]))):
        home, client = fixture(tmp_path / str(i))
        out, cmds = run_step(home, client, two)
        assert cmds == [] and out["state"] == "blocked" and out["waiting_for"] == C.SEVERAL == "serving more than one model"
    home, client = fixture(tmp_path / "same")                   # the same model named twice is one model
    assert len(run_step(home, client, snap(serving=["old-model", "old-model"]))[1]) == 1


def test_darkblooms_own_autopilot_is_left_alone(tmp_path):
    """Autopilot enabled and not paused, by provider.toml or by the daemon's state: two programs never switch one Mac."""
    def with_settings(enabled, paused):
        return dict(snap(), settings={"provider": {"backend.model_autopilot.enabled": enabled, "backend.model_autopilot.paused": paused}})
    on = [with_settings(True, False), with_settings(True, None), snap(autopilot={"enabled": True, "paused": False}),
          dict(with_settings(False, False), darkbloom=dict(snap()["darkbloom"], autopilot={"enabled": True, "paused": None}))]
    off = [with_settings(False, False), with_settings(True, True), with_settings(None, None), dict(snap(), settings=None),
           snap(autopilot={"enabled": True, "paused": True}), snap(autopilot={"enabled": None, "paused": None}), snap(autopilot=None)]
    for i, s in enumerate(on):
        home, client = fixture(tmp_path / ("on%d" % i))
        out, cmds = run_step(home, client, s)
        assert C.autopilot_on(s) is True and cmds == [], i
        assert out["state"] == "blocked" and out["waiting_for"] == C.AUTOPILOT == "Darkbloom autopilot on"
    for i, s in enumerate(off):
        home, client = fixture(tmp_path / ("off%d" % i))
        assert C.autopilot_on(s) is False and len(run_step(home, client, s)[1]) == 1, i


def test_the_guards_run_again_on_a_fresh_reading_right_before_the_switch(tmp_path):
    """Building a snapshot takes a while: a request that arrived meanwhile must still stop the switch."""
    def step(home, client, again):
        cmds = []
        out = C.step(home, client, snap(), now=NOW, run=lambda c: cmds.append(c) or 0, binary="/x/darkbloom", recheck=again)
        return out, cmds
    home, client = fixture(tmp_path / "busy")
    out, cmds = step(home, client, lambda: snap(inference_active=True))
    assert cmds == [] and (out["state"], out["waiting_for"]) == ("waiting", "requests in flight")
    home, client = fixture(tmp_path / "gauge")
    out, cmds = step(home, client, lambda: dict(snap(), host={"bloomgauge_auto": None}))
    assert cmds == [] and (out["state"], out["waiting_for"]) == ("blocked", C.MANAGER_UNKNOWN)
    home, client = fixture(tmp_path / "gone")                   # the model left the disk since the snapshot
    out, cmds = step(home, client, lambda: dict(snap(), local_models=[{"model": "other-model", "need_gb": 9}]))
    assert cmds == [] and out["waiting_for"] == "model not on disk"

    def broken():
        raise OSError("state file went away")
    home, client = fixture(tmp_path / "broken")
    out, cmds = step(home, client, broken)
    assert cmds == [] and (out["state"], out["waiting_for"]) == ("waiting", C.RECHECK_FAILED)
    assert "last_failed_at" not in (home / C.STATE_NAME).read_text()          # not a failed switch: no back-off
    home, client = fixture(tmp_path / "idle")
    asked = []
    out, cmds = step(home, client, lambda: asked.append(1) or snap())
    assert asked == [1] and len(cmds) == 1 and out["state"] == "switching"


FAKE_DARKBLOOM = """#!/bin/sh
# a stand-in for the darkbloom command: it lists one model and notes any other call next to itself
if [ "$1" = "models" ]; then
  echo '{"models": [{"id": "new-model", "estimated_memory_gb": 40}]}'
  exit 0
fi
echo "$@" >> "$(dirname "$0")/ran"
"""


def test_a_real_run_rechecks_the_state_file_bloomgauge_and_the_disk(tmp_path, monkeypatch):
    """The default wiring, with a stand-in darkbloom script: the state file is read again right before the command."""
    import bloom_now as N
    home, client = fixture(tmp_path)
    (home / "bin").mkdir()
    exe = home / "bin" / "darkbloom"
    exe.write_text(FAKE_DARKBLOOM)
    exe.chmod(0o755)
    answers = [False]
    monkeypatch.setattr(N, "gauge_auto", lambda: answers[0])

    def state(busy):
        (home / "daemon-state.json").write_text(json.dumps({
            "written_at": time.time(), "inference_active": busy, "serving_selection": ["old-model"],
            "capacity": {"total_memory_gb": 128}, "autopilot_state": {"enabled": False, "paused": False}}))
    state(busy=True)
    again = C.fresh(home, snap())
    assert again["darkbloom"]["inference_active"] is True and {k: again["darkbloom"]["autopilot"][k] for k in ("enabled", "paused")} == {"enabled": False, "paused": False}
    assert again["host"]["bloomgauge_auto"] is False and again["memory"]["total_gb"] == 128
    assert again["local_models"] == [{"model": "new-model", "need_gb": 40}]
    out = C.step(home, client, snap(), now=NOW, binary=str(exe))             # the snapshot says idle; the Mac no longer is
    assert out["waiting_for"] == "requests in flight" and not (home / "bin" / "ran").exists()
    state(busy=False)
    answers[0] = None                                                         # BloomGauge stopped answering meanwhile
    out = C.step(home, client, snap(), now=NOW, binary=str(exe))
    assert out["waiting_for"] == C.MANAGER_UNKNOWN and not (home / "bin" / "ran").exists()
    answers[0] = False
    out = C.step(home, client, snap(), now=NOW, binary=str(exe))
    assert out["state"] == "switching" and (home / "bin" / "ran").read_text().split() == ["switch", "--model", "new-model"]


def test_print_only_never_runs_the_command(tmp_path, monkeypatch, capsys):
    """`bloom-now.py --print` shows the snapshot; it must not switch a model on the way."""
    home, client = fixture(tmp_path)
    cmds = []
    out = C.step(home, client, snap(), now=NOW, run=lambda c: cmds.append(c) or 0, binary="/x/darkbloom", dry=True)
    assert cmds == [] and (out["state"], out["waiting_for"]) == ("waiting", C.DRY)
    kept = json.loads((home / C.STATE_NAME).read_text())
    assert kept["switches"] == [] and kept["target"]["models"] == ["new-model"] and "last" not in kept
    import importlib.util
    spec = importlib.util.spec_from_file_location("bloom_now_cli", Path(C.__file__).resolve().parent / "bloom-now.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    asked = []
    monkeypatch.setattr(cli.LG, "home_dir", lambda: home)
    monkeypatch.setattr(cli.N, "build", lambda h: snap())
    monkeypatch.setattr(cli.C, "step", lambda *a, **k: asked.append(k) or {"enabled": True, "state": "waiting"})
    assert cli.main(["--print"]) == 0 and asked == [{"dry": True}]
    assert json.loads(capsys.readouterr().out)["control"]["state"] == "waiting"


def test_disk_and_memory_guards(tmp_path):
    home, client = fixture(tmp_path / "a", target=dict(TARGET, models=["absent"]))
    out, cmds = run_step(home, client)
    assert cmds == [] and out["state"] == "blocked" and out["waiting_for"] == "model not on disk"
    home, client = fixture(tmp_path / "b", target=dict(TARGET, need_gb=120))
    out, cmds = run_step(home, client)
    assert cmds == [] and out["waiting_for"] == "does not fit in memory"
    home, client = fixture(tmp_path / "c", target=dict(TARGET, need_gb=None))
    assert run_step(home, client)[0]["waiting_for"] == "memory fit unknown"


def test_gap_and_no_daily_cap(tmp_path):
    home, client = fixture(tmp_path)
    assert run_step(home, client)[1]
    C.remember_target(home, TARGET)
    out, cmds = run_step(home, client, now=NOW + 29 * 60)
    assert cmds == [] and out["waiting_for"] == "less than 30 minutes since the last switch"
    for i in range(1, 12):   # eleven more switches 31 minutes apart: no daily cap stops them
        assert run_step(home, client, now=NOW + i * 31 * 60)[1], i
        C.remember_target(home, TARGET)
    assert not hasattr(C, "MAX_PER_DAY")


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
