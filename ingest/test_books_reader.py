"""The books exports read a snapshot of their own, off the DB lock, so a long export holds up no other page. Fake data."""
import json
import sqlite3

import bloom_accounting_tally as TL
import bloom_ingest as I
import server as SV
from server_fixture import web  # noqa: F401


def test_reads_one_snapshot_off_the_lock(tmp_path):
    db = I.open_db(tmp_path / "index.sqlite")
    db.execute("CREATE TABLE t (x)")
    db.commit()
    with SV.books_reader(db) as r:
        assert r is not db and not SV.DB_LOCK.locked()
        assert r.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0
        with SV.DB_LOCK:
            db.execute("INSERT INTO t VALUES (1)")
            db.commit()
        r.execute("CREATE TABLE IF NOT EXISTS t (x)")   # what the read helpers do, then commit: the snapshot stays
        r.commit()
        assert r.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 1


def test_a_database_with_no_file_is_read_under_the_lock():
    db = sqlite3.connect(":memory:", check_same_thread=False)
    with SV.books_reader(db) as r:
        assert r is db and SV.DB_LOCK.locked()
    assert not SV.DB_LOCK.locked()


def test_other_requests_are_answered_while_an_export_runs(web, monkeypatch):
    seen = {}
    real = TL.tally_response

    def slow(db, path, now):
        seen["health"] = web("GET", "/healthz")[0]   # held the lock before: this waited for the export, which waited for it
        seen["own"] = db is not web.db
        return real(db, path, now)
    monkeypatch.setattr(TL, "tally_response", slow)
    code, _, body = web("GET", "/v1/tally/months")
    assert code == 200 and json.loads(body)["months"] == []
    assert seen == {"health": 200, "own": True}
