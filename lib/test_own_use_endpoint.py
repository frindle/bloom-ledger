"""Own-use attribution: discovered local API port, LAN peers, configurable queue lanes."""
import datetime as dt
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bloom_power_lib as L  # noqa: E402

HDR = "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME\n"


def ln(cmd, pid, name):
    return f"{cmd} {pid} u 5u IPv4 0x1 0t0 TCP {name} (ESTABLISHED)\n"


def test_lan_server_end_counts_once():
    t = HDR + ln("darkbloom", 9, "192.0.2.10:8001->198.51.100.7:50000") + ln("darkbloom", 9, "192.0.2.10:8001->198.51.100.7:50001")
    got = L.parse_lsof_clients(t, 8001)
    assert got == [("lan-peer", "")]
    assert L.detect_other_work([], got) == ["local-endpoint-client:lan-peer"]
    assert "198.51.100" not in repr(got)


def test_loopback_server_end_not_double_counted():
    t = HDR + ln("darkbloom", 9, "127.0.0.1:8001->127.0.0.1:50000") + ln("curl", 5, "127.0.0.1:50000->127.0.0.1:8001") \
        + ln("darkbloom", 9, "[::1]:8001->[::1]:50002") + ln("darkbloom", 9, "[::ffff:127.0.0.1]:8001->[::ffff:127.0.0.1]:50003")
    assert L.parse_lsof_clients(t, 8001) == [("curl", "5")]


def test_different_port_ignored_and_default_unchanged():
    t = HDR + ln("darkbloom", 9, "192.0.2.10:8001->198.51.100.7:50000")
    assert L.parse_lsof_clients(t, 8000) == []
    old = HDR + ln("python3", 4, "127.0.0.1:50000->127.0.0.1:8000")
    assert L.parse_lsof_clients(old, 8000) == [("python3", "4")]
    assert L.parse_lsof_clients(HDR + ln("darkbloom", 9, "192.0.2.10:50000->198.51.100.7:8001"), 8001) == []


def test_ipv6_lan_peer():
    t = HDR + ln("darkbloom", 9, "[2001:db8::1]:8001->[2001:db8::2]:50000")
    assert L.parse_lsof_clients(t, 8001) == [("lan-peer", "")]


def test_endpoint_discovery(tmp_path, monkeypatch):
    monkeypatch.delenv("BLOOM_DBK_LOCAL_PORT", raising=False)
    f = tmp_path / "local.json"
    assert L.dbk_local_endpoint(f) == ("127.0.0.1", 8000)           # missing
    f.write_text("{not json")
    assert L.dbk_local_endpoint(f) == ("127.0.0.1", 8000)           # corrupt
    f.write_text("[1]")
    assert L.dbk_local_endpoint(f) == ("127.0.0.1", 8000)
    f.write_text(json.dumps({"base_url": "http://192.0.2.10:8001/v1"}))
    assert L.dbk_local_endpoint(f) == ("192.0.2.10", 8001)
    f.write_text(json.dumps({"base_url": "http://[::1]:8002/v1"}))
    assert L.dbk_local_endpoint(f) == ("::1", 8002)
    f.write_text(json.dumps({"base_url": "http://127.0.0.1/v1"}))
    assert L.dbk_local_endpoint(f) == ("127.0.0.1", 8000)
    monkeypatch.setenv("BLOOM_DBK_LOCAL_PORT", "8123")
    assert L.dbk_local_endpoint(f)[1] == 8123
    monkeypatch.setenv("BLOOM_DBK_LOCAL_PORT", "junk")
    assert L.dbk_local_endpoint(f)[1] == 8000


def test_windows_port_and_lanes(tmp_path, monkeypatch):
    monkeypatch.setattr(L, "DBK_LOCAL_JSON", tmp_path / "none.json")
    monkeypatch.delenv("BLOOM_DBK_LOCAL_PORT", raising=False)
    monkeypatch.delenv("BLOOM_QUEUE_LANES", raising=False)
    log = tmp_path / "job.log"
    log.write_text("x")
    now = dt.datetime.now(dt.timezone.utc)
    st = (now - dt.timedelta(minutes=5)).isoformat()
    os.utime(log, (now.timestamp(), now.timestamp()))
    month = now.strftime("%Y-%m")
    m = tmp_path / "m.jsonl"
    m.write_text(json.dumps({"timestamp": now.isoformat(), "host": "192.0.2.10:8001", "wall_time_s": 60}) + "\n")
    q = tmp_path / "q.json"
    q.write_text(json.dumps({"jobs": [{"status": "done", "lane": "studio", "launched_at": st, "log_path": str(log)}]}))
    assert L.load_own_windows(month, m, q) == []
    monkeypatch.setenv("BLOOM_DBK_LOCAL_PORT", "8001")
    monkeypatch.setenv("BLOOM_QUEUE_LANES", "studio, other")
    assert [w["source"] for w in L.load_own_windows(month, m, q)] == ["queue", "metrics"] or \
        sorted(w["source"] for w in L.load_own_windows(month, m, q)) == ["metrics", "queue"]


def test_metrics_port_is_matched_whole(tmp_path, monkeypatch):
    monkeypatch.setattr(L, "DBK_LOCAL_JSON", tmp_path / "none.json")
    monkeypatch.delenv("BLOOM_QUEUE_LANES", raising=False)
    now = dt.datetime.now(dt.timezone.utc)
    m = tmp_path / "m.jsonl"
    m.write_text("".join(json.dumps({"timestamp": now.isoformat(), "host": h, "wall_time_s": 60}) + "\n"
                         for h in ("192.0.2.10:8000", "192.0.2.10:12345", "http://192.0.2.10:80/v1", "192.0.2.10:80")))
    monkeypatch.setenv("BLOOM_DBK_LOCAL_PORT", "80")
    assert len(L.load_own_windows(now.strftime("%Y-%m"), m, tmp_path / "none-q.json")) == 2
    monkeypatch.setenv("BLOOM_DBK_LOCAL_PORT", "1234")
    assert L.load_own_windows(now.strftime("%Y-%m"), m, tmp_path / "none-q.json") == []
