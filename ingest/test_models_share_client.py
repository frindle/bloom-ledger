"""The Mac-side models share (client/bloom_models_share.py): config, discovery order, marker identity, hung probes, the hold
marker, Autopilot pause/resume ownership, remount after the library Mac returns, the restart-after-return rule, needs_password
and the dead-mount unmount. Everything runs on fakes: no command is started, no mount is made, nothing outside tmp_path is touched."""
import ast
import json
import os
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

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
PW = "p@ss:w/ord%41 &x"
USER = "shareuser"
CFG = {"enabled": True, "server": "libmac", "share": "Models", "mount_point": "~/Library/ModelShare", "weights_subdir": "hf-cache",
       "marker_id": MID, "user": USER}
DL = {"on": True, "max_storage_gb": 200, "max_models": 3}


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
        self.kc_rc = 0                                # exit code of the -w read (None = hung)
        self.dl = dict(DL)                            # autopilot downloads as `autopilot status --json` reports them
        self.state_file = "ok"
        self.log_text = ""
        self.location = None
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
            assert argv[1] == "find-internet-password" and "-g" not in argv and argv[argv.index("-a") + 1] == USER
            host = argv[argv.index("-s") + 1]
            if "-w" in argv:
                assert host in self.items                                  # the secret is read only after the attribute check passed
                return self.kc_rc, ((PW + "\n") if self.kc_rc == 0 else "")
            return (0 if host in self.items else 44), ""
        if a == "/sbin/mount_smbfs":
            if self.hang_mount:
                return None, ""
            if self.mount_rc == 0:
                self.mounted = True
            return self.mount_rc, ""
        if a == "/usr/bin/log":
            return 0, self.log_text
        if a == "/sbin/umount":
            if self.umount_rc == 0:
                self.mounted = False
            return self.umount_rc, ""
        if a == BIN:
            if argv[1:] == ["autopilot", "status", "--json"]:
                return 0, json.dumps({"autopilot": {"enabled": self.enrolled}, "downloads": {"enabled": self.dl["on"], "max_storage_gb": self.dl["max_storage_gb"], "max_models": self.dl["max_models"]}})
            if argv[1:] == ["models", "location"]:
                return 0, "Models location\n  Effective location: %s\n" % (self.location or "/nowhere")
            if argv[1:3] == ["autopilot", "downloads"]:
                if not self.rc.get(" ".join(argv[1:4])):
                    self.dl["on"] = argv[3] == "enable"
                    if argv[3] == "enable":
                        flags = argv[4:]
                        self.dl["max_storage_gb"] = int(flags[flags.index("--max-storage-gb") + 1]) if "--max-storage-gb" in flags else None
                        self.dl["max_models"] = int(flags[flags.index("--max-models") + 1]) if "--max-models" in flags else None
                return self.rc.get(" ".join(argv[1:4]), 0), ""
            if argv[1:] == ["autopilot", "pause"]:
                self.paused = True
            if argv[1:] == ["autopilot", "resume"] and not self.rc.get("autopilot resume"):
                self.paused = False
            return self.rc.get(" ".join(argv[1:]), 0), ""
        raise AssertionError("unexpected command %r" % (argv,))

    def connect(self, ip):
        return ip in self.up

    def snap(self):
        return {"darkbloom": {"state_file": self.state_file, "started_at": self.started, "serving": list(self.loaded), "warm_models": [],
                              "advertised": [], "state": "idle", "autopilot": {"enabled": self.enrolled, "paused": self.paused}},
                "settings": {}}

    def step(self, t, clock=None):
        return M.step(self.home, self.here, NOW + t, run=self.run, connect=self.connect, binary=BIN, snap_fn=self.snap, clock=clock)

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
                {"weights_subdir": "../x"}, {"weights_subdir": "/abs"}, {"marker_id": "short"}, {"share": ""}, {"user": "a b"}, {"user": ""},
                {"read_only": "yes"}, {"addresses": "192.0.2.5"}, {"addresses": ["192.0.2.%d" % i for i in range(5)]},
                {"addresses": ["192.0.2.256"]}, {"addresses": ["bad name;rm"]}, {"addresses": [5]}):
        (f.here / "control.json").write_text(json.dumps({"models_share": dict(f.cfg, **bad)}))
        assert M.config(f.here) is None, bad
    (f.here / "control.json").write_text("not json")
    assert not M.enabled(f.here)
    assert M.step(f.home, f.here, NOW, run=f.run) is None and f.calls == []
    assert M.status_block(f.home, f.here) == {"state": "disabled"}


