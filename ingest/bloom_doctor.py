"""`server.py doctor`: check every prerequisite of the server and print pass/fail with the fix. Read-only; exit 1 on any FAIL."""
import json
import os
import shutil
import sqlite3
import sys
import urllib.request
from pathlib import Path

import bloom_accounting_config as ACF
import bloom_auth as AU
import bloom_influx as IFX
import bloom_digest as DG
import bloom_ingest as I
import bloom_integrations as IG
import bloom_migrate as MIG


def checks(root, tokens_path, machines_path, port, now):
    """[(status, name, detail, fix)] with status PASS, WARN, FAIL or INFO. Never raises."""
    out = []

    def add(status, name, detail="", fix=""):
        out.append((status, name, detail, fix))

    add("PASS" if sys.version_info >= (3, 9) else "FAIL", "Python 3.9 or newer", sys.version.split()[0],
        "Install Python 3.9+ (Mac: brew install python). The Docker image already has it.")
    root = Path(root)
    try:
        root.mkdir(parents=True, exist_ok=True)
        probe = root / ".doctor-write-test"
        probe.write_text("x")
        probe.unlink()
        add("PASS", "Data folder is writable", str(root))
    except OSError as e:
        add("FAIL", "Data folder is writable", "%s: %s" % (root, type(e).__name__),
            "Make the folder writable by the user running the server (Docker: check the volume owner; Mac: chown it to your user).")
    try:
        free = shutil.disk_usage(str(root)).free
        add("PASS" if free > 1 << 30 else "WARN", "Free disk space", "%.1f GB" % (free / 1e9), "Free some space; the ledger stores every file it receives.")
    except OSError:
        add("WARN", "Free disk space", "unknown")
    db = None
    try:
        db = sqlite3.connect(str(root / "index.sqlite"), timeout=10)
        res = db.execute("PRAGMA integrity_check").fetchone()[0]
        add("PASS" if res == "ok" else "FAIL", "Database is healthy", res,
            "Restore index.sqlite from a backup, or delete it and restart: it is rebuilt from the stored files.")
    except sqlite3.Error as e:
        add("FAIL", "Database opens", type(e).__name__, "Check the data folder permissions and that the file is not locked by another server.")
    if db is not None:
        try:
            mode = AU.auth_mode(db)
            add("PASS" if mode in ("login", "off") else "WARN", "Admin login", {"login": "admin created", "off": "BLOOM_AUTH=off", "lan": "no admin yet (local network only)", "setup": "not created yet"}[mode],
                "Open http://<this server>:%s/setup and create the admin account." % port)
            tz = ACF.effective_settings(db, "9999-12-31")["values"]
            add("PASS" if tz["local_timezone"] else "FAIL", "Electricity-rate time zone", tz["local_timezone"], "Only used for time-of-use power prices; days and months are always UTC.")
            add("PASS" if tz.get("rate_schedule") else "INFO", "Electricity price", "set" if tz.get("rate_schedule") else "not set (power cost is not computed)",
                "Optional: enter it under Accounting settings.")
            add("INFO", "Export API (resell tracker)", "on" if MIG.export_api_enabled(db) else "off", "Set BLOOM_ENABLE_EXPORT_API=1 to turn it on.")
            h = IFX.health(db, now)
            if h is None:
                add("INFO", "Influx copy (optional)", "off", "Set BLOOM_INFLUX_URL, BLOOM_INFLUX_ORG, BLOOM_INFLUX_BUCKET and the token file to copy the numbers to InfluxDB.")
            else:
                add({"ok": "PASS", "waiting": "INFO"}.get(h["state"], "WARN"), "Influx copy (optional)", h["detail"],
                    "Check the URL, org, bucket and that the token in secrets/influx_token can write that bucket.")
            g = DG.health(root / "digest-lines.json")
            if g is None:
                add("INFO", "Digest lines (optional)", "off", "Set BLOOM_DIGEST_URL and put the digest token in secrets/digest_token to add yesterday's figures to a daily digest email.")
            else:
                add({"ok": "PASS", "waiting": "INFO"}.get(g["state"], "WARN"), "Digest lines (optional)", g["detail"],
                    "Check BLOOM_DIGEST_URL, BLOOM_DIGEST_TZ and that secrets/digest_token holds the receiver's token.")
            try:
                import bloom_accounting_index as AX
                rows = AX.request_energy_health(db, now)
                for mid, n, m, rule in rows:
                    add("PASS" if n else "INFO", "Request energy, Mac %s" % mid,
                        "%d request rows in the last 24 h, %s matched to earnings%s" % (n, ("%d%%" % round(100 * m / n)) if n else "0%", (" (rule: %s)" % rule) if rule else ""),
                        "")
                if not rows:
                    add("INFO", "Request energy", "no request rows in the last 24 h", "Rerun the client installer on each Mac so the sampler records requests, and check the Mac served a request.")
                gave = AX.request_energy_gave_up(db, now)
                add("INFO", "Request energy given up (7 days)",
                    ", ".join("%s: %d" % kv for kv in sorted(gave.items())) if gave else "none",
                    "no_entry: no paid entry was found for the request; ambiguous: more than one fit. A late entry or owner is matched when it arrives." if gave else "")
            except sqlite3.Error:
                add("INFO", "Request energy", "not available yet", "")
        except Exception as e:
            add("FAIL", "Settings readable", type(e).__name__, "The database may be damaged; see the previous check.")
        finally:
            db.close()
    ids = set(I.load_tokens(tokens_path, machines_path).values())
    add("PASS" if ids else "WARN", "Macs added", "%d" % len(ids), "Add one at /setup or Machines, then run the shown command on the Mac.")
    for name, detail in fan_lines(root, sorted(ids), now):
        add("INFO", "Fans: " + name, detail)
    try:
        with urllib.request.urlopen("http://127.0.0.1:%s/healthz" % port, timeout=3) as r:
            add("PASS" if r.status == 200 else "FAIL", "Server answers on port %s" % port, "healthz %s" % r.status, "Look at the server log for the error.")
    except Exception:
        add("WARN", "Server answers on port %s" % port, "not reachable from here", "Start it (docker compose up -d, or the launchd service), then rerun doctor.")
    g = IG.bloomgauge_state()
    add("INFO", "BloomGauge (optional)", "switched on" if g == "enabled" else "optional: not set up", "Nothing to do. It is never required.")
    return out


