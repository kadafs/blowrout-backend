"""Export zero-lookahead Handball HB-Index Power Rankings & League Baselines."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from handball.fetch_handball import HANDBALL_LEAGUES, load_matches_store, normalize_team_name
from handball.team_profiles import (
    ZeroLookaheadHandballProfiler,
    extract_handball_appearances,
    group_by_match_date,
)

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data" / "handball"
RANKINGS_OUT_PATH = DATA_DIR / "handball_power_rankings.json"


def _next_day_iso(date_str: str) -> str:
    try:
        ord_d = datetime.strptime(date_str[:10], "%Y-%m-%d").toordinal()
        return datetime.fromordinal(ord_d + 1).strftime("%Y-%m-%d")
    except Exception:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def build_latest_handball_profiler(
    matches: list[dict[str, Any]] | None = None,
) -> tuple[ZeroLookaheadHandballProfiler, list[dict[str, Any]], str]:
    raw_matches = matches if matches is not None else load_matches_store()
    ordered = extract_handball_appearances(raw_matches)
    batches = group_by_match_date(ordered)
    profiler = ZeroLookaheadHandballProfiler()
    for _, batch in batches:
        profiler.ingest_day_batch(batch)
    latest_date = batches[-1][0] if batches else datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return profiler, raw_matches, latest_date


def export_power_rankings(
    matches: list[dict[str, Any]] | None = None,
    profiler: ZeroLookaheadHandballProfiler | None = None,
    latest_date: str | None = None,
) -> dict[str, Any]:
    if profiler is None or latest_date is None:
        profiler, raw_matches, latest_date = build_latest_handball_profiler(matches)
    else:
        raw_matches = matches if matches is not None else load_matches_store()

    as_of = _next_day_iso(latest_date)

    # Pre-solve Ridge per active league strictly up to as_of
    ridge_snaps: dict[str, dict[str, Any] | None] = {}
    leagues_seen = sorted({k[0] for k in profiler.team_history.keys()})
    for lg in leagues_seen:
        ridge_snaps[lg] = profiler.get_ridge_snapshot(lg, as_of, force_exact=True)

    rows: list[dict[str, Any]] = []
    for lg, team in sorted(profiler.team_history.keys()):
        meta = HANDBALL_LEAGUES.get(lg, {})
        gd = str(meta.get("gender") or ("WOMEN" if "WOMEN" in lg else "MEN"))
        prof = profiler.build_profile(lg, team, as_of, gender=gd, compute_hb_index=True)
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
            "hb_index": prof.hb_index,
            "win_pct": round(prof.win_pct * 100.0, 1),
            "reg_win_pct": round(prof.reg_win_pct * 100.0, 1),
            "draw_pct": round(prof.draw_pct * 100.0, 1),
            "att_reg": prof.att_reg,
            "def_reg": prof.def_reg,
            "net_reg": round(prof.att_reg - prof.def_reg, 3),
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
            "ridge_off": r_team.get("off_r"),
            "ridge_def": r_team.get("def_r"),
            "ridge_net": r_team.get("net_r"),
            "domestic_league": prof.domestic_league,
        })

    rows.sort(key=lambda r: (-float(r["hb_index"]), -int(r["matches_played"])))
    for i, r in enumerate(rows, start=1):
        r["rank"] = i

    baselines = {}
    for lg in sorted(set(leagues_seen) | set(HANDBALL_LEAGUES.keys())):
        meta = HANDBALL_LEAGUES.get(lg, {})
        gd = str(meta.get("gender") or ("WOMEN" if "WOMEN" in lg else "MEN"))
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
    print(f"Exported HB-Index rankings: {len(out['teams'])} teams across {len(out['league_baselines'])} leagues -> {RANKINGS_OUT_PATH}")
