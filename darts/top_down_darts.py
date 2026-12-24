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

# Frozen 2025-calibrated per-won-leg hazard rates for match/player high checkouts
HIGH_OUT_BASE_HAZARDS: dict[str, float] = {
    "99.5": 0.11845,
    "100.5": 0.10662,
    "110.5": 0.07471,
    "120.5": 0.04847,
    "130.5": 0.02601,
    "140.5": 0.01882,
    "150.5": 0.01074,
    "160.5": 0.00593,
    "169.5": 0.00234,
}


def compute_player_checkout_hazards(p: PlayerProfile, tour: dict[str, float] | None = None) -> dict[str, float]:
    """Scale baseline per-won-leg high-checkout hazards using player's 3DA & COE skill."""
    b = tour or DEFAULT_TOUR_BASELINE
    t_3da = b.get("three_da", DEFAULT_TOUR_BASELINE["three_da"])
    t_coe = b.get("coe", DEFAULT_TOUR_BASELINE["coe"])
    p_3da = 0.65 * p.three_da + 0.35 * p.three_da_recent
    p_coe = 0.70 * p.coe + 0.30 * p.coe_recent
    mult = math.exp(0.015 * (p_3da - t_3da) + 1.40 * (p_coe - t_coe))
    mult = max(0.72, min(1.38, mult))
    return {k: v * mult for k, v in HIGH_OUT_BASE_HAZARDS.items()}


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


def _build_180_ou(
    legs_dist: dict[int, float],
    lambda_180_per_leg: float,
    min_line: float = 0.5,
    max_line: float = 34.5,
) -> dict[str, dict[str, float]]:
    max_180 = 70
    pmf_180 = [0.0] * (max_180 + 1)
    for tot_legs, p_l in legs_dist.items():
        lam = max(0.02, lambda_180_per_leg * tot_legs)
        for k in range(max_180 + 1):
            pmf_180[k] += p_l * _poisson_pmf(k, lam)

    exp_180s = lambda_180_per_leg * sum(tot * p for tot, p in legs_dist.items())
    ou_180s: dict[str, dict[str, float]] = {}
    center = max(1, min(31, round(exp_180s)))
    lo_x = max(0, center - 3)
    hi_x = min(35, max(lo_x + 6, center + 4))
    lines = sorted({x + 0.5 for x in range(lo_x, hi_x)})
    for half in lines:
        if half < min_line or half > max_line:
            continue
        cutoff = int(half)
        p_under = sum(pmf_180[: cutoff + 1])
        ou_180s[f"{half:.1f}"] = {"over": round(1.0 - p_under, 4), "under": round(p_under, 4)}
    return ou_180s


def _build_most_180s(
    legs_dist: dict[int, float],
    rate_h_per_leg: float,
    rate_a_per_leg: float,
) -> dict[str, float]:
    """Compute bivariate Poisson Most 180s H2H probabilities in O(K) via prefix CDFs."""
    p_home = 0.0
    p_draw = 0.0
    max_k = 24
    for tot_legs, p_l in legs_dist.items():
        lh = max(0.02, rate_h_per_leg * tot_legs)
        la = max(0.02, rate_a_per_leg * tot_legs)
        pmf_h = [_poisson_pmf(k, lh) for k in range(max_k)]
        pmf_a = [_poisson_pmf(k, la) for k in range(max_k)]
        cdf_a_below = 0.0
        for k in range(max_k):
            p_draw += p_l * pmf_h[k] * pmf_a[k]
            p_home += p_l * pmf_h[k] * cdf_a_below
            cdf_a_below += pmf_a[k]
    p_away = max(0.0, 1.0 - p_home - p_draw)
    denom = max(1e-9, p_home + p_away)
    return {
        "home": round(p_home, 4),
        "draw": round(p_draw, 4),
        "away": round(p_away, 4),
        "home_dnb": round(p_home / denom, 4),
        "away_dnb": round(p_away / denom, 4),
    }


