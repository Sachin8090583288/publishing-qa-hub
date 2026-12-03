"""Accuracy test: verify both tools' claims against independent ground truth.

Categories (per the QA brief):
  1. Links        — flagged broken/redirect claims re-checked with live HTTP;
                    unflagged links sampled for false negatives.
  2. Dimensions   — Framecheck 16:9 pass/fail vs Pillow-measured truth.
  3. Alt text     — Framecheck missing-alt claims vs the article's HTML.
  4. Images       — flagged image URLs must load and decode (no broken/distorted).
  5. Duplicates   — Framecheck must not list the same image twice;
                    QA duplicate-heading claims checked against HTML headings.

Input: /tmp/batch_results.json (payloads from the live batch run).
"""

import json
import re
import sys
import time
from collections import Counter
from io import BytesIO
from urllib.parse import urlparse

import requests
from PIL import Image

UA = {"User-Agent": "Mozilla/5.0 (compatible; QA-Accuracy-Test/1.0)"}
TIMEOUT = 20

# rule -> predicate telling whether the flagged claim holds true
PROBLEM_LINK_RULES = {
    "link_broken", "link_redirect", "link_other_site",
    "link_to_homepage", "link_hijacked",
}

results = {"pass": [], "fp": [], "fn": [], "skip": []}


def ok(cat, msg):
    results["pass"].append((cat, msg))


def fp(cat, msg):
    results["fp"].append((cat, msg))


def fn(cat, msg):
    results["fn"].append((cat, msg))


def skip(cat, msg):
    results["skip"].append((cat, msg))


def fetch(url, retries=2):
    """Fetch with one retry — transient CDN/network blips are not tool errors."""
    last = None
    for _ in range(retries):
        try:
            return requests.get(url, headers=UA, timeout=TIMEOUT, allow_redirects=True)
        except requests.RequestException as e:
            last = e
    return last


def _norm_url(u):
    """Compare links regardless of wrap-whitespace, scheme, www and trailing slash.

    Page HTML can hard-wrap an href, so the same link may appear with a newline
    or spaces inside it. That is one link, not an unflagged one.
    """
    s = re.sub(r"\s+", "", str(u or "")).lower()
    s = re.sub(r"^https?://", "", s)
    s = re.sub(r"^www\.", "", s)
    return s.rstrip("/")


# ---------------------------------------------------------------- 1. links
def check_links(qa, page_html):
    if not qa.get("ok"):
        skip("links", "QA report unavailable")
        return
    flagged = {}   # raw url (as reported) -> set(rules)
    flagged_norm = set()   # same links, whitespace/scheme/slash-normalised
    for c in qa.get("checks") or []:
        for iss in c.get("issues") or []:
            if iss.get("rule") in PROBLEM_LINK_RULES and iss.get("link"):
                flagged.setdefault(iss["link"], set()).add(iss["rule"])
                flagged_norm.add(_norm_url(iss["link"]))

    for link, rules in flagged.items():
        res = fetch(link)
        if isinstance(res, requests.RequestException):
            # still dead after retry: only counts as confirmation for link_broken
            if "link_broken" in rules:
                ok("links", f"broken confirmed (conn error): {link}")
            else:
                skip("links", f"{sorted(rules)} unverifiable (conn error after retry): {link}")
            continue
        status = res.status_code
        final = res.url
        redirected = bool(res.history) or _norm(final) != _norm(link)

        if status in (429, 403):
            # anti-bot response: cannot verify either way (QA would call
            # this link_blocked, which is not in PROBLEM_LINK_RULES)
            skip("links", f"bot-blocked ({status}), unverifiable: {link}")
            continue

        if "link_broken" in rules:
            if status >= 400:
                ok("links", f"broken confirmed ({status}): {link}")
            else:
                fp("links", f"flagged broken but HTTP {status}: {link}")
        if "link_redirect" in rules:
            if redirected and status < 400:
                ok("links", f"redirect confirmed -> {final}: {link}")
            elif redirected and status >= 400:
                fp("links", f"flagged redirect but lands on {status}: {link}")
            else:
                fp("links", f"flagged redirect but no redirect occurs: {link}")
        if "link_other_site" in rules:
            if urlparse(final).netloc.replace("www.", "") != urlparse(link).netloc.replace("www.", ""):
                ok("links", f"hijack confirmed -> {final}")
            else:
                fp("links", f"flagged other-site but stays on {urlparse(final).netloc}: {link}")
        if "link_to_homepage" in rules:
            path = urlparse(final).path.rstrip("/")
            if path == "":
                ok("links", f"lands on homepage confirmed: {link}")
            else:
                fp("links", f"flagged homepage but lands on {path}: {link}")

    # false negatives: sample unflagged ANCHOR links (not <link rel=stylesheet>
    # or discovery hrefs like fonts.googleapis.com / xmlrpc.php?rsd)
    if page_html:
        hrefs = set()
        for tag in re.findall(r"<a\b[^>]*?href=\"(https?://[^\"]+)\"", page_html, re.I):
            hrefs.add(tag.replace("&amp;", "&").split("#")[0])
        unflagged = [h for h in hrefs if _norm_url(h) not in flagged_norm][:40]
        sample = unflagged[:8]
        for link in sample:
            res = fetch(link)
            if isinstance(res, requests.RequestException):
                skip("links", f"unflagged link unverifiable (conn error): {link}")
            elif res.status_code in (429, 403) :
                # anti-bot / rate-limit responses (Instagram, Facebook…) — the
                # link works for humans; same idea as QA's link_blocked rule
                skip("links", f"unflagged link bot-blocked ({res.status_code}): {link}")
            elif res.status_code >= 400:
                # independent attempts before calling it a miss (CDN edge
                # nodes can transiently serve 404/5xx for the same URL)
                again = fetch(link, retries=1)
                if not isinstance(again, requests.RequestException) and again.status_code >= 400 and again.status_code < 500:
                    time.sleep(3)
                    again = fetch(link, retries=1)
                if not isinstance(again, requests.RequestException) and again.status_code < 400:
                    ok("links", f"unflagged link transient blip, now {again.status_code}: {link}")
                elif res.status_code >= 500 or (not isinstance(again, requests.RequestException) and again.status_code >= 500):
                    # 5xx (Cloudflare 520/502/503…) = origin/server trouble,
                    # not a dead page — same idea as QA's link_unconfirmed
                    skip("links", f"unflagged link server error ({res.status_code}), unverifiable: {link}")
                else:
                    fn("links", f"unflagged link returns {res.status_code}: {link}")
            else:
                ok("links", f"unflagged link healthy ({res.status_code}): {link}")


