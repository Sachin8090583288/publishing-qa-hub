"""Article Publishing Checker - backend + scanner.
Run:  python app.py   then open http://localhost:5000
Every result comes from a real fetch/parse/render of the live page.
Anything that cannot be reliably determined is reported as 'Could not verify'."""
import os, re, io, json, socket, hashlib, ipaddress
from collections import Counter
from urllib.parse import urlparse, urljoin, urldefrag, unquote
from concurrent.futures import ThreadPoolExecutor
import requests
from bs4 import BeautifulSoup
from PIL import Image
from flask import Flask, request, jsonify, send_from_directory

app = Flask(__name__, static_folder="static")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
MOBILE_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
S = requests.Session(); S.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
ALLOW_PRIVATE = os.environ.get("ALLOW_PRIVATE") == "1"   # only for local testing
CATS = ["Images", "Alt Text", "Content", "Formatting", "Tables", "Links", "Mobile", "WordPress", "SEO", "Other"]
ART_SELECTORS = ['[itemprop="articleBody"]', ".entry-content", ".post-content", ".single-content",
                 ".article-content", ".post-body", ".td-post-content", "article", "main", "body"]
NOISE = "script,style,noscript,nav,aside,form,#comments,.comments,.comment-respond,.sharedaddy,.jp-relatedposts,.yarpp,.related-posts,.author-box,.post-navigation"
GENERIC_ALT = re.compile(r"^(image|img|photo|picture|pic|screenshot|banner|thumbnail|featured|featured image|untitled|image\s*\d*|img[_\-\s]?\d+|dsc[_\-]?\d+|photo\s*\d*|unnamed|alt|alt text|placeholder|stock photo)$", re.I)
GENERIC_ANCHOR = re.compile(r"^(click here|here|read more|more|link|this link|this|learn more|click|source|website|page)$", re.I)
STAGING = re.compile(r"(staging|\bstage\b|\.stage\.|//dev\.|\.dev\b|\bstg\b|localhost|127\.0\.0\.1|\.local\b|\.test\b|wpengine\.com|kinsta\.cloud|easycontent|/wp-admin|[?&]preview=|[?&]p=\d+|[?&]page_id=\d+|\.pantheonsite\.io|\.flywheelsites\.com)", re.I)
PLACEHOLDER = re.compile(r"(lorem ipsum|\bTBD\b|\bTODO\b|\bXXX+\b|\[insert[^\]]*\]|\[add [^\]]*\]|\[link[^\]]*\]|\[image[^\]]*\]|\{\{[^}]*\}\}|image here|insert (link|image|anchor)|placeholder text|click to add)", re.I)
EDITORIAL = re.compile(r"(note to (the )?(editor|writer|seo)|\bnte:|\[?editor'?s? note|writer'?s? note|seo note|internal note|\bmeta (title|description):|suggested (alt|anchor)|alt text:|image source:|image credit to be added|\bcomment:|\bdraft:|need(s)? (a )?citation)", re.I)
SHORTCODE = re.compile(r"\[/?[a-z][a-z0-9_\-]{2,}(?:\s+[^\]\n]{0,200})?\]")
VISIBLE_HTML = re.compile(r"</?(p|div|span|br|strong|em|b|i|a|h[1-6]|ul|ol|li|table|tr|td|th|img|iframe|style|font)\b[^>]{0,200}>", re.I)
EDITOR_ERR = re.compile(r"(Warning:|Fatal error:|Parse error:|Notice:|Deprecated:|This block has encountered an error|Block contains unexpected or invalid content|Attempt Block Recovery)")

