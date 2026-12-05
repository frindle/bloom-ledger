"""Fan speeds: the read-only SMC reader on a fake SMC (no IOKit), the status post part, the store and its limits, the Influx
points, the three alerts, the fan_min_pct setting, the doctor lines and the /v1 value. Fake data only."""
import json
import struct
import sys
import threading
import time
from pathlib import Path

import pytest

import bloom_alerts as AL
import bloom_doctor as DOC
import bloom_fans_store as FS
import bloom_machine_profiles as MPR
from server_fixture import web  # noqa: F401

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "client"))
sys.path.insert(0, str(HERE.parent / "lib"))
import bloom_fans as CF  # noqa: E402
import bloom_now as CL  # noqa: E402

T0 = 1_800_000_000.0


# ---- a fake SMC: answers key-info (9) and read-key (5) from a table, records everything sent ----

def flt(v):
    return ("flt ", struct.pack("<f", v))


def fpe2(v):
    return ("fpe2", struct.pack(">H", int(v * 4)))


def ui8(v):
    return ("ui8 ", bytes([v]))


class FakeSMC:
    def __init__(self, keys, hang=None):
        self.keys, self.sent, self.opened, self.closed, self.hang = keys, [], 0, 0, hang

    def open(self):
        self.opened += 1

    def close(self):
        self.closed += 1

    def call(self, selector, data):
        req = CF.KeyData.from_buffer_copy(data)
        cmd = req.data8
        self.sent.append((selector, cmd))
        if self.hang is not None:
            self.hang.wait(5)
        key = struct.pack(">I", req.key).decode()
        out = CF.KeyData()
        if key not in self.keys:
            out.result = 0x84
            return bytes(bytearray(out))
        typ, raw = self.keys[key]
        if cmd == CF.CMD_KEY_INFO:
            out.info.size, out.info.type = len(raw), struct.unpack(">I", typ.encode())[0]
        elif cmd == CF.CMD_READ_KEY:
            for i, b in enumerate(raw):
                out.bytes[i] = b
        return bytes(bytearray(out))


def two_fans(**over):
    keys = {"FNum": ui8(2), "F0Ac": flt(2317.5), "F0Tg": flt(2317.0), "F0Mn": flt(1200.0), "F0Mx": flt(4900.0), "F0Md": ui8(1),
            "F1Ac": flt(2400.0), "F1Tg": flt(2400.0), "F1Mn": flt(1200.0), "F1Mx": flt(4800.0), "F1Md": ui8(1)}
    keys.update(over)
    return keys


def run(keys, **kw):
    fake = FakeSMC(keys)
    return CF.sample(backend=lambda: fake, **kw), fake


# ---- the reader ----

def test_decodes_each_type_and_refuses_odd_sizes():
    assert CF.decode("flt ", struct.pack("<f", 2317.5)) == 2317.5
    assert CF.decode("fpe2", struct.pack(">H", 9268)) == 2317.0          # 14.2 fixed point: 9268 / 4
    assert CF.decode("ui8 ", bytes([7])) == 7.0
    assert CF.decode("ui16", struct.pack(">H", 513)) == 513.0
    assert CF.decode("ui32", struct.pack(">I", 70000)) == 70000.0
    for typ, n in (("flt ", 3), ("flt ", 5), ("flt ", 0), ("fpe2", 1), ("fpe2", 3), ("ui16", 1), ("ui8 ", 2), ("ui32", 2)):
        assert CF.decode(typ, b"\x01" * n) is None, (typ, n)
    assert CF.decode("sp78", b"\x01\x02") is None                          # a type it does not know
    assert CF.decode("flt ", struct.pack("<f", float("nan"))) is None
    assert CF.decode("flt ", struct.pack("<f", float("inf"))) is None


def test_two_fans_with_all_values():
    got, fake = run(two_fans())
    assert got == [{"fan": 0, "rpm": 2317.5, "target": 2317.0, "min": 1200.0, "max": 4900.0, "mode": 1},
                   {"fan": 1, "rpm": 2400.0, "target": 2400.0, "min": 1200.0, "max": 4800.0, "mode": 1}]
    assert fake.opened == 1 and fake.closed == 1


