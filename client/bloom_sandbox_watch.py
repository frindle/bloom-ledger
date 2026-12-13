"""Sandbox health watch and self-heal, Mac side (stdlib only). Off unless control.json says {"sandbox_heal": true} (the
installer writes it with --sandbox-heal). Called once per bloom-now run (every 60 s) as step(home, here, snap, now); no job and no
process of its own.

Detection reads LOCAL FILES ONLY (the Sandbox agent's status.json, agent.log, process.json, enroll.json, agent.json and the
provider-run.json under <home>) and builds a short list of open alerts for the status post: {"key", "severity", "title",
"message", "url"?}. The ledger server turns them into alerts and phone pushes. Nothing in the block carries a host id, a path, a
key or a token; the only thing that leaves is the device link and code the owner has to approve.

Actions (only with sandbox_heal on, each limited to what is named here):
  slot recovery  when slots need recovery, status.json is fresh with 0 jobs: TERM the agent, move the stale runtime.snapshot
                 files to a backup folder, kickstart the Sandbox agent's own LaunchAgent. At most 2 tries per rolling 24 h,
                 30 min apart; never while the maintenance marker (<home>/sandbox-maintenance.json) or a 30 min version grace
                 is active.
  re-enroll      app_attest_key_unusable with no later session_established, held for 300 s: start
                 `darkbloom sandbox setup --yes --no-browser --linux-slots L --macos-slots M` detached, L and M from the Mac's own
                 agent.json. One at a time (pgrep), 30 min apart, at most 6 per 24 h. The device link and code come from enroll.json.
Never: --force, `darkbloom start`, anything for io.darkbloom.provider, report, uninstall, pause. Argv lists, no shell.
State lives in the client's app-support folder (the parent of the client folder), file sandbox-watch.json (0600)."""
import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import statistics
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

import bloom_power_lib as P

CONFIG_NAME = "control.json"
STATE_NAME = "sandbox-watch.json"
MARKER_NAME = "sandbox-maintenance.json"
RESTART_TIMEOUT_S = 900                   # one `darkbloom restart`: up to 600 s to drain and 180 s for the new process, plus slack
RESTART_MARKER_S = RESTART_TIMEOUT_S + 300
CLAIM_NAME = "sandbox-healer.json"        # per-Mac claim {"healer": "bin"|"ledger"|"bloomgauge"}: who may fix this Mac's Sandbox
HEALER = "ledger"
OWNER_FIX = "bl-autofix"                  # marker owners are ours alone; the other healer's "autofix"/"reenroll" stay foreign
OWNER_REENROLL = "bl-reenroll"
OWNER_SHARE = "bl-share"                  # the models-share hold: it stops restarts, it does not mean the Sandbox is under maintenance
REENROLL_LOG = "sandbox-reenroll.log"
AGENT_JOB = "io.darkbloom.sandbox.agent"

VERSION_GRACE_S = 30 * 60
STATUS_STALE_S = 600
FIX_STATUS_MAX_AGE_S = 120
SLOTS_STUCK_S = 600
AGENT_DOWN_S = 180
DISCONNECTED_S = 600
HOST_CHANGE_WINDOW_S = 24 * 3600
HOST_LATCH_S = 15 * 60          # host_id_changed stays in the post this long (the server checks about every 300 s)
FIX_MAX_PER_DAY = 2
FIX_WINDOW_S = 24 * 3600
FIX_COOLDOWN_S = 30 * 60
FIX_MARKER_S = 900
FIX_TAIL_MARKER_S = 300
LOG_TAIL_BYTES = 1 << 20
LOG_JOBS_BYTES = 8 << 20
MIN_JOBS_FOR_GAP = 10
NO_JOB_MIN_S = 6 * 3600
NO_JOB_P90_MULT = 3.0

HOLD_S = 300
COOLDOWN_S = 30 * 60
MAX_TRIES = 6
WINDOW_S = 24 * 3600
ENROLLED_WAIT_S = 20 * 60
RUN_MARKER_S = 600
RUN_MAX_S = 30 * 60             # a re-enroll run still alive after this is stuck: the marker is no longer renewed
ENROLL_MAX_AGE_S = 30 * 60
ENROLL_SKEW_S = 60

MEMORY_RE = re.compile(r"(insufficient|not enough|no|low)[ _]+(free[ _]+)?memory|memory[_ ]pressure|does not fit|"
                       r"doesn'?t fit|exceeds (free |available )?memory|out of memory|\boom\b|no_memory", re.I)
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
LINK_RE = re.compile(r"(https?://\S+/device\?code=([A-Za-z0-9-]+))")
ENROLLED_RE = re.compile(r"(?m)^\W*Enrolled\b")
CODE_RE = re.compile(r"^[A-Za-z0-9-]{4,32}$")

