"""Handball Prediction Engine: Analytic Bivariate Half Model + Correlated 2-Half Student-t Monte Carlo."""

from __future__ import annotations

import math
from typing import Any
import zlib

import numpy as np

from handball.team_profiles import DEFAULT_LEAGUE_BASELINES, HandballTeamProfile


FT_TOTAL_LINES: list[str] = [
    "49.5", "51.5", "53.5", "55.5", "56.5", "57.5", "58.5",
    "59.5", "60.5", "61.5", "62.5", "63.5", "65.5", "67.5", "69.5",
]
H1_TOTAL_LINES: list[str] = [
    "24.5", "25.5", "26.5", "27.5", "28.5", "29.5", "30.5", "31.5", "32.5", "33.5", "34.5",
]
TEAM_TOTAL_LINES: list[str] = [
    "23.5", "24.5", "25.5", "26.5", "27.5", "28.5", "29.5", "30.5", "31.5", "32.5", "33.5", "34.5",
]
FT_HCP_SPREADS: list[float] = [
    -9.5, -7.5, -6.5, -5.5, -4.5, -3.5, -2.5, -1.5, -0.5,
    0.5, 1.5, 2.5, 3.5, 4.5, 5.5, 6.5, 7.5, 9.5,
]
H1_HCP_SPREADS: list[float] = [-4.5, -3.5, -2.5, -1.5, -0.5, 0.5, 1.5, 2.5, 3.5, 4.5]

# Empirically derived 4x4 correlation matrices for [H1_h, H1_a, H2_h, H2_a] from 7,215 matches.
CORR_4X4_MEN = np.array([
    [1.000,  0.040,  0.230,  0.026],
    [0.040,  1.000,  0.002,  0.215],
    [0.230,  0.002,  1.000,  0.086],
    [0.026,  0.215,  0.086,  1.000],
], dtype=np.float64)

CORR_4X4_WOMEN = np.array([
    [1.000, -0.063,  0.309, -0.079],
    [-0.063, 1.000, -0.121,  0.261],
    [0.309, -0.121,  1.000, -0.003],
    [-0.079, 0.261, -0.003,  1.000],
], dtype=np.float64)


def _ensure_psd_cholesky(corr: np.ndarray) -> np.ndarray:
    vals, vecs = np.linalg.eigh(corr)
    vals = np.maximum(vals, 1e-6)
    psd = vecs @ np.diag(vals) @ vecs.T
    d = np.sqrt(np.diag(psd))
    psd = psd / np.outer(d, d)
    return np.linalg.cholesky(psd)


_CHOL_MEN = _ensure_psd_cholesky(CORR_4X4_MEN)
_CHOL_WOMEN = _ensure_psd_cholesky(CORR_4X4_WOMEN)

# Precomputed Student-t CDF tables on [-12, 12] for O(1) scalar lookup without SciPy
_T_GRID_PTS = np.linspace(-12.0, 12.0, 2401)
_T_CDF_CACHE: dict[int, np.ndarray] = {}


def _get_t_cdf_table(df_key: int) -> np.ndarray:
    tbl = _T_CDF_CACHE.get(df_key)
    if tbl is not None:
        return tbl
    df = float(df_key)
    log_c = math.lgamma(0.5 * (df + 1.0)) - math.lgamma(0.5 * df) - 0.5 * math.log(df * math.pi)
    c = math.exp(log_c)
    dx = float(_T_GRID_PTS[1] - _T_GRID_PTS[0])
    pdf = c * np.power(1.0 + (_T_GRID_PTS * _T_GRID_PTS) / df, -0.5 * (df + 1.0))
    cdf = np.cumsum(pdf) * dx
    cdf = cdf / max(1e-9, float(cdf[-1]))
    cdf = np.clip(cdf, 1e-6, 1.0 - 1e-6)
    _T_CDF_CACHE[df_key] = cdf
    return cdf


def _norm_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _student_t_cdf(z: float, df: float = 12.0) -> float:
    """O(1) linearly-interpolated Student-t CDF using precomputed grid."""
    if z <= -12.0:
        return 1e-6
    if z >= 12.0:
        return 1.0 - 1e-6
    if df >= 60.0:
        return _norm_cdf(z)
    tbl = _get_t_cdf_table(int(round(df)))
    pos = (z + 12.0) * 100.0
    idx = int(pos)
    if idx >= 2400:
        return float(tbl[-1])
    frac = pos - idx
    return float(tbl[idx] + frac * (tbl[idx + 1] - tbl[idx]))