def test_intel_fixed_point_fans():
    keys = {"FNum": ui8(1), "F0Ac": fpe2(1800.25), "F0Tg": fpe2(1800.0), "F0Mn": fpe2(1000.0), "F0Mx": fpe2(5500.0), "F0Md": ui8(0)}
    got, _ = run(keys)
    assert got == [{"fan": 0, "rpm": 1800.25, "target": 1800.0, "min": 1000.0, "max": 5500.0, "mode": 0}]


def test_no_fans_is_an_empty_list_and_a_failed_count_is_none():
    got, fake = run({"FNum": ui8(0)})
    assert got == [] and fake.closed == 1
    assert run({})[0] is None                                              # FNum not readable
    assert run({"FNum": ("flt ", b"\x00\x00")})[0] is None                 # truncated count
    assert run({"FNum": ("ui16", struct.pack(">H", 300))})[0] is None      # not a believable count


def test_a_failed_read_on_one_fan_keeps_the_others():
    keys = two_fans()
    del keys["F0Ac"]                                                      # fan 0 has no readable rpm: it is left out
    del keys["F1Tg"]                                                      # fan 1 lost its target only
    keys["F1Mx"] = ("flt ", b"\x00")                                      # and a truncated max
    got, _ = run(keys)
    assert got == [{"fan": 1, "rpm": 2400.0, "target": None, "min": 1200.0, "max": None, "mode": 1}]


def test_an_absurd_value_is_dropped_not_sent():
    got, _ = run(two_fans(F0Ac=flt(-5.0), F1Ac=flt(1e9)))
    assert got == []


def test_never_more_than_ten_fans_read():
    keys = {"FNum": ui8(200)}
    for n in range(10):
        keys["F%dAc" % n] = flt(1000.0 + n)
    got, _ = run(keys)
    assert [f["fan"] for f in got] == list(range(10))


def test_only_read_key_and_key_info_are_ever_sent():
    got, fake = run(two_fans())
    assert got and fake.sent
    assert {c for _s, c in fake.sent} <= {5, 9}
    assert {s for s, _c in fake.sent} == {2}
    assert CF.ALLOWED_CMDS == (5, 9) and CF.SELECTOR == 2


@pytest.mark.parametrize("cmd", [0, 1, 2, 3, 4, 6, 7, 8, 10, 11, 255])
def test_every_other_command_is_refused_before_it_is_sent(cmd):
    fake = FakeSMC(two_fans())
    with pytest.raises(CF.SMCError):
        CF._call(fake, cmd, "FNum")
    assert fake.sent == []


def test_the_source_never_names_the_write_command():
    src = (HERE.parent / "client" / "bloom_fans.py").read_text()
    assert "CMD_WRITE" not in src and "import subprocess" not in src and "os.system" not in src and "= 6" not in src


def test_hung_smc_is_cut_off_by_the_time_bound_and_closed():
    gate = threading.Event()
    fake = FakeSMC(two_fans(), hang=gate)
    t = time.time()
    assert CF.sample(backend=lambda: fake, timeout=0.3) is None
    assert time.time() - t < 2
    gate.set()
    for _ in range(100):
        if fake.closed:
            break
        time.sleep(0.05)
    assert fake.closed == 1                                               # the connection is still closed when the call returns


def test_open_failure_and_a_raising_backend_give_none_and_close():
    class Bad(FakeSMC):
        def open(self):
            raise OSError("no service")
    bad = Bad({})
    assert CF.sample(backend=lambda: bad) is None and bad.closed == 1

    class Boom(FakeSMC):
        def call(self, selector, data):
            raise RuntimeError("x")
    boom = Boom({})
    assert CF.sample(backend=lambda: boom) is None and boom.closed == 1

    def factory():
        raise RuntimeError("no iokit")
    assert CF.sample(backend=factory) is None


def test_off_macos_is_none_without_touching_ctypes_libraries(monkeypatch):
    monkeypatch.setattr(CF.sys, "platform", "linux")
    assert CF.sample() is None


