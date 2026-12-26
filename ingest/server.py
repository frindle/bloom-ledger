#!/usr/bin/env python3
"""bloom-ledger ingest server (stdlib only). Runs in Docker or directly on a Mac.

  POST /v1/objects   body = one spool object; headers Authorization: Bearer <machine token>, X-Bloom-Kind,
                     X-Bloom-Sha256. 201 stored, 200 already had it, 400/401/413/422 refused.
  GET  /healthz      200 {"ok": true, "objects": n} | 503
  GET  /v1/summary 200 {generated_at, machines: [per-machine day ribbon, last 90 UTC days]}  (metadata only)
  GET  /            the static dashboard page (dashboard.html)
  GET  /v1/tally/monthly?month=YYYY-MM, /v1/tally/months   read-only monthly books tally (see README)
  GET  /v1/invoice/monthly?month=YYYY-MM, /v1/invoice/months   read-only monthly invoice for the resell-tracker
  GET  /v1/withdrawals   read-only list of Darkbloom withdrawal requests found in the balance snapshots
  GET  /v1/earnings/series   daily earnings with a running total and a month roll-up (the home page graph)
  GET  /v1/earnings/machines   daily earnings per Mac, last 90 days, with 7/30/90-day totals (exact vs estimated)
  POST /v1/status/metrics  a Mac's Darkbloom provider /metrics text (machine token); copied to Influx as darkbloom_metrics, not stored
  POST /v1/sandbox/jobs  {records: [...]} finished Darkbloom Sandbox jobs from a Mac's agent.log (machine token); copied to Influx as bloom_sandbox_job, not stored
  POST /v1/status/now   a Mac's latest status snapshot (machine token, latest only); GET lists every Mac's, with its age
  GET  /v1/now/sandbox  each Mac's live Sandbox jobs, slots, mode and age only (small, no DB_LOCK; the pages poll it every ~5 s)
  POST /v1/fleet/control   {machine_id, mode: auto|off} per-Mac automatic model switching (off by default; write-guarded)
  GET  /v1/autopilot/journal?mac=&days=   what Darkbloom's Autopilot changed on each Mac (newest first), with an earnings check per
                           change and a per-Mac summary; GET /autopilot is the page for it
  GET  /v1/fleet/shadow    shadow mode: what automatic switching would have done on each Mac against what it served, per Mac
                           and in total over 24 h, 7 days and since shadow started (estimates; it never switches anything)
  GET  /v1/settings/pins   each Mac's reported settings next to the values the owner pinned, plus "panel": the per-Mac control
                           panel (Screen Sharing links, remote-action switch, queued and last action)
  POST /v1/settings/pins/keep|all|remove   pin a Mac's settings / one setting on every Mac / stop checking one (write-guarded)
  POST /v1/settings/restore   {id, mode: on|off} per-Mac automatic restore of pinned settings (off by default; the Mac must allow it too)
  POST /v1/settings/remote   {id, mode: on|off} per-Mac control panel (off by default; the Mac must allow it too)
  POST /v1/settings/remote/run   {id, name, arg?} queue one action from the table in lib/bloom_actions.py (write-guarded; one per Mac)
  POST /v1/notify    {title<=100, message<=1000, priority?: -1..1} a phone push via Pushover for a Mac's script (machine token;
                     30 an hour per Mac, 429 past it; 503 when Pushover isn't set up in Settings; the body is never logged)
  GET  /v1/settings/pushover, POST /v1/settings/pushover[/clear|/alerts|/test]   write-only Pushover keys (write-guarded)
  GET  /v1/alerts    200 [open alerts]  (machine silent > 30 min, ring snapshot > 12 h, pinned setting changed or not restored)

Background: every 10 min closes every finished UTC day since the last manifest (per machine, hash-chained);
every 5 min evaluates alerts and, when the open set
changes, POSTs it to ALERT_WEBHOOK_URL (optional). Env: BLOOM_DATA (/data), BLOOM_TOKENS
(/run/secrets/bloom_tokens), BLOOM_PORT (8787), ALERT_WEBHOOK_URL.
Logs carry machine ids, counts and statuses only; never a token or a request body."""
import contextlib
import datetime as dt
import json
import sqlite3
import os
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bloom_accounting_index as AX  # noqa: E402
import bloom_accounting_live as LV
import bloom_api_spend as SPD
import bloom_now_store as NOW
import bloom_network as NET
import bloom_shadow as SH
import bloom_autopilot_journal as APJ
import bloom_autopilot_page as APP
import bloom_fans_store as FANS
import bloom_metrics_store as MET
import bloom_sandbox_jobs_store as SJ
import bloom_ssd_store as SSD
import bloom_influx as IFX
import bloom_machine_profiles as MPR
import bloom_settings_pins as SPN
import bloom_remote as RMT
import bloom_accounting_writeoff as WO
import bloom_pairing as PA  # noqa: E402
import bloom_accounting_admin as AA  # noqa: E402
import bloom_accounting_entries as AE  # noqa: E402
import bloom_accounting_page as PG  # noqa: E402
import bloom_accounting_receipts as RC  # noqa: E402
import bloom_accounting_report as RP  # noqa: E402
import bloom_accounting_models as AMD  # noqa: E402
import bloom_accounting_summary as AS  # noqa: E402
import bloom_accounting_tax as AT  # noqa: E402
import bloom_accounting_tally as TL  # noqa: E402
import bloom_invoice as INV  # noqa: E402
import bloom_withdrawals as WD  # noqa: E402
import bloom_earnings_series as ES  # noqa: E402
import bloom_earnings_machines as EM  # noqa: E402
import bloom_accounting_settings_form as SF  # noqa: E402
import bloom_accounting_deprpage as DPG  # noqa: E402
import bloom_accounting_config as ACF  # noqa: E402
import urllib.parse  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402
import bloom_lan as LAN  # noqa: E402
import bloom_migrate as MIG  # noqa: E402
import bloom_auth as AU  # noqa: E402
import bloom_api_keys as AK  # noqa: E402
import bloom_pushover as PO  # noqa: E402
import bloom_sandbox_alerts as SWA  # noqa: E402
import bloom_web as WEB  # noqa: E402
import bloom_status as ST  # noqa: E402
import bloom_integrations as IG  # noqa: E402
import decimal  # noqa: E402
import bloom_doctor as DOC  # noqa: E402
import bloom_alerts as AL  # noqa: E402
import bloom_client_update as CU  # noqa: E402
import bloom_daily_push as DP  # noqa: E402
import bloom_digest as DG  # noqa: E402
import bloom_ingest as I  # noqa: E402
import bloom_ingest_ledger as IL  # noqa: E402
import bloom_ledger as L  # noqa: E402
import bloom_settings as BS  # noqa: E402
import bloom_summary as SM  # noqa: E402

