"""
fetch_ncaa_d2.py
================
Fetches finished NCAA Division II Men (9116) & Women (9423) games + box scores
from our self-hosted ncaa-api and writes them into:
  - data/historical/ncaa_d2_9116.json
  - data/historical/ncaa_d2_9423.json

Usage:
    python fetch_ncaa_d2.py                           # last 3 days (Men + Women)
    python fetch_ncaa_d2.py --days 35                 # backfill last 35 days
    python fetch_ncaa_d2.py --start 2026-10-30 --end 2026-12-03
    python fetch_ncaa_d2.py --date 2026-12-03         # fetches up to date (last 3 days)
    python fetch_ncaa_d2.py --no-boxscores            # skip per-game boxscore calls
"""

import os
import sys

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from core.ncaa_api_client import NCAA_D2_MEN_LID, NCAA_D2_WOMEN_LID
from core.ncaa_historical_sync import run_cli

DIVISIONS = [
    ("men", NCAA_D2_MEN_LID),
    ("women", NCAA_D2_WOMEN_LID),
]

if __name__ == "__main__":
    run_cli("d2", DIVISIONS, "Fetch NCAA D2 historical games & boxscores.")
