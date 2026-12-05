"""The Mac-side Sandbox watch (client/bloom_sandbox_watch.py): opt-in, detection, hold time, cooldowns, daily caps, the
maintenance marker, the commands it may build, the link read from enroll.json, and what the snapshot field may carry.
Everything runs on fakes: no process is started, nothing outside tmp_path is touched."""
import json
import os
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "client"))
sys.path.insert(0, str(HERE.parent / "lib"))
import bloom_sandbox_watch as W  # noqa: E402

NOW = 1_800_000_000.0
HOST = "host-AAAA-1111-SECRET"
LINK = "https://darkbloom.dev/device?code=ABCD-1234"
BAD_LOG = '2026-12-01T00:00:00Z agent_starting v1\n2026-12-01T00:00:05Z app_attest_key_unusable\n'
AGENT_JSON = {"workers": {"linux_arm64": {"slots": 2}, "macos_arm64": {"slots": 1}}, "disks": []}


class FakeOps:
    def __init__(self):
        self.launched, self.running, self.term, self.kicks, self.q = [], False, 0, 0, ["100", None, "200"]
        self.launch_result = "LAUNCHED"

    def setup_running(self):
        return self.running

    def launch(self, linux, macos):
        if self.running:
            return "BUSY"
        self.launched.append((linux, macos))
        return self.launch_result

    def agent_pid(self):
        return self.q.pop(0) if len(self.q) > 1 else self.q[0]

    def term_agent(self):
        self.term += 1

    def kickstart(self):
        self.kicks += 1

    def sleep(self, s):
        pass


class Mac:
    """A fake Mac: ~/.darkbloom, the Sandbox agent folder, and the client folder with its control.json."""
    def __init__(self, tmp, heal=True):
        self.home, self.agent, self.here = tmp / "home", tmp / "Sandbox" / "agent", tmp / "support" / "client"
        for d in (self.home, self.agent, self.here):
            d.mkdir(parents=True)
        (self.here / "control.json").write_text(json.dumps({"sandbox_heal": heal}))
        self.ops, self.t = FakeOps(), NOW
        self.log(BAD_LOG)
        self.write("agent.json", AGENT_JSON)
        self.write("process.json", {"pid": 4242})
        self.write("enroll.json", {"host_id": HOST})
        self.status({"updated_at": NOW, "session": "connected", "mode": "accepting", "jobs_running": 0,
                     "slots": {"linux": {"free": 2, "total": 2}}})

    def write(self, name, obj):
        (self.agent / name).write_text(json.dumps(obj))

    def log(self, text):
        (self.agent / "agent.log").write_text(text)

    def status(self, obj):
        self.write("status.json", obj)
        os.utime(self.agent / "status.json", (self.t, self.t))

    def step(self, dt=0.0, **kw):
        self.t += dt
        os.utime(self.agent / "status.json", (self.t, self.t))
        return W.step(self.home, self.here, {}, self.t, ops=self.ops, agent=self.agent, alive=lambda p: True, **kw)

    def keys(self, out):
        return {a["key"] for a in out["alerts"]}


@pytest.fixture
def mac(tmp_path):
    return Mac(tmp_path)


# ---------------------------------------------------------------- opt-in
@pytest.mark.parametrize("cfg", [None, {"sandbox_heal": False}, {"sandbox_heal": "yes"}, {"auto_restore": True}, "junk"])
def test_off_does_nothing_at_all(tmp_path, monkeypatch, cfg):
    m = Mac(tmp_path)
    if cfg is None:
        (m.here / "control.json").unlink()
    else:
        (m.here / "control.json").write_text(json.dumps(cfg))
    reads = []
    real = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: (reads.append(str(self)), real(self, *a, **k))[1])
    out = m.step(1000)
    assert out == {"enabled": False, "alerts": [], "reenroll": {"state": "off", "tries_24h": 0}}
    assert [r for r in reads if not r.endswith("control.json")] == []   # nothing but the switch was read
    assert not (m.here.parent / W.STATE_NAME).exists()
    assert m.ops.launched == [] and m.ops.term == 0 and m.ops.kicks == 0


