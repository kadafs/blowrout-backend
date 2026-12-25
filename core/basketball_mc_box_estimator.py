"""
core/basketball_mc_box_estimator.py
===================================
Independent Zero-Lookahead Boxscore & B-Index Estimator for Student-t Monte Carlo.

Deliberately avoids both upstream ADV/SRS totals/spreads and bookmaker odds lines
so MC simulations provide a genuinely independent probabilistic view of matchups.

Methodology (strictly < target game date):
  1. Loads current-season finished game logs & boxscores from data/historical/*.json
     (supports API-Basketball uppercase stats and NCAA D1/D2 lowercase stats).
  2. Solves opponent-adjusted offensive/defensive points-per-game ratings AND
     (when >= 4 boxscore games exist per team) opponent-adjusted offensive/defensive
     efficiency per 100 possessions + possession pace, with recency weighting.
  3. Extracts zero-lookahead B-Index variance drivers from each team's recent games:
       - TOV%  -> Margin variance multiplier (higher TOV% -> wider margin swings)
       - Pace relative to league average -> Margin variance multiplier
       - Game-total Vol (SD of recent game totals) -> Total variance multiplier
  4. Falls back cleanly to upstream ADV/SRS xPts whenever historical coverage
     for a league or team is below threshold (< 8 league games or < 4 team games).
"""

from __future__ import annotations

import bisect
import glob
import json
import os
import re
from typing import Any

import numpy as np

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HIST_DIR = os.path.join(BASE_DIR, "data", "historical")

_SEGMENT_K_MAR: dict[str, float] = {
    "NCAA_MEN": 0.65,
    "WOMEN": 2.0,
    "FIBA_CORE": 2.5,
    "ASIA": 4.0,
    "NBA_MEN": 6.5,
    "NBA_GLEAGUE": 9.0,
    "OTHER": 2.5,
}

# Empirically validated post-solve margin calibration so slope ~= 1.00 inside each segment
_SEGMENT_SPR_SCALE: dict[str, float] = {
    "NCAA_MEN": 1.12,
    "WOMEN": 1.00,
    "FIBA_CORE": 0.96,
    "ASIA": 0.85,
    "NBA_MEN": 0.80,
    "NBA_GLEAGUE": 0.65,
    "OTHER": 0.96,
}

_HIST_CACHE: dict[str, tuple[list[str], list[dict[str, Any]]]] = {}
_LEAGUE_SOLVE_CACHE: dict[tuple[str, str, str], dict[str, Any] | None] = {}


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).strip()


def _hist_path_for_league(league_id: int) -> str:
    if league_id == 116 or (11600 <= league_id <= 11699):
        return os.path.join(HIST_DIR, "ncaa_d1_116.json")
    if league_id == 423 or (42300 <= league_id <= 42399):
        return os.path.join(HIST_DIR, "ncaa_d1_423.json")
    if league_id == 9116 or (911600 <= league_id <= 911699):
        return os.path.join(HIST_DIR, "ncaa_d2_9116.json")
    if league_id == 9423 or (942300 <= league_id <= 942399):
        return os.path.join(HIST_DIR, "ncaa_d2_9423.json")
    return os.path.join(HIST_DIR, f"api_basketball_{league_id}.json")


def _season_start_for_date(date_str: str) -> str:
    try:
        y = int(date_str[:4])
        m = int(date_str[5:7])
        sy = y if m >= 8 else y - 1
        return f"{sy}-08-01"
    except Exception:
        return "2026-08-01"


def _load_sorted_hist(hist_path: str) -> tuple[list[str], list[dict[str, Any]]]:
    if hist_path in _HIST_CACHE:
        return _HIST_CACHE[hist_path]
    if not os.path.exists(hist_path):
        _HIST_CACHE[hist_path] = ([], [])
        return _HIST_CACHE[hist_path]
    try:
        with open(hist_path, "r", encoding="utf-8") as fp:
            raw = json.load(fp)
        games = raw if isinstance(raw, list) else raw.get("games", [])
        clean = [
            g for g in games
            if isinstance(g, dict)
            and g.get("home_score") is not None
            and g.get("away_score") is not None
            and str(g.get("date") or "")[:10] >= "2025-08-01"
        ]
        clean.sort(key=lambda g: str(g.get("date") or "")[:10])
        dates = [str(g.get("date") or "")[:10] for g in clean]
        _HIST_CACHE[hist_path] = (dates, clean)
    except Exception:
        _HIST_CACHE[hist_path] = ([], [])
    return _HIST_CACHE[hist_path]


