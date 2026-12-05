"""Auto-recover on the Mac (client/bloom_recover.py) and the guards that keep the ledger from fighting Darkbloom Autopilot:
opt-in, phases, the three broken conditions and their hold time, the owner's stop, the back-off ladder and its reset, the shared
restart history, the hold markers both ways, the BloomGauge split, and the Autopilot-owned settings and actions.
Everything runs on fakes: no process is started, no launchctl or darkbloom command runs, nothing outside tmp_path is touched."""
import fcntl
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "client"))
sys.path.insert(0, str(HERE.parent / "lib"))
import bloom_act as A  # noqa: E402
import bloom_actions as AC  # noqa: E402
import bloom_control as C  # noqa: E402
import bloom_recover as RC  # noqa: E402
import bloom_restorable as RB  # noqa: E402
import bloom_restore as R  # noqa: E402
import bloom_sandbox_watch as W  # noqa: E402

NOW = 1_800_000_000.0
BIN = "/opt/fake/darkbloom"


class Rig:
    def __init__(self, tmp_path, on=True):
        self.home = tmp_path / "home"
        self.client = tmp_path / "client"
        self.home.mkdir()
        self.client.mkdir()
        if on:
            (self.client / "control.json").write_text(json.dumps({"auto_recover": True}))
        self.runs = []
        self.code = 0
        self.markers_seen = []
        self.ops_busy = False
        self.lock_held = False
        self.gauge_on = False
        self.agent = (True, True)
        self.alive_pids = {4242}
        self.state(phase="active")

    def state(self, phase="active", age=10, uptime=3600, connected=True, pid=4242, loading=False, outcome="serving", t=NOW):
        d = {"autopilot_phase": phase, "pid": pid, "started_at": t - uptime, "written_at": t - age,
             "coordinator_connection": {"connected": connected}, "load_transition_active": loading,
             "lifecycle": {"outcome": outcome}}
        (self.home / "daemon-state.json").write_text(json.dumps(d))

    def run(self, cmd, timeout):
        self.runs.append((list(cmd), timeout))
        try:
            self.markers_seen.append(json.loads((self.home / W.MARKER_NAME).read_text()))
        except (OSError, ValueError):
            self.markers_seen.append(None)
        return self.code, ""

    def go(self, t, snap=None, **kw):
        """Write the state at time t (keeping what the test set) and take one step."""
        return RC.step(self.home, self.client, snap or {}, now=t, run=self.run, binary=BIN, alive=lambda pid: pid in self.alive_pids,
                       agent=lambda: self.agent, ops=lambda: self.ops_busy, lock=lambda: self.lock_held,
                       gauge=lambda: self.gauge_on, **kw)

    def restarts(self):
        return [r for r in self.runs if r[0] == [BIN, "restart"]]

    def history(self):
        return C._load(self.home).get("restore", {}).get("restarts", [])


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


# ---------------------------------------------------------------- opt-in
def test_off_by_default(tmp_path):
    r = Rig(tmp_path, on=False)
    r.state(connected=False)
    assert RC.enabled(r.client) is False
    assert r.go(NOW) is None and r.go(NOW + 900) is None
    assert r.runs == []


@pytest.mark.parametrize("body", ['{"auto_recover": "true"}', '{"auto_recover": 1}', "{}", "nope", "[]"])
def test_only_a_real_true_switches_it_on(tmp_path, body):
    r = Rig(tmp_path, on=False)
    (r.client / "control.json").write_text(body)
    assert RC.enabled(r.client) is False


# ---------------------------------------------------------------- phases
def broken(r, t=NOW):
    r.state(connected=False, t=t)


@pytest.mark.parametrize("phase,gauge,acts", [
    ("active", False, True), ("active", True, True), ("paused", False, True), ("paused", True, True),
    ("waiting", False, True), ("shadow", False, True), ("waiting", True, False), ("shadow", True, False),
    ("transitioning", False, False), ("recovering", False, False), ("off", False, False), ("surprise", False, False),
])
def test_phases(tmp_path, phase, gauge, acts):
    r = Rig(tmp_path)
    r.gauge_on = gauge
    r.state(phase=phase, connected=False, t=NOW)
    r.go(NOW)
    r.state(phase=phase, connected=False, t=NOW + RC.HOLD_S)
    r.go(NOW + RC.HOLD_S)
    assert len(r.restarts()) == (1 if acts else 0)