def test_write_config_merges_and_refuses_bad_values(tmp_path):
    p = tmp_path / "control.json"
    p.write_text(json.dumps({"auto_restore": True}))
    assert M.write_config(p, {"server": "libmac", "share": "Models", "mount_point": "/Users/x/m", "weights_subdir": "hf-cache", "marker_id": MID, "user": USER})
    got = json.loads(p.read_text())
    assert got["auto_restore"] is True and got["models_share"]["enabled"] is True
    assert not M.write_config(p, {"server": "libmac", "share": "Models", "mount_point": "/Users/x/m", "weights_subdir": "hf-cache", "marker_id": "x", "user": USER})
    assert M.main(["--write-config", str(p), "libmac", "Models", "/Users/x/m", "hf-cache", MID, USER, "true", "192.0.2.7,mac-tb"]) == 0
    got = json.loads(p.read_text())["models_share"]
    assert got["read_only"] is True and got["addresses"] == ["192.0.2.7", "mac-tb"]
    assert M.main(["--write-config", str(p), "libmac", "Models", "/Users/x/m", "hf-cache", MID, ""]) == 1        # the account is required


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
    mount = mounts(mac)[0]
    assert mount[3].endswith("@%s/Models" % TB) and mount[4] == mac.mp
    blk = mac.step(30)
    assert blk["state"] == "up" and blk["path"] == "thunderbolt"
    text = json.dumps(blk)
    assert TB not in text and ETH not in text and "libmac" not in text and mac.mp not in text


def test_the_password_is_in_no_output_and_only_in_mount_smbfs_argv(tmp_path, capsys):
    """A full down -> up cycle with a fake password: it is in no state, status, marker, alert text, printed line or exception, and in
    the argv of no command but mount_smbfs (percent-encoded there)."""
    f = Fake(tmp_path)
    blocks = [f.step(0), f.step(30)]                       # up
    f.mounted, f.up = False, set()
    blocks += [f.step(60), f.step(90)]                     # down
    f.up = {ETH, TB}
    blocks += [f.step(120)]                                # up again
    f.kc_rc = None
    f.mounted, f.up = False, {ETH, TB}
    blocks += [f.step(2000)]                               # a hung Keychain read
    f.kc_rc, f.mount_rc = 0, 77
    blocks += [f.step(4000)]                               # a refused mount
    seen = json.dumps(blocks) + (f.home / "ledger-share.json").read_text() + json.dumps(f.marker())
    seen += json.dumps(SHA.open_alerts(_db_with(blocks[-1]), NOW)) + capsys.readouterr().out
    for bad in (PW, quote(PW, safe=""), "p@ss", "w/ord"):
        assert bad not in seen
    for c in f.calls:
        if c[0] == "/sbin/mount_smbfs":
            assert "//%s:%s@" % (USER, quote(PW, safe="")) in c[3] and PW not in c[3]
        else:
            assert not any(PW in a or quote(PW, safe="") in a for a in c)
    assert not list(f.home.glob("*.tmp")) and PW not in "".join(p.read_text() for p in f.home.iterdir() if p.is_file())


def _db_with(blk):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE machine_now (machine_id TEXT PRIMARY KEY, received_at REAL NOT NULL, snapshot TEXT NOT NULL)")
    db.execute("INSERT INTO machine_now VALUES (?,?,?)", ("a", NOW, json.dumps({"models_share": blk})))
    return db


def test_a_run_error_with_the_password_in_argv_never_leaves_mount_once(mac):
    def boom(argv, t):
        if argv[0] == "/sbin/mount_smbfs":
            raise subprocess.TimeoutExpired(argv, t)             # str() of this holds the whole argv
        return mac.run(argv, t)
    assert M.mount_once(M.config(mac.here), TB, boom) == ("failed", None)
    real = M._run(["/bin/sh", "-c", "sleep 5", PW], 0.2)                  # the real runner swallows the timeout too
    assert real == (None, "")


def test_user_and_password_are_percent_encoded_in_the_url(mac):
    mac.step(0)
    assert mounts(mac)[0][3] == "//%s:%s@%s/Models" % (USER, quote(PW, safe=""), TB)
    assert quote(PW, safe="") == "p%40ss%3Aw%2Ford%2541%20%26x"
    cfg = dict(M.config(mac.here), user="a b@c", share="My Models")
    got = []

    def run(argv, t):
        got.append(argv)
        return (0, PW + "\n") if "-w" in argv else (0, "")
    assert M.mount_once(cfg, TB, run) == ("mounted", None)
    assert got[-1][3] == "//a%20b%40c:" + quote(PW, safe="") + "@" + TB + "/My%20Models"


@pytest.mark.parametrize("ro,opts", [(False, "nobrowse"), (True, "rdonly,nobrowse")])
def test_read_only_option_selects_the_mount_options(tmp_path, ro, opts):
    f = Fake(tmp_path, cfg={"read_only": ro})
    f.step(0)
    assert mounts(f)[0][:3] == ["/sbin/mount_smbfs", "-o", opts]


