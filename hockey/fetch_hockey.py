"""
Historical & Live Data Collector for Ice Hockey:
  - North America: NHL (nhle API + MoneyPuck xG), AHL & PWHL (HockeyTech APIs)
  - Europe Tier A: Finland Liiga (liiga.fi API + native xG), SHL, HockeyAllsvenskan, Mestis (Flashscore)
  - Europe Tier B: DEL, DEL2, Swiss NL, Czech Extraliga, Austria ICEHL, KHL, Denmark, Norway (Flashscore)
  - Sportsbook Odds: Flashscore Odds Comparison GraphQL (PRIMARY across all 15 leagues:
    60m Reg, Incl. OT ML/Total/Puckline, Double Chance & 1st Period) with TheOddsAPI fallback
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import gzip
import io
import json
import os
from pathlib import Path
import re
import statistics
import sys
import time
from typing import Any
import unicodedata

from dotenv import load_dotenv
import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data" / "hockey"
JSONL_PATH = DATA_DIR / "hockey_matches.jsonl.gz"
MONEYPUCK_CACHE_PATH = DATA_DIR / "moneypuck_all_teams_2024plus.csv.gz"
ODDS_CACHE_PATH = DATA_DIR / "odds_cache.json"
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core.quant.flashscore import (
    fetch_flashscore_odds_batch,
    fetch_flashscore_upcoming_index,
)

NHL_WEB_BASE = "https://api-web.nhle.com/v1"
MONEYPUCK_ALL_TEAMS_URL = "https://moneypuck.com/moneypuck/playerData/careers/gameByGame/all_teams.csv"
HT_BASE = "https://lscluster.hockeytech.com/feed/index.php"
ODDS_API_BASE = "https://api.the-odds-api.com/v4"

HOCKEYTECH_LEAGUES: dict[str, dict[str, Any]] = {
    "AHL": {
        "client_code": "ahl",
        "key": "50c2cd9b5e18e390",
        "country": "USA/Canada",
        "max_seasons": 2,
    },
    "PWHL": {
        "client_code": "pwhl",
        "key": "446521baf8c38984",
        "country": "USA/Canada",
        "max_seasons": 2,
    },
}

LIIGA_API_BASE = "https://www.liiga.fi/api/v2/games"
FLASHSCORE_BASE = "https://www.flashscore.com"

NA_LIIGA_FS_PATHS: dict[str, str] = {
    "NHL": "/hockey/usa/nhl/",
    "AHL": "/hockey/usa/ahl/",
    "PWHL": "/hockey/usa/pwhl-women/",
    "LIIGA": "/hockey/finland/liiga/",
}

NA_FLASHSCORE_LEAGUES: dict[str, dict[str, Any]] = {
    "NCAA_MEN": {
        "country": "USA",
        "path": "/hockey/usa/ncaa/",
        "archive_slugs": ("ncaa-2025-2026", "ncaa-2024-2025", "ncaa-2023-2024"),
        "tier": "B",
    },
}

EURO_FLASHSCORE_LEAGUES: dict[str, dict[str, Any]] = {
    "SHL": {"country": "Sweden", "path": "/hockey/sweden/shl/", "archive_slugs": ("shl-2025-2026",), "tier": "A"},
    "ALLSVENSKAN": {"country": "Sweden", "path": "/hockey/sweden/hockeyallsvenskan/", "archive_slugs": ("hockeyallsvenskan-2025-2026",), "tier": "A"},
    "MESTIS": {"country": "Finland", "path": "/hockey/finland/mestis/", "archive_slugs": ("mestis-2025-2026",), "tier": "A"},
    "DEL": {"country": "Germany", "path": "/hockey/germany/del/", "archive_slugs": ("del-2025-2026",), "tier": "B"},
    "DEL2": {"country": "Germany", "path": "/hockey/germany/del2/", "archive_slugs": ("del2-2025-2026",), "tier": "B"},
    "SWISS_NL": {"country": "Switzerland", "path": "/hockey/switzerland/national-league/", "archive_slugs": ("national-league-2025-2026",), "tier": "B"},
    "CZECH_EXTRALIGA": {"country": "Czechia", "path": "/hockey/czech-republic/extraliga/", "archive_slugs": ("extraliga-2025-2026",), "tier": "B"},
    "ICEHL": {"country": "Austria", "path": "/hockey/austria/ice-hockey-league/", "archive_slugs": ("ice-hockey-league-2025-2026",), "tier": "B"},
    "KHL": {"country": "International", "path": "/hockey/russia/khl/", "archive_slugs": ("khl-2025-2026",), "tier": "B"},
    "DENMARK": {"country": "Denmark", "path": "/hockey/denmark/metal-ligaen/", "archive_slugs": ("metal-ligaen-2025-2026",), "tier": "B"},
    "NORWAY": {"country": "Norway", "path": "/hockey/norway/ehl/", "archive_slugs": ("ehl-2025-2026",), "tier": "B"},
}

ALL_FLASHSCORE_LEAGUES: dict[str, dict[str, Any]] = {
    **NA_FLASHSCORE_LEAGUES,
    **EURO_FLASHSCORE_LEAGUES,
}

ODDS_SPORT_CONFIG: list[tuple[str, str, str]] = [
    ("NHL", "icehockey_nhl", "h2h,spreads,totals"),
    ("AHL", "icehockey_ahl", "h2h,spreads,totals"),
    ("PWHL", "icehockey_pwhl", "h2h,totals"),
    ("LIIGA", "icehockey_liiga", "h2h,spreads,totals"),
    ("SHL", "icehockey_sweden_hockey_league", "h2h,spreads,totals"),
    ("ALLSVENSKAN", "icehockey_sweden_allsvenskan", "h2h,spreads,totals"),
    ("MESTIS", "icehockey_mestis", "h2h,totals"),
]

PREFERRED_BOOKS = [
    "pinnacle",
    "onexbet",
    "marathonbet",
    "betonlineag",
    "draftkings",
    "fanduel",
    "williamhill",
    "coolbet",
    "unibet_fr",
    "betclic_fr",
]

TEAM_ALIASES = {
    "utah hockey club": "utah mammoth",
    "utah hc": "utah mammoth",
    "st louis blues": "st. louis blues",
    "montreal canadiens": "montreal canadiens",
    "montreal victoire": "montreal victoire",
    "w b scranton penguins": "wilkes barre scranton penguins",
    "wb scranton penguins": "wilkes barre scranton penguins",
    "wilkes barre scranton": "wilkes barre scranton penguins",
    # Finland Liiga (liiga.fi <-> Flashscore <-> OddsAPI)
    "hameenlinna": "hpk",
    "ifk helsinki": "hifk",
    "k espoo": "kiekko espoo",
    "vaasan sport": "sport",
    "tps turku": "tps",
    # Sweden SHL (Flashscore <-> OddsAPI)
    "brynas if": "brynas",
    "djurgardens if": "djurgarden",
    "farjestad bk": "farjestad",
    "farjestads bk": "farjestad",
    "frolunda hc": "frolunda",
    "frolunda indians": "frolunda",
    "hv71": "hv 71",
    "linkoping hc": "linkoping",
    "linkopings hc": "linkoping",
    "lulea hf": "lulea",
    "malmo redhawks": "malmo",
    "if malmo redhawks": "malmo",
    "orebro hk": "orebro",
    "rogle bk": "rogle",
    "skelleftea aik": "skelleftea",
    "timra ik": "timra",
    "vaxjo lakers": "vaxjo",
    "vaxjo lakers hc": "vaxjo",
    # Sweden HockeyAllsvenskan (Flashscore <-> OddsAPI)
    "almtuna is": "almtuna",
    "ik oskarshamn": "oskarshamn",
    "kalmar hc": "kalmar",
    "leksands if": "leksand",
    "modo hockey": "modo",
    "mora ik": "mora",
    "nybro vikings if": "nybro",
    "nybro vikings": "nybro",
    "sodertalje sk": "sodertalje",
    "vimmerby hc": "vimmerby",
    "visby roma hk": "visby roma",
    "vasteras ik": "vasteras",
    "ostersunds ik": "ostersund",
    "if bjorkloven": "if bjorkloven",
    "if troja ljungby": "troja ljungby",
    # Finland Mestis (Flashscore <-> OddsAPI)
    "kiekko vantaa": "k vantaa",
    "jokp": "kiekko pojat",
    "keupa ht": "keupa",
    "tuto hockey": "tuto",
}


def normalize_team_name(name: str, *, strip_women: bool = False) -> str:
    """Accent-fold, normalize punctuation, and resolve known franchise renames."""
    s = unicodedata.normalize("NFKD", str(name or ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower().strip()
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if strip_women:
        s = re.sub(r"\s+w$", "", s).strip()
    return TEAM_ALIASES.get(s, s)


def make_session() -> requests.Session:
    s = requests.Session()
    retries = Retry(
        total=4,
        backoff_factor=0.6,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
    )
    adapter = HTTPAdapter(max_retries=retries, pool_connections=20, pool_maxsize=20)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    s.headers.update({"User-Agent": "Mozilla/5.0 (compatible; BlowroutHockey/1.0)"})
    return s


def load_matches_store(path: Path = JSONL_PATH) -> list[dict[str, Any]]:
    """Load canonical matches from hockey_matches.jsonl.gz sorted chronologically."""
    if not path.exists():
        return []
    recs: list[dict[str, Any]] = []
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                recs.append(json.loads(line))
    recs.sort(key=lambda m: (m.get("match_date", ""), m.get("start_time_utc", ""), m.get("match_id", "")))
    return recs


def save_matches_store(matches: list[dict[str, Any]], path: Path = JSONL_PATH) -> None:
    """Deduplicate by match_id and save chronologically sorted matches cleanly."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    by_id: dict[str, dict[str, Any]] = {}
    for m in matches:
        mid = str(m.get("match_id") or "")
        if mid:
            by_id[mid] = m
    ordered = sorted(
        by_id.values(),
        key=lambda m: (m.get("match_date", ""), m.get("start_time_utc", ""), m.get("match_id", "")),
    )
    tmp_path = path.with_suffix(".tmp.gz")
    with gzip.open(tmp_path, "wt", encoding="utf-8") as fh:
        for m in ordered:
            fh.write(json.dumps(m, separators=(",", ":"), ensure_ascii=False) + "\n")
    tmp_path.replace(path)


