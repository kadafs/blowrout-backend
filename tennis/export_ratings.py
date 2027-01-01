"""Export zero-lookahead ATP & WTA T-Index Power Rankings & Surface Baselines."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from tennis.fetch_tennis import load_matches_store, normalize_player_name
from tennis.team_profiles import (
    DEFAULT_SURFACE_BASELINES,
    ZeroLookaheadTennisProfiler,
    extract_tennis_appearances,
    group_by_match_date,
)

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data" / "tennis"
RANKINGS_OUT_PATH = DATA_DIR / "tennis_power_rankings.json"


def _next_day_iso(date_str: str) -> str:
    try:
        ord_d = datetime.strptime(date_str[:10], "%Y-%m-%d").toordinal()
        return datetime.fromordinal(ord_d + 1).strftime("%Y-%m-%d")
    except Exception:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def build_latest_tennis_profiler(
    matches: list[dict[str, Any]] | None = None,
) -> tuple[ZeroLookaheadTennisProfiler, list[dict[str, Any]], str]:
    raw_matches = matches if matches is not None else load_matches_store()
    ordered = extract_tennis_appearances(raw_matches)
    batches = group_by_match_date(ordered)
    profiler = ZeroLookaheadTennisProfiler()
    for _, batch in batches:
        profiler.ingest_day_batch(batch)
    latest_date = batches[-1][0] if batches else datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return profiler, raw_matches, latest_date


def export_power_rankings(
    matches: list[dict[str, Any]] | None = None,
    profiler: ZeroLookaheadTennisProfiler | None = None,
    latest_date: str | None = None,
    min_matches: int = 8,
    recency_days: int = 420,
) -> dict[str, Any]:
    if profiler is None or latest_date is None:
        profiler, raw_matches, latest_date = build_latest_tennis_profiler(matches)
    else:
        raw_matches = matches if matches is not None else load_matches_store()

    as_of = _next_day_iso(latest_date)
    try:
        cutoff_ord = datetime.strptime(latest_date[:10], "%Y-%m-%d").toordinal() - recency_days
    except Exception:
        cutoff_ord = 0

    ridge_snaps = {
        pool: profiler.get_ridge_snapshot(pool, as_of, force_exact=True)
        for pool in ("ATP", "WTA")
    }

    rows: list[dict[str, Any]] = []
    for (pool, player), hist in sorted(profiler.player_history.items()):
        if len(hist) < min_matches:
            continue
        if hist[-1].date_ord < cutoff_ord:
            continue

        # Build Hard baseline summary + surface Elos cleanly
        prof_h = profiler.build_profile(pool, player, as_of, surface="Hard", compute_t_index=True)
        elo_clay = round(profiler.surf_elo.get((pool, "Clay", player), prof_h.elo), 1)
        elo_grass = round(profiler.surf_elo.get((pool, "Grass", player), prof_h.elo), 1)

        snap = ridge_snaps.get(pool)
        r_entry = ((snap or {}).get("teams") or {}).get(normalize_player_name(player)) or {}

        rows.append({
            "tour": pool,
            "player": prof_h.player,
            "player_name": prof_h.player_name,
            "matches_played": prof_h.matches_played,
            "rank_official": prof_h.latest_rank,
            "t_index": prof_h.t_index,
            "elo": prof_h.elo,
            "elo_hard": round(prof_h.surface_elo, 1),
            "elo_clay": elo_clay,
            "elo_grass": elo_grass,
            "win_pct": round(prof_h.win_pct * 100.0, 1),
            "hold_pct": round(prof_h.hold_pct * 100.0, 1),
            "break_pct": round(prof_h.break_pct * 100.0, 1),
            "spw": round(prof_h.spw * 100.0, 1),
            "rpw": round(prof_h.rpw * 100.0, 1),
            "ace_rate": round(prof_h.ace_rate * 100.0, 1),
            "game_margin_per_set": prof_h.game_margin_per_set,
            "game_margin_recent": prof_h.game_margin_recent,
            "tb_per_set": round(prof_h.tb_per_set * 100.0, 1),
            "s1_win_pct": round(prof_h.s1_win_pct * 100.0, 1),
            "has_boxscores": prof_h.has_boxscores,
            "ridge_net": r_entry.get("net_r"),
            "last_match_date": hist[-1].match_date,
        })

    rows.sort(key=lambda r: (-float(r["t_index"]), -int(r["matches_played"])))
    by_tour_rank: dict[str, int] = {"ATP": 0, "WTA": 0}
    for i, r in enumerate(rows, start=1):
        r["overall_rank"] = i
        t = r["tour"]
        by_tour_rank[t] = by_tour_rank.get(t, 0) + 1
        r["tour_rank"] = by_tour_rank[t]

    surf_baselines = {
        f"{t}_{s}": {k: round(float(v), 4) for k, v in d.items()}
        for (t, s), d in DEFAULT_SURFACE_BASELINES.items()
    }

    payload = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "total_matches_indexed": len(raw_matches),
        "latest_match_date": latest_date,
        "player_count": len(rows),
        "surface_baselines": surf_baselines,
        "players": rows,
    }

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    RANKINGS_OUT_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


if __name__ == "__main__":
    out = export_power_rankings()
    print(f"Exported T-Index rankings: {out['player_count']} players ({out['latest_match_date']}) -> {RANKINGS_OUT_PATH}")
