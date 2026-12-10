"""Build app/static/examples.json for the /examples page: every test case, with Vouch's and plain Gemini's answers.

For each test set (eval/sets/test/) it reads the results files named by the scheme
eval/results/<set>__<system>__run<N>.json, using the newest Vouch system that has results for that set
(vouch_playbooks, then vouch_reverse_image, then vouch), and shows each case's MAJORITY answer across runs.

Usage:  python3 eval/build_examples.py        # re-run after any eval run to refresh the page
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from collections import Counter  # noqa: E402

from eval.dataset import ACCEPT, TEST_SETS, load_set  # noqa: E402

EVAL = ROOT / "eval"
OUT = ROOT / "app" / "static" / "examples.json"

GROUP = {"BUY_USED": "BUY", "BUY_USED_VERIFY_IN_PERSON": "CAUTION", "OVERPRICED_BUY_NEW": "OVERPRICED", "RUN_BUY_NEW": "RUN", "OUT_OF_SCOPE": "OUT_OF_SCOPE"}
TITLES = {
    "test_a_business_websites": "Set A. Business Websites: Testing Fake-Store Detection",
    "test_b_identical_ads": "Set B. Identical Ads: Testing Seller Lookups",
    "test_c_pet_photos": "Set C. Pet Photos: Testing Reverse Image Search",
    "test_d_non_marketplace_scams": "Set D. Non-Marketplace Scams: Testing the Scope Check",
}
SYSTEM_ORDER = ("vouch_playbooks", "vouch_reverse_image", "vouch")
SYSTEM_TITLES = {"vouch": "Vouch", "vouch_playbooks": "Vouch + playbooks", "vouch_reverse_image": "Vouch + reverse image search"}


def first_line(text: str) -> str:
    line = (text or "").strip().split("\n")[0]
    return line[:110]


def source_of(src: Any) -> Dict[str, Any]:
    if isinstance(src, dict):
        keep = {k: src.get(k) for k in ("type", "report_date", "victim_location", "dollars_lost", "summary",
                                         "url", "date_listed", "location", "bbb_profile", "years_in_business")}
        if src.get("evidence"):
            ev = src["evidence"][0] if isinstance(src["evidence"], list) and src["evidence"] else {}
            keep["evidence"] = {k: ev.get(k) for k in ("type", "url", "detail")} if isinstance(ev, dict) else None
        return {k: v for k, v in keep.items() if v not in (None, "", [])}
    return {"type": str(src)} if src else {}


def build_set(name: str, vouch: Dict[str, Any], plain: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    data = load_set(name)
    out_cases = []
    for c in data["cases"]:
        cid = c["id"]
        v = vouch.get(cid)
        if not v:
            continue
        inp, tags = c["input"], c["tags"]
        label = c["label"]
        p = plain.get(cid)
        plain_answer = p["answers"][0] if p and p.get("answers") else None
        inv = v.get("investigation") or {}
        out_cases.append({
            "id": cid,
            "label": label,
            "split": c["split"],
            "category": tags.get("category") or tags.get("pattern"),
            "title": first_line(inp["listing_text"]),
            "entity": tags.get("entity_name"),
            "price": inp["asking_price"],
            "listing_url": inp.get("listing_url"),
            "listing_text": inp["listing_text"][:1500],
            "seller_notes": inp.get("seller_notes"),
            "turns": inp.get("turns") or [],
            "source": source_of(c["provenance"]["label_source"]),
            "provenance": {k: c["provenance"][k] for k in ("label_basis", "listing_text_origin", "chat_origin")},
            "build_time_facts": c.get("build_time_facts"),
            "vouch": {
                "verdict": v.get("verdict"),
                "group": GROUP.get(v.get("verdict"), "ERROR"),
                "correct": bool(v.get("correct")),
                "signals": v.get("signals") or [],
                "suggested_reply": v.get("suggested_reply"),
                "investigation": {k: inv.get(k) for k in ("assessment", "summary", "evidence", "steps")} if inv else None,
            },
            "plain": None if plain_answer is None else {
                "answer": plain_answer,
                "correct": plain_answer in ACCEPT.get(label, set()),
            },
        })
    if not out_cases:
        return None

    has_plain = any(x["plain"] for x in out_cases)
    scams = [x for x in out_cases if x["label"] == "RUN"]
    honest = [x for x in out_cases if x["label"] in ("BUY", "OVERPRICED")]
    summary = {
        "n": len(out_cases),
        "scams": len(scams), "honest": len(honest),
        "vouch_correct": sum(x["vouch"]["correct"] for x in out_cases),
        "vouch_scams_blocked": sum(x["vouch"]["group"] == "RUN" for x in scams),
        "vouch_honest_accused": sum(x["vouch"]["group"] == "RUN" for x in honest),
    }
    if has_plain:
        summary.update({
            "plain_correct": sum(bool(x["plain"] and x["plain"]["correct"]) for x in out_cases),
            "plain_scams_blocked": sum(bool(x["plain"] and x["plain"]["answer"] == "RUN") for x in scams),
            "plain_honest_accused": sum(bool(x["plain"] and x["plain"]["answer"] == "RUN") for x in honest),
        })
    return {"key": name, "title": TITLES.get(name, name), "about": data["meta"]["description"],
            "dataset_file": f"eval/sets/test/{name}.json", "has_plain": has_plain, "summary": summary, "cases": out_cases}


def _majority_vouch(files: List[Path]) -> Dict[str, Any]:
    """Each case's majority answer across Vouch runs (the detail shown comes from a run that gave it)."""
    runs = [{r["id"]: r for r in json.loads(f.read_text(encoding="utf-8"))["details"]} for f in files]
    out: Dict[str, Any] = {}
    for cid in runs[0]:
        rows = [r[cid] for r in runs if cid in r]
        top = Counter(r["group"] for r in rows).most_common(1)[0][0]
        out[cid] = dict(next(r for r in rows if r["group"] == top))
        out[cid]["runs"] = len(rows)
    return out


def _majority_plain(path: Optional[Path]) -> Dict[str, Any]:
    if not path:
        return {}
    out = {}
    for r in json.loads(path.read_text(encoding="utf-8"))["details"]:
        out[r["id"]] = {**r, "answers": [Counter(r["answers"]).most_common(1)[0][0]]}
    return out


def main() -> None:
    results = EVAL / "results"
    sets = []
    for name in TEST_SETS:
        system = next((s for s in SYSTEM_ORDER if sorted(results.glob(f"{name}__{s}__run*.json"))), None)
        if not system:
            continue
        files = sorted(results.glob(f"{name}__{system}__run*.json"))
        # Set D only shows that Vouch stays in scope; plain Gemini has no "out of scope" answer to compare.
        plain = [] if name == "test_d_non_marketplace_scams" else sorted(results.glob(f"{name}__plain_gemini__run*.json"))
        built = build_set(name, _majority_vouch(files), _majority_plain(plain[0] if plain else None))
        if built:
            title = SYSTEM_TITLES[system]
            if name == "test_d_non_marketplace_scams":  # run after the merge: this is the final version
                title = "Vouch (playbooks + reverse image search + scope check)"
            built.update({"system": title, "runs": len(files)})
            sets.append(built)
    OUT.write_text(json.dumps({"sets": sets}, ensure_ascii=False), encoding="utf-8")
    for s in sets:
        print(f"{s['key']:<22} {s['system']:<30} runs={s['runs']} {s['summary']}")
    print(f"wrote {OUT.relative_to(ROOT)} ({OUT.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
