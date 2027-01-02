"""
Zero-Lookahead Multi-Season Walk-Forward Validation Suite for NHL, AHL, & PWHL.

Verifies out-of-sample calibration and predictive lift over naive baselines across:
  1. Full-Game Moneyline (Incl. OT/SO): LogLoss, Brier, Accuracy, Calibration Bands, Alignment Tiers
  2. Regulation 60m (3-Way Home / Draw / Away): 3-class LogLoss & Brier vs constant base rates
  3. Full-Game Totals (4.5, 5.5, 6.5): Mean bias check, MAE, Brier, Over/Under hit rates
  4. Puckline (+/-1.5): Fav -1.5 and Dog +1.5 predicted prob vs actual cover rate
  5. 1st Period Totals (1P O/U 1.5) and Both Teams Score 2+ (BTTS 2+)
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys
import time
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hockey.fetch_hockey import DATA_DIR, load_matches_store
from hockey.poisson_mc_hockey import predict_hockey_consensus
from hockey.team_profiles import (
    EURO_TIER_A_LEAGUES,
    EURO_TIER_B_LEAGUES,
    NORTH_AMERICA_LEAGUES,
    ZeroLookaheadHockeyProfiler,
    extract_hockey_appearances,
    group_by_match_date,
)

REPORT_PATH = DATA_DIR / "walkforward_validation_report.json"


def _logloss_bin(p: float, y: int) -> float:
    p_c = max(1e-6, min(1.0 - 1e-6, float(p)))
    return -(y * math.log(p_c) + (1 - y) * math.log(1.0 - p_c))


def _logloss_3way(probs: tuple[float, float, float], outcome_idx: int) -> float:
    p_c = max(1e-6, min(1.0 - 1e-6, float(probs[outcome_idx])))
    return -math.log(p_c)


def _summarize_slice(records: list[dict[str, Any]], label: str) -> dict[str, Any]:
    n = len(records)
    if n == 0:
        return {"label": label, "n": 0}

    base_home = sum(r["y_home"] for r in records) / n
    ll_const = sum(_logloss_bin(base_home, r["y_home"]) for r in records) / n
    ll_elo = sum(_logloss_bin(r["p_home_elo"], r["y_home"]) for r in records) / n
    br_elo = sum((r["p_home_elo"] - r["y_home"]) ** 2 for r in records) / n
    acc_elo = sum(1 for r in records if (r["p_home_elo"] >= 0.5) == bool(r["y_home"])) / n

    summary: dict[str, Any] = {
        "label": label,
        "n": n,
        "base_home_win_rate": round(base_home, 4),
        "const_logloss": round(ll_const, 5),
        "winner_metrics": {
            "elo_baseline": {
                "logloss": round(ll_elo, 5),
                "brier": round(br_elo, 5),
                "accuracy": round(acc_elo, 4),
            }
        },
    }

    for model_key, prob_col in (
        ("analytic", "p_home_an"),
        ("monte_carlo", "p_home_mc"),
        ("consensus", "p_home_con"),
    ):
        ll = sum(_logloss_bin(r[prob_col], r["y_home"]) for r in records) / n
        br = sum((r[prob_col] - r["y_home"]) ** 2 for r in records) / n
        acc = sum(1 for r in records if (r[prob_col] >= 0.5) == bool(r["y_home"])) / n
        summary["winner_metrics"][model_key] = {
            "logloss": round(ll, 5),
            "brier": round(br, 5),
            "accuracy": round(acc, 4),
        }

    # Favorite calibration bands
    bands = [(0.50, 0.55), (0.55, 0.60), (0.60, 0.65), (0.65, 0.70), (0.70, 1.01)]
    cal: list[dict[str, Any]] = []
    for lo, hi in bands:
        sub = [r for r in records if lo <= max(r["p_home_con"], 1.0 - r["p_home_con"]) < hi]
        if not sub:
            continue
        hits = sum(
            1 for r in sub
            if (r["y_home"] == 1 if r["p_home_con"] >= 0.5 else r["y_home"] == 0)
        )
        cal.append({
            "band": f"{int(lo * 100)}-{int(min(100, hi * 100))}%" if hi <= 1.0 else "70%+",
            "n": len(sub),
            "pred_fav_prob": round(sum(max(r["p_home_con"], 1.0 - r["p_home_con"]) for r in sub) / len(sub), 4),
            "actual_hit": round(hits / len(sub), 4),
        })
    summary["calibration_bands"] = cal

    # Alignment tiers
    alns = {}
    for tier in ("STRONG", "LEAN", "TOSSUP", "DISCORDANT"):
        sub = [r for r in records if r["alignment"] == tier]
        if not sub:
            continue
        hits = sum(1 for r in sub if (r["p_home_con"] >= 0.5) == bool(r["y_home"]))
        alns[tier] = {"n": len(sub), "accuracy": round(hits / len(sub), 4)}
    summary["alignments"] = alns

    # Regulation 60m 3-Way
    cnt_reg = [sum(1 for r in records if r["y_reg_idx"] == k) / n for k in (0, 1, 2)]
    ll_reg_const = sum(_logloss_3way(tuple(cnt_reg), r["y_reg_idx"]) for r in records) / n
    ll_reg_con = sum(_logloss_3way(r["reg_probs"], r["y_reg_idx"]) for r in records) / n
    summary["regulation_60m"] = {
        "actual_shares_h_d_a": [round(x, 4) for x in cnt_reg],
        "pred_avg_h_d_a": [
            round(sum(r["reg_probs"][k] for r in records) / n, 4) for k in (0, 1, 2)
        ],
        "logloss_model": round(ll_reg_con, 5),
        "logloss_const": round(ll_reg_const, 5),
        "draw_pred_avg": round(sum(r["reg_probs"][1] for r in records) / n, 4),
        "draw_actual": round(cnt_reg[1], 4),
    }

    # Totals O/U
    mean_pred_tot = sum(r["exp_total"] for r in records) / n
    mean_act_tot = sum(r["act_total"] for r in records) / n
    tot_mae = sum(abs(r["exp_total"] - r["act_total"]) for r in records) / n
    ou_summary: dict[str, Any] = {}
    for lstr in ("5.5", "6.5"):
        lv = float(lstr)
        base_ov = sum(1 for r in records if r["act_total"] > lv) / n
        ll_c = sum(_logloss_bin(base_ov, 1 if r["act_total"] > lv else 0) for r in records) / n
        ll_m = sum(_logloss_bin(r["totals_ou"][lstr]["over"], 1 if r["act_total"] > lv else 0) for r in records) / n
        o55 = [r for r in records if r["totals_ou"][lstr]["over"] >= 0.55]
        o60 = [r for r in records if r["totals_ou"][lstr]["over"] >= 0.60]
        u55 = [r for r in records if r["totals_ou"][lstr]["under"] >= 0.55]
        u60 = [r for r in records if r["totals_ou"][lstr]["under"] >= 0.60]
        ou_summary[lstr] = {
            "pred_over_avg": round(sum(r["totals_ou"][lstr]["over"] for r in records) / n, 4),
            "actual_over_rate": round(base_ov, 4),
            "logloss_model": round(ll_m, 5),
            "logloss_const": round(ll_c, 5),
            "over_55+": {"n": len(o55), "hit": round(sum(1 for r in o55 if r["act_total"] > lv) / len(o55), 4)} if o55 else {"n": 0},
            "over_60+": {"n": len(o60), "hit": round(sum(1 for r in o60 if r["act_total"] > lv) / len(o60), 4)} if o60 else {"n": 0},
            "under_55+": {"n": len(u55), "hit": round(sum(1 for r in u55 if r["act_total"] < lv) / len(u55), 4)} if u55 else {"n": 0},
            "under_60+": {"n": len(u60), "hit": round(sum(1 for r in u60 if r["act_total"] < lv) / len(u60), 4)} if u60 else {"n": 0},
        }
    summary["totals"] = {
        "mean_pred": round(mean_pred_tot, 3),
        "mean_actual": round(mean_act_tot, 3),
        "bias_pred_minus_act": round(mean_pred_tot - mean_act_tot, 3),
        "mae": round(tot_mae, 3),
        "ou": ou_summary,
    }

    # Puckline -1.5 (Favorite -1.5 & Dog +1.5)
    fav_m15_probs = [
        (r["pl_h_m15"] if r["p_home_con"] >= 0.5 else r["pl_a_m15"], r["y_fav_m15"])
        for r in records
    ]
    dog_p15_probs = [
        (1.0 - r["pl_h_m15"] if r["p_home_con"] >= 0.5 else 1.0 - r["pl_a_m15"], 1 - r["y_fav_m15"])
        for r in records
    ]
    summary["puckline"] = {
        "fav_-1.5_all": {
            "n": n,
            "avg_prob": round(sum(p for p, _ in fav_m15_probs) / n, 4),
            "hit_rate": round(sum(y for _, y in fav_m15_probs) / n, 4),
        },
        "dog_+1.5_all": {
            "n": n,
            "avg_prob": round(sum(p for p, _ in dog_p15_probs) / n, 4),
            "hit_rate": round(sum(y for _, y in dog_p15_probs) / n, 4),
        },
        "dog_+1.5_65+": {
            "n": len([x for x in dog_p15_probs if x[0] >= 0.65]),
            "avg_prob": round(sum(p for p, _ in dog_p15_probs if p >= 0.65) / max(1, len([x for x in dog_p15_probs if x[0] >= 0.65])), 4),
            "hit_rate": round(sum(y for p, y in dog_p15_probs if p >= 0.65) / max(1, len([x for x in dog_p15_probs if x[0] >= 0.65])), 4),
        },
        "fav_-1.5_40+": {
            "n": len([x for x in fav_m15_probs if x[0] >= 0.40]),
            "hit_rate": round(sum(y for p, y in fav_m15_probs if p >= 0.40) / max(1, len([x for x in fav_m15_probs if x[0] >= 0.40])), 4),
        },
    }

    # 1st Period O/U 1.5
    p1_act_ov = sum(1 for r in records if r["act_p1_tot"] > 1.5) / n
    ll_p1_c = sum(_logloss_bin(p1_act_ov, 1 if r["act_p1_tot"] > 1.5 else 0) for r in records) / n
    ll_p1_m = sum(_logloss_bin(r["p1_o15"], 1 if r["act_p1_tot"] > 1.5 else 0) for r in records) / n
    p1_o55 = [r for r in records if r["p1_o15"] >= 0.55]
    p1_u50 = [r for r in records if (1.0 - r["p1_o15"]) >= 0.50]
    summary["first_period_ou_1_5"] = {
        "mean_pred": round(sum(r["exp_p1_tot"] for r in records) / n, 3),
        "mean_actual": round(sum(r["act_p1_tot"] for r in records) / n, 3),
        "pred_over_prob": round(sum(r["p1_o15"] for r in records) / n, 4),
        "actual_over_rate": round(p1_act_ov, 4),
        "logloss_model": round(ll_p1_m, 5),
        "logloss_const": round(ll_p1_c, 5),
        "over_55+": {"n": len(p1_o55), "hit": round(sum(1 for r in p1_o55 if r["act_p1_tot"] > 1.5) / len(p1_o55), 4)} if p1_o55 else {"n": 0},
        "under_50+": {"n": len(p1_u50), "hit": round(sum(1 for r in p1_u50 if r["act_p1_tot"] < 1.5) / len(p1_u50), 4)} if p1_u50 else {"n": 0},
    }

    # BTTS 2+
    btts_act = sum(r["y_btts2"] for r in records) / n
    ll_bt_c = sum(_logloss_bin(btts_act, r["y_btts2"]) for r in records) / n
    ll_bt_m = sum(_logloss_bin(r["p_btts2"], r["y_btts2"]) for r in records) / n
    bt_60 = [r for r in records if r["p_btts2"] >= 0.60]
    summary["btts_2plus"] = {
        "pred_avg": round(sum(r["p_btts2"] for r in records) / n, 4),
        "actual_rate": round(btts_act, 4),
        "logloss_model": round(ll_bt_m, 5),
        "logloss_const": round(ll_bt_c, 5),
        "yes_60+": {"n": len(bt_60), "hit": round(sum(r["y_btts2"] for r in bt_60) / len(bt_60), 4)} if bt_60 else {"n": 0},
    }

    # Individual Team Totals (Both Incl. OT and 60m Reg)
    def _eval_tt_settlement(settle: str) -> dict[str, Any]:
        evals: list[tuple[float, float, int, float | None, int]] = []
        for r in records:
            tt_s = r["tt_ou"][settle]
            if settle == "incl_ot":
                hg, ag = r["act_h_fin"], r["act_a_fin"]
                eh, ea = r["exp_h"], r["exp_a"]
            else:
                hg, ag = r["act_h_reg"], r["act_a_reg"]
                eh, ea = None, None
            evals.append((tt_s["home"]["2.5"]["over"], tt_s["home"]["3.5"]["under"], hg, eh, r["opp_b2b_for_h"]))
            evals.append((tt_s["away"]["2.5"]["over"], tt_s["away"]["3.5"]["under"], ag, ea, r["opp_b2b_for_a"]))

        m = len(evals)
        y_o25 = [1 if g > 2.5 else 0 for _, _, g, _, _ in evals]
        y_u35 = [1 if g < 3.5 else 0 for _, _, g, _, _ in evals]
        base_o25 = sum(y_o25) / m
        base_u35 = sum(y_u35) / m
        o25_65 = [(g, b2b) for p25, _, g, _, b2b in evals if p25 >= 0.65]
        o25_70 = [g for p25, _, g, _, _ in evals if p25 >= 0.70]
        u35_65 = [g for _, p35, g, _, _ in evals if p35 >= 0.65]
        u35_70 = [g for _, p35, g, _, _ in evals if p35 >= 0.70]
        b2b_65 = [g for g, b2b in o25_65 if b2b == 1]

        out: dict[str, Any] = {
            "n_team_games": m,
            "mean_actual": round(sum(g for _, _, g, _, _ in evals) / m, 3),
            "over_2_5": {
                "pred_avg": round(sum(p for p, _, _, _, _ in evals) / m, 4),
                "actual_rate": round(base_o25, 4),
                "logloss_model": round(sum(_logloss_bin(p, y) for (p, _, _, _, _), y in zip(evals, y_o25)) / m, 5),
                "logloss_const": round(sum(_logloss_bin(base_o25, y) for y in y_o25) / m, 5),
                "conf_65+": {"n": len(o25_65), "hit": round(sum(1 for g, _ in o25_65 if g > 2.5) / len(o25_65), 4)} if o25_65 else {"n": 0},
                "conf_70+": {"n": len(o25_70), "hit": round(sum(1 for g in o25_70 if g > 2.5) / len(o25_70), 4)} if o25_70 else {"n": 0},
                "conf_65+_vs_b2b": {"n": len(b2b_65), "hit": round(sum(1 for g in b2b_65 if g > 2.5) / len(b2b_65), 4)} if b2b_65 else {"n": 0},
            },
            "under_3_5": {
                "pred_avg": round(sum(p for _, p, _, _, _ in evals) / m, 4),
                "actual_rate": round(base_u35, 4),
                "logloss_model": round(sum(_logloss_bin(p, y) for (_, p, _, _, _), y in zip(evals, y_u35)) / m, 5),
                "logloss_const": round(sum(_logloss_bin(base_u35, y) for y in y_u35) / m, 5),
                "conf_65+": {"n": len(u35_65), "hit": round(sum(1 for g in u35_65 if g < 3.5) / len(u35_65), 4)} if u35_65 else {"n": 0},
                "conf_70+": {"n": len(u35_70), "hit": round(sum(1 for g in u35_70 if g < 3.5) / len(u35_70), 4)} if u35_70 else {"n": 0},
            },
        }
        if settle == "incl_ot":
            out["mean_pred"] = round(sum(e for _, _, _, e, _ in evals if e is not None) / m, 3)
            out["mae"] = round(sum(abs(g - e) for _, _, g, e, _ in evals if e is not None) / m, 3)
        return out

    summary["team_totals"] = {
        "incl_ot": _eval_tt_settlement("incl_ot"),
        "reg_60m": _eval_tt_settlement("reg_60m"),
    }

    return summary


def run_walkforward(
    min_prior: int = 8,
    mc_sims: int = 4000,
    half_life_days: float = 45.0,
    shrink_k: float = 12.0,
    xg_weight: float = 0.65,
    sog_weight: float = 0.50,
    goalie_weight: float = 0.55,
    tie_boost: float = 0.16,
    en1_eng: float = 0.18,
    en1_tie: float = 0.12,
    en2_eng: float = 0.20,
) -> dict[str, Any]:
    matches = load_matches_store()
    ordered = extract_hockey_appearances(matches)
    batches = group_by_match_date(ordered)

    profiler = ZeroLookaheadHockeyProfiler(
        half_life_days=half_life_days,
        shrink_k=shrink_k,
        xg_weight=xg_weight,
        sog_weight=sog_weight,
    )
    t0 = time.time()
    records: list[dict[str, Any]] = []

    for match_date, batch in batches:
        for m, h_app, a_app in batch:
            lg = m["league"]
            # Predict strictly BEFORE ingesting batch!
            hp = profiler.build_profile(lg, h_app.team, match_date, assigned_goalie_key=None)
            ap = profiler.build_profile(lg, a_app.team, match_date, assigned_goalie_key=None)
            if min(hp.matches_played, ap.matches_played) < min_prior:
                continue

            base = profiler.league_baseline(lg)
            pred = predict_hockey_consensus(
                hp,
                ap,
                match_id=m["match_id"],
                baseline=base,
                n_sims=mc_sims,
                goalie_weight=goalie_weight,
                tie_boost=tie_boost,
                en1_eng=en1_eng,
                en1_tie=en1_tie,
                en2_eng=en2_eng,
            )
            c = pred["consensus"]
            an = pred["analytic"]
            mc = pred["monte_carlo"]

            # Elo baseline prob for fair comparison
            p_home_elo = 1.0 / (1.0 + math.pow(10.0, (ap.elo - (hp.elo + 32.0)) / 400.0))

            y_home = int(h_app.won_final)
            y_reg_idx = 0 if h_app.reg_gf > a_app.reg_gf else (1 if h_app.reg_gf == a_app.reg_gf else 2)
            fin_diff = h_app.final_gf - a_app.final_gf
            fav_is_home = c["p_home_win"] >= 0.5
            y_fav_m15 = 1 if (fin_diff >= 2 if fav_is_home else fin_diff <= -2) else 0

            records.append({
                "match_id": m["match_id"],
                "league": lg,
                "season": m.get("season", ""),
                "match_date": match_date,
                "y_home": y_home,
                "y_reg_idx": y_reg_idx,
                "act_total": h_app.final_gf + a_app.final_gf,
                "act_p1_tot": h_app.p1_gf + a_app.p1_gf,
                "y_btts2": 1 if (h_app.final_gf >= 2 and a_app.final_gf >= 2) else 0,
                "y_fav_m15": y_fav_m15,
                "p_home_elo": round(p_home_elo, 4),
                "p_home_an": an["p_home_win"],
                "p_home_mc": mc["p_home_win"],
                "p_home_con": c["p_home_win"],
                "alignment": c["alignment"],
                "reg_probs": (c["reg_60m"]["home"], c["reg_60m"]["draw"], c["reg_60m"]["away"]),
                "exp_total": c["expected_total_goals"],
                "exp_p1_tot": c["expected_p1_total"],
                "exp_h": c["expected_home_goals"],
                "exp_a": c["expected_away_goals"],
                "act_h_fin": h_app.final_gf,
                "act_a_fin": a_app.final_gf,
                "act_h_reg": h_app.reg_gf,
                "act_a_reg": a_app.reg_gf,
                "opp_b2b_for_h": 1 if ap.is_b2b else 0,
                "opp_b2b_for_a": 1 if hp.is_b2b else 0,
                "totals_ou": c["totals_ou"],
                "tt_ou": c["team_totals_ou"],
                "p1_o15": c["p1_ou"]["1.5"]["over"],
                "p_btts2": c["btts_2plus"],
                "pl_h_m15": c["puckline"]["home_-1.5"],
                "pl_a_m15": c["puckline"]["away_-1.5"],
            })

        profiler.ingest_day_batch(batch)

    elapsed = round(time.time() - t0, 2)
    all_ordered = list(NORTH_AMERICA_LEAGUES) + list(EURO_TIER_A_LEAGUES) + list(EURO_TIER_B_LEAGUES)
    present_lgs = [lg for lg in all_ordered if any(r["league"] == lg for r in records)]
    for lg in sorted({r["league"] for r in records}):
        if lg not in present_lgs:
            present_lgs.append(lg)

    euro_set = set(EURO_TIER_A_LEAGUES) | set(EURO_TIER_B_LEAGUES)
    na_set = set(NORTH_AMERICA_LEAGUES)

    report: dict[str, Any] = {
        "runtime_sec": elapsed,
        "min_prior": min_prior,
        "mc_sims": mc_sims,
        "params": {
            "half_life_days": half_life_days,
            "shrink_k": shrink_k,
            "xg_weight": xg_weight,
            "sog_weight": sog_weight,
            "goalie_weight": goalie_weight,
            "tie_boost": tie_boost,
            "en1_eng": en1_eng,
            "en1_tie": en1_tie,
            "en2_eng": en2_eng,
        },
        "all_leagues": _summarize_slice(records, f"All Leagues (NA + Europe, min_prior>={min_prior})"),
        "north_america": _summarize_slice([r for r in records if r["league"] in na_set], "North America (NHL/AHL/PWHL/NCAA)"),
        "europe": _summarize_slice([r for r in records if r["league"] in euro_set], "Europe (Tier A+B)"),
        "europe_tier_a": _summarize_slice([r for r in records if r["league"] in set(EURO_TIER_A_LEAGUES)], "Europe Tier A (OddsAPI)"),
        "europe_tier_b": _summarize_slice([r for r in records if r["league"] in set(EURO_TIER_B_LEAGUES)], "Europe Tier B"),
        "by_league": {
            lg: _summarize_slice([r for r in records if r["league"] == lg], f"{lg} Out-of-Sample")
            for lg in present_lgs
        },
        "season_2026_27_oos": _summarize_slice(
            [r for r in records if r["match_date"] >= "2026-10-01"],
            "2026-27 Strictly Out-of-Sample",
        ),
    }
    REPORT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Walk-forward backtest for Hockey Engine")
    parser.add_argument("--min-prior", type=int, default=8)
    parser.add_argument("--mc-sims", type=int, default=4000)
    args = parser.parse_args()

    rep = run_walkforward(min_prior=args.min_prior, mc_sims=args.mc_sims)
    print(f"Walk-forward done in {rep['runtime_sec']}s -> {REPORT_PATH.name}")
    for key in ("all_leagues", "north_america", "europe", "europe_tier_a", "europe_tier_b", "season_2026_27_oos"):
        s = rep[key]
        print(f"\n=== {s['label']} (n={s.get('n')}) ===")
        if s.get("n"):
            print("  Winner:", s["winner_metrics"], "| Const LL:", s["const_logloss"])
            print("  Alignments:", s["alignments"])
            print("  Reg 60m:", s["regulation_60m"])
            print("  Totals:", s["totals"])
            print("  Team Totals:", s["team_totals"])
            print("  Puckline:", s["puckline"])
            print("  1P O1.5:", s["first_period_ou_1_5"])
            print("  BTTS 2+:", s["btts_2plus"])
    for lg, s in rep["by_league"].items():
        if s.get("n"):
            wm = s["winner_metrics"]
            tt_o25 = s["team_totals"]["incl_ot"]["over_2_5"]
            print(
                f"\n[{lg}] n={s['n']} | Con Acc={wm['consensus']['accuracy']} "
                f"LL={wm['consensus']['logloss']} (Elo LL={wm['elo_baseline']['logloss']}, Const LL={s['const_logloss']}) "
                f"| Reg60 LL={s['regulation_60m']['logloss_model']} (Const {s['regulation_60m']['logloss_const']}) "
                f"| Tot bias={s['totals']['bias_pred_minus_act']} | TT O2.5 65+={tt_o25.get('conf_65+')}"
            )


if __name__ == "__main__":
    main()
