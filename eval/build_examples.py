"""Build app/static/examples.json for the /examples page: the Set B examples (identical ads), with
Vouch's and plain Gemini's answers (Run or Looks Legit) and the investigator's findings.

Reads eval/results/test_b_identical_ads__vouch__run1.json (with the cases that crashed in that run taken
from its __run1_rerun<M>.json files) and test_b_identical_ads__plain_gemini__run1-3.json (majority answer).

Usage:  python3 eval/build_examples.py        # re-run after a new Set B run to refresh the page
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from collections import Counter  # noqa: E402

from eval.dataset import ACCEPT, load_set  # noqa: E402

EVAL = ROOT / "eval"
OUT = ROOT / "app" / "static" / "examples.json"

GROUP = {"BUY_USED": "BUY", "RUN_BUY_NEW": "RUN", "OUT_OF_SCOPE": "OUT_OF_SCOPE"}
SET = "test_b_identical_ads"
ABOUT = ("Each example is a short ad and a two-message chat in which the seller names a real business (trailers, "
         "vehicles, freight, parcel delivery, live animals). The scam and honest examples use the same wording; only "
         "the business differs. Scams: the business was named in a BBB Scam Tracker victim report. Honest: a "
         "BBB-accredited business.")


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
    honest = [x for x in out_cases if x["label"] == "BUY"]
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
    return {"key": "examples", "title": "Some Examples", "about": ABOUT,
            "dataset_file": None, "has_plain": has_plain, "summary": summary, "cases": out_cases}


def _vouch_answers(run: Path) -> Dict[str, Any]:
    """Each case's answer from the Vouch run, with crashed cases taken from that run's rerun files."""
    out = {r["id"]: r for r in json.loads(run.read_text(encoding="utf-8"))["details"]}
    for rerun in sorted(run.parent.glob(f"{run.stem}_rerun*.json")):
        for r in json.loads(rerun.read_text(encoding="utf-8"))["details"]:
            if str(out.get(r["id"], {}).get("verdict", "")).startswith("ERROR"):
                out[r["id"]] = r
    return out


def _majority_plain(path: Path) -> Dict[str, Any]:
    out = {}
    for r in json.loads(path.read_text(encoding="utf-8"))["details"]:
        out[r["id"]] = {**r, "answers": [Counter(r["answers"]).most_common(1)[0][0]]}
    return out


def main() -> None:
    results = EVAL / "results"
    built = build_set(SET, _vouch_answers(results / f"{SET}__vouch__run1.json"),
                      _majority_plain(results / f"{SET}__plain_gemini__run1-3.json"))
    built.update({"system": "Vouch vs. Plain Gemini, using Gemini 4 Neon", "runs": 1})
    OUT.write_text(json.dumps({"sets": [built]}, ensure_ascii=False), encoding="utf-8")
    print(f"{built['key']}: {built['summary']}")
    print(f"wrote {OUT.relative_to(ROOT)} ({OUT.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
