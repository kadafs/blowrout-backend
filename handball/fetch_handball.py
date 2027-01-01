"""
handball/fetch_handball.py
==========================
Multi-Season Data Collector & Live Odds Client for European Team Handball.

History & Fixtures (0 paid API calls):
  - Flashscore pure HTTP `cjs.initialFeeds` via `core.quant.flashscore` for current + archive seasons
  - Optional local Playwright `--backfill` (Show More XHR capture) for complete full-season archives

Live Sportsbook Odds:
  - TheOddsAPI (`handball_germany_bundesliga` when active, daily cached)
  - API-Sports Handball Free (`100 req/day`, used strictly on active today/tomorrow fixtures with cache)
  - Preserves `manual_odds` pasted via `scripts/inject_manual_odds.py --sport handball`
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import gzip
import json
import os
from pathlib import Path
import re
import statistics
import sys
from typing import Any
import unicodedata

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

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data" / "handball"
JSONL_PATH = DATA_DIR / "handball_matches.jsonl.gz"
ODDS_CACHE_PATH = DATA_DIR / "odds_cache.json"

HANDBALL_LEAGUES: dict[str, dict[str, Any]] = {
    # ── Tier A: Top European Men Domestic & Continental ──
    "BUNDESLIGA": {
        "country": "Germany",
        "gender": "MEN",
        "tier": "A",
        "path": "/handball/germany/bundesliga/",
        "archive_slugs": ("bundesliga-2025-2026", "bundesliga-2024-2025", "bundesliga-2023-2024"),
        "odds_api_key": "handball_germany_bundesliga",
    },
    "BUNDESLIGA_2": {
        "country": "Germany",
        "gender": "MEN",
        "tier": "A",
        "path": "/handball/germany/2-bundesliga/",
        "archive_slugs": ("2-bundesliga-2025-2026", "2-bundesliga-2024-2025", "2-bundesliga-2023-2024"),
    },
    "STARLIGUE": {
        "country": "France",
        "gender": "MEN",
        "tier": "A",
        "path": "/handball/france/starligue/",
        "archive_slugs": ("starligue-2025-2026", "starligue-2024-2025", "starligue-2023-2024"),
    },
    "LIGA_ASOBAL": {
        "country": "Spain",
        "gender": "MEN",
        "tier": "A",
        "path": "/handball/spain/liga-asobal/",
        "archive_slugs": ("liga-asobal-2025-2026", "liga-asobal-2024-2025", "liga-asobal-2023-2024"),
    },
    "DENMARK_HERRE": {
        "country": "Denmark",
        "gender": "MEN",
        "tier": "A",
        "path": "/handball/denmark/herre-handbold-ligaen/",
        "archive_slugs": ("herre-handbold-ligaen-2025-2026", "herre-handbold-ligaen-2024-2025", "herre-handbold-ligaen-2023-2024"),
    },
    "POLAND_SUPERLIGA": {
        "country": "Poland",
        "gender": "MEN",
        "tier": "A",
        "path": "/handball/poland/superliga/",
        "archive_slugs": ("superliga-2025-2026", "superliga-2024-2025", "superliga-2023-2024"),
    },
    "SWEDEN_HANDBOLLSLIGAN": {
        "country": "Sweden",
        "gender": "MEN",
        "tier": "A",
        "path": "/handball/sweden/handbollsligan/",
        "archive_slugs": ("handbollsligan-2025-2026", "handbollsligan-2024-2025", "handbollsligan-2023-2024"),
    },
    "HUNGARY_NBI": {
        "country": "Hungary",
        "gender": "MEN",
        "tier": "A",
        "path": "/handball/hungary/nb-i/",
        "archive_slugs": ("nb-i-2025-2026", "nb-i-2024-2025", "nb-i-2023-2024"),
    },
    "NORWAY_REMA": {
        "country": "Norway",
        "gender": "MEN",
        "tier": "B",
        "path": "/handball/norway/rema-1000-ligaen/",
        "archive_slugs": (),
    },
    "PORTUGAL_ANDEBOL": {
        "country": "Portugal",
        "gender": "MEN",
        "tier": "B",
        "path": "/handball/portugal/andebol-1/",
        "archive_slugs": ("andebol-1-2025-2026", "andebol-1-2024-2025"),
    },
    "CZECH_EXTRALIGA": {
        "country": "Czechia",
        "gender": "MEN",
        "tier": "B",
        "path": "/handball/czech-republic/extraliga/",
        "archive_slugs": ("extraliga-2025-2026", "extraliga-2024-2025"),
    },
    "ROMANIA_LIGA": {
        "country": "Romania",
        "gender": "MEN",
        "tier": "B",
        "path": "/handball/romania/liga-nationala/",
        "archive_slugs": ("liga-nationala-2025-2026", "liga-nationala-2024-2025"),
    },
    "EHF_CL": {
        "country": "Europe",
        "gender": "MEN",
        "tier": "CUP",
        "path": "/handball/europe/champions-league/",
        "archive_slugs": ("champions-league-2025-2026", "champions-league-2024-2025"),
    },
    "EHF_EL": {
        "country": "Europe",
        "gender": "MEN",
        "tier": "CUP",
        "path": "/handball/europe/european-league/",
        "archive_slugs": ("european-league-2025-2026", "european-league-2024-2025"),
    },
    # ── Women's European Top Leagues & EHF CL Women ──
    "GERMANY_WOMEN": {
        "country": "Germany",
        "gender": "WOMEN",
        "tier": "WOMEN",
        "path": "/handball/germany/1-bundesliga-women/",
        "archive_slugs": ("1-bundesliga-women-2025-2026", "1-bundesliga-women-2024-2025", "1-bundesliga-women-2023-2024"),
    },
    "FRANCE_WOMEN": {
        "country": "France",
        "gender": "WOMEN",
        "tier": "WOMEN",
        "path": "/handball/france/division-1-women/",
        "archive_slugs": ("division-1-women-2025-2026", "division-1-women-2024-2025", "division-1-women-2023-2024"),
    },
    "DENMARK_WOMEN": {
        "country": "Denmark",
        "gender": "WOMEN",
        "tier": "WOMEN",
        "path": "/handball/denmark/kvindeligaen-women/",
        "archive_slugs": ("kvindeligaen-women-2025-2026", "kvindeligaen-women-2024-2025", "kvindeligaen-women-2023-2024"),
    },
    "HUNGARY_WOMEN": {
        "country": "Hungary",
        "gender": "WOMEN",
        "tier": "WOMEN",
        "path": "/handball/hungary/nb-i-women/",
        "archive_slugs": ("nb-i-women-2025-2026", "nb-i-women-2024-2025", "nb-i-women-2023-2024"),
    },
    "SWEDEN_WOMEN": {
        "country": "Sweden",
        "gender": "WOMEN",
        "tier": "WOMEN",
        "path": "/handball/sweden/handbollsligan-women/",
        "archive_slugs": ("handbollsligan-women-2025-2026", "handbollsligan-women-2024-2025"),
    },
    "NORWAY_WOMEN": {
        "country": "Norway",
        "gender": "WOMEN",
        "tier": "WOMEN",
        "path": "/handball/norway/rema-1000-ligaen-women/",
        "archive_slugs": (),
    },
    "EHF_CL_WOMEN": {
        "country": "Europe",
        "gender": "WOMEN",
        "tier": "CUP_W",
        "path": "/handball/europe/champions-league-women/",
        "archive_slugs": ("champions-league-women-2025-2026", "champions-league-women-2024-2025"),
    },
}

PREFERRED_BOOKS = [
    "pinnacle",
    "bet365",
    "onexbet",
    "marathonbet",
    "betfair",
    "betano",
    "williamhill",
    "unibet",
    "unibet_fr",
    "betclic_fr",
]

TEAM_ALIASES = {
    "thw kiel": "kiel",
    "sg flensburg handewitt": "flensburg handewitt",
    "flensburg h": "flensburg handewitt",
    "fuchse berlin": "berlin",
    "sc magdeburg": "magdeburg",
    "rhein neckar lowen": "rhein neckar",
    "mt melsungen": "melsungen",
    "tsv hannover burgdorf": "hannover burgdorf",
    "vfl gummersbach": "gummersbach",
    "hsgs wetzlar": "wetzlar",
    "tbv lemgo lippe": "lemgo",
    "paris sg": "psg",
    "paris saint germain": "psg",
    "hbc nantes": "nantes",
    "montpellier hb": "montpellier",
    "fc barcelona": "barcelona",
    "barca": "barcelona",
    "aalborg handbold": "aalborg",
    "gog handbold": "gog",
    "veszprem hc": "veszprem",
    "one veszprem": "veszprem",
    "pick szeged": "szeged",
    "industra kielce": "kielce",
    "industria kielce": "kielce",
    "wisla plock": "wisla plock",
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
        sy = yr if mo >= 7 else yr - 1
        return f"{sy}-{str(sy + 1)[2:]}"
    except Exception:
        return "2026-27"


def _to_handball_record(raw: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any] | None:
    periods = raw.get("periods") or []
    fh = int(raw["home_score"])
    fa = int(raw["away_score"])
    if fh <= 0 or fa <= 0:
        return None
    if len(periods) >= 2:
        h1_h, h1_a = int(periods[0][0]), int(periods[0][1])
        h2_h, h2_a = int(periods[1][0]), int(periods[1][1])
        # Extra time in cup ties may sit in period 3; regulation goals = 1H + 2H
        reg_h = h1_h + h2_h
        reg_a = h1_a + h2_a
        has_halves = True
    else:
        h1_h = h1_a = h2_h = h2_a = 0
        reg_h, reg_a = fh, fa
        has_halves = False

    sc = str(raw.get("status_code") or "3")
    outcome_type = "PEN" if sc == "11" else ("ET" if sc == "10" else "REG")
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
        "outcome_type": outcome_type,
        "has_halves": has_halves,
        "home": {
            "team": raw["home_team"],
            "team_name": raw["home_team"],
            "final_goals": fh,
            "reg_goals": reg_h,
            "h1_goals": h1_h,
            "h2_goals": h2_h,
        },
        "away": {
            "team": raw["away_team"],
            "team_name": raw["away_team"],
            "final_goals": fa,
            "reg_goals": reg_a,
            "h1_goals": h1_a,
            "h2_goals": h2_a,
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
    days_ahead: int = 7,
    include_archives: bool = True,
    max_workers: int = 6,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Fetch current (+ optional archive seasons) finished & upcoming matches via pure HTTP."""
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
            id_prefix="hb",
            include_fixtures=True,
            session=sess,
        )
        converted = []
        for raw in fin_raw:
            rec = _to_handball_record(raw, cfg)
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
        for fin_list, fut_list in pool.map(_fetch_one, HANDBALL_LEAGUES.items()):
            new_records.extend(fin_list)
            upcoming_all.extend(fut_list)

    upcoming_all.sort(key=lambda u: (u.get("start_time_utc", ""), u.get("league", ""), u.get("match_id", "")))
    return new_records, upcoming_all


