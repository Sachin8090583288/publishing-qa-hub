/**
 * Publishing QA Hub → "Daily Checklist" sheet sync
 * ------------------------------------------------------------
 * Built for: Content Publisher – Daily Publishing Checklist
 *            (EasyContent → WordPress)
 *
 * Your sheet layout (everything is found BY LABEL, never by fixed cell):
 *   header block : "Article title:"  "URL:"  "Date / Published by:"
 *   table header : Stage | Check | What to look for | Status | Notes / Action taken
 *   table rows   : one checklist item per row
 *
 * What it writes on every sync:
 *   • Article title / URL in the header block — only if empty (your
 *     "Date / Published by" is never touched).
 *   • Two NEW columns at the right: "QA Status" and "QA Notes (auto)".
 *     Your own Status and Notes / Action taken columns are NEVER modified.
 *   • A timestamped row in the "QA Log" tab (created if missing).
 *
 * Safety: if the sheet's URL field already holds a DIFFERENT article, the
 * checklist is left completely alone and the run only goes to the QA Log tab.
 * Rows the tools cannot verify (Tables, FAQ schema, videos, mobile view,
 * horizontal scrolling, wrap-up…) are left blank.
 *
 * One-time setup (3 clicks, no deployment needed):
 *  1. Open your checklist sheet → Extensions → Apps Script
 *  2. Select all → delete → paste this whole file → Save
 *       Use the dashboard's "Copy ready-to-paste script" button and the two
 *       HUB_URL / HUB_TOKEN lines below arrive already filled in.
 *  3. Reload the sheet → QA Hub → Sync pending runs now
 *       (First run shows a Google permissions screen: your account →
 *        Advanced → Go to … (unsafe) → Allow. That is normal and one-time.)
 *
 * Optional: QA Hub → Auto-sync: install 5-min trigger  (hands-free).
 *
 * A push-mode web app (Deploy → Web app → Who has access: Anyone) is also
 * supported at the bottom of this file, but your Workspace admin blocks the
 * "Anyone" option, so pull mode above is the path that works.
 */

/* ============================ config ============================ */

// PULL MODE (your Workspace blocks anonymous web apps, so the sheet fetches
// results itself). These two lines are already filled in if you copied the
// script from the QA Hub dashboard → Sheet sync box → "Copy ready-to-paste
// script". If you pasted the raw file instead, copy them from that box with
// "Copy just HUB_URL + HUB_TOKEN" and overwrite the two lines below.
var HUB_URL = '';      // e.g. https://7878-xxxx.e2b.app
var HUB_TOKEN = '';    // 32-char secret from the dashboard

var TAB_HINTS = ['daily checklist', 'checklist'];

// Header-block labels (lowercased, matched by "starts with").
var LABEL_TITLE = ['article title', 'title'];
var LABEL_URL = ['url', 'article url', 'page url', 'post url', 'link'];

// Table header labels.
var H_STAGE = 'stage';
var H_CHECK = 'check';
var H_STATUS = 'status';
var H_NOTES = 'notes';

// New columns created by this script (your columns are left alone).
var QA_STATUS_HEADER = 'QA Status';
var QA_NOTES_HEADER = 'QA Notes (auto)';

// Checklist rows the tools CANNOT verify → always left blank.
var SKIP_WORDS = ['table', 'mobile', 'desktop', 'horizontal', 'faq', 'video',
                  'embed', 'button', 'list', 'bullet', 'status & date',
                  'image placement', 'tracker', 'issues reported'];

