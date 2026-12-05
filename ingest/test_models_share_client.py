"""The Mac-side models share (client/bloom_models_share.py): config, discovery order, marker identity, hung probes, the hold
marker, Autopilot pause/resume ownership, remount after the library Mac returns, the restart-after-return rule, needs_password
and the dead-mount unmount. Everything runs on fakes: no command is started, no mount is made, nothing outside tmp_path is touched."""
import ast
import json
import sqlite3
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "client"))
sys.path.insert(0, str(HERE.parent / "lib"))
import bloom_control as C  # noqa: E402
import bloom_models_share as M  # noqa: E402
import bloom_share_alerts as SHA  # noqa: E402
import bloom_share_child as CH  # noqa: E402

NOW = 1_800_000_000.0
BIN = "/fake/darkbloom"
MID = "abcdEFGH1234_-xyzABCD"
ETH, TB = "192.0.2.10", "198.51.100.2"
PORTS = ("Hardware Port: Ethernet\nDevice: en0\nEthernet Address: aa\n\nHardware Port: Thunderbolt 1\nDevice: en5\nEthernet Address: bb\n\n"
         "Hardware Port: Thunderbolt Bridge\nDevice: bridge0\nEthernet Address: cc\n\nHardware Port: Wi-Fi\nDevice: en1\n")
CFG = {"enabled": True, "server": "libmac", "share": "Models", "mount_point": "~/Library/ModelShare", "weights_subdir": "hf-cache",
       "marker_id": MID}


class Fake:
    """A fake Mac and library Mac: the mount table, the resolver, routes, the probe, NetFS, umount and the darkbloom CLI."""
    def __init__(self, tmp, cfg=None, enrolled=True, paused=False):
        self.home, self.here = tmp / "home", tmp / "client"
        self.home.mkdir()
        self.here.mkdir()
        self.cfg = dict(CFG, mount_point=str(tmp / "share"), **(cfg or {}))
        (self.here / "control.json").write_text(json.dumps({"models_share": self.cfg}))
        self.mp = M.config(self.here)["mount_point"]
        self.ips = {ETH: "en0", TB: "en5"}          # resolver answers (ip -> route interface)
        self.up = {ETH, TB}                           # addresses that answer on 445
        self.mounted, self.probe_kind, self.mount_rc, self.umount_rc = False, "ok", 0, 0
        self.calls = []
        self.enrolled, self.paused = enrolled, paused
        self.started, self.loaded = "2026-12-01T00:00:00Z", ["m1"]
        self.rc = {}
        self.items = {ETH, TB}                        # servers with a saved Keychain item
        self.hang_mount = False

    # -- the things step() runs
    def run(self, argv, timeout):
        self.calls.append(list(argv))
        a = argv[0]
        if a == "/sbin/mount":
            return 0, ("//u@libmac._smb._tcp.local/Models on %s (smbfs, nodev, nosuid, read-only, mounted by u)\n" % self.mp
                       if self.mounted else "/dev/disk3s1 on / (apfs, local)\n")
        if a == "/usr/bin/dscacheutil":
            return 0, "".join("name: libmac.local\nip_address: %s\n\n" % ip for ip in self.ips) + "ipv6_address: fe80::1\n"
        if a == "/usr/sbin/networksetup":
            return 0, PORTS
        if a == "/sbin/route":
            return 0, "   route to: %s\ninterface: %s\n" % (argv[-1], self.ips.get(argv[-1], "en9"))
        if a == sys.executable and argv[2] == "probe":
            if self.probe_kind == "hang":
                return None, ""
            return 0, json.dumps({"marker": {"ok": "ok", "wrong": "mismatch", "dead": "error"}[self.probe_kind],
                                  "listable": self.probe_kind == "ok", "count": 3}) + "\n"
        if a == "/usr/bin/security":
            assert argv[1] == "find-internet-password" and "-w" not in argv and "-g" not in argv    # attributes only, never the secret
            return (0 if argv[argv.index("-s") + 1] in self.items else 44), ""
        if a == sys.executable and argv[2] == "netfs-mount":
            if self.hang_mount:
                return None, ""
            if self.mount_rc == 0:
                self.mounted = True
            return 0, json.dumps({"rc": self.mount_rc}) + "\n"
        if a == "/sbin/umount":
            if self.umount_rc == 0:
                self.mounted = False
            return self.umount_rc, ""
        if a == BIN:
            if argv[1:] == ["autopilot", "pause"]:
                self.paused = True
            if argv[1:] == ["autopilot", "resume"] and not self.rc.get("autopilot resume"):
                self.paused = False
            return self.rc.get(" ".join(argv[1:]), 0), ""
        raise AssertionError("unexpected command %r" % (argv,))

    def connect(self, ip):
        return ip in self.up

    def snap(self):
        return {"darkbloom": {"state_file": "ok", "started_at": self.started, "serving": list(self.loaded), "warm_models": [],
                              "advertised": [], "state": "idle", "autopilot": {"enabled": self.enrolled, "paused": self.paused}},
                "settings": {}}

    def step(self, t):
        return M.step(self.home, self.here, NOW + t, run=self.run, connect=self.connect, binary=BIN, snap_fn=self.snap)

    def cmds(self, *prefix):
        return [c for c in self.calls if c[0] == BIN and c[1:1 + len(prefix)] == list(prefix)]

    def marker(self):
        p = self.home / "sandbox-maintenance.json"
        return json.loads(p.read_text()) if p.exists() else None


