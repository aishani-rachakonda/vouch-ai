"""External fact-checking tools for the Investigator agent.

Each tool returns a small JSON-able dict. Tools never raise: failures come back as
{"ok": false, "error": ...} so the agent can reason about missing evidence.

  lookup_domain         RDAP registration record: when the domain was created, status
  check_url_reputation  Google Web Risk: is this URL flagged as phishing/malware?
  web_search            Gemini + Google Search: complaints, official site, reviews
  fetch_page            Read a public web page as text (title, contact, payment notes)
  decode_vin            NHTSA vPIC: what vehicle a VIN belongs to
  reverse_image_search  Cloud Vision: where else on the web a listing photo appears
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import html
import json
import os
import re
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx

from app.config import get_settings
from app.llm_client import GeminiLLMClient, TokenUsageAccumulator
from app.netguard import UnsafeURL, normalize_url, safe_get

# Second-level public suffixes common in our data; good enough to find the registrable domain.
_TWO_LEVEL_SUFFIXES = {
    "co.uk", "org.uk", "ac.uk", "com.au", "net.au", "org.au", "co.nz", "com.br", "com.mx",
    "co.za", "co.in", "co.jp", "com.cn", "com.sg", "com.hk", "com.tr", "com.ng", "com.ph",
}

_VIN_RE = re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b")
_URL_RE = re.compile(
    r"(?i)\b((?:https?://)?(?:[a-z0-9-]+\.)+[a-z]{2,24}(?:/[^\s<>\"')\]]*)?)"
)
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE_RE = re.compile(r"(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}")

# File-like endings and common non-domain tokens that the URL regex would otherwise catch.
_NOT_DOMAIN_TLDS = {"jpg", "jpeg", "png", "gif", "webp", "pdf", "txt", "html", "htm", "php", "js", "css"}


def registrable_domain(url_or_host: str) -> Optional[str]:
    try:
        host = urlparse(normalize_url(url_or_host)).hostname or ""
    except UnsafeURL:
        return None
    host = host.lower().strip(".")
    if host.startswith("www."):
        host = host[4:]
    parts = host.split(".")
    if len(parts) < 2 or parts[-1] in _NOT_DOMAIN_TLDS:
        return None
    if ".".join(parts[-2:]) in _TWO_LEVEL_SUFFIXES and len(parts) >= 3:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def find_urls(text: str) -> List[str]:
    out: List[str] = []
    for m in _URL_RE.finditer(text or ""):
        cand = m.group(1).rstrip(".,;:!?")
        if "@" in text[max(0, m.start() - 1):m.start()]:
            continue  # part of an email address
        if registrable_domain(cand) and cand not in out:
            out.append(cand)
    return out[:10]


def find_vins(text: str) -> List[str]:
    found = []
    for m in _VIN_RE.finditer((text or "").upper()):
        v = m.group(0)
        if any(c.isdigit() for c in v) and any(c.isalpha() for c in v) and v not in found:
            found.append(v)
    return found[:3]


# ---------------------------------------------------------------------------
# lookup_domain (RDAP)
# ---------------------------------------------------------------------------

async def lookup_domain(domain: str, transport: Optional[httpx.AsyncBaseTransport] = None) -> Dict[str, Any]:
    d = registrable_domain(domain)
    if not d:
        return {"ok": False, "error": f"not a domain: {domain!r}"}
    kwargs: Dict[str, Any] = {"timeout": httpx.Timeout(10.0), "follow_redirects": True}
    if transport is not None:
        kwargs["transport"] = transport
    try:
        async with httpx.AsyncClient(**kwargs) as client:
            resp = await client.get(f"https://rdap.org/domain/{d}", headers={"Accept": "application/rdap+json"})
    except Exception as exc:
        return {"ok": False, "domain": d, "error": f"RDAP request failed: {type(exc).__name__}"}
    if resp.status_code == 404:
        return {"ok": True, "domain": d, "found": False,
                "note": "No RDAP record: the domain may be unregistered, expired, or its registry has no RDAP."}
    if resp.status_code >= 400:
        return {"ok": False, "domain": d, "error": f"RDAP HTTP {resp.status_code}"}
    try:
        data = resp.json()
    except ValueError:
        return {"ok": False, "domain": d, "error": "RDAP returned non-JSON"}
    events = {e.get("eventAction"): e.get("eventDate") for e in data.get("events", []) if isinstance(e, dict)}
    registered = events.get("registration")
    age_days = None
    if registered:
        try:
            when = dt.datetime.fromisoformat(registered.replace("Z", "+00:00"))
            age_days = (dt.datetime.now(dt.timezone.utc) - when).days
        except ValueError:
            pass
    registrar = None
    for ent in data.get("entities", []) or []:
        if "registrar" in (ent.get("roles") or []):
            vcard = ent.get("vcardArray") or []
            for item in (vcard[1] if len(vcard) > 1 else []):
                if item and item[0] == "fn":
                    registrar = item[3]
    return {
        "ok": True, "domain": d, "found": True,
        "registered": (registered or "")[:10] or None,
        "age_days": age_days,
        "expires": (events.get("expiration") or "")[:10] or None,
        "status": data.get("status", []),
        "registrar": registrar,
    }


# ---------------------------------------------------------------------------
# check_url_reputation (Google Web Risk)
# ---------------------------------------------------------------------------

async def check_url_reputation(url: str, transport: Optional[httpx.AsyncBaseTransport] = None) -> Dict[str, Any]:
    key = get_settings().web_risk_api_key
    if not key:
        return {"ok": False, "error": "Web Risk is not configured (WEB_RISK_API_KEY)."}
    try:
        target = normalize_url(url)
    except UnsafeURL as exc:
        return {"ok": False, "error": str(exc)}
    params = [("uri", target), ("threatTypes", "MALWARE"), ("threatTypes", "SOCIAL_ENGINEERING"),
              ("threatTypes", "UNWANTED_SOFTWARE")]
    kwargs: Dict[str, Any] = {"timeout": httpx.Timeout(10.0)}
    if transport is not None:
        kwargs["transport"] = transport
    try:
        async with httpx.AsyncClient(**kwargs) as client:
            resp = await client.get("https://webrisk.googleapis.com/v1/uris:search", params=params,
                                     headers={"x-goog-api-key": key})
        if resp.status_code >= 400:
            return {"ok": False, "url": target, "error": f"Web Risk HTTP {resp.status_code}"}
        threat = (resp.json() or {}).get("threat") or {}
        return {"ok": True, "url": target, "flagged": bool(threat), "threat_types": threat.get("threatTypes", [])}
    except Exception as exc:
        return {"ok": False, "url": target, "error": f"Web Risk request failed: {type(exc).__name__}"}


# ---------------------------------------------------------------------------
# web_search (Gemini grounded search)
# ---------------------------------------------------------------------------

_SEARCH_PROMPT = """You are a research tool. Search the web for the query and report what the sources actually say, briefly and factually.
Report: whether the business/website seems to exist and since when, its official website if found, its physical address if found, and any complaints, fraud warnings, or scam reports about it (say which sources).
If the results are about a DIFFERENT business with a similar name, say so explicitly.
If you find nothing relevant, say "No relevant results."
Do not speculate beyond the sources. Plain text, at most 150 words."""


async def web_search(
    query: str,
    *,
    llm: GeminiLLMClient,
    usage: TokenUsageAccumulator,
    exclude_domains: Optional[List[str]] = None,
) -> Dict[str, Any]:
    q = (query or "").strip()[:300]
    if not q:
        return {"ok": False, "error": "empty query"}
    excl = [d.strip().lower() for d in (exclude_domains or []) if d.strip()]
    full_q = q + "".join(f" -site:{d}" for d in excl)
    prompt = f"Query: {full_q}"
    if excl:
        prompt += "\nDo not use information from these sites: " + ", ".join(excl)
    try:
        text, sources = await llm.search_text(system_prompt=_SEARCH_PROMPT, user_prompt=prompt, usage=usage)
    except Exception as exc:
        return {"ok": False, "query": q, "error": f"search failed: {type(exc).__name__}"}
    kept = [s for s in sources if not any(d in (s.get("title") or "").lower() for d in excl)]
    return {"ok": True, "query": q, "summary": text[:1200], "sources": kept[:6], "excluded_domains": excl}


# ---------------------------------------------------------------------------
# fetch_page
# ---------------------------------------------------------------------------

class _TextExtractor(HTMLParser):
    _SKIP = {"script", "style", "noscript", "svg", "template", "iframe"}

    def __init__(self) -> None:
        super().__init__()
        self.title: List[str] = []
        self.text: List[str] = []
        self.links: List[str] = []
        self._skip_depth = 0
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag == "title":
            self._in_title = True
        elif tag == "a":
            href = dict(attrs).get("href") or ""
            if href.startswith(("http://", "https://", "/", "mailto:", "tel:")):
                self.links.append(href)
        if tag in ("p", "div", "br", "li", "h1", "h2", "h3", "tr", "section"):
            self.text.append("\n")

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip_depth:
            self._skip_depth -= 1
        elif tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._skip_depth:
            return
        if self._in_title:
            self.title.append(data)
        else:
            self.text.append(data)


async def fetch_page(url: str, transport: Optional[httpx.AsyncBaseTransport] = None) -> Dict[str, Any]:
    try:
        resp, final_url = await safe_get(url, timeout_s=10.0, transport=transport)
    except UnsafeURL as exc:
        return {"ok": False, "url": url, "error": f"refused: {exc}"}
    except Exception as exc:
        return {"ok": False, "url": url, "error": f"unreachable ({type(exc).__name__})"}
    ctype = resp.headers.get("content-type", "")
    if "html" not in ctype and "text" not in ctype:
        return {"ok": True, "url": url, "final_url": final_url, "http_status": resp.status_code,
                "content_type": ctype, "text": "", "note": "not an HTML page"}
    parser = _TextExtractor()
    try:
        parser.feed(resp.text)
    except Exception:
        pass
    text = html.unescape(re.sub(r"[ \t\r\f\v]+", " ", "".join(parser.text)))
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    final_domain = registrable_domain(final_url)
    return {
        "ok": True,
        "url": url,
        "final_url": final_url,
        "redirected_to_other_domain": final_domain != registrable_domain(url),
        "http_status": resp.status_code,
        "title": html.unescape("".join(parser.title)).strip()[:200],
        "text": text[:4000],
        "text_length": len(text),
        "emails": sorted(set(_EMAIL_RE.findall(text)))[:5],
        "phone_numbers_found": len(set(_PHONE_RE.findall(text))),
        "internal_link_count": sum(1 for h in parser.links if h.startswith("/") or (final_domain and final_domain in h)),
    }


# ---------------------------------------------------------------------------
# decode_vin (NHTSA vPIC)
# ---------------------------------------------------------------------------

async def decode_vin(vin: str, transport: Optional[httpx.AsyncBaseTransport] = None) -> Dict[str, Any]:
    v = (vin or "").strip().upper()
    if not _VIN_RE.fullmatch(v):
        return {"ok": False, "vin": v, "error": "not a 17-character VIN"}
    kwargs: Dict[str, Any] = {"timeout": httpx.Timeout(10.0)}
    if transport is not None:
        kwargs["transport"] = transport
    try:
        async with httpx.AsyncClient(**kwargs) as client:
            resp = await client.get(f"https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/{v}", params={"format": "json"})
        row = (resp.json().get("Results") or [{}])[0]
    except Exception as exc:
        return {"ok": False, "vin": v, "error": f"vPIC request failed: {type(exc).__name__}"}
    err_code = str(row.get("ErrorCode") or "")
    return {
        "ok": True, "vin": v,
        "valid": err_code.split(",")[0].strip() == "0",
        "year": row.get("ModelYear") or None, "make": row.get("Make") or None,
        "model": row.get("Model") or None, "trim": row.get("Trim") or None,
        "body": row.get("BodyClass") or None,
        "decoder_note": (row.get("ErrorText") or "")[:200],
    }


# ---------------------------------------------------------------------------
# reverse_image_search (Google Cloud Vision Web Detection)
# ---------------------------------------------------------------------------

# Hosts where a matching photo can't be attributed to anyone (anyone can repost there).
SOCIAL_HOSTS = re.compile(
    r"(^|\.)(facebook|instagram|tiktok|youtube|twitter|x|reddit|threads|tumblr|vk)\.com$|(^|\.)pinterest\.")


def _host(url: str) -> str:
    h = (urlparse(url or "").hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


async def _image_bytes(image: str, transport: Optional[httpx.AsyncBaseTransport] = None) -> Optional[bytes]:
    if image.startswith("data:"):
        try:
            return base64.b64decode(image.split(",", 1)[1])
        except Exception:
            return None
    try:
        resp, _ = await safe_get(image, timeout_s=15.0, transport=transport)
        return resp.content if resp.status_code == 200 else None
    except Exception:
        return None


async def reverse_image_search(image: str, transport: Optional[httpx.AsyncBaseTransport] = None) -> Dict[str, Any]:
    """Where else on the web does this exact photo appear? (Cloud Vision Web Detection, cached per photo.)

    `image` is a data URI or a public image URL. Returns pages with the same photo, split into exact
    matches and look-alikes, with social-media pages listed separately because they can't be attributed.
    """
    settings = get_settings()
    if not settings.vision_api_key:
        return {"ok": False, "error": "reverse image search is not configured"}
    data = await _image_bytes(image, transport=transport)
    if not data:
        return {"ok": False, "error": "could not read the image"}
    digest = hashlib.sha1(data).hexdigest()
    cache_file = os.path.join(settings.vision_cache_dir, f"{digest}.json")
    if os.path.exists(cache_file):
        try:
            with open(cache_file, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    body = {"requests": [{"image": {"content": base64.b64encode(data).decode()},
                          "features": [{"type": "WEB_DETECTION", "maxResults": 30}]}]}
    kwargs: Dict[str, Any] = {"timeout": httpx.Timeout(30.0)}
    if transport is not None:
        kwargs["transport"] = transport
    try:
        async with httpx.AsyncClient(**kwargs) as client:
            resp = await client.post("https://vision.googleapis.com/v1/images:annotate",
                                     params={"key": settings.vision_api_key}, json=body)
        if resp.status_code != 200:
            return {"ok": False, "error": f"Vision API HTTP {resp.status_code}"}
        web = (resp.json().get("responses") or [{}])[0].get("webDetection") or {}
    except Exception as exc:
        return {"ok": False, "error": f"Vision API unreachable ({type(exc).__name__})"}
    exact, look_alike, social = [], [], []
    for p in web.get("pagesWithMatchingImages") or []:
        url = p.get("url") or ""
        host = _host(url)
        if not host:
            continue
        row = {"site": host, "url": url[:300], "title": html.unescape(p.get("pageTitle") or "")[:150]}
        if SOCIAL_HOSTS.search(host):
            social.append(host)
        elif p.get("fullMatchingImages"):
            exact.append(row)
        else:
            look_alike.append(row)
    result = {
        "ok": True, "photo_id": digest[:12],
        "exact_match_pages": exact[:15],
        "look_alike_pages": len(look_alike),
        "social_media_sites": sorted(set(social))[:10],
        "best_guess": [g.get("label") for g in web.get("bestGuessLabels") or []][:3],
    }
    try:
        os.makedirs(settings.vision_cache_dir, exist_ok=True)
        with open(cache_file, "w", encoding="utf-8") as f:
            json.dump(result, f)
    except Exception:
        pass
    return result
