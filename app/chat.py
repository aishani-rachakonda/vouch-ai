"""Conversation copilot pieces: chat parsing and the seller-message auditor."""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Sequence

from app.config import get_settings
from app.llm_client import GeminiLLMClient, TokenUsageAccumulator
from app.policy import SCAM_POLICY
from app.schemas import (
    ChatParseResponse,
    ChatTurn,
    ExtractedListing,
    FraudSignal,
    ListingInput,
    ScamAuditResult,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Chat parsing
# ---------------------------------------------------------------------------

_BUYER_TAGS = ("me", "you", "buyer", "i")
_SELLER_TAGS = ("seller", "them", "they")
_LABEL_RE = re.compile(r"^\s*([A-Za-z][\w .'-]{0,40}?)\s*[:\-–]\s+(.+)$")

CHAT_TEXT_PARSER_PROMPT = """You turn a pasted buyer-seller chat (from a marketplace app, text messages, or email) into structured turns.
The person who pasted it is the BUYER. The other person is the SELLER.

Rules:
- Copy each message's text EXACTLY as written (same words, spelling, punctuation). Do not summarize or fix typos.
- Merge consecutive lines from the same person into one turn.
- Drop timestamps, read receipts, reactions, and other app system text that is not a message.
- Speaker hints: the app's label for the user's own messages means buyer; the other person's name or label means seller. If a seller name is given, use it.
- If the speaker is genuinely unclear, guess from content (the seller answers questions about the item) and set "needs_review": true.

Return ONLY JSON: {"turns": [{"speaker": "buyer" | "seller", "text": "..."}], "needs_review": true | false}"""

CHAT_SCREENSHOT_PARSER_PROMPT = """You transcribe screenshots of a buyer-seller chat from a messaging or marketplace app into structured turns.
The person who took the screenshots is the BUYER.

Rules:
- In chat apps the screenshot owner's own bubbles are on the RIGHT, usually in a color; the other person's are on the LEFT, usually gray or white. Right = BUYER, left = SELLER.
- Transcribe each bubble's text EXACTLY. Keep spelling and punctuation. Do not summarize.
- Keep chronological order across screenshots (they are given in order). Skip duplicated bubbles that appear in two overlapping screenshots.
- Ignore timestamps, names in headers, read receipts, reactions, keyboard, and app UI. For a photo bubble, write "[photo]".
- Merge consecutive bubbles from the same side into one turn.

Return ONLY JSON: {"turns": [{"speaker": "buyer" | "seller", "text": "..."}], "needs_review": true | false}"""


def parse_labeled_lines(text: str, seller_name: Optional[str] = None) -> Optional[List[ChatTurn]]:
    """Fast path: every message line starts with a speaker label ("Me: ...", "Seller: ...", "Dana: ...").

    Returns None if the text doesn't look like labeled lines (the LLM parser then takes over).
    Unlabeled lines are treated as continuations of the previous message.
    """
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return None
    seller_key = (seller_name or "").strip().lower()
    turns: List[ChatTurn] = []
    labeled = 0
    other_names = set()
    for ln in lines:
        m = _LABEL_RE.match(ln)
        if m:
            tag = m.group(1).strip().lower()
            body = m.group(2).strip()
            if tag in _BUYER_TAGS:
                speaker = "buyer"
            elif tag in _SELLER_TAGS or (seller_key and tag == seller_key):
                speaker = "seller"
            else:
                other_names.add(tag)
                speaker = "seller"
            labeled += 1
            if turns and turns[-1].speaker == speaker:
                turns[-1] = ChatTurn(speaker=speaker, text=f"{turns[-1].text}\n{body}")
            else:
                turns.append(ChatTurn(speaker=speaker, text=body))
        elif turns:
            turns[-1] = ChatTurn(speaker=turns[-1].speaker, text=f"{turns[-1].text}\n{ln.strip()}")
        else:
            return None
    # Need most lines labeled, and at most one unknown name (that name = the seller).
    if labeled < max(2, int(0.6 * len(lines))) or len(other_names) > 1:
        return None
    return turns


def _turns_from_json(data: Dict[str, Any]) -> List[ChatTurn]:
    turns: List[ChatTurn] = []
    for row in data.get("turns") or []:
        if not isinstance(row, dict):
            continue
        speaker = str(row.get("speaker") or "").lower()
        text = str(row.get("text") or "").strip()
        if speaker not in ("buyer", "seller") or not text:
            continue
        text = text[:4000]
        if turns and turns[-1].speaker == speaker:
            turns[-1] = ChatTurn(speaker=speaker, text=f"{turns[-1].text}\n{text}"[:4000])
        else:
            turns.append(ChatTurn(speaker=speaker, text=text))
    return turns


async def parse_chat(
    *,
    text: Optional[str],
    images: Sequence[str],
    seller_name: Optional[str],
    llm: GeminiLLMClient,
    usage: Optional[TokenUsageAccumulator] = None,
) -> ChatParseResponse:
    """Turn pasted chat text or chat screenshots into speaker-labeled turns."""
    usage = usage or TokenUsageAccumulator()
    settings = get_settings()

    if images:
        hint = f"Seller name (if visible): {seller_name}\n" if seller_name else ""
        data = await llm.generate_json(
            system_prompt=CHAT_SCREENSHOT_PARSER_PROMPT,
            user_prompt=f"{hint}{len(images)} screenshot(s) attached, in order.",
            usage=usage,
            temperature=0.0,
            images=list(images),
            max_images=6,
        )
        turns = _turns_from_json(data)
        return ChatParseResponse(
            turns=turns,
            method="LLM_SCREENSHOT" if turns else "EMPTY",
            needs_review=True,
            message=(
                f"Read {len(turns)} messages from {len(images)} screenshot(s). Check that left/right speakers are right."
                if turns
                else "Couldn't read any messages from the screenshot(s)."
            ),
        )

    text = (text or "").strip()
    if not text:
        return ChatParseResponse(turns=[], method="EMPTY", needs_review=False, message="Nothing to parse.")

    labeled = parse_labeled_lines(text, seller_name)
    if labeled:
        return ChatParseResponse(
            turns=labeled,
            method="LABELED_LINES",
            needs_review=False,
            message=f"Parsed {len(labeled)} messages from speaker labels.",
        )

    hint = f"Seller name: {seller_name}\n" if seller_name else ""
    data = await llm.generate_json(
        system_prompt=CHAT_TEXT_PARSER_PROMPT,
        user_prompt=f"{hint}Pasted chat:\n\"\"\"\n{text}\n\"\"\"",
        usage=usage,
        temperature=0.0,
        model=settings.guard_model,
        thinking_level="low",
    )
    turns = _turns_from_json(data)
    if not turns:
        # Last resort: treat the whole paste as one seller message so nothing is lost.
        turns = [ChatTurn(speaker="seller", text=text[:4000])]
        return ChatParseResponse(
            turns=turns, method="LLM_TEXT", needs_review=True,
            message="Couldn't split the chat; treated it as one seller message. Edit speakers if needed.",
        )
    return ChatParseResponse(
        turns=turns,
        method="LLM_TEXT",
        needs_review=bool(data.get("needs_review", True)),
        message=f"Split into {len(turns)} messages. Check the speaker on each one.",
    )


# ---------------------------------------------------------------------------
# Conversation auditor
# ---------------------------------------------------------------------------

CONVERSATION_AUDITOR_PROMPT = """You are Vouch's Conversation Auditor. You read the chat between a BUYER (our user) and a SELLER about a secondhand marketplace listing, and flag the SELLER's behavior against the scam policy below. Read the whole chat before deciding: a behavior can build up across several messages.

""" + SCAM_POLICY + """

CHAT RULES:
1. Only SELLER turns can be flagged. Never flag anything the BUYER wrote, even if the buyer offers to pay early.
2. Every signal must cite `turn_index` (the [n] of a SELLER turn) and a `quote` copied character-for-character from that turn.
3. A friendly seller who agrees to meet and let the buyer inspect before paying gets no signals.
4. `missing_info_questions`: 1-3 things the buyer should still ask or check, based on what has not been answered yet.

Return ONLY JSON:
{
  "active_fraud_signals": [
    {"rule_id": "policy code + short UPPER_SNAKE_CASE name, e.g. H3_THIRD_PARTY_CUSTODY", "severity": "HARD" | "SOFT", "turn_index": <int>, "quote": "exact text from that seller turn", "explanation": "1 sentence"}
  ],
  "missing_info_questions": ["..."],
  "risk_score": 0-100,
  "risk_tier": "LOW" | "MEDIUM" | "HIGH"
}"""


def format_turns(turns: Sequence[ChatTurn], limit: int = 40) -> str:
    start = max(0, len(turns) - limit)
    return "\n".join(f"[{i}] {turns[i].speaker.upper()}: {turns[i].text}" for i in range(start, len(turns)))


async def run_conversation_auditor(
    listing: ListingInput,
    extracted: ExtractedListing,
    turns: Sequence[ChatTurn],
    llm: GeminiLLMClient,
    usage: TokenUsageAccumulator,
    playbook_hint: str = "",
) -> ScamAuditResult:
    """Audit the seller's messages. Signals cite the seller turn they come from."""
    user_prompt = (
        f"Listing: {extracted.product_name} (category: {extracted.category}), asking ${listing.asking_price:.2f}\n"
        f"Listing text:\n\"\"\"\n{listing.raw_text[:1500]}\n\"\"\"\n\n"
        f"Conversation ({len(turns)} turns, numbered):\n{format_turns(turns)}\n"
    ) + playbook_hint
    data = await llm.generate_json(
        system_prompt=CONVERSATION_AUDITOR_PROMPT,
        user_prompt=user_prompt,
        usage=usage,
        temperature=0.0,
    )
    signals: List[FraudSignal] = []
    for raw in data.get("active_fraud_signals") or []:
        if not isinstance(raw, dict) or not raw.get("quote"):
            continue
        try:
            idx = int(raw.get("turn_index"))
        except (TypeError, ValueError):
            idx = None  # guardrails will search seller turns for the quote
        signals.append(
            FraudSignal(
                rule_id=str(raw.get("rule_id") or "CHAT_SIGNAL")[:60],
                severity="HARD" if str(raw.get("severity", "")).upper() == "HARD" else "SOFT",
                source="CHAT",
                quote=str(raw["quote"])[:500],
                explanation=str(raw.get("explanation") or "Flagged in seller messages.")[:400],
                turn_index=idx,
            )
        )
    try:
        score = max(0, min(100, int(data.get("risk_score", 10))))
    except (TypeError, ValueError):
        score = 10
    tier = str(data.get("risk_tier", "LOW")).upper()
    return ScamAuditResult(
        active_fraud_signals=signals,
        missing_info_questions=[str(q) for q in (data.get("missing_info_questions") or [])][:3],
        risk_score=score,
        risk_tier=tier if tier in ("LOW", "MEDIUM", "HIGH") else "LOW",  # type: ignore[arg-type]
    )