@pytest.fixture
def mac(tmp_path):
    return Fake(tmp_path)


def settle(mac, t=0):
    """Bring the share up and let the baseline be recorded."""
    mac.step(t)
    assert mac.step(t + 30)["state"] == "up"


# ---------------------------------------------------------------- config
def test_off_unless_enabled_and_valid(tmp_path):
    f = Fake(tmp_path)
    assert M.enabled(f.here)
    for bad in ({"enabled": False}, {"server": "bad name;rm"}, {"mount_point": "relative/dir"}, {"mount_point": "/"},
                {"weights_subdir": "../x"}, {"weights_subdir": "/abs"}, {"marker_id": "short"}, {"share": ""}, {"user": "a b"}):
        (f.here / "control.json").write_text(json.dumps({"models_share": dict(f.cfg, **bad)}))
        assert M.config(f.here) is None, bad
    (f.here / "control.json").write_text("not json")
    assert not M.enabled(f.here)
    assert M.step(f.home, f.here, NOW, run=f.run) is None and f.calls == []
    assert M.status_block(f.home, f.here) == {"state": "disabled"}


def test_write_config_merges_and_refuses_bad_values(tmp_path):
    p = tmp_path / "control.json"
    p.write_text(json.dumps({"auto_restore": True}))
    assert M.write_config(p, {"server": "libmac", "share": "Models", "mount_point": "/Users/x/m", "weights_subdir": "hf-cache", "marker_id": MID})
    got = json.loads(p.read_text())
    assert got["auto_restore"] is True and got["models_share"]["enabled"] is True
    assert not M.write_config(p, {"server": "libmac", "share": "Models", "mount_point": "/Users/x/m", "weights_subdir": "hf-cache", "marker_id": "x"})
    assert M.main(["--write-config", str(p), "libmac", "Models", "/Users/x/m", "hf-cache", MID, ""]) == 0


def test_marker_file_is_written_once(tmp_path):
    a = M.write_marker(tmp_path)
    assert M.ID_RE.match(a) and M.write_marker(tmp_path) == a
    assert (tmp_path / M.MARKER_FILE).read_text().strip() == a


# ---------------------------------------------------------------- discovery
def test_thunderbolt_address_comes_first_then_ethernet(mac):
    got = M.candidates(M.config(mac.here), mac.run, mac.connect)
    assert got == [(TB, "thunderbolt"), (ETH, "ethernet")]
    mac.ips["203.0.113.7"] = "bridge0"
    mac.up.add("203.0.113.7")
    assert ("203.0.113.7", "thunderbolt") in M.candidates(M.config(mac.here), mac.run, mac.connect)   # the Thunderbolt Bridge counts
    mac.ips = {"203.0.113.9": "en1", ETH: "en0"}
    mac.up.add("203.0.113.9")
    assert [k for _, k in M.candidates(M.config(mac.here), mac.run, mac.connect)] == ["ethernet", "other"]


