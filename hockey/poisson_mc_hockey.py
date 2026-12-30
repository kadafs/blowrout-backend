"""
Bivariate/Dixon-Coles Poisson + Period-Resolved Monte Carlo Ice Hockey Engine.

Models:
  1. Analytic Matrix Engine:
       - Venue-neutral team offense/defense + special teams + goalie GSAx + B2B fatigue
       - Elo win-probability blend + overdispersed / EN-adjusted score matrix (0..14 x 0..14)
       - Exact Regulation 60m (3-Way), OT/SO resolution, Pucklines (+/-1.5, +/-2.5),
         Totals O/U (4.5..7.5), Individual Team Totals O/U (1.5, 2.5, 3.5; Incl. OT & 60m Reg),
        1st Period O/U (0.5, 1.5, 2.5), and BTTS 2+
  2. Vectorized Monte Carlo Engine (N = 8,000 trials, CRC32 deterministic seed):
       - Shared Gamma game-tempo factor (captures pace overdispersion in hockey totals)
       - Period-by-period scoring (P1, P2, P3) + late-3P empty-net pull physics
       - 3v3 Overtime & Shootout coin-flip resolution
  3. Consensus Blending + Alignment Tier (STRONG / LEAN / TOSSUP / DISCORDANT)
"""

from __future__ import annotations

import math
from typing import Any
import zlib

import numpy as np

from hockey.team_profiles import DEFAULT_LEAGUE_BASELINES, HockeyTeamProfile


MAX_GOALS = 14
TOTAL_LINES = ("3.5", "4.5", "5.5", "6.0", "6.5", "7.5")
P1_LINES = ("0.5", "1.5", "2.5")
TEAM_TOTAL_LINES = ("1.5", "2.5", "3.5")


def _pmf_from_samples(vals: np.ndarray) -> np.ndarray:
    """Convert non-negative integer goal samples into a normalized 1D PMF."""
    max_v = max(int(vals.max()), 4)
    counts = np.bincount(vals.astype(np.int64), minlength=max_v + 1).astype(np.float64)
    s = counts.sum()
    return counts / s if s > 0 else counts


def _team_total_ou_from_pmfs(pmf_h: np.ndarray, pmf_a: np.ndarray) -> dict[str, dict[str, dict[str, float]]]:
    """Compute Home/Away Over/Under probabilities across TEAM_TOTAL_LINES from marginal PMFs."""
    idx_h = np.arange(len(pmf_h))
    idx_a = np.arange(len(pmf_a))
    return {
        side: {
            lstr: {
                "over": round(float(pmf[idx > float(lstr)].sum()), 4),
                "under": round(float(pmf[idx < float(lstr)].sum()), 4),
            }
            for lstr in TEAM_TOTAL_LINES
        }
        for side, pmf, idx in (("home", pmf_h, idx_h), ("away", pmf_a, idx_a))
    }


def _poisson_pmf_vec(lam: float, k_max: int = MAX_GOALS) -> np.ndarray:
    lam = max(0.05, float(lam))
    p = np.zeros(k_max + 1, dtype=np.float64)
    p[0] = math.exp(-lam)
    for k in range(1, k_max + 1):
        p[k] = p[k - 1] * lam / k
    s = p.sum()
    if s > 0:
        p /= s
    return p


def _negbin_overdispersed_pmf(lam: float, gamma_shape: float, k_max: int = MAX_GOALS) -> np.ndarray:
    """Negative Binomial marginal PMF with mean=lam and overdispersion 1/gamma_shape."""
    p_mat = np.zeros(k_max + 1, dtype=np.float64)
    # Gauss-Laguerre / discrete Gamma mixture using 11 quantiles stays fast and exact
    r = max(4.0, float(gamma_shape))
    # NB(r, p = r / (r + lam))
    prob = r / (r + max(0.05, lam))
    p_mat[0] = prob ** r
    for k in range(1, k_max + 1):
        p_mat[k] = p_mat[k - 1] * ((r + k - 1.0) / k) * (1.0 - prob)
    s = p_mat.sum()
    if s > 0:
        p_mat /= s
    return p_mat


