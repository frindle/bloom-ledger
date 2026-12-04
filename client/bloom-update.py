#!/usr/bin/env python3
"""Update this Mac's bloom-ledger client from the ledger (stdlib only; LaunchAgent dev.bloom-ledger.update, hourly).

  bloom-update.py           check once; update when Darkbloom is idle, or after 6 h busy at every check
  bloom-update.py --force   also retry a version that failed here before

The logic and its safety rules are in bloom_update.py. The token comes from the Keychain and goes only in a header."""
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bloom_ledger as LG  # noqa: E402
import bloom_ship as S  # noqa: E402
import bloom_update as U  # noqa: E402


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    home = LG.home_dir()
    client = Path(__file__).resolve().parent
    app = client.parent
    url = S.ingest_url(home)
    if not S.is_lan_url(url):
        return 2
    token = (os.environ.get("BLOOM_SHIP_TOKEN") or "").strip() or S.keychain_token(LG.resolve_machine_id(home))
    if not token:
        return 2
    url = url.rstrip("/")

    def fetch_manifest():
        return U.get(url + "/v1/client/manifest", token, S.open_no_redirect)

    def download(name):
        return U.get(url + "/v1/client/files/" + urllib.parse.quote(name), token, S.open_no_redirect)

    def report(state, version, reason):
        body = json.dumps({"version": version, "state": state, "reason": reason}).encode()
        req = urllib.request.Request(url + "/v1/client/report", data=body, method="POST")
        req.add_header("Authorization", "Bearer " + token)
        req.add_header("Content-Type", "application/json")
        try:
            with S.open_no_redirect(req, timeout=U.TIMEOUT_S):
                pass
        except Exception:  # noqa: BLE001 - a report that cannot be sent never stops an update
            pass

    res = U.run(app, home, Path.home() / "Library" / "LaunchAgents", fetch_manifest, download,
                lambda c: U.doctor_ok(c, sys.executable), U.restart_jobs, report, lambda: U.is_idle(home),
                force="--force" in argv)
    if res in ("current", "updated"):   # an older install gets the status.json trigger here; a no-op once it has it
        try:
            import bloom_now as N   # here, not at the top: a release whose bloom_now will not import must not stop the updater
            if U.ensure_watch(Path.home() / "Library" / "LaunchAgents", N.watch_path()):
                res += " (now job watches the Sandbox status file)"
        except Exception:  # noqa: BLE001 - never turns a good check into a failure
            pass
    print("bloom-update: " + res, flush=True)
    return 0 if res.split(" ")[0] in ("current", "updated", "idle-wait", "skipped") else 1


if __name__ == "__main__":
    sys.exit(main())
