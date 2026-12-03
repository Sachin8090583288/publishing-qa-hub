"""Framecheck Image Auditor — Render-ready, no database required.

The app fetches public article HTML server-side, discovers likely editorial images,
and produces a report using the same criteria used in the accompanying workflow:
heading/context, published alt text, DOM placement, exact 16:9, and a 2 MB cap.
Optional AI visual review is enabled only when OPENAI_API_KEY is set on the host.
"""
from __future__ import annotations

import base64
import io
import ipaddress
import json
import os
import re
import socket
import sys
import warnings
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Any, Iterable
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup, Tag
from flask import Flask, jsonify, render_template, request
from PIL import Image, ImageOps, UnidentifiedImageError

APP_NAME = "Framecheck Image Auditor"
USER_AGENT = "Mozilla/5.0 (compatible; FramecheckImageAuditor/1.0; +https://render.com)"
REQUEST_TIMEOUT = (8, 38)
MAX_REDIRECTS = 5
MAX_PAGE_BYTES = 5_000_000
MAX_IMAGE_BYTES = 15_000_000
IMAGE_SIZE_LIMIT = 2_000_000
MAX_EDITORIAL_IMAGES = 40
MAX_AI_IMAGES = 20
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_OPENAI_VISION_MODEL = "gpt-4o-mini"
Image.MAX_IMAGE_PIXELS = 50_000_000
warnings.simplefilter("error", Image.DecompressionBombWarning)

app = Flask(__name__)
app.config.update(MAX_CONTENT_LENGTH=32 * 1024, JSON_SORT_KEYS=False)


def _configured_vision_settings() -> tuple[bool, str, str]:
    """Return vision-provider configuration without ever returning the secret itself."""
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    model = os.getenv("OPENAI_VISION_MODEL", DEFAULT_OPENAI_VISION_MODEL).strip() or DEFAULT_OPENAI_VISION_MODEL
    base_url = os.getenv("OPENAI_BASE_URL", DEFAULT_OPENAI_BASE_URL).strip().rstrip("/") or DEFAULT_OPENAI_BASE_URL
    return bool(api_key), model, base_url


def _valid_provider_endpoint(value: str) -> bool:
    """Check endpoint syntax only; diagnostics never make a provider request."""
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    return bool(
        parsed.scheme == "https"
        and parsed.hostname
        and not parsed.username
        and not parsed.password
        and not parsed.query
        and not parsed.fragment
    )


def _provider_label(base_url: str) -> str:
    """Describe a configured provider without exposing a custom endpoint."""
    try:
        hostname = (urlsplit(base_url).hostname or "").lower()
    except ValueError:
        hostname = ""
    if hostname == "generativelanguage.googleapis.com":
        return "Gemini OpenAI-compatible endpoint"
    if hostname == "api.openai.com":
        return "OpenAI endpoint"
    return "Custom OpenAI-compatible endpoint"


