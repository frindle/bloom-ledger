"""Per-request energy (2026-12-04): the requests sidecar flows upload -> ingest -> request_energy, and matches paid entries.
Fake ids and machines only."""
import hashlib
import json
import sqlite3
import time
from pathlib import Path

import bloom_accounting_index as A
import bloom_doctor as DOC
import bloom_ingest as I
import bloom_power_lib as L

NOW = 1793800000.0
T = 1793700000          # a request ends here
UUID_A = "0a1b2c3d-1111-4222-8333-444455556666"
UUID_B = "0a1b2c3d-9999-4222-8333-444455556666"        # same first 8 hex as UUID_A
HDR = ",".join(L.REQUEST_COLUMNS)


def put(db, root, mid, path, payload, offset=0):
    body = json.dumps({"path": path, "offset": offset, "bytes": len(payload)}, sort_keys=True).encode() + b"\n" + payload.encode()
    sha = hashlib.sha256(body).hexdigest()
    I.store_object(root, mid, "log", sha, body)
    I.index_object(db, mid, "log", sha, len(body), NOW)


def earning(lid, ts, job_id, model="model-a", ctok=50, ptok=7):
    created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
    return json.dumps({"_id": lid, "created_at": created, "amount_micro_usd": 100, "job_id": job_id, "model": model,
                       "prompt_tokens": ptok, "completion_tokens": ctok}) + "\n"


def setup(tmp_path):
    root = tmp_path / "data"
    root.mkdir(parents=True, exist_ok=True)
    db = I.open_db(root / "index.sqlite")
    A.create_schema(db)
    return db, root


def req_row(ref, end, model="model-a", tokens=50, start=None, energy=12.5, flags=""):
    start = end - 10 if start is None else start
    return ",".join(str(x) for x in (ref, model, start, end, tokens, energy, 5.0, 3.0, 20, 1)) + (',"%s"' % flags if flags else ",") + "\n"


_OFFSET = [0]


def store_req(db, root, rows_csv):
    _OFFSET[0] += 1000        # every call is another increment of the same file
    put(db, root, "m1", "power/requests-2026-11.csv", HDR + "\n" + rows_csv, offset=_OFFSET[0])
    A.index_new(db, root)


def own(db, ledger_id, machine):
    db.execute("UPDATE earnings SET owner_machine = ? WHERE ledger_id = ?", (machine, ledger_id))
    db.commit()


def ins(db, lid, ts, job_id, owner, model="model-a", ctok=50):
    db.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, model, job_id, completion_tokens, source_machine, owner_machine)"
               " VALUES (?, ?, 100, 'job', ?, ?, ?, 'up', ?)", (lid, ts, model, job_id, ctok, owner))
    db.commit()


LATE = T + 10 ** 6      # a job entry this late makes every request row of the tests due (given up when still unmatched)


def settle(db):
    """Let the clock pass the one-hour wait of every row, then match: the fallback (rule 2) only runs once a row is due."""
    if not db.execute("SELECT 1 FROM earnings WHERE ledger_id = 'late'").fetchone():
        ins(db, "late", LATE, "99999999-0000-4000-8000-0000000000ff", None, model="model-z", ctok=1)
    return A.match_requests(db, now=LATE + 10 ** 6)


def jobs(db):
    return {(m, r): j for m, r, j in db.execute("SELECT machine_id, ref, job_id FROM request_energy")}


def test_route_and_ddl(tmp_path):
    assert A.route("power/requests-2026-12.csv") == "requests"
    assert A.route("power/requests-2026-12.csv.bak") is None
    db, _ = setup(tmp_path)
    cols = [(r[1], r[2], r[3], r[5]) for r in db.execute("PRAGMA table_info(request_energy)")]
    assert cols == [("machine_id", "TEXT", 1, 1), ("ref", "TEXT", 1, 2), ("model", "TEXT", 0, 0), ("start_ts", "REAL", 1, 3),
                    ("end_ts", "REAL", 1, 0), ("output_tokens", "INTEGER", 0, 0), ("energy_j", "REAL", 0, 0),
                    ("incr_j", "REAL", 0, 0), ("gpu_j", "REAL", 0, 0), ("samples", "INTEGER", 0, 0),
                    ("max_concurrency", "INTEGER", 0, 0), ("flags", "TEXT", 0, 0), ("job_id", "TEXT", 0, 0), ("match_note", "TEXT", 0, 0)]
    assert any(r[1] == "request_energy_end" for r in db.execute("PRAGMA index_list(request_energy)"))
    assert "request_energy" in A.TABLES


def test_csv_round_trip_upload_to_ingest(tmp_path):
    """The sampler's own writer -> the archiver's file list -> the ingest table, then again (idempotent)."""
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "client"))
    import bloom_archive as AR
    home = tmp_path / "home"
    row = {"ref": "0a1b2c3d", "model": "model-a", "start_ts": T - 10.5, "end_ts": T, "output_tokens": 50, "energy_j": 123.456,
           "incr_j": "", "gpu_j": 60.0, "samples": 20, "max_concurrency": 2, "flags": "partial,contended"}
    L.append_request_row(home, row)
    paths = AR.log_paths(home)
    assert any(p.startswith("power/requests-") for p in paths)
    rel = [p for p in paths if p.startswith("power/requests-")][0]
    payload = (home / rel).read_text()
    db, root = setup(tmp_path)
    for _ in range(2):
        put(db, root, "m1", rel, payload)
        A.index_new(db, root)
    got = db.execute("SELECT machine_id, ref, model, start_ts, end_ts, output_tokens, energy_j, incr_j, gpu_j, samples,"
                     " max_concurrency, flags, job_id FROM request_energy").fetchall()
    assert got == [("m1", "0a1b2c3d", "model-a", T - 10.5, float(T), 50, 123.456, None, 60.0, 20, 2, "partial,contended", None)]
    # the same payload at a new offset (a re-sent increment) does not add a row or lose a match
    db.execute("UPDATE request_energy SET job_id = 'x'")
    put(db, root, "m1", rel, payload, offset=5)
    A.index_new(db, root)
    assert db.execute("SELECT COUNT(*), MAX(job_id) FROM request_energy").fetchone() == (1, "x")