def test_not_installed_is_quiet(tmp_path):
    (tmp_path / "support" / "client").mkdir(parents=True)
    (tmp_path / "support" / "client" / "control.json").write_text('{"sandbox_heal": true}')
    out = W.step(tmp_path / "home", tmp_path / "support" / "client", {}, NOW, ops=FakeOps(), agent=tmp_path / "none" / "agent",
                 plist=str(tmp_path / "no.plist"))
    assert out == {"enabled": True, "alerts": [], "reenroll": {"state": "idle", "tries_24h": 0}}


# ---------------------------------------------------------------- re-enroll
def test_reenroll_waits_for_the_hold_then_starts_once(mac):
    out = mac.step()
    assert "app_attest" in mac.keys(out) and out["reenroll"]["state"] == "holding"
    assert mac.step(299)["reenroll"]["state"] == "holding" and mac.ops.launched == []
    out = mac.step(1)                                              # 300 s held
    assert mac.ops.launched == [(2, 1)]                            # slots from agent.json
    assert out["reenroll"] == {"state": "running", "tries_24h": 1}
    mac.ops.running = True
    mac.step(60)
    assert mac.ops.launched == [(2, 1)]                            # one at a time


def test_a_session_after_the_failure_clears_it(mac):
    mac.log(BAD_LOG + "2026-12-01T00:00:09Z session_established id=1\n")
    out = mac.step(1000)
    assert "app_attest" not in mac.keys(out) and out["reenroll"]["state"] == "idle" and mac.ops.launched == []


def test_link_and_code_come_from_enroll_json(mac):
    mac.step()
    mac.step(300)
    mac.ops.running = True
    mac.write("enroll.json", {"host_id": HOST, "state": "waiting_for_approval", "user_code": "ABCD-1234",
                              "verification_uri_complete": LINK, "updated_at": mac.t})
    out = mac.step(30)
    assert out["reenroll"] == {"state": "approval", "tries_24h": 1, "code": "ABCD-1234", "link": LINK}


def test_a_foreign_link_or_stale_enroll_file_is_ignored(mac):
    mac.step()
    mac.step(300)
    mac.ops.running = True
    mac.write("enroll.json", {"state": "waiting_for_approval", "user_code": "ABCD-1234",
                              "verification_uri_complete": "https://evil.example/device?code=ABCD-1234", "updated_at": mac.t})
    assert "code" not in mac.step(30)["reenroll"]
    mac.write("enroll.json", {"state": "waiting_for_approval", "user_code": "ABCD-1234",
                              "verification_uri_complete": LINK, "updated_at": mac.t - 7200})
    assert "code" not in mac.step(30)["reenroll"]


def test_cooldown_after_a_failed_try_then_a_second_try(mac):
    mac.step()
    mac.step(300)
    assert len(mac.ops.launched) == 1
    out = mac.step(60)                                             # setup exited without enrolling
    assert out["reenroll"]["state"] == "cooldown"
    assert mac.step(60 * 20)["reenroll"]["state"] in ("holding", "cooldown") and len(mac.ops.launched) == 1
    mac.step(200)                                                  # still inside 30 min of the first launch
    assert len(mac.ops.launched) == 1
    mac.step(600)                                                  # past it and held again
    assert len(mac.ops.launched) == 2


def test_at_most_six_tries_in_24_hours(mac):
    mac.step()
    mac.step(300)
    for _ in range(40):
        mac.step(60)
        mac.step(1900)
    assert len(mac.ops.launched) == W.MAX_TRIES
    out = mac.step(60)
    assert out["reenroll"]["state"] == "capped" and "reenroll_cap" in mac.keys(out)
    out = mac.step(25 * 3600)                                      # the window rolls
    assert len(mac.ops.launched) == W.MAX_TRIES + 1 or out["reenroll"]["state"] in ("holding", "running")


