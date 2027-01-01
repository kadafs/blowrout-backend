"""
Correlated Game-by-Game Markov Monte Carlo Simulator for Tennis (`monte_carlo_tennis.py`).

Model B + Consensus Blender of the Tennis Engine:
  Simulates `n_sims` complete Bo3 or Bo5 Tennis matches game-by-game in vectorized NumPy:
  - Draws match-day latent skill/pace form `u ~ N(0, sigma_form)` + per-set rotational
    form `v ~ N(0, sigma_set)` so set-to-set correlation (~0.30 ATP / ~0.35 WTA) emerges organically.
  - Alternating service holds (`hold_a`, `hold_b`) up to 6-x / 7-5 / 6-6 Tiebreak (`p_tb`).
  - Emits empirical Total Games & Game Margin `P10/P50/P90` quantiles and blends 50/50
    with `top_down_tennis.py` into Consensus + `STRONG / LEAN / TOSSUP / DISCORDANT` tiers.
"""

from __future__ import annotations

import math
from typing import Any
import zlib

import numpy as np

from tennis.team_profiles import TennisPlayerProfile
from tennis.top_down_tennis import (
    BO3_GAME_LINES,
    BO5_GAME_LINES,
    GAME_HCP_SPREADS_BO3,
    GAME_HCP_SPREADS_BO5,
    PLAYER_GAMES_LINES,
    S1_GAME_LINES,
    estimate_tennis_inputs,
    predict_top_down_tennis,
    prob_tiebreak_win,
    spw_from_prob_hold,
)


def _sigmoid_arr(x: np.ndarray) -> np.ndarray:
    return np.where(x >= 0.0, 1.0 / (1.0 + np.exp(-x)), np.exp(x) / (1.0 + np.exp(x)))