def test_struct_is_80_bytes():
    import ctypes
    assert ctypes.sizeof(CF.KeyData) == 80


def test_status_snapshot_carries_fans_and_survives_a_failure(tmp_path):
    snap = CL.build(tmp_path, T0, lambda cmd: (1, ""), ssd=lambda: None, fans=lambda: [{"fan": 0, "rpm": 1.0}])
    assert snap["fans"] == [{"fan": 0, "rpm": 1.0}]

    def boom():
        raise RuntimeError("x")
    assert CL.build(tmp_path, T0, lambda cmd: (1, ""), ssd=lambda: None, fans=boom)["fans"] is None
    assert CL.build(tmp_path, T0, lambda cmd: (1, ""), ssd=lambda: None, fans=lambda: None)["fans"] is None


# ---- the store ----

def fan(n, rpm, target=None, mx=4800.0, mn=1200.0, mode=1):
    return {"fan": n, "rpm": rpm, "target": target, "min": mn, "max": mx, "mode": mode}


@pytest.fixture
def db():
    import sqlite3
    d = sqlite3.connect(":memory:")
    yield d
    d.close()


def count(db):
    return db.execute("SELECT count(*) FROM fan_samples").fetchone()[0]


def test_validation_drops_only_the_bad_fan(db):
    fans = [fan(0, 2000.0, 2000.0), fan(16, 2000.0), fan(-1, 2000.0), fan(1, float("nan")), fan(2, 20001.0), fan(3, 2000.0, mx=-1.0),
            fan(4, "fast"), fan(5, True), fan(6, 2000.0, mode=300), dict(fan(7, 2000.0), fan=True), "x", None,
            fan(8, float("inf")), fan(9, 1500, None, None, None, None), fan(0, 999.0)]
    got = FS.record(db, "m", fans, T0)
    assert [r["fan"] for r in got] == [0, 9]
    assert got[1]["max"] is None and got[1]["mode"] is None
    assert db.execute("SELECT fan, rpm FROM fan_samples ORDER BY fan").fetchall() == [(0, 2000.0), (9, 1500.0)]


def test_at_most_sixteen_fans(db):
    got = FS.record(db, "m", [fan(n % 16, 1000.0 + n) for n in range(40)], T0)
    assert len(got) == 16 and count(db) == 16
    assert FS.record(db, "other", [fan(99, 1.0)] * 16 + [fan(n, 1000.0) for n in range(4)], T0) is None   # only the first 16 entries are read


def test_nothing_usable_stores_nothing(db):
    for bad in (None, [], "x", {}, [{"fan": 0}], 5):
        assert FS.record(db, "m", bad, T0) is None
    assert not db.execute("SELECT name FROM sqlite_master WHERE name = 'fan_samples'").fetchone() or count(db) == 0


def test_one_sample_per_mac_per_sixty_seconds(db):
    assert FS.record(db, "m", [fan(0, 1000.0)], T0)
    assert FS.record(db, "m", [fan(0, 1100.0)], T0 + 59.9) is None
    assert FS.record(db, "m", [fan(0, 1200.0)], T0 + 60)
    assert FS.record(db, "other", [fan(0, 1300.0)], T0 + 61)               # another Mac has its own clock
    assert count(db) == 3


def test_samples_older_than_thirty_days_are_pruned(db):
    FS.record(db, "m", [fan(0, 1000.0)], T0)
    FS.record(db, "m", [fan(0, 1000.0)], T0 + 29 * 86400)
    assert count(db) == 2
    FS.record(db, "m", [fan(0, 1000.0)], T0 + 31 * 86400)
    assert db.execute("SELECT MIN(sampled_at) FROM fan_samples").fetchone()[0] == T0 + 29 * 86400


