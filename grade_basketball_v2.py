"""
grade_basketball_v2.py
───────────────────
Fetches final scores from api-basketball.com and patches the daily V2 prediction JSON
with actual results (scores, 1X2 outcome). Run once after matches finish.

Usage:
    python grade_basketball_v2.py                    # grades today
    python grade_basketball_v2.py --date 2026-03-20  # grades a specific date
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta
import requests
from typing import Optional
from concurrent.futures import ThreadPoolExecutor, as_completed
from dotenv import load_dotenv

from core.ncaa_api_client import (
    NCAA_D2_LEAGUE_IDS,
    fetch_ncaa_halftime,
    fetch_ncaa_period_scores,
    fetch_ncaa_scoreboard,
)

load_dotenv()

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

API_KEY  = os.getenv("API_BASKETBALL_KEY")
BASE_URL = "https://v1.basketball.api-sports.io"
HEADERS  = {"x-apisports-key": API_KEY}
DATA_DIR = os.path.join(os.path.dirname(__file__), "data", "basketball")

def predictions_path(date: str) -> str:
    clean_date = date.replace("_v2", "")
    return os.path.join(DATA_DIR, f"universal_predictions_{clean_date}_v2.json")

def load_predictions(date: str) -> dict:
    path = predictions_path(date)
    if not os.path.exists(path):
        raise FileNotFoundError(f"No prediction file for {date}: {path}")
    with open(path, encoding="utf-8") as f:
        return json.load(f)

def save_predictions(date: str, data: dict) -> None:
    path = predictions_path(date)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"), ensure_ascii=False)
    print(f"  Saved → {path}")

def fetch_fixtures_for_date(date: str) -> list:
    """Return all finished fixtures for the given date."""
    url = f"{BASE_URL}/games"
    params = {"date": date}
    try:
        r = requests.get(url, headers=HEADERS, params=params, timeout=20)
        r.raise_for_status()
        data = r.json()
        if data.get("errors"):
            print(f"  [X] API-Sports Error: {data.get('errors')}")
        all_fixtures = data.get("response", [])
        finished = [f for f in all_fixtures if f.get("status", {}).get("short") in ("FT", "AOT")]
        return finished
    except Exception as e:
        print(f"  [!] API error: {e}")
        return []


def _normalize_name(name: str) -> str:
    """Lowercase + strip common suffixes for fuzzy team matching."""
    import re
    name = name.lower().strip()
    name = re.sub(r'\b(bc|bk|basketball|club|sporting|fc|ac|sc)\b', '', name)
    return re.sub(r'\s+', ' ', name).strip()


def _delta_tier(delta: float) -> str:
    """Return ASCII accuracy tier string for a given absolute delta."""
    if delta <= 4.0:    return "BULLSEYE"
    elif delta <= 8.5:  return "EXCELLENT"
    elif delta <= 14.5: return "SOLID"
    elif delta <= 21.0: return "MISS"
    else:               return "BUST"

def is_corrupt_score(h_s, a_s, model_total=None, h_scores=None, a_scores=None) -> tuple[bool, str]:
    """
    Robust 3-layer anomaly guard to detect incomplete or frozen API feeds.
    Excludes real walkovers/forfeits (0-20, 20-0).
    
    1. Absolute floor: Regulation 5v5 basketball games never total < 80 points.
    2. Model sanity floor: A finished game never scores < 55% of projected total.
    3. Quarter freeze signature: In a finished game, teams don't both score 0 in Q3 and Q4, or Q2, Q3, Q4.
    """
    if h_s is None or a_s is None:
        return True, "missing scores"
    
    # Walkovers / Forfeits are handled separately (awarded_match)
    if (h_s == 0 and a_s == 20) or (h_s == 20 and a_s == 0):
        return False, ""
    
    total = int(h_s) + int(a_s)
    
    # Layer 1: Absolute Floor (< 80 pts)
    if total < 80:
        return True, f"total score {total} < 80 pts"
        
    # Layer 2: Model Sanity Ratio (< 55% of model projection)
    if model_total and model_total >= 100:
        if total < (0.55 * model_total):
            return True, f"total {total} < 55% of model ({model_total:.1f})"
            
    # Layer 3: Quarter freeze signature (both teams 0 in later quarters)
    # Only applies if quarter breakdown was actually recorded (not None)
    if h_scores and a_scores:
        has_quarters = any(
            h_scores.get(q) is not None or a_scores.get(q) is not None
            for q in ("quarter_1", "quarter_2", "quarter_3", "quarter_4")
        )
        if has_quarters:
            hq2 = h_scores.get("quarter_2") or 0
            aq2 = a_scores.get("quarter_2") or 0
            hq3 = h_scores.get("quarter_3") or 0
            aq3 = a_scores.get("quarter_3") or 0
            hq4 = h_scores.get("quarter_4") or 0
            aq4 = a_scores.get("quarter_4") or 0
            
            # Frozen after Q1 (Q2, Q3, Q4 are all 0)
            if (hq2 + aq2 == 0) and (hq3 + aq3 == 0) and (hq4 + aq4 == 0):
                return True, "frozen feed after Q1 (Q2, Q3, Q4 are 0)"
                
            # Frozen at halftime (Q3 and Q4 both 0)
            if (hq3 + aq3 == 0) and (hq4 + aq4 == 0):
                return True, "frozen feed at halftime (Q3, Q4 are 0)"
            
    return False, ""


def _to_int_or_none(val):
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (ValueError, TypeError):
        return None


def _extract_api_period_scores(h_scores: dict, a_scores: dict) -> dict | None:
    """Extract Q1-Q4 (or 1H/2H when feed provides verified halves) + optional OT from API-Basketball scores."""
    if not h_scores or not a_scores:
        return None

    hq = [_to_int_or_none(h_scores.get(f"quarter_{i}")) for i in range(1, 5)]
    aq = [_to_int_or_none(a_scores.get(f"quarter_{i}")) for i in range(1, 5)]
    h_ot = _to_int_or_none(h_scores.get("over_time"))
    a_ot = _to_int_or_none(a_scores.get("over_time"))
    h_tot = _to_int_or_none(h_scores.get("total"))
    a_tot = _to_int_or_none(a_scores.get("total"))

    period_scores = None
    if all(v is not None for v in hq + aq):
        period_scores = {
            "format": "quarters",
            "periods": [
                {"label": f"Q{i + 1}", "home": hq[i], "away": aq[i]}
                for i in range(4)
            ],
        }
    elif h_tot is not None and a_tot is not None:
        ot_h = h_ot or 0
        ot_a = a_ot or 0
        if hq[0] is not None and hq[1] is not None and aq[0] is not None and aq[1] is not None and hq[2] is None and hq[3] is None:
            if (hq[0] + hq[1] + ot_h == h_tot) and (aq[0] + aq[1] + ot_a == a_tot):
                period_scores = {
                    "format": "halves",
                    "periods": [
                        {"label": "1H", "home": hq[0], "away": aq[0]},
                        {"label": "2H", "home": hq[1], "away": aq[1]},
                    ],
                }
        elif hq[0] is not None and hq[2] is not None and aq[0] is not None and aq[2] is not None and hq[1] is None and hq[3] is None:
            if (hq[0] + hq[2] + ot_h == h_tot) and (aq[0] + aq[2] + ot_a == a_tot):
                period_scores = {
                    "format": "halves",
                    "periods": [
                        {"label": "1H", "home": hq[0], "away": aq[0]},
                        {"label": "2H", "home": hq[2], "away": aq[2]},
                    ],
                }

    if period_scores and h_ot is not None and a_ot is not None:
        period_scores["overtime"] = {"home": h_ot, "away": a_ot}

    return period_scores


def _normalize_team_boxscore(side: dict | None) -> dict | None:
    """Normalize uppercase (API-Basketball) or lowercase (NCAA) team boxscore stats."""
    if not isinstance(side, dict) or not side:
        return None
    def _num(*keys):
        for k in keys:
            if side.get(k) is not None:
                try:
                    return int(side[k])
                except (TypeError, ValueError):
                    pass
        return None

    fgm, fga = _num("fgm", "FGM"), _num("fga", "FGA")
    tpm, tpa = _num("3pm", "3PM"), _num("3pa", "3PA")
    ftm, fta = _num("ftm", "FTM"), _num("fta", "FTA")
    reb = _num("reb", "TRB", "trb")
    orb = _num("orb", "ORB")
    ast = _num("ast", "AST")
    tov = _num("tov", "TOV")
    stl = _num("stl", "STL")
    blk = _num("blk", "BLK")

    if fga is None and tpa is None and fta is None and reb is None:
        return None

    return {
        "fgm": fgm, "fga": fga, "fg_pct": round(fgm / fga * 100, 1) if (fgm is not None and fga) else None,
        "tpm": tpm, "tpa": tpa, "tp_pct": round(tpm / tpa * 100, 1) if (tpm is not None and tpa) else None,
        "ftm": ftm, "fta": fta, "ft_pct": round(ftm / fta * 100, 1) if (ftm is not None and fta) else None,
        "reb": reb, "orb": orb, "ast": ast, "tov": tov, "stl": stl, "blk": blk,
    }


def _build_boxscore_lookup(date: str):
    """Load local historical team boxscores for `date` from API-Basketball & NCAA archives."""
    import glob
    box_by_gid = {}
    box_by_teams = {}
    hist_dir = os.path.join(os.path.dirname(__file__), "data", "historical")
    patterns = [
        os.path.join(hist_dir, "api_basketball_*.json"),
        os.path.join(hist_dir, "ncaa_d1_*.json"),
        os.path.join(hist_dir, "ncaa_d2_*.json"),
    ]
    for pat in patterns:
        for path in glob.glob(pat):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
            except Exception:
                continue
            games = raw if isinstance(raw, list) else raw.get("games", [])
            base = os.path.basename(path)
            lid_str = base.split("_")[-1].replace(".json", "")
            lid = int(lid_str) if lid_str.isdigit() else 0
            for g in games:
                g_date = str(g.get("date") or "")[:10]
                if g_date != date:
                    continue
                stats = g.get("stats")
                if not isinstance(stats, dict):
                    continue
                h_box = _normalize_team_boxscore(stats.get("home"))
                a_box = _normalize_team_boxscore(stats.get("away"))
                if not h_box or not a_box:
                    continue
                payload = {"home": h_box, "away": a_box}
                gid = g.get("game_id") or g.get("id")
                if gid:
                    box_by_gid[gid] = payload
                ht = g.get("home_team") or g.get("home") or ""
                at = g.get("away_team") or g.get("away") or ""
                if ht and at:
                    box_by_teams[(lid, ht, at)] = payload
    return box_by_gid, box_by_teams


def _find_match_entry(pred: dict, by_game_id: dict, results_map: dict):
    """Look up graded result entry by game_id, exact league+team, parent NCAA league, or normalized name."""
    home_t = pred.get("home_team")
    away_t = pred.get("away_team")
    if not home_t or not away_t:
        return None

    pred_lid = pred.get("league_id", 0)
    gid = pred.get("game_id")
    if gid and gid in by_game_id:
        return by_game_id[gid]

    key = (pred_lid, home_t, away_t)
    if key in results_map:
        return results_map[key]

    parent_lid = 116 if (11600 <= pred_lid <= 11699) else (423 if (42300 <= pred_lid <= 42399) else pred_lid)
    parent_key = (parent_lid, home_t, away_t)
    if parent_key in results_map:
        return results_map[parent_key]

    pred_home_n = _normalize_name(home_t)
    pred_away_n = _normalize_name(away_t)
    for (lid, h, a), val in results_map.items():
        if lid in (pred_lid, parent_lid) and _normalize_name(h) == pred_home_n and _normalize_name(a) == pred_away_n:
            return val
    return None


def _build_results_lookup(date: str, target_preds: list) -> tuple[dict, dict]:
    """Fetch API-Basketball & NCAA finished games for target_preds and return (by_game_id, results_map)."""
    has_d1_ncaa = any(str(p.get("game_id") or "").startswith("ncaa_d1_") for p in target_preds)
    has_d2 = any(
        (p.get("league_id") in NCAA_D2_LEAGUE_IDS) or str(p.get("game_id") or "").startswith("ncaa_d2_")
        for p in target_preds
    )
    has_api = any(
        not str(p.get("game_id") or "").startswith("ncaa_d1_")
        and not str(p.get("game_id") or "").startswith("ncaa_d2_")
        and (p.get("league_id") not in NCAA_D2_LEAGUE_IDS)
        for p in target_preds
    )
    fixtures = fetch_fixtures_for_date(date) if (has_api or not (has_d1_ncaa or has_d2)) else []
    print(f"  Got {len(fixtures)} finished games from API")

    results_map = {}
    by_game_id = {}
    for fix in fixtures:
        lid = fix["league"]["id"]
        h_name = fix["teams"]["home"]["name"]
        a_name = fix["teams"]["away"]["name"]
        status = fix.get("status", {}).get("short")
        h_scores = fix.get("scores", {}).get("home", {})
        a_scores = fix.get("scores", {}).get("away", {})
        h_score = h_scores.get("total")
        a_score = a_scores.get("total")
        h_q1 = h_scores.get("quarter_1") or 0
        h_q2 = h_scores.get("quarter_2") or 0
        a_q1 = a_scores.get("quarter_1") or 0
        a_q2 = a_scores.get("quarter_2") or 0
        ht_home = (h_q1 + h_q2) if (h_scores.get("quarter_1") is not None) else None
        ht_away = (a_q1 + a_q2) if (a_scores.get("quarter_1") is not None) else None
        period_scores = _extract_api_period_scores(h_scores, a_scores)

        # Upstream API-Basketball Inversion Guard for NCAA Men text feeds
        if (lid == 116 or (11600 <= lid <= 11699)) and h_scores.get("quarter_1") is None:
            if h_score is not None and a_score is not None:
                h_score, a_score = a_score, h_score

        if h_score is not None and a_score is not None:
            corrupt, reason = is_corrupt_score(int(h_score), int(a_score), h_scores=h_scores, a_scores=a_scores)
            if corrupt:
                print(f"  [!] Omitting corrupt API feed: {h_name} vs {a_name} ({h_score}-{a_score}) - {reason}")
                continue
            entry = (int(h_score), int(a_score), status, ht_home, ht_away, period_scores)
            gid = fix.get("id")
            if gid:
                by_game_id[gid] = entry
            results_map[(lid, h_name, a_name)] = entry

    ncaa_levels_needed = []
    if has_d1_ncaa:
        ncaa_levels_needed.append("d1")
    if has_d2:
        ncaa_levels_needed.append("d2")

    if ncaa_levels_needed:
        ncaa_finished = []
        for lvl in ncaa_levels_needed:
            for div in ("men", "women"):
                for g in fetch_ncaa_scoreboard(date, division=div, level=lvl):
                    if g["status_short"] == "FT" and g["home_score"] is not None and g["away_score"] is not None:
                        g["_div"] = div
                        ncaa_finished.append(g)
        if ncaa_finished:
            print(f"  Got {len(ncaa_finished)} finished NCAA ({'/'.join(l.upper() for l in ncaa_levels_needed)}) games from ncaa-api")
            period_map = {}
            with ThreadPoolExecutor(max_workers=8) as ht_pool:
                futs = {ht_pool.submit(fetch_ncaa_period_scores, g["contest_id"], g.get("_div")): g["id"] for g in ncaa_finished}
                for fut in as_completed(futs):
                    try:
                        period_map[futs[fut]] = fut.result()
                    except Exception:
                        pass
            for g in ncaa_finished:
                h_s, a_s = int(g["home_score"]), int(g["away_score"])
                corrupt, reason = is_corrupt_score(h_s, a_s)
                if corrupt:
                    print(f"  [!] Omitting corrupt NCAA feed: {g['home']} vs {g['away']} ({h_s}-{a_s}) - {reason}")
                    continue
                ht_h, ht_a, period_scores = period_map.get(g["id"], (None, None, None))
                entry = (h_s, a_s, "FT", ht_h, ht_a, period_scores)
                by_game_id[g["id"]] = entry
                results_map[(g["league_id"], g["home"], g["away"])] = entry

    return by_game_id, results_map

def resolve_target_date(date_arg: Optional[str] = None) -> str:
    if date_arg:
        return date_arg
    now = datetime.now()
    today_str = now.strftime("%Y-%m-%d")
    yesterday_str = (now - timedelta(days=1)).strftime("%Y-%m-%d")

    # If today's predictions file doesn't exist, check yesterday
    if not os.path.exists(predictions_path(today_str)):
        if os.path.exists(predictions_path(yesterday_str)):
            print(f"  [Auto-Date] Today's file ({today_str}) not found. Defaulting to yesterday ({yesterday_str}).")
            return yesterday_str
    # If running in morning hours (0-11 UTC) and yesterday's file has ungraded predictions
    elif now.hour < 12 and os.path.exists(predictions_path(yesterday_str)):
        try:
            with open(predictions_path(yesterday_str), encoding="utf-8") as f:
                ydata = json.load(f)
            if any(p.get("actual_result") is None for p in ydata.get("predictions", [])):
                print(f"  [Auto-Date] Early morning run ({now.hour:02d}:00) and yesterday ({yesterday_str}) has ungraded games. Defaulting to yesterday.")
                return yesterday_str
        except Exception:
            pass
    return today_str


def main():
    parser = argparse.ArgumentParser(description="Grade basketball predictions")
    parser.add_argument("--date",    default=None, help="Date to grade (YYYY-MM-DD)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force",   action="store_true",
                        help="Re-fetch finished games from API and re-grade all predictions from scratch")
    parser.add_argument("--regrade", action="store_true",
                        help="Recalculate Delta Matrix fields on already-graded games (no API call needed)")
    parser.add_argument("--backfill-periods", action="store_true",
                        help="Fetch and attach period_scores (and missing halftime scores) to already-graded games")
    parser.add_argument("--backfill-boxscores", action="store_true",
                        help="Attach team boxscore stats from local historical archives to already-graded games")
    args = parser.parse_args()

    date = resolve_target_date(args.date)
    print(f"\n{'='*60}")
    print(f"  GRADING BASKETBALL PREDICTIONS | {date}")
    print(f"{'='*60}")

    try:
        data = load_predictions(date)
    except FileNotFoundError as e:
        print(f"  {e}")
        return

    predictions = data.get("predictions", [])
    ungraded = [p for p in predictions if p.get("actual_result") is None and not p.get("awarded_match")]
    missing_delta = [
        p for p in predictions
        if p.get("actual_result")
        and p.get("accuracy_tier") is None
        and (p.get("model", {}).get("total") or p.get("model_total"))
    ]
    print(f"  {len(predictions)} total, {len(ungraded)} ungraded, {len(missing_delta)} graded but missing Delta fields")

    # --regrade: recalculate Delta fields on already-stored scores, no API call
    if args.regrade:
        if not missing_delta:
            print("  ✅ All graded games already have Delta fields.")
            return
        print(f"  🔄 Regrading {len(missing_delta)} games with Delta Matrix (using stored scores)...")
        graded_list = []
        patched = 0
        wins_by_model  = {}
        total_by_model = {}
        for pred in predictions:
            if pred.get("actual_result") and not args.force:
                h_s = pred.get("actual_home_score")
                a_s = pred.get("actual_away_score")
                m_total = pred.get("model_total") or pred.get("model", {}).get("total")
                corrupt, reason = is_corrupt_score(h_s, a_s, model_total=m_total)
                if corrupt:
                    print(f"  [CLEANUP] Un-grading corrupt game in regrade: {pred.get('home_team')} vs {pred.get('away_team')} ({h_s}-{a_s}) - {reason}")
                    p = pred.copy()
                    p["incomplete_feed"] = True
                    p["actual_home_score"] = None
                    p["actual_away_score"] = None
                    p["actual_result"] = None
                    p["accuracy_tier"] = None
                    p["total_delta"] = None
                    p["signed_delta"] = None
                    p["total_rpe"] = None
                    for k in ["halftime_home_score", "halftime_away_score", "halftime_total", "halftime_pct_of_model", "period_scores"]:
                        p.pop(k, None)
                    graded_list.append(p)
                    continue

            if pred.get("actual_result") and pred.get("accuracy_tier") is None:
                p = pred.copy()
                h_s = p.get("actual_home_score")
                a_s = p.get("actual_away_score")
                status = p.get("status", "FT")
                model_total = p.get("model", {}).get("total") or p.get("model_total")
                mdl = p.get("model_architecture", "[  SRS   ]")
                if h_s is not None and a_s is not None and model_total:
                    if status == "AOT":
                        p["accuracy_tier"] = "OT WARP"
                        p["total_delta"] = None
                        p["total_rpe"] = None
                    else:
                        actual_total = h_s + a_s
                        delta = abs(actual_total - model_total)
                        signed_delta = actual_total - model_total
                        rpe = (delta / actual_total) * 100 if actual_total > 0 else 0
                        p["total_delta"] = round(delta, 2)
                        p["signed_delta"] = round(signed_delta, 2)
                        p["total_rpe"] = round(rpe, 2)
                        p["accuracy_tier"] = _delta_tier(delta)
                    # Per-model outcome tracking
                    is_win = p.get("predicted_result") == p.get("actual_result")
                    wins_by_model[mdl]  = wins_by_model.get(mdl, 0)  + (1 if is_win else 0)
                    total_by_model[mdl] = total_by_model.get(mdl, 0) + 1
                    print(f"  [REGRADE] {pred['home_team']} vs {pred['away_team']} ({mdl.strip()}) → {p.get('accuracy_tier')}")
                    patched += 1
                graded_list.append(p)
            else:
                graded_list.append(pred)
        print(f"\n  Patched {patched} games with Delta fields.")
        if not args.dry_run:
            data["predictions"] = graded_list
            save_predictions(date, data)
        return

    if args.backfill_periods:
        missing_periods = [
            p for p in predictions
            if p.get("actual_result")
            and not p.get("awarded_match")
            and not p.get("incomplete_feed")
            and not p.get("period_scores")
        ]
        if not missing_periods:
            print("  ✅ All graded games already have period_scores.")
            return
        print(f"  🔄 Backfilling period_scores for {len(missing_periods)} graded games...")
        by_game_id, results_map = _build_results_lookup(date, missing_periods)
        patched = 0
        graded_list = []
        for pred in predictions:
            if pred.get("actual_result") and not pred.get("awarded_match") and not pred.get("incomplete_feed") and not pred.get("period_scores"):
                found = _find_match_entry(pred, by_game_id, results_map)
                if found:
                    _, _, _, ht_home, ht_away, period_scores = found
                    p = pred.copy()
                    changed = False
                    if period_scores:
                        p["period_scores"] = period_scores
                        changed = True
                    if ht_home is not None and ht_away is not None and p.get("halftime_total") is None:
                        ht_total = ht_home + ht_away
                        model_total_for_ht = p.get("model_total") or p.get("model", {}).get("total")
                        p["halftime_home_score"] = ht_home
                        p["halftime_away_score"] = ht_away
                        p["halftime_total"] = ht_total
                        if model_total_for_ht:
                            p["halftime_pct_of_model"] = round((ht_total / model_total_for_ht) * 100, 1)
                        changed = True
                    if changed:
                        patched += 1
                    graded_list.append(p)
                    continue
            graded_list.append(pred)
        print(f"  Patched period_scores on {patched}/{len(missing_periods)} games.")
        if not args.dry_run and patched > 0:
            data["predictions"] = graded_list
            save_predictions(date, data)
        return

    if args.backfill_boxscores:
        missing_box = [
            p for p in predictions
            if p.get("actual_result")
            and not p.get("awarded_match")
            and not p.get("incomplete_feed")
            and not p.get("boxscore")
        ]
        if not missing_box:
            print("  ✅ All graded games already have boxscores.")
            return
        print(f"  🔄 Backfilling boxscores for {len(missing_box)} graded games...")
        box_by_gid, box_by_teams = _build_boxscore_lookup(date)
        patched = 0
        graded_list = []
        for pred in predictions:
            if pred.get("actual_result") and not pred.get("awarded_match") and not pred.get("incomplete_feed") and not pred.get("boxscore"):
                found_box = _find_match_entry(pred, box_by_gid, box_by_teams)
                if found_box:
                    p = pred.copy()
                    p["boxscore"] = found_box
                    patched += 1
                    graded_list.append(p)
                    continue
            graded_list.append(pred)
        print(f"  Patched boxscores on {patched}/{len(missing_box)} games.")
        if not args.dry_run and patched > 0:
            data["predictions"] = graded_list
            save_predictions(date, data)
        return

    if not ungraded and not args.force:
        print("  ✅ Already graded. Run with --regrade to backfill Delta fields, or --force to re-grade.")
        return

    target_preds = predictions if args.force else ungraded
    by_game_id, results_map = _build_results_lookup(date, target_preds)
    if not by_game_id and not results_map:
        return
    box_by_gid, box_by_teams = _build_boxscore_lookup(date)

    matched = 0
    graded_list = []
    wins_by_model  = {}   # { model_architecture: win_count }
    total_by_model = {}   # { model_architecture: total_count }

    for pred in predictions:
        if pred.get("actual_result") and not args.force:
            # Self-healing check: if a game was previously graded with a corrupt score, un-grade it
            h_prev = pred.get("actual_home_score")
            a_prev = pred.get("actual_away_score")
            m_prev = pred.get("model_total") or pred.get("model", {}).get("total")
            corrupt, reason = is_corrupt_score(h_prev, a_prev, model_total=m_prev)
            if corrupt:
                print(f"  [CLEANUP] Un-grading corrupt game: {pred.get('home_team')} vs {pred.get('away_team')} ({h_prev}-{a_prev}) - {reason}")
                p = pred.copy()
                p["incomplete_feed"] = True
                p["actual_home_score"] = None
                p["actual_away_score"] = None
                p["actual_result"] = None
                p["accuracy_tier"] = None
                p["total_delta"] = None
                p["signed_delta"] = None
                p["total_rpe"] = None
                for k in ["halftime_home_score", "halftime_away_score", "halftime_total", "halftime_pct_of_model", "period_scores", "boxscore"]:
                    p.pop(k, None)
                graded_list.append(p)
                continue
            graded_list.append(pred)
            continue

        found_result = _find_match_entry(pred, by_game_id, results_map)

        if found_result:
            h_s, a_s, status, ht_home, ht_away, period_scores = found_result

            # Skip awarded/forfeited matches — 0-20 or 20-0 scores are not real game totals.
            # API short codes for awarded: 'FT:AW', 'AWD', 'WO' (walkover).
            # Also catch the unmistakable 0-20 / 20-0 score pattern as a fallback.
            is_awarded_status = status in ('FT:AW', 'AWD', 'WO', 'AWARDED')
            is_awarded_score  = (h_s == 0 and a_s == 20) or (h_s == 20 and a_s == 0)
            if is_awarded_status or is_awarded_score:
                p = pred.copy()
                p['awarded_match'] = True
                graded_list.append(p)
                print(f"  Skipping awarded match: {pred.get('home_team')} vs {pred.get('away_team')} ({h_s}-{a_s}, status={status})")
                continue

            # Skip corrupt / incomplete API feeds (3-layer guard)
            m_total = pred.get("model_total") or pred.get("model", {}).get("total")
            corrupt, reason = is_corrupt_score(h_s, a_s, model_total=m_total)
            if corrupt:
                p = pred.copy()
                p['incomplete_feed'] = True
                graded_list.append(p)
                print(f"  Skipping corrupt/incomplete feed: {pred.get('home_team')} vs {pred.get('away_team')} ({h_s}-{a_s}, status={status}) - {reason}")
                continue

            actual = "HOME" if h_s > a_s else "AWAY"
            
            p = pred.copy()
            p["actual_home_score"] = h_s
            p["actual_away_score"] = a_s
            p["actual_result"]     = actual
            p["status"]            = status

            # Store halftime scores if available from the API
            if ht_home is not None and ht_away is not None:
                ht_total = ht_home + ht_away
                model_total_for_ht = p.get("model_total") or p.get("model", {}).get("total")
                p["halftime_home_score"] = ht_home
                p["halftime_away_score"] = ht_away
                p["halftime_total"]      = ht_total
                if model_total_for_ht:
                    p["halftime_pct_of_model"] = round((ht_total / model_total_for_ht) * 100, 1)
            if period_scores:
                p["period_scores"] = period_scores
            found_box = _find_match_entry(pred, box_by_gid, box_by_teams)
            if found_box:
                p["boxscore"] = found_box
            
            # The Delta Grading Matrix
            # Bug 1 Fix: read flat model_total key (set by run_basketball_daily.py)
            model_total = p.get("model_total") or p.get("model", {}).get("total")
            if model_total:
                if status == "AOT":
                    p["accuracy_tier"] = "OT WARP"
                    p["total_delta"] = None
                    p["total_rpe"] = None
                else:
                    actual_total = h_s + a_s
                    delta = abs(actual_total - model_total)
                    signed_delta = actual_total - model_total
                    rpe = (delta / actual_total) * 100 if actual_total > 0 else 0
                    p["total_delta"] = round(delta, 2)
                    p["signed_delta"] = round(signed_delta, 2)
                    p["total_rpe"] = round(rpe, 2)
                    p["accuracy_tier"] = _delta_tier(delta)
            
            # Outcome grade
            mdl = p.get("model_architecture", "[  SRS   ]")
            is_win = (p.get("predicted_result") == actual)
            wins_by_model[mdl]  = wins_by_model.get(mdl, 0)  + (1 if is_win else 0)
            total_by_model[mdl] = total_by_model.get(mdl, 0) + 1
            
            # Formatted Output
            tier_str = p.get("accuracy_tier", "")
            print(f"  [OK] {pred['home_team']} {h_s}-{a_s} {pred['away_team']} ({mdl.strip()}) -> {actual} ({'WIN' if is_win else 'LOSS'}) | {tier_str}")
            graded_list.append(p)
            matched += 1
        else:
            graded_list.append(pred)

    # Per-model summary line
    for mdl, tot in total_by_model.items():
        w = wins_by_model.get(mdl, 0)
        label = mdl.strip()
        pct_str = f" ({100*w//tot}%)" if tot else ""
        print(f"  [{label}] Matched: {matched} | Accuracy: {w}/{tot}{pct_str}")

    if not args.dry_run:
        data["predictions"] = graded_list
        data["graded_at"] = datetime.now().isoformat()
        # Build per-model grade summary from all valid graded predictions
        grade_summary_by_model = {}
        for p in graded_list:
            if p.get("actual_result") and not p.get("awarded_match") and not p.get("incomplete_feed"):
                mdl = p.get("model_architecture", "[  SRS   ]").strip()
                if mdl not in grade_summary_by_model:
                    grade_summary_by_model[mdl] = {"wins": 0, "total": 0, "pct": 0}
                grade_summary_by_model[mdl]["total"] += 1
                if p.get("predicted_result") == p.get("actual_result"):
                    grade_summary_by_model[mdl]["wins"] += 1
        for mdl, stats in grade_summary_by_model.items():
            tot = stats["total"]
            w = stats["wins"]
            stats["pct"] = round(100 * w / tot, 1) if tot else 0
        data["grade_summary"] = grade_summary_by_model
        save_predictions(date, data)

if __name__ == "__main__":
    main()
