#!/usr/bin/env python3
"""Send the "Now" status snapshot to the bloom-ledger server (stdlib only; launchd every 60 s).

  bloom-now.py            build one snapshot and POST it to <ingest>/v1/status/now
  bloom-now.py --print    print the snapshot that would be sent (no token needed, nothing sent)
  bloom-now.py --watch-path   print the Sandbox status.json launchd should watch (nothing when there is none); used by install.sh

launchd starts it every 60 s and, where the Sandbox add-on is installed, whenever the add-on's status.json changes
(WatchPaths in the job's plist: no process of its own). Only a change to what the ledger shows (mode, jobs, slots) counts:
the agent rewrites the file every ~30 s, and a rewrite with the same figures posts nothing before the 60 s interval run.
Runs less than 5 s apart post once; a write that lands during a run gets one more run.

Same address and Keychain token as bloom-ship.py. Read-only toward Darkbloom, except the four opt-ins in control.json: model switching (bloom_control.py), restoring
pinned settings (bloom_restore.py), the control-panel actions (bloom_act.py) and the Sandbox watch (bloom_sandbox_watch.py: slot recovery, re-enroll), each limited to the commands named there. Failures are silent: the next minute tries again."""
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bloom_act as A  # noqa: E402
import bloom_control as C  # noqa: E402
import bloom_gauge as G  # noqa: E402
import bloom_ledger as LG  # noqa: E402
import bloom_models_share as MS  # noqa: E402
import bloom_now as N  # noqa: E402
import bloom_recover as RC  # noqa: E402
import bloom_restore as R  # noqa: E402
import bloom_sandbox_jobs as SJ  # noqa: E402
import bloom_sandbox_guard as WG  # noqa: E402
import bloom_sandbox_watch as W  # noqa: E402
import bloom_ship as S  # noqa: E402


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    home = LG.home_dir()
    if "--watch-path" in argv:
        w = N.watch_path()
        if w:
            print(w)
        return 0
    rc = run_once(argv, home)
    if "--print" not in argv and rc == 0:
        # launchd does not watch the file while this job runs, so a write that landed during the run may never fire it:
        # look again, and run once more (never more than once) when the Sandbox figures changed meanwhile.
        w = N.watch_path()
        if w and N.changed_since_last_run(home, w):
            rc = run_once(argv, home)
    return rc


def run_once(argv, home):
    # Before the throttle and the post: the guard must run on every launch, with the ledger down too. It samples at most every 5 min.
    guard = WG.safe_step(home, Path(__file__).resolve().parent, dry="--print" in argv)   # --print runs nothing and writes nothing
    if "--print" not in argv and not N.throttle(home, path=N.watch_path()):
        return 0
    snap = N.build(home)
    try:
        snap["control"] = C.step(home, Path(__file__).resolve().parent, snap, dry="--print" in argv)   # --print never runs a command
    except Exception:  # noqa: BLE001 - switching must never stop the status post
        snap["control"] = {"enabled": False, "state": "error"}
    here = Path(__file__).resolve().parent
    try:   # opt-in (control.json "auto_restore"): put pinned settings back with Darkbloom's own CLI, guarded
        snap["control"]["auto_restore"] = R.enabled(here)
        last = None if "--print" in argv else R.step(home, here, snap)   # --print never runs a command
        if last:
            snap["restore"] = last
    except Exception:  # noqa: BLE001 - restoring must never stop the status post
        pass
    try:   # opt-in (control.json "remote_actions"): run the one control-panel action the ledger queued, guarded
        snap["control"]["remote_actions"] = A.enabled(here)
        done = None if "--print" in argv else A.step(home, here)   # --print never runs a command
        if done:
            snap["action"] = done
    except Exception:  # noqa: BLE001 - actions must never stop the status post
        pass
    try:   # BloomGauge's mode and health (read-only); in auto mode with remote_actions on, the Manager is turned back on if it is off
        if "--print" not in argv and A.enabled(here):
            G.reapply(home, here)
        health = G.health(here, home=home)
        if health:
            snap["gauge"] = health
    except Exception:  # noqa: BLE001 - this must never stop the status post
        pass
    try:   # opt-in (control.json "auto_recover"): restart a stalled or stopped provider on an Autopilot Mac, guarded, with a back-off ladder
        snap["control"]["auto_recover"] = RC.enabled(here)
        rec = RC.step(home, here, snap, time.time(), dry="--print" in argv)   # --print runs nothing and writes nothing
        if rec:
            snap["recover"] = rec
    except Exception:  # noqa: BLE001 - recovery must never stop the status post
        pass
    try:   # opt-in (control.json "sandbox_heal"): watch this Mac's Sandbox, recover slots, re-enroll; the ledger raises the alerts
        snap["sandbox_watch"] = W.step(home, here, snap, time.time(), dry="--print" in argv)   # --print runs nothing and writes nothing
    except Exception:  # noqa: BLE001 - the watch must never stop the status post
        pass
    try:   # opt-in (control.json "models_share"): the share state the share job wrote; reads one file, runs nothing
        snap["models_share"] = MS.status_block(home, here, time.time())
    except Exception:  # noqa: BLE001 - must never stop the status post
        pass
    if guard:   # opt-in (control.json "sandbox_write_guard"): pauses the Sandbox over the daily SSD write budget
        snap["sandbox_guard"] = guard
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
    if res == "ok" and C.enabled(here):
        C.remember_target(home, (reply or {}).get("target"))
    if res == "ok" and R.enabled(here):
        try:
            R.remember_target(home, (reply or {}).get("restore"))
        except Exception:  # noqa: BLE001
            pass
    if res == "ok" and A.enabled(here):
        try:
            A.remember(home, (reply or {}).get("action"))
        except Exception:  # noqa: BLE001
            pass
    if res == "ok":   # after the Now post, never before it; send_metrics never raises
        N.send_metrics(home, url, token, S.open_no_redirect)
        if SJ.enabled(here):   # opt-in (control.json "sandbox_jobs"); step never raises
            SJ.step(home, url, token, S.open_no_redirect)
    return 1 if res == "auth" else 0


if __name__ == "__main__":
    sys.exit(main())