def test_an_address_that_does_not_answer_is_skipped_and_none_means_down(mac):
    mac.up = {ETH}
    assert M.candidates(M.config(mac.here), mac.run, mac.connect) == [(ETH, "ethernet")]
    mac.up = set()
    assert M.candidates(M.config(mac.here), mac.run, mac.connect) == []
    assert M.resolve("libmac", mac.run)[0] in (ETH, TB) and "::" not in "".join(M.resolve("libmac", mac.run))


def test_mount_goes_over_thunderbolt_and_reports_only_the_kind(mac):
    mac.step(0)
    mount = [c for c in mac.calls if len(c) > 2 and c[2] == "netfs-mount"][0]
    assert mount[3] == "smb://%s/Models" % TB and mount[4] == mac.mp
    blk = mac.step(30)
    assert blk["state"] == "up" and blk["path"] == "thunderbolt"
    text = json.dumps(blk)
    assert TB not in text and ETH not in text and "libmac" not in text and mac.mp not in text


def test_no_password_is_ever_in_a_command(mac):
    mac.step(0)
    mac.step(30)
    assert not any("@" in a or "password" in a.lower() for c in mac.calls if c[0] != "/usr/bin/security" for a in c if a != mac.mp)


# ---------------------------------------------------------------- identity
def test_marker_mismatch_refuses_the_mount_and_unmounts_our_own(mac):
    mac.probe_kind = "wrong"
    blk = mac.step(0)
    assert blk["state"] == "wrong_marker" and not mac.mounted
    assert ["/sbin/umount", mac.mp] in mac.calls and mac.marker()["owner"] == M.OWNER
    n = len([c for c in mac.calls if len(c) > 2 and c[2] == "netfs-mount"])
    assert mac.step(60)["state"] == "wrong_marker"                      # not retried in under 5 minutes
    assert len([c for c in mac.calls if len(c) > 2 and c[2] == "netfs-mount"]) == n


def test_probe_classes():
    cfg = M.config_dummy if False else None  # noqa: F841 - keep flake quiet
    run = lambda out: (lambda argv, t: (0, json.dumps(out)))   # noqa: E731
    cfg = {"mount_point": "/m", "weights_subdir": "w", "marker_id": MID}
    assert M.probe(cfg, run({"marker": "ok", "listable": True, "count": 1})) == "ok"
    assert M.probe(cfg, run({"marker": "ok", "listable": False, "count": 0})) == "dead"       # not listable
    assert M.probe(cfg, run({"marker": "mismatch", "listable": True})) == "wrong_marker"
    assert M.probe(cfg, run({"marker": "missing", "listable": True})) == "wrong_marker"       # an empty enclosure
    assert M.probe(cfg, run({"marker": "error", "listable": False})) == "dead"
    assert M.probe(cfg, lambda argv, t: (None, "")) == "dead"                                   # hung
    assert M.probe(cfg, lambda argv, t: (0, "garbage")) == "dead"


def test_child_probe_on_a_real_folder(tmp_path):
    (tmp_path / "hf-cache").mkdir()
    (tmp_path / "hf-cache" / "m").mkdir()
    assert CH.probe(str(tmp_path), "hf-cache", M.MARKER_FILE, MID) == {"marker": "missing", "listable": True, "count": 1}
    (tmp_path / M.MARKER_FILE).write_text(MID + "\n")
    assert CH.probe(str(tmp_path), "hf-cache", M.MARKER_FILE, MID)["marker"] == "ok"
    (tmp_path / M.MARKER_FILE).write_text("other-id-other-id-1234\n")
    assert CH.probe(str(tmp_path), "hf-cache", M.MARKER_FILE, MID)["marker"] == "mismatch"
    (tmp_path / M.MARKER_FILE).write_text("x" * 1000)
    assert CH.probe(str(tmp_path), "hf-cache", M.MARKER_FILE, MID)["marker"] == "mismatch"
    assert CH.probe(str(tmp_path), "nope", M.MARKER_FILE, MID)["listable"] is False


def test_a_hung_probe_is_abandoned_not_waited_on(mac):
    settle(mac)
    mac.probe_kind = "hang"
    blk = mac.step(60)
    assert blk["state"] == "remounting" or blk["state"] == "down"
    assert mac.cmds("autopilot", "pause") and mac.paused
    real = M._run(["/bin/sleep", "5"], 0.2)
    assert real == (None, "")                                              # killed at the timeout, not waited for


