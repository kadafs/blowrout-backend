"""
fetch_ncaa_d1.py
================
Fetches finished NCAA Division I Men (116) & Women (423) games + box scores
from our self-hosted ncaa-api and writes them into:
  - data/historical/ncaa_d1_116.json
  - data/historical/ncaa_d1_423.json

Usage:
    python fetch_ncaa_d1.py                           # last 3 days (Men + Women)
    python fetch_ncaa_d1.py --start 2026-11-01 --end 2026-12-03
    python fetch_ncaa_d1.py --no-boxscores            # skip per-game boxscore calls
"""

import os
import sys

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from core.ncaa_api_client import NCAA_D1_MEN_LID, NCAA_D1_WOMEN_LID
from core.ncaa_historical_sync import run_cli

DIVISIONS = [
    ("men", NCAA_D1_MEN_LID),
    ("women", NCAA_D1_WOMEN_LID),
]

if __name__ == "__main__":
    run_cli("d1", DIVISIONS, "Fetch NCAA D1 historical games & boxscores.")
