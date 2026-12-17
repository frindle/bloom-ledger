#!/bin/sh
# bloom-ledger Mac client installer. The ledger serves this file with its own address filled in, so the one-liner
# shown in Settings > Add a machine is all a new Mac needs:
#   curl -fsSL http://<ledger>:8787/install.sh | sh -s -- --pair <code>
# Options:
#   --pair CODE     pair this Mac (the code from Settings; single use, 30 minutes). Without it you are asked.
#   --upgrade       refresh this Mac's client with the token it already holds (Keychain + ledger.json): no pairing code.
#                   For a Mac installed before the self-updater existed. Refused, before anything is changed, unless the
#                   ledger accepts the stored token. Keeps earnings on when install.json says so or the earnings job is
#                   installed. Needs the unlocked login Keychain, so over ssh run it as a one-shot LaunchAgent in gui/<uid>
#   --server URL    the ledger's address, when you downloaded this file by hand instead of from the ledger
#   --bloomgauge / --no-bloomgauge   answer the optional BloomGauge question up front (default: asked once, or skipped)
#   --earnings      also archive this Mac's Darkbloom earnings (one Mac per Darkbloom account is enough)
#   --auto-switch   let the ledger switch this Mac's Darkbloom model (writes control.json next to the client). Off unless
#                   given, and still needs the per-Mac switch in the ledger. Switches only with `darkbloom switch --model`,
#                   only when idle, at most once per 30 minutes (no daily cap). Rerunning without it turns it off again
#   --auto-restore  let the ledger put this Mac's pinned Darkbloom settings back (writes control.json next to the client). Off
#                   unless given, and still needs the per-Mac switch in the ledger. Runs only the Darkbloom CLI commands in
#                   bloom_restorable.py (never start, stop, update or --force), at most one attempt per setting per 6 hours,
#                   and settings that need a restart only when the Mac is idle. Rerunning without it turns it off again
#   --auto-recover  let this Mac's client restart a stalled or stopped Darkbloom provider on its own (writes control.json next to the
#                   client). Off unless given. Only on a Mac enrolled in Darkbloom Autopilot, only a plain `darkbloom restart`
#                   (never start, --force or --model), only after the trouble has lasted 5 minutes with nothing else running, with
#                   waits of 15, 30 and 60 minutes between further tries, and never after you run `darkbloom stop`. Rerunning
#                   without it turns it off again
#   --remote-actions  let the ledger's control panel run everyday Darkbloom and Sandbox actions on this Mac (writes control.json
#                   next to the client). Off unless given, and still needs the per-Mac switch in the ledger. Runs only the
#                   commands in bloom_actions.py (restart, autopilot, idle, cache limit, auto-update, Sandbox pause / resume /
#                   schedule off), one at a time, never start, stop, update or --force. Rerunning without it turns it off again
#   --sandbox-heal  let this Mac's client watch its own Darkbloom Sandbox and heal it (writes control.json next to the client). Off
#                   unless given. Detects the Sandbox health problems, and only then: recovers stuck slots (at most 2 per 24 h)
#                   and re-enrolls the Mac with `darkbloom sandbox setup` when the App Attest key stops signing (at most 6 per
#                   24 h; you approve the device link on your phone). The ledger raises the alerts and sends the pushes. Never
#                   --force, start, update, report, uninstall or pause. Refused when ~/.darkbloom/sandbox-healer.json names another healer.
#                   Rerunning without it turns it off again
#   --sandbox-ramdisk  keep the Darkbloom Sandbox job folder on a RAM disk so jobs stop writing to the internal SSD, and recreate the RAM
#                   disk after jobs so it holds nothing between runs (writes control.json next to the client; --sandbox-ramdisk-gib N
#                   sets the size, default 32). Off unless given. Pauses the Sandbox only while it is idle and always resumes it. Never
#                   sudo, --force, setup, uninstall or anything for io.darkbloom.provider. Rerunning without it turns it off again
#   --models-share  keep Darkbloom's model weights on another Mac's shared folder mounted (writes control.json next to the client and
#                   installs the dev.bloom-ledger.share LaunchAgent, every 30 s). Needs --share-server NAME (the library Mac's
#                   Bonjour name), --share-name NAME (its SMB share), --share-mount PATH (where to mount it), --share-subdir DIR
#                   (this Mac's weights folder under it, e.g. hf-cache-mac1), --share-marker ID (printed by --share-library on the
#                   library Mac) and --share-user NAME (the share account). Optional: --share-address ADDR (repeatable, up to 4:
#                   an extra IPv4 address or host name, e.g. a Thunderbolt link), --share-read-only. Mounts with mount_smbfs using
#                   a password saved once as a Keychain item that /usr/bin/security may read (README, Models share). While the
#                   share is gone it holds Darkbloom Autopilot and its downloads (resumed/re-enabled only if it turned them off).
#                   Off unless given; rerunning without it turns it off (and undoes anything it still holds)
#   --share-library DIR  on the library Mac: write the share's marker file DIR/.bloom-ledger-share-id once and print its id
#   --replace-old   stop the older LaunchAgents this client replaces (com.*.bloom-{power-log,archive,ship,earnings-archive})
#                   and move their plists aside (kept, not deleted); other com.*.bloom-* jobs are left running
#   --uninstall     remove everything this installer put on the Mac: the LaunchAgents, the client folder, the Keychain token
#                   and ~/.darkbloom/ledger.json. Darkbloom's own files are never touched; the not-yet-sent copy in
#                   ~/.darkbloom/ledger-spool is kept unless you add --delete-data
# Installs to ~/Library/Application Support/bloom-ledger, stores the machine token in the login Keychain
# (service bloom-ledger-ingest), and writes ~/.darkbloom/ledger.json. Nothing runs as root.
# Needs nothing else on the Mac: when it has no Python 3.9+ (no Command Line Tools, no Homebrew) a standalone Python
# goes into <that folder>/python, and when it has no macmon the release binary goes into <that folder>/bin. Both are
# pinned downloads checked by SHA-256. BLOOM_PY=/path/to/python3 picks a Python; BLOOM_PY=download forces the standalone one.
set -eu

