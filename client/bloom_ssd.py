"""Internal SSD write counter for the "Now" snapshot (stdlib only, no root, read-only).

Which disk: `diskutil list -plist internal physical` names the Mac's internal physical whole disks (disk0 on a Mac with one
SSD). External drives, disk images and the synthesized APFS volumes are not in that list. `ioreg -r -l -c IOBlockStorageDriver
-k Statistics -a` gives one entry per block-storage driver with its cumulative "Bytes (Write)" and, as a child IOMedia, the
whole disk's "BSD Name". A driver counts when its whole-disk media is one of the internal disks; counters of several internal
disks are added. When no internal disk can be told apart nothing is sent (never a guess that could be an external drive).

The counter only counts since the last boot, so the snapshot carries the boot time (kern.boottime) with it and the ledger
handles the reset. Wear and health come from `smartctl -j -a disk0` (the text form when the JSON does not parse), found
where macmon is: $APP/bin, Homebrew's folders, then PATH. It needs no root. It is skipped quietly when smartctl is absent and
nothing is ever installed. Apple's SSDs make smartctl say "Error Information Log failed"; that is not a health failure and the
exit status is ignored. The drive's capacity (user_capacity.bytes, else nvme_total_capacity) is sent too, so the ledger can scale one Mac's measured wear to another's size. power_on_hours is not read (Apple's value is not real uptime)."""
import ctypes
import json
import os
import plistlib
import re
import shutil
import struct
import subprocess
import time

MAX_COUNTER = 10 ** 18
UNIT_BYTES = 512000
MAX_CAPACITY = 10 ** 15   # 1 PB: anything bigger is not a drive size


def _run(cmd, timeout=10):
    """(returncode, stdout bytes); (1, b"") when the command is missing, fails or times out."""
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return r.returncode, r.stdout
    except (OSError, subprocess.SubprocessError):
        return 1, b""


def _load(raw):
    try:
        return plistlib.loads(raw)
    except Exception:  # noqa: BLE001 - any unreadable plist means "no reading"
        return None


def internal_disks(raw):
    """The BSD names of internal physical whole disks from `diskutil list -plist internal physical` output."""
    d = _load(raw)
    names = d.get("WholeDisks") if isinstance(d, dict) else None
    return [n for n in names if isinstance(n, str) and re.fullmatch(r"disk[0-9]+", n)] if isinstance(names, list) else []


def _whole_disk(node, depth=0):
    """The BSD name of the whole-disk IOMedia under a driver entry (depth-limited), or None."""
    if not isinstance(node, dict) or depth > 4:
        return None
    if node.get("IOObjectClass") == "IOMedia" and node.get("Whole") is True and isinstance(node.get("BSD Name"), str):
        return node["BSD Name"]
    for c in node.get("IORegistryEntryChildren") or []:
        n = _whole_disk(c, depth + 1)
        if n:
            return n
    return None


def write_counter(raw, internal):
    """(total bytes written, number of disks counted) over the drivers whose whole disk is in `internal`, or (None, 0)."""
    entries = _load(raw)
    if not isinstance(entries, list) or not internal:
        return None, 0
    total, n = 0, 0
    for e in entries:
        if not isinstance(e, dict) or _whole_disk(e) not in internal:
            continue
        v = (e.get("Statistics") or {}).get("Bytes (Write)") if isinstance(e.get("Statistics"), dict) else None
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= MAX_COUNTER:
            continue
        total, n = total + v, n + 1
    return (total, n) if n else (None, 0)


SMART_PATHS = ("/opt/homebrew/bin/smartctl", "/usr/local/bin/smartctl")
HEALTH_KEYS = ("percentage_used", "available_spare", "available_spare_threshold", "critical_warning", "media_errors",
               "unsafe_shutdowns", "bytes_written_life", "bytes_read_life", "capacity_bytes")
