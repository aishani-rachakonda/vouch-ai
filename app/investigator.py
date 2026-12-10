"""Investigator agent: checks facts about the businesses, websites, and vehicles behind a listing.

A chatbot can only judge the words it is shown. This agent decides what needs checking
(the seller's website, a shipping or escrow company named in the chat, a VIN), calls
external tools in whatever order it needs, follows leads (e.g. search a company name,
find its site, check that domain's age, read its contact page), and stops when it has
enough. Its tool results become evidence.

Trust boundary: the model plans and summarizes, but the evidence that can change the
verdict is computed in Python from the raw tool results (domain ages, Web Risk flags),
and complaint reports only count if they cite a source the search tool actually returned.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, Dict, List, Optional, Sequence, Set
from urllib.parse import urlparse

from app import progress, tools
from app.config import get_settings
from app.llm_client import GeminiLLMClient, TokenUsageAccumulator, extract_json_object
from app import playbook
from app.schemas import ChatTurn, FraudSignal, Investigation, InvestigationStep, ListingInput, PlaybookMatch

logger = logging.getLogger(__name__)

# Platforms that host listings/messages rather than belong to a seller; their domain age says nothing.
PLATFORM_DOMAINS = {
    "facebook.com", "fb.com", "craigslist.org", "offerup.com", "ebay.com", "etsy.com", "amazon.com",
    "google.com", "goo.gl", "youtube.com", "instagram.com", "whatsapp.com", "wa.me", "x.com", "twitter.com",
    "tiktok.com", "linkedin.com", "yelp.com", "bbb.org", "gmail.com", "yahoo.com", "outlook.com",
    "hotmail.com", "icloud.com", "apple.com", "paypal.com", "venmo.com", "zellepay.com", "cash.app",
    "vertexaisearch.cloud.google.com", "bit.ly", "tinyurl.com",
}

WRITE_UP_TIMEOUT_S = 25.0  # extra time to report findings after the investigation budget runs out

INVESTIGATOR_PROMPT = """You are Vouch's Investigator. A buyer is looking at a secondhand or online listing. Your job is to check facts that are NOT in the text: who the businesses, websites, and intermediaries mentioned really are.

What to investigate (only what the listing or chat actually references):
- The listing's own website or store, if the listing is on a business site.
- Any business named as the seller (dealer, store, breeder, "company").
- Any third party the buyer is told to use: shipping, transport, logistics, escrow, payment, or "agent" companies, and their websites.
- Any vehicle identification number.
- The listing photos: a reverse image search has already been run on them (results are in the message). If any
  photo appears exactly on other pages, work out what that means (see "Listing photos" below).
A private person selling their own item with no business, website, third party, or photo matches involved needs no investigation: say so and stop.

Tools:
- web_search(query): what the web says about a business or site (official site, address, history, complaints, fraud warnings). Search the exact business name in quotes plus what it does. If a search returns a different business with a similar name, note it and do not attribute that business's history to this one.
- lookup_domain(domain): when a website was registered.
- check_url_reputation(url): whether Google flags a URL as phishing or malware.
- fetch_page(url): read a page (home, about, contact, inventory) to see contact details, address, payment methods, and claims like years in business.
- decode_vin(vin): what vehicle a VIN belongs to.

Listing photos (reverse image search results are given to you; judge with these pointers, they are not rigid rules):
1. Listing platforms and classifieds (GoodDog, PuppyFind, AKC Marketplace, Hoobly, Craigslist, Petfinder, PetGlobals...)
   host many sellers' ads. A match there is neutral unless that ad names a different seller.
2. Identity: compare the matching page's business name, phone, email and location with this seller's (fetch_page it).
   Same seller = honest cross-posting. A different seller = the photo belongs to someone else.
3. The animal's story: the same photo shown with a different name, age, price or birth date elsewhere is a red flag.
4. Who is older: if the identities differ, the site with the much older domain (lookup_domain) is likely the original.
5. Ring pattern: several young seller sites under different names sharing one photo = one scam ring.
An exact match on stock-photo, wallpaper, shopping, poster or news/article sites means a stock or editorial image, not
the seller's own animal. Social media matches can't be attributed and are ignored. Spam/scraper pages that copy images
around the web are weak evidence either way. Look-alike matches (similar, not identical) mean nothing.

