"""Client self-update: the ledger's manifest/files/report endpoints and the Mac-side updater (client/bloom_update.py)."""
import hashlib
import json
import sys
from pathlib import Path

import pytest

import bloom_client_update as CU
import bloom_pairing as PA
from server_fixture import web  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "client"))
import bloom_update as U  # noqa: E402

LABELS = ("dev.bloom-ledger.power", "dev.bloom-ledger.ship", "dev.bloom-ledger.now", "dev.bloom-ledger.update")
OTHER_PLISTS = ("io.darkbloom.provider.plist", "com.someone.darkbloom-helper.plist", "com.example.other.plist")


def h(b):
    return hashlib.sha256(b).hexdigest()


def server_client(tmp_path, files):
    """A fake server-side client folder; returns (dir, manifest dict as the server would send it)."""
    d = tmp_path / "srv"
    d.mkdir(parents=True)
    for n, b in files.items():
        (d / n).write_bytes(b)
    return d, CU.manifest(d, tmp_path / "nolib")


def mac(tmp_path, files):
    """A Mac layout: app/client with files, LaunchAgents with our plists plus Darkbloom's, install.json, control.json."""
    app = tmp_path / "app"
    (app / "client").mkdir(parents=True)
    for n, b in files.items():
        (app / "client" / n).write_bytes(b)
    (app / "client" / "control.json").write_text('{"auto_switch": true}')
    (app / "install.json").write_text('{"auto_switch": true, "earnings": false, "replace_old": false}\n')
    agents = tmp_path / "agents"
    agents.mkdir(parents=True)
    for lab in LABELS:
        (agents / (lab + ".plist")).write_text("<plist>" + lab + "</plist>")
    for p in OTHER_PLISTS:
        (agents / p).write_text("<plist>" + p + "</plist>")
    return app, agents


def snapshot(*roots):
    out = {}
    for r in roots:
        for p in sorted(Path(r).rglob("*")):
            if p.is_file():
                out[str(p)] = p.read_bytes()
    return out


class Rig:
    def __init__(self, tmp_path, old, new, healthy=True):
        self.srv, self.man = server_client(tmp_path, new)
        self.app, self.agents = mac(tmp_path, old)
        self.home = tmp_path / "home"
        self.home.mkdir(parents=True)
        self.reports, self.restarts, self.downloads = [], [], []
        self.tamper = {}
        self.healthy_result = (healthy, "" if healthy else "health check failed: Background jobs loaded")

    def run(self, idle=True, force=False):
        def download(name):
            self.downloads.append(name)
            return self.tamper.get(name, (self.srv / name).read_bytes())

        def restart(labels):
            self.restarts.append(list(labels))
            U.restart_jobs(labels, 501, run=lambda *a, **k: None)

        return U.run(self.app, self.home, self.agents, lambda: json.dumps(self.man).encode(), download,
                     lambda c: self.healthy_result, restart, lambda *r: self.reports.append(r), lambda: idle, force=force)


OLD = {"bloom-ship.py": b"old ship", "bloom-now.py": b"same now"}
NEW = {"bloom-ship.py": b"new ship", "bloom-now.py": b"same now", "bloom_update.py": b"updater"}


def test_update_swaps_files_keeps_backup_and_restarts_only_ours(tmp_path):
    r = Rig(tmp_path, OLD, NEW)
    before_other = {p: (r.agents / p).read_bytes() for p in OTHER_PLISTS}
    assert r.run() == "updated"
    assert (r.app / "client" / "bloom-ship.py").read_bytes() == b"new ship"
    assert (r.app / "client.bak" / "bloom-ship.py").read_bytes() == b"old ship"
    assert r.downloads == ["bloom-ship.py", "bloom_update.py"]          # an unchanged file is not downloaded
    assert r.restarts == [["dev.bloom-ledger.now", "dev.bloom-ledger.power", "dev.bloom-ledger.ship"]]   # not the updater, nothing of Darkbloom's
    assert r.reports[-1] == ("ok", r.man["version"], None)
    assert {p: (r.agents / p).read_bytes() for p in OTHER_PLISTS} == before_other


