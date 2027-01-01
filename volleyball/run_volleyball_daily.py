"""Daily Global Volleyball Prediction Engine & Zero-Lookahead Grader."""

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

from volleyball.export_ratings import build_latest_volleyball_profiler, export_power_rankings
from volleyball.fetch_volleyball import VOLLEYBALL_LEAGUES, sync_all_volleyball
from volleyball.monte_carlo_vb import predict_volleyball_consensus
from volleyball.top_down_vb import TOTAL_POINT_LINES
from volleyball.team_profiles import (
    ZeroLookaheadVolleyballProfiler,
    extract_volleyball_appearances,
    group_by_match_date,
)

DATA_DIR = ROOT / "data" / "volleyball"
DAILY_OUT_PATH = DATA_DIR / "volleyball_daily_predictions.json"
SIBLING_PUBLIC_DIR = ROOT.parent / "Sports Analytics" / "public" / "data" / "volleyball"


def _nearest_line_key(val: float, candidates: list[str]) -> str:
    return min(candidates, key=lambda s: abs(float(s) - val))


def _profile_snapshot(prof) -> dict[str, Any]:
    return {
        "matches_played": prof.matches_played,
        "season_matches": prof.season_matches,
        "elo": prof.elo,
        "vb_index": prof.vb_index,
        "win_pct": round(prof.win_pct * 100.0, 1),
        "set_win_pct": round(prof.set_win_pct * 100.0, 1),
        "set_win_pct_recent": round(prof.set_win_pct_recent * 100.0, 1),
        "pt_share": round(prof.pt_share * 100.0, 2),
        "pt_share_recent": round(prof.pt_share_recent * 100.0, 2),
        "pt_diff_per_set": prof.pt_diff_per_set,
        "pt_diff_recent": prof.pt_diff_recent,
        "pts_per_set_env": prof.pts_per_set_env,
        "s1_win_pct": round(prof.s1_win_pct * 100.0, 1),
        "deuce_rate": round(prof.deuce_rate * 100.0, 1),
        "sweep_30_rate": round(prof.sweep_30_rate * 100.0, 1),
        "days_rest": prof.days_rest,
        "is_b2b": prof.is_b2b,
        "games_in_last_7d": prof.games_in_last_7d,
        "domestic_league": prof.domestic_league,
    }


def _compact_card(
    match_id: str,
    league: str,
    gender: str,
    country: str,
    tier: str,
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
    base: dict[str, float],
    odds: dict[str, Any] | None = None,
    actual: dict[str, Any] | None = None,
) -> dict[str, Any]:
    c = pred["consensus"]
    td = pred["models"]["top_down"]
    mc = pred["models"]["mc"]

    if c["p_home_win"] >= 0.5:
        pick_side = "home"
        pick_name = home_name
    else:
        pick_side = "away"
        pick_name = away_name

    base_pts_ln = _nearest_line_key(base.get("avg_pts", 170.5), TOTAL_POINT_LINES)
    card: dict[str, Any] = {
        "match_id": match_id,
        "league": league,
        "league_id": league,
        "gender": gender,
        "country": country,
        "tier": tier,
        "match_date": match_date,
        "start_time_utc": start_time_utc,
        "status": status,
        "home_team": home_code,
        "home_name": home_name,
        "away_team": away_code,
        "away_name": away_name,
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
        "set_counts": c["set_counts"],
        "total_sets_ou": c["total_sets_ou"],
        "set_handicaps": c["set_handicaps"],
        "total_points_ou": c["total_points_ou"],
        "point_handicaps": c["point_handicaps"],
        "team_points_ou": c["team_points_ou"],
        "s1_totals_ou": c["s1_totals_ou"],
        "s1_match": c["s1_match"],
        "expected_sets": c["expected_sets"],
        "expected_total_points": c["expected_total_points"],
        "expected_total": c["expected_total_points"],
        "expected_point_diff": c["expected_point_diff"],
        "expected_home_points": c["expected_home_points"],
        "expected_away_points": c["expected_away_points"],
        "expected_s1_total": c["expected_s1_total"],
        "base_lines": {
            "total_points": base_pts_ln,
            "s1_total": "45.5",
        },
        "total_points_quantiles": c["total_points_quantiles"],
        "point_diff_quantiles": c["point_diff_quantiles"],
        "profiles": {
            "home": _profile_snapshot(hp),
            "away": _profile_snapshot(ap),
        },
        "market_odds": odds,
    }
    if actual is not None:
        card["actual"] = actual
    return card


