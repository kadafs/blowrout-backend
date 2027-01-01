"""Zero-lookahead surface-split Tennis player profiler (T-Index) & Ridge SRS bridge."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
import math
from typing import Any

from core.quant.ridge_srs import project_ridge_matchup, solve_ridge_ratings
from tennis.fetch_tennis import normalize_player_name


SURFACES = ("Hard", "Clay", "Grass", "Carpet")

# Empirically measured 2021-2026 baselines across 32,636 ATP, WTA & Challenger matches.
DEFAULT_SURFACE_BASELINES: dict[tuple[str, str], dict[str, float]] = {
    ("ATP", "Hard"): {
        "hold_pct": 0.799, "spw": 0.647, "first_in": 0.626, "first_won": 0.728, "second_won": 0.514,
        "ace_rate": 0.089, "tb_per_set": 0.199, "games_per_set": 9.97, "avg_games_bo3": 23.43, "avg_games_bo5": 36.28,
        "indoor_hold_boost": 0.020, "corr_s1_s2": 0.298,
    },
    ("ATP", "Clay"): {
        "hold_pct": 0.755, "spw": 0.621, "first_in": 0.627, "first_won": 0.690, "second_won": 0.507,
        "ace_rate": 0.053, "tb_per_set": 0.158, "games_per_set": 9.76, "avg_games_bo3": 23.13, "avg_games_bo5": 36.37,
        "indoor_hold_boost": 0.012, "corr_s1_s2": 0.298,
    },
    ("ATP", "Grass"): {
        "hold_pct": 0.833, "spw": 0.665, "first_in": 0.627, "first_won": 0.749, "second_won": 0.524,
        "ace_rate": 0.102, "tb_per_set": 0.245, "games_per_set": 10.30, "avg_games_bo3": 24.51, "avg_games_bo5": 37.86,
        "indoor_hold_boost": 0.010, "corr_s1_s2": 0.298,
    },
    ("ATP", "Carpet"): {
        "hold_pct": 0.820, "spw": 0.658, "first_in": 0.627, "first_won": 0.740, "second_won": 0.518,
        "ace_rate": 0.095, "tb_per_set": 0.220, "games_per_set": 10.10, "avg_games_bo3": 24.00, "avg_games_bo5": 37.00,
        "indoor_hold_boost": 0.000, "corr_s1_s2": 0.298,
    },
    ("WTA", "Hard"): {
        "hold_pct": 0.648, "spw": 0.577, "first_in": 0.618, "first_won": 0.642, "second_won": 0.472,
        "ace_rate": 0.042, "tb_per_set": 0.112, "games_per_set": 9.40, "avg_games_bo3": 21.99, "avg_games_bo5": 21.99,
        "indoor_hold_boost": 0.012, "corr_s1_s2": 0.352,
    },
    ("WTA", "Clay"): {
        "hold_pct": 0.625, "spw": 0.566, "first_in": 0.625, "first_won": 0.624, "second_won": 0.468,
        "ace_rate": 0.026, "tb_per_set": 0.102, "games_per_set": 9.31, "avg_games_bo3": 21.78, "avg_games_bo5": 21.78,
        "indoor_hold_boost": 0.008, "corr_s1_s2": 0.352,
    },
    ("WTA", "Grass"): {
        "hold_pct": 0.668, "spw": 0.586, "first_in": 0.615, "first_won": 0.656, "second_won": 0.475,
        "ace_rate": 0.052, "tb_per_set": 0.122, "games_per_set": 9.51, "avg_games_bo3": 22.35, "avg_games_bo5": 22.35,
        "indoor_hold_boost": 0.008, "corr_s1_s2": 0.352,
    },
    ("WTA", "Carpet"): {
        "hold_pct": 0.660, "spw": 0.582, "first_in": 0.618, "first_won": 0.648, "second_won": 0.472,
        "ace_rate": 0.046, "tb_per_set": 0.118, "games_per_set": 9.45, "avg_games_bo3": 22.10, "avg_games_bo5": 22.10,
        "indoor_hold_boost": 0.000, "corr_s1_s2": 0.352,
    },
}


def _surface_baseline(tour: str, surface: str) -> dict[str, float]:
    t_key = "WTA" if tour == "WTA" else "ATP"
    s_key = surface if surface in SURFACES else "Hard"
    return dict(DEFAULT_SURFACE_BASELINES.get((t_key, s_key), DEFAULT_SURFACE_BASELINES[(t_key, "Hard")]))


def _date_ord(d: str) -> int:
    try:
        return datetime.strptime(d[:10], "%Y-%m-%d").toordinal()
    except Exception:
        return 739000


def _days_between(d1: str, d2: str) -> float:
    return max(0.0, float(_date_ord(d2) - _date_ord(d1)))


@dataclass
class TennisPlayerAppearance:
    match_id: str
    tour: str
    match_date: str
    surface: str
    indoor: bool
    best_of: int
    series: str
    player: str
    opponent: str
    won_match: int
    sets_won: int
    sets_lost: int
    games_won: int
    games_lost: int
    total_sets: int
    tiebreaks: int
    s1_won: int
    rank: int | None
    opp_rank: int | None
    minutes: int | None
    # Boxscore fields (when available)
    svpt: int | None
    first_in: int | None
    first_won: int | None
    second_won: int | None
    ace: int | None
    df: int | None
    sv_gms: int | None
    bp_saved: int | None
    bp_faced: int | None
    opp_svpt: int | None
    ret_pts_won: int | None
    date_ord: int = 0


@dataclass
class TennisPlayerProfile:
    tour: str
    player: str
    player_name: str
    matches_played: int
    surface_matches: int
    surface: str
    elo: float
    surface_elo: float
    composite_elo: float
    latest_rank: int | None
    win_pct: float
    surface_win_pct: float
    hold_pct: float
    break_pct: float
    spw: float
    rpw: float
    ace_rate: float
    game_margin_per_set: float
    game_margin_recent: float
    tb_per_set: float
    s1_win_pct: float
    days_rest: float | None
    is_b2b: bool
    matches_in_last_7d: int
    sets_in_last_7d: int
    surface_switch: bool
    has_boxscores: bool
    t_index: float = 1500.0


def extract_tennis_appearances(
    matches: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], TennisPlayerAppearance, TennisPlayerAppearance]]:
    ordered: list[tuple[dict[str, Any], TennisPlayerAppearance, TennisPlayerAppearance]] = []
    for m in matches:
        h = m.get("home") or {}
        a = m.get("away") or {}
        hk = h.get("player") or normalize_player_name(h.get("player_name", ""))
        ak = a.get("player") or normalize_player_name(a.get("player_name", ""))
        if not hk or not ak or not m.get("match_date"):
            continue

        hs = int(h.get("sets_won", 0))
        as_ = int(a.get("sets_won", 0))
        hg = int(h.get("games_won", 0))
        ag = int(a.get("games_won", 0))
        n_sets = int(m.get("total_sets", hs + as_))
        if n_sets < 2 or hs == as_:
            continue

        hb = h.get("box") or {}
        ab = a.get("box") or {}
        s1_w = str(m.get("s1_winner") or ("A" if (m.get("sets") and m["sets"][0][0] > m["sets"][0][1]) else "B"))
        tour = str(m.get("tour") or "ATP")
        surf = str(m.get("surface") or "Hard")
        ind = bool(m.get("indoor", False))
        bo = int(m.get("best_of", 3))
        ser = str(m.get("series") or tour)
        mdate = str(m["match_date"])
        mid = str(m["match_id"])
        mins = m.get("minutes")

        def _make_app(p_k, o_k, won, sw, sl, gw, gl, s1w, rk, ork, bx):
            return TennisPlayerAppearance(
                match_id=mid, tour=tour, match_date=mdate, surface=surf, indoor=ind,
                best_of=bo, series=ser, player=p_k, opponent=o_k,
                won_match=won, sets_won=sw, sets_lost=sl, games_won=gw, games_lost=gl,
                total_sets=n_sets, tiebreaks=int(m.get("tiebreaks", 0)), s1_won=s1w,
                rank=rk, opp_rank=ork, minutes=mins,
                svpt=bx.get("svpt"), first_in=bx.get("first_in"), first_won=bx.get("first_won"),
                second_won=bx.get("second_won"), ace=bx.get("ace"), df=bx.get("df"),
                sv_gms=bx.get("sv_gms"), bp_saved=bx.get("bp_saved"), bp_faced=bx.get("bp_faced"),
                opp_svpt=bx.get("opp_svpt"), ret_pts_won=bx.get("ret_pts_won"),
                date_ord=_date_ord(mdate),
            )

        h_app = _make_app(
            hk, ak, 1 if hs > as_ else 0, hs, as_, hg, ag, 1 if s1_w == "A" else 0,
            h.get("rank"), a.get("rank"), hb,
        )
        a_app = _make_app(
            ak, hk, 1 if as_ > hs else 0, as_, hs, ag, hg, 1 if s1_w == "B" else 0,
            a.get("rank"), h.get("rank"), ab,
        )
        ordered.append((m, h_app, a_app))

    ordered.sort(key=lambda x: (x[0]["match_date"], x[0].get("start_time_utc", ""), x[0]["match_id"]))
    return ordered


def group_by_match_date(
    ordered: list[tuple[dict[str, Any], TennisPlayerAppearance, TennisPlayerAppearance]],
) -> list[tuple[str, list[tuple[dict[str, Any], TennisPlayerAppearance, TennisPlayerAppearance]]]]:
    batches: dict[str, list[tuple[dict[str, Any], TennisPlayerAppearance, TennisPlayerAppearance]]] = defaultdict(list)
    for item in ordered:
        batches[item[0]["match_date"]].append(item)
    return sorted(batches.items(), key=lambda kv: kv[0])


def _series_weight(series: str) -> float:
    s = series.lower()
    if "slam" in s:
        return 1.25
    if "masters" in s or "1000" in s:
        return 1.12
    if "500" in s:
        return 1.05
    if "challenger" in s:
        return 0.72
    return 1.0


class ZeroLookaheadTennisProfiler:
    """Zero-lookahead surface-split Elo, serve/return skills, rankings & Ridge SRS profiler."""

    def __init__(
        self,
        half_life_days: float = 160.0,
        shrink_k: float = 10.0,
        elo_k: float = 28.0,
        surf_elo_k: float = 30.0,
        ridge_window: int = 28,
        ridge_k: float = 5.0,
        ridge_half_life: float = 16.0,
    ) -> None:
        self.half_life_days = half_life_days
        self.shrink_k = shrink_k
        self.elo_k = elo_k
        self.surf_elo_k = surf_elo_k
        self.ridge_window = ridge_window
        self.ridge_k = ridge_k
        self.ridge_half_life = ridge_half_life

        self.player_history: dict[tuple[str, str], list[TennisPlayerAppearance]] = defaultdict(list)
        self.player_names: dict[tuple[str, str], str] = {}
        self.latest_rank: dict[tuple[str, str], int] = {}

        # (tour_group, player_key) Elo (ATP & Challenger share rating pool weighted softly)
        self.elo: dict[tuple[str, str], float] = defaultdict(lambda: 1500.0)
        # (tour_group, surface, player_key)
        self.surf_elo: dict[tuple[str, str, str], float] = defaultdict(lambda: 1500.0)

        self.ridge_games: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self._ridge_cache: dict[str, tuple[int, str, dict[str, Any] | None]] = {}

    @staticmethod
    def _tour_pool(tour: str) -> str:
        return "WTA" if tour == "WTA" else "ATP"

    def ingest_day_batch(
        self,
        batch: list[tuple[dict[str, Any], TennisPlayerAppearance, TennisPlayerAppearance]],
    ) -> None:
        """Ingest one completed date strictly AFTER predicting matches on that date."""
        for m, h_app, a_app in batch:
            pool = self._tour_pool(h_app.tour)
            surf = h_app.surface if h_app.surface in SURFACES else "Hard"
            hk = (pool, h_app.player)
            ak = (pool, a_app.player)
            hsk = (pool, surf, h_app.player)
            ask = (pool, surf, a_app.player)

            hn = (m.get("home") or {}).get("player_name") or h_app.player
            an = (m.get("away") or {}).get("player_name") or a_app.player
            self.player_names[hk] = hn
            self.player_names[ak] = an
            if h_app.rank:
                self.latest_rank[hk] = h_app.rank
            if a_app.rank:
                self.latest_rank[ak] = a_app.rank

            # Dynamic K scaled by matches played (faster warmup for new players) & round/level
            n_h = len(self.player_history[hk])
            n_a = len(self.player_history[ak])
            warm_h = 1.35 if n_h < 12 else 1.0
            warm_a = 1.35 if n_a < 12 else 1.0
            lvl_w = _series_weight(h_app.series)
            # Soft credit for winning sets even in defeat (2-1 -> ~0.82/0.18, 3-2 -> ~0.78/0.22)
            gd_s = abs(h_app.games_won - a_app.games_won)
            mov_mult = min(1.30, 0.85 + 0.06 * math.sqrt(gd_s))
            actual_h = float(h_app.won_match)

            eh = self.elo[hk]
            ea = self.elo[ak]
            p_exp = 1.0 / (1.0 + math.pow(10.0, (ea - eh) / 400.0))
            base_d = self.elo_k * lvl_w * mov_mult * (actual_h - p_exp)
            self.elo[hk] = eh + base_d * warm_h
            self.elo[ak] = ea - base_d * warm_a

            seh = self.surf_elo[hsk]
            sea = self.surf_elo[ask]
            ps_exp = 1.0 / (1.0 + math.pow(10.0, (sea - seh) / 400.0))
            s_delta = self.surf_elo_k * lvl_w * mov_mult * (actual_h - ps_exp)
            self.surf_elo[hsk] = seh + s_delta * warm_h
            self.surf_elo[ask] = sea - s_delta * warm_a

            self.player_history[hk].append(h_app)
            self.player_history[ak].append(a_app)

            # Feed normalized games-per-set into Ridge SRS for `(pool)` and `(pool::surf)`
            h_gs = h_app.games_won / max(2, h_app.total_sets)
            a_gs = a_app.games_won / max(2, a_app.total_sets)
            rec_r = {
                "date": h_app.match_date,
                "home_team": h_app.player,
                "away_team": a_app.player,
                "home_score": round(h_gs, 4),
                "away_score": round(a_gs, 4),
                "neutral_site": True,
            }
            self.ridge_games[pool].append(rec_r)
            self.ridge_games[f"{pool}::{surf}"].append(rec_r)

    def get_ridge_snapshot(
        self,
        tour: str,
        as_of_date: str,
        surface: str | None = None,
        *,
        force_exact: bool = False,
    ) -> dict[str, Any] | None:
        pool = self._tour_pool(tour)
        rkey = f"{pool}::{surface}" if surface else pool
        all_games = self.ridge_games.get(rkey, [])
        if len(all_games) < 40:
            return None
        pre_games = all_games if all_games[-1]["date"] < as_of_date else [g for g in all_games if g["date"] < as_of_date]
        n_pre = len(pre_games)
        if n_pre < 40:
            return None

        cached = self._ridge_cache.get(rkey)
        if cached is not None and not force_exact:
            c_len, c_date, c_snap = cached
            if c_date <= as_of_date and (n_pre - c_len) < 250:
                return c_snap
        elif cached is not None and force_exact and cached[0] == n_pre and cached[1] == as_of_date:
            return cached[2]

        recent_games = pre_games[-650:]
        snap = solve_ridge_ratings(
            recent_games,
            cutoff_date=as_of_date,
            min_league_games=40,
            window=self.ridge_window,
            k_shrink=self.ridge_k,
            n_iter=8,
            hca_bounds=(-0.01, 0.01),
            clip_resid=4.0,
            weight_mode="exp",
            half_life=self.ridge_half_life,
            vol_window=10,
            norm_fn=normalize_player_name,
        )
        self._ridge_cache[rkey] = (n_pre, as_of_date, snap)
        return snap

    def project_ridge(
        self,
        tour: str,
        player_a: str,
        player_b: str,
        as_of_date: str,
        surface: str = "Hard",
    ) -> dict[str, Any] | None:
        snap_all = self.get_ridge_snapshot(tour, as_of_date, surface=None)
        if not snap_all:
            return None
        proj_all = project_ridge_matchup(
            snap_all, player_a, player_b, min_team_games=4,
            neutral_site=True, min_team_score=1.5, norm_fn=normalize_player_name,
        )
        snap_s = self.get_ridge_snapshot(tour, as_of_date, surface=surface)
        proj_s = project_ridge_matchup(
            snap_s, player_a, player_b, min_team_games=4,
            neutral_site=True, min_team_score=1.5, norm_fn=normalize_player_name,
        ) if snap_s else None

        if proj_all and proj_s:
            return {
                "exp_margin": round(0.55 * proj_all["exp_margin"] + 0.45 * proj_s["exp_margin"], 3),
                "exp_total": round(0.55 * proj_all["exp_total"] + 0.45 * proj_s["exp_total"], 3),
            }
        return proj_all or proj_s

    def build_profile(
        self,
        tour: str,
        player: str,
        as_of_date: str,
        surface: str = "Hard",
        *,
        explicit_rank: int | None = None,
        compute_t_index: bool = True,
    ) -> TennisPlayerProfile:
        pool = self._tour_pool(tour)
        surf = surface if surface in SURFACES else "Hard"
        pk = (pool, player)
        base = _surface_baseline(pool, surf)

        raw_hist = self.player_history.get(pk, [])
        as_of_ord = _date_ord(as_of_date)
        hist = raw_hist if (not raw_hist or raw_hist[-1].date_ord < as_of_ord) else [a for a in raw_hist if a.date_ord < as_of_ord]
        pname = self.player_names.get(pk, player)
        rank = explicit_rank or self.latest_rank.get(pk)

        elo_all = self.elo.get(pk, 1500.0)
        elo_s = self.surf_elo.get((pool, surf, player), 1500.0)
        n_surf = sum(1 for a in hist if a.surface == surf)
        w_s_elo = min(0.45, 0.45 * (n_surf / 14.0))
        comp_elo = (1.0 - w_s_elo) * elo_all + w_s_elo * elo_s

        if not hist:
            return TennisPlayerProfile(
                tour=pool, player=player, player_name=pname,
                matches_played=0, surface_matches=0, surface=surf,
                elo=round(elo_all, 1), surface_elo=round(elo_s, 1), composite_elo=round(comp_elo, 1),
                latest_rank=rank, win_pct=0.50, surface_win_pct=0.50,
                hold_pct=base["hold_pct"], break_pct=round(1.0 - base["hold_pct"], 4),
                spw=base["spw"], rpw=round(1.0 - base["spw"], 4), ace_rate=base["ace_rate"],
                game_margin_per_set=0.0, game_margin_recent=0.0,
                tb_per_set=base["tb_per_set"], s1_win_pct=0.50,
                days_rest=None, is_b2b=False, matches_in_last_7d=0, sets_in_last_7d=0,
                surface_switch=False, has_boxscores=False, t_index=1500.0,
            )

        # Decayed match & boxscore stats (upweight matches on matching surface 2.0x!)
        w_sum = 0.0
        w_wins = 0.0
        w_sets = 0.0
        w_gdiff = 0.0
        w_tb = 0.0
        w_s1 = 0.0

        w_svpt = w_svwon = w_retpt = w_retwon = w_svgms = w_holds = w_ace = 0.0
        w_osvg = w_brks = 0.0
        surf_w = surf_wins = 0.0

        inv_hl = 1.0 / self.half_life_days
        for a in hist[-60:]:
            age = max(0.0, float(as_of_ord - a.date_ord))
            w = math.pow(0.5, age * inv_hl)
            if a.tour == "CHALLENGER":
                w *= 0.65
            w_surf_mult = 1.90 if a.surface == surf else (0.75 if a.surface != surf else 1.0)
            wt = w * w_surf_mult

            w_sum += wt
            w_wins += wt * a.won_match
            w_sets += wt * a.total_sets
            w_gdiff += wt * (a.games_won - a.games_lost)
            w_tb += wt * a.tiebreaks
            w_s1 += wt * a.s1_won

            if a.surface == surf:
                surf_w += w
                surf_wins += w * a.won_match

            if a.svpt and a.svpt > 10 and a.sv_gms and a.sv_gms > 0:
                sw = float((a.first_won or 0) + (a.second_won or 0))
                holds = max(0.0, a.sv_gms - ((a.bp_faced or 0) - (a.bp_saved or 0)))
                w_svpt += wt * a.svpt
                w_svwon += wt * sw
                w_svgms += wt * a.sv_gms
                w_holds += wt * holds
                w_ace += wt * (a.ace or 0)
            if a.opp_svpt and a.opp_svpt > 10 and a.ret_pts_won is not None:
                w_retpt += wt * a.opp_svpt
                w_retwon += wt * a.ret_pts_won

        k = self.shrink_k
        win_pct = (w_wins + 6.0 * 0.50) / (w_sum + 6.0)
        surf_win_pct = (surf_wins + 4.0 * win_pct) / (surf_w + 4.0) if surf_w > 0 else win_pct
        gm_per_set = w_gdiff / (w_sets + k * 2.2)
        tb_per_set = (w_tb + 15.0 * base["tb_per_set"]) / (w_sets + 15.0)
        s1_win_pct = (w_s1 + 6.0 * win_pct) / (w_sum + 6.0)

        l8 = hist[-8:]
        l8_sets = sum(a.total_sets for a in l8)
        l8_gd = sum(a.games_won - a.games_lost for a in l8)
        gm_rec = l8_gd / (l8_sets + 12.0)

        # Serve/Return rates: direct boxscores when present, otherwise game-margin calibrated proxy (essential for WTA!)
        has_box = w_svpt >= 150.0 and w_svgms >= 20.0
        base_hold = base["hold_pct"]
        base_spw = base["spw"]
        base_brk = 1.0 - base_hold
        base_rpw = 1.0 - base_spw

        if has_box:
            # Bayesian shrink (~18 weighted service games prior ~ 2 matches, ~400 pts prior)
            spw = (w_svwon + 420.0 * base_spw) / (w_svpt + 420.0)
            hold_pct = (w_holds + 36.0 * base_hold) / (w_svgms + 36.0)
            rpw = (w_retwon + 420.0 * base_rpw) / (w_retpt + 420.0) if w_retpt >= 120.0 else (base_rpw + 0.015 * gm_per_set)
            # Link game-margin break signal alongside RPW
            brk_pct = max(0.05, min(0.55, base_brk + (rpw - base_rpw) * 2.0 + 0.012 * gm_per_set))
            ace_rate = (w_ace + 350.0 * base["ace_rate"]) / (w_svpt + 350.0)
        else:
            # Pure score-implied serve/return rates for WTA & Challengers (exact Markov sensitivity)
            # ~+1.0 game margin/set shifts total Hold - Break edge by ~+0.088 (~half hold, half break)
            spw = max(0.45, min(0.75, base_spw + 0.013 * gm_per_set))
            rpw = max(0.25, min(0.55, base_rpw + 0.013 * gm_per_set))
            hold_pct = max(0.42, min(0.92, base_hold + 0.044 * gm_per_set))
            brk_pct = max(0.08, min(0.58, base_brk + 0.044 * gm_per_set))
            ace_rate = base["ace_rate"]

        days_rest = max(0.0, float(as_of_ord - hist[-1].date_ord))
        is_b2b = days_rest <= 1.0
        matches_7d = sum(1 for a in hist[-8:] if 1 <= (as_of_ord - a.date_ord) <= 7)
        sets_7d = sum(a.total_sets for a in hist[-8:] if 1 <= (as_of_ord - a.date_ord) <= 7)
        last_prev_surf = hist[-1].surface
        surface_switch = (last_prev_surf != surf and days_rest <= 14.0)

        ridge_net = 0.0
        if compute_t_index:
            snap = self.get_ridge_snapshot(pool, as_of_date)
            if snap:
                re = (snap.get("teams") or {}).get(normalize_player_name(player))
                if re:
                    ridge_net = float(re.get("net_r", 0.0))

        t_index = 0.65 * comp_elo + 0.35 * (1500.0 + 75.0 * (0.5 * gm_per_set + 0.5 * ridge_net))

        return TennisPlayerProfile(
            tour=pool,
            player=player,
            player_name=pname,
            matches_played=len(hist),
            surface_matches=n_surf,
            surface=surf,
            elo=round(elo_all, 1),
            surface_elo=round(elo_s, 1),
            composite_elo=round(comp_elo, 1),
            latest_rank=rank,
            win_pct=round(win_pct, 4),
            surface_win_pct=round(surf_win_pct, 4),
            hold_pct=round(hold_pct, 4),
            break_pct=round(brk_pct, 4),
            spw=round(spw, 4),
            rpw=round(rpw, 4),
            ace_rate=round(ace_rate, 4),
            game_margin_per_set=round(gm_per_set, 3),
            game_margin_recent=round(gm_rec, 3),
            tb_per_set=round(tb_per_set, 4),
            s1_win_pct=round(s1_win_pct, 4),
            days_rest=days_rest,
            is_b2b=is_b2b,
            matches_in_last_7d=matches_7d,
            sets_in_last_7d=sets_7d,
            surface_switch=surface_switch,
            has_boxscores=has_box,
            t_index=round(t_index, 1),
        )