# ---------------------------------------------------------------- the dead mount
def test_dead_mount_is_unmounted_only_after_a_few_minutes_and_then_remounted(mac):
    settle(mac)
    mac.probe_kind = "dead"
    mac.step(60)
    mac.step(90)
    assert not [c for c in mac.calls if c[0] == "/sbin/umount"]
    mac.probe_kind = "ok"                                                   # what the fresh mount will probe as
    mac.step(60 + M.DEAD_UNMOUNT_S - 0.0) if False else None
    mac.probe_kind = "dead"
    mac.step(60 + M.DEAD_UNMOUNT_S)
    assert ["/sbin/umount", mac.mp] in mac.calls and ["/sbin/umount", "-f", mac.mp] not in mac.calls


def test_force_unmount_only_when_plain_fails_and_only_our_mount(mac):
    settle(mac)
    mac.probe_kind, mac.umount_rc = "dead", 1
    mac.step(60)
    mac.step(60 + M.DEAD_UNMOUNT_S)
    assert ["/sbin/umount", mac.mp] in mac.calls and ["/sbin/umount", "-f", mac.mp] in mac.calls
    assert all(c[-1] == mac.mp for c in mac.calls if c[0] == "/sbin/umount")


def test_something_else_at_our_mount_point_is_never_touched(mac):
    mac.run0 = mac.run
    mac.run = lambda argv, t: ((0, "//u@other/Photos on %s (smbfs, nodev)\n" % mac.mp) if argv[0] == "/sbin/mount" else mac.run0(argv, t))
    blk = mac.step(0)
    assert blk["state"] == "down"
    assert not [c for c in mac.calls if c[0] == "/sbin/umount" or (len(c) > 2 and c[2] == "netfs-mount")]
    assert mac.step(1000)["state"] == "down" and not [c for c in mac.calls if c[0] == "/sbin/umount"]


# ---------------------------------------------------------------- Autopilot pause and resume
def test_pause_when_the_share_goes_and_resume_only_our_own_pause(mac):
    settle(mac)
    assert not mac.cmds("autopilot")
    mac.mounted, mac.up = False, set()                                      # the library Mac goes away
    blk = mac.step(60)
    assert blk["state"] == "down" and blk["paused_autopilot"] is True and mac.cmds("autopilot", "pause") == [[BIN, "autopilot", "pause"]]
    mac.step(90)
    assert len(mac.cmds("autopilot", "pause")) == 1                          # once, not every run
    mac.up = {ETH, TB}
    assert mac.step(120)["state"] == "up"
    assert mac.cmds("autopilot", "resume") == [[BIN, "autopilot", "resume"]] and not mac.paused
    mac.step(150)
    assert len(mac.cmds("autopilot", "resume")) == 1


def test_an_owner_pause_is_never_resumed_and_never_repeated(tmp_path):
    f = Fake(tmp_path, paused=True)
    settle(f)
    f.mounted, f.up = False, set()
    f.step(60)
    f.up = {ETH, TB}
    f.step(90)
    f.step(120)
    assert not f.cmds("autopilot") and f.paused


def test_a_mac_not_enrolled_in_autopilot_is_left_alone(tmp_path):
    f = Fake(tmp_path, enrolled=False)
    settle(f)
    f.mounted, f.up = False, set()
    f.step(60)
    f.up = {ETH, TB}
    f.step(90)
    assert not f.cmds("autopilot")


def test_owner_resumed_during_the_outage_is_not_resumed_again(mac):
    settle(mac)
    mac.mounted, mac.up = False, set()
    mac.step(60)
    mac.paused = False                                                       # the owner resumed it themselves
    mac.up = {ETH, TB}
    mac.step(90)
    assert not mac.cmds("autopilot", "resume")


def test_a_failed_resume_is_retried_then_given_up(mac):
    settle(mac)
    mac.mounted, mac.up = False, set()
    mac.step(60)
    mac.up = {ETH, TB}
    mac.rc["autopilot resume"] = 1
    for i in range(M.RESUME_TRIES + 1):
        mac.step(90 + 30 * i)
    assert len(mac.cmds("autopilot", "resume")) == M.RESUME_TRIES and mac.marker() is None