def test_influx_lines_types_and_tags():
    rows = [fan(0, 2317.5, 2317.0, 4900.0, 1200.0, 1), fan(1, 2400, None, None, None, None)]
    lines = FS.influx_lines("Mac One", rows, 1800000000)
    assert lines[0] == ("bloom_fans,fan=0,machine=Mac\\ One max=4900.0,min=1200.0,mode=1i,pct=%r,rpm=2317.5,target=2317.0 1800000000"
                        % (2317.5 / 4900.0 * 100.0))
    assert lines[1] == "bloom_fans,fan=1,machine=Mac\\ One rpm=2400.0 1800000000"      # no max: no pct; None fields left out
    assert FS.pct({"rpm": 100.0, "max": 0.0}) is None


# ---- alerts ----

def put(db, t, *fans, mid="m1"):
    for f in fans:
        FS.ensure(db)
        db.execute("INSERT OR REPLACE INTO fan_samples VALUES (?,?,?,?,?,?,?,?)",
                   (mid, t, f["fan"], f["rpm"], f["target"], f["min"], f["max"], f["mode"]))
    db.commit()


def names_of(alerts):
    return sorted((a["alert"], a["machine_id"], a.get("key")) for a in alerts)


def test_fan_low_needs_two_samples_and_a_floor(db):
    put(db, T0, fan(0, 2000.0, 2000.0))                                    # 41.7% of 4800
    now = T0 + 30
    assert FS.alerts(db, now, {"m1": 60.0}) == []                           # one sample is not enough
    put(db, T0 + 60, fan(0, 2000.0, 2000.0))
    now = T0 + 90
    got = FS.alerts(db, now, {"m1": 60.0}, {"m1": "Mac One"})
    assert names_of(got) == [("fan-low", "m1", "fan0")]
    assert "Mac One" in got[0]["text"] and "fan 0" in got[0]["text"] and "2000 rpm" in got[0]["text"] and "41.7%" in got[0]["text"]
    assert FS.alerts(db, now, {}) == [] and FS.alerts(db, now, {"other": 60.0}) == []   # fan_min_pct unset = off
    assert FS.alerts(db, now, {"m1": 40.0}) == []                           # above a 40% floor
    assert len(FS.alerts(db, now, {"m1": 60.0})) == 1                       # the same episode is still one alert


def test_fan_low_clears_when_the_fan_recovers_and_is_per_fan(db):
    put(db, T0, fan(0, 2000.0, 2000.0), fan(1, 4700.0, 4700.0))
    put(db, T0 + 60, fan(0, 2000.0, 2000.0), fan(1, 4700.0, 4700.0))
    assert names_of(FS.alerts(db, T0 + 100, {"m1": 60.0})) == [("fan-low", "m1", "fan0")]
    put(db, T0 + 120, fan(0, 4800.0, 4800.0), fan(1, 4700.0, 4700.0))
    assert FS.alerts(db, T0 + 150, {"m1": 60.0}) == []
    put(db, T0 + 180, fan(0, 1000.0, 1000.0), fan(1, 4700.0, 4700.0))      # one low sample after a good one: not yet
    assert FS.alerts(db, T0 + 200, {"m1": 60.0}) == []


def test_two_samples_closer_than_sixty_seconds_do_not_count(db):
    put(db, T0, fan(0, 2000.0, 2000.0))
    put(db, T0 + 30, fan(0, 2000.0, 2000.0))
    assert FS.alerts(db, T0 + 40, {"m1": 60.0}) == []


def test_fan_low_ignores_a_fan_without_a_max(db):
    put(db, T0, fan(0, 100.0, 100.0, mx=None))
    put(db, T0 + 60, fan(0, 100.0, 100.0, mx=None))
    assert FS.alerts(db, T0 + 90, {"m1": 60.0}) == []


def test_stale_samples_open_no_fan_alert(db):
    put(db, T0, fan(0, 50.0, 3000.0))
    put(db, T0 + 60, fan(0, 50.0, 3000.0))
    assert len(FS.alerts(db, T0 + 120, {})) == 1
    assert [a["alert"] for a in FS.alerts(db, T0 + 60 + 901, {})] == []


