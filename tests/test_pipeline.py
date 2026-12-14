"""Comprehensive unit & integration test suite for Vouch."""

from __future__ import annotations

import asyncio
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

from app.agents import analyze_listing
from app.guardrails import evaluate_guardrails, is_quote_verified
from app.llm_client import GeminiLLMClient
from app.main import app
from app.mcp_client import ShopMCPClient, _parse_price_amount
from app.scraper import parse_listing_html
from app.schemas import (
    FraudSignal,
    ListingInput,
    RetailBenchmarkResult,
    ScamAuditResult,
    VisionAuditResult,
)


class TestGuardrails(unittest.TestCase):
    def test_quote_verification_drops_hallucinated_signals(self) -> None:
        raw = "Breville Bambino Plus in Astoria, works great, cash at meetup."
        hallucinated = FraudSignal(
            rule_id="DEPOSIT_SCAM",
            severity="HARD",
            quote="send $50 Zelle deposit now",
            explanation="Asked for deposit.",
        )
        audit = ScamAuditResult(
            active_fraud_signals=[hallucinated],
            missing_info_questions=["How old is it?"],
            risk_score=90,
            risk_tier="HIGH",
        )
        bench = RetailBenchmarkResult(
            mcp_status="OK",
            retail_median=499.95,
            fair_used_min=250.0,
            fair_used_max=375.0,
            price_assessment="GREAT_DEAL",
            best_match_quality="EXACT",
        )
        verdict, trigger, sanitized = evaluate_guardrails(raw, audit, bench)
        self.assertEqual(verdict, "BUY_USED")
        self.assertIsNone(trigger)
        self.assertEqual(len(sanitized.active_fraud_signals), 0)
        self.assertEqual(sanitized.risk_tier, "LOW")

    def test_quote_verification_token_overlap(self) -> None:
        raw = "Must send $50 Zelle deposit to hold before pickup in Astoria."
        self.assertTrue(is_quote_verified("send $50 zelle deposit to hold", raw))
        self.assertFalse(is_quote_verified("wire transfer via western union today", raw))

    def test_hard_fraud_signal_forces_run_buy_new(self) -> None:
        raw = "Breville Barista Touch sealed! Must send $50 Zelle deposit to hold."
        sig = FraudSignal(
            rule_id="ADVANCE_DEPOSIT",
            severity="HARD",
            quote="$50 Zelle deposit to hold",
            explanation="Advance Zelle deposit requested before meetup.",
        )
        audit = ScamAuditResult(
            active_fraud_signals=[sig],
            risk_score=95,
            risk_tier="HIGH",
        )
        bench = RetailBenchmarkResult(mcp_status="UNAVAILABLE", price_assessment="UNKNOWN")
        verdict, trigger, sanitized = evaluate_guardrails(raw, audit, bench)
        self.assertEqual(verdict, "RUN_BUY_NEW")
        self.assertEqual(trigger, "HARD_FRAUD_SIGNAL")
        self.assertEqual(len(sanitized.active_fraud_signals), 1)

    def test_compound_suspicious_price_and_soft_flag(self) -> None:
        raw = "Dyson Airwrap sealed! Need gone tonight, stock photos only."
        soft = FraudSignal(
            rule_id="ARTIFICIAL_URGENCY",
            severity="SOFT",
            quote="Need gone tonight",
            explanation="Urgency cue.",
        )
        audit = ScamAuditResult(active_fraud_signals=[soft], risk_score=40, risk_tier="MEDIUM")
        bench = RetailBenchmarkResult(
            mcp_status="OK",
            retail_median=599.99,
            price_assessment="SUSPICIOUSLY_LOW",
            best_match_quality="EXACT",
        )
        verdict, trigger, _ = evaluate_guardrails(raw, audit, bench)
        self.assertEqual(verdict, "RUN_BUY_NEW")
        self.assertEqual(trigger, "COMPOUND_SUSPICIOUS_PRICE_AND_SOFT_FLAG")

    def test_suspicious_price_alone_never_blocks(self) -> None:
        raw = "Moving out sale, Breville Bambino Plus pickup in Astoria."
        audit = ScamAuditResult(active_fraud_signals=[], risk_score=10, risk_tier="LOW")
        bench = RetailBenchmarkResult(
            mcp_status="OK",
            retail_median=499.95,
            price_assessment="SUSPICIOUSLY_LOW",
            best_match_quality="EXACT",
        )
        verdict, trigger, _ = evaluate_guardrails(raw, audit, bench)
        self.assertEqual(verdict, "BUY_USED_VERIFY_IN_PERSON")
        self.assertIsNone(trigger)

    def test_overpriced_used_override(self) -> None:
        raw = "SHOKZ OpenRun New in Box $130 firm UES."
        audit = ScamAuditResult(active_fraud_signals=[], risk_score=5, risk_tier="LOW")
        bench = RetailBenchmarkResult(
            mcp_status="OK",
            retail_median=129.95,
            price_assessment="OVERPRICED_VS_NEW",
            best_match_quality="EXACT",
        )
        verdict, trigger, _ = evaluate_guardrails(raw, audit, bench)
        self.assertEqual(verdict, "OVERPRICED_BUY_NEW")
        self.assertEqual(trigger, "OVERPRICED_VS_RETAIL")

    def test_visual_fake_and_title_mismatch_guardrails(self) -> None:
        raw = "AirPods Pro USB-C brand new sealed, Apple Store receipt included."
        va_fake = VisionAuditResult(
            object_present=True,
            matches_title=True,
            photo_origin="AI_GENERATED",
            visual_red_flags=["Smeared receipt typography on crisp paper"],
            visual_verdict="CLEAR_FAKE",
        )
        img_sig = FraudSignal(
            rule_id="FAKE_RECEIPT",
            severity="SOFT",
            source="IMAGE",
            quote="Receipt shows smeared text and misaligned tax total",
            explanation="Likely fabricated Apple receipt.",
        )
        audit = ScamAuditResult(
            active_fraud_signals=[img_sig],
            vision_audit=va_fake,
            risk_score=70,
            risk_tier="MEDIUM",
        )
        bench = RetailBenchmarkResult(mcp_status="OK", retail_median=249.0, price_assessment="FAIR", best_match_quality="EXACT")

        # When images ARE present -> VISUAL_FAKE_OR_MISMATCH blocks
        verdict, trigger, sanitized = evaluate_guardrails(raw, audit, bench, has_images=True)
        self.assertEqual(verdict, "RUN_BUY_NEW")
        self.assertEqual(trigger, "VISUAL_FAKE_OR_MISMATCH")
        self.assertEqual(sanitized.risk_tier, "HIGH")
        self.assertEqual(len(sanitized.active_fraud_signals), 1)

        # When images are NOT present -> IMAGE signal and vision_audit are stripped
        verdict2, trigger2, sanitized2 = evaluate_guardrails(raw, audit, bench, has_images=False)
        self.assertEqual(verdict2, "BUY_USED")
        self.assertIsNone(trigger2)
        self.assertIsNone(sanitized2.vision_audit)
        self.assertEqual(len(sanitized2.active_fraud_signals), 0)

    def test_compound_suspicious_price_and_suspicious_vision(self) -> None:
        raw = "Dyson Airwrap Complete Long, used twice."
        va_susp = VisionAuditResult(
            object_present=True,
            matches_title=True,
            photo_origin="STOCK_OR_PROMO",
            visual_red_flags=["White-background studio render on used listing"],
            visual_verdict="SUSPICIOUS",
        )
        audit = ScamAuditResult(active_fraud_signals=[], vision_audit=va_susp, risk_score=40, risk_tier="MEDIUM")
        bench = RetailBenchmarkResult(
            mcp_status="OK",
            retail_median=599.99,
            price_assessment="SUSPICIOUSLY_LOW",
            best_match_quality="EXACT",
        )
        verdict, trigger, _ = evaluate_guardrails(raw, audit, bench, has_images=True)
        self.assertEqual(verdict, "RUN_BUY_NEW")
        self.assertEqual(trigger, "COMPOUND_SUSPICIOUS_PRICE_AND_SOFT_FLAG")


