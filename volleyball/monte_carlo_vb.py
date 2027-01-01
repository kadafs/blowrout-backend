"""
Point-by-Point Sideout Markov Monte Carlo Simulator for Volleyball (`monte_carlo_vb.py`).

Model B + Consensus Blender of the Volleyball Engine:
  Simulates `n_sims` complete Best-of-5 Volleyball matches point-by-point in vectorized NumPy:
  - Draws match-day latent form `u ~ N(0, sigma_form)` + per-set rotational form `v ~ N(0, sigma_set)`.
  - Simulates Sets 1-4 simultaneously as a vectorized `(n_sims, 4)` batch (to 25, win by 2)
    and Set 5 (to 15, win by 2) conditionally for matches tied 2-2 after 4 sets.
  - Sideout/breakpoint Markov dynamics preserve exact match dominance, deuce tails
    (26-24, 27-25), 5th-set 15-pt tiebreak compression, and trimodal 3/4/5-set point totals.
  - Emits exact empirical percentiles (`P10/P50/P90`) and blends 50/50 with `top_down_vb.py`.
"""

from __future__ import annotations

import math
from typing import Any
import zlib

import numpy as np

from volleyball.team_profiles import VolleyballTeamProfile
from volleyball.top_down_vb import (
    POINT_HCP_SPREADS,
    S1_TOTAL_LINES,
    TEAM_POINT_LINES,
    TOTAL_POINT_LINES,
    estimate_matchup_inputs,
    predict_top_down_vb,
)


def _sigmoid_arr(x: np.ndarray) -> np.ndarray:
    return np.where(x >= 0.0, 1.0 / (1.0 + np.exp(-x)), np.exp(x) / (1.0 + np.exp(x)))


