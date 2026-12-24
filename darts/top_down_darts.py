"""
Top-Down Darts Matchup Engine (Analytic Skill + Log5 Hold/Break + Exact DP).

Mirrors the baseball Top-Down architecture (grade_f5.py + log_odds_blend):
  1. Decomposes player strength into Scoring ("SIERA": Fir9 + 3DA + Recent Form),
     Checkout Efficiency (COE), and Elo, mapped to leg-hold log-odds.
  2. Combines Direct Hold/Break Log5 (log_odds_blend against Tour baseline)
     with Skill Log-Odds to compute exact leg-win probabilities (p_home_hold, p_away_hold).
  3. Solves the exact alternating-throw match dynamic program (integrating 50/50
     pre-match Leg-1 bull toss unless specified) to derive full distributions for
     Moneyline, Total Legs O/U, Leg Handicaps, and Total 180s.
"""

from __future__ import annotations

import math
from typing import Any

from darts.player_profiles import DEFAULT_TOUR_BASELINE, PlayerProfile


ROUND_RACE_TO_DEFAULT: dict[str, int] = {
    "T128": 6,
    "T64": 6,
    "T32": 6,
    "T16": 6,
    "T8": 6,
    "T4": 7,
    "T2": 8,
}


def log_odds_blend(rate_a: float, rate_allow_b: float, league_rate: float) -> float:
    """
    Combine two probability rates via log-odds (Log5 / Bill James odds-ratio formula).
    Matches mlb/monte_carlo_f5.py:log_odds_blend directly.
    """
    ra = max(0.001, min(0.999, rate_a))
    rb = max(0.001, min(0.999, rate_allow_b))
    rl = max(0.001, min(0.999, league_rate))

    oa = ra / (1.0 - ra)
    ob = rb / (1.0 - rb)
    ol = rl / (1.0 - rl)

    combined = (oa * ob) / ol
    return combined / (1.0 + combined)


def _logit(p: float) -> float:
    p = max(0.001, min(0.999, p))
    return math.log(p / (1.0 - p))


def _sigmoid(x: float) -> float:
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    ex = math.exp(x)
    return ex / (1.0 + ex)


def _poisson_pmf(k: int, lam: float) -> float:
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return math.exp(k * math.log(lam) - lam - math.lgamma(k + 1))


def race_to_for_round(round_code: str | None, fallback: int = 6) -> int:
    if not round_code:
        return fallback
    return ROUND_RACE_TO_DEFAULT.get(round_code.upper(), fallback)


def compute_composite_skill(p: PlayerProfile, tour: dict[str, float]) -> float:
    """
    Compute 3DA-equivalent Composite Skill blending:
      - Weighted 3DA (65% decayed season, 35% L12 recent)
      - Fir9 ("SIERA" scoring floor adjusted by Tour Fir9-3DA gap)
      - Elo converted to 3DA-equivalent scale (+100 Elo ~ +3.4 3DA)
    """
    t_3da = tour.get("three_da", DEFAULT_TOUR_BASELINE["three_da"])
    t_fir9 = tour.get("fir9", DEFAULT_TOUR_BASELINE["fir9"])
    tour_gap = t_fir9 - t_3da

    blend_3da = 0.65 * p.three_da + 0.35 * p.three_da_recent
    blend_fir9_eq = (0.70 * p.fir9 + 0.30 * p.fir9_recent) - tour_gap
    elo_3da = t_3da + (p.elo - 1500.0) / 29.0

    return 0.60 * blend_3da + 0.22 * blend_fir9_eq + 0.18 * elo_3da


