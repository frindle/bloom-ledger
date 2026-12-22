"""Darkbloom provider metrics: each Mac's client sends the provider's Prometheus text (GET /metrics, read locally) with its Now
job, and every sample is queued for Influx as measurement `darkbloom_metrics`: tags `machine` (the Mac's name, as bloom_fans and
bloom_status use) plus the sample's labels; the field is the sample name, always a float; the timestamp is the server's receive
time (second precision), the same for every sample of one post. Exposition timestamps are ignored. Nothing is kept in the ledger's
own tables, so with the Influx copy off a post is checked and dropped.

Limits, none silent (one log line per post says what was dropped): at most MAX_SAMPLES samples, MAX_LABELS labels, MAX_KEY and
MAX_VALUE characters per label key and value; malformed lines, NaN and infinite values are skipped and counted. At most one post per
Mac per MIN_GAP_S is queued (the rest get 200 and are not queued). A post with no sample at all is a 400."""
import math
import re

import bloom_influx as IFX

MAX_BODY = 65536
MAX_SAMPLES = 2000
MAX_LABELS = 16
MAX_KEY = 64
MAX_VALUE = 200
MIN_GAP_S = 50
MAX_SERIES = 5000   # distinct label sets per Mac (this process); beyond it new series are dropped and counted

_NAME = re.compile(r"[A-Za-z_:][A-Za-z0-9_:]*")
_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ESC = {"\\": "\\", '"': '"', "n": "\n"}
_VALUE = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?|[+-]?(?:Inf|NaN)", re.I)   # not Python float()'s wider grammar
_series = {}   # machine id -> set of (name, tags) seen
_last = {}   # machine id -> time of its last queued post (this process only: a restart allows one extra post)


def _labels(s, i):
    """Parse `k="v",...}` from index i. Returns (labels, index after the closing brace) or None when malformed."""
    out = []
    while True:
        while i < len(s) and s[i] == " ":
            i += 1
        if i < len(s) and s[i] == "}":
            return out, i + 1
        m = _KEY.match(s, i)
        if not m or s[m.end():m.end() + 2] != '="':
            return None
        i, v = m.end() + 2, []
        while i < len(s) and s[i] != '"':
            if s[i] == "\\":
                if i + 1 >= len(s) or s[i + 1] not in _ESC:
                    return None
                v.append(_ESC[s[i + 1]])
                i += 2
            else:
                v.append(s[i])
                i += 1
        if i >= len(s):
            return None
        out.append((m.group(), "".join(v)))
        i += 1
        while i < len(s) and s[i] == " ":
            i += 1
        if i < len(s) and s[i] == ",":
            i += 1
        elif i >= len(s) or s[i] != "}":
            return None


def _tag_key(k):
    return "label" + k if k.startswith("_") else "label_" + k if k in ("machine", "time") else k


def _clean(v):
    """Line protocol cannot hold a newline in a tag; control characters become a space."""
    return re.sub(r"[\x00-\x1f\x7f]", " ", v)


def parse(text, seen=None):
    """([(name, {tag: value}, float)], {reason: count}) from Prometheus text."""
    out, drop = [], {}
    seen = set() if seen is None else seen

    def no(why):
        drop[why] = drop.get(why, 0) + 1

    for raw in text.split("\n"):
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        if len(out) >= MAX_SAMPLES:
            no("over_sample_cap")
            continue
        m = _NAME.match(s)
        if not m or m.group().startswith("_"):
            no("malformed")
            continue
        labels, i = [], m.end()
        if s[i:i + 1] == "{":
            got = _labels(s, i + 1)
            if got is None:
                no("malformed")
                continue
            labels, i = got
        rest = s[i:].split()
        if not rest or len(rest) > 2 or s[i:i + 1] not in (" ", "\t"):
            no("malformed")
            continue
        if not _VALUE.fullmatch(rest[0]):
            no("malformed")
            continue
        v = float(rest[0])
        if not math.isfinite(v):
            no("non_finite")
            continue
        if len(labels) > MAX_LABELS:
            no("too_many_labels")
            continue
        if any(len(k) > MAX_KEY or len(x) > MAX_VALUE for k, x in labels):
            no("label_too_long")
            continue
        tags, clash = {}, False
        for k, x in labels:
            if x != "":
                clash = clash or _tag_key(k) in tags   # e.g. `machine` renamed onto an existing `label_machine`
                tags[_tag_key(k)] = _clean(x)
        if clash:
            no("label_collision")
            continue
        key = (m.group(), tuple(sorted(tags.items())))
        if key not in seen and len(seen) >= MAX_SERIES:
            no("over_series_cap")
            continue
        seen.add(key)
        out.append((m.group(), tags, v))
    return out, drop


def influx_lines(machine_name, samples, ts):
    out = []
    for name, tags, v in samples:
        ln = IFX.line("darkbloom_metrics", dict(tags, machine=machine_name), {name: (v, "f")}, ts)
        if ln:
            out.append(ln)
    return out


def record(db, machine_id, body, now, log=print):
    """(status, reply) for POST /v1/status/metrics: the raw exposition text. Queues the lines when the Influx copy is on."""
    if len(body) > MAX_BODY:
        return 413, {"error": "too large"}
    last = _last.get(machine_id)
    if last is not None and 0 <= now - last < MIN_GAP_S:
        return 200, {"ok": True, "queued": 0, "skipped": "rate"}
    samples, drop = parse(body.decode("utf-8", "replace"), _series.setdefault(machine_id, set()))
    if drop:
        log("metrics %s dropped %s" % (machine_id, ", ".join("%s=%d" % kv for kv in sorted(drop.items()))))
    if not samples:
        return 400, {"error": "no samples"}
    lines = influx_lines(IFX.tag_name(db, machine_id), samples, int(now))
    _last[machine_id] = now
    if IFX.queue_lines(db, lines):
        # queue_status trims the outbox only now and then; a metrics post is big, so trim here as well
        db.execute("DELETE FROM influx_outbox WHERE id <= (SELECT MAX(id) FROM influx_outbox) - ?", (IFX.MAX_OUTBOX,))
        db.commit()
    return 200, {"ok": True, "queued": len(lines), "dropped": sum(drop.values())}