def test_someone_elses_maintenance_marker_holds_the_reenroll(mac):
    mac.step()
    (mac.home / "sandbox-maintenance.json").write_text(json.dumps({"until": mac.t + 7200, "reason": "update", "owner": "penn", "set_at": mac.t}))
    out = mac.step(600)
    assert out["reenroll"]["state"] == "held" and mac.ops.launched == [] and out["maintenance"] is True
    assert "app_attest" not in mac.keys(out)                      # quiet during maintenance


def test_a_failed_launch_counts_and_cools_down(mac):
    mac.ops.launch_result = "ERROR"
    mac.step()
    out = mac.step(300)
    assert out["reenroll"]["state"] == "cooldown" and out["reenroll"]["tries_24h"] == 1


def test_unknown_slots_never_launch(mac):
    mac.write("agent.json", {})
    mac.step()
    out = mac.step(600)
    assert mac.ops.launched == [] and out["reenroll"]["state"] == "held"


def test_dry_run_reports_but_runs_and_writes_nothing(mac):
    mac.step(dry=True)
    out = mac.step(600, dry=True)
    assert "app_attest" in mac.keys(out) and mac.ops.launched == []
    assert not (mac.here.parent / W.STATE_NAME).exists()


# ---------------------------------------------------------------- slot recovery
def recov(mac):
    mac.log("2026-12-01T00:00:00Z agent_starting v1\n2026-12-01T00:00:01Z slot_needs_recovery profile=linux slot=1\n")
    snap = mac.agent / "controller" / "slot-1" / "runtime.snapshot"
    snap.parent.mkdir(parents=True, exist_ok=True)
    snap.write_text("x")
    return snap


def test_slot_recovery_limits_and_cooldown(mac):
    snap = recov(mac)
    mac.step()
    assert mac.ops.term == 1 and mac.ops.kicks == 1 and not snap.exists()   # first try
    assert (mac.agent.parent / "recovery-backup-20271215-024000-auto").parent.exists()
    out = mac.step(1000)                                           # marker over, cooldown still on
    assert mac.ops.term == 1 and "slots_recovery" in mac.keys(out)
    snap.write_text("x")
    mac.ops.q = ["100", None, "200"]
    mac.step(1000)                                                 # 30 min after the first
    assert mac.ops.term == 2
    mac.ops.q = ["100", None, "200"]
    out = mac.step(2000)
    assert mac.ops.term == 2                                       # the daily limit
    assert "autofix_limit" in mac.keys(out)


def test_slot_recovery_never_with_jobs_or_stale_status_or_marker(mac):
    recov(mac)
    mac.status({"updated_at": mac.t, "session": "connected", "mode": "accepting", "jobs_running": 1})
    mac.step()
    assert mac.ops.term == 0
    mac.status({"updated_at": mac.t, "session": "connected", "mode": "accepting", "jobs_running": 0})
    (mac.home / "sandbox-maintenance.json").write_text(json.dumps({"until": mac.t + 3600, "reason": "x", "owner": "penn", "set_at": mac.t}))
    mac.step(1)
    assert mac.ops.term == 0
    (mac.home / "sandbox-maintenance.json").unlink()
    os.utime(mac.agent / "status.json", (mac.t - 500, mac.t - 500))     # 500 s old: step() would refresh it, so call W.step directly
    mac.status({"updated_at": mac.t - 500, "jobs_running": 0})
    os.utime(mac.agent / "status.json", (mac.t - 500, mac.t - 500))
    W.step(mac.home, mac.here, {}, mac.t, ops=mac.ops, agent=mac.agent, alive=lambda p: True)
    assert mac.ops.term == 0


def test_slot_recovery_waits_out_the_version_grace(mac):
    recov(mac)
    (mac.home / "provider-run.json").write_text(json.dumps({"version": "1.0"}))
    mac.step()
    mac.ops.term = 0
    (mac.home / "provider-run.json").write_text(json.dumps({"version": "1.1"}))
    mac.step(600)
    assert mac.ops.term == 0                                       # inside the 30 min grace
    mac.step(1900)
    assert mac.ops.term == 1


