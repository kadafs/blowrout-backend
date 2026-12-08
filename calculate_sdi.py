"""
calculate_sdi.py
================
Star Dependency Index (SDI) Calculator (API-Powered with Local Boxscore Cache)

Calculates per-team scoring concentration metrics using official player box scores
from API-Basketball (/games/statistics/players).

SDI Formula:
    SDI = avg((Top 2 scorers' pts) / Team total pts) * 100

Risk Tiers:
    GREEN  (< 40%)  - Balanced roster, resilient
    AMBER  (40-54%) - Moderate dependency, monitor key players
    RED    (>= 55%) - High dependency, injury = collapse

Usage:
    python calculate_sdi.py                # Checks last 7 days of games
    python calculate_sdi.py --days 14      # Checks last 14 days of games
    python calculate_sdi.py --verbose      # Prints detailed breakdown
"""

import os
import json
import glob
import time
import argparse
from datetime import datetime, timedelta
from collections import defaultdict
import requests
from dotenv import load_dotenv

load_dotenv()

BASE_DIR       = os.path.dirname(os.path.abspath(__file__))
DATA_DIR       = os.path.join(BASE_DIR, "data")
BASKETBALL_DIR = os.path.join(DATA_DIR, "basketball")
CACHE_DIR      = os.path.join(DATA_DIR, "cache", "boxscores")
OUTPUT_FILE    = os.path.join(BASKETBALL_DIR, "team_sdi.json")
STATE_FILE     = os.path.join(BASKETBALL_DIR, "api_sdi_state.json")
FRONTEND_SDI   = os.path.join(os.path.dirname(BASE_DIR), "Sports Analytics", "public", "data", "basketball", "team_sdi.json")
API_KEY        = os.getenv("API_BASKETBALL_KEY", "")
API_URL        = "https://v1.basketball.api-sports.io"

MIN_GAMES_DEFAULT = 5


def _current_season_start_str():
    now = datetime.now()
    return f"{now.year if now.month >= 8 else now.year - 1}-08-01"


def _is_ncaa_lid(lid) -> bool:
    try:
        v = int(lid)
        return v in (116, 423, 9116, 9423) or (11600 <= v <= 11699) or (42300 <= v <= 42399)
    except (TypeError, ValueError):
        return False


def load_historical_api_games(season_start: str):
    """Load current-season finished non-NCAA games from data/historical/api_basketball_*.json."""
    lid_to_name = {}
    slug_map_path = os.path.join(DATA_DIR, "league_slug_map.json")
    if os.path.exists(slug_map_path):
        try:
            with open(slug_map_path, "r", encoding="utf-8") as f:
                for slug, lid in json.load(f).items():
                    lid_to_name.setdefault(int(lid), slug.replace("_", " ").replace("-", " "))
        except Exception:
            pass

    games = {}
    for fpath in sorted(glob.glob(os.path.join(DATA_DIR, "historical", "api_basketball_*.json"))):
        base = os.path.basename(fpath).replace("api_basketball_", "").replace(".json", "")
        if not base.isdigit():
            continue
        lid = int(base)
        if _is_ncaa_lid(lid):
            continue
        lname = lid_to_name.get(lid, f"League {lid}")
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                glist = json.load(f)
            for g in glist:
                gid = g.get("game_id")
                d_str = str(g.get("date") or "")
                hs, as_ = g.get("home_score"), g.get("away_score")
                if not gid or d_str < season_start or not hs or not as_:
                    continue
                games[int(gid)] = {
                    "id": int(gid),
                    "home_id": g.get("home_id"),
                    "home_name": g.get("home_team"),
                    "home_score": int(hs),
                    "away_id": g.get("away_id"),
                    "away_name": g.get("away_team"),
                    "away_score": int(as_),
                    "league_id": lid,
                    "league_name": lname,
                }
        except Exception:
            continue
    return games


