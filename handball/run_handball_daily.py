"""Daily Handball Prediction Engine & Zero-Lookahead Grader."""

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
    derive_team_totals,
    select_clean_top_play,
    build_market_fields,
    lookup_grid_hcp,
    lookup_grid_ou,
    pick_balanced_hcp_line,
    pick_balanced_ou_line,
    scan_consensus_market,
    slim_market_odds,
)
from handball.export_ratings import build_latest_handball_profiler, export_power_rankings
from handball.fetch_handball import HANDBALL_LEAGUES, normalize_team_name, sync_all_handball
from handball.model_mc_handball import (
    FT_TOTAL_LINES,
    H1_TOTAL_LINES,
    TEAM_TOTAL_LINES,
    predict_handball_consensus,
)
from handball.team_profiles import (
    ZeroLookaheadHandballProfiler,
    extract_handball_appearances,
    group_by_match_date,
)

DATA_DIR = ROOT / "data" / "handball"
DAILY_OUT_PATH = DATA_DIR / "handball_daily_predictions.json"
SIBLING_PUBLIC_DIR = ROOT.parent / "Sports Analytics" / "public" / "data" / "handball"


def _nearest_line_key(val: float, candidates: list[str]) -> str:
    return min(candidates, key=lambda s: abs(float(s) - val))


def _match_odds_to_fixture(
    odds_map: dict[Any, dict[str, Any]],
    match_id: str,
    league: str,
    home_name: str,
    away_name: str,
) -> dict[str, Any] | None:
    if not odds_map:
        return None
    if match_id and match_id in odds_map:
        return odds_map[match_id]
    hn = normalize_team_name(home_name)
    an = normalize_team_name(away_name)
    exact = odds_map.get((league, hn, an))
    if exact:
        return exact

    # Fuzzy fallback within same league
    cands = [
        (k, v) for k, v in odds_map.items()
        if isinstance(k, tuple) and len(k) == 3 and k[0] == league
    ]
    best_v = None
    best_score = 0.0
    for (_, oh, oa), v in cands:
        sh = difflib.SequenceMatcher(None, hn, oh).ratio()
        sa = difflib.SequenceMatcher(None, an, oa).ratio()
        sc = 0.5 * (sh + sa)
        if min(sh, sa) >= 0.62 and sc > best_score:
            best_score = sc
            best_v = v
    return best_v if best_score >= 0.72 else None