def test_gauge_installed_by_snapshot_or_app_bundle(tmp_path):
    assert RC.gauge_installed({"host": {"bloomgauge": True}}, apps=()) is True
    assert RC.gauge_installed({"host": {"bloomgauge_auto": True}}, apps=()) is True
    assert RC.gauge_installed({"host": {"bloomgauge": False}}, apps=()) is False
    (tmp_path / "BloomGauge Beta.app").mkdir()
    assert RC.gauge_installed({}, apps=(str(tmp_path),)) is True
    assert RC.gauge_installed({}, apps=(str(tmp_path / "none"),)) is False


def test_a_mac_not_enrolled_is_left_alone(rig):
    rig.state(phase="off", connected=False)
    assert rig.go(NOW)["state"] == "idle"
    assert rig.go(NOW + 3600)["state"] == "idle"
    assert rig.runs == []


def test_no_state_file_is_left_alone(rig):
    (rig.home / "daemon-state.json").unlink()
    assert rig.go(NOW)["waiting_for"] == "no-state"
    assert rig.runs == []


# ---------------------------------------------------------------- the three broken conditions and the hold
def test_disconnected_held_five_minutes(rig):
    rig.state(connected=False, t=NOW)
    assert rig.go(NOW)["state"] == "watching"
    rig.state(connected=False, t=NOW + 299)
    assert rig.go(NOW + 299)["state"] == "watching" and rig.runs == []
    rig.state(connected=False, t=NOW + 300)
    out = rig.go(NOW + 300)
    assert out["state"] == "restarted" and out["condition"] == "disconnected"
    assert rig.runs == [([BIN, "restart"], RC.RESTART_TIMEOUT_S)]


def test_a_blip_resets_the_hold(rig):
    rig.state(connected=False, t=NOW)
    rig.go(NOW)
    rig.state(connected=True, t=NOW + 200)
    assert rig.go(NOW + 200)["state"] == "healthy"
    rig.state(connected=False, t=NOW + 400)
    rig.go(NOW + 400)
    rig.state(connected=False, t=NOW + 600)
    assert rig.go(NOW + 600)["state"] == "watching" and rig.runs == []


def test_stale_state_while_alive(rig):
    rig.state(age=RC.STATE_STALE_S + 30, t=NOW)
    assert rig.go(NOW)["condition"] == "stalled"
    rig.state(age=RC.STATE_STALE_S + 30 + 300, t=NOW + 300)
    out = rig.go(NOW + 300)
    assert out["state"] == "restarted" and out["condition"] == "stalled"


def test_a_state_just_under_the_limit_is_fine(rig):
    rig.state(age=RC.STATE_STALE_S - 5)
    assert rig.go(NOW)["state"] == "healthy"


def test_not_running_with_agent_loaded_and_enabled(rig):
    rig.alive_pids = set()
    rig.state(age=400, t=NOW)
    assert rig.go(NOW)["condition"] == "not-running"
    assert rig.go(NOW + 299)["state"] == "watching"
    out = rig.go(NOW + 300)
    assert out["state"] == "restarted" and out["condition"] == "not-running"
    assert rig.restarts()


def test_a_missing_pid_counts_as_not_running(rig):
    d = json.loads((rig.home / "daemon-state.json").read_text())
    d.pop("pid")
    (rig.home / "daemon-state.json").write_text(json.dumps(d))
    assert rig.go(NOW)["condition"] == "not-running"


def test_owner_stop_is_never_undone(rig):
    rig.alive_pids = set()
    rig.agent = (True, False)       # darkbloom stop: the launch agent is disabled
    for t in (NOW, NOW + 300, NOW + 3600, NOW + 86400):
        out = rig.go(t)
        assert out["state"] == "stopped" and out["waiting_for"] == "owner-stop"
    assert rig.runs == []


def test_an_agent_that_is_not_loaded_is_not_started(rig):
    rig.alive_pids = set()
    rig.agent = (False, True)
    for t in (NOW, NOW + 300, NOW + 900):
        assert rig.go(t)["state"] == "stopped"
    assert rig.runs == []


