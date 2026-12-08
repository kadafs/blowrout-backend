"""
auto_update_historical.py
=========================
Automatically fetches yesterday's final games from API-Basketball 
and appends them directly into data/historical/api_basketball_{league_id}.json.
This obsoletes the need to manually run the flashscore scraper daily for [  SRS  ] leagues.
"""

import os
import sys
import json
import glob
import time
import requests
import argparse
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

# Game IDs permanently excluded from historical ingestion.
# These are games where API-Sports mislabeled a non-D1 / NJCAA team as a D1 opponent,
# causing severe projection errors and ratings contamination.
EXCLUDED_GAME_IDS: set = {
    527328,  # 2026-11-29: Mercer vs Georgia Southern–East Georgia (non-D1) mislabeled as D1 Georgia Southern
}

# Fix Windows console encoding
if sys.platform == "win32":
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

load_dotenv()

API_BASKETBALL_KEY = os.getenv("API_BASKETBALL_KEY")
if not API_BASKETBALL_KEY:
    print("Missing API_BASKETBALL_KEY in .env!")
    sys.exit(1)

API_BASKETBALL_BASE = "https://v1.basketball.api-sports.io"
API_BASKETBALL_HEADERS = {"x-apisports-key": API_BASKETBALL_KEY}
ET_TZ = ZoneInfo("America/New_York")

def _parse_team_stat_row(row):
    """Parse one API-Basketball /games/statistics/teams entry into Four-Factor stats + points."""
    fg2 = row.get("field_goals") or {}
    fg3 = row.get("threepoint_goals") or {}
    ft = row.get("freethrows_goals") or {}
    reb = row.get("rebounds") or {}

    fg2_m = int(fg2.get("total") or 0)
    fg2_a = int(fg2.get("attempts") or 0)
    if fg2.get("attempts") is None or fg2_a <= 0:
        return None, 0
    fg3_m = int(fg3.get("total") or 0)
    fg3_a = int(fg3.get("attempts") or 0)
    ft_m = int(ft.get("total") or 0)
    ft_a = int(ft.get("attempts") or 0)
    trb = reb.get("total")
    orb = reb.get("offence")
    drb = reb.get("defense")
    tov = row.get("turnovers")

    fga = fg2_a + fg3_a
    fgm = fg2_m + fg3_m
    if trb is not None and orb is None:
        # API-Basketball minor leagues often report TRB without ORB split; empirical ORB/TRB mean is ~0.30
        orb = int(round(float(trb) * 0.30))
        if drb is None:
            drb = max(0, int(trb) - orb)

    stats = {
        "FGA": fga,
        "FGM": fgm,
        "3PA": fg3_a,
        "3PM": fg3_m,
        "FTA": ft_a,
        "FTM": ft_m,
        "ORB": int(orb or 0),
        "DRB": int(drb or 0),
        "TRB": int(trb or 0),
        "AST": int(row.get("assists") or 0),
        "STL": int(row.get("steals") or 0),
        "BLK": int(row.get("blocks") or 0),
        "TOV": int(tov or 0),
    }
    calc_pts = fg2_m * 2 + fg3_m * 3 + ft_m
    return stats, calc_pts


