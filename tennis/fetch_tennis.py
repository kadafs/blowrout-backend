"""
tennis/fetch_tennis.py
======================
Multi-Season Data Collector & Live Fixture/Odds Client for ATP, WTA & Challengers.

Historical + Closing Odds Sources (0 paid API calls):
  1. `tennis-data.co.uk` (2021..2026+ ATP & WTA Excel workbooks):
     Exact set scores, surface, indoor/outdoor, round, rankings, AND real closing
     Pinnacle (`PSW/PSL`), Bet365 (`B365W/B365L`), and market avg/max odds.
  2. `stats.tennismylife.org/data/{year}.csv` (2021..2026 + `ongoing_tourneys.csv`):
     Full ATP serve & return boxscores (`ace, df, svpt, 1stIn, 1stWon, 2ndWon, SvGms,
     bpSaved, bpFaced, minutes`) + live ongoing tournament updates.
  3. Flashscore pure-HTTP tournament feeds (`atp-singles`, `wta-singles`,
     `challenger-men-singles`): captures daily completed results + upcoming fixtures.

Live Sportsbook Odds:
  - `TheOddsAPI` (automatically discovers any active `tennis_*` keys via `/v4/sports`)
  - Manual paste support via `scripts/inject_manual_odds.py --sport tennis`
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime, timedelta, timezone
import gzip
import io
import json
import os
from pathlib import Path
import re
import sys
import unicodedata
from typing import Any
import zlib

from dotenv import load_dotenv
import openpyxl
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.quant.flashscore import (
    FLASHSCORE_BASE,
    extract_initial_fs_feeds,
    fetch_flashscore_http,
    fetch_flashscore_odds_batch,
    fs_str,
    make_flashscore_session,
    parse_flashscore_chunks,
)

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data" / "tennis"
RAW_CACHE_DIR = DATA_DIR / "raw_cache"
JSONL_PATH = DATA_DIR / "tennis_matches.jsonl.gz"
ODDS_CACHE_PATH = DATA_DIR / "odds_cache.json"

TENNIS_DATA_YEARS = (2021, 2022, 2023, 2024, 2025, 2026, 2027)
TENNIS_DATA_PREFIX = "https://www.tennis-data.co.uk/hrjk-85HytOjkhth76j_ygh4jf7"
TML_BASE = "https://stats.tennismylife.org/data"
TML_YEARS = (2021, 2022, 2023, 2024, 2025, 2026, 2027)

# Active & seasonal Flashscore Tennis tournaments by surface & tour
FLASHSCORE_TOURNAMENTS: dict[str, dict[str, Any]] = {
    # January Australian Swing & Pre-AO
    "ATP_UNITED_CUP": {"tour": "ATP", "path": "/tennis/atp-singles/united-cup/", "surface": "Hard", "indoor": False, "series": "United Cup", "months": {12, 1}},
    "WTA_UNITED_CUP": {"tour": "WTA", "path": "/tennis/wta-singles/united-cup/", "surface": "Hard", "indoor": False, "series": "United Cup", "months": {12, 1}},
    "ATP_BRISBANE": {"tour": "ATP", "path": "/tennis/atp-singles/brisbane/", "surface": "Hard", "indoor": False, "series": "ATP250", "months": {12, 1}},
    "WTA_BRISBANE": {"tour": "WTA", "path": "/tennis/wta-singles/brisbane/", "surface": "Hard", "indoor": False, "series": "WTA500", "months": {12, 1}},
    "ATP_HONG_KONG": {"tour": "ATP", "path": "/tennis/atp-singles/hong-kong/", "surface": "Hard", "indoor": False, "series": "ATP250", "months": {12, 1}},
    "ATP_ADELAIDE": {"tour": "ATP", "path": "/tennis/atp-singles/adelaide/", "surface": "Hard", "indoor": False, "series": "ATP250", "months": {1}},
    "WTA_ADELAIDE": {"tour": "WTA", "path": "/tennis/wta-singles/adelaide/", "surface": "Hard", "indoor": False, "series": "WTA500", "months": {1}},
    "ATP_AUCKLAND": {"tour": "ATP", "path": "/tennis/atp-singles/auckland/", "surface": "Hard", "indoor": False, "series": "ATP250", "months": {1}},
    "WTA_AUCKLAND": {"tour": "WTA", "path": "/tennis/wta-singles/auckland/", "surface": "Hard", "indoor": False, "series": "WTA250", "months": {12, 1}},
    "WTA_HOBART": {"tour": "WTA", "path": "/tennis/wta-singles/hobart/", "surface": "Hard", "indoor": False, "series": "WTA250", "months": {1}},
    "ATP_AUSTRALIAN_OPEN": {"tour": "ATP", "path": "/tennis/atp-singles/australian-open/", "surface": "Hard", "indoor": False, "series": "Grand Slam", "best_of": 5, "months": {1}},
    "WTA_AUSTRALIAN_OPEN": {"tour": "WTA", "path": "/tennis/wta-singles/australian-open/", "surface": "Hard", "indoor": False, "series": "Grand Slam", "best_of": 3, "months": {1}},
    # January Challengers
    "CH_CANBERRA": {"tour": "CHALLENGER", "path": "/tennis/challenger-men-singles/canberra/", "surface": "Hard", "indoor": False, "series": "Challenger", "months": {1}},
    "CH_NOUMEA": {"tour": "CHALLENGER", "path": "/tennis/challenger-men-singles/noumea/", "surface": "Hard", "indoor": False, "series": "Challenger", "months": {1}},
    "CH_BENGALURU": {"tour": "CHALLENGER", "path": "/tennis/challenger-men-singles/bengaluru/", "surface": "Hard", "indoor": False, "series": "Challenger", "months": {1, 2}},
    "CH_NONTHABURI": {"tour": "CHALLENGER", "path": "/tennis/challenger-men-singles/nonthaburi/", "surface": "Hard", "indoor": False, "series": "Challenger", "months": {1}},
    # Feb-Nov Major ATP/WTA Tour Events
    "ATP_MONTPELLIER": {"tour": "ATP", "path": "/tennis/atp-singles/montpellier/", "surface": "Hard", "indoor": True, "series": "ATP250", "months": {1, 2}},
    "ATP_ROTTERDAM": {"tour": "ATP", "path": "/tennis/atp-singles/rotterdam/", "surface": "Hard", "indoor": True, "series": "ATP500", "months": {2}},
    "ATP_DALLAS": {"tour": "ATP", "path": "/tennis/atp-singles/dallas/", "surface": "Hard", "indoor": True, "series": "ATP500", "months": {2}},
    "ATP_BUENOS_AIRES": {"tour": "ATP", "path": "/tennis/atp-singles/buenos-aires/", "surface": "Clay", "indoor": False, "series": "ATP250", "months": {2}},
    "ATP_DOHA": {"tour": "ATP", "path": "/tennis/atp-singles/doha/", "surface": "Hard", "indoor": False, "series": "ATP500", "months": {2}},
    "WTA_DOHA": {"tour": "WTA", "path": "/tennis/wta-singles/doha/", "surface": "Hard", "indoor": False, "series": "WTA1000", "months": {2}},
    "ATP_DUBAI": {"tour": "ATP", "path": "/tennis/atp-singles/dubai/", "surface": "Hard", "indoor": False, "series": "ATP500", "months": {2, 3}},
    "WTA_DUBAI": {"tour": "WTA", "path": "/tennis/wta-singles/dubai/", "surface": "Hard", "indoor": False, "series": "WTA1000", "months": {2}},
    "ATP_INDIAN_WELLS": {"tour": "ATP", "path": "/tennis/atp-singles/indian-wells/", "surface": "Hard", "indoor": False, "series": "Masters 1000", "months": {3}},
    "WTA_INDIAN_WELLS": {"tour": "WTA", "path": "/tennis/wta-singles/indian-wells/", "surface": "Hard", "indoor": False, "series": "WTA1000", "months": {3}},
    "ATP_MIAMI": {"tour": "ATP", "path": "/tennis/atp-singles/miami/", "surface": "Hard", "indoor": False, "series": "Masters 1000", "months": {3}},
    "WTA_MIAMI": {"tour": "WTA", "path": "/tennis/wta-singles/miami/", "surface": "Hard", "indoor": False, "series": "WTA1000", "months": {3}},
    "ATP_MONTE_CARLO": {"tour": "ATP", "path": "/tennis/atp-singles/monte-carlo/", "surface": "Clay", "indoor": False, "series": "Masters 1000", "months": {4}},
    "ATP_MADRID": {"tour": "ATP", "path": "/tennis/atp-singles/madrid/", "surface": "Clay", "indoor": False, "series": "Masters 1000", "months": {4, 5}},
    "WTA_MADRID": {"tour": "WTA", "path": "/tennis/wta-singles/madrid/", "surface": "Clay", "indoor": False, "series": "WTA1000", "months": {4, 5}},
    "ATP_ROME": {"tour": "ATP", "path": "/tennis/atp-singles/rome/", "surface": "Clay", "indoor": False, "series": "Masters 1000", "months": {5}},
    "WTA_ROME": {"tour": "WTA", "path": "/tennis/wta-singles/rome/", "surface": "Clay", "indoor": False, "series": "WTA1000", "months": {5}},
    "ATP_FRENCH_OPEN": {"tour": "ATP", "path": "/tennis/atp-singles/french-open/", "surface": "Clay", "indoor": False, "series": "Grand Slam", "best_of": 5, "months": {5, 6}},
    "WTA_FRENCH_OPEN": {"tour": "WTA", "path": "/tennis/wta-singles/french-open/", "surface": "Clay", "indoor": False, "series": "Grand Slam", "best_of": 3, "months": {5, 6}},
    "ATP_WIMBLEDON": {"tour": "ATP", "path": "/tennis/atp-singles/wimbledon/", "surface": "Grass", "indoor": False, "series": "Grand Slam", "best_of": 5, "months": {6, 7}},
    "WTA_WIMBLEDON": {"tour": "WTA", "path": "/tennis/wta-singles/wimbledon/", "surface": "Grass", "indoor": False, "series": "Grand Slam", "best_of": 3, "months": {6, 7}},
    "ATP_US_OPEN": {"tour": "ATP", "path": "/tennis/atp-singles/us-open/", "surface": "Hard", "indoor": False, "series": "Grand Slam", "best_of": 5, "months": {8, 9}},
    "WTA_US_OPEN": {"tour": "WTA", "path": "/tennis/wta-singles/us-open/", "surface": "Hard", "indoor": False, "series": "Grand Slam", "best_of": 3, "months": {8, 9}},
}

# Known surname+initial collisions disambiguated before short-key projection
EXPLICIT_PLAYER_KEYS: dict[str, str] = {
    "karolina pliskova": "pliskova karolina",
    "pliskova ka": "pliskova karolina",
    "kristyna pliskova": "pliskova kristyna",
    "pliskova kr": "pliskova kristyna",
    "mikael ymer": "ymer mikael",
    "ymer m": "ymer mikael",
    "elias ymer": "ymer elias",
    "ymer e": "ymer elias",
    "alexander zverev": "zverev a",
    "mischa zverev": "zverev m",
    "felix auger aliassime": "auger aliassime f",
    "auger aliassime f": "auger aliassime f",
    "alex de minaur": "de minaur a",
    "de minaur a": "de minaur a",
    "alejandro davidovich fokina": "davidovich fokina a",
    "davidovich fokina a": "davidovich fokina a",
    "botic van de zandschulp": "van de zandschulp b",
    "van de zandschulp b": "van de zandschulp b",
    "jan lennard struff": "struff j",
    "struff j l": "struff j",
    "giovanni mpetshi perricard": "mpetshi perricard g",
    "mpetshi perricard g": "mpetshi perricard g",
    "roberto bautista agut": "bautista agut r",
    "bautista agut r": "bautista agut r",
    "pablo carreno busta": "carreno busta p",
    "carreno busta p": "carreno busta p",
    "juan manuel cerundolo": "cerundolo j m",
    "cerundolo j m": "cerundolo j m",
    "francisco cerundolo": "cerundolo f",
    "cerundolo f": "cerundolo f",
    "maria lourdes carle": "carle m",
    "xinyu wang": "wang xinyu",
    "wang xin": "wang xinyu",
    "xiyu wang": "wang xiyu",
    "wang xiy": "wang xiyu",
    "yafan wang": "wang y",
    "qiangiang wang": "wang q",
    "qiang wang": "wang q",
    "lin zhu": "zhu l",
    "qinwen zheng": "zheng q",
    "saisai zheng": "zheng s",
    "beatriz haddad maia": "haddad maia b",
    "haddad maia b": "haddad maia b",
    "anna karolina schmiedlova": "schmiedlova a k",
    "schmiedlova a k": "schmiedlova a k",
    "elena gabriela ruse": "ruse e g",
    "ruse e g": "ruse e g",
}

_SURNAME_PARTICLES = {"van", "von", "de", "del", "la", "le", "di", "da", "dos", "das"}


def _clean_ascii(text: str) -> str:
    s = unicodedata.normalize("NFKD", str(text or ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower().replace("-", " ").replace("'", "")
    s = re.sub(r"[^a-z0-9.\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def normalize_player_name(raw_name: str, full_name_hint: str | None = None) -> str:
    """
    Map both `'Musetti L.'` (tennis-data / Flashscore) and `'Lorenzo Musetti'` (TML)
    to a unified canonical key `'musetti l'` cleanly handling compound surnames & disambiguations.
    """
    cand = _clean_ascii(full_name_hint or raw_name)
    cand_nodot = cand.replace(".", " ").strip()
    cand_nodot = re.sub(r"\s+", " ", cand_nodot)
    if cand_nodot in EXPLICIT_PLAYER_KEYS:
        return EXPLICIT_PLAYER_KEYS[cand_nodot]

    raw_clean = _clean_ascii(raw_name)
    raw_nodot = re.sub(r"\s+", " ", raw_clean.replace(".", " ")).strip()
    if raw_nodot in EXPLICIT_PLAYER_KEYS:
        return EXPLICIT_PLAYER_KEYS[raw_nodot]

    # Case 1: Initial format ending with initial(s): e.g. "musetti l." or "bautista agut r."
    if "." in raw_clean or (len(raw_nodot.split()) >= 2 and len(raw_nodot.split()[-1]) == 1):
        toks = raw_nodot.split()
        # Collect trailing single-letter initials: take first initial for canonical key
        idx = len(toks)
        while idx > 1 and len(toks[idx - 1]) == 1:
            idx -= 1
        if 0 < idx < len(toks):
            surname = " ".join(toks[:idx])
            first_init = toks[idx][0]
            return f"{surname} {first_init}"

    # Case 2: Full name `"First [Middle] Last"` (or `"de minaur a"`): surname is last token (plus particle)
    src = cand_nodot if cand_nodot else raw_nodot
    toks = src.split()
    if len(toks) >= 2:
        first_init = toks[0][0]
        if len(toks) >= 3 and toks[-2] in _SURNAME_PARTICLES:
            surname = f"{toks[-2]} {toks[-1]}"
        else:
            surname = toks[-1]
        return f"{surname} {first_init}"
    return raw_nodot


def _norm_surface(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if "clay" in s:
        return "Clay"
    if "grass" in s:
        return "Grass"
    if "carpet" in s:
        return "Carpet"
    return "Hard"


def _parse_score_string(score_str: str) -> list[tuple[int, int]] | None:
    """Parse TML score string e.g. '6-7(2) 7-6(3) 7-5' into [(w1, l1), ...]; skip RET/W/O."""
    if not score_str:
        return None
    low = score_str.lower()
    if any(k in low for k in ("ret", "w/o", "walkover", "def", "abd", "canc")):
        return None
    out: list[tuple[int, int]] = []
    for tok in score_str.strip().split():
        m = re.match(r"^(\d+)-(\d+)(?:\(\d+\))?$", tok)
        if not m:
            return None
        w_g, l_g = int(m.group(1)), int(m.group(2))
        out.append((w_g, l_g))
    return out if len(out) >= 2 else None


def _safe_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return None


def _safe_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        f = float(val)
        return f if f > 0 else None
    except (TypeError, ValueError):
        return None


def _make_record(
    *,
    match_id: str,
    tour: str,
    match_date: str,
    start_time_utc: str,
    tournament: str,
    series: str,
    surface: str,
    indoor: bool,
    round_str: str,
    best_of: int,
    winner_key: str,
    winner_name: str,
    loser_key: str,
    loser_name: str,
    sets_wl: list[tuple[int, int]],
    w_rank: int | None = None,
    l_rank: int | None = None,
    w_pts: int | None = None,
    l_pts: int | None = None,
    w_odds: dict[str, float] | None = None,
    l_odds: dict[str, float] | None = None,
    w_box: dict[str, Any] | None = None,
    l_box: dict[str, Any] | None = None,
    minutes: int | None = None,
) -> dict[str, Any]:
    """
    Assign `(player_a, player_b)` deterministically via CRC32 parity on `match_id`
    to eliminate Winner-column leakage strictly at storage & evaluation time.
    """
    flip = (zlib.crc32(match_id.encode("utf-8")) & 1) == 1
    w_sets = sum(1 for wg, lg in sets_wl if wg > lg)
    l_sets = len(sets_wl) - w_sets
    w_games = sum(wg for wg, _ in sets_wl)
    l_games = sum(lg for _, lg in sets_wl)
    tiebreaks = sum(1 for wg, lg in sets_wl if max(wg, lg) == 7 and min(wg, lg) == 6)

    if not flip:
        winner_side = "A"
        pa_key, pa_name, pa_rank, pa_pts = winner_key, winner_name, w_rank, w_pts
        pb_key, pb_name, pb_rank, pb_pts = loser_key, loser_name, l_rank, l_pts
        pa_sets, pb_sets = w_sets, l_sets
        pa_games, pb_games = w_games, l_games
        pa_odds, pb_odds = w_odds or {}, l_odds or {}
        pa_box, pb_box = w_box, l_box
        sets_ab = [[wg, lg] for wg, lg in sets_wl]
    else:
        winner_side = "B"
        pa_key, pa_name, pa_rank, pa_pts = loser_key, loser_name, l_rank, l_pts
        pb_key, pb_name, pb_rank, pb_pts = winner_key, winner_name, w_rank, w_pts
        pa_sets, pb_sets = l_sets, w_sets
        pa_games, pb_games = l_games, w_games
        pa_odds, pb_odds = l_odds or {}, w_odds or {}
        pa_box, pb_box = l_box, w_box
        sets_ab = [[lg, wg] for wg, lg in sets_wl]

    s1_a, s1_b = sets_ab[0][0], sets_ab[0][1]
    return {
        "match_id": match_id,
        "tour": tour,
        "match_date": match_date,
        "start_time_utc": start_time_utc,
        "year": int(match_date[:4]),
        "tournament": tournament,
        "series": series,
        "surface": surface,
        "indoor": indoor,
        "round": round_str,
        "best_of": best_of,
        "winner_side": winner_side,
        "sets": sets_ab,
        "total_sets": len(sets_ab),
        "total_games": pa_games + pb_games,
        "game_diff": pa_games - pb_games,
        "tiebreaks": tiebreaks,
        "s1_winner": "A" if s1_a > s1_b else "B",
        "s1_total_games": s1_a + s1_b,
        "minutes": minutes,
        "home": {
            "player": pa_key,
            "player_name": pa_name,
            "rank": pa_rank,
            "rank_pts": pa_pts,
            "sets_won": pa_sets,
            "games_won": pa_games,
            "odds": pa_odds,
            "box": pa_box,
        },
        "away": {
            "player": pb_key,
            "player_name": pb_name,
            "rank": pb_rank,
            "rank_pts": pb_pts,
            "sets_won": pb_sets,
            "games_won": pb_games,
            "odds": pb_odds,
            "box": pb_box,
        },
    }


def _download_cached(sess: requests.Session, url: str, cache_name: str, refresh: bool = False) -> bytes | None:
    RAW_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cp = RAW_CACHE_DIR / cache_name
    if cp.exists() and not refresh:
        return cp.read_bytes()
    try:
        r = sess.get(url, timeout=25)
        if r.status_code == 200 and len(r.content) > 200:
            cp.write_bytes(r.content)
            return r.content
    except Exception:
        pass
    return cp.read_bytes() if cp.exists() else None


def _load_tml_year(sess: requests.Session, yr: int, refresh: bool = False) -> list[dict[str, Any]]:
    url = f"{TML_BASE}/{yr}.csv"
    raw = _download_cached(sess, url, f"tml_{yr}.csv", refresh=refresh or yr >= 2026)
    if not raw:
        return []
    rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8", errors="ignore"))))
    return rows


def _extract_tml_box(r: dict[str, Any], prefix: str, opp_prefix: str) -> dict[str, Any] | None:
    svpt = _safe_int(r.get(f"{prefix}_svpt"))
    if not svpt or svpt <= 10:
        return None
    f_in = _safe_int(r.get(f"{prefix}_1stIn")) or 0
    f_won = _safe_int(r.get(f"{prefix}_1stWon")) or 0
    s_won = _safe_int(r.get(f"{prefix}_2ndWon")) or 0
    ace = _safe_int(r.get(f"{prefix}_ace")) or 0
    df = _safe_int(r.get(f"{prefix}_df")) or 0
    sv_gms = _safe_int(r.get(f"{prefix}_SvGms")) or 0
    bp_sv = _safe_int(r.get(f"{prefix}_bpSaved")) or 0
    bp_fc = _safe_int(r.get(f"{prefix}_bpFaced")) or 0

    opp_svpt = _safe_int(r.get(f"{opp_prefix}_svpt")) or 0
    opp_1w = _safe_int(r.get(f"{opp_prefix}_1stWon")) or 0
    opp_2w = _safe_int(r.get(f"{opp_prefix}_2ndWon")) or 0
    ret_won = max(0, opp_svpt - (opp_1w + opp_2w)) if opp_svpt > 0 else None

    return {
        "svpt": svpt,
        "first_in": f_in,
        "first_won": f_won,
        "second_won": s_won,
        "ace": ace,
        "df": df,
        "sv_gms": sv_gms,
        "bp_saved": bp_sv,
        "bp_faced": bp_fc,
        "opp_svpt": opp_svpt if opp_svpt > 0 else None,
        "ret_pts_won": ret_won,
    }


def fetch_historical_archives(refresh_latest: bool = False) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """
    Build unified 2021..2027 ATP + WTA match archive combining:
      - `tennis-data.co.uk` workbooks (results, set games, surfaces, rankings, closing odds)
      - `TML-Database` CSVs (ATP serve/return boxscores + canonical full player names)
    Returns `(records, full_name_to_canonical_map)`.
    """
    sess = make_flashscore_session()
    name_map: dict[str, str] = {}

    # 1. Load & index TML ATP records by `(year_month_window, winner_key, loser_key)`
    tml_index: dict[tuple[str, str, str], dict[str, Any]] = {}
    tml_extra_rows: list[dict[str, Any]] = []

    def _index_tml_row(row: dict[str, Any]):
        td = str(row.get("tourney_date") or "").strip()
        if len(td) != 8:
            return
        mdate = f"{td[:4]}-{td[4:6]}-{td[6:8]}"
        sets_wl = _parse_score_string(str(row.get("score") or ""))
        if not sets_wl:
            return
        wn_full = str(row.get("winner_name") or "").strip()
        ln_full = str(row.get("loser_name") or "").strip()
        wk = normalize_player_name(wn_full)
        lk = normalize_player_name(ln_full)
        if not wk or not lk:
            return
        name_map[_clean_ascii(wn_full)] = wk
        name_map[_clean_ascii(ln_full)] = lk
        row["_mdate"] = mdate
        row["_wk"] = wk
        row["_lk"] = lk
        row["_sets_wl"] = sets_wl
        ym = mdate[:7]
        tml_index[(ym, wk, lk)] = row
        # Also index previous/next month boundary cleanly via year+week
        tml_extra_rows.append(row)

    for yr in TML_YEARS:
        for row in _load_tml_year(sess, yr, refresh=refresh_latest):
            _index_tml_row(row)

    raw_og = _download_cached(sess, f"{TML_BASE}/ongoing_tourneys.csv", "tml_ongoing.csv", refresh=True)
    if raw_og:
        for row in csv.DictReader(io.StringIO(raw_og.decode("utf-8", errors="ignore"))):
            _index_tml_row(row)

    # 2. Load `tennis-data.co.uk` ATP & WTA Excel workbooks (2021..2027)
    records: list[dict[str, Any]] = []
    matched_tml_ids: set[tuple[str, str, str]] = set()

    for yr in TENNIS_DATA_YEARS:
        for tour, sub in (("ATP", str(yr)), ("WTA", f"{yr}w")):
            url = f"{TENNIS_DATA_PREFIX}/{sub}/{yr}.xlsx"
            content = _download_cached(sess, url, f"td_{tour}_{yr}.xlsx", refresh=refresh_latest and yr >= 2026)
            if not content:
                continue
            wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
            ws = wb.active
            it = ws.iter_rows(values_only=True)
            hdr = list(next(it))
            col = {str(h): idx for idx, h in enumerate(hdr)}

            def _g(r, name):
                idx = col.get(name)
                return r[idx] if (idx is not None and idx < len(r)) else None

            for row_idx, r in enumerate(it):
                comment = str(_g(r, "Comment") or "Completed").strip()
                if comment.lower() != "completed":
                    continue
                dt_val = _g(r, "Date")
                if not dt_val:
                    continue
                if isinstance(dt_val, datetime):
                    mdate = dt_val.strftime("%Y-%m-%d")
                else:
                    mdate = str(dt_val)[:10]

                w_raw = str(_g(r, "Winner") or "").strip()
                l_raw = str(_g(r, "Loser") or "").strip()
                if not w_raw or not l_raw:
                    continue
                wk = normalize_player_name(w_raw)
                lk = normalize_player_name(l_raw)

                sets_wl: list[tuple[int, int]] = []
                for s_idx in range(1, 6):
                    wg = _safe_int(_g(r, f"W{s_idx}"))
                    lg = _safe_int(_g(r, f"L{s_idx}"))
                    if wg is not None and lg is not None:
                        sets_wl.append((wg, lg))
                if len(sets_wl) < 2:
                    continue

                surf = _norm_surface(_g(r, "Surface"))
                court = str(_g(r, "Court") or "Outdoor").strip().lower()
                indoor = (court == "indoor")
                bo = _safe_int(_g(r, "Best of")) or (5 if str(_g(r, "Series") or "") == "Grand Slam" and tour == "ATP" else 3)
                series = str(_g(r, "Series") or _g(r, "Tier") or tour)
                tname = str(_g(r, "Tournament") or "")
                rnd = str(_g(r, "Round") or "")
                wrank = _safe_int(_g(r, "WRank"))
                lrank = _safe_int(_g(r, "LRank"))
                wpts = _safe_int(_g(r, "WPts"))
                lpts = _safe_int(_g(r, "LPts"))

                w_odds = {}
                l_odds = {}
                for k_name, w_col, l_col in (("ps", "PSW", "PSL"), ("b365", "B365W", "B365L"), ("avg", "AvgW", "AvgL"), ("max", "MaxW", "MaxL")):
                    wo = _safe_float(_g(r, w_col))
                    lo = _safe_float(_g(r, l_col))
                    if wo and lo:
                        w_odds[k_name] = round(wo, 3)
                        l_odds[k_name] = round(lo, 3)

                # Attach TML boxscores & full names for ATP matches
                w_box = l_box = None
                mins = None
                w_disp = w_raw
                l_disp = l_raw
                if tour == "ATP":
                    ym = mdate[:7]
                    tr = tml_index.get((ym, wk, lk))
                    if tr is None:
                        # Handle adjacent-month boundary tournaments
                        try:
                            d_obj = datetime.strptime(mdate, "%Y-%m-%d")
                            for shift in (-10, 10):
                                alt_ym = (d_obj + timedelta(days=shift)).strftime("%Y-%m")
                                if (alt_ym, wk, lk) in tml_index:
                                    tr = tml_index[(alt_ym, wk, lk)]
                                    break
                        except Exception:
                            pass
                    if tr is not None:
                        matched_tml_ids.add((tr["_mdate"], wk, lk))
                        w_disp = str(tr.get("winner_name") or w_raw)
                        l_disp = str(tr.get("loser_name") or l_raw)
                        w_box = _extract_tml_box(tr, "w", "l")
                        l_box = _extract_tml_box(tr, "l", "w")
                        mins = _safe_int(tr.get("minutes"))

                mid = f"td_{tour.lower()}_{mdate}_{re.sub(r'[^a-z0-9]', '', wk)}_{re.sub(r'[^a-z0-9]', '', lk)}_{row_idx}"
                records.append(_make_record(
                    match_id=mid,
                    tour=tour,
                    match_date=mdate,
                    start_time_utc=f"{mdate}T12:00:00Z",
                    tournament=tname,
                    series=series,
                    surface=surf,
                    indoor=indoor,
                    round_str=rnd,
                    best_of=bo,
                    winner_key=wk,
                    winner_name=w_disp,
                    loser_key=lk,
                    loser_name=l_disp,
                    sets_wl=sets_wl,
                    w_rank=wrank,
                    l_rank=lrank,
                    w_pts=wpts,
                    l_pts=lpts,
                    w_odds=w_odds,
                    l_odds=l_odds,
                    w_box=w_box,
                    l_box=l_box,
                    minutes=mins,
                ))

    # 3. Append any extra TML ATP matches not covered by tennis-data (Davis Cup / United Cup / 2027)
    for row in tml_extra_rows:
        mdate = row["_mdate"]
        wk = row["_wk"]
        lk = row["_lk"]
        if (mdate, wk, lk) in matched_tml_ids:
            continue
        # Also skip if tennis-data already had this pair within +-7 days
        tnum = str(row.get("match_num") or "0")
        tid = str(row.get("tourney_id") or "")
        sets_wl = row["_sets_wl"]
        surf = _norm_surface(row.get("surface"))
        indoor = str(row.get("indoor") or "O").upper() == "I"
        bo = _safe_int(row.get("best_of")) or 3
        lvl = str(row.get("tourney_level") or "A")
        series = {"G": "Grand Slam", "M": "Masters 1000", "A": "ATP250/500", "D": "Davis Cup", "F": "Masters Cup"}.get(lvl, "ATP")
        mid = f"tml_atp_{tid}_{tnum}_{re.sub(r'[^a-z0-9]', '', wk)}_{re.sub(r'[^a-z0-9]', '', lk)}"
        records.append(_make_record(
            match_id=mid,
            tour="ATP",
            match_date=mdate,
            start_time_utc=f"{mdate}T12:00:00Z",
            tournament=str(row.get("tourney_name") or ""),
            series=series,
            surface=surf,
            indoor=indoor,
            round_str=str(row.get("round") or ""),
            best_of=bo,
            winner_key=wk,
            winner_name=str(row.get("winner_name") or wk),
            loser_key=lk,
            loser_name=str(row.get("loser_name") or lk),
            sets_wl=sets_wl,
            w_rank=_safe_int(row.get("winner_rank")),
            l_rank=_safe_int(row.get("loser_rank")),
            w_pts=_safe_int(row.get("winner_rank_points")),
            l_pts=_safe_int(row.get("loser_rank_points")),
            w_box=_extract_tml_box(row, "w", "l"),
            l_box=_extract_tml_box(row, "l", "w"),
            minutes=_safe_int(row.get("minutes")),
        ))

    return records, name_map


def _parse_fs_tennis_slug(slug: str) -> str | None:
    if not slug:
        return None
    parts = [p for p in slug.strip("/").split("-") if p]
    if len(parts) < 2:
        return None
    # Flashscore stores `'musetti-lorenzo'` (last-first order)
    return " ".join(p.title() for p in ([parts[-1]] + parts[:-1]))


def sync_flashscore_tennis(
    *,
    existing_ids: set[str],
    days_ahead: int = 7,
    include_challengers: bool = True,
    max_workers: int = 8,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Fetch recent completed results & upcoming fixtures across active seasonal Flashscore Tennis events."""
    sess = make_flashscore_session()
    cur_mo = datetime.now(timezone.utc).month
    # Filter to tournaments active in current/adjacent months (or upcoming major slams)
    next_mo = 1 if cur_mo == 12 else cur_mo + 1
    prev_mo = 12 if cur_mo == 1 else cur_mo - 1
    active_items = [
        (k, cfg) for k, cfg in FLASHSCORE_TOURNAMENTS.items()
        if (include_challengers or cfg["tour"] != "CHALLENGER")
        and (cur_mo in cfg["months"] or next_mo in cfg["months"] or prev_mo in cfg["months"])
    ]

    new_records: list[dict[str, Any]] = []
    upcoming_all: list[dict[str, Any]] = []

    def _fetch_one(item: tuple[str, dict[str, Any]]):
        t_code, cfg = item
        res_chunks, fix_chunks = [], []
        clean_path = "/" + cfg["path"].strip("/") + "/"
        try:
            r1 = sess.get(f"{FLASHSCORE_BASE}{clean_path}results/", timeout=12)
            if r1.status_code == 200:
                rc, fc = extract_initial_fs_feeds(r1.text)
                res_chunks.extend(rc)
                fix_chunks.extend(fc)
        except Exception:
            pass
        try:
            r2 = sess.get(f"{FLASHSCORE_BASE}{clean_path}fixtures/", timeout=12)
            if r2.status_code == 200:
                _, fc = extract_initial_fs_feeds(r2.text)
                fix_chunks.extend(fc)
        except Exception:
            pass

        # Parse full name slugs directly from Flashscore chunks alongside score tokens
        slug_by_id: dict[str, tuple[str | None, str | None]] = {}
        for chunk in res_chunks + fix_chunks:
            for block in re.split(r"~(?=AA÷)", chunk):
                fid = fs_str(block, "AA")
                if fid:
                    slug_by_id[fid] = (_parse_fs_tennis_slug(fs_str(block, "WU")), _parse_fs_tennis_slug(fs_str(block, "WV")))

        fin_raw, fut_raw = parse_flashscore_chunks(
            res_chunks, fix_chunks, t_code, cfg["tour"],
            existing_ids=existing_ids, days_ahead=days_ahead, id_prefix="fstn",
            skip_keywords=("exhibition",),
        )
        converted = []
        now_recent_cutoff = (datetime.now(timezone.utc) - timedelta(days=45)).strftime("%Y-%m-%d")
        for raw in fin_raw:
            # Skip old Flashscore results if covered by historical spreadsheets; keep recent/Challengers
            if cfg["tour"] != "CHALLENGER" and raw["date"] < now_recent_cutoff and raw["date"][:4] != "2027":
                continue
            # Require completed match status_code == "3" and clean set scores
            if str(raw.get("status_code") or "3") != "3":
                continue
            periods = raw.get("periods") or []
            sh_s = int(raw["home_score"])
            sa_s = int(raw["away_score"])
            n_sets = sh_s + sa_s
            if n_sets < 2 or len(periods) < n_sets:
                continue
            sets_raw = [(int(p[0]), int(p[1])) for p in periods[:n_sets]]
            if not all(max(a, b) >= 6 and a != b for a, b in sets_raw):
                continue

            h_hint, a_hint = slug_by_id.get(raw["source_id"], (None, None))
            # Check both abbreviated Flashscore name ("Ruse E-G.") and full slug; only use hint if unambiguous
            hk = normalize_player_name(raw["home_team"], h_hint if "." not in raw["home_team"] else None)
            ak = normalize_player_name(raw["away_team"], a_hint if "." not in raw["away_team"] else None)
            if not hk or not ak or hk == ak:
                continue

            if sh_s > sa_s:
                wk, wn, lk, ln = hk, (h_hint or raw["home_team"]), ak, (a_hint or raw["away_team"])
                sets_wl = sets_raw
            else:
                wk, wn, lk, ln = ak, (a_hint or raw["away_team"]), hk, (h_hint or raw["home_team"])
                sets_wl = [(b, a) for a, b in sets_raw]

            converted.append(_make_record(
                match_id=raw["match_id"],
                tour=cfg["tour"],
                match_date=raw["date"],
                start_time_utc=raw["start_time_utc"],
                tournament=t_code.replace("_", " ").title(),
                series=cfg["series"],
                surface=cfg["surface"],
                indoor=cfg["indoor"],
                round_str=raw.get("round", ""),
                best_of=cfg.get("best_of", 3),
                winner_key=wk,
                winner_name=wn,
                loser_key=lk,
                loser_name=ln,
                sets_wl=sets_wl,
            ))

        fut_out = []
        for fut in fut_raw:
            h_hint, a_hint = slug_by_id.get(fut["source_id"], (None, None))
            hk = normalize_player_name(fut["home_team"], h_hint if "." not in fut["home_team"] else None)
            ak = normalize_player_name(fut["away_team"], a_hint if "." not in fut["away_team"] else None)
            if not hk or not ak or hk == ak:
                continue
            fut_out.append({
                "match_id": fut["match_id"],
                "source_id": fut["source_id"],
                "home_pid": fut.get("home_pid", ""),
                "away_pid": fut.get("away_pid", ""),
                "tour": cfg["tour"],
                "league": t_code,
                "tournament": t_code.replace("_", " ").title(),
                "series": cfg["series"],
                "surface": cfg["surface"],
                "indoor": cfg["indoor"],
                "best_of": cfg.get("best_of", 3),
                "round": fut.get("round", ""),
                "match_date": fut["date"],
                "start_time_utc": fut["start_time_utc"],
                "status": "FUT",
                "home_player": hk,
                "away_player": ak,
                "home_name": h_hint or fut["home_team"],
                "away_name": a_hint or fut["away_team"],
            })
        return converted, fut_out

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for fin_list, fut_list in pool.map(_fetch_one, active_items):
            new_records.extend(fin_list)
            upcoming_all.extend(fut_list)

    upcoming_all.sort(key=lambda u: (u["start_time_utc"], u["tour"], u["match_id"]))
    return new_records, upcoming_all


