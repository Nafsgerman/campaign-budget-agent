"""Agent orchestration: retrieve -> extract policy (LLM) -> solve (deterministic)
-> reason/write (LLM, multimodal) -> validate -> output row + trace."""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tempfile
from datetime import date
from pathlib import Path

from . import llm, prompts, tools
from .evidence import build_pack, passes
from .solver import solve

POLICY_MODEL = os.environ.get("POLICY_MODEL", "claude-haiku-4-5")
PLAN_MODEL = os.environ.get("PLAN_MODEL", "claude-sonnet-4-5")
TRACE_DIR = Path(os.environ.get("TRACE_DIR", Path(__file__).resolve().parents[1] / "traces"))
COLUMNS = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
           "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _num(x):
    if x is None:
        return None
    return int(x) if float(x).is_integer() else round(float(x), 2)


# ------------------------------------------------------------------ policy
def heuristic_policy(req, pack):
    """Fallback used only when no LLM is configured."""
    q = req["question"]
    pol = {"min_outcomes": None, "value_per_outcome_usd": {}, "excluded_ad_ids": [], "test_prices": None,
           "result_needed_by": None, "asks_for": ["allocation"], "calculation_request": None}
    m = re.search(r"at least (\d+) (?:confirmed|qualifying|settled)", q)
    if m:
        pol["min_outcomes"] = int(m.group(1))
    for amt, ad in re.findall(r"\$([\d.]+) per qualifying unit for (ad_\d+)", q):
        pol["value_per_outcome_usd"][ad] = float(amt)
    for ad, amt in re.findall(r"(?:and|,) \$([\d.]+) for (ad_\d+)", q):
        pass
    for amt, ad in re.findall(r"\$([\d.]+) for (ad_\d+)", q):
        pol["value_per_outcome_usd"].setdefault(ad, float(amt))
    return pol


def _validate_policy(pol, pack):
    ad_ids = {a["ad_id"] for a in pack["ads"]} | {c["ad_id"] for c in pack["candidates"]}
    out = {}
    mo = pol.get("min_outcomes")
    out["min_outcomes"] = int(mo) if isinstance(mo, (int, float)) and 0 < mo < 10000 else None
    v = pol.get("value_per_outcome_usd") or {}
    out["value_per_outcome_usd"] = {k: float(x) for k, x in v.items() if k in ad_ids and isinstance(x, (int, float))}
    out["excluded_ad_ids"] = [a for a in (pol.get("excluded_ad_ids") or []) if a in ad_ids]
    out["test_prices"] = pol.get("test_prices") if isinstance(pol.get("test_prices"), dict) else None
    out["result_needed_by"] = pol.get("result_needed_by") if isinstance(pol.get("result_needed_by"), str) else None
    out["asks_for"] = pol.get("asks_for") or []
    out["calculation_request"] = pol.get("calculation_request")
    return out


def extract_policy(req, pack, trace):
    if not llm.enabled():
        pol = heuristic_policy(req, pack)
        trace["steps"].append({"step": "policy", "mode": "heuristic", "policy": pol})
        return _validate_policy(pol, pack)
    scopes = "\n".join(
        f'{s["scope_id"]} | {s["region"]} | {s["audience"]} | {s["age_band"]} | {s["os"]} | {s["eligible"]} | {s["max_spend_usd"]}'
        for s in pack["scopes"])
    ad_ids = sorted({c["ad_id"] for c in pack["candidates"]} | {a["ad_id"] for a in pack["ads"]})
    user = prompts.POLICY_USER.format(request=json.dumps(req, ensure_ascii=False), brief=pack["brief"]["text"],
                                      ad_ids=", ".join(ad_ids), scopes=scopes)
    try:
        text, usage = llm.call(POLICY_MODEL, prompts.POLICY_SYSTEM, user, max_tokens=700)
        pol = llm.parse_json(text)
        mode = "llm"
    except Exception as e:  # never let the LLM break a row
        pol, usage, mode = heuristic_policy(req, pack), {}, f"heuristic_after_error: {e}"
    trace["steps"].append({"step": "policy", "mode": mode, "model": POLICY_MODEL, "usage": usage, "policy": pol})
    return _validate_policy(pol, pack)