How to work:
- Follow leads: if a business has no website given, search for it, then check the website you find. If a site claims a history (e.g. years in business), compare it with the domain's registration date.
- complaint_reports are only for reports that THIS business is fraudulent: took payment and never delivered, is a fake business, or is listed as a scam by a warning site or scam database. Ordinary negative customer reviews (poor service, quality disputes) are not fraud reports: record them as a CAUTION finding. Warnings that criminals impersonate a real company are not complaints against it either: record them as a CAUTION finding.
- Be efficient: you have at most {max_calls} tool calls. Stop as soon as the picture is clear.
- Never invent facts. Every finding must come from a tool result in this session. Unknown is an acceptable answer.

When you are done, reply with ONLY this JSON:
{{
  "entities": [{{"name": "string", "kind": "seller_business" | "shipping_or_escrow" | "website" | "vehicle" | "other", "website": "domain or null"}}],
  "findings": [{{"entity": "string", "fact": "one sentence", "step": <tool call number it came from>, "weight": "RED_FLAG" | "CAUTION" | "REASSURING" | "NEUTRAL"}}],
  "complaint_reports": [{{"entity": "string", "source_title": "exact source title as returned by web_search", "step": <web_search call number>, "summary": "one sentence"}}],
  "photo_origin": {{"verdict": "STOLEN_FROM_OTHER_SELLER" | "STOCK_PHOTO" | "SCAM_RING" | "SAME_SELLER_CROSS_POST" | "NO_EVIDENCE", "site": "the matching site this rests on, exactly as listed in the photo search results, or null", "reason": "one sentence"}},
  "assessment": "LIKELY_FRAUD" | "SUSPICIOUS" | "NO_EVIDENCE" | "ESTABLISHED" | "NOTHING_TO_CHECK",
  "summary": "2-3 sentences for the buyer: what you checked and what it shows"
}}"""

TOOL_DECLARATIONS = [
    {"name": "web_search", "description": "Search the web about a business, website, or person-as-business. Returns a short factual summary and source titles.",
     "parameters": {"type": "OBJECT", "properties": {"query": {"type": "STRING"}}, "required": ["query"]}},
    {"name": "lookup_domain", "description": "Registration date, age in days, and status of a website's domain.",
     "parameters": {"type": "OBJECT", "properties": {"domain": {"type": "STRING"}}, "required": ["domain"]}},
    {"name": "check_url_reputation", "description": "Check whether Google Web Risk flags a URL as phishing, malware, or unwanted software.",
     "parameters": {"type": "OBJECT", "properties": {"url": {"type": "STRING"}}, "required": ["url"]}},
    {"name": "fetch_page", "description": "Fetch a public web page and return its title, visible text (truncated), emails, and counts of phone numbers.",
     "parameters": {"type": "OBJECT", "properties": {"url": {"type": "STRING"}}, "required": ["url"]}},
    {"name": "decode_vin", "description": "Decode a 17-character VIN into year, make, and model using NHTSA.",
     "parameters": {"type": "OBJECT", "properties": {"vin": {"type": "STRING"}}, "required": ["vin"]}},
]


def _call_text(name: str, args: Dict[str, Any]) -> str:
    """How a running tool call reads in the live progress, e.g. 'Checking how old example.com is'."""
    arg = str(next(iter(args.values()), "") if args else "")[:140]
    return {
        "lookup_domain": f"Checking how old {arg} is",
        "check_url_reputation": f"Checking {arg} with Google Web Risk",
        "fetch_page": f"Reading {arg}",
        "web_search": f"Searching the web: {arg}",
        "decode_vin": f"Decoding VIN {arg}",
    }.get(name, f"{name}: {arg}")


def _finding(tool: str, result: Dict[str, Any]) -> str:
    """A tool result as one short finding for the live progress."""
    if not result.get("ok"):
        return "Couldn't check: " + str(result.get("error") or "no answer")[:80]
    if tool == "lookup_domain":
        if not result.get("found"):
            return f"{result.get('domain')}: no registration record"
        days = result.get("age_days") or 0
        age = f"only {days} days old" if days < 730 else f"about {days // 365} years old"
        return f"{result.get('domain')} is {age} (registered {result.get('registered')})"
    if tool == "check_url_reputation":
        return ("Flagged by Google Web Risk: " + ", ".join(result["threat_types"]).lower().replace("_", " ")
                if result.get("flagged") else "Not flagged by Google Web Risk")
    if tool == "fetch_page":
        title = (result.get("title") or "").strip()
        if "verification" in title.lower() or "captcha" in title.lower() or "just a moment" in title.lower():
            return "The page blocked automated reading"
        return f"Page loaded: {title}" if title else f"Page loaded (HTTP {result.get('http_status')})"
    if tool == "web_search":
        summary = (result.get("summary") or "").strip()
        # The sentence that matters most: one about scams, complaints or reviews, else the first.
        sentences = [x.strip().rstrip(".") for x in re.split(r"(?<=[.!?])\s+", summary) if x.strip()]
        key = re.compile(r"scam|fraud|complain|warn|report|bbb|rating|review|trust|lawsuit|attorney general", re.I)
        first = next((x for x in sentences if key.search(x)), sentences[0] if sentences else "")
        return (first[:180] + ("…" if len(first) > 180 else "")) if first else "Nothing relevant found"
    return _brief(tool, result)


def _brief(tool: str, result: Dict[str, Any]) -> str:
    """One-line human summary of a tool result for the evidence trail."""
    if not result.get("ok"):
        return f"failed: {result.get('error', 'unknown error')}"
    if tool == "lookup_domain":
        if not result.get("found"):
            return f"{result.get('domain')}: no registration record found"
        return f"{result['domain']}: registered {result.get('registered')} ({result.get('age_days')} days ago)"
    if tool == "check_url_reputation":
        return "flagged: " + ", ".join(result["threat_types"]) if result.get("flagged") else "not flagged by Google Web Risk"
    if tool == "fetch_page":
        return f"HTTP {result.get('http_status')} – {result.get('title') or '(no title)'}"
    if tool == "decode_vin":
        return f"{result.get('year')} {result.get('make')} {result.get('model')}" if result.get("valid") else "VIN did not decode cleanly"
    if tool == "web_search":
        return (result.get("summary") or "")[:220]
    if tool == "reverse_image_search":
        sites = sorted({p["site"] for p in result.get("exact_match_pages", [])})
        return (f"photo found on {len(sites)} other site(s): {', '.join(sites[:6])}" if sites
                else "photo not found anywhere else (exact matches)")
    return "done"


def _tool_payload_for_model(tool: str, result: Dict[str, Any]) -> Dict[str, Any]:
    """What the model sees (keeps context small)."""
    if tool == "web_search" and result.get("ok"):
        return {"summary": result["summary"], "source_titles": [s["title"] for s in result.get("sources", [])]}
    if tool == "fetch_page" and result.get("ok"):
        keep = {k: result.get(k) for k in ("final_url", "redirected_to_other_domain", "http_status", "title", "emails", "phone_numbers_found", "text_length")}
        keep["text"] = (result.get("text") or "")[:2500]
        return keep
    return result


def collect_artifacts(listing: ListingInput, turns: Sequence[ChatTurn]) -> Dict[str, List[str]]:
    texts = [listing.raw_text, listing.seller_notes or ""] + [t.text for t in turns if t.speaker == "seller"]
    urls: List[str] = []
    if listing.listing_url:
        urls.append(listing.listing_url)
    for t in texts:
        for u in tools.find_urls(t):
            if u not in urls:
                urls.append(u)
    vins: List[str] = []
    for t in texts:
        for v in tools.find_vins(t):
            if v not in vins:
                vins.append(v)
    return {"urls": urls[:8], "vins": vins}


async def _run_tool(name: str, args: Dict[str, Any], llm: GeminiLLMClient, usage: TokenUsageAccumulator) -> Dict[str, Any]:
    settings = get_settings()
    try:
        if name == "web_search":
            return await tools.web_search(str(args.get("query") or ""), llm=llm, usage=usage,
                                          exclude_domains=list(settings.search_exclude_domains))
        if name == "lookup_domain":
            return await tools.lookup_domain(str(args.get("domain") or ""))
        if name == "check_url_reputation":
            return await tools.check_url_reputation(str(args.get("url") or ""))
        if name == "fetch_page":
            return await tools.fetch_page(str(args.get("url") or ""))
        if name == "decode_vin":
            return await tools.decode_vin(str(args.get("vin") or ""))
    except Exception as exc:  # tools are written not to raise; this is a last resort
        return {"ok": False, "error": f"{type(exc).__name__}"}
    return {"ok": False, "error": f"unknown tool {name}"}


def _forced_calls(required: Sequence[str], artifacts: Dict[str, List[str]], previous: Optional[Investigation]) -> List[Dict[str, Any]]:
    """The checks a matched playbook requires, for the things this listing actually gives us to check.

    Only concrete artifacts trigger a check (a non-platform website, a link, a VIN), so a private
    seller with nothing to look up is not searched just because a playbook matched.
    """
    done = {(st.tool, json.dumps(st.args, sort_keys=True)) for st in (previous.steps if previous else [])}
    urls = [u for u in artifacts["urls"] if tools.registrable_domain(u) and tools.registrable_domain(u) not in PLATFORM_DOMAINS]
    domains: List[str] = []
    for u in urls:
        d = tools.registrable_domain(u)
        if d not in domains:
            domains.append(d)
    calls: List[Dict[str, Any]] = []
    if "lookup_domain" in required:
        calls += [{"name": "lookup_domain", "args": {"domain": d}} for d in domains[:3]]
    if "check_url_reputation" in required:
        calls += [{"name": "check_url_reputation", "args": {"url": u}} for u in urls[:3]]
    if "fetch_page" in required and urls:
        calls.append({"name": "fetch_page", "args": {"url": urls[0]}})
    if "decode_vin" in required:
        calls += [{"name": "decode_vin", "args": {"vin": v}} for v in artifacts["vins"][:2]]
    if "web_search" in required and domains:
        calls.append({"name": "web_search", "args": {"query": f"\"{domains[0]}\" scam OR complaint OR review"}})
    return [c for c in calls if (c["name"], json.dumps({k: str(v)[:200] for k, v in c["args"].items()}, sort_keys=True)) not in done]


def _forced_results_text(forced: Sequence[Dict[str, Any]], results: Sequence[Dict[str, Any]], start: int = 1) -> str:
    """Full results of the playbook's required checks, so the agent does not repeat them."""
    blocks = [
        f"{start + i}. {c['name']}({json.dumps(c['args'])}) returned:\n"
        + json.dumps(_tool_payload_for_model(c["name"], r), default=str)[:3000]
        for i, (c, r) in enumerate(zip(forced, results))
    ]
    return (
        f"Required checks already run for you (call numbers {start}-{start + len(forced) - 1}). These are the full results: "
        "do not call the same tool with the same input again; follow up only on new leads.\n"
        + "\n\n".join(blocks)
        + f"\nCite them by these numbers; your own tool calls are numbered from {start + len(forced)}."
    )


