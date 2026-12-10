"""Multi-agent orchestration for Vouch (with optional multimodal image support).

Pipeline:
1. ListingExtractor: Normalizes messy listing (and 0-3 optional photos) into ExtractedListing.
2. Parallel fan-out via asyncio.gather:
   - ScamAuditor: Quote-first text auditor + optional 3-step multimodal vision audit.
   - RetailBenchmarker: Bounded agentic tool-use loop (max 4 steps, 12s timeout)
     over Shopify Shop MCP (`search_catalog`, `get_product`), boosted by `visual_details`.
3. Deterministic Python Guardrail Gate (`app.guardrails.evaluate_guardrails`).
4. VerdictSynthesizer: Produces buyer-friendly headline, summary, inspection
   questions, and negotiation DM while strictly preserving the guardrail verdict.
"""

from __future__ import annotations

import asyncio
import os
import hashlib
import json
import logging
import re
import statistics
import time
from typing import Any, Dict, List, Optional, Sequence

from app.config import get_settings
from app.chat import format_turns, run_conversation_auditor
from app.guardrails import evaluate_thread_guardrails
from app.llm_client import GeminiLLMClient, TokenUsageAccumulator, extract_json_object
from app.mcp_client import ShopMCPClient, shop_mcp_client
from app.policy import SCAM_POLICY
from app.schemas import (
    ChatTurn,
    ExtractedListing,
    FinalVerdict,
    FraudSignal,
    ListingInput,
    PlaybookMatch,
    RetailBenchmarkResult,
    RetailProduct,
    ScamAuditResult,
    SuggestedReply,
    ThreadContext,
    VisionAuditResult,
)
from app import playbook, progress
from app.investigator import PLATFORM_DOMAINS, investigate
from app.tools import registrable_domain
from app.verifier import verify_signals

logger = logging.getLogger(__name__)


EXTRACTOR_SYSTEM_PROMPT = """You are a product listing normalizer for Vouch, a buyer-protection agent.
Extract the core product being sold from a messy secondhand marketplace listing (and any attached seller photos).

If seller photos are attached, read exact model numbers, variants, colors, packaging, or visible accessories and summarize them in `visual_details` to sharpen the retail search query. If no photos are attached, set `visual_details` to null.

Return ONLY valid JSON matching this exact schema:
{
  "product_name": "string (concise canonical product name with model/variant if present)",
  "brand": "string or null",
  "category": "string (short generic product category noun)",
  "condition": "new_sealed" | "like_new" | "used" | "for_parts" | "unknown" (new_sealed = brand new and never owned, e.g. new dealer stock),
  "initial_search_query": "string (clean 3-6 word retail search query for the primary product, not its accessories)",
  "visual_details": "string or null (details read from attached photos, or null if no photos)",
  "is_purchase": true | false,
  "scope_note": "string or null (one plain sentence on what this is, only when is_purchase is false)"
}

SCOPE CHECK (`is_purchase`):
- true when the user is considering paying a seller for something: an item, vehicle, animal, ticket, rental, booking, or a service bought from a listing, store page, or ad. This includes listings and seller chats that look like scams; judging that is not your job.
- false when there is nothing being bought from a seller: an investment or crypto platform, a call or message from someone claiming to be a bank, government, police or delivery company, a job or "earn money" offer, a romance or friend/family request for money, a prize or refund, a problem with a gift card or account, or a stranger who found a lost pet.
- When unsure, use true. If false, still fill the other fields as best you can (use "none" for product fields that don't apply)."""

SCAM_AUDITOR_SYSTEM_PROMPT = """You are Vouch's Quote-First Scam & Risk Auditor (with optional 3-Step Vision Forensics).
Audit a secondhand marketplace LISTING (its text, the seller-profile notes, and any photos) against the scam policy below. You see only the ad, not any conversation.

""" + SCAM_POLICY + """

LISTING RULES:
1. Most real listings are short and imperfect. Flag only what the listing text or profile notes actually say.
2. EVERY `TEXT` signal MUST include a `quote` copied character-for-character from the listing text or seller notes. If you cannot quote it exactly, do not include it.
3. Put normal due-diligence checks (age, condition, accessories, proof of purchase) in `missing_info_questions` only. Missing information never raises `risk_tier`.

OPTIONAL 3-STEP VISION CHECK (ONLY WHEN PHOTOS ARE ATTACHED):
If photos are attached, populate `vision_audit` and emit `source="IMAGE"` signals for concrete visual issues:
1. Object presence and match (`object_present`, `matches_title`): is the claimed item actually shown, and does it match the listed brand, model, and condition?
2. Photo origin (`photo_origin`): `USER_TAKEN`, `STOCK_OR_PROMO` (studio or catalog imagery on a supposedly used item), `SCREENSHOT`, `AI_GENERATED` (rendering artifacts, garbled text), or `UNCLEAR`.
3. Counterfeit and document forensics (`visual_red_flags`, `visual_verdict`): packaging, printing, labels, typography, or receipt details that are inconsistent with the genuine product or with each other.
- Photos can never prove authenticity. Never claim an item is guaranteed authentic. Even when `visual_verdict` is `LOOKS_CONSISTENT`, include 2-3 physical inspection checks in `missing_info_questions`.
- If NO photos are attached, set `vision_audit` to null and emit only `source="TEXT"` signals.

Return ONLY valid JSON matching this exact schema:
{
  "active_fraud_signals": [
    {
      "rule_id": "string (policy code + short UPPER_SNAKE_CASE name, e.g. H1_ADVANCE_PAYMENT)",
      "severity": "HARD" | "SOFT",
      "source": "TEXT" | "IMAGE",
      "quote": "exact substring of the listing text/seller notes (or a concrete visual observation if source is IMAGE)",
      "explanation": "string (1 concise sentence)"
    }
  ],
  "missing_info_questions": ["string (2-4 practical in-person inspection questions)"],
  "vision_audit": {
    "object_present": true,
    "matches_title": true,
    "photo_origin": "USER_TAKEN" | "STOCK_OR_PROMO" | "SCREENSHOT" | "AI_GENERATED" | "UNCLEAR",
    "visual_red_flags": ["string"],
    "visual_verdict": "LOOKS_CONSISTENT" | "SUSPICIOUS" | "CLEAR_FAKE"
  } | null,
  "risk_score": 0-100,
  "risk_tier": "LOW" | "MEDIUM" | "HIGH"
}"""

BENCHMARKER_SYSTEM_PROMPT = """You are Vouch's Retail Benchmarker Agent with live access to Shopify's Shop MCP catalog (`search_catalog` and `get_product`).

Your job:
1. Call `search_catalog` using the product intent (and any `visual_details` extracted from seller photos) to find real current retail prices for the EXACT or CLOSEST primary product.
2. Inspect the returned titles and prices carefully:
   - If the results are mostly accessories, parts, or unrelated items while the buyer wants the primary product, refine the query (brand + model + product type) and call `search_catalog` again.
   - If a promising candidate is ambiguous (variant, size, edition), call `get_product` on its `product_id` to check exact specs and price.
3. You have a budget of at most 4 tool calls total. Stop as soon as you have verified retail comps (or after 2-3 fruitless queries).
4. Once done calling tools, output ONLY a single valid JSON object (no markdown prose) matching:
{
  "mcp_status": "OK" | "NO_MATCH" | "UNAVAILABLE",
  "retail_median": number or null,
  "fair_used_min": number or null,
  "fair_used_max": number or null,
  "price_assessment": "SUSPICIOUSLY_LOW" | "GREAT_DEAL" | "FAIR" | "OVERPRICED_VS_NEW" | "UNKNOWN",
  "price_reasoning": "string (concise 1-2 sentence explanation referencing retail median, category depreciation, condition, and lack of manufacturer warranty)",
  "best_match_quality": "EXACT" | "CLOSE" | "MISMATCH" | "NONE",
  "selected_products": [
    {
      "product_id": "exact product_id from tool output",
      "match_quality": "EXACT" | "CLOSE" | "MISMATCH"
    }
  ]
}

GUIDELINES FOR FAIR USED PRICING & ASSESSMENT:
- Reason from the live `retail_median`, how quickly this category loses value, condition, item age and wear (older generations, battery wear, and mechanical wear lower value), and the loss of the retail return policy and warranty.
- `OVERPRICED_VS_NEW`: the used asking price is at, above, or within about 10-15% of the live new price (buying new with warranty and returns is clearly better), or clearly too high for the item's age and wear.
- `SUSPICIOUSLY_LOW`: dramatically below normal used value for this category, age, and condition (roughly under 45% of new retail for a recent, in-demand item in good condition). An old item being cheap is normal depreciation, not suspicious.
- `GREAT_DEAL`: Well below fair used median without being unrealistically low.
- `FAIR`: Within reasonable fair used range.
- `UNKNOWN`: Only when no valid retail comps were found (`NO_MATCH` or `UNAVAILABLE`).
- Select up to 3 best matching primary products in `selected_products` (NEVER include accessories/parts as `EXACT` or `CLOSE`)."""

