/**
 * Tests QA_Sheet_Sync.gs against a mock of the REAL client sheet:
 *   "Content Publisher – Daily Publishing Checklist (EasyContent → WordPress)"
 *   row 1 title · row 2 Article title: / URL: / Date / Published by:
 *   row 3 how-to · row 4 Stage | Check | What to look for | Status | Notes
 *   rows 5-38 the 34 checklist items
 * Payloads are real hub output (python → /tmp/sync_payloads.json).
 * Mock environment + sheet replica live in sheet_mock.js.
 */
const fs = require("fs");
const { MockSheet, MockSS, checklistSheet, loadScript } = require("./sheet_mock.js");

const api = loadScript();
const sandbox = api.sandbox;
const doPost = api.doPost;

const P = JSON.parse(fs.readFileSync("/tmp/sync_payloads.json", "utf8"));
const LIVE = P.live, DEAD = P.dead;

let passed = 0, failed = 0;
function check(name, cond, extra) {
  if (cond) { passed++; console.log(`  PASS  ${name}`); }
  else { failed++; console.log(`  FAIL  ${name}${extra ? " — " + extra : ""}`); }
}
const rowOf = (sheet, checkName, stage) =>
  sheet.grid.findIndex((r, i) => i >= 4 && r[1] === checkName && (!stage || r[0] === stage));

