"""
CLI entry point.

Usage:
    # the normal way to run this: pick a risk level (1-10, 1=safest,
    # 10=riskiest) and a lineup count — every lineup in the batch is
    # built at EXACTLY that one risk level, no blending, no
    # auto-derived count. Risk level and count are fully independent.
    python -m nfl_dfs.main --season 2026 --salary-csv fanduel.csv --risk-scale 5 --num-lineups 50

    # single lineup (num-lineups defaults to 1)
    python -m nfl_dfs.main --season 2026 --salary-csv fanduel.csv --risk-scale 8

    # explicit opt-in only: one lineup at each of 5 preset risk levels,
    # for a quick look across the cash-to-GPP spectrum
    python -m nfl_dfs.main --season 2026 --salary-csv fanduel.csv --explore

The --salary-csv step is the one manual part of the pipeline (FanDuel
has no public salary API) — everything else (nflverse stats,
schedule, vulnerability, pace, red zone data) runs automatically.
"""

from __future__ import annotations

import argparse

from nfl_dfs.data.nflverse import NflverseDataSource
from nfl_dfs.lineup_builder import DEFAULT_MAX_SALARY_LEFTOVER, MAX_LINEUPS
from nfl_dfs.name_matching import normalize_name
from nfl_dfs.pipeline import DfsPipeline, label_for_risk


def _parse_include_players(raw: str) -> tuple[list[str], dict[str, int]]:
    """'Jayden Daniels:20, Fernando Mendoza' -> (['Jayden Daniels',
    'Fernando Mendoza'], {'jayden daniels': 20}). The ':N' suffix is
    optional per-player — only used for --num-lineups > 1, to lock a
    forced player into N of the batch's lineups instead of all of
    them. A malformed suffix (non-numeric) is treated as part of the
    name rather than silently dropped."""
    names: list[str] = []
    counts: dict[str, int] = {}
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        if ":" in entry:
            name_part, _, count_part = entry.rpartition(":")
            name_part = name_part.strip()
            try:
                counts[normalize_name(name_part)] = int(count_part.strip())
                names.append(name_part)
                continue
            except ValueError:
                pass  # not a valid "Name:Count" — fall through and treat the whole entry as a plain name
        names.append(entry)
    return names, counts


def parse_cores(raw_cores: list[str]) -> list[tuple[list[str], int]]:
    """['A, B, C: 30'] -> [(['A','B','C'], 30)]. No ':N' means 10 lineups."""
    cores: list[tuple[list[str], int]] = []
    for raw in raw_cores:
        text = raw.strip()
        if not text:
            continue
        count = 10
        if ":" in text:
            head, _, tail = text.rpartition(":")
            if tail.strip().isdigit():
                text, count = head, int(tail.strip())
        names = [n.strip() for n in text.split(",") if n.strip()]
        if names:
            cores.append((names, max(1, count)))
    return cores


def _split_names(value: str | None) -> list[str] | None:
    if not value:
        return None
    names = [n.strip() for n in value.split(",") if n.strip()]
    return names or None


