"""
core/basketball_handicap_ev.py
==============================
Clean, Outlier-Guarded Asian Handicap +EV Scanner (Underdogs Only).

Pairs API-Basketball consensus half-point (.5) spread offers with two Student-t (df=12)
antithetic Monte Carlo distributions using the exact same league covariance matrices,
B-Index variance scaling (TOV%, Pace, 3PR, Vol, SDI%), and 1H>=18 blowout trim as
core/basketball_quarter_mc.py:
  1. Market-Anchored Student-t (centered at market_total & -market_spread)
     -> isolates pure tail/alt-line shape & B-Index variance mispricings (ALT_TAIL).
  2. Independent Option 2 MC (centered at mc_xpts_h, mc_xpts_a)
     -> flags convergent agreement (CONVERGENT) and moderate main-line value (INDEP_MOD)
        while warning when |mc_spread - (-market_spread)| >= 8.0 pts (injury/cup gap).

Only true market underdogs receiving points (settle_line > 0 on the underdog side
implied by main_spread) are emitted as playable +EV recommendations.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

from core.basketball_quarter_mc import _game_seed, _get_chols


def _simulate_margin_samples(
    xpts_h: float,
    xpts_a: float,
    segment: str,
    game_id: Any,
    home_team: str,
    away_team: str,
    margin_vol_mult: float = 1.0,
    total_vol_mult: float = 1.0,
    n_sims: int = 8000,
    df_t: float = 12.0,
    seed_salt: str = "",
) -> np.ndarray:
    """Return integer final-margin (home - away) array including OT and 1H>=18 trim."""
    prof, chol_2h, _, _ = _get_chols(segment)
    ht_share = float(prof["ht_share"])

    n_pairs = max(1, int(n_sims) // 2)
    eff_sims = n_pairs * 2
    rng = np.random.default_rng(_game_seed(f"{game_id}{seed_salt}", home_team, away_team))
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

    h1h = np.round(np.maximum(8.0, ht_share * float(xpts_h) + sim_res[:, 0]))
    h1a = np.round(np.maximum(8.0, ht_share * float(xpts_a) + sim_res[:, 1]))
    h2h = np.round(np.maximum(8.0, (1.0 - ht_share) * float(xpts_h) + sim_res[:, 2]))
    h2a = np.round(np.maximum(8.0, (1.0 - ht_share) * float(xpts_a) + sim_res[:, 3]))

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

    return (reg_h + ot_h) - (reg_a + ot_a)


def _fmt_signed(val: float) -> str:
    return f"+{val:.1f}" if val > 0 else f"{val:.1f}"


def evaluate_handicap_ev(
    odds_info: dict[str, Any] | None,
    mc_sim: dict[str, Any] | None,
    segment: str = "OTHER",
    game_id: Any = None,
    home_team: str = "",
    away_team: str = "",
    n_sims: int = 8000,
) -> dict[str, Any] | None:
    """
    Evaluate clean Asian Handicap spread offers against Market-Anchored Student-t (df=12)
    and Independent Option 2 MC distributions.
    """
    if not odds_info or not odds_info.get("has_spread_odds"):
        return None
    main_spread = odds_info.get("market_spread")
    spread_offers = odds_info.get("spread_offers") or []
    if main_spread is None or not spread_offers:
        return None

    main_spread = float(main_spread)
    inp = (mc_sim or {}).get("inputs") or {}
    m_vol = float(inp.get("margin_vol_mult", 1.0) or 1.0)
    t_vol = float(inp.get("total_vol_mult", 1.0) or 1.0)

    has_indep = bool(
        mc_sim
        and mc_sim.get("mc_xpts_h") is not None
        and mc_sim.get("mc_xpts_a") is not None
        and float(mc_sim["mc_xpts_h"]) > 10.0
        and float(mc_sim["mc_xpts_a"]) > 10.0
    )
    ind_xh = float(mc_sim["mc_xpts_h"]) if has_indep else None
    ind_xa = float(mc_sim["mc_xpts_a"]) if has_indep else None
    mc_spread = round(ind_xh - ind_xa, 1) if has_indep else None
    spread_gap = round(mc_spread - (-main_spread), 1) if mc_spread is not None else None
    consensus_warning = bool(spread_gap is not None and abs(spread_gap) >= 8.0)

    mkt_tot_raw = odds_info.get("market_total")
    if mkt_tot_raw is not None and float(mkt_tot_raw) > 40.0:
        anchor_tot = float(mkt_tot_raw)
    elif has_indep:
        anchor_tot = ind_xh + ind_xa
    else:
        anchor_tot = 160.0

    mkt_margin = -main_spread  # Home -7.5 => Home expected margin +7.5
    mkt_xh = max(20.0, 0.5 * (anchor_tot + mkt_margin))
    mkt_xa = max(20.0, 0.5 * (anchor_tot - mkt_margin))

    margin_mkt = _simulate_margin_samples(
        mkt_xh, mkt_xa, segment, game_id, home_team, away_team,
        margin_vol_mult=m_vol, total_vol_mult=t_vol, n_sims=n_sims, seed_salt="_mkt",
    )
    margin_ind = (
        _simulate_margin_samples(
            ind_xh, ind_xa, segment, game_id, home_team, away_team,
            margin_vol_mult=m_vol, total_vol_mult=t_vol, n_sims=n_sims, seed_salt="",
        )
        if has_indep
        else None
    )

    evaluated_offers: list[dict[str, Any]] = []
    playable_candidates: list[dict[str, Any]] = []
    alt_candidates: list[dict[str, Any]] = []
    main_candidates: list[dict[str, Any]] = []

    _TAG_RANK = {"CONVERGENT": 3, "ALT_TAIL": 2, "INDEP_MOD": 1, "PASS": 0}

    for off in spread_offers:
        ln = float(off["line"])
        if abs(ln - main_spread) > 6.5:
            continue
        ho = float(off["home_odd"])
        ao = float(off["away_odd"])
        book_count = int(off.get("book_count", 0))
        med_h = off.get("median_home_odd")
        med_a = off.get("median_away_odd")
        pin_h = off.get("pin_home_odd")
        pin_a = off.get("pin_away_odd")

        p_mkt_h = float(np.mean((margin_mkt + ln) > 0.0))
        p_mkt_a = 1.0 - p_mkt_h
        ev_mkt_h = (p_mkt_h * ho - 1.0) * 100.0
        ev_mkt_a = (p_mkt_a * ao - 1.0) * 100.0

        p_ind_h = float(np.mean((margin_ind + ln) > 0.0)) if margin_ind is not None else None
        p_ind_a = (1.0 - p_ind_h) if p_ind_h is not None else None
        ev_ind_h = ((p_ind_h * ho - 1.0) * 100.0) if p_ind_h is not None else None
        ev_ind_a = ((p_ind_a * ao - 1.0) * 100.0) if p_ind_a is not None else None

        is_alt = abs(ln - main_spread) >= 1.0

        offer_row = {
            "line": ln,
            "is_main": not is_alt,
            "book_count": book_count,
            "home_odd": ho,
            "home_book": off.get("home_book"),
            "home_prob_mkt": round(p_mkt_h * 100.0, 1),
            "home_ev_mkt": round(ev_mkt_h, 1),
            "home_prob_ind": round(p_ind_h * 100.0, 1) if p_ind_h is not None else None,
            "home_ev_ind": round(ev_ind_h, 1) if ev_ind_h is not None else None,
            "away_line": round(-ln, 1),
            "away_odd": ao,
            "away_book": off.get("away_book"),
            "away_prob_mkt": round(p_mkt_a * 100.0, 1),
            "away_ev_mkt": round(ev_mkt_a, 1),
            "away_prob_ind": round(p_ind_a * 100.0, 1) if p_ind_a is not None else None,
            "away_ev_ind": round(ev_ind_a, 1) if ev_ind_a is not None else None,
            "home_stale_filtered": bool(off.get("home_stale_filtered", False)),
            "away_stale_filtered": bool(off.get("away_stale_filtered", False)),
            "pin_home_odd": pin_h,
            "pin_away_odd": pin_a,
            "median_home_odd": med_h,
            "median_away_odd": med_a,
        }
        evaluated_offers.append(offer_row)

        # Evaluate only true market underdogs receiving points as potential clean +EV plays
        for side, settle_ln, odd, book, pm, em, pi, ei, med_o, pin_o, stale_f in (
            ("HOME", ln, ho, off.get("home_book"), p_mkt_h, ev_mkt_h, p_ind_h, ev_ind_h, med_h, pin_h, off.get("home_stale_filtered", False)),
            ("AWAY", round(-ln, 1), ao, off.get("away_book"), p_mkt_a, ev_mkt_a, p_ind_a, ev_ind_a, med_a, pin_a, off.get("away_stale_filtered", False)),
        ):
            is_match_underdog = (side == "HOME" and main_spread > 0.0) or (side == "AWAY" and main_spread < 0.0)
            if not is_match_underdog or settle_ln <= 0.0:
                continue
            if book_count < 3:
                continue
            if not (1.55 <= odd <= 2.40):
                continue
            ref_o = pin_o if pin_o is not None else med_o
            if ref_o is not None and odd > float(ref_o) * 1.10:
                continue
            if med_o is not None and odd > float(med_o) * 1.12:
                continue

            tag = "PASS"
            score_ev = em
            if ei is not None and em >= 4.0 and ei >= 4.0:
                tag = "CONVERGENT"
                score_ev = em
            elif is_alt and em >= 5.0 and (ei is None or ei >= 0.0):
                tag = "ALT_TAIL"
                score_ev = em
            elif (not is_alt) and (ei is not None) and (3.0 <= ei < 18.0) and (not consensus_warning):
                tag = "INDEP_MOD"
                score_ev = ei

            if tag == "PASS":
                continue

            team = home_team if side == "HOME" else away_team
            cand = {
                "side": side,
                "team": team,
                "label": f"{team} {_fmt_signed(settle_ln)}",
                "home_ref_line": ln,
                "settle_line": settle_ln,
                "is_alt": is_alt,
                "odd": round(odd, 2),
                "book": book,
                "book_count": book_count,
                "ref_odd": round(float(ref_o), 2) if ref_o is not None else None,
                "pin_odd": round(float(pin_o), 2) if pin_o is not None else None,
                "median_odd": round(float(med_o), 2) if med_o is not None else None,
                "stale_filtered_alt": bool(stale_f),
                "prob_mkt_pct": round(pm * 100.0, 1),
                "ev_mkt_pct": round(em, 1),
                "prob_ind_pct": round(pi * 100.0, 1) if pi is not None else None,
                "ev_ind_pct": round(ei, 1) if ei is not None else None,
                "ev_pct": round(score_ev, 1),
                "tag": tag,
            }
            playable_candidates.append(cand)
            if is_alt and em >= 5.0:
                alt_candidates.append(cand)
            if not is_alt:
                main_candidates.append(cand)

    playable_candidates.sort(key=lambda c: (_TAG_RANK.get(c["tag"], 0), c["ev_pct"]), reverse=True)
    alt_candidates.sort(key=lambda c: c["ev_mkt_pct"], reverse=True)
    main_candidates.sort(key=lambda c: (c["ev_ind_pct"] if c["ev_ind_pct"] is not None else -999), reverse=True)

    best_play = playable_candidates[0] if playable_candidates else None
    if best_play is None:
        # Provide transparent PASS summary on main line closest to 0 difference
        main_row = min(evaluated_offers, key=lambda r: abs(r["line"] - main_spread)) if evaluated_offers else None
        if main_row:
            best_play = {
                "side": None,
                "team": None,
                "label": "PASS",
                "home_ref_line": main_row["line"],
                "settle_line": None,
                "is_alt": False,
                "odd": None,
                "book": None,
                "book_count": main_row["book_count"],
                "prob_mkt_pct": None,
                "ev_mkt_pct": None,
                "prob_ind_pct": None,
                "ev_ind_pct": None,
                "ev_pct": None,
                "tag": "PASS",
            }

    return {
        "main_spread": main_spread,
        "spread_bookmaker": odds_info.get("spread_bookmaker"),
        "main_home_odd": odds_info.get("odds_spread_home"),
        "main_away_odd": odds_info.get("odds_spread_away"),
        "mc_spread": mc_spread,
        "spread_gap": spread_gap,
        "ml_home": odds_info.get("market_ml_home"),
        "ml_away": odds_info.get("market_ml_away"),
        "ml_bookmaker": odds_info.get("ml_bookmaker"),
        "consensus_warning": consensus_warning,
        "best_play": best_play,
        "alt_best": alt_candidates[0] if alt_candidates else None,
        "main_best": main_candidates[0] if main_candidates else None,
        "offers": evaluated_offers[:15],
    }