BASE="@@LEDGER_BASE@@"
APP="$HOME/Library/Application Support/bloom-ledger"
AGENTS="$HOME/Library/LaunchAgents"
DBK="$HOME/.darkbloom"
PREFIX="dev.bloom-ledger"
JOBS="power archive ship manifest earnings find now update share"
UPGRADE=0 CODE="" SERVER="" BG="" EARNINGS=0 AUTO_SWITCH=0 AUTO_RESTORE=0 AUTO_RECOVER=0 REMOTE_ACTIONS=0 SANDBOX_HEAL=0 SANDBOX_RAM=0 RAM_GIB=32 MODELS_SHARE=0 SHARE_SERVER="" SHARE_NAME="" SHARE_MOUNT="" SHARE_SUBDIR="" SHARE_MARKER="" SHARE_USER="" SHARE_RO=0 SHARE_ADDRS="" SHARE_LIBRARY="" REPLACE_OLD=0 UNINSTALL=0 DELETE_DATA=0

say() { printf '%s\n' "bloom-ledger: $*"; }
die() { printf '%s\n' "bloom-ledger: $*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --upgrade) UPGRADE=1; shift ;;
    --pair) [ $# -ge 2 ] || die "--pair needs the code from Settings"; CODE="$2"; shift 2 ;;
    --server) [ $# -ge 2 ] || die "--server needs the ledger address, like http://192.168.1.20:8787"; SERVER="$2"; shift 2 ;;
    --bloomgauge) BG=yes; shift ;;
    --no-bloomgauge) BG=no; shift ;;
    --earnings) EARNINGS=1; shift ;;
    --auto-switch) AUTO_SWITCH=1; shift ;;
    --auto-restore) AUTO_RESTORE=1; shift ;;
    --auto-recover) AUTO_RECOVER=1; shift ;;
    --remote-actions) REMOTE_ACTIONS=1; shift ;;
    --sandbox-heal) SANDBOX_HEAL=1; shift ;;
    --sandbox-ramdisk) SANDBOX_RAM=1; shift ;;
    --sandbox-ramdisk-gib) RAM_GIB="${2:-}"; shift 2 ;;
    --models-share) MODELS_SHARE=1; shift ;;
    --share-server) [ $# -ge 2 ] || die "--share-server needs the library Mac's Bonjour name"; SHARE_SERVER="$2"; shift 2 ;;
    --share-name) [ $# -ge 2 ] || die "--share-name needs the SMB share name"; SHARE_NAME="$2"; shift 2 ;;
    --share-mount) [ $# -ge 2 ] || die "--share-mount needs the folder to mount the share at"; SHARE_MOUNT="$2"; shift 2 ;;
    --share-subdir) [ $# -ge 2 ] || die "--share-subdir needs the weights folder under the share"; SHARE_SUBDIR="$2"; shift 2 ;;
    --share-marker) [ $# -ge 2 ] || die "--share-marker needs the id --share-library printed"; SHARE_MARKER="$2"; shift 2 ;;
    --share-user) [ $# -ge 2 ] || die "--share-user needs an account name"; SHARE_USER="$2"; shift 2 ;;
    --share-read-only) SHARE_RO=1; shift ;;
    --share-address) [ $# -ge 2 ] || die "--share-address needs an IPv4 address or host name"; SHARE_ADDRS="${SHARE_ADDRS:+$SHARE_ADDRS,}$2"; shift 2 ;;
    --share-library) [ $# -ge 2 ] || die "--share-library needs the shared folder on this Mac"; SHARE_LIBRARY="$2"; shift 2 ;;
    --replace-old) REPLACE_OLD=1; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    --delete-data) DELETE_DATA=1; shift ;;
    *) die "unknown option $1" ;;
  esac
done