# ------------------------------------------------------------------ deterministic sections
def decision_metrics(req, pack, sol):
    obj = req["objective"]
    op, lim = req["secondary_operator"], _f(req["secondary_limit_pct"])
    elig = {s["scope_id"] for s in pack["scopes"] if s["eligible"]}
    funded = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in sol["allocations"]}
    rows = []
    for o in sol["options"]:
        if o["scope_id"] not in elig and (o["ad_id"], o["scope_id"]) not in funded:
            continue
        status = o["outcome_status"]
        if obj == "cost_per_outcome":
            val, unit = o["cost_per_outcome"], "USD"
        elif obj == "max_confirmed_outcomes":
            val, unit = o["outcomes"], "count"
        else:
            v = sol["policy"]["value_per_outcome_usd"].get(o["ad_id"], _f(req.get("outcome_value_usd")))
            inc = _f(req.get("incentive_cost_usd")) or 0
            val = round(o["outcomes"] * (v - inc) - o["spend_usd"], 2) if (o["outcomes"] is not None and v is not None) else None
            unit = "USD"
        if val is None and status == "confirmed":
            status = "unavailable"
        rows.append({
            "ad_variant_id": o["ad_id"], "scope": {"scope_id": o["scope_id"]},
            "spend_usd": _num(o["spend_usd"]), "qualifying_outcomes": o["outcomes"],
            "primary": {"name": obj, "value": _num(val), "unit": unit, "status": status},
            "secondary": {"name": req["secondary_metric"], "value": _num(o["secondary_rate_pct"]), "unit": "percent",
                          "status": o["secondary_status"], "operator": op, "limit": _num(lim),
                          "meets_limit": o["meets_limit"]},
        })
    rows.sort(key=lambda r: ((r["ad_variant_id"], r["scope"]["scope_id"]) not in funded, r["scope"]["scope_id"]))
    return rows


def comparison_arms(req, pack):
    from .evidence import delivery_metrics
    dmap = {d["delivery_id"]: d for d in pack["deliveries"]}
    op, lim = req["secondary_operator"], _f(req["secondary_limit_pct"])
    comps = {}
    for r in pack["ab_tests"]:
        c = comps.setdefault(r["comparison_id"], {"comparison_id": r["comparison_id"], "reported_on": r["reported_on"], "arms": {}})
        arm = c["arms"].setdefault(r["arm_id"], {"arm_id": r["arm_id"], "deliveries": [], "assignment": r["assignment_method"],
                                                  "changed_element": r["changed_element"], "held_fixed": r["held_fixed"]})
        arm["deliveries"].append(r["delivery_id"])
    for c in comps.values():
        for arm in c["arms"].values():
            spend = outs = num = den = 0
            o_pending = s_pending = False
            refs, ads = [], set()
            for did in arm["deliveries"]:
                d = dmap.get(did)
                if not d:
                    o_pending = True
                    continue
                ads.add(d["ad_id"])
                spend += d["spend_usd"]
                o, s = delivery_metrics(pack, d)
                if o is None or o["count"] is None:
                    o_pending = True
                else:
                    outs += o["count"]
                    refs.append(o["report_id"])
                if s is None or s["numerator"] is None or not s["denominator"]:
                    s_pending = True
                else:
                    num += s["numerator"]
                    den += s["denominator"]
                    refs.append(s["report_id"])
            rate = None if s_pending or not den else round(100 * num / den, 2)
            arm.update({"ad_ids": sorted(ads), "spend_usd": _num(spend), "qualifying_outcomes": None if o_pending else outs,
                        "cost_per_outcome": None if o_pending or not outs else round(spend / outs, 2),
                        "secondary_rate_pct": rate, "secondary_counts": None if s_pending else f"{num}/{den}",
                        "meets_limit": passes(rate, op, lim), "refs": refs})
    return list(comps.values())