def _parse_caps(value: str | None) -> dict[str, tuple[str, float]] | None:
    """'A:15%, B:3' -> {'A': ('pct', 0.15), 'B': ('n', 3)}"""
    if not value:
        return None
    caps: dict[str, tuple[str, float]] = {}
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        name, _, limit = part.rpartition(":")
        name, limit = name.strip(), limit.strip()
        if not name or not limit:
            raise SystemExit(f"--cap entry '{part}' must look like 'Name:5' or 'Name:20%'")
        try:
            caps[name] = ("pct", float(limit[:-1]) / 100) if limit.endswith("%") else ("n", float(int(limit)))
        except ValueError:
            raise SystemExit(f"--cap entry '{part}': limit must be a whole number or a percentage")
    return caps or None


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the FanDuel DFS vulnerability/value/lineup pipeline.")
    parser.add_argument("--season", type=int, required=True, help="Season year, e.g. 2026")
    parser.add_argument("--salary-csv", required=True, help="Path to the FanDuel salary CSV export")
    parser.add_argument("--output", default="output/players.json", help="Where to write the JSON output")
    parser.add_argument(
        "--cache-dir",
        default=None,
        help="Optional local cache dir for downloaded nflverse CSVs (speeds up repeated local runs)",
    )
    parser.add_argument(
        "--risk-scale",
        type=int,
        default=5,
        choices=range(1, 11),
        metavar="1-10",
        help="1=safest/cash, 10=riskiest/max GPP (default 5). Every lineup built this run uses "
        "EXACTLY this risk level — no blending across levels, no effect on lineup count. "
        "Converts internally to risk_level=(scale-1)/9. Ignored if --explore is set.",
    )
    parser.add_argument(
        "--risk-level",
        type=float,
        default=None,
        help="Advanced: raw 0.0-1.0 risk level instead of --risk-scale. Takes priority over "
        "--risk-scale if both are set.",
    )
    parser.add_argument(
        "--num-lineups",
        type=int,
        default=1,
        help=f"How many lineups to build, all at --risk-scale (default 1). Capped at {MAX_LINEUPS}. "
        "This is completely independent of the risk level — e.g. --risk-scale 5 --num-lineups 50 "
        "builds 50 lineups that are ALL at risk level 5, not a spread across levels.",
    )
    parser.add_argument(
        "--explore",
        action="store_true",
        help="Explicit opt-in: build one lineup at each of 5 preset risk levels (cash through max "
        "GPP) instead of a batch at a single level. Ignores --risk-scale/--risk-level/--num-lineups.",
    )
    parser.add_argument(
        "--risk-levels",
        default=None,
        help="Advanced, only used with --explore: comma-separated risk levels 0.0-1.0 instead of "
        "the default 5-point spread, e.g. '0,0.5,1'.",
    )
    parser.add_argument(
        "--randomness",
        type=float,
        default=1.0,
        help="Multiplier on how differentiated a multi-lineup GPP batch is (default 1.0). "
        ">1 for wilder/more varied batches, <1 for tighter ones, 0 to disable noise-driven "
        "diversity (only distinct local-search optima will differ).",
    )
    parser.add_argument(
        "--skip-redzone",
        action="store_true",
        help="Skip downloading play-by-play for red-zone metrics (faster; loses the WOPR/red-zone "
        "ceiling adjustment, the advanced_metrics in the output, and regression candidates).",
    )
    parser.add_argument(
        "--max-player-salary",
        type=int,
        default=None,
        help="Exclude any player priced above this from lineup consideration entirely "
        "(a punt/no-studs build constraint). Unset by default (no cap).",
    )
    parser.add_argument(
        "--max-salary-leftover",
        type=int,
        default=DEFAULT_MAX_SALARY_LEFTOVER,
        help=f"Push lineups to spend within this much of the $60,000 cap (default ${DEFAULT_MAX_SALARY_LEFTOVER}). "
        "Best-effort: if the pool can't support spending that close to the cap (e.g. combined with a "
        "low --max-player-salary), the actual leftover may exceed this rather than break the cap or fail "
        "outright. Pass a large number (e.g. 60000) to effectively disable this.",
    )
    parser.add_argument(
        "--exclude-players",
        default=None,
        help="Comma-separated player names to exclude from lineup building entirely, e.g. "
        "'Mitchell Trubisky,Christian McCaffrey'. Independent of the automatic injury exclusion "
        "(is_out) — use this for late-breaking news or a personal judgment call, regardless of "
        "whether FanDuel's own injury designation has caught up yet. Matches on a normalized, "
        "substring-tolerant basis, so 'Trubisky' alone is enough.",
    )
    parser.add_argument(
        "--mark-out",
        default=None,
        help="Comma-separated player names to treat as OUT, exactly as if the salary CSV's injury "
        "indicator said 'O' (e.g. after inactives are released). Unlike --exclude-players, this "
        "flows through the injury logic: a starting QB marked out auto-promotes his backup, and "
        "teammates get the usual injury-replacement boosts. Matches a normalized substring of the "
        "full name; the run prints what each name matched.",
    )
    parser.add_argument(
        "--clear-injury",
        default=None,
        help="Comma-separated player names whose injury indicator should be blanked (e.g. a "
        "Questionable player confirmed active). Same matching as --mark-out.",
    )
    parser.add_argument(
        "--cap",
        default=None,
        help="Per-player HARD exposure caps for a lineup batch, e.g. 'Rhamondre Stevenson:15%%, "
        "Ja\'Marr Chase:20'. A plain number is a max count of lineups; a %% is a share of the batch. "
        "Use this instead of --exclude-players to limit a chalky player without removing him "
        "(excluding many players can starve the builder). Names match a normalized substring.",
    )
    parser.add_argument(
        "--min-lineups",
        type=int,
        default=None,
        help="Exit with an error if fewer than this many lineups are built. The run always prints a "
        "warning when fewer than --num-lineups come out; this makes it a hard failure.",
    )
    parser.add_argument(
        "--stack-share",
        type=float,
        default=None,
        help="With --stack-first: the fraction (0-1) of lineups built around a planned stack "
        "(default 0.7). The rest are built freely, so 0.4 gives more non-stacked lineups. 0 disables "
        "planned stacks.",
    )
    parser.add_argument(
        "--include-players",
        default=None,
        help="Comma-separated player names to LOCK into every lineup, even if the model would "
        "otherwise zero them out (stale/is_out) — for a backup who's about to start due to an "
        "injury elsewhere, where the box scores don't reflect that yet. If they have real recent "
        "history it's used normally; if they have none at all, falls back to a rough "
        "position-average baseline rather than a hard 0. This is a real guarantee (assigned before "
        "any other selection happens), not just eligibility. For --num-lineups > 1, optionally "
        "append ':N' to a name (e.g. 'Jayden Daniels:20') to lock them into only N of the batch "
        "instead of all of it — omit the suffix to lock into every lineup. Same substring-tolerant "
        "matching as --exclude-players.",
    )
    parser.add_argument(
        "--lean-game",
        default=None,
        help="Comma-separated games to lean into, as TEAM@TEAM (e.g. 'CLE@NYJ' or 'CLE@NYJ,HOU@TEN'). "
        "For each, about 10%% of a GPP batch locks in a full game stack — the game's "
        "best-ceiling QB, his best teammate, and the best opposing bring-back — so a game the "
        "optimizer would otherwise ignore still gets stacked exposure. Ignored for single lineups.",
    )
    parser.add_argument(
        "--stack-first",
        action="store_true",
        help="Build ~70%% of a batch (--num-lineups > 1) around locked same-game stacks (QB + 2 "
        "teammates + 1 bring-back) from the 4 best shootout-environment games, rotating the "
        "pass-catchers; the rest of the batch stays free.",
    )
    parser.add_argument(
        "--use-news",
        action="store_true",
        help="Fetch ESPN's live injury feed and fold the more severe of (FanDuel, news) status into "
        "each player: Out/Doubtful/IR are excluded, Questionable gets the availability discount "
        "and exposure cap. Fail-soft if the feed is unreachable.",
    )
    parser.add_argument(
        "--simulate",
        action="store_true",
        help="Build a pool of ~3x candidates, simulate correlated player outcomes against a simulated "
        "field, and keep the --num-lineups that best maximise the chance at least one finishes top 1%%. "
        "Slower (about a minute).",
    )
    parser.add_argument(
        "--core",
        action="append",
        default=[],
        metavar='"NAME, NAME, ...: N"',
        help="Lock a hand-picked group of players together into N lineups (repeatable). Example: "
        '--core "Bo Nix, Courtland Sutton, Harold Fannin Jr., Jaylen Warren: 30". The optimizer fills the '
        "remaining slots. Needs --num-lineups > 1. Cores are applied first; --stack-first fills what is left.",
    )
    parser.add_argument(
        "--max-per-game",
        type=int,
        default=None,
        metavar="N",
        help="Hard cap: no lineup may hold more than N offensive players (DST excluded) from the same game. "
        "Needs --num-lineups > 1.",
    )
    args = parser.parse_args()
    print(f"DEBUG received --exclude-players = [{args.exclude_players}]")
    print(f"DEBUG received --include-players = [{args.include_players}]")

    if args.num_lineups > MAX_LINEUPS:
        print(f"--num-lineups capped at {MAX_LINEUPS} (requested {args.num_lineups})")
        args.num_lineups = MAX_LINEUPS

    risk_level = args.risk_level if args.risk_level is not None else (args.risk_scale - 1) / 9.0
    if args.risk_level is None:
        print(f"--risk-scale {args.risk_scale} -> risk_level={risk_level:.3f}")
    print(f"Building {args.num_lineups} lineup(s), all at risk_level={risk_level:.3f}")

    data_source = NflverseDataSource(cache_dir=args.cache_dir)
    pipeline = DfsPipeline(data_source)

    risk_levels = None
    if args.explore and args.risk_levels:
        levels = [float(x.strip()) for x in args.risk_levels.split(",")]
        risk_levels = {lvl: label_for_risk(lvl) for lvl in levels}

    exclude_players = None
    if args.exclude_players:
        exclude_players = [name.strip() for name in args.exclude_players.split(",") if name.strip()]
        print(f"Excluding: {', '.join(exclude_players)}")

    lean_games = None
    if args.lean_game and args.lean_game.strip():
        lean_games = []
        for token in args.lean_game.split(","):
            teams = [t.strip().upper() for t in token.replace("@", " ").replace("/", " ").replace("-", " ").split()]
            if len(teams) != 2:
                raise SystemExit(f"--lean-game entries must look like CLE@NYJ, got {token.strip()!r}")
            lean_games.append((teams[0], teams[1]))
        print(f"Leaning into: {', '.join('@'.join(g) for g in lean_games)}")
    include_players = None
    lock_target_counts = None
    if args.include_players:
        include_players, lock_target_counts = _parse_include_players(args.include_players)
        if lock_target_counts:
            counts_desc = ", ".join(f"{name} x{count}" for name, count in lock_target_counts.items())
            print(f"Force-including: {', '.join(include_players)} (partial lock counts: {counts_desc})")
        else:
            print(f"Force-including: {', '.join(include_players)}")

    pipeline.run(
        season=args.season,
        salary_csv_path=args.salary_csv,
        output_path=args.output,
        risk_levels=risk_levels,
        single_risk_level=risk_level,
        num_lineups=args.num_lineups,
        randomness=args.randomness,
        skip_redzone=args.skip_redzone,
        max_player_salary=args.max_player_salary,
        max_salary_leftover=args.max_salary_leftover,
        explore=args.explore,
        exclude_players=exclude_players,
        include_players=include_players,
        lock_target_counts=lock_target_counts,
        lean_games=lean_games,
        stack_first=args.stack_first,
        use_news=args.use_news,
        simulate=args.simulate,
        cores=parse_cores(args.core),
        max_per_game=args.max_per_game,
        stack_share=args.stack_share,
        player_caps=_parse_caps(args.cap),
        min_lineups=args.min_lineups,
        mark_out=_split_names(args.mark_out),
        clear_injury=_split_names(args.clear_injury),
    )

    print(f"Done. Wrote player values to {args.output}")


if __name__ == "__main__":
    main()