if [ "$MODELS_SHARE" = 1 ] && { [ -z "$SHARE_SERVER" ] || [ -z "$SHARE_NAME" ] || [ -z "$SHARE_MOUNT" ] || [ -z "$SHARE_SUBDIR" ] || [ -z "$SHARE_MARKER" ] || [ -z "$SHARE_USER" ]; }; then
  die "--models-share needs --share-server, --share-name, --share-mount, --share-subdir, --share-marker and --share-user"
fi
[ "$(uname -s)" = "Darwin" ] || die "this installer is for macOS"
UID_NUM=$(id -u)
[ "$UID_NUM" -ne 0 ] || die "run it as your normal user, not with sudo"

# acceptable_host HOST: a private/loopback/Tailscale (100.64/10) IPv4 literal, or a hostname. A public IP literal is refused.
acceptable_host() {
  if printf '%s' "$1" | grep -Eq '^[0-9.]+$'; then
    printf '%s' "$1" | grep -Eq '^([0-9]{1,3}\.){3}[0-9]{1,3}$' || return 1
    _ifs=$IFS; IFS=.; set -- $1; IFS=$_ifs
    for _o in "$1" "$2" "$3" "$4"; do [ "$_o" -le 255 ] || return 1; done
    case "$1" in
      10|127) return 0 ;;
      169) [ "$2" = 254 ] ;;
      192) [ "$2" = 168 ] ;;
      172) [ "$2" -ge 16 ] && [ "$2" -le 31 ] ;;
      100) [ "$2" -ge 64 ] && [ "$2" -le 127 ] ;;
      *) return 1 ;;
    esac
  else
    printf '%s' "$1" | grep -Eq '^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$'
  fi
}

# bootout can return before launchd has dropped the job: wait (up to 10 s) so it is gone when unload returns.
unload() {
  launchctl bootout "gui/$UID_NUM/$1" >/dev/null 2>&1 || true
  _w=0
  while launchctl print "gui/$UID_NUM/$1" >/dev/null 2>&1 && [ "$_w" -lt 10 ]; do _w=$((_w + 1)); sleep 1; done
}

if [ "$UNINSTALL" = 1 ]; then
  # Models share: stop the job, then let the module undo its Autopilot pause / downloads switch-off / hold once, BEFORE the state
  # file, the marker and the client are deleted. Bounded (200 s: its worst case is three 60 s commands); the uninstall goes on if it
  # fails or times out. It runs the Python this job's LaunchAgent runs (read from its plist), then the standalone one, never the
  # system python (without the Command Line Tools that opens an install dialog on a headless Mac).
  if [ -f "$AGENTS/$PREFIX.share.plist" ] && [ -f "$APP/client/bloom_models_share.py" ]; then
    unload "$PREFIX.share"
    _wpy=""
    _plpy=$(/usr/libexec/PlistBuddy -c "Print :ProgramArguments:0" "$AGENTS/$PREFIX.share.plist" 2>/dev/null) || _plpy=""
    for _c in "$_plpy" "$APP/python/bin/python3"; do
      if [ -n "$_c" ] && [ -x "$_c" ]; then _wpy="$_c"; break; fi
    done
    if [ -n "$_wpy" ]; then
      "$_wpy" "$APP/client/bloom_models_share.py" --wind-down >/dev/null 2>&1 &
      _wp=$!
      _w=0
      while kill -0 "$_wp" 2>/dev/null && [ "$_w" -lt 200 ]; do _w=$((_w + 1)); sleep 1; done
      if kill -0 "$_wp" 2>/dev/null; then
        kill "$_wp" 2>/dev/null || true
        say "models share wind-down did not finish in 200 s; going on. Check Autopilot and its downloads by hand (darkbloom autopilot status)."
      elif ! wait "$_wp" 2>/dev/null; then
        say "models share wind-down did not complete; going on. Check Autopilot and its downloads by hand (darkbloom autopilot status)."
      fi
    else
      say "no Python found for the models share wind-down; going on. Check Autopilot and its downloads by hand."
    fi
  fi
  for j in $JOBS; do unload "$PREFIX.$j"; rm -f "$AGENTS/$PREFIX.$j.plist"; done
  OLD_MID=$(sed -n 's/.*"machine_id": *"\([A-Za-z0-9._-]*\)".*/\1/p' "$DBK/ledger.json" 2>/dev/null | head -n 1)
  if [ -n "$OLD_MID" ]; then /usr/bin/security delete-generic-password -s bloom-ledger-ingest -a "$OLD_MID" >/dev/null 2>&1 || true; fi
  # Only what this installer made. $APP/old-launchagents (plists moved aside by --replace-old) stays so they can be restored.
  rm -rf "${APP:?}/client" "${APP:?}/client.new" "${APP:?}/client.stage" "${APP:?}/client.bak" "${APP:?}/client.failed" "${APP:?}/update-state.json" "${APP:?}/sandbox-watch.json" "${APP:?}/sandbox-watch.tmp" "${APP:?}/install.json" "${APP:?}/logs" "${APP:?}/bin" "${APP:?}/python"
  rmdir "$APP" 2>/dev/null || true
  rm -f "$DBK/ledger-share.json" "$DBK/ledger-share.json.tmp" "$DBK/ledger-share.lock" "$DBK/ledger.json" "$DBK/ledger-now-last-run.json" "$DBK/ledger-now-last-run.json.tmp" "$DBK/now-last-run.json" "$DBK/ssd-attrib.json" "$DBK/ssd-attrib.json.tmp"
  # the marker's lock file and the ledger's own control state (it holds the auto-recover state); the marker itself only when
  # one of our owners (bl-*) wrote it, never another tool's
  rm -f "$DBK/sandbox-maintenance.json.lock" "$DBK/sandbox-maintenance.tmp" "$DBK/ledger-control.json" "$DBK/ledger-control.json.tmp"
  if grep -q '"owner": "bl-' "$DBK/sandbox-maintenance.json" 2>/dev/null; then rm -f "$DBK/sandbox-maintenance.json"; fi
  if [ "$DELETE_DATA" = 1 ]; then
    rm -rf "$DBK/ledger-spool"
    say "removed the LaunchAgents, the client, the Keychain token and the spool. Darkbloom's own files were not touched."
  else
    say "removed the LaunchAgents, the client and the Keychain token. Darkbloom's own files were not touched."
    [ ! -d "$APP/old-launchagents" ] || say "kept $APP/old-launchagents (the older LaunchAgent plists moved aside by --replace-old)."
    [ ! -d "$DBK/ledger-spool" ] || say "kept $DBK/ledger-spool (records not yet sent). Add --delete-data to remove it too."
  fi
  say "To remove this Mac from the ledger's list, use Machines > Remove on the ledger."
  exit 0
