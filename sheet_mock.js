/**
 * Shared mock of the Google Apps Script environment + a replica of the real
 * "Content Publisher – Daily Publishing Checklist" sheet.
 * Used by test_apps_script.js (assertions) and demo_sheet_fill.js (preview).
 */
const fs = require("fs");
const path = require("path");
const vm = require("vm");

class MockRange {
  constructor(sheet, r, c, rows, cols) {
    this.sheet = sheet; this.r = r; this.c = c;
    this.rows = rows || 1; this.cols = cols || 1;
  }
  _cell(r, c) {
    const row = this.sheet.grid[r - 1];
    return row && row[c - 1] !== undefined ? row[c - 1] : "";
  }
  getValues() {
    const out = [];
    for (let i = 0; i < this.rows; i++) {
      const row = [];
      for (let j = 0; j < this.cols; j++) row.push(this._cell(this.r + i, this.c + j));
      out.push(row);
    }
    return out;
  }
  setValues(vals) {
    for (let i = 0; i < vals.length; i++)
      for (let j = 0; j < vals[i].length; j++) this._set(this.r + i, this.c + j, vals[i][j]);
    return this;
  }
  setValue(v) { this._set(this.r, this.c, v); return this; }
  getValue() { return this._cell(this.r, this.c); }
  setFontWeight() { return this; }
  isPartOfMerge() { return !!this._merge(); }
  getMergedRanges() {
    const m = this._merge();
    return m ? [new MockRange(this.sheet, m.r, m.c, m.rows, m.cols)] : [];
  }
  _merge() {
    return (this.sheet.merges || []).find(m =>
      this.r >= m.r && this.r < m.r + m.rows && this.c >= m.c && this.c < m.c + m.cols) || null;
  }
  _set(r, c, v) {
    while (this.sheet.grid.length < r) this.sheet.grid.push([]);
    const row = this.sheet.grid[r - 1];
    while (row.length < c) row.push("");
    row[c - 1] = v;
  }
}

class MockSheet {
  constructor(name, grid, merges) {
    this.name = name;
    this.grid = grid ? grid.map(r => r.slice()) : [];
    this.merges = merges || [];
  }
  getName() { return this.name; }
  getLastRow() { return this.grid.length; }
  getLastColumn() { return Math.max(0, ...this.grid.map(r => r.length)); }
  getRange(r, c, rows, cols) { return new MockRange(this, r, c, rows || 1, cols || 1); }
  appendRow(vals) { this.grid.push(vals.slice()); return this.getLastRow(); }
  setFrozenRows() {}
}

class MockSS {
  constructor(sheets) { this.sheets = sheets; }
  getSheets() { return this.sheets; }
  getSheetByName(n) { return this.sheets.find(s => s.name === n) || null; }
  insertSheet(n) { const s = new MockSheet(n); this.sheets.push(s); return s; }
}

/** The 34 checklist rows, transcribed from the client's PDF export. */
const CHECKS = [
  ["1. Before Publishing", "Title", "Present, no typos, matches brief"],
  ["1. Before Publishing", "Headings", "One H1; H2/H3 in order; real heading tags (not bold)"],
  ["1. Before Publishing", "Paragraphs & spacing", "No empty lines, double spaces or giant text blocks"],
  ["1. Before Publishing", "Links & anchor text", "Formatted correctly, readable anchors, not broken"],
  ["1. Before Publishing", "Images & alt text", "All images supplied, right order, alt text provided"],
  ["1. Before Publishing", "Tables", "Complete rows/columns, headers correct"],
  ["1. Before Publishing", "Lists / bullets", "Real bullet/number lists, not typed symbols"],
  ["1. Before Publishing", "FAQ & FAQ schema", "All Q&As present; schema matches visible FAQs"],
  ["1. Before Publishing", "HTML formatting", "No junk tags (span, style, &nbsp;), no unclosed tags"],
  ["1. Before Publishing", "Videos / embeds / buttons", "Valid links/codes; buttons marked clearly"],
  ["1. Before Publishing", "Broken content", "No placeholders, cut-off text or duplicate paragraphs"],
  ["2. In WordPress", "Category & tags", "Correct per brief; no new tags without approval"],
  ["2. In WordPress", "Featured image", "Set, correct image, not stretched or blurry"],
  ["2. In WordPress", "Alt text", "Add alt text, Alt text accurately describes the image"],
  ["2. In WordPress", "Slug / URL", "Clean, lowercase, hyphens, matches brief"],
  ["2. In WordPress", "Author", "Correct author selected"],
  ["2. In WordPress", "Status & date/time", "Draft/Scheduled/Published as instructed"],
  ["2. In WordPress", "SEO fields (if my role)", "Meta title & description entered as provided"],
  ["2. In WordPress", "Internal & external links", "Right pages; external links open in new tab"],
  ["2. In WordPress", "Image placement", "Correct spot, aligned, not overlapping text"],
  ["2. In WordPress", "Tables & mobile formatting", "Responsive; checked in Preview → Mobile"],
  ["2. In WordPress", "Unwanted code", "No visible shortcodes, HTML tags or editor errors"],
  ["3. Live Page", "Page live & accessible", "Opens in incognito, no 404, not Draft/Private"],
  ["3. Live Page", "Title & URL", "Match what was intended"],
  ["3. Live Page", "H1/H2/H3 structure", "One H1; correct order and styling"],
  ["3. Live Page", "Images & alt text", "All load, sharp, not stretched; alt present"],
  ["3. Live Page", "Links", "Work and open in correct tab"],
  ["3. Live Page", "Tables, FAQ, videos, buttons", "Display and function properly"],
  ["3. Live Page", "Spacing & formatting", "No big gaps, consistent fonts"],
  ["3. Live Page", "Desktop view", "Looks like other published articles"],
  ["3. Live Page", "Horizontal scrolling", "None (tables, images, embeds)"],
  ["3. Live Page", "Broken images / links", "None found"],
  ["4. Wrap-up", "Issues reported", "Sent to Writer / SEO / Editor / Developer"],
  ["4. Wrap-up", "Tracker updated", "Article marked as published"],
];

