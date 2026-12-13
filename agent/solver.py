"""Deterministic budget solver. Takes the candidate table plus a policy (extracted
from the request by the LLM, or defaults) and returns allocations that respect
eligibility, scope caps, ad limits, the secondary limit and the budget."""
from __future__ import annotations

import math
import re


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


DEFAULT_POLICY = {
    "min_outcomes": None,          # minimum confirmed outcomes to fund an option
    "excluded_ad_ids": [],         # ads the request/brief rules out
    "excluded_scope_ids": [],      # scopes the request rules out
    "excluded_delivery_ids": [],   # deliveries whose numbers must not be used
    "value_per_outcome_usd": {},   # ad_id -> contribution per outcome (net_value)
    "single_scope_only": False,    # request asks for one slot/placement only
    "target_scope_ids": [],        # when the request names the slot(s) to book
    "max_allocations": None,
}


def ad_limit_cap(pack, ad_id, scope_id, cpa):
    as_of = pack["request"]["as_of"]
    lims = [l for l in pack["ad_limits"] if l["ad_id"] == ad_id and l["scope_id"] == scope_id
            and (l["effective_on"] or "") <= as_of]  # a limit not yet in effect cannot govern today's booking
    if not lims:
        return None, []
    lim = max(lims, key=lambda l: (l["effective_on"] or "", l["reported_on"], l["limit_id"]))
    caps = []
    if lim["max_spend_usd"] is not None:
        caps.append(lim["max_spend_usd"])
    if lim["remaining_capacity"] is not None and cpa:
        caps.append(lim["remaining_capacity"] * cpa)
    return (min(caps) if caps else None), [lim["limit_id"]]


def score(c, req, policy):
    """Higher is better. None = not fundable on the primary metric."""
    obj = req["objective"]
    if c["outcome_status"] != "confirmed" or not c["outcomes"] or not c["spend_usd"]:
        return None
    rate = c["outcomes"] / c["spend_usd"]  # outcomes per dollar
    if obj == "net_value":
        v = policy["value_per_outcome_usd"].get(c["ad_id"])
        if v is None:
            v = _f(req.get("outcome_value_usd"))
        if v is None:
            return None
        v -= _f(req.get("incentive_cost_usd")) or 0
        net = rate * v - 1.0  # net value per dollar spent
        return net if net > 0 else None
    return rate


def _effective_limits(pack):
    as_of = pack["request"]["as_of"]
    return [l for l in pack["ad_limits"] if (l["effective_on"] or "") <= as_of]


def shared_cap(req):
    """Shared spend cap stated in the request: latest one effective by as_of."""
    q = req["question"]
    m = re.search(r"shared cap covers ((?:ad_\d+)(?:,? (?:and )?ad_\d+)*) together", q)
    if not m:
        return None
    ads = re.findall(r"ad_\d+", m.group(1))
    caps = re.findall(r"shared cap published and effective on (\d{4}-\d{2}-\d{2}) (?:was|is) \$([\d.]+)", q)
    caps = [(d, float(v)) for d, v in caps if d <= req["as_of"]]
    if not caps:
        return None
    d, v = max(caps)
    return {"ad_ids": ads, "cap_usd": v, "effective_on": d}


def solve_fixed(pack, options, mode):
    """Whole-block / full-reservation choice: book at most one signed amount."""
    req = pack["request"]
    budget = _f(req["budget_usd"]) or 0
    inc = _f(req.get("incentive_cost_usd")) or 0
    best, notes = None, []
    for l in _effective_limits(pack):
        reason = l["reason"] or ""
        if mode == "block" and "indivisible" not in reason:
            continue
        m = re.search(r"Contribution is \$([\d.]+) per qualifying", reason)
        if mode == "reservation" and not m:
            continue
        price = l["max_spend_usd"]
        o = next((x for x in options if x["ad_id"] == l["ad_id"] and x["scope_id"] == l["scope_id"]), None)
        if o is None or price is None:
            continue
        hard = [b for b in o["blocked"] if not b.startswith(("scope cap", "no positive"))]
        if o["outcome_status"] != "confirmed" or not o["spend_usd"]:
            hard.append("no settled history")
        proj = math.floor(price * (o["outcomes"] or 0) / o["spend_usd"] + 1e-9) if o["spend_usd"] else 0
        value = proj if mode == "block" else round(proj * (float(m.group(1)) - inc) - price, 2)
        ok = not hard and price <= budget + 1e-9 and (mode == "block" or value > 0)
        notes.append({"limit_id": l["limit_id"], "ad_id": l["ad_id"], "scope_id": l["scope_id"], "price_usd": price,
                      "projected_outcomes": proj, "net_value_usd": None if mode == "block" else value,
                      "eligible": ok, "blocked": hard})
        if ok and (best is None or (value, -price) > (best[0], -best[1]["price_usd"])):
            best = (value, notes[-1])
    allocs = []
    if best:
        n = best[1]
        allocs = [{"ad_variant_id": n["ad_id"], "scope": {"scope_id": n["scope_id"]}, "allocation_usd": _num_int(n["price_usd"])}]
    return allocs, notes