WEB_FALLBACK_BENCHMARK_PROMPT = """You are Vouch's Tier-2 Web Retail Benchmarker, used only when the Shop MCP catalog has no usable match.

Use Google Search to find the current US new retail price (MSRP) from the brand's official store or major authorized retailers.

STRICT RULES:
1. Anchor only on new retail prices from the brand or authorized retailers. Ignore used-resale marketplaces and replica sites when setting `retail_median`.
2. If the exact model, capacity, or edition is too ambiguous to price reliably, set `retail_median` to null and `price_assessment` to "UNKNOWN".
3. Reason `fair_used_min` and `fair_used_max` from the new price, how fast this category loses value, the stated condition, age, and defects, and the missing warranty.
4. Output ONLY a single valid JSON object (no markdown prose):
{
  "retail_median": number or null,
  "fair_used_min": number or null,
  "fair_used_max": number or null,
  "price_assessment": "SUSPICIOUSLY_LOW" | "GREAT_DEAL" | "FAIR" | "OVERPRICED_VS_NEW" | "UNKNOWN",
  "price_reasoning": "string (1-2 concise sentences: the new price found, condition/age adjustments, and why the asking price gets this assessment)",
  "best_match_quality": "EXACT" | "CLOSE" | "NONE",
  "reference_merchant": "string (the retailer or brand store the price came from)"
}"""

SYNTHESIZER_SYSTEM_PROMPT = """You are Vouch's judge and messaging coach for a buyer looking at a secondhand or online listing.
You decide the verdict yourself, from everything Vouch gathered:
- the listing (text, asking price, the URL where it was found) and the buyer-seller chat, if any;
- flags that Vouch's auditors raised in the listing and the chat (each quote was checked to really appear in the text);
- the price check against new retail;
- the investigation: facts an agent looked up with real tools (when a website was registered, whether Google flags a link, what web searches found, what the seller's own site says). The buyer cannot see these facts in the listing; they are often the strongest evidence you have.

Think like a careful, experienced buyer. Weigh the evidence as a whole; no single item decides it. Be fair to honest sellers: real businesses and private sellers should not be accused on weak grounds, and a missing fact is not evidence of fraud. Be firm when the evidence shows the buyer would likely lose their money.

Verdicts:
- RUN_BUY_NEW: likely a scam or fake seller; the buyer should not pay.
- OVERPRICED_BUY_NEW: probably legitimate, but a secondhand item priced at or above buying it new (a business selling new stock at its normal price is not overpriced).
- BUY_USED_VERIFY_IN_PERSON: probably fine, but there are things to verify before paying.
- BUY_USED: looks legitimate and fairly priced.

Never claim an item is guaranteed authentic from photos.

You may also get `scam_patterns`: common scam playbooks (from FTC, FBI and BBB guidance) that this kind of listing can resemble. They are reference material, NOT evidence: a pattern matching the kind of listing says nothing about whether this seller is honest, and must never be a reason for the verdict on its own. Use them to (a) recognise which stage of a scam the evidence shows, if any, and (b) make `inspection_questions`, `watch_for` and the suggested reply specific, drawing on the pattern's recommended checks. If the chat shows the buyer already paid and the evidence points to fraud, put the pattern's "if_buyer_already_paid" steps first in `inspection_questions`.

Write `suggested_reply`: the next message the BUYER should send the seller, ready to copy-paste (1-3 short, natural sentences, no emojis, no placeholders).
- No conversation yet: an opener that also TESTS the seller. Ask to see the item in person and pay after checking it, plus one specific question that only someone holding the item could answer quickly (a detail of this item, or a fresh photo of it with something showing today's date).
- RUN_BUY_NEW: never suggest paying anything. Set a calm boundary (payment only in person after seeing the item) or exit politely. Never accuse.
- OVERPRICED_BUY_NEW: a polite, realistic counteroffer grounded in the retail price, or a polite pass.
- BUY_USED / BUY_USED_VERIFY_IN_PERSON: move toward a safe meetup or purchase and the specific checks to do; may include a fair offer.
- Answer any open question the seller asked if it is safe. Never share codes, a home address, or financial details.
`suggested_reply.goal`: one sentence on what the message tests or achieves.

`watch_for`: 2-4 short warning signs to look for in the seller's NEXT replies, specific to this item and this chat.

Return ONLY valid JSON matching this exact schema:
{
  "verdict": "RUN_BUY_NEW" | "OVERPRICED_BUY_NEW" | "BUY_USED_VERIFY_IN_PERSON" | "BUY_USED",
  "verdict_reasons": ["string (2-4 short reasons, each citing a specific fact you were given)"],
  "headline": "string (crisp 6-12 word verdict headline)",
  "summary": "string (2-3 concise sentences for the buyer; lead with the facts the investigation found, if any)",
  "inspection_questions": ["string (3-5 concrete, product-specific checks before paying)"],
  "negotiation_dm": "string or null (copy-paste haggling message if the verdict is BUY_USED or BUY_USED_VERIFY_IN_PERSON; null otherwise)",
  "suggested_reply": {"text": "string", "goal": "string"},
  "watch_for": ["string"]
}"""


# The judge chooses only Run or Buy (shown as "Looks Legit"), as in the Run/Buy evaluation.
# Set VERDICT_MODE=standard to bring back all four verdicts (Overpriced, Verify in Person).
BINARY_VERDICTS = os.getenv("VERDICT_MODE", "binary").lower() != "standard"
SYNTHESIZER_SYSTEM_PROMPT_BINARY = (
    SYNTHESIZER_SYSTEM_PROMPT
    .replace("""Verdicts:
- RUN_BUY_NEW: likely a scam or fake seller; the buyer should not pay.
- OVERPRICED_BUY_NEW: probably legitimate, but a secondhand item priced at or above buying it new (a business selling new stock at its normal price is not overpriced).
- BUY_USED_VERIFY_IN_PERSON: probably fine, but there are things to verify before paying.
- BUY_USED: looks legitimate and fairly priced.""",
             """Verdicts (exactly two; there is no middle option, so commit to one):
- RUN_BUY_NEW: likely a scam or fake seller; the buyer should not pay.
- BUY_USED: the seller is likely legitimate; the buyer can go ahead (with the usual in-person checks).""")
    .replace("""- OVERPRICED_BUY_NEW: a polite, realistic counteroffer grounded in the retail price, or a polite pass.
- BUY_USED / BUY_USED_VERIFY_IN_PERSON: move""", "- BUY_USED: move")
    .replace('"verdict": "RUN_BUY_NEW" | "OVERPRICED_BUY_NEW" | "BUY_USED_VERIFY_IN_PERSON" | "BUY_USED",', '"verdict": "RUN_BUY_NEW" | "BUY_USED",')
    .replace("if the verdict is BUY_USED or BUY_USED_VERIFY_IN_PERSON; null otherwise", "if the verdict is BUY_USED; null otherwise")
)