def _deployment_diagnostics() -> dict[str, Any]:
    """Build a public, read-only readiness report with no credentials or logs."""
    ai_configured, model, base_url = _configured_vision_settings()
    endpoint_valid = _valid_provider_endpoint(base_url)
    render_service = os.getenv("RENDER_SERVICE_NAME", "").strip() or APP_NAME
    render_environment = os.getenv("RENDER_ENVIRONMENT", "").strip() or "Production"
    raw_commit = os.getenv("RENDER_GIT_COMMIT", "").strip()
    revision = raw_commit[:12] if re.fullmatch(r"[0-9a-fA-F]{7,64}", raw_commit) else None

    checks: list[dict[str, str]] = [
        {
            "id": "web-service",
            "title": "Web service",
            "status": "pass",
            "detail": "The Framecheck application and its Flask routes loaded successfully.",
            "action": "No action needed.",
        },
        {
            "id": "core-audit",
            "title": "Core image-audit engine",
            "status": "pass",
            "detail": "Public-URL scanning, source measurement, exact-ratio checks, and file-size checks are available without an AI key.",
            "action": "Run a normal article audit to test a specific publisher URL.",
        },
        {
            "id": "health-endpoint",
            "title": "Health endpoint",
            "status": "pass",
            "detail": "The lightweight /health endpoint is available for Render health checks.",
            "action": "No action needed.",
        },
    ]

    if not ai_configured:
        vision_check = {
            "id": "visual-review",
            "title": "Optional AI visual review",
            "status": "review",
            "detail": "No OPENAI_API_KEY is active on this running service. Core audits still work; visual relevance stays in manual-review mode.",
            "action": "Add a provider key in Render Environment, then save and deploy.",
        }
    elif not endpoint_valid:
        vision_check = {
            "id": "visual-review",
            "title": "Optional AI visual review",
            "status": "fail",
            "detail": "A provider key is present, but the configured endpoint is not a valid HTTPS URL.",
            "action": "Set OPENAI_BASE_URL to a complete HTTPS OpenAI-compatible endpoint and redeploy.",
        }
    else:
        vision_check = {
            "id": "visual-review",
            "title": "Optional AI visual review",
            "status": "pass",
            "detail": f"A provider key is configured for {_provider_label(base_url)} using the model {model[:80]}.",
            "action": "Run one short article audit with AI review selected to confirm provider quota and response access.",
        }
    checks.append(vision_check)

    has_configuration_issue = vision_check["status"] == "fail"
    generated_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return {
        "overall": {
            "status": "attention" if has_configuration_issue else "ready",
            "title": "Core audit is ready" if not has_configuration_issue else "Configuration needs attention",
            "detail": (
                "The core technical audit is available. Optional visual review is configured separately."
                if not has_configuration_issue
                else "The core audit remains available, but the optional visual-review configuration needs correction."
            ),
        },
        "generated_at": generated_at,
        "deployment": {
            "service": render_service[:120],
            "environment": render_environment[:80],
            "revision": revision or "Not exposed by host",
            "runtime": f"Python {sys.version_info.major}.{sys.version_info.minor}",
        },
        "vision": {
            "configured": ai_configured,
            "provider": _provider_label(base_url) if endpoint_valid else "Invalid endpoint configuration",
            "model": model[:80],
            "external_test": "Not run — this report never sends an image or spends API quota.",
        },
        "checks": checks,
        "privacy_note": "This read-only report never returns API keys, environment-variable values, article data, or Render platform logs.",
        "limitations": [
            "It reports application readiness only; it cannot read private Render build or runtime logs.",
            "It does not change deployment settings or automatically modify production code.",
            "A specific failed article audit should be retried from the homepage so its safe error message can be reviewed.",
        ],
    }


class AuditError(ValueError):
    """Expected client-facing audit error."""


class DownloadLimitError(AuditError):
    def __init__(self, message: str, declared_bytes: int | None = None):
        super().__init__(message)
        self.declared_bytes = declared_bytes


@dataclass
class FetchResult:
    data: bytes
    url: str
    content_type: str
    headers: dict[str, str]


def _public_http_url(value: str) -> str:
    """Validate an HTTP(S) URL and reject private/network-local destinations."""
    if not isinstance(value, str) or not value.strip():
        raise AuditError("Enter a public article URL.")
    value = value.strip()
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise AuditError("Enter a complete public HTTP or HTTPS URL.")
    if parsed.username or parsed.password:
        raise AuditError("URLs with embedded credentials are not allowed.")
    if parsed.port not in {None, 80, 443}:
        raise AuditError("Only standard public web ports are allowed.")
    try:
        records = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
        addresses = {item[4][0] for item in records}
    except socket.gaierror as exc:
        raise AuditError("The site host could not be resolved.") from exc
    if not addresses:
        raise AuditError("The site host could not be resolved.")
    for address in addresses:
        try:
            if not ipaddress.ip_address(address).is_global:
                raise AuditError("Only publicly reachable article URLs can be audited.")
        except ValueError as exc:
            raise AuditError("The site host could not be resolved safely.") from exc
    return value


def _safe_fetch(url: str, byte_limit: int, *, accept: str) -> FetchResult:
    """Fetch public content with redirect-by-redirect public-host validation."""
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        _public_http_url(current)
        try:
            response = requests.get(
                current,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": accept,
                    "Accept-Encoding": "identity",
                },
                allow_redirects=False,
                stream=True,
                timeout=REQUEST_TIMEOUT,
            )
        except requests.RequestException as exc:
            raise AuditError("The publisher could not be reached. Check that the URL is public and try again.") from exc
        try:
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("Location")
                if not location:
                    raise AuditError("The publisher returned a redirect without a destination.")
                current = urljoin(current, location)
                continue
            if response.status_code != 200:
                raise AuditError(f"The publisher returned HTTP {response.status_code}.")
            declared = response.headers.get("Content-Length")
            declared_bytes: int | None = None
            if declared:
                try:
                    declared_bytes = int(declared)
                except ValueError:
                    declared_bytes = None
            if declared_bytes is not None and declared_bytes > byte_limit:
                raise DownloadLimitError(
                    f"The resource is larger than the {byte_limit // 1_000_000} MB safety-download limit.",
                    declared_bytes,
                )
            chunks: list[bytes] = []
            size = 0
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                size += len(chunk)
                if size > byte_limit:
                    raise DownloadLimitError(
                        f"The resource is larger than the {byte_limit // 1_000_000} MB safety-download limit.",
                        size,
                    )
                chunks.append(chunk)
            if not chunks:
                raise AuditError("The publisher returned an empty response.")
            return FetchResult(
                data=b"".join(chunks),
                url=response.url,
                content_type=response.headers.get("Content-Type", ""),
                headers=dict(response.headers),
            )
        finally:
            response.close()
    raise AuditError("The URL redirected too many times.")