# ---------------------------------------------------------------- what may run
def test_the_setup_command_is_exactly_this():
    argv = W.setup_argv("/x/darkbloom", 3, 2)
    assert argv == ["/x/darkbloom", "sandbox", "setup", "--yes", "--no-browser", "--linux-slots", "3", "--macos-slots", "2"]


def test_no_forbidden_command_is_ever_built(tmp_path):
    paths = W.Paths(tmp_path / "home", tmp_path / "S" / "agent")
    ran = []

    class R:
        stdout = ""

    ops = W.RealOps(paths, run=lambda a, **k: (ran.append(list(a)), R())[1],
                    popen=lambda a, **k: ran.append(list(a)), sleep=lambda s: None)
    ops.launch(2, 1)
    ops.term_agent()
    ops.kickstart()
    ops.agent_pid()
    flat = [" ".join(map(str, a)) for a in ran]
    launches = [a for a in ran if "setup" in a]
    assert launches and all("--force" not in a and "start" not in a for a in launches)
    for line in flat:
        for bad in ("--force", " start", "provider", "report", "uninstall", "pause", "ssh"):
            assert bad not in line.replace("pgrep -f", ""), (bad, line)
    assert all(isinstance(a, list) for a in ran)                    # argv lists, never a shell string


def test_a_busy_setup_is_not_launched_again(tmp_path):
    paths = W.Paths(tmp_path / "home", tmp_path / "S" / "agent")
    popen = []

    class R:
        stdout = "123\n"

    ops = W.RealOps(paths, run=lambda a, **k: R(), popen=lambda a, **k: popen.append(a))
    assert ops.launch(1, 1) == "BUSY" and popen == []


# ---------------------------------------------------------------- what leaves the Mac
def test_the_snapshot_field_never_carries_ids_paths_or_keys(mac):
    mac.write("process.json", {"pid": 4242, "version": "9.9.9"})
    mac.step()
    mac.step(300)
    mac.ops.running = True
    mac.write("enroll.json", {"host_id": HOST, "state": "waiting_for_approval", "user_code": "ABCD-1234",
                              "verification_uri_complete": LINK, "updated_at": mac.t, "attestation_key": "KEY-SECRET"})
    mac.write("status.json", {"updated_at": mac.t, "session": "connected", "jobs_running": 0, "host_id": HOST})
    out = mac.step(30)
    text = json.dumps(out)
    state = json.loads((mac.here.parent / W.STATE_NAME).read_text())
    for secret in (HOST, str(mac.home), str(mac.agent), str(mac.here), "KEY-SECRET", state["salt"]):
        assert secret not in text, secret
    assert set(out) <= {"enabled", "alerts", "reenroll", "maintenance", "last_fix", "held"}
    assert (mac.here.parent / W.STATE_NAME).stat().st_mode & 0o777 == 0o600
    assert HOST not in json.dumps(state)                           # the state file holds only a salted hash


def test_a_host_change_is_reported_without_either_id(mac):
    mac.log("")
    mac.step()
    mac.write("enroll.json", {"host_id": "host-BBBB-2222"})
    out = mac.step(60)
    assert "host_id_changed" in mac.keys(out)
    assert "host-" not in json.dumps(out)


# ---------------------------------------------------------------- review fixes (PR 57)
BAD_LINKS = ["https://evil.example\\@darkbloom.dev/device?code=ABCD-1234",
             "https://evil.example\\.darkbloom.dev/device?code=ABCD-1234",
             "https://user@darkbloom.dev/device?code=ABCD-1234",
             "https://darkbloom.dev:8443/device?code=ABCD-1234",
             "https://darkbloom.dev/device?code=ABCD-1234 x",
             "https://darkbloom.dev/dev\nice?code=ABCD-1234",
             "https://darkbloom.dev/device\t?code=ABCD-1234",
             "https://darkbloom.dev.evil.example/device?code=ABCD-1234",
             "https://DARKBLOOM.dev/device?code=ABCD-1234",
             "http://darkbloom.dev/device?code=ABCD-1234"]


