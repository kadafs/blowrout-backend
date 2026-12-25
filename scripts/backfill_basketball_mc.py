"""
scripts/backfill_basketball_mc.py
=================================
Zero-lookahead backfill of Student-t (df=12) Quarter/Half Monte Carlo projections (`mc_sim`)
into cached `universal_predictions_*_v2.json` files and sync to Sports Analytics dashboard.

Uses ONLY strictly pre-game prediction fields (xpts_h, xpts_a, league_segment, market_total)
and never overwrites grades, actual scores, or smart-edge outputs.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import sys
import time
from typing import Any

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from core.basketball_mc_box_estimator import estimate_mc_game_profile
from core.basketball_quarter_mc import simulate_basketball_game_mc
from run_basketball_daily_v2 import classify_basketball_segment

BBALL_DIR = os.path.join(BASE_DIR, "data", "basketball")
DASH_DIR = os.path.abspath(os.path.join(BASE_DIR, "..", "Sports Analytics", "public", "data", "basketball"))


def backfill_file(path: str, n_sims: int = 8000, force: bool = False) -> tuple[int, int]:
    with open(path, "r", encoding="utf-8") as fp:
        payload = json.load(fp)

    rows = payload if isinstance(payload, list) else (payload.get("predictions") or payload.get("games") or [])
    if not isinstance(rows, list):
        return 0, 0

    date_hint = ""
    base = os.path.basename(path)
    if "universal_predictions_" in base:
        date_hint = base.replace("universal_predictions_", "").replace("_v2.json", "")[:10]

    updated = 0
    for g in rows:
        if not isinstance(g, dict):
            continue
        if g.get("mc_sim") is not None and not force:
            continue
        xh = round(float(g.get("xpts_h") or 0.0), 1)
        xa = round(float(g.get("xpts_a") or 0.0), 1)
        if xh <= 10.0 or xa <= 10.0:
            continue
        seg = g.get("league_segment")
        if not seg:
            seg, _ = classify_basketball_segment(
                g.get("country", ""),
                g.get("league", ""),
                home=g.get("home_team", ""),
                away=g.get("away_team", ""),
            )
        mctr = g.get("match_center") or {}
        sdi_h_val = (mctr.get("sdiH") or {}).get("avg_sdi")
        sdi_a_val = (mctr.get("sdiA") or {}).get("avg_sdi")
        prof = estimate_mc_game_profile(
            league_id=g.get("league_id"),
            date_str=str(g.get("date") or date_hint)[:10],
            home_team=g.get("home_team", ""),
            away_team=g.get("away_team", ""),
            segment=seg,
            adv_xpts_h=xh,
            adv_xpts_a=xa,
            sdi_h=sdi_h_val,
            sdi_a=sdi_a_val,
        )
        g["mc_sim"] = simulate_basketball_game_mc(
            xpts_h=prof["mc_xpts_h"],
            xpts_a=prof["mc_xpts_a"],
            segment=seg,
            market_total=g.get("market_total"),
            game_id=g.get("game_id"),
            home=g.get("home_team", ""),
            away=g.get("away_team", ""),
            n_sims=n_sims,
            margin_vol_mult=prof["margin_vol_mult"],
            total_vol_mult=prof["total_vol_mult"],
            mc_inputs=prof,
        )
        updated += 1

    if updated > 0 or force:
        with open(path, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, indent=2, ensure_ascii=False)

    return updated, len(rows)


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill mc_sim into recent universal basketball prediction files.")
    parser.add_argument("--last-files", type=int, default=14, help="Number of newest *_v2.json files to backfill (default: 14)")
    parser.add_argument("--n-sims", type=int, default=8000)
    parser.add_argument("--force", action="store_true", help="Recompute even if mc_sim is already populated")
    args = parser.parse_args()

    files = sorted(glob.glob(os.path.join(BBALL_DIR, "universal_predictions_*_v2.json")))
    targets = files[-args.last_files :] if args.last_files > 0 else files
    t0 = time.time()

    total_updated = 0
    total_games = 0
    synced = 0
    for fpath in targets:
        upd, cnt = backfill_file(fpath, n_sims=args.n_sims, force=args.force)
        total_updated += upd
        total_games += cnt
        fname = os.path.basename(fpath)
        print(f"  {fname}: added mc_sim to {upd}/{cnt} predictions")
        if os.path.exists(DASH_DIR):
            dash_target = os.path.join(DASH_DIR, fname)
            if os.path.exists(dash_target):
                shutil.copy2(fpath, dash_target)
                synced += 1

    print(f"\n[✓] Backfilled {total_updated}/{total_games} games across {len(targets)} files in {time.time() - t0:.2f}s (synced {synced} files to dashboard).")


if __name__ == "__main__":
    main()
