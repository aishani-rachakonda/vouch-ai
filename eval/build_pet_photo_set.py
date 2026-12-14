"""Build the pet-photo set: pet ads where the photo is the only real evidence.

This built the original pet_photos.json (ids ppNN, images in eval/images/pet_photos/). That set is frozen and now
lives at eval/sets/test/test_c_pet_photos.json with renamed ids (each case keeps its earlier id in `old_id`); a rebuild is written to
eval/sources/pet_photos_rebuild.json so it never overwrites the test set.

Source: eval/sources/test_c_pet_photos_sources.json (made 2026-12-09 from pages captured that day).
  Scams:  breeder sites on PetScams.com's Puppy Scammer List, still online when captured.
          - photo_caught (34): a reverse image search found the ad's photo on a stock site, another seller's
            site, or several sellers' sites (judged before this set was built).
          - photo_not_caught (15): picked at random (seed 7) from the scams where it found nothing usable.
  Honest: breeders whose website is at least 5 years old and not on any scam list (13).

Each case is ONE animal written as a clean marketplace post (seller name, animal, a few well-written
sentences, one photo: for photo_caught scams the photo the search found elsewhere, otherwise the first), with the obvious tells removed for scams and honest sellers alike: no
shipping or payment talk, no urgency, no template text, no website link, and the price set to a typical
reputable-breeder price for the breed. What's left to tell them apart is the photos.

Usage (from the repo root):  python3 eval/build_pet_photo_set.py
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "eval" / "sources" / "test_c_pet_photos_sources.json"
OUT = ROOT / "eval" / "sources" / "pet_photos_rebuild.json"
OBSERVED = "2026-12-09"


def ad_text(ad: dict) -> str:
    head = ad.get("title") or f"{ad.get('breed')} - {ad.get('animal_name')}"
    facts = [f"Breed: {ad.get('breed')}"]
    for k, label in (("sex", "Sex"), ("age", "Age"), ("location", "Location")):
        if ad.get(k):
            facts.append(f"{label}: {ad[k]}")
    return f"{head}\nPosted by {ad.get('seller_name')}\n{' | '.join(facts)}\n\n{ad.get('ad_text')}"


def main() -> None:
    src = json.loads(SRC.read_text(encoding="utf-8"))
    cases = []
    for i, x in enumerate(src, 1):
        ad = x["ad"]
        scam = x["label"] == "RUN"
        cases.append({
            "id": f"pp{i:02d}",
            "label": x["label"],
            "split": "test",
            "input": {
                "listing_text": ad_text(ad),
                "asking_price": float(ad.get("typical_price") or 0),
                "listing_url": None,
                "seller_notes": None,
                "images": [p["eval_file"] for p in x["photos"] if p.get("eval_file")],
                "turns": [],
            },
            "provenance": {
                "origin": {"file": "test_c_pet_photos_sources.json", "id": x["domain"]},
                "label_basis": "scam_database" if scam else "established_business",
                "label_source": ({"type": "PetScams.com Puppy Scammer List", "url": x["report"], "site": x["domain"]}
                                 if scam else {"type": "breeder website 5+ years old, not on scam lists", "site": x["domain"]}),
                "listing_text_origin": "adapted_from_page",
                "chat_origin": "none",
                "notes": [f"Captured from {x['source_url']} on {OBSERVED}; rewritten as one clean ad, price set to a "
                          f"typical breeder price (page showed {x.get('original_price')})."],
            },
            "tags": {"group": x["group"], "species": ad.get("species"), "breed": ad.get("breed"),
                     "entity_name": ad.get("seller_name"), "input_form": "marketplace_post",
                     "photo_judgment": (x.get("photo_judgment") or {}).get("photo_verdict")},
            "build_time_facts": None,
        })
    meta = {"name": "pet_photos",
            "description": "Pet ads with the obvious scam tells removed, so the listing photo is the evidence. Scams from "
                           "PetScams.com's list (34 whose photo a reverse image search catches, 15 it doesn't); honest "
                           "breeders with 5+ year old websites.",
            "n": len(cases), "labels": dict(Counter(c["label"] for c in cases)),
            "groups": dict(Counter(c["tags"]["group"] for c in cases)), "splits": {"test": len(cases)}, "built": OBSERVED}
    OUT.write_text(json.dumps({"meta": meta, "cases": cases}, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"wrote {OUT.relative_to(ROOT)}: {meta}")


if __name__ == "__main__":
    main()
