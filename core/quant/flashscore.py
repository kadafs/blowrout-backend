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

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import math
import re
import statistics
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
                "home_pid": fs_str(block, "JA"),
                "away_pid": fs_str(block, "JB"),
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


_FS_ODDS_GRAPHQL_URL = "https://global.ds.lsapp.eu/odds/pq_graphql"
_PREFERRED_FS_BOOKS: tuple[str, ...] = (
    "bet365",
    "unibetuk",
    "betway",
    "betano.co.uk",
    "betvictor",
    "midnite",
    "10bet",
    "betfred",
    "ladbrokes",
    "william hill",
    "coral",
    "paddy power",
    "skybet",
    "betfair",
    "betmgm.uk",
    "betuk",
    "parimatch.uk",
    "talksportbet",
    "7betuk",
    "spreadex",
)


def _fs_book_rank(name: str) -> int:
    low = str(name or "").strip().lower()
    for idx, pref in enumerate(_PREFERRED_FS_BOOKS):
        if low == pref:
            return idx
    return len(_PREFERRED_FS_BOOKS)


def _fs_float(v: Any) -> float | None:
    try:
        val = float(v)
        return val if val > 1.005 else None
    except (TypeError, ValueError):
        return None


def _pick_balanced_main_line(
    quotes_by_line: dict[float, list[dict[str, Any]]],
    *,
    prefer_unit_step: float = 0.5,
) -> float | None:
    """
    Pick the sharpest main line from multi-book `(side_a, side_b)` quotes.
    Favors lines closest to 50/50 (smallest `|log(o1/o2)|`) quoted across more books.
    """
    if not quotes_by_line:
        return None
    best_line: float | None = None
    best_score = 1e9
    for line, qlist in quotes_by_line.items():
        if not qlist:
            continue
        bals = [abs(math.log(max(1.01, q["odds"][0]) / max(1.01, q["odds"][1]))) for q in qlist]
        med_bal = statistics.median(bals)
        n_b = min(len(qlist), 12)
        frac = abs(abs(line) - math.floor(abs(line)))
        is_half = abs(frac - 0.5) < 1e-6
        unit_pen = 0.0 if (is_half or abs(prefer_unit_step - 0.5) > 0.1) else 0.035
        # Balanced odds dominate; book count distinguishes true main line from alt ladders
        score = med_bal - 0.045 * n_b + unit_pen
        if score < best_score:
            best_score = score
            best_line = line
    return best_line


def _consensus_odds_tuple(quotes: list[dict[str, Any]], k: int) -> list[float] | None:
    valid = [q["odds"] for q in quotes if len(q.get("odds") or []) == k]
    if not valid:
        return None
    return [round(float(statistics.median([row[idx] for row in valid])), 3) for idx in range(k)]


def _extract_two_or_three_way(
    entries: list[dict[str, Any]],
    bm_map: dict[int, str],
    home_pid: str,
    away_pid: str,
    *,
    three_way: bool,
) -> list[dict[str, Any]]:
    quotes: list[dict[str, Any]] = []
    for ent in entries:
        bname = bm_map.get(int(ent.get("bookmakerId") or 0), f"book_{ent.get('bookmakerId')}")
        act = [x for x in (ent.get("odds") or []) if x.get("active", True)]
        if len(act) != (3 if three_way else 2):
            continue
        by_pid: dict[str | None, float] = {}
        ok = True
        for x in act:
            pr = _fs_float(x.get("value"))
            if pr is None:
                ok = False
                break
            by_pid[x.get("eventParticipantId")] = pr
        if not ok:
            continue
        if home_pid and away_pid and home_pid in by_pid and away_pid in by_pid:
            if three_way:
                d_odd = by_pid.get(None)
                if d_odd is None:
                    continue
                quotes.append({"book": bname, "odds": [by_pid[home_pid], d_odd, by_pid[away_pid]], "three_way": True})
            else:
                quotes.append({"book": bname, "odds": [by_pid[home_pid], by_pid[away_pid]], "three_way": False})
    quotes.sort(key=lambda q: _fs_book_rank(q["book"]))
    return quotes


