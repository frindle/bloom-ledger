"""bloom-ledger settings: dynamic machine tokens, admin auth and the settings view (stdlib only).

Dynamic tokens live in <data>/machines.json (mode 0600, hashes only, never a plaintext token):
  {"machines": {"<id>": {"hash": "<sha256 hex of the token>", "created": <unix time>}}, "revoked": ["<id>", ...]}
The read-only docker secret bloom_tokens stays the base set; bloom_ingest.load_tokens merges both.
There is no admin key: server.py guards every write with the LAN write guard. Nothing here logs a token or a body."""


def read_machines(path):
    try:
        import json
        with open(path) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {"machines": {}, "revoked": []}
        machines = data.get("machines", {})
        revoked = data.get("revoked", [])
        if not isinstance(machines, dict):
            machines = {}
        if not isinstance(revoked, list):
            revoked = []
        else:
            revoked = [r for r in revoked if isinstance(r, str)]
        return {"machines": machines, "revoked": revoked}
    except Exception:
        return {"machines": {}, "revoked": []}


def write_machines(path, data):
    import json
    import os
    import tempfile
    dirn = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=dirn, suffix=".tmp")
    try:
        os.write(fd, json.dumps(data).encode())
        os.close(fd)
        fd = -1
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            if fd >= 0:
                os.close(fd)
        except Exception:
            pass
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


def add_machine(path, machine_id, now):
    import hashlib
    import json
    import secrets
    import bloom_ingest
    if not isinstance(machine_id, str) or not bloom_ingest.MID_RE.match(machine_id):
        raise ValueError(f"invalid machine_id: {machine_id!r}")
    data = read_machines(path)
    if machine_id in data["machines"]:
        raise ValueError(f"duplicate machine_id: {machine_id!r}")
    token = secrets.token_urlsafe(32)
    h = hashlib.sha256(token.encode()).hexdigest()
    data["machines"][machine_id] = {"hash": h, "created": now}
    if machine_id in data["revoked"]:
        data["revoked"].remove(machine_id)
    write_machines(path, data)
    return token


def rotate_machine(path, machine_id, now, legacy_ids=(), profile_ids=()):
    """New token for a machine. A machine known only from the read-only bloom_tokens file is adopted: it gets a
    machines.json entry marked "adopted", and load_tokens then ignores its old hash.

    profile_ids: machines with an active profile. Settings lists those even when they have no token yet (lease or
    purchase details saved before the Mac is set up, or saved again after a removal), so this is where such a
    machine gets its first token; that also lifts an earlier removal, as Add a machine does."""
    import hashlib
    import json
    import secrets
    import bloom_ingest
    if not isinstance(machine_id, str) or not bloom_ingest.MID_RE.match(machine_id):
        raise ValueError(f"invalid machine_id: {machine_id!r}")
    data = read_machines(path)
    if machine_id not in data["machines"]:
        legacy = machine_id in legacy_ids
        if machine_id in profile_ids:
            if machine_id in data["revoked"]:
                data["revoked"].remove(machine_id)
        elif not legacy or machine_id in data["revoked"]:
            raise ValueError(f"unknown machine_id: {machine_id!r}")
        data["machines"][machine_id] = {"created": now}
        if legacy:  # its bloom_tokens hash must stay dead once the id is no longer revoked
            data["machines"][machine_id]["adopted"] = True
    token = secrets.token_urlsafe(32)
    h = hashlib.sha256(token.encode()).hexdigest()
    data["machines"][machine_id]["hash"] = h
    data["machines"][machine_id]["rotated"] = now
    write_machines(path, data)
    return token


def revoke_machine(path, machine_id):
    import json
    import bloom_ingest
    if not isinstance(machine_id, str) or not bloom_ingest.MID_RE.match(machine_id):
        raise ValueError(f"invalid machine_id: {machine_id!r}")
    data = read_machines(path)
    if machine_id in data["machines"]:
        del data["machines"][machine_id]
    if machine_id not in data["revoked"]:
        data["revoked"].append(machine_id)
    data["revoked"] = sorted(set(data["revoked"]))
    write_machines(path, data)
    return None