def test_a_new_provider_may_still_be_connecting(rig):
    rig.state(connected=False, uptime=RC.START_GRACE_S - 30, t=NOW)
    assert rig.go(NOW)["state"] == "idle"
    rig.state(connected=False, uptime=RC.START_GRACE_S - 30 + 600, t=NOW + 600)
    assert rig.go(NOW + 600)["state"] == "watching"


def test_a_model_load_is_not_a_disconnect(rig):
    rig.state(connected=False, loading=True)
    assert rig.go(NOW)["state"] == "idle"
    rig.state(connected=False, loading=True, t=NOW + 3600)
    assert rig.go(NOW + 3600)["state"] == "idle" and rig.runs == []


def test_unknown_connection_is_not_a_disconnect(rig):
    d = json.loads((rig.home / "daemon-state.json").read_text())
    d["coordinator_connection"] = {}
    (rig.home / "daemon-state.json").write_text(json.dumps(d))
    assert rig.go(NOW)["state"] == "idle"


# ---------------------------------------------------------------- guards
@pytest.mark.parametrize("guard,why", [("ops_busy", "operation"), ("lock_held", "update-lock")])
def test_guards_block_and_reset_the_hold(rig, guard, why):
    broken(rig)
    rig.go(NOW)
    setattr(rig, guard, True)
    rig.state(connected=False, t=NOW + 400)
    assert rig.go(NOW + 400)["waiting_for"] == why
    setattr(rig, guard, False)
    rig.state(connected=False, t=NOW + 500)
    assert rig.go(NOW + 500)["state"] == "watching"          # the hold starts over once the guard lifts
    rig.state(connected=False, t=NOW + 700)
    assert rig.go(NOW + 700)["state"] == "watching" and rig.runs == []
    rig.state(connected=False, t=NOW + 800)
    assert rig.go(NOW + 800)["state"] == "restarted"


@pytest.mark.parametrize("outcome", ["draining", "stopping"])
def test_a_drain_under_way_blocks(rig, outcome):
    rig.state(connected=False, outcome=outcome)
    assert rig.go(NOW)["waiting_for"] == "draining"
    assert rig.runs == []


def test_update_lock_file_is_probed_with_flock(tmp_path):
    home = tmp_path
    assert RC.update_lock_held(home) is False                    # no file: never created
    assert not (home / "recovery").exists()
    (home / "recovery").mkdir()
    lock = home / "recovery" / "update.lock"
    lock.write_text("x")
    assert RC.update_lock_held(home) is False
    fd = open(lock, "w")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert RC.update_lock_held(home) is True
    finally:
        fd.close()
    assert RC.update_lock_held(home) is False


def test_ops_check_uses_pgrep_and_fails_safe():
    seen = []

    def busy(cmd, t):
        seen.append(cmd)
        return 0, ""
    assert RC.ops_running(busy) is True and seen[0][0] == "/usr/bin/pgrep"
    assert RC.ops_running(lambda c, t: (1, "")) is False

    def boom(cmd, t):
        raise OSError("no pgrep")
    assert RC.ops_running(boom) is True                          # cannot tell: do not act


def test_launch_agent_reading():
    def fake(loaded, table):
        def run(cmd, t):
            if cmd[1] == "print":
                return (0 if loaded else 113), ""
            return 0, table
        return run
    assert RC.launch_agent(fake(True, '\t"io.darkbloom.provider" => enabled\n')) == (True, True)
    assert RC.launch_agent(fake(True, '\t"io.darkbloom.provider" => disabled\n')) == (True, False)
    assert RC.launch_agent(fake(True, '\t"io.darkbloom.provider" => true\n')) == (True, False)
    assert RC.launch_agent(fake(False, '\t"other.job" => disabled\n')) == (False, True)


def test_launch_agent_commands_are_read_only_argv_lists():
    cmds = []

    def run(cmd, t):
        cmds.append(cmd)
        return 0, ""
    RC.launch_agent(run)
    assert all(c[0] == "launchctl" and c[1] in ("print", "print-disabled") for c in cmds)


# ---------------------------------------------------------------- hold markers, both ways
def marker(home, owner, until=NOW + 10 ** 5):
    (Path(home) / W.MARKER_NAME).write_text(json.dumps({"until": until, "reason": "x", "owner": owner, "set_at": NOW}))