ROOT = Path(os.environ.get("BLOOM_DATA", "/data"))
TOKENS_PATH = os.environ.get("BLOOM_TOKENS", "/run/secrets/bloom_tokens")
LAN_URL = os.environ.get("BLOOM_LEDGER_LAN_URL", "")
PORT = int(os.environ.get("BLOOM_PORT", "8787"))
LISTEN = os.environ.get("BLOOM_LISTEN", "0.0.0.0")
WEBHOOK = os.environ.get("ALERT_WEBHOOK_URL", "")
PUSHOVER_TOKEN = os.environ.get("PUSHOVER_TOKEN", "")
PUSHOVER_USER = os.environ.get("PUSHOVER_USER", "")
# An hour of the UTC day (0-23), not local time: the push reports the previous UTC day.
DAILY_PUSH_HOUR = int(os.environ.get("DAILY_PUSH_HOUR", "9") or 9)
DASHBOARD = Path(__file__).resolve().parent / "dashboard.html"
MACHINES_PATH = os.environ.get("BLOOM_MACHINES", str(ROOT / "machines.json"))
SETTINGS = Path(__file__).resolve().parent / "settings.html"
API_KEYS_PAGE = Path(__file__).resolve().parent / "api-keys.html"
EXPORT_PATHS = ("/v1/tally/monthly", "/v1/tally/months", "/v1/invoice/monthly", "/v1/invoice/months", "/v1/withdrawals")
DB_LOCK = threading.Lock()


class _SnapshotConn(sqlite3.Connection):
    """A read connection whose commit() leaves its one read transaction open. The read code calls the CREATE TABLE IF NOT
    EXISTS helpers, which commit, and that would end the snapshot halfway through a month."""
    def commit(self):
        pass


def ensure_books_tables(db):
    """Create the tables a read-only books build would otherwise create itself (a write a read snapshot cannot do). Hold DB_LOCK."""
    AX.create_schema(db)
    AE.create_entries_table(db)
    ACF.create_settings_table(db)
    SPD.create_table(db)
    MPR.create_table(db)
    db.execute(NOW.SCHEMA)
    SH._ready(db)
    db.commit()


@contextlib.contextmanager
def books_reader(db):
    """A connection of its own for the books exports (tally, invoice, withdrawals) that reads one snapshot without DB_LOCK.
    They take seconds (every month, minute by minute), and on the shared connection they held the lock all that time, so a
    resell-tracker sync made every page and the health check wait behind it. WAL lets this read while the indexer writes.
    A database with no file (nothing to open twice) is read on `db` under the lock, as before."""
    with DB_LOCK:
        path = db.execute("PRAGMA database_list").fetchone()[2]
    if not path:
        with DB_LOCK:
            yield db
        return
    conn = sqlite3.connect(path, timeout=30, factory=_SnapshotConn, isolation_level=None)
    try:
        conn.execute("BEGIN")
        yield conn
    finally:
        conn.close()   # never wrote: closing ends the read transaction


class ResponseCache:
    """Finished GET answers kept for a few seconds, keyed on the full path and query. Any settings-style write bumps `gen` (every answer
    is dropped); a status post bumps `status_gen` (status and live answers only), so the menu-bar view never lags a fresh row.
    A key made under an older generation is never read again, so an answer built across a write is not served after it."""
    TTL = 10.0

    def __init__(self, clock=time.monotonic):
        self._d, self._lock, self._clock = {}, threading.Lock(), clock
        self.gen = self.status_gen = 0

    def get(self, path, status_dep, build):
        key = (path, self.gen, self.status_gen if status_dep else 0)
        t = self._clock()
        with self._lock:
            hit = self._d.get(key)
        if hit is not None and t - hit[0] <= self.TTL:
            return hit[1]
        val = build()
        with self._lock:
            if len(self._d) > 64:
                self._d.clear()
            self._d[key] = (t, val)
        return val

    def bumped(self, path):
        if path == "/v1/status/now":
            self.status_gen += 1
        elif path not in ("/v1/objects", "/v1/status/metrics", "/v1/sandbox/jobs"):   # metrics only go to Influx: nothing a page shows changes
            self.gen += 1


def warm_books(db, stop):
    """Fill the frozen-day store with every closed day, once at start and again just after each UTC midnight, on a read snapshot
    of its own. Nothing waits on it: a request that arrives first builds what it needs the same way and the store keeps it."""
    while not stop.is_set():
        try:
            with DB_LOCK:
                ensure_books_tables(db)
            with books_reader(db) as rdb:
                INV.build_invoice_months(rdb, time.time())
        except Exception as e:   # a warm-up is a convenience; never take the server down
            log("books warm-up failed: %s" % type(e).__name__)
        now = time.time()
        stop.wait(86400 - now % 86400 + 120)


@contextlib.contextmanager
def light_reader(srv):
    """A short-lived read connection of its own that never takes DB_LOCK, for the small polled routes (GET /v1/now/sandbox).
    DB_LOCK is one lock over the shared connection and some routes hold it for many seconds (GET /v1/settings builds its
    whole answer inside it), so a poll that queued on it would be late exactly when the pages are busy. WAL lets this read
    while the shared connection writes. The file path is looked up once (main() does it at start-up, before any request); a
    database with no file is read on the shared connection under the lock."""
    path = getattr(srv, "db_path", None)
    if path is None:
        with DB_LOCK:
            path = srv.db_path = srv.db.execute("PRAGMA database_list").fetchone()[2]
    if not path:
        with DB_LOCK:
            yield srv.db
        return
    conn = sqlite3.connect(path, timeout=5)
    try:
        yield conn
    finally:
        conn.close()


def log(msg):
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}", flush=True)