class TestShopMCPClient(unittest.IsolatedAsyncioTestCase):
    async def test_protocol_headers_sse_parsing_and_ttl_cache(self) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            self.assertEqual(request.headers.get("MCP-Protocol-Version"), "2026-07-28")
            self.assertIn("text/event-stream", request.headers.get("Accept", ""))
            sse_payload = (
                "event: message\n"
                "data: "
                + json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {
                            "structuredContent": {
                                "products": [
                                    {
                                        "id": "gid://shopify/Product/111",
                                        "title": "Breville Bambino Plus Espresso Machine",
                                        "shop": {
                                            "name": "Seattle Coffee Gear",
                                            "domain": "seattlecoffeegear.myshopify.com",
                                        },
                                        "variants": [
                                            {
                                                "id": "gid://shopify/ProductVariant/222",
                                                "price": {"amount": 49995, "currency_code": "USD"},
                                                "availability": {"status": "in_stock"},
                                                "checkout_url": "https://seattlecoffeegear.myshopify.com/cart/c/abc",
                                            }
                                        ],
                                        "media": [{"type": "image", "source": "https://cdn.shopify.com/bambino.jpg"}],
                                    }
                                ]
                            }
                        },
                    }
                )
                + "\n\n"
            )
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                text=sse_payload,
            )

        client = ShopMCPClient(
            endpoint="https://mcp.shop.com/",
            transport=httpx.MockTransport(handler),
        )
        res1 = await client.search_catalog("Breville Bambino Plus")
        self.assertEqual(res1["mcp_status"], "OK")
        self.assertFalse(res1["cached"])
        self.assertEqual(len(res1["products"]), 1)
        self.assertEqual(res1["products"][0]["price"], 499.95)
        self.assertEqual(res1["products"][0]["merchant"], "Seattle Coffee Gear")

        # Repeat normalized query hits 15-min TTL cache
        res2 = await client.search_catalog("  breville   bambino plus ")
        self.assertTrue(res2["cached"])
        self.assertEqual(calls, 1)

    async def test_timeout_returns_unavailable_gracefully(self) -> None:
        async def slow_handler(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(0.5)
            return httpx.Response(200, json={})

        client = ShopMCPClient(
            endpoint="https://mcp.shop.com/",
            timeout_s=0.05,
            transport=httpx.MockTransport(slow_handler),
        )
        res = await client.search_catalog("anything")
        self.assertEqual(res["mcp_status"], "UNAVAILABLE")
        self.assertEqual(res["products"], [])

    async def test_create_checkout_returns_continue_url(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            self.assertEqual(body["params"]["name"], "create_checkout")
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "structuredContent": {
                            "checkout": {
                                "id": "chk_12345",
                                "continue_url": "https://shop.app/checkout/chk_12345",
                            }
                        }
                    },
                },
            )

        client = ShopMCPClient(transport=httpx.MockTransport(handler))
        res = await client.create_checkout(
            shop_domain="shokz.myshopify.com",
            item_id="gid://shopify/ProductVariant/999",
        )
        self.assertEqual(res["status"], "OK")
        self.assertEqual(res["continue_url"], "https://shop.app/checkout/chk_12345")

    def test_price_parsing_minor_and_major_units(self) -> None:
        self.assertEqual(_parse_price_amount({"amount": 12995, "currency_code": "USD"}), 129.95)
        self.assertEqual(_parse_price_amount("129.95"), 129.95)
        self.assertEqual(_parse_price_amount(129.95), 129.95)


