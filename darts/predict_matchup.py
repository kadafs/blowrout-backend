"""
Daily PDC Darts Matchup Predictor, Event Slate Scanner & Sportsbook EV Calculator.

Examples:
  # Single matchup (Best of 11):
  python darts/predict_matchup.py --home "Littler" --away "Humphries" --best-of 11

  # With sportsbook odds for EV% + Kelly edge scanning:
  python darts/predict_matchup.py --home "Dobey" --away "Cross" --best-of 11 \
    --odds-home 1.72 --odds-away 2.15 \
    --line-legs 9.5 --odds-legs-over 2.05 --odds-legs-under 1.78 \
    --line-180s 4.5 --odds-180-over 1.90 --odds-180-under 1.90

  # Scan live/upcoming matches on a DartConnect event:
  python darts/predict_matchup.py --event pdcpc26e34

  # Scan batch matchups from JSON/CSV:
  python darts/predict_matchup.py --slate slate.json
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import json
from pathlib import Path
import re
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from darts.fetch_dartconnect import DATA_DIR, JSON_PATH, fetch_upcoming_matches, init_tv_session, load_matches_store
from darts.monte_carlo_darts import predict_consensus
from darts.player_profiles import (
    PlayerProfile,
    ZeroLookaheadProfiler,
    extract_appearances,
    group_by_event_date,
)
from darts.top_down_darts import race_to_for_round


def parse_odds_to_decimal(odds_val: float | str | None) -> float | None:
    """Convert decimal (>= 1.01) or American (-110 / +150) odds into decimal multiplier."""
    if odds_val is None:
        return None
    s = str(odds_val).strip()
    if not s:
        return None
    val = float(s)
    # Interpret integers/numbers >= 100 or <= -100 as American odds
    if val >= 100.0:
        return round(1.0 + val / 100.0, 4)
    if val <= -100.0:
        return round(1.0 + 100.0 / abs(val), 4)
    if val > 1.0:
        return round(val, 4)
    raise ValueError(f"Invalid odds value: {odds_val}")


def decimal_to_american(dec: float) -> str:
    if dec >= 2.0:
        return f"+{round((dec - 1.0) * 100)}"
    if dec <= 1.01:
        return "-10000"
    return f"{round(-100 / (dec - 1.0))}"


def calc_ev_and_kelly(p_model: float, dec_odds: float) -> dict[str, Any]:
    """Compute Expected Value %, Edge %, and conservative Quarter-Kelly stake (% of bankroll)."""
    b = dec_odds - 1.0
    ev = p_model * dec_odds - 1.0
    implied = 1.0 / dec_odds
    edge = p_model - implied
    full_kelly = max(0.0, (p_model * dec_odds - 1.0) / b) if b > 0 else 0.0
    q_kelly = min(0.05, 0.25 * full_kelly)
    tier = "BET" if ev >= 0.04 else ("LEAN" if ev >= 0.02 else "PASS")
    return {
        "model_prob": round(p_model, 4),
        "book_decimal": round(dec_odds, 3),
        "book_implied": round(implied, 4),
        "ev_pct": round(ev * 100.0, 2),
        "edge_pct": round(edge * 100.0, 2),
        "q_kelly_pct": round(q_kelly * 100.0, 2),
        "tier": tier,
    }


def _norm_tokens(s: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (s or "").lower())


def resolve_player_name(query: str, known_players: list[str]) -> str:
    """Resolve 'First Last' or 'Last, First' or partial name cleanly to canonical DB name."""
    q_clean = query.strip().lower()
    if not q_clean:
        raise ValueError("Empty player name query.")

    # Exact case-insensitive match
    for p in known_players:
        if p.lower() == q_clean:
            return p

    # Exact swapped 'First Last' <-> 'Last, First' match
    q_toks = set(_norm_tokens(query))
    exact_token_matches = [p for p in known_players if set(_norm_tokens(p)) == q_toks]
    if len(exact_token_matches) == 1:
        return exact_token_matches[0]

    # Substring match across 'Last, First' or reversed 'First Last'
    sub_matches = []
    for p in known_players:
        if "," in p:
            last, first = [x.strip() for x in p.split(",", 1)]
            rev = f"{first} {last}".lower()
        else:
            rev = p.lower()
        if q_clean in p.lower() or q_clean in rev or q_toks.issubset(set(_norm_tokens(p))):
            sub_matches.append(p)

    if len(sub_matches) == 1:
        return sub_matches[0]
    if len(sub_matches) > 1:
        raise ValueError(f"Ambiguous player query '{query}'; matches: {sub_matches[:8]}")
    raise ValueError(f"Unknown player '{query}' (not found in {len(known_players)} database players).")


def build_latest_profiler(
    data_path: Path = JSON_PATH,
    as_of_date: str | None = None,
) -> tuple[ZeroLookaheadProfiler, dict[str, int], str]:
    """
    Ingest historical matches strictly before target as_of_date.
    Default: next day after latest match in dataset (all cached matches ingested).
    """
    matches = load_matches_store(data_path)
    ordered = extract_appearances(matches)
    batches = group_by_event_date(ordered)
    if not batches:
        raise RuntimeError(f"No matches found in {data_path}")

    latest_date = batches[-1][0]
    if as_of_date is None:
        dt = datetime.strptime(latest_date, "%Y-%m-%d") + timedelta(days=1)
        target_date = dt.strftime("%Y-%m-%d")
    else:
        target_date = as_of_date

    profiler = ZeroLookaheadProfiler()
    match_counts: dict[str, int] = {}
    for d, batch in batches:
        if d < target_date:
            profiler.ingest_day_batch(batch)
            for m, _, _ in batch:
                for side in ("home", "away"):
                    nm = m[side]["name"]
                    match_counts[nm] = match_counts.get(nm, 0) + 1

    return profiler, match_counts, target_date


def _best_ou_summary(ou_map: dict[str, dict[str, float]]) -> list[tuple[str, float, float]]:
    return sorted(
        ((k, v["over"], v["under"]) for k, v in ou_map.items()),
        key=lambda x: abs(x[1] - 0.5),
    )


def evaluate_odds_edges(
    pred: dict[str, Any],
    odds_cfg: dict[str, Any],
) -> list[dict[str, Any]]:
    """Compare Consensus probabilities against user/sportsbook odds."""
    c = pred["consensus"]
    edges: list[dict[str, Any]] = []

    oh = parse_odds_to_decimal(odds_cfg.get("odds_home"))
    oa = parse_odds_to_decimal(odds_cfg.get("odds_away"))
    if oh:
        edges.append({"market": f"ML {pred['home']}", **calc_ev_and_kelly(c["p_home_win"], oh)})
    if oa:
        edges.append({"market": f"ML {pred['away']}", **calc_ev_and_kelly(c["p_away_win"], oa)})

    # Optional Leg/Set Handicap e.g. home -1.5 / +1.5
    unit_lbl = "Sets" if pred.get("format_type") == "sets" else "Legs"
    hcap_line = odds_cfg.get("hcap_home")
    oh_hcap = parse_odds_to_decimal(odds_cfg.get("odds_hcap_home"))
    oa_hcap = parse_odds_to_decimal(odds_cfg.get("odds_hcap_away"))
    if hcap_line is not None:
        key = f"home_{float(hcap_line):+.1f}"
        if key in c["handicaps"]:
            p_cov = c["handicaps"][key]
            if oh_hcap:
                edges.append({"market": f"{pred['home']} {float(hcap_line):+.1f} {unit_lbl}", **calc_ev_and_kelly(p_cov, oh_hcap)})
            if oa_hcap:
                edges.append({"market": f"{pred['away']} {-float(hcap_line):+.1f} {unit_lbl}", **calc_ev_and_kelly(1.0 - p_cov, oa_hcap)})

    # Total Legs/Sets O/U
    line_legs = odds_cfg.get("line_legs")
    o_ov = parse_odds_to_decimal(odds_cfg.get("odds_legs_over"))
    o_un = parse_odds_to_decimal(odds_cfg.get("odds_legs_under"))
    if line_legs is not None:
        lk = f"{float(line_legs):.1f}"
        if lk in c["total_legs_ou"]:
            if o_ov:
                edges.append({"market": f"Total {unit_lbl} Over {lk}", **calc_ev_and_kelly(c["total_legs_ou"][lk]["over"], o_ov)})
            if o_un:
                edges.append({"market": f"Total {unit_lbl} Under {lk}", **calc_ev_and_kelly(c["total_legs_ou"][lk]["under"], o_un)})

    # Total 180s O/U
    line_180 = odds_cfg.get("line_180s")
    o180_ov = parse_odds_to_decimal(odds_cfg.get("odds_180_over"))
    o180_un = parse_odds_to_decimal(odds_cfg.get("odds_180_under"))
    if line_180 is not None:
        lk = f"{float(line_180):.1f}"
        if lk in c["total_180s_ou"]:
            if o180_ov:
                edges.append({"market": f"Total 180s Over {lk}", **calc_ev_and_kelly(c["total_180s_ou"][lk]["over"], o180_ov)})
            if o180_un:
                edges.append({"market": f"Total 180s Under {lk}", **calc_ev_and_kelly(c["total_180s_ou"][lk]["under"], o180_un)})

    # Most 180s H2H (3-way or DNB)
    om_h = parse_odds_to_decimal(odds_cfg.get("odds_most_180_home"))
    om_d = parse_odds_to_decimal(odds_cfg.get("odds_most_180_draw"))
    om_a = parse_odds_to_decimal(odds_cfg.get("odds_most_180_away"))
    m180 = c.get("most_180s") or {}
    if om_h and m180:
        p_use = m180["home"] if om_d else m180["home_dnb"]
        lbl_sfx = "" if om_d else " (DNB)"
        edges.append({"market": f"Most 180s {pred['home']}{lbl_sfx}", **calc_ev_and_kelly(p_use, om_h)})
    if om_d and m180:
        edges.append({"market": "Most 180s Tie", **calc_ev_and_kelly(m180["draw"], om_d)})
    if om_a and m180:
        p_use = m180["away"] if om_d else m180["away_dnb"]
        lbl_sfx = "" if om_d else " (DNB)"
        edges.append({"market": f"Most 180s {pred['away']}{lbl_sfx}", **calc_ev_and_kelly(p_use, om_a)})

    # Highest Match Checkout O/U
    line_ho = odds_cfg.get("line_high_out")
    oho_ov = parse_odds_to_decimal(odds_cfg.get("odds_high_out_over"))
    oho_un = parse_odds_to_decimal(odds_cfg.get("odds_high_out_under"))
    ho_ou = c.get("high_out_ou") or {}
    if line_ho is not None:
        lk = f"{float(line_ho):.1f}"
        if lk in ho_ou:
            if oho_ov:
                edges.append({"market": f"Highest Checkout Over {lk}", **calc_ev_and_kelly(ho_ou[lk]["over"], oho_ov)})
            if oho_un:
                edges.append({"market": f"Highest Checkout Under {lk}", **calc_ev_and_kelly(ho_ou[lk]["under"], oho_un)})

    # Total 100+ Checkouts O/U
    line_co100 = odds_cfg.get("line_co100")
    oco_ov = parse_odds_to_decimal(odds_cfg.get("odds_co100_over"))
    oco_un = parse_odds_to_decimal(odds_cfg.get("odds_co100_under"))
    co_ou = c.get("co_100_plus_ou") or {}
    if line_co100 is not None:
        lk = f"{float(line_co100):.1f}"
        if lk in co_ou:
            if oco_ov:
                edges.append({"market": f"Total 100+ CO Over {lk}", **calc_ev_and_kelly(co_ou[lk]["over"], oco_ov)})
            if oco_un:
                edges.append({"market": f"Total 100+ CO Under {lk}", **calc_ev_and_kelly(co_ou[lk]["under"], oco_un)})

    edges.sort(key=lambda e: -e["ev_pct"])
    return edges


def predict_single(
    profiler: ZeroLookaheadProfiler,
    home_name: str,
    away_name: str,
    target_date: str,
    race_to: int = 6,
    round_code: str | None = None,
    format_type: str = "legs",
    p_home_starts: float = 0.50,
    mc_sims: int = 6000,
    odds_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build PlayerProfiles and generate full Top-Down + Monte Carlo + EV output."""
    tour = profiler.tour_baseline()
    hp = profiler.build_profile(home_name, target_date)
    ap = profiler.build_profile(away_name, target_date)
    res = predict_consensus(
        hp,
        ap,
        round_code=round_code,
        race_to=race_to,
        format_type=format_type,
        p_home_starts_leg1=p_home_starts,
        tour=tour,
        mc_sims=mc_sims,
        seed=42,
    )
    res["profiles"] = {
        "home": {
            "matches_played": hp.matches_played,
            "elo": round(hp.elo, 1),
            "three_da": round(hp.three_da, 2),
            "three_da_recent": round(hp.three_da_recent, 2),
            "fir9": round(hp.fir9, 2),
            "fir9_recent": round(hp.fir9_recent, 2),
            "fir9_3da_gap": round(hp.fir9_3da_gap, 2),
            "coe_pct": round(hp.coe * 100.0, 1),
            "coe_recent_pct": round(hp.coe_recent * 100.0, 1),
            "hold_pct": round(hp.hold_pct * 100.0, 1),
            "hold_recent_pct": round(hp.hold_pct_recent * 100.0, 1),
            "break_pct": round(hp.break_pct * 100.0, 1),
            "break_recent_pct": round(hp.break_pct_recent * 100.0, 1),
            "r180_per_leg": round(hp.r180_per_leg, 3),
            "r180_per_leg_recent": round(hp.r180_per_leg_recent, 3),
            "r180_per_visit": round(hp.r180_per_visit, 4),
            "avg_win_darts": round(hp.avg_win_darts, 2),
        },
        "away": {
            "matches_played": ap.matches_played,
            "elo": round(ap.elo, 1),
            "three_da": round(ap.three_da, 2),
            "three_da_recent": round(ap.three_da_recent, 2),
            "fir9": round(ap.fir9, 2),
            "fir9_recent": round(ap.fir9_recent, 2),
            "fir9_3da_gap": round(ap.fir9_3da_gap, 2),
            "coe_pct": round(ap.coe * 100.0, 1),
            "coe_recent_pct": round(ap.coe_recent * 100.0, 1),
            "hold_pct": round(ap.hold_pct * 100.0, 1),
            "hold_recent_pct": round(ap.hold_pct_recent * 100.0, 1),
            "break_pct": round(ap.break_pct * 100.0, 1),
            "break_recent_pct": round(ap.break_pct_recent * 100.0, 1),
            "r180_per_leg": round(ap.r180_per_leg, 3),
            "r180_per_leg_recent": round(ap.r180_per_leg_recent, 3),
            "r180_per_visit": round(ap.r180_per_visit, 4),
            "avg_win_darts": round(ap.avg_win_darts, 2),
        },
    }
    res["edges"] = evaluate_odds_edges(res, odds_cfg or {}) if odds_cfg else []
    return res