fi

[ -z "$SERVER" ] || BASE=$SERVER
case "$BASE" in http://*|https://*) ;; *) BASE="" ;; esac
# ask(VAR, question): read from the keyboard even when this script is piped from curl. Empty when there is no keyboard.
ask() { if (: </dev/tty) 2>/dev/null && (: >/dev/tty) 2>/dev/null; then printf '%s ' "$2" >/dev/tty; read -r _a </dev/tty || _a=""; else _a=""; fi; eval "$1=\$_a"; }
if [ -z "$BASE" ]; then
  ask BASE "Ledger address (like http://192.168.1.20:8787):"
  case "$BASE" in http://*|https://*) ;; *) die "no ledger address. Rerun with --server http://<ledger>:8787 --pair <code>, or copy the command from the ledger's Setup page" ;; esac
fi
BASE=${BASE%/}
if [ "$UPGRADE" = 1 ]; then CODE=""; elif [ -z "$CODE" ]; then ask CODE "Pairing code (from the ledger's Setup page):"; fi
# The shipper talks to a private address or a hostname, never a public IP literal. Checked before pairing so a code is never used up.
BASE_HOST=${BASE#*://}; BASE_HOST=${BASE_HOST%%/*}; BASE_HOST=${BASE_HOST%%:*}
acceptable_host "$BASE_HOST" || die "'$BASE_HOST' is not a private address or a hostname: use the ledger's LAN address or name, e.g. curl -fsSL http://192.168.1.20:8787/install.sh | sh -s -- --pair <code> (Settings > Add a machine shows the exact command)"
case "$BASE" in
  http://*)
    if ! printf '%s' "$BASE_HOST" | grep -Eq '^[0-9.]+$'; then
      case "$BASE_HOST" in localhost|*.local) ;; *) die "'$BASE_HOST' over plain http: the token would cross the network unencrypted. Use https://, a private IP address, or a .local name" ;; esac
    fi ;;
esac
[ "$UPGRADE" = 1 ] || printf '%s' "$CODE" | grep -Eq '^[A-Za-z0-9_-]{12,64}$' || die "pass --pair <code> from Settings > Add a machine"

curl -fsS -m 10 -o /dev/null "$BASE/v1/hello" || die "can't reach the ledger at $BASE: check the address, that the Mac is on the same network (or VPN), and that the server is running"
URL=${BASE%/}
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$APP"

# fetch URL SHA256 FILE: download and check the SHA-256; on any failure FILE is removed and it returns 1.
fetch() {
  curl -fsSL -m 300 --retry 2 "$1" -o "$3" || { rm -f "$3"; return 1; }
  [ "$(/usr/bin/shasum -a 256 "$3" | awk '{print $1}')" = "$2" ] && return 0
  say "$(basename "$3") did not match its pinned checksum: not used"; rm -f "$3"; return 1
}

