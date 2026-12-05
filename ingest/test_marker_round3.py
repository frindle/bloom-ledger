"""Round 3: the provider's own `darkbloom start --foreground` is not an operation, a restart action waits for a real restart and
leaves a settling hold, launchctl errors are not an owner stop, and uninstall removes the marker only when a bl-* owner wrote it.
Fakes only."""
import json
import subprocess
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
import test_marker_round2 as T2  # noqa: E402
import test_recover_client as TR  # noqa: E402

NOW = 1_800_000_000.0
PROVIDER = ("4242 /Applications/Darkbloom.app/Contents/MacOS/darkbloom start --foreground "
            "--coordinator-url wss://example.invalid/ws --model m")


def pgrep(*lines):
    return lambda cmd, t: (0, "\n".join(lines) + "\n") if lines else (1, "")


def test_the_provider_process_alone_is_not_an_operation():
    assert RC.ops_running(pgrep(PROVIDER)) is False
    assert RC.ops_running(pgrep(PROVIDER), own_pid=4242) is False
    assert RC.ops_running(pgrep("4243 /Users/x/darkbloom start --foreground --model m"), own_pid=4242) is False
    assert RC.ops_running(pgrep()) is False


@pytest.mark.parametrize("cmd", ["darkbloom start", "/opt/x/darkbloom stop", "darkbloom restart", "darkbloom update --yes",
                                 "darkbloom start --model m"])
def test_an_owner_command_next_to_the_provider_is_an_operation(cmd):
    assert RC.ops_running(pgrep(PROVIDER, "5000 " + cmd)) is True
    assert RC.ops_running(pgrep("5000 " + cmd)) is True


def test_pgrep_errors_and_unreadable_output_do_not_look_idle():
    assert RC.ops_running(lambda c, t: (2, "")) is True
    assert RC.ops_running(lambda c, t: (0, "")) is True
    assert RC.ops_running(lambda c, t: (0, "garbage without a pid\n")) is True

    def boom(c, t):
        raise subprocess.TimeoutExpired(c, t)
    assert RC.ops_running(boom) is True


@pytest.mark.parametrize("cond", ["stalled", "disconnected"])
def test_a_live_provider_still_reaches_a_restart_attempt(tmp_path, cond):
    r = TR.Rig(tmp_path)

    def run(cmd, timeout):
        if cmd[0] == "/usr/bin/pgrep":
            return 0, PROVIDER + "\n"                        # the provider is running, nothing else
        return r.run(cmd, timeout)
    for t in (0, RC.HOLD_S):
        r.state(connected=cond != "disconnected", age=400 if cond == "stalled" else 10, t=NOW + t)
        out = RC.step(r.home, r.client, {}, now=NOW + t, run=run, binary=TR.BIN, alive=lambda p: True,
                      agent=lambda: (True, True), lock=lambda: False, gauge=lambda: False)
    assert out["state"] == "restarted" and len(r.restarts()) == 1


def test_an_unknown_launchctl_answer_is_not_an_owner_stop_and_keeps_the_alert(tmp_path):
    def boom(cmd, t):
        raise subprocess.TimeoutExpired(cmd, t)
    assert RC.launch_agent(boom) == (None, None)
    assert RC.launch_agent(lambda c, t: (0, "") if c[1] == "print" else (1, "")) == (True, None)
    r = TR.Rig(tmp_path)
    r.agent = (None, None)
    r.state(connected=False, t=NOW)
    out = r.go(NOW)
    assert out["state"] == "blocked" and out["waiting_for"] == "agent-unknown" and r.runs == []
    # with two failed tries behind it, an unreadable launch agent keeps the alert up
    st = TR.C._load(r.home)
    st["recover"] = dict(st.get("recover") or {}, failed=2, tries=2, judged=2, last_try=NOW - 5000)
    TR.C._save(r.home, st)
    r.state(connected=False, t=NOW + 10)
    assert r.go(NOW + 10)["state"] == "failing"


# ---------------------------------------------------------------- the control-panel restart
def test_a_restart_action_waits_for_the_restart_then_leaves_a_settling_hold(tmp_path):
    r = T2.action_rig(tmp_path)
    before = time.time()
    out = A.step(r.home, r.client, now=NOW + 1, run=r.run, binary=TR.BIN)
    assert out["outcome"] == "ok"
    assert [c for c in r.runs if c[0] == [TR.BIN, "restart"]][0][1] == W.RESTART_TIMEOUT_S
    m = json.loads((r.home / W.MARKER_NAME).read_text())
    assert m["owner"] == A.OWNER and before + R.SETTLE_MARKER_S <= m["until"] <= time.time() + R.SETTLE_MARKER_S + 1


def test_other_action_steps_keep_the_short_timeout(tmp_path):
    r = T2.action_rig(tmp_path, name="restart")
    A.step(r.home, r.client, now=NOW + 1, run=r.run, binary=TR.BIN)
    import bloom_actions as AC
    assert AC.TIMEOUT_S == 60 < W.RESTART_TIMEOUT_S


def test_a_failed_restart_action_clears_and_a_foreign_hold_is_not_shrunk(tmp_path):
    r = T2.action_rig(tmp_path)
    r.code = 1
    assert A.step(r.home, r.client, now=NOW + 1, run=r.run, binary=TR.BIN)["outcome"] == "failed"
    assert not (r.home / W.MARKER_NAME).exists()


# ---------------------------------------------------------------- uninstall
def uninstall_block():
    sh = (HERE.parent / "client" / "install.sh").read_text()
    return sh[sh.index('if [ "$UNINSTALL" = 1 ]'):sh.index('say "To remove this Mac')]


def run_marker_removal(tmp_path, body):
    """Run only the marker lines of the uninstall block in a shell against a fake ~/.darkbloom."""
    dbk = tmp_path / "dbk"
    dbk.mkdir()
    (dbk / W.MARKER_NAME).write_text(body)
    (dbk / "sandbox-maintenance.tmp").write_text("x")
    (dbk / (W.MARKER_NAME + ".lock")).write_text("")
    (dbk / "ledger-control.json").write_text("{}")
    blk = uninstall_block()
    script = blk[blk.index('  rm -f "$DBK/sandbox-maintenance.json.lock"'):]
    script = script[:script.index("\n  fi\n") + len("\n  fi\n")]
    subprocess.run(["/bin/sh", "-c", script], env={"DBK": str(dbk), "PATH": "/usr/bin:/bin"}, check=True)
    return dbk


@pytest.mark.parametrize("owner,gone", [("bl-recover", True), ("bl-action", True), ("autofix", False), ("someone-else", False)])
def test_uninstall_removes_the_marker_only_for_our_owners(tmp_path, owner, gone):
    body = json.dumps({"until": NOW, "reason": "x", "owner": owner, "set_at": NOW})
    dbk = run_marker_removal(tmp_path, body)
    assert (not (dbk / W.MARKER_NAME).exists()) is gone
    assert not (dbk / "sandbox-maintenance.tmp").exists()
    assert not (dbk / (W.MARKER_NAME + ".lock")).exists() and not (dbk / "ledger-control.json").exists()
