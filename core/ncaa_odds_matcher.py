"""
core/ncaa_odds_matcher.py
=========================
Lightweight matcher that maps NCAA D1 games fetched from ncaa-api
(names.short / seo) to API-Basketball's numeric game_id (from the
daily /games?date=... cache or response) strictly for live sportsbook
market odds lookup (/odds?game={game_id}).
"""

import difflib
import re

_ABBREV_MAP = [
    (r"\bn\.c\.\b", "north carolina"),
    (r"\bs\.c\.\b", "south carolina"),
    (r"\bn\.m\.\b", "new mexico"),
    (r"\bn\.d\.\b", "north dakota"),
    (r"\bs\.d\.\b", "south dakota"),
    (r"\bst\.\s+(?=peter|john|mary|thomas|bonaventure|joseph|francis|louis)", "saint "),
    (r"\bst\.?(?=\s|$)", "state"),
    (r"\bmt\.?(?=\s|$)", "mount"),
    (r"\bft\.?(?=\s|$)", "fort"),
    (r"\bala\.?(?=\s|$)", "alabama"),
    (r"\bariz\.?(?=\s|$)", "arizona"),
    (r"\bark\.?(?=\s|$)", "arkansas"),
    (r"\bcalif\.?(?=\s|$)", "california"),
    (r"\bcolo\.?(?=\s|$)", "colorado"),
    (r"\bconn\.?(?=\s|$)", "connecticut"),
    (r"\bdel\.?(?=\s|$)", "delaware"),
    (r"\bfla\.?(?=\s|$)", "florida"),
    (r"\bga\.?(?=\s|$)", "georgia"),
    (r"\bill\.?(?=\s|$)", "illinois"),
    (r"\bind\.?(?=\s|$)", "indiana"),
    (r"\bkan\.?(?=\s|$)", "kansas"),
    (r"\bky\.?(?=\s|$)", "kentucky"),
    (r"\bla\.?(?=\s|$)", "louisiana"),
    (r"\bmass\.?(?=\s|$)", "massachusetts"),
    (r"\bmich\.?(?=\s|$)", "michigan"),
    (r"\bminn\.?(?=\s|$)", "minnesota"),
    (r"\bmiss\.?(?=\s|$)", "mississippi"),
    (r"\bmo\.?(?=\s|$)", "missouri"),
    (r"\bmont\.?(?=\s|$)", "montana"),
    (r"\bneb\.?(?=\s|$)", "nebraska"),
    (r"\bnev\.?(?=\s|$)", "nevada"),
    (r"\bokla\.?(?=\s|$)", "oklahoma"),
    (r"\bore\.?(?=\s|$)", "oregon"),
    (r"\bpa\.?(?=\s|$)", "pennsylvania"),
    (r"\btenn\.?(?=\s|$)", "tennessee"),
    (r"\btex\.?(?=\s|$)", "texas"),
    (r"\bva\.?(?=\s|$)", "virginia"),
    (r"\bwash\.?(?=\s|$)", "washington"),
    (r"\bwis\.?(?=\s|$)", "wisconsin"),
    (r"\bwyo\.?(?=\s|$)", "wyoming"),
    (r"\bcaro\.?(?=\s|$)", "carolina"),
    (r"\bso\.?(?=\s|$)", "southern"),
    (r"\bno\.?(?=\s|$)", "northern"),
    (r"\beast\.?(?=\s|$)", "eastern"),
    (r"\bwest\.?(?=\s|$)", "western"),
    (r"\bcent\.?(?=\s|$)", "central"),
    (r"\bmid\.?(?=\s|$)", "middle"),
    (r"\bintl\.?(?=\s|$)", "international"),
]

_ALIAS_MAP = {
    "uconn": "connecticut",
    "ole miss": "mississippi",
    "umass": "massachusetts",
    "nc state": "north carolina state",
    "n c state": "north carolina state",
    "pitt": "pittsburgh",
    "penn": "pennsylvania",
    "smu": "southern methodist",
    "tcu": "texas christian",
    "byu": "brigham young",
    "vcu": "virginia commonwealth",
    "ucf": "central florida",
    "unlv": "nevada las vegas",
    "utep": "texas el paso",
    "utsa": "texas san antonio",
    "utrgv": "texas rio grande valley",
    "lsu": "louisiana state",
    "usc": "southern california",
    "niu": "northern illinois",
    "siue": "siu edwardsville",
    "uic": "illinois chicago",
    "csun": "cal state northridge",
    "umkc": "kansas city",
    "umbc": "maryland baltimore county",
    "uncw": "unc wilmington",
    "uncg": "unc greensboro",
    "unca": "unc asheville",
    "fiu": "florida international",
    "fau": "florida atlantic",
    "uab": "alabama birmingham",
    "ut martin": "tennessee martin",
    "ut arlington": "texas arlington",
    "louisiana monroe": "ul monroe",
    "texas am cc": "texas am corpus christi",
    "texas am corpus": "texas am corpus christi",
    "nicholls state": "nicholls",
    "grambling state": "grambling",
    "utah valley state": "utah valley",
    "wisconsin green bay": "green bay",
    "wisconsin milwaukee": "milwaukee",
    "saint francis ill": "saint francis il",
    "north central mn": "north central",
    "north central minnesota": "north central",
    "baptist bible": "mission",
    "a m": "am",
}

