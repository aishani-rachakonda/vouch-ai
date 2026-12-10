"""ClaimVerifier: a small-model critic for the scam auditors' flags.

The auditors (generators) propose fraud signals with a quote. Python already checks
that each quote really exists. This critic answers the question Python can't:
does the seller actually propose / do the risky thing, or is it negated or reported?

    the seller asks for the behavior                     -> PRESENT
    the text refuses or warns against it                 -> NEGATED
    it's about someone else, the past, or a hypothetical -> REPORTED_OR_HYPOTHETICAL

Design:
- One batched call per analysis on the small guard model (GUARD_MODEL, default
  gemini-4-hydrogen) at LOW thinking.
- Dynamic reasoning effort: only claims answered below GUARD_ESCALATE_BELOW
  confidence are re-asked at HIGH thinking.
- The critic only labels. app/guardrails.py turns labels into verdicts, and treats
  a missing label as "UNVERIFIED" (HARD -> SOFT), so a verifier outage can never
  block a listing on its own.
"""

from __future__ import annotations

import json
import logging
from typing import Dict, List, Optional, Sequence, Tuple

from app.config import get_settings
from app.llm_client import GeminiLLMClient, TokenUsageAccumulator
from app.schemas import ChatTurn, FraudSignal

logger = logging.getLogger(__name__)

VERIFIER_SYSTEM_PROMPT = """You are Vouch's Claim Verifier. Another model flagged a risky behavior in a secondhand marketplace listing or in the seller's chat messages, and quoted the text it relied on. For each claim, read the quote IN ITS FULL CONTEXT and decide:

- "PRESENT": the seller (or the listing) really is doing, asking for, or proposing the flagged behavior.
- "NEGATED": the text refuses, denies, rules out, or warns against that behavior.
- "REPORTED_OR_HYPOTHETICAL": the behavior is only mentioned - attributed to someone else, described as a past event, asked as a question, or posed as a hypothetical.

Judge only whether the flagged behavior is present in this text. Do not judge whether the deal is good.
Return ONLY JSON: {"results": [{"id": <int>, "label": "PRESENT" | "NEGATED" | "REPORTED_OR_HYPOTHETICAL", "confidence": <0.0-1.0>}]}"""


def _context_for(sig: FraudSignal, listing_source: str, turns: Sequence[ChatTurn]) -> str:
    if sig.source == "CHAT" and sig.turn_index is not None and 0 <= sig.turn_index < len(turns):
        start = max(0, sig.turn_index - 1)
        lines = []
        for i in range(start, sig.turn_index + 1):
            t = turns[i]
            lines.append(f"{t.speaker.upper()}: {t.text}")
        return "\n".join(lines)
    return f"LISTING: {listing_source[:1500]}"


async def _ask(
    llm: GeminiLLMClient,
    usage: TokenUsageAccumulator,
    items: List[Dict],
    thinking_level: str,
    model: str,
) -> Dict[int, Tuple[str, float]]:
    data = await llm.generate_json(
        system_prompt=VERIFIER_SYSTEM_PROMPT,
        user_prompt=json.dumps({"claims": items}, ensure_ascii=False),
        usage=usage,
        temperature=0.0,
        model=model,
        thinking_level=thinking_level,
    )
    out: Dict[int, Tuple[str, float]] = {}
    for row in data.get("results") or []:
        if not isinstance(row, dict):
            continue
        try:
            rid = int(row.get("id"))
        except (TypeError, ValueError):
            continue
        label = str(row.get("label") or "").upper()
        if label not in ("PRESENT", "NEGATED", "REPORTED_OR_HYPOTHETICAL"):
            continue
        try:
            conf = float(row.get("confidence", 0.5))
        except (TypeError, ValueError):
            conf = 0.5
        out[rid] = (label, max(0.0, min(1.0, conf)))
    return out


async def verify_signals(
    signals: List[FraudSignal],
    *,
    llm: GeminiLLMClient,
    usage: TokenUsageAccumulator,
    listing_source: str,
    turns: Sequence[ChatTurn] = (),
    model: Optional[str] = None,
) -> List[FraudSignal]:
    """Return copies of `signals` with verification labels set (IMAGE signals untouched).

    Signals that could not be checked get verification="UNVERIFIED".
    """
    settings = get_settings()
    model = model or settings.guard_model
    checkable = [(i, s) for i, s in enumerate(signals) if s.source != "IMAGE"]
    if not checkable:
        return list(signals)

    items = [
        {
            "id": i,
            "claim": f"{s.rule_id}: {s.explanation}",
            "quote": s.quote,
            "context": _context_for(s, listing_source, turns),
        }
        for i, s in checkable
    ]

    labels: Dict[int, Tuple[str, float, str]] = {}
    try:
        first = await _ask(llm, usage, items, "low", model)
        for rid, (label, conf) in first.items():
            labels[rid] = (label, conf, "low")
        unsure = [it for it in items if it["id"] not in first or first[it["id"]][1] < settings.guard_escalate_below]
        if unsure:
            second = await _ask(llm, usage, unsure, "high", model)
            for rid, (label, conf) in second.items():
                labels[rid] = (label, conf, "high")
    except Exception as exc:  # verifier outage must never block or crash the analysis
        logger.warning("ClaimVerifier failed (%s): %s", type(exc).__name__, exc)

    out: List[FraudSignal] = []
    for i, s in enumerate(signals):
        if s.source == "IMAGE":
            out.append(s)
        elif i in labels:
            label, conf, effort = labels[i]
            out.append(
                s.model_copy(
                    update={"verification": label, "verifier_confidence": conf, "verifier_effort": effort}
                )
            )
        else:
            out.append(s.model_copy(update={"verification": "UNVERIFIED"}))
    return out
