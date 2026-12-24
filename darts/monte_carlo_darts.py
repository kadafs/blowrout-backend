"""
Visit-by-Visit 501 Monte Carlo Engine & Consensus Combiner for Darts.

Simulates actual 501 legs visit-by-visit using NumPy vectorization calibrated to
each player's pre-match scoring distribution (Fir9, 180s, 140+, 100+), checkout
efficiency (COE) by finish zone, and zero-lookahead 3DA/Elo skill, then chains
simulated legs into Best-of-N matches with alternating throw and 50/50 Leg-1 bull toss.

Provides predict_consensus() blending Top-Down DP + 501 Monte Carlo, mirroring
ncaa-api/mlb/consensus_f5_v4.py.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

from darts.player_profiles import DEFAULT_TOUR_BASELINE, PlayerProfile
from darts.top_down_darts import (
    HIGH_OUT_BASE_HAZARDS,
    _build_co_100_ou,
    _estimate_expected_high_out,
    compute_player_checkout_hazards,
    predict_top_down,
    race_to_for_round,
    summarize_scorelines,
)

BOGEY_SCORES = frozenset({169, 168, 166, 165, 163, 162, 159})
# Discrete visit buckets preserving PDC scoring variance (mean solved dynamically to Fir9)
SCORING_VALUES = np.array([180, 140, 121, 100, 83, 60, 43, 26], dtype=np.int32)


def _solve_scoring_probs(p: PlayerProfile, tour: dict[str, float]) -> np.ndarray:
    """
    Build an 8-bin 3-dart scoring visit probability vector (>170 phase) matching:
      - r180_per_scoring_visit (calibrated from r180_per_leg / ~3.65 scoring visits)
      - r140+ rate, r100+ rate
      - target scoring average = blended Fir9 + Elo/3DA adjustment
    """
    t_fir9 = tour.get("fir9", DEFAULT_TOUR_BASELINE["fir9"])
    t_3da = tour.get("three_da", DEFAULT_TOUR_BASELINE["three_da"])

    # Combine Fir9 (early scoring engine) with overall 3DA & Elo context
    target_avg = (
        0.52 * (0.70 * p.fir9 + 0.30 * p.fir9_recent)
        + 0.48 * ((0.65 * p.three_da + 0.35 * p.three_da_recent) + (t_fir9 - t_3da))
    )
    target_avg = float(np.clip(target_avg, 74.0, 122.0))

    # ~3.65 open-scoring (>170) visits occur per leg on average in PDC play
    sc_visits = 3.65
    blend_180_leg = 0.85 * p.r180_per_leg + 0.15 * getattr(p, "r180_per_leg_recent", p.r180_per_leg)
    p180 = float(np.clip(blend_180_leg / sc_visits, 0.004, 0.175))
    p140_total = float(np.clip(p.r140_per_leg / sc_visits, p180 + 0.025, 0.40))
    p140 = max(0.015, p140_total - p180)
    p100_total = float(np.clip(p.r100_per_leg / sc_visits, p140_total + 0.06, 0.64))
    rem_100 = p100_total - p140_total
    p121 = 0.25 * rem_100
    p100 = 0.75 * rem_100

    fixed_probs = np.array([p180, p140, p121, p100])
    fixed_vals = SCORING_VALUES[:4]
    rem_mass = max(0.15, 1.0 - float(fixed_probs.sum()))
    rem_pts_needed = target_avg - float(np.dot(fixed_probs, fixed_vals))
    target_low_mean = float(np.clip(rem_pts_needed / rem_mass, 34.0, 81.0))

    # Exponential tilting over low scoring bins [83, 60, 43, 26] to hit target_low_mean
    low_vals = SCORING_VALUES[4:].astype(np.float64)
    # Solve sum(w_i * v_i) / sum(w_i) = target_low_mean via bisection on tilt beta
    lo, hi = -0.35, 0.35
    for _ in range(30):
        mid = 0.5 * (lo + hi)
        logits = mid * (low_vals - 58.0)
        logits -= logits.max()
        w = np.exp(logits)
        w /= w.sum()
        if float(np.dot(w, low_vals)) < target_low_mean:
            lo = mid
        else:
            hi = mid
    mid = 0.5 * (lo + hi)
    logits = mid * (low_vals - 58.0)
    logits -= logits.max()
    w_low = np.exp(logits)
    w_low /= w_low.sum()
    low_probs = rem_mass * w_low

    probs = np.concatenate([fixed_probs, low_probs])
    probs /= probs.sum()
    return probs


def _simulate_legs_batch(
    home_probs: np.ndarray,
    away_probs: np.ndarray,
    coe_home: float,
    coe_away: float,
    tour_coe: float,
    n_legs: int,
    starter_idx: int,
    rng: np.random.Generator,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """
    Simulate n_legs of 501 SIDO simultaneously in vectorized NumPy.
    starter_idx: 0 if Home throws first, 1 if Away throws first.

    Returns:
      winners (bool[n_legs]: True if Home won leg),
      win_darts (int32[n_legs]),
      c180_home (int32[n_legs]),
      c180_away (int32[n_legs])
    """
    rem = np.full((n_legs, 2), 501, dtype=np.int32)
    alive = np.ones(n_legs, dtype=bool)
    winners = np.zeros(n_legs, dtype=bool)
    win_darts = np.zeros(n_legs, dtype=np.int32)
    c180 = np.zeros((n_legs, 2), dtype=np.int32)

    cdf_list = [np.cumsum(home_probs), np.cumsum(away_probs)]
    coe_scale = [
        float(np.clip(coe_home / max(tour_coe, 0.20), 0.55, 1.55)),
        float(np.clip(coe_away / max(tour_coe, 0.20), 0.55, 1.55)),
    ]

    max_visits = 14
    for v_idx in range(1, max_visits + 1):
        if not np.any(alive):
            break
        for offset in (0, 1):
            idx_alive = np.flatnonzero(alive)
            if idx_alive.size == 0:
                break
            p_side = (starter_idx + offset) & 1
            scores_rem = rem[idx_alive, p_side]

            # Partition active players by finish state
            in_scoring = scores_rem > 170
            # Note: bogey numbers <= 170 need setup visit, not live outshot
            is_bogey = np.isin(scores_rem, tuple(BOGEY_SCORES))
            can_finish = (~in_scoring) & (~is_bogey)

            # 1) Scoring / bogey-setup phase
            idx_score = idx_alive[in_scoring]
            if idx_score.size > 0:
                u = rng.random(idx_score.size)
                bins = np.searchsorted(cdf_list[p_side], u, side="right")
                bins = np.minimum(bins, len(SCORING_VALUES) - 1)
                pts = SCORING_VALUES[bins]
                # Guard against bust / leaving < 2 when transitioning near 170
                cur_rem = rem[idx_score, p_side]
                nxt_rem = cur_rem - pts
                # Realistic setup safeguard: if scoring throw leaves 1 or <0, leave 40/32/setup
                bad = nxt_rem <= 1
                if np.any(bad):
                    pts = np.where(bad, np.maximum(0, cur_rem - 40), pts)
                c180[idx_score, p_side] += (~bad) & (pts == 180)
                rem[idx_score, p_side] -= pts

            # Setup from bogey number (e.g. 169 -> leave 40 or 60)
            idx_bogey = idx_alive[is_bogey]
            if idx_bogey.size > 0:
                rem[idx_bogey, p_side] = rng.choice([32, 36, 40, 52, 60], size=idx_bogey.size)

            # 2) Checkout phase (<= 170 and valid outshot)
            idx_co = idx_alive[can_finish]
            if idx_co.size > 0:
                r_co = rem[idx_co, p_side]
                scale = coe_scale[p_side]

                # Zone base checkout prob per 3-dart visit calibrated to Tour Hold~61.9%, WinDarts~15.7
                base_p = np.where(
                    r_co <= 40,
                    0.565,
                    np.where(
                        r_co <= 60,
                        0.500,
                        np.where(
                            r_co <= 100,
                            0.365,
                            np.where(r_co <= 130, 0.180, 0.105),
                        ),
                    ),
                )
                # Keep odd small numbers slightly lower (must hit single + double)
                is_odd_low = (r_co <= 40) & ((r_co & 1) == 1)
                base_p = np.where(is_odd_low, base_p * 0.85, base_p)
                p_hit = np.clip(base_p * scale, 0.03, 0.82)

                u_co = rng.random(idx_co.size)
                hits = u_co < p_hit

                if np.any(hits):
                    won_indices = idx_co[hits]
                    won_rem = r_co[hits]
                    winners[won_indices] = (p_side == 0)
                    alive[won_indices] = False
                    # Typical darts used on finishing visit (1-3 darts depending on finish value)
                    d_last = np.where(won_rem <= 40, rng.integers(1, 4, size=won_indices.size),
                             np.where(won_rem <= 100, rng.integers(2, 4, size=won_indices.size), 3))
                    win_darts[won_indices] = (v_idx - 1) * 3 + d_last

                misses = ~hits
                if np.any(misses):
                    miss_idx = idx_co[misses]
                    miss_r = r_co[misses]
                    # On missed checkout: <=40 splits/stays on double (or busts slightly -> halve); >40 drops onto favorite double
                    stay_double = miss_r <= 40
                    # If >40, score leaves clean double between 8 and 40 (mostly 40, 32, 20, 16)
                    new_double = rng.choice([40, 32, 24, 20, 16, 12, 8], size=miss_idx.size, p=[0.28, 0.25, 0.10, 0.15, 0.12, 0.05, 0.05])
                    # If already <=40, ~55% split to half or smaller even double, 45% stay
                    split_mask = rng.random(miss_idx.size) < 0.55
                    reduced_double = np.where((miss_r & 1) == 1, np.maximum(2, miss_r - 1), np.where(miss_r >= 8, np.where(split_mask, miss_r // 2, miss_r), miss_r))
                    rem[miss_idx, p_side] = np.where(stay_double, reduced_double, new_double)

    # Safety resolve any ultra-rare slow legs reaching max_visits
    still = np.flatnonzero(alive)
    if still.size > 0:
        h_better = rem[still, 0] <= rem[still, 1]
        winners[still] = h_better
        win_darts[still] = max_visits * 3
    return winners, win_darts, c180[:, 0], c180[:, 1]


def predict_monte_carlo(
    home: PlayerProfile,
    away: PlayerProfile,
    race_to: int = 6,
    format_type: str = "legs",
    n_sims: int = 6000,
    p_home_starts_leg1: float = 0.50,
    tour: dict[str, float] | None = None,
    seed: int | None = None,
) -> dict[str, Any]:
    """
    Simulate n_sims full matches by generating independent 501 visit-by-visit legs
    (A throwing first & B throwing first) and chaining into either Leg Play or Set Play.
    """
    b = tour or DEFAULT_TOUR_BASELINE
    rng = np.random.default_rng(seed)

    p_vec_h = _solve_scoring_probs(home, b)
    p_vec_a = _solve_scoring_probs(away, b)
    coe_h = 0.70 * home.coe + 0.30 * home.coe_recent
    coe_a = 0.70 * away.coe + 0.30 * away.coe_recent
    tour_coe = b.get("coe", DEFAULT_TOUR_BASELINE["coe"])

    max_units = 2 * race_to - 1
    pool_size = max(3000, int(n_sims * 1.5))
    w_hf, d_hf, h180_hf, a180_hf = _simulate_legs_batch(p_vec_h, p_vec_a, coe_h, coe_a, tour_coe, pool_size, 0, rng)
    w_af, d_af, h180_af, a180_af = _simulate_legs_batch(p_vec_h, p_vec_a, coe_h, coe_a, tour_coe, pool_size, 1, rng)

    p_home_hold = float(w_hf.mean())
    p_away_hold = float((~w_af).mean())
    avg_win_darts_h = float(d_hf[w_hf].mean()) if np.any(w_hf) else 15.7
    avg_win_darts_a = float(d_af[~w_af].mean()) if np.any(~w_af) else 15.7
    sim_180_per_leg = float((h180_hf.sum() + a180_hf.sum() + h180_af.sum() + a180_af.sum()) / (2 * pool_size))

    first_home = rng.random(n_sims) < p_home_starts_leg1  # (n_sims,)
    match_rows = np.arange(n_sims)
    exact_legs_dist: dict[int, float] | None = None

    if format_type == "sets":
        # Simulate Best-of-(2*race_to-1) sets, each set Best-of-5 legs (first to 3 legs)
        idx_h = rng.integers(0, pool_size, size=(n_sims, max_units, 5))
        idx_a = rng.integers(0, pool_size, size=(n_sims, max_units, 5))

        set_slots = np.arange(max_units)[None, :]
        set_home_starts = ((set_slots % 2) == 0) == first_home[:, None]  # (n_sims, max_units)
        leg_slots = np.arange(5)[None, None, :]
        leg_home_throws = ((leg_slots % 2) == 0) == set_home_starts[:, :, None]  # (n_sims, max_units, 5)

        leg_hw = np.where(leg_home_throws, w_hf[idx_h], w_af[idx_a])
        leg_h180 = np.where(leg_home_throws, h180_hf[idx_h], h180_af[idx_a])
        leg_a180 = np.where(leg_home_throws, a180_hf[idx_h], a180_af[idx_a])
        leg_180 = leg_h180 + leg_a180

        cum_lh = np.cumsum(leg_hw, axis=2)
        cum_la = np.cumsum(~leg_hw, axis=2)
        set_done = (cum_lh >= 3) | (cum_la >= 3)
        dec_leg = np.argmax(set_done, axis=2)  # (n_sims, max_units)

        flat_r = np.repeat(match_rows[:, None], max_units, axis=1)
        flat_s = np.repeat(set_slots, n_sims, axis=0)
        set_h_legs = cum_lh[flat_r, flat_s, dec_leg]
        set_a_legs = cum_la[flat_r, flat_s, dec_leg]
        set_home_win = set_h_legs > set_a_legs
        set_legs_count = dec_leg + 1
        set_h180 = np.cumsum(leg_h180, axis=2)[flat_r, flat_s, dec_leg]
        set_a180 = np.cumsum(leg_a180, axis=2)[flat_r, flat_s, dec_leg]
        set_180s = set_h180 + set_a180

        cum_sh = np.cumsum(set_home_win, axis=1)
        cum_sa = np.cumsum(~set_home_win, axis=1)
        match_done = (cum_sh >= race_to) | (cum_sa >= race_to)
        dec_set = np.argmax(match_done, axis=1)

        final_h = cum_sh[match_rows, dec_set]
        final_a = cum_sa[match_rows, dec_set]
        final_h_legs = np.cumsum(set_h_legs, axis=1)[match_rows, dec_set]
        final_a_legs = np.cumsum(set_a_legs, axis=1)[match_rows, dec_set]
        final_legs = final_h_legs + final_a_legs
        final_h_180s = np.cumsum(set_h180, axis=1)[match_rows, dec_set]
        final_a_180s = np.cumsum(set_a180, axis=1)[match_rows, dec_set]
        final_180s = final_h_180s + final_a_180s

        u_legs, c_legs = np.unique(final_legs, return_counts=True)
        exact_legs_dist = {int(ll): float(cnt) / n_sims for ll, cnt in zip(u_legs, c_legs)}
    else:
        idx_h = rng.integers(0, pool_size, size=(n_sims, max_units))
        idx_a = rng.integers(0, pool_size, size=(n_sims, max_units))

        leg_slots = np.arange(max_units)[None, :]
        slot_home_throws = ((leg_slots % 2) == 0) == first_home[:, None]

        leg_home_win = np.where(slot_home_throws, w_hf[idx_h], w_af[idx_a])
        leg_h180 = np.where(slot_home_throws, h180_hf[idx_h], h180_af[idx_a])
        leg_a180 = np.where(slot_home_throws, a180_hf[idx_h], a180_af[idx_a])
        leg_180s = leg_h180 + leg_a180

        cum_h = np.cumsum(leg_home_win, axis=1)
        cum_a = np.cumsum(~leg_home_win, axis=1)
        done_mask = (cum_h >= race_to) | (cum_a >= race_to)
        decisive_idx = np.argmax(done_mask, axis=1)
        final_h = cum_h[match_rows, decisive_idx]
        final_a = cum_a[match_rows, decisive_idx]
        final_h_legs = final_h
        final_a_legs = final_a
        final_h_180s = np.cumsum(leg_h180, axis=1)[match_rows, decisive_idx]
        final_a_180s = np.cumsum(leg_a180, axis=1)[match_rows, decisive_idx]
        final_180s = final_h_180s + final_a_180s

    p_home_win = float(np.mean(final_h > final_a))
    p_away_win = 1.0 - p_home_win

    scorelines: dict[tuple[int, int], float] = {}
    unique_scores, counts = np.unique(np.stack([final_h, final_a], axis=1), axis=0, return_counts=True)
    for (hh, aa), cnt in zip(unique_scores, counts):
        scorelines[(int(hh), int(aa))] = float(cnt) / n_sims

    summary = summarize_scorelines(
        scorelines,
        race_to,
        sim_180_per_leg,
        format_type=format_type,
        exact_legs_dist=exact_legs_dist,
        include_props=False,
    )

    def _mc_ou(arr: np.ndarray, min_l: float, max_l: float) -> dict[str, dict[str, float]]:
        mean_v = float(np.mean(arr))
        center_v = max(1, min(31, round(mean_v)))
        lo_x = max(0, center_v - 3)
        hi_x = min(35, max(lo_x + 6, center_v + 4))
        out_map: dict[str, dict[str, float]] = {}
        for half in sorted({x + 0.5 for x in range(lo_x, hi_x)}):
            if min_l <= half <= max_l:
                p_ov = float(np.mean(arr > half))
                out_map[f"{half:.1f}"] = {"over": round(p_ov, 4), "under": round(1.0 - p_ov, 4)}
        return out_map

    summary["expected_180s"] = round(float(np.mean(final_180s)), 3)
    summary["expected_180s_home"] = round(float(np.mean(final_h_180s)), 3)
    summary["expected_180s_away"] = round(float(np.mean(final_a_180s)), 3)
    summary["total_180s_ou"] = _mc_ou(final_180s, 2.5, 34.5)
    summary["home_180s_ou"] = _mc_ou(final_h_180s, 0.5, 18.5)
    summary["away_180s_ou"] = _mc_ou(final_a_180s, 0.5, 18.5)

    p_m_h = float(np.mean(final_h_180s > final_a_180s))
    p_m_d = float(np.mean(final_h_180s == final_a_180s))
    p_m_a = float(np.mean(final_a_180s > final_h_180s))
    summary["most_180s"] = {
        "home": round(p_m_h, 4),
        "draw": round(p_m_d, 4),
        "away": round(p_m_a, 4),
        "home_dnb": round(p_m_h / max(1e-9, p_m_h + p_m_a), 4),
        "away_dnb": round(p_m_a / max(1e-9, p_m_h + p_m_a), 4),
    }

    # Exact MC checkout probabilities over simulated (final_h_legs, final_a_legs)
    hz_h = compute_player_checkout_hazards(home, b)
    hz_a = compute_player_checkout_hazards(away, b)
    ho_ou: dict[str, dict[str, float]] = {}
    h_ho_ou: dict[str, dict[str, float]] = {}
    a_ho_ou: dict[str, dict[str, float]] = {}
    for line_k, base_v in HIGH_OUT_BASE_HAZARDS.items():
        lh = hz_h.get(line_k, base_v)
        la = hz_a.get(line_k, base_v)
        p_m = float(np.mean(1.0 - np.exp(-lh * final_h_legs - la * final_a_legs)))
        ho_ou[line_k] = {"over": round(p_m, 4), "under": round(1.0 - p_m, 4)}
        if line_k in ("99.5", "100.5", "110.5", "120.5"):
            ph_v = float(np.mean(1.0 - np.exp(-lh * final_h_legs)))
            pa_v = float(np.mean(1.0 - np.exp(-la * final_a_legs)))
            h_ho_ou[line_k] = {"over": round(ph_v, 4), "under": round(1.0 - ph_v, 4)}
            a_ho_ou[line_k] = {"over": round(pa_v, 4), "under": round(1.0 - pa_v, 4)}

    summary["high_out_ou"] = ho_ou
    summary["home_high_out_ou"] = h_ho_ou
    summary["away_high_out_ou"] = a_ho_ou
    summary["expected_high_out"] = _estimate_expected_high_out(ho_ou)

    co_u_pairs, co_u_cnts = np.unique(np.stack([final_h_legs, final_a_legs], axis=1), axis=0, return_counts=True)
    co_won_pairs = [(float(hl), float(al), float(cnt) / n_sims) for (hl, al), cnt in zip(co_u_pairs, co_u_cnts)]
    exp_co_100, co_100_ou, home_co_100_ou, away_co_100_ou = _build_co_100_ou(
        co_won_pairs,
        hz_h.get("99.5", HIGH_OUT_BASE_HAZARDS["99.5"]),
        hz_a.get("99.5", HIGH_OUT_BASE_HAZARDS["99.5"]),
    )
    summary["expected_co_100_plus"] = exp_co_100
    summary["co_100_plus_ou"] = co_100_ou
    summary["home_co_100_plus_ou"] = home_co_100_ou
    summary["away_co_100_plus_ou"] = away_co_100_ou

    return {
        "model": "monte_carlo_501",
        "format_type": format_type,
        "n_sims": n_sims,
        "p_home_hold": round(p_home_hold, 5),
        "p_away_hold": round(p_away_hold, 5),
        "p_home_break": round(1.0 - p_away_hold, 5),
        "p_away_break": round(1.0 - p_home_hold, 5),
        "sim_avg_win_darts_home": round(avg_win_darts_h, 2),
        "sim_avg_win_darts_away": round(avg_win_darts_a, 2),
        "sim_180_per_leg": round(sim_180_per_leg, 4),
        **summary,
        "p_home_win": round(p_home_win, 5),
        "p_away_win": round(p_away_win, 5),
        "fair_odds_home": round(1.0 / max(p_home_win, 1e-4), 3),
        "fair_odds_away": round(1.0 / max(p_away_win, 1e-4), 3),
    }


def predict_consensus(
    home: PlayerProfile,
    away: PlayerProfile,
    round_code: str | None = None,
    race_to: int | None = None,
    format_type: str = "legs",
    p_home_starts_leg1: float = 0.50,
    tour: dict[str, float] | None = None,
    td_weight: float = 0.60,
    mc_sims: int = 5000,
    seed: int | None = None,
) -> dict[str, Any]:
    """
    Combine Top-Down Analytic DP + Visit-by-Visit 501 Monte Carlo into final Consensus projection.
    """
    r_to = race_to if race_to is not None else race_to_for_round(round_code, fallback=6)
    td = predict_top_down(home, away, race_to=r_to, format_type=format_type, p_home_starts_leg1=p_home_starts_leg1, tour=tour)
    mc = predict_monte_carlo(home, away, race_to=r_to, format_type=format_type, n_sims=mc_sims, p_home_starts_leg1=p_home_starts_leg1, tour=tour, seed=seed)

    mc_weight = 1.0 - td_weight
    p_home = td_weight * td["p_home_win"] + mc_weight * mc["p_home_win"]
    p_away = 1.0 - p_home
    exp_units = td_weight * td["expected_units"] + mc_weight * mc["expected_units"]
    exp_legs = td_weight * td["expected_legs"] + mc_weight * mc["expected_legs"]
    exp_180s = td_weight * td["expected_180s"] + mc_weight * mc["expected_180s"]
    exp_180s_h = td_weight * td["expected_180s_home"] + mc_weight * mc["expected_180s_home"]
    exp_180s_a = td_weight * td["expected_180s_away"] + mc_weight * mc["expected_180s_away"]

    def _blend_ou(td_map: dict[str, dict[str, float]], mc_map: dict[str, dict[str, float]]) -> dict[str, dict[str, float]]:
        out_m: dict[str, dict[str, float]] = {}
        for line, vals in td_map.items():
            mc_v = mc_map.get(line, vals)
            p_o = td_weight * vals["over"] + mc_weight * mc_v["over"]
            out_m[line] = {"over": round(p_o, 4), "under": round(1.0 - p_o, 4)}
        return out_m

    ou_legs = _blend_ou(td["total_legs_ou"], mc["total_legs_ou"])
    ou_180s = _blend_ou(td["total_180s_ou"], mc["total_180s_ou"])
    home_180s_ou = _blend_ou(td["home_180s_ou"], mc["home_180s_ou"])
    away_180s_ou = _blend_ou(td["away_180s_ou"], mc["away_180s_ou"])
    high_out_ou = _blend_ou(td["high_out_ou"], mc["high_out_ou"])
    home_ho_ou = _blend_ou(td["home_high_out_ou"], mc["home_high_out_ou"])
    away_ho_ou = _blend_ou(td["away_high_out_ou"], mc["away_high_out_ou"])
    exp_co_100 = td_weight * td["expected_co_100_plus"] + mc_weight * mc["expected_co_100_plus"]
    co_100_ou = _blend_ou(td["co_100_plus_ou"], mc["co_100_plus_ou"])
    home_co_100_ou = _blend_ou(td["home_co_100_plus_ou"], mc["home_co_100_plus_ou"])
    away_co_100_ou = _blend_ou(td["away_co_100_plus_ou"], mc["away_co_100_plus_ou"])

    handicaps: dict[str, float] = {}
    for line, p_cov in td["handicaps"].items():
        mc_cov = mc["handicaps"].get(line, p_cov)
        handicaps[line] = round(td_weight * p_cov + mc_weight * mc_cov, 4)

    mh = td_weight * td["most_180s"]["home"] + mc_weight * mc["most_180s"]["home"]
    md = td_weight * td["most_180s"]["draw"] + mc_weight * mc["most_180s"]["draw"]
    ma = max(0.0, 1.0 - mh - md)
    most_180s = {
        "home": round(mh, 4),
        "draw": round(md, 4),
        "away": round(ma, 4),
        "home_dnb": round(mh / max(1e-9, mh + ma), 4),
        "away_dnb": round(ma / max(1e-9, mh + ma), 4),
    }

    # Agreement check (like MLB consensus STRONG / LEAN / DISCORDANT)
    fav_td = "home" if td["p_home_win"] >= 0.5 else "away"
    fav_mc = "home" if mc["p_home_win"] >= 0.5 else "away"
    gap = abs(td["p_home_win"] - mc["p_home_win"])
    if fav_td != fav_mc:
        alignment = "DISCORDANT"
    elif max(p_home, p_away) >= 0.65 and gap <= 0.05:
        alignment = "STRONG"
    elif max(p_home, p_away) >= 0.57:
        alignment = "LEAN"
    else:
        alignment = "TOSSUP"

    return {
        "home": home.name,
        "away": away.name,
        "round_code": round_code,
        "format_type": format_type,
        "race_to": r_to,
        "consensus": {
            "p_home_win": round(p_home, 5),
            "p_away_win": round(p_away, 5),
            "fair_odds_home": round(1.0 / max(p_home, 1e-4), 3),
            "fair_odds_away": round(1.0 / max(p_away, 1e-4), 3),
            "pick": home.name if p_home >= 0.5 else away.name,
            "alignment": alignment,
            "model_gap": round(gap, 4),
            "expected_units": round(exp_units, 3),
            "expected_legs": round(exp_legs, 3),
            "total_units_ou": ou_legs,
            "total_legs_ou": ou_legs,
            "handicaps": handicaps,
            "expected_180s": round(exp_180s, 3),
            "expected_180s_home": round(exp_180s_h, 3),
            "expected_180s_away": round(exp_180s_a, 3),
            "total_180s_ou": ou_180s,
            "home_180s_ou": home_180s_ou,
            "away_180s_ou": away_180s_ou,
            "most_180s": most_180s,
            "expected_high_out": _estimate_expected_high_out(high_out_ou),
            "high_out_ou": high_out_ou,
            "home_high_out_ou": home_ho_ou,
            "away_high_out_ou": away_ho_ou,
            "expected_co_100_plus": round(exp_co_100, 3),
            "co_100_plus_ou": co_100_ou,
            "home_co_100_plus_ou": home_co_100_ou,
            "away_co_100_plus_ou": away_co_100_ou,
            "p_home_hold": round(td_weight * td["p_home_hold"] + mc_weight * mc["p_home_hold"], 4),
            "p_away_hold": round(td_weight * td["p_away_hold"] + mc_weight * mc["p_away_hold"], 4),
        },
        "top_down": td,
        "monte_carlo": mc,
    }
