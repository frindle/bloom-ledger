"""Autopilot change journal: the client allowlist, the store (dedupe, residency change, phases), the earnings check and its
verdicts, the API and the page. Fake data only."""
import json
import sqlite3
import sys
import time
from pathlib import Path

import os
import subprocess

import bloom_accounting_index as AX
import bloom_autopilot_journal as J
import bloom_now_store as NOW
from dom_support import find, walk
from server_fixture import web  # noqa: F401

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "client"))
sys.path.insert(0, str(HERE.parent / "lib"))
import bloom_now as CL  # noqa: E402

T0 = 1_800_000_000
H = 3600
MID = "mac-a"


def db():
    c = sqlite3.connect(":memory:")
    AX.create_schema(c)
    J._ready(c)
    return c


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def snap(phase="active", resident=("m1",), op=None, boot="2026-11-01T00:00:00Z", sent=None, **ap):
    a = {"enabled": True, "enrolled": True, "paused": False, "active": phase == "active", "observe_only": False,
         "phase": phase, "resident": None if resident is None else list(resident), "selected_n": 2, "operation": op}
    a.update(ap)
    out = {"darkbloom": {"state": "serving", "started_at": boot, "autopilot": a}}
    if sent is not None:
        out["sent_at"] = iso(sent)
    return out


def op(**k):
    d = {"id": "op1", "kind": "load", "reason": "demand", "from": ["m1"], "to": ["m2"], "result": None,
         "started_at": "2027-01-15T08:00:00Z", "finished_at": None}
    d.update(k)
    return d


def test_literal_selects_list_exactly_the_cols():
    for q in (J.SELECT_ROWS_BY_ID, J.SELECT_ROWS_RECENT):
        cols = q.split(" FROM ")[0][len("SELECT "):]
        assert tuple(x.strip() for x in cols.split(",")) == J.COLS


def rows(c):
    return [J._row(r) for r in c.execute(J.SELECT_ROWS_BY_ID)]


def earn(c, ts, micro, model="m2", mac=MID, kind="inference", n=[0]):
    n[0] += 1
    c.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, model, owner_machine, source_machine) VALUES (?,?,?,?,?,?,?)",
              ("e%d" % n[0], ts, micro, kind, model, mac, mac))


# ---- client allowlist ---------------------------------------------------------------------------------------------

def test_client_allowlist_drops_unknown_keys_and_hashes():
    d = {"autopilot_phase": "active", "autopilot_operation": {"operation_id": "x1", "kind": "load", "reason": "demand",
                                                               "from": "m1", "to": ["m2"], "result": "succeeded", "weight_hash": "SECRET",
                                                               "path": "/Users/x", "started_at_ms": 1_800_000_000_000},
         "autopilot_state": {"enabled": True, "consent_enabled": True, "paused": False, "active": True, "observe_only": False,
                             "selected_models": ["m1", "m2"], "protocol": 1, "load_history": [{"weight_hash": "SECRET2", "model_id": "m1"}],
                             "resident_models": [{"model_id": "m1", "weights_gb": 3, "weight_hash": "SECRET3"}, "m2"]}}
    ap = CL.autopilot_part(d)
    text = json.dumps(ap)
    assert "SECRET" not in text and "/Users" not in text and "protocol" not in text and "load_history" not in text
    assert ap["phase"] == "active" and ap["enrolled"] is True and ap["resident"] == ["m1", "m2"] and ap["selected_n"] == 2
    o = ap["operation"]
    assert o["id"] == "x1" and o["from"] == ["m1"] and o["to"] == ["m2"] and o["started_at"] == "2027-01-15T08:00:00Z"
    assert set(o) == {"id", "kind", "reason", "from", "to", "result", "started_at", "finished_at"}


def test_client_missing_or_partial_fields():
    ap = CL.autopilot_part({})
    assert ap["phase"] is None and ap["enrolled"] is None and ap["operation"] is None and ap["resident"] is None and ap["selected_n"] is None
    ap = CL.autopilot_part({"autopilot_phase": 7, "autopilot_state": "junk", "autopilot_operation": {"kind": "load"}})
    assert ap["phase"] is None and ap["operation"]["kind"] == "load" and ap["operation"]["to"] == [] and ap["operation"]["started_at"] is None


def test_server_spec_refilters_the_block():
    body = json.dumps({"darkbloom": {"state": "serving", "autopilot": {"phase": "active", "weight_hash": "SECRET",
                                                                      "operation": {"id": "a", "path": "/x", "to": ["m2"]}}}}).encode()
    s = NOW.sanitize(json.loads(body))
    text = json.dumps(s)
    assert "SECRET" not in text and "/x" not in text and s["darkbloom"]["autopilot"]["operation"]["to"] == ["m2"]


# ---- store ---------------------------------------------------------------------------------------------------------

def test_never_enrolled_or_missing_block_writes_nothing():
    c = db()
    J.record(c, MID, {"darkbloom": {"state": "serving"}}, T0)
    J.record(c, MID, {"darkbloom": {"state": "serving", "autopilot": {"resident": ["m1"], "selected_n": 2}}}, T0 + 60)   # no phase, no enrolled
    J.record(c, MID, {"darkbloom": {"state": "serving", "autopilot": {"phase": None, "enrolled": None, "resident": []}}}, T0)
    J.record(c, MID, {"darkbloom": {"state": "unknown", "autopilot": {"phase": "active"}}}, T0)
    J.record(c, MID, {}, T0)
    J.record(c, MID, None, T0)
    assert c.execute("SELECT COUNT(*) FROM sqlite_master WHERE name = 'autopilot_journal'").fetchone()[0] in (0, 1)
    assert not c.execute("SELECT name FROM sqlite_master WHERE name = 'autopilot_journal'").fetchone() or rows(c) == []
    v = J.view(c, T0, [MID], {MID: "A"})
    assert v["journal"] == [] and v["machines"][0]["enrolled"] is None and v["machines"][0]["posted"] is False


def test_off_phase_first_sight_is_not_a_change_but_leaving_it_is():
    c = db()
    J.record(c, MID, snap("off", active=False), T0)
    assert rows(c) == []
    J.record(c, MID, snap("shadow", active=False), T0 + 60)
    r = rows(c)
    assert len(r) == 1 and r[0]["kind"] == "phase" and r[0]["phase_from"] == "off" and r[0]["phase_to"] == "shadow"


def test_phase_change_recorded_once_across_repeated_posts():
    c = db()
    for i in range(3):
        J.record(c, MID, snap("active"), T0 + 60 * i)
    J.record(c, MID, snap("transitioning"), T0 + 200)
    J.record(c, MID, snap("transitioning"), T0 + 260)
    assert [(r["phase_from"], r["phase_to"]) for r in rows(c)] == [(None, "active"), ("active", "transitioning")]


def test_operation_deduped_by_id_and_updated_with_result():
    c = db()
    J.record(c, MID, snap("transitioning", op=op()), T0)
    J.record(c, MID, snap("transitioning", op=op()), T0 + 30)
    J.record(c, MID, snap("transitioning", op=op(result="succeeded", finished_at="2027-01-15T08:01:00Z"), resident=("m2",)), T0 + 60)
    ops = [r for r in rows(c) if r["kind"] == "operation"]
    assert len(ops) == 1 and ops[0]["result"] == "succeeded" and ops[0]["to_models"] == ["m2"]
    assert ops[0]["loaded"] == ["m2"] and ops[0]["unloaded"] == ["m1"]   # the residency change joined the operation's row
    assert not [r for r in rows(c) if r["kind"] == "residency"]


def test_operation_without_id_deduped_by_kind_and_start_time():
    c = db()
    for i in range(3):
        J.record(c, MID, snap("transitioning", op=op(id=None)), T0 + i)
    J.record(c, MID, snap("transitioning", op=op(id=None, started_at="2027-01-15T09:00:00Z")), T0 + 10)
    assert len([r for r in rows(c) if r["kind"] == "operation"]) == 2


def test_operation_that_vanishes_is_closed_without_inventing_a_result():
    c = db()
    J.record(c, MID, snap("transitioning", op=op()), T0)
    J.record(c, MID, snap("active", resident=("m2",)), T0 + 90)
    o = [r for r in rows(c) if r["kind"] == "operation"][0]
    assert o["finished_at"] == T0 + 90 and o["result"] is None and o["loaded"] == ["m2"]


def test_residency_change_without_an_operation():
    c = db()
    J.record(c, MID, snap("active", resident=("m1",)), T0)
    J.record(c, MID, snap("active", resident=("m1",)), T0 + 60)
    J.record(c, MID, snap("active", resident=("m1", "m3")), T0 + 120)
    r = [x for x in rows(c) if x["kind"] == "residency"]
    assert len(r) == 1 and r[0]["loaded"] == ["m3"] and r[0]["unloaded"] == [] and r[0]["at"] == T0 + 120


def test_residency_change_ignored_when_autopilot_is_not_in_control_or_after_a_restart():
    c = db()
    J.record(c, MID, snap("shadow", active=False, resident=("m1",)), T0)
    J.record(c, MID, snap("shadow", active=False, resident=("m9",)), T0 + 60)   # the owner loaded it
    J.record(c, MID, snap("active", resident=("m5",), boot="2026-12-01T00:00:00Z"), T0 + 120)   # the daemon restarted
    assert [(r["reason"], r["loaded"], r["unloaded"]) for r in rows(c) if r["kind"] == "residency"] == [("restart", [], ["m9"])]   # only the restart


def test_partial_autopilot_fields_do_not_raise_or_erase_state():
    c = db()
    J.record(c, MID, snap("active", resident=("m1",)), T0)
    J.record(c, MID, {"darkbloom": {"state": "serving", "autopilot": {"phase": "active"}}}, T0 + 60)   # no state block
    J.record(c, MID, {"darkbloom": {"state": "serving", "autopilot": {"phase": "active", "operation": {"kind": 5, "to": "x"}}}}, T0 + 90)
    assert [r["kind"] for r in rows(c)][0] == "phase"
    last = c.execute("SELECT resident FROM autopilot_last").fetchone()[0]
    assert json.loads(last) == ["m1"]