def _extract_box_metrics(own: Any, opp: Any) -> dict[str, float | None] | None:
    if not isinstance(own, dict) or not isinstance(opp, dict):
        return None
    fga = own.get("FGA") if own.get("FGA") is not None else own.get("fga")
    fgm = own.get("FGM") if own.get("FGM") is not None else own.get("fgm")
    if fga is None or fgm is None:
        return None
    try:
        fga_f = float(fga)
        fgm_f = float(fgm)
    except (TypeError, ValueError):
        return None
    if fga_f <= 0:
        return None

    def _f(d: dict, k_up: str, k_lo: str) -> float | None:
        v = d.get(k_up) if d.get(k_up) is not None else d.get(k_lo)
        if v is None:
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    fta_f = _f(own, "FTA", "fta") or 0.0
    tpm_f = _f(own, "3PM", "3pm") or 0.0
    tpa_f = _f(own, "3PA", "3pa") or 0.0
    orb_f = _f(own, "ORB", "orb") or 0.0
    tov_f = _f(own, "TOV", "tov")

    ofga_f = _f(opp, "FGA", "fga")
    ofta_f = _f(opp, "FTA", "fta") or 0.0
    oorb_f = _f(opp, "ORB", "orb") or 0.0
    otov_f = _f(opp, "TOV", "tov")

    poss: float | None = None
    if ofga_f and ofga_f > 0 and tov_f is not None and otov_f is not None:
        p = 0.5 * ((fga_f + 0.44 * fta_f - orb_f + tov_f) + (ofga_f + 0.44 * ofta_f - oorb_f + otov_f))
        if 35.0 <= p <= 130.0:
            poss = p

    tov_den = fga_f + 0.44 * fta_f + (tov_f or 0.0)
    tov_pct = (tov_f / tov_den * 100.0) if (tov_f is not None and tov_den > 0) else None
    efg_pct = (fgm_f + 0.5 * tpm_f) / fga_f * 100.0
    tp_rate = (tpa_f / fga_f * 100.0) if fga_f > 0 else None
    return {
        "poss": poss,
        "tov_pct": tov_pct,
        "efg_pct": efg_pct,
        "tp_rate": tp_rate,
    }