def _student_t_sf_vec(zs: np.ndarray, df: float = 12.0) -> np.ndarray:
    return np.array([1.0 - _student_t_cdf(float(v), df=df) for v in zs], dtype=np.float64)


def estimate_matchup_expectations(
    home: HandballTeamProfile,
    away: HandballTeamProfile,
    baseline: dict[str, float] | None = None,
    ridge_proj: dict[str, Any] | None = None,
    *,
    recent_weight: float = 0.20,
    ridge_weight: float = 0.80,
    elo_shift_scale: float | None = None,
    hca_elo: float = 26.0,
    home_boost_mult: float = 1.0,
    b2b_penalty: float = 0.35,
    short_rest_penalty: float = 0.12,
    t_df: float = 14.0,
    compress_2h: float = 0.14,
) -> dict[str, Any]:
    """Compute zero-lookahead half expectations, calibrated conditional SDs, and matchup features."""
    gd = home.gender or away.gender or "MEN"
    fallback = "_DEFAULT_WOMEN" if gd == "WOMEN" else "_DEFAULT_MEN"
    base = baseline or DEFAULT_LEAGUE_BASELINES.get(home.league, DEFAULT_LEAGUE_BASELINES[fallback])

    avg_gf = base["reg_gf_per_game"]
    home_boost = base["home_reg_boost"] * home_boost_mult
    h1_base = base["h1_share"]

    # Shrink thin-sample team rates cleanly toward league baseline
    wh = min(1.0, (home.matches_played + 2.0) / 14.0)
    wa = min(1.0, (away.matches_played + 2.0) / 14.0)

    att_h = wh * ((1.0 - recent_weight) * home.att_reg + recent_weight * home.att_recent) + (1.0 - wh) * avg_gf
    def_h = wh * ((1.0 - recent_weight) * home.def_reg + recent_weight * home.def_recent) + (1.0 - wh) * avg_gf
    att_a = wa * ((1.0 - recent_weight) * away.att_reg + recent_weight * away.att_recent) + (1.0 - wa) * avg_gf
    def_a = wa * ((1.0 - recent_weight) * away.def_reg + recent_weight * away.def_recent) + (1.0 - wa) * avg_gf

    # Venue-neutral profile deviations around league average
    prof_tot_dev = (att_h - avg_gf) + (def_a - avg_gf) + (att_a - avg_gf) + (def_h - avg_gf)
    prof_mar_pure = ((att_h - avg_gf) + (def_a - avg_gf)) - ((att_a - avg_gf) + (def_h - avg_gf))
    hca_goals = 2.0 * home_boost
    elo_mar_pure = (home.elo - away.elo) / 40.0

    # Combine opponent-adjusted Ridge SRS with decayed team stats using zero-lookahead OLS-informed structure
    if ridge_proj is not None:
        r_tot_dev = float(ridge_proj["exp_total"]) - 2.0 * avg_gf
        r_mar = float(ridge_proj["exp_margin"])
        mu_tot = 2.0 * avg_gf + 0.62 * prof_tot_dev + 0.50 * r_tot_dev + 0.16
        # Avoid HCA double-counting since r_mar includes Ridge's estimated HCA
        w_r = max(0.35, min(0.92, ridge_weight))
        mu_mar = w_r * r_mar + (1.0 - w_r) * (prof_mar_pure + hca_goals) + 0.12 * elo_mar_pure
    else:
        mu_tot = 2.0 * avg_gf + 0.85 * prof_tot_dev + 0.16
        mu_mar = hca_goals + 0.88 * prof_mar_pure + 0.24 * elo_mar_pure

    # Schedule congestion & B2B adjustments primarily shift expected margin rather than biasing total
    if home.is_b2b and not away.is_b2b:
        mu_mar -= b2b_penalty
    elif away.is_b2b and not home.is_b2b:
        mu_mar += b2b_penalty
    if home.games_in_last_7d >= 3 and away.games_in_last_7d <= 1:
        mu_mar -= short_rest_penalty
    elif away.games_in_last_7d >= 3 and home.games_in_last_7d <= 1:
        mu_mar += short_rest_penalty

    mu_h = max(17.5, min(45.0, 0.5 * (mu_tot + mu_mar)))
    mu_a = max(17.5, min(45.0, 0.5 * (mu_tot - mu_mar)))

    # Half shares blended strongly toward empirical league 1H fraction (~0.495)
    h1_sh_h = 0.72 * h1_base + 0.14 * home.h1_share_off + 0.14 * away.h1_share_def
    h1_sh_a = 0.72 * h1_base + 0.14 * away.h1_share_off + 0.14 * home.h1_share_def
    h1_sh_h = max(0.45, min(0.54, h1_sh_h))
    h1_sh_a = max(0.45, min(0.54, h1_sh_a))

    mu_h_h1 = mu_h * h1_sh_h
    mu_a_h1 = mu_a * h1_sh_a
    mu_h_h2 = mu_h - mu_h_h1
    mu_a_h2 = mu_a - mu_a_h1

    # Calibrated conditional residual SDs (~6.65 Total; ~5.08 Men / ~5.58 Women Margin)
    cond_tot_anchor = 6.65
    cond_mar_anchor = 5.58 if gd == "WOMEN" else 5.08
    sd_total = 0.70 * cond_tot_anchor + 0.15 * home.total_sd_team + 0.15 * away.total_sd_team
    sd_margin = 0.75 * cond_mar_anchor + 0.125 * home.margin_sd_team + 0.125 * away.margin_sd_team
    sd_total = max(5.2, min(8.2, sd_total))
    sd_margin = max(4.3, min(7.2, sd_margin))

    # Scale variance for t_df so Var(sigma * t_df) = sigma^2 * df / (df - 2)
    t_var_factor = math.sqrt(max(1.05, t_df / max(2.5, t_df - 2.0)))

    return {
        "gender": gd,
        "league": home.league,
        "home_team": home.team,
        "away_team": away.team,
        "mu_home": mu_h,
        "mu_away": mu_a,
        "mu_total": mu_h + mu_a,
        "mu_margin": mu_h - mu_a,
        "mu_home_h1": mu_h_h1,
        "mu_away_h1": mu_a_h1,
        "mu_home_h2": mu_h_h2,
        "mu_away_h2": mu_a_h2,
        "mu_total_h1": mu_h_h1 + mu_a_h1,
        "mu_margin_h1": mu_h_h1 - mu_a_h1,
        "sd_total": sd_total,
        "sd_margin": sd_margin,
        "draw_rate_base": base["draw_rate"],
        "t_df": t_df,
        "t_var_factor": t_var_factor,
        "compress_2h": compress_2h,
        "used_ridge": ridge_proj is not None,
    }


