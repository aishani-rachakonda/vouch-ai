"""Pydantic v2 schemas for Vouch inputs, multimodal vision/scam audits, verdicts, and HITL checkout."""

from __future__ import annotations

from typing import Dict, List, Literal, Optional
from pydantic import BaseModel, Field


class ListingInput(BaseModel):
    raw_text: str = Field(..., min_length=5)
    asking_price: float = Field(..., ge=0)
    listing_url: Optional[str] = Field(default=None, max_length=2000, description="Where the listing was found, if known.")
    seller_notes: Optional[str] = None
    images: List[str] = Field(
        default_factory=list,
        max_length=3,
        description="Optional 0-3 base64 data URIs or public image URLs from the seller listing",
    )


class ExtractedListing(BaseModel):
    product_name: str
    brand: Optional[str] = None
    category: str
    condition: Literal["new_sealed", "like_new", "used", "for_parts", "unknown"] = "unknown"
    initial_search_query: str
    visual_details: Optional[str] = None
    # Scope check: Vouch only checks buying something from a seller. Anything else (an investment
    # platform, an impersonation call, a job offer, a friend asking for money) gets OUT_OF_SCOPE.
    is_purchase: bool = True
    scope_note: Optional[str] = None


VerificationLabel = Literal["PRESENT", "NEGATED", "REPORTED_OR_HYPOTHETICAL", "UNVERIFIED"]


class FraudSignal(BaseModel):
    rule_id: str
    severity: Literal["HARD", "SOFT"]
    # TEXT = listing text / seller notes, IMAGE = listing photos, CHAT = a seller message,
    # EVIDENCE = a fact found by the investigator's tools (domain age, Web Risk, complaints)
    source: Literal["TEXT", "IMAGE", "CHAT", "EVIDENCE"] = "TEXT"
    quote: str = Field(
        ...,
        description="Exact verbatim substring from raw_text or the cited seller turn (or a visual observation if source=='IMAGE')",
    )
    explanation: str
    turn_index: Optional[int] = Field(
        default=None, description="Index into the conversation turns (CHAT signals only)."
    )
    verification: Optional[VerificationLabel] = Field(
        default=None,
        description="ClaimVerifier label: is the risky behavior actually present, negated, or only reported?",
    )
    verifier_confidence: Optional[float] = None
    verifier_effort: Optional[Literal["low", "high"]] = None


class VisionAuditResult(BaseModel):
    object_present: bool = Field(
        ..., description="Is the claimed item actually visible in the photo(s)?"
    )
    matches_title: bool = Field(
        ..., description="Does the physical item/model/condition match the listing text?"
    )
    photo_origin: Literal[
        "USER_TAKEN", "STOCK_OR_PROMO", "SCREENSHOT", "AI_GENERATED", "UNCLEAR"
    ]
    visual_red_flags: List[str] = Field(default_factory=list)
    visual_verdict: Literal["LOOKS_CONSISTENT", "SUSPICIOUS", "CLEAR_FAKE"]


class ScamAuditResult(BaseModel):
    active_fraud_signals: List[FraudSignal] = Field(default_factory=list)
    # Signals the guardrails checked and threw out (quote not found, negated, or only reported).
    dismissed_signals: List[FraudSignal] = Field(default_factory=list)
    missing_info_questions: List[str] = Field(default_factory=list)
    vision_audit: Optional[VisionAuditResult] = None
    risk_score: int = Field(..., ge=0, le=100)
    risk_tier: Literal["LOW", "MEDIUM", "HIGH"]


class RetailProduct(BaseModel):
    product_id: str
    title: str
    merchant: str
    price: float
    currency: str = "USD"
    url: str
    image_url: Optional[str] = None
    match_quality: Literal["EXACT", "CLOSE", "MISMATCH"] = "CLOSE"
    # Optional Shop MCP metadata used for HITL checkout creation
    merchant_domain: Optional[str] = None
    variant_id: Optional[str] = None


class RetailBenchmarkResult(BaseModel):
    mcp_status: Literal["OK", "NO_MATCH", "UNAVAILABLE"]
    queries_tried: List[str] = Field(default_factory=list)
    retail_median: Optional[float] = None
    fair_used_min: Optional[float] = None
    fair_used_max: Optional[float] = None
    price_assessment: Literal[
        "SUSPICIOUSLY_LOW", "GREAT_DEAL", "FAIR", "OVERPRICED_VS_NEW", "UNKNOWN"
    ] = "UNKNOWN"
    price_reasoning: str = ""
    best_match_quality: Literal["EXACT", "CLOSE", "MISMATCH", "NONE"] = "NONE"
    products: List[RetailProduct] = Field(default_factory=list)


class ChatTurn(BaseModel):
    speaker: Literal["seller", "buyer"]
    text: str = Field(..., min_length=1, max_length=4000)


class InvestigationStep(BaseModel):
    n: int
    tool: str
    args: dict = Field(default_factory=dict)
    ok: bool = True
    result_brief: str = ""
    sources: List[dict] = Field(default_factory=list)
    seconds: float = 0.0
    required_by_playbook: bool = False


