"""Unit tests for the merged-verdict logic in combine().

Covers: four-verdict model, partial coverage, page-vs-service errors,
fix-first completeness (manual/tips/site-wide), severity ordering,
and exact locations on every fix item.
"""

import sys

sys.path.insert(0, "/home/user/qa-hub")
from app import (combine, _err_kind, fix_area, sync_groups,  # noqa: E402
                 _sync_payload)


def qa_ok(verdict="Ready", counts=None, fix_first=None, manual=None, tips=None,
          site_wide=None, checks=None, score=95, title="Post title"):
    return {
        "ok": True, "verdict": verdict, "score": score, "title": title,
        "counts": counts or {"must": 0, "should": 0, "checks_passed": 10},
        "fix_first": fix_first or [], "manual": manual or [], "tips": tips or [],
        "site_wide": site_wide or [], "checks": checks or [],
        "checked_at": "2026-11-30 12:00 UTC",
    }


def frame_ok(summary=None, images=None):
    return {
        "summary": summary or {"image_count": 2, "dimensions_failed": 0,
                               "size_failed": 0, "missing_alt": 0},
        "images": images or [],
    }


def frame_img(**over):
    base = {
        "ordinal": 1, "is_featured": False, "heading": "Section A",
        "alt": "descriptive alt", "native": {"url": "https://x/img1.jpg", "width": 1280, "height": 720},
        "webp": {}, "page_rendition": {},
        "dimensions": {"status": "pass", "note": "exact 16:9"},
        "file_size": {"status": "pass", "note": "within limit"},
        "alt_relevance": {"status": "pass", "note": ""},
        "heading_relevance": {"status": "pass", "note": ""},
        "placement": {"status": "pass", "note": ""},
    }
    base.update(over)
    return base


# ----------------------------------------------------------------- verdicts
def test_both_clean_is_ready():
    m = combine(qa_ok(), frame_ok())
    assert m["label"] == "Ready" and m["combined"] == "pass"
    assert m["coverage"] == "2/2" and m["partial"] == []


def test_qa_needs_fixes_is_needs_fixes():
    m = combine(qa_ok("Needs fixes", counts={"must": 0, "should": 4}), frame_ok())
    assert m["label"] == "Needs Fixes"


def test_qa_not_ready_is_not_ready():
    m = combine(qa_ok("Not ready", counts={"must": 2, "should": 1}), frame_ok())
    assert m["label"] == "Not Ready"


def test_must_fix_forces_not_ready_even_if_verdict_ready():
    m = combine(qa_ok("Ready", counts={"must": 1, "should": 0}), frame_ok())
    assert m["label"] == "Not Ready"


def test_frame_size_fail_is_not_ready():
    s = {"image_count": 3, "dimensions_failed": 0, "size_failed": 1, "missing_alt": 0}
    m = combine(qa_ok(), frame_ok(s))
    assert m["label"] == "Not Ready"


def test_frame_dims_or_alt_warn_is_needs_fixes():
    s = {"image_count": 3, "dimensions_failed": 2, "size_failed": 0, "missing_alt": 1}
    m = combine(qa_ok(), frame_ok(s))
    assert m["label"] == "Needs Fixes"


def test_frame_all_pass_qa_ready_is_ready():
    m = combine(qa_ok(), frame_ok())
    assert m["label"] == "Ready"
    assert any("all image checks pass" in r for r in m["reasons"])


# ----------------------------------------------------------------- partial
def test_frame_down_qa_ready_is_partial():
    m = combine(qa_ok(), {"error": "Framecheck unreachable (ConnectTimeout)."})
    assert m["label"] == "Partial"
    assert m["partial"] == ["Framecheck"] and m["coverage"] == "1/2"
    assert any("Framecheck failed" in r for r in m["reasons"])


