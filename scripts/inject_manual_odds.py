"""
inject_manual_odds.py
=====================
Parse pasted sportsbook Over/Under or Handicap/Spread blocks (NCAA Men D2,
NCAA Women D1/D2, or custom leagues) and inject market lines + derived edges
into data/basketball/universal_predictions_<DATE>_v2.json.

Usage:
  # NCAA D2 Men (default: 9116, reads data/manual_odds/<DATE>_d2.txt)
  python scripts/inject_manual_odds.py --date 2026-12-31

  # NCAA Women (D1 423* + D2 9423, reads data/manual_odds/<DATE>_women.txt)
  python scripts/inject_manual_odds.py --date 2026-12-31 --women

  # Run both _d2.txt and _women.txt (if present) into their isolated pools
  python scripts/inject_manual_odds.py --date 2026-12-31 --all

  # Custom file / stdin / league preset
  python scripts/inject_manual_odds.py --date 2026-12-31 --women --file path/to/paste.txt
  python scripts/inject_manual_odds.py --date 2026-12-31 --leagues women_d1 --stdin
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
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core.ncaa_odds_matcher import (
    _ABBREV_MAP as NCAA_ABBREV_MAP,
    _ALIAS_MAP as NCAA_ALIAS_MAP,
)
from core.basketball_quarter_mc import simulate_basketball_game_mc
from core.basketball_handicap_ev import evaluate_handicap_ev

DEFAULT_SYNC_BASE = os.path.join(os.path.dirname(REPO_ROOT), "Sports Analytics", "public", "data")
if not os.path.isdir(os.path.dirname(DEFAULT_SYNC_BASE)) and os.path.isdir(os.path.join(os.path.dirname(REPO_ROOT), "sports-analytics")):
    DEFAULT_SYNC_BASE = os.path.join(os.path.dirname(REPO_ROOT), "sports-analytics", "public", "data")
DEFAULT_SYNC_DIR = os.path.join(DEFAULT_SYNC_BASE, "basketball")

SUPPORTED_SPORTS = ("basketball", "handball", "volleyball", "tennis", "rugby", "gridiron", "hockey")

# Multi-word and single-word mascot / noise tokens stripped during team matching
MASCOTS = sorted([
    "golden eagles", "golden knights", "golden bears", "golden bulls", "golden tigers",
    "golden gophers", "golden flashes", "golden hurricane", "golden grizzlies",
    "purple knights", "yellow jackets", "yellowjackets", "mountain lions", "sand sharks", "maroon tigers",
    "redhawks", "red hawks", "blue bears", "big blues", "fighting saints", "crimson storm",
    "rail splitters", "railsplitters", "boll weevils", "thunderwolves",
    "lady vols", "lady volunteers", "lady raiders", "lady bears", "lady tigers", "lady eagles", "lady lions",
    "lady bison", "lady flames", "lady toppers", "lady bobcats", "lady bulldogs",
    "lady panthers", "lady gamecocks", "lady rebels", "lady govs", "lady monarchs",
    "lady techsters", "ladyjacks", "lady hawks", "lady mustangs", "lady pirates",
    "blue devils", "tar heels", "demon deacons", "scarlet knights", "nittany lions",
    "fighting illini", "crimson tide", "horned frogs", "red raiders", "fighting irish",
    "sun devils", "mean green", "green wave", "thundering herd", "black bears",
    "great danes", "river hawks", "blue hens", "red storm", "blue hose",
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
    "cowboys", "cowgirls", "mountaineers", "lumberjacks", "otters", "bisons",
    "bison", "muleriders", "roos", "lakers", "hornets", "monarchs", "griffons",
    "tritons", "seminoles", "hokies", "hurricanes", "wolfpack", "terrapins",
    "hoosiers", "boilermakers", "wolverines", "buckeyes", "cornhuskers", "badgers",
    "hawkeyes", "bruins", "ducks", "utes", "aztecs", "lobos", "rebels",
    "commodores", "volunteers", "gamecocks", "razorbacks", "aggies", "longhorns",
    "sooners", "jayhawks", "cyclones", "pirates", "friars", "musketeers",
    "hoyas", "bluejays", "gaels", "waves", "toreros", "dons", "ramblers",
    "billikens", "bonnies", "explorers", "spiders", "chanticleers", "paladins",
    "catamounts", "moccasins", "keydets", "terriers", "flames", "seawolves",
    "retrievers", "shockers", "hatters", "ospreys", "colonels", "racers",
    "leathernecks", "redbirds", "sycamores", "salukis", "aces", "braves",
    "dukes", "quakers", "seahawks", "gators", "bears", "rams", "vikings",
    "pilots", "lancers", "phoenix", "lopers", "coyotes", "sunbirds", "clan",
    "red leafs", "vulcans", "silverswords", "argonauts", "chaparrals", "rattlers",
], key=len, reverse=True)

# Full-string overrides checked BEFORE mascot stripping (resolves ambiguous city schools)
PRE_MASCOT_ALIASES = {
    "miami hurricanes": "miami florida",
    "miami fl hurricanes": "miami florida",
    "miami florida hurricanes": "miami florida",
    "miami redhawks": "miami ohio",
    "miami oh redhawks": "miami ohio",
    "miami ohio redhawks": "miami ohio",
    "tennessee lady vols": "tennessee",
    "tennessee lady volunteers": "tennessee",
    "tennessee volunteers": "tennessee",
    "a&m aggies": "texas a m",
    "a m aggies": "texas a m",
    "texas tech lady raiders": "texas tech",
    "syracuse orange": "syracuse",
    "harvard crimson": "harvard",
    "stanford cardinal": "stanford",
    "cornell big red": "cornell",
    "dartmouth big green": "dartmouth",
    "tulane green wave": "tulane",
    "marshall thundering herd": "marshall",
    "north texas mean green": "north texas",
    "navy midshipmen": "navy",
    "army black knights": "army",
    "oklahoma sooners": "oklahoma",
    "penn quakers": "pennsylvania",
}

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
    "georgia college": "georgia college",
    "middle georgia state": "middle georgia st.",
    "south carolina beaufort": "usc beaufort",
    "south carolina aiken": "usc aiken",
    "south carolina-aiken": "usc aiken",
    "miami fl": "miami florida",
    "miami (fl)": "miami florida",
    "miami florida": "miami florida",
    "miami oh": "miami ohio",
    "miami (oh)": "miami ohio",
    "miami ohio": "miami ohio",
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
    "mississippi college": "mississippi col.",
    "metropolitan state": "msu denver",
    "westminster": "westminster (ut)",
    "colorado state pueblo": "csu pueblo",
    "colorado state-pueblo": "csu pueblo",
    "cal state chico": "chico st.",
    "humboldt state": "cal poly humboldt",
    "california merced": "uc merced",
    "cal state san bernardino": "csusb",
    "cal state northridge": "csun",
    "cal state east bay": "cal st. east bay",
    "cal state monterey bay": "cal st. monterey bay",
    "concordia irvine": "cui",
    "william jessup": "jessup",
    "johnson c. smith": "johnson c. smith",
    "lincoln memorial": "lincoln memorial",
    "fort hays state": "fort hays state",
    "colorado mines": "colo. sch. of mines",
    "stephen f. austin": "sfa",
    "stephen f austin": "sfa",
    "incarnate word": "uiw",
    "east tennessee state": "etsu",
    "florida gulf coast": "fgcu",
    "texas-rio grande valley": "utrgv",
    "loyola marymount": "lmu (ca)",
    "louisiana-monroe": "ulm",
    "northern iowa": "uni",
    "college of charleston": "col. of charleston",
    "col of charleston": "col. of charleston",
    "charleston": "col. of charleston",
    "central arkansas": "central ark.",
    "long island": "liu",
    "liu brooklyn": "liu",
    "texas a&m commerce": "east texas a&m",
    "texas a&m-commerce": "east texas a&m",
}

EXTRA_ABBREV_MAP = NCAA_ABBREV_MAP + [
    (r"\bst\.\s+(?=peter|john|mary|thomas|bonaventure|joseph|francis|louis|cloud|edward|anselm|leo|lawrence|martin|michael|rose|olaf)", "saint "),
    (r"\bn\.h\.?(?=\s|$)", "new hampshire"),
    (r"\bn\.y\.?(?=\s|$)", "new york"),
    (r"\bw\.?\s*va\.?(?=\s|$)", "west virginia"),
    (r"\bfran\.?(?=\s|$)", "francis"),
    (r"\bfran\.?\b", "francisco"),
    (r"\bchris\.?(?=\s|$)", "christian"),
    (r"\bgeo\.?(?=\s|$)", "george"),
    (r"\bso\.?\b", "southern"),
    (r"\bno\.?\b", "northern"),
    (r"\bsw\.?\b", "southwest"),
    (r"\bnw\.?\b", "northwest"),
    (r"\bne\.?\b", "northeast"),
    (r"\bse\.?\b", "southeast"),
]

MODIFIER_WORDS = {
    "tech", "am", "oh", "fl", "il", "northern", "southern",
    "eastern", "western", "central", "middle", "east", "west", "north",
    "south", "saint", "coastal",
}
STATE_CAMPUS_TAGS = {"fl", "oh", "ny", "nc", "tx", "pa", "ca", "va", "ga", "md", "ne", "sd", "de", "ut", "il"}

_WOMEN_SUFFIX_RE = re.compile(r"(?:\s+(?:\(w\)|\(women\)|women'?s?|womens|w))+$", re.IGNORECASE)
_WOMEN_TOKEN_RE = re.compile(r"\b(?:\(w\)|women'?s?|womens)\b", re.IGNORECASE)


def normalize_team(raw: str) -> str:
    s = str(raw or "").strip().lower()
    s = s.replace("\u2013", "-").replace("\u2014", "-").replace("’", "'")
    s = re.sub(r"\s+", " ", s)
    s = _WOMEN_SUFFIX_RE.sub("", s).strip()
    s = _WOMEN_TOKEN_RE.sub("", s).strip()
    s = re.sub(r"\s+", " ", s)

    s_noparens = re.sub(r"[()]", "", s)
    if s in PRE_MASCOT_ALIASES:
        s = PRE_MASCOT_ALIASES[s]
    elif s_noparens in PRE_MASCOT_ALIASES:
        s = PRE_MASCOT_ALIASES[s_noparens]
    else:
        for m in MASCOTS:
            if s.endswith(" " + m) and len(s) > len(m) + 1:
                s = s[: -(len(m) + 1)].strip()
                break
        s = _WOMEN_SUFFIX_RE.sub("", s).strip()

    s_dash = s.replace("-", " ")
    if s in SCHOOL_ALIASES:
        s = SCHOOL_ALIASES[s]
    elif s_dash in SCHOOL_ALIASES:
        s = SCHOOL_ALIASES[s_dash]

    # Expand hyphens before NCAA abbreviations so 'Neb.-Kearney' -> 'neb. kearney' -> 'nebraska kearney'
    s = s.replace("-", " ").replace("&", " ").replace("'", "")
    for pat, repl in EXTRA_ABBREV_MAP:
        s = re.sub(pat, repl, s)

    s = re.sub(r"\bcal st\.?\b|\bcs\b", "cal state", s)
    s = re.sub(r"\buniv\.?\b|\buniversity of\b|\buniversity\b", "", s)
    s = re.sub(r"\bcol\.?\b|\bcollege of\b|\bcollege\b", "", s)
    s = s.replace(" and ", " ")
    s = re.sub(r"[^a-z0-9]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return NCAA_ALIAS_MAP.get(s, s)


def split_matchup(line: str):
    """Split 'Team A LionsvsTeam B Tigers' or 'Team A W vs Team B W' into (team_a, team_b)."""
    clean = line.strip()
    # 1. Standard spaced separators
    m = re.split(r"\s+(?:vs\.?|@)\s+", clean, maxsplit=1, flags=re.IGNORECASE)
    if len(m) == 2:
        return m[0].strip(), m[1].strip()
    # 2. Glued 'vs' between team names (handles trailing lowercase, ')', '(W)', or ' W')
    m = re.match(r"^(.+?(?:[a-z\)]|\sW))vs([A-Z0-9].+)$", clean)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    idx = clean.lower().find("vs")
    if idx > 2:
        return clean[:idx].strip(), clean[idx + 2:].strip()
    return None, None


def _clean_team_sel(raw: str) -> str | None:
    s = str(raw or "").strip()
    low = s.lower()
    if low in ("", "handicap", "spread", "asian handicap", "point spread", "line"):
        return None
    if low == "home":
        return "HOME"
    if low == "away":
        return "AWAY"
    return s


def parse_sportsbook_paste(text: str):
    """
    Parse pasted sportsbook Over/Under AND Handicap/Spread blocks into entry dicts.
    Supports Stake-style multi-line blocks and compact pipe/colon lines:
      - O/U block: Over 164.5 / [1.84] / Team AvsTeam B
      - Spread block: Louisville Cardinals (-28.5) / [1.85] / Boston CollegevsLouisville
      - Compact: Team A vs Team B | 164.5   OR   | +28.5   OR   | 139.5 | +28.5
    """
    # Split accidentally concatenated pastes like 'by HTOver 142.5'
    text = re.sub(r"(by\s*HT)(Over|Under)\b", r"\1\n\2", text, flags=re.IGNORECASE)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    entries = []
    i = 0

    ou_re = re.compile(r"^(Over|Under)\s+(\d+(?:\.\d+)?)$", re.IGNORECASE)
    odds_re = re.compile(r"^(\d+\.\d{1,3})$")
    hcp_block_re = re.compile(
        r"^(.+?)\s*\(\s*([+-]\d+(?:\.\d+)?)\s*\)$"
        r"|^(.+?)\s+([+-]\d+(?:\.\d+)?)$"
    )
    compact_re = re.compile(r"^(.+?)\s+(?:vs\.?|@)\s+(.+?)\s*[|:]\s*(.+)$", re.IGNORECASE)

    while i < len(lines):
        ln = lines[i]

        # 1. Over / Under multi-line block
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
                        "kind": "total",
                        "team_a": t1,
                        "team_b": t2,
                        "market_total": line_val,
                        "pick_side": pick_side,
                        "price": price,
                        "raw": matchup_line,
                    })
                    i = j
                    continue

        # 2. Signed Handicap / Spread multi-line block (only single-side headers without vs/|/@)
        m_hcp = (
            hcp_block_re.match(ln)
            if (
                not ln.lower().startswith(("over ", "under ", "fastbreak "))
                and "|" not in ln
                and " vs " not in ln.lower()
                and " @ " not in ln
            )
            else None
        )
        if m_hcp:
            raw_sel = (m_hcp.group(1) or m_hcp.group(3) or "").strip()
            raw_num = m_hcp.group(2) or m_hcp.group(4)
            try:
                sp_val = float(raw_num)
            except (TypeError, ValueError):
                sp_val = None
            if sp_val is not None and -75.0 <= sp_val <= 75.0:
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
                            "kind": "spread",
                            "team_a": t1,
                            "team_b": t2,
                            "pick_team": _clean_team_sel(raw_sel),
                            "spread_line": sp_val,
                            "price": price,
                            "raw": f"{ln} | {matchup_line}",
                        })
                        i = j
                        continue

        # 3. Compact pipe/colon lines (supports total, signed spread, or both separated by |)
        m_cmp = compact_re.match(ln)
        if m_cmp:
            t1 = m_cmp.group(1).strip()
            t2 = m_cmp.group(2).strip()
            rest = m_cmp.group(3).strip()
            segs = [s.strip() for s in re.split(r"\s*[|]\s*", rest) if s.strip()]
            parsed_any = False
            for seg in segs:
                price = None
                m_pr = re.search(r"@\s*(\d+\.\d{1,3})\s*$", seg)
                if m_pr:
                    price = float(m_pr.group(1))
                    seg = seg[: m_pr.start()].strip()
                m_sp = re.match(r"^(?:(.+?)\s+)?([+-]\d+(?:\.\d+)?)$", seg)
                m_tot = re.match(r"^(?:(Over|Under)\s+)?(\d+(?:\.\d+)?)$", seg, re.IGNORECASE)
                if m_sp:
                    sp_val = float(m_sp.group(2))
                    if -75.0 <= sp_val <= 75.0:
                        entries.append({
                            "kind": "spread",
                            "team_a": t1,
                            "team_b": t2,
                            "pick_team": _clean_team_sel(m_sp.group(1)),
                            "spread_line": sp_val,
                            "price": price,
                            "raw": ln,
                        })
                        parsed_any = True
                elif m_tot:
                    tot_val = float(m_tot.group(2))
                    if 2.5 <= tot_val <= 400.0:
                        entries.append({
                            "kind": "total",
                            "team_a": t1,
                            "team_b": t2,
                            "market_total": tot_val,
                            "pick_side": m_tot.group(1).upper() if m_tot.group(1) else None,
                            "price": price,
                            "raw": ln,
                        })
                        parsed_any = True
            if parsed_any:
                i += 1
                continue

        i += 1

    return entries


def team_sim(a_norm: str, b_norm: str) -> float:
    if not a_norm or not b_norm:
        return 0.0
    if a_norm == b_norm:
        return 1.0

    toks_a = set(a_norm.split())
    toks_b = set(b_norm.split())

    # Prevent colliding distinct schools (e.g. Georgia vs Georgia St, Texas A&M vs East Texas A&M)
    if (toks_a & MODIFIER_WORDS) != (toks_b & MODIFIER_WORDS):
        return 0.0
    # Prevent colliding single-word flagship schools with 'X State' (e.g. Georgia vs Georgia St)
    if ("state" in toks_a) != ("state" in toks_b) and min(len(toks_a), len(toks_b)) == 1:
        return 0.0
    # Prevent colliding distinct campus tags when both provide one (e.g. Queens NY vs Queens NC)
    tags_a = toks_a & STATE_CAMPUS_TAGS
    tags_b = toks_b & STATE_CAMPUS_TAGS
    if tags_a and tags_b and tags_a != tags_b:
        return 0.0

    if a_norm in b_norm or b_norm in a_norm:
        return 0.92
    jaccard = len(toks_a & toks_b) / max(1, len(toks_a | toks_b))
    seq = difflib.SequenceMatcher(None, a_norm, b_norm).ratio()
    return max(seq, 0.55 * jaccard + 0.45 * seq)


def _row_teams(p: dict) -> tuple[str, str]:
    h = p.get("home_name") or p.get("home_team") or p.get("home") or ""
    a = p.get("away_name") or p.get("away_team") or p.get("away") or ""
    return str(h), str(a)


def match_prediction(entry, candidates):
    na = normalize_team(entry["team_a"])
    nb = normalize_team(entry["team_b"])
    best_p = None
    best_score = 0.0
    for p in candidates:
        h_cands = [normalize_team(x) for x in (p.get("home_name"), p.get("home_team"), p.get("home")) if x]
        a_cands = [normalize_team(x) for x in (p.get("away_name"), p.get("away_team"), p.get("away")) if x]
        if not h_cands or not a_cands:
            continue
        score = 0.0
        for nh in h_cands:
            for naw in a_cands:
                s_direct = min(team_sim(na, nh), team_sim(nb, naw))
                s_flip = min(team_sim(na, naw), team_sim(nb, nh))
                if s_direct > score:
                    score = s_direct
                if s_flip > score:
                    score = s_flip
        if score > best_score:
            best_score = score
            best_p = p
    if best_score >= 0.72:
        return best_p, best_score
    return None, best_score


def _refresh_mc_for_market_total(p: dict, market_total: float):
    mc = p.get("mc_sim")
    if not isinstance(mc, dict):
        return
    xh = mc.get("mc_xpts_h")
    xa = mc.get("mc_xpts_a")
    seg = mc.get("segment") or p.get("league_segment") or "OTHER"
    if xh is None or xa is None or float(xh) <= 10.0 or float(xa) <= 10.0:
        return
    inp = mc.get("inputs") or {}
    try:
        refreshed = simulate_basketball_game_mc(
            xpts_h=float(xh),
            xpts_a=float(xa),
            segment=seg,
            market_total=market_total,
            game_id=p.get("game_id"),
            home=p.get("home_team", ""),
            away=p.get("away_team", ""),
            n_sims=int(mc.get("n_sims") or 8000),
            margin_vol_mult=float(inp.get("margin_vol_mult", 1.0) or 1.0),
            total_vol_mult=float(inp.get("total_vol_mult", 1.0) or 1.0),
            mc_inputs=inp if inp else None,
        )
        p["mc_sim"] = refreshed
    except Exception:
        pass


def apply_market_line(p, market_total: float, pick_side: str | None, price: float | None, bookmaker: str):
    model_total = p.get("model_total")
    adv_total = p.get("adv_total")
    srs_total = p.get("srs_total")

    prev_book = p.get("bookmaker")
    p["market_total"] = round(market_total, 1)
    p["bookmaker"] = bookmaker
    p["odds_source"] = "MANUAL_PASTE"
    if prev_book and prev_book != bookmaker:
        p["odds_over"] = None
        p["odds_under"] = None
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

    if model_total is not None:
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
    if p.get("league_segment") == "NCAA_MEN" and model_total is not None:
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

    _refresh_mc_for_market_total(p, round(market_total, 1))
    if isinstance(p.get("handicap_ev"), dict) and p.get("market_spread") is not None:
        _recompute_handicap_ev(p, bookmaker)


def _resolve_home_spread(p: dict, entry: dict) -> tuple[float, str]:
    """Convert pasted spread into (Home-referenced line, 'HOME'|'AWAY')."""
    sp_val = float(entry["spread_line"])
    pick_team = entry.get("pick_team")
    if pick_team == "HOME":
        return sp_val, "HOME"
    if pick_team == "AWAY":
        return -sp_val, "AWAY"
    if pick_team:
        h_raw, a_raw = _row_teams(p)
        npk = normalize_team(pick_team)
        sh = team_sim(npk, normalize_team(h_raw))
        sa = team_sim(npk, normalize_team(a_raw))
        if sa > sh:
            return -sp_val, "AWAY"
    return sp_val, "HOME"


def _recompute_handicap_ev(p: dict, bookmaker: str):
    main_sp = float(p["market_spread"])
    ho = p.get("odds_spread_home") or 1.85
    ao = p.get("odds_spread_away") or 1.85
    odds_info = {
        "has_spread_odds": True,
        "market_spread": main_sp,
        "market_total": p.get("market_total"),
        "spread_bookmaker": p.get("spread_bookmaker") or bookmaker,
        "odds_spread_home": p.get("odds_spread_home"),
        "odds_spread_away": p.get("odds_spread_away"),
        "market_ml_home": p.get("market_ml_home"),
        "market_ml_away": p.get("market_ml_away"),
        "ml_bookmaker": p.get("ml_bookmaker"),
        "spread_offers": [{
            "line": main_sp,
            "home_odd": float(ho),
            "home_book": bookmaker,
            "away_odd": float(ao),
            "away_book": bookmaker,
            "book_count": 1,
        }],
    }
    p["handicap_ev"] = evaluate_handicap_ev(
        odds_info=odds_info,
        mc_sim=p.get("mc_sim"),
        segment=p.get("league_segment") or "OTHER",
        game_id=p.get("game_id"),
        home_team=p.get("home_team", ""),
        away_team=p.get("away_team", ""),
        n_sims=8000,
    )


def apply_market_spread(p: dict, entry: dict, bookmaker: str):
    home_ref, picked_side = _resolve_home_spread(p, entry)
    home_ref = round(home_ref, 1)
    prev_sp_book = p.get("spread_bookmaker")
    p["market_spread"] = home_ref
    p["spread_bookmaker"] = bookmaker
    if prev_sp_book and prev_sp_book != bookmaker:
        p["odds_spread_home"] = None
        p["odds_spread_away"] = None
    if not p.get("odds_source") or p.get("odds_source") in ("BASELINE", "AVERAGE"):
        p["odds_source"] = "MANUAL_PASTE"
    price = entry.get("price")
    if price is not None:
        if picked_side == "HOME":
            p["odds_spread_home"] = price
        else:
            p["odds_spread_away"] = price
    _recompute_handicap_ev(p, bookmaker)


def apply_generic_manual_total(p: dict, entry: dict, bookmaker: str):
    """Attach pasted Over/Under line cleanly onto non-basketball daily sport records."""
    mkt_tot = round(float(entry["market_total"]), 1)
    prev_book = p.get("bookmaker")
    p["market_total"] = mkt_tot
    p["bookmaker"] = bookmaker
    p["odds_source"] = "MANUAL_PASTE"
    if prev_book and prev_book != bookmaker:
        p["odds_over"] = None
        p["odds_under"] = None
    price = entry.get("price")
    pick_side = entry.get("pick_side")
    if price is not None:
        if pick_side == "UNDER":
            p["odds_under"] = price
        elif pick_side == "OVER":
            p["odds_over"] = price
    man = p.setdefault("manual_odds", {})
    man["bookmaker"] = bookmaker
    man["source"] = "MANUAL_PASTE"
    man["total"] = {
        "line": mkt_tot,
        "pick_side": pick_side,
        "price": price,
    }


def apply_generic_manual_spread(p: dict, entry: dict, bookmaker: str):
    """Attach pasted handicap/spread line cleanly onto non-basketball daily sport records."""
    home_ref, picked_side = _resolve_home_spread(p, entry)
    home_ref = round(home_ref, 1)
    prev_book = p.get("spread_bookmaker")
    p["market_spread"] = home_ref
    p["spread_bookmaker"] = bookmaker
    if prev_book and prev_book != bookmaker:
        p["odds_spread_home"] = None
        p["odds_spread_away"] = None
    if not p.get("odds_source") or p.get("odds_source") in ("BASELINE", "AVERAGE"):
        p["odds_source"] = "MANUAL_PASTE"
    price = entry.get("price")
    if price is not None:
        if picked_side == "HOME":
            p["odds_spread_home"] = price
        else:
            p["odds_spread_away"] = price
    man = p.setdefault("manual_odds", {})
    man["bookmaker"] = bookmaker
    man["source"] = "MANUAL_PASTE"
    man["spread"] = {
        "home_line": home_ref,
        "away_line": round(-home_ref, 1),
        "picked_side": picked_side,
        "price": price,
    }


def _generic_league_match(p: dict, league_spec: str) -> bool:
    spec = league_spec.strip().lower()
    if not spec or spec == "all":
        return True
    tokens = {t.strip() for t in spec.split(",") if t.strip()}
    raw_lid = str(p.get("league_id") or "").strip().lower()
    raw_lg = str(p.get("league") or "").strip().lower()
    return raw_lid in tokens or raw_lg in tokens


def run_generic_sport_pass(
    data: dict,
    raw_text: str,
    sport: str,
    league_spec: str,
    bookmaker: str,
    dry_run: bool,
) -> int:
    """Inject manual totals/handicaps into non-basketball `*_daily_predictions.json` payloads."""
    rows = data.get("upcoming_matches")
    if not isinstance(rows, list):
        rows = data.get("predictions") if isinstance(data.get("predictions"), list) else []
    candidates = [p for p in rows if isinstance(p, dict) and _generic_league_match(p, league_spec)]
    entries = parse_sportsbook_paste(raw_text)
    print(f"[{sport}] Parsed {len(entries)} pasted entries | Candidate matches ({league_spec}): {len(candidates)}")

    matched_totals = []
    matched_spreads = []
    unmatched = []
    for e in entries:
        p, score = match_prediction(e, candidates)
        if p is not None:
            if e["kind"] == "total":
                if not dry_run:
                    apply_generic_manual_total(p, e, bookmaker)
                matched_totals.append((e, p, score))
            elif e["kind"] == "spread":
                if not dry_run:
                    apply_generic_manual_spread(p, e, bookmaker)
                matched_spreads.append((e, p, score))
        else:
            unmatched.append((e, score))

    total_matched = len(matched_totals) + len(matched_spreads)
    print(f"[{sport}] Matched: {total_matched} / {len(entries)} (Totals: {len(matched_totals)}, Spreads: {len(matched_spreads)}) | Unmatched: {len(unmatched)}")
    if unmatched:
        print("\nUnmatched entries:")
        for e, sc in unmatched:
            lbl = f"mkt={e['market_total']}" if e["kind"] == "total" else f"hcp={e['spread_line']:+g}"
            print(f"  - {e['team_a']} vs {e['team_b']} ({lbl}, best_sim={sc:.2f})")

    if matched_totals:
        print("\nInjected Manual Totals:")
        for e, p, _ in matched_totals[:12]:
            h, a = _row_teams(p)
            exp_t = p.get("expected_total") or p.get("model_total") or (p.get("consensus") or {}).get("expected_total_goals")
            print(f"  {h} vs {a} | Mkt={e['market_total']} | Exp={exp_t}")

    if matched_spreads:
        print("\nInjected Manual Handicaps:")
        for e, p, _ in matched_spreads[:12]:
            h, a = _row_teams(p)
            home_ref, _ = _resolve_home_spread(p, e)
            print(f"  {h} vs {a} | MktHome={home_ref:+.1f}")

    return total_matched


def matches_league_spec(p: dict, league_spec: str) -> bool:
    """Filter prediction row against league spec ('9116', 'women', 'women_d1', 'women_d2', '423', 'all')."""
    spec = league_spec.strip().lower()
    if spec == "all":
        return True

    raw_lid = p.get("league_id")
    try:
        lid = int(raw_lid) if raw_lid is not None else None
    except (TypeError, ValueError):
        lid = None

    tokens = {t.strip() for t in spec.split(",") if t.strip()}
    is_d1_w = lid is not None and (lid == 423 or (42300 <= lid <= 42399))
    is_d2_w = lid == 9423
    is_d1_m = lid is not None and (lid == 116 or (11600 <= lid <= 11699))

    if "women" in tokens and (is_d1_w or is_d2_w):
        return True
    if "women_d1" in tokens and is_d1_w:
        return True
    if "women_d2" in tokens and is_d2_w:
        return True
    if "d2" in tokens and lid == 9116:
        return True
    if "men_d1" in tokens and is_d1_m:
        return True
    if "423" in tokens and is_d1_w:
        return True
    if "116" in tokens and is_d1_m:
        return True
    return str(raw_lid) in tokens


def _default_file_for_spec(date_str: str, league_spec: str, sport: str = "basketball") -> str | None:
    base_dir = os.path.join(REPO_ROOT, "data", "manual_odds")
    if sport != "basketball":
        return os.path.join(base_dir, f"{date_str}_{sport}.txt")
    spec = league_spec.strip().lower()
    if spec in ("women", "423,9423"):
        cands = [f"{date_str}_women.txt"]
    elif spec in ("women_d1", "423"):
        cands = [f"{date_str}_women_d1.txt", f"{date_str}_women.txt"]
    elif spec in ("women_d2", "9423"):
        cands = [f"{date_str}_women_d2.txt", f"{date_str}_d2_women.txt", f"{date_str}_women.txt"]
    else:
        cands = [f"{date_str}_d2.txt"]
    for name in cands:
        path = os.path.join(base_dir, name)
        if os.path.exists(path):
            return path
    return os.path.join(base_dir, cands[0])


def run_injection_pass(data: dict, raw_text: str, league_spec: str, bookmaker: str, dry_run: bool):
    preds = data.get("predictions", [])
    candidates = [p for p in preds if matches_league_spec(p, league_spec)]
    entries = parse_sportsbook_paste(raw_text)
    print(f"Parsed {len(entries)} pasted entries | Candidate games ({league_spec}): {len(candidates)}")

    matched_totals = []
    matched_spreads = []
    unmatched = []
    for e in entries:
        p, score = match_prediction(e, candidates)
        if p is not None:
            if e["kind"] == "total":
                if not dry_run:
                    apply_market_line(p, e["market_total"], e["pick_side"], e["price"], bookmaker)
                matched_totals.append((e, p, score))
            elif e["kind"] == "spread":
                if not dry_run:
                    apply_market_spread(p, e, bookmaker)
                matched_spreads.append((e, p, score))
        else:
            unmatched.append((e, score))

    total_matched = len(matched_totals) + len(matched_spreads)
    print(f"Matched: {total_matched} / {len(entries)} (Totals: {len(matched_totals)}, Spreads: {len(matched_spreads)}) | Unmatched: {len(unmatched)}")
    if unmatched:
        print("\nUnmatched entries:")
        for e, sc in unmatched:
            lbl = f"mkt={e['market_total']}" if e["kind"] == "total" else f"hcp={e['spread_line']:+g}"
            print(f"  - {e['team_a']} vs {e['team_b']} ({lbl}, best_sim={sc:.2f})")

    if matched_totals:
        plays = sorted(matched_totals, key=lambda x: abs((x[1].get("model_total") or 0) - x[0]["market_total"]), reverse=True)
        print("\nTop 12 Model vs Manual Total Edges:")
        for e, p, _ in plays[:12]:
            mt = p.get("model_total")
            mkt = e["market_total"]
            ed = round(mt - mkt, 1) if mt is not None else 0.0
            se = (p.get("smart_edge") or {}).get("tag") or ""
            print(f"  {p.get('home_team')} vs {p.get('away_team')} | Model={mt} Mkt={mkt} Edge={ed:+.1f} | {p.get('decision')} {se}")

    if matched_spreads:
        print("\nManual Spreads vs Model / MC:")
        for e, p, _ in matched_spreads[:15]:
            home_ref, _ = _resolve_home_spread(p, e)
            xh, xa = p.get("xpts_h"), p.get("xpts_a")
            mdl_sp = round(float(xh) - float(xa), 1) if (xh is not None and xa is not None) else None
            mc_sp = (p.get("mc_sim") or {}).get("mc_spread") if isinstance(p.get("mc_sim"), dict) else None
            fav_side = f"{p.get('home_team')} {home_ref:+.1f}" if home_ref < 0 else f"{p.get('away_team')} {-home_ref:+.1f}"
            print(f"  {p.get('home_team')} vs {p.get('away_team')} | Mkt={fav_side} | Mdl(H-A)={mdl_sp} | MC(H-A)={mc_sp}")

    return total_matched


def main():
    parser = argparse.ArgumentParser(description="Inject manual sportsbook O/U & Spread odds into daily predictions.")
    parser.add_argument("--sport", default="basketball", choices=SUPPORTED_SPORTS, help="Target sport module (default: basketball)")
    parser.add_argument("--date", default=datetime.now().strftime("%Y-%m-%d"), help="Target date YYYY-MM-DD")
    parser.add_argument("--file", help="Path to pasted odds text file")
    parser.add_argument("--stdin", action="store_true", help="Read pasted odds from stdin")
    parser.add_argument("--women", action="store_true", help="Target NCAA Women (D1 423* + D2 9423) and read <DATE>_women.txt")
    parser.add_argument("--all", action="store_true", help="Inject both <DATE>_d2.txt (9116) and <DATE>_women.txt (women) if present")
    parser.add_argument("--leagues", default=None, help="League preset or comma-separated IDs (default: 9116 for basketball; all for other sports)")
    parser.add_argument("--target-file", default=None, help="Optional override path for target prediction JSON")
    parser.add_argument("--bookmaker", default="MANUAL", help="Bookmaker label (default: MANUAL)")
    parser.add_argument("--no-sync", action="store_true", help="Skip syncing to Sports Analytics/public/data/")
    parser.add_argument("--dry-run", action="store_true", help="Parse and match without writing files")
    args = parser.parse_args()

    if args.sport != "basketball":
        rel_name = f"{args.sport}_daily_predictions.json"
        pred_path = args.target_file or os.path.join(REPO_ROOT, "data", args.sport, rel_name)
        if not os.path.exists(pred_path):
            print(f"Prediction file not found: {pred_path}")
            sys.exit(1)
        with open(pred_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        if args.file:
            with open(args.file, "r", encoding="utf-8") as f:
                raw_text = f.read()
        elif args.stdin:
            raw_text = sys.stdin.read()
        else:
            default_path = _default_file_for_spec(args.date, "all", sport=args.sport)
            if not default_path or not os.path.exists(default_path):
                print(f"No --file or --stdin passed, and {default_path} does not exist.")
                sys.exit(1)
            with open(default_path, "r", encoding="utf-8") as f:
                raw_text = f.read()

        league_spec = args.leagues or "all"
        total_matched = run_generic_sport_pass(data, raw_text, args.sport, league_spec, args.bookmaker, args.dry_run)
        if not args.dry_run and total_matched > 0:
            with open(pred_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            print(f"\nUpdated: {pred_path}")
            sync_dir = os.path.join(DEFAULT_SYNC_BASE, args.sport)
            if not args.no_sync and os.path.isdir(sync_dir):
                sync_path = os.path.join(sync_dir, os.path.basename(pred_path))
                with open(sync_path, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)
                print(f"Synced:  {sync_path}")
        return

    pred_path = args.target_file or os.path.join(REPO_ROOT, "data", "basketball", f"universal_predictions_{args.date}_v2.json")
    if not os.path.exists(pred_path):
        print(f"Prediction file not found: {pred_path}")
        sys.exit(1)

    with open(pred_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    total_matched = 0
    if args.all and not args.file and not args.stdin:
        batches = [("9116", _default_file_for_spec(args.date, "9116")), ("women", _default_file_for_spec(args.date, "women"))]
        found_any = False
        for spec, path in batches:
            if path and os.path.exists(path):
                found_any = True
                print(f"=== Running {spec} from {path} ===")
                with open(path, "r", encoding="utf-8") as f:
                    total_matched += run_injection_pass(data, f.read(), spec, args.bookmaker, args.dry_run)
        if not found_any:
            print(f"Neither _d2.txt nor _women.txt found for {args.date} in data/manual_odds/.")
            sys.exit(1)
    else:
        if args.leagues is not None:
            league_spec = args.leagues
        elif args.women:
            league_spec = "women"
        elif args.file and "women" in os.path.basename(args.file).lower():
            league_spec = "women"
        else:
            league_spec = "9116"

        if args.file:
            with open(args.file, "r", encoding="utf-8") as f:
                raw_text = f.read()
        elif args.stdin:
            raw_text = sys.stdin.read()
        else:
            default_path = _default_file_for_spec(args.date, league_spec)
            if not os.path.exists(default_path) and args.leagues is None and not args.women:
                women_path = _default_file_for_spec(args.date, "women")
                if women_path and os.path.exists(women_path):
                    default_path = women_path
                    league_spec = "women"
                    print(f"[Auto-detected] Using {default_path} for NCAA Women.")
            if not os.path.exists(default_path):
                print(f"No --file or --stdin passed, and {default_path} does not exist.")
                sys.exit(1)
            with open(default_path, "r", encoding="utf-8") as f:
                raw_text = f.read()

        total_matched = run_injection_pass(data, raw_text, league_spec, args.bookmaker, args.dry_run)

    if not args.dry_run and total_matched > 0:
        with open(pred_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        print(f"\nUpdated: {pred_path}")

        sync_path = os.path.join(DEFAULT_SYNC_DIR, f"universal_predictions_{args.date}_v2.json")
        if not args.no_sync and os.path.isdir(DEFAULT_SYNC_DIR):
            with open(sync_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            print(f"Synced:  {sync_path}")


if __name__ == "__main__":
    main()