def _solve_league_snapshot(hist_path: str, date_str: str, segment: str) -> dict[str, Any] | None:
    cache_key = (hist_path, date_str, segment)
    if cache_key in _LEAGUE_SOLVE_CACHE:
        return _LEAGUE_SOLVE_CACHE[cache_key]

    dates, games = _load_sorted_hist(hist_path)
    season_start = _season_start_for_date(date_str)
    lo = bisect.bisect_left(dates, season_start)
    hi = bisect.bisect_left(dates, date_str)
    pre = games[lo:hi]
    if len(pre) < 8:
        _LEAGUE_SOLVE_CACHE[cache_key] = None
        return None

    team_idx: dict[str, int] = {}
    team_recs: list[list[tuple]] = []
    tot_all: list[float] = []
    diff_all: list[float] = []
    poss_all: list[float] = []

    def _tid(name: str) -> int:
        if name not in team_idx:
            team_idx[name] = len(team_recs)
            team_recs.append([])
        return team_idx[name]

    for g in pre:
        hn = _norm(g.get("home_team") or g.get("home") or "")
        an = _norm(g.get("away_team") or g.get("away") or "")
        if not hn or not an:
            continue
        hs = float(g["home_score"])
        as_ = float(g["away_score"])
        st = g.get("stats") or {}
        bh = _extract_box_metrics(st.get("home"), st.get("away"))
        ba = _extract_box_metrics(st.get("away"), st.get("home"))
        if bh and bh["poss"]:
            poss_all.append(bh["poss"])
        elif ba and ba["poss"]:
            poss_all.append(ba["poss"])
        tot_all.append(hs + as_)
        diff_all.append(hs - as_)

        hi_id = _tid(hn)
        ai_id = _tid(an)
        team_recs[hi_id].append((ai_id, hs, as_, True, bh))
        team_recs[ai_id].append((hi_id, as_, hs, False, ba))

    n_teams = len(team_recs)
    if n_teams < 2 or not tot_all:
        _LEAGUE_SOLVE_CACHE[cache_key] = None
        return None

    lg_hca = float(np.clip(np.mean(diff_all), -1.0, 6.0))
    lg_avg = 0.5 * float(np.mean(tot_all))
    lg_pace = float(np.mean(poss_all)) if len(poss_all) >= 10 else None
    lg_eff = (lg_avg / lg_pace * 100.0) if lg_pace else None

    seg_k = _SEGMENT_K_MAR.get(segment, 2.5)
    n_iter = 20 if segment == "NCAA_MEN" else 10

    # Precompute recency weight slices & opponent-adjusted points vectors
    off_r = np.zeros(n_teams, dtype=np.float64)
    def_r = np.zeros(n_teams, dtype=np.float64)
    pts_sub_data = []
    for t in range(n_teams):
        sub = team_recs[t][-30:]
        m = len(sub)
        if m == 0:
            pts_sub_data.append(None)
            continue
        w = np.linspace(0.65, 1.35, m)
        w /= w.sum()
        sh = m / (m + seg_k)
        opp_ids = np.array([r[0] for r in sub], dtype=np.int32)
        hca_vec = np.array([0.5 * lg_hca if r[3] else -0.5 * lg_hca for r in sub], dtype=np.float64)
        p_vec = np.array([r[1] for r in sub], dtype=np.float64) - hca_vec - lg_avg
        o_vec = np.array([r[2] for r in sub], dtype=np.float64) + hca_vec - lg_avg
        pts_sub_data.append((w, sh, opp_ids, p_vec, o_vec))

    for _ in range(n_iter):
        new_o = np.zeros(n_teams, dtype=np.float64)
        new_d = np.zeros(n_teams, dtype=np.float64)
        for t in range(n_teams):
            item = pts_sub_data[t]
            if item is None:
                continue
            w, sh, opp_ids, p_vec, o_vec = item
            ov = np.clip(p_vec - def_r[opp_ids], -34.0, 34.0)
            dv = np.clip(o_vec - off_r[opp_ids], -34.0, 34.0)
            new_o[t] = sh * float(np.dot(ov, w))
            new_d[t] = sh * float(np.dot(dv, w))
        off_r, def_r = new_o, new_d

    # Opponent-adjusted efficiency per 100 poss & pace when boxscores exist
    eff_o = np.zeros(n_teams, dtype=np.float64)
    eff_d = np.zeros(n_teams, dtype=np.float64)
    pace_r = np.zeros(n_teams, dtype=np.float64)
    has_box_team = np.zeros(n_teams, dtype=bool)
    if lg_eff and lg_pace:
        eff_sub_data = []
        for t in range(n_teams):
            sub = [r for r in team_recs[t][-24:] if r[4] is not None and r[4]["poss"] is not None]
            m = len(sub)
            if m < 4:
                eff_sub_data.append(None)
                continue
            has_box_team[t] = True
            w = np.linspace(0.65, 1.35, m)
            w /= w.sum()
            sh = m / (m + seg_k)
            opp_ids = np.array([r[0] for r in sub], dtype=np.int32)
            poss_arr = np.array([r[4]["poss"] for r in sub], dtype=np.float64)
            p100 = poss_arr / 100.0
            hca_e = np.array([(0.5 * lg_hca if r[3] else -0.5 * lg_hca) for r in sub], dtype=np.float64) / p100
            eo_base = (np.array([r[1] for r in sub], dtype=np.float64) / p100) - hca_e - lg_eff
            ed_base = (np.array([r[2] for r in sub], dtype=np.float64) / p100) + hca_e - lg_eff
            pr_base = poss_arr - lg_pace
            eff_sub_data.append((w, sh, opp_ids, eo_base, ed_base, pr_base))

        for _ in range(n_iter):
            neo = np.zeros(n_teams, dtype=np.float64)
            ned = np.zeros(n_teams, dtype=np.float64)
            npr = np.zeros(n_teams, dtype=np.float64)
            for t in range(n_teams):
                item = eff_sub_data[t]
                if item is None:
                    continue
                w, sh, opp_ids, eo_base, ed_base, pr_base = item
                neo[t] = sh * float(np.dot(np.clip(eo_base - eff_d[opp_ids], -36.0, 36.0), w))
                ned[t] = sh * float(np.dot(np.clip(ed_base - eff_o[opp_ids], -36.0, 36.0), w))
                npr[t] = sh * float(np.dot(np.clip(pr_base - pace_r[opp_ids], -18.0, 18.0), w))
            eff_o, eff_d, pace_r = neo, ned, npr

    # Per-team recent B-Index volatility & Four Factors descriptors (last 10 games)
    team_meta: dict[str, dict[str, Any]] = {}
    for name, idx in team_idx.items():
        recs = team_recs[idx]
        n_g = len(recs)
        recent = recs[-10:]
        tots = [r[1] + r[2] for r in recent]
        tovs = [r[4]["tov_pct"] for r in recent if r[4] is not None and r[4]["tov_pct"] is not None]
        efgs = [r[4]["efg_pct"] for r in recent if r[4] is not None and r[4]["efg_pct"] is not None]
        tprs = [r[4]["tp_rate"] for r in recent if r[4] is not None and r[4]["tp_rate"] is not None]
        team_meta[name] = {
            "games": n_g,
            "off_r": float(off_r[idx]),
            "def_r": float(def_r[idx]),
            "has_box": bool(has_box_team[idx]),
            "eff_o": float(eff_o[idx]),
            "eff_d": float(eff_d[idx]),
            "pace_r": float(pace_r[idx]),
            "vol": float(np.std(tots)) if len(tots) >= 4 else None,
            "tov_pct": float(np.mean(tovs)) if tovs else None,
            "efg_pct": float(np.mean(efgs)) if efgs else None,
            "tp_rate": float(np.mean(tprs)) if len(tprs) >= 4 else None,
        }

    snap = {
        "lg_hca": lg_hca,
        "lg_avg": lg_avg,
        "lg_pace": lg_pace,
        "lg_eff": lg_eff,
        "teams": team_meta,
    }
    _LEAGUE_SOLVE_CACHE[cache_key] = snap
    return snap


