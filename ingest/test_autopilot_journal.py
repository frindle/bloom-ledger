"""Autopilot change journal: the client allowlist, the store (dedupe, residency change, phases), the earnings check and its
verdicts, the API and the page. Fake data only."""
import json
import sqlite3
import sys
from pathlib import Path

import bloom_accounting_index as AX
import bloom_autopilot_journal as J
import bloom_now_store as NOW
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


def snap(phase="active", resident=("m1",), op=None, boot="2026-11-01T00:00:00Z", **ap):
    a = {"enabled": True, "enrolled": True, "paused": False, "active": phase == "active", "observe_only": False,
         "phase": phase, "resident": list(resident), "selected": ["m1", "m2"], "selected_n": 2, "operation": op}
    a.update(ap)
    return {"darkbloom": {"state": "serving", "started_at": boot, "autopilot": a}}


def op(**k):
    d = {"id": "op1", "kind": "load", "reason": "demand", "from": ["m1"], "to": ["m2"], "result": None,
         "started_at": "2027-01-15T08:00:00Z", "finished_at": None}
    d.update(k)
    return d


def rows(c):
    return [J._row(r) for r in c.execute("SELECT id, machine_id, at, kind, op_key, op_kind, reason, phase_from, phase_to, from_models,"
                                                  " to_models, loaded, unloaded, result, started_at, finished_at FROM autopilot_journal ORDER BY id")]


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
    assert ap["phase"] is None and ap["enrolled"] is None and ap["operation"] is None and ap["resident"] == [] and ap["selected_n"] is None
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
    assert [r for r in rows(c) if r["kind"] == "residency"] == []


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


def test_unload_only_change_reads_the_macs_own_earnings():
    c = db()
    done_row(c, loaded=[], unloaded=["m1"], to=[], frm=["m1"])
    earn(c, T0 + 60, 50, model="m9")
    assert verdict(c, T0 + 2 * H)[0] == "earned"
    assert J.view(c, T0 + 2 * H, [MID], {})["journal"][0]["check"]["basis"] == "mac"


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
