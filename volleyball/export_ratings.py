"""Export zero-lookahead Volleyball VB-Index Power Rankings & League Baselines."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from volleyball.fetch_volleyball import VOLLEYBALL_LEAGUES, load_matches_store, normalize_team_name
from volleyball.team_profiles import (
    ZeroLookaheadVolleyballProfiler,
    extract_volleyball_appearances,
    group_by_match_date,
)

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data" / "volleyball"
RANKINGS_OUT_PATH = DATA_DIR / "volleyball_power_rankings.json"


def _next_day_iso(date_str: str) -> str:
    try:
        ord_d = datetime.strptime(date_str[:10], "%Y-%m-%d").toordinal()
        return datetime.fromordinal(ord_d + 1).strftime("%Y-%m-%d")
    except Exception:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def build_latest_volleyball_profiler(
    matches: list[dict[str, Any]] | None = None,
) -> tuple[ZeroLookaheadVolleyballProfiler, list[dict[str, Any]], str]:
    raw_matches = matches if matches is not None else load_matches_store()
    ordered = extract_volleyball_appearances(raw_matches)
    batches = group_by_match_date(ordered)
    profiler = ZeroLookaheadVolleyballProfiler()
    for _, batch in batches:
        profiler.ingest_day_batch(batch)
    latest_date = batches[-1][0] if batches else datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return profiler, raw_matches, latest_date


def export_power_rankings(
    matches: list[dict[str, Any]] | None = None,
    profiler: ZeroLookaheadVolleyballProfiler | None = None,
    latest_date: str | None = None,
) -> dict[str, Any]:
    if profiler is None or latest_date is None:
        profiler, raw_matches, latest_date = build_latest_volleyball_profiler(matches)
    else:
        raw_matches = matches if matches is not None else load_matches_store()

    as_of = _next_day_iso(latest_date)

    ridge_snaps: dict[str, dict[str, Any] | None] = {}
    leagues_seen = sorted({k[0] for k in profiler.team_history.keys()})
    for lg in leagues_seen:
        ridge_snaps[lg] = profiler.get_ridge_snapshot(lg, as_of, force_exact=True)

    rows: list[dict[str, Any]] = []
    for lg, team in sorted(profiler.team_history.keys()):
        meta = VOLLEYBALL_LEAGUES.get(lg, {})
        gd = str(meta.get("gender") or ("WOMEN" if (lg.endswith("_W") or "WOMEN" in lg) else "MEN"))
        prof = profiler.build_profile(lg, team, as_of, gender=gd, compute_vb_index=True)
        if prof.matches_played == 0:
            continue

        snap = ridge_snaps.get(lg)
        r_team = ((snap or {}).get("teams") or {}).get(normalize_team_name(team)) or {}

        rows.append({
            "league": lg,
            "gender": prof.gender,
            "country": meta.get("country", ""),
            "tier": meta.get("tier", ""),
            "team": prof.team,
            "team_name": prof.team_name,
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
            "ridge_off": r_team.get("off_r"),
            "ridge_def": r_team.get("def_r"),
            "ridge_net": r_team.get("net_r"),
            "domestic_league": prof.domestic_league,
        })

    rows.sort(key=lambda r: (-float(r["vb_index"]), -int(r["matches_played"])))
    for i, r in enumerate(rows, start=1):
        r["rank"] = i

    baselines = {}
    for lg in sorted(set(leagues_seen) | set(VOLLEYBALL_LEAGUES.keys())):
        meta = VOLLEYBALL_LEAGUES.get(lg, {})
        gd = str(meta.get("gender") or ("WOMEN" if (lg.endswith("_W") or "WOMEN" in lg) else "MEN"))
        b = profiler.league_baseline(lg, gd)
        baselines[lg] = {k: round(float(v), 4) for k, v in b.items()}

    payload = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "total_matches_indexed": len(raw_matches),
        "latest_match_date": latest_date,
        "team_count": len(rows),
        "league_baselines": baselines,
        "teams": rows,
    }

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    RANKINGS_OUT_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


if __name__ == "__main__":
    out = export_power_rankings()
    print(f"Exported VB-Index rankings: {len(out['teams'])} teams across {len(out['league_baselines'])} leagues -> {RANKINGS_OUT_PATH}")
