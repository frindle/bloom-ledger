#!/usr/bin/env python3
"""Keep this Mac's Darkbloom models share mounted (stdlib only; launchd every 30 s, installed only with --models-share).

  bloom-share.py          one run: check the share, find and remount it when the library Mac is back, hold Autopilot while it is gone
  bloom-share.py --print  also print the status block (state, path kind, counts, ages)

Off unless control.json has models_share.enabled. Never stores a password: it is read from the login Keychain with
/usr/bin/security (no window) and handed to /sbin/mount_smbfs. Never runs darkbloom start, --model or --force. See bloom_models_share.py."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bloom_models_share as M  # noqa: E402

if __name__ == "__main__":
    sys.exit(M.main())
