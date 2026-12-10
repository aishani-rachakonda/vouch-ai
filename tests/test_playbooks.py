"""Scam playbooks: files load, matching filters, and required checks only run on real artifacts."""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import playbook  # noqa: E402
from app.investigator import TOOL_DECLARATIONS, _forced_calls  # noqa: E402
from app.llm_client import GeminiLLMClient, TokenUsageAccumulator  # noqa: E402
from app.schemas import ListingInput, PlaybookMatch  # noqa: E402

TOOLS = {d["name"] for d in TOOL_DECLARATIONS} | {"reverse_image_search"}


def _gemini_json(obj):
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(obj)}]}}],
                                     "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1}})


class TestPlaybookFiles(unittest.TestCase):
    def test_every_playbook_is_complete_and_cites_sources(self) -> None:
        books = playbook.load_playbooks()
        self.assertGreaterEqual(len(books), 10)
        for pid, b in books.items():
            for key in ("name", "one_liner", "applies_when", "stages", "tells", "next_steps", "sources"):
                self.assertIn(key, b, pid)
            self.assertEqual(set(b["stages"]), {"hook", "trust", "pressure", "payment"}, pid)
            self.assertTrue(all(t["weight"] in ("hard", "soft") for t in b["tells"]), pid)
            self.assertTrue(all(c["tool"] in TOOLS for c in b.get("required_checks") or []), pid)
            self.assertTrue(b["sources"] and all(s["url"].startswith("https://") for s in b["sources"]), pid)


class TestMatcher(unittest.TestCase):
    def _run(self, reply):
        llm = GeminiLLMClient(api_key="k", model="m", transport=httpx.MockTransport(lambda r: _gemini_json(reply)))
        listing = ListingInput(raw_text="French bulldog puppy, AKC, ships anywhere", asking_price=600)
        return asyncio.run(playbook.match_playbooks(listing, [], llm, TokenUsageAccumulator()))

    def test_drops_unknown_ids_low_confidence_and_duplicates(self) -> None:
        out = self._run({"matches": [
            {"id": "puppy_scam", "confidence": 0.95, "why": "a puppy for sale"},
            {"id": "puppy_scam", "confidence": 0.9},
            {"id": "made_up_scam", "confidence": 0.99},
            {"id": "rental_scam", "confidence": 0.3},
        ]})
        self.assertEqual([m.id for m in out], ["puppy_scam"])

    def test_zero_matches_is_allowed(self) -> None:
        self.assertEqual(self._run({"matches": []}), [])


class TestRequiredChecks(unittest.TestCase):
    def test_private_seller_with_nothing_to_check_gets_no_forced_calls(self) -> None:
        artifacts = {"urls": ["https://www.facebook.com/marketplace/item/123"], "vins": []}
        self.assertEqual(_forced_calls(["lookup_domain", "web_search", "fetch_page"], artifacts, None), [])

    def test_store_website_gets_domain_and_search_checks(self) -> None:
        artifacts = {"urls": ["https://cheap-golfcarts-now.com/carts/tara"], "vins": []}
        names = [c["name"] for c in _forced_calls(["lookup_domain", "web_search"], artifacts, None)]
        self.assertEqual(names, ["lookup_domain", "web_search"])

    def test_vin_is_decoded_only_when_present_and_required(self) -> None:
        artifacts = {"urls": [], "vins": ["1HGCM82633A004352"]}
        self.assertEqual([c["name"] for c in _forced_calls(["decode_vin"], artifacts, None)], ["decode_vin"])
        self.assertEqual(_forced_calls(["web_search"], artifacts, None), [])

    def test_hints_are_empty_without_matches(self) -> None:
        self.assertEqual(playbook.auditor_hint([]), "")
        self.assertIsNone(playbook.judge_payload([]))
        m = [PlaybookMatch(id="puppy_scam", name="Puppy", confidence=0.9)]
        self.assertIn("checklist", playbook.auditor_hint(m))
        self.assertEqual(playbook.judge_payload(m)[0]["pattern"], "Puppy or pet sale scam")


class TestInvestigatorTimeout(unittest.TestCase):
    """When the time limit hits mid-investigation, the agent still reports what it found."""

    def test_timeout_writes_up_completed_checks(self) -> None:
        import os
        from unittest.mock import patch

        from app.investigator import _forced_results_text, investigate

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            text = json.dumps(body.get("contents", []))
            if "Time is up" in text:  # the write-up request
                return _gemini_json({"entities": [], "findings": [{"entity": "x", "fact": "Domain is 20 days old.",
                                                                   "step": 1, "weight": "RED_FLAG"}],
                                     "complaint_reports": [], "assessment": "SUSPICIOUS",
                                     "summary": "The store's website is only 20 days old."})
            # Otherwise keep asking for more tool calls, so the investigation never finishes on its own.
            return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": [
                {"functionCall": {"name": "lookup_domain", "args": {"domain": "cheap-carts.com"}}}]}}],
                "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1}})

        async def slow_lookup(domain, transport=None):
            await asyncio.sleep(0.15)
            return {"ok": True, "domain": domain, "found": True, "registered": "2026-11-19", "age_days": 20}

        llm = GeminiLLMClient(api_key="k", model="m", transport=httpx.MockTransport(handler))
        listing = ListingInput(raw_text="Golf cart for sale at https://cheap-carts.com/cart", asking_price=3000,
                               listing_url="https://cheap-carts.com/cart")
        with patch.dict(os.environ, {"INVESTIGATOR_TIMEOUT_S": "0.4", "INVESTIGATOR_MAX_TOOL_CALLS": "50"}), \
                patch("app.investigator.tools.lookup_domain", side_effect=slow_lookup):
            inv = asyncio.run(investigate(listing, [], llm, TokenUsageAccumulator()))
        self.assertEqual(inv.status, "TIMEOUT")
        self.assertGreaterEqual(len(inv.steps), 1)
        self.assertEqual(inv.assessment, "SUSPICIOUS")
        self.assertIn("20 days", inv.summary)

        # Required-check results reach the agent in full, not as a one-line summary.
        page = {"ok": True, "final_url": "https://x.com", "http_status": 200, "title": "Shop",
                "text": "About us: family business since 2009. " * 20}
        out = _forced_results_text([{"name": "fetch_page", "args": {"url": "https://x.com"}}], [page])
        self.assertIn("family business since 2009", out)
        self.assertIn("numbered from 2", out)


if __name__ == "__main__":
    unittest.main()
