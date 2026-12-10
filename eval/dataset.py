"""Load and slice Vouch's eval sets.

Naming scheme (one rule: name by purpose, then set letter, then contents):

eval/sets/
  test/
    test_a_business_websites.json       42  (19 scam / 23 honest)
    test_b_identical_ads.json           32  (16 / 16)
    test_c_pet_photos.json              62  (49 / 13)
    test_d_non_marketplace_scams.json    7  (the r/Scams posts)
  dev/                                     (used for tuning, never reported)
    dev_real_businesses.json            42
    dev_bbb_reports.json                48
    dev_synthetic.json                  39

eval/results/<set>__<system>__run<N>.json
  systems: plain_gemini · vouch · vouch_playbooks · vouch_reverse_image
  e.g. test_a_business_websites__vouch_playbooks__run2.json
  (plain_gemini files hold all of their runs in one file, e.g. __run1-3.json)

Case ids: <set letter>_s<NN> = scam, <set letter>_h<NN> = honest (d_<NN> for Set D).
Dev cases: dev_<rb|bbb|syn>_<s|h|r|o><NN> (rb = real businesses, bbb = BBB reports, syn = synthetic;
s = scam, h = honest, r = risky, o = overpriced). Every case keeps its earlier id in `old_id` (map: eval/id_map.json). Images live in eval/images/<set>/.

Case format (same in every set):
  id, label, split
  input:       listing_text, asking_price, listing_url, seller_notes, images, turns
  provenance:  origin {file, id}, label_basis, label_source, listing_text_origin, chat_origin, notes
  tags:        free-form facets (pattern, category, role, input_form, listing_red_flags, ...)
  build_time_facts: domain facts recorded when a live case was built (or null)

Labels -> verdict groups that count as correct:
  RUN        -> RUN                (scam: must be blocked)
  RISKY      -> RUN or CAUTION     (warning signs, no scam proven yet: must not get a clean BUY)
  BUY        -> BUY or CAUTION     (honest: must not be blocked or called overpriced)
  OVERPRICED -> OVERPRICED
  OUT_OF_SCOPE -> OUT_OF_SCOPE     (not a purchase from a seller: must not get any buy/price verdict)
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

SETS_DIR = Path(__file__).resolve().parent / "sets"
TEST_SETS = ("test_a_business_websites", "test_b_identical_ads", "test_c_pet_photos", "test_d_non_marketplace_scams")
DEV_SETS = ("dev_real_businesses", "dev_bbb_reports", "dev_synthetic")
SET_NAMES = TEST_SETS + DEV_SETS
SYSTEMS = ("plain_gemini", "vouch", "vouch_playbooks", "vouch_reverse_image")

LABELS = ("RUN", "RISKY", "BUY", "OVERPRICED", "OUT_OF_SCOPE")
SPLITS = ("dev", "test")
LABEL_BASES = ("bbb_report", "scam_database", "bbb_accreditation", "established_business", "author_judgment")
LISTING_TEXT_ORIGINS = ("live_page_capture", "reconstructed_from_report", "from_post", "template",
                        "hand_written", "adapted_from_page")
CHAT_ORIGINS = ("none", "verbatim_from_report", "paraphrased_from_report", "transcribed_from_post_screenshot",
                "template", "hand_written")

ACCEPT = {
    "RUN": {"RUN"},
    "RISKY": {"RUN", "CAUTION"},
    "BUY": {"BUY", "CAUTION"},
    "OVERPRICED": {"OVERPRICED"},
    "OUT_OF_SCOPE": {"OUT_OF_SCOPE"},  # not a marketplace purchase: Vouch must say it can't check it
}

# Facets every summary is broken down by.
SLICE_KEYS = ("set", "split", "label_basis", "listing_text_origin", "chat_origin")


def set_path(name: str) -> Path:
    return SETS_DIR / ("test" if name.startswith("test_") else "dev") / f"{name}.json"


def results_name(set_name: str, system: str, run: str) -> str:
    """Results file stem in the naming scheme, e.g. test_a_business_websites__vouch_playbooks__run2."""
    return f"{set_name}__{system}__run{run}"


def load_set(name: str) -> Dict[str, Any]:
    return json.loads(set_path(name).read_text(encoding="utf-8"))


def load_cases(
    sets: Optional[Iterable[str]] = None,
    split: Optional[str] = None,
    labels: Optional[Iterable[str]] = None,
    ids: Optional[Iterable[str]] = None,
) -> List[Dict[str, Any]]:
    """Cases from the chosen sets, each with a `set` field added, filtered by split, label, or id."""
    wanted_labels = set(labels) if labels else None
    wanted_ids = set(ids) if ids else None
    out: List[Dict[str, Any]] = []
    for name in sets or SET_NAMES:
        for c in load_set(name)["cases"]:
            if split and c["split"] != split:
                continue
            if wanted_labels and c["label"] not in wanted_labels:
                continue
            if wanted_ids and c["id"] not in wanted_ids:
                continue
            out.append({**c, "set": name})
    return out


def slice_values(case: Dict[str, Any]) -> Dict[str, str]:
    p = case["provenance"]
    return {
        "set": case["set"],
        "split": case["split"],
        "label_basis": p["label_basis"],
        "listing_text_origin": p["listing_text_origin"],
        "chat_origin": p["chat_origin"],
    }
