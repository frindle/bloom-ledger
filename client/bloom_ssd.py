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
import json
import os
import plistlib
import re
import shutil
import subprocess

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


def sample(run=_run, which=shutil.which, app_bin=None, exists=_is_exe):
    """{"bytes_written", "boot", "disks"} plus the smartctl health fields (when available) for the internal SSD, or None."""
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
    return out