_STRIP_MASCOTS = {
    "rams", "coyotes", "chargers", "tigers", "eagles", "hawks", "bulldogs",
    "wildcats", "bears", "lions", "panthers", "cougars", "warriors", "pirates",
    "knights", "raiders", "bruins", "cardinals", "owls", "rebels", "spartans",
    "wolves", "huskies", "aggies", "mustangs", "falcons", "broncos", "bison",
    "bobcats", "terriers", "beavers", "gophers", "badgers", "longhorns",
    "sooners", "jayhawks", "tar heels", "hoosiers", "boilermakers",
}

_MODIFIER_WORDS = {
    "state", "tech", "am", "oh", "fl", "il", "md", "northern", "southern",
    "eastern", "western", "central", "middle", "saint",
}


def normalize_ncaa_name(name: str) -> str:
    if not name:
        return ""
    s = str(name).lower().strip()
    s = re.sub(r"\s+\(?w\)?$", "", s)
    s = re.sub(r"\s+women$", "", s)
    s = s.replace("&", " ").replace("'", "").replace("’", "")
    for pat, repl in _ABBREV_MAP:
        s = re.sub(pat, repl, s)
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"\bcal st\b", "cal state", s)
    s = re.sub(r"\bcs\b", "cal state", s)
    s = re.sub(r"\bcsu\b", "cal state", s)
    s = re.sub(r"\buniv\b", "university", s)
    s = re.sub(r"\buniversity of\b", "", s).strip()
    words = s.split()
    if len(words) >= 2 and words[-1] in _STRIP_MASCOTS:
        words = words[:-1]
    s = " ".join(words)
    return _ALIAS_MAP.get(s, s)


def _name_similarity(raw_a: str, raw_b: str) -> float:
    na = normalize_ncaa_name(raw_a)
    nb = normalize_ncaa_name(raw_b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0

    tok_a = set(na.split())
    tok_b = set(nb.split())

    # Guard against colliding distinct campuses (e.g. Miami vs Miami OH, Georgia vs Georgia State)
    if (tok_a & _MODIFIER_WORDS) != (tok_b & _MODIFIER_WORDS):
        return 0.0

    # Token Jaccard + sequence similarity blend
    seq = difflib.SequenceMatcher(None, na, nb).ratio()
    jacc = len(tok_a & tok_b) / max(1, len(tok_a | tok_b))
    if na in nb or nb in na:
        return max(seq, 0.88)
    return 0.65 * seq + 0.35 * jacc


def match_odds_game_id(ncaa_home: str, ncaa_away: str, api_games: list[dict]):
    """
    Find the matching API-Basketball game_id for an NCAA game from `api_games`.
    Each entry in `api_games` should have keys: `id`, `home`, `away`.
    Checks direct (home, away) first, then swapped neutral-site fallback.
    Returns matched `id` or None.
    """
    if not api_games or not ncaa_home or not ncaa_away:
        return None

    best_direct = (0.0, None)
    best_swapped = (0.0, None)

    for ag in api_games:
        ag_id = ag.get("id")
        ag_h = ag.get("home") or ""
        ag_a = ag.get("away") or ""
        if not ag_id or not ag_h or not ag_a:
            continue

        hs = _name_similarity(ncaa_home, ag_h)
        as_ = _name_similarity(ncaa_away, ag_a)
        if hs >= 0.78 and as_ >= 0.78:
            score = (hs + as_) / 2.0
            if score > best_direct[0]:
                best_direct = (score, ag_id)

        sh = _name_similarity(ncaa_home, ag_a)
        sa = _name_similarity(ncaa_away, ag_h)
        if sh >= 0.85 and sa >= 0.85:
            score = (sh + sa) / 2.0
            if score > best_swapped[0]:
                best_swapped = (score, ag_id)

    if best_direct[1] is not None and best_direct[0] >= 0.82:
        return best_direct[1]
    if best_swapped[1] is not None and best_swapped[0] >= 0.88:
        return best_swapped[1]
    return None