def _build_discrete_market_dicts(
    p_margin_ge_k_fn,
    p_total_gt_k_fn,
    p_h1_margin_ge_k_fn,
    p_h1_total_gt_k_fn,
    p_h_gt_k_fn,
    p_a_gt_k_fn,
) -> tuple[dict[str, dict[str, float]], dict[str, dict[str, float]], dict[str, dict[str, float]], dict[str, dict[str, float]], dict[str, Any]]:
    ft_hcp: dict[str, dict[str, float]] = {}
    for sp in FT_HCP_SPREADS:
        # Home covers line `sp`: Home + sp > Away  <=>  Margin > -sp
        p_h_cov = float(p_margin_ge_k_fn(-sp))
        p_a_cov = max(0.0, 1.0 - p_h_cov)
        key = f"home_{sp:+.1f}"
        ft_hcp[key] = {
            "home_cover": round(p_h_cov, 4),
            "away_cover": round(p_a_cov, 4),
            "line": sp,
        }

    h1_hcp: dict[str, dict[str, float]] = {}
    for sp in H1_HCP_SPREADS:
        p_h_cov = float(p_h1_margin_ge_k_fn(-sp))
        p_a_cov = max(0.0, 1.0 - p_h_cov)
        key = f"home_1h_{sp:+.1f}"
        h1_hcp[key] = {
            "home_cover": round(p_h_cov, 4),
            "away_cover": round(p_a_cov, 4),
            "line": sp,
        }

    ft_ou: dict[str, dict[str, float]] = {}
    for ls in FT_TOTAL_LINES:
        lv = float(ls)
        ov = float(p_total_gt_k_fn(lv))
        ft_ou[ls] = {"over": round(ov, 4), "under": round(max(0.0, 1.0 - ov), 4)}

    h1_ou: dict[str, dict[str, float]] = {}
    for ls in H1_TOTAL_LINES:
        lv = float(ls)
        ov = float(p_h1_total_gt_k_fn(lv))
        h1_ou[ls] = {"over": round(ov, 4), "under": round(max(0.0, 1.0 - ov), 4)}

    team_ou = {"home": {}, "away": {}}
    for ls in TEAM_TOTAL_LINES:
        lv = float(ls)
        oh = float(p_h_gt_k_fn(lv))
        oa = float(p_a_gt_k_fn(lv))
        team_ou["home"][ls] = {"over": round(oh, 4), "under": round(max(0.0, 1.0 - oh), 4)}
        team_ou["away"][ls] = {"over": round(oa, 4), "under": round(max(0.0, 1.0 - oa), 4)}

    return ft_hcp, h1_hcp, ft_ou, h1_ou, team_ou


