"""Sandbox job folder on a RAM disk, Mac side (stdlib only). Off unless control.json says {"sandbox_ramdisk": true} (the installer
writes it with --sandbox-ramdisk); the size is "sandbox_ramdisk_gib" (default 32). Called once per bloom-now run (every 60 s) as
step(home, here, snap, now); no job and no process of its own. It reuses bloom_sandbox_watch's paths, marker and file helpers.

Why: the Sandbox writes every job into <sandbox>/agent/runs/<uuid>/ and deletes it when the job ends, which wears the internal SSD.
The Sandbox refuses a symlinked runs folder and network volumes, but a RAM disk mounted directly on runs/ works. A RAM disk gives
memory back only when it is detached, so after jobs it is recreated and holds nothing between runs.

Actions (only with sandbox_ramdisk on, each limited to what is named here):
  swap in  runs/ is not a mount and the Sandbox is idle: `darkbloom sandbox pause`, wait for 0 running, `hdiutil attach -nomount
           ram://N`, `diskutil erasevolume APFS`, remount it on runs/, chmod 700 runs and agent-sessions, `darkbloom sandbox resume`.
           Not when `memory_pressure -Q` says under 25 % free (the reason is logged).
  reset    runs/ is the RAM disk, idle, and an allocation_released line is in agent.log since the last reset (agent.log inode and
           offset are kept in the state): pause, check idle again, unmount runs/, `hdiutil detach` the RAM disk (only a device
           `hdiutil info` lists as a ram:// image), swap in again, resume.
  A job running after the pause: resume and try again next tick. resume always runs, in a finally. Any failure: runs/ is made a
  plain folder again (unmount, detach, agent-sessions recreated), the Sandbox is resumed and an alert is raised (one try per 15 min).
Skipped while the maintenance marker is live (it covers slot recovery, re-enroll and restarts), or while status.json is older than
2 min or shows a running job.
The block for the status post carries only: mounted, size, resets in 24 h, peak used, and alerts {"key", "severity", "title",
"message"}; no paths, host ids, usernames or tokens.
Never: sudo, --force, uninstall, setup, re-enroll, anything for io.darkbloom.provider, deleting anything under runs/ (it only
unmounts and detaches the RAM disk). Argv lists, no shell.
State lives in the client's app-support folder (the parent of the client folder), file sandbox-ram.json (0600), log sandbox-ram.log."""
import json
import os
import plistlib
import re
import subprocess
import time
from pathlib import Path

import bloom_power_lib as P
import bloom_sandbox_watch as W

CONFIG_NAME = "control.json"
STATE_NAME = "sandbox-ram.json"
LOG_NAME = "sandbox-ram.log"
VOLUME = "DBRuns"
DEFAULT_GIB = 32
MAX_GIB = 512
SECTORS_PER_GIB = 2097152
MIN_FREE_PCT = 25
STATUS_MAX_AGE_S = W.FIX_STATUS_MAX_AGE_S
DRAIN_WAIT_S = 60
DRAIN_STEP_S = 2
RETRY_S = 15 * 60
WINDOW_S = 24 * 3600
CLI_TIMEOUT_S = 60
KEY = "ramdisk_failed"
SEVERITY, TITLE = "warning", "Sandbox RAM disk failed"
MESSAGE = "The Sandbox job folder could not be moved to or reset on the RAM disk; it is a plain folder again and the Sandbox is running"
RELEASED = b"allocation_released"
RUNNING_RE = re.compile(r"\brunning\b", re.I)
FREE_RE = re.compile(r"free percentage:\s*(\d+)", re.I)


def _cfg(client_dir):
    cfg = W._load(Path(client_dir) / CONFIG_NAME)
    return cfg if isinstance(cfg, dict) else {}


def enabled(client_dir):
    """True only when control.json next to the client says {"sandbox_ramdisk": true}."""
    return _cfg(client_dir).get("sandbox_ramdisk") is True


def size_gib(client_dir):
    v = W._num(_cfg(client_dir).get("sandbox_ramdisk_gib"))
    return v if v and 1 <= v <= MAX_GIB else DEFAULT_GIB


