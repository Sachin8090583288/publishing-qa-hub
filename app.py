"""Publishing QA Hub — integrates Blog QA Checker + Framecheck/audit.

Runs both checkers in parallel for each article URL and merges the results
into one combined verdict with a unified fix-first list.
"""

import csv
import hmac
import io
import json
import os
import re
import secrets
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import requests
from flask import (Flask, Response, jsonify, redirect, render_template, request,
                   session)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# On a PaaS the repo directory can be read-only-ish / wiped on redeploy, so the
# SQLite file and the sync config live in DATA_DIR (override for a mounted disk).
DATA_DIR = os.environ.get("DATA_DIR") or BASE_DIR
try:
    os.makedirs(DATA_DIR, exist_ok=True)
except OSError:
    DATA_DIR = BASE_DIR
DB_PATH = os.environ.get("DB_PATH") or os.path.join(DATA_DIR, "qa_history.db")
SYNC_CFG_PATH = os.environ.get("SYNC_CFG_PATH") or os.path.join(DATA_DIR, "sync_config.json")
APPSCRIPT_PATH = os.path.join(BASE_DIR, "apps_script", "QA_Sheet_Sync.gs")

QA_BASE = os.environ.get("QA_BASE", "https://blog-qa-checker.onrender.com").rstrip("/")
FC_BASE = os.environ.get("FC_BASE", "https://image-relevance-content-checker.onrender.com").rstrip("/")
QA_PASSWORD = os.environ.get("QA_PASSWORD", "team")
CONNECT_TIMEOUT = 20
READ_TIMEOUT = 300

# ---- the hub's own front door (same idea as Blog QA Checker's team password) --
TEAM_PASSWORD = os.environ.get("TEAM_PASSWORD", "team")
# Set QA_QUEUE_TOKEN in production so the sheet's token survives redeploys.
QUEUE_TOKEN_ENV = os.environ.get("QA_QUEUE_TOKEN", "").strip()
SESSION_DAYS = int(os.environ.get("SESSION_DAYS", "30"))

app = Flask(__name__)
app.permanent_session_lifetime = timedelta(days=SESSION_DAYS)


import blog_qa_engine
import framecheck_engine

# ---------------------------------------------------------------- Blog QA (in-process)
def _adapt_blog_qa(url, raw):
    """Adapt blog_qa_engine.scan() output into the hub's expected QA schema."""
    if not isinstance(raw, dict):
        return {"ok": False, "url": url, "error": "Blog QA returned an invalid result."}
    if raw.get("error"):
        return {"ok": False, "url": url, "error": str(raw["error"])}

    status_map = {"red": "Not Ready", "yellow": "Needs Fixes", "green": "Ready"}
    verdict = status_map.get(raw.get("status"), "Needs Fixes")
    meta = raw.get("meta") or {}
    totals = raw.get("totals") or {}

    fix_first = []
    manual = []
    tips = []
    checks_by_cat = {}

    for idx, it in enumerate(raw.get("items") or []):
        cat = it.get("cat") or "General"
        st = it.get("status")
        title = it.get("title") or "Check"
        msg = it.get("msg") or ""
        why = it.get("why") or ""
        how = it.get("fix") or ""
        loc = it.get("loc") or ""
        detail = f"{msg} ({why})".strip() if why and why not in msg else msg
        key = f"bqa:{cat}:{title}:{idx}"

        if st == "issue":
            entry = {
                "key": key,
                "check": title,
                "msg": detail,
                "how": how,
                "link": loc,
                "level": "must",
                "scope": "post",
            }
            fix_first.append(entry)
            checks_by_cat.setdefault(cat, []).append(entry)
        elif st == "cnv":
            is_manual = bool(it.get("manual"))
            entry = {
                "key": key,
                "check": title,
                "msg": detail,
                "how": how,
                "link": loc,
                "level": "manual" if is_manual else "tip",
                "scope": "post",
            }
            if is_manual:
                manual.append(entry)
            else:
                tips.append(entry)
            checks_by_cat.setdefault(cat, []).append(entry)
        else:
            checks_by_cat.setdefault(cat, []).append({
                "key": key,
                "check": title,
                "msg": msg,
                "level": "pass",
                "scope": "post",
            })

    total_checks = totals.get("total", 0) or 0
    passed_checks = totals.get("passed", 0) or 0
    score_val = round((passed_checks / total_checks) * 100) if total_checks > 0 else None

    return {
        "ok": True,
        "url": url,
        "title": meta.get("title") or url,
        "verdict": verdict,
        "score": score_val,
        "counts": {
            "must": len(fix_first),
            "should": 0,
            "manual": len(manual),
            "pass": totals.get("passed", 0),
        },
        "fix_first": fix_first,
        "manual": manual,
        "tips": tips,
        "site_wide": [],
        "checks": [{"name": cat, "issues": iss} for cat, iss in checks_by_cat.items()],
    }


class QAClient:
    """In-process Blog QA runner (no external Render service call)."""

    def check(self, url, fresh=False, user="qa-hub"):
        try:
            raw = blog_qa_engine.scan(url, do_render=False)
            return _adapt_blog_qa(url, raw)
        except Exception as exc:
            return {"ok": False, "url": url, "error": f"Blog QA failed ({exc.__class__.__name__}: {exc})."}


qa_client = QAClient()


# ---------------------------------------------------------------- Framecheck (in-process)
def frame_audit(url, ai_review=False):
    try:
        return framecheck_engine.audit_article(str(url or ""), bool(ai_review))
    except framecheck_engine.AuditError as exc:
        return {"error": str(exc)}
    except Exception as exc:
        return {"error": f"Framecheck failed ({exc.__class__.__name__}: {exc})."}


# ---------------------------------------------------------------- merge logic
# Final verdicts shown to the user (exactly four):
#   Not Ready (fail) · Needs Fixes (warn) · Ready (pass) · Partial (partial)
LEVEL_RANK = {"fail": 0, "must": 0, "warn": 1, "manual": 2, "tip": 3, "info": 4, "pass": 5}
LABELS = {"pass": "Ready", "warn": "Needs Fixes", "fail": "Not Ready", "partial": "Partial"}

# Error classification: a "page" error means the ARTICLE could not be loaded
# (404/410/403…), a "service" error means one of the two tools failed us.
_SERVICE_RE = re.compile(r"unreachable|non-?json|login|timed?[- ]?out|timeout|network", re.I)
_PAGE_RE = re.compile(
    r"HTTP\s*[45]\d\d|publisher returned|page returned an error|not found|404|410", re.I
)


def _err_kind(text):
    """Classify an error string as 'service' (tool failed) or 'page' (article failed)."""
    t = text or ""
    if _SERVICE_RE.search(t):
        return "service"
    if _PAGE_RE.search(t):
        return "page"
    return "service"


# Framecheck's legitimate "the page has no server-rendered editorial images"
# answer — a valid audit result (0 images), not a tool failure.
_ZERO_IMAGES_RE = re.compile(
    r"no likely editorial images|no .*editorial images .*found|no images (were )?found", re.I
)


def _frame_kind(text):
    """Classify a Framecheck error as 'zero' | 'page' | 'service'."""
    t = text or ""
    if _ZERO_IMAGES_RE.search(t):
        return "zero"
    if _SERVICE_RE.search(t):
        return "service"
    if _PAGE_RE.search(t):
        return "page"
    return "service"


def _qa_assess(qa):
    """Return 'pass'|'warn'|'fail' for a usable Blog QA report, else None."""
    if not qa.get("ok"):
        return None
    verdict = (qa.get("verdict") or "").strip().lower()
    counts = qa.get("counts") or {}
    if verdict == "not ready" or counts.get("must", 0) > 0:
        return "fail"
    if verdict == "needs fixes" or counts.get("should", 0) > 0:
        return "warn"
    return "pass"


