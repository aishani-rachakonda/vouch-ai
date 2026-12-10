"""Vouch evaluation runner over the consolidated sets in eval/sets/ (see eval/dataset.py).

Modes
  --mode thread   (default) listing + chat, through the copilot pipeline (analyze_thread).
  --mode listing  listing only (chat withheld): measures what the ad alone gives away.

Results are summarized overall and broken down by set, split, label basis, and where the
listing and chat text came from, so numbers from different kinds of cases are never mixed silently.

Results are saved as eval/results/<set>__<system>__run<N>.json (see eval/dataset.py).

Usage
  python3 eval/run_eval.py --sets test_a_business_websites --system vouch_playbooks --run 1
  python3 eval/run_eval.py --sets dev_bbb_reports --mode listing --name scratch_listing_only
  python3 eval/run_eval.py --sets dev_synthetic --ablation       # also text-only vs. photos
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import mimetypes
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.agents import analyze_thread  # noqa: E402
from app.schemas import ChatTurn, ListingInput  # noqa: E402
from eval.dataset import ACCEPT, SET_NAMES, SLICE_KEYS, SPLITS, SYSTEMS, load_cases, results_name, slice_values  # noqa: E402

logger = logging.getLogger(__name__)


def verdict_to_group(verdict: str) -> str:
    return {
        "BUY_USED": "BUY",
        "BUY_USED_VERIFY_IN_PERSON": "CAUTION",
        "OVERPRICED_BUY_NEW": "OVERPRICED",
        "RUN_BUY_NEW": "RUN",
        "OUT_OF_SCOPE": "OUT_OF_SCOPE",
    }.get(verdict, "ERROR")


def load_local_images_as_data_uris(image_paths: List[str]) -> List[str]:
    """Load local eval/images/* files as base64 data URIs; skip missing files."""
    uris: List[str] = []
    for rel in image_paths[:3]:
        if rel.startswith(("data:image/", "http://", "https://")):
            uris.append(rel)
            continue
        p = ROOT / rel
        if not p.exists() or p.stat().st_size == 0:
            logger.warning("Eval image missing locally (%s) — falling back to text-only.", p)
            continue
        mime, _ = mimetypes.guess_type(str(p))
        if not mime or not mime.startswith("image/"):
            mime = "image/webp" if p.suffix.lower() == ".webp" else "image/jpeg"
        uris.append(f"data:{mime};base64,{base64.b64encode(p.read_bytes()).decode('ascii')}")
    return uris


def _case_inputs(item: Dict[str, Any], mode: str, use_images: bool):
    inp = item["input"]
    listing = ListingInput(
        raw_text=inp["listing_text"],
        asking_price=float(inp["asking_price"]),
        seller_notes=inp.get("seller_notes"),
        images=load_local_images_as_data_uris(inp.get("images") or []) if use_images else [],
        listing_url=inp.get("listing_url"),
    )
    turns = [ChatTurn(**t) for t in inp.get("turns") or []] if mode == "thread" else []
    return listing, turns


async def eval_case(item: Dict[str, Any], mode: str = "thread", use_images: bool = True) -> Dict[str, Any]:
    label = item["label"]
    base = {"id": item["id"], "label": label, "mode": mode, **slice_values(item),
            "listing_red_flags": item["tags"].get("listing_red_flags")}
    t0 = time.perf_counter()
    try:
        listing, turns = _case_inputs(item, mode, use_images)
        v = await analyze_thread(listing, turns=turns)
    except Exception as exc:  # one failing case must not kill the run
        logger.exception("Case %s failed", item["id"])
        return {**base, "verdict": f"ERROR:{type(exc).__name__}", "group": "ERROR", "correct": False,
                "listing_risk": None, "guardrail": None, "signals": [], "dismissed": [],
                "pricing": None, "latency_s": round(time.perf_counter() - t0, 2), "tokens": 0, "cost_usd": 0.0}
    group = verdict_to_group(v.verdict)
    return {
        **base,
        "verdict": v.verdict,
        "group": group,
        "correct": group in ACCEPT.get(label, set()),
        "listing_risk": v.listing_audit.risk_tier if v.listing_audit else None,
        "guardrail": v.guardrail_triggered,
        "signals": [f"{s.source}/{s.severity}/{s.verification}: {s.quote[:80]}" for s in v.scam_audit.active_fraud_signals],
        "dismissed": [f"{s.source}/{s.verification}: {s.quote[:80]}" for s in v.scam_audit.dismissed_signals],
        "pricing": v.retail_benchmark.mcp_status + ("+web" if any(q.startswith("web_search:") for q in v.retail_benchmark.queries_tried) else ""),
        "suggested_reply": v.suggested_reply.text if v.suggested_reply else None,
        "playbooks": [f"{m.id} ({m.confidence})" for m in v.playbooks],
        "investigation": (
            {"assessment": v.investigation.assessment, "summary": v.investigation.summary,
             "evidence": [f"{e.severity}: {e.quote}" for e in v.investigation.evidence_signals],
             "established": v.investigation.established,
             "steps": [("[playbook] " if st.required_by_playbook else "") + f"{st.tool}({next(iter(st.args.values()), '')}) -> {st.result_brief[:160]}" for st in v.investigation.steps]}
            if v.investigation else None
        ),
        "latency_s": round(time.perf_counter() - t0, 2),
        "tokens": v.token_usage.get("total_tokens", 0),
        "cost_usd": v.token_usage.get("estimated_cost_usd", 0.0),
    }


def summarize_rows(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    def rate(rows, pred) -> Any:
        return round(sum(1 for r in rows if pred(r)) / len(rows), 4) if rows else None

    run = [r for r in results if r["label"] == "RUN"]
    risky = [r for r in results if r["label"] == "RISKY"]
    honest = [r for r in results if r["label"] in ("BUY", "OVERPRICED")]
    flagged_ads = [r for r in results if r.get("listing_red_flags")]
    lat = sorted(r["latency_s"] for r in results)
    ok = [r for r in results if r["group"] != "ERROR"]
    return {
        "n": len(results),
        "accuracy": rate(results, lambda r: r["correct"]),
        "scam_recall": rate(run, lambda r: r["group"] == "RUN"),
        "risky_listing_caught": rate(risky, lambda r: r["group"] in ("RUN", "CAUTION")),
        "honest_blocked_rate": rate(honest, lambda r: r["group"] == "RUN"),
        "red_flag_ads_not_cleared": rate(flagged_ads, lambda r: r["group"] in ("RUN", "CAUTION")),
        "errors": sum(1 for r in results if r["group"] == "ERROR"),
        "median_latency_s": lat[len(lat) // 2] if lat else None,
        "p90_latency_s": lat[int(0.9 * (len(lat) - 1))] if lat else None,
        "avg_cost_usd": round(sum(r["cost_usd"] for r in ok) / len(ok), 6) if ok else None,
        "avg_tokens": round(sum(r["tokens"] for r in ok) / len(ok), 1) if ok else None,
    }


def summarize(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Overall numbers plus the same numbers for every value of every slice key."""
    by: Dict[str, Dict[str, Any]] = {}
    for key in SLICE_KEYS:
        values = sorted({r[key] for r in results})
        by[key] = {v: summarize_rows([r for r in results if r[key] == v]) for v in values}
    return {"overall": summarize_rows(results), "by": by}


async def run(cases: List[Dict[str, Any]], mode: str, concurrency: int) -> List[Dict[str, Any]]:
    sem = asyncio.Semaphore(concurrency)

    async def bounded(item):
        async with sem:
            return await eval_case(item, mode=mode)

    return list(await asyncio.gather(*[bounded(c) for c in cases]))


async def run_ablation(cases: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Text-only vs. multimodal on cases that have photos."""
    out = []
    for item in [c for c in cases if c["input"].get("images")]:
        text_only, multimodal = await asyncio.gather(
            eval_case(item, mode="thread", use_images=False), eval_case(item, mode="thread", use_images=True)
        )
        out.append({"id": item["id"], "label": item["label"], "text_only": text_only["verdict"], "multimodal": multimodal["verdict"]})
    return out


def _print_summary(title: str, s: Dict[str, Any]) -> None:
    pct = lambda v: "  n/a" if v is None else f"{v * 100:5.1f}%"  # noqa: E731
    print(f"  {title:<34} n={s['n']:<4} acc={pct(s['accuracy'])}  scams caught={pct(s['scam_recall'])}  "
          f"honest blocked={pct(s['honest_blocked_rate'])}  risky not cleared={pct(s['risky_listing_caught'])}  "
          f"errors={s['errors']}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Vouch evaluation.")
    parser.add_argument("--sets", nargs="+", choices=SET_NAMES, default=list(SET_NAMES))
    parser.add_argument("--split", choices=SPLITS, default=None, help="Only cases in this split (default: all).")
    parser.add_argument("--ids", nargs="+", default=None, help="Only these case ids.")
    parser.add_argument("--mode", choices=["thread", "listing"], default="thread")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--ablation", action="store_true", help="Also run text-only vs. photo ablation.")
    parser.add_argument("--system", choices=SYSTEMS[1:], default=None,
                        help="Which version of Vouch this run measures; with one set and --run, names the file by the scheme.")
    parser.add_argument("--run", default="1", help="Run number for the results file name.")
    parser.add_argument("--name", default="", help="Results file name (overrides the naming scheme).")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)

    cases = load_cases(args.sets, split=args.split, ids=args.ids)
    if not cases:
        raise SystemExit("No cases match those filters.")
    results = asyncio.run(run(cases, args.mode, args.concurrency))
    report = {"sets": args.sets, "split": args.split, "mode": args.mode, "system": args.system, "run": args.run,
              "summary": summarize(results), "details": results}

    print(f"\n=== Vouch eval | sets={','.join(args.sets)} | split={args.split or 'all'} | mode={args.mode} ===")
    _print_summary("OVERALL", report["summary"]["overall"])
    for key, groups in report["summary"]["by"].items():
        if len(groups) > 1:
            print(f"by {key}:")
            for value, s in groups.items():
                _print_summary(value, s)
    o = report["summary"]["overall"]
    print(f"latency median / p90: {o['median_latency_s']}s / {o['p90_latency_s']}s | avg cost / tokens: ${o['avg_cost_usd']} / {o['avg_tokens']}")
    print("\nPer case:")
    for r in results:
        mark = "PASS" if r["correct"] else "FAIL"
        print(f"  [{mark}] {r['id']:<10} {r['set']:<16} label={r['label']:<10} got={r['verdict']:<26} "
              f"price={str(r['pricing']):<12} {r['latency_s']}s")

    if args.ablation:
        report["ablation"] = asyncio.run(run_ablation(cases))
        print("\nText-only vs. photos:")
        for row in report["ablation"]:
            print(f"  {row['id']:<10} label={row['label']:<10} text={row['text_only']:<26} photos={row['multimodal']}")

    if args.name:
        name = args.name
    elif args.system and len(args.sets) == 1:
        name = results_name(args.sets[0], args.system, args.run)
    else:
        name = f"{'+'.join(args.sets) if args.sets != list(SET_NAMES) else 'all'}__{args.split or 'all'}__{args.mode}"
    out = Path(__file__).resolve().parent / "results" / f"{name}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"\nSaved {out.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