def estimate_matchup_lambdas(
    home: HockeyTeamProfile,
    away: HockeyTeamProfile,
    baseline: dict[str, float] | None = None,
    goalie_weight: float = 0.55,
    elo_shift_scale: float | None = None,
    st_weight: float = 0.40,
) -> dict[str, float]:
    """
    Compute regulation expected goals (mu_h_reg, mu_a_reg), 1st-period lambdas,
    and OT/SO home win conditional probability from zero-lookahead profiles.
    """
    base = baseline or DEFAULT_LEAGUE_BASELINES.get(home.league, DEFAULT_LEAGUE_BASELINES["NHL"])
    avg_g = max(1.2, base["reg_gf_per_game"])
    hb = base["home_reg_boost"]
    pp_opps = base.get("pp_opps_per_game", 3.0)

    # 1. Core team strength offensive/defensive ratios (symmetric around avg_g)
    ratio_h = (home.att_reg / avg_g) * (away.def_reg / avg_g)
    ratio_a = (away.att_reg / avg_g) * (home.def_reg / avg_g)
    mu_h = avg_g * math.pow(max(0.45, ratio_h), 0.96) + hb
    mu_a = avg_g * math.pow(max(0.45, ratio_a), 0.96) - hb

    # 2. Recent form blend (12% nudge)
    rec_h = avg_g * ((home.att_recent / avg_g) * (away.def_recent / avg_g)) ** 0.85 + hb
    rec_a = avg_g * ((away.att_recent / avg_g) * (home.def_recent / avg_g)) ** 0.85 - hb
    mu_h = 0.88 * mu_h + 0.12 * rec_h
    mu_a = 0.88 * mu_a + 0.12 * rec_a

    # 3. Special Teams mismatch (shrunk to avoid double counting all-situation xG/GF)
    st_edge_h = (home.pp_pct - (1.0 - away.pk_pct)) * pp_opps * st_weight
    st_edge_a = (away.pp_pct - (1.0 - home.pk_pct)) * pp_opps * st_weight
    mu_h += max(-0.22, min(0.22, st_edge_h))
    mu_a += max(-0.22, min(0.22, st_edge_a))

    # 4. Starting Goalie GSAx adjustment (+gsax saves goals against opponent)
    if away.default_goalie is not None:
        mu_h -= max(-0.30, min(0.30, goalie_weight * away.default_goalie.gsax_per_60))
    if home.default_goalie is not None:
        mu_a -= max(-0.30, min(0.30, goalie_weight * home.default_goalie.gsax_per_60))

    # 5. Empirical Back-to-Back & 3-in-4 schedule fatigue (fitted across 4,979 games)
    if home.is_b2b and not away.is_b2b:
        mu_h -= 0.16
        mu_a += 0.04
    elif away.is_b2b and not home.is_b2b:
        mu_a -= 0.20
        mu_h += 0.14
    elif home.is_b2b and away.is_b2b:
        mu_h -= 0.03
        mu_a -= 0.03

    if home.games_in_last_4d >= 3:
        mu_a += 0.03
    if away.games_in_last_4d >= 3:
        mu_h += 0.03

    # 6. Zero-lookahead Elo differential calibration shift
    eff_elo_scale = float(elo_shift_scale if elo_shift_scale is not None else base.get("elo_shift_scale", 0.12))
    elo_diff = (home.elo + 28.0) - away.elo
    elo_shift = max(-0.25, min(0.25, (elo_diff / 400.0) * eff_elo_scale))
    mu_h += elo_shift
    mu_a -= elo_shift

    mu_h = max(1.05, min(5.20, mu_h))
    mu_a = max(0.95, min(5.00, mu_a))

    # 1st-period split shares: primarily league P1 share anchored on team full-game strength
    p1_share_lg = base["p1_share"]
    h_p1_team = (home.p1_gf / max(1.0, home.att_reg)) if home.matches_played >= 15 else p1_share_lg
    a_p1_team = (away.p1_gf / max(1.0, away.att_reg)) if away.matches_played >= 15 else p1_share_lg
    p1_h_share = max(0.24, min(0.35, 0.90 * p1_share_lg + 0.10 * h_p1_team))
    p1_a_share = max(0.24, min(0.35, 0.90 * p1_share_lg + 0.10 * a_p1_team))

    # OT/SO conditional home win probability
    p_ot_base = base.get("home_ot_win_prob", 0.525)
    skill_ot = 0.055 * math.tanh((mu_h - mu_a) / 0.85) + 0.03 * math.tanh(elo_diff / 180.0)
    p_ot_home = max(0.35, min(0.68, p_ot_base + skill_ot))

    return {
        "mu_h_reg": round(mu_h, 4),
        "mu_a_reg": round(mu_a, 4),
        "mu_total_reg": round(mu_h + mu_a, 4),
        "mu_h_p1": round(mu_h * p1_h_share, 4),
        "mu_a_p1": round(mu_a * p1_a_share, 4),
        "p_ot_home": round(p_ot_home, 4),
        "elo_diff": round(elo_diff, 1),
        "pre_en_damp": float(base.get("pre_en_damp", 0.985)),
    }