def fetch_team_stats_batches(game_objs, max_batches=None):
    """
    Fetch /games/statistics/teams in batches of 20 and attach game['stats'] = {'home': ..., 'away': ...}.
    Returns number of games enriched.
    """
    candidates = [g for g in game_objs if g.get("game_id") and not g.get("stats") and not g.get("stats_checked")]
    if not candidates:
        return 0

    by_gid = {int(g["game_id"]): g for g in candidates}
    gids = list(by_gid.keys())
    chunks = [gids[i:i + 20] for i in range(0, len(gids), 20)]
    if max_batches is not None:
        chunks = chunks[:max_batches]

    enriched = 0
    for idx, chunk in enumerate(chunks, 1):
        ids_str = "-".join(str(gid) for gid in chunk)
        try:
            r = requests.get(
                f"{API_BASKETBALL_BASE}/games/statistics/teams",
                headers=API_BASKETBALL_HEADERS,
                params={"ids": ids_str},
                timeout=25,
            )
            if r.status_code != 200:
                print(f"    [!] Team stats batch {idx}/{len(chunks)} HTTP {r.status_code}")
                continue
            rows = r.json().get("response", [])
            grouped = {}
            for row in rows:
                gid = (row.get("game") or {}).get("id")
                if gid:
                    grouped.setdefault(int(gid), []).append(row)

            for gid in chunk:
                g = by_gid[gid]
                pair = grouped.get(gid, [])
                if len(pair) != 2:
                    g["stats_checked"] = True
                    continue
                h_stat, a_stat = None, None
                h_id, a_id = g.get("home_id"), g.get("away_id")
                h_sc, a_sc = g.get("home_score"), g.get("away_score")
                parsed = [(_parse_team_stat_row(row), (row.get("team") or {}).get("id")) for row in pair]
                if h_id and a_id:
                    for (st, _), tid in parsed:
                        if tid == h_id:
                            h_stat = st
                        elif tid == a_id:
                            a_stat = st
                if (h_stat is None or a_stat is None) and h_sc is not None and a_sc is not None and h_sc != a_sc:
                    for (st, pts), _ in parsed:
                        if pts == int(h_sc) and h_stat is None:
                            h_stat = st
                        elif pts == int(a_sc) and a_stat is None:
                            a_stat = st
                if h_stat and a_stat and h_stat.get("FGA", 0) > 0 and a_stat.get("FGA", 0) > 0:
                    g["stats"] = {"home": h_stat, "away": a_stat}
                    g.pop("stats_checked", None)
                    enriched += 1
                else:
                    g["stats_checked"] = True
        except Exception as e:
            print(f"    [!] Team stats batch {idx}/{len(chunks)} failed: {e}")
        if idx % 20 == 0 or idx == len(chunks):
            print(f"    Team stats batch [{idx}/{len(chunks)}] processed (enriched so far: {enriched}).")
        time.sleep(0.25)
    return enriched


def backfill_srs_league_team_stats(season_start="2026-08-01", max_batches=None, all_active=False):
    """Backfill team boxscores onto current-season api_basketball_*.json files."""
    target_lids = []
    if all_active:
        for hist_path in sorted(glob.glob("data/historical/api_basketball_*.json")):
            lid = os.path.basename(hist_path).replace("api_basketball_", "").replace(".json", "")
            if lid in ("116", "423"):
                continue
            target_lids.append(lid)
    else:
        for adv_path in sorted(glob.glob("data/bball_stats_*_adv_v2.json")):
            try:
                with open(adv_path, "r", encoding="utf-8") as f:
                    adv = json.load(f)
                if adv.get("note") == "Insufficient box-score coverage; using SRS fallback" and adv.get("league_id"):
                    target_lids.append(adv["league_id"])
            except Exception:
                continue

    total_enriched = 0
    remaining_batches = max_batches
    for lid in target_lids:
        if remaining_batches is not None and remaining_batches <= 0:
            break
        hist_path = f"data/historical/api_basketball_{lid}.json"
        if not os.path.exists(hist_path):
            continue
        with open(hist_path, "r", encoding="utf-8") as f:
            games = json.load(f)
        recent_missing = [
            g for g in games
            if (g.get("date") or "") >= season_start and g.get("game_id") and not g.get("stats") and not g.get("stats_checked")
        ]
        if not recent_missing:
            continue
        used_batches = (len(recent_missing) + 19) // 20
        batch_cap = remaining_batches if remaining_batches is not None else None
        got = fetch_team_stats_batches(recent_missing, max_batches=batch_cap)
        with open(hist_path, "w", encoding="utf-8") as f:
            json.dump(games, f, indent=4)
        total_enriched += got
        if remaining_batches is not None:
            remaining_batches = max(0, remaining_batches - min(used_batches, batch_cap))
        print(f"  [Backfill {lid}] {got}/{len(recent_missing)} games enriched with team boxscores.")
    print(f"  Total backfilled games across {'all active' if all_active else 'SRS'} leagues: {total_enriched}")


