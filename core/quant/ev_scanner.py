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


def lookup_grid_ou(
    ou_map: Mapping[str, Mapping[str, float]] | None,
    line: float | str,
) -> dict[str, float] | None:
    """
    Exact or piecewise-linearly interpolated Over/Under probabilities for an arbitrary
    bookmaker line against a discrete line ladder (e.g. `134.5` on `[132.5, 136.5]`).
    """
    if not ou_map:
        return None
    try:
        target = float(line)
    except (TypeError, ValueError):
        return None
    pts = sorted((float(k), float(v["over"])) for k, v in ou_map.items() if v and "over" in v)
    if not pts:
        return None
    for k, ov in pts:
        if abs(k - target) < 1e-6:
            ov_c = max(0.005, min(0.995, ov))
            return {"over": round(ov_c, 4), "under": round(1.0 - ov_c, 4)}
    if target < pts[0][0]:
        if len(pts) >= 2:
            x0, y0 = pts[0]
            x1, y1 = pts[1]
            slope = (y1 - y0) / max(1e-6, x1 - x0)
            est = max(0.01, min(0.99, y0 + slope * (target - x0)))
        else:
            est = max(0.01, min(0.99, pts[0][1]))
        return {"over": round(est, 4), "under": round(1.0 - est, 4)}
    if target > pts[-1][0]:
        if len(pts) >= 2:
            x0, y0 = pts[-2]
            x1, y1 = pts[-1]
            slope = (y1 - y0) / max(1e-6, x1 - x0)
            est = max(0.01, min(0.99, y1 + slope * (target - x1)))
        else:
            est = max(0.01, min(0.99, pts[-1][1]))
        return {"over": round(est, 4), "under": round(1.0 - est, 4)}
    for i in range(len(pts) - 1):
        x0, y0 = pts[i]
        x1, y1 = pts[i + 1]
        if x0 <= target <= x1:
            t = (target - x0) / max(1e-6, x1 - x0)
            est = max(0.005, min(0.995, y0 + t * (y1 - y0)))
            return {"over": round(est, 4), "under": round(1.0 - est, 4)}
    return None


def lookup_grid_hcp(
    hcp_map: Mapping[str, Mapping[str, float]] | None,
    home_line: float | str,
) -> dict[str, float] | None:
    """
    Exact or piecewise-linearly interpolated Home/Away Asian handicap cover probabilities
    for an arbitrary bookmaker spread line (Home-referenced, e.g. `-3.0` or `+4.5`).
    """
    if not hcp_map:
        return None
    try:
        target = float(home_line)
    except (TypeError, ValueError):
        return None
    pts = sorted(
        (float(v["line"]), float(v["home_cover"]))
        for v in hcp_map.values()
        if isinstance(v, Mapping) and "line" in v and "home_cover" in v
    )
    if not pts:
        return None
    for k, hc in pts:
        if abs(k - target) < 1e-6:
            hc_c = max(0.005, min(0.995, hc))
            return {"home_cover": round(hc_c, 4), "away_cover": round(1.0 - hc_c, 4), "line": target}
    if target < pts[0][0]:
        if len(pts) >= 2:
            x0, y0 = pts[0]
            x1, y1 = pts[1]
            slope = (y1 - y0) / max(1e-6, x1 - x0)
            est = max(0.01, min(0.99, y0 + slope * (target - x0)))
        else:
            est = max(0.01, min(0.99, pts[0][1]))
        return {"home_cover": round(est, 4), "away_cover": round(1.0 - est, 4), "line": target}
    if target > pts[-1][0]:
        if len(pts) >= 2:
            x0, y0 = pts[-2]
            x1, y1 = pts[-1]
            slope = (y1 - y0) / max(1e-6, x1 - x0)
            est = max(0.01, min(0.99, y1 + slope * (target - x1)))
        else:
            est = max(0.01, min(0.99, pts[-1][1]))
        return {"home_cover": round(est, 4), "away_cover": round(1.0 - est, 4), "line": target}
    for i in range(len(pts) - 1):
        x0, y0 = pts[i]
        x1, y1 = pts[i + 1]
        if x0 <= target <= x1:
            t = (target - x0) / max(1e-6, x1 - x0)
            est = max(0.005, min(0.995, y0 + t * (y1 - y0)))
            return {"home_cover": round(est, 4), "away_cover": round(1.0 - est, 4), "line": target}
    return None


def pick_balanced_ou_line(ou_map: Mapping[str, Mapping[str, float]] | None) -> tuple[str | None, dict[str, float] | None]:
    """Return `(line_str, {'over', 'under'})` from `ou_map` closest to a 50/50 fair price."""
    if not ou_map:
        return None, None
    best_k = min(ou_map.keys(), key=lambda k: abs(float(ou_map[k].get("over", 0.5)) - 0.5))
    entry = ou_map[best_k]
    return best_k, {"over": float(entry["over"]), "under": float(entry["under"])}


