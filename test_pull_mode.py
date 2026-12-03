"""Regression tests for pull mode: the token-protected sync queue + ack.

The sheet (running inside the Workspace domain) pulls pending runs from
/api/sync-queue and acknowledges them at /api/sync-ack. The shared secret
token is the only authentication, so it must be enforced strictly.
"""
import json
import sys

sys.path.insert(0, "/home/user/qa-hub")
import app as hub  # noqa: E402


def _client():
    hub.app.config["TESTING"] = True
    c = hub.app.test_client()
    # the hub has a team-password front door; /api/sync-config is behind it
    c.post("/login", data={"password": hub.TEAM_PASSWORD})
    return c


def _pending_run(url="https://example.com/pull-mode-test"):
    qa = {"ok": False, "error": "The page returned an error (HTTP 404)."}
    frame = {"error": "The publisher returned HTTP 404."}
    merged = hub.combine(qa, frame, url=url)
    return hub.save_run(url, qa, frame, merged)


def test_queue_rejects_missing_and_bad_token():
    c = _client()
    rid = _pending_run()
    assert c.get("/api/sync-queue").status_code == 403
    assert c.get("/api/sync-queue?token=nope").status_code == 403
    assert c.get("/api/sync-queue?token=").status_code == 403
    hub.delete_run(rid)


def test_queue_returns_only_unsynced_runs_with_payload():
    c = _client()
    rid = _pending_run()
    tok = hub.load_sync_cfg()["queue_token"]
    r = c.get(f"/api/sync-queue?token={tok}")
    assert r.status_code == 200
    data = r.get_json()
    ids = [i["run_id"] for i in data["items"]]
    assert rid in ids, ids
    item = next(i for i in data["items"] if i["run_id"] == rid)
    # the sheet needs the full contract: verdict + per-area groups
    for key in ("url", "verdict", "score", "coverage", "checked_at",
                "reasons", "fixes", "fix_total", "groups"):
        assert key in item, key
    assert item["groups"]["reachability"]["status"] == "Fail"

    # mark it synced -> it must leave the queue
    hub.mark_sync(rid, True, "")
    data2 = c.get(f"/api/sync-queue?token={tok}").get_json()
    assert rid not in [i["run_id"] for i in data2["items"]]
    hub.delete_run(rid)


def test_ack_marks_runs_synced_and_requires_token():
    c = _client()
    rid = _pending_run()
    tok = hub.load_sync_cfg()["queue_token"]
    bad = c.post("/api/sync-ack", json={"token": "nope", "ids": [rid]})
    assert bad.status_code == 403
    assert hub.get_run(rid)["sheet_synced"] == 0

    ok = c.post("/api/sync-ack", json={"token": tok, "ids": [rid, 999999]})
    assert ok.status_code == 200
    body = ok.get_json()
    assert body["acked"] == 1, body          # unknown id must not crash or count
    assert hub.get_run(rid)["sheet_synced"] == 1
    hub.delete_run(rid)


def test_token_survives_config_saves_and_is_exposed_to_dashboard():
    c = _client()
    tok = hub.load_sync_cfg()["queue_token"]
    assert len(tok) == 32
    c.post("/api/sync-config", json={"appscript_url": "", "auto_sync": True})
    assert hub.load_sync_cfg()["queue_token"] == tok      # not rotated by saves
    assert c.get("/api/sync-config").get_json()["queue_token"] == tok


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
