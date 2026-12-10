"""FastAPI server for Vouch: /health, /api/analyze, /api/checkout (HITL), and static UI."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Deque, Dict, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from app.agents import BINARY_VERDICTS, analyze_listing, analyze_thread
from app.chat import parse_chat
from app.config import get_settings
from app.llm_client import GeminiLLMClient, TokenUsageAccumulator
from app.plain_llm import plain_answer
from app import progress, tools
from app.mcp_client import shop_mcp_client
from app.schemas import (
    ChatParseRequest,
    ChatParseResponse,
    CheckoutRequest,
    CheckoutResponse,
    FetchListingRequest,
    FetchListingResponse,
    FinalVerdict,
    ListingInput,
    ThreadAnalyzeRequest,
)
from app.scraper import fetch_listing_from_url

logging.basicConfig(level=logging.INFO)
# httpx logs every request URL at INFO; keep it quiet so URLs (and anything in them) stay out of logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(
    title="Vouch — Autonomous Buyer's Agent",
    description=(
        "Multi-agent secondhand listing auditor with parallel Scam Auditor + "
        "Shopify Shop MCP Retail Benchmarker, deterministic Python guardrails, "
        "and Human-in-the-Loop guest checkout."
    ),
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Per-IP sliding-window limit on the paid endpoints (LLM + search calls).
# In-memory, so it is per Cloud Run instance: a cost guard, not a security boundary.
_LIMITED_PATHS = ("/api/analyze", "/api/thread/analyze", "/api/thread/analyze/stream", "/api/chat/parse",
                  "/api/plain-verdict", "/api/plain-verdict/stream")
_hits: Dict[str, Deque[float]] = defaultdict(deque)


@app.middleware("http")
async def rate_limit(request: Request, call_next):
    if request.method == "POST" and request.url.path in _LIMITED_PATHS:
        limit = get_settings().rate_limit_per_min
        if limit > 0:
            fwd = request.headers.get("x-forwarded-for", "")
            ip = fwd.split(",")[0].strip() or (request.client.host if request.client else "unknown")
            now = time.monotonic()
            window = _hits[ip]
            while window and now - window[0] > 60:
                window.popleft()
            if len(window) >= limit:
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Too many analyses from this address. Please wait a minute."},
                )
            window.append(now)
    return await call_next(request)


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/health")
async def healthcheck() -> dict:
    return {"status": "ok"}


@app.get("/", include_in_schema=False)
async def serve_ui() -> FileResponse:
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Frontend index.html not found.")
    return FileResponse(str(index_path))


_PAGE_EXTRACT_PROMPT = """You read the text of a web page that shows one item for sale (a listing or product page).
Extract the item being sold. Copy the title and price exactly as shown; do not guess.
Return ONLY JSON: {"is_listing": true|false, "title": "string or null", "price": number or null, "description": "1-3 sentences from the page about the item, or null"}"""


@app.get("/examples", include_in_schema=False)
async def serve_examples() -> FileResponse:
    """Every evaluation case with Vouch's and plain Gemini's answers (data: static/examples.json)."""
    page = STATIC_DIR / "examples.html"
    if not page.exists():
        raise HTTPException(status_code=404, detail="Examples page not built.")
    return FileResponse(str(page))


@app.post("/api/fetch-listing", response_model=FetchListingResponse)
async def api_fetch_listing(req: FetchListingRequest) -> FetchListingResponse:
    """Import listing text, asking price, and photos from a public listing URL.

    Structured page data (Craigslist markup, JSON-LD, OpenGraph) is used first; if the
    page has no machine-readable price, the small model reads the page text instead.
    """
    result = await fetch_listing_from_url(req.url)
    if result["status"] != "BLOCKED" and (result["status"] == "FAILED" or result.get("asking_price") is None):
        page = await tools.fetch_page(req.url)
        if page.get("ok") and page.get("text"):
            try:
                data = await GeminiLLMClient().generate_json(
                    system_prompt=_PAGE_EXTRACT_PROMPT,
                    user_prompt=f"URL: {page.get('final_url')}\nPage title: {page.get('title')}\n\nPage text:\n{page['text'][:3500]}",
                    model=get_settings().guard_model,
                    thinking_level="low",
                )
            except Exception as exc:
                logger.warning("Page extraction failed: %s", exc)
                data = {}
            if data.get("is_listing") and data.get("title"):
                text = str(data["title"]) + (f"\n\n{data['description']}" if data.get("description") else "")
                price = data.get("price")
                result = {
                    **result,
                    "status": "OK",
                    "raw_text": result.get("raw_text") or text,
                    "asking_price": result.get("asking_price") if result.get("asking_price") is not None else (
                        float(price) if isinstance(price, (int, float)) else None),
                    "message": "Imported listing from the page text.",
                }
    return FetchListingResponse(**result)


@app.post("/api/analyze", response_model=FinalVerdict)
async def api_analyze(listing: ListingInput) -> FinalVerdict:
    try:
        return await analyze_listing(listing)
    except Exception as exc:
        logger.exception("Analysis failed: %s", exc)
        raise HTTPException(status_code=500, detail=f"Analysis failed: {exc}") from exc


@app.post("/api/thread/analyze", response_model=FinalVerdict)
async def api_thread_analyze(req: ThreadAnalyzeRequest) -> FinalVerdict:
    """Copilot analysis: listing + the buyer-seller chat so far.

    Send back the `context` from the previous response to skip re-pricing and
    re-auditing an unchanged listing when only new messages were added.
    """
    try:
        return await analyze_thread(req.listing, turns=req.turns, context=req.context)
    except Exception as exc:
        logger.exception("Thread analysis failed: %s", exc)
        raise HTTPException(status_code=500, detail=f"Analysis failed: {exc}") from exc


def _ndjson(work) -> StreamingResponse:
    """Run work() (a coroutine returning a JSON-able dict) and stream its progress events, one JSON
    object per line, then {"kind": "final", "result": ...} or {"kind": "error", "text": ...}."""
    queue: asyncio.Queue = asyncio.Queue()

    async def run() -> None:
        progress.set_sink(queue.put_nowait)  # set inside the task: its context reaches every sub-task
        try:
            queue.put_nowait({"kind": "final", "result": await work()})
        except Exception as exc:
            logger.exception("Streamed check failed: %s", exc)
            queue.put_nowait({"kind": "error", "text": f"Analysis failed: {exc}"})

    async def lines():
        task = asyncio.create_task(run())
        try:
            while True:
                event = await queue.get()
                yield json.dumps(event) + "\n"
                if event["kind"] in ("final", "error"):
                    break
        finally:
            if not task.done():
                task.cancel()

    return StreamingResponse(lines(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


async def _plain(req: ThreadAnalyzeRequest, live: bool) -> dict:
    li = req.listing
    llm, usage, t0 = GeminiLLMClient(), TokenUsageAccumulator(), time.perf_counter()
    thoughts: list = []
    if live:
        progress.emit("step", "Reading the listing" + (" and the chat" if req.turns else ""), id="plain")
    verdict, reason = await plain_answer(
        llm, li.raw_text, li.asking_price, li.listing_url, [t.model_dump() for t in req.turns], images=li.images,
        binary=BINARY_VERDICTS, usage=usage, thoughts=thoughts,
        on_thought=(lambda t: progress.emit("thought", t, parent="plain")) if live else None)
    if live:
        progress.emit("step_done", "Answered without checking anything", id="plain")
    return {"verdict": verdict, "reason": reason, "thoughts": [progress.split_thought(t) for t in thoughts[:6]],
            "stage": "CONVERSATION" if req.turns else "LISTING",
            "token_usage": usage.to_dict(model=llm.model), "seconds": round(time.perf_counter() - t0, 1)}


@app.post("/api/plain-verdict")
async def api_plain_verdict(req: ThreadAnalyzeRequest) -> dict:
    """Plain Gemini's answer for the same listing and chat: same model, no tools (for comparison)."""
    return await _plain(req, live=False)


