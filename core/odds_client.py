"""
core/odds_client.py
===================
Live Sportsbook Odds Client & Market Consensus Extractor

Fetches real-time sports betting odds from API-Basketball (/odds?game={game_id})
and extracts the sharpest consensus total (Over/Under) line.

Supports Pinnacle, Bet365, Betfair, 1xBet, Marathon Bet, Betano, WilliamHill, etc.
"""

import math
import os
import re
import statistics
import time
import requests
from dotenv import load_dotenv

load_dotenv()

API_KEY = os.getenv("API_BASKETBALL_KEY", "")
API_URL = "https://v1.basketball.api-sports.io"

PREFERRED_BOOKS = [
    "Pinnacle",
    "Bet365",
    "Betfair",
    "1xBet",
    "Marathon Bet",
    "Betano",
    "WilliamHill",
    "BetVictor",
    "SBO",
]


def extract_main_total_from_bet(bet):
    """
    Given an Over/Under bet structure from API-Basketball, find the primary
    total line where Over and Under odds are closest to balanced (1.91 standard vig).
    """
    values = bet.get("values", [])
    lines = {}
    for v in values:
        val_str = v.get("value", "")
        odd_str = v.get("odd", "")
        m = re.match(r"(Over|Under)\s+([0-9]+(?:\.[0-9]+)?)", val_str, re.IGNORECASE)
        if m and odd_str:
            side = m.group(1).capitalize()
            line = float(m.group(2))
            try:
                odd = float(odd_str)
                lines.setdefault(line, {})[side] = odd
            except ValueError:
                continue

    candidates = []
    for line, odds in lines.items():
        if "Over" in odds and "Under" in odds:
            diff = abs(odds["Over"] - odds["Under"])
            dist_191 = abs(odds["Over"] - 1.91) + abs(odds["Under"] - 1.91)
            score = dist_191 + (diff * 2)
            candidates.append((score, line, odds["Over"], odds["Under"]))

    if candidates:
        candidates.sort(key=lambda x: x[0])
        best = candidates[0]
        return best[1], best[2], best[3]
    return None, None, None


def _is_half_point(line: float) -> bool:
    return abs(abs(line) - math.floor(abs(line)) - 0.5) < 1e-6


def _filter_monotonic_ladder(paired: dict, seed_ln: float) -> dict:
    """
    Enforce outward monotonicity from seed_ln using API-Basketball Home-referenced lines.
    Downward (more negative line = harder for Home): home_odd must not fall, away_odd must not rise.
    Upward (more positive line = easier for Home): home_odd must not rise, away_odd must not fall.
    """
    if seed_ln not in paired:
        return {}
    clean = {seed_ln: paired[seed_ln]}
    seed_h = paired[seed_ln]["Home"]
    seed_a = paired[seed_ln]["Away"]

    prev_h, prev_a = seed_h, seed_a
    for ln in sorted((k for k in paired if k < seed_ln), reverse=True):
        ho, ao = paired[ln]["Home"], paired[ln]["Away"]
        if ho >= prev_h - 0.02 and ao <= prev_a + 0.02:
            clean[ln] = paired[ln]
            prev_h, prev_a = ho, ao

    prev_h, prev_a = seed_h, seed_a
    for ln in sorted(k for k in paired if k > seed_ln):
        ho, ao = paired[ln]["Home"], paired[ln]["Away"]
        if ho <= prev_h + 0.02 and ao >= prev_a - 0.02:
            clean[ln] = paired[ln]
            prev_h, prev_a = ho, ao

    return clean


def extract_spread_lines_from_bet(bet, anchor_hint=None):
    """
    Parse API-Basketball 'Asian Handicap' bet values into clean, monotonic,
    half-point (.5) paired Home-referenced lines.
    API-Basketball labels both sides with Home's handicap (e.g. 'Home -7.5' / 'Away -7.5',
    where 'Away -7.5' settles as Away +7.5 and 'Away +5.5' settles as Away -5.5).

    Returns:
        (main_line, main_home_odd, main_away_odd, clean_paired_dict)
    """
    raw_lines = {}
    for v in bet.get("values", []):
        val_str = str(v.get("value", "")).strip()
        odd_str = v.get("odd", "")
        m = re.match(r"^(Home|Away)\s+([+-]?[0-9]+(?:\.[0-9]+)?)$", val_str, re.IGNORECASE)
        if not m or not odd_str:
            continue
        side = m.group(1).capitalize()
        line = round(float(m.group(2)), 1)
        if not _is_half_point(line):
            continue
        try:
            odd = float(odd_str)
        except ValueError:
            continue
        if odd <= 1.05:
            continue
        raw_lines.setdefault(line, {})[side] = odd

    valid = {}
    candidates = []
    for line, odds in raw_lines.items():
        if "Home" in odds and "Away" in odds:
            ho, ao = odds["Home"], odds["Away"]
            inv_sum = (1.0 / ho) + (1.0 / ao)
            if 0.985 <= inv_sum <= 1.20 and 1.15 <= min(ho, ao) and max(ho, ao) <= 6.50:
                valid[line] = {"Home": ho, "Away": ao}
                diff = abs(ho - ao)
                dist_191 = abs(ho - 1.91) + abs(ao - 1.91)
                score = dist_191 + (diff * 2.0)
                candidates.append((score, line, ho, ao))

    if not candidates:
        return None, None, None, {}

    candidates.sort(key=lambda x: x[0])
    _, main_ln, main_ho, main_ao = candidates[0]

    seed_ln = main_ln
    if anchor_hint is not None:
        seed_ln = min(valid.keys(), key=lambda ln: (abs(ln - anchor_hint), abs(ln - main_ln)))
    clean_paired = _filter_monotonic_ladder(valid, seed_ln)
    return main_ln, main_ho, main_ao, clean_paired