def test_prefix_match(tmp_path):
    db, root = setup(tmp_path)
    put(db, root, "m1", "power/requests-2026-11.csv", HDR + "\n" + req_row("0a1b2c3d", T) + req_row("ffffffff", T + 5))
    put(db, root, "m1", "earnings-archive/a.jsonl", earning("L1", T + 20, UUID_A, ctok=1) + earning("L2", T + 30, "00000000-aaaa-bbbb-cccc-dddddddddddd", ctok=999))
    A.index_new(db, root)
    assert jobs(db) == {("m1", "0a1b2c3d"): UUID_A, ("m1", "ffffffff"): None}
    assert db.execute("SELECT prompt_tokens FROM earnings WHERE ledger_id = 'L1'").fetchone() == (7,)


def test_prefix_match_needs_same_owner_and_hour(tmp_path):
    for n, (owner, late) in enumerate((("m2", 20), ("m1", 3700))):    # an entry another Mac earned; an entry an hour late
        sub = tmp_path / str(n)
        sub.mkdir()
        db, root = setup(sub)
        store_req(db, root, req_row("0a1b2c3d", T))
        ins(db, "L1", T + late, UUID_A, owner)
        A.match_requests(db)
        assert jobs(db) == {("m1", "0a1b2c3d"): None}, owner


def test_mac_never_takes_an_entry_another_mac_owns(tmp_path):
    """The archive is account-wide: the uploader says nothing, only owner_machine does. Both paths."""
    db, root = setup(tmp_path)
    side = HDR + "\n" + req_row("0a1b2c3d", T) + req_row("22222222", T + 1000, tokens=50)
    store_req(db, root, side[len(HDR) + 1:])
    ins(db, "L1", T + 20, UUID_A, "m2")                                                         # prefix path
    ins(db, "L2", T + 1010, "bbbbbbbb-0000-4000-8000-000000000002", "m2", ctok=50)               # fallback path
    settle(db)
    assert jobs(db) == {("m1", "0a1b2c3d"): None, ("m1", "22222222"): None}
    # a not yet placed entry (owner NULL) may be taken by prefix, never by the fallback; an entry m1 earned, both
    ins(db, "L3", T + 30, UUID_B, None)
    ins(db, "L4", T + 1020, "cccccccc-0000-4000-8000-000000000003", None, ctok=50)
    settle(db)
    assert jobs(db) == {("m1", "0a1b2c3d"): UUID_B, ("m1", "22222222"): None}
    own(db, "L4", "m1")
    settle(db)
    assert jobs(db)[("m1", "22222222")] == "cccccccc-0000-4000-8000-000000000003"


def test_fallback_match_and_uniqueness(tmp_path):
    db, root = setup(tmp_path)
    side = HDR + "\n" + req_row("11111111", T, tokens=50) + req_row("22222222", T + 1000, tokens=50) + req_row("33333333", T + 2000, tokens=80)
    store_req(db, root, side[len(HDR) + 1:])
    ins(db, "L1", T + 30, "aaaaaaaa-0000-4000-8000-000000000001", "m1", ctok=51)                # one candidate for 1111
    ins(db, "L2", T + 1000 + 10, "bbbbbbbb-0000-4000-8000-000000000002", "m1", ctok=50)           # two candidates for 2222
    ins(db, "L3", T + 1000 + 20, "cccccccc-0000-4000-8000-000000000003", "m1", ctok=52)
    ins(db, "L4", T + 2000 + 90, "dddddddd-0000-4000-8000-000000000004", "m1", ctok=80)           # too late
    ins(db, "L5", T + 2000 + 10, "eeeeeeee-0000-4000-8000-000000000005", "m1", ctok=80, model="model-b")   # wrong model
    settle(db)
    assert jobs(db) == {("m1", "11111111"): "aaaaaaaa-0000-4000-8000-000000000001", ("m1", "22222222"): None, ("m1", "33333333"): None}


def test_fallback_token_window_follows_the_output_rate(tmp_path):
    """output_tokens is the last count seen: the final count is higher by about one second of output. Never lower."""
    db, root = setup(tmp_path)
    # 420 tokens seen over 7 s = 60 tok/s: the ceiling is 420 + 60 + 2 = 482
    for n, (ctok, want) in enumerate(((438, True), (420, True), (482, True), (483, False), (419, False))):
        ref = "%08d" % (n + 1)
        end = T + 10000 * n
        store_req(db, root, req_row(ref, end, tokens=420, start=end - 7))
        ins(db, "L%d" % n, end + 20, "ffff%04d-0000-4000-8000-000000000001" % n, "m1", ctok=ctok)
        settle(db)
        assert (jobs(db)[("m1", ref)] is not None) is want, ctok
    assert A.MATCH_TOKEN_CONST == 2 and A.MATCH_SAMPLE_S == 1.0
    # a slow request has a small allowance: 20 tokens in 10 s = 2 tok/s -> 20 + 2 + 2
    store_req(db, root, req_row("99999999", T + 90000, tokens=20, start=T + 89990))
    ins(db, "L9", T + 90020, "ffffffff-0000-4000-8000-0000000000aa", "m1", ctok=25)
    settle(db)
    assert jobs(db)[("m1", "99999999")] is None
    ins(db, "L10", T + 90021, "ffffffff-0000-4000-8000-0000000000bb", "m1", ctok=24)
    db.execute("DELETE FROM earnings WHERE ledger_id = 'L9'")
    settle(db)
    assert jobs(db)[("m1", "99999999")] == "ffffffff-0000-4000-8000-0000000000bb"