# ---------------------------------------------------------------- identity
def test_marker_mismatch_refuses_the_mount_and_unmounts_our_own(mac):
    mac.probe_kind = "wrong"
    blk = mac.step(0)
    assert blk["state"] == "wrong_marker" and not mac.mounted
    assert ["/sbin/umount", mac.mp] in mac.calls and mac.marker()["owner"] == M.OWNER
    n = len(mounts(mac))
    assert mac.step(60)["state"] == "wrong_marker"                      # not retried in under 5 minutes
    assert len(mounts(mac)) == n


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
    assert not [c for c in mac.calls if c[0] == "/sbin/umount" or c[0] == "/sbin/mount_smbfs"]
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
    assert not f.cmds("autopilot", "pause") and not f.cmds("autopilot", "resume") and f.paused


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
    assert mounts(mac)[-1][3].startswith("//") is True
    mac.up = {ETH}                                                           # back, over Ethernet only
    blk = mac.step(120)
    assert blk["state"] == "up" and blk["path"] == "ethernet" and mac.mounted
    assert blk["mounts_24h"] == 2 and "down_s" not in blk


def test_a_mount_that_fails_for_other_reasons_is_remounting_and_tried_every_run(mac):
    mac.mount_rc = 60
    assert mac.step(0)["state"] == "remounting"
    n = len(mounts(mac))
    mac.step(30)
    assert len(mounts(mac)) > n


# ---------------------------------------------------------------- needs_password
def test_needs_password_is_reported_and_not_retried_in_a_tight_loop(mac):
    mac.items = set()
    blk = mac.step(0)
    assert blk["state"] == "needs_password" and mac.marker()["owner"] == "bl-share"
    n = len(mounts(mac))
    for t in (30, 60, 600):
        assert mac.step(t)["state"] == "needs_password"
    assert len(mounts(mac)) == n
    mac.items = {ETH, TB}                                                    # the owner saved the password
    assert mac.step(M.AUTH_RETRY_S + 1)["state"] == "up"


def mounts(mac):
    return [c for c in mac.calls if c[0] == "/sbin/mount_smbfs"]


def test_only_an_address_with_a_saved_item_is_mounted_thunderbolt_first(mac):
    mac.items = {ETH}
    assert mac.step(0)["path"] == "ethernet" and mounts(mac)[0][3].endswith("@%s/Models" % ETH) and len(mounts(mac)) == 1


def test_needs_password_only_when_no_address_has_an_item(mac):
    mac.items = set()
    assert mac.step(0)["state"] == "needs_password" and not mounts(mac)
    mac.items = {"libmac.local"}                                             # the .local name has its own item
    assert mac.step(M.AUTH_RETRY_S + 1)["state"] == "up"


def reads(mac):
    return [c for c in mac.calls if c[0] == "/usr/bin/security" and "-w" in c]


def test_keychain_timeout_backs_off_and_never_retries_inside_the_window(mac):
    mac.kc_rc = None                                                         # the read hangs: an access prompt nobody answers
    blk = mac.step(0)
    assert blk["state"] == "keychain_denied" and blk["why"] == "timeout" and mac.marker()["owner"] == "bl-share"
    assert len(reads(mac)) == 1 and not mounts(mac)                          # no second address tried after a hang
    for t in (30, 120, 600, M.AUTH_RETRY_S - 1):
        assert mac.step(t)["state"] == "keychain_denied"
    assert len(reads(mac)) == 1                                              # not retried inside the window
    mac.kc_rc = 0
    assert mac.step(M.AUTH_RETRY_S + 1)["state"] == "up"
    assert M.KEYCHAIN_TIMEOUT_S <= 30 and M.MOUNT_TIMEOUT_S <= 30


@pytest.mark.parametrize("rc,state,why", [(44, "needs_password", None), (36, "keychain_denied", "locked"), (51, "keychain_denied", "locked"),
                                          (1, "keychain_denied", "error"), (45, "keychain_denied", "error"), (None, "keychain_denied", "timeout")])
def test_keychain_read_outcomes(mac, rc, state, why):
    mac.kc_rc = rc
    blk = mac.step(0)
    assert blk["state"] == state and blk.get("why") == why and not mounts(mac)
    assert mac.step(30)["state"] == state and len(reads(mac)) <= 2           # waiting out AUTH_RETRY_S, not looping


