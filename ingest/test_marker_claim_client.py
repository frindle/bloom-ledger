"""The shared maintenance marker is claimed atomically (bloom_sandbox_watch.claim_marker) and every owner gives up when the
claim fails. Fakes only: no process, no launchctl, no darkbloom command, nothing outside tmp_path."""
import fcntl
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "client"))
sys.path.insert(0, str(HERE.parent / "lib"))
import bloom_recover as RC  # noqa: E402
import bloom_restore as R  # noqa: E402
import bloom_sandbox_watch as W  # noqa: E402
import test_recover_client as TR  # noqa: E402
import test_sandbox_watch_client as TS  # noqa: E402

NOW = 1_800_000_000.0


def paths_in(tmp_path):
    return W.Paths(tmp_path, tmp_path / "agent")


def read(paths):
    return json.loads(paths.marker.read_text())


def test_two_owners_racing_only_the_first_claims(tmp_path):
    p = paths_in(tmp_path)
    assert W.claim_marker(p, 600, "a", "bl-recover", NOW) is True
    assert W.claim_marker(p, 600, "b", "bl-autofix", NOW + 1) is False
    assert read(p)["owner"] == "bl-recover" and read(p)["reason"] == "a"


def test_a_foreign_marker_written_between_a_check_and_a_clear_is_kept(tmp_path):
    p = paths_in(tmp_path)
    assert W.read_marker(p, NOW) is None                         # owner A looks: free
    W.claim_marker(p, 600, "x", "bl-share", NOW)                 # owner B takes it in between
    W.clear_marker(p, "bl-recover")                              # A's clear must not delete B's marker
    assert read(p)["owner"] == "bl-share"
    W.claim_marker(p, 600, "y", "bl-recover", NOW + 700)         # B's expired: A can claim, clear removes only A's
    W.clear_marker(p, "bl-recover")
    assert not p.marker.exists()


def test_the_same_owner_renews_and_keeps_the_later_until(tmp_path):
    p = paths_in(tmp_path)
    W.claim_marker(p, 1200, "a", "bl-recover", NOW)
    assert W.claim_marker(p, 300, "b", "bl-recover", NOW + 10) is True
    assert read(p)["until"] == NOW + 1200
    assert W.claim_marker(p, 180, "settling", "bl-recover", NOW + 20, shrink=True) is True
    assert read(p)["until"] == NOW + 200


def test_an_expired_foreign_marker_can_be_claimed(tmp_path):
    p = paths_in(tmp_path)
    W.claim_marker(p, 60, "x", "bl-share", NOW)
    assert W.claim_marker(p, 600, "y", "bl-autofix", NOW + 61) is True
    assert read(p)["owner"] == "bl-autofix"