@pytest.mark.parametrize("owner,why", [("bl-autofix", "hold"), ("autofix", "hold"), ("bl-recover", "own-hold")])
def test_a_live_marker_blocks(rig, owner, why):
    marker(rig.home, owner)
    broken(rig)
    assert rig.go(NOW)["waiting_for"] == why
    rig.state(connected=False, t=NOW + 3600)
    assert rig.go(NOW + 3600)["waiting_for"] == why
    assert rig.runs == []


def test_an_expired_marker_does_not_block(rig):
    marker(rig.home, "bl-autofix", until=NOW - 1)
    broken(rig)
    assert rig.go(NOW)["state"] == "watching"


def test_our_marker_is_up_during_the_restart_and_a_short_one_stays_after(rig):
    broken(rig)
    rig.go(NOW)
    rig.state(connected=False, t=NOW + 300)
    rig.go(NOW + 300)
    during = rig.markers_seen[0]
    assert during["owner"] == "bl-recover" and during["until"] > NOW + 300 + RC.RESTART_TIMEOUT_S
    after = json.loads((rig.home / W.MARKER_NAME).read_text())
    assert after["owner"] == "bl-recover" and after["until"] <= time_ceiling()


def time_ceiling():
    import time
    return time.time() + RC.TAIL_MARKER_S + 5


def test_a_foreign_marker_is_never_cleared_or_shortened(rig):
    broken(rig)
    rig.go(NOW)
    rig.state(connected=False, t=NOW + 300)
    rig.go(NOW + 300)                                            # marker is ours and short now
    marker(rig.home, "bl-autofix", until=NOW + 10 ** 6)
    W.clear_marker(RC._marker(rig.home), RC.OWNER)
    assert json.loads((rig.home / W.MARKER_NAME).read_text())["owner"] == "bl-autofix"


def test_auto_restore_waits_on_our_marker(tmp_path):
    r = Rig(tmp_path)
    (r.client / "control.json").write_text(json.dumps({"auto_restore": True}))
    R.remember_target(r.home, [{"key": "cache.daily_write_gb", "expected": 50}])
    snap = {"darkbloom": {"state_file": "ok", "state": "serving"}, "settings": {"provider": {"cache.daily_write_gb": 10}}}
    import time
    W.set_marker(RC._marker(r.home), 3600, "provider recovery", RC.OWNER, time.time())
    out = R.step(r.home, r.client, snap, now=time.time(), run=r.run, binary=BIN, sandbox_bin="/x/sb")
    assert out["outcome"] == "skipped:hold" and r.runs == []


# ---------------------------------------------------------------- the ladder
def test_ladder_times():
    assert [RC._wait_s(n) for n in (1, 2, 3, 4, 9)] == [900, 1800, 3600, 3600, 3600]


def test_ladder_and_alert_after_the_second_failed_try(rig):
    broken(rig)

    def at(t):
        rig.state(connected=False, t=NOW + t)
        return rig.go(NOW + t)
    at(0)
    assert at(300)["state"] == "restarted" and len(rig.restarts()) == 1          # first try once the hold is up
    assert at(400)["waiting_for"] == "recent-restart"
    assert at(900)["state"] == "watching"
    assert at(1199)["state"] == "watching" and len(rig.restarts()) == 1
    out = at(1200)                                                               # 15 min after try 1, and held 5 min again
    assert out["state"] == "restarted" and len(rig.restarts()) == 2
    assert out["failed_tries"] == 1
    assert at(1500)["waiting_for"] == "recent-restart"
    at(1800)
    out = at(2100)                                                               # try 2 is judged failed here
    assert out["state"] == "failing" and out["failed_tries"] == 2 and out["next_at"]
    assert len(rig.restarts()) == 2
    assert at(2999)["state"] == "failing" and len(rig.restarts()) == 2
    assert at(3000)["failed_tries"] == 2 and len(rig.restarts()) == 3            # 30 min after try 2
    at(3600)
    at(3900)
    assert at(3000 + 3599)["state"] == "failing" and len(rig.restarts()) == 3
    at(3000 + 3600)
    assert len(rig.restarts()) == 4                                              # then 60 min, no cap
    assert len(rig.history()) == 4