def test_qa_down_frame_warn_is_partial_not_needs_fixes():
    m = combine({"ok": False, "error": "Blog QA unreachable (Timeout)."},
                frame_ok({"image_count": 2, "dimensions_failed": 3,
                          "size_failed": 0, "missing_alt": 0}))
    assert m["label"] == "Partial"          # warn + missing tool => Partial
    assert m["partial"] == ["Blog QA"]


def test_partial_still_reports_hard_fail_as_not_ready():
    """One tool down must NOT hide a blocking issue found by the other."""
    m = combine(qa_ok("Not ready", counts={"must": 3, "should": 0}),
                {"error": "Framecheck unreachable (Timeout)."})
    assert m["label"] == "Not Ready"
    assert m["partial"] == ["Framecheck"]


def test_both_down_service_errors_is_partial():
    m = combine({"ok": False, "error": "Blog QA unreachable (Timeout)."},
                {"error": "Framecheck unreachable (Timeout)."})
    assert m["label"] == "Partial" and m["coverage"] == "0/2"
    assert sorted(m["partial"]) == ["Blog QA", "Framecheck"]


def test_dead_page_404_is_not_ready():
    m = combine({"ok": False, "error": "The page returned an error (HTTP 404)."},
                {"error": "The publisher returned HTTP 404."})
    assert m["label"] == "Not Ready"        # article itself failed -> not publishable
    assert m["coverage"] == "0/2"


def test_err_kind_classification():
    assert _err_kind("Blog QA unreachable (ConnectTimeout).") == "service"
    assert _err_kind("Blog QA returned a non-JSON response (HTTP 502).") == "service"
    assert _err_kind("The page returned an error (HTTP 404).") == "page"
    assert _err_kind("The publisher returned HTTP 410.") == "page"


def test_frame_zero_images_answer_is_not_partial():
    """Framecheck's 'no editorial images found' is a valid result, not an outage."""
    err = ("No likely editorial images were found in the article HTML. "
           "The page may load images only with JavaScript, or its images may be blocked.")
    m = combine(qa_ok("Needs fixes", counts={"must": 0, "should": 2}), {"error": err})
    assert m["label"] == "Needs Fixes"       # not Partial
    assert m["coverage"] == "2/2"
    assert m["partial"] == []
    assert any("no editorial images found" in r for r in m["reasons"])


def test_dead_page_has_actionable_fix_not_empty_list():
    m = combine({"ok": False, "error": "The page returned an error (HTTP 404)."},
                {"error": "The publisher returned HTTP 404."},
                url="https://x.com/missing-post/")
    assert m["label"] == "Not Ready"
    assert m["fix_total"] == 1
    fix = m["fixes"][0]
    assert fix["title"] == "Page not reachable"
    assert fix["location"] == "https://x.com/missing-post/"
    assert fix["level"] == "fail" and fix["how"]


def test_page_errors_are_not_reported_as_missing_tools():
    """A 404 means the tools answered; 'missing' is only for service outages."""
    m = combine({"ok": False, "error": "The page returned an error (HTTP 404)."},
                {"error": "The publisher returned HTTP 404."})
    assert m["partial"] == []
    assert m["label"] == "Not Ready"


# ----------------------------------------------------------------- fix list
def test_fix_list_includes_manual_tips_and_site_wide():
    qa = qa_ok(
        fix_first=[{"key": "a", "level": "warn", "check": "Links", "msg": "redirect",
                    "how": "update", "link": "https://x.com/p", "scope": "post", "rule": "link_redirect"}],
        manual=[{"key": "b", "level": "manual", "check": "Links", "msg": "blocked",
                 "how": "click it", "link": "https://x.com/m", "scope": "post", "rule": "link_blocked"}],
        tips=[{"key": "c", "level": "tip", "check": "Links", "msg": "noopener",
               "how": "add rel", "scope": "site", "rule": "link_noopener"}],
        site_wide=[{"key": "d", "level": "warn", "check": "Outline", "msg": "theme headings",
                    "how": "change tag", "scope": "site", "rule": "template_headings"}],
    )
    m = combine(qa, frame_ok())
    keys = {f["detail"] for f in m["fixes"]}
    assert "redirect" in keys and "blocked" in keys and "noopener" in keys and "theme headings" in keys
    assert m["fix_total"] == 4


