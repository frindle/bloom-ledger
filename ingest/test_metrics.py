"""Darkbloom /metrics copy: the Prometheus parser, POST /v1/status/metrics, and the client's scrape step."""
import io
import plistlib
import sys
import urllib.error
from pathlib import Path

import bloom_metrics_store as M
from server_fixture import web  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "client"))
import bloom_now as CL  # noqa: E402

SAMPLE = """# TYPE mlx_server_requests_total counter
mlx_server_requests_total 230
# TYPE mlx_server_uptime_seconds gauge
mlx_server_uptime_seconds 1714.5
mtp_enabled{model="Qwen3.5-9B"} 1
kv_backend_info{backend="paged"} 1
# TYPE wait histogram
provider_admission_admission_wait_seconds_bucket{le="0.5"} 3
provider_admission_admission_wait_seconds_bucket{le="+Inf"} 4
provider_admission_admission_wait_seconds_sum 1.5
provider_admission_admission_wait_seconds_count 4

"""


def tags(sample):
    return sample[1]


def test_counter_gauge_histogram_info():
    got, drop = M.parse(SAMPLE)
    assert drop == {} and len(got) == 8
    by = {(n, tuple(sorted(t.items()))): v for n, t, v in got}
    assert by[("mlx_server_requests_total", ())] == 230.0
    assert by[("kv_backend_info", (("backend", "paged"),))] == 1.0
    assert by[("provider_admission_admission_wait_seconds_bucket", (("le", "+Inf"),))] == 4.0
    assert all(isinstance(v, float) for _, _, v in got)


def test_escapes_nan_inf_timestamps_and_malformed():
    text = ('a{k="x\\"y\\\\z\\nq"} 1 1700000000\nb NaN\nc +Inf\nd -Inf\ne{k="1"} oops\nf{k="unterminated} 1\ng{k=1} 1\n'
            '9bad 1\nh{k="\\t"} 1\n')
    got, drop = M.parse(text)
    assert [(n, t) for n, t, _ in got] == [("a", {"k": 'x"y\\z\nq'.replace("\n", " ")})]
    assert drop == {"non_finite": 3, "malformed": 5}


def test_label_names_and_values():
    got, _ = M.parse('a{machine="m",time="t",_x="1",__name__="n",empty="",ok="1"} 2\n')
    assert got[0][1] == {"label_machine": "m", "label_time": "t", "label_x": "1", "label__name__": "n", "ok": "1"}


def test_caps_are_counted_and_logged():
    many = "".join("s%d 1\n" % i for i in range(M.MAX_SAMPLES + 5))
    got, drop = M.parse(many)
    assert len(got) == M.MAX_SAMPLES and drop == {"over_sample_cap": 5}
    labels = ",".join('k%d="v"' % i for i in range(M.MAX_LABELS + 1))
    got, drop = M.parse("a{%s} 1\nb{k=\"%s\"} 1\nc{%s=\"v\"} 1\nd 1\n" % (labels, "v" * (M.MAX_VALUE + 1), "k" * (M.MAX_KEY + 1)))
    assert [n for n, _, _ in got] == ["d"] and drop == {"too_many_labels": 1, "label_too_long": 2}


def test_line_protocol_is_valid_for_awkward_values():
    [ln] = M.influx_lines("Mac one", [("a", {"k": 'a b,c=d"e\\f'}, 2.0)], 1700000000)
    assert ln == 'darkbloom_metrics,k=a\\ b\\,c\\=d"e\\\\f,machine=Mac\\ one a=2.0 1700000000'
    [ln] = M.influx_lines("m", [("n", {}, 3.0)], 5)
    assert ln == "darkbloom_metrics,machine=m n=3.0 5"   # a float, never "3i"


def outbox(db):
    return [r[0] for r in db.execute("SELECT line FROM influx_outbox ORDER BY id")]