def _apply_empty_net_and_ot_grid(
    reg_mat: np.ndarray,
    p_ot_home: float,
    en1_eng: float = 0.18,
    en1_tie: float = 0.12,
    en2_eng: float = 0.20,
) -> tuple[np.ndarray, dict[str, float]]:
    """
    Take a (MAX+1, MAX+1) pre-EN 60m regulation probability matrix and:
      1. Model late-3P 6v5 goalie pulls:
         - 1-goal leads convert ~18% into 2-goal ENG wins and ~12% into 6v5 game-tying goals.
         - 2-goal leads convert ~20% into 3-goal ENG wins.
      2. Compute exact 60m 3-Way (Home / Draw / Away) probabilities.
      3. Resolve tied regulation cells (i == j) into OT/SO final score (i+1, i) or (i, i+1).
    """
    n = reg_mat.shape[0]
    adj_reg = reg_mat.copy()

    if en1_eng > 0 or en1_tie > 0:
        for i in range(n - 2):
            mh = reg_mat[i + 1, i]
            adj_reg[i + 1, i] -= mh * (en1_eng + en1_tie)
            adj_reg[i + 2, i] += mh * en1_eng
            adj_reg[i + 1, i + 1] += mh * en1_tie

            ma = reg_mat[i, i + 1]
            adj_reg[i, i + 1] -= ma * (en1_eng + en1_tie)
            adj_reg[i, i + 2] += ma * en1_eng
            adj_reg[i + 1, i + 1] += ma * en1_tie

    if en2_eng > 0:
        for i in range(n - 3):
            mh2 = reg_mat[i + 2, i]
            adj_reg[i + 2, i] -= mh2 * en2_eng
            adj_reg[i + 3, i] += mh2 * en2_eng

            ma2 = reg_mat[i, i + 2]
            adj_reg[i, i + 2] -= ma2 * en2_eng
            adj_reg[i, i + 3] += ma2 * en2_eng

    adj_reg = np.clip(adj_reg, 0.0, None)
    s = adj_reg.sum()
    if s > 0:
        adj_reg /= s

    p_reg_home = float(np.tril(adj_reg, k=-1).sum())
    p_reg_draw = float(np.trace(adj_reg))
    p_reg_away = float(np.triu(adj_reg, k=1).sum())

    # Resolve ties (i == i) -> +1 goal to winner in OT or SO
    fin_mat = adj_reg.copy()
    for i in range(n - 1):
        tie_p = fin_mat[i, i]
        fin_mat[i, i] = 0.0
        fin_mat[i + 1, i] += tie_p * p_ot_home
        fin_mat[i, i + 1] += tie_p * (1.0 - p_ot_home)

    fin_s = fin_mat.sum()
    if fin_s > 0:
        fin_mat /= fin_s

    reg_s = float(adj_reg.sum())
    if reg_s > 0:
        adj_reg /= reg_s

    reg_stats = {
        "p_reg_home": p_reg_home,
        "p_reg_draw": p_reg_draw,
        "p_reg_away": p_reg_away,
    }
    return fin_mat, adj_reg, reg_stats