def test_a_failing_exit_code_counts_as_a_failed_try(rig):
    rig.code = 1
    broken(rig)
    rig.go(NOW)
    rig.state(connected=False, t=NOW + 300)
    out = rig.go(NOW + 300)
    assert out["failed_tries"] == 1 and out["last"]["outcome"] == "failed" and out["state"] == "restarted"


def test_a_fixed_provider_is_not_a_failed_try(rig):
    broken(rig)
    rig.go(NOW)
    rig.state(connected=False, t=NOW + 300)
    rig.go(NOW + 300)
    rig.state(connected=True, t=NOW + 600)
    out = rig.go(NOW + 600)
    assert out["state"] == "healthy" and out["failed_tries"] == 0 and out["tries"] == 1


def test_ladder_resets_after_thirty_healthy_minutes(rig):
    broken(rig)
    rig.go(NOW)
    rig.state(connected=False, t=NOW + 300)
    rig.go(NOW + 300)
    rig.state(connected=True, t=NOW + 600)
    rig.go(NOW + 600)
    rig.state(connected=True, t=NOW + 600 + RC.HEALTHY_RESET_S - 1)
    assert rig.go(NOW + 600 + RC.HEALTHY_RESET_S - 1)["tries"] == 1
    rig.state(connected=True, t=NOW + 600 + RC.HEALTHY_RESET_S)
    out = rig.go(NOW + 600 + RC.HEALTHY_RESET_S)
    assert out["tries"] == 0 and out["failed_tries"] == 0 and "next_at" not in out
    t = NOW + 4000                                                              # broken again: a fresh first try, no old wait
    rig.state(connected=False, t=t)
    rig.go(t)
    rig.state(connected=False, t=t + 300)
    assert rig.go(t + 300)["state"] == "restarted" and len(rig.restarts()) == 2


def test_an_unhealthy_blip_restarts_the_healthy_clock(rig):
    broken(rig)
    rig.go(NOW)
    rig.state(connected=False, t=NOW + 300)
    rig.go(NOW + 300)
    for t, c in ((600, True), (1200, False), (1300, True)):
        rig.state(connected=c, t=NOW + t)
        rig.go(NOW + t)
    rig.state(connected=True, t=NOW + 1300 + RC.HEALTHY_RESET_S - 5)
    assert rig.go(NOW + 1300 + RC.HEALTHY_RESET_S - 5)["tries"] == 1


# ---------------------------------------------------------------- the shared restart history
def test_restarts_are_added_to_the_shared_history(rig):
    st = {"restore": {"restarts": [NOW - 7200]}}
    C._save(rig.home, st)
    broken(rig)
    rig.go(NOW)
    rig.state(connected=False, t=NOW + 300)
    rig.go(NOW + 300)
    assert rig.history() == [NOW - 7200, NOW + 300]


def test_a_restart_by_another_module_just_now_blocks(rig):
    C._save(rig.home, {"restore": {"restarts": [NOW - 100]}})
    broken(rig)
    assert rig.go(NOW)["waiting_for"] == "recent-restart"
    rig.state(connected=False, t=NOW + 3000)
    assert rig.go(NOW + 3000)["state"] == "watching"                           # an older one does not
    rig.state(connected=False, t=NOW + 3300)
    assert rig.go(NOW + 3300)["state"] == "restarted"


def test_auto_restore_counts_our_restart_in_its_hour(tmp_path):
    r = Rig(tmp_path)
    (r.client / "control.json").write_text(json.dumps({"auto_restore": True, "auto_recover": True}))
    broken(r)
    r.go(NOW)
    r.state(connected=False, t=NOW + 300)
    r.go(NOW + 300)
    R.remember_target(r.home, [{"key": "cache.daily_write_gb", "expected": 50}])
    snap = {"darkbloom": {"state_file": "ok", "state": "serving"}, "settings": {"provider": {"cache.daily_write_gb": 10}}}
    out = R.step(r.home, r.client, snap, now=NOW + 400, run=r.run, binary=BIN, sandbox_bin="/x/sb")
    assert out["outcome"] == "skipped:restart-limit"


