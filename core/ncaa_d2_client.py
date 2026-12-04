"""
core/ncaa_d2_client.py
======================
Backwards-compatible wrapper exposing NCAA Division II (Men: 9116, Women: 9423)
helpers backed by core/ncaa_api_client.py.
"""

from core.ncaa_api_client import (
    NCAA_D2_LEAGUE_IDS,
    NCAA_D2_MEN_LID,
    NCAA_D2_WOMEN_LID,
    fetch_ncaa_boxscore as fetch_d2_boxscore,
    fetch_ncaa_halftime as fetch_d2_halftime,
    fetch_ncaa_scoreboard,
)


def fetch_d2_scoreboard(date_str: str, division: str = "men", match_utc_date: bool = True) -> list[dict]:
    """Fetch NCAA D2 scoreboard games for YYYY-MM-DD and division ('men' or 'women')."""
    return fetch_ncaa_scoreboard(date_str, division=division, level="d2", match_utc_date=match_utc_date)