def admin_post(path, headers, body, machines_path, now, legacy_ids=(), profile_ids=()):
    import json
    import bloom_ingest
    if path == "/v1/settings/machines":
        try:
            data = json.loads(body)
        except Exception:
            return (400, {"error": "bad request"})
        if not isinstance(data, dict):
            return (400, {"error": "bad request"})
        mid = data.get("id")
        if not isinstance(mid, str) or not bloom_ingest.MID_RE.match(mid):
            return (400, {"error": "bad request"})
        try:
            token = add_machine(machines_path, mid, now)
        except ValueError:
            return (409, {"error": "machine exists"})
        return (201, {"id": mid, "token": token})
    elif path == "/v1/settings/machines/rotate":
        try:
            data = json.loads(body)
        except Exception:
            return (400, {"error": "bad request"})
        if not isinstance(data, dict):
            return (400, {"error": "bad request"})
        mid = data.get("id")
        if not isinstance(mid, str) or not bloom_ingest.MID_RE.match(mid):
            return (400, {"error": "bad request"})
        try:
            token = rotate_machine(machines_path, mid, now, legacy_ids, profile_ids)
        except ValueError:
            return (404, {"error": "unknown machine"})
        return (200, {"id": mid, "token": token})
    elif path == "/v1/settings/machines/revoke":
        try:
            data = json.loads(body)
        except Exception:
            return (400, {"error": "bad request"})
        if not isinstance(data, dict):
            return (400, {"error": "bad request"})
        mid = data.get("id")
        if not isinstance(mid, str) or not bloom_ingest.MID_RE.match(mid):
            return (400, {"error": "bad request"})
        revoke_machine(machines_path, mid)
        return (200, {"id": mid, "revoked": True})
    else:
        return (404, {"error": "not found"})


def machine_rows(db, root, now, extra_ids):
    import bloom_ingest_ledger
    import bloom_ledger
    import bloom_machine_profiles
    profiles = bloom_machine_profiles.list_profiles(db)
    rows = []
    for mid, cnt, last in db.execute(
        "SELECT machine_id, COUNT(*), MAX(received_at) FROM objects GROUP BY machine_id"
    ).fetchall():
        led_dir = bloom_ingest_ledger.ledger_dir(root, mid)
        days_sealed = len(bloom_ledger.load_manifests(led_dir))
        since = now - float(last)
        if since <= 1800:
            status = "reporting"
        else:
            status = "silent"
        rows.append({
            "id": mid,
            "last_seen": int(last),
            "objects": cnt,
            "days_sealed": days_sealed,
            "status": status,
        })
    existing = {r["id"] for r in rows}
    for eid in extra_ids:
        if eid not in existing:
            rows.append({
                "id": eid,
                "last_seen": None,
                "objects": 0,
                "days_sealed": 0,
                "status": "not-reporting-yet",
            })
            existing.add(eid)
    for pid, prof in profiles.items():
        if pid not in existing and prof["active"]:
            rows.append({"id": pid, "last_seen": None, "objects": 0, "days_sealed": 0, "status": "not-reporting-yet"})
    for r in rows:
        prof = profiles.get(r["id"])
        if prof is None:
            continue
        r["profile"] = {k: prof[k] for k in ("display_name", "model", "lease_start", "lease_monthly_cents", "acquisition", "in_service", "purchase_cents")}
        if not prof["active"] and r["id"] not in extra_ids:
            r["status"] = "removed"
    rows.sort(key=lambda r: r["id"])
    return rows


def ledger_health(db, root, now, version):
    from pathlib import Path
    total = 0
    for f in Path(root).rglob("*"):
        if f.is_file():
            total += f.stat().st_size
    count = db.execute("SELECT COUNT(*) FROM objects").fetchone()[0]
    return {"version": version, "time": int(now), "data_bytes": total, "objects": count}