def predict_analytic_handball(exp: dict[str, Any], tie_pad: float | None = None) -> dict[str, Any]:
    """Model A: Analytic Student-t / Gaussian bivariate half integration."""
    mu_m = exp["mu_margin"]
    mu_t = exp["mu_total"]
    mu_m1 = exp["mu_margin_h1"]
    mu_t1 = exp["mu_total_h1"]
    mu_h = exp["mu_home"]
    mu_a = exp["mu_away"]
    sd_t = exp["sd_total"]
    sd_m = exp["sd_margin"]
    df = exp["t_df"]
    tv = exp["t_var_factor"]
    scale_m = sd_m / tv

    # Empirically calibrated draw half-width around integer tie [-0.5 - pad, +0.5 + pad]
    if tie_pad is None:
        pad = 0.08 if exp["gender"] == "MEN" else 0.04
    else:
        pad = tie_pad

    p_reg_h = 1.0 - _student_t_cdf((0.5 + pad - mu_m) / scale_m, df=df)
    p_reg_a = _student_t_cdf((-0.5 - pad - mu_m) / scale_m, df=df)
    p_reg_d = max(0.005, 1.0 - p_reg_h - p_reg_a)
    r_sum = p_reg_h + p_reg_d + p_reg_a
    p_reg_h /= r_sum
    p_reg_d /= r_sum
    p_reg_a /= r_sum

    dnb_sum = max(1e-9, p_reg_h + p_reg_a)
    p_home_dnb = p_reg_h / dnb_sum
    p_away_dnb = p_reg_a / dnb_sum

    # Half dispersion: empirically H1_SD ~ 0.64 * FT_SD for totals and margins
    sd_t1 = max(3.2, sd_t * 0.64)
    scale_m1 = max(2.8, (sd_m * 0.68) / tv)
    sd_team_h = max(3.1, 0.50 * math.hypot(sd_t, sd_m))
    sd_team_a = sd_team_h

    # Analytic HT/FT Double via correlated 1H -> FT bivariate Student-t / Normal quadrature
    rho = 0.794 if exp["gender"] == "MEN" else 0.834
    zs = np.linspace(-4.5, 4.5, 91)
    dz = zs[1] - zs[0]
    phi = np.exp(-0.5 * zs * zs) / math.sqrt(2.0 * math.pi)
    phi /= np.sum(phi) * dz

    m1_vals = mu_m1 + (sd_m * 0.68) * zs
    mft_cond_sd = sd_m * math.sqrt(max(0.05, 1.0 - rho * rho))
    p_hh = p_aa = p_dh = p_da = p_ha = p_ah = p_dd = p_hd = p_ad = 0.0
    for idx, m1 in enumerate(m1_vals):
        w = float(phi[idx] * dz)
        cond_mu = mu_m + rho * (sd_m / max(1.0, sd_m * 0.68)) * (m1 - mu_m1)
        q_h = 1.0 - _norm_cdf((0.5 + pad - cond_mu) / mft_cond_sd)
        q_a = _norm_cdf((-0.5 - pad - cond_mu) / mft_cond_sd)
        q_d = max(0.0, 1.0 - q_h - q_a)
        if m1 > 0.5:
            p_hh += w * q_h
            p_ha += w * q_a
            p_hd += w * q_d
        elif m1 < -0.5:
            p_ah += w * q_h
            p_aa += w * q_a
            p_ad += w * q_d
        else:
            p_dh += w * q_h
            p_da += w * q_a
            p_dd += w * q_d

    ht_ft = {
        "H/H": round(p_hh, 4), "A/A": round(p_aa, 4),
        "D/H": round(p_dh, 4), "D/A": round(p_da, 4),
        "H/A": round(p_ha, 4), "A/H": round(p_ah, 4),
        "D/D": round(p_dd, 4), "H/D": round(p_hd, 4), "A/D": round(p_ad, 4),
    }

    p_1h_h = 1.0 - _student_t_cdf((0.5 - mu_m1) / scale_m1, df=df)
    p_1h_a = _student_t_cdf((-0.5 - mu_m1) / scale_m1, df=df)
    p_1h_d = max(0.005, 1.0 - p_1h_h - p_1h_a)

    ft_hcp, h1_hcp, ft_ou, h1_ou, team_ou = _build_discrete_market_dicts(
        lambda threshold: 1.0 - _student_t_cdf((threshold - mu_m) / scale_m, df=df),
        lambda line: 1.0 - _norm_cdf((line - mu_t) / sd_t),
        lambda threshold: 1.0 - _student_t_cdf((threshold - mu_m1) / scale_m1, df=df),
        lambda line: 1.0 - _norm_cdf((line - mu_t1) / sd_t1),
        lambda line: 1.0 - _norm_cdf((line - mu_h) / sd_team_h),
        lambda line: 1.0 - _norm_cdf((line - mu_a) / sd_team_a),
    )

    return {
        "p_home_win": round(p_home_dnb, 4),
        "p_away_win": round(p_away_dnb, 4),
        "p_reg_home": round(p_reg_h, 4),
        "p_reg_draw": round(p_reg_d, 4),
        "p_reg_away": round(p_reg_a, 4),
        "p_1h_home": round(p_1h_h, 4),
        "p_1h_draw": round(p_1h_d, 4),
        "p_1h_away": round(p_1h_a, 4),
        "expected_home_goals": round(mu_h, 3),
        "expected_away_goals": round(mu_a, 3),
        "expected_total": round(mu_t, 3),
        "expected_margin": round(mu_m, 3),
        "expected_1h_total": round(mu_t1, 3),
        "expected_1h_margin": round(mu_m1, 3),
        "ft_handicaps": ft_hcp,
        "h1_handicaps": h1_hcp,
        "ft_totals_ou": ft_ou,
        "h1_totals_ou": h1_ou,
        "team_totals_ou": team_ou,
        "ht_ft": ht_ft,
    }