def fan_lines(root, ids, now):
    """[(Mac name, text)]: each Mac's newest stored fan speeds and their age, or why there are none. Never raises."""
    out = []
    db = None
    try:
        import bloom_fans_store as FS
        path = Path(root) / "index.sqlite"
        if not path.exists():
            return [(m, "no data yet") for m in ids]
        db = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=5)
        names = {}
        try:
            names = {m: n.strip() for m, n in db.execute("SELECT machine_id, display_name FROM machine_profiles") if isinstance(n, str) and n.strip()}
        except sqlite3.Error:
            pass
        for mid in ids:
            who = names.get(mid, mid)
            try:
                got = FS.latest(db, mid) if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'fan_samples'").fetchone() else None
            except sqlite3.Error:
                got = None
            if not got:
                out.append((who, "no fan samples stored (an older client, a Mac without fans, or its fan sampler is not working)"))
                continue
            age = max(0, int(now - got["sampled_at"]))
            parts = ["fan %d %d rpm%s" % (f["fan"], round(f["rpm"]), " (%d%%)" % round(f["pct"]) if f["pct"] is not None else "") for f in got["fans"]]
            out.append((who, "%s, %s ago" % (", ".join(parts), "%d s" % age if age < 120 else "%d min" % (age // 60) if age < 7200 else "%d h" % (age // 3600))))
    except Exception as e:  # noqa: BLE001
        out.append(("all Macs", "unreadable: " + type(e).__name__))
    finally:
        if db is not None:
            db.close()
    return out


def run(root, tokens_path, machines_path, port, now):
    rows = checks(root, tokens_path, machines_path, port, now)
    for status, name, detail, fix in rows:
        print("[%-4s] %s%s" % (status, name, (": " + detail) if detail else ""))
        if status in ("FAIL", "WARN") and fix:
            print("       fix: " + fix)
    bad = [r for r in rows if r[0] == "FAIL"]
    print("\n%s" % ("All required checks passed." if not bad else "%d check%s failed." % (len(bad), "" if len(bad) == 1 else "s")))
    return 1 if bad else 0