def _frame_assess(frame):
    """Return 'pass'|'warn'|'fail' for a usable Framecheck report, else None."""
    summary = frame.get("summary")
    if not summary:
        return None
    if summary.get("size_failed", 0) > 0:
        return "fail"
    if summary.get("dimensions_failed", 0) > 0 or summary.get("missing_alt", 0) > 0:
        return "warn"
    return "pass"


def _clean_url(u):
    """Make an upstream-reported address usable.

    Blog QA sometimes reports a link exactly as it appears in the page HTML,
    which can be hard-wrapped (whitespace inside the href) and can carry a
    duplicated host ("https://host//host/path"). Whitespace is stripped and the
    duplicate host collapsed. Non-URL strings (filenames, check names such as
    "H1 / H2 / H3 structure") are returned untouched.
    """
    s = str(u or "").strip()
    if not s.lower().startswith(("http://", "https://")):
        return s
    s = re.sub(r"\s+", "", s)
    m = re.match(r"^(https?://[^/]+)(/.*)$", s)
    if m:
        origin, path = m.group(1), m.group(2)
        bare = origin.split("://", 1)[1].lower()
        path = re.sub(r"^/{2,}", "/", path)
        low = path.lower()
        if low.startswith("/" + bare + "/"):
            path = path[len(bare) + 1:]
        elif low == "/" + bare:
            path = ""
        if path and not path.startswith("/"):
            path = "/" + path
        s = origin + path
    return s


def _href_is_malformed(link):
    """True when the reported link has whitespace inside it — the anchor's href
    is hard-wrapped in the page HTML, so a reader's browser requests a
    malformed address and gets a 404 even when the destination exists."""
    s = str(link or "")
    return bool(re.search(r"\s", s)) and s.strip().lower().startswith(("http://", "https://"))


def _issue_location(item):
    """Best-effort exact location for a Blog QA issue.

    Order: explicit link -> filename inside the message -> short
    'Place: …' prefix (e.g. 'Table of contents:', 'Comments:') ->
    parent check name.
    """
    if item.get("link"):
        return _clean_url(item["link"])
    msg = item.get("msg") or ""
    # a file named in the message (img_heavy, img_alt_missing, img_low_res…)
    m = re.search(r"([\w.-]+\.(?:png|jpe?g|webp|gif|avif|svg))", msg, re.I)
    if m:
        return m.group(1)
    # 'Some place: rest of message' — place is the location
    m = re.match(r"^([^:]{2,60}?):\s+\S", msg)
    if m and not m.group(1)[0].isdigit() and "." not in m.group(1)[-3:]:
        prefix = m.group(1).strip()
        # a leading prefix without spaces is a slug/filename fragment too
        if prefix and not prefix.endswith((".", "!", "?")):
            return prefix
    return item.get("check") or item.get("rule") or ""


def _qa_fixes(qa):
    """Every actionable Blog QA issue (fix-first, manual, tips, site-wide),
    de-duplicated by key, each carrying its exact location."""
    if not qa.get("ok"):
        return [], set()
    fix_first_keys = {it.get("key") for it in (qa.get("fix_first") or []) if it.get("key")}
    # flatten check-internal issues, injecting the parent check name
    from_checks = []
    for c in (qa.get("checks") or []):
        for iss in (c.get("issues") or []):
            if iss.get("level") in ("fail", "must", "warn", "manual", "tip"):
                from_checks.append({**iss, "check": iss.get("check") or c.get("name") or ""})
    buckets = [
        qa.get("fix_first") or [],
        qa.get("manual") or [],
        qa.get("tips") or [],
        qa.get("site_wide") or [],
        from_checks,   # belt-and-braces: anything the curated lists missed
    ]
    out, seen = [], set()
    for bucket in buckets:
        for it in bucket:
            key = it.get("key")
            if key:
                if key in seen:
                    continue
                seen.add(key)
            level = it.get("level") or "warn"
            if level == "must":
                level = "fail"
            if level in ("pass", "info", None):
                continue
            raw_link = it.get("link") or ""
            detail = it.get("msg") or ""
            how = it.get("how") or ""
            location = _issue_location(it)
            if _href_is_malformed(raw_link):
                # The anchor itself is broken in the HTML, not (necessarily)
                # the destination — say so, and give a usable address.
                clean = _clean_url(raw_link)
                if raw_link in detail:
                    detail = detail.replace(raw_link, clean)
                detail = (detail + " " if detail else "") + (
                    "The href in the page HTML contains a line break or stray spaces, so a "
                    "reader's browser requests a malformed address. Cleaned address: " + clean
                )
                how = ("Fix the anchor itself: remove the whitespace inside the href attribute "
                       "(in the editor or the HTML), then confirm the destination loads.")
                location = clean
            out.append({
                "source": "Blog QA",
                "level": level,
                "title": it.get("check") or "Fix",
                "detail": detail,
                "how": how,
                "location": location,
                "scope": it.get("scope") or "post",
                "rule": it.get("rule") or "",
                "priority": bool(key and key in fix_first_keys),
            })
    return out, fix_first_keys


def _frame_fixes(frame):
    """Every Framecheck issue, each located by image URL + nearest heading."""
    fixes = []
    for im in frame.get("images") or []:
        tag = "Featured image" if im.get("is_featured") else f"Image {im.get('ordinal', '?')}"
        heading = im.get("heading") or ""
        nat = im.get("native") or {}
        webp = im.get("webp") or {}
        rend = im.get("page_rendition") or {}
        image_url = nat.get("url") or webp.get("url") or rend.get("url") or ""
        dims = im.get("dimensions") or {}
        size = im.get("file_size") or {}
        alt = im.get("alt_relevance") or {}
        head_rel = im.get("heading_relevance") or {}
        placement = im.get("placement") or {}

        def add(level, title, detail, how):
            fixes.append({
                "source": "Framecheck", "level": level, "title": title,
                "detail": detail, "how": how,
                "location": image_url or heading or "",
                "scope": "post", "rule": "", "priority": False,
            })

        if size.get("status") == "fail":
            add("fail", f"{tag}: file too large",
                (heading + " — " if heading else "") + size.get("note", "Over the 2 MB limit."),
                "Compress or export a smaller file (≤ 2,000,000 bytes).")
        if dims.get("status") == "fail":
            wh = f"{nat.get('width')}×{nat.get('height')}" if nat.get("width") else ""
            add("warn", f"{tag}: not exact 16:9",
                (heading + " — " if heading else "") + (wh + " — " if wh else "") + dims.get("note", ""),
                "Crop/resize to an exact 16:9 ratio (e.g. 1280×720).")
        if not (im.get("alt") or "").strip():
            add("warn", f"{tag}: missing alt text",
                heading or "Image has no alt attribute.",
                "Write a short, descriptive alt attribute.")
        if alt.get("status") == "fail":
            add("warn", f"{tag}: alt text off-topic",
                alt.get("note") or "Alt text does not describe the image.",
                im.get("suggested_alt") or "Rewrite the alt text to match the image.")
        if head_rel.get("status") == "fail":
            add("warn", f"{tag}: image does not match its heading",
                head_rel.get("note") or "The image content does not match the section it sits under.",
                "Swap the image or move it to the matching section.")
        if placement.get("status") == "fail":
            add("warn", f"{tag}: image under the wrong heading",
                placement.get("note") or "Image appears under a heading that does not describe it.",
                "Move the image under the heading it illustrates.")
    return fixes


