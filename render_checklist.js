/**
 * Render a hub sync payload into a COMPLETED "Daily Checklist" grid.
 *
 * This reuses the exact filling logic from apps_script/QA_Sheet_Sync.gs (loaded
 * into the Node mock), so what you download/paste here is byte-for-byte what the
 * Apps Script would have written into Google Sheets — no second implementation.
 *
 *   node render_checklist.js payload.json      # file
 *   cat payload.json | node render_checklist.js # stdin (used by the Flask API)
 *
 * Emits JSON on stdout:
 *   { grid, log, filled, blank, status_col, notes_col, meta, script_result }
 */
const fs = require("fs");
const { MockSS, MockSheet, loadScript, CHECKS } = require("./sheet_mock.js");

function readPayload() {
  const arg = process.argv[2];
  const raw = arg ? fs.readFileSync(arg, "utf8") : fs.readFileSync(0, "utf8");
  return JSON.parse(raw);
}

/** A pristine copy of the client's per-article checklist (Status/Notes empty). */
function blankChecklist(url) {
  const grid = [
    ["Content Publisher – Daily Publishing Checklist (EasyContent → WordPress)"],
    ["Article title:", "", "URL:", "", "Date / Published by:"],
    ["How to use: copy this sheet for each article. Set Status to Pass / Fail / N/A."],
    ["Stage", "Check", "What to look for", "Status", "Notes / Action taken"],
  ];
  // CHECKS lives in sheet_mock.js and mirrors the real 34-row sheet.
  CHECKS.forEach((c) => grid.push([c[0], c[1], c[2], "", ""]));
  return new MockSheet("Daily Checklist", grid, []);
}

function main() {
  const payload = readPayload();
  const api = loadScript();
  const sheet = blankChecklist(payload.url);
  api.ss = new MockSS([sheet]);
  const scriptResult = api.doPost(payload);

  const grid = sheet.grid;
  const header = grid[3] || [];
  const statusCol = header.indexOf("QA Status");
  const notesCol = header.indexOf("QA Notes (auto)");
  let filled = 0;
  let blank = 0;
  for (let i = 4; i < grid.length; i++) {
    if (statusCol >= 0 && grid[i][statusCol]) filled++; else blank++;
  }
  const logSheet = api.sandbox.__ss.getSheetByName("QA Log");

  process.stdout.write(JSON.stringify({
    grid: grid,
    log: logSheet ? logSheet.grid : [],
    filled: filled,
    blank: blank,
    status_col: statusCol,
    notes_col: notesCol,
    script_result: scriptResult,
    meta: {
      run_id: payload.run_id,
      url: payload.url,
      title: payload.title,
      verdict: payload.verdict,
      score: payload.score,
      coverage: payload.coverage,
      fix_total: payload.fix_total,
      checked_at: payload.checked_at,
    },
  }));
}

try {
  main();
} catch (err) {
  process.stdout.write(JSON.stringify({ error: String(err && err.message || err) }));
  process.exit(1);
}
