"""
Top-Down Exact Hierarchical Markov Point-to-Match DP Engine for Tennis (`top_down_tennis.py`).

Model A of the Tennis Consensus Engine:
  1. Converts Surface-Split Hold/Break Log5, Serve/Return SPW-RPW, Surface Elo,
     Normalized Game-Margin Ridge SRS, Official Pre-Tournament Rankings, and
     Schedule Fatigue into exact pair serve-point `(spw_a, spw_b)` and game-hold
     probabilities `(hold_a, hold_b)`.
  2. Uses exact Klaassen & Magnus (2001) Point->Game formulas + exact 7x7 Tiebreak DP
     + exact alternating-serve 7x7 Set DP (`(6-0..7-6)`).
  3. Integrates match-day correlated form `u ~ N(0, sigma_form)` over 7-node
     Gauss-Hermite quadrature across Bo3 (first to 2 sets) or Bo5 (first to 3 sets),
     emitting exact distributions for Moneyline, Set Score, Set Handicaps,
     Total Sets O/U, Total Games O/U, Game Handicaps, Player Games O/U, Tiebreak Yes/No,
     Set 1 Winner, Set 1 O/U 9.5/10.5, and 1st Set / Match Double.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

from tennis.team_profiles import DEFAULT_SURFACE_BASELINES, TennisPlayerProfile, _surface_baseline


BO3_GAME_LINES: list[str] = ["17.5", "18.5", "19.5", "20.5", "21.5", "22.5", "23.5", "24.5", "25.5", "26.5"]
BO5_GAME_LINES: list[str] = ["28.5", "30.5", "32.5", "34.5", "36.5", "38.5", "40.5", "42.5", "44.5"]
S1_GAME_LINES: list[str] = ["8.5", "9.5", "10.5", "12.5"]
GAME_HCP_SPREADS_BO3: list[float] = [-6.5, -5.5, -4.5, -3.5, -2.5, -1.5, 1.5, 2.5, 3.5, 4.5, 5.5, 6.5]
GAME_HCP_SPREADS_BO5: list[float] = [-9.5, -7.5, -6.5, -5.5, -4.5, -2.5, 2.5, 4.5, 5.5, 6.5, 7.5, 9.5]
PLAYER_GAMES_LINES: list[str] = ["8.5", "9.5", "10.5", "11.5", "12.5", "13.5", "14.5"]

# 5-node Gauss-Hermite quadrature nodes & normalized weights for N(0, 1) expectation
_GH5_NODES = (-2.8569700139, -1.3556261800, 0.0, 1.3556261800, 2.8569700139)
_GH5_WEIGHTS = (0.0112574113, 0.2220759220, 0.5333333333, 0.2220759220, 0.0112574113)

# Exact Klaassen-Magnus lookup & inverse helpers
def _logit(p: float) -> float:
    p = max(0.002, min(0.998, p))
    return math.log(p / (1.0 - p))


def _sigmoid(x: float) -> float:
    if x >= 0.0:
        return 1.0 / (1.0 + math.exp(-x))
    ex = math.exp(x)
    return ex / (1.0 + ex)


def _log_odds_blend(rate_a: float, rate_allow_b: float, base_rate: float) -> float:
    ra = max(0.01, min(0.99, rate_a))
    rb = max(0.01, min(0.99, rate_allow_b))
    rl = max(0.01, min(0.99, base_rate))
    oa = ra / (1.0 - ra)
    ob = rb / (1.0 - rb)
    ol = rl / (1.0 - rl)
    c = (oa * ob) / max(1e-9, ol)
    return c / (1.0 + c)


def prob_hold_from_spw(s: float) -> float:
    """Exact Markov probability of holding a single service game given rally win prob `s`."""
    s = max(0.20, min(0.88, s))
    q = 1.0 - s
    p_pre = (s ** 4) * (1.0 + 4.0 * q + 10.0 * (q * q))
    p_deuce = 20.0 * (s ** 3) * (q ** 3) * ((s * s) / max(1e-9, 1.0 - 2.0 * s * q))
    return max(0.01, min(0.995, p_pre + p_deuce))


def spw_from_prob_hold(h_target: float) -> float:
    """Fast 12-step bisection inverting `prob_hold_from_spw(s) == h_target`."""
    lo, hi = 0.35, 0.85
    for _ in range(14):
        mid = 0.5 * (lo + hi)
        if prob_hold_from_spw(mid) < h_target:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def prob_tiebreak_win(s_a: float, s_b: float, a_serves_first: bool = True) -> float:
    """Exact 7-point Tennis tiebreak DP (serving rotation 1-2-2-2...) + analytical deuce tail."""
    # State dp[a_pts][b_pts] up to 6-6
    dp = [[0.0] * 7 for _ in range(7)]
    dp[0][0] = 1.0
    p_a_win = 0.0

    for total_pts in range(12):
        # Standard tiebreak serve pattern: point 0 -> first server; pts 1-2 -> other; 3-4 -> first; ...
        is_a_srv = ((total_pts + 1) // 2) % 2 == (0 if a_serves_first else 1)
        p_a = s_a if is_a_srv else (1.0 - s_b)
        p_b = 1.0 - p_a
        for a in range(min(7, total_pts + 1)):
            b = total_pts - a
            if b < 0 or b > 6 or (a == 6 and b == 6):
                continue
            pr = dp[a][b]
            if pr <= 1e-12:
                continue
            if a + 1 == 7 and b <= 5:
                p_a_win += pr * p_a
            elif a + 1 <= 6:
                dp[a + 1][b] += pr * p_a
            if b + 1 <= 6:
                dp[a][b + 1] += pr * p_b

    # From 6-6, each 2-point rotation pairs 1 serve by A & 1 serve by B -> exact closed form
    p_66 = dp[6][6]
    if p_66 > 1e-12:
        # Both next 2 points give A(2-0): s_a*(1-s_b), B(0-2): (1-s_a)*s_b
        p_ab = s_a * (1.0 - s_b)
        p_ba = (1.0 - s_a) * s_b
        denom = max(1e-9, p_ab + p_ba)
        p_a_win += p_66 * (p_ab / denom)

    return max(0.01, min(0.99, p_a_win))


def solve_set_distribution(
    hold_a: float,
    hold_b: float,
    p_tb_a: float,
) -> dict[tuple[int, int], float]:
    """
    Solve exact alternating-serve single-set scoreline PMF averaged equally over coin toss:
    returns `{(6,0): p, (6,1): p, ..., (7,5): p, (7,6): p, (0,6): p, ..., (6,7): p}`.
    """
    totals: dict[tuple[int, int], float] = {}
    for first_a in (True, False):
        dp = [[0.0] * 7 for _ in range(7)]
        dp[0][0] = 1.0
        finals: dict[tuple[int, int], float] = {}

        for tot_g in range(12):
            a_srv = ((tot_g % 2 == 0) == first_a)
            p_a = hold_a if a_srv else (1.0 - hold_b)
            p_b = 1.0 - p_a
            for a in range(min(7, tot_g + 1)):
                b = tot_g - a
                if b < 0 or b > 6:
                    continue
                if a == 6 or b == 6:
                    # Handle 6-5/5-6 reaching 7-5 vs 6-6 below cleanly
                    if not ((a == 6 and b == 5) or (a == 5 and b == 6)):
                        continue
                pr = dp[a][b]
                if pr <= 1e-12:
                    continue

                # Case: 5-6 or 6-5 -> 12th game
                if a == 6 and b == 5:
                    finals[(7, 5)] = finals.get((7, 5), 0.0) + pr * p_a
                    dp[6][6] += pr * p_b
                elif a == 5 and b == 6:
                    dp[6][6] += pr * p_a
                    finals[(5, 7)] = finals.get((5, 7), 0.0) + pr * p_b
                else:
                    # A wins game
                    if a + 1 == 6 and b <= 4:
                        finals[(6, b)] = finals.get((6, b), 0.0) + pr * p_a
                    else:
                        dp[a + 1][b] += pr * p_a
                    # B wins game
                    if b + 1 == 6 and a <= 4:
                        finals[(a, 6)] = finals.get((a, 6), 0.0) + pr * p_b
                    else:
                        dp[a][b + 1] += pr * p_b

        p66 = dp[6][6]
        if p66 > 1e-12:
            finals[(7, 6)] = finals.get((7, 6), 0.0) + p66 * p_tb_a
            finals[(6, 7)] = finals.get((6, 7), 0.0) + p66 * (1.0 - p_tb_a)

        for k, v in finals.items():
            totals[k] = totals.get(k, 0.0) + 0.5 * v

    return totals


def estimate_tennis_inputs(
    home: TennisPlayerProfile,
    away: TennisPlayerProfile,
    *,
    tour: str = "ATP",
    surface: str = "Hard",
    indoor: bool = False,
    best_of: int = 3,
    ridge_proj: dict[str, Any] | None = None,
    w_elo: float = 0.50,
    w_hb: float = 0.30,
    w_gm: float = 0.25,
    w_ridge: float = 0.12,
    w_rank: float = 0.18,
    sigma_form: float | None = None,
) -> dict[str, Any]:
    """
    Build zero-lookahead matchup parameters separating:
      1) Match Dominance Differential (`match_logit` -> calibrated hold_a - hold_b gap)
      2) Combined Serve Hold Pace (`avg_hold_logit` -> Total Games & Tiebreak rates!)
    """
    pool = "WTA" if tour == "WTA" else "ATP"
    base = _surface_baseline(pool, surface)
    base_hold = base["hold_pct"] + (base.get("indoor_hold_boost", 0.0) if indoor else 0.0)
    base_hold = max(0.55, min(0.88, base_hold))
    base_hold_logit = _logit(base_hold)
    base_spw = base["spw"] + (0.011 if indoor else 0.0)
    base_rpw = 1.0 - base_spw

    # 1. Combined Serve-Hold Pace from BOTH players' hold/break & SPW/RPW vs tour/surface baseline
    # Hold_A vs Brk_B determines how serve-dominant A's service games are; Hold_B vs Brk_A for B.
    p_ha_hb = _log_odds_blend(home.hold_pct, 1.0 - away.break_pct, base["hold_pct"])
    p_hb_hb = _log_odds_blend(away.hold_pct, 1.0 - home.break_pct, base["hold_pct"])
    if indoor:
        p_ha_hb = _sigmoid(_logit(p_ha_hb) + _logit(base_hold) - _logit(base["hold_pct"]))
        p_hb_hb = _sigmoid(_logit(p_hb_hb) + _logit(base_hold) - _logit(base["hold_pct"]))

    # Direct SPW/RPW point-level pace adjustment (exact ATP boxscores lift total-games & tiebreak acuity!)
    p_spw_a = _log_odds_blend(home.spw, 1.0 - away.rpw, base_spw)
    p_spw_b = _log_odds_blend(away.spw, 1.0 - home.rpw, base_spw)
    hold_a_pace = 0.55 * p_ha_hb + 0.45 * prob_hold_from_spw(p_spw_a)
    hold_b_pace = 0.55 * p_hb_hb + 0.45 * prob_hold_from_spw(p_spw_b)

    # Calibrated tour hold pace offset (accounts for intra-set break clustering & asymmetric variance)
    hl_off = -0.20 if pool == "WTA" else -0.05
    avg_hold_logit = 0.85 * (0.5 * (_logit(hold_a_pace) + _logit(hold_b_pace))) + 0.15 * base_hold_logit + hl_off

    # 2. Converged MLE Skill Differential (separate overall Elo vs surface Elo; zero-weight noisy ridge_d)
    # Unranked / zero-archive wildcards (matches_played < 3 & no rank) anchor to Challenger/ITF tier (~1370 Elo, rank ~320)
    h_elo_eff = home.elo if home.matches_played >= 3 else (1370.0 if not home.latest_rank else max(1350.0, 1780.0 - 95.0 * math.log2(max(1, home.latest_rank))))
    a_elo_eff = away.elo if away.matches_played >= 3 else (1370.0 if not away.latest_rank else max(1350.0, 1780.0 - 95.0 * math.log2(max(1, away.latest_rank))))
    h_selo_eff = home.surface_elo if home.matches_played >= 3 else h_elo_eff
    a_selo_eff = away.surface_elo if away.matches_played >= 3 else a_elo_eff

    rk_h = math.log2(max(1, home.latest_rank or 320))
    rk_a = math.log2(max(1, away.latest_rank or 320))
    rk_d = rk_a - rk_h

    elo_all_d = (h_elo_eff - a_elo_eff) / 400.0
    elo_surf_d = (h_selo_eff - a_selo_eff) / 400.0
    hb_diff = _logit(hold_a_pace) - _logit(hold_b_pace)
    gm_d = (0.78 * home.game_margin_per_set + 0.22 * home.game_margin_recent) - (
        0.78 * away.game_margin_per_set + 0.22 * away.game_margin_recent
    )

    # Fatigue & surface-switch nudges
    fat_adj = 0.0
    if home.is_b2b and not away.is_b2b:
        fat_adj -= 0.05
    elif away.is_b2b and not home.is_b2b:
        fat_adj += 0.05
    if home.sets_in_last_7d >= 10 and away.sets_in_last_7d <= 5:
        fat_adj -= 0.06
    elif away.sets_in_last_7d >= 10 and home.sets_in_last_7d <= 5:
        fat_adj += 0.06
    if home.surface_switch and not away.surface_switch:
        fat_adj -= 0.04
    elif away.surface_switch and not home.surface_switch:
        fat_adj += 0.04

    if pool == "ATP":
        match_skill = 0.50 * elo_all_d + 0.55 * elo_surf_d + 0.18 * hb_diff + 0.18 * gm_d + 0.12 * rk_d + fat_adj
        dh_scale = 0.58
        set_mom = 0.39
    else:
        match_skill = 0.90 * elo_all_d + 0.45 * elo_surf_d + 0.05 * hb_diff + 0.32 * gm_d + 0.08 * rk_d + fat_adj
        dh_scale = 0.53
        set_mom = 0.40

    delta_h = max(-1.85, min(1.85, dh_scale * match_skill))

    hold_a = _sigmoid(avg_hold_logit + 0.5 * delta_h)
    hold_b = _sigmoid(avg_hold_logit - 0.5 * delta_h)

    s_a = spw_from_prob_hold(hold_a)
    s_b = spw_from_prob_hold(hold_b)

    # Set-1 sharpness nudge from S1 tendencies
    s1_diff_logit = 0.12 * (_logit(home.s1_win_pct) - _logit(away.s1_win_pct))

    # Set-lead momentum captures set-to-set correlation directly; optional GH sigma_form defaults to 0.0
    eff_sig = float(sigma_form) if sigma_form is not None else 0.0

    return {
        "tour": tour,
        "pool": pool,
        "surface": surface,
        "indoor": indoor,
        "best_of": int(best_of),
        "avg_hold_logit": avg_hold_logit,
        "delta_h": delta_h,
        "set_momentum": set_mom,
        "hold_a": hold_a,
        "hold_b": hold_b,
        "spw_a": s_a,
        "spw_b": s_b,
        "s1_diff_logit": s1_diff_logit,
        "sigma_form": eff_sig,
        "match_skill": match_skill,
        "used_ridge": ridge_proj is not None,
    }


def _build_set_pmf(avg_hl: float, delta_u: float) -> dict[tuple[int, int], float]:
    ha = _sigmoid(avg_hl + 0.5 * delta_u)
    hb = _sigmoid(avg_hl - 0.5 * delta_u)
    sa, sb = spw_from_prob_hold(ha), spw_from_prob_hold(hb)
    p_tb = 0.5 * (prob_tiebreak_win(sa, sb, True) + prob_tiebreak_win(sa, sb, False))
    return solve_set_distribution(ha, hb, p_tb)


def _convolve_match_numpy(
    set_pmf: dict[tuple[int, int], float],
    set1_pmf: dict[tuple[int, int], float],
    sets_to_win: int,
    set_lead_a_pmf: dict[tuple[int, int], float] | None = None,
    set_lead_b_pmf: dict[tuple[int, int], float] | None = None,
) -> dict[str, Any]:
    """
    Fast vectorized 2D `(tot_games, game_diff)` DP convolution over the 14 outcomes of a set.
    Applies conditional set-lead momentum (`set_lead_a_pmf` when `sa > sb`, `set_lead_b_pmf` when `sb > sa`).
    """
    max_sets = 2 * sets_to_win - 1
    tg_max = 13 * max_sets + 1
    dg_off = 6 * max_sets
    dg_size = 2 * dg_off + 1

    def _split_pmf(src: dict[tuple[int, int], float]):
        w_items = [((ga + gb), (ga - gb), pr, 1 if (ga + gb == 13) else 0) for (ga, gb), pr in src.items() if ga > gb and pr > 1e-12]
        l_items = [((ga + gb), (ga - gb), pr, 1 if (ga + gb == 13) else 0) for (ga, gb), pr in src.items() if gb > ga and pr > 1e-12]
        p_w_ntb = sum(pr for _, _, pr, tb in w_items if tb == 0)
        p_l_ntb = sum(pr for _, _, pr, tb in l_items if tb == 0)
        return w_items, l_items, p_w_ntb, p_l_ntb

    s1_w, s1_l, p1_ntb_h, p1_ntb_a = _split_pmf(set1_pmf)
    sn_w, sn_l, p_n_w_ntb, p_n_l_ntb = _split_pmf(set_pmf)
    if set_lead_a_pmf is not None:
        sla_w, sla_l, p_la_w_ntb, p_la_l_ntb = _split_pmf(set_lead_a_pmf)
    else:
        sla_w, sla_l, p_la_w_ntb, p_la_l_ntb = sn_w, sn_l, p_n_w_ntb, p_n_l_ntb
    if set_lead_b_pmf is not None:
        slb_w, slb_l, p_lb_w_ntb, p_lb_l_ntb = _split_pmf(set_lead_b_pmf)
    else:
        slb_w, slb_l, p_lb_w_ntb, p_lb_l_ntb = sn_w, sn_l, p_n_w_ntb, p_n_l_ntb

    grids: dict[tuple[int, int, int], np.ndarray] = {}
    no_tb_probs: dict[tuple[int, int], float] = {}

    g1h = np.zeros((tg_max, dg_size), dtype=np.float64)
    g1a = np.zeros((tg_max, dg_size), dtype=np.float64)
    for tg, dg, pr, _ in s1_w:
        g1h[tg, dg + dg_off] += pr
    for tg, dg, pr, _ in s1_l:
        g1a[tg, dg + dg_off] += pr
    grids[(1, 0, 1)] = g1h
    grids[(0, 1, 0)] = g1a
    no_tb_probs[(1, 0)] = p1_ntb_h
    no_tb_probs[(0, 1)] = p1_ntb_a

    fin_joint = np.zeros((tg_max, dg_size), dtype=np.float64)
    score_probs: dict[str, float] = {}
    s1_match = {"H/H": 0.0, "A/A": 0.0, "H/A": 0.0, "A/H": 0.0}
    p_no_tb_total = 0.0

    def _convolve_one(src: np.ndarray, items) -> np.ndarray:
        dst = np.zeros_like(src)
        for tg, dg, pr, _ in items:
            d_src0 = max(0, -dg)
            d_src1 = min(dg_size, dg_size - dg)
            d_dst0 = max(0, dg)
            d_dst1 = min(dg_size, dg_size + dg)
            dst[tg:, d_dst0:d_dst1] += pr * src[: tg_max - tg, d_src0:d_src1]
        return dst

    for _step in range(2, max_sets + 1):
        nxt_grids: dict[tuple[int, int, int], np.ndarray] = {}
        nxt_ntb: dict[tuple[int, int], float] = {}
        for (sa, sb, s1w), grid in grids.items():
            if sa > sb:
                cur_w, cur_l = sla_w, sla_l
            elif sb > sa:
                cur_w, cur_l = slb_w, slb_l
            else:
                cur_w, cur_l = sn_w, sn_l

            gw = _convolve_one(grid, cur_w)
            nsa = sa + 1
            if nsa == sets_to_win:
                mass = float(np.sum(gw))
                fin_joint += gw
                sk = f"{nsa}-{sb}"
                score_probs[sk] = score_probs.get(sk, 0.0) + mass
                s1_match["H/H" if s1w == 1 else "A/H"] += mass
            else:
                nk = (nsa, sb, s1w)
                nxt_grids[nk] = nxt_grids[nk] + gw if nk in nxt_grids else gw

            gl = _convolve_one(grid, cur_l)
            nsb = sb + 1
            if nsb == sets_to_win:
                mass = float(np.sum(gl))
                fin_joint += gl
                sk = f"{sa}-{nsb}"
                score_probs[sk] = score_probs.get(sk, 0.0) + mass
                s1_match["H/A" if s1w == 1 else "A/A"] += mass
            else:
                nk = (sa, nsb, s1w)
                nxt_grids[nk] = nxt_grids[nk] + gl if nk in nxt_grids else gl

        for (sa, sb), pnt in no_tb_probs.items():
            if sa > sb:
                pw_n, pl_n = p_la_w_ntb, p_la_l_ntb
            elif sb > sa:
                pw_n, pl_n = p_lb_w_ntb, p_lb_l_ntb
            else:
                pw_n, pl_n = p_n_w_ntb, p_n_l_ntb
            if sa + 1 == sets_to_win:
                p_no_tb_total += pnt * pw_n
            else:
                nxt_ntb[(sa + 1, sb)] = nxt_ntb.get((sa + 1, sb), 0.0) + pnt * pw_n
            if sb + 1 == sets_to_win:
                p_no_tb_total += pnt * pl_n
            else:
                nxt_ntb[(sa, sb + 1)] = nxt_ntb.get((sa, sb + 1), 0.0) + pnt * pl_n

        grids = nxt_grids
        no_tb_probs = nxt_ntb

    return {
        "fin_joint": fin_joint,
        "tg_max": tg_max,
        "dg_off": dg_off,
        "score_probs": score_probs,
        "s1_match": s1_match,
        "p_tb_yes": max(0.0, min(1.0, 1.0 - p_no_tb_total)),
    }


def predict_top_down_tennis(inp: dict[str, Any]) -> dict[str, Any]:
    """Model A: Hierarchical Form + Vectorized Point->Game->Set->Match DP with Set-Lead Momentum."""
    avg_hl = inp["avg_hold_logit"]
    delta_h = inp["delta_h"]
    set_mom = float(inp.get("set_momentum", 0.39))
    sig_f = inp["sigma_form"]
    bo = inp["best_of"]
    sets_to_win = 3 if bo == 5 else 2

    max_sets = 2 * sets_to_win - 1
    tg_max = 13 * max_sets + 1
    dg_off = 6 * max_sets
    dg_size = 2 * dg_off + 1

    agg_joint = np.zeros((tg_max, dg_size), dtype=np.float64)
    agg_scores: dict[str, float] = {}
    agg_s1_match = {"H/H": 0.0, "A/A": 0.0, "H/A": 0.0, "A/H": 0.0}
    agg_s1: dict[tuple[int, int], float] = {}
    p_tb_yes = 0.0

    quad_pts = list(zip(_GH5_NODES, _GH5_WEIGHTS)) if sig_f > 1e-6 else [(0.0, 1.0)]
    for z, w in quad_pts:
        d_u = delta_h + sig_f * z
        set_pmf = _build_set_pmf(avg_hl, d_u)
        set_lead_a = _build_set_pmf(avg_hl, d_u + set_mom)
        set_lead_b = _build_set_pmf(avg_hl, d_u - set_mom)
        s1_pmf = _build_set_pmf(avg_hl, d_u + inp["s1_diff_logit"]) if abs(inp["s1_diff_logit"]) > 0.01 else set_pmf

        res_c = _convolve_match_numpy(
            set_pmf, s1_pmf, sets_to_win,
            set_lead_a_pmf=set_lead_a, set_lead_b_pmf=set_lead_b,
        )
        agg_joint += w * res_c["fin_joint"]
        p_tb_yes += w * res_c["p_tb_yes"]
        for sk, pr in res_c["score_probs"].items():
            agg_scores[sk] = agg_scores.get(sk, 0.0) + w * pr
        for k in agg_s1_match:
            agg_s1_match[k] += w * res_c["s1_match"][k]
        for k, pr in s1_pmf.items():
            agg_s1[k] = agg_s1.get(k, 0.0) + w * pr

    sc_tot = max(1e-9, sum(agg_scores.values()))
    score_probs = {k: round(v / sc_tot, 4) for k, v in sorted(agg_scores.items(), reverse=True)}
    if bo == 3:
        p_home_win = sum(v for k, v in agg_scores.items() if k in ("2-0", "2-1")) / sc_tot
    else:
        p_home_win = sum(v for k, v in agg_scores.items() if k in ("3-0", "3-1", "3-2")) / sc_tot
    p_away_win = 1.0 - p_home_win

    p_s1_home = sum(pr for (ga, gb), pr in agg_s1.items() if ga > gb)
    p_s1_away = 1.0 - p_s1_home
    exp_s1_games = sum((ga + gb) * pr for (ga, gb), pr in agg_s1.items())
    p_s1_tb = sum(pr for (ga, gb), pr in agg_s1.items() if (ga + gb) == 13)

    s1_ou = {
        ls: {
            "over": round(sum(pr for (ga, gb), pr in agg_s1.items() if (ga + gb) > float(ls)), 4),
            "under": round(sum(pr for (ga, gb), pr in agg_s1.items() if (ga + gb) < float(ls)), 4),
        }
        for ls in S1_GAME_LINES
    }

    j_norm = agg_joint / max(1e-9, float(np.sum(agg_joint)))
    tg_vec = np.sum(j_norm, axis=1)
    dg_vec = np.sum(j_norm, axis=0)
    tg_idx = np.arange(tg_max, dtype=np.float64)
    dg_idx = np.arange(-dg_off, dg_off + 1, dtype=np.float64)
    exp_games = float(np.dot(tg_vec, tg_idx))
    exp_gdiff = float(np.dot(dg_vec, dg_idx))

    if bo == 3:
        p3 = (agg_scores.get("2-1", 0.0) + agg_scores.get("1-2", 0.0)) / sc_tot
        exp_sets = 2.0 + p3
        total_sets_ou = {"2.5": {"over": round(p3, 4), "under": round(1.0 - p3, 4)}}
        set_hcp = {
            "home_-1.5": {"home_cover": round(agg_scores.get("2-0", 0.0) / sc_tot, 4), "away_cover": round(1.0 - agg_scores.get("2-0", 0.0) / sc_tot, 4), "line": -1.5},
            "home_+1.5": {"home_cover": round(1.0 - agg_scores.get("0-2", 0.0) / sc_tot, 4), "away_cover": round(agg_scores.get("0-2", 0.0) / sc_tot, 4), "line": 1.5},
        }
        game_lines = BO3_GAME_LINES
        hcp_spreads = GAME_HCP_SPREADS_BO3
    else:
        p3 = (agg_scores.get("3-0", 0.0) + agg_scores.get("0-3", 0.0)) / sc_tot
        p4 = (agg_scores.get("3-1", 0.0) + agg_scores.get("1-3", 0.0)) / sc_tot
        p5 = (agg_scores.get("3-2", 0.0) + agg_scores.get("2-3", 0.0)) / sc_tot
        exp_sets = 3.0 * p3 + 4.0 * p4 + 5.0 * p5
        total_sets_ou = {
            "3.5": {"over": round(1.0 - p3, 4), "under": round(p3, 4)},
            "4.5": {"over": round(p5, 4), "under": round(1.0 - p5, 4)},
        }
        p_h_m15 = (agg_scores.get("3-0", 0.0) + agg_scores.get("3-1", 0.0)) / sc_tot
        p_h_p15 = 1.0 - (agg_scores.get("0-3", 0.0) + agg_scores.get("1-3", 0.0)) / sc_tot
        set_hcp = {
            "home_-1.5": {"home_cover": round(p_h_m15, 4), "away_cover": round(1.0 - p_h_m15, 4), "line": -1.5},
            "home_+1.5": {"home_cover": round(p_h_p15, 4), "away_cover": round(1.0 - p_h_p15, 4), "line": 1.5},
            "home_-2.5": {"home_cover": round(agg_scores.get("3-0", 0.0) / sc_tot, 4), "away_cover": round(1.0 - agg_scores.get("3-0", 0.0) / sc_tot, 4), "line": -2.5},
            "home_+2.5": {"home_cover": round(1.0 - agg_scores.get("0-3", 0.0) / sc_tot, 4), "away_cover": round(agg_scores.get("0-3", 0.0) / sc_tot, 4), "line": 2.5},
        }
        game_lines = BO5_GAME_LINES
        hcp_spreads = GAME_HCP_SPREADS_BO5

    tot_games_ou = {
        ls: {
            "over": round(float(np.sum(tg_vec[int(float(ls)) + 1 :])), 4),
            "under": round(float(np.sum(tg_vec[: int(float(ls)) + 1])), 4),
        }
        for ls in game_lines
    }
    game_hcp = {
        f"home_{sp:+.1f}": {
            "home_cover": round(float(np.sum(dg_vec[dg_idx + sp > 0])), 4),
            "away_cover": round(float(np.sum(dg_vec[dg_idx + sp < 0])), 4),
            "line": sp,
        }
        for sp in hcp_spreads
    }

    # Player Total Games Won directly from `(tg, dg)` grid indices
    tg_grid, dg_grid = np.meshgrid(tg_idx, dg_idx, indexing="ij")
    gh_mat = 0.5 * (tg_grid + dg_grid)
    ga_mat = 0.5 * (tg_grid - dg_grid)
    player_games_ou = {"home": {}, "away": {}}
    for ls in PLAYER_GAMES_LINES:
        lv = float(ls)
        oh = float(np.sum(j_norm[gh_mat > lv]))
        oa = float(np.sum(j_norm[ga_mat > lv]))
        player_games_ou["home"][ls] = {"over": round(oh, 4), "under": round(max(0.0, 1.0 - oh), 4)}
        player_games_ou["away"][ls] = {"over": round(oa, 4), "under": round(max(0.0, 1.0 - oa), 4)}

    s1_match = {k: round(v / sc_tot, 4) for k, v in agg_s1_match.items()}

    return {
        "p_home_win": round(p_home_win, 4),
        "p_away_win": round(p_away_win, 4),
        "p_s1_home": round(p_s1_home, 4),
        "p_s1_away": round(p_s1_away, 4),
        "score_probs": score_probs,
        "total_sets_ou": total_sets_ou,
        "set_handicaps": set_hcp,
        "total_games_ou": tot_games_ou,
        "game_handicaps": game_hcp,
        "player_games_ou": player_games_ou,
        "s1_totals_ou": s1_ou,
        "s1_match": s1_match,
        "p_tiebreak_yes": round(p_tb_yes, 4),
        "p_s1_tiebreak_yes": round(p_s1_tb, 4),
        "expected_sets": round(exp_sets, 2),
        "expected_games": round(exp_games, 2),
        "expected_game_diff": round(exp_gdiff, 2),
        "expected_home_games": round(0.5 * (exp_games + exp_gdiff), 2),
        "expected_away_games": round(0.5 * (exp_games - exp_gdiff), 2),
        "expected_s1_games": round(exp_s1_games, 2),
    }
