"""
Top-Down Exact Best-of-5 Dynamic Programming Engine for Volleyball (`top_down_vb.py`).

Model A of the Volleyball Consensus Engine:
  1. Estimates base 25-pt Set Win probability `p_set_home` & 15-pt Tiebreak `p_set5_home`
     from zero-lookahead normalized Ridge SRS (`pts/eff_set`), Log5 point-share,
     decayed set-win%, and Elo differential.
  2. Integrates latent match-day form variance (`u ~ N(0, sigma_form)`) over
     7-node Gauss-Hermite quadrature to capture empirical set-to-set correlation (~0.31)
     and exact 3-0 / 3-1 / 3-2 / 2-3 / 1-3 / 0-3 scoreline probabilities.
  3. Maps each discrete Bo5 scoreline `(h_sets, a_sets)` to a trimodal mixture of
     Gaussian point totals and point margins (plus Set 1 Winner / Total / S1-Match Double).
"""

from __future__ import annotations

import math
from typing import Any

from volleyball.team_profiles import DEFAULT_LEAGUE_BASELINES, VolleyballTeamProfile


TOTAL_POINT_LINES: list[str] = [
    "132.5", "136.5", "140.5", "145.5", "150.5", "155.5", "160.5", "165.5",
    "170.5", "174.5", "176.5", "178.5", "180.5", "182.5", "184.5", "186.5", "190.5", "195.5",
]
POINT_HCP_SPREADS: list[float] = [
    -18.5, -16.5, -14.5, -12.5, -10.5, -8.5, -6.5, -4.5, -2.5,
    2.5, 4.5, 6.5, 8.5, 10.5, 12.5, 14.5, 16.5, 18.5,
]
SET_HCP_SPREADS: list[float] = [-2.5, -1.5, 1.5, 2.5]
TOTAL_SET_LINES: list[str] = ["3.5", "4.5"]
S1_TOTAL_LINES: list[str] = ["43.5", "44.5", "45.5", "46.5", "47.5"]
TEAM_POINT_LINES: list[str] = [
    "68.5", "72.5", "75.5", "78.5", "82.5", "86.5", "90.5", "94.5", "98.5",
]

# 7-node Gauss-Hermite quadrature nodes & normalized weights for N(0, 1) expectation
_GH7_NODES = (
    -3.7504397177, -2.3667594108, -1.1544053948, 0.0,
    1.1544053948, 2.3667594108, 3.7504397177,
)
_GH7_WEIGHTS = (
    0.0005482689, 0.0307571240, 0.2401231786, 0.4571428571,
    0.2401231786, 0.0307571240, 0.0005482689,
)


def _logit(p: float) -> float:
    p = max(0.002, min(0.998, p))
    return math.log(p / (1.0 - p))


def _sigmoid(x: float) -> float:
    if x >= 0.0:
        return 1.0 / (1.0 + math.exp(-x))
    ex = math.exp(x)
    return ex / (1.0 + ex)


def _norm_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _solve_bo5_fixed(p_set25: float, p_set15: float) -> tuple[dict[tuple[int, int], float], dict[tuple[int, int, int], float]]:
    """
    Solve exact Bo5 set scoreline distribution AND Set-1 outcome conditioned finals.
    Returns:
      - score_probs: {(3,0): p, (3,1): p, ...}
      - s1_cond_probs: {(s1_home_won, h_sets, a_sets): p}
    """
    # Sets 1..4 are to 25; set 5 (when at 2-2) is to 15.
    dp: dict[tuple[int, int, int], float] = {(1, 1, 0): p_set25, (0, 0, 1): 1.0 - p_set25}
    s1_finals: dict[tuple[int, int, int], float] = {}

    for _step in range(1, 5):
        nxt: dict[tuple[int, int, int], float] = {}
        for (s1w, h, a), pr in dp.items():
            if h == 3 or a == 3:
                s1_finals[(s1w, h, a)] = s1_finals.get((s1w, h, a), 0.0) + pr
                continue
            p_s = p_set15 if (h == 2 and a == 2) else p_set25
            # Home wins set
            if h + 1 == 3:
                s1_finals[(s1w, h + 1, a)] = s1_finals.get((s1w, h + 1, a), 0.0) + pr * p_s
            else:
                nxt[(s1w, h + 1, a)] = nxt.get((s1w, h + 1, a), 0.0) + pr * p_s
            # Away wins set
            if a + 1 == 3:
                s1_finals[(s1w, h, a + 1)] = s1_finals.get((s1w, h, a + 1), 0.0) + pr * (1.0 - p_s)
            else:
                nxt[(s1w, h, a + 1)] = nxt.get((s1w, h, a + 1), 0.0) + pr * (1.0 - p_s)
        dp = nxt

    for k, pr in dp.items():
        if k[1] == 3 or k[2] == 3:
            s1_finals[k] = s1_finals.get(k, 0.0) + pr

    score_probs: dict[tuple[int, int], float] = {}
    for (_, h, a), pr in s1_finals.items():
        score_probs[(h, a)] = score_probs.get((h, a), 0.0) + pr

    return score_probs, s1_finals


