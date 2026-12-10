"""Direct async HTTP JSON-RPC 2.0 client for Shopify Shop MCP (https://mcp.shop.com/).

Supports:
- MCP-Protocol-Version: 2026-07-28
- Both application/json and text/event-stream (SSE) responses
- 8-second hard timeout per MCP call (asyncio.wait_for)
- 15-minute in-memory TTL cache for search_catalog queries
- Wrappers for search_catalog, get_product, search_locations, and create_checkout
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)


def _normalize_query(query: str) -> str:
    return re.sub(r"\s+", " ", query.strip().lower())


def _parse_price_amount(raw: Any) -> Optional[float]:
    """Parse UCP/Shopify price objects into major currency units (dollars).

    UCP returns integer minor units (e.g., 1999 -> 19.99), whereas some
    storefront payloads return decimal strings (e.g., "19.99") or floats.
    """
    if raw is None:
        return None
    if isinstance(raw, dict):
        amount = raw.get("amount")
        if amount is None:
            amount = raw.get("value")
        return _parse_price_amount(amount)
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        # UCP minor units (cents)
        return round(raw / 100.0, 2)
    if isinstance(raw, float):
        return round(raw, 2)
    if isinstance(raw, str):
        cleaned = raw.strip().replace("$", "").replace(",", "")
        if not cleaned:
            return None
        try:
            if "." in cleaned:
                return round(float(cleaned), 2)
            # Integer string in minor units
            return round(int(cleaned) / 100.0, 2)
        except ValueError:
            return None
    return None


def _extract_currency(raw: Any, default: str = "USD") -> str:
    if isinstance(raw, dict):
        return str(raw.get("currency_code") or raw.get("currency") or default)
    return default


def _extract_domain(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    parsed = urlparse(url if "://" in url else f"https://{url}")
    return parsed.netloc or None


def normalize_product_record(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Normalize a single product dict from Shop MCP UCP/JSON payloads."""
    if not isinstance(item, dict):
        return None

    product_id = str(item.get("id") or item.get("product_id") or "")
    title = str(item.get("title") or item.get("name") or "").strip()
    if not title:
        return None

    variants = item.get("variants") if isinstance(item.get("variants"), list) else []
    first_variant = variants[0] if variants and isinstance(variants[0], dict) else {}
    variant_id = first_variant.get("id") or item.get("variant_id")

    # Determine price (prefer first in-stock variant, then min_variant_price, then top-level price)
    price: Optional[float] = None
    currency = "USD"
    chosen_variant = first_variant
    for v in variants:
        if isinstance(v, dict):
            avail = v.get("availability")
            if isinstance(avail, dict):
                if avail.get("available") is True or avail.get("status") in (None, "in_stock", "IN_STOCK"):
                    chosen_variant = v
                    break
            elif avail in (None, "in_stock", "IN_STOCK", True):
                chosen_variant = v
                break

    shop = item.get("shop") if isinstance(item.get("shop"), dict) else {}
    seller = chosen_variant.get("seller") if isinstance(chosen_variant.get("seller"), dict) else {}
    merchant = str(
        seller.get("name")
        or shop.get("name")
        or item.get("merchant")
        or item.get("vendor")
        or seller.get("domain")
        or shop.get("domain")
        or "Verified Shopify Merchant"
    ).strip()
    merchant_domain = seller.get("domain") or shop.get("domain") or item.get("shop_domain")

    if isinstance(chosen_variant, dict) and chosen_variant.get("price") is not None:
        price = _parse_price_amount(chosen_variant.get("price"))
        currency = _extract_currency(chosen_variant.get("price"), currency)
        variant_id = chosen_variant.get("id") or variant_id

    if price is None:
        price_range = item.get("price_range") if isinstance(item.get("price_range"), dict) else {}
        min_p = price_range.get("min_variant_price") or price_range.get("min")
        if min_p is not None:
            price = _parse_price_amount(min_p)
            currency = _extract_currency(min_p, currency)

    if price is None and item.get("price") is not None:
        price = _parse_price_amount(item.get("price"))
        currency = _extract_currency(item.get("price"), currency)

    if price is None or price <= 0:
        return None

    # URL resolution
    url = (
        chosen_variant.get("checkout_url")
        or chosen_variant.get("url")
        or item.get("url")
        or item.get("online_store_url")
        or (f"https://{merchant_domain}" if merchant_domain else "")
    )
    if not merchant_domain and url:
        merchant_domain = _extract_domain(url)

    # Image URL resolution
    image_url: Optional[str] = None
    media = item.get("media") if isinstance(item.get("media"), list) else []
    for m in media:
        if isinstance(m, dict) and (m.get("source") or m.get("url")):
            image_url = str(m.get("source") or m.get("url"))
            break
    if not image_url:
        images = item.get("images") if isinstance(item.get("images"), list) else []
        if images:
            first_img = images[0]
            image_url = first_img.get("url") if isinstance(first_img, dict) else str(first_img)
    if not image_url and isinstance(item.get("image_url"), str):
        image_url = item["image_url"]

    raw_desc = item.get("description")
    if isinstance(raw_desc, dict):
        desc_text = str(raw_desc.get("plain") or raw_desc.get("text") or "")
    else:
        desc_text = str(raw_desc or "")

    return {
        "product_id": product_id or f"shop-{abs(hash((title, merchant, price))) % 10**9}",
        "variant_id": str(variant_id) if variant_id else None,
        "title": title,
        "merchant": merchant,
        "merchant_domain": str(merchant_domain) if merchant_domain else None,
        "price": price,
        "currency": currency,
        "url": str(url) if url else f"https://shop.app/search?q={title.replace(' ', '+')}",
        "image_url": image_url,
        "description": desc_text[:300],
        "variants_count": len(variants),
    }