def extract_ml_from_bet(bet):
    """Extract 2-way Home/Away moneyline decimal odds."""
    odds = {}
    for v in bet.get("values", []):
        val_str = str(v.get("value", "")).strip().capitalize()
        if val_str in ("Home", "Away") and v.get("odd"):
            try:
                odd = float(v["odd"])
                if odd >= 1.01:
                    odds[val_str] = odd
            except ValueError:
                continue
    if "Home" in odds and "Away" in odds:
        inv_sum = (1.0 / odds["Home"]) + (1.0 / odds["Away"])
        if 0.98 <= inv_sum <= 1.25:
            return odds["Home"], odds["Away"]
    return None, None


def extract_odds_from_bookmakers(bookmakers):
    """
    Extract consensus Over/Under, Asian Handicap (main + alt spread offers),
    and Home/Away ML from a list of API-Basketball bookmaker objects.
    """
    res = {
        "market_total": None,
        "bookmaker": None,
        "odds_over": None,
        "odds_under": None,
        "has_live_odds": False,
        "market_spread": None,
        "spread_bookmaker": None,
        "odds_spread_home": None,
        "odds_spread_away": None,
        "has_spread_odds": False,
        "market_ml_home": None,
        "market_ml_away": None,
        "ml_bookmaker": None,
        "spread_offers": [],
    }
    if not bookmakers:
        return res

    def book_priority(b):
        name = b.get("name", "")
        if name in PREFERRED_BOOKS:
            return PREFERRED_BOOKS.index(name)
        return 999

    sorted_books = sorted(bookmakers, key=book_priority)
    book_ah_parsed = []

    for b in sorted_books:
        b_name = b.get("name") or "Unknown"
        bets = b.get("bets", [])

        if res["market_total"] is None:
            ou_bet = next((bet for bet in bets if bet.get("name") == "Over/Under"), None)
            if ou_bet:
                line, o_odd, u_odd = extract_main_total_from_bet(ou_bet)
                if line is not None:
                    res["market_total"] = line
                    res["bookmaker"] = b_name
                    res["odds_over"] = o_odd
                    res["odds_under"] = u_odd
                    res["has_live_odds"] = True

        if res["market_ml_home"] is None:
            ml_bet = next((bet for bet in bets if bet.get("name") == "Home/Away"), None)
            if ml_bet:
                mh, ma = extract_ml_from_bet(ml_bet)
                if mh is not None:
                    res["market_ml_home"] = mh
                    res["market_ml_away"] = ma
                    res["ml_bookmaker"] = b_name

        ah_bet = next((bet for bet in bets if bet.get("name") == "Asian Handicap"), None)
        if ah_bet:
            main_ln, main_ho, main_ao, _ = extract_spread_lines_from_bet(ah_bet)
            if main_ln is not None:
                book_ah_parsed.append((b_name, ah_bet, main_ln, main_ho, main_ao))

    # Validate main spread sign against strong ML favorites, then derive multi-book consensus anchor
    ml_h = res["market_ml_home"]
    ml_a = res["market_ml_away"]

    def _ml_sign_ok(ln: float) -> bool:
        if ml_h is not None and ml_h <= 1.55 and ln > -0.5:
            return False
        if ml_a is not None and ml_a <= 1.55 and ln < 0.5:
            return False
        return True

    valid_main = [item for item in book_ah_parsed if _ml_sign_ok(item[2])]
    if valid_main:
        med_ln = statistics.median([item[2] for item in valid_main])
        pin_item = next((item for item in valid_main if item[0] == "Pinnacle"), None)
        if pin_item is not None and abs(pin_item[2] - med_ln) <= 1.5:
            consensus_ln = pin_item[2]
            res["market_spread"] = pin_item[2]
            res["spread_bookmaker"] = pin_item[0]
            res["odds_spread_home"] = pin_item[3]
            res["odds_spread_away"] = pin_item[4]
        else:
            chosen = min(valid_main, key=lambda x: (abs(x[2] - med_ln), book_priority({"name": x[0]})))
            consensus_ln = chosen[2]
            res["market_spread"] = chosen[2]
            res["spread_bookmaker"] = chosen[0]
            res["odds_spread_home"] = chosen[3]
            res["odds_spread_away"] = chosen[4]
        res["has_spread_odds"] = True

        # Re-extract each aligned book's monotonic half-point ladder anchored near consensus_ln
        quotes_by_line = {}
        for b_name, ah_bet, main_ln, _, _ in valid_main:
            # Drop books whose own balanced line disagrees heavily (typically 1H/stale pollution)
            if abs(main_ln - consensus_ln) > 2.5:
                continue
            _, _, _, clean_paired = extract_spread_lines_from_bet(ah_bet, anchor_hint=consensus_ln)
            for ln, side_odds in clean_paired.items():
                if abs(ln - consensus_ln) > 6.5:
                    continue
                quotes_by_line.setdefault(ln, []).append((b_name, side_odds["Home"], side_odds["Away"]))

        offers = []
        for ln in sorted(quotes_by_line.keys()):
            qlist = quotes_by_line[ln]
            h_odds = [q[1] for q in qlist]
            a_odds = [q[2] for q in qlist]
            med_h = round(statistics.median(h_odds), 3)
            med_a = round(statistics.median(a_odds), 3)
            pin_q = next((q for q in qlist if q[0] == "Pinnacle"), None)
            pin_h = round(pin_q[1], 3) if pin_q else None
            pin_a = round(pin_q[2], 3) if pin_q else None

            ref_h = pin_h if pin_h is not None else med_h
            ref_a = pin_a if pin_a is not None else med_a
            max_h = ref_h * 1.10 if pin_h is None else min(ref_h * 1.12, med_h * 1.12)
            max_a = ref_a * 1.10 if pin_a is None else min(ref_a * 1.12, med_a * 1.12)

            clean_h = [(q[1], q[0]) for q in qlist if q[1] <= max_h]
            clean_a = [(q[2], q[0]) for q in qlist if q[2] <= max_a]
            h_filtered = len(clean_h) < len(qlist)
            a_filtered = len(clean_a) < len(qlist)

            best_h_odd, best_h_book = max(clean_h, key=lambda x: x[0]) if clean_h else (med_h, "Consensus")
            best_a_odd, best_a_book = max(clean_a, key=lambda x: x[0]) if clean_a else (med_a, "Consensus")

            offers.append({
                "line": ln,
                "home_odd": round(best_h_odd, 2),
                "home_book": best_h_book,
                "away_odd": round(best_a_odd, 2),
                "away_book": best_a_book,
                "median_home_odd": med_h,
                "median_away_odd": med_a,
                "pin_home_odd": pin_h,
                "pin_away_odd": pin_a,
                "book_count": len(qlist),
                "home_stale_filtered": h_filtered,
                "away_stale_filtered": a_filtered,
            })

        if offers:
            ordered = sorted(offers, key=lambda x: (abs(x["line"] - consensus_ln), -x["book_count"], x["line"]))[:18]
            ordered.sort(key=lambda x: x["line"])
            res["spread_offers"] = ordered

    return res


