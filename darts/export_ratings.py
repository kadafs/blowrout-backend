"""
PDC Darts Power Index Exporter (analogous to B-Index / T-Rank for Darts).

Generates data/darts/darts_power_rankings.json from strictly historical
DartConnect match logs with composite skill ratings, First-9 "SIERA" gaps,
Hold/Break mechanics, 180 prop rates, and recent L12 form momentum.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from darts.fetch_dartconnect import DATA_DIR, JSON_PATH, load_matches_store
from darts.player_profiles import ZeroLookaheadProfiler, extract_appearances, group_by_event_date
from darts.top_down_darts import compute_composite_skill

OUT_PATH = DATA_DIR / "darts_power_rankings.json"


def build_power_rankings(
    data_path: Path = JSON_PATH,
    min_matches: int = 10,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    matches = load_matches_store(data_path)
    ordered = extract_appearances(matches)
    batches = group_by_event_date(ordered)
    if not batches:
        raise RuntimeError(f"No matches in {data_path}")

    latest_date = batches[-1][0]
    target_date = (
        (datetime.strptime(latest_date, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
        if as_of_date is None
        else as_of_date
    )

    profiler = ZeroLookaheadProfiler()
    for d, batch in batches:
        if d < target_date:
            profiler.ingest_day_batch(batch)

    tour = profiler.tour_baseline()
    all_names = sorted(profiler.player_history.keys())

    rows: list[dict[str, Any]] = []
    for name in all_names:
        p = profiler.build_profile(name, target_date)
        if p.matches_played < min_matches:
            continue
        comp_skill = compute_composite_skill(p, tour)
        form_surge = p.three_da_recent - p.three_da
        # Underrated scoring signal ("SIERA Buy-Low"): elite Fir9 vs 3DA gap + high 180s
        siera_value_idx = (p.fir9 - tour["fir9"]) * 1.15 - max(0.0, (p.fir9_3da_gap - (tour["fir9"] - tour["three_da"]))) * 0.20
        rows.append({
            "name": p.name,
            "matches_played": p.matches_played,
            "legs_played": p.legs_played,
            "last_match_date": p.raw_matches[-1].match_date if p.raw_matches else None,
            "composite_skill": round(comp_skill, 2),
            "elo": round(p.elo, 1),
            "win_rate_pct": round(p.win_rate * 100.0, 1),
            "three_da": round(p.three_da, 2),
            "three_da_recent": round(p.three_da_recent, 2),
            "form_delta": round(form_surge, 2),
            "fir9": round(p.fir9, 2),
            "fir9_recent": round(p.fir9_recent, 2),
            "fir9_3da_gap": round(p.fir9_3da_gap, 2),
            "coe_pct": round(p.coe * 100.0, 1),
            "coe_recent_pct": round(p.coe_recent * 100.0, 1),
            "hold_pct": round(p.hold_pct * 100.0, 1),
            "hold_recent_pct": round(p.hold_pct_recent * 100.0, 1),
            "break_pct": round(p.break_pct * 100.0, 1),
            "break_recent_pct": round(p.break_pct_recent * 100.0, 1),
            "hold_plus_break": round((p.hold_pct + p.break_pct) * 100.0, 1),
            "r180_per_leg": round(p.r180_per_leg, 3),
            "r180_per_leg_recent": round(p.r180_per_leg_recent, 3),
            "r180_per_visit": round(p.r180_per_visit, 4),
            "r140_per_leg": round(p.r140_per_leg, 3),
            "r100_per_leg": round(p.r100_per_leg, 3),
            "avg_win_darts": round(p.avg_win_darts, 2),
            "le15_won_pct": round(p.le15_per_won_leg * 100.0, 1),
            "siera_score_idx": round(siera_value_idx, 2),
        })

    rows.sort(key=lambda r: -r["composite_skill"])
    for idx, r in enumerate(rows, 1):
        r["rank_overall"] = idx

    by_fir9 = sorted(rows, key=lambda r: -r["fir9"])
    for idx, r in enumerate(by_fir9, 1):
        r["rank_fir9"] = idx

    by_coe = sorted(rows, key=lambda r: -r["coe_pct"])
    for idx, r in enumerate(by_coe, 1):
        r["rank_coe"] = idx

    by_180 = sorted(rows, key=lambda r: -r["r180_per_leg"])
    for idx, r in enumerate(by_180, 1):
        r["rank_180"] = idx

    export = {
        "generated_as_of": target_date,
        "latest_match_date": latest_date,
        "total_matches_ingested": sum(len(b) for d, b in batches if d < target_date),
        "ranked_players": len(rows),
        "min_matches": min_matches,
        "tour_baseline": {k: round(v, 4) for k, v in tour.items()},
        "players": rows,
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(export, indent=2), encoding="utf-8")
    return export


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate PDC Darts Power Rankings JSON.")
    parser.add_argument("--min-matches", type=int, default=15)
    parser.add_argument("--as-of", type=str, default=None)
    parser.add_argument("--top", type=int, default=25)
    args = parser.parse_args()

    out = build_power_rankings(min_matches=args.min_matches, as_of_date=args.as_of)
    print(
        f"Exported {out['ranked_players']} players (min_matches={out['min_matches']}, "
        f"matches={out['total_matches_ingested']}, latest={out['latest_match_date']}) -> {OUT_PATH}"
    )
    print("\nTOP PDC POWER INDEX:")
    print(f"{'#':>3}  {'Player':<23} {'MP':>4} {'Skill':>6} {'Elo':>6} {'3DA':>6} {'Fir9':>6} {'COE%':>5} {'Hold%':>5} {'Brk%':>5} {'180/L':>6} {'L12d':>6}")
    print("-" * 98)
    for r in out["players"][: args.top]:
        print(
            f"{r['rank_overall']:>3}  {r['name']:<23} {r['matches_played']:>4} "
            f"{r['composite_skill']:>6.2f} {r['elo']:>6.1f} {r['three_da']:>6.2f} {r['fir9']:>6.2f} "
            f"{r['coe_pct']:>5.1f} {r['hold_pct']:>5.1f} {r['break_pct']:>5.1f} "
            f"{r['r180_per_leg']:>6.3f} {r['form_delta']:>+6.2f}"
        )


if __name__ == "__main__":
    main()
