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
                    ("max_concurrency", "INTEGER", 0, 0), ("flags", "TEXT", 0, 0), ("job_id", "TEXT", 0, 0)]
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


def test_prefix_match_needs_same_machine_and_hour(tmp_path):
    for n, (mid, late) in enumerate((("m2", 20), ("m1", 3700))):    # another machine's entry; an entry an hour late
        sub = tmp_path / str(n)
        sub.mkdir()
        db, root = setup(sub)
        put(db, root, "m1", "power/requests-2026-11.csv", HDR + "\n" + req_row("0a1b2c3d", T))
        put(db, root, mid, "earnings-archive/a.jsonl", earning("L1", T + late, UUID_A))
        A.index_new(db, root)
        assert jobs(db) == {("m1", "0a1b2c3d"): None}, mid


def test_fallback_match_and_uniqueness(tmp_path):
    db, root = setup(tmp_path)
    side = HDR + "\n" + req_row("11111111", T, tokens=50) + req_row("22222222", T + 1000, tokens=50) + req_row("33333333", T + 2000, tokens=80)
    ern = (earning("L1", T + 30, "aaaaaaaa-0000-4000-8000-000000000001", ctok=51)                # one candidate for 1111
           + earning("L2", T + 1000 + 10, "bbbbbbbb-0000-4000-8000-000000000002", ctok=50)        # two candidates for 2222
           + earning("L3", T + 1000 + 20, "cccccccc-0000-4000-8000-000000000003", ctok=49)
           + earning("L4", T + 2000 + 90, "dddddddd-0000-4000-8000-000000000004", ctok=80)        # too late
           + earning("L5", T + 2000 + 10, "eeeeeeee-0000-4000-8000-000000000005", ctok=80, model="model-b"))   # wrong model
    put(db, root, "m1", "power/requests-2026-11.csv", side)
    put(db, root, "m1", "earnings-archive/a.jsonl", ern)
    A.index_new(db, root)
    assert jobs(db) == {("m1", "11111111"): "aaaaaaaa-0000-4000-8000-000000000001", ("m1", "22222222"): None, ("m1", "33333333"): None}


def test_no_double_match(tmp_path):
    db, root = setup(tmp_path)
    # prefix: two rows with one ref prefix and one entry; fallback: two rows, one entry that fits both
    put(db, root, "m1", "power/requests-2026-11.csv", HDR + "\n" + req_row("0a1b2c3d", T, start=T - 5) + req_row("0a1b2c3d", T + 1, start=T - 4)
        + req_row("44444444", T + 5000, tokens=60) + req_row("55555555", T + 5003, tokens=60))
    put(db, root, "m1", "earnings-archive/a.jsonl", earning("L1", T + 20, UUID_A, ctok=1) + earning("L2", T + 5020, "fafafafa-0000-4000-8000-000000000009", ctok=60))
    A.index_new(db, root)
    got = [j for (j,) in db.execute("SELECT job_id FROM request_energy WHERE job_id IS NOT NULL")]
    assert got == [UUID_A]          # two rows share the prefix and the one entry: the first row has it
    assert db.execute("SELECT COUNT(*) FROM request_energy WHERE ref IN ('44444444', '55555555') AND job_id IS NULL").fetchone() == (2,)
    # a later entry goes to the row still open, never to the row that holds UUID_A
    put(db, root, "m1", "earnings-archive/b.jsonl", earning("L3", T + 25, UUID_B, ctok=1))
    A.index_new(db, root)
    assert sorted(j for (j,) in db.execute("SELECT job_id FROM request_energy WHERE job_id IS NOT NULL")) == [UUID_A, UUID_B]
    assert db.execute("SELECT job_id FROM request_energy WHERE end_ts = ?", (T,)).fetchone() == (UUID_A,)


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