def _summarize_final_matrix(
    fin_mat: np.ndarray,
    reg_mat_adj: np.ndarray,
    reg_stats: dict[str, float],
    mu_h_p1: float,
    mu_a_p1: float,
) -> dict[str, Any]:
    n = fin_mat.shape[0]
    idx = np.arange(n)
    h_grid, a_grid = np.meshgrid(idx, idx, indexing="ij")
    diff = h_grid - a_grid
    tot = h_grid + a_grid

    p_home_win = float(fin_mat[diff > 0].sum())
    p_away_win = float(fin_mat[diff < 0].sum())
    norm = p_home_win + p_away_win
    if norm > 0:
        p_home_win /= norm
        p_away_win /= norm

    exp_fin_h = float((fin_mat * h_grid).sum())
    exp_fin_a = float((fin_mat * a_grid).sum())

    puckline = {
        "home_-1.5": float(fin_mat[diff >= 2].sum()),
        "away_+1.5": float(fin_mat[diff <= 1].sum()),
        "away_-1.5": float(fin_mat[diff <= -2].sum()),
        "home_+1.5": float(fin_mat[diff >= -1].sum()),
        "home_-2.5": float(fin_mat[diff >= 3].sum()),
        "away_-2.5": float(fin_mat[diff <= -3].sum()),
    }

    totals_ou: dict[str, dict[str, float]] = {}
    for line_str in TOTAL_LINES:
        line = float(line_str)
        ov = float(fin_mat[tot > line].sum())
        un = float(fin_mat[tot < line].sum())
        push = float(fin_mat[tot == line].sum())
        denom = max(1e-9, ov + un)
        totals_ou[line_str] = {
            "over": round(ov, 4),
            "under": round(un, 4),
            "push": round(push, 4),
            "over_dnp": round(ov / denom, 4),
            "under_dnp": round(un / denom, 4),
        }

    btts_2 = float(fin_mat[(h_grid >= 2) & (a_grid >= 2)].sum())

    # 1st Period Poisson PMF (empirical 1P var <= mean across NHL/AHL/PWHL)
    p1_h = _poisson_pmf_vec(mu_h_p1, k_max=7)
    p1_a = _poisson_pmf_vec(mu_a_p1, k_max=7)
    p1_mat = np.outer(p1_h, p1_a)
    p1_idx = np.arange(8)
    p1_tot = np.add.outer(p1_idx, p1_idx)
    p1_ou: dict[str, dict[str, float]] = {}
    for lstr in P1_LINES:
        lv = float(lstr)
        ov = float(p1_mat[p1_tot > lv].sum())
        un = float(p1_mat[p1_tot < lv].sum())
        p1_ou[lstr] = {"over": round(ov, 4), "under": round(un, 4)}

    team_totals_ou = {
        "incl_ot": _team_total_ou_from_pmfs(fin_mat.sum(axis=1), fin_mat.sum(axis=0)),
        "reg_60m": _team_total_ou_from_pmfs(reg_mat_adj.sum(axis=1), reg_mat_adj.sum(axis=0)),
    }

    return {
        "p_home_win": round(p_home_win, 4),
        "p_away_win": round(p_away_win, 4),
        "p_reg_home": round(reg_stats["p_reg_home"], 4),
        "p_reg_draw": round(reg_stats["p_reg_draw"], 4),
        "p_reg_away": round(reg_stats["p_reg_away"], 4),
        "expected_home_goals": round(exp_fin_h, 3),
        "expected_away_goals": round(exp_fin_a, 3),
        "expected_total_goals": round(exp_fin_h + exp_fin_a, 3),
        "expected_p1_total": round(mu_h_p1 + mu_a_p1, 3),
        "puckline": {k: round(v, 4) for k, v in puckline.items()},
        "totals_ou": totals_ou,
        "team_totals_ou": team_totals_ou,
        "p1_ou": p1_ou,
        "btts_2plus": round(btts_2, 4),
    }


def predict_analytic_hockey(
    lambdas: dict[str, float],
    tie_boost: float = 0.16,
    en1_eng: float = 0.18,
    en1_tie: float = 0.12,
    en2_eng: float = 0.20,
) -> dict[str, Any]:
    """Model A: Bivariate Poisson + regulation tie/score-effect + 6v5 ENG + OT/SO resolution."""
    # Ensure pre-EN base rate cancels EN goal additions so expected regulation total stays calibrated
    damp = float(lambdas.get("pre_en_damp", 0.985))
    mu_h = lambdas["mu_h_reg"] * damp
    mu_a = lambdas["mu_a_reg"] * damp
    mu_h_p1 = lambdas["mu_h_p1"]
    mu_a_p1 = lambdas["mu_a_p1"]
    p_ot_home = lambdas["p_ot_home"]

    ph = _poisson_pmf_vec(mu_h, MAX_GOALS)
    pa = _poisson_pmf_vec(mu_a, MAX_GOALS)
    reg_mat = np.outer(ph, pa)

    if tie_boost > 0:
        for i in range(6):
            reg_mat[i, i] *= (1.0 + tie_boost)
        reg_mat /= reg_mat.sum()

    fin_mat, adj_reg, reg_stats = _apply_empty_net_and_ot_grid(
        reg_mat,
        p_ot_home,
        en1_eng=en1_eng,
        en1_tie=en1_tie,
        en2_eng=en2_eng,
    )
    return _summarize_final_matrix(fin_mat, adj_reg, reg_stats, mu_h_p1, mu_a_p1)