def backfill_flashscore_playwright(
    existing_ids: set[str],
    max_clicks_per_page: int = 10,
    leagues: list[str] | None = None,
) -> list[dict[str, Any]]:
    """
    Optional local full-season Playwright backfill capturing Flashscore `Show more` XHR feeds.
    """
    from playwright.sync_api import sync_playwright

    target_lgs = leagues or list(HANDBALL_LEAGUES.keys())
    all_new: list[dict[str, Any]] = []
    seen_ids = set(existing_ids)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
        page = context.new_page()

        for lg in target_lgs:
            cfg = HANDBALL_LEAGUES[lg]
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
                    try:
                        cb = page.locator("button#onetrust-accept-btn-handler")
                        if cb.count() > 0 and cb.is_visible(timeout=700):
                            cb.click()
                    except Exception:
                        pass
                    for _ in range(max_clicks_per_page):
                        btn = page.locator('a.event__more, [data-testid="wcl-buttonLink"]:has-text("Show more")').first
                        if btn.count() > 0 and btn.is_visible(timeout=1500):
                            btn.click()
                            page.wait_for_timeout(850)
                        else:
                            break
                except Exception as exc:
                    print(f"  [!] Playwright backfill warning on {lg} ({purl}): {exc}")

            page.remove_listener("response", _on_resp)
            fin_raw, _ = parse_flashscore_chunks(res_chunks + xhr_chunks, [], lg, cfg["country"], existing_ids=seen_ids, id_prefix="hb")
            added = 0
            for raw in fin_raw:
                rec = _to_handball_record(raw, cfg)
                if rec and rec["match_id"] not in seen_ids:
                    seen_ids.add(rec["match_id"])
                    all_new.append(rec)
                    added += 1
            print(f"  Backfilled {lg:20s}: +{added} matches (total={len(all_new)})", flush=True)

        context.close()
        browser.close()

    return all_new