class Handler(BaseHTTPRequestHandler):
    server_version = "bloom-ledger/1"

    def log_message(self, fmt, *args):  # keep the access log free of headers; status + path only
        log(f"{self.address_string()} {fmt % args}")

    def handle_one_request(self):
        # A client that hangs up before the reply is written (a probe with a short timeout) is not a server
        # error. The access line is already logged; stop quietly instead of printing a traceback each time.
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def snapshot(self, build):
        """build(db) on a read snapshot of its own, never under DB_LOCK (the first call makes the tables a read would create).
        If the snapshot cannot do something the builder needs (a write), that one build runs under the lock on the shared connection."""
        srv = self.server
        if not getattr(srv, "tables_ready", False):
            with DB_LOCK:
                ensure_books_tables(srv.db)
            srv.tables_ready = True
        try:
            with books_reader(srv.db) as rdb:
                return build(rdb)
        except sqlite3.OperationalError:
            with DB_LOCK:
                return build(srv.db)

    def cached(self, build, status_dep=False):
        """Send build() -> (code, content type, body bytes) through the 10 s answer cache of this server."""
        cache = self.server.__dict__.setdefault("resp_cache", ResponseCache())
        code, ctype, data = cache.get(self.path, status_dep, build)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    @staticmethod
    def as_json(obj, code=200):
        return code, "application/json", json.dumps(obj, sort_keys=True).encode()

    def reply(self, code, obj, headers=None):
        data = json.dumps(obj, sort_keys=True).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    key_id = None

    def key_gate(self):
        """Scoped API keys (`Authorization: Bearer blk_...`). True when this request was already answered.
        A key outside its few routes is refused; an unknown or revoked one is a 401. Machine tokens never start with blk_."""
        self.key_id = None
        key = AK.bearer_key(self.headers)
        if key is None:
            return False
        if not AK.in_scope(self.command, self.path):
            self.reply(403, {"error": "this API key cannot be used here"})
            return True
        with DB_LOCK:
            self.key_id = AK.verify(self.server.db, key, time.time())
        if self.key_id is None:
            self.reply(401, {"error": "invalid API key"})
            return True
        return False

    def write_denied(self):
        """None when this request may write; else (status, body). Login when an admin exists (see bloom_auth)."""
        if self.key_id is not None:   # a scoped API key already passed key_gate: no cookies, so no same-origin rule
            return None
        with DB_LOCK:
            return AU.write_denied(self.server.db, self.client_address[0], self.headers,
                                   lambda: LAN.write_guard(self.client_address[0], self.headers))

    def api_keys_post(self, raw):
        """POST /v1/settings/api-keys {label} creates a key (shown once); /revoke {id} revokes one."""
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return (400, {"error": "bad request"})
        with DB_LOCK:
            if self.path.endswith("/revoke"):
                kid = body.get("id")
                if isinstance(kid, bool) or not isinstance(kid, int) or not AK.revoke(self.server.db, kid):
                    return (404, {"error": "not found"})
                return (200, {"ok": True})
            try:
                kid, key = AK.create(self.server.db, body.get("label"))
            except ValueError as e:
                return (400, {"error": str(e)})
        return (201, {"id": kid, "key": key})

    def send_html(self, html, code=200):
        data = WEB.themed(html if isinstance(html, str) else html.decode("utf-8")).encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def get_new(self):
        """Routes added for first-run setup, login, status and static files. True when handled."""
        path = self.path.split("?", 1)[0]
        if path.startswith("/static/"):
            f = WEB.static_file(path[len("/static/"):])
            if f is None:
                self.reply(404, {"error": "not found"})
            else:
                self.send_response(200)
                self.send_header("Content-Type", f[0])
                self.send_header("Content-Length", str(len(f[1])))
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(f[1])
            return True
        if path == "/login":
            self.send_html(WEB.login_page())
            return True
        if path == "/setup":
            with DB_LOCK:
                mode = AU.auth_mode(self.server.db)
                keep = mode == "lan" or AU.has_settings(self.server.db)
            needs = AU.setup_code_needed(LAN.is_private_ip(self.client_address[0]) and LAN.forwarded_ok(self.headers))
            self.send_html(WEB.setup_page(needs_code=needs and mode in ("setup", "lan"), keep_settings=keep))
            return True
        if path == "/status":
            self.send_html(WEB.status_page())
            return True
        if path == "/v1/auth/me":
            with DB_LOCK:
                mode = AU.auth_mode(self.server.db)
                ok = AU.session_ok(self.server.db, self.headers.get("Cookie"))
            self.reply(200, {"mode": mode, "logged_in": ok})
            return True
        if path == "/v1/status":
            now = time.time()
            with DB_LOCK:
                AX.create_schema(self.server.db)
                ids = sorted(set(I.load_tokens(TOKENS_PATH, MACHINES_PATH).values()))
                rate_tz = ACF.effective_settings(self.server.db, "9999-12-31")["values"]["local_timezone"]
                data = ST.build(self.server.db, ROOT, now, ids, self.server_version, AU.auth_mode(self.server.db), ACF.ACCOUNTING_TZ,
                                MIG.export_api_enabled(self.server.db), rate_timezone=rate_tz)
            self.reply(200, data)
            return True
        if path == "/v1/client/manifest" or path.startswith("/v1/client/files/"):
            mid = I.token_machine(self.headers, I.load_tokens(TOKENS_PATH, MACHINES_PATH))   # the header only, never the URL
            if mid is None:
                self.reply(401, {"error": "unknown token"})
            elif path == "/v1/client/manifest":
                self.reply(200, CU.manifest())
            else:
                data = CU.file_bytes(urllib.parse.unquote(path[len("/v1/client/files/"):]))
                if data is None:
                    self.reply(404, {"error": "not found"})
                else:
                    self.send_bytes("application/octet-stream", data)
            return True
        if path == "/v1/whoami":
            auth = self.headers.get("Authorization", "")
            tokens = I.load_tokens(TOKENS_PATH, MACHINES_PATH)
            import hashlib
            mid = tokens.get(hashlib.sha256(auth[7:].strip().encode()).hexdigest()) if auth.startswith("Bearer ") else None
            if mid:
                self.reply(200, {"machine_id": mid, "ok": True})
            else:
                self.reply(401, {"error": "unknown token", "ok": False})
            return True
        return False

    def post_new(self):
        """POST /v1/auth/*. True when handled."""
        if not self.path.startswith("/v1/auth/"):
            return False
        try:
            n = int(self.headers.get("Content-Length") or "-1")
        except ValueError:
            n = -1
        if n < 0 or n > 4096:
            self.reply(411 if n < 0 else 413, {"error": "bad length"})
            self.close_connection = True
            return True
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            self.reply(400, {"error": "bad request"})
            return True
        if not LAN.same_origin(self.headers):
            self.reply(403, {"error": "cross-origin request blocked"})
            return True
        ip = self.client_address[0]
        db = self.server.db
        if self.path == "/v1/auth/login":
            with DB_LOCK:
                if AU.locked(ip):
                    self.reply(429, {"error": "Too many wrong passwords. Wait a minute, then try again."})
                elif AU.has_admin(db) and AU.check_login(db, ip, body.get("username"), body.get("password")):
                    tok = AU.new_session(db)
                    self.reply(200, {"ok": True}, {"Set-Cookie": AU.cookie_header(tok, self.secure())})
                else:
                    self.reply(401, {"error": "Wrong username or password."})
        elif self.path == "/v1/auth/logout":
            with DB_LOCK:
                AU.end_session(db, self.headers.get("Cookie"))
            self.reply(200, {"ok": True}, {"Set-Cookie": AU.cookie_header("", self.secure(), clear=True)})
        elif self.path == "/v1/auth/setup":
            self.reply(*self.do_setup(body))
        else:
            self.reply(404, {"error": "not found"})
        return True

    def do_setup(self, body):
        db = self.server.db
        with DB_LOCK:
            if AU.has_admin(db):
                return (409, {"error": "Setup is already done. Log in instead."})
            local = LAN.is_private_ip(self.client_address[0]) and LAN.forwarded_ok(self.headers)
            if AU.setup_code_needed(local):
                if AU.locked(self.client_address[0]):
                    return (429, {"error": "Too many wrong codes or passwords. Wait a minute, then try again."})
                if not AU.setup_code_ok(ROOT, body.get("setup_code")):
                    AU.note_fail(self.client_address[0])
                    return (403, {"error": "That setup code is not right. It is printed in the server log."})
            # An install that already has history (migrated, or any time zone / price on record) keeps it: a change made here
            # applies from today, and only rewrites the past when the user ticks "apply to past days too".
            keep = AU.auth_mode(db) == "lan" or AU.has_settings(db)
            retro = bool(body.get("retroactive")) and keep
            since = "1970-01-01" if (retro or not keep) else ACF.utc_today()
            tz = str(body.get("timezone") or ("" if keep else "UTC")).strip() or None
            if tz is not None:
                try:
                    ZoneInfo(tz)
                except Exception:
                    return (400, {"error": "Unknown time zone. Use a name like America/Chicago or UTC."})
                if keep and tz == ACF.effective_settings(db, "9999-12-31")["values"]["local_timezone"]:
                    tz = None
            rate = None
            raw = str(body.get("rate") or "").strip().lstrip("$")
            if raw:
                try:
                    rate = decimal.Decimal(raw)
                    if not (0 <= rate <= 10):
                        raise ValueError
                except (decimal.InvalidOperation, ValueError):
                    return (400, {"error": "The electricity price should be a number like 0.15 (dollars per kWh)."})
            try:
                AU.create_admin(db, body.get("username"), body.get("password"))
            except ValueError as e:
                return (400, {"error": str(e)})
            now = int(time.time())
            if tz is not None:
                ACF.set_setting(db, "local_timezone", tz, since, now)
            if rate is not None:
                sched = [{"months": list(range(1, 13)), "periods": [{"start": "00:00", "end": "24:00", "rate": str(rate)}]}]
                ACF.set_setting(db, "rate_schedule", sched, since, now)
                if not keep:
                    for k in ("rate_adder_usd_per_kwh", "universal_charge_usd_per_kwh", "county_fee_pct"):
                        ACF.set_setting(db, k, 0, since, now)
            if body.get("bloomgauge"):
                IG.set_bloomgauge(db, True)
            tok = AU.new_session(db)
        AU.rotate_setup_code(ROOT)
        AU.clear_fails(self.client_address[0])
        log("setup finished: admin created")
        return (200, {"ok": True}, {"Set-Cookie": AU.cookie_header(tok, self.secure())})

    def secure(self):
        return self.headers.get("X-Forwarded-Proto", "").lower() == "https"

    def send_bytes(self, ctype, data):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.key_gate():
            return
        if self.path.split("?", 1)[0] in EXPORT_PATHS:
            with DB_LOCK:
                on = MIG.export_api_enabled(self.server.db)
            if not on:
                self.reply(404, {"error": "not found"})
                return
        if self.get_new():
            return
        if self.path == "/healthz":
            with DB_LOCK:
                self.reply(*I.healthz(ROOT, self.server.db))
        elif self.path == "/v1/accounting/entries":
            with DB_LOCK:
                self.reply(200, {"entries": AE.current_entries(self.server.db)})
        elif self.path.split("?", 1)[0] == "/v1/accounting/summary":
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            period = (q.get("period") or ["month"])[0]
            machine = (q.get("machine") or [None])[0] or None
            today = (q.get("today") or [ACF.utc_today()])[0]
            with DB_LOCK:   # only the table setup; the tally runs on a read snapshot of its own, so ingest never waits behind it
                ensure_books_tables(self.server.db)
            try:
                with books_reader(self.server.db) as rdb:
                    body = AS.build(rdb, today, period, machine)
                self.reply(200, body)
            except ValueError:
                self.reply(400, {"error": "bad period or date"})
        elif self.path.split("?", 1)[0] == "/v1/accounting/models":
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            period = (q.get("period") or ["month"])[0]
            machine = (q.get("machine") or [None])[0] or None
            today = (q.get("today") or [ACF.utc_today()])[0]
            with DB_LOCK:
                ensure_books_tables(self.server.db)
            try:
                with books_reader(self.server.db) as rdb:   # a 30 day join of earnings and minutes: off the shared lock
                    self.reply(200, AMD.build(rdb, today, period, machine))
            except ValueError:
                self.reply(400, {"error": "bad period or date"})
        elif self.path.split("?", 1)[0] == "/v1/accounting/day":
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            date = (q.get("date") or [""])[0]
            machine = (q.get("machine") or [None])[0] or None
            try:
                dt.date.fromisoformat(date)
            except ValueError:
                self.reply(400, {"error": "date must be YYYY-MM-DD"})
                return
            with DB_LOCK:
                AX.create_schema(self.server.db)
                settings = ACF.effective_settings(self.server.db, date)["values"]
                self.reply(200, RP.day_detail(self.server.db, ACF.ACCOUNTING_TZ, date, machine, settings))
        elif self.path == "/v1/summary":
            with DB_LOCK:
                self.reply(200, SM.summary(self.server.db, ROOT, time.time()))
        elif self.path.split("?", 1)[0] in ("/tax", "/tax/packet", "/v1/accounting/tax"):
            with DB_LOCK:
                AX.create_schema(self.server.db)
                code, ctype, data = AT.tax_response(self.server.db, self.path)
            if ctype.startswith("text/html"):
                data = WEB.themed(data.decode("utf-8")).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif self.path.split("?", 1)[0] in ("/v1/tally/monthly", "/v1/tally/months"):
            with DB_LOCK:
                ensure_books_tables(self.server.db)
            with books_reader(self.server.db) as rdb:
                code, ctype, data = TL.tally_response(rdb, self.path, time.time())
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        elif self.path.split("?", 1)[0] in ("/v1/invoice/monthly", "/v1/invoice/months"):
            with DB_LOCK:
                ensure_books_tables(self.server.db)
            with books_reader(self.server.db) as rdb:
                code, ctype, data = INV.invoice_response(rdb, self.path, time.time())
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        elif self.path.split("?", 1)[0] == "/v1/withdrawals":
            with DB_LOCK:
                ensure_books_tables(self.server.db)
            with books_reader(self.server.db) as rdb:
                code, ctype, data = WD.withdrawals_response(rdb, self.path, time.time())
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        elif self.path.split("?", 1)[0] == "/v1/earnings/series":
            self.cached(lambda: self.snapshot(lambda db: ES.series_response(db, self.path)))
        elif self.path.split("?", 1)[0] == "/v1/earnings/machines":
            self.cached(lambda: self.snapshot(lambda db: EM.machines_response(db, self.path)))
        elif self.path in ("/", "/index.html", "/log"):
            self.send_html(DASHBOARD.read_bytes() if self.path == "/log" else PG.render_page())
        elif self.path == "/v1/alerts":
            self.cached(lambda: self.snapshot(lambda db: self.as_json(AL.evaluate_alerts(db, time.time()))))
        elif self.path == "/v1/live":
            def build_live():
                now = time.time()
                mac = self.snapshot(lambda db: LV.mac_view(db, now))
                return self.as_json(LV.live(ROOT, mac, now))
            self.cached(build_live, status_dep=True)
        elif self.path.split("?", 1)[0] == "/v1/ssd":
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            try:
                days = int((q.get("days") or ["30"])[0])
            except ValueError:
                days = 30
            with DB_LOCK:
                ids = sorted(set(I.load_tokens(TOKENS_PATH, MACHINES_PATH).values()))
                self.reply(200, SSD.view(self.server.db, ids, time.time(), days))
        elif self.path == "/v1/now/sandbox":
            ids = sorted(set(I.load_tokens(TOKENS_PATH, MACHINES_PATH).values()))
            try:
                with light_reader(self.server) as rdb:
                    body = NOW.sandbox_light(rdb, time.time(), ids)
            except sqlite3.Error:   # locked or unreadable: say so (the pages ignore a non-200), never answer with blank figures
                self.reply(503, {"error": "sandbox figures unavailable"})
                return
            self.reply(200, body)
        elif self.path == "/v1/status/now":
            def build_status():
                ids = sorted(set(I.load_tokens(TOKENS_PATH, MACHINES_PATH).values()))
                now = time.time()
                today = ACF.utc_today()
                return self.snapshot(lambda db: self.as_json(NOW.view(db, now, ids, MPR.list_profiles(db), today,
                                                                      ACF.effective_settings(db, today)["values"])))
            self.cached(build_status, status_dep=True)
        elif self.path.split("?", 1)[0] == "/v1/autopilot/journal":
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            try:
                days = int((q.get("days") or ["30"])[0])
                if not 1 <= days <= 400:
                    raise ValueError
            except ValueError:
                self.reply(400, {"error": "days must be 1 to 400"})
                return
            mac = (q.get("mac") or [None])[0]
            with DB_LOCK:
                ids = sorted(set(I.load_tokens(TOKENS_PATH, MACHINES_PATH).values()))
                if mac is not None and mac not in ids:
                    self.reply(404, {"error": "unknown machine"})
                    return
                AX.create_schema(self.server.db)
                APJ.ready(self.server.db)
                self.server.db.commit()
                names = MPR.names(self.server.db)
            with books_reader(self.server.db) as rdb:   # the earnings reads can take seconds: not under DB_LOCK
                out = APJ.view(rdb, time.time(), ids, names, mac, days)
            self.reply(200, out)
        elif self.path == "/autopilot":
            self.send_html(APP.page())
        elif self.path == "/v1/fleet/shadow":
            def build_shadow():
                ids = sorted(set(I.load_tokens(TOKENS_PATH, MACHINES_PATH).values()))
                return self.snapshot(lambda db: self.as_json(SH.summary(db, time.time(), ids, MPR.names(db))))
            self.cached(build_shadow)
        elif self.path == "/v1/settings/pins":
            with DB_LOCK:
                ids = sorted(set(I.load_tokens(TOKENS_PATH, MACHINES_PATH).values()))
                out = SPN.view(self.server.db, time.time(), ids, MPR.names(self.server.db))
                out["panel"] = RMT.view(self.server.db, time.time(), ids, MPR.names(self.server.db), MPR.reach_settings(self.server.db))
                self.reply(200, out)
        elif self.path == "/v1/settings/darkbloom-key":
            self.reply(200, LV.key_status(ROOT))
        elif self.path == "/settings/accounting":
            self.send_html(SF.settings_form_page())
        elif self.path == "/settings/depreciation":
            self.send_html(DPG.page())
        elif self.path.split("?", 1)[0] == "/v1/accounting/usage":
            try:
                year = int(urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("year", [ACF.utc_today()[:4]])[0])
                if not 2000 <= year <= 2100:
                    raise ValueError
            except ValueError:
                self.reply(400, {"error": "bad request"})
                return
            import bloom_accounting_localwork as LWK
            with DB_LOCK:
                AX.create_schema(self.server.db)
                self.reply(200, LWK.usage_data(self.server.db, year, ACF.effective_settings(self.server.db, "%d-12-31" % year)["values"],
                                               MPR.names(self.server.db)))
        elif self.path == "/v1/accounting/depreciation":
            import bloom_machine_profiles as MP
            with DB_LOCK:
                self.reply(200, DPG.depreciation_data(self.server.db, MP.list_profiles(self.server.db)))
        elif self.path == "/v1/hello":
            self.reply(200, {"service": "bloom-ledger", "server_id": PA.server_id(ROOT), "client_version": PA.client_version()})
        elif self.path == "/install.sh":
            script = PA.install_script(self.headers.get("Host"), lan_url=LAN_URL)
            if script is None:
                self.reply(400, {"error": "bad Host header"})
            else:
                self.send_bytes("text/x-shellscript; charset=utf-8", script.encode())
        elif self.path == "/client.tar.gz":
            self.send_bytes("application/gzip", PA.client_bundle())
        elif self.path == "/settings":
            self.send_html(SETTINGS.read_bytes())
        elif self.path == "/settings/api-keys":
            self.send_html(API_KEYS_PAGE.read_bytes())
        elif self.path == "/v1/settings/api-keys":
            with DB_LOCK:
                self.reply(200, {"keys": AK.list_keys(self.server.db)})
        elif self.path == "/v1/settings/pushover":
            self.reply(200, PO.status(ROOT, PUSHOVER_TOKEN, PUSHOVER_USER))
        elif self.path == "/v1/settings":
            with DB_LOCK:
                now = time.time()
                ids = sorted(set(I.load_tokens(TOKENS_PATH, MACHINES_PATH).values()))
                data = {
                    "machines": BS.machine_rows(self.server.db, ROOT, now, ids),
                    "health": BS.ledger_health(self.server.db, ROOT, now, self.server_version),
                    "darkbloom_key": LV.key_status(ROOT),
                    "lan_url": PA.ledger_base(self.headers.get("Host"), LAN_URL),
                    "pushover": PO.status(ROOT, PUSHOVER_TOKEN, PUSHOVER_USER),
                    "write_off": WO.rules(ACF.effective_settings(self.server.db, ACF.utc_today())["values"]),
                }
                self.reply(200, data)
        elif RC.entry_id_from_path(self.path):
            with DB_LOCK:
                code, ctype, data = RC.receipt_get(self.server.db, ROOT, RC.entry_id_from_path(self.path))
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            self.reply(404, {"error": "not found"})

    def do_POST(self):
        try:
            self.do_POST_inner()
        finally:   # after the write, so no answer built before it is served again
            self.server.__dict__.setdefault("resp_cache", ResponseCache()).bumped(self.path.split("?", 1)[0])

    def do_POST_inner(self):
        if self.key_gate():
            return
        if self.post_new():
            return
        if self.path == "/v1/pair":
            # curl on the new Mac sends no Origin, so this is LAN-only without the same-origin rule; the code is the secret.
            if not LAN.is_private_ip(self.client_address[0]) or not LAN.forwarded_ok(self.headers):
                self.reply(403, {"error": "local network only"})
                return
            try:
                n = int(self.headers.get("Content-Length") or "-1")
            except ValueError:
                n = -1
            if n < 0 or n > 1024:
                self.reply(413 if n > 1024 else 411, {"error": "bad length"})
                self.close_connection = True
                return
            self.reply(*PA.redeem(self.rfile.read(n), time.time(), PA.server_id(ROOT)))
            return
        if self.path == "/v1/objects":
            try:
                n = int(self.headers.get("Content-Length") or "-1")
            except ValueError:
                n = -1
            if n < 0:
                self.reply(411, {"error": "length required"})
                return
            if n > I.MAX_BYTES:
                self.reply(413, {"error": "too large"})
                self.close_connection = True
                return
            body = self.rfile.read(n)
            tokens = I.load_tokens(TOKENS_PATH, MACHINES_PATH)
            with DB_LOCK:
                code, obj = I.handle_post(self.headers, body, tokens, ROOT, self.server.db, time.time())
            self.reply(code, obj)
        elif self.path == "/v1/notify":
            try:
                n = int(self.headers.get("Content-Length") or "-1")
            except ValueError:
                n = -1
            if n < 0 or n > 4096:
                self.reply(413 if n > 4096 else 411, {"error": "bad length"})
                self.close_connection = True
                return
            body = self.rfile.read(n)
            mid = I.token_machine(self.headers, I.load_tokens(TOKENS_PATH, MACHINES_PATH))
            if mid is None:
                self.reply(401, {"error": "unknown token"})
                return
            with DB_LOCK:
                name = MPR.names(self.server.db).get(mid)
            code, obj = PO.notify_post(ROOT, mid, name, body, PUSHOVER_TOKEN, PUSHOVER_USER)
            log(f"notify {mid} {code}" + ("" if code == 200 else " failed"))   # never the title or message; "failed" for the error digest
            self.reply(code, obj)
        elif self.path == "/v1/status/now":
            try:
                n = int(self.headers.get("Content-Length") or "-1")
            except ValueError:
                n = -1
            if n < 0:
                self.reply(411, {"error": "length required"})
                return
            if n > NOW.MAX_BODY:
                self.reply(413, {"error": "too large"})
                self.close_connection = True
                return
            body = self.rfile.read(n)
            mid = I.token_machine(self.headers, I.load_tokens(TOKENS_PATH, MACHINES_PATH))
            if mid is None:
                self.reply(401, {"error": "unknown token"})
                return
            with DB_LOCK:
                code, obj = NOW.post(self.server.db, mid, body, time.time())
                if code == 200:
                    try:
                        IFX.queue_status(self.server.db, mid, int(time.time()))
                    except Exception as e:  # noqa: BLE001 - the optional Influx copy must never fail a status post
                        log(f"influx status point skipped {type(e).__name__}")
                    try:   # the SSD write counter rides on the status post; a bad or missing part never fails it
                        ssd = json.loads(body).get("ssd")
                        t = time.time()
                        added = SSD.record(self.server.db, mid, ssd, t)
                        if IFX.config() is not None and self.server.db.execute(
                                "SELECT 1 FROM ssd_samples WHERE machine_id = ? AND sampled_at = ?", (mid, t)).fetchone():
                            IFX.mark(self.server.db, "ssd", mid, int(t), int(t))
                        if added is not None:
                            IFX.queue_line(self.server.db, SSD.influx_line(mid, added, ssd["bytes_written"], int(t), IFX.tag_name(self.server.db, mid), SSD.clean(ssd, t)))
                    except Exception as e:  # noqa: BLE001
                        log(f"ssd sample skipped {type(e).__name__}")
                    try:   # the fan speeds ride on the status post too; a bad or missing part never fails it
                        t = time.time()
                        got = FANS.record(self.server.db, mid, json.loads(body).get("fans"), t)
                        if got:
                            IFX.queue_lines(self.server.db, FANS.influx_lines(IFX.tag_name(self.server.db, mid), got, int(t)))
                    except Exception as e:  # noqa: BLE001
                        log(f"fan sample skipped {type(e).__name__}")
            self.reply(code, obj)
        elif self.path == "/v1/status/metrics":
            try:
                n = int(self.headers.get("Content-Length") or "-1")
            except ValueError:
                n = -1
            if n < 0:
                self.reply(411, {"error": "length required"})
                return
            if n > MET.MAX_BODY:
                self.reply(413, {"error": "too large"})
                self.close_connection = True
                return
            body = self.rfile.read(n)
            mid = I.token_machine(self.headers, I.load_tokens(TOKENS_PATH, MACHINES_PATH))
            if mid is None:
                self.reply(401, {"error": "unknown token"})
                return
            with DB_LOCK:
                code, obj = MET.record(self.server.db, mid, body, time.time(), log)
            self.reply(code, obj)
        elif self.path == "/v1/sandbox/jobs":
            try:
                n = int(self.headers.get("Content-Length") or "-1")
            except ValueError:
                n = -1
            if n < 0:
                self.reply(411, {"error": "length required"})
                return
            if n > SJ.MAX_BODY:
                self.reply(413, {"error": "too large"})
                self.close_connection = True
                return
            body = self.rfile.read(n)
            mid = I.token_machine(self.headers, I.load_tokens(TOKENS_PATH, MACHINES_PATH))
            if mid is None:
                self.reply(401, {"error": "unknown token"})
                return
            with DB_LOCK:
                code, obj = SJ.record(self.server.db, mid, body, time.time(), log)
            self.reply(code, obj)
        elif self.path == "/v1/client/report":
            try:
                n = int(self.headers.get("Content-Length") or "-1")
            except ValueError:
                n = -1
            if n < 0 or n > CU.MAX_BODY:
                self.reply(413 if n > CU.MAX_BODY else 411, {"error": "bad length"})
                self.close_connection = True
                return
            body = self.rfile.read(n)
            mid = I.token_machine(self.headers, I.load_tokens(TOKENS_PATH, MACHINES_PATH))
            if mid is None:
                self.reply(401, {"error": "unknown token"})
                return
            with DB_LOCK:
                code, obj = CU.report(self.server.db, mid, body, time.time())
            self.reply(code, obj)
        elif self.path == "/v1/fleet/control":
            denied = self.write_denied()
            if denied:
                self.reply(*denied)
                return
            try:
                n = int(self.headers.get("Content-Length") or "-1")
            except ValueError:
                n = -1
            if n < 0 or n > 4096:
                self.reply(411 if n < 0 else 413, {"error": "length required" if n < 0 else "too large"})
                self.close_connection = n > 4096
                return
            body = self.rfile.read(n)
            import bloom_fleet_control as FC
            with DB_LOCK:
                self.reply(*FC.post(self.server.db, body, set(I.load_tokens(TOKENS_PATH, MACHINES_PATH).values()), time.time()))
        elif self.path.startswith("/v1/settings/"):
            denied = self.write_denied()
            if denied:
                self.reply(*denied)
                return
            try:
                n = int(self.headers.get("Content-Length") or "-1")
            except ValueError:
                n = -1
            if n < 0:
                self.reply(411, {"error": "length required"})
                return
            if n > 4096:
                self.reply(413, {"error": "too large"})
                self.close_connection = True
                return
            body = self.rfile.read(n)
            if self.path == "/v1/settings/darkbloom-key":
                self.reply(*LV.key_post(ROOT, body, time.time()))
                return
            if self.path in ("/v1/settings/pushover", "/v1/settings/pushover/clear", "/v1/settings/pushover/alerts",
                             "/v1/settings/pushover/test"):
                self.reply(*PO.settings_post(ROOT, self.path, body, PUSHOVER_TOKEN, PUSHOVER_USER))
                return
            if self.path in ("/v1/settings/api-keys", "/v1/settings/api-keys/revoke"):
                self.reply(*self.api_keys_post(body))
                return
            if self.path in ("/v1/settings/pins/keep", "/v1/settings/pins/all", "/v1/settings/pins/remove", "/v1/settings/restore"):
                with DB_LOCK:
                    ids = set(I.load_tokens(TOKENS_PATH, MACHINES_PATH).values())
                    self.reply(*SPN.post(self.path, body, self.server.db, ids, time.time()))
                return
            if self.path in ("/v1/settings/remote", "/v1/settings/remote/run"):
                with DB_LOCK:
                    ids = set(I.load_tokens(TOKENS_PATH, MACHINES_PATH).values())
                    self.reply(*RMT.post(self.path, body, self.server.db, ids, time.time()))
                return
            import bloom_machine_profiles as MP
            dbkey = PA.requested_key(self.path, body)
            if dbkey is not None and not LV.valid_key(dbkey):
                self.reply(400, {"error": "that doesn't look like a Darkbloom API key"})
                return
            with DB_LOCK:
                if self.path in ("/v1/settings/machines/profile", "/v1/settings/machines/remove"):
                    code, obj = MP.profile_post(self.path, body, self.server.db, MACHINES_PATH, time.time())
                else:
                    code, obj = BS.admin_post(self.path, self.headers, body, MACHINES_PATH, time.time(),
                                              set(I.load_tokens(TOKENS_PATH).values()),
                                              {m for m, p in MP.list_profiles(self.server.db).items() if p["active"]})
            self.reply(code, PA.after_machine_change(self.path, code, obj, body, dbkey, ROOT, time.time()))
        elif self.path.startswith("/v1/accounting/"):
            denied = self.write_denied()
            if denied:
                self.reply(*denied)
                return
            try:
                n = int(self.headers.get("Content-Length") or "-1")
            except ValueError:
                n = -1
            if n < 0:
                self.reply(411, {"error": "length required"})
                return
            rid = RC.entry_id_from_path(self.path)
            if n > (RC.MAX_BYTES if rid else 65536 if self.path == "/v1/accounting/settings" else 4096):  # machine lists pass 4 KB
                self.reply(413, {"error": "too large"})
                self.close_connection = True
                return
            body = self.rfile.read(n)
            with DB_LOCK:
                if rid:
                    code, obj = RC.receipt_post(self.server.db, ROOT, rid, self.headers.get("Content-Type"), body)
                else:
                    code, obj = AA.accounting_post(self.path, self.headers, body, self.server.db, time.time())
            self.reply(code, obj)
        else:
            self.reply(404, {"error": "not found"})