def _simulate_sets_batch(
    rng: np.random.Generator,
    hold_a: np.ndarray,
    hold_b: np.ndarray,
    first_srv_a: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Vectorized alternating-serve game loop simulating `(n_sims, k)` Tennis sets."""
    flat_ha = hold_a.ravel()
    flat_hb = hold_b.ravel()
    m = flat_ha.shape[0]
    ga = np.zeros(m, dtype=np.int16)
    gb = np.zeros(m, dtype=np.int16)
    fs = first_srv_a.ravel()

    # Minimum 6 games played in every completed set before 6-0..6-4 resolution is possible
    u6 = rng.random((6, m))
    for g in range(6):
        a_srv = fs if (g % 2 == 0) else ~fs
        p_a = np.where(a_srv, flat_ha, 1.0 - flat_hb)
        wa = u6[g] < p_a
        ga += wa
        gb += ~wa

    # Continue active sets (up to 6 more games until 6-x or 7-5 or 6-6)
    active = np.flatnonzero(~((np.maximum(ga, gb) == 6) & (np.abs(ga - gb) >= 2)))
    for g in range(6, 12):
        if active.shape[0] == 0:
            break
        u = rng.random(active.shape[0])
        a_srv = fs[active] if (g % 2 == 0) else ~fs[active]
        p_a = np.where(a_srv, flat_ha[active], 1.0 - flat_hb[active])
        wa = u < p_a
        ga[active] += wa
        gb[active] += ~wa

        # Finished when reaching 6-0..6-4, 7-5, 5-7, or 6-6 tiebreak trigger
        is_75 = ((ga[active] == 7) & (gb[active] == 5)) | ((gb[active] == 7) & (ga[active] == 5))
        is_6x = (np.maximum(ga[active], gb[active]) == 6) & (np.minimum(ga[active], gb[active]) <= 4)
        is_66 = (ga[active] == 6) & (gb[active] == 6)
        done = is_75 | is_6x | is_66
        active = active[~done]

    # Resolve 6-6 tiebreaks via fast vectorized normal/logistic TB approximation tuned to exact DP
    tb_idx = np.flatnonzero((ga == 6) & (gb == 6))
    if tb_idx.shape[0] > 0:
        # Tiebreak win prob ~ sigmoid(0.88 * (logit(hold_a) - logit(hold_b))) matching exact 7-pt TB DP
        la = np.log(np.clip(flat_ha[tb_idx], 0.02, 0.98) / np.clip(1.0 - flat_ha[tb_idx], 0.02, 0.98))
        lb = np.log(np.clip(flat_hb[tb_idx], 0.02, 0.98) / np.clip(1.0 - flat_hb[tb_idx], 0.02, 0.98))
        p_tb = _sigmoid_arr(0.88 * (la - lb))
        a_tb_w = rng.random(tb_idx.shape[0]) < p_tb
        ga[tb_idx] += a_tb_w.astype(np.int16)
        gb[tb_idx] += (~a_tb_w).astype(np.int16)

    shape = hold_a.shape
    return ga.reshape(shape), gb.reshape(shape)


def simulate_tennis_mc(
    inp: dict[str, Any],
    match_id: str,
    n_sims: int = 8000,
) -> dict[str, Any]:
    """Model B: Deterministic CRC32 Correlated Game/Set Markov Monte Carlo Simulator."""
    seed = zlib.crc32(f"{match_id}|{inp['tour']}|{inp['surface']}".encode("utf-8")) & 0xFFFFFFFF
    rng = np.random.default_rng(seed)

    avg_hl = inp["avg_hold_logit"]
    delta_h = inp["delta_h"]
    set_mom = float(inp.get("set_momentum", 0.39))
    sig_f = float(inp["sigma_form"]) if inp["sigma_form"] > 1e-6 else 0.12
    sig_set = 0.08
    bo = inp["best_of"]
    sets_to_win = 3 if bo == 5 else 2

    u_match = rng.normal(0.0, sig_f, size=n_sims)
    pace_u = rng.normal(0.0, 0.11, size=n_sims)
    v_sets = rng.normal(0.0, sig_set, size=(n_sims, bo))
    srv_first_s1 = rng.random(n_sims) < 0.50

    sa = np.zeros(n_sims, dtype=np.int16)
    sb = np.zeros(n_sims, dtype=np.int16)
    ga_tot = np.zeros(n_sims, dtype=np.int16)
    gb_tot = np.zeros(n_sims, dtype=np.int16)
    any_tb = np.zeros(n_sims, dtype=bool)
    s1_a_won = np.zeros(n_sims, dtype=bool)
    s1_games = np.zeros(n_sims, dtype=np.int16)

    for s_idx in range(bo):
        active = np.flatnonzero((sa < sets_to_win) & (sb < sets_to_win))
        if active.shape[0] == 0:
            break
        lead_shift = np.where(sa[active] > sb[active], set_mom, np.where(sb[active] > sa[active], -set_mom, 0.0))
        d_s = delta_h + u_match[active] + v_sets[active, s_idx] + lead_shift
        if s_idx == 0 and abs(inp["s1_diff_logit"]) > 0.01:
            d_s = d_s + inp["s1_diff_logit"]
        hl_s = avg_hl + pace_u[active]
        ha_s = _sigmoid_arr(hl_s + 0.5 * d_s)
        hb_s = _sigmoid_arr(hl_s - 0.5 * d_s)
        fs_s = srv_first_s1[active] if (s_idx % 2 == 0) else ~srv_first_s1[active]

        ga_s, gb_s = _simulate_sets_batch(rng, ha_s, hb_s, fs_s)
        aw_s = ga_s > gb_s
        sa[active] += aw_s.astype(np.int16)
        sb[active] += (~aw_s).astype(np.int16)
        ga_tot[active] += ga_s
        gb_tot[active] += gb_s
        any_tb[active] |= ((ga_s + gb_s) == 13)
        if s_idx == 0:
            s1_a_won = aw_s.copy()
            s1_games = (ga_s + gb_s).copy()

    tot_games = ga_tot + gb_tot
    game_diff = ga_tot - gb_tot
    tot_sets = sa + sb

    p_home_win = float(np.mean(sa == sets_to_win))
    p_away_win = 1.0 - p_home_win

    score_probs: dict[str, float] = {}
    if bo == 3:
        pairs = ((2, 0), (2, 1), (1, 2), (0, 2))
        total_sets_ou = {
            "2.5": {"over": round(float(np.mean(tot_sets == 3)), 4), "under": round(float(np.mean(tot_sets == 2)), 4)}
        }
        set_hcp = {
            "home_-1.5": {"home_cover": round(float(np.mean((sa - sb) == 2)), 4), "away_cover": round(float(np.mean((sa - sb) < 2)), 4), "line": -1.5},
            "home_+1.5": {"home_cover": round(float(np.mean((sa - sb) >= -1)), 4), "away_cover": round(float(np.mean((sb - sa) == 2)), 4), "line": 1.5},
        }
        game_lines = BO3_GAME_LINES
        hcp_spreads = GAME_HCP_SPREADS_BO3
    else:
        pairs = ((3, 0), (3, 1), (3, 2), (2, 3), (1, 3), (0, 3))
        p3 = float(np.mean(tot_sets == 3))
        p5 = float(np.mean(tot_sets == 5))
        total_sets_ou = {
            "3.5": {"over": round(1.0 - p3, 4), "under": round(p3, 4)},
            "4.5": {"over": round(p5, 4), "under": round(1.0 - p5, 4)},
        }
        set_hcp = {
            "home_-1.5": {"home_cover": round(float(np.mean((sa - sb) >= 2)), 4), "away_cover": round(float(np.mean((sa - sb) < 2)), 4), "line": -1.5},
            "home_+1.5": {"home_cover": round(float(np.mean((sa - sb) >= -1)), 4), "away_cover": round(float(np.mean((sb - sa) >= 2)), 4), "line": 1.5},
            "home_-2.5": {"home_cover": round(float(np.mean((sa - sb) == 3)), 4), "away_cover": round(float(np.mean((sa - sb) < 3)), 4), "line": -2.5},
            "home_+2.5": {"home_cover": round(float(np.mean((sa - sb) >= -2)), 4), "away_cover": round(float(np.mean((sb - sa) == 3)), 4), "line": 2.5},
        }
        game_lines = BO5_GAME_LINES
        hcp_spreads = GAME_HCP_SPREADS_BO5

    for ksa, ksb in pairs:
        score_probs[f"{ksa}-{ksb}"] = round(float(np.mean((sa == ksa) & (sb == ksb))), 4)

    tot_games_ou = {
        ls: {"over": round(float(np.mean(tot_games > float(ls))), 4), "under": round(float(np.mean(tot_games < float(ls))), 4)}
        for ls in game_lines
    }
    game_hcp = {
        f"home_{sp:+.1f}": {
            "home_cover": round(float(np.mean((game_diff + sp) > 0)), 4),
            "away_cover": round(float(np.mean((game_diff + sp) < 0)), 4),
            "line": sp,
        }
        for sp in hcp_spreads
    }
    player_games_ou = {
        "home": {ls: {"over": round(float(np.mean(ga_tot > float(ls))), 4), "under": round(float(np.mean(ga_tot < float(ls))), 4)} for ls in PLAYER_GAMES_LINES},
        "away": {ls: {"over": round(float(np.mean(gb_tot > float(ls))), 4), "under": round(float(np.mean(gb_tot < float(ls))), 4)} for ls in PLAYER_GAMES_LINES},
    }
    s1_ou = {
        ls: {"over": round(float(np.mean(s1_games > float(ls))), 4), "under": round(float(np.mean(s1_games < float(ls))), 4)}
        for ls in S1_GAME_LINES
    }

    gp10, gp50, gp90 = np.percentile(tot_games, [10, 50, 90])
    dp10, dp50, dp90 = np.percentile(game_diff, [10, 50, 90])

    return {
        "p_home_win": round(p_home_win, 4),
        "p_away_win": round(p_away_win, 4),
        "p_s1_home": round(float(np.mean(s1_a_won)), 4),
        "p_s1_away": round(1.0 - float(np.mean(s1_a_won)), 4),
        "score_probs": score_probs,
        "total_sets_ou": total_sets_ou,
        "set_handicaps": set_hcp,
        "total_games_ou": tot_games_ou,
        "game_handicaps": game_hcp,
        "player_games_ou": player_games_ou,
        "s1_totals_ou": s1_ou,
        "s1_match": {
            "H/H": round(float(np.mean(s1_a_won & (sa == sets_to_win))), 4),
            "A/A": round(float(np.mean((~s1_a_won) & (sb == sets_to_win))), 4),
            "H/A": round(float(np.mean(s1_a_won & (sb == sets_to_win))), 4),
            "A/H": round(float(np.mean((~s1_a_won) & (sa == sets_to_win))), 4),
        },
        "p_tiebreak_yes": round(float(np.mean(any_tb)), 4),
        "p_s1_tiebreak_yes": round(float(np.mean(s1_games == 13)), 4),
        "expected_sets": round(float(np.mean(tot_sets)), 2),
        "expected_games": round(float(np.mean(tot_games)), 2),
        "expected_game_diff": round(float(np.mean(game_diff)), 2),
        "expected_home_games": round(float(np.mean(ga_tot)), 2),
        "expected_away_games": round(float(np.mean(gb_tot)), 2),
        "expected_s1_games": round(float(np.mean(s1_games)), 2),
        "games_quantiles": {"p10": round(float(gp10), 1), "p50": round(float(gp50), 1), "p90": round(float(gp90), 1)},
        "game_diff_quantiles": {"p10": round(float(dp10), 1), "p50": round(float(dp50), 1), "p90": round(float(dp90), 1)},
    }


def _fair_odds(p: float) -> float:
    return round(1.0 / max(1e-4, min(0.9999, p)), 3)


def predict_tennis_consensus(
    home: TennisPlayerProfile,
    away: TennisPlayerProfile,
    match_id: str,
    *,
    tour: str = "ATP",
    surface: str = "Hard",
    indoor: bool = False,
    best_of: int = 3,
    ridge_proj: dict[str, Any] | None = None,
    n_sims: int = 8000,
    td_weight: float = 0.50,
    sigma_form: float | None = None,
) -> dict[str, Any]:
    """Blend Hierarchical Markov DP + Correlated Game-by-Game MC into unified Consensus."""
    inp = estimate_tennis_inputs(
        home,
        away,
        tour=tour,
        surface=surface,
        indoor=indoor,
        best_of=best_of,
        ridge_proj=ridge_proj,
        sigma_form=sigma_form,
    )
    td = predict_top_down_tennis(inp)
    mc = simulate_tennis_mc(inp, match_id=match_id, n_sims=n_sims)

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

    total_sets_ou = {
        k: {"over": _b(td["total_sets_ou"][k]["over"], mc["total_sets_ou"][k]["over"]),
            "under": _b(td["total_sets_ou"][k]["under"], mc["total_sets_ou"][k]["under"])}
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
    tot_games_ou = {
        ls: {"over": _b(td["total_games_ou"][ls]["over"], mc["total_games_ou"][ls]["over"]),
             "under": _b(td["total_games_ou"][ls]["under"], mc["total_games_ou"][ls]["under"])}
        for ls in td["total_games_ou"]
    }
    game_hcp = {
        k: {
            "home_cover": _b(td["game_handicaps"][k]["home_cover"], mc["game_handicaps"][k]["home_cover"]),
            "away_cover": _b(td["game_handicaps"][k]["away_cover"], mc["game_handicaps"][k]["away_cover"]),
            "line": td["game_handicaps"][k]["line"],
        }
        for k in td["game_handicaps"]
    }
    player_games_ou = {
        side: {
            ls: {"over": _b(td["player_games_ou"][side][ls]["over"], mc["player_games_ou"][side][ls]["over"]),
                 "under": _b(td["player_games_ou"][side][ls]["under"], mc["player_games_ou"][side][ls]["under"])}
            for ls in PLAYER_GAMES_LINES
        }
        for side in ("home", "away")
    }
    s1_ou = {
        ls: {"over": _b(td["s1_totals_ou"][ls]["over"], mc["s1_totals_ou"][ls]["over"]),
             "under": _b(td["s1_totals_ou"][ls]["under"], mc["s1_totals_ou"][ls]["under"])}
        for ls in S1_GAME_LINES
    }
    s1_match = {k: _b(td["s1_match"][k], mc["s1_match"][k]) for k in td["s1_match"]}

    fav_td = "home" if td["p_home_win"] >= 0.5 else "away"
    fav_mc = "home" if mc["p_home_win"] >= 0.5 else "away"
    gap = abs(td["p_home_win"] - mc["p_home_win"])
    max_p = max(p_home, p_away)
    if fav_td != fav_mc:
        alignment = "DISCORDANT"
    elif max_p >= 0.72 and gap <= 0.035:
        alignment = "STRONG"
    elif max_p >= 0.58 and gap <= 0.055:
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
            "total_sets_ou": total_sets_ou,
            "set_handicaps": set_hcp,
            "total_games_ou": tot_games_ou,
            "game_handicaps": game_hcp,
            "player_games_ou": player_games_ou,
            "s1_totals_ou": s1_ou,
            "s1_match": s1_match,
            "p_tiebreak_yes": _b(td["p_tiebreak_yes"], mc["p_tiebreak_yes"]),
            "p_s1_tiebreak_yes": _b(td["p_s1_tiebreak_yes"], mc["p_s1_tiebreak_yes"]),
            "expected_sets": _b(td["expected_sets"], mc["expected_sets"], 2),
            "expected_games": _b(td["expected_games"], mc["expected_games"], 2),
            "expected_game_diff": _b(td["expected_game_diff"], mc["expected_game_diff"], 2),
            "expected_home_games": _b(td["expected_home_games"], mc["expected_home_games"], 2),
            "expected_away_games": _b(td["expected_away_games"], mc["expected_away_games"], 2),
            "expected_s1_games": _b(td["expected_s1_games"], mc["expected_s1_games"], 2),
            "games_quantiles": mc["games_quantiles"],
            "game_diff_quantiles": mc["game_diff_quantiles"],
            "alignment": alignment,
            "model_gap": round(gap, 4),
            "used_ridge": inp["used_ridge"],
        },
        "inputs": inp,
    }
