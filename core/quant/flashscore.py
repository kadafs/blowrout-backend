"""
core/quant/flashscore.py
========================
Browser-free Flashscore `cjs.initialFeeds` extractor and generic block parser.

Reuses the exact Flashscore SA/AA chunk format proven in `hockey/fetch_hockey.py`
(`AA`=id, `AD`=unix_ts, `AE`=home, `AF`=away, `AG/AH`=final, `AB`=status, `AC`=substatus,
`BA..BJ`=period/half/set scores, `ER`=round/stage) so Handball, Volleyball, Rugby,
Water Polo, and Futsal can ingest daily results + upcoming fixtures without headless browsers.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

FLASHSCORE_BASE = "https://www.flashscore.com"
_DEFAULT_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

_PERIOD_PAIRS: tuple[tuple[str, str], ...] = (
    ("BA", "BB"),
    ("BC", "BD"),
    ("BE", "BF"),
    ("BG", "BH"),
    ("BI", "BJ"),
)


def make_flashscore_session(retries: int = 3) -> requests.Session:
    sess = requests.Session()
    retry = Retry(
        total=retries,
        backoff_factor=0.6,
        status_forcelist=(429, 500, 502, 503, 504),
    )
    adapter = HTTPAdapter(max_retries=retry)
    sess.mount("https://", adapter)
    sess.mount("http://", adapter)
    sess.headers["User-Agent"] = _DEFAULT_UA
    return sess


def fs_int(body: str, key: str, default: int | None = None) -> int | None:
    m = re.search(rf"¬{re.escape(key)}÷(-?\d+)", body)
    return int(m.group(1)) if m else default


def fs_str(body: str, key: str, default: str = "") -> str:
    m = re.search(rf"(?:^|¬){re.escape(key)}÷([^¬]+)", body)
    return m.group(1).strip() if m else default


def extract_initial_fs_feeds(html: str) -> tuple[list[str], list[str]]:
    res_m = re.search(r"cjs\.initialFeeds\['results'\].*?data:\s*`([^`]+)`", html, re.S)
    fix_m = re.search(r"cjs\.initialFeeds\['fixtures'\].*?data:\s*`([^`]+)`", html, re.S)
    return ([res_m.group(1)] if res_m else []), ([fix_m.group(1)] if fix_m else [])


def _extract_periods(block: str) -> list[tuple[int, int]]:
    periods: list[tuple[int, int]] = []
    for k_h, k_a in _PERIOD_PAIRS:
        ph = fs_int(block, k_h)
        pa = fs_int(block, k_a)
        if ph is not None and pa is not None:
            periods.append((ph, pa))
    return periods


def parse_flashscore_chunks(
    results_chunks: list[str],
    fixtures_chunks: list[str],
    league_name: str,
    country: str,
    *,
    existing_ids: set[str] | None = None,
    days_ahead: int = 4,
    id_prefix: str = "fs",
    skip_keywords: tuple[str, ...] = ("pre-season", "friendly", "all-star"),
    playoff_keywords: tuple[str, ...] = ("play off", "playoff", "quarter", "semi", "final", "relegation", "play out"),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse Flashscore delimited chunks into normalized finished matches and upcoming fixtures."""
    seen_existing = existing_ids or set()
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    max_fut_utc = (datetime.now(timezone.utc) + timedelta(days=days_ahead)).strftime("%Y-%m-%d")
    now_ts = datetime.now(timezone.utc).timestamp()

    finished: list[dict[str, Any]] = []
    upcoming: list[dict[str, Any]] = []
    seen_fin: set[str] = set()
    seen_fut: set[str] = set()

    for raw in results_chunks:
        for block in re.split(r"~(?=AA÷)", raw):
            if "AA÷" not in block:
                continue
            fs_id = fs_str(block, "AA")
            ts = fs_int(block, "AD")
            h_name = fs_str(block, "AE")
            a_name = fs_str(block, "AF")
            ab = fs_str(block, "AB")
            ac = fs_str(block, "AC")
            er = fs_str(block, "ER").lower()
            if not (fs_id and ts and h_name and a_name):
                continue
            if any(k in er for k in skip_keywords):
                continue
            if ab != "3":
                continue

            final_h = fs_int(block, "AG")
            final_a = fs_int(block, "AH")
            if final_h is None or final_a is None:
                continue

            mid = f"{id_prefix}_{league_name.lower()}_{fs_id}"
            if mid in seen_existing or mid in seen_fin:
                continue

            dt = datetime.fromtimestamp(ts, timezone.utc)
            seen_fin.add(mid)
            finished.append({
                "match_id": mid,
                "source_id": fs_id,
                "league": league_name,
                "country": country,
                "game_type": "PO" if any(k in er for k in playoff_keywords) else "REG",
                "round": fs_str(block, "ER"),
                "date": dt.strftime("%Y-%m-%d"),
                "start_time_utc": dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "status": "FINAL",
                "status_code": ac,
                "home_team": h_name,
                "away_team": a_name,
                "home_score": int(final_h),
                "away_score": int(final_a),
                "periods": _extract_periods(block),
            })

    for raw in fixtures_chunks:
        for block in re.split(r"~(?=AA÷)", raw):
            if "AA÷" not in block:
                continue
            fs_id = fs_str(block, "AA")
            ts = fs_int(block, "AD")
            h_name = fs_str(block, "AE")
            a_name = fs_str(block, "AF")
            ab = fs_str(block, "AB")
            er = fs_str(block, "ER").lower()
            if not (fs_id and ts and h_name and a_name):
                continue
            if any(k in er for k in skip_keywords):
                continue
            if ab != "1":
                continue
            if ts < now_ts - 3600:
                continue

            dt = datetime.fromtimestamp(ts, timezone.utc)
            m_date = dt.strftime("%Y-%m-%d")
            if m_date < today_utc or m_date > max_fut_utc:
                continue

            mid = f"{id_prefix}_{league_name.lower()}_{fs_id}"
            if mid in seen_fut:
                continue
            seen_fut.add(mid)
            upcoming.append({
                "match_id": mid,
                "source_id": fs_id,
                "league": league_name,
                "country": country,
                "game_type": "PO" if any(k in er for k in playoff_keywords) else "REG",
                "round": fs_str(block, "ER"),
                "date": m_date,
                "start_time_utc": dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "status": "FUT",
                "home_team": h_name,
                "away_team": a_name,
            })

    upcoming.sort(key=lambda u: (u["start_time_utc"], u["match_id"]))
    return finished, upcoming


