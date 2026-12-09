"""
Joins this week's FanDuel salaries with matchup vulnerability, game
script, pace, and each player's own recent scoring to produce a
projection and value score.

Phase-1 projection model combines three independent multipliers
(vulnerability, game script, pace) on top of a recent-average
baseline — deliberately simple so the pipeline is correct end to end.
Swap _project() for a fancier model later without touching upstream
code.
"""

from __future__ import annotations

import statistics
from collections import defaultdict

from nfl_dfs.models import (
    AdvancedMetrics,
    GameContext,
    PaceProfile,
    PlayerValue,
    Position,
    SalaryEntry,
    VulnerabilityScore,
    WeeklyStatLine,
)
from nfl_dfs.name_matching import PlayerNameMatcher, normalize_name
from nfl_dfs.salary import OUT_INJURY_STATUSES

# how much the opponent's vulnerability shifts the projection, as a
# fraction of the league-average points allowed at that position.
# Lowered from 0.50 (previously raised from an original 0.35) after a
# real backtest against 4 logged GPP-winning lineups (31 player-weeks,
# using only data available before each player's winning week — no
# lookahead): matchup_ratio vs. actual points scored correlated at
# -0.34, i.e. mildly NEGATIVE, not positive. Concrete cases: Jahmyr
# Gibbs' 37.9-point week came against the single toughest RB matchup
# in the whole sample; Kenneth Walker III's 33.4 came against a
# below-average matchup; meanwhile Luther Burden III got the best WR
# matchup in the sample and busted for 4.7. The players who actually
# win these contests tend to be high-volume/talented players who
# produce regardless of matchup, not matchup-driven plays. Recent
# target share, by contrast, correlated at +0.49 in the same backtest
# — the strongest signal tested — so vulnerability is cut well below
# its original 0.35, not just back to it. Revisit once more weeks are
# logged (gpp_winners.json) and the sample is larger than 4 weeks.
VULNERABILITY_WEIGHT = 0.15

# how much a team's implied total (vs. league-average implied total)
# shifts the projection.
GAME_SCRIPT_WEIGHT = 0.35
LEAGUE_AVG_IMPLIED_TOTAL = 22.0  # rough long-run NFL team scoring average

# how much a team's play volume (vs. league-average plays/game) shifts
# the projection — the "pace" signal, distinct from game script.
PACE_WEIGHT = 0.22

# no single matchup signal can swing a projection more than this much
# on its own, however extreme the underlying differential — see
# _project's cap application for why this is needed independent of
# the multi-signal stacking fix.
MULTIPLIER_SWING_CAP = 0.35

# floor/ceiling are built from each player's own recent game-to-game
# standard deviation. Ceiling gets a bigger multiplier than floor
# loses — DFS upside is asymmetric (points are bounded at 0 below but
# effectively unbounded above on a big game).
FLOOR_STDEV_MULTIPLIER = 1.0

# coefficient of variation (scaled MAD / point projection) thresholds
# for a plain-language consistency label — normalized so a $4,000
# player and a $9,000 player are compared on relative volatility, not
# raw point range. This is additive, not a replacement for the
# floor/ceiling numbers: it doesn't change any existing projection,
# just adds an explicit probability-flavored read on how much trust
# to put in the point estimate for THIS player specifically.
CONSISTENT_CV_THRESHOLD = 0.35
BOOM_BUST_CV_THRESHOLD = 0.70
CEILING_STDEV_MULTIPLIER = 1.5
# empirical per-position ceiling cap (see _build_position_ceiling_caps)
CEILING_CAP_PERCENTILE = 0.99
CEILING_CAP_MIN_GAME_POINTS = 5.0
CEILING_CAP_MIN_SAMPLES = 100
CEILING_TO_PROJECTION_CAP = 3.0  # ceiling can't exceed 3x the point projection, however wide the raw spread estimate
RECENT_FORM_WINDOW = 5
MAD_CONSISTENCY_CONSTANT = 1.4826

# a player whose most recent recorded stat line is more than this many
# weeks behind the latest week in the dataset is treated as likely
# inactive/not currently starting (injury, benching, role change) and
# gets zeroed out entirely, regardless of how good their older numbers
# look. Without this, a player who got hurt in Week 5 and hasn't played
# since would still show up with a perfectly reasonable-looking "recent
# average" computed from Weeks 1-5, since there's simply no newer data
# to reflect that they're no longer playing.
STALE_WEEK_THRESHOLD = 2

# a QB whose most recent game shows less than this share of the
# team's offensive snaps almost certainly wasn't the full-game starter
# that week — see _is_backup_qb for the real case this catches
# (a backup who filled in for a multi-week injury, then reverted to
# the bench once the real starter returned, but still technically has
# a recent stat line so the staleness gate alone doesn't catch it).
STARTER_SNAP_THRESHOLD = 0.5