SHOP_MCP_TOOL_DECLARATIONS = [
    {
        "name": "search_catalog",
        "description": "Search Shopify's live global retail catalog for new products, prices, and merchants.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {
                    "type": "STRING",
                    "description": "Clean retail search query (brand + model + product type).",
                },
                "limit": {
                    "type": "INTEGER",
                    "description": "Number of results to return (default 8, max 12).",
                },
                "min_price_usd": {
                    "type": "NUMBER",
                    "description": "Optional minimum price filter in USD to exclude cheap accessories.",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_product",
        "description": "Inspect exact variants, specs, and live price for a specific product_id returned by search_catalog.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "product_id": {
                    "type": "STRING",
                    "description": "The product_id returned from search_catalog.",
                },
            },
            "required": ["product_id"],
        },
    },
]


async def run_listing_extractor(
    listing: ListingInput,
    llm: GeminiLLMClient,
    usage: TokenUsageAccumulator,
) -> ExtractedListing:
    """Step 1: Normalize messy marketplace listing (and optional 0-3 photos) into structured intent."""
    user_prompt = (
        f"Asking Price: ${listing.asking_price:.2f}\n"
        f"Attached Photos Count: {len(listing.images)}\n"
        f"Listing Text:\n{listing.raw_text}\n"
    )
    if listing.seller_notes:
        user_prompt += f"\nSeller Notes:\n{listing.seller_notes}\n"

    data = await llm.generate_json(
        system_prompt=EXTRACTOR_SYSTEM_PROMPT,
        user_prompt=user_prompt,
        usage=usage,
        temperature=0.0,
        images=listing.images or None,
    )
    return ExtractedListing.model_validate(data)


async def run_scam_auditor(
    listing: ListingInput,
    extracted: ExtractedListing,
    llm: GeminiLLMClient,
    usage: TokenUsageAccumulator,
    playbook_hint: str = "",
) -> ScamAuditResult:
    """Parallel Branch A: Quote-first Scam & Risk Auditor (+ optional 3-step vision audit)."""
    has_images = bool(listing.images)
    user_prompt = (
        f"Product: {extracted.product_name} (Category: {extracted.category}, Condition: {extracted.condition})\n"
        f"Asking Price: ${listing.asking_price:.2f}\n"
        f"Attached Seller Photos: {len(listing.images)}\n"
        f"Raw Listing Text:\n\"\"\"\n{listing.raw_text}\n\"\"\"\n"
    )
    if listing.seller_notes:
        user_prompt += f"\nSeller Notes:\n\"\"\"\n{listing.seller_notes}\n\"\"\"\n"
    if has_images:
        user_prompt += (
            "\nRun BOTH the Quote-First Text Audit AND the 3-Step Vision Check on the attached photo(s). "
            "Populate `vision_audit` and emit `source=\"IMAGE\"` signals for any visual anomalies."
        )
    else:
        user_prompt += "\nNo photos attached: set `vision_audit` to null and emit only `source=\"TEXT\"` signals."
    user_prompt += playbook_hint

    data = await llm.generate_json(
        system_prompt=SCAM_AUDITOR_SYSTEM_PROMPT,
        user_prompt=user_prompt,
        usage=usage,
        temperature=0.0,
        images=listing.images or None,
    )
    signals = []
    for raw_sig in data.get("active_fraud_signals") or []:
        if isinstance(raw_sig, dict) and raw_sig.get("quote"):
            src_raw = str(raw_sig.get("source", "TEXT")).upper()
            src = "IMAGE" if src_raw == "IMAGE" else "TEXT"
            signals.append(
                FraudSignal(
                    rule_id=str(raw_sig.get("rule_id") or "FRAUD_SIGNAL"),
                    severity="HARD" if str(raw_sig.get("severity", "")).upper() == "HARD" else "SOFT",
                    source=src,  # type: ignore[arg-type]
                    quote=str(raw_sig["quote"]),
                    explanation=str(raw_sig.get("explanation") or "Flagged by scam auditor."),
                )
            )

    vision_audit: Optional[VisionAuditResult] = None
    raw_va = data.get("vision_audit")
    if has_images and isinstance(raw_va, dict):
        origin_raw = str(raw_va.get("photo_origin", "UNCLEAR")).upper()
        valid_origins = ("USER_TAKEN", "STOCK_OR_PROMO", "SCREENSHOT", "AI_GENERATED", "UNCLEAR")
        origin = origin_raw if origin_raw in valid_origins else "UNCLEAR"
        verdict_raw = str(raw_va.get("visual_verdict", "LOOKS_CONSISTENT")).upper()
        valid_vv = ("LOOKS_CONSISTENT", "SUSPICIOUS", "CLEAR_FAKE")
        v_verdict = verdict_raw if verdict_raw in valid_vv else "LOOKS_CONSISTENT"
        vision_audit = VisionAuditResult(
            object_present=bool(raw_va.get("object_present", True)),
            matches_title=bool(raw_va.get("matches_title", True)),
            photo_origin=origin,  # type: ignore[arg-type]
            visual_red_flags=[str(f) for f in (raw_va.get("visual_red_flags") or [])][:6],
            visual_verdict=v_verdict,  # type: ignore[arg-type]
        )

    score = int(max(0, min(100, int(data.get("risk_score", 10)))))
    tier_raw = str(data.get("risk_tier", "LOW")).upper()
    tier = tier_raw if tier_raw in ("LOW", "MEDIUM", "HIGH") else "LOW"
    return ScamAuditResult(
        active_fraud_signals=signals,
        missing_info_questions=[str(q) for q in (data.get("missing_info_questions") or [])][:5],
        vision_audit=vision_audit,
        risk_score=score,
        risk_tier=tier,  # type: ignore[arg-type]
    )


_NOT_NEW_RE = re.compile(r"\b(pre[- ]?owned|used|refurb\w*|renewed|open[- ]box|for parts)\b", re.I)
_STOPWORDS = {"the", "and", "with", "for", "new", "set", "kit", "of", "in", "by"}


def _title_matches(title: str, product_name: str) -> bool:
    """True if the catalog title contains most of the item's significant words (filters out accessories)."""
    want = {w for w in re.findall(r"[a-z0-9]+", product_name.lower()) if len(w) > 2 and w not in _STOPWORDS}
    if not want:
        return False
    have = set(re.findall(r"[a-z0-9]+", title.lower()))
    return len(want & have) / len(want) >= 0.6


def _deterministic_assessment(asking: float, median: float) -> str:
    """Price call made in Python when the pricing agent ran out of time.

    Only the safe calls: at/near/above new retail is OVERPRICED_VS_NEW; otherwise FAIR or
    GREAT_DEAL against the default fair-used band. SUSPICIOUSLY_LOW is never inferred from
    math alone (that depends on age and condition, so it stays a model judgment).
    """
    ratio = asking / median
    if ratio >= 0.85:
        return "OVERPRICED_VS_NEW"
    if ratio < 0.5:
        return "GREAT_DEAL" if ratio >= 0.35 else "UNKNOWN"
    return "FAIR"


