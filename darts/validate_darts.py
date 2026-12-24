"""
Strict zero-lookahead walk-forward backtest for PDC Darts prediction engines.

Evaluates:
  - Naive 3DA-only DP baseline
  - Top-Down Analytic DP (Skill + Fir9 "SIERA" + Hold/Break Log5 + Elo)
  - Visit-by-Visit 501 Monte Carlo simulator
  - Consensus Blend (Top-Down + Monte Carlo)

Reports clean strictly out-of-sample (unseen events 18..34) metrics as well as
post-warmup full metrics (events 7..34):
  1. Match Winner (LogLoss, Brier Score, Accuracy, Calibration Buckets, SIERA Discrepancy)
  2. Total Legs O/U (MAE, Over/Under accuracy at 8.5 / 9.5 by confidence edge)
  3. Leg Handicaps (-1.5 / +1.5 / -2.5 accuracy & calibration)
  4. Total 180s Props (MAE, correlation, Over/Under hit rates at 3.5 / 4.5 / 5.5)
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
import sys
import time
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from darts.fetch_dartconnect import load_matches_store
from darts.monte_carlo_darts import predict_consensus
from darts.player_profiles import (
    DEFAULT_TOUR_BASELINE,
    ZeroLookaheadProfiler,
    extract_appearances,
    group_by_event_date,
)
from darts.top_down_darts import _logit, _sigmoid, _solve_dp_given_starter, race_to_for_round, summarize_scorelines

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_PATH = BASE_DIR / "data" / "darts" / "darts_matches.json"
OUT_REPORT_PATH = BASE_DIR / "data" / "darts" / "walkforward_validation_report.json"


def _logloss(p: float, y: int) -> float:
    p = max(1e-6, min(1.0 - 1e-6, p))
    return -(y * math.log(p) + (1 - y) * math.log(1.0 - p))


def _brier(p: float, y: int) -> float:
    return (p - y) ** 2


def _naive_3da_dp(home_3da: float, away_3da: float, race_to: int, tour_hold: float) -> dict[str, Any]:
    """Simple 3DA-only DP baseline for apples-to-apples comparison."""
    base_logit = _logit(tour_hold)
    diff = home_3da - away_3da
    p_hh = _sigmoid(base_logit + 0.088 * diff)
    p_ah = _sigmoid(base_logit - 0.088 * diff)
    s_h = _solve_dp_given_starter(p_hh, p_ah, race_to, "home")
    s_a = _solve_dp_given_starter(p_hh, p_ah, race_to, "away")
    mixed = {k: 0.5 * s_h.get(k, 0.0) + 0.5 * s_a.get(k, 0.0) for k in set(s_h) | set(s_a)}
    return summarize_scorelines(mixed, race_to, 0.46)


def _summarize_slice(records: list[dict[str, Any]], label: str) -> dict[str, Any]:
    if not records:
        return {"label": label, "n": 0}
    n = len(records)

    # 1. Winner metrics per model
    winner_metrics: dict[str, dict[str, float]] = {}
    for model_key, prob_key in [
        ("naive_3da", "p_naive"),
        ("top_down", "p_td"),
        ("monte_carlo", "p_mc"),
        ("consensus", "p_cons"),
    ]:
        ll = sum(_logloss(r[prob_key], r["y_win"]) for r in records) / n
        br = sum(_brier(r[prob_key], r["y_win"]) for r in records) / n
        acc = sum(1 for r in records if (r[prob_key] >= 0.5) == (r["y_win"] == 1)) / n
        winner_metrics[model_key] = {
            "logloss": round(ll, 5),
            "brier": round(br, 5),
            "accuracy": round(acc, 4),
        }

    # 2. Calibration buckets for Consensus (always evaluate predicted favorite >= 50%)
    cal_buckets = [
        ("50-55%", 0.50, 0.55),
        ("55-60%", 0.55, 0.60),
        ("60-65%", 0.60, 0.65),
        ("65-70%", 0.65, 0.70),
        ("70-75%", 0.70, 0.75),
        ("75%+", 0.75, 1.01),
    ]
    calibration = []
    for b_label, lo, hi in cal_buckets:
        sub = []
        for r in records:
            p_fav = max(r["p_cons"], 1.0 - r["p_cons"])
            fav_won = 1 if ((r["p_cons"] >= 0.5 and r["y_win"] == 1) or (r["p_cons"] < 0.5 and r["y_win"] == 0)) else 0
            if lo <= p_fav < hi:
                sub.append((p_fav, fav_won, r))
        if sub:
            avg_p = sum(x[0] for x in sub) / len(sub)
            hit = sum(x[1] for x in sub) / len(sub)
            naive_fav_hits = sum(
                1 for _, _, r in sub if ((r["p_naive"] >= 0.5 and r["y_win"] == 1) or (r["p_naive"] < 0.5 and r["y_win"] == 0))
            ) / len(sub)
            calibration.append({
                "band": b_label,
                "n": len(sub),
                "model_prob": round(avg_p, 4),
                "actual_win_rate": round(hit, 4),
                "naive_3da_win_rate": round(naive_fav_hits, 4),
            })

    # 3. Alignment tiers
    alignments = {}
    for tier in ("STRONG", "LEAN", "TOSSUP", "DISCORDANT"):
        sub = [r for r in records if r["alignment"] == tier]
        if sub:
            hit = sum(1 for r in sub if (r["p_cons"] >= 0.5) == (r["y_win"] == 1)) / len(sub)
            alignments[tier] = {"n": len(sub), "accuracy": round(hit, 4)}

    # 4. Fir9 ("SIERA") vs 3DA discrepancy test:
    # Cases where Consensus & Naive disagree OR where Fir9-3DA gap differs by >= 2.0 between sides
    disagree = [r for r in records if (r["p_cons"] >= 0.5) != (r["p_naive"] >= 0.5)]
    disagree_summary = {"n": len(disagree)}
    if disagree:
        cons_wins = sum(1 for r in disagree if (r["p_cons"] >= 0.5) == (r["y_win"] == 1))
        disagree_summary["consensus_acc"] = round(cons_wins / len(disagree), 4)
        disagree_summary["naive_acc"] = round(1.0 - cons_wins / len(disagree), 4)

    # 5. Total Legs O/U (BO11 focus where race_to == 6, plus all matches MAE)
    bo11 = [r for r in records if r["race_to"] == 6]
    legs_mae_cons = sum(abs(r["exp_legs"] - r["actual_legs"]) for r in records) / n
    legs_mae_naive = sum(abs(r["exp_legs_naive"] - r["actual_legs"]) for r in records) / n
    legs_ou_eval = {}
    for line in ("8.5", "9.5"):
        line_val = float(line)
        sub_l = [r for r in bo11 if line in r["legs_ou"]]
        all_o_br = sum(_brier(r["legs_ou"][line]["over"], 1 if r["actual_legs"] > line_val else 0) for r in sub_l) / max(1, len(sub_l))
        # High-confidence O/U filters
        ov60 = [r for r in sub_l if r["legs_ou"][line]["over"] >= 0.60]
        un60 = [r for r in sub_l if r["legs_ou"][line]["under"] >= 0.60]
        un65 = [r for r in sub_l if r["legs_ou"][line]["under"] >= 0.65]
        ov55 = [r for r in sub_l if r["legs_ou"][line]["over"] >= 0.55]
        legs_ou_eval[line] = {
            "n_bo11": len(sub_l),
            "brier": round(all_o_br, 5),
            "over_55+": {"n": len(ov55), "hit": round(sum(1 for r in ov55 if r["actual_legs"] > line_val) / len(ov55), 4)} if ov55 else {"n": 0},
            "over_60+": {"n": len(ov60), "hit": round(sum(1 for r in ov60 if r["actual_legs"] > line_val) / len(ov60), 4)} if ov60 else {"n": 0},
            "under_60+": {"n": len(un60), "hit": round(sum(1 for r in un60 if r["actual_legs"] < line_val) / len(un60), 4)} if un60 else {"n": 0},
            "under_65+": {"n": len(un65), "hit": round(sum(1 for r in un65 if r["actual_legs"] < line_val) / len(un65), 4)} if un65 else {"n": 0},
        }

    # 6. Leg Handicap (-1.5 favorite) evaluation
    hcap_bands = {}
    for thresh_lbl, th in [("all_fav_-1.5", 0.50), ("55%+", 0.55), ("60%+", 0.60), ("65%+", 0.65)]:
        sub_h = []
        for r in records:
            # Favorite's -1.5 cover probability
            if r["p_cons"] >= 0.5:
                p_cov = r["handicaps"]["home_-1.5"]
                covered = 1 if (r["h_legs"] - r["a_legs"]) >= 2 else 0
            else:
                # Away -1.5 equals 1 - home_+1.5
                p_cov = 1.0 - r["handicaps"]["home_+1.5"]
                covered = 1 if (r["a_legs"] - r["h_legs"]) >= 2 else 0
            if p_cov >= th:
                sub_h.append((p_cov, covered))
        if sub_h:
            hcap_bands[thresh_lbl] = {
                "n": len(sub_h),
                "avg_prob": round(sum(x[0] for x in sub_h) / len(sub_h), 4),
                "hit_rate": round(sum(x[1] for x in sub_h) / len(sub_h), 4),
            }

    # 7. Total 180s validation
    e180_xs = [r["exp_180s"] for r in records]
    a180_ys = [r["actual_180s"] for r in records]
    mae_180 = sum(abs(x - y) for x, y in zip(e180_xs, a180_ys)) / n
    mx = sum(e180_xs) / n
    my = sum(a180_ys) / n
    cov = sum((x - mx) * (y - my) for x, y in zip(e180_xs, a180_ys))
    vx = math.sqrt(sum((x - mx) ** 2 for x in e180_xs))
    vy = math.sqrt(sum((y - my) ** 2 for y in a180_ys))
    corr_180 = cov / max(1e-9, vx * vy)

    ou_180_eval = {}
    for line in ("3.5", "4.5", "5.5"):
        lv = float(line)
        ov60 = [r for r in records if line in r["ou_180s"] and r["ou_180s"][line]["over"] >= 0.60]
        un60 = [r for r in records if line in r["ou_180s"] and r["ou_180s"][line]["under"] >= 0.60]
        ov65 = [r for r in records if line in r["ou_180s"] and r["ou_180s"][line]["over"] >= 0.65]
        un65 = [r for r in records if line in r["ou_180s"] and r["ou_180s"][line]["under"] >= 0.65]
        valid_l = [r for r in records if line in r["ou_180s"]]
        all_brier = sum(_brier(r["ou_180s"][line]["over"], 1 if r["actual_180s"] > lv else 0) for r in valid_l) / max(1, len(valid_l))
        ou_180_eval[line] = {
            "brier": round(all_brier, 5),
            "over_60+": {"n": len(ov60), "hit": round(sum(1 for r in ov60 if r["actual_180s"] > lv) / len(ov60), 4)} if ov60 else {"n": 0},
            "over_65+": {"n": len(ov65), "hit": round(sum(1 for r in ov65 if r["actual_180s"] > lv) / len(ov65), 4)} if ov65 else {"n": 0},
            "under_60+": {"n": len(un60), "hit": round(sum(1 for r in un60 if r["actual_180s"] < lv) / len(un60), 4)} if un60 else {"n": 0},
            "under_65+": {"n": len(un65), "hit": round(sum(1 for r in un65 if r["actual_180s"] < lv) / len(un65), 4)} if un65 else {"n": 0},
        }

    # 8. Most 180s H2H validation
    non_draw_180 = [r for r in records if r["h_180s"] != r["a_180s"]]
    dnb_eval = {}
    for th_lbl, th in (("all", 0.50), ("60%+", 0.60), ("65%+", 0.65), ("70%+", 0.70)):
        sub_m = []
        for r in non_draw_180:
            m180 = r["most_180s"]
            fav_home = m180["home_dnb"] >= 0.5
            p_fav = m180["home_dnb"] if fav_home else m180["away_dnb"]
            hit = 1 if ((r["h_180s"] > r["a_180s"]) == fav_home) else 0
            if p_fav >= th:
                sub_m.append((p_fav, hit))
        if sub_m:
            dnb_eval[th_lbl] = {
                "n": len(sub_m),
                "pred": round(sum(x[0] for x in sub_m) / len(sub_m), 4),
                "hit": round(sum(x[1] for x in sub_m) / len(sub_m), 4),
            }
    three_way_55 = []
    for r in records:
        m180 = r["most_180s"]
        fav_home = m180["home"] >= m180["away"]
        p_fav = m180["home"] if fav_home else m180["away"]
        hit = 1 if ((fav_home and r["h_180s"] > r["a_180s"]) or ((not fav_home) and r["a_180s"] > r["h_180s"])) else 0
        if p_fav >= 0.55:
            three_way_55.append((p_fav, hit))

    # 9. Player 180s O/U validation (> 1.5 and > 2.5 across both home & away appearances)
    player_180_eval = {}
    for line in ("1.5", "2.5"):
        lv = float(line)
        items = []
        for r in records:
            if line in r["h_180s_ou"]:
                items.append((r["h_180s_ou"][line]["over"], 1 if r["h_180s"] > lv else 0))
            if line in r["a_180s_ou"]:
                items.append((r["a_180s_ou"][line]["over"], 1 if r["a_180s"] > lv else 0))
        if items:
            ov60 = [y for p, y in items if p >= 0.60]
            un65 = [1 - y for p, y in items if (1.0 - p) >= 0.65]
            player_180_eval[line] = {
                "n": len(items),
                "pred": round(sum(p for p, _ in items) / len(items), 4),
                "actual": round(sum(y for _, y in items) / len(items), 4),
                "over_60+": {"n": len(ov60), "hit": round(sum(ov60) / len(ov60), 4)} if ov60 else {"n": 0},
                "under_65+": {"n": len(un65), "hit": round(sum(un65) / len(un65), 4)} if un65 else {"n": 0},
            }

    # 10. Highest Checkout O/U validation (Match max and Player >100.5)
    high_out_eval = {}
    for line in ("99.5", "100.5", "110.5", "120.5", "130.5", "169.5"):
        lv = float(line)
        pairs = sorted(
            ((r["high_out_ou"][line]["over"], 1 if r["actual_high_out"] > lv else 0) for r in records if line in r["high_out_ou"]),
            key=lambda kv: kv[0],
        )
        if not pairs:
            continue
        k20 = max(1, len(pairs) // 5)
        avg_p = sum(p for p, _ in pairs) / len(pairs)
        avg_y = sum(y for _, y in pairs) / len(pairs)
        ll_mod = sum(_logloss(p, y) for p, y in pairs) / len(pairs)
        ll_con = sum(_logloss(avg_y, y) for _, y in pairs) / len(pairs)
        ov65 = [y for p, y in pairs if p >= 0.65]
        ov70 = [y for p, y in pairs if p >= 0.70]
        un65 = [1 - y for p, y in pairs if (1.0 - p) >= 0.65]
        high_out_eval[line] = {
            "pred": round(avg_p, 4),
            "actual": round(avg_y, 4),
            "logloss_model": round(ll_mod, 5),
            "logloss_const": round(ll_con, 5),
            "bot20_actual": round(sum(y for _, y in pairs[:k20]) / k20, 4),
            "top20_actual": round(sum(y for _, y in pairs[-k20:]) / k20, 4),
            "over_65+": {"n": len(ov65), "hit": round(sum(ov65) / len(ov65), 4)} if ov65 else {"n": 0},
            "over_70+": {"n": len(ov70), "hit": round(sum(ov70) / len(ov70), 4)} if ov70 else {"n": 0},
            "under_65+": {"n": len(un65), "hit": round(sum(un65) / len(un65), 4)} if un65 else {"n": 0},
        }

    p_ho_pairs = sorted(
        [(r["h_ho_100"], 1 if r["h_actual_ho"] > 100.5 else 0) for r in records]
        + [(r["a_ho_100"], 1 if r["a_actual_ho"] > 100.5 else 0) for r in records],
        key=lambda kv: kv[0],
    )
    pk20 = max(1, len(p_ho_pairs) // 5)
    player_ho_eval = {
        "pred": round(sum(p for p, _ in p_ho_pairs) / len(p_ho_pairs), 4),
        "actual": round(sum(y for _, y in p_ho_pairs) / len(p_ho_pairs), 4),
        "bot20_actual": round(sum(y for _, y in p_ho_pairs[:pk20]) / pk20, 4),
        "top20_actual": round(sum(y for _, y in p_ho_pairs[-pk20:]) / pk20, 4),
    }

    return {
        "label": label,
        "n": n,
        "base_home_win_rate": round(sum(r["y_win"] for r in records) / n, 4),
        "winner_metrics": winner_metrics,
        "calibration_bands": calibration,
        "alignments": alignments,
        "consensus_vs_naive_disagree": disagree_summary,
        "legs_mae_consensus": round(legs_mae_cons, 4),
        "legs_mae_naive": round(legs_mae_naive, 4),
        "legs_ou_bo11": legs_ou_eval,
        "handicap_fav_-1.5": hcap_bands,
        "total_180s": {
            "mae": round(mae_180, 4),
            "corr": round(corr_180, 4),
            "mean_pred": round(mx, 3),
            "mean_actual": round(my, 3),
            "ou": ou_180_eval,
        },
        "most_180s": {
            "dnb": dnb_eval,
            "three_way_55+": {"n": len(three_way_55), "pred": round(sum(x[0] for x in three_way_55)/len(three_way_55), 4), "hit": round(sum(x[1] for x in three_way_55)/len(three_way_55), 4)} if three_way_55 else {"n": 0},
        },
        "player_180s_ou": player_180_eval,
        "high_checkout_ou": high_out_eval,
        "player_high_out_100": player_ho_eval,
    }


def run_walkforward(min_prior: int = 5, mc_sims: int = 2500, oos_start_event_idx: int = 17) -> dict[str, Any]:
    matches = load_matches_store(DATA_PATH)
    ordered = extract_appearances(matches)
    batches = group_by_event_date(ordered)

    profiler = ZeroLookaheadProfiler()
    t0 = time.time()
    all_eval_records: list[dict[str, Any]] = []

    for ev_idx, (match_date, batch) in enumerate(batches):
        if ev_idx >= 8:  # start evaluating once initial ~8 dates build baseline
            tour = profiler.tour_baseline()
            for idx_in_batch, (m, h_app, a_app) in enumerate(batch):
                if m.get("format_type") == "sets":
                    continue
                hp = profiler.build_profile(m["home"]["name"], match_date)
                ap = profiler.build_profile(m["away"]["name"], match_date)
                if hp.matches_played < min_prior or ap.matches_played < min_prior:
                    continue

                race_to = m.get("race_to") or max(h_app.legs_won, a_app.legs_won) or race_to_for_round(m.get("round_code"), fallback=6)
                naive = _naive_3da_dp(hp.three_da, ap.three_da, race_to, tour["hold_pct"])
                cons_out = predict_consensus(
                    hp,
                    ap,
                    round_code=m.get("round_code"),
                    race_to=race_to,
                    tour=tour,
                    mc_sims=mc_sims,
                    seed=10000 + ev_idx * 200 + idx_in_batch,
                )
                c = cons_out["consensus"]
                td = cons_out["top_down"]
                mc = cons_out["monte_carlo"]

                all_eval_records.append({
                    "ev_idx": ev_idx,
                    "match_date": match_date,
                    "match_id": m["match_id"],
                    "round_code": m.get("round_code"),
                    "race_to": race_to,
                    "min_mp": min(hp.matches_played, ap.matches_played),
                    "y_win": 1 if m["winner_side"] == "home" else 0,
                    "h_legs": h_app.legs_won,
                    "a_legs": a_app.legs_won,
                    "actual_legs": m["total_legs"],
                    "actual_180s": m["total_180s"],
                    "h_180s": h_app.c180,
                    "a_180s": a_app.c180,
                    "h_actual_ho": m["home"].get("high_out") or 0,
                    "a_actual_ho": m["away"].get("high_out") or 0,
                    "actual_high_out": max(m["home"].get("high_out") or 0, m["away"].get("high_out") or 0),
                    "p_naive": naive["p_home_win"],
                    "p_td": td["p_home_win"],
                    "p_mc": mc["p_home_win"],
                    "p_cons": c["p_home_win"],
                    "alignment": c["alignment"],
                    "exp_legs": c["expected_legs"],
                    "exp_legs_naive": naive["expected_legs"],
                    "legs_ou": c["total_legs_ou"],
                    "handicaps": c["handicaps"],
                    "exp_180s": c["expected_180s"],
                    "ou_180s": c["total_180s_ou"],
                    "h_180s_ou": c["home_180s_ou"],
                    "a_180s_ou": c["away_180s_ou"],
                    "most_180s": c["most_180s"],
                    "high_out_ou": c["high_out_ou"],
                    "h_ho_100": c["home_high_out_ou"]["100.5"]["over"],
                    "a_ho_100": c["away_high_out_ou"]["100.5"]["over"],
                })
        profiler.ingest_day_batch(batch)

    elapsed = time.time() - t0
    season_2026 = [r for r in all_eval_records if r["match_date"] >= "2026-01-01"]
    if not season_2026:
        season_2026 = [r for r in all_eval_records if r["ev_idx"] >= oos_start_event_idx]
    established_2026 = [r for r in season_2026 if r["min_mp"] >= 20]

    report = {
        "runtime_sec": round(elapsed, 2),
        "min_prior_matches": min_prior,
        "mc_sims": mc_sims,
        "all_post_warmup": _summarize_slice(all_eval_records, f"All Post-Warmup (min_prior>={min_prior})"),
        "strict_unseen_oos": _summarize_slice(season_2026, f"2026 Out-of-Sample Walk-Forward (min_prior>={min_prior})"),
        "strict_oos_established_players": _summarize_slice(established_2026, f"2026 Established Players (min_prior>=20)"),
    }
    OUT_REPORT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def _print_section(s: dict[str, Any]) -> None:
    print(f"\n=== {s['label']} (N={s['n']}, home_win={s.get('base_home_win_rate')}) ===")
    if s["n"] == 0:
        return
    print("  Winner Comparison:")
    for mk, mv in s["winner_metrics"].items():
        print(f"    {mk:12s}: LogLoss={mv['logloss']:.5f} | Brier={mv['brier']:.5f} | Acc={mv['accuracy']*100:5.2f}%")
    print("  Consensus vs Naive 3DA Disagreement:", s["consensus_vs_naive_disagree"])
    print("  Alignment Tiers:")
    for t, tv in s["alignments"].items():
        print(f"    {t:11s}: n={tv['n']:4d} | Acc={tv['accuracy']*100:5.2f}%")
    print("  Probability Calibration:")
    for row in s["calibration_bands"]:
        print(
            f"    {row['band']:7s}: n={row['n']:4d} | Pred={row['model_prob']*100:5.1f}% "
            f"| Actual={row['actual_win_rate']*100:5.1f}% | Naive3DA={row['naive_3da_win_rate']*100:5.1f}%"
        )
    print(f"  Total Legs MAE: Consensus={s['legs_mae_consensus']:.4f} vs Naive3DA={s['legs_mae_naive']:.4f}")
    for line, lv in s["legs_ou_bo11"].items():
        print(f"    BO11 O/U {line}: Brier={lv['brier']:.5f} | Over55%={lv['over_55+']} | Over60%={lv['over_60+']} | Under60%={lv['under_60+']} | Under65%={lv['under_65+']}")
    print("  Handicap Favorite -1.5:")
    for hb, hv in s["handicap_fav_-1.5"].items():
        print(f"    {hb:13s}: n={hv['n']:4d} | Pred={hv['avg_prob']*100:5.1f}% | Hit={hv['hit_rate']*100:5.1f}%")
    t180 = s["total_180s"]
    print(f"  Total 180s: MAE={t180['mae']:.4f}, r={t180['corr']:.4f} (pred={t180['mean_pred']:.2f} vs actual={t180['mean_actual']:.2f})")
    for line, lv in t180["ou"].items():
        print(f"    180s O/U {line}: Brier={lv['brier']:.5f} | Over60%={lv['over_60+']} | Over65%={lv['over_65+']} | Under60%={lv['under_60+']} | Under65%={lv['under_65+']}")
    print("  Most 180s H2H:", s.get("most_180s"))
    print("  Player 180s O/U:", s.get("player_180s_ou"))
    print("  Highest Checkout O/U:")
    for line, hv in (s.get("high_checkout_ou") or {}).items():
        print(f"    HO>{line:5s}: pred={hv['pred']*100:4.1f}% act={hv['actual']*100:4.1f}% | LL={hv['logloss_model']:.5f} (const {hv['logloss_const']:.5f}) | Bot20={hv['bot20_actual']*100:4.1f}% Top20={hv['top20_actual']*100:4.1f}% | O65={hv['over_65+']} U65={hv['under_65+']}")
    print("  Player HighOut >100.5:", s.get("player_high_out_100"))


def main() -> None:
    parser = argparse.ArgumentParser(description="Walk-forward validation of Darts prediction engine.")
    parser.add_argument("--min-prior", type=int, default=5)
    parser.add_argument("--mc-sims", type=int, default=2500)
    args = parser.parse_args()

    report = run_walkforward(min_prior=args.min_prior, mc_sims=args.mc_sims)
    print(f"Walk-forward completed in {report['runtime_sec']}s")
    _print_section(report["all_post_warmup"])
    _print_section(report["strict_unseen_oos"])
    _print_section(report["strict_oos_established_players"])


if __name__ == "__main__":
    main()
