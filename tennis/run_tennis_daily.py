"""Daily ATP / WTA / Challenger Tennis Prediction Engine & Zero-Lookahead Grader."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import difflib
import json
from pathlib import Path
import shutil
import sys
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.quant.ev_scanner import (
    select_clean_top_play,
    build_market_fields,
    lookup_grid_hcp,
    lookup_grid_ou,
    pick_balanced_hcp_line,
    pick_balanced_ou_line,
    scan_consensus_market,
    slim_market_odds,
)
from tennis.export_ratings import build_latest_tennis_profiler, export_power_rankings
from tennis.fetch_tennis import normalize_player_name, sync_all_tennis
from tennis.monte_carlo_tennis import predict_tennis_consensus
from tennis.team_profiles import (
    ZeroLookaheadTennisProfiler,
    extract_tennis_appearances,
    group_by_match_date,
)
from tennis.top_down_tennis import BO3_GAME_LINES, BO5_GAME_LINES

DATA_DIR = ROOT / "data" / "tennis"
DAILY_OUT_PATH = DATA_DIR / "tennis_daily_predictions.json"
SIBLING_PUBLIC_DIR = ROOT.parent / "Sports Analytics" / "public" / "data" / "tennis"


def _match_odds_to_fixture(
    odds_map: dict[Any, dict[str, Any]],
    match_id: str,
    tour: str,
    home_player: str,
    away_player: str,
) -> dict[str, Any] | None:
    if not odds_map:
        return None
    if match_id and match_id in odds_map:
        return odds_map[match_id]
    pool = "WTA" if tour == "WTA" else "ATP"
    exact = odds_map.get((pool, home_player, away_player))
    if exact:
        return exact
    rev = odds_map.get((pool, away_player, home_player))
    if rev:
        # Swap sides cleanly when OddsAPI order differs from Flashscore bracket order
        swapped = dict(rev)
        swapped["h2h_quotes"] = [{"book": q["book"], "odds": [q["odds"][1], q["odds"][0]]} for q in (rev.get("h2h_quotes") or [])]
        swapped["spread_line"] = -rev["spread_line"] if rev.get("spread_line") is not None else None
        swapped["spread_quotes"] = [{"book": q["book"], "odds": [q["odds"][1], q["odds"][0]]} for q in (rev.get("spread_quotes") or [])]
        return swapped
    # Fuzzy surname fallback
    for k, v in odds_map.items():
        if not isinstance(k, tuple) or len(k) != 3:
            continue
        ot, oh, oa = k
        if ot != pool:
            continue
        sh = difflib.SequenceMatcher(None, home_player, oh).ratio()
        sa = difflib.SequenceMatcher(None, away_player, oa).ratio()
        if min(sh, sa) >= 0.78:
            return v
    return None


def _evaluate_tennis_edges(c: dict[str, Any], h_name: str, a_name: str, bo: int, odds: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not odds:
        return []
    edges: list[dict[str, Any]] = []
    h2h = odds.get("h2h_quotes") or []
    if h2h:
        edges.extend(scan_consensus_market([f"ML {h_name}", f"ML {a_name}"], [c["p_home_win"], c["p_away_win"]], h2h))
    tline = odds.get("total_line")
    tq = odds.get("total_quotes") or []
    if tline is not None and tq:
        entry = lookup_grid_ou(c["total_games_ou"], tline)
        if entry:
            edges.extend(scan_consensus_market([f"Over {tline} Games", f"Under {tline} Games"], [entry["over"], entry["under"]], tq))
    sline = odds.get("spread_line")
    sq = odds.get("spread_quotes") or []
    if sline is not None and sq:
        hcp = lookup_grid_hcp(c["game_handicaps"], sline)
        if hcp:
            edges.extend(scan_consensus_market([f"{h_name} {float(sline):+.1f}", f"{a_name} {-float(sline):+.1f}"], [hcp["home_cover"], hcp["away_cover"]], sq))
    set_ln = odds.get("sets_total_line")
    set_q = odds.get("sets_total_quotes") or []
    if set_ln is not None and set_q:
        sou = lookup_grid_ou(c["total_sets_ou"], set_ln)
        if sou:
            edges.extend(scan_consensus_market([f"Over {set_ln} Sets", f"Under {set_ln} Sets"], [sou["over"], sou["under"]], set_q))
    set_sp = odds.get("set_spread_line")
    set_sp_q = odds.get("set_spread_quotes") or []
    if set_sp is not None and set_sp_q:
        shcp = lookup_grid_hcp(c["set_handicaps"], set_sp)
        if shcp:
            edges.extend(scan_consensus_market([f"{h_name} {float(set_sp):+.1f} Sets", f"{a_name} {-float(set_sp):+.1f} Sets"], [shcp["home_cover"], shcp["away_cover"]], set_sp_q))
    s1_ln = odds.get("p1_total_line")
    s1_q = odds.get("p1_total_quotes") or []
    if s1_ln is not None and s1_q:
        s1ou = lookup_grid_ou(c["s1_totals_ou"], s1_ln)
        if s1ou:
            edges.extend(scan_consensus_market([f"S1 Over {s1_ln}", f"S1 Under {s1_ln}"], [s1ou["over"], s1ou["under"]], s1_q))
    edges.sort(key=lambda e: -float(e.get("ev_pct") or -999.0))
    return edges


def _profile_snapshot(prof) -> dict[str, Any]:
    return {
        "matches_played": prof.matches_played,
        "surface_matches": prof.surface_matches,
        "elo": prof.elo,
        "surface_elo": prof.surface_elo,
        "composite_elo": prof.composite_elo,
        "t_index": prof.t_index,
        "rank_official": prof.latest_rank,
        "win_pct": round(prof.win_pct * 100.0, 1),
        "surface_win_pct": round(prof.surface_win_pct * 100.0, 1),
        "hold_pct": round(prof.hold_pct * 100.0, 1),
        "break_pct": round(prof.break_pct * 100.0, 1),
        "spw": round(prof.spw * 100.0, 1),
        "rpw": round(prof.rpw * 100.0, 1),
        "ace_rate": round(prof.ace_rate * 100.0, 1),
        "game_margin_per_set": prof.game_margin_per_set,
        "game_margin_recent": prof.game_margin_recent,
        "tb_per_set": round(prof.tb_per_set * 100.0, 1),
        "s1_win_pct": round(prof.s1_win_pct * 100.0, 1),
        "days_rest": prof.days_rest,
        "is_b2b": prof.is_b2b,
        "sets_in_last_7d": prof.sets_in_last_7d,
        "surface_switch": prof.surface_switch,
    }


def _compact_card(
    match_id: str,
    tour: str,
    tournament: str,
    series: str,
    surface: str,
    indoor: bool,
    best_of: int,
    round_str: str,
    match_date: str,
    start_time_utc: str,
    status: str,
    h_code: str,
    h_name: str,
    a_code: str,
    a_name: str,
    hp,
    ap,
    pred: dict[str, Any],
    odds: dict[str, Any] | None = None,
    actual: dict[str, Any] | None = None,
) -> dict[str, Any]:
    c = pred["consensus"]
    td = pred["models"]["top_down"]
    mc = pred["models"]["mc"]

    if c["p_home_win"] >= 0.5:
        pick_side = "home"
        pick_name = h_name
    else:
        pick_side = "away"
        pick_name = a_name

    edges = _evaluate_tennis_edges(c, h_name, a_name, best_of, odds)
    top_play = select_clean_top_play(
        edges,
        min_matches=min(getattr(hp, "matches_played", 0) or 0, getattr(ap, "matches_played", 0) or 0),
    )
    bal_g_ln, bal_g_p = pick_balanced_ou_line(c["total_games_ou"])
    bal_g_hcp = pick_balanced_hcp_line(c["game_handicaps"])
    mkt_fields = build_market_fields(
        odds,
        ft_totals_ou=c["total_games_ou"],
        ft_handicaps=c["game_handicaps"],
        p1_totals_ou=c["s1_totals_ou"],
        sets_totals_ou=c["total_sets_ou"],
        set_handicaps=c["set_handicaps"],
    )

    card: dict[str, Any] = {
        "match_id": match_id,
        "tour": tour,
        "league": tournament,
        "league_id": tour,
        "tournament": tournament,
        "series": series,
        "surface": surface,
        "indoor": indoor,
        "best_of": best_of,
        "round": round_str,
        "match_date": match_date,
        "start_time_utc": start_time_utc,
        "status": status,
        "home_team": h_code,
        "home_name": h_name,
        "away_team": a_code,
        "away_name": a_name,
        "pick": pick_name,
        "pick_side": pick_side,
        "alignment": c["alignment"],
        "model_gap": c["model_gap"],
        "used_ridge": c["used_ridge"],
        "p_home_win": c["p_home_win"],
        "p_away_win": c["p_away_win"],
        "p_home_td": td["p_home_win"],
        "p_home_mc": mc["p_home_win"],
        "fair_odds_home": c["fair_odds_home"],
        "fair_odds_away": c["fair_odds_away"],
        "p_s1_home": c["p_s1_home"],
        "p_s1_away": c["p_s1_away"],
        "score_probs": c["score_probs"],
        "total_sets_ou": c["total_sets_ou"],
        "set_handicaps": c["set_handicaps"],
        "total_games_ou": c["total_games_ou"],
        "game_handicaps": c["game_handicaps"],
        "player_games_ou": c["player_games_ou"],
        "s1_totals_ou": c["s1_totals_ou"],
        "s1_match": c["s1_match"],
        "p_tiebreak_yes": c["p_tiebreak_yes"],
        "p_s1_tiebreak_yes": c["p_s1_tiebreak_yes"],
        "expected_sets": c["expected_sets"],
        "expected_games": c["expected_games"],
        "expected_total": c["expected_games"],
        "expected_game_diff": c["expected_game_diff"],
        "expected_home_games": c["expected_home_games"],
        "expected_away_games": c["expected_away_games"],
        "expected_s1_games": c["expected_s1_games"],
        "fair_lines": {
            "total_games": bal_g_ln,
            "total_games_probs": bal_g_p,
            "game_hcp": bal_g_hcp,
        },
        "games_quantiles": c["games_quantiles"],
        "game_diff_quantiles": c["game_diff_quantiles"],
        "profiles": {"home": _profile_snapshot(hp), "away": _profile_snapshot(ap)},
        "market_odds": slim_market_odds(odds),
        **mkt_fields,
        "ev_edges": edges[:8],
        "top_play": top_play,
    }
    if actual is not None:
        card["actual"] = actual
    return card


def build_daily_predictions(
    *,
    daily_only: bool = False,
    days_ahead: int = 7,
    mc_sims: int = 6000,
    skip_odds: bool = False,
    refresh_odds: bool = False,
    graded_lookback_matches: int = 80,
) -> dict[str, Any]:
    matches, upcoming_raw, odds_map = sync_all_tennis(
        daily_only=daily_only,
        days_ahead=days_ahead,
        skip_odds=skip_odds,
        refresh_odds=refresh_odds,
    )

    profiler_now, _, cutoff_now = build_latest_tennis_profiler(matches)
    rankings_payload = export_power_rankings(matches, profiler=profiler_now, latest_date=cutoff_now)

    upcoming_cards: list[dict[str, Any]] = []
    for u in upcoming_raw:
        tour = u["tour"]
        surf = u["surface"]
        ind = bool(u.get("indoor", False))
        bo = int(u.get("best_of", 3))
        m_date = u["match_date"]
        prof_cutoff = max(cutoff_now, m_date)

        rp = profiler_now.project_ridge(tour, u["home_player"], u["away_player"], prof_cutoff, surface=surf)
        hp = profiler_now.build_profile(tour, u["home_player"], prof_cutoff, surface=surf)
        ap = profiler_now.build_profile(tour, u["away_player"], prof_cutoff, surface=surf)

        pred = predict_tennis_consensus(
            hp, ap, match_id=u["match_id"], tour=tour, surface=surf, indoor=ind, best_of=bo,
            ridge_proj=rp, n_sims=mc_sims,
        )
        odds = _match_odds_to_fixture(odds_map, u["match_id"], tour, u["home_player"], u["away_player"])

        upcoming_cards.append(_compact_card(
            match_id=u["match_id"], tour=tour, tournament=u["tournament"],
            series=u.get("series", tour), surface=surf, indoor=ind, best_of=bo,
            round_str=u.get("round", ""), match_date=m_date, start_time_utc=u.get("start_time_utc", ""),
            status=u.get("status", "FUT"), h_code=u["home_player"], h_name=u["home_name"],
            a_code=u["away_player"], a_name=u["away_name"], hp=hp, ap=ap, pred=pred, odds=odds,
        ))

    # Zero-lookahead graded recap over the last ~graded_lookback_matches completed dates
    ordered = extract_tennis_appearances(matches)
    batches = group_by_match_date(ordered)
    target_dates: list[str] = []
    cnt = 0
    for d, b in reversed(batches):
        target_dates.append(d)
        cnt += len(b)
        if cnt >= graded_lookback_matches:
            break
    target_dates.reverse()
    target_set = set(target_dates)

    profiler_eval = ZeroLookaheadTennisProfiler()
    recent_cards: list[dict[str, Any]] = []
    for d, batch in batches:
        if d in target_set:
            for m, h_app, a_app in batch:
                tour = h_app.tour
                surf = h_app.surface
                ind = bool(m.get("indoor", False))
                bo = int(m.get("best_of", 3))
                hp = profiler_eval.build_profile(tour, h_app.player, d, surface=surf, explicit_rank=h_app.rank, compute_t_index=False)
                ap = profiler_eval.build_profile(tour, a_app.player, d, surface=surf, explicit_rank=a_app.rank, compute_t_index=False)
                rp = profiler_eval.project_ridge(tour, h_app.player, a_app.player, d, surface=surf)
                pred = predict_tennis_consensus(
                    hp, ap, match_id=m["match_id"], tour=tour, surface=surf, indoor=ind, best_of=bo,
                    ridge_proj=rp, n_sims=mc_sims,
                )
                c = pred["consensus"]
                winner_side = "home" if h_app.won_match else "away"
                pick_side = "home" if c["p_home_win"] >= 0.5 else "away"
                tot_g = int(m["total_games"])
                g_diff = int(m["game_diff"])

                g21 = c["total_games_ou"].get("21.5")
                ou21_hit = None
                if g21:
                    ou21_hit = (tot_g > 21.5) if g21["over"] >= g21["under"] else (tot_g < 21.5)

                recent_cards.append(_compact_card(
                    match_id=m["match_id"], tour=tour, tournament=m.get("tournament", ""),
                    series=m.get("series", tour), surface=surf, indoor=ind, best_of=bo,
                    round_str=m.get("round", ""), match_date=d, start_time_utc=m.get("start_time_utc", ""),
                    status="FINAL", h_code=h_app.player, h_name=(m.get("home") or {}).get("player_name", h_app.player),
                    a_code=a_app.player, a_name=(m.get("away") or {}).get("player_name", a_app.player),
                    hp=hp, ap=ap, pred=pred,
                    actual={
                        "home_sets": h_app.sets_won, "away_sets": a_app.sets_won,
                        "home_games": h_app.games_won, "away_games": a_app.games_won,
                        "total_games": tot_g, "game_diff": g_diff,
                        "tiebreaks": int(m.get("tiebreaks", 0)),
                        "sets": m.get("sets", []),
                        "s1_winner": m.get("s1_winner", "A"),
                        "winner_side": winner_side,
                        "ml_correct": pick_side == winner_side,
                        "ou21_hit": ou21_hit,
                    },
                ))
        profiler_eval.ingest_day_batch(batch)

    recent_cards.sort(key=lambda c: (c["match_date"], c.get("start_time_utc", "")), reverse=True)
    eval_rec = [
        c for c in recent_cards
        if min(c["profiles"]["home"]["matches_played"], c["profiles"]["away"]["matches_played"]) >= 5
    ]

    def _hit(bs: list[bool]) -> tuple[int, float | None]:
        return len(bs), (round(100.0 * sum(1 for b in bs if b) / len(bs), 1) if bs else None)

    ml_n, ml_pct = _hit([c["actual"]["ml_correct"] for c in eval_rec])
    st_n, st_pct = _hit([c["actual"]["ml_correct"] for c in eval_rec if c["alignment"] == "STRONG"])
    ou21_65 = [
        c["actual"]["ou21_hit"]
        for c in eval_rec
        if c["actual"]["ou21_hit"] is not None
        and c["total_games_ou"].get("21.5")
        and max(c["total_games_ou"]["21.5"]["over"], c["total_games_ou"]["21.5"]["under"]) >= 0.65
    ]
    tb60 = [
        ((c["actual"]["tiebreaks"] > 0) if c["p_tiebreak_yes"] >= 0.60 else (c["actual"]["tiebreaks"] == 0))
        for c in eval_rec
        if max(c["p_tiebreak_yes"], 1.0 - c["p_tiebreak_yes"]) >= 0.60
    ]

    ou_n, ou_pct = _hit(ou21_65)
    tb_n, tb_pct = _hit(tb60)

    grade_summary = {
        "dates": target_dates,
        "evaluated": ml_n,
        "ml_accuracy_pct": ml_pct,
        "strong_n": st_n,
        "strong_accuracy_pct": st_pct,
        "ou21_65_n": ou_n,
        "ou21_65_accuracy_pct": ou_pct,
        "tb60_n": tb_n,
        "tb60_accuracy_pct": tb_pct,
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
        rk_src = DATA_DIR / "tennis_power_rankings.json"
        if rk_src.exists():
            shutil.copy2(rk_src, SIBLING_PUBLIC_DIR / rk_src.name)

    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Daily ATP / WTA / Challenger Tennis Engine")
    parser.add_argument("--daily", action="store_true")
    parser.add_argument("--days-ahead", type=int, default=7)
    parser.add_argument("--mc-sims", type=int, default=6000)
    parser.add_argument("--skip-odds", action="store_true")
    parser.add_argument("--refresh-odds", action="store_true")
    args = parser.parse_args()

    out = build_daily_predictions(
        daily_only=args.daily,
        days_ahead=args.days_ahead,
        mc_sims=args.mc_sims,
        skip_odds=args.skip_odds,
        refresh_odds=args.refresh_odds,
    )
    gs = out["grade_summary"]
    print(f"Upcoming ({out['upcoming_count']} fixtures) -> {DAILY_OUT_PATH}")
    print(
        f"Recent graded ({gs['evaluated']} eval): ML={gs['ml_accuracy_pct']}% | "
        f"STRONG={gs['strong_accuracy_pct']}% (n={gs['strong_n']}) | Games21.5>=65%={gs['ou21_65_accuracy_pct']}% | TB>=60%={gs['tb60_accuracy_pct']}%"
    )


if __name__ == "__main__":
    main()