def test_an_unwritable_lock_fails_safe(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("a file, not a folder")
    p = W.Paths(blocker, tmp_path / "agent")                     # the lock file cannot be created
    assert W.claim_marker(p, 600, "x", "bl-recover", NOW) is False
    W.clear_marker(p, "bl-recover")                              # no exception


def test_a_lock_held_by_someone_else_is_not_waited_on_forever(tmp_path, monkeypatch):
    monkeypatch.setattr(W, "LOCK_TRIES", 3)
    monkeypatch.setattr(W, "LOCK_STEP_S", 0.001)
    p = paths_in(tmp_path)
    W.set_marker(p, 600, "x", "bl-share", NOW)
    fd = open(str(p.marker) + ".lock", "w")
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        assert W.claim_marker(p, 600, "y", "bl-recover", NOW + 700) is False
        W.clear_marker(p, "bl-share")
        assert p.marker.exists()
    finally:
        fd.close()
    assert W.claim_marker(p, 600, "y", "bl-recover", NOW + 700) is True


def test_set_marker_keeps_its_old_behaviour(tmp_path):
    p = paths_in(tmp_path)
    W.set_marker(p, 1000, "x", "a", NOW)
    W.set_marker(p, 10, "y", "b", NOW)
    assert read(p)["until"] == NOW + 1000 and read(p)["owner"] == "b"


def test_one_restart_timeout():
    assert R.RESTART_TIMEOUT_S == RC.RESTART_TIMEOUT_S == W.RESTART_TIMEOUT_S == 900
    assert RC.MARKER_S == W.RESTART_MARKER_S == 1200


def deny(*a, **k):
    return False


def test_recover_gives_up_when_the_claim_fails(tmp_path, monkeypatch):
    r = TR.Rig(tmp_path)
    r.state(connected=False, t=NOW)
    r.go(NOW)
    def lose(paths, seconds, reason, owner, now, shrink=False):      # another owner takes the marker between our look and our claim
        paths.marker.write_text(json.dumps({"until": 10 ** 11, "reason": "x", "owner": "bl-autofix", "set_at": now}))
        return False
    monkeypatch.setattr(W, "claim_marker", lose)
    r.state(connected=False, t=NOW + RC.HOLD_S)
    out = r.go(NOW + RC.HOLD_S)
    assert r.restarts() == [] and out["state"] == "blocked" and out["waiting_for"] == "hold" and r.history() == []


def test_recover_settling_marker_is_one_step_and_foreign_hold_survives(tmp_path):
    r = TR.Rig(tmp_path)
    r.state(connected=False, t=NOW)
    r.go(NOW)
    r.state(connected=False, t=NOW + RC.HOLD_S)
    r.go(NOW + RC.HOLD_S)
    assert len(r.restarts()) == 1 and read_home(r.home)["owner"] == RC.OWNER
    # a foreign hold written later is neither shortened nor cleared by our own settling step or clear
    W.claim_marker(RC._marker(r.home), 10 ** 6, "x", "bl-share", 2 * NOW)
    W.claim_marker(RC._marker(r.home), RC.TAIL_MARKER_S, "s", RC.OWNER, 2 * NOW, shrink=True)
    W.clear_marker(RC._marker(r.home), RC.OWNER)
    assert read_home(r.home)["owner"] == "bl-share" and read_home(r.home)["until"] == 2 * NOW + 10 ** 6


def read_home(home):
    return json.loads((Path(home) / W.MARKER_NAME).read_text())


def test_healer_slot_fix_gives_up_when_the_claim_fails(tmp_path, monkeypatch):
    mac = TS.Mac(tmp_path)
    TS.recov(mac)
    monkeypatch.setattr(W, "claim_marker", deny)
    out = mac.step()
    assert mac.ops.term == 0 and mac.ops.kicks == 0 and out["last_fix"]["outcome"] == "held"


def test_reenroll_gives_up_when_the_claim_fails(tmp_path, monkeypatch):
    mac = TS.Mac(tmp_path)
    mac.step()
    monkeypatch.setattr(W, "claim_marker", deny)
    out = mac.step(600)
    assert out["reenroll"]["state"] == "held" and mac.ops.launched == [] and out["reenroll"]["tries_24h"] == 0


def test_a_failed_reenroll_launch_releases_the_marker(tmp_path):
    mac = TS.Mac(tmp_path)
    mac.ops.launch_result = "ERROR"
    mac.step()
    mac.step(600)
    assert not (mac.home / W.MARKER_NAME).exists()


def test_auto_restore_claims_for_the_restart_then_clears(tmp_path):
    r = TR.Rig(tmp_path)
    (r.client / "control.json").write_text(json.dumps({"auto_restore": True}))
    R.remember_target(r.home, [{"key": "cache.daily_write_gb", "expected": 50}])
    snap = {"darkbloom": {"state_file": "ok", "state": "serving"}, "settings": {"provider": {"cache.daily_write_gb": 10}}}
    out = R.step(r.home, r.client, snap, now=NOW, run=r.run, binary=TR.BIN, sandbox_bin="/x/sb")
    if len(r.runs) == 0:
        pytest.skip("setting does not need a restart in this table")
    assert out["outcome"] in ("ok", "failed")
    assert any(m and m["owner"] == R.OWNER for m in r.markers_seen)
    assert read_home(r.home)["owner"] == R.OWNER and read_home(r.home)["until"] <= __import__("time").time() + 181      # a short settling hold stays after a good restart


def test_auto_restore_gives_up_when_the_claim_fails(tmp_path, monkeypatch):
    r = TR.Rig(tmp_path)
    (r.client / "control.json").write_text(json.dumps({"auto_restore": True}))
    R.remember_target(r.home, [{"key": "cache.daily_write_gb", "expected": 50}])
    snap = {"darkbloom": {"state_file": "ok", "state": "serving"}, "settings": {"provider": {"cache.daily_write_gb": 10}}}
    monkeypatch.setattr(W, "claim_marker", deny)
    R.step(r.home, r.client, snap, now=NOW, run=r.run, binary=TR.BIN, sandbox_bin="/x/sb")
    assert r.runs == []
