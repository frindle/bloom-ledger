"""Fan speeds: the read-only SMC reader on a fake SMC (no IOKit), the status post part, the store and its limits, the Influx
points, the three alerts, the fan_min_pct setting, the doctor lines and the /v1 value. Fake data only."""
import json
import ctypes
import struct
import types
import sys
import threading
import time
from pathlib import Path

import pytest

import bloom_alerts as AL
import bloom_doctor as DOC
import bloom_fans_store as FS
import bloom_machine_profiles as MPR
import bloom_now_store as NOW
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
            if req.info.size != len(raw):   # a read must say how many bytes it wants (read_key passes info.size)
                out.result = 0x84
                return bytes(bytearray(out))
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
    assert len(FS.alerts(db, T0 + 150, {"m1": 60.0})) == 1                  # one good sample does not close it
    put(db, T0 + 180, fan(0, 4800.0, 4800.0), fan(1, 4700.0, 4700.0))      # two good samples in a row do
    assert FS.alerts(db, T0 + 200, {"m1": 60.0}) == []
    put(db, T0 + 240, fan(0, 1000.0, 1000.0), fan(1, 4700.0, 4700.0))      # one low sample after good ones: not yet
    assert FS.alerts(db, T0 + 260, {"m1": 60.0}) == []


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


def post_status(db, mid, t, body=None):
    """A status post as the Mac sends it, through NOW.post (a dict body, default one that carries "fans": []); a str body
    is stored as the raw snapshot text."""
    if isinstance(body, str):
        db.execute("CREATE TABLE IF NOT EXISTS machine_now (machine_id TEXT PRIMARY KEY, received_at REAL, snapshot TEXT)")
        db.execute("INSERT OR REPLACE INTO machine_now VALUES (?,?,?)", (mid, t, body))
        db.commit()
        return
    body = {"fans": []} if body is None else body
    status, _ = NOW.post(db, mid, json.dumps(dict(body, darkbloom={"state": "idle"})), t)
    assert status == 200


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


# ---- round 1 fixes ----

def test_one_stalled_sample_does_not_open_fan_stalled(db):
    put(db, T0, fan(0, 2000.0, 2000.0))
    put(db, T0 + 60, fan(0, 10.0, 3000.0))                                  # only the newest sample is stalled
    assert FS.alerts(db, T0 + 70, {}) == []
    put(db, T0 + 120, fan(0, 10.0, 3000.0))
    assert names_of(FS.alerts(db, T0 + 130, {})) == [("fan-stalled", "m1", "fan0")]


def test_a_fan_hovering_at_the_floor_is_one_open_episode_not_a_flap(db):
    floor = {"m1": 60.0}                                                    # 60% of 4800 = 2880 rpm
    seq = [2000, 2000, 3000, 2000, 3000, 2000, 3000, 2000]                  # low, low, then alternating around the floor
    states = []
    for i, rpm in enumerate(seq):
        put(db, T0 + 60 * i, fan(0, float(rpm), float(rpm)))
        states.append(len(FS.alerts(db, T0 + 60 * i + 5, floor)))
    assert states == [0, 1, 1, 1, 1, 1, 1, 1]                               # opened once, never closed or reopened
    put(db, T0 + 60 * 8, fan(0, 3000.0, 3000.0))                            # one good sample is not enough to close it
    assert len(FS.alerts(db, T0 + 60 * 8 + 5, floor)) == 1
    put(db, T0 + 60 * 9, fan(0, 3000.0, 3000.0))                            # two in a row close it
    assert FS.alerts(db, T0 + 60 * 9 + 5, floor) == []


def test_a_fan_alternating_around_the_floor_never_opens(db):
    for i, rpm in enumerate([3000, 2000] * 6):
        put(db, T0 + 60 * i, fan(0, float(rpm), float(rpm)))
        assert FS.alerts(db, T0 + 60 * i + 5, {"m1": 60.0}) == []


