"""New token for a machine that Settings lists only because it has a profile (no token record yet)."""
import hashlib
import json

import bloom_ingest as I
import bloom_settings as BS
from server_fixture import post_object, web  # noqa: F401

H = {"Host": "ledger.test", "Origin": "http://ledger.test"}


def rows(web):
    return {m["id"]: m for m in json.loads(web("GET", "/v1/settings")[2])["machines"]}


def test_a_machine_with_only_a_profile_gets_its_first_token(web):
    profile = b'{"id": "studio-lease", "display_name": "Lease", "model": "Test-Model 1"}'
    assert web("POST", "/v1/settings/machines/profile", profile, headers=H)[0] == 200
    assert rows(web)["studio-lease"]["status"] == "not-reporting-yet", "Settings lists it, with a New token button"
    status, _, out = web("POST", "/v1/settings/machines/rotate", b'{"id": "studio-lease"}', headers=H)
    reply = json.loads(out)
    assert status == 200 and reply["id"] == "studio-lease" and reply["pair_code"], reply
    assert post_object(web, reply["token"]) == 201, "the new token can ingest"
    assert rows(web)["studio-lease"]["profile"]["display_name"] == "Lease", "its profile is untouched"


def test_an_id_with_no_profile_and_no_token_is_still_unknown(web):
    assert web("POST", "/v1/settings/machines/rotate", b'{"id": "ghost"}', headers=H)[0] == 404
    assert "ghost" not in rows(web)


def test_a_removed_machine_is_refused_until_its_profile_is_saved_again(web):
    token = json.loads(web("POST", "/v1/settings/machines", b'{"id": "m1"}', headers=H)[2])["token"]
    assert web("POST", "/v1/settings/machines/remove", b'{"id": "m1"}', headers=H)[0] == 200
    assert web("POST", "/v1/settings/machines/rotate", b'{"id": "m1"}', headers=H)[0] == 404, "removed stays removed"
    assert web("POST", "/v1/settings/machines/profile", b'{"id": "m1", "display_name": "Back"}', headers=H)[0] == 200
    new = json.loads(web("POST", "/v1/settings/machines/rotate", b'{"id": "m1"}', headers=H)[2])["token"]
    assert post_object(web, token) == 401 and post_object(web, new) == 201, "only the new token works"


def test_a_legacy_id_brought_back_by_a_profile_keeps_its_old_hash_dead(tmp_path):
    tok_path, mpath = tmp_path / "bloom_tokens", tmp_path / "machines.json"
    tok_path.write_text("mac-a %s\n" % hashlib.sha256(b"old-token-123").hexdigest())
    BS.revoke_machine(mpath, "mac-a")
    new = BS.rotate_machine(mpath, "mac-a", 5, {"mac-a"}, {"mac-a"})
    assert I.load_tokens(tok_path, mpath) == {hashlib.sha256(new.encode()).hexdigest(): "mac-a"}