def build_daily_predictions(
    *,
    daily_only: bool = False,
    days_ahead: int = 14,
    mc_sims: int = 8000,
    skip_odds: bool = False,
    backfill_pw: bool = False,
    graded_lookback_dates: int = 6,
) -> dict[str, Any]:
    matches, upcoming_raw, odds_map = sync_all_volleyball(
        daily_only=daily_only,
        days_ahead=days_ahead,
        skip_odds=skip_odds,
        backfill_pw=backfill_pw,
    )

    profiler_now, _, cutoff_now = build_latest_volleyball_profiler(matches)
    rankings_payload = export_power_rankings(matches, profiler=profiler_now, latest_date=cutoff_now)

    sched_dates: dict[tuple[str, str], set[str]] = {}
    for u in upcoming_raw:
        gd = u.get("gender") or ("WOMEN" if (u["league"].endswith("_W") or "WOMEN" in u["league"]) else "MEN")
        sched_dates.setdefault((gd, u["home_team"]), set()).add(u["match_date"])
        sched_dates.setdefault((gd, u["away_team"]), set()).add(u["match_date"])

    upcoming_cards: list[dict[str, Any]] = []
    for u in upcoming_raw:
        lg = u["league"]
        cfg = VOLLEYBALL_LEAGUES.get(lg, {})
        gd = str(u.get("gender") or cfg.get("gender") or ("WOMEN" if lg.endswith("_W") else "MEN"))
        m_date = u["match_date"]
        prof_cutoff = max(cutoff_now, m_date)
        base = profiler_now.league_baseline(lg, gd)
        rp = profiler_now.project_ridge(lg, u["home_team"], u["away_team"], prof_cutoff)

        hp = profiler_now.build_profile(lg, u["home_team"], prof_cutoff, gender=gd)
        ap = profiler_now.build_profile(lg, u["away_team"], prof_cutoff, gender=gd)

        try:
            prev_day = datetime.fromordinal(datetime.strptime(m_date[:10], "%Y-%m-%d").toordinal() - 1).strftime("%Y-%m-%d")
        except Exception:
            prev_day = ""
        if prev_day and not hp.is_b2b and prev_day in sched_dates.get((gd, u["home_team"]), set()):
            hp.is_b2b = True
            hp.days_rest = 1.0
        if prev_day and not ap.is_b2b and prev_day in sched_dates.get((gd, u["away_team"]), set()):
            ap.is_b2b = True
            ap.days_rest = 1.0

        pred = predict_volleyball_consensus(
            hp,
            ap,
            match_id=u["match_id"],
            baseline=base,
            ridge_proj=rp,
            n_sims=mc_sims,
        )
        upcoming_cards.append(
            _compact_card(
                match_id=u["match_id"],
                league=lg,
                gender=gd,
                country=str(u.get("country") or cfg.get("country", "")),
                tier=str(u.get("tier") or cfg.get("tier", "")),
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
                base=base,
            )
        )

    # Zero-lookahead graded recap
    ordered = extract_volleyball_appearances(matches)
    batches = group_by_match_date(ordered)
    target_dates = [d for d, _ in batches[-graded_lookback_dates:]] if batches else []
    target_set = set(target_dates)

    profiler_eval = ZeroLookaheadVolleyballProfiler()
    recent_cards: list[dict[str, Any]] = []
    for d, batch in batches:
        if d in target_set:
            for m, h_app, a_app in batch:
                lg = m["league"]
                cfg = VOLLEYBALL_LEAGUES.get(lg, {})
                gd = h_app.gender
                hp = profiler_eval.build_profile(lg, h_app.team, d, gender=gd, compute_vb_index=False)
                ap = profiler_eval.build_profile(lg, a_app.team, d, gender=gd, compute_vb_index=False)
                base = profiler_eval.league_baseline(lg, gd)
                rp = profiler_eval.project_ridge(lg, h_app.team, a_app.team, d)
                pred = predict_volleyball_consensus(
                    hp, ap, match_id=m["match_id"], baseline=base, ridge_proj=rp, n_sims=mc_sims
                )
                c = pred["consensus"]

                winner_side = "home" if h_app.won_match else "away"
                pick_side = "home" if c["p_home_win"] >= 0.5 else "away"
                tot_pts = int(m["total_points"])
                tot_sets = int(m["total_sets"])
                fav_m15 = c["set_handicaps"]["home_-1.5"]["home_cover"] if c["p_home_win"] >= 0.5 else c["set_handicaps"]["home_+1.5"]["away_cover"]
                fav_m15_hit = ((h_app.sets_won - a_app.sets_won) >= 2) if c["p_home_win"] >= 0.5 else ((a_app.sets_won - h_app.sets_won) >= 2)
                ln178 = c["total_points_ou"]["178.5"]
                o178_pick = ln178["over"] >= ln178["under"]

                recent_cards.append(
                    _compact_card(
                        match_id=m["match_id"],
                        league=lg,
                        gender=gd,
                        country=str(m.get("country") or cfg.get("country", "")),
                        tier=str(m.get("tier") or cfg.get("tier", "")),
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
                        base=base,
                        actual={
                            "home_sets": h_app.sets_won,
                            "away_sets": a_app.sets_won,
                            "home_points": h_app.pts_for,
                            "away_points": a_app.pts_for,
                            "total_sets": tot_sets,
                            "total_points": tot_pts,
                            "point_diff": int(m["point_diff"]),
                            "s1_home": int(m.get("s1_home", 0)),
                            "s1_away": int(m.get("s1_away", 0)),
                            "sets": m.get("sets", []),
                            "winner_side": winner_side,
                            "ml_correct": pick_side == winner_side,
                            "fav_m15_prob": round(fav_m15, 4),
                            "fav_m15_hit": fav_m15_hit,
                            "ou178_hit": (tot_pts > 178.5) if o178_pick else (tot_pts < 178.5),
                        },
                    )
                )
        profiler_eval.ingest_day_batch(batch)

    recent_cards.sort(key=lambda c: (c["match_date"], c.get("start_time_utc", "")), reverse=True)
    eval_rec = [
        c for c in recent_cards
        if min(c["profiles"]["home"]["matches_played"], c["profiles"]["away"]["matches_played"]) >= 5
    ]

    def _hit(bools: list[bool]) -> tuple[int, float | None]:
        return len(bools), (round(100.0 * sum(1 for b in bools if b) / len(bools), 1) if bools else None)

    strong = [c["actual"]["ml_correct"] for c in eval_rec if c["alignment"] == "STRONG"]
    ou178_65 = [
        c["actual"]["ou178_hit"]
        for c in eval_rec
        if max(c["total_points_ou"]["178.5"]["over"], c["total_points_ou"]["178.5"]["under"]) >= 0.65
    ]
    fav_m15_65 = [c["actual"]["fav_m15_hit"] for c in eval_rec if c["actual"]["fav_m15_prob"] >= 0.65]
    s1m_70 = [
        (
            ((c["actual"]["s1_home"] > c["actual"]["s1_away"]) and c["actual"]["winner_side"] == "home")
            if c["s1_match"]["H/H"] >= c["s1_match"]["A/A"]
            else ((c["actual"]["s1_home"] < c["actual"]["s1_away"]) and c["actual"]["winner_side"] == "away")
        )
        for c in eval_rec
        if max(c["s1_match"]["H/H"], c["s1_match"]["A/A"]) >= 0.70
    ]

    ml_n, ml_pct = _hit([c["actual"]["ml_correct"] for c in eval_rec])
    st_n, st_pct = _hit(strong)
    o178_n, o178_pct = _hit(ou178_65)
    fm15_n, fm15_pct = _hit(fav_m15_65)
    s1m_n, s1m_pct = _hit(s1m_70)

    grade_summary = {
        "dates": target_dates,
        "evaluated": ml_n,
        "ml_accuracy_pct": ml_pct,
        "strong_n": st_n,
        "strong_accuracy_pct": st_pct,
        "ou178_65_n": o178_n,
        "ou178_65_accuracy_pct": o178_pct,
        "fav_m15_65_n": fm15_n,
        "fav_m15_65_accuracy_pct": fm15_pct,
        "s1m_70_n": s1m_n,
        "s1m_70_accuracy_pct": s1m_pct,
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
        rk_src = DATA_DIR / "volleyball_power_rankings.json"
        if rk_src.exists():
            shutil.copy2(rk_src, SIBLING_PUBLIC_DIR / rk_src.name)

    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Daily Global Volleyball Engine")
    parser.add_argument("--daily", action="store_true", help="Incremental daily mode")
    parser.add_argument("--days-ahead", type=int, default=14)
    parser.add_argument("--mc-sims", type=int, default=8000)
    parser.add_argument("--skip-odds", action="store_true")
    parser.add_argument("--backfill", action="store_true")
    args = parser.parse_args()

    out = build_daily_predictions(
        daily_only=args.daily,
        days_ahead=args.days_ahead,
        mc_sims=args.mc_sims,
        skip_odds=args.skip_odds,
        backfill_pw=args.backfill,
    )
    gs = out["grade_summary"]
    print(f"Upcoming ({out['upcoming_count']} fixtures) -> {DAILY_OUT_PATH}")
    print(
        f"Recent graded ({gs['evaluated']} eval over {gs['dates']}): "
        f"ML={gs['ml_accuracy_pct']}% | STRONG={gs['strong_accuracy_pct']}% (n={gs['strong_n']}) | "
        f"Pts178.5>=65%={gs['ou178_65_accuracy_pct']}% | Fav-1.5>=65%={gs['fav_m15_65_accuracy_pct']}% | S1/M>=70%={gs['s1m_70_accuracy_pct']}%"
    )


if __name__ == "__main__":
    main()