def evidence_refs(req, pack, sol, comps):
    refs = [{"source_id": req["case_id"], "detail": f'Budget ${_num(_f(req["budget_usd"]))}, objective {req["objective"]} on {req["success_event"]}, '
             f'{req["secondary_metric"]} {req["secondary_operator"]} {req["secondary_limit_pct"]}%, cutoff {req["as_of"]}.'},
            {"source_id": req["campaign_id"], "detail": f'Campaign brief ({pack["brief"]["file"]}).'}]
    scope_by = {s["scope_id"]: s for s in pack["scopes"]}
    seen = {r["source_id"] for r in refs}

    def add(sid, detail):
        if sid and sid not in seen:
            seen.add(sid)
            refs.append({"source_id": sid, "detail": detail})

    funded = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in sol["allocations"]}
    for o in sol["options"]:
        s = scope_by.get(o["scope_id"], {})
        key = (o["ad_id"], o["scope_id"])
        if not s.get("eligible") and key not in funded:
            continue
        add(o["scope_id"], f'{s.get("region")} placement, eligible={bool(s.get("eligible"))}, cap ${_num(s.get("max_spend_usd") or 0)}.')
        for r in o["outcome_refs"]:
            add(r, f'{o["region"]} {req["success_event"]} report for {o["ad_id"]}: {o["outcomes"] if o["outcomes"] is not None else "pending"} '
                   f'on ${_num(o["spend_usd"])} spend.')
        for r in o["secondary_refs"]:
            det = (f'{req["secondary_metric"]} {o["secondary_num"]} of {o["secondary_den"]} ({_num(o["secondary_rate_pct"])}%).'
                   if o["secondary_status"] == "confirmed" else f'{req["secondary_metric"]} {o["secondary_status"]} at cutoff.')
            add(r, f'{o["ad_id"]} {o["region"]}: ' + det)
        for r in o["limit_refs"]:
            lim = next(l for l in pack["ad_limits"] if l["limit_id"] == r)
            add(r, f'{o["ad_id"]} limit in {o["scope_id"]}: max ${lim["max_spend_usd"]}, capacity {lim["remaining_capacity"]}. {lim["reason"]}')
    for c in comps:
        add(c["comparison_id"], f'Completed comparison reported {c["reported_on"]} with arms {", ".join(c["arms"])}.')
    return refs


# ------------------------------------------------------------------ multimodal
def _image_blocks(pack, max_images=3):
    blocks = []
    ads = {a["ad_id"]: a for a in pack["ads"] + pack["campaign_ads"]}
    cand_ads = [c["ad_id"] for c in pack["candidates"]]
    seg_dels = {s["delivery_id"] for s in pack["video_segments"]}
    for ad_id in dict.fromkeys(cand_ads):
        a = ads.get(ad_id)
        if not a or not a["media"].get("exists"):
            continue
        p = tools.DATA / a["media_path"]
        kind = a["media"]["kind"]
        img = None
        if kind in ("jpg", "jpeg", "png", "webp"):
            img = p.read_bytes()
        elif kind in ("mp4", "mov") and os.environ.get("VIDEO_FRAMES", "1") == "1":
            ts = 1.0
            segs = [s for s in pack["video_segments"] if any(d["ad_id"] == ad_id and d["delivery_id"] == s["delivery_id"] for d in pack["deliveries"])]
            if segs:
                best = max(segs, key=lambda s: (s["cta_clicks"] or 0) / max(1, s["playbacks_at_start"]))
                ts = best["segment_start_ms"] / 1000 + 0.3
            img = _frame(p, ts)
        if img and len(img) < 4_500_000:
            mt = "image/png" if kind == "png" else "image/jpeg"
            blocks.append({"type": "text", "text": f"Creative for {ad_id} ({a['media_path']})" + (" frame" if kind in ("mp4", "mov") else "") + ":"})
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": mt, "data": base64.b64encode(img).decode()}})
        if len(blocks) >= 2 * max_images:
            break
    return blocks


def _frame(path, ts):
    try:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "f.jpg"
            subprocess.run(["ffmpeg", "-loglevel", "error", "-ss", f"{ts:.2f}", "-i", str(path), "-frames:v", "1",
                            "-vf", "scale=512:-2", str(out)], check=True, timeout=30)
            return out.read_bytes()
    except Exception:
        return None


