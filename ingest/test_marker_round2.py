"""Round 2 of the maintenance-marker and auto-recover work: a real multiprocess claim race, the lock held around the marker
read, the owners that give up or shrink their marker, the stable `provider-recover-failed` state, the owner's stop, the lock that
cannot be opened, the closed phase enum and the uninstall. Fakes only: no real darkbloom, launchctl or provider is touched."""
import fcntl
import json
import multiprocessing
import re
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "client"))
sys.path.insert(0, str(HERE.parent / "lib"))
import bloom_act as A  # noqa: E402
import bloom_recover as RC  # noqa: E402
import bloom_restore as R  # noqa: E402
import bloom_sandbox_watch as W  # noqa: E402
import test_recover_client as TR  # noqa: E402
import test_sandbox_watch_client as TS  # noqa: E402

NOW = 1_800_000_000.0
ROUNDS = 50
PROCS = 4


def marker_of(home):
    return json.loads((Path(home) / W.MARKER_NAME).read_text())


# ---------------------------------------------------------------- the claim is atomic across real processes
def _racer(base, idx, barrier, out):
    for rnd in range(ROUNDS):
        paths = W.Paths(Path(base) / ("r%d" % rnd), Path(base) / "agent")
        barrier.wait()
        out.put((rnd, idx, W.claim_marker(paths, 600, "race", "bl-owner-%d" % idx, NOW)))


def test_a_real_multiprocess_claim_race_has_one_winner_per_round(tmp_path):
    ctx = multiprocessing.get_context("fork") if "fork" in multiprocessing.get_all_start_methods() else multiprocessing.get_context()
    barrier, out = ctx.Barrier(PROCS), ctx.Queue()
    for rnd in range(ROUNDS):
        (tmp_path / ("r%d" % rnd)).mkdir()
    procs = [ctx.Process(target=_racer, args=(str(tmp_path), i, barrier, out)) for i in range(PROCS)]
    for p in procs:
        p.start()
    got = [out.get(timeout=120) for _ in range(ROUNDS * PROCS)]
    for p in procs:
        p.join(30)
        assert p.exitcode == 0
    for rnd in range(ROUNDS):
        winners = [i for r, i, ok in got if r == rnd and ok]
        assert len(winners) == 1, "round %d had winners %r" % (rnd, winners)
        owner = json.loads((tmp_path / ("r%d" % rnd) / W.MARKER_NAME).read_text())["owner"]
        assert owner == "bl-owner-%d" % winners[0]


def test_the_marker_is_read_while_the_lock_is_held(tmp_path, monkeypatch):
    p = W.Paths(tmp_path, tmp_path / "agent")
    seen = []
    real = W.read_marker

    def spy(paths, now):
        fd = open(str(paths.marker) + ".lock", "w")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            seen.append("free")
        except OSError:
            seen.append("held")
        finally:
            fd.close()
        return real(paths, now)
    monkeypatch.setattr(W, "read_marker", spy)
    assert W.claim_marker(p, 600, "a", "bl-recover", NOW) is True
    assert W.claim_marker(p, 600, "b", "bl-restore", NOW + 1) is False
    assert seen == ["held", "held"]


# ---------------------------------------------------------------- owners that give up or shrink their marker
def test_reenroll_renew_leaves_a_foreign_hold_in_place(tmp_path):
    mac = TS.Mac(tmp_path)
    mac.step()
    mac.step(300)                                                  # re-enroll launched: marker is ours
    assert mac.ops.launched and marker_of(mac.home)["owner"] == W.OWNER_REENROLL
    foreign = {"until": mac.t + 5000, "reason": "x", "owner": "bl-share", "set_at": mac.t}
    (mac.home / W.MARKER_NAME).write_text(json.dumps(foreign))
    mac.ops.running = True
    mac.step(30)                                                   # an active run renews: a foreign hold stays as it is
    assert marker_of(mac.home) == foreign


def test_restore_claims_the_full_restart_window_at_the_call_site(tmp_path):
    r = TR.Rig(tmp_path)
    (r.client / "control.json").write_text(json.dumps({"auto_restore": True}))
    R.remember_target(r.home, [{"key": "cache.daily_write_gb", "expected": 50}])
    snap = {"darkbloom": {"state_file": "ok", "state": "serving"}, "settings": {"provider": {"cache.daily_write_gb": 10}}}
    R.step(r.home, r.client, snap, now=NOW, run=r.run, binary=TR.BIN, sandbox_bin="/x/sb")
    mine = [m for m in r.markers_seen if m and m["owner"] == R.OWNER]
    assert mine and all(m["until"] - NOW == W.RESTART_MARKER_S for m in mine)