def days_to_close(root, db, today):
    """Closed UTC days that still need a manifest for at least one machine, oldest first."""
    yesterday = (dt.date.fromisoformat(today) - dt.timedelta(days=1)).isoformat()
    starts = []
    for mid in IL.machines(db):
        have = [d for d, m in L.load_manifests(IL.ledger_dir(root, mid)) if m is not None]
        if have:
            starts.append(max(have))
        else:
            first = db.execute("SELECT MIN(day) FROM objects WHERE machine_id = ?", (mid,)).fetchone()[0]
            starts.append((dt.date.fromisoformat(first) - dt.timedelta(days=1)).isoformat())
    if not starts or min(starts) >= yesterday:
        return []
    return L.days_after(min(starts), yesterday)


def daily_push_tick(db):
    """Send yesterday's push if due. DAILY_PUSH_HOUR is an hour of the UTC day, and "yesterday" is the UTC day before."""
    with DB_LOCK:
        return DP.run(ROOT / "daily-push.json", ACF.utc_now(), DAILY_PUSH_HOUR,
                      lambda day, period: AS.build(db, day, period), *PO.resolve(ROOT, PUSHOVER_TOKEN, PUSHOVER_USER),
                      withdrawable=lambda: (TL.balances(db, time.time()) or {}).get("withdrawable_cents"))