# WOPR (target share + air yards share, nflverse-computed) and red
# zone touch share are earned-opportunity signals, distinct from raw
# scoring average. Applied to CEILING ONLY, not the point projection —
# a player's recent average already implicitly reflects their usage,
# so re-biasing the mean by the same usage data would double-count it.
# What usage share adds beyond the mean is upside conviction: a player
# whose role is real (high WOPR/red-zone share) but whose recent
# points lag due to TD variance has more true ceiling than the raw
# average alone suggests.
#
# Raised from 0.20 after the same backtest that cut
# VULNERABILITY_WEIGHT (see that constant's comment): recent target
# share was the strongest signal tested against the 4 logged
# GPP-winning lineups, correlating +0.49 with actual points scored —
# clearly stronger than matchup vulnerability's -0.34. wopr_rel/rz_rel
# are already clamped to [-1, 1] before this weight is applied, so the
# multiplier stays bounded ([1-WEIGHT, 1+WEIGHT]) however large the
# weight gets — no separate swing cap needed the way vulnerability
# required one. Sample is still only 4 weeks; revisit as more weeks
# are logged.
OPPORTUNITY_CEILING_WEIGHT = 0.35

# Team defenses don't appear as individual "players" in nflverse's
# per-player stats (there's no per-player row for a DST unit), so name
# matching against weekly_stats will never find one. Rather than let
# every DST come back unmatched — which would leave the FanDuel D slot
# with zero legal candidates and break lineup building entirely — DST
# gets its own simple heuristic: a flat baseline, adjusted by how much
# the *opposing offense* is implied to score against it. This is a
# known-rough approximation (see README) since it ignores actual
# defensive stats (sacks, takeaways, def TDs) entirely.
DST_BASELINE_PROJECTION = 7.5
DST_OPPONENT_TOTAL_WEIGHT = 0.4
DST_FLOOR_SPREAD = 3.0  # DST scoring is binary/spiky (pick-six, safety), so a wide, flat spread
DST_CEILING_SPREAD = 6.0