# Python 3.9 or newer, by absolute path (LaunchAgents get no shell PATH). /usr/bin/python3 only with the Command Line
# Tools (without them it opens an install dialog instead of running). None found: a standalone CPython 3.12 from
# python-build-standalone (pinned, checked by SHA-256) into $APP/python.
PY_URL="https://github.com/astral-sh/python-build-standalone/releases/download/20261110/cpython-3.12.16%2B20261110-aarch64-apple-darwin-install_only.tar.gz"
PY_SHA=e956e60bc9465d577ef8062059aa05cd3a2665b4b8678a2ed24e432368330b8f
py_ok() { [ -x "$1" ] && "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; }
PY=""
case "${BLOOM_PY:-}" in
  "")
    for c in /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3 "$APP/python/bin/python3"; do
      if [ "$c" = /usr/bin/python3 ] && ! xcode-select -p >/dev/null 2>&1; then continue; fi
      if py_ok "$c"; then PY="$c"; break; fi
    done ;;
  download) ;;
  *) py_ok "$BLOOM_PY" || die "BLOOM_PY=$BLOOM_PY is not Python 3.9 or newer"; PY=$BLOOM_PY ;;
esac
if [ -z "$PY" ]; then
  [ "$(uname -m)" = arm64 ] || die "needs Python 3.9+: run 'xcode-select --install' or 'brew install python', then try again"
  say "no Python 3.9+ on this Mac: downloading a standalone Python 3.12 (about 25 MB) into $APP/python"
  fetch "$PY_URL" "$PY_SHA" "$TMP/python.tar.gz" || die "the Python download failed: run 'xcode-select --install', then try again"
  mkdir -p "$TMP/py"
  tar -xzf "$TMP/python.tar.gz" -C "$TMP/py" || die "the Python download could not be unpacked"
  py_ok "$TMP/py/python/bin/python3" || die "the downloaded Python does not run on this Mac"
  rm -rf "$APP/python"
  mv "$TMP/py/python" "$APP/python"
  PY="$APP/python/bin/python3"
fi

case "$RAM_GIB" in ""|*[!0-9]*) die "--sandbox-ramdisk-gib needs a whole number of GiB (1 to 512)" ;; esac
[ "$RAM_GIB" -ge 1 ] && [ "$RAM_GIB" -le 512 ] || die "--sandbox-ramdisk-gib needs a whole number of GiB (1 to 512)"
# --sandbox-heal: refuse when this Mac's healer claim names another healer, or is anything but a small regular JSON file that says "ledger"
# (same rules as the client's claim_allows). No claim file: fine.
if [ "$SANDBOX_HEAL" = 1 ] && { [ -e "$DBK/sandbox-healer.json" ] || [ -L "$DBK/sandbox-healer.json" ]; }; then
  "$PY" - "$DBK/sandbox-healer.json" <<'PYEOF' || die "--sandbox-heal refused: $DBK/sandbox-healer.json does not say this Mac's Sandbox is healed by the ledger (another healer, or the claim is unreadable)"
