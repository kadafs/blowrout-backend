"""
volleyball/fetch_volleyball.py
==============================
Multi-Season Data Collector & Optional Odds Client for Global Volleyball.

History & Fixtures (0 paid API calls):
  - Flashscore pure HTTP `cjs.initialFeeds` via `core.quant.flashscore` across
    28 global Men & Women top leagues + CEV Cups + USA LOVB/PVF
  - Optional local Playwright `--backfill` for complete mid-season Show More pagination

Live Odds Support:
  - API-Sports Volleyball (`v1.volleyball.api-sports.io`) when bookmakers post markets
  - Manual paste injection (`scripts/inject_manual_odds.py --sport volleyball`)
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import gzip
import json
import os
from pathlib import Path
import re
import sys
import unicodedata
from typing import Any

from dotenv import load_dotenv
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.quant.flashscore import (
    FLASHSCORE_BASE,
    extract_initial_fs_feeds,
    fetch_flashscore_http,
    fetch_flashscore_odds_batch,
    make_flashscore_session,
    parse_flashscore_chunks,
)

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data" / "volleyball"
JSONL_PATH = DATA_DIR / "volleyball_matches.jsonl.gz"
ODDS_CACHE_PATH = DATA_DIR / "odds_cache.json"

VOLLEYBALL_LEAGUES: dict[str, dict[str, Any]] = {
    # ── Men's Top Global Leagues ──
    "ITALY_SUPERLEGA": {
        "country": "Italy",
        "gender": "MEN",
        "tier": "A",
        "path": "/volleyball/italy/superlega/",
        "archive_slugs": ("superlega-2025-2026", "superlega-2024-2025", "superlega-2023-2024"),
    },
    "POLAND_PLUSLIGA": {
        "country": "Poland",
        "gender": "MEN",
        "tier": "A",
        "path": "/volleyball/poland/plusliga/",
        "archive_slugs": ("plusliga-2025-2026", "plusliga-2024-2025", "plusliga-2023-2024"),
    },
    "TURKEY_EFELER": {
        "country": "Turkey",
        "gender": "MEN",
        "tier": "A",
        "path": "/volleyball/turkey/efeler-ligi/",
        "archive_slugs": ("efeler-ligi-2025-2026", "efeler-ligi-2024-2025", "efeler-ligi-2023-2024"),
    },
    "BRAZIL_SUPERLIGA": {
        "country": "Brazil",
        "gender": "MEN",
        "tier": "A",
        "path": "/volleyball/brazil/superliga/",
        "archive_slugs": ("superliga-2025-2026", "superliga-2024-2025", "superliga-2023-2024"),
    },
    "FRANCE_LIGUE_A": {
        "country": "France",
        "gender": "MEN",
        "tier": "A",
        "path": "/volleyball/france/ligue-a/",
        "archive_slugs": ("ligue-a-2025-2026", "ligue-a-2024-2025", "ligue-a-2023-2024"),
    },
    "GERMANY_BUNDESLIGA": {
        "country": "Germany",
        "gender": "MEN",
        "tier": "A",
        "path": "/volleyball/germany/1-bundesliga/",
        "archive_slugs": ("1-bundesliga-2025-2026", "1-bundesliga-2024-2025", "1-bundesliga-2023-2024"),
    },
    "JAPAN_SV": {
        "country": "Japan",
        "gender": "MEN",
        "tier": "A",
        "path": "/volleyball/japan/sv-league/",
        "archive_slugs": ("sv-league-2025-2026", "sv-league-2024-2025"),
    },
    "SOUTH_KOREA_V": {
        "country": "South Korea",
        "gender": "MEN",
        "tier": "A",
        "path": "/volleyball/south-korea/volleyball-league/",
        "archive_slugs": ("volleyball-league-2025-2026", "volleyball-league-2024-2025", "volleyball-league-2023-2024"),
    },
    "ITALY_A2": {
        "country": "Italy",
        "gender": "MEN",
        "tier": "B",
        "path": "/volleyball/italy/serie-a2/",
        "archive_slugs": ("serie-a2-2025-2026", "serie-a2-2024-2025"),
    },
    "GREECE_A1": {
        "country": "Greece",
        "gender": "MEN",
        "tier": "B",
        "path": "/volleyball/greece/a1/",
        "archive_slugs": ("a1-2025-2026", "a1-2024-2025"),
    },
    "SPAIN_SUPERLIGA": {
        "country": "Spain",
        "gender": "MEN",
        "tier": "B",
        "path": "/volleyball/spain/superliga/",
        "archive_slugs": ("superliga-2025-2026", "superliga-2024-2025"),
    },
    "CEV_CL": {
        "country": "Europe",
        "gender": "MEN",
        "tier": "CUP",
        "path": "/volleyball/europe/champions-league/",
        "archive_slugs": ("champions-league-2025-2026", "champions-league-2024-2025"),
    },
    "CEV_CUP": {
        "country": "Europe",
        "gender": "MEN",
        "tier": "CUP",
        "path": "/volleyball/europe/cev-cup/",
        "archive_slugs": ("cev-cup-2025-2026", "cev-cup-2024-2025"),
    },
    # ── Women's Top Global Leagues ──
    "ITALY_A1_W": {
        "country": "Italy",
        "gender": "WOMEN",
        "tier": "WOMEN",
        "path": "/volleyball/italy/serie-a1-women/",
        "archive_slugs": ("serie-a1-women-2025-2026", "serie-a1-women-2024-2025", "serie-a1-women-2023-2024"),
    },
    "ITALY_A2_W": {
        "country": "Italy",
        "gender": "WOMEN",
        "tier": "WOMEN_B",
        "path": "/volleyball/italy/serie-a2-women/",
        "archive_slugs": ("serie-a2-women-2025-2026", "serie-a2-women-2024-2025"),
    },
    "POLAND_TAURON_W": {
        "country": "Poland",
        "gender": "WOMEN",
        "tier": "WOMEN",
        "path": "/volleyball/poland/tauron-liga-women/",
        "archive_slugs": ("tauron-liga-women-2025-2026", "tauron-liga-women-2024-2025", "tauron-liga-women-2023-2024"),
    },
    "TURKEY_SULTANLAR_W": {
        "country": "Turkey",
        "gender": "WOMEN",
        "tier": "WOMEN",
        "path": "/volleyball/turkey/sultanlar-ligi-women/",
        "archive_slugs": ("sultanlar-ligi-women-2025-2026", "sultanlar-ligi-women-2024-2025", "sultanlar-ligi-women-2023-2024"),
    },
    "BRAZIL_SUPERLIGA_W": {
        "country": "Brazil",
        "gender": "WOMEN",
        "tier": "WOMEN",
        "path": "/volleyball/brazil/superliga-women/",
        "archive_slugs": ("superliga-women-2025-2026", "superliga-women-2024-2025", "superliga-women-2023-2024"),
    },
    "FRANCE_LIGUE_A_W": {
        "country": "France",
        "gender": "WOMEN",
        "tier": "WOMEN",
        "path": "/volleyball/france/ligue-a-women/",
        "archive_slugs": ("ligue-a-women-2025-2026", "ligue-a-women-2024-2025", "ligue-a-women-2023-2024"),
    },
    "GERMANY_BUNDESLIGA_W": {
        "country": "Germany",
        "gender": "WOMEN",
        "tier": "WOMEN",
        "path": "/volleyball/germany/1-bundesliga-women/",
        "archive_slugs": ("1-bundesliga-women-2025-2026", "1-bundesliga-women-2024-2025", "1-bundesliga-women-2023-2024"),
    },
    "JAPAN_SV_W": {
        "country": "Japan",
        "gender": "WOMEN",
        "tier": "WOMEN",
        "path": "/volleyball/japan/sv-league-women/",
        "archive_slugs": ("sv-league-women-2025-2026", "sv-league-women-2024-2025"),
    },
    "SOUTH_KOREA_W": {
        "country": "South Korea",
        "gender": "WOMEN",
        "tier": "WOMEN",
        "path": "/volleyball/south-korea/volleyball-league-women/",
        "archive_slugs": ("volleyball-league-women-2025-2026", "volleyball-league-women-2024-2025", "volleyball-league-women-2023-2024"),
    },
    "GREECE_A1_W": {
        "country": "Greece",
        "gender": "WOMEN",
        "tier": "WOMEN_B",
        "path": "/volleyball/greece/a1-women/",
        "archive_slugs": ("a1-women-2025-2026", "a1-women-2024-2025"),
    },
    "SPAIN_SUPERLIGA_W": {
        "country": "Spain",
        "gender": "WOMEN",
        "tier": "WOMEN_B",
        "path": "/volleyball/spain/superliga-women/",
        "archive_slugs": ("superliga-women-2025-2026", "superliga-women-2024-2025"),
    },
    "USA_LOVB_W": {
        "country": "USA",
        "gender": "WOMEN",
        "tier": "WOMEN",
        "path": "/volleyball/usa/lovb-women/",
        "archive_slugs": ("lovb-women-2026", "lovb-women-2025"),
    },
    "USA_PVF_W": {
        "country": "USA",
        "gender": "WOMEN",
        "tier": "WOMEN",
        "path": "/volleyball/usa/pvf-women/",
        "archive_slugs": ("pvf-women-2026", "pvf-women-2025"),
    },
    "CEV_CL_W": {
        "country": "Europe",
        "gender": "WOMEN",
        "tier": "CUP_W",
        "path": "/volleyball/europe/champions-league-women/",
        "archive_slugs": ("champions-league-women-2025-2026", "champions-league-women-2024-2025"),
    },
    "CEV_CUP_W": {
        "country": "Europe",
        "gender": "WOMEN",
        "tier": "CUP_W",
        "path": "/volleyball/europe/cev-cup-women/",
        "archive_slugs": ("cev-cup-women-2025-2026", "cev-cup-women-2024-2025"),
    },
}

TEAM_ALIASES = {
    "sir susa vim perugia": "perugia",
    "sir safety perugia": "perugia",
    "lube civitanova": "civitanova",
    "cucine lube civitanova": "civitanova",
    "itas trentino": "trentino",
    "trentino volley": "trentino",
    "gas sales bluenergy piacenza": "piacenza",
    "piacenza": "piacenza",
    "mint vero volley monza": "monza",
    "allianz milano": "milano",
    "jastrzebski wegiel": "jastrzebski",
    "projekt warszawa": "projekt warszawa",
    "aluron cmc warta zawiercie": "zawiercie",
    "zaksa kedzierzyn kozle": "zaksa",
    "asseco resovia rzeszow": "resovia",
    "berlin recycling volleys": "berlin rv",
    "vfb friedrichshafen": "friedrichshafen",
    "vakifbank istanbul": "vakifbank",
    "eczacibasi dynavit": "eczacibasi",
    "eczacibasi vitra": "eczacibasi",
    "fenerbahce opet": "fenerbahce",
    "fenerbahce medicana": "fenerbahce",
    "imoco conegliano": "conegliano",
    "prosecco doc imoco conegliano": "conegliano",
    "savino del bene scandicci": "scandicci",
    "numia vero volley milano": "milano w",
}


def normalize_team_name(name: str) -> str:
    s = unicodedata.normalize("NFKD", str(name or ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower().strip()
    s = re.sub(r"\s+\(?w\)?$", "", s)
    s = re.sub(r"\bwomen\b", "", s)
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return TEAM_ALIASES.get(s, s)


def _season_code(match_date: str) -> str:
    try:
        yr = int(match_date[:4])
        mo = int(match_date[5:7])
        sy = yr if mo >= 8 else yr - 1
        return f"{sy}-{str(sy + 1)[2:]}"
    except Exception:
        return "2026-27"


def _to_volleyball_record(raw: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any] | None:
    hs = int(raw["home_score"])
    as_ = int(raw["away_score"])
    # Standard FIVB/club Best-of-5 requires 3 sets won by winner and 3..5 sets total
    if max(hs, as_) != 3 or min(hs, as_) < 0 or min(hs, as_) > 2:
        return None
    n_sets = hs + as_
    periods = raw.get("periods") or []
    # Flashscore stores individual set scores in periods[0..n_sets-1]
    sets = [(int(p[0]), int(p[1])) for p in periods[:n_sets]]
    if len(sets) != n_sets:
        return None

    # Validate plausible volleyball set scores (1..4 to >=25, set 5 to >=15)
    for idx, (sh, sa) in enumerate(sets):
        if sh == sa or max(sh, sa) < (15 if idx == 4 else 25) or min(sh, sa) < 0:
            return None

    hp = sum(sh for sh, _ in sets)
    ap = sum(sa for _, sa in sets)
    mdate = raw["date"]

    return {
        "match_id": raw["match_id"],
        "source_id": raw["source_id"],
        "league": raw["league"],
        "country": raw["country"],
        "gender": cfg["gender"],
        "tier": cfg["tier"],
        "season": _season_code(mdate),
        "game_type": raw.get("game_type", "REG"),
        "round": raw.get("round", ""),
        "match_date": mdate,
        "start_time_utc": raw["start_time_utc"],
        "status": "FINAL",
        "sets": sets,
        "total_sets": n_sets,
        "total_points": hp + ap,
        "point_diff": hp - ap,
        "s1_home": sets[0][0],
        "s1_away": sets[0][1],
        "home": {
            "team": raw["home_team"],
            "team_name": raw["home_team"],
            "sets_won": hs,
            "points_for": hp,
            "points_against": ap,
            "set_points": [sh for sh, _ in sets],
        },
        "away": {
            "team": raw["away_team"],
            "team_name": raw["away_team"],
            "sets_won": as_,
            "points_for": ap,
            "points_against": hp,
            "set_points": [sa for _, sa in sets],
        },
    }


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
    tmp_path = path.with_suffix(".tmp.gz")
    with gzip.open(tmp_path, "wt", encoding="utf-8") as fh:
        for m in ordered:
            fh.write(json.dumps(m, separators=(",", ":"), ensure_ascii=False) + "\n")
    tmp_path.replace(path)


def sync_flashscore_leagues(
    *,
    existing_ids: set[str],
    days_ahead: int = 14,
    include_archives: bool = True,
    max_workers: int = 6,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Fetch current (+ optional archive seasons) finished & upcoming Volleyball fixtures via HTTP."""
    sess = make_flashscore_session()
    new_records: list[dict[str, Any]] = []
    upcoming_all: list[dict[str, Any]] = []

    def _fetch_one(item: tuple[str, dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        lg, cfg = item
        arch = cfg.get("archive_slugs", ()) if include_archives else ()
        fin_raw, fut_raw = fetch_flashscore_http(
            cfg["path"],
            lg,
            cfg["country"],
            existing_ids=existing_ids,
            archive_slugs=arch,
            days_ahead=days_ahead,
            id_prefix="vb",
            include_fixtures=True,
            session=sess,
        )
        converted = []
        for raw in fin_raw:
            rec = _to_volleyball_record(raw, cfg)
            if rec is not None:
                converted.append(rec)
        for fut in fut_raw:
            fut["gender"] = cfg["gender"]
            fut["tier"] = cfg["tier"]
            fut["match_date"] = fut.pop("date", "")
            fut["home_name"] = fut.get("home_team", "")
            fut["away_name"] = fut.get("away_team", "")
        return converted, fut_raw

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for fin_list, fut_list in pool.map(_fetch_one, VOLLEYBALL_LEAGUES.items()):
            new_records.extend(fin_list)
            upcoming_all.extend(fut_list)

    upcoming_all.sort(key=lambda u: (u.get("start_time_utc", ""), u.get("league", ""), u.get("match_id", "")))
    return new_records, upcoming_all


def backfill_flashscore_playwright(
    existing_ids: set[str],
    max_clicks_per_page: int = 10,
    leagues: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Optional local full-season Playwright backfill capturing Flashscore `Show more` XHR feeds."""
    from playwright.sync_api import sync_playwright

    target_lgs = leagues or list(VOLLEYBALL_LEAGUES.keys())
    all_new: list[dict[str, Any]] = []
    seen_ids = set(existing_ids)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
        page = context.new_page()

        for lg in target_lgs:
            cfg = VOLLEYBALL_LEAGUES[lg]
            base_dir = cfg["path"].rsplit("/", 2)[0]
            urls = [f"{FLASHSCORE_BASE}{cfg['path']}results/"] + [
                f"{FLASHSCORE_BASE}{base_dir}/{arch}/results/" for arch in cfg.get("archive_slugs", ())
            ]
            res_chunks: list[str] = []
            xhr_chunks: list[str] = []

            def _on_resp(resp):
                try:
                    if resp.status == 200 and ("flashscore" in resp.url or "x/feed" in resp.url):
                        txt = resp.text()
                        if "AA÷" in txt and "¬AD÷" in txt:
                            xhr_chunks.append(txt)
                except Exception:
                    pass

            page.on("response", _on_resp)
            for purl in urls:
                try:
                    page.goto(purl, wait_until="domcontentloaded", timeout=25000)
                    page.wait_for_timeout(1000)
                    html = page.content()
                    if "datadome" in html.lower() or "captcha" in page.title().lower():
                        print(f"  [!] {lg}: anti-bot gate on {purl}; stopping browser pagination.")
                        break
                    rc, _ = extract_initial_fs_feeds(html)
                    res_chunks.extend(rc)
                    for _ in range(max_clicks_per_page):
                        btn = page.locator("a.event__more, button.event__more").first
                        if btn.count() == 0 or not btn.is_visible(timeout=800):
                            break
                        btn.click()
                        page.wait_for_timeout(1100)
                except Exception:
                    continue
            page.remove_listener("response", _on_resp)

            fin_raw, _ = parse_flashscore_chunks(
                res_chunks + xhr_chunks, [], lg, cfg["country"], existing_ids=seen_ids, id_prefix="vb"
            )
            for raw in fin_raw:
                rec = _to_volleyball_record(raw, cfg)
                if rec and rec["match_id"] not in seen_ids:
                    seen_ids.add(rec["match_id"])
                    all_new.append(rec)

        browser.close()
    return all_new


def _make_api_session() -> requests.Session:
    sess = requests.Session()
    retry = Retry(total=2, backoff_factor=0.5, status_forcelist=(429, 500, 502, 503))
    sess.mount("https://", HTTPAdapter(max_retries=retry))
    return sess


def fetch_upcoming_odds(
    *,
    upcoming_fixtures: list[dict[str, Any]] | None = None,
    refresh: bool = False,
    skip_odds: bool = False,
    cache_hours: float = 2.0,
) -> dict[Any, dict[str, Any]]:
    """
    Fetch upcoming Volleyball odds directly from Flashscore Odds Comparison GraphQL
    with disk caching, preserving pair/event lookup across European/US/global markets.
    """
    if skip_odds:
        if ODDS_CACHE_PATH.exists():
            try:
                raw = json.loads(ODDS_CACHE_PATH.read_text(encoding="utf-8"))
                out: dict[Any, dict[str, Any]] = {
                    (e["league"], normalize_team_name(e["home_team"]), normalize_team_name(e["away_team"])): e
                    for e in (raw.get("events") or [])
                }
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
                out = {
                    (e["league"], normalize_team_name(e["home_team"]), normalize_team_name(e["away_team"])): e
                    for e in (cached.get("events") or [])
                }
                out.update(cached.get("by_id") or {})
                return out
        except Exception:
            pass

    fs_by_id: dict[str, dict[str, Any]] = {}
    if upcoming_fixtures:
        fs_by_id = fetch_flashscore_odds_batch(upcoming_fixtures, sport="volleyball", max_days_out=4)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    ODDS_CACHE_PATH.write_text(
        json.dumps({"fetched_at_ts": now_ts, "by_id": fs_by_id, "events": []}, indent=2),
        encoding="utf-8",
    )
    return dict(fs_by_id)


def sync_all_volleyball(
    *,
    daily_only: bool = False,
    days_ahead: int = 14,
    skip_odds: bool = False,
    refresh_odds: bool = False,
    backfill_pw: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[Any, dict[str, Any]]]:
    existing = load_matches_store()
    existing_ids = {m["match_id"] for m in existing}

    include_arch = (not daily_only) or (len(existing) < 1000)
    new_http, upcoming = sync_flashscore_leagues(
        existing_ids=existing_ids,
        days_ahead=days_ahead,
        include_archives=include_arch,
    )
    combined = list(existing)
    for rec in new_http:
        if rec["match_id"] not in existing_ids:
            existing_ids.add(rec["match_id"])
            combined.append(rec)

    if backfill_pw:
        pw_recs = backfill_flashscore_playwright(existing_ids)
        for rec in pw_recs:
            if rec["match_id"] not in existing_ids:
                existing_ids.add(rec["match_id"])
                combined.append(rec)

    if len(combined) != len(existing):
        save_matches_store(combined)

    all_matches = load_matches_store()
    odds_map = fetch_upcoming_odds(upcoming_fixtures=upcoming, refresh=refresh_odds, skip_odds=skip_odds)
    return all_matches, upcoming, odds_map


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync Global Volleyball history & upcoming fixtures.")
    parser.add_argument("--daily", action="store_true", help="Sync current season + upcoming fixtures")
    parser.add_argument("--days-ahead", type=int, default=14)
    parser.add_argument("--skip-odds", action="store_true")
    parser.add_argument("--backfill", action="store_true", help="Run Playwright Show-More backfill")
    args = parser.parse_args()

    matches, upcoming, _ = sync_all_volleyball(
        daily_only=args.daily,
        days_ahead=args.days_ahead,
        skip_odds=args.skip_odds,
        backfill_pw=args.backfill,
    )
    from collections import Counter
    by_lg = Counter(m["league"] for m in matches)
    d_min = min((m["match_date"] for m in matches), default="-")
    d_max = max((m["match_date"] for m in matches), default="-")
    print(f"Volleyball Archive: {len(matches)} Bo5 matches ({d_min}..{d_max}) across {len(by_lg)} leagues")
    print(f"Upcoming ({args.days_ahead}d): {len(upcoming)} fixtures")
    for lg, cnt in sorted(by_lg.items()):
        print(f"  {lg:24s}: {cnt:4d}")


if __name__ == "__main__":
    main()