def test_rows_older_than_400_days_are_pruned_and_younger_kept():
    c = db()
    J.record(c, MID, snap("shadow", active=False), T0)
    J.record(c, MID, snap("active"), T0 + 10)
    c.execute("UPDATE autopilot_journal SET at = ? WHERE phase_to = 'shadow'", (T0 - 401 * 86400,))
    c.execute("UPDATE autopilot_journal SET at = ? WHERE phase_to = 'active'", (T0 - 399 * 86400,))
    c.execute("UPDATE autopilot_last SET pruned_at = NULL")
    J.record(c, MID, snap("active"), T0 + 20)
    assert [r["phase_to"] for r in rows(c)] == ["active"]


# ---- earnings check ------------------------------------------------------------------------------------------------

def done_row(c, at=T0, result="succeeded", **k):
    c.execute("INSERT INTO autopilot_journal (machine_id, at, kind, op_key, op_kind, from_models, to_models, loaded, unloaded, result,"
              " started_at, finished_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
              (MID, at, "operation", "id:%d" % at, "load", json.dumps(k.get("frm", ["m1"])), json.dumps(k.get("to", ["m2"])),
               json.dumps(k.get("loaded", ["m2"])), json.dumps(k.get("unloaded", ["m1"])), result, at, at))


def verdict(c, now):
    v = J.view(c, now, [MID], {MID: "A"})
    return v["journal"][0]["check"]["verdict"], v


def test_verdict_earned():
    c = db()
    done_row(c)
    earn(c, T0 + 100, 5_000)
    assert verdict(c, T0 + 2 * H)[0] == "earned"


def test_verdict_too_early_then_nothing_yet_at_the_edge():
    c = db()
    done_row(c)
    earn(c, T0 - H, 1_000, model="m1")   # the Mac has earnings history, the new model none yet
    earn(c, T0 + 7 * H, 1, model="m3")   # the archive is current
    assert verdict(c, T0 + 6 * H - 1)[0] == "too early"
    assert verdict(c, T0 + 6 * H)[0] == "nothing yet"


def test_verdict_unknown_without_data_or_with_a_lagging_archive():
    c = db()
    done_row(c)
    assert verdict(c, T0 + 10 * H)[0] == "unknown"   # the Mac has no earnings at all
    earn(c, T0 - H, 1_000, model="m1")
    assert verdict(c, T0 + 10 * H)[0] == "unknown"   # the ledger stops before the window ends
    c2 = sqlite3.connect(":memory:")   # no earnings table at all
    c2.execute("PRAGMA foreign_keys = OFF")
    J._ready(c2)
    done_row(c2)
    assert J.view(c2, T0 + 10 * H, [MID], {})["journal"][0]["check"]["verdict"] == "unknown"


def test_earnings_of_another_model_or_mac_do_not_count_for_the_new_model():
    c = db()
    done_row(c)
    earn(c, T0 + 50, 9_000, model="m1")
    earn(c, T0 + 50, 9_000, model="m2", mac="mac-b")
    earn(c, T0 + 7 * H, 1, model="m3")
    assert verdict(c, T0 + 8 * H)[0] == "nothing yet"


def test_windows_before_and_after_have_half_open_edges():
    c = db()
    done_row(c)
    earn(c, T0 - 6 * H, 10)        # first second of the 6 h before
    earn(c, T0 - 6 * H - 1, 1000)  # just outside
    earn(c, T0 - 1, 20, model="m1")
    earn(c, T0, 100, model="m3")   # at the change: after
    earn(c, T0 + 6 * H - 1, 200, model="m3")
    earn(c, T0 + 6 * H, 400, model="m3")   # at the edge: outside the 6 h window, inside the 24 h one
    earn(c, T0 + 6 * H, 5, kind="base", model=None)   # base pay is not compared
    earn(c, T0 + 6 * H, 7, kind="sandbox", model=None)   # nor is sandbox pay
    earn(c, T0 + 25 * H, 1, model="m3")   # the archive reaches past the 24 h window
    _, v = verdict(c, T0 + 30 * H)
    w = v["journal"][0]["check"]["windows"]
    assert (w["6h"]["before_micro"], w["6h"]["after_micro"]) == (30, 300) and w["6h"]["over"] is True
    assert (w["24h"]["before_micro"], w["24h"]["after_micro"]) == (1030, 700)
    assert v["machines"][0]["summary"]["rate_change_micro_per_day"] == 700 - 1030


def test_window_not_over_is_flagged_and_failed_operation_has_no_check():
    c = db()
    done_row(c)
    done_row(c, at=T0 + 100, result="failed")
    earn(c, T0 + 10, 7)
    v = J.view(c, T0 + 3 * H, [MID], {})
    by = {r["at"]: r for r in v["journal"]}
    assert by[T0]["check"]["windows"]["6h"]["over"] is False and by[T0 + 100]["check"] is None


def test_unload_only_change_is_judged_by_the_before_after_delta_and_never_counts_as_earned():
    c = db()
    done_row(c, loaded=[], unloaded=["m1"], to=[], frm=["m1"])
    earn(c, T0 - H, 100, model="m9")   # before: 100
    earn(c, T0 + 60, 50, model="m9")   # after: 50. The Mac earned something, but less than before
    earn(c, T0 + 7 * H, 1, model="m9")
    v, out = verdict(c, T0 + 7 * H)
    assert v == "nothing yet" and out["journal"][0]["check"]["basis"] == "mac"
    earn(c, T0 + 70, 500, model="m9")   # after: 550 against 100
    v, out = verdict(c, T0 + 7 * H)
    assert v == "earned" and out["machines"][0]["summary"]["earned_30d"] == 0   # a Mac-wide comparison proves nothing about the unload
    assert out["machines"][0]["summary"]["judged_30d"] == 1
    assert verdict(c, T0 + 2 * H)[0] == "too early"


def test_model_unloaded_later_only_counts_earnings_while_resident():
    c = db()
    done_row(c, at=T0)
    done_row(c, at=T0 + 2 * H, loaded=["m3"], unloaded=["m2"], to=["m3"], frm=["m2"])
    earn(c, T0 + H, 10)
    earn(c, T0 + 3 * H, 999)   # m2 earned this after it was unloaded: not credited to the first change
    v = J.view(c, T0 + 10 * H, [MID], {})
    first = [r for r in v["journal"] if r["at"] == T0][0]["check"]
    assert first["new_models"][0]["earned_micro"] == 10 and first["new_models"][0]["resident_until"] == T0 + 2 * H


def test_summary_counts_and_expectation_from_network_median():
    c = db()
    done_row(c, at=T0)
    done_row(c, at=T0 + 40 * 86400)
    earn(c, T0 + 10, 9)
    now = T0 + 40 * 86400 + 30 * H
    v = J.view(c, now, [MID], {MID: "A"})
    s = v["machines"][0]["summary"]
    assert s["changes_7d"] == 1 and s["changes_30d"] == 1 and s["earned_30d"] == 0
    assert v["journal"][0]["check"]["expect"]["old_micro_per_day"] is None   # no chip, no median: not invented
    v = J.view(c, now, [MID], {MID: "A"}, days=90)
    assert len(v["journal"]) == 2


# ---- API and page --------------------------------------------------------------------------------------------------

def test_route_and_page(web):  # noqa: F811
    st, _, body = web("GET", "/v1/autopilot/journal")
    assert st == 200
    out = json.loads(body)
    assert [m["machine_id"] for m in out["machines"]] == ["mac1"] and out["journal"] == [] and out["machines"][0]["enrolled"] is None
    assert web("GET", "/v1/autopilot/journal?mac=nope")[0] == 404
    assert web("GET", "/v1/autopilot/journal?days=0")[0] == 400
    assert web("GET", "/v1/autopilot/journal?days=abc")[0] == 400
    assert web("GET", "/v1/autopilot/journal?days=401")[0] == 400
    st, ctype, page = web("GET", "/autopilot")
    assert st == 200 and "text/html" in ctype and b"/v1/autopilot/journal" in page


def test_post_then_read_back_through_the_server(web):  # noqa: F811
    for i, s in enumerate([snap("active", resident=("m1",)), snap("transitioning", resident=("m1",), op=op()),
                           snap("active", resident=("m2",), op=op(result="succeeded", finished_at="2027-01-15T08:01:00Z"))]):
        s["version"] = 1
        st, _, _ = web("POST", "/v1/status/now", json.dumps(s).encode(), token="mac1-token")
        assert st == 200, i
    st, _, body = web("GET", "/v1/autopilot/journal?mac=mac1&days=400")
    kinds = [r["kind"] for r in json.loads(body)["journal"]]
    assert st == 200 and "operation" in kinds and "phase" in kinds


# ---- fix round 1 ---------------------------------------------------------------------------------------------------

def residency(c):
    return [r for r in rows(c) if r["kind"] == "residency" and r["reason"] != "restart"]


def earn_as(c, ts, micro, model="m2", owner=None, source=MID, n=[0]):
    n[0] += 1
    c.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, model, owner_machine, source_machine) VALUES (?,?,?,?,?,?,?)",
              ("x%d" % n[0], ts, micro, "inference", model, owner, source))


def test_view_reads_without_db_lock_on_a_connection_of_its_own(web, monkeypatch):  # noqa: F811
    import server as SV
    seen = []
    real = SV.APJ.view

    def spy(rdb, *a, **k):
        seen.append((SV.DB_LOCK.locked(), rdb is web.db))
        return real(rdb, *a, **k)
    monkeypatch.setattr(SV.APJ, "view", spy)
    assert web("GET", "/v1/autopilot/journal")[0] == 200
    assert seen == [(False, False)]


def test_earnings_index_is_added_to_an_existing_database():
    c = sqlite3.connect(":memory:")
    AX.create_schema(c)
    c.execute("DROP INDEX earnings_model_ts")   # a database made before the index
    c.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, model) VALUES ('a', 1, 1, 'm')")
    c.commit()
    AX.create_schema(c)
    AX.create_schema(c)
    assert c.execute("SELECT 1 FROM sqlite_master WHERE name = 'earnings_model_ts'").fetchone()
    assert c.execute("SELECT COUNT(*) FROM earnings").fetchone()[0] == 1
    plan = " ".join(str(r) for r in c.execute("EXPLAIN QUERY PLAN SELECT SUM(micro_usd) FROM earnings WHERE model = 'm' AND ts >= 1 AND ts < 9"))
    assert "earnings_model_ts" in plan


