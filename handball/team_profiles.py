"""Zero-lookahead per-league handball team profiler (HB-Index) and Ridge SRS bridge."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
import math
from typing import Any

from core.quant.ridge_srs import project_ridge_matchup, solve_ridge_ratings
from handball.fetch_handball import normalize_team_name


CUP_LEAGUES = {"EHF_CL", "EHF_EL", "EHF_CL_WOMEN"}

# Empirically measured 2023-2026 Flashscore baselines across 7,215 matches (reg = 60m).
DEFAULT_LEAGUE_BASELINES: dict[str, dict[str, float]] = {
    "BUNDESLIGA": {
        "reg_gf_per_game": 30.03,
        "home_reg_boost": 0.40,
        "h1_share": 0.490,
        "draw_rate": 0.090,
        "total_sd": 7.02,
        "margin_sd": 5.92,
        "elo_shift_scale": 0.14,
    },
    "BUNDESLIGA_2": {
        "reg_gf_per_game": 30.31,
        "home_reg_boost": 0.58,
        "h1_share": 0.491,
        "draw_rate": 0.112,
        "total_sd": 6.96,
        "margin_sd": 5.44,
        "elo_shift_scale": 0.14,
    },
    "STARLIGUE": {
        "reg_gf_per_game": 31.16,
        "home_reg_boost": 0.25,
        "h1_share": 0.497,
        "draw_rate": 0.081,
        "total_sd": 6.87,
        "margin_sd": 5.93,
        "elo_shift_scale": 0.14,
    },
    "LIGA_ASOBAL": {
        "reg_gf_per_game": 30.61,
        "home_reg_boost": 0.55,
        "h1_share": 0.494,
        "draw_rate": 0.102,
        "total_sd": 7.17,
        "margin_sd": 6.83,
        "elo_shift_scale": 0.15,
    },
    "DENMARK_HERRE": {
        "reg_gf_per_game": 30.55,
        "home_reg_boost": 0.51,
        "h1_share": 0.495,
        "draw_rate": 0.124,
        "total_sd": 6.60,
        "margin_sd": 5.53,
        "elo_shift_scale": 0.14,
    },
    "SWEDEN_HANDBOLLSLIGAN": {
        "reg_gf_per_game": 29.91,
        "home_reg_boost": 0.49,
        "h1_share": 0.494,
        "draw_rate": 0.092,
        "total_sd": 7.03,
        "margin_sd": 5.46,
        "elo_shift_scale": 0.14,
    },
    "NORWAY_REMA": {
        "reg_gf_per_game": 29.57,
        "home_reg_boost": 0.25,
        "h1_share": 0.500,
        "draw_rate": 0.060,
        "total_sd": 7.04,
        "margin_sd": 6.94,
        "elo_shift_scale": 0.15,
    },
    "HUNGARY_NBI": {
        "reg_gf_per_game": 30.07,
        "home_reg_boost": 0.75,
        "h1_share": 0.498,
        "draw_rate": 0.095,
        "total_sd": 8.41,
        "margin_sd": 8.27,
        "elo_shift_scale": 0.18,
    },
    "POLAND_SUPERLIGA": {
        "reg_gf_per_game": 29.60,
        "home_reg_boost": 0.45,
        "h1_share": 0.496,
        "draw_rate": 0.093,
        "total_sd": 7.66,
        "margin_sd": 9.07,
        "elo_shift_scale": 0.18,
    },
    "PORTUGAL_ANDEBOL": {
        "reg_gf_per_game": 29.96,
        "home_reg_boost": 0.58,
        "h1_share": 0.496,
        "draw_rate": 0.069,
        "total_sd": 7.63,
        "margin_sd": 9.32,
        "elo_shift_scale": 0.18,
    },
    "ROMANIA_LIGA": {
        "reg_gf_per_game": 29.61,
        "home_reg_boost": 0.54,
        "h1_share": 0.495,
        "draw_rate": 0.084,
        "total_sd": 7.90,
        "margin_sd": 6.24,
        "elo_shift_scale": 0.16,
    },
    "CZECH_EXTRALIGA": {
        "reg_gf_per_game": 29.41,
        "home_reg_boost": 0.96,
        "h1_share": 0.492,
        "draw_rate": 0.096,
        "total_sd": 6.47,
        "margin_sd": 6.46,
        "elo_shift_scale": 0.15,
    },
    "EHF_CL": {
        "reg_gf_per_game": 31.03,
        "home_reg_boost": 0.45,
        "h1_share": 0.499,
        "draw_rate": 0.093,
        "total_sd": 7.27,
        "margin_sd": 6.00,
        "elo_shift_scale": 0.15,
    },
    "EHF_EL": {
        "reg_gf_per_game": 30.98,
        "home_reg_boost": 0.62,
        "h1_share": 0.495,
        "draw_rate": 0.072,
        "total_sd": 6.97,
        "margin_sd": 6.83,
        "elo_shift_scale": 0.16,
    },
    "DENMARK_WOMEN": {
        "reg_gf_per_game": 29.56,
        "home_reg_boost": 0.50,
        "h1_share": 0.495,
        "draw_rate": 0.059,
        "total_sd": 7.21,
        "margin_sd": 7.38,
        "elo_shift_scale": 0.16,
    },
    "FRANCE_WOMEN": {
        "reg_gf_per_game": 28.16,
        "home_reg_boost": 0.41,
        "h1_share": 0.500,
        "draw_rate": 0.062,
        "total_sd": 7.14,
        "margin_sd": 8.62,
        "elo_shift_scale": 0.17,
    },
    "GERMANY_WOMEN": {
        "reg_gf_per_game": 29.21,
        "home_reg_boost": 0.58,
        "h1_share": 0.497,
        "draw_rate": 0.061,
        "total_sd": 7.41,
        "margin_sd": 7.33,
        "elo_shift_scale": 0.16,
    },
    "HUNGARY_WOMEN": {
        "reg_gf_per_game": 29.36,
        "home_reg_boost": 0.35,
        "h1_share": 0.497,
        "draw_rate": 0.047,
        "total_sd": 7.64,
        "margin_sd": 11.04,
        "elo_shift_scale": 0.19,
    },
    "SWEDEN_WOMEN": {
        "reg_gf_per_game": 26.65,
        "home_reg_boost": 0.43,
        "h1_share": 0.486,
        "draw_rate": 0.059,
        "total_sd": 6.45,
        "margin_sd": 7.06,
        "elo_shift_scale": 0.16,
    },
    "NORWAY_WOMEN": {
        "reg_gf_per_game": 28.49,
        "home_reg_boost": 0.98,
        "h1_share": 0.506,
        "draw_rate": 0.065,
        "total_sd": 7.51,
        "margin_sd": 7.44,
        "elo_shift_scale": 0.16,
    },
    "EHF_CL_WOMEN": {
        "reg_gf_per_game": 29.05,
        "home_reg_boost": 0.36,
        "h1_share": 0.498,
        "draw_rate": 0.058,
        "total_sd": 7.23,
        "margin_sd": 6.90,
        "elo_shift_scale": 0.16,
    },
    "_DEFAULT_MEN": {
        "reg_gf_per_game": 30.27,
        "home_reg_boost": 0.54,
        "h1_share": 0.495,
        "draw_rate": 0.082,
        "total_sd": 7.28,
        "margin_sd": 6.84,
        "elo_shift_scale": 0.15,
    },
    "_DEFAULT_WOMEN": {
        "reg_gf_per_game": 28.75,
        "home_reg_boost": 0.46,
        "h1_share": 0.496,
        "draw_rate": 0.055,
        "total_sd": 7.45,
        "margin_sd": 8.27,
        "elo_shift_scale": 0.17,
    },
}


def _days_between(d1: str, d2: str) -> float:
    try:
        dt1 = datetime.strptime(d1[:10], "%Y-%m-%d")
        dt2 = datetime.strptime(d2[:10], "%Y-%m-%d")
        return max(0.0, float((dt2 - dt1).days))
    except Exception:
        return 30.0


@dataclass
class HandballTeamAppearance:
    match_id: str
    league: str
    gender: str
    season: str
    match_date: str
    team: str
    opponent: str
    is_home: bool
    reg_gf: int
    reg_ga: int
    final_gf: int
    final_ga: int
    h1_gf: int
    h1_ga: int
    h2_gf: int
    h2_ga: int
    has_halves: bool
    outcome_type: str
    won_final: int
    won_reg: int
    drew_reg: int
    went_et: int


@dataclass
class HandballTeamProfile:
    league: str
    gender: str
    team: str
    team_name: str
    matches_played: int
    season_matches: int
    elo: float
    win_pct: float
    reg_win_pct: float
    draw_pct: float
    att_reg: float
    def_reg: float
    att_recent: float
    def_recent: float
    h1_gf: float
    h1_ga: float
    h2_gf: float
    h2_ga: float
    h1_share_off: float
    h1_share_def: float
    total_sd_team: float
    margin_sd_team: float
    days_rest: float | None
    is_b2b: bool
    is_short_rest: bool
    games_in_last_7d: int
    domestic_league: str | None = None
    hb_index: float = 1500.0


def extract_handball_appearances(
    matches: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], HandballTeamAppearance, HandballTeamAppearance]]:
    """Convert raw match dicts into chronologically ordered Home/Away appearance tuples."""
    ordered: list[tuple[dict[str, Any], HandballTeamAppearance, HandballTeamAppearance]] = []
    for m in matches:
        h = m.get("home") or {}
        a = m.get("away") or {}
        h_key = h.get("team") or normalize_team_name(h.get("team_name", ""))
        a_key = a.get("team") or normalize_team_name(a.get("team_name", ""))
        if not h_key or not a_key or not m.get("match_date"):
            continue
        h_reg = int(h.get("reg_goals", h.get("final_goals", 0)))
        a_reg = int(a.get("reg_goals", a.get("final_goals", 0)))
        h_fin = int(h.get("final_goals", h_reg))
        a_fin = int(a.get("final_goals", a_reg))
        has_halves = bool(m.get("has_halves"))
        h_h1 = int(h.get("h1_goals", round(h_reg * 0.495)))
        a_h1 = int(a.get("h1_goals", round(a_reg * 0.495)))
        h_h2 = int(h.get("h2_goals", max(0, h_reg - h_h1)))
        a_h2 = int(a.get("h2_goals", max(0, a_reg - a_h1)))
        outcome = str(m.get("outcome_type") or "REG")
        went_et = 1 if (outcome in {"ET", "PEN"} or h_reg == a_reg and h_fin != a_fin) else 0
        drew_reg = 1 if h_reg == a_reg else 0
        h_won_fin = 1 if h_fin > a_fin else 0
        a_won_fin = 1 if a_fin > h_fin else 0

        lg = str(m["league"])
        gd = str(m.get("gender") or ("WOMEN" if "WOMEN" in lg else "MEN"))
        seas = str(m.get("season") or "")
        mdate = str(m["match_date"])
        mid = str(m["match_id"])

        h_app = HandballTeamAppearance(
            match_id=mid, league=lg, gender=gd, season=seas, match_date=mdate,
            team=h_key, opponent=a_key, is_home=True,
            reg_gf=h_reg, reg_ga=a_reg, final_gf=h_fin, final_ga=a_fin,
            h1_gf=h_h1, h1_ga=a_h1, h2_gf=h_h2, h2_ga=a_h2,
            has_halves=has_halves, outcome_type=outcome,
            won_final=h_won_fin, won_reg=1 if h_reg > a_reg else 0,
            drew_reg=drew_reg, went_et=went_et,
        )
        a_app = HandballTeamAppearance(
            match_id=mid, league=lg, gender=gd, season=seas, match_date=mdate,
            team=a_key, opponent=h_key, is_home=False,
            reg_gf=a_reg, reg_ga=h_reg, final_gf=a_fin, final_ga=h_fin,
            h1_gf=a_h1, h1_ga=h_h1, h2_gf=a_h2, h2_ga=h_h2,
            has_halves=has_halves, outcome_type=outcome,
            won_final=a_won_fin, won_reg=1 if a_reg > h_reg else 0,
            drew_reg=drew_reg, went_et=went_et,
        )
        ordered.append((m, h_app, a_app))

    ordered.sort(key=lambda x: (x[0]["match_date"], x[0].get("start_time_utc", ""), x[0]["match_id"]))
    return ordered


def group_by_match_date(
    ordered: list[tuple[dict[str, Any], HandballTeamAppearance, HandballTeamAppearance]],
) -> list[tuple[str, list[tuple[dict[str, Any], HandballTeamAppearance, HandballTeamAppearance]]]]:
    batches: dict[str, list[tuple[dict[str, Any], HandballTeamAppearance, HandballTeamAppearance]]] = defaultdict(list)
    for item in ordered:
        batches[item[0]["match_date"]].append(item)
    return sorted(batches.items(), key=lambda kv: kv[0])


class ZeroLookaheadHandballProfiler:
    """Zero-lookahead per-league & cross-competition handball ratings, half splits, and Ridge SRS."""

    def __init__(
        self,
        half_life_days: float = 55.0,
        shrink_k: float = 7.0,
        elo_k: float = 20.0,
        hca_elo: float = 26.0,
        ridge_window: int = 28,
        ridge_k: float = 4.0,
        ridge_half_life: float = 14.0,
    ) -> None:
        self.half_life_days = half_life_days
        self.shrink_k = shrink_k
        self.elo_k = elo_k
        self.hca_elo = hca_elo
        self.ridge_window = ridge_window
        self.ridge_k = ridge_k
        self.ridge_half_life = ridge_half_life

        self.team_history: dict[tuple[str, str], list[HandballTeamAppearance]] = defaultdict(list)
        # Domestic/global backup index by (gender, team) for EHF Cup matches
        self.global_history: dict[tuple[str, str], list[HandballTeamAppearance]] = defaultdict(list)
        self.team_names: dict[tuple[str, str], str] = {}
        self.global_names: dict[tuple[str, str], str] = {}
        self.team_domestic_league: dict[tuple[str, str], str] = {}

        self.elo: dict[tuple[str, str], float] = defaultdict(lambda: 1500.0)
        self.global_elo: dict[tuple[str, str], float] = defaultdict(lambda: 1500.0)
        self.last_season: dict[str, str] = {}

        self.lg_totals: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        self.lg_ridge_games: dict[str, list[dict[str, Any]]] = defaultdict(list)
        # (last_game_count_in_league, last_as_of_date, snap)
        self._ridge_cache: dict[str, tuple[int, str, dict[str, Any] | None]] = {}
        self._baseline_cache: dict[str, dict[str, float]] = {}

    def _season_reset_if_needed(self, league: str, season: str) -> None:
        prev = self.last_season.get(league)
        if prev and season and season != prev:
            for (lg, tm), rating in list(self.elo.items()):
                if lg == league:
                    self.elo[(lg, tm)] = 1500.0 + 0.68 * (rating - 1500.0)
        if season:
            self.last_season[league] = season

    def league_baseline(self, league: str, gender: str = "MEN") -> dict[str, float]:
        cached_b = self._baseline_cache.get(league)
        if cached_b is not None:
            return cached_b

        fallback = "_DEFAULT_WOMEN" if (gender == "WOMEN" or "WOMEN" in league) else "_DEFAULT_MEN"
        defaults = DEFAULT_LEAGUE_BASELINES.get(league, DEFAULT_LEAGUE_BASELINES[fallback])
        t = self.lg_totals.get(league)
        if not t or t.get("games", 0) < 20:
            res = dict(defaults)
            self._baseline_cache[league] = res
            return res

        n = t["games"]
        w_real = min(1.0, n / 120.0)

        def _blend(key: str, emp: float) -> float:
            return (1.0 - w_real) * defaults[key] + w_real * emp

        tot_reg = max(1.0, t["reg_home"] + t["reg_away"])
        avg_reg_per_team = tot_reg / (2.0 * n)
        if "ewm_reg_tot" in t and n >= 25:
            ewm_per_team = 0.5 * t["ewm_reg_tot"]
            avg_reg_per_team = 0.25 * avg_reg_per_team + 0.75 * ewm_per_team
        home_boost = (t["reg_home"] - t["reg_away"]) / (2.0 * n)
        if "ewm_hb" in t and n >= 25:
            home_boost = 0.50 * home_boost + 0.50 * t["ewm_hb"]
        draw_rate = t["draws"] / n

        if t["half_games"] >= 20 and t["half_reg_sum"] > 0:
            h1_share = _blend("h1_share", t["h1_sum"] / t["half_reg_sum"])
        else:
            h1_share = defaults["h1_share"]

        if n >= 25:
            mean_t = tot_reg / n
            var_t = max(16.0, (t["tot_sq"] / n) - mean_t * mean_t)
            mean_m = (t["reg_home"] - t["reg_away"]) / n
            var_m = max(16.0, (t["marg_sq"] / n) - mean_m * mean_m)
            total_sd = _blend("total_sd", math.sqrt(var_t))
            margin_sd = _blend("margin_sd", math.sqrt(var_m))
        else:
            total_sd = defaults["total_sd"]
            margin_sd = defaults["margin_sd"]

        res = {
            "reg_gf_per_game": _blend("reg_gf_per_game", avg_reg_per_team),
            "home_reg_boost": _blend("home_reg_boost", home_boost),
            "h1_share": min(0.54, max(0.45, h1_share)),
            "draw_rate": min(0.16, max(0.03, _blend("draw_rate", draw_rate))),
            "total_sd": total_sd,
            "margin_sd": margin_sd,
            "elo_shift_scale": defaults.get("elo_shift_scale", 0.15),
        }
        self._baseline_cache[league] = res
        return res

    def ingest_day_batch(
        self,
        batch: list[tuple[dict[str, Any], HandballTeamAppearance, HandballTeamAppearance]],
    ) -> None:
        """Ingest one completed match date strictly AFTER predictions on that date."""
        for m, h_app, a_app in batch:
            lg = m["league"]
            gd = h_app.gender
            seas = m.get("season", "")
            self._season_reset_if_needed(lg, seas)

            h_key = (lg, h_app.team)
            a_key = (lg, a_app.team)
            h_gkey = (gd, h_app.team)
            a_gkey = (gd, a_app.team)

            h_name = (m.get("home") or {}).get("team_name") or h_app.team
            a_name = (m.get("away") or {}).get("team_name") or a_app.team
            self.team_names[h_key] = h_name
            self.team_names[a_key] = a_name
            self.global_names[h_gkey] = h_name
            self.global_names[a_gkey] = a_name
            if lg not in CUP_LEAGUES:
                self.team_domestic_league[h_gkey] = lg
                self.team_domestic_league[a_gkey] = lg

            # Update league-specific Elo and global-gender Elo
            margin = abs(h_app.reg_gf - a_app.reg_gf)
            mov_mult = min(1.85, 0.85 + 0.18 * math.sqrt(max(0, margin)))
            actual_h = 0.5 if h_app.drew_reg else (1.0 if h_app.won_reg else 0.0)
            k_base = self.elo_k * (0.85 if lg in CUP_LEAGUES else 1.0) * mov_mult

            r_h = self.elo[h_key]
            r_a = self.elo[a_key]
            exp_h = 1.0 / (1.0 + math.pow(10.0, (r_a - (r_h + self.hca_elo)) / 400.0))
            delta = k_base * (actual_h - exp_h)
            self.elo[h_key] = r_h + delta
            self.elo[a_key] = r_a - delta

            gr_h = self.global_elo[h_gkey]
            gr_a = self.global_elo[a_gkey]
            g_exp = 1.0 / (1.0 + math.pow(10.0, (gr_a - (gr_h + self.hca_elo)) / 400.0))
            g_delta = (0.9 * k_base) * (actual_h - g_exp)
            self.global_elo[h_gkey] = gr_h + g_delta
            self.global_elo[a_gkey] = gr_a - g_delta

            self.team_history[h_key].append(h_app)
            self.team_history[a_key].append(a_app)
            self.global_history[h_gkey].append(h_app)
            self.global_history[a_gkey].append(a_app)

            # Append lightweight record for Ridge SRS (strictly <= reg goals to avoid ET distortion)
            self.lg_ridge_games[lg].append({
                "date": h_app.match_date,
                "home_team": h_app.team,
                "away_team": a_app.team,
                "home_score": float(h_app.reg_gf),
                "away_score": float(a_app.reg_gf),
            })

            # Update league accumulators
            self._baseline_cache.pop(lg, None)
            lt = self.lg_totals[lg]
            tot_g = h_app.reg_gf + a_app.reg_gf
            marg_g = h_app.reg_gf - a_app.reg_gf
            lt["games"] += 1.0
            lt["reg_home"] += h_app.reg_gf
            lt["reg_away"] += a_app.reg_gf
            lt["ewm_reg_tot"] = float(tot_g) if "ewm_reg_tot" not in lt else (0.98 * lt["ewm_reg_tot"] + 0.02 * tot_g)
            lt["ewm_hb"] = float(0.5 * marg_g) if "ewm_hb" not in lt else (0.985 * lt["ewm_hb"] + 0.015 * 0.5 * marg_g)
            lt["draws"] += float(h_app.drew_reg)
            lt["tot_sq"] += tot_g * tot_g
            lt["marg_sq"] += marg_g * marg_g
            if h_app.has_halves:
                lt["half_games"] += 1.0
                lt["h1_sum"] += h_app.h1_gf + a_app.h1_gf
                lt["half_reg_sum"] += tot_g

    def get_ridge_snapshot(self, league: str, as_of_date: str, *, force_exact: bool = False) -> dict[str, Any] | None:
        """Compute cached Ridge SRS ratings strictly on matches with date < as_of_date."""
        all_games = self.lg_ridge_games.get(league, [])
        if len(all_games) < 18:
            return None
        # In walk-forward daily iteration all stored games have date < as_of_date unless building historical snapshot
        if all_games[-1]["date"] < as_of_date:
            pre_games = all_games
        else:
            pre_games = [g for g in all_games if g["date"] < as_of_date]
        n_pre = len(pre_games)
        if n_pre < 18:
            return None

        cached = self._ridge_cache.get(league)
        # Re-solve when forced (daily production) or once >= 5 new league games arrived since last solve
        if cached is not None and not force_exact:
            c_len, c_date, c_snap = cached
            if c_date <= as_of_date and (n_pre - c_len) < 5:
                return c_snap
        elif cached is not None and force_exact and cached[0] == n_pre and cached[1] == as_of_date:
            return cached[2]

        recent_games = pre_games[-200:]
        snap = solve_ridge_ratings(
            recent_games,
            cutoff_date=as_of_date,
            min_league_games=18,
            window=self.ridge_window,
            k_shrink=self.ridge_k,
            n_iter=12,
            hca_bounds=(-0.5, 3.8),
            clip_resid=16.0,
            weight_mode="exp",
            half_life=self.ridge_half_life,
            vol_window=10,
            norm_fn=normalize_team_name,
        )
        self._ridge_cache[league] = (n_pre, as_of_date, snap)
        return snap

    def project_ridge(
        self,
        league: str,
        home_team: str,
        away_team: str,
        as_of_date: str,
        neutral_site: bool = False,
    ) -> dict[str, Any] | None:
        """Project a matchup using Ridge SRS, falling back cleanly when sample is too thin."""
        snap = self.get_ridge_snapshot(league, as_of_date)
        if snap:
            proj = project_ridge_matchup(
                snap,
                home_team,
                away_team,
                min_team_games=4,
                spread_scale=1.0,
                neutral_site=neutral_site,
                min_team_score=16.0,
                norm_fn=normalize_team_name,
            )
            if proj:
                return proj
        return None

    def _compute_decayed_stats(
        self,
        hist: list[HandballTeamAppearance],
        as_of_date: str,
        base: dict[str, float],
        gender: str,
    ) -> dict[str, float]:
        """Compute venue-neutralized decayed scoring rates, half splits, and dispersion."""
        avg_gf = base["reg_gf_per_game"]
        home_boost = base["home_reg_boost"]
        h1_base = base["h1_share"]
        cur_season = hist[-1].season

        w_sum = 0.0
        w_gf = 0.0
        w_ga = 0.0
        w_h1f = 0.0
        w_h1a = 0.0
        w_half_w = 0.0
        w_tot_res_sq = 0.0
        w_mar_res_sq = 0.0

        for a in hist:
            age = _days_between(a.match_date, as_of_date)
            w = math.pow(0.5, age / self.half_life_days)
            if a.season != cur_season:
                w *= 0.45

            # Adjust for venue home-court boost
            lg_a = a.league
            b_a = self.league_baseline(lg_a, gender) if lg_a else base
            hb_a = b_a["home_reg_boost"]
            # Rescale domestic cross-competition scoring environment if blending EHF + domestic
            scale_a = avg_gf / max(18.0, b_a["reg_gf_per_game"])

            gf_adj = (a.reg_gf - (hb_a if a.is_home else -hb_a)) * scale_a
            ga_adj = (a.reg_ga - (-hb_a if a.is_home else hb_a)) * scale_a

            w_sum += w
            w_gf += w * max(12.0, gf_adj)
            w_ga += w * max(12.0, ga_adj)

            tot_res = (a.reg_gf + a.reg_ga) - 2.0 * b_a["reg_gf_per_game"]
            mar_res = (a.reg_gf - a.reg_ga) - (2.0 * hb_a if a.is_home else -2.0 * hb_a)
            w_tot_res_sq += w * tot_res * tot_res
            w_mar_res_sq += w * mar_res * mar_res

            if a.has_halves:
                h1_gf_adj = (a.h1_gf - 0.5 * (hb_a if a.is_home else -hb_a)) * scale_a
                h1_ga_adj = (a.h1_ga - 0.5 * (-hb_a if a.is_home else hb_a)) * scale_a
                w_h1f += w * max(5.0, h1_gf_adj)
                w_h1a += w * max(5.0, h1_ga_adj)
                w_half_w += w

        k = self.shrink_k
        att_reg = (w_gf + k * avg_gf) / (w_sum + k)
        def_reg = (w_ga + k * avg_gf) / (w_sum + k)

        l8 = hist[-8:]
        n8 = len(l8)
        att_rec = (sum(a.reg_gf for a in l8) + 5.0 * avg_gf) / (n8 + 5.0)
        def_rec = (sum(a.reg_ga for a in l8) + 5.0 * avg_gf) / (n8 + 5.0)

        h1_def_target = avg_gf * h1_base
        if w_half_w > 0:
            h1_gf = (w_h1f + k * h1_def_target) / (w_half_w + k)
            h1_ga = (w_h1a + k * h1_def_target) / (w_half_w + k)
        else:
            h1_gf = att_reg * h1_base
            h1_ga = def_reg * h1_base

        h2_gf = max(6.0, att_reg - h1_gf)
        h2_ga = max(6.0, def_reg - h1_ga)
        h1_share_off = min(0.56, max(0.43, h1_gf / max(15.0, att_reg)))
        h1_share_def = min(0.56, max(0.43, h1_ga / max(15.0, def_reg)))

        # Clamp conditional team dispersion around game-noise level (unconditional SD inflated by talent gap)
        cond_base_t = max(5.8, min(7.6, 0.92 * base["total_sd"]))
        cond_base_m = max(4.8, min(6.2, (0.68 if gender == "WOMEN" else 0.76) * base["margin_sd"]))
        total_sd_team = max(5.4, min(8.2, 0.75 * cond_base_t + 0.25 * math.sqrt((w_tot_res_sq + 8.0 * (cond_base_t ** 2)) / (w_sum + 8.0))))
        margin_sd_team = max(4.5, min(6.8, 0.80 * cond_base_m + 0.20 * math.sqrt((w_mar_res_sq + 8.0 * (cond_base_m ** 2)) / (w_sum + 8.0))))

        return {
            "att_reg": att_reg,
            "def_reg": def_reg,
            "att_rec": att_rec,
            "def_rec": def_rec,
            "h1_gf": h1_gf,
            "h1_ga": h1_ga,
            "h2_gf": h2_gf,
            "h2_ga": h2_ga,
            "h1_share_off": h1_share_off,
            "h1_share_def": h1_share_def,
            "total_sd_team": total_sd_team,
            "margin_sd_team": margin_sd_team,
        }

    def build_profile(
        self,
        league: str,
        team: str,
        as_of_date: str,
        gender: str = "MEN",
        *,
        compute_hb_index: bool = True,
    ) -> HandballTeamProfile:
        """Build a zero-lookahead team profile on as_of_date (all records strictly < as_of_date)."""
        gd = "WOMEN" if (gender == "WOMEN" or "WOMEN" in league) else "MEN"
        tkey = (league, team)
        gkey = (gd, team)
        base = self.league_baseline(league, gd)
        hist = [a for a in self.team_history.get(tkey, []) if a.match_date < as_of_date]
        tname = self.team_names.get(tkey) or self.global_names.get(gkey) or team
        dom_lg = self.team_domestic_league.get(gkey)

        # In EHF Cup ties or early season, borrow domestic history seamlessly
        ghist = [a for a in self.global_history.get(gkey, []) if a.match_date < as_of_date]
        use_hist = ghist if (league in CUP_LEAGUES and len(hist) < 6 and len(ghist) > len(hist)) else hist

        if not use_hist:
            avg_g = base["reg_gf_per_game"]
            h1_g = avg_g * base["h1_share"]
            return HandballTeamProfile(
                league=league, gender=gd, team=team, team_name=tname,
                matches_played=0, season_matches=0, elo=self.elo.get(tkey, 1500.0),
                win_pct=0.5, reg_win_pct=0.45, draw_pct=base["draw_rate"],
                att_reg=round(avg_g, 3), def_reg=round(avg_g, 3),
                att_recent=round(avg_g, 3), def_recent=round(avg_g, 3),
                h1_gf=round(h1_g, 3), h1_ga=round(h1_g, 3),
                h2_gf=round(avg_g - h1_g, 3), h2_ga=round(avg_g - h1_g, 3),
                h1_share_off=base["h1_share"], h1_share_def=base["h1_share"],
                total_sd_team=base["total_sd"], margin_sd_team=base["margin_sd"],
                days_rest=None, is_b2b=False, is_short_rest=False, games_in_last_7d=0,
                domestic_league=dom_lg, hb_index=1500.0,
            )

        stats = self._compute_decayed_stats(use_hist, as_of_date, base, gd)

        # Schedule fatigue comes from ALL matches played (league + European cups)
        sched_hist = ghist if ghist else use_hist
        days_rest = _days_between(sched_hist[-1].match_date, as_of_date)
        is_b2b = days_rest <= 1.0
        is_short_rest = days_rest <= 2.5
        games_7d = sum(1 for a in sched_hist[-6:] if 1.0 <= _days_between(a.match_date, as_of_date) <= 7.0)

        cur_season = hist[-1].season if hist else use_hist[-1].season
        season_hist = [a for a in use_hist if a.season == cur_season]
        n_s = max(1, len(season_hist))
        win_pct = sum(a.won_final for a in season_hist) / n_s
        reg_win_pct = sum(a.won_reg for a in season_hist) / n_s
        draw_pct = sum(a.drew_reg for a in season_hist) / n_s

        # Blend Elo with global Elo for cups
        if league in CUP_LEAGUES and len(hist) < 8:
            w_cup = len(hist) / 8.0
            elo_val = w_cup * self.elo.get(tkey, 1500.0) + (1.0 - w_cup) * self.global_elo.get(gkey, 1500.0)
        else:
            elo_val = self.elo.get(tkey, 1500.0)

        # HB-Index: composite rating blending Elo + opponent-adjusted net goals + Ridge SRS
        net_gpg = stats["att_reg"] - stats["def_reg"]
        ridge_margin = 0.0
        if compute_hb_index:
            ridge_snap = self.get_ridge_snapshot(league, as_of_date)
            if ridge_snap:
                nt = normalize_team_name(team)
                r_entry = (ridge_snap.get("teams") or {}).get(nt)
                if r_entry:
                    ridge_margin = float(r_entry.get("net_r", 0.0))
        hb_idx = 0.55 * elo_val + 0.45 * (1500.0 + 18.0 * (0.55 * net_gpg + 0.45 * ridge_margin))

        return HandballTeamProfile(
            league=league,
            gender=gd,
            team=team,
            team_name=tname,
            matches_played=len(use_hist),
            season_matches=len(season_hist),
            elo=round(elo_val, 1),
            win_pct=round(win_pct, 4),
            reg_win_pct=round(reg_win_pct, 4),
            draw_pct=round(draw_pct, 4),
            att_reg=round(stats["att_reg"], 3),
            def_reg=round(stats["def_reg"], 3),
            att_recent=round(stats["att_rec"], 3),
            def_recent=round(stats["def_rec"], 3),
            h1_gf=round(stats["h1_gf"], 3),
            h1_ga=round(stats["h1_ga"], 3),
            h2_gf=round(stats["h2_gf"], 3),
            h2_ga=round(stats["h2_ga"], 3),
            h1_share_off=round(stats["h1_share_off"], 4),
            h1_share_def=round(stats["h1_share_def"], 4),
            total_sd_team=round(stats["total_sd_team"], 3),
            margin_sd_team=round(stats["margin_sd_team"], 3),
            days_rest=days_rest,
            is_b2b=is_b2b,
            is_short_rest=is_short_rest,
            games_in_last_7d=games_7d,
            domestic_league=dom_lg,
            hb_index=round(hb_idx, 1),
        )