def digest_tick(db):
    """Post yesterday's figures to the digest receiver when a pass is due (BLOOM_DIGEST_URL; off when unset)."""
    return DG.run(db, ROOT / "digest-lines.json", ACF.utc_now(), DB_LOCK)


def scheduler(db, stop):
    last_alerts = None
    last_digest = None
    last_spend = 0.0
    while not stop.wait(1):
        now = time.time()
        today = time.strftime("%Y-%m-%d", time.gmtime(now))
        try:
            with DB_LOCK:
                for day in days_to_close(ROOT, db, today):
                    res = IL.manifest_run(ROOT, db, day)
                    log(f"manifest {day} {json.dumps(res, sort_keys=True)}")
                    if "conflict" in res.values():
                        break
                AX.create_schema(db)
            # Not under one long hold: index_new takes DB_LOCK in short turns, so a full rebuild (an INDEX_VERSION bump
            # re-reads every stored object) never stops the pages and /healthz from answering.
            n = AX.index_new(db, ROOT, lock=DB_LOCK, on_change=IFX.marker(db))
            if n:
                log(f"accounting indexed {n} objects")
            with DB_LOCK:
                alerts = AL.evaluate_alerts(db, now)
            if now - last_spend >= SPD.EVERY_S:
                last_spend = now
                res = SPD.ingest(db, ROOT, now, DB_LOCK)   # the HTTP call runs outside the lock; never logs the key
                if res["added"] or res["state"] not in ("ok", "no_key", "no_start"):
                    log(f"api spend {json.dumps(res, sort_keys=True)}")
            keys = sorted(AL.alert_key(a) for a in alerts)
            if keys != last_alerts:
                log(f"alerts {json.dumps(keys)}")
                if WEBHOOK:
                    req = urllib.request.Request(WEBHOOK, data=json.dumps({"alerts": alerts}).encode(),
                                                 headers={"Content-Type": "application/json"}, method="POST")
                    urllib.request.urlopen(req, timeout=15).close()
                PO.push_new_alerts(ROOT, last_alerts, [a for a in alerts if a.get("alert") != SWA.KIND], PUSHOVER_TOKEN, PUSHOVER_USER, log=log)
                last_alerts = keys
            SWA.tick(db, ROOT, now, PUSHOVER_TOKEN, PUSHOVER_USER, log=log, lock=DB_LOCK)   # its own pushes: once per alert/code, repeat, cleared
            sent = daily_push_tick(db)
            if sent:
                log(f"daily push sent for {sent}")
            dg = digest_tick(db)
            if dg and (dg["day"], dg["pass"], dg["status"]) != last_digest:   # a failing pass retries quietly
                last_digest = (dg["day"], dg["pass"], dg["status"])
                log(f"digest lines {json.dumps(dg, sort_keys=True)}")
        except Exception as e:  # noqa: BLE001 - the scheduler must survive; the next tick retries
            log(f"scheduler error {type(e).__name__}: {e}")
        stop.wait(300)