import json, os, stat, sys
fd = None
try:
    fd = os.open(sys.argv[1], os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    ok = stat.S_ISREG(os.fstat(fd).st_mode)
    c = json.loads(os.read(fd, 4096).decode("utf-8")) if ok else None
    sys.exit(0 if isinstance(c, dict) and c.get("healer") == "ledger" else 1)
except Exception:
    sys.exit(1)
PYEOF
fi

MID=""
if [ "$UPGRADE" = 1 ]; then
  # The token this Mac already holds proves it is paired: the ledger must accept it before any file is touched. It is read from
  # the Keychain inside Python and sent in the Authorization header only, never in an argument, a URL or the output.
  # Earnings stay on when install.json says so or the earnings job is already installed (an install.json from an
  # older installer can say false while the job runs, and --upgrade would then remove it without a word).
  if [ "$EARNINGS" != 1 ] && { grep -q '"earnings": *true' "$APP/install.json" 2>/dev/null || [ -f "$AGENTS/$PREFIX.earnings.plist" ]; }; then
    EARNINGS=1
  fi
  MID=$("$PY" - "$DBK/ledger.json" "$URL" <<'PYEOF'
import json, os, re, subprocess, sys, urllib.request
cfg_path, url = sys.argv[1], sys.argv[2]
try:
    mid = json.load(open(cfg_path)).get("machine_id")
except (OSError, ValueError, AttributeError):
    mid = None
if not (isinstance(mid, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", mid)):
    sys.exit("bloom-ledger: --upgrade needs a Mac that is already paired (no machine id in ledger.json): use --pair <code>")
r = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", "bloom-ledger-ingest", "-a", mid, "-w"],
                   text=True, capture_output=True)
token = r.stdout.strip()
if r.returncode != 0 or not re.fullmatch(r"[A-Za-z0-9._~+/=-]{16,512}", token):
    hint = ""
    if "interaction is not allowed" in (r.stderr or "") or os.environ.get("SSH_CONNECTION"):
        hint = (" (over ssh the login Keychain stays locked: run --upgrade in the Mac's own Terminal, or as a one-shot"
                " LaunchAgent loaded with launchctl bootstrap gui/<uid>)")
    sys.exit("bloom-ledger: --upgrade found no saved token in the login Keychain: use --pair <code>" + hint)
req = urllib.request.Request(url + "/v1/client/manifest", headers={"Authorization": "Bearer " + token})
try:
    urllib.request.urlopen(req, timeout=15).read(1)
except Exception:
    sys.exit("bloom-ledger: the ledger did not accept this Mac's saved token: use --pair <code> from Settings")
print(mid)
PYEOF
  ) || exit 1
fi

say "downloading the client from $BASE"
curl -fsSL "$BASE/client.tar.gz" -o "$TMP/client.tar.gz" || die "client download failed"
tar -xzf "$TMP/client.tar.gz" -C "$TMP"
[ -f "$TMP/bloom-ledger-client/bloom-ship.py" ] || die "the client bundle looks incomplete"
mkdir -p "$APP" "$APP/logs" "$DBK" "$AGENTS"
rm -rf "$APP/client.new"
mv "$TMP/bloom-ledger-client" "$APP/client.new"
rm -rf "$APP/client"
mv "$APP/client.new" "$APP/client"
BIN="$APP/client"
# The options this install was given, kept for the self-updater: an update changes files only, never these or the jobs below.
printf '{"earnings": %s, "auto_switch": %s, "auto_restore": %s, "replace_old": %s}\n' \
  "$([ "$EARNINGS" = 1 ] && echo true || echo false)" "$([ "$AUTO_SWITCH" = 1 ] && echo true || echo false)" \
  "$([ "$AUTO_RESTORE" = 1 ] && echo true || echo false)" \
  "$([ "$REPLACE_OLD" = 1 ] && echo true || echo false)" > "$APP/install.json"
if [ "$AUTO_SWITCH" = 1 ] || [ "$AUTO_RESTORE" = 1 ] || [ "$REMOTE_ACTIONS" = 1 ] || [ "$SANDBOX_HEAL" = 1 ] || [ "$SANDBOX_RAM" = 1 ] || [ "$AUTO_RECOVER" = 1 ] || [ "$MODELS_SHARE" = 1 ]; then
  printf '{"auto_switch": %s, "auto_restore": %s, "auto_recover": %s, "remote_actions": %s, "sandbox_heal": %s, "sandbox_ramdisk": %s, "sandbox_ramdisk_gib": %s}\n' "$([ "$AUTO_SWITCH" = 1 ] && echo true || echo false)" \
    "$([ "$AUTO_RESTORE" = 1 ] && echo true || echo false)" "$([ "$AUTO_RECOVER" = 1 ] && echo true || echo false)" \
    "$([ "$REMOTE_ACTIONS" = 1 ] && echo true || echo false)" \
    "$([ "$SANDBOX_HEAL" = 1 ] && echo true || echo false)" "$([ "$SANDBOX_RAM" = 1 ] && echo true || echo false)" "$RAM_GIB" > "$BIN/control.json"
fi
if [ "$AUTO_RECOVER" = 1 ]; then
  say "auto-recover is on for this Mac (restarts a stalled or stopped provider once enrolled in Autopilot); rerun the installer without --auto-recover to turn it off"
fi
if [ "$MODELS_SHARE" = 1 ]; then
  "$PY" "$BIN/bloom_models_share.py" --write-config "$BIN/control.json" "$SHARE_SERVER" "$SHARE_NAME" "$SHARE_MOUNT" "$SHARE_SUBDIR" "$SHARE_MARKER" "$SHARE_USER" "$([ "$SHARE_RO" = 1 ] && echo true || echo false)" "$SHARE_ADDRS" \
    || die "--models-share: a value is not valid (server and share names, an absolute mount folder, a weights folder under it, the marker id)"
  say "models share is on: this Mac keeps the share mounted and holds Autopilot and its downloads while it is gone. Save the share password once as a Keychain item that /usr/bin/security may read (README, Models share, Keychain item), then run the two darkbloom commands there"
fi
if [ -n "$SHARE_LIBRARY" ]; then
  [ -d "$SHARE_LIBRARY" ] || die "--share-library: $SHARE_LIBRARY is not a folder"
  SHARE_ID=$("$PY" "$BIN/bloom_models_share.py" --write-marker "$SHARE_LIBRARY") || die "could not write the share marker in $SHARE_LIBRARY"
  say "share marker id (use it as --share-marker on the Macs that mount this share): $SHARE_ID"
fi
if [ "$SANDBOX_HEAL" = 1 ]; then
  say "Sandbox self-heal is on for this Mac (watches its own Sandbox, recovers slots, re-enrolls); rerun the installer without --sandbox-heal to turn it off"
fi
if [ "$SANDBOX_RAM" = 1 ]; then
  say "Sandbox RAM disk is on for this Mac (job folder in memory, reset after jobs); rerun the installer without --sandbox-ramdisk to turn it off"
fi
if [ "$REMOTE_ACTIONS" = 1 ]; then
  say "control-panel actions are allowed on this Mac (turn them on per Mac in the ledger; they stay off until you do)"
fi
if [ "$AUTO_SWITCH" = 1 ]; then
  say "automatic model switching is allowed on this Mac (turn it on per Mac in the ledger; it stays off until you do)"
fi
if [ "$AUTO_RESTORE" = 1 ]; then
  say "automatic restore of pinned settings is allowed on this Mac (turn it on per Mac in the ledger; it stays off until you do)"
fi

if [ "$UPGRADE" != 1 ]; then
say "pairing"
curl -fsS -X POST -H 'Content-Type: application/json' --data "{\"code\":\"$CODE\"}" "$BASE/v1/pair" -o "$TMP/pair.json" \
  || die "pairing failed: the code may be used or expired (make a new one with New token in Settings)"
# Token goes to the Keychain through stdin (never a command-line argument) and is never printed.
MID=$("$PY" - "$TMP/pair.json" "$DBK/ledger.json" "$URL" <<'PYEOF'
import json, os, re, subprocess, sys
pair, cfg_path, url = sys.argv[1], sys.argv[2], sys.argv[3]
d = json.load(open(pair))
mid, token, sid = d.get("machine_id"), d.get("token"), d.get("server_id")
if not (isinstance(mid, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", mid)
        and isinstance(token, str) and re.fullmatch(r"[A-Za-z0-9._~+/=-]{16,512}", token)):
    sys.exit("bloom-ledger: the ledger's pairing reply was not understood")
r = subprocess.run(["/usr/bin/security", "-i"], text=True, capture_output=True,
                   input="add-generic-password -U -s bloom-ledger-ingest -a %s -w %s\n" % (mid, token))
if r.returncode != 0:
    sys.exit("bloom-ledger: could not save the token to the login Keychain")
try:
    cfg = json.load(open(cfg_path))
    cfg = cfg if isinstance(cfg, dict) else {}
except (OSError, ValueError):
    cfg = {}
cfg.update(machine_id=mid, ingest_url=url)
if isinstance(sid, str):
    cfg["server_id"] = sid
tmp = cfg_path + ".tmp"
with open(tmp, "w") as f:
    json.dump(cfg, f, indent=2, sort_keys=True)
    f.write("\n")
os.replace(tmp, cfg_path)
print(mid)
PYEOF
) || exit 1
rm -f "$TMP/pair.json"
fi

# macmon (power sensor reader, no root). One in Homebrew's folders is used as it is; otherwise the pinned release
# binary (checked by SHA-256) goes into $APP/bin, where the sampler and the doctor also look. Homebrew is not needed.
MACMON_VER=0.12.0
MACMON_URL="https://github.com/vladkens/macmon/releases/download/v$MACMON_VER/macmon-v$MACMON_VER-aarch64-apple-darwin.tar.gz"
MACMON_SHA=cd5a701f8537072aee93eba686bc582897bd00d826f62146b32c8a8d2654641a
if [ -x /opt/homebrew/bin/macmon ] || [ -x /usr/local/bin/macmon ] || [ -x "$APP/bin/macmon" ]; then
  :
elif [ "$(uname -m)" != arm64 ]; then
  say "macmon needs Apple silicon: power rows will say 'power unavailable'"
elif fetch "$MACMON_URL" "$MACMON_SHA" "$TMP/macmon.tar.gz" && mkdir -p "$TMP/mm" "$APP/bin" \
     && tar -xzf "$TMP/macmon.tar.gz" -C "$TMP/mm" && [ -f "$TMP/mm/macmon" ] \
     && cp "$TMP/mm/macmon" "$APP/bin/macmon.new" && chmod 755 "$APP/bin/macmon.new" \
     && "$APP/bin/macmon.new" --version >/dev/null 2>&1 && mv "$APP/bin/macmon.new" "$APP/bin/macmon"; then
  say "installed macmon $MACMON_VER (power sensor reader) in $APP/bin"
else
  rm -f "$APP/bin/macmon.new"
  say "macmon could not be installed: power rows will say 'power unavailable' until it is (rerun this installer)"
fi

if [ "$REPLACE_OLD" = 1 ]; then
  mkdir -p "$APP/old-launchagents"
  for p in "$AGENTS"/com.*.bloom-power-log.plist "$AGENTS"/com.*.bloom-archive.plist \
           "$AGENTS"/com.*.bloom-ship.plist "$AGENTS"/com.*.bloom-earnings-archive.plist; do
    [ -f "$p" ] || continue
    unload "$(basename "$p" .plist)"
    mv "$p" "$APP/old-launchagents/"
    say "stopped $(basename "$p" .plist) (plist kept in $APP/old-launchagents)"
  done
elif ls "$AGENTS"/com.*.bloom-power-log.plist >/dev/null 2>&1; then
  say "older bloom LaunchAgents are installed: rerun with --replace-old so power isn't logged twice"
fi

# plist <job> <interval|keepalive|daily> <script> [args...]
plist() {
  job="$1" kind="$2" script="$3"; shift 3
  f="$AGENTS/$PREFIX.$job.plist"
  {
    printf '%s\n' '<?xml version="1.0" encoding="UTF-8"?>' \
      '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">' \
      '<plist version="1.0"><dict>' \
      "  <key>Label</key><string>$PREFIX.$job</string>" \
      '  <key>ProgramArguments</key><array>' \
      "    <string>$PY</string><string>$BIN/$script</string>"
    for a in "$@"; do printf '    <string>%s</string>\n' "$a"; done
    printf '%s\n' '  </array>' \
      '  <key>EnvironmentVariables</key><dict><key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string></dict>'
    case "$kind" in
      keepalive) printf '%s\n' '  <key>KeepAlive</key><true/>' ;;
      daily) printf '%s\n' '  <key>StartCalendarInterval</key><dict><key>Hour</key><integer>1</integer><key>Minute</key><integer>5</integer></dict>' ;;
      *) printf '  <key>StartInterval</key><integer>%s</integer>\n' "$kind" ;;
    esac
    # bloom-now also runs when the Sandbox agent's status.json changes (WatchPaths: launchd does the watching, nothing of ours runs)
    if [ "$job" = now ] && [ -n "$WATCH" ]; then printf '  <key>WatchPaths</key><array><string>%s</string></array>\n' "$WATCH"; fi
    printf '%s\n' '  <key>RunAtLoad</key><true/>' \
      '  <key>ProcessType</key><string>Background</string>' \
      "  <key>StandardOutPath</key><string>$APP/logs/$job.log</string>" \
      "  <key>StandardErrorPath</key><string>$APP/logs/$job.log</string>" \
      '</dict></plist>'
  } > "$f"
  unload "$PREFIX.$job"
  # launchd may not have finished the bootout yet ("Bootstrap failed: 5: Input/output error"): retry up to 5 times, 1 s apart.
  n=0
  until launchctl bootstrap "gui/$UID_NUM" "$f"; do
    n=$((n + 1))
    [ "$n" -lt 5 ] || die "could not load $PREFIX.$job"
    sleep 1
  done
}