# power_on_hours is left out on purpose: Apple's value does not match real uptime.
_TEXT = (("percentage_used", r"Percentage Used:\s*([0-9,]+)"), ("available_spare", r"Available Spare:\s*([0-9,]+)"),
         ("available_spare_threshold", r"Available Spare Threshold:\s*([0-9,]+)"),
         ("critical_warning", r"Critical Warning:\s*(?:0x)?([0-9A-Fa-f]+)"),
         ("media_errors", r"Media and Data Integrity Errors:\s*([0-9,]+)"), ("unsafe_shutdowns", r"Unsafe Shutdowns:\s*([0-9,]+)"),
         ("capacity_bytes", r"(?:Total NVM Capacity|Namespace 1 Size/Capacity):\s*([0-9,]+)"),
         ("units_written", r"Data Units Written:\s*([0-9,]+)"), ("units_read", r"Data Units Read:\s*([0-9,]+)"))


def _is_exe(p):
    return os.path.isfile(p) and os.access(p, os.X_OK)


def find_smartctl(app_bin=None, which=shutil.which, exists=_is_exe):
    """smartctl where macmon is looked for: the installer's own bin folder, Homebrew's folders, then PATH. None when absent
    (the reading is then skipped; nothing is ever installed)."""
    for p in ((os.path.join(app_bin, "smartctl"),) if app_bin else ()) + SMART_PATHS:
        if exists(p):
            return p
    return which("smartctl")


def _count(v, hi=MAX_COUNTER):
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= hi else None


def parse_smart_json(raw):
    """The health fields from `smartctl -j -a` output, or None when it is not JSON with an NVMe health log. A non-zero exit
    status (the Apple "Error Information Log failed" message sets one) does not matter: only the health log is read."""
    try:
        d = json.loads(raw)
        log = d["nvme_smart_health_information_log"]
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(log, dict):
        return None
    cw = log.get("critical_warning")
    cap = d.get("user_capacity")
    cap = cap.get("bytes") if isinstance(cap, dict) else None
    if cap is None:
        cap = d.get("nvme_total_capacity")
    return _health({"capacity_bytes": cap, "percentage_used": log.get("percentage_used"), "available_spare": log.get("available_spare"),
                    "available_spare_threshold": log.get("available_spare_threshold"), "critical_warning": cw,
                    "media_errors": log.get("media_errors"), "unsafe_shutdowns": log.get("unsafe_shutdowns"),
                    "units_written": log.get("data_units_written"), "units_read": log.get("data_units_read")})


def parse_smart_text(raw):
    """The same fields from the plain `smartctl -a` text (when the JSON did not parse), or None."""
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw or "")
    got = {}
    for key, rx in _TEXT:
        m = re.search(rx, text)
        if m:
            got[key] = int(m.group(1).replace(",", ""), 16 if key == "critical_warning" else 10)
    return _health(got) if got else None