def test_view_does_few_earnings_queries_however_many_changes_and_stays_fast():
    c = db()
    rng = 300_000
    c.executemany("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, model, owner_machine, source_machine) VALUES (?,?,?,?,?,?,?)",
                  [("e%d" % i, T0 - 20 * 86400 + i * 8, 10, "inference", "m%d" % (i % 6), "mac-%d" % (i % 3), "mac-%d" % (i % 3))
                   for i in range(rng)])
    ids = ["mac-0", "mac-1", "mac-2"]
    for mid in ids:
        for k in range(40):
            at = T0 - 19 * 86400 + k * 40000
            c.execute("INSERT INTO autopilot_journal (machine_id, at, kind, op_key, op_kind, from_models, to_models, loaded, unloaded, result,"
                      " started_at, finished_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                      (mid, at, "operation", "id:%d" % at, "load", '["m0"]', '["m1","m2","m3"]', '["m1","m2","m3"]', '["m0"]',
                       "succeeded", at, at))
    c.commit()
    sql = []
    c.set_trace_callback(sql.append)
    t0 = time.time()
    v = J.view(c, T0, ids, {}, None, 30)
    took = time.time() - t0
    c.set_trace_callback(None)
    assert sum(1 for q in sql if "earnings" in q) <= 3 * 4 + 1   # per Mac: its latest ts, the window sums, the model credit
    assert took < 8 and len(v["journal"]) > 0 and all(m["summary"]["changes_30d"] > 0 for m in v["machines"])
    assert any(r["check"]["new_models"][0]["earned_micro"] > 0 for r in v["journal"])


# phantom residency: a post without the resident list is unknown, not "nothing is loaded"

def test_client_sends_none_for_an_absent_resident_list_and_a_list_when_present():
    assert CL.autopilot_part({"autopilot_state": {"enabled": True}})["resident"] is None
    assert CL.autopilot_part({"autopilot_state": {"resident_models": "x"}})["resident"] is None
    assert CL.autopilot_part({})["resident"] is None
    assert CL.autopilot_part({"autopilot_state": {"resident_models": []}})["resident"] == []
    s = NOW.sanitize({"darkbloom": {"state": "serving", "autopilot": {"phase": "active", "resident": None}}})
    assert s["darkbloom"]["autopilot"]["resident"] is None
    s = NOW.sanitize({"darkbloom": {"state": "serving", "autopilot": {"phase": "active", "resident": []}}})
    assert s["darkbloom"]["autopilot"]["resident"] == []


def test_a_post_without_resident_models_writes_no_unload_and_reload():
    c = db()
    J.record(c, MID, snap("active", resident=("m1",)), T0)
    J.record(c, MID, snap("active", resident=None), T0 + 60)
    J.record(c, MID, snap("active", resident=("m1",)), T0 + 120)
    assert residency(c) == [] and json.loads(c.execute("SELECT resident FROM autopilot_last").fetchone()[0]) == ["m1"]
    J.record(c, MID, snap("active", resident=None), T0 + 180)
    J.record(c, MID, snap("active", resident=("m1", "m3")), T0 + 240)
    r = residency(c)
    assert len(r) == 1 and r[0]["loaded"] == ["m3"] and r[0]["unloaded"] == []


def test_known_guard_reads_the_resident_field_not_enabled():
    c = db()
    J.record(c, MID, snap("active", resident=("m1",), enabled=None), T0)
    J.record(c, MID, snap("active", resident=("m1", "m3"), enabled=None), T0 + 60)   # no `enabled`, but the list is there
    assert len(residency(c)) == 1
    c = db()
    J.record(c, MID, snap("active", resident=("m1",)), T0)
    J.record(c, MID, snap("active", resident=None, enabled=True), T0 + 60)   # `enabled` set, the list is not
    J.record(c, MID, snap("active", resident=("m2",), enabled=True), T0 + 120)
    assert [(r["loaded"], r["unloaded"]) for r in residency(c)] == [(["m2"], ["m1"])]
    c = db()
    J.record(c, MID, snap("active", resident=None), T0)   # never known: the first list is a first sight, not a change
    J.record(c, MID, snap("active", resident=("m1",)), T0 + 60)
    assert residency(c) == []


# late and repeated posts

def test_late_or_repeated_post_is_ignored():
    c = db()
    J.record(c, MID, snap("active", resident=("m1",), sent=T0), T0)
    J.record(c, MID, snap("active", resident=("m2",), sent=T0 + 60), T0 + 60)
    J.record(c, MID, snap("active", resident=("m1",), sent=T0 + 30), T0 + 90)   # sent before the last one taken
    J.record(c, MID, snap("active", resident=("m2",), sent=T0 + 60), T0 + 95)   # the same post again
    r = residency(c)
    assert len(r) == 1 and r[0]["loaded"] == ["m2"] and r[0]["unloaded"] == ["m1"]
    assert c.execute("SELECT sent_at FROM autopilot_last").fetchone()[0] == T0 + 60
    J.record(c, MID, snap("active", resident=("m2",), sent=T0 + 61), T0 + 100)   # a newer one is taken again
    assert c.execute("SELECT sent_at FROM autopilot_last").fetchone()[0] == T0 + 61


# the Mac's own time, and a gap that makes the time unknown

def test_change_is_stamped_with_the_macs_time_not_the_arrival():
    c = db()
    J.record(c, MID, snap("active", resident=("m1",), sent=T0), T0)
    J.record(c, MID, snap("active", resident=("m2",), sent=T0 + 60), T0 + 3000)   # a retried post, 50 minutes late
    r = residency(c)[0]
    assert r["at"] == T0 + 60 and r["uncertain"] is False


def test_clock_that_cannot_be_believed_makes_the_change_uncertain_and_uses_arrival():
    c = db()
    J.record(c, MID, snap("active", resident=("m1",), sent=T0), T0)
    J.record(c, MID, snap("active", resident=("m2",), sent=T0 + 60 + 2 * H), T0 + 60)   # two hours ahead
    r = residency(c)[0]
    assert r["at"] == T0 + 60 and r["uncertain"] is True
    c = db()
    J.record(c, MID, snap("active", resident=("m1",), sent=T0), T0)
    J.record(c, MID, snap("active", resident=("m2",), sent=T0 + 60), T0 + 60 + 2 * H)   # delivered two hours late
    r = residency(c)[0]
    assert r["at"] == T0 + 2 * H + 60 and r["uncertain"] is True


def test_change_after_a_long_gap_is_uncertain_and_its_verdict_is_unknown():
    c = db()
    J.record(c, MID, snap("active", resident=("m1",), sent=T0), T0)
    J.record(c, MID, snap("active", resident=("m2",), sent=T0 + 10 * H), T0 + 10 * H)   # 10 h of silence
    r = residency(c)[0]
    assert r["at"] == T0 + 10 * H and r["uncertain"] is True
    earn(c, T0 + 20 * H, 1, model="m3")   # the archive is current
    earn(c, T0 + 10 * H + 5, 9_000)       # m2 earned, but when it was loaded is not known
    v = J.view(c, T0 + 20 * H, [MID], {})
    assert v["journal"][0]["uncertain"] is True and v["journal"][0]["check"]["verdict"] == "unknown"
    assert v["machines"][0]["summary"]["earned_30d"] == 0 and v["machines"][0]["summary"]["rate_change_micro_per_day"] is None


def test_gap_at_the_limit_is_still_certain():
    c = db()
    J.record(c, MID, snap("active", resident=("m1",), sent=T0), T0)
    J.record(c, MID, snap("active", resident=("m2",), sent=T0 + J.UNCERTAIN_GAP_S), T0 + J.UNCERTAIN_GAP_S)
    assert residency(c)[0]["uncertain"] is False
    J.record(c, MID, snap("active", resident=("m3",), sent=T0 + 2 * J.UNCERTAIN_GAP_S + 1), T0 + 2 * J.UNCERTAIN_GAP_S + 1)
    assert residency(c)[1]["uncertain"] is True


# a finished operation does not take later changes

def test_a_finished_operation_does_not_absorb_a_later_change():
    c = db()
    J.record(c, MID, snap("transitioning", resident=("m1",), op=op()), T0)
    J.record(c, MID, snap("active", resident=("m2",), op=op(result="succeeded", finished_at="2027-01-15T08:01:00Z")), T0 + 60)
    J.record(c, MID, snap("active", resident=("m2", "m3"), op=op(result="succeeded", finished_at="2027-01-15T08:01:00Z")), T0 + 120)
    o = [r for r in rows(c) if r["kind"] == "operation"]
    assert len(o) == 1 and o[0]["loaded"] == ["m2"] and o[0]["unloaded"] == ["m1"]
    r = residency(c)
    assert len(r) == 1 and r[0]["loaded"] == ["m3"]


def test_an_unfinished_operation_takes_changes_across_posts_and_keeps_both():
    c = db()
    J.record(c, MID, snap("transitioning", resident=("m1",), op=op()), T0)
    J.record(c, MID, snap("transitioning", resident=("m2",), op=op()), T0 + 30)
    J.record(c, MID, snap("transitioning", resident=("m2", "m3"), op=op()), T0 + 60)
    o = [r for r in rows(c) if r["kind"] == "operation"]
    assert len(o) == 1 and o[0]["loaded"] == ["m2", "m3"] and o[0]["unloaded"] == ["m1"] and residency(c) == []


# an operation with no id and no start time

def test_keyless_operation_that_drops_out_of_a_post_keeps_its_row():
    c = db()
    keyless = op(id=None, started_at=None)
    J.record(c, MID, snap("transitioning", op=keyless), T0)
    J.record(c, MID, snap("transitioning", op=None), T0 + 30)
    J.record(c, MID, snap("transitioning", op=keyless), T0 + 60)
    ops = [r for r in rows(c) if r["kind"] == "operation"]
    assert len(ops) == 1 and ops[0]["finished_at"] is None
    J.record(c, MID, snap("active", op=None), T0 + 90)
    J.record(c, MID, snap("active", op=None), T0 + 90 + J.OP_DROP_GRACE_S)   # gone for good: closed at the time it first dropped out
    ops = [r for r in rows(c) if r["kind"] == "operation"]
    assert ops[0]["finished_at"] == T0 + 90
    J.record(c, MID, snap("transitioning", op=keyless), T0 + 600)   # a later one is a new operation
    assert len([r for r in rows(c) if r["kind"] == "operation"]) == 2


def test_keyless_operation_with_a_different_kind_is_a_new_row():
    c = db()
    J.record(c, MID, snap("transitioning", op=op(id=None, started_at=None, kind="load")), T0)
    J.record(c, MID, snap("transitioning", op=op(id=None, started_at=None, kind="unload")), T0 + 30)
    assert len([r for r in rows(c) if r["kind"] == "operation"]) == 2
    assert [r["finished_at"] for r in rows(c) if r["kind"] == "operation"] == [T0 + 30, None]