def _estimate_expected_high_out(ho_ou: dict[str, dict[str, float]]) -> float:
    """Estimate expected match highest checkout via piecewise survival bracket integration."""
    p_100 = ho_ou["99.5"]["over"]
    p_110 = ho_ou["110.5"]["over"]
    p_120 = ho_ou["120.5"]["over"]
    p_130 = ho_ou["130.5"]["over"]
    p_140 = ho_ou["140.5"]["over"]
    p_150 = ho_ou["150.5"]["over"]
    p_160 = ho_ou["160.5"]["over"]
    p_170 = ho_ou["169.5"]["over"]
    # Sub-100 matches average ~75.5 max out; each 10-pt band adds midpoint expectation
    exp_val = (
        (1.0 - p_100) * 75.5
        + max(0.0, p_100 - p_110) * 104.5
        + max(0.0, p_110 - p_120) * 115.5
        + max(0.0, p_120 - p_130) * 125.5
        + max(0.0, p_130 - p_140) * 135.5
        + max(0.0, p_140 - p_150) * 145.5
        + max(0.0, p_150 - p_160) * 155.5
        + max(0.0, p_160 - p_170) * 164.0
        + p_170 * 170.0
    )
    return round(exp_val, 1)


def _binomial_pmf(n: int, p: float, max_k: int) -> list[float]:
    pmf = [0.0] * (max_k + 1)
    if n <= 0 or p <= 0.0:
        pmf[0] = 1.0
        return pmf
    if p >= 1.0:
        pmf[min(n, max_k)] = 1.0
        return pmf
    q = 1.0 - p
    cur = q ** n
    pmf[0] = cur
    ratio = p / q
    for k in range(min(n, max_k)):
        cur = cur * (n - k) / (k + 1) * ratio
        pmf[k + 1] = cur
    return pmf


def _build_co_100_ou(
    won_pairs: list[tuple[float, float, float]],
    lh: float,
    la: float,
) -> tuple[float, dict[str, dict[str, float]], dict[str, dict[str, float]], dict[str, dict[str, float]]]:
    """Binomial finite-leg mixture for Total & Player 100+ Checkouts from won-leg hazards."""
    ph = 1.0 - math.exp(-max(0.0, lh))
    pa = 1.0 - math.exp(-max(0.0, la))
    max_k = 14
    pmf_tot = [0.0] * (max_k + 1)
    pmf_h = [0.0] * (max_k + 1)
    pmf_a = [0.0] * (max_k + 1)
    exp_tot = 0.0
    cache_h: dict[int, list[float]] = {}
    cache_a: dict[int, list[float]] = {}

    for hw, aw, pr in won_pairs:
        if pr <= 0.0:
            continue
        exp_tot += pr * (ph * hw + pa * aw)
        tot_int = int(round(hw + aw))
        h0 = min(tot_int, int(math.floor(hw)))
        frac = hw - h0
        splits = [(h0, max(0, tot_int - h0), 1.0 - frac)]
        if frac > 1e-6 and h0 + 1 <= tot_int:
            splits.append((h0 + 1, max(0, tot_int - (h0 + 1)), frac))
        for ih, ia, w_s in splits:
            w = pr * w_s
            if w <= 0.0:
                continue
            bh = cache_h.setdefault(ih, _binomial_pmf(ih, ph, max_k))
            ba = cache_a.setdefault(ia, _binomial_pmf(ia, pa, max_k))
            for k in range(max_k + 1):
                pmf_h[k] += w * bh[k]
                pmf_a[k] += w * ba[k]
            for i in range(max_k + 1):
                bi = bh[i]
                if bi <= 1e-12:
                    continue
                for j in range(max_k + 1 - i):
                    pmf_tot[i + j] += w * bi * ba[j]

    def _extract_ou(pmf: list[float], lines: list[float]) -> dict[str, dict[str, float]]:
        out: dict[str, dict[str, float]] = {}
        for line in lines:
            p_under = sum(pmf[: int(line) + 1])
            p_over = max(0.0, min(1.0, 1.0 - p_under))
            out[f"{line:.1f}"] = {"over": round(p_over, 4), "under": round(1.0 - p_over, 4)}
        return out

    hi_idx = max(3, min(8, round(exp_tot) + 3))
    return (
        round(exp_tot, 3),
        _extract_ou(pmf_tot, [x + 0.5 for x in range(hi_idx + 1)]),
        _extract_ou(pmf_h, [0.5, 1.5, 2.5, 3.5]),
        _extract_ou(pmf_a, [0.5, 1.5, 2.5, 3.5]),
    )