def estimate_matchup_leg_probs(
    home: PlayerProfile,
    away: PlayerProfile,
    tour: dict[str, float] | None = None,
) -> dict[str, float]:
    """
    Estimate exact matchup leg hold probabilities (p_home_hold, p_away_hold)
    from Skill Log-Odds (62%) + Direct Hold/Break Log5 (38%).
    """
    b = tour or DEFAULT_TOUR_BASELINE
    l_hold = b.get("hold_pct", DEFAULT_TOUR_BASELINE["hold_pct"])
    base_hold_logit = _logit(l_hold)

    # 1. Direct Hold/Break via Log5
    h_hold_blend = 0.72 * home.hold_pct + 0.28 * home.hold_pct_recent
    a_hold_blend = 0.72 * away.hold_pct + 0.28 * away.hold_pct_recent
    h_brk_blend = 0.72 * home.break_pct + 0.28 * home.break_pct_recent
    a_brk_blend = 0.72 * away.break_pct + 0.28 * away.break_pct_recent

    p_h_hold_hb = log_odds_blend(h_hold_blend, 1.0 - a_brk_blend, l_hold)
    p_a_hold_hb = log_odds_blend(a_hold_blend, 1.0 - h_brk_blend, l_hold)

    # 2. Skill Log-Odds (3DA + Fir9 SIERA + Elo + COE diff)
    s_home = compute_composite_skill(home, b)
    s_away = compute_composite_skill(away, b)
    coe_h = 0.70 * home.coe + 0.30 * home.coe_recent
    coe_a = 0.70 * away.coe + 0.30 * away.coe_recent

    # Early-season leg slope wrt 3DA was ~0.088 logit per 3DA point; add modest COE boost
    skill_diff = s_home - s_away
    coe_diff = coe_h - coe_a

    p_h_hold_skill = _sigmoid(base_hold_logit + 0.088 * skill_diff + 0.70 * coe_diff)
    p_a_hold_skill = _sigmoid(base_hold_logit - 0.088 * skill_diff - 0.70 * coe_diff)

    # 3. Blend in logit space to protect tails
    p_h_hold = _sigmoid(0.62 * _logit(p_h_hold_skill) + 0.38 * _logit(p_h_hold_hb))
    p_a_hold = _sigmoid(0.62 * _logit(p_a_hold_skill) + 0.38 * _logit(p_a_hold_hb))

    return {
        "p_home_hold": p_h_hold,
        "p_away_hold": p_a_hold,
        "p_home_break": 1.0 - p_a_hold,
        "p_away_break": 1.0 - p_h_hold,
        "skill_home": s_home,
        "skill_away": s_away,
        "p_home_hold_hb": p_h_hold_hb,
        "p_away_hold_hb": p_a_hold_hb,
        "p_home_hold_skill": p_h_hold_skill,
        "p_away_hold_skill": p_a_hold_skill,
    }


def _solve_dp_given_starter(
    p_home_hold: float,
    p_away_hold: float,
    race_to: int,
    first_starter: str,
) -> dict[tuple[int, int], float]:
    """Exact scoreline distribution assuming fixed Leg-1 thrower ('home' or 'away')."""
    p_home_break = 1.0 - p_away_hold
    dp = [[0.0] * (race_to + 1) for _ in range(race_to + 1)]
    dp[0][0] = 1.0

    finals: dict[tuple[int, int], float] = {}
    for total_played in range(2 * race_to):
        is_home_throw = ((total_played % 2 == 0) == (first_starter == "home"))
        p_home_leg = p_home_hold if is_home_throw else p_home_break
        p_away_leg = 1.0 - p_home_leg

        for h in range(min(race_to, total_played + 1)):
            a = total_played - h
            if a < 0 or a >= race_to:
                continue
            prob = dp[h][a]
            if prob <= 0.0:
                continue
            # Home wins leg
            nh = h + 1
            if nh == race_to:
                finals[(nh, a)] = finals.get((nh, a), 0.0) + prob * p_home_leg
            else:
                dp[nh][a] += prob * p_home_leg
            # Away wins leg
            na = a + 1
            if na == race_to:
                finals[(h, na)] = finals.get((h, na), 0.0) + prob * p_away_leg
            else:
                dp[h][na] += prob * p_away_leg
    return finals


