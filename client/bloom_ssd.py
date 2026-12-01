"""Internal SSD write counter for the "Now" snapshot (stdlib only, no root, read-only).

Which disk: `diskutil list -plist internal physical` names the Mac's internal physical whole disks (disk0 on a Mac with one
SSD). External drives, disk images and the synthesized APFS volumes are not in that list. `ioreg -r -l -c IOBlockStorageDriver
-k Statistics -a` gives one entry per block-storage driver with its cumulative "Bytes (Write)" and, as a child IOMedia, the
whole disk's "BSD Name". A driver counts when its whole-disk media is one of the internal disks; counters of several internal
disks are added. When no internal disk can be told apart nothing is sent (never a guess that could be an external drive).

The counter only counts since the last boot, so the snapshot carries the boot time (kern.boottime) with it and the ledger
handles the reset. Optional lifetime "Data Units Written" (units of 512000 bytes) comes from `smartctl` only when it is
already on PATH; it is skipped quietly otherwise and nothing is ever installed."""
import json
import plistlib
import re
import shutil
import subprocess

MAX_COUNTER = 10 ** 18
UNIT_BYTES = 512000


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


def lifetime_units(run=_run, which=shutil.which, disk="disk0"):
    """Lifetime "Data Units Written" from smartctl when it is already installed and works without root, else None."""
    exe = which("smartctl")
    if not exe:
        return None
    rc, out = run([exe, "-j", "-a", "/dev/" + disk], 15)
    try:
        v = json.loads(out)["nvme_smart_health_information_log"]["data_units_written"]
    except (ValueError, KeyError, TypeError):
        return None
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= MAX_COUNTER else None


def boot_epoch(raw):
    """Seconds since the epoch of the last boot from `sysctl -n kern.boottime` output ("{ sec = 1700000000, usec = 5 } ...")."""
    m = re.search(rb"sec\s*=\s*(\d+)", raw or b"")
    return int(m.group(1)) if m else None


def sample(run=_run, which=shutil.which):
    """{"bytes_written", "boot", "disks", "lifetime_units"} for the internal SSD, or None when it cannot be read."""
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
    units = lifetime_units(run, which, internal[0]) if len(internal) == 1 else None
    return {"bytes_written": total, "boot": boot, "disks": n, "lifetime_units": units}
