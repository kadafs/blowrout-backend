"""
core/ncaa_api_client.py
=======================
Shared client for fetching NCAA Division I (Men: 116, Women: 423) and
Division II (Men: 9116, Women: 9423) scoreboards, box scores, and halftime
linescores from our self-hosted ncaa-api deployment (with automatic fallback
to the public mirror).
"""

import os
from datetime import datetime, timedelta, timezone
import requests

NCAA_D1_MEN_LID = 116
NCAA_D1_WOMEN_LID = 423
NCAA_D1_LEAGUE_IDS = (NCAA_D1_MEN_LID, NCAA_D1_WOMEN_LID)

NCAA_D2_MEN_LID = 9116
NCAA_D2_WOMEN_LID = 9423
NCAA_D2_LEAGUE_IDS = (NCAA_D2_MEN_LID, NCAA_D2_WOMEN_LID)

ALL_NCAA_PARENT_IDS = NCAA_D1_LEAGUE_IDS + NCAA_D2_LEAGUE_IDS

PRIMARY_BASE = os.getenv("NCAA_API_BASE_URL", "https://ncaa-api-w2ry.onrender.com").rstrip("/")
FALLBACK_BASE = "https://ncaa-api.henrygd.me"


def is_ncaa_api_game_id(gid) -> bool:
    s = str(gid or "")
    return s.startswith("ncaa_d1_") or s.startswith("ncaa_d2_")


def strip_ncaa_game_prefix(contest_id) -> str:
    s = str(contest_id or "").strip()
    for prefix in ("ncaa_d1_", "ncaa_d2_"):
        if s.startswith(prefix):
            return s[len(prefix):]
    return s


def _get_json(path: str, timeout: int = 20):
    """Fetch JSON from primary self-hosted NCAA API, falling back to public mirror."""
    for base in (PRIMARY_BASE, FALLBACK_BASE):
        try:
            r = requests.get(f"{base}{path}", timeout=timeout)
            if r.status_code == 200:
                return r.json()
        except Exception:
            continue
    return None


def _extract_team_name(side_obj: dict) -> str:
    names = side_obj.get("names") or {}
    return (names.get("short") or names.get("full") or names.get("char6") or "").strip()


def _extract_conf_seo(side_obj: dict) -> str:
    for c in side_obj.get("conferences") or []:
        seo = (c.get("conferenceSeo") or "").strip().lower()
        if seo:
            return seo
    return ""


def _parse_int(val, default=0) -> int:
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _parse_score(val):
    if val in (None, "", "-"):
        return None
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return None


def _format_tipoff_iso(game: dict, fallback_date: str) -> str:
    epoch = game.get("startTimeEpoch")
    if epoch:
        try:
            dt = datetime.fromtimestamp(int(epoch), tz=timezone.utc)
            return dt.strftime("%Y-%m-%d %H:%M")
        except (TypeError, ValueError, OSError):
            pass
    return f"{fallback_date} 00:00"


def _normalize_date_mmddyyyy(raw_date: str, fallback_date: str) -> str:
    if raw_date and "/" in raw_date:
        parts = raw_date.split("/")
        if len(parts) == 3:
            m, d, y = parts
            return f"{y}-{int(m):02d}-{int(d):02d}"
    return fallback_date


def _utc_date_from_game(game: dict, fallback_date: str) -> str:
    epoch = game.get("startTimeEpoch")
    if epoch:
        try:
            dt = datetime.fromtimestamp(int(epoch), tz=timezone.utc)
            return dt.strftime("%Y-%m-%d")
        except (TypeError, ValueError, OSError):
            pass
    return _normalize_date_mmddyyyy(game.get("startDate", ""), fallback_date)


def _league_meta(division_level: str, gender: str) -> tuple[int, str, str]:
    lvl = division_level.lower().strip()
    gen = gender.lower().strip()
    if lvl == "d1":
        if gen == "men":
            return NCAA_D1_MEN_LID, "NCAA", "ncaa_d1_"
        return NCAA_D1_WOMEN_LID, "NCAA Women", "ncaa_d1_"
    if gen == "men":
        return NCAA_D2_MEN_LID, "NCAA Division II", "ncaa_d2_"
    return NCAA_D2_WOMEN_LID, "NCAA Division II Women", "ncaa_d2_"