class Investigation(BaseModel):
    status: Literal["OK", "TIMEOUT", "FAILED", "SKIPPED"] = "OK"
    assessment: str = "NOTHING_TO_CHECK"
    summary: str = ""
    entities: List[dict] = Field(default_factory=list)
    findings: List[dict] = Field(default_factory=list)
    steps: List[InvestigationStep] = Field(default_factory=list)
    artifacts: dict = Field(default_factory=dict)
    facts: dict = Field(default_factory=dict)
    evidence_signals: List["FraudSignal"] = Field(default_factory=list)
    established: List[str] = Field(default_factory=list)
    seconds: float = 0.0
    seller_turns_seen: int = 0


class PlaybookMatch(BaseModel):
    """A scam playbook (app/playbooks/*.yaml) that the matcher judged relevant to this listing."""

    id: str
    name: str
    confidence: float = 0.0
    why: str = ""
    sources: List[Dict[str, str]] = Field(default_factory=list)


class ThreadContext(BaseModel):
    """Per-listing results the client sends back so follow-up chat analyses skip re-pricing.

    The server recomputes everything if `listing_fingerprint` doesn't match the listing.
    """

    listing_fingerprint: Optional[str] = None
    extracted: Optional[ExtractedListing] = None
    benchmark: Optional["RetailBenchmarkResult"] = None
    listing_audit: Optional[ScamAuditResult] = None
    investigation: Optional[Investigation] = None


class ThreadAnalyzeRequest(BaseModel):
    listing: ListingInput
    turns: List[ChatTurn] = Field(default_factory=list, max_length=80)
    context: Optional[ThreadContext] = None


class ChatParseRequest(BaseModel):
    text: Optional[str] = Field(default=None, max_length=20000)
    images: List[str] = Field(
        default_factory=list,
        max_length=6,
        description="Chat screenshots as base64 data URIs (0-6).",
    )
    seller_name: Optional[str] = Field(default=None, max_length=80)


class ChatParseResponse(BaseModel):
    turns: List[ChatTurn] = Field(default_factory=list)
    method: Literal["LABELED_LINES", "LLM_TEXT", "LLM_SCREENSHOT", "EMPTY"]
    needs_review: bool = Field(
        default=True, description="True when speaker labels were inferred and the user should check them."
    )
    message: str = ""


class SuggestedReply(BaseModel):
    text: str
    goal: str = Field(default="", description="Why this message helps: what a real seller vs. a scammer would answer.")


class FinalVerdict(BaseModel):
    verdict: Literal[
        "BUY_USED",
        "BUY_USED_VERIFY_IN_PERSON",
        "OVERPRICED_BUY_NEW",
        "RUN_BUY_NEW",
        "OUT_OF_SCOPE",
    ]
    guardrail_triggered: Optional[str] = None
    headline: str
    summary: str
    verdict_reasons: List[str] = Field(default_factory=list)
    judged_by_model: bool = True
    inspection_questions: List[str] = Field(default_factory=list)
    negotiation_dm: Optional[str] = None
    # Combined audit (listing + conversation), kept for backwards compatibility with /api/analyze.
    scam_audit: ScamAuditResult
    retail_benchmark: RetailBenchmarkResult
    token_usage: dict = Field(default_factory=dict)
    # --- Conversation copilot fields ---
    stage: Literal["LISTING", "CONVERSATION"] = "LISTING"
    listing_audit: Optional[ScamAuditResult] = None
    conversation_audit: Optional[ScamAuditResult] = None
    suggested_reply: Optional[SuggestedReply] = None
    watch_for: List[str] = Field(default_factory=list)
    context: Optional[ThreadContext] = None
    investigation: Optional[Investigation] = None
    playbooks: List[PlaybookMatch] = Field(default_factory=list)
    timings_s: dict = Field(default_factory=dict)


class CheckoutRequest(BaseModel):
    product_id: str = Field(..., min_length=1)
    variant_id: Optional[str] = None
    merchant_domain: Optional[str] = None
    merchant: Optional[str] = None
    title: Optional[str] = None
    price: Optional[float] = None
    fallback_url: Optional[str] = None
    quantity: int = Field(default=1, ge=1, le=10)
    user_confirmed: bool = Field(
        default=False,
        description="Must be True; enforces explicit Human-in-the-Loop approval.",
    )


class CheckoutResponse(BaseModel):
    status: Literal["OK", "FALLBACK", "UNAVAILABLE"]
    continue_url: Optional[str] = None
    checkout_id: Optional[str] = None
    merchant: Optional[str] = None
    message: str


class FetchListingRequest(BaseModel):
    url: str = Field(..., min_length=8)


class FetchListingResponse(BaseModel):
    status: Literal["OK", "BLOCKED", "FAILED"]
    source: str
    raw_text: str = ""
    asking_price: Optional[float] = None
    images: List[str] = Field(default_factory=list)
    message: str


Investigation.model_rebuild()
ThreadContext.model_rebuild()
