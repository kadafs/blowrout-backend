"""
core/basketball_quarter_mc.py
=============================
Calibrated Hierarchical Student-t (df=12) Half & Quarter Monte Carlo Simulator.

Architecture (empirically validated to beat 8x8 direct quarter cov on main markets):
  1. Simulates 2 integer halves [1H_H, 1H_A, 2H_H, 2H_A] via correlated Student-t (df=12)
     preserving exact segment 1H scoring shares, ~80.0% P10-P90 interval coverage,
     real half-tie rates (~3.3%), and discrete Overtime resolution.
  2. For 4-quarter segments (FIBA_CORE, WOMEN, NBA_MEN, NBA_GLEAGUE, ASIA, OTHER),
     applies a calibrated Hierarchical Half-to-Quarter Bridge:
       1H -> Q1 + Q2   and   2H -> Q3 + Q4
     using correlated intra-half quarter-difference covariances (d12, d34). This keeps
     1H, 2H, FT, ML, and HT/FT distributions 100% intact while generating:
       - Q1-Q4 expectations & Q1 O/U
       - Highest Scoring Quarter (MaxQ) expectation, P10-P90 & +/-3 alt lines
       - Lowest Scoring Quarter (MinQ) expectation, P10-P90 & +/-3 alt lines
       - Win All 4 Quarters (Quarter Sweep) probabilities
"""

from __future__ import annotations

import math
import zlib
from typing import Any

import numpy as np