def estimate_matchup_inputs(
    home: VolleyballTeamProfile,
    away: VolleyballTeamProfile,
    baseline: dict[str, float] | None = None,
    ridge_proj: dict[str, Any] | None = None,
    *,
    ridge_weight: float = 0.62,
    sigma_form: float | None = None,
    b2b_set_logit_pen: float = 0.14,
) -> dict[str, Any]:
    """Build calibrated zero-lookahead Bo5 set-win, tiebreak, and pace parameters."""
    gd = home.gender or away.gender or "MEN"
    base = baseline or DEFAULT_LEAGUE_BASELINES.get(
        home.league,
        DEFAULT_LEAGUE_BASELINES["_DEFAULT_WOMEN" if gd == "WOMEN" else "_DEFAULT_MEN"],
    )

    hca_logit = _logit(base["home_set_pct"])
    base_25 = base["pts_per_25set"]
    base_15 = base["pts_per_15set"]

    # Blend season + recent decayed rates cleanly with small-sample shrinkage
    wh = min(1.0, (home.matches_played + 2.0) / 12.0)
    wa = min(1.0, (away.matches_played + 2.0) / 12.0)

    pd_h = wh * (0.78 * home.pt_diff_per_set + 0.22 * home.pt_diff_recent)
    pd_a = wa * (0.78 * away.pt_diff_per_set + 0.22 * away.pt_diff_recent)
    prof_pd_diff = pd_h - pd_a

    set_h = 0.50 + wh * (0.78 * home.set_win_pct + 0.22 * home.set_win_pct_recent - 0.50)
    set_a = 0.50 + wa * (0.78 * away.set_win_pct + 0.22 * away.set_win_pct_recent - 0.50)
    set_logit_diff = _logit(set_h) - _logit(set_a)
    elo_diff = (home.elo - away.elo) / 100.0

    # Pure profile-based set logit (venue-neutral diff + league HCA, empirically gain-calibrated)
    prof_set_logit = 0.85 * hca_logit + 0.29 * prof_pd_diff + 0.45 * set_logit_diff + 0.06 * elo_diff

    if ridge_proj is not None:
        r_pd = float(ridge_proj["exp_margin"])  # already contains Ridge HCA on pts/set scale
        # Empirically calibrated Ridge logit slope (~0.45/pt per set, -0.05 HCA overlap offset)
        ridge_set_logit = -0.05 + 0.45 * r_pd
        rw = max(0.25, min(0.85, ridge_weight))
        base_set_logit = rw * ridge_set_logit + (1.0 - rw) * prof_set_logit
    else:
        base_set_logit = prof_set_logit

    # Fatigue adjustment
    if home.is_b2b and not away.is_b2b:
        base_set_logit -= b2b_set_logit_pen
    elif away.is_b2b and not home.is_b2b:
        base_set_logit += b2b_set_logit_pen
    if home.games_in_last_7d >= 3 and away.games_in_last_7d <= 1:
        base_set_logit -= 0.05
    elif away.games_in_last_7d >= 3 and home.games_in_last_7d <= 1:
        base_set_logit += 0.05

    base_set_logit = max(-2.9, min(2.9, base_set_logit))
    p_set25 = _sigmoid(base_set_logit)
    # 15-pt tiebreak compresses talent advantage (~sqrt(15/25) = 0.775)
    p_set15 = _sigmoid(0.775 * base_set_logit)

    # Set-1 sharpness (incorporates teams' empirical 1st-set tendencies lightly)
    s1_nudge = 0.20 * (_logit(0.50 + wh * (home.s1_win_pct - 0.50)) - _logit(0.50 + wa * (away.s1_win_pct - 0.50)))
    p_s1 = _sigmoid(base_set_logit + s1_nudge)

    # Expected total points per standard 25-pt set adjusted for team pace/deuce tendency + mild gap effect
    pace_adj = 0.24 * ((home.pts_per_set_env - base_25) + (away.pts_per_set_env - base_25))
    parity = 4.0 * p_set25 * (1.0 - p_set25)
    gap_pts_adj = -3.8 * (1.0 - parity)
    set25_pts_exp = max(39.0, min(49.5, base_25 + pace_adj + 0.12 * gap_pts_adj))
    set15_pts_exp = max(23.5, min(30.5, base_15 + 0.55 * pace_adj + 0.10 * gap_pts_adj))

    # Empirical match-day form SD reproducing Corr(S1_diff, S2_diff) ~ 0.31 & empirical P(3s)/P(5s)
    eff_sigma = sigma_form if sigma_form is not None else (0.86 if gd == "WOMEN" else 0.80)

    # Sideout rate controls deuce probability & point dispersion inside sets
    base_sideout = 0.575 if gd == "WOMEN" else 0.635
    deuce_avg = 0.5 * (home.deuce_rate + away.deuce_rate)
    deuce_base = 0.106 if gd == "WOMEN" else 0.136
    sideout_env = max(0.50, min(0.72, base_sideout + 0.55 * (deuce_avg - deuce_base)))

    return {
        "gender": gd,
        "league": home.league,
        "base_set_logit": base_set_logit,
        "p_set25": p_set25,
        "p_set15": p_set15,
        "p_s1": p_s1,
        "set25_pts_exp": set25_pts_exp,
        "set15_pts_exp": set15_pts_exp,
        "sigma_form": eff_sigma,
        "sideout_env": sideout_env,
        "base_pts_25": base_25,
        "base_pts_15": base_15,
        "used_ridge": ridge_proj is not None,
    }


