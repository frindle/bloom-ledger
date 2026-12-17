"""The Mac-side Sandbox RAM disk step (client/bloom_sandbox_ram.py): opt-in, swap in, reset after allocation_released, the idle and
memory guards, the rollback on failure, and that the Sandbox is never left paused. Everything runs on fakes: no process is
started, nothing outside tmp_path is touched."""
import json
import os
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "client"))
sys.path.insert(0, str(HERE.parent / "lib"))
import bloom_sandbox_ram as R  # noqa: E402

NOW = 1_800_000_000.0
RELEASED = '2026-12-01T00:00:00Z allocation_released id=1\n'


class FakeOps:
    """Records every call; `mount` and `unmount` flip a flag instead of touching the disk."""
    def __init__(self, runs):
        self.runs, self.calls, self.is_mounted, self.free, self.running_polls = runs, [], False, 60, 0
        self.fail_at, self.ram = None, {"/dev/disk9"}

    def _do(self, name):
        self.calls.append(name)
        if self.fail_at == name:
            raise RuntimeError(name)

    def pause(self):
        self._do("pause")

    def resume(self):
        self._do("resume")

    def still_running(self):
        self.calls.append("status")
        return bool(self.running_polls)

    def sleep(self, s):
        pass

    def free_pct(self):
        return self.free

    def mounted(self, path):
        return self.is_mounted

    def used_bytes(self, path):
        return 3 << 30

    def ram_devices(self):
        return self.ram

    def store_device(self, path):
        return "/dev/disk9"

    def attach(self, gib):
        self._do("attach %d" % gib)
        return "/dev/disk9"

    def format(self, dev):
        self._do("format")
        return "disk9s1"

    def unmount(self, target):
        self._do("unmount")
        self.is_mounted = False

    def mount(self, vol, mountpoint):
        self._do("mount")
        self.is_mounted = True

    def detach(self, dev):
        self._do("detach")


class Mac:
    def __init__(self, tmp, on=True, gib=None):
        self.home, self.agent, self.here = tmp / "home", tmp / "Sandbox" / "agent", tmp / "support" / "client"
        for d in (self.home, self.agent, self.here):
            d.mkdir(parents=True)
        cfg = {"sandbox_ramdisk": on}
        if gib:
            cfg["sandbox_ramdisk_gib"] = gib
        (self.here / "control.json").write_text(json.dumps(cfg))
        (self.agent / "agent.json").write_text("{}")
        (self.agent / "runs").mkdir()
        (self.agent / "agent.log").write_text("2026-12-01T00:00:00Z agent_starting v1\n")
        self.ops, self.t = FakeOps(self.agent / "runs"), NOW
        self.status(0)

    def status(self, jobs):
        (self.agent / "status.json").write_text(json.dumps({"updated_at": self.t, "jobs_running": jobs}))
        os.utime(self.agent / "status.json", (self.t, self.t))

    def release(self):
        with open(self.agent / "agent.log", "a") as f:
            f.write(RELEASED)

    def step(self, dt=60.0, jobs=0):
        self.t += dt
        self.status(jobs)
        return R.step(self.home, self.here, {}, self.t, ops=self.ops, agent=self.agent)

    def state(self):
        return json.loads((self.here.parent / R.STATE_NAME).read_text())

    def swapped(self):
        out = self.step()
        self.ops.calls.clear()
        return out


@pytest.fixture
def mac(tmp_path):
    return Mac(tmp_path)


SWAP = ["pause", "status", "status", "attach 32", "format", "unmount", "mount", "resume"]


def test_off_by_default_does_nothing(tmp_path):
    m = Mac(tmp_path, on=False)
    assert m.step() == {"enabled": False} and m.ops.calls == []
    assert not (m.here.parent / R.STATE_NAME).exists()


def test_swap_in_when_idle_and_not_mounted(mac):
    out = mac.step()
    assert mac.ops.calls == SWAP and out["mounted"] is True and out["size_gib"] == 32
    runs = mac.agent / "runs"
    assert (runs / "agent-sessions").is_dir() and oct(runs.stat().st_mode & 0o777) == "0o700"
    assert oct((mac.here.parent / R.STATE_NAME).stat().st_mode & 0o777) == "0o600"


