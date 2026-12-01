"""Server side: old-client daemon names, the three heavy-CPU notices, runaway thresholds, business-use suggestion. Made-up data."""
import bloom_accounting_index as A
import bloom_accounting_localwork as LW
import bloom_alerts as AL
import bloom_ingest as I

T0 = 1790812800
HDR = "ts_utc,interval_s,samples,power_ok,avg_w,max_w,wh,dbk_up,dbk_state,tokens_delta,other_work,other_procs,machine_id"


def mkdb(tmp_path):
    db = I.open_db(tmp_path / "i.sqlite")
    A.create_schema(db)
    return db


def add(db, mid, off, state="serving", tok=0, frac=0.0, other=0, heavy=""):
    db.execute("INSERT INTO power_minutes (machine_id, ts, interval_s, power_ok, dbk_state, other_work, tokens_delta, active_frac, heavy_procs)"
               " VALUES (?,?,60,1,?,?,?,?,?)", (mid, T0 + off * 60, state, other, tok, frac, heavy))


def test_old_client_daemon_names_are_not_other_work():
    for d in ("fileproviderd", "corespotlightd", "mds", "mds_stores", "mdworker_shared", "photoanalysisd", "cloudd", "bird",
              "softwareupdated", "backupd"):
        r = {"other_work": "1", "other_procs": f"cpu>150%:{d}"}
        assert A.other_work_flag(T0 + 10**7, r) == 0, d
    assert A.other_work_flag(T0 + 10**7, {"other_work": "1", "other_procs": "cpu>150%:Blender"}) == 1
    assert A.other_work_flag(T0 + 10**7, {"other_work": "1", "other_procs": "sys=170:whatever"}) == 0
    assert not LW.is_system_daemon("birdwatch")


def test_row_records_the_process_and_flags_none_for_daemons():
    cols = A.power_columns(HDR)
    ln = f"2026-10-01T00:00:00Z,60,12,1,10,12,0.1,1,serving,5,1,sys=170:fileproviderd;cpu>150%:Blender,"
    r = A.parse_power_line(ln, cols)
    assert r["other_work"] == 1 and r["heavy_procs"] == "cpu:Blender;sys:fileproviderd=170"
    r = A.parse_power_line("2026-10-01T00:00:00Z,60,12,1,10,12,0.1,1,serving,5,1,sys=170:fileproviderd,", cols)
    assert r["other_work"] == 0


def test_daemon_minutes_do_not_count_toward_business_use(tmp_path):
    db = mkdb(tmp_path)
    for i in range(10):      # 10 minutes: 4 paid, 6 where only fileproviderd was busy (stored other_work 0 after the filter)
        add(db, "m", i, tok=5 if i < 4 else 0, heavy="sys:fileproviderd=170" if i >= 4 else "")
    c = LW.period_counts(db, T0, T0 + 86400)["m"]["2026-10"]
    assert c["local_unclassified"] == 0 and c["idle"] == 6
    assert LW.suggest(c)["total_bp"] == 4000


def test_unverified_old_rows_are_reported(tmp_path):
    db = mkdb(tmp_path)
    add(db, "m", 0, other=1, heavy=None)
    add(db, "m", 1, other=1, heavy="cpu:Blender")
    db.commit()
    c = LW.period_counts(db, T0, T0 + 86400)["m"]["2026-10"]
    assert c["local_unclassified"] == 2 and c["unverified"] == 1
    st = LW.local_state(db, T0 + 600, ["m"], T0)["m"]
    assert st["minutes_today"] == 2 and st["unverified_minutes_today"] == 1


def test_live_display_skips_system_processes():
    import sqlite3
    db = sqlite3.connect(":memory:")
    A.create_schema(db)
    got = LW.local_state(db, T0, ["m"], T0, {"m": ["cpu>150%:fileproviderd", "sys=170:mds"]})["m"]
    assert got["running"] is False and got["kinds"] == []
    got = LW.local_state(db, T0, ["m"], T0, {"m": ["sys=170:mds", "cpu>150%:Blender", "ollama-worker.py"]})["m"]
    assert got["running"] and got["kinds"] == ["Heavy CPU (Blender)", "Ollama"]


def serving_history(db, mid, minutes, rate_tokens=600, start=0):
    for i in range(start, start + minutes):
        add(db, mid, i, tok=rate_tokens, frac=1.0)


def test_problem_rule_needs_slower_serving(tmp_path):
    db = mkdb(tmp_path)
    serving_history(db, "m", 100, 600)                       # normal: 10 tokens/s
    now_off = 200
    for i in range(100, now_off):                            # last 100 min: heavy system CPU
        add(db, "m", i, tok=100 if i >= now_off - 8 else 600, frac=1.0, heavy="sys:mds_stores=300")
    now = T0 + now_off * 60
    msg = LW.problem_notice(db, now, "m")
    assert msg and "mds_stores" in msg and "slowing serving" in msg