def test_endpoint(web, monkeypatch):  # noqa: F811
    monkeypatch.setenv("BLOOM_INFLUX_URL", "http://influx.test:8086")
    monkeypatch.setattr(M, "_last", {})
    path = "/v1/status/metrics"
    assert web("POST", path, SAMPLE.encode())[0] == 401
    assert web("POST", path, SAMPLE.encode(), "wrong")[0] == 401
    assert web("POST", path, b"x" * (M.MAX_BODY + 1), "mac1-token")[0] == 413
    assert web("POST", path, b"# nothing\nnot a sample\n", "mac1-token")[0] == 400
    code, _, body = web("POST", path, (SAMPLE + "bad line\n").encode(), "mac1-token")
    assert code == 200 and b'"queued": 8' in body.replace(b'":8', b'": 8')
    lines = outbox(web.db)
    assert len(lines) == 8 and all(l.startswith("darkbloom_metrics,") and ",machine=mac1" in l for l in lines)
    assert len({l.rsplit(" ", 1)[1] for l in lines}) == 1
    assert any('le=+Inf' in l and "_bucket=4.0 " in l for l in lines)
    assert any("metrics mac1 dropped malformed=1" in m for m in web.lines)
    assert web("POST", path, SAMPLE.encode(), "mac1-token")[0] == 200   # inside the gap: accepted, not queued
    assert len(outbox(web.db)) == 8
    M._last["mac1"] -= M.MIN_GAP_S + 1
    assert web("POST", path, SAMPLE.encode(), "mac1-token")[0] == 200
    assert len(outbox(web.db)) == 16


def test_influx_off_queues_nothing(web, monkeypatch):  # noqa: F811
    monkeypatch.delenv("BLOOM_INFLUX_URL", raising=False)
    monkeypatch.setattr(M, "_last", {})
    assert web("POST", "/v1/status/metrics", SAMPLE.encode(), "mac1-token")[0] == 200
    assert not web.db.execute("SELECT name FROM sqlite_master WHERE name = 'influx_outbox'").fetchone() or not outbox(web.db)


# ---- client ----

def plist(tmp_path, args):
    p = tmp_path / "p.plist"
    p.write_bytes(plistlib.dumps({"ProgramArguments": args}))
    return str(p)


def test_metrics_url(tmp_path):
    assert CL.metrics_url(plist(tmp_path, ["x", "serve"])) == "http://127.0.0.1:8000/metrics"
    assert CL.metrics_url(plist(tmp_path, ["x", "--bind", "0.0.0.0", "--port", "8123"])) == "http://127.0.0.1:8123/metrics"
    assert CL.metrics_url(plist(tmp_path, ["x", "--bind=::", "--port=9"])) == "http://127.0.0.1:9/metrics"
    assert CL.metrics_url(plist(tmp_path, ["x", "--bind", "::1"])) == "http://[::1]:8000/metrics"
    assert CL.metrics_url(plist(tmp_path, ["x", "--bind", "evil.example/x"])) is None
    assert CL.metrics_url(plist(tmp_path, ["x", "--port", "99999"])) is None
    assert CL.metrics_url(str(tmp_path / "missing.plist")) is None


class Resp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_send_metrics_token_stays_local_and_failures_are_quiet(tmp_path, capsys):
    (tmp_path / "local_token").write_text("LOCALSECRET\n")
    pl = plist(tmp_path, ["x", "--port", "8123"])
    seen = []

    def opener(req, timeout=None):
        seen.append((req.full_url, req.get_header("Authorization"), req.data))
        return Resp(SAMPLE.encode())
    assert CL.send_metrics(tmp_path, "http://ledger.test", "machine-tok", opener, pl) is True
    assert seen[0][:2] == ("http://127.0.0.1:8123/metrics", "Bearer LOCALSECRET")
    assert seen[1] == ("http://ledger.test/v1/status/metrics", "Bearer machine-tok", SAMPLE.encode())

    def refused(req, timeout=None):
        raise urllib.error.URLError(ConnectionRefusedError())
    assert CL.send_metrics(tmp_path, "http://ledger.test", "t", refused, pl) is False

    def boom(req, timeout=None):
        raise RuntimeError("LOCALSECRET")
    assert CL.send_metrics(tmp_path, "http://ledger.test", "t", boom, pl) is False
    assert CL.send_metrics(tmp_path / "nodir", "http://ledger.test", "t", opener, pl) is False
    assert CL.send_metrics(tmp_path, "http://ledger.test", "t", opener, str(tmp_path / "none")) is False
    err = capsys.readouterr().err
    assert "LOCALSECRET" not in err and err.count("\n") == 1


