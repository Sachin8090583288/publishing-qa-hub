"""Front-door tests: the hub is password-gated like Blog QA Checker, while the
Google Sheet keeps working through its own token (no browser session)."""
import json
import sys

sys.path.insert(0, "/home/user/qa-hub")
import app as hub  # noqa: E402


def _client():
    hub.app.config["TESTING"] = True
    return hub.app.test_client()


def _login(c, password=None):
    return c.post("/login", data={"password": password or hub.TEAM_PASSWORD})


def test_pages_are_gated_until_login():
    c = _client()
    r = c.get("/")
    assert r.status_code == 200, r.status_code
    body = r.get_data(as_text=True)
    assert "Team password" in body, "should serve the login screen"
    assert "Check a post with both tools" not in body, "dashboard leaked"

    api = c.get("/api/history")
    assert api.status_code == 401, api.status_code
    assert api.get_json().get("login_url") == "/login"


def test_token_bearing_endpoints_are_gated():
    """The ready-to-paste script contains the queue token — never serve it
    (or the CSV exports) to an anonymous visitor."""
    c = _client()
    for path in ("/api/appscript-ready.gs", "/api/appscript.gs",
                 "/api/checklist.tsv", "/api/export.csv?mode=runs",
                 "/api/sync-config"):
        r = c.get(path)
        assert r.status_code == 401, (path, r.status_code)
        assert hub.load_sync_cfg()["queue_token"] not in r.get_data(as_text=True), path


def test_health_stays_open():
    c = _client()
    r = c.get("/health")
    assert r.status_code == 200, r.status_code
    assert r.get_json().get("ok") is True


def test_wrong_password_is_rejected():
    c = _client()
    r = _login(c, "not-the-password")
    assert r.status_code == 401, r.status_code
    assert "Wrong password" in r.get_data(as_text=True)
    assert c.get("/api/history").status_code == 401, "session must stay locked"

    j = c.post("/login", json={"password": "nope"})
    assert j.status_code == 401 and j.get_json().get("error"), j.status_code


def test_correct_password_opens_everything():
    c = _client()
    r = _login(c)
    assert r.status_code == 302, r.status_code
    assert r.headers["Location"].endswith("/"), r.headers
    assert c.get("/api/history").status_code == 200
    body = c.get("/").get_data(as_text=True)
    assert "Check a post with both tools" in body, "dashboard should render"
    assert "Log out" in body, "header should offer a way out"
    # the token is now available to the logged-in operator
    ready = c.get("/api/appscript-ready.gs")
    assert ready.status_code == 200
    assert hub.load_sync_cfg()["queue_token"] in ready.get_data(as_text=True)


def test_json_login_for_scripts():
    c = _client()
    r = c.post("/login", json={"password": hub.TEAM_PASSWORD})
    assert r.status_code == 200 and r.get_json().get("ok") is True, r.status_code
    assert c.get("/api/history").status_code == 200


def test_logout_locks_again():
    c = _client()
    _login(c)
    assert c.get("/api/history").status_code == 200
    out = c.get("/logout")
    assert out.status_code == 302 and out.headers["Location"].endswith("/login")
    assert c.get("/api/history").status_code == 401
    assert "Team password" in c.get("/").get_data(as_text=True)


def test_sheet_sync_needs_no_session_only_its_token():
    """The Apps Script runs inside Google — it can never hold a browser cookie."""
    c = _client()
    tok = hub.load_sync_cfg()["queue_token"]
    assert c.get("/api/sync-queue").status_code == 403, "token must still be required"
    assert c.get("/api/sync-queue?token=nope").status_code == 403
    ok = c.get(f"/api/sync-queue?token={tok}")
    assert ok.status_code == 200, ok.status_code
    assert "count" in ok.get_json()
    ack = c.post("/api/sync-ack", json={"token": tok, "ids": [], "errors": []})
    assert ack.status_code == 200, ack.status_code


def test_queue_token_env_override_survives_config_rewrites():
    """Production sets QA_QUEUE_TOKEN so a redeploy can't rotate the secret."""
    original_env = hub.QUEUE_TOKEN_ENV
    with open(hub.SYNC_CFG_PATH) as fh:
        before = json.load(fh)
    hub.QUEUE_TOKEN_ENV = "0" * 32
    try:
        assert hub.load_sync_cfg()["queue_token"] == "0" * 32
        # a config save while the override is active must not drop it
        hub.save_sync_cfg(hub.load_sync_cfg())
        assert hub.load_sync_cfg()["queue_token"] == "0" * 32, "env token must win"
    finally:
        hub.QUEUE_TOKEN_ENV = original_env
        with open(hub.SYNC_CFG_PATH, "w") as fh:
            json.dump(before, fh, indent=1)
    assert hub.load_sync_cfg()["queue_token"] == before["queue_token"], "restore real token"
    assert hub.load_sync_cfg()["auto_sync"] == bool(before.get("auto_sync")), "restore config"


if __name__ == "__main__":
    import traceback

    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    passed = failed = 0
    for name, fn in tests:
        try:
            fn()
            passed += 1
            print(f"  PASS  {name}")
        except Exception:
            failed += 1
            print(f"  FAIL  {name}")
            traceback.print_exc()
    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