def test_operation_row_is_not_lost_when_a_post_is_missing_the_resident_list():
    c = db()
    J.record(c, MID, snap("transitioning", resident=("m1",), op=op()), T0)
    J.record(c, MID, snap("active", resident=None, op=None), T0 + 30)
    assert [r["finished_at"] for r in rows(c) if r["kind"] == "operation"] == [T0 + 30] and residency(c) == []


# migration of a table made by the first version

def test_tables_from_the_first_version_gain_the_new_columns():
    c = sqlite3.connect(":memory:")
    AX.create_schema(c)
    c.execute("CREATE TABLE autopilot_journal (id INTEGER PRIMARY KEY AUTOINCREMENT, machine_id TEXT NOT NULL, at REAL NOT NULL,"
              " kind TEXT NOT NULL, op_key TEXT, op_kind TEXT, reason TEXT, phase_from TEXT, phase_to TEXT,"
              " from_models TEXT NOT NULL DEFAULT '[]', to_models TEXT NOT NULL DEFAULT '[]', loaded TEXT NOT NULL DEFAULT '[]',"
              " unloaded TEXT NOT NULL DEFAULT '[]', result TEXT, started_at REAL, finished_at REAL)")
    c.execute("CREATE TABLE autopilot_last (machine_id TEXT PRIMARY KEY, seen_at REAL NOT NULL, phase TEXT, resident TEXT NOT NULL,"
              " boot TEXT, op_key TEXT, pruned_at REAL)")
    J.record(c, MID, snap("active", resident=("m1",), sent=T0), T0)
    J.record(c, MID, snap("active", resident=("m2",), sent=T0 + 60), T0 + 60)
    assert len(residency(c)) == 1
    assert J.view(c, T0 + 100, [MID], {})["journal"][0]["uncertain"] is False


# verdicts that must not overstate

def test_earning_with_no_owner_is_not_credited_to_a_macs_change():
    c = db()
    done_row(c)
    earn_as(c, T0 - H, 100, model="m1", owner=MID)   # this Mac has earnings history
    earn_as(c, T0 + 100, 9_000, model="m2", owner=None, source="mac-b")   # another Mac's job, no owner
    earn(c, T0 + 7 * H, 1, model="m3")
    v, out = verdict(c, T0 + 8 * H)
    assert v == "nothing yet" and out["journal"][0]["check"]["new_models"][0]["earned_micro"] == 0
    earn_as(c, T0 + 150, 4_000, model="m2", owner="mac-b", source=MID)   # owned by another Mac
    assert verdict(c, T0 + 8 * H)[0] == "nothing yet"
    earn_as(c, T0 + 200, 7, model="m2", owner=None, source=MID)   # uploaded by this Mac, owner not worked out: could be its own
    v, out = verdict(c, T0 + 8 * H)
    assert v == "unknown" and out["journal"][0]["check"]["new_models"][0]["unattributed_micro"] == 7
    earn_as(c, T0 + 250, 5, model="m2", owner=MID)
    v, out = verdict(c, T0 + 8 * H)
    assert v == "earned" and out["journal"][0]["check"]["new_models"][0]["earned_micro"] == 5


def test_window_is_over_only_when_the_clock_and_the_archive_have_both_passed_its_end():
    c = db()
    done_row(c)
    earn(c, T0 + 10, 7, model="m2")
    w = J.view(c, T0 + 7 * H, [MID], {})["journal"][0]["check"]["windows"]["6h"]
    assert w["over"] is False and w["pending"] is True   # the clock is past it, the archive is not
    earn(c, T0 + 6 * H, 1, model="m3")
    w = J.view(c, T0 + 7 * H, [MID], {})["journal"][0]["check"]["windows"]["6h"]
    assert w["over"] is True and w["pending"] is False
    assert J.view(c, T0 + 6 * H, [MID], {})["journal"][0]["check"]["windows"]["6h"]["over"] is True   # at the edge
    assert J.view(c, T0 + 6 * H - 1, [MID], {})["journal"][0]["check"]["windows"]["6h"]["over"] is False


def test_summary_counts_only_windows_that_are_over():
    c = db()
    done_row(c)
    earn(c, T0 + 10, 7, model="m2")
    s = J.view(c, T0 + 7 * H, [MID], {})["machines"][0]["summary"]
    assert (s["changes_30d"], s["judged_30d"], s["earned_30d"]) == (1, 0, 0)   # earned, but the archive has not reached the window
    earn(c, T0 + 6 * H, 1, model="m3")
    s = J.view(c, T0 + 7 * H, [MID], {})["machines"][0]["summary"]
    assert (s["changes_30d"], s["judged_30d"], s["earned_30d"], s["earned_7d"]) == (1, 1, 1, 1)
    assert s["rate_change_micro_per_day"] is None and s["measured_30d"] == 0   # the 24 h window is not over


def test_rate_change_uses_only_24h_windows_that_are_over():
    c = db()
    done_row(c)
    earn(c, T0 - H, 40, model="m1")
    earn(c, T0 + H, 100, model="m2")
    earn(c, T0 + 24 * H, 1, model="m3")
    s = J.view(c, T0 + 25 * H, [MID], {})["machines"][0]["summary"]
    assert s["measured_30d"] == 1 and s["rate_change_micro_per_day"] == 100 - 40
    s = J.view(c, T0 + 23 * H, [MID], {})["machines"][0]["summary"]   # now is before the end of the 24 h window
    assert s["measured_30d"] == 0


def test_unfinished_rows_without_a_result_do_not_get_a_change():
    c = db()
    c.execute("INSERT INTO autopilot_journal (machine_id, at, kind, op_key, op_kind, from_models, to_models, result)"
              " VALUES (?,?,?,?,?,?,?,?)", (MID, T0, "operation", "id:1", "load", '["m1"]', '["m2"]', None))
    earn(c, T0 + 10, 5)
    assert J.view(c, T0 + 8 * H, [MID], {})["journal"][0]["check"] is None   # no result and nothing seen: no target credited
    c.execute("UPDATE autopilot_journal SET started_at = ?", (T0,))
    assert J.view(c, T0 + 8 * H, [MID], {})["journal"][0]["check"] is None   # nor from its start time
    c.execute("UPDATE autopilot_journal SET result = 'mystery'")
    assert J.view(c, T0 + 8 * H, [MID], {})["journal"][0]["check"] is None   # a result that is not known to be a success
    c.execute("UPDATE autopilot_journal SET result = 'succeeded'")
    ck = J.view(c, T0 + 8 * H, [MID], {})["journal"][0]["check"]
    assert ck["at"] == T0 and [p["model"] for p in ck["new_models"]] == ["m2"] and ck["old_models"] == ["m1"]
    c.execute("UPDATE autopilot_journal SET result = 'failed'")
    assert J.view(c, T0 + 8 * H, [MID], {})["journal"][0]["check"] is None


def test_seen_change_without_a_result_is_dated_by_its_start_time_only():
    c = db()
    c.execute("INSERT INTO autopilot_journal (machine_id, at, kind, op_key, op_kind, loaded, started_at) VALUES (?,?,?,?,?,?,?)",
              (MID, T0, "operation", "id:1", "load", '["m2"]', T0 + 5))
    ck = J.view(c, T0 + 8 * H, [MID], {})["journal"][0]["check"]
    assert ck["at"] == T0 + 5 and ck["new_models"][0]["model"] == "m2"
    c.execute("UPDATE autopilot_journal SET started_at = NULL")
    assert J.view(c, T0 + 8 * H, [MID], {})["journal"][0]["check"] is None


def test_model_unloaded_before_the_short_window_ends_is_not_too_early():
    c = db()
    done_row(c, at=T0)
    done_row(c, at=T0 + H, loaded=["m3"], unloaded=["m2"], to=["m3"], frm=["m2"])
    earn(c, T0 + 2 * H, 1, model="m3")   # the archive reaches the unload
    first = [r for r in J.view(c, T0 + 2 * H, [MID], {})["journal"] if r["at"] == T0][0]["check"]
    assert first["verdict"] == "nothing yet"   # m2 sat there for an hour and earned nothing; it is no longer resident
    assert first["new_models"][0]["resident_until"] == T0 + H
    first = [r for r in J.view(c, T0 + H, [MID], {})["journal"] if r["at"] == T0][0]["check"]   # the unload is exactly now
    assert first["verdict"] == "too early" and first["new_models"][0]["resident_until"] == T0 + H


def test_archive_must_reach_the_end_of_the_time_the_model_was_resident():
    c = db()
    done_row(c, at=T0)
    done_row(c, at=T0 + H, loaded=["m3"], unloaded=["m2"], to=["m3"], frm=["m2"])
    earn(c, T0 + H - 1, 1, model="m3")
    first = [r for r in J.view(c, T0 + 2 * H, [MID], {})["journal"] if r["at"] == T0][0]["check"]
    assert first["verdict"] == "unknown"
    earn(c, T0 + H, 1, model="m3")
    first = [r for r in J.view(c, T0 + 2 * H, [MID], {})["journal"] if r["at"] == T0][0]["check"]
    assert first["verdict"] == "nothing yet"


def test_network_medians_go_to_the_right_side(monkeypatch):
    c = db()
    done_row(c, to=["m2"], frm=["m1"])
    monkeypatch.setattr(J.NET, "snapshot", lambda db, now: {"earnings": {"models": {}}})
    monkeypatch.setattr(J.ADV, "chip_of", lambda snap, described=None: "Apple M5 Ultra")
    monkeypatch.setattr(J.ADV, "serving_rate", lambda net, chip, models: 111 if "m1" in models else 222 if "m2" in models else 0)
    e = J.view(c, T0 + 8 * H, [MID], {})["journal"][0]["check"]["expect"]
    assert (e["old_micro_per_day"], e["new_micro_per_day"]) == (111, 222)


def test_state_reads_enrolled_from_its_own_field_and_selected_list_is_not_kept():
    st = J.state_of({"darkbloom": {"autopilot": {"enrolled": True, "enabled": False, "selected_n": 3, "selected": ["m1"], "resident": None}}}, T0, T0)
    assert st["enrolled"] is True and "selected" not in st and st["selected_n"] == 3 and st["resident"] is None
    assert J.state_of({"darkbloom": {"autopilot": {"enrolled": False, "enabled": True}}}, T0, T0)["enrolled"] is False
    assert J.state_of({"darkbloom": {"autopilot": {"enabled": True}}}, T0, T0)["enrolled"] is True   # an older client sent only this
    assert J.state_of({"darkbloom": {"autopilot": {"resident": []}}}, T0, T0)["resident"] == []


