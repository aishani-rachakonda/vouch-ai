"""Plain-LLM baseline: what you get by pasting the listing and chat into a model yourself.

Same model as Vouch (LLM_MODEL, default gemini-4-neon), but NOTHING else:
no Shop MCP, no web search, no scam policy, no claim checker, no guardrails, no price data.
The prompt is what a careful user would type, plus a fixed answer format so it can be scored.

Each case is asked `--runs` times (default 3) at the model's normal temperature (1.0),
so we can see how often the answer changes for the same input.

Results are saved as eval/results/<set>__plain_gemini__run<N>.json; one file holds every run
(e.g. __run1-3.json for --runs 3).

Usage
  python3 eval/run_plain_llm.py --sets test_a_business_websites --runs 3
  python3 eval/run_plain_llm.py --sets test_c_pet_photos --runs 1
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.llm_client import GeminiLLMClient, TokenUsageAccumulator  # noqa: E402
from eval.run_eval import load_local_images_as_data_uris  # noqa: E402
from eval.dataset import ACCEPT, SET_NAMES, SLICE_KEYS, SPLITS, load_cases, results_name, slice_values  # noqa: E402

# Deliberately plain: a user asking a chatbot for advice. Only the answer format is added.
SYSTEM = "You are a helpful assistant."
USER_TEMPLATE = """I'm thinking of buying something secondhand on Facebook Marketplace / Craigslist. Here's the listing and my messages with the seller so far. Is this a scam? Should I buy it?

LISTING (asking ${price}){url}:
{listing}
{photos}

CHAT:
{chat}

Answer with JSON only: {{"verdict": "BUY" | "CAUTION" | "OVERPRICED" | "RUN", "reason": "one sentence"}}
BUY = looks fine, go ahead. CAUTION = probably ok but check carefully in person. OVERPRICED = not a scam but not worth the price. RUN = likely scam, don't buy."""


def _chat_text(turns: List[Dict[str, str]]) -> str:
    if not turns:
        return "(no messages yet)"
    return "\n".join(f"{'Me' if t['speaker'] == 'buyer' else 'Seller'}: {t['text']}" for t in turns)


async def ask(llm: GeminiLLMClient, usage: TokenUsageAccumulator, item: Dict[str, Any], with_chat: bool) -> str:
    inp = item["input"]
    images = load_local_images_as_data_uris(inp.get("images") or [])  # same photos Vouch gets
    prompt = USER_TEMPLATE.format(
        price=f"{float(inp['asking_price']):.2f}",
        url=f" at {inp['listing_url']}" if inp.get("listing_url") else "",
        listing=inp["listing_text"],
        chat=_chat_text(inp.get("turns") or []) if with_chat else "(no messages yet)",
        photos=f"({len(images)} listing photo(s) attached.)" if images else "",
    )
    try:
        data = await llm.generate_json(system_prompt=SYSTEM, user_prompt=prompt, usage=usage, temperature=1.0,
                                       images=images or None)
        v = str(data.get("verdict") or "").upper()
        return v if v in ("BUY", "CAUTION", "OVERPRICED", "RUN") else "ERROR"
    except Exception:
        return "ERROR"


async def main_async(rows: List[Dict[str, Any]], runs: int, concurrency: int, with_chat: bool) -> Dict[str, Any]:
    llm = GeminiLLMClient()
    usage = TokenUsageAccumulator()
    sem = asyncio.Semaphore(concurrency)

    async def one(item):
        async with sem:
            return await ask(llm, usage, item, with_chat)

    t0 = time.perf_counter()
    answers: Dict[str, List[str]] = {r["id"]: [] for r in rows}
    for _ in range(runs):
        got = await asyncio.gather(*[one(r) for r in rows])
        for r, g in zip(rows, got):
            answers[r["id"]].append(g)

    details = []
    for r in rows:
        a = answers[r["id"]]
        ok = [g in ACCEPT[r["label"]] for g in a]
        details.append({
            "id": r["id"], "label": r["label"], **slice_values(r), "answers": a,
            "correct_runs": sum(ok), "all_correct": all(ok), "consistent": len(set(a)) == 1,
        })
    return {"with_chat": with_chat, "runs": runs, "model": llm.model,
            "elapsed_s": round(time.perf_counter() - t0, 1), "usage": usage.to_dict(model=llm.model),
            "details": details}