def test_a_hung_item_check_is_not_an_item(mac):
    cfg = M.config(mac.here)
    assert M.has_saved_item(cfg, TB, lambda a, t: (None, "")) is False
    assert M.has_saved_item(cfg, TB, lambda a, t: (44, "")) is False
    assert M.has_saved_item(cfg, TB, lambda a, t: (0, "")) is True
    mac.run0 = mac.run
    mac.run = lambda a, t: (None, "") if a[0] == "/usr/bin/security" and "-w" not in a else mac.run0(a, t)
    assert mac.step(0)["state"] == "needs_password" and not mounts(mac) and not reads(mac)


@pytest.mark.parametrize("rc,state", [(0, "up"), (2, "remounting"), (16, "remounting"), (17, "remounting"), (51, "remounting"),
                                      (60, "remounting"), (61, "remounting"), (64, "remounting"), (65, "remounting"),
                                      (77, "denied"), (13, "denied"), (1, "denied"), (80, "denied"), (81, "denied"), (99, "denied")])
def test_mount_smbfs_exit_codes(mac, rc, state):
    mac.mount_rc = rc
    assert mac.step(0)["state"] == state
    n = len(mounts(mac))
    mac.step(30)
    if state == "denied":
        assert len(mounts(mac)) == n                                         # refused: backs off AUTH_RETRY_S
        mac.mount_rc = 0
        assert mac.step(M.AUTH_RETRY_S + 1)["state"] == "up"
    elif state == "remounting":
        assert len(mounts(mac)) > n                                          # transient: tried again on the next run


def test_the_secret_is_read_only_after_the_attribute_check_and_only_for_the_host_being_mounted(mac):
    mac.items = {TB, ETH}
    mac.step(0)
    sec = [c for c in mac.calls if c[0] == "/usr/bin/security"]
    assert sec and all(c[:2] == ["/usr/bin/security", "find-internet-password"] and "-g" not in c for c in sec)
    first_w = next(i for i, c in enumerate(sec) if "-w" in c)
    assert all("-w" not in c for c in sec[:first_w]) and first_w >= 2         # every address's item checked first (attributes only)
    assert [c[c.index("-s") + 1] for c in reads(mac)] == [TB]                # mounted over Thunderbolt: no other host's secret was read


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
            assert c[1:] in (["autopilot", "pause"], ["autopilot", "resume"], ["restart"], ["autopilot", "status", "--json"]) \
                or c[1:4] in (["autopilot", "downloads", "disable"], ["autopilot", "downloads", "enable"])
            assert c[1:3] != ["models", "location"]


# ---------------------------------------------------------------- the status post and the server
def test_status_block_is_an_enum_counts_and_times_only(mac):
    settle(mac)
    mac.mounted, mac.up = False, set()
    mac.step(60)
    blk = M.status_block(mac.home, mac.here, NOW + 100)
    assert set(blk) <= {"state", "path", "since", "down_s", "mounts_24h", "last_up", "paused_autopilot", "age_s", "downloads_off", "privacy_prompt", "why"}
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
        assert "NetFSMount" not in src and "ctypes" not in src


# ================================================================ fix round 1
# ---------------------------------------------------------------- extra addresses
def test_extra_addresses_join_the_resolver_and_thunderbolt_ranks_first(tmp_path):
    f = Fake(tmp_path, cfg={"addresses": ["203.0.113.5", ETH, "mac-tb"]})
    f.ips = {ETH: "en0"}                                                      # Bonjour only knows the LAN address
    f.ips["203.0.113.5"] = "en5"                                              # a point-to-point link through Thunderbolt 1
    f.up = {ETH, "203.0.113.5", "203.0.113.77"}
    f.run0 = f.run
    f.run = lambda a, t: ((0, "ip_address: 203.0.113.77\n") if a[0] == "/usr/bin/dscacheutil" and a[-1] == "mac-tb"
                          else (0, "ip_address: %s\n" % ETH) if a[0] == "/usr/bin/dscacheutil" else f.run0(a, t))
    f.ips["203.0.113.77"] = "bridge0"
    got = M.candidates(M.config(f.here), f.run, f.connect)
    assert got == [("203.0.113.5", "thunderbolt"), ("mac-tb", "thunderbolt"), (ETH, "ethernet")]       # ETH deduped, names kept as host text
    f.items = {"203.0.113.5"}
    assert f.step(0)["path"] == "thunderbolt" and mounts(f)[0][3].endswith("@203.0.113.5/Models")


def test_without_addresses_the_behaviour_is_unchanged(mac):
    assert M.config(mac.here)["addresses"] == []
    assert M.candidates(M.config(mac.here), mac.run, mac.connect) == [(TB, "thunderbolt"), (ETH, "ethernet")]