def test_problem_rule_quiet_when_serving_is_normal(tmp_path):
    db = mkdb(tmp_path)
    serving_history(db, "m", 100, 600)
    for i in range(100, 120):
        add(db, "m", i, tok=590, frac=1.0, heavy="sys:mds_stores=300")
    assert LW.problem_notice(db, T0 + 120 * 60, "m") is None


def test_problem_rule_quiet_without_a_baseline_or_for_light_system_load(tmp_path):
    db = mkdb(tmp_path)
    for i in range(10):
        add(db, "m", i, tok=10, frac=1.0, heavy="cpu:Blender")
    assert LW.problem_notice(db, T0 + 600, "m") is None            # no normal known: no guessing
    for i in range(10, 20):
        add(db, "n", i, tok=1, frac=1.0, heavy="sys:mds=60")        # recorded but under 150%: not heavy
    assert LW.problem_notice(db, T0 + 20 * 60, "n") is None


def test_not_wanted_rule():
    assert LW.not_wanted_notice(["cpu>150%:Chrome Helper", "sys=90:mds"], ["chrome"]).startswith("Chrome Helper is running")
    assert LW.not_wanted_notice(["cpu>150%:Blender"], []) is None
    assert LW.not_wanted_notice(["cpu>150%:Blender"], ["chrome"]) is None
    assert LW.clean_not_wanted("a, B,,a") == ["a", "B"]


def test_notices_need_serving_for_problem_and_not_wanted(tmp_path):
    db = mkdb(tmp_path)
    assert LW.notices(db, T0, "m", False, ["cpu>150%:Chrome"], ["chrome"]) == []
    got = LW.notices(db, T0, "m", True, ["cpu>150%:Chrome"], ["chrome"])
    assert [n["kind"] for n in got] == ["not_wanted"] and "Local work" not in got[0]["text"]


def runs(db, name, pct, minutes, end_off=100, mid="m"):
    for i in range(minutes):
        add(db, mid, end_off - i, state="idle", heavy=f"sys:{name}={pct}")


def test_runaway_over_one_core_for_30_minutes(tmp_path):
    db = mkdb(tmp_path)
    runs(db, "fileproviderd", 170, 45)
    got = LW.runaways(db, T0 + 100 * 60, "m")
    assert [(r["name"], r["minutes"], r["cores"], r["level"]) for r in got] == [("fileproviderd", 45, 1.7, "note")]
    assert "fileproviderd has used about 1.7 cores for 45 min: runaway?" in LW.runaway_text(got[0])


def test_runaway_quiet_for_bursts_and_low_use(tmp_path):
    db = mkdb(tmp_path)
    runs(db, "corespotlightd", 300, 12, mid="a")         # Spotlight indexing for a few minutes
    runs(db, "fileproviderd", 90, 60, mid="b")            # busy but under one core
    runs(db, "cloudd", 150, 29, mid="c")                  # just under the time threshold
    for mid in "abc":
        assert LW.runaways(db, T0 + 100 * 60, mid) == [], mid
    assert LW.RUNAWAY_MIN_MINUTES == 30 and LW.RUNAWAY_CORE_PCT == 100 and LW.RUNAWAY_VS_NORMAL == 5


def test_runaway_survives_short_gaps_and_stale_runs_are_over(tmp_path):
    db = mkdb(tmp_path)
    for i in range(60):
        if i % 10 != 5:
            add(db, "m", 100 - i, heavy="sys:mds=200")
    assert LW.runaways(db, T0 + 100 * 60, "m")[0]["minutes"] >= 50
    assert LW.runaways(db, T0 + 100 * 60 + 3600, "m") == []        # nothing recorded for an hour: it stopped


def test_runaway_becomes_an_alert_after_two_hours(tmp_path):
    db = mkdb(tmp_path)
    runs(db, "mds_stores", 200, 130, end_off=200)
    got = AL.evaluate_alerts(db, T0 + 200 * 60)
    ra = [a for a in got if a["alert"] == "runaway-process"]
    assert len(ra) == 1 and ra[0]["level"] == "alert" and ra[0]["process"] == "mds_stores"


def test_runaway_note_level_and_never_local_work(tmp_path):
    db = mkdb(tmp_path)
    runs(db, "mds_stores", 200, 50, end_off=100)
    a = [x for x in AL.evaluate_alerts(db, T0 + 100 * 60) if x["alert"] == "runaway-process"]
    assert a[0]["level"] == "note"
    c = LW.period_counts(db, T0, T0 + 86400)["m"]["2026-10"]
    assert c["local_unclassified"] == 0


def test_validation_of_not_wanted_list():
    import bloom_accounting_machines as MA
    base = {"id": "m", "ownership": "owned"}
    ok = MA.validate_machine(dict(base, not_wanted_while_serving=["Chrome"]))
    assert "not_wanted_while_serving" not in (ok if isinstance(ok, dict) else {})
    for bad in ("Chrome", [""], [1], ["x"] * 21, ["y" * 61]):
        assert "not_wanted_while_serving" in MA.validate_machine(dict(base, not_wanted_while_serving=bad))