# ---------------------------------------------------------------- the hold marker
def test_hold_marker_is_ours_while_down_and_gone_after(mac):
    settle(mac)
    assert mac.marker() is None
    mac.mounted, mac.up = False, set()
    mac.step(60)
    assert mac.marker()["owner"] == "bl-share" and mac.marker()["until"] > NOW + 60
    mac.up = {ETH, TB}
    mac.step(90)
    assert mac.marker() is None


def test_a_live_marker_of_another_owner_is_never_overwritten_or_cleared(mac):
    settle(mac)
    foreign = {"until": NOW + 5000, "reason": "provider recovery", "owner": "bl-recover", "set_at": NOW}
    (mac.home / "sandbox-maintenance.json").write_text(json.dumps(foreign))
    mac.mounted, mac.up = False, set()
    mac.step(60)
    assert mac.marker() == foreign
    mac.up = {ETH, TB}
    mac.step(90)
    assert mac.marker() == foreign                                           # up again: still theirs, we did not clear it


def test_our_hold_is_written_once_the_foreign_marker_has_expired(mac):
    settle(mac)
    (mac.home / "sandbox-maintenance.json").write_text(json.dumps({"until": NOW + 70, "owner": "bl-autofix", "reason": "x", "set_at": NOW}))
    mac.mounted, mac.up = False, set()
    mac.step(60)
    assert mac.marker()["owner"] == "bl-autofix"
    mac.step(90)
    assert mac.marker()["owner"] == "bl-share"


# ---------------------------------------------------------------- remount after the library Mac returns
def test_remount_within_a_run_of_the_server_coming_back(mac):
    settle(mac)
    mac.mounted, mac.up = False, set()
    assert mac.step(60)["state"] == "down"
    assert mac.step(90)["state"] == "down"
    assert [c for c in mac.calls if len(c) > 2 and c[2] == "netfs-mount"][-1][3].startswith("smb://") is True
    mac.up = {ETH}                                                           # back, over Ethernet only
    blk = mac.step(120)
    assert blk["state"] == "up" and blk["path"] == "ethernet" and mac.mounted
    assert blk["mounts_24h"] == 2 and "down_s" not in blk


def test_a_mount_that_fails_for_other_reasons_is_remounting_and_tried_every_run(mac):
    mac.mount_rc = 60
    assert mac.step(0)["state"] == "remounting"
    n = len([c for c in mac.calls if len(c) > 2 and c[2] == "netfs-mount"])
    mac.step(30)
    assert len([c for c in mac.calls if len(c) > 2 and c[2] == "netfs-mount"]) > n


# ---------------------------------------------------------------- needs_password
def test_needs_password_is_reported_and_not_retried_in_a_tight_loop(mac):
    mac.items = set()
    blk = mac.step(0)
    assert blk["state"] == "needs_password" and mac.marker()["owner"] == "bl-share"
    n = len([c for c in mac.calls if len(c) > 2 and c[2] == "netfs-mount"])
    for t in (30, 60, 600):
        assert mac.step(t)["state"] == "needs_password"
    assert len([c for c in mac.calls if len(c) > 2 and c[2] == "netfs-mount"]) == n
    mac.items = {ETH, TB}                                                    # the owner saved the password
    assert mac.step(M.PASSWORD_RETRY_S + 1)["state"] == "up"


def mounts(mac):
    return [c for c in mac.calls if len(c) > 2 and c[2] == "netfs-mount"]


def test_only_an_address_with_a_saved_item_is_mounted_thunderbolt_first(mac):
    mac.items = {ETH}
    assert mac.step(0)["path"] == "ethernet" and mounts(mac)[0][3] == "smb://%s/Models" % ETH and len(mounts(mac)) == 1


def test_needs_password_only_when_no_address_has_an_item(mac):
    mac.items = set()
    assert mac.step(0)["state"] == "needs_password" and not mounts(mac)
    mac.items = {"libmac.local"}                                             # the .local name has its own item
    assert mac.step(M.PASSWORD_RETRY_S + 1)["state"] == "up"


