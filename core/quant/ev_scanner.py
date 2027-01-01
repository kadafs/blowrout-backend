"""
core/quant/ev_scanner.py
========================
Unified de-vigging, stale-quote filtering, EV%, and Kelly sizing utilities
shared across Hockey, Darts, Handball, Volleyball, Tennis, Rugby, and Gridiron.
"""

from __future__ import annotations

import statistics
from typing import Any, Mapping, Sequence


def fair_odds(prob: float | None) -> float | None:
    if prob is None or prob <= 0.0:
        return None
    return round(min(999.0, 1.0 / float(prob)), 3)


def devig_odds(odds: Sequence[float | None]) -> list[float] | None:
    """
    Remove overround proportionally (multiplicative de-vig) from a 2-way or 3-way tuple.
    Returns normalized implied probabilities summing to 1.0, or None if invalid.
    """
    clean: list[float] = []
    for o in odds:
        if o is None:
            return None
        try:
            ov = float(o)
        except (TypeError, ValueError):
            return None
        if ov <= 1.01:
            return None
        clean.append(1.0 / ov)
    overround = sum(clean)
    if overround <= 0.90 or overround >= 1.35:
        return None
    return [p / overround for p in clean]


def evaluate_offer(
    model_prob: float | None,
    book_odd: float | None,
    *,
    market_fair_prob: float | None = None,
    ref_odd: float | None = None,
    median_odd: float | None = None,
    max_stale_ref_mult: float = 1.10,
    max_stale_med_mult: float = 1.12,
    kelly_frac: float = 0.25,
    bet_ev_floor: float = 2.5,
    lean_ev_floor: float = 0.5,
) -> dict[str, Any] | None:
    """
    Evaluate a single decimal bookmaker quote with stale-book guards and quarter-Kelly.
    """
    if model_prob is None or book_odd is None:
        return None
    try:
        p = float(model_prob)
        odd = float(book_odd)
    except (TypeError, ValueError):
        return None
    if not (0.0 < p < 1.0) or odd <= 1.01:
        return None

    stale = False
    if ref_odd is not None and odd > float(ref_odd) * max_stale_ref_mult:
        stale = True
    if median_odd is not None and odd > float(median_odd) * max_stale_med_mult:
        stale = True

    implied = 1.0 / odd
    ev_pct = (p * odd - 1.0) * 100.0
    ev_mkt_pct = ((float(market_fair_prob) * odd - 1.0) * 100.0) if (market_fair_prob is not None and 0.0 < market_fair_prob < 1.0) else None
    b = odd - 1.0
    kelly_full = max(0.0, (p * odd - 1.0) / b) if b > 0 else 0.0
    q_kelly_pct = kelly_full * float(kelly_frac) * 100.0

    if stale:
        tier = "STALE_FILTERED"
    elif ev_pct >= bet_ev_floor:
        tier = "BET"
    elif ev_pct >= lean_ev_floor:
        tier = "LEAN"
    else:
        tier = "PASS"

    return {
        "model_prob": round(p, 4),
        "book_odd": round(odd, 3),
        "implied_prob": round(implied, 4),
        "market_fair_prob": round(float(market_fair_prob), 4) if market_fair_prob is not None else None,
        "ev_pct": round(ev_pct, 2),
        "ev_mkt_pct": round(ev_mkt_pct, 2) if ev_mkt_pct is not None else None,
        "q_kelly_pct": round(q_kelly_pct, 2),
        "stale_filtered": stale,
        "tier": tier,
    }


def scan_consensus_market(
    side_names: Sequence[str],
    model_probs: Sequence[float | None],
    book_quotes: Sequence[Mapping[str, Any]],
    *,
    anchor_book: str = "pinnacle",
    min_books: int = 1,
    kelly_frac: float = 0.25,
    bet_ev_floor: float = 2.5,
    lean_ev_floor: float = 0.5,
) -> list[dict[str, Any]]:
    """
    Scan multi-book quotes `[{"book": "pinnacle", "odds": [1.91, 1.91]}, ...]` across 2-way
    or 3-way markets, computing de-vigged median/anchor fair probabilities and best clean EV.
    """
    if len(side_names) != len(model_probs) or not side_names:
        return []

    k = len(side_names)
    fair_probs_by_side: list[list[float]] = [[] for _ in range(k)]
    raw_odds_by_side: list[list[tuple[float, str]]] = [[] for _ in range(k)]
    anchor_fair: list[float] | None = None
    anchor_raw: list[float] | None = None

    for q in book_quotes:
        book = str(q.get("book") or "Unknown")
        odds = q.get("odds") or []
        if len(odds) != k:
            continue
        dev = devig_odds(odds)
        if dev is None:
            continue
        is_anchor = book.strip().lower() == anchor_book.strip().lower()
        if is_anchor:
            anchor_fair = dev
            anchor_raw = [float(o) for o in odds]
        for idx in range(k):
            fair_probs_by_side[idx].append(dev[idx])
            raw_odds_by_side[idx].append((float(odds[idx]), book))

    if len(raw_odds_by_side[0]) < min_books:
        return []

    results: list[dict[str, Any]] = []
    for idx, name in enumerate(side_names):
        mp = model_probs[idx]
        qlist = raw_odds_by_side[idx]
        if mp is None or not qlist:
            continue
        med_odd = statistics.median([o for o, _ in qlist])
        ref_odd = anchor_raw[idx] if anchor_raw is not None else med_odd
        mkt_fair = anchor_fair[idx] if anchor_fair is not None else statistics.median(fair_probs_by_side[idx])

        clean = [(o, bk) for o, bk in qlist if o <= ref_odd * 1.10 and o <= med_odd * 1.12]
        if clean:
            best_odd, best_book = max(clean, key=lambda x: x[0])
        else:
            best_odd, best_book = min(qlist, key=lambda x: abs(x[0] - med_odd))

        ev_res = evaluate_offer(
            mp,
            best_odd,
            market_fair_prob=mkt_fair,
            ref_odd=ref_odd,
            median_odd=med_odd,
            kelly_frac=kelly_frac,
            bet_ev_floor=bet_ev_floor,
            lean_ev_floor=lean_ev_floor,
        )
        if ev_res is not None:
            results.append({
                "market": str(name),
                "book": best_book,
                "book_count": len(qlist),
                "median_odd": round(med_odd, 3),
                "anchor_odd": round(anchor_raw[idx], 3) if anchor_raw is not None else None,
                **ev_res,
            })

    return sorted(results, key=lambda r: float(r.get("ev_pct") or -999.0), reverse=True)