def network_loop(db, stop):
    """Darkbloom's public network numbers for the model advice (bloom_network): fetch whichever feed is due, once a
    minute. Logs only when the outcome changes. BLOOM_NETWORK_FEEDS=0 turns it off."""
    last, wait = None, 5
    while not stop.wait(wait):
        wait = 60
        try:
            res = NET.refresh(db, DB_LOCK)
        except Exception as e:  # noqa: BLE001 - keep the loop alive; the next pass retries
            res = {"refresh": type(e).__name__}
        if not res:
            continue
        bad = {k: v for k, v in res.items() if v != "ok"}
        key = tuple(sorted(bad))
        if key != last:
            log("network numbers " + (json.dumps(bad, sort_keys=True) if bad else "ok"))
            last = key


def influx_loop(db, stop):
    """The optional Influx copy (BLOOM_INFLUX_URL): every minute, send what changed. The first run copies all history,
    a few minutes of it per pass. Logs only when the state changes; never logs the token."""
    last, wait = None, 20
    while not stop.wait(wait):
        try:
            res = IFX.flush(db, DB_LOCK)
        except Exception as e:  # noqa: BLE001 - keep the loop alive; the next pass retries
            res = {"state": "error", "sent": 0, "more": False, "error": type(e).__name__}
        if res is None:
            return
        key = (res["state"], res["error"], res["more"])
        if key != last:
            log(f"influx copy {json.dumps(res, sort_keys=True)}")
            last = key
        wait = 1 if res["more"] else 60