/** mode: labels (empty fields) | same-cell | match | merged */
function checklistSheet(mode, payloadUrl, tabName) {
  const urlVal = payloadUrl || "https://www.wpbeginner.com/beginners-guide/how-to-bypass-wordpress-login/";
  let row2, merges = [];
  if (mode === "same-cell") row2 = ["Article title: Old Title Here", "", "URL: https://some-other-article.com/x/", "", "Date / Published by: 2026-11-01 / Priya"];
  else if (mode === "match") row2 = ["Article title:", "", "URL: " + urlVal.replace(/\/+$/, ""), "", "Date / Published by:"];
  else row2 = ["Article title:", "", "URL:", "", "Date / Published by:"];
  if (mode === "merged") merges = [{ r: 2, c: 3, rows: 1, cols: 2 }];

  const grid = [
    ["Content Publisher – Daily Publishing Checklist (EasyContent → WordPress)"],
    row2,
    ["How to use: copy this sheet for each article. Set Status to Pass / Fail / N/A."],
    ["Stage", "Check", "What to look for", "Status", "Notes / Action taken"],
  ];
  CHECKS.forEach((c, i) => {
    grid.push(i === 0 ? [c[0], c[1], c[2], "Pass", "checked by hand"]
                      : i === 1 ? [c[0], c[1], c[2], "N/A", "no H2s in this one"]
                                : [c[0], c[1], c[2], "", ""]);
  });
  return new MockSheet(tabName || "Daily Checklist", grid, merges);
}

/** Load QA_Sheet_Sync.gs into a sandbox; returns {sandbox, doPost, doGet, last}.
 *  opts.hub = {queue:[payloads], acks:[], failQueue:bool} wires UrlFetchApp. */
function loadScript(gsPath, opts) {
  const src = fs.readFileSync(gsPath || path.join(__dirname, "apps_script", "QA_Sheet_Sync.gs"), "utf8");
  const state = { out: null, alerts: [], menus: [], triggers: [] };
  const hub = (opts && opts.hub) || null;

  const menuStub = () => ({
    addItem() { return this; }, addSeparator() { return this; },
    addToUi() { state.menus.push("QA Hub"); return this; },
  });
  const uiStub = {
    ButtonSet: { OK: "ok" },
    createMenu: () => menuStub(),
    alert: (t, m) => { state.alerts.push(String(m)); },
  };
  const fetchStub = (url, o) => {
    o = o || {};
    const body = (code) => ({
      getContentText: () => JSON.stringify(code),
      getResponseCode: () => (code && code.error ? 403 : 200),
    });
    if (/\/api\/sync-queue/.test(url)) {
      if (!hub || /token=wrong/.test(url)) return body({ error: "Bad or missing token." });
      return body({ count: hub.queue.length, items: hub.queue });
    }
    if (/\/api\/sync-ack/.test(url)) {
      if (hub) hub.acks.push(JSON.parse(o.payload || "{}"));
      return body({ acked: ((JSON.parse(o.payload || "{}").ids) || []).length });
    }
    return body({ error: "unexpected url " + url });
  };

  const sandbox = {
    SpreadsheetApp: {
      getActiveSpreadsheet: () => sandbox.__ss,
      getUi: () => uiStub,
      flush: () => {},
    },
    UrlFetchApp: { fetch: fetchStub },
    ScriptApp: {
      newTrigger: (fn) => ({
        timeBased: () => ({ everyMinutes: () => ({ create: () => { state.triggers.push(fn); } }) }),
      }),
      getProjectTriggers: () => state.triggers.map(fn => ({
        getHandlerFunction: () => fn,
      })),
      deleteTrigger: (t) => {
        const i = state.triggers.indexOf(t.getHandlerFunction());
        if (i !== -1) state.triggers.splice(i, 1);
      },
    },
    ContentService: {
      MimeType: { JSON: "application/json" },
      createTextOutput: (t) => ({ _t: t, setMimeType() { state.out = JSON.parse(this._t); return this; } }),
    },
    Logger: { log: () => {} },
    __ss: null,
  };
  vm.createContext(sandbox);
  vm.runInContext(src, sandbox);
  return {
    sandbox,
    hub,
    set ss(v) { sandbox.__ss = v; },
    get result() { return state.out; },
    get alerts() { return state.alerts; },
    get menus() { return state.menus; },
    get triggers() { return state.triggers; },
    doPost: (p) => { state.out = null; sandbox.doPost({ postData: { contents: JSON.stringify(p) } }); return state.out; },
    doGet: () => { state.out = null; sandbox.doGet({}); return state.out; },
  };
}

module.exports = { MockRange, MockSheet, MockSS, CHECKS, checklistSheet, loadScript };