def _extract_dc_quotes(
    entries: list[dict[str, Any]],
    bm_map: dict[int, str],
    home_pid: str,
    away_pid: str,
) -> list[dict[str, Any]]:
    """Extract Double Chance quotes normalized to `[1X, X2, 12]` via participant IDs."""
    dc_q: list[dict[str, Any]] = []
    if not home_pid or not away_pid:
        return dc_q
    for ent in entries:
        bname = bm_map.get(int(ent.get("bookmakerId") or 0), "book")
        act = [x for x in (ent.get("odds") or []) if x.get("active", True)]
        if len(act) != 3:
            continue
        by_pid = {x.get("eventParticipantId"): _fs_float(x.get("value")) for x in act}
        if by_pid.get(home_pid) and by_pid.get(away_pid) and by_pid.get(None):
            dc_q.append({"book": bname, "odds": [by_pid[home_pid], by_pid[away_pid], by_pid[None]]})
    dc_q.sort(key=lambda q: _fs_book_rank(q["book"]))
    return dc_q


def _extract_ou_grid(
    entries: list[dict[str, Any]],
    bm_map: dict[int, str],
    *,
    want_sets: bool = False,
) -> dict[float, list[dict[str, Any]]]:
    grid: dict[float, list[dict[str, Any]]] = {}
    for ent in entries:
        bname = bm_map.get(int(ent.get("bookmakerId") or 0), f"book_{ent.get('bookmakerId')}")
        pairs: dict[float, dict[str, float]] = {}
        for x in (ent.get("odds") or []):
            if not x.get("active", True):
                continue
            hcp = x.get("handicap") or {}
            htype = str(hcp.get("type") or "").upper()
            if want_sets and htype != "SETS":
                continue
            if not want_sets and htype == "SETS":
                continue
            try:
                line = round(float(hcp.get("value")), 2)
            except (TypeError, ValueError):
                continue
            sel = str(x.get("selection") or "").upper()
            pr = _fs_float(x.get("value"))
            if sel in ("OVER", "UNDER") and pr is not None:
                pairs.setdefault(line, {})[sel] = pr
        for line, d in pairs.items():
            if "OVER" in d and "UNDER" in d:
                grid.setdefault(line, []).append({"book": bname, "odds": [d["OVER"], d["UNDER"]]})
    for line in grid:
        grid[line].sort(key=lambda q: _fs_book_rank(q["book"]))
    return grid


def _extract_asian_hcp_grid(
    entries: list[dict[str, Any]],
    bm_map: dict[int, str],
    home_pid: str,
    away_pid: str,
    *,
    want_sets: bool = False,
) -> dict[float, list[dict[str, Any]]]:
    if not home_pid or not away_pid:
        return {}
    grid: dict[float, list[dict[str, Any]]] = {}
    for ent in entries:
        bname = bm_map.get(int(ent.get("bookmakerId") or 0), f"book_{ent.get('bookmakerId')}")
        home_by_line: dict[float, float] = {}
        away_by_line: dict[float, float] = {}
        for x in (ent.get("odds") or []):
            if not x.get("active", True):
                continue
            hcp = x.get("handicap") or {}
            htype = str(hcp.get("type") or "").upper()
            if want_sets and htype != "SETS":
                continue
            if not want_sets and htype == "SETS":
                continue
            try:
                hval = round(float(hcp.get("value")), 2)
            except (TypeError, ValueError):
                continue
            pr = _fs_float(x.get("value"))
            pid = x.get("eventParticipantId")
            if pr is None or not pid:
                continue
            if pid == home_pid:
                home_by_line[hval] = pr
            elif pid == away_pid:
                away_by_line[hval] = pr
        for h_line, ho in home_by_line.items():
            a_line = round(-h_line, 2)
            ao = away_by_line.get(a_line)
            if ao is not None:
                grid.setdefault(h_line, []).append({"book": bname, "odds": [ho, ao]})
    for line in grid:
        grid[line].sort(key=lambda q: _fs_book_rank(q["book"]))
    return grid