def combine(qa, frame, url=""):
    """Merge both reports into exactly one verdict + one prioritised fix list.

    Verdict rules:
      · both tools usable  -> fail > warn > pass from their combined findings
      · one tool usable    -> fail wins as Not Ready; otherwise Partial
      · neither usable     -> page error (dead article) = Not Ready; else Partial
    """
    qa_assess = _qa_assess(qa)          # None = unusable
    qa_kind = None
    if qa_assess is None:
        qa_kind = _err_kind(qa.get("error") or "")

    # Framecheck: a "0 editorial images" answer is a valid report, not a failure.
    frame_eff = frame
    frame_assess = _frame_assess(frame)
    frame_kind = None
    if frame_assess is None:
        fk = _frame_kind(frame.get("error") or "")
        if fk == "zero":
            frame_eff = {**frame, "summary": {
                "image_count": 0, "dimensions_failed": 0,
                "size_failed": 0, "missing_alt": 0,
            }}
            frame_assess = _frame_assess(frame_eff)
        else:
            frame_kind = fk

    # Only SERVICE failures mean a tool is "missing". A page error means the
    # tool answered — the article itself is the problem.
    missing = []
    if qa_assess is None and qa_kind == "service":
        missing.append("Blog QA")
    if frame_assess is None and frame_kind == "service":
        missing.append("Framecheck")

    reasons = []

    # --- Blog QA reasons
    if qa_assess is not None:
        verdict = qa.get("verdict") or ""
        counts = qa.get("counts") or {}
        extra = ""
        if counts.get("must"):
            extra = f" ({counts['must']} must-fix)"
        elif counts.get("should"):
            extra = f" ({counts['should']} should-fix)"
        reasons.append(f"Blog QA: {verdict or 'Ready'}{extra}")
    else:
        reasons.append(f"Blog QA failed: {qa.get('error') or 'unknown error'}")

    # --- Framecheck reasons
    summary = frame_eff.get("summary")
    if frame_assess is not None:
        if summary.get("size_failed", 0) > 0:
            reasons.append(f"Framecheck: {summary['size_failed']} image(s) over 2 MB")
        if summary.get("dimensions_failed", 0) > 0:
            reasons.append(f"Framecheck: {summary['dimensions_failed']} image(s) not exact 16:9")
        if summary.get("missing_alt", 0) > 0:
            reasons.append(f"Framecheck: {summary['missing_alt']} image(s) missing alt")
        if summary.get("image_count", 0) == 0:
            reasons.append("Framecheck: no editorial images found")
        elif not any(summary.get(k, 0) for k in ("size_failed", "dimensions_failed", "missing_alt")):
            reasons.append("Framecheck: all image checks pass")
    else:
        reasons.append(f"Framecheck failed: {frame.get('error') or 'unknown error'}")

    # --- final verdict (exactly one of four)
    assessed = [a for a in (qa_assess, frame_assess) if a is not None]
    if assessed:
        if "fail" in assessed:
            level = "fail"                      # hard evidence beats missing data
        elif len(assessed) == 2:
            level = "warn" if "warn" in assessed else "pass"
        else:
            level = "partial"                   # only one tool answered, nothing fatal
    else:
        kinds = {k for k in (qa_kind, frame_kind) if k}
        level = "fail" if "page" in kinds else "partial"

    # --- merged fix-first list
    qa_fixes, _ = _qa_fixes(qa)
    fixes = qa_fixes + (_frame_fixes(frame_eff) if frame_assess is not None else [])

    # Dead article: give the user one concrete action instead of an empty list.
    if level == "fail" and not fixes and "page" in {k for k in (qa_kind, frame_kind) if k}:
        detail = qa.get("error") if qa_kind == "page" else (frame.get("error") or "")
        fixes.append({
            "source": "Blog QA" if qa_kind == "page" else "Framecheck",
            "level": "fail", "title": "Page not reachable",
            "detail": detail or "The article URL did not load.",
            "how": "Open the URL in a browser. Fix the permalink, restore the post, "
                   "or update the link to a live page.",
            "location": url or qa.get("url") or "",
            "scope": "post", "rule": "page_missing", "priority": True,
        })

    fixes.sort(key=lambda f: (
        LEVEL_RANK.get(f["level"], 4),
        0 if f.get("priority") else 1,
        0 if f.get("scope") == "post" else 1,
    ))

    score = qa.get("score") if qa.get("ok") else None
    return {
        "combined": level,
        "label": LABELS[level],
        "reasons": reasons,
        "score": score,
        "fixes": fixes[:20],
        "fix_total": len(fixes),
        "partial": missing,             # tools lost to SERVICE failures (UI banner)
        "coverage": f"{len(assessed)}/2",
        "qa_title": qa.get("title") or "",
        "checked_at": qa.get("checked_at") or "",
    }


# ---------------------------------------------------------------- history store
@contextmanager
def _db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with _db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT NOT NULL,
                title TEXT DEFAULT '',
                verdict TEXT DEFAULT '',
                combined TEXT DEFAULT '',
                score INTEGER,
                coverage TEXT DEFAULT '',
                fix_total INTEGER DEFAULT 0,
                checked_at TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                fresh INTEGER DEFAULT 0,
                ai_review INTEGER DEFAULT 0,
                qa_json TEXT NOT NULL,
                frame_json TEXT NOT NULL,
                merged_json TEXT NOT NULL,
                sheet_synced INTEGER DEFAULT 0,
                sheet_error TEXT DEFAULT ''
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_created ON runs(created_at)")


init_db()