def test_fix_list_dedupes_by_key():
    issue = {"key": "dup", "level": "warn", "check": "L", "msg": "m", "how": "h",
             "link": "https://x", "scope": "post", "rule": "r"}
    qa = qa_ok(fix_first=[dict(issue)],
               checks=[{"issues": [dict(issue)]}])   # same key appears twice
    m = combine(qa, frame_ok())
    assert m["fix_total"] == 1


def test_every_fix_has_location_and_severity():
    qa = qa_ok(fix_first=[{"key": "a", "level": "warn", "check": "Meta", "msg": "missing",
                           "how": "add", "scope": "post", "rule": "meta_missing"}])
    frame = frame_ok(images=[frame_img(
        dimensions={"status": "fail", "note": "not 16:9"},
        native={"url": "https://x/bad.jpg", "width": 680, "height": 364},
    )])
    m = combine(qa, frame)
    assert m["fixes"], "expected fixes"
    for f in m["fixes"]:
        assert f["level"] in ("fail", "warn", "manual", "tip"), f
        assert f["location"], f"missing location: {f}"
        assert f["detail"] and f["how"], f


def test_frame_fixes_located_by_image_url_and_heading():
    frame = frame_ok(images=[frame_img(
        heading="Reset Your Password",
        native={"url": "https://x/pw.jpg", "width": 680, "height": 364},
        dimensions={"status": "fail", "note": "not 16:9"},
        alt="",
        alt_relevance={"status": "manual", "note": ""},
    )])
    m = combine(qa_ok(), frame)
    locs = [f["location"] for f in m["fixes"]]
    assert all(l == "https://x/pw.jpg" for l in locs)
    titles = [f["title"] for f in m["fixes"]]
    assert any("not exact 16:9" in t for t in titles)
    assert any("missing alt" in t for t in titles)


def test_fix_ordering_blockers_first_then_priority():
    qa = qa_ok(
        tips=[{"key": "t", "level": "tip", "check": "T", "msg": "tipmsg", "how": "h", "scope": "site"}],
        fix_first=[{"key": "w", "level": "warn", "check": "W", "msg": "warnmsg", "how": "h",
                    "scope": "post", "rule": "r"}],
    )
    frame = frame_ok(images=[frame_img(
        file_size={"status": "fail", "note": "over limit"},
    )])
    m = combine(qa, frame)
    levels = [f["level"] for f in m["fixes"]]
    assert levels == sorted(levels, key=lambda l: {"fail": 0, "warn": 1, "manual": 2, "tip": 3}[l])
    assert levels[0] == "fail"              # oversized image blocker leads


def test_frame_down_still_lists_qa_fixes():
    m = combine(qa_ok(fix_first=[{"key": "a", "level": "warn", "check": "L", "msg": "m",
                                  "how": "h", "scope": "post", "rule": "r"}]),
                {"error": "Framecheck unreachable (Timeout)."})
    assert m["fix_total"] == 1              # QA fixes survive a Framecheck outage
    assert m["label"] == "Partial"


def test_qa_down_still_lists_frame_fixes():
    frame = frame_ok(images=[frame_img(dimensions={"status": "fail", "note": "x"})])
    m = combine({"ok": False, "error": "Blog QA unreachable (Timeout)."}, frame)
    assert m["fix_total"] >= 1
    assert m["label"] == "Partial"


def test_no_false_ready_when_frame_reports_zero_images():
    m = combine(qa_ok(), frame_ok({"image_count": 0, "dimensions_failed": 0,
                                   "size_failed": 0, "missing_alt": 0}))
    assert m["label"] == "Ready"
    assert any("no editorial images" in r for r in m["reasons"])