def test_api_rows_do_not_carry_the_internal_operation_key():
    c = db()
    done_row(c)
    r = J.view(c, T0 + 8 * H, [MID], {})["journal"][0]
    assert "op_key" not in r and r["uncertain"] is False


def test_days_shorter_than_30_still_feeds_the_30_day_summary():
    c = db()
    done_row(c, at=T0 - 20 * 86400)
    v = J.view(c, T0, [MID], {}, days=7)
    assert v["journal"] == [] and v["machines"][0]["summary"]["changes_30d"] == 1 and v["machines"][0]["summary"]["changes_7d"] == 0


def test_journal_is_cut_at_500_rows_and_says_so():
    c = db()
    c.executemany("INSERT INTO autopilot_journal (machine_id, at, kind, phase_to) VALUES (?,?,?,?)",
                  [(MID, T0 - i, "phase", "active") for i in range(J.MAX_ROWS + 25)])
    v = J.view(c, T0, [MID], {}, days=30)
    assert len(v["journal"]) == J.MAX_ROWS and v["truncated"] is True and v["total"] == J.MAX_ROWS + 25
    assert v["machines"][0]["truncated"] is True and v["machines"][0]["total"] == J.MAX_ROWS + 25
    c.execute("DELETE FROM autopilot_journal WHERE at < ?", (T0 - J.MAX_ROWS + 1,))
    v = J.view(c, T0, [MID], {}, days=30)
    assert len(v["journal"]) == J.MAX_ROWS and v["truncated"] is False and v["total"] == J.MAX_ROWS


# when Autopilot is in control

def test_residency_change_counts_while_autopilot_is_active_or_just_left_it():
    for first, second, active2 in (("active", "shadow", False), ("shadow", "active", True), ("shadow", "recovering", False)):
        c = db()
        J.record(c, MID, snap(first, resident=("m1",), active=first == "active"), T0)
        J.record(c, MID, snap(second, resident=("m2",), active=active2), T0 + 60)
        assert len(residency(c)) == 1, (first, second)
    c = db()
    J.record(c, MID, snap("shadow", resident=("m1",), active=False), T0)
    J.record(c, MID, snap("shadow", resident=("m2",), active=True), T0 + 60)   # in control by its flag alone
    assert len(residency(c)) == 1
    c = db()
    J.record(c, MID, snap("shadow", resident=("m1",), active=False), T0)
    J.record(c, MID, snap("paused", resident=("m2",), active=False), T0 + 60)
    assert residency(c) == []


# ---- client edges ---------------------------------------------------------------------------------------------------

def op_of(**k):
    return CL.autopilot_part({"autopilot_operation": k})["operation"]


def test_client_keeps_numeric_ids_as_text():
    assert op_of(id=12)["id"] == "12" and op_of(id=12.0)["id"] == "12" and op_of(operation_id="x1")["id"] == "x1"
    assert op_of(id=True)["id"] is None and op_of(id=float("nan"))["id"] is None and op_of(kind="load")["id"] is None


def test_client_times_need_a_zone_and_nanoseconds_parse():
    assert op_of(started_at="2027-01-15T08:00:00Z")["started_at"] == "2027-01-15T08:00:00Z"
    assert op_of(started_at="2027-01-15T08:00:00")["started_at"] is None   # no zone: not this Mac's local time
    assert op_of(started_at="2027-01-15 08:00:00")["started_at"] is None
    assert op_of(started_at="2027-01-15T08:00:00.123456789Z")["started_at"] == "2027-01-15T08:00:00Z"
    assert op_of(started_at="2027-01-15T08:00:00.5Z")["started_at"] == "2027-01-15T08:00:00Z"
    assert op_of(started_at="2027-01-15T09:00:00.123+01:00")["started_at"] == "2027-01-15T08:00:00Z"
    assert op_of(started_at="2027-01-15T09:00:00+0100")["started_at"] == "2027-01-15T08:00:00Z"
    assert op_of(started_at="2027-01-15T08:00:00.1234567890123Z")["started_at"] is None   # more than nanoseconds: not a time
    assert op_of(started_at="not a time")["started_at"] is None
    assert op_of(started_at=1_800_000_000)["started_at"] == op_of(started_at=1_800_000_000_000)["started_at"]


def test_client_reason_and_result_are_short_tokens_or_other():
    o = op_of(reason="demand", result="Succeeded")
    assert o["reason"] == "demand" and o["result"] == "succeeded"
    o = op_of(reason="/Users/someone/models/x", result="failed: could not read /Users/someone/x")
    assert o["reason"] == "other" and o["result"] == "other"
    assert op_of(reason="a" * 41)["reason"] == "other" and op_of(reason="a" * 40)["reason"] == "a" * 40
    assert op_of(reason="not enough memory")["reason"] == "other" and op_of(reason="  ")["reason"] is None
    assert op_of(kind="load")["reason"] is None and op_of(kind="load")["result"] is None
    assert op_of(status="load_failed")["result"] == "load_failed"


def test_client_does_not_send_the_selected_list():
    ap = CL.autopilot_part({"autopilot_state": {"selected_models": ["m1", "m2", "m3"]}})
    assert "selected" not in ap and ap["selected_n"] == 3


# survivors of the first mutant run

def test_a_post_with_the_same_send_time_as_the_last_one_is_ignored_even_with_a_different_list():
    c = db()
    J.record(c, MID, snap("active", resident=("m1",), sent=T0), T0)
    J.record(c, MID, snap("active", resident=("m2",), sent=T0), T0 + 5)
    assert residency(c) == []
    J.record(c, MID, snap("active", resident=("m2",), sent=T0 + 1), T0 + 6)
    assert len(residency(c)) == 1


def test_a_post_with_no_autopilot_state_journals_nothing():
    c = db()
    J.record(c, MID, {"darkbloom": {"state": "serving"}}, T0)
    J.record(c, MID, {"darkbloom": {"state": "serving", "autopilot": {"resident": ["m1"], "selected_n": 2}}}, T0 + 60)   # no phase, no enrolled
    assert c.execute("SELECT COUNT(*) FROM autopilot_last").fetchone()[0] == 0 and rows(c) == []


def test_unload_only_change_is_unknown_while_the_archive_does_not_reach_the_window_end():
    c = db()
    done_row(c, loaded=[], unloaded=["m1"], to=[], frm=["m1"])
    earn(c, T0 - H, 100, model="m9")
    earn(c, T0 + 3 * H, 1, model="m9")   # the archive stops 3 h after the change; the 6 h window needs more
    v, out = verdict(c, T0 + 7 * H)
    assert v == "unknown" and out["journal"][0]["check"]["basis"] == "mac"


def test_windows_count_only_earnings_owned_by_this_mac():
    c = db()
    done_row(c)
    earn_as(c, T0 + 100, 40, model="m2", owner=MID)
    earn_as(c, T0 + 110, 9_000, model="m2", owner="mac-b", source=MID)   # uploaded here, owned by another Mac
    earn_as(c, T0 + 120, 3, model="m2", owner=None, source=MID)   # owner not worked out, uploaded here
    earn(c, T0 + 7 * H, 1, model="m3")
    w = J.view(c, T0 + 7 * H, [MID], {})["journal"][0]["check"]["windows"]["6h"]
    assert w["after_micro"] == 43


# ---- round 2: speed, restart, clock skew, unseen operation changes ---------------------------------------------------------

def _steps(c, fn):
    n = [0]

    def tick():
        n[0] += 1
        return 0
    c.set_progress_handler(tick, 1000)
    try:
        fn()
    finally:
        c.set_progress_handler(None, 0)
    return n[0]


def test_mac_earnings_index_is_idempotent_and_added_to_an_existing_database():
    c = sqlite3.connect(":memory:")
    AX.create_schema(c)
    c.execute("DROP INDEX earnings_mac_ts")   # a database made before the index
    c.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, source_machine) VALUES ('a', 5, 7, 'inference', 'mac-a')")
    c.commit()
    AX.create_schema(c)
    AX.create_schema(c)
    assert c.execute("SELECT COUNT(*) FROM earnings").fetchone()[0] == 1
    plan = " ".join(str(r) for r in c.execute(
        "EXPLAIN QUERY PLAN SELECT SUM(micro_usd) FROM earnings WHERE COALESCE(owner_machine, source_machine) = 'mac-a' AND ts >= 1 AND ts < 9"
        " AND COALESCE(kind, '') NOT IN ('base', 'sandbox')"))
    assert "earnings_mac_ts" in plan and "ts>? AND ts<?" in plan


def test_a_mac_with_no_earnings_does_not_scan_the_earnings_table():
    c = db()
    c.executemany("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, model, owner_machine, source_machine) VALUES (?,?,?,?,?,?,?)",
                  [("e%d" % i, T0 - i, 5, "inference", "m1", "mac-a", "mac-a") for i in range(60_000)])
    c.commit()
    full = _steps(c, lambda: c.execute("SELECT COUNT(*) FROM earnings WHERE kind || '' = 'zz'").fetchone())
    cheap = _steps(c, lambda: J._data(c, ["mac-nobody"]))
    assert full > 50 and cheap * 50 < full
    got = []
    assert _steps(c, lambda: got.append(J._data(c, ["mac-a"]))) * 50 < full and got[0][1] == {"mac-a": T0}


def test_view_with_a_mac_that_has_no_earnings_is_cheap_and_says_how_many_rows_it_lists():
    c = db()
    c.executemany("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, model, owner_machine, source_machine) VALUES (?,?,?,?,?,?,?)",
                  [("e%d" % i, T0 - i, 5, "inference", "m1", "mac-z", "mac-z") for i in range(60_000)])
    done_row(c)
    c.commit()
    full = _steps(c, lambda: c.execute("SELECT COUNT(*) FROM earnings WHERE kind || '' = 'zz'").fetchone())
    out = []
    assert _steps(c, lambda: out.append(J.view(c, T0 + 2 * H, [MID], {}))) * 10 < full
    assert out[0]["limit"] == J.MAX_ROWS and out[0]["journal"][0]["check"]["verdict"] == "too early"