def _make_api_session() -> requests.Session:
    s = requests.Session()
    retry = Retry(total=2, backoff_factor=0.5, status_forcelist=(429, 500, 502, 503, 504))
    s.mount("https://", HTTPAdapter(max_retries=retry))
    return s


def _extract_odds_api_consensus(event: dict[str, Any]) -> dict[str, Any]:
    books = event.get("bookmakers") or []
    home_team = event.get("home_team", "")
    away_team = event.get("away_team", "")

    def _prio(b: dict[str, Any]) -> int:
        k = (b.get("key") or "").lower()
        return PREFERRED_BOOKS.index(k) if k in PREFERRED_BOOKS else 999

    sorted_books = sorted(books, key=_prio)
    h2h_quotes: list[dict[str, Any]] = []
    totals_by_line: dict[float, list[dict[str, Any]]] = {}
    spreads_by_line: dict[float, list[dict[str, Any]]] = {}

    for bk in sorted_books:
        bkey = bk.get("key") or "unknown"
        for mkt in bk.get("markets") or []:
            mk = mkt.get("key")
            outs = mkt.get("outcomes") or []
            if mk == "h2h":
                h_odd = a_odd = d_odd = None
                for o in outs:
                    if o.get("name") == home_team:
                        h_odd = o.get("price")
                    elif o.get("name") == away_team:
                        a_odd = o.get("price")
                    elif str(o.get("name") or "").lower() == "draw":
                        d_odd = o.get("price")
                if h_odd and a_odd:
                    q = {"book": bkey, "odds": [h_odd, d_odd, a_odd] if d_odd else [h_odd, a_odd], "three_way": bool(d_odd)}
                    h2h_quotes.append(q)
            elif mk == "totals":
                by_pt: dict[float, dict[str, float]] = {}
                for o in outs:
                    pt = o.get("point")
                    side = str(o.get("name") or "").lower()
                    if pt is not None and o.get("price") and side in ("over", "under"):
                        by_pt.setdefault(float(pt), {})[side] = float(o["price"])
                for pt, pair in by_pt.items():
                    if "over" in pair and "under" in pair:
                        totals_by_line.setdefault(pt, []).append({"book": bkey, "odds": [pair["over"], pair["under"]]})
            elif mk == "spreads":
                h_pair = {}
                for o in outs:
                    if o.get("point") is not None and o.get("price"):
                        if o.get("name") == home_team:
                            h_pair["line"] = float(o["point"])
                            h_pair["home_odd"] = float(o["price"])
                        elif o.get("name") == away_team:
                            h_pair["away_odd"] = float(o["price"])
                if "line" in h_pair and "home_odd" in h_pair and "away_odd" in h_pair:
                    spreads_by_line.setdefault(h_pair["line"], []).append({"book": bkey, "odds": [h_pair["home_odd"], h_pair["away_odd"]]})

    main_tot_line = max(totals_by_line, key=lambda ln: len(totals_by_line[ln])) if totals_by_line else None
    main_sp_line = max(spreads_by_line, key=lambda ln: len(spreads_by_line[ln])) if spreads_by_line else None
    return {
        "source": "the_odds_api",
        "h2h_quotes": h2h_quotes,
        "total_line": main_tot_line,
        "total_quotes": totals_by_line.get(main_tot_line, []) if main_tot_line is not None else [],
        "totals_grid": totals_by_line,
        "spread_line": main_sp_line,
        "spread_quotes": spreads_by_line.get(main_sp_line, []) if main_sp_line is not None else [],
    }