def test_location_from_message_filename():
    from app import _issue_location
    it = {"msg": "some-file-name.png: 320 KB even as WEBP (shown 859px wide).",
          "check": "Image quality", "rule": "img_heavy"}
    assert _issue_location(it) == "some-file-name.png"


def test_location_from_place_prefix():
    from app import _issue_location
    it = {"msg": "Comments: 2 headings that are not part of the article.",
          "check": "Heading outline", "rule": "template_headings"}
    assert _issue_location(it) == "Comments"


def test_location_prefers_link():
    from app import _issue_location
    it = {"link": "https://x.com/p", "msg": "file.png: heavy", "check": "C"}
    assert _issue_location(it) == "https://x.com/p"


def test_location_falls_back_to_check_name():
    from app import _issue_location
    it = {"msg": "SEO title is 85 characters; Google cuts titles off around 60.",
          "check": "Clear title / headline", "rule": "title_long"}
    assert _issue_location(it) == "Clear title / headline"


# ------------------------------------------------- checklist area grouping
def _img(feat=False, dim="pass", size="pass", alt="A description", alt_rel="pass"):
    return {"is_featured": feat, "alt": alt,
            "dimensions": {"status": dim}, "file_size": {"status": size},
            "alt_relevance": {"status": alt_rel}}


def _qa_check(name, status):
    return {"name": name, "status": status, "issues": []}


def test_fix_area_maps_every_rule():
    cases = {
        "link_broken": "links", "link_redirect": "links", "link_other_site": "links",
        "link_blocked": "links", "few_internal_links": "links",
        "img_heavy": "images", "img_low_res": "images",
        "img_alt_missing": "alt", "kw_missing_alt": "alt",
        "template_headings": "headings", "skipped_level": "headings",
        "vague_heading": "headings", "number_unclear": "headings",
        "title_long": "title", "tags_missing": "meta", "category_missing": "meta",
        "kw_missing_intro": "seo", "kw_missing_h2": "seo",
        "meta_description": "seo", "page_missing": "reachability",
    }
    for rule, want in cases.items():
        got = fix_area({"rule": rule, "title": "x"})
        assert got == want, f"{rule} → {got}, expected {want}"


def test_fix_area_uses_title_when_rule_empty():
    # Framecheck fixes carry no rule at all
    assert fix_area({"rule": "", "title": "Image 4: not exact 16:9"}) == "images"
    assert fix_area({"rule": "", "title": "Featured image: not exact 16:9"}) == "featured"
    assert fix_area({"rule": "", "title": "Alt text missing on image 2"}) == "alt"
    assert fix_area({"rule": "", "title": "Something else entirely"}) == "other"


def test_sync_groups_maps_qa_checks_to_areas():
    qa = {"ok": True, "checks": [
        _qa_check("All links work", "warn"),
        _qa_check("Clear title / headline", "pass"),
        _qa_check("H1 / H2 / H3 structure", "fail"),
        _qa_check("Heading outline & flow", "pass"),
        _qa_check("Author / date / category / tags", "pass"),
        _qa_check("URL / slug", "pass"),
        _qa_check("Meta description", "warn"),
        _qa_check("Formatting & content", "pass"),
        _qa_check("Featured image", "pass"),
        _qa_check("Image quality", "pass"),
    ]}
    g = sync_groups(qa, {}, {"fixes": []})
    assert g["links"]["covered"] and g["links"]["status"] == "Needs fix"
    assert g["title"]["status"] == "Pass"
    assert g["headings"]["status"] == "Fail"          # worst of the two heading checks
    assert g["meta"]["status"] == "Pass"
    assert g["url"]["status"] == "Pass"
    assert g["seo"]["status"] == "Needs fix"
    assert g["formatting"]["status"] == "Pass" and g["content"]["status"] == "Pass"
    assert g["featured"]["status"] == "Pass"


