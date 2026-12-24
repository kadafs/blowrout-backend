"""
Historical PDC / DartConnect match collector.

Fetches tournament match lists from tv.dartconnect.com/api/event/{event_id}/matches
and enriches every completed match with match counts (Fir9, COD/COO/COE, 180s,
100+/140+/160+, high out) and leg-by-leg play data (starter, hold/break, darts per leg)
from recapv1.dartconnect.com.

Stores results incrementally in data/darts/darts_matches.jsonl and builds a sorted
canonical dataset at data/darts/darts_matches.json.
"""

from __future__ import annotations

import argparse
import concurrent.futures
from datetime import datetime
import gzip
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
import urllib.parse

from bs4 import BeautifulSoup
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data" / "darts"
JSONL_PATH = DATA_DIR / "darts_matches.jsonl"
JSONL_GZ_PATH = DATA_DIR / "darts_matches.jsonl.gz"
JSON_PATH = DATA_DIR / "darts_matches.json"
CATALOG_PATH = DATA_DIR / "events_catalog.json"

TV_BASE = "https://tv.dartconnect.com"
RECAPV1_BASE = "https://recapv1.dartconnect.com"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/html, */*",
    "X-Requested-With": "XMLHttpRequest",
}

_thread_local = threading.local()


def _make_session() -> requests.Session:
    """Create a pooled HTTP session with polite retries."""
    session = requests.Session()
    session.headers.update(HEADERS)
    retry = Retry(
        total=4,
        backoff_factor=0.6,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET", "POST"),
    )
    adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16, max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _get_worker_session() -> requests.Session:
    """Get thread-local pooled HTTP session for recapv1 HTML fetches."""
    if not hasattr(_thread_local, "session"):
        _thread_local.session = _make_session()
    return _thread_local.session


def init_tv_session() -> requests.Session:
    """Initialize tv.dartconnect.com session with XSRF token."""
    session = _make_session()
    resp = session.get(f"{TV_BASE}/events/pdc", timeout=20)
    resp.raise_for_status()
    xsrf = session.cookies.get("XSRF-TOKEN")
    if not xsrf:
        raise RuntimeError("Missing XSRF-TOKEN cookie from tv.dartconnect.com/events/pdc")
    session.headers["X-XSRF-TOKEN"] = urllib.parse.unquote(xsrf)
    return session


def _safe_int(val: Any) -> int | None:
    if val is None:
        return None
    s = str(val).replace(",", "").replace("%", "").strip()
    if not s or s in ("-", "n/a", "N/A"):
        return None
    try:
        return int(float(s))
    except ValueError:
        return None


def _safe_float(val: Any) -> float | None:
    if val is None:
        return None
    s = str(val).replace(",", "").replace("%", "").strip()
    if not s or s in ("-", "n/a", "N/A"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _norm_name(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").replace("\xa0", " ").strip()).lower()


def _last_first_to_first_last(name: str) -> str:
    """Convert 'Morris, Tommy' -> 'Tommy Morris'."""
    name = (name or "").strip()
    if "," in name:
        last, first = name.split(",", 1)
        return re.sub(r"\s+", " ", f"{first.strip()} {last.strip()}").strip()
    return name


def _match_player_side(label: str, home_full: str, away_full: str) -> str | None:
    """Resolve an HTML table player cell back to 'home' or 'away' cleanly."""
    norm = _norm_name(label)
    if not norm:
        return None

    h_lf = _norm_name(home_full)
    a_lf = _norm_name(away_full)
    h_fl = _norm_name(_last_first_to_first_last(home_full))
    a_fl = _norm_name(_last_first_to_first_last(away_full))

    if norm in (h_lf, h_fl):
        return "home"
    if norm in (a_lf, a_fl):
        return "away"

    # Token-sorted exact fallback (handles minor middle names / spacing)
    norm_tokens = sorted(norm.replace(",", "").split())
    h_tokens = sorted(h_lf.replace(",", "").split())
    a_tokens = sorted(a_lf.replace(",", "").split())
    if norm_tokens == h_tokens and norm_tokens != a_tokens:
        return "home"
    if norm_tokens == a_tokens and norm_tokens != h_tokens:
        return "away"

    # Surname fallback only when surnames differ
    h_last = _norm_name(home_full.split(",", 1)[0])
    a_last = _norm_name(away_full.split(",", 1)[0])
    if h_last != a_last:
        if norm == h_last:
            return "home"
        if norm == a_last:
            return "away"
    return None


def _expand_row_cells(tr) -> list[str]:
    """Extract cell texts from a <tr>, expanding colspan so indices align."""
    cells: list[str] = []
    for cell in tr.find_all(["th", "td"]):
        txt = cell.get_text(" ", strip=True).replace("\xa0", " ").strip()
        span = 1
        colspan = cell.get("colspan")
        if colspan and str(colspan).isdigit():
            span = max(1, int(colspan))
        cells.append(txt)
        for _ in range(span - 1):
            cells.append("")
    return cells


def _parse_dc_date_time(date_str: str | None, time_str: str | None) -> tuple[str | None, str | None]:
    """
    Parse header date ('Thu, 11-5-26' -> '2026-11-05') and start time ('6:22 PM' -> '18:22:00').
    Note: DartConnect uses US M-D-YY format on recapv1 matchHeaderStats.
    """
    iso_date: str | None = None
    iso_dt: str | None = None
    if date_str:
        # e.g. 'Thu, 11-5-26' or '11-5-26'
        m = re.search(r"(\d{1,2})-(\d{1,2})-(\d{2,4})", date_str)
        if m:
            month, day, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if year < 100:
                year += 2000
            try:
                dt = datetime(year, month, day)
                iso_date = dt.strftime("%Y-%m-%d")
            except ValueError:
                pass
    if iso_date and time_str:
        m_t = re.search(r"(\d{1,2}:\d{2}\s*[AP]M)", time_str, re.I)
        if m_t:
            try:
                t_obj = datetime.strptime(m_t.group(1).upper().replace("  ", " "), "%I:%M %p")
                iso_dt = f"{iso_date} {t_obj.strftime('%H:%M:%S')}"
            except ValueError:
                iso_dt = f"{iso_date} 00:00:00"
    elif iso_date:
        iso_dt = f"{iso_date} 00:00:00"
    return iso_date, iso_dt


def _empty_player_stats() -> dict[str, Any]:
    return {
        "fir9": None,
        "afin": None,
        "cod": None,
        "coo": None,
        "coe": None,
        "coa": None,
        "co_pct": None,
        "high_out": None,
        "do_60_99": 0,
        "do_100_139": 0,
        "do_140_plus": 0,
        "co_100_plus": 0,
        "high_turn": None,
        "points_01": None,
        "darts_01": None,
        "ppr_01": None,
        "tons_100_119": 0,
        "tons_120_139": 0,
        "tons_140_159": 0,
        "tons_160_179": 0,
        "c180": 0,
        "tons_95_plus_count": 0,
        "tons_100_plus_count": 0,
        "legs_started": 0,
        "legs_won_on_throw": 0,
        "legs_against_throw": 0,
        "legs_broken": 0,
        "hold_pct": None,
        "break_pct": None,
        "avg_win_darts": None,
        "legs_won_le15": 0,
        "legs_won_le12": 0,
    }


def parse_counts_html(html: str, home_full: str, away_full: str) -> dict[str, Any]:
    """Parse recapv1 counts HTML for match timestamp + precomputed scoring/checkout stats."""
    soup = BeautifulSoup(html, "lxml")
    meta: dict[str, Any] = {
        "match_date": None,
        "match_datetime": None,
        "start_time": None,
        "end_time": None,
        "game_time": None,
        "total_games": None,
        "total_darts": None,
        "der_pct": None,
        "event_header": None,
    }
    stats = {"home": _empty_player_stats(), "away": _empty_player_stats()}

    # 1. Header stats table
    hdr_tbl = soup.find("table", class_="matchHeaderStats")
    if hdr_tbl:
        raw_date = None
        raw_start = None
        for row_idx, tr in enumerate(hdr_tbl.find_all("tr")):
            cells = _expand_row_cells(tr)
            if row_idx == 0 and cells:
                meta["event_header"] = cells[0]
                continue
            for idx, val in enumerate(cells):
                if val.endswith(":") and idx + 1 < len(cells):
                    key = val[:-1].strip().lower()
                    nxt = cells[idx + 1]
                    if key == "date":
                        raw_date = nxt
                    elif key == "start":
                        raw_start = nxt
                    elif key == "end":
                        meta["end_time"] = nxt
                    elif key == "game time":
                        meta["game_time"] = nxt
                    elif key == "games":
                        meta["total_games"] = _safe_int(nxt)
                    elif key == "darts":
                        meta["total_darts"] = _safe_int(nxt)
                    elif key == "der":
                        meta["der_pct"] = _safe_float(nxt)
        meta["start_time"] = raw_start
        iso_date, iso_dt = _parse_dc_date_time(raw_date, raw_start)
        meta["match_date"] = iso_date
        meta["match_datetime"] = iso_dt

    # 2. Match summary borderTable (Points / Darts / PPR)
    for btbl in soup.find_all("table", class_="borderTable"):
        if btbl.find("table") is not None:
            continue
        rows = [_expand_row_cells(tr) for tr in btbl.find_all("tr")]
        # Find header row with Score / Points / Darts / PPR
        pts_idx = darts_idx = ppr_idx = None
        for r in rows:
            if "Points" in r and "Darts" in r and "PPR" in r:
                pts_idx = r.index("Points")
                darts_idx = r.index("Darts")
                ppr_idx = r.index("PPR")
                continue
            if pts_idx is not None and r and r[0] and "All Games" not in r[0]:
                side = _match_player_side(r[0], home_full, away_full)
                if side:
                    stats[side]["points_01"] = _safe_int(r[pts_idx]) if pts_idx < len(r) else None
                    stats[side]["darts_01"] = _safe_int(r[darts_idx]) if darts_idx < len(r) else None
                    stats[side]["ppr_01"] = _safe_float(r[ppr_idx]) if ppr_idx < len(r) else None

    # 3. Non-nested game-summary-data tables
    for tbl in soup.find_all("table", class_="game-summary-data"):
        if tbl.find("table") is not None:
            continue
        rows = [_expand_row_cells(tr) for tr in tbl.find_all("tr")]
        if not rows:
            continue

        joined_top = " | ".join(rows[0] + (rows[1] if len(rows) > 1 else []))

        # A) High Double-Outs table
        if "60+ Double-Outs" in rows[0]:
            hdr = rows[1] if len(rows) > 1 else []
            high_idx = hdr.index("High") if "High" in hdr else 1
            i60 = hdr.index("60-99") if "60-99" in hdr else 3
            i100 = hdr.index("100-139") if "100-139" in hdr else 4
            i140 = hdr.index("140+") if "140+" in hdr else 5
            for r in rows[2:]:
                if not r or not r[0]:
                    continue
                side = _match_player_side(r[0], home_full, away_full)
                if side:
                    if high_idx < len(r):
                        stats[side]["high_out"] = _safe_int(r[high_idx])
                    d60 = (_safe_int(r[i60]) or 0) if i60 < len(r) else 0
                    d100 = (_safe_int(r[i100]) or 0) if i100 < len(r) else 0
                    d140 = (_safe_int(r[i140]) or 0) if i140 < len(r) else 0
                    stats[side]["do_60_99"] = d60
                    stats[side]["do_100_139"] = d100
                    stats[side]["do_140_plus"] = d140
                    stats[side]["co_100_plus"] = d100 + d140
            continue

        # B) Check Out Performance / Fir9 / COE table
        if "Fir9" in joined_top and "COE" in joined_top:
            hdr_row_idx = next((i for i, r in enumerate(rows) if "Fir9" in r), None)
            if hdr_row_idx is None:
                continue
            hdr = rows[hdr_row_idx]
            col_map = {h: idx for idx, h in enumerate(hdr) if h and h != "&nbsp"}
            # Handle duplicate 'COD' header (first in Opportunity Tracking, second in Attempt Tracking)
            cod_indices = [idx for idx, h in enumerate(hdr) if h == "COD"]
            for r in rows[hdr_row_idx + 1:]:
                if not r or not r[0]:
                    continue
                side = _match_player_side(r[0], home_full, away_full)
                if not side:
                    continue
                if "Fir9" in col_map and col_map["Fir9"] < len(r):
                    stats[side]["fir9"] = _safe_float(r[col_map["Fir9"]])
                if "AFin" in col_map and col_map["AFin"] < len(r):
                    stats[side]["afin"] = _safe_float(r[col_map["AFin"]])
                if cod_indices and cod_indices[0] < len(r):
                    stats[side]["cod"] = _safe_int(r[cod_indices[0]])
                if "COO" in col_map and col_map["COO"] < len(r):
                    stats[side]["coo"] = _safe_int(r[col_map["COO"]])
                if "COE" in col_map and col_map["COE"] < len(r):
                    stats[side]["coe"] = _safe_float(r[col_map["COE"]])
                if "COA" in col_map and col_map["COA"] < len(r):
                    stats[side]["coa"] = _safe_int(r[col_map["COA"]])
                if "CO%" in col_map and col_map["CO%"] < len(r):
                    stats[side]["co_pct"] = _safe_float(r[col_map["CO%"]])
            continue

        # C) 100+ and 95+ Turn Brackets table
        if "100-119" in rows[0] and "180" in rows[0]:
            mode = "100+"
            col_map_100 = {h: idx for idx, h in enumerate(rows[0]) if h}
            col_map_95: dict[str, int] = {}
            for r in rows[1:]:
                if not any(r):
                    continue
                if "'01 95+ Turns" in r:
                    mode = "95+"
                    continue
                if "95-113" in r:
                    mode = "95+"
                    col_map_95 = {h: idx for idx, h in enumerate(r) if h}
                    continue
                side = _match_player_side(r[0], home_full, away_full) if r[0] else None
                if not side:
                    continue
                if mode == "100+":
                    stats[side]["tons_100_plus_count"] = _safe_int(r[col_map_100["Count"]]) or 0
                    stats[side]["high_turn"] = _safe_int(r[col_map_100["High Turn"]])
                    stats[side]["tons_100_119"] = _safe_int(r[col_map_100["100-119"]]) or 0
                    stats[side]["tons_120_139"] = _safe_int(r[col_map_100["120-139"]]) or 0
                    stats[side]["tons_140_159"] = _safe_int(r[col_map_100["140-159"]]) or 0
                    stats[side]["tons_160_179"] = _safe_int(r[col_map_100["160-179"]]) or 0
                    stats[side]["c180"] = _safe_int(r[col_map_100["180"]]) or 0
                elif mode == "95+" and "Count" in col_map_95:
                    stats[side]["tons_95_plus_count"] = _safe_int(r[col_map_95["Count"]]) or 0

    return {"meta": meta, "stats": stats}


def parse_players_html(html: str, home_full: str, away_full: str) -> dict[str, Any]:
    """Parse recapv1 players HTML for leg-by-leg starter (hold/break) and darts per won leg."""
    soup = BeautifulSoup(html, "lxml")
    leg_summary = {
        "home": {
            "legs_started": 0,
            "legs_won_on_throw": 0,
            "legs_against_throw": 0,
            "legs_broken": 0,
            "win_darts": [],
            "legs_won_le15": 0,
            "legs_won_le12": 0,
        },
        "away": {
            "legs_started": 0,
            "legs_won_on_throw": 0,
            "legs_against_throw": 0,
            "legs_broken": 0,
            "win_darts": [],
            "legs_won_le15": 0,
            "legs_won_le12": 0,
        },
        "first_starter": None,
        "legs_parsed": 0,
    }

    tbl = soup.find("table", class_="playerPref")
    if not tbl:
        return leg_summary

    rows = [_expand_row_cells(tr) for tr in tbl.find_all("tr")]
    if not rows:
        return leg_summary

    hdr = rows[0]
    col_idx = {h: idx for idx, h in enumerate(hdr) if h and h != "&nbsp"}
    # Ensure Player, C, T, WA, DT columns exist cleanly
    p_col = col_idx.get("Player", 2)
    c_col = col_idx.get("C", 3)
    t_col = col_idx.get("T", 8)
    wa_col = col_idx.get("WA", 9)
    dt_col = col_idx.get("DT", 15)

    current_leg_id = None
    current_game_type = None
    legs_grouped: list[tuple[str, list[tuple[str, bool, bool, int | None]]]] = []

    for r in rows[1:]:
        if len(r) <= p_col:
            continue
        leg_cell = r[0].strip()
        game_cell = r[1].strip() if len(r) > 1 else ""
        if re.match(r"^\d+\.\d+$", leg_cell):
            current_leg_id = leg_cell
            current_game_type = game_cell
            legs_grouped.append((current_leg_id, []))
        if not current_leg_id or not (current_game_type or "").startswith("501"):
            continue
        player_name = r[p_col].strip()
        side = _match_player_side(player_name, home_full, away_full)
        if not side:
            continue
        starter_flag = (r[c_col].strip().upper() == "S") or (r[t_col].strip() == "1")
        won_flag = r[wa_col].strip().upper() == "W"
        dt_val = _safe_int(r[dt_col]) if dt_col < len(r) else None
        if legs_grouped:
            legs_grouped[-1][1].append((side, starter_flag, won_flag, dt_val))

    for leg_idx, (_leg_id, entries) in enumerate(legs_grouped):
        if len(entries) != 2:
            continue
        leg_summary["legs_parsed"] += 1
        starter_side = next((side for side, is_s, _, _ in entries if is_s), None)
        if leg_idx == 0 and starter_side:
            leg_summary["first_starter"] = starter_side

        for side, is_s, is_w, dt_val in entries:
            sdict = leg_summary[side]
            if starter_side is not None:
                if is_s:
                    sdict["legs_started"] += 1
                    if is_w:
                        sdict["legs_won_on_throw"] += 1
                else:
                    sdict["legs_against_throw"] += 1
                    if is_w:
                        sdict["legs_broken"] += 1
            if is_w and dt_val is not None:
                sdict["win_darts"].append(dt_val)
                if dt_val <= 15:
                    sdict["legs_won_le15"] += 1
                if dt_val <= 12:
                    sdict["legs_won_le12"] += 1

    return leg_summary


def _infer_event_group(event_id: str) -> str:
    if event_id.startswith("pdcpc"):
        return "players-championship"
    if event_id.startswith("pdceutcq"):
        return "euro-tour-qualifier"
    if any(event_id.startswith(p) for p in ("pdcgsodtchq", "pdcwcpdpaq", "pdcworldmasters")):
        return "pdc-major-qualifier"
    if event_id.startswith("pdcct"):
        return "challenge-tour"
    if event_id.startswith("pdcdt"):
        return "development-tour"
    return "pdc-other"


def fetch_event_catalog(session: requests.Session, extra_series: list[str] | None = None) -> list[dict[str, Any]]:
    """
    Discover DartConnect PDC events across series (Players Championship 2025/2026,
    Euro Tour Card Qualifiers, Challenge Tour, Archive majors/qualifiers).
    """
    events_by_id: dict[str, dict[str, Any]] = {}

    # 1. Official PDC groups currently listed on tv.dartconnect.com/events/pdc
    groups = ["players-championship", "challenge-tour", "development-tour", "womens-series"]
    for grp in groups:
        resp = session.post(f"{TV_BASE}/api/events/pdc/group", json={"group": grp}, timeout=20)
        if resp.status_code != 200:
            continue
        data = resp.json()
        for bucket in ("liveEvents", "recentEvents", "archivedEvents"):
            for ev in data.get(bucket) or []:
                eid = ev.get("id")
                if not eid:
                    continue
                events_by_id[eid] = {
                    "event_id": eid,
                    "group": grp,
                    "start_date": (ev.get("start_date") or "")[:10] or None,
                    "event_name": ev.get("event_name") or ev.get("title") or eid,
                }

    # 2. Historical Players Championship & Euro Tour Card Qualifier series
    for series in extra_series or []:
        if series.startswith("pdcpc"):
            # Probe event numbers sequentially; stop after 2 consecutive 404s past 30
            misses = 0
            for idx in range(1, 40):
                eid = f"{series}e{idx:02d}"
                if eid in events_by_id:
                    continue
                r = session.post(f"{TV_BASE}/api/event/{eid}/matches", json={}, timeout=12)
                if r.status_code == 200:
                    misses = 0
                    payload = r.json().get("payload") or {}
                    ev_meta = (payload.get("events") or [{}])[0]
                    events_by_id[eid] = {
                        "event_id": eid,
                        "group": "players-championship",
                        "start_date": (ev_meta.get("start_date") or "")[:10] or None,
                        "event_name": ev_meta.get("event_label") or eid,
                    }
                else:
                    misses += 1
                    if idx >= 30 and misses >= 2:
                        break
        elif series.startswith("pdceutcq"):
            misses = 0
            for idx in range(1, 20):
                eid = f"{series}et{idx:02d}"
                if eid in events_by_id:
                    continue
                r = session.post(f"{TV_BASE}/api/event/{eid}/matches", json={}, timeout=12)
                if r.status_code == 200:
                    misses = 0
                    payload = r.json().get("payload") or {}
                    ev_meta = (payload.get("events") or [{}])[0]
                    events_by_id[eid] = {
                        "event_id": eid,
                        "group": "euro-tour-qualifier",
                        "start_date": (ev_meta.get("start_date") or "")[:10] or None,
                        "event_name": ev_meta.get("event_label") or eid,
                    }
                else:
                    misses += 1
                    if idx >= 13 and misses >= 2:
                        break

    # Sort events chronologically where known, else by event_id
    catalog = sorted(
        events_by_id.values(),
        key=lambda e: (e.get("start_date") or "0000-00-00", e["event_id"]),
    )
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CATALOG_PATH.write_text(json.dumps(catalog, indent=2), encoding="utf-8")
    return catalog


def fetch_upcoming_matches(session: requests.Session, event_id: str) -> list[dict[str, Any]]:
    """Fetch upcoming/scheduled unplayed matches from /api/event/{event_id}/matches."""
    resp = session.post(f"{TV_BASE}/api/event/{event_id}/matches", json={}, timeout=20)
    if resp.status_code != 200:
        return []
    payload = resp.json().get("payload") or {}
    ev_info = (payload.get("events") or [{}])[0]
    event_label = ev_info.get("event_label") or event_id
    upcoming = (payload.get("active") or []) + (payload.get("scheduled") or []) + (payload.get("upcoming") or [])
    out = []
    for m in upcoming:
        hc = (m.get("hc") or "").strip()
        ac = (m.get("ac") or "").strip()
        if not hc or not ac or hc.lower() == "bye" or ac.lower() == "bye":
            continue
        out.append({
            "match_id": m.get("mi"),
            "event_id": event_id,
            "event_name": event_label,
            "round_code": m.get("r"),
            "home_name": hc,
            "away_name": ac,
        })
    return out


def fetch_event_match_shells(
    session: requests.Session,
    event_id: str,
    event_meta: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Fetch all completed matches from /api/event/{event_id}/matches."""
    resp = session.post(f"{TV_BASE}/api/event/{event_id}/matches", json={}, timeout=20)
    if resp.status_code != 200:
        return []
    payload = resp.json().get("payload") or {}
    ev_info = (payload.get("events") or [{}])[0]
    event_label = ev_info.get("event_label") or (event_meta or {}).get("event_name") or event_id
    fallback_date = (ev_info.get("start_date") or (event_meta or {}).get("start_date") or "")[:10] or None

    completed = payload.get("completed") or []
    shells: list[dict[str, Any]] = []
    for m in completed:
        mi = m.get("mi")
        hs = _safe_int(m.get("hs"))
        as_ = _safe_int(m.get("as"))
        hp5 = _safe_float(m.get("hp5"))
        ap5 = _safe_float(m.get("ap5"))
        hc = (m.get("hc") or "").strip()
        ac = (m.get("ac") or "").strip()
        # Skip walkovers / empty opponent placeholders / non-played matches
        if not mi or not hc or not ac or hc.lower() == "bye" or ac.lower() == "bye":
            continue
        if (hs or 0) + (as_ or 0) <= 0 or (hp5 or 0) <= 0 or (ap5 or 0) <= 0:
            continue
        shells.append({
            "match_id": mi,
            "dc_numeric_id": m.get("i"),
            "event_id": event_id,
            "event_name": event_label,
            "event_group": (event_meta or {}).get("group") or _infer_event_group(event_id),
            "fallback_date": fallback_date,
            "round_code": m.get("r"),
            "round_order": m.get("ro"),
            "board": (m.get("bn") or [None])[0] if isinstance(m.get("bn"), list) else m.get("bn"),
            "score_str": m.get("ms"),
            "home_name": hc,
            "home_member_id": m.get("hmi"),
            "home_country": m.get("hic"),
            "home_legs": hs,
            "home_3da": hp5,
            "away_name": ac,
            "away_member_id": m.get("ami"),
            "away_country": m.get("aic"),
            "away_legs": as_,
            "away_3da": ap5,
        })
    return shells


def enrich_match(shell: dict[str, Any]) -> dict[str, Any] | None:
    """Fetch recapv1 counts + players pages and combine into one canonical match dict."""
    session = _get_worker_session()
    mi = shell["match_id"]
    hc = shell["home_name"]
    ac = shell["away_name"]

    r_counts = session.get(f"{RECAPV1_BASE}/history/report/counts/match/{mi}", timeout=20)
    if r_counts.status_code != 200:
        return None
    r_players = session.get(f"{RECAPV1_BASE}/history/report/players/match/{mi}", timeout=20)
    if r_players.status_code != 200:
        return None

    parsed_counts = parse_counts_html(r_counts.text, hc, ac)
    parsed_legs = parse_players_html(r_players.text, hc, ac)

    meta = parsed_counts["meta"]
    cstats = parsed_counts["stats"]

    # Merge hold/break + winning darts into each side's stats
    for side in ("home", "away"):
        lside = parsed_legs[side]
        sdict = cstats[side]
        started = lside["legs_started"]
        against = lside["legs_against_throw"]
        won_throw = lside["legs_won_on_throw"]
        broken = lside["legs_broken"]

        sdict["legs_started"] = started
        sdict["legs_won_on_throw"] = won_throw
        sdict["legs_against_throw"] = against
        sdict["legs_broken"] = broken
        sdict["hold_pct"] = round(won_throw / started, 4) if started > 0 else None
        sdict["break_pct"] = round(broken / against, 4) if against > 0 else None

        wd = lside["win_darts"]
        sdict["avg_win_darts"] = round(sum(wd) / len(wd), 2) if wd else None
        sdict["legs_won_le15"] = lside["legs_won_le15"]
        sdict["legs_won_le12"] = lside["legs_won_le12"]

    match_date = meta["match_date"] or shell["fallback_date"]
    match_datetime = meta["match_datetime"] or (f"{match_date} 00:00:00" if match_date else None)
    shell_sum = (shell["home_legs"] or 0) + (shell["away_legs"] or 0)
    legs_parsed = parsed_legs["legs_parsed"]

    if legs_parsed > shell_sum and shell_sum > 0:
        format_type = "sets"
        home_sets = shell["home_legs"]
        away_sets = shell["away_legs"]
        home_legs = parsed_legs["home"]["legs_won_on_throw"] + parsed_legs["home"]["legs_broken"]
        away_legs = parsed_legs["away"]["legs_won_on_throw"] + parsed_legs["away"]["legs_broken"]
        total_legs = legs_parsed
        race_to = None
        winner_side = "home" if home_sets > away_sets else "away"
    else:
        format_type = "legs"
        home_sets = None
        away_sets = None
        home_legs = shell["home_legs"]
        away_legs = shell["away_legs"]
        total_legs = shell_sum
        race_to = max(home_legs, away_legs)
        winner_side = "home" if home_legs > away_legs else "away"

    return {
        "match_id": mi,
        "event_id": shell["event_id"],
        "event_name": shell["event_name"],
        "event_group": shell["event_group"],
        "format_type": format_type,
        "race_to": race_to,
        "match_date": match_date,
        "match_datetime": match_datetime,
        "round_code": shell["round_code"],
        "round_order": shell["round_order"],
        "total_legs": total_legs,
        "total_180s": (cstats["home"]["c180"] or 0) + (cstats["away"]["c180"] or 0),
        "total_100_checkouts": (cstats["home"]["co_100_plus"] or 0) + (cstats["away"]["co_100_plus"] or 0),
        "first_starter": parsed_legs["first_starter"],
        "legs_parsed": legs_parsed,
        "winner_side": winner_side,
        "home": {
            "name": hc,
            "member_id": shell["home_member_id"],
            "country": shell["home_country"],
            "legs": home_legs,
            "sets": home_sets,
            "3da": shell["home_3da"],
            **cstats["home"],
        },
        "away": {
            "name": ac,
            "member_id": shell["away_member_id"],
            "country": shell["away_country"],
            "legs": away_legs,
            "sets": away_sets,
            "3da": shell["away_3da"],
            **cstats["away"],
        },
        "der_pct": meta["der_pct"],
        "game_time": meta["game_time"],
    }


def load_existing_jsonl(path: Path = JSONL_PATH) -> dict[str, dict[str, Any]]:
    """Load cached matches from .jsonl and/or .jsonl.gz archive cleanly."""
    records: dict[str, dict[str, Any]] = {}
    gz_path = path.with_suffix(".jsonl.gz") if path.suffix == ".jsonl" else JSONL_GZ_PATH

    if gz_path.exists():
        with gzip.open(gz_path, "rt", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    mid = rec.get("match_id")
                    if mid:
                        records[mid] = rec
                except json.JSONDecodeError:
                    continue

    if path.exists():
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    mid = rec.get("match_id")
                    if mid:
                        records[mid] = rec
                except json.JSONDecodeError:
                    continue
    return records


def load_matches_store(path: Path = JSON_PATH) -> list[dict[str, Any]]:
    """Load canonical sorted matches from darts_matches.json or darts_matches.jsonl.gz."""
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    recs = load_existing_jsonl(JSONL_PATH)
    if recs:
        return sorted(
            recs.values(),
            key=lambda m: (
                m.get("match_date") or "9999-99-99",
                m.get("match_datetime") or "9999-99-99 00:00:00",
                -(m.get("round_order") or 999),
                m["match_id"],
            ),
        )
    raise FileNotFoundError(f"Neither {path} nor {JSONL_GZ_PATH} exists.")


def save_canonical_json(records_by_id: dict[str, dict[str, Any]], out_path: Path = JSON_PATH) -> list[dict[str, Any]]:
    """Sort matches chronologically and save canonical JSON + compressed .jsonl.gz."""
    matches = sorted(
        records_by_id.values(),
        key=lambda m: (
            m.get("match_date") or "9999-99-99",
            m.get("match_datetime") or "9999-99-99 00:00:00",
            -(m.get("round_order") or 999),
            m["match_id"],
        ),
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(matches, indent=2), encoding="utf-8")
    with gzip.open(JSONL_GZ_PATH, "wt", encoding="utf-8", compresslevel=6) as gzf:
        for rec in matches:
            gzf.write(json.dumps(rec) + "\n")
    return matches


def collect_events(
    event_ids: list[str],
    series: list[str] | None = None,
    groups: list[str] | None = None,
    max_events: int | None = None,
    max_workers: int = 8,
    skip_cached: bool = True,
) -> dict[str, Any]:
    """Collect specified DartConnect events, saving incrementally to JSONL + final JSON."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    session = init_tv_session()
    catalog = fetch_event_catalog(session, extra_series=series or [])
    catalog_map = {e["event_id"]: e for e in catalog}

    selected_ids: list[str] = []
    if event_ids:
        selected_ids.extend(event_ids)
    if groups:
        grp_set = set(groups)
        for ev in catalog:
            if ev.get("group") in grp_set and ev["event_id"] not in selected_ids:
                selected_ids.append(ev["event_id"])
    if series:
        for ev in catalog:
            if any(ev["event_id"].startswith(s) for s in series) and ev["event_id"] not in selected_ids:
                selected_ids.append(ev["event_id"])

    if max_events is not None and max_events > 0:
        selected_ids = selected_ids[:max_events]

    records_by_id = load_existing_jsonl(JSONL_PATH) if skip_cached else {}
    shells_to_fetch: list[dict[str, Any]] = []
    total_shells = 0

    for eid in selected_ids:
        shells = fetch_event_match_shells(session, eid, catalog_map.get(eid))
        total_shells += len(shells)
        for sh in shells:
            if sh["match_id"] not in records_by_id:
                shells_to_fetch.append(sh)

    print(
        f"[COLLECT] Selected {len(selected_ids)} events | "
        f"Completed shells={total_shells} | Already cached={total_shells - len(shells_to_fetch)} | "
        f"To fetch={len(shells_to_fetch)}"
    )

    fetched = 0
    failed = 0
    if shells_to_fetch:
        mode = "a" if (skip_cached and JSONL_PATH.exists()) else "w"
        with JSONL_PATH.open(mode, encoding="utf-8") as jsonl_fh:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
                futures = {pool.submit(enrich_match, sh): sh for sh in shells_to_fetch}
                for idx, fut in enumerate(concurrent.futures.as_completed(futures), 1):
                    sh = futures[fut]
                    try:
                        rec = fut.result()
                        if rec is not None:
                            records_by_id[rec["match_id"]] = rec
                            jsonl_fh.write(json.dumps(rec) + "\n")
                            fetched += 1
                        else:
                            failed += 1
                    except Exception as exc:
                        failed += 1
                        if failed <= 10:
                            print(f"  [WARN] match {sh['match_id']} failed: {exc}")
                    if idx % 100 == 0 or idx == len(shells_to_fetch):
                        jsonl_fh.flush()
                        print(f"  [PROGRESS] {idx}/{len(shells_to_fetch)} processed (ok={fetched}, fail={failed})")

    matches = save_canonical_json(records_by_id, JSON_PATH)
    print(f"[DONE] Saved {len(matches)} total matches to {JSON_PATH}")
    return {
        "events": len(selected_ids),
        "fetched": fetched,
        "failed": failed,
        "total_cached": len(matches),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch PDC / DartConnect historical match stats.")
    parser.add_argument("--events", nargs="*", default=[], help="Specific DartConnect event IDs (e.g. pdcpc26e34)")
    parser.add_argument("--series", nargs="*", default=[], help="Event ID prefixes (e.g. pdcpc26 pdcpc25)")
    parser.add_argument("--groups", nargs="*", default=[], help="Event groups (e.g. players-championship)")
    parser.add_argument("--max-events", type=int, default=None, help="Limit number of events")
    parser.add_argument("--workers", type=int, default=8, help="Concurrent worker threads for recapv1 HTML")
    parser.add_argument("--refresh", action="store_true", help="Ignore existing cache and re-fetch")
    args = parser.parse_args()

    if not args.events and not args.series and not args.groups:
        args.series = ["pdcpc26"]

    collect_events(
        event_ids=args.events,
        series=args.series,
        groups=args.groups,
        max_events=args.max_events,
        max_workers=args.workers,
        skip_cached=not args.refresh,
    )


if __name__ == "__main__":
    main()