def load_match_center_games():
    """Load all finished games from local match_center cache."""
    games = {}
    mc_dir = os.path.join(DATA_DIR, "cache", "match_center")
    if not os.path.exists(mc_dir):
        return games
    pattern = os.path.join(mc_dir, "games_*.json")
    for fpath in glob.glob(pattern):
        try:
            with open(fpath, "r", encoding="utf-8") as fp:
                data = json.load(fp)
                glist = data if isinstance(data, list) else data.get("response", [])
                for g in glist:
                    gid = g.get("id")
                    status = g.get("status", {}).get("short")
                    h_score = g.get("scores", {}).get("home", {}).get("total")
                    a_score = g.get("scores", {}).get("away", {}).get("total")
                    if gid and status in ("FT", "AOT") and h_score is not None and a_score is not None and h_score > 0:
                        games[gid] = {
                            "id": gid,
                            "home_id": g.get("teams", {}).get("home", {}).get("id"),
                            "home_name": g.get("teams", {}).get("home", {}).get("name"),
                            "home_score": h_score,
                            "away_id": g.get("teams", {}).get("away", {}).get("id"),
                            "away_name": g.get("teams", {}).get("away", {}).get("name"),
                            "away_score": a_score,
                            "league_id": g.get("league", {}).get("id"),
                            "league_name": g.get("league", {}).get("name", "Unknown"),
                        }
        except Exception:
            pass
    return games


def fetch_recent_finished_games(days=7):
    """Fetch finished games from the last N days via API-Basketball."""
    if not API_KEY:
        print("  [!] Warning: API_BASKETBALL_KEY not set. Cannot fetch new games.")
        return []

    headers = {"x-apisports-key": API_KEY}
    today = datetime.today().date()
    all_games = []

    print(f"  Fetching finished games for the last {days} days from API-Basketball...")
    for i in range(1, days + 1):
        target_date = (today - timedelta(days=i)).strftime("%Y-%m-%d")
        try:
            r = requests.get(f"{API_URL}/games?date={target_date}", headers=headers, timeout=15)
            if r.status_code == 200:
                resp = r.json().get("response", [])
                finished = [
                    g for g in resp 
                    if g.get("status", {}).get("short") in ("FT", "AOT")
                    and g.get("scores", {}).get("home", {}).get("total") is not None
                    and g.get("scores", {}).get("away", {}).get("total") is not None
                ]
                all_games.extend(finished)
                print(f"    {target_date}: {len(finished)} finished games found.")
            else:
                print(f"    {target_date}: HTTP {r.status_code}")
        except Exception as e:
            print(f"    {target_date}: Error fetching games: {e}")
        time.sleep(0.3)

    return all_games