def _needs_creative(policy, pack, req):
    asks = set(policy.get("asks_for") or [])
    kw = re.search(r"creative|video|image|still|copy|headline|opening|timestamp|test|edit|caption|CTA|frame|scene|peer|brief", req["question"], re.I)
    return bool(asks - {"allocation", "calculation"}) or bool(pack["ab_tests"]) or bool(pack["video_segments"]) or bool(kw)


# ------------------------------------------------------------------ LLM writer
def _compact(o):
    keep = ["ad_id", "scope_id", "region", "audience", "age_band", "os", "language", "scope_eligible", "scope_cap", "spend_usd",
            "clicks", "outcomes", "outcome_status", "cost_per_outcome", "secondary_num", "secondary_den", "secondary_rate_pct",
            "secondary_status", "meets_limit", "ad_cap", "blocked", "delivery_ids", "outcome_refs", "secondary_refs", "measurement_notes"]
    return {k: o.get(k) for k in keep}


def write_plan(req, pack, policy, sol, comps, trace):
    if not llm.enabled():
        trace["steps"].append({"step": "plan", "mode": "template"})
        return None
    ads = [{"ad_id": a["ad_id"], "brand": a["brand"], "source": a["ad_source"], "copy": a["ad_copy"], "cta": a["cta"],
            "media": a["media_path"]} for a in {x["ad_id"]: x for x in pack["ads"] + pack["campaign_ads"]}.values()]
    segs = [{k: s[k] for k in ("segment_report_id", "delivery_id", "window", "playbacks_at_start", "playbacks_at_end", "cta_clicks")}
            for s in pack["video_segments"]]
    seg_ctx = []
    dmap = {d["delivery_id"]: d["ad_id"] for d in pack["deliveries"]}
    for s in segs:
        s["ad_id"] = dmap.get(s["delivery_id"])
        s["cta_per_100_starts"] = round(100 * (s["cta_clicks"] or 0) / s["playbacks_at_start"], 2) if s["playbacks_at_start"] else None
        seg_ctx.append(s)
    user_text = prompts.PLAN_USER.format(
        request=json.dumps(req, ensure_ascii=False), policy=json.dumps(policy), brief=pack["brief"]["text"],
        allocation=json.dumps({"allocations": sol["allocations"], "fixed_booking_choice": sol.get("fixed_booking"), "shared_cap": sol.get("shared_cap")}, ensure_ascii=False), unallocated=sol["unallocated_budget_usd"],
        options=json.dumps([_compact(o) for o in sol["options"]], ensure_ascii=False),
        comparisons=json.dumps(comps, ensure_ascii=False), segments=json.dumps(seg_ctx),
        ads=json.dumps(ads, ensure_ascii=False), limits=json.dumps(pack["ad_limits"], ensure_ascii=False))
    content = [{"type": "text", "text": user_text}]
    if _needs_creative(policy, pack, req):
        content = _image_blocks(pack) + content
    try:
        hard = bool(pack["ab_tests"] or pack["video_segments"] or (set(policy.get("asks_for") or []) - {"allocation", "calculation"}))
        model = PLAN_MODEL if hard else os.environ.get("SIMPLE_PLAN_MODEL", "claude-haiku-4-5")
        text, usage = llm.call(model, prompts.PLAN_SYSTEM, content, max_tokens=4000)
        try:
            plan = llm.parse_json(text)
        except Exception as pe:
            fix, u2 = llm.call(model, "You repair JSON. Return ONLY the corrected JSON object, nothing else. Escape inner double quotes or use curly quotes.",
                               f"Parser error: {pe}\n\nInvalid JSON:\n{text}", max_tokens=4000)
            plan = llm.parse_json(fix)
            trace["steps"].append({"step": "plan_json_repair", "model": PLAN_MODEL, "usage": u2, "error": str(pe)})
        trace["steps"].append({"step": "plan", "mode": "llm", "model": model, "routed": "hard" if hard else "simple", "usage": usage,
                               "images": sum(1 for b in content if b["type"] == "image"), "raw": plan})
        return plan
    except Exception as e:
        trace["steps"].append({"step": "plan", "mode": f"template_after_error: {e}"})
        return None