def _steps_digest(steps: Sequence[InvestigationStep]) -> str:
    lines = []
    for st in steps:
        line = f"{st.n}. {st.tool}({json.dumps(st.args)}) -> {st.result_brief}"
        if st.sources:
            line += " | source titles: " + "; ".join(str(src.get("title") or "") for src in st.sources)
        lines.append(line)
    return "\n".join(lines)


async def search_photos(listing: ListingInput, seller_sites: Set[str]) -> List[Dict[str, Any]]:
    """Reverse-search every attached photo (up to 3). Always runs, before the agent loop, so the model
    can't skip it; matches on the seller's own website are dropped (a seller reusing their own photo)."""
    images = [i for i in listing.images[:3] if isinstance(i, str) and i.strip()]
    results = await asyncio.gather(*(tools.reverse_image_search(i) for i in images))
    out = []
    for n, res in enumerate(results, 1):
        if res.get("ok"):
            res = dict(res)
            res["exact_match_pages"] = [p for p in res.get("exact_match_pages", [])
                                        if tools.registrable_domain(p["site"]) not in seller_sites]
        out.append({"photo": n, **res})
    return out


def _photo_lines(photo_results: List[Dict[str, Any]]) -> str:
    if not photo_results:
        return "Reverse image search: no photos attached."
    lines = ["Reverse image search of the listing photos (exact matches elsewhere on the web):"]
    for r in photo_results:
        if not r.get("ok"):
            lines.append(f"- photo {r['photo']}: search failed ({r.get('error')})")
            continue
        pages = r.get("exact_match_pages") or []
        lines.append(f"- photo {r['photo']}: {len(pages)} exact-match page(s); {r.get('look_alike_pages', 0)} look-alike only; "
                     f"social media: {', '.join(r.get('social_media_sites') or []) or 'none'}")
        for p in pages[:8]:
            lines.append(f"    {p['site']} | {p['title'] or '(no title)'} | {p['url']}")
    return "\n".join(lines)