def reset_admin():
    """`server.py reset-admin`: remove the admin account and its sessions so /setup can create a new one."""
    db = I.open_db(ROOT / "index.sqlite")
    AU.create_tables(db)
    db.execute("DELETE FROM bl_admin")
    db.execute("DELETE FROM bl_sessions")
    db.commit()
    print("Admin removed. Open /setup in the browser to create a new one. Setup code: %s" % AU.setup_code(ROOT))


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "doctor":
        sys.exit(DOC.run(ROOT, TOKENS_PATH, MACHINES_PATH, PORT, time.time()))
    if len(sys.argv) > 1 and sys.argv[1] == "reset-admin":
        return reset_admin()
    if len(sys.argv) > 1:
        print("usage: server.py [doctor | reset-admin]   (no argument starts the server)")
        sys.exit(2)
    ROOT.mkdir(parents=True, exist_ok=True)
    why = MIG.legacy_bind_data(ROOT, os.environ.get("BLOOM_LEGACY_DIR", ""))
    if why:
        log(why)
        sys.exit(3)
    db = I.open_db(ROOT / "index.sqlite")
    MIG.run(db, log)
    mode = AU.auth_mode(db)
    if mode == "setup":
        log(f"first run: open http://<this machine>:{PORT}/setup to create the admin login. Setup code: {AU.setup_code(ROOT)}")
    elif mode == "lan":
        log(f"no admin login yet: settings are open to the local network only. Open http://<this machine>:{PORT}/setup to create one. Setup code: {AU.setup_code(ROOT)}")
    if not I.load_tokens(TOKENS_PATH, MACHINES_PATH):
        log("no Macs added yet: add one at /setup or Settings. Data posts are refused until then.")
    stop = threading.Event()
    threading.Thread(target=scheduler, args=(db, stop), daemon=True).start()
    if NET.enabled():
        threading.Thread(target=network_loop, args=(db, stop), daemon=True).start()
    if IFX.config() is not None:
        log("influx copy on: %s" % urllib.parse.urlsplit(IFX.config()["url"]).netloc)
        threading.Thread(target=influx_loop, args=(db, stop), daemon=True).start()
    threading.Thread(target=warm_books, args=(db, stop), daemon=True).start()
    srv = ThreadingHTTPServer((LISTEN, PORT), Handler)
    srv.db = db
    srv.db_path = str(ROOT / "index.sqlite")   # the polled routes read on a connection of their own (light_reader)
    log(f"listening on :{PORT}, data {ROOT}")
    try:
        srv.serve_forever()
    finally:
        stop.set()


if __name__ == "__main__":
    main()