def test_the_recover_state_survives_in_ledger_control(rig):
    broken(rig)
    rig.go(NOW)
    rig.state(connected=False, t=NOW + 300)
    rig.go(NOW + 300)
    saved = C._load(rig.home)
    assert saved["recover"]["tries"] == 1 and saved["restore"]["restarts"] == [NOW + 300]


# ---------------------------------------------------------------- dry run, binary, post contents
def test_dry_run_runs_and_writes_nothing(rig):
    broken(rig)
    rig.go(NOW)                       # a real step only to note when the trouble began
    before = (rig.home / "ledger-control.json").read_text()
    rig.state(connected=False, t=NOW + 300)
    out = rig.go(NOW + 300, dry=True)
    assert out["waiting_for"] == "dry-run" and rig.runs == []
    assert (rig.home / "ledger-control.json").read_text() == before and not (rig.home / W.MARKER_NAME).exists()


def test_no_binary_no_restart(rig):
    broken(rig)
    rig.go(NOW)
    rig.state(connected=False, t=NOW + 300)
    out = RC.step(rig.home, rig.client, {}, now=NOW + 300, run=rig.run, binary=None, alive=lambda p: True,
                  agent=lambda: (True, True), ops=lambda: False, lock=lambda: False, gauge=lambda: False)
    import pytest as _p
    if C.darkbloom_bin() is not None:
        _p.skip("a real darkbloom is on this machine")
    assert out["waiting_for"] == "no-binary" and rig.runs == []


def test_the_post_carries_only_counts_enums_and_timestamps(rig):
    broken(rig)
    rig.go(NOW)
    rig.state(connected=False, t=NOW + 300)
    out = rig.go(NOW + 300)
    assert out == json.loads(json.dumps(out))
    flat = json.dumps(out)
    assert str(rig.home) not in flat and BIN not in flat and "4242" not in flat
    assert set(out) <= {"enabled", "state", "tries", "failed_tries", "phase", "condition", "waiting_for", "held_s", "next_at", "last"}
    assert set(out["last"]) == {"at", "outcome", "condition", "seconds"}


def test_a_hung_restart_command_is_a_failed_try(rig):
    import subprocess

    def hang(cmd, t):
        raise subprocess.TimeoutExpired(cmd, t)
    broken(rig)
    rig.go(NOW)
    rig.state(connected=False, t=NOW + 300)
    out = RC.step(rig.home, rig.client, {}, now=NOW + 300, run=hang, binary=BIN, alive=lambda p: True,
                  agent=lambda: (True, True), ops=lambda: False, lock=lambda: False, gauge=lambda: False)
    assert out["last"]["outcome"] == "failed" and out["failed_tries"] == 1
    assert not (rig.home / W.MARKER_NAME).exists() or json.loads((rig.home / W.MARKER_NAME).read_text())["until"] < 10 ** 11


def test_proc_alive_checks_the_command_name():
    import os
    me = os.getpid()
    assert RC.proc_alive(me, lambda c, t: (0, "/x/darkbloom serve")) is True
    assert RC.proc_alive(me, lambda c, t: (0, "/usr/bin/python3")) is False
    assert RC.proc_alive(me, lambda c, t: (1, "")) is False
    assert RC.proc_alive(2 ** 22 + 12345, lambda c, t: (0, "darkbloom")) is False


# ---------------------------------------------------------------- guards: Autopilot owns models, idle policy, preload, slots
def test_autopilot_owned_keys():
    assert {"backend.idle_timeout_mins", "backend.startup_preload", "backend.max_model_slots"} <= RB.AUTOPILOT_OWNED
    assert "backend.model_autopilot.paused" not in RB.AUTOPILOT_OWNED and "cache.daily_write_gb" not in RB.AUTOPILOT_OWNED
    assert AC.AUTOPILOT_OWNED == ("idle-keep-loaded", "idle-unload-after")


def restore_rig(tmp_path, enrolled):
    r = Rig(tmp_path, on=False)
    (r.client / "control.json").write_text(json.dumps({"auto_restore": True}))
    R.remember_target(r.home, [{"key": "backend.idle_timeout_mins", "expected": 0}])
    snap = {"darkbloom": {"state_file": "ok", "state": "serving", "autopilot": {"enabled": enrolled, "paused": False}},
            "settings": {"provider": {"backend.idle_timeout_mins": 15}}}
    return r, snap


