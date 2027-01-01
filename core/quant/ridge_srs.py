"""
core/quant/ridge_srs.py
=======================
Sport-agnostic zero-lookahead opponent-adjusted Ridge rating solver.

Generalizes the iterative opponent-adjusted offense/defense + efficiency/pace
solver used in `core/basketball_mc_box_estimator.py` for reuse across team sports
(Handball, Rugby, NCAAF/NFL, Basketball, Water Polo).
"""

from __future__ import annotations

import math
import re
from typing import Any, Callable, Iterable, Mapping

import numpy as np


def default_norm_team(name: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(name or "").lower()).strip()


def _recency_weights(n: int, mode: str = "linear", half_life: float = 12.0) -> np.ndarray:
    if n <= 0:
        return np.array([], dtype=np.float64)
    if n == 1:
        return np.array([1.0], dtype=np.float64)
    if mode == "exp":
        ages = np.arange(n - 1, -1, -1, dtype=np.float64)
        hl = max(1.0, float(half_life))
        w = np.exp(-math.log(2.0) * ages / hl)
    else:
        w = np.linspace(0.65, 1.35, n, dtype=np.float64)
    s = w.sum()
    return w / s if s > 0 else np.full(n, 1.0 / n, dtype=np.float64)


def solve_ridge_ratings(
    games: Iterable[Mapping[str, Any]],
    *,
    cutoff_date: str | None = None,
    min_league_games: int = 8,
    window: int = 30,
    k_shrink: float = 2.5,
    n_iter: int = 12,
    hca_bounds: tuple[float, float] = (-1.0, 6.0),
    clip_resid: float = 34.0,
    weight_mode: str = "linear",
    half_life: float = 12.0,
    vol_window: int = 10,
    norm_fn: Callable[[Any], str] = default_norm_team,
    home_key: str = "home_team",
    away_key: str = "away_team",
    home_score_key: str = "home_score",
    away_score_key: str = "away_score",
    date_key: str = "date",
    pace_extractor: Callable[[Mapping[str, Any]], float | None] | None = None,
) -> dict[str, Any] | None:
    """
    Solve zero-lookahead opponent-adjusted offensive/defensive residuals from finished games.

    Each input game strictly before `cutoff_date` contributes home/away residuals centered around
    the league single-team scoring average and estimated home-court/field advantage (HCA).
    When `pace_extractor` yields >= 10 valid pace observations, also solves opponent-adjusted
    efficiency per 100 possessions/units and relative pace ratings.
    """
    cutoff = str(cutoff_date)[:10] if cutoff_date else None

    filtered: list[tuple[str, str, str, float, float, float | None, bool]] = []
    for g in games:
        dt = str(g.get(date_key) or "")[:10]
        if cutoff and dt and dt >= cutoff:
            continue
        hs_raw = g.get(home_score_key)
        as_raw = g.get(away_score_key)
        if hs_raw is None or as_raw is None:
            continue
        try:
            hs = float(hs_raw)
            as_ = float(as_raw)
        except (TypeError, ValueError):
            continue
        hn = norm_fn(g.get(home_key) if g.get(home_key) is not None else g.get("home"))
        an = norm_fn(g.get(away_key) if g.get(away_key) is not None else g.get("away"))
        if not hn or not an or hn == an:
            continue
        pace = pace_extractor(g) if pace_extractor else None
        neutral = bool(g.get("neutral_site", False))
        filtered.append((dt, hn, an, hs, as_, pace, neutral))

    if len(filtered) < min_league_games:
        return None

    filtered.sort(key=lambda r: r[0])

    team_idx: dict[str, int] = {}
    team_recs: list[list[tuple[int, float, float, bool, float | None, bool]]] = []
    tot_all: list[float] = []
    non_neutral_diffs: list[float] = []
    pace_all: list[float] = []

    def _tid(name: str) -> int:
        idx = team_idx.get(name)
        if idx is None:
            idx = len(team_recs)
            team_idx[name] = idx
            team_recs.append([])
        return idx

    for _, hn, an, hs, as_, pace, neutral in filtered:
        tot_all.append(hs + as_)
        if not neutral:
            non_neutral_diffs.append(hs - as_)
        if pace is not None and pace > 0:
            pace_all.append(float(pace))
        hi = _tid(hn)
        ai = _tid(an)
        team_recs[hi].append((ai, hs, as_, True, pace, neutral))
        team_recs[ai].append((hi, as_, hs, False, pace, neutral))

    n_teams = len(team_recs)
    if n_teams < 2 or not tot_all:
        return None

    raw_hca = float(np.mean(non_neutral_diffs)) if non_neutral_diffs else 0.0
    lg_hca = float(np.clip(raw_hca, hca_bounds[0], hca_bounds[1]))
    lg_avg = 0.5 * float(np.mean(tot_all))
    lg_pace = float(np.mean(pace_all)) if len(pace_all) >= 10 else None
    lg_eff = (lg_avg / lg_pace * 100.0) if (lg_pace and lg_pace > 0) else None

    off_r = np.zeros(n_teams, dtype=np.float64)
    def_r = np.zeros(n_teams, dtype=np.float64)
    pts_sub: list[tuple[np.ndarray, float, np.ndarray, np.ndarray, np.ndarray] | None] = []

    for t in range(n_teams):
        sub = team_recs[t][-max(1, int(window)):]
        m = len(sub)
        if m == 0:
            pts_sub.append(None)
            continue
        w = _recency_weights(m, mode=weight_mode, half_life=half_life)
        sh = m / (m + float(k_shrink))
        opp_ids = np.array([r[0] for r in sub], dtype=np.int32)
        hca_vec = np.array(
            [0.0 if r[5] else (0.5 * lg_hca if r[3] else -0.5 * lg_hca) for r in sub],
            dtype=np.float64,
        )
        p_vec = np.array([r[1] for r in sub], dtype=np.float64) - hca_vec - lg_avg
        o_vec = np.array([r[2] for r in sub], dtype=np.float64) + hca_vec - lg_avg
        pts_sub.append((w, sh, opp_ids, p_vec, o_vec))

    for _ in range(max(1, int(n_iter))):
        new_o = np.zeros(n_teams, dtype=np.float64)
        new_d = np.zeros(n_teams, dtype=np.float64)
        for t in range(n_teams):
            item = pts_sub[t]
            if item is None:
                continue
            w, sh, opp_ids, p_vec, o_vec = item
            ov = np.clip(p_vec - def_r[opp_ids], -clip_resid, clip_resid)
            dv = np.clip(o_vec - off_r[opp_ids], -clip_resid, clip_resid)
            new_o[t] = sh * float(np.dot(ov, w))
            new_d[t] = sh * float(np.dot(dv, w))
        off_r, def_r = new_o, new_d

    eff_o = np.zeros(n_teams, dtype=np.float64)
    eff_d = np.zeros(n_teams, dtype=np.float64)
    pace_r = np.zeros(n_teams, dtype=np.float64)
    has_pace = np.zeros(n_teams, dtype=bool)
    if lg_eff and lg_pace:
        eff_sub = []
        for t in range(n_teams):
            sub = [r for r in team_recs[t][-min(window, 24):] if r[4] is not None and r[4] > 0]
            m = len(sub)
            if m < 4:
                eff_sub.append(None)
                continue
            has_pace[t] = True
            w = _recency_weights(m, mode=weight_mode, half_life=half_life)
            sh = m / (m + float(k_shrink))
            opp_ids = np.array([r[0] for r in sub], dtype=np.int32)
            p_arr = np.array([r[4] for r in sub], dtype=np.float64)
            p100 = p_arr / 100.0
            hca_e = np.array(
                [0.0 if r[5] else ((0.5 * lg_hca if r[3] else -0.5 * lg_hca) / p100[i]) for i, r in enumerate(sub)],
                dtype=np.float64,
            )
            eo_base = (np.array([r[1] for r in sub], dtype=np.float64) / p100) - hca_e - lg_eff
            ed_base = (np.array([r[2] for r in sub], dtype=np.float64) / p100) + hca_e - lg_eff
            pr_base = p_arr - lg_pace
            eff_sub.append((w, sh, opp_ids, eo_base, ed_base, pr_base))

        for _ in range(max(1, int(n_iter))):
            neo = np.zeros(n_teams, dtype=np.float64)
            ned = np.zeros(n_teams, dtype=np.float64)
            npr = np.zeros(n_teams, dtype=np.float64)
            for t in range(n_teams):
                item = eff_sub[t]
                if item is None:
                    continue
                w, sh, opp_ids, eo_base, ed_base, pr_base = item
                neo[t] = sh * float(np.dot(np.clip(eo_base - eff_d[opp_ids], -clip_resid, clip_resid), w))
                ned[t] = sh * float(np.dot(np.clip(ed_base - eff_o[opp_ids], -clip_resid, clip_resid), w))
                npr[t] = sh * float(np.dot(np.clip(pr_base - pace_r[opp_ids], -0.35 * lg_pace, 0.35 * lg_pace), w))
            eff_o, eff_d, pace_r = neo, ned, npr

    teams: dict[str, dict[str, Any]] = {}
    for name, idx in team_idx.items():
        recs = team_recs[idx]
        recent = recs[-max(1, int(vol_window)):]
        totals = [r[1] + r[2] for r in recent]
        margins = [r[1] - r[2] for r in recent]
        teams[name] = {
            "games": len(recs),
            "off_r": round(float(off_r[idx]), 4),
            "def_r": round(float(def_r[idx]), 4),
            "net_r": round(float(off_r[idx] - def_r[idx]), 4),
            "has_pace": bool(has_pace[idx]),
            "eff_o": round(float(eff_o[idx]), 4),
            "eff_d": round(float(eff_d[idx]), 4),
            "pace_r": round(float(pace_r[idx]), 4),
            "total_sd": round(float(np.std(totals)), 3) if len(totals) >= 4 else None,
            "margin_sd": round(float(np.std(margins)), 3) if len(margins) >= 4 else None,
        }

    return {
        "n_games": len(filtered),
        "n_teams": n_teams,
        "lg_avg": round(lg_avg, 4),
        "lg_hca": round(lg_hca, 4),
        "lg_pace": round(lg_pace, 4) if lg_pace is not None else None,
        "lg_eff": round(lg_eff, 4) if lg_eff is not None else None,
        "teams": teams,
    }