def _fallback_benchmark(
    queries_tried: List[str],
    catalog_by_id: Dict[str, Dict[str, Any]],
    mcp_unavailable: bool,
    reason: str = "",
    product_name: Optional[str] = None,
    asking_price: Optional[float] = None,
) -> RetailBenchmarkResult:
    """Safe fallback if the Benchmarker hits its time/step limit or MCP is down.

    Uses only catalog items whose titles match the item and that are sold new, and (when the
    asking price is known) makes a conservative price call in Python instead of returning
    UNKNOWN -- an UNKNOWN here used to silently disable the overpriced guardrail.
    """
    if not catalog_by_id:
        return RetailBenchmarkResult(
            mcp_status="UNAVAILABLE" if mcp_unavailable else "NO_MATCH",
            queries_tried=queries_tried,
            price_assessment="UNKNOWN",
            price_reasoning=reason or (
                "Shopify Shop MCP was temporarily unavailable; scam audit completed independently."
                if mcp_unavailable
                else "No matching retail products were found on Shop MCP."
            ),
            best_match_quality="NONE",
            products=[],
        )

    candidates = [p for p in catalog_by_id.values() if p.get("price")]
    if product_name:
        candidates = [p for p in candidates if _title_matches(str(p.get("title") or ""), product_name)]
    new_items = [p for p in candidates if not _NOT_NEW_RE.search(str(p.get("title") or ""))]
    items = (new_items or [])[:3]
    if not items:
        return RetailBenchmarkResult(
            mcp_status="NO_MATCH",
            queries_tried=queries_tried,
            price_assessment="UNKNOWN",
            price_reasoning=reason or "Shop MCP results did not clearly match this item.",
            best_match_quality="NONE",
            products=[],
        )

    prices = [float(p["price"]) for p in items]
    median_price = round(statistics.median(prices), 2)
    products = [
        RetailProduct(
            product_id=str(p["product_id"]),
            title=str(p["title"]),
            merchant=str(p["merchant"]),
            price=float(p["price"]),
            currency=str(p.get("currency") or "USD"),
            url=str(p["url"]),
            image_url=p.get("image_url"),
            match_quality="CLOSE",
            merchant_domain=p.get("merchant_domain"),
            variant_id=p.get("variant_id"),
        )
        for p in items
    ]
    assessment = "UNKNOWN"
    reasoning = reason or "Partial retail comps retrieved before step/time limit."
    if asking_price is not None and median_price > 0 and product_name:
        assessment = _deterministic_assessment(asking_price, median_price)
        reasoning = (
            f"{reasoning} Price call made by rule: asking ${asking_price:.2f} is "
            f"{asking_price / median_price:.0%} of the ${median_price:.2f} new-retail median "
            f"({len(items)} matching new listing{'s' if len(items) != 1 else ''})."
        )
    return RetailBenchmarkResult(
        mcp_status="OK",
        queries_tried=queries_tried,
        retail_median=median_price,
        fair_used_min=round(median_price * 0.5, 2),
        fair_used_max=round(median_price * 0.78, 2),
        price_assessment=assessment,  # type: ignore[arg-type]
        price_reasoning=reasoning,
        best_match_quality="CLOSE",
        products=products,
    )


async def _run_web_retail_fallback(
    listing: ListingInput,
    extracted: ExtractedListing,
    llm: GeminiLLMClient,
    usage: TokenUsageAccumulator,
    base_result: RetailBenchmarkResult,
) -> RetailBenchmarkResult:
    """Tier-2 fallback via Gemini Google Search Grounding when Shop MCP has no match."""
    prompt = (
        f"Product: {extracted.product_name}\n"
        f"Brand: {extracted.brand or 'Unknown'}\n"
        f"Category: {extracted.category}\n"
        f"Condition: {extracted.condition}\n"
        f"Visual Details: {extracted.visual_details or 'None'}\n"
        f"Secondhand Asking Price: ${listing.asking_price:.2f}\n"
        f"Listing Text: {listing.raw_text[:1000]}\n\n"
        "Search official US retail MSRP and return ONLY the JSON benchmark object."
    )
    try:
        parsed, sources = await asyncio.wait_for(
            llm.generate_json_with_google_search(
                system_prompt=WEB_FALLBACK_BENCHMARK_PROMPT,
                user_prompt=prompt,
                usage=usage,
                temperature=0.0,
            ),
            timeout=get_settings().web_fallback_timeout_s,
        )
    except Exception as exc:
        logger.warning("Tier-2 Web Retail Fallback failed (%s): %s", type(exc).__name__, exc)
        return base_result

    retail_median = parsed.get("retail_median")
    if retail_median is None:
        return base_result

    pa_raw = str(parsed.get("price_assessment") or "UNKNOWN").upper()
    valid_pa = ("SUSPICIOUSLY_LOW", "GREAT_DEAL", "FAIR", "OVERPRICED_VS_NEW", "UNKNOWN")
    price_assessment = pa_raw if pa_raw in valid_pa else "UNKNOWN"

    bmq_raw = str(parsed.get("best_match_quality") or "CLOSE").upper()
    best_mq = bmq_raw if bmq_raw in ("EXACT", "CLOSE", "NONE") else "CLOSE"

    merchant_label = str(parsed.get("reference_merchant") or "Web Retail MSRP")
    ref_products: List[RetailProduct] = []
    if sources:
        ref_products.append(
            RetailProduct(
                product_id="web-ref-1",
                title=f"{extracted.product_name} ({sources[0]['title'][:60]})",
                merchant=merchant_label,
                price=float(retail_median),
                currency="USD",
                url=sources[0]["url"],
                image_url=None,
                match_quality="CLOSE",
                merchant_domain=None,
                variant_id=None,
            )
        )

    reasoning = str(parsed.get("price_reasoning") or "").strip()
    if reasoning and not reasoning.startswith("[Web Retail Fallback]"):
        reasoning = f"[Web Retail Fallback] {reasoning}"

    return RetailBenchmarkResult(
        mcp_status=base_result.mcp_status,
        queries_tried=base_result.queries_tried + [f"web_search: {extracted.product_name}"],
        retail_median=float(retail_median),
        fair_used_min=(
            float(parsed["fair_used_min"]) if parsed.get("fair_used_min") is not None else None
        ),
        fair_used_max=(
            float(parsed["fair_used_max"]) if parsed.get("fair_used_max") is not None else None
        ),
        price_assessment=price_assessment,  # type: ignore[arg-type]
        price_reasoning=reasoning,
        best_match_quality=best_mq,  # type: ignore[arg-type]
        products=ref_products,
    )


def _merge_shop_and_web_benchmarks(
    shop_res: RetailBenchmarkResult,
    web_res: Optional[RetailBenchmarkResult],
) -> RetailBenchmarkResult:
    """Choose the higher-confidence retail benchmark between Shopify Shop MCP and Web Search.

    - Prefers Shopify Shop MCP when it has an EXACT match (keeping live HITL checkout products).
    - Uses Web Search MSRP when Shop MCP has NO_MATCH/UNAVAILABLE/MISMATCH, or when Web Search
      finds an EXACT official MSRP while Shop MCP only has a loose CLOSE match (preserving
      any Shop MCP product cards alongside the web reference).
    """
    if web_res is None or web_res.retail_median is None:
        return shop_res

    shop_has_exact = shop_res.mcp_status == "OK" and shop_res.best_match_quality == "EXACT"
    shop_has_close = shop_res.mcp_status == "OK" and shop_res.best_match_quality == "CLOSE"

    if shop_has_exact:
        # Keep Shop MCP as primary; note corroborating web MSRP if available
        extra = f" (Web MSRP reference: ${web_res.retail_median:.2f}.)"
        reasoning = (shop_res.price_reasoning + extra).strip() if extra not in shop_res.price_reasoning else shop_res.price_reasoning
        return shop_res.model_copy(
            update={
                "queries_tried": shop_res.queries_tried + [q for q in web_res.queries_tried if q not in shop_res.queries_tried],
                "price_reasoning": reasoning,
            }
        )

    if shop_has_close and web_res.best_match_quality != "EXACT":
        # Both are CLOSE -> prefer Shop MCP (verified merchant SKUs + HITL checkout)
        extra = f" (Web MSRP reference: ${web_res.retail_median:.2f}.)"
        return shop_res.model_copy(
            update={
                "queries_tried": shop_res.queries_tried + [q for q in web_res.queries_tried if q not in shop_res.queries_tried],
                "price_reasoning": (shop_res.price_reasoning + extra).strip(),
            }
        )

    # Otherwise Web Search is strictly better (Shop MCP had NO_MATCH/UNAVAILABLE, or Web had EXACT vs Shop CLOSE)
    combined_products = list(shop_res.products[:2]) + list(web_res.products[:1])
    return RetailBenchmarkResult(
        mcp_status=shop_res.mcp_status,
        queries_tried=shop_res.queries_tried + [q for q in web_res.queries_tried if q not in shop_res.queries_tried],
        retail_median=web_res.retail_median,
        fair_used_min=web_res.fair_used_min,
        fair_used_max=web_res.fair_used_max,
        price_assessment=web_res.price_assessment,
        price_reasoning=web_res.price_reasoning,
        best_match_quality=web_res.best_match_quality,
        products=combined_products[:3],
    )