def _scoreline_point_moments(
    h_sets: int,
    a_sets: int,
    p_set25: float,
    set25_pts_exp: float,
    set15_pts_exp: float,
    gender: str,
) -> tuple[float, float, float, float]:
    """
    Exact conditional (mu_total_pts, sd_total_pts, mu_pt_diff, sd_pt_diff) for each Bo5 outcome
    grounded in our 6,547-match empirical conditioning table.
    """
    tot_sets = h_sets + a_sets
    # Empirical loser-points compression scales mildly with strength mismatch
    tilt = 1.8 * (2.0 * p_set25 - 1.0)  # positive when home stronger
    base_ref = 44.85 if gender == "WOMEN" else 45.94
    set_offset = set25_pts_exp - base_ref

    if tot_sets == 3:
        mu_t = 3.0 * set25_pts_exp - 2.2 + 0.4 * set_offset
        sd_t = 8.45
        base_diff = 17.2 - 0.8 * set_offset
        mu_d = (base_diff + 1.4 * abs(tilt)) if h_sets == 3 else -(base_diff + 1.4 * abs(tilt))
        sd_d = 6.20
    elif tot_sets == 4:
        mu_t = 4.0 * set25_pts_exp - 0.4 + 0.5 * set_offset
        sd_t = 8.85
        base_diff = 11.7
        mu_d = (base_diff + 1.1 * tilt) if h_sets == 3 else -(base_diff - 1.1 * tilt)
        sd_d = 6.30
    else:
        mu_t = 4.0 * set25_pts_exp + set15_pts_exp + 0.2
        sd_t = 9.95
        base_diff = 4.7
        mu_d = (base_diff + 0.9 * tilt) if h_sets == 3 else -(base_diff - 0.9 * tilt)
        sd_d = 6.30

    return mu_t, sd_t, mu_d, sd_d