# The Sandbox agent's status.json, when the add-on is installed; empty otherwise (the job then runs on its interval only).
WATCH=$("$PY" "$BIN/bloom-now.py" --watch-path 2>/dev/null) || WATCH=""
plist power keepalive bloom-power-log.py
plist archive 900 bloom-archive.py
plist ship 60 bloom-ship.py
plist manifest daily bloom-manifest.py daily
plist find 600 bloom-find.py
plist now 60 bloom-now.py
plist update 3600 bloom-update.py
if [ "$MODELS_SHARE" = 1 ]; then
  plist share 30 bloom-share.py
else
  # turned off: undo our Autopilot pause / downloads switch-off and hold once, only if the job was installed
  [ -f "$AGENTS/$PREFIX.share.plist" ] && "$PY" "$BIN/bloom_models_share.py" --wind-down >/dev/null 2>&1 || true
  unload "$PREFIX.share"; rm -f "$AGENTS/$PREFIX.share.plist"
fi
if [ "$EARNINGS" = 1 ]; then
  plist earnings 300 bloom-earnings-archive.py
else
  unload "$PREFIX.earnings"; rm -f "$AGENTS/$PREFIX.earnings.plist"
fi

# Optional BloomGauge: never needed. Offered only when the app is found, or asked once on a keyboard; the answer is stored beside the pairing.
if [ -z "$BG" ]; then
  BG_APP=""
  for _a in /Applications/BloomGauge*.app "$HOME/Applications"/BloomGauge*.app; do [ -d "$_a" ] && BG_APP=$_a && break; done
  if [ -n "$BG_APP" ]; then
    ask BG "BloomGauge found. Use it with the ledger? Optional, press Enter to skip [y/N]:"
    case "$BG" in y|Y|yes) BG=yes ;; *) BG=no ;; esac
  else
    BG=no
  fi
fi
"$PY" - "$DBK/ledger.json" "$BG" <<'PYEOF'
import json, os, sys
p, bg = sys.argv[1], sys.argv[2] == "yes"
try:
    cfg = json.load(open(p))
except (OSError, ValueError):
    cfg = {}
cfg["bloomgauge"] = bg
open(p + ".tmp", "w").write(json.dumps(cfg, indent=2, sort_keys=True) + "\n")
os.replace(p + ".tmp", p)
PYEOF
HAVE_DB=0
for _f in "$DBK"/*; do [ -e "$_f" ] && [ "${_f##*/}" != "ledger.json" ] && HAVE_DB=1; done
if [ "$HAVE_DB" = 0 ]; then
  say "note: no Darkbloom data found in $DBK yet. Run Darkbloom once on this Mac; the ledger only reads what it writes."
fi
say "installed as machine '$MID', shipping to $URL"
"$PY" "$BIN/bloom-doctor.py" || say "some checks above need attention; the lines starting with fix: say what to do. Rerun: $PY \"$BIN/bloom-doctor.py\""
say "done. Power minutes appear on the ledger within a few minutes. Uninstall: rerun with --uninstall"