def fetch_flashscore_http(
    path: str,
    league_name: str,
    country: str,
    *,
    existing_ids: set[str] | None = None,
    archive_slugs: tuple[str, ...] = (),
    days_ahead: int = 4,
    id_prefix: str = "fs",
    include_fixtures: bool = True,
    session: requests.Session | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Fetch Flashscore results + optional fixtures pages via HTTP initialFeeds.
    Example `path`: '/handball/germany/bundesliga/' or '/volleyball/italy/superlega/'.
    """
    sess = session or make_flashscore_session()
    clean_path = "/" + path.strip("/") + "/"
    res_chunks: list[str] = []
    fix_chunks: list[str] = []

    res_urls = [f"{FLASHSCORE_BASE}{clean_path}results/"]
    base_dir = clean_path.rsplit("/", 2)[0]
    for arch in archive_slugs:
        res_urls.append(f"{FLASHSCORE_BASE}{base_dir}/{arch}/results/")

    for url in res_urls:
        try:
            r = sess.get(url, timeout=15)
            if r.status_code == 200:
                rc, fc = extract_initial_fs_feeds(r.text)
                res_chunks.extend(rc)
                fix_chunks.extend(fc)
        except Exception:
            continue

    if include_fixtures:
        try:
            r_fix = sess.get(f"{FLASHSCORE_BASE}{clean_path}fixtures/", timeout=15)
            if r_fix.status_code == 200:
                _, fc = extract_initial_fs_feeds(r_fix.text)
                fix_chunks.extend(fc)
        except Exception:
            pass

    return parse_flashscore_chunks(
        res_chunks,
        fix_chunks,
        league_name,
        country,
        existing_ids=existing_ids,
        days_ahead=days_ahead,
        id_prefix=id_prefix,
    )