def fetch_upcoming_odds(
    *,
    upcoming_fixtures: list[dict[str, Any]] | None = None,
    refresh: bool = False,
    skip_odds: bool = False,
    cache_hours: float = 2.0,
) -> dict[Any, dict[str, Any]]:
    """
    Fetch upcoming Handball odds from Flashscore Odds Comparison GraphQL (all leagues)
    plus TheOddsAPI (`handball_germany_bundesliga` when active) with disk cache.
    Returns keys indexed by `match_id` (`str`) AND `(league, norm_home, norm_away)`.
    """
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
        fs_by_id = fetch_flashscore_odds_batch(upcoming_fixtures, sport="handball", max_days_out=5)

    events_out: list[dict[str, Any]] = []
    oak = os.getenv("ODDS_API_KEY", "").strip()
    if oak:
        sess = _make_api_session()
        try:
            sp_resp = sess.get("https://api.the-odds-api.com/v4/sports", params={"apiKey": oak}, timeout=12)
            active_keys = {s["key"] for s in (sp_resp.json() if sp_resp.status_code == 200 else []) if s.get("active")}
        except Exception:
            active_keys = set()

        for lg, cfg in HANDBALL_LEAGUES.items():
            okey = cfg.get("odds_api_key")
            if not okey or okey not in active_keys:
                continue
            try:
                r = sess.get(
                    f"https://api.the-odds-api.com/v4/sports/{okey}/odds",
                    params={"apiKey": oak, "regions": "eu,uk,us", "markets": "h2h,spreads,totals", "oddsFormat": "decimal"},
                    timeout=15,
                )
                if r.status_code == 200:
                    for ev in r.json() or []:
                        ev["_league"] = lg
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
        lg = ev.get("_league", "")
        h = normalize_team_name(ev.get("home_team", ""))
        a = normalize_team_name(ev.get("away_team", ""))
        if lg and h and a:
            idx[(lg, h, a)] = _extract_odds_api_consensus(ev)
    return idx


