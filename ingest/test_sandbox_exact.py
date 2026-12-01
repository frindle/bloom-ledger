"""Frozen test: a Sandbox payment whose attempt id a Mac's Sandbox agent logged goes to that Mac exactly; timing is the
fallback, and each placement records which method decided it. Fixture ids are made up."""
import sys
from pathlib import Path

import bloom_accounting_index as A
import bloom_accounting_owner as OWN
import test_sandbox_owner as T

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "client"))
import bloom_archive as AR  # noqa: E402

ID = "00000000-0000-4000-8000-%012d"
LOG = ("darkbloom-sandbox info agent_starting host_id=host-1 version=0.0.0\n"
       "darkbloom-sandbox info receipt_asserted attempt_id=%s bytes=1234\n"
       "darkbloom-sandbox info receipt_asserted attempt_id=%s bytes=99\n"
       "darkbloom-sandbox info something_else attempt_id=%s\n")


def pay(lid, minute, attempt, second=0):
    return T.pay(lid, minute, second).replace("sandbox:sbx_" + lid, "sandbox:sbx_" + attempt)


def receipts(*ids):
    return "".join("2026-10-21T00:00:00Z,%s,10\n" % i for i in ids)


def ledger(tmp_path, with_sidecars=True):
    db, root = T.fresh(tmp_path)
    objs = [("m1", "power/power-log-2026-10.csv", T.power(range(60))), ("m2", "power/power-log-2026-10.csv", T.power(range(60)))]
    if with_sidecars:
        objs += [("m1", "power/sandbox-jobs-2026-10.csv", T.sandbox(T.M1)), ("m2", "power/sandbox-jobs-2026-10.csv", T.sandbox(T.M2))]
    # A and B as in the timing test (A ended on m1, B on m2); C ended on both at once; the uploader of every payment is m2
    objs.append(("m2", "earnings-archive/earnings-2026-10.jsonl",
                 pay("A", 4, ID % 1, 40) + pay("B", 30, ID % 2, 10) + pay("C", 39, ID % 3, 50) + pay("D", 20, ID % 4)))
    for o in objs:
        T.put(db, root, *o)
    return db, root


def methods(db):
    return dict(db.execute("SELECT ledger_id, owner_method FROM earnings"))


def test_agent_log_receipt_lines_become_rows_and_nothing_else():
    data = (LOG % (ID % 1, ID % 2, ID % 3)).encode()
    rows = AR.receipt_rows(data, "2026-10-21T00:00:00Z").decode().splitlines()
    assert rows == ["2026-10-21T00:00:00Z,%s,1234" % (ID % 1), "2026-10-21T00:00:00Z,%s,99" % (ID % 2)]


def test_archiver_ships_receipts_from_both_log_locations(tmp_path):
    new, old, home, spool = tmp_path / "agent.log", tmp_path / "sandbox-agent.log", tmp_path / "h", tmp_path / "spool"
    home.mkdir()
    new.write_text(LOG % (ID % 1, ID % 2, ID % 3))
    old.write_text("receipt_asserted attempt_id=%s bytes=5\npartial line receipt_asserted attempt_id=%s" % (ID % 4, ID % 5))
    state = {}
    counts = AR.archive_once(home, spool, state, 1793300000.0, "m1", agent_logs=[new, old])
    assert counts["log"] == 2
    again = AR.archive_once(home, spool, state, 1793300060.0, "m1", agent_logs=[new, old])
    assert again["log"] == 0      # nothing new, and the unfinished last line waits for its newline
    blobs = [AR.split_object(p.read_bytes()) for p in (spool / "log").iterdir()]
    assert {m["path"] for m, _ in blobs} == {AR.SANDBOX_ATTEMPTS_PATH}
    assert sorted(b.decode().split(",")[1] for _, body in blobs for b in body.splitlines()) == [ID % i for i in (1, 2, 4)]


def test_agent_log_paths_find_the_old_install_and_skip_missing(tmp_path):
    (tmp_path / "sandbox-agent.log").write_text("x\n")
    assert AR.agent_log_paths(tmp_path, env={"BLOOM_SANDBOX_AGENT_LOG": str(tmp_path / "nope.log")}).count(tmp_path / "sandbox-agent.log") == 1


def test_exact_beats_timing_and_records_the_method(tmp_path):
    db, root = ledger(tmp_path)
    # Timing alone puts A on m1 and B on m2, leaves C and D unplaced. m1's agent says it served B, and m2's says it served C.
    T.put(db, root, "m1", AR.SANDBOX_ATTEMPTS_PATH, receipts(ID % 2))
    T.put(db, root, "m2", AR.SANDBOX_ATTEMPTS_PATH, receipts(ID % 3))
    A.index_new(db, root)
    assert T.owners(db) == {"A": "m1", "B": "m1", "C": "m2", "D": "m2"}
    assert methods(db) == {"A": "timing", "B": "exact", "C": "exact", "D": None}
    assert db.execute("SELECT owner_machine FROM earnings WHERE ledger_id = 'D'").fetchone()[0] is None


def test_attempts_that_arrive_later_move_payments_placed_by_timing(tmp_path):
    db, root = ledger(tmp_path)
    A.index_new(db, root)
    assert methods(db)["B"] == "timing" and T.owners(db)["B"] == "m2"
    T.put(db, root, "m1", AR.SANDBOX_ATTEMPTS_PATH, receipts(ID % 2))
    A.index_new(db, root)
    assert T.owners(db)["B"] == "m1" and methods(db)["B"] == "exact"


def test_attempts_that_arrive_before_the_payment(tmp_path):
    db, root = ledger(tmp_path, with_sidecars=False)
    A.index_new(db, root)
    assert methods(db) == {"A": None, "B": None, "C": None, "D": None}
    (tmp_path / "second").mkdir()
    db2, root2 = T.fresh(tmp_path / "second")
    T.put(db2, root2, "m1", AR.SANDBOX_ATTEMPTS_PATH, receipts(ID % 1))
    T.put(db2, root2, "m2", "earnings-archive/earnings-2026-10.jsonl", pay("A", 4, ID % 1, 40))
    A.index_new(db2, root2)
    assert T.owners(db2) == {"A": "m1"} and methods(db2) == {"A": "exact"}


def test_backfill_of_existing_rows(tmp_path):
    """Rows already in the ledger (placed by timing, or by an older version with no method) are re-placed by one call."""
    db, root = ledger(tmp_path)
    A.index_new(db, root)
    db.execute("INSERT INTO sandbox_attempts (machine_id, attempt_id) VALUES ('m1', ?)", (ID % 4,))
    db.execute("UPDATE earnings SET owner_method = NULL")
    db.commit()
    assert OWN.attribute_sandbox(db) >= 1
    assert T.owners(db)["D"] == "m1" and methods(db)["D"] == "exact"
    assert methods(db)["A"] == "timing"


def test_an_attempt_claimed_by_two_macs_is_not_exact(tmp_path):
    db, root = ledger(tmp_path)
    T.put(db, root, "m1", AR.SANDBOX_ATTEMPTS_PATH, receipts(ID % 4))
    T.put(db, root, "m2", AR.SANDBOX_ATTEMPTS_PATH, receipts(ID % 4))
    A.index_new(db, root)
    assert methods(db)["D"] is None


def test_bad_rows_are_ignored(tmp_path):
    db, root = ledger(tmp_path)
    T.put(db, root, "m1", AR.SANDBOX_ATTEMPTS_PATH, "x,not-a-uuid,1\n\n,,\n")
    A.index_new(db, root)
    assert db.execute("SELECT count(*) FROM sandbox_attempts").fetchone()[0] == 0