def fetch_game_odds(game_id, session_cache=None):
    """
    Fetch live odds for a single game and return consensus Over/Under,
    Asian Handicap (main spread + alt offers), and Home/Away ML.
    """
    empty_result = {
        "market_total": None,
        "bookmaker": None,
        "odds_over": None,
        "odds_under": None,
        "has_live_odds": False,
        "market_spread": None,
        "spread_bookmaker": None,
        "odds_spread_home": None,
        "odds_spread_away": None,
        "has_spread_odds": False,
        "market_ml_home": None,
        "market_ml_away": None,
        "ml_bookmaker": None,
        "spread_offers": [],
    }

    if not API_KEY:
        return empty_result

    if session_cache is not None and game_id in session_cache:
        return session_cache[game_id]

    headers = {"x-apisports-key": API_KEY}
    url = f"{API_URL}/odds?game={game_id}"

    try:
        r = requests.get(url, headers=headers, timeout=12)
        if r.status_code != 200:
            if session_cache is not None:
                session_cache[game_id] = empty_result
            return empty_result

        data = r.json()
        resp = data.get("response", [])
        if not resp:
            if session_cache is not None:
                session_cache[game_id] = empty_result
            return empty_result

        res = extract_odds_from_bookmakers(resp[0].get("bookmakers", []))
        if session_cache is not None:
            session_cache[game_id] = res
        return res

    except Exception:
        pass

    if session_cache is not None:
        session_cache[game_id] = empty_result
    return empty_result