def _clean_url(value: str | None, page_url: str) -> str | None:
    if not value:
        return None
    value = value.strip()
    if not value or value.startswith("data:") or value.startswith("javascript:"):
        return None
    absolute = urljoin(page_url, value)
    parsed = urlsplit(absolute)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    return absolute


def _parse_srcset(value: str | None, page_url: str) -> list[tuple[int, str]]:
    candidates: list[tuple[int, str]] = []
    if not value:
        return candidates
    for item in value.split(","):
        parts = item.strip().split()
        if not parts:
            continue
        source = _clean_url(parts[0], page_url)
        if not source:
            continue
        width = 0
        if len(parts) > 1:
            match = re.fullmatch(r"(\d+)w", parts[-1])
            if match:
                width = int(match.group(1))
        candidates.append((width, source))
    return sorted(candidates, key=lambda pair: pair[0])


def _select_best_source(img: Tag, page_url: str) -> tuple[str | None, list[tuple[int, str]]]:
    native_srcset = _parse_srcset(img.get("data-lazy-srcset") or img.get("data-srcset") or img.get("srcset"), page_url)
    if native_srcset:
        return native_srcset[-1][1], native_srcset
    for attr in ("data-lazy-src", "data-src", "data-original", "src"):
        source = _clean_url(img.get(attr), page_url)
        if source:
            return source, native_srcset
    return None, native_srcset


def _webp_sources(img: Tag, page_url: str) -> list[tuple[int, str]]:
    picture = img.find_parent("picture")
    if picture:
        for source in picture.find_all("source"):
            if (source.get("type") or "").lower().split(";")[0].strip() == "image/webp":
                result = _parse_srcset(source.get("data-lazy-srcset") or source.get("data-srcset") or source.get("srcset"), page_url)
                if result:
                    return result
    return []


def _webp_variants(url: str) -> list[str]:
    parsed = urlsplit(url)
    path = parsed.path
    if path.lower().endswith(".webp"):
        return [url]
    root, extension = os.path.splitext(path)
    variants = [path + ".webp"]
    if extension:
        variants.append(root + ".webp")
    return [urlunsplit((parsed.scheme, parsed.netloc, candidate, parsed.query, parsed.fragment)) for candidate in variants]


def _asset_key(url: str) -> str:
    parsed = urlsplit(url)
    path = unquote(parsed.path).lower()
    path = re.sub(r"\.(jpe?g|png|gif|avif)\.webp$", r".\1", path)
    path = re.sub(r"-\d+x\d+(?=\.[a-z0-9]+$)", "", path)
    return f"{parsed.netloc.lower()}{path}"


def _node_inside(node: Tag, root: Tag) -> bool:
    return node is root or root in node.parents


def _joined_attributes(node: Tag) -> str:
    bits = [node.name or "", node.get("id", ""), " ".join(node.get("class", []))]
    return " ".join(str(bit).lower() for bit in bits if bit)


def _is_probably_non_editorial(img: Tag, source: str | None, root: Tag) -> bool:
    if img.find_parent(["noscript", "template", "svg", "button"]):
        return True
    # Inspect only ancestors inside the selected article root. A global body class such
    # as `wp-custom-logo` must not cause the article's real featured image to be dropped.
    nodes: list[Tag] = [img]
    for parent in img.parents:
        if not isinstance(parent, Tag):
            continue
        nodes.append(parent)
        if parent is root:
            break
    text = " ".join(_joined_attributes(node) for node in nodes)
    blocked = (
        "logo", "avatar", "gravatar", "comment", "related", "recommend", "footer", "sidebar",
        "social", "share", "cookie", "consent", "advert", "ad-slot", "adslot", "spinner", "loader",
        "placeholder", "emoji", "site-branding", "author-box", "e-loop-item", "loop-grid",
        "loop-container", "post-navigation",
    )
    if any(token in text for token in blocked):
        return True
    source_text = (source or "").lower()
    if any(token in source_text for token in ("logo", "avatar", "gravatar", "emoji", "placeholder", "spacer.gif")):
        return True
    width, height = img.get("width"), img.get("height")
    try:
        if width and height and int(width) <= 80 and int(height) <= 80 and not (img.get("alt") or "").strip():
            return True
    except ValueError:
        pass
    return False


