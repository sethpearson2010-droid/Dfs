#!/usr/bin/env python3
"""Backtest helpers: rebuild what the model knew before a week, then score
built lineups against what actually happened.

1) Populate a full cache by running the model once with --cache-dir FULL
   (it saves the nflverse CSVs there).
2) Make a pre-game cache for week W:
     python3 tools/backtest.py make-cache --full FULL --through 10 --out /tmp/cache10
   (keeps weeks 1..10 of 2026, so builds against it behave like pre-Week-11)
3) Build with that cache and the week's salary file:
     python3 -m nfl_dfs.main --season 2026 --salary-csv week11.csv --cache-dir /tmp/cache10 \
         --num-lineups 150 --risk-scale 8 --stack-first --skip-redzone --output /tmp/bt11/players.json
4) Score against the real results (offense only, nflverse PPR points; they run a few
   points under FanDuel's half-PPR, so compare to the winner's offense-only score):
     python3 tools/backtest.py score --full FULL --week 11 --lineups /tmp/bt11/lineups.json --winner 210
"""
import argparse
import csv
import json
import os
import shutil
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from nfl_dfs.name_matching import normalize_name  # noqa: E402


def make_cache(a):
    os.makedirs(a.out, exist_ok=True)
    for name, season_col, week_col, type_col in (
        ("stats_player_week_2026.csv", "season", "week", "season_type"),
        ("stats_team_week_2026.csv", "season", "week", "season_type"),
        ("snap_counts_2026.csv", "season", "week", "game_type"),
    ):
        src = os.path.join(a.full, name)
        if not os.path.exists(src):
            print(f"skip (missing): {src}")
            continue
        rows = list(csv.DictReader(open(src)))
        with open(os.path.join(a.out, name), "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            kept = 0
            for r in rows:
                if r[type_col] == "REG" and int(r[week_col]) > a.through:
                    continue
                w.writerow(r)
                kept += 1
        print(f"{name}: kept {kept} of {len(rows)} rows (through week {a.through})")
    for name in ("games.csv", "stats_player_week_2025.csv"):
        src = os.path.join(a.full, name)
        if os.path.exists(src):
            shutil.copy(src, a.out)


def score(a):
    pts = {}
    for r in csv.DictReader(open(os.path.join(a.full, "stats_player_week_2026.csv"))):
        if r["season_type"] == "REG" and int(r["week"]) == a.week:
            pts[normalize_name(r["player_display_name"])] = float(r["fantasy_points_ppr"] or 0)
    data = json.load(open(a.lineups))
    lineups = [l for l in (data if isinstance(data, list) else data.get("lineups", data)) if "slots" in l]
    scores, unmatched = [], 0
    for l in lineups:
        s = 0.0
        for slot in l["slots"]:
            if slot["slot"] == "D":
                continue
            # FanDuel says "Kyle Pitts Sr.", nflverse says "Kyle Pitts"
            name = normalize_name(slot["player_name"])
            if name in pts:
                s += pts[name]
            else:
                unmatched += 1  # did not play / no stat line: counts as 0
        scores.append(s)
    scores.sort(reverse=True)
    print(f"lineups scored: {len(scores)}   unmatched player slots: {unmatched}")
    print(f"best {scores[0]:.1f}   top-10 avg {statistics.mean(scores[:10]):.1f}   avg {statistics.mean(scores):.1f}")
    if a.winner:
        print(f"best = {scores[0] / a.winner:.0%} of winner ({a.winner});  "
              f">=85%: {sum(s >= .85 * a.winner for s in scores)}   >=90%: {sum(s >= .9 * a.winner for s in scores)}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("make-cache", help="truncate a full cache to weeks 1..N")
    m.add_argument("--full", required=True)
    m.add_argument("--through", type=int, required=True)
    m.add_argument("--out", required=True)
    m.set_defaults(fn=make_cache)
    s = sub.add_parser("score", help="score lineups.json against real results")
    s.add_argument("--full", required=True, help="dir holding the full stats_player_week_2026.csv")
    s.add_argument("--week", type=int, required=True)
    s.add_argument("--lineups", required=True)
    s.add_argument("--winner", type=float, default=None, help="winner's offense-only score for the % comparison")
    s.set_defaults(fn=score)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
