"""Offline tests for the investigator agent: tools, URL safety, evidence rules, and the gate."""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import tools  # noqa: E402
from app.guardrails import evaluate_thread_guardrails  # noqa: E402
from app.investigator import derive_evidence, derive_facts, investigate  # noqa: E402
from app.llm_client import GeminiLLMClient, TokenUsageAccumulator  # noqa: E402
from app.netguard import UnsafeURL, assert_public_url  # noqa: E402
from app.schemas import (  # noqa: E402
    ChatTurn, FraudSignal, Investigation, InvestigationStep, ListingInput, RetailBenchmarkResult, ScamAuditResult,
)

FAIR = RetailBenchmarkResult(mcp_status="OK", retail_median=9000, fair_used_min=5000, fair_used_max=7000,
                             price_assessment="FAIR", best_match_quality="CLOSE")
EMPTY = ScamAuditResult(active_fraud_signals=[], risk_score=5, risk_tier="LOW")


class TestHelpers(unittest.TestCase):
    def test_registrable_domain_and_url_finding(self) -> None:
        self.assertEqual(tools.registrable_domain("https://www.shop.example.co.uk/a/b"), "example.co.uk")
        self.assertEqual(tools.registrable_domain("trailers.example.com"), "example.com")
        self.assertIsNone(tools.registrable_domain("photo.jpg"))
        found = tools.find_urls("Order at example-store.com/item/1 or email me at a@mail.com")
        self.assertEqual(found, ["example-store.com/item/1"])

    def test_vin_finding_requires_letters_and_digits(self) -> None:
        self.assertEqual(tools.find_vins("VIN 1HGCM82633A004352."), ["1HGCM82633A004352"])
        self.assertEqual(tools.find_vins("ref 12345678901234567"), [])

    def test_private_and_odd_urls_are_refused(self) -> None:
        async def check(u):
            await assert_public_url(u)
        for bad in ("http://127.0.0.1/", "http://169.254.169.254/x", "file:///etc/passwd", "https://example.com:8443/"):
            with self.assertRaises(UnsafeURL, msg=bad):
                asyncio.run(check(bad))