def _evaluate_handball_edges(
    c: dict[str, Any],
    home_name: str,
    away_name: str,
    odds: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    if not odds:
        return []
    edges: list[dict[str, Any]] = []

    h2h_q = odds.get("h2h_quotes") or []
    q3 = [q for q in h2h_q if q.get("three_way")]
    q2 = [q for q in h2h_q if not q.get("three_way")]
    if q3:
        edges.extend(scan_consensus_market(
            [f"Reg {home_name}", "Reg Draw", f"Reg {away_name}"],
            [c["p_reg_home"], c["p_reg_draw"], c["p_reg_away"]],
            q3,
        ))
    dnb_q = odds.get("dnb_quotes") or q2
    if dnb_q:
        edges.extend(scan_consensus_market(
            [f"DNB {home_name}", f"DNB {away_name}"],
            [c["p_home_win"], c["p_away_win"]],
            dnb_q,
        ))
    dc_q = odds.get("dc_quotes") or []
    if dc_q:
        edges.extend(scan_consensus_market(
            [f"DC 1X ({home_name})", f"DC X2 ({away_name})", "DC 12"],
            [c["p_dc_1x"], c["p_dc_x2"], c["p_dc_12"]],
            dc_q,
        ))

    tot_line = odds.get("total_line")
    tot_q = odds.get("total_quotes") or []
    if tot_line is not None and tot_q:
        ou_entry = lookup_grid_ou(c["ft_totals_ou"], tot_line)
        if ou_entry:
            edges.extend(scan_consensus_market(
                [f"FT Over {tot_line}", f"FT Under {tot_line}"],
                [ou_entry["over"], ou_entry["under"]],
                tot_q,
            ))

    sp_line = odds.get("spread_line")
    sp_q = odds.get("spread_quotes") or []
    if sp_line is not None and sp_q:
        hcp = lookup_grid_hcp(c["ft_handicaps"], sp_line)
        if hcp:
            edges.extend(scan_consensus_market(
                [f"{home_name} {float(sp_line):+.1f}", f"{away_name} {-float(sp_line):+.1f}"],
                [hcp["home_cover"], hcp["away_cover"]],
                sp_q,
            ))

    p1_line = odds.get("p1_total_line")
    p1_q = odds.get("p1_total_quotes") or []
    if p1_line is not None and p1_q:
        p1_ou = lookup_grid_ou(c["h1_totals_ou"], p1_line)
        if p1_ou:
            edges.extend(scan_consensus_market(
                [f"1H Over {p1_line}", f"1H Under {p1_line}"],
                [p1_ou["over"], p1_ou["under"]],
                p1_q,
            ))

    p1_sp = odds.get("p1_spread_line")
    p1_sp_q = odds.get("p1_spread_quotes") or []
    if p1_sp is not None and p1_sp_q:
        hcp1 = lookup_grid_hcp(c["h1_handicaps"], p1_sp)
        if hcp1:
            edges.extend(scan_consensus_market(
                [f"1H {home_name} {float(p1_sp):+.1f}", f"1H {away_name} {-float(p1_sp):+.1f}"],
                [hcp1["home_cover"], hcp1["away_cover"]],
                p1_sp_q,
            ))

    edges.sort(key=lambda e: -float(e.get("ev_pct") or -999.0))
    return edges


def _profile_snapshot(prof) -> dict[str, Any]:
    return {
        "matches_played": prof.matches_played,
        "season_matches": prof.season_matches,
        "elo": prof.elo,
        "hb_index": prof.hb_index,
        "win_pct": round(prof.win_pct * 100.0, 1),
        "reg_win_pct": round(prof.reg_win_pct * 100.0, 1),
        "att_reg": prof.att_reg,
        "def_reg": prof.def_reg,
        "att_recent": prof.att_recent,
        "def_recent": prof.def_recent,
        "h1_gf": prof.h1_gf,
        "h1_ga": prof.h1_ga,
        "h2_gf": prof.h2_gf,
        "h2_ga": prof.h2_ga,
        "h1_share_off": round(prof.h1_share_off * 100.0, 1),
        "h1_share_def": round(prof.h1_share_def * 100.0, 1),
        "total_sd_team": prof.total_sd_team,
        "margin_sd_team": prof.margin_sd_team,
        "days_rest": prof.days_rest,
        "is_b2b": prof.is_b2b,
        "is_short_rest": prof.is_short_rest,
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
    an = pred["models"]["analytic"]
    mc = pred["models"]["mc"]

    if c["p_reg_home"] >= c["p_reg_away"]:
        pick_side = "home"
        pick_name = home_name
    else:
        pick_side = "away"
        pick_name = away_name

    edges = _evaluate_handball_edges(c, home_name, away_name, odds)
    top_play = select_clean_top_play(
        edges,
        min_matches=min(getattr(hp, "matches_played", 0) or 0, getattr(ap, "matches_played", 0) or 0),
    )

    fair_ft_line = _nearest_line_key(2.0 * base["reg_gf_per_game"], FT_TOTAL_LINES)
    fair_h1_line = _nearest_line_key(2.0 * base["reg_gf_per_game"] * base["h1_share"], H1_TOTAL_LINES)
    bal_ft_ln, bal_ft_p = pick_balanced_ou_line(c["ft_totals_ou"])
    bal_h1_ln, bal_h1_p = pick_balanced_ou_line(c["h1_totals_ou"])
    bal_ft_hcp = pick_balanced_hcp_line(c["ft_handicaps"])

    mkt_fields = build_market_fields(
        odds,
        ft_totals_ou=c["ft_totals_ou"],
        ft_handicaps=c["ft_handicaps"],
        p1_totals_ou=c["h1_totals_ou"],
        p1_handicaps=c["h1_handicaps"],
    )
    tt_fair = derive_team_totals(
        c["team_totals_ou"],
        market_total=mkt_fields.get("market_total"),
        market_spread=mkt_fields.get("market_spread"),
    )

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
        "p_home_analytic": an["p_reg_home"],
        "p_home_mc": mc["p_reg_home"],
        "reg_60m": {
            "home": c["p_reg_home"],
            "draw": c["p_reg_draw"],
            "away": c["p_reg_away"],
        },
        "double_chance": {
            "1X": c["p_dc_1x"],
            "X2": c["p_dc_x2"],
            "12": c["p_dc_12"],
        },
        "p_1h": {
            "home": c["p_1h_home"],
            "draw": c["p_1h_draw"],
            "away": c["p_1h_away"],
        },
        "expected_home_goals": c["expected_home_goals"],
        "expected_away_goals": c["expected_away_goals"],
        "expected_total": c["expected_total"],
        "expected_margin": c["expected_margin"],
        "expected_1h_total": c["expected_1h_total"],
        "expected_1h_margin": c["expected_1h_margin"],
        "total_quantiles": c["total_quantiles"],
        "margin_quantiles": c["margin_quantiles"],
        "h1_total_quantiles": c["h1_total_quantiles"],
        "base_lines": {
            "ft_total": fair_ft_line,
            "h1_total": fair_h1_line,
            "tt_total": _nearest_line_key(base["reg_gf_per_game"], TEAM_TOTAL_LINES),
        },
        "fair_lines": {
            "ft_total": bal_ft_ln,
            "ft_total_probs": bal_ft_p,
            "h1_total": bal_h1_ln,
            "h1_total_probs": bal_h1_p,
            "ft_hcp": bal_ft_hcp,
            **tt_fair,
        },
        "ft_handicaps": c["ft_handicaps"],
        "h1_handicaps": c["h1_handicaps"],
        "ft_totals_ou": c["ft_totals_ou"],
        "h1_totals_ou": c["h1_totals_ou"],
        "team_totals_ou": c["team_totals_ou"],
        "ht_ft": c["ht_ft"],
        "fair_odds": c["fair_odds"],
        "profiles": {
            "home": _profile_snapshot(hp),
            "away": _profile_snapshot(ap),
        },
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
    days_ahead: int = 14,
    mc_sims: int = 8000,
    skip_odds: bool = False,
    refresh_odds: bool = False,
    backfill_pw: bool = False,
    graded_lookback_dates: int = 7,
) -> dict[str, Any]:
    matches, upcoming_raw, odds_map = sync_all_handball(
        daily_only=daily_only,
        days_ahead=days_ahead,
        skip_odds=skip_odds,
        refresh_odds=refresh_odds,
        backfill_pw=backfill_pw,
    )

    profiler_now, _, cutoff_now = build_latest_handball_profiler(matches)
    rankings_payload = export_power_rankings(matches, profiler=profiler_now, latest_date=cutoff_now)

    # Track upcoming dates so sequential upcoming games know B2B congestion
    sched_dates: dict[tuple[str, str], set[str]] = {}
    for u in upcoming_raw:
        gd = u.get("gender") or ("WOMEN" if "WOMEN" in u["league"] else "MEN")
        sched_dates.setdefault((gd, u["home_team"]), set()).add(u["match_date"])
        sched_dates.setdefault((gd, u["away_team"]), set()).add(u["match_date"])

    upcoming_cards: list[dict[str, Any]] = []
    for u in upcoming_raw:
        lg = u["league"]
        cfg = HANDBALL_LEAGUES.get(lg, {})
        gd = str(u.get("gender") or cfg.get("gender") or ("WOMEN" if "WOMEN" in lg else "MEN"))
        m_date = u["match_date"]
        prof_cutoff = max(cutoff_now, m_date)
        base = profiler_now.league_baseline(lg, gd)
        ridge_proj = profiler_now.project_ridge(lg, u["home_team"], u["away_team"], prof_cutoff)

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

        pred = predict_handball_consensus(
            hp,
            ap,
            match_id=u["match_id"],
            baseline=base,
            ridge_proj=ridge_proj,
            n_sims=mc_sims,
        )
        odds = _match_odds_to_fixture(odds_map, u["match_id"], lg, u["home_name"], u["away_name"])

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
                odds=odds,
            )
        )

    # Zero-lookahead graded recap of the most recent completed match dates
    ordered = extract_handball_appearances(matches)
    batches = group_by_match_date(ordered)
    target_dates = [d for d, _ in batches[-graded_lookback_dates:]] if batches else []
    target_set = set(target_dates)

    profiler_eval = ZeroLookaheadHandballProfiler()
    recent_cards: list[dict[str, Any]] = []
    for d, batch in batches:
        if d in target_set:
            for m, h_app, a_app in batch:
                lg = m["league"]
                cfg = HANDBALL_LEAGUES.get(lg, {})
                gd = h_app.gender
                hp = profiler_eval.build_profile(lg, h_app.team, d, gender=gd, compute_hb_index=False)
                ap = profiler_eval.build_profile(lg, a_app.team, d, gender=gd, compute_hb_index=False)
                base = profiler_eval.league_baseline(lg, gd)
                ridge_proj = profiler_eval.project_ridge(lg, h_app.team, a_app.team, d)
                pred = predict_handball_consensus(
                    hp,
                    ap,
                    match_id=m["match_id"],
                    baseline=base,
                    ridge_proj=ridge_proj,
                    n_sims=mc_sims,
                )
                c = pred["consensus"]

                reg_h, reg_a = h_app.reg_gf, a_app.reg_gf
                fin_h, fin_a = h_app.final_gf, a_app.final_gf
                tot_reg = reg_h + reg_a
                mar_reg = reg_h - reg_a
                h1_h, h1_a = h_app.h1_gf, a_app.h1_gf
                h1_tot = h1_h + h1_a
                h1_mar = h1_h - h1_a

                actual_3w = "home" if mar_reg > 0 else ("draw" if mar_reg == 0 else "away")
                pred_3w = "home" if c["p_reg_home"] >= c["p_reg_away"] else "away"

                ft_ln = _nearest_line_key(2.0 * base["reg_gf_per_game"], FT_TOTAL_LINES)
                ft_ov = c["ft_totals_ou"][ft_ln]["over"] >= 0.5
                h1_ln = _nearest_line_key(2.0 * base["reg_gf_per_game"] * base["h1_share"], H1_TOTAL_LINES)
                h1_ov = c["h1_totals_ou"][h1_ln]["over"] >= 0.5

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
                            "reg_home": reg_h,
                            "reg_away": reg_a,
                            "home_goals": fin_h,
                            "away_goals": fin_a,
                            "total_reg": tot_reg,
                            "margin_reg": mar_reg,
                            "h1_home": h1_h,
                            "h1_away": h1_a,
                            "h1_total": h1_tot,
                            "h1_margin": h1_mar,
                            "has_halves": h_app.has_halves,
                            "outcome_type": m.get("outcome_type", "REG"),
                            "actual_3w": actual_3w,
                            "reg_fav_hit": pred_3w == actual_3w,
                            "dnb_hit": None if mar_reg == 0 else (pred_3w == actual_3w),
                            "dc_fav_hit": (mar_reg >= 0) if pred_3w == "home" else (mar_reg <= 0),
                            "ft_base_hit": (tot_reg > float(ft_ln)) if ft_ov else (tot_reg < float(ft_ln)),
                            "h1_base_hit": ((h1_tot > float(h1_ln)) if h1_ov else (h1_tot < float(h1_ln))) if h_app.has_halves else None,
                        },
                    )
                )
        profiler_eval.ingest_day_batch(batch)

    recent_cards.sort(key=lambda c: (c["match_date"], c.get("start_time_utc", "")), reverse=True)
    eval_rec = [
        c for c in recent_cards
        if min(c["profiles"]["home"]["matches_played"], c["profiles"]["away"]["matches_played"]) >= 5
    ]

    def _hit_pct(bools: list[bool]) -> tuple[int, float | None]:
        return len(bools), (round(100.0 * sum(1 for b in bools if b) / len(bools), 1) if bools else None)

    reg70 = [
        c["actual"]["reg_fav_hit"]
        for c in eval_rec
        if max(c["reg_60m"]["home"], c["reg_60m"]["away"]) >= 0.70
    ]
    dc80 = [
        c["actual"]["dc_fav_hit"]
        for c in eval_rec
        if max(c["double_chance"]["1X"], c["double_chance"]["X2"]) >= 0.80
    ]
    htft70 = [
        (
            (c["actual"]["h1_margin"] > 0 and c["actual"]["margin_reg"] > 0)
            if c["ht_ft"]["H/H"] >= c["ht_ft"]["A/A"]
            else (c["actual"]["h1_margin"] < 0 and c["actual"]["margin_reg"] < 0)
        )
        for c in eval_rec
        if c["actual"].get("has_halves") and max(c["ht_ft"]["H/H"], c["ht_ft"]["A/A"]) >= 0.70
    ]
    ft_ou65 = [
        c["actual"]["ft_base_hit"]
        for c in eval_rec
        if max(
            c["ft_totals_ou"][c["base_lines"]["ft_total"]]["over"],
            c["ft_totals_ou"][c["base_lines"]["ft_total"]]["under"],
        ) >= 0.65
    ]
    h1_ou65 = [
        c["actual"]["h1_base_hit"]
        for c in eval_rec
        if c["actual"]["h1_base_hit"] is not None
        and max(
            c["h1_totals_ou"][c["base_lines"]["h1_total"]]["over"],
            c["h1_totals_ou"][c["base_lines"]["h1_total"]]["under"],
        ) >= 0.65
    ]
    strong_hits = [c["actual"]["reg_fav_hit"] for c in eval_rec if c["alignment"] == "STRONG"]

    n_dnb = sum(1 for c in eval_rec if c["actual"]["dnb_hit"] is not None)
    dnb_wins = sum(1 for c in eval_rec if c["actual"]["dnb_hit"] is True)

    reg70_n, reg70_pct = _hit_pct(reg70)
    dc80_n, dc80_pct = _hit_pct(dc80)
    htft70_n, htft70_pct = _hit_pct(htft70)
    ft_ou65_n, ft_ou65_pct = _hit_pct(ft_ou65)
    h1_ou65_n, h1_ou65_pct = _hit_pct(h1_ou65)
    strong_n, strong_pct = _hit_pct(strong_hits)

    grade_summary = {
        "dates": target_dates,
        "evaluated": len(eval_rec),
        "dnb_accuracy_pct": round(100.0 * dnb_wins / max(1, n_dnb), 1) if n_dnb else None,
        "reg_fav_accuracy_pct": round(100.0 * sum(1 for c in eval_rec if c["actual"]["reg_fav_hit"]) / max(1, len(eval_rec)), 1) if eval_rec else None,
        "strong_n": strong_n,
        "strong_accuracy_pct": strong_pct,
        "reg70_n": reg70_n,
        "reg70_accuracy_pct": reg70_pct,
        "dc80_n": dc80_n,
        "dc80_accuracy_pct": dc80_pct,
        "htft70_n": htft70_n,
        "htft70_accuracy_pct": htft70_pct,
        "ft_ou65_n": ft_ou65_n,
        "ft_ou65_accuracy_pct": ft_ou65_pct,
        "h1_ou65_n": h1_ou65_n,
        "h1_ou65_accuracy_pct": h1_ou65_pct,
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
        rankings_src = DATA_DIR / "handball_power_rankings.json"
        if rankings_src.exists():
            shutil.copy2(rankings_src, SIBLING_PUBLIC_DIR / rankings_src.name)

    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Daily Handball Quantitative Engine")
    parser.add_argument("--daily", action="store_true", help="Incremental daily sync mode")
    parser.add_argument("--days-ahead", type=int, default=14, help="Days ahead to generate predictions")
    parser.add_argument("--mc-sims", type=int, default=8000, help="Monte Carlo iterations per match")
    parser.add_argument("--skip-odds", action="store_true", help="Skip live OddsAPI fetch")
    parser.add_argument("--refresh-odds", action="store_true", help="Force live OddsAPI refresh")
    parser.add_argument("--backfill", action="store_true", help="Run Playwright full-season Flashscore backfill")
    args = parser.parse_args()

    out = build_daily_predictions(
        daily_only=args.daily,
        days_ahead=args.days_ahead,
        mc_sims=args.mc_sims,
        skip_odds=args.skip_odds,
        refresh_odds=args.refresh_odds,
        backfill_pw=args.backfill,
    )
    gs = out["grade_summary"]
    print(f"Upcoming ({out['upcoming_count']} fixtures) -> {DAILY_OUT_PATH}")
    print(
        f"Recent graded ({gs['evaluated']} eval over {gs['dates']}): "
        f"Reg={gs['reg_fav_accuracy_pct']}% | DNB={gs['dnb_accuracy_pct']}% | "
        f"STRONG={gs['strong_accuracy_pct']}% (n={gs['strong_n']}) | "
        f"Reg>=70%={gs['reg70_accuracy_pct']}% | DC>=80%={gs['dc80_accuracy_pct']}% | HT/FT>=70%={gs['htft70_accuracy_pct']}%"
    )


if __name__ == "__main__":
    main()
