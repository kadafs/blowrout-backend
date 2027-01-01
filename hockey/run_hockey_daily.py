"""
Automated Daily USA & Canada Ice Hockey Prediction & Grading Runner (NHL, AHL, PWHL).

Pipeline:
  1. Incrementally syncs NHL (NHL Web API + MoneyPuck xG), AHL & PWHL (HockeyTech),
     plus upcoming live bookmaker lines from TheOddsAPI (credit-cached).
  2. Builds data/hockey/hockey_power_rankings.json (zero-lookahead H-Index ratings).
  3. Emits data/hockey/hockey_daily_predictions.json containing:
       - Upcoming fixtures (today..+N days) with consensus Fair ML, Reg 60m (3-Way),
         Totals O/U (5.5 / 6.5 / 4.5), Pucklines (-1.5 / +1.5), 1P O/U 1.5, BTTS 2+,
         matched sportsbook odds, EV% edges, and Kelly stakes.
       - Multi-market zero-lookahead graded recap across recent completed match days.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sys
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.quant.ev_scanner import (
    derive_team_totals,
    lookup_grid_ou,
    pick_balanced_ou_line,
    scan_consensus_market,
    select_clean_top_play,
)
from hockey.export_ratings import build_latest_hockey_profiler, export_power_rankings
from hockey.fetch_hockey import DATA_DIR, match_odds_to_fixture, sync_all_leagues
from hockey.poisson_mc_hockey import predict_hockey_consensus
from hockey.team_profiles import ZeroLookaheadHockeyProfiler, extract_hockey_appearances, group_by_match_date

DAILY_OUT_PATH = DATA_DIR / "hockey_daily_predictions.json"
SIBLING_PUBLIC_DIR = ROOT.parent / "Sports Analytics" / "public" / "data" / "hockey"


def _ev_calc(prob: float | None, odd: float | None) -> dict[str, Any] | None:
    if prob is None or odd is None or odd <= 1.01 or prob <= 0.0:
        return None
    implied = 1.0 / odd
    ev_pct = (prob * odd - 1.0) * 100.0
    b = odd - 1.0
    kelly_full = max(0.0, (prob * odd - 1.0) / b) if b > 0 else 0.0
    q_kelly_pct = kelly_full * 0.25 * 100.0
    tier = "BET" if ev_pct >= 2.5 else ("LEAN" if ev_pct >= 0.5 else "PASS")
    return {
        "model_prob": round(prob, 4),
        "book_odd": round(odd, 3),
        "implied_prob": round(implied, 4),
        "ev_pct": round(ev_pct, 2),
        "q_kelly_pct": round(q_kelly_pct, 2),
        "tier": tier,
    }


def _dnp_ou_grid(totals_ou: dict[str, dict[str, float]]) -> dict[str, dict[str, float]]:
    return {
        k: {
            "over": float(v.get("over_dnp", v["over"])),
            "under": float(v.get("under_dnp", v["under"])),
        }
        for k, v in (totals_ou or {}).items()
    }


def _evaluate_best_market_edges(
    consensus: dict[str, Any],
    home_label: str,
    away_label: str,
    odds: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    if not odds:
        return []
    edges: list[dict[str, Any]] = []
    tot_dnp = _dnp_ou_grid(consensus["totals_ou"])
    reg = consensus["reg_60m"]
    pl = consensus["puckline"]

    # Prefer multi-book consensus scanning when Flashscore quote lists exist (stale/outlier protected)
    h2h_q = odds.get("h2h_quotes") or []
    if h2h_q:
        edges.extend(scan_consensus_market(
            [f"ML {home_label}", f"ML {away_label}"],
            [consensus["p_home_win"], consensus["p_away_win"]],
            h2h_q,
        ))
    else:
        for lbl, p, o in (
            (f"ML {home_label}", consensus["p_home_win"], odds.get("ml_home_odd")),
            (f"ML {away_label}", consensus["p_away_win"], odds.get("ml_away_odd")),
        ):
            ev = _ev_calc(p, o)
            if ev:
                edges.append({"market": lbl, **ev})

    reg_q = odds.get("reg_quotes") or []
    if reg_q:
        edges.extend(scan_consensus_market(
            [f"Reg {home_label}", "Reg Draw", f"Reg {away_label}"],
            [reg["home"], reg["draw"], reg["away"]],
            reg_q,
        ))
    else:
        for lbl, p, o in (
            (f"Reg {home_label}", reg["home"], odds.get("reg_home_odd")),
            ("Reg Draw", reg["draw"], odds.get("reg_draw_odd")),
            (f"Reg {away_label}", reg["away"], odds.get("reg_away_odd")),
        ):
            ev = _ev_calc(p, o)
            if ev:
                edges.append({"market": lbl, **ev})

    dc_q = odds.get("dc_quotes") or []
    if dc_q:
        edges.extend(scan_consensus_market(
            [f"DC 1X ({home_label})", f"DC X2 ({away_label})", "DC 12"],
            [reg["home"] + reg["draw"], reg["away"] + reg["draw"], reg["home"] + reg["away"]],
            dc_q,
        ))

    tot_line = odds.get("total_line")
    if tot_line is not None:
        ou_entry = lookup_grid_ou(tot_dnp, tot_line)
        tot_q = odds.get("total_quotes") or []
        if ou_entry:
            if tot_q:
                edges.extend(scan_consensus_market(
                    [f"Total Over {tot_line}", f"Total Under {tot_line}"],
                    [ou_entry["over"], ou_entry["under"]],
                    tot_q,
                ))
            else:
                for lbl, p, o in (
                    (f"Total Over {tot_line}", ou_entry["over"], odds.get("total_over_odd")),
                    (f"Total Under {tot_line}", ou_entry["under"], odds.get("total_under_odd")),
                ):
                    ev = _ev_calc(p, o)
                    if ev:
                        edges.append({"market": lbl, **ev})

    pl_pt = odds.get("puckline_home")
    if pl_pt is not None:
        p_h = p_a = None
        if abs(float(pl_pt) - (-1.5)) < 1e-6:
            p_h, p_a = pl["home_-1.5"], pl["away_+1.5"]
        elif abs(float(pl_pt) - 1.5) < 1e-6:
            p_h, p_a = pl["home_+1.5"], pl["away_-1.5"]
        elif abs(float(pl_pt) - (-2.5)) < 1e-6 and "home_-2.5" in pl:
            p_h, p_a = pl["home_-2.5"], 1.0 - pl["home_-2.5"]
        elif abs(float(pl_pt) - 2.5) < 1e-6 and "away_-2.5" in pl:
            p_a, p_h = pl["away_-2.5"], 1.0 - pl["away_-2.5"]
        if p_h is not None and p_a is not None:
            sp_q = odds.get("spread_quotes") or []
            lbl_h = f"{home_label} {float(pl_pt):+.1f}"
            lbl_a = f"{away_label} {-float(pl_pt):+.1f}"
            if sp_q:
                edges.extend(scan_consensus_market([lbl_h, lbl_a], [p_h, p_a], sp_q))
            else:
                for lbl, p, o in (
                    (lbl_h, p_h, odds.get("puckline_home_odd")),
                    (lbl_a, p_a, odds.get("puckline_away_odd")),
                ):
                    ev = _ev_calc(p, o)
                    if ev:
                        edges.append({"market": lbl, **ev})

    p1_line = odds.get("p1_total_line")
    p1_q = odds.get("p1_total_quotes") or []
    if p1_line is not None and p1_q:
        p1_entry = lookup_grid_ou(consensus["p1_ou"], p1_line)
        if p1_entry:
            edges.extend(scan_consensus_market(
                [f"1P Over {p1_line}", f"1P Under {p1_line}"],
                [p1_entry["over"], p1_entry["under"]],
                p1_q,
            ))

    edges.sort(key=lambda e: -float(e.get("ev_pct") or -999.0))
    return edges


def _profile_snapshot(prof) -> dict[str, Any]:
    gl = prof.default_goalie
    return {
        "matches_played": prof.matches_played,
        "elo": prof.elo,
        "pts_pct": round(prof.pts_pct * 100.0, 1),
        "att_reg": round(prof.att_reg, 2),
        "def_reg": round(prof.def_reg, 2),
        "xgf": round(prof.xgf_rate, 2),
        "xga": round(prof.xga_rate, 2),
        "shot_share": prof.shot_share,
        "pp_pct": round(prof.pp_pct * 100.0, 1),
        "pk_pct": round(prof.pk_pct * 100.0, 1),
        "is_b2b": prof.is_b2b,
        "days_rest": prof.days_rest,
        "goalie": {
            "name": gl.name,
            "save_pct": round(gl.save_pct * 100.0, 2),
            "gsax_per_60": gl.gsax_per_60,
            "starts": gl.starts,
        } if gl else None,
    }


def _compact_card(
    match_id: str,
    league: str,
    match_date: str,
    start_time_utc: str,
    status: str,
    home_code: str,
    home_name: str,
    away_code: str,
    away_name: str,
    hp,
    ap,
    pred: dict[str, Any],
    odds: dict[str, Any] | None = None,
    actual: dict[str, Any] | None = None,
) -> dict[str, Any]:
    c = pred["consensus"]
    an = pred["analytic"]
    mc = pred["monte_carlo"]
    edges = _evaluate_best_market_edges(c, home_name, away_name, odds)
    min_mp = min(getattr(hp, "matches_played", 0) or 0, getattr(ap, "matches_played", 0) or 0)
    if odds and odds.get("source") == "flashscore_odds":
        top_play = select_clean_top_play(edges, min_matches=min_mp)
    else:
        top_play = next(
            (e for e in edges if min_mp >= 5 and 2.5 <= e["ev_pct"] <= 35.0 and 1.25 <= e["book_odd"] <= 4.0),
            None,
        )

    tot_dnp = _dnp_ou_grid(c["totals_ou"])
    bal_tot_ln, bal_tot_p = pick_balanced_ou_line(tot_dnp)
    bal_p1_ln, bal_p1_p = pick_balanced_ou_line(c["p1_ou"])
    mkt_tot = odds.get("total_line") if odds else None
    mkt_sp = odds.get("puckline_home") if odds else None
    tt_ot = derive_team_totals(c["team_totals_ou"]["incl_ot"], market_total=mkt_tot, market_spread=mkt_sp)
    tt_reg = derive_team_totals(c["team_totals_ou"]["reg_60m"], market_total=mkt_tot, market_spread=mkt_sp)

    card: dict[str, Any] = {
        "match_id": match_id,
        "league": league,
        "match_date": match_date,
        "start_time_utc": start_time_utc,
        "status": status,
        "home_team": home_code,
        "home_name": home_name,
        "away_team": away_code,
        "away_name": away_name,
        "pick": c["pick"],
        "pick_side": c["pick_side"],
        "alignment": c["alignment"],
        "p_home_win": c["p_home_win"],
        "p_away_win": c["p_away_win"],
        "p_home_analytic": an["p_home_win"],
        "p_home_mc": mc["p_home_win"],
        "fair_odds_home": c["fair_odds_home"],
        "fair_odds_away": c["fair_odds_away"],
        "reg_60m": c["reg_60m"],
        "expected_home_goals": c["expected_home_goals"],
        "expected_away_goals": c["expected_away_goals"],
        "expected_total_goals": c["expected_total_goals"],
        "expected_p1_total": c["expected_p1_total"],
        "fair_lines": {
            "total_goals": bal_tot_ln,
            "total_goals_probs": bal_tot_p,
            "p1_total": bal_p1_ln,
            "p1_total_probs": bal_p1_p,
            **tt_ot,
            "reg_60m": tt_reg,
        },
        "puckline": c["puckline"],
        "totals_ou": c["totals_ou"],
        "team_totals_ou": c["team_totals_ou"],
        "p1_ou": c["p1_ou"],
        "btts_2plus": c["btts_2plus"],
        "profiles": {
            "home": _profile_snapshot(hp),
            "away": _profile_snapshot(ap),
        },
        "odds_source": odds.get("source") if odds else None,
        "market_total": round(float(mkt_tot), 2) if mkt_tot is not None else None,
        "market_spread": round(float(mkt_sp), 2) if mkt_sp is not None else None,
        "market_odds": odds,
        "ev_edges": edges[:8],
        "top_play": top_play,
    }
    if actual is not None:
        card["actual"] = actual
    return card


def build_daily_predictions(
    daily_only: bool = False,
    days_ahead: int = 3,
    mc_sims: int = 8000,
    refresh_mp: bool = False,
    skip_odds: bool = False,
    refresh_odds: bool = False,
    graded_lookback_days: int = 3,
    include_euro: bool = True,
    backfill_euro: bool = False,
) -> dict[str, Any]:
    matches, upcoming_raw, odds_map = sync_all_leagues(
        daily_only=daily_only,
        days_ahead=days_ahead,
        refresh_mp=refresh_mp,
        skip_odds=skip_odds,
        refresh_odds=refresh_odds,
        include_euro=include_euro,
        backfill_euro=backfill_euro,
    )

    rankings_payload = export_power_rankings()
    profiler_now, _, cutoff_now = build_latest_hockey_profiler()

    # Track scheduled dates in upcoming_raw so Day+1 games know if a team played Day+0 (B2B)
    scheduled_dates_by_team: dict[tuple[str, str], set[str]] = {}
    for u in upcoming_raw:
        lg = u["league"]
        md = u["match_date"]
        scheduled_dates_by_team.setdefault((lg, u["home_team"]), set()).add(md)
        scheduled_dates_by_team.setdefault((lg, u["away_team"]), set()).add(md)

    upcoming_cards: list[dict[str, Any]] = []
    for u in upcoming_raw:
        lg = u["league"]
        m_date = u["match_date"]
        prof_cutoff = max(cutoff_now, m_date)
        base = profiler_now.league_baseline(lg)

        h_gl_hint = (u.get("home_goalie_hint") or {}).get("starter_goalie_id") or None
        a_gl_hint = (u.get("away_goalie_hint") or {}).get("starter_goalie_id") or None

        hp = profiler_now.build_profile(lg, u["home_team"], prof_cutoff, assigned_goalie_key=h_gl_hint)
        ap = profiler_now.build_profile(lg, u["away_team"], prof_cutoff, assigned_goalie_key=a_gl_hint)

        # Also flag B2B if team has a scheduled upcoming game on (match_date - 1 day)
        prev_day = (datetime.strptime(m_date, "%Y-%m-%d").toordinal() - 1)
        prev_day_str = datetime.fromordinal(prev_day).strftime("%Y-%m-%d")
        if not hp.is_b2b and prev_day_str in scheduled_dates_by_team.get((lg, u["home_team"]), set()):
            hp.is_b2b = True
            hp.days_rest = 1
        if not ap.is_b2b and prev_day_str in scheduled_dates_by_team.get((lg, u["away_team"]), set()):
            ap.is_b2b = True
            ap.days_rest = 1

        pred = predict_hockey_consensus(hp, ap, match_id=u["match_id"], baseline=base, n_sims=mc_sims)

        odds = match_odds_to_fixture(
            odds_map,
            lg,
            u["home_name"],
            u["away_name"],
            u.get("start_time_utc", ""),
            m_date,
            match_id=u["match_id"],
        )
        upcoming_cards.append(
            _compact_card(
                match_id=u["match_id"],
                league=lg,
                match_date=m_date,
                start_time_utc=u.get("start_time_utc", ""),
                status=u.get("status", "FUT"),
                home_code=u["home_team"],
                home_name=u["home_name"],
                away_code=u["away_team"],
                away_name=u["away_name"],
                hp=hp,
                ap=ap,
                pred=pred,
                odds=odds,
            )
        )

    # Zero-lookahead graded recap of the most recent completed game dates
    ordered = extract_hockey_appearances(matches)
    batches = group_by_match_date(ordered)
    target_dates = [d for d, _ in batches[-graded_lookback_days:]] if batches else []
    target_set = set(target_dates)

    profiler_eval = ZeroLookaheadHockeyProfiler()
    recent_cards: list[dict[str, Any]] = []
    for d, batch in batches:
        if d in target_set:
            for m, h_app, a_app in batch:
                lg = m["league"]
                hp = profiler_eval.build_profile(lg, h_app.team, d, assigned_goalie_key=None)
                ap = profiler_eval.build_profile(lg, a_app.team, d, assigned_goalie_key=None)
                base = profiler_eval.league_baseline(lg)
                pred = predict_hockey_consensus(hp, ap, match_id=m["match_id"], baseline=base, n_sims=mc_sims)
                c = pred["consensus"]

                fin_h, fin_a = h_app.final_gf, a_app.final_gf
                reg_h, reg_a = h_app.reg_gf, a_app.reg_gf
                tot = fin_h + fin_a
                p1_tot = h_app.p1_gf + a_app.p1_gf
                winner_side = "home" if fin_h > fin_a else "away"
                reg_pick = max(("home", "draw", "away"), key=lambda k: c["reg_60m"][k])
                reg_actual = "home" if reg_h > reg_a else ("draw" if reg_h == reg_a else "away")

                o55_pick_over = c["totals_ou"]["5.5"]["over"] >= 0.5
                p1_pick_over = c["p1_ou"]["1.5"]["over"] >= 0.5
                # Grade the true ML underdog +1.5 puckline (not max(+1.5), which selects the favorite)
                dog_pl_side = "away_+1.5" if c["p_home_win"] >= 0.5 else "home_+1.5"
                dog_pl_hit = (fin_a + 1.5 > fin_h) if dog_pl_side == "away_+1.5" else (fin_h + 1.5 > fin_a)

                recent_cards.append(
                    _compact_card(
                        match_id=m["match_id"],
                        league=lg,
                        match_date=d,
                        start_time_utc=m.get("start_time_utc", ""),
                        status="FINAL",
                        home_code=h_app.team,
                        home_name=(m.get("home") or {}).get("team_name", h_app.team),
                        away_code=a_app.team,
                        away_name=(m.get("away") or {}).get("team_name", a_app.team),
                        hp=hp,
                        ap=ap,
                        pred=pred,
                        actual={
                            "home_goals": fin_h,
                            "away_goals": fin_a,
                            "reg_home": reg_h,
                            "reg_away": reg_a,
                            "p1_total": p1_tot,
                            "total_goals": tot,
                            "outcome_type": m.get("outcome_type", "REG"),
                            "winner_side": winner_side,
                            "ml_correct": c["pick_side"] == winner_side,
                            "reg_correct": reg_pick == reg_actual,
                            "ou55_correct": (tot > 5.5) if o55_pick_over else (tot < 5.5),
                            "p1_15_correct": (p1_tot > 1.5) if p1_pick_over else (p1_tot < 1.5),
                            "dog_pl15_hit": dog_pl_hit,
                        },
                    )
                )
        profiler_eval.ingest_day_batch(batch)

    recent_cards.sort(key=lambda c: (c["match_date"], c.get("start_time_utc", "")), reverse=True)
    eval_rec = [c for c in recent_cards if min(c["profiles"]["home"]["matches_played"], c["profiles"]["away"]["matches_played"]) >= 5]
    n_eval = len(eval_rec)
    strong_rec = [c for c in eval_rec if c["alignment"] == "STRONG"]

    def _tt_eval(settle, line, direction, threshold):
        hits = [
            (
                c["actual"][f"{side}_goals" if settle == "incl_ot" else f"reg_{side}"] > float(line)
                if direction == "over"
                else c["actual"][f"{side}_goals" if settle == "incl_ot" else f"reg_{side}"] < float(line)
            )
            for c in eval_rec
            for side in ("home", "away")
            if c["team_totals_ou"][settle][side][line][direction] >= threshold
        ]
        return len(hits), (round(100.0 * sum(1 for h in hits if h) / len(hits), 1) if hits else None)

    tt_o15_85_n, tt_o15_85_pct = _tt_eval("incl_ot", "1.5", "over", 0.85)
    tt_o25_65_n, tt_o25_65_pct = _tt_eval("incl_ot", "2.5", "over", 0.65)
    tt_u25_60_n, tt_u25_60_pct = _tt_eval("incl_ot", "2.5", "under", 0.60)
    tt_u35_70_n, tt_u35_70_pct = _tt_eval("incl_ot", "3.5", "under", 0.70)
    tt_u35_80_n, tt_u35_80_pct = _tt_eval("incl_ot", "3.5", "under", 0.80)
    tt_reg_o15_85_n, tt_reg_o15_85_pct = _tt_eval("reg_60m", "1.5", "over", 0.85)
    tt_reg_o25_65_n, tt_reg_o25_65_pct = _tt_eval("reg_60m", "2.5", "over", 0.65)
    tt_reg_u25_60_n, tt_reg_u25_60_pct = _tt_eval("reg_60m", "2.5", "under", 0.60)
    tt_reg_u35_70_n, tt_reg_u35_70_pct = _tt_eval("reg_60m", "3.5", "under", 0.70)
    tt_reg_u35_80_n, tt_reg_u35_80_pct = _tt_eval("reg_60m", "3.5", "under", 0.80)
    o35_85_evals = [
        (c["actual"]["total_goals"] > 3.5)
        for c in eval_rec
        if c["totals_ou"]["3.5"]["over"] >= 0.85
    ]
    o45_78_evals = [
        (c["actual"]["total_goals"] > 4.5)
        for c in eval_rec
        if c["totals_ou"]["4.5"]["over"] >= 0.78
    ]
    dc_76_evals = [
        (
            (c["actual"]["reg_home"] >= c["actual"]["reg_away"])
            if (c["reg_60m"]["home"] + c["reg_60m"]["draw"]) >= (c["reg_60m"]["away"] + c["reg_60m"]["draw"])
            else (c["actual"]["reg_away"] >= c["actual"]["reg_home"])
        )
        for c in eval_rec
        if max(c["reg_60m"]["home"] + c["reg_60m"]["draw"], c["reg_60m"]["away"] + c["reg_60m"]["draw"]) >= 0.76
    ]
    btts2_60_evals = [
        (c["actual"]["home_goals"] >= 2 and c["actual"]["away_goals"] >= 2)
        for c in eval_rec
        if c["btts_2plus"] >= 0.60
    ]

    grade_summary = {
        "dates": target_dates,
        "evaluated": n_eval,
        "ml_correct": sum(1 for c in eval_rec if c["actual"]["ml_correct"]),
        "ml_accuracy_pct": round(100.0 * sum(1 for c in eval_rec if c["actual"]["ml_correct"]) / n_eval, 1) if n_eval else None,
        "strong_n": len(strong_rec),
        "strong_correct": sum(1 for c in strong_rec if c["actual"]["ml_correct"]),
        "strong_accuracy_pct": round(100.0 * sum(1 for c in strong_rec if c["actual"]["ml_correct"]) / len(strong_rec), 1) if strong_rec else None,
        "ou55_accuracy_pct": round(100.0 * sum(1 for c in eval_rec if c["actual"]["ou55_correct"]) / n_eval, 1) if n_eval else None,
        "p1_15_accuracy_pct": round(100.0 * sum(1 for c in eval_rec if c["actual"]["p1_15_correct"]) / n_eval, 1) if n_eval else None,
        "reg60_accuracy_pct": round(100.0 * sum(1 for c in eval_rec if c["actual"]["reg_correct"]) / n_eval, 1) if n_eval else None,
        "o35_85_n": len(o35_85_evals),
        "o35_85_accuracy_pct": round(100.0 * sum(1 for hit in o35_85_evals if hit) / len(o35_85_evals), 1) if o35_85_evals else None,
        "o45_78_n": len(o45_78_evals),
        "o45_78_accuracy_pct": round(100.0 * sum(1 for hit in o45_78_evals if hit) / len(o45_78_evals), 1) if o45_78_evals else None,
        "dc_76_n": len(dc_76_evals),
        "dc_76_accuracy_pct": round(100.0 * sum(1 for hit in dc_76_evals if hit) / len(dc_76_evals), 1) if dc_76_evals else None,
        "btts2_60_n": len(btts2_60_evals),
        "btts2_60_accuracy_pct": round(100.0 * sum(1 for hit in btts2_60_evals if hit) / len(btts2_60_evals), 1) if btts2_60_evals else None,
        "tt_o15_85_n": tt_o15_85_n,
        "tt_o15_85_accuracy_pct": tt_o15_85_pct,
        "tt_o25_65_n": tt_o25_65_n,
        "tt_o25_65_accuracy_pct": tt_o25_65_pct,
        "tt_u25_60_n": tt_u25_60_n,
        "tt_u25_60_accuracy_pct": tt_u25_60_pct,
        "tt_u35_70_n": tt_u35_70_n,
        "tt_u35_70_accuracy_pct": tt_u35_70_pct,
        "tt_u35_80_n": tt_u35_80_n,
        "tt_u35_80_accuracy_pct": tt_u35_80_pct,
        "tt_reg_o15_85_n": tt_reg_o15_85_n,
        "tt_reg_o15_85_accuracy_pct": tt_reg_o15_85_pct,
        "tt_reg_o25_65_n": tt_reg_o25_65_n,
        "tt_reg_o25_65_accuracy_pct": tt_reg_o25_65_pct,
        "tt_reg_u25_60_n": tt_reg_u25_60_n,
        "tt_reg_u25_60_accuracy_pct": tt_reg_u25_60_pct,
        "tt_reg_u35_70_n": tt_reg_u35_70_n,
        "tt_reg_u35_70_accuracy_pct": tt_reg_u35_70_pct,
        "tt_reg_u35_80_n": tt_reg_u35_80_n,
        "tt_reg_u35_80_accuracy_pct": tt_reg_u35_80_pct,
    }

    payload = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "total_matches_indexed": len(matches),
        "latest_match_date": rankings_payload.get("latest_match_date"),
        "upcoming_count": len(upcoming_cards),
        "recent_count": len(recent_cards),
        "grade_summary": grade_summary,
        "upcoming_matches": upcoming_cards,
        "recent_matches": recent_cards,
    }
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DAILY_OUT_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    if SIBLING_PUBLIC_DIR.parent.exists():
        SIBLING_PUBLIC_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy2(DAILY_OUT_PATH, SIBLING_PUBLIC_DIR / DAILY_OUT_PATH.name)
        rankings_src = DATA_DIR / "hockey_power_rankings.json"
        if rankings_src.exists():
            shutil.copy2(rankings_src, SIBLING_PUBLIC_DIR / rankings_src.name)
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Run daily NA & European Ice Hockey Engine")
    parser.add_argument("--daily", action="store_true", help="Incremental daily mode (current season only if archived)")
    parser.add_argument("--days-ahead", type=int, default=3, help="Days ahead to predict")
    parser.add_argument("--mc-sims", type=int, default=8000, help="Monte Carlo iterations per match")
    parser.add_argument("--refresh-mp", action="store_true", help="Force refresh MoneyPuck CSV")
    parser.add_argument("--skip-odds", action="store_true", help="Skip OddsAPI fetch")
    parser.add_argument("--refresh-odds", action="store_true", help="Force OddsAPI fetch")
    parser.add_argument("--no-euro", action="store_true", help="Skip European Tier A+B leagues")
    parser.add_argument("--backfill-euro", action="store_true", help="Run full-season Playwright Flashscore backfill for Euro leagues")
    args = parser.parse_args()

    out = build_daily_predictions(
        daily_only=args.daily,
        days_ahead=args.days_ahead,
        mc_sims=args.mc_sims,
        refresh_mp=args.refresh_mp,
        skip_odds=args.skip_odds,
        refresh_odds=args.refresh_odds,
        include_euro=not args.no_euro,
        backfill_euro=args.backfill_euro,
    )
    gs = out["grade_summary"]
    print(f"Upcoming ({out['upcoming_count']} fixtures) -> {DAILY_OUT_PATH.name}")
    print(f"Recent graded ({gs['evaluated']} eval over {gs['dates']}): ML={gs['ml_accuracy_pct']}% | STRONG={gs['strong_accuracy_pct']}% ({gs['strong_correct']}/{gs['strong_n']}) | O/U 5.5={gs['ou55_accuracy_pct']}% | 1P 1.5={gs['p1_15_accuracy_pct']}%")


if __name__ == "__main__":
    main()
