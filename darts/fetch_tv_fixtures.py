"""
Public Televised PDC Darts Fixture Scraper.

Fetches upcoming (and currently live) televised PDC tour fixtures (e.g. World
Championship, Premier League, World Matchplay, World Grand Prix, Grand Slam,
UK Open, European Championship, European Tour, World Series, Masters) from the
Flashscore public schedule feed, including UTC start timestamps, Best-of
Legs/Sets format (from df_sui_1 DY tag), venue, and player seeds.
"""

from __future__ import annotations

import datetime
import re
import time
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

FLASHSCORE_FEED_BASE = "https://www.flashscore.com/x/feed"
FLASHSCORE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "X-Fsign": "SW9D1eZo",
    "Referer": "https://www.flashscore.com/darts/",
    "Accept-Language": "en-US,en;q=0.9",
}

PDC_TV_KEYWORDS = (
    "pdc",
    "premier league",
    "world championship",
    "world matchplay",
    "world grand prix",
    "grand slam",
    "uk open",
    "european championship",
    "players championship finals",
    "world series",
    "world cup of darts",
    "masters",
    "european tour",
    "darts open",
    "darts trophy",
    "darts grand prix",
)

# Events excluded if non-PDC exhibitions/senior tours appear alongside PDC
NON_PDC_EXCLUSIONS = ("modus", "senior", "wdf", "bdo", "women's series")


def _make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(FLASHSCORE_HEADERS)
    retry = Retry(
        total=4,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
    )
    adapter = HTTPAdapter(pool_connections=8, pool_maxsize=8, max_retries=retry)
    s.mount("https://", adapter)
    return s


def _parse_kv_block(block: str) -> dict[str, str]:
    kv: dict[str, str] = {}
    for part in block.split("¬"):
        if "÷" in part:
            k, v = part.split("÷", 1)
            kv[k] = v
    return kv


def is_pdc_televised_event(tournament_title: str) -> bool:
    low = (tournament_title or "").lower()
    if any(ex in low for ex in NON_PDC_EXCLUSIONS):
        return False
    return any(kw in low for kw in PDC_TV_KEYWORDS)


def _slug_to_last_first(slug: str, short_name: str = "") -> str:
    """
    Convert Flashscore slug + abbreviated name into canonical 'Last, First' form.
    E.g., ('van-barneveld-raymond', 'van Barneveld R.') -> 'van Barneveld, Raymond'
          ('leung-man-lok', 'Leung M. L.')             -> 'Leung, Man Lok'
    """
    parts = [p for p in (slug or "").strip().split("-") if p]
    if len(parts) < 2:
        return slug

    # Count trailing abbreviated given-name initials in short_name (e.g. 'Leung M. L.' -> 2)
    initials = re.findall(r"\b[A-Za-z]\.", short_name or "")
    n_given = len(initials) if 1 <= len(initials) < len(parts) else 1
    n_surname = max(1, len(parts) - n_given)

    # Capitalize surname parts preserving noble prefixes like 'van', 'der', 'de', 'den', 'von'
    lower_prefixes = {"van", "der", "de", "den", "von", "la", "le", "ten", "ter"}
    surname_tokens = []
    for idx, tok in enumerate(parts[:n_surname]):
        if idx < n_surname - 1 and tok.lower() in lower_prefixes:
            surname_tokens.append(tok.lower())
        else:
            surname_tokens.append(tok.capitalize())

    given_tokens = [tok.capitalize() for tok in parts[n_surname:]]
    return f"{' '.join(surname_tokens)}, {' '.join(given_tokens)}"