def _health(g):
    """Validated, byte-converted fields; units become bytes (512000 per unit). None when nothing usable."""
    out = {"percentage_used": _count(g.get("percentage_used"), 255), "available_spare": _count(g.get("available_spare"), 100),
           "available_spare_threshold": _count(g.get("available_spare_threshold"), 100),
           "critical_warning": _count(g.get("critical_warning"), 255), "media_errors": _count(g.get("media_errors")),
           "unsafe_shutdowns": _count(g.get("unsafe_shutdowns"))}
    out["capacity_bytes"] = _count(g.get("capacity_bytes"), MAX_CAPACITY)
    for k, src in (("bytes_written_life", "units_written"), ("bytes_read_life", "units_read")):
        u = _count(g.get(src), MAX_COUNTER // UNIT_BYTES)
        out[k] = None if u is None else u * UNIT_BYTES
    return out if any(v is not None for v in out.values()) else None


def smart_health(run=_run, which=shutil.which, disk="disk0", app_bin=None, exists=_is_exe):
    """Health fields from smartctl (JSON first, then the text), or None when it is not installed or gives nothing."""
    exe = find_smartctl(app_bin, which, exists)
    if not exe:
        return None
    rc, out = run([exe, "-j", "-a", disk], 20)
    got = parse_smart_json(out)
    if got is None:
        rc, out = run([exe, "-a", disk], 20)
        got = parse_smart_text(out)
    return got


def boot_epoch(raw):
    """Seconds since the epoch of the last boot from `sysctl -n kern.boottime` output ("{ sec = 1700000000, usec = 5 } ...")."""
    m = re.search(rb"sec\s*=\s*(\d+)", raw or b"")
    return int(m.group(1)) if m else None


# ---- who wrote it: per-process disk writes from libproc, and swap-outs from vm_stat ----
# struct rusage_info_v2 (RUSAGE_INFO_V2 = 2): ri_uuid[16], then uint64 fields in this order: user_time, system_time,
# pkg_idle_wkups, interrupt_wkups, pageins, wired_size, resident_size, phys_footprint, proc_start_abstime (9th),
# proc_exit_abstime, child_user_time, child_system_time, child_pkg_idle_wkups, child_interrupt_wkups, child_pageins,
# child_elapsed_abstime, diskio_bytesread (17th), diskio_byteswritten (18th). 16 + 18 * 8 = 160 bytes; the buffer is bigger.
RUSAGE_INFO_V2 = 2
RU_BUF = 512
RU_START_OFF = 16 + 8 * 8
RU_WRITTEN_OFF = 16 + 17 * 8
PATH_BUF = 4096
APPS = ("/Darkbloom.app/", "/DarkbloomSandbox.app/")
TOP_N = 3
MAX_PROCS = 20000
STATE_FILE = "ssd-attrib.json"
ATTR_KEYS = ("dbk_written", "user_written", "swapout_bytes", "top_writers")
_STATE = {}   # the previous sample of this process: procs {(pid, start): bytes} and swap (a count or None)


class Libproc:
    """libproc through ctypes. `lib` can be a fake with the same three functions."""

    def __init__(self, lib=None):
        self.lib = lib if lib is not None else ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)

    def pids(self):
        n = self.lib.proc_listallpids(None, 0)
        cap = max(int(n), 0) + 64
        buf = (ctypes.c_int * cap)()
        got = self.lib.proc_listallpids(buf, ctypes.sizeof(buf))
        return [buf[i] for i in range(min(max(int(got), 0), cap)) if buf[i] > 0][:MAX_PROCS]

    def rusage(self, pid):
        """(start_abstime, bytes written) or None when the process cannot be read (another user's, or gone)."""
        buf = ctypes.create_string_buffer(RU_BUF)
        if self.lib.proc_pid_rusage(pid, RUSAGE_INFO_V2, buf) != 0:
            return None
        return (struct.unpack_from("<Q", buf, RU_START_OFF)[0], struct.unpack_from("<Q", buf, RU_WRITTEN_OFF)[0])

    def path(self, pid):
        buf = ctypes.create_string_buffer(PATH_BUF)
        n = self.lib.proc_pidpath(pid, buf, PATH_BUF)
        return buf.value.decode("utf-8", "replace") if n > 0 else None


def read_procs(libproc):
    """{(pid, start_abstime): (bytes written, executable path or "")} for every process that can be read."""
    out = {}
    for pid in libproc.pids():
        try:
            ru = libproc.rusage(pid)
            if ru is None:
                continue
            out[(pid, ru[0])] = (ru[1], libproc.path(pid) or "")
        except Exception:  # noqa: BLE001 - one unreadable process never matters
            continue
    return out


def _is_dbk(path):
    return any(a in path for a in APPS)


def _base(path):
    """The executable's basename only, made safe for "name=bytes" (never a directory)."""
    name = path.rsplit("/", 1)[-1] if path else ""
    name = "".join(c if c.isalnum() or c in "._- " else "_" for c in name).strip()[:40]
    return name or "unknown"


def proc_deltas(prev, cur):
    """{key: delta} per process: one seen before counts its growth (never below 0); a (pid, start) not in `prev` counts its
    whole counter. Keying by start time makes a reused pid a new process."""
    return {k: (max(0, v[0] - prev[k]) if k in prev else v[0]) for k, v in cur.items()}


def attribution(prev, cur):
    """{"dbk_written", "user_written", "top_writers"} between a previous {key: bytes} and a read_procs snapshot."""
    d = proc_deltas(prev, cur)
    dbk = sum(v for k, v in d.items() if _is_dbk(cur[k][1]))
    top = sorted(((v, _base(cur[k][1])) for k, v in d.items() if v > 0), key=lambda x: (-x[0], x[1]))[:TOP_N]
    return {"dbk_written": dbk, "user_written": sum(d.values()), "top_writers": ",".join("%s=%d" % (n, v) for v, n in top)}


