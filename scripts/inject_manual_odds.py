"""
inject_manual_odds.py
=====================
Parse pasted sportsbook Over/Under blocks (e.g. NCAA D2 lines) and inject
market_total, edge, adv_edge, srs_edge, decision, and smart_edge into
data/basketball/universal_predictions_<DATE>_v2.json.

Usage:
  python scripts/inject_manual_odds.py --date 2026-12-12 --file data/manual_odds/2026-12-12_d2.txt
  python scripts/inject_manual_odds.py --date 2026-12-12 --stdin
"""

import argparse
import difflib
import json
import os
import re
import sys
from datetime import datetime

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_SYNC_DIR = os.path.join(os.path.dirname(REPO_ROOT), "Sports Analytics", "public", "data", "basketball")

# Multi-word and single-word mascot / noise tokens stripped during team matching
MASCOTS = sorted([
    "golden eagles", "golden knights", "golden bears", "golden bulls", "golden tigers",
    "purple knights", "yellow jackets", "mountain lions", "sand sharks", "maroon tigers",
    "redhawks", "blue bears", "big blues", "fighting saints", "crimson storm",
    "rail splitters", "railsplitters", "boll weevils", "thunderwolves",
    "penmen", "wildcats", "lions", "falcons", "bulldogs", "jimmies", "owls",
    "mavericks", "huskies", "vikings", "beavers", "wolves", "eagles", "tigers",
    "cougars", "lightning", "knights", "dragons", "marauders", "griffins",
    "cardinals", "mustangs", "warriors", "cavaliers", "storm", "chargers",
    "panthers", "dolphins", "jaguars", "bobcats", "bearcats", "nighthawks",
    "setters", "spartans", "pacers", "saints", "hawks", "thorobreds", "sharks",
    "crusaders", "miners", "trojans", "wasps", "bucs", "buccaneers", "sailfish",
    "tars", "pioneers", "bears", "rangers", "dustdevils", "rams", "javelinas",
    "ichabods", "mules", "tornados", "jets", "hillcats", "grizzlies", "orediggers",
    "cobras", "statesmen", "choctaws", "skyhawks", "roadrunners", "blazers",
    "cowboys", "mountaineers", "lumberjacks", "otters", "bisons", "muleriders",
    "roos", "lakers", "hornets", "wolves", "monarchs", "griffons", "tritons",
], key=len, reverse=True)

SCHOOL_ALIASES = {
    "southern new hampshire": "southern n.h.",
    "southern connecticut state": "southern conn. st.",
    "minnesota duluth": "minn. duluth",
    "minnesota-duluth": "minn. duluth",
    "wayne state ne": "wayne st. (ne)",
    "augustana (sd)": "augustana (sd)",
    "minnesota state mankato": "minnesota st.",
    "minnesota crookston": "minn.-crookston",
    "minnesota state moorhead": "msu moorhead",
    "queens college": "queens (ny)",
    "american international": "american int'l",
    "southwest minnesota state": "southwest minn. st.",
    "concordia st. paul": "concordia-st. paul",
    "walsh university": "walsh",
    "wilmington": "wilmington (de)",
    "georgia": "georgia college",
    "middle georgia state": "middle georgia st.",
    "south carolina beaufort": "usc beaufort",
    "south carolina aiken": "usc aiken",
    "south carolina-aiken": "usc aiken",
    "st thomas aquinas": "st. thomas aquinas",
    "central state": "central st. (oh)",
    "virginia wise": "uva wise",
    "virginia-wise": "uva wise",
    "northwest missouri state": "northwest mo. st.",
    "emory and henry": "emory & henry",
    "arkansas monticello": "ark.-monticello",
    "northwestern oklahoma state": "northwestern okla.",
    "texas a&m international": "tex a m int l",
    "texas am kingsville": "tex a m kingsville",
    "texas a&m kingsville": "tex a m kingsville",
    "texas permian basin": "tex permian basin",
    "winston salem state": "winston salem",
    "lincoln pa": "lincoln pa",
    "missouri southern state": "mo southern st",
    "alabama huntsville": "uah",
    "alabama-huntsville": "uah",
    "ala.-huntsville": "uah",
    "west alabama": "west ala",
    "mississippi": "mississippi col.",
    "metropolitan state": "msu denver",
    "westminster": "westminster (ut)",
    "colorado state pueblo": "csu pueblo",
    "colorado state-pueblo": "csu pueblo",
    "cal state chico": "chico st.",
    "humboldt state": "cal poly humboldt",
    "cal state east bay": "cal st. east bay",
    "cal state monterey bay": "cal st. monterey bay",
    "william jessup": "jessup",
    "johnson c. smith": "johnson c. smith",
    "lincoln memorial": "lincoln memorial",
    "fort hays state": "fort hays st.",
    "colorado mines": "colo. sch. of mines",
}