def fetch_flashscore_event_odds(
    event_id: str,
    *,
    home_pid: str = "",
    away_pid: str = "",
    sport: str = "handball",
    session: requests.Session | None = None,
) -> dict[str, Any] | None:
    """
    Fetch multi-book live consensus odds directly from Flashscore's Odds Comparison GraphQL
    endpoint (`findOddsByEventId`), resolving Home/Away orientation cleanly via `eventParticipantId`.
    """
    if not event_id:
        return None
    sess = session or make_flashscore_session()
    try:
        resp = sess.get(
            _FS_ODDS_GRAPHQL_URL,
            params={
                "_hash": "oce",
                "eventId": str(event_id),
                "projectId": 2,
                "geoIpCode": "GB",
                "geoIpSubdivisionCode": "GBENG",
            },
            headers={
                "Origin": FLASHSCORE_BASE,
                "Referer": f"{FLASHSCORE_BASE}/",
            },
            timeout=9,
        )
        if resp.status_code != 200:
            return None
        fo = ((resp.json() or {}).get("data") or {}).get("findOddsByEventId") or {}
    except Exception:
        return None

    odds_raw = fo.get("odds") or []
    if not odds_raw:
        return None

    bm_map: dict[int, str] = {}
    for b in ((fo.get("settings") or {}).get("bookmakers") or []):
        bm = b.get("bookmaker") or {}
        if bm.get("id") and bm.get("name"):
            bm_map[int(bm["id"])] = str(bm["name"])

    by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for ent in odds_raw:
        bt = str(ent.get("bettingType") or "")
        sc = str(ent.get("bettingScope") or "")
        by_key.setdefault((bt, sc), []).append(ent)

    is_handball = sport == "handball"
    is_hockey = sport == "hockey"
    p1_scope = "FIRST_HALF" if is_handball else ("FIRST_PERIOD" if is_hockey else "FIRST_SET")

    if is_handball:
        h2h_key = ("HOME_DRAW_AWAY", "FULL_TIME")
    elif is_hockey:
        h2h_key = ("HOME_AWAY", "FULL_TIME_OVER_TIME")
    else:
        h2h_key = ("HOME_AWAY", "FULL_TIME")

    h2h_quotes = _extract_two_or_three_way(
        by_key.get(h2h_key, []), bm_map, home_pid, away_pid, three_way=is_handball
    )
    p1_three_way = is_handball or is_hockey
    p1_h2h_key = ("HOME_DRAW_AWAY", p1_scope) if p1_three_way else ("HOME_AWAY", p1_scope)
    p1_h2h_quotes = _extract_two_or_three_way(
        by_key.get(p1_h2h_key, []), bm_map, home_pid, away_pid, three_way=p1_three_way
    )

    main_scope = "FULL_TIME_OVER_TIME" if is_hockey else "FULL_TIME"
    tot_grid = _extract_ou_grid(by_key.get(("OVER_UNDER", main_scope), []), bm_map, want_sets=False)
    main_tot_line = _pick_balanced_main_line(tot_grid)
    main_tot_quotes = tot_grid.get(main_tot_line, []) if main_tot_line is not None else []

    sp_grid = _extract_asian_hcp_grid(
        by_key.get(("ASIAN_HANDICAP", main_scope), []), bm_map, home_pid, away_pid, want_sets=False
    )
    main_sp_line = _pick_balanced_main_line(sp_grid)
    main_sp_quotes = sp_grid.get(main_sp_line, []) if main_sp_line is not None else []

    p1_tot_grid = _extract_ou_grid(by_key.get(("OVER_UNDER", p1_scope), []), bm_map, want_sets=False)
    p1_tot_line = _pick_balanced_main_line(p1_tot_grid)
    p1_tot_quotes = p1_tot_grid.get(p1_tot_line, []) if p1_tot_line is not None else []

    p1_sp_grid = _extract_asian_hcp_grid(
        by_key.get(("ASIAN_HANDICAP", p1_scope), []), bm_map, home_pid, away_pid, want_sets=False
    )
    p1_sp_line = _pick_balanced_main_line(p1_sp_grid)
    p1_sp_quotes = p1_sp_grid.get(p1_sp_line, []) if p1_sp_line is not None else []

    out: dict[str, Any] = {
        "source": "flashscore_odds",
        "event_id": str(event_id),
        "books_count": len(bm_map),
        "h2h_quotes": h2h_quotes,
        "consensus_h2h_odds": _consensus_odds_tuple(h2h_quotes, 3 if is_handball else 2),
        "total_line": main_tot_line,
        "total_quotes": main_tot_quotes,
        "consensus_total_odds": _consensus_odds_tuple(main_tot_quotes, 2),
        "totals_grid": {f"{ln:g}": q for ln, q in sorted(tot_grid.items())},
        "spread_line": main_sp_line,
        "spread_quotes": main_sp_quotes,
        "consensus_spread_odds": _consensus_odds_tuple(main_sp_quotes, 2),
        "spreads_grid": {f"{ln:+g}": q for ln, q in sorted(sp_grid.items())},
        "p1_h2h_quotes": p1_h2h_quotes,
        "p1_consensus_h2h_odds": _consensus_odds_tuple(p1_h2h_quotes, 3 if p1_three_way else 2),
        "p1_total_line": p1_tot_line,
        "p1_total_quotes": p1_tot_quotes,
        "p1_consensus_total_odds": _consensus_odds_tuple(p1_tot_quotes, 2),
        "p1_spread_line": p1_sp_line,
        "p1_spread_quotes": p1_sp_quotes,
        "p1_consensus_spread_odds": _consensus_odds_tuple(p1_sp_quotes, 2),
    }

    if is_handball or is_hockey:
        if is_hockey:
            reg_q = _extract_two_or_three_way(
                by_key.get(("HOME_DRAW_AWAY", "FULL_TIME"), []), bm_map, home_pid, away_pid, three_way=True
            )
            out["reg_quotes"] = reg_q
            out["reg_consensus_odds"] = _consensus_odds_tuple(reg_q, 3)

        dnb_q = _extract_two_or_three_way(
            by_key.get(("DRAW_NO_BET", "FULL_TIME"), []), bm_map, home_pid, away_pid, three_way=False
        )
        out["dnb_quotes"] = dnb_q
        out["dnb_consensus_odds"] = _consensus_odds_tuple(dnb_q, 2)

        dc_q = _extract_dc_quotes(by_key.get(("DOUBLE_CHANCE", "FULL_TIME"), []), bm_map, home_pid, away_pid)
        out["dc_quotes"] = dc_q
        out["dc_consensus_odds"] = _consensus_odds_tuple(dc_q, 3)
    else:
        sets_tot_grid = _extract_ou_grid(by_key.get(("OVER_UNDER", "FULL_TIME"), []), bm_map, want_sets=True)
        sets_line = _pick_balanced_main_line(sets_tot_grid)
        sets_q = sets_tot_grid.get(sets_line, []) if sets_line is not None else []
        out["sets_total_line"] = sets_line
        out["sets_total_quotes"] = sets_q
        out["sets_consensus_odds"] = _consensus_odds_tuple(sets_q, 2)
        out["sets_totals_grid"] = {f"{ln:g}": q for ln, q in sorted(sets_tot_grid.items())}

        set_sp_grid = _extract_asian_hcp_grid(
            by_key.get(("ASIAN_HANDICAP", "FULL_TIME"), []), bm_map, home_pid, away_pid, want_sets=True
        )
        set_sp_line = _pick_balanced_main_line(set_sp_grid)
        set_sp_q = set_sp_grid.get(set_sp_line, []) if set_sp_line is not None else []
        out["set_spread_line"] = set_sp_line
        out["set_spread_quotes"] = set_sp_q
        out["set_consensus_spread_odds"] = _consensus_odds_tuple(set_sp_q, 2)

    if not any([
        out.get("h2h_quotes"),
        out.get("reg_quotes"),
        out.get("total_quotes"),
        out.get("spread_quotes"),
        out.get("p1_total_quotes"),
        out.get("sets_total_quotes"),
    ]):
        return None
    return out