def test_no_double_match(tmp_path):
    db, root = setup(tmp_path)
    # prefix: two rows with one ref prefix and one entry
    put(db, root, "m1", "power/requests-2026-11.csv", HDR + "\n" + req_row("0a1b2c3d", T, start=T - 5) + req_row("0a1b2c3d", T + 1, start=T - 4))
    put(db, root, "m1", "earnings-archive/a.jsonl", earning("L1", T + 20, UUID_A, ctok=1))
    A.index_new(db, root)
    got = [j for (j,) in db.execute("SELECT job_id FROM request_energy WHERE job_id IS NOT NULL")]
    assert got == [UUID_A]          # two rows share the prefix and the one entry: the first row has it
    # a later entry goes to the row still open, never to the row that holds UUID_A
    put(db, root, "m1", "earnings-archive/b.jsonl", earning("L3", T + 25, UUID_B, ctok=1))
    A.index_new(db, root)
    assert sorted(j for (j,) in db.execute("SELECT job_id FROM request_energy WHERE job_id IS NOT NULL")) == [UUID_A, UUID_B]
    assert db.execute("SELECT job_id FROM request_energy WHERE end_ts = ?", (T,)).fetchone() == (UUID_A,)


def test_fallback_entry_that_fits_two_rows_goes_to_neither(tmp_path):
    db, root = setup(tmp_path)
    store_req(db, root, req_row("44444444", T + 100, tokens=60) + req_row("55555555", T + 103, tokens=60))
    ins(db, "L2", T + 120, "fafafafa-0000-4000-8000-000000000009", "m1", ctok=60)
    settle(db)
    assert jobs(db) == {("m1", "44444444"): None, ("m1", "55555555"): None}
    db.execute("UPDATE request_energy SET model = 'model-b' WHERE ref = '55555555'")
    db.commit()
    settle(db)            # a row of another model, or with too few tokens, is no rival
    assert jobs(db) == {("m1", "44444444"): "fafafafa-0000-4000-8000-000000000009", ("m1", "55555555"): None}


def test_match_follows_late_earnings_and_blank_numbers(tmp_path):
    db, root = setup(tmp_path)
    put(db, root, "m1", "power/requests-2026-11.csv", HDR + "\n0a1b2c3d,model-a,%s,%s,,,,,,,\n" % (T - 3, T))
    A.index_new(db, root)
    assert db.execute("SELECT output_tokens, energy_j, flags, job_id FROM request_energy").fetchone() == (None, None, "", None)
    put(db, root, "m1", "earnings-archive/a.jsonl", earning("L1", T + 20, UUID_A))
    A.index_new(db, root)
    assert db.execute("SELECT job_id FROM request_energy").fetchone() == (UUID_A,)


def test_doctor_line_per_mac(tmp_path):
    db, root = setup(tmp_path)
    put(db, root, "m1", "power/requests-2026-11.csv", HDR + "\n" + req_row("0a1b2c3d", int(NOW) - 100) + req_row("12121212", int(NOW) - 90, tokens=50)
        + req_row("old00000", int(NOW) - 3 * 86400))
    put(db, root, "m1", "earnings-archive/a.jsonl", earning("L1", int(NOW) - 80, UUID_A, ctok=1))
    A.index_new(db, root)
    assert A.request_energy_health(db, NOW) == [("m1", 2, 1, "prefix")]
    db.close()
    rows = [r for r in DOC.checks(root, tmp_path / "t", tmp_path / "m.json", 1, NOW) if r[1].startswith("Request energy")]
    assert rows[0] == ("PASS", "Request energy, Mac m1", "2 request rows in the last 24 h, 50% matched to earnings (rule: prefix)", "")
    assert rows[1][:3] == ("INFO", "Request energy given up (7 days)", "no_entry: 1") and len(rows) == 2