def load_cached_boxscores():
    """Load all locally cached player box scores."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    cache = {}
    pattern = os.path.join(CACHE_DIR, "*.json")
    for filepath in glob.glob(pattern):
        try:
            gid = int(os.path.basename(filepath).replace(".json", ""))
            with open(filepath, "r", encoding="utf-8") as f:
                cache[gid] = json.load(f)
        except Exception:
            continue
    return cache


def save_boxscores_to_cache(game_id, player_records):
    """Save player records for a game to local cache."""
    try:
        path = os.path.join(CACHE_DIR, f"{game_id}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(player_records, f, ensure_ascii=False)
    except Exception:
        pass


def fetch_boxscores_batch(game_ids, headers):
    """Fetch player box scores for up to 20 games in a single call."""
    if not game_ids:
        return {}
    
    ids_str = "-".join(str(gid) for gid in game_ids)
    url = f"{API_URL}/games/statistics/players?ids={ids_str}"
    
    try:
        r = requests.get(url, headers=headers, timeout=25)
        if r.status_code == 200:
            resp = r.json().get("response", [])
            by_game = defaultdict(list)
            for p in resp:
                gid = p.get("game", {}).get("id")
                if gid:
                    by_game[gid].append(p)
            return by_game
        else:
            print(f"    [!] Error fetching boxscore batch: HTTP {r.status_code}")
    except Exception as e:
        print(f"    [!] Exception in batch fetch: {e}")
    
    return {}


def get_all_boxscores(games, cached_scores):
    """Ensure all games have boxscores, fetching missing ones via API in batches."""
    headers = {"x-apisports-key": API_KEY}
    missing_gids = [g["id"] for g in games if g["id"] not in cached_scores]
    
    if missing_gids and API_KEY:
        print(f"  Fetching player box scores for {len(missing_gids)} games (batches of 20)...")
        # Chunk into groups of 20
        chunk_size = 20
        chunks = [missing_gids[i:i + chunk_size] for i in range(0, len(missing_gids), chunk_size)]
        
        for idx, chunk in enumerate(chunks, 1):
            batch_data = fetch_boxscores_batch(chunk, headers)
            for gid in chunk:
                players = batch_data.get(gid, [])
                cached_scores[gid] = players
                save_boxscores_to_cache(gid, players)
            
            print(f"    [{idx}/{len(chunks)}] Fetched {len(chunk)} games ({sum(len(v) for v in batch_data.values())} player stats).")
            time.sleep(0.3)
    else:
        print(f"  All {len(games)} games are already present in local boxscore cache.")

    return cached_scores


def compute_sdi_for_players(players, team_score):
    """Calculate SDI, top 1 %, top 2 player names, and Top-1 Playmaker Offensive Share."""
    if not players or not team_score or team_score <= 0:
        return None, None, [], None, None
    
    # Sort players by points descending for standard Top-2 SDI
    sorted_players = sorted(players, key=lambda x: x.get("points") or 0, reverse=True)
    top2 = sorted_players[:2]
    top2_pts = sum(p.get("points") or 0 for p in top2)
    top1_pts = top2[0].get("points") or 0 if top2 else 0

    sdi_pct = (top2_pts / team_score) * 100
    top1_pct = (top1_pts / team_score) * 100
    top2_names = [p.get("player", {}).get("name", "Unknown") for p in top2]

    # Calculate Top-1 Playmaker Offensive Share: (pts + 2.15 * ast) / team_score
    top1_off_share = None
    top_creator_name = None
    has_ast = any(p.get("assists") is not None for p in players)
    if has_ast:
        creator_list = []
        for p in players:
            pts = float(p.get("points") or 0)
            ast = float(p.get("assists") or 0)
            p_name = p.get("player", {}).get("name", "Unknown")
            creator_list.append((p_name, pts + 2.15 * ast))
        if creator_list:
            creator_list.sort(key=lambda x: x[1], reverse=True)
            top_creator_name, top_off_pts = creator_list[0]
            top1_off_share = round((top_off_pts / team_score) * 100.0, 1)

    return round(sdi_pct, 1), round(top1_pct, 1), top2_names, top1_off_share, top_creator_name


def load_previous_sdi():
    """Load existing SDI output to preserve historical teams that haven't played recently."""
    if os.path.exists(OUTPUT_FILE):
        try:
            with open(OUTPUT_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def main():
    parser = argparse.ArgumentParser(description="Calculate Star Dependency Index (SDI) per team via API.")
    parser.add_argument("--days", type=int, default=7, help="Number of past days to fetch (default: 7)")
    parser.add_argument("--min_games", type=int, default=MIN_GAMES_DEFAULT, help="Minimum games required")
    parser.add_argument("--fetch_missing", action="store_true", help="Batch-fetch missing box scores for match_center finished games")
    parser.add_argument("--full_season", action="store_true", help="Backfill all 2026-27 games from api_basketball_*.json and rebuild api_sdi_state.json cleanly")
    parser.add_argument("--max_fetch", type=int, default=500, help="Max missing games to fetch (default: 500)")
    parser.add_argument("--verbose", action="store_true", help="Print verbose team details")
    args = parser.parse_args()

    print("\n" + "=" * 70)
    print("  STAR DEPENDENCY INDEX (SDI) CALCULATOR (API-POWERED)")
    print("=" * 70)

    season_key = _current_season_start_str()

    # 1. Load cached boxscores
    cached_boxscores = load_cached_boxscores()
    print(f"  Loaded {len(cached_boxscores)} previously cached game box scores.")

    # 2. Load finished games from match_center cache (and historical archive if --full_season)
    mc_games = load_match_center_games()
    print(f"  Loaded {len(mc_games)} finished games from match_center cache.")
    hist_games = load_historical_api_games(season_key) if args.full_season else {}
    if args.full_season:
        print(f"  Loaded {len(hist_games)} current-season historical games (>={season_key}).")

    # 3. Fetch recent games from API if requested
    api_games = []
    if args.days > 0 and API_KEY:
        api_games = fetch_recent_finished_games(days=args.days)

    # Merge into game_lookup (exclude NCAA D1/D2; handled natively via ncaa-api + build_ncaa_sdi)
    game_lookup = {}
    for g in list(hist_games.values()) + list(mc_games.values()):
        if _is_ncaa_lid(g.get("league_id")):
            continue
        gid = g["id"]
        if gid in game_lookup and not g.get("home_id") and game_lookup[gid].get("home_id"):
            continue
        game_lookup[gid] = g

    non_ncaa_api_games = []
    for g in api_games:
        lid = g.get("league", {}).get("id")
        if _is_ncaa_lid(lid):
            continue
        non_ncaa_api_games.append(g)
        game_lookup[g["id"]] = {
            "id": g["id"],
            "home_id": g["teams"]["home"]["id"],
            "home_name": g["teams"]["home"]["name"],
            "home_score": g["scores"]["home"]["total"] or 0,
            "away_id": g["teams"]["away"]["id"],
            "away_name": g["teams"]["away"]["name"],
            "away_score": g["scores"]["away"]["total"] or 0,
            "league_id": lid,
            "league_name": g.get("league", {}).get("name", "Unknown"),
        }

    # 3b. Load persistent cumulative API-Sports season state early so CI skips re-fetching already-accumulated games
    def _has_w_suffix(name: str) -> bool:
        n = (name or "").strip().lower()
        return n.endswith((" w", " (w)", " women", " woman", " ladies"))

    import re
    prev_data = load_previous_sdi()
    state_teams = {}
    if not args.full_season and os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                st = json.load(f)
            if st.get("season_start") == season_key and isinstance(st.get("teams"), dict):
                state_teams = st["teams"]
        except Exception:
            state_teams = {}

    seen_state_gids = {
        gid
        for entry in state_teams.values()
        for gid in entry.get("seen_game_ids", [])
    }

    # 4. Fetch missing box scores in batches of 20 if requested
    if (args.full_season or args.fetch_missing) and API_KEY:
        missing_gids = [gid for gid in game_lookup if gid not in cached_boxscores]
        if not args.full_season and args.max_fetch:
            missing_gids = missing_gids[:args.max_fetch]
        if missing_gids:
            print(f"  Fetching missing boxscores for {len(missing_gids)} games ({(len(missing_gids) + 19) // 20} batches)...")
            get_all_boxscores([{"id": gid} for gid in missing_gids], cached_boxscores)
    elif non_ncaa_api_games:
        pending_recent = [
            g for g in non_ncaa_api_games
            if g["id"] not in cached_boxscores and g["id"] not in seen_state_gids
        ]
        if pending_recent:
            print(f"  Skipping {len(non_ncaa_api_games) - len(pending_recent)} already-accumulated games; fetching {len(pending_recent)} new games.")
            get_all_boxscores(pending_recent, cached_boxscores)
        else:
            print(f"  All {len(non_ncaa_api_games)} recent finished games already accumulated in api_sdi_state.json; 0 API calls needed.")

    all_boxscores = cached_boxscores

    # 5. Season state team bootstrap & gender helpers
    def _is_women_league(league_name: str, lid_val=None) -> bool:
        ln = (league_name or "").strip().lower()
        return (
            lid_val in (423, 9423)
            or ("women" in ln)
            or ln.endswith((" w", " (w)"))
            or ("fem" in ln)
            or ("ladies" in ln)
            or any(tag in ln for tag in ("wnba", "wnbl", "lf2", "lbwl", "lfb"))
        )

    # Seed state cleanly on initial bootstrap (skipped during --full_season clean rebuild)
    if not args.full_season and not state_teams and prev_data and "teams" in prev_data:
        for t in prev_data["teams"]:
            if t.get("source") not in (None, "api-sports"):
                continue
            tname = (t.get("team") or "").strip()
            g_cnt = int(t.get("games_tracked") or 0)
            if not tname or g_cnt <= 0:
                continue
            off_val = t.get("avg_top1_off_share")
            state_teams[tname] = {
                "team": tname,
                "gender": t.get("gender") or ("W" if _has_w_suffix(tname) else "M"),
                "game_count": g_cnt,
                "sdi_sum": round(float(t.get("avg_sdi") or 0.0) * g_cnt, 2),
                "top1_sum": round(float(t.get("avg_top1_pct") or 0.0) * g_cnt, 2),
                "max_sdi": float(t.get("max_sdi") or 0.0),
                "min_sdi": float(t.get("min_sdi") if t.get("min_sdi") is not None else 100.0),
                "top_scorers": {
                    re.sub(r"\s+", " ", p["name"]).strip(): int(p.get("times_top2") or 1)
                    for p in t.get("top_players", []) if p.get("name")
                },
                "off_share_sum": round(float(off_val) * g_cnt, 2) if off_val is not None else 0.0,
                "off_share_count": g_cnt if off_val is not None else 0,
                "top_creators": ({t["top_creator"]: 1} if t.get("top_creator") else {}),
                "seen_game_ids": [],
            }

    def _accumulate_team_game(team_name, players_list, score, gender, gid):
        if not team_name or not players_list or not score or score <= 0:
            return False
        sdi, top1, stars, top1_off, creator = compute_sdi_for_players(players_list, score)
        if sdi is None:
            return False
        entry = state_teams.setdefault(team_name, {
            "team": team_name,
            "gender": gender,
            "game_count": 0,
            "sdi_sum": 0.0,
            "top1_sum": 0.0,
            "max_sdi": 0.0,
            "min_sdi": 100.0,
            "top_scorers": {},
            "off_share_sum": 0.0,
            "off_share_count": 0,
            "top_creators": {},
            "seen_game_ids": [],
        })
        seen_ids = entry.setdefault("seen_game_ids", [])
        if gid in seen_ids:
            return False
        entry["gender"] = gender
        entry["game_count"] += 1
        entry["sdi_sum"] = round(entry["sdi_sum"] + sdi, 2)
        entry["top1_sum"] = round(entry["top1_sum"] + top1, 2)
        entry["max_sdi"] = max(entry["max_sdi"], sdi)
        entry["min_sdi"] = min(entry["min_sdi"], sdi)
        for star in stars:
            clean_star = re.sub(r"\s+", " ", star).strip()
            entry["top_scorers"][clean_star] = entry["top_scorers"].get(clean_star, 0) + 1
        if top1_off is not None and creator:
            clean_creator = re.sub(r"\s+", " ", creator).strip()
            entry["off_share_sum"] = round(entry["off_share_sum"] + top1_off, 2)
            entry["off_share_count"] += 1
            entry["top_creators"][clean_creator] = entry["top_creators"].get(clean_creator, 0) + 1
        seen_ids.append(gid)
        if len(seen_ids) > 120:
            entry["seen_game_ids"] = seen_ids[-120:]
        return True

    processed_games = 0
    newly_accumulated = 0
    for gid, players in all_boxscores.items():
        if not players:
            continue
        ginfo = game_lookup.get(gid)
        if not ginfo:
            continue

        is_w_game = _is_women_league(ginfo.get("league_name", ""), ginfo.get("league_id"))
        team_players = defaultdict(list)
        for p in players:
            tid = p.get("team", {}).get("id")
            if tid:
                team_players[tid].append(p)

        team_pts = {tid: sum((p.get("points") or 0) for p in plist) for tid, plist in team_players.items()}
        h_sc, a_sc = ginfo["home_score"], ginfo["away_score"]
        for side in ("home", "away"):
            t_id = ginfo.get(f"{side}_id")
            t_name = ginfo[f"{side}_name"]
            if is_w_game and t_name and not _has_w_suffix(t_name):
                t_name = f"{t_name} W"
            t_gender = "W" if (is_w_game or _has_w_suffix(t_name)) else "M"
            t_score = ginfo[f"{side}_score"]
            side_players = team_players.get(t_id) if t_id in team_players else None
            if side_players is None and h_sc != a_sc and len(team_players) == 2:
                for cand_tid, pts_sum in team_pts.items():
                    if pts_sum == t_score:
                        side_players = team_players[cand_tid]
                        break
            if side_players and _accumulate_team_game(t_name, side_players, t_score, t_gender, gid):
                newly_accumulated += 1

        processed_games += 1

    print(f"  Processed {processed_games} boxscore games ({newly_accumulated} new team-game samples accumulated).")

    # Save persistent state (tracks 1-4 game teams across runs until they hit min_games)
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({
            "season_start": season_key,
            "updated_at": datetime.now().isoformat(),
            "teams": state_teams,
        }, f, indent=2, ensure_ascii=False)

    # 6. Build API-Sports SDI records meeting the credibility floor (args.min_games)
    new_team_records = {}
    for team_name, d in state_teams.items():
        g = int(d.get("game_count") or 0)
        if g < args.min_games:
            continue

        avg_sdi  = round(d["sdi_sum"] / g, 1)
        avg_top1 = round(d["top1_sum"] / g, 1)
        max_sdi  = round(d["max_sdi"], 1)
        min_sdi  = round(d["min_sdi"], 1)

        top_players = sorted(d.get("top_scorers", {}).items(), key=lambda x: x[1], reverse=True)
        top_players_list = [{"name": n, "times_top2": t} for n, t in top_players[:5]]

        if avg_sdi >= 55:
            risk = "RED"
            risk_label = "HIGH DEPENDENCY"
        elif avg_sdi >= 40:
            risk = "AMBER"
            risk_label = "MODERATE"
        else:
            risk = "GREEN"
            risk_label = "BALANCED"

        off_cnt = int(d.get("off_share_count") or 0)
        avg_off_share = round(d["off_share_sum"] / off_cnt, 1) if off_cnt > 0 else None
        if avg_off_share is not None:
            if avg_off_share >= 38.8:
                playmaker_risk = "HIGH"
            elif avg_off_share <= 31.5:
                playmaker_risk = "LOW"
            else:
                playmaker_risk = "MODERATE"
            top_creator_sorted = sorted(d.get("top_creators", {}).items(), key=lambda x: x[1], reverse=True)
            top_creator_name = top_creator_sorted[0][0] if top_creator_sorted else None
        else:
            playmaker_risk = None
            top_creator_name = None

        new_team_records[team_name] = {
            "team":               team_name,
            "games_tracked":      g,
            "avg_sdi":            avg_sdi,
            "avg_top1_pct":       avg_top1,
            "max_sdi":            max_sdi,
            "min_sdi":            min_sdi,
            "risk":               risk,
            "risk_label":         risk_label,
            "top_players":        top_players_list,
            "avg_top1_off_share": avg_off_share,
            "playmaker_risk":     playmaker_risk,
            "top_creator":        top_creator_name,
            "source":             "api-sports",
            "gender":             d.get("gender") or ("W" if _has_w_suffix(team_name) else "M"),
        }

    # 7. Merge surviving NCAA / Proballers records (>= args.min_games) + credible API-Sports records
    merged_teams = {}
    if prev_data and "teams" in prev_data:
        for t in prev_data["teams"]:
            if t.get("source") in (None, "api-sports"):
                continue
            if (t.get("games_tracked") or 0) < args.min_games:
                continue
            for p in t.get("top_players", []):
                if "name" in p:
                    p["name"] = re.sub(r"\s+", " ", p["name"]).strip()
            merged_teams[t["team"]] = t

    for team_name, rec in new_team_records.items():
        merged_teams[team_name] = rec

    results = list(merged_teams.values())
    results.sort(key=lambda x: x.get("avg_sdi", 0), reverse=True)

    red_count   = sum(1 for r in results if r.get("risk") == "RED")
    amber_count = sum(1 for r in results if r.get("risk") == "AMBER")
    green_count = sum(1 for r in results if r.get("risk") == "GREEN")

    output = {
        "generated_at":     datetime.now().isoformat(),
        "total_teams":      len(results),
        "source":           "api-basketball",
        "summary": {
            "red_high_dependency": red_count,
            "amber_moderate":      amber_count,
            "green_balanced":      green_count,
        },
        "teams": results
    }

    os.makedirs(os.path.dirname(OUTPUT_FILE), exist_ok=True)
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2, ensure_ascii=False)

    if os.path.exists(os.path.dirname(FRONTEND_SDI)):
        with open(FRONTEND_SDI, "w", encoding="utf-8") as f:
            json.dump(output, f, indent=2, ensure_ascii=False)

    print(f"\n  Results: {len(results)} teams published (>={args.min_games}g) | {len(state_teams)} total API-Sports teams tracked in state.")
    print(f"  Risk breakdown: RED={red_count} | AMBER={amber_count} | GREEN={green_count}")
    print(f"  Output saved -> {OUTPUT_FILE}")

    # Print top 10 most star-dependent teams
    print(f"\n  TOP 10 MOST STAR-DEPENDENT TEAMS:")
    print(f"  {'Team':<35} {'SDI':>6} {'Top1':>5} {'Risk':<8} {'Key Players'}")
    print("  " + "-" * 85)
    for r in results[:10]:
        stars = ", ".join(p["name"] for p in r.get("top_players", [])[:2])
        print(f"  {r['team']:<35} {r.get('avg_sdi', 0):>5}% {r.get('avg_top1_pct', 0):>4}% {r.get('risk_label', ''):<12} {stars}")

    # Also merge all NCAA (D1/D2) box scores
    try:
        from scripts.build_ncaa_sdi import build_ncaa_sdi
        print("\n" + "=" * 70)
        print("  MERGING NCAA (D1/D2) BOX SCORES INTO SDI DATABASE")
        print("=" * 70)
        build_ncaa_sdi(min_games=args.min_games)
    except Exception as e:
        print(f"  [!] Note: Could not auto-merge NCAA SDI: {e}")


if __name__ == "__main__":
    main()
