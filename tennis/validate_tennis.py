"""Strict zero-lookahead walk-forward backtest & Gate G1-G5 auditor (with Pinnacle ML ROI) for Tennis."""

from __future__ import annotations

import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.quant.walkforward import (
    binary_logloss,
    brier_score,
    calibration_buckets,
    roi_summary,
)
from tennis.fetch_tennis import load_matches_store
from tennis.monte_carlo_tennis import predict_tennis_consensus
from tennis.team_profiles import (
    ZeroLookaheadTennisProfiler,
    extract_tennis_appearances,
    group_by_match_date,
)
from tennis.top_down_tennis import BO3_GAME_LINES, BO5_GAME_LINES

REPORT_PATH = ROOT / "data" / "tennis" / "walkforward_validation_report.json"


def run_backtest(
    *,
    warmup_min_games: int = 5,
    oos_start_date: str = "2024-01-01",
    n_sims: int = 600,
    sigma_form: float | None = None,
    save_report: bool = True,
    verbose: bool = True,
) -> dict[str, Any]:
    matches = load_matches_store()
    ordered = extract_tennis_appearances(matches)
    batches = group_by_match_date(ordered)

    profiler = ZeroLookaheadTennisProfiler()

    ml_cons: list[float] = []
    ml_td: list[float] = []
    ml_mc: list[float] = []
    ml_elo: list[float] = []
    ml_const: list[float] = []
    y_ml: list[int] = []

    bo3_g_err: list[float] = []
    bo3_g_abs: list[float] = []
    gdiff_err: list[float] = []
    gdiff_abs: list[float] = []
    s1_g_err: list[float] = []
    games_in_p10_p90: list[int] = []
    gdiff_in_p10_p90: list[int] = []

    market_recs: dict[str, list[tuple[float, int, str]]] = defaultdict(list)
    tour_stats: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "n": 0, "p": [], "y": [], "g_err": [], "g_abs": [], "p10_90_g": [],
    })
    align_stats: dict[str, dict[str, Any]] = defaultdict(lambda: {"n": 0, "p": [], "y": []})

    # Real Pinnacle closing odds ML EV validation (OOS!)
    pin_bets_atp: list[dict[str, Any]] = []
    pin_bets_wta: list[dict[str, Any]] = []
    pin_underdog_bets: list[dict[str, Any]] = []
    pin_slight_bets: list[dict[str, Any]] = []

    g1_violations = 0
    total_processed = 0

    for bdate, batch in batches:
        for m, h_app, a_app in batch:
            total_processed += 1
            tour = h_app.tour
            surf = h_app.surface
            ind = bool(m.get("indoor", False))
            bo = int(m.get("best_of", 3))

            for pk in ((profiler._tour_pool(tour), h_app.player), (profiler._tour_pool(tour), a_app.player)):
                hl = profiler.player_history.get(pk, [])
                if hl and hl[-1].match_date >= bdate:
                    g1_violations += 1

            hp = profiler.build_profile(tour, h_app.player, bdate, surface=surf, explicit_rank=h_app.rank, compute_t_index=False)
            ap = profiler.build_profile(tour, a_app.player, bdate, surface=surf, explicit_rank=a_app.rank, compute_t_index=False)

            if hp.matches_played < warmup_min_games or ap.matches_played < warmup_min_games or bdate < oos_start_date:
                continue

            rp = profiler.project_ridge(tour, h_app.player, a_app.player, bdate, surface=surf)
            res = predict_tennis_consensus(
                hp, ap, match_id=str(m["match_id"]),
                tour=tour, surface=surf, indoor=ind, best_of=bo,
                ridge_proj=rp, n_sims=n_sims, sigma_form=sigma_form,
            )
            cons = res["consensus"]
            td = res["models"]["top_down"]
            mc = res["models"]["mc"]

            y = h_app.won_match
            act_tot_g = int(m["total_games"])
            act_g_diff = int(m["game_diff"])
            act_tot_sets = int(m["total_sets"])
            act_h_sets = h_app.sets_won
            act_a_sets = a_app.sets_won
            act_s1_h = 1 if h_app.s1_won else 0
            act_s1_g = int(m["s1_total_games"])
            act_tb = 1 if int(m.get("tiebreaks", 0)) > 0 else 0

            y_ml.append(y)
            ml_cons.append(cons["p_home_win"])
            ml_td.append(td["p_home_win"])
            ml_mc.append(mc["p_home_win"])
            p_elo = 1.0 / (1.0 + math.pow(10.0, (ap.composite_elo - hp.composite_elo) / 400.0))
            ml_elo.append(p_elo)
            ml_const.append(0.50)

            gdiff_err.append(cons["expected_game_diff"] - act_g_diff)
            gdiff_abs.append(abs(cons["expected_game_diff"] - act_g_diff))
            s1_g_err.append(cons["expected_s1_games"] - act_s1_g)
            gq = cons["games_quantiles"]
            dq = cons["game_diff_quantiles"]
            in_g = 1 if (gq["p10"] <= act_tot_g <= gq["p90"]) else 0
            in_d = 1 if (dq["p10"] <= act_g_diff <= dq["p90"]) else 0
            games_in_p10_p90.append(in_g)
            gdiff_in_p10_p90.append(in_d)

            if bo == 3:
                bo3_g_err.append(cons["expected_games"] - act_tot_g)
                bo3_g_abs.append(abs(cons["expected_games"] - act_tot_g))

            ts = tour_stats[profiler._tour_pool(tour)]
            ts["n"] += 1
            ts["p"].append(cons["p_home_win"])
            ts["y"].append(y)
            if bo == 3:
                ts["g_err"].append(cons["expected_games"] - act_tot_g)
                ts["g_abs"].append(abs(cons["expected_games"] - act_tot_g))
            ts["p10_90_g"].append(in_g)

            als = align_stats[cons["alignment"]]
            als["n"] += 1
            als["p"].append(cons["p_home_win"])
            als["y"].append(y)

            # Real Pinnacle Closing Odds EV Testing
            oh = (m["home"].get("odds") or {}).get("ps")
            oa = (m["away"].get("odds") or {}).get("ps")
            if oh and oa and oh > 1.05 and oa > 1.05:
                ev_h = (cons["p_home_win"] * oh - 1.0) * 100.0
                ev_a = (cons["p_away_win"] * oa - 1.0) * 100.0
                if ev_h >= ev_a and ev_h > 0:
                    side_ev, odd_sel, won_sel, prob_sel = ev_h, oh, (y == 1), cons["p_home_win"]
                elif ev_a > 0:
                    side_ev, odd_sel, won_sel, prob_sel = ev_a, oa, (y == 0), cons["p_away_win"]
                else:
                    side_ev = -1.0
                if side_ev > 0:
                    # Report both unfiltered & price-capped (<= 3.50) Pinnacle bets
                    b_rec = {"odd": odd_sel, "won": won_sel, "ev_pct": side_ev, "q_kelly_pct": 1.0}
                    if profiler._tour_pool(tour) == "WTA":
                        pin_bets_wta.append(b_rec)
                    else:
                        pin_bets_atp.append(b_rec)
                    if odd_sel <= 3.5:
                        pin_underdog_bets.append(b_rec)
                    if 1.55 <= odd_sel <= 2.40:
                        pin_slight_bets.append(b_rec)

            # Derivative market audits (Bo3 primary menu)
            if bo == 3:
                for line_key in ("20.5", "21.5", "22.5"):
                    lv = float(line_key)
                    ov = cons["total_games_ou"][line_key]["over"]
                    un = cons["total_games_ou"][line_key]["under"]
                    if ov >= un:
                        market_recs[f"bo3_tot_{line_key}"].append((ov, 1 if act_tot_g > lv else 0, "O"))
                    else:
                        market_recs[f"bo3_tot_{line_key}"].append((un, 1 if act_tot_g < lv else 0, "U"))

                for ls in BO3_GAME_LINES:
                    ov = cons["total_games_ou"][ls]["over"]
                    un = cons["total_games_ou"][ls]["under"]
                    if ov >= un:
                        market_recs["bo3_tot_menu"].append((ov, 1 if act_tot_g > float(ls) else 0, f"O{ls}"))
                    else:
                        market_recs["bo3_tot_menu"].append((un, 1 if act_tot_g < float(ls) else 0, f"U{ls}"))

                o25 = cons["total_sets_ou"]["2.5"]["over"]
                u25 = cons["total_sets_ou"]["2.5"]["under"]
                if o25 >= u25:
                    market_recs["bo3_sets_2.5"].append((o25, 1 if act_tot_sets == 3 else 0, "O2.5"))
                else:
                    market_recs["bo3_sets_2.5"].append((u25, 1 if act_tot_sets == 2 else 0, "U2.5"))

                if cons["p_home_win"] >= 0.5:
                    p_fav_20 = cons["set_handicaps"]["home_-1.5"]["home_cover"]
                    fav_won_20 = 1 if (act_h_sets == 2 and act_a_sets == 0) else 0
                    p_dog_p15 = cons["set_handicaps"]["home_-1.5"]["away_cover"]
                    dog_won_p15 = 1 if act_a_sets >= 1 else 0
                else:
                    p_fav_20 = cons["set_handicaps"]["home_+1.5"]["away_cover"]
                    fav_won_20 = 1 if (act_a_sets == 2 and act_h_sets == 0) else 0
                    p_dog_p15 = cons["set_handicaps"]["home_+1.5"]["home_cover"]
                    dog_won_p15 = 1 if act_h_sets >= 1 else 0
                market_recs["bo3_fav_m1.5_sets"].append((p_fav_20, fav_won_20, "-1.5"))
                market_recs["bo3_dog_p1.5_sets"].append((p_dog_p15, dog_won_p15, "+1.5"))

            # Game handicaps (+3.5 / +4.5 underdog & menu)
            for k, hd in cons["game_handicaps"].items():
                sp = float(hd["line"])
                if hd["home_cover"] >= hd["away_cover"]:
                    market_recs["game_hcp_menu"].append((hd["home_cover"], 1 if (act_g_diff + sp) > 0 else 0, k))
                else:
                    market_recs["game_hcp_menu"].append((hd["away_cover"], 1 if (act_g_diff + sp) < 0 else 0, k))
                if abs(sp - 3.5) < 0.1 and cons["p_home_win"] < 0.5:
                    market_recs["dog_p3.5_games"].append((hd["home_cover"], 1 if (act_g_diff + 3.5) > 0 else 0, "+3.5"))
                elif abs(sp - (-3.5)) < 0.1 and cons["p_home_win"] >= 0.5:
                    market_recs["dog_p3.5_games"].append((hd["away_cover"], 1 if (-act_g_diff + 3.5) > 0 else 0, "+3.5"))

            # Tiebreak Yes/No & Set 1 O/U 9.5 & Set 1 / Match Double
            ptb = cons["p_tiebreak_yes"]
            if ptb >= 0.5:
                market_recs["tiebreak_yn"].append((ptb, act_tb, "Yes"))
            else:
                market_recs["tiebreak_yn"].append((1.0 - ptb, 1 - act_tb, "No"))

            s1o = cons["s1_totals_ou"]["9.5"]["over"]
            s1u = cons["s1_totals_ou"]["9.5"]["under"]
            if s1o >= s1u:
                market_recs["s1_ou_9.5"].append((s1o, 1 if act_s1_g > 9.5 else 0, "O9.5"))
            else:
                market_recs["s1_ou_9.5"].append((s1u, 1 if act_s1_g < 9.5 else 0, "U9.5"))

            phh = cons["s1_match"]["H/H"]
            paa = cons["s1_match"]["A/A"]
            if phh >= paa:
                market_recs["s1_match_double"].append((phh, 1 if (act_s1_h == 1 and y == 1) else 0, "H/H"))
            else:
                market_recs["s1_match_double"].append((paa, 1 if (act_s1_h == 0 and y == 0) else 0, "A/A"))

        profiler.ingest_day_batch(batch)

    n_oos = len(y_ml)

    def _bands(recs: list[tuple[float, int, str]], thresholds: list[float]) -> list[dict[str, Any]]:
        out = []
        for th in thresholds:
            sub = [(p, yv) for p, yv, _ in recs if p >= th]
            if not sub:
                continue
            wins = sum(yv for _, yv in sub)
            out.append({
                "threshold": f">={int(round(th * 100))}%",
                "n": len(sub),
                "wins": wins,
                "hit_rate": round(wins / len(sub), 4),
                "avg_pred": round(sum(p for p, _ in sub) / len(sub), 4),
                "calibration_err": round((wins / len(sub)) - (sum(p for p, _ in sub) / len(sub)), 4),
            })
        return out

    report: dict[str, Any] = {
        "n_total_dataset": total_processed,
        "n_oos": n_oos,
        "n_oos_bo3": len(bo3_g_err),
        "oos_start_date": oos_start_date,
        "warmup_min_games": warmup_min_games,
        "gate_g1_zero_lookahead": {"violations": g1_violations, "passed": g1_violations == 0},
        "gate_g2_ml_comparison": {
            "consensus_logloss": binary_logloss(ml_cons, y_ml),
            "top_down_logloss": binary_logloss(ml_td, y_ml),
            "mc_logloss": binary_logloss(ml_mc, y_ml),
            "elo_logloss": binary_logloss(ml_elo, y_ml),
            "constant_logloss": binary_logloss(ml_const, y_ml),
            "consensus_brier": brier_score(ml_cons, y_ml),
            "elo_brier": brier_score(ml_elo, y_ml),
            "consensus_acc": round(sum(1 for p, yv in zip(ml_cons, y_ml) if (p >= 0.5) == (yv == 1)) / max(1, n_oos), 4),
            "elo_acc": round(sum(1 for p, yv in zip(ml_elo, y_ml) if (p >= 0.5) == (yv == 1)) / max(1, n_oos), 4),
        },
        "gate_g3_calibration": {
            "bo3_games_mae": round(sum(bo3_g_abs) / max(1, len(bo3_g_abs)), 3),
            "bo3_games_bias": round(sum(bo3_g_err) / max(1, len(bo3_g_err)), 3),
            "game_diff_mae": round(sum(gdiff_abs) / max(1, n_oos), 3),
            "game_diff_bias": round(sum(gdiff_err) / max(1, n_oos), 3),
            "s1_games_bias": round(sum(s1_g_err) / max(1, len(s1_g_err)), 3),
            "games_p10_p90_cov": round(sum(games_in_p10_p90) / max(1, n_oos), 4),
            "gdiff_p10_p90_cov": round(sum(gdiff_in_p10_p90) / max(1, n_oos), 4),
            "ml_calibration_buckets": calibration_buckets(ml_cons, y_ml),
        },
        "gate_g4_alignment_tiers": {
            tier: {
                "n": d["n"],
                "ml_acc": round(sum(1 for p, yv in zip(d["p"], d["y"]) if (p >= 0.5) == (yv == 1)) / max(1, d["n"]), 4),
                "ml_logloss": binary_logloss(d["p"], d["y"]),
            }
            for tier, d in sorted(align_stats.items())
        },
        "tour_breakdown": {
            tr: {
                "n": d["n"],
                "ml_acc": round(sum(1 for p, yv in zip(d["p"], d["y"]) if (p >= 0.5) == (yv == 1)) / max(1, d["n"]), 4),
                "ml_logloss": binary_logloss(d["p"], d["y"]),
                "bo3_games_bias": round(sum(d["g_err"]) / max(1, len(d["g_err"])), 3),
                "bo3_games_mae": round(sum(d["g_abs"]) / max(1, len(d["g_abs"])), 3),
                "games_p10_p90": round(sum(d["p10_90_g"]) / max(1, d["n"]), 4),
            }
            for tr, d in sorted(tour_stats.items())
        },
        "gate_g5_pinnacle_ml_roi": {
            "atp_ev_gt_3": roi_summary(pin_bets_atp, ev_min=3.0),
            "atp_ev_gt_6": roi_summary(pin_bets_atp, ev_min=6.0),
            "wta_ev_gt_3": roi_summary(pin_bets_wta, ev_min=3.0),
            "wta_ev_gt_6": roi_summary(pin_bets_wta, ev_min=6.0),
            "slight_odds_1.55_2.40_ev3": roi_summary(pin_slight_bets, ev_min=3.0),
            "dogs_2.0_3.5_ev5": roi_summary(pin_underdog_bets, ev_min=5.0),
        },
        "gate_g5_market_thresholds": {
            "ml_fav": _bands([(max(p, 1.0 - p), yv if p >= 0.5 else (1 - yv), "") for p, yv in zip(ml_cons, y_ml)], [0.55, 0.62, 0.68, 0.75]),
            "bo3_tot_21.5": _bands(market_recs["bo3_tot_21.5"], [0.55, 0.60, 0.65, 0.70]),
            "bo3_tot_22.5": _bands(market_recs["bo3_tot_22.5"], [0.55, 0.60, 0.65, 0.70]),
            "bo3_tot_menu": _bands(market_recs["bo3_tot_menu"], [0.65, 0.70, 0.75, 0.80]),
            "bo3_sets_2.5": _bands(market_recs["bo3_sets_2.5"], [0.55, 0.60, 0.65, 0.70]),
            "bo3_fav_m1.5_sets": _bands(market_recs["bo3_fav_m1.5_sets"], [0.55, 0.60, 0.65]),
            "bo3_dog_p1.5_sets": _bands(market_recs["bo3_dog_p1.5_sets"], [0.55, 0.60, 0.65]),
            "dog_p3.5_games": _bands(market_recs["dog_p3.5_games"], [0.55, 0.60, 0.65]),
            "game_hcp_menu": _bands(market_recs["game_hcp_menu"], [0.65, 0.70, 0.75, 0.80]),
            "tiebreak_yn": _bands(market_recs["tiebreak_yn"], [0.55, 0.60, 0.65, 0.70, 0.75]),
            "s1_ou_9.5": _bands(market_recs["s1_ou_9.5"], [0.55, 0.60, 0.65]),
            "s1_match_double": _bands(market_recs["s1_match_double"], [0.55, 0.60, 0.65, 0.70]),
        },
    }

    if save_report:
        REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        REPORT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")

    if verbose:
        g2 = report["gate_g2_ml_comparison"]
        g3 = report["gate_g3_calibration"]
        print(f"OOS Tennis Backtest: N={n_oos} (Bo3={len(bo3_g_err)}) | G1 violations={g1_violations}")
        print(f"  ML LogLoss: Cons={g2['consensus_logloss']} | TD={g2['top_down_logloss']} | MC={g2['mc_logloss']} | Elo={g2['elo_logloss']} | Const={g2['constant_logloss']} | Acc: Cons={g2['consensus_acc']:.1%} vs Elo={g2['elo_acc']:.1%}")
        print(f"  Calibration: Bo3 Games MAE={g3['bo3_games_mae']} bias={g3['bo3_games_bias']:+.2f} (P10-90={g3['games_p10_p90_cov']:.1%}) | GDiff MAE={g3['game_diff_mae']} (P10-90={g3['gdiff_p10_p90_cov']:.1%}) | S1 bias={g3['s1_games_bias']:+.2f}")
        print("  G4 Alignment Tiers:", json.dumps(report["gate_g4_alignment_tiers"]))
        print("  Tour Breakdown:", json.dumps(report["tour_breakdown"]))
        print("  Pinnacle ROI Check:", json.dumps(report["gate_g5_pinnacle_ml_roi"]))
        for mname, rows in report["gate_g5_market_thresholds"].items():
            summary = " | ".join(f"{r['threshold']}: {r['hit_rate']:.1%} (n={r['n']})" for r in rows)
            print(f"  {mname:18s}: {summary}")

    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Walk-forward validation for Tennis Engine.")
    parser.add_argument("--sims", type=int, default=600)
    parser.add_argument("--sigma-form", type=float, default=None)
    parser.add_argument("--oos-start", default="2024-01-01")
    args = parser.parse_args()
    run_backtest(
        n_sims=args.sims,
        sigma_form=args.sigma_form,
        oos_start_date=args.oos_start,
    )


if __name__ == "__main__":
    main()