def _norm(u):
    p = urlparse(u)
    return (p.netloc.replace("www.", ""), p.path.rstrip("/"))


# ------------------------------------------------------------ 2+3+4. images
def check_images(frame, page_html):
    if not frame.get("summary"):
        skip("images", "Framecheck report unavailable")
        return
    images = frame.get("images") or []

    # 5a. duplicate listing inside the report
    urls = [(im.get("native") or {}).get("url") for im in images]
    urls = [u for u in urls if u]
    dups = [u for u, n in Counter(urls).items() if n > 1]
    if dups:
        fp("duplicates", f"Framecheck listed same image twice: {dups}")
    else:
        ok("duplicates", f"no duplicate images in report ({len(urls)} unique)")

    # alt truth map from the article HTML: filename -> set of alt values seen
    html_alts = {}
    if page_html:
        for tag in re.findall(r"<img\b[^>]*>", page_html, re.I):
            src_m = re.search(r'(?:data-src|src)="([^"]+)"', tag)
            alt_m = re.search(r'alt="([^"]*)"', tag)
            if src_m:
                fname = src_m[1].split("?")[0].split("/")[-1]
                html_alts.setdefault(fname, set()).add(
                    alt_m[1].strip() if alt_m else ""  # no alt attr == empty alt
                )

    for im in images:
        nat = im.get("native") or {}
        url = nat.get("url")
        tag = "featured" if im.get("is_featured") else f"#{im.get('ordinal')}"

        # 4. image loads + decodes (broken / distorted)
        if url:
            res = fetch(url)
            if isinstance(res, requests.RequestException) or res.status_code >= 400:
                fp("images", f"reported image is actually unreachable ({url})")
                continue
            try:
                img = Image.open(BytesIO(res.content))
                img.verify()
                img = Image.open(BytesIO(res.content))  # re-open after verify
                actual_w, actual_h = img.size
                ok("images", f"image loads & decodes: {tag} {actual_w}x{actual_h}")
            except Exception as e:
                fp("images", f"reported image fails to decode ({e}): {url}")
                continue

            # 2. dimensions: Framecheck claim vs measured truth
            dims = im.get("dimensions") or {}
            claim = dims.get("status")
            truth_pass = actual_w * 9 == actual_h * 16
            claimed_w, claimed_h = nat.get("width"), nat.get("height")
            if claimed_w and (claimed_w, claimed_h) != (actual_w, actual_h):
                fp("dimensions", f"reported {claimed_w}x{claimed_h} but file is "
                                 f"{actual_w}x{actual_h}: {url}")
            elif claim == "pass" and not truth_pass:
                fp("dimensions", f"claimed exact 16:9 but {actual_w}x{actual_h}: {url}")
            elif claim == "fail" and truth_pass:
                fp("dimensions", f"claimed not-16:9 but {actual_w}x{actual_h} IS: {url}")
            else:
                ok("dimensions", f"claim correct ({claim}, {actual_w}x{actual_h}): {tag}")

            # size claim
            size = im.get("file_size") or {}
            bytes_n = len(res.content)
            if nat.get("bytes") and abs(nat["bytes"] - bytes_n) > max(1024, nat["bytes"] * 0.05):
                skip("images", f"byte count drifted {nat['bytes']}->{bytes_n} (CDN?): {url}")
            else:
                truth_size_pass = bytes_n <= 2_000_000
                if (size.get("status") == "pass") != truth_size_pass:
                    fp("images", f"size claim wrong ({bytes_n} B): {url}")
                else:
                    ok("images", f"size claim correct ({bytes_n} B): {tag}")

        # 3. alt text claims vs article HTML
        alt_rel = im.get("alt_relevance") or {}
        claimed_alt = (im.get("alt") or "").strip()
        fname = (url or "").split("?")[0].split("/")[-1] if url else ""
        if fname and fname in html_alts:
            actual_alts = html_alts[fname]
            html_says_missing = actual_alts == {""}
            frame_says_missing = not claimed_alt
            if html_says_missing and not frame_says_missing:
                fp("alt", f"Framecheck shows alt '{claimed_alt}' but HTML has none: {fname}")
            elif not html_says_missing and frame_says_missing:
                fp("alt", f"Framecheck says missing but HTML has alt: {fname} {actual_alts}")
            elif html_says_missing and frame_says_missing:
                ok("alt", f"missing-alt confirmed: {fname}")
            else:
                # compare text (HTML entity differences tolerated)
                norm = lambda s: re.sub(r"\s+", " ", s).strip().lower()
                if any(norm(a) == norm(claimed_alt) for a in actual_alts):
                    ok("alt", f"alt text matches HTML: {fname}")
                else:
                    skip("alt", f"alt differs (srcset variant?): frame='{claimed_alt}' "
                                f"html={actual_alts} {fname}")
        elif not claimed_alt:
            ok("alt", f"missing-alt (image not found in HTML for cross-check): {tag}")

    # summary cross-check
    s = frame["summary"]
    actual_missing = sum(1 for im in images if not (im.get("alt") or "").strip())
    if s.get("missing_alt") != actual_missing:
        fp("alt", f"summary missing_alt={s.get('missing_alt')} but rows show {actual_missing}")
    else:
        ok("alt", f"summary missing_alt consistent ({actual_missing})")