@pytest.mark.parametrize("url", BAD_LINKS)
def test_link_check_rejects_userinfo_backslash_whitespace_and_other_hosts(mac, url):
    assert not W._darkbloom_url(url)
    mac.write("enroll.json", {"state": "waiting_for_approval", "user_code": "ABCD-1234",
                              "verification_uri_complete": url, "updated_at": mac.t})
    assert W.parse_enroll(json.loads((mac.agent / "enroll.json").read_text()), mac.t) is None
    assert W.parse_reenroll_log("Open " + url.replace(" ", "").replace("\n", "")) ["links"] == [] or "\\" not in url


def test_the_good_link_still_passes():
    assert W._darkbloom_url(LINK)


def test_the_real_device_link_host_passes():
    """Darkbloom's setup prints its device link on api-sandbox.darkbloom.dev; a subdomain must pass or no approval link is sent."""
    url = "https://api-sandbox.darkbloom.dev/device?code=ABCD-1234"
    assert W._darkbloom_url(url)
    assert W.parse_reenroll_log("Approve this Mac in your browser:\n  " + url + "\n")["links"] == [("ABCD-1234", url)]


def _run_to_running(mac):
    mac.step()
    mac.step(300)
    mac.ops.running = True


def test_a_run_is_capped_the_marker_stops_renewing_and_the_stuck_alert_is_raised(mac):
    _run_to_running(mac)
    for _ in range(W.RUN_MAX_S // 60 - 2):
        out = mac.step(60)
    assert out.get("maintenance") is True and "reenroll_stuck" not in mac.keys(out)
    out = mac.step(180)                                            # past the cap, setup still alive
    assert "reenroll_stuck" in mac.keys(out) and "maintenance" not in out
    assert out["reenroll"]["state"] == "held"
    out = mac.step(60)
    assert "reenroll_stuck" in mac.keys(out) and "maintenance" not in out and "app_attest" in mac.keys(out)
    assert len(mac.ops.launched) == 1
    mac.ops.running = False                                        # setup finally ends: stuck alert goes, the normal flow resumes
    out = mac.step(60)
    assert "reenroll_stuck" not in mac.keys(out)


def test_hidden_alerts_are_listed_as_held(mac):
    def status(version):
        mac.write("status.json", {"updated_at": mac.t, "session": "connected", "mode": "accepting", "jobs_running": 0,
                                  "disks": [{"state": "offline"}], "version": version})
    mac.log("")
    status("1.0")
    assert "disk_offline" in mac.keys(mac.step())
    W.set_marker(W.Paths(mac.home, mac.agent), 600, "x", "someone", mac.t)
    out = mac.step(10)
    assert "disk_offline" not in mac.keys(out) and "disk_offline" in out["held"] and out["maintenance"] is True
    (mac.home / W.MARKER_NAME).unlink()
    status("2.0")                                                  # version change: 30 min grace, no maintenance flag
    out = mac.step(1)
    assert "disk_offline" not in mac.keys(out) and "disk_offline" in out["held"] and "maintenance" not in out


def test_host_id_changed_stays_up_for_the_latch_period(mac):
    mac.log("")
    mac.step()
    mac.write("enroll.json", {"host_id": "host-BBBB-2222"})
    assert "host_id_changed" in mac.keys(mac.step(60))
    for _ in range(W.HOST_LATCH_S // 60 - 2):
        assert "host_id_changed" in mac.keys(mac.step(60))
    out = mac.step(W.HOST_LATCH_S)
    assert "host_id_changed" not in mac.keys(out)


def test_two_host_changes_far_apart_are_both_reported_for_the_full_latch(mac):
    mac.log("")
    mac.status({"updated_at": NOW, "session": "connecting", "mode": "accepting", "jobs_running": 0})
    mac.step()
    mac.write("enroll.json", {"host_id": "host-BBBB-2222"})
    assert "host_id_changed" in mac.keys(mac.step(60))              # the first change is reported, no session ever follows
    assert "host_id_changed" not in mac.keys(mac.step(W.HOST_CHANGE_WINDOW_S + 60))   # the window expires with the old latch still stored
    mac.write("enroll.json", {"host_id": "host-CCCC-3333"})
    assert "host_id_changed" in mac.keys(mac.step(60))
    mac.status({"updated_at": mac.t, "session": "connected", "mode": "accepting", "jobs_running": 0})
    for _ in range(W.HOST_LATCH_S // 60 - 2):
        assert "host_id_changed" in mac.keys(mac.step(60))          # a connected step inside the latch period does not end it early
    assert "host_id_changed" not in mac.keys(mac.step(W.HOST_LATCH_S))


def test_a_stuck_run_with_a_healthy_log_keeps_the_alert_while_setup_runs(mac):
    _run_to_running(mac)
    for _ in range(W.RUN_MAX_S // 60 + 3):
        out = mac.step(60)
    assert "reenroll_stuck" in mac.keys(out)
    mac.log("2026-12-01T00:00:00Z agent_starting v1\n2026-12-01T00:00:01Z session_established id=1\n")   # the log now looks healthy
    out = mac.step(60)
    assert "reenroll_stuck" in mac.keys(out) and out["reenroll"]["state"] == "held"
    mac.ops.running = False
    out = mac.step(60)
    assert "reenroll_stuck" not in mac.keys(out) and out["reenroll"]["state"] == "idle"


def test_the_server_table_matches_the_client_conditions():
    sys.path.insert(0, str(HERE))
    import bloom_sandbox_alerts as SA
    assert SA.KNOWN == W.CONDS


@pytest.mark.parametrize("name,val", [("status.json", {"updated_at": NOW, "session": "connected", "mode": "accepting",
                                                       "jobs_running": "x", "slots": [1, 2], "disks": 5}),
                                      ("status.json", {"updated_at": NOW, "slots": {"linux": "x", "mac": None}, "disks": "no"}),
                                      ("process.json", [1, 2]), ("enroll.json", [1]), ("agent.json", [1]),
                                      ("agent.json", {"workers": [], "disks": 3}), ("agent.json", {"disks": {"a": 1}}),
                                      ("agent.json", {"workers": {"linux_arm64": {"slots": 1e999}, "macos_arm64": {"slots": 1}}})])
def test_a_malformed_field_never_drops_the_block(mac, name, val):
    mac.write(name, val)
    os.utime(mac.agent / "status.json", (mac.t, mac.t))
    (mac.home / "provider-run.json").write_text("[1]")
    out = mac.step(1)
    assert out["enabled"] is True and "reenroll" in out and isinstance(out["alerts"], list)


def test_every_field_malformed_at_once_and_provider_run_a_list(mac):
    mac.write("status.json", [1])
    mac.write("process.json", [1])
    mac.write("enroll.json", [1])
    mac.write("agent.json", [1])
    (mac.home / "provider-run.json").write_text('["x"]')
    out = mac.step(1)
    assert out["enabled"] is True and "status_stale" in mac.keys(out)


def test_zero_slots_in_agent_json_use_the_saved_good_counts(mac):
    mac.log("2026-12-01T00:00:00Z agent_starting v1\n2026-12-01T00:00:01Z session_established id=1\n")
    mac.step()                                                     # healthy: remembers 2/1
    mac.log(BAD_LOG)
    mac.write("agent.json", {"workers": {"linux_arm64": {"slots": 0}, "macos_arm64": {"slots": 0}}, "disks": []})
    mac.step(1)
    mac.step(300)
    assert mac.ops.launched == [(2, 1)]


def test_print_never_removes_the_reenroll_marker(mac):
    mac.step()
    mac.step(300)                                                  # real run: launched, marker written
    marker = mac.home / W.MARKER_NAME
    assert marker.exists()
    mac.log(BAD_LOG + "2026-12-01T00:10:00Z session_established id=1\n")
    mac.ops.running = False
    mac.step(60, dry=True)                                   # setup gone, not enrolled: a real run would clear it
    assert marker.exists()
    before = (mac.here.parent / W.STATE_NAME).read_text()
    mac.step(60, dry=True)
    assert (mac.here.parent / W.STATE_NAME).read_text() == before


def test_uninstall_removes_the_watch_state_file():
    sh = (HERE.parent / "client" / "install.sh").read_text()
    assert 'sandbox-watch.json' in sh


# ---------------------------------------------------------------- marker owners and the per-Mac healer claim
def _claim(mac, content):
    (mac.home / W.CLAIM_NAME).write_text(content if isinstance(content, str) else json.dumps(content))


def _marker(mac):
    return json.loads((mac.home / W.MARKER_NAME).read_text())


def test_a_ledger_marker_never_carries_the_other_healers_owner(mac):
    mac.step()
    mac.step(300)                                                  # re-enroll launched, marker written
    assert _marker(mac)["owner"] == "bl-reenroll" != "reenroll"


def test_slot_recovery_marker_owner_is_ours(mac):
    recov(mac)
    mac.step()
    assert mac.ops.term == 1 and _marker(mac)["owner"] == "bl-autofix" != "autofix"


@pytest.mark.parametrize("claim", [{"healer": "bin"}, {"healer": "bloomgauge"}, {"healer": 7}, {}, [], "not json", ""])
def test_a_claim_for_another_or_invalid_gives_detect_only(mac, claim):
    _claim(mac, claim)
    out = mac.step()
    assert "app_attest" in mac.keys(out)                           # still detected and reported
    out = mac.step(300)
    assert mac.ops.launched == [] and not (mac.home / W.MARKER_NAME).exists()
    assert out["reenroll"]["state"] == "claimed"


def test_a_claim_naming_the_ledger_or_no_claim_keeps_the_opt_in_behaviour(mac):
    _claim(mac, {"healer": "ledger"})
    mac.step()
    mac.step(300)
    assert mac.ops.launched == [(2, 1)] and _marker(mac)["owner"] == "bl-reenroll"


def test_slot_recovery_is_detect_only_under_a_foreign_claim(mac):
    _claim(mac, {"healer": "bin"})
    snap = recov(mac)
    out = mac.step()
    assert mac.ops.term == 0 and mac.ops.kicks == 0 and snap.exists() and not (mac.home / W.MARKER_NAME).exists()
    assert "slots_recovery" in mac.keys(out)


def test_clear_marker_clears_only_its_own_owner(tmp_path):
    paths = W.Paths(tmp_path, tmp_path / "agent")
    for mine, other in (("bl-autofix", "autofix"), ("bl-reenroll", "reenroll"), ("bl-reenroll", "bl-autofix")):
        W.set_marker(paths, 600, "x", other, NOW)
        W.clear_marker(paths, mine)
        assert paths.marker.exists()
        W.set_marker(paths, 600, "x", mine, NOW + 1)
        W.clear_marker(paths, mine)
        assert not paths.marker.exists()


@pytest.mark.parametrize("junk", ["not json", "[1]", "{}", "\x00\x01"])
def test_clear_marker_leaves_an_unreadable_marker_in_place(tmp_path, junk):
    paths = W.Paths(tmp_path, tmp_path / "agent")
    paths.marker.write_text(junk)
    W.clear_marker(paths, "bl-autofix")
    assert paths.marker.exists() and paths.marker.read_text() == junk


def test_detect_only_raises_no_reenroll_cap(mac):
    _claim(mac, {"healer": "bin"})
    mac.step()
    st = json.loads((mac.here.parent / W.STATE_NAME).read_text())
    st["reenroll"]["tries"] = [mac.t - 10] * W.MAX_TRIES
    (mac.here.parent / W.STATE_NAME).write_text(json.dumps(st))
    out = mac.step(600)
    assert "reenroll_cap" not in mac.keys(out) and out["reenroll"]["state"] == "claimed" and "app_attest" in mac.keys(out)


def test_detect_only_raises_no_autofix_limit(mac):
    _claim(mac, {"healer": "bin"})
    recov(mac)
    mac.step()
    st = json.loads((mac.here.parent / W.STATE_NAME).read_text())
    st["fixes"] = [mac.t - 10] * W.FIX_MAX_PER_DAY
    (mac.here.parent / W.STATE_NAME).write_text(json.dumps(st))
    out = mac.step(60)
    assert "autofix_limit" not in mac.keys(out) and "slots_recovery" in mac.keys(out)


# ---- claim file shapes: it must never hang, raise or let the ledger act
def _allows(mac):
    return W.claim_allows(W.Paths(mac.home, mac.agent))


def test_claim_fifo_does_not_hang_and_blocks(mac):
    os.mkfifo(str(mac.home / W.CLAIM_NAME))
    import signal

    def _boom(*a):
        raise TimeoutError("claim_allows blocked on a FIFO")
    old = signal.signal(signal.SIGALRM, _boom)
    signal.alarm(10)
    try:
        assert _allows(mac) is False
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def test_claim_dev_zero_symlink_blocks(mac):
    (mac.home / W.CLAIM_NAME).symlink_to("/dev/zero")
    assert _allows(mac) is False


def test_claim_deep_nesting_and_oversize_block(mac):
    c = mac.home / W.CLAIM_NAME
    c.write_text("[" * 3000)
    assert _allows(mac) is False
    c.write_text('{"healer": "ledger", "pad": "' + "x" * 8000 + '"}')
    assert _allows(mac) is False
    c.write_text('{"healer": "ledger"')
    assert _allows(mac) is False
    c.write_bytes(b'\xef\xbb\xbf{"healer": "ledger"}')
    assert _allows(mac) is False


def test_claim_directory_blocks_and_symlink_to_regular_file_works(mac):
    c = mac.home / W.CLAIM_NAME
    c.mkdir()
    assert _allows(mac) is False
    c.rmdir()
    real = mac.home / "real.json"
    real.write_text('{"healer": "ledger"}')
    c.symlink_to(real)
    assert _allows(mac) is True
    real.write_text('{"healer": "bin"}')
    assert _allows(mac) is False


def test_claim_unreadable_parent_blocks(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root ignores permissions")
    m = Mac(tmp_path)
    (m.home / W.CLAIM_NAME).write_text('{"healer": "ledger"}')
    paths = W.Paths(m.home, m.agent)
    m.home.chmod(0)
    try:
        assert W.claim_allows(paths) is False
    finally:
        m.home.chmod(0o700)


def test_no_claim_file_allows(mac):
    assert _allows(mac) is True


def _guard_block():
    text = (HERE.parent / "client" / "install.sh").read_text()
    start = text.index('if [ "$SANDBOX_HEAL" = 1 ] && { [ -e')
    return text[start:text.index("\nfi\n", start) + 4]


def _run_guard(d, setup):
    import subprocess
    die = 'die() { echo "$*" >&2; exit 1; }\n'
    env = {"DBK": str(d), "SANDBOX_HEAL": "1", "PY": sys.executable, "PATH": os.environ["PATH"]}
    return subprocess.run(["sh", "-c", die + _guard_block()], env=env, capture_output=True, text=True, timeout=20)


@pytest.mark.parametrize("kind,rc", [("bin", 1), ("ledger", 0), ("junk", 1), ("trunc", 1), ("bom", 1), ("dir", 1), ("fifo", 1),
                                     ("none", 0)])
def test_install_refuses_with_a_foreign_or_odd_claim(tmp_path, kind, rc):
    d = tmp_path / ".darkbloom"
    d.mkdir()
    c = d / "sandbox-healer.json"
    if kind in ("bin", "ledger"):
        c.write_text(json.dumps({"healer": kind}))
    elif kind == "junk":
        c.write_text("junk")
    elif kind == "trunc":
        c.write_text('{"healer": "ledger"')
    elif kind == "bom":
        c.write_bytes(b'\xef\xbb\xbf{"healer": "ledger"}')
    elif kind == "dir":
        c.mkdir()
    elif kind == "fifo":
        os.mkfifo(str(c))
    r = _run_guard(d, kind)
    assert r.returncode == rc, r.stderr
    if rc:
        assert "refused" in r.stderr and len(r.stderr.strip().splitlines()) == 1
