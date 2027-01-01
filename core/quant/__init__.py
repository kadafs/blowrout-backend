"""
core/quant
==========
Shared quantitative building blocks across all sport engines:
  - ridge_srs: Opponent-adjusted Ridge offense/defense + pace/efficiency + volatility solver
  - ev_scanner: Multi-book de-vigging, outlier/stale guard, Kelly sizing, EV tiers
  - walkforward: Zero-lookahead date guards, LogLoss/Brier, calibration buckets, ROI simulation
"""

from core.quant.ev_scanner import (
    devig_odds,
    evaluate_offer,
    fair_odds,
    scan_consensus_market,
)
from core.quant.flashscore import (
    fetch_flashscore_http,
    make_flashscore_session,
    parse_flashscore_chunks,
)
from core.quant.ridge_srs import (
    project_ridge_matchup,
    solve_ridge_ratings,
)
from core.quant.walkforward import (
    assert_zero_lookahead,
    binary_logloss,
    brier_score,
    calibration_buckets,
    roi_summary,
    slice_pre_cutoff,
    three_way_logloss,
)

__all__ = [
    "assert_zero_lookahead",
    "binary_logloss",
    "brier_score",
    "calibration_buckets",
    "devig_odds",
    "evaluate_offer",
    "fair_odds",
    "fetch_flashscore_http",
    "make_flashscore_session",
    "parse_flashscore_chunks",
    "project_ridge_matchup",
    "roi_summary",
    "scan_consensus_market",
    "slice_pre_cutoff",
    "solve_ridge_ratings",
    "three_way_logloss",
]