def test_hash_mismatch_is_rejected_and_nothing_changes(tmp_path):
    r = Rig(tmp_path, OLD, NEW)
    r.tamper["bloom_update.py"] = b"evil"
    before = snapshot(r.app, r.agents)
    assert r.run() == "failed"
    assert snapshot(r.app, r.agents) == {k: v for k, v in before.items()} | {str(r.app / "update-state.json"): (r.app / "update-state.json").read_bytes()}
    assert not (r.app / "client.stage").exists() and not (r.app / "client.bak").exists()
    assert r.restarts == []
    assert r.reports[-1][0] == "failed" and "checksum mismatch" in r.reports[-1][2]


def test_failed_health_check_rolls_back_and_reports(tmp_path):
    r = Rig(tmp_path, OLD, NEW, healthy=False)
    assert r.run() == "failed"
    assert (r.app / "client" / "bloom-ship.py").read_bytes() == b"old ship"
    assert (r.app / "client" / "control.json").exists()
    assert not (r.app / "client.bak").exists() and not (r.app / "client.failed").exists()
    assert len(r.restarts) == 2                                         # restarted for the new client, again for the old one
    state, version, why = r.reports[-1]
    assert state == "failed" and "rolled back" in why and "Background jobs loaded" in why
    assert r.run() == "skipped"                                         # the same bad version is not retried every hour
    assert r.run(force=True) == "failed"


def test_install_flags_and_plists_survive_an_update(tmp_path):
    r = Rig(tmp_path, OLD, NEW)
    flags = (r.app / "install.json").read_bytes()
    control = (r.app / "client" / "control.json").read_bytes()
    plists = {p.name: p.read_bytes() for p in r.agents.glob("*.plist")}
    assert r.run() == "updated"
    assert (r.app / "install.json").read_bytes() == flags
    assert (r.app / "client" / "control.json").read_bytes() == control   # auto-switch stays exactly as installed
    assert {p.name: p.read_bytes() for p in r.agents.glob("*.plist")} == plists   # no job added or removed


def test_nothing_outside_the_client_folder_or_our_plists_is_touched(tmp_path):
    r = Rig(tmp_path, OLD, NEW)
    dbk = tmp_path / "home"
    (dbk / "daemon-state.json").write_text("{}")
    (dbk / "provider.log").write_text("darkbloom's own")
    before = snapshot(dbk, r.agents, r.app / "install.json")
    assert r.run() == "updated"
    assert snapshot(dbk, r.agents, r.app / "install.json") == before
    after = {str(p.relative_to(r.app)) for p in r.app.rglob("*") if p.is_file()}
    assert all(a.split("/")[0] in ("client", "client.bak", "install.json", "update-state.json") for a in after)


def test_unsafe_names_and_protected_files_are_refused(tmp_path):
    for bad in ("../x.py", "/etc/passwd", "a/../../b", ".hidden", "a b.py", "", "x" * 300):
        assert not U.safe_name(bad)
    assert not U.safe_name("control.json") and not U.safe_name("install.json")
    man = {"version": "v", "files": [{"path": "../evil", "sha256": "0" * 64}]}
    with pytest.raises(U.UpdateError):
        U.parse_manifest(json.dumps(man))
    man = {"version": "v", "files": [{"path": "control.json", "sha256": "1" * 64}, {"path": "a.py", "sha256": "2" * 64}]}
    assert list(U.parse_manifest(json.dumps(man))[1]) == ["a.py"]       # a manifest can never replace the owner's control.json


def test_only_dev_bloom_ledger_jobs_can_be_restarted(tmp_path):
    r = Rig(tmp_path, OLD, NEW)
    assert U.our_jobs(r.agents) == ["dev.bloom-ledger.now", "dev.bloom-ledger.power", "dev.bloom-ledger.ship"]
    calls = []
    for bad in ("io.darkbloom.provider", "com.x.darkbloom-helper", "dev.bloom-ledger.update"):
        with pytest.raises(U.UpdateError):
            U.restart_jobs([bad], 501, run=lambda *a, **k: calls.append(a))
    assert calls == []


def test_idle_gate_busy_stale_and_missing(tmp_path):
    now = 1_800_000_000.0
    busy = {"written_at": now - 5, "inference_active": True}
    pending = {"written_at": now - 5, "request_work_pending": True}
    loaded = {"written_at": now - 5, "capacity": {"model_activity": [{"model": "m", "running": 1}]}}
    quiet = {"written_at": now - 5, "inference_active": False}
    for d, want in ((busy, False), (pending, False), (loaded, False), (quiet, True), ({"written_at": now - 999, "inference_active": True}, True)):
        assert U.is_idle(tmp_path, now, read=lambda d=d: d) is want
    assert U.is_idle(tmp_path, now) is True                             # no state file: Darkbloom is not running
    r = Rig(tmp_path / "x", OLD, NEW)
    assert r.run(idle=False) == "idle-wait" and r.downloads == [] and r.reports == []