def _parse_toi_sec(toi_str: Any) -> int:
    if toi_str is None:
        return 0
    if isinstance(toi_str, (int, float)):
        return int(toi_str)
    parts = str(toi_str).strip().split(":")
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        return int(parts[0]) * 60 + int(parts[1])
    return 0


def _parse_save_shots(val: Any) -> tuple[int, int]:
    """Parse '29/31' -> (saves=29, shots_against=31)."""
    if not val or "/" not in str(val):
        return 0, 0
    a, b = str(val).split("/", 1)
    try:
        return int(a), int(b)
    except ValueError:
        return 0, 0


# ---------------------------------------------------------------------------
# 1. MoneyPuck Game-by-Game NHL xG Cache
# ---------------------------------------------------------------------------

def load_moneypuck_xg_map(refresh: bool = False, max_age_hours: float = 12.0) -> dict[tuple[int, str], dict[str, float]]:
    """
    Download/cache MoneyPuck 2024+ team game-by-game xG & possession stats.
    Returns dict keyed by (nhl_game_id: int, team_abbrev: str).
    """
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    need_download = refresh or not MONEYPUCK_CACHE_PATH.exists()
    if not need_download and MONEYPUCK_CACHE_PATH.exists():
        age_hr = (time.time() - MONEYPUCK_CACHE_PATH.stat().st_mtime) / 3600.0
        if age_hr > max_age_hours:
            need_download = True

    usecols = [
        "team",
        "season",
        "gameId",
        "situation",
        "iceTime",
        "xGoalsFor",
        "xGoalsAgainst",
        "flurryAdjustedxGoalsFor",
        "flurryAdjustedxGoalsAgainst",
        "scoreVenueAdjustedxGoalsFor",
        "scoreVenueAdjustedxGoalsAgainst",
        "shotsOnGoalFor",
        "shotsOnGoalAgainst",
        "highDangerShotsFor",
        "highDangerShotsAgainst",
        "corsiPercentage",
        "fenwickPercentage",
        "penaltiesFor",
        "penaltiesAgainst",
        "goalsFor",
        "goalsAgainst",
    ]

    df: pd.DataFrame | None = None
    if need_download:
        try:
            sess = make_session()
            print("  Downloading MoneyPuck all_teams.csv (2024+ filter)...")
            r = sess.get(MONEYPUCK_ALL_TEAMS_URL, timeout=45)
            if r.status_code == 200:
                raw_df = pd.read_csv(io.StringIO(r.text), usecols=usecols)
                df = raw_df[raw_df["season"] >= 2024].copy()
                df.to_csv(MONEYPUCK_CACHE_PATH, index=False, compression="gzip")
                print(f"  Cached {len(df):,} MoneyPuck rows -> {MONEYPUCK_CACHE_PATH.name}")
        except Exception as exc:
            print(f"  [!] MoneyPuck download warning: {exc}")

    if df is None and MONEYPUCK_CACHE_PATH.exists():
        df = pd.read_csv(MONEYPUCK_CACHE_PATH)
    if df is None or df.empty:
        return {}

    xg_map: dict[tuple[int, str], dict[str, float]] = {}
    for row in df.itertuples(index=False):
        gid = int(row.gameId)
        tm = str(row.team).upper()
        sit = str(row.situation)
        entry = xg_map.setdefault((gid, tm), {})
        if sit == "all":
            entry["ice_time_sec"] = float(row.iceTime or 0.0)
            entry["xg"] = float(row.xGoalsFor or 0.0)
            entry["xga"] = float(row.xGoalsAgainst or 0.0)
            entry["xg_flurry"] = float(row.flurryAdjustedxGoalsFor or 0.0)
            entry["xga_flurry"] = float(row.flurryAdjustedxGoalsAgainst or 0.0)
            entry["xg_sv_adj"] = float(row.scoreVenueAdjustedxGoalsFor or 0.0)
            entry["xga_sv_adj"] = float(row.scoreVenueAdjustedxGoalsAgainst or 0.0)
            entry["mp_sog"] = float(row.shotsOnGoalFor or 0.0)
            entry["mp_soga"] = float(row.shotsOnGoalAgainst or 0.0)
            entry["hd_shots"] = float(row.highDangerShotsFor or 0.0)
            entry["hd_shots_against"] = float(row.highDangerShotsAgainst or 0.0)
            entry["corsi_pct"] = float(row.corsiPercentage or 0.5) * 100.0
            entry["fenwick_pct"] = float(row.fenwickPercentage or 0.5) * 100.0
            entry["penalties_taken"] = float(row.penaltiesFor or 0.0)
            entry["penalties_drawn"] = float(row.penaltiesAgainst or 0.0)
        elif sit == "5on5":
            entry["xg_5on5"] = float(row.xGoalsFor or 0.0)
            entry["xga_5on5"] = float(row.xGoalsAgainst or 0.0)
            entry["it_5on5"] = float(row.iceTime or 0.0)
        elif sit == "5on4":
            entry["xg_5on4"] = float(row.xGoalsFor or 0.0)
            entry["it_5on4"] = float(row.iceTime or 0.0)
        elif sit == "4on5":
            entry["xga_4on5"] = float(row.xGoalsAgainst or 0.0)
            entry["it_4on5"] = float(row.iceTime or 0.0)
    return xg_map


# ---------------------------------------------------------------------------
# 2. Official NHL API Collector
# ---------------------------------------------------------------------------

def _fetch_nhl_standings_map(sess: requests.Session) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    r = sess.get(f"{NHL_WEB_BASE}/standings/now", timeout=15)
    r.raise_for_status()
    ab_to_name: dict[str, str] = {}
    standings_info: dict[str, dict[str, Any]] = {}
    for row in r.json().get("standings", []):
        ab = (row.get("teamAbbrev") or {}).get("default")
        nm = (row.get("teamName") or {}).get("default")
        if ab and nm:
            ab_to_name[ab] = nm
            standings_info[ab] = {
                "team": ab,
                "team_name": nm,
                "gp": row.get("gamesPlayed", 0),
                "pts": row.get("points", 0),
                "point_pct": row.get("pointPctg", 0.5),
                "rw": row.get("regulationWins", 0),
                "gf": row.get("goalFor", 0),
                "ga": row.get("goalAgainst", 0),
            }
    return ab_to_name, standings_info


def _fetch_nhl_single_game_detail(
    sess: requests.Session,
    gid: int,
    shell: dict[str, Any],
    ab_to_name: dict[str, str],
    xg_map: dict[tuple[int, str], dict[str, float]],
) -> dict[str, Any] | None:
    try:
        rl = sess.get(f"{NHL_WEB_BASE}/gamecenter/{gid}/landing", timeout=12)
        rb = sess.get(f"{NHL_WEB_BASE}/gamecenter/{gid}/boxscore", timeout=12)
        if rl.status_code != 200 or rb.status_code != 200:
            return None
        land = rl.json()
        box = rb.json()
    except Exception:
        return None

    h_obj = land.get("homeTeam") or {}
    a_obj = land.get("awayTeam") or {}
    h_ab = h_obj.get("abbrev") or shell["home_ab"]
    a_ab = a_obj.get("abbrev") or shell["away_ab"]
    h_name = ab_to_name.get(h_ab) or (
        f"{(h_obj.get('placeName') or {}).get('default', '')} {(h_obj.get('commonName') or {}).get('default', '')}".strip()
        or h_ab
    )
    a_name = ab_to_name.get(a_ab) or (
        f"{(a_obj.get('placeName') or {}).get('default', '')} {(a_obj.get('commonName') or {}).get('default', '')}".strip()
        or a_ab
    )

    p_home = {1: 0, 2: 0, 3: 0, "OT": 0}
    p_away = {1: 0, 2: 0, 3: 0, "OT": 0}
    # Count regulation + OT power-play goals from landing scoring feed
    pp_goals_h = 0
    pp_goals_a = 0
    for per in (land.get("summary") or {}).get("scoring", []):
        pd_ = per.get("periodDescriptor") or {}
        ptype = pd_.get("periodType", "REG")
        pnum = pd_.get("number", 0)
        for gl in per.get("goals", []):
            tab = (gl.get("teamAbbrev") or {}).get("default")
            strength = str(gl.get("strength") or "").lower()
            if tab == h_ab:
                if ptype == "REG" and pnum in (1, 2, 3):
                    p_home[pnum] += 1
                elif ptype == "OT":
                    p_home["OT"] += 1
                if strength == "pp" and ptype in ("REG", "OT"):
                    pp_goals_h += 1
            elif tab == a_ab:
                if ptype == "REG" and pnum in (1, 2, 3):
                    p_away[pnum] += 1
                elif ptype == "OT":
                    p_away["OT"] += 1
                if strength == "pp" and ptype in ("REG", "OT"):
                    pp_goals_a += 1

    outcome = (box.get("gameOutcome") or {}).get("lastPeriodType") or shell.get("outcome_type") or "REG"
    reg_h = p_home[1] + p_home[2] + p_home[3]
    reg_a = p_away[1] + p_away[2] + p_away[3]
    final_h = h_obj.get("score")
    final_a = a_obj.get("score")
    if final_h is None or final_a is None:
        return None

    # Goalies from boxscore playerByGameStats
    def _extract_starter(side_key: str) -> dict[str, Any]:
        goalies = ((box.get("playerByGameStats") or {}).get(side_key) or {}).get("goalies") or []
        if not goalies:
            return {}
        starter = next((g for g in goalies if g.get("starter")), None)
        if not starter:
            starter = max(goalies, key=lambda g: _parse_toi_sec(g.get("toi")))
        sv, sa = _parse_save_shots(starter.get("saveShotsAgainst"))
        ga = starter.get("goalsAgainst")
        if ga is None and sa >= sv:
            ga = sa - sv
        return {
            "starter_goalie_id": str(starter.get("playerId") or ""),
            "starter_goalie_name": ((starter.get("name") or {}).get("default") or "").strip(),
            "starter_sa": int(sa),
            "starter_ga": int(ga or 0),
            "starter_toi_sec": _parse_toi_sec(starter.get("toi")),
        }

    h_gl = _extract_starter("homeTeam")
    a_gl = _extract_starter("awayTeam")
    h_mp = xg_map.get((gid, h_ab), {})
    a_mp = xg_map.get((gid, a_ab), {})

    season_int = int(shell["season"][:4])
    season_fmt = f"{season_int}-{str(season_int + 1)[-2:]}"

    return {
        "match_id": f"nhl_{gid}",
        "source_id": str(gid),
        "league": "NHL",
        "country": "USA/Canada",
        "season": season_fmt,
        "game_type": "PO" if shell["game_type"] == 3 else "REG",
        "match_date": shell["match_date"],
        "start_time_utc": shell["start_time_utc"],
        "status": "FINAL",
        "outcome_type": outcome,
        "home": {
            "team": h_ab,
            "team_name": h_name,
            "final_goals": int(final_h),
            "reg_goals": int(reg_h),
            "p1_goals": int(p_home[1]),
            "p2_goals": int(p_home[2]),
            "p3_goals": int(p_home[3]),
            "ot_goals": int(p_home["OT"]),
            "sog": int(h_obj.get("sog") or h_mp.get("mp_sog") or 0),
            "pp_goals": pp_goals_h,
            "pp_opps": int(round(h_mp.get("penalties_drawn") or 0)),
            **h_mp,
            **h_gl,
        },
        "away": {
            "team": a_ab,
            "team_name": a_name,
            "final_goals": int(final_a),
            "reg_goals": int(reg_a),
            "p1_goals": int(p_away[1]),
            "p2_goals": int(p_away[2]),
            "p3_goals": int(p_away[3]),
            "ot_goals": int(p_away["OT"]),
            "sog": int(a_obj.get("sog") or a_mp.get("mp_sog") or 0),
            "pp_goals": pp_goals_a,
            "pp_opps": int(round(a_mp.get("penalties_drawn") or 0)),
            **a_mp,
            **a_gl,
        },
    }


