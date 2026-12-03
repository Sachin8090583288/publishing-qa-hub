# Publishing QA Hub — deploy it as your own tool

A third tool that sits next to **Blog QA Checker** and **Framecheck / image audit**:
paste article URLs, both checkers run in parallel, and you get **one merged verdict**
with a fix-first list, saved audit history, CSV export, and a filled **Daily Checklist**
sheet.

It is a single small Flask app — one Python file, two HTML templates, one Apps Script —
so it deploys exactly like your other two Render services.

---

## What's in the box

| File | What it is |
|---|---|
| `app.py` | The whole server: checkers, merge logic, history DB, CSV, checklist export, sheet-sync queue, login |
| `templates/index.html` | The dashboard UI |
| `templates/login.html` | The team-password screen (same idea as Blog QA Checker's) |
| `apps_script/QA_Sheet_Sync.gs` | Google Apps Script for your Daily Checklist sheet |
| `render_checklist.js` + `sheet_mock.js` | Runs the Apps Script logic on the server so the export matches the sheet exactly |
| `Dockerfile` | Python **and** Node in one image (Node is needed for the checklist export) |
| `render.yaml` | One-click Render Blueprint: service + environment variables |
| `requirements.txt` | flask, requests, gunicorn, openpyxl |
| `SETUP_SHEETS_SYNC.md` | How the Google Sheet side works (3 ways, easiest first) |
| `test_*.py`, `test_*.js` | 150 automated checks — run them any time |

---

## Deploy on Render (recommended — same as your other two tools)

### Step 1 — Put the code on GitHub

1. Sign in at **github.com** → **New repository** (top-right **+**).
2. Name it `publishing-qa-hub`, choose **Private**, click **Create repository**.
3. On the next screen click **uploading an existing file**.
4. Drag in **every file from this folder except** `qa_history.db`, `sync_config.json`,
   `samples/` and `__pycache__/` (they're local data and secrets — `.gitignore` lists them).
5. Scroll down → **Commit changes**.

### Step 2 — Create the service

1. **render.com** → **New +** → **Blueprint** → connect your GitHub account → pick
   `publishing-qa-hub` → **Apply**. Render reads `render.yaml` and builds the Docker image.
2. It will ask for two values:
   - **TEAM_PASSWORD** — the password for your hub's login screen (Blog QA uses `team`).
   - **QA_PASSWORD** — the password the hub uses to log into Blog QA Checker (`team`).
3. `QA_QUEUE_TOKEN` and `SECRET_KEY` are generated for you and stay the same on every
   redeploy — that matters, because your Google Sheet uses the token.
4. Wait for **Live**. Your URL looks like `https://publishing-qa-hub.onrender.com`.

> Prefer clicking instead of Blueprints? **New + → Web Service →** pick the repo →
> **Runtime: Docker** → add the same environment variables → **Create Web Service**.

### Step 3 — Point the Google Sheet at the new URL (once)

1. Open your hub URL, log in with `TEAM_PASSWORD`.
2. **History** card → **Sheet sync** → **Automatic mode** → **⧉ Copy ready-to-paste script**.
   The script now contains your permanent Render URL and token.
3. In your sheet: **Extensions → Apps Script** → select all → delete → paste → **Save**.
4. Reload the sheet → **QA Hub → Sync pending runs now**.

From then on the sheet sync no longer depends on any temporary preview URL.

---

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `TEAM_PASSWORD` | `team` | Login password for the hub itself |
| `QA_PASSWORD` | `team` | Password used to log into Blog QA Checker |
| `QA_QUEUE_TOKEN` | auto-generated, persisted | Secret the Google Sheet uses to pull pending runs. Set it in production so redeploys can't rotate it |
| `SECRET_KEY` | falls back to the queue token | Signs the login session cookie |
| `SESSION_DAYS` | `30` | How long one login lasts |
| `DATA_DIR` | app folder | Where `qa_history.db` + `sync_config.json` live |
| `DB_PATH` | `$DATA_DIR/qa_history.db` | Override the history file directly |
| `QA_BASE` | `https://blog-qa-checker.onrender.com` | Blog QA Checker |
| `FC_BASE` | `https://image-relevance-content-checker.onrender.com` | Framecheck / image audit |
| `PORT` | `7878` | Set automatically by Render |

---

## Keeping audit history

Render's free plan has an **ephemeral filesystem**: `qa_history.db` resets when the
service redeploys or restarts. Three ways to handle it, cheapest first:

1. **CSV export** — the dashboard's export buttons download the full history any time.
2. **Google Sheet** — every synced run lands in your sheet's **QA Log** tab, which is
   your permanent record.
3. **Render Disk** (paid add-on) — mount 1 GB at `/data`; the `render.yaml` has the
   three commented lines ready to uncomment. History then survives everything.

The two checkers themselves keep no state here, so a reset only loses the hub's list of
past runs — nothing breaks.

---

## Run it locally

```bash
pip install -r requirements.txt
python3 app.py                      # http://127.0.0.1:7878  (login: team)
```

Or with Docker, exactly like production:

```bash
docker build -t qa-hub .
docker run --rm -p 7878:7878 -e TEAM_PASSWORD=team qa-hub
```

## Run the tests

```bash
python3 test_verdict.py           # merge + verdict logic
python3 test_pull_mode.py         # sheet-sync queue auth
python3 test_checklist_export.py  # paste / CSV / Excel exports
node    test_apps_script.js       # the Apps Script itself
python3 test_batch.py             # end-to-end batch (needs internet)
python3 test_accuracy.py          # link/dimension/alt accuracy (needs internet)
```

---

## Security notes

- Everything except `/health`, `/login` and the two token-authenticated sheet-sync
  endpoints requires the team password — including the CSV exports and the
  ready-to-paste script (which contains the token).
- `QA_QUEUE_TOKEN` is the only credential your Google Sheet holds. It can **read** queued
  results, nothing more; it can't delete history or change config.
- The Apps Script writes only two new columns (`QA Status`, `QA Notes (auto)`), fills
  `Article title` / `URL` when they're empty, and appends **QA Log** rows. Your own
  `Status` and `Notes / Action taken` columns, and `Date / Published by`, are never
  touched. If a tab's URL belongs to a different article, the checklist is left alone.