def load_matches_store(path: Path = JSONL_PATH) -> list[dict[str, Any]]:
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
    tmp = path.with_suffix(".tmp.gz")
    with gzip.open(tmp, "wt", encoding="utf-8") as fh:
        for m in ordered:
            fh.write(json.dumps(m, separators=(",", ":"), ensure_ascii=False) + "\n")
    tmp.replace(path)


def fetch_upcoming_odds(
    *,
    upcoming_fixtures: list[dict[str, Any]] | None = None,
    refresh: bool = False,
    skip_odds: bool = False,
    cache_hours: float = 2.0,
) -> dict[Any, dict[str, Any]]:
    """Fetch upcoming Tennis odds via Flashscore GraphQL plus active TheOddsAPI keys with disk cache."""
    if skip_odds:
        if ODDS_CACHE_PATH.exists():
            try:
                raw = json.loads(ODDS_CACHE_PATH.read_text(encoding="utf-8"))
                out = _index_odds_events(raw.get("events", []))
                out.update(raw.get("by_id") or {})
                return out
            except Exception:
                return {}
        return {}

    now_ts = datetime.now(timezone.utc).timestamp()
    if not refresh and ODDS_CACHE_PATH.exists():
        try:
            cached = json.loads(ODDS_CACHE_PATH.read_text(encoding="utf-8"))
            if (now_ts - float(cached.get("fetched_at_ts") or 0)) < cache_hours * 3600.0 and (
                cached.get("by_id") or cached.get("events")
            ):
                out = _index_odds_events(cached.get("events", []))
                out.update(cached.get("by_id") or {})
                return out
        except Exception:
            pass

    fs_by_id: dict[str, dict[str, Any]] = {}
    if upcoming_fixtures:
        fs_by_id = fetch_flashscore_odds_batch(upcoming_fixtures, sport="tennis", max_days_out=5)

    events_out: list[dict[str, Any]] = []
    oak = os.getenv("ODDS_API_KEY", "").strip()
    if oak:
        sess = make_flashscore_session()
        try:
            sp_resp = sess.get("https://api.the-odds-api.com/v4/sports", params={"apiKey": oak}, timeout=12)
            tennis_keys = [
                s["key"] for s in (sp_resp.json() if sp_resp.status_code == 200 else [])
                if s.get("active") and "tennis" in str(s.get("key") or "")
            ]
        except Exception:
            tennis_keys = []

        for okey in tennis_keys:
            tour = "WTA" if "_wta_" in okey else "ATP"
            try:
                r = sess.get(
                    f"https://api.the-odds-api.com/v4/sports/{okey}/odds",
                    params={"apiKey": oak, "regions": "eu,uk,us", "markets": "h2h,totals,spreads", "oddsFormat": "decimal"},
                    timeout=15,
                )
                if r.status_code == 200:
                    for ev in r.json() or []:
                        ev["_tour"] = tour
                        events_out.append(ev)
            except Exception:
                continue

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    ODDS_CACHE_PATH.write_text(
        json.dumps({"fetched_at_ts": now_ts, "by_id": fs_by_id, "events": events_out}, indent=2),
        encoding="utf-8",
    )
    out = _index_odds_events(events_out)
    out.update(fs_by_id)
    return out


