"""The Sandbox write guard (client/bloom_sandbox_guard.py) and its server side. Fakes only: no CLI, no counters, no network."""
import importlib.util
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "client"))
sys.path.insert(0, str(HERE.parent / "lib"))
import bloom_sandbox_guard as G  # noqa: E402
import bloom_now_store as NOW  # noqa: E402
import bloom_influx as F  # noqa: E402

T0 = 1_800_000_000.0
H = 3600.0
GB = G.GB


def rows(*r):
    return [list(x) for x in r]


# ---- delta math ----

def test_written_sums_growth_per_boot_and_counts_the_counter_after_a_reboot():
    b1, b2 = T0 - 100 * H, T0 - 10 * H            # b1 is outside the window, b2 inside
    s = rows((T0 - 30 * H, b1, 900 * GB),          # old, outside the window: only the base
             (T0 - 20 * H, b1, 910 * GB),          # +10 GB, inside
             (T0 - 5 * H, b2, 40 * GB),            # reboot: the counter since boot counts (boot is in the window)
             (T0 - 1 * H, b2, 70 * GB))            # +30
    total, hours = G.written(s, T0)
    assert total == (10 + 40 + 30) * GB
    assert hours == 24.0


def test_written_ignores_unknown_history_and_counter_going_down():
    s = rows((T0 - 2 * H, T0 - 500 * H, 800 * GB), (T0 - 1 * H, T0 - 500 * H, 790 * GB), (T0, T0 - 500 * H, 795 * GB))
    total, hours = G.written(s, T0)
    assert total == 5 * GB                         # the first sample is a base, the dip counts 0
    assert hours == 2.0                            # only 2 h are covered
    assert G.written([], T0) == (0, 0)


def test_written_first_sample_on_a_young_boot_counts_since_boot():
    total, hours = G.written(rows((T0 - H, T0 - 3 * H, 20 * GB)), T0)
    assert total == 20 * GB and hours == 3.0


def test_a_sampling_gap_counts_the_whole_growth_inside_the_window():
    b = T0 - 500 * H
    total, _ = G.written(rows((T0 - 23 * H, b, 100 * GB), (T0 - 2 * H, b, 160 * GB)), T0)
    assert total == 60 * GB


def test_boot_time_jitter_is_not_a_reboot():
    young, old = T0 - 10 * H, T0 - 500 * H         # kern.boottime moves a few seconds when the clock is corrected
    total, _ = G.written(rows((T0 - 2 * H, young, 200 * GB), (T0 - H, young + 3, 210 * GB)), T0)
    assert total == 210 * GB                       # not 200 + 210 (the counter counted twice)
    total, _ = G.written(rows((T0 - 2 * H, old, 900 * GB), (T0 - H, old - 2, 930 * GB)), T0)
    assert total == 30 * GB                        # not 0 (the growth lost)


# ---- the step ----

class Box:
    """A fake Mac: control.json, status.json, CLI, counter."""

    def __init__(self, tmp_path, on=True, mode="accepting", age=10):
        self.home, self.client = tmp_path / "home", tmp_path / "client"
        self.home.mkdir()
        self.client.mkdir()
        if on:
            (self.client / "control.json").write_text(json.dumps({"sandbox_write_guard": True}))
        root = tmp_path / "root"
        (root / "agent").mkdir(parents=True)
        cli = root / G.R.SANDBOX_REL
        cli.parent.mkdir(parents=True)
        cli.write_text("#!/bin/sh\n")
        cli.chmod(0o755)
        self.status = root / "agent" / "status.json"
        self.set_status(mode, age)
        self.plist = str(tmp_path / "none.plist")
        self.env = {"BLOOM_SANDBOX_STATUS": str(self.status)}
        self.counter = (T0 - 1000 * H, 1000 * GB)
        self.cmds, self.rc = [], 0

    def set_status(self, mode, age=10):
        self.mode, self.age = mode, age
        self.write_status(T0)

    def write_status(self, now):
        self.status.write_text(json.dumps({"mode": self.mode, "updated_at": now - self.age}))

    def run(self, cmd, timeout):
        self.cmds.append(cmd[1:])
        if self.rc == "timeout":
            raise G.subprocess.TimeoutExpired(cmd, timeout)
        return self.rc, ""

    def step(self, now, written_gb=None, **kw):
        """One run at `now`; written_gb moves the counter to that many GB written since the previous run's start."""
        if written_gb is not None:
            self.counter = (self.counter[0], self.counter[1] + int(written_gb * GB))
        if self.status.exists() and self.status.read_text().startswith("{"):
            self.write_status(now)                   # the agent rewrites status.json all the time
        os.environ["BLOOM_SANDBOX_STATUS"] = self.env["BLOOM_SANDBOX_STATUS"]
        return G.step(self.home, self.client, now, read=lambda: self.counter, run=self.run, plist=self.plist, **kw)


