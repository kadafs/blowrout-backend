"""
fetch_ncaa_d2.py
================
Fetches finished NCAA Division II Men (9116) & Women (9423) games + box scores
from our self-hosted ncaa-api and writes them into:
  - data/historical/ncaa_d2_9116.json
  - data/historical/ncaa_d2_9423.json

Usage:
    python fetch_ncaa_d2.py                           # last 3 days (Men + Women)
    python fetch_ncaa_d2.py --days 35                 # backfill last 35 days
    python fetch_ncaa_d2.py --start 2026-10-30 --end 2026-12-03
    python fetch_ncaa_d2.py --date 2026-12-03         # fetches up to date (last 3 days)
    python fetch_ncaa_d2.py --no-boxscores            # skip per-game boxscore calls
"""

import argparse
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from core.ncaa_d2_client import (
    NCAA_D2_MEN_LID,
    NCAA_D2_WOMEN_LID,
    fetch_d2_boxscore,
    fetch_d2_scoreboard,
)

HIST_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "historical")

DIVISIONS = [
    ("men", NCAA_D2_MEN_LID),
    ("women", NCAA_D2_WOMEN_LID),
]


def _load_existing(path: str) -> dict[str, dict]:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            rows = json.load(f)
        return {str(r["game_id"]): r for r in rows if isinstance(r, dict) and r.get("game_id")}
    except Exception:
        return {}


def _save_records(path: str, by_id: dict[str, dict]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    ordered = sorted(by_id.values(), key=lambda r: (r.get("date", ""), str(r.get("game_id", ""))))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(ordered, f, indent=2, ensure_ascii=False)


def _date_range(start_str: str, end_str: str) -> list[str]:
    start = datetime.strptime(start_str, "%Y-%m-%d").date()
    end = datetime.strptime(end_str, "%Y-%m-%d").date()
    dates = []
    cur = start
    while cur <= end:
        dates.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)
    return dates


def update_division(division: str, lid: int, dates: list[str], fetch_boxes: bool, workers: int) -> None:
    out_path = os.path.join(HIST_DIR, f"ncaa_d2_{lid}.json")
    by_id = _load_existing(out_path)
    added = 0
    need_box = []

    print(f"\n  [{division.upper()} D2 -> league {lid}] Scanning {len(dates)} day(s)...")
    with ThreadPoolExecutor(max_workers=min(workers, 4)) as sb_pool:
        fut_to_date = {sb_pool.submit(fetch_d2_scoreboard, d, division, False): d for d in dates}
        for fut in as_completed(fut_to_date):
            games = fut.result() or []
            for g in games:
                if g["status_short"] != "FT":
                    continue
                hs, as_ = g["home_score"], g["away_score"]
                if hs is None or as_ is None or (hs + as_) < 50:
                    continue
                gid = g["id"]
                if gid not in by_id:
                    by_id[gid] = {
                        "game_id": gid,
                        "date": g["date"],
                        "home_team": g["home"],
                        "away_team": g["away"],
                        "home_score": hs,
                        "away_score": as_,
                    }
                    added += 1
                if fetch_boxes and not by_id[gid].get("stats"):
                    need_box.append(gid)

    print(f"    Added {added} new finished games (total={len(by_id)}). Missing boxscores: {len(need_box)}")

    if fetch_boxes and need_box:
        enriched = 0
        with ThreadPoolExecutor(max_workers=workers) as box_pool:
            futs = {box_pool.submit(fetch_d2_boxscore, gid): gid for gid in need_box}
            for i, fut in enumerate(as_completed(futs), 1):
                gid = futs[fut]
                try:
                    stats = fut.result()
                    if stats:
                        by_id[gid]["stats"] = stats
                        enriched += 1
                except Exception:
                    pass
                if i % 100 == 0:
                    print(f"      Boxscores progress: {i}/{len(need_box)} ({enriched} attached)")
        print(f"    Attached boxscores to {enriched}/{len(need_box)} games.")

    _save_records(out_path, by_id)
    print(f"    Saved -> {out_path} ({len(by_id)} games)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch NCAA D2 historical games & boxscores.")
    parser.add_argument("--date", type=str, help="Anchor date YYYY-MM-DD (uses --days before this date)")
    parser.add_argument("--days", type=int, default=3, help="Number of trailing days to fetch (default: 3)")
    parser.add_argument("--start", type=str, help="Start date YYYY-MM-DD (overrides --days)")
    parser.add_argument("--end", type=str, help="End date YYYY-MM-DD (default: yesterday UTC)")
    parser.add_argument("--no-boxscores", action="store_true", help="Skip per-game boxscore fetching")
    parser.add_argument("--men-only", action="store_true", help="Only fetch Men's D2 (9116)")
    parser.add_argument("--workers", type=int, default=6, help="Concurrent HTTP workers (default: 6)")
    args = parser.parse_args()

    end_dt = (
        datetime.strptime(args.end, "%Y-%m-%d").date()
        if args.end
        else (
            datetime.strptime(args.date, "%Y-%m-%d").date()
            if args.date
            else (datetime.now(timezone.utc) - timedelta(days=1)).date()
        )
    )
    start_dt = (
        datetime.strptime(args.start, "%Y-%m-%d").date()
        if args.start
        else end_dt - timedelta(days=max(0, args.days - 1))
    )
    dates = _date_range(start_dt.strftime("%Y-%m-%d"), end_dt.strftime("%Y-%m-%d"))

    targets = [DIVISIONS[0]] if args.men_only else DIVISIONS
    print("===========================================================")
    print(f"  NCAA D2 HISTORICAL UPDATER | {dates[0]} .. {dates[-1]}")
    print("===========================================================")
    for div, lid in targets:
        update_division(div, lid, dates, fetch_boxes=not args.no_boxscores, workers=args.workers)


if __name__ == "__main__":
    main()