def fetch_flashscore_upcoming_index(
    league_paths: dict[str, str],
    *,
    session: requests.Session | None = None,
    max_workers: int = 6,
) -> dict[str, list[dict[str, Any]]]:
    """
    Fetch Flashscore `<path>fixtures/` across non-Flashscore leagues (e.g. NHL, AHL, PWHL, Liiga)
    so fixtures can be enriched with `(source_id, home_pid, away_pid)` for free odds lookups.
    """
    sess = session or make_flashscore_session(retries=2)

    def _grab(item: tuple[str, str]) -> tuple[str, list[dict[str, Any]]]:
        lg, path = item
        clean = "/" + path.strip("/") + "/"
        rows: list[dict[str, Any]] = []
        try:
            r = sess.get(f"{FLASHSCORE_BASE}{clean}fixtures/", timeout=12)
            if r.status_code != 200:
                return lg, rows
            _, fix_chunks = extract_initial_fs_feeds(r.text)
            for raw in fix_chunks:
                for block in re.split(r"~(?=AA÷)", raw):
                    if "AA÷" not in block:
                        continue
                    eid = fs_str(block, "AA")
                    ts = fs_int(block, "AD")
                    hn = fs_str(block, "AE")
                    an = fs_str(block, "AF")
                    if not (eid and ts and hn and an):
                        continue
                    dt = datetime.fromtimestamp(ts, timezone.utc)
                    rows.append({
                        "source_id": eid,
                        "ts": float(ts),
                        "match_date": dt.strftime("%Y-%m-%d"),
                        "home_team": hn,
                        "away_team": an,
                        "home_pid": fs_str(block, "JA"),
                        "away_pid": fs_str(block, "JB"),
                    })
        except Exception:
            pass
        return lg, rows

    out: dict[str, list[dict[str, Any]]] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for lg, rows in pool.map(_grab, league_paths.items()):
            out[lg] = rows
    return out