def test_fans_missing_only_for_a_client_that_sends_fans(db):
    put(db, T0, fan(0, 4800.0, 4800.0))
    now = T0 + 16 * 60
    post_status(db, "m1", now - 20, {"v": 1})                               # rolled back to a client with no "fans" key
    assert FS.alerts(db, now, {}) == []
    for snap in ({"fans": None}, {"fans": []}, {"fans": [{"fan": 0, "rpm": 1.0}]}):                         # a new client whose read failed or found no fans
        post_status(db, "m1", now - 20, snap)
        assert names_of(FS.alerts(db, now, {})) == [("fans-missing", "m1", None)], snap
    post_status(db, "m1", now - 20, "not json")                             # unreadable status keeps the old behaviour
    assert len(FS.alerts(db, now, {})) == 1


def test_a_mac_that_stopped_posting_raises_no_fans_missing(db):
    put(db, T0, fan(0, 4800.0, 4800.0))
    post_status(db, "m1", T0 + 60)
    assert FS.alerts(db, T0 + 3600, {}) == []


def test_alerts_scan_only_per_mac_indexed(db):
    FS.ensure(db)
    for m in range(5):
        put(db, T0, fan(0, 4800.0, 4800.0), mid="mac%d" % m)
    assert list(FS._machines(db)) == ["mac%d" % m for m in range(5)]
    plans = [r[3] for r in db.execute("EXPLAIN QUERY PLAN SELECT machine_id FROM fan_samples WHERE machine_id > 'a'"
                                      " ORDER BY machine_id LIMIT 1")]
    assert plans and all("USING" in p and "TEMP B-TREE" not in p for p in plans)


def _old_alerts(db, now, floors):
    """The previous implementation (two whole-index scans), kept as the reference for the stalled / missing results."""
    out = []
    for (mid,) in db.execute("SELECT DISTINCT machine_id FROM fan_samples ORDER BY machine_id").fetchall():
        two = FS._recent(db, mid, 2)
        if two and now - two[0][0] <= FS.FRESH_S and len(two) == 2 and two[0][0] - two[1][0] >= FS.MIN_GAP_S:
            (_t1, new), (_t0, old) = two
            for n in sorted(new):
                if n in old and all(r["rpm"] is not None and r["target"] is not None and r["rpm"] < FS.STALL_RPM
                                    and r["target"] > FS.STALL_TARGET for r in (new[n], old[n])):
                    out.append(("fan-stalled", mid, n))
    for (mid,) in db.execute("SELECT machine_id FROM fan_samples GROUP BY machine_id HAVING MAX(sampled_at) > ? AND MAX(sampled_at) <= ?"
                             " ORDER BY machine_id", (now - FS.DAY, now - FS.MISSING_S)).fetchall():
        got = db.execute("SELECT received_at FROM machine_now WHERE machine_id = ?", (mid,)).fetchone()
        if got and now - got[0] <= FS.STILL_POSTING_S:
            out.append(("fans-missing", mid, None))
    return out


def test_new_alerts_equal_the_old_scan_on_random_data(db):
    import random
    rng = random.Random(7)
    for m in range(12):
        mid = "mac%02d" % m
        t = T0
        for _ in range(rng.randint(0, 8)):
            t += rng.choice([30, 60, 90, 600, 1200])
            rows = [fan(n, rng.choice([0.0, 50.0, 2000.0, 4000.0]), rng.choice([None, 300.0, 3000.0])) for n in range(rng.randint(1, 2))]
            put(db, t, *rows, mid=mid)
        if rng.random() < 0.8:
            post_status(db, mid, t + rng.choice([5, 400, 2000]), rng.choice([{"fans": []}, {"fans": None}]))
    for now in (T0 + 100, T0 + 1500, T0 + 5000, T0 + 90000):
        new = sorted((a["alert"], a["machine_id"], a.get("fan")) for a in FS.alerts(db, now, {}))
        assert new == sorted(_old_alerts(db, now, {})), now


# ---- IOKitBackend against a fake CDLL ----

class _Fn:
    """A callable that also takes restype / argtypes, like a ctypes function pointer."""
    def __init__(self, fn, owner):
        self.fn, self.owner = fn, owner

    def __call__(self, *a):
        return self.fn(self.owner, *a)


