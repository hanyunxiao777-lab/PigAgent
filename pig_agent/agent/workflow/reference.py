"""决策复算。独立于生产工具，用基准群原始估计值和有理数核对。"""
from collections import Counter
from fractions import Fraction
from math import ceil, floor, fsum, isclose, sqrt


def index_check(result, args):
    groups = args["cohorts"]["cohorts"]
    scales = {}
    for code, weight in args["weights"].items():
        estimates = args["evaluations"][code]["estimates"]
        values = [estimates[k] for k in groups["index_base"] if estimates.get(k) is not None]
        center = fsum(values) / len(values)
        sd = sqrt(fsum((v-center)**2 for v in values)/(len(values)-args.get("ddof",1)))
        scales[code] = weight/sd
    expected = {}
    for animal in groups["candidate"]:
        terms = [args["evaluations"][k]["estimates"].get(animal) for k in scales]
        if None not in terms:
            expected[animal] = fsum(x*w for x,w in zip(terms, scales.values()))
    if expected.keys() != result["index_scores"].keys():
        return False
    for key,value in expected.items():
        if not isclose(value, result["index_scores"][key], abs_tol=1e-9):
            return False
    order = sorted(expected, key=lambda a: result["ranks"][a])
    return sorted(result["ranks"].values()) == list(range(1,len(order)+1)) and all(
        expected[a] >= expected[b] - 1e-9 for a,b in zip(order,order[1:]))


def rounded(base, rate, mode):
    text = str(rate)
    n = base * Fraction(text.rstrip("%")) / (100 if text.endswith("%") else 1)
    return {"up":ceil(n), "down":floor(n), "nearest":floor(n+Fraction(1,2))}[mode]


def replacements_check(result, args):
    counts = Counter(row.get(args.get("group_by","sex")) or "未知"
                     for row in args["core"]["core_metrics"].values())
    expected = {k:rounded(counts[k],v,args["rounding"]) for k,v in args["rates"].items()}
    return ({k:v["replacements"] for k,v in result["groups"].items()} == expected and
            (not args.get("aggregate") or result["total"] == sum(expected.values())))


def selection_check(result, args):
    pigs = args["dataset"]["pigs"]
    counts = Counter(pigs[k]["info"].get("sex","未知") for k in result["candidate_ids"])
    selected = Counter(pigs[k]["info"].get("sex","未知") for k in result["selected"])
    quotas = args.get("quotas") or {}
    if args.get("rates") and args.get("rounding"):
        quotas = {k:rounded(counts[k],v,args["rounding"]) for k,v in args["rates"].items()}
    return counts == result["denominators"] and result["targets"] == quotas and all(
        selected[k] <= v and v-selected[k] == result["unfilled"][k] for k,v in quotas.items())