def clear_estimator_cache() -> None:
    _HIST_CACHE.clear()
    _LEAGUE_SOLVE_CACHE.clear()


def estimate_mc_game_profile(
    league_id: int | str | None,
    date_str: str,
    home_team: str,
    away_team: str,
    segment: str = "OTHER",
    adv_xpts_h: float | None = None,
    adv_xpts_a: float | None = None,
    sdi_h: float | None = None,
    sdi_a: float | None = None,
) -> dict[str, Any]:
    """
    Produce strictly zero-lookahead MC mean anchors (mc_xpts_h, mc_xpts_a) and
    game-specific B-Index variance multipliers (margin_vol_mult, total_vol_mult).
    """
    dt = str(date_str or "")[:10]
    lid_int = 0
    try:
        lid_int = int(league_id or 0)
    except (TypeError, ValueError):
        lid_int = 0

    snap = _solve_league_snapshot(_hist_path_for_league(lid_int), dt, segment) if lid_int > 0 and dt else None
    hl = _norm(home_team)
    al = _norm(away_team)
    th = snap["teams"].get(hl) if snap else None
    ta = snap["teams"].get(al) if snap else None

    spr_scale = _SEGMENT_SPR_SCALE.get(segment, 1.0)
    margin_vol_mult = 1.0
    total_vol_mult = 1.0
    bindex_tov = None
    bindex_vol = None
    bindex_pace = None
    bindex_3pr = None
    bindex_sdi = None

    if snap and th and ta and th["games"] >= 4 and ta["games"] >= 4:
        lg_avg = snap["lg_avg"]
        lg_hca = snap["lg_hca"]

        ph_pts = lg_avg + th["off_r"] + ta["def_r"] + 0.5 * lg_hca
        pa_pts = lg_avg + ta["off_r"] + th["def_r"] - 0.5 * lg_hca

        if snap["lg_eff"] and snap["lg_pace"] and th["has_box"] and ta["has_box"]:
            proj_pace = max(50.0, snap["lg_pace"] + th["pace_r"] + ta["pace_r"])
            bindex_pace = round(proj_pace, 1)
            eh = snap["lg_eff"] + th["eff_o"] + ta["eff_d"] + (0.5 * lg_hca) / (proj_pace / 100.0)
            ea = snap["lg_eff"] + ta["eff_o"] + th["eff_d"] - (0.5 * lg_hca) / (proj_pace / 100.0)
            ph_eff = eh * proj_pace / 100.0
            pa_eff = ea * proj_pace / 100.0
            raw_h = 0.5 * ph_pts + 0.5 * ph_eff
            raw_a = 0.5 * pa_pts + 0.5 * pa_eff
            anchor_source = "indep_boxscore_bindex"
        else:
            raw_h, raw_a = ph_pts, pa_pts
            anchor_source = "indep_gamelog_srs"

        # Preserve predicted total while calibrating expected margin slope (~1.00 per segment)
        tot = max(80.0, raw_h + raw_a)
        spr = (raw_h - raw_a) * spr_scale
        mc_xpts_h = round(max(35.0, 0.5 * (tot + spr)), 1)
        mc_xpts_a = round(max(35.0, 0.5 * (tot - spr)), 1)

        # Zero-lookahead B-Index variance scaling:
        #   - TOV% & relative Pace widen margin variance (+15.1% & +13.8% observed)
        #   - Game-total Vol & 3P Rate (3PA/FGA) widen total variance (+6.5% & +18.5% in FIBA_CORE)
        tov_adj = 1.0
        if th["tov_pct"] is not None and ta["tov_pct"] is not None:
            bindex_tov = round(0.5 * (th["tov_pct"] + ta["tov_pct"]), 1)
            tov_adj = 1.0 + float(np.clip((bindex_tov - 15.4) / 20.0, -0.08, 0.10))

        pace_adj = 1.0
        if bindex_pace is not None and snap["lg_pace"]:
            pace_ratio = bindex_pace / float(snap["lg_pace"])
            pace_adj = 1.0 + float(np.clip((pace_ratio - 1.0) * 0.45, -0.05, 0.08))

        margin_vol_mult = float(np.clip(tov_adj * pace_adj, 0.90, 1.14))

        if th["vol"] is not None and ta["vol"] is not None:
            bindex_vol = round(0.5 * (th["vol"] + ta["vol"]), 1)
            total_vol_mult = float(np.clip(1.0 + (bindex_vol - 15.6) / 60.0, 0.92, 1.10))

        if th["tp_rate"] is not None and ta["tp_rate"] is not None:
            bindex_3pr = round(0.5 * (th["tp_rate"] + ta["tp_rate"]), 1)
            tpr_adj = 1.0 + float(np.clip((bindex_3pr - 39.0) / 110.0, -0.06, 0.08))
            total_vol_mult = float(np.clip(total_vol_mult * tpr_adj, 0.90, 1.14))
    else:
        mc_xpts_h = round(float(adv_xpts_h or 0.0), 1)
        mc_xpts_a = round(float(adv_xpts_a or 0.0), 1)
        anchor_source = "adv_srs_fallback"

    # Star Dependency Index (SDI%) modulates margin dispersion (+7.0% in FIBA_CORE)
    if sdi_h is not None and sdi_a is not None:
        bindex_sdi = round(0.5 * (float(sdi_h) + float(sdi_a)), 1)
        sdi_adj = 1.0 + float(np.clip((bindex_sdi - 45.5) / 180.0, -0.04, 0.05))
        margin_vol_mult = float(np.clip(margin_vol_mult * sdi_adj, 0.90, 1.16))

    margin_vol_mult = round(margin_vol_mult, 3)
    total_vol_mult = round(total_vol_mult, 3)

    return {
        "anchor_source": anchor_source,
        "mc_xpts_h": mc_xpts_h,
        "mc_xpts_a": mc_xpts_a,
        "mc_total": round(mc_xpts_h + mc_xpts_a, 1),
        "mc_spread": round(mc_xpts_h - mc_xpts_a, 1),
        "adv_xpts_h": round(float(adv_xpts_h), 1) if adv_xpts_h is not None else None,
        "adv_xpts_a": round(float(adv_xpts_a), 1) if adv_xpts_a is not None else None,
        "adv_spread": round(float(adv_xpts_h) - float(adv_xpts_a), 1) if (adv_xpts_h is not None and adv_xpts_a is not None) else None,
        "bindex_tov_pct": bindex_tov,
        "bindex_pace": bindex_pace,
        "bindex_vol": bindex_vol,
        "bindex_3p_rate": bindex_3pr,
        "bindex_sdi_pct": bindex_sdi,
        "margin_vol_mult": margin_vol_mult,
        "total_vol_mult": total_vol_mult,
        "hist_games_h": th["games"] if th else 0,
        "hist_games_a": ta["games"] if ta else 0,
    }


__all__ = ["estimate_mc_game_profile", "clear_estimator_cache"]