def simulate_handball_mc(
    exp: dict[str, Any],
    match_id: str,
    n_sims: int = 8000,
) -> dict[str, Any]:
    """Model B: Deterministic 4D correlated 2-Half Student-t Monte Carlo simulation."""
    seed = zlib.crc32(f"{match_id}|{exp['league']}".encode("utf-8")) & 0xFFFFFFFF
    rng = np.random.default_rng(seed)

    chol = _CHOL_WOMEN if exp["gender"] == "WOMEN" else _CHOL_MEN
    df = float(exp["t_df"])

    # Standard normal draws -> correlated normal -> Student-t scaling via chi-square
    z = rng.standard_normal((n_sims, 4)) @ chol.T
    chi2 = rng.chisquare(df, size=n_sims)
    t_scale = np.sqrt(df / chi2)[:, None] * (1.0 / exp["t_var_factor"])
    corr_t = z * t_scale

    # Match each component SD so aggregate FT total & margin variances align with matchup expectations
    # For half components [h1_h, h1_a, h2_h, h2_a]: empirical ratio SD_half ~ 0.48 * avg(sd_tot, sd_marg)
    sd_h1 = max(2.2, 0.48 * exp["sd_total"])
    sd_m_scale = max(0.75, exp["sd_margin"] / exp["sd_total"])
    # Decompose correlated shocks into common pace + differential shocks to respect BOTH sd_total and sd_margin
    sd_1 = sd_h1 * (0.75 + 0.25 * sd_m_scale)
    sd_2 = sd_1 * 0.98

    h1_h_c = exp["mu_home_h1"] + corr_t[:, 0] * sd_1
    h1_a_c = exp["mu_away_h1"] + corr_t[:, 1] * sd_1
    h2_h_c = exp["mu_home_h2"] + corr_t[:, 2] * sd_2
    h2_a_c = exp["mu_away_h2"] + corr_t[:, 3] * sd_2

    # Empirically calibrate joint [Total, Margin] standard deviations exactly to matchup targets
    raw_ft_tot = (h1_h_c + h1_a_c + h2_h_c + h2_a_c)
    raw_ft_mar = (h1_h_c - h1_a_c + h2_h_c - h2_a_c)
    cur_sd_t = max(1.0, float(np.std(raw_ft_tot)))
    cur_sd_m = max(1.0, float(np.std(raw_ft_mar)))
    k_t = exp["sd_total"] / cur_sd_t
    k_m = exp["sd_margin"] / cur_sd_m

    # Rescale halves smoothly via symmetric sum/diff transform so BOTH half correlations and FT variances hold
    s1 = h1_h_c + h1_a_c
    d1 = h1_h_c - h1_a_c
    s2 = h2_h_c + h2_a_c
    d2 = h2_h_c - h2_a_c

    s1_adj = (exp["mu_home_h1"] + exp["mu_away_h1"]) + k_t * (s1 - (exp["mu_home_h1"] + exp["mu_away_h1"]))
    s2_adj = (exp["mu_home_h2"] + exp["mu_away_h2"]) + k_t * (s2 - (exp["mu_home_h2"] + exp["mu_away_h2"]))
    d1_adj = (exp["mu_home_h1"] - exp["mu_away_h1"]) + k_m * (d1 - (exp["mu_home_h1"] - exp["mu_away_h1"]))
    d2_adj = (exp["mu_home_h2"] - exp["mu_away_h2"]) + k_m * (d2 - (exp["mu_home_h2"] - exp["mu_away_h2"]))

    # Empirical 2H blowout compression observed when |1H margin| >= 5 goals
    comp = exp["compress_2h"]
    if comp > 0.0:
        excess = np.sign(d1_adj) * np.maximum(0.0, np.abs(d1_adj) - 4.0)
        d2_adj = d2_adj - comp * excess

    h1_h = np.maximum(4, np.rint(0.5 * (s1_adj + d1_adj)).astype(np.int32))
    h1_a = np.maximum(4, np.rint(0.5 * (s1_adj - d1_adj)).astype(np.int32))
    h2_h = np.maximum(4, np.rint(0.5 * (s2_adj + d2_adj)).astype(np.int32))
    h2_a = np.maximum(4, np.rint(0.5 * (s2_adj - d2_adj)).astype(np.int32))

    # Light endgame draw gravity (+-1 FT games pushed to tie when total <= 66 matching 8.2% Men / 5.5% Women tie rate)
    reg_h = h1_h + h2_h
    reg_a = h1_a + h2_a
    raw_diff = reg_h - reg_a
    base_draw = exp["draw_rate_base"]
    cur_draw = float(np.mean(raw_diff == 0))
    if base_draw > cur_draw + 0.005:
        need = min(0.28, (base_draw - cur_draw) / max(0.05, float(np.mean(np.abs(raw_diff) == 1))))
        u_tie = rng.random(n_sims)
        mask_p1 = (raw_diff == 1) & (u_tie < need)
        mask_m1 = (raw_diff == -1) & (u_tie < need)
        h2_a = np.where(mask_p1, h2_a + 1, h2_a)
        h2_h = np.where(mask_m1, h2_h + 1, h2_h)
        reg_h = h1_h + h2_h
        reg_a = h1_a + h2_a

    ft_mar = reg_h - reg_a
    ft_tot = reg_h + reg_a
    h1_mar = h1_h - h1_a
    h1_tot = h1_h + h1_a

    p_reg_h = float(np.mean(ft_mar > 0))
    p_reg_d = float(np.mean(ft_mar == 0))
    p_reg_a = float(np.mean(ft_mar < 0))
    dnb_den = max(1e-9, p_reg_h + p_reg_a)

    p_1h_h = float(np.mean(h1_mar > 0))
    p_1h_d = float(np.mean(h1_mar == 0))
    p_1h_a = float(np.mean(h1_mar < 0))

    ht_ft = {
        "H/H": round(float(np.mean((h1_mar > 0) & (ft_mar > 0))), 4),
        "A/A": round(float(np.mean((h1_mar < 0) & (ft_mar < 0))), 4),
        "D/H": round(float(np.mean((h1_mar == 0) & (ft_mar > 0))), 4),
        "D/A": round(float(np.mean((h1_mar == 0) & (ft_mar < 0))), 4),
        "H/A": round(float(np.mean((h1_mar > 0) & (ft_mar < 0))), 4),
        "A/H": round(float(np.mean((h1_mar < 0) & (ft_mar > 0))), 4),
        "D/D": round(float(np.mean((h1_mar == 0) & (ft_mar == 0))), 4),
        "H/D": round(float(np.mean((h1_mar > 0) & (ft_mar == 0))), 4),
        "A/D": round(float(np.mean((h1_mar < 0) & (ft_mar == 0))), 4),
    }

    ft_hcp, h1_hcp, ft_ou, h1_ou, team_ou = _build_discrete_market_dicts(
        lambda threshold: float(np.mean(ft_mar > threshold)),
        lambda line: float(np.mean(ft_tot > line)),
        lambda threshold: float(np.mean(h1_mar > threshold)),
        lambda line: float(np.mean(h1_tot > line)),
        lambda line: float(np.mean(reg_h > line)),
        lambda line: float(np.mean(reg_a > line)),
    )

    t_p10, t_p50, t_p90 = np.percentile(ft_tot, [10, 50, 90])
    m_p10, m_p50, m_p90 = np.percentile(ft_mar, [10, 50, 90])
    h1t_p10, h1t_p50, h1t_p90 = np.percentile(h1_tot, [10, 50, 90])

    return {
        "p_home_win": round(p_reg_h / dnb_den, 4),
        "p_away_win": round(p_reg_a / dnb_den, 4),
        "p_reg_home": round(p_reg_h, 4),
        "p_reg_draw": round(p_reg_d, 4),
        "p_reg_away": round(p_reg_a, 4),
        "p_1h_home": round(p_1h_h, 4),
        "p_1h_draw": round(p_1h_d, 4),
        "p_1h_away": round(p_1h_a, 4),
        "expected_home_goals": round(float(np.mean(reg_h)), 3),
        "expected_away_goals": round(float(np.mean(reg_a)), 3),
        "expected_total": round(float(np.mean(ft_tot)), 3),
        "expected_margin": round(float(np.mean(ft_mar)), 3),
        "expected_1h_total": round(float(np.mean(h1_tot)), 3),
        "expected_1h_margin": round(float(np.mean(h1_mar)), 3),
        "total_quantiles": {"p10": round(float(t_p10), 1), "p50": round(float(t_p50), 1), "p90": round(float(t_p90), 1)},
        "margin_quantiles": {"p10": round(float(m_p10), 1), "p50": round(float(m_p50), 1), "p90": round(float(m_p90), 1)},
        "h1_total_quantiles": {"p10": round(float(h1t_p10), 1), "p50": round(float(h1t_p50), 1), "p90": round(float(h1t_p90), 1)},
        "ft_handicaps": ft_hcp,
        "h1_handicaps": h1_hcp,
        "ft_totals_ou": ft_ou,
        "h1_totals_ou": h1_ou,
        "team_totals_ou": team_ou,
        "ht_ft": ht_ft,
    }