# ------------------------------------------------------------------ helpers
def safe_url(u):
    p = urlparse(u)
    if p.scheme not in ("http", "https") or not p.hostname: return False
    if ALLOW_PRIVATE: return True
    try:
        for fam, *_ , sa in socket.getaddrinfo(p.hostname, None):
            ip = ipaddress.ip_address(sa[0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved: return False
    except Exception: return True  # unresolved: let the real request report it
    return True

def internet_ok():
    for h in ("1.1.1.1", "8.8.8.8"):
        try: socket.create_connection((h, 443), 3).close(); return True
        except Exception: pass
    return False

def norm(t): return re.sub(r"\s+", " ", (t or "").replace("\xa0", " ")).strip()
def words(t): return len(norm(t).split())
def short(t, n=70): t = norm(t); return t if len(t) <= n else t[:n - 1] + "…"

class Report:
    def __init__(s): s.items = []; s.n = 0
    def add(s, status, cat, title, n=1, **kw):
        s.items.append(dict(status=status, category=cat, title=title, n=n, **kw))
    def issue(s, cat, title, loc, problem, why, fix, ref=None, **kw):
        s.add("issue", cat, title, location=loc, problem=problem, why=why, fix=fix, ref=ref, **kw)
    def ok(s, cat, title, n=1, detail=None): s.add("pass", cat, title, n=n, detail=detail)
    def cnv(s, cat, title, reason, loc=None, manual=False): s.add("cnv", cat, title, reason=reason, location=loc, manual=manual)
    def agg(s, cat, label, total, bad):
        """pass summary line for `total` units of which `bad` failed (issues added separately)."""
        good = total - bad
        if total and good: s.ok(cat, f"{label} — {good}/{total} OK", n=good)

def pick_article(soup):
    for sel in ART_SELECTORS:
        c = soup.select(sel)
        if not c: continue
        best = max(c, key=lambda e: len(e.get_text(" ", strip=True)))
        if len(best.get_text(" ", strip=True)) > 200 or sel == "body": return best, sel
    return soup, "body"

def heading_map(art):
    cur, m = "Intro (before the first heading)", {}
    for el in art.find_all(True):
        if re.fullmatch(r"h[1-6]", el.name or ""): cur = f'{el.name.upper()} — "{short(el.get_text())}"'
        m[id(el)] = cur
    return m

def img_src(img):
    cands = [img.get("src") or ""] + [img.get(k) or "" for k in ("data-src", "data-lazy-src", "data-original")]
    for k in ("data-srcset", "srcset"):
        ss = img.get(k)
        if ss: cands.append(ss.split(",")[0].strip().split(" ")[0])
    for c in cands:
        if c and not c.startswith("data:") and "placeholder" not in c.lower() and not c.endswith("blank.gif"): return c
    return ""

def fetch_image(url):
    try:
        if not safe_url(url): return {"err": "blocked (private address)"}
        r = S.get(url, timeout=15, stream=True, headers={"Accept": "image/*,*/*;q=0.8"})
        if r.status_code >= 400: return {"err": f"HTTP {r.status_code}", "status": r.status_code}
        data = r.raw.read(8_000_000, decode_content=True); r.close()
        ct = r.headers.get("content-type", "")
        if "svg" in ct or url.lower().split("?")[0].endswith(".svg"): return {"svg": True, "ct": ct, "bytes": len(data)}
        if not ct.startswith("image/") and not data[:4] in (b"\x89PNG", b"\xff\xd8\xff\xe0", b"RIFF"):
            try: Image.open(io.BytesIO(data))
            except Exception: return {"err": f"not an image (content-type {ct or 'unknown'})"}
        try: im = Image.open(io.BytesIO(data)); w, h = im.size
        except Exception: return {"unreadable": True, "ct": ct, "bytes": len(data)}
        return {"w": w, "h": h, "bytes": len(data), "hash": hashlib.md5(data).hexdigest(), "ct": ct}
    except requests.exceptions.RequestException as e:
        return {"err": type(e).__name__}

def check_link(u):
    try:
        r = S.head(u, allow_redirects=True, timeout=10)
        if r.status_code in (400, 403, 405, 501) or r.status_code >= 500:
            r = S.get(u, allow_redirects=True, timeout=12, stream=True); r.close()
        return {"status": r.status_code, "final": r.url, "hops": len(r.history), "first": r.history[0].status_code if r.history else None}
    except requests.exceptions.SSLError: return {"error": "ssl"}
    except requests.exceptions.ConnectionError: return {"error": "conn"}
    except requests.exceptions.Timeout: return {"error": "timeout"}
    except requests.exceptions.RequestException as e: return {"error": type(e).__name__}

RENDER_JS = """(sels) => {
 const vw=document.documentElement.clientWidth; let art=null;
 for(const s of sels){const c=[...document.querySelectorAll(s)].sort((a,b)=>b.innerText.length-a.innerText.length)[0]; if(c&&c.innerText.length>200){art=c;break;}}
 let cur='Intro (before the first heading)'; const info={vw,scrollW:document.documentElement.scrollWidth,imgs:[],tables:[],off:[]};
 const anc=(el,f)=>{for(let p=el.parentElement;p&&p!==document.body;p=p.parentElement){if(f(getComputedStyle(p).overflowX))return true}return false};
 const offs=[];
 for(const el of document.querySelectorAll('body *')){
  const inA=art&&art.contains(el);
  if(inA&&/^H[1-6]$/.test(el.tagName)) cur=el.tagName+' — "'+el.innerText.trim().slice(0,70)+'"';
  const r=el.getBoundingClientRect(), cs=getComputedStyle(el);
  if(inA&&el.tagName==='IMG') info.imgs.push({src:el.getAttribute('src')||el.getAttribute('data-src')||'',cur:el.currentSrc,nw:el.naturalWidth,nh:el.naturalHeight,w:r.width,h:r.height,complete:el.complete,fit:cs.objectFit,over:r.right>vw+1||r.left<-1,loc:cur});
  if(inA&&el.tagName==='TABLE'){const td=el.querySelector('td,th'); info.tables.push({sig:el.innerText.trim().replace(/\\s+/g,' ').slice(0,60),w:r.width,over:r.right>vw+1||r.left<-1,wrapped:anc(el,o=>o==='auto'||o==='scroll'),nowrap:td?getComputedStyle(td).whiteSpace==='nowrap':false,loc:cur});}
  if(r.width>0&&r.height>0&&r.right>vw+1&&cs.position!=='fixed'&&cs.display!=='none'&&!anc(el,o=>['auto','scroll','hidden','clip'].includes(o))) offs.push([el,inA?cur:null]);
 }
 const set=new Set(offs.map(o=>o[0]));
 for(const [el,loc] of offs){ if(set.has(el.parentElement)) continue; const r=el.getBoundingClientRect();
  info.off.push({tag:el.tagName.toLowerCase(),cls:(el.className&&el.className.toString().slice(0,50))||'',right:Math.round(r.right),w:Math.round(r.width),loc,txt:(el.innerText||'').trim().slice(0,50)}); }
 info.off=info.off.slice(0,10); return info;}"""

def render(url):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch()
        try:
            ctx = b.new_context(viewport={"width": 390, "height": 844}, user_agent=MOBILE_UA, is_mobile=True, device_scale_factor=1)
            pg = ctx.new_page(); pg.goto(url, wait_until="load", timeout=35000)
            pg.evaluate("async()=>{for(let y=0;y<document.body.scrollHeight;y+=600){window.scrollTo(0,y);await new Promise(r=>setTimeout(r,120));}window.scrollTo(0,0);}")
            pg.wait_for_timeout(800)
            info = pg.evaluate(RENDER_JS, ART_SELECTORS)
            return {"info": info, "html": pg.content()}
        finally: b.close()

# ------------------------------------------------------------------ scanner
def scan(url, do_render=True):
    R = Report(); meta = {"url": url}
    if not safe_url(url): return {"error": "That URL points to a private or invalid address and can't be scanned."}
    try: resp = S.get(url, timeout=25, allow_redirects=True)
    except requests.exceptions.RequestException as e:
        return {"error": f"Could not reach the page ({type(e).__name__}). Check the URL, or your internet connection."}
    final, code = resp.url, resp.status_code; meta["final_url"] = final
    if code in (401, 403, 429) or code >= 500:
        R.cnv("Other", "Whole page", f"The site answered HTTP {code} to an automated request (login, bot protection, or server error). Nothing could be inspected.")
        return finish(R, meta, None, url)
    if code >= 400:
        R.issue("WordPress", "Page not accessible", "Page", f"The URL returns HTTP {code}.", "Readers can't open the article; Google will drop it.",
                "Confirm the post is Published (not Draft/Private) and the URL/slug is right.")
        return finish(R, meta, None, url)
    html = resp.text; soup = BeautifulSoup(html, "lxml"); rendered = None; render_err = None
    art, sel = pick_article(soup)
    if do_render:
        try:
            rendered = render(url)
            if len(art.get_text(" ", strip=True)) < 300:   # JS-built page: analyse the rendered DOM instead
                soup = BeautifulSoup(rendered["html"], "lxml"); art, sel = pick_article(soup); meta["source"] = "rendered DOM (page builds content with JavaScript)"
        except Exception as e: render_err = f"{type(e).__name__}: {str(e).splitlines()[0][:140]}"
    meta.setdefault("source", "server HTML")
    if len(art.get_text(" ", strip=True)) < 300:
        R.cnv("Content", "Article body", "Almost no article text was found in the HTML, so the page is probably built with JavaScript and headless rendering was unavailable. Content checks were skipped.")
        return finish(R, meta, soup, url)
    page_h1 = soup.find_all("h1")
    th = soup.select_one("h1.entry-title, .entry-title, article h1") or (page_h1[0] if page_h1 else None)
    meta["title"] = norm(th.get_text()) if th else (norm(soup.title.get_text()) if soup.title else "") or url
    body = BeautifulSoup(str(art), "lxml"); body = body.body or body
    for t in body.select(NOISE): t.decompose()
    loc = heading_map(body); net = internet_ok()
    rinfo = rendered["info"] if rendered else None

    live_checks(R, resp, soup, url, final)
    headings_checks(R, soup, body, loc, page_h1)
    text_checks(R, body, loc)
    list_checks(R, body, loc)
    tables = table_checks(R, body, loc, rinfo)
    images = image_checks(R, soup, body, loc, final, rinfo)
    link_checks(R, soup, body, loc, final, net)
    embed_faq_checks(R, soup, body, loc)
    wp_seo_checks(R, soup, html, final, url)
    if soup.find("meta", attrs={"name": "viewport"}): R.ok("Mobile", "Mobile viewport tag present")
    else: R.issue("Mobile", "Missing viewport meta tag", "Page <head>", "No <meta name=\"viewport\">, so phones render the page at ~980px wide and shrink it.", "Page isn't mobile-friendly.", "Add the viewport tag (normally set by the theme).")
    mobile_checks(R, rinfo, render_err, do_render)
    meta["images"] = images
    return finish(R, meta, soup, url)

def finish(R, meta, soup, url):
    tot = Counter()
    for i in R.items: tot[i["status"]] += i["n"]
    issues = tot["issue"]; blocked = sum(1 for i in R.items if i["status"] == "cnv" and not i.get("manual"))
    status = "red" if issues else ("yellow" if blocked else "green")
    meta.setdefault("title", url)
    return {"meta": meta, "status": status, "totals": {"total": sum(tot.values()), "passed": tot["pass"], "issues": issues, "cnv": tot["cnv"]},
            "items": R.items, "categories": CATS}

# ---- live page / title
def live_checks(R, resp, soup, url, final):
    R.ok("WordPress", f"Page live & accessible — HTTP {resp.status_code}")
    if resp.history:
        a, b = urlparse(url), urlparse(final)
        if (a.netloc, a.path.rstrip("/")) != (b.netloc, b.path.rstrip("/")):
            R.issue("WordPress", "URL redirects", "Page URL", f"{url} redirects to {final}.", "The URL you scanned isn't the final live URL.", "Confirm the final URL is the intended one (slug may have changed).")
    robots = soup.find("meta", attrs={"name": re.compile("^robots$", re.I)})
    if robots and "noindex" in (robots.get("content") or "").lower():
        R.issue("WordPress", "Page set to noindex", "Page <head>", f'Robots meta says "{robots.get("content")}".', "Google won't index it; common on Draft/Private/staging or when an SEO setting is wrong.", "Check the post's SEO plugin 'Allow search engines' setting.")

# ---- headings
def headings_checks(R, soup, body, loc, page_h1):
    if len(page_h1) == 1: R.ok("Content", f'H1 — exactly one: "{short(page_h1[0].get_text(), 60)}"')
    elif not page_h1: R.issue("Content", "Missing H1", "Page", "No H1 found on the page.", "Every article needs one H1 (the title).", "Set the post title / add one H1.")
    else:
        R.issue("Content", "Multiple H1 tags", "Page", f'{len(page_h1)} H1 tags: ' + " | ".join(f'"{short(h.get_text(), 40)}"' for h in page_h1), "Only one H1 is allowed; extra H1s break structure and SEO.", "Change extra H1s to H2 in the editor.")
    hs = body.find_all(re.compile(r"^h[1-6]$")); bad = 0
    for h in body.find_all("h1"):
        bad += 1; R.issue("Content", "H1 inside article body", f'H1 — "{short(h.get_text())}"', "An H1 appears in the body (the theme already outputs the title H1).", "Creates a second H1.", "Reassign to H2.")
    prev = 1
    for h in hs:
        lvl, txt = int(h.name[1]), norm(h.get_text())
        if not txt: bad += 1; R.issue("Content", "Empty heading", f"Empty {h.name.upper()} (after {loc[id(h)]})", "Heading tag has no text.", "Leaves a blank gap and an empty outline entry.", "Delete the empty heading."); continue
        if lvl > prev + 1:
            bad += 1; R.issue("Content", "Heading level skipped", f'{h.name.upper()} — "{short(txt)}"', f"Jumps from H{prev} to H{lvl}.", "Skipped levels break the outline.", f"Change to H{prev + 1}.")
        prev = lvl
    if hs and hs[0].name != "h2" and not body.find("h1"):
        R.issue("Content", "First heading isn't H2", f'{hs[0].name.upper()} — "{short(hs[0].get_text())}"', f"First section heading is {hs[0].name.upper()}.", "Sections should start at H2.", "Change to H2.")
    cnt = Counter(norm(h.get_text()).lower() for h in hs if norm(h.get_text())); orig = {norm(h.get_text()).lower(): norm(h.get_text()) for h in hs}
    for t, c in cnt.items():
        t = orig[t] if c > 1 else t
        if c > 1: bad += 1; R.issue("Content", "Duplicate heading", f'"{t}"', f"Heading appears {c} times.", "Duplicate headings usually mean a pasted/duplicated section.", "Delete or rename the duplicate.")
    for p in body.find_all("p"):
        kids = [c for c in p.children if norm(getattr(c, "get_text", lambda: str(c))())]
        if len(kids) == 1 and kids[0].name in ("strong", "b") and 3 < len(norm(p.get_text())) < 90 and not norm(p.get_text()).endswith((".", "?", "!")) and not p.find("a"):
            bad += 1; R.issue("Content", "Bold text used as heading", loc[id(p)], f'"{short(p.get_text())}" is a bold paragraph, not a heading tag.', "Not a real heading — hurts structure and SEO.", "Convert to H2/H3.", ref="Paragraph")
    R.agg("Content", "Heading structure/order", len(hs) or 1, bad) if not bad else None
    if hs and not bad: R.ok("Content", f"Headings — {len(hs)} headings in order, none empty/duplicate", n=len(hs))
    if not hs: R.issue("Content", "No section headings", "Article body", "No H2/H3 headings found.", "Long articles need headings.", "Add H2/H3 sections.")
    R.cnv("Content", "Title matches brief / typos", "The brief and a spellchecker aren't available to this tool.", manual=True)

# ---- paragraphs, junk, placeholders
def text_checks(R, body, loc):
    ps = body.find_all("p"); bad = 0; seen = {}
    for p in ps:
        t, L = norm(p.get_text()), loc[id(p)]
        if not t and not p.find(["img", "iframe", "video", "figure", "audio"]):
            bad += 1; R.issue("Formatting", "Empty paragraph / extra spacing", L, "An empty paragraph (blank, &nbsp; or <br> only) adds a gap.", "Creates big gaps in the layout.", "Delete the empty block."); continue
        if p.find("br") and re.search(r"(<br\s*/?>\s*){2,}", str(p)):
            bad += 1; R.issue("Formatting", "Stacked <br> line breaks", L, f'Paragraph "{short(t, 50)}" has repeated <br> tags.', "Extra spacing.", "Remove the extra <br> or split into paragraphs.")
        raw = p.get_text()
        if re.search(r"\S {2,}\S", raw) or "\xa0\xa0" in raw:
            bad += 1; R.issue("Formatting", "Double spaces", L, f'Double spaces/&nbsp; in "{short(t, 50)}".', "Inconsistent spacing.", "Replace with single spaces.")
        if words(t) > 170:
            bad += 1; R.issue("Formatting", "Giant text block", L, f"Paragraph is {words(t)} words.", "Hard to read, especially on mobile.", "Split into shorter paragraphs.")
        if len(t) > 60 and re.search(r"[A-Za-z0-9,]$", t) and p.find_next_sibling() is not None and p.find_next_sibling().name and p.find_next_sibling().name.startswith("h"):
            bad += 1; R.issue("Content", "Possible cut-off text", L, f'Paragraph ends without punctuation: "…{t[-40:]}"', "Text may have been truncated in paste/conversion.", "Compare with the source and complete it.")
        if len(t) >= 40:
            if t.lower() in seen:
                bad += 1; R.issue("Content", "Duplicate paragraph", L, f'Same text also appears under {seen[t.lower()]}: "{short(t, 50)}"', "Pasted/converted twice.", "Delete the duplicate.")
            else: seen[t.lower()] = L
    R.agg("Formatting", "Paragraphs & spacing", len(ps), bad)
    junk = [(e, L) for e in body.find_all(["font", "u", "center"]) for L in [loc[id(e)]]] + [(e, loc[id(e)]) for e in body.find_all("span", style=True)]
    for e, L in junk[:15]: R.issue("Formatting", "Junk HTML tag", L, f'<{e.name}> with inline styling around "{short(e.get_text(), 40)}".', "Pasted formatting overrides the site style.", "Paste as plain text / remove in Code editor.")
    R.agg("Formatting", "Junk tags (span/style/font)", 1, 1 if junk else 0) if junk else R.ok("Formatting", "HTML — no junk span/style/font tags")
    text = body.get_text("\n"); hits = []
    def scan_re(rx, cat, title, why, fix):
        c = 0
        for el in body.find_all(["p", "li", "h1", "h2", "h3", "h4", "td", "th", "figcaption"]):
            m = rx.search(el.get_text(" "))
            if m and not (rx is SHORTCODE and el.find("a", string=re.compile(re.escape(m.group(0))))):
                c += 1; R.issue(cat, title, loc[id(el)], f'Found "{short(m.group(0), 60)}" in: "{short(el.get_text(), 60)}"', why, fix)
        return c
    n = scan_re(SHORTCODE, "WordPress", "Visible shortcode", "Shortcode text shows to readers instead of rendering.", "Use a Shortcode/Custom HTML block.")
    n += scan_re(VISIBLE_HTML, "Formatting", "Visible HTML tag", "Raw HTML shows on the live page.", "Remove the tag text or use a Custom HTML block.")
    n += scan_re(PLACEHOLDER, "Content", "Placeholder text", "Unfinished content was published.", "Replace with the final content.")
    n += scan_re(EDITORIAL, "Content", "Editorial note published", "Internal notes are public.", "Delete the note.")
    n += scan_re(EDITOR_ERR, "WordPress", "Editor/PHP error text", "A WordPress/block error is visible.", "Fix the block or plugin error.")
    if not n: R.ok("WordPress", "Shortcodes / visible HTML / placeholders / editorial notes — none found")
    for m in re.finditer(r"\b(\w{2,})\s+\1\b", text, re.I):
        if m.group(1).lower() not in ("had", "that", "very", "bye", "no"):
            R.issue("Content", "Repeated word (typo)", "Article text", f'"{m.group(0)}" appears.', "Likely typo.", "Remove the repeat."); break

def list_checks(R, body, loc):
    bad = 0
    for p in body.find_all("p"):
        t = norm(p.get_text())
        if re.match(r"^([•●▪◦\-–—*]\s+\S|\d{1,2}[.)]\s+\S)", t) and len(t) < 300:
            bad += 1; R.issue("Formatting", "Typed bullet/number instead of real list", loc[id(p)], f'"{short(t, 50)}" starts with a typed marker.', "Not a real list; spacing/semantics wrong.", "Convert to a bullet/numbered list block.")
    lis = body.find_all("li")
    for li in lis:
        if not norm(li.get_text()): bad += 1; R.issue("Formatting", "Empty list item", loc[id(li)], "An empty <li>.", "Shows a stray bullet.", "Delete the empty item.")
    R.agg("Formatting", "Lists", len(lis) + len(body.find_all("ul")) * 0, bad) if lis and not bad else None

# ---- tables
def table_checks(R, body, loc, rinfo):
    tabs = body.find_all("table"); out = []
    if not tabs: R.ok("Tables", "Tables — none in article"); return out
    rt = (rinfo or {}).get("tables", [])
    for i, t in enumerate(tabs, 1):
        L, sig = loc[id(t)], norm(t.get_text())[:60]; ref = f"Table #{i}"; bad = False
        rows = t.find_all("tr")
        if not t.find("th") and not t.find("thead"): bad = True; R.issue("Tables", "No header row", L, "No <th>/<thead> header cells.", "Accessibility/SEO and mobile readability.", "Mark the first row as header.", ref=ref)
        widths = [sum(int(c.get("colspan", 1)) for c in r.find_all(["td", "th"])) for r in rows]
        if len(set(widths)) > 1: bad = True; R.issue("Tables", "Uneven rows/columns", L, f"Rows have different column counts {sorted(set(widths))}.", "Missing/extra cells — broken table.", "Fix the missing cells.", ref=ref)
        empty = sum(1 for c in t.find_all(["td", "th"]) if not norm(c.get_text()) and not c.find("img"))
        if empty: bad = True; R.issue("Tables", "Empty cells", L, f"{empty} empty cell(s).", "Incomplete data.", "Fill or remove the cells.", ref=ref)
        r = next((x for x in rt if x["sig"] and sig.startswith(x["sig"][:30])), rt[i - 1] if len(rt) == len(tabs) else None)
        style = (t.get("style", "") + " ".join(c.get("style", "") for c in t.find_all(["td", "th"])[:6])).lower()
        if r:
            if r["nowrap"] or "nowrap" in style: bad = True; R.issue("Tables", "Text not wrapping", L, "Cell text is set to no-wrap.", "Forces the table wider than the screen.", "Allow text wrapping.", ref=ref)
            if r["over"] and not r["wrapped"]: bad = True; R.issue("Tables", "Table overflows mobile screen", L, f'Table is {round(r["w"])}px wide at a 390px viewport and makes the page scroll sideways.', "Readers must scroll horizontally.", "Make the table responsive and allow text wrapping.", ref=ref)
            elif r["over"]: R.ok("Tables", f"Table #{i} — wider than screen but scrolls inside its own wrapper (allowed by your checklist)")
        else:
            fw = [int(x) for x in re.findall(r"width\s*:\s*(\d+)px", style)] + ([int(t["width"])] if str(t.get("width", "")).isdigit() else [])
            if any(w > 390 for w in fw): bad = True; R.issue("Tables", "Fixed table width wider than a phone", L, f"Fixed width {max(fw)}px.", "Overflows on mobile.", "Use width:100% / a responsive wrapper.", ref=ref)
            else: R.cnv("Tables", f"Table #{i} mobile overflow", "Needs a rendered browser check (not run).", loc=L)
        out.append(i)
    R.agg("Tables", "Tables structure", len(tabs), 0) if not any(x["status"] == "issue" and x["category"] == "Tables" for x in R.items) else None
    return out

# ---- images
def image_checks(R, soup, body, loc, base, rinfo):
    imgs = []
    for im in body.find_all("img"):
        if "wp-smiley" in (im.get("class") or []) or "emoji" in " ".join(im.get("class") or []): continue
        src = img_src(im)
        w = str(im.get("width", "")).replace("px", "")
        if w.isdigit() and int(w) < 60 and not src.lower().endswith(".svg"): continue
        imgs.append((im, urljoin(base, src) if src else ""))
    imgs = imgs[:40]; info = []
    with ThreadPoolExecutor(8) as ex: res = list(ex.map(lambda x: fetch_image(x[1]) if x[1] else {"err": "no src"}, imgs))
    rimgs = (rinfo or {}).get("imgs", [])
    hashes = Counter(r.get("hash") for r in res if r.get("hash")); alts = Counter(norm(im.get("alt", "")).lower() for im, _ in imgs if norm(im.get("alt", "")))
    nb = {k: 0 for k in ("load", "ratio", "res", "stretch", "alt", "dup", "place", "src")}
    for n, ((im, src), r) in enumerate(zip(imgs, res), 1):
        L, ref = loc[id(im)], f"Image #{n}"; alt = im.get("alt"); fname = unquote(src.split("?")[0].rsplit("/", 1)[-1])
        entry = {"n": n, "src": src, "location": L, "alt": alt, "file": fname, "w": r.get("w"), "h": r.get("h"), "err": r.get("err")}
        info.append(entry)
        if r.get("err"):
            nb["load"] += 1; R.issue("Images", "Broken image", L, f'{ref} ({fname or "no src"}) failed to load: {r["err"]}.', "Readers see a broken image.", "Upload to the Media Library and re-insert.", ref=ref); 
        else:
            w, h = r.get("w"), r.get("h")
            if r.get("svg") or r.get("unreadable") or not w: R.cnv("Images", f"{ref} dimensions", "SVG/unsupported format — size not measurable.", loc=L)
            else:
                ratio = w / h
                if abs(ratio / (16 / 9) - 1) > 0.03:
                    nb["ratio"] += 1; R.issue("Images", "Wrong aspect ratio", L, f"Image is {w} × {h} ({ratio:.2f}:1, {nearest_ratio(ratio)}), not 16:9.", "Inconsistent with the 16:9 standard.", "Replace/crop the image to 16:9.", ref=ref)
                if w < 700:
                    nb["res"] += 1; R.issue("Images", "Low-resolution image", L, f"Only {w} × {h}px.", "Will look soft/pixelated at content width.", "Use an image at least ~1200px wide.", ref=ref)
                aw, ah = str(im.get("width", "")), str(im.get("height", ""))
                rr = next((x for x in rimgs if x["src"] and x["src"].split("?")[0].rsplit("/", 1)[-1] == src.split("?")[0].rsplit("/", 1)[-1]), None)
                if rr and rr["w"] > 20 and rr["h"] > 20 and rr["fit"] in ("fill", "") and abs((rr["w"] / rr["h"]) / ratio - 1) > 0.04:
                    nb["stretch"] += 1; R.issue("Images", "Stretched / distorted image", L, f'File is {w}×{h} ({ratio:.2f}) but displays at {round(rr["w"])}×{round(rr["h"])} ({rr["w"]/rr["h"]:.2f}).', "Distorted proportions.", "Remove forced width/height; resize/crop the file.", ref=ref)
                elif not rr and aw.isdigit() and ah.isdigit() and int(ah) and abs((int(aw) / int(ah)) / ratio - 1) > 0.04:
                    nb["stretch"] += 1; R.issue("Images", "Stretched / distorted image", L, f"File is {w}×{h} but HTML width/height attributes are {aw}×{ah}.", "Distorted proportions.", "Fix the size attributes.", ref=ref)
            if r.get("hash") and hashes[r["hash"]] > 1:
                nb["dup"] += 1; others = [f"#{i+1}" for i, x in enumerate(res) if x.get("hash") == r["hash"] and i != n - 1]
                R.issue("Images", "Duplicate image", L, f"Same file as Image {', '.join(others)}.", "Repeated image looks like a mistake.", "Replace with a unique image.", ref=ref)
        if STAGING.search(src): nb["src"] += 1; R.issue("Images", "Image served from staging/EasyContent", L, f"Source: {src}", "Image will vanish when that host is cleaned up.", "Upload to the Media Library and re-insert.", ref=ref)
        cls = " ".join(im.get("class") or []) + " " + " ".join((im.parent.get("class") or []) if im.parent else [])
        if re.search(r"align(left|right)|float", cls + (im.get("style") or "")): nb["place"] += 1; R.issue("Images", "Image alignment may overlap text", L, "Image is floated left/right.", "Your checklist asks for aligncenter; floats overlap text on mobile.", "Set alignment to center.", ref=ref)
        a = None if alt is None else norm(alt)
        base_name = re.sub(r"[-_\s]*\d+x\d+$|\.\w+$", "", fname); sug = suggest_alt(base_name, L)
        if a is None: nb["alt"] += 1; R.issue("Alt Text", "Missing alt attribute", L, "Alt attribute is missing.", "Accessibility and image SEO.", f"Add alt text, e.g. `{sug}` (starter based on the section — adjust to what the image actually shows).", ref=ref)
        elif a == "": nb["alt"] += 1; R.issue("Alt Text", "Empty alt text", L, "Alt text is empty.", "Content image with no description.", f"Add alt text, e.g. `{sug}` (verify against the image).", ref=ref)
        else:
            why = None
            if GENERIC_ALT.match(a) or re.fullmatch(r"[\w\-]+\.(jpe?g|png|webp|gif)", a, re.I) or a.lower() == base_name.lower() or re.fullmatch(r"(img|dsc|image|photo)[_\-\s]?\d+", a, re.I): why = "Generic/filename alt text"
            elif len(a) > 125: why = f"Alt text is {len(a)} characters (very long)"
            elif max(Counter(re.findall(r"[a-z]{3,}", a.lower())).values(), default=0) >= 3 or a.count(",") >= 4: why = "Looks keyword-stuffed (repeated words / comma list)"
            elif alts[a.lower()] > 1: why = f"Same alt text is reused on {alts[a.lower()]} images"
            if why: nb["alt"] += 1; R.issue("Alt Text", why, L, f'Alt: "{short(a, 90)}".', "Alt text should describe this specific image naturally.", f"Rewrite, e.g. `{sug}` (verify against the image).", ref=ref)
    k = len(imgs)
    if not k: R.issue("Images", "No images found in article", "Article body", "No content images detected.", "Your checklist expects images.", "Add images, or confirm none were supplied."); return info
    R.agg("Images", "Images load", k, nb["load"]); R.agg("Images", "16:9 aspect ratio", k - nb["load"], nb["ratio"]); R.agg("Images", "Resolution ≥700px wide", k - nb["load"], nb["res"])
    R.agg("Images", "Not stretched", k, nb["stretch"]); R.agg("Images", "No duplicates", k, nb["dup"]); R.agg("Images", "Hosted correctly (no staging/EasyContent)", k, nb["src"])
    R.agg("Alt Text", "Alt text present & specific", k, nb["alt"]); R.agg("Images", "Alignment", k, nb["place"])
    for t, why in (("Image relevance to section/article", "Needs visual understanding of each image."), ("Watermarks / unwanted logos", "Image content isn't analysed."),
                   ("Blur / pixelation", "Sharpness can't be judged reliably from the file alone."), ("Alt text accurately describes the image", "Needs a person (or vision model) to compare."),
                   ("Image placement/order is correct", "Needs your judgement of the section.")):
        R.cnv("Images" if "Alt" not in t else "Alt Text", t, why, manual=True)
    return info

def nearest_ratio(r):
    opts = {"16:9": 16/9, "3:2": 1.5, "4:3": 4/3, "1:1": 1.0, "2:1": 2.0, "3:4": .75, "9:16": 9/16, "5:4": 1.25}
    k = min(opts, key=lambda x: abs(opts[x] - r)); return f"≈{k}" if abs(opts[k] - r) < .06 else "non-standard"

def suggest_alt(fname, loc):
    toks = [t for t in re.split(r"[-_\s]+", fname) if re.fullmatch(r"[A-Za-z]{3,}", t)]
    if len(toks) >= 2 and not GENERIC_ALT.match(" ".join(toks)): return " ".join(toks).capitalize()
    m = re.search(r'"(.+)"', loc); return (m.group(1) if m else "Describe what the image shows")

# ---- links
def link_checks(R, soup, body, loc, base, net):
    host = urlparse(base).netloc.lower().removeprefix("www."); links = body.find_all("a", href=True); bad = 0; targets = {}; badset = set()
    ids = {e.get("id") for e in soup.find_all(id=True)} | {e.get("name") for e in soup.find_all("a", attrs={"name": True})}
    for a in links:
        before = bad
        h = a["href"].strip(); L = loc[id(a)]; txt = norm(a.get_text()) or (a.find("img") and "[image]") or ""
        if not h or h in ("#",) or h.lower().startswith("javascript:"): bad += 1; badset.add(id(a)); R.issue("Links", "Empty/invalid link", L, f'Link "{short(txt, 40)}" has href "{h or "(empty)"}".', "Link goes nowhere.", "Add the correct URL."); continue
        if h.startswith("#"):
            if h[1:] not in ids: bad += 1; badset.add(id(a)); R.issue("Links", "Broken anchor link", L, f'"{short(txt, 40)}" points to {h} which doesn\'t exist on the page.', "Jump link does nothing.", "Fix the anchor/ID."); continue
        if h.startswith(("mailto:", "tel:")): continue
        u = urljoin(base, h)
        if STAGING.search(u): bad += 1; R.issue("Links", "Staging/draft URL in link", L, f'"{short(txt, 40)}" → {u}', "Points to a non-public page.", "Replace with the live URL."); 
        if not txt: bad += 1; R.issue("Links", "Empty anchor text", L, f"Link to {u} has no visible text.", "Invisible/inaccessible link.", "Add anchor text or remove the link.")
        elif GENERIC_ANCHOR.match(txt) or re.match(r"^https?://", txt) and len(txt) > 40: bad += 1; R.issue("Links", "Poor anchor text", L, f'Anchor "{short(txt, 40)}" is generic or a raw URL.', "Checklist wants readable anchors.", "Use descriptive anchor text.")
        ext = urlparse(u).netloc.lower().removeprefix("www.") != host; blank = (a.get("target") or "") == "_blank"
        if ext and not blank: bad += 1; R.issue("Links", "External link opens in same tab", L, f'"{short(txt, 40)}" → {u}', "Checklist: external = new tab.", "Set 'Open in new tab'.")
        if not ext and blank: bad += 1; R.issue("Links", "Internal link opens in new tab", L, f'"{short(txt, 40)}" → {u}', "Checklist: internal = same tab.", "Turn off 'Open in new tab'.")
        if urlparse(u).scheme in ("http", "https"): targets.setdefault(u, []).append((L, txt))
        if bad > before: badset.add(id(a))
    R.agg("Links", "Link formatting/anchors/tabs", len(links), len(badset))
    urls = list(targets)[:80]
    if not urls: R.ok("Links", "No http(s) links to test", n=0); return
    if len(targets) > 80: R.cnv("Links", "Links beyond the first 80", "Only the first 80 unique links are tested per scan.")
    with ThreadPoolExecutor(8) as ex: res = dict(zip(urls, ex.map(lambda u: check_link(u) if safe_url(u) else {"error": "blocked"}, urls)))
    okc = 0
    for u, r in res.items():
        L, txt = targets[u][0]; ref = f'Link "{short(txt, 40)}"'
        if "error" in r:
            if r["error"] == "conn" and not net: R.cnv("Links", f"{short(u, 60)}", "This computer has no outbound internet, so the link can't be tested.", loc=L)
            elif r["error"] in ("timeout", "blocked"): R.cnv("Links", f"{short(u, 60)}", f"Could not test ({r['error']}).", loc=L)
            else: R.issue("Links", "Broken link", L, f'"{short(txt, 40)}" → {u} failed ({r["error"]}: server/domain unreachable or bad certificate).', "Dead link.", "Correct the URL or return to the writer.", ref=ref)
            continue
        st = r["status"]
        if st in (401, 403, 429, 999) or 500 <= st < 600: R.cnv("Links", f"{short(u, 60)}", f"Site answered HTTP {st} to an automated check (blocks bots or temporary error).", loc=L); continue
        if st >= 400: R.issue("Links", "Broken link", L, f'"{short(txt, 40)}" → {u} returns HTTP {st}.', "Readers hit an error page.", "Correct the URL or return to the writer.", ref=ref); continue
        if r["hops"] and urlparse(r["final"]).path.strip("/") == "" and urlparse(u).path.strip("/"): R.issue("Links", "Wrong destination (redirects to homepage)", L, f'{u} redirects to the homepage {r["final"]}.', "The page was removed/moved.", "Find the right page or remove the link.", ref=ref); continue
        if r["hops"]: R.issue("Links", "Redirecting link", L, f'{u} redirects ({r["first"]}, {r["hops"]} hop(s)) to {r["final"]}.', "Redirect problems slow/loss link value.", f"Link directly to {r['final']}.", ref=ref); continue
        okc += 1
    if okc: R.ok("Links", f"Links — {okc}/{len(urls)} return 200 with no redirect", n=okc)
    R.cnv("Links", "Link relevance / correct destination", "Whether a link is the right page for its anchor needs human judgement.", manual=True)

# ---- embeds, buttons, FAQ
def embed_faq_checks(R, soup, body, loc):
    bad = 0
    ifr = body.find_all(["iframe", "video", "embed"])
    for f in ifr:
        s = f.get("src") or f.get("data-src") or ""
        if not s: bad += 1; R.issue("Content", "Embed without source", loc[id(f)], f"<{f.name}> has no src.", "Embed is broken/blank.", "Re-insert the embed.")
    for p in body.find_all("p"):
        if re.fullmatch(r"https?://(www\.)?(youtube\.com/watch|youtu\.be/|vimeo\.com/)\S+", norm(p.get_text())) and not p.find("a"): bad += 1; R.issue("Content", "Video URL shown as text", loc[id(p)], f'"{short(p.get_text())}" is plain text, not an embed.', "Video doesn't play.", "Use an Embed block.")
    for a in body.select(".wp-block-button__link,a.button,a.btn"):
        if (a.get("href") or "#") in ("#", ""): bad += 1; R.issue("Content", "Button without link", loc[id(a)], f'Button "{short(a.get_text(), 30)}" has no URL.', "Dead button.", "Add the URL.")
    R.agg("Content", "Embeds & buttons", len(ifr) + len(body.select(".wp-block-button__link,a.button,a.btn")), bad) if (ifr or body.select(".wp-block-button__link")) and not bad else None
    if ifr: R.cnv("Content", "Embeds actually play", "Playback needs a real browser session.", manual=True)
    schema_qs = []; bad_json = 0
    for s in soup.find_all("script", type="application/ld+json"):
        try: data = json.loads(s.string or "")
        except Exception: bad_json += 1; continue
        stack = [data]
        while stack:
            d = stack.pop()
            if isinstance(d, list): stack += d
            elif isinstance(d, dict):
                if d.get("@type") == "Question" and d.get("name"): schema_qs.append(norm(re.sub("<[^>]+>", "", d["name"])))
                stack += [v for v in d.values() if isinstance(v, (dict, list))]
    vis = [norm(e.get_text()) for e in body.select("summary,.rank-math-question,.schema-faq-question,.wp-block-yoast-faq-block .schema-faq-question,.faq-question")]
    faq_h = next((h for h in body.find_all(re.compile(r"^h[2-3]$")) if re.search(r"faq|frequently asked", h.get_text(), re.I)), None)
    if not vis and faq_h:
        lvl = int(faq_h.name[1]) + 1; sib = faq_h.find_next_siblings()
        for e in sib:
            if re.fullmatch(r"h[1-6]", e.name) and int(e.name[1]) <= lvl - 1: break
            if e.name in (f"h{lvl}", "h4") and norm(e.get_text()).endswith("?"): vis.append(norm(e.get_text()))
    if bad_json: R.issue("SEO", "Invalid JSON-LD schema", "Page <head>/body", f"{bad_json} JSON-LD block(s) can't be parsed.", "Broken schema is ignored by Google.", "Re-generate the schema in the SEO plugin.")
    if schema_qs and not vis: R.issue("SEO", "FAQ schema without visible FAQ", "Page", f"Schema has {len(schema_qs)} question(s) but no FAQ was found on the page.", "Schema must match visible content.", "Add the FAQ or remove the schema.")
    elif schema_qs:
        miss = [q for q in vis if q.lower().rstrip("?") not in {s.lower().rstrip("?") for s in schema_qs}]; extra = [q for q in schema_qs if q.lower().rstrip("?") not in {v.lower().rstrip("?") for v in vis}]
        for q in miss: R.issue("SEO", "FAQ missing from schema", f'FAQ — "{short(q)}"', "Visible question isn't in the FAQ schema.", "Schema must match visible FAQs.", "Add it to the schema.")
        for q in extra: R.issue("SEO", "Schema question not visible", "FAQ schema", f'"{short(q)}" is in schema but not on the page.', "Schema must match visible FAQs.", "Add the visible Q&A or remove from schema.")
        if not miss and not extra: R.ok("SEO", f"FAQ schema — matches {len(vis)} visible FAQs", n=len(vis))
    elif vis: R.ok("SEO", f"FAQ — {len(vis)} visible Q&As; no schema present (checklist: only if provided)")
    else: R.ok("SEO", "FAQ — none on page (N/A)", n=0)

# ---- WordPress / SEO
def wp_seo_checks(R, soup, html, final, url):
    gen = soup.find("meta", attrs={"name": "generator"}); is_wp = "wp-content" in html or bool(gen and "wordpress" in (gen.get("content") or "").lower())
    if not is_wp: R.cnv("WordPress", "WordPress detection", "This doesn't look like a WordPress page; WordPress-specific checks may not apply.")
    p = urlparse(final); slug = [s for s in p.path.split("/") if s][-1] if p.path.strip("/") else ""
    host_bad = STAGING.search(p.netloc)
    if host_bad: R.issue("WordPress", "Staging/dev host in URL", "Page URL", f"Host is {p.netloc}.", "A non-production URL was scanned/published.", "Use the live domain.")
    if slug:
        prob = []
        if slug != slug.lower(): prob.append("has uppercase letters")
        if re.search(r"[_ %]|[^\w\-.%]", slug): prob.append("has underscores/spaces/special characters")
        if re.search(r"-\d$", slug): prob.append('ends in "-2" (WordPress added a number because the slug exists — duplicate article?)')
        if prob: R.issue("WordPress", "Slug problem", "URL slug", f'Slug "{slug}" ' + "; ".join(prob) + ".", "Slug should be clean, lowercase, hyphenated.", "Edit the slug in WordPress (and check for a duplicate post).")
        else: R.ok("WordPress", f'Slug — "{slug}" is clean')
    else: R.cnv("WordPress", "Slug", "The URL is a homepage/archive path, not a post slug.")
    cats = [norm(a.get_text()) for a in soup.select('a[rel~="category"],a[rel~="tag"],.cat-links a,.tags-links a')]
    bc = [c.replace("category-", "") for c in (soup.body.get("class") or []) if c.startswith("category-")] if soup.body else []
    if any(c.lower() == "uncategorized" for c in cats + bc): R.issue("WordPress", "Category is 'Uncategorized'", "Post meta", "Post is in Uncategorized.", "Category should match the brief.", "Assign the correct category.")
    R.cnv("WordPress", "Category & tags correct per brief", f'Detected on page: {", ".join(sorted(set(cats))) or "none visible"}. The brief isn\'t available to compare.', manual=True)
    ogi = soup.find("meta", property="og:image"); thumb = soup.select_one(".wp-post-image,.post-thumbnail img,.featured-image img")
    fu = (ogi.get("content") if ogi else None) or (thumb.get("src") if thumb else None)
    if not fu: R.issue("WordPress", "Featured image not detected", "Page", "No og:image or featured image found.", "Checklist: featured image must be set.", "Set the Featured Image.")
    else:
        r = fetch_image(urljoin(final, fu))
        if r.get("err"): R.issue("WordPress", "Featured image broken", "Featured image", f"{fu} failed: {r['err']}.", "Broken in shares and archives.", "Re-upload and re-set the featured image.")
        elif r.get("w"):
            ok = abs(r["w"] / r["h"] / (16 / 9) - 1) <= .03 and r["w"] >= 700
            (R.ok("WordPress", f"Featured image — {r['w']}×{r['h']}, 16:9, loads") if ok else R.issue("WordPress", "Featured image size/ratio", "Featured image", f"Featured image is {r['w']}×{r['h']} ({r['w']/r['h']:.2f}:1).", "Should be a sharp 16:9 image.", "Replace with a 16:9 image ≥700px wide."))
        else: R.cnv("WordPress", "Featured image dimensions", "Format not measurable.")
    R.cnv("WordPress", "Featured image is the correct/unblurred image", "Needs a visual check.", manual=True)
    ap = soup.find("meta", property="article:published_time")
    if ap: R.ok("WordPress", f"Published date detected: {ap.get('content')[:10]}")
    auth = soup.find("meta", attrs={"name": "author"}) or soup.select_one('[rel="author"],.author-name,.byline a')
    R.cnv("WordPress", "Correct author selected", f'Detected author: {norm((auth.get("content") if auth and auth.has_attr("content") else auth.get_text()) if auth else "") or "not detectable"}. The expected author isn\'t known to the tool.', manual=True)
    R.cnv("WordPress", "Draft/Scheduled/Published as instructed", "Live and public (HTTP 200) is confirmed; the intended schedule isn't known to the tool.", manual=True)
    t = norm(soup.title.get_text()) if soup.title else ""
    if not t: R.issue("SEO", "Missing <title>", "Page <head>", "No title tag.", "Search results show no title.", "Enter the meta title.")
    else: R.ok("SEO", f'Meta title present ({len(t)} characters)')
    md = soup.find("meta", attrs={"name": "description"}); d = norm(md.get("content", "")) if md else ""
    if not d: R.issue("SEO", "Missing meta description", "Page <head>", "No meta description found in the HTML.", "Checklist: SEO fields must be entered.", "Enter the provided meta description in the SEO plugin.")
    else: R.ok("SEO", f"Meta description present ({len(d)} characters)")
    can = soup.find("link", rel="canonical")
    if can and can.get("href") and STAGING.search(can["href"]): R.issue("SEO", "Canonical points to staging", "Page <head>", f"Canonical: {can['href']}.", "Google would index the wrong URL.", "Fix the canonical in the SEO plugin.")
    elif can and can.get("href") and urlparse(can["href"]).path.rstrip("/") != p.path.rstrip("/"): R.issue("SEO", "Canonical differs from this URL", "Page <head>", f"Canonical is {can['href']}.", "Page tells Google a different URL is the main one.", "Check the canonical setting.")
    R.cnv("SEO", "Meta title/description 'entered as provided'", "The provided copy isn't available to compare against.", manual=True)

# ---- mobile
def mobile_checks(R, rinfo, err, wanted):
    if not wanted: R.cnv("Mobile", "Mobile layout", "Mobile check was switched off for this scan."); return
    if not rinfo: R.cnv("Mobile", "Mobile layout (390px viewport)", f"Headless browser unavailable ({err}). Run `playwright install chromium` to enable it."); return
    vw, sw = rinfo["vw"], rinfo["scrollW"]; offs = rinfo["off"]; n_bad = 0
    offs = [o for o in offs if o["tag"] not in ("img", "table")]   # images/tables have their own checks
    for o in offs:
        n_bad += 1; w = f'<{o["tag"]}{("." + o["cls"].split()[0]) if o["cls"] else ""}>'
        R.issue("Mobile", "Element overflows the mobile screen", o["loc"] or "Outside the article body (header/sidebar/footer/theme)", f'{w}{(" “" + short(o["txt"], 30) + "”") if o["txt"] else ""} extends to {o["right"]}px on a {vw}px-wide screen.', "Causes sideways scrolling / cut-off content.", "Make it responsive (max-width:100%, wrapping), or use a scroll wrapper.")
    if sw > vw + 1 and not offs: R.issue("Mobile", "Page scrolls horizontally", "Page", f"Page is {sw}px wide in a {vw}px viewport; the culprit element couldn't be isolated.", "Sideways scrolling on phones.", "Inspect wide elements (tables, images, embeds).")
    elif sw <= vw + 1: R.ok("Mobile", f"Horizontal scrolling — none at {vw}px")
    for im in rinfo["imgs"]:
        if im["over"]: R.issue("Mobile", "Image overflows screen", im["loc"], f'Image displays {round(im["w"])}px wide on a {vw}px screen.', "Image is cut off on phones.", "Set max-width:100% / resize the image.", ref="Image")
    R.cnv("Mobile", "Overlapping elements / cut-off buttons", "Not detectable reliably by script; check in Preview → Mobile.", manual=True)

@app.before_request
def guard():
    pw = os.environ.get("APP_PASSWORD")          # set this on your host to keep the tool private
    if pw:
        a = request.authorization
        if not a or a.password != pw:
            return ("Login required", 401, {"WWW-Authenticate": 'Basic realm="Article Checker"'})

@app.route("/")
def index(): return send_from_directory("static", "index.html")

@app.route("/api/scan", methods=["POST"])
def api_scan():
    d = request.get_json(silent=True) or {}; u = (d.get("url") or "").strip()
    if not re.match(r"^https?://", u): return jsonify(error="Paste a full URL starting with http:// or https://"), 400
    try: return jsonify(scan(u, bool(d.get("render", True))))
    except Exception as e: return jsonify(error=f"Scan failed unexpectedly: {type(e).__name__}: {e}"), 500

if __name__ == "__main__":
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", 5000)), debug=False)