def summarize_scorelines(
    scorelines: dict[tuple[int, int], float],
    race_to: int,
    lambda_180_per_leg: float,
    format_type: str = "legs",
    exact_legs_dist: dict[int, float] | None = None,
    rate_h_180: float | None = None,
    rate_a_180: float | None = None,
    hazards_h: dict[str, float] | None = None,
    hazards_a: dict[str, float] | None = None,
    leg_share_home: float = 0.50,
    include_props: bool = True,
) -> dict[str, Any]:
    """Extract Moneyline, Total Legs/Sets, Handicaps, 180s Props, and Checkout Props."""
    p_home_win = sum(p for (h, a), p in scorelines.items() if h > a)
    p_away_win = 1.0 - p_home_win

    units_dist: dict[int, float] = {}
    exp_units = 0.0
    exp_diff = 0.0
    for (h, a), p in scorelines.items():
        tot = h + a
        units_dist[tot] = units_dist.get(tot, 0.0) + p
        exp_units += tot * p
        exp_diff += (h - a) * p

    legs_dist = exact_legs_dist if exact_legs_dist is not None else units_dist
    exp_legs = sum(tot * p for tot, p in legs_dist.items())
    var_legs = sum(((tot - exp_legs) ** 2) * p for tot, p in legs_dist.items())
    std_legs = math.sqrt(max(0.0, var_legs))

    min_u = race_to
    max_u = 2 * race_to - 1
    ou_units: dict[str, dict[str, float]] = {}
    for half in [x + 0.5 for x in range(min_u, max_u)]:
        p_over = sum(p for tot, p in units_dist.items() if tot > half)
        ou_units[f"{half:.1f}"] = {"over": round(p_over, 4), "under": round(1.0 - p_over, 4)}

    handicaps: dict[str, float] = {}
    for line in (-3.5, -2.5, -1.5, 1.5, 2.5, 3.5):
        if abs(line) >= race_to:
            continue
        p_cover = sum(p for (h, a), p in scorelines.items() if (h - a) + line > 0)
        handicaps[f"home_{line:+.1f}"] = round(p_cover, 4)

    out: dict[str, Any] = {
        "format_type": format_type,
        "race_to": race_to,
        "p_home_win": round(p_home_win, 5),
        "p_away_win": round(p_away_win, 5),
        "fair_odds_home": round(1.0 / max(p_home_win, 1e-4), 3),
        "fair_odds_away": round(1.0 / max(p_away_win, 1e-4), 3),
        "expected_units": round(exp_units, 3),
        "expected_legs": round(exp_legs, 3),
        "std_legs": round(std_legs, 3),
        "expected_leg_diff": round(exp_diff, 3),
        "total_legs_dist": {str(k): round(v, 5) for k, v in sorted(legs_dist.items())},
        "total_units_ou": ou_units,
        "total_legs_ou": ou_units,
        "handicaps": handicaps,
    }

    if not include_props:
        return out

    rh = rate_h_180 if rate_h_180 is not None else 0.5 * lambda_180_per_leg
    ra = rate_a_180 if rate_a_180 is not None else 0.5 * lambda_180_per_leg
    exp_180s = (rh + ra) * exp_legs
    ou_180s = _build_180_ou(legs_dist, rh + ra, min_line=2.5, max_line=34.5)
    home_180s_ou = _build_180_ou(legs_dist, rh, min_line=0.5, max_line=18.5)
    away_180s_ou = _build_180_ou(legs_dist, ra, min_line=0.5, max_line=18.5)
    most_180s = _build_most_180s(legs_dist, rh, ra)

    hz_h = hazards_h or HIGH_OUT_BASE_HAZARDS
    hz_a = hazards_a or HIGH_OUT_BASE_HAZARDS

    if format_type == "legs" or exact_legs_dist is None:
        won_pairs = [(hl, al, p) for (hl, al), p in scorelines.items()]
    else:
        won_pairs = [(leg_share_home * tot, (1.0 - leg_share_home) * tot, p) for tot, p in legs_dist.items()]

    high_out_ou: dict[str, dict[str, float]] = {}
    home_high_out_ou: dict[str, dict[str, float]] = {}
    away_high_out_ou: dict[str, dict[str, float]] = {}
    for line_k, base_v in HIGH_OUT_BASE_HAZARDS.items():
        lh = hz_h.get(line_k, base_v)
        la = hz_a.get(line_k, base_v)
        p_match_ov = sum(pr * (1.0 - math.exp(-lh * hw - la * aw)) for hw, aw, pr in won_pairs)
        high_out_ou[line_k] = {"over": round(p_match_ov, 4), "under": round(1.0 - p_match_ov, 4)}
        if line_k in ("99.5", "100.5", "110.5", "120.5"):
            ph_ov = sum(pr * (1.0 - math.exp(-lh * hw)) for hw, _aw, pr in won_pairs)
            pa_ov = sum(pr * (1.0 - math.exp(-la * aw)) for _hw, aw, pr in won_pairs)
            home_high_out_ou[line_k] = {"over": round(ph_ov, 4), "under": round(1.0 - ph_ov, 4)}
            away_high_out_ou[line_k] = {"over": round(pa_ov, 4), "under": round(1.0 - pa_ov, 4)}

    exp_co_100, co_100_ou, home_co_100_ou, away_co_100_ou = _build_co_100_ou(
        won_pairs,
        hz_h.get("99.5", HIGH_OUT_BASE_HAZARDS["99.5"]),
        hz_a.get("99.5", HIGH_OUT_BASE_HAZARDS["99.5"]),
    )

    out.update({
        "expected_180s": round(exp_180s, 3),
        "expected_180s_home": round(rh * exp_legs, 3),
        "expected_180s_away": round(ra * exp_legs, 3),
        "total_180s_ou": ou_180s,
        "home_180s_ou": home_180s_ou,
        "away_180s_ou": away_180s_ou,
        "most_180s": most_180s,
        "expected_high_out": _estimate_expected_high_out(high_out_ou),
        "high_out_ou": high_out_ou,
        "home_high_out_ou": home_high_out_ou,
        "away_high_out_ou": away_high_out_ou,
        "expected_co_100_plus": exp_co_100,
        "co_100_plus_ou": co_100_ou,
        "home_co_100_plus_ou": home_co_100_ou,
        "away_co_100_plus_ou": away_co_100_ou,
    })
    return out