class ValueCalculator:
    def __init__(
        self,
        vulnerability_scores: dict[tuple[str, Position], VulnerabilityScore],
        weekly_stats: list[WeeklyStatLine],
        game_contexts: dict[tuple[str, str], GameContext] | None = None,
        pace_profiles: dict[str, PaceProfile] | None = None,
        advanced_metrics: dict[str, AdvancedMetrics] | None = None,
        snap_counts: dict[str, list[tuple[int, float]]] | None = None,
    ) -> None:
        self._vulnerability = vulnerability_scores
        self._game_contexts = game_contexts or {}
        self._pace_profiles = pace_profiles or {}
        self._advanced_metrics = advanced_metrics or {}
        self._recent_player_avg = self._build_player_averages(weekly_stats)
        self._recent_game_log = self._build_recent_game_logs(weekly_stats)
        self._recent_player_stdev = self._build_player_stdevs(weekly_stats)
        self._last_played_week = self._build_last_played_week(weekly_stats)
        self._max_week_overall = max((line.week for line in weekly_stats), default=0)
        self._real_season_has_started = any(line.week > 0 for line in weekly_stats)
        self._league_avg_by_position = self._build_league_averages()
        self._league_avg_plays = self._build_league_avg_plays()
        self._name_to_id = self._build_name_to_id(weekly_stats)
        self._league_avg_wopr_by_position, self._league_avg_rz_share_by_position = (
            self._build_league_avg_opportunity(weekly_stats)
        )
        self._recent_snap_pct_by_normalized_name = self._build_recent_snap_pcts(snap_counts or {})
        self._league_avg_scoring_by_position = self._build_league_avg_scoring_by_position(weekly_stats)
        self._position_ceiling_cap = self._build_position_ceiling_caps(weekly_stats)
        self._force_include_normalized: set[str] = set()
        self._injury_replacement_normalized: set[str] = set()
        self._name_matcher = PlayerNameMatcher(known_names=list(self._recent_player_avg.keys()))

    def build(
        self,
        salaries: list[SalaryEntry],
        force_include: list[str] | None = None,
        injury_replacement_qbs: list[str] | None = None,
    ) -> list[PlayerValue]:
        """`force_include` is --include-players: a deliberate, known
        choice, LOCKED into every lineup of a batch by lineup_builder.
        `injury_replacement_qbs` gets the same is_stale/is_out bypass
        and fallback-projection treatment (see _value_one) but is
        deliberately NOT locked — it's a heuristic guess (auto-detected
        from real injury data) that should compete on its own merits,
        not guarantee 100% exposure across a batch. See
        PlayerValue.is_injury_replacement_qb."""
        self._force_include_normalized = {normalize_name(name) for name in (force_include or []) if name.strip()}
        self._injury_replacement_normalized = {
            normalize_name(name) for name in (injury_replacement_qbs or []) if name.strip()
        }
        values = [self._value_one(entry) for entry in salaries]
        if force_include:
            matched = [v.player_name for v in values if v.force_included]
            print(f"--include-players requested {force_include}, matched: {matched or '(none)'}")
        return sorted(values, key=lambda v: v.value_score, reverse=True)

    # ------------------------------------------------------------------

    def _value_one(self, entry: SalaryEntry) -> PlayerValue:
        if entry.position == Position.DST:
            return self._value_dst(entry)

        is_out = entry.injury_status.upper() in OUT_INJURY_STATUSES
        is_forced = normalize_name(entry.player_name) in self._force_include_normalized
        is_injury_replacement = normalize_name(entry.player_name) in self._injury_replacement_normalized
        # both force_include and injury_replacement bypass the hard
        # is_out/is_stale zero-outs and get the same fallback
        # projection treatment below — the difference between them is
        # NOT projection quality, it's whether lineup_builder locks
        # them into every lineup (force_included only; see that
        # field's docstring on PlayerValue).
        bypass_hard_zero = is_forced or is_injury_replacement
        if is_out and not bypass_hard_zero:
            # FanDuel's own injury designation says this player isn't
            # realistically playing (Out, IR, suspended, etc.) — this
            # is a direct, authoritative signal, more reliable than the
            # staleness heuristic below for whatever this week's actual
            # status is (staleness only knows about past games, not
            # this week's injury report).
            return PlayerValue(
                player_name=entry.player_name,
                position=entry.position,
                team=entry.team,
                opponent=entry.opponent,
                salary=entry.salary,
                projection=0.0,
                matchup_vulnerability=None,
                game_context=None,
                pace_profile=None,
                name_match_quality="exact",
                base_projection=0.0,
                floor_projection=0.0,
                ceiling_projection=0.0,
                fanduel_id=entry.fanduel_id,
                injury_status=entry.injury_status,
                injury_details=entry.injury_details,
                is_out=True,
                force_included=is_forced,
                is_injury_replacement_qb=is_injury_replacement,
            )

        vuln = self._vulnerability.get((entry.opponent, entry.position))
        game_context = self._game_contexts.get((entry.team, entry.opponent))
        pace_profile = self._pace_profiles.get(entry.team)

        name_match = self._name_matcher.match(entry.player_name)
        canonical_name = name_match.canonical_name
        is_stale = self._is_stale(canonical_name) if canonical_name else False
        is_backup_qb = self._is_backup_qb(entry.position, canonical_name) if canonical_name else False
        recent_snap_pct = (
            self._recent_snap_pct_by_normalized_name.get(normalize_name(canonical_name)) if canonical_name else None
        )

        if is_stale and not bypass_hard_zero:
            # hasn't recorded a stat line recently enough to trust —
            # likely injured/inactive/benched. Zero everything out
            # rather than let old, no-longer-relevant numbers make
            # them look like a viable play. NOTE: is_backup_qb is
            # deliberately NOT included in this hard-exclusion branch
            # — see _is_backup_qb's docstring for the false-positive
            # this would otherwise cause (confirmed: flagged Josh Allen
            # as a "backup" because Buffalo rested him in a Week 18
            # game that didn't matter for seeding — indistinguishable
            # from a real QB change using snap-share data alone).
            return PlayerValue(
                player_name=entry.player_name,
                position=entry.position,
                team=entry.team,
                opponent=entry.opponent,
                salary=entry.salary,
                projection=0.0,
                matchup_vulnerability=vuln,
                game_context=game_context,
                pace_profile=pace_profile,
                name_match_quality=name_match.quality,
                base_projection=0.0,
                floor_projection=0.0,
                ceiling_projection=0.0,
                is_stale=True,
                is_backup_qb=is_backup_qb,
                recent_snap_pct=recent_snap_pct,
                force_included=is_forced,
                is_injury_replacement_qb=is_injury_replacement,
                fanduel_id=entry.fanduel_id,
                injury_status=entry.injury_status,
                injury_details=entry.injury_details,
                recent_game_log=self._recent_game_log.get(canonical_name, []) if canonical_name else [],
            )

        base_projection = self._recent_player_avg.get(canonical_name, 0.0) if canonical_name else 0.0
        if bypass_hard_zero and base_projection <= 0.0:
            # no real historical data for this player at all (a true
            # rookie, someone who's barely played) — rather than leave
            # them at a hard 0 (unselectable no matter how forced),
            # fall back to a rough "typical player at this position"
            # baseline. This is explicitly NOT a real projection for
            # them specifically — just enough to make them viable for
            # the optimizer to consider, which is the whole point of
            # forcing/flagging them when you know something the box
            # scores don't (e.g. they're the new starter as of this
            # week).
            #
            # Deliberately <= 0.0, not == 0.0: confirmed a real case
            # (Jalon Daniels, auto-detected as TB's replacement starter
            # after Baker Mayfield went Out) where his only recorded
            # game was a single garbage-time snap averaging -1.1
            # fantasy points. That's not real signal about his value as
            # a new starter, but base_projection == 0.0 was false, so
            # this fallback never fired — the -1.1 flowed straight
            # through and got floor-clamped to 0.0 downstream. A
            # zero-or-negative base is exactly the "no real signal"
            # case this fallback exists for, whether that base came
            # from truly no data or from one meaningless data point.
            #
            # This same case is also why is_injury_replacement_qb is a
            # separate, non-locking flag from force_included: Daniels
            # was originally routed through force_include, which fixed
            # his 0.0 projection but ALSO locked him into 100% of every
            # generated lineup — a real diversification problem for a
            # heuristic guess (highest-salaried healthy backup), not a
            # deliberate, known --include-players choice. Now he gets
            # this same fallback-projection treatment but competes for
            # a roster spot on that projection's merits like anyone
            # else, rather than being guaranteed in every lineup.
            base_projection = self._league_avg_scoring_by_position.get(entry.position, 0.0)
        stdev = self._recent_player_stdev.get(canonical_name, 0.0) if canonical_name else 0.0

        player_id = self._name_to_id.get(canonical_name) if canonical_name else None
        advanced = self._advanced_metrics.get(player_id) if player_id else None

        projection, vuln_multiplier, script_multiplier, pace_multiplier = self._project(
            entry.position, base_projection, vuln, game_context, pace_profile
        )
        # scale the raw variance by the same combined multiplier as the
        # point estimate, so a plus-matchup game raises floor/ceiling
        # together rather than just the average
        scale = (projection / base_projection) if base_projection else 1.0
        scaled_stdev = stdev * scale

        floor_projection = max(0.0, projection - FLOOR_STDEV_MULTIPLIER * scaled_stdev)
        ceiling_projection = projection + CEILING_STDEV_MULTIPLIER * scaled_stdev
        ceiling_projection, opportunity_multiplier = self._apply_opportunity_ceiling(
            entry.position, ceiling_projection, advanced
        )
        # sanity cap: with only 5 recent games, MAD-based spread can
        # still overstate the ceiling for a player whose sample is
        # genuinely volatile (a real committee-role boom/bust game
        # log, not just one outlier MAD already resists) — one big
        # game among 5 data points still swings MAD meaningfully. Cap
        # ceiling at a generous but bounded multiple of the point
        # projection itself, rather than letting an unstable
        # small-sample spread estimate run unchecked.
        #
        # Applied AFTER the opportunity multiplier now, not before — a
        # real bug found here: capping first, then letting the
        # opportunity multiplier (up to 1.35x) multiply past the cap
        # afterward, meant the "bounded at 3x" promise this comment
        # makes was false. A real case: Jaxon Smith-Njigba's ceiling
        # reached 66.8 on a ~32-point projection (>2x, trending toward
        # the true unbounded max of 3.0 * 1.35 = 4.05x) once
        # OPPORTUNITY_CEILING_WEIGHT was raised to 0.35. Capping last
        # makes the final, displayed ceiling the one actually bounded
        # at CEILING_TO_PROJECTION_CAP, matching what this comment has
        # always claimed.
        if projection > 0:
            ceiling_projection = min(ceiling_projection, projection * CEILING_TO_PROJECTION_CAP)
            ceiling_projection = min(ceiling_projection, self.position_ceiling_cap(entry.position))
        # sanity clamp: found this as a real edge case while testing an
        # unrelated feature — for very low-projection players, the
        # opportunity multiplier and/or the ceiling cap above can
        # combine to produce a ceiling that's actually LOWER than the
        # floor (a real example: proj=1.3, floor=1.33, ceiling=1.12,
        # before this clamp). Nonsensical regardless of root cause, so
        # ceiling is never allowed below floor here.
        ceiling_projection = max(ceiling_projection, floor_projection)

        # coefficient of variation: scaled spread relative to the point
        # projection, so a $4,000 player and a $9,000 player are judged
        # on relative volatility rather than raw point range. Purely
        # additive — doesn't touch floor/ceiling/projection, just adds
        # an explicit label for how much to trust the point estimate.
        coefficient_of_variation = (scaled_stdev / projection) if projection > 0 else 0.0
        if coefficient_of_variation >= BOOM_BUST_CV_THRESHOLD:
            volatility_label = "Boom/bust"
        elif coefficient_of_variation >= CONSISTENT_CV_THRESHOLD:
            volatility_label = "Moderate volatility"
        else:
            volatility_label = "Consistent"

        return PlayerValue(
            player_name=entry.player_name,
            position=entry.position,
            team=entry.team,
            opponent=entry.opponent,
            salary=entry.salary,
            projection=round(projection, 2),
            matchup_vulnerability=vuln,
            game_context=game_context,
            pace_profile=pace_profile,
            name_match_quality=name_match.quality,
            base_projection=base_projection,
            floor_projection=round(floor_projection, 2),
            ceiling_projection=round(ceiling_projection, 2),
            advanced_metrics=advanced,
            vulnerability_multiplier=round(vuln_multiplier, 3),
            game_script_multiplier=round(script_multiplier, 3),
            pace_multiplier=round(pace_multiplier, 3),
            opportunity_multiplier=round(opportunity_multiplier, 3),
            is_backup_qb=is_backup_qb,
            recent_snap_pct=recent_snap_pct,
            force_included=is_forced,
            is_injury_replacement_qb=is_injury_replacement,
            fanduel_id=entry.fanduel_id,
            injury_status=entry.injury_status,
            injury_details=entry.injury_details,
            recent_game_log=self._recent_game_log.get(canonical_name, []) if canonical_name else [],
            volatility_label=volatility_label,
        )

    def _apply_opportunity_ceiling(
        self, position: Position, ceiling_projection: float, advanced: AdvancedMetrics | None
    ) -> tuple[float, float]:
        """Returns (adjusted_ceiling, opportunity_multiplier)."""
        if advanced is None:
            return ceiling_projection, 1.0
        # WOPR and red-zone touch share describe pass catchers and
        # runners. QBs, kickers and defenses have no meaningful value
        # for them, but nflverse still produces a tiny non-zero league
        # average for QB, so the "no league average" guard below never
        # fired: every QB scored wopr_rel = -1 against that average and
        # was dragged to a 0.825x ceiling (1 + 0.35 * -0.5), ~17% below
        # its true ceiling.
        if position in (Position.QB, Position.K, Position.DST):
            return ceiling_projection, 1.0

        league_wopr = self._league_avg_wopr_by_position.get(position, 0.0)
        league_rz_share = self._league_avg_rz_share_by_position.get(position, 0.0)
        if not league_wopr and not league_rz_share:
            return ceiling_projection, 1.0  # e.g. QB/K — these metrics aren't meaningful for this position

        wopr_rel = _clamp((advanced.recent_wopr - league_wopr) / league_wopr, -1, 1) if league_wopr else 0.0
        # a real gap found and fixed: recent_redzone_share can be 100%
        # carryover (real_games_in_touches_sample == 0 — see
        # advanced_stats.py) even for a player whose overall scoring
        # isn't stale. Confirmed directly: several backup-tier RBs
        # (Kimani Vidal, Tyrone Tracy Jr., Bam Knight) had their
        # ceiling boosted by red-zone volume that was entirely last
        # season's role, while their real 2026 games so far showed
        # near-zero production. wopr_rel doesn't need this same guard
        # — it comes from weekly_stats, which the is_stale check
        # already protects elsewhere.
        redzone_share_is_real = advanced.real_games_in_touches_sample > 0
        rz_rel = (
            _clamp((advanced.recent_redzone_share - league_rz_share) / league_rz_share, -1, 1)
            if league_rz_share and redzone_share_is_real
            else 0.0
        )
        opportunity_score = 0.5 * wopr_rel + 0.5 * rz_rel
        opportunity_multiplier = 1 + OPPORTUNITY_CEILING_WEIGHT * opportunity_score

        return ceiling_projection * opportunity_multiplier, opportunity_multiplier

    def _value_dst(self, entry: SalaryEntry) -> PlayerValue:
        # the opposing offense's own game context tells us their
        # implied total against this defense.
        opposing_offense_context = self._game_contexts.get((entry.opponent, entry.team))

        projection = DST_BASELINE_PROJECTION
        if opposing_offense_context is not None:
            projection -= DST_OPPONENT_TOTAL_WEIGHT * (
                opposing_offense_context.implied_team_total - LEAGUE_AVG_IMPLIED_TOTAL
            )
        projection = max(0.0, projection)

        return PlayerValue(
            player_name=entry.player_name,
            position=entry.position,
            team=entry.team,
            opponent=entry.opponent,
            salary=entry.salary,
            projection=round(projection, 2),
            matchup_vulnerability=None,
            game_context=opposing_offense_context,
            pace_profile=None,
            name_match_quality="exact",  # not name-joined; this path always "matches"
            base_projection=projection,
            floor_projection=round(max(0.0, projection - DST_FLOOR_SPREAD), 2),
            ceiling_projection=round(projection + DST_CEILING_SPREAD, 2),
            fanduel_id=entry.fanduel_id,
            injury_status=entry.injury_status,
            injury_details=entry.injury_details,
        )

    def _project(
        self,
        position: Position,
        base_projection: float,
        vuln: VulnerabilityScore | None,
        game_context: GameContext | None,
        pace_profile: PaceProfile | None,
    ) -> tuple[float, float, float, float]:
        """Returns (projection, vuln_multiplier, script_multiplier, pace_multiplier) —
        the individual multipliers are exposed (not just their combined
        effect) so smash_alignment can report how many signals are
        actually pointing the same direction for a given player."""
        if base_projection == 0.0:
            return base_projection, 1.0, 1.0, 1.0

        vuln_multiplier = 1.0
        script_multiplier = 1.0
        pace_multiplier = 1.0

        if vuln is not None:
            league_avg = self._league_avg_by_position.get(position, vuln.blended_score)
            if league_avg:
                vuln_multiplier = 1 + VULNERABILITY_WEIGHT * ((vuln.blended_score - league_avg) / league_avg)

        if game_context is not None:
            script_multiplier = 1 + GAME_SCRIPT_WEIGHT * (
                (game_context.implied_team_total - LEAGUE_AVG_IMPLIED_TOTAL) / LEAGUE_AVG_IMPLIED_TOTAL
            )

        if pace_profile is not None and self._league_avg_plays:
            pace_multiplier = 1 + PACE_WEIGHT * (
                (pace_profile.blended_plays - self._league_avg_plays) / self._league_avg_plays
            )

        # cap each individual multiplier to a sane range — a genuinely
        # extreme differential (a real case: an opposing defense
        # allowing 129% more than league-average points to RBs)
        # otherwise produces an unrealistic single-signal swing on its
        # own, independent of the multi-signal stacking fix below.
        # Confirmed: this alone (vulnerability=1.645, ~64.5% boost from
        # one signal) was most of Bijan Robinson's 47-point raw
        # projection — the stacking fix barely moved his number,
        # proving this is a distinct problem needing its own cap.
        vuln_multiplier = max(1 - MULTIPLIER_SWING_CAP, min(1 + MULTIPLIER_SWING_CAP, vuln_multiplier))
        script_multiplier = max(1 - MULTIPLIER_SWING_CAP, min(1 + MULTIPLIER_SWING_CAP, script_multiplier))
        pace_multiplier = max(1 - MULTIPLIER_SWING_CAP, min(1 + MULTIPLIER_SWING_CAP, pace_multiplier))

        # combine the three EFFECTS additively (how far each multiplier
        # sits from neutral), not by multiplying the raw multipliers
        # together — multiplying them compounds explosively when
        # multiple signals happen to align favorably at once: three
        # individually-modest +30% effects multiply to +120% combined
        # (1.3 x 1.3 x 1.3 = 2.197), not the +90% you'd expect from
        # three +30% boosts. Confirmed this was producing genuinely
        # absurd point estimates — Bijan Robinson's raw projection (not
        # even ceiling) reached 47.2, an unrealistic MEDIAN expectation
        # for any RB. Additive combination gives the same result as
        # before for the common case (only one signal notably
        # favorable) and only reduces the effect specifically when
        # multiple signals stack, which is exactly the case that was
        # broken.
        combined_multiplier = 1.0 + (vuln_multiplier - 1.0) + (script_multiplier - 1.0) + (pace_multiplier - 1.0)
        projection = base_projection * combined_multiplier

        return projection, vuln_multiplier, script_multiplier, pace_multiplier

    def position_ceiling_cap(self, position: Position) -> float:
        """Empirical single-game ceiling for a position (see
        _build_position_ceiling_caps); inf if there isn't enough data."""
        return self._position_ceiling_cap.get(position, float("inf"))

    def _build_position_ceiling_caps(self, weekly_stats: list[WeeklyStatLine]) -> dict[Position, float]:
        """99th percentile of real single-game PPR points per position,
        over players who actually had a role (>= 5 points that week).

        Why: the multiplier-based ceiling had no tie to reality. A
        real Week 5 run showed WR ceilings of 64-66 and an RB at 68,
        while across 2025-2026 the 99th percentile WR game is ~36 and
        even the single best WR game is ~46. A ceiling above anything
        that has actually happened isn't upside, it is noise that
        ranks players by how many multipliers stacked.
        """
        by_pos: dict[Position, list[float]] = defaultdict(list)
        for line in weekly_stats:
            if line.fantasy_points_ppr >= CEILING_CAP_MIN_GAME_POINTS:
                by_pos[line.position].append(line.fantasy_points_ppr)
        caps: dict[Position, float] = {}
        for position, values in by_pos.items():
            if len(values) < CEILING_CAP_MIN_SAMPLES:
                continue
            values.sort()
            caps[position] = values[min(len(values) - 1, int(CEILING_CAP_PERCENTILE * len(values)))]
        return caps

    def _build_last_played_week(self, weekly_stats: list[WeeklyStatLine]) -> dict[str, int]:
        last_played: dict[str, int] = {}
        for line in weekly_stats:
            # sentinel must be lower than ANY possible week number,
            # including carryover's negative weeks — a -1 sentinel
            # (the original value here) collides with carryover data:
            # a player whose entire history is carried-over games
            # (weeks -5 through -1) would never register at all, since
            # every comparison against the -1 default fails (-1 > -1
            # is False). Confirmed this was silently erasing
            # last-played data for exactly the players staleness
            # detection is supposed to catch once a season is new
            # enough that carryover is active.
            if line.week > last_played.get(line.player_name, float("-inf")):
                last_played[line.player_name] = line.week
        return last_played

    def _is_stale(self, canonical_name: str) -> bool:
        last_played = self._last_played_week.get(canonical_name)
        if last_played is None:
            return False  # no history at all — that's "unmatched", a separate/existing case

        # a player whose OWN most recent data point is still a
        # carried-over prior-season game (week <= 0 — see
        # pipeline.py's _fetch_weekly_stats_with_carryover) while the
        # real current season has already produced games for OTHER
        # players is a much stronger staleness signal than the generic
        # gap check below captures on its own. Confirmed a real
        # boundary bug here: once max_week_overall becomes a small
        # positive number (1, from other players' real Week 1 games),
        # a player with zero real current-season games but a carryover
        # game at week -1 computes a gap of exactly 2 — not > 2, so it
        # narrowly failed to trigger the threshold check, even though
        # "zero real appearances after the season has started" is
        # exactly the case staleness detection exists to catch.
        if self._real_season_has_started and last_played <= 0:
            return True

        return (self._max_week_overall - last_played) > STALE_WEEK_THRESHOLD

    def _build_league_avg_scoring_by_position(self, weekly_stats: list[WeeklyStatLine]) -> dict[Position, float]:
        """Average recent-form (median-based, via _recent_player_avg)
        points by position — used as a rough fallback baseline for a
        --include-players player who has no matched historical data at
        all (e.g. someone who's barely played, now thrust into a
        starting role by an injury). Not a real projection for that
        specific player — just "a typical player at this position",
        clearly better than a hard 0 that makes them entirely
        unselectable regardless of the real-world situation."""
        position_by_player: dict[str, Position] = {}
        for line in weekly_stats:
            position_by_player[line.player_name] = line.position

        by_position: dict[Position, list[float]] = defaultdict(list)
        for name, avg in self._recent_player_avg.items():
            position = position_by_player.get(name)
            if position is not None:
                by_position[position].append(avg)

        return {
            position: round(sum(values) / len(values), 2)
            for position, values in by_position.items()
            if values
        }

    def _build_recent_snap_pcts(
        self, snap_counts: dict[str, list[tuple[int, float]]]
    ) -> dict[str, float]:
        """Keyed by normalized name (snap_counts uses PFR-style player
        IDs, incompatible with the GSIS IDs used for the red-zone join,
        so name matching is the practical option here). Value is the
        offense snap % from that player's single most recent game —
        deliberately NOT averaged/smoothed, since the question this
        answers is "are they playing real snaps *right now*", and
        averaging in real starts from weeks ago would mask exactly the
        reversion-to-backup pattern this exists to catch."""
        result: dict[str, float] = {}
        for name, weeks in snap_counts.items():
            if not weeks:
                continue
            most_recent_week, most_recent_pct = max(weeks, key=lambda pair: pair[0])
            result[normalize_name(name)] = most_recent_pct
        return result

    def _is_backup_qb(self, position: Position, canonical_name: str) -> bool:
        """QB-specific: a player whose most recent game shows a low
        offense snap share almost certainly wasn't the full-game
        starter that week, even though they technically recorded a
        stat line — this is exactly what the staleness gate above
        can't see (it only knows THAT someone played, not how much).
        Scoped to QB only for now: RB/WR/TE routinely have legitimate
        partial snap shares from normal committee/rotational usage, so
        the same threshold there would misfire constantly — QB is close
        to binary (a real starter plays ~90-100% of offensive snaps
        barring an in-game injury exit).

        This flags but does NOT auto-exclude (unlike is_stale) — tested
        directly against real data and it produced a dangerous false
        positive: Josh Allen showed 1% snaps in a Week 18 game Buffalo
        had nothing left to play for (already-clinched seeding), which
        looks structurally identical, from snap-share data alone, to a
        real case like a backup who filled in for weeks then reverted
        to the bench once the actual starter returned. There's no
        reliable way to tell those apart without real depth-chart or
        news context this tool doesn't have — so this surfaces as a
        visible warning (same treatment as a Questionable/Doubtful
        injury tag) for you to judge, rather than risk silently
        dropping a real starter from consideration. Use the dashboard's
        manual exclude button when you know for certain, the way
        `is_out` (an actual O/IR designation) already handles a genuine
        auto-exclusion case safely."""
        if position != Position.QB:
            return False
        recent_pct = self._recent_snap_pct_by_normalized_name.get(normalize_name(canonical_name))
        if recent_pct is None:
            return False  # no snap data for them — don't penalize on missing data
        return recent_pct < STARTER_SNAP_THRESHOLD

    def _build_recent_game_logs(self, weekly_stats: list[WeeklyStatLine]) -> dict[str, list[tuple[int, float]]]:
        """Raw per-week (week, points) for the same recent-form window
        used everywhere else — unlike _build_player_averages, this
        keeps every individual game rather than collapsing to one
        median number, so the dashboard can show the actual week-by-week
        log a projection is based on (e.g. so a user can see for
        themselves that a big number came from one outlier game the
        median already discounted, rather than a real trend)."""
        by_player: dict[str, list[tuple[int, float]]] = defaultdict(list)
        for line in weekly_stats:
            by_player[line.player_name].append((line.week, line.fantasy_points_ppr))

        return {
            name: sorted(games, key=lambda pair: pair[0])[-RECENT_FORM_WINDOW:]
            for name, games in by_player.items()
        }

    def _real_preferred_window(self, weeks_and_values: list[tuple[int, float]]) -> list[float]:
        """Given a player's (week, value) pairs (week <= 0 = carried-
        over prior-season game, per pipeline.py's
        _fetch_weekly_stats_with_carryover), returns the last
        RECENT_FORM_WINDOW values to use — preferring REAL
        current-season games the moment any exist, only falling back
        to the full carryover-blended window when zero real games
        exist yet.

        A real gap found and fixed here: this same file's
        _build_player_averages/_build_player_stdevs (this method's
        callers) always blended in carryover regardless of how much
        real data already existed — correct for truly bootstrapping a
        player with zero current-season games, but wrong once a player
        HAS a real game: confirmed directly with Bam Knight (RB, ARI),
        whose last-5-game window was 4 carried-over 2025 games
        (13.2/16.8/6.4/-0.2 — a real, meaningful role last season)
        plus exactly ONE real 2026 game (2.4 — his actual "2 carries
        in 3 games" current role). The median of that blended set was
        6.4, ~2.7x his real, current signal, because the old games
        outnumbered and outweighed the one real one. Same underlying
        mistake as the WOPR/target_share/air_yards_share fix in
        advanced_stats.py's _recent_avg_by_player — fixed the same way
        here, for the plain scoring projection itself."""
        weeks_and_values = sorted(weeks_and_values, key=lambda pair: pair[0])
        real_values = [value for week, value in weeks_and_values if week > 0]
        if real_values:
            return real_values[-RECENT_FORM_WINDOW:]
        return [value for _week, value in weeks_and_values[-RECENT_FORM_WINDOW:]]

    def _build_player_averages(self, weekly_stats: list[WeeklyStatLine]) -> dict[str, float]:
        by_player: dict[str, list[tuple[int, float]]] = defaultdict(list)
        for line in weekly_stats:
            by_player[line.player_name].append((line.week, line.fantasy_points_ppr))

        # median, not mean: over a small recent-form window, a single
        # outlier game — a backup QB's one huge garbage-time stat line
        # in an otherwise meaningless Week 18, a bench player's one
        # spot start — can drag a mean up to look like a real weekly
        # role when the other games tell a very different story. The
        # median resists that; it only moves if MULTIPLE recent games
        # support the higher number.
        return {
            name: round(statistics.median(self._real_preferred_window(weeks)), 2)
            for name, weeks in by_player.items()
            if weeks
        }

    def _build_player_stdevs(self, weekly_stats: list[WeeklyStatLine]) -> dict[str, float]:
        by_player: dict[str, list[tuple[int, float]]] = defaultdict(list)
        for line in weekly_stats:
            by_player[line.player_name].append((line.week, line.fantasy_points_ppr))

        # Median Absolute Deviation, not population stdev — same
        # reasoning as the median point-estimate fix above: a single
        # outlier game (the Trubisky Week-18 case) inflates a stdev
        # dramatically (12.17 in that real example) even though the
        # player's TYPICAL spread is small, which was quietly making
        # such players look like legitimate high-ceiling GPP plays
        # (ceiling = median + 1.5x that inflated spread) even after
        # the point estimate itself was already fixed. MAD resists
        # this the same way the median resists it for the center.
        # x1.4826 is the standard consistency constant that makes MAD
        # comparable in scale to stdev for approximately-normal data,
        # so the existing FLOOR/CEILING_STDEV_MULTIPLIER tuning still
        # applies sensibly without needing to be re-tuned from scratch.
        stdevs: dict[str, float] = {}
        for name, weeks in by_player.items():
            recent = self._real_preferred_window(weeks)
            if len(recent) < 2:
                # a single real game (see _real_preferred_window) can't
                # support a spread estimate — 0 here correctly produces
                # a flat floor=projection=ceiling downstream rather
                # than fabricating confidence from a lone data point.
                stdevs[name] = 0.0
                continue
            median_val = statistics.median(recent)
            mad = statistics.median([abs(x - median_val) for x in recent])
            stdevs[name] = round(mad * MAD_CONSISTENCY_CONSTANT, 2)
        return stdevs

    def _build_league_averages(self) -> dict[Position, float]:
        by_position: dict[Position, list[float]] = defaultdict(list)
        for (_, position), score in self._vulnerability.items():
            by_position[position].append(score.blended_score)

        return {
            position: round(sum(scores) / len(scores), 2)
            for position, scores in by_position.items()
            if scores
        }

    def _build_league_avg_plays(self) -> float:
        if not self._pace_profiles:
            return 0.0
        values = [p.blended_plays for p in self._pace_profiles.values()]
        return round(sum(values) / len(values), 2) if values else 0.0

    def _build_name_to_id(self, weekly_stats: list[WeeklyStatLine]) -> dict[str, str]:
        name_to_id: dict[str, str] = {}
        for line in weekly_stats:
            name_to_id.setdefault(line.player_name, line.player_id)
        return name_to_id

    def _build_league_avg_opportunity(
        self, weekly_stats: list[WeeklyStatLine]
    ) -> tuple[dict[Position, float], dict[Position, float]]:
        # average recent WOPR per position, computed straight from
        # weekly_stats (cheap — no need to wait on advanced_metrics
        # being passed in, since this only needs the same data already
        # loaded for player averages)
        wopr_by_position: dict[Position, list[float]] = defaultdict(list)
        position_by_player_id: dict[str, Position] = {}
        for line in weekly_stats:
            position_by_player_id[line.player_id] = line.position

        by_player_wopr: dict[str, list[float]] = defaultdict(list)
        for line in weekly_stats:
            by_player_wopr[line.player_id].append(line.wopr)
        for player_id, values in by_player_wopr.items():
            recent = values[-RECENT_FORM_WINDOW:]
            if recent:
                wopr_by_position[position_by_player_id[player_id]].append(sum(recent) / len(recent))

        rz_share_by_position: dict[Position, list[float]] = defaultdict(list)
        for player_id, advanced in self._advanced_metrics.items():
            position = position_by_player_id.get(player_id)
            if position is not None:
                rz_share_by_position[position].append(advanced.recent_redzone_share)

        league_wopr = {pos: sum(v) / len(v) for pos, v in wopr_by_position.items() if v}
        league_rz_share = {pos: sum(v) / len(v) for pos, v in rz_share_by_position.items() if v}
        return league_wopr, league_rz_share


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))
