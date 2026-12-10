"""Lightweight, polite URL metadata & listing extractor for Craigslist, Facebook Marketplace, and general listing URLs.

Uses standard-library html.parser + JSON-LD + OpenGraph meta tags (zero extra dependencies).
Never bypasses login walls or anti-bot gates: if a site requires login (common on Facebook Marketplace),
returns status='BLOCKED' with a clear message so the user can paste the listing text manually.
"""

from __future__ import annotations

import html
import json
import re
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx

from app.netguard import UnsafeURL, safe_get


_PRICE_RE = re.compile(
    r"\$\s*([0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]{1,2})?|[0-9]+(?:\.[0-9]{1,2})?)\b"
)


class _ListingHTMLParser(HTMLParser):
    """Minimal HTML parser extracting OpenGraph metas, JSON-LD scripts, and Craigslist fields."""

    def __init__(self) -> None:
        super().__init__()
        self.metas: Dict[str, List[str]] = {}
        self.json_ld_blocks: List[str] = []
        self._in_json_ld = False
        self._json_ld_buf: List[str] = []

        self._in_title = False
        self.page_title: List[str] = []

        # Craigslist specific sections
        self._in_cl_title = False
        self.cl_title: List[str] = []
        self._in_cl_price = False
        self.cl_price: List[str] = []
        self._in_cl_body = False
        self._cl_body_depth = 0
        self.cl_body: List[str] = []
        self.cl_images: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[tuple[str, Optional[str]]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()

        if t == "meta":
            key = (attr_map.get("property") or attr_map.get("name") or "").lower()
            content = attr_map.get("content") or ""
            if key and content:
                self.metas.setdefault(key, []).append(html.unescape(content.strip()))

        elif t == "script" and "ld+json" in (attr_map.get("type") or "").lower():
            self._in_json_ld = True
            self._json_ld_buf = []

        elif t == "title":
            self._in_title = True

        elif t == "span" and attr_map.get("id") == "titletextonly":
            self._in_cl_title = True

        elif t == "span" and "price" in (attr_map.get("class") or "").split():
            self._in_cl_price = True

        elif t == "section" and attr_map.get("id") == "postingbody":
            self._in_cl_body = True
            self._cl_body_depth = 1

        elif self._in_cl_body:
            self._cl_body_depth += 1

        elif t == "a" and "thumb" in (attr_map.get("class") or "").split():
            href = attr_map.get("href") or ""
            if href.startswith(("http://", "https://")) and href not in self.cl_images:
                self.cl_images.append(href)

        elif t == "img":
            src = attr_map.get("src") or ""
            if "images.craigslist.org" in src and src not in self.cl_images:
                self.cl_images.append(src)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "script" and self._in_json_ld:
            self._in_json_ld = False
            self.json_ld_blocks.append("".join(self._json_ld_buf).strip())
        elif t == "title":
            self._in_title = False
        elif t == "span" and self._in_cl_title:
            self._in_cl_title = False
        elif t == "span" and self._in_cl_price:
            self._in_cl_price = False
        elif self._in_cl_body:
            self._cl_body_depth -= 1
            if self._cl_body_depth <= 0:
                self._in_cl_body = False

    def handle_data(self, data: str) -> None:
        if self._in_json_ld:
            self._json_ld_buf.append(data)
        if self._in_title:
            self.page_title.append(data)
        if self._in_cl_title:
            self.cl_title.append(data)
        if self._in_cl_price:
            self.cl_price.append(data)
        if self._in_cl_body:
            self.cl_body.append(data)


def _parse_price_from_text(text: str) -> Optional[float]:
    if not text:
        return None
    m = _PRICE_RE.search(text)
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None


def _extract_from_json_ld(blocks: List[str]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"title": None, "description": None, "price": None, "images": []}
    for raw in blocks:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        objs = data if isinstance(data, list) else [data]
        for obj in objs:
            if not isinstance(obj, dict):
                continue
            if obj.get("name") and not out["title"]:
                out["title"] = str(obj["name"]).strip()
            if obj.get("description") and not out["description"]:
                out["description"] = str(obj["description"]).strip()
            img = obj.get("image")
            if isinstance(img, str) and img.startswith("http"):
                out["images"].append(img)
            elif isinstance(img, list):
                for u in img:
                    if isinstance(u, str) and u.startswith("http"):
                        out["images"].append(u)
                    elif isinstance(u, dict) and isinstance(u.get("url"), str):
                        out["images"].append(u["url"])
            offers = obj.get("offers")
            if isinstance(offers, dict):
                p = offers.get("price")
                if p is not None and out["price"] is None:
                    try:
                        out["price"] = float(str(p).replace("$", "").replace(",", "").strip())
                    except ValueError:
                        pass
    return out


def parse_listing_html(url: str, body: str) -> Dict[str, Any]:
    """Parse listing title, body text, asking price, and up to 3 image URLs from HTML."""
    parser = _ListingHTMLParser()
    parser.feed(body)

    host = (urlparse(url).netloc or "").lower()
    is_fb = "facebook.com" in host or "fb.com" in host
    is_cl = "craigslist.org" in host

    json_ld = _extract_from_json_ld(parser.json_ld_blocks)
    og_title = (parser.metas.get("og:title") or [None])[0]
    og_desc = (parser.metas.get("og:description") or parser.metas.get("description") or [None])[0]
    og_images = [u for u in (parser.metas.get("og:image") or []) if u.startswith("http")]

    # Detect Facebook login wall / empty placeholder title
    lower_title = (og_title or "".join(parser.page_title)).strip().lower()
    if is_fb and (
        not og_title
        or lower_title in ("facebook", "log in or sign up to view", "log into facebook", "marketplace | facebook")
        or "log in to facebook" in body.lower()[:4000]
        and not og_desc
    ):
        return {
            "status": "BLOCKED",
            "source": "facebook",
            "raw_text": "",
            "asking_price": None,
            "images": [],
            "message": (
                "Facebook Marketplace requires login and blocks automated page fetching. "
                "Please copy-paste the listing text (and optionally drop a screenshot) below."
            ),
        }

    cl_title = " ".join(parser.cl_title).strip()
    cl_price_str = " ".join(parser.cl_price).strip()
    cl_body = re.sub(r"\s+", " ", " ".join(parser.cl_body)).strip()
    cl_body = re.sub(r"^QR Code Link to This Post\s*", "", cl_body, flags=re.IGNORECASE).strip()

    title = (cl_title if is_cl and cl_title else None) or json_ld["title"] or og_title or "".join(parser.page_title).strip()
    description = (cl_body if is_cl and cl_body else None) or json_ld["description"] or og_desc or ""

    # Clean noisy suffixes like "- craigslist"
    title = re.sub(r"\s*[-–|]\s*(craigslist|facebook marketplace).*$", "", title, flags=re.IGNORECASE).strip()

    # Price resolution
    price: Optional[float] = None
    if is_cl and cl_price_str:
        price = _parse_price_from_text(cl_price_str)
    if price is None:
        price = json_ld["price"]
    if price is None:
        for meta_key in ("product:price:amount", "og:price:amount"):
            vals = parser.metas.get(meta_key)
            if vals:
                try:
                    price = float(vals[0].replace(",", "").strip())
                    break
                except ValueError:
                    pass
    # Only fall back to title-embedded price (e.g. "Breville — $300"); NEVER guess from
    # description prose like "He paid $1900" or "Retails for $499".
    if price is None and title:
        price = _parse_price_from_text(title)

    # Images (deduplicated, max 3)
    images: List[str] = []
    for img_url in (parser.cl_images + json_ld["images"] + og_images):
        if img_url.startswith("http") and img_url not in images:
            images.append(img_url)
        if len(images) >= 3:
            break

    combined_text = f"{title}\n\n{description}".strip() if (title and description and description.lower() not in title.lower()) else (description or title)

    if not combined_text or len(combined_text) < 5:
        return {
            "status": "FAILED",
            "source": "craigslist" if is_cl else ("facebook" if is_fb else "web"),
            "raw_text": "",
            "asking_price": price,
            "images": images,
            "message": "Could not extract listing details from that URL. Please paste the listing text manually.",
        }

    return {
        "status": "OK",
        "source": "craigslist" if is_cl else ("facebook" if is_fb else "web"),
        "raw_text": combined_text[:3000],
        "asking_price": price,
        "images": images,
        "message": f"Imported listing from {'Craigslist' if is_cl else ('Facebook Marketplace' if is_fb else host)}.",
    }


async def fetch_listing_from_url(
    url: str,
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> Dict[str, Any]:
    """Fetch a public listing URL and extract text, price, and up to 3 image URLs."""
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return {
            "status": "FAILED",
            "source": "unknown",
            "raw_text": "",
            "asking_price": None,
            "images": [],
            "message": "Please enter a valid http(s) listing URL.",
        }

    headers = {
        "User-Agent": "VouchLinkPreview/1.0",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        if True:
            try:
                resp, final_url = await safe_get(cleaned, timeout_s=10.0, transport=transport, headers=headers)
            except UnsafeURL as exc:
                return {
                    "status": "FAILED", "source": "web", "raw_text": "", "asking_price": None, "images": [],
                    "message": f"That link can't be imported ({exc}).",
                }
            host = parsed.netloc.lower()
            is_fb = "facebook.com" in host or "fb.com" in host or "fb.me" in host
            if resp.status_code in (400, 401, 403, 429) and (is_fb or resp.status_code != 400):
                msg = (
                    "Facebook Marketplace blocked automated link import (login wall / share link restriction). "
                    "Please copy-paste the listing text and optionally drop a screenshot below."
                    if is_fb
                    else f"{parsed.netloc} blocked automated access (HTTP {resp.status_code}). Please copy-paste the listing text and price below."
                )
                return {
                    "status": "BLOCKED",
                    "source": "facebook" if is_fb else ("craigslist" if "craigslist" in host else "web"),
                    "raw_text": "",
                    "asking_price": None,
                    "images": [],
                    "message": msg,
                }
            resp.raise_for_status()
            return parse_listing_html(final_url, resp.text)
    except Exception as exc:
        return {
            "status": "FAILED",
            "source": "web",
            "raw_text": "",
            "asking_price": None,
            "images": [],
            "message": f"Unable to fetch URL: {exc}",
        }