def main():
    parser = argparse.ArgumentParser(description="Fetch daily games from API-Basketball.")
    parser.add_argument("--date", type=str, help="Target date in YYYY-MM-DD format (default: yesterday)")
    parser.add_argument("--backfill_stats", action="store_true", help="Backfill team boxscores for 2026-27 SRS-fallback leagues")
    parser.add_argument("--all_active", action="store_true", help="When used with --backfill_stats, backfill all active api_basketball_*.json leagues (not just SRS-fallback)")
    parser.add_argument("--max_batches", type=int, default=None, help="Max 20-game API batches during --backfill_stats")
    parser.add_argument("--skip_stats", action="store_true", help="Skip fetching team boxscores for newly appended games")
    args = parser.parse_args()

    if args.backfill_stats:
        print("\n===========================================================")
        print("  API-BASKETBALL TEAM STATS BACKFILL (SRS -> ADV)")
        print("===========================================================")
        now = datetime.now()
        season_start = f"{now.year if now.month >= 8 else now.year - 1}-08-01"
        backfill_srs_league_team_stats(season_start=season_start, max_batches=args.max_batches, all_active=args.all_active)
        return

    if args.date:
        target_date = args.date
    else:
        # The API-Basketball free tier uses strict UTC boundaries for "yesterday"
        target_date = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    
    print(f"\n===========================================================")
    print(f"  API-BASKETBALL AUTO-UPDATER | Target Date: {target_date}")
    print(f"===========================================================")

    slug_map_path = "data/league_slug_map.json"
    if not os.path.exists(slug_map_path):
        print("Missing league_slug_map.json! Cannot map matches.")
        sys.exit(1)

    with open(slug_map_path, "r", encoding="utf-8") as f:
        slug_map = json.load(f)

    # We need a reverse map from ID -> slug (or we just group by ID directly)
    tracked_league_ids = set(slug_map.values())
    
    print(f"  Requesting ALL global games for {target_date}...")
    try:
        r = requests.get(
            f"{API_BASKETBALL_BASE}/games",
            headers=API_BASKETBALL_HEADERS,
            params={"date": target_date},
            timeout=15
        )
        data = r.json()
        if data.get("errors"):
            print(f"  [API Error] {data['errors']}")
            sys.exit(1)
            
        games = data.get("response", [])
        print(f"  Found {len(games)} total global games.")
        
    except Exception as e:
        print(f"  [Error] Could not fetch daily games: {e}")
        sys.exit(1)

    # Group valid games by League ID
    updates_by_league = {}
    valid_games_count = 0

    for game in games:
        # Check if the game is actually finished
        status = game.get("status", {}).get("short", "")
        if status not in ("FT", "AOT"):
            continue
            
        league_id = game.get("league", {}).get("id")
        if not league_id or league_id not in tracked_league_ids:
            continue
        # NCAA D1 (116 Men / 423 Women) is owned by fetch_ncaa_d1.py via ncaa-api
        if league_id in (116, 423):
            continue

        teams = game.get("teams", {})
        scores = game.get("scores", {})
        
        home_name = teams.get("home", {}).get("name")
        away_name = teams.get("away", {}).get("name")
        home_score = scores.get("home", {}).get("total")
        away_score = scores.get("away", {}).get("total")
        
        if not all([home_name, away_name, home_score, away_score]):
            continue

        # Format it exactly like the historical flashscore/proballers parser expects
        clean_game = {
            "date": game.get("date", "")[:10],
            "home_team": home_name,
            "away_team": away_name,
            "home_score": home_score,
            "away_score": away_score,
            "game_id": game.get("id"),
            "home_id": teams.get("home", {}).get("id"),
            "away_id": teams.get("away", {}).get("id"),
        }

        if league_id not in updates_by_league:
            updates_by_league[league_id] = []
        updates_by_league[league_id].append(clean_game)
        valid_games_count += 1

    print(f"  Extracted {valid_games_count} relevant games across {len(updates_by_league)} tracked leagues.")

    os.makedirs("data/historical", exist_ok=True)
    
    # Save the injected games
    injected_count = 0
    for lid, new_games in updates_by_league.items():
        file_path = f"data/historical/api_basketball_{lid}.json"
        
        existing_games = []
        if os.path.exists(file_path):
            try:
                with open(file_path, "r", encoding="utf-8") as f:
                    existing_games = json.load(f)
            except Exception:
                existing_games = []

        # Avoid duplicates based on game_id
        existing_ids = {g.get("game_id") for g in existing_games if g.get("game_id")}
        actually_added = []

        for ng in new_games:
            if ng["game_id"] not in existing_ids and ng.get("game_id") not in EXCLUDED_GAME_IDS:
                existing_games.append(ng)
                actually_added.append(ng)
                injected_count += 1

        # Enrich newly added games with team boxscores
        stats_added = 0
        if not args.skip_stats and actually_added:
            stats_added = fetch_team_stats_batches(actually_added)

        if actually_added or stats_added > 0:
            with open(file_path, "w", encoding="utf-8") as f:
                json.dump(existing_games, f, indent=4)
            print(f"  [League {lid}] Appended {len(actually_added)} new games ({stats_added} with team boxscores).")

    print(f"\n  SUCCESS: Injected {injected_count} new historical games securely into the Database.")
    print(f"===========================================================\n")

if __name__ == "__main__":
    main()