def test_sync_groups_never_invents_uncovered_areas():
    g = sync_groups({"ok": True, "checks": [_qa_check("All links work", "pass")]}, {}, {"fixes": []})
    for absent in ("tables", "faq", "video", "mobile", "lists", "wrapup"):
        assert absent not in g, f"{absent} must never be reported"
    assert g["links"]["status"] == "Pass"
    assert g["reachability"]["covered"]               # we always fetch the page


def test_sync_groups_framecheck_body_vs_featured():
    frame = {"summary": {"image_count": 2}, "images": [
        _img(feat=True, dim="pass"), _img(feat=False, dim="fail"),
    ]}
    g = sync_groups({}, frame, {"fixes": []})
    assert g["images"]["status"] == "Needs fix", g["images"]
    assert g["featured"]["status"] == "Pass", g["featured"]   # featured image is fine
    assert g["alt"]["status"] == "Pass"


def test_sync_groups_framecheck_featured_failure():
    frame = {"summary": {"image_count": 1}, "images": [_img(feat=True, dim="fail")]}
    g = sync_groups({}, frame, {"fixes": []})
    assert g["featured"]["status"] == "Needs fix"
    assert g["images"]["status"] == "Pass"            # no body-image problem


def test_sync_groups_alt_manual_gets_a_note():
    frame = {"summary": {"image_count": 1, "manual_visual": 1},
             "images": [_img(alt_rel="manual")]}
    g = sync_groups({}, frame, {"fixes": []})
    assert g["alt"]["status"] == "Check manually"
    assert g["alt"]["items"], "a flagged area must carry an explanatory note"
    assert "human eye" in g["alt"]["items"][0]["title"].lower() or "ai review" in g["alt"]["items"][0]["detail"].lower()


def test_sync_groups_missing_alt_is_needs_fix():
    frame = {"summary": {"image_count": 1, "missing_alt": 1}, "images": [_img(alt="")]}
    g = sync_groups({}, frame, {"fixes": []})
    assert g["alt"]["status"] == "Needs fix", g["alt"]


def test_sync_groups_zero_images_is_manual_not_fail():
    frame = {"summary": {"image_count": 0}, "images": []}
    g = sync_groups({}, frame, {"fixes": []})
    assert g["images"]["covered"]
    assert g["images"]["status"] == "Check manually"
    assert "javascript" in g["images"]["items"][0]["detail"].lower()


def test_sync_groups_summary_only_framecheck_report():
    # Framecheck gave counts but no per-image detail
    frame = {"summary": {"image_count": 4, "dimensions_failed": 2,
                         "size_failed": 0, "missing_alt": 1, "manual_visual": 3},
             "images": []}
    g = sync_groups({}, frame, {"fixes": []})
    assert g["images"]["covered"] and g["images"]["status"] == "Needs fix", g["images"]
    assert g["alt"]["status"] == "Needs fix"          # missing alt outranks manual
    assert "featured" not in g                        # no featured image reported


def test_sync_groups_fixes_bucket_and_count():
    merged = {"fixes": [
        {"rule": "link_broken", "level": "fail", "title": "All links work",
         "detail": "d", "how": "h", "location": "https://x/1", "scope": "post"},
        {"rule": "link_redirect", "level": "warn", "title": "All links work",
         "detail": "d", "how": "h", "location": "https://x/2", "scope": "post"},
        {"rule": "template_headings", "level": "warn", "title": "Heading outline & flow",
         "detail": "d", "how": "h", "location": "", "scope": "site"},
        {"rule": "vague_heading", "level": "tip", "title": "Heading outline & flow",
         "detail": "d", "how": "h", "location": "", "scope": "post"},
    ]}
    g = sync_groups({"ok": True, "checks": []}, {}, merged)
    assert g["links"]["fail"] == 1 and g["links"]["warn"] == 1
    assert g["links"]["status"] == "Fail"
    assert len(g["links"]["items"]) == 2
    assert g["links"]["items"][0]["location"] == "https://x/1"
    assert g["headings"]["warn"] == 1 and g["headings"]["tip"] == 1
    assert g["headings"]["status"] == "Needs fix"     # a tip never raises severity