def project_ridge_matchup(
    snapshot: Mapping[str, Any] | None,
    home_team: str,
    away_team: str,
    *,
    min_team_games: int = 4,
    spread_scale: float = 1.0,
    neutral_site: bool = False,
    min_team_score: float = 0.5,
    norm_fn: Callable[[Any], str] = default_norm_team,
) -> dict[str, Any] | None:
    """Project home/away expected scores from a `solve_ridge_ratings` snapshot."""
    if not snapshot:
        return None
    teams = snapshot.get("teams") or {}
    th = teams.get(norm_fn(home_team))
    ta = teams.get(norm_fn(away_team))
    if not th or not ta:
        return None
    if int(th.get("games") or 0) < min_team_games or int(ta.get("games") or 0) < min_team_games:
        return None

    lg_avg = float(snapshot["lg_avg"])
    hca = 0.0 if neutral_site else float(snapshot.get("lg_hca") or 0.0)

    ph_pts = lg_avg + float(th["off_r"]) + float(ta["def_r"]) + 0.5 * hca
    pa_pts = lg_avg + float(ta["off_r"]) + float(th["def_r"]) - 0.5 * hca

    lg_eff = snapshot.get("lg_eff")
    lg_pace = snapshot.get("lg_pace")
    proj_pace = None
    source = "ridge_points"

    if lg_eff and lg_pace and th.get("has_pace") and ta.get("has_pace"):
        proj_pace = max(10.0, float(lg_pace) + float(th["pace_r"]) + float(ta["pace_r"]))
        p100 = proj_pace / 100.0
        eh = float(lg_eff) + float(th["eff_o"]) + float(ta["eff_d"]) + (0.5 * hca) / p100
        ea = float(lg_eff) + float(ta["eff_o"]) + float(th["eff_d"]) - (0.5 * hca) / p100
        raw_h = 0.5 * ph_pts + 0.5 * (eh * p100)
        raw_a = 0.5 * pa_pts + 0.5 * (ea * p100)
        source = "ridge_eff_pace"
    else:
        raw_h, raw_a = ph_pts, pa_pts

    tot = max(2.0 * min_team_score, raw_h + raw_a)
    spr = (raw_h - raw_a) * float(spread_scale)
    x_h = max(min_team_score, 0.5 * (tot + spr))
    x_a = max(min_team_score, 0.5 * (tot - spr))

    return {
        "anchor_source": source,
        "xpts_h": round(x_h, 2),
        "xpts_a": round(x_a, 2),
        "exp_total": round(x_h + x_a, 2),
        "exp_margin": round(x_h - x_a, 2),
        "proj_pace": round(proj_pace, 2) if proj_pace is not None else None,
        "games_h": int(th["games"]),
        "games_a": int(ta["games"]),
    }
