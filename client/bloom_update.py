"""Client self-update (stdlib only). The logic behind bloom-update.py, kept importable so it can be tested without a Mac.

An hourly check, while Darkbloom has no request in flight. A Mac that has been busy at every check for BUSY_MAX_S
(a Studio serving around the clock is never idle on the hour) updates anyway: step 4 restarts only the ledger's own jobs,
never Darkbloom, so the only cost is a few seconds without power samples.
  1. GET <ledger>/v1/client/manifest (version + SHA-256 per file), then each changed file from /v1/client/files/<name>.
     The machine token goes in the Authorization header only: never in a URL, never printed or logged.
  2. The files are staged in client.stage (a copy of the current client, so local files such as control.json stay) and every
     hash is checked. Any mismatch discards the stage and changes nothing.
  3. client is renamed to client.bak and the stage to client (the previous client is kept for the rollback).
  4. Only the dev.bloom-ledger.* LaunchAgents that are already installed are restarted (never io.darkbloom.*, never
     com.*.darkbloom-*, never the updater itself). No job is added or removed, so an update cannot turn a feature on or off:
     which jobs exist, and the install options in install.json and control.json, are the installer's and stay as they were.
     The one plist edit is ensure_watch(): the "now" job gets a WatchPaths entry on the Sandbox agent's status.json (what
     install.sh writes for a new install) so an older install runs it when that file changes, not only every 60 s.
  5. The doctor runs. If it fails, client.bak comes back, the jobs restart again, and the failure is reported to the ledger.
Nothing outside <app>/client, <app>/client.stage, <app>/client.bak and <app>/update-state.json is written."""
import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PREFIX = "dev.bloom-ledger."
SELF_JOB = PREFIX + "update"
PROTECTED = ("install.json", "control.json", "ledger.json", "bloomgauge-mode.json")    # the installer's and the owner's files: a manifest can never replace them
STATE_FILE = "update-state.json"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*$")
STATE_STALE_S = 120.0
BUSY_MAX_S = 6 * 3600.0     # busy at every hourly check for this long: update anyway
MAX_FILE = 8 * 1024 * 1024
TIMEOUT_S = 30


class UpdateError(Exception):
    """A refusal or failure with a reason fit to show on the ledger page (never contains the token)."""


def safe_name(name):
    """True for a plain relative path inside the client folder: no '..', no leading slash, no hidden or odd names."""
    return (isinstance(name, str) and len(name) <= 200 and bool(NAME_RE.match(name)) and ".." not in name.split("/")
            and name not in PROTECTED)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def local_version(client_dir, names):
    """The version the server computes (sha256 of each name and its bytes, in name order), over the manifest's own names. "" when one is missing."""
    h = hashlib.sha256()
    for name in sorted(names):
        try:
            h.update(name.encode() + b"\0" + (Path(client_dir) / name).read_bytes() + b"\0")
        except OSError:
            return ""
    return h.hexdigest()[:12]


def is_idle(home, now=None, read=None):
    """True when Darkbloom has no request in flight: its state file is missing or stale (not running), or says nothing is running or queued."""
    now = time.time() if now is None else now
    try:
        d = json.loads((Path(home) / "daemon-state.json").read_text()) if read is None else read()
        if not isinstance(d, dict):
            return True
        if now - float(d.get("written_at", 0)) > STATE_STALE_S:
            return True
    except (OSError, ValueError, TypeError):
        return True
    if d.get("inference_active") or d.get("request_work_pending") or d.get("load_transition_active"):
        return False
    return not any(isinstance(m, dict) and (m.get("running") or 0) > 0
                   for m in (d.get("capacity") or {}).get("model_activity", []) if isinstance(d.get("capacity"), dict))


def parse_manifest(raw):
    """(version, {name: (sha256, mode)}) or raises UpdateError."""
    try:
        d = json.loads(raw)
        version = d["version"]
        files = {}
        for f in d["files"]:
            name, digest = f["path"], f["sha256"]
            if not safe_name(name) and name not in PROTECTED:
                raise UpdateError("manifest names an unsafe path")
            if not (isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)):
                raise UpdateError("manifest has a bad checksum")
            if name in PROTECTED:
                continue
            files[name] = (digest, 0o755 if f.get("mode") == 0o755 else 0o644)
    except (ValueError, KeyError, TypeError) as e:
        raise UpdateError("manifest not understood") from e
    if not isinstance(version, str) or not files:
        raise UpdateError("manifest not understood")
    return version, files


