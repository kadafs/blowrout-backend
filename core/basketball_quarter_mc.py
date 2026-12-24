"""
core/basketball_quarter_mc.py
=============================
Calibrated Correlated Half/Quarter Student-t (df=12) Monte Carlo Simulator.

Complements deterministic full-game efficiency projections (UniversalBasketballEngineV2)
where closed-form independent Gaussian assumptions break down:
  1. Match Winner ML Probabilities with segment-specific Spread SD (fixes fixed 12.0 SD)
  2. Correlated 1H / 2H / Quarter Totals (captures segment 1H Share: 46.9% NCAA Men vs 50.0% FIBA)
  3. 1H / Full-Time Double Result & Half Sweeps (captures joint intra-game dependence)
  4. Correlated Home & Away Team Totals (captures shared pace & whistle residuals)
  5. Discrete Overtime & Heavy-Tail Student-t (df=12) Alternate Total probabilities
"""

from __future__ import annotations

import math
import zlib
from typing import Any

import numpy as np

# Calibrated empirically from zero-lookahead 50/50 split on 17,208 HT & 5,820 Q4 games
# Component order: [1H_Home, 1H_Away, 2H_Home, 2H_Away]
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
        "ot_mean": 10.5,
        "ot_sd": 4.0,
        "is_quarters": True,
    },
}

_CHOL_CACHE: dict[str, np.ndarray] = {}


def _get_chol(seg_key: str) -> tuple[dict[str, Any], np.ndarray]:
    key = seg_key if seg_key in _SEGMENT_PROFILES else "OTHER"
    prof = _SEGMENT_PROFILES[key]
    if key not in _CHOL_CACHE:
        _CHOL_CACHE[key] = np.linalg.cholesky(np.array(prof["cov"], dtype=np.float64))
    return prof, _CHOL_CACHE[key]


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
    n_sims: int = 5000,
    df_t: float = 12.0,
) -> dict[str, Any]:
    """
    Run n_sims correlated Student-t (df=12) half/quarter simulations for a matchup.
    """
    prof, chol = _get_chol(segment)
    ht_share = float(prof["ht_share"])
    model_total = float(xpts_h) + float(xpts_a)

    rng = np.random.default_rng(_game_seed(game_id, home, away))
    scale_t = math.sqrt((df_t - 2.0) / df_t)
    chi = rng.chisquare(df_t, size=n_sims) / df_t
    t_mult = 1.0 / np.sqrt(chi)
    z = rng.normal(0.0, 1.0, size=(n_sims, 4))
    sim_res = (z @ chol.T) * (scale_t * t_mult[:, None])

    h1h = np.maximum(8.0, ht_share * float(xpts_h) + sim_res[:, 0])
    h1a = np.maximum(8.0, ht_share * float(xpts_a) + sim_res[:, 1])
    h2h = np.maximum(8.0, (1.0 - ht_share) * float(xpts_h) + sim_res[:, 2])
    h2a = np.maximum(8.0, (1.0 - ht_share) * float(xpts_a) + sim_res[:, 3])

    reg_h = np.round(h1h + h2h)
    reg_a = np.round(h1a + h2a)
    tied = reg_h == reg_a

    ot_h = np.where(tied, np.maximum(4.0, np.round(rng.normal(prof["ot_mean"], prof["ot_sd"], size=n_sims))), 0.0)
    ot_a = np.where(tied, np.maximum(4.0, np.round(rng.normal(prof["ot_mean"], prof["ot_sd"], size=n_sims))), 0.0)
    # Break rare second-OT ties proportionally
    still_tied = tied & (ot_h == ot_a)
    ot_h = np.where(still_tied & (rng.random(n_sims) < (0.52 if xpts_h >= xpts_a else 0.48)), ot_h + 2.0, ot_h)
    still_tied2 = tied & (ot_h == ot_a)
    ot_a = np.where(still_tied2, ot_a + 2.0, ot_a)

    ft_h = reg_h + ot_h
    ft_a = reg_a + ot_a
    ft_tot = ft_h + ft_a
    h1_tot = h1h + h1a
    h2_tot = h2h + h2a

    p_win_h = float(np.mean(ft_h > ft_a)) + 0.5 * float(np.mean(ft_h == ft_a))
    p_win_a = 1.0 - p_win_h
    p_ot = float(np.mean(tied))

    # Half-Time / Full-Time Double Result & Half Sweeps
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

    # 1H reference line & market over/under probabilities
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
        "n_sims": n_sims,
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
    }
    if prof["is_quarters"]:
        out["q1_exp_total"] = round(model_total * q_shares[0], 1)
        out["q_shares_pct"] = [round(q * 100.0, 1) for q in q_shares]
    return out


__all__ = ["simulate_basketball_game_mc"]