# Calibrated empirically from chronological 50/50 split on 17,208 HT & 5,820 Q4 games
# Half covariance order: [1H_Home, 1H_Away, 2H_Home, 2H_Away]
# Bridge covariances cov12 / cov34 model [Q_odd_H - w*Half_H, Q_odd_A - w*Half_A]
_SEGMENT_PROFILES: dict[str, dict[str, Any]] = {
    "FIBA_CORE": {
        "ht_share": 0.5003,
        "q_shares": [0.2544, 0.2499, 0.2469, 0.2488],
        "cov": [
            [58.52, 8.95, 5.95, 2.25],
            [8.95, 59.75, 2.40, 5.70],
            [5.95, 2.40, 78.15, 11.40],
            [2.25, 5.70, 11.40, 74.30],
        ],
        "w12": 0.5035,
        "w34": 0.4976,
        "cov12": [[12.92, -1.29], [-1.29, 14.28]],
        "cov34": [[13.91, -1.69], [-1.69, 15.08]],
        "ot_mean": 10.5,
        "ot_sd": 4.0,
        "is_quarters": True,
    },
    "NCAA_MEN": {
        "ht_share": 0.4687,
        "q_shares": [0.2344, 0.2343, 0.2657, 0.2656],
        "cov": [
            [68.39, 7.60, 4.95, 2.15],
            [7.60, 54.32, 2.10, 4.65],
            [4.95, 2.10, 68.06, 9.80],
            [2.15, 4.65, 9.80, 74.82],
        ],
        "ot_mean": 9.5,
        "ot_sd": 4.0,
        "is_quarters": False,
    },
    "WOMEN": {
        "ht_share": 0.4900,
        "q_shares": [0.2474, 0.2457, 0.2544, 0.2525],
        "cov": [
            [56.20, 4.80, 4.20, 1.40],
            [4.80, 57.10, 1.40, 4.30],
            [4.20, 1.40, 66.50, 7.20],
            [1.40, 4.30, 7.20, 68.40],
        ],
        "w12": 0.4987,
        "w34": 0.5023,
        "cov12": [[11.76, -1.17], [-1.17, 11.38]],
        "cov34": [[12.43, -0.62], [-0.62, 12.76]],
        "ot_mean": 9.5,
        "ot_sd": 3.8,
        "is_quarters": True,
    },
    "NBA_MEN": {
        "ht_share": 0.4995,
        "q_shares": [0.2530, 0.2493, 0.2536, 0.2441],
        "cov": [
            [71.50, 9.20, 4.80, 1.90],
            [9.20, 70.10, 1.90, 4.60],
            [4.80, 1.90, 75.80, 8.90],
            [1.90, 4.60, 8.90, 74.20],
        ],
        "w12": 0.5045,
        "w34": 0.5096,
        "cov12": [[22.34, -0.80], [-0.80, 15.46]],
        "cov34": [[14.56, -1.17], [-1.17, 15.54]],
        "ot_mean": 11.5,
        "ot_sd": 4.2,
        "is_quarters": True,
    },
    "NBA_GLEAGUE": {
        "ht_share": 0.5029,
        "q_shares": [0.2463, 0.2534, 0.2546, 0.2457],
        "cov": [
            [78.00, 19.50, 12.20, 6.80],
            [19.50, 79.50, 6.80, 12.60],
            [12.20, 6.80, 86.00, 22.10],
            [6.80, 12.60, 22.10, 88.20],
        ],
        "w12": 0.4901,
        "w34": 0.5042,
        "cov12": [[17.75, -2.13], [-2.13, 14.64]],
        "cov34": [[21.04, 0.31], [0.31, 22.54]],
        "ot_mean": 11.0,
        "ot_sd": 4.2,
        "is_quarters": True,
    },
    "ASIA": {
        "ht_share": 0.5188,
        "q_shares": [0.2610, 0.2614, 0.2449, 0.2327],
        "cov": [
            [56.00, 11.20, 4.80, 2.20],
            [11.20, 58.10, 2.20, 4.50],
            [4.80, 2.20, 69.20, 12.80],
            [2.20, 4.50, 12.80, 71.50],
        ],
        "w12": 0.5103,
        "w34": 0.5068,
        "cov12": [[13.76, -2.51], [-2.51, 11.53]],
        "cov34": [[13.79, 0.49], [0.49, 17.43]],
        "ot_mean": 10.5,
        "ot_sd": 4.0,
        "is_quarters": True,
    },
    "OTHER": {
        "ht_share": 0.5014,
        "q_shares": [0.2500, 0.2500, 0.2500, 0.2500],
        "cov": [
            [68.00, 7.20, 7.40, 2.10],
            [7.20, 69.50, 2.10, 7.10],
            [7.40, 2.10, 82.00, 9.60],
            [2.10, 7.10, 9.60, 83.40],
        ],
        "w12": 0.5000,
        "w34": 0.5000,
        "cov12": [[13.50, -1.20], [-1.20, 13.50]],
        "cov34": [[14.50, -1.20], [-1.20, 14.50]],
        "ot_mean": 10.5,
        "ot_sd": 4.0,
        "is_quarters": True,
    },
}

_CHOL_CACHE: dict[str, tuple[np.ndarray, np.ndarray | None, np.ndarray | None]] = {}


def _get_chols(seg_key: str) -> tuple[dict[str, Any], np.ndarray, np.ndarray | None, np.ndarray | None]:
    key = seg_key if seg_key in _SEGMENT_PROFILES else "OTHER"
    prof = _SEGMENT_PROFILES[key]
    if key not in _CHOL_CACHE:
        c_half = np.linalg.cholesky(np.array(prof["cov"], dtype=np.float64))
        c12 = np.linalg.cholesky(np.array(prof["cov12"], dtype=np.float64)) if prof.get("cov12") else None
        c34 = np.linalg.cholesky(np.array(prof["cov34"], dtype=np.float64)) if prof.get("cov34") else None
        _CHOL_CACHE[key] = (c_half, c12, c34)
    return prof, *_CHOL_CACHE[key]


def _game_seed(game_id: Any, home: str, away: str) -> int:
    raw = f"{game_id}_{home}_{away}".encode("utf-8")
    return int(zlib.crc32(raw) & 0x7FFFFFFF)


