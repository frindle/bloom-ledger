#!/usr/bin/env python3
"""bloom-doctor: check this Mac's bloom-ledger client end to end and say how to fix anything wrong.
Read-only: it never writes to Darkbloom's folder, never prints the token. Exit 1 on any FAIL.
  python3 bloom-doctor.py [--home ~/.darkbloom]"""
import json
import os
import shlex
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bloom_ship as S  # noqa: E402

JOBS = ("power", "archive", "ship", "manifest", "find", "now")


def get(url, token=None, timeout=6):
    req = urllib.request.Request(url)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with S.open_no_redirect(req, timeout=timeout) as r:  # never follow a redirect with the token attached
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""
    except (urllib.error.URLError, OSError, ValueError):
        return None, b""


def checks(home, env=None, fetch=get, keychain=S.keychain_token, loaded=None, which=shutil.which):
    """[(status, name, detail, fix)]; status PASS, WARN, FAIL or INFO. Never raises."""
    home = Path(home)
    out = []

    def add(s, n, d="", f=""):
        out.append((s, n, d, f))

    try:
        cfg = json.loads((home / "ledger.json").read_text())
        cfg = cfg if isinstance(cfg, dict) else {}
    except (OSError, ValueError):
        cfg = {}
    mid, url = cfg.get("machine_id"), S.ingest_url(home, env)
    if not mid or not url:
        add("FAIL", "This Mac is paired", "no %s" % (home / "ledger.json"),
            "Run the install command from the ledger's Setup page (curl ... | sh -s -- --pair CODE).")
        return out
    add("PASS", "This Mac is paired", "machine %s" % mid)
    add("PASS" if S.is_lan_url(url) else "FAIL", "Ledger address looks right", url,
        "Use your server's local address or name, e.g. http://192.168.1.20:8787. Rerun the installer with --server.")
    st, _ = fetch(url.rstrip("/") + "/v1/hello")
    if st == 200:
        add("PASS", "Ledger is reachable", url)
    else:
        add("FAIL", "Ledger is reachable", "no answer from %s" % url,
            "Check the server is running, this Mac is on the same network or VPN, and the address is right.")
    token = keychain(mid)
    if token:
        add("PASS", "Token is in the Keychain")
        st, _ = fetch(url.rstrip("/") + "/v1/whoami", token)
        if st == 200:
            add("PASS", "Ledger accepts this Mac's token")
        elif st in (401, 403):
            add("FAIL", "Ledger accepts this Mac's token", "refused",
                "The token was revoked or the server was reset. Make a new pairing code on the Setup page and rerun the installer.")
        else:
            add("WARN", "Ledger accepts this Mac's token", "could not check", "Fix the connection first.")
    else:
        add("FAIL", "Token is in the Keychain", "missing",
            "Make a new pairing code on the Setup page and rerun the installer. Allow Keychain access if macOS asks.")
    dark = [p for p in home.glob("*") if p.name not in ("ledger.json",)] if home.is_dir() else []
    add("PASS" if dark else "WARN", "Darkbloom data present (read only)", "%d items in %s" % (len(dark), home) if dark else "none yet",
        "Run Darkbloom on this Mac for a while. The ledger only reads what Darkbloom writes and never changes it.")
    macmon_paths = ("/opt/homebrew/bin/macmon", "/usr/local/bin/macmon", str(Path(__file__).resolve().parent.parent / "bin" / "macmon"))
    add("PASS" if which("macmon") or any(Path(p).exists() for p in macmon_paths) else "WARN",
        "macmon (power sensor)", "", "Rerun the installer; it downloads macmon. Without it earnings still work but power shows as unavailable.")
    smart_paths = ("/opt/homebrew/bin/smartctl", "/usr/local/bin/smartctl", str(Path(__file__).resolve().parent.parent / "bin" / "smartctl"))
    add("PASS" if which("smartctl") or any(Path(p).exists() for p in smart_paths) else "WARN",
        "smartctl (SSD health)", "", "Optional: put smartctl in the bloom-ledger bin folder or Homebrew (smartmontools). Without it SSD wear is not tracked.")
    if loaded is None:
        loaded = lambda label: subprocess.run(["launchctl", "print", "gui/%d/%s" % (os.getuid(), label)], capture_output=True).returncode == 0
    missing = [j for j in JOBS if not loaded("dev.bloom-ledger." + j)]
    add("FAIL" if missing else "PASS", "Background jobs loaded", ("not loaded: " + ", ".join(missing)) if missing else "%d of %d" % (len(JOBS), len(JOBS)),
        "Rerun the installer; it is safe to run again.")
    try:   # counts only, never values
        import bloom_now as N
        st = N.settings_part(env)
        add("INFO", "Settings reported to the ledger", "%d provider, %d sandbox" % (len(st["provider"]), len(st["sandbox"])),
            "Nothing to do. Pin the ones you want kept on the ledger's Machines page.")
    except Exception:  # noqa: BLE001 - the doctor never stops on this
        add("INFO", "Settings reported to the ledger", "could not read")
    try:
        import bloom_restore as R
        on = R.enabled(Path(__file__).resolve().parent)
        add("INFO", "Auto-restore of pinned settings", "on" if on else "off",
            "Off unless this Mac was installed with --auto-restore." if not on else
            "Runs only the Darkbloom commands in bloom_restorable.py, and only when the ledger also has it on for this Mac.")
    except Exception:  # noqa: BLE001
        add("INFO", "Auto-restore of pinned settings", "could not read")
    try:
        import bloom_act as A
        on = A.enabled(Path(__file__).resolve().parent)
        add("INFO", "Remote actions (control panel)", "on" if on else "off",
            "Off unless this Mac was installed with --remote-actions." if not on else
            "Runs only the commands in bloom_actions.py, and only when the ledger also has it on for this Mac.")
    except Exception:  # noqa: BLE001
        add("INFO", "Remote actions (control panel)", "could not read")
    try:   # the models share (state file only; the one command run is the read-only `darkbloom models location`)
        import bloom_models_share as MS
        import bloom_control as C
        here = Path(__file__).resolve().parent
        if not MS.enabled(here):
            add("INFO", "Models share", "off", "Off unless this Mac was installed with --models-share (see the README, Models share).")
        else:
            blk = MS.status_block(home, here)
            state, age = blk.get("state"), blk.get("age_s")
            if not loaded("dev.bloom-ledger.share"):
                add("FAIL", "Models share job loaded", "not loaded", "Rerun the installer with the same --models-share options; it is safe to run again.")
            elif age is None or age > MS.STALE_S:
                add("WARN", "Models share", "no recent run", "Wait a minute and run this again; if it stays, look at logs/share.log next to the client.")
            elif state == "up":
                add("PASS", "Models share", "mounted, path %s, %d mounts in 24 h" % (blk.get("path") or "unknown", blk.get("mounts_24h", 0)))
            else:
                fixes = {"needs_password": "Save the share password once for each address the share is reached at, as a Keychain item the login can read: see the README, Models share, Keychain item.",
                         "keychain_denied": "The saved password could not be read. The Keychain item's access list must allow /usr/bin/security (setup command: README, Models share, Keychain item), and the login Keychain must be unlocked.",
                         "denied": "The library Mac refused the saved account or password. Re-save the password (README, Models share, Keychain item) and check the account can use the share.",
                         "wrong_marker": "The mounted share is not the library volume. Check --share-server, --share-name and --share-marker, and that the library Mac shares the right volume.",
                         "down": "The library Mac is not answering. It is remounted on its own when it is back (File Sharing on, same network or Thunderbolt link).",
                         "remounting": "The library Mac answers but the mount has not worked yet; it is tried again every 30 s."}
                fix = fixes.get(state, "")
                if state == "keychain_denied" and blk.get("why") == "timeout":
                    fix = ("The Keychain read hung, so no further read is tried. Fix the item's access list (setup command: README, Models share, "
                           "Keychain item), then run: %s %s --reset-keychain-hold" % (shlex.quote(MS.client_python()), shlex.quote(str(here / "bloom_models_share.py"))))
                add("WARN", "Models share", state, fix)
            if blk.get("downloads") == "unknown":
                add("WARN", "Models share downloads", "unknown", "`darkbloom autopilot status --json` was not in the expected shape or kept failing, so Autopilot downloads were not turned off while the share is down.")
            if blk.get("privacy_prompt"):
                add("WARN", "Darkbloom privacy prompt", "waiting", MS.PROMPT_TEXT + ". Nothing here answers it.")
            try:   # Darkbloom's effective weights location, read-only (`darkbloom models location` with no argument only prints status)
                mcfg = MS.config(here)
                kind, eff = MS.location_status(mcfg, MS._run, C.darkbloom_bin())
                want = MS.weights_path(mcfg)
                if kind == "ok":
                    add("PASS", "Darkbloom models location", "points at the share")
                elif kind == "different":
                    add("WARN", "Darkbloom models location", "not the share", MS.LOCATION_HINT % want)
                else:
                    add("INFO", "Darkbloom models location", "could not read", "Check by hand with `darkbloom models location`; it should show " + want + ".")
            except Exception:  # noqa: BLE001
                add("INFO", "Darkbloom models location", "could not read")
    except Exception:  # noqa: BLE001
        add("INFO", "Models share", "could not read")
    try:
        import bloom_recover as RC
        on = RC.enabled(Path(__file__).resolve().parent)
        add("INFO", "Auto-recover of a stalled or stopped provider", "on" if on else "off",
            "Off unless this Mac was installed with --auto-recover." if not on else
            "Runs only a plain `darkbloom restart`, only on a Mac enrolled in Darkbloom Autopilot, never after you run `darkbloom stop`.")
    except Exception:  # noqa: BLE001
        add("INFO", "Auto-recover of a stalled or stopped provider", "could not read")
    add("INFO", "BloomGauge (optional)", "switched on" if cfg.get("bloomgauge") else "optional: not set up", "Nothing to do. It is never required.")
    return out


def main(argv):
    home = Path(os.path.expanduser("~/.darkbloom"))
    if len(argv) > 2 and argv[1] == "--home":
        home = Path(argv[2])
    rows = checks(home)
    for s, n, d, f in rows:
        print("[%-4s] %s%s" % (s, n, (": " + d) if d else ""))
        if s in ("FAIL", "WARN") and f:
            print("       fix: " + f)
    bad = sum(1 for r in rows if r[0] == "FAIL")
    print("\n" + ("All required checks passed." if not bad else "%d check%s failed." % (bad, "" if bad == 1 else "s")))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