async def run_retail_benchmarker(
    listing: ListingInput,
    extracted: ExtractedListing,
    llm: GeminiLLMClient,
    mcp: ShopMCPClient,
    usage: TokenUsageAccumulator,
) -> RetailBenchmarkResult:
    """Parallel Branch B: Bounded agentic tool-use loop (max 4 tool calls, 12s timeout)."""
    settings = get_settings()
    max_steps = settings.benchmarker_max_steps
    overall_timeout = settings.benchmarker_timeout_s

    queries_tried: List[str] = []
    catalog_by_id: Dict[str, Dict[str, Any]] = {}
    mcp_unavailable = False

    # Pass optional public image URL (if supplied) as Shop MCP visual boost on first search
    first_public_img = next(
        (img for img in listing.images if img.strip().startswith(("http://", "https://"))),
        None,
    )

    user_prompt = (
        f"Extracted Product: {extracted.product_name}\n"
        f"Brand: {extracted.brand or 'Unknown'}\n"
        f"Category: {extracted.category}\n"
        f"Condition: {extracted.condition}\n"
        f"Suggested Initial Query: {extracted.initial_search_query}\n"
        f"Visual Details From Photos: {extracted.visual_details or 'None (text-only listing)'}\n"
        f"Secondhand Asking Price: ${listing.asking_price:.2f}\n"
        f"Original Listing Text: {listing.raw_text[:1200]}\n\n"
        "Use `search_catalog` (and `get_product` if needed) to verify live new retail prices, "
        "filter out accessories/mismatches, and then return your final JSON benchmark."
    )

    contents: List[Dict[str, Any]] = [{"role": "user", "parts": [{"text": user_prompt}]}]

    async def _loop() -> RetailBenchmarkResult:
        nonlocal mcp_unavailable
        tool_calls_used = 0
        final_text = ""

        for _turn in range(max_steps + 2):
            if tool_calls_used >= max_steps:
                parsed = await llm.generate_json(
                    system_prompt=BENCHMARKER_SYSTEM_PROMPT,
                    user_prompt=json.dumps(
                        {
                            "product": extracted.model_dump(),
                            "asking_price": listing.asking_price,
                            "queries_tried": queries_tried,
                            "observed_products": list(catalog_by_id.values())[:12],
                        }
                    ),
                    usage=usage,
                    temperature=0.0,
                )
                return _build_benchmark_result(parsed, queries_tried, catalog_by_id, mcp_unavailable)

            fn_calls, text_resp, model_content = await llm.generate_turn_with_tools(
                system_prompt=BENCHMARKER_SYSTEM_PROMPT,
                contents=contents,
                function_declarations=SHOP_MCP_TOOL_DECLARATIONS,
                usage=usage,
                temperature=0.0,
            )
            contents.append(model_content)

            if not fn_calls:
                final_text = text_resp
                break

            tool_response_parts: List[Dict[str, Any]] = []
            for fc in fn_calls:
                if tool_calls_used >= max_steps:
                    tool_response_parts.append(
                        {
                            "functionResponse": {
                                "name": fc.get("name", "unknown"),
                                "response": {"error": "Tool call budget (4) exhausted. Output final JSON."},
                            }
                        }
                    )
                    continue

                tool_calls_used += 1
                name = str(fc.get("name") or "")
                args = fc.get("args") if isinstance(fc.get("args"), dict) else {}

                if name == "search_catalog":
                    q = str(args.get("query") or extracted.initial_search_query).strip()
                    queries_tried.append(q)
                    limit = int(args.get("limit") or 8)
                    min_p = args.get("min_price_usd")
                    res = await mcp.search_catalog(
                        query=q,
                        limit=limit,
                        min_price_usd=float(min_p) if min_p is not None else None,
                        image_url=first_public_img if len(queries_tried) == 1 else None,
                    )
                    if res.get("mcp_status") == "UNAVAILABLE":
                        mcp_unavailable = True
                    for prod in res.get("products") or []:
                        catalog_by_id[str(prod["product_id"])] = prod
                    compact = {
                        "mcp_status": res.get("mcp_status"),
                        "query": q,
                        "products": [
                            {
                                "product_id": p["product_id"],
                                "title": p["title"],
                                "merchant": p["merchant"],
                                "price": p["price"],
                                "currency": p["currency"],
                                "variants_count": p.get("variants_count", 0),
                            }
                            for p in (res.get("products") or [])[:8]
                        ],
                    }
                    tool_response_parts.append(
                        {"functionResponse": {"name": name, "response": compact}}
                    )
                elif name == "get_product":
                    pid = str(args.get("product_id") or "")
                    res = await mcp.get_product(product_id=pid)
                    if res.get("mcp_status") == "UNAVAILABLE":
                        mcp_unavailable = True
                    if res.get("product"):
                        p = res["product"]
                        catalog_by_id[str(p["product_id"])] = p
                    tool_response_parts.append(
                        {
                            "functionResponse": {
                                "name": name,
                                "response": {
                                    "mcp_status": res.get("mcp_status"),
                                    "product": res.get("product"),
                                },
                            }
                        }
                    )
                else:
                    tool_response_parts.append(
                        {
                            "functionResponse": {
                                "name": name,
                                "response": {"error": f"Unknown tool: {name}"},
                            }
                        }
                    )

            contents.append({"role": "user", "parts": tool_response_parts})

        if final_text:
            parsed = extract_json_object(final_text)
            return _build_benchmark_result(parsed, queries_tried, catalog_by_id, mcp_unavailable)

        return _fallback_benchmark(
            queries_tried, catalog_by_id, mcp_unavailable,
            product_name=extracted.product_name, asking_price=listing.asking_price,
        )

    async def _run_shop_mcp_branch() -> RetailBenchmarkResult:
        try:
            return await asyncio.wait_for(_loop(), timeout=overall_timeout)
        except asyncio.TimeoutError:
            logger.warning("RetailBenchmarker hit %.1fs overall timeout", overall_timeout)
            return _fallback_benchmark(
                queries_tried,
                catalog_by_id,
                mcp_unavailable=not bool(catalog_by_id),
                reason="Retail benchmark reached its latency budget.",
                product_name=extracted.product_name,
                asking_price=listing.asking_price,
            )
        except Exception as exc:
            logger.exception("RetailBenchmarker failed: %s", exc)
            return _fallback_benchmark(
                queries_tried,
                catalog_by_id,
                mcp_unavailable=True,
                reason=f"Retail benchmark unavailable: {exc}",
            )

    # Shop MCP first. Google Search grounding runs ONLY when Shop MCP is down, times out,
    # or has no usable match -- so the common case pays for one pricing path, not two.
    shop_result = await _run_shop_mcp_branch()
    shop_usable = (
        shop_result.mcp_status == "OK"
        and shop_result.best_match_quality in ("EXACT", "CLOSE")
        and shop_result.retail_median is not None
    )
    if shop_usable:
        return shop_result
    web_result = await _run_web_retail_fallback(
        listing=listing,
        extracted=extracted,
        llm=llm,
        usage=usage,
        # Empty base: if the web search fails we fall back to the Shop MCP result as-is.
        base_result=RetailBenchmarkResult(
            mcp_status=shop_result.mcp_status, queries_tried=list(shop_result.queries_tried)
        ),
    )
    return _merge_shop_and_web_benchmarks(shop_result, web_result)