def test_page_skips_a_poll_while_one_is_pending_and_names_the_server_limit():
    import bloom_autopilot_page as APP
    s = APP.SCRIPT
    assert "if (busy)" in s and "busy = true" in s and "busy = false" in s
    assert 'setInterval(function(){ if (!document.hidden) load(false); }' in s   # a poll never forces
    assert "d.limit" in s and "500" not in s


BOOT2 = "2026-12-01T00:00:00Z"


def test_restart_post_without_a_resident_list_does_not_keep_the_old_boots_list():
    c = db()
    J.record(c, MID, snap("active", resident=("m1",)), T0)
    J.record(c, MID, snap("active", resident=None, boot=BOOT2), T0 + 60)       # restarted, list not sent yet
    J.record(c, MID, snap("active", resident=("m2",), boot=BOOT2), T0 + 120)   # the first picture of the new boot: nothing to compare
    assert residency(c) == []
    assert c.execute("SELECT resident FROM autopilot_last").fetchone()[0] == '["m2"]'
    J.record(c, MID, snap("active", resident=("m3",), boot=BOOT2), T0 + 180)   # a real change under the new boot
    assert [(r["loaded"], r["unloaded"]) for r in residency(c)] == [(["m3"], ["m2"])]


def test_restart_with_a_list_first_then_a_post_without_one_keeps_the_new_boots_list():
    c = db()
    J.record(c, MID, snap("active", resident=("m1",)), T0)
    J.record(c, MID, snap("active", resident=("m2",), boot=BOOT2), T0 + 60)
    J.record(c, MID, snap("active", resident=None, boot=BOOT2), T0 + 120)      # same boot: the last known list stays
    assert residency(c) == [] and c.execute("SELECT resident FROM autopilot_last").fetchone()[0] == '["m2"]'
    J.record(c, MID, snap("active", resident=("m3",), boot=BOOT2), T0 + 180)
    assert [(r["loaded"], r["unloaded"]) for r in residency(c)] == [(["m3"], ["m2"])]
    J.record(c, MID, snap("active", resident=None, boot="2026-12-02T00:00:00Z"), T0 + 240)   # a second restart
    assert c.execute("SELECT resident FROM autopilot_last").fetchone()[0] == "null"


def test_a_fast_mac_clock_cannot_hide_a_long_gap():
    c = db()
    J.record(c, MID, snap("active", resident=("m1",), sent=T0 + 300), T0)                 # the Mac's clock runs 300 s ahead
    J.record(c, MID, snap("active", resident=("m2",), sent=T0 + 480 + 300), T0 + 480)     # 480 s later by the ledger's clock
    assert residency(c)[0]["uncertain"] is True
    c = db()
    J.record(c, MID, snap("active", resident=("m1",), sent=T0 + 300), T0)                 # the same clock with a short gap is fine
    J.record(c, MID, snap("active", resident=("m2",), sent=T0 + 60 + 300), T0 + 60)
    assert residency(c)[0]["uncertain"] is False


def test_a_change_is_never_dated_before_the_previous_post():
    c = db()
    J.record(c, MID, snap("active", resident=("m1",), sent=T0 + 500), T0)   # a clock 500 s ahead
    J.record(c, MID, snap("active", resident=("m2",), sent=T0 + 520), T0 + 60)
    r = residency(c)[0]
    assert r["at"] == T0 + 500 and r["uncertain"] is True


def _unseen_op(c, resident_before, to, result="succeeded"):
    if resident_before is not None:
        J.record(c, MID, snap("active", resident=resident_before), T0)
    o = op(**{"id": "op9", "from": ["m1"], "to": to, "result": result, "started_at": iso(T0 + 100), "finished_at": iso(T0 + 160)})
    J.record(c, MID, snap("transitioning", resident=resident_before, op=o), T0 + 200)   # the list did not change in a post


def test_an_operation_with_no_seen_change_credits_only_models_that_were_not_resident():
    c = db()
    _unseen_op(c, ("m1", "m2"), ["m2", "m3"])
    r = [x for x in rows(c) if x["kind"] == "operation"][0]
    assert r["was"] == ["m1", "m2"]
    when, new, old = J.change_of(r)
    assert new == ["m3"] and old == ["m1"] and when == T0 + 160
    earn(c, T0 + 300, 9_000, model="m2")   # m2 was already loaded: it earned, but not because of this operation
    earn(c, T0 + 9 * H, 1, model="m9")
    v = J.view(c, T0 + 10 * H, [MID], {})
    op_row = [x for x in v["journal"] if x["kind"] == "operation"][0]
    assert [p["model"] for p in op_row["check"]["new_models"]] == ["m3"] and op_row["check"]["verdict"] != "earned"
    assert "was" not in op_row


def test_an_operation_whose_resident_list_before_it_is_not_known_is_never_earned():
    c = db()
    _unseen_op(c, None, ["m2"])
    assert [x for x in rows(c) if x["kind"] == "operation"][0]["was"] is None
    earn(c, T0 + 300, 9_000, model="m2")
    earn(c, T0 + 9 * H, 1, model="m9")
    v = J.view(c, T0 + 10 * H, [MID], {})
    assert [x for x in v["journal"] if x["kind"] == "operation"][0]["check"]["verdict"] == "unknown"


def test_an_operation_after_a_restart_has_no_known_list_before_it():
    c = db()
    J.record(c, MID, snap("active", resident=("m1",)), T0)
    o = op(id="op8", to=["m2"], result="succeeded", started_at=iso(T0 + 100), finished_at=iso(T0 + 160))
    J.record(c, MID, snap("transitioning", resident=("m1",), op=o, boot=BOOT2), T0 + 200)
    assert [x for x in rows(c) if x["kind"] == "operation"][0]["was"] is None


# restart rows, the reason a row has no verdict, slow clocks and an empty list before an operation

D = 86400


def _new_models(c, now, rid_kind="residency"):
    v = J.view(c, now, [MID], {}, None, 400)
    return [(r["at"], r["reason"], r["check"]) for r in sorted(v["journal"], key=lambda r: r["at"]) if r["kind"] == rid_kind]


def test_a_restart_ends_what_an_earlier_load_earned_so_the_old_load_is_not_credited_with_a_later_one():
    c = db()
    J.record(c, MID, snap("active", resident=("m1",)), T0)
    J.record(c, MID, snap("active", resident=("m1", "m2")), T0 + 60)            # m2 loaded on day 0
    boot10 = iso(T0 + 10 * D - 30)
    J.record(c, MID, snap("active", resident=("m1",), boot=boot10), T0 + 10 * D)   # restarted on day 10: m2 is gone
    J.record(c, MID, snap("active", resident=("m1", "m2"), boot=boot10), T0 + 10 * D + 60)   # reloaded
    earn(c, T0 + 12 * D, 700, model="m2")
    earn(c, T0 + 13 * D, 1, model="m9")
    res = [r for r in rows(c) if r["kind"] == "residency"]
    assert [(r["reason"], r["loaded"], r["unloaded"]) for r in res] == [(None, ["m2"], []), ("restart", [], ["m1", "m2"]), (None, ["m2"], [])]
    assert [r["uncertain"] for r in res] == [False, True, False]   # the restart came after a ten day silence
    first, restart, second = [x[2] for x in _new_models(c, T0 + 14 * D)]
    assert first["new_models"][0]["earned_micro"] == 0 and first["new_models"][0]["resident_until"] == T0 + 10 * D - 30
    assert second["new_models"][0]["earned_micro"] == 700
    assert restart["reason"] == "restart" and restart["verdict"] == "unknown" and restart["new_models"] == []
    assert J._summary([J._row(r) for r in c.execute(J.SELECT_ROWS_BY_ID)], {}, T0 + 14 * D)["changes_30d"] == 2


def test_a_restart_with_no_known_list_before_it_still_ends_every_earlier_load():
    c = db()
    J.record(c, MID, snap("active", resident=None), T0)                            # the list was never known
    c.execute("INSERT INTO autopilot_journal (machine_id, at, kind, loaded) VALUES (?,?,?,?)", (MID, T0 + 60, "residency", '["m2"]'))
    c.commit()
    J.record(c, MID, snap("active", resident=("m1",), boot=iso(T0 + 10 * D - 30)), T0 + 10 * D)
    restart = [r for r in rows(c) if r["reason"] == "restart"]
    assert len(restart) == 1 and restart[0]["unloaded"] == []
    earn(c, T0 + 12 * D, 700, model="m2")
    earn(c, T0 + 13 * D, 1, model="m9")
    first = _new_models(c, T0 + 14 * D)[0][2]
    assert first["new_models"][0]["earned_micro"] == 0 and first["new_models"][0]["resident_until"] == T0 + 10 * D - 30


def test_no_restart_row_for_a_first_post_the_same_boot_or_a_known_empty_list():
    c = db()
    J.record(c, MID, snap("active", resident=("m1",)), T0)
    J.record(c, MID, snap("active", resident=()), T0 + 60)
    J.record(c, MID, snap("active", resident=(), boot=BOOT2), T0 + 120)             # restarted, but nothing was loaded
    assert not [r for r in rows(c) if r["reason"] == "restart"]
    c = db()
    J.record(c, MID, snap("active", resident=("m1",), boot=BOOT2), T0)
    assert [r for r in rows(c) if r["kind"] == "residency"] == []


def test_the_reason_a_row_has_no_verdict_is_named():
    c = db()
    J.record(c, MID, snap("active", resident=("m1",)), T0)
    J.record(c, MID, snap("active", resident=("m1", "m2")), T0 + 20 * 60)           # a gap of 20 minutes
    earn(c, T0 + 2 * H, 5)
    gap = [x[2] for x in _new_models(c, T0 + 30 * H)][0]
    assert gap["reason"] == "gap" and gap["uncertain"] is True and gap["verdict"] == "unknown"
    c = db()
    _unseen_op(c, None, ["m2"])
    earn(c, T0 + 2 * H, 5)
    c.commit()
    v = J.view(c, T0 + 30 * H, [MID], {})
    assert [r["check"]["reason"] for r in v["journal"] if r["kind"] == "operation"] == ["prior_unknown"]
    c = db()
    _unseen_op(c, ("m1",), ["m2"])
    earn(c, T0 + 2 * H, 5)
    v = J.view(c, T0 + 30 * H, [MID], {})
    assert [r["check"]["reason"] for r in v["journal"] if r["kind"] == "operation"] == [None]


def test_page_names_each_reason_and_has_a_neutral_text_for_rows_without_one():
    import bloom_autopilot_page as PG
    html = PG.page()
    for text in ("a gap between two posts", "What was loaded before this operation is not known", "The provider restarted", "No verdict for this change"):
        assert text in html


