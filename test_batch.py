"""Batch test: run N real URLs through the hub's /api/run (as the UI does),
verify each result's shape, verdict vocabulary, and fix-list completeness.
"""
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import requests

HUB = "http://127.0.0.1:7878"
_SESSION = None


def session():
    """The hub has a team-password front door — log in once, reuse the cookie."""
    global _SESSION
    if _SESSION is None:
        s = requests.Session()
        r = s.post(f"{HUB}/login", json={"password": os.environ.get("TEAM_PASSWORD", "team")},
                   timeout=30)
        if r.status_code != 200:
            raise SystemExit(f"Login to {HUB} failed (HTTP {r.status_code}) — is the hub running?")
        _SESSION = s
    return _SESSION
URLS = [
    "https://www.wpbeginner.com/beginners-guide/how-to-bypass-wordpress-login/",
    "https://holisticmoms.org/baby-shower-messages/",
    "https://www.beerkulture.com/california-wine-regions/",
    "https://kinsta.com/blog/ai-operations/",
    "https://www.wpbeginner.com/beginners-guide/guide-to-wordpress-conversion-rate-optimization/",
    "https://example.com/this-page-does-not-exist-404-test",   # must be Not Ready (page error)
]

VALID_LABELS = {"Ready", "Needs Fixes", "Not Ready", "Partial"}


def run_one(url):
    t0 = time.time()
    try:
        r = session().post(f"{HUB}/api/run", json={"url": url}, timeout=360)
        data = r.json()
        data["_http"] = r.status_code
    except Exception as e:
        data = {"url": url, "_http": 0, "_err": str(e)}
    data["_secs"] = round(time.time() - t0, 1)
    return data


def check(data):
    url = data.get("url", "?")
    problems = []
    if data.get("_http") != 200:
        problems.append(f"HTTP {data.get('_http')} {data.get('_err','')}")
        return url, problems, data
    m = data.get("merged", {})
    if m.get("label") not in VALID_LABELS:
        problems.append(f"bad label {m.get('label')!r}")
    if not m.get("reasons"):
        problems.append("no reasons")
    if m.get("label") != "Partial" and not m.get("fixes") and m.get("label") != "Ready":
        problems.append("issues verdict but empty fix list")
    if m.get("label") == "Ready" and m.get("fixes"):
        problems.append("Ready but has fixes")
    for f in m.get("fixes", []):
        if not f.get("location"):
            problems.append(f"fix without location: {f.get('title')}")
        if f.get("level") not in ("fail", "warn", "manual", "tip"):
            problems.append(f"bad level {f.get('level')}")
    # both tools must have been attempted
    if "qa" not in data or "frame" not in data:
        problems.append("missing tool payload")
    return url, problems, data


def main():
    print(f"Running {len(URLS)} URLs through {HUB}/api/run …")
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(run_one, URLS))

    all_ok = True
    saved = []
    for data in results:
        url, problems, data = check(data)
        m = data.get("merged", {})
        cov = m.get("coverage", "?")
        nfix = m.get("fix_total", 0)
        status = "OK " if not problems else "BAD"
        if problems:
            all_ok = False
        print(f"[{status}] {data['_secs']:>5}s  cov={cov}  {m.get('label','?'):<12} "
              f"score={m.get('score')} fixes={nfix}  {url}")
        for p in problems:
            print(f"        ! {p}")
        saved.append(data)

    with open("/tmp/batch_results.json", "w") as fh:
        json.dump(saved, fh, indent=1)
    print("\nSaved /tmp/batch_results.json")
    print("BATCH:", "ALL OK" if all_ok else "PROBLEMS FOUND")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
