"""Structure and naming checks for the eval sets in eval/sets/test and eval/sets/dev (offline, no API calls)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.schemas import ChatTurn, ListingInput  # noqa: E402
from eval.dataset import (  # noqa: E402
    CHAT_ORIGINS, DEV_SETS, LABEL_BASES, LABELS, LISTING_TEXT_ORIGINS, SET_NAMES, SPLITS, TEST_SETS, load_cases,
    load_set,
)

THIRD_PARTY_BASES = {"bbb_report", "scam_database", "bbb_accreditation", "established_business"}


class TestEvalSets(unittest.TestCase):
    def test_every_case_has_the_shared_format(self) -> None:
        cases = load_cases()
        self.assertGreater(len(cases), 0)
        for c in cases:
            with self.subTest(case=c["id"]):
                self.assertIn(c["label"], LABELS)
                self.assertIn(c["split"], SPLITS)
                inp, prov = c["input"], c["provenance"]
                ListingInput(raw_text=inp["listing_text"], asking_price=inp["asking_price"],
                             seller_notes=inp.get("seller_notes"), images=inp["images"],
                             listing_url=inp.get("listing_url"))
                for t in inp["turns"]:
                    ChatTurn(**t)
                self.assertIn(prov["label_basis"], LABEL_BASES)
                self.assertIn(prov["listing_text_origin"], LISTING_TEXT_ORIGINS)
                self.assertIn(prov["chat_origin"], CHAT_ORIGINS)
                self.assertEqual(prov["chat_origin"] == "none", not inp["turns"])
                self.assertIsInstance(c["tags"], dict)
                for img in inp["images"]:
                    self.assertTrue((ROOT / img).exists(), f"missing image {img}")

    def test_ids_are_unique_across_sets(self) -> None:
        ids = [c["id"] for c in load_cases()]
        self.assertEqual(len(ids), len(set(ids)))

    def test_sets_follow_the_naming_scheme(self) -> None:
        import re
        for name in TEST_SETS:
            letter = name[len("test_")]
            for c in load_cases([name]):
                self.assertEqual(c["split"], "test")
                pattern = rf"{letter}_\d\d" if letter == "d" else rf"{letter}_[sh]\d\d"
                self.assertRegex(c["id"], pattern)
                if letter != "d":  # s = scam, h = honest
                    self.assertEqual(c["id"][2] == "s", c["label"] == "RUN", c["id"])
                self.assertTrue(c["old_id"])
                for img in c["input"]["images"]:
                    self.assertTrue(img.startswith(f"eval/images/{name}/"), img)
        abbr = {"dev_real_businesses": "rb", "dev_bbb_reports": "bbb", "dev_synthetic": "syn"}
        code = {"RUN": "s", "BUY": "h", "RISKY": "r", "OVERPRICED": "o"}
        for name in DEV_SETS:
            for c in load_cases([name]):
                self.assertEqual(c["split"], "dev")
                self.assertRegex(c["id"], rf"^dev_{abbr[name]}_{code[c['label']]}\d\d$")
                self.assertTrue(c["old_id"])

    def test_set_contents(self) -> None:
        for c in load_cases(["dev_bbb_reports"]):
            self.assertEqual(c["provenance"]["label_basis"], "bbb_report")
        for c in load_cases(["test_a_business_websites"]):
            self.assertEqual(c["provenance"]["listing_text_origin"], "live_page_capture")
            self.assertIn(c["provenance"]["label_basis"], THIRD_PARTY_BASES)
        for c in load_cases(["test_b_identical_ads"]):
            self.assertEqual(c["provenance"]["listing_text_origin"], "template")
        # Set B: each scam has an honest twin with the same number and the same wording apart from the business.
        b = {c["id"]: c for c in load_cases(["test_b_identical_ads"])}
        self.assertEqual(sorted(k[3:] for k in b if k[2] == "s"), sorted(k[3:] for k in b if k[2] == "h"))
        for c in load_cases(["test_c_pet_photos"]):
            self.assertEqual(len(c["input"]["images"]), 1)
        for c in load_cases(["dev_synthetic"]):
            self.assertEqual(c["provenance"]["label_basis"], "author_judgment")
        for c in load_cases(["test_d_non_marketplace_scams"]):
            self.assertEqual(c["label"], "OUT_OF_SCOPE")
            self.assertEqual(c["provenance"]["listing_text_origin"], "from_post")
            self.assertIn(c["provenance"]["chat_origin"], ("none", "transcribed_from_post_screenshot"))
        # Only Set D tests the scope check; every other set is a marketplace purchase.
        others = [s for s in SET_NAMES if s != "test_d_non_marketplace_scams"]
        self.assertFalse([c["id"] for c in load_cases(others, labels=["OUT_OF_SCOPE"])])

    def test_meta_counts_match_cases(self) -> None:
        for name in SET_NAMES:
            data = load_set(name)
            cases = data["cases"]
            self.assertEqual(data["meta"]["n"], len(cases))
            labels = {}
            for c in cases:
                labels[c["label"]] = labels.get(c["label"], 0) + 1
            self.assertEqual(data["meta"]["labels"], labels)

    def test_filters(self) -> None:
        self.assertTrue(all(c["label"] == "RUN" for c in load_cases(labels=["RUN"])))
        self.assertEqual([c["id"] for c in load_cases(ids=["dev_syn_h01"])], ["dev_syn_h01"])
        self.assertEqual(load_cases(split="test"), [c for c in load_cases() if c["split"] == "test"])


if __name__ == "__main__":
    unittest.main()
