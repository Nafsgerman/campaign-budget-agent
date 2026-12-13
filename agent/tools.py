"""Evidence-retrieval tools. Every function respects the request's `as_of` cutoff
and returns plain dicts carrying source IDs so the planner can cite them."""
from __future__ import annotations

import csv
import functools
import os
import re
import sqlite3
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA = Path(os.environ.get("DATASET_DIR", ROOT / "dataset"))


def _q(db: str, sql: str, args=()):
    con = sqlite3.connect(DATA / db)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, args)]
    finally:
        con.close()


def _in(ids):
    ids = list(ids)
    return ",".join("?" * len(ids)) or "''", ids


# ---------------------------------------------------------------- requests
def load_requests(path: Path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


# ---------------------------------------------------------------- briefs
@functools.lru_cache(maxsize=None)
def _brief_index():
    idx = {}
    for p in (DATA / "campaign_briefs").glob("*.md"):
        txt = p.read_text(encoding="utf-8")
        m = re.search(r"campaign_\d+", txt)
        if m:
            idx[m.group(0)] = (p.name, txt)
    return idx


def get_brief(campaign_id: str):
    name, txt = _brief_index().get(campaign_id, (None, ""))
    return {"source_id": campaign_id, "file": name, "text": txt}


# ---------------------------------------------------------------- scopes
def get_case_scopes(case_id: str):
    return _q("case_scopes.sqlite", "select * from case_scopes where case_id=?", (case_id,))


def get_scopes(scope_ids):
    ph, a = _in(scope_ids)
    return _q("case_scopes.sqlite", f"select * from case_scopes where scope_id in ({ph})", a)


# ---------------------------------------------------------------- ads
def get_ads(ad_ids):
    ph, a = _in(ad_ids)
    return _q("ads.sqlite", f"select * from ads where ad_id in ({ph})", a)


def get_campaign_ads(campaign_id):
    return _q("ads.sqlite", "select * from ads where campaign_id=?", (campaign_id,))


# ---------------------------------------------------------------- deliveries
def get_deliveries(scope_ids, as_of):
    ph, a = _in(scope_ids)
    return _q(
        "delivery_report.sqlite",
        f"select * from delivery_report where scope_id in ({ph}) and delivery_date<=? order by delivery_date",
        a + [as_of],
    )


def get_deliveries_by_id(delivery_ids):
    ph, a = _in(delivery_ids)
    return _q("delivery_report.sqlite", f"select * from delivery_report where delivery_id in ({ph})", a)


# ---------------------------------------------------------------- outcomes
def get_outcome_reports(delivery_ids, as_of):
    """All outcome/funnel snapshots published by the cutoff, plus a note of any
    snapshots published after the cutoff (never used for the decision)."""
    ph, a = _in(delivery_ids)
    rows = _q("outcome_reports.sqlite", f"select * from outcome_reports where delivery_id in ({ph})", a)
    visible = [r for r in rows if r["reported_on"] <= as_of]
    later = [r for r in rows if r["reported_on"] > as_of]
    return visible, later


def latest_by(rows, keys):
    best = {}
    for r in rows:
        k = tuple(r[x] for x in keys)
        if k not in best or (r["reported_on"], r.get("report_id", "")) > (best[k]["reported_on"], best[k].get("report_id", "")):
            best[k] = r
    return best


def get_secondary_reports(delivery_ids, metric, as_of):
    ph, a = _in(delivery_ids)
    rows = _q(
        "secondary_reports.sqlite",
        f"select * from secondary_reports where delivery_id in ({ph})",
        a,
    )
    vis = [r for r in rows if r["reported_on"] <= as_of]
    return [r for r in vis if r["metric"] == metric], [r for r in vis if r["metric"] != metric]


# ---------------------------------------------------------------- limits
def get_ad_limits(scope_ids, as_of):
    ph, a = _in(scope_ids)
    rows = _q("ad_limits.sqlite", f"select * from ad_limits where scope_id in ({ph})", a)
    return [r for r in rows if r["reported_on"] <= as_of]


# ---------------------------------------------------------------- comparisons
def get_ab_tests(delivery_ids, as_of):
    ph, a = _in(delivery_ids)
    rows = _q("ab_tests.sqlite", f"select * from ab_tests where delivery_id in ({ph})", a)
    comp_ids = {r["comparison_id"] for r in rows}
    if not comp_ids:
        return []
    ph2, a2 = _in(comp_ids)
    full = _q("ab_tests.sqlite", f"select * from ab_tests where comparison_id in ({ph2})", a2)
    return [r for r in full if r["reported_on"] <= as_of]


def get_video_segments(delivery_ids, as_of):
    ph, a = _in(delivery_ids)
    rows = _q(
        "video_segment_metrics.sqlite",
        f"select * from video_segment_metrics where delivery_id in ({ph}) order by delivery_id, segment_start_ms",
        a,
    )
    return [r for r in rows if r["reported_on"] <= as_of]


# ---------------------------------------------------------------- media
def media_info(media_path: str):
    p = DATA / media_path if media_path else None
    if not p or not p.exists():
        return {"path": media_path, "exists": False}
    return {"path": media_path, "exists": True, "bytes": p.stat().st_size, "kind": p.suffix.lower().lstrip(".")}


def ms_to_ts(ms: int) -> str:
    s, rem = divmod(ms, 1000)
    out = f"{s // 60:02d}:{s % 60:02d}"
    if rem:
        out += ("." + f"{rem:03d}").rstrip("0")
    return out
