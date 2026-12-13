"""Builds the per-case evidence pack and the (ad, scope) candidate metric table."""
from __future__ import annotations

from collections import defaultdict

from . import tools


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def build_pack(req: dict) -> dict:
    case_id, as_of = req["case_id"], req["as_of"]
    metric = req["secondary_metric"]
    scopes = tools.get_case_scopes(case_id)
    scope_ids = [s["scope_id"] for s in scopes]
    deliveries = tools.get_deliveries(scope_ids, as_of)
    dids = [d["delivery_id"] for d in deliveries]

    outcomes_vis, outcomes_later = tools.get_outcome_reports(dids, as_of)
    sec_vis, sec_other = tools.get_secondary_reports(dids, metric, as_of)
    ab = tools.get_ab_tests(dids, as_of)
    # include deliveries referenced by A/B arms even if outside the case scopes
    extra = {r["delivery_id"] for r in ab} - set(dids)
    if extra:
        more = [d for d in tools.get_deliveries_by_id(extra) if d["delivery_date"] <= as_of]
        deliveries += more
        dids += [d["delivery_id"] for d in more]
        o2, l2 = tools.get_outcome_reports([d["delivery_id"] for d in more], as_of)
        outcomes_vis += o2
        outcomes_later += l2
        s2, _ = tools.get_secondary_reports([d["delivery_id"] for d in more], metric, as_of)
        sec_vis += s2
    segments = tools.get_video_segments(dids, as_of)
    limits = tools.get_ad_limits(scope_ids, as_of)
    ad_ids = sorted({d["ad_id"] for d in deliveries} | {l["ad_id"] for l in limits})
    ads = tools.get_ads(ad_ids)
    campaign_ads = tools.get_campaign_ads(req["campaign_id"])
    for a in ads + campaign_ads:
        a["media"] = tools.media_info(a.get("media_path") or "")
    for s in segments:
        s["window"] = f'{tools.ms_to_ts(s["segment_start_ms"])}–{tools.ms_to_ts(s["segment_end_ms"])}'

    pack = {
        "request": req,
        "brief": tools.get_brief(req["campaign_id"]),
        "scopes": scopes,
        "deliveries": deliveries,
        "outcome_reports": outcomes_vis,
        "outcome_reports_after_cutoff": [
            {"report_id": r["report_id"], "delivery_id": r["delivery_id"], "event": r["event"], "reported_on": r["reported_on"]}
            for r in outcomes_later
        ],
        "secondary_reports": sec_vis,
        "other_secondary_reports": sec_other,
        "ad_limits": limits,
        "ab_tests": ab,
        "video_segments": segments,
        "ads": ads,
        "campaign_ads": campaign_ads,
    }
    pack["candidates"] = candidate_table(pack)
    return pack


def _latest_outcome(rows, delivery_id, event):
    rs = [r for r in rows if r["delivery_id"] == delivery_id and r["event"] == event]
    if not rs:
        return None
    return max(rs, key=lambda r: (r["reported_on"], r["report_id"]))


def _latest_sec(rows, delivery_id):
    rs = [r for r in rows if r["delivery_id"] == delivery_id]
    if not rs:
        return None
    return max(rs, key=lambda r: (r["reported_on"], r["report_id"]))


def delivery_metrics(pack, d):
    req = pack["request"]
    o = _latest_outcome(pack["outcome_reports"], d["delivery_id"], req["success_event"])
    s = _latest_sec(pack["secondary_reports"], d["delivery_id"])
    return o, s


def passes(value, op, limit):
    if value is None or limit is None:
        return None
    return value <= limit + 1e-9 if op == "<=" else value >= limit - 1e-9


def candidate_table(pack):
    req = pack["request"]
    op, limit = req["secondary_operator"], _f(req["secondary_limit_pct"])
    scope_by = {s["scope_id"]: s for s in pack["scopes"]}
    groups = defaultdict(list)
    for d in pack["deliveries"]:
        groups[(d["ad_id"], d["scope_id"])].append(d)
    out = []
    for (ad, sc), ds in sorted(groups.items()):
        spend = sum(d["spend_usd"] for d in ds)
        outcomes, o_status, o_refs, s_num, s_den, s_status, s_refs, notes = 0, "confirmed", [], 0, 0, "confirmed", [], []
        for d in ds:
            o, s = delivery_metrics(pack, d)
            if o is None:
                o_status = "unavailable"
            else:
                o_refs.append(o["report_id"])
                if o.get("measurement_definition"):
                    notes.append(f'{o["report_id"]}: {o["measurement_definition"]}')
                if o["count"] is None:
                    o_status = "pending" if o_status != "unavailable" else o_status
                else:
                    outcomes += o["count"]
            if s is None:
                s_status = "unavailable" if s_status == "confirmed" else s_status
            else:
                s_refs.append(s["report_id"])
                if s["numerator"] is None:
                    if s_status == "confirmed":
                        s_status = "pending"
                elif not s["denominator"]:
                    s_status = "unavailable"
                else:
                    s_num += s["numerator"]
                    s_den += s["denominator"]
        cpa = round(spend / outcomes, 2) if o_status == "confirmed" and outcomes else None
        rate = round(100 * s_num / s_den, 2) if s_status == "confirmed" and s_den else None
        sc_row = scope_by.get(sc, {})
        out.append({
            "ad_id": ad, "scope_id": sc, "delivery_ids": [d["delivery_id"] for d in ds],
            "region": sc_row.get("region"), "audience": sc_row.get("audience"),
            "age_band": sc_row.get("age_band"), "os": sc_row.get("os"), "language": sc_row.get("language"),
            "scope_eligible": sc_row.get("eligible"), "scope_cap": sc_row.get("max_spend_usd"),
            "spend_usd": round(spend, 2), "clicks": sum(d["clicks"] for d in ds),
            "impressions": sum(d["impressions"] for d in ds),
            "outcomes": outcomes if o_status == "confirmed" else None, "outcome_status": o_status,
            "cost_per_outcome": cpa, "outcome_refs": o_refs, "measurement_notes": notes,
            "secondary_num": s_num if s_status == "confirmed" else None,
            "secondary_den": s_den if s_status == "confirmed" else None,
            "secondary_rate_pct": rate, "secondary_status": s_status, "secondary_refs": s_refs,
            "meets_limit": passes(rate, op, limit) if s_status == "confirmed" else None,
        })
    return out
