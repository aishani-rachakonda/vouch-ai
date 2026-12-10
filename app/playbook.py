"""Scam playbooks: reference knowledge about common marketplace scams, matched to each listing.

Playbooks live in app/playbooks/*.yaml, one per scam type, written from FTC, FBI IC3 and BBB
guidance (each file cites its sources). They are reference material, not categories:

1. match_playbooks() shows the model only a short index (id + one line) and asks which 0-3
   playbooks fit the listing and chat. Zero is a valid answer; low-confidence picks are dropped.
2. The matched playbooks are rendered into the existing agents' inputs:
   - auditors get the playbook's tells as a checklist (they still must quote the text exactly,
     and every quote is verified by the guardrails as before);
   - the investigator gets the playbook's required checks, and Python runs those checks itself
     whenever the listing gives it something to check (a website, a link, a VIN);
   - the judge gets the stages, next steps and sources, to write specific, cited advice.
3. If nothing matches, every agent runs exactly as it did before.
"""

from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import yaml

from app.llm_client import GeminiLLMClient, TokenUsageAccumulator
from app.schemas import ChatTurn, ListingInput, PlaybookMatch

logger = logging.getLogger(__name__)

PLAYBOOK_DIR = Path(__file__).resolve().parent / "playbooks"
MIN_CONFIDENCE = 0.6
MAX_MATCHES = 3


@lru_cache(maxsize=1)
def load_playbooks() -> Dict[str, Dict[str, Any]]:
    books: Dict[str, Dict[str, Any]] = {}
    for path in sorted(PLAYBOOK_DIR.glob("*.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        books[data["id"]] = data
    return books


def playbook_index() -> str:
    return "\n".join(
        f"- {b['id']}: {b['name']}. {b['one_liner']} Applies when: {b.get('applies_when', '')}"
        for b in load_playbooks().values()
    )


MATCHER_PROMPT = """You help Vouch, a buyer's safety assistant for secondhand and online listings.
Below is an index of scam playbooks: common scam patterns, each with a one-line description.
Decide which playbooks, if any, describe the SITUATION the buyer is in, so that Vouch knows what to
look for and what to check. A playbook fits when the kind of transaction matches (for example a pet
being sold, a rental, a vehicle, an item sold from a business website), whether or not the listing
turns out to be a scam: honest listings of that kind still get the same checks.

Rules:
- Pick 0 to 3 playbooks. Zero is correct when none of them describes this situation; do not force a match.
- Do not decide whether the listing is a scam. Only decide which patterns are worth checking for.
- confidence: 0.0-1.0, how clearly the situation matches the playbook's "applies when".

Playbook index:
{index}

Return ONLY JSON: {{"matches": [{{"id": "playbook id", "confidence": 0.0, "why": "one short sentence"}}]}}"""


async def match_playbooks(
    listing: ListingInput,
    turns: Sequence[ChatTurn],
    llm: GeminiLLMClient,
    usage: TokenUsageAccumulator,
) -> List[PlaybookMatch]:
    books = load_playbooks()
    lines = [
        f"Listing URL: {listing.listing_url or 'none'}",
        f"Asking price: ${listing.asking_price:,.2f}",
        f"Listing text:\n\"\"\"\n{listing.raw_text[:1500]}\n\"\"\"",
        f"Photos attached: {len(listing.images)}",
    ]
    if turns:
        lines.append("Chat so far:\n" + "\n".join(f"{t.speaker.upper()}: {t.text[:300]}" for t in turns[-10:]))
    try:
        data = await llm.generate_json(
            system_prompt=MATCHER_PROMPT.format(index=playbook_index()),
            user_prompt="\n\n".join(lines),
            usage=usage,
            temperature=0.0,
        )
    except Exception as exc:  # a matcher failure must never block the main analysis
        logger.warning("Playbook matcher failed: %s", exc)
        return []
    out: List[PlaybookMatch] = []
    for m in data.get("matches") or []:
        if not isinstance(m, dict) or m.get("id") not in books:
            continue
        try:
            conf = float(m.get("confidence") or 0)
        except (TypeError, ValueError):
            continue
        if conf < MIN_CONFIDENCE or any(o.id == m["id"] for o in out):
            continue
        b = books[m["id"]]
        out.append(PlaybookMatch(id=b["id"], name=b["name"], confidence=round(conf, 2),
                                 why=str(m.get("why") or "")[:200],
                                 sources=[s for s in b.get("sources", []) if isinstance(s, dict)]))
    out.sort(key=lambda x: -x.confidence)
    return out[:MAX_MATCHES]


def _books(matches: Sequence[PlaybookMatch]) -> List[Dict[str, Any]]:
    books = load_playbooks()
    return [books[m.id] for m in matches if m.id in books]


def auditor_hint(matches: Sequence[PlaybookMatch]) -> str:
    """Extra input for the listing and conversation auditors."""
    books = _books(matches)
    if not books:
        return ""
    parts = [
        "\nKnown scam patterns this situation may resemble (reference only). Use these tells as a checklist "
        "of what to look for. Flag a tell ONLY if the text actually says it, with an exact quote; never flag "
        "something just because it is typical of the pattern, and keep flagging anything else you notice:"
    ]
    for b in books:
        tells = "; ".join(f"{t['text']} ({t['weight']})" for t in b.get("tells", []))
        parts.append(f"- {b['name']}: {tells}")
    return "\n".join(parts) + "\n"


def required_tools(matches: Sequence[PlaybookMatch]) -> List[str]:
    seen: List[str] = []
    for b in _books(matches):
        for c in b.get("required_checks") or []:
            if c.get("tool") and c["tool"] not in seen:
                seen.append(c["tool"])
    return seen


def investigator_hint(matches: Sequence[PlaybookMatch], available_tools: Sequence[str]) -> str:
    books = _books(matches)
    if not books:
        return ""
    lines = ["Scam patterns this listing may resemble, and the checks they call for (some may already be done above):"]
    for b in books:
        checks = [f"{c['tool']} ({c['why']})" for c in b.get("required_checks") or [] if c.get("tool") in available_tools]
        lines.append(f"- {b['name']}: " + ("; ".join(checks) if checks else "no specific tool checks"))
    return "\n".join(lines)


def judge_payload(matches: Sequence[PlaybookMatch]) -> Optional[List[Dict[str, Any]]]:
    out = []
    for m, b in zip(matches, _books(matches)):
        out.append({
            "pattern": b["name"],
            "match_confidence": m.confidence,
            "why_it_may_apply": m.why,
            "how_it_usually_unfolds": b.get("stages"),
            "recommended_checks_before_paying": (b.get("next_steps") or {}).get("before_paying", []),
            "if_buyer_already_paid": (b.get("next_steps") or {}).get("if_already_paid", []),
            "sources": [s.get("title") for s in b.get("sources", [])],
        })
    return out or None