class FakeIOKit:
    def __init__(self, service=7, conn=9, open_rc=0):
        self.service, self.conn, self.open_rc, self.calls = service, conn, open_rc, []
        for name in ("IOServiceMatching", "IOServiceGetMatchingService", "IOServiceOpen", "IOServiceClose", "IOObjectRelease",
                     "IOConnectCallStructMethod"):
            setattr(self, name, _Fn(getattr(type(self), name), self))

    def IOServiceMatching(self, name):
        self.calls.append(("matching", name))
        return 1

    def IOServiceGetMatchingService(self, port, match):
        self.calls.append(("get", port))
        return self.service

    def IOServiceOpen(self, service, task, typ, byref_conn):
        self.calls.append(("open", service, typ))
        if self.open_rc == 0:
            byref_conn._obj.value = self.conn
        return self.open_rc

    def IOServiceClose(self, conn):
        self.calls.append(("close", conn))
        return 0

    def IOObjectRelease(self, obj):
        self.calls.append(("release", obj))
        return 0

    def IOConnectCallStructMethod(self, conn, selector, inbuf, insize, outbuf, byref_size):
        self.calls.append(("struct", conn, selector, insize))
        out = CF.KeyData()
        out.info.size = 4
        ctypes.memmove(outbuf, ctypes.addressof(out), ctypes.sizeof(out))
        byref_size._obj.value = ctypes.sizeof(out)
        return 0


@pytest.fixture
def iokit(monkeypatch):
    fake = FakeIOKit()

    class U32(ctypes.c_uint32):
        @classmethod
        def in_dll(cls, lib, name):
            return cls(1)

    shim = types.SimpleNamespace(**{k: getattr(ctypes, k) for k in dir(ctypes) if not k.startswith("__")})
    shim.CDLL = lambda path: fake if "IOKit" in path else types.SimpleNamespace()
    shim.c_uint32 = U32
    monkeypatch.setattr(CF, "ctypes", shim)
    return fake


def kinds(fake):
    return [c[0] for c in fake.calls]


def test_iokit_backend_releases_the_service_and_closes_the_connection(iokit):
    b = CF.IOKitBackend()
    b.open()
    assert ("release", 7) in iokit.calls                                    # the matching service is released after open
    assert kinds(iokit).index("release") > kinds(iokit).index("open")
    assert len(b.call(CF.SELECTOR, bytes(80))) == 80
    assert ("struct", 9, 2, 80) in iokit.calls
    b.close()
    assert ("close", 9) in iokit.calls
    b.close()
    assert kinds(iokit).count("close") == 1                                 # a second close sends nothing


def test_iokit_backend_releases_the_service_when_open_fails(iokit):
    iokit.open_rc = 5
    b = CF.IOKitBackend()
    with pytest.raises(CF.SMCError):
        b.open()
    assert ("release", 7) in iokit.calls and "close" not in kinds(iokit)


def test_iokit_backend_refuses_any_other_selector_and_a_closed_connection(iokit):
    b = CF.IOKitBackend()
    with pytest.raises(CF.SMCError):
        b.call(CF.SELECTOR, bytes(80))                                      # not open yet
    b.open()
    for sel in (0, 1, 3, 5, 2 ** 31):
        with pytest.raises(CF.SMCError):
            b.call(sel, bytes(80))
    assert "struct" not in kinds(iokit)
    b.close()
    with pytest.raises(CF.SMCError):
        b.call(CF.SELECTOR, bytes(80))


def test_read_key_sends_the_key_size_from_key_info():
    got, fake = run(two_fans())
    assert got and got[0]["rpm"] == 2317.5                                  # FakeSMC refuses a read whose size is not info.size