# ------------------------------------------------------------------ assembly
def _template_rationale(req, sol):
    if not sol["allocations"]:
        return (f'No option has confirmed {req["success_event"]} results that also meet the {req["secondary_metric"]} '
                f'{req["secondary_operator"]} {req["secondary_limit_pct"]}% limit in an eligible scope with room, so the '
                f'${_num(_f(req["budget_usd"]))} stays unallocated until pending results settle.')
    parts = [f'{a["ad_variant_id"]} in {a["scope"]["scope_id"]} gets ${a["allocation_usd"]}' for a in sol["allocations"]]
    return (f'Funded only eligible placements with confirmed results that meet the {req["secondary_metric"]} limit: '
            + "; ".join(parts) + f'. ${_num(sol["unallocated_budget_usd"])} stays unallocated because no further eligible, '
            'limit-passing option has spend room.')


def _days(a, b):
    try:
        return (date.fromisoformat(b) - date.fromisoformat(a)).days
    except Exception:
        return None


def assemble(req, pack, policy, sol, comps, plan):
    plan = plan or {}
    out_comps = []
    findings = plan.get("analyzed_findings") or {}
    for c in comps:
        f = findings.get(c["comparison_id"], {})
        arm_txt = "; ".join(
            f'{a["arm_id"]} ({",".join(a["ad_ids"])}): spend ${a["spend_usd"]}, outcomes {a["qualifying_outcomes"]}, '
            f'CPA {a["cost_per_outcome"]}, {req["secondary_metric"]} {a["secondary_counts"]} = {a["secondary_rate_pct"]}%'
            for a in c["arms"].values())
        out_comps.append({
            "status": "analyzed", "comparison_id": c["comparison_id"], "arms": list(c["arms"].keys()),
            "varied": [str(x) for x in (f.get("varied") or [next(iter(c["arms"].values()))["changed_element"][:160]])],
            "held_fixed": [str(x) for x in (f.get("held_fixed") or [next(iter(c["arms"].values()))["held_fixed"][:160]])],
            "finding": f.get("finding") or arm_txt,
            "arm_results": [{"arm_id": a["arm_id"], "delivery_ids": a["deliveries"], "spend_usd": a["spend_usd"],
                             "qualifying_outcomes": a["qualifying_outcomes"], "cost_per_outcome": a["cost_per_outcome"],
                             "secondary_rate_pct": a["secondary_rate_pct"], "meets_limit": a["meets_limit"]}
                            for a in c["arms"].values()],
        })
    avail = sol["unallocated_budget_usd"]
    for t in plan.get("proposed_tests") or []:
        if not isinstance(t, dict):
            continue
        row = {"status": "proposed", "comparison_id": None,
               "arms": [str(x) for x in t.get("arms") or []][:4], "varied": [str(x) for x in t.get("varied") or []],
               "held_fixed": [str(x) for x in t.get("held_fixed") or []], "decision_rule": str(t.get("decision_rule") or "")}
        cost = t.get("estimated_cost_usd")
        if policy.get("test_prices") or isinstance(cost, (int, float)):
            row["estimated_cost_usd"] = _num(cost) if isinstance(cost, (int, float)) else None
            row["available_for_test_usd"] = _num(avail)
            row["fits_budget"] = (cost <= avail + 1e-9) if isinstance(cost, (int, float)) else None
        if policy.get("result_needed_by") and t.get("fits_deadline") is not None:
            row["fits_deadline"] = bool(t["fits_deadline"])
        if t.get("timing_note"):
            row["timing_note"] = str(t["timing_note"])
        out_comps.append(row)

    creative = []
    for c in plan.get("creative_recommendations") or []:
        if isinstance(c, dict) and c.get("element") and c.get("proposed_change"):
            creative.append({k: c.get(k) for k in ("ad_variant_id", "element", "proposed_change", "reference", "reason", "source_id")
                             if c.get(k) is not None or k == "ad_variant_id"})

    refs = evidence_refs(req, pack, sol, comps)
    known = _known_ids(pack)
    have = {r["source_id"] for r in refs}
    for e in plan.get("extra_evidence") or []:
        if isinstance(e, dict) and e.get("source_id") in known and e["source_id"] not in have:
            refs.append({"source_id": e["source_id"], "detail": str(e.get("detail", ""))[:300]})
            have.add(e["source_id"])
    for c in creative:
        sid = c.get("source_id")
        if sid and sid in known and sid not in have:
            refs.append({"source_id": sid, "detail": f'{c["element"]}: {c.get("reference") or ""}'.strip()})
            have.add(sid)
    rationale = plan.get("rationale") or _template_rationale(req, sol)
    return {
        "case_id": req["case_id"],
        "allocations_json": json.dumps(sol["allocations"], ensure_ascii=False),
        "unallocated_budget_usd": _num(sol["unallocated_budget_usd"]),
        "decision_metrics_json": json.dumps(decision_metrics(req, pack, sol), ensure_ascii=False),
        "creative_recommendations_json": json.dumps(creative, ensure_ascii=False),
        "comparisons_json": json.dumps(out_comps, ensure_ascii=False),
        "evidence_refs_json": json.dumps(refs, ensure_ascii=False),
        "rationale": " ".join(str(rationale).split()),
    }


