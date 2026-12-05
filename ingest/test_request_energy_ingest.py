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
    A.match_requests(db)
    assert jobs(db) == {("m1", "0a1b2c3d"): None, ("m1", "22222222"): None}
    # a not yet placed entry (owner NULL) may be taken by prefix, never by the fallback; an entry m1 earned, both
    ins(db, "L3", T + 30, UUID_B, None)
    ins(db, "L4", T + 1020, "cccccccc-0000-4000-8000-000000000003", None, ctok=50)
    A.match_requests(db)
    assert jobs(db) == {("m1", "0a1b2c3d"): UUID_B, ("m1", "22222222"): None}
    own(db, "L4", "m1")
    A.match_requests(db)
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
    A.match_requests(db)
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
        A.match_requests(db)
        assert (jobs(db)[("m1", ref)] is not None) is want, ctok
    assert A.MATCH_TOKEN_CONST == 2 and A.MATCH_SAMPLE_S == 1.0
    # a slow request has a small allowance: 20 tokens in 10 s = 2 tok/s -> 20 + 2 + 2
    store_req(db, root, req_row("99999999", T + 90000, tokens=20, start=T + 89990))
    ins(db, "L9", T + 90020, "ffffffff-0000-4000-8000-0000000000aa", "m1", ctok=25)
    A.match_requests(db)
    assert jobs(db)[("m1", "99999999")] is None
    ins(db, "L10", T + 90021, "ffffffff-0000-4000-8000-0000000000bb", "m1", ctok=24)
    db.execute("DELETE FROM earnings WHERE ledger_id = 'L9'")
    A.match_requests(db)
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
    A.match_requests(db)
    assert jobs(db) == {("m1", "44444444"): None, ("m1", "55555555"): None}
    db.execute("UPDATE request_energy SET model = 'model-b' WHERE ref = '55555555'")
    db.commit()
    A.match_requests(db)            # a row of another model, or with too few tokens, is no rival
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
    assert rows == [("PASS", "Request energy, Mac m1", "2 request rows in the last 24 h, 50% matched to earnings (rule: prefix)", "")]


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
    # a given-up row is not looked at again, even by an entry that now fits it
    put(db, root, "m1", "earnings-archive/c.jsonl", earning("L4", T + 40, UUID_A, ctok=1))
    A.index_new(db, root)
    assert jobs(db)[("m1", "0a1b2c3d")] is None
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
    assert lookups and all("'0b0b0b0b'" in x and "'0b0b0b0c'" in x or "'0B0B0B0B'" in x and "'0B0B0B0C'" in x for x in lookups)   # last char + 1
    assert not any("0a1b2c3d" in x for x in statements if "FROM earnings" in x)          # the far row is not retried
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