def test_fans_missing_end_to_end_through_the_status_post(db):
    put(db, T0, fan(0, 4800.0, 4800.0), mid="new")
    put(db, T0, fan(0, 4800.0, 4800.0), mid="old")
    now = T0 + 16 * 60
    post_status(db, "new", T0, {"fans": [{"fan": 0, "rpm": 4800.0}]})     # a Mac whose posts carried fans, then the samples stopped
    post_status(db, "new", now - 20, {"fans": []})
    post_status(db, "old", now - 20, {"v": 1})                              # a client that never sent fans
    assert "fans" not in json.loads(db.execute("SELECT snapshot FROM machine_now WHERE machine_id = 'new'").fetchone()[0])
    assert names_of(FS.alerts(db, now, {})) == [("fans-missing", "new", None)]


def test_a_snapshot_stored_before_the_marker_raises_nothing(db):
    put(db, T0, fan(0, 4800.0, 4800.0))
    post_status(db, "m1", T0 + 16 * 60 - 20, '{"darkbloom": {"state": "idle"}}')
    assert FS.alerts(db, T0 + 16 * 60, {}) == []


def test_fan_low_does_not_count_samples_from_before_a_long_gap(db):
    put(db, T0, fan(0, 2000.0, 2000.0))
    put(db, T0 + 60, fan(0, 2000.0, 2000.0))                                # low, then the Mac sleeps for two hours
    put(db, T0 + 7200, fan(0, 2000.0, 2000.0))
    assert FS.alerts(db, T0 + 7210, {"m1": 60.0}) == []                     # one sample after the gap: not yet
    put(db, T0 + 7260, fan(0, 2000.0, 2000.0))
    assert names_of(FS.alerts(db, T0 + 7270, {"m1": 60.0})) == [("fan-low", "m1", "fan0")]
    # the gap also ends the look when it sits between a mixed pair and the low pair before it
    put(db, T0 + 10000, fan(0, 2000.0, 2000.0))
    put(db, T0 + 10060, fan(0, 2000.0, 2000.0))
    put(db, T0 + 10120, fan(0, 4800.0, 4800.0))
    put(db, T0 + 20000, fan(0, 2000.0, 2000.0))
    put(db, T0 + 20060, fan(0, 4800.0, 4800.0))
    assert FS.alerts(db, T0 + 20070, {"m1": 60.0}) == []


def test_fan_low_text_matches_the_samples_it_was_raised_for(db):
    put(db, T0, fan(0, 2000.0, 2000.0))
    put(db, T0 + 60, fan(0, 2000.0, 2000.0))
    put(db, T0 + 120, fan(0, 4800.0, 4800.0))                               # back over the floor, one sample: still open
    got = FS.alerts(db, T0 + 130, {"m1": 60.0})
    assert len(got) == 1 and "under the" not in got[0]["text"] and "back at 4800 rpm" in got[0]["text"]
    assert "100%" in got[0]["text"] and "60%" in got[0]["text"]
    put(db, T0 + 180, fan(0, 2000.0, 2000.0))                               # low again: the original wording
    put(db, T0 + 240, fan(0, 2000.0, 2000.0))
    got = FS.alerts(db, T0 + 250, {"m1": 60.0})
    assert len(got) == 1 and "2000 rpm" in got[0]["text"] and "under the 60%" in got[0]["text"]


def test_fan_low_look_back_ends_at_a_middle_sample_that_lacks_the_fan(db):
    # newest first: low, high (a mixed pair decides nothing), then a sample without fan 1, then two low ones. The look ends at
    # the sample without the fan (return False); skipping over it (continue) would wrongly find the low pair behind it.
    put(db, T0, fan(1, 2000.0, 2000.0), fan(0, 4800.0, 4800.0))
    put(db, T0 + 60, fan(1, 2000.0, 2000.0), fan(0, 4800.0, 4800.0))
    put(db, T0 + 120, fan(0, 4800.0, 4800.0))
    put(db, T0 + 180, fan(1, 4800.0, 4800.0), fan(0, 4800.0, 4800.0))
    put(db, T0 + 240, fan(1, 2000.0, 2000.0), fan(0, 4800.0, 4800.0))
    assert [a for a in FS.alerts(db, T0 + 250, {"m1": 60.0}) if a["key"] == "fan1"] == []