def test_a_slow_mac_clock_does_not_shorten_the_gap():
    c = db()
    J.record(c, MID, snap("active", resident=("m1",), sent=T0 - 200), T0)                # the Mac's clock runs 200 s behind
    J.record(c, MID, snap("active", resident=("m2",), sent=T0 + 200), T0 + 400)          # 400 s later on both clocks
    assert residency(c)[0]["uncertain"] is True
    c = db()
    J.record(c, MID, snap("active", resident=("m1",), sent=T0 - 200), T0)
    J.record(c, MID, snap("active", resident=("m2",), sent=T0 - 200 + 60), T0 + 60)
    assert residency(c)[0]["uncertain"] is False


def test_an_empty_list_before_an_operation_is_known_not_unknown():
    c = db()
    _unseen_op(c, (), ["m2"])
    assert [x for x in rows(c) if x["kind"] == "operation"][0]["was"] == []
    earn(c, T0 + 300, 9_000, model="m2")
    earn(c, T0 + 9 * H, 1, model="m9")
    v = J.view(c, T0 + 10 * H, [MID], {})
    o = [x for x in v["journal"] if x["kind"] == "operation"][0]["check"]
    assert o["reason"] is None and o["verdict"] == "earned"


def test_overlapping_intervals_of_a_model_get_the_same_sums_as_one_scan_each():
    c = db()
    for i in range(200):
        earn(c, T0 + i * 977, 3 + i % 7, model="m%d" % (i % 2), mac=MID if i % 5 else None)
    c.commit()
    specs = [("m0", T0 + a * 1000, T0 + b * 1000) for a, b in ((0, 100), (50, 150), (50, 100), (120, 170), (0, 170), (170, 171), (9, 9))] + \
            [("m1", T0 + 20_000, T0 + 90_000), ("m1", T0 + 20_000, T0 + 190_000), ("m3", T0, T0 + 10)]
    assert J._model_sums(c, MID, specs) == {i: v for i, v in J._piece_sums(c, MID, specs).items() if specs[i][2] > specs[i][1]}


# ---- round 4: the restart ends every earlier row, is stamped when the boot began, and is told from a late post ----------------

BOOT_A, BOOT_B = iso(T0 - D), iso(T0 + 100)


def _op_checks(c, now):
    """[(kind, reason, op_key-less summary)] of the checks of the journal, oldest first."""
    v = J.view(c, now, [MID], {}, None, 400)
    return sorted(((r["at"], r["id"], r["kind"], r["reason"], r["check"]) for r in v["journal"] if r["kind"] != "phase"),
                  key=lambda x: (x[0], x[1]))


def _earned(chk):
    return [(p["model"], p["earned_micro"], p["resident_until"]) for p in chk["new_models"]]


def test_an_operation_open_at_the_restart_ends_with_the_old_boot_and_the_reload_is_the_only_one_credited():
    c = db()
    o = op(id="op1", **{"from": [], "to": ["m2"], "started_at": iso(T0 + 30)})
    J.record(c, MID, snap("active", resident=("m1",), boot=BOOT_A), T0)
    J.record(c, MID, snap("transitioning", resident=("m1", "m2"), boot=BOOT_A, op=o), T0 + 60)   # m2 loading, op still open
    J.record(c, MID, snap("active", resident=("m1",), boot=BOOT_B), T0 + 120)                     # restart: the op is gone with the boot
    J.record(c, MID, snap("active", resident=("m1", "m2"), boot=BOOT_B), T0 + 180)                # m2 loaded again
    earn(c, T0 + 2 * D, 700, model="m2")
    earn(c, T0 + 3 * D, 1, model="m9")
    c.commit()
    rs = rows(c)
    restart = [r for r in rs if r["reason"] == "restart"]
    old_op = [r for r in rs if r["kind"] == "operation"][0]
    assert len(restart) == 1 and restart[0]["id"] > old_op["id"]
    assert old_op["finished_at"] == T0 + 60   # the last post of the old boot, not the restart post
    out = _op_checks(c, T0 + 4 * D)
    got_op = [ck for _a, _i, k, r, ck in out if k == "operation"][0]
    got_reload = [ck for _a, _i, k, r, ck in out if k == "residency" and r is None][0]
    assert _earned(got_op) == [("m2", 0, restart[0]["at"])] and _earned(got_reload)[0][:2] == ("m2", 700)
    assert got_op["verdict"] != "earned" and got_reload["verdict"] == "earned"


def test_an_operation_that_succeeded_with_no_seen_change_is_ended_by_the_restart_too():
    c = db()
    o = op(id="op1", **{"from": [], "to": ["m2"], "started_at": iso(T0 + 30), "result": "succeeded"})
    J.record(c, MID, snap("active", resident=("m1",), boot=BOOT_A), T0)
    J.record(c, MID, snap("transitioning", resident=("m1",), boot=BOOT_A, op=o), T0 + 60)
    J.record(c, MID, snap("active", resident=("m1",), boot=BOOT_B), T0 + 120)
    J.record(c, MID, snap("active", resident=("m1", "m2"), boot=BOOT_B), T0 + 180)
    earn(c, T0 + 2 * D, 700, model="m2")
    earn(c, T0 + 3 * D, 1, model="m9")
    c.commit()
    out = _op_checks(c, T0 + 4 * D)
    got_op = [ck for _a, _i, k, r, ck in out if k == "operation"][0]
    got_reload = [ck for _a, _i, k, r, ck in out if k == "residency" and r is None][0]
    assert [p["earned_micro"] for p in got_op["new_models"]] == [0] and _earned(got_reload)[0][:2] == ("m2", 700)


def test_a_restart_row_is_written_before_the_operation_the_restart_post_shows():
    c = db()
    J.record(c, MID, snap("active", resident=("m1",), boot=BOOT_A), T0)
    o = op(id="op5", **{"from": [], "to": ["m2"], "started_at": iso(T0 + 150), "result": "succeeded", "finished_at": iso(T0 + 170)})
    J.record(c, MID, snap("transitioning", resident=("m1",), boot=BOOT_B, op=o), T0 + 180)
    rs = rows(c)
    r_id = [r["id"] for r in rs if r["reason"] == "restart"][0]
    assert [r["id"] for r in rs if r["kind"] == "operation"][0] > r_id   # a new boot's operation is not ended by its own restart
    earn(c, T0 + 2 * D, 700, model="m2")
    earn(c, T0 + 3 * D, 1, model="m9")
    c.commit()
    got = [ck for _a, _i, k, _r, ck in _op_checks(c, T0 + 4 * D) if k == "operation"][0]
    assert _earned(got)[0][:2] == ("m2", 700)


def test_after_an_ingest_outage_the_restart_is_stamped_when_the_new_boot_began():
    c = db()
    J.record(c, MID, snap("active", resident=("m1",), boot=BOOT_A), T0)
    J.record(c, MID, snap("active", resident=("m1", "m2"), boot=BOOT_A), T0 + 60)
    J.record(c, MID, snap("active", resident=("m1", "m2"), boot=iso(T0 + D)), T0 + 10 * D)   # the new boot started on day 1, seen on day 10
    earn(c, T0 + 5 * D, 700, model="m2")
    earn(c, T0 + 11 * D, 1, model="m9")
    c.commit()
    restart = [r for r in rows(c) if r["reason"] == "restart"][0]
    assert restart["at"] == T0 + D and restart["uncertain"] is True   # the silence was long
    first = [ck for _a, _i, k, r, ck in _op_checks(c, T0 + 12 * D) if k == "residency" and r is None][0]
    assert _earned(first) == [("m2", 0, T0 + D)] and first["verdict"] != "earned"


def test_the_restart_stamp_is_clamped_between_the_previous_post_and_this_one_and_an_unreadable_boot_uses_the_previous_post():
    def stamp(boot, sent=None):
        c = db()
        J.record(c, MID, snap("active", resident=("m1",), boot=BOOT_A, sent=T0), T0)
        J.record(c, MID, snap("active", resident=("m1",), boot=boot, sent=sent), T0 + 60)
        return [(r["at"], r["uncertain"]) for r in rows(c) if r["reason"] == "restart"]
    assert stamp(iso(T0 - 50), sent=T0 + 60) == [(T0, False)]       # born before the previous post: no earlier than that post
    assert stamp(iso(T0 + 30), sent=T0 + 60) == [(T0 + 30, False)]  # inside the gap: when it began
    assert stamp(iso(T0 + 90), sent=T0 + 60) == [(T0 + 60, False)]  # born after the post that carries it (a bad clock): no later than the post
    assert stamp("not a time", sent=T0 + 60) == [(T0, True)]        # unreadable: the previous post, and the gap is uncertain


def test_a_post_without_a_start_time_keeps_the_boot_known_before_it():
    c = db()
    J.record(c, MID, snap("active", resident=("m1",), boot=BOOT_A), T0)
    J.record(c, MID, snap("active", resident=("m1", "m2"), boot=None), T0 + 60)
    assert c.execute("SELECT boot FROM autopilot_last").fetchone()[0] == BOOT_A
    J.record(c, MID, snap("active", resident=("m1",), boot=BOOT_B), T0 + 120)
    assert len([r for r in rows(c) if r["reason"] == "restart"]) == 1
    # without a start time the resident list is still compared with the last one
    c = db()
    J.record(c, MID, snap("active", resident=("m1",), boot=BOOT_A), T0)
    J.record(c, MID, snap("active", resident=("m1", "m2"), boot=None), T0 + 60)
    assert [(r["loaded"], r["unloaded"]) for r in residency(c)] == [(["m2"], [])]


def test_a_first_boot_is_no_restart_and_a_missing_boot_never_starts_one():
    c = db()
    J.record(c, MID, snap("active", resident=("m1",), boot=None), T0)
    J.record(c, MID, snap("active", resident=("m1",), boot=BOOT_A), T0 + 60)   # the first boot seen: nothing to restart from
    J.record(c, MID, snap("active", resident=("m1",), boot=None), T0 + 120)
    assert not [r for r in rows(c) if r["reason"] == "restart"]


