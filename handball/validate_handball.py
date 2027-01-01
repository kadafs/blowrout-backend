"""Strict zero-lookahead walk-forward backtest & Gate G1-G5 auditor for Handball."""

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
    three_way_logloss,
)
from handball.fetch_handball import load_matches_store
from handball.model_mc_handball import (
    FT_HCP_SPREADS,
    FT_TOTAL_LINES,
    H1_HCP_SPREADS,
    H1_TOTAL_LINES,
    TEAM_TOTAL_LINES,
    predict_handball_consensus,
)
from handball.team_profiles import (
    DEFAULT_LEAGUE_BASELINES,
    ZeroLookaheadHandballProfiler,
    extract_handball_appearances,
    group_by_match_date,
)

REPORT_PATH = ROOT / "data" / "handball" / "walkforward_validation_report.json"


def _nearest_half_line(val: float, candidates: list[str]) -> str:
    return min(candidates, key=lambda s: abs(float(s) - val))


def run_backtest(
    *,
    warmup_min_games: int = 5,
    oos_start_date: str = "2024-09-01",
    n_sims: int = 2000,
    half_life_days: float = 55.0,
    shrink_k: float = 7.0,
    ridge_weight: float = 0.80,
    t_df: float = 14.0,
    compress_2h: float = 0.14,
    analytic_weight: float = 0.50,
    save_report: bool = True,
    verbose: bool = True,
) -> dict[str, Any]:
    matches = load_matches_store()
    ordered = extract_handball_appearances(matches)
    batches = group_by_match_date(ordered)

    profiler = ZeroLookaheadHandballProfiler(
        half_life_days=half_life_days,
        shrink_k=shrink_k,
    )

    # Metrics accumulators
    triples_cons: list[list[float]] = []
    triples_an: list[list[float]] = []
    triples_mc: list[list[float]] = []
    triples_elo: list[list[float]] = []
    triples_const: list[list[float]] = []
    outcomes_3w: list[int] = []

    dnb_probs_cons: list[float] = []
    dnb_probs_elo: list[float] = []
    dnb_probs_const: list[float] = []
    dnb_outcomes: list[int] = []

    # Calibration & score accuracy accumulators
    ft_tot_err: list[float] = []
    ft_tot_abs: list[float] = []
    ft_mar_err: list[float] = []
    ft_mar_abs: list[float] = []
    h1_tot_err: list[float] = []
    h1_tot_abs: list[float] = []
    tot_in_p10_p90: list[int] = []
    mar_in_p10_p90: list[int] = []
    h1t_in_p10_p90: list[int] = []

    # Derivative market calibration + high-conviction threshold buckets
    # Each entry stores (prob, won_bool, meta_tag)
    market_recs: dict[str, list[tuple[float, int, str]]] = defaultdict(list)
    gender_stats: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "n": 0, "triples": [], "y3": [], "dnb_p": [], "dnb_y": [],
        "tot_abs": [], "tot_err": [], "p10_90_t": [], "p10_90_m": [],
    })
    align_stats: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "n": 0, "dnb_p": [], "dnb_y": [], "triples": [], "y3": [],
    })

    g1_lookahead_violations = 0
    total_processed = 0

    for bdate, batch in batches:
        ridge_seen_leagues: set[str] = set()
        for m, h_app, a_app in batch:
            total_processed += 1
            lg = m["league"]
            gd = h_app.gender

            # G1 zero-lookahead check: verify no stored record is >= bdate
            for tk in ((lg, h_app.team), (lg, a_app.team)):
                hist_list = profiler.team_history.get(tk, [])
                if hist_list and hist_list[-1].match_date >= bdate:
                    g1_lookahead_violations += 1

            hp = profiler.build_profile(lg, h_app.team, bdate, gender=gd, compute_hb_index=False)
            ap = profiler.build_profile(lg, a_app.team, bdate, gender=gd, compute_hb_index=False)

            if hp.matches_played < warmup_min_games or ap.matches_played < warmup_min_games or bdate < oos_start_date:
                continue

            base = profiler.league_baseline(lg, gd)
            ridge_proj = profiler.project_ridge(lg, h_app.team, a_app.team, bdate)

            res = predict_handball_consensus(
                hp,
                ap,
                match_id=str(m["match_id"]),
                baseline=base,
                ridge_proj=ridge_proj,
                n_sims=n_sims,
                analytic_weight=analytic_weight,
                ridge_weight=ridge_weight,
                t_df=t_df,
                compress_2h=compress_2h,
            )
            cons = res["consensus"]
            an = res["models"]["analytic"]
            mc = res["models"]["mc"]

            act_h = h_app.reg_gf
            act_a = a_app.reg_gf
            act_tot = act_h + act_a
            act_mar = act_h - act_a
            act_h1_tot = h_app.h1_gf + a_app.h1_gf
            act_h1_mar = h_app.h1_gf - a_app.h1_gf

            # 0 = home, 1 = draw, 2 = away
            y3 = 0 if act_mar > 0 else (1 if act_mar == 0 else 2)
            outcomes_3w.append(y3)
            triples_cons.append([cons["p_reg_home"], cons["p_reg_draw"], cons["p_reg_away"]])
            triples_an.append([an["p_reg_home"], an["p_reg_draw"], an["p_reg_away"]])
            triples_mc.append([mc["p_reg_home"], mc["p_reg_draw"], mc["p_reg_away"]])

            # Naive Elo baseline (HCA = +26, fixed draw = league baseline draw_rate)
            p_elo_h = 1.0 / (1.0 + math.pow(10.0, (ap.elo - (hp.elo + 26.0)) / 400.0))
            d_base = base["draw_rate"]
            p_elo_3w = [(1.0 - d_base) * p_elo_h, d_base, (1.0 - d_base) * (1.0 - p_elo_h)]
            triples_elo.append(p_elo_3w)

            # Constant league home/draw/away baseline
            def_b = DEFAULT_LEAGUE_BASELINES.get(lg, DEFAULT_LEAGUE_BASELINES["_DEFAULT_MEN" if gd == "MEN" else "_DEFAULT_WOMEN"])
            d_c = def_b["draw_rate"]
            h_share_c = 0.534 if gd == "MEN" else 0.530
            triples_const.append([h_share_c, d_c, max(0.05, 1.0 - h_share_c - d_c)])

            if act_mar != 0:
                y_dnb = 1 if act_mar > 0 else 0
                dnb_outcomes.append(y_dnb)
                dnb_probs_cons.append(cons["p_home_win"])
                dnb_probs_elo.append(p_elo_h)
                dnb_probs_const.append(h_share_c / (1.0 - d_c))

            # Score & quantile accuracy
            ft_tot_err.append(cons["expected_total"] - act_tot)
            ft_tot_abs.append(abs(cons["expected_total"] - act_tot))
            ft_mar_err.append(cons["expected_margin"] - act_mar)
            ft_mar_abs.append(abs(cons["expected_margin"] - act_mar))

            tq = cons["total_quantiles"]
            mq = cons["margin_quantiles"]
            in_t = 1 if (tq["p10"] <= act_tot <= tq["p90"]) else 0
            in_m = 1 if (mq["p10"] <= act_mar <= mq["p90"]) else 0
            tot_in_p10_p90.append(in_t)
            mar_in_p10_p90.append(in_m)

            gs = gender_stats[gd]
            gs["n"] += 1
            gs["triples"].append([cons["p_reg_home"], cons["p_reg_draw"], cons["p_reg_away"]])
            gs["y3"].append(y3)
            if act_mar != 0:
                gs["dnb_p"].append(cons["p_home_win"])
                gs["dnb_y"].append(1 if act_mar > 0 else 0)
            gs["tot_abs"].append(abs(cons["expected_total"] - act_tot))
            gs["tot_err"].append(cons["expected_total"] - act_tot)
            gs["p10_90_t"].append(in_t)
            gs["p10_90_m"].append(in_m)

            als = align_stats[cons["alignment"]]
            als["n"] += 1
            als["triples"].append([cons["p_reg_home"], cons["p_reg_draw"], cons["p_reg_away"]])
            als["y3"].append(y3)
            if act_mar != 0:
                als["dnb_p"].append(cons["p_home_win"])
                als["dnb_y"].append(1 if act_mar > 0 else 0)

            # Derivative market auditing
            # 1) 3-way favored side (Home/Away) & Double Chance
            if cons["p_reg_home"] >= cons["p_reg_away"]:
                market_recs["reg_3way_fav"].append((cons["p_reg_home"], 1 if act_mar > 0 else 0, gd))
                market_recs["dc_fav"].append((cons["p_dc_1x"], 1 if act_mar >= 0 else 0, gd))
            else:
                market_recs["reg_3way_fav"].append((cons["p_reg_away"], 1 if act_mar < 0 else 0, gd))
                market_recs["dc_fav"].append((cons["p_dc_x2"], 1 if act_mar <= 0 else 0, gd))

            # 2) FT Totals O/U near baseline line + alt lines (-2.5, +2.5 vs team expectations)
            fair_ft_line = _nearest_half_line(2.0 * base["reg_gf_per_game"], FT_TOTAL_LINES)
            ov_p = cons["ft_totals_ou"][fair_ft_line]["over"]
            un_p = cons["ft_totals_ou"][fair_ft_line]["under"]
            lv = float(fair_ft_line)
            if ov_p >= un_p:
                market_recs["ft_ou_base"].append((ov_p, 1 if act_tot > lv else 0, f"{gd}:O{fair_ft_line}"))
            else:
                market_recs["ft_ou_base"].append((un_p, 1 if act_tot < lv else 0, f"{gd}:U{fair_ft_line}"))

            # Check ALL FT Total alt lines available (e.g. O55.5 / U65.5 high conviction)
            for ls in FT_TOTAL_LINES:
                lv_s = float(ls)
                if cons["ft_totals_ou"][ls]["over"] >= 0.65:
                    market_recs["ft_ou_alt_65+"].append((cons["ft_totals_ou"][ls]["over"], 1 if act_tot > lv_s else 0, ls))
                if cons["ft_totals_ou"][ls]["under"] >= 0.65:
                    market_recs["ft_ou_alt_65+"].append((cons["ft_totals_ou"][ls]["under"], 1 if act_tot < lv_s else 0, ls))

            # 3) Team Totals O/U (relative to league per-team baseline +-3.5 realistic menu)
            fair_tt_line = _nearest_half_line(base["reg_gf_per_game"], TEAM_TOTAL_LINES)
            for side, act_g in (("home", act_h), ("away", act_a)):
                for ls in TEAM_TOTAL_LINES:
                    # Realistic sportsbook window within +-4.5 goals of team average
                    if abs(float(ls) - base["reg_gf_per_game"]) > 4.5:
                        continue
                    tt_o = cons["team_totals_ou"][side][ls]["over"]
                    tt_u = cons["team_totals_ou"][side][ls]["under"]
                    if tt_o >= tt_u:
                        market_recs["team_total_all"].append((tt_o, 1 if act_g > float(ls) else 0, f"{side}:O{ls}"))
                    else:
                        market_recs["team_total_all"].append((tt_u, 1 if act_g < float(ls) else 0, f"{side}:U{ls}"))

            # 4) FT Alt Handicaps
            for k, hd in cons["ft_handicaps"].items():
                sp = float(hd["line"])
                p_hc = hd["home_cover"]
                p_ac = hd["away_cover"]
                if p_hc >= p_ac:
                    market_recs["ft_alt_hcp"].append((p_hc, 1 if (act_mar + sp) > 0 else 0, k))
                else:
                    market_recs["ft_alt_hcp"].append((p_ac, 1 if (act_mar + sp) < 0 else 0, f"away_{-sp:+.1f}"))

            # 5) 1H & HT/FT markets (strictly on matches with observed 1H splits)
            if h_app.has_halves:
                h1_tot_err.append(cons["expected_1h_total"] - act_h1_tot)
                h1_tot_abs.append(abs(cons["expected_1h_total"] - act_h1_tot))
                hq = cons["h1_total_quantiles"]
                h1t_in_p10_p90.append(1 if (hq["p10"] <= act_h1_tot <= hq["p90"]) else 0)

                fair_h1_line = _nearest_half_line(2.0 * base["reg_gf_per_game"] * base["h1_share"], H1_TOTAL_LINES)
                h1o = cons["h1_totals_ou"][fair_h1_line]["over"]
                h1u = cons["h1_totals_ou"][fair_h1_line]["under"]
                h1_lv = float(fair_h1_line)
                if h1o >= h1u:
                    market_recs["h1_ou_base"].append((h1o, 1 if act_h1_tot > h1_lv else 0, f"{gd}:1H_O{fair_h1_line}"))
                else:
                    market_recs["h1_ou_base"].append((h1u, 1 if act_h1_tot < h1_lv else 0, f"{gd}:1H_U{fair_h1_line}"))

                # Realistic 1H alt O/U within +-3.5 of league 1H average
                for ls in H1_TOTAL_LINES:
                    if abs(float(ls) - h1_lv) > 3.5:
                        continue
                    o1 = cons["h1_totals_ou"][ls]["over"]
                    u1 = cons["h1_totals_ou"][ls]["under"]
                    if o1 >= u1:
                        market_recs["h1_ou_menu"].append((o1, 1 if act_h1_tot > float(ls) else 0, f"1H_O{ls}"))
                    else:
                        market_recs["h1_ou_menu"].append((u1, 1 if act_h1_tot < float(ls) else 0, f"1H_U{ls}"))

                for k, hd in cons["h1_handicaps"].items():
                    sp = float(hd["line"])
                    if hd["home_cover"] >= hd["away_cover"]:
                        market_recs["h1_hcp"].append((hd["home_cover"], 1 if (act_h1_mar + sp) > 0 else 0, k))
                    else:
                        market_recs["h1_hcp"].append((hd["away_cover"], 1 if (act_h1_mar + sp) < 0 else 0, f"away_1h_{-sp:+.1f}"))

                # HT/FT Double (H/H vs A/A)
                p_hh = cons["ht_ft"]["H/H"]
                p_aa = cons["ht_ft"]["A/A"]
                won_hh = 1 if (act_h1_mar > 0 and act_mar > 0) else 0
                won_aa = 1 if (act_h1_mar < 0 and act_mar < 0) else 0
                if p_hh >= p_aa:
                    market_recs["ht_ft_double"].append((p_hh, won_hh, f"{gd}:H/H"))
                else:
                    market_recs["ht_ft_double"].append((p_aa, won_aa, f"{gd}:A/A"))

        # Ingest batch strictly AFTER date predictions
        profiler.ingest_day_batch(batch)

    n_oos = len(outcomes_3w)

    def _band_table(recs: list[tuple[float, int, str]], thresholds: list[float]) -> list[dict[str, Any]]:
        rows = []
        for th in thresholds:
            sub = [(p, y) for p, y, _ in recs if p >= th]
            if not sub:
                continue
            wins = sum(y for _, y in sub)
            rows.append({
                "threshold": f">={int(round(th * 100))}%",
                "n": len(sub),
                "wins": wins,
                "hit_rate": round(wins / len(sub), 4),
                "avg_pred": round(sum(p for p, _ in sub) / len(sub), 4),
                "calibration_err": round((wins / len(sub)) - (sum(p for p, _ in sub) / len(sub)), 4),
            })
        return rows

    def _best_pick_per_match(recs: list[tuple[float, int, str]], n_lines: int) -> list[tuple[float, int, str]]:
        # Avoid counting 10 correlated lines per game when reporting alt-line hit counts if needed;
        # keep top-1 highest-confidence line inside band [0.65, 0.85] too!
        return recs

    n_h1 = len(h1_tot_abs)
    report: dict[str, Any] = {
        "n_total_dataset": total_processed,
        "n_oos": n_oos,
        "n_oos_non_draw": len(dnb_outcomes),
        "n_oos_with_halves": n_h1,
        "oos_start_date": oos_start_date,
        "warmup_min_games": warmup_min_games,
        "params": {
            "half_life_days": half_life_days,
            "shrink_k": shrink_k,
            "ridge_weight": ridge_weight,
            "t_df": t_df,
            "compress_2h": compress_2h,
            "analytic_weight": analytic_weight,
        },
        "gate_g1_zero_lookahead": {
            "violations": g1_lookahead_violations,
            "passed": g1_lookahead_violations == 0,
        },
        "gate_g2_3way_comparison": {
            "consensus_3w_logloss": three_way_logloss(triples_cons, outcomes_3w),
            "analytic_3w_logloss": three_way_logloss(triples_an, outcomes_3w),
            "mc_3w_logloss": three_way_logloss(triples_mc, outcomes_3w),
            "elo_3w_logloss": three_way_logloss(triples_elo, outcomes_3w),
            "constant_3w_logloss": three_way_logloss(triples_const, outcomes_3w),
            "consensus_dnb_logloss": binary_logloss(dnb_probs_cons, dnb_outcomes),
            "elo_dnb_logloss": binary_logloss(dnb_probs_elo, dnb_outcomes),
            "constant_dnb_logloss": binary_logloss(dnb_probs_const, dnb_outcomes),
            "consensus_dnb_brier": brier_score(dnb_probs_cons, dnb_outcomes),
            "elo_dnb_brier": brier_score(dnb_probs_elo, dnb_outcomes),
            "consensus_dnb_acc": round(sum(1 for p, y in zip(dnb_probs_cons, dnb_outcomes) if (p >= 0.5) == (y == 1)) / max(1, len(dnb_outcomes)), 4),
            "elo_dnb_acc": round(sum(1 for p, y in zip(dnb_probs_elo, dnb_outcomes) if (p >= 0.5) == (y == 1)) / max(1, len(dnb_outcomes)), 4),
        },
        "gate_g3_calibration": {
            "ft_total_mae": round(sum(ft_tot_abs) / max(1, n_oos), 3),
            "ft_total_bias": round(sum(ft_tot_err) / max(1, n_oos), 3),
            "ft_margin_mae": round(sum(ft_mar_abs) / max(1, n_oos), 3),
            "ft_margin_bias": round(sum(ft_mar_err) / max(1, n_oos), 3),
            "h1_total_mae": round(sum(h1_tot_abs) / max(1, n_h1), 3),
            "h1_total_bias": round(sum(h1_tot_err) / max(1, n_h1), 3),
            "ft_total_p10_p90_cov": round(sum(tot_in_p10_p90) / max(1, n_oos), 4),
            "ft_margin_p10_p90_cov": round(sum(mar_in_p10_p90) / max(1, n_oos), 4),
            "h1_total_p10_p90_cov": round(sum(h1t_in_p10_p90) / max(1, n_h1), 4),
            "dnb_calibration_buckets": calibration_buckets(dnb_probs_cons, dnb_outcomes),
        },
        "gate_g4_alignment_tiers": {
            tier: {
                "n": d["n"],
                "dnb_acc": round(sum(1 for p, y in zip(d["dnb_p"], d["dnb_y"]) if (p >= 0.5) == (y == 1)) / max(1, len(d["dnb_y"])), 4),
                "dnb_logloss": binary_logloss(d["dnb_p"], d["dnb_y"]),
                "3w_logloss": three_way_logloss(d["triples"], d["y3"]),
            }
            for tier, d in sorted(align_stats.items())
        },
        "gender_breakdown": {
            gd: {
                "n": d["n"],
                "3w_logloss": three_way_logloss(d["triples"], d["y3"]),
                "dnb_acc": round(sum(1 for p, y in zip(d["dnb_p"], d["dnb_y"]) if (p >= 0.5) == (y == 1)) / max(1, len(d["dnb_y"])), 4),
                "ft_total_mae": round(sum(d["tot_abs"]) / max(1, d["n"]), 3),
                "ft_total_bias": round(sum(d["tot_err"]) / max(1, d["n"]), 3),
                "ft_total_p10_p90": round(sum(d["p10_90_t"]) / max(1, d["n"]), 4),
                "ft_margin_p10_p90": round(sum(d["p10_90_m"]) / max(1, d["n"]), 4),
            }
            for gd, d in sorted(gender_stats.items())
        },
        "gate_g5_market_thresholds": {
            "reg_3way_fav": _band_table(market_recs["reg_3way_fav"], [0.55, 0.60, 0.65, 0.70, 0.75, 0.80]),
            "double_chance_fav": _band_table(market_recs["dc_fav"], [0.70, 0.75, 0.80, 0.85, 0.90]),
            "ft_ou_base_line": _band_table(market_recs["ft_ou_base"], [0.55, 0.60, 0.65, 0.70]),
            "h1_ou_base_line": _band_table(market_recs["h1_ou_base"], [0.55, 0.60, 0.65, 0.70]),
            "h1_ou_menu": _band_table(market_recs["h1_ou_menu"], [0.65, 0.70, 0.75, 0.80]),
            "h1_handicaps": _band_table(market_recs["h1_hcp"], [0.65, 0.70, 0.75, 0.80]),
            "team_totals_menu": _band_table(market_recs["team_total_all"], [0.65, 0.70, 0.75, 0.80]),
            "ht_ft_double": _band_table(market_recs["ht_ft_double"], [0.55, 0.60, 0.65, 0.70, 0.75, 0.80]),
            "ft_alt_handicaps": _band_table(market_recs["ft_alt_hcp"], [0.70, 0.75, 0.80, 0.85]),
        },
    }

    if save_report:
        REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        with REPORT_PATH.open("w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)

    if verbose:
        g2 = report["gate_g2_3way_comparison"]
        g3 = report["gate_g3_calibration"]
        print(f"OOS Handball Backtest: N={n_oos} (non-draw={len(dnb_outcomes)}, halves={n_h1}) | G1 violations={g1_lookahead_violations}")
        print(f"  3-Way LogLoss: Cons={g2['consensus_3w_logloss']} | An={g2['analytic_3w_logloss']} | MC={g2['mc_3w_logloss']} | Elo={g2['elo_3w_logloss']} | Const={g2['constant_3w_logloss']}")
        print(f"  DNB LogLoss:   Cons={g2['consensus_dnb_logloss']} | Elo={g2['elo_dnb_logloss']} | Const={g2['constant_dnb_logloss']} | Acc: Cons={g2['consensus_dnb_acc']:.1%} vs Elo={g2['elo_dnb_acc']:.1%}")
        print(f"  Calibration:   FT Tot MAE={g3['ft_total_mae']} bias={g3['ft_total_bias']:+.3f} (P10-90={g3['ft_total_p10_p90_cov']:.1%}) | Marg MAE={g3['ft_margin_mae']} bias={g3['ft_margin_bias']:+.3f} (P10-90={g3['ft_margin_p10_p90_cov']:.1%})")
        print(f"                 1H Tot MAE={g3['h1_total_mae']} bias={g3['h1_total_bias']:+.3f} (P10-90={g3['h1_total_p10_p90_cov']:.1%})")
        print("  G4 Alignment Tiers:", json.dumps(report["gate_g4_alignment_tiers"]))
        print("  Gender Breakdown:", json.dumps(report["gender_breakdown"]))
        for mname, rows in report["gate_g5_market_thresholds"].items():
            summary = " | ".join(f"{r['threshold']}: {r['hit_rate']:.1%} (n={r['n']})" for r in rows)
            print(f"  {mname:20s}: {summary}")

    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Walk-forward validation for Handball engine.")
    parser.add_argument("--sims", type=int, default=2000)
    parser.add_argument("--ridge-weight", type=float, default=0.80)
    parser.add_argument("--half-life", type=float, default=55.0)
    parser.add_argument("--shrink-k", type=float, default=7.0)
    parser.add_argument("--t-df", type=float, default=14.0)
    parser.add_argument("--compress-2h", type=float, default=0.14)
    parser.add_argument("--oos-start", default="2024-09-01")
    args = parser.parse_args()
    run_backtest(
        n_sims=args.sims,
        ridge_weight=args.ridge_weight,
        half_life_days=args.half_life,
        shrink_k=args.shrink_k,
        t_df=args.t_df,
        compress_2h=args.compress_2h,
        oos_start_date=args.oos_start,
    )


if __name__ == "__main__":
    main()