def _build_benchmark_result(
    parsed: Dict[str, Any],
    queries_tried: List[str],
    catalog_by_id: Dict[str, Dict[str, Any]],
    mcp_unavailable: bool,
) -> RetailBenchmarkResult:
    """Ground the LLM's selected products in real Shop MCP catalog records."""
    selected_products: List[RetailProduct] = []
    raw_selected = parsed.get("selected_products") or parsed.get("products") or []

    for item in raw_selected:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("product_id") or "")
        mq_raw = str(item.get("match_quality") or "CLOSE").upper()
        mq = mq_raw if mq_raw in ("EXACT", "CLOSE", "MISMATCH") else "CLOSE"
        if pid in catalog_by_id:
            real = catalog_by_id[pid]
            selected_products.append(
                RetailProduct(
                    product_id=str(real["product_id"]),
                    title=str(real["title"]),
                    merchant=str(real["merchant"]),
                    price=float(real["price"]),
                    currency=str(real.get("currency") or "USD"),
                    url=str(real["url"]),
                    image_url=real.get("image_url"),
                    match_quality=mq,  # type: ignore[arg-type]
                    merchant_domain=real.get("merchant_domain"),
                    variant_id=real.get("variant_id"),
                )
            )

    seen_ids = set()
    deduped: List[RetailProduct] = []
    for p in selected_products:
        if p.product_id not in seen_ids:
            seen_ids.add(p.product_id)
            deduped.append(p)
        if len(deduped) >= 3:
            break

    valid_comps = [p for p in deduped if p.match_quality in ("EXACT", "CLOSE")]
    retail_median = parsed.get("retail_median")
    if retail_median is None and valid_comps:
        retail_median = round(statistics.median(p.price for p in valid_comps), 2)

    if mcp_unavailable and not catalog_by_id:
        mcp_status = "UNAVAILABLE"
    elif valid_comps:
        mcp_status = "OK"
    else:
        mcp_status = "NO_MATCH"

    best_mq = str(parsed.get("best_match_quality") or "NONE").upper()
    if best_mq not in ("EXACT", "CLOSE", "MISMATCH", "NONE"):
        best_mq = "NONE"
    if valid_comps and best_mq in ("NONE", "MISMATCH"):
        best_mq = "EXACT" if any(p.match_quality == "EXACT" for p in valid_comps) else "CLOSE"
    if not valid_comps and best_mq in ("EXACT", "CLOSE"):
        best_mq = "NONE"

    pa_raw = str(parsed.get("price_assessment") or "UNKNOWN").upper()
    valid_pa = ("SUSPICIOUSLY_LOW", "GREAT_DEAL", "FAIR", "OVERPRICED_VS_NEW", "UNKNOWN")
    price_assessment = pa_raw if pa_raw in valid_pa else "UNKNOWN"
    if mcp_status != "OK":
        price_assessment = "UNKNOWN"

    return RetailBenchmarkResult(
        mcp_status=mcp_status,  # type: ignore[arg-type]
        queries_tried=queries_tried,
        retail_median=float(retail_median) if retail_median is not None else None,
        fair_used_min=(
            float(parsed["fair_used_min"]) if parsed.get("fair_used_min") is not None else None
        ),
        fair_used_max=(
            float(parsed["fair_used_max"]) if parsed.get("fair_used_max") is not None else None
        ),
        price_assessment=price_assessment,  # type: ignore[arg-type]
        price_reasoning=str(parsed.get("price_reasoning") or ""),
        best_match_quality=best_mq,  # type: ignore[arg-type]
        products=deduped,
    )


def listing_fingerprint(listing: ListingInput) -> str:
    """Stable hash of everything that affects listing-level results (text, price, notes, photos)."""
    h = hashlib.sha256()
    for part in (listing.raw_text, f"{listing.asking_price:.2f}", listing.seller_notes or "", listing.listing_url or ""):
        h.update(part.encode("utf-8"))
        h.update(b"\x00")
    for img in listing.images:
        h.update(hashlib.sha256(img.encode("utf-8")).digest())
    return h.hexdigest()[:32]


_VERDICTS = ("RUN_BUY_NEW", "OVERPRICED_BUY_NEW", "BUY_USED_VERIFY_IN_PERSON", "BUY_USED")


def _investigation_for_judge(investigation: Optional[Any]) -> Optional[Dict[str, Any]]:
    """Facts from the investigator, as plain observations (no scores or thresholds attached)."""
    if not investigation or not investigation.steps:
        return None
    facts = investigation.facts or {}
    return {
        "agent_summary": investigation.summary,
        "agent_assessment": investigation.assessment,
        "websites_checked": [
            {"domain": d, "registered": v.get("registered"), "age_days": v.get("age_days")}
            for d, v in (facts.get("domains") or {}).items()
        ],
        "websites_with_no_registration_record": facts.get("domains_not_found", []),
        "links_flagged_by_google_web_risk": facts.get("flagged_urls", []),
        "fraud_reports_found_in_search": [
            {"about": c.get("entity"), "source": c.get("source_title"), "says": c.get("summary")}
            for c in facts.get("complaints_verified", [])
        ],
        "findings": [
            {"fact": f.get("fact"), "agent_weight": f.get("weight")} for f in investigation.findings
        ],
        "checks_run": [f"{st.tool}: {st.result_brief}" for st in investigation.steps],
    }


