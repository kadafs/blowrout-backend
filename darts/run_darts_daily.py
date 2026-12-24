"""
Automated Daily PDC Darts Engine Runner.

Pipeline:
  1. Checks tv.dartconnect.com for newly completed or currently live/scheduled
     PDC Tour events (Players Championship, Euro Tour Card Qualifiers, Major Qualifiers).
  2. Incrementally fetches new match scorecards + leg-by-leg/counts reports into
     data/darts/darts_matches.jsonl.gz.
  3. Rebuilds data/darts/darts_power_rankings.json (D-Index for all players >=10 matches).
  4. Generates data/darts/darts_daily_predictions.json containing:
       - Any live/upcoming board matches currently open on DartConnect
       - Strict zero-lookahead graded recap of the latest completed PDC event
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from darts.export_ratings import build_power_rankings
from darts.fetch_dartconnect import (
    DATA_DIR,
    TV_BASE,
    collect_events,
    fetch_upcoming_matches,
    init_tv_session,
    load_matches_store,
)
from darts.fetch_tv_fixtures import fetch_upcoming_tv_fixtures
from darts.player_profiles import ZeroLookaheadProfiler, extract_appearances, group_by_event_date
from darts.predict_matchup import build_latest_profiler, predict_single
from darts.top_down_darts import race_to_for_round

DAILY_OUT_PATH = DATA_DIR / "darts_daily_predictions.json"
PRO_SERIES_PREFIXES = ("pdcpc", "pdceutcq", "pdcgsodtchq", "pdcwcpdpaq", "pdcworldmasters")


def discover_recent_and_live_events(lookback_days: int = 21) -> tuple[list[str], list[str]]:
    """Return (completed_or_recent_pro_event_ids, live_or_scheduled_event_ids)."""
    session = init_tv_session()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime("%Y-%m-%d")

    recent_pro: list[str] = []
    live_ids: list[str] = []

    # 1. Players Championship group
    r_pc = session.post(f"{TV_BASE}/api/events/pdc/group", json={"group": "players-championship"}, timeout=20)
    if r_pc.status_code == 200:
        d = r_pc.json()
        for ev in d.get("liveEvents") or []:
            if ev.get("id"):
                live_ids.append(ev["id"])
                recent_pro.append(ev["id"])
        for bucket in ("recentEvents", "archivedEvents"):
            for ev in d.get(bucket) or []:
                eid = ev.get("id")
                sd = (ev.get("start_date") or "")[:10]
                if eid and (not sd or sd >= cutoff):
                    recent_pro.append(eid)

    # 2. Scheduled / live endpoints
    r_sch = session.post(f"{TV_BASE}/api/events/pdc/scheduled", json={}, timeout=20)
    if r_sch.status_code == 200:
        sd = r_sch.json()
        for bucket in ("liveEvents", "scheduledEvents"):
            for ev in sd.get(bucket) or []:
                eid = ev.get("id")
                if eid and str(eid).startswith(PRO_SERIES_PREFIXES):
                    live_ids.append(eid)
                    recent_pro.append(eid)

    # 3. Recent PDC archive events matching pro series
    r_arch = session.post(f"{TV_BASE}/api/events/pdc/archive", json={}, timeout=20)
    if r_arch.status_code == 200:
        for ev in r_arch.json() or []:
            if not isinstance(ev, dict):
                continue
            eid = ev.get("id")
            sd = (ev.get("start_date") or "")[:10]
            if eid and str(eid).startswith(PRO_SERIES_PREFIXES) and (not sd or sd >= cutoff):
                recent_pro.append(eid)

    # Deduplicate preserving order
    recent_unique = list(dict.fromkeys(recent_pro))
    live_unique = list(dict.fromkeys(live_ids))
    return recent_unique, live_unique


def _compact_prediction_card(
    pred: dict[str, Any],
    match_date: str,
    event_id: str,
    event_name: str,
    status: str = "UPCOMING",
    actual: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    c = pred["consensus"]
    td = pred["top_down"]
    mc = pred["monte_carlo"]
    fmt = pred.get("format_type", "legs")
    card: dict[str, Any] = {
        "event_id": event_id,
        "event_name": event_name,
        "match_date": match_date,
        "round_code": pred.get("round_code"),
        "format_type": fmt,
        "race_to": pred["race_to"],
        "best_of": 2 * pred["race_to"] - 1,
        "status": status,
        "home": pred["home"],
        "away": pred["away"],
        "pick": c["pick"],
        "alignment": c["alignment"],
        "p_home_win": c["p_home_win"],
        "p_away_win": c["p_away_win"],
        "fair_odds_home": c["fair_odds_home"],
        "fair_odds_away": c["fair_odds_away"],
        "p_home_td": td["p_home_win"],
        "p_home_mc": mc["p_home_win"],
        "expected_units": c.get("expected_units", c["expected_legs"]),
        "expected_legs": c["expected_legs"],
        "expected_180s": c["expected_180s"],
        "expected_180s_home": c["expected_180s_home"],
        "expected_180s_away": c["expected_180s_away"],
        "total_legs_ou": c["total_legs_ou"],
        "total_180s_ou": c["total_180s_ou"],
        "home_180s_ou": c["home_180s_ou"],
        "away_180s_ou": c["away_180s_ou"],
        "most_180s": c["most_180s"],
        "expected_high_out": c["expected_high_out"],
        "high_out_ou": c["high_out_ou"],
        "home_high_out_ou": c["home_high_out_ou"],
        "away_high_out_ou": c["away_high_out_ou"],
        "expected_co_100_plus": c["expected_co_100_plus"],
        "co_100_plus_ou": c["co_100_plus_ou"],
        "home_co_100_plus_ou": c["home_co_100_plus_ou"],
        "away_co_100_plus_ou": c["away_co_100_plus_ou"],
        "handicaps": {
            k: v for k, v in c["handicaps"].items() if k in ("home_-2.5", "home_-1.5", "home_+1.5", "home_+2.5")
        },
        "profiles": pred["profiles"],
    }
    if extra:
        card.update(extra)
    if actual:
        card["actual"] = actual
    return card


def build_daily_predictions(
    mc_sims: int = 4000,
    live_event_ids: list[str] | None = None,
    tv_days_ahead: int = 7,
) -> dict[str, Any]:
    """Generate upcoming televised + DartConnect board predictions and latest event recap."""
    matches = load_matches_store()
    ordered = extract_appearances(matches)
    batches = group_by_event_date(ordered)
    known_players = sorted({m[s]["name"] for m in matches for s in ("home", "away")})

    profiler_now, _, target_date_now = build_latest_profiler()
    upcoming_cards: list[dict[str, Any]] = []
    seen_matchups: set[tuple[str, str, str]] = set()

    # 1a. Public Televised PDC Fixtures (World Championship, Premier League, World Matchplay, etc.)
    try:
        tv_fixtures = fetch_upcoming_tv_fixtures(known_players=known_players, days_ahead=tv_days_ahead)
        for tf in tv_fixtures:
            m_date = tf["match_date"]
            # Use post-DB date so full historical archive up to today is always used for future matches
            prof_cutoff = max(target_date_now, m_date)
            pred = predict_single(
                profiler_now,
                tf["home_name"],
                tf["away_name"],
                prof_cutoff,
                race_to=tf["race_to"],
                round_code=tf.get("round_code"),
                format_type=tf.get("format_type", "legs"),
                mc_sims=mc_sims,
            )
            key = (m_date, *sorted((tf["home_name"], tf["away_name"])))
            seen_matchups.add(key)
            upcoming_cards.append(
                _compact_prediction_card(
                    pred,
                    match_date=m_date,
                    event_id=tf["event_id"],
                    event_name=tf["event_name"],
                    status=tf["status"],
                    extra={
                        "source": tf["source"],
                        "match_time_utc": tf.get("match_time_utc"),
                        "venue": tf.get("venue"),
                        "city": tf.get("city"),
                        "broadcasters": tf.get("broadcasters"),
                        "home_seed": tf.get("home_seed"),
                        "away_seed": tf.get("away_seed"),
                    },
                )
            )
    except Exception as exc:
        print(f"[WARN] Televised fixtures fetch failed: {exc}")

    # 1b. Live/Upcoming DartConnect Floor Boards (Players Championship / Qualifiers)
    if live_event_ids:
        session = init_tv_session()
        for eid in live_event_ids:
            up_list = fetch_upcoming_matches(session, eid)
            for um in up_list:
                r_to = race_to_for_round(um.get("round_code"), fallback=6)
                pred = predict_single(
                    profiler_now,
                    um["home_name"],
                    um["away_name"],
                    target_date_now,
                    race_to=r_to,
                    round_code=um.get("round_code"),
                    format_type="legs",
                    mc_sims=mc_sims,
                )
                key = (target_date_now, *sorted((um["home_name"], um["away_name"])))
                if key in seen_matchups:
                    continue
                seen_matchups.add(key)
                upcoming_cards.append(
                    _compact_prediction_card(
                        pred,
                        match_date=target_date_now,
                        event_id=um["event_id"],
                        event_name=um["event_name"],
                        status="UPCOMING",
                        extra={"source": "dartconnect"},
                    )
                )

    # 2. Build zero-lookahead recap of the most recent completed leg-play event day
    latest_date, latest_batch = batches[-1]
    # Prefer the most recent batch that is leg-play with at least 15 matches
    for d, b in reversed(batches):
        leg_matches = [item for item in b if item[0].get("format_type") != "sets"]
        if len(leg_matches) >= 15:
            latest_date, latest_batch = d, leg_matches
            break

    profiler_prev = ZeroLookaheadProfiler()
    for d, b in batches:
        if d < latest_date:
            profiler_prev.ingest_day_batch(b)
    tour_prev = profiler_prev.tour_baseline()

    recent_cards: list[dict[str, Any]] = []
    # Sort so finals (T2, T4, T8) appear at top of recap
    sorted_recent = sorted(latest_batch, key=lambda x: (x[0].get("round_order") or 999, x[0]["match_id"]))
    for m, h_app, a_app in sorted_recent:
        r_to = m.get("race_to") or max(h_app.legs_won, a_app.legs_won) or race_to_for_round(m.get("round_code"), fallback=6)
        pred = predict_single(
            profiler_prev,
            m["home"]["name"],
            m["away"]["name"],
            latest_date,
            race_to=r_to,
            round_code=m.get("round_code"),
            mc_sims=mc_sims,
        )
        winner_name = m["home"]["name"] if m["winner_side"] == "home" else m["away"]["name"]
        recent_cards.append(
            _compact_prediction_card(
                pred,
                match_date=latest_date,
                event_id=m["event_id"],
                event_name=m["event_name"],
                status="FINAL",
                actual={
                    "home_legs": h_app.legs_won,
                    "away_legs": a_app.legs_won,
                    "total_legs": m["total_legs"],
                    "total_180s": m["total_180s"],
                    "home_180s": h_app.c180,
                    "away_180s": a_app.c180,
                    "high_out": max(m["home"].get("high_out") or 0, m["away"].get("high_out") or 0),
                    "total_100_checkouts": m.get("total_100_checkouts"),
                    "home_3da": m["home"]["3da"],
                    "away_3da": m["away"]["3da"],
                    "winner": winner_name,
                    "correct": pred["consensus"]["pick"] == winner_name,
                },
            )
        )

    # Compute summary stats for latest graded event
    evaluated = [c for c in recent_cards if min(c["profiles"]["home"]["matches_played"], c["profiles"]["away"]["matches_played"]) >= 5]
    correct_n = sum(1 for c in evaluated if c["actual"]["correct"])
    strong_sub = [c for c in evaluated if c["alignment"] == "STRONG"]
    strong_hit = sum(1 for c in strong_sub if c["actual"]["correct"])

    out = {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "upcoming_count": len(upcoming_cards),
        "upcoming_matches": upcoming_cards,
        "latest_event": {
            "event_id": recent_cards[0]["event_id"] if recent_cards else None,
            "event_name": recent_cards[0]["event_name"] if recent_cards else None,
            "match_date": latest_date,
            "total_matches": len(recent_cards),
            "evaluated_min5": len(evaluated),
            "correct_min5": correct_n,
            "accuracy_min5_pct": round(100.0 * correct_n / len(evaluated), 1) if evaluated else None,
            "strong_n": len(strong_sub),
            "strong_correct": strong_hit,
            "strong_accuracy_pct": round(100.0 * strong_hit / len(strong_sub), 1) if strong_sub else None,
            "tour_baseline": {k: round(v, 4) for k, v in tour_prev.items()},
        },
        "recent_matches": recent_cards,
    }
    DAILY_OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    DAILY_OUT_PATH.write_text(json.dumps(out, indent=2), encoding="utf-8")
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Daily automated PDC Darts pipeline.")
    parser.add_argument("--events", nargs="*", default=[], help="Optional extra event IDs to sync and scan")
    parser.add_argument("--lookback-days", type=int, default=21, help="Days back to inspect DartConnect pro events")
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--mc-sims", type=int, default=4000)
    parser.add_argument("--tv-days", type=int, default=7, help="Days ahead to fetch televised PDC fixtures")
    parser.add_argument("--skip-fetch", action="store_true", help="Skip DartConnect API fetch and rebuild JSON exports only")
    args = parser.parse_args()

    live_ids: list[str] = list(args.events or [])
    if not args.skip_fetch:
        recent_ids, discovered_live = discover_recent_and_live_events(lookback_days=args.lookback_days)
        for eid in discovered_live:
            if eid not in live_ids:
                live_ids.append(eid)
        all_to_sync = list(dict.fromkeys(recent_ids + list(args.events or [])))
        if all_to_sync:
            print(f"[DAILY] Syncing {len(all_to_sync)} recent/live pro events ({len(discovered_live)} live/scheduled)...")
            collect_events(event_ids=all_to_sync, max_workers=args.workers)
        else:
            print("[DAILY] No recent PDC pro events in lookback window; keeping cached archive.")

    rankings = build_power_rankings(min_matches=10)
    print(f"[DAILY] Power Rankings updated: {rankings['ranked_players']} players (matches={rankings['total_matches_ingested']})")

    daily = build_daily_predictions(mc_sims=args.mc_sims, live_event_ids=live_ids, tv_days_ahead=args.tv_days)
    le = daily["latest_event"]
    print(
        f"[DAILY] Daily predictions saved: upcoming={daily['upcoming_count']} | "
        f"latest={le['event_name']} ({le['match_date']}) {le['correct_min5']}/{le['evaluated_min5']} ({le['accuracy_min5_pct']}%) "
        f"-> {DAILY_OUT_PATH}"
    )


if __name__ == "__main__":
    main()