def _fair_odds(prob: float) -> float:
    return round(1.0 / max(1e-4, min(0.9999, prob)), 3)


def predict_handball_consensus(
    home: HandballTeamProfile,
    away: HandballTeamProfile,
    match_id: str,
    baseline: dict[str, float] | None = None,
    ridge_proj: dict[str, Any] | None = None,
    *,
    n_sims: int = 8000,
    analytic_weight: float = 0.50,
    ridge_weight: float = 0.80,
    t_df: float = 14.0,
    compress_2h: float = 0.14,
) -> dict[str, Any]:
    """Blend Analytic Matrix + 2-Half Student-t Monte Carlo into unified Handball consensus."""
    exp = estimate_matchup_expectations(
        home,
        away,
        baseline=baseline,
        ridge_proj=ridge_proj,
        ridge_weight=ridge_weight,
        t_df=t_df,
        compress_2h=compress_2h,
    )
    an = predict_analytic_handball(exp)
    mc = simulate_handball_mc(exp, match_id=match_id, n_sims=n_sims)

    wa = analytic_weight
    wm = 1.0 - wa

    def _b(a: float, b: float, d: int = 4) -> float:
        return round(wa * a + wm * b, d)

    p_reg_h = _b(an["p_reg_home"], mc["p_reg_home"])
    p_reg_d = _b(an["p_reg_draw"], mc["p_reg_draw"])
    p_reg_a = _b(an["p_reg_away"], mc["p_reg_away"])
    r_sum = max(1e-9, p_reg_h + p_reg_d + p_reg_a)
    p_reg_h = round(p_reg_h / r_sum, 4)
    p_reg_d = round(p_reg_d / r_sum, 4)
    p_reg_a = round(max(0.0, 1.0 - p_reg_h - p_reg_d), 4)

    dnb_sum = max(1e-9, p_reg_h + p_reg_a)
    p_home_win = round(p_reg_h / dnb_sum, 4)
    p_away_win = round(1.0 - p_home_win, 4)

    p_1h_h = _b(an["p_1h_home"], mc["p_1h_home"])
    p_1h_d = _b(an["p_1h_draw"], mc["p_1h_draw"])
    p_1h_a = _b(an["p_1h_away"], mc["p_1h_away"])
    h1_sum = max(1e-9, p_1h_h + p_1h_d + p_1h_a)
    p_1h_h = round(p_1h_h / h1_sum, 4)
    p_1h_d = round(p_1h_d / h1_sum, 4)
    p_1h_a = round(max(0.0, 1.0 - p_1h_h - p_1h_d), 4)

    # Double Chance probabilities (crucial for handball underdog + draw coverage)
    p_dc_1x = round(min(0.9999, p_reg_h + p_reg_d), 4)
    p_dc_x2 = round(min(0.9999, p_reg_a + p_reg_d), 4)
    p_dc_12 = round(min(0.9999, p_reg_h + p_reg_a), 4)

    ft_hcp = {
        k: {
            "home_cover": _b(an["ft_handicaps"][k]["home_cover"], mc["ft_handicaps"][k]["home_cover"]),
            "away_cover": _b(an["ft_handicaps"][k]["away_cover"], mc["ft_handicaps"][k]["away_cover"]),
            "line": an["ft_handicaps"][k]["line"],
        }
        for k in an["ft_handicaps"]
    }
    h1_hcp = {
        k: {
            "home_cover": _b(an["h1_handicaps"][k]["home_cover"], mc["h1_handicaps"][k]["home_cover"]),
            "away_cover": _b(an["h1_handicaps"][k]["away_cover"], mc["h1_handicaps"][k]["away_cover"]),
            "line": an["h1_handicaps"][k]["line"],
        }
        for k in an["h1_handicaps"]
    }
    ft_ou = {
        k: {
            "over": _b(an["ft_totals_ou"][k]["over"], mc["ft_totals_ou"][k]["over"]),
            "under": _b(an["ft_totals_ou"][k]["under"], mc["ft_totals_ou"][k]["under"]),
        }
        for k in FT_TOTAL_LINES
    }
    h1_ou = {
        k: {
            "over": _b(an["h1_totals_ou"][k]["over"], mc["h1_totals_ou"][k]["over"]),
            "under": _b(an["h1_totals_ou"][k]["under"], mc["h1_totals_ou"][k]["under"]),
        }
        for k in H1_TOTAL_LINES
    }
    team_ou = {
        side: {
            k: {
                "over": _b(an["team_totals_ou"][side][k]["over"], mc["team_totals_ou"][side][k]["over"]),
                "under": _b(an["team_totals_ou"][side][k]["under"], mc["team_totals_ou"][side][k]["under"]),
            }
            for k in TEAM_TOTAL_LINES
        }
        for side in ("home", "away")
    }
    ht_ft = {k: _b(an["ht_ft"][k], mc["ht_ft"][k]) for k in an["ht_ft"]}

    # Model alignment badge matching hockey/poisson_mc_hockey.py
    fav_an = "home" if an["p_reg_home"] >= an["p_reg_away"] else "away"
    fav_mc = "home" if mc["p_reg_home"] >= mc["p_reg_away"] else "away"
    gap = abs(an["p_reg_home"] - mc["p_reg_home"])
    max_reg_p = max(p_reg_h, p_reg_a)
    if fav_an != fav_mc:
        alignment = "DISCORDANT"
    elif max_reg_p >= 0.72 and gap <= 0.04:
        alignment = "STRONG"
    elif max_reg_p >= 0.56 and gap <= 0.06:
        alignment = "LEAN"
    else:
        alignment = "TOSSUP"

    return {
        "models": {"analytic": an, "mc": mc},
        "consensus": {
            "p_home_win": p_home_win,
            "p_away_win": p_away_win,
            "p_reg_home": p_reg_h,
            "p_reg_draw": p_reg_d,
            "p_reg_away": p_reg_a,
            "p_dc_1x": p_dc_1x,
            "p_dc_x2": p_dc_x2,
            "p_dc_12": p_dc_12,
            "p_1h_home": p_1h_h,
            "p_1h_draw": p_1h_d,
            "p_1h_away": p_1h_a,
            "expected_home_goals": _b(an["expected_home_goals"], mc["expected_home_goals"], 2),
            "expected_away_goals": _b(an["expected_away_goals"], mc["expected_away_goals"], 2),
            "expected_total": _b(an["expected_total"], mc["expected_total"], 2),
            "expected_margin": _b(an["expected_margin"], mc["expected_margin"], 2),
            "expected_1h_total": _b(an["expected_1h_total"], mc["expected_1h_total"], 2),
            "expected_1h_margin": _b(an["expected_1h_margin"], mc["expected_1h_margin"], 2),
            "total_quantiles": mc["total_quantiles"],
            "margin_quantiles": mc["margin_quantiles"],
            "h1_total_quantiles": mc["h1_total_quantiles"],
            "ft_handicaps": ft_hcp,
            "h1_handicaps": h1_hcp,
            "ft_totals_ou": ft_ou,
            "h1_totals_ou": h1_ou,
            "team_totals_ou": team_ou,
            "ht_ft": ht_ft,
            "fair_odds": {
                "reg_home": _fair_odds(p_reg_h),
                "reg_draw": _fair_odds(p_reg_d),
                "reg_away": _fair_odds(p_reg_a),
                "dnb_home": _fair_odds(p_home_win),
                "dnb_away": _fair_odds(p_away_win),
                "dc_1x": _fair_odds(p_dc_1x),
                "dc_x2": _fair_odds(p_dc_x2),
            },
            "alignment": alignment,
            "model_gap": round(gap, 4),
            "used_ridge": exp["used_ridge"],
        },
        "expectations": exp,
    }