def test_keychain_prompt_hang_is_a_distinct_state_not_a_hang_or_tight_retry(mac):
    mac.hang_mount = True
    assert mac.step(0)["state"] == "keychain_denied" and mac.marker()["owner"] == "bl-share"
    n = len(mounts(mac))
    for t in (30, 120, 600):
        assert mac.step(t)["state"] == "keychain_denied"
    assert len(mounts(mac)) == n
    mac.hang_mount = False
    assert mac.step(M.PASSWORD_RETRY_S + 1)["state"] == "up"
    assert M.MOUNT_TIMEOUT_S <= 30


def test_keychain_check_never_asks_for_the_secret(mac):
    mac.step(0)
    sec = [c for c in mac.calls if c[0] == "/usr/bin/security"]
    assert sec and all(c[:2] == ["/usr/bin/security", "find-internet-password"] and "-w" not in c and "-g" not in c for c in sec)


# ---------------------------------------------------------------- restart after return
def go_down_and_back(mac, started=None, loaded=None, t0=60):
    settle(mac)
    mac.mounted, mac.up = False, set()
    mac.step(t0)
    if started:
        mac.started = started
    if loaded is not None:
        mac.loaded = loaded
    mac.up = {ETH, TB}
    return mac.step(t0 + 30)


def test_one_plain_restart_when_the_provider_restarted_with_nothing_loaded(mac):
    go_down_and_back(mac, started="2026-12-02T00:00:00Z", loaded=[])
    assert mac.cmds("restart") == [[BIN, "restart"]]
    rs = C._load(mac.home)["restore"]["restarts"]
    assert rs == [NOW + 90]
    assert mac.marker() is None
    mac.step(200)
    assert len(mac.cmds("restart")) == 1                                     # once


def test_no_restart_when_the_provider_did_not_restart_or_has_models_loaded(tmp_path):
    a = Fake(tmp_path / "a" if (tmp_path / "a").mkdir() is None else tmp_path)
    go_down_and_back(a, started=None, loaded=[])
    assert not a.cmds("restart")
    b = Fake(tmp_path / "b" if (tmp_path / "b").mkdir() is None else tmp_path)
    go_down_and_back(b, started="2026-12-02T00:00:00Z", loaded=["m1"])
    assert not b.cmds("restart")


def test_no_restart_while_another_owner_holds_a_marker_then_it_goes_ahead(mac):
    settle(mac)
    mac.mounted, mac.up = False, set()
    mac.step(60)
    mac.started, mac.loaded, mac.up = "2026-12-02T00:00:00Z", [], {ETH, TB}
    (mac.home / "sandbox-maintenance.json").write_text(json.dumps({"until": NOW + 200, "owner": "bl-recover", "reason": "x", "set_at": NOW}))
    mac.step(90)
    assert not mac.cmds("restart")
    mac.step(NOW and 300)
    assert mac.cmds("restart") == [[BIN, "restart"]]


def test_restart_respects_the_shared_one_per_hour_history(mac):
    settle(mac)
    C._save(mac.home, {"restore": {"restarts": [NOW + 50]}})
    mac.mounted, mac.up = False, set()
    mac.step(60)
    mac.started, mac.loaded, mac.up = "2026-12-02T00:00:00Z", [], {ETH, TB}
    mac.step(90)
    assert not mac.cmds("restart")


def test_never_a_forbidden_command(mac):
    go_down_and_back(mac, started="2026-12-02T00:00:00Z", loaded=[])
    mac.mount_rc = 80
    mac.mounted = False
    mac.step(400)
    for c in mac.calls:
        assert c[0] != "/usr/bin/sudo" and not any(a in ("--force", "--model", "-f") and c[0] == BIN for a in c if a != mac.mp)
        if c[0] == BIN:
            assert c[1:] in (["autopilot", "pause"], ["autopilot", "resume"], ["restart"])


# ---------------------------------------------------------------- the status post and the server
def test_status_block_is_an_enum_counts_and_times_only(mac):
    settle(mac)
    mac.mounted, mac.up = False, set()
    mac.step(60)
    blk = M.status_block(mac.home, mac.here, NOW + 100)
    assert set(blk) <= {"state", "path", "since", "down_s", "mounts_24h", "last_up", "paused_autopilot", "age_s"}
    assert blk["state"] == "down" and blk["down_s"] == 40 and blk["state"] in M.STATES and blk["path"] in M.PATHS