def test_doctor_without_table_is_info(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    sqlite3.connect(str(root / "index.sqlite")).close()
    rows = [r for r in DOC.checks(root, tmp_path / "t", tmp_path / "m.json", 1, NOW) if r[1].startswith("Request energy")]
    assert rows and rows[0][0] == "INFO"


def test_two_entries_share_the_prefix_matches_none(tmp_path):
    db, root = setup(tmp_path)
    put(db, root, "m1", "power/requests-2026-11.csv", HDR + "\n" + req_row("0a1b2c3d", T))
    put(db, root, "m1", "earnings-archive/a.jsonl", earning("L1", T + 20, UUID_A, ctok=1) + earning("L2", T + 30, UUID_B, ctok=1))
    A.index_new(db, root)
    assert jobs(db) == {("m1", "0a1b2c3d"): None}


def test_old_schema_gets_prompt_tokens_and_match_note(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    db = I.open_db(root / "index.sqlite")
    db.execute("CREATE TABLE acct_meta (k TEXT PRIMARY KEY, v TEXT)")
    db.execute("INSERT INTO acct_meta VALUES ('index_version', ?)", (A.INDEX_VERSION,))
    db.execute("CREATE TABLE earnings (ledger_id TEXT PRIMARY KEY, ts INTEGER NOT NULL, micro_usd INTEGER NOT NULL,"
               " kind TEXT, model TEXT, job_id TEXT, completion_tokens INTEGER, source_machine TEXT, provider_id TEXT,"
               " provider_key TEXT, owner_machine TEXT, owner_method TEXT)")
    db.execute("INSERT INTO earnings (ledger_id, ts, micro_usd) VALUES ('old', 1, 1)")
    db.execute("CREATE TABLE request_energy (machine_id TEXT NOT NULL, ref TEXT NOT NULL, model TEXT, start_ts REAL NOT NULL,"
               " end_ts REAL NOT NULL, output_tokens INTEGER, energy_j REAL, incr_j REAL, gpu_j REAL, samples INTEGER,"
               " max_concurrency INTEGER, flags TEXT, job_id TEXT, PRIMARY KEY (machine_id, ref, start_ts))")
    db.commit()
    A.create_schema(db)
    assert "prompt_tokens" in [r[1] for r in db.execute("PRAGMA table_info(earnings)")]
    assert "match_note" in [r[1] for r in db.execute("PRAGMA table_info(request_energy)")]
    assert db.execute("SELECT prompt_tokens FROM earnings WHERE ledger_id = 'old'").fetchone() == (None,)
    put(db, root, "m1", "earnings-archive/a.jsonl", earning("L1", T, UUID_A, ptok=9))
    A.index_new(db, root)
    assert db.execute("SELECT ledger_id, prompt_tokens FROM earnings ORDER BY ledger_id").fetchall() == [("L1", 9), ("old", None)]


def test_request_rows_alone_trigger_matching(tmp_path):
    db, root = setup(tmp_path)
    put(db, root, "m1", "earnings-archive/a.jsonl", earning("L1", T + 20, UUID_A))
    A.index_new(db, root)
    put(db, root, "m1", "power/requests-2026-11.csv", HDR + "\n" + req_row("0a1b2c3d", T))
    A.index_new(db, root)                                  # no earnings came in with it
    assert jobs(db) == {("m1", "0a1b2c3d"): UUID_A}


def test_row_is_given_up_once_earnings_an_hour_past_its_end_are_in(tmp_path):
    db, root = setup(tmp_path)
    put(db, root, "m1", "power/requests-2026-11.csv", HDR + "\n" + req_row("0a1b2c3d", T) + req_row("0b0b0b0b", T + 100) + req_row("0c0c0c0c", T + 200))
    put(db, root, "m1", "earnings-archive/a.jsonl", earning("L1", T + 500, "0b0b0b0b-0000-4000-8000-000000000001", ctok=1)
        + earning("L2", T + 501, "0b0b0b0b-0000-4000-8000-000000000002", ctok=1))
    A.index_new(db, root)
    notes = lambda: dict(((r, n) for r, n in db.execute("SELECT ref, match_note FROM request_energy")))
    assert notes() == {"0a1b2c3d": None, "0b0b0b0b": None, "0c0c0c0c": None}          # earnings are not an hour past yet
    put(db, root, "m1", "earnings-archive/b.jsonl", earning("L3", T + 3700, "99999999-0000-4000-8000-000000000003"))
    A.index_new(db, root)
    assert notes() == {"0a1b2c3d": A.GAVE_UP_NONE, "0b0b0b0b": A.GAVE_UP_AMBIGUOUS, "0c0c0c0c": None}   # 0c: end + 1 h not in yet
    # a given-up row is tried again when an entry arrives near it: this one now fits (see the late-entry tests)
    put(db, root, "m1", "earnings-archive/c.jsonl", earning("L4", T + 40, UUID_A, ctok=1))
    A.index_new(db, root)
    assert jobs(db)[("m1", "0a1b2c3d")] == UUID_A
    assert db.execute("SELECT match_note FROM request_energy WHERE ref = '0a1b2c3d'").fetchone() == (None,)
    assert A.match_requests(db) == (0, 0)


def test_only_rows_near_the_new_data_are_looked_at(tmp_path):
    db, root = setup(tmp_path)
    far = T - 30 * 86400
    store_req(db, root, req_row("0a1b2c3d", far) + req_row("0b0b0b0b", T))
    statements = []
    db.set_trace_callback(statements.append)
    put(db, root, "m1", "earnings-archive/a.jsonl", earning("L1", T + 20, "0b0b0b0b-0000-4000-8000-000000000001", ctok=1))
    A.index_new(db, root)
    db.set_trace_callback(None)
    assert jobs(db) == {("m1", "0a1b2c3d"): None, ("m1", "0b0b0b0b"): "0b0b0b0b-0000-4000-8000-000000000001"}
    lookups = [x for x in statements if "e.job_id >=" in x]
    # the far row is due (its hour is long past): looked at once and given up; the near row by its prefix range (last char + 1)
    assert any("'0b0b0b0b'" in x and "'0b0b0b0c'" in x for x in lookups) and any("'0a1b2c3d'" in x for x in lookups)
    assert db.execute("SELECT match_note FROM request_energy WHERE ref = '0a1b2c3d'").fetchone() == (A.GAVE_UP_NONE,)
    statements.clear()
    db.set_trace_callback(statements.append)
    put(db, root, "m1", "earnings-archive/b.jsonl", earning("L2", T + 60, "0c0c0c0c-0000-4000-8000-000000000001", ctok=1))
    A.index_new(db, root)
    db.set_trace_callback(None)
    assert not any("0a1b2c3d" in x for x in statements if "FROM earnings" in x)          # the given-up far row is not retried
    assert not any(" LIKE " in x.upper() for x in statements if "request_energy" in x and "job_id" in x)


def test_prefix_lookup_uses_an_index_range(tmp_path):
    db, root = setup(tmp_path)
    store_req(db, root, req_row("0000000a", T + 5))
    for n in range(30):
        ins(db, "E%d" % n, T + n, "%08x-0000-4000-8000-000000000001" % n, "m1")
    statements = []
    db.set_trace_callback(statements.append)
    A.match_requests(db)
    db.set_trace_callback(None)
    q = [x for x in statements if "e.job_id >=" in x][0]
    assert "INDEXED BY earnings_job" in q, q
    plan = " ".join(str(r[3]) for r in db.execute(
        "EXPLAIN QUERY PLAN SELECT e.job_id FROM earnings e INDEXED BY earnings_job WHERE e.job_id >= ? AND e.job_id < ?"
        " AND e.ts BETWEEN ? AND ? AND (e.owner_machine = ? OR e.owner_machine IS NULL)"
        " AND NOT EXISTS (SELECT 1 FROM request_energy r WHERE r.job_id = e.job_id)", ("0000000a", "0000000b", 0, 1, "m1")))
    assert "SEARCH" in plan and "SCAN" not in plan and "request_energy_job" in plan, plan
    assert jobs(db) == {("m1", "0000000a"): "0000000a-0000-4000-8000-000000000001"}


def test_matching_works_in_chunks_with_pauses(tmp_path, monkeypatch):
    db, root = setup(tmp_path)
    monkeypatch.setattr(A, "MATCH_CHUNK", 2)
    store_req(db, root, "".join(req_row("%08x" % (0xa0000000 + n), T + 10 * n) for n in range(7)))
    for n in range(7):
        ins(db, "E%d" % n, T + 10 * n + 5, "%08x-0000-4000-8000-000000000001" % (0xa0000000 + n), "m1")
    pauses = []
    assert A.match_requests(db, None, lambda: pauses.append(1)) == (7, 0)
    assert len(pauses) == 3 and all(j for j in jobs(db).values())
    # index_new hands its pause to the matcher: with a lock it runs under it, in turns
    import threading
    lock = threading.Lock()
    put(db, root, "m1", "earnings-archive/z.jsonl", earning("LZ", T, "ffffffff-0000-4000-8000-000000000001"))
    assert A.index_new(db, root, lock=lock) >= 1 and not lock.locked()


# ---- round 2: give-up clock, retry of given-up rows, fallback timing, token allowance, doctor count, matching errors

def addrow(db, ref, end, mid="m1", model="model-a", tokens=50):
    """A request row straight into the table (no ingest pass, so the wall clock does not decide anything)."""
    db.execute("INSERT INTO request_energy (machine_id, ref, model, start_ts, end_ts, output_tokens) VALUES (?, ?, ?, ?, ?, ?)",
               (mid, ref, model, end - 10, end, tokens))
    db.commit()


def rowinfo(db):
    return {r: (j, n) for r, j, n in db.execute("SELECT ref, job_id, match_note FROM request_energy")}


def test_p1_entry_more_than_an_hour_late_still_matches(tmp_path):
    db, root = setup(tmp_path)
    store_req(db, root, req_row("0a1b2c3d", T))
    ins(db, "X1", T + 7300, "bbbbbbbb-0000-4000-8000-000000000001", "m1", ctok=1)      # an hour+ later entry is in first
    A.match_requests(db, [(T + 7300, T + 7300)], now=T + 7400)
    assert rowinfo(db)["0a1b2c3d"] == (None, A.GAVE_UP_NONE)
    ins(db, "E1", T + 3, UUID_A, "m1", ctok=1)                                           # its own entry arrives late
    assert A.match_requests(db, [(T + 3, T + 3)], now=T + 7400) == (1, 0)
    assert rowinfo(db)["0a1b2c3d"] == (UUID_A, None)


def test_p2_one_future_dated_entry_does_not_end_every_wait(tmp_path):
    db, root = setup(tmp_path)
    ins(db, "F1", T + 10 * 86400, "dddddddd-0000-4000-8000-000000000009", "m1", ctok=1)       # a job entry from the future
    addrow(db, "0a1b2c3d", T)
    A.match_requests(db, [(T, T)], now=T + 100)                                          # the wall clock is the limit
    assert rowinfo(db)["0a1b2c3d"] == (None, None)
    ins(db, "E2", T + 3, UUID_A, "m1", ctok=1)
    A.match_requests(db, [(T + 3, T + 3)], now=T + 110)
    assert rowinfo(db)["0a1b2c3d"] == (UUID_A, None)
    # a base reward or Sandbox payment never counts as the clock
    db.execute("DELETE FROM earnings WHERE ledger_id = 'F1'")
    db.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, model, job_id) VALUES ('B1', ?, 5, 'base', 'base_reward', 'floor:x')", (T + 9000,))
    addrow(db, "0b0b0b0b", T + 200)
    A.match_requests(db, [(T + 200, T + 200)], now=T + 20000)
    assert rowinfo(db)["0b0b0b0b"] == (None, None)


def test_p3_owner_decided_more_than_an_hour_after_the_entry(tmp_path):
    db, root = setup(tmp_path)
    store_req(db, root, req_row("dddd4444", T, tokens=50))
    ins(db, "E3", T + 3, "99990000-0000-4000-8000-000000000001", None, ctok=51)                  # nobody owns it yet
    A.match_requests(db, [(T + 3, T + 3)], now=T + 4100)
    ins(db, "X3", T + 4000, "88880000-0000-4000-8000-000000000001", None, model="model-z", ctok=1)
    A.match_requests(db, [(T + 4000, T + 4000)], now=T + 4100)
    assert rowinfo(db)["dddd4444"] == (None, A.GAVE_UP_NONE)                                  # an hour on, still no owner: given up
    own(db, "E3", "m1")                                                                      # attribution decided later
    A.match_requests(db, [(T - 86400, T + 86400)], now=T + 4100)
    assert rowinfo(db)["dddd4444"] == ("99990000-0000-4000-8000-000000000001", None)


def test_index_new_retries_rows_around_the_whole_owner_window(tmp_path, monkeypatch):
    db, root = setup(tmp_path)
    seen = []
    monkeypatch.setattr(A, "match_requests", lambda db_, windows, pause=None, now=None: seen.append(windows))
    put(db, root, "m1", "earnings-archive/a.jsonl", earning("L1", T + 20, UUID_A, ctok=1))
    A.index_new(db, root)
    assert seen == [[(T + 20 - 86400, T + 20 + 86400)]]       # the span OWN.attribute re-decides


def test_p4_fallback_does_not_run_before_the_row_would_be_given_up(tmp_path):
    db, root = setup(tmp_path)
    store_req(db, root, req_row("bbbb0001", T, tokens=250, start=T - 6))
    ins(db, "C", T + 30, "cccc0002-0000-4000-8000-000000000001", "m1", ctok=256)         # the entry of a later request
    A.match_requests(db, [(T + 30, T + 30)], now=T + 40)
    assert rowinfo(db)["bbbb0001"] == (None, None)                                        # the fallback did not take it
    store_req(db, root, req_row("cccc0002", T + 29, tokens=250, start=T + 23))
    ins(db, "B", T + 2, "bbbb0001-0000-4000-8000-000000000001", "m1", ctok=256)
    A.match_requests(db, [(T, T + 40)], now=T + 50)
    assert rowinfo(db) == {"bbbb0001": ("bbbb0001-0000-4000-8000-000000000001", None),
                           "cccc0002": ("cccc0002-0000-4000-8000-000000000001", None)}


def test_fallback_runs_on_the_pass_that_gives_up_and_takes_only_an_owned_entry(tmp_path):
    db, root = setup(tmp_path)
    store_req(db, root, req_row("11111111", T, tokens=50))
    ins(db, "E", T + 30, "aaaaaaaa-0000-4000-8000-000000000001", "m1", ctok=51)
    ins(db, "U", T + 31, "bbbbbbbb-0000-4000-8000-000000000002", None, ctok=50)               # unowned: never by the fallback
    assert A.match_requests(db, [(T, T)], now=T + 3000) == (0, 0)                             # not due yet
    assert rowinfo(db)["11111111"] == (None, None)
    assert A.match_requests(db, [(T, T)], now=T + 3700) == (0, 0)                             # newest entry is T+31: still not due
    ins(db, "X", T + 3700, "cccccccc-0000-4000-8000-000000000003", "m1", model="model-z", ctok=1)
    assert A.match_requests(db, [], now=T + 3800) == (0, 1)                                    # due now, outside any window
    assert rowinfo(db)["11111111"] == ("aaaaaaaa-0000-4000-8000-000000000001", None)


def test_unowned_entry_of_the_same_mac_is_never_a_fallback_match(tmp_path):
    db, root = setup(tmp_path)
    store_req(db, root, req_row("11111111", T, tokens=50))
    ins(db, "U", T + 31, "bbbbbbbb-0000-4000-8000-000000000002", None, ctok=50)
    ins(db, "S", T + 32, "cccccccc-0000-4000-8000-000000000003", "m2", ctok=50)
    settle(db)
    assert rowinfo(db)["11111111"] == (None, A.GAVE_UP_NONE)


def test_a_paid_entry_goes_to_one_row_only_by_prefix_and_by_fallback(tmp_path):
    db, root = setup(tmp_path)
    store_req(db, root, req_row("0a1b2c3d", T, tokens=50, start=T - 5) + req_row("0a1b2c3d", T + 400, tokens=50, start=T + 390))
    ins(db, "E", T + 3, UUID_A, "m1", ctok=50)
    settle(db)
    got = sorted(str(j) for (j,) in db.execute("SELECT job_id FROM request_energy"))
    assert got == [UUID_A, "None"]                       # the entry is on one row; the other found nothing
    store_req(db, root, req_row("22222222", T + 5000, tokens=50) + req_row("33333333", T + 5001, tokens=50))
    ins(db, "F", T + 5010, "dddddddd-0000-4000-8000-000000000004", "m1", ctok=50)
    settle(db)
    assert rowinfo(db)["22222222"][0] is None and rowinfo(db)["33333333"][0] is None   # fits both rows: neither takes it
    db.execute("UPDATE request_energy SET model = 'model-b' WHERE ref = '33333333'")
    db.commit()
    settle(db)
    assert rowinfo(db)["22222222"][0] == "dddddddd-0000-4000-8000-000000000004"
    # the same entry is not given to a third row afterwards
    store_req(db, root, req_row("44444444", T + 5002, tokens=50))
    settle(db)
    assert rowinfo(db)["44444444"][0] is None


def test_retry_of_a_given_up_row_that_still_has_no_entry_writes_nothing(tmp_path):
    db, root = setup(tmp_path)
    store_req(db, root, req_row("0a1b2c3d", T))
    settle(db)
    assert rowinfo(db)["0a1b2c3d"] == (None, A.GAVE_UP_NONE)
    before = db.total_changes
    assert A.match_requests(db, [(T, T)], now=LATE + 10 ** 6) == (0, 0)
    assert db.total_changes == before
    ins(db, "A1", T + 5, "0a1b2c3d-0000-4000-8000-000000000001", "m1", ctok=1)
    ins(db, "A2", T + 6, "0a1b2c3d-0000-4000-8000-000000000002", "m1", ctok=1)
    A.match_requests(db, [(T, T)], now=LATE + 10 ** 6)
    assert rowinfo(db)["0a1b2c3d"] == (None, A.GAVE_UP_AMBIGUOUS)         # the reason follows the latest look


def test_token_allowance_is_the_whole_request_rate(tmp_path):
    db, root = setup(tmp_path)
    assert A._token_ceiling(100, T - 20, T) == 100 + 5 + 2           # 5 tok/s over the whole 20 s, one sample interval of slack
    assert A._token_ceiling(100, T - 0.5, T) == 100 + 100 + 2          # a span under 1 s counts as 1 s
    store_req(db, root, req_row("22222222", T + 5000, tokens=100, start=T + 4980))
    ins(db, "F", T + 5020, "bbbbbbbb-0000-4000-8000-000000000002", "m1", ctok=152)
    settle(db)
    assert jobs(db)[("m1", "22222222")] is None                      # 152 is beyond the allowance


def test_doctor_counts_rows_given_up_in_the_last_7_days_by_reason(tmp_path):
    db, root = setup(tmp_path)
    now = NOW
    store_req(db, root, req_row("0a1b2c3d", int(now) - 86400) + req_row("0b0b0b0b", int(now) - 2 * 86400, tokens=50)
              + req_row("0c0c0c0c", int(now) - 3 * 86400) + req_row("0d0d0d0d", int(now) - 9 * 86400))
    ins(db, "A1", int(now) - 2 * 86400 + 3, "0b0b0b0b-0000-4000-8000-000000000001", "m1", ctok=1)
    ins(db, "A2", int(now) - 2 * 86400 + 4, "0b0b0b0b-0000-4000-8000-000000000002", "m1", ctok=1)
    ins(db, "N", int(now) - 100, "ffffffff-0000-4000-8000-000000000001", "m1", model="model-z", ctok=1)
    A.match_requests(db, None, now=now)
    assert A.request_energy_gave_up(db, now) == {"ambiguous": 1, "no_entry": 2}              # the 9-day-old row is not counted
    db.close()
    lines = [r for r in DOC.checks(root, tmp_path / "t", tmp_path / "m.json", 1, now) if r[1] == "Request energy given up (7 days)"]
    assert len(lines) == 1 and lines[0][0] == "INFO" and lines[0][2] == "ambiguous: 1, no_entry: 2"


def test_a_matching_error_does_not_stop_the_pass(tmp_path, monkeypatch, capsys):
    db, root = setup(tmp_path)
    for exc in (sqlite3.OperationalError("locked"), ValueError("bad"), TypeError("bad"), OverflowError("big"), KeyError("k")):
        def boom(*a, _e=exc, **k):
            raise _e
        monkeypatch.setattr(A, "match_requests", boom)
        sub = tmp_path / type(exc).__name__
        sub.mkdir()
        d2, r2 = setup(sub)
        put(d2, r2, "m1", "earnings-archive/a.jsonl", earning("L1", T + 20, UUID_A, ctok=1))
        assert A.index_new(d2, r2) == 1                      # the pass ends normally, so the alert pass runs after it
        assert type(exc).__name__ in capsys.readouterr().err
        assert d2.execute("SELECT v FROM acct_meta WHERE k = 'sandbox_owners'").fetchone() == ("1",)
    monkeypatch.setattr(A, "match_requests", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("not ours")))
    sub = tmp_path / "other"
    sub.mkdir()
    d3, r3 = setup(sub)
    put(d3, r3, "m1", "earnings-archive/a.jsonl", earning("L1", T + 20, UUID_A, ctok=1))
    import pytest
    with pytest.raises(RuntimeError):                       # only the expected kinds are swallowed
        A.index_new(d3, r3)