def _simulate_sets_matrix(
    rng: np.random.Generator,
    p_rally_home: np.ndarray,
    sideout_env: float,
    target_pts: int,
    first_srv_home: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """
    Simulate an arbitrary `(n_sims, k)` batch of independent sets in one vectorized rally loop
    with serve/sideout two-state Markov correlation until `max >= target_pts` and `|diff| >= 2`.
    """
    flat_p = p_rally_home.ravel()
    m = flat_p.shape[0]
    hp = np.zeros(m, dtype=np.int16)
    ap = np.zeros(m, dtype=np.int16)
    srv = first_srv_home.ravel().copy()

    edge = np.clip(flat_p - 0.50, -0.22, 0.22)
    p_h_win_rec = np.clip(sideout_env + 0.85 * edge, 0.25, 0.90)
    p_h_win_srv = np.clip((1.0 - sideout_env) + 0.85 * edge, 0.12, 0.78)

    # First `target_pts` rallies cannot finish early, so batch-simulate them unconditionally!
    u_head = rng.random((target_pts, m))
    for r in range(target_pts):
        ph = np.where(srv, p_h_win_srv, p_h_win_rec)
        hs = u_head[r] < ph
        hp += hs
        ap += ~hs
        srv = hs

    # Conditional finishing loop from `target_pts` onward tracking only unfinished sets
    active = np.flatnonzero(~((np.maximum(hp, ap) >= target_pts) & (np.abs(hp - ap) >= 2)))
    max_tail = 48
    for _ in range(max_tail):
        if active.shape[0] == 0:
            break
        u = rng.random(active.shape[0])
        ph = np.where(srv[active], p_h_win_srv[active], p_h_win_rec[active])
        hs = u < ph
        hp[active] += hs
        ap[active] += ~hs
        srv[active] = hs

        still = ~((np.maximum(hp[active], ap[active]) >= target_pts) & (np.abs(hp[active] - ap[active]) >= 2))
        active = active[still]

    # Marathon safety resolution
    if active.shape[0] > 0:
        h_win = rng.random(active.shape[0]) < flat_p[active]
        hi = np.maximum(hp[active], ap[active]) + 2
        lo = hi - 2
        hp[active] = np.where(h_win, hi, lo)
        ap[active] = np.where(h_win, lo, hi)

    shape = p_rally_home.shape
    return hp.reshape(shape), ap.reshape(shape)


def simulate_volleyball_mc(
    inp: dict[str, Any],
    match_id: str,
    n_sims: int = 8000,
) -> dict[str, Any]:
    """Model B: Deterministic CRC32 Point-by-Point Sideout Markov Monte Carlo simulator."""
    seed = zlib.crc32(f"{match_id}|{inp['league']}".encode("utf-8")) & 0xFFFFFFFF
    rng = np.random.default_rng(seed)

    base_logit = inp["base_set_logit"]
    sig_f = inp["sigma_form"]
    sig_set = 0.14
    sideout_env = inp["sideout_env"]

    # Empirically matched rally-to-set logit slope (k=0.192 reproduces exact logit(p_set) across [0.4..1.6])
    r_slope = 0.190 if inp["gender"] == "WOMEN" else 0.195

    u_match = rng.normal(0.0, sig_f, size=(n_sims, 1))
    v_sets = rng.normal(0.0, sig_set, size=(n_sims, 4))
    logits_4 = base_logit + u_match + v_sets
    # Set-1 team sharpness offset
    s1_delta = 0.20 * (math.log(inp["p_s1"] / max(1e-4, 1.0 - inp["p_s1"])) - base_logit)
    logits_4[:, 0] += s1_delta

    p_rally_4 = _sigmoid_arr(r_slope * logits_4)
    srv_s1 = rng.random(n_sims) < 0.50
    srv_4 = np.column_stack([srv_s1, ~srv_s1, srv_s1, ~srv_s1])

    sh4, sa4 = _simulate_sets_matrix(rng, p_rally_4, sideout_env, 25, srv_4)
    h_won_4 = sh4 > sa4
    a_won_4 = ~h_won_4

    # Track exact Best-of-5 termination index across sets 1..4
    h_cum = np.cumsum(h_won_4, axis=1)
    a_cum = np.cumsum(a_won_4, axis=1)

    # Set s (0..3) is played unless either team reached 3 wins BEFORE set s
    played_4 = np.ones((n_sims, 4), dtype=bool)
    played_4[:, 3] = (h_cum[:, 2] < 3) & (a_cum[:, 2] < 3)

    h_sets = np.sum(h_won_4 & played_4, axis=1, dtype=np.int16)
    a_sets = np.sum(a_won_4 & played_4, axis=1, dtype=np.int16)
    h_tot_pts = np.sum(np.where(played_4, sh4, 0), axis=1, dtype=np.int16)
    a_tot_pts = np.sum(np.where(played_4, sa4, 0), axis=1, dtype=np.int16)

    # Simulate Set 5 (to 15 pts, win by 2) strictly on matches tied 2-2 after Set 4
    tied_mask = (h_sets == 2) & (a_sets == 2)
    n_s5 = int(np.sum(tied_mask))
    if n_s5 > 0:
        v_5 = rng.normal(0.0, sig_set, size=n_s5)
        logit_5 = base_logit + u_match[tied_mask, 0] + v_5
        p_rally_5 = _sigmoid_arr((r_slope * 0.84) * logit_5)
        srv_5 = rng.random(n_s5) < 0.50
        sh5, sa5 = _simulate_sets_matrix(rng, p_rally_5, sideout_env, 15, srv_5)
        h5_w = (sh5 > sa5).astype(np.int16)
        h_sets[tied_mask] += h5_w
        a_sets[tied_mask] += (1 - h5_w)
        h_tot_pts[tied_mask] += sh5
        a_tot_pts[tied_mask] += sa5

    s1_h_won = h_won_4[:, 0]
    s1_tot_pts = sh4[:, 0] + sa4[:, 0]
    tot_pts = h_tot_pts + a_tot_pts
    pt_diff = h_tot_pts - a_tot_pts
    tot_sets = h_sets + a_sets

    p_home_win = float(np.mean(h_sets == 3))
    p_away_win = 1.0 - p_home_win
    p_s1_h = float(np.mean(s1_h_won))

    scores = {}
    for hs_k, as_k in ((3, 0), (3, 1), (3, 2), (2, 3), (1, 3), (0, 3)):
        scores[f"{hs_k}-{as_k}"] = round(float(np.mean((h_sets == hs_k) & (a_sets == as_k))), 4)

    p3 = float(np.mean(tot_sets == 3))
    p4 = float(np.mean(tot_sets == 4))
    p5 = float(np.mean(tot_sets == 5))

    tot_ou = {
        ls: {
            "over": round(float(np.mean(tot_pts > float(ls))), 4),
            "under": round(float(np.mean(tot_pts < float(ls))), 4),
        }
        for ls in TOTAL_POINT_LINES
    }
    pt_hcp = {
        f"home_{sp:+.1f}": {
            "home_cover": round(float(np.mean((pt_diff + sp) > 0)), 4),
            "away_cover": round(float(np.mean((pt_diff + sp) < 0)), 4),
            "line": sp,
        }
        for sp in POINT_HCP_SPREADS
    }
    team_ou = {
        "home": {
            ls: {
                "over": round(float(np.mean(h_tot_pts > float(ls))), 4),
                "under": round(float(np.mean(h_tot_pts < float(ls))), 4),
            }
            for ls in TEAM_POINT_LINES
        },
        "away": {
            ls: {
                "over": round(float(np.mean(a_tot_pts > float(ls))), 4),
                "under": round(float(np.mean(a_tot_pts < float(ls))), 4),
            }
            for ls in TEAM_POINT_LINES
        },
    }
    s1_ou = {
        ls: {
            "over": round(float(np.mean(s1_tot_pts > float(ls))), 4),
            "under": round(float(np.mean(s1_tot_pts < float(ls))), 4),
        }
        for ls in S1_TOTAL_LINES
    }

    p_h_m15 = float(np.mean((h_sets - a_sets) >= 2))
    p_h_p15 = float(np.mean((h_sets - a_sets) >= -1))
    p_h_m25 = float(np.mean((h_sets - a_sets) == 3))
    p_h_p25 = float(np.mean((h_sets - a_sets) >= -2))

    tp10, tp50, tp90 = np.percentile(tot_pts, [10, 50, 90])
    dp10, dp50, dp90 = np.percentile(pt_diff, [10, 50, 90])

    return {
        "p_home_win": round(p_home_win, 4),
        "p_away_win": round(p_away_win, 4),
        "p_s1_home": round(p_s1_h, 4),
        "p_s1_away": round(1.0 - p_s1_h, 4),
        "score_probs": scores,
        "set_counts": {"3": round(p3, 4), "4": round(p4, 4), "5": round(p5, 4)},
        "total_sets_ou": {
            "3.5": {"over": round(1.0 - p3, 4), "under": round(p3, 4)},
            "4.5": {"over": round(p5, 4), "under": round(1.0 - p5, 4)},
        },
        "set_handicaps": {
            "home_-1.5": {"home_cover": round(p_h_m15, 4), "away_cover": round(1.0 - p_h_m15, 4), "line": -1.5},
            "home_+1.5": {"home_cover": round(p_h_p15, 4), "away_cover": round(1.0 - p_h_p15, 4), "line": 1.5},
            "home_-2.5": {"home_cover": round(p_h_m25, 4), "away_cover": round(1.0 - p_h_m25, 4), "line": -2.5},
            "home_+2.5": {"home_cover": round(p_h_p25, 4), "away_cover": round(1.0 - p_h_p25, 4), "line": 2.5},
        },
        "total_points_ou": tot_ou,
        "point_handicaps": pt_hcp,
        "team_points_ou": team_ou,
        "s1_totals_ou": s1_ou,
        "s1_match": {
            "H/H": round(float(np.mean(s1_h_won & (h_sets == 3))), 4),
            "A/A": round(float(np.mean((~s1_h_won) & (a_sets == 3))), 4),
            "H/A": round(float(np.mean(s1_h_won & (a_sets == 3))), 4),
            "A/H": round(float(np.mean((~s1_h_won) & (h_sets == 3))), 4),
        },
        "expected_sets": round(float(np.mean(tot_sets)), 2),
        "expected_total_points": round(float(np.mean(tot_pts)), 2),
        "expected_point_diff": round(float(np.mean(pt_diff)), 2),
        "expected_home_points": round(float(np.mean(h_tot_pts)), 2),
        "expected_away_points": round(float(np.mean(a_tot_pts)), 2),
        "expected_s1_total": round(float(np.mean(s1_tot_pts)), 2),
        "total_points_quantiles": {"p10": round(float(tp10), 1), "p50": round(float(tp50), 1), "p90": round(float(tp90), 1)},
        "point_diff_quantiles": {"p10": round(float(dp10), 1), "p50": round(float(dp50), 1), "p90": round(float(dp90), 1)},
    }


def _fair_odds(p: float) -> float:
    return round(1.0 / max(1e-4, min(0.9999, p)), 3)


def predict_volleyball_consensus(
    home: VolleyballTeamProfile,
    away: VolleyballTeamProfile,
    match_id: str,
    baseline: dict[str, float] | None = None,
    ridge_proj: dict[str, Any] | None = None,
    *,
    n_sims: int = 8000,
    td_weight: float = 0.50,
    ridge_weight: float = 0.62,
    sigma_form: float | None = None,
) -> dict[str, Any]:
    """Blend Top-Down Bo5 DP + Point-by-Point Sideout Markov MC into unified Consensus."""
    inp = estimate_matchup_inputs(
        home,
        away,
        baseline=baseline,
        ridge_proj=ridge_proj,
        ridge_weight=ridge_weight,
        sigma_form=sigma_form,
    )
    td = predict_top_down_vb(inp)
    mc = simulate_volleyball_mc(inp, match_id=match_id, n_sims=n_sims)

    wt = td_weight
    wm = 1.0 - wt

    def _b(a: float, b: float, d: int = 4) -> float:
        return round(wt * a + wm * b, d)

    p_home = _b(td["p_home_win"], mc["p_home_win"])
    p_away = round(1.0 - p_home, 4)

    p_s1_h = _b(td["p_s1_home"], mc["p_s1_home"])
    p_s1_a = round(1.0 - p_s1_h, 4)

    scores = {sc: _b(td["score_probs"][sc], mc["score_probs"][sc]) for sc in td["score_probs"]}
    sc_tot = max(1e-9, sum(scores.values()))
    scores = {sc: round(v / sc_tot, 4) for sc, v in scores.items()}

    set_counts = {k: _b(td["set_counts"][k], mc["set_counts"][k]) for k in td["set_counts"]}
    total_sets_ou = {
        k: {
            "over": _b(td["total_sets_ou"][k]["over"], mc["total_sets_ou"][k]["over"]),
            "under": _b(td["total_sets_ou"][k]["under"], mc["total_sets_ou"][k]["under"]),
        }
        for k in td["total_sets_ou"]
    }
    set_hcp = {
        k: {
            "home_cover": _b(td["set_handicaps"][k]["home_cover"], mc["set_handicaps"][k]["home_cover"]),
            "away_cover": _b(td["set_handicaps"][k]["away_cover"], mc["set_handicaps"][k]["away_cover"]),
            "line": td["set_handicaps"][k]["line"],
        }
        for k in td["set_handicaps"]
    }
    tot_pts_ou = {
        ls: {
            "over": _b(td["total_points_ou"][ls]["over"], mc["total_points_ou"][ls]["over"]),
            "under": _b(td["total_points_ou"][ls]["under"], mc["total_points_ou"][ls]["under"]),
        }
        for ls in TOTAL_POINT_LINES
    }
    pt_hcp = {
        k: {
            "home_cover": _b(td["point_handicaps"][k]["home_cover"], mc["point_handicaps"][k]["home_cover"]),
            "away_cover": _b(td["point_handicaps"][k]["away_cover"], mc["point_handicaps"][k]["away_cover"]),
            "line": td["point_handicaps"][k]["line"],
        }
        for k in td["point_handicaps"]
    }
    team_pts_ou = {
        side: {
            ls: {
                "over": _b(td["team_points_ou"][side][ls]["over"], mc["team_points_ou"][side][ls]["over"]),
                "under": _b(td["team_points_ou"][side][ls]["under"], mc["team_points_ou"][side][ls]["under"]),
            }
            for ls in TEAM_POINT_LINES
        }
        for side in ("home", "away")
    }
    s1_ou = {
        ls: {
            "over": _b(td["s1_totals_ou"][ls]["over"], mc["s1_totals_ou"][ls]["over"]),
            "under": _b(td["s1_totals_ou"][ls]["under"], mc["s1_totals_ou"][ls]["under"]),
        }
        for ls in S1_TOTAL_LINES
    }
    s1_match = {k: _b(td["s1_match"][k], mc["s1_match"][k]) for k in td["s1_match"]}

    fav_td = "home" if td["p_home_win"] >= 0.5 else "away"
    fav_mc = "home" if mc["p_home_win"] >= 0.5 else "away"
    gap = abs(td["p_home_win"] - mc["p_home_win"])
    max_p = max(p_home, p_away)
    if fav_td != fav_mc:
        alignment = "DISCORDANT"
    elif max_p >= 0.72 and gap <= 0.04:
        alignment = "STRONG"
    elif max_p >= 0.58 and gap <= 0.06:
        alignment = "LEAN"
    else:
        alignment = "TOSSUP"

    return {
        "models": {"top_down": td, "mc": mc},
        "consensus": {
            "p_home_win": p_home,
            "p_away_win": p_away,
            "fair_odds_home": _fair_odds(p_home),
            "fair_odds_away": _fair_odds(p_away),
            "p_s1_home": p_s1_h,
            "p_s1_away": p_s1_a,
            "score_probs": scores,
            "set_counts": set_counts,
            "total_sets_ou": total_sets_ou,
            "set_handicaps": set_hcp,
            "total_points_ou": tot_pts_ou,
            "point_handicaps": pt_hcp,
            "team_points_ou": team_pts_ou,
            "s1_totals_ou": s1_ou,
            "s1_match": s1_match,
            "expected_sets": _b(td["expected_sets"], mc["expected_sets"], 2),
            "expected_total_points": _b(td["expected_total_points"], mc["expected_total_points"], 2),
            "expected_point_diff": _b(td["expected_point_diff"], mc["expected_point_diff"], 2),
            "expected_home_points": _b(td["expected_home_points"], mc["expected_home_points"], 2),
            "expected_away_points": _b(td["expected_away_points"], mc["expected_away_points"], 2),
            "expected_s1_total": _b(td["expected_s1_total"], mc["expected_s1_total"], 2),
            "total_points_quantiles": mc["total_points_quantiles"],
            "point_diff_quantiles": mc["point_diff_quantiles"],
            "alignment": alignment,
            "model_gap": round(gap, 4),
            "used_ridge": inp["used_ridge"],
        },
        "inputs": inp,
    }