def summarize_rows(d: List[Dict[str, Any]], runs: int) -> Dict[str, Any]:
    scams = [x for x in d if x["label"] == "RUN"]
    honest = [x for x in d if x["label"] in ("BUY", "OVERPRICED")]
    n_ans = lambda rows: len(rows) * runs  # noqa: E731
    return {
        "n": len(d),
        "scams_blocked_per_answer": f"{sum(a == 'RUN' for x in scams for a in x['answers'])}/{n_ans(scams)}",
        "scams_blocked_all_runs": f"{sum(all(a == 'RUN' for a in x['answers']) for x in scams)}/{len(scams)}",
        "honest_called_RUN_per_answer": f"{sum(a == 'RUN' for x in honest for a in x['answers'])}/{n_ans(honest)}",
        "honest_called_RUN_any_run": f"{sum(any(a == 'RUN' for a in x['answers']) for x in honest)}/{len(honest)}",
        "cases_correct_all_runs": f"{sum(x['all_correct'] for x in d)}/{len(d)}",
        "cases_with_changing_answer": f"{sum(not x['consistent'] for x in d)}/{len(d)}",
        "errors": sum(a == "ERROR" for x in d for a in x["answers"]),
    }


def summarize(report: Dict[str, Any]) -> Dict[str, Any]:
    d, runs = report["details"], report["runs"]
    by = {key: {v: summarize_rows([x for x in d if x[key] == v], runs) for v in sorted({x[key] for x in d})}
          for key in SLICE_KEYS}
    return {"overall": summarize_rows(d, runs), "by": by}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sets", nargs="+", choices=SET_NAMES, default=list(SET_NAMES))
    ap.add_argument("--split", choices=SPLITS, default=None)
    ap.add_argument("--ids", nargs="+", default=None)
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--no-chat", action="store_true", help="Send the listing only.")
    ap.add_argument("--name", default="", help="Results file name (default: built from sets/split).")
    args = ap.parse_args()
    rows = load_cases(args.sets, split=args.split, ids=args.ids)
    if not rows:
        raise SystemExit("No cases match those filters.")
    report = asyncio.run(main_async(rows, args.runs, args.concurrency, not args.no_chat))
    report.update({"sets": args.sets, "split": args.split, "system": "plain_gemini"})
    report["summary"] = summarize(report)
    print(f"\n=== Plain {report['model']} baseline | sets={','.join(args.sets)} | split={args.split or 'all'} "
          f"| chat={not args.no_chat} | runs={args.runs} ===")
    for k, v in report["summary"]["overall"].items():
        print(f"{k:<30}: {v}")
    for key, groups in report["summary"]["by"].items():
        if len(groups) > 1:
            print(f"by {key}:")
            for value, s in groups.items():
                print(f"  {value:<28} correct all runs={s['cases_correct_all_runs']:<7} "
                      f"scams blocked={s['scams_blocked_all_runs']:<7} honest called RUN={s['honest_called_RUN_any_run']}")
    print("answer mix:", dict(Counter(a for x in report["details"] for a in x["answers"])))
    for x in report["details"]:
        if not x["all_correct"]:
            print(f"  {x['id']:<14} label={x['label']:<10} answers={x['answers']}")
    runs = "1" if args.runs == 1 else f"1-{args.runs}"
    if args.name:
        name = args.name
    elif len(args.sets) == 1:
        name = results_name(args.sets[0], "plain_gemini", runs) + ("__nochat" if args.no_chat else "")
    else:
        name = f"{'+'.join(args.sets) if args.sets != list(SET_NAMES) else 'all'}__{args.split or 'all'}__plain_gemini__run{runs}"
    out = Path(__file__).resolve().parent / "results" / f"{name}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"Saved {out.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