class RealOps:
    """Every process this module starts. Tests replace it with a fake. A command that fails raises RuntimeError."""
    def __init__(self, paths, run=subprocess.run, sleep=time.sleep):
        self.paths, self._run, self._sleep = paths, run, sleep

    def _out(self, argv, check=True):
        r = self._run(argv, capture_output=True, text=True, timeout=CLI_TIMEOUT_S)
        if check and r.returncode != 0:
            raise RuntimeError("%s failed" % argv[0])
        return r.stdout or ""

    def _cli(self, *args):
        return self._out([str(self.paths.setup_bin), "sandbox", *args])

    def pause(self):
        self._cli("pause")

    def resume(self):
        self._cli("resume")

    def still_running(self):
        return bool(RUNNING_RE.search(self._cli("status")))

    def sleep(self, s):
        self._sleep(s)

    def free_pct(self):
        m = FREE_RE.search(self._out(["memory_pressure", "-Q"], check=False))
        return int(m.group(1)) if m else None

    def mounted(self, path):
        return os.path.ismount(path)

    def used_bytes(self, path):
        parts = self._out(["df", "-k", str(path)]).splitlines()[-1].split()
        return int(parts[2]) * 1024

    def ram_devices(self):
        info = plistlib.loads(self._out(["hdiutil", "info", "-plist"]).encode())
        return {e.get("dev-entry") for i in info.get("images", []) if str(i.get("image-path", "")).startswith("ram://")
                for e in i.get("system-entities", [])}

    def _info(self, target):
        return plistlib.loads(self._out(["diskutil", "info", "-plist", str(target)]).encode())

    def store_device(self, path):
        """The whole-disk device under the APFS container mounted on `path` (e.g. /dev/disk5), or None."""
        stores = self._info(path).get("APFSPhysicalStores") or []
        m = re.match(r"(disk\d+)", str((stores[0] if stores else {}).get("APFSPhysicalStore", "")))
        return "/dev/" + m.group(1) if m else None

    def attach(self, gib):
        return self._out(["hdiutil", "attach", "-nomount", "ram://%d" % (gib * SECTORS_PER_GIB)]).strip()

    def format(self, dev):
        self._out(["diskutil", "erasevolume", "APFS", VOLUME, dev])
        return str(self._info("/Volumes/" + VOLUME)["DeviceIdentifier"])

    def unmount(self, target):
        self._out(["diskutil", "unmount", str(target)])

    def mount(self, vol, mountpoint):
        self._out(["diskutil", "mount", "-mountPoint", str(mountpoint), vol])

    def detach(self, dev):
        self._out(["hdiutil", "detach", dev])


def _plain(runs):
    """runs/ and its agent-sessions/ exist with mode 700 (the Sandbox wants both)."""
    runs.mkdir(parents=True, exist_ok=True)
    os.chmod(runs, 0o700)
    (runs / "agent-sessions").mkdir(mode=0o700, exist_ok=True)


def _idle(paths, now, max_age=STATUS_MAX_AGE_S):
    st = W._load(paths.status)
    mt = W._mtime(paths.status)
    if not isinstance(st, dict) or W._num(st.get("jobs_running")) != 0:
        return False
    return max_age is None or (mt is not None and now - mt <= max_age)


def _released_since(path, pos):
    """(new allocation_released count, new position {"inode", "offset"}): a new inode or a shorter file starts over from 0; only
    whole lines are counted, so a half-written line is read next time."""
    try:
        st = os.stat(path)
        same = isinstance(pos, dict) and pos.get("inode") == st.st_ino and W._num(pos.get("offset")) is not None and pos["offset"] <= st.st_size
        off = pos["offset"] if same else 0
        with open(path, "rb") as f:
            f.seek(off)
            data = f.read(W.LOG_JOBS_BYTES)
    except OSError:
        return 0, pos if isinstance(pos, dict) else {}
    data = data[:data.rfind(b"\n") + 1]
    return data.count(RELEASED), {"inode": st.st_ino, "offset": off + len(data)}


def _log_pos(path):
    try:
        st = os.stat(path)
        return {"inode": st.st_ino, "offset": st.st_size}
    except OSError:
        return {}


def _note(paths, now, reason):
    """One line per change of reason (fixed words, nothing else) in sandbox-ram.log, 0600."""
    p = paths.state.with_name(LOG_NAME)
    try:
        if p.exists() and p.read_text().splitlines()[-1].split(" ", 1)[1] == reason:
            return
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write("%s %s\n" % (W._stamp(now), reason))
    except (OSError, IndexError):
        pass


def _swap_in(paths, ops, gib):
    runs = paths.agent / "runs"
    dev = ops.attach(gib)
    try:
        vol = ops.format(dev)
        ops.unmount("/Volumes/" + VOLUME)
        ops.mount(vol, runs)
    except Exception:
        _rollback(paths, ops, dev)
        raise
    _plain(runs)


def _ram_device(paths, ops):
    """The RAM disk under runs/; refuses a device `hdiutil info` does not list as a ram:// image."""
    dev = ops.store_device(paths.agent / "runs")
    if dev is None or dev not in ops.ram_devices():
        raise RuntimeError("runs is not on a RAM disk")
    return dev