class TestTools(unittest.IsolatedAsyncioTestCase):
    async def test_lookup_domain_parses_rdap(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            self.assertIn("/domain/example-store.com", str(req.url))
            return httpx.Response(200, json={
                "events": [{"eventAction": "registration", "eventDate": "2026-11-01T00:00:00Z"}],
                "status": ["client hold"],
                "entities": [{"roles": ["registrar"], "vcardArray": ["vcard", [["fn", {}, "text", "Some Registrar"]]]}],
            })
        r = await tools.lookup_domain("https://www.example-store.com/x", transport=httpx.MockTransport(handler))
        self.assertTrue(r["found"])
        self.assertEqual(r["registered"], "2026-11-01")
        self.assertEqual(r["registrar"], "Some Registrar")
        self.assertIsInstance(r["age_days"], int)

    async def test_lookup_domain_404_is_not_an_error(self) -> None:
        r = await tools.lookup_domain("gone.example", transport=httpx.MockTransport(lambda q: httpx.Response(404)))
        self.assertTrue(r["ok"])
        self.assertFalse(r["found"])

    async def test_web_risk_flag(self) -> None:
        with patch.dict("os.environ", {"WEB_RISK_API_KEY": "k"}):
            r = await tools.check_url_reputation(
                "bad.example/login",
                transport=httpx.MockTransport(lambda q: httpx.Response(200, json={"threat": {"threatTypes": ["SOCIAL_ENGINEERING"]}})))
        self.assertTrue(r["flagged"])


def _inv(steps, report, raw, artifacts=None):
    inv = Investigation(steps=steps, artifacts=artifacts or {"urls": [], "vins": []},
                        entities=report.get("entities", []), findings=report.get("findings", []))
    inv.facts = derive_facts(raw, report, steps)
    inv.evidence_signals, inv.established = derive_evidence(inv)
    return inv


class TestEvidenceRules(unittest.TestCase):
    def test_young_seller_site_is_hard_old_one_is_established(self) -> None:
        raw = [
            {"tool": "lookup_domain", "args": {}, "result": {"ok": True, "found": True, "domain": "newdealer.example", "registered": "2026-10-01", "age_days": 60}},
            {"tool": "lookup_domain", "args": {}, "result": {"ok": True, "found": True, "domain": "olddealer.example", "registered": "2005-01-01", "age_days": 7000}},
        ]
        report = {"entities": [{"name": "New Dealer", "website": "newdealer.example"}, {"name": "Old Dealer", "website": "olddealer.example"}]}
        inv = _inv([], report, raw)
        hard = [s for s in inv.evidence_signals if s.severity == "HARD"]
        self.assertEqual([s.rule_id for s in hard], ["E2_NEW_WEBSITE"])
        self.assertIn("newdealer.example", hard[0].quote)
        self.assertIn("olddealer.example", inv.established)
        self.assertIn("old dealer", inv.established)

    def test_platform_domains_never_count(self) -> None:
        raw = [{"tool": "lookup_domain", "args": {}, "result": {"ok": True, "found": True, "domain": "craigslist.org", "age_days": 10}}]
        inv = _inv([], {"entities": []}, raw, artifacts={"urls": ["https://craigslist.org/x"], "vins": []})
        self.assertEqual(inv.evidence_signals, [])

    def test_complaints_must_cite_a_real_search_source(self) -> None:
        steps = [InvestigationStep(n=1, tool="web_search", sources=[{"title": "warnings.example", "url": "u"}, {"title": "reviews.example", "url": "v"}])]
        report = {"complaint_reports": [
            {"entity": "X Logistics", "source_title": "warnings.example", "step": 1},
            {"entity": "X Logistics", "source_title": "reviews.example", "step": 1},
            {"entity": "X Logistics", "source_title": "made-up.example", "step": 1},
        ]}
        inv = _inv(steps, report, [])
        self.assertEqual(len(inv.facts["complaints_verified"]), 2)
        self.assertEqual(len(inv.facts["complaints_unverified"]), 1)
        e3 = [s for s in inv.evidence_signals if s.rule_id == "E3_COMPLAINTS_FOUND"][0]
        self.assertEqual(e3.severity, "HARD")

    def test_single_complaint_source_is_only_soft(self) -> None:
        steps = [InvestigationStep(n=1, tool="web_search", sources=[{"title": "warnings.example", "url": "u"}])]
        inv = _inv(steps, {"complaint_reports": [{"entity": "Y", "source_title": "warnings.example", "step": 1}]}, [])
        self.assertEqual([s.severity for s in inv.evidence_signals], ["SOFT"])

    def test_flagged_url_is_hard(self) -> None:
        raw = [{"tool": "check_url_reputation", "args": {}, "result": {"ok": True, "flagged": True, "url": "http://bad.example", "threat_types": ["SOCIAL_ENGINEERING"]}}]
        inv = _inv([], {}, raw)
        self.assertEqual(inv.evidence_signals[0].rule_id, "E1_FLAGGED_URL")


class TestEvidenceRulesV2(unittest.TestCase):
    def _domain(self, name, age):
        return {"tool": "lookup_domain", "args": {}, "result": {"ok": True, "found": True, "domain": name, "registered": "x", "age_days": age}}

    def test_one_to_three_year_old_site_is_soft(self) -> None:
        inv = _inv([], {"entities": [{"name": "S", "website": "s.example"}]}, [self._domain("s.example", 700)])
        self.assertEqual([(e.rule_id, e.severity) for e in inv.evidence_signals], [("E2B_RECENT_WEBSITE", "SOFT")])

    def test_missing_registration_record_is_soft(self) -> None:
        raw = [{"tool": "lookup_domain", "args": {}, "result": {"ok": True, "found": False, "domain": "s.example"}}]
        inv = _inv([], {"entities": [{"name": "S", "website": "s.example"}]}, raw)
        self.assertEqual([(e.rule_id, e.severity) for e in inv.evidence_signals], [("E5_NO_REGISTRATION_RECORD", "SOFT")])

    def test_fraud_reports_about_old_business_only_warn(self) -> None:
        steps = [InvestigationStep(n=1, tool="web_search", sources=[{"title": "a.example", "url": "u"}, {"title": "b.example", "url": "v"}])]
        report = {"entities": [{"name": "Old Co", "website": "old.example"}],
                  "complaint_reports": [{"entity": "Old Co", "source_title": "a.example", "step": 1},
                                        {"entity": "Old Co", "source_title": "b.example", "step": 1}]}
        inv = _inv(steps, report, [self._domain("old.example", 6000)])
        self.assertEqual([e.severity for e in inv.evidence_signals], ["SOFT"])

    def test_agent_fraud_conclusion_needs_a_concrete_fact(self) -> None:
        bare = Investigation(assessment="LIKELY_FRAUD", artifacts={"urls": [], "vins": []})
        bare.facts = derive_facts([], {}, [])
        bare.evidence_signals, _ = derive_evidence(bare)
        self.assertEqual(bare.evidence_signals, [])
        backed = Investigation(assessment="LIKELY_FRAUD", artifacts={"urls": [], "vins": []},
                               entities=[{"name": "S", "website": "s.example"}])
        backed.facts = derive_facts([self._domain("s.example", 700)], {"entities": backed.entities}, [])
        backed.evidence_signals, _ = derive_evidence(backed)
        self.assertIn("E6_INVESTIGATION_CONCLUDED_FRAUD", [e.rule_id for e in backed.evidence_signals])

    def test_agent_fraud_conclusion_never_blocks_old_seller_site(self) -> None:
        inv = Investigation(assessment="LIKELY_FRAUD", artifacts={"urls": ["old.example/item"], "vins": []},
                            findings=[{"fact": "odd", "weight": "RED_FLAG"}])
        inv.facts = derive_facts([self._domain("old.example", 6000)], {}, [])
        inv.evidence_signals, _ = derive_evidence(inv)
        self.assertNotIn("HARD", [e.severity for e in inv.evidence_signals])


class TestGateV2(unittest.TestCase):
    def test_listing_text_flag_softened_on_established_own_site(self) -> None:
        sig = FraudSignal(rule_id="H1_ADVANCE_PAYMENT", severity="HARD", source="TEXT",
                          quote="$306 DOWN ON RTO CONTRACT", explanation="x", verification="PRESENT")
        audit = ScamAuditResult(active_fraud_signals=[sig], risk_score=80, risk_tier="HIGH")
        text = "Car hauler ($306 DOWN ON RTO CONTRACT)"
        self.assertEqual(evaluate_thread_guardrails(audit, FAIR, raw_text=text).verdict, "RUN_BUY_NEW")
        gate = evaluate_thread_guardrails(audit, FAIR, raw_text=text, established=["dealer.example"], listing_domain="dealer.example")
        self.assertEqual(gate.verdict, "BUY_USED_VERIFY_IN_PERSON")

    def test_new_item_from_business_site_is_not_overpriced(self) -> None:
        over = RetailBenchmarkResult(mcp_status="OK", retail_median=100, price_assessment="OVERPRICED_VS_NEW", best_match_quality="EXACT")
        self.assertEqual(evaluate_thread_guardrails(EMPTY, over, raw_text="x").verdict, "OVERPRICED_BUY_NEW")
        self.assertEqual(evaluate_thread_guardrails(EMPTY, over, raw_text="x", item_is_new=True).verdict, "BUY_USED")


class TestGateWithEvidence(unittest.TestCase):
    def test_hard_evidence_blocks_a_clean_listing(self) -> None:
        ev = FraudSignal(rule_id="E2_NEW_WEBSITE", severity="HARD", source="EVIDENCE",
                         quote="newdealer.example was registered 60 days ago", explanation="x")
        gate = evaluate_thread_guardrails(EMPTY, FAIR, raw_text="Cargo trailer for sale", evidence_signals=[ev])
        self.assertEqual(gate.verdict, "RUN_BUY_NEW")
        self.assertEqual(gate.trigger, "HARD_EVIDENCE_FROM_INVESTIGATION")

    def test_established_shipper_softens_third_party_flag(self) -> None:
        turns = [ChatTurn(speaker="seller", text="I'll ship it with Acme Freight (acmefreight.example). They'll send tracking.")]
        sig = FraudSignal(rule_id="H3_THIRD_PARTY_CUSTODY", severity="HARD", source="CHAT", turn_index=0,
                          quote="I'll ship it with Acme Freight (acmefreight.example)", explanation="x", verification="PRESENT")
        conv = ScamAuditResult(active_fraud_signals=[sig], risk_score=80, risk_tier="HIGH")
        blocked = evaluate_thread_guardrails(EMPTY, FAIR, raw_text="Mower", conversation_audit=conv, turns=turns)
        self.assertEqual(blocked.verdict, "RUN_BUY_NEW")
        softened = evaluate_thread_guardrails(EMPTY, FAIR, raw_text="Mower", conversation_audit=conv, turns=turns,
                                              established=["acmefreight.example"])
        self.assertEqual(softened.verdict, "BUY_USED_VERIFY_IN_PERSON")

    def test_established_does_not_soften_other_hard_flags(self) -> None:
        turns = [ChatTurn(speaker="seller", text="Send a $200 deposit first, then Acme Freight ships it.")]
        sig = FraudSignal(rule_id="H1_ADVANCE_PAYMENT", severity="HARD", source="CHAT", turn_index=0,
                          quote="Send a $200 deposit first", explanation="x", verification="PRESENT")
        conv = ScamAuditResult(active_fraud_signals=[sig], risk_score=80, risk_tier="HIGH")
        gate = evaluate_thread_guardrails(EMPTY, FAIR, raw_text="Mower", conversation_audit=conv, turns=turns,
                                          established=["acme freight"])
        self.assertEqual(gate.verdict, "RUN_BUY_NEW")


class TestInvestigatorLoop(unittest.IsolatedAsyncioTestCase):
    async def test_agent_calls_tools_then_reports(self) -> None:
        turn = {"n": 0}

        def gemini(req: httpx.Request) -> httpx.Response:
            body = json.loads(req.content)
            turn["n"] += 1
            if turn["n"] == 1:
                parts = [{"functionCall": {"name": "lookup_domain", "args": {"domain": "newdealer.example"}}}]
            else:
                parts = [{"text": json.dumps({
                    "entities": [{"name": "New Dealer", "kind": "seller_business", "website": "newdealer.example"}],
                    "findings": [{"entity": "New Dealer", "fact": "Site registered 60 days ago", "step": 1, "weight": "RED_FLAG"}],
                    "complaint_reports": [], "assessment": "SUSPICIOUS", "summary": "Brand-new website."})}]
            return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": parts}}],
                                             "usageMetadata": {"totalTokenCount": 10}})

        async def fake_lookup(domain, transport=None):
            return {"ok": True, "found": True, "domain": "newdealer.example", "registered": "2026-10-01", "age_days": 60}

        llm = GeminiLLMClient(api_key="k", transport=httpx.MockTransport(gemini))
        listing = ListingInput(raw_text="Cargo trailer, see newdealer.example", asking_price=5200)
        with patch("app.investigator.tools.lookup_domain", side_effect=fake_lookup):
            inv = await investigate(listing, [], llm, TokenUsageAccumulator())
        self.assertEqual([s.tool for s in inv.steps], ["lookup_domain"])
        self.assertEqual(inv.assessment, "SUSPICIOUS")
        self.assertEqual(inv.evidence_signals[0].rule_id, "E2_NEW_WEBSITE")
        self.assertEqual(inv.artifacts["urls"], ["newdealer.example"])


if __name__ == "__main__":
    unittest.main()