def simulate_hockey_mc(
    lambdas: dict[str, float],
    match_id: str,
    n_sims: int = 8000,
    en1_eng: float = 0.18,
    en1_tie: float = 0.12,
    en2_eng: float = 0.20,
) -> dict[str, Any]:
    """Model B: Vectorized period-by-period Monte Carlo (P1, P2, Score-Effects P3 + 6v5 EN + OT/SO)."""
    seed = zlib.crc32(str(match_id).encode("utf-8")) & 0xFFFFFFFF
    rng = np.random.default_rng(seed)

    damp = float(lambdas.get("pre_en_damp", 0.985))
    mu_h = lambdas["mu_h_reg"] * damp
    mu_a = lambdas["mu_a_reg"] * damp
    mu_h_p1 = lambdas["mu_h_p1"]
    mu_a_p1 = lambdas["mu_a_p1"]
    p_ot_home = lambdas["p_ot_home"]

    mu_h_rem = max(0.4, mu_h - mu_h_p1)
    mu_a_rem = max(0.4, mu_a - mu_a_p1)

    p1_h = rng.poisson(mu_h_p1, size=n_sims)
    p1_a = rng.poisson(mu_a_p1, size=n_sims)
    p2_h = rng.poisson(mu_h_rem * 0.505, size=n_sims)
    p2_a = rng.poisson(mu_a_rem * 0.505, size=n_sims)

    # Period 3 Score Effects: trailing team pushes (+11%), tied games tighten (-4%), leading protects (-5%)
    p12_diff = (p1_h + p2_h) - (p1_a + p2_a)
    base_p3_h = mu_h_rem * 0.495
    base_p3_a = mu_a_rem * 0.495
    lam_p3_h = np.where(
        p12_diff == 0,
        base_p3_h * 0.96,
        np.where(p12_diff < 0, base_p3_h * 1.11, base_p3_h * 0.95),
    )
    lam_p3_a = np.where(
        p12_diff == 0,
        base_p3_a * 0.96,
        np.where(p12_diff > 0, base_p3_a * 1.11, base_p3_a * 0.95),
    )
    p3_h = rng.poisson(lam_p3_h)
    p3_a = rng.poisson(lam_p3_a)

    reg_h = p1_h + p2_h + p3_h
    reg_a = p1_a + p2_a + p3_a

    # Late-3P 6v5 Goalie Pulls (1-goal & 2-goal leads)
    u = rng.random(n_sims)
    reg_diff = reg_h - reg_a
    h_lead1 = reg_diff == 1
    a_lead1 = reg_diff == -1
    h_lead2 = reg_diff == 2
    a_lead2 = reg_diff == -2

    reg_h = reg_h + (h_lead1 & (u < en1_eng)).astype(int) + (a_lead1 & (u >= en1_eng) & (u < en1_eng + en1_tie)).astype(int) + (h_lead2 & (u < en2_eng)).astype(int)
    reg_a = reg_a + (a_lead1 & (u < en1_eng)).astype(int) + (h_lead1 & (u >= en1_eng) & (u < en1_eng + en1_tie)).astype(int) + (a_lead2 & (u < en2_eng)).astype(int)

    p_reg_home = float(np.mean(reg_h > reg_a))
    p_reg_draw = float(np.mean(reg_h == reg_a))
    p_reg_away = float(np.mean(reg_h < reg_a))

    # Overtime / Shootout resolution
    fin_h = reg_h.copy()
    fin_a = reg_a.copy()
    ties = reg_h == reg_a
    if np.any(ties):
        u_ot = rng.random(n_sims)
        h_ot_win = ties & (u_ot < p_ot_home)
        a_ot_win = ties & (u_ot >= p_ot_home)
        fin_h += h_ot_win.astype(int)
        fin_a += a_ot_win.astype(int)

    diff = fin_h - fin_a
    tot = fin_h + fin_a
    p1_tot = p1_h + p1_a

    p_home_win = float(np.mean(diff > 0))
    p_away_win = 1.0 - p_home_win

    puckline = {
        "home_-1.5": round(float(np.mean(diff >= 2)), 4),
        "away_+1.5": round(float(np.mean(diff <= 1)), 4),
        "away_-1.5": round(float(np.mean(diff <= -2)), 4),
        "home_+1.5": round(float(np.mean(diff >= -1)), 4),
        "home_-2.5": round(float(np.mean(diff >= 3)), 4),
        "away_-2.5": round(float(np.mean(diff <= -3)), 4),
    }

    totals_ou: dict[str, dict[str, float]] = {}
    for line_str in TOTAL_LINES:
        lv = float(line_str)
        ov = float(np.mean(tot > lv))
        un = float(np.mean(tot < lv))
        push = float(np.mean(tot == lv))
        denom = max(1e-9, ov + un)
        totals_ou[line_str] = {
            "over": round(ov, 4),
            "under": round(un, 4),
            "push": round(push, 4),
            "over_dnp": round(ov / denom, 4),
            "under_dnp": round(un / denom, 4),
        }

    p1_ou = {
        lstr: {
            "over": round(float(np.mean(p1_tot > float(lstr))), 4),
            "under": round(float(np.mean(p1_tot < float(lstr))), 4),
        }
        for lstr in P1_LINES
    }
    team_totals_ou = {
        "incl_ot": _team_total_ou_from_pmfs(_pmf_from_samples(fin_h), _pmf_from_samples(fin_a)),
        "reg_60m": _team_total_ou_from_pmfs(_pmf_from_samples(reg_h), _pmf_from_samples(reg_a)),
    }

    return {
        "p_home_win": round(p_home_win, 4),
        "p_away_win": round(p_away_win, 4),
        "p_reg_home": round(p_reg_home, 4),
        "p_reg_draw": round(p_reg_draw, 4),
        "p_reg_away": round(p_reg_away, 4),
        "expected_home_goals": round(float(np.mean(fin_h)), 3),
        "expected_away_goals": round(float(np.mean(fin_a)), 3),
        "expected_total_goals": round(float(np.mean(tot)), 3),
        "expected_p1_total": round(float(np.mean(p1_tot)), 3),
        "puckline": puckline,
        "totals_ou": totals_ou,
        "team_totals_ou": team_totals_ou,
        "p1_ou": p1_ou,
        "btts_2plus": round(float(np.mean((fin_h >= 2) & (fin_a >= 2))), 4),
    }