def _resolve_flashscore_player(
    slug: str,
    short_name: str,
    known_players: list[str],
    token_index: dict[tuple[str, ...], list[str]],
) -> tuple[str, bool]:
    """Match Flashscore player slug to DartConnect canonical name if present in DB."""
    slug_toks = tuple(sorted(re.findall(r"[a-z0-9]+", (slug or "").lower())))
    if slug_toks and slug_toks in token_index:
        candidates = token_index[slug_toks]
        if len(candidates) == 1:
            return candidates[0], True
        # Disambiguate rare duplicate full names if needed
        return candidates[0], True

    # Fallback: try matching last-first formatted candidate against known players case-insensitively
    candidate = _slug_to_last_first(slug, short_name)
    cand_low = candidate.lower()
    for kp in known_players:
        if kp.lower() == cand_low:
            return kp, True

    return candidate, False


def _parse_format_from_sui(sui_text: str, tournament_name: str) -> tuple[str, int, str]:
    """
    Extract (format_type, race_to, label) from df_sui_1 DY tag.
    Examples:
      DY='7 S' -> ('sets', 4, 'BO7 Sets')
      DY='5 S' -> ('sets', 3, 'BO5 Sets')
      DY='11 L' -> ('legs', 6, 'BO11 Legs')
    """
    dy = ""
    for part in sui_text.split("¬"):
        if part.startswith("DY÷"):
            dy = part.split("÷", 1)[1].strip()
            break

    m_sets = re.match(r"(\d+)\s*S\b", dy, re.I)
    if m_sets:
        best_of = int(m_sets.group(1))
        return "sets", (best_of + 1) // 2, f"BO{best_of} Sets"

    m_legs = re.match(r"(\d+)\s*L\b", dy, re.I)
    if m_legs:
        best_of = int(m_legs.group(1))
        return "legs", (best_of + 1) // 2, f"BO{best_of} Legs"

    # Safe tournament heuristic if DY is omitted prior to draw lock
    t_low = (tournament_name or "").lower()
    if "world championship" in t_low:
        return "sets", 4, "BO7 Sets"
    if "world grand prix" in t_low:
        return "sets", 2, "BO3 Sets"
    return "legs", 6, "BO11 Legs"


def _parse_sui_meta(sui_text: str) -> dict[str, Any]:
    venue = None
    city = None
    broadcasters = None
    home_seed = None
    away_seed = None

    blocks = sui_text.split("~")
    for b in blocks:
        parts = b.split("¬")
        i = 0
        while i < len(parts):
            p = parts[i]
            if p == "MIT÷VEN" and i + 1 < len(parts) and parts[i + 1].startswith("MIV÷"):
                venue = parts[i + 1].split("÷", 1)[1].strip()
            elif p == "MIT÷TWN" and i + 1 < len(parts) and parts[i + 1].startswith("MIV÷"):
                city = parts[i + 1].split("÷", 1)[1].strip()
            elif p.startswith("TA÷"):
                broadcasters = p.split("÷", 1)[1].strip()
            elif p.startswith("PSPH÷"):
                val = p.split("÷", 1)[1].strip()
                home_seed = int(val) if val.isdigit() else None
            elif p.startswith("PSPA÷"):
                val = p.split("÷", 1)[1].strip()
                away_seed = int(val) if val.isdigit() else None
            i += 1
    return {
        "venue": venue,
        "city": city,
        "broadcasters": broadcasters,
        "home_seed": home_seed,
        "away_seed": away_seed,
    }