def test_old_database_gets_the_given_up_index(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    db = I.open_db(root / "index.sqlite")
    db.execute("CREATE TABLE acct_meta (k TEXT PRIMARY KEY, v TEXT)")
    db.execute("INSERT INTO acct_meta VALUES ('index_version', ?)", (A.INDEX_VERSION,))
    db.execute("CREATE TABLE request_energy (machine_id TEXT NOT NULL, ref TEXT NOT NULL, model TEXT, start_ts REAL NOT NULL,"
               " end_ts REAL NOT NULL, output_tokens INTEGER, energy_j REAL, incr_j REAL, gpu_j REAL, samples INTEGER,"
               " max_concurrency INTEGER, flags TEXT, job_id TEXT, match_note TEXT, PRIMARY KEY (machine_id, ref, start_ts))")
    db.commit()
    A.create_schema(db)
    assert A.request_energy_gave_up(db, NOW) == {}


# ---- round 2 re-check: the surviving mutants

def test_unowned_entry_uploaded_by_the_same_mac_is_still_not_a_fallback_match(tmp_path):
    db, root = setup(tmp_path)
    store_req(db, root, req_row("11111111", T, tokens=50))
    ins(db, "U", T + 31, "bbbbbbbb-0000-4000-8000-000000000002", None, ctok=50)
    db.execute("UPDATE earnings SET source_machine = 'm1' WHERE ledger_id = 'U'")      # the archive is account-wide: the uploader is no owner
    db.commit()
    settle(db)
    assert rowinfo(db)["11111111"] == (None, A.GAVE_UP_NONE)


def test_prefix_match_ignores_the_case_of_the_ref(tmp_path):
    db, root = setup(tmp_path)
    ins(db, "U", T + 20, UUID_A, "m1", ctok=1)
    ins(db, "V", T + 30, "ABCDEF01-0000-4000-8000-000000000009", "m1", ctok=1)
    addrow(db, "0A1B2C3D", T)                      # the row says upper case, the entry lower case
    addrow(db, "abcdef01", T + 10)                 # the row says lower case, the entry upper case
    A.match_requests(db, now=LATE)
    assert rowinfo(db)["0A1B2C3D"][0] == UUID_A and rowinfo(db)["abcdef01"][0] == "ABCDEF01-0000-4000-8000-000000000009"


def test_fallback_takes_an_entry_a_little_before_the_end_but_not_too_early(tmp_path):
    db, root = setup(tmp_path)
    addrow(db, "11111111", T)
    addrow(db, "22222222", T + 1000)
    ins(db, "E1", T - A.MATCH_BEFORE_S + 1, "aaaaaaaa-0000-4000-8000-000000000001", "m1", ctok=50)           # just inside the allowance
    ins(db, "E2", T + 1000 - A.MATCH_BEFORE_S - 1, "bbbbbbbb-0000-4000-8000-000000000002", "m1", ctok=50)   # one second too early
    settle(db)
    assert rowinfo(db)["11111111"][0] == "aaaaaaaa-0000-4000-8000-000000000001"
    assert rowinfo(db)["22222222"][0] is None


def test_index_new_hands_its_pause_to_the_matcher(tmp_path, monkeypatch):
    db, root = setup(tmp_path)
    got = []

    def spy(db_, windows=None, pause=None, now=None):
        got.append(pause)
        return 0, 0
    monkeypatch.setattr(A, "match_requests", spy)
    put(db, root, "m1", "earnings-archive/a.jsonl", earning("L1", T + 20, UUID_A, ctok=1))
    A.index_new(db, root)
    assert got and callable(got[0])


# ---- round 3: the re-check's surviving mutants

def test_rows_sharing_a_ref_take_a_paid_entry_in_end_order_not_in_the_order_they_were_fetched(tmp_path):
    db, root = setup(tmp_path)
    store_req(db, root, req_row("0a1b2c3d", T, start=T - 10))
    ins(db, "other", T + 3700, "bbbbbbbb-0000-4000-8000-000000000001", "m1", ctok=1)      # the clock passes row 1's wait: it is given up
    A.match_requests(db, [(T + 3700, T + 3700)], now=LATE + 10 ** 6)
    assert rowinfo(db)["0a1b2c3d"] == (None, A.GAVE_UP_NONE)
    store_req(db, root, req_row("0a1b2c3d", T + 200, start=T + 150))                     # the same ref again: not yet due, still open
    ins(db, "E1", T + 3, UUID_A, "m1", ctok=1)
    A.match_requests(db, [(T, T + 200)], now=LATE + 10 ** 6)                             # open rows are fetched before given-up ones
    got = {s: j for s, j in db.execute("SELECT start_ts, job_id FROM request_energy")}
    assert got == {T - 10: UUID_A, T + 150: None}                                        # the earlier-ending row has it


def test_row_ending_exactly_at_the_due_time_is_given_up_outside_every_window(tmp_path):
    db, root = setup(tmp_path)
    store_req(db, root, req_row("0a1b2c3d", T))
    ins(db, "late", T + A.MATCH_PREFIX_S, "99999999-0000-4000-8000-0000000000ff", None, model="model-z", ctok=1)   # due = T exactly
    A.match_requests(db, [(T - 10 ** 5, T - 10 ** 5)], now=LATE + 10 ** 6)               # a window far from the row
    assert rowinfo(db)["0a1b2c3d"] == (None, A.GAVE_UP_NONE)


def test_reingest_of_a_row_refreshes_its_flags(tmp_path):
    db, root = setup(tmp_path)
    store_req(db, root, req_row("77777777", T, flags=""))
    assert db.execute("SELECT flags FROM request_energy").fetchone() == ("",)
    store_req(db, root, req_row("77777777", T, flags="partial,estimated"))
    assert db.execute("SELECT COUNT(*), MIN(flags) FROM request_energy").fetchone() == (1, "partial,estimated")


def test_a_rival_row_with_a_long_span_has_a_low_token_ceiling_and_is_no_rival(tmp_path):
    db, root = setup(tmp_path)
    # the entry holds 70 tokens. Row 1 (60 tokens in 5 s -> ceiling 74) fits it. Row 2 (60 tokens in 60 s = 1 tok/s ->
    # ceiling 63) does not, so it is no rival; with a short span it would reach 122 and block the match.
    store_req(db, root, req_row("88888881", T + 100, tokens=60, start=T + 95) + req_row("88888882", T + 103, tokens=60, start=T + 43))
    ins(db, "L2", T + 120, "fafafafa-0000-4000-8000-00000000000a", "m1", ctok=70)
    settle(db)
    assert jobs(db) == {("m1", "88888881"): "fafafafa-0000-4000-8000-00000000000a", ("m1", "88888882"): None}


def test_token_allowance_is_rounded_up_not_down(tmp_path):
    db, root = setup(tmp_path)
    # 10 tokens in 3 s = 3.33 tok/s: the ceiling is 10 + ceil(3.33) + 2 = 16 (floor or round would give 15)
    for n, (ctok, want) in enumerate(((16, True), (17, False))):
        ref = "%08d" % (n + 21)
        end = T + 10000 * n
        store_req(db, root, req_row(ref, end, tokens=10, start=end - 3))
        ins(db, "R%d" % n, end + 20, "eeee%04d-0000-4000-8000-000000000001" % n, "m1", ctok=ctok)
        settle(db)
        assert (jobs(db)[("m1", ref)] is not None) is want, ctok