def test_fan_stalled_is_always_on_after_two_samples_and_clears(db):
    put(db, T0, fan(0, 50.0, 3000.0))
    assert FS.alerts(db, T0 + 10, {}) == []
    put(db, T0 + 60, fan(0, 99.0, 3000.0))
    got = FS.alerts(db, T0 + 70, {}, {"m1": "Mac One"})
    assert names_of(got) == [("fan-stalled", "m1", "fan0")]
    assert "Mac One" in got[0]["text"] and "fan 0" in got[0]["text"]
    assert len(FS.alerts(db, T0 + 80, {})) == 1
    put(db, T0 + 120, fan(0, 100.0, 3000.0))                                # 100 rpm is not under 100
    assert FS.alerts(db, T0 + 130, {}) == []


def test_fan_stalled_needs_a_real_target(db):
    put(db, T0, fan(0, 0.0, 500.0), fan(1, 0.0, None))
    put(db, T0 + 60, fan(0, 0.0, 500.0), fan(1, 0.0, None))
    assert FS.alerts(db, T0 + 70, {}) == []                                 # target must be over 500; None is not a target


def post_status(db, mid, t):
    db.execute("CREATE TABLE IF NOT EXISTS machine_now (machine_id TEXT PRIMARY KEY, received_at REAL, snapshot TEXT)")
    db.execute("INSERT OR REPLACE INTO machine_now VALUES (?,?,?)", (mid, t, "{}"))
    db.commit()


def test_fans_missing_after_fifteen_minutes_while_still_posting_and_clears(db):
    put(db, T0, fan(0, 4800.0, 4800.0))
    post_status(db, "m1", T0 + 14 * 60)
    assert FS.alerts(db, T0 + 14 * 60 + 30, {}) == []                       # only 14.5 minutes
    now = T0 + 16 * 60
    post_status(db, "m1", now - 20)
    got = FS.alerts(db, now, {}, {"m1": "Mac One"})
    assert names_of(got) == [("fans-missing", "m1", None)] and "Mac One" in got[0]["text"]
    put(db, now + 10, fan(0, 4800.0, 4800.0))                               # the sampler works again
    assert FS.alerts(db, now + 20, {}) == []


def test_fans_missing_needs_the_mac_to_still_post_and_a_sample_in_the_last_day(db):
    put(db, T0, fan(0, 4800.0, 4800.0))
    assert FS.alerts(db, T0 + 3600, {}) == []                               # no status table row: not "still posting"
    post_status(db, "m1", T0 + 2990)
    assert FS.alerts(db, T0 + 3600, {}) == []                               # last post over 10 minutes ago: the Mac is not still posting
    post_status(db, "m1", T0 + 3590)
    assert len(FS.alerts(db, T0 + 3600, {})) == 1
    post_status(db, "m1", T0 + 2 * 86400)
    assert FS.alerts(db, T0 + 2 * 86400 + 5, {}) == []                      # last fan sample is over a day old: the Mac never had a sampler lately


def test_alert_keys_differ_per_fan_and_per_alert(db):
    put(db, T0, fan(0, 50.0, 3000.0), fan(1, 50.0, 3000.0))
    put(db, T0 + 60, fan(0, 50.0, 3000.0), fan(1, 50.0, 3000.0))
    keys = [AL.alert_key(a) for a in FS.alerts(db, T0 + 70, {"m1": 60.0})]
    assert len(keys) == len(set(keys)) == 4                                 # fan-low and fan-stalled for each fan


# ---- the setting ----

def test_fan_min_pct_is_validated_and_stored(db):
    assert MPR.validate_profile({"fan_min_pct": 60}) == {} and MPR.validate_profile({"fan_min_pct": 0.5}) == {}
    assert MPR.validate_profile({"fan_min_pct": None}) == {}
    for bad in (-1, 100.5, "60", True, float("nan"), [60]):
        assert "fan_min_pct" in MPR.validate_profile({"fan_min_pct": bad}), bad
    MPR.upsert_profile(db, "m1", {"fan_min_pct": 60}, 1)
    MPR.upsert_profile(db, "m2", {"display_name": "Two"}, 1)
    assert MPR.fan_floors(db) == {"m1": 60.0}
    assert MPR.reach_settings(db)["m1"]["fan_min_pct"] == 60.0 and MPR.reach_settings(db)["m2"]["fan_min_pct"] is None
    MPR.upsert_profile(db, "m1", {"fan_min_pct": None}, 2)
    assert MPR.fan_floors(db) == {}


