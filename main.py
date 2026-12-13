"""Run the campaign-planning agent over a requests CSV.

python3 code/main.py                                  # scored run -> output.csv
python3 code/main.py --input dataset/sample_marketing_requests.csv --output code/evaluation/sample_run.csv
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agent import llm  # noqa: E402
from agent.planner import COLUMNS, POLICY_MODEL, PLAN_MODEL, run_case  # noqa: E402
from agent.tools import load_requests  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def _load_env():
    p = Path(__file__).resolve().parent / ".env"
    if p.exists():
        for line in p.read_text().splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"'))


def write_usage(path, n, seconds):
    lines = ["# Token usage and cost", "", f"Run: {n} requests, wall time {seconds:.0f}s, "
             f"LLM {'enabled' if llm.enabled() else 'disabled (deterministic fallback)'}.", "",
             "| Provider | Model | Calls | Cache hits | Input tokens | Output tokens | Total tokens | Est. cost USD |",
             "|---|---|---|---|---|---|---|---|"]
    tot = {"calls": 0, "in": 0, "out": 0, "cost": 0.0}
    for model, u in sorted(llm.USAGE.by_model.items()):
        pin, pout = llm.PRICES.get(model, (float(os.environ.get("PRICE_IN", 3)), float(os.environ.get("PRICE_OUT", 15))))
        cost = u["input_tokens"] / 1e6 * pin + u["output_tokens"] / 1e6 * pout
        tot["calls"] += u["calls"]; tot["in"] += u["input_tokens"]; tot["out"] += u["output_tokens"]; tot["cost"] += cost
        lines.append(f"| Anthropic | {model} | {u['calls']} | {u['cache_hits']} | {u['input_tokens']:,} | {u['output_tokens']:,} | "
                     f"{u['input_tokens'] + u['output_tokens']:,} | {cost:.2f} |")
    t = tot["in"] + tot["out"]
    lines += [f"| **Total** | | {tot['calls']} | | {tot['in']:,} | {tot['out']:,} | {t:,} | {tot['cost']:.2f} |", "",
              f"- Average tokens per request: {t / max(n, 1):,.0f}",
              f"- Estimated cost per request: ${tot['cost'] / max(n, 1):.4f}",
              "- Token counts come from the API `usage` field; cache hits replay the stored usage of the original call.",
              "- Prices used (USD per 1M input/output tokens): " + ", ".join(f"{m} {p[0]}/{p[1]}" for m, p in llm.PRICES.items()),
              "- Retrieval, metric calculation, budget solving and validation are local code and use no tokens."]
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text("\n".join(lines) + "\n")


def main():
    _load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default=str(ROOT / "dataset/marketing_requests.csv"))
    ap.add_argument("--output", default=str(ROOT / "output.csv"))
    ap.add_argument("--workers", type=int, default=int(os.environ.get("WORKERS", 8)))
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--usage", default=str(Path(__file__).resolve().parent / "evaluation/usage_report.md"))
    a = ap.parse_args()
    reqs = load_requests(Path(a.input))
    if a.limit:
        reqs = reqs[: a.limit]
    print(f"{len(reqs)} requests | LLM={'on' if llm.enabled() else 'off'} | policy={POLICY_MODEL} plan={PLAN_MODEL}", flush=True)
    t0, rows, errors = time.time(), {}, []
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        futs = {ex.submit(run_case, r): r["case_id"] for r in reqs}
        for i, f in enumerate(as_completed(futs), 1):
            cid = futs[f]
            try:
                rows[cid], _ = f.result()
            except Exception as e:  # keep the run going; emit a safe empty plan
                errors.append((cid, repr(e)))
                r = next(x for x in reqs if x["case_id"] == cid)
                rows[cid] = {"case_id": cid, "allocations_json": "[]", "unallocated_budget_usd": float(r["budget_usd"]),
                             "decision_metrics_json": "[]", "creative_recommendations_json": "[]", "comparisons_json": "[]",
                             "evidence_refs_json": json.dumps([{"source_id": cid, "detail": "Agent error; budget held."}]),
                             "rationale": "Budget held: the agent could not assemble verified evidence for this request."}
            if i % 25 == 0 or i == len(reqs):
                print(f"  {i}/{len(reqs)} done ({time.time() - t0:.0f}s)", flush=True)
    with open(a.output, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        for r in reqs:
            w.writerow(rows[r["case_id"]])
    if "sample" not in Path(a.input).name:
        write_usage(a.usage, len(reqs), time.time() - t0)
    print(f"wrote {a.output} ({len(rows)} rows, {len(errors)} errors)")
    for e in errors[:10]:
        print("  ERR", e)


if __name__ == "__main__":
    main()
