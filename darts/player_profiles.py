"""
Zero-lookahead player profiling database for PDC / DartConnect matches.

Computes strictly historical (prior to target match_date, or strictly prior timestamp)
player profiles using Bayesian shrinkage + exponential recency weighting:
  - Scoring power ("SIERA" equivalent): First-9 Avg (Fir9), 3DA, Fir9 - 3DA gap
  - Finishing: Checkout Efficiency (COE = COD / COO)
  - Matchup mechanics: Hold% (leg win when throwing first), Break% (when throwing second)
  - Leg speed & dominance: Avg darts per won leg, <=15-dart leg win rate
  - Power scoring / prop rates: 180s per leg, 180s per 100 darts, 140+ & 100+ per leg
  - Zero-lookahead Elo rating updated strictly after each event date
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
import math
from typing import Any


# Reasonable conservative prior before enough 2026 tour matches accumulate
DEFAULT_TOUR_BASELINE: dict[str, float] = {
    "three_da": 91.5,
    "fir9": 99.0,
    "coe": 0.365,
    "hold_pct": 0.620,
    "break_pct": 0.380,
    "r180_per_leg": 0.230,
    "r180_per_visit": 0.041,
    "r140_per_leg": 0.850,
    "r100_per_leg": 2.040,
    "avg_win_darts": 15.8,
    "avg_darts_per_leg": 16.5,
}


@dataclass
class PlayerAppearance:
    """Single match observation for one player."""

    match_date: str
    match_datetime: str
    round_order: int
    match_id: str
    opponent: str
    won_match: int
    legs_won: int
    legs_lost: int
    total_legs: int
    three_da: float
    fir9: float | None
    cod: int
    coo: int
    legs_started: int
    legs_won_on_throw: int
    legs_against_throw: int
    legs_broken: int
    c180: int
    t140_plus: int
    t100_plus: int
    darts_01: int | None
    avg_win_darts: float | None
    legs_won_le15: int


@dataclass
class PlayerProfile:
    """Strictly pre-match player profile ready for Top-Down and Monte Carlo engines."""

    name: str
    matches_played: int
    legs_played: int
    win_rate: float
    elo: float
    three_da: float
    three_da_recent: float
    fir9: float
    fir9_recent: float
    fir9_3da_gap: float
    coe: float
    coe_recent: float
    hold_pct: float
    hold_pct_recent: float
    break_pct: float
    break_pct_recent: float
    r180_per_leg: float
    r180_per_leg_recent: float
    r180_per_visit: float
    r140_per_leg: float
    r100_per_leg: float
    avg_win_darts: float
    le15_per_won_leg: float
    opp_avg_3da: float
    raw_matches: list[PlayerAppearance] = field(default_factory=list, repr=False)


def _days_between(d1: str, d2: str) -> int:
    try:
        dt1 = datetime.strptime(d1[:10], "%Y-%m-%d")
        dt2 = datetime.strptime(d2[:10], "%Y-%m-%d")
        return max(0, (dt2 - dt1).days)
    except (ValueError, TypeError):
        return 30


def _shrink_rate(
    successes: float,
    trials: float,
    prior_mean: float,
    prior_strength: float,
) -> float:
    """Empirical Bayes Beta-Binomial posterior mean."""
    if trials <= 0:
        return prior_mean
    return (successes + prior_strength * prior_mean) / (trials + prior_strength)


def _shrink_avg(
    weighted_sum: float,
    weight_total: float,
    prior_mean: float,
    prior_strength: float,
) -> float:
    """Shrink weighted continuous metric (3DA, Fir9, win darts) toward tour mean."""
    if weight_total <= 0:
        return prior_mean
    return (weighted_sum + prior_strength * prior_mean) / (weight_total + prior_strength)


def extract_appearances(matches: list[dict[str, Any]]) -> list[tuple[dict[str, Any], PlayerAppearance, PlayerAppearance]]:
    """Convert raw match dicts into sorted chronological (match, home_app, away_app) tuples."""
    ordered = sorted(
        matches,
        key=lambda m: (
            m.get("match_date") or "9999-9-99",
            m.get("match_datetime") or "9999-99-99 00:00:00",
            -(m.get("round_order") or 999),
            m["match_id"],
        ),
    )
    out = []
    for m in ordered:
        apps: dict[str, PlayerAppearance] = {}
        for side in ("home", "away"):
            opp_side = "away" if side == "home" else "home"
            p = m[side]
            opp = m[opp_side]
            t140 = (p.get("tons_140_159") or 0) + (p.get("tons_160_179") or 0) + (p.get("c180") or 0)
            apps[side] = PlayerAppearance(
                match_date=m["match_date"],
                match_datetime=m.get("match_datetime") or f"{m['match_date']} 00:00:00",
                round_order=m.get("round_order") or 999,
                match_id=m["match_id"],
                opponent=opp["name"],
                won_match=1 if m["winner_side"] == side else 0,
                legs_won=p["legs"],
                legs_lost=opp["legs"],
                total_legs=m["total_legs"],
                three_da=float(p["3da"]),
                fir9=float(p["fir9"]) if p.get("fir9") is not None else None,
                cod=int(p.get("cod") or 0),
                coo=int(p.get("coo") or 0),
                legs_started=int(p.get("legs_started") or 0),
                legs_won_on_throw=int(p.get("legs_won_on_throw") or 0),
                legs_against_throw=int(p.get("legs_against_throw") or 0),
                legs_broken=int(p.get("legs_broken") or 0),
                c180=int(p.get("c180") or 0),
                t140_plus=int(t140),
                t100_plus=int(p.get("tons_100_plus_count") or 0),
                darts_01=int(p["darts_01"]) if p.get("darts_01") is not None else None,
                avg_win_darts=float(p["avg_win_darts"]) if p.get("avg_win_darts") is not None else None,
                legs_won_le15=int(p.get("legs_won_le15") or 0),
            )
        out.append((m, apps["home"], apps["away"]))
    return out


class ZeroLookaheadProfiler:
    """
    Maintains chronological history and computes strictly lagged PlayerProfile
    and TourBaseline snapshots for walk-forward evaluation or live matchday inference.
    """

    def __init__(
        self,
        half_life_days: float = 75.0,
        recent_n: int = 12,
        elo_k: float = 20.0,
    ) -> None:
        self.half_life_days = half_life_days
        self.recent_n = recent_n
        self.elo_k = elo_k
        self.player_history: dict[str, list[tuple[PlayerAppearance, float]]] = defaultdict(list)
        # Elo initialized at 1500.0 for all players
        self.elos: dict[str, float] = defaultdict(lambda: 1500.0)
        # Running cumulative tour sums for zero-lookahead league baseline
        self._tour_legs = 0
        self._tour_started = 0
        self._tour_won_throw = 0
        self._tour_against = 0
        self._tour_broken = 0
        self._tour_cod = 0
        self._tour_coo = 0
        self._tour_3da_sum = 0.0
        self._tour_3da_w = 0.0
        self._tour_fir9_sum = 0.0
        self._tour_fir9_w = 0.0
        self._tour_180 = 0
        self._tour_visits = 0.0
        self._tour_140 = 0
        self._tour_100 = 0

    def tour_baseline(self) -> dict[str, float]:
        """Compute current Tour average shrunk softly to conservative prior early on."""
        b = dict(DEFAULT_TOUR_BASELINE)
        if self._tour_started > 0:
            b["hold_pct"] = _shrink_rate(self._tour_won_throw, self._tour_started, DEFAULT_TOUR_BASELINE["hold_pct"], 200.0)
        if self._tour_against > 0:
            b["break_pct"] = _shrink_rate(self._tour_broken, self._tour_against, DEFAULT_TOUR_BASELINE["break_pct"], 200.0)
        if self._tour_coo > 0:
            b["coe"] = _shrink_rate(self._tour_cod, self._tour_coo, DEFAULT_TOUR_BASELINE["coe"], 150.0)
        if self._tour_3da_w > 0:
            b["three_da"] = _shrink_avg(self._tour_3da_sum, self._tour_3da_w, DEFAULT_TOUR_BASELINE["three_da"], 15.0)
        if self._tour_fir9_w > 0:
            b["fir9"] = _shrink_avg(self._tour_fir9_sum, self._tour_fir9_w, DEFAULT_TOUR_BASELINE["fir9"], 15.0)
        if self._tour_legs > 0:
            # Match legs counted twice across home + away appearances -> normalize per player-leg
            player_legs = self._tour_legs
            b["r180_per_leg"] = _shrink_avg(float(self._tour_180), float(player_legs), DEFAULT_TOUR_BASELINE["r180_per_leg"], 200.0)
            b["r140_per_leg"] = _shrink_avg(float(self._tour_140), float(player_legs), DEFAULT_TOUR_BASELINE["r140_per_leg"], 200.0)
            b["r100_per_leg"] = _shrink_avg(float(self._tour_100), float(player_legs), DEFAULT_TOUR_BASELINE["r100_per_leg"], 200.0)
        if self._tour_visits > 0:
            b["r180_per_visit"] = _shrink_avg(float(self._tour_180), self._tour_visits, DEFAULT_TOUR_BASELINE["r180_per_visit"], 1000.0)
        return b

    def ingest_day_batch(self, batch: list[tuple[dict[str, Any], PlayerAppearance, PlayerAppearance]]) -> None:
        """
        Update player histories and Elos AFTER predictions for a day/event batch are emitted.
        Using day-level batches preserves strict prev_date < target_date zero-lookahead.
        """
        for _m, h_app, a_app in batch:
            # Record opponent's pre-match 3DA / rating context for SOS insight
            h_opp_3da = a_app.three_da
            a_opp_3da = h_app.three_da
            self.player_history[_m["home"]["name"]].append((h_app, h_opp_3da))
            self.player_history[_m["away"]["name"]].append((a_app, a_opp_3da))

            # Update tour aggregates
            for app in (h_app, a_app):
                self._tour_legs += app.total_legs
                self._tour_started += app.legs_started
                self._tour_won_throw += app.legs_won_on_throw
                self._tour_against += app.legs_against_throw
                self._tour_broken += app.legs_broken
                self._tour_cod += app.cod
                self._tour_coo += app.coo
                self._tour_3da_sum += app.three_da * app.total_legs
                self._tour_3da_w += app.total_legs
                if app.fir9 is not None:
                    self._tour_fir9_sum += app.fir9 * app.total_legs
                    self._tour_fir9_w += app.total_legs
                self._tour_180 += app.c180
                self._tour_140 += app.t140_plus
                self._tour_100 += app.t100_plus
                visits = (app.darts_01 / 3.0) if app.darts_01 else (app.total_legs * 5.4)
                self._tour_visits += visits

            # Update Elo sequentially within batch in chronological round order
            h_name = _m["home"]["name"]
            a_name = _m["away"]["name"]
            r_h = self.elos[h_name]
            r_a = self.elos[a_name]
            exp_h = 1.0 / (1.0 + 10.0 ** ((r_a - r_h) / 400.0))
            actual_h = 1.0 if h_app.won_match else 0.0
            # Margin-of-victory dampened Elo multiplier (prevents overreacting to 6-0 vs 6-5)
            leg_diff = abs(h_app.legs_won - a_app.legs_won)
            mov_mult = 0.75 + 0.12 * min(leg_diff, 6)
            delta = self.elo_k * mov_mult * (actual_h - exp_h)
            self.elos[h_name] = r_h + delta
            self.elos[a_name] = r_a - delta

    def build_profile(self, player_name: str, as_of_date: str) -> PlayerProfile:
        """Compute time-decayed, Bayesian-shrunk pre-match PlayerProfile as of as_of_date."""
        base = self.tour_baseline()
        hist = self.player_history.get(player_name, [])
        # Guard against any inadvertent non-strict date leakage
        hist = [(app, opp_3da) for app, opp_3da in hist if app.match_date < as_of_date]

        if not hist:
            return PlayerProfile(
                name=player_name,
                matches_played=0,
                legs_played=0,
                win_rate=0.50,
                elo=1500.0,
                three_da=base["three_da"],
                three_da_recent=base["three_da"],
                fir9=base["fir9"],
                fir9_recent=base["fir9"],
                fir9_3da_gap=base["fir9"] - base["three_da"],
                coe=base["coe"],
                coe_recent=base["coe"],
                hold_pct=base["hold_pct"],
                hold_pct_recent=base["hold_pct"],
                break_pct=base["break_pct"],
                break_pct_recent=base["break_pct"],
                r180_per_leg=base["r180_per_leg"],
                r180_per_leg_recent=base["r180_per_leg"],
                r180_per_visit=base["r180_per_visit"],
                r140_per_leg=base["r140_per_leg"],
                r100_per_leg=base["r100_per_leg"],
                avg_win_darts=base["avg_win_darts"],
                le15_per_won_leg=0.48,
                opp_avg_3da=base["three_da"],
                raw_matches=[],
            )

        ln2 = math.log(2.0)
        hl = max(self.half_life_days, 1.0)

        w_match_sum = 0.0
        w_win_sum = 0.0
        w_leg_sum = 0.0
        w_3da_sum = 0.0
        w_fir9_sum = 0.0
        w_fir9_legs = 0.0
        w_cod = 0.0
        w_coo = 0.0
        w_won_throw = 0.0
        w_started = 0.0
        w_broken = 0.0
        w_against = 0.0
        w_180 = 0.0
        w_visits = 0.0
        w_140 = 0.0
        w_100 = 0.0
        w_win_darts_sum = 0.0
        w_legs_won = 0.0
        w_le15 = 0.0
        w_opp_3da = 0.0

        total_legs_played = 0

        for app, opp_3da in hist:
            days = _days_between(app.match_date, as_of_date)
            decay = math.exp(-ln2 * days / hl)
            w_leg = decay * app.total_legs
            total_legs_played += app.total_legs

            w_match_sum += decay
            w_win_sum += decay * app.won_match
            w_leg_sum += w_leg
            w_3da_sum += w_leg * app.three_da
            w_opp_3da += w_leg * opp_3da
            if app.fir9 is not None:
                w_fir9_sum += w_leg * app.fir9
                w_fir9_legs += w_leg

            w_cod += decay * app.cod
            w_coo += decay * app.coo
            w_won_throw += decay * app.legs_won_on_throw
            w_started += decay * app.legs_started
            w_broken += decay * app.legs_broken
            w_against += decay * app.legs_against_throw
            w_180 += decay * app.c180
            w_140 += decay * app.t140_plus
            w_100 += decay * app.t100_plus

            visits = (app.darts_01 / 3.0) if app.darts_01 else (app.total_legs * 5.4)
            w_visits += decay * visits

            if app.legs_won > 0 and app.avg_win_darts is not None:
                w_win_darts_sum += decay * app.avg_win_darts * app.legs_won
                w_legs_won += decay * app.legs_won
                w_le15 += decay * app.legs_won_le15

        # Recent L{recent_n} matches (unweighted across last N matches, shrunk mildly)
        rec = [app for app, _ in hist[-self.recent_n:]]
        r_legs = sum(a.total_legs for a in rec)
        r_3da = _shrink_avg(sum(a.three_da * a.total_legs for a in rec), r_legs, base["three_da"], 25.0)
        r_fir9_items = [a for a in rec if a.fir9 is not None]
        r_fir9_legs = sum(a.total_legs for a in r_fir9_items)
        r_fir9 = _shrink_avg(sum((a.fir9 or 0.0) * a.total_legs for a in r_fir9_items), r_fir9_legs, base["fir9"], 25.0)
        r_coe = _shrink_rate(sum(a.cod for a in rec), sum(a.coo for a in rec), base["coe"], 45.0)
        r_hold = _shrink_rate(sum(a.legs_won_on_throw for a in rec), sum(a.legs_started for a in rec), base["hold_pct"], 25.0)
        r_break = _shrink_rate(sum(a.legs_broken for a in rec), sum(a.legs_against_throw for a in rec), base["break_pct"], 25.0)
        r_180_leg = _shrink_avg(sum(a.c180 for a in rec), r_legs, base["r180_per_leg"], 25.0)

        # Full Bayesian shrunk season rates
        three_da = _shrink_avg(w_3da_sum, w_leg_sum, base["three_da"], 30.0)
        fir9 = _shrink_avg(w_fir9_sum, w_fir9_legs, base["fir9"], 30.0)
        coe = _shrink_rate(w_cod, w_coo, base["coe"], 65.0)
        hold_pct = _shrink_rate(w_won_throw, w_started, base["hold_pct"], 35.0)
        break_pct = _shrink_rate(w_broken, w_against, base["break_pct"], 35.0)
        r180_per_leg = _shrink_avg(w_180, w_leg_sum, base["r180_per_leg"], 35.0)
        r180_per_visit = _shrink_avg(w_180, w_visits, base["r180_per_visit"], 180.0)
        r140_per_leg = _shrink_avg(w_140, w_leg_sum, base["r140_per_leg"], 35.0)
        r100_per_leg = _shrink_avg(w_100, w_leg_sum, base["r100_per_leg"], 35.0)
        avg_win_darts = _shrink_avg(w_win_darts_sum, w_legs_won, base["avg_win_darts"], 15.0)
        le15_rate = _shrink_rate(w_le15, w_legs_won, 0.48, 18.0)

        return PlayerProfile(
            name=player_name,
            matches_played=len(hist),
            legs_played=total_legs_played,
            win_rate=_shrink_rate(w_win_sum, w_match_sum, 0.50, 4.0),
            elo=self.elos[player_name],
            three_da=three_da,
            three_da_recent=r_3da,
            fir9=fir9,
            fir9_recent=r_fir9,
            fir9_3da_gap=fir9 - three_da,
            coe=coe,
            coe_recent=r_coe,
            hold_pct=hold_pct,
            hold_pct_recent=r_hold,
            break_pct=break_pct,
            break_pct_recent=r_break,
            r180_per_leg=r180_per_leg,
            r180_per_leg_recent=r_180_leg,
            r180_per_visit=r180_per_visit,
            r140_per_leg=r140_per_leg,
            r100_per_leg=r100_per_leg,
            avg_win_darts=avg_win_darts,
            le15_per_won_leg=le15_rate,
            opp_avg_3da=_shrink_avg(w_opp_3da, w_leg_sum, base["three_da"], 30.0),
            raw_matches=[app for app, _ in hist],
        )


def group_by_event_date(
    ordered_tuples: list[tuple[dict[str, Any], PlayerAppearance, PlayerAppearance]],
) -> list[tuple[str, list[tuple[dict[str, Any], PlayerAppearance, PlayerAppearance]]]]:
    """Group sorted appearances by match_date for strict zero-lookahead walk-forward stepping."""
    by_date: dict[str, list[tuple[dict[str, Any], PlayerAppearance, PlayerAppearance]]] = defaultdict(list)
    for item in ordered_tuples:
        by_date[item[0]["match_date"]].append(item)
    return sorted(by_date.items(), key=lambda kv: kv[0])