def sync_all_handball(
    *,
    daily_only: bool = False,
    days_ahead: int = 7,
    skip_odds: bool = False,
    refresh_odds: bool = False,
    backfill_pw: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[Any, dict[str, Any]]]:
    existing = load_matches_store()
    existing_ids = {m["match_id"] for m in existing}

    include_arch = (not daily_only) or (len(existing) < 500)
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
    parser = argparse.ArgumentParser(description="Sync European Team Handball history, fixtures & odds.")
    parser.add_argument("--daily", action="store_true", help="Sync current season + upcoming fixtures")
    parser.add_argument("--days-ahead", type=int, default=7)
    parser.add_argument("--skip-odds", action="store_true")
    parser.add_argument("--refresh-odds", action="store_true")
    parser.add_argument("--backfill", action="store_true", help="Run Playwright Show-More full-season backfill")
    args = parser.parse_args()

    matches, upcoming, odds = sync_all_handball(
        daily_only=args.daily,
        days_ahead=args.days_ahead,
        skip_odds=args.skip_odds,
        refresh_odds=args.refresh_odds,
        backfill_pw=args.backfill,
    )
    from collections import Counter
    by_lg = Counter(m["league"] for m in matches)
    with_2h = sum(1 for m in matches if m.get("has_halves"))
    d_min = min((m["match_date"] for m in matches), default="-")
    d_max = max((m["match_date"] for m in matches), default="-")
    print(f"Handball Archive: {len(matches)} matches ({with_2h} with 1H/2H, {d_min}..{d_max}) across {len(by_lg)} leagues")
    print(f"Upcoming ({args.days_ahead}d): {len(upcoming)} fixtures | Cached odds events: {len(odds)}")
    for lg, cnt in sorted(by_lg.items()):
        print(f"  {lg:22s}: {cnt:4d}")


if __name__ == "__main__":
    main()