def _index_odds_events(events: list[dict[str, Any]]) -> dict[Any, dict[str, Any]]:
    idx: dict[Any, dict[str, Any]] = {}
    for ev in events:
        tour = ev.get("_tour", "ATP")
        hp = normalize_player_name(ev.get("home_team", ""))
        ap = normalize_player_name(ev.get("away_team", ""))
        if not hp or not ap:
            continue
        h2h_q = []
        tot_by_line: dict[float, list[dict[str, Any]]] = {}
        sp_by_line: dict[float, list[dict[str, Any]]] = {}
        for bk in ev.get("bookmakers") or []:
            bkey = bk.get("key") or "unknown"
            for mkt in bk.get("markets") or []:
                mk = mkt.get("key")
                outs = mkt.get("outcomes") or []
                if mk == "h2h":
                    ho = ao = None
                    for o in outs:
                        if o.get("name") == ev.get("home_team"):
                            ho = _safe_float(o.get("price"))
                        elif o.get("name") == ev.get("away_team"):
                            ao = _safe_float(o.get("price"))
                    if ho and ao:
                        h2h_q.append({"book": bkey, "odds": [ho, ao]})
                elif mk == "totals":
                    pair: dict[float, dict[str, float]] = {}
                    for o in outs:
                        pt = _safe_float(o.get("point"))
                        sd = str(o.get("name") or "").lower()
                        pr = _safe_float(o.get("price"))
                        if pt and pr and sd in ("over", "under"):
                            pair.setdefault(pt, {})[sd] = pr
                    for pt, d in pair.items():
                        if "over" in d and "under" in d:
                            tot_by_line.setdefault(pt, []).append({"book": bkey, "odds": [d["over"], d["under"]]})
                elif mk == "spreads":
                    hp_d: dict[str, Any] = {}
                    for o in outs:
                        pt = o.get("point")
                        pr = _safe_float(o.get("price"))
                        if pt is not None and pr:
                            if o.get("name") == ev.get("home_team"):
                                hp_d["line"] = float(pt)
                                hp_d["ho"] = pr
                            elif o.get("name") == ev.get("away_team"):
                                hp_d["ao"] = pr
                    if "line" in hp_d and "ho" in hp_d and "ao" in hp_d:
                        sp_by_line.setdefault(hp_d["line"], []).append({"book": bkey, "odds": [hp_d["ho"], hp_d["ao"]]})
        main_t = max(tot_by_line, key=lambda k: len(tot_by_line[k])) if tot_by_line else None
        main_s = max(sp_by_line, key=lambda k: len(sp_by_line[k])) if sp_by_line else None
        idx[(tour, hp, ap)] = {
            "source": "the_odds_api",
            "h2h_quotes": h2h_q,
            "total_line": main_t,
            "total_quotes": tot_by_line.get(main_t, []) if main_t else [],
            "spread_line": main_s,
            "spread_quotes": sp_by_line.get(main_s, []) if main_s is not None else [],
        }
    return idx