def _parse_sse_jsonrpc(body: str) -> Dict[str, Any]:
    """Extract the JSON-RPC response object from a text/event-stream payload."""
    last_obj: Dict[str, Any] = {}
    for line in body.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            parsed = json.loads(payload)
            if isinstance(parsed, dict):
                last_obj = parsed
                if "result" in parsed or "error" in parsed:
                    return parsed
        except json.JSONDecodeError:
            continue
    return last_obj


def _unwrap_tool_result(rpc_payload: Dict[str, Any]) -> Dict[str, Any]:
    """Unwrap MCP tools/call result from structuredContent or content[].text."""
    if "error" in rpc_payload:
        raise RuntimeError(f"MCP error: {rpc_payload['error']}")
    result = rpc_payload.get("result")
    if not isinstance(result, dict):
        return {}
    if result.get("isError"):
        raise RuntimeError(f"MCP tool error: {result.get('content')}")
    if isinstance(result.get("structuredContent"), dict):
        return result["structuredContent"]
    content = result.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text", "")
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, dict):
                        return parsed
                    if isinstance(parsed, list):
                        return {"products": parsed}
                except json.JSONDecodeError:
                    return {"raw_text": text}
    return result


class ShopMCPClient:
    """Async JSON-RPC 2.0 client for Shopify Shop MCP with TTL cache and 8s timeout."""

    def __init__(
        self,
        endpoint: Optional[str] = None,
        protocol_version: Optional[str] = None,
        timeout_s: Optional[float] = None,
        cache_ttl_s: Optional[float] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        settings = get_settings()
        self.endpoint = endpoint or settings.shop_mcp_url
        self.protocol_version = protocol_version or settings.shop_mcp_protocol_version
        self.timeout_s = timeout_s if timeout_s is not None else settings.mcp_call_timeout_s
        self.cache_ttl_s = cache_ttl_s if cache_ttl_s is not None else settings.mcp_cache_ttl_s
        self._transport = transport
        self._rpc_id = 0
        self._session_id: Optional[str] = None
        # query_key -> (expires_at_monotonic, payload)
        self._search_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}

    def _headers(self, method: Optional[str] = None, tool_name: Optional[str] = None) -> Dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": self.protocol_version,
        }
        if method:
            headers["Mcp-Method"] = method
        if tool_name:
            headers["Mcp-Name"] = tool_name
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    def _next_id(self) -> int:
        self._rpc_id += 1
        return self._rpc_id

    async def _post_rpc(
        self,
        method: str,
        params: Dict[str, Any],
        tool_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        rpc_params = dict(params)
        rpc_params.setdefault(
            "_meta",
            {
                "io.modelcontextprotocol/protocolVersion": self.protocol_version,
                "io.modelcontextprotocol/clientCapabilities": {},
            },
        )
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": method,
            "params": rpc_params,
        }

        async def _do_request() -> Dict[str, Any]:
            client_kwargs: Dict[str, Any] = {"timeout": httpx.Timeout(self.timeout_s)}
            if self._transport is not None:
                client_kwargs["transport"] = self._transport
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.post(
                    self.endpoint,
                    headers=self._headers(method=method, tool_name=tool_name),
                    json=payload,
                )
                resp.raise_for_status()
                session_id = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
                if session_id:
                    self._session_id = session_id
                ctype = (resp.headers.get("content-type") or "").lower()
                if "text/event-stream" in ctype:
                    return _parse_sse_jsonrpc(resp.text)
                return resp.json()

        return await asyncio.wait_for(_do_request(), timeout=self.timeout_s)

    async def call_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Invoke a Shop MCP tool with an 8-second hard timeout."""
        rpc_resp = await self._post_rpc(
            "tools/call",
            {"name": name, "arguments": arguments},
            tool_name=name,
        )
        return _unwrap_tool_result(rpc_resp)

    def clear_cache(self) -> None:
        self._search_cache.clear()

    async def search_catalog(
        self,
        query: str,
        limit: int = 8,
        min_price_usd: Optional[float] = None,
        max_price_usd: Optional[float] = None,
        image_url: Optional[str] = None,
        country: str = "US",
        currency: str = "USD",
    ) -> Dict[str, Any]:
        """Search Shopify's global catalog via Shop MCP with 15-minute TTL cache.

        Supports keyword search, optional public image URL similarity hint (`like`), or both.
        """
        img_key = image_url.strip() if (image_url and image_url.strip().startswith(("http://", "https://"))) else ""
        cache_key = f"{_normalize_query(query)}|l={limit}|min={min_price_usd}|max={max_price_usd}|img={img_key}"
        now = time.monotonic()
        cached = self._search_cache.get(cache_key)
        if cached and cached[0] > now:
            return {**cached[1], "cached": True}

        catalog_args: Dict[str, Any] = {
            "query": query.strip(),
            "context": {
                "address_country": country,
                "currency": currency,
                "language": "en-US",
            },
            "pagination": {"limit": max(1, min(limit, 20))},
        }
        if img_key and "shopify" in img_key.lower():
            catalog_args["like"] = [img_key]
        price_filter: Dict[str, int] = {}
        if min_price_usd is not None and min_price_usd > 0:
            price_filter["min"] = int(round(min_price_usd * 100))
        if max_price_usd is not None and max_price_usd > 0:
            price_filter["max"] = int(round(max_price_usd * 100))
        if price_filter:
            catalog_args["filters"] = {"price": price_filter}

        try:
            raw = await self.call_tool("search_catalog", {"catalog": catalog_args})
            raw_products = raw.get("products") or raw.get("items") or []
            products: List[Dict[str, Any]] = []
            for item in raw_products:
                norm = normalize_product_record(item)
                if norm:
                    products.append(norm)
            result = {
                "mcp_status": "OK" if products else "NO_MATCH",
                "query": query.strip(),
                "products": products,
                "cached": False,
            }
            self._search_cache[cache_key] = (now + self.cache_ttl_s, result)
            return result
        except (asyncio.TimeoutError, httpx.HTTPError, RuntimeError, Exception) as exc:
            logger.warning("Shop MCP search_catalog failed for %r: %s", query, exc)
            return {
                "mcp_status": "UNAVAILABLE",
                "query": query.strip(),
                "products": [],
                "error": str(exc),
                "cached": False,
            }

    async def get_product(
        self,
        product_id: str,
        country: str = "US",
        currency: str = "USD",
    ) -> Dict[str, Any]:
        """Inspect exact specs, variants, price, and stock for a single product."""
        try:
            raw = await self.call_tool(
                "get_product",
                {
                    "catalog": {
                        "id": product_id,
                        "context": {
                            "address_country": country,
                            "currency": currency,
                        },
                    }
                },
            )
            product_obj = raw.get("product") if isinstance(raw.get("product"), dict) else raw
            norm = normalize_product_record(product_obj) if isinstance(product_obj, dict) else None
            return {
                "mcp_status": "OK" if norm else "NO_MATCH",
                "product": norm,
                "raw": product_obj,
            }
        except (asyncio.TimeoutError, httpx.HTTPError, RuntimeError, Exception) as exc:
            logger.warning("Shop MCP get_product failed for %r: %s", product_id, exc)
            return {
                "mcp_status": "UNAVAILABLE",
                "product": None,
                "error": str(exc),
            }

    async def search_locations(
        self,
        shop_domain: str,
        query: Optional[str] = None,
        limit: int = 5,
    ) -> Dict[str, Any]:
        """Optional lookup of nearby physical retail locations for a Shopify merchant."""
        location_args: Dict[str, Any] = {"pagination": {"limit": max(1, min(limit, 20))}}
        if query:
            location_args["query"] = query
        try:
            raw = await self.call_tool(
                "search_locations",
                {"shop": shop_domain, "location": location_args},
            )
            return {
                "mcp_status": "OK",
                "locations": raw.get("locations") or [],
            }
        except (asyncio.TimeoutError, httpx.HTTPError, RuntimeError, Exception) as exc:
            logger.warning("Shop MCP search_locations failed for %r: %s", shop_domain, exc)
            return {
                "mcp_status": "UNAVAILABLE",
                "locations": [],
                "error": str(exc),
            }

    async def create_checkout(
        self,
        shop_domain: str,
        item_id: str,
        quantity: int = 1,
        country: str = "US",
    ) -> Dict[str, Any]:
        """Create a guest checkout session via Shop MCP (HITL-gated)."""
        try:
            raw = await self.call_tool(
                "create_checkout",
                {
                    "shop": shop_domain,
                    "checkout": {
                        "line_items": [
                            {
                                "item": {"id": item_id},
                                "quantity": quantity,
                            }
                        ],
                        "context": {"address_country": country},
                    },
                },
            )
            checkout = raw.get("checkout") if isinstance(raw.get("checkout"), dict) else raw
            continue_url = (
                checkout.get("continue_url")
                or checkout.get("checkout_url")
                or checkout.get("web_url")
                or raw.get("continue_url")
            )
            checkout_id = checkout.get("id") or raw.get("id")
            if continue_url:
                return {
                    "status": "OK",
                    "continue_url": str(continue_url),
                    "checkout_id": str(checkout_id) if checkout_id else None,
                }
            return {
                "status": "UNAVAILABLE",
                "continue_url": None,
                "checkout_id": str(checkout_id) if checkout_id else None,
                "error": "Shop MCP did not return a continue_url",
            }
        except (asyncio.TimeoutError, httpx.HTTPError, RuntimeError, Exception) as exc:
            logger.warning("Shop MCP create_checkout failed for %r: %s", shop_domain, exc)
            return {
                "status": "UNAVAILABLE",
                "continue_url": None,
                "checkout_id": None,
                "error": str(exc),
            }


# Shared singleton used by the FastAPI app so the 15-minute TTL cache persists across requests
shop_mcp_client = ShopMCPClient()