# key -> (severity, title). Messages are fixed text with no paths, ids or keys.
CONDS = {
    "slots_recovery": ("warning", "Sandbox slots need recovery"),
    "slots_stuck": ("warning", "Sandbox has no free slots"),
    "host_id_changed": ("notice", "Sandbox host ID changed"),
    "app_attest": ("critical", "Sandbox App Attest failing"),
    "agent_down": ("critical", "Sandbox agent is down"),
    "status_stale": ("warning", "Sandbox status file is stale"),
    "disconnected": ("warning", "Sandbox agent is disconnected"),
    "disk_offline": ("critical", "Sandbox image disk offline"),
    "no_jobs": ("warning", "No sandbox job for a long time"),
    "autofix_failed": ("critical", "Sandbox slot auto-fix failed"),
    "autofix_limit": ("critical", "Sandbox slot auto-fix limit reached"),
    "reenroll_cap": ("critical", "Sandbox re-enroll gave up"),
    "reenroll_nosession": ("critical", "Sandbox re-enrolled but no session"),
    "reenroll_stuck": ("critical", "Sandbox re-enroll is stuck"),
}
STUCK_MSG = "The re-enroll command has been running for over %d min without finishing; automatic alerts are back on" % (RUN_MAX_S // 60)
FIX_CONDS = ("autofix_failed", "autofix_limit", "reenroll_stuck")   # about the fix itself: the marker and grace never hide them
MAX_ALERTS = 12


# ---------------------------------------------------------------- small helpers
def enabled(client_dir):
    """True only when control.json next to the client says {"sandbox_heal": true}."""
    try:
        cfg = json.loads((Path(client_dir) / CONFIG_NAME).read_text())
    except (OSError, ValueError):
        return False
    return isinstance(cfg, dict) and cfg.get("sandbox_heal") is True


def _load(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


CLAIM_MAX = 4096


def claim_allows(paths):
    """True when this Mac may be healed by the ledger: no claim file (opt-in only) or a regular claim file naming "ledger". A claim naming
    another healer, or one that cannot be read, is not a regular file, is oversized or is not valid JSON, means detect only. Never
    blocks (non-blocking open, 4 KiB read) and never raises."""
    path = str(paths.claim)
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    except Exception:
        return False
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False
        c = json.loads(os.read(fd, CLAIM_MAX).decode("utf-8"))
        return isinstance(c, dict) and c.get("healer") == HEALER
    except Exception:
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _dict(v):
    return v if isinstance(v, dict) else {}


def _list(v):
    return v if isinstance(v, list) else []


def _num(v):
    """An int from an int or an integral float (not a bool, not text), else None."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v == v and abs(v) < 1e15 and v == int(v):
        return int(v)
    return None


def _tail(path, nbytes):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - nbytes))
            data = f.read()
        text = data.decode("utf-8", "replace")
        return text.split("\n", 1)[-1] if size > nbytes else text
    except OSError:
        return ""


def _mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def _stamp(now):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))


def hash_host(salt, host_id):
    return hashlib.sha256((salt + "|" + str(host_id)).encode()).hexdigest()[:24]


def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (PermissionError, ValueError, TypeError, OverflowError):
        return True if isinstance(pid, int) else False
    return True


class Paths:
    """Where the Sandbox agent's files are. `agent` is the folder that holds status.json (found the same way the status
    snapshot finds it), `home` is Darkbloom's own folder (~/.darkbloom)."""
    def __init__(self, home, agent=None, plist=P.SANDBOX_PLIST, env=None):
        self.home = Path(home)
        if agent is None:
            try:
                found, _ = P.resolve_sandbox_status(env, plist)
            except Exception:  # noqa: BLE001
                found = None
            agent = found.parent if found else Path(os.path.expanduser("~/DarkbloomSandbox/agent"))
        self.agent = Path(agent)
        self.sandbox = self.agent.parent
        self.plist = Path(os.path.expanduser(plist))
        self.status = self.agent / "status.json"
        self.log = self.agent / "agent.log"
        self.controller = self.agent / "controller"
        self.binary = self.sandbox / "app/DarkbloomSandbox.app/Contents/MacOS/darkbloom-sandbox"
        self.marker = self.home / MARKER_NAME
        self.claim = self.home / CLAIM_NAME
        self.setup_bin = self.home / "bin" / "darkbloom"
        self.setup_log = self.home / REENROLL_LOG

    def installed(self):
        return self.plist.exists() or any((self.agent / n).exists() for n in ("status.json", "agent.json", "process.json"))


# ---------------------------------------------------------------- maintenance marker (the same file sandbox-watch uses)
def read_marker(paths, now):
    m = _load(paths.marker)
    if isinstance(m, dict):
        try:
            if float(m.get("until", 0)) > now:
                return m
        except (TypeError, ValueError):
            pass
    return None


class MarkerBusy(OSError):
    """The marker's lock file cannot be opened or stayed locked past the short bounded wait."""


LOCK_TRIES = 25
LOCK_STEP_S = 0.02


@contextlib.contextmanager
def _locked(paths):
    """Exclusive flock on <marker>.lock so a check and the write or unlink that follows it are one step. Non-blocking with a
    bounded retry (about half a second); raises MarkerBusy (an OSError) when the lock file is unwritable or stays locked."""
    lock = paths.marker.with_name(paths.marker.name + ".lock")
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as e:
        raise MarkerBusy(str(e))
    try:
        for i in range(LOCK_TRIES):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if i == LOCK_TRIES - 1:
                    raise MarkerBusy("marker lock busy")
                time.sleep(LOCK_STEP_S)
        yield
    finally:
        os.close(fd)                                   # closing the descriptor drops the lock


def _write_marker(paths, until, reason, owner, now):
    tmp = paths.marker.with_suffix(".tmp")
    tmp.write_text(json.dumps({"until": until, "reason": reason, "owner": owner, "set_at": now}))
    os.replace(tmp, paths.marker)


def claim_marker(paths, seconds, reason, owner, now, shrink=False):
    """Take (or renew) the maintenance marker for `owner`, atomically: under the lock the marker is read again, and a live
    marker of ANOTHER owner means False and nothing changes. Our own live marker is renewed and keeps its later `until`
    (`shrink=True` sets exactly now+seconds, for the short settling marker after a long one). Any failure to lock or write
    returns False: the caller must not act."""
    try:
        with _locked(paths):
            cur = read_marker(paths, now)
            until = now + seconds
            if cur:
                if cur.get("owner") != owner:
                    return False
                if not shrink:
                    until = max(until, float(cur["until"]))
            _write_marker(paths, until, reason, owner, now)
            return True
    except (OSError, ValueError):
        return False


def set_marker(paths, seconds, reason, owner, now):
    """Unconditional write (never shortens a live marker). No production caller is left: owners use claim_marker. Kept for
    tests and tools that need to put a marker down without the owner check."""
    with _locked(paths):
        cur = read_marker(paths, now)
        until = now + seconds
        if cur:
            until = max(until, float(cur["until"]))
        _write_marker(paths, until, reason, owner, now)


def clear_marker(paths, owner):
    """Remove the marker only if it is ours; the owner check and the unlink happen under the lock. If the lock cannot be
    taken the marker stays (it expires on its own)."""
    try:
        with _locked(paths):
            m = _load(paths.marker)
            if not isinstance(m, dict) or m.get("owner") != owner:     # a foreign or unreadable marker stays
                return
            try:
                paths.marker.unlink()
            except OSError:
                pass
    except OSError:
        return


# ---------------------------------------------------------------- parsing
def parse_log(text):
    lines = text.splitlines()
    start = 0
    for i, ln in enumerate(lines):
        if " agent_starting " in ln:
            start = i
    recov = []
    for ln in lines[start:]:
        m = re.search(r"slot_needs_recovery profile=(\w+) slot=(\d+)", ln)
        if m:
            recov.append((m.group(1), int(m.group(2))))
    last = {}
    for i, ln in enumerate(lines):
        for key, pat in (("attest", ("app_attest_key_unusable", "session_proof_failed")),
                         ("established", (" session_established ",)),
                         ("disk_off", (" work_disk_offline ",)),
                         ("disk_on", (" work_disk_online ",))):
            if any(p in ln for p in pat):
                last[key] = i
    return {"recovery": sorted(set(recov)),
            "app_attest": "attest" in last and last["attest"] > last.get("established", -1),
            "disk_off": "disk_off" in last and last["disk_off"] > last.get("disk_on", -1),
            "memory_fit": any(MEMORY_RE.search(ln) for ln in lines[-100:])}


def job_finish_times(text):
    return sorted({float(m.group(1)) for m in re.finditer(r'"event":"job_finished","at":(\d+(?:\.\d+)?)', text)})


def usual_gap(finishes):
    if len(finishes) < MIN_JOBS_FOR_GAP:
        return None
    finishes = sorted(finishes)
    gaps = sorted(b - a for a, b in zip(finishes, finishes[1:]))
    p90 = gaps[min(len(gaps) - 1, int(0.9 * len(gaps)))]
    return max(NO_JOB_MIN_S, NO_JOB_P90_MULT * p90, 3 * statistics.median(gaps))


def _slot_sum(status, field):
    tot = 0
    for v in _dict(status.get("slots")).values():
        n = _num(_dict(v).get(field, 0))
        tot += n or 0
    return tot


def free_slots(status):
    return _slot_sum(status, "free")


def total_slots(status):
    return _slot_sum(status, "total")


def _disk_mount(images_root):
    parts = Path(str(images_root)).parts
    if len(parts) >= 3 and parts[1] == "Volumes":
        return str(Path(*parts[:3]))
    return str(images_root)


def log_state(text):
    """{'bad', 'healthy'} from an agent.log tail for the re-enroll check: the segment starts at the last agent_starting or
    enrollment_finished; bad = app_attest_key_unusable with no session_established after it."""
    lines = text.splitlines()
    start = 0
    for i, ln in enumerate(lines):
        if " agent_starting " in ln or " enrollment_finished " in ln:
            start = i
    seg = lines[start:]
    bad_i = [i for i, ln in enumerate(seg) if "app_attest_key_unusable" in ln]
    ok_i = [i for i, ln in enumerate(seg) if " session_established " in ln]
    last_bad, last_ok = (bad_i or [-1])[-1], (ok_i or [-1])[-1]
    return {"bad": last_bad > last_ok, "healthy": last_ok > last_bad}


def parse_slots(agent_json):
    """(linux, macos) from agent.json workers.*.slots, or None."""
    try:
        w = agent_json["workers"]
        lin, mac = int(w["linux_arm64"]["slots"]), int(w["macos_arm64"]["slots"])
        return (lin, mac) if lin >= 0 and mac >= 0 and lin + mac > 0 else None    # 0/0 counts as missing
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


LINK_HOST = "darkbloom.dev"
_HOST_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-.")


def _darkbloom_host(netloc):
    """darkbloom.dev or a subdomain of it (the device link is on api-sandbox.darkbloom.dev). Lower-case letters, digits, dots and
    dashes only, so userinfo (@) and a port (:) never pass; no regex, so no slow match on long input."""
    if not netloc or any(c not in _HOST_CHARS for c in netloc):
        return False
    if netloc == LINK_HOST:
        return True
    head = netloc[:-len(LINK_HOST) - 1]
    return netloc.endswith("." + LINK_HOST) and all(head.split("."))


def _darkbloom_url(url):
    """https on darkbloom.dev or one of its subdomains only. Anything with userinfo, a port, a backslash, whitespace or a control
    character is refused before the parser looks at it (browsers and urlsplit disagree about `\\` and `@`)."""
    if not isinstance(url, str) or len(url) > 300:
        return False
    if any(c == "\\" or c.isspace() or ord(c) < 32 or ord(c) >= 127 for c in url):
        return False
    try:
        u = urlsplit(url)
    except ValueError:
        return False
    return u.scheme == "https" and _darkbloom_host(u.netloc)


def parse_enroll(enroll, now, started_at=None):
    """(code, url) from enroll.json (sandbox >= 1.3.14 writes the link there instead of printing it), or None. Needs state
    waiting_for_approval, an https darkbloom.dev URL and a fresh file: updated_at no older than the run's start (started_at),
    or no older than ENROLL_MAX_AGE_S when the start is unknown."""
    if not isinstance(enroll, dict) or enroll.get("state") != "waiting_for_approval":
        return None
    code, url = str(enroll.get("user_code", "")), str(enroll.get("verification_uri_complete", ""))
    if not CODE_RE.match(code) or not _darkbloom_url(url):
        return None
    try:
        upd = float(enroll.get("updated_at"))
    except (TypeError, ValueError):
        return None
    floor = (started_at - ENROLL_SKEW_S) if started_at else (now - ENROLL_MAX_AGE_S)
    return (code, url) if upd >= floor else None


def parse_reenroll_log(text):
    """Links printed by an older sandbox, and whether setup says Enrolled."""
    text = ANSI_RE.sub("", text or "")
    links = []
    for m in LINK_RE.finditer(text):
        if m.group(2) not in [c for c, _ in links] and _darkbloom_url(m.group(1)):
            links.append((m.group(2), m.group(1)))
    return {"links": links, "enrolled": bool(ENROLLED_RE.search(text))}


# ---------------------------------------------------------------- the only code that touches processes
def setup_argv(binary, linux, macos):
    """The one command the re-enroll builds. No --force, no start, no provider, no report, uninstall or pause."""
    return [str(binary), "sandbox", "setup", "--yes", "--no-browser", "--linux-slots", str(int(linux)), "--macos-slots", str(int(macos))]


class RealOps:
    """Every process this module starts or signals. Tests replace it with a fake."""
    def __init__(self, paths, run=subprocess.run, popen=subprocess.Popen, sleep=time.sleep):
        self.paths, self._run, self._popen, self._sleep = paths, run, popen, sleep

    def _pgrep(self, pattern):
        r = self._run(["pgrep", "-f", pattern], capture_output=True, text=True, timeout=15)
        return r.stdout.split()

    def setup_running(self):
        return bool(self._pgrep("darkbloom sandbox setup"))

    def launch(self, linux, macos):
        if self.setup_running():
            return "BUSY"
        try:
            self.paths.setup_log.parent.mkdir(parents=True, exist_ok=True)
            with open(self.paths.setup_log, "w") as log:
                self._popen(setup_argv(self.paths.setup_bin, linux, macos), stdin=subprocess.DEVNULL, stdout=log,
                            stderr=subprocess.STDOUT, start_new_session=True)
        except OSError:
            return "ERROR"
        return "LAUNCHED"

    def agent_pid(self):
        return (self._pgrep("^%s agent " % self.paths.binary) or [None])[0]

    def term_agent(self):
        self._run(["pkill", "-TERM", "-f", "^%s agent " % self.paths.binary], capture_output=True, timeout=15)

    def kickstart(self):
        self._run(["launchctl", "kickstart", "gui/%d/%s" % (os.getuid(), AGENT_JOB)], capture_output=True, timeout=30)

    def sleep(self, s):
        self._sleep(s)


# ---------------------------------------------------------------- observation and conditions
def observe(paths, now, alive=pid_alive):
    status = _load(paths.status)
    st = dict(status) if isinstance(status, dict) else None
    if st is not None:                        # a bad field is skipped (None / empty), never fatal
        st["slots"] = {k: v for k, v in _dict(st.get("slots")).items() if isinstance(v, dict)}
        st["disks"] = _list(st.get("disks"))
        st["jobs_running"] = _num(st.get("jobs_running", 0))
    mt = _mtime(paths.status)
    ts = None
    if st:
        try:
            ts = float(st.get("updated_at"))
        except (TypeError, ValueError):
            ts = None
    stamps = [x for x in (mt, ts) if x]
    proc = _dict(_load(paths.agent / "process.json"))
    pid = proc.get("pid") if isinstance(proc.get("pid"), int) and not isinstance(proc.get("pid"), bool) else None
    enroll = _load(paths.agent / "enroll.json")
    enroll = enroll if isinstance(enroll, dict) else {}
    host = (enroll or _dict(_load(paths.agent / "state/enrollment.json"))).get("host_id")
    agent_json = _load(paths.agent / "agent.json")
    agent_json = agent_json if isinstance(agent_json, dict) else {}
    roots = [d.get("images_root") for d in _list(agent_json.get("disks")) if isinstance(d, dict)]
    prov = _dict(_load(paths.home / "provider-run.json"))
    log = parse_log(_tail(paths.log, LOG_TAIL_BYTES))
    reasons = [b["reason"] for b in (st or {}).values() if isinstance(b, dict) and isinstance(b.get("reason"), str)]
    return {"status": st, "status_age": now - max(stamps) if stamps else None,
            "agent_alive": alive(pid) if pid is not None else None, "log": log,
            "finishes": job_finish_times(_tail(paths.log, LOG_JOBS_BYTES)) if paths.log.exists() else [],
            "host_id": host, "enroll": enroll, "agent_json": agent_json,
            "disk_paths_missing": [p for p in roots if p and not os.path.isdir(_disk_mount(p))],
            "versions": {"darkbloom": str(prov.get("version") or ""), "sandbox": str((st or {}).get("version") or proc.get("version") or "")},
            "memory_fit": log["memory_fit"] or any(MEMORY_RE.search(r) for r in reasons)}


def track_versions(obs, state, now):
    old = state.get("versions")
    cur = obs["versions"]
    if old is not None:
        changed = [k for k in cur if cur[k] and old.get(k) and cur[k] != old[k]]
        if changed:
            state["version_changed_at"] = now
    state["versions"] = {k: (cur[k] or (old or {}).get(k, "")) for k in cur}


def evaluate(obs, state, now):
    """{cond: detail} for every condition active now. Details are fixed text (no paths, ids or keys)."""
    st = obs["status"]
    since = state.setdefault("since", {})
    act = {}

    def track(key, on):
        if on:
            since.setdefault(key, now)
            return now - since[key]
        since.pop(key, None)
        return None

    age = obs["status_age"]
    if st is None or age is None or age > STATUS_STALE_S:
        act["status_stale"] = "The status file is missing or unreadable" if age is None else "The status file is %d s old" % age
    d = track("agent_down", obs["agent_alive"] is False)
    if d is not None and d >= AGENT_DOWN_S:
        act["agent_down"] = "The agent process has not been running for %d s" % d
    fresh = st is not None and age is not None and age <= STATUS_STALE_S
    d = track("disconnected", bool(fresh and st.get("session") not in (None, "connected")))
    if d is not None and d >= DISCONNECTED_S:
        act["disconnected"] = "The agent has had no session for %d min" % (d // 60)
    if obs["log"]["recovery"]:
        act["slots_recovery"] = "%d slot(s) report that they need recovery" % len(obs["log"]["recovery"])
    stuck = bool(fresh and total_slots(st) > 0 and free_slots(st) == 0 and st.get("jobs_running") == 0
                 and st.get("mode") == "accepting")
    d = track("slots_stuck", stuck)
    if d is not None and d >= SLOTS_STUCK_S:
        act["slots_stuck"] = "0 free slots with 0 jobs for %d min" % (d // 60)
    if obs["host_id"]:
        h = hash_host(state["salt"], obs["host_id"])
        old = state.get("host_hash")
        if old and old != h:
            state["host_changed_at"] = now
            state.pop("host_alert_seen", None)       # a new change starts its own latch period
        state["host_hash"] = h
    hc = state.get("host_changed_at")
    if hc and now - hc < HOST_CHANGE_WINDOW_S:
        seen = state.get("host_alert_seen")
        if seen and now - float(seen) >= HOST_LATCH_S and fresh and st.get("session") == "connected":
            state.pop("host_changed_at", None)       # reported for the latch period and the new host has a session: done
            state.pop("host_alert_seen", None)
        else:
            if not seen:
                state["host_alert_seen"] = now       # the alert stays up HOST_LATCH_S so a server check (about 300 s) sees it
            act["host_id_changed"] = ("The Mac enrolled again as a new Sandbox host. Approve it in the Darkbloom console if it "
                                      "asks; the old host can then be removed there")
    if obs["log"]["app_attest"]:
        act["app_attest"] = ("App Attest failure with no session since. A restart will not fix it; the Mac has to enroll "
                             "again. Self-heal does that automatically: the only thing needed from you is the approval tap on "
                             "the device-link notification")
    off = obs["log"]["disk_off"] or bool(obs["disk_paths_missing"])
    if fresh and any(isinstance(x, dict) and x.get("state") not in (None, "online") for x in st.get("disks", [])):
        off = True
    if off:
        act["disk_offline"] = "The Sandbox work disk is offline"
    thr = usual_gap(obs["finishes"])
    if fresh and thr and obs["finishes"] and st.get("mode") == "accepting" and st.get("session") == "connected" \
            and st.get("jobs_running") == 0 and free_slots(st) > 0 and obs["agent_alive"] is not False:
        silent = now - obs["finishes"][-1]
        if silent > thr:
            act["no_jobs"] = "No completed job for %.1f h (usual-gap threshold %.1f h)" % (silent / 3600, thr / 3600)
    return act


def suppression(cond, obs, state, now, paths):
    """Why this condition is not reported right now, or None. Fix-owned conditions ignore the marker and the grace."""
    if cond in FIX_CONDS:
        return None
    m = read_marker(paths, now)
    if m and m.get("owner") != OWNER_SHARE:      # a share outage can last hours: it must not hide the Sandbox alerts all that time
        return "maintenance marker"
    ch = state.get("version_changed_at")
    if ch and now - ch < VERSION_GRACE_S:
        return "version-change grace"
    if obs["memory_fit"] and cond in ("slots_stuck", "slots_recovery", "no_jobs"):
        return "memory"
    if cond == "slots_recovery" and state.get("autofix_failed"):
        return "handled by the auto-fix alerts"
    return None


# ---------------------------------------------------------------- slot recovery (tier 3)
def slot_dir(profile, slot):
    return ("macos-slot-%d" if profile.startswith("macos") else "slot-%d") % slot


def run_recovery(paths, obs, ops, now, wait_term=30, wait_back=60, step=0.2):
    """Returns (ok, message). Preconditions are checked again here. The agent's LaunchAgent relaunches it about a second after
    it exits, so the old pid is watched at `step` intervals and the snapshots are moved the moment it is gone; if a new agent
    is already up by then nothing is moved."""
    st = _load(paths.status)
    mt = _mtime(paths.status)
    if not isinstance(st, dict) or mt is None or now - mt > FIX_STATUS_MAX_AGE_S:
        return False, "status file missing or stale"
    if st.get("jobs_running") != 0:
        return False, "a job is running or jobs_running is unreadable"
    pid = ops.agent_pid()
    if not pid:
        return False, "no agent running"
    ops.term_agent()
    gone = False
    for _ in range(max(1, int(wait_term / step))):
        cur = ops.agent_pid()
        if not cur:
            gone = True
            break
        if cur != pid:
            return False, "the agent was restarted by launchd before the snapshots could be moved (nothing moved)"
        ops.sleep(step)
    if not gone:
        return False, "the agent was still running %d s after TERM (nothing moved)" % wait_term
    bk = paths.sandbox / ("recovery-backup-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime(now)) + "-auto")
    moved = 0
    for prof, slot in obs["log"]["recovery"]:
        d = slot_dir(prof, slot)
        src = paths.controller / d / "runtime.snapshot"
        if src.is_file():
            (bk / d).mkdir(parents=True, exist_ok=True)
            os.replace(src, bk / d / "runtime.snapshot")
            moved += 1
    ops.kickstart()
    new = None
    for _ in range(wait_back):
        new = ops.agent_pid()
        if new and new != pid:
            break
        new = None
        ops.sleep(1)
    if not new:
        return False, "the agent did not come back within %d s (%d snapshot(s) moved)" % (wait_back, moved)
    return True, "agent restarted, %d snapshot(s) moved" % moved


def _tier3(paths, obs, act, state, ops, now, dry, claimed=False):
    state["fixes"] = [t for t in state.get("fixes", []) if now - t < FIX_WINDOW_S]
    st = obs["status"]
    fresh_fix = st is not None and obs["status_age"] is not None and obs["status_age"] <= FIX_STATUS_MAX_AGE_S
    recov = "slots_recovery" in act
    if recov:
        why = None
        if not fresh_fix:
            why = "status not fresh"
        elif st.get("jobs_running") != 0:
            why = "jobs running"
        elif obs["agent_alive"] is False:
            why = "agent not running"
        elif len(state["fixes"]) >= FIX_MAX_PER_DAY:
            why = "daily limit"
            if not claimed:
                act["autofix_limit"] = "%d automatic recoveries in 24 h did not clear it" % FIX_MAX_PER_DAY
        elif read_marker(paths, now):
            why = "maintenance marker"
        elif state.get("version_changed_at") and now - state["version_changed_at"] < VERSION_GRACE_S:
            why = "version grace"
        elif state["fixes"] and now - state["fixes"][-1] < FIX_COOLDOWN_S:
            why = "cooldown"
        if not why and not dry:
            if not claim_marker(paths, FIX_MARKER_S, "slot auto-fix", OWNER_FIX, now):
                state["last_fix"] = {"what": "slot-recovery", "outcome": "held", "at": _stamp(now)}   # another owner holds the marker: no act
                why = "maintenance marker"
        if not why and not dry:
            state["fixes"].append(now)
            _save(paths, state)                    # the attempt counts even if we crash mid-way
            ok, msg = run_recovery(paths, obs, ops, now)
            state["last_fix"] = {"what": "slot-recovery", "outcome": "ok" if ok else "failed", "at": _stamp(now)}
            if ok:
                claim_marker(paths, FIX_TAIL_MARKER_S, "slot auto-fix settling", OWNER_FIX, time.time(), shrink=True)
            else:
                clear_marker(paths, OWNER_FIX)
                state["autofix_failed"] = msg
    if state.get("autofix_failed"):
        if recov:
            act["autofix_failed"] = "The automatic slot recovery failed; slots still need recovery"
        else:
            state.pop("autofix_failed", None)
    if "autofix_limit" in act and "autofix_failed" in act:
        act.pop("autofix_limit")


# ---------------------------------------------------------------- re-enroll
def _reenroll(paths, obs, act, state, ops, now, dry, claimed=False):
    """Returns the {"state", "tries_24h", "code"?, "link"?} block."""
    st = state.setdefault("reenroll", {})
    st["tries"] = [x for x in st.get("tries", []) if now - x < WINDOW_S]
    ls = log_state(_tail(paths.log, LOG_TAIL_BYTES))
    cur = parse_slots(obs["agent_json"])
    run = st.get("run")

    def block(name, **extra):
        return dict({"state": name, "tries_24h": len(st["tries"])}, **extra)

    if st.get("stuck"):
        if ops.setup_running():                       # the stuck setup is still alive: keep the alert up, start nothing else
            act["reenroll_stuck"] = STUCK_MSG
            return block("held")
        st.pop("stuck", None)
    if ls["healthy"] and not run:
        st.pop("bad_since", None)
        st.pop("nosession", None)
        if cur and sum(cur) > 0:
            st["good_slots"] = list(cur)
        return block("idle")
    if run:
        return _active_run(paths, obs, act, state, st, run, ls, cur, ops, now, dry, block)
    if not ls["bad"]:
        st.pop("bad_since", None)
        return block("idle")
    st.setdefault("bad_since", now)
    if claimed:                                   # detect only: another healer owns this Mac, so no hold, cap or launch of ours
        return block("claimed")
    held = now - st["bad_since"]
    if held < HOLD_S:
        return block("holding")
    m = read_marker(paths, now)
    if m and m.get("owner") != OWNER_REENROLL:             # our own marker from an earlier run never blocks the next try
        return block("held")
    if ops.setup_running():
        return block("held")
    last = max([x for x in (st.get("last_try"), st.get("last_fail")) if x] or [0])
    if len(st["tries"]) >= MAX_TRIES:
        act["reenroll_cap"] = "%d re-enroll tries in 24 h did not work. Automatic recovery is paused for this Mac" % MAX_TRIES
        return block("capped")
    if last and now - last < COOLDOWN_S:
        return block("cooldown")
    slots = tuple(cur or (st.get("good_slots") or ()) or ()) or None
    if not slots:
        return block("held")
    if dry:
        return block("holding")
    if not claim_marker(paths, RUN_MARKER_S, "sandbox re-enroll", OWNER_REENROLL, now):
        return block("held")                              # another owner took the marker since the check: launch nothing
    res = ops.launch(slots[0], slots[1])
    st["tries"].append(now)
    st["last_try"] = now
    if res == "LAUNCHED":
        st["run"] = {"launched_at": now, "slots": list(slots), "codes": [], "enrolled": False}
        return block("running")
    clear_marker(paths, OWNER_REENROLL)
    st["last_fail"] = now
    return block("cooldown")


def _active_run(paths, obs, act, state, st, run, ls, cur, ops, now, dry, block):
    expired = now - run.get("launched_at", now) > RUN_MAX_S
    if not dry and not expired:
        claim_marker(paths, RUN_MARKER_S, "sandbox re-enroll", OWNER_REENROLL, now)   # renew; a foreign hold is left alone
    rl = parse_reenroll_log(_tail(paths.setup_log, 65536))
    links = list(rl["links"])
    ev = parse_enroll(obs["enroll"], now, run.get("launched_at"))
    if ev and ev[0] not in [c for c, _ in links]:
        links.append(ev)
    for code, url in links:
        if code not in run["codes"]:
            run["codes"].append(code)
        run["code"], run["link"] = code, url          # the newest link wins
    if rl["enrolled"] and not run["enrolled"]:
        run["enrolled"] = True
        run["enrolled_at"] = now
    if run["enrolled"] and ls["healthy"]:
        same = not cur or tuple(cur) == tuple(run["slots"])
        state["last_fix"] = {"what": "re-enroll", "outcome": "ok" if same else "ok-slots-differ", "at": _stamp(now)}
        if cur and sum(cur) > 0:
            st["good_slots"] = list(cur)
        for k in ("run", "bad_since", "last_fail", "nosession"):
            st.pop(k, None)
        if not dry:
            clear_marker(paths, OWNER_REENROLL)
        return block("idle")
    running = ops.setup_running()
    if running and expired:                          # setup has been alive past the cap: stuck, stop renewing the marker
        st["last_fail"] = now
        st["stuck"] = now
        st.pop("run")
        if not dry:
            clear_marker(paths, OWNER_REENROLL)
        act["reenroll_stuck"] = STUCK_MSG
        return block("held")
    if running:
        if run.get("link") and not run["enrolled"]:
            return block("approval", code=run["code"], link=run["link"])
        return block("enrolled" if run["enrolled"] else "running")
    # the setup process is gone
    if not run["enrolled"]:
        st["last_fail"] = now
        st.pop("run")
        st.pop("bad_since", None)
        if not dry:
            clear_marker(paths, OWNER_REENROLL)
        return block("cooldown")
    if now - run.get("enrolled_at", now) > ENROLLED_WAIT_S:
        st["nosession"] = now
        st.pop("run")
        st.pop("bad_since", None)
        if not dry:
            clear_marker(paths, OWNER_REENROLL)
        return block("idle")
    return block("enrolled")


# ---------------------------------------------------------------- state and the step
def _state_path(here):
    return Path(here).parent / STATE_NAME


def _save(paths, state):
    p = paths.state
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(state, indent=1, sort_keys=True))
    os.replace(tmp, p)


def step(home, here, snap, now=None, dry=False, ops=None, agent=None, alive=pid_alive, plist=P.SANDBOX_PLIST):
    """The `sandbox_watch` block for the status post. Off (the default): returns {"enabled": False, ...} and does nothing at all,
    not even a file read. `dry` (bloom-now --print): detects and reports, writes nothing and runs nothing."""
    now = time.time() if now is None else now
    off = {"enabled": False, "alerts": [], "reenroll": {"state": "off", "tries_24h": 0}}
    if not enabled(here):
        return off
    paths = Paths(home, agent, plist)
    paths.state = _state_path(here)
    if not paths.installed():
        return {"enabled": True, "alerts": [], "reenroll": {"state": "idle", "tries_24h": 0}}
    state = _load(paths.state, {}) or {}
    state = state if isinstance(state, dict) else {}
    if "salt" not in state:
        state["salt"] = secrets.token_hex(16)
    ops = ops or RealOps(paths)
    obs = observe(paths, now, alive)
    track_versions(obs, state, now)
    act = evaluate(obs, state, now)
    claimed = not claim_allows(paths)             # another healer holds the claim (or it is unreadable): detect and report only
    detect = dry or claimed
    _tier3(paths, obs, act, state, ops, now, detect, claimed)
    re_block = _reenroll(paths, obs, act, state, ops, now, detect, claimed)
    if state.get("reenroll", {}).get("nosession"):
        act["reenroll_nosession"] = "The Mac enrolled again but no session came up after %d min" % (ENROLLED_WAIT_S // 60)
    alerts, held = [], []
    for c in sorted(act):
        if suppression(c, obs, state, now, paths):
            held.append(c)                         # still active, only hidden: the server must not call it cleared
            continue
        sev, title = CONDS[c]
        alerts.append({"key": c, "severity": sev, "title": title, "message": act[c]})
    out = {"enabled": True, "alerts": alerts[:MAX_ALERTS], "reenroll": re_block}
    if held:
        out["held"] = held[:MAX_ALERTS]
    if read_marker(paths, now):
        out["maintenance"] = True
    if state.get("last_fix"):
        out["last_fix"] = dict(state["last_fix"])
    if not dry:
        _save(paths, state)
    return out
