"""Build live-listing cases for eval/sets/test/ or eval/sets/dev/ (see eval/dataset.py for the naming scheme) from source URLs (no hand-written content).

Input:  a sources file - {"meta": ..., "cases": [...]}, one entry per case: id, listing_url, label,
        label_source (scam report / database entry / accreditation), and optional category,
        entity_name, demo, tags (extra facets), notes (sourcing notes, kept in provenance).
Output: a file of cases in the shared eval format (see eval/dataset.py): a snapshot of the live
        page as Vouch's URL import sees it (title, price, description), plus domain facts recorded
        at build time. Review it, then add its cases to eval/sets/test/ or eval/sets/dev/ (see eval/dataset.py for the naming scheme).

Everything in a case's listing comes from the live page through the same import code the app
uses (structured data first, then the small model reading the page text). Nothing is typed in.
Cases whose page can't be fetched or has no price are reported and left out.

Usage:  python3 eval/build_live_listing_set.py --sources sources/new_test.json --out sources/new_test_built.json --split test
        (paths relative to eval/)
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from app import tools  # noqa: E402
from app.main import app, _hits  # noqa: E402


def snapshot(client: TestClient, url: str) -> Dict[str, Any]:
    _hits.clear()  # the local builder shouldn't trip the per-IP limiter
    r = client.post("/api/fetch-listing", json={"url": url})
    return r.json() if r.status_code == 200 else {"status": "FAILED", "message": f"HTTP {r.status_code}"}


async def domain_facts(url: str) -> Dict[str, Any]:
    d = tools.registrable_domain(url)
    rd: Dict[str, Any] = {"ok": False}
    for wait in (0, 5, 15, 30):  # rdap.org rate-limits bursts (HTTP 429); back off and retry
        await asyncio.sleep(wait)
        rd = await tools.lookup_domain(d) if d else {"ok": False}
        if "429" not in str(rd.get("error") or ""):
            break
    return {"domain": d, "registered": rd.get("registered"), "age_days": rd.get("age_days"),
            "rdap_found": rd.get("found"), "rdap_status": rd.get("status")}


def label_basis(label_source: Dict[str, Any]) -> str:
    t = str((label_source or {}).get("type") or "")
    if t.startswith("BBB Scam Tracker"):
        return "bbb_report"
    if "AA419" in t or "PetScams" in t:
        return "scam_database"
    if "Accredited" in t:
        return "bbb_accreditation"
    return "established_business"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sources", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--split", choices=["dev", "test"], required=True)
    ap.add_argument("--pause", type=float, default=0.0, help="seconds to wait between pages (eases rate limits)")
    args = ap.parse_args()
    here = Path(__file__).resolve().parent
    sources = json.loads((here / args.sources).read_text(encoding="utf-8"))
    client = TestClient(app)

    cases: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for i, src in enumerate(sources["cases"]):
        if i and args.pause:
            time.sleep(args.pause)
        snap = snapshot(client, src["listing_url"])
        if snap.get("status") != "OK" or snap.get("asking_price") in (None, 0) or not snap.get("raw_text"):
            skipped.append({"id": src["id"], "url": src["listing_url"], "why": snap.get("message") or snap.get("status")})
            print(f"  skip {src['id']}: {skipped[-1]['why']}")
            continue
        facts = asyncio.run(domain_facts(src["listing_url"]))
        tags = {"category": src.get("category"), "entity_name": src.get("entity_name"),
                "demo": bool(src.get("demo")) or None, "input_form": "live_page", **(src.get("tags") or {})}
        cases.append({
            "id": src["id"],
            "label": src["label"],
            "split": args.split,
            "input": {"listing_text": snap["raw_text"], "asking_price": snap["asking_price"],
                      "listing_url": src["listing_url"], "seller_notes": None, "images": [], "turns": []},
            "provenance": {"origin": {"file": args.sources, "id": src["id"]},
                           "label_basis": label_basis(src["label_source"]), "label_source": src["label_source"],
                           "listing_text_origin": "live_page_capture", "chat_origin": "none",
                           "notes": [src["notes"]] if src.get("notes") else []},
            "tags": {k: v for k, v in tags.items() if v not in (None, "")},
            "build_time_facts": {"observed": dt.date.today().isoformat(), **facts},
        })
        print(f"  ok   {src['id']} {src['label']:<4} ${snap['asking_price']:,.0f}  {snap['raw_text'][:60]!r}")

    out = {"meta": {**sources.get("meta", {}), "built": dt.date.today().isoformat(),
                    "n": len(cases), "skipped": skipped}, "cases": cases}
    (here / args.out).write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\n{len(cases)} cases written to eval/{args.out}; {len(skipped)} skipped. "
          "Review them, then add them to eval/sets/test/ or eval/sets/dev/ (see eval/dataset.py for the naming scheme).")


if __name__ == "__main__":
    main()