def test_off_without_the_key(tmp_path):
    b = Box(tmp_path, on=False)
    assert b.step(T0) is None and not (b.home / G.STATE_NAME).exists()
    (b.client / "control.json").write_text(json.dumps({"sandbox_write_guard": "yes"}))
    assert b.step(T0) is None


def test_pause_at_the_limit_then_resume_with_hysteresis(tmp_path, monkeypatch):
    b = Box(tmp_path)
    b.step(T0)                                       # baseline sample
    p = b.step(T0 + 6 * 60, 399)
    assert b.cmds == [] and p["gb_24h"] == 399.0 and p["paused_by_guard"] is False
    p = b.step(T0 + 12 * 60, 2)                      # 401 GB
    assert b.cmds == [["pause"]] and p["paused_by_guard"] is True and p["last_action"] == "pause"
    b.set_status("paused")
    p = b.step(T0 + 30 * 60)
    assert b.cmds == [["pause"]]                     # still over RESUME_GB: stays paused
    p = b.step(T0 + 26 * H)                          # the writes slid out of the window (counter unchanged since)
    assert p["gb_24h"] <= G.RESUME_GB
    assert b.cmds == [["pause"], ["resume"]] and p["paused_by_guard"] is False and p["last_action"] == "resume"


def test_between_the_limits_nothing_happens(tmp_path):
    b = Box(tmp_path)
    b.step(T0)
    b.step(T0 + 6 * 60, 350)
    assert b.cmds == []
    b.set_status("paused")
    b.step(T0 + 20 * 60)
    assert b.cmds == []                              # paused by someone else at 350 GB: not ours, and above RESUME_GB anyway


def test_never_resumes_a_pause_it_did_not_make(tmp_path):
    b = Box(tmp_path, mode="paused")
    b.step(T0)
    b.step(T0 + 6 * 60, 1)                           # 1 GB written: far under RESUME_GB, mode paused (owner)
    b.step(T0 + 30 * 60)
    assert b.cmds == []


def test_flag_cleared_on_a_manual_resume_and_pause_again_when_still_over(tmp_path):
    b = Box(tmp_path)
    b.step(T0)
    b.step(T0 + 6 * 60, 450)
    assert b.cmds == [["pause"]]
    b.set_status("paused")
    b.step(T0 + 9 * 60)
    assert b.step(T0 + 9 * 60)["paused_by_guard"] is True
    b.set_status("accepting")                        # the owner resumed it
    p = b.step(T0 + 20 * 60)
    assert p["gb_24h"] >= 400 and b.cmds == [["pause"], ["pause"]] and p["paused_by_guard"] is True


def test_a_lagging_status_after_our_pause_does_not_clear_the_flag(tmp_path):
    b = Box(tmp_path)
    b.step(T0)
    b.step(T0 + 6 * 60, 450)
    p = b.step(T0 + 6 * 60 + 30)                     # status.json still says serving 30 s after the pause
    assert p["paused_by_guard"] is True and len(b.cmds) == 1


def test_an_agent_restart_update_or_drain_is_not_a_resume(tmp_path):
    b = Box(tmp_path)
    b.step(T0)
    b.step(T0 + 6 * 60, 100)
    b.step(T0 + H, 350)                              # 450 GB: our pause
    b.set_status("paused")
    later = T0 + 24 * H + 10 * 60                    # the first 100 GB left the window: 350, between the limits
    for i, mode in enumerate(("stopped", "offline", "updating", "draining", None)):
        b.set_status(mode)                           # on the way back to "paused" (the pause outlives agent restarts)
        p = b.step(later + i * 60)
        assert p["paused_by_guard"] is True and 300 < p["gb_24h"] < 400
    b.set_status("paused")
    p = b.step(T0 + 26 * H)
    assert b.cmds == [["pause"], ["resume"]] and p["paused_by_guard"] is False