def fetch_ncaa_scoreboard(
    date_str: str,
    division: str = "men",
    level: str = "d2",
    match_utc_date: bool = True,
) -> list[dict]:
    """
    Fetch NCAA games for YYYY-MM-DD, gender ('men'|'women'), and level ('d1'|'d2').
    ncaa.com indexes scoreboards by US Eastern date, whereas the platform
    buckets fixtures by UTC date. When match_utc_date=True, both (date_str - 1d)
    and date_str ET scoreboards are queried and filtered strictly to games whose
    UTC tipoff date equals date_str.
    """
    sport = "basketball-men" if division == "men" else "basketball-women"
    lvl = level.lower().strip()
    lid, lname, id_prefix = _league_meta(lvl, division)

    if match_utc_date:
        target_dt = datetime.strptime(date_str, "%Y-%m-%d").date()
        et_dates = [(target_dt - timedelta(days=1)).strftime("%Y-%m-%d"), date_str]
    else:
        et_dates = [date_str]

    seen_ids = set()
    out = []
    for et_d in et_dates:
        yyyy, mm, dd = et_d.split("-")
        data = _get_json(f"/scoreboard/{sport}/{lvl}/{yyyy}/{mm}/{dd}/all-conf", timeout=25)
        if not data:
            continue

        for wrapper in data.get("games", []):
            g = wrapper.get("game") or wrapper
            contest_id = str(g.get("gameID") or "").strip()
            if not contest_id or contest_id in seen_ids:
                continue

            utc_date = _utc_date_from_game(g, et_d)
            if match_utc_date and utc_date != date_str:
                continue

            seen_ids.add(contest_id)
            home = g.get("home") or {}
            away = g.get("away") or {}
            home_name = _extract_team_name(home)
            away_name = _extract_team_name(away)
            if not home_name or not away_name:
                continue

            state = (g.get("gameState") or "").lower()
            status_long = "Game Finished" if state == "final" else ("In Play" if state == "live" else "Not Started")
            status_short = "FT" if state == "final" else ("LIVE" if state == "live" else "NS")

            h_score = _parse_score(home.get("score")) if state in ("final", "live") else None
            a_score = _parse_score(away.get("score")) if state in ("final", "live") else None

            home_seo = (home.get("names") or {}).get("seo") or home_name.lower()
            away_seo = (away.get("names") or {}).get("seo") or away_name.lower()

            out.append({
                "id": f"{id_prefix}{contest_id}",
                "contest_id": contest_id,
                "date": utc_date,
                "time": _format_tipoff_iso(g, utc_date),
                "home": home_name,
                "away": away_name,
                "home_id": f"{lvl}_{home_seo}",
                "away_id": f"{lvl}_{away_seo}",
                "home_conf_seo": _extract_conf_seo(home),
                "away_conf_seo": _extract_conf_seo(away),
                "home_score": h_score,
                "away_score": a_score,
                "status": status_long,
                "status_short": status_short,
                "stage": g.get("bracketRound") or "",
                "league_id": lid,
                "league_name": lname,
            })
    return out


def _convert_team_boxscore(team_box: dict) -> dict:
    ts = team_box.get("teamStats") or {}
    reb = _parse_int(ts.get("totalRebounds"))
    orb = _parse_int(ts.get("offensiveRebounds"))
    drb = max(0, reb - orb)

    players = []
    for p in team_box.get("playerStats") or []:
        first = (p.get("firstName") or "").strip()
        last = (p.get("lastName") or "").strip()
        name = f"{first} {last}".strip() or "Unknown"
        players.append({
            "name": name,
            "pts": _parse_int(p.get("points")),
            "ast": _parse_int(p.get("assists")),
            "reb": _parse_int(p.get("totalRebounds")),
            "orb": _parse_int(p.get("offensiveRebounds")),
            "fgm": _parse_int(p.get("fieldGoalsMade")),
            "fga": _parse_int(p.get("fieldGoalsAttempted")),
            "ftm": _parse_int(p.get("freeThrowsMade")),
            "fta": _parse_int(p.get("freeThrowsAttempted")),
            "3pm": _parse_int(p.get("threePointsMade")),
            "3pa": _parse_int(p.get("threePointsAttempted")),
            "tov": _parse_int(p.get("turnovers")),
            "stl": _parse_int(p.get("steals")),
            "blk": _parse_int(p.get("blockedShots")),
            "min": str(p.get("minutesPlayed") or "0"),
        })

    return {
        "pts": _parse_int(ts.get("points")),
        "fgm": _parse_int(ts.get("fieldGoalsMade")),
        "fga": _parse_int(ts.get("fieldGoalsAttempted")),
        "ftm": _parse_int(ts.get("freeThrowsMade")),
        "fta": _parse_int(ts.get("freeThrowsAttempted")),
        "3pm": _parse_int(ts.get("threePointsMade")),
        "3pa": _parse_int(ts.get("threePointsAttempted")),
        "reb": reb,
        "orb": orb,
        "drb": drb,
        "ast": _parse_int(ts.get("assists")),
        "stl": _parse_int(ts.get("steals")),
        "blk": _parse_int(ts.get("blockedShots")),
        "tov": _parse_int(ts.get("turnovers")),
        "players": players,
    }