def get(url, token, opener):
    """GET with the token in the Authorization header. Raises UpdateError with a reason that never contains the token."""
    req = urllib.request.Request(url)
    req.add_header("Authorization", "Bearer " + token)
    try:
        with opener(req, timeout=TIMEOUT_S) as r:
            data = r.read(MAX_FILE + 1)
    except urllib.error.HTTPError as e:
        raise UpdateError("ledger answered %d" % e.code) from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise UpdateError("ledger not reachable") from e
    if len(data) > MAX_FILE:
        raise UpdateError("a file was larger than allowed")
    return data


def stage_update(client_dir, stage_dir, files, download):
    """Build stage_dir: a copy of client_dir with every changed file replaced by its verified download. Raises UpdateError on a hash
    mismatch (the stage is removed). Returns the names that changed."""
    client_dir, stage_dir = Path(client_dir), Path(stage_dir)
    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    shutil.copytree(client_dir, stage_dir, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
    changed = []
    try:
        for name, (digest, mode) in sorted(files.items()):
            cur = client_dir / name
            try:
                if sha256(cur.read_bytes()) == digest:
                    continue
            except OSError:
                pass
            data = download(name)
            if sha256(data) != digest:
                raise UpdateError("checksum mismatch for " + name + ": nothing was changed")
            dest = stage_dir / name
            if dest.resolve().parent != dest.parent.resolve() and stage_dir.resolve() not in dest.resolve().parents:
                raise UpdateError("unsafe path " + name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".part")
            tmp.write_bytes(data)
            os.chmod(tmp, mode)
            os.replace(tmp, dest)
            changed.append(name)
        for name, (digest, _mode) in files.items():     # every file, changed or not, must match before anything is swapped in
            if sha256((stage_dir / name).read_bytes()) != digest:
                raise UpdateError("checksum mismatch for " + name + ": nothing was changed")
    except (UpdateError, OSError):
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise
    return changed


def swap_in(app):
    """client -> client.bak, client.stage -> client. Two renames; the previous client stays for the rollback."""
    app = Path(app)
    bak = app / "client.bak"
    if bak.exists():
        shutil.rmtree(bak)
    os.rename(app / "client", bak)
    os.rename(app / "client.stage", app / "client")


def swap_back(app):
    app = Path(app)
    failed = app / "client.failed"
    if failed.exists():
        shutil.rmtree(failed)
    os.rename(app / "client", failed)
    os.rename(app / "client.bak", app / "client")
    shutil.rmtree(failed, ignore_errors=True)


def our_jobs(agents_dir):
    """Labels of the installed dev.bloom-ledger.* LaunchAgents, minus the updater itself. Nothing else is ever listed."""
    out = []
    for p in sorted(Path(agents_dir).glob(PREFIX + "*.plist")):
        label = p.name[:-len(".plist")]
        if label.startswith(PREFIX) and re.fullmatch(r"[A-Za-z0-9.-]+", label) and label != SELF_JOB:
            out.append(label)
    return out


def restart_jobs(labels, uid=None, run=subprocess.run):
    """Kick each job. A label outside dev.bloom-ledger.* is refused, whoever asks."""
    uid = os.getuid() if uid is None else uid
    for label in labels:
        if not label.startswith(PREFIX) or label == SELF_JOB:
            raise UpdateError("refused to restart " + label)
        run(["launchctl", "kickstart", "-k", "gui/%d/%s" % (uid, label)], capture_output=True, timeout=30)


WATCH_JOB = PREFIX + "now"


def ensure_watch(agents_dir, watch_path, uid=None, run=subprocess.run, sleep=time.sleep):
    """Make the "now" LaunchAgent's WatchPaths exactly [watch_path] (the Sandbox agent's status.json), keeping every other
    key as it was, then reload that one job. True when the plist was changed or the job was found not loaded and is now.
    Nothing happens, and False comes back, when there is no watch path (no Sandbox add-on), no "now" plist, an unreadable
    one, or it already has that entry and the job is loaded. When the entry is already there but the job is not loaded
    (an earlier run died between bootout and bootstrap) the job is bootstrapped again. A reload that fails puts the old
    plist back (written whole, then moved into place). Only dev.bloom-ledger.now is touched; never raises."""
    try:
        if not isinstance(watch_path, str) or not watch_path.startswith("/"):
            return False
        p = Path(agents_dir) / (WATCH_JOB + ".plist")
        old = p.read_bytes()
        d = plistlib.loads(old)
        if not isinstance(d, dict) or d.get("Label") != WATCH_JOB:
            return False
        uid = os.getuid() if uid is None else uid
        target = "gui/%d" % uid

        def load():
            for _ in range(5):
                r = run(["launchctl", "bootstrap", target, str(p)], capture_output=True, timeout=30)
                if getattr(r, "returncode", 0) == 0:
                    return True
                sleep(1)
            return False

        def write(data):
            tmp = p.with_name(p.name + ".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, p)

        if d.get("WatchPaths") == [watch_path]:
            r = run(["launchctl", "print", target + "/" + WATCH_JOB], capture_output=True, timeout=30)
            if getattr(r, "returncode", 0) == 0:
                return False
            return load()   # the plist is right but the job is not loaded: bring it back
        d["WatchPaths"] = [watch_path]
        write(plistlib.dumps(d))
        run(["launchctl", "bootout", target + "/" + WATCH_JOB], capture_output=True, timeout=30)
        if load():
            return True
        write(old)   # could not load the new one: back to what worked
        load()
        return False
    except Exception:  # noqa: BLE001 - a plist that cannot be changed never fails an update check
        return False


def doctor_ok(client_dir, python, run=subprocess.run):
    """(ok, reason) from the new client's doctor (exit 1 on any FAIL)."""
    try:
        r = run([python, str(Path(client_dir) / "bloom-doctor.py")], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return False, "health check could not run"
    if r.returncode == 0:
        return True, ""
    fails = [ln[7:].strip() for ln in (r.stdout or "").splitlines() if ln.startswith("[FAIL]")]
    return False, "health check failed: " + (fails[0] if fails else "doctor exit %d" % r.returncode)


def read_state(app):
    try:
        d = json.loads((Path(app) / STATE_FILE).read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write_state(app, d):
    p = Path(app) / STATE_FILE
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(d, sort_keys=True) + "\n")
    os.replace(tmp, p)


def busy_ok(app, idle_now, now=None):
    """True when this check may go on: Darkbloom is idle, or it has been busy at every check for BUSY_MAX_S. The first busy
    check is remembered in update-state.json (busy_since); an idle check forgets it."""
    now = time.time() if now is None else now
    st = read_state(app)
    since = st.get("busy_since")
    if idle_now:
        if since is not None:
            st.pop("busy_since", None)
            write_state(app, st)
        return True
    if not isinstance(since, (int, float)) or since > now:
        st["busy_since"] = now
        write_state(app, st)
        return False
    return now - since >= BUSY_MAX_S


def run(app, home, agents_dir, fetch_manifest, download, healthy, restart, report, idle, python="python3", force=False):
    """One update check. Returns "idle-wait", "current", "updated", "failed" or "skipped". Never raises."""
    app = Path(app)
    client = app / "client"
    if not busy_ok(app, idle()):
        return "idle-wait"
    try:
        version, files = parse_manifest(fetch_manifest())
    except UpdateError as e:
        report("failed", None, "could not fetch the update list: " + str(e))
        return "failed"
    have = local_version(client, files)
    if have == version:
        report("ok", version, None)
        return "current"
    if not force and read_state(app).get("failed_version") == version:
        return "skipped"            # this exact version already failed here; wait for the next one rather than loop
    report("updating", have or None, None)
    try:
        stage_update(client, app / "client.stage", files, download)
        swap_in(app)
    except (UpdateError, OSError) as e:
        report("failed", have or None, str(e) if isinstance(e, UpdateError) else "could not stage the update")
        write_state(app, {"failed_version": version, "reason": str(e)[:200], "at": time.time()})
        return "failed"
    try:
        restart(our_jobs(agents_dir))
        ok, why = healthy(client)
    except (UpdateError, OSError, subprocess.SubprocessError) as e:
        ok, why = False, "restart failed: " + str(e)[:100]
    if not ok:
        try:
            swap_back(app)
            restart(our_jobs(agents_dir))
            why += " (rolled back to the previous client)"
        except (UpdateError, OSError, subprocess.SubprocessError):
            why += " (rollback also failed: rerun the installer)"
        write_state(app, {"failed_version": version, "reason": why[:200], "at": time.time()})
        report("failed", have or None, why)
        return "failed"
    write_state(app, {})
    report("ok", version, None)
    return "updated"