def _article_image_nodes(root: Tag) -> list[Tag]:
    """Return the main body-image set plus a dedicated featured-image node when exposed.

    Elementor templates often place comments, author cards, and recommended-post loops
    inside the outer single-post wrapper. A theme-post-content widget is a more precise
    article-body boundary when one is present.
    """
    body_selectors = [
        ".elementor-widget-theme-post-content",
        "[itemprop='articleBody']",
        ".entry-content",
        ".post-content",
        ".article-content",
    ]
    body_nodes: list[Tag] = []
    seen_nodes: set[int] = set()
    for selector in body_selectors:
        for node in root.select(selector):
            if id(node) not in seen_nodes and node.find("img"):
                body_nodes.append(node)
                seen_nodes.add(id(node))
    if not body_nodes:
        return list(root.find_all("img"))

    result: list[Tag] = []
    seen_images: set[int] = set()
    for img in root.find_all("img"):
        if any(_node_inside(img, body) for body in body_nodes):
            result.append(img)
            seen_images.add(id(img))

    # Try to add the lead image when it sits outside the post-content widget.
    featured: Tag | None = None
    for img in root.find_all("img"):
        containers: list[Tag] = [img]
        for parent in img.parents:
            if isinstance(parent, Tag):
                containers.append(parent)
                if parent is root:
                    break
        marker = " ".join(_joined_attributes(node) for node in containers)
        if re.search(r"(?:post[-_])?featured[-_]?image|post-thumbnail|wp-post-image", marker, re.IGNORECASE):
            featured = img
            break
    if featured is not None and id(featured) not in seen_images:
        result.insert(0, featured)
    return result


def _content_root(soup: BeautifulSoup) -> Tag:
    selectors = [
        ".elementor-location-single",
        "article",
        "[itemprop='articleBody']",
        ".entry-content",
        ".post-content",
        ".article-content",
        "main",
    ]
    candidates: list[Tag] = []
    seen: set[int] = set()
    for selector in selectors:
        for node in soup.select(selector):
            if id(node) not in seen:
                candidates.append(node)
                seen.add(id(node))
    if not candidates:
        return soup.body or soup

    def score(node: Tag) -> float:
        text_length = len(node.get_text(" ", strip=True))
        image_count = len(node.find_all("img"))
        paragraph_count = len(node.find_all(["p", "li"]))
        has_h1 = 1 if node.find("h1") else 0
        return has_h1 * 200 + image_count * 30 + paragraph_count * 4 + min(text_length, 40_000) / 250

    return max(candidates, key=score)


def _find_title(root: Tag, soup: BeautifulSoup) -> tuple[str, Tag | None]:
    heading = root.find("h1") or soup.find("h1")
    if heading:
        title = heading.get_text(" ", strip=True)
        if title:
            return title, heading
    fallback = root.find(["h2", "h3"]) or soup.title
    if fallback:
        return fallback.get_text(" ", strip=True), fallback
    raise AuditError("No article heading could be found in the published HTML.")


def _nearest_heading(img: Tag, root: Tag, fallback: str) -> str:
    for candidate in img.find_all_previous(["h1", "h2", "h3", "h4", "h5", "h6"]):
        if _node_inside(candidate, root):
            text = candidate.get_text(" ", strip=True)
            if text:
                return text
    return fallback


def _nearby_copy(img: Tag, root: Tag) -> str:
    texts: list[str] = []
    for candidate in img.find_all_next(["p", "li"]):
        if not _node_inside(candidate, root):
            continue
        text = candidate.get_text(" ", strip=True)
        if text:
            texts.append(text)
        if len(" ".join(texts)) > 850 or len(texts) >= 3:
            break
    if not texts:
        for candidate in img.find_all_previous(["p", "li"]):
            if not _node_inside(candidate, root):
                continue
            text = candidate.get_text(" ", strip=True)
            if text:
                texts.append(text)
            if len(" ".join(texts)) > 850 or len(texts) >= 2:
                break
    return " ".join(texts)[:1000]