def normalize_team(raw: str) -> str:
    s = raw.strip().lower()
    s = s.replace("\u2013", "-").replace("\u2014", "-")
    s = re.sub(r"\s+", " ", s)

    # Strip trailing mascot(s)
    for m in MASCOTS:
        if s.endswith(" " + m):
            s = s[: -(len(m) + 1)].strip()
            break

    s_dash = s.replace("-", " ")
    if s in SCHOOL_ALIASES:
        s = SCHOOL_ALIASES[s]
    elif s_dash in SCHOOL_ALIASES:
        s = SCHOOL_ALIASES[s_dash]

    # Standardize common tokens for comparison
    s = s.replace("&", " ").replace(" and ", " ")
    s = re.sub(r"\bst\.?\b", "state", s)
    s = re.sub(r"\buniv\.?\b|\buniversity\b", "", s)
    s = re.sub(r"\bcol\.?\b|\bcollege\b", "", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def split_matchup(line: str):
    """Split 'Team A LionsvsTeam B Tigers' or 'Team A vs Team B' into (team_a, team_b)."""
    # 1. Standard ' vs ' / ' vs. ' / ' @ '
    m = re.split(r"\s+(?:vs\.?|@)\s+", line.strip(), maxsplit=1, flags=re.IGNORECASE)
    if len(m) == 2:
        return m[0].strip(), m[1].strip()
    # 2. Glued 'vs' between team names (e.g. 'Molloy LionsvsSouthern New Hampshire Penmen')
    m = re.match(r"^(.+?[a-z\)])vs([A-Z0-9].+)$", line.strip())
    if m:
        return m.group(1).strip(), m.group(2).strip()
    # Fallback case-insensitive glued vs
    idx = line.lower().find("vs")
    if idx > 2:
        return line[:idx].strip(), line[idx + 2:].strip()
    return None, None


def parse_sportsbook_paste(text: str):
    """Parse pasted sportsbook O/U blocks into list of dicts."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    entries = []
    i = 0
    ou_re = re.compile(r"^(Over|Under)\s+(\d+(?:\.\d+)?)$", re.IGNORECASE)
    odds_re = re.compile(r"^(\d+\.\d{1,3})$")
    compact_re = re.compile(r"^(.+?)\s+(?:vs\.?|@)\s+(.+?)\s*[|:\-]\s*(\d+(?:\.\d+)?)$", re.IGNORECASE)

    while i < len(lines):
        ln = lines[i]
        m_ou = ou_re.match(ln)
        if m_ou:
            pick_side = m_ou.group(1).upper()
            line_val = float(m_ou.group(2))
            price = None
            matchup_line = None
            j = i + 1
            if j < len(lines) and odds_re.match(lines[j]):
                price = float(lines[j])
                j += 1
            if j < len(lines) and "vs" in lines[j].lower():
                matchup_line = lines[j]
                j += 1
            if matchup_line:
                t1, t2 = split_matchup(matchup_line)
                if t1 and t2:
                    entries.append({
                        "team_a": t1,
                        "team_b": t2,
                        "market_total": line_val,
                        "pick_side": pick_side,
                        "price": price,
                        "raw": matchup_line,
                    })
                    i = j
                    continue
        m_cmp = compact_re.match(ln)
        if m_cmp:
            entries.append({
                "team_a": m_cmp.group(1).strip(),
                "team_b": m_cmp.group(2).strip(),
                "market_total": float(m_cmp.group(3)),
                "pick_side": None,
                "price": None,
                "raw": ln,
            })
        i += 1
    return entries


def team_sim(a_norm: str, b_norm: str) -> float:
    if not a_norm or not b_norm:
        return 0.0
    if a_norm == b_norm:
        return 1.0
    if a_norm in b_norm or b_norm in a_norm:
        return 0.92
    toks_a = set(a_norm.split())
    toks_b = set(b_norm.split())
    jaccard = len(toks_a & toks_b) / max(1, len(toks_a | toks_b))
    seq = difflib.SequenceMatcher(None, a_norm, b_norm).ratio()
    return max(seq, 0.55 * jaccard + 0.45 * seq)


def match_prediction(entry, candidates):
    na = normalize_team(entry["team_a"])
    nb = normalize_team(entry["team_b"])
    best_p = None
    best_score = 0.0
    for p in candidates:
        nh = normalize_team(p.get("home_team", ""))
        naw = normalize_team(p.get("away_team", ""))
        s_direct = min(team_sim(na, nh), team_sim(nb, naw))
        s_flip = min(team_sim(na, naw), team_sim(nb, nh))
        score = max(s_direct, s_flip)
        if score > best_score:
            best_score = score
            best_p = p
    if best_score >= 0.72:
        return best_p, best_score
    return None, best_score


def apply_market_line(p, market_total: float, pick_side: str | None, price: float | None, bookmaker: str):
    model_total = p.get("model_total")
    adv_total = p.get("adv_total")
    srs_total = p.get("srs_total")

    p["market_total"] = round(market_total, 1)
    p["bookmaker"] = bookmaker
    p["odds_source"] = "MANUAL_PASTE"
    if price is not None:
        if pick_side == "UNDER":
            p["odds_under"] = price
        elif pick_side == "OVER":
            p["odds_over"] = price

    adv_edge = round(adv_total - market_total, 1) if adv_total is not None else None
    srs_edge = round(srs_total - market_total, 1) if srs_total is not None else None
    p["adv_edge"] = adv_edge
    p["srs_edge"] = srs_edge

    if adv_edge is not None and srs_edge is not None:
        if adv_edge > 0 and srs_edge > 0:
            model_agreement = "CONFIRMED_OVER"
        elif adv_edge < 0 and srs_edge < 0:
            model_agreement = "CONFIRMED_UNDER"
        elif (adv_edge > 0 and srs_edge < 0) or (adv_edge < 0 and srs_edge > 0):
            model_agreement = "DISCORDANT"
        else:
            model_agreement = "NEUTRAL"
    elif adv_total is not None or srs_total is not None:
        model_agreement = "SINGLE_MODEL"
    else:
        model_agreement = "NONE"
    p["model_agreement"] = model_agreement

    if model_total is None:
        return

    edge = round(model_total - market_total, 1)
    side = "OVER" if edge > 0 else "UNDER"
    mbet = p.get("mbet_threshold") or 6.5
    abs_edge = abs(edge)
    if abs_edge >= (mbet + 1.5):
        decision = f"PLAY {side}"
        confidence = "HIGH"
    elif abs_edge >= mbet:
        decision = "PASS"
        confidence = "SOLID"
    else:
        decision = "PASS"
        confidence = "MBET FILTER"

    p["edge"] = edge
    p["side"] = side
    p["decision"] = decision
    p["confidence"] = confidence

    # Recompute NCAA_MEN smart_edge if applicable
    if p.get("league_segment") == "NCAA_MEN":
        conf_band = p.get("confidence_score_band")
        buf_tier = p.get("buffer_tier")
        model_div = p.get("model_divergence")
        is_adv_o_srs_u = (adv_edge is not None and srs_edge is not None and adv_edge > 0 and srs_edge < 0)
        is_discordant_srs_under = (
            is_adv_o_srs_u
            and conf_band != "[MODERATE]"
            and ((model_div is not None and model_div >= 3.1) or conf_band == "[SOLID]")
        )
        is_smart_over = (
            buf_tier in ("[ELITE BUFFER]", "[STRONG BUFFER]")
            and conf_band in ("[LOW]", "[AVOID]")
        )
        if is_discordant_srs_under:
            p["smart_edge"] = {
                "signal": "UNDER",
                "tier": "ULTRA",
                "recommendation": "BET FULL-TIME UNDER",
                "win_rate": "80%+ WR",
                "tag": "📈 Smart Under",
                "trigger": "NCAA_DISCORDANT_UNDER",
                "trigger_label": "NCAA Discordant SRS Under",
                "segment": "NCAA_MEN",
                "segment_label": p.get("league_segment_label", "NCAA Men"),
                "buffer_tier": buf_tier,
                "confidence_band": conf_band,
                "model_agreement": model_agreement,
                "model_divergence": model_div,
            }
        elif model_agreement == "CONFIRMED_UNDER" and conf_band != "[LOW]" and not is_smart_over:
            p["smart_edge"] = {
                "signal": "UNDER",
                "tier": "ELITE",
                "recommendation": "BET FULL-TIME UNDER",
                "win_rate": "65.7% WR",
                "tag": "📉 Smart Under",
                "trigger": "NCAA_COLLEGE_UNDER",
                "trigger_label": "College High-Line Under Discipline",
                "segment": "NCAA_MEN",
                "segment_label": p.get("league_segment_label", "NCAA Men"),
                "buffer_tier": buf_tier,
                "confidence_band": conf_band,
                "model_agreement": model_agreement,
                "model_divergence": model_div,
            }
        else:
            p["smart_edge"] = None


def main():
    parser = argparse.ArgumentParser(description="Inject manual sportsbook O/U odds into daily v2 predictions.")
    parser.add_argument("--date", default=datetime.now().strftime("%Y-%m-%d"), help="Target date YYYY-MM-DD")
    parser.add_argument("--file", help="Path to pasted odds text file")
    parser.add_argument("--stdin", action="store_true", help="Read pasted odds from stdin")
    parser.add_argument("--leagues", default="9116", help="Comma-separated league_ids to match (default: 9116; or 'all')")
    parser.add_argument("--bookmaker", default="MANUAL", help="Bookmaker label (default: MANUAL)")
    parser.add_argument("--no-sync", action="store_true", help="Skip syncing to Sports Analytics/public/data/basketball")
    parser.add_argument("--dry-run", action="store_true", help="Parse and match without writing files")
    args = parser.parse_args()

    if args.file:
        with open(args.file, "r", encoding="utf-8") as f:
            raw_text = f.read()
    elif args.stdin:
        raw_text = sys.stdin.read()
    else:
        default_path = os.path.join(REPO_ROOT, "data", "manual_odds", f"{args.date}_d2.txt")
        if not os.path.exists(default_path):
            print(f"No --file or --stdin passed, and {default_path} does not exist.")
            sys.exit(1)
        with open(default_path, "r", encoding="utf-8") as f:
            raw_text = f.read()

    pred_path = os.path.join(REPO_ROOT, "data", "basketball", f"universal_predictions_{args.date}_v2.json")
    if not os.path.exists(pred_path):
        print(f"Prediction file not found: {pred_path}")
        sys.exit(1)

    with open(pred_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    preds = data.get("predictions", [])
    if args.leagues.lower() == "all":
        candidates = preds
    else:
        allowed = {x.strip() for x in args.leagues.split(",") if x.strip()}
        candidates = [p for p in preds if str(p.get("league_id")) in allowed]

    entries = parse_sportsbook_paste(raw_text)
    print(f"Parsed {len(entries)} pasted matchups | Candidate games ({args.leagues}): {len(candidates)}")

    matched = []
    unmatched = []
    for e in entries:
        p, score = match_prediction(e, candidates)
        if p is not None:
            if not args.dry_run:
                apply_market_line(p, e["market_total"], e["pick_side"], e["price"], args.bookmaker)
            matched.append((e, p, score))
        else:
            unmatched.append((e, score))

    print(f"Matched: {len(matched)} / {len(entries)} | Unmatched: {len(unmatched)}")
    if unmatched:
        print("\nUnmatched entries:")
        for e, sc in unmatched:
            print(f"  - {e['team_a']} vs {e['team_b']} (mkt={e['market_total']}, best_sim={sc:.2f})")

    if not args.dry_run and matched:
        with open(pred_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        print(f"\nUpdated: {pred_path}")

        sync_path = os.path.join(DEFAULT_SYNC_DIR, f"universal_predictions_{args.date}_v2.json")
        if not args.no_sync and os.path.isdir(DEFAULT_SYNC_DIR):
            with open(sync_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            print(f"Synced:  {sync_path}")

    # Show top edges
    if matched:
        plays = sorted(matched, key=lambda x: abs((x[1].get("model_total") or 0) - x[0]["market_total"]), reverse=True)
        print("\nTop 12 Model vs Manual Market Edges:")
        for e, p, _ in plays[:12]:
            mt = p.get("model_total")
            mkt = e["market_total"]
            ed = round(mt - mkt, 1) if mt is not None else 0.0
            se = (p.get("smart_edge") or {}).get("tag") or ""
            print(f"  {p.get('home_team')} vs {p.get('away_team')} | Model={mt} Mkt={mkt} Edge={ed:+.1f} | {p.get('decision')} {se}")


if __name__ == "__main__":
    main()