def summarize_scorelines(
    scorelines: dict[tuple[int, int], float],
    race_to: int,
    lambda_180_per_leg: float,
) -> dict[str, Any]:
    """Extract Moneyline, Total Legs, Handicaps, and Total 180s metrics from scoreline probs."""
    p_home_win = sum(p for (h, a), p in scorelines.items() if h > a)
    p_away_win = 1.0 - p_home_win

    legs_dist: dict[int, float] = {}
    exp_legs = 0.0
    exp_diff = 0.0
    for (h, a), p in scorelines.items():
        tot = h + a
        legs_dist[tot] = legs_dist.get(tot, 0.0) + p
        exp_legs += tot * p
        exp_diff += (h - a) * p

    var_legs = sum(((tot - exp_legs) ** 2) * p for tot, p in legs_dist.items())
    std_legs = math.sqrt(max(0.0, var_legs))

    # O/U lines centered around Best-of-(2*race_to - 1)
    min_legs = race_to
    max_legs = 2 * race_to - 1
    ou_lines: dict[str, dict[str, float]] = {}
    for half in [x + 0.5 for x in range(min_legs, max_legs)]:
        p_over = sum(p for tot, p in legs_dist.items() if tot > half)
        ou_lines[f"{half:.1f}"] = {"over": round(p_over, 4), "under": round(1.0 - p_over, 4)}

    # Leg handicaps for Home (-1.5, -2.5, -3.5, +1.5, +2.5)
    handicaps: dict[str, float] = {}
    for line in (-3.5, -2.5, -1.5, 1.5, 2.5, 3.5):
        p_cover = sum(p for (h, a), p in scorelines.items() if (h - a) + line > 0)
        handicaps[f"home_{line:+.1f}"] = round(p_cover, 4)

    # Total 180s mixture Poisson across exact leg-count distribution
    max_180 = 25
    pmf_180 = [0.0] * (max_180 + 1)
    for tot_legs, p_l in legs_dist.items():
        lam = max(0.05, lambda_180_per_leg * tot_legs)
        for k in range(max_180 + 1):
            pmf_180[k] += p_l * _poisson_pmf(k, lam)
    exp_180s = lambda_180_per_leg * exp_legs
    ou_180s: dict[str, dict[str, float]] = {}
    for half in (2.5, 3.5, 4.5, 5.5, 6.5, 7.5, 8.5):
        cutoff = int(half)  # Over 4.5 means >= 5
        p_under = sum(pmf_180[: cutoff + 1])
        ou_180s[f"{half:.1f}"] = {"over": round(1.0 - p_under, 4), "under": round(p_under, 4)}

    return {
        "race_to": race_to,
        "p_home_win": round(p_home_win, 5),
        "p_away_win": round(p_away_win, 5),
        "fair_odds_home": round(1.0 / max(p_home_win, 1e-4), 3),
        "fair_odds_away": round(1.0 / max(p_away_win, 1e-4), 3),
        "expected_legs": round(exp_legs, 3),
        "std_legs": round(std_legs, 3),
        "expected_leg_diff": round(exp_diff, 3),
        "total_legs_dist": {str(k): round(v, 5) for k, v in sorted(legs_dist.items())},
        "total_legs_ou": ou_lines,
        "handicaps": handicaps,
        "expected_180s": round(exp_180s, 3),
        "total_180s_ou": ou_180s,
    }


def predict_top_down(
    home: PlayerProfile,
    away: PlayerProfile,
    race_to: int = 6,
    p_home_starts_leg1: float = 0.50,
    tour: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Full Top-Down analytic forecast for a single PDC match."""
    leg_probs = estimate_matchup_leg_probs(home, away, tour=tour)
    p_hh = leg_probs["p_home_hold"]
    p_ah = leg_probs["p_away_hold"]

    s_home_first = _solve_dp_given_starter(p_hh, p_ah, race_to, "home")
    s_away_first = _solve_dp_given_starter(p_hh, p_ah, race_to, "away")

    mixed: dict[tuple[int, int], float] = {}
    all_keys = set(s_home_first) | set(s_away_first)
    for k in all_keys:
        mixed[k] = (
            p_home_starts_leg1 * s_home_first.get(k, 0.0)
            + (1.0 - p_home_starts_leg1) * s_away_first.get(k, 0.0)
        )

    # Combined 180 rate per leg (mildly accounts for opponent speed via visits/leg blend)
    b = tour or DEFAULT_TOUR_BASELINE
    base_180_leg = b.get("r180_per_leg", DEFAULT_TOUR_BASELINE["r180_per_leg"])
    # Each player's 180s per leg combines direct r180_per_leg + visit rate
    rate_h = 0.72 * home.r180_per_leg + 0.28 * (home.r180_per_visit * 5.25)
    rate_a = 0.72 * away.r180_per_leg + 0.28 * (away.r180_per_visit * 5.25)
    # Match combined 180s per leg
    lam_180_per_leg = max(0.05, rate_h + rate_a) if (rate_h + rate_a) > 0 else 2.0 * base_180_leg

    summary = summarize_scorelines(mixed, race_to, lam_180_per_leg)
    return {
        "model": "top_down_dp",
        **leg_probs,
        **summary,
        "scorelines_top": sorted(
            ((f"{h}-{a}", round(p, 4)) for (h, a), p in mixed.items()),
            key=lambda kv: -kv[1],
        )[:8],
    }
