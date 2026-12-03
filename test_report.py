"""Native-style full reports: /report/<id> (print/PDF page) and /api/history/<id>.md.

The hub stores each tool's RAW report, so the integration can reproduce the
exact tables both tools show on their own (Framecheck's image table with alt
text / relevance / placement / dimensions, Blog QA's per-check lists) plus the
same three exports: Markdown, CSV, Print/PDF.
"""
import sys

sys.path.insert(0, "/home/user/qa-hub")
import app as hub  # noqa: E402

URL = "https://example.com/report-test-article"


def _qa():
    return {"ok": True, "verdict": "Needs fixes", "score": 88, "title": "Report Test",
            "checks": [{
                "num": 1, "key": "meta", "name": "Title & meta", "status": "warn",
                "summary": "Mostly good.",
                "issues": [{"level": "warn", "msg": "Meta description is short.",
                            "how": "Extend it to 120+ characters.", "location": "<head>",
                            "rule": "meta_short", "scope": "post"}],
                "site_issues": [], "data": {},
            }],
            "tips": [], "site_wide": [], "counts": {}}


def _frame():
    return {"app": "framecheck", "article_title": "Report Test", "article_url": URL,
            "ai_reviewed": 1, "ai_message": "", "scope_note": "Likely editorial images only.",
            "summary": {"image_count": 1, "dimensions_failed": 0, "size_failed": 0,
                        "missing_alt": 0, "manual_visual": 1, "small_graphics_filtered": 0},
            "images": [{
                "ordinal": 1, "is_featured": True, "heading": "Report Test",
                "alt": "a bread photo on a board",
                "heading_relevance": {"status": "pass", "note": "clearly shows bread"},
                "alt_relevance": {"status": "manual", "note": "visual comparison needed"},
                "dimensions": {"status": "pass", "note": "exact 16:9"},
                "file_size": {"status": "pass", "note": "under the limit"},
                "placement": {"status": "pass", "note": "after the primary heading"},
                "native": {"url": "https://example.com/a.png", "width": 1920,
                           "height": 1080, "format": "PNG", "bytes": 12345},
                "webp": {"url": "https://example.com/a.webp", "width": 1920, "height": 1080},
            }]}


def _run():
    qa, frame = _qa(), _frame()
    merged = hub.combine(qa, frame, url=URL)
    merged["qa_title"] = "Report Test"
    return hub.save_run(URL, qa, frame, merged)


def _client(logged_in=True):
    hub.app.config["TESTING"] = True
    c = hub.app.test_client()
    if logged_in:
        c.post("/login", data={"password": hub.TEAM_PASSWORD})
    return c


def test_report_page_mirrors_both_tools():
    c = _client()
    rid = _run()
    try:
        r = c.get(f"/report/{rid}")
        assert r.status_code == 200, r.status_code
        body = r.get_data(as_text=True)
        for marker in ("Report Test", "Fix-first list", "Blog QA Checker",
                       "Framecheck / audit", "Heading–image relevance",
                       "Exact published alt text", "Placement / structure",
                       "Dimensions / 16:9", "File size / 2 MB limit",
                       "a bread photo on a board", "1920 × 1080",
                       "Download Markdown", "Print / Save PDF", "window.print()"):
            assert marker in body, marker
        assert "https://example.com/a.png" in body, "native source link missing"
    finally:
        hub.delete_run(rid)


def test_markdown_export_shape():
    c = _client()
    rid = _run()
    try:
        r = c.get(f"/api/history/{rid}.md")
        assert r.status_code == 200, r.status_code
        assert "attachment" in r.headers.get("Content-Disposition", "")
        md = r.get_data(as_text=True)
        assert md.startswith("# Report Test"), md[:40]
        for marker in ("## Why this verdict", "## Fix-first list",
                       "## Blog QA Checker", "## Framecheck / audit",
                       "| # | Image and published heading |", "File size / 2 MB limit",
                       "Meta description is short.",
                       "N 1920×1080 PNG", "W 1920×1080 WEBP"):
            assert marker in md, marker
    finally:
        hub.delete_run(rid)


def test_csv_can_be_filtered_to_one_run():
    c = _client()
    rid = _run()
    other = _run()
    try:
        merged = hub.combine(_qa(), _frame(), url=URL)
        n_fixes = len(merged.get("fixes") or [])
        r = c.get(f"/api/export.csv?mode=fixes&run_id={rid}")
        assert r.status_code == 200
        lines = r.get_data(as_text=True).strip().splitlines()
        assert len(lines) == 1 + n_fixes, (len(lines), n_fixes)
        assert all(str(rid).encode() in l.encode() or i == 0 for i, l in enumerate(lines))
        assert str(other).encode() not in r.data, "leaked the other run"
    finally:
        hub.delete_run(rid)
        hub.delete_run(other)


def test_reports_are_behind_the_team_password():
    c = _client(logged_in=False)
    rid = _run()
    try:
        page = c.get(f"/report/{rid}")
        assert page.status_code == 200 and "Team password" in page.get_data(as_text=True)
        md = c.get(f"/api/history/{rid}.md")
        assert md.status_code == 401, md.status_code
    finally:
        hub.delete_run(rid)


def test_unknown_run_404s():
    c = _client()
    assert c.get("/report/99999999").status_code == 404
    assert c.get("/api/history/99999999.md").status_code == 404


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