def fetch_upcoming_tv_fixtures(
    known_players: list[str] | None = None,
    days_ahead: int = 7,
    pdc_only: bool = True,
) -> list[dict[str, Any]]:
    """
    Fetch scheduled/live televised PDC fixtures from Flashscore for today + days_ahead.
    Returns chronologically ordered fixture dicts with resolved player names & format.
    """
    known = known_players or []
    token_index: dict[tuple[str, ...], list[str]] = {}
    for kp in known:
        toks = tuple(sorted(re.findall(r"[a-z0-9]+", kp.lower())))
        token_index.setdefault(toks, []).append(kp)

    session = _make_session()
    seen_ids: set[str] = set()
    fixtures: list[dict[str, Any]] = []

    for day_off in range(0, max(1, days_ahead)):
        try:
            resp = session.get(f"{FLASHSCORE_FEED_BASE}/f_14_{day_off}_0_en_1", timeout=15)
            if resp.status_code != 200 or "AA÷" not in resp.text:
                continue
        except requests.RequestException:
            continue

        cur_tourn = "PDC Televised Event"
        for block in resp.text.split("~"):
            kv = _parse_kv_block(block)
            if "ZA" in kv:
                cur_tourn = kv["ZA"].strip()
                continue
            mid = kv.get("AA")
            if not mid or mid in seen_ids:
                continue

            ab = kv.get("AB", "")
            # '1' = Scheduled / Upcoming, '2' = Live
            if ab not in ("1", "2"):
                continue
            if pdc_only and not is_pdc_televised_event(cur_tourn):
                continue

            seen_ids.add(mid)
            ts = int(kv.get("AD") or 0)
            if ts > 0:
                dt_utc = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
                match_date = dt_utc.strftime("%Y-%m-%d")
                match_time_utc = dt_utc.strftime("%H:%M UTC")
            else:
                dt_utc = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=day_off)
                match_date = dt_utc.strftime("%Y-%m-%d")
                match_time_utc = None

            # Fetch per-match format (DY = '7 S' etc.) & venue
            sui_text = ""
            try:
                time.sleep(0.06)
                r_sui = session.get(f"{FLASHSCORE_FEED_BASE}/df_sui_1_{mid}", timeout=12)
                if r_sui.status_code == 200:
                    sui_text = r_sui.text
            except requests.RequestException:
                pass

            fmt_type, race_to, fmt_label = _parse_format_from_sui(sui_text, cur_tourn)
            meta = _parse_sui_meta(sui_text)

            h_slug = kv.get("WU", "")
            a_slug = kv.get("WV", "")
            h_short = kv.get("AE", "")
            a_short = kv.get("AF", "")

            h_name, h_in_db = _resolve_flashscore_player(h_slug, h_short, known, token_index)
            a_name, a_in_db = _resolve_flashscore_player(a_slug, a_short, known, token_index)

            # Strip Flashscore 'WORLD: ' prefix cleanly for display
            clean_tourn = cur_tourn.split(":", 1)[1].strip() if ":" in cur_tourn else cur_tourn

            fixtures.append({
                "match_id": f"fs_{mid}",
                "flashscore_id": mid,
                "source": "flashscore_tv",
                "event_id": f"tv_{re.sub(r'[^a-z0-9]+', '_', clean_tourn.lower()).strip('_')}",
                "event_name": clean_tourn,
                "round_code": fmt_label,
                "format_type": fmt_type,
                "race_to": race_to,
                "best_of": 2 * race_to - 1,
                "status": "LIVE" if ab == "2" else "UPCOMING",
                "match_date": match_date,
                "match_time_utc": match_time_utc,
                "timestamp_utc": ts,
                "home_name": h_name,
                "away_name": a_name,
                "home_in_db": h_in_db,
                "away_in_db": a_in_db,
                "home_seed": meta["home_seed"],
                "away_seed": meta["away_seed"],
                "venue": meta["venue"],
                "city": meta["city"],
                "broadcasters": meta["broadcasters"],
            })

    fixtures.sort(key=lambda x: (x.get("timestamp_utc") or 0, x["match_id"]))
    return fixtures


if __name__ == "__main__":
    import json
    from pathlib import Path
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from darts.fetch_dartconnect import load_matches_store

    matches = load_matches_store()
    players = sorted({m[s]["name"] for m in matches for s in ("home", "away")})
    tv = fetch_upcoming_tv_fixtures(known_players=players, days_ahead=7)
    print(f"Found {len(tv)} upcoming televised PDC fixtures:")
    for f in tv:
        print(
            f"  {f['match_date']} {f['match_time_utc']} | {f['event_name']} ({f['round_code']}) | "
            f"{f['home_name']}{' [DB]' if f['home_in_db'] else ' [NEW]'} vs "
            f"{f['away_name']}{' [DB]' if f['away_in_db'] else ' [NEW]'}"
        )