def _user_prompt(listing: ListingInput, turns: Sequence[ChatTurn], artifacts: Dict[str, List[str]], previous: Optional[Investigation],
                 photo_results: Optional[List[Dict[str, Any]]] = None) -> str:
    lines = [
        f"Listing URL: {listing.listing_url or 'none'}",
        f"Asking price: ${listing.asking_price:,.2f}",
        f"Listing text:\n\"\"\"\n{listing.raw_text[:2500]}\n\"\"\"",
    ]
    if listing.seller_notes:
        lines.append(f"Seller profile notes: {listing.seller_notes[:500]}")
    if turns:
        chat = "\n".join(f"{t.speaker.upper()}: {t.text}" for t in turns[-20:])
        lines.append(f"Chat so far:\n{chat}")
    lines.append(f"Links found in the listing/chat: {artifacts['urls'] or 'none'}")
    lines.append(f"VINs found: {artifacts['vins'] or 'none'}")
    lines.append(_photo_lines(photo_results or []))
    if previous and previous.steps:
        done = [f"{s.tool}({json.dumps(s.args)}) -> {s.result_brief}" for s in previous.steps]
        lines.append("Already checked earlier in this conversation (do not repeat unless needed):\n" + "\n".join(done))
    return "\n\n".join(lines)


async def investigate(
    listing: ListingInput,
    turns: Sequence[ChatTurn],
    llm: GeminiLLMClient,
    usage: TokenUsageAccumulator,
    previous: Optional[Investigation] = None,
    playbooks: Sequence[PlaybookMatch] = (),
) -> Investigation:
    settings = get_settings()
    artifacts = collect_artifacts(listing, turns)
    max_calls = settings.investigator_max_tool_calls
    system = INVESTIGATOR_PROMPT.format(max_calls=max_calls)
    steps: List[InvestigationStep] = []
    raw_results: List[Dict[str, Any]] = []
    seller_sites = {d for d in (tools.registrable_domain(u) for u in artifacts["urls"]) if d}
    t_photos = time.perf_counter()
    if listing.images:
        n_img = len(listing.images)
        progress.emit("tool", f"Searching the web for the listing photo{'' if n_img == 1 else 's'}", id="photos", parent="investigate", tool="reverse_image_search")
    photo_results = await search_photos(listing, seller_sites) if listing.images else []
    if listing.images:
        found = sorted({p["site"] for r in photo_results for p in r.get("exact_match_pages", [])})
        progress.emit("tool_done", (f"Same photo found on {', '.join(found[:4])}" if found
                                    else "Photos not found anywhere else"), id="photos", ok=True)
    for r in photo_results:
        steps.append(InvestigationStep(
            n=len(steps) + 1, tool="reverse_image_search", args={"photo": str(r["photo"])}, ok=bool(r.get("ok")),
            result_brief=_brief("reverse_image_search", r)[:300],
            seconds=round(time.perf_counter() - t_photos, 2)))
        raw_results.append({"tool": "reverse_image_search", "args": {"photo": r["photo"]}, "result": r})
    final_text = ""
    t_start = time.perf_counter()

    def _append(name: str, args: Dict[str, Any], result: Dict[str, Any], seconds: float, forced: bool = False) -> None:
        steps.append(InvestigationStep(
            n=len(steps) + 1, tool=name, args={k: str(v)[:200] for k, v in args.items()},
            ok=bool(result.get("ok")), result_brief=_brief(name, result)[:300],
            sources=[s for s in result.get("sources", [])][:6] if name == "web_search" else [],
            seconds=round(seconds, 2), required_by_playbook=forced,
        ))
        raw_results.append({"tool": name, "args": args, "result": result})

    call_no = [0]

    async def _timed_tool(name: str, args: Dict[str, Any]):
        call_no[0] += 1
        cid = f"tool{call_no[0]}"
        progress.emit("tool", _call_text(name, args), id=cid, parent="investigate", tool=name)
        t0 = time.perf_counter()
        result = await _run_tool(name, args, llm, usage)
        progress.emit("tool_done", _finding(name, result), id=cid, ok=bool(result.get("ok")))
        return result, time.perf_counter() - t0

    async def _record(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        result, secs = await _timed_tool(name, args)
        _append(name, args, result, secs)
        return result

    # Checks the matched playbooks require: run by Python, in parallel, before the agent starts,
    # so the agent sees the results and can follow up. They don't use the agent's own tool budget.
    available = [d["name"] for d in TOOL_DECLARATIONS]
    required = [t for t in playbook.required_tools(playbooks) if t in available]
    forced = _forced_calls(required, artifacts, previous)
    prompt = _user_prompt(listing, turns, artifacts, previous, photo_results)
    first_forced = len(steps) + 1  # photo searches come first in the numbering
    if forced:
        timed = await asyncio.gather(*[_timed_tool(c["name"], c["args"]) for c in forced])
        for c, (r, secs) in zip(forced, timed):  # numbered in list order, matching the prompt below
            _append(c["name"], c["args"], r, secs, forced=True)
        results = [r for r, _ in timed]
        prompt += "\n\n" + _forced_results_text(forced, results, start=first_forced)
    hint = playbook.investigator_hint(playbooks, available)
    if hint:
        prompt += "\n\n" + hint
    contents: List[Dict[str, Any]] = [{"role": "user", "parts": [{"text": prompt}]}]
    n_forced = len(steps)

    async def loop() -> None:
        nonlocal final_text
        for _ in range(max_calls + 2):
            calls, text, model_content = await llm.generate_turn_with_tools(
                system_prompt=system, contents=contents, function_declarations=TOOL_DECLARATIONS,
                usage=usage, temperature=0.0, on_thought=lambda t: progress.emit("thought", t, parent="investigate"),
            )
            contents.append(model_content)
            if not calls:
                final_text = text
                return
            responses = []
            for fc in calls:
                name = str(fc.get("name") or "")
                args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                if len(steps) - n_forced >= max_calls:
                    result = {"ok": False, "error": "tool budget used up; give your final JSON now"}
                else:
                    result = await _record(name, args)
                responses.append({"functionResponse": {"name": name, "response": _tool_payload_for_model(name, result)}})
            contents.append({"role": "user", "parts": responses})
        # Out of turns: ask for the verdict without tools.
        contents.append({"role": "user", "parts": [{"text": "Stop calling tools. Reply with the final JSON now."}]})
        _, final, _ = await llm.generate_turn_with_tools(
            system_prompt=system, contents=contents, function_declarations=TOOL_DECLARATIONS, usage=usage, temperature=0.0)
        final_text = final

    timed_out = False
    try:
        await asyncio.wait_for(loop(), timeout=settings.investigator_timeout_s)
    except asyncio.TimeoutError:
        timed_out = True
        logger.warning("Investigator hit its %.0fs budget after %d tool calls", settings.investigator_timeout_s, len(steps))
        if steps:
            # Out of time mid-investigation: ask for the final report from the checks already done,
            # rather than throwing their findings away. The chat history may end mid tool call, so
            # this is a fresh, tool-free request over a digest of every completed step.
            try:
                written = await asyncio.wait_for(llm.generate_json(
                    system_prompt=system,
                    user_prompt=prompt + "\n\nTime is up. Checks completed so far:\n" + _steps_digest(steps)
                    + "\n\nDo not call tools. Reply with ONLY the final JSON, based on these results.",
                    usage=usage, temperature=0.0,
                ), timeout=WRITE_UP_TIMEOUT_S)
                final_text = json.dumps(written)
            except Exception as exc:
                logger.warning("Investigator write-up after timeout failed: %s", exc)
    except Exception as exc:
        logger.warning("Investigator failed: %s", exc)
        return Investigation(status="FAILED", summary=f"Investigation failed ({type(exc).__name__}).",
                             steps=steps, artifacts=artifacts, seconds=round(time.perf_counter() - t_start, 2))

    try:
        report = extract_json_object(final_text) if final_text else {}
    except ValueError:
        report = {}

    inv = Investigation(
        status="TIMEOUT" if timed_out else "OK",
        assessment=str(report.get("assessment") or ("NOTHING_TO_CHECK" if not steps else "NO_EVIDENCE")).upper(),
        summary=str(report.get("summary") or "")[:800],
        entities=[e for e in report.get("entities") or [] if isinstance(e, dict)][:8],
        findings=[f for f in report.get("findings") or [] if isinstance(f, dict)][:12],
        steps=steps,
        artifacts=artifacts,
        seconds=round(time.perf_counter() - t_start, 2),
    )
    inv.facts = derive_facts(raw_results, report, steps)
    inv.evidence_signals, inv.established = derive_evidence(inv)
    return inv


def derive_facts(raw_results: List[Dict[str, Any]], report: Dict[str, Any], steps: List[InvestigationStep]) -> Dict[str, Any]:
    """Structured facts computed from raw tool output, not from the model's prose."""
    domains: Dict[str, Dict[str, Any]] = {}
    not_found: List[str] = []
    flagged: List[Dict[str, Any]] = []
    vins: List[Dict[str, Any]] = []
    photo_sites: Dict[str, Dict[str, Any]] = {}
    for r in raw_results:
        res = r["result"]
        if not res.get("ok"):
            continue
        if r["tool"] == "lookup_domain" and res.get("found"):
            domains[res["domain"]] = {"registered": res.get("registered"), "age_days": res.get("age_days"), "status": res.get("status")}
        elif r["tool"] == "lookup_domain" and res.get("found") is False:
            not_found.append(res["domain"])
        elif r["tool"] == "check_url_reputation" and res.get("flagged"):
            flagged.append({"url": res["url"], "threat_types": res.get("threat_types")})
        elif r["tool"] == "decode_vin":
            vins.append({k: res.get(k) for k in ("vin", "valid", "year", "make", "model")})
        elif r["tool"] == "reverse_image_search":
            for p in res.get("exact_match_pages", []):
                photo_sites.setdefault(p["site"], {"url": p["url"], "title": p.get("title"), "photo": r["args"].get("photo")})

    # Complaint reports count only if they cite a source the cited web_search step really returned.
    titles_by_step = {s.n: {(src.get("title") or "").lower() for src in s.sources} for s in steps if s.tool == "web_search"}
    verified, unverified = [], []
    for c in report.get("complaint_reports") or []:
        if not isinstance(c, dict):
            continue
        try:
            step = int(c.get("step"))
        except (TypeError, ValueError):
            step = -1
        title = str(c.get("source_title") or "").lower().strip()
        (verified if title and title in titles_by_step.get(step, set()) else unverified).append(c)

    entity_sites = set()
    for e in report.get("entities") or []:
        if isinstance(e, dict) and e.get("website"):
            d = tools.registrable_domain(str(e["website"]))
            if d:
                entity_sites.add(d)
    # The model's photo verdict counts only if the site it rests on really came back from the image search.
    po = report.get("photo_origin") if isinstance(report.get("photo_origin"), dict) else {}
    site = _norm_site(str(po.get("site") or ""))
    photo_origin = None
    if po.get("verdict"):
        matched = next((s for s in photo_sites if site and (s == site or s.endswith("." + site) or site.endswith("." + s))), None)
        photo_origin = {"verdict": str(po.get("verdict")).upper(), "site": matched or site or None,
                        "verified": bool(matched), "reason": str(po.get("reason") or "")[:300],
                        "page": photo_sites.get(matched, {}).get("url") if matched else None}
    return {"photo_match_sites": sorted(photo_sites), "photo_origin": photo_origin,
            "domains": domains, "domains_not_found": sorted(set(not_found) - set(domains)),
            "flagged_urls": flagged, "vins": vins,
            "complaints_verified": verified, "complaints_unverified": unverified,
            "entity_websites": sorted(entity_sites)}


def _norm_site(s: str) -> str:
    s = s.strip().lower()
    s = (urlparse(s).hostname or s) if "://" in s else s.split("/")[0]
    return s[4:] if s.startswith("www.") else s


PHOTO_FLAGS = {
    "STOLEN_FROM_OTHER_SELLER": "This photo belongs to a different seller; the animal in the ad may not exist.",
    "STOCK_PHOTO": "This is a stock or published image, not a photo of the seller's own animal.",
    "SCAM_RING": "The same photo is used by several sellers under different names, a pattern of one scam operation.",
}


def derive_evidence(inv: Investigation):
    """Turn facts into guardrail signals using thresholds fixed in config (not tuned on the eval)."""
    settings = get_settings()
    facts = inv.facts or {}
    signals: List[FraudSignal] = []
    established: Set[str] = set()

    for f in facts.get("flagged_urls", []):
        signals.append(FraudSignal(
            rule_id="E1_FLAGGED_URL", severity="HARD", source="EVIDENCE",
            quote=f"{f['url']} is flagged by Google Web Risk ({', '.join(f.get('threat_types') or [])})",
            explanation="Google lists this link as a phishing or malware site."))

    seller_sites = set(facts.get("entity_websites", [])) | {
        tools.registrable_domain(u) for u in inv.artifacts.get("urls", []) if tools.registrable_domain(u)
    }
    complaint_entities = {str(c.get("entity") or "").lower() for c in facts.get("complaints_verified", [])}
    concrete_red_fact = bool(facts.get("flagged_urls"))
    old_seller_site = False
    for domain, d in facts.get("domains", {}).items():
        if domain in PLATFORM_DOMAINS or domain not in seller_sites:
            continue
        age = d.get("age_days")
        if age is None:
            continue
        if age < settings.young_domain_days:
            concrete_red_fact = True
            signals.append(FraudSignal(
                rule_id="E2_NEW_WEBSITE", severity="HARD", source="EVIDENCE",
                quote=f"{domain} was registered on {d.get('registered')} ({age} days ago)",
                explanation="The business's website is less than a year old; buyers are being asked to trust a brand-new site."))
        elif age < 3 * 365:
            concrete_red_fact = True
            years = max(1, age // 365)
            signals.append(FraudSignal(
                rule_id="E2B_RECENT_WEBSITE", severity="SOFT", source="EVIDENCE",
                quote=f"{domain} was registered on {d.get('registered')} (about {years} year{'s' if years > 1 else ''} ago)",
                explanation="The business's website is only a year or two old; confirm the business exists before paying."))
        elif age >= settings.established_domain_days and not facts.get("flagged_urls"):
            established.add(domain)
            old_seller_site = True

    # A seller website with no public registration record at all.
    for domain in sorted(set(facts.get("domains_not_found", [])) & seller_sites - PLATFORM_DOMAINS):
        concrete_red_fact = True
        signals.append(FraudSignal(
            rule_id="E5_NO_REGISTRATION_RECORD", severity="SOFT", source="EVIDENCE",
            quote=f"No public registration record was found for {domain}",
            explanation="The website's age and ownership can't be confirmed."))

    complaints = facts.get("complaints_verified", [])
    sources = {str(c.get("source_title") or "").lower() for c in complaints}
    if complaints:
        concrete_red_fact = True
        # Fraud reports about a long-established business are a warning, not a block:
        # real businesses collect disputes; brand-new fake stores collect fraud reports.
        severity = "HARD" if len(sources) >= 2 and not old_seller_site else "SOFT"
        who = ", ".join(sorted({str(c.get('entity')) for c in complaints}))[:120]
        signals.append(FraudSignal(
            rule_id="E3_COMPLAINTS_FOUND", severity=severity, source="EVIDENCE",
            quote=f"Fraud complaints or warnings found about {who} ({len(sources)} source{'s' if len(sources) != 1 else ''}: {', '.join(sorted(sources))[:150]})",
            explanation="Independent sources report problems with this business."))

    po = facts.get("photo_origin") or {}
    if po.get("verified") and po.get("verdict") in PHOTO_FLAGS:
        concrete_red_fact = True
        signals.append(FraudSignal(
            rule_id="E7_PHOTO_FOUND_ELSEWHERE", severity="HARD", source="EVIDENCE",
            quote=f"The listing photo also appears on {po['site']}" + (f" ({po['page']})" if po.get("page") else ""),
            explanation=PHOTO_FLAGS[po["verdict"]]))

    red = [f for f in inv.findings if str(f.get("weight", "")).upper() == "RED_FLAG"]
    # The agent's overall judgment can block only when backed by a concrete fact from a tool
    # (new/unregistered site, flagged link, fraud reports) or a cited red-flag finding, and
    # never for a seller whose own website is long-established.
    if inv.assessment == "LIKELY_FRAUD" and (concrete_red_fact or red) and not old_seller_site \
            and not any(s.severity == "HARD" for s in signals):
        why = red[0].get("fact") if red else "see the checks above"
        signals.append(FraudSignal(
            rule_id="E6_INVESTIGATION_CONCLUDED_FRAUD", severity="HARD", source="EVIDENCE",
            quote=f"Investigation concluded likely fraud: {str(why)[:250]}",
            explanation="The investigator's checks point to a fake business."))
    if red and not any(s.severity == "HARD" for s in signals):
        signals.append(FraudSignal(
            rule_id="E4_INVESTIGATOR_RED_FLAG", severity="SOFT", source="EVIDENCE",
            quote=str(red[0].get("fact") or "")[:300],
            explanation="The investigator found something that doesn't add up; check before paying."))

    # A business is "established" only if its site is old AND nothing negative turned up about it.
    for e in inv.entities:
        site = tools.registrable_domain(str(e.get("website") or "")) if e.get("website") else None
        if site in established and str(e.get("name") or "").lower() not in complaint_entities:
            established.add(str(e.get("name") or "").lower())
    if complaints:
        established -= {d for d in established if any(d in str(c.get("entity", "")).lower() for c in complaints)}
    return signals, sorted(x for x in established if x)