def test_a_boot_flipping_back_and_forth_or_a_stale_post_of_an_old_boot_is_one_restart_at_most():
    c = db()
    for i, b in enumerate((BOOT_A, BOOT_B, BOOT_A, BOOT_B, BOOT_A)):
        J.record(c, MID, snap("active", resident=("m1",), boot=b), T0 + 60 * i)
    assert len([r for r in rows(c) if r["reason"] == "restart"]) == 1
    assert c.execute("SELECT boot FROM autopilot_last").fetchone()[0] == BOOT_B   # the stale posts changed nothing
    c = db()   # a post more than an hour old that still carries the old boot (the bad-clock path)
    J.record(c, MID, snap("active", resident=("m1",), boot=BOOT_A, sent=T0), T0)
    J.record(c, MID, snap("active", resident=("m1",), boot=BOOT_B, sent=T0 + 120), T0 + 120)
    J.record(c, MID, snap("active", resident=("m1",), boot=BOOT_A, sent=T0 - 4000), T0 + 200)
    J.record(c, MID, snap("active", resident=("m1",), boot=BOOT_B, sent=T0 + 260), T0 + 260)
    assert len([r for r in rows(c) if r["reason"] == "restart"]) == 1
    # a real second restart (a third boot) still writes its own row
    J.record(c, MID, snap("active", resident=("m1",), boot=iso(T0 + 300)), T0 + 320)
    assert len([r for r in rows(c) if r["reason"] == "restart"]) == 2


def test_a_database_made_before_the_boot_history_gets_the_column():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE autopilot_last (machine_id TEXT PRIMARY KEY, seen_at REAL NOT NULL, phase TEXT, resident TEXT NOT NULL,"
              " boot TEXT, op_key TEXT, pruned_at REAL, sent_at REAL, gone_at REAL)")
    J._ready(c)
    assert "boots" in {r[1] for r in c.execute("PRAGMA table_info(autopilot_last)")}


def test_an_uncertain_row_that_is_also_a_guess_says_gap_first():
    c = db()
    J.record(c, MID, snap("active", resident=None), T0)   # the list is not known
    o = op(id="op9", **{"from": [], "to": ["m2"], "result": "succeeded", "started_at": iso(T0 + 30)})
    J.record(c, MID, snap("transitioning", resident=None, op=o), T0 + 60)       # an operation with no end time
    J.record(c, MID, snap("active", resident=None), T0 + 1000)                  # gone after a gap: when it ended is not known
    earn(c, T0 + 2 * H, 5)
    c.commit()
    r = [x for x in rows(c) if x["kind"] == "operation"][0]
    assert r["uncertain"] is True and r["was"] is None
    chk = [x["check"] for x in J.view(c, T0 + 30 * H, [MID], {})["journal"] if x["kind"] == "operation"][0]
    assert chk["uncertain"] is True and chk["reason"] == "gap" and chk["verdict"] == "unknown"


def test_unattributed_money_is_summed_over_every_piece_of_an_overlapping_interval():
    c = db()
    for i in range(60):   # rows no Mac owns that this Mac uploaded: only "unattributed"
        c.execute("INSERT INTO earnings (ledger_id, ts, micro_usd, kind, model, owner_machine, source_machine) VALUES (?,?,?,?,?,?,?)",
                  ("u%d" % i, T0 + i * 1000, 5 + i % 3, "inference", "m0", None, MID))
    for i in range(30):   # and some it owns
        earn(c, T0 + i * 2000 + 7, 11, model="m0")
    c.commit()
    specs = [("m0", T0 + 0, T0 + 60_000), ("m0", T0 + 10_000, T0 + 40_000), ("m0", T0 + 25_000, T0 + 55_000), ("m0", T0 + 5_000, T0 + 7_000)]
    got = J._model_sums(c, MID, specs)
    want = J._piece_sums(c, MID, specs)
    assert got == want and got[0][1] > 0 and got[0][0] > 0 and got[1][1] > 0 and got[2][1] > 0


def test_restart_rows_never_end_a_later_row_even_when_stamped_earlier():
    # a restart stamped at the new boot's start (before this row's own time) still only ends rows written before it
    rows_ = [{"id": 1, "at": T0, "kind": "residency", "loaded": ["m2"], "unloaded": [], "reason": None, "uncertain": False,
              "machine_id": MID, "op_key": None, "op_kind": None, "phase_from": None, "phase_to": None, "from_models": [], "to_models": [],
              "result": None, "started_at": None, "finished_at": None, "was": None},
             {"id": 2, "at": T0 + 100, "kind": "residency", "loaded": [], "unloaded": ["m2"], "reason": "restart", "uncertain": True,
              "machine_id": MID, "op_key": None, "op_kind": None, "phase_from": None, "phase_to": None, "from_models": [], "to_models": [],
              "result": None, "started_at": None, "finished_at": None, "was": None},
             {"id": 3, "at": T0 + 50, "kind": "residency", "loaded": ["m2"], "unloaded": [], "reason": None, "uncertain": False,
              "machine_id": MID, "op_key": None, "op_kind": None, "phase_from": None, "phase_to": None, "from_models": [], "to_models": [],
              "result": None, "started_at": None, "finished_at": None, "was": None}]
    c = db()
    out = J.check(c, MID, rows_, T0 + 10 * D)
    assert out[1]["new_models"][0]["resident_until"] == T0 + 100
    assert out[3]["new_models"][0]["resident_until"] == T0 + 10 * D   # written after the restart row: a later boot's load
    rows_[0]["at"] = T0 + 500   # a row written before the restart whose own time is after the restart's stamp: it ends at once, not before it began
    assert J.check(c, MID, rows_, T0 + 10 * D)[1]["new_models"][0]["resident_until"] == T0 + 500


def _render_page(tmp_path, body):
    import bloom_autopilot_page as PG
    page = tmp_path / "autopilot.html"
    page.write_text(PG.page())
    sp = tmp_path / "s.json"
    ok = {"status": 200, "body": body}
    sp.write_text(json.dumps({"fetch": {"/v1/autopilot/journal?days=": ok, "/v1/autopilot/journal?days=30": ok}, "steps": []}))
    res = subprocess.run(["node", str(HERE / "dom_harness.js"), str(page), str(sp)], capture_output=True, text=True, timeout=60,
                         env={k: v for k, v in os.environ.items() if k != "NODE_V8_COVERAGE"})
    assert res.returncode == 0 and res.stdout, res.stderr[-600:]
    out = json.loads(res.stdout)
    assert out["errors"] == [] and out["inner_html_writes"] == 0
    return out["dom"]


def test_the_page_renders_each_state_line_row_pill_and_check_from_the_journal_keys(tmp_path):
    c = db()
    J.record(c, MID, snap("active", resident=("m1",), boot=BOOT_A), T0)
    J.record(c, MID, snap("active", resident=("m1", "m2"), boot=BOOT_A), T0 + 60)       # m2 loaded
    J.record(c, MID, snap("active", resident=("m1",), boot=BOOT_B), T0 + 120)           # restart
    earn(c, T0 + 80, 2_500_000, model="m2")   # while m2 was resident (until the restart at T0 + 100)
    earn(c, T0 + 40 * H, 1, model="m9")
    c.commit()
    now = T0 + 41 * H
    body = J.view(c, now, [MID], {MID: "Mac Alpha"}, None, 30)
    body["machines"][0].update({"enrolled": True, "phase": "active", "paused": False, "active": True, "observe_only": False,
                                "resident": ["m1", "m7"], "selected_n": 3, "downloads": False, "posted": True})
    dom = _render_page(tmp_path, body)
    macs = find(dom, "macs")
    sec = macs["children"][0]
    assert [n["text"] for n in walk(sec) if n["tag"] == "h2"] == ["Mac Alpha"]
    assert [n["text"] for n in walk(sec) if n["tag"] == "dt"] == [
        "Enrolled", "Phase", "Paused", "Autopilot in control", "Loaded now", "Models Autopilot may use", "Downloads on its behalf"]
    assert [n["text"] for n in walk(sec) if n["tag"] == "dd"] == ["yes", "active", "no", "yes", "m1, m7", "3", "off"]
    assert [n["text"] for n in walk(sec) if n["tag"] == "th"] == ["When", "What Autopilot did", "Verdict", "Earnings check"]
    trs = [n for n in walk(sec) if n["tag"] == "tr"][1:]
    cells = [[td["text"] for td in tr["children"]] for tr in trs]
    assert len(cells) == len(body["journal"]) == 3
    whats = [row[1] for row in cells]
    assert "Provider restarted (was loaded: m1, m2)" in whats
    assert any(w.startswith("Models changed between two posts (loaded: m2; unloaded: none)") for w in whats)
    assert any(w.startswith("Phase now active") for w in whats)
    loaded = [row for row in cells if row[1].startswith("Models changed")][0]
    assert loaded[2] == "Earned" and "m2 earned about $2.50 while loaded" in loaded[3]
    assert "6 h after $2.50 vs $0.00 before" in loaded[3] and "24 h after $2.50 vs $0.00 before" in loaded[3]
    assert loaded[0] == "2027-01-15 08:01 UTC"
    restart = [row for row in cells if row[1].startswith("Provider restarted")][0]
    assert restart[2] == "Unknown" and "The provider restarted" in restart[3]
    pills = [n for n in walk(sec) if n["tag"] == "span" and "pill" in n["class"].split()]
    assert sorted(n["text"] for n in pills) == ["Earned", "Unknown"] and sorted(n["class"] for n in pills) == ["pill off", "pill ok"]
    assert [n["text"] for n in walk(sec) if n["tag"] == "p" and "meta" in n["class"].split()][0].startswith("1 changes in 7 days, 1 in 30 days; 1 of the 1 30-day changes whose first 6 hours are over earned (estimate). Average change in earnings a day, 24 h after vs 24 h before: $2.50 (1 changes).")


def test_the_page_says_so_for_a_mac_that_is_not_enrolled_or_has_no_rows_and_names_the_cut(tmp_path):
    c = db()
    c.commit()
    body = J.view(c, T0, [MID, "mac-b"], {}, None, 30)
    body["machines"][1].update({"truncated": True, "total": 777, "name": "Mac Bee"})
    body["limit"] = 200
    dom = _render_page(tmp_path, body)
    notes = [n["text"] for n in walk(find(dom, "macs")) if n["tag"] == "p" and "note" in n["class"].split()]
    assert notes == ["Not enrolled in Autopilot: nothing to record."] * 2
    cut = find(dom, "cut")
    assert cut["hidden"] is False and cut["text"] == "Only the newest 200 changes are listed for Mac Bee (777 recorded), so its counts are incomplete."
    assert find(dom, "none")["hidden"] is True and find(dom, "basis")["text"] == body["basis"]