def format_matchup_report(res: dict[str, Any]) -> str:
    """Render clean human-readable terminal report for one matchup."""
    hp = res["profiles"]["home"]
    ap = res["profiles"]["away"]
    c = res["consensus"]
    td = res["top_down"]
    mc = res["monte_carlo"]

    h_coe_str = f"{hp['coe_pct']:.1f}%"
    a_coe_str = f"{ap['coe_pct']:.1f}%"
    h_hb_str = f"{hp['hold_pct']:.1f}% / {hp['break_pct']:.1f}%"
    a_hb_str = f"{ap['hold_pct']:.1f}% / {ap['break_pct']:.1f}%"
    h_mh_str = f"{c['p_home_hold']*100:.1f}%"
    a_mh_str = f"{c['p_away_hold']*100:.1f}%"

    unit_lbl = "SETS" if res.get("format_type") == "sets" else "LEGS"
    unit_word = "Sets" if res.get("format_type") == "sets" else "Legs"
    exp_u = c.get("expected_units", c["expected_legs"])
    sets_note = f" {unit_word} / {c['expected_legs']:.1f} Legs" if res.get("format_type") == "sets" else ""
    lines = [
        "=" * 78,
        f"DARTS MATCHUP: {res['home']}  vs  {res['away']}   (Best of {2*res['race_to']-1} {unit_word} / First to {res['race_to']})",
        "=" * 78,
        f"{'Metric':<18} | {res['home']:<25} | {res['away']:<25}",
        "-" * 78,
        f"{'Prior Matches':<18} | {hp['matches_played']:<25} | {ap['matches_played']:<25}",
        f"{'Elo Rating':<18} | {hp['elo']:<25.1f} | {ap['elo']:<25.1f}",
        f"{'3DA (Szn / L12)':<18} | {hp['three_da']:>5.2f} / {hp['three_da_recent']:<17.2f} | {ap['three_da']:>5.2f} / {ap['three_da_recent']:<17.2f}",
        f"{'Fir9 (SIERA)':<18} | {hp['fir9']:<25.2f} | {ap['fir9']:<25.2f}",
        f"{'Fir9 - 3DA Gap':<18} | {hp['fir9_3da_gap']:<+25.2f} | {ap['fir9_3da_gap']:<+25.2f}",
        f"{'Checkout (COE%)':<18} | {h_coe_str:<25} | {a_coe_str:<25}",
        f"{'Hold / Break %':<18} | {h_hb_str:<25} | {a_hb_str:<25}",
        f"{'180s/Leg (Szn/L12)':<18} | {hp['r180_per_leg']:>5.3f} / {hp['r180_per_leg_recent']:<17.3f} | {ap['r180_per_leg']:>5.3f} / {ap['r180_per_leg_recent']:<17.3f}",
        f"{'Matchup Hold%':<18} | {h_mh_str:<25} | {a_mh_str:<25}",
        "-" * 78,
        f"WINNER PROJECTION  [{c['alignment']} | Gap={c['model_gap']*100:.1f}%]:",
        f"  Consensus   : {res['home']} {c['p_home_win']*100:5.2f}% ({c['fair_odds_home']:.2f} / {decimal_to_american(c['fair_odds_home'])})  |  "
        f"{res['away']} {c['p_away_win']*100:5.2f}% ({c['fair_odds_away']:.2f} / {decimal_to_american(c['fair_odds_away'])})",
        f"  Top-Down DP : {td['p_home_win']*100:5.2f}% / {td['p_away_win']*100:5.2f}%   |   Monte Carlo 501 ({mc['n_sims']} sims): {mc['p_home_win']*100:5.2f}% / {mc['p_away_win']*100:5.2f}%",
        f"  Top Scores  : {', '.join(f'{k} ({v*100:.1f}%)' for k, v in td['scorelines_top'][:5])}",
        "",
        f"TOTAL {unit_lbl} (Exp = {exp_u:.2f}{sets_note}):  "
        + " | ".join(f"{k}: O {o*100:.1f}% / U {u*100:.1f}%" for k, o, u in _best_ou_summary(c["total_legs_ou"])[:3]),
        "HANDICAPS:   "
        + " | ".join(f"{res['home']} {k.replace('home_','')} = {v*100:.1f}% ({1/max(v,1e-4):.2f})" for k, v in c["handicaps"].items() if k in ("home_-2.5", "home_-1.5", "home_+1.5", "home_+2.5")),
        f"TOTAL 180s (Exp = {c['expected_180s']:.2f} | H {c['expected_180s_home']:.2f} / A {c['expected_180s_away']:.2f}):  "
        + " | ".join(f"{k}: O {o*100:.1f}% / U {u*100:.1f}%" for k, o, u in _best_ou_summary(c["total_180s_ou"])[:3]),
        f"MOST 180s H2H: {res['home']} {c['most_180s']['home']*100:.1f}% | Draw {c['most_180s']['draw']*100:.1f}% | "
        f"{res['away']} {c['most_180s']['away']*100:.1f}%  (DNB: {c['most_180s']['home_dnb']*100:.1f}% / {c['most_180s']['away_dnb']*100:.1f}%)",
        f"HIGHEST CHECKOUT (Exp = {c['expected_high_out']:.1f}):  "
        + " | ".join(
            f"{k}: O {c['high_out_ou'][k]['over']*100:.1f}% / U {c['high_out_ou'][k]['under']*100:.1f}%"
            for k in ("100.5", "110.5", "120.5", "130.5")
            if k in c["high_out_ou"]
        ),
        f"  Player 100+ Finish: {res['home']} {c['home_high_out_ou']['99.5']['over']*100:.1f}% | {res['away']} {c['away_high_out_ou']['99.5']['over']*100:.1f}%",
        f"TOTAL 100+ CHECKOUTS (Exp = {c['expected_co_100_plus']:.2f}):  "
        + " | ".join(
            f"{k}: O {v['over']*100:.1f}% / U {v['under']*100:.1f}%"
            for k, v in list(c["co_100_plus_ou"].items())[:4]
        ),
    ]
    if res["edges"]:
        lines.append("-" * 78)
        lines.append("SPORTSBOOK EDGE SCANNER:")
        for e in res["edges"]:
            lines.append(
                f"  [{e['tier']:4s}] {e['market']:<28} | Book {e['book_decimal']:.2f} ({e['book_implied']*100:4.1f}%) "
                f"vs Model {e['model_prob']*100:4.1f}% | EV {e['ev_pct']:+5.2f}% | 1/4-Kelly {e['q_kelly_pct']:.2f}%"
            )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="PDC Darts Consensus Matchup & EV Scanner")
    parser.add_argument("--home", type=str, help="Player A (Home) name or partial query")
    parser.add_argument("--away", type=str, help="Player B (Away) name or partial query")
    parser.add_argument("--best-of", type=int, default=None, help="Match format Best-of-N legs (e.g. 11 -> race to 6)")
    parser.add_argument("--race-to", type=int, default=None, help="First to N legs (overrides --best-of)")
    parser.add_argument("--round", type=str, default=None, help="Round code e.g. T128, T64, T4, T2")
    parser.add_argument("--format", choices=("legs", "sets"), default="legs", help="Scoring format: legs (default) or sets (World Championship / WGP)")
    parser.add_argument("--as-of", type=str, default=None, help="Cutoff YYYY-MM-DD for zero-lookahead profiling")
    parser.add_argument("--mc-sims", type=int, default=6000)

    # Sportsbook odds options
    parser.add_argument("--odds-home", type=str, default=None)
    parser.add_argument("--odds-away", type=str, default=None)
    parser.add_argument("--hcap-home", type=float, default=None)
    parser.add_argument("--odds-hcap-home", type=str, default=None)
    parser.add_argument("--odds-hcap-away", type=str, default=None)
    parser.add_argument("--line-legs", type=float, default=None)
    parser.add_argument("--odds-legs-over", type=str, default=None)
    parser.add_argument("--odds-legs-under", type=str, default=None)
    parser.add_argument("--line-180s", type=float, default=None)
    parser.add_argument("--odds-180-over", type=str, default=None)
    parser.add_argument("--odds-180-under", type=str, default=None)
    parser.add_argument("--odds-most-180-home", type=str, default=None)
    parser.add_argument("--odds-most-180-draw", type=str, default=None)
    parser.add_argument("--odds-most-180-away", type=str, default=None)
    parser.add_argument("--line-high-out", type=float, default=None)
    parser.add_argument("--odds-high-out-over", type=str, default=None)
    parser.add_argument("--odds-high-out-under", type=str, default=None)
    parser.add_argument("--line-co100", type=float, default=None)
    parser.add_argument("--odds-co100-over", type=str, default=None)
    parser.add_argument("--odds-co100-under", type=str, default=None)

    # Batch / DartConnect event mode
    parser.add_argument("--event", type=str, default=None, help="DartConnect event ID to scan live/upcoming board matches")
    parser.add_argument("--slate", type=str, default=None, help="Path to JSON list of {home, away, race_to?, round_code?, odds...}")
    parser.add_argument("--json-out", type=str, default=None, help="Optional output JSON path")
    args = parser.parse_args()

    profiler, match_counts, target_date = build_latest_profiler(as_of_date=args.as_of)
    known_players = sorted(match_counts.keys())

    # Resolve format
    if args.race_to is not None:
        default_race = args.race_to
    elif args.best_of is not None:
        default_race = (args.best_of + 1) // 2
    else:
        default_race = race_to_for_round(args.round, fallback=6)

    results: list[dict[str, Any]] = []

    if args.home and args.away:
        h_name = resolve_player_name(args.home, known_players)
        a_name = resolve_player_name(args.away, known_players)
        odds_cfg = {
            "odds_home": args.odds_home,
            "odds_away": args.odds_away,
            "hcap_home": args.hcap_home,
            "odds_hcap_home": args.odds_hcap_home,
            "odds_hcap_away": args.odds_hcap_away,
            "line_legs": args.line_legs,
            "odds_legs_over": args.odds_legs_over,
            "odds_legs_under": args.odds_legs_under,
            "line_180s": args.line_180s,
            "odds_180_over": args.odds_180_over,
            "odds_180_under": args.odds_180_under,
            "odds_most_180_home": args.odds_most_180_home,
            "odds_most_180_draw": args.odds_most_180_draw,
            "odds_most_180_away": args.odds_most_180_away,
            "line_high_out": args.line_high_out,
            "odds_high_out_over": args.odds_high_out_over,
            "odds_high_out_under": args.odds_high_out_under,
            "line_co100": args.line_co100,
            "odds_co100_over": args.odds_co100_over,
            "odds_co100_under": args.odds_co100_under,
        }
        res = predict_single(profiler, h_name, a_name, target_date, race_to=default_race, round_code=args.round, format_type=args.format, mc_sims=args.mc_sims, odds_cfg=odds_cfg)
        print(format_matchup_report(res))
        results.append(res)

    elif args.event:
        session = init_tv_session()
        upcoming = fetch_upcoming_matches(session, args.event)
        print(f"Found {len(upcoming)} upcoming/active matches in DartConnect event {args.event}")
        for m in upcoming:
            try:
                hn = resolve_player_name(m["home_name"], known_players)
            except ValueError:
                hn = m["home_name"]
            try:
                an = resolve_player_name(m["away_name"], known_players)
            except ValueError:
                an = m["away_name"]
            r_to = race_to_for_round(m.get("round_code"), fallback=default_race)
            res = predict_single(profiler, hn, an, target_date, race_to=r_to, round_code=m.get("round_code"), mc_sims=args.mc_sims)
            print(format_matchup_report(res))
            results.append(res)

    elif args.slate:
        slate_items = json.loads(Path(args.slate).read_text(encoding="utf-8"))
        for item in slate_items:
            hn = resolve_player_name(item["home"], known_players)
            an = resolve_player_name(item["away"], known_players)
            r_to = item.get("race_to") or (((item["best_of"] + 1) // 2) if item.get("best_of") else race_to_for_round(item.get("round_code"), fallback=default_race))
            res = predict_single(profiler, hn, an, target_date, race_to=r_to, round_code=item.get("round_code"), format_type=item.get("format_type", args.format), mc_sims=args.mc_sims, odds_cfg=item)
            print(format_matchup_report(res))
            results.append(res)
    else:
        parser.print_help()
        return

    if args.json_out:
        out_p = Path(args.json_out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(results, indent=2), encoding="utf-8")
        print(f"\nSaved {len(results)} prediction(s) to {out_p}")


if __name__ == "__main__":
    main()
