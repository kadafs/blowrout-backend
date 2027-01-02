"""
Zero-Lookahead Team & Goalie Profiling Engine for USA & Canada Ice Hockey (NHL, AHL, PWHL).

Strict chronological invariant:
  Every metric for a game on date D uses ONLY matches with match_date < D.
  Elo, league baselines, team rates, goalie GSAx/GSAA, and rest days are updated
  strictly AFTER predicting all fixtures on date D.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
import math
from typing import Any

from hockey.fetch_hockey import normalize_team_name


NORTH_AMERICA_LEAGUES = ("NHL", "AHL", "PWHL", "NCAA_MEN")
EURO_TIER_A_LEAGUES = ("LIIGA", "SHL", "ALLSVENSKAN", "MESTIS")
EURO_TIER_B_LEAGUES = ("DEL", "DEL2", "SWISS_NL", "CZECH_EXTRALIGA", "ICEHL", "KHL", "DENMARK", "NORWAY")
THREE_POINT_LEAGUES = frozenset(("NCAA_MEN",) + EURO_TIER_A_LEAGUES + EURO_TIER_B_LEAGUES)


def _euro_base(
    reg_gf: float,
    home_boost: float = 0.17,
    ot_rate: float = 0.21,
    so_given_ot: float = 0.36,
    home_ot_win: float = 0.525,
    p1_share: float = 0.295,
    pp_pct: float = 0.20,
    elo_shift_scale: float = 0.52,
) -> dict[str, float]:
    return {
        "reg_gf_per_game": reg_gf,
        "final_gf_per_game": round(reg_gf + 0.5 * ot_rate, 3),
        "home_reg_boost": home_boost,
        "p1_share": p1_share,
        "p2_share": 0.355,
        "p3_share": round(1.0 - p1_share - 0.355, 3),
        "ot_rate": ot_rate,
        "so_given_ot_rate": so_given_ot,
        "home_ot_win_prob": home_ot_win,
        "sog_per_game": 28.5,
        "sv_pct": 0.905,
        "pp_pct": pp_pct,
        "pp_opps_per_game": 3.0,
        "empty_net_boost": 0.14,
        "pre_en_damp": 0.968,
        "elo_shift_scale": elo_shift_scale,
    }


DEFAULT_LEAGUE_BASELINES: dict[str, dict[str, float]] = {
    "NHL": {
        "reg_gf_per_game": 2.95,
        "final_gf_per_game": 3.07,
        "home_reg_boost": 0.16,
        "p1_share": 0.295,
        "p2_share": 0.355,
        "p3_share": 0.350,
        "ot_rate": 0.23,
        "so_given_ot_rate": 0.38,
        "home_ot_win_prob": 0.525,
        "sog_per_game": 29.5,
        "sv_pct": 0.902,
        "pp_pct": 0.210,
        "pp_opps_per_game": 2.9,
        "empty_net_boost": 0.14,
        "pre_en_damp": 0.985,
        "elo_shift_scale": 0.12,
    },
    "AHL": {
        "reg_gf_per_game": 2.95,
        "final_gf_per_game": 3.07,
        "home_reg_boost": 0.18,
        "p1_share": 0.295,
        "p2_share": 0.355,
        "p3_share": 0.350,
        "ot_rate": 0.22,
        "so_given_ot_rate": 0.40,
        "home_ot_win_prob": 0.525,
        "sog_per_game": 29.0,
        "sv_pct": 0.900,
        "pp_pct": 0.195,
        "pp_opps_per_game": 3.6,
        "empty_net_boost": 0.14,
        "pre_en_damp": 0.985,
        "elo_shift_scale": 0.12,
    },
    "PWHL": {
        "reg_gf_per_game": 2.20,
        "final_gf_per_game": 2.33,
        "home_reg_boost": 0.25,
        "p1_share": 0.305,
        "p2_share": 0.350,
        "p3_share": 0.345,
        "ot_rate": 0.26,
        "so_given_ot_rate": 0.42,
        "home_ot_win_prob": 0.480,
        "sog_per_game": 27.5,
        "sv_pct": 0.916,
        "pp_pct": 0.175,
        "pp_opps_per_game": 3.0,
        "empty_net_boost": 0.12,
        "pre_en_damp": 0.985,
        "elo_shift_scale": 0.12,
    },
    "NCAA_MEN": _euro_base(2.85, home_boost=0.22, ot_rate=0.20, so_given_ot=0.35, home_ot_win=0.525, p1_share=0.295, pp_pct=0.205, elo_shift_scale=0.52),
    # Tier A: Europe Auto-Odds Leagues (Liiga has native xG -> 0.12 Elo shift; pure-score leagues -> 0.52)
    "LIIGA": _euro_base(2.67, home_boost=0.17, ot_rate=0.225, so_given_ot=0.34, home_ot_win=0.502, p1_share=0.295, pp_pct=0.205, elo_shift_scale=0.12),
    "SHL": _euro_base(2.61, home_boost=0.22, ot_rate=0.197, so_given_ot=0.385, home_ot_win=0.581, p1_share=0.297, pp_pct=0.215),
    "ALLSVENSKAN": _euro_base(2.71, home_boost=0.145, ot_rate=0.218, so_given_ot=0.348, home_ot_win=0.471, p1_share=0.288, pp_pct=0.205),
    "MESTIS": _euro_base(2.91, home_boost=0.19, ot_rate=0.228, so_given_ot=0.383, home_ot_win=0.436, p1_share=0.305, pp_pct=0.205),
    # Tier B: Major European Leagues
    "DEL": _euro_base(2.97, home_boost=0.228, ot_rate=0.179, so_given_ot=0.378, home_ot_win=0.559, p1_share=0.291, pp_pct=0.205),
    "DEL2": _euro_base(2.92, home_boost=0.196, ot_rate=0.223, so_given_ot=0.336, home_ot_win=0.521, p1_share=0.301, pp_pct=0.205),
    "SWISS_NL": _euro_base(2.73, home_boost=0.216, ot_rate=0.216, so_given_ot=0.449, home_ot_win=0.529, p1_share=0.287, pp_pct=0.205),
    "CZECH_EXTRALIGA": _euro_base(2.52, home_boost=0.199, ot_rate=0.220, so_given_ot=0.397, home_ot_win=0.589, p1_share=0.295, pp_pct=0.200),
    "ICEHL": _euro_base(2.95, home_boost=0.288, ot_rate=0.202, so_given_ot=0.279, home_ot_win=0.505, p1_share=0.296, pp_pct=0.205),
    "KHL": _euro_base(2.46, home_boost=0.085, ot_rate=0.220, so_given_ot=0.390, home_ot_win=0.508, p1_share=0.290, pp_pct=0.200),
    "DENMARK": _euro_base(3.03, home_boost=0.236, ot_rate=0.174, so_given_ot=0.313, home_ot_win=0.537, p1_share=0.300, pp_pct=0.205),
    "NORWAY": _euro_base(2.87, home_boost=0.224, ot_rate=0.155, so_given_ot=0.351, home_ot_win=0.509, p1_share=0.309, pp_pct=0.205),
}


@dataclass
class HockeyTeamAppearance:
    match_date: str
    season: str
    match_id: str
    league: str
    team: str
    opponent: str
    is_home: bool
    won_final: int
    won_reg: int
    went_ot: int
    reg_gf: int
    reg_ga: int
    final_gf: int
    final_ga: int
    p1_gf: int
    p1_ga: int
    sog: int
    soga: int
    pp_goals: int
    pp_opps: int
    pk_ga: int
    pk_opps: int
    xg: float | None
    xga: float | None
    xg_sv_adj: float | None
    xga_sv_adj: float | None
    xg_5on5: float | None
    xga_5on5: float | None
    xg_5on4: float | None
    xga_4on5: float | None
    corsi_pct: float | None
    starter_goalie_key: str
    starter_sa: int
    starter_ga: int


@dataclass
class GoalieProfile:
    goalie_key: str
    name: str
    starts: int
    shots_against: int
    goals_against: int
    save_pct: float
    gsax_per_60: float  # Positive = saves more than expected (good goalie)


@dataclass
class HockeyTeamProfile:
    league: str
    team: str
    team_name: str
    matches_played: int
    season_matches: int
    elo: float
    win_pct: float
    pts_pct: float
    # Regulation attacking & defensive power (goals / 60m)
    att_reg: float
    def_reg: float
    att_recent: float
    def_recent: float
    # Underlying analytics
    xgf_rate: float
    xga_rate: float
    sog_for: float
    sog_against: float
    shot_share: float
    pp_pct: float
    pk_pct: float
    p1_gf: float
    p1_ga: float
    # Schedule fatigue
    days_rest: int | None
    is_b2b: bool
    games_in_last_4d: int
    # Goalie context (recent starter or assigned starter)
    default_goalie: GoalieProfile | None = None


def _days_between(d1: str, d2: str) -> int:
    try:
        dt1 = datetime.strptime(d1[:10], "%Y-%m-%d")
        dt2 = datetime.strptime(d2[:10], "%Y-%m-%d")
        return max(0, (dt2 - dt1).days)
    except Exception:
        return 3


def extract_hockey_appearances(matches: list[dict[str, Any]]) -> list[tuple[dict[str, Any], HockeyTeamAppearance, HockeyTeamAppearance]]:
    """Convert raw hockey match records into chronological (match, home_app, away_app) tuples."""
    ordered: list[tuple[dict[str, Any], HockeyTeamAppearance, HockeyTeamAppearance]] = []
    for m in matches:
        if m.get("status") != "FINAL":
            continue
        h = m.get("home") or {}
        a = m.get("away") or {}
        md = m.get("match_date", "")
        lg = m.get("league", "")
        seas = m.get("season", "")
        mid = m.get("match_id", "")
        out_type = m.get("outcome_type", "REG")
        went_ot = 1 if out_type in ("OT", "SO") else 0

        h_fin = int(h.get("final_goals", 0))
        a_fin = int(a.get("final_goals", 0))
        h_reg = int(h.get("reg_goals", h_fin))
        a_reg = int(a.get("reg_goals", a_fin))

        h_xg_all = h.get("xg")
        a_xg_all = a.get("xg")

        def _gkey(side: dict[str, Any]) -> str:
            gid = str(side.get("starter_goalie_id") or "").strip()
            gnm = normalize_team_name(side.get("starter_goalie_name") or "")
            return gid or gnm

        h_app = HockeyTeamAppearance(
            match_date=md,
            season=seas,
            match_id=mid,
            league=lg,
            team=str(h.get("team", "")),
            opponent=str(a.get("team", "")),
            is_home=True,
            won_final=1 if h_fin > a_fin else 0,
            won_reg=1 if h_reg > a_reg else 0,
            went_ot=went_ot,
            reg_gf=h_reg,
            reg_ga=a_reg,
            final_gf=h_fin,
            final_ga=a_fin,
            p1_gf=int(h.get("p1_goals", 0)),
            p1_ga=int(a.get("p1_goals", 0)),
            sog=int(h.get("sog", 0)),
            soga=int(a.get("sog", 0)),
            pp_goals=int(h.get("pp_goals", 0)),
            pp_opps=int(h.get("pp_opps", 0)),
            pk_ga=int(a.get("pp_goals", 0)),
            pk_opps=int(a.get("pp_opps", 0)),
            xg=float(h_xg_all) if h_xg_all is not None else None,
            xga=float(a_xg_all) if a_xg_all is not None else None,
            xg_sv_adj=float(h["xg_sv_adj"]) if h.get("xg_sv_adj") is not None else None,
            xga_sv_adj=float(h["xga_sv_adj"]) if h.get("xga_sv_adj") is not None else None,
            xg_5on5=float(h["xg_5on5"]) if h.get("xg_5on5") is not None else None,
            xga_5on5=float(h["xga_5on5"]) if h.get("xga_5on5") is not None else None,
            xg_5on4=float(h["xg_5on4"]) if h.get("xg_5on4") is not None else None,
            xga_4on5=float(h["xga_4on5"]) if h.get("xga_4on5") is not None else None,
            corsi_pct=float(h["corsi_pct"]) if h.get("corsi_pct") is not None else None,
            starter_goalie_key=_gkey(h),
            starter_sa=int(h.get("starter_sa", 0)),
            starter_ga=int(h.get("starter_ga", 0)),
        )
        a_app = HockeyTeamAppearance(
            match_date=md,
            season=seas,
            match_id=mid,
            league=lg,
            team=str(a.get("team", "")),
            opponent=str(h.get("team", "")),
            is_home=False,
            won_final=1 if a_fin > h_fin else 0,
            won_reg=1 if a_reg > h_reg else 0,
            went_ot=went_ot,
            reg_gf=a_reg,
            reg_ga=h_reg,
            final_gf=a_fin,
            final_ga=h_fin,
            p1_gf=int(a.get("p1_goals", 0)),
            p1_ga=int(h.get("p1_goals", 0)),
            sog=int(a.get("sog", 0)),
            soga=int(h.get("sog", 0)),
            pp_goals=int(a.get("pp_goals", 0)),
            pp_opps=int(a.get("pp_opps", 0)),
            pk_ga=int(h.get("pp_goals", 0)),
            pk_opps=int(h.get("pp_opps", 0)),
            xg=float(a_xg_all) if a_xg_all is not None else None,
            xga=float(h_xg_all) if h_xg_all is not None else None,
            xg_sv_adj=float(a["xg_sv_adj"]) if a.get("xg_sv_adj") is not None else None,
            xga_sv_adj=float(a["xga_sv_adj"]) if a.get("xga_sv_adj") is not None else None,
            xg_5on5=float(a["xg_5on5"]) if a.get("xg_5on5") is not None else None,
            xga_5on5=float(a["xga_5on5"]) if a.get("xga_5on5") is not None else None,
            xg_5on4=float(a["xg_5on4"]) if a.get("xg_5on4") is not None else None,
            xga_4on5=float(a["xga_4on5"]) if a.get("xga_4on5") is not None else None,
            corsi_pct=float(a["corsi_pct"]) if a.get("corsi_pct") is not None else None,
            starter_goalie_key=_gkey(a),
            starter_sa=int(a.get("starter_sa", 0)),
            starter_ga=int(a.get("starter_ga", 0)),
        )
        ordered.append((m, h_app, a_app))

    ordered.sort(key=lambda x: (x[0]["match_date"], x[0].get("start_time_utc", ""), x[0]["match_id"]))
    return ordered


def group_by_match_date(
    ordered: list[tuple[dict[str, Any], HockeyTeamAppearance, HockeyTeamAppearance]],
) -> list[tuple[str, list[tuple[dict[str, Any], HockeyTeamAppearance, HockeyTeamAppearance]]]]:
    batches: dict[str, list[tuple[dict[str, Any], HockeyTeamAppearance, HockeyTeamAppearance]]] = defaultdict(list)
    for item in ordered:
        batches[item[0]["match_date"]].append(item)
    return sorted(batches.items(), key=lambda kv: kv[0])


class ZeroLookaheadHockeyProfiler:
    """Per-league incremental team, goalie, and Elo archive."""

    def __init__(
        self,
        half_life_days: float = 45.0,
        shrink_k: float = 12.0,
        xg_weight: float = 0.65,
        sog_weight: float = 0.50,
    ) -> None:
        self.half_life_days = half_life_days
        self.shrink_k = shrink_k
        self.xg_weight = xg_weight
        self.sog_weight = sog_weight

        self.team_history: dict[tuple[str, str], list[HockeyTeamAppearance]] = defaultdict(list)
        self.team_names: dict[tuple[str, str], str] = {}
        self.elo: dict[tuple[str, str], float] = defaultdict(lambda: 1500.0)
        self.last_season: dict[str, str] = {}

        # (league, goalie_key) -> list of (match_date, name, sa, ga, xga_against_team)
        self.goalie_history: dict[tuple[str, str], list[tuple[str, str, int, int, float]]] = defaultdict(list)
        self.goalie_names: dict[tuple[str, str], str] = {}
        self.team_last_goalies: dict[tuple[str, str], list[str]] = defaultdict(list)

        # Running league accumulators
        self.lg_totals: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))

    def _season_reset_if_needed(self, league: str, season: str) -> None:
        prev = self.last_season.get(league)
        if prev and season and season != prev:
            # Regress Elos 35% toward 1500 across season boundary (preserves legitimate priors without over-anchoring)
            for (lg, tm), rating in list(self.elo.items()):
                if lg == league:
                    self.elo[(lg, tm)] = 1500.0 + 0.65 * (rating - 1500.0)
        if season:
            self.last_season[league] = season

    def league_baseline(self, league: str) -> dict[str, float]:
        defaults = DEFAULT_LEAGUE_BASELINES.get(league, DEFAULT_LEAGUE_BASELINES["NHL"])
        t = self.lg_totals.get(league)
        if not t or t.get("games", 0) < 25:
            return dict(defaults)

        n = t["games"]
        w_real = min(1.0, n / 120.0)
        def _blend(key: str, emp: float) -> float:
            return (1.0 - w_real) * defaults[key] + w_real * emp

        tot_reg = max(1.0, t["reg_home"] + t["reg_away"])
        avg_reg_per_team = tot_reg / (2.0 * n)
        home_boost = (t["reg_home"] - t["reg_away"]) / (2.0 * n)
        ot_games = t["ot_games"]
        so_games = t["so_games"]
        ot_rate = ot_games / n
        so_given_ot = (so_games / ot_games) if ot_games >= 10 else defaults["so_given_ot_rate"]
        home_ot_win = (t["home_ot_wins"] / ot_games) if ot_games >= 10 else defaults["home_ot_win_prob"]
        tot_sog = t["sog_sum"]
        avg_sog = tot_sog / (2.0 * n) if tot_sog > 0 else defaults["sog_per_game"]
        sv_pct = (1.0 - (t["gl_ga"] / t["gl_sa"])) if t["gl_sa"] >= 200 else defaults["sv_pct"]
        pp_pct = (t["pp_goals"] / t["pp_opps"]) if t["pp_opps"] >= 50 else defaults["pp_pct"]
        pp_opps_g = (t["pp_opps"] / (2.0 * n)) if t["pp_opps"] >= 50 else defaults["pp_opps_per_game"]
        p1_tot = t["p1_goals"]

        return {
            "reg_gf_per_game": _blend("reg_gf_per_game", avg_reg_per_team),
            "final_gf_per_game": _blend("final_gf_per_game", (t["fin_home"] + t["fin_away"]) / (2.0 * n)),
            "home_reg_boost": _blend("home_reg_boost", home_boost),
            "p1_share": _blend("p1_share", p1_tot / tot_reg),
            "p2_share": defaults["p2_share"],
            "p3_share": max(0.20, 1.0 - _blend("p1_share", p1_tot / tot_reg) - defaults["p2_share"]),
            "ot_rate": _blend("ot_rate", ot_rate),
            "so_given_ot_rate": _blend("so_given_ot_rate", so_given_ot),
            "home_ot_win_prob": _blend("home_ot_win_prob", home_ot_win),
            "sog_per_game": _blend("sog_per_game", avg_sog),
            "sv_pct": _blend("sv_pct", sv_pct),
            "pp_pct": _blend("pp_pct", pp_pct),
            "pp_opps_per_game": _blend("pp_opps_per_game", pp_opps_g),
            "empty_net_boost": defaults["empty_net_boost"],
            "pre_en_damp": defaults.get("pre_en_damp", 0.985),
            "elo_shift_scale": defaults.get("elo_shift_scale", 0.12),
        }

    def ingest_day_batch(
        self,
        batch: list[tuple[dict[str, Any], HockeyTeamAppearance, HockeyTeamAppearance]],
    ) -> None:
        """Ingest one date's completed games strictly AFTER predictions for that date."""
        for m, h_app, a_app in batch:
            lg = m["league"]
            seas = m.get("season", "")
            self._season_reset_if_needed(lg, seas)

            h_key = (lg, h_app.team)
            a_key = (lg, a_app.team)
            self.team_names[h_key] = (m.get("home") or {}).get("team_name") or h_app.team
            self.team_names[a_key] = (m.get("away") or {}).get("team_name") or a_app.team

            # Update zero-lookahead Elo BEFORE storing? Elo uses pre-match Elo of this same batch:
            r_h = self.elo[h_key]
            r_a = self.elo[a_key]
            # +32 Elo home-ice equivalent (~54.5% baseline)
            exp_h = 1.0 / (1.0 + math.pow(10.0, (r_a - (r_h + 32.0)) / 400.0))

            # Score outcome weight: reg margin > OT/SO tossup (and 0.5 for rare tied exhibition/non-SO draw)
            if h_app.final_gf == a_app.final_gf:
                actual_h = 0.5
                mov_mult = 0.85
            elif h_app.went_ot:
                actual_h = 0.65 if h_app.won_final else 0.35
                mov_mult = 0.85
            else:
                actual_h = float(h_app.won_final)
                margin = abs(h_app.reg_gf - a_app.reg_gf)
                mov_mult = 1.0 if margin == 1 else (1.22 if margin == 2 else 1.40)

            k_elo = 18.0 * mov_mult
            delta = k_elo * (actual_h - exp_h)
            self.elo[h_key] = r_h + delta
            self.elo[a_key] = r_a - delta

            self.team_history[h_key].append(h_app)
            self.team_history[a_key].append(a_app)

            # Goalie records (use league goalie GA/SA baseline so average goalie GSAx == 0.000)
            h_gname = ((m.get("home") or {}).get("starter_goalie_name") or h_app.starter_goalie_key)
            a_gname = ((m.get("away") or {}).get("starter_goalie_name") or a_app.starter_goalie_key)
            base_sv = self.league_baseline(lg)["sv_pct"]
            for gkey, gname, sa, ga, team_key in (
                (h_app.starter_goalie_key, h_gname, h_app.starter_sa, h_app.starter_ga, h_key),
                (a_app.starter_goalie_key, a_gname, a_app.starter_sa, a_app.starter_ga, a_key),
            ):
                if gkey and sa >= 8:
                    exp_ga = float(sa) * (1.0 - base_sv)
                    gk = (lg, gkey)
                    self.goalie_history[gk].append((m["match_date"], gname, sa, ga, exp_ga))
                    self.goalie_names[gk] = gname or gkey
                    self.team_last_goalies[team_key].append(gkey)

            # League accumulators
            lt = self.lg_totals[lg]
            lt["games"] += 1.0
            lt["reg_home"] += h_app.reg_gf
            lt["reg_away"] += a_app.reg_gf
            lt["fin_home"] += h_app.final_gf
            lt["fin_away"] += a_app.final_gf
            lt["p1_goals"] += h_app.p1_gf + a_app.p1_gf
            lt["ot_games"] += float(h_app.went_ot)
            lt["so_games"] += 1.0 if m.get("outcome_type") == "SO" else 0.0
            lt["home_ot_wins"] += 1.0 if (h_app.went_ot and h_app.won_final) else 0.0
            lt["sog_sum"] += h_app.sog + a_app.sog
            lt["pp_goals"] += h_app.pp_goals + a_app.pp_goals
            lt["pp_opps"] += h_app.pp_opps + a_app.pp_opps
            lt["gl_sa"] += h_app.starter_sa + a_app.starter_sa
            lt["gl_ga"] += h_app.starter_ga + a_app.starter_ga

    def build_goalie_profile(self, league: str, goalie_key: str, as_of_date: str) -> GoalieProfile | None:
        if not goalie_key:
            return None
        hist = [g for g in self.goalie_history.get((league, goalie_key), []) if g[0] < as_of_date]
        if not hist:
            return None
        base_sv = self.league_baseline(league)["sv_pct"]

        w_sa = 0.0
        w_ga = 0.0
        w_xga = 0.0
        raw_sa = 0
        raw_ga = 0
        for gdate, _, sa, ga, exp_ga in hist:
            dt = _days_between(gdate, as_of_date)
            w = math.pow(0.5, dt / 60.0)
            w_sa += w * sa
            w_ga += w * ga
            w_xga += w * exp_ga
            raw_sa += sa
            raw_ga += ga

        # Heavy Bayesian shrinkage toward 0 GSAx/60 and league SV% (k = 450 weighted shots ~ 15 starts)
        k_sa = 450.0
        sv_pct = (w_sa - w_ga + k_sa * base_sv) / max(1.0, w_sa + k_sa)
        raw_gsax_per_start = (w_xga - w_ga) / max(1.0, w_sa / 30.0)
        shrink_gsax = raw_gsax_per_start * (w_sa / (w_sa + k_sa))
        return GoalieProfile(
            goalie_key=goalie_key,
            name=self.goalie_names.get((league, goalie_key), goalie_key),
            starts=len(hist),
            shots_against=raw_sa,
            goals_against=raw_ga,
            save_pct=round(sv_pct, 4),
            gsax_per_60=round(shrink_gsax, 4),
        )

    def _infer_probable_goalie(self, league: str, team: str, as_of_date: str, is_b2b: bool) -> GoalieProfile | None:
        """Select starter probabilistically from prior starts (accounting for B2B backup starts)."""
        tkey = (league, team)
        apps = [a for a in self.team_history.get(tkey, []) if a.match_date < as_of_date and a.starter_goalie_key]
        if not apps:
            return None
        recent = apps[-15:]
        counts: dict[str, int] = defaultdict(int)
        for a in recent:
            counts[a.starter_goalie_key] += 1
        ranked = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
        # If team is on a back-to-back and last game used #1 goalie, backups start ~65% of the time in hockey
        last_g = apps[-1].starter_goalie_key
        if is_b2b and len(ranked) >= 2 and last_g == ranked[0][0]:
            p1 = self.build_goalie_profile(league, ranked[0][0], as_of_date)
            p2 = self.build_goalie_profile(league, ranked[1][0], as_of_date)
            if p1 and p2:
                return GoalieProfile(
                    goalie_key=f"{p2.goalie_key}/{p1.goalie_key}",
                    name=f"{p2.name} (B2B split)",
                    starts=p2.starts,
                    shots_against=p2.shots_against,
                    goals_against=p2.goals_against,
                    save_pct=round(0.65 * p2.save_pct + 0.35 * p1.save_pct, 4),
                    gsax_per_60=round(0.65 * p2.gsax_per_60 + 0.35 * p1.gsax_per_60, 4),
                )
        return self.build_goalie_profile(league, ranked[0][0], as_of_date)

    def build_profile(
        self,
        league: str,
        team: str,
        as_of_date: str,
        assigned_goalie_key: str | None = None,
    ) -> HockeyTeamProfile:
        tkey = (league, team)
        base = self.league_baseline(league)
        hist = [a for a in self.team_history.get(tkey, []) if a.match_date < as_of_date]
        tname = self.team_names.get(tkey, team)

        if not hist:
            return HockeyTeamProfile(
                league=league,
                team=team,
                team_name=tname,
                matches_played=0,
                season_matches=0,
                elo=self.elo.get(tkey, 1500.0),
                win_pct=0.5,
                pts_pct=0.5,
                att_reg=base["reg_gf_per_game"],
                def_reg=base["reg_gf_per_game"],
                att_recent=base["reg_gf_per_game"],
                def_recent=base["reg_gf_per_game"],
                xgf_rate=base["reg_gf_per_game"],
                xga_rate=base["reg_gf_per_game"],
                sog_for=base["sog_per_game"],
                sog_against=base["sog_per_game"],
                shot_share=50.0,
                pp_pct=base["pp_pct"],
                pk_pct=1.0 - base["pp_pct"],
                p1_gf=base["reg_gf_per_game"] * base["p1_share"],
                p1_ga=base["reg_gf_per_game"] * base["p1_share"],
                days_rest=None,
                is_b2b=False,
                games_in_last_4d=0,
                default_goalie=None,
            )

        cur_season = hist[-1].season
        season_hist = [a for a in hist if a.season == cur_season]
        last_date = hist[-1].match_date
        days_rest = _days_between(last_date, as_of_date)
        is_b2b = days_rest == 1
        games_4d = sum(1 for a in hist[-5:] if 1 <= _days_between(a.match_date, as_of_date) <= 4)

        avg_gf_base = base["reg_gf_per_game"]
        goal_per_shot = max(0.06, min(0.14, avg_gf_base / max(10.0, base["sog_per_game"])))
        home_boost = base["home_reg_boost"]

        w_sum = 0.0
        w_gf_adj = 0.0
        w_ga_adj = 0.0
        w_xgf = 0.0
        w_xga = 0.0
        w_xg_wt = 0.0
        w_sog = 0.0
        w_soga = 0.0
        w_sog_wt = 0.0
        w_p1f = 0.0
        w_p1a = 0.0
        w_ppg = 0.0
        w_ppo = 0.0
        w_pkga = 0.0
        w_pko = 0.0

        for a in hist:
            age = _days_between(a.match_date, as_of_date)
            w = math.pow(0.5, age / self.half_life_days)
            if a.season != cur_season:
                w *= 0.45  # shrink prior-season weight cleanly once new season games accrue

            # Neutralize venue home-ice effect per observation so team strength is venue-pure
            ha_gf = a.reg_gf - (home_boost if a.is_home else -home_boost)
            ha_ga = a.reg_ga - (-home_boost if a.is_home else home_boost)

            w_sum += w
            w_gf_adj += w * max(0.0, ha_gf)
            w_ga_adj += w * max(0.0, ha_ga)
            w_p1f += w * a.p1_gf
            w_p1a += w * a.p1_ga

            if a.xg is not None and a.xga is not None:
                xgf_src = a.xg_sv_adj if a.xg_sv_adj is not None else a.xg
                xga_src = a.xga_sv_adj if a.xga_sv_adj is not None else a.xga
                # Scale MoneyPuck overtime-inflated xG to 60m equivalent (~3600s) when game went OT
                if a.went_ot:
                    xgf_src *= 60.0 / 63.5
                    xga_src *= 60.0 / 63.5
                w_xgf += w * max(0.0, xgf_src - (0.5 * home_boost if a.is_home else -0.5 * home_boost))
                w_xga += w * max(0.0, xga_src - (-0.5 * home_boost if a.is_home else 0.5 * home_boost))
                w_xg_wt += w

            if a.sog > 0 and a.soga > 0:
                w_sog += w * a.sog
                w_soga += w * a.soga
                w_sog_wt += w

            w_ppg += w * a.pp_goals
            w_ppo += w * a.pp_opps
            w_pkga += w * a.pk_ga
            w_pko += w * a.pk_opps

        k = self.shrink_k
        raw_gf_shrunk = (w_gf_adj + k * avg_gf_base) / (w_sum + k)
        raw_ga_shrunk = (w_ga_adj + k * avg_gf_base) / (w_sum + k)

        if w_sog_wt > 0:
            sog_f = (w_sog + k * base["sog_per_game"]) / (w_sog_wt + k)
            sog_a = (w_soga + k * base["sog_per_game"]) / (w_sog_wt + k)
        else:
            sog_f = base["sog_per_game"]
            sog_a = base["sog_per_game"]

        sog_implied_gf = sog_f * goal_per_shot
        sog_implied_ga = sog_a * goal_per_shot

        if w_xg_wt > 0:
            # Normalize overtime-inflated xG toward regulation scale for NHL MoneyPuck
            xg_scale = avg_gf_base / max(1.0, avg_gf_base * 1.05) if league == "NHL" else 1.0
            xgf_shrunk = ((w_xgf * xg_scale) + k * avg_gf_base) / (w_xg_wt + k)
            xga_shrunk = ((w_xga * xg_scale) + k * avg_gf_base) / (w_xg_wt + k)
            rem = max(0.0, 1.0 - self.xg_weight)
            if w_sog_wt > 0:
                att_reg = self.xg_weight * xgf_shrunk + (0.75 * rem) * raw_gf_shrunk + (0.25 * rem) * sog_implied_gf
                def_reg = self.xg_weight * xga_shrunk + (0.75 * rem) * raw_ga_shrunk + (0.25 * rem) * sog_implied_ga
            else:
                # e.g., Finland Liiga: xG + reg goals without SOG (avoid shrinking toward flat SOG constant)
                att_reg = self.xg_weight * xgf_shrunk + rem * raw_gf_shrunk
                def_reg = self.xg_weight * xga_shrunk + rem * raw_ga_shrunk
        elif w_sog_wt > 0:
            xgf_shrunk = sog_implied_gf
            xga_shrunk = sog_implied_ga
            att_reg = (1.0 - self.sog_weight) * raw_gf_shrunk + self.sog_weight * sog_implied_gf
            def_reg = (1.0 - self.sog_weight) * raw_ga_shrunk + self.sog_weight * sog_implied_ga
        else:
            # Score + period feeds (e.g., Flashscore): preserve full zero-lookahead reg goal signal
            xgf_shrunk = raw_gf_shrunk
            xga_shrunk = raw_ga_shrunk
            att_reg = raw_gf_shrunk
            def_reg = raw_ga_shrunk

        # Recent L10 window
        l10 = hist[-10:]
        n10 = len(l10)
        l10_xg_vals = [(a.xg_sv_adj or a.xg) for a in l10 if a.xg is not None]
        l10_xga_vals = [(a.xga_sv_adj or a.xga) for a in l10 if a.xga is not None]
        if l10_xg_vals:
            att_rec = (0.6 * sum(l10_xg_vals) + 0.4 * sum(a.reg_gf for a in l10[:len(l10_xg_vals)]) + 6.0 * avg_gf_base) / (len(l10_xg_vals) + 6.0)
            def_rec = (0.6 * sum(l10_xga_vals) + 0.4 * sum(a.reg_ga for a in l10[:len(l10_xga_vals)]) + 6.0 * avg_gf_base) / (len(l10_xga_vals) + 6.0)
        else:
            att_rec = (sum(a.reg_gf for a in l10) + 6.0 * avg_gf_base) / (n10 + 6.0)
            def_rec = (sum(a.reg_ga for a in l10) + 6.0 * avg_gf_base) / (n10 + 6.0)

        p1_base = avg_gf_base * base["p1_share"]
        p1_gf = (w_p1f + k * p1_base) / (w_sum + k)
        p1_ga = (w_p1a + k * p1_base) / (w_sum + k)

        pp_pct = (w_ppg + 25.0 * base["pp_pct"]) / max(1.0, w_ppo + 25.0) if w_ppo > 0 else base["pp_pct"]
        pk_pct = 1.0 - ((w_pkga + 25.0 * base["pp_pct"]) / max(1.0, w_pko + 25.0)) if w_pko > 0 else (1.0 - base["pp_pct"])

        wins = sum(a.won_final for a in season_hist)
        reg_wins = sum(a.won_reg for a in season_hist)
        ot_wins = sum(1 for a in season_hist if a.won_final and not a.won_reg)
        ot_losses = sum(1 for a in season_hist if not a.won_final and a.went_ot)
        n_s = max(1, len(season_hist))
        win_pct = wins / n_s
        if league in THREE_POINT_LEAGUES:
            pts_pct = (3.0 * reg_wins + 2.0 * ot_wins + ot_losses) / (3.0 * n_s)
        else:
            pts_pct = (2.0 * wins + ot_losses) / (2.0 * n_s)

        if assigned_goalie_key:
            gl_prof = self.build_goalie_profile(league, assigned_goalie_key, as_of_date) or self._infer_probable_goalie(league, team, as_of_date, is_b2b)
        else:
            gl_prof = self._infer_probable_goalie(league, team, as_of_date, is_b2b)

        return HockeyTeamProfile(
            league=league,
            team=team,
            team_name=tname,
            matches_played=len(hist),
            season_matches=len(season_hist),
            elo=round(self.elo.get(tkey, 1500.0), 1),
            win_pct=round(win_pct, 4),
            pts_pct=round(pts_pct, 4),
            att_reg=round(att_reg, 4),
            def_reg=round(def_reg, 4),
            att_recent=round(att_rec, 4),
            def_recent=round(def_rec, 4),
            xgf_rate=round(xgf_shrunk, 4),
            xga_rate=round(xga_shrunk, 4),
            sog_for=round(sog_f, 2),
            sog_against=round(sog_a, 2),
            shot_share=round(100.0 * sog_f / max(1.0, sog_f + sog_a), 2),
            pp_pct=round(pp_pct, 4),
            pk_pct=round(pk_pct, 4),
            p1_gf=round(p1_gf, 4),
            p1_ga=round(p1_ga, 4),
            days_rest=days_rest,
            is_b2b=is_b2b,
            games_in_last_4d=games_4d,
            default_goalie=gl_prof,
        )