# ---- review fixes ----

def test_label_collision_value_grammar_and_split():
    got, drop = M.parse('a{machine="m",label_machine="z"} 1\na{_x="1",label_x="2"} 1\na 1_0\na ١٢\na{k="p q"} 3\n')
    assert drop == {"label_collision": 2, "malformed": 2}
    assert got == [("a", {"k": "p\u2028q"}, 3.0)]


def test_series_cap_is_counted(monkeypatch):
    monkeypatch.setattr(M, "MAX_SERIES", 100)
    seen = set()
    text = "".join('a{id="%d"} 1\n' % i for i in range(M.MAX_SERIES + 5))
    got, drop = M.parse(text, seen)
    assert len(got) == M.MAX_SERIES and drop == {"over_series_cap": 5}
    assert len(M.parse('a{id="0"} 2\n', seen)[0]) == 1   # a known series still passes


def test_queue_lines_is_one_commit(monkeypatch):
    import sqlite3
    import bloom_influx as IFX
    monkeypatch.setenv("BLOOM_INFLUX_URL", "http://influx.test:8086")
    db = sqlite3.connect(":memory:")
    commits = []
    class Spy:
        def __getattr__(self, n):
            return getattr(db, n)
        def commit(self):
            commits.append(1)
            db.commit()
    assert IFX.queue_lines(Spy(), ["m a=1 1"] * 50) and len(commits) == 1
    assert db.execute("SELECT COUNT(*) FROM influx_outbox").fetchone()[0] == 50


def test_outbox_drops_a_rejected_batch_but_keeps_a_failing_one(monkeypatch):
    import sqlite3
    import threading
    import bloom_influx as IFX
    db = sqlite3.connect(":memory:")
    IFX.ensure(db)
    db.execute("INSERT INTO influx_outbox (line) VALUES ('x')")
    db.commit()

    class C:
        def __init__(self, code):
            self.code = code
        def write(self, lines):
            e = IFX.InfluxError("HTTP")
            e.code = self.code
            raise e
    import pytest
    for code in (503, 401, 403, 404, 429):   # never drop points over a bad token, missing bucket or outage
        with pytest.raises(IFX.InfluxError):
            IFX._send_outbox(db, threading.Lock(), C(code))
    assert db.execute("SELECT COUNT(*) FROM influx_outbox").fetchone()[0] == 1
    assert IFX._send_outbox(db, threading.Lock(), C(422)) == 1
    assert db.execute("SELECT COUNT(*) FROM influx_outbox").fetchone()[0] == 0


def test_send_metrics_total_deadline_and_quiet_ledger_errors(tmp_path, capsys, monkeypatch):
    (tmp_path / "local_token").write_text("LOCALSECRET\n")
    pl = plist(tmp_path, ["x"])
    clock = [0.0]
    monkeypatch.setattr(CL.time, "monotonic", lambda: clock[0])

    class Drip(Resp):
        def read(self, n=-1):
            clock[0] += 2.0   # a byte every 2 s: each read is inside the socket timeout
            return b"x"
    assert CL.send_metrics(tmp_path, "http://l.test", "t", lambda r, timeout=None: Drip(), pl) is False
    assert clock[0] <= 2 * CL.METRICS_TIMEOUT_S

    def opener(req, timeout=None):
        if req.full_url.endswith("/metrics") and "ledger" not in req.full_url:
            return Resp(SAMPLE.encode())
        raise urllib.error.HTTPError(req.full_url, 503, "x", {}, None)
    assert CL.send_metrics(tmp_path, "http://ledger.test", "t", opener, pl) is False
    assert capsys.readouterr().err == ""
