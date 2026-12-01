"""Frozen test: index_new holds the server lock in short turns (a full rebuild never blocks the pages), and the
sidecar bridges only touch the machine and minutes that just arrived."""
import hashlib
import json
import threading
import time

import bloom_accounting_index as A
import bloom_accounting_owner as OWN
import bloom_ingest as I

NOW = 1793300000.0
HDR = ",".join(A.LEGACY_POWER_COLUMNS)


def put(db, root, machine, path, payload):
    body = json.dumps({"path": path, "offset": 0, "bytes": len(payload)}, sort_keys=True).encode() + b"\n" + payload.encode()
    sha = hashlib.sha256(body).hexdigest()
    I.store_object(root, machine, "log", sha, body)
    I.index_object(db, machine, "log", sha, len(body), NOW)
    return sha


def power(minute):
    return HDR + "\n2026-10-20T12:%02d:00Z,60,60,1,150,200,2.5,1,serving,0.5,1,10,m,0,50,0,,\n" % minute


def sandbox(minute, jobs):
    return "ts_utc,sandbox_jobs\n2026-10-20T12:%02d:00Z,%d\n" % (minute, jobs)


def fresh(tmp_path, name="i"):
    root = tmp_path / (name + "-data")
    db = I.open_db(tmp_path / (name + ".sqlite"))
    A.create_schema(db)
    return db, root


def seed_many(db, root, n):
    for i in range(n):
        put(db, root, "m1", "power/power-log-2026-%02d.csv" % (i % 12 + 1), power(i))
        er = json.dumps({"_id": "L%d" % i, "created_at": "2026-10-20T12:%02d:00Z" % i, "amount_micro_usd": 700, "job_id": "j"})
        put(db, root, "m1", "earnings-archive/earnings-2026-%02d.jsonl" % (i % 12 + 1), er + "\n")


class CountingLock:
    def __init__(self):
        self.inner, self.acquires = threading.Lock(), 0

    def acquire(self, *a, **kw):
        got = self.inner.acquire(*a, **kw)
        self.acquires += got
        return got

    def release(self):
        self.inner.release()

    def locked(self):
        return self.inner.locked()


def test_lock_is_taken_in_turns_and_let_go_at_the_end(tmp_path):
    db, root = fresh(tmp_path)
    seed_many(db, root, 6)
    lock = CountingLock()
    assert A.index_new(db, root, lock=lock, turn_s=0) == 12
    assert lock.acquires >= 12 and not lock.locked()


def test_same_tables_with_and_without_the_lock(tmp_path):
    a, ra = fresh(tmp_path, "a")
    b, rb = fresh(tmp_path, "b")
    seed_many(a, ra, 5)
    seed_many(b, rb, 5)
    A.index_new(a, ra)
    A.index_new(b, rb, lock=threading.Lock(), turn_s=0)
    for t in ("power_minutes", "earnings", "acct_cursor"):
        q = f"SELECT * FROM {t} ORDER BY 1, 2"
        assert a.execute(q).fetchall() == b.execute(q).fetchall()


def test_a_page_gets_the_lock_while_a_rebuild_runs(tmp_path, monkeypatch):
    db, root = fresh(tmp_path)      # open_db connects with check_same_thread=False, as the server does
    seed_many(db, root, 10)
    slow = A.store_power

    def slow_power(*a, **kw):
        time.sleep(0.05)
        return slow(*a, **kw)
    monkeypatch.setattr(A, "store_power", slow_power)
    lock = threading.Lock()
    t = threading.Thread(target=A.index_new, args=(db, root), kwargs={"lock": lock, "turn_s": 0.1})
    t.start()
    time.sleep(0.05)
    t0 = time.monotonic()
    got = lock.acquire(timeout=2)
    waited = time.monotonic() - t0
    still_running = t.is_alive()
    lock.release()
    t.join(5)
    assert got and still_running and waited < 0.4


def test_restart_mid_rebuild_carries_on(tmp_path, monkeypatch):
    db, root = fresh(tmp_path)
    seed_many(db, root, 4)
    real, calls = A.store_power, []

    def dies_on_third(*a, **kw):
        calls.append(1)
        if len(calls) == 3:
            raise KeyboardInterrupt
        return real(*a, **kw)
    monkeypatch.setattr(A, "store_power", dies_on_third)
    try:
        A.index_new(db, root, lock=threading.Lock())
    except KeyboardInterrupt:
        pass
    done = db.execute("SELECT COUNT(*) FROM acct_cursor").fetchone()[0]
    monkeypatch.setattr(A, "store_power", real)
    assert 0 < done < 8 and A.index_new(db, root, lock=threading.Lock()) == 8 - done


def test_sandbox_bridge_fills_its_own_machine_in_either_order(tmp_path):
    db, root = fresh(tmp_path)
    put(db, root, "m1", "power/power-log-2026-10.csv", power(5))       # power first, sidecar later
    put(db, root, "m2", "power/power-log-2026-10.csv", power(5))       # same minute on another Mac, no sidecar
    put(db, root, "m1", "power/sandbox-jobs-2026-10.csv", sandbox(5, 2))
    put(db, root, "m3", "power/sandbox-jobs-2026-10.csv", sandbox(7, 3))  # sidecar first, power later
    put(db, root, "m3", "power/power-log-2026-10.csv", power(7))
    A.index_new(db, root, lock=threading.Lock(), turn_s=0)
    got = dict(db.execute("SELECT machine_id, sandbox_jobs FROM power_minutes"))
    assert got == {"m1": 2, "m2": 0, "m3": 3}


def test_attribute_pauses_between_connections(tmp_path):
    db, _ = fresh(tmp_path)
    for i, pid in enumerate(("p1", "p2", "p3")):
        db.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, provider_id, completion_tokens)"
                   " VALUES (?, ?, 10, 'job', ?, 5)", ("L%d" % i, 1792500000 + i, pid))
    db.commit()
    calls = []
    OWN.attribute(db, pause=lambda: calls.append(1))
    assert len(calls) == 3
