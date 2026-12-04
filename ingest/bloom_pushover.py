"""Pushover settings, alert pushes and the /v1/notify relay (stdlib only).

The app token and user key are pasted into Settings and kept in <data>/pushover.json (mode 0600, written atomically).
They are write-only: nothing here returns, logs or echoes either value. Saved values win; the PUSHOVER_TOKEN and
PUSHOVER_USER env vars are only a fallback when nothing is saved. Errors carry an exception type name, never a value."""
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request

import bloom_alerts as AL

FILE = "pushover.json"
URL = "https://api.pushover.net/1/messages.json"
SHAPE = re.compile(r"[A-Za-z0-9]{30}")
ALERT_CAP = 10          # alert pushes per hour, all alerts together
NOTIFY_CAP = 30         # relay messages per hour, per machine
HOUR = 3600
MAX_TITLE, MAX_MESSAGE = 100, 1000
_lock = threading.Lock()
_alert_times = []
_notify_times = {}


def _read(root):
    try:
        data = json.loads((root / FILE).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(root, data):
    path = root / FILE
    tmp = root / (FILE + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(data, sort_keys=True))
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _saved(root):
    d = _read(root)
    t, u = d.get("token"), d.get("user")
    return (t, u, d) if isinstance(t, str) and isinstance(u, str) and SHAPE.fullmatch(t) and SHAPE.fullmatch(u) else (None, None, d)


def resolve(root, env_token="", env_user=""):
    """(token, user): the saved pair, else the env pair, else ("", "")."""
    t, u, _ = _saved(root)
    if t:
        return t, u
    return (env_token, env_user) if env_token and env_user else ("", "")


def valid(value):
    return isinstance(value, str) and SHAPE.fullmatch(value.strip()) is not None


def save(root, token, user, now=None):
    """Store both values. ValueError (a fixed message, no value in it) when either has the wrong shape."""
    if not (valid(token) and valid(user)):
        raise ValueError("Both values must be 30 letters or digits.")
    d = _read(root)
    _write(root, {"token": token.strip(), "user": user.strip(), "saved_at": int(now or time.time()),
                  "send_alerts": d.get("send_alerts") is not False})


def clear(root):
    try:
        (root / FILE).unlink()
    except FileNotFoundError:
        pass


def set_alerts(root, on):
    """Turn alert pushes on or off. Keeps the saved keys (if any)."""
    d = _read(root)
    d["send_alerts"] = bool(on)
    _write(root, d)


def alerts_on(root):
    return _read(root).get("send_alerts") is not False


def status(root, env_token="", env_user=""):
    """What the Settings page may see: never a token or key."""
    t, _u, d = _saved(root)
    if t:
        src, saved_at = "saved", d.get("saved_at") if isinstance(d.get("saved_at"), int) else None
    else:
        src, saved_at = ("env" if env_token and env_user else None), None
    return {"configured": src is not None, "source": src, "saved_at": saved_at, "send_alerts": alerts_on(root)}


def send(token, user, title, body, priority=None, opener=urllib.request.urlopen, url=None):
    fields = {"token": token, "user": user, "title": title, "message": body}
    if priority:
        fields["priority"] = int(priority)
    if url:
        fields["url"] = url
        fields["url_title"] = "Open"
    opener(urllib.request.Request(URL, data=urllib.parse.urlencode(fields).encode(), method="POST"), timeout=15).close()


def _recent(times, now):
    times[:] = [t for t in times if now - t < HOUR]
    return times


def alert_message(a):
    who = a.get("name") or a.get("machine_id") or ""
    text = a.get("text")
    if not text:
        age = a.get("age_s")
        text = f"{who}: {a['alert']}" + (f" ({int(age) // 60} min)" if isinstance(age, int) else "")
    return f"{a['alert']} {who}".strip(), text


def push_new_alerts(root, prev_keys, alerts, env_token="", env_user="", now=None, sender=None, log=lambda m: None):
    """One push per alert whose key was not open on the previous pass. `prev_keys` None (first pass after a start) sends
    nothing: that pass only records what is already open. At most ALERT_CAP pushes an hour; the rest are dropped.
    Never raises. Returns how many were sent."""
    sent = 0
    try:
        if prev_keys is None or not alerts_on(root):
            return 0
        token, user = resolve(root, env_token, env_user)
        if not token:
            return 0
        now = time.time() if now is None else now
        sender = sender or send
        seen = set(prev_keys)
        for a in sorted(alerts, key=AL.alert_key):
            if AL.alert_key(a) in seen:
                continue
            with _lock:
                if len(_recent(_alert_times, now)) >= ALERT_CAP:
                    log("alert push failed: cap of %d an hour reached, dropped" % ALERT_CAP)   # "failed" so the error digest sees it
                    continue
                _alert_times.append(now)
            title, body = alert_message(a)
            try:
                sender(token, user, title[:250], body[:1024])
                sent += 1
            except Exception as e:  # noqa: BLE001 - a Pushover failure must never break the scheduler
                log(f"alert push failed {type(e).__name__}")
    except Exception as e:  # noqa: BLE001
        log(f"alert push error {type(e).__name__}")
    return sent


def push_one(root, title, body, url=None, env_token="", env_user="", now=None, sender=None, log=lambda m: None, budget=None):
    """One push that counts against the shared per-hour cap, or against `budget` (a (times list, cap) pair owned by the caller)
    instead of it. Returns "sent", "off" (alert pushes are off or Pushover is not
    configured: nothing to retry), "capped" or "failed" (try again later). `url` is passed to the sender only when set."""
    try:
        if not alerts_on(root):
            return "off"
        token, user = resolve(root, env_token, env_user)
        if not token:
            return "off"
        now = time.time() if now is None else now
        times, cap = budget if budget else (_alert_times, ALERT_CAP)
        with _lock:
            if len(_recent(times, now)) >= cap:
                log("alert push failed: cap of %d an hour reached, deferred" % cap)
                return "capped"
            times.append(now)
        (sender or send)(token, user, title[:250], body[:1024], **({"url": url} if url else {}))
        return "sent"
    except Exception as e:  # noqa: BLE001
        log(f"alert push failed {type(e).__name__}")
        return "failed"


def settings_post(root, path, raw, env_token="", env_user="", sender=None, now=None):
    """POST /v1/settings/pushover[/clear|/alerts|/test] -> (status, body). Bodies never hold a token or key."""
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return 400, {"error": "bad request"}
    sub = path[len("/v1/settings/pushover"):]
    if sub == "":
        try:
            save(root, body.get("token"), body.get("user"), now)
        except ValueError as e:
            return 400, {"error": str(e)}
    elif sub == "/clear":
        clear(root)
    elif sub == "/alerts":
        if not isinstance(body.get("on"), bool):
            return 400, {"error": "bad request"}
        set_alerts(root, body["on"])
    elif sub == "/test":
        token, user = resolve(root, env_token, env_user)
        if not token:
            return 400, {"error": "pushover not configured"}
        try:
            (sender or send)(token, user, "bloom-ledger", "Test notification: Pushover is working.")
        except Exception as e:  # noqa: BLE001
            return 502, {"error": "pushover send failed", "type": type(e).__name__}
    else:
        return 404, {"error": "not found"}
    return 200, dict(status(root, env_token, env_user), ok=True)


def notify_post(root, machine_id, name, raw, env_token="", env_user="", sender=None, now=None):
    """POST /v1/notify for an already-authorized Mac -> (status, body). The body is never logged by the caller."""
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return 400, {"error": "bad request"}
    title, message, prio = body.get("title"), body.get("message"), body.get("priority", 0)
    if not isinstance(title, str) or not title.strip() or len(title) > MAX_TITLE:
        return 400, {"error": "title must be 1 to %d characters" % MAX_TITLE}
    if not isinstance(message, str) or not message.strip() or len(message) > MAX_MESSAGE:
        return 400, {"error": "message must be 1 to %d characters" % MAX_MESSAGE}
    if isinstance(prio, bool) or not isinstance(prio, int) or not -1 <= prio <= 1:
        return 400, {"error": "priority must be -1, 0 or 1"}
    token, user = resolve(root, env_token, env_user)
    if not token:
        return 503, {"error": "pushover not configured"}
    now = time.time() if now is None else now
    with _lock:
        times = _recent(_notify_times.setdefault(machine_id, []), now)
        if len(times) >= NOTIFY_CAP:
            return 429, {"error": "rate limit: %d an hour" % NOTIFY_CAP}
        times.append(now)
    title = title.strip()
    who = (name or machine_id).strip()
    if who and who.lower() not in title.lower():
        title = f"{who}: {title}"
    try:
        (sender or send)(token, user, title[:250], message, prio)
    except Exception as e:  # noqa: BLE001
        return 502, {"error": "pushover send failed", "type": type(e).__name__}
    return 200, {"ok": True}