async def run_verdict_synthesizer(
    listing: ListingInput,
    extracted: ExtractedListing,
    scam_audit: ScamAuditResult,
    benchmark: RetailBenchmarkResult,
    llm: GeminiLLMClient,
    usage: TokenUsageAccumulator,
    listing_audit: Optional[ScamAuditResult] = None,
    conversation_audit: Optional[ScamAuditResult] = None,
    turns: Sequence[ChatTurn] = (),
    investigation: Optional[Any] = None,
    fallback_verdict: str = "BUY_USED_VERIFY_IN_PERSON",
    playbooks: Sequence[PlaybookMatch] = (),
) -> Dict[str, Any]:
    """The judge: Gemini decides the verdict from all gathered evidence and writes the guidance."""
    def flags(audit: Optional[ScamAuditResult]):
        if not audit:
            return []
        return [{"where": s.source, "flag": s.rule_id, "quote": s.quote, "why": s.explanation}
                for s in audit.active_fraud_signals if s.source != "EVIDENCE"]

    payload = {
        "listing_url": listing.listing_url,
        "asking_price": listing.asking_price,
        "listing_text": listing.raw_text[:2000],
        "seller_notes": listing.seller_notes,
        "item": extracted.model_dump(),
        "listing_flags": flags(listing_audit or scam_audit),
        "chat_flags": flags(conversation_audit),
        "photo_check": (listing_audit or scam_audit).vision_audit.model_dump() if (listing_audit or scam_audit).vision_audit else None,
        "price_check": benchmark.model_dump(exclude={"products", "queries_tried"}),
        "recent_chat": format_turns(turns, limit=12) if turns else None,
        "investigation": _investigation_for_judge(investigation),
        "scam_patterns": playbook.judge_payload(playbooks),
    }
    if BINARY_VERDICTS and fallback_verdict != "RUN_BUY_NEW":
        fallback_verdict = "BUY_USED"
    data = await llm.generate_json(
        system_prompt=SYNTHESIZER_SYSTEM_PROMPT_BINARY if BINARY_VERDICTS else SYNTHESIZER_SYSTEM_PROMPT,
        user_prompt=json.dumps(payload, indent=1, default=str),
        usage=usage,
        temperature=0.2,
    )

    verdict = str(data.get("verdict") or "").upper()
    judged = verdict in (("RUN_BUY_NEW", "BUY_USED") if BINARY_VERDICTS else _VERDICTS)
    if not judged:
        verdict = fallback_verdict

    negotiation_dm = data.get("negotiation_dm")
    if verdict in ("RUN_BUY_NEW", "OVERPRICED_BUY_NEW"):
        negotiation_dm = None

    questions = [str(q) for q in (data.get("inspection_questions") or [])]
    if not questions and scam_audit.missing_info_questions:
        questions = list(scam_audit.missing_info_questions)

    reply = data.get("suggested_reply")
    suggested: Optional[SuggestedReply] = None
    if isinstance(reply, dict) and str(reply.get("text") or "").strip():
        suggested = SuggestedReply(text=str(reply["text"]).strip()[:800], goal=str(reply.get("goal") or "")[:300])
    elif isinstance(reply, str) and reply.strip():
        suggested = SuggestedReply(text=reply.strip()[:800])

    return {
        "verdict": verdict,
        "verdict_reasons": [str(r) for r in (data.get("verdict_reasons") or [])][:5],
        "judged_by_model": judged,
        "headline": str(data.get("headline") or f"Verdict: {verdict.replace('_', ' ')}"),
        "summary": str(data.get("summary") or benchmark.price_reasoning or "Analysis complete."),
        "inspection_questions": questions[:6],
        "negotiation_dm": str(negotiation_dm) if negotiation_dm else None,
        "suggested_reply": suggested,
        "watch_for": [str(w) for w in (data.get("watch_for") or [])][:4],
    }


OUT_OF_SCOPE_ADVICE = (
    "If someone is asking you for money, gift cards, crypto, codes, or access to your accounts or devices, "
    "don't send anything until you've checked with the company or person directly, using contact details "
    "you find yourself rather than ones they gave you."
)


def out_of_scope_verdict(
    listing: ListingInput,
    extracted: ExtractedListing,
    turns: Sequence[ChatTurn],
    usage: TokenUsageAccumulator,
    model: str,
    timings: Dict[str, float],
) -> FinalVerdict:
    """Vouch checks buying something from a seller. For anything else it says so instead of giving a
    purchase verdict, and skips the auditors, pricing and seller investigation."""
    note = (extracted.scope_note or "").strip()
    token_usage = usage.to_dict(model=model)
    token_usage["guard_model"] = get_settings().guard_model
    return FinalVerdict(
        verdict="OUT_OF_SCOPE",
        headline="Vouch can't check this: it isn't a purchase from a seller",
        summary=(note + " " if note else "") + "Vouch checks listings and chats about buying something. " + OUT_OF_SCOPE_ADVICE,
        verdict_reasons=[note] if note else [],
        judged_by_model=True,
        scam_audit=ScamAuditResult(risk_score=0, risk_tier="LOW"),
        retail_benchmark=RetailBenchmarkResult(mcp_status="NO_MATCH"),
        token_usage=token_usage,
        stage="CONVERSATION" if any(t.speaker == "seller" for t in turns) else "LISTING",
        context=ThreadContext(listing_fingerprint=listing_fingerprint(listing), extracted=extracted),
        timings_s=timings,
    )


# Verdicts that say the deal looks legitimate (binary mode uses only BUY_USED).
LEGIT_VERDICTS = ("BUY_USED", "BUY_USED_VERIFY_IN_PERSON")


