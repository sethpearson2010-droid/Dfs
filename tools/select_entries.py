#!/usr/bin/env python3
"""Pick a diverse final entry list from one or more built lineup pools.

The builder can emit 150 lineups that are near-duplicates of each other;
this is the step between "pool" and "what you actually enter". It ranks by
a projection/ceiling blend, then greedily keeps a lineup only if it:
  * shares at most --max-overlap players with every lineup already kept,
  * keeps each player under --max-exposure appearances (DST included),
  * keeps each QB under --max-qb appearances,
  * has a DST that does not face any offensive player on the roster.

Usage:
  python3 tools/select_entries.py --lineups out1/lineups.json out2/lineups.json \
      --players out1/players.json -n 20 --out entries.csv
"""
import argparse
import collections
import csv
import json
import sys


def _load_list(path, key):
    data = json.load(open(path))
    return data if isinstance(data, list) else data.get(key, data)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--lineups", nargs="+", required=True, help="one or more lineups.json files")
    ap.add_argument("--players", nargs="+", required=True, help="players.json file(s), used for opponent lookup")
    ap.add_argument("-n", type=int, default=20, help="how many lineups to keep")
    ap.add_argument("--proj-weight", type=float, default=0.5, help="weight on projection; ceiling gets 1 minus this")
    ap.add_argument("--max-overlap", type=int, default=5, help="max players shared with any kept lineup")
    ap.add_argument("--max-exposure", type=int, default=None, help="max appearances per player (default: ~35%% of -n, min 3)")
    ap.add_argument("--max-qb", type=int, default=None, help="max appearances per QB (default: same as max-exposure)")
    ap.add_argument("--out", default=None, help="CSV path (prints a table either way)")
    args = ap.parse_args()

    max_exp = args.max_exposure or max(3, round(args.n * 0.35))
    max_qb = args.max_qb or max_exp

    opp = {}
    for p in args.players:
        for x in _load_list(p, "players"):
            opp[x["player_name"]] = (x.get("opponent") or "").upper()

    pool, seen = [], set()
    for path in args.lineups:
        for lin in _load_list(path, "lineups"):
            if "slots" not in lin:
                continue
            key = frozenset(s["player_name"] for s in lin["slots"])
            if key in seen:
                continue
            seen.add(key)
            dst = next(s for s in lin["slots"] if s["slot"] == "D")
            if any(opp.get(s["player_name"], "") == dst["team"].upper() for s in lin["slots"] if s["slot"] != "D"):
                continue  # DST opposes one of our own players
            lin["_names"] = key
            lin["_blend"] = args.proj_weight * lin["projected_points"] + (1 - args.proj_weight) * lin["ceiling_points"]
            pool.append(lin)
    pool.sort(key=lambda l: -l["_blend"])

    kept, exp, qbs = [], collections.Counter(), collections.Counter()
    for lin in pool:
        if any(len(lin["_names"] & k["_names"]) > args.max_overlap for k in kept):
            continue
        if any(exp[n] >= max_exp for n in lin["_names"]):
            continue
        qb = next(s["player_name"] for s in lin["slots"] if s["slot"] == "QB")
        if qbs[qb] >= max_qb:
            continue
        kept.append(lin)
        exp.update(lin["_names"])
        qbs[qb] += 1
        if len(kept) == args.n:
            break

    print(f"{len(pool)} candidate lineups after DST filter -> kept {len(kept)} (max overlap {args.max_overlap}, max exposure {max_exp})", file=sys.stderr)
    order = ["QB", "RB1", "RB2", "WR1", "WR2", "WR3", "TE", "FLEX", "D"]
    rows = []
    for i, lin in enumerate(kept, 1):
        m = {s["slot"]: s["player_name"] for s in lin["slots"]}
        rows.append([i] + [m[k] for k in order] + [lin["total_salary"], round(lin["projected_points"], 1), round(lin["ceiling_points"], 1)])
    header = ["#", "QB", "RB", "RB", "WR", "WR", "WR", "TE", "FLEX", "DEF", "Salary", "Proj", "Ceil"]
    w = csv.writer(open(args.out, "w", newline="")) if args.out else None
    if w:
        w.writerow(header)
        w.writerows(rows)
    for r in rows:
        print(" | ".join(str(x) for x in r))


if __name__ == "__main__":
    main()
