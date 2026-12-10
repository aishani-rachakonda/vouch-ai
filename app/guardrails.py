"""Deterministic Python guardrails for Vouch.

The LLM agents *propose* fraud signals; this module decides what they are worth.

1. Location check (free, deterministic): every TEXT quote must appear in the listing
   text, and every CHAT quote must appear in the SELLER message it cites. Buyer
   messages can never produce a signal against the seller.
2. Meaning check (labels from the ClaimVerifier, see app/verifier.py): a quote that
   exists but is negated ("no deposits, cash only") or only reported ("the last guy
   asked me for a code") is dismissed. If the verifier could not run, HARD signals
   are downgraded to SOFT -- an unverified claim can warn, but never block.
3. Verdict gate: a fixed priority order of rules maps the surviving signals, the
   vision audit, and the price benchmark to one of four verdicts. The synthesizer
   LLM writes the explanation but cannot change the verdict.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Literal, Optional, Sequence, Tuple

from app.schemas import (
    ChatTurn,
    FraudSignal,
    RetailBenchmarkResult,
    ScamAuditResult,
)

VerdictType = Literal[
    "BUY_USED",
    "BUY_USED_VERIFY_IN_PERSON",
    "OVERPRICED_BUY_NEW",
    "RUN_BUY_NEW",
]

_QUOTE_CHARS = str.maketrans(
    {
        "‘": "'", "’": "'", "‛": "'", "′": "'",
        "“": '"', "”": '"', "‟": '"', "″": '"',
        "–": "-", "—": "-", "−": "-", " ": " ",
    }
)
_ELLIPSIS_RE = re.compile(r"\s*(?:\.\.\.|…)\s*")
_EDGE_PUNCT = " \t\n\"'`.,;:!?()[]{}"


def _normalize_text(text: str) -> str:
    text = (text or "").translate(_QUOTE_CHARS).lower()
    return re.sub(r"\s+", " ", text).strip()


def is_quote_verified(quote: str, source_text: str) -> bool:
    """True if `quote` appears in `source_text` (case/whitespace/curly-quote insensitive).

    A quote may skip text with an ellipsis ("send ... deposit"); each piece must then
    appear in order. There is deliberately no fuzzy/bag-of-words fallback: a made-up
    quote built from words that happen to appear in the listing must not pass.
    """
    norm_source = _normalize_text(source_text)
    pieces = [
        _normalize_text(piece).strip(_EDGE_PUNCT)
        for piece in _ELLIPSIS_RE.split(quote or "")
    ]
    pieces = [p for p in pieces if p]
    if not pieces or not norm_source:
        return False
    pos = 0
    for piece in pieces:
        found = norm_source.find(piece, pos)
        if found == -1:
            return False
        pos = found + len(piece)
    return True


def _locate_signal(
    sig: FraudSignal,
    listing_source: str,
    turns: Sequence[ChatTurn],
    has_images: bool,
) -> Optional[FraudSignal]:
    """Return the signal (with a corrected turn_index if needed) if its quote is real, else None."""
    if sig.source == "IMAGE":
        return sig if (has_images and sig.quote.strip()) else None

    if sig.source == "EVIDENCE":
        return sig  # computed in Python from tool results, not quoted by a model

    if sig.source == "TEXT":
        return sig if is_quote_verified(sig.quote, listing_source) else None

    # CHAT: must sit inside a SELLER message.
    idx = sig.turn_index
    if idx is not None and 0 <= idx < len(turns):
        turn = turns[idx]
        if turn.speaker == "seller" and is_quote_verified(sig.quote, turn.text):
            return sig
    # The model sometimes cites the wrong index; accept the quote if exactly one seller turn has it.
    matches = [
        i for i, t in enumerate(turns)
        if t.speaker == "seller" and is_quote_verified(sig.quote, t.text)
    ]
    if len(matches) == 1:
        return sig.model_copy(update={"turn_index": matches[0]})
    return None


def _apply_verification(sig: FraudSignal) -> Tuple[Optional[FraudSignal], bool]:
    """Map a verifier label to (signal_to_keep_or_None, dismissed?)."""
    label = sig.verification
    if label == "PRESENT":
        return sig, False
    if label in ("NEGATED", "REPORTED_OR_HYPOTHETICAL"):
        return None, True
    # UNVERIFIED / None: keep as a warning, but never let it block on its own.
    if sig.severity == "HARD":
        return sig.model_copy(update={"severity": "SOFT", "verification": "UNVERIFIED"}), False
    return sig, False


def _risk_from_signals(
    signals: Sequence[FraudSignal],
    vision_audit,
    prior_score: int,
) -> Tuple[int, Literal["LOW", "MEDIUM", "HIGH"]]:
    has_hard = any(s.severity == "HARD" for s in signals)
    soft_count = sum(1 for s in signals if s.severity == "SOFT")
    visual_fake = bool(
        vision_audit
        and (
            vision_audit.visual_verdict == "CLEAR_FAKE"
            or not vision_audit.object_present
            or not vision_audit.matches_title
        )
    )
    visual_suspicious = bool(vision_audit and vision_audit.visual_verdict == "SUSPICIOUS")

    if has_hard or visual_fake:
        return max(prior_score, 85), "HIGH"
    if soft_count >= 2 or (soft_count >= 1 and visual_suspicious):
        return max(min(prior_score, 75), 50), "MEDIUM"
    if soft_count == 1 or visual_suspicious:
        return max(min(prior_score, 60), 30), "MEDIUM"
    # Missing-info questions alone never raise the tier.
    return min(prior_score, 20), "LOW"


def sanitize_audit(
    audit: ScamAuditResult,
    *,
    listing_source: str,
    turns: Sequence[ChatTurn] = (),
    has_images: bool = False,
    require_verification: bool = False,
) -> ScamAuditResult:
    """Drop unlocatable / negated / reported signals and recompute the risk tier."""
    active: List[FraudSignal] = []
    dismissed: List[FraudSignal] = list(audit.dismissed_signals)
    for raw in audit.active_fraud_signals:
        located = _locate_signal(raw, listing_source, turns, has_images)
        if located is None:
            dismissed.append(raw)
            continue
        if require_verification and located.source not in ("IMAGE", "EVIDENCE"):
            kept, was_dismissed = _apply_verification(located)
            if was_dismissed:
                dismissed.append(located)
                continue
            located = kept  # type: ignore[assignment]
        active.append(located)  # type: ignore[arg-type]

    vision_audit = audit.vision_audit if has_images else None
    score, tier = _risk_from_signals(active, vision_audit, audit.risk_score)
    return ScamAuditResult(
        active_fraud_signals=active,
        dismissed_signals=dismissed,
        missing_info_questions=audit.missing_info_questions,
        vision_audit=vision_audit,
        risk_score=score,
        risk_tier=tier,
    )


def filter_verified_signals(
    signals: List[FraudSignal],
    raw_text: str,
    seller_notes: Optional[str] = None,
    has_images: bool = False,
) -> List[FraudSignal]:
    """Backwards-compatible helper: keep listing signals whose quote is really in the listing."""
    source = raw_text if not seller_notes else f"{raw_text}\n{seller_notes}"
    return [s for s in signals if _locate_signal(s, source, (), has_images) is not None]


def recompute_scam_audit(
    scam_audit: ScamAuditResult,
    raw_text: str,
    seller_notes: Optional[str] = None,
    has_images: bool = False,
) -> ScamAuditResult:
    """Backwards-compatible wrapper around sanitize_audit for listing-only audits."""
    source = raw_text if not seller_notes else f"{raw_text}\n{seller_notes}"
    return sanitize_audit(scam_audit, listing_source=source, has_images=has_images)


@dataclass
class GateResult:
    verdict: VerdictType
    trigger: Optional[str]
    listing_audit: ScamAuditResult
    conversation_audit: Optional[ScamAuditResult]
    combined_audit: ScamAuditResult


def _downgrade_vouched_third_parties(audit: ScamAuditResult, established: Sequence[str]) -> ScamAuditResult:
    """A HARD third-party flag (H3 custody / H4 fees) about a business the investigator found
    to be long-established and complaint-free is softened to a warning: shipping through a real
    carrier is normal; shipping through a made-up one is the scam."""
    names = [n.lower() for n in established if n]
    if not names:
        return audit
    changed = []
    for sig in audit.active_fraud_signals:
        text = f"{sig.quote} {sig.explanation}".lower()
        if sig.severity == "HARD" and sig.rule_id.upper().startswith(("H3", "H4")) and any(n in text for n in names):
            changed.append(sig.model_copy(update={
                "severity": "SOFT",
                "explanation": sig.explanation + " (The named company checked out as long-established, so this is a caution, not a block.)",
            }))
        else:
            changed.append(sig)
    return audit.model_copy(update={"active_fraud_signals": changed})


def _combine(
    listing: ScamAuditResult,
    conversation: Optional[ScamAuditResult],
    evidence: Sequence[FraudSignal] = (),
) -> ScamAuditResult:
    if conversation is None and not evidence:
        return listing
    signals = list(listing.active_fraud_signals) + list(conversation.active_fraud_signals if conversation else []) + list(evidence)
    conv_score = conversation.risk_score if conversation else 0
    score, tier = _risk_from_signals(signals, listing.vision_audit, max(listing.risk_score, conv_score))
    conv_questions = conversation.missing_info_questions if conversation else []
    questions = list(dict.fromkeys(listing.missing_info_questions + conv_questions))
    return ScamAuditResult(
        active_fraud_signals=signals,
        dismissed_signals=list(listing.dismissed_signals) + list(conversation.dismissed_signals if conversation else []),
        missing_info_questions=questions[:6],
        vision_audit=listing.vision_audit,
        risk_score=score,
        risk_tier=tier,
    )


def evaluate_thread_guardrails(
    listing_audit: ScamAuditResult,
    benchmark: RetailBenchmarkResult,
    *,
    raw_text: str,
    seller_notes: Optional[str] = None,
    has_images: bool = False,
    conversation_audit: Optional[ScamAuditResult] = None,
    turns: Sequence[ChatTurn] = (),
    require_verification: bool = True,
    evidence_signals: Sequence[FraudSignal] = (),
    established: Sequence[str] = (),
    listing_domain: Optional[str] = None,
    item_is_new: bool = False,
) -> GateResult:
    """Apply the guardrails to a listing plus (optionally) the buyer-seller conversation."""
    listing_source = raw_text if not seller_notes else f"{raw_text}\n{seller_notes}"
    clean_listing = sanitize_audit(
        listing_audit,
        listing_source=listing_source,
        has_images=has_images,
        require_verification=require_verification,
    )
    clean_conv = (
        sanitize_audit(
            conversation_audit,
            listing_source="",
            turns=turns,
            has_images=False,
            require_verification=require_verification,
        )
        if conversation_audit is not None
        else None
    )
    clean_listing = _downgrade_vouched_third_parties(clean_listing, established)
    # The listing is on the seller's own long-established website: its own wording (deposits,
    # financing, shipping terms) is ordinary commerce, so listing-text flags warn instead of block.
    # Chat flags and tool evidence are unaffected.
    if listing_domain and listing_domain in set(established):
        clean_listing = clean_listing.model_copy(update={"active_fraud_signals": [
            s.model_copy(update={"severity": "SOFT"}) if s.source == "TEXT" and s.severity == "HARD" else s
            for s in clean_listing.active_fraud_signals
        ]})
    if clean_conv is not None:
        clean_conv = _downgrade_vouched_third_parties(clean_conv, established)
    evidence = [s for s in evidence_signals if s.source == "EVIDENCE"]
    combined = _combine(clean_listing, clean_conv, evidence)

    evidence_hard = [s for s in evidence if s.severity == "HARD"]
    listing_hard = [s for s in clean_listing.active_fraud_signals if s.severity == "HARD"]
    chat_hard = [s for s in (clean_conv.active_fraud_signals if clean_conv else []) if s.severity == "HARD"]
    soft = [s for s in combined.active_fraud_signals if s.severity == "SOFT"]
    va = clean_listing.vision_audit
    visual_suspicious = va is not None and va.visual_verdict == "SUSPICIOUS"

    def done(verdict: VerdictType, trigger: Optional[str]) -> GateResult:
        return GateResult(verdict, trigger, clean_listing, clean_conv, combined)

    # 1. Hard fraud in the seller's messages (deposit before viewing, gift cards, F&F, fake escrow...)
    if chat_hard:
        return done("RUN_BUY_NEW", "HARD_FRAUD_SIGNAL_IN_CHAT")
    # 2. Hard fraud in the listing itself
    if listing_hard:
        return done("RUN_BUY_NEW", "HARD_FRAUD_SIGNAL")
    # 2b. Hard facts from the investigator's tools (flagged link, brand-new business website,
    #     fraud complaints from 2+ independent sources)
    if evidence_hard:
        return done("RUN_BUY_NEW", "HARD_EVIDENCE_FROM_INVESTIGATION")
    # 3. Photos show a fake or a different item
    if va is not None and (va.visual_verdict == "CLEAR_FAKE" or not va.object_present or not va.matches_title):
        return done("RUN_BUY_NEW", "VISUAL_FAKE_OR_MISMATCH")
    # 4. Too-cheap price is only blocking when something else also looks off
    if benchmark.price_assessment == "SUSPICIOUSLY_LOW" and (soft or visual_suspicious):
        return done("RUN_BUY_NEW", "COMPOUND_SUSPICIOUS_PRICE_AND_SOFT_FLAG")
    # 5. Used price at/above new retail (not applicable when the item itself is new)
    if (not item_is_new and benchmark.best_match_quality in ("EXACT", "CLOSE")
            and benchmark.price_assessment == "OVERPRICED_VS_NEW"):
        return done("OVERPRICED_BUY_NEW", "OVERPRICED_VS_RETAIL")
    # 6. Very cheap but nothing else wrong, or soft cues present: buy only after checking in person
    if benchmark.price_assessment == "SUSPICIOUSLY_LOW" or soft or visual_suspicious:
        return done("BUY_USED_VERIFY_IN_PERSON", None)
    return done("BUY_USED", None)


def evaluate_guardrails(
    raw_text: str,
    scam_audit: ScamAuditResult,
    benchmark: RetailBenchmarkResult,
    seller_notes: Optional[str] = None,
    has_images: bool = False,
) -> Tuple[VerdictType, Optional[str], ScamAuditResult]:
    """Listing-only gate (original API). Verification labels are not required here."""
    result = evaluate_thread_guardrails(
        scam_audit,
        benchmark,
        raw_text=raw_text,
        seller_notes=seller_notes,
        has_images=has_images,
        require_verification=False,
    )
    return result.verdict, result.trigger, result.combined_audit