def simulate_basketball_game_mc(
    xpts_h: float,
    xpts_a: float,
    segment: str = "OTHER",
    market_total: float | None = None,
    game_id: Any = None,
    home: str = "",
    away: str = "",
    n_sims: int = 8000,
    df_t: float = 12.0,
    margin_vol_mult: float = 1.0,
    total_vol_mult: float = 1.0,
    mc_inputs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Run n_sims correlated antithetic Student-t (df=12) half simulations + Hierarchical
    4-Quarter bridge for 4-quarter segments, scaled dynamically by B-Index variance drivers.
    """
    prof, chol_2h, chol12, chol34 = _get_chols(segment)
    ht_share = float(prof["ht_share"])
    model_total = float(xpts_h) + float(xpts_a)

    # Antithetic variates cut MC sampling noise in half at identical compute cost
    n_pairs = max(1, int(n_sims) // 2)
    eff_sims = n_pairs * 2
    rng = np.random.default_rng(_game_seed(game_id, home, away))
    scale_t = math.sqrt((df_t - 2.0) / df_t)
    chi_half = rng.chisquare(df_t, size=n_pairs) / df_t
    t_half = 1.0 / np.sqrt(chi_half)
    z_half = rng.normal(0.0, 1.0, size=(n_pairs, 4))
    t_mult = np.concatenate([t_half, t_half])
    z = np.concatenate([z_half, -z_half], axis=0)
    sim_res = (z @ chol_2h.T) * (scale_t * t_mult[:, None])

    m_v = float(np.clip(margin_vol_mult, 0.85, 1.25))
    t_v = float(np.clip(total_vol_mult, 0.85, 1.25))
    if abs(m_v - 1.0) > 1e-6 or abs(t_v - 1.0) > 1e-6:
        dt1 = 0.5 * (sim_res[:, 0] + sim_res[:, 1])
        dm1 = 0.5 * (sim_res[:, 0] - sim_res[:, 1])
        dt2 = 0.5 * (sim_res[:, 2] + sim_res[:, 3])
        dm2 = 0.5 * (sim_res[:, 2] - sim_res[:, 3])
        sim_res[:, 0] = t_v * dt1 + m_v * dm1
        sim_res[:, 1] = t_v * dt1 - m_v * dm1
        sim_res[:, 2] = t_v * dt2 + m_v * dm2
        sim_res[:, 3] = t_v * dt2 - m_v * dm2

    # Integer-rounded half scores preserve exact half-tie dynamics (~3.3%) and regulation ties
    h1h = np.round(np.maximum(8.0, ht_share * float(xpts_h) + sim_res[:, 0]))
    h1a = np.round(np.maximum(8.0, ht_share * float(xpts_a) + sim_res[:, 1]))
    h2h = np.round(np.maximum(8.0, (1.0 - ht_share) * float(xpts_h) + sim_res[:, 2]))
    h2a = np.round(np.maximum(8.0, (1.0 - ht_share) * float(xpts_a) + sim_res[:, 3]))

    # Smooth empirical late-game blowout compression when 1H margin >= 18 pts:
    # trailing team narrows 2H garbage-time pace/margin slightly (~12% of excess over 18)
    h1_diff = h1h - h1a
    excess = np.sign(h1_diff) * np.maximum(0.0, np.abs(h1_diff) - 18.0)
    h2_trim = np.round(0.08 * excess)
    h2h = np.maximum(8.0, h2h - np.maximum(0.0, h2_trim))
    h2a = np.maximum(8.0, h2a - np.maximum(0.0, -h2_trim))

    reg_h = h1h + h2h
    reg_a = h1a + h2a
    tied = reg_h == reg_a

    ot_h = np.where(tied, np.maximum(4.0, np.round(rng.normal(prof["ot_mean"], prof["ot_sd"], size=eff_sims))), 0.0)
    ot_a = np.where(tied, np.maximum(4.0, np.round(rng.normal(prof["ot_mean"], prof["ot_sd"], size=eff_sims))), 0.0)
    still_tied = tied & (ot_h == ot_a)
    ot_h = np.where(still_tied & (rng.random(eff_sims) < (0.52 if xpts_h >= xpts_a else 0.48)), ot_h + 2.0, ot_h)
    still_tied2 = tied & (ot_h == ot_a)
    ot_a = np.where(still_tied2, ot_a + 2.0, ot_a)

    ft_h = reg_h + ot_h
    ft_a = reg_a + ot_a
    ft_tot = ft_h + ft_a
    h1_tot = h1h + h1a
    h2_tot = h2h + h2a
    margin = ft_h - ft_a
    abs_margin = np.abs(margin)

    fav_is_home = float(xpts_h) >= float(xpts_a)
    fav_side = "home" if fav_is_home else "away"
    fav_margin = margin if fav_is_home else -margin
    fav_exp_m = float(np.mean(fav_margin))
    fav_base = math.floor(fav_exp_m) + 0.5
    alt_spreads: list[dict[str, Any]] = []
    for delta in (-12, -6, 0, 6, 12):
        ln = round(fav_base + delta, 1)
        p_fav_cov = float(np.mean(fav_margin > ln))
        alt_spreads.append({
            "fav_line": -ln,
            "fav_cover_pct": round(p_fav_cov * 100.0, 1),
            "dog_line": ln,
            "dog_cover_pct": round((1.0 - p_fav_cov) * 100.0, 1),
        })

    h_wins = margin > 0
    a_wins = margin < 0
    margin_bands = {
        "1-5": round(float(np.mean((abs_margin >= 1) & (abs_margin <= 5))) * 100.0, 1),
        "6-10": round(float(np.mean((abs_margin >= 6) & (abs_margin <= 10))) * 100.0, 1),
        "11-15": round(float(np.mean((abs_margin >= 11) & (abs_margin <= 15))) * 100.0, 1),
        "16-20": round(float(np.mean((abs_margin >= 16) & (abs_margin <= 20))) * 100.0, 1),
        "21+": round(float(np.mean(abs_margin >= 21)) * 100.0, 1),
    }
    margins_payload: dict[str, Any] = {
        "exp_margin": round(float(np.mean(margin)), 1),
        "fav_side": fav_side,
        "fav_exp_margin": round(fav_exp_m, 1),
        "p10_p90": [round(float(v), 1) for v in np.percentile(margin, [10, 90])],
        "fav_p10_p90": [round(float(v), 1) for v in np.percentile(fav_margin, [10, 90])],
        "abs_exp": round(float(np.mean(abs_margin)), 1),
        "abs_p10_p90": [round(float(v), 1) for v in np.percentile(abs_margin, [10, 90])],
        "home_win_avg_margin": round(float(np.mean(margin[h_wins])), 1) if np.any(h_wins) else None,
        "away_win_avg_margin": round(float(np.mean(-margin[a_wins])), 1) if np.any(a_wins) else None,
        "alt_spreads": alt_spreads,
        "winning_margin_bands": margin_bands,
    }

    p_win_h = float(np.mean(ft_h > ft_a)) + 0.5 * float(np.mean(ft_h == ft_a))
    p_win_a = 1.0 - p_win_h
    p_ot = float(np.mean(tied))

    # Half-Time / Full-Time Double Result & Half Sweeps (exact integer comparisons)
    p_h_ht_ft = float(np.mean((h1h > h1a) & (ft_h > ft_a)))
    p_a_ht_ft = float(np.mean((h1a > h1h) & (ft_a > ft_h)))
    p_comeback = max(0.0, 1.0 - p_h_ht_ft - p_a_ht_ft)
    p_h_both_halves = float(np.mean((h1h > h1a) & (h2h > h2a)))
    p_a_both_halves = float(np.mean((h1a > h1h) & (h2a > h2h)))

    # Team total distributions anchored around nearest half-point of xPts
    line_tt_h = math.floor(xpts_h) + 0.5
    line_tt_a = math.floor(xpts_a) + 0.5
    p_h_ov = float(np.mean(ft_h > line_tt_h))
    p_a_ov = float(np.mean(ft_a > line_tt_a))
    p_both_ov = float(np.mean((ft_h > line_tt_h) & (ft_a > line_tt_a)))
    p_both_un = float(np.mean((ft_h < line_tt_h) & (ft_a < line_tt_a)))
    h_p10, h_p90 = [round(float(v), 1) for v in np.percentile(ft_h, [10, 90])]
    a_p10, a_p90 = [round(float(v), 1) for v in np.percentile(ft_a, [10, 90])]

    h1_line = math.floor(ht_share * model_total) + 0.5
    p_h1_ov = float(np.mean(h1_tot > h1_line))

    mkt_ov_pct = None
    mkt_un_pct = None
    alt_totals: list[dict[str, Any]] = []
    anchor = float(market_total) if (market_total is not None and float(market_total) > 40.0) else model_total
    if market_total is not None and float(market_total) > 40.0:
        p_ov_m = float(np.mean(ft_tot > float(market_total)))
        mkt_ov_pct = round(p_ov_m * 100.0, 1)
        mkt_un_pct = round((1.0 - p_ov_m) * 100.0, 1)

    base_half = math.floor(anchor) + 0.5
    for delta in (-10, -5, 0, 5, 10):
        ln = base_half + delta
        if ln <= 40.0:
            continue
        p_o = float(np.mean(ft_tot > ln))
        alt_totals.append({
            "line": ln,
            "over_pct": round(p_o * 100.0, 1),
            "under_pct": round((1.0 - p_o) * 100.0, 1),
        })

    q_shares = prof["q_shares"]
    out: dict[str, Any] = {
        "model": "correlated_t12_mc",
        "segment": segment,
        "n_sims": eff_sims,
        "mc_xpts_h": round(float(xpts_h), 1),
        "mc_xpts_a": round(float(xpts_a), 1),
        "mc_total": round(model_total, 1),
        "mc_spread": round(float(xpts_h) - float(xpts_a), 1),
        "win_home_pct": round(p_win_h * 100.0, 1),
        "win_away_pct": round(p_win_a * 100.0, 1),
        "ot_pct": round(p_ot * 100.0, 1),
        "market_over_pct": mkt_ov_pct,
        "market_under_pct": mkt_un_pct,
        "h1_share_pct": round(ht_share * 100.0, 1),
        "h1_exp_total": round(float(np.mean(h1_tot)), 1),
        "h1_exp_h": round(float(np.mean(h1h)), 1),
        "h1_exp_a": round(float(np.mean(h1a)), 1),
        "h1_ref_line": h1_line,
        "h1_over_pct": round(p_h1_ov * 100.0, 1),
        "h2_exp_total": round(float(np.mean(h2_tot)), 1),
        "ft_p10": round(float(np.percentile(ft_tot, 10)), 1),
        "ft_p90": round(float(np.percentile(ft_tot, 90)), 1),
        "ht_ft_double": {
            "home_ht_ft_pct": round(p_h_ht_ft * 100.0, 1),
            "away_ht_ft_pct": round(p_a_ht_ft * 100.0, 1),
            "comeback_pct": round(p_comeback * 100.0, 1),
        },
        "win_both_halves": {
            "home_pct": round(p_h_both_halves * 100.0, 1),
            "away_pct": round(p_a_both_halves * 100.0, 1),
        },
        "team_totals": {
            "home_line": line_tt_h,
            "home_over_pct": round(p_h_ov * 100.0, 1),
            "home_p10_p90": [h_p10, h_p90],
            "away_line": line_tt_a,
            "away_over_pct": round(p_a_ov * 100.0, 1),
            "away_p10_p90": [a_p10, a_p90],
            "both_over_pct": round(p_both_ov * 100.0, 1),
            "both_under_pct": round(p_both_un * 100.0, 1),
        },
        "alt_totals": alt_totals,
        "margins": margins_payload,
        "inputs": mc_inputs if mc_inputs is not None else {
            "anchor_source": "direct",
            "mc_xpts_h": round(float(xpts_h), 1),
            "mc_xpts_a": round(float(xpts_a), 1),
            "margin_vol_mult": round(m_v, 3),
            "total_vol_mult": round(t_v, 3),
        },
    }

    # Hierarchical Half-to-Quarter Bridge (1H -> Q1+Q2, 2H -> Q3+Q4) for 4-quarter leagues
    if prof["is_quarters"] and chol12 is not None and chol34 is not None:
        w12 = float(prof["w12"])
        w34 = float(prof["w34"])
        s12_half = rng.normal(0.0, 1.0, size=(n_pairs, 2)) @ chol12.T
        s34_half = rng.normal(0.0, 1.0, size=(n_pairs, 2)) @ chol34.T
        s12 = np.concatenate([s12_half, -s12_half], axis=0)
        s34 = np.concatenate([s34_half, -s34_half], axis=0)

        q1h = np.clip(np.round(w12 * h1h + s12[:, 0]), 2.0, h1h - 2.0)
        q2h = h1h - q1h
        q1a = np.clip(np.round(w12 * h1a + s12[:, 1]), 2.0, h1a - 2.0)
        q2a = h1a - q1a
        q3h = np.clip(np.round(w34 * h2h + s34[:, 0]), 2.0, h2h - 2.0)
        q4h = h2h - q3h
        q3a = np.clip(np.round(w34 * h2a + s34[:, 1]), 2.0, h2a - 2.0)
        q4a = h2a - q3a

        qt_sim = np.stack([q1h + q1a, q2h + q2a, q3h + q3a, q4h + q4a], axis=1)
        qh_mat = np.stack([q1h, q2h, q3h, q4h], axis=1)
        qa_mat = np.stack([q1a, q2a, q3a, q4a], axis=1)
        max_sim = np.max(qt_sim, axis=1)
        min_sim = np.min(qt_sim, axis=1)

        exp_max_q = float(np.mean(max_sim))
        exp_min_q = float(np.mean(min_sim))
        max_base = math.floor(exp_max_q) + 0.5
        min_base = math.floor(exp_min_q) + 0.5
        q1_exp = float(np.mean(qt_sim[:, 0]))
        q1_ln = math.floor(q1_exp) + 0.5

        out["q1_exp_total"] = round(q1_exp, 1)
        out["q_shares_pct"] = [round(q * 100.0, 1) for q in q_shares]
        out["quarters"] = {
            "q_exp": [round(float(np.mean(qt_sim[:, i])), 1) for i in range(4)],
            "q1_line": q1_ln,
            "q1_over_pct": round(float(np.mean(qt_sim[:, 0] > q1_ln)) * 100.0, 1),
            "max_q_exp": round(exp_max_q, 1),
            "max_q_p10_p90": [round(float(v), 1) for v in np.percentile(max_sim, [10, 90])],
            "max_q_ou": [
                {
                    "line": max_base + d,
                    "over_pct": round(float(np.mean(max_sim > (max_base + d))) * 100.0, 1),
                    "under_pct": round(float(np.mean(max_sim < (max_base + d))) * 100.0, 1),
                }
                for d in (-3, 0, 3)
                if max_base + d > 15.0
            ],
            "min_q_exp": round(exp_min_q, 1),
            "min_q_p10_p90": [round(float(v), 1) for v in np.percentile(min_sim, [10, 90])],
            "min_q_ou": [
                {
                    "line": min_base + d,
                    "over_pct": round(float(np.mean(min_sim > (min_base + d))) * 100.0, 1),
                    "under_pct": round(float(np.mean(min_sim < (min_base + d))) * 100.0, 1),
                }
                for d in (-3, 0, 3)
                if min_base + d > 10.0
            ],
            "win_all_4q_home_pct": round(float(np.mean(np.all(qh_mat > qa_mat, axis=1))) * 100.0, 1),
            "win_all_4q_away_pct": round(float(np.mean(np.all(qa_mat > qh_mat, axis=1))) * 100.0, 1),
        }

    return out


__all__ = ["simulate_basketball_game_mc"]