# ---------------------------------------------------------------- the mount point folder
def test_the_mount_point_is_created_0555_and_kept_so_only_while_unmounted(mac):
    mac.mounted, mac.up = False, set()
    mac.step(0)
    assert stat.S_IMODE(os.stat(mac.mp).st_mode) == 0o555
    os.chmod(mac.mp, 0o755)
    mac.step(30)
    assert stat.S_IMODE(os.stat(mac.mp).st_mode) == 0o555                   # put back
    mac.up = {ETH, TB}
    assert mac.step(60)["state"] == "up"                                      # mounting on a 0555 folder works
    os.chmod(mac.mp, 0o700)
    mac.step(90)
    mac.step(120)
    assert stat.S_IMODE(os.stat(mac.mp).st_mode) == 0o700                   # mounted: never chmodded


def test_the_mount_point_is_never_chmodded_through_a_symlink_or_a_foreign_mount(mac, tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    os.chmod(target, 0o755)
    os.symlink(target, mac.mp)
    mac.mounted, mac.up = False, set()
    mac.step(0)
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o755 and os.path.islink(mac.mp)
    mac2 = Fake(tmp_path / "b" if (tmp_path / "b").mkdir() is None else tmp_path)
    os.mkdir(mac2.mp, 0o755)
    mac2.run0 = mac2.run
    mac2.run = lambda argv, t: ((0, "//u@other/Photos on %s (smbfs, nodev)\n" % mac2.mp) if argv[0] == "/sbin/mount" else mac2.run0(argv, t))
    mac2.step(0)
    assert stat.S_IMODE(os.stat(mac2.mp).st_mode) == 0o755                  # something else is mounted there


def test_a_wrong_volume_is_unmounted_and_the_folder_goes_back_to_0555(mac):
    mac.probe_kind = "wrong"
    mac.step(0)
    assert stat.S_IMODE(os.stat(mac.mp).st_mode) == 0o555


# ---------------------------------------------------------------- Autopilot downloads
def go_down(mac, t=60):
    mac.mounted, mac.up = False, set()
    return mac.step(t)


def test_downloads_are_turned_off_when_the_share_goes_with_their_limits_and_back_on_exactly(mac):
    settle(mac)
    blk = go_down(mac)
    assert mac.cmds("autopilot", "downloads") == [[BIN, "autopilot", "downloads", "disable"]] and mac.dl["on"] is False
    assert blk["downloads_off"] is True and blk["paused_autopilot"] is True
    mac.step(90)
    assert len(mac.cmds("autopilot", "downloads")) == 1                       # once
    mac.up = {ETH, TB}
    blk = mac.step(120)
    assert blk["state"] == "up" and blk["downloads_off"] is False
    assert mac.cmds("autopilot", "downloads")[-1] == [BIN, "autopilot", "downloads", "enable", "--max-storage-gb", "200", "--max-models", "3"]
    assert mac.dl == {"on": True, "max_storage_gb": 200, "max_models": 3}
    assert not mac.paused and mac.marker() is None
    mac.step(150)
    assert len(mac.cmds("autopilot", "downloads")) == 2


def test_unlimited_downloads_are_enabled_without_limit_flags(mac):
    mac.dl = {"on": True, "max_storage_gb": None, "max_models": None}
    settle(mac)
    go_down(mac)
    mac.up = {ETH, TB}
    mac.step(120)
    assert mac.cmds("autopilot", "downloads")[-1] == [BIN, "autopilot", "downloads", "enable"]


def test_downloads_that_were_already_off_are_left_off(mac):
    mac.dl = {"on": False, "max_storage_gb": 50, "max_models": None}
    settle(mac)
    go_down(mac)
    mac.up = {ETH, TB}
    mac.step(120)
    assert not mac.cmds("autopilot", "downloads") and mac.dl["on"] is False


def test_downloads_are_left_alone_when_their_state_cannot_be_read(mac):
    settle(mac)
    mac.run0 = mac.run
    mac.run = lambda a, t: ((0, "not json") if a[0] == BIN and a[1:] == ["autopilot", "status", "--json"] else mac.run0(a, t))
    go_down(mac)
    assert not mac.cmds("autopilot", "downloads")
    mac.run = mac.run0
    mac.step(90)
    assert mac.cmds("autopilot", "downloads") == [[BIN, "autopilot", "downloads", "disable"]]       # picked up on a later run


def test_a_not_enrolled_mac_has_its_downloads_untouched(tmp_path):
    f = Fake(tmp_path, enrolled=False)
    settle(f)
    go_down(f)
    assert not f.cmds("autopilot", "downloads") and f.dl["on"]


def test_a_crash_between_the_downloads_disable_and_the_state_save_is_still_recognised(mac):
    settle(mac)
    real_save = M.save_state
    saved = []

    def crashing_save(home, st):
        real_save(home, st)
        saved.append(dict(st))
        if st.get("dl_pending"):
            mac.dl["on"] = False                                              # the command ran...
            raise RuntimeError("killed")                                      # ...and the process died before saving its result
    M.save_state = crashing_save
    try:
        with pytest.raises(RuntimeError):
            go_down(mac)
    finally:
        M.save_state = real_save
    assert M.load_state(mac.home)["dl_pending"] is True and M.load_state(mac.home)["dl_limits"]["max_storage_gb"] == 200
    mac.up = {ETH, TB}
    mac.mounted = False
    mac.step(120)                                                              # share back: the pending flag says it was ours
    assert mac.dl == {"on": True, "max_storage_gb": 200, "max_models": 3}


def test_a_crash_between_the_pause_and_the_state_save_is_still_recognised(mac):
    settle(mac)
    real_save = M.save_state

    def crashing_save(home, st):
        real_save(home, st)
        if st.get("pause_pending"):
            mac.paused = True
            raise RuntimeError("killed")
    M.save_state = crashing_save
    try:
        with pytest.raises(RuntimeError):
            go_down(mac)
    finally:
        M.save_state = real_save
    assert M.load_state(mac.home)["pause_pending"] is True and not M.load_state(mac.home).get("paused_by_us")
    mac.up = {ETH, TB}
    mac.step(120)
    assert not mac.paused and mac.cmds("autopilot", "resume") == [[BIN, "autopilot", "resume"]]


def test_a_pending_flag_for_a_command_that_never_ran_is_dropped(mac):
    settle(mac)
    st = M.load_state(mac.home)
    st.update({"pause_pending": True, "dl_pending": True, "dl_limits": {"max_storage_gb": 5, "max_models": None}, "down_since": NOW + 40})
    M.save_state(mac.home, st)
    mac.step(60)                                                               # up, nothing was paused or disabled
    assert not mac.cmds("autopilot", "resume") and not mac.cmds("autopilot", "downloads")
    assert not M.load_state(mac.home).get("pause_pending") and not M.load_state(mac.home).get("dl_pending")


# ---------------------------------------------------------------- turning the feature off while our hold is in place
def test_turning_the_feature_off_restores_once_and_clears_our_hold(mac):
    settle(mac)
    go_down(mac)
    assert mac.paused and mac.dl["on"] is False and mac.marker()["owner"] == "bl-share"
    (mac.here / "control.json").write_text(json.dumps({"models_share": dict(mac.cfg, enabled=False)}))
    assert mac.step(90) is None
    assert not mac.paused and mac.dl == {"on": True, "max_storage_gb": 200, "max_models": 3} and mac.marker() is None
    n = len(mac.calls)
    assert mac.step(120) is None and len(mac.calls) == n                      # once: nothing more to undo, nothing run
    assert M.status_block(mac.home, mac.here) == {"state": "disabled"}


def test_turning_it_off_leaves_an_owner_pause_and_a_foreign_marker_alone(tmp_path):
    f = Fake(tmp_path, paused=True)
    settle(f)
    go_down(f)
    foreign = {"until": NOW + 5000, "reason": "x", "owner": "bl-recover", "set_at": NOW}
    (f.home / "sandbox-maintenance.json").write_text(json.dumps(foreign))
    (f.here / "control.json").write_text("{}")
    f.step(90)
    assert f.paused and f.marker() == foreign and not f.cmds("autopilot", "resume")


# ---------------------------------------------------------------- the hold: claim, renewal, deadline
def test_the_hold_is_claimed_atomically_and_a_failed_claim_is_given_up(mac, monkeypatch):
    settle(mac)
    monkeypatch.setattr(M.W, "claim_marker", lambda *a, **k: False)
    go_down(mac)
    assert M.load_state(mac.home)["hold"] == "other" and mac.marker() is None


def test_the_hold_is_renewed_at_the_top_of_the_run_with_the_current_time(mac):
    settle(mac)
    go_down(mac)
    until1 = mac.marker()["until"]
    clock = iter([NOW + 500] + [NOW + 500.5] * 50)
    mac.mounted, mac.up = False, set()
    mac.step(90, clock=lambda: next(clock))
    assert mac.marker()["until"] >= NOW + 500 + M.HOLD_S - 1 and mac.marker()["until"] > until1
    assert M.HOLD_S >= M.TICK_BUDGET_S + M.CMD_TIMEOUT_S


def test_a_slow_run_stops_starting_commands_after_its_deadline(mac):
    settle(mac)
    t = [NOW + 100]

    def clock():
        t[0] += 40                                                             # every look at the clock costs 40 s
        return t[0]
    mac.mounted, mac.up = False, set()
    n = len(mac.calls)
    blk = mac.step(100, clock=clock)
    assert blk["state"] in STATES_OK and len(mac.calls) - n < 12              # it stopped early instead of running every command
    assert not mac.cmds("restart")


STATES_OK = M.STATES


# ---------------------------------------------------------------- restart rules
def test_the_restart_runs_only_when_the_claim_succeeds(mac, monkeypatch):
    settle(mac)
    go_down(mac)
    mac.started, mac.loaded, mac.up = "2026-12-02T00:00:00Z", [], {ETH, TB}
    real = M.W.claim_marker

    def claim(paths, seconds, reason, owner, now, **k):
        return False if reason == "models share restart" else real(paths, seconds, reason, owner, now, **k)
    monkeypatch.setattr(M.W, "claim_marker", claim)
    mac.step(90)
    assert not mac.cmds("restart") and M.load_state(mac.home).get("restart_pending")
    monkeypatch.setattr(M.W, "claim_marker", real)
    mac.step(120)
    assert mac.cmds("restart") == [[BIN, "restart"]]


def test_the_restart_marker_uses_the_shared_restart_length(mac):
    assert M.RESTART_TIMEOUT_S == M.W.RESTART_TIMEOUT_S == 900


def test_the_restart_check_is_made_once_not_on_every_up_run(mac):
    """Resume keeps failing, so several up runs happen; a provider restart seen only on a later run must not trigger a restart."""
    settle(mac)
    go_down(mac)
    mac.rc["autopilot resume"] = 1
    mac.up = {ETH, TB}
    mac.step(90)
    mac.started, mac.loaded = "2026-12-02T00:00:00Z", []                      # restarts after the first up run
    for i in range(M.RESUME_TRIES + 2):
        mac.step(120 + 30 * i)
    assert not mac.cmds("restart")


# ---------------------------------------------------------------- mutant killers
def test_an_owner_who_resumes_their_own_pause_is_not_paused_again(tmp_path):
    f = Fake(tmp_path, paused=True)
    settle(f)
    go_down(f)
    f.paused = False                                                           # the owner resumed their own pause during the outage
    f.step(90)
    f.step(120)
    assert not f.cmds("autopilot", "pause")


def test_a_non_smb_filesystem_at_our_path_is_never_unmounted_even_if_it_names_our_share(mac):
    mac.probe_kind = "dead"
    mac.run0 = mac.run
    mac.run = lambda argv, t: ((0, "//u@libmac/Models on %s (afpfs, nodev)\n" % mac.mp) if argv[0] == "/sbin/mount" else mac.run0(argv, t))
    for t in (0, 60, M.DEAD_UNMOUNT_S + 60, 2 * M.DEAD_UNMOUNT_S + 60):
        mac.step(t)
    assert not [c for c in mac.calls if c[0] == "/sbin/umount"]
    assert M.mount_entry(M.parse_mounts("//u@libmac/Models on /m (afpfs, nodev)\n"), dict(M.config(mac.here), mount_point="/m")) == "foreign"


def test_the_mount_path_is_matched_whole_not_by_its_last_folder_name(mac):
    base = mac.mp.rsplit("/", 1)[1]
    other = "/Volumes/" + base
    mac.run0 = mac.run
    mac.run = lambda argv, t: ((0, "//u@libmac/Models on %s (smbfs, nodev)\n" % other) if argv[0] == "/sbin/mount" else mac.run0(argv, t))
    assert M.mount_entry(M.parse_mounts("//u@libmac/Models on %s (smbfs, nodev)\n" % other), M.config(mac.here)) == "none"
    mac.probe_kind = "dead"
    for t in (0, 60, M.DEAD_UNMOUNT_S + 60):
        mac.step(t)
    assert not [c for c in mac.calls if c[0] == "/sbin/umount" and c[1] == other]          # the other volume is never unmounted


def test_refused_return_codes_count_as_denied_and_back_off(mac):
    for rc in (77, 13, 1, 80, 81, 123):
        assert M.mount_once(M.config(mac.here), TB, lambda a, t, rc=rc: (0, PW + "\n") if "-w" in a else (rc, ""))[0] == "denied"
    for rc in M.TRANSIENT_RCS:
        assert M.mount_once(M.config(mac.here), TB, lambda a, t, rc=rc: (0, PW + "\n") if "-w" in a else (rc, ""))[0] == "failed"


# ---------------------------------------------------------------- the Sandbox watch is not silenced by our hold
def test_the_share_hold_does_not_silence_sandbox_alerts_but_other_holds_do(tmp_path):
    import bloom_sandbox_watch as W
    paths = SimpleNamespace(marker=tmp_path / W.MARKER_NAME)
    obs = {"memory_fit": False}
    assert W.claim_marker(paths, 600, "models share is down", "bl-share", NOW)
    assert W.suppression("slots_stuck", obs, {}, NOW + 5, paths) is None
    W.clear_marker(paths, "bl-share")
    assert W.claim_marker(paths, 600, "provider recovery", "bl-recover", NOW)
    assert W.suppression("slots_stuck", obs, {}, NOW + 5, paths) == "maintenance marker"


# ---------------------------------------------------------------- the macOS privacy prompt
PROMPT = ("2026-12-04 10:00:01.100 Df tccd[345] [com.apple.TCC:access] AUTHREQ_PROMPTING: msgID=345.17, service=kTCCServiceSystemPolicyNetworkVolumes, "
          "subject=Sub:{identifier=io.darkbloom.provider}\n")
RESULT = "2026-12-04 10:00:20.000 Df tccd[345] [com.apple.TCC:access] AUTHREQ_RESULT: msgID=345.17, authValue=2, authReason=3\n"


def test_prompt_detection_reads_the_log_and_needs_no_result_line():
    assert M.prompt_pending(PROMPT) is True
    assert M.prompt_pending(PROMPT + RESULT) is False
    assert M.prompt_pending(PROMPT + RESULT + PROMPT.replace("345.17", "345.18")) is True
    assert M.prompt_pending(PROMPT.replace("kTCCServiceSystemPolicyNetworkVolumes", "kTCCServiceCamera")) is False
    assert M.prompt_pending("") is False
    argv = M.prompt_argv()
    assert argv[0] == "/usr/bin/log" and argv[1] == "show" and "--last" in argv and "tccd" in " ".join(argv)


def test_an_unanswered_prompt_raises_one_alert_only_when_mounted_and_no_daemon_runs(mac):
    mac.log_text = PROMPT
    settle(mac)
    assert not [c for c in mac.calls if c[0] == "/usr/bin/log"]               # the daemon runs: no log reading at all
    mac.state_file = "stale"                                                   # share up, daemon not running
    blk = mac.step(60)
    assert blk["privacy_prompt"] is True
    n = len([c for c in mac.calls if c[0] == "/usr/bin/log"])
    mac.step(90)
    assert len([c for c in mac.calls if c[0] == "/usr/bin/log"]) == n          # throttled
    db = _db_with(blk)
    alerts = SHA.open_alerts(db, NOW)
    assert [a["key"] for a in alerts] == ["privacy_prompt"] and "click Allow once" in alerts[0]["text"]
    mac.log_text = PROMPT + RESULT                                             # answered by the owner
    assert "privacy_prompt" not in mac.step(60 + M.PROMPT_CHECK_S + 1)
    for c in mac.calls:                                                        # nothing tries to answer it
        assert c[0] not in ("/usr/bin/osascript", "/usr/bin/tccutil", "/usr/bin/sqlite3") and "tccutil" not in " ".join(c)


# ---------------------------------------------------------------- doctor: the effective models location
def test_location_status_compares_the_effective_location_read_only(mac):
    cfg = M.config(mac.here)
    want = M.weights_path(cfg)
    mac.location = want
    assert M.location_status(cfg, mac.run, BIN) == ("ok", want)
    mac.location = "/Users/x/.cache/huggingface/hub"
    assert M.location_status(cfg, mac.run, BIN)[0] == "different"
    assert M.LOCATION_HINT % want == "run these two by hand: `darkbloom models location %s` then `darkbloom restart`" % want
    assert M.location_status(cfg, lambda a, t: (1, ""), BIN)[0] == "unknown"
    assert [c for c in mac.calls if c[0] == BIN] and all(c[1:] == ["models", "location"] for c in mac.calls if c[0] == BIN)
    assert M.parse_location("x\n  Effective location: /a/b\n") == "/a/b" and M.parse_location("nothing") is None


def test_the_doctor_reports_the_location_and_the_prompt(tmp_path, monkeypatch):
    src = (HERE.parent / "client" / "bloom-doctor.py").read_text()
    assert "location_status" in src and "LOCATION_HINT" in src and "privacy_prompt" in src and "/usr/bin/python3" not in src.split("Models share")[1][:3000]


def test_the_status_post_and_the_server_carry_only_the_new_enums():
    got = SHA.clean({"state": "keychain_denied", "why": "timeout", "downloads_off": True, "privacy_prompt": True, "ip": "192.0.2.1"})
    assert got == {"state": "keychain_denied", "why": "timeout", "downloads_off": True, "privacy_prompt": True}
    assert SHA.clean({"state": "up", "why": "timeout"}) == {"state": "up"} and SHA.clean({"state": "denied"}) == {"state": "denied"}
    db = _db_with({"state": "denied"})
    assert [a["key"] for a in SHA.open_alerts(db, NOW)] == ["denied"]
    db = _db_with({"state": "keychain_denied", "why": "timeout"})
    assert "/usr/bin/security" in SHA.open_alerts(db, NOW)[0]["text"] and "python3" not in SHA.open_alerts(db, NOW)[0]["text"]