def _rollback(paths, ops, dev=None):
    """Best effort: runs/ ends up a plain folder, the RAM disk is gone. Never raises."""
    runs = paths.agent / "runs"
    for fn in (lambda: ops.unmount("/Volumes/" + VOLUME), lambda: ops.unmount(runs) if ops.mounted(runs) else None,
               lambda: ops.detach(dev) if dev else None):
        try:
            fn()
        except Exception:  # noqa: BLE001
            pass
    try:
        _plain(runs)
    except OSError:
        pass


def _guarded(paths, ops, now, gib, reset):
    """pause, idle check, (reset), swap in, resume. Returns "ok" or "busy" (a job is running: nothing changed). Raises on a failure
    after making runs/ a plain folder again; resume runs in the finally either way."""
    ops.pause()
    err, dev = None, None
    try:
        waited = 0
        while ops.still_running() and waited < DRAIN_WAIT_S:
            ops.sleep(DRAIN_STEP_S)
            waited += DRAIN_STEP_S
        if ops.still_running() or not _idle(paths, now, None):
            return "busy"
        if reset:
            dev = _ram_device(paths, ops)
            ops.unmount(paths.agent / "runs")
            ops.detach(dev)
        free = ops.free_pct()
        if free is None or free < MIN_FREE_PCT:
            return "memory"
        _swap_in(paths, ops, gib)
        return "ok"
    except Exception as e:  # noqa: BLE001
        err = e
        _rollback(paths, ops, dev)
        raise
    finally:
        try:
            ops.resume()
        except Exception as e:  # noqa: BLE001
            if err is None:
                raise RuntimeError("resume failed") from e


def _save(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(state, indent=1, sort_keys=True))
    os.replace(tmp, path)


def step(home, here, snap, now=None, dry=False, ops=None, agent=None, plist=P.SANDBOX_PLIST):
    """The `sandbox_ram` block for the status post. Off (the default): {"enabled": False} and nothing else, not even a file read.
    `dry` (bloom-now --print): reports and changes nothing."""
    now = time.time() if now is None else now
    if not enabled(here):
        return {"enabled": False}
    paths = W.Paths(home, agent, plist)
    paths.state = Path(here).parent / STATE_NAME
    gib = size_gib(here)
    runs = paths.agent / "runs"
    ops = ops or RealOps(paths)
    state = W._load(paths.state, {}) or {}
    state = state if isinstance(state, dict) else {}
    out = {"enabled": True, "size_gib": gib, "mounted": False, "resets_24h": 0, "alerts": []}
    if not paths.installed():
        return out
    reason = None
    try:
        out["mounted"] = mounted = bool(ops.mounted(runs))
        if not dry and mounted:
            used = ops.used_bytes(runs)
            if now - state.get("peak_at", 0) > WINDOW_S or used > state.get("peak", 0):
                state["peak"], state["peak_at"] = used, now
        n, pos = _released_since(paths.log, state.get("log"))
        if not dry:
            state["pending"] = (W._num(state.get("pending")) or 0) + n if mounted else 0
            state["log"] = pos
        if W.read_marker(paths, now):
            reason = "maintenance"
        elif not _idle(paths, now):
            reason = "not_idle"
        elif now < state.get("retry_at", 0):
            reason = "retry_wait"
        elif mounted and not state.get("pending"):
            reason = None
        elif not mounted and ((f := ops.free_pct()) is None or f < MIN_FREE_PCT):
            reason = "memory_low"
        elif not dry:
            res = _guarded(paths, ops, now, gib, mounted)
            if res == "ok":
                state.pop("failed", None)
                state["pending"], state["log"] = 0, _log_pos(paths.log)
                if mounted:
                    state["resets"] = (state.get("resets") or []) + [now]
                out["mounted"] = True
            else:
                reason = "job_running" if res == "busy" else "memory_low"
    except Exception:  # noqa: BLE001 - a failure is an alert, never a stop of the status post
        reason = "failed"
        if not dry:
            state["failed"], state["retry_at"] = True, now + RETRY_S
            out["mounted"] = bool(_safe(ops.mounted, runs))
    state["resets"] = [t for t in state.get("resets") or [] if now - t < WINDOW_S]
    out["resets_24h"] = len(state["resets"])
    if state.get("peak"):
        out["peak_used_gib"] = round(state["peak"] / (1 << 30), 2)
    if reason:
        out["skip"] = reason
        if not dry:
            _note(paths, now, reason)
    if state.get("failed"):
        out["alerts"].append({"key": KEY, "severity": SEVERITY, "title": TITLE, "message": MESSAGE})
    if not dry:
        _save(paths.state, state)
    return out


def _safe(fn, *a):
    try:
        return fn(*a)
    except Exception:  # noqa: BLE001
        return False
