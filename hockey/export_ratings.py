"""
Export H-Index Power Rankings (teams & goalies across NHL, AHL, PWHL)
for frontend matchup calculator & power rankings table.
Strict zero-lookahead: uses only matches with match_date < target_date.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hockey.fetch_hockey import DATA_DIR, load_matches_store
from hockey.team_profiles import ZeroLookaheadHockeyProfiler, extract_hockey_appearances, group_by_match_date

RANKINGS_OUT_PATH = DATA_DIR / "hockey_power_rankings.json"


def build_latest_hockey_profiler(
    target_date: str | None = None,
    half_life_days: float = 45.0,
    shrink_k: float = 12.0,
) -> tuple[ZeroLookaheadHockeyProfiler, list[dict[str, Any]], str]:
    matches = load_matches_store()
    ordered = extract_hockey_appearances(matches)
    batches = group_by_match_date(ordered)

    if not target_date:
        latest_d = batches[-1][0] if batches else datetime.now(timezone.utc).strftime("%Y-%m-%d")
        # Include latest completed date by stepping 1 day past it
        dt = datetime.strptime(latest_d, "%Y-%m-%d") + timedelta(days=1)
        target_date = dt.strftime("%Y-%m-%d")

    profiler = ZeroLookaheadHockeyProfiler(half_life_days=half_life_days, shrink_k=shrink_k)
    for d, b in batches:
        if d < target_date:
            profiler.ingest_day_batch(b)

    return profiler, matches, target_date


def export_power_rankings(
    target_date: str | None = None,
    min_matches: int = 5,
    out_path: Path = RANKINGS_OUT_PATH,
) -> dict[str, Any]:
    profiler, matches, cutoff_date = build_latest_hockey_profiler(target_date=target_date)
    latest_match_date = max((m["match_date"] for m in matches), default=None)

    teams_out: list[dict[str, Any]] = []
    league_baselines: dict[str, dict[str, float]] = {}
    for (lg, tm) in sorted(profiler.team_history.keys()):
        prof = profiler.build_profile(lg, tm, cutoff_date)
        if prof.matches_played < min_matches:
            continue
        if lg not in league_baselines:
            league_baselines[lg] = {k: round(v, 4) for k, v in profiler.league_baseline(lg).items()}
        base_g = league_baselines[lg].get("reg_gf_per_game", 2.95)
        # Composite H-Index skill centered around 100 (= average league team) + Elo blend
        net_xg_diff = prof.att_reg - prof.def_reg
        h_index = 100.0 + (net_xg_diff * 14.0) + ((prof.elo - 1500.0) * 0.04)

        gl = prof.default_goalie
        teams_out.append({
            "league": lg,
            "team": prof.team,
            "team_name": prof.team_name,
            "matches_played": prof.matches_played,
            "season_matches": prof.season_matches,
            "h_index": round(h_index, 2),
            "elo": round(prof.elo, 1),
            "win_pct": round(prof.win_pct * 100.0, 1),
            "pts_pct": round(prof.pts_pct * 100.0, 1),
            "att_reg": round(prof.att_reg, 2),
            "def_reg": round(prof.def_reg, 2),
            "att_recent": round(prof.att_recent, 2),
            "def_recent": round(prof.def_recent, 2),
            "xg_diff": round(prof.xgf_rate - prof.xga_rate, 2),
            "xgf_rate": round(prof.xgf_rate, 2),
            "xga_rate": round(prof.xga_rate, 2),
            "shot_share": prof.shot_share,
            "sog_for": round(prof.sog_for, 1),
            "sog_against": round(prof.sog_against, 1),
            "pp_pct": round(prof.pp_pct * 100.0, 1),
            "pk_pct": round(prof.pk_pct * 100.0, 1),
            "p1_gf": round(prof.p1_gf, 2),
            "p1_ga": round(prof.p1_ga, 2),
            "default_goalie": {
                "name": gl.name,
                "starts": gl.starts,
                "save_pct": round(gl.save_pct * 100.0, 2),
                "gsax_per_60": gl.gsax_per_60,
            } if gl else None,
        })

    # Rank overall & within league
    teams_out.sort(key=lambda t: (t["league"], -t["h_index"]))
    by_lg_rank: dict[str, int] = {}
    for row in teams_out:
        lg = row["league"]
        by_lg_rank[lg] = by_lg_rank.get(lg, 0) + 1
        row["league_rank"] = by_lg_rank[lg]

    teams_out.sort(key=lambda t: -t["h_index"])
    for idx, row in enumerate(teams_out, start=1):
        row["overall_rank"] = idx

    payload = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "as_of_cutoff_date": cutoff_date,
        "latest_match_date": latest_match_date,
        "total_matches_indexed": len(matches),
        "league_baselines": league_baselines,
        "teams": teams_out,
    }
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


if __name__ == "__main__":
    p = export_power_rankings()
    print(f"Exported H-Index rankings: {len(p['teams'])} teams across {sorted(p['league_baselines'].keys())}")
