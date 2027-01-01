"""Zero-lookahead per-league Volleyball team profiler (VB-Index) and normalized-set Ridge SRS."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
import math
from typing import Any

from core.quant.ridge_srs import project_ridge_matchup, solve_ridge_ratings
from volleyball.fetch_volleyball import normalize_team_name


CUP_LEAGUES = {"CEV_CL", "CEV_CUP", "CEV_CL_W", "CEV_CUP_W"}

# Empirically measured 2023-2027 Flashscore baselines across 9,059 Bo5 matches.
DEFAULT_LEAGUE_BASELINES: dict[str, dict[str, float]] = {
    "ITALY_SUPERLEGA": {"home_win_rate": 0.593, "home_set_pct": 0.556, "home_pt_pct": 0.5070, "avg_pts": 171.2, "avg_sets": 3.82, "p_3sets": 0.41, "p_5sets": 0.23, "pts_per_25set": 45.95, "pts_per_15set": 28.00},
    "POLAND_PLUSLIGA": {"home_win_rate": 0.547, "home_set_pct": 0.521, "home_pt_pct": 0.5038, "avg_pts": 173.4, "avg_sets": 3.88, "p_3sets": 0.37, "p_5sets": 0.25, "pts_per_25set": 45.85, "pts_per_15set": 28.00},
    "TURKEY_EFELER": {"home_win_rate": 0.556, "home_set_pct": 0.544, "home_pt_pct": 0.5064, "avg_pts": 168.7, "avg_sets": 3.79, "p_3sets": 0.44, "p_5sets": 0.23, "pts_per_25set": 45.65, "pts_per_15set": 28.00},
    "BRAZIL_SUPERLIGA": {"home_win_rate": 0.549, "home_set_pct": 0.536, "home_pt_pct": 0.5040, "avg_pts": 171.0, "avg_sets": 3.79, "p_3sets": 0.44, "p_5sets": 0.23, "pts_per_25set": 46.20, "pts_per_15set": 28.00},
    "FRANCE_LIGUE_A": {"home_win_rate": 0.576, "home_set_pct": 0.552, "home_pt_pct": 0.5062, "avg_pts": 173.5, "avg_sets": 3.85, "p_3sets": 0.39, "p_5sets": 0.24, "pts_per_25set": 46.20, "pts_per_15set": 28.00},
    "GERMANY_BUNDESLIGA": {"home_win_rate": 0.567, "home_set_pct": 0.552, "home_pt_pct": 0.5083, "avg_pts": 163.6, "avg_sets": 3.68, "p_3sets": 0.51, "p_5sets": 0.19, "pts_per_25set": 45.50, "pts_per_15set": 27.90},
    "JAPAN_SV": {"home_win_rate": 0.546, "home_set_pct": 0.547, "home_pt_pct": 0.5064, "avg_pts": 169.2, "avg_sets": 3.75, "p_3sets": 0.48, "p_5sets": 0.23, "pts_per_25set": 46.30, "pts_per_15set": 28.00},
    "SOUTH_KOREA_V": {"home_win_rate": 0.504, "home_set_pct": 0.506, "home_pt_pct": 0.5019, "avg_pts": 175.9, "avg_sets": 3.88, "p_3sets": 0.37, "p_5sets": 0.25, "pts_per_25set": 46.45, "pts_per_15set": 28.10},
    "ITALY_A2": {"home_win_rate": 0.588, "home_set_pct": 0.557, "home_pt_pct": 0.5092, "avg_pts": 175.0, "avg_sets": 3.90, "p_3sets": 0.38, "p_5sets": 0.29, "pts_per_25set": 46.15, "pts_per_15set": 28.10},
    "GREECE_A1": {"home_win_rate": 0.597, "home_set_pct": 0.569, "home_pt_pct": 0.5080, "avg_pts": 170.3, "avg_sets": 3.82, "p_3sets": 0.43, "p_5sets": 0.25, "pts_per_25set": 45.75, "pts_per_15set": 28.00},
    "SPAIN_SUPERLIGA": {"home_win_rate": 0.598, "home_set_pct": 0.563, "home_pt_pct": 0.5095, "avg_pts": 169.9, "avg_sets": 3.80, "p_3sets": 0.42, "p_5sets": 0.22, "pts_per_25set": 45.70, "pts_per_15set": 27.95},
    "CEV_CL": {"home_win_rate": 0.599, "home_set_pct": 0.572, "home_pt_pct": 0.5095, "avg_pts": 168.9, "avg_sets": 3.77, "p_3sets": 0.47, "p_5sets": 0.24, "pts_per_25set": 45.90, "pts_per_15set": 28.00},
    "CEV_CUP": {"home_win_rate": 0.567, "home_set_pct": 0.545, "home_pt_pct": 0.5094, "avg_pts": 168.2, "avg_sets": 3.79, "p_3sets": 0.42, "p_5sets": 0.21, "pts_per_25set": 45.45, "pts_per_15set": 27.90},
    "ITALY_A1_W": {"home_win_rate": 0.531, "home_set_pct": 0.529, "home_pt_pct": 0.5056, "avg_pts": 166.7, "avg_sets": 3.79, "p_3sets": 0.44, "p_5sets": 0.23, "pts_per_25set": 45.05, "pts_per_15set": 27.00},
    "ITALY_A2_W": {"home_win_rate": 0.568, "home_set_pct": 0.548, "home_pt_pct": 0.5086, "avg_pts": 170.8, "avg_sets": 3.90, "p_3sets": 0.36, "p_5sets": 0.26, "pts_per_25set": 44.95, "pts_per_15set": 27.00},
    "POLAND_TAURON_W": {"home_win_rate": 0.529, "home_set_pct": 0.515, "home_pt_pct": 0.5024, "avg_pts": 166.0, "avg_sets": 3.81, "p_3sets": 0.42, "p_5sets": 0.23, "pts_per_25set": 44.75, "pts_per_15set": 26.95},
    "TURKEY_SULTANLAR_W": {"home_win_rate": 0.534, "home_set_pct": 0.526, "home_pt_pct": 0.5049, "avg_pts": 163.3, "avg_sets": 3.74, "p_3sets": 0.47, "p_5sets": 0.21, "pts_per_25set": 44.70, "pts_per_15set": 26.90},
    "BRAZIL_SUPERLIGA_W": {"home_win_rate": 0.515, "home_set_pct": 0.520, "home_pt_pct": 0.5030, "avg_pts": 163.2, "avg_sets": 3.69, "p_3sets": 0.50, "p_5sets": 0.19, "pts_per_25set": 45.20, "pts_per_15set": 27.00},
    "FRANCE_LIGUE_A_W": {"home_win_rate": 0.566, "home_set_pct": 0.540, "home_pt_pct": 0.5080, "avg_pts": 165.9, "avg_sets": 3.80, "p_3sets": 0.41, "p_5sets": 0.21, "pts_per_25set": 44.75, "pts_per_15set": 26.95},
    "GERMANY_BUNDESLIGA_W": {"home_win_rate": 0.544, "home_set_pct": 0.532, "home_pt_pct": 0.5042, "avg_pts": 159.0, "avg_sets": 3.67, "p_3sets": 0.52, "p_5sets": 0.19, "pts_per_25set": 44.30, "pts_per_15set": 26.80},
    "JAPAN_SV_W": {"home_win_rate": 0.508, "home_set_pct": 0.514, "home_pt_pct": 0.5020, "avg_pts": 169.2, "avg_sets": 3.85, "p_3sets": 0.40, "p_5sets": 0.24, "pts_per_25set": 45.10, "pts_per_15set": 27.00},
    "SOUTH_KOREA_W": {"home_win_rate": 0.558, "home_set_pct": 0.537, "home_pt_pct": 0.5045, "avg_pts": 169.8, "avg_sets": 3.85, "p_3sets": 0.39, "p_5sets": 0.24, "pts_per_25set": 45.25, "pts_per_15set": 27.10},
    "GREECE_A1_W": {"home_win_rate": 0.522, "home_set_pct": 0.513, "home_pt_pct": 0.5049, "avg_pts": 162.4, "avg_sets": 3.73, "p_3sets": 0.47, "p_5sets": 0.20, "pts_per_25set": 44.60, "pts_per_15set": 26.90},
    "SPAIN_SUPERLIGA_W": {"home_win_rate": 0.601, "home_set_pct": 0.568, "home_pt_pct": 0.5089, "avg_pts": 166.7, "avg_sets": 3.80, "p_3sets": 0.42, "p_5sets": 0.22, "pts_per_25set": 44.95, "pts_per_15set": 27.00},
    "USA_LOVB_W": {"home_win_rate": 0.531, "home_set_pct": 0.523, "home_pt_pct": 0.5037, "avg_pts": 175.8, "avg_sets": 4.00, "p_3sets": 0.32, "p_5sets": 0.32, "pts_per_25set": 45.45, "pts_per_15set": 27.20},
    "USA_PVF_W": {"home_win_rate": 0.507, "home_set_pct": 0.504, "home_pt_pct": 0.5024, "avg_pts": 174.7, "avg_sets": 3.94, "p_3sets": 0.32, "p_5sets": 0.26, "pts_per_25set": 45.55, "pts_per_15set": 27.20},
    "CEV_CL_W": {"home_win_rate": 0.590, "home_set_pct": 0.560, "home_pt_pct": 0.5128, "avg_pts": 155.4, "avg_sets": 3.56, "p_3sets": 0.59, "p_5sets": 0.16, "pts_per_25set": 44.50, "pts_per_15set": 26.85},
    "CEV_CUP_W": {"home_win_rate": 0.556, "home_set_pct": 0.536, "home_pt_pct": 0.5090, "avg_pts": 159.1, "avg_sets": 3.65, "p_3sets": 0.51, "p_5sets": 0.16, "pts_per_25set": 44.45, "pts_per_15set": 26.85},
    "_DEFAULT_MEN": {"home_win_rate": 0.566, "home_set_pct": 0.543, "home_pt_pct": 0.5065, "avg_pts": 170.78, "avg_sets": 3.81, "p_3sets": 0.425, "p_5sets": 0.234, "pts_per_25set": 45.94, "pts_per_15set": 28.00},
    "_DEFAULT_WOMEN": {"home_win_rate": 0.543, "home_set_pct": 0.531, "home_pt_pct": 0.5054, "avg_pts": 165.58, "avg_sets": 3.78, "p_3sets": 0.439, "p_5sets": 0.218, "pts_per_25set": 44.85, "pts_per_15set": 26.96},
}


def _days_between(d1: str, d2: str) -> float:
    try:
        dt1 = datetime.strptime(d1[:10], "%Y-%m-%d")
        dt2 = datetime.strptime(d2[:10], "%Y-%m-%d")
        return max(0.0, float((dt2 - dt1).days))
    except Exception:
        return 30.0


@dataclass
class VolleyballTeamAppearance:
    match_id: str
    league: str
    gender: str
    season: str
    match_date: str
    team: str
    opponent: str
    is_home: bool
    sets_won: int
    sets_lost: int
    pts_for: int
    pts_against: int
    eff_sets: float
    pts_for_per_set: float
    pts_against_per_set: float
    s1_won: int
    s1_diff: int
    s1_tot: int
    won_match: int
    n_deuce_sets: int
    went_5_sets: int


@dataclass
class VolleyballTeamProfile:
    league: str
    gender: str
    team: str
    team_name: str
    matches_played: int
    season_matches: int
    elo: float
    win_pct: float
    set_win_pct: float
    set_win_pct_recent: float
    pt_share: float
    pt_share_recent: float
    pt_diff_per_set: float
    pt_diff_recent: float
    pts_per_set_env: float
    s1_win_pct: float
    deuce_rate: float
    sweep_30_rate: float
    days_rest: float | None
    is_b2b: bool
    games_in_last_7d: int
    domestic_league: str | None = None
    vb_index: float = 1500.0


def extract_volleyball_appearances(
    matches: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], VolleyballTeamAppearance, VolleyballTeamAppearance]]:
    ordered: list[tuple[dict[str, Any], VolleyballTeamAppearance, VolleyballTeamAppearance]] = []
    for m in matches:
        h = m.get("home") or {}
        a = m.get("away") or {}
        h_key = h.get("team") or normalize_team_name(h.get("team_name", ""))
        a_key = a.get("team") or normalize_team_name(a.get("team_name", ""))
        if not h_key or not a_key or not m.get("match_date"):
            continue
        sets = m.get("sets") or []
        hs = int(h.get("sets_won", 0))
        as_ = int(a.get("sets_won", 0))
        hp = int(h.get("points_for", 0))
        ap = int(a.get("points_for", 0))
        n_sets = hs + as_
        if max(hs, as_) != 3 or n_sets < 3 or hp <= 0 or ap <= 0:
            continue

        # Normalize 5th set (28 pts / 46 pts ~ 0.61) to equivalent standard 25-pt set units
        lg = str(m["league"])
        gd = str(m.get("gender") or ("WOMEN" if (lg.endswith("_W") or "WOMEN" in lg) else "MEN"))
        s5_weight = 0.601 if gd == "WOMEN" else 0.610
        eff_sets = 4.0 + s5_weight if n_sets == 5 else float(n_sets)

        s1_h = int(m.get("s1_home") or (sets[0][0] if sets else 25))
        s1_a = int(m.get("s1_away") or (sets[0][1] if sets else 20))
        n_deuce = sum(
            1 for idx, (sh, sa) in enumerate(sets)
            if (max(sh, sa) > 15 if idx == 4 else max(sh, sa) > 25)
        )

        seas = str(m.get("season") or "")
        mdate = str(m["match_date"])
        mid = str(m["match_id"])

        h_app = VolleyballTeamAppearance(
            match_id=mid, league=lg, gender=gd, season=seas, match_date=mdate,
            team=h_key, opponent=a_key, is_home=True,
            sets_won=hs, sets_lost=as_, pts_for=hp, pts_against=ap,
            eff_sets=eff_sets,
            pts_for_per_set=hp / eff_sets,
            pts_against_per_set=ap / eff_sets,
            s1_won=1 if s1_h > s1_a else 0,
            s1_diff=s1_h - s1_a,
            s1_tot=s1_h + s1_a,
            won_match=1 if hs == 3 else 0,
            n_deuce_sets=n_deuce,
            went_5_sets=1 if n_sets == 5 else 0,
        )
        a_app = VolleyballTeamAppearance(
            match_id=mid, league=lg, gender=gd, season=seas, match_date=mdate,
            team=a_key, opponent=h_key, is_home=False,
            sets_won=as_, sets_lost=hs, pts_for=ap, pts_against=hp,
            eff_sets=eff_sets,
            pts_for_per_set=ap / eff_sets,
            pts_against_per_set=hp / eff_sets,
            s1_won=1 if s1_a > s1_h else 0,
            s1_diff=s1_a - s1_h,
            s1_tot=s1_h + s1_a,
            won_match=1 if as_ == 3 else 0,
            n_deuce_sets=n_deuce,
            went_5_sets=1 if n_sets == 5 else 0,
        )
        ordered.append((m, h_app, a_app))

    ordered.sort(key=lambda x: (x[0]["match_date"], x[0].get("start_time_utc", ""), x[0]["match_id"]))
    return ordered


def group_by_match_date(
    ordered: list[tuple[dict[str, Any], VolleyballTeamAppearance, VolleyballTeamAppearance]],
) -> list[tuple[str, list[tuple[dict[str, Any], VolleyballTeamAppearance, VolleyballTeamAppearance]]]]:
    batches: dict[str, list[tuple[dict[str, Any], VolleyballTeamAppearance, VolleyballTeamAppearance]]] = defaultdict(list)
    for item in ordered:
        batches[item[0]["match_date"]].append(item)
    return sorted(batches.items(), key=lambda kv: kv[0])


class ZeroLookaheadVolleyballProfiler:
    """Zero-lookahead per-league & cross-competition Volleyball ratings and normalized Ridge SRS."""

    def __init__(
        self,
        half_life_days: float = 50.0,
        shrink_k: float = 8.0,
        elo_k: float = 24.0,
        hca_elo: float = 34.0,
        ridge_window: int = 26,
        ridge_k: float = 3.5,
        ridge_half_life: float = 14.0,
    ) -> None:
        self.half_life_days = half_life_days
        self.shrink_k = shrink_k
        self.elo_k = elo_k
        self.hca_elo = hca_elo
        self.ridge_window = ridge_window
        self.ridge_k = ridge_k
        self.ridge_half_life = ridge_half_life

        self.team_history: dict[tuple[str, str], list[VolleyballTeamAppearance]] = defaultdict(list)
        self.global_history: dict[tuple[str, str], list[VolleyballTeamAppearance]] = defaultdict(list)
        self.team_names: dict[tuple[str, str], str] = {}
        self.global_names: dict[tuple[str, str], str] = {}
        self.team_domestic_league: dict[tuple[str, str], str] = {}

        self.elo: dict[tuple[str, str], float] = defaultdict(lambda: 1500.0)
        self.global_elo: dict[tuple[str, str], float] = defaultdict(lambda: 1500.0)
        self.last_season: dict[str, str] = {}

        self.lg_totals: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        self.lg_ridge_games: dict[str, list[dict[str, Any]]] = defaultdict(list)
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
        cached = self._baseline_cache.get(league)
        if cached is not None:
            return cached

        is_w = (gender == "WOMEN" or league.endswith("_W") or "WOMEN" in league)
        defaults = DEFAULT_LEAGUE_BASELINES.get(
            league,
            DEFAULT_LEAGUE_BASELINES["_DEFAULT_WOMEN" if is_w else "_DEFAULT_MEN"],
        )
        t = self.lg_totals.get(league)
        if not t or t.get("games", 0) < 20:
            res = dict(defaults)
            self._baseline_cache[league] = res
            return res

        n = t["games"]
        w_real = min(1.0, n / 120.0)

        def _blend(key: str, emp: float) -> float:
            return (1.0 - w_real) * defaults[key] + w_real * emp

        tot_pts = max(1.0, t["home_pts"] + t["away_pts"])
        tot_sets = max(1.0, t["home_sets"] + t["away_sets"])
        emp_h_win = t["home_wins"] / n
        emp_h_set = t["home_sets"] / tot_sets
        emp_h_pt = t["home_pts"] / tot_pts
        emp_25pts = t["pts_25_sum"] / max(1.0, t["n_25sets"])
        emp_15pts = (t["pts_15_sum"] / t["n_15sets"]) if t["n_15sets"] >= 10 else defaults["pts_per_15set"]

        res = {
            "home_win_rate": _blend("home_win_rate", emp_h_win),
            "home_set_pct": _blend("home_set_pct", emp_h_set),
            "home_pt_pct": _blend("home_pt_pct", emp_h_pt),
            "avg_pts": _blend("avg_pts", t.get("ewm_pts", tot_pts / n)),
            "avg_sets": _blend("avg_sets", tot_sets / n),
            "p_3sets": _blend("p_3sets", t["n_3set_matches"] / n),
            "p_5sets": _blend("p_5sets", t["n_5set_matches"] / n),
            "pts_per_25set": _blend("pts_per_25set", emp_25pts),
            "pts_per_15set": _blend("pts_per_15set", emp_15pts),
        }
        self._baseline_cache[league] = res
        return res

    def ingest_day_batch(
        self,
        batch: list[tuple[dict[str, Any], VolleyballTeamAppearance, VolleyballTeamAppearance]],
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

            # Update Elo weighted by both set margin (3-0 > 3-1 > 3-2) and point diff
            set_diff = abs(h_app.sets_won - a_app.sets_won)
            mov_mult = 1.28 if set_diff == 3 else (1.06 if set_diff == 2 else 0.72)
            # Small credit for losing tight 5-setters (actual_h = 0.25 if 2-3, 0.75 if 3-2, 0.90 if 3-1, 1.0 if 3-0)
            if h_app.won_match:
                actual_h = 1.0 if set_diff == 3 else (0.90 if set_diff == 2 else 0.76)
            else:
                actual_h = 0.24 if set_diff == 1 else (0.10 if set_diff == 2 else 0.0)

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

            # Normalized-set scores for Ridge SRS (exact apples-to-apples points per 25-pt set)
            self.lg_ridge_games[lg].append({
                "date": h_app.match_date,
                "home_team": h_app.team,
                "away_team": a_app.team,
                "home_score": round(h_app.pts_for_per_set, 4),
                "away_score": round(a_app.pts_for_per_set, 4),
            })

            self._baseline_cache.pop(lg, None)
            lt = self.lg_totals[lg]
            lt["games"] += 1.0
            lt["home_wins"] += float(h_app.won_match)
            lt["home_sets"] += float(h_app.sets_won)
            lt["away_sets"] += float(a_app.sets_won)
            lt["home_pts"] += float(h_app.pts_for)
            lt["away_pts"] += float(a_app.pts_for)
            tot_m_pts = float(h_app.pts_for + a_app.pts_for)
            lt["ewm_pts"] = tot_m_pts if "ewm_pts" not in lt else (0.98 * lt["ewm_pts"] + 0.02 * tot_m_pts)
            n_sets = h_app.sets_won + a_app.sets_won
            lt["n_3set_matches"] += 1.0 if n_sets == 3 else 0.0
            lt["n_5set_matches"] += 1.0 if n_sets == 5 else 0.0
            sets = m.get("sets") or []
            for idx, (sh, sa) in enumerate(sets):
                if idx < 4:
                    lt["n_25sets"] += 1.0
                    lt["pts_25_sum"] += float(sh + sa)
                else:
                    lt["n_15sets"] += 1.0
                    lt["pts_15_sum"] += float(sh + sa)

    def get_ridge_snapshot(self, league: str, as_of_date: str, *, force_exact: bool = False) -> dict[str, Any] | None:
        all_games = self.lg_ridge_games.get(league, [])
        if len(all_games) < 16:
            return None
        pre_games = all_games if all_games[-1]["date"] < as_of_date else [g for g in all_games if g["date"] < as_of_date]
        n_pre = len(pre_games)
        if n_pre < 16:
            return None

        cached = self._ridge_cache.get(league)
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
            min_league_games=16,
            window=self.ridge_window,
            k_shrink=self.ridge_k,
            n_iter=12,
            hca_bounds=(-0.4, 2.5),
            clip_resid=10.0,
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
        snap = self.get_ridge_snapshot(league, as_of_date)
        if not snap:
            return None
        return project_ridge_matchup(
            snap,
            home_team,
            away_team,
            min_team_games=4,
            spread_scale=1.0,
            neutral_site=neutral_site,
            min_team_score=14.0,
            norm_fn=normalize_team_name,
        )

    def _compute_decayed_stats(
        self,
        hist: list[VolleyballTeamAppearance],
        as_of_date: str,
        base: dict[str, float],
        gender: str,
    ) -> dict[str, float]:
        cur_season = hist[-1].season
        h_pt_adv = base["home_pt_pct"] - 0.50
        h_set_adv = base["home_set_pct"] - 0.50
        base_set_pts = base["pts_per_25set"]
        h_pdiff_per_set = (2.0 * base["home_pt_pct"] - 1.0) * base_set_pts

        w_sum = 0.0
        w_eff_sets = 0.0
        w_sets_raw = 0.0
        w_sets_won_adj = 0.0
        w_pt_diff_adj = 0.0
        w_pts_env = 0.0
        w_s1_won = 0.0
        w_deuce = 0.0
        w_n_sets = 0.0
        w_30 = 0.0

        for a in hist:
            age = _days_between(a.match_date, as_of_date)
            w = math.pow(0.5, age / self.half_life_days)
            if a.season != cur_season:
                w *= 0.45

            n_s = float(a.sets_won + a.sets_lost)
            # Neutralize venue advantage per set & per point
            set_rate_adj = (a.sets_won / n_s) - (h_set_adv if a.is_home else -h_set_adv)
            set_rate_adj = max(0.05, min(0.95, set_rate_adj))

            raw_pdiff_set = (a.pts_for - a.pts_against) / a.eff_sets
            pdiff_adj = raw_pdiff_set - (h_pdiff_per_set if a.is_home else -h_pdiff_per_set)

            w_sum += w
            w_eff_sets += w * a.eff_sets
            w_sets_raw += w * n_s
            w_sets_won_adj += w * n_s * set_rate_adj
            w_pt_diff_adj += w * a.eff_sets * pdiff_adj
            w_pts_env += w * a.eff_sets * (a.pts_for_per_set + a.pts_against_per_set)
            w_s1_won += w * max(0.05, min(0.95, float(a.s1_won) - (h_set_adv if a.is_home else -h_set_adv)))
            w_deuce += w * a.n_deuce_sets
            w_n_sets += w * n_s
            w_30 += w * (1.0 if a.sets_won == 3 and a.sets_lost == 0 else 0.0)

        k_m = self.shrink_k
        k_sets = k_m * 3.5

        set_win_pct = (w_sets_won_adj + k_sets * 0.50) / (w_sets_raw + k_sets)
        pt_diff_per_set = w_pt_diff_adj / (w_eff_sets + k_sets)
        # Convert venue-neutral pt_diff_per_set into venue-neutral point share centered on 0.500
        pt_share = max(0.36, min(0.64, 0.50 + pt_diff_per_set / (2.0 * base_set_pts)))
        pts_per_set_env = (w_pts_env + k_sets * base_set_pts) / (w_eff_sets + k_sets)
        s1_win_pct = (w_s1_won + 6.0 * 0.50) / (w_sum + 6.0)
        deuce_base = 0.106 if gender == "WOMEN" else 0.136
        deuce_rate = (w_deuce + 20.0 * deuce_base) / (w_n_sets + 20.0)
        sweep_30_rate = (w_30 + 8.0 * (0.5 * base["p_3sets"])) / (w_sum + 8.0)

        l6 = hist[-6:]
        l6_sets = sum(x.sets_won + x.sets_lost for x in l6)
        l6_eff = sum(x.eff_sets for x in l6)
        l6_sw = sum(
            (x.sets_won / (x.sets_won + x.sets_lost) - (h_set_adv if x.is_home else -h_set_adv)) * (x.sets_won + x.sets_lost)
            for x in l6
        )
        l6_pd = sum(
            ((x.pts_for - x.pts_against) / x.eff_sets - (h_pdiff_per_set if x.is_home else -h_pdiff_per_set)) * x.eff_sets
            for x in l6
        )
        set_win_rec = (l6_sw + 14.0 * 0.50) / (l6_sets + 14.0)
        pt_diff_rec = l6_pd / (l6_eff + 14.0)
        pt_share_rec = max(0.36, min(0.64, 0.50 + pt_diff_rec / (2.0 * base_set_pts)))

        return {
            "set_win_pct": set_win_pct,
            "set_win_rec": set_win_rec,
            "pt_share": pt_share,
            "pt_share_rec": pt_share_rec,
            "pt_diff_per_set": pt_diff_per_set,
            "pt_diff_rec": pt_diff_rec,
            "pts_per_set_env": pts_per_set_env,
            "s1_win_pct": s1_win_pct,
            "deuce_rate": deuce_rate,
            "sweep_30_rate": sweep_30_rate,
        }

    def build_profile(
        self,
        league: str,
        team: str,
        as_of_date: str,
        gender: str = "MEN",
        *,
        compute_vb_index: bool = True,
    ) -> VolleyballTeamProfile:
        gd = "WOMEN" if (gender == "WOMEN" or league.endswith("_W") or "WOMEN" in league) else "MEN"
        tkey = (league, team)
        gkey = (gd, team)
        base = self.league_baseline(league, gd)
        hist = [a for a in self.team_history.get(tkey, []) if a.match_date < as_of_date]
        tname = self.team_names.get(tkey) or self.global_names.get(gkey) or team
        dom_lg = self.team_domestic_league.get(gkey)

        ghist = [a for a in self.global_history.get(gkey, []) if a.match_date < as_of_date]
        use_hist = ghist if (league in CUP_LEAGUES and len(hist) < 6 and len(ghist) > len(hist)) else hist

        if not use_hist:
            return VolleyballTeamProfile(
                league=league, gender=gd, team=team, team_name=tname,
                matches_played=0, season_matches=0, elo=self.elo.get(tkey, 1500.0),
                win_pct=0.50, set_win_pct=0.50, set_win_pct_recent=0.50,
                pt_share=0.50, pt_share_recent=0.50,
                pt_diff_per_set=0.0, pt_diff_recent=0.0,
                pts_per_set_env=base["pts_per_25set"],
                s1_win_pct=0.50, deuce_rate=0.12, sweep_30_rate=0.5 * base["p_3sets"],
                days_rest=None, is_b2b=False, games_in_last_7d=0,
                domestic_league=dom_lg, vb_index=1500.0,
            )

        stats = self._compute_decayed_stats(use_hist, as_of_date, base, gd)
        sched_hist = ghist if ghist else use_hist
        days_rest = _days_between(sched_hist[-1].match_date, as_of_date)
        is_b2b = days_rest <= 1.0
        games_7d = sum(1 for a in sched_hist[-6:] if 1.0 <= _days_between(a.match_date, as_of_date) <= 7.0)

        cur_season = hist[-1].season if hist else use_hist[-1].season
        season_hist = [a for a in use_hist if a.season == cur_season]
        win_pct = sum(a.won_match for a in season_hist) / max(1, len(season_hist))

        if league in CUP_LEAGUES and len(hist) < 8:
            w_cup = len(hist) / 8.0
            elo_val = w_cup * self.elo.get(tkey, 1500.0) + (1.0 - w_cup) * self.global_elo.get(gkey, 1500.0)
        else:
            elo_val = self.elo.get(tkey, 1500.0)

        ridge_net = 0.0
        if compute_vb_index:
            ridge_snap = self.get_ridge_snapshot(league, as_of_date)
            if ridge_snap:
                r_entry = (ridge_snap.get("teams") or {}).get(normalize_team_name(team))
                if r_entry:
                    ridge_net = float(r_entry.get("net_r", 0.0))

        # VB-Index composite strength centered at 1500
        vb_idx = 0.55 * elo_val + 0.45 * (1500.0 + 36.0 * (0.50 * stats["pt_diff_per_set"] + 0.50 * ridge_net))

        return VolleyballTeamProfile(
            league=league,
            gender=gd,
            team=team,
            team_name=tname,
            matches_played=len(use_hist),
            season_matches=len(season_hist),
            elo=round(elo_val, 1),
            win_pct=round(win_pct, 4),
            set_win_pct=round(stats["set_win_pct"], 4),
            set_win_pct_recent=round(stats["set_win_rec"], 4),
            pt_share=round(stats["pt_share"], 4),
            pt_share_recent=round(stats["pt_share_rec"], 4),
            pt_diff_per_set=round(stats["pt_diff_per_set"], 3),
            pt_diff_recent=round(stats["pt_diff_rec"], 3),
            pts_per_set_env=round(stats["pts_per_set_env"], 2),
            s1_win_pct=round(stats["s1_win_pct"], 4),
            deuce_rate=round(stats["deuce_rate"], 4),
            sweep_30_rate=round(stats["sweep_30_rate"], 4),
            days_rest=days_rest,
            is_b2b=is_b2b,
            games_in_last_7d=games_7d,
            domestic_league=dom_lg,
            vb_index=round(vb_idx, 1),
        )