def test_sync_groups_items_capped_at_six():
    merged = {"fixes": [{"rule": "link_redirect", "level": "warn", "title": "All links work",
                         "detail": "d", "how": "h", "location": f"https://x/{i}", "scope": "post"}
                        for i in range(20)]}
    g = sync_groups({"ok": True, "checks": []}, {}, merged)
    assert g["links"]["warn"] == 20
    assert len(g["links"]["items"]) == 6


def test_sync_groups_page_failure_only_touches_reachability():
    merged = {"fixes": [{"rule": "page_missing", "level": "fail", "title": "Page not reachable",
                         "detail": "HTTP 404", "how": "Open the URL.", "location": "https://x/404",
                         "scope": "post"}]}
    g = sync_groups({"ok": False, "error": "HTTP 404"}, {"error": "HTTP 404"}, merged)
    assert list(g) == ["reachability"], list(g)
    assert g["reachability"]["status"] == "Fail"
    assert g["reachability"]["items"][0]["level"] == "fail"


def test_sync_groups_flagged_area_without_items_gets_fallback_note():
    # QA says links are bad but the capped fix list has no link entry
    qa = {"ok": True, "checks": [_qa_check("All links work", "warn")]}
    g = sync_groups(qa, {}, {"fixes": []})
    assert g["links"]["status"] == "Needs fix"
    assert len(g["links"]["items"]) == 1
    assert g["links"]["items"][0]["title"] == "Link problems reported"
    assert g["links"]["items"][0]["how"]


def test_sync_payload_carries_groups_and_legacy_keys():
    row = {
        "id": 7, "url": "https://site.com/post/", "title": "Post",
        "verdict": "Needs Fixes", "score": 90, "coverage": "2/2",
        "checked_at": "2026-11-30 21:00 UTC", "fix_total": 3,
        "qa_json": '{"ok": true, "checks": [{"name": "All links work", "status": "warn"}]}',
        "frame_json": '{"summary": {"image_count": 1}, "images": []}',
        "merged_json": '{"reasons": ["Blog QA: Needs fixes"], "fixes": []}',
    }
    p = _sync_payload(row)
    for key in ("run_id", "url", "title", "verdict", "score", "coverage",
                "checked_at", "reasons", "fixes", "fix_total", "groups"):
        assert key in p, f"payload missing {key}"
    assert p["run_id"] == 7 and p["fix_total"] == 3
    assert p["groups"]["links"]["status"] == "Needs fix"
    assert p["groups"]["images"]["covered"] is True


def test_sync_payload_survives_empty_json_columns():
    p = _sync_payload({"id": 1, "url": "https://x/", "qa_json": "", "frame_json": "",
                       "merged_json": "", "verdict": "Partial"})
    assert p["groups"]["reachability"]["covered"]
    assert p["fixes"] == [] and p["reasons"] == []


# ------------------------------------------------- malformed href handling
def test_clean_url_strips_wrap_whitespace():
    from app import _clean_url
    raw = "https://www.wpbeginner.com/beginners-guide/how-to-add-trust-badges-to-ch  eckout-pages-in-wordpress/"
    assert _clean_url(raw) == ("https://www.wpbeginner.com/beginners-guide/"
                               "how-to-add-trust-badges-to-checkout-pages-in-wordpress/")
    assert _clean_url("https://x.com/a\nb") == "https://x.com/ab"