def fetch_flashscore_odds_batch(
    fixtures: list[dict[str, Any]],
    *,
    sport: str = "handball",
    max_days_out: int = 5,
    max_workers: int = 10,
) -> dict[str, dict[str, Any]]:
    """
    Fetch Flashscore GraphQL live consensus odds for near-term upcoming fixtures.
    Returns `{match_id: odds_dict}`.
    """
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    cutoff_utc = (datetime.now(timezone.utc) + timedelta(days=max_days_out)).strftime("%Y-%m-%d")
    targets = [
        u for u in fixtures
        if (u.get("fs_event_id") or u.get("source_id")) and today_utc <= str(u.get("match_date") or "") <= cutoff_utc
    ]
    if not targets:
        return {}

    sess = make_flashscore_session(retries=2)
    results: dict[str, dict[str, Any]] = {}

    def _job(u: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        ev_id = str(u.get("fs_event_id") or u.get("source_id"))
        ev = fetch_flashscore_event_odds(
            ev_id,
            home_pid=str(u.get("home_pid") or ""),
            away_pid=str(u.get("away_pid") or ""),
            sport=sport,
            session=sess,
        )
        return str(u["match_id"]), ev

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for mid, ev in pool.map(_job, targets):
            if ev is not None:
                results[mid] = ev
    return results