// Checklist row → QA area(s). First match wins; most specific first.
var ROW_MAP = [
  { kinds: ['reachability'], match: ['page live', 'accessible'] },
  { kinds: ['links', 'images'], match: ['broken images / links', 'broken images', 'broken links'] },
  { kinds: ['title', 'url'], match: ['title & url'] },
  { kinds: ['images', 'alt'], match: ['images & alt'] },
  { kinds: ['alt'], match: ['alt text'] },
  { kinds: ['featured'], match: ['featured image'] },
  { kinds: ['headings'], match: ['h1/h2/h3', 'h1 / h2 / h3', 'heading'] },
  { kinds: ['links'], match: ['links & anchor', 'internal & external', 'anchor text', 'link'] },
  { kinds: ['url'], match: ['slug / url', 'slug'] },
  { kinds: ['meta'], match: ['category & tags', 'category', 'tags', 'author'] },
  { kinds: ['seo'], match: ['seo fields', 'meta description', 'meta title', 'seo'] },
  { kinds: ['content'], match: ['broken content', 'placeholder', 'cut-off', 'duplicate paragraph'] },
  { kinds: ['formatting'], match: ['paragraphs & spacing', 'html formatting', 'unwanted code',
                                   'spacing & formatting', 'spacing', 'formatting', 'shortcode'] },
  { kinds: ['title'], match: ['title'] }
];

var AREA_LABEL = {
  reachability: 'Page live', links: 'Links', images: 'Images', alt: 'Alt text',
  featured: 'Featured image', title: 'Title', headings: 'Headings',
  url: 'Slug / URL', meta: 'Category / tags / author', seo: 'SEO fields',
  formatting: 'Formatting', content: 'Content'
};

var STATUS_RANK = { '': 0, 'Pass': 1, 'Check manually': 2, 'Needs fix': 3, 'Fail': 4 };

var LOG_SHEET_NAME = 'QA Log';
var LOG_HEADERS = ['Checked at', 'URL', 'Title', 'Verdict', 'Score', 'Coverage',
                   'Issues', 'Top fix', 'Fix count', 'Checklist'];

// Fallback for a plain article-list sheet (URL column in row 1).
var LIST_URL_HEADERS = ['url', 'link', 'article url', 'post url', 'page url'];
var LIST_COLUMNS = [
  { header: 'QA Verdict', get: function (p) { return p.verdict || ''; } },
  { header: 'QA Score', get: function (p) { return p.score == null ? '' : p.score; } },
  { header: 'QA Checked at', get: function (p) { return p.checked_at || ''; } },
  { header: 'QA Coverage', get: function (p) { return p.coverage || ''; } },
  { header: 'QA Issues', get: function (p) { return formatReasons_(p.reasons); } },
  { header: 'QA Top fix', get: function (p) { return formatTopFix_(p.fixes); } },
  { header: 'QA Fix count', get: function (p) { return p.fix_total || 0; } }
];

/* ============================ endpoints ============================ */

function doGet() {
  return json_({ ok: true, service: 'qa-hub-sync', layout: 'daily-checklist' });
}

function doPost(e) {
  try {
    var payload = JSON.parse((e && e.postData && e.postData.contents) || '{}');
    if (!payload.url) return json_({ ok: false, error: 'Missing url in payload.' });
    return json_(applyPayload_(SpreadsheetApp.getActiveSpreadsheet(), payload));
  } catch (err) {
    return json_({ ok: false, error: String(err && err.message ? err.message : err) });
  }
}

/* Apply one hub payload to this spreadsheet. Shared by push (doPost) and pull. */
function applyPayload_(ss, payload) {
  payload.groups = payload.groups || {};
  var sheet = pickSheet_(ss, payload.url);
  if (!sheet) throw new Error('No sheet found in this spreadsheet.');
  var head = findHeaderRow_(sheet);
  var result = head ? fillChecklist_(ss, sheet, head, payload)
                    : updateListRow_(sheet, payload);   // article-list fallback
  result.log_row = appendLogRow_(ss, payload, result);
  result.ok = true;
  result.sheet = sheet.getName();
  return result;
}

/* ================ pull mode (Workspace-safe sync) ================
 * Your domain blocks anonymous web apps, so instead of the hub pushing,
 * this sheet — running as its owner, inside the domain — pulls pending
 * runs from the hub and acknowledges them. Menu: QA Hub.               */