def test_clean_url_collapses_duplicated_host():
    from app import _clean_url
    raw = "https://www.wpbeginner.com/  /www.wpbeginner.com/beginners-guide/lead-generation-in-wordpress/"
    assert _clean_url(raw) == "https://www.wpbeginner.com/beginners-guide/lead-generation-in-wordpress/"
    # case-insensitive host duplicate, and a bare duplicate with no path
    assert _clean_url("https://A.com//a.com/x/") == "https://A.com/x/"
    assert _clean_url("https://a.com//a.com") == "https://a.com"


def test_clean_url_leaves_non_urls_alone():
    from app import _clean_url
    for s in ("H1 / H2 / H3 structure", "logo.png", "Table of contents", "", None):
        assert _clean_url(s) == ("" if s is None else s), s
    # ordinary URLs must not be altered
    ok = "https://site.com/blog/post-name/?utm_source=x#frag"
    assert _clean_url(ok) == ok


def test_href_is_malformed_detection():
    from app import _href_is_malformed
    assert _href_is_malformed("https://x.com/a  b")
    assert _href_is_malformed("https://x.com/a\nb")
    assert not _href_is_malformed("https://x.com/ab")
    assert not _href_is_malformed("H1 / H2 / H3 structure")   # not a URL
    assert not _href_is_malformed("")


def _qa_with_link_issue(link, msg=None, how="Update the link."):
    issue = {"key": "link_broken:1", "level": "fail", "rule": "link_broken",
             "link": link, "scope": "post",
             "msg": msg or (f"Broken internal link \u201cbadges\u201d (page not found, HTTP 404): {link}"),
             "how": how}
    return qa_ok(verdict="Not ready", counts={"must": 1, "should": 0, "checks_passed": 9},
                 fix_first=[issue],
                 checks=[{"name": "All links work", "status": "fail", "issues": [issue]}])


def test_malformed_href_fix_points_at_the_anchor():
    from app import _qa_fixes
    raw = "https://site.com/guide/how-to-add-trust-badges-to-ch  eckout-pages/"
    fixes, _ = _qa_fixes(_qa_with_link_issue(raw))
    f = next(x for x in fixes if x["rule"] == "link_broken")
    clean = "https://site.com/guide/how-to-add-trust-badges-to-checkout-pages/"
    assert f["location"] == clean, f["location"]
    assert "line break" in f["detail"] and clean in f["detail"], f["detail"]
    assert "href" in f["how"], f["how"]
    assert "\u00a0" not in f["detail"] and "  " not in f["location"]
    # the mangled address must not survive anywhere in the fix
    assert raw not in f["detail"] and raw != f["location"]
    assert f["level"] == "fail"          # still a blocker for readers


def test_well_formed_broken_link_fix_is_unchanged():
    from app import _qa_fixes
    link = "https://site.com/guide/missing-page/"
    msg = "Broken internal link \u201cx\u201d (page not found, HTTP 404, checked twice): " + link
    fixes, _ = _qa_fixes(_qa_with_link_issue(link, msg=msg, how="Update or remove the link."))
    f = next(x for x in fixes if x["rule"] == "link_broken")
    assert f["location"] == link
    assert f["detail"] == msg                     # untouched
    assert f["how"] == "Update or remove the link."
    assert "line break" not in f["detail"]


def test_malformed_href_survives_combine_and_grouping():
    raw = "https://site.com/a/bro  ken-link/"
    merged = combine(_qa_with_link_issue(raw), frame_ok(), url="https://site.com/post/")
    f = next(x for x in merged["fixes"] if x["rule"] == "link_broken")
    assert f["location"] == "https://site.com/a/broken-link/"
    assert fix_area(f) == "links"
    g = sync_groups({"ok": True, "checks": []}, {}, merged)
    assert g["links"]["status"] == "Fail"
    assert "broken-link" in g["links"]["items"][0]["location"]


if __name__ == "__main__":
    import traceback

    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    passed = failed = 0
    for name, fn in tests:
        try:
            fn()
            passed += 1
            print(f"  PASS  {name}")
        except Exception:
            failed += 1
            print(f"  FAIL  {name}")
            traceback.print_exc()
    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