def _extract_upcoming_nhl_starter_hint(land: dict[str, Any], side_key: str) -> dict[str, Any]:
    """Extract projected/leader goalie from NHL landing matchup block if published."""
    comp = (land.get("matchup") or {}).get("goalieComparison") or {}
    side = comp.get(side_key) or {}
    leaders = side.get("leaders") or []
    if not leaders:
        return {}
    # Prefer goalie with most gamesPlayed or highest savePctg among active leaders
    best = max(leaders, key=lambda l: (l.get("gamesPlayed", 0), l.get("savePctg", 0.0)))
    nm = (best.get("name") or {}).get("default")
    if not nm and (best.get("firstName") or best.get("lastName")):
        nm = f"{(best.get('firstName') or {}).get('default', '')[:1]}. {(best.get('lastName') or {}).get('default', '')}".strip(". ")
    return {
        "starter_goalie_id": str(best.get("playerId") or ""),
        "starter_goalie_name": nm or "",
        "nhl_api_save_pct": best.get("savePctg"),
        "nhl_api_gaa": best.get("gaa"),
    }


def collect_nhl(
    existing_ids: set[str],
    seasons: list[str] | None = None,
    days_ahead: int = 3,
    refresh_mp: bool = False,
    store_ref: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
    """Sync NHL completed games incrementally + return upcoming NHL fixtures."""
    if seasons is None:
        seasons = ["20242025", "20252026", "20262027"]

    sess = make_session()
    ab_to_name, _ = _fetch_nhl_standings_map(sess)
    xg_map = load_moneypuck_xg_map(refresh=refresh_mp)

    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    max_fut_utc = (datetime.now(timezone.utc) + timedelta(days=days_ahead)).strftime("%Y-%m-%d")

    shells: dict[int, dict[str, Any]] = {}
    for abbrev in sorted(ab_to_name.keys()):
        for seas in seasons:
            try:
                r = sess.get(f"{NHL_WEB_BASE}/club-schedule-season/{abbrev}/{seas}", timeout=12)
                if r.status_code != 200:
                    continue
                for g in r.json().get("games", []):
                    gt = g.get("gameType")
                    if gt not in (2, 3):
                        continue
                    gid = int(g["id"])
                    if gid in shells:
                        continue
                    shells[gid] = {
                        "gid": gid,
                        "season": seas,
                        "game_type": gt,
                        "match_date": g.get("gameDate", ""),
                        "start_time_utc": g.get("startTimeUTC", ""),
                        "game_state": g.get("gameState", ""),
                        "home_ab": (g.get("homeTeam") or {}).get("abbrev", ""),
                        "away_ab": (g.get("awayTeam") or {}).get("abbrev", ""),
                        "outcome_type": (g.get("gameOutcome") or {}).get("lastPeriodType", "REG"),
                    }
            except Exception:
                continue

    missing_finals = [
        sh for gid, sh in shells.items()
        if sh["game_state"] in ("OFF", "FINAL") and f"nhl_{gid}" not in existing_ids
    ]
    missing_finals.sort(key=lambda s: (s["match_date"], s["gid"]))

    new_records: list[dict[str, Any]] = []
    if missing_finals:
        print(f"  NHL: fetching {len(missing_finals)} newly completed game details...", flush=True)
        with ThreadPoolExecutor(max_workers=16) as pool:
            futs = {
                pool.submit(_fetch_nhl_single_game_detail, sess, sh["gid"], sh, ab_to_name, xg_map): sh["gid"]
                for sh in missing_finals
            }
            done_n = 0
            for fut in as_completed(futs):
                rec = fut.result()
                if rec:
                    new_records.append(rec)
                done_n += 1
                if done_n % 400 == 0:
                    print(f"    ...NHL cached {done_n}/{len(missing_finals)}", flush=True)
                    if store_ref is not None and new_records:
                        save_matches_store(store_ref + new_records)

    # Upcoming NHL games in window
    upcoming: list[dict[str, Any]] = []
    fut_shells = [
        sh for sh in shells.values()
        if sh["game_state"] in ("FUT", "PRE", "CRIT")
        and today_utc <= sh["match_date"] <= max_fut_utc
    ]
    fut_shells.sort(key=lambda s: (s["start_time_utc"], s["gid"]))

    for sh in fut_shells:
        gid = sh["gid"]
        h_hint, a_hint = {}, {}
        try:
            rl = sess.get(f"{NHL_WEB_BASE}/gamecenter/{gid}/landing", timeout=10)
            if rl.status_code == 200:
                lj = rl.json()
                h_hint = _extract_upcoming_nhl_starter_hint(lj, "homeTeam")
                a_hint = _extract_upcoming_nhl_starter_hint(lj, "awayTeam")
        except Exception:
            pass
        h_ab, a_ab = sh["home_ab"], sh["away_ab"]
        upcoming.append({
            "match_id": f"nhl_{gid}",
            "league": "NHL",
            "country": "USA/Canada",
            "game_type": "PO" if sh["game_type"] == 3 else "REG",
            "match_date": sh["match_date"],
            "start_time_utc": sh["start_time_utc"],
            "status": sh["game_state"],
            "home_team": h_ab,
            "home_name": ab_to_name.get(h_ab, h_ab),
            "away_team": a_ab,
            "away_name": ab_to_name.get(a_ab, a_ab),
            "home_goalie_hint": h_hint,
            "away_goalie_hint": a_hint,
        })

    return new_records, upcoming, ab_to_name


# ---------------------------------------------------------------------------
# 3. HockeyTech Collector (AHL & PWHL)
# ---------------------------------------------------------------------------

def _safe_ht_int(v: Any) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _fetch_ht_game_detail(
    sess: requests.Session,
    league_name: str,
    client_code: str,
    api_key: str,
    season_label: str,
    game_type: str,
    row: dict[str, Any],
    team_id_to_info: dict[str, dict[str, str]],
) -> dict[str, Any] | None:
    gid = row.get("game_id") or row.get("id")
    if not gid:
        return None
    try:
        url = (
            f"{HT_BASE}?feed=gc&tab=gamesummary&game_id={gid}&fmt=json"
            f"&key={api_key}&client_code={client_code}"
        )
        r = sess.get(url, timeout=12)
        if r.status_code != 200:
            return None
        gsum = (r.json().get("GC") or {}).get("Gamesummary") or {}
    except Exception:
        return None

    meta = gsum.get("meta") or {}
    h_meta = gsum.get("home") or {}
    v_meta = gsum.get("visitor") or {}
    hid = str(h_meta.get("id") or row.get("home_team") or "")
    aid = str(v_meta.get("id") or row.get("visiting_team") or "")
    h_info = team_id_to_info.get(hid, {})
    a_info = team_id_to_info.get(aid, {})

    h_name = h_meta.get("name") or h_info.get("name") or row.get("home_team_name") or hid
    a_name = v_meta.get("name") or a_info.get("name") or row.get("visiting_team_name") or aid
    h_code = h_meta.get("code") or h_info.get("code") or h_name
    a_code = v_meta.get("code") or a_info.get("code") or a_name

    gbp = gsum.get("goalsByPeriod") or {}
    hg_per = gbp.get("home") or {}
    vg_per = gbp.get("visitor") or {}
    p1_h, p2_h, p3_h = _safe_ht_int(hg_per.get("1")), _safe_ht_int(hg_per.get("2")), _safe_ht_int(hg_per.get("3"))
    p1_a, p2_a, p3_a = _safe_ht_int(vg_per.get("1")), _safe_ht_int(vg_per.get("2")), _safe_ht_int(vg_per.get("3"))
    ot_h, ot_a = _safe_ht_int(hg_per.get("4")), _safe_ht_int(vg_per.get("4"))

    reg_h = p1_h + p2_h + p3_h
    reg_a = p1_a + p2_a + p3_a
    tot_goals = gsum.get("totalGoals") or {}
    final_h = _safe_ht_int(tot_goals.get("home") if tot_goals.get("home") is not None else meta.get("home_goal_count"))
    final_a = _safe_ht_int(tot_goals.get("visitor") if tot_goals.get("visitor") is not None else meta.get("visiting_goal_count"))

    is_so = str(meta.get("shootout")) == "1" or "SO" in str(row.get("game_status", ""))
    is_ot = str(row.get("overtime")) == "1" or ot_h > 0 or ot_a > 0 or "OT" in str(row.get("game_status", ""))
    outcome_type = "SO" if is_so else ("OT" if is_ot else "REG")

    tot_shots = gsum.get("totalShots") or {}
    pp_goals = gsum.get("powerPlayGoals") or {}
    pp_cnt = gsum.get("powerPlayCount") or {}

    def _ht_starter(lineup_key: str) -> dict[str, Any]:
        goalies = ((gsum.get(lineup_key) or {}).get("goalies") or []) if isinstance(gsum.get(lineup_key), dict) else []
        if not goalies:
            return {}
        starter = next((g for g in goalies if str(g.get("start")) == "1"), None)
        if not starter:
            starter = max(goalies, key=lambda g: _safe_ht_int(g.get("seconds")))
        fn = str(starter.get("first_name") or "").strip()
        ln = str(starter.get("last_name") or "").strip()
        gname = f"{fn[:1]}. {ln}".strip(". ") if fn else ln
        return {
            "starter_goalie_id": str(starter.get("player_id") or starter.get("person_id") or ""),
            "starter_goalie_name": gname,
            "starter_sa": _safe_ht_int(starter.get("shots_against")),
            "starter_ga": _safe_ht_int(starter.get("goals_against")),
            "starter_toi_sec": _safe_ht_int(starter.get("seconds")),
        }

    m_date = str(meta.get("date_played") or row.get("date_played") or "")[:10]
    iso_start = str(gsum.get("game_date_iso_8601") or row.get("GameDateISO8601") or "")
    start_utc = iso_start
    if iso_start:
        try:
            dt = datetime.fromisoformat(iso_start)
            start_utc = dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            pass

    game_status_l = str(row.get("game_status", "")).lower()
    is_official_ht = str(row.get("final")) == "1" and "unofficial" not in game_status_l

    return {
        "match_id": f"{client_code}_{gid}",
        "source_id": str(gid),
        "league": league_name,
        "country": "USA/Canada",
        "season": season_label,
        "game_type": game_type,
        "match_date": m_date,
        "start_time_utc": start_utc,
        "status": "FINAL" if is_official_ht else "UNOFFICIAL_FINAL",
        "outcome_type": outcome_type,
        "home": {
            "team": h_name,
            "team_code": h_code,
            "team_name": h_name,
            "final_goals": final_h,
            "reg_goals": reg_h,
            "p1_goals": p1_h,
            "p2_goals": p2_h,
            "p3_goals": p3_h,
            "ot_goals": ot_h,
            "sog": _safe_ht_int(tot_shots.get("home")),
            "pp_goals": _safe_ht_int(pp_goals.get("home")),
            "pp_opps": _safe_ht_int(pp_cnt.get("home")),
            **_ht_starter("home_team_lineup"),
        },
        "away": {
            "team": a_name,
            "team_code": a_code,
            "team_name": a_name,
            "final_goals": final_a,
            "reg_goals": reg_a,
            "p1_goals": p1_a,
            "p2_goals": p2_a,
            "p3_goals": p3_a,
            "ot_goals": ot_a,
            "sog": _safe_ht_int(tot_shots.get("visitor")),
            "pp_goals": _safe_ht_int(pp_goals.get("visitor")),
            "pp_opps": _safe_ht_int(pp_cnt.get("visitor")),
            **_ht_starter("visitor_team_lineup"),
        },
    }


def collect_hockeytech_league(
    league_name: str,
    cfg: dict[str, Any],
    existing_ids: set[str],
    days_ahead: int = 3,
    recent_only: bool = False,
    store_ref: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Sync completed & upcoming games for a HockeyTech league (AHL or PWHL)."""
    sess = make_session()
    code = cfg["client_code"]
    api_key = cfg["key"]

    r_seas = sess.get(f"{HT_BASE}?feed=modulekit&view=seasons&fmt=json&key={api_key}&client_code={code}", timeout=12)
    r_seas.raise_for_status()
    all_seasons = (r_seas.json().get("SiteKit") or {}).get("Seasons") or []
    # Filter regular + playoff seasons (exclude preseason / all-star exhibitions)
    valid_seasons = [
        s for s in all_seasons
        if "pre" not in str(s.get("season_name", "")).lower()
        and "all-star" not in str(s.get("season_name", "")).lower()
    ]
    reg_seasons = [s for s in valid_seasons if "regular" in str(s.get("season_name", "")).lower()]
    po_seasons = [s for s in valid_seasons if "playoff" in str(s.get("season_name", "")).lower()]
    selected = reg_seasons[: (1 if recent_only else cfg["max_seasons"])] + po_seasons[: (0 if recent_only else 1)]

    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    max_fut_utc = (datetime.now(timezone.utc) + timedelta(days=days_ahead)).strftime("%Y-%m-%d")

    to_fetch: list[tuple[str, str, dict[str, Any], dict[str, dict[str, str]]]] = []
    upcoming: list[dict[str, Any]] = []
    seen_sched_ids: set[str] = set()

    for s_obj in selected:
        sid = str(s_obj["season_id"])
        sname = str(s_obj["season_name"])
        gtype = "PO" if "playoff" in sname.lower() else "REG"

        rt = sess.get(
            f"{HT_BASE}?feed=modulekit&view=teamsbyseason&season_id={sid}&fmt=json&key={api_key}&client_code={code}",
            timeout=12,
        )
        team_map: dict[str, dict[str, str]] = {}
        if rt.status_code == 200:
            for tm in ((rt.json().get("SiteKit") or {}).get("Teamsbyseason") or []):
                tid = str(tm.get("id") or "")
                if tid:
                    team_map[tid] = {"name": tm.get("name", ""), "code": tm.get("code", "")}

        rs = sess.get(
            f"{HT_BASE}?feed=modulekit&view=schedule&season_id={sid}&fmt=json&key={api_key}&client_code={code}",
            timeout=15,
        )
        if rs.status_code != 200:
            continue
        sched = (rs.json().get("SiteKit") or {}).get("Schedule") or []
        for row in sched:
            gid = str(row.get("game_id") or row.get("id") or "")
            if not gid or gid in seen_sched_ids:
                continue
            seen_sched_ids.add(gid)
            mid = f"{code}_{gid}"
            game_status_l = str(row.get("game_status", "")).lower()
            is_official_final = str(row.get("final")) == "1"
            is_unofficial_final = (str(row.get("status")) in ("3", "4")) and ("final" in game_status_l)
            if is_official_final or is_unofficial_final:
                if mid not in existing_ids:
                    to_fetch.append((sname, gtype, row, team_map))
            else:
                m_date = str(row.get("date_played") or "")[:10]
                if not m_date or m_date < today_utc or m_date > max_fut_utc:
                    continue
                if str(row.get("status")) in ("2", "3", "4"):  # live/postponed/final check
                    continue
                hid = str(row.get("home_team") or "")
                aid = str(row.get("visiting_team") or "")
                h_name = row.get("home_team_name") or (team_map.get(hid) or {}).get("name") or hid
                a_name = row.get("visiting_team_name") or (team_map.get(aid) or {}).get("name") or aid
                iso_start = str(row.get("GameDateISO8601") or "")
                start_utc = iso_start
                if iso_start:
                    try:
                        start_utc = datetime.fromisoformat(iso_start).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    except Exception:
                        pass
                upcoming.append({
                    "match_id": mid,
                    "league": league_name,
                    "country": cfg["country"],
                    "game_type": gtype,
                    "match_date": m_date,
                    "start_time_utc": start_utc,
                    "status": "FUT",
                    "home_team": h_name,
                    "home_name": h_name,
                    "away_team": a_name,
                    "away_name": a_name,
                })

    new_records: list[dict[str, Any]] = []
    if to_fetch:
        print(f"  {league_name}: fetching {len(to_fetch)} newly completed boxscores...", flush=True)
        with ThreadPoolExecutor(max_workers=16) as pool:
            futs = [
                pool.submit(_fetch_ht_game_detail, sess, league_name, code, api_key, sn, gt, rw, tm)
                for sn, gt, rw, tm in to_fetch
            ]
            done_ht = 0
            for fut in as_completed(futs):
                rec = fut.result()
                if rec:
                    new_records.append(rec)
                done_ht += 1
                if done_ht % 400 == 0:
                    print(f"    ...{league_name} cached {done_ht}/{len(to_fetch)}", flush=True)
                    if store_ref is not None and new_records:
                        save_matches_store(store_ref + new_records)

    upcoming.sort(key=lambda u: (u["start_time_utc"], u["match_id"]))
    return new_records, upcoming


# ---------------------------------------------------------------------------
# 3B. European Leagues Collectors (Official Liiga API v2 + Flashscore Feeds)
# ---------------------------------------------------------------------------

def _hockey_season_code(match_date: str) -> str:
    try:
        y = int(match_date[:4])
        m = int(match_date[5:7])
        return f"{y}{y + 1}" if m >= 7 else f"{y - 1}{y}"
    except Exception:
        return "20262027"


def _clean_liiga_team_name(name: str) -> str:
    s = str(name or "").strip()
    if s == "K-Espoo":
        return "Kiekko-Espoo"
    return s


def collect_liiga(
    existing_ids: set[str],
    days_ahead: int = 3,
    recent_only: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Sync Finland Liiga completed & upcoming games with native Wisehockey xG & PP/PK."""
    sess = make_session()
    seasons = (2027,) if recent_only else (2025, 2026, 2027)
    tournaments = ("runkosarja", "playoffs")
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    max_fut_utc = (datetime.now(timezone.utc) + timedelta(days=days_ahead)).strftime("%Y-%m-%d")

    new_records: list[dict[str, Any]] = []
    upcoming: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for syr in seasons:
        season_label = f"{syr - 1}{syr}"
        for tourn in tournaments:
            try:
                r = sess.get(f"{LIIGA_API_BASE}?tournament={tourn}&season={syr}", timeout=15)
                if r.status_code != 200:
                    continue
                games = r.json()
                if not isinstance(games, list):
                    continue
            except Exception as exc:
                print(f"  [!] Liiga s={syr} t={tourn} warning: {exc}")
                continue

            gtype = "PO" if tourn == "playoffs" else "REG"
            for g in games:
                gid = g.get("id")
                if not gid:
                    continue
                mid = f"liiga_{syr}_{gid}"
                if mid in seen_ids:
                    continue

                ht = g.get("homeTeam") or {}
                at = g.get("awayTeam") or {}
                if ht.get("teamPlaceholder") or at.get("teamPlaceholder"):
                    continue
                h_name = _clean_liiga_team_name(ht.get("teamName") or "")
                a_name = _clean_liiga_team_name(at.get("teamName") or "")
                if not h_name or not a_name:
                    continue

                start_raw = str(g.get("start") or "")
                m_date = start_raw[:10]
                if not m_date:
                    continue
                seen_ids.add(mid)

                if g.get("ended"):
                    if mid in existing_ids:
                        continue
                    pers = g.get("periods") or []
                    p_h = {1: 0, 2: 0, 3: 0, "OT": 0}
                    p_a = {1: 0, 2: 0, 3: 0, "OT": 0}
                    for pr in pers:
                        cat = pr.get("category")
                        idx = pr.get("index")
                        hg = int(pr.get("homeTeamGoals") or 0)
                        ag = int(pr.get("awayTeamGoals") or 0)
                        if cat == "NORMAL" and idx in (1, 2, 3):
                            p_h[idx] = hg
                            p_a[idx] = ag
                        elif cat == "OVERTIME":
                            p_h["OT"] += hg
                            p_a["OT"] += ag

                    reg_h = p_h[1] + p_h[2] + p_h[3]
                    reg_a = p_a[1] + p_a[2] + p_a[3]
                    final_h = int(ht.get("goals") if ht.get("goals") is not None else reg_h)
                    final_a = int(at.get("goals") if at.get("goals") is not None else reg_a)
                    ft = str(g.get("finishedType") or "")
                    if "WINNING_SHOT" in ft:
                        outcome_type = "SO"
                    elif "EXTENDED" in ft or final_h != reg_h or final_a != reg_a:
                        outcome_type = "OT"
                    else:
                        outcome_type = "REG"

                    h_side: dict[str, Any] = {
                        "team": h_name,
                        "team_name": h_name,
                        "final_goals": final_h,
                        "reg_goals": reg_h,
                        "p1_goals": p_h[1],
                        "p2_goals": p_h[2],
                        "p3_goals": p_h[3],
                        "ot_goals": p_h["OT"],
                        "sog": 0,
                        "pp_goals": int(ht.get("powerplayGoals") or 0),
                        "pp_opps": int(ht.get("powerplayInstances") or 0),
                    }
                    a_side: dict[str, Any] = {
                        "team": a_name,
                        "team_name": a_name,
                        "final_goals": final_a,
                        "reg_goals": reg_a,
                        "p1_goals": p_a[1],
                        "p2_goals": p_a[2],
                        "p3_goals": p_a[3],
                        "ot_goals": p_a["OT"],
                        "sog": 0,
                        "pp_goals": int(at.get("powerplayGoals") or 0),
                        "pp_opps": int(at.get("powerplayInstances") or 0),
                    }
                    if ht.get("expectedGoals") is not None:
                        h_side["xg"] = float(ht["expectedGoals"])
                    if at.get("expectedGoals") is not None:
                        a_side["xg"] = float(at["expectedGoals"])

                    new_records.append({
                        "match_id": mid,
                        "source_id": str(gid),
                        "league": "LIIGA",
                        "country": "Finland",
                        "season": season_label,
                        "game_type": gtype,
                        "match_date": m_date,
                        "start_time_utc": start_raw,
                        "status": "FINAL",
                        "outcome_type": outcome_type,
                        "home": h_side,
                        "away": a_side,
                    })
                elif not g.get("started") and syr == 2027:
                    if today_utc <= m_date <= max_fut_utc:
                        upcoming.append({
                            "match_id": mid,
                            "league": "LIIGA",
                            "country": "Finland",
                            "game_type": gtype,
                            "match_date": m_date,
                            "start_time_utc": start_raw,
                            "status": "FUT",
                            "home_team": h_name,
                            "home_name": h_name,
                            "away_team": a_name,
                            "away_name": a_name,
                        })

    upcoming.sort(key=lambda u: (u["start_time_utc"], u["match_id"]))
    return new_records, upcoming


def _fs_int(body: str, key: str, default: int | None = None) -> int | None:
    m = re.search(rf"¬{key}÷(-?\d+)", body)
    return int(m.group(1)) if m else default


def _fs_str(body: str, key: str, default: str = "") -> str:
    m = re.search(rf"(?:^|¬){key}÷([^¬]+)", body)
    return m.group(1).strip() if m else default


def _parse_flashscore_chunks(
    results_chunks: list[str],
    fixtures_chunks: list[str],
    league_name: str,
    country: str,
    existing_ids: set[str],
    days_ahead: int = 3,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse Flashscore delimited SA/AA feed chunks into canonical finalized matches & upcoming fixtures."""
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    max_fut_utc = (datetime.now(timezone.utc) + timedelta(days=days_ahead)).strftime("%Y-%m-%d")
    now_ts = datetime.now(timezone.utc).timestamp()

    new_records: list[dict[str, Any]] = []
    upcoming: list[dict[str, Any]] = []
    seen_fin: set[str] = set()
    seen_fut: set[str] = set()

    skip_round_kw = ("pre-season", "friendly", "all-star")
    po_round_kw = ("play off", "playoff", "quarter", "semi", "final", "relegation", "play out")

    for raw in results_chunks:
        for block in re.split(r"~(?=AA÷)", raw):
            if "AA÷" not in block:
                continue
            fs_id = _fs_str(block, "AA")
            ts = _fs_int(block, "AD")
            h_name = _fs_str(block, "AE")
            a_name = _fs_str(block, "AF")
            ac = _fs_str(block, "AC")
            ab = _fs_str(block, "AB")
            er = _fs_str(block, "ER").lower()
            if not (fs_id and ts and h_name and a_name):
                continue
            if any(k in er for k in skip_round_kw):
                continue
            if ab != "3" or ac not in ("3", "10", "11"):
                continue

            final_h = _fs_int(block, "AG")
            final_a = _fs_int(block, "AH")
            if final_h is None or final_a is None:
                continue

            mid = f"fs_{league_name.lower()}_{fs_id}"
            if mid in existing_ids or mid in seen_fin:
                continue

            dt = datetime.fromtimestamp(ts, timezone.utc)
            m_date = dt.strftime("%Y-%m-%d")
            start_utc = dt.strftime("%Y-%m-%dT%H:%M:%SZ")

            p1_h = _fs_int(block, "BA", 0) or 0
            p1_a = _fs_int(block, "BB", 0) or 0
            p2_h = _fs_int(block, "BC", 0) or 0
            p2_a = _fs_int(block, "BD", 0) or 0
            p3_h = _fs_int(block, "BE", 0) or 0
            p3_a = _fs_int(block, "BF", 0) or 0
            ot_h = _fs_int(block, "BG", 0) or 0
            ot_a = _fs_int(block, "BH", 0) or 0

            outcome_type = "SO" if ac == "11" else ("OT" if ac == "10" else "REG")
            if outcome_type == "REG":
                reg_h = _fs_int(block, "AT", final_h)
                reg_a = _fs_int(block, "AU", final_a)
            else:
                reg_h = _fs_int(block, "AT")
                reg_a = _fs_int(block, "AU")
                if reg_h is None or reg_a is None:
                    reg_h = p1_h + p2_h + p3_h
                    reg_a = p1_a + p2_a + p3_a

            seen_fin.add(mid)
            gtype = "PO" if any(k in er for k in po_round_kw) else "REG"
            new_records.append({
                "match_id": mid,
                "source_id": fs_id,
                "league": league_name,
                "country": country,
                "season": _hockey_season_code(m_date),
                "game_type": gtype,
                "match_date": m_date,
                "start_time_utc": start_utc,
                "status": "FINAL",
                "outcome_type": outcome_type,
                "home": {
                    "team": h_name,
                    "team_name": h_name,
                    "final_goals": int(final_h),
                    "reg_goals": int(reg_h if reg_h is not None else final_h),
                    "p1_goals": int(p1_h),
                    "p2_goals": int(p2_h),
                    "p3_goals": int(p3_h),
                    "ot_goals": int(ot_h),
                    "sog": 0,
                    "pp_goals": 0,
                    "pp_opps": 0,
                },
                "away": {
                    "team": a_name,
                    "team_name": a_name,
                    "final_goals": int(final_a),
                    "reg_goals": int(reg_a if reg_a is not None else final_a),
                    "p1_goals": int(p1_a),
                    "p2_goals": int(p2_a),
                    "p3_goals": int(p3_a),
                    "ot_goals": int(ot_a),
                    "sog": 0,
                    "pp_goals": 0,
                    "pp_opps": 0,
                },
            })

    for raw in fixtures_chunks:
        for block in re.split(r"~(?=AA÷)", raw):
            if "AA÷" not in block:
                continue
            fs_id = _fs_str(block, "AA")
            ts = _fs_int(block, "AD")
            h_name = _fs_str(block, "AE")
            a_name = _fs_str(block, "AF")
            ab = _fs_str(block, "AB")
            ac = _fs_str(block, "AC")
            er = _fs_str(block, "ER").lower()
            if not (fs_id and ts and h_name and a_name):
                continue
            if any(k in er for k in skip_round_kw):
                continue
            if ab != "1" or ac != "1":
                continue
            if ts < now_ts - 3600:
                continue
            dt = datetime.fromtimestamp(ts, timezone.utc)
            m_date = dt.strftime("%Y-%m-%d")
            if m_date < today_utc or m_date > max_fut_utc:
                continue
            mid = f"fs_{league_name.lower()}_{fs_id}"
            if mid in seen_fut:
                continue
            seen_fut.add(mid)
            gtype = "PO" if any(k in er for k in po_round_kw) else "REG"
            upcoming.append({
                "match_id": mid,
                "source_id": fs_id,
                "league": league_name,
                "country": country,
                "game_type": gtype,
                "match_date": m_date,
                "start_time_utc": dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "status": "FUT",
                "home_team": h_name,
                "home_name": h_name,
                "away_team": a_name,
                "away_name": a_name,
                "home_pid": _fs_str(block, "JA"),
                "away_pid": _fs_str(block, "JB"),
            })

    upcoming.sort(key=lambda u: (u["start_time_utc"], u["match_id"]))
    return new_records, upcoming


def _extract_initial_fs_feeds(html: str) -> tuple[list[str], list[str]]:
    res_m = re.search(r"cjs\.initialFeeds\['results'\].*?data:\s*`([^`]+)`", html, re.S)
    fix_m = re.search(r"cjs\.initialFeeds\['fixtures'\].*?data:\s*`([^`]+)`", html, re.S)
    return ([res_m.group(1)] if res_m else []), ([fix_m.group(1)] if fix_m else [])


def collect_flashscore_http(
    league_name: str,
    cfg: dict[str, Any],
    existing_ids: set[str],
    days_ahead: int = 3,
    recent_only: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Fast browser-free HTTP sync of recent Flashscore results & upcoming fixtures."""
    sess = make_session()
    sess.headers["User-Agent"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    res_chunks: list[str] = []
    fix_chunks: list[str] = []

    urls = [f"{FLASHSCORE_BASE}{cfg['path']}results/"]
    if not recent_only:
        base_dir = cfg["path"].rsplit("/", 2)[0]
        for arch in cfg.get("archive_slugs", ()):
            urls.append(f"{FLASHSCORE_BASE}{base_dir}/{arch}/results/")

    for idx, url in enumerate(urls):
        try:
            r = sess.get(url, timeout=12)
            if r.status_code != 200:
                continue
            rc, fc = _extract_initial_fs_feeds(r.text)
            res_chunks.extend(rc)
            if idx == 0:
                fix_chunks.extend(fc)
        except Exception as exc:
            print(f"  [!] Flashscore {league_name} HTTP warning ({url}): {exc}")

    try:
        rf = sess.get(f"{FLASHSCORE_BASE}{cfg['path']}fixtures/", timeout=12)
        if rf.status_code == 200:
            _, fc_full = _extract_initial_fs_feeds(rf.text)
            fix_chunks.extend(fc_full)
    except Exception:
        pass

    return _parse_flashscore_chunks(res_chunks, fix_chunks, league_name, cfg["country"], existing_ids, days_ahead=days_ahead)


def backfill_flashscore_playwright(
    existing_ids: set[str],
    max_clicks_per_page: int = 12,
    leagues: list[str] | None = None,
) -> list[dict[str, Any]]:
    """
    One-time local full-season Flashscore backfill using Playwright Show-More pagination.
    Captures the raw AA/AD feed XHRs cleanly so exact reg/final/period scores are preserved.
    """
    from playwright.sync_api import sync_playwright

    target_lgs = leagues or list(EURO_FLASHSCORE_LEAGUES.keys())
    all_new: list[dict[str, Any]] = []
    seen_ids = set(existing_ids)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        )
        page = context.new_page()

        for lg_name in target_lgs:
            cfg = ALL_FLASHSCORE_LEAGUES[lg_name]
            base_dir = cfg["path"].rsplit("/", 2)[0]
            page_urls = [f"{FLASHSCORE_BASE}{cfg['path']}results/"] + [
                f"{FLASHSCORE_BASE}{base_dir}/{arch}/results/" for arch in cfg.get("archive_slugs", ())
            ]
            res_chunks: list[str] = []
            fix_chunks: list[str] = []
            xhr_chunks: list[str] = []

            def _on_resp(resp):
                try:
                    if resp.status == 200 and ("flashscore" in resp.url or "x/feed" in resp.url):
                        ctype = (resp.headers or {}).get("content-type", "")
                        if "text" in ctype or "octet" in ctype or "plain" in ctype or "json" in ctype or not ctype:
                            txt = resp.text()
                            if "AA÷" in txt and "¬AD÷" in txt:
                                xhr_chunks.append(txt)
                except Exception:
                    pass

            page.on("response", _on_resp)
            for purl in page_urls:
                try:
                    page.goto(purl, wait_until="domcontentloaded", timeout=25000)
                    page.wait_for_timeout(1200)
                    html = page.content()
                    if "datadome" in html.lower() or "captcha" in page.title().lower():
                        print(f"  [!] {lg_name}: anti-bot gate encountered on {purl}; skipping browser pagination.")
                        break
                    rc, fc = _extract_initial_fs_feeds(html)
                    res_chunks.extend(rc)
                    fix_chunks.extend(fc)
                    try:
                        cb = page.locator("button#onetrust-accept-btn-handler")
                        if cb.count() > 0 and cb.is_visible(timeout=800):
                            cb.click()
                    except Exception:
                        pass
                    for _ in range(max_clicks_per_page):
                        btn = page.locator('a.event__more, [data-testid="wcl-buttonLink"]:has-text("Show more")').first
                        if btn.count() > 0 and btn.is_visible(timeout=1800):
                            btn.scroll_into_view_if_needed()
                            btn.click()
                            page.wait_for_timeout(900)
                        else:
                            break
                except Exception as exc:
                    print(f"  [!] Playwright backfill warning on {lg_name} ({purl}): {exc}")

            page.remove_listener("response", _on_resp)
            recs, _ = _parse_flashscore_chunks(res_chunks + xhr_chunks, [], lg_name, cfg["country"], seen_ids)
            all_new.extend(recs)
            seen_ids.update(r["match_id"] for r in recs)
            print(f"  Backfilled {lg_name}: +{len(recs)} matches (total new={len(all_new)})", flush=True)

        context.close()
        browser.close()

    return all_new


# ---------------------------------------------------------------------------
# 4. Sportsbook Odds Collector (Credit-Conserving TheOddsAPI Client)
# ---------------------------------------------------------------------------

def _extract_book_consensus(event: dict[str, Any]) -> dict[str, Any]:
    books = event.get("bookmakers") or []
    home_team = event.get("home_team", "")
    away_team = event.get("away_team", "")

    def _prio(b: dict[str, Any]) -> int:
        k = b.get("key", "")
        return PREFERRED_BOOKS.index(k) if k in PREFERRED_BOOKS else 999

    books_sorted = sorted(books, key=_prio)
    h2h_2way: list[tuple[str, float, float]] = []
    h2h_3way: list[tuple[str, float, float, float]] = []
    spreads_by_pts: dict[float, list[tuple[float, float]]] = {}
    totals_by_pts: dict[float, list[tuple[float, float]]] = {}

    for b in books_sorted:
        bkey = b.get("key", "")
        for m in b.get("markets", []):
            mk = m.get("key")
            outs = m.get("outcomes") or []
            if mk == "h2h":
                oh = next((o.get("price") for o in outs if o.get("name") == home_team), None)
                oa = next((o.get("price") for o in outs if o.get("name") == away_team), None)
                od = next((o.get("price") for o in outs if str(o.get("name", "")).lower() in ("draw", "tie")), None)
                if len(outs) == 2 and oh and oa:
                    h2h_2way.append((bkey, float(oh), float(oa)))
                elif len(outs) == 3 and oh and oa and od:
                    h2h_3way.append((bkey, float(oh), float(od), float(oa)))
            elif mk == "spreads":
                ho = next((o for o in outs if o.get("name") == home_team and o.get("point") is not None), None)
                ao = next((o for o in outs if o.get("name") == away_team and o.get("point") is not None), None)
                if ho and ao:
                    pt = float(ho["point"])
                    spreads_by_pts.setdefault(pt, []).append((float(ho["price"]), float(ao["price"])))
            elif mk == "totals":
                oo = next((o for o in outs if o.get("name") == "Over" and o.get("point") is not None), None)
                ou = next((o for o in outs if o.get("name") == "Under" and o.get("point") is not None), None)
                if oo and ou:
                    pt = float(oo["point"])
                    totals_by_pts.setdefault(pt, []).append((float(oo["price"]), float(ou["price"])))

    res: dict[str, Any] = {
        "bookmaker": h2h_2way[0][0] if h2h_2way else (h2h_3way[0][0] if h2h_3way else None),
        "ml_home_odd": None,
        "ml_away_odd": None,
        "ml_bookmaker": None,
        "reg_home_odd": None,
        "reg_draw_odd": None,
        "reg_away_odd": None,
        "reg_bookmaker": None,
        "total_line": None,
        "total_over_odd": None,
        "total_under_odd": None,
        "puckline_home": None,
        "puckline_home_odd": None,
        "puckline_away_odd": None,
    }

    if h2h_2way:
        pin = next((x for x in h2h_2way if x[0] == "pinnacle"), None)
        res["ml_bookmaker"] = pin[0] if pin else h2h_2way[0][0]
        res["ml_home_odd"] = round(pin[1] if pin else statistics.median(x[1] for x in h2h_2way), 3)
        res["ml_away_odd"] = round(pin[2] if pin else statistics.median(x[2] for x in h2h_2way), 3)

    if h2h_3way:
        res["reg_bookmaker"] = h2h_3way[0][0]
        res["reg_home_odd"] = round(statistics.median(x[1] for x in h2h_3way), 3)
        res["reg_draw_odd"] = round(statistics.median(x[2] for x in h2h_3way), 3)
        res["reg_away_odd"] = round(statistics.median(x[3] for x in h2h_3way), 3)

    if totals_by_pts:
        # Pick line closest to even odds across books
        best_tot_pt = min(
            totals_by_pts.keys(),
            key=lambda pt: (
                -len(totals_by_pts[pt]),
                abs(statistics.median(x[0] for x in totals_by_pts[pt]) - statistics.median(x[1] for x in totals_by_pts[pt])),
            ),
        )
        pairs = totals_by_pts[best_tot_pt]
        res["total_line"] = best_tot_pt
        res["total_over_odd"] = round(statistics.median(p[0] for p in pairs), 3)
        res["total_under_odd"] = round(statistics.median(p[1] for p in pairs), 3)

    if spreads_by_pts:
        # Prefer -1.5 / +1.5 standard puckline if offered
        pref_pt = -1.5 if -1.5 in spreads_by_pts else (1.5 if 1.5 in spreads_by_pts else min(spreads_by_pts.keys(), key=abs))
        pairs = spreads_by_pts[pref_pt]
        res["puckline_home"] = pref_pt
        res["puckline_home_odd"] = round(statistics.median(p[0] for p in pairs), 3)
        res["puckline_away_odd"] = round(statistics.median(p[1] for p in pairs), 3)

    return res


def _build_odds_index(events: list[dict[str, Any]]) -> dict[Any, list[dict[str, Any]]]:
    idx: dict[Any, list[dict[str, Any]]] = {}
    for item in events:
        if item.get("match_id"):
            idx.setdefault(str(item["match_id"]), []).append(item["odds"])
        key = (item["league"], item["norm_home"], item["norm_away"])
        idx.setdefault(key, []).append(item["odds"])
    return idx


def _format_fs_hockey_odds(fs_ev: dict[str, Any], *, start_time_utc: str = "") -> dict[str, Any]:
    """Normalize Flashscore GraphQL hockey output into the canonical Hockey `market_odds` dict."""
    ml = fs_ev.get("consensus_h2h_odds") or []
    reg = fs_ev.get("reg_consensus_odds") or []
    tot_o = fs_ev.get("consensus_total_odds") or []
    sp_o = fs_ev.get("consensus_spread_odds") or []
    p1_o = fs_ev.get("p1_consensus_total_odds") or []
    return {
        "source": "flashscore_odds",
        "event_id": fs_ev.get("event_id"),
        "books_count": fs_ev.get("books_count"),
        "bookmaker": "flashscore",
        "commence_time": start_time_utc,
        "ml_home_odd": ml[0] if len(ml) >= 2 else None,
        "ml_away_odd": ml[1] if len(ml) >= 2 else None,
        "ml_bookmaker": "flashscore" if len(ml) >= 2 else None,
        "reg_home_odd": reg[0] if len(reg) >= 3 else None,
        "reg_draw_odd": reg[1] if len(reg) >= 3 else None,
        "reg_away_odd": reg[2] if len(reg) >= 3 else None,
        "reg_bookmaker": "flashscore" if len(reg) >= 3 else None,
        "total_line": fs_ev.get("total_line"),
        "total_over_odd": tot_o[0] if len(tot_o) >= 2 else None,
        "total_under_odd": tot_o[1] if len(tot_o) >= 2 else None,
        "puckline_home": fs_ev.get("spread_line"),
        "puckline_home_odd": sp_o[0] if len(sp_o) >= 2 else None,
        "puckline_away_odd": sp_o[1] if len(sp_o) >= 2 else None,
        "p1_total_line": fs_ev.get("p1_total_line"),
        "p1_over_odd": p1_o[0] if len(p1_o) >= 2 else None,
        "p1_under_odd": p1_o[1] if len(p1_o) >= 2 else None,
        "dc_consensus_odds": fs_ev.get("dc_consensus_odds"),
        "dnb_consensus_odds": fs_ev.get("dnb_consensus_odds"),
        "h2h_quotes": (fs_ev.get("h2h_quotes") or [])[:5],
        "reg_quotes": (fs_ev.get("reg_quotes") or [])[:5],
        "dc_quotes": (fs_ev.get("dc_quotes") or [])[:5],
        "total_quotes": (fs_ev.get("total_quotes") or [])[:5],
        "spread_quotes": (fs_ev.get("spread_quotes") or [])[:5],
        "p1_total_quotes": (fs_ev.get("p1_total_quotes") or [])[:5],
    }


def _enrich_na_liiga_flashscore_ids(upcoming_fixtures: list[dict[str, Any]]) -> None:
    """Attach `fs_event_id`, `home_pid`, `away_pid` onto NHL/AHL/PWHL/LIIGA fixtures via Flashscore feeds."""
    needed_lgs = {
        str(u.get("league"))
        for u in upcoming_fixtures
        if not (u.get("fs_event_id") or u.get("source_id")) and u.get("league") in NA_LIIGA_FS_PATHS
    }
    if not needed_lgs:
        return
    fs_idx = fetch_flashscore_upcoming_index({lg: NA_LIIGA_FS_PATHS[lg] for lg in sorted(needed_lgs)})
    by_pair: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for lg, rows in fs_idx.items():
        strip_w = lg == "PWHL"
        for row in rows:
            nh = normalize_team_name(row["home_team"], strip_women=strip_w)
            na = normalize_team_name(row["away_team"], strip_women=strip_w)
            by_pair.setdefault((lg, nh, na), []).append(row)

    for u in upcoming_fixtures:
        if u.get("fs_event_id") or u.get("source_id"):
            continue
        lg = str(u.get("league") or "")
        strip_w = lg == "PWHL"
        nh = normalize_team_name(u.get("home_name") or u.get("home_team") or "", strip_women=strip_w)
        na = normalize_team_name(u.get("away_name") or u.get("away_team") or "", strip_women=strip_w)
        cands = by_pair.get((lg, nh, na)) or []
        if not cands:
            continue
        target_ts = None
        if u.get("start_time_utc"):
            try:
                target_ts = datetime.fromisoformat(str(u["start_time_utc"]).replace("Z", "+00:00")).timestamp()
            except Exception:
                target_ts = None
        best_row = None
        for row in cands:
            if target_ts is not None:
                if abs(row["ts"] - target_ts) <= 24 * 3600:
                    best_row = row
                    break
            elif row["match_date"] == u.get("match_date"):
                best_row = row
                break
        if best_row:
            u["fs_event_id"] = best_row["source_id"]
            u["home_pid"] = best_row["home_pid"]
            u["away_pid"] = best_row["away_pid"]


def match_odds_to_fixture(
    odds_index: dict[Any, list[dict[str, Any]]],
    league: str,
    home_name: str,
    away_name: str,
    start_time_utc: str,
    match_date: str,
    match_id: str | None = None,
) -> dict[str, Any] | None:
    """Match live/cached odds by `match_id` first, then `(league, home, away)` within 18h."""
    if match_id and str(match_id) in odds_index:
        return odds_index[str(match_id)][0]
    cands = odds_index.get((league, normalize_team_name(home_name), normalize_team_name(away_name)))
    if not cands:
        return None
    target_ts = None
    if start_time_utc:
        try:
            target_ts = datetime.fromisoformat(start_time_utc.replace("Z", "+00:00")).timestamp()
        except Exception:
            target_ts = None

    for o in cands:
        ct = o.get("commence_time")
        if target_ts is not None and ct:
            try:
                ots = datetime.fromisoformat(str(ct).replace("Z", "+00:00")).timestamp()
                if abs(ots - target_ts) <= 18 * 3600:
                    return o
            except Exception:
                pass
        elif ct and match_date and str(ct)[:10] == match_date:
            return o
    return None


def fetch_upcoming_odds(
    refresh: bool = False,
    skip_odds: bool = False,
    max_age_hours: float = 2.0,
    upcoming_fixtures: list[dict[str, Any]] | None = None,
    days_ahead: int = 4,
) -> dict[Any, list[dict[str, Any]]]:
    """
    Fetch upcoming Ice Hockey odds across all NA & Euro leagues using Flashscore
    Odds Comparison GraphQL as PRIMARY (`0` credits), falling back to TheOddsAPI
    only for Tier A fixtures that lack Flashscore coverage.
    """
    load_dotenv(BASE_DIR / ".env")
    api_key = os.getenv("ODDS_API_KEY", "").strip()

    if not refresh and ODDS_CACHE_PATH.exists():
        age_hr = (time.time() - ODDS_CACHE_PATH.stat().st_mtime) / 3600.0
        if skip_odds or age_hr <= max_age_hours:
            cached = json.loads(ODDS_CACHE_PATH.read_text(encoding="utf-8"))
            if cached.get("events"):
                return _build_odds_index(cached.get("events", []))

    if skip_odds:
        return {}

    cached_events: list[dict[str, Any]] = []
    covered_mids: set[str] = set()
    covered_pairs: set[tuple[str, str, str, str]] = set()

    if upcoming_fixtures:
        _enrich_na_liiga_flashscore_ids(upcoming_fixtures)
        fs_odds_map = fetch_flashscore_odds_batch(
            upcoming_fixtures,
            sport="hockey",
            max_days_out=max(4, days_ahead),
            max_workers=10,
        )
        u_by_mid = {str(u["match_id"]): u for u in upcoming_fixtures}
        for mid, fs_ev in fs_odds_map.items():
            u = u_by_mid.get(mid)
            if not u:
                continue
            lg = str(u.get("league") or "")
            strip_w = lg == "PWHL"
            hn = u.get("home_name") or u.get("home_team") or ""
            an = u.get("away_name") or u.get("away_team") or ""
            nh = normalize_team_name(hn, strip_women=strip_w)
            na = normalize_team_name(an, strip_women=strip_w)
            formatted = _format_fs_hockey_odds(fs_ev, start_time_utc=str(u.get("start_time_utc") or ""))
            cached_events.append({
                "match_id": mid,
                "league": lg,
                "norm_home": nh,
                "norm_away": na,
                "home_team": hn,
                "away_team": an,
                "odds": formatted,
            })
            covered_mids.add(mid)
            covered_pairs.add((lg, nh, na, str(u.get("match_date") or "")))
        print(f"  Flashscore Hockey Odds: {len(fs_odds_map)}/{len(upcoming_fixtures)} upcoming fixtures matched")

    # Only query TheOddsAPI for Tier A leagues that still have unmatched upcoming fixtures
    lgs_missing = {
        str(u.get("league"))
        for u in (upcoming_fixtures or [])
        if str(u.get("match_id")) not in covered_mids
    }
    sess = make_session()
    if api_key and (not upcoming_fixtures or lgs_missing):
        for league_name, sport_key, markets in ODDS_SPORT_CONFIG:
            if upcoming_fixtures and league_name not in lgs_missing:
                continue
            try:
                r_ev = sess.get(f"{ODDS_API_BASE}/sports/{sport_key}/events", params={"apiKey": api_key}, timeout=10)
                if r_ev.status_code != 200 or not r_ev.json():
                    continue

                req_markets = markets
                ro = sess.get(
                    f"{ODDS_API_BASE}/sports/{sport_key}/odds",
                    params={
                        "apiKey": api_key,
                        "regions": "eu",
                        "markets": req_markets,
                        "oddsFormat": "decimal",
                    },
                    timeout=12,
                )
                if ro.status_code == 422 and "spreads" in req_markets:
                    ro = sess.get(
                        f"{ODDS_API_BASE}/sports/{sport_key}/odds",
                        params={
                            "apiKey": api_key,
                            "regions": "eu",
                            "markets": "h2h,totals",
                            "oddsFormat": "decimal",
                        },
                        timeout=12,
                    )
                if ro.status_code != 200:
                    print(f"  [!] OddsAPI {sport_key} HTTP {ro.status_code}")
                    continue
                rem = ro.headers.get("x-requests-remaining", "?")
                evs = ro.json() or []
                print(f"  OddsAPI fallback {league_name}: {len(evs)} events fetched (rem={rem})")
                for ev in evs:
                    nh = normalize_team_name(ev.get("home_team", ""))
                    na = normalize_team_name(ev.get("away_team", ""))
                    ct = str(ev.get("commence_time") or "")
                    if (league_name, nh, na, ct[:10]) in covered_pairs:
                        continue
                    parsed = _extract_book_consensus(ev)
                    parsed["source"] = "theoddsapi_fallback"
                    parsed["commence_time"] = ct
                    cached_events.append({
                        "league": league_name,
                        "norm_home": nh,
                        "norm_away": na,
                        "home_team": ev.get("home_team"),
                        "away_team": ev.get("away_team"),
                        "odds": parsed,
                    })
            except Exception as exc:
                print(f"  [!] OddsAPI {league_name} warning: {exc}")

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    ODDS_CACHE_PATH.write_text(
        json.dumps({"fetched_at_utc": datetime.now(timezone.utc).isoformat(), "events": cached_events}, indent=2),
        encoding="utf-8",
    )
    return _build_odds_index(cached_events)


def sync_all_leagues(
    daily_only: bool = False,
    days_ahead: int = 3,
    refresh_mp: bool = False,
    skip_odds: bool = False,
    refresh_odds: bool = False,
    include_euro: bool = True,
    backfill_euro: bool = False,
    backfill_ncaa: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[tuple[str, str, str], dict[str, Any]]]:
    """Incremental sync across NHL, AHL, PWHL, NCAA_MEN + Tier A/B Europe; returns (all_matches, upcoming_fixtures, odds_map)."""
    existing = load_matches_store()
    # Allow re-fetching temporary UNOFFICIAL_FINAL HockeyTech records until upgraded to official FINAL
    existing_ids = {m["match_id"] for m in existing if m.get("status") != "UNOFFICIAL_FINAL"}

    nhl_seasons = ["20262027"] if daily_only and any(m.get("league") == "NHL" for m in existing) else None
    new_nhl, up_nhl, _ = collect_nhl(
        existing_ids,
        seasons=nhl_seasons,
        days_ahead=days_ahead,
        refresh_mp=refresh_mp,
        store_ref=existing,
    )

    all_matches = existing + new_nhl
    existing_ids.update(m["match_id"] for m in new_nhl)

    up_all = list(up_nhl)
    for lg_name, cfg in HOCKEYTECH_LEAGUES.items():
        has_hist = any(m.get("league") == lg_name for m in existing)
        new_ht, up_ht = collect_hockeytech_league(
            lg_name,
            cfg,
            existing_ids,
            days_ahead=days_ahead,
            recent_only=(daily_only and has_hist),
            store_ref=all_matches,
        )
        all_matches.extend(new_ht)
        existing_ids.update(m["match_id"] for m in new_ht)
        up_all.extend(up_ht)

    if backfill_ncaa and not backfill_euro:
        pw_ncaa = backfill_flashscore_playwright(existing_ids, leagues=list(NA_FLASHSCORE_LEAGUES.keys()))
        all_matches.extend(pw_ncaa)
        existing_ids.update(m["match_id"] for m in pw_ncaa)

    for lgn, c in NA_FLASHSCORE_LEAGUES.items():
        has_lg = any(m.get("league") == lgn for m in all_matches)
        nr, up = collect_flashscore_http(lgn, c, existing_ids, days_ahead=days_ahead, recent_only=(daily_only and has_lg))
        for rec in nr:
            if rec["match_id"] not in existing_ids:
                all_matches.append(rec)
                existing_ids.add(rec["match_id"])
        up_all.extend(up)

    if include_euro:
        if backfill_euro:
            pw_new = backfill_flashscore_playwright(existing_ids, leagues=list(ALL_FLASHSCORE_LEAGUES.keys()))
            all_matches.extend(pw_new)
            existing_ids.update(m["match_id"] for m in pw_new)

        has_liiga = any(m.get("league") == "LIIGA" for m in all_matches)
        new_liiga, up_liiga = collect_liiga(
            existing_ids,
            days_ahead=days_ahead,
            recent_only=(daily_only and has_liiga),
        )
        all_matches.extend(new_liiga)
        existing_ids.update(m["match_id"] for m in new_liiga)
        up_all.extend(up_liiga)

        def _sync_fs(lg_cfg: tuple[str, dict[str, Any]]) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
            lgn, c = lg_cfg
            has_lg = any(m.get("league") == lgn for m in all_matches)
            nr, up = collect_flashscore_http(lgn, c, existing_ids, days_ahead=days_ahead, recent_only=(daily_only and has_lg))
            return lgn, nr, up

        with ThreadPoolExecutor(max_workers=6) as pool:
            for lgn, nr, up in pool.map(_sync_fs, EURO_FLASHSCORE_LEAGUES.items()):
                for rec in nr:
                    if rec["match_id"] not in existing_ids:
                        all_matches.append(rec)
                        existing_ids.add(rec["match_id"])
                up_all.extend(up)

    if new_nhl or len(all_matches) != len(existing):
        save_matches_store(all_matches)
    all_matches = load_matches_store()

    up_all.sort(key=lambda u: (u.get("start_time_utc", ""), u.get("league", ""), u.get("match_id", "")))
    odds_map = fetch_upcoming_odds(
        refresh=refresh_odds,
        skip_odds=skip_odds,
        upcoming_fixtures=up_all,
        days_ahead=days_ahead,
    )
    return all_matches, up_all, odds_map


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync NA & European Ice Hockey match archive & odds")
    parser.add_argument("--daily", action="store_true", help="Only query current season if history already exists")
    parser.add_argument("--days-ahead", type=int, default=3, help="Upcoming schedule window in days")
    parser.add_argument("--refresh-mp", action="store_true", help="Force re-download of MoneyPuck CSV")
    parser.add_argument("--skip-odds", action="store_true", help="Skip live OddsAPI call")
    parser.add_argument("--refresh-odds", action="store_true", help="Force fresh OddsAPI fetch")
    parser.add_argument("--no-euro", action="store_true", help="Skip European Tier A+B leagues")
    parser.add_argument("--backfill-euro", action="store_true", help="Run full-season Playwright Flashscore backfill for Euro leagues")
    parser.add_argument("--backfill-ncaa", action="store_true", help="Run full-season Playwright Flashscore backfill for NCAA Men")
    args = parser.parse_args()

    matches, upcoming, odds = sync_all_leagues(
        daily_only=args.daily,
        days_ahead=args.days_ahead,
        refresh_mp=args.refresh_mp,
        skip_odds=args.skip_odds,
        refresh_odds=args.refresh_odds,
        include_euro=not args.no_euro,
        backfill_euro=args.backfill_euro,
        backfill_ncaa=args.backfill_ncaa,
    )
    by_lg: dict[str, int] = {}
    for m in matches:
        by_lg[m["league"]] = by_lg.get(m["league"], 0) + 1
    print(f"Hockey Archive synced: {len(matches):,} completed games -> {by_lg}")
    print(f"Upcoming fixtures ({args.days_ahead}d): {len(upcoming)} | Odds matched keys: {len(odds)}")


if __name__ == "__main__":
    main()