def _solve_sets_dp_given_starter(
    p_home_hold: float,
    p_away_hold: float,
    sets_race_to: int,
    first_match_starter: str,
    legs_per_set: int = 3,
) -> tuple[dict[tuple[int, int], float], dict[int, float]]:
    """
    Solve exact joint (home_sets, away_sets, total_legs) DP for PDC Set Play
    (each set Best of 5 legs = first to 3 legs; set starter alternates each set).
    """
    set_hf = _solve_dp_given_starter(p_home_hold, p_away_hold, legs_per_set, "home")
    set_af = _solve_dp_given_starter(p_home_hold, p_away_hold, legs_per_set, "away")

    def _split_leg_outcomes(finals: dict[tuple[int, int], float]) -> tuple[dict[int, float], dict[int, float]]:
        hw: dict[int, float] = {}
        aw: dict[int, float] = {}
        for (hl, al), p in finals.items():
            tot = hl + al
            if hl > al:
                hw[tot] = hw.get(tot, 0.0) + p
            else:
                aw[tot] = aw.get(tot, 0.0) + p
        return hw, aw

    trans = {
        "home": _split_leg_outcomes(set_hf),
        "away": _split_leg_outcomes(set_af),
    }

    # State: (hs, as, tot_legs) -> probability
    dp: dict[tuple[int, int, int], float] = {(0, 0, 0): 1.0}
    final_scores: dict[tuple[int, int], float] = {}
    final_legs: dict[int, float] = {}

    for set_idx in range(2 * sets_race_to - 1):
        starter = first_match_starter if (set_idx % 2 == 0) else ("away" if first_match_starter == "home" else "home")
        h_leg_map, a_leg_map = trans[starter]
        next_dp: dict[tuple[int, int, int], float] = {}
        for (hs, as_, cur_legs), prob in dp.items():
            if prob <= 1e-12:
                continue
            for l_add, p_l in h_leg_map.items():
                nh, nl = hs + 1, cur_legs + l_add
                p_new = prob * p_l
                if nh == sets_race_to:
                    final_scores[(nh, as_)] = final_scores.get((nh, as_), 0.0) + p_new
                    final_legs[nl] = final_legs.get(nl, 0.0) + p_new
                else:
                    key = (nh, as_, nl)
                    next_dp[key] = next_dp.get(key, 0.0) + p_new
            for l_add, p_l in a_leg_map.items():
                na, nl = as_ + 1, cur_legs + l_add
                p_new = prob * p_l
                if na == sets_race_to:
                    final_scores[(hs, na)] = final_scores.get((hs, na), 0.0) + p_new
                    final_legs[nl] = final_legs.get(nl, 0.0) + p_new
                else:
                    key = (hs, na, nl)
                    next_dp[key] = next_dp.get(key, 0.0) + p_new
        dp = next_dp
        if not dp:
            break

    return final_scores, final_legs


