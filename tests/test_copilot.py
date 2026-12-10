"""Offline tests for the conversation copilot: chat turns, claim verifier, guardrails, caching, API."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app.main as main_mod  # noqa: E402
from app.agents import analyze_thread  # noqa: E402
from app.chat import parse_chat, parse_labeled_lines  # noqa: E402
from app.guardrails import evaluate_thread_guardrails, is_quote_verified  # noqa: E402
from app.llm_client import GeminiLLMClient, TokenUsageAccumulator  # noqa: E402
from app.mcp_client import ShopMCPClient  # noqa: E402
from app.schemas import (  # noqa: E402
    ChatTurn,
    FraudSignal,
    ListingInput,
    RetailBenchmarkResult,
    ScamAuditResult,
)
from app.verifier import verify_signals  # noqa: E402


def _gemini_json(obj, usage=None):
    return httpx.Response(
        200,
        json={
            "candidates": [{"content": {"role": "model", "parts": [{"text": json.dumps(obj)}]}}],
            "usageMetadata": usage or {"promptTokenCount": 50, "candidatesTokenCount": 20, "totalTokenCount": 70},
        },
    )


FAIR = RetailBenchmarkResult(
    mcp_status="OK", retail_median=400.0, fair_used_min=200.0, fair_used_max=300.0,
    price_assessment="FAIR", best_match_quality="EXACT",
)


def _audit(signals):
    return ScamAuditResult(active_fraud_signals=signals, risk_score=50, risk_tier="MEDIUM")


class TestQuoteMatching(unittest.TestCase):
    def test_no_bag_of_words_match_on_negated_text(self) -> None:
        listing = "Switch OLED. No Zelle, no deposits, no holds. Cash at pickup only."
        # Every word of the fake quote appears in the listing, but not as a phrase.
        self.assertFalse(is_quote_verified("Zelle deposits hold", listing))
        self.assertFalse(is_quote_verified("deposit to hold", listing))
        self.assertTrue(is_quote_verified("no deposits", listing))

    def test_curly_quotes_whitespace_and_ellipsis(self) -> None:
        text = "I’m out of town.   Send the deposit\nfirst and my brother ships it."
        self.assertTrue(is_quote_verified("I'm out of town", text))
        self.assertTrue(is_quote_verified("Send the deposit first", text))
        self.assertTrue(is_quote_verified("Send the deposit ... my brother ships it", text))
        self.assertFalse(is_quote_verified("my brother ships it ... Send the deposit", text))


class TestThreadGuardrails(unittest.TestCase):
    turns = [
        ChatTurn(speaker="buyer", text="Can I send a Zelle deposit to hold it?"),
        ChatTurn(speaker="seller", text="No need for a deposit, pay when you see it."),
    ]

    def test_buyer_words_never_count_against_seller(self) -> None:
        sig = FraudSignal(
            rule_id="DEPOSIT", severity="HARD", source="CHAT", turn_index=0,
            quote="Zelle deposit to hold", explanation="x", verification="PRESENT",
        )
        gate = evaluate_thread_guardrails(
            _audit([]), FAIR, raw_text="Dyson V8, pickup only.",
            conversation_audit=_audit([sig]), turns=self.turns,
        )
        self.assertEqual(gate.verdict, "BUY_USED")
        self.assertEqual(len(gate.conversation_audit.dismissed_signals), 1)

    def test_negated_signal_is_dismissed(self) -> None:
        sig = FraudSignal(
            rule_id="DEPOSIT", severity="HARD", source="CHAT", turn_index=1,
            quote="No need for a deposit", explanation="x", verification="NEGATED",
        )
        gate = evaluate_thread_guardrails(
            _audit([]), FAIR, raw_text="Dyson V8", conversation_audit=_audit([sig]), turns=self.turns,
        )
        self.assertEqual(gate.verdict, "BUY_USED")
        self.assertEqual(gate.combined_audit.dismissed_signals[0].verification, "NEGATED")

    def test_present_chat_signal_blocks_and_wrong_index_is_relocated(self) -> None:
        turns = [
            ChatTurn(speaker="buyer", text="Still available?"),
            ChatTurn(speaker="seller", text="Yes. Send $50 on Cash App first to hold it."),
        ]
        sig = FraudSignal(
            rule_id="PREPAY", severity="HARD", source="CHAT", turn_index=0,  # wrong index
            quote="Send $50 on Cash App first", explanation="x", verification="PRESENT",
        )
        gate = evaluate_thread_guardrails(
            _audit([]), FAIR, raw_text="iPad", conversation_audit=_audit([sig]), turns=turns,
        )
        self.assertEqual(gate.verdict, "RUN_BUY_NEW")
        self.assertEqual(gate.trigger, "HARD_FRAUD_SIGNAL_IN_CHAT")
        self.assertEqual(gate.conversation_audit.active_fraud_signals[0].turn_index, 1)

    def test_unverified_hard_signal_warns_but_never_blocks(self) -> None:
        sig = FraudSignal(
            rule_id="PREPAY", severity="HARD", source="TEXT",
            quote="ships only", explanation="x", verification="UNVERIFIED",
        )
        gate = evaluate_thread_guardrails(_audit([sig]), FAIR, raw_text="Camera, ships only.")
        self.assertEqual(gate.verdict, "BUY_USED_VERIFY_IN_PERSON")
        self.assertEqual(gate.listing_audit.active_fraud_signals[0].severity, "SOFT")


class TestPricingTimeoutFallback(unittest.TestCase):
    """Regression for dev_syn_o05 (was neg_08): a pricing timeout used to return UNKNOWN and skip the overpriced rule."""

    def _catalog(self, rows):
        return {
            str(i): {"product_id": str(i), "title": t, "merchant": m, "price": pr, "url": "https://x", "currency": "USD"}
            for i, (t, m, pr) in enumerate(rows)
        }

    def test_overpriced_call_made_by_rule_and_preowned_excluded(self) -> None:
        from app.agents import _fallback_benchmark
        cat = self._catalog([
            ("10281 Bonsai Tree (Pre-Owned)", "Bricks & Minifigs", 29.99),
            ("LEGO Adult Builders Expert Bonsai Tree 10281", "Barnes & Noble", 49.99),
            ("LEGO Botanical Collection Bonsai Tree Building Set 10281", "Elephant's Trunk", 64.99),
        ])
        b = _fallback_benchmark(["lego bonsai"], cat, False, reason="timeout.",
                                product_name="LEGO 10281 Bonsai Tree", asking_price=60)
        self.assertEqual(b.retail_median, 57.49)  # pre-owned $29.99 excluded
        self.assertEqual(b.price_assessment, "OVERPRICED_VS_NEW")
        gate = evaluate_thread_guardrails(_audit([]), b, raw_text="Lego 10281 Bonsai Tree, opened")
        self.assertEqual(gate.verdict, "OVERPRICED_BUY_NEW")

    def test_accessories_do_not_set_the_price(self) -> None:
        from app.agents import _fallback_benchmark
        cat = self._catalog([("Breville Water Filter 2-pack", "Breville", 14.95), ("Milk Jug 480ml", "Breville", 24.95)])
        b = _fallback_benchmark(["breville"], cat, False, product_name="Breville Bambino Plus espresso machine", asking_price=300)
        self.assertEqual(b.price_assessment, "UNKNOWN")
        self.assertEqual(b.best_match_quality, "NONE")
        self.assertIsNone(b.retail_median)

    def test_never_calls_suspiciously_low_by_rule(self) -> None:
        from app.agents import _deterministic_assessment
        self.assertEqual(_deterministic_assessment(10, 100), "UNKNOWN")
        self.assertEqual(_deterministic_assessment(40, 100), "GREAT_DEAL")
        self.assertEqual(_deterministic_assessment(70, 100), "FAIR")
        self.assertEqual(_deterministic_assessment(90, 100), "OVERPRICED_VS_NEW")


class TestChatParsing(unittest.IsolatedAsyncioTestCase):
    def test_labeled_lines(self) -> None:
        turns = parse_labeled_lines("Me: hi\nDana: yes!\nDana: Zelle first\nlike now\nMe: can I see it?")
        self.assertEqual([t.speaker for t in turns], ["buyer", "seller", "buyer"])
        self.assertEqual(turns[1].text, "yes!\nZelle first\nlike now")

    def test_unlabeled_text_is_not_forced(self) -> None:
        self.assertIsNone(parse_labeled_lines("is it available?\nyes it is\ncool"))
        # Two different unknown names: ambiguous, leave it to the LLM parser.
        self.assertIsNone(parse_labeled_lines("Ann: hi\nBob: hello\nAnn: ok"))

    async def test_llm_text_parse_uses_guard_model(self) -> None:
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            return _gemini_json({"turns": [
                {"speaker": "buyer", "text": "is it available?"},
                {"speaker": "seller", "text": "yes, cashapp first"},
            ], "needs_review": False})

        llm = GeminiLLMClient(api_key="k", model="main-model", transport=httpx.MockTransport(handler))
        with patch.dict("os.environ", {"GUARD_MODEL": "tiny-model"}):
            res = await parse_chat(text="is it available?\n10:02\nyes, cashapp first", images=[], seller_name=None, llm=llm)
        self.assertEqual(res.method, "LLM_TEXT")
        self.assertEqual([t.speaker for t in res.turns], ["buyer", "seller"])
        self.assertIn("tiny-model", seen["url"])


class TestClaimVerifier(unittest.IsolatedAsyncioTestCase):
    async def test_escalates_only_unsure_claims_to_high_thinking(self) -> None:
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            level = body["generationConfig"]["thinkingConfig"]["thinkingLevel"]
            ids = [c["id"] for c in json.loads(body["contents"][0]["parts"][0]["text"])["claims"]]
            calls.append((level, ids))
            if level == "low":
                return _gemini_json({"results": [
                    {"id": 0, "label": "PRESENT", "confidence": 0.95},
                    {"id": 1, "label": "PRESENT", "confidence": 0.4},
                ]})
            return _gemini_json({"results": [{"id": 1, "label": "REPORTED_OR_HYPOTHETICAL", "confidence": 0.9}]})

        turns = [
            ChatTurn(speaker="seller", text="Send a $40 deposit first."),
            ChatTurn(speaker="seller", text="Last buyer asked me for a code, lol."),
        ]
        sigs = [
            FraudSignal(rule_id="A", severity="HARD", source="CHAT", turn_index=0, quote="Send a $40 deposit first", explanation="x"),
            FraudSignal(rule_id="B", severity="HARD", source="CHAT", turn_index=1, quote="asked me for a code", explanation="x"),
            FraudSignal(rule_id="C", severity="SOFT", source="IMAGE", quote="stock photo", explanation="x"),
        ]
        llm = GeminiLLMClient(api_key="k", transport=httpx.MockTransport(handler))
        out = await verify_signals(sigs, llm=llm, usage=TokenUsageAccumulator(), listing_source="", turns=turns)
        self.assertEqual(calls, [("low", [0, 1]), ("high", [1])])
        self.assertEqual((out[0].verification, out[0].verifier_effort), ("PRESENT", "low"))
        self.assertEqual((out[1].verification, out[1].verifier_effort), ("REPORTED_OR_HYPOTHETICAL", "high"))
        self.assertIsNone(out[2].verification)  # IMAGE signals are not text-checkable

    async def test_outage_marks_unverified(self) -> None:
        llm = GeminiLLMClient(api_key="k", transport=httpx.MockTransport(lambda r: httpx.Response(400, text="bad")))
        sig = FraudSignal(rule_id="A", severity="HARD", source="TEXT", quote="x", explanation="x")
        out = await verify_signals([sig], llm=llm, usage=TokenUsageAccumulator(), listing_source="x")
        self.assertEqual(out[0].verification, "UNVERIFIED")


class TestThreadPipeline(unittest.IsolatedAsyncioTestCase):
    async def test_chat_scam_blocks_and_context_skips_repricing(self) -> None:
        counts = {"extract": 0, "listing_audit": 0, "bench": 0, "conv": 0, "verify": 0, "synth": 0, "web": 0, "investigate": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            sys_text = body["systemInstruction"]["parts"][0]["text"]
            if "product listing normalizer" in sys_text:
                counts["extract"] += 1
                return _gemini_json({"product_name": "Barrel sauna", "brand": None, "category": "sauna",
                                     "condition": "used", "initial_search_query": "barrel sauna 4 person"})
            if "Quote-First Scam & Risk Auditor" in sys_text:
                counts["listing_audit"] += 1
                return _gemini_json({"active_fraud_signals": [], "missing_info_questions": [], "risk_score": 5, "risk_tier": "LOW"})
            if "Retail Benchmarker Agent" in sys_text:
                counts["bench"] += 1
                return _gemini_json({"mcp_status": "NO_MATCH", "best_match_quality": "NONE", "selected_products": []})
            if "Tier-2 Web Retail Benchmarker" in sys_text:
                counts["web"] += 1
                return _gemini_json({"retail_median": 3500, "fair_used_min": 1800, "fair_used_max": 2600,
                                     "price_assessment": "FAIR", "price_reasoning": "ok", "best_match_quality": "CLOSE"})
            if "Conversation Auditor" in sys_text:
                counts["conv"] += 1
                return _gemini_json({"active_fraud_signals": [{
                    "rule_id": "DEPOSIT_BEFORE_VIEWING", "severity": "HARD", "turn_index": 1,
                    "quote": "I need a 10% deposit sent first", "explanation": "Deposit before viewing."}],
                    "missing_info_questions": [], "risk_score": 90, "risk_tier": "HIGH"})
            if "Vouch's Investigator" in sys_text:
                counts["investigate"] += 1
                return _gemini_json({"entities": [], "findings": [], "complaint_reports": [],
                                     "assessment": "NOTHING_TO_CHECK", "summary": "Private seller, nothing to look up."})
            if "index of scam playbooks" in sys_text:
                return _gemini_json({"matches": []})
            if "Claim Verifier" in sys_text:
                counts["verify"] += 1
                self.assertIn("guard-model", str(request.url))
                return _gemini_json({"results": [{"id": 0, "label": "PRESENT", "confidence": 0.97}]})
            counts["synth"] += 1
            return _gemini_json({"verdict": "RUN_BUY_NEW" if counts["synth"] > 1 else "BUY_USED",
                                 "verdict_reasons": ["Seller asks for a deposit before viewing."],
                                 "headline": "Run", "summary": "Deposit before viewing.",
                                 "inspection_questions": [], "negotiation_dm": "should be stripped",
                                 "suggested_reply": {"text": "I only pay in person after seeing it.", "goal": "Boundary."},
                                 "watch_for": ["Smaller deposit offers"]})

        def mcp_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"products": []}}})

        llm = GeminiLLMClient(api_key="k", model="main-model", transport=httpx.MockTransport(handler))
        mcp = ShopMCPClient(transport=httpx.MockTransport(mcp_handler))
        listing = ListingInput(raw_text="Outdoor barrel sauna, cedar, local pickup.", asking_price=2800)
        turns = [
            ChatTurn(speaker="buyer", text="Can I see it this weekend?"),
            ChatTurn(speaker="seller", text="Sure! Before we set a time I need a 10% deposit sent first."),
        ]

        with patch.dict("os.environ", {"GUARD_MODEL": "guard-model"}):
            first = await analyze_thread(listing, turns=turns[:1], llm=llm, mcp=mcp)
            self.assertEqual(first.stage, "LISTING")
            self.assertEqual(counts["conv"], 0)
            self.assertEqual(counts["web"], 1)  # Shop MCP had no match -> Google fallback
            self.assertIsNotNone(first.suggested_reply)

            second = await analyze_thread(listing, turns=turns, context=first.context, llm=llm, mcp=mcp)

        self.assertEqual(second.verdict, "RUN_BUY_NEW")
        self.assertTrue(second.judged_by_model)
        self.assertEqual(first.verdict, "BUY_USED")
        self.assertIsNone(second.guardrail_triggered)  # the judge decided, not a fixed rule
        self.assertEqual(second.conversation_audit.active_fraud_signals[0].rule_id, "DEPOSIT_BEFORE_VIEWING")
        self.assertEqual(second.stage, "CONVERSATION")
        self.assertIsNone(second.negotiation_dm)
        self.assertEqual(second.suggested_reply.text, "I only pay in person after seeing it.")
        # Listing-level work ran once; only the chat-dependent steps ran again.
        self.assertEqual((counts["extract"], counts["listing_audit"], counts["web"]), (1, 1, 1))
        self.assertEqual((counts["conv"], counts["verify"], counts["synth"]), (1, 1, 2))
        self.assertTrue(second.token_usage["cached_listing_results"])
        # Investigator ran on the listing, and again once the seller replied (new seller turn).
        self.assertEqual(counts["investigate"], 2)
        self.assertEqual(second.investigation.assessment, "NOTHING_TO_CHECK")

    async def test_not_a_purchase_is_out_of_scope_and_skips_the_checks(self) -> None:
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            sys_text = json.loads(request.content)["systemInstruction"]["parts"][0]["text"]
            seen.append(sys_text[:40])
            if "product listing normalizer" in sys_text:
                return _gemini_json({"product_name": "none", "brand": None, "category": "none", "condition": "unknown",
                                     "initial_search_query": "none", "is_purchase": False,
                                     "scope_note": "This is a call from someone claiming to be your bank, not a purchase."})
            if "index of scam playbooks" in sys_text:
                return _gemini_json({"matches": []})
            raise AssertionError("no other step should run for an out-of-scope message: " + sys_text[:60])

        llm = GeminiLLMClient(api_key="k", model="main-model", transport=httpx.MockTransport(handler))
        mcp = ShopMCPClient(transport=httpx.MockTransport(lambda r: (_ for _ in ()).throw(AssertionError("no pricing"))))
        listing = ListingInput(raw_text="My bank called and says I must move my savings to a safe account today.", asking_price=0)
        out = await analyze_thread(listing, llm=llm, mcp=mcp)
        self.assertEqual(out.verdict, "OUT_OF_SCOPE")
        self.assertIn("isn't a purchase", out.headline)
        self.assertIn("claiming to be your bank", out.summary)
        self.assertIsNone(out.suggested_reply)
        self.assertIsNone(out.investigation)
        self.assertEqual(len(seen), 2)  # extractor + playbook matcher only

    async def test_changed_listing_ignores_stale_context(self) -> None:
        from app.agents import listing_fingerprint
        a = ListingInput(raw_text="Bike, good shape", asking_price=100)
        b = ListingInput(raw_text="Bike, good shape", asking_price=150)
        self.assertNotEqual(listing_fingerprint(a), listing_fingerprint(b))


class TestCopilotAPI(unittest.TestCase):
    def setUp(self) -> None:
        main_mod._hits.clear()
        self.client = TestClient(main_mod.app)

    def test_ui_has_copilot_panel(self) -> None:
        html = self.client.get("/").text
        for marker in ("copilotPanel", "Add to the Chat", "Paste Chat", "Screenshots", "Suggested", "Approve &amp; Create Shopify Checkout"):
            self.assertIn(marker, html)

    def test_ui_has_thread_tabs_and_examples_page(self) -> None:
        html = self.client.get("/").text
        for marker in ("threadTabs", "Your Checks", "+ New Check", 'href="/examples"'):
            self.assertIn(marker, html)
        ex = self.client.get("/examples")
        self.assertEqual(ex.status_code, 200)
        self.assertIn("Vouch Examples", ex.text)
        data = self.client.get("/static/examples.json").json()
        self.assertGreaterEqual(sum(len(s["cases"]) for s in data["sets"]), 30)  # the page shows a set of examples, not every eval set
        self.assertTrue(all(c["vouch"]["verdict"] for s in data["sets"] for c in s["cases"]))

    def test_chat_parse_requires_input(self) -> None:
        self.assertEqual(self.client.post("/api/chat/parse", json={}).status_code, 400)

    def test_chat_parse_labeled_lines_without_llm(self) -> None:
        r = self.client.post("/api/chat/parse", json={"text": "Me: hi\nSeller: deposit first pls"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["method"], "LABELED_LINES")

    def test_rate_limit_returns_429(self) -> None:
        with patch.dict("os.environ", {"RATE_LIMIT_PER_MIN": "2"}):
            codes = [self.client.post("/api/chat/parse", json={"text": "Me: a\nSeller: b"}).status_code for _ in range(3)]
        self.assertEqual(codes, [200, 200, 429])


if __name__ == "__main__":
    unittest.main()


class TestJudgeDecides(unittest.IsolatedAsyncioTestCase):
    async def _run(self, judge_verdict):
        from app.agents import run_verdict_synthesizer
        from app.schemas import ExtractedListing
        out = {"headline": "h", "summary": "s", "suggested_reply": {"text": "hi", "goal": "g"},
               "negotiation_dm": "offer $10 less"}
        if judge_verdict is not None:
            out["verdict"] = judge_verdict
        llm = GeminiLLMClient(api_key="k", transport=httpx.MockTransport(lambda r: _gemini_json(out)))
        return await run_verdict_synthesizer(
            listing=ListingInput(raw_text="Cargo trailer", asking_price=5000),
            extracted=ExtractedListing(product_name="trailer", category="trailer", initial_search_query="trailer"),
            scam_audit=_audit([]), benchmark=FAIR, llm=llm, usage=TokenUsageAccumulator(),
            fallback_verdict="RUN_BUY_NEW")

    async def test_model_verdict_wins_over_fallback(self) -> None:
        r = await self._run("BUY_USED")
        self.assertEqual((r["verdict"], r["judged_by_model"]), ("BUY_USED", True))
        self.assertEqual(r["negotiation_dm"], "offer $10 less")

    async def test_fallback_only_when_model_gives_no_verdict(self) -> None:
        r = await self._run(None)
        self.assertEqual((r["verdict"], r["judged_by_model"]), ("RUN_BUY_NEW", False))
        self.assertIsNone(r["negotiation_dm"])  # no haggling message on a RUN