def restore_run(tmp_path, code):
    r = TR.Rig(tmp_path)
    r.code = code
    (r.client / "control.json").write_text(json.dumps({"auto_restore": True}))
    R.remember_target(r.home, [{"key": "cache.daily_write_gb", "expected": 50}])
    snap = {"darkbloom": {"state_file": "ok", "state": "serving"}, "settings": {"provider": {"cache.daily_write_gb": 10}}}
    out = R.step(r.home, r.client, snap, now=NOW, run=r.run, binary=TR.BIN, sandbox_bin="/x/sb")
    return r, out


def test_a_successful_auto_restore_leaves_a_180_second_settling_hold(tmp_path):
    before = time.time()
    r, out = restore_run(tmp_path, 0)
    assert out["outcome"] == "ok" and R.SETTLE_MARKER_S == 180
    m = marker_of(r.home)
    assert m["owner"] == R.OWNER and before + 180 <= m["until"] <= time.time() + 180 + 1


def test_a_failed_auto_restore_clears_its_marker(tmp_path):
    r, out = restore_run(tmp_path, 1)
    assert out["outcome"] == "failed" and not (r.home / W.MARKER_NAME).exists()


def test_a_foreign_hold_survives_the_restore_settling(tmp_path, monkeypatch):
    r = TR.Rig(tmp_path)
    W.claim_marker(RC._marker(r.home), 10 ** 6, "x", "bl-share", time.time())
    W.claim_marker(RC._marker(r.home), R.SETTLE_MARKER_S, "s", R.OWNER, time.time(), shrink=True)
    assert marker_of(r.home)["owner"] == "bl-share"


def test_a_failed_slot_fix_drops_its_marker(tmp_path):
    mac = TS.Mac(tmp_path)
    TS.recov(mac)
    mac.ops.q = [None]                                             # no agent running: the recovery fails
    out = mac.step()
    assert out["last_fix"]["outcome"] == "failed" and not (mac.home / W.MARKER_NAME).exists()


def test_the_slot_fix_settling_marker_is_shortened_from_the_real_clock(tmp_path):
    mac = TS.Mac(tmp_path)
    TS.recov(mac)
    before = time.time()
    mac.step()                                                     # the step's own `now` is far from the real clock
    m = marker_of(mac.home)
    assert m["owner"] == W.OWNER_FIX
    assert before + W.FIX_TAIL_MARKER_S <= m["until"] <= time.time() + W.FIX_TAIL_MARKER_S + 1


# ---------------------------------------------------------------- a remote restart action holds the marker
def action_rig(tmp_path, name="restart"):
    r = TR.Rig(tmp_path)
    (r.client / "control.json").write_text(json.dumps({"remote_actions": True}))
    r.state(phase="off")
    A.remember(r.home, {"id": "ab" * 8, "name": name, "arg": None}, now=NOW)
    return r


def test_a_restart_action_holds_the_marker_while_it_runs_then_clears(tmp_path):
    r = action_rig(tmp_path)
    out = A.step(r.home, r.client, now=NOW + 1, run=r.run, binary=TR.BIN)
    assert out["outcome"] == "ok"
    mine = [m for m in r.markers_seen if m and m["owner"] == A.OWNER]
    assert A.OWNER == "bl-action" and mine and mine[0]["until"] - (NOW + 1) == W.RESTART_MARKER_S
    assert marker_of(r.home)["owner"] == A.OWNER and marker_of(r.home)["until"] < mine[0]["until"]     # shrunk to a settling hold


def test_a_restart_action_gives_up_on_a_foreign_hold(tmp_path):
    r = action_rig(tmp_path)
    foreign = {"until": NOW + 10 ** 6, "reason": "x", "owner": "bl-autofix", "set_at": NOW}
    (r.home / W.MARKER_NAME).write_text(json.dumps(foreign))
    out = A.step(r.home, r.client, now=NOW + 1, run=r.run, binary=TR.BIN)
    assert out["outcome"] == "skipped:hold" and r.runs == [] and marker_of(r.home) == foreign


def test_a_failed_restart_action_still_clears_its_marker(tmp_path):
    r = action_rig(tmp_path)
    r.code = 1
    out = A.step(r.home, r.client, now=NOW + 1, run=r.run, binary=TR.BIN)
    assert out["outcome"] == "failed" and not (r.home / W.MARKER_NAME).exists()


# ---------------------------------------------------------------- one stable alert per outage
def test_the_recover_alert_does_not_flap_through_a_whole_outage(tmp_path):
    r = TR.Rig(tmp_path)
    events, was = [], False
    t = 0
    for t in range(0, 4 * 3600, 60):                               # broken the whole time: fail, wait, fail, wait, ...
        r.state(connected=False, t=NOW + t)
        out = r.go(NOW + t)
        on = out["state"] == "failing"
        if on != was:
            events.append("raise" if on else "clear")
        was = on
    assert events == ["raise"] and len(r.restarts()) >= 4
    r.state(connected=True, t=NOW + t + 60)
    out = r.go(NOW + t + 60)
    assert out["state"] == "healthy"
    if was:
        events.append("clear")
    assert events == ["raise", "clear"]