def test_evaluate_alerts_uses_the_profile_floor(db):
    MPR.upsert_profile(db, "m1", {"display_name": "Mac One"}, 1)
    put(db, T0, fan(0, 2000.0, 2000.0))
    put(db, T0 + 60, fan(0, 2000.0, 2000.0))
    db.execute("CREATE TABLE IF NOT EXISTS objects (machine_id TEXT, received_at REAL, kind TEXT)")
    assert not [a for a in AL.evaluate_alerts(db, T0 + 90) if a["alert"].startswith("fan")]
    MPR.upsert_profile(db, "m1", {"fan_min_pct": 60}, 2)
    got = [a for a in AL.evaluate_alerts(db, T0 + 90) if a["alert"].startswith("fan")]
    assert [a["alert"] for a in got] == ["fan-low"] and got[0]["name"] == "Mac One" and got[0]["text"].startswith("Mac One:")


# ---- the route ----

def snap(fans=None, **extra):
    d = {"darkbloom": {"state": "idle"}}
    if fans is not None:
        d["fans"] = fans
    d.update(extra)
    return json.dumps(d).encode()


def test_status_post_stores_fans_rate_limits_and_serves_them(web, monkeypatch):  # noqa: F811
    monkeypatch.setenv("BLOOM_INFLUX_URL", "http://influx.test:8086")
    assert web("POST", "/v1/status/now", snap([fan(0, 2317.5, 2317.0, 4900.0, 1200.0, 1)]), "mac1-token")[0] == 200
    assert web.db.execute("SELECT machine_id, fan, rpm, max, mode FROM fan_samples").fetchall() == [("mac1", 0, 2317.5, 4900.0, 1)]
    assert web("POST", "/v1/status/now", snap([fan(0, 2000.0)]), "mac1-token")[0] == 200
    assert count(web.db) == 1                                               # inside 60 s: not stored again
    lines = [r[0] for r in web.db.execute("SELECT line FROM influx_outbox") if r[0].startswith("bloom_fans")]
    assert len(lines) == 1 and "fan=0" in lines[0] and "rpm=2317.5" in lines[0] and "mode=1i" in lines[0]
    [m] = json.loads(web("GET", "/v1/status/now")[2])["machines"]
    assert m["fans"]["fans"][0]["rpm"] == 2317.5 and m["fans"]["fans"][0]["pct"] == round(2317.5 / 4900.0 * 100, 1)


def test_old_clients_and_bad_parts_change_nothing_and_never_fail_the_post(web):  # noqa: F811
    assert web("POST", "/v1/status/now", snap(), "mac1-token")[0] == 200
    for bad in ("x", 5, {"a": 1}, [None, "x", {"fan": "z"}], [{"fan": 0, "rpm": "9"}]):
        assert web("POST", "/v1/status/now", snap(bad), "mac1-token")[0] == 200
    assert not web.db.execute("SELECT name FROM sqlite_master WHERE name = 'fan_samples'").fetchone() or count(web.db) == 0
    [m] = json.loads(web("GET", "/v1/status/now")[2])["machines"]
    assert m["fans"] is None


def test_doctor_lines(tmp_path):
    import sqlite3
    d = sqlite3.connect(str(tmp_path / "index.sqlite"))
    MPR.upsert_profile(d, "m1", {"display_name": "Mac One"}, 1)
    put(d, T0, fan(0, 2317.5, 2317.0, 4900.0), fan(1, 2400.0, 2400.0, 4800.0))
    d.close()
    got = dict(DOC.fan_lines(tmp_path, ["m1", "m2"], T0 + 125))
    assert got["Mac One"] == "fan 0 2318 rpm (47%), fan 1 2400 rpm (50%), 2 min ago"
    assert "no fan samples" in got["m2"]
    assert dict(DOC.fan_lines(tmp_path / "nowhere", ["m1"], T0)) == {"m1": "no data yet"}