class TestMultiAgentPipelineAndAPI(unittest.IsolatedAsyncioTestCase):
    @patch("app.agents.BINARY_VERDICTS", False)  # tests the four-verdict Overpriced path (VERDICT_MODE=standard)
    async def test_full_pipeline_tool_loop_and_guardrail_lock(self) -> None:
        """Tests ListingExtractor -> parallel ScamAuditor + RetailBenchmarker (2-step tool loop) -> Guardrails -> Synthesizer."""
        llm_step = {"bench_turn": 0}

        def gemini_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            sys_text = body["systemInstruction"]["parts"][0]["text"]
            usage = {"promptTokenCount": 120, "candidatesTokenCount": 60, "totalTokenCount": 180}

            if "product listing normalizer" in sys_text:
                out = {
                    "product_name": "SHOKZ OpenRun",
                    "brand": "SHOKZ",
                    "category": "headphones",
                    "condition": "new_sealed",
                    "initial_search_query": "SHOKZ OpenRun headphones",
                }
                return httpx.Response(
                    200,
                    json={
                        "candidates": [{"content": {"role": "model", "parts": [{"text": json.dumps(out)}]}}],
                        "usageMetadata": usage,
                    },
                )

            if "Quote-First Scam & Risk Auditor" in sys_text:
                out = {
                    "active_fraud_signals": [],
                    "missing_info_questions": ["Can you show proof of purchase?"],
                    "risk_score": 8,
                    "risk_tier": "LOW",
                }
                return httpx.Response(
                    200,
                    json={
                        "candidates": [{"content": {"role": "model", "parts": [{"text": json.dumps(out)}]}}],
                        "usageMetadata": usage,
                    },
                )

            if "Retail Benchmarker Agent" in sys_text:
                llm_step["bench_turn"] += 1
                if llm_step["bench_turn"] == 1:
                    # Turn 1: call search_catalog
                    return httpx.Response(
                        200,
                        json={
                            "candidates": [
                                {
                                    "content": {
                                        "role": "model",
                                        "parts": [
                                            {
                                                "functionCall": {
                                                    "name": "search_catalog",
                                                    "args": {"query": "SHOKZ OpenRun headphones"},
                                                }
                                            }
                                        ],
                                    }
                                }
                            ],
                            "usageMetadata": usage,
                        },
                    )
                # Turn 2: return structured RetailBenchmarkResult referencing real MCP product_id
                out = {
                    "mcp_status": "OK",
                    "retail_median": 129.95,
                    "fair_used_min": 75.0,
                    "fair_used_max": 100.0,
                    "price_assessment": "OVERPRICED_VS_NEW",
                    "price_reasoning": "Asking $130 matches live retail $129.95 without warranty.",
                    "best_match_quality": "EXACT",
                    "selected_products": [
                        {"product_id": "gid://shopify/Product/shokz1", "match_quality": "EXACT"}
                    ],
                }
                return httpx.Response(
                    200,
                    json={
                        "candidates": [{"content": {"role": "model", "parts": [{"text": json.dumps(out)}]}}],
                        "usageMetadata": usage,
                    },
                )

            # VerdictSynthesizer
            out = {
                "headline": "Skip This Listing — Buy Brand New for Less",
                "summary": "Live retail is $129.95 with full warranty, cheaper than the $130 used ask.",
                "inspection_questions": ["Verify warranty transferability if still considering."],
                "negotiation_dm": "Should be stripped by Python guardrail!",
            }
            return httpx.Response(
                200,
                json={
                    "candidates": [{"content": {"role": "model", "parts": [{"text": json.dumps(out)}]}}],
                    "usageMetadata": usage,
                },
            )

        def mcp_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "structuredContent": {
                            "products": [
                                {
                                    "id": "gid://shopify/Product/shokz1",
                                    "title": "SHOKZ OpenRun Bone Conduction Headphones",
                                    "shop": {"name": "Shokz Official", "domain": "shokz.myshopify.com"},
                                    "variants": [
                                        {
                                            "id": "gid://shopify/ProductVariant/shokz_v1",
                                            "price": {"amount": 12995, "currency_code": "USD"},
                                            "checkout_url": "https://shokz.myshopify.com/products/openrun",
                                        }
                                    ],
                                }
                            ]
                        }
                    },
                },
            )

        llm = GeminiLLMClient(
            api_key="test-key",
            model="gemini-4-neon",
            transport=httpx.MockTransport(gemini_handler),
        )
        mcp = ShopMCPClient(transport=httpx.MockTransport(mcp_handler))

        verdict = await analyze_listing(
            ListingInput(
                raw_text="SHOKZ OpenRun bone conduction headphones - New in Box, sealed. Firm on price. UES.",
                asking_price=130.0,
            ),
            llm=llm,
            mcp=mcp,
        )
        self.assertEqual(verdict.verdict, "OVERPRICED_BUY_NEW")
        self.assertEqual(verdict.guardrail_triggered, "OVERPRICED_VS_RETAIL")
        self.assertIsNone(verdict.negotiation_dm)
        self.assertEqual(verdict.retail_benchmark.retail_median, 129.95)
        self.assertEqual(verdict.retail_benchmark.products[0].merchant, "Shokz Official")
        self.assertEqual(verdict.token_usage["model"], "gemini-4-neon")
        self.assertGreater(verdict.token_usage["total_tokens"], 0)

    def test_fastapi_endpoints_and_hitl_gate(self) -> None:
        client = TestClient(app)

        # Healthcheck
        h = client.get("/health")
        self.assertEqual(h.status_code, 200)
        self.assertEqual(h.json(), {"status": "ok"})

        # Static UI
        ui = client.get("/")
        self.assertEqual(ui.status_code, 200)
        self.assertIn("Approve &amp; Create Shopify Checkout", ui.text)
        self.assertIn("applyPreset('jeep')", ui.text)
        self.assertIn("photoDropzone", ui.text)
        self.assertIn("visionAuditBox", ui.text)
        self.assertIn("listingUrl", ui.text)
        self.assertIn("clearFormInputs", ui.text)

        # HITL enforcement: user_confirmed=False MUST be rejected with 400
        bad_checkout = client.post(
            "/api/checkout",
            json={
                "product_id": "gid://shopify/Product/1",
                "merchant_domain": "shokz.myshopify.com",
                "user_confirmed": False,
            },
        )
        self.assertEqual(bad_checkout.status_code, 400)

        # HITL approved: calls shop_mcp_client.create_checkout and returns continue_url
        async def fake_create_checkout(shop_domain: str, item_id: str, quantity: int = 1, country: str = "US"):
            return {
                "status": "OK",
                "continue_url": "https://shop.app/checkout/live_test",
                "checkout_id": "chk_live",
            }

        with patch("app.main.shop_mcp_client.create_checkout", side_effect=fake_create_checkout):
            ok_checkout = client.post(
                "/api/checkout",
                json={
                    "product_id": "gid://shopify/Product/1",
                    "variant_id": "gid://shopify/ProductVariant/1",
                    "merchant_domain": "shokz.myshopify.com",
                    "merchant": "Shokz Official",
                    "user_confirmed": True,
                },
            )
            self.assertEqual(ok_checkout.status_code, 200)
            body = ok_checkout.json()
            self.assertEqual(body["status"], "OK")
            self.assertEqual(body["continue_url"], "https://shop.app/checkout/live_test")

    def test_url_scraper_craigslist_and_fb_block(self) -> None:
        cl_html = """
        <html><head><title>Breville Bambino Plus - craigslist</title></head>
        <body>
          <span id="titletextonly">Breville Bambino Plus</span>
          <span class="price">$300</span>
          <a class="thumb" href="https://images.craigslist.org/abc_600x450.jpg"></a>
          <section id="postingbody">QR Code Link to This Post Gently used in Astoria, cash at meetup.</section>
        </body></html>
        """
        cl = parse_listing_html("https://newyork.craigslist.org/que/app/d/breville/12345.html", cl_html)
        self.assertEqual(cl["status"], "OK")
        self.assertEqual(cl["source"], "craigslist")
        self.assertEqual(cl["asking_price"], 300.0)
        self.assertIn("Gently used in Astoria", cl["raw_text"])
        self.assertEqual(cl["images"], ["https://images.craigslist.org/abc_600x450.jpg"])

        fb_wall = "<html><head><title>Log into Facebook</title></head><body>Log in to Facebook to continue.</body></html>"
        fb = parse_listing_html("https://www.facebook.com/marketplace/item/999999/", fb_wall)
        self.assertEqual(fb["status"], "BLOCKED")
        self.assertEqual(fb["source"], "facebook")

        # Never confuse "He paid $1900" in description prose with the asking price
        fb_ring = """
        <html><head>
          <meta property="og:title" content="2.5 carat engagement ring" />
          <meta property="og:description" content="He paid $1900 for it, make me an offer!" />
        </head><body></body></html>
        """
        ring = parse_listing_html("https://www.facebook.com/marketplace/item/123/", fb_ring)
        self.assertEqual(ring["status"], "OK")
        self.assertIsNone(ring["asking_price"])

    async def test_multimodal_inline_data_sent_to_gemini(self) -> None:
        seen_inline_images = {"count": 0}

        def gemini_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            sys_text = body["systemInstruction"]["parts"][0]["text"]
            for part in body["contents"][0]["parts"]:
                if "inlineData" in part:
                    seen_inline_images["count"] += 1
            usage = {"promptTokenCount": 150, "candidatesTokenCount": 70, "totalTokenCount": 220}

            if "product listing normalizer" in sys_text:
                out = {
                    "product_name": "AirPods Pro (2nd Gen USB-C)",
                    "brand": "Apple",
                    "category": "headphones",
                    "condition": "new_sealed",
                    "initial_search_query": "Apple AirPods Pro 2 USB-C",
                    "visual_details": "Box wrapped in loose plastic shrink wrap instead of Apple pull tabs",
                }
            elif "Quote-First Scam & Risk Auditor" in sys_text:
                out = {
                    "active_fraud_signals": [
                        {
                            "rule_id": "FAKE_SHRINK_WRAP",
                            "severity": "HARD",
                            "source": "IMAGE",
                            "quote": "Plastic shrink wrap instead of Apple tearaway pull-tabs",
                            "explanation": "Modern AirPods Pro boxes do not use shrink wrap.",
                        }
                    ],
                    "missing_info_questions": ["Verify serial in Settings > Bluetooth."],
                    "vision_audit": {
                        "object_present": True,
                        "matches_title": True,
                        "photo_origin": "USER_TAKEN",
                        "visual_red_flags": ["Plastic shrink wrap instead of tearaway pull-tabs"],
                        "visual_verdict": "CLEAR_FAKE",
                    },
                    "risk_score": 95,
                    "risk_tier": "HIGH",
                }
            elif "Retail Benchmarker Agent" in sys_text:
                out = {
                    "mcp_status": "NO_MATCH",
                    "retail_median": None,
                    "fair_used_min": None,
                    "fair_used_max": None,
                    "price_assessment": "UNKNOWN",
                    "price_reasoning": "No comps needed for mock.",
                    "best_match_quality": "NONE",
                    "selected_products": [],
                }
            else:
                out = {
                    "headline": "Counterfeit Packaging Detected — Do Not Buy",
                    "summary": "Vision forensics detected plastic shrink-wrap on a supposedly sealed AirPods Pro box.",
                    "inspection_questions": ["Check for Apple tearaway pull tabs."],
                    "negotiation_dm": None,
                }
            return httpx.Response(
                200,
                json={
                    "candidates": [{"content": {"role": "model", "parts": [{"text": json.dumps(out)}]}}],
                    "usageMetadata": usage,
                },
            )

        llm = GeminiLLMClient(
            api_key="test-key",
            model="gemini-4-neon",
            transport=httpx.MockTransport(gemini_handler),
        )
        mcp = ShopMCPClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"products": []}}})))

        # 1x1 transparent PNG base64 data URI
        tiny_png = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        verdict = await analyze_listing(
            ListingInput(
                raw_text="Apple AirPods Pro USB-C brand new sealed, cash only.",
                asking_price=110.0,
                images=[tiny_png],
            ),
            llm=llm,
            mcp=mcp,
        )
        # Both ListingExtractor and ScamAuditor received the inlineData image
        self.assertEqual(seen_inline_images["count"], 2)
        self.assertEqual(verdict.verdict, "RUN_BUY_NEW")
        self.assertEqual(verdict.guardrail_triggered, "HARD_FRAUD_SIGNAL")
        self.assertIsNotNone(verdict.scam_audit.vision_audit)
        self.assertEqual(verdict.scam_audit.vision_audit.visual_verdict, "CLEAR_FAKE")


if __name__ == "__main__":
    unittest.main()