def test_current_client_only_reports(tmp_path):
    r = Rig(tmp_path, NEW, NEW)
    assert r.run() == "current" and r.downloads == [] and r.restarts == []
    assert r.reports == [("ok", r.man["version"], None)]


def test_token_goes_in_the_header_never_the_url():
    seen = []

    class R:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n=-1): return b"{}"

    U.get("http://ledger.test:8787/v1/client/manifest", "secret-token-123", lambda req, timeout=None: seen.append(req) or R())
    assert "secret-token-123" not in seen[0].full_url
    assert seen[0].get_header("Authorization") == "Bearer secret-token-123"


def test_doctor_failure_reason_is_the_first_fail_line():
    class P:
        returncode, stdout = 1, "[PASS] a\n[FAIL] Background jobs loaded: not loaded: ship\n   fix: x\n"
    assert U.doctor_ok("/x", "py", run=lambda *a, **k: P) == (False, "health check failed: Background jobs loaded: not loaded: ship")


def test_installer_saves_options_and_adds_the_update_job():
    sh = (Path(__file__).resolve().parent.parent / "client" / "install.sh").read_text()
    assert "plist update 3600 bloom-update.py" in sh and '> "$APP/install.json"' in sh
    assert '"${APP:?}/install.json"' in sh                              # uninstall removes it


# ---- server side ----

def test_manifest_has_a_hash_per_file_and_version(tmp_path):
    d, man = server_client(tmp_path, NEW)
    assert man["version"] == PA.client_version(d, tmp_path / "nolib")
    assert {f["path"]: f["sha256"] for f in man["files"]} == {n: h(b) for n, b in NEW.items()}


def test_manifest_and_files_need_the_machine_token(web):  # noqa: F811
    assert web("GET", "/v1/client/manifest")[0] == 401
    assert web("GET", "/v1/client/manifest", token="wrong")[0] == 401
    assert web("GET", "/v1/client/files/bloom-ship.py")[0] == 401
    st, _, body = web("GET", "/v1/client/manifest", token="mac1-token")
    man = json.loads(body)
    assert st == 200 and man["version"] and any(f["path"] == "bloom-ship.py" for f in man["files"])
    st, _, data = web("GET", "/v1/client/files/bloom-ship.py", token="mac1-token")
    assert st == 200 and h(data) == next(f["sha256"] for f in man["files"] if f["path"] == "bloom-ship.py")
    assert web("GET", "/v1/client/files/..%2Fserver.py", token="mac1-token")[0] == 404
    assert web("GET", "/v1/client/files/nope.py", token="mac1-token")[0] == 404
    assert web("GET", "/v1/client/manifest?token=mac1-token")[0] == 401   # a token in the URL is not accepted


def test_report_is_stored_and_shown_per_mac(web):  # noqa: F811
    cur = PA.client_version()
    assert web("POST", "/v1/client/report", b"{}", "mac1-token")[0] == 400
    assert web("POST", "/v1/client/report", b"{}")[0] == 401
    st = CU.status_for(web.db, ["mac1"])["mac1"]
    assert st["state"] == "no-updater" and "reinstall" in st["text"]
    assert web("POST", "/v1/client/report", json.dumps({"version": cur, "state": "ok"}).encode(), "mac1-token")[0] == 200
    st = CU.status_for(web.db, ["mac1"])["mac1"]
    assert st["current"] and st["text"].endswith(": current")
    web("POST", "/v1/client/report", json.dumps({"version": "old", "state": "updating"}).encode(), "mac1-token")
    assert CU.status_for(web.db, ["mac1"])["mac1"]["text"] == "Client old: updating"
    web("POST", "/v1/client/report", json.dumps({"version": "old", "state": "failed", "reason": "checksum mismatch for x"}).encode(), "mac1-token")
    st = CU.status_for(web.db, ["mac1"])["mac1"]
    assert st["text"] == "Client old: update failed: checksum mismatch for x" and not st["current"]