def _safe_json(url: str) -> Any:
    response = _safe_fetch(url, 1_500_000, accept="application/json,text/plain;q=0.9,*/*;q=0.8")
    try:
        return json.loads(response.data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AuditError("The publisher returned invalid JSON.") from exc


def _wordpress_featured_source(page_url: str, root: Tag, soup: BeautifulSoup) -> str | None:
    """Use WP REST media only when the post ID is exposed in the public markup."""
    post_id: str | None = None
    nodes: Iterable[Tag] = [root, soup.body] if soup.body else [root]
    for node in nodes:
        if not node:
            continue
        for class_name in node.get("class", []):
            match = re.fullmatch(r"post-(\d+)", class_name)
            if match:
                post_id = match.group(1)
                break
        if post_id:
            break
    if not post_id:
        return None
    parsed = urlsplit(page_url)
    api_root = f"{parsed.scheme}://{parsed.netloc}"
    try:
        post = _safe_json(f"{api_root}/wp-json/wp/v2/posts/{post_id}")
        media_id = post.get("featured_media") if isinstance(post, dict) else None
        if not media_id:
            return None
        media = _safe_json(f"{api_root}/wp-json/wp/v2/media/{int(media_id)}")
        source = media.get("source_url") if isinstance(media, dict) else None
        return _clean_url(source, page_url)
    except (AuditError, TypeError, ValueError):
        return None


def _inspect_image(url: str | None) -> dict[str, Any]:
    if not url:
        return {"available": False, "status": "unavailable", "error": "No image source was published."}
    try:
        fetched = _safe_fetch(url, MAX_IMAGE_BYTES, accept="image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8")
    except DownloadLimitError as exc:
        return {
            "available": False,
            "status": "too_large_to_scan",
            "url": url,
            "bytes": exc.declared_bytes,
            "error": str(exc),
        }
    except AuditError as exc:
        return {"available": False, "status": "error", "url": url, "error": str(exc)}
    try:
        image = Image.open(io.BytesIO(fetched.data))
        image_format = image.format or "Unknown"
        oriented = ImageOps.exif_transpose(image)
        width, height = oriented.size
        image.load()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        return {
            "available": False,
            "status": "unsupported",
            "url": fetched.url,
            "bytes": len(fetched.data),
            "content_type": fetched.content_type,
            "error": "The published file could not be decoded as a supported raster image.",
        }
    return {
        "available": True,
        "status": "ok",
        "url": fetched.url,
        "bytes": len(fetched.data),
        "width": width,
        "height": height,
        "format": image_format,
        "content_type": fetched.content_type,
        "_data": fetched.data,
    }


def _largest_webp(sources: list[tuple[int, str]], native_url: str | None) -> dict[str, Any]:
    candidates = sources or [(0, source) for source in _webp_variants(native_url)] if native_url else []
    seen: set[str] = set()
    errors: list[str] = []
    for nominal_width, source in sorted(candidates, key=lambda pair: pair[0], reverse=True):
        if source in seen:
            continue
        seen.add(source)
        item = _inspect_image(source)
        if item.get("available") and str(item.get("format", "")).upper() == "WEBP":
            item["published_width_label"] = nominal_width or None
            return item
        if item.get("status") not in {"error", "unavailable"}:
            errors.append(item.get("error", "not a WebP"))
    return {
        "available": False,
        "status": "not_published",
        "error": "No valid published WebP variant was found.",
        "attempts": len(seen),
        "details": errors[:2],
    }


def _public_asset(asset: dict[str, Any] | None) -> dict[str, Any] | None:
    if not asset:
        return None
    return {key: value for key, value in asset.items() if key != "_data"}


def _ratio_status(asset: dict[str, Any]) -> str:
    if not asset.get("available"):
        return "unknown"
    return "pass" if asset["width"] * 9 == asset["height"] * 16 else "fail"


def _size_status(asset: dict[str, Any], *, optional: bool = False) -> str:
    if asset.get("status") == "not_published" and optional:
        return "not_published"
    if asset.get("status") == "too_large_to_scan":
        return "fail"
    if not asset.get("available"):
        return "unknown"
    return "pass" if asset["bytes"] <= IMAGE_SIZE_LIMIT else "fail"


def _generic_alt(alt: str) -> bool:
    return alt.strip().lower() in {"", "image", "photo", "picture", "untitled", "img", "image description"}


def _baseline_relevance(alt: str) -> tuple[dict[str, str], dict[str, str]]:
    heading = {
        "status": "manual",
        "note": "Visual comparison is needed. Enable optional AI review or inspect the image against its heading and nearby copy.",
    }
    if not alt.strip():
        alt_result = {
            "status": "fail",
            "note": "No published alt text was found. Add a concise literal description of the visible image.",
        }
    elif _generic_alt(alt):
        alt_result = {
            "status": "review",
            "note": "The published alt text is generic. Replace it with a literal description after visual review.",
        }
    else:
        alt_result = {
            "status": "manual",
            "note": "Visual comparison is needed. Enable optional AI review or verify that the wording matches the image literally.",
        }
    return heading, alt_result


def _looks_like_small_label_graphic(row: dict[str, Any]) -> bool:
    """Filter obvious icon/label graphics while keeping normally described editorial photos.

    This deliberately uses several signals together: a small decoded source, a very
    short label-like alt (or empty alt), and no long descriptive wording. It is a
    heuristic, so the report scope always states that filtering is heuristic.
    """
    native = row.get("_native", {})
    if not native.get("available"):
        return False
    try:
        width, height = int(native["width"]), int(native["height"])
    except (KeyError, TypeError, ValueError):
        return False
    if max(width, height) > 900:
        return False
    words = re.findall(r"[\w’'-]+", row.get("alt", ""))
    if len(words) > 4:
        return False
    # A compact asset with a label such as "soil type" / "Mask group" is much more
    # likely to be a category icon than an editorial photo. Preserve longer alts.
    return True


def _image_data_uri(asset: dict[str, Any]) -> str:
    raw = asset.get("_data")
    if not raw:
        raise AuditError("The source image is not available for visual review.")
    try:
        image = Image.open(io.BytesIO(raw))
        image = ImageOps.exif_transpose(image).convert("RGB")
        image.thumbnail((1150, 1150), Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        image.save(buffer, "JPEG", quality=82, optimize=True)
    except Exception as exc:  # Pillow errors vary by source format.
        raise AuditError("The source image could not be prepared for AI visual review.") from exc
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _parse_model_json(content: str) -> dict[str, Any]:
    text = (content or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("No JSON object in model response")
    result = json.loads(text[start : end + 1])
    if not isinstance(result, dict):
        raise ValueError("Model response was not an object")
    return result


def _safe_ai_status(value: Any) -> str:
    candidate = str(value or "review").lower().strip()
    return candidate if candidate in {"pass", "review", "fail"} else "review"


def _ai_visual_review(row: dict[str, Any]) -> tuple[dict[str, str], dict[str, str], str | None]:
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise AuditError("OPENAI_API_KEY is not configured on this service.")
    _, model, base = _configured_vision_settings()
    context = row.get("nearby_copy") or "No nearby body copy was detected."
    alt_for_prompt = row["alt"] if row["alt"].strip() else "[No alt text published]"
    prompt = f"""You are a conservative editorial image auditor. Inspect the supplied image literally.

Published heading: {row['heading']}
Nearby article copy: {context}
Published alt text: {alt_for_prompt}

Return JSON only, with exactly these keys:
{{
  "heading_status": "pass" | "review" | "fail",
  "heading_note": "one concise evidence-based sentence",
  "alt_status": "pass" | "review" | "fail",
  "alt_note": "one concise evidence-based sentence",
  "suggested_alt": "literal replacement alt only when needed, otherwise empty"
}}

Use pass only when the image visibly supports the heading/copy or the alt is literally accurate. Use review when the match is plausible but uncertain. Do not invent ingredients, actions, people, locations, or objects that cannot be seen. If the alt is absent or generic, alt_status must be fail."""
    payload = {
        "model": model,
        "temperature": 0,
        "max_tokens": 450,
        "messages": [
            {"role": "system", "content": "Return valid JSON only. Be concise and conservative."},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": _image_data_uri(row["_native"]), "detail": "low"}},
                ],
            },
        ],
    }
    try:
        response = requests.post(
            f"{base}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=payload,
            timeout=(10, 70),
        )
        response.raise_for_status()
        body = response.json()
        content = body["choices"][0]["message"]["content"]
        parsed = _parse_model_json(content)
    except (requests.RequestException, KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise AuditError("The optional AI visual review could not be completed for this image.") from exc
    heading = {
        "status": _safe_ai_status(parsed.get("heading_status")),
        "note": str(parsed.get("heading_note") or "AI returned no heading-relevance explanation.").strip()[:700],
    }
    alt = {
        "status": _safe_ai_status(parsed.get("alt_status")),
        "note": str(parsed.get("alt_note") or "AI returned no alt-relevance explanation.").strip()[:700],
    }
    suggested = str(parsed.get("suggested_alt") or "").strip()[:700] or None
    return heading, alt, suggested


def _scan_one(row: dict[str, Any]) -> dict[str, Any]:
    native = _inspect_image(row["native_source"])
    webp = _largest_webp(row["webp_sources"], row["native_source"])
    rendition = None
    page_source = row.get("page_source")
    if row["is_featured"] and page_source and _asset_key(page_source) != _asset_key(row["native_source"]):
        rendition = _inspect_image(page_source)
    row["_native"] = native
    row["native"] = _public_asset(native)
    row["webp"] = _public_asset(webp)
    row["page_rendition"] = _public_asset(rendition)

    ratio_items = [native]
    if webp.get("available"):
        ratio_items.append(webp)
    if rendition and rendition.get("available"):
        ratio_items.append(rendition)
    ratio_states = [_ratio_status(item) for item in ratio_items]
    if "fail" in ratio_states:
        ratio_state = "fail"
    elif "unknown" in ratio_states:
        ratio_state = "unknown"
    else:
        ratio_state = "pass"
    row["dimensions"] = {
        "status": ratio_state,
        "note": "Exact 16:9 uses width × 9 = height × 16.",
    }

    size_items = [native]
    if webp.get("available") or webp.get("status") == "too_large_to_scan":
        size_items.append(webp)
    size_states = [_size_status(item, optional=(item is webp)) for item in size_items]
    if "fail" in size_states:
        size_state = "fail"
    elif "unknown" in size_states:
        size_state = "unknown"
    else:
        size_state = "pass"
    row["file_size"] = {
        "status": size_state,
        "note": "The size limit is 2,000,000 bytes per full native/original and largest valid published WebP file.",
    }
    heading_result, alt_result = _baseline_relevance(row["alt"])
    row["heading_relevance"] = heading_result
    row["alt_relevance"] = alt_result
    return row


def _make_candidates(soup: BeautifulSoup, root: Tag, page_url: str, title: str, h1: Tag | None) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    seen_assets: set[str] = set()
    for img in _article_image_nodes(root):
        page_source, native_srcset = _select_best_source(img, page_url)
        if not page_source or _is_probably_non_editorial(img, page_source, root):
            continue
        heading = _nearest_heading(img, root, title)
        # Builders sometimes keep comment and suggested-post cards inside the same
        # single-post wrapper. Their nearest heading exposes the non-editorial role.
        if re.search(r"\b(leave a reply|comments?|related|recommended|you may also like)\b", heading, re.IGNORECASE):
            continue
        key = _asset_key(page_source)
        if key in seen_assets:
            continue
        seen_assets.add(key)
        alt = img.get("alt")
        # Preserve the published value semantically, including an intentionally empty alt.
        alt = "" if alt is None else str(alt)
        candidates.append(
            {
                "heading": heading,
                "alt": alt,
                "nearby_copy": _nearby_copy(img, root),
                "page_source": page_source,
                "native_source": page_source,
                "native_srcset": native_srcset,
                "webp_sources": _webp_sources(img, page_url),
                "declared_width": img.get("width"),
                "declared_height": img.get("height"),
                "is_featured": False,
                "source_discovery": "largest-published-srcset" if native_srcset else "published-img-source",
                "ordinal": len(candidates) + 1,
            }
        )
        if len(candidates) >= MAX_EDITORIAL_IMAGES:
            break
    if not candidates:
        raise AuditError("No likely editorial images were found in the article HTML. The page may load images only with JavaScript, or its images may be blocked.")

    # In an article scope, the first remaining editorial image is normally the feature.
    candidates[0]["is_featured"] = True
    candidates[0]["heading"] = title
    wp_source = _wordpress_featured_source(page_url, root, soup)
    if wp_source:
        candidates[0]["native_source"] = wp_source
        candidates[0]["source_discovery"] = "WordPress featured-media original"
    for row in candidates:
        if row["is_featured"]:
            row["placement"] = {
                "status": "pass" if h1 else "review",
                "note": "Featured image detected in the article scope after the primary article heading." if h1 else "Likely featured image detected, but no H1 was found in the article scope.",
            }
        elif row["heading"]:
            row["placement"] = {
                "status": "pass",
                "note": f"Article-body image appears under the published heading “{row['heading']}”.",
            }
        else:
            row["placement"] = {
                "status": "review",
                "note": "The image is in article content, but no nearby preceding heading was detected.",
            }
    return candidates


def _strip_internal(row: dict[str, Any]) -> dict[str, Any]:
    clean = {key: value for key, value in row.items() if not key.startswith("_")}
    # Asset source candidate arrays are implementation evidence, not report noise.
    clean.pop("native_srcset", None)
    clean.pop("webp_sources", None)
    clean.pop("native_source", None)
    clean.pop("page_source", None)
    return clean


def audit_article(url: str, run_ai: bool) -> dict[str, Any]:
    page = _safe_fetch(url, MAX_PAGE_BYTES, accept="text/html,application/xhtml+xml;q=0.9,*/*;q=0.8")
    if "html" not in page.content_type.lower() and b"<html" not in page.data[:10_000].lower():
        raise AuditError("This URL did not return an HTML article page.")
    soup = BeautifulSoup(page.data, "html.parser")
    for node in soup.find_all(["script", "style", "noscript", "template"]):
        node.decompose()
    root = _content_root(soup)
    title, h1 = _find_title(root, soup)
    candidates = _make_candidates(soup, root, page.url, title, h1)

    rows: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=6) as executor:
        futures = {executor.submit(_scan_one, row): row["ordinal"] for row in candidates}
        for future in as_completed(futures):
            try:
                rows.append(future.result())
            except Exception as exc:  # Isolate a broken asset rather than losing an entire report.
                row = next(candidate for candidate in candidates if candidate["ordinal"] == futures[future])
                row["heading_relevance"], row["alt_relevance"] = _baseline_relevance(row["alt"])
                row["dimensions"] = {"status": "unknown", "note": "The image source could not be measured."}
                row["file_size"] = {"status": "unknown", "note": "The image source could not be measured."}
                row["native"] = {"available": False, "status": "error", "error": "The image could not be measured."}
                row["webp"] = {"available": False, "status": "error", "error": "The WebP variant could not be measured."}
                row["page_rendition"] = None
                row["scan_error"] = str(exc)[:300]
                rows.append(row)
    rows.sort(key=lambda item: item["ordinal"])
    small_graphics_filtered = [row for row in rows if _looks_like_small_label_graphic(row)]
    filtered_ids = {id(row) for row in small_graphics_filtered}
    rows = [row for row in rows if id(row) not in filtered_ids]
    if not rows:
        raise AuditError("Only likely decorative or icon-sized images were found after filtering; try an article with editorial images.")
    # Keep report numbering consecutive after decorative candidates are excluded.
    for ordinal, row in enumerate(rows, 1):
        row["ordinal"] = ordinal

    ai_available, _, _ = _configured_vision_settings()
    ai_message: str | None = None
    ai_reviewed = 0
    if run_ai and ai_available:
        for row in rows[:MAX_AI_IMAGES]:
            if not row.get("_native", {}).get("available"):
                continue
            try:
                heading, alt, suggested = _ai_visual_review(row)
                row["heading_relevance"] = heading
                row["alt_relevance"] = alt
                if suggested:
                    row["suggested_alt"] = suggested
                row["ai_reviewed"] = True
                ai_reviewed += 1
            except AuditError:
                row["ai_reviewed"] = False
                row["ai_error"] = "AI review was unavailable for this image; use the manual visual-review state."
        if len(rows) > MAX_AI_IMAGES:
            ai_message = f"AI visual review was limited to the first {MAX_AI_IMAGES} images to control third-party API usage."
    elif run_ai and not ai_available:
        ai_message = "AI visual review was requested, but OPENAI_API_KEY is not configured on this Render service."

    dimensions_failed = sum(1 for row in rows if row["dimensions"]["status"] == "fail")
    size_failed = sum(1 for row in rows if row["file_size"]["status"] == "fail")
    missing_alt = sum(1 for row in rows if not row["alt"].strip())
    manual_visual = sum(1 for row in rows if row["heading_relevance"]["status"] == "manual" or row["alt_relevance"]["status"] == "manual")
    report_rows = [_strip_internal(row) for row in rows]
    return {
        "app": APP_NAME,
        "article_title": title,
        "article_url": page.url,
        "ai_available": ai_available,
        "ai_requested": bool(run_ai),
        "ai_reviewed": ai_reviewed,
        "ai_message": ai_message,
        "scope_note": (
            "Likely editorial images inside the article scope; logos, avatars, related cards, icons, lazy-load duplicates, and obvious placeholders are filtered heuristically. "
            + (f"{len(small_graphics_filtered)} compact label/icon candidate(s) were excluded from the combined table." if small_graphics_filtered else "")
        ),
        "summary": {
            "image_count": len(report_rows),
            "dimensions_failed": dimensions_failed,
            "size_failed": size_failed,
            "missing_alt": missing_alt,
            "manual_visual": manual_visual,
            "small_graphics_filtered": len(small_graphics_filtered),
        },
        "images": report_rows,
    }


@app.get("/")
def index() -> str:
    ai_available, _, _ = _configured_vision_settings()
    return render_template("index.html", app_name=APP_NAME, ai_available=ai_available)


@app.get("/diagnostics")
def diagnostics() -> str:
    return render_template("diagnostics.html", app_name=APP_NAME)


@app.get("/api/diagnostics")
def api_diagnostics() -> Any:
    return jsonify(_deployment_diagnostics())


@app.get("/health")
def health() -> Any:
    return jsonify({"status": "ok", "service": APP_NAME})


@app.post("/api/audit")
def api_audit() -> Any:
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Send a JSON object with an article URL."}), 400
    url = payload.get("url")
    run_ai = bool(payload.get("aiReview", False))
    try:
        report = audit_article(str(url or ""), run_ai)
    except AuditError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception:
        app.logger.exception("Unexpected audit failure")
        return jsonify({"error": "The audit could not be completed. Try the URL again or use another public article."}), 500
    return jsonify(report)


if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port, debug=False)
