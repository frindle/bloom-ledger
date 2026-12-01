"""Frozen test: a Sandbox payment (no Mac or connection id) goes to the one Mac whose Sandbox job count fell as it landed,
or else to the one Mac running Sandbox jobs just before; two candidates or none leave it on the uploader."""
import hashlib
import json
import threading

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


def ts(minute):
    return "2026-10-20T%02d:%02d:00Z" % (12 + minute // 60, minute % 60)


def power(minutes):
    return HDR + "\n" + "".join("%s,60,60,1,150,200,2.5,1,serving,0.5,1,10,m,0,50,0,,\n" % ts(m) for m in minutes)


def sandbox(counts):
    return "ts_utc,sandbox_jobs\n" + "".join("%s,%d\n" % (ts(m), n) for m, n in counts.items())


def pay(lid, minute, second=0, micro=1000):
    return json.dumps({"_id": lid, "created_at": ts(minute)[:-3] + "%02dZ" % second, "amount_micro_usd": micro,
                       "job_id": "sandbox:sbx_" + lid, "kind": "sandbox", "model": "sandbox:linux-arm64-4cpu-16gb",
                       "provider_id": "", "provider_key": ""}) + "\n"


def fresh(tmp_path):
    root = tmp_path / "data"
    db = I.open_db(tmp_path / "i.sqlite")
    A.create_schema(db)
    return db, root


def owners(db):
    return dict(db.execute("SELECT ledger_id, " + A.EARN_MACHINE_SQL + " FROM earnings"))


# m1 runs two jobs, one ends at 12:05 and one at 12:40; m2 runs one job from 12:00 to 12:30; both end one at 12:40.
M1 = {m: (2 if m < 5 else 1 if m < 40 else 0) for m in range(60)}
M2 = {m: (1 if m < 30 else 1 if 35 <= m < 40 else 0) for m in range(60)}


def ledger(tmp_path, sidecars_first=True):
    db, root = fresh(tmp_path)
    side = [("m1", "power/sandbox-jobs-2026-10.csv", sandbox(M1)), ("m2", "power/sandbox-jobs-2026-10.csv", sandbox(M2))]
    pw = [("m1", "power/power-log-2026-10.csv", power(range(60))), ("m2", "power/power-log-2026-10.csv", power(range(60)))]
    earn = [("m2", "earnings-archive/earnings-2026-10.jsonl",
             pay("A", 4, 40) + pay("B", 30, 10) + pay("C", 39, 50) + pay("D", 20) + pay("E", 55))]
    for obj in (pw + side + earn if sidecars_first else pw + earn):
        put(db, root, *obj)
    return db, root


def test_owner_is_the_mac_whose_job_ended(tmp_path):
    db, root = ledger(tmp_path)
    A.index_new(db, root)
    got = owners(db)
    assert got["A"] == "m1"        # only m1's count fell around 12:04:40
    assert got["B"] == "m2"        # only m2's count fell around 12:30
    assert got["C"] == "m2"        # both fell at 12:40: undecided, stays on the uploader (m2)
    assert db.execute("SELECT owner_machine FROM earnings WHERE ledger_id = 'C'").fetchone()[0] is None
    assert got["D"] == "m2"        # no job ended near 12:20 and both ran jobs: undecided, uploader
    assert db.execute("SELECT owner_machine FROM earnings WHERE ledger_id = 'D'").fetchone()[0] is None
    assert db.execute("SELECT owner_machine FROM earnings WHERE ledger_id = 'E'").fetchone()[0] is None   # nobody busy


def test_busy_alone_decides_when_no_count_fell(tmp_path):
    drops, busy = {"m1": []}, {"m1": [1000, 1060], "m2": []}
    assert OWN.sandbox_owner(1080, drops, busy) == "m1"
    assert OWN.sandbox_owner(1080, {}, {"m1": [1000], "m2": [1060]}) is None
    assert OWN.sandbox_owner(5000, {}, {"m1": [1000]}) is None


def test_job_counts_that_arrive_after_the_payment_still_place_it(tmp_path):
    db, root = ledger(tmp_path, sidecars_first=False)
    A.index_new(db, root, lock=threading.Lock(), turn_s=0)
    assert owners(db)["A"] == "m2"      # nothing to go on yet: the uploader
    put(db, root, "m1", "power/sandbox-jobs-2026-10.csv", sandbox(M1))
    put(db, root, "m2", "power/sandbox-jobs-2026-10.csv", sandbox(M2))
    A.index_new(db, root, lock=threading.Lock(), turn_s=0)
    assert owners(db)["A"] == "m1" and owners(db)["B"] == "m2"


def test_ledgers_indexed_before_this_change_are_placed_once(tmp_path):
    db, root = ledger(tmp_path)
    A.index_new(db, root)
    db.execute("UPDATE earnings SET owner_machine = NULL")
    db.execute("DELETE FROM acct_meta WHERE k = 'sandbox_owners'")
    db.commit()
    heard = []
    assert A.index_new(db, root, on_change=lambda *a: heard.append(a)) == 0
    assert owners(db)["A"] == "m1"
    assert [h[0] for h in heard] == ["earned"]
    heard.clear()
    A.index_new(db, root, on_change=lambda *a: heard.append(a))
    assert heard == []
