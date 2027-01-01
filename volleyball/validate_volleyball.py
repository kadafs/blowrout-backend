"""Strict zero-lookahead walk-forward backtest & Gate G1-G5 auditor for Volleyball."""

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
)
from volleyball.fetch_volleyball import load_matches_store
from volleyball.monte_carlo_vb import predict_volleyball_consensus
from volleyball.top_down_vb import (
    POINT_HCP_SPREADS,
    S1_TOTAL_LINES,
    TEAM_POINT_LINES,
    TOTAL_POINT_LINES,
)
from volleyball.team_profiles import (
    ZeroLookaheadVolleyballProfiler,
    extract_volleyball_appearances,
    group_by_match_date,
)

REPORT_PATH = ROOT / "data" / "volleyball" / "walkforward_validation_report.json"


def _nearest_line(val: float, cands: list[str]) -> str:
    return min(cands, key=lambda s: abs(float(s) - val))


def run_backtest(
    *,
    warmup_min_games: int = 5,
    oos_start_date: str = "2024-09-01",
    n_sims: int = 1200,
    ridge_weight: float = 0.62,
    sigma_form: float | None = None,
    save_report: bool = True,
    verbose: bool = True,
) -> dict[str, Any]:
    matches = load_matches_store()
    ordered = extract_volleyball_appearances(matches)
    batches = group_by_match_date(ordered)

    profiler = ZeroLookaheadVolleyballProfiler()

    ml_cons: list[float] = []
    ml_td: list[float] = []
    ml_mc: list[float] = []
    ml_elo: list[float] = []
    ml_const: list[float] = []
    y_ml: list[int] = []

    tot_pts_err: list[float] = []
    tot_pts_abs: list[float] = []
    pt_diff_err: list[float] = []
    pt_diff_abs: list[float] = []
    tot_sets_err: list[float] = []
    tot_sets_abs: list[float] = []
    pts_in_p10_p90: list[int] = []
    diff_in_p10_p90: list[int] = []

    # Calibration compare TD vs MC avg set counts
    td_set_counts = defaultdict(float)
    mc_set_counts = defaultdict(float)
    act_set_counts = defaultdict(int)

    market_recs: dict[str, list[tuple[float, int, str]]] = defaultdict(list)
    gender_stats: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "n": 0, "p": [], "y": [], "pts_err": [], "pts_abs": [], "p10_90_pts": [], "p10_90_diff": [],
    })
    align_stats: dict[str, dict[str, Any]] = defaultdict(lambda: {"n": 0, "p": [], "y": []})

    g1_violations = 0
    total_processed = 0

    for bdate, batch in batches:
        for m, h_app, a_app in batch:
            total_processed += 1
            lg = m["league"]
            gd = h_app.gender

            for tk in ((lg, h_app.team), (lg, a_app.team)):
                hl = profiler.team_history.get(tk, [])
                if hl and hl[-1].match_date >= bdate:
                    g1_violations += 1

            hp = profiler.build_profile(lg, h_app.team, bdate, gender=gd, compute_vb_index=False)
            ap = profiler.build_profile(lg, a_app.team, bdate, gender=gd, compute_vb_index=False)

            if hp.matches_played < warmup_min_games or ap.matches_played < warmup_min_games or bdate < oos_start_date:
                continue

            base = profiler.league_baseline(lg, gd)
            rp = profiler.project_ridge(lg, h_app.team, a_app.team, bdate)

            res = predict_volleyball_consensus(
                hp,
                ap,
                match_id=str(m["match_id"]),
                baseline=base,
                ridge_proj=rp,
                n_sims=n_sims,
                ridge_weight=ridge_weight,
                sigma_form=sigma_form,
            )
            cons = res["consensus"]
            td = res["models"]["top_down"]
            mc = res["models"]["mc"]

            y = h_app.won_match
            act_tot_pts = int(m["total_points"])
            act_pt_diff = int(m["point_diff"])
            act_tot_sets = int(m["total_sets"])
            act_h_sets = h_app.sets_won
            act_a_sets = a_app.sets_won
            act_s1_h = 1 if h_app.s1_won else 0
            act_s1_tot = h_app.s1_tot

            y_ml.append(y)
            ml_cons.append(cons["p_home_win"])
            ml_td.append(td["p_home_win"])
            ml_mc.append(mc["p_home_win"])

            # Pure Bo5 Elo baseline (naive ELO -> p_set -> exact i.i.d. Bo5 win prob)
            p_elo_s = 1.0 / (1.0 + math.pow(10.0, (ap.elo - (hp.elo + 34.0)) / 400.0))
            p_elo_m = (p_elo_s ** 3) * (1.0 + 3.0 * (1.0 - p_elo_s) + 6.0 * ((1.0 - p_elo_s) ** 2))
            ml_elo.append(p_elo_m)
            ml_const.append(0.566 if gd == "MEN" else 0.543)

            tot_pts_err.append(cons["expected_total_points"] - act_tot_pts)
            tot_pts_abs.append(abs(cons["expected_total_points"] - act_tot_pts))
            pt_diff_err.append(cons["expected_point_diff"] - act_pt_diff)
            pt_diff_abs.append(abs(cons["expected_point_diff"] - act_pt_diff))
            tot_sets_err.append(cons["expected_sets"] - act_tot_sets)
            tot_sets_abs.append(abs(cons["expected_sets"] - act_tot_sets))

            pq = cons["total_points_quantiles"]
            dq = cons["point_diff_quantiles"]
            in_p = 1 if (pq["p10"] <= act_tot_pts <= pq["p90"]) else 0
            in_d = 1 if (dq["p10"] <= act_pt_diff <= dq["p90"]) else 0
            pts_in_p10_p90.append(in_p)
            diff_in_p10_p90.append(in_d)

            act_set_counts[str(act_tot_sets)] += 1
            for k in ("3", "4", "5"):
                td_set_counts[k] += td["set_counts"][k]
                mc_set_counts[k] += mc["set_counts"][k]

            gs = gender_stats[gd]
            gs["n"] += 1
            gs["p"].append(cons["p_home_win"])
            gs["y"].append(y)
            gs["pts_err"].append(cons["expected_total_points"] - act_tot_pts)
            gs["pts_abs"].append(abs(cons["expected_total_points"] - act_tot_pts))
            gs["p10_90_pts"].append(in_p)
            gs["p10_90_diff"].append(in_d)

            als = align_stats[cons["alignment"]]
            als["n"] += 1
            als["p"].append(cons["p_home_win"])
            als["y"].append(y)

            # V1 Starter Market Audits
            # 1) Total Match Points O/U 178.5 (primary book line) & dynamic base line
            for line_key in ("176.5", "178.5", "180.5"):
                lv = float(line_key)
                ov = cons["total_points_ou"][line_key]["over"]
                un = cons["total_points_ou"][line_key]["under"]
                tag = f"tot_pts_{line_key}"
                if ov >= un:
                    market_recs[tag].append((ov, 1 if act_tot_pts > lv else 0, "O"))
                else:
                    market_recs[tag].append((un, 1 if act_tot_pts < lv else 0, "U"))

            # Realistic total points menu +-14 around 176.5
            for ls in TOTAL_POINT_LINES:
                if abs(float(ls) - 176.5) > 20.0:
                    continue
                ov = cons["total_points_ou"][ls]["over"]
                un = cons["total_points_ou"][ls]["under"]
                if ov >= un:
                    market_recs["tot_pts_menu"].append((ov, 1 if act_tot_pts > float(ls) else 0, f"O{ls}"))
                else:
                    market_recs["tot_pts_menu"].append((un, 1 if act_tot_pts < float(ls) else 0, f"U{ls}"))

            # 2) Total Sets O/U 3.5 & 4.5
            o35 = cons["total_sets_ou"]["3.5"]["over"]
            u35 = cons["total_sets_ou"]["3.5"]["under"]
            if o35 >= u35:
                market_recs["sets_ou_3.5"].append((o35, 1 if act_tot_sets >= 4 else 0, "O3.5"))
            else:
                market_recs["sets_ou_3.5"].append((u35, 1 if act_tot_sets == 3 else 0, "U3.5"))

            # 3) Set Handicaps -1.5 (favorite) & +1.5 (underdog)
            if cons["p_home_win"] >= 0.5:
                p_fav_m15 = cons["set_handicaps"]["home_-1.5"]["home_cover"]
                p_dog_p15 = cons["set_handicaps"]["home_-1.5"]["away_cover"]
                fav_won_m15 = 1 if (act_h_sets - act_a_sets) >= 2 else 0
                dog_won_p15 = 1 if (act_a_sets >= 2) else 0
            else:
                p_fav_m15 = cons["set_handicaps"]["home_+1.5"]["away_cover"]
                p_dog_p15 = cons["set_handicaps"]["home_+1.5"]["home_cover"]
                fav_won_m15 = 1 if (act_a_sets - act_h_sets) >= 2 else 0
                dog_won_p15 = 1 if (act_h_sets >= 2) else 0
            market_recs["set_hcp_fav_m1.5"].append((p_fav_m15, fav_won_m15, "-1.5"))
            market_recs["set_hcp_dog_p1.5"].append((p_dog_p15, dog_won_p15, "+1.5"))

            # 4) Point Handicaps menu
            for k, hd in cons["point_handicaps"].items():
                sp = float(hd["line"])
                if hd["home_cover"] >= hd["away_cover"]:
                    market_recs["point_hcp_menu"].append((hd["home_cover"], 1 if (act_pt_diff + sp) > 0 else 0, k))
                else:
                    market_recs["point_hcp_menu"].append((hd["away_cover"], 1 if (act_pt_diff + sp) < 0 else 0, k))

            # 5) Set 1 + Match Winner Double (S1/M)
            p_hh = cons["s1_match"]["H/H"]
            p_aa = cons["s1_match"]["A/A"]
            if p_hh >= p_aa:
                market_recs["s1_match_double"].append((p_hh, 1 if (act_s1_h == 1 and y == 1) else 0, "H/H"))
            else:
                market_recs["s1_match_double"].append((p_aa, 1 if (act_s1_h == 0 and y == 0) else 0, "A/A"))

            # 6) Set 1 Total 45.5 O/U
            s1o = cons["s1_totals_ou"]["45.5"]["over"]
            s1u = cons["s1_totals_ou"]["45.5"]["under"]
            if s1o >= s1u:
                market_recs["s1_ou_45.5"].append((s1o, 1 if act_s1_tot > 45.5 else 0, "O45.5"))
            else:
                market_recs["s1_ou_45.5"].append((s1u, 1 if act_s1_tot < 45.5 else 0, "U45.5"))

        profiler.ingest_day_batch(batch)

    n_oos = len(y_ml)

    def _bands(recs: list[tuple[float, int, str]], thresholds: list[float]) -> list[dict[str, Any]]:
        out = []
        for th in thresholds:
            sub = [(p, y_v) for p, y_v, _ in recs if p >= th]
            if not sub:
                continue
            wins = sum(y_v for _, y_v in sub)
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
            "consensus_acc": round(sum(1 for p, y_v in zip(ml_cons, y_ml) if (p >= 0.5) == (y_v == 1)) / max(1, n_oos), 4),
            "elo_acc": round(sum(1 for p, y_v in zip(ml_elo, y_ml) if (p >= 0.5) == (y_v == 1)) / max(1, n_oos), 4),
        },
        "gate_g3_calibration": {
            "tot_pts_mae": round(sum(tot_pts_abs) / max(1, n_oos), 3),
            "tot_pts_bias": round(sum(tot_pts_err) / max(1, n_oos), 3),
            "pt_diff_mae": round(sum(pt_diff_abs) / max(1, n_oos), 3),
            "pt_diff_bias": round(sum(pt_diff_err) / max(1, n_oos), 3),
            "tot_sets_mae": round(sum(tot_sets_abs) / max(1, n_oos), 3),
            "tot_sets_bias": round(sum(tot_sets_err) / max(1, n_oos), 3),
            "tot_pts_p10_p90_cov": round(sum(pts_in_p10_p90) / max(1, n_oos), 4),
            "pt_diff_p10_p90_cov": round(sum(diff_in_p10_p90) / max(1, n_oos), 4),
            "set_count_dist_actual": {k: round(act_set_counts[k] / max(1, n_oos), 4) for k in ("3", "4", "5")},
            "set_count_dist_td": {k: round(td_set_counts[k] / max(1, n_oos), 4) for k in ("3", "4", "5")},
            "set_count_dist_mc": {k: round(mc_set_counts[k] / max(1, n_oos), 4) for k in ("3", "4", "5")},
            "ml_calibration_buckets": calibration_buckets(ml_cons, y_ml),
        },
        "gate_g4_alignment_tiers": {
            tier: {
                "n": d["n"],
                "ml_acc": round(sum(1 for p, y_v in zip(d["p"], d["y"]) if (p >= 0.5) == (y_v == 1)) / max(1, d["n"]), 4),
                "ml_logloss": binary_logloss(d["p"], d["y"]),
            }
            for tier, d in sorted(align_stats.items())
        },
        "gender_breakdown": {
            gd: {
                "n": d["n"],
                "ml_acc": round(sum(1 for p, y_v in zip(d["p"], d["y"]) if (p >= 0.5) == (y_v == 1)) / max(1, d["n"]), 4),
                "ml_logloss": binary_logloss(d["p"], d["y"]),
                "pts_mae": round(sum(d["pts_abs"]) / max(1, d["n"]), 3),
                "pts_bias": round(sum(d["pts_err"]) / max(1, d["n"]), 3),
                "pts_p10_p90": round(sum(d["p10_90_pts"]) / max(1, d["n"]), 4),
                "diff_p10_p90": round(sum(d["p10_90_diff"]) / max(1, d["n"]), 4),
            }
            for gd, d in sorted(gender_stats.items())
        },
        "gate_g5_market_thresholds": {
            "ml_fav": _bands([(max(p, 1.0 - p), y_v if p >= 0.5 else (1 - y_v), "") for p, y_v in zip(ml_cons, y_ml)], [0.55, 0.65, 0.72, 0.80]),
            "tot_pts_178.5": _bands(market_recs["tot_pts_178.5"], [0.55, 0.60, 0.65, 0.70, 0.75]),
            "tot_pts_menu": _bands(market_recs["tot_pts_menu"], [0.65, 0.70, 0.75, 0.80]),
            "sets_ou_3.5": _bands(market_recs["sets_ou_3.5"], [0.55, 0.60, 0.65, 0.70, 0.75]),
            "set_hcp_fav_m1.5": _bands(market_recs["set_hcp_fav_m1.5"], [0.55, 0.60, 0.65, 0.70, 0.75]),
            "set_hcp_dog_p1.5": _bands(market_recs["set_hcp_dog_p1.5"], [0.60, 0.65, 0.70, 0.75]),
            "point_hcp_menu": _bands(market_recs["point_hcp_menu"], [0.65, 0.70, 0.75, 0.80, 0.85]),
            "s1_match_double": _bands(market_recs["s1_match_double"], [0.55, 0.60, 0.65, 0.70, 0.75]),
            "s1_ou_45.5": _bands(market_recs["s1_ou_45.5"], [0.55, 0.60, 0.65]),
        },
    }

    if save_report:
        REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        REPORT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")

    if verbose:
        g2 = report["gate_g2_ml_comparison"]
        g3 = report["gate_g3_calibration"]
        print(f"OOS Volleyball Backtest: N={n_oos} | G1 violations={g1_violations}")
        print(f"  ML LogLoss: Cons={g2['consensus_logloss']} | TD={g2['top_down_logloss']} | MC={g2['mc_logloss']} | Elo={g2['elo_logloss']} | Const={g2['constant_logloss']} | Acc: Cons={g2['consensus_acc']:.1%} vs Elo={g2['elo_acc']:.1%}")
        print(f"  Calibration: TotPts MAE={g3['tot_pts_mae']} bias={g3['tot_pts_bias']:+.2f} (P10-90={g3['tot_pts_p10_p90_cov']:.1%}) | PtDiff MAE={g3['pt_diff_mae']} bias={g3['pt_diff_bias']:+.2f} (P10-90={g3['pt_diff_p10_p90_cov']:.1%})")
        print(f"  Set counts: Act={g3['set_count_dist_actual']} | TD={g3['set_count_dist_td']} | MC={g3['set_count_dist_mc']}")
        print("  G4 Alignment Tiers:", json.dumps(report["gate_g4_alignment_tiers"]))
        print("  Gender Breakdown:", json.dumps(report["gender_breakdown"]))
        for mname, rows in report["gate_g5_market_thresholds"].items():
            summary = " | ".join(f"{r['threshold']}: {r['hit_rate']:.1%} (n={r['n']})" for r in rows)
            print(f"  {mname:18s}: {summary}")

    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Walk-forward validation for Volleyball Engine.")
    parser.add_argument("--sims", type=int, default=1200)
    parser.add_argument("--ridge-weight", type=float, default=0.62)
    parser.add_argument("--sigma-form", type=float, default=None)
    parser.add_argument("--oos-start", default="2024-09-01")
    args = parser.parse_args()
    run_backtest(
        n_sims=args.sims,
        ridge_weight=args.ridge_weight,
        sigma_form=args.sigma_form,
        oos_start_date=args.oos_start,
    )


if __name__ == "__main__":
    main()