def predict_top_down(
    home: PlayerProfile,
    away: PlayerProfile,
    race_to: int = 6,
    format_type: str = "legs",
    p_home_starts_leg1: float = 0.50,
    tour: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Full Top-Down analytic forecast for either Leg Play or PDC Set Play."""
    leg_probs = estimate_matchup_leg_probs(home, away, tour=tour)
    p_hh = leg_probs["p_home_hold"]
    p_ah = leg_probs["p_away_hold"]

    exact_legs_dist: dict[int, float] | None = None
    if format_type == "sets":
        s_h, legs_h = _solve_sets_dp_given_starter(p_hh, p_ah, race_to, "home")
        s_a, legs_a = _solve_sets_dp_given_starter(p_hh, p_ah, race_to, "away")
        exact_legs_dist = {
            k: p_home_starts_leg1 * legs_h.get(k, 0.0) + (1.0 - p_home_starts_leg1) * legs_a.get(k, 0.0)
            for k in set(legs_h) | set(legs_a)
        }
    else:
        s_h = _solve_dp_given_starter(p_hh, p_ah, race_to, "home")
        s_a = _solve_dp_given_starter(p_hh, p_ah, race_to, "away")

    mixed: dict[tuple[int, int], float] = {}
    for k in set(s_h) | set(s_a):
        mixed[k] = p_home_starts_leg1 * s_h.get(k, 0.0) + (1.0 - p_home_starts_leg1) * s_a.get(k, 0.0)

    b = tour or DEFAULT_TOUR_BASELINE
    base_180_leg = b.get("r180_per_leg", DEFAULT_TOUR_BASELINE["r180_per_leg"])
    h_r180_leg = 0.85 * home.r180_per_leg + 0.15 * getattr(home, "r180_per_leg_recent", home.r180_per_leg)
    a_r180_leg = 0.85 * away.r180_per_leg + 0.15 * getattr(away, "r180_per_leg_recent", away.r180_per_leg)
    rate_h = 0.72 * h_r180_leg + 0.28 * (home.r180_per_visit * 5.25)
    rate_a = 0.72 * a_r180_leg + 0.28 * (away.r180_per_visit * 5.25)
    if rate_h + rate_a <= 0:
        rate_h = rate_a = base_180_leg
    lam_180_per_leg = max(0.05, rate_h + rate_a)

    hazards_h = compute_player_checkout_hazards(home, b)
    hazards_a = compute_player_checkout_hazards(away, b)
    leg_share_h = 0.5 * (leg_probs["p_home_hold"] + leg_probs["p_home_break"])

    summary = summarize_scorelines(
        mixed,
        race_to,
        lam_180_per_leg,
        format_type=format_type,
        exact_legs_dist=exact_legs_dist,
        rate_h_180=rate_h,
        rate_a_180=rate_a,
        hazards_h=hazards_h,
        hazards_a=hazards_a,
        leg_share_home=leg_share_h,
    )
    return {
        "model": "top_down_dp",
        **leg_probs,
        **summary,
        "scorelines_top": sorted(
            ((f"{h}-{a}", round(p, 4)) for (h, a), p in mixed.items()),
            key=lambda kv: -kv[1],
        )[:8],
    }