def test_flag_cleared_when_no_longer_paused_and_under_the_limit(tmp_path):
    b = Box(tmp_path)
    b.step(T0)
    b.step(T0 + 6 * 60, 450)
    p = b.step(T0 + 26 * H)                          # not paused (someone resumed), the writes are gone
    assert p["paused_by_guard"] is False and b.cmds == [["pause"]]


def test_stale_missing_or_unreadable_status_means_no_action(tmp_path):
    b = Box(tmp_path, age=2 * G.P.SANDBOX_STALE_S)
    b.step(T0)
    p = b.step(T0 + 6 * 60, 500)
    assert b.cmds == [] and p["gb_24h"] == 500.0     # still measured and reported
    b.status.write_text("not json")
    p = b.step(T0 + 12 * 60)                         # unreadable status: measured, no action
    assert b.cmds == [] and p["gb_24h"] == 500.0


def test_missing_status_means_no_action(tmp_path):
    b = Box(tmp_path)
    b.status.unlink()
    b.step(T0)
    p = b.step(T0 + 6 * 60, 500)
    assert b.cmds == [] and p["gb_24h"] == 500.0


def test_cli_failure_is_recorded_and_the_action_limit_holds(tmp_path):
    b = Box(tmp_path)
    b.rc = 3
    b.step(T0)
    p = b.step(T0 + 6 * 60, 450)
    assert b.cmds == [["pause"]] and p["last_action"] == "error" and p["paused_by_guard"] is True   # it may still have worked
    assert json.loads((b.home / G.STATE_NAME).read_text())["error"] == "exit 3"
    p = b.step(T0 + 12 * 60)
    assert len(b.cmds) == 1                          # 6 min after the failure: too soon
    assert p["paused_by_guard"] is False             # still accepting: it did not work
    b.rc = 0
    p = b.step(T0 + 17 * 60)
    assert len(b.cmds) == 2 and p["last_action"] == "pause" and p["paused_by_guard"] is True


def test_cli_timeout_is_an_error(tmp_path):
    b = Box(tmp_path)
    b.rc = "timeout"
    b.step(T0)
    p = b.step(T0 + 6 * 60, 450)
    assert p["last_action"] == "error" and p["paused_by_guard"] is True
    assert json.loads((b.home / G.STATE_NAME).read_text())["error"] == "timeout"


def test_a_pause_is_recorded_before_it_runs_and_a_timed_out_one_that_worked_is_resumed(tmp_path):
    b = Box(tmp_path)
    seen, run = [], b.run
    b.run = lambda cmd, timeout: seen.append(json.loads((b.home / G.STATE_NAME).read_text())["paused_by_guard"]) or run(cmd, timeout)
    b.rc = "timeout"
    b.step(T0)
    b.step(T0 + 6 * 60, 450)
    assert seen == [True]                            # on disk before the command: a crash after it cannot orphan the pause
    b.set_status("paused")                           # the pause took effect after all
    b.rc = 0
    p = b.step(T0 + 26 * H)
    assert b.cmds == [["pause"], ["resume"]] and p["paused_by_guard"] is False


def test_samples_are_5_minutes_apart_and_trimmed_to_25_hours(tmp_path):
    b = Box(tmp_path)
    for i in range(3):
        b.step(T0 + i * 60)
    assert len(json.loads((b.home / G.STATE_NAME).read_text())["samples"]) == 1
    b.step(T0 + 6 * 60)
    b.step(T0 + 26 * H)
    assert [r[0] for r in json.loads((b.home / G.STATE_NAME).read_text())["samples"]] == [T0 + 26 * H]


def test_a_clock_stepped_back_does_not_count_writes_twice(tmp_path):
    b = Box(tmp_path)
    for i in range(61):                              # 5 h at 20 GB/h; the clock steps back 1 h after 3 h
        p = b.step(T0 + i * 300 - (H if i > 36 else 0), 0 if i == 0 else 20 / 12)
    assert p["gb_24h"] == 100.0                      # sorted by time it read about 300


def test_dry_run_reads_and_writes_nothing(tmp_path):
    b = Box(tmp_path)
    p = b.step(T0, dry=True)
    assert p["on"] is True and not (b.home / G.STATE_NAME).exists() and b.cmds == []


def test_state_file_garbage_starts_over(tmp_path):
    b = Box(tmp_path)
    (b.home / G.STATE_NAME).write_text("{bad")
    assert b.step(T0)["gb_24h"] == 0.0


