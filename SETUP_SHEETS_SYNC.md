# Getting QA results into your Daily Checklist sheet

Three ways — pick one. All three write the same two columns (**QA Status**, **QA Notes (auto)**)
plus a **QA Log** tab; your own Status / Notes columns are never touched.

| Way | Setup | How it runs |
|---|---|---|
| **A. Easy mode** | none | 📋 copy from the dashboard → Ctrl/Cmd+V into the sheet |
| **B. Automatic** | one paste into Apps Script | a **QA Hub** menu inside your sheet (manual, or every 5 min) |
| **C. Just ask** | none | send the article URL in chat; the finished checklist comes back as a file |

---

## A. Easy mode — no setup at all

1. Dashboard → paste the article URL → **Run both checks →**
2. In **History**, click **📋** on that run — or **📋 Copy filled checklist (newest run)** in the
   Sheet sync box.
3. In your spreadsheet: **File → Make a copy** (fresh checklist per article), click cell **A1**,
   then **Ctrl/Cmd+V**.

The paste lands exactly on your sheet's shape: 34 checklist rows, your `Status` and
`Notes / Action taken` columns left empty for you, the two QA columns filled.
**⬇ Excel** downloads the same thing as a formatted `.xlsx` with a **QA Log** tab.

Direct endpoints (run_id optional — newest run by default):
`/api/checklist.tsv?run_id=N` · `/api/checklist.xlsx?run_id=N` · `/api/checklist.csv?run_id=N`

---

## B. Automatic mode — one paste (pull mode)

Your Workspace (brightrays.com) blocks anonymous Apps Script web apps, so the hub **cannot push**.
Pull mode flips the direction: your sheet — running as *you*, inside the domain — fetches pending
runs from the dashboard and writes them itself. **No web-app deployment is required at all.**
Takes ~2 minutes, once.

### Step 1 — Copy the ready-to-paste script

Dashboard → **History** card → **Sheet sync** box → **Automatic mode** →
**⧉ Copy ready-to-paste script**. That copy already contains your `HUB_URL` and `HUB_TOKEN` —
there is nothing to edit.
In your sheet: **Extensions → Apps Script** → select-all (`Ctrl/Cmd+A`) → delete → paste → **Save**.

> Pasted the raw file by mistake? Open **Why pull mode? (constants only · old push mode)** in the
> same box → **⧉ Copy just HUB_URL + HUB_TOKEN** → overwrite the two `var` lines at the top → Save.

### Step 2 — Reload the sheet, use the QA Hub menu

Close the editor tab and **reload the spreadsheet**. A **QA Hub** menu appears in the menu bar:

| Menu item | What it does |
|---|---|
| **Sync pending runs now** | Pulls every not-yet-synced run from the dashboard, fills your checklist + QA Log, and ticks the runs off in History |
| **Auto-sync: install 5-min trigger** | Same thing automatically, every 5 minutes, even with the sheet closed |
| **Auto-sync: remove trigger** | Stops the automatic pulls |

Workflow: paste article URL(s) in the dashboard → **Run both checks →** → in the sheet:
**QA Hub → Sync pending runs now** (or let the trigger do it).

---

## What gets written to your Daily Checklist

- Two new columns at the right: **`QA Status`** (`Pass` / `Needs fix` / `Fail` / `Check manually`)
  and **`QA Notes (auto)`** — issue count plus each issue with its exact location and fix.
- Your own **Status** and **Notes / Action taken** columns are never modified;
  **Date / Published by** is left alone; **Article title** / **URL** are filled only if empty.
- A timestamped row per run in a **QA Log** tab (created automatically).
- Rows the tools can't verify — Tables, Lists / bullets, FAQ & FAQ schema, Videos / embeds /
  buttons, Image placement, Tables & mobile formatting, Desktop view, Horizontal scrolling,
  Status & date/time, and the whole **4. Wrap-up** stage — stay **blank** for you.
  (Typical article: 22 of 34 rows filled, 12 left for you.)
- If the tab's `URL:` field already holds a **different** article, the checklist is left
  untouched and the run is only logged — a batch can never write into the wrong article.
- Several checklist tabs in one spreadsheet? The tab whose URL matches gets filled.

---

## Security

- `HUB_TOKEN` is the only credential. It lets its holder read your queued results
  (URLs, verdicts, fixes) — keep it inside `Code.gs`, don't screenshot it.
- Nothing is ever written to your sheet except the two QA columns, empty title/URL fields,
  and QA Log rows. The script never reads or deletes your other data.
- The old deployment you created can stay or be archived (**Deploy → Manage deployments → 🗑**);
  pull mode doesn't use it.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| No **QA Hub** menu after reload | The script wasn't saved, or `onOpen` didn't run — close & reopen the sheet; if still missing, run `onOpen` once from the editor's function dropdown |
| Alert "Set HUB_URL and HUB_TOKEN…" | Step 2 wasn't saved — paste both lines again, Save |
| Alert "The hub refused the request: Bad or missing token" | Token mismatch — re-copy both constants from the dashboard |
| "Nothing pending — every run is already in the sheet" | Correct: run a check in the dashboard first |
| Dashboard History never ticks off | The ack call failed — check the sheet's **Extensions → Apps Script → Executions** log |
| Want it instant instead of 5-min | Use the menu item manually, or lower the interval by editing the trigger in the editor (⏰ Triggers page) |

Push mode (hub → web app) still exists in the dashboard under
**Sheet sync → "Why pull mode?"** for the day your admin allows anonymous web apps.