/* =============================== 1. fill an empty checklist */
console.log("\n1. Empty checklist, live article payload");
{
  const s = checklistSheet("labels");
  sandbox.__ss = new MockSS([s]);
  const res = doPost(LIVE);
  check("ok", res.ok === true, JSON.stringify(res));
  check("layout=checklist", res.layout === "checklist", res.layout);
  check("url_claim=claimed", res.url_claim === "claimed", res.url_claim);
  check("URL written to D2", s.grid[1][3] === LIVE.url, JSON.stringify(s.grid[1]));
  check("title written to B2", s.grid[1][1] === LIVE.title, JSON.stringify(s.grid[1][1]));
  check("Date / Published by untouched", s.grid[1][4] === "Date / Published by:", s.grid[1][4]);
  check("rows_filled=22", res.rows_filled === 22, res.rows_filled);
  check("rows_not_auto_checked=12", res.rows_not_auto_checked === 12, res.rows_not_auto_checked);
  check("QA Status header created", s.grid[3].includes("QA Status"), JSON.stringify(s.grid[3]));
  check("QA Notes header created", s.grid[3].includes("QA Notes (auto)"));

  const sc = s.grid[3].indexOf("QA Status"), nc = s.grid[3].indexOf("QA Notes (auto)");
  const st = (name, stage) => s.grid[rowOf(s, name, stage)][sc];
  const nt = (name, stage) => s.grid[rowOf(s, name, stage)][nc];

  check("Page live & accessible → Pass", st("Page live & accessible") === "Pass", st("Page live & accessible"));
  check("Links & anchor text → Needs fix", st("Links & anchor text") === "Needs fix", st("Links & anchor text"));
  check("Images & alt text → Needs fix", st("Images & alt text", "1. Before Publishing") === "Needs fix");
  check("Alt text (WP) → Check manually", st("Alt text") === "Check manually", st("Alt text"));
  check("Featured image → Pass", st("Featured image") === "Pass", st("Featured image"));
  check("Broken images / links → Needs fix", st("Broken images / links") === "Needs fix");
  check("Headings → Needs fix", st("Headings") === "Needs fix", st("Headings"));
  check("Slug / URL → Pass", st("Slug / URL") === "Pass", st("Slug / URL"));
  check("SEO fields → Pass", st("SEO fields (if my role)") === "Pass");
  check("Unwanted code → Pass", st("Unwanted code") === "Pass", st("Unwanted code"));
  check("Broken content → Pass", st("Broken content") === "Pass", st("Broken content"));

  // rows the tools can't verify stay blank
  ["Tables", "Lists / bullets", "FAQ & FAQ schema", "Videos / embeds / buttons",
   "Status & date/time", "Image placement", "Tables & mobile formatting",
   "Tables, FAQ, videos, buttons", "Desktop view", "Horizontal scrolling",
   "Issues reported", "Tracker updated"].forEach(name => {
    const i = rowOf(s, name);
    check(`not auto-checked: ${name}`, !s.grid[i][sc] && !s.grid[i][nc],
          JSON.stringify([s.grid[i][sc], s.grid[i][nc]]));
  });

  // human columns untouched
  check("your Status col untouched (row 5)", s.grid[4][3] === "Pass", s.grid[4][3]);
  check("your Notes col untouched (row 5)", s.grid[4][4] === "checked by hand", s.grid[4][4]);
  check("your Status col untouched (row 6)", s.grid[5][3] === "N/A", s.grid[5][3]);
  check("your Notes col untouched (row 6)", s.grid[5][4] === "no H2s in this one");

  // note content is useful
  const linkNote = nt("Links & anchor text");
  check("links note has area + items", /^Needs fix \(/.test(linkNote) && linkNote.includes("Links:") && linkNote.includes("[WARN]"),
        linkNote.slice(0, 120));
  check("links note carries exact location", /https?:\/\//.test(linkNote));
  check("alt note explains manual check", /human eye|AI review/i.test(nt("Alt text")), nt("Alt text").slice(0, 90));

  // log tab
  const log = sandbox.__ss.getSheetByName("QA Log");
  check("QA Log created", !!log);
  check("log headers (10)", log.grid[0].length === 10 && log.grid[0][0] === "Checked at" && log.grid[0][9] === "Checklist",
        JSON.stringify(log.grid[0]));
  check("log row appended", log.grid.length === 2);
  check("log verdict/score", log.grid[1][3] === LIVE.verdict && log.grid[1][4] === LIVE.score, JSON.stringify(log.grid[1].slice(0, 6)));
  check("log checklist summary", /22 rows filled, 12 not auto-checked/.test(log.grid[1][9]), log.grid[1][9]);
}

/* =============================== 2. different article in the sheet */
console.log("\n2. Sheet already holds a DIFFERENT article");
{
  const s = checklistSheet("same-cell");
  sandbox.__ss = new MockSS([s]);
  const before = JSON.stringify(s.grid);
  const res = doPost(LIVE);
  check("ok (not an error)", res.ok === true, JSON.stringify(res));
  check("url_claim=mismatch", res.url_claim === "mismatch", res.url_claim);
  check("skipped_reason present", /different article/i.test(res.skipped_reason || ""), res.skipped_reason);
  check("rows_filled=0", res.rows_filled === 0);
  check("checklist grid untouched", JSON.stringify(s.grid) === before);
  check("no QA columns added", !s.grid[3].includes("QA Status"), JSON.stringify(s.grid[3]));
  const log = sandbox.__ss.getSheetByName("QA Log");
  check("still logged", log && /^skipped: /.test(log.grid[1][9]), log && log.grid[1][9]);
}

/* =============================== 3. same article already in the sheet */
console.log("\n3. Sheet URL matches (no trailing slash) → refresh");
{
  const s = checklistSheet("match");
  sandbox.__ss = new MockSS([s]);
  const res = doPost(LIVE);
  check("url_claim=match", res.url_claim === "match", res.url_claim);
  check("rows_filled=22", res.rows_filled === 22, res.rows_filled);
  check("URL cell not duplicated", s.grid[1][2].split("http").length === 2, s.grid[1][2]);
}

/* =============================== 4. merged label cell */
console.log("\n4. Merged URL label cell");
{
  const s = checklistSheet("merged");
  sandbox.__ss = new MockSS([s]);
  const res = doPost(LIVE);
  check("url_claim=claimed", res.url_claim === "claimed", res.url_claim);
  check("merge written at top-left", String(s.grid[1][2]).indexOf("URL: " + LIVE.url) === 0, s.grid[1][2]);
  check("rows still filled", res.rows_filled === 22, res.rows_filled);
}

/* =============================== 5. dead page payload */
console.log("\n5. 404 payload → only the reachability row is filled");
{
  const s = checklistSheet("labels", DEAD.url);
  sandbox.__ss = new MockSS([s]);
  const res = doPost(DEAD);
  check("rows_filled=1", res.rows_filled === 1, res.rows_filled);
  check("rows_not_auto_checked=33", res.rows_not_auto_checked === 33, res.rows_not_auto_checked);
  const sc = s.grid[3].indexOf("QA Status");
  const i = rowOf(s, "Page live & accessible");
  check("Page live & accessible → Fail", s.grid[i][sc] === "Fail", s.grid[i][sc]);
  check("fail note has the URL + how", /404/.test(s.grid[i][sc + 1]) && /→/.test(s.grid[i][sc + 1]),
        s.grid[i][sc + 1].slice(0, 100));
  const j = rowOf(s, "Links");
  check("Links row left blank (not evaluated)", !s.grid[j][sc], s.grid[j][sc]);
}

/* =============================== 6. picks the right tab */
console.log("\n6. Multiple checklist tabs → picks the one for this article");
{
  const a = checklistSheet("labels", "https://site.com/article-a", "Daily Checklist – A");
  a.grid[1][3] = "https://site.com/article-a";
  const b = checklistSheet("labels", "https://site.com/article-b", "Daily Checklist – B");
  b.grid[1][3] = "https://site.com/article-b/";          // trailing slash differs
  sandbox.__ss = new MockSS([a, b]);
  const res = doPost(Object.assign({}, LIVE, { url: "https://site.com/article-b" }));
  check("picked tab B", res.sheet === "Daily Checklist – B", res.sheet);
  check("tab A untouched", !a.grid[3].includes("QA Status"), JSON.stringify(a.grid[3]));
  check("tab B filled", res.rows_filled === 22, res.rows_filled);
}

/* =============================== 7. article-list fallback */
console.log("\n7. Plain article-list sheet (old layout) still works");
{
  const s = new MockSheet("Sheet1", [
    ["Post", "URL", "Status"],
    ["First", "https://site.com/a/", "draft"],
    ["Second", "https://site.com/b", "live"],
  ]);
  sandbox.__ss = new MockSS([s]);
  const res = doPost(LIVE);
  check("layout=list", res.layout === "list", res.layout);
  check("appended new row (fixture has 3 rows)", res.created_row === 4, JSON.stringify(res));
  check("QA columns added", s.grid[0].includes("QA Verdict") && s.grid[0].includes("QA Fix count"), JSON.stringify(s.grid[0]));
  check("verdict written", s.grid[3].includes(LIVE.verdict), JSON.stringify(s.grid[3]));
  const res2 = doPost(Object.assign({}, LIVE, { url: "https://site.com/a" }));
  check("matches existing row ignoring slash", res2.matched_row === 2 && res2.created_row === 0, JSON.stringify(res2));
}

/* =============================== 8. error paths */
console.log("\n8. Error paths");
{
  const s = new MockSheet("Sheet1", [["Name", "Notes"], ["x", "y"]]);
  sandbox.__ss = new MockSS([s]);
  const res = doPost(LIVE);
  check("no checklist + no URL column → clear error", res.ok === false && /No checklist table and no URL column/i.test(res.error),
        JSON.stringify(res));
  sandbox.doPost({ postData: { contents: JSON.stringify({ verdict: "Ready" }) } });
  let r = api.result;
  check("missing url → error", r && r.ok === false && /url/i.test(r.error), JSON.stringify(r));
  sandbox.doPost({ postData: { contents: "not json" } });
  r = api.result;
  check("bad JSON → error, no throw", r && r.ok === false, JSON.stringify(r));
  r = api.doGet();
  check("doGet health", r.ok === true && r.layout === "daily-checklist", JSON.stringify(r));
}

/* =============================== 9. pull mode (sheet pulls from hub) */
console.log("\n9. Pull mode: the sheet pulls pending runs from the hub");
{
  const hub = { queue: [Object.assign({}, LIVE, { run_id: 101 }), Object.assign({}, DEAD, { run_id: 102 })], acks: [] };
  const api2 = loadScript(undefined, { hub });
  api2.sandbox.HUB_URL = "https://hub.example";
  api2.sandbox.HUB_TOKEN = "tok";
  const sheet = checklistSheet("labels", LIVE.url);
  api2.ss = new MockSS([sheet]);

  const res = api2.sandbox.syncFromHub_(false);
  check("applies both queued runs", res.ok === true && res.applied === 2, JSON.stringify(res));
  check("no apply errors", res.errors.length === 0, JSON.stringify(res.errors));
  check("QA columns written", sheet.grid[3].includes("QA Status"), JSON.stringify(sheet.grid[3]));
  const sc = sheet.grid[3].indexOf("QA Status");
  check("live run filled Links row", sheet.grid[rowOf(sheet, "Links & anchor text")][sc] === "Needs fix");
  check("2nd (404) run skipped: different article", /skipped/.test(api2.sandbox.__ss.getSheetByName("QA Log").grid[2][9]),
        api2.sandbox.__ss.getSheetByName("QA Log").grid[2][9]);
  check("QA Log has header + 2 rows", api2.sandbox.__ss.getSheetByName("QA Log").grid.length === 3);
  check("ack sent with both ids", hub.acks.length === 1 && hub.acks[0].ids.join(",") === "101,102",
        JSON.stringify(hub.acks));

  hub.queue = [];
  const res2 = api2.sandbox.syncFromHub_(false);
  check("empty queue → applied 0", res2.ok === true && res2.applied === 0, JSON.stringify(res2));
  check("no extra ack for empty pull", hub.acks.length === 1);

  const before = JSON.stringify(sheet.grid);
  api2.sandbox.HUB_TOKEN = "wrong";
  const res3 = api2.sandbox.syncFromHub_(false);
  check("bad token → error, nothing applied", res3.ok === false && res3.applied === 0, JSON.stringify(res3));
  check("sheet untouched on bad token", JSON.stringify(sheet.grid) === before);

  const api3 = loadScript(undefined, { hub });
  api3.ss = new MockSS([checklistSheet("labels", LIVE.url)]);
  const res4 = api3.sandbox.syncFromHub_(true);
  check("unset constants → error + alert", res4.ok === false && api3.alerts.length === 1, JSON.stringify(api3.alerts));

  api2.sandbox.onOpen();
  check("QA Hub menu registered", api2.menus.length === 1, JSON.stringify(api2.menus));
  api2.sandbox.menuInstallTrigger_();
  check("5-min trigger installed", api2.triggers.join(",") === "syncFromHubSilent_", JSON.stringify(api2.triggers));
  api2.sandbox.menuRemoveTrigger_();
  check("trigger removed", api2.triggers.length === 0, JSON.stringify(api2.triggers));
}

console.log(`\n${passed} passed, ${failed} failed`);
process.exit(failed ? 1 : 0);