def test_counter_reader_uses_internal_disks_and_boot_time():
    import plistlib
    dl = plistlib.dumps({"WholeDisks": ["disk0"]})
    io = plistlib.dumps([{"Statistics": {"Bytes (Write)": 5 * GB}, "IORegistryEntryChildren": [
        {"IOObjectClass": "IOMedia", "Whole": True, "BSD Name": "disk0"}]}])

    def run(cmd):
        return 0, {"diskutil": dl, "ioreg": io, "sysctl": b"{ sec = 1799000000, usec = 5 }"}[os.path.basename(cmd[0])]
    assert G.read_counter(run) == (1799000000, 5 * GB)
    assert G.read_counter(lambda c: (1, b"")) is None


# ---- bloom-now ----

def load_now():
    spec = importlib.util.spec_from_file_location("bloom_now_script", HERE.parent / "client" / "bloom-now.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_a_crashing_guard_never_breaks_bloom_now_and_runs_when_throttled_or_the_server_is_down(tmp_path, monkeypatch, capsys):
    mod = load_now()
    monkeypatch.setattr(mod.LG, "home_dir", lambda: tmp_path)
    calls = []
    monkeypatch.setattr(mod.WG, "step", lambda *a, **k: calls.append(1) or (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(mod.N, "throttle", lambda *a, **k: False)
    assert mod.main([]) == 0 and calls == [1]        # throttled run: the guard still ran, and its failure did not matter
    assert "sandbox guard skipped (RuntimeError)" in capsys.readouterr().err
    monkeypatch.setattr(mod.N, "throttle", lambda *a, **k: True)
    monkeypatch.setattr(mod.N, "build", lambda *a, **k: {"darkbloom": {"state": "idle"}})
    monkeypatch.setattr(mod.C, "step", lambda *a, **k: {})
    monkeypatch.setattr(mod.R, "enabled", lambda *a: False)
    monkeypatch.setattr(mod.A, "enabled", lambda *a: False)
    monkeypatch.setattr(mod.S, "ingest_url", lambda h: "http://not-lan.example")   # no usable server: the post is skipped
    assert mod.main([]) == 2 and len(calls) == 2     # the guard ran before the post was refused


def test_the_part_rides_in_the_snapshot(tmp_path, monkeypatch, capsys):
    mod = load_now()
    monkeypatch.setattr(mod.LG, "home_dir", lambda: tmp_path)
    monkeypatch.setattr(mod.WG, "step", lambda *a, **k: {"on": True, "gb_24h": 1.0})
    monkeypatch.setattr(mod.N, "build", lambda *a, **k: {"darkbloom": {"state": "idle"}})
    monkeypatch.setattr(mod.C, "step", lambda *a, **k: {})
    monkeypatch.setattr(mod.R, "enabled", lambda *a: False)
    monkeypatch.setattr(mod.A, "enabled", lambda *a: False)
    assert mod.main(["--print"]) == 0
    assert json.loads(capsys.readouterr().out)["sandbox_guard"] == {"on": True, "gb_24h": 1.0}


# ---- server ----

GOOD = {"on": True, "gb_24h": 123.4, "window_h": 24.0, "paused_by_guard": True, "last_action": "pause",
        "last_action_at": "2026-12-22T10:00:00Z", "pause_gb": 400, "resume_gb": 300}


def test_server_validates_the_part():
    snap = lambda g: NOW.sanitize({"darkbloom": {"state": "idle"}, "sandbox_guard": g})["sandbox_guard"]   # noqa: E731
    assert snap(GOOD) == GOOD
    assert snap(dict(GOOD, on=False)) is None and snap("x") is None and snap(None) is None
    assert snap(dict(GOOD, gb_24h="9")) is None
    g = snap(dict(GOOD, last_action="rm -rf /"))
    assert g["last_action"] is None and g["last_action_at"] is None
    assert len(json.dumps(GOOD)) < 300


def test_influx_point():
    ln = F.guard_line(GOOD, 1793300000, "ingen")
    assert ln.startswith("bloom_sandbox_guard,machine=ingen ")
    for part in ("gb_24h=123.4", "window_h=24", "paused_by_guard=true", 'last_action="pause"', "pause_gb=400", "resume_gb=300", "on=true"):
        assert part in ln
    assert ln.endswith(" 1793300000")
    assert F.guard_line(None, 1, "m") is None and F.guard_line(dict(GOOD, on=False), 1, "m") is None