def test_size_comes_from_control_json(tmp_path):
    m = Mac(tmp_path, gib=8)
    m.step()
    assert "attach 8" in m.ops.calls


def test_reset_after_an_allocation_released(mac):
    mac.swapped()
    mac.ops.is_mounted = True
    mac.release()
    out = mac.step()
    assert mac.ops.calls == ["pause", "status", "status", "unmount", "detach"] + SWAP[3:]
    assert out["resets_24h"] == 1 and out["mounted"] is True
    mac.ops.calls.clear()
    assert mac.step()["resets_24h"] == 1 and mac.ops.calls == []           # nothing new released


def test_no_reset_without_an_allocation_released(mac):
    mac.swapped()
    mac.ops.is_mounted = True
    out = mac.step()
    assert mac.ops.calls == [] and out["resets_24h"] == 0 and "peak_used_gib" in out


def test_a_release_seen_while_busy_is_kept_for_the_next_idle_tick(mac):
    mac.swapped()
    mac.ops.is_mounted = True
    mac.release()
    assert mac.step(jobs=1)["skip"] == "not_idle" and mac.ops.calls == []
    mac.step()
    assert "detach" in mac.ops.calls


def test_a_job_running_after_the_pause_resumes_and_waits(mac):
    mac.swapped()
    mac.ops.is_mounted = True
    mac.release()
    mac.ops.running_polls = 10_000
    out = mac.step()
    assert out["skip"] == "job_running" and mac.ops.calls[0] == "pause" and mac.ops.calls[-1] == "resume"
    assert "unmount" not in mac.ops.calls and "detach" not in mac.ops.calls and out["alerts"] == []


def test_failure_rolls_back_resumes_and_alerts(mac):
    mac.ops.fail_at = "format"
    out = mac.step()
    assert mac.ops.calls[-1] == "resume" and "unmount" in mac.ops.calls and "detach" in mac.ops.calls
    assert mac.ops.is_mounted is False and (mac.agent / "runs" / "agent-sessions").is_dir()
    assert out["alerts"] == [{"key": "ramdisk_failed", "severity": "warning", "title": R.TITLE, "message": R.MESSAGE}]
    mac.ops.fail_at, mac.ops.calls = None, []
    assert mac.step(60)["skip"] == "retry_wait" and mac.ops.calls == []   # not every minute
    out = mac.step(R.RETRY_S)
    assert out["mounted"] is True and out["alerts"] == []


def test_a_device_that_is_not_a_ram_disk_is_never_detached(mac):
    mac.swapped()
    mac.ops.is_mounted, mac.ops.ram = True, set()
    mac.release()
    out = mac.step()
    assert "detach" not in mac.ops.calls and mac.ops.calls[-1] == "resume" and out["alerts"]


def test_memory_guard_blocks_the_swap_in(mac):
    mac.ops.free = 24
    out = mac.step()
    assert out["skip"] == "memory_low" and mac.ops.calls == [] and out["mounted"] is False
    assert "memory_low" in (mac.here.parent / R.LOG_NAME).read_text()
    mac.ops.free = 25
    assert mac.step()["mounted"] is True


def test_maintenance_marker_skips(mac):
    (mac.home / "sandbox-maintenance.json").write_text(json.dumps({"until": NOW + 7200, "reason": "x", "owner": "bl-autofix", "set_at": NOW}))
    assert mac.step()["skip"] == "maintenance" and mac.ops.calls == []


def test_stale_status_skips(mac):
    mac.t += 600
    assert R.step(mac.home, mac.here, {}, mac.t, ops=mac.ops, agent=mac.agent)["skip"] == "not_idle"
    assert mac.ops.calls == []


def test_block_carries_no_paths_or_ids(mac):
    s = json.dumps(mac.step())
    assert str(mac.agent) not in s and "/Users" not in s and "host" not in s


def test_dry_run_changes_and_writes_nothing(mac):
    out = R.step(mac.home, mac.here, {}, NOW + 60, dry=True, ops=mac.ops, agent=mac.agent)
    assert out["enabled"] is True and mac.ops.calls == []
    assert not (mac.here.parent / R.STATE_NAME).exists()