def test_the_alert_stays_up_through_a_restart_that_is_still_connecting(tmp_path):
    r = TR.Rig(tmp_path)
    for t in (0, 300, 900, 1200, 1500, 1800, 2100):
        r.state(connected=False, t=NOW + t)
        r.go(NOW + t)
    assert C_failed(r) >= 2
    r.state(connected=False, uptime=30, t=NOW + 3100)              # a freshly restarted provider that has not connected yet
    assert r.go(NOW + 3100)["state"] == "failing"


def C_failed(r):
    return TR.C._load(r.home)["recover"]["failed"]


# ---------------------------------------------------------------- the owner's stop is never undone
def test_the_stop_and_start_commands_are_in_the_ops_pattern():
    rx = re.compile(RC.OPS_PATTERN.replace("[d]", "d"))
    for cmd in ("darkbloom stop", "/opt/x/darkbloom start", "darkbloom restart --force", "darkbloom update"):
        assert rx.search(cmd), cmd
    for cmd in ("darkbloom status", "darkbloom starting", "darkbloom stopped"):
        assert not rx.search(cmd), cmd


@pytest.mark.parametrize("cond", ["not-running", "stalled", "disconnected"])
def test_an_owner_stop_means_no_recover_action_for_every_condition(tmp_path, cond):
    r = TR.Rig(tmp_path)
    r.agent = (True, False)                                        # darkbloom stop disabled the launch agent
    if cond == "not-running":
        r.alive_pids = set()
    for t in (0, 300, 600, 3600):
        r.state(connected=cond != "disconnected", age=400 if cond == "stalled" else 10, t=NOW + t)
        out = r.go(NOW + t)
        assert out["state"] == "stopped" and out["waiting_for"] == "owner-stop"
    assert r.runs == []


@pytest.mark.parametrize("cond", ["stalled", "disconnected"])
def test_a_stop_still_running_in_the_ops_list_blocks(tmp_path, cond):
    r = TR.Rig(tmp_path)
    r.ops_busy = True                                              # `darkbloom stop` is in the process list
    for t in (0, 300, 900):
        r.state(connected=cond != "disconnected", age=400 if cond == "stalled" else 10, t=NOW + t)
        assert r.go(NOW + t)["waiting_for"] == "operation"
    assert r.runs == []


# ---------------------------------------------------------------- a marker lock that never opens
def test_a_lock_that_can_never_be_opened_reaches_failing(tmp_path):
    r = TR.Rig(tmp_path)
    (r.home / (W.MARKER_NAME + ".lock")).mkdir()                   # opening a directory read-write fails
    outs = []
    for t in (0, 300, 300 + 900, 300 + 900 + 300, 300 + 900 + 300 + 1800):
        r.state(connected=False, t=NOW + t)
        outs.append(r.go(NOW + t))
    assert r.runs == []
    marks = [o for o in outs if o.get("waiting_for") == "marker-lock"]
    assert marks and marks[0]["waiting_for"] != "hold"
    assert outs[-1]["state"] == "failing" and outs[-1]["failed_tries"] >= RC.ALERT_AFTER


def test_a_real_foreign_hold_is_still_reported_as_hold(tmp_path, monkeypatch):
    r = TR.Rig(tmp_path)
    r.state(connected=False, t=NOW)
    r.go(NOW)

    def race(paths, seconds, reason, owner, now, shrink=False):      # another owner wins between our look and our claim
        paths.marker.write_text(json.dumps({"until": 10 ** 11, "reason": "x", "owner": "bl-autofix", "set_at": now}))
        return False
    monkeypatch.setattr(W, "claim_marker", race)
    r.state(connected=False, t=NOW + RC.HOLD_S)
    out = r.go(NOW + RC.HOLD_S)
    assert out["waiting_for"] == "hold" and out["state"] == "blocked" and out["failed_tries"] == 0


# ---------------------------------------------------------------- a closed phase enum
def test_the_phase_in_the_post_is_a_fixed_enum(tmp_path):
    r = TR.Rig(tmp_path)
    for phase in ("active", "paused", "waiting", "shadow", "transitioning", "recovering", "off"):
        r.state(phase=phase, connected=False)
        assert r.go(NOW)["phase"] == phase
    for odd in ("my secret note", "x" * 500, ""):
        r.state(phase=odd, connected=False)
        out = r.go(NOW)
        assert out["phase"] == "unknown" and "secret" not in json.dumps(out)
    assert set(RC.PHASES) >= {"unknown", "off"}


# ---------------------------------------------------------------- uninstall
def test_uninstall_removes_the_marker_lock_and_the_recover_state():
    sh = (HERE.parent / "client" / "install.sh").read_text()
    block = sh[sh.index('if [ "$UNINSTALL" = 1 ]'):sh.index('say "To remove this Mac')]
    assert "sandbox-maintenance.json.lock" in block and "ledger-control.json" in block