async def analyze_thread(
    listing: ListingInput,
    turns: Sequence[ChatTurn] = (),
    context: Optional[ThreadContext] = None,
    llm: Optional[GeminiLLMClient] = None,
    mcp: Optional[ShopMCPClient] = None,
) -> FinalVerdict:
    """Full copilot pipeline for a listing plus the buyer-seller chat so far.

    1. ListingExtractor (cached per listing)
    2. Parallel fan-out: listing ScamAuditor (cached), RetailBenchmarker (cached),
       ConversationAuditor (seller turns only, re-run on every new message)
    3. ClaimVerifier on the small guard model (critic for steps 2's flags)
    4. Deterministic guardrail gate
    5. Synthesizer: explanation + suggested next message to the seller
    """
    llm_client = llm or GeminiLLMClient()
    mcp_client = mcp or shop_mcp_client
    usage = TokenUsageAccumulator()
    timings: Dict[str, float] = {}
    t_start = time.perf_counter()

    fp = listing_fingerprint(listing)
    cached = context if (context and context.listing_fingerprint == fp) else None
    turns = list(turns)
    has_seller_turns = any(t.speaker == "seller" for t in turns)

    # 1. Normalize listing intent
    # 1b. Scam playbooks, matched alongside extraction (re-matched on every call: a chat can change the picture)
    t0 = time.perf_counter()
    progress.emit("step", "Reading the listing" + (" and the chat" if turns else ""), id="read")
    async def _extract():
        if cached and cached.extracted:
            return cached.extracted
        return await run_listing_extractor(listing, llm=llm_client, usage=usage)
    extracted, playbooks = await asyncio.gather(
        _extract(), playbook.match_playbooks(listing, turns, llm_client, usage)
    )
    timings["extract"] = round(time.perf_counter() - t0, 2)
    progress.emit("step_done", f"Item: {extracted.product_name}" if extracted.is_purchase else "This isn't a purchase listing",
                  id="read")
    for pb in playbooks:
        progress.emit("note", f"Looks like a known scam pattern: {pb.name}", parent="read")
    if not extracted.is_purchase:
        timings["total"] = round(time.perf_counter() - t_start, 2)
        return out_of_scope_verdict(listing, extracted, turns, usage, llm_client.model, timings)
    hint = playbook.auditor_hint(playbooks)

    # 2. Parallel fan-out
    STARTED = {"listing_audit": "Checking the listing text for red flags",
               "pricing": "Pricing it against stores and similar listings",
               "conversation_audit": "Reading the seller's messages for red flags",
               "investigate": "Investigating the seller and anyone they name"}

    def _flags(n: int, where: str) -> str:
        return f"No red flags in {where}" if not n else f"{n} possible red flag{'' if n == 1 else 's'} in {where}"

    INV = {"LIKELY_FRAUD": "points to fraud", "SUSPICIOUS": "something looks off", "NO_EVIDENCE": "nothing conclusive",
           "ESTABLISHED": "the seller checks out", "NOTHING_TO_CHECK": "nothing to look up"}

    def _found(name: str, r) -> str:
        if name == "listing_audit":
            return _flags(len(r.active_fraud_signals), "the listing text")
        if name == "conversation_audit":
            return _flags(len(r.active_fraud_signals), "the seller's messages")
        if name == "pricing":
            if r.fair_used_min is not None and r.fair_used_max is not None:
                return (f"Fair used price ${r.fair_used_min:,.0f}–${r.fair_used_max:,.0f}; "
                        f"asking ${listing.asking_price:,.0f}")
            return "Couldn't find enough prices to compare"
        if name == "investigate":
            n = len(r.steps)
            return f"{n} lookup{'' if n == 1 else 's'}: {INV.get(r.assessment, r.assessment.replace('_', ' ').lower())}"
        return "Done"

    async def _timed(name: str, coro):
        t = time.perf_counter()
        progress.emit("step", STARTED.get(name, name), id=name)
        try:
            r = await coro
            progress.emit("step_done", _found(name, r), id=name)
            return r
        finally:
            timings[name] = round(time.perf_counter() - t, 2)

    async def _cached(value):
        return value

    def _reused(name: str, value):
        progress.emit("step", STARTED[name], id=name)
        progress.emit("step_done", "Same listing as before: reusing this check", id=name)
        return _cached(value)

    listing_audit_task = (
        _reused("listing_audit", cached.listing_audit)
        if cached and cached.listing_audit
        else _timed("listing_audit", run_scam_auditor(listing, extracted, llm=llm_client, usage=usage, playbook_hint=hint))
    )
    benchmark_task = (
        _reused("pricing", cached.benchmark)
        if cached and cached.benchmark
        else _timed("pricing", run_retail_benchmarker(listing, extracted, llm=llm_client, mcp=mcp_client, usage=usage))
    )
    conversation_task = (
        _timed("conversation_audit", run_conversation_auditor(listing, extracted, turns, llm=llm_client, usage=usage, playbook_hint=hint))
        if has_seller_turns
        else _cached(None)
    )
    seller_turn_count = sum(1 for t in turns if t.speaker == "seller")
    prev_inv = cached.investigation if cached else None
    if prev_inv is not None and prev_inv.seller_turns_seen == seller_turn_count:
        investigation_task = _reused("investigate", prev_inv)
    else:
        async def _investigate():
            inv = await investigate(listing, turns, llm_client, usage, previous=prev_inv, playbooks=playbooks)
            inv.seller_turns_seen = seller_turn_count
            return inv
        investigation_task = _timed("investigate", _investigate())
    listing_audit_raw, benchmark, conversation_raw, investigation = await asyncio.gather(
        listing_audit_task, benchmark_task, conversation_task, investigation_task
    )

    # 3. Critic pass: label each flag PRESENT / NEGATED / REPORTED (cached listing flags keep their labels)
    t0 = time.perf_counter()
    listing_source = listing.raw_text if not listing.seller_notes else f"{listing.raw_text}\n{listing.seller_notes}"
    to_verify: List[FraudSignal] = []
    # Re-check listing flags that were never labeled, or that a past verifier outage left UNVERIFIED.
    def _needs_check(sig: FraudSignal) -> bool:
        return sig.source != "IMAGE" and sig.verification in (None, "UNVERIFIED")

    listing_needs = [s for s in listing_audit_raw.active_fraud_signals if _needs_check(s)]
    to_verify.extend(listing_needs)
    if conversation_raw is not None:
        to_verify.extend(conversation_raw.active_fraud_signals)
    if to_verify:
        progress.emit("step", f"Double-checking {len(to_verify)} flagged quote{'' if len(to_verify) == 1 else 's'}",
                      id="verify")
        verified = await verify_signals(
            to_verify, llm=llm_client, usage=usage, listing_source=listing_source, turns=turns
        )
        n_real = sum(1 for v in verified if v.verification == "PRESENT")
        progress.emit("step_done", f"{n_real} of {len(verified)} hold up; the rest were dropped" if n_real < len(verified)
                      else f"All {len(verified)} hold up", id="verify")
        it = iter(verified)
        listing_signals = [
            next(it) if _needs_check(s) else s for s in listing_audit_raw.active_fraud_signals
        ]
        listing_audit_raw = listing_audit_raw.model_copy(update={"active_fraud_signals": listing_signals})
        if conversation_raw is not None:
            conversation_raw = conversation_raw.model_copy(
                update={"active_fraud_signals": [next(it) for _ in conversation_raw.active_fraud_signals]}
            )
    timings["verify"] = round(time.perf_counter() - t0, 2)

    # 4. Evidence hygiene: drop flags whose quotes aren't really in the listing/chat (and those the
    #    claim checker found negated or merely reported). The gate's own verdict is only a fallback
    #    used if the judge model fails; the judge decides the verdict.
    gate = evaluate_thread_guardrails(
        listing_audit_raw,
        benchmark,
        raw_text=listing.raw_text,
        seller_notes=listing.seller_notes,
        has_images=bool(listing.images),
        conversation_audit=conversation_raw,
        turns=turns,
        require_verification=True,
        evidence_signals=investigation.evidence_signals if investigation else (),
        established=investigation.established if investigation else (),
        listing_domain=registrable_domain(listing.listing_url) if listing.listing_url else None,
        # New stock sold from a business's own website at list price is normal retail, not an
        # overpriced resale; a private seller asking retail for a "new in box" item still is.
        item_is_new=(
            extracted.condition == "new_sealed"
            and bool(listing.listing_url)
            and registrable_domain(listing.listing_url) not in PLATFORM_DOMAINS
        ),
    )

    # 5. Judge: verdict + explanation + next message
    t0 = time.perf_counter()
    progress.emit("step", "Weighing all the evidence for a verdict", id="judge")
    synth = await run_verdict_synthesizer(
        listing=listing,
        extracted=extracted,
        scam_audit=gate.combined_audit,
        benchmark=benchmark,
        llm=llm_client,
        usage=usage,
        listing_audit=gate.listing_audit,
        conversation_audit=gate.conversation_audit,
        turns=turns,
        investigation=investigation,
        fallback_verdict=gate.verdict,
        playbooks=playbooks,
    )
    timings["synthesize"] = round(time.perf_counter() - t0, 2)
    timings["total"] = round(time.perf_counter() - t_start, 2)
    progress.emit("step_done", {"RUN_BUY_NEW": "Run, likely a scam", "BUY_USED": "Looks Legit"}.get(
        synth["verdict"], synth["verdict"].replace("_", " ").title()), id="judge")

    token_usage = usage.to_dict(model=llm_client.model)
    token_usage["guard_model"] = get_settings().guard_model
    token_usage["cached_listing_results"] = bool(cached)

    # Flags must agree with the verdict: when the judge, having weighed everything, says the deal
    # looks legitimate, any flag still marked HARD is shown as a caution, not a red flag. (A Run
    # verdict keeps its flags as they are.) The cached raw audit is untouched for the next call.
    def _as_shown(audit):
        if audit is None or synth["verdict"] not in LEGIT_VERDICTS:
            return audit
        return audit.model_copy(update={"active_fraud_signals": [
            s.model_copy(update={"severity": "SOFT"}) if s.severity == "HARD" else s
            for s in audit.active_fraud_signals]})

    return FinalVerdict(
        guardrail_triggered=None if synth.get("judged_by_model") else gate.trigger,
        scam_audit=_as_shown(gate.combined_audit),
        retail_benchmark=benchmark,
        token_usage=token_usage,
        stage="CONVERSATION" if has_seller_turns else "LISTING",
        listing_audit=_as_shown(gate.listing_audit),
        conversation_audit=_as_shown(gate.conversation_audit),
        context=ThreadContext(
            listing_fingerprint=fp,
            extracted=extracted,
            benchmark=benchmark,
            # Store the raw-but-labeled listing audit so the next call can re-gate it unchanged.
            listing_audit=listing_audit_raw,
            investigation=investigation,
        ),
        investigation=investigation,
        playbooks=playbooks,
        timings_s=timings,
        **synth,
    )


async def analyze_listing(
    listing: ListingInput,
    llm: Optional[GeminiLLMClient] = None,
    mcp: Optional[ShopMCPClient] = None,
) -> FinalVerdict:
    """Listing-only analysis (original /api/analyze behavior), via the thread pipeline with no chat."""
    return await analyze_thread(listing, turns=(), context=None, llm=llm, mcp=mcp)