def _known_ids(pack):
    ids = {pack["request"]["case_id"], pack["request"]["campaign_id"]}
    ids |= {s["scope_id"] for s in pack["scopes"]}
    ids |= {d["delivery_id"] for d in pack["deliveries"]} | {d["ad_id"] for d in pack["deliveries"]}
    ids |= {r["report_id"] for r in pack["outcome_reports"] + pack["secondary_reports"] + pack["other_secondary_reports"]}
    ids |= {l["limit_id"] for l in pack["ad_limits"]} | {a["comparison_id"] for a in pack["ab_tests"]}
    ids |= {a["arm_id"] for a in pack["ab_tests"]} | {s["segment_report_id"] for s in pack["video_segments"]}
    ids |= {a["ad_id"] for a in pack["ads"] + pack["campaign_ads"]}
    return ids


def run_case(req):
    trace = {"case_id": req["case_id"], "steps": []}
    pack = build_pack(req)
    trace["steps"].append({"step": "retrieve", "brief": pack["brief"]["file"], "scopes": [s["scope_id"] for s in pack["scopes"]],
                           "deliveries": len(pack["deliveries"]), "outcome_reports": len(pack["outcome_reports"]),
                           "outcome_reports_after_cutoff_ignored": len(pack["outcome_reports_after_cutoff"]),
                           "secondary_reports": len(pack["secondary_reports"]), "ad_limits": len(pack["ad_limits"]),
                           "ab_tests": sorted({a["comparison_id"] for a in pack["ab_tests"]}),
                           "video_segments": len(pack["video_segments"])})
    policy = extract_policy(req, pack, trace)
    sol = solve(pack, {"min_outcomes": policy["min_outcomes"], "excluded_ad_ids": policy["excluded_ad_ids"],
                       "value_per_outcome_usd": policy["value_per_outcome_usd"]})
    trace["steps"].append({"step": "solve", "allocations": sol["allocations"], "unallocated": sol["unallocated_budget_usd"],
                           "fixed_booking": sol.get("fixed_booking"), "shared_cap": sol.get("shared_cap"),
                           "options": [{"ad": o["ad_id"], "scope": o["scope_id"], "score": o["score"], "blocked": o["blocked"]}
                                       for o in sol["options"]]})
    comps = comparison_arms(req, pack)
    plan = write_plan(req, pack, policy, sol, comps, trace)
    row = assemble(req, pack, policy, sol, comps, plan)
    trace["output"] = row
    TRACE_DIR.mkdir(parents=True, exist_ok=True)
    (TRACE_DIR / f'{req["case_id"]}.json').write_text(json.dumps(trace, ensure_ascii=False, indent=1, default=str))
    return row, trace