@app.post("/api/plain-verdict/stream")
async def api_plain_verdict_stream(req: ThreadAnalyzeRequest) -> StreamingResponse:
    """Plain Gemini's answer, with its thinking streamed as it happens."""
    return _ndjson(lambda: _plain(req, live=True))


@app.post("/api/thread/analyze/stream")
async def api_thread_analyze_stream(req: ThreadAnalyzeRequest) -> StreamingResponse:
    """Same analysis as /api/thread/analyze, streamed: each step, tool call and thought summary as it
    happens, then the verdict."""
    async def work() -> dict:
        verdict = await analyze_thread(req.listing, turns=req.turns, context=req.context)
        return json.loads(verdict.model_dump_json())
    return _ndjson(work)


@app.post("/api/chat/parse", response_model=ChatParseResponse)
async def api_chat_parse(req: ChatParseRequest) -> ChatParseResponse:
    """Turn pasted chat text or chat screenshots into speaker-labeled turns for review."""
    if not (req.text and req.text.strip()) and not req.images:
        raise HTTPException(status_code=400, detail="Send chat text or at least one screenshot.")
    try:
        return await parse_chat(
            text=req.text, images=req.images, seller_name=req.seller_name, llm=GeminiLLMClient()
        )
    except Exception as exc:
        logger.exception("Chat parsing failed: %s", exc)
        raise HTTPException(status_code=500, detail=f"Chat parsing failed: {exc}") from exc


@app.post("/api/checkout", response_model=CheckoutResponse)
async def api_checkout(req: CheckoutRequest) -> CheckoutResponse:
    """Human-in-the-Loop (HITL) checkout creation via Shopify Shop MCP.

    Strictly requires `user_confirmed=True` so checkout is NEVER invoked
    autonomously without explicit user approval.
    """
    if not req.user_confirmed:
        raise HTTPException(
            status_code=400,
            detail="Human-in-the-Loop approval required: set user_confirmed=true after user confirmation.",
        )

    item_id = req.variant_id or req.product_id
    merchant_domain: Optional[str] = req.merchant_domain

    # Attempt live Shop MCP guest checkout creation if merchant domain is available
    if merchant_domain:
        result = await shop_mcp_client.create_checkout(
            shop_domain=merchant_domain,
            item_id=item_id,
            quantity=req.quantity,
        )
        if result.get("status") == "OK" and result.get("continue_url"):
            return CheckoutResponse(
                status="OK",
                continue_url=result["continue_url"],
                checkout_id=result.get("checkout_id"),
                merchant=req.merchant or merchant_domain,
                message="Live Shopify Shop MCP guest checkout created.",
            )

    # Graceful fallback to verified product URL if merchant domain is missing or MCP checkout is unavailable
    if req.fallback_url:
        return CheckoutResponse(
            status="FALLBACK",
            continue_url=req.fallback_url,
            checkout_id=None,
            merchant=req.merchant or merchant_domain,
            message=(
                "Direct Shop MCP checkout session was unavailable for this merchant; "
                "use the verified merchant link to complete checkout."
            ),
        )

    return CheckoutResponse(
        status="UNAVAILABLE",
        continue_url=None,
        checkout_id=None,
        merchant=req.merchant or merchant_domain,
        message="Unable to create checkout session at this time.",
    )