def pick_balanced_hcp_line(hcp_map: Mapping[str, Mapping[str, float]] | None) -> dict[str, float] | None:
    """Return handicap entry from `hcp_map` closest to a 50/50 fair spread."""
    if not hcp_map:
        return None
    best_k = min(hcp_map.keys(), key=lambda k: abs(float(hcp_map[k].get("home_cover", 0.5)) - 0.5))
    ent = hcp_map[best_k]
    return {
        "line": float(ent["line"]),
        "home_cover": float(ent["home_cover"]),
        "away_cover": float(ent["away_cover"]),
    }


def slim_market_odds(odds: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Compact market consensus payload stored cleanly in daily JSON without alt-ladder bloat."""
    if not odds:
        return None
    keep = (
        "source",
        "event_id",
        "books_count",
        "consensus_h2h_odds",
        "reg_consensus_odds",
        "total_line",
        "consensus_total_odds",
        "spread_line",
        "consensus_spread_odds",
        "p1_consensus_h2h_odds",
        "p1_total_line",
        "p1_consensus_total_odds",
        "p1_spread_line",
        "p1_consensus_spread_odds",
        "sets_total_line",
        "sets_consensus_odds",
        "set_spread_line",
        "set_consensus_spread_odds",
        "dnb_consensus_odds",
        "dc_consensus_odds",
    )
    out = {k: odds.get(k) for k in keep if odds.get(k) is not None}
    for q_key in ("h2h_quotes", "total_quotes", "spread_quotes", "p1_total_quotes"):
        qs = odds.get(q_key)
        if qs:
            out[q_key] = qs[:5]
    return out


def build_market_fields(
    odds: Mapping[str, Any] | None,
    *,
    ft_totals_ou: Mapping[str, Any] | None = None,
    ft_handicaps: Mapping[str, Any] | None = None,
    p1_totals_ou: Mapping[str, Any] | None = None,
    p1_handicaps: Mapping[str, Any] | None = None,
    sets_totals_ou: Mapping[str, Any] | None = None,
    set_handicaps: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Build normalized top-level bookmaker fields (`market_total`, `market_spread`, `odds_*`)
    plus `market_eval` evaluating exact model probabilities at each live sportsbook line.
    """
    if not odds:
        return {}
    t_line = odds.get("total_line")
    t_odds = odds.get("consensus_total_odds") or []
    s_line = odds.get("spread_line")
    s_odds = odds.get("consensus_spread_odds") or []
    ml_odds = odds.get("consensus_h2h_odds") or []

    market_eval: dict[str, Any] = {}
    if t_line is not None and ft_totals_ou:
        ou = lookup_grid_ou(ft_totals_ou, t_line)
        if ou:
            o_odd = t_odds[0] if len(t_odds) >= 2 else None
            u_odd = t_odds[1] if len(t_odds) >= 2 else None
            market_eval["total"] = {
                "line": round(float(t_line), 2),
                "over_prob": ou["over"],
                "under_prob": ou["under"],
                "over_odd": o_odd,
                "under_odd": u_odd,
                "ev_over": round((ou["over"] * o_odd - 1.0) * 100.0, 2) if o_odd else None,
                "ev_under": round((ou["under"] * u_odd - 1.0) * 100.0, 2) if u_odd else None,
            }

    if s_line is not None and ft_handicaps:
        hcp = lookup_grid_hcp(ft_handicaps, s_line)
        if hcp:
            ho = s_odds[0] if len(s_odds) >= 2 else None
            ao = s_odds[1] if len(s_odds) >= 2 else None
            market_eval["spread"] = {
                "line": round(float(s_line), 2),
                "home_cover": hcp["home_cover"],
                "away_cover": hcp["away_cover"],
                "home_odd": ho,
                "away_odd": ao,
                "ev_home": round((hcp["home_cover"] * ho - 1.0) * 100.0, 2) if ho else None,
                "ev_away": round((hcp["away_cover"] * ao - 1.0) * 100.0, 2) if ao else None,
            }

    p1_line = odds.get("p1_total_line")
    p1_odds = odds.get("p1_consensus_total_odds") or []
    if p1_line is not None and p1_totals_ou:
        p1_ou = lookup_grid_ou(p1_totals_ou, p1_line)
        if p1_ou:
            o1 = p1_odds[0] if len(p1_odds) >= 2 else None
            u1 = p1_odds[1] if len(p1_odds) >= 2 else None
            market_eval["p1_total"] = {
                "line": round(float(p1_line), 2),
                "over_prob": p1_ou["over"],
                "under_prob": p1_ou["under"],
                "over_odd": o1,
                "under_odd": u1,
            }

    p1_sp = odds.get("p1_spread_line")
    p1_sp_odds = odds.get("p1_consensus_spread_odds") or []
    if p1_sp is not None and p1_handicaps:
        p1_h = lookup_grid_hcp(p1_handicaps, p1_sp)
        if p1_h:
            market_eval["p1_spread"] = {
                "line": round(float(p1_sp), 2),
                "home_cover": p1_h["home_cover"],
                "away_cover": p1_h["away_cover"],
                "home_odd": p1_sp_odds[0] if len(p1_sp_odds) >= 2 else None,
                "away_odd": p1_sp_odds[1] if len(p1_sp_odds) >= 2 else None,
            }

    sets_ln = odds.get("sets_total_line")
    sets_odds = odds.get("sets_consensus_odds") or []
    if sets_ln is not None and sets_totals_ou:
        s_ou = lookup_grid_ou(sets_totals_ou, sets_ln)
        if s_ou:
            market_eval["sets_total"] = {
                "line": round(float(sets_ln), 2),
                "over_prob": s_ou["over"],
                "under_prob": s_ou["under"],
                "over_odd": sets_odds[0] if len(sets_odds) >= 2 else None,
                "under_odd": sets_odds[1] if len(sets_odds) >= 2 else None,
            }

    set_sp = odds.get("set_spread_line")
    set_sp_odds = odds.get("set_consensus_spread_odds") or []
    if set_sp is not None and set_handicaps:
        sh = lookup_grid_hcp(set_handicaps, set_sp)
        if sh:
            market_eval["set_spread"] = {
                "line": round(float(set_sp), 2),
                "home_cover": sh["home_cover"],
                "away_cover": sh["away_cover"],
                "home_odd": set_sp_odds[0] if len(set_sp_odds) >= 2 else None,
                "away_odd": set_sp_odds[1] if len(set_sp_odds) >= 2 else None,
            }

    fields: dict[str, Any] = {
        "odds_source": odds.get("source"),
        "market_total": round(float(t_line), 2) if t_line is not None else None,
        "odds_over": t_odds[0] if len(t_odds) >= 2 else None,
        "odds_under": t_odds[1] if len(t_odds) >= 2 else None,
        "market_spread": round(float(s_line), 2) if s_line is not None else None,
        "odds_spread_home": s_odds[0] if len(s_odds) >= 2 else None,
        "odds_spread_away": s_odds[1] if len(s_odds) >= 2 else None,
        "market_ml_odds": ml_odds if ml_odds else None,
        "market_eval": market_eval if market_eval else None,
    }
    return fields


def derive_team_totals(
    team_totals_ou: Mapping[str, Mapping[str, Mapping[str, float]]] | None,
    *,
    market_total: float | None = None,
    market_spread: float | None = None,
) -> dict[str, Any]:
    """
    Compute balanced ~50/50 fair team total lines (`tt_home`, `tt_away`) and, when both
    `market_total` and home `market_spread` exist, market-implied 0.5-rounded lines
    `0.5 * (Mkt O/U -/+ Mkt Hcp)` with model O/U probabilities via `lookup_grid_ou`.
    """
    out: dict[str, Any] = {}
    if not team_totals_ou:
        return out

    for side_key, key_prefix in (("home", "tt_home"), ("away", "tt_away")):
        side_map = team_totals_ou.get(side_key)
        bal_ln, bal_p = pick_balanced_ou_line(side_map)
        if bal_ln is not None and bal_p is not None:
            out[key_prefix] = bal_ln
            out[f"{key_prefix}_probs"] = bal_p

        if market_total is not None and market_spread is not None and side_map:
            sign = -1.0 if side_key == "home" else 1.0
            imp_val = round(0.5 * (float(market_total) + sign * float(market_spread)) * 2.0) / 2.0
            imp_probs = lookup_grid_ou(side_map, imp_val)
            if imp_probs:
                out[f"{key_prefix}_implied"] = {
                    "line": f"{imp_val:.1f}",
                    "over": imp_probs["over"],
                    "under": imp_probs["under"],
                }
    return out


def select_clean_top_play(
    edges: Sequence[Mapping[str, Any]],
    *,
    min_matches: int = 999,
    req_matches: int = 5,
    min_ev: float = 2.5,
    max_ev: float = 35.0,
    min_odd: float = 1.25,
    max_odd: float = 4.00,
    min_books: int = 2,
) -> dict[str, Any] | None:
    """Select the highest clean, executable +EV play filtering out thin-sample longshots."""
    if min_matches < req_matches:
        return None
    for e in edges:
        if e.get("stale_filtered"):
            continue
        ev = float(e.get("ev_pct") or 0.0)
        odd = float(e.get("book_odd") or 0.0)
        nb = int(e.get("book_count") or 0)
        if min_ev <= ev <= max_ev and min_odd <= odd <= max_odd and nb >= min_books:
            return dict(e)
    return None
