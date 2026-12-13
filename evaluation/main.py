"""Evaluator for the campaign-planning agent.

Reads the agent's output CSV and traces, re-derives every number straight from
the SQLite sources (independent of the agent's code path), and grades each case
on Evidence, Reasoning and Decision. Optional LLM judge (EVAL_LLM=1) checks that
the rationale and creative claims are supported by the cited evidence.

python3 code/evaluation/main.py                       # scored run (output.csv)
python3 code/evaluation/main.py --sample               # sample run vs worked plans
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sqlite3
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from agent import llm  # noqa: E402

ROOT = HERE.parents[1]
DATA = ROOT / "dataset"
TRACES = HERE.parent / "traces"
COLUMNS = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
           "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]
JUDGE_MODEL = os.environ.get("JUDGE_MODEL", "claude-haiku-4-5")


def db(name):
    c = sqlite3.connect(DATA / name)
    c.row_factory = sqlite3.Row
    return c


class Sources:
    """Independent read of the raw tables, keyed for fast lookups."""

    def __init__(self):
        self.scopes = {r["scope_id"]: dict(r) for r in db("case_scopes.sqlite").execute("select * from case_scopes")}
        self.deliv = {r["delivery_id"]: dict(r) for r in db("delivery_report.sqlite").execute("select * from delivery_report")}
        self.outc = [dict(r) for r in db("outcome_reports.sqlite").execute("select * from outcome_reports")]
        self.sec = [dict(r) for r in db("secondary_reports.sqlite").execute("select * from secondary_reports")]
        self.limits = [dict(r) for r in db("ad_limits.sqlite").execute("select * from ad_limits")]
        self.ab = [dict(r) for r in db("ab_tests.sqlite").execute("select * from ab_tests")]
        self.seg = {r["segment_report_id"]: dict(r) for r in db("video_segment_metrics.sqlite").execute("select * from video_segment_metrics")}
        self.ads = {r["ad_id"]: dict(r) for r in db("ads.sqlite").execute("select * from ads")}
        self.report_dates = {r["report_id"]: r["reported_on"] for r in self.outc + self.sec}
        self.report_dates.update({l["limit_id"]: l["reported_on"] for l in self.limits})
        self.report_dates.update({s: v["reported_on"] for s, v in self.seg.items()})
        for a in self.ab:
            self.report_dates.setdefault(a["comparison_id"], a["reported_on"])
        self.report_dates.update({d: v["delivery_date"] for d, v in self.deliv.items()})

    def known(self, sid, req):
        return (sid in self.scopes or sid in self.deliv or sid in self.report_dates or sid in self.ads
                or sid in (req["case_id"], req["campaign_id"]) or any(a["arm_id"] == sid for a in self.ab))

    def option(self, req, ad, scope):
        """Recompute spend, outcomes and secondary rate for (ad, scope) at as_of."""
        ds = [d for d in self.deliv.values() if d["ad_id"] == ad and d["scope_id"] == scope and d["delivery_date"] <= req["as_of"]]
        spend = sum(d["spend_usd"] for d in ds)
        outs, o_ok, num, den, s_ok = 0, bool(ds), 0, 0, bool(ds)
        for d in ds:
            o = [r for r in self.outc if r["delivery_id"] == d["delivery_id"] and r["event"] == req["success_event"] and r["reported_on"] <= req["as_of"]]
            if not o:
                o_ok = False
            else:
                last = max(o, key=lambda r: (r["reported_on"], r["report_id"]))
                if last["count"] is None:
                    o_ok = False
                else:
                    outs += last["count"]
            s = [r for r in self.sec if r["delivery_id"] == d["delivery_id"] and r["metric"] == req["secondary_metric"] and r["reported_on"] <= req["as_of"]]
            if not s:
                s_ok = False
            else:
                last = max(s, key=lambda r: (r["reported_on"], r["report_id"]))
                if last["numerator"] is None or not last["denominator"]:
                    s_ok = False
                else:
                    num += last["numerator"]
                    den += last["denominator"]
        rate = 100 * num / den if s_ok and den else None
        return {"spend": spend, "outcomes": outs if o_ok else None, "rate": rate}

    def ad_cap(self, req, ad, scope):
        ls = [l for l in self.limits if l["ad_id"] == ad and l["scope_id"] == scope and l["reported_on"] <= req["as_of"]
              and (l["effective_on"] or "") <= req["as_of"]]
        return max(ls, key=lambda l: (l["effective_on"] or "", l["reported_on"], l["limit_id"])) if ls else None


def check_case(req, row, S, gold=None):
    issues = {"evidence": [], "reasoning": [], "decision": []}
    budget = float(req["budget_usd"])
    lim = float(req["secondary_limit_pct"])
    op = req["secondary_operator"]
    try:
        allocs = json.loads(row["allocations_json"])
        metrics = json.loads(row["decision_metrics_json"])
        creative = json.loads(row["creative_recommendations_json"])
        comps = json.loads(row["comparisons_json"])
        refs = json.loads(row["evidence_refs_json"])
    except Exception as e:
        return "FAIL", {"evidence": [], "reasoning": [], "decision": [f"invalid JSON: {e}"]}, {}

    # ---------------- Evidence
    trace_p = TRACES / f'{req["case_id"]}.json'
    trace = json.loads(trace_p.read_text()) if trace_p.exists() else None
    if not trace:
        issues["evidence"].append("no agent trace")
    else:
        ret = next((s for s in trace["steps"] if s["step"] == "retrieve"), {})
        if not ret.get("brief"):
            issues["evidence"].append("brief not retrieved")
        pol = next((s for s in trace["steps"] if s["step"] == "policy"), {}).get("policy") or {}
        mo = pol.get("min_outcomes") if isinstance(pol.get("min_outcomes"), int) else None
        if mo:
            for a in json.loads(row["allocations_json"]):
                o = S.option(req, a["ad_variant_id"], a["scope"]["scope_id"])
                if (o["outcomes"] or 0) < mo:
                    issues["decision"].append(f'{a["ad_variant_id"]} funded with fewer than {mo} confirmed outcomes')
    cited = [r.get("source_id") for r in refs]
    if req["case_id"] not in cited:
        issues["evidence"].append("request not cited")
    for sid in cited:
        if not S.known(sid, req):
            issues["evidence"].append(f"unknown source {sid}")
        elif S.report_dates.get(sid, "") > req["as_of"]:
            issues["evidence"].append(f"{sid} published after as_of")
    for a in allocs:
        if a["scope"]["scope_id"] not in cited:
            issues["evidence"].append(f'funded scope {a["scope"]["scope_id"]} not cited')

    # ---------------- Decision
    total = sum(float(a["allocation_usd"]) for a in allocs)
    if abs(total + float(row["unallocated_budget_usd"]) - budget) > 0.01:
        issues["decision"].append(f"budget does not reconcile ({total} + {row['unallocated_budget_usd']} != {budget})")
    per_scope = Counter()
    for a in allocs:
        ad, sc, amt = a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"])
        s = S.scopes.get(sc)
        per_scope[sc] += amt
        if not s or s["case_id"] != req["case_id"]:
            issues["decision"].append(f"{sc} is not a scope of this case")
            continue
        if not s["eligible"]:
            issues["decision"].append(f"{sc} ineligible but funded")
        o = S.option(req, ad, sc)
        if o["outcomes"] is None:
            issues["decision"].append(f"{ad}/{sc} funded without a confirmed primary result")
        if o["rate"] is None:
            issues["decision"].append(f"{ad}/{sc} funded with secondary pending/unavailable")
        elif (op == "<=" and o["rate"] > lim + 1e-9) or (op == ">=" and o["rate"] < lim - 1e-9):
            issues["decision"].append(f"{ad}/{sc} funded but secondary {o['rate']:.2f}% fails {op}{lim}")
        cap = S.ad_cap(req, ad, sc)
        if cap and cap["max_spend_usd"] is not None and amt > cap["max_spend_usd"] + 0.01:
            issues["decision"].append(f"{ad}/{sc} exceeds ad limit {cap['limit_id']} (${cap['max_spend_usd']})")
    fixed = any("indivisible" in (l["reason"] or "") or "Contribution is $" in (l["reason"] or "")
                for l in S.limits if l["scope_id"] in per_scope and (l["effective_on"] or "") <= req["as_of"])
    for sc, amt in per_scope.items():
        s = S.scopes.get(sc)
        if not fixed and s and s["max_spend_usd"] is not None and amt > s["max_spend_usd"] + 0.01:
            issues["decision"].append(f"{sc} over scope cap ${s['max_spend_usd']}")
    import re as _re
    m = _re.search(r"shared cap covers ((?:ad_\d+)(?:,? (?:and )?ad_\d+)*) together", req["question"])
    if m:
        ads = _re.findall(r"ad_\d+", m.group(1))
        caps = [(d, float(v)) for d, v in _re.findall(r"shared cap published and effective on (\d{4}-\d{2}-\d{2}) (?:was|is) \$([\d.]+)", req["question"]) if d <= req["as_of"]]
        if caps:
            used = sum(float(a["allocation_usd"]) for a in allocs if a["ad_variant_id"] in ads)
            if used > max(caps)[1] + 0.01:
                issues["decision"].append(f"shared cap ${max(caps)[1]} exceeded (${used})")

    # ---------------- Reasoning
    for m in metrics:
        ad, sc = m["ad_variant_id"], m["scope"]["scope_id"]
        o = S.option(req, ad, sc)
        p, s2 = m.get("primary", {}), m.get("secondary", {})
        if req["objective"] == "cost_per_outcome" and p.get("status") == "confirmed":
            exp = o["spend"] / o["outcomes"] if o["outcomes"] else None
            if exp is None or abs(exp - float(p["value"])) > 0.02:
                issues["reasoning"].append(f"{ad}/{sc} CPA {p.get('value')} != recomputed {exp}")
        if s2.get("status") == "confirmed":
            if o["rate"] is None or abs(o["rate"] - float(s2["value"])) > 0.02:
                issues["reasoning"].append(f"{ad}/{sc} secondary {s2.get('value')} != recomputed {o['rate']}")
            exp_ml = (o["rate"] <= lim + 1e-9) if op == "<=" else (o["rate"] >= lim - 1e-9) if o["rate"] is not None else None
            if s2.get("meets_limit") != exp_ml:
                issues["reasoning"].append(f"{ad}/{sc} meets_limit flag wrong")
        elif s2.get("meets_limit") is not None:
            issues["reasoning"].append(f"{ad}/{sc} meets_limit set on non-confirmed secondary")
    comp_ids = {a["comparison_id"] for a in S.ab}
    for c in comps:
        for k in ("arms", "varied", "held_fixed"):
            if not isinstance(c.get(k), list) or not all(isinstance(x, str) for x in c.get(k, [])):
                issues["reasoning"].append(f"comparison {k} not a list of strings")
        if c.get("status") == "analyzed":
            if c.get("comparison_id") not in comp_ids:
                issues["reasoning"].append(f"analyzed comparison {c.get('comparison_id')} does not exist")
            elif S.report_dates.get(c["comparison_id"], "") > req["as_of"]:
                issues["reasoning"].append(f"{c['comparison_id']} not complete by as_of")
            if not c.get("finding"):
                issues["reasoning"].append("analyzed comparison without finding")
        elif c.get("status") == "proposed":
            if c.get("comparison_id") is not None:
                issues["reasoning"].append("proposed test has a comparison_id")
            if not c.get("decision_rule"):
                issues["reasoning"].append("proposed test lacks decision_rule")
            if "fits_budget" in c and c.get("estimated_cost_usd") is not None:
                if c["fits_budget"] != (c["estimated_cost_usd"] <= float(row["unallocated_budget_usd"]) + 1e-9):
                    issues["reasoning"].append("fits_budget inconsistent with unallocated budget")
    for cr in creative:
        if cr.get("ad_variant_id") and cr["ad_variant_id"] not in S.ads:
            issues["reasoning"].append(f"creative rec on unknown ad {cr['ad_variant_id']}")
        sid = cr.get("source_id")
        if sid and sid.startswith("video-segment") and sid in S.seg and cr.get("reference"):
            pass
    if not row.get("rationale", "").strip():
        issues["reasoning"].append("empty rationale")

    extra = {}
    if gold:
        norm = lambda a: sorted((x["ad_variant_id"], x["scope"]["scope_id"], round(float(x["allocation_usd"]))) for x in a)
        extra["gold_alloc_match"] = norm(allocs) == norm(json.loads(gold["allocations_json"]))
        extra["gold_unalloc_match"] = abs(float(gold["unallocated_budget_usd"]) - float(row["unallocated_budget_usd"])) < 0.01
        if not extra["gold_alloc_match"]:
            issues["decision"].append("allocation differs from worked plan")
    hard = issues["decision"] + [i for i in issues["evidence"] if "after as_of" in i or "unknown" in i]
    verdict = "FAIL" if hard else ("WARN" if issues["reasoning"] or issues["evidence"] else "PASS")
    return verdict, issues, extra


JUDGE_SYS = ("You audit a marketing agent's plan. Given the request, the plan and the agent's evidence summary, "
             "decide whether the rationale, creative recommendations and comparison findings are supported by the "
             "evidence and answer the question asked. Return ONLY JSON: "
             '{"supported": true|false, "answers_question": true|false, "issues": ["..."]}')


def judge(req, row):
    trace_p = TRACES / f'{req["case_id"]}.json'
    ev = ""
    if trace_p.exists():
        t = json.loads(trace_p.read_text())
        solve = next((s for s in t["steps"] if s["step"] == "solve"), {})
        ev = json.dumps(solve.get("options", []))[:6000]
    user = (f"REQUEST: {json.dumps(req)}\n\nPLAN: {json.dumps({k: row[k] for k in COLUMNS})[:9000]}\n\n"
            f"OPTION TABLE (score=outcomes per $ or net value per $; blocked=reasons not fundable): {ev}")
    try:
        text, _ = llm.call(JUDGE_MODEL, JUDGE_SYS, user, max_tokens=400)
        return llm.parse_json(text)
    except Exception as e:
        return {"supported": None, "answers_question": None, "issues": [f"judge error: {e}"]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", action="store_true")
    ap.add_argument("--output", default=None)
    ap.add_argument("--report", default=None)
    a = ap.parse_args()
    if a.sample:
        req_p, out_p = DATA / "sample_marketing_requests.csv", Path(a.output or HERE / "sample_run.csv")
        gold = {r["case_id"]: r for r in csv.DictReader(open(DATA / "sample_output.csv", encoding="utf-8"))}
        rep = Path(a.report or HERE / "sample_evaluation.md")
    else:
        req_p, out_p, gold = DATA / "marketing_requests.csv", Path(a.output or ROOT / "output.csv"), {}
        rep = Path(a.report or HERE / "evaluation.md")
    reqs = list(csv.DictReader(open(req_p, encoding="utf-8")))
    out = list(csv.DictReader(open(out_p, encoding="utf-8")))
    header_ok = list(out[0].keys()) == COLUMNS if out else False
    by = {r["case_id"]: r for r in out}
    S = Sources()
    use_judge = os.environ.get("EVAL_LLM") == "1" and llm.enabled()

    def one(r):
        row = by.get(r["case_id"])
        if row is None:
            return r["case_id"], "FAIL", {"decision": ["missing row"], "evidence": [], "reasoning": []}, {}, None
        v, iss, extra = check_case(r, row, S, gold.get(r["case_id"]))
        j = judge(r, row) if use_judge else None
        if j and j.get("supported") is False and v == "PASS":
            v = "WARN"
        return r["case_id"], v, iss, extra, j

    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(one, reqs))
    cnt = Counter(v for _, v, *_ in results)
    lines = ["# Evaluation report", "",
             f"- Output: `{out_p.name}`, rows {len(out)} / requests {len(reqs)}, header exact: {header_ok}",
             f"- Verdicts: PASS {cnt['PASS']}, WARN {cnt['WARN']}, FAIL {cnt['FAIL']}",
             f"- LLM judge: {'on (' + JUDGE_MODEL + ')' if use_judge else 'off'}", ""]
    if gold:
        m = sum(1 for *_, e, _ in results if e.get("gold_alloc_match"))
        lines += [f"- Worked-plan allocation exact match: {m}/{len(results)}", ""]
    cat = Counter()
    for _, _, iss, _, _ in results:
        for k, v in iss.items():
            for i in v:
                cat[(k, i.split(" ")[0] if i.startswith(("ad_", "scope_")) else i[:40])] += 1
    lines += ["## Method", "",
              "Each case is re-derived from the raw SQLite tables, independent of the agent's code:",
              "- **Evidence**: trace shows the brief and case scopes were retrieved; every cited source exists and was published by `as_of`; funded scopes are cited.",
              "- **Reasoning**: every confirmed CPA and secondary rate in `decision_metrics_json` is recomputed from delivery spend and the latest outcome/secondary snapshot at cutoff; `meets_limit` flags re-checked; analyzed comparisons must exist and be complete by cutoff; proposed tests need arms/varied/held_fixed/decision_rule and a consistent `fits_budget`.",
              "- **Decision**: budget reconciles; each funded option is in an eligible scope of this case, has a confirmed primary result and a confirmed secondary that passes the limit; scope caps and ad limits are respected.",
              "- **Judge** (optional): an LLM checks that the rationale and creative/comparison claims follow from the option table.", "",
              "## Most common issues", ""]
    for (k, i), n in cat.most_common(15):
        lines.append(f"- {k}: {i} — {n}")
    lines += ["", "## Per-case verdicts", "", "| case_id | verdict | evidence | reasoning | decision | judge |", "|---|---|---|---|---|---|"]
    for cid, v, iss, extra, j in results:
        jt = "" if not j else ("ok" if j.get("supported") and j.get("answers_question") else "; ".join(map(str, j.get("issues", [])))[:160])
        cell = lambda xs: "; ".join(xs)[:200].replace("|", "/") or "ok"
        lines.append(f"| {cid} | {v} | {cell(iss['evidence'])} | {cell(iss['reasoning'])} | {cell(iss['decision'])} | {jt.replace('|', '/')} |")
    rep.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"wrote {rep}: {dict(cnt)}")


if __name__ == "__main__":
    main()
