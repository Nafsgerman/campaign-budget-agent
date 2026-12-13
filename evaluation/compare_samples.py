"""Dev check: run the agent's deterministic core on the sample requests and
compare allocations with the worked plans."""
import csv
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent.evidence import build_pack  # noqa: E402
from agent.solver import solve  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


def norm(a):
    return sorted((x["ad_variant_id"], x["scope"]["scope_id"], round(float(x["allocation_usd"]))) for x in a)


def main():
    reqs = {r["case_id"]: r for r in csv.DictReader(open(ROOT / "dataset/sample_marketing_requests.csv"))}
    gold = list(csv.DictReader(open(ROOT / "dataset/sample_output.csv")))
    ok = 0
    for g in gold:
        r = reqs[g["case_id"]]
        res = solve(build_pack(r))
        got, exp = norm(res["allocations"]), norm(json.loads(g["allocations_json"]))
        hit = got == exp
        ok += hit
        if not hit or "-v" in sys.argv:
            print(("OK  " if hit else "MISS"), g["case_id"], r["objective"], "\n  got", got, "\n  exp", exp, "\n  Q:", r["question"][:300])
    print(f"{ok}/{len(gold)} exact allocation matches")


if __name__ == "__main__":
    main()