def save_run(url, qa, frame, merged, fresh=False, ai_review=False):
    with _db() as conn:
        cur = conn.execute(
            """INSERT INTO runs
               (url, title, verdict, combined, score, coverage, fix_total,
                checked_at, created_at, fresh, ai_review, qa_json, frame_json, merged_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                url,
                merged.get("qa_title") or "",
                merged.get("label") or "",
                merged.get("combined") or "",
                merged.get("score"),
                merged.get("coverage") or "",
                merged.get("fix_total") or 0,
                merged.get("checked_at") or "",
                datetime.now().isoformat(timespec="seconds"),
                1 if fresh else 0,
                1 if ai_review else 0,
                json.dumps(qa),
                json.dumps(frame),
                json.dumps(merged),
            ),
        )
        return cur.lastrowid


def get_run(run_id):
    with _db() as conn:
        row = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    return dict(row) if row else None


def list_runs(limit=200):
    with _db() as conn:
        rows = conn.execute(
            """SELECT id, url, title, verdict, score, coverage, fix_total,
                      checked_at, created_at, sheet_synced, sheet_error
               FROM runs ORDER BY id DESC LIMIT ?""",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def delete_run(run_id):
    with _db() as conn:
        cur = conn.execute("DELETE FROM runs WHERE id=?", (run_id,))
        return cur.rowcount > 0


def mark_sync(run_id, ok, error=""):
    with _db() as conn:
        cur = conn.execute(
            "UPDATE runs SET sheet_synced=?, sheet_error=? WHERE id=?",
            (1 if ok else 0, error or "", run_id),
        )
        return cur.rowcount > 0


# ---------------------------------------------------------------- sync config
def load_sync_cfg():
    try:
        with open(SYNC_CFG_PATH) as fh:
            cfg = json.load(fh)
        if not isinstance(cfg, dict):
            cfg = {}
    except (OSError, ValueError):
        cfg = {}
    token = str(cfg.get("queue_token") or "").strip()
    if QUEUE_TOKEN_ENV:
        # production: the environment wins, so a redeploy can't rotate the token
        # out from under an already-pasted Apps Script.
        token = QUEUE_TOKEN_ENV
    if not token:
        # pull mode: the sheet authenticates to our queue with this secret
        token = secrets.token_hex(16)
    if cfg.get("queue_token") != token:
        cfg["queue_token"] = token
        try:
            with open(SYNC_CFG_PATH, "w") as fh:
                json.dump(cfg, fh, indent=1)
        except OSError:
            pass
    return {
        "appscript_url": str(cfg.get("appscript_url") or "").strip(),
        "auto_sync": bool(cfg.get("auto_sync")),
        "queue_token": token,
    }


def save_sync_cfg(cfg):
    prev = {}
    try:
        with open(SYNC_CFG_PATH) as fh:
            prev = json.load(fh) or {}
    except (OSError, ValueError):
        prev = {}
    clean = {
        "appscript_url": str(cfg.get("appscript_url") or "").strip(),
        "auto_sync": bool(cfg.get("auto_sync")),
        "queue_token": str(cfg.get("queue_token") or prev.get("queue_token") or "").strip()
                       or secrets.token_hex(16),
    }
    with open(SYNC_CFG_PATH, "w") as fh:
        json.dump(clean, fh, indent=1)
    return clean


# Session signing key. Must be set at import time: Flask opens the request
# session BEFORE before_request handlers run, so setting it lazily would make
# the very first request fail with "the session is unavailable".
app.secret_key = os.environ.get("SECRET_KEY") or load_sync_cfg()["queue_token"]


# ------------------------------------------- checklist area grouping
# The publishing sheet is a per-article "Daily Checklist": each row is a check
# ("Images & alt text", "Links & anchor text", "Page live & accessible", …).
# We bucket our findings into those same areas here, in Python where they can be
# unit-tested, so the Apps Script only has to look a row up by area.

# Blog QA check name (lowercased substring, first match wins) → area(s).
QA_CHECK_AREAS = [
    ("featured image", ("featured",)),
    ("title", ("title",)),
    ("headline", ("title",)),
    ("h1", ("headings",)),
    ("h2", ("headings",)),
    ("heading", ("headings",)),
    ("image quality", ("images", "alt")),
    ("image", ("images",)),
    ("formatting", ("formatting", "content")),
    ("content", ("content",)),
    ("link", ("links",)),
    ("author", ("meta",)),
    ("category", ("meta",)),
    ("tag", ("meta",)),
    ("slug", ("url",)),
    ("url", ("url",)),
    ("meta description", ("seo",)),
    ("meta", ("seo",)),
]

# Fix rule (lowercased substring, first match wins) → area.
FIX_RULE_AREAS = [
    ("page_missing", "reachability"), ("page_error", "reachability"),
    ("unreachable", "reachability"), ("http_error", "reachability"),
    ("alt", "alt"),
    ("featured", "featured"),
    ("img_", "images"), ("image", "images"), ("dimension", "images"),
    ("ratio", "images"), ("16:9", "images"), ("file_size", "images"),
    ("duplicate_image", "images"),
    ("link", "links"), ("internal_links", "links"),
    ("title", "title"),
    ("kw_missing", "seo"), ("meta_description", "seo"), ("meta_title", "seo"),
    ("seo", "seo"),
    ("heading", "headings"), ("skipped_level", "headings"),
    ("vague_heading", "headings"), ("number_unclear", "headings"),
    ("h1", "headings"), ("h2", "headings"), ("h3", "headings"),
    ("tags_missing", "meta"), ("category_missing", "meta"), ("author", "meta"),
    ("slug", "url"),
    ("format", "formatting"), ("spacing", "formatting"), ("html", "formatting"),
    ("paragraph", "formatting"), ("placeholder", "content"),
    ("shortcode", "formatting"), ("nbsp", "formatting"), ("junk", "formatting"),
    ("broken_content", "content"), ("duplicate", "content"),
]

STATUS_LABEL = {"fail": "Fail", "warn": "Needs fix",
                "manual": "Check manually", "pass": "Pass"}
STATUS_RANK = {"": 0, "Pass": 1, "Check manually": 2, "Needs fix": 3, "Fail": 4}

# (title, detail, how) used when an area is flagged but the capped fix list
# carries no entry for it.
AREA_FALLBACK_NOTE = {
    "reachability": ("Page not reachable",
                     "The page did not load for the checker (error status or timeout).",
                     "Open the URL in incognito and confirm it is live and public."),
    "links": ("Link problems reported",
              "Blog QA found broken, redirected or blocked links in this article.",
              "Open the Fix-first list in the QA Hub for each exact link."),
    "images": ("Image dimensions or file size",
               "Framecheck reported images that are not exact 16:9 or are too heavy.",
               "See the Fix-first list for the exact image files."),
    "alt": ("Alt text needs a human eye",
            "Framecheck could not confirm the alt text matches the image without AI review.",
            "Enable 'Framecheck AI visual review', or read each alt text against its image."),
    "featured": ("Featured image issue",
                 "The featured image did not pass the 16:9 / file-size check.",
                 "Re-crop or replace the featured image."),
    "title": ("Title issue", "Blog QA flagged the title / headline.",
              "See the Fix-first list for the exact wording problem."),
    "headings": ("Heading structure issue",
                 "Blog QA flagged the H1/H2/H3 structure or the heading outline.",
                 "See the Fix-first list for the exact heading."),
    "url": ("URL / slug issue", "Blog QA flagged the slug.",
            "See the Fix-first list."),
    "meta": ("Category / tags / author issue",
             "Blog QA flagged author, date, category or tags.",
             "See the Fix-first list."),
    "seo": ("SEO field issue",
            "Blog QA flagged the meta description or keyword placement.",
            "See the Fix-first list."),
    "formatting": ("Formatting issue",
                   "Blog QA flagged formatting or HTML in the content.",
                   "See the Fix-first list."),
    "content": ("Content issue",
                "Blog QA flagged placeholders, duplication or cut-off content.",
                "See the Fix-first list."),
}


def fix_area(fix):
    """Which checklist area does one merged fix belong to?"""
    rule = str(fix.get("rule") or "").lower()
    title = str(fix.get("title") or "").lower()
    detail = str(fix.get("detail") or "").lower()
    for needle, area in FIX_RULE_AREAS:
        if needle in rule:
            return area
    # Framecheck fixes carry no rule — classify from the title text.
    for needle, area in (("featured", "featured"), ("alt", "alt"),
                         ("16:9", "images"), ("image", "images"),
                         ("link", "links"), ("title", "title"),
                         ("heading", "headings")):
        if needle in title:
            return area
    if "link" in detail:
        return "links"
    return "other"


def sync_groups(qa, frame, merged):
    """Bucket the run into checklist areas: coverage, status and top items."""
    groups = {}

    def area(kind):
        return groups.setdefault(kind, {
            "covered": False, "status": "", "fail": 0, "warn": 0,
            "manual": 0, "tip": 0, "items": [],
        })

    def bump(kind, label):
        g = area(kind)
        g["covered"] = True
        if STATUS_RANK.get(label, 0) > STATUS_RANK.get(g["status"], 0):
            g["status"] = label

    # --- what Blog QA actually evaluated
    if isinstance(qa, dict) and qa.get("ok"):
        for chk in qa.get("checks") or []:
            name = str(chk.get("name") or "").lower()
            kinds = next((ks for needle, ks in QA_CHECK_AREAS if needle in name), ())
            if not kinds:
                continue
            label = STATUS_LABEL.get(str(chk.get("status") or "").lower(), "")
            for k in kinds:
                area(k)["covered"] = True
                if label:
                    bump(k, label)

    # --- what Framecheck actually evaluated (per image, not just the summary)
    if isinstance(frame, dict) and not frame.get("error"):
        summ = frame.get("summary") or {}
        imgs = frame.get("images") or []

        def _st(img, key):
            return str((img.get(key) or {}).get("status") or "").lower()

        body = [i for i in imgs if not i.get("is_featured")]
        feats = [i for i in imgs if i.get("is_featured")]
        dims = lambda lst: sum(1 for i in lst if _st(i, "dimensions") == "fail")
        sizes = lambda lst: sum(1 for i in lst if _st(i, "file_size") == "fail")
        no_alt = sum(1 for i in imgs if not str(i.get("alt") or "").strip())
        alt_manual = sum(1 for i in imgs if _st(i, "alt_relevance") == "manual")

        if imgs:
            bump("images", "Pass")
            bump("alt", "Pass")
            if dims(body) or sizes(body):
                bump("images", "Needs fix")
            if no_alt:
                bump("alt", "Needs fix")
            if alt_manual:
                bump("alt", "Check manually")
            if feats:
                bump("featured", "Pass")
                if dims(feats) or sizes(feats):
                    bump("featured", "Needs fix")
        elif summ.get("image_count"):
            # summary-only report (no per-image detail available)
            bump("images", "Pass")
            bump("alt", "Pass")
            if summ.get("dimensions_failed") or summ.get("size_failed"):
                bump("images", "Needs fix")
            if summ.get("missing_alt"):
                bump("alt", "Needs fix")
            if summ.get("manual_visual"):
                bump("alt", "Check manually")
        elif summ.get("image_count") == 0:
            area("images")["covered"] = True
            bump("images", "Check manually")
            area("images")["items"].append({
                "level": "manual", "title": "No editorial images found",
                "detail": "Framecheck saw 0 images on the page. Galleries rendered "
                          "by JavaScript are invisible to it.",
                "how": "Open the page and confirm by eye whether images exist.",
                "location": "", "scope": "",
            })

    # --- reachability is always evaluated (we fetched the page)
    area("reachability")["covered"] = True

    # --- the merged fix list, bucketed
    for fix in (merged or {}).get("fixes") or []:
        kind = fix_area(fix)
        g = area(kind)
        g["covered"] = True
        lvl = str(fix.get("level") or "").lower()
        if lvl in ("fail", "warn", "manual", "tip"):
            g[lvl] = g.get(lvl, 0) + 1
        if lvl in STATUS_LABEL:
            bump(kind, STATUS_LABEL[lvl])
        if len(g["items"]) < 6:
            g["items"].append({
                "level": lvl, "title": fix.get("title") or "",
                "detail": fix.get("detail") or "", "how": fix.get("how") or "",
                "location": fix.get("location") or "",
                "scope": fix.get("scope") or "",
            })

    # An area can be flagged by aggregate data (e.g. Framecheck's per-image
    # statuses) without a matching entry in the capped fix list. Give it a note
    # so the sheet never shows a bare status with no explanation.
    for kind, g in groups.items():
        if g["covered"] and not g["status"]:
            g["status"] = "Pass"
        if g["status"] in ("Fail", "Needs fix", "Check manually") and not g["items"]:
            note = AREA_FALLBACK_NOTE.get(kind)
            if note:
                g["items"].append({
                    "level": "fail" if g["status"] == "Fail" else
                             "warn" if g["status"] == "Needs fix" else "manual",
                    "title": note[0], "detail": note[1], "how": note[2],
                    "location": "", "scope": "",
                })
    return groups


def _sync_payload(row):
    def load(key):
        try:
            return json.loads(row.get(key) or "{}")
        except ValueError:
            return {}

    merged = load("merged_json")
    qa = load("qa_json")
    frame = load("frame_json")
    return {
        "run_id": row.get("id"),
        "url": row.get("url") or "",
        "title": row.get("title") or "",
        "verdict": row.get("verdict") or "",
        "score": row.get("score"),
        "coverage": row.get("coverage") or "",
        "checked_at": row.get("checked_at") or "",
        "reasons": merged.get("reasons") or [],
        "fixes": merged.get("fixes") or [],
        "fix_total": row.get("fix_total") or 0,
        # per-checklist-area breakdown for the Daily Checklist sheet
        "groups": sync_groups(qa, frame, merged),
    }


def push_to_sheet(cfg, payload):
    """POST the run payload to the deployed Apps Script web app."""
    url = (cfg.get("appscript_url") or "").strip()
    if not url:
        raise RuntimeError("No Apps Script URL configured.")
    if not url.startswith("https://"):
        raise RuntimeError("Apps Script URL must be https://")
    r = requests.post(url, json=payload, timeout=45)
    try:
        data = r.json()
    except ValueError:
        data = None
    if isinstance(data, dict) and data.get("ok"):
        return data
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(str(data["error"]))
    raise RuntimeError(f"Sync failed (HTTP {r.status_code}). Check the web-app deployment.")


def sync_run(run_id):
    row = get_run(run_id)
    if not row:
        raise RuntimeError("Run not found.")
    cfg = load_sync_cfg()
    try:
        info = push_to_sheet(cfg, _sync_payload(row))
        mark_sync(run_id, True, "")
        return info
    except Exception as exc:
        mark_sync(run_id, False, str(exc))
        raise


# ------------------------------------------------------------------- front door
def _ensure_secret_key():
    """Session signing key: env wins, else the (persisted) sync token."""
    if not app.secret_key:
        app.secret_key = os.environ.get("SECRET_KEY") or load_sync_cfg()["queue_token"]
    return app.secret_key


# Reachable without a browser session: the health check, the login form itself,
# and the two sheet-sync endpoints — the Apps Script authenticates with its
# queue token, not a cookie.
OPEN_PATHS = frozenset({"/login", "/logout", "/health", "/favicon.ico",
                        "/api/sync-queue", "/api/sync-ack"})


@app.before_request
def _require_team_password():
    _ensure_secret_key()
    if request.path in OPEN_PATHS or request.path.startswith("/static/"):
        return None
    if session.get("authed"):
        return None
    if request.path.startswith("/api/") or request.path.endswith(".gs"):
        return jsonify({"error": "Login required.", "login_url": "/login"}), 401
    return render_template("login.html", error=None)


@app.route("/login", methods=["GET", "POST"])
def login():
    _ensure_secret_key()
    if request.method == "GET":
        if session.get("authed"):
            return redirect("/")
        return render_template("login.html", error=None)
    if request.is_json:
        given = str((request.get_json(silent=True) or {}).get("password") or "")
    else:
        given = str(request.form.get("password") or "")
    if hmac.compare_digest(given, TEAM_PASSWORD):
        session.clear()
        session["authed"] = True
        session.permanent = True
        return jsonify({"ok": True}) if request.is_json else redirect("/")
    if request.is_json:
        return jsonify({"error": "Wrong password."}), 401
    return render_template("login.html", error="Wrong password — try again."), 401


@app.route("/logout")
def logout():
    session.clear()
    return redirect("/login")


# ---------------------------------------------------------------- routes
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/run", methods=["POST"])
def run_one():
    body = request.get_json(silent=True) or {}
    url = (body.get("url") or "").strip()
    if not url:
        return jsonify({"error": "URL is required."}), 400
    if not re.match(r"^https?://", url):
        url = "https://" + url
    fresh = bool(body.get("fresh"))
    ai_review = bool(body.get("ai_review"))

    with ThreadPoolExecutor(max_workers=2) as pool:
        qa_fut = pool.submit(qa_client.check, url, fresh)
        fc_fut = pool.submit(frame_audit, url, ai_review)
        qa = qa_fut.result()
        frame = fc_fut.result()

    merged = combine(qa, frame, url=url)
    run_id = save_run(url, qa, frame, merged, fresh=fresh, ai_review=ai_review)

    # optional auto-sync (only when configured and enabled)
    sync_info = {"attempted": False}
    cfg = load_sync_cfg()
    if cfg["appscript_url"] and cfg["auto_sync"]:
        try:
            sync_run(run_id)
            sync_info = {"attempted": True, "ok": True}
        except Exception as exc:
            sync_info = {"attempted": True, "ok": False, "error": str(exc)}

    return jsonify({"url": url, "qa": qa, "frame": frame, "merged": merged,
                    "run_id": run_id, "sync": sync_info})


@app.route("/api/sheet-urls", methods=["POST"])
def sheet_urls():
    """Extract article URLs from a Google Sheet (must be link-readable)."""
    body = request.get_json(silent=True) or {}
    sheet_url = (body.get("sheet_url") or "").strip()
    gid = body.get("gid")
    if not sheet_url:
        return jsonify({"error": "Sheet URL is required."}), 400

    m = re.search(r"/spreadsheets/d/([a-zA-Z0-9_-]+)", sheet_url)
    csv_url = sheet_url
    if m:
        sheet_id = m.group(1)
        if gid is None:
            g = re.search(r"[#&?]gid=(\d+)", sheet_url)
            gid = g.group(1) if g else "0"
        csv_url = (
            f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv&gid={gid}"
        )

    try:
        r = requests.get(csv_url, timeout=(CONNECT_TIMEOUT, 60), allow_redirects=True)
    except requests.RequestException as exc:
        return jsonify({"error": f"Could not reach the sheet ({exc.__class__.__name__})."}), 502

    final = r.url or ""
    if r.status_code != 200 or "accounts.google.com" in final:
        return jsonify({
            "error": "Could not read the sheet. Set File → Share → \"Anyone with the link\" "
                     "(Viewer), or use File → Share → Publish to web → CSV, then retry."
        }), 402
    content_type = r.headers.get("Content-Type", "")
    if "html" in content_type and "signin" in r.text[:2000].lower():
        return jsonify({"error": "The sheet requires sign-in. Make it link-readable and retry."}), 402

    urls, seen = [], set()
    try:
        rows = csv.reader(io.StringIO(r.text))
        for row in rows:
            for cell in row:
                for u in re.findall(r"https?://[^\s,\"'<>]+", cell or ""):
                    u = u.rstrip(").,;'\"")
                    if u not in seen:
                        seen.add(u)
                        urls.append(u)
    except csv.Error:
        return jsonify({"error": "The sheet could not be parsed as CSV."}), 422

    return jsonify({"urls": urls, "count": len(urls)})


@app.route("/health")
def health():
    return jsonify({"ok": True})


# ---------------------------------------------------------------- history API
@app.route("/api/history")
def history_list():
    return jsonify({"items": list_runs()})


@app.route("/api/history/<int:run_id>")
def history_get(run_id):
    row = get_run(run_id)
    if not row:
        return jsonify({"error": "Run not found."}), 404
    try:
        qa = json.loads(row["qa_json"])
        frame = json.loads(row["frame_json"])
        merged = json.loads(row["merged_json"])
    except ValueError:
        return jsonify({"error": "Stored run is corrupt."}), 500
    return jsonify({
        "run_id": row["id"], "url": row["url"], "qa": qa, "frame": frame,
        "merged": merged, "created_at": row["created_at"],
        "sheet_synced": bool(row["sheet_synced"]), "sheet_error": row["sheet_error"] or "",
    })


@app.route("/api/history/<int:run_id>", methods=["DELETE"])
def history_delete(run_id):
    if not delete_run(run_id):
        return jsonify({"error": "Run not found."}), 404
    return jsonify({"ok": True})


@app.route("/api/history", methods=["DELETE"])
def history_clear():
    with _db() as conn:
        n = conn.execute("DELETE FROM runs").rowcount
    return jsonify({"ok": True, "deleted": n})


# ------------------------------------------------- native-style full reports
def _st_pair(value):
    """Normalise a Framecheck sub-result (dict or bare string) to (status, note)."""
    if isinstance(value, dict):
        return str(value.get("status") or ""), str(value.get("note") or "")
    return str(value or ""), ""


def _issues_of(check):
    """Blog QA sends `issues`/`site_issues` as lists OR as plain counts."""
    out = []
    for key in ("issues", "site_issues"):
        val = check.get(key)
        if isinstance(val, list):
            out.extend(x for x in val if isinstance(x, dict))
    return out


def _markdown_report(row, qa, frame, merged):
    """The merged report as Markdown — same content the two tools showed."""
    def cell(text):
        return str(text or "").replace("|", "/").replace("\n", " ").strip()

    out = ["# %s" % (merged.get("qa_title") or frame.get("article_title") or row["url"]), "",
           "<%s>" % row["url"], "",
           "**Verdict:** %s · **QA score:** %s · **Coverage:** %s · **Fixes:** %s · **Checked:** %s (run #%s)"
           % (merged.get("label") or "—",
              merged.get("score") if merged.get("score") is not None else "—",
              merged.get("coverage") or "—", merged.get("fix_total") or 0,
              row["checked_at"] or row["created_at"], row["id"])]
    if merged.get("reasons"):
        out += ["", "## Why this verdict"] + ["- %s" % r for r in merged["reasons"]]

    out += ["", "## Fix-first list (%d)" % (merged.get("fix_total") or 0)]
    if merged.get("fixes"):
        for i, f in enumerate(merged["fixes"], 1):
            out.append("%d. **[%s]** %s — %s" % (
                i, str(f.get("level", "")).upper(), f.get("title", ""), f.get("source", "")))
            if f.get("location"):
                out.append("   - where: `%s`" % f["location"])
            if f.get("detail"):
                out.append("   - detail: %s" % f["detail"])
            if f.get("how"):
                out.append("   - fix: %s" % f["how"])
    else:
        out.append("Nothing to fix — both tools are happy.")

    out += ["", "## Blog QA Checker — %s" % (qa.get("verdict") if qa.get("ok") else "unavailable")]
    if qa.get("ok"):
        for c in qa.get("checks") or []:
            out += ["", "### %s. %s — %s" % (c.get("num", ""), c.get("name", ""), c.get("status", ""))]
            if c.get("summary"):
                out.append(cell(c.get("summary")))
            for it in _issues_of(c):
                out.append("- [%s] %s" % (it.get("level", ""), cell(it.get("msg"))))
                if it.get("how"):
                    out.append("  - → %s" % cell(it.get("how")))
    else:
        out.append(qa.get("error") or "Blog QA Checker did not respond for this run.")

    out += ["", "## Framecheck / audit — combined image audit"]
    if frame.get("error"):
        out.append(frame["error"])
    else:
        s = frame.get("summary") or {}
        out.append("images in scope: %s · 16:9 fails: %s · over 2 MB: %s · missing alt: %s · AI reviewed: %s"
                   % (s.get("image_count", 0), s.get("dimensions_failed", 0),
                      s.get("size_failed", 0), s.get("missing_alt", 0),
                      frame.get("ai_reviewed") or s.get("manual_visual", 0)))
        out += ["",
                "| # | Image and published heading | Heading–image relevance | Exact published alt text "
                "| Alt text–image relevance | Placement / structure | Dimensions / 16:9 | File size / 2 MB limit |",
                "|---|---|---|---|---|---|---|---|"]
        for im in frame.get("images") or []:
            hr, ar = _st_pair(im.get("heading_relevance")), _st_pair(im.get("alt_relevance"))
            dm, fs = _st_pair(im.get("dimensions")), _st_pair(im.get("file_size"))
            pl = _st_pair(im.get("placement"))
            nat, webp = im.get("native") or {}, im.get("webp") or {}
            dims = []
            if nat.get("width"):
                dims.append("N %s×%s %s" % (nat.get("width"), nat.get("height"), nat.get("format") or ""))
            if webp.get("width"):
                dims.append("W %s×%s WEBP" % (webp.get("width"), webp.get("height")))
            out.append("| %s | %s | %s | %s | %s | %s | %s | %s |" % (
                im.get("ordinal", ""), cell(im.get("heading")),
                hr[0] or "manual", cell(im.get("alt")) or "MISSING",
                ar[0] or "manual", pl[0] or "n/a",
                " / ".join(dims) or "—", fs[0] or "n/a"))
        if frame.get("scope_note"):
            out += ["", cell(frame.get("scope_note"))]
        out += ["", "Technical checks use the live bytes returned by the public source URL. "
                     "AI results are advisory and should be confirmed by an editor."]
    return "\n".join(out) + "\n"


@app.route("/report/<int:run_id>")
def report_page(run_id):
    """Printable, native-style full report (the page behind Print / Save PDF)."""
    row = get_run(run_id)
    if not row:
        return jsonify({"error": "Run not found."}), 404
    try:
        qa = json.loads(row["qa_json"])
        frame = json.loads(row["frame_json"])
        merged = json.loads(row["merged_json"])
    except ValueError:
        return jsonify({"error": "Stored run is corrupt."}), 500
    return render_template("report.html", run=row, qa=qa, frame=frame,
                           merged=merged, st=_st_pair, issues_of=_issues_of)


@app.route("/api/history/<int:run_id>.md")
def history_markdown(run_id):
    row = get_run(run_id)
    if not row:
        return jsonify({"error": "Run not found."}), 404
    try:
        qa = json.loads(row["qa_json"])
        frame = json.loads(row["frame_json"])
        merged = json.loads(row["merged_json"])
    except ValueError:
        return jsonify({"error": "Stored run is corrupt."}), 500
    md = _markdown_report(row, qa, frame, merged)
    return Response(md, mimetype="text/markdown; charset=utf-8",
                    headers={"Content-Disposition":
                             'attachment; filename="qa-report-%d.md"' % run_id})


# ---------------------------------------------------------------- CSV export
def _csv_response(rows, filename):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerows(rows)
    return Response(
        "\ufeff" + buf.getvalue(),   # BOM so Excel reads UTF-8
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.route("/api/export.csv")
def export_csv():
    mode = request.args.get("mode", "runs")   # runs | fixes
    one = (request.args.get("run_id") or "").strip()
    if one.isdigit():
        row = get_run(int(one))
        runs = [row] if row else []
    else:
        runs = list_runs(limit=10000)
    if mode == "fixes":
        rows = [[
            "Run ID", "Checked at (UTC-ish)", "URL", "Title", "Verdict",
            "Severity", "Source", "Scope", "Issue", "Exact location",
            "Detail", "Suggested fix",
        ]]
        for r in runs:
            full = get_run(r["id"])
            try:
                merged = json.loads(full["merged_json"]) if full else {}
            except ValueError:
                merged = {}
            for f in merged.get("fixes") or []:
                rows.append([
                    r["id"], r["checked_at"], r["url"], r["title"], r["verdict"],
                    f.get("level", ""), f.get("source", ""), f.get("scope", ""),
                    f.get("title", ""), f.get("location", ""),
                    f.get("detail", ""), f.get("how", ""),
                ])
        return _csv_response(rows, "qa-fixes.csv")

    rows = [[
        "Run ID", "Checked at", "Created at", "URL", "Title", "Verdict",
        "QA score", "Coverage", "Fix count", "Issues (reasons)",
        "Top fix", "Synced to sheet",
    ]]
    for r in runs:
        full = get_run(r["id"])
        try:
            merged = json.loads(full["merged_json"]) if full else {}
        except ValueError:
            merged = {}
        reasons = " | ".join(merged.get("reasons") or [])
        fixes = merged.get("fixes") or []
        top = "; ".join(
            f"[{f.get('level')}] {f.get('title')} @ {f.get('location')}"
            for f in fixes[:3]
        )
        rows.append([
            r["id"], r["checked_at"], r["created_at"], r["url"], r["title"],
            r["verdict"], r["score"] if r["score"] is not None else "",
            r["coverage"], r["fix_total"], reasons, top,
            "yes" if r["sheet_synced"] else "no",
        ])
    return _csv_response(rows, "qa-runs.csv")


# ---------------------------------------------------------------- sheet sync API
@app.route("/api/sync-config", methods=["GET"])
def sync_cfg_get():
    return jsonify(load_sync_cfg())


@app.route("/api/sync-config", methods=["POST"])
def sync_cfg_set():
    body = request.get_json(silent=True) or {}
    url = str(body.get("appscript_url") or "").strip()
    if url and not url.startswith("https://script.google.com") and not url.startswith("https://script.googleusercontent.com"):
        return jsonify({"error": "That doesn't look like an Apps Script web-app URL "
                                 "(should start with https://script.google.com/...)."}), 400
    cfg = save_sync_cfg({"appscript_url": url, "auto_sync": body.get("auto_sync")})
    return jsonify(cfg)


# ------------------------------------------------- pull mode (Workspace-safe)
# brightrays.com blocks anonymous Apps Script web apps, so the hub cannot push.
# Instead the sheet (running as its owner, inside the domain) pulls pending
# runs from this queue and acknowledges them. The token is the only auth.

def _token_ok(tok):
    cfg = load_sync_cfg()
    return bool(tok) and hmac.compare_digest(str(tok), cfg["queue_token"])


@app.route("/api/sync-queue")
def sync_queue():
    if not _token_ok(request.args.get("token")):
        return jsonify({"error": "Bad or missing token."}), 403
    pending = [r["id"] for r in list_runs(limit=500) if not r["sheet_synced"]][:25]
    # full rows: the payload needs the raw API reports to rebuild the groups
    items = []
    for rid in pending:
        row = get_run(rid)
        if row:
            items.append(_sync_payload(row))
    return jsonify({"count": len(items), "items": items})


@app.route("/api/sync-ack", methods=["POST"])
def sync_ack():
    body = request.get_json(silent=True) or {}
    if not _token_ok(body.get("token")):
        return jsonify({"error": "Bad or missing token."}), 403
    acked, failed = 0, []
    for rid in body.get("ids") or []:
        try:
            if mark_sync(int(rid), True, ""):
                acked += 1
            else:
                failed.append({"run_id": rid, "error": "unknown run id"})
        except Exception as exc:                      # noqa: BLE001
            failed.append({"run_id": rid, "error": str(exc)})
    return jsonify({"acked": acked, "failed": failed})


@app.route("/api/sync/<int:run_id>", methods=["POST"])
def sync_one(run_id):
    try:
        info = sync_run(run_id)
        return jsonify({"ok": True, "result": info})
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"Sync failed: {exc}"}), 502


@app.route("/api/sync", methods=["POST"])
def sync_batch():
    """Sync all unsynced runs (or explicit ids in body.run_ids)."""
    body = request.get_json(silent=True) or {}
    ids = body.get("run_ids")
    if not isinstance(ids, list):
        ids = [r["id"] for r in list_runs(limit=10000) if not r["sheet_synced"]]
    synced, skipped, errors, results = 0, 0, [], []
    for rid in ids:
        try:
            info = sync_run(int(rid)) or {}
            synced += 1
            if info.get("skipped_reason"):
                skipped += 1
            results.append({
                "run_id": rid,
                "rows_filled": info.get("rows_filled"),
                "layout": info.get("layout") or "",
                "skipped_reason": info.get("skipped_reason") or "",
            })
        except Exception as exc:
            errors.append({"run_id": rid, "error": str(exc)})
    return jsonify({"synced": synced, "skipped": skipped,
                    "errors": errors, "results": results})


# ------------------------------------------------- zero-setup checklist export
RENDER_CHECKLIST = os.path.join(BASE_DIR, "render_checklist.js")


def _flatten_cell(value):
    """Make a cell safe for tab-separated pasting (no tabs, no newlines)."""
    text = "" if value is None else str(value)
    return text.replace("\t", " ").replace("\r", "").replace("\n", "  |  ").strip()


def _rectangular(grid):
    """Pad every row to the widest one.

    The Apps Script only writes cells that have something to say, so a quiet row
    comes back short — pasting that would drop the QA Status / QA Notes columns.
    """
    if not grid:
        return grid
    width = max(len(row) for row in grid)
    return [list(row) + [""] * (width - len(row)) for row in grid]


def _render_checklist(payload):
    """Fill the client's Daily Checklist grid with a payload.

    Delegates to render_checklist.js, which loads the real Apps Script into the
    Node mock — so the exported grid is exactly what a sheet sync would write.
    """
    proc = subprocess.run(
        ["node", RENDER_CHECKLIST],
        input=json.dumps(payload), capture_output=True, text=True,
        timeout=120, cwd=BASE_DIR,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "renderer failed").strip()
        raise RuntimeError(detail[:400])
    data = json.loads(proc.stdout)
    if data.get("error"):
        raise RuntimeError(str(data["error"])[:400])
    data["grid"] = _rectangular(data.get("grid") or [])
    data["log"] = _rectangular(data.get("log") or [])
    return data


def _checklist_payload():
    """Payload for ?run_id=N, or the newest run when run_id is absent."""
    raw = (request.args.get("run_id") or "").strip()
    if raw:
        try:
            run_id = int(raw)
        except ValueError:
            raise LookupError("run_id must be a number.")
        row = get_run(run_id)
        if not row:
            raise LookupError("Run %d not found." % run_id)
    else:
        runs = list_runs(limit=1)
        if not runs:
            raise LookupError("No runs yet — check an article first.")
        row = get_run(runs[0]["id"])
    return _sync_payload(row)


def _checklist_filename(payload, ext):
    host = (urlsplit(payload.get("url") or "").netloc or "article").replace("www.", "")
    slug = re.sub(r"[^a-z0-9]+", "-", (payload.get("title") or "").lower()).strip("-")[:40]
    return "daily-checklist-%s-%s.%s" % (host, slug or "qa", ext)


@app.route("/api/checklist.tsv")
def checklist_tsv():
    """The completed checklist as tab-separated text: copy it, then Ctrl/Cmd+V
    straight into Google Sheets — the cells line up with the real sheet."""
    try:
        payload = _checklist_payload()
        data = _render_checklist(payload)
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except Exception as exc:                       # noqa: BLE001 - surfaced in UI
        return jsonify({"error": "Could not build the checklist: %s" % exc}), 500
    body = "\n".join("\t".join(_flatten_cell(c) for c in row) for row in data["grid"])
    resp = Response(body + "\n", mimetype="text/tab-separated-values")
    if request.args.get("download"):
        resp.headers["Content-Disposition"] = 'attachment; filename="%s"' % _checklist_filename(payload, "tsv")
    resp.headers["X-Checklist-Rows-Filled"] = str(data.get("filled", 0))
    resp.headers["X-Checklist-Rows-Blank"] = str(data.get("blank", 0))
    return resp


@app.route("/api/checklist.csv")
def checklist_csv():
    """Same completed checklist as CSV (stdlib only, always available)."""
    try:
        payload = _checklist_payload()
        data = _render_checklist(payload)
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except Exception as exc:                       # noqa: BLE001
        return jsonify({"error": "Could not build the checklist: %s" % exc}), 500
    return _csv_response(data["grid"], _checklist_filename(payload, "csv"))


@app.route("/api/checklist.xlsx")
def checklist_xlsx():
    """The completed checklist as a formatted .xlsx: Daily Checklist + QA Log."""
    try:
        payload = _checklist_payload()
        data = _render_checklist(payload)
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except Exception as exc:                       # noqa: BLE001
        return jsonify({"error": "Could not build the checklist: %s" % exc}), 500
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
    except ImportError:
        return jsonify({"error": "Excel export needs openpyxl on the hub — use the "
                                 "Copy-checklist button or /api/checklist.csv instead."}), 501

    grid = data["grid"]
    wb = Workbook()
    ws = wb.active
    ws.title = "Daily Checklist"
    head_fill = PatternFill("solid", fgColor="1F3B57")
    head_font = Font(bold=True, color="FFFFFF")
    qa_fill = PatternFill("solid", fgColor="FFF6D8")
    status_col = data.get("status_col", -1) + 1     # 1-based
    notes_col = data.get("notes_col", -1) + 1

    for r_i, row in enumerate(grid, start=1):
        for c_i, value in enumerate(row, start=1):
            text = "" if value is None else str(value)
            cell = ws.cell(row=r_i, column=c_i, value=text or None)
            cell.alignment = Alignment(vertical="top", wrap_text=(c_i >= 3))
            if r_i == 4:
                cell.fill, cell.font = head_fill, head_font
            elif r_i >= 5 and c_i in (status_col, notes_col):
                cell.fill = qa_fill

    widths = {1: 22, 2: 30, 3: 44, 4: 12, 5: 34, 6: 16, 7: 96}
    for col, width in widths.items():
        ws.column_dimensions[get_column_letter(col)].width = width
    ws.freeze_panes = "A5"
    ws.row_dimensions[1].height = 24
    ws.cell(row=1, column=1).font = Font(bold=True, size=13)

    log_rows = data.get("log") or []
    if log_rows:
        ws2 = wb.create_sheet("QA Log")
        for r_i, row in enumerate(log_rows, start=1):
            for c_i, value in enumerate(row, start=1):
                cell = ws2.cell(row=r_i, column=c_i, value=str(value) if value not in (None, "") else None)
                cell.alignment = Alignment(vertical="top", wrap_text=(r_i > 1 and c_i == 3))
                if r_i == 1:
                    cell.fill, cell.font = head_fill, head_font
        for col, width in {1: 20, 2: 52, 3: 40, 4: 14, 5: 8, 6: 10,
                           7: 46, 8: 60, 9: 10, 10: 16}.items():
            ws2.column_dimensions[get_column_letter(col)].width = width
        ws2.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    return Response(
        buf.getvalue(),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="%s"' % _checklist_filename(payload, "xlsx")},
    )


@app.route("/api/appscript.gs")
def appscript_source():
    """Serve the Apps Script source so the UI can offer copy-to-clipboard."""
    try:
        with open(APPSCRIPT_PATH) as fh:
            return Response(fh.read(), mimetype="text/plain")
    except OSError:
        return jsonify({"error": "Script file not found on server."}), 404


def _public_origin():
    """Best guess at the URL the user's browser uses to reach this hub."""
    xf_host = (request.headers.get("X-Forwarded-Host") or "").split(",")[0].strip()
    if xf_host:
        xf_proto = (request.headers.get("X-Forwarded-Proto") or "https").split(",")[0].strip()
        return "%s://%s" % (xf_proto or "https", xf_host)
    return request.host_url.rstrip("/")


@app.route("/api/appscript-ready.gs")
def appscript_ready_source():
    """Serve the Apps Script with HUB_URL and HUB_TOKEN already filled in, so
    the whole setup is one paste instead of two."""
    try:
        with open(APPSCRIPT_PATH) as fh:
            src = fh.read()
    except OSError:
        return jsonify({"error": "Script file not found on server."}), 404
    token = str(load_sync_cfg().get("queue_token") or "")
    if token:
        src = re.sub(r"var HUB_URL = '[^']*';",
                     "var HUB_URL = '%s';" % _public_origin().replace("\\", "\\\\"), src, count=1)
        src = re.sub(r"var HUB_TOKEN = '[^']*';",
                     "var HUB_TOKEN = '%s';" % token, src, count=1)
    return Response(src, mimetype="text/plain")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 7878)))
