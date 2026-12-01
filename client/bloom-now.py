#!/usr/bin/env python3
"""Send the "Now" status snapshot to the bloom-ledger server (stdlib only; launchd every 60 s).

  bloom-now.py            build one snapshot and POST it to <ingest>/v1/status/now
  bloom-now.py --print    print the snapshot that would be sent (no token needed, nothing sent)

Same address and Keychain token as bloom-ship.py. Read-only toward Darkbloom. Failures are silent: the next minute tries again."""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bloom_control as C  # noqa: E402
import bloom_ledger as LG  # noqa: E402
import bloom_now as N  # noqa: E402
import bloom_ship as S  # noqa: E402


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    home = LG.home_dir()
    snap = N.build(home)
    try:
        snap["control"] = C.step(home, Path(__file__).resolve().parent, snap)
    except Exception:  # noqa: BLE001 - switching must never stop the status post
        snap["control"] = {"enabled": False, "state": "error"}
    if "--print" in argv:
        print(json.dumps(snap, indent=2, sort_keys=True))
        return 0
    url = S.ingest_url(home)
    if not S.is_lan_url(url):
        return 2
    token = (os.environ.get("BLOOM_SHIP_TOKEN") or "").strip() or S.keychain_token(LG.resolve_machine_id(home))
    if not token:
        return 2
    res, reply = N.post_reply(url, token, snap, S.open_no_redirect)
    if res == "ok" and C.enabled(Path(__file__).resolve().parent):
        C.remember_target(home, (reply or {}).get("target"))
    return 1 if res == "auth" else 0


if __name__ == "__main__":
    sys.exit(main())