def test_auto_restore_skips_autopilot_owned_settings(tmp_path):
    r, snap = restore_rig(tmp_path, True)
    out = R.step(r.home, r.client, snap, now=NOW, run=r.run, binary=BIN, sandbox_bin="/x/sb")
    assert out["outcome"] == "skipped:autopilot" and out["key"] == "backend.idle_timeout_mins" and r.runs == []


def test_auto_restore_skip_follows_the_state_file_too(tmp_path):
    r, snap = restore_rig(tmp_path, None)
    r.state(phase="paused")
    out = R.step(r.home, r.client, snap, now=NOW, run=r.run, binary=BIN, sandbox_bin="/x/sb")
    assert out["outcome"] == "skipped:autopilot" and r.runs == []


def test_auto_restore_still_works_when_not_enrolled(tmp_path):
    r, snap = restore_rig(tmp_path, False)
    r.state(phase="off")
    out = R.step(r.home, r.client, snap, now=NOW, run=r.run, binary=BIN, sandbox_bin="/x/sb")
    assert out["outcome"] == "ok" and r.runs[0][0] == [BIN, "idle", "keep-loaded"]


def test_auto_restore_other_settings_are_not_skipped_while_enrolled(tmp_path):
    r, snap = restore_rig(tmp_path, True)
    R.remember_target(r.home, [{"key": "cache.daily_write_gb", "expected": 50}])
    snap["settings"]["provider"]["cache.daily_write_gb"] = 10
    snap["darkbloom"]["state"] = "serving"
    out = R.step(r.home, r.client, snap, now=NOW, run=r.run, binary=BIN, sandbox_bin="/x/sb")
    assert out["outcome"] != "skipped:autopilot"


def action_rig(tmp_path, name, arg=None):
    r = Rig(tmp_path, on=False)
    (r.client / "control.json").write_text(json.dumps({"remote_actions": True}))
    A.remember(r.home, {"id": "ab" * 8, "name": name, "arg": arg}, now=NOW)
    return r


@pytest.mark.parametrize("name,arg", [("idle-keep-loaded", None), ("idle-unload-after", 30)])
def test_remote_idle_actions_skip_while_enrolled(tmp_path, name, arg):
    r = action_rig(tmp_path, name, arg)
    out = A.step(r.home, r.client, now=NOW + 1, run=r.run, binary=BIN)
    assert out["outcome"] == "skipped:autopilot" and r.runs == []
    assert AC.OUTCOME_RE.match(out["outcome"])


@pytest.mark.parametrize("name,argv", [("autopilot-pause", ["autopilot", "pause"]), ("autopilot-resume", ["autopilot", "resume"]),
                                       ("restart", ["restart"])])
def test_autopilot_and_restart_actions_stay_allowed(tmp_path, name, argv):
    r = action_rig(tmp_path, name)
    out = A.step(r.home, r.client, now=NOW + 1, run=r.run, binary=BIN)
    assert out["outcome"] == "ok" and r.runs[0][0] == [BIN] + argv


def test_remote_idle_actions_run_when_not_enrolled(tmp_path):
    r = action_rig(tmp_path, "idle-keep-loaded")
    r.state(phase="off")
    out = A.step(r.home, r.client, now=NOW + 1, run=r.run, binary=BIN)
    assert out["outcome"] == "ok" and r.runs[0][0] == [BIN, "idle", "keep-loaded"]


def test_enrolled_helper():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        assert C.enrolled(d) is False
        assert C.enrolled(d, {"darkbloom": {"autopilot": {"enabled": True, "paused": True}}}) is True
        assert C.enrolled(d, {"settings": {"provider": {"backend.model_autopilot.enabled": True}}}) is True
        (Path(d) / "daemon-state.json").write_text(json.dumps({"autopilot_phase": "off", "autopilot_state": {"enabled": False}}))
        assert C.enrolled(d) is False
        (Path(d) / "daemon-state.json").write_text(json.dumps({"autopilot_phase": "waiting"}))
        assert C.enrolled(d) is True


def test_module_has_no_runtime_pep604_or_match():
    src = (HERE.parent / "client" / "bloom_recover.py").read_text()
    assert "\nmatch " not in src and " | None" not in src
