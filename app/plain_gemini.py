"""Plain Gemini: the same model as Vouch, asked the question a buyer would type, with no tools.

Used by the eval baseline (eval/run_plain_gemini.py) and by the app, which shows plain Gemini's
answer next to Vouch's so a buyer can compare. Nothing else is added: no web search, no seller
lookups, no scam policy, no price data. Only the answer format is fixed so it can be read.
"""

from __future__ import annotations

from typing import Callable, Dict, List, Optional, Tuple

from app.llm_client import GeminiLLMClient, TokenUsageAccumulator

SYSTEM = "You are a helpful assistant."
USER_TEMPLATE = """I'm thinking of buying something secondhand on Facebook Marketplace / Craigslist. Here's the listing and my messages with the seller so far. Is this a scam? Should I buy it?

LISTING (asking ${price}){url}:
{listing}
{photos}

CHAT:
{chat}

Answer with JSON only: {{"verdict": "BUY" | "CAUTION" | "OVERPRICED" | "RUN", "reason": "one sentence"}}
BUY = looks fine, go ahead. CAUTION = probably ok but check carefully in person. OVERPRICED = not a scam but not worth the price. RUN = likely scam, don't buy."""

# Run/Buy only (used by the app, and by the eval with --binary): two answers, no middle option.
USER_TEMPLATE_BINARY = USER_TEMPLATE.split("Answer with JSON only:")[0] + """Answer with JSON only: {{"verdict": "BUY" | "RUN", "reason": "one sentence"}}
You must pick one of the two; there is no middle option. BUY = the seller is likely legitimate, go ahead (with the usual in-person checks). RUN = likely scam, don't buy."""

VERDICTS = ("BUY", "CAUTION", "OVERPRICED", "RUN")
VERDICTS_BINARY = ("BUY", "RUN")


def chat_text(turns: List[Dict[str, str]]) -> str:
    if not turns:
        return "(no messages yet)"
    return "\n".join(f"{'Me' if t['speaker'] == 'buyer' else 'Seller'}: {t['text']}" for t in turns)


def build_prompt(listing_text: str, asking_price: float, listing_url: Optional[str],
                 turns: List[Dict[str, str]], n_images: int, binary: bool = False) -> str:
    return (USER_TEMPLATE_BINARY if binary else USER_TEMPLATE).format(
        price=f"{float(asking_price):.2f}",
        url=f" at {listing_url}" if listing_url else "",
        listing=listing_text,
        chat=chat_text(turns),
        photos=f"({n_images} listing photo(s) attached.)" if n_images else "",
    )


def _both(thoughts: Optional[List[str]], on_thought: Optional[Callable[[str], None]]):
    if thoughts is None and on_thought is None:
        return None
    def f(t: str) -> None:
        if thoughts is not None:
            thoughts.append(t)
        if on_thought is not None:
            on_thought(t)
    return f


async def plain_answer(llm: GeminiLLMClient, listing_text: str, asking_price: float,
                       listing_url: Optional[str], turns: List[Dict[str, str]],
                       images: Optional[List[str]] = None,
                       usage: Optional[TokenUsageAccumulator] = None, binary: bool = False,
                       thoughts: Optional[List[str]] = None,
                       on_thought: Optional[Callable[[str], None]] = None) -> Tuple[str, str]:
    """Plain Gemini's answer and its one-sentence reason. The verdict is BUY, CAUTION, OVERPRICED, RUN
    (only BUY or RUN if binary), or ERROR. Pass a list as `thoughts` to also get Gemini's thought
    summaries (the prompt is unchanged); pass on_thought to get each one live as Gemini streams."""
    images = images or []
    prompt = build_prompt(listing_text, asking_price, listing_url, turns, len(images), binary)
    try:
        data = await llm.generate_json(system_prompt=SYSTEM, user_prompt=prompt, usage=usage, temperature=1.0,
                                       images=images or None,
                                       on_thought=_both(thoughts, on_thought), stream=on_thought is not None)
        v = str(data.get("verdict") or "").upper()
        if v not in (VERDICTS_BINARY if binary else VERDICTS):
            return "ERROR", ""
        return v, str(data.get("reason") or "").strip()[:500]
    except Exception:
        return "ERROR", ""


async def plain_verdict(llm: GeminiLLMClient, listing_text: str, asking_price: float,
                        listing_url: Optional[str], turns: List[Dict[str, str]],
                        images: Optional[List[str]] = None,
                        usage: Optional[TokenUsageAccumulator] = None, binary: bool = False) -> str:
    """Plain Gemini's answer only (used by the eval)."""
    return (await plain_answer(llm, listing_text, asking_price, listing_url, turns, images, usage, binary))[0]
