"""Tests for the zero-setup checklist export (/api/checklist.tsv|.csv|.xlsx).

These endpoints fill the client's "Daily Checklist" grid by running the REAL
Apps Script logic through render_checklist.js + the Node mock, so a user who
never installs anything can copy the finished checklist straight into Sheets.
"""
import csv
import io
import json
import sys

sys.path.insert(0, "/home/user/qa-hub")
import app as hub  # noqa: E402

URL = "https://example.com/checklist-export-test"


def _client():
    hub.app.config["TESTING"] = True
    c = hub.app.test_client()
    c.post("/login", data={"password": hub.TEAM_PASSWORD})   # front door
    return c


def _real_reports():
    """Reuse a stored run's raw reports when one exists (realistic + offline)."""
    for r in hub.list_runs(limit=20):
        full = hub.get_run(r["id"])
        if not full:
            continue
        try:
            qa = json.loads(full["qa_json"])
            frame = json.loads(full["frame_json"])
        except ValueError:
            continue
        if isinstance(qa, dict) and qa.get("ok"):
            return qa, frame
    # minimal fallback: a page with one broken link and one missing alt text
    qa = {"ok": True, "verdict": "Needs fixes", "title": "Export Test Article",
          "checks": [], "score": 90}
    frame = {"ok": True, "summary": {}, "images": [], "links": []}
    return qa, frame


def _export_run():
    qa, frame = _real_reports()
    merged = hub.combine(qa, frame, url=URL)
    merged["qa_title"] = "Export Test Article"
    return hub.save_run(URL, qa, frame, merged)


HEADER = ["Stage", "Check", "What to look for", "Status", "Notes / Action taken",
          "QA Status", "QA Notes (auto)"]


def test_tsv_is_pasteable_into_sheets():
    c = _client()
    rid = _export_run()
    try:
        r = c.get(f"/api/checklist.tsv?run_id={rid}")
        assert r.status_code == 200, r.status_code
        assert "text/tab-separated-values" in r.headers["Content-Type"], r.headers
        assert r.headers.get("X-Checklist-Rows-Filled", "").isdigit()
        assert r.headers.get("X-Checklist-Rows-Blank", "").isdigit()
        lines = r.get_data(as_text=True).rstrip("\n").split("\n")
        assert len(lines) == 38, len(lines)              # 4 header rows + 34 checks
        assert lines[3].split("\t") == HEADER, lines[3]
        assert lines[0].split("\t")[0].startswith("Content Publisher"), lines[0][:60]
        # every row must be a full rectangle, or pasting shifts the columns
        widths = {len(line.split("\t")) for line in lines}
        assert widths == {7}, widths
        # row 2: the header block got the article URL written in
        row2 = lines[1].split("\t")
        assert row2[0] == "Article title:", row2
        assert URL in row2[3], row2
        assert row2[4] == "Date / Published by:"           # never touched
        # no cell may contain a raw newline or tab — that would shift the paste
        for line in lines:
            for cell in line.split("\t"):
                assert "\n" not in cell and "\r" not in cell, cell[:80]
        assert len(lines[4].split("\t")) == 7, lines[4]
    finally:
        hub.delete_run(rid)


def test_default_run_is_the_newest():
    c = _client()
    rid = _export_run()
    try:
        newest = hub.list_runs(limit=1)[0]["id"]
        assert newest == rid, (newest, rid)
        a = c.get("/api/checklist.tsv").get_data(as_text=True)
        b = c.get(f"/api/checklist.tsv?run_id={rid}").get_data(as_text=True)
        assert a == b, "no-run_id export should be the newest run"
    finally:
        hub.delete_run(rid)


def test_csv_export():
    c = _client()
    rid = _export_run()
    try:
        r = c.get(f"/api/checklist.csv?run_id={rid}&download=1")
        assert r.status_code == 200, r.status_code
        assert "attachment" in r.headers.get("Content-Disposition", "")
        assert r.headers["Content-Disposition"].endswith('.csv"'), r.headers
        rows = list(csv.reader(io.StringIO(r.get_data(as_text=True))))
        assert len(rows) == 38, len(rows)
        assert rows[3] == HEADER, rows[3]
    finally:
        hub.delete_run(rid)


def test_xlsx_has_checklist_and_log_tabs():
    openpyxl = __import__("openpyxl")
    c = _client()
    rid = _export_run()
    try:
        r = c.get(f"/api/checklist.xlsx?run_id={rid}")
        assert r.status_code == 200, r.status_code
        assert "spreadsheetml" in r.headers["Content-Type"], r.headers
        wb = openpyxl.load_workbook(io.BytesIO(r.data))
        assert wb.sheetnames == ["Daily Checklist", "QA Log"], wb.sheetnames
        ws = wb["Daily Checklist"]
        assert ws.freeze_panes == "A5", ws.freeze_panes
        assert [ws.cell(row=4, column=i).value for i in range(1, 8)] == HEADER
        assert ws.cell(row=2, column=4).value == URL
        assert ws.cell(row=2, column=5).value == "Date / Published by:"
        assert ws.max_row == 38, ws.max_row
        log = wb["QA Log"]
        assert log.cell(row=1, column=1).value == "Checked at"
        assert log.max_row >= 2, "the sync must have appended one log row"
    finally:
        hub.delete_run(rid)


def test_unknown_and_bad_run_ids_404():
    c = _client()
    for bad in ("99999999", "abc", "-3"):
        r = c.get(f"/api/checklist.tsv?run_id={bad}")
        assert r.status_code == 404, (bad, r.status_code)
        assert r.get_json().get("error"), bad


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
