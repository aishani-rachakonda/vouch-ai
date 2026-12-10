"""Safe outbound fetching for URLs that come from listings, chats, or the agent.

Any URL a user or a scammer supplies is untrusted. Before fetching we make sure it
points at the public internet (no localhost, private ranges, cloud metadata, or
odd ports), re-check every redirect hop, and cap time and size.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from typing import Optional, Tuple
from urllib.parse import urljoin, urlparse

import httpx

USER_AGENT = "VouchLinkCheck/1.0 (+buyer-protection research)"
MAX_BYTES = 1_500_000
MAX_REDIRECTS = 5


class UnsafeURL(ValueError):
    pass


def normalize_url(raw: str) -> str:
    raw = (raw or "").strip().strip("<>\"'()[],.")
    if not raw:
        raise UnsafeURL("empty URL")
    if "://" not in raw:
        raw = "https://" + raw
    return raw


async def assert_public_url(url: str) -> None:
    """Raise UnsafeURL unless `url` is http(s) on a default port and resolves only to public IPs."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise UnsafeURL("only http(s) URLs are allowed")
    host = parsed.hostname
    if not host:
        raise UnsafeURL("URL has no host")
    if parsed.port not in (None, 80, 443):
        raise UnsafeURL("non-standard port")
    if parsed.username or parsed.password:
        raise UnsafeURL("credentials in URL")
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise UnsafeURL(f"host does not resolve ({exc})") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global or ip.is_multicast:
            raise UnsafeURL("host resolves to a non-public address")


async def safe_get(
    url: str,
    *,
    timeout_s: float = 10.0,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    headers: Optional[dict] = None,
) -> Tuple[httpx.Response, str]:
    """GET a public URL, validating every redirect hop. Returns (response, final_url).

    The body is truncated to MAX_BYTES.
    """
    current = normalize_url(url)
    kwargs = {"timeout": httpx.Timeout(timeout_s), "follow_redirects": False}
    if transport is not None:
        kwargs["transport"] = transport
    hdrs = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
    hdrs.update(headers or {})
    async with httpx.AsyncClient(**kwargs) as client:
        for _ in range(MAX_REDIRECTS + 1):
            if transport is None:
                await assert_public_url(current)
            async with client.stream("GET", current, headers=hdrs) as resp:
                if resp.is_redirect and resp.headers.get("location"):
                    current = urljoin(current, resp.headers["location"])
                    continue
                chunks = []
                size = 0
                async for chunk in resp.aiter_bytes():
                    chunks.append(chunk)
                    size += len(chunk)
                    if size >= MAX_BYTES:
                        break
                body = b"".join(chunks)[:MAX_BYTES]
                # aiter_bytes() already decompressed the body, so drop encoding/length headers.
                clean_headers = {
                    k: v for k, v in resp.headers.items()
                    if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")
                }
                built = httpx.Response(
                    status_code=resp.status_code, headers=clean_headers, content=body,
                    request=resp.request,
                )
                return built, current
    raise UnsafeURL("too many redirects")