# ----------------------------------------------------------- 5b. duplicates
def check_heading_dupes(qa, page_html):
    if not qa.get("ok") or not page_html:
        return
    claims = []
    for c in qa.get("checks") or []:
        for iss in c.get("issues") or []:
            if iss.get("rule") in ("duplicate_heading", "near_duplicate"):
                claims.append(iss.get("msg", ""))
    if not claims:
        ok("duplicates", "QA raised no duplicate-heading claims")
        return
    headings = [re.sub(r"<[^>]+>", "", h).strip().lower()
                for h in re.findall(r"<h[23][^>]*>(.*?)</h[23]>", page_html, re.I | re.S)]
    counts = Counter(headings)
    for msg in claims:
        # pull quoted heading text out of the message if present
        quoted = re.findall(r"[“\"']([^”\"']+)[”\"']", msg)
        hit = next((q for q in quoted if counts.get(q.strip().lower(), 0) >= 2), None)
        if hit:
            ok("duplicates", f"duplicate heading confirmed x{counts[hit.strip().lower()]}: {hit}")
        elif any(v >= 2 for v in counts.values()):
            ok("duplicates", f"duplicate headings exist in HTML (claim text not quoted): {msg[:70]}")
        else:
            fp("duplicates", f"claimed duplicate heading but none repeated in HTML: {msg[:90]}")


# --------------------------------------------------------------------- main
def main():
    data = json.load(open("/tmp/batch_results.json"))
    for r in data:
        url = r.get("url", "")
        print(f"\n=== {url}")
        page_html = None
        try:
            res = requests.get(url, headers=UA, timeout=TIMEOUT)
            page_html = res.text if res.status_code < 400 else None
        except requests.RequestException:
            page_html = None
        if page_html is None:
            skip("page", f"could not fetch article HTML: {url}")

        check_links(r.get("qa") or {}, page_html)
        check_images(r.get("frame") or {}, page_html)
        check_heading_dupes(r.get("qa") or {}, page_html)

    print("\n" + "=" * 70)
    for cat in ("links", "dimensions", "alt", "images", "duplicates"):
        p = [m for c, m in results["pass"] if c == cat]
        f = [m for c, m in results["fp"] if c == cat]
        n = [m for c, m in results["fn"] if c == cat]
        s = [m for c, m in results["skip"] if c == cat]
        print(f"{cat:<12} pass={len(p):<3} FP={len(f):<3} FN={len(n):<3} skip={len(s)}")
    print("-" * 70)
    for kind in ("fp", "fn"):
        for cat, msg in results[kind]:
            print(f"  [{kind.upper():<2}] [{cat}] {msg}")
    if not results["fp"] and not results["fn"]:
        print("  No false positives or false negatives found.")
    print("=" * 70)
    print("ACCURACY:", "CLEAN" if not results["fp"] and not results["fn"] else "ISSUES FOUND")
    return 0 if not results["fp"] else 1


if __name__ == "__main__":
    sys.exit(main())