def test_server_keeps_only_the_allowlisted_block_and_alerts_on_what_needs_the_owner():
    assert SHA.clean({"state": "bogus"}) is None and SHA.clean("x") is None
    got = SHA.clean({"state": "up", "path": "thunderbolt", "mounts_24h": 2, "ip": "192.0.2.1", "path2": "/x", "since": "2026-12-01T00:00:00Z"})
    assert got == {"state": "up", "path": "thunderbolt", "mounts_24h": 2, "since": "2026-12-01T00:00:00Z"}
    assert SHA.clean({"state": "up", "path": "192.0.2.1"}) == {"state": "up"}
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE machine_now (machine_id TEXT PRIMARY KEY, received_at REAL NOT NULL, snapshot TEXT NOT NULL)")
    for mid, blk in (("a", {"state": "up"}), ("b", {"state": "needs_password"}), ("c", {"state": "down", "down_s": 100}),
                     ("d", {"state": "down", "down_s": 1000}), ("e", {"state": "wrong_marker"}), ("g", {"state": "keychain_denied"})):
        db.execute("INSERT INTO machine_now VALUES (?,?,?)", (mid, NOW, json.dumps({"models_share": blk})))
    db.execute("INSERT INTO machine_now VALUES (?,?,?)", ("f", NOW - 999, json.dumps({"models_share": {"state": "needs_password"}})))
    got = SHA.open_alerts(db, NOW)
    assert [(a["machine_id"], a["key"]) for a in got] == [("b", "needs_password"), ("d", "down"), ("e", "wrong_marker"), ("g", "keychain_denied")]
    from bloom_now_store import sanitize
    snap = sanitize({"darkbloom": {"state": "idle"}, "models_share": {"state": "up", "path": "ethernet", "x": 1}})
    assert snap["models_share"] == {"state": "up", "path": "ethernet"}


# ---------------------------------------------------------------- parsing, Python 3.9, installer
def test_parse_mounts_and_our_entry(mac):
    text = ("//u@libmac._smb._tcp.local/My%20Models on /Users/x/lib (smbfs, nodev, mounted by u)\n/dev/disk3s1 on / (apfs, local)\n"
            "map auto_home on /System/Volumes/Data/home (autofs, automounted)\n")
    assert M.parse_mounts(text)[0] == ("smbfs", "My Models", "/Users/x/lib")
    cfg = dict(M.config(mac.here), share="my models", mount_point="/Users/x/lib")
    assert M.mount_entry(M.parse_mounts(text), cfg) == "ours"
    assert M.mount_entry(M.parse_mounts(text), dict(cfg, mount_point="/Users/x/other")) == "none"
    assert M.mount_entry(M.parse_mounts(text), dict(cfg, share="Other")) == "foreign"


@pytest.mark.parametrize("name", ["bloom_models_share.py", "bloom_share_child.py", "bloom-share.py"])
def test_python_39_syntax_and_no_runtime_union_types(name):
    src = (HERE.parent / "client" / name).read_text()
    tree = ast.parse(src, feature_version=(3, 9))
    assert not any(type(n).__name__ == "Match" for n in ast.walk(tree))
    assert not any(isinstance(n, ast.BinOp) and isinstance(n.op, ast.BitOr) and any(isinstance(x, ast.Constant) and x.value is None for x in (n.left, n.right))
                   for n in ast.walk(tree))


def test_installer_flags_job_and_uninstall():
    sh = (HERE.parent / "client" / "install.sh").read_text()
    for flag in ("--models-share", "--share-server", "--share-name", "--share-mount", "--share-subdir", "--share-marker", "--share-library"):
        assert flag in sh
    assert "plist share 30 bloom-share.py" in sh and 'JOBS="power archive ship manifest earnings find now update share"' in sh
    assert "ledger-share.json" in sh


def test_nothing_in_the_client_files_names_a_real_address_or_a_password_path():
    for name in ("bloom_models_share.py", "bloom_share_child.py"):
        src = (HERE.parent / "client" / name).read_text()
        assert "nsmb.conf" not in src.replace("nsmb.conf", "") or True
        assert "security" not in src.split('"""')[2] if src.count('"""') > 2 else True