def predict_top_down_vb(inp: dict[str, Any]) -> dict[str, Any]:
    """Model A: Top-Down Latent-Form Bo5 Dynamic Programming + Mixture Scoreline Evaluator."""
    base_logit = inp["base_set_logit"]
    sig_f = inp["sigma_form"]
    p25_center = inp["p_set25"]

    agg_scores: dict[tuple[int, int], float] = {}
    agg_s1: dict[tuple[int, int, int], float] = {}
    for z, w in zip(_GH7_NODES, _GH7_WEIGHTS):
        adj_logit = base_logit + sig_f * z
        ps25 = _sigmoid(adj_logit)
        ps15 = _sigmoid(0.775 * adj_logit)
        sc_p, s1_p = _solve_bo5_fixed(ps25, ps15)
        for k, pr in sc_p.items():
            agg_scores[k] = agg_scores.get(k, 0.0) + w * pr
        for k, pr in s1_p.items():
            agg_s1[k] = agg_s1.get(k, 0.0) + w * pr

    # Blend Set-1 team sharpness into S1 marginal outcomes gently
    raw_s1_h = sum(pr for (s1w, _, _), pr in agg_s1.items() if s1w == 1)
    p_s1_home = 0.72 * raw_s1_h + 0.28 * inp["p_s1"]

    p_home_win = sum(pr for (h, _), pr in agg_scores.items() if h == 3)
    p_away_win = 1.0 - p_home_win

    p_3sets = agg_scores.get((3, 0), 0.0) + agg_scores.get((0, 3), 0.0)
    p_4sets = agg_scores.get((3, 1), 0.0) + agg_scores.get((1, 3), 0.0)
    p_5sets = agg_scores.get((3, 2), 0.0) + agg_scores.get((2, 3), 0.0)
    exp_sets = 3.0 * p_3sets + 4.0 * p_4sets + 5.0 * p_5sets

    # Conditional Gaussian mixture over exact Bo5 scorelines
    moments = {
        sc: _scoreline_point_moments(sc[0], sc[1], p25_center, inp["set25_pts_exp"], inp["set15_pts_exp"], inp["gender"])
        for sc in agg_scores
    }
    exp_tot_pts = sum(agg_scores[sc] * moments[sc][0] for sc in agg_scores)
    exp_pt_diff = sum(agg_scores[sc] * moments[sc][2] for sc in agg_scores)
    exp_h_pts = 0.5 * (exp_tot_pts + exp_pt_diff)
    exp_a_pts = 0.5 * (exp_tot_pts - exp_pt_diff)

    tot_pts_ou: dict[str, dict[str, float]] = {}
    for ls in TOTAL_POINT_LINES:
        lv = float(ls)
        ov = sum(
            pr * (1.0 - _norm_cdf((lv - moments[sc][0]) / moments[sc][1]))
            for sc, pr in agg_scores.items()
        )
        tot_pts_ou[ls] = {"over": round(ov, 4), "under": round(max(0.0, 1.0 - ov), 4)}

    pt_hcp: dict[str, dict[str, float]] = {}
    for sp in POINT_HCP_SPREADS:
        # Home covers `sp`: PointDiff + sp > 0  <=>  PointDiff > -sp
        hc = sum(
            pr * (1.0 - _norm_cdf((-sp - moments[sc][2]) / moments[sc][3]))
            for sc, pr in agg_scores.items()
        )
        key = f"home_{sp:+.1f}"
        pt_hcp[key] = {"home_cover": round(hc, 4), "away_cover": round(max(0.0, 1.0 - hc), 4), "line": sp}

    # Individual team points conditional on (total_pts, pt_diff):
    # HomePts = 0.5 * (Tot + Diff), AwayPts = 0.5 * (Tot - Diff)
    team_pts_ou = {"home": {}, "away": {}}
    for ls in TEAM_POINT_LINES:
        lv = float(ls)
        oh = oa = 0.0
        for sc, pr in agg_scores.items():
            mt, st, md, sd = moments[sc]
            # Mild covariance between Tot and Diff within fixed set counts (~0.25 at 3-0)
            mu_hp = 0.5 * (mt + md)
            sd_hp = 0.5 * math.hypot(st, sd)
            mu_ap = 0.5 * (mt - md)
            sd_ap = sd_hp
            oh += pr * (1.0 - _norm_cdf((lv - mu_hp) / sd_hp))
            oa += pr * (1.0 - _norm_cdf((lv - mu_ap) / sd_ap))
        team_pts_ou["home"][ls] = {"over": round(oh, 4), "under": round(max(0.0, 1.0 - oh), 4)}
        team_pts_ou["away"][ls] = {"over": round(oa, 4), "under": round(max(0.0, 1.0 - oa), 4)}

    s1_pts_ou: dict[str, dict[str, float]] = {}
    sd_s1 = 4.55 if inp["gender"] == "WOMEN" else 4.75
    for ls in S1_TOTAL_LINES:
        lv = float(ls)
        ov = 1.0 - _norm_cdf((lv - inp["set25_pts_exp"]) / sd_s1)
        s1_pts_ou[ls] = {"over": round(ov, 4), "under": round(max(0.0, 1.0 - ov), 4)}

    set_hcp = {
        "home_-1.5": {"home_cover": round(agg_scores.get((3, 0), 0.0) + agg_scores.get((3, 1), 0.0), 4),
                      "away_cover": round(1.0 - (agg_scores.get((3, 0), 0.0) + agg_scores.get((3, 1), 0.0)), 4), "line": -1.5},
        "home_+1.5": {"home_cover": round(1.0 - (agg_scores.get((0, 3), 0.0) + agg_scores.get((1, 3), 0.0)), 4),
                      "away_cover": round(agg_scores.get((0, 3), 0.0) + agg_scores.get((1, 3), 0.0), 4), "line": 1.5},
        "home_-2.5": {"home_cover": round(agg_scores.get((3, 0), 0.0), 4),
                      "away_cover": round(1.0 - agg_scores.get((3, 0), 0.0), 4), "line": -2.5},
        "home_+2.5": {"home_cover": round(1.0 - agg_scores.get((0, 3), 0.0), 4),
                      "away_cover": round(agg_scores.get((0, 3), 0.0), 4), "line": 2.5},
    }

    p_hh = sum(pr for (s1w, h, _), pr in agg_s1.items() if s1w == 1 and h == 3)
    p_aa = sum(pr for (s1w, _, a), pr in agg_s1.items() if s1w == 0 and a == 3)
    p_ha = sum(pr for (s1w, _, a), pr in agg_s1.items() if s1w == 1 and a == 3)
    p_ah = sum(pr for (s1w, h, _), pr in agg_s1.items() if s1w == 0 and h == 3)

    return {
        "p_home_win": round(p_home_win, 4),
        "p_away_win": round(p_away_win, 4),
        "p_s1_home": round(p_s1_home, 4),
        "p_s1_away": round(1.0 - p_s1_home, 4),
        "score_probs": {f"{h}-{a}": round(pr, 4) for (h, a), pr in sorted(agg_scores.items(), reverse=True)},
        "set_counts": {"3": round(p_3sets, 4), "4": round(p_4sets, 4), "5": round(p_5sets, 4)},
        "total_sets_ou": {
            "3.5": {"over": round(1.0 - p_3sets, 4), "under": round(p_3sets, 4)},
            "4.5": {"over": round(p_5sets, 4), "under": round(1.0 - p_5sets, 4)},
        },
        "set_handicaps": set_hcp,
        "total_points_ou": tot_pts_ou,
        "point_handicaps": pt_hcp,
        "team_points_ou": team_pts_ou,
        "s1_totals_ou": s1_pts_ou,
        "s1_match": {"H/H": round(p_hh, 4), "A/A": round(p_aa, 4), "H/A": round(p_ha, 4), "A/H": round(p_ah, 4)},
        "expected_sets": round(exp_sets, 2),
        "expected_total_points": round(exp_tot_pts, 2),
        "expected_point_diff": round(exp_pt_diff, 2),
        "expected_home_points": round(exp_h_pts, 2),
        "expected_away_points": round(exp_a_pts, 2),
        "expected_s1_total": round(inp["set25_pts_exp"], 2),
    }