def fetch_ncaa_boxscore(contest_id: str) -> dict | None:
    """
    Fetch box score for an NCAA contest (D1 or D2) and convert into the V2
    'stats' schema: {'home': {...}, 'away': {...}} or None if unavailable.
    """
    cid = strip_ncaa_game_prefix(contest_id)
    data = _get_json(f"/game/{cid}/boxscore", timeout=20)
    if not data:
        return None

    teams_meta = data.get("teams") or []
    box_list = data.get("teamBoxscore") or []
    if len(teams_meta) < 2 or len(box_list) < 2:
        return None

    home_tid = next((str(t.get("teamId")) for t in teams_meta if t.get("isHome")), None)
    away_tid = next((str(t.get("teamId")) for t in teams_meta if not t.get("isHome")), None)
    if not home_tid or not away_tid:
        return None

    by_tid = {str(b.get("teamId")): b for b in box_list}
    if home_tid not in by_tid or away_tid not in by_tid:
        return None

    home_stats = _convert_team_boxscore(by_tid[home_tid])
    away_stats = _convert_team_boxscore(by_tid[away_tid])
    if home_stats["fga"] <= 0 or away_stats["fga"] <= 0:
        return None

    return {"home": home_stats, "away": away_stats}


def fetch_ncaa_period_scores(contest_id: str, division: str | None = None) -> tuple[int | None, int | None, dict | None]:
    """Fetch halftime scores and full period breakdown for a finished NCAA contest."""
    cid = strip_ncaa_game_prefix(contest_id)
    data = _get_json(f"/game/{cid}", timeout=15)
    if not data:
        return None, None, None
    contests = data.get("contests") or []
    if not contests:
        return None, None, None

    ordered_periods = []
    by_period = {}
    for line in contests[0].get("linescores") or []:
        per = str(line.get("period") or "").strip()
        if not per:
            continue
        pair = (_parse_score(line.get("home")), _parse_score(line.get("visit")))
        by_period[per] = pair
        ordered_periods.append((per, pair))

    if not by_period:
        return None, None, None

    is_four_quarters = (division == "women") or (division != "men" and ("3" in by_period or "4" in by_period))

    if is_four_quarters:
        h1, a1 = by_period.get("1", (None, None))
        h2, a2 = by_period.get("2", (None, None))
        ht_home = (h1 + h2) if (h1 is not None and h2 is not None) else None
        ht_away = (a1 + a2) if (a1 is not None and a2 is not None) else None
        reg_keys = ("1", "2", "3", "4")
        label_map = {"1": "Q1", "2": "Q2", "3": "Q3", "4": "Q4"}
        fmt = "quarters"
    else:
        ht_home, ht_away = by_period.get("1", (None, None))
        reg_keys = ("1", "2")
        label_map = {"1": "1H", "2": "2H"}
        fmt = "halves"

    periods = []
    for k in reg_keys:
        ph, pa = by_period.get(k, (None, None))
        if ph is not None and pa is not None:
            periods.append({"label": label_map[k], "home": ph, "away": pa})

    ot_h, ot_a, has_ot = 0, 0, False
    reg_set = set(reg_keys)
    for per, (ph, pa) in ordered_periods:
        if per not in reg_set and ph is not None and pa is not None:
            ot_h += ph
            ot_a += pa
            has_ot = True

    period_scores = None
    if len(periods) == len(reg_keys):
        period_scores = {"format": fmt, "periods": periods}
        if has_ot:
            period_scores["overtime"] = {"home": ot_h, "away": ot_a}

    return ht_home, ht_away, period_scores


def fetch_ncaa_halftime(contest_id: str, division: str | None = None) -> tuple[int | None, int | None]:
    """Fetch 1H home/away score for a finished NCAA contest (period 1 for 2-half games; Q1+Q2 for 4-quarter games)."""
    ht_home, ht_away, _ = fetch_ncaa_period_scores(contest_id, division=division)
    return ht_home, ht_away
