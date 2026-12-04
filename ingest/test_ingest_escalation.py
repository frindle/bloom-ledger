"""Escalation wiring for earnings-line parse failures: shape only is posted, nothing when off. Fake data only."""
import json

import bloom_accounting_index as A
import bloom_escalate as ESC
import bloom_ingest as I

ON = {"ESCALATION_QUEUE_URL": "https://queue.example.com", "ESCALATION_QUEUE_TOKEN": "tok", "ESCALATION_REPO": "owner/repo"}


def row(i, **kw):
    d = {"_id": i, "created_at": "2026-10-20T12:00:00Z", "amount_micro_usd": 100, "model": "Sample", "job_id": "j" + i}
    d.update(kw)
    return json.dumps(d)


def mk(tmp_path):
    db = I.open_db(tmp_path / "i.sqlite")
    A.create_schema(db)
    return db


def test_off_posts_nothing_and_result_is_unchanged(tmp_path, monkeypatch):
    for k in ON:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(A, "_reporter", None)
    posted = []
    monkeypatch.setattr(ESC, "_default_post", lambda *a: posted.append(a) or 201)
    assert A.store_earnings(mk(tmp_path), "m1", "a" * 64, row("L1") + "\nnot json at all\n") == (1, 1)
    assert posted == []


def test_bad_line_posts_keys_and_types_only(tmp_path, monkeypatch):
    for k, v in ON.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(A, "_reporter", None)
    posted = []
    monkeypatch.setattr(ESC, "_default_post", lambda url, headers, body, timeout: posted.append((url, json.loads(body))) or 201)
    bad = row("L2", amount_micro_usd=-5, model="Sample secret model")
    assert A.store_earnings(mk(tmp_path), "m1", "b" * 64, row("L1") + "\n" + bad + "\n" + bad + "\n") == (1, 2)
    assert len(posted) == 1                      # one report per payload, however many lines were bad
    url, body = posted[0]
    assert url == "https://queue.example.com/api/escalations"
    assert (body["component"], body["error_class"], body["signal"]) == ("darkbloom-ingest", "parse", "amount-invalid")
    text = json.dumps(body)
    assert "secret" not in text and "Sample" not in text and "-5" not in text
    assert "amount_micro_usd: number" in body["fixture"]["text"]


def test_signals_for_each_rejection():
    sig = lambda e: A._bad_line_signal(json.dumps(e) if not isinstance(e, str) else e)[0]  # noqa: E731
    assert sig("junk") == "line-not-json"
    assert sig([1]) == "line-not-object"
    assert sig({"_id": "a", "created_at": "bad", "amount_micro_usd": 1}) == "created-at-unparseable"
    assert sig({"_id": "a", "created_at": "2026-10-20T12:00:00Z", "amount_micro_usd": "1"}) == "amount-invalid"
    assert sig({"created_at": "2026-10-20T12:00:00Z", "amount_micro_usd": 1}) == "id-missing"