def sync_all_tennis(
    *,
    daily_only: bool = False,
    days_ahead: int = 7,
    skip_odds: bool = False,
    refresh_odds: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[Any, dict[str, Any]]]:
    existing = load_matches_store()
    # Rebuild historical base cleanly if empty or below 20,000 matches
    if not existing or not daily_only or len(existing) < 20000:
        hist_records, _ = fetch_historical_archives(refresh_latest=not daily_only)
    else:
        hist_records = existing

    existing_ids = {m["match_id"] for m in hist_records}
    # Index signature (date, sorted pair) so Flashscore never duplicates tennis-data/TML matches
    seen_sigs = {
        (m["tour"], m["match_date"], tuple(sorted([m["home"]["player"], m["away"]["player"]])))
        for m in hist_records
    }
    fs_new, upcoming = sync_flashscore_tennis(existing_ids=existing_ids, days_ahead=days_ahead)

    combined = list(hist_records)
    for rec in fs_new:
        sig = (rec["tour"], rec["match_date"], tuple(sorted([rec["home"]["player"], rec["away"]["player"]])))
        if rec["match_id"] not in existing_ids and sig not in seen_sigs:
            existing_ids.add(rec["match_id"])
            seen_sigs.add(sig)
            combined.append(rec)

    if len(combined) != len(existing) or not JSONL_PATH.exists():
        save_matches_store(combined)

    all_matches = load_matches_store()
    odds_map = fetch_upcoming_odds(upcoming_fixtures=upcoming, refresh=refresh_odds, skip_odds=skip_odds)
    return all_matches, upcoming, odds_map


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync ATP/WTA/Challenger Tennis history, fixtures & odds.")
    parser.add_argument("--daily", action="store_true")
    parser.add_argument("--days-ahead", type=int, default=7)
    parser.add_argument("--skip-odds", action="store_true")
    parser.add_argument("--refresh-odds", action="store_true")
    args = parser.parse_args()

    matches, upcoming, odds = sync_all_tennis(
        daily_only=args.daily,
        days_ahead=args.days_ahead,
        skip_odds=args.skip_odds,
        refresh_odds=args.refresh_odds,
    )
    from collections import Counter
    by_t = Counter(m["tour"] for m in matches)
    with_odds = sum(1 for m in matches if m["home"].get("odds", {}).get("ps"))
    with_box = sum(1 for m in matches if m["home"].get("box") is not None)
    d_min = min((m["match_date"] for m in matches), default="-")
    d_max = max((m["match_date"] for m in matches), default="-")
    print(f"Tennis Archive: {len(matches)} matches ({d_min}..{d_max}) | Pinnacle Odds: {with_odds} | Boxscores: {with_box}")
    print(f"Tours: {dict(by_t)} | Upcoming ({args.days_ahead}d): {len(upcoming)} fixtures | Live Odds: {len(odds)}")
    for u in upcoming[:6]:
        print(f"  [{u['tour']}] {u['match_date']} {u['tournament']}: {u['home_name']} ({u['home_player']}) vs {u['away_name']} ({u['away_player']})")


if __name__ == "__main__":
    main()
