"""
core/quant/walkforward.py
=========================
Strict zero-lookahead slicing, probabilistic calibration, and ROI simulation
utilities matching the promotion gates for all `ncaa-api` sport engines.
"""

from __future__ import annotations

import math
from typing import Any, Iterable, Mapping, Sequence


def slice_pre_cutoff(
    records: Iterable[Mapping[str, Any]],
    cutoff_date: str,
    *,
    date_key: str = "date",
) -> list[Mapping[str, Any]]:
    """Return records strictly prior to `cutoff_date` (`record_date < cutoff_date`)."""
    cut = str(cutoff_date)[:10]
    return [r for r in records if str(r.get(date_key) or "")[:10] < cut]


def assert_zero_lookahead(
    records: Iterable[Mapping[str, Any]],
    cutoff_date: str,
    *,
    date_key: str = "date",
) -> None:
    """Raise AssertionError if any record date is on or after `cutoff_date`."""
    cut = str(cutoff_date)[:10]
    leaked = [str(r.get(date_key) or "")[:10] for r in records if str(r.get(date_key) or "")[:10] >= cut]
    if leaked:
        raise AssertionError(f"Zero-lookahead violation for cutoff {cut}: found {len(leaked)} records >= {cut} (first={leaked[0]})")


def binary_logloss(probs: Sequence[float], outcomes: Sequence[int]) -> float | None:
    if not probs or len(probs) != len(outcomes):
        return None
    total = 0.0
    for p, y in zip(probs, outcomes):
        pc = max(1e-6, min(1.0 - 1e-6, float(p)))
        yi = int(y)
        total += -(yi * math.log(pc) + (1 - yi) * math.log(1.0 - pc))
    return round(total / len(probs), 5)


def brier_score(probs: Sequence[float], outcomes: Sequence[int]) -> float | None:
    if not probs or len(probs) != len(outcomes):
        return None
    total = sum((float(p) - int(y)) ** 2 for p, y in zip(probs, outcomes))
    return round(total / len(probs), 5)


def three_way_logloss(prob_triples: Sequence[Sequence[float]], outcome_indices: Sequence[int]) -> float | None:
    if not prob_triples or len(prob_triples) != len(outcome_indices):
        return None
    total = 0.0
    for triple, idx in zip(prob_triples, outcome_indices):
        pc = max(1e-6, min(1.0 - 1e-6, float(triple[int(idx)])))
        total += -math.log(pc)
    return round(total / len(prob_triples), 5)


def calibration_buckets(
    probs: Sequence[float],
    outcomes: Sequence[int],
    *,
    edges: Sequence[float] = (0.0, 0.25, 0.40, 0.50, 0.60, 0.70, 0.80, 1.01),
) -> list[dict[str, Any]]:
    if not probs or len(probs) != len(outcomes):
        return []
    out: list[dict[str, Any]] = []
    for i in range(len(edges) - 1):
        lo, hi = float(edges[i]), float(edges[i + 1])
        pairs = [(float(p), int(y)) for p, y in zip(probs, outcomes) if lo <= float(p) < hi]
        if not pairs:
            continue
        n = len(pairs)
        pred_avg = sum(p for p, _ in pairs) / n
        act_rate = sum(y for _, y in pairs) / n
        out.append({
            "band": f"[{lo:.2f}, {min(1.0, hi):.2f})",
            "n": n,
            "avg_pred": round(pred_avg, 4),
            "actual_rate": round(act_rate, 4),
            "bias": round(act_rate - pred_avg, 4),
        })
    return out


def roi_summary(
    bets: Iterable[Mapping[str, Any]],
    *,
    ev_min: float | None = None,
    use_kelly: bool = False,
) -> dict[str, Any]:
    """
    Simulate settled bets (`won`: True/False/None for push, `odd`: decimal, optional `ev_pct`, `q_kelly_pct`).
    """
    wins = losses = pushes = 0
    staked = 0.0
    net = 0.0
    odds_list: list[float] = []
    for b in bets:
        if ev_min is not None and (b.get("ev_pct") is None or float(b["ev_pct"]) < ev_min):
            continue
        odd = float(b["odd"])
        stake = (max(0.1, float(b.get("q_kelly_pct") or 1.0)) / 100.0) if use_kelly else 1.0
        won = b.get("won")
        if won is None:
            pushes += 1
            continue
        staked += stake
        odds_list.append(odd)
        if bool(won):
            wins += 1
            net += stake * (odd - 1.0)
        else:
            losses += 1
            net -= stake

    n = wins + losses
    return {
        "bets": n,
        "wins": wins,
        "losses": losses,
        "pushes": pushes,
        "win_rate_pct": round(wins / n * 100.0, 2) if n else 0.0,
        "avg_odd": round(sum(odds_list) / len(odds_list), 3) if odds_list else None,
        "staked_units": round(staked, 2),
        "net_units": round(net, 2),
        "roi_pct": round(net / staked * 100.0, 2) if staked > 0 else 0.0,
    }