def _num_int(x):
    return int(x) if float(x).is_integer() else round(float(x), 2)


def solve(pack, policy=None):
    req = pack["request"]
    p = dict(DEFAULT_POLICY)
    p.update({k: v for k, v in (policy or {}).items() if v is not None})
    budget = _f(req["budget_usd"]) or 0
    scope_by = {s["scope_id"]: s for s in pack["scopes"]}
    excl_d = set(p["excluded_delivery_ids"])

    options = []
    for c in pack["candidates"]:
        s = scope_by.get(c["scope_id"])
        reasons = []
        if not s or not s.get("eligible"):
            reasons.append("scope not eligible")
        if s and not (s.get("max_spend_usd") or 0) > 0:
            reasons.append("scope cap is $0 or missing")
        if c["ad_id"] in p["excluded_ad_ids"]:
            reasons.append("ad excluded by request")
        if c["scope_id"] in p["excluded_scope_ids"]:
            reasons.append("scope excluded by request")
        if p["target_scope_ids"] and c["scope_id"] not in p["target_scope_ids"]:
            reasons.append("not a requested slot")
        if set(c["delivery_ids"]) & excl_d:
            reasons.append("delivery evidence excluded")
        if c["meets_limit"] is not True:
            reasons.append(f"secondary {c['secondary_status']}" + (" fails limit" if c["meets_limit"] is False else ""))
        if c["outcome_status"] != "confirmed":
            reasons.append(f"primary {c['outcome_status']}")
        if p["min_outcomes"] and (c["outcomes"] or 0) < p["min_outcomes"]:
            reasons.append(f"fewer than {p['min_outcomes']} confirmed outcomes")
        sc = score(c, req, p)
        if sc is None and not reasons:
            reasons.append("no positive primary result")
        cap_ad, lim_refs = ad_limit_cap(pack, c["ad_id"], c["scope_id"], c["cost_per_outcome"])
        if cap_ad is not None and cap_ad <= 0:
            reasons.append("ad limit is $0")
        options.append({**c, "score": sc, "blocked": reasons, "ad_cap": cap_ad, "limit_refs": lim_refs})

    fundable = sorted([o for o in options if not o["blocked"]], key=lambda o: -o["score"])
    lims = _effective_limits(pack)
    mode = None
    if any("indivisible" in (l["reason"] or "") for l in lims):
        mode = "block"
    elif req["objective"] == "net_value" and any(re.search(r"Contribution is \$[\d.]+ per qualifying", l["reason"] or "") for l in lims):
        mode = "reservation"
    if mode:
        allocs, notes = solve_fixed(pack, options, mode)
        return {"allocations": allocs, "unallocated_budget_usd": round(budget - sum(a["allocation_usd"] for a in allocs), 2),
                "options": options, "policy": p, "fixed_booking": {"mode": mode, "candidates": notes}}
    sc = shared_cap(req)
    shared_left = sc["cap_usd"] if sc else None
    allocs, remaining = [], budget
    scope_room = {sid: (s.get("max_spend_usd") or 0) for sid, s in scope_by.items()}
    for o in fundable:
        sid = o["scope_id"]
        if p["single_scope_only"] and allocs and sid != allocs[0]["scope"]["scope_id"]:
            continue
        if p["max_allocations"] and len(allocs) >= p["max_allocations"]:
            break
        cap = scope_room[sid]
        if o["ad_cap"] is not None:
            cap = min(cap, o["ad_cap"])
        if sc and o["ad_id"] in sc["ad_ids"]:
            cap = min(cap, shared_left)
        amt = math.floor(min(cap, remaining) + 1e-9)
        if amt <= 0:
            continue
        allocs.append({"ad_variant_id": o["ad_id"], "scope": {"scope_id": sid}, "allocation_usd": amt})
        scope_room[sid] -= amt
        remaining -= amt
        if sc and o["ad_id"] in sc["ad_ids"]:
            shared_left -= amt
    return {
        "allocations": allocs,
        "unallocated_budget_usd": round(budget - sum(a["allocation_usd"] for a in allocs), 2),
        "options": options,
        "policy": p,
        "shared_cap": sc,
    }