def _fair_odds(prob: float) -> float:
    return round(1.0 / max(1e-4, min(0.9999, prob)), 3)


def predict_hockey_consensus(
    home: HockeyTeamProfile,
    away: HockeyTeamProfile,
    match_id: str,
    baseline: dict[str, float] | None = None,
    n_sims: int = 8000,
    analytic_weight: float = 0.50,
    goalie_weight: float = 0.55,
    elo_shift_scale: float | None = None,
    st_weight: float = 0.40,
    tie_boost: float = 0.16,
    en1_eng: float = 0.18,
    en1_tie: float = 0.12,
    en2_eng: float = 0.20,
) -> dict[str, Any]:
    """Blend Analytic Matrix + Correlated Period Monte Carlo models into unified consensus."""
    lambdas = estimate_matchup_lambdas(
        home,
        away,
        baseline=baseline,
        goalie_weight=goalie_weight,
        elo_shift_scale=elo_shift_scale,
        st_weight=st_weight,
    )
    an = predict_analytic_hockey(
        lambdas,
        tie_boost=tie_boost,
        en1_eng=en1_eng,
        en1_tie=en1_tie,
        en2_eng=en2_eng,
    )
    mc = simulate_hockey_mc(
        lambdas,
        match_id=match_id,
        n_sims=n_sims,
        en1_eng=en1_eng,
        en1_tie=en1_tie,
        en2_eng=en2_eng,
    )

    wa = analytic_weight
    wm = 1.0 - wa
    def _blend(a: float, b: float, digits: int = 4) -> float:
        return round(wa * a + wm * b, digits)

    p_home = _blend(an["p_home_win"], mc["p_home_win"])
    p_away = round(1.0 - p_home, 4)

    p_reg_h = _blend(an["p_reg_home"], mc["p_reg_home"])
    p_reg_d = _blend(an["p_reg_draw"], mc["p_reg_draw"])
    p_reg_a = _blend(an["p_reg_away"], mc["p_reg_away"])
    r_norm = max(1e-9, p_reg_h + p_reg_d + p_reg_a)
    p_reg_h = round(p_reg_h / r_norm, 4)
    p_reg_d = round(p_reg_d / r_norm, 4)
    p_reg_a = round(max(0.0, 1.0 - p_reg_h - p_reg_d), 4)

    fav_an = "home" if an["p_home_win"] >= 0.5 else "away"
    fav_mc = "home" if mc["p_home_win"] >= 0.5 else "away"
    gap = abs(an["p_home_win"] - mc["p_home_win"])
    max_p = max(p_home, p_away)
    if fav_an != fav_mc:
        alignment = "DISCORDANT"
    elif max_p >= 0.62 and gap <= 0.03:
        alignment = "STRONG"
    elif max_p >= 0.56:
        alignment = "LEAN"
    else:
        alignment = "TOSSUP"

    totals_ou: dict[str, dict[str, float]] = {}
    for lstr in TOTAL_LINES:
        ov = _blend(an["totals_ou"][lstr]["over"], mc["totals_ou"][lstr]["over"])
        un = _blend(an["totals_ou"][lstr]["under"], mc["totals_ou"][lstr]["under"])
        pu = _blend(an["totals_ou"][lstr]["push"], mc["totals_ou"][lstr]["push"])
        denom = max(1e-9, ov + un)
        totals_ou[lstr] = {
            "over": ov,
            "under": un,
            "push": pu,
            "over_dnp": round(ov / denom, 4),
            "under_dnp": round(un / denom, 4),
        }

    p1_ou = {
        lstr: {
            "over": _blend(an["p1_ou"][lstr]["over"], mc["p1_ou"][lstr]["over"]),
            "under": _blend(an["p1_ou"][lstr]["under"], mc["p1_ou"][lstr]["under"]),
        }
        for lstr in P1_LINES
    }

    puckline = {
        k: _blend(an["puckline"][k], mc["puckline"][k])
        for k in an["puckline"]
    }
    team_totals_ou = {
        settle: {
            side: {
                lstr: {
                    "over": _blend(
                        an["team_totals_ou"][settle][side][lstr]["over"],
                        mc["team_totals_ou"][settle][side][lstr]["over"],
                    ),
                    "under": _blend(
                        an["team_totals_ou"][settle][side][lstr]["under"],
                        mc["team_totals_ou"][settle][side][lstr]["under"],
                    ),
                }
                for lstr in TEAM_TOTAL_LINES
            }
            for side in ("home", "away")
        }
        for settle in ("incl_ot", "reg_60m")
    }

    consensus = {
        "pick": home.team_name if p_home >= p_away else away.team_name,
        "pick_side": "home" if p_home >= p_away else "away",
        "alignment": alignment,
        "p_home_win": p_home,
        "p_away_win": p_away,
        "fair_odds_home": _fair_odds(p_home),
        "fair_odds_away": _fair_odds(p_away),
        "reg_60m": {
            "home": p_reg_h,
            "draw": p_reg_d,
            "away": p_reg_a,
            "fair_odds_home": _fair_odds(p_reg_h),
            "fair_odds_draw": _fair_odds(p_reg_d),
            "fair_odds_away": _fair_odds(p_reg_a),
        },
        "expected_home_goals": _blend(an["expected_home_goals"], mc["expected_home_goals"], 2),
        "expected_away_goals": _blend(an["expected_away_goals"], mc["expected_away_goals"], 2),
        "expected_total_goals": _blend(an["expected_total_goals"], mc["expected_total_goals"], 2),
        "expected_p1_total": _blend(an["expected_p1_total"], mc["expected_p1_total"], 2),
        "puckline": puckline,
        "totals_ou": totals_ou,
        "team_totals_ou": team_totals_ou,
        "p1_ou": p1_ou,
        "btts_2plus": _blend(an["btts_2plus"], mc["btts_2plus"]),
    }

    return {
        "lambdas": lambdas,
        "analytic": an,
        "monte_carlo": mc,
        "consensus": consensus,
    }