function onOpen() {
  SpreadsheetApp.getUi().createMenu('QA Hub')
    .addItem('Sync pending runs now', 'menuSyncNow_')
    .addSeparator()
    .addItem('Auto-sync: install 5-min trigger', 'menuInstallTrigger_')
    .addItem('Auto-sync: remove trigger', 'menuRemoveTrigger_')
    .addToUi();
}

function menuSyncNow_() { syncFromHub_(true); }

function syncFromHub_(interactive) {
  var ui = SpreadsheetApp.getUi();
  if (!HUB_URL || !HUB_TOKEN) {
    if (interactive) ui.alert('QA Hub',
      'Set HUB_URL and HUB_TOKEN at the top of Code.gs first.\nCopy both from the QA Hub dashboard → Sheet sync box.',
      ui.ButtonSet.OK);
    return { ok: false, error: 'HUB_URL / HUB_TOKEN not set.' };
  }
  var base = HUB_URL.replace(/\/+$/, '');
  var res = UrlFetchApp.fetch(base + '/api/sync-queue?token=' + encodeURIComponent(HUB_TOKEN),
                              { muteHttpExceptions: true });
  var data = {};
  try { data = JSON.parse(res.getContentText() || '{}'); } catch (e) { data = {}; }
  if (data.error) {
    if (interactive) ui.alert('QA Hub', 'The hub refused the request: ' + data.error, ui.ButtonSet.OK);
    return { ok: false, error: data.error, applied: 0 };
  }
  var items = data.items || [];
  if (!items.length) {
    if (interactive) ui.alert('QA Hub', 'Nothing pending — every run is already in the sheet.', ui.ButtonSet.OK);
    return { ok: true, applied: 0 };
  }
  var ss = SpreadsheetApp.getActiveSpreadsheet();
  var ids = [], errors = [], summary = [];
  for (var i = 0; i < items.length; i++) {
    var p = items[i];
    try {
      var r = applyPayload_(ss, p);
      ids.push(p.run_id);
      summary.push('• ' + String(p.url || '').replace(/^https?:\/\//, '').slice(0, 48) + ' → ' +
        (r.skipped_reason ? 'logged only (different article in tab)'
                          : r.rows_filled != null ? r.rows_filled + ' rows filled'
                                                  : 'row ' + (r.matched_row || r.created_row)));
    } catch (err) {
      errors.push({ run_id: p.run_id, error: String(err && err.message ? err.message : err) });
    }
  }
  SpreadsheetApp.flush();
  if (ids.length) {
    UrlFetchApp.fetch(base + '/api/sync-ack', {
      method: 'post',
      contentType: 'application/json',
      muteHttpExceptions: true,
      payload: JSON.stringify({ token: HUB_TOKEN, ids: ids, errors: errors })
    });
  }
  var text = ids.length + ' run(s) written' +
    (errors.length ? ', ' + errors.length + ' error(s): ' + errors[0].error : '') + '.';
  if (interactive) ui.alert('QA Hub', text + (summary.length ? '\n' + summary.join('\n') : ''), ui.ButtonSet.OK);
  return { ok: true, applied: ids.length, errors: errors, summary: summary };
}

function syncFromHubSilent_() {
  try { syncFromHub_(false); } catch (e) { /* visible in the Executions log */ }
}

function menuInstallTrigger_() {
  removeHubTriggers_();
  ScriptApp.newTrigger('syncFromHubSilent_').timeBased().everyMinutes(5).create();
  SpreadsheetApp.getUi().alert('QA Hub',
    'Auto-sync installed — this sheet will pull pending runs every 5 minutes.',
    SpreadsheetApp.getUi().ButtonSet.OK);
}

function menuRemoveTrigger_() {
  removeHubTriggers_();
  SpreadsheetApp.getUi().alert('QA Hub', 'Auto-sync trigger removed.', SpreadsheetApp.getUi().ButtonSet.OK);
}

function removeHubTriggers_() {
  var ts = ScriptApp.getProjectTriggers();
  for (var i = 0; i < ts.length; i++) {
    if (ts[i].getHandlerFunction() === 'syncFromHubSilent_') ScriptApp.deleteTrigger(ts[i]);
  }
}

/* ====================== which tab to write to ====================== */

function pickSheet_(ss, url) {
  var sheets = ss.getSheets();
  var hinted = null, emptyUrl = null, firstChecklist = null, firstAny = null;
  for (var i = 0; i < sheets.length; i++) {
    var s = sheets[i];
    var name = String(s.getName() || '').toLowerCase();
    if (name === LOG_SHEET_NAME.toLowerCase()) continue;
    if (!firstAny) firstAny = s;
    var head = findHeaderRow_(s);
    if (!head) continue;
    if (!firstChecklist) firstChecklist = s;
    if (name.indexOf(TAB_HINTS[0]) !== -1 && !hinted) hinted = s;
    // a tab already claiming this exact article wins outright
    var cell = findLabelCell_(s, LABEL_URL, 12, 12);
    var existing = cell ? readFieldValue_(s, cell.row, cell.col) : '';
    if (existing && normalizeUrl_(existing) === normalizeUrl_(url)) return s;
    if (!existing && !emptyUrl) emptyUrl = s;
  }
  return hinted || emptyUrl || firstChecklist || firstAny;
}

/* ====================== checklist fill ====================== */

function fillChecklist_(ss, sheet, head, payload) {
  var out = { layout: 'checklist', matched_row: 0, created_row: 0 };

  // ---- header block: URL / Article title
  var urlCell = findLabelCell_(sheet, LABEL_URL, 12, 12);
  var existing = urlCell ? readFieldValue_(sheet, urlCell.row, urlCell.col) : '';
  var claim;
  if (!urlCell) claim = 'no-url-field';
  else if (!existing) claim = 'claimed';
  else if (normalizeUrl_(existing) === normalizeUrl_(payload.url)) claim = 'match';
  else claim = 'mismatch';
  out.url_claim = claim;
  out.sheet_url = existing;

  if (claim === 'mismatch') {
    // different article lives in this tab → don't touch it, just log
    out.skipped_reason = 'Sheet URL is a different article (' + existing + ')';
    out.rows_filled = 0;
    return out;
  }

  if (urlCell && claim === 'claimed') writeFieldValue_(sheet, urlCell.row, urlCell.col, 'URL', payload.url);
  var titleCell = findLabelCell_(sheet, LABEL_TITLE, 12, 12);
  if (titleCell && payload.title) {
    var haveTitle = readFieldValue_(sheet, titleCell.row, titleCell.col);
    if (!haveTitle) writeFieldValue_(sheet, titleCell.row, titleCell.col, 'Article title', payload.title);
  }

  // ---- QA columns
  var qaCols = ensureQaColumns_(sheet, head);
  out.qa_status_column = qaCols.statusCol;
  out.qa_notes_column = qaCols.notesCol;

  // ---- one row at a time
  var lastRow = sheet.getLastRow();
  var bodyRows = Math.max(0, lastRow - head.row);
  var filled = 0, notChecked = 0, blanks = 0;
  if (bodyRows > 0) {
    var texts = sheet.getRange(head.row + 1, head.checkCol + 1, bodyRows, 1).getValues();
    for (var i = 0; i < texts.length; i++) {
      var text = String(texts[i][0] || '').trim();
      if (!text) { blanks++; continue; }
      var kinds = classifyCheck_(text);
      var res = kinds ? areaResult_(payload.groups, kinds) : null;
      if (!res || !res.status) { notChecked++; continue; }
      var r = head.row + 1 + i;
      sheet.getRange(r, qaCols.statusCol).setValue(res.status);
      sheet.getRange(r, qaCols.notesCol).setValue(res.note);
      filled++;
    }
  }
  out.rows_filled = filled;
  out.rows_not_auto_checked = notChecked;
  out.verdict = payload.verdict || '';
  out.score = payload.score == null ? '' : payload.score;
  out.coverage = payload.coverage || '';
  return out;
}

function classifyCheck_(text) {
  var t = String(text || '').toLowerCase();
  if (!t) return null;
  for (var s = 0; s < SKIP_WORDS.length; s++) {
    if (t.indexOf(SKIP_WORDS[s]) !== -1) return null;
  }
  for (var i = 0; i < ROW_MAP.length; i++) {
    var pats = ROW_MAP[i].match;
    for (var j = 0; j < pats.length; j++) {
      if (t.indexOf(pats[j]) !== -1) return ROW_MAP[i].kinds;
    }
  }
  return null;
}

function areaResult_(groups, kinds) {
  var status = '', blocks = [], counts = { fail: 0, warn: 0, manual: 0, tip: 0 };
  for (var i = 0; i < kinds.length; i++) {
    var g = groups[kinds[i]];
    if (!g || !g.covered) continue;
    if (STATUS_RANK[g.status || ''] > STATUS_RANK[status]) status = g.status;
    counts.fail += g.fail || 0; counts.warn += g.warn || 0;
    counts.manual += g.manual || 0; counts.tip += g.tip || 0;
    var items = g.items || [];
    if (items.length) {
      var lines = [];
      for (var k = 0; k < items.length; k++) {
        var it = items[k];
        var line = '[' + String(it.level || '').toUpperCase() + '] ' + (it.title || '');
        if (it.detail) line += ' — ' + it.detail;
        if (it.location) line += ' @ ' + it.location;
        if (it.how) line += ' → ' + it.how;
        lines.push('• ' + line);
      }
      blocks.push((AREA_LABEL[kinds[i]] || kinds[i]) + ':\n' + lines.join('\n'));
    }
  }
  if (!status) return { status: '', note: '' };
  var head = status;
  var total = counts.fail + counts.warn + counts.manual;
  if (total) {
    var bits = [];
    if (counts.fail) bits.push(counts.fail + ' blocker');
    if (counts.warn) bits.push(counts.warn + ' to fix');
    if (counts.manual) bits.push(counts.manual + ' manual');
    head += ' (' + bits.join(', ') + ')';
  }
  // A clean row needs no essay — the status says it all.
  if (!blocks.length) return { status: status, note: status === 'Pass' ? '' : head };
  var note = head + '\n' + blocks.join('\n\n');
  return { status: status, note: note.substring(0, 40000) };
}

function ensureQaColumns_(sheet, head) {
  var cells = head.cells;
  var sc = cells.indexOf(QA_STATUS_HEADER.toLowerCase());
  var nc = cells.indexOf(QA_NOTES_HEADER.toLowerCase());
  var lastCol = Math.max(sheet.getLastColumn(), head.cells.length);
  if (sc === -1) {
    sc = lastCol;                       // 0-based index of the new column
    sheet.getRange(head.row, sc + 1).setValue(QA_STATUS_HEADER).setFontWeight('bold');
    lastCol++;
  }
  if (nc === -1) {
    nc = lastCol;
    sheet.getRange(head.row, nc + 1).setValue(QA_NOTES_HEADER).setFontWeight('bold');
    lastCol++;
  }
  return { statusCol: sc + 1, notesCol: nc + 1 };
}

/* ====================== sheet geometry helpers ====================== */

function findHeaderRow_(sheet) {
  var maxR = Math.min(sheet.getLastRow(), 40);
  var maxC = Math.min(Math.max(sheet.getLastColumn(), 1), 40);
  if (maxR < 1 || maxC < 1) return null;
  var vals = sheet.getRange(1, 1, maxR, maxC).getValues();
  for (var r = 0; r < vals.length; r++) {
    var cells = [];
    for (var c = 0; c < vals[r].length; c++) cells.push(String(vals[r][c] || '').trim().toLowerCase());
    var checkCol = cells.indexOf(H_CHECK);
    var stageCol = cells.indexOf(H_STAGE);
    var statusCol = cells.indexOf(H_STATUS);
    if (checkCol === -1 || (stageCol === -1 && statusCol === -1)) continue;
    var notesCol = -1;
    for (var n = 0; n < cells.length; n++) {
      if (cells[n].indexOf(H_NOTES) === 0) { notesCol = n; break; }
    }
    return { row: r + 1, stageCol: stageCol, checkCol: checkCol,
             statusCol: statusCol, notesCol: notesCol, cells: cells };
  }
  return null;
}

function findLabelCell_(sheet, needles, maxRow, maxCol) {
  var maxR = Math.min(sheet.getLastRow(), maxRow || 12);
  var maxC = Math.min(Math.max(sheet.getLastColumn(), 1), maxCol || 12);
  if (maxR < 1 || maxC < 1) return null;
  var vals = sheet.getRange(1, 1, maxR, maxC).getValues();
  for (var pass = 0; pass < needles.length; pass++) {
    for (var r = 0; r < vals.length; r++) {
      for (var c = 0; c < vals[r].length; c++) {
        var t = String(vals[r][c] || '').trim().toLowerCase();
        if (!t) continue;
        var bare = t.replace(/:+\s*$/, '').trim();          // "URL:" → "url"
        if (bare === needles[pass]) return { row: r + 1, col: c + 1, text: t };
        if (t.indexOf(needles[pass] + ':') === 0) {          // "URL: https://…" in one cell
          return { row: r + 1, col: c + 1, text: t };
        }
      }
    }
  }
  return null;
}

function readFieldValue_(sheet, row, col) {
  var text = String(sheet.getRange(row, col).getValue() || '').trim();
  var i = text.indexOf(':');
  if (i !== -1 && text.substring(i + 1).trim()) return text.substring(i + 1).trim();
  // label-only cell → the value sits in the next cell
  var next = String(sheet.getRange(row, col + 1).getValue() || '').trim();
  return next;
}

function writeFieldValue_(sheet, row, col, label, value) {
  var range = sheet.getRange(row, col);
  var text = String(range.getValue() || '').trim();
  var i = text.indexOf(':');
  if (i !== -1 && text.substring(i + 1).trim()) {
    range.setValue(text.substring(0, i + 1) + ' ' + value);   // "URL: …" → replace value
    return 'same-cell';
  }
  if (typeof range.isPartOfMerge === 'function' && range.isPartOfMerge()) {
    var m = range.getMergedRanges()[0];
    m.setValue(label + ': ' + value);                          // merged label cell
    return 'merged';
  }
  var next = sheet.getRange(row, col + 1);
  if (typeof next.isPartOfMerge === 'function' && next.isPartOfMerge()) {
    next.getMergedRanges()[0].setValue(value);
    return 'merged-next';
  }
  next.setValue(value);
  return 'next-cell';
}

/* ====================== article-list fallback ====================== */

function updateListRow_(sheet, payload) {
  var lastRow = sheet.getLastRow();
  var lastCol = sheet.getLastColumn();
  if (lastRow < 1 || lastCol < 1) return { layout: 'list', matched_row: 0, created_row: 0 };

  var values = sheet.getRange(1, 1, lastRow, lastCol).getValues();
  var headers = [];
  for (var h = 0; h < values[0].length; h++) headers.push(String(values[0][h] || '').trim().toLowerCase());

  var urlCol = -1;
  for (var i = 0; i < headers.length; i++) {
    if (LIST_URL_HEADERS.indexOf(headers[i]) !== -1) { urlCol = i; break; }
  }
  if (urlCol === -1) {
    for (var j = 0; j < headers.length; j++) {
      if (headers[j].indexOf('url') !== -1) { urlCol = j; break; }
    }
  }
  if (urlCol === -1) throw new Error(
    'No checklist table and no URL column found. Expected a "Stage | Check | … | Status" ' +
    'header row, or a URL/Link column in row 1.');

  var colMap = [], nextCol = headers.length;
  for (var c = 0; c < LIST_COLUMNS.length; c++) {
    var at = headers.indexOf(LIST_COLUMNS[c].header.toLowerCase());
    if (at === -1) at = nextCol++;
    colMap.push(at);
  }
  if (nextCol > headers.length) {
    var headRow = values[0].slice();
    for (var c2 = 0; c2 < LIST_COLUMNS.length; c2++) {
      if (colMap[c2] >= headRow.length) headRow[colMap[c2]] = LIST_COLUMNS[c2].header;
    }
    sheet.getRange(1, 1, 1, headRow.length).setValues([headRow]);
  }

  var want = normalizeUrl_(payload.url);
  var targetRow = -1;
  for (var r = 1; r < values.length; r++) {
    if (normalizeUrl_(values[r][urlCol]) === want) { targetRow = r + 1; break; }
  }
  var created = 0;
  if (targetRow === -1) {
    targetRow = lastRow + 1;
    var fresh = [];
    for (var f = 0; f < Math.max(headers.length, nextCol); f++) fresh[f] = '';
    fresh[urlCol] = payload.url;
    sheet.getRange(targetRow, 1, 1, fresh.length).setValues([fresh]);
    created = targetRow;
  }
  for (var k = 0; k < LIST_COLUMNS.length; k++) {
    sheet.getRange(targetRow, colMap[k] + 1).setValue(LIST_COLUMNS[k].get(payload));
  }
  return { layout: 'list', matched_row: created ? 0 : targetRow, created_row: created,
           rows_filled: 1, url_claim: created ? 'appended' : 'match' };
}

/* ====================== QA Log tab ====================== */

function appendLogRow_(ss, payload, result) {
  var log = ss.getSheetByName(LOG_SHEET_NAME);
  if (!log) {
    log = ss.insertSheet(LOG_SHEET_NAME);
    log.getRange(1, 1, 1, LOG_HEADERS.length).setValues([LOG_HEADERS]);
    log.getRange(1, 1, 1, LOG_HEADERS.length).setFontWeight('bold');
    log.setFrozenRows(1);
  }
  var checklist;
  if (result.skipped_reason) checklist = 'skipped: ' + result.skipped_reason;
  else if (result.layout === 'list') checklist = 'list row ' + (result.matched_row || result.created_row);
  else checklist = (result.rows_filled || 0) + ' rows filled' +
       (result.rows_not_auto_checked ? ', ' + result.rows_not_auto_checked + ' not auto-checked' : '');
  log.appendRow([
    payload.checked_at || new Date().toISOString(),
    payload.url || '',
    payload.title || '',
    payload.verdict || '',
    payload.score == null ? '' : payload.score,
    payload.coverage || '',
    formatReasons_(payload.reasons),
    formatTopFix_(payload.fixes),
    payload.fix_total || 0,
    checklist
  ]);
  return log.getLastRow();
}

/* ====================== helpers ====================== */

function normalizeUrl_(u) {
  return String(u || '').trim().toLowerCase()
    .replace(/^https?:\/\//, '').replace(/^www\./, '').replace(/\/+$/, '');
}

function formatReasons_(reasons) {
  if (!reasons || !reasons.length) return '';
  return reasons.join(' | ').substring(0, 40000);
}

function formatTopFix_(fixes) {
  if (!fixes || !fixes.length) return '';
  var out = [];
  for (var i = 0; i < Math.min(fixes.length, 5); i++) {
    var f = fixes[i];
    var line = '[' + String(f.level || '').toUpperCase() + '] ' + (f.title || '');
    if (f.location) line += ' @ ' + f.location;
    if (f.how) line += ' → ' + f.how;
    out.push(line);
  }
  return out.join('\n').substring(0, 40000);
}

function json_(obj) {
  return ContentService
    .createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}