def parse_swapouts(text):
    """(swapouts counter, page size) from vm_stat output; either is None when not found."""
    text = text.decode("utf-8", "replace") if isinstance(text, bytes) else str(text or "")
    swaps = page = None
    m = re.search(r"page size of ([0-9]+) bytes", text)
    if m:
        page = int(m.group(1))
    for ln in text.splitlines():
        if ln.startswith("Swapouts:"):
            digits = "".join(c for c in ln.split(":", 1)[1] if c.isdigit())
            swaps = int(digits) if digits else None
    return swaps, page


def _load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        procs = {tuple(int(x) for x in k.split(":")): int(v) for k, v in d["procs"].items()}
        return {"procs": procs, "swap": d.get("swap"), "at": float(d["at"])}
    except Exception:  # noqa: BLE001 - no usable file means a new baseline
        return None


def _save_state(path, st):
    try:
        tmp = path + ".tmp"
        body = json.dumps({"at": st["at"], "swap": st["swap"], "procs": {"%d:%d" % k: v for k, v in st["procs"].items()}})
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(body)
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 - losing the baseline only costs one sample
        pass


def attribute(run=_run, libproc=None, state_file=None, min_gap=0, now=None):
    """The four attribution fields since the previous sample (this process's, or the state file's when one is given); every
    field None on the baseline sample and on any failure. With a state file the baseline moves on only when it is at least
    `min_gap` seconds old (the ledger keeps one sample per few minutes; the figures since the baseline ride on every post)."""
    none = {k: None for k in ATTR_KEYS}
    try:
        now = time.time() if now is None else now
        cur = read_procs(libproc if libproc is not None else Libproc())
        rc, vm = run(["/usr/bin/vm_stat"])
        swaps, page = parse_swapouts(vm) if rc == 0 else (None, None)
        if page is None:
            rc, ps = run(["/usr/sbin/sysctl", "-n", "hw.pagesize"])
            ps = ps.strip() if rc == 0 else b""
            page = int(ps) if ps.isdigit() else None
        prev = _load_state(state_file) if state_file else (dict(_STATE) if _STATE else None)
        out = dict(none)
        if prev is not None:
            out.update(attribution(prev["procs"], {k: v for k, v in cur.items()}))
            if swaps is not None and prev.get("swap") is not None and page:
                out["swapout_bytes"] = max(0, swaps - prev["swap"]) * page
        snap = {"at": now, "swap": swaps, "procs": {k: v[0] for k, v in cur.items()}}
        if state_file:
            if prev is None or now - prev["at"] >= min_gap or now < prev["at"]:
                _save_state(state_file, snap)
        else:
            _STATE.clear()
            _STATE.update(snap)
        return out
    except Exception:  # noqa: BLE001 - attribution must never break the sample
        return none


def sample(run=_run, which=shutil.which, app_bin=None, exists=_is_exe, libproc=None, state_file=None, min_gap=0, now=None):
    """{"bytes_written", "boot", "disks"} plus the smartctl health fields (when available) and the attribution fields
    (ATTR_KEYS; None when unknown) for the internal SSD, or None."""
    rc, dl = run(["/usr/sbin/diskutil", "list", "-plist", "internal", "physical"])
    internal = internal_disks(dl) if rc == 0 else []
    if not internal:
        return None
    rc, io = run(["/usr/sbin/ioreg", "-r", "-l", "-c", "IOBlockStorageDriver", "-k", "Statistics", "-a"])
    total, n = write_counter(io, internal) if rc == 0 else (None, 0)
    if total is None:
        return None
    rc, bt = run(["/usr/sbin/sysctl", "-n", "kern.boottime"])
    boot = boot_epoch(bt) if rc == 0 else None
    if boot is None:
        return None
    out = {"bytes_written": total, "boot": boot, "disks": n}
    health = smart_health(run, which, internal[0], app_bin, exists) if len(internal) == 1 else None
    out.update(health or {k: None for k in HEALTH_KEYS})
    out.update(attribute(run, libproc, state_file, min_gap, now))
    return out
