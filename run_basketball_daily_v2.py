"""
run_basketball_daily.py
========================
Universal daily basketball prediction runner.
Chains: fixtures -> team stats -> league config -> engine -> predictions output.

Works for ANY league available on api-basketball.com.

Usage:
    python run_basketball_daily.py                         # all leagues today
    python run_basketball_daily.py --league_id 40          # BBL Germany only
    python run_basketball_daily.py --date 2026-03-20       # specific date
    python run_basketball_daily.py --min_games 3           # only leagues with 3+ games
    python run_basketball_daily.py --mode full             # full sharp layer
    python run_basketball_daily.py --refresh               # re-fetch fixtures from API
    python run_basketball_daily.py --trace                 # show engine math trace

Output:
    Console: matchup-by-matchup prediction table
    File:    data/basketball_predictions_YYYY-MM-DD.json
"""

import io
import sys
import os
import json
import argparse
import requests
import math
import glob
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
from scipy.stats import norm

from core.live_match_center import build_live_match_center
from core.confidence_score import compute_confidence
from core.basketball_mc_box_estimator import estimate_mc_game_profile
from core.basketball_quarter_mc import simulate_basketball_game_mc
from core.basketball_handicap_ev import evaluate_handicap_ev
from run_confidence_report import load_leaderboard, get_team_stats
from core.sdi_lookup import load_sdi_index, get_sdi_record
from utils.season_boxscore import get_matchup_season_boxscore
from core.odds_client import fetch_game_odds
from core.mismatch_detector import detect_mismatch
from core.ncaa_conference_resolver import resolve_ncaa_conference, is_ncaa_league, get_api_league_id
from core.ncaa_api_client import (
    NCAA_D1_LEAGUE_IDS,
    NCAA_D1_MEN_LID,
    NCAA_D1_WOMEN_LID,
    NCAA_D2_LEAGUE_IDS,
    NCAA_D2_MEN_LID,
    NCAA_D2_WOMEN_LID,
    fetch_ncaa_scoreboard,
    is_ncaa_api_game_id,
)
from core.ncaa_odds_matcher import match_odds_game_id

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass  # Python < 3.7

# Add project root
sys.path.append(os.path.abspath(os.path.dirname(__file__)))
load_dotenv()

API_KEY = os.getenv("API_BASKETBALL_KEY")
BASE_URL = "https://v1.basketball.api-sports.io"
HEADERS = {"x-apisports-key": API_KEY}
ET_TZ    = timezone.utc


# ------------------------------------------------------------------
# LEAGUES EXCLUDED FROM THIS RUNNER
# ONLY USA Leagues are excluded, as they are covered by dedicated scripts.
# ------------------------------------------------------------------
EXCLUDED_LEAGUE_IDS = set()
EXCLUDED_LEAGUE_NAMES = set()


# ------------------------------------------------------------------
# HELPERS
# ------------------------------------------------------------------

TEAM_NAME_OVERRIDES = {
    "Psychikou": "Psyhiko Athens",
    "Trikala": "Am Ikaroi Trikalon",
    "BK Zaporozhye": "Zaporizhye",
    "Escolar Aleman": "Aleman",
    "Beeliar Boodjar": "Cockburn",
    "Mandurah Magic": "Mandurah",
    "Cockburn Cougars": "Cockburn",
    "Turan Turkistan": "Turan",
    # --- NCAA Division 1 (Irregular Acronyms & Nicknames) ---
    "NC State":                    "North Carolina State Wolfpack",
    "Miami (FL)":                  "Miami Hurricanes",
    "Miami FL":                    "Miami Hurricanes",
    "Miami (OH)":                  "Miami (OH) RedHawks",
    "Miami OH":                    "Miami (OH) RedHawks",
    "Loyola Chicago":              "Loyola (IL) Ramblers",
    "Loyola-Chicago":              "Loyola (IL) Ramblers",
    "Loyola Marymount":            "Loyola Marymount Lions",
    "Loyola MD":                   "Loyola (MD) Greyhounds",
    "Texas A&M-CC":                "Texas A&M-Corpus Christi Islanders",
    "Texas A&M-Corpus":            "Texas A&M-Corpus Christi Islanders",
    "Texas A&M-Commerce":          "Texas A&M-Commerce Lions",
    "TAMU-Commerce":               "Texas A&M-Commerce Lions",
    "Prairie View":                "Prairie View A&M Panthers",
    "Grambling":                   "Grambling State Tigers",
    "Florida A&M":                 "Florida A&M Rattlers",
    "Nicholls State":              "Nicholls Colonels",
    "St. John's":                  "St. John's Red Storm",
    "Saint John's":                "St. John's Red Storm",
    "St. Thomas (MN)":             "St. Thomas (MN) Tommies",
    "St. Mary's":                  "Saint Mary's Gaels",
    "Saint Mary's":                "Saint Mary's Gaels",
    "St. Bonaventure":             "St. Bonaventure Bonnies",
    "Saint Bonaventure":           "St. Bonaventure Bonnies",
    "St. Peter's":                 "Saint Peter's Peacocks",
    "Saint Peter's":               "Saint Peter's Peacocks",
    "St. Joseph's":                "Saint Joseph's Hawks",
    "Saint Joseph's":              "Saint Joseph's Hawks",
    "Mount St. Mary's":            "Mount St. Mary's Mountaineers",
    "UMKC":                        "Kansas City Roos",
    "Kansas City":                 "Kansas City Roos",
    "Omaha":                       "Nebraska Omaha Mavericks",
    "Nebraska-Omaha":              "Nebraska Omaha Mavericks",
    "UL Monroe":                   "Louisiana-Monroe Warhawks",
    "Louisiana-Monroe":            "Louisiana-Monroe Warhawks",
    "Louisiana":                   "Louisiana Ragin' Cajuns",
    "Louisiana-Lafayette":         "Louisiana Ragin' Cajuns",
    "ULL":                         "Louisiana Ragin' Cajuns",
    "SIU Edwardsville":            "SIU-Edwardsville Cougars",
    "SIUE":                        "SIU-Edwardsville Cougars",
    "UIC":                         "UIC Flames",
    "Cal Poly":                    "Cal Poly Mustangs",
    "UC Santa Barbara":            "UC Santa Barbara Gauchos",
    "UCSB":                        "UC Santa Barbara Gauchos",
    "UC Irvine":                   "UC Irvine Anteaters",
    "UC Davis":                    "UC Davis Aggies",
    "UC Riverside":                "UC Riverside Highlanders",
    "UC San Diego":                "UC San Diego Tritons",
    "CSU Bakersfield":             "Cal State Bakersfield Roadrunners",
    "CS Fullerton":                "Cal State Fullerton Titans",
    "CS Northridge":               "Cal State Northridge Matadors",
    "CSUN":                        "Cal State Northridge Matadors",
    "Long Beach State":            "Long Beach State Beach",
    "Hawai'i":                     "Hawaii Rainbow Warriors",
    "Hawaii":                      "Hawaii Rainbow Warriors",
    "Penn":                        "Pennsylvania Quakers",
    "Pitt":                        "Pittsburgh Panthers",
    "UConn":                       "UConn Huskies",
    "Connecticut":                 "UConn Huskies",
    "Ole Miss":                    "Ole Miss Rebels",
    "Southern Miss":               "Southern Miss Golden Eagles",
    "USC":                         "USC Trojans",
    "LSU":                         "LSU Tigers",
    "SMU":                         "SMU Mustangs",
    "TCU":                         "TCU Horned Frogs",
    "BYU":                         "BYU Cougars",
    "Brigham Young":               "BYU Cougars",
    "UCF":                         "UCF Knights",
    "UNLV":                        "UNLV Rebels",
    "UTSA":                        "UTSA Roadrunners",
    "UTEP":                        "UTEP Miners",
    "UT Arlington":                "UT Arlington Mavericks",
    "UT Rio Grande Valley":        "UT Rio Grande Valley Vaqueros",
    "UTRGV":                       "UT Rio Grande Valley Vaqueros",

    # --- Australia NBL1 (Multiple Regions) ---
    "Penrith P.":                  "Penrith Panthers",
    "Penrith P. W":                "Penrith Panthers",
    "Hornsby S.":                  "Hornsby Ku-Ring-Gai Spiders",
    "Hornsby S. W":                "Hornsby Ku-Ring-Gai Spiders",
    "Manly W.":                    "Manly Warringah Sea Eagles",
    "Manly W. W":                  "Manly Warringah Sea Eagles",
    "Maitland M.":                 "Maitland Mustangs",
    "Albury W":                    "Albury-Wodonga Bandits",
    "Southern District":           "Southern District Spartans",
    "Warwick Senators":            "Warwick Senators",
    "Willetton Tigers":            "Willetton Tigers",
    "Lakeside Lightning":          "Lakeside Lightning",
    "Perry Lakes Hawks":           "Perry Lakes Hawks",
    "Rockingham Flames":           "Rockingham Flames",
    "Joondalup Wolves":            "Joondalup Wolves",
    "Geraldton Buccaneers":        "Geraldton Buccaneers",
    "Goldfields Giants":           "Goldfields Giants",
    "Nunawading Spectres":         "Nunawading Spectres",
    "Frankston Blues":             "Frankston Blues",
    "Geelong United":              "Geelong United",
    "Kilsyth Cobras":              "Kilsyth Cobras",
    "Ballarat Miners":             "Ballarat Miners",
    "Dandenong Rangers":           "Dandenong Rangers",
    "Diamond Valley Eagles":       "Diamond Valley Eagles",
    "Eltham Wildcats":             "Eltham Wildcats",
    "Knox Raiders":                "Knox Raiders",
    "Ringwood Hawks":              "Ringwood Hawks",
    "Waverley Falcons":            "Waverley Falcons",
    "Perth Redbacks":              "Perth Redbacks",
    "East Perth Eagles":           "East Perth Eagles",

    # --- Australia NBL1 North Men (207) ---
    # Maps API prediction names → stats file canonical names (generated by generate_advanced_metrics.py)
    "Gold Coast Rollers":          "Gold Coast Rollers",   # Fixed: no longer merges into North Gold Coast
    "Cairns Marlins":              "Cairns",
    "Ipswich Force":               "Ipswich",
    "Logan Thunder":               "Logan",
    "Mackay Meteors":              "Mackay",
    "Northside Wizards":           "Northside",
    "Rockhampton Rockets":         "Rockhampton",
    "Townsville Heat":             "Townsville",
    "SW Metro Pirates":            "South West Metro Pirates",
    # Brisbane Capitals, Sunshine Coast Phoenix, North Gold Coast Seahawks, Southern District Spartans
    # all match the stats file exactly — no override needed. Southern District → line 86 above.

    # --- Australia NBL1 North Women (208) ---
    "Gold Coast Rollers W":        "Gold Coast Rollers W",
    "Cairns W":                    "Cairns",
    "Ipswich Force W":             "Ipswich",
    "Logan Thunder W":             "Logan",
    "Mackay Meteorettes W":        "Mackay",
    "Northside Wizards W":         "Northside",
    "Rockhampton Cyclones W":      "Rockhampton W",
    "Townsville Flames W":         "Townsville",
    "SW Metro Pirates W":          "South West Metro Pirates W",
    "Brisbane Capitals W":         "Brisbane Capitals",
    "Sunshine Coast Phoenix W":    "Sunshine Coast Phoenix",
    "Southern District Spartans W": "Southern District Spartans",
    "North Gold Coast Seahawks W": "North Gold Coast Seahawks",

    # --- Austria Superliga (217) ---
    "Graz UBSC": "UBSC Raiffeisen Graz",
    "BBC Nord": "Eisenstadt Dragonz",
    "Furstenfeld": "Panthers Fürstenfeld",
    "Vienna Basket": "BC Vienna",
    "Klosterneuburg Dukes": "BK Dukes",
    "Wels": "Raiffeisen Flyers Wels",
    "Oberwart Gunners": "Unger Steel Gunners Oberwart",
    # --- Iceland Premier League (48) ---
    "KR Basket": "KR Reykjavik",
    # --- Belarus Premier League (111) ---
    "Borisfen 2": "Borisfen Mogilev Youth",
    "SDUSHOR Minsk": "RCOP-SDUSHOR",
    # --- China CBA (31) ---
    "Zhejiang Guangsha": "Zhejiang Golden Bulls",
    # --- Poland Energa Basket Liga (72) ---
    "Ostrow Wielkopolski": "Stal Ostrów Wielkopolski",
    "Dabrowa Gornicza": "MKS Dąbrowa Górnicza",
    "Zielona Gora": "Enea Zastal Zielona Góra",
    "Torun": "Twarde Pierniki Toruń",
    "Gornik Walbrzych": "Górnik Trans.eu Walbrzych",
    # --- Puerto Rico BSN (76) ---
    # Note: Leaderboard now stores API-native names. No overrides needed.
    # --- Europe ABA League (198) ---
    "FMP Beograd": "FMP SoccerBet",
    "Spartak Subotica": "Spartak Office Shoes",
    "Mega Basket": "Mega MIS",
    # --- Europe BNXT League (368) ---
    "Zwolle": "Landstede Hammers",
    # --- Europe Euroleague (120) ---
    "Crvena Zvezda Meridianbet": "Crvena Zvezda Belgrade",
    "Olimpia Milano": "EA7 Emporio Armani Milan",
    "Valencia": "Valencia Basket",
    "Virtus Bologna": "Virtus Segafredo Bologna",
    "Virtus Bologna": "Virtus Segafredo Bologna",
    "Bayern": "FC Bayern Munich",
    "Baskonia": "Baskonia Vitoria-Gasteiz",
    "Maccabi Tel Aviv": "Maccabi Playtika Tel Aviv",
    "Panathinaikos":  "Panathinaikos Athens",
    "Barcelona": "FC Barcelona",
    "Olympiacos": "Olympiacos Piraeus",
    # --- USA NBA W (13) ---
    "Golden State Valkyries W": "Golden State Valkyries",
    "Las Vegas Aces W": "Las Vegas Aces",
    "Phoenix Mercury W": "Phoenix Mercury",
    # --- Lithuania NKL (61) ---
    "Zalgiris Kaunas 2": "Zalgiris Kaunas II",
    # --- Romania Divizia A (78) ---
    "Municipal Galati": "CSM Galati",
    "CSM Oradea": "CSM CSU Oradea",
    # --- Poland 1 Liga (71) ---
    "R. Rzeszow": "Resovia",
    "Lancut": "Solvera Sokół Łańcut",
    "Poli. Opolska": "Weegree AZS Politechnika Opolska",
    "Starogard Gdanski": "SKS Starogard Gdanski",
    # --- ABA League 2 (203) ---
    "Siroki Brijeg": "Široki TT Kabeli",
    "Helios Domzale": "Kansai Helios Domžale",
    # --- Japan B League (56) ---
    "Hiroshima D.": "Hiroshima Dragonflies",
    # --- Denmark Basketligaen (34) ---
    "Herlev Wolfpack": "BMS Herlev",
    # --- Belgium Pro Basketball League (374) ---
    "Antwerp Giants":              "Windrose Giants Antwerp",
    "Spirou Charleroi":            "Spirou Basket",
    "Oostende":                    "Filou Oostende",
    "Mechelen":                    "Kangoeroes",
    "Okapi Aalst":                 "Okapi Aalstar",
    "Limburg":                     "Limburg United",
    "Kortrijk":                    "Kortrijk Spurs",
    "Mons-Hainaut":                "Union Mons-Hainaut",
    "Liege":                       "Liege Basket",
    # --- Netherlands DBL (65) ---
    "Den Helder":                  "Den Helder Suns",
    "Zwolle":                      "Landstede Hammers",
    "Leiden":                      "ZZ Leiden",
    "BAL Weert":                   "PrismaWorx BAL",
    "Rotterdam":                   "Rotterdam City Basketball",
    "Den Bosch":                   "Heroes Den Bosch",
    # --- Argentina Liga A (18) ---
    "Ferro": "Ferro Carril Oeste",
    "Obera TC": "Obera Tennis Club",
    # --- Italy Serie A2 (242) ---
    "Urania Milano": "Wegreenit Urania Milano",
    "Blu Basket Bergamo": "Gruppo Mascio Bergamo",
    "Basket Torino": "Reale Mutua Torino",
    "Pesaro": "Victoria Libertas Pesaro",
    # --- Turkey TBL (102) ---
    "Konya BBSK": "Konyaspor",
    "CO Basket": "Cedi Osman Spor Kulubu",
    "Ankara Kolejliler": "TED Kolejliler",
    "Kipas Istiklal": "Kahramanmaras Belediye",
    "Fenerbahce 2": "Fenerbahce II",
    # --- China CBA (31) ---
    "Zhejiang Chouzhou": "Zhejiang Golden Bulls",
    # --- Czech NBL (32) ---
    "Slavia Prague": "Slavia Praha",
    # --- Europe Euroleague (120) ---
    "Partizan Mozzart Bet": "Partizan Belgrade",
    "Lyon-Villeurbanne": "LDLC ASVEL",
    # --- Slovakia Extraliga (87) ---
    "Levice": "Levickí Patrioti",
    "Spisski Rytieri": "Spišskí Rytieri",
    # --- Bulgaria NBL (113) ---
    "Lok. Plovdiv": "Lokomotiv Plovdiv",
    # --- Saturday April 11 Additions ---
    "Polonia Warszawa": "KKS Polonia Warszawa",
    "Spojnia Stargard": "PGE Spójnia Stargard",
    "KK Bosna": "Bosna Royal",
    "Igokea": "Igokea m:tel",
    "Basket Zaragoza": "Casademont Zaragoza",
    "Forca Lleida": "Hiopos Lleida",
    "Jena": "Science City Jena",
    "Wurzburg": "Würzburg Baskets",
    "Spirou Charleroi": "Spirou Basket",
    "BAL Weert": "PrismaWorx BAL",
    "Oostende": "Filou Oostende",
    "Mechelen": "Kangoeroes",
    "Belfius Mons": "Union Mons-Hainaut",
    "Zwolle": "Landstede Hammers",
    "Mladost Zemun": "Mladost MaxBet",
    "Sloga": "Sloga Kraljevo",
    "Vojvodina Novi Sad": "Vojvodina MTS",
    "Vrsac": "Vršac Meridianbet",
    "La Roche W": "Roche Vendée",
    "Landes W": "Basket Landes",
    "Jonava": "Jonavos CBet",
    "Reggiana": "UNAHOTELS Reggio Emilia",
    "Cremona": "Vanoli Cremona",
    "Kaposvari": "Kaposvari KK",
    "Atomeromu Paks": "Atomeromu SE",
    "Kecskemeti TE": "KTE Duna Aszfalt",
    "Kormend": "Egis Kormend",
    "Szedeak": "SZTE-Szedeák",
    "Srsni Pisek": "Sršni Písek",
    "Nymburk": "ERA Nymburk",
    "USK Prague": "USK Praha",
    "Slavia Prague ERA NBK": "Slavia Praha",
    "Plzen": "BK Lokomotiva Plzeň",
    "Grodno GrSU": "Grodno-GrGU",
    "Gomel": "GOCOR-Soj Gomel",
    "Borisfen 2": "Borisfen Mogilev Youth",
    "Rubon II": "Rubon Vitebsk II",
    "Obradoiro CAB": "Monbus Obradoiro",
    "Estela": "Grupo Alega Cantabria",
    "Artland": "Artland Dragons",
    "Tubingen": "Tigers Tübingen",
    "Paderborn": "Baskets Paderborn",
    "Crailsheim Merlins": "HAKRO Merlins Crailsheim",
    "Donji Vakuf - Promo": "Promo Donji Vakuf",
    "Mrkonjic Grad": "Mladost Mrkonjic Grad",
    "Sol Girones Bisbal": "Bisbal Basquet",
    "Huesca": "Levitec Huesca",
    "Gandia": "Basquet Gandia",
    "CBC Valladolid": "Real Valladolid",
    "St. Polten": "SKN St. Pölten Basketball",
    "BBC Nord": "Eisenstadt Dragonz",
    # --- Sunday April 12 & 13 Additions ---
    "Frankfurt": "Fraport Skyliners",
    "Heidelberg": "MLP Academics Heidelberg",
    "Legia": "Legia Warszawa",
    "Gornik Walbrzych": "Górnik Trans.eu Walbrzych",
    "Flammes Carolo W": "Charleville-Mézières",
    "ESB Villeneuve W": "Villeneuve d'Ascq",
    "Gargzdai": "Gargždai Basketball",
    "JL Bourg": "Bourg-en-Bresse",
    "Monaco": "AS Monaco",
    "Sassari": "Dinamo BDS Sassari",
    "Tortona": "Bertram Tortona",
    "Trento": "Dolomiti Energia Trentino",
    "Basket Napoli": "Napolibasket",
    "Treviso": "Nutribullet Treviso",
    "Bremerhaven": "Eisbären Bremerhaven",
    "Nurnberger": "Nurnberg Falcons BC",
    "Logrono": "Logro Basket",
    "Iraurgi SB": "Biele ISB",
    "Jaen": "Jaen CB",
    "Studentski Centar": "SC Derby",
    "Mega Basket": "Mega MIS",
    "Cluj-Napoca": "U-BT Cluj Napoca",
}

def classify_basketball_segment(country, league, home="", away=""):
    """
    Classifies a basketball game into its empirically validated statistical archetype.
    """
    c = (country or "").upper().strip()
    l = (league or "").upper().strip()
    h = (home or "").upper().strip()
    a = (away or "").upper().strip()

    # Women's leagues (quarantined/parked from Smart Edge until sample builds)
    is_women = (
        "WOMEN" in l or "(W)" in l or "WNBA" in l or " FEMENIN" in l or " FRAUEN" in l or " KOBIET" in l
        or h.endswith(" W") or a.endswith(" W") or h.endswith(" (W)") or a.endswith(" (W)")
    )
    if is_women:
        return "WOMEN", "Women's Basketball"

    # NBA G-League
    if "NBA G LEAGUE" in l or "G LEAGUE" in l or "G-LEAGUE" in l:
        return "NBA_GLEAGUE", "NBA G-League"

    # NBA Men
    if "NBA" in l:
        return "NBA_MEN", "NBA Men (48m)"

    # NCAA Men
    if "NCAA" in l or "COLLEGE" in l:
        return "NCAA_MEN", "NCAA Men (College)"

    # Asian Leagues (CBA, KBL, PBA, Taiwan)
    if c in ("CHINA", "SOUTH KOREA", "PHILIPPINES", "TAIWAN") or any(k in l for k in ("CBA", "KBL", "PBA")):
        return "ASIA", "Asian Leagues"

    # Core FIBA Men (40 min international basketball)
    return "FIBA_CORE", "FIBA Core (40m)"


def get_today_str(date_str=None):
    if date_str:
        return date_str
    return datetime.now(ET_TZ).strftime("%Y-%m-%d")


def load_json(path):
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _canonical_standings_key(lid) -> str:
    try:
        li = int(lid)
        if 11600 <= li <= 11699:
            return "116"
        if 42300 <= li <= 42399:
            return "423"
    except (TypeError, ValueError):
        pass
    return str(lid)


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        if "universal_predictions_" in os.path.basename(path):
            json.dump(data, f, separators=(",", ":"), ensure_ascii=False)
        else:
            json.dump(data, f, indent=2)


# ------------------------------------------------------------------
# MATCH CENTER HELPERS (Parity with Football)
# ------------------------------------------------------------------



# ------------------------------------------------------------------
# STEP 1: FETCH TODAY'S FIXTURES
# ------------------------------------------------------------------

def partition_ncaa_leagues(leagues_summary):
    """
    Ensures that any games under generic NCAA (league_id == 116 or 423) are partitioned
    into their specific individual conferences or Non-Conference, strictly keeping Men and Women separate.
    """
    if not any(l.get("league_id") in (116, 423) for l in leagues_summary):
        return leagues_summary

    from collections import defaultdict
    new_summary = []
    ncaa_by_conf = defaultdict(list)

    for entry in leagues_summary:
        lid = entry.get("league_id")
        if lid not in (116, 423):
            new_summary.append(entry)
            continue

        country = entry.get("country", "USA")
        season = entry.get("season")
        is_women = (lid == 423 or "women" in entry.get("league_name", "").lower())
        for g in entry.get("games", []):
            hid = g.get("home_id")
            hname = g.get("home")
            aid = g.get("away_id")
            aname = g.get("away")
            c_lid, c_lname, _ = resolve_ncaa_conference(hid, hname, aid, aname, is_women=is_women, upstream_lid=lid)
            ncaa_by_conf[(c_lid, c_lname, country, season)].append(g)

    for (c_lid, c_lname, country, season), games in sorted(ncaa_by_conf.items(), key=lambda x: (x[0][0], x[0][1])):
        new_summary.append({
            "league_id": c_lid,
            "league_name": c_lname,
            "country": country,
            "season": season,
            "game_count": len(games),
            "games": games
        })

    return new_summary


def _build_ncaa_league_entries(date_str, api_d1_games_by_lid=None):
    """
    Fetch today's NCAA D1 (116/423 -> conference partitions 116xx/423xx) and
    NCAA D2 (9116/9423) fixtures via ncaa-api. When `api_d1_games_by_lid` is
    provided ({116: [...], 423: [...]}), attaches `odds_game_id` to matched D1
    fixtures so live Pinnacle/Bet365 odds continue resolving cleanly.
    """
    from collections import defaultdict

    season = f"{int(date_str[:4]) - (1 if int(date_str[5:7]) < 7 else 0)}-{int(date_str[:4]) + (0 if int(date_str[5:7]) < 7 else 1)}"
    api_d1_games_by_lid = api_d1_games_by_lid or {}
    entries = []

    # 1. NCAA Division I (partitioned by official conferenceSeo -> 11600-11631 / 42300-42331)
    d1_by_conf = defaultdict(list)
    for div, parent_lid, base_name in [
        ("men", NCAA_D1_MEN_LID, "NCAA"),
        ("women", NCAA_D1_WOMEN_LID, "NCAA Women"),
    ]:
        games = fetch_ncaa_scoreboard(date_str, division=div, level="d1")
        if not games:
            continue
        is_women = (div == "women")
        api_pool = api_d1_games_by_lid.get(parent_lid, [])
        odds_matched = 0
        for g in games:
            c_lid, c_lname, _ = resolve_ncaa_conference(
                g["home_id"],
                g["home"],
                g["away_id"],
                g["away"],
                is_women=is_women,
                upstream_lid=parent_lid,
                home_conf_seo=g.get("home_conf_seo"),
                away_conf_seo=g.get("away_conf_seo"),
            )
            odds_gid = match_odds_game_id(g["home"], g["away"], api_pool) if api_pool else None
            if odds_gid is not None:
                odds_matched += 1
            d1_by_conf[(c_lid, c_lname)].append({
                "id": g["id"],
                "home": g["home"],
                "away": g["away"],
                "home_id": g["home_id"],
                "away_id": g["away_id"],
                "home_score": g["home_score"],
                "away_score": g["away_score"],
                "time": g["time"],
                "status": g["status"],
                "stage": g["stage"],
                **({"odds_game_id": odds_gid} if odds_gid is not None else {}),
            })
        print(
            f"  [NCAA D1] Added {len(games)} {base_name} fixtures via ncaa-api"
            + (f" ({odds_matched}/{len(games)} matched to API-Sports odds IDs)." if api_pool else ".")
        )

    for (c_lid, c_lname), conf_games in sorted(d1_by_conf.items(), key=lambda x: (x[0][0], x[0][1])):
        entries.append({
            "league_id": c_lid,
            "league_name": c_lname,
            "country": "USA",
            "season": season,
            "game_count": len(conf_games),
            "games": conf_games,
        })

    # 2. NCAA Division II (9116 / 9423)
    for div, lid, lname in [
        ("men", NCAA_D2_MEN_LID, "NCAA Division II"),
        ("women", NCAA_D2_WOMEN_LID, "NCAA Division II Women"),
    ]:
        games = fetch_ncaa_scoreboard(date_str, division=div, level="d2")
        if not games:
            continue
        formatted = [
            {
                "id": g["id"],
                "home": g["home"], "away": g["away"],
                "home_id": g["home_id"], "away_id": g["away_id"],
                "home_score": g["home_score"], "away_score": g["away_score"],
                "time": g["time"],
                "status": g["status"],
                "stage": g["stage"],
            }
            for g in games
        ]
        entries.append({
            "league_id": lid,
            "league_name": lname,
            "country": "USA",
            "season": season,
            "game_count": len(formatted),
            "games": formatted,
        })
        print(f"  [NCAA D2] Added {len(formatted)} {lname} fixtures (league {lid}).")

    return entries


def _is_d1_league_id(lid) -> bool:
    try:
        li = int(lid)
        return li in (116, 423) or (11600 <= li <= 11699) or (42300 <= li <= 42399)
    except (TypeError, ValueError):
        return False


def fetch_today_fixtures(date_str, refresh=False):
    """
    Returns all games for today from api-basketball.com + NCAA D1/D2 (ncaa-api).
    Uses cached file if available and refresh=False.
    """
    cache_path = f"data/api_basketball_today_{date_str}.json"

    if not refresh and os.path.exists(cache_path):
        print(f"  Using cached fixtures: {cache_path}")
        data = load_json(cache_path)
        cached = data.get("leagues_summary", [])
        if cached:
            has_d2 = any(l.get("league_id") in NCAA_D2_LEAGUE_IDS for l in cached)
            d1_games_in_cache = [
                g for l in cached if _is_d1_league_id(l.get("league_id")) for g in l.get("games", [])
            ]
            d1_needs_migration = (not d1_games_in_cache) or any(
                not str(g.get("id") or "").startswith("ncaa_d1_") for g in d1_games_in_cache
            )
            if (not has_d2) or d1_needs_migration:
                api_d1_games_by_lid = {NCAA_D1_MEN_LID: [], NCAA_D1_WOMEN_LID: []}
                for l in cached:
                    li = l.get("league_id")
                    if not _is_d1_league_id(li):
                        continue
                    parent = NCAA_D1_WOMEN_LID if (li == 423 or (42300 <= int(li) <= 42399)) else NCAA_D1_MEN_LID
                    for g in l.get("games", []):
                        api_gid = g.get("odds_game_id") if str(g.get("id") or "").startswith("ncaa_d1_") else g.get("id")
                        if api_gid is not None and str(api_gid).isdigit():
                            api_d1_games_by_lid[parent].append({
                                "id": int(api_gid),
                                "home": g.get("home", ""),
                                "away": g.get("away", ""),
                            })
                kept = [
                    l for l in cached
                    if not _is_d1_league_id(l.get("league_id")) and l.get("league_id") not in NCAA_D2_LEAGUE_IDS
                ]
                ncaa_entries = _build_ncaa_league_entries(date_str, api_d1_games_by_lid=api_d1_games_by_lid)
                cached = kept + ncaa_entries
                data["leagues_summary"] = cached
                data["total_games"] = sum(l.get("game_count", len(l.get("games", []))) for l in cached)
                save_json(cache_path, data)
            return partition_ncaa_leagues(cached)
        return []

    print(f"  Fetching fixtures for {date_str} from api-basketball.com...")
    try:
        r = requests.get(
            f"{BASE_URL}/games",
            headers=HEADERS,
            params={"date": date_str},
            timeout=15,
        )
        resp_json = r.json()
        all_games = resp_json.get("response", [])
        total = resp_json.get("results", 0)
        print(f"  Got {total} games.")
    except Exception as e:
        print(f"  ERROR fetching fixtures: {e}")
        return []

    # Fallback: if API returned 0 games but a valid cache already exists
    # (e.g. V1 fetched and cached earlier in the same pipeline run), use it.
    if total == 0 and os.path.exists(cache_path):
        print(f"  API returned 0 games — falling back to existing cache: {cache_path}")
        data = load_json(cache_path)
        cached = data.get("leagues_summary", [])
        if cached:
            return partition_ncaa_leagues(cached)

    from collections import defaultdict
    by_league = defaultdict(list)
    api_d1_games_by_lid = {NCAA_D1_MEN_LID: [], NCAA_D1_WOMEN_LID: []}
    for game in all_games:
        league = game.get("league", {})
        lid    = league.get("id")
        lname  = league.get("name", "Unknown")
        country = game.get("country", {}).get("name", "")
        season = league.get("season")
        home = game.get("teams", {}).get("home", {}).get("name", "?")
        away = game.get("teams", {}).get("away", {}).get("name", "?")
        hs = game.get("scores", {}).get("home", {}).get("total")
        as_ = game.get("scores", {}).get("away", {}).get("total")
        home_id = game.get("teams", {}).get("home", {}).get("id")
        away_id = game.get("teams", {}).get("away", {}).get("id")

        if lid in (116, 423):
            # Preserve API-Sports numeric game_id strictly for live sportsbook /odds lookup;
            # actual D1 fixtures, team names, conferences, and scores come from ncaa-api below.
            api_d1_games_by_lid[lid].append({
                "id": game.get("id"),
                "home": home,
                "away": away,
            })
            continue

        by_league[(lid, lname, country, season)].append({
            "id": game.get("id"),
            "home": home, "away": away,
            "home_id": home_id, "away_id": away_id,
            "home_score": hs, "away_score": as_,
            "time": game.get("date", "")[:16].replace("T", " "),
            "status": game.get("status", {}).get("long", "Scheduled"),
            "stage": game.get("stage") or game.get("week") or "",
        })

    leagues_summary = [
        {
            "league_id": lid, "league_name": lname,
            "country": country, "season": season,
            "game_count": len(games), "games": games,
        }
        for (lid, lname, country, season), games in
        sorted(by_league.items(), key=lambda x: x[0][1])
    ]

    ncaa_entries = _build_ncaa_league_entries(date_str, api_d1_games_by_lid=api_d1_games_by_lid)
    if ncaa_entries:
        leagues_summary.extend(ncaa_entries)

    total = sum(e.get("game_count", len(e.get("games", []))) for e in leagues_summary)
    out = {"date": date_str, "total_games": total, "leagues_summary": leagues_summary}
    save_json(cache_path, out)
    return leagues_summary


def get_yesterday_teams(date_str, refresh=False):
    """
    Returns a set of team names and IDs that played on the day before date_str.
    """
    try:
        target_date = datetime.strptime(date_str, "%Y-%m-%d")
        yesterday_date = target_date - timedelta(days=1)
        yesterday_str = yesterday_date.strftime("%Y-%m-%d")
        
        leagues_summary = fetch_today_fixtures(yesterday_str, refresh=False) # Always cache yesterday
        
        played_yesterday = set()
        if not leagues_summary:
            return played_yesterday
            
        for league in leagues_summary:
            for game in league.get("games", []):
                if game.get("home_id"): played_yesterday.add(game["home_id"])
                if game.get("away_id"): played_yesterday.add(game["away_id"])
                if game.get("home"): played_yesterday.add(game["home"])
                if game.get("away"): played_yesterday.add(game["away"])
                
        return played_yesterday
    except Exception as e:
        print(f"  Warning: Fatigue schedule fetch failed: {e}")
        return set()

# ------------------------------------------------------------------
# STEP 2: LOAD OR CALIBRATE CONFIG
# ------------------------------------------------------------------

def get_or_calibrate_config(league_id, league_name, auto_calibrate=True):
    """
    Load config for league_id. Auto-calibrate if missing.
    Returns (config_path, config_dict) or (None, None) if unavailable.
    """
    config_path = f"configs/leagues_v2/{league_id}.json"

    if os.path.exists(config_path):
        cfg = load_json(config_path)
        if cfg and cfg.get("name"):
            return config_path, cfg
        else:
            print(f"    WARNING: Legacy config {league_id}.json is missing 'name'. Deleting to force fresh auto-calibration.")
            try:
                os.remove(config_path)
            except Exception as e:
                print(f"      Failed to delete corrupted config: {e}")

    try:
        lid_int = int(league_id)
        if 11600 <= lid_int <= 11699:
            base_p = "configs/leagues_v2/116.json"
            if os.path.exists(base_p):
                cfg = load_json(base_p)
                cfg["name"] = league_name
                cfg["_league_id"] = league_id
                save_json(config_path, cfg)
                return config_path, cfg
        elif 42300 <= lid_int <= 42399:
            base_p = "configs/leagues_v2/423.json"
            if os.path.exists(base_p):
                cfg = load_json(base_p)
                cfg["name"] = league_name
                cfg["_league_id"] = league_id
                save_json(config_path, cfg)
                return config_path, cfg
    except Exception:
        pass

    if auto_calibrate:
        print(f"    No config found for league {league_id}.")
        print(f"    WARNING: LIVE API Calibration is permanently disabled. Please run calibrate_from_local.py to securely generate baselines.")

    return None, None


# ------------------------------------------------------------------
# STEP 3: LOAD OR FETCH TEAM STATS
# ------------------------------------------------------------------

def get_advanced_stats(league_id, season=None):
    """Load cached [ADVANCED] matrix if available.
    Returns (team_dict, derived_pivots) where derived_pivots is a dict with
    'pace_pivot' and 'eff_pivot' derived from actual box-score data, or None.
    """
    from fetch_universal_bball_stats import attach_prior_season_stats
    v1_candidates = [f"data/bball_stats_{league_id}_adv.json"]
    v2_candidates = []
    try:
        lid_int = int(league_id)
        if 11600 <= lid_int <= 11699:
            v2_candidates.extend(["data/bball_stats_116_adv_v2.json", f"data/bball_stats_{league_id}_adv_v2.json"])
            v1_candidates = ["data/bball_stats_116_adv.json"]
        elif 42300 <= lid_int <= 42399:
            v2_candidates.extend(["data/bball_stats_423_adv_v2.json", f"data/bball_stats_{league_id}_adv_v2.json"])
            v1_candidates = ["data/bball_stats_423_adv.json"]
    except Exception:
        pass
    v2_candidates.append(f"data/bball_stats_{league_id}_adv_v2.json")

    merged_teams = {}
    derived_pivots = None
    for candidates in (v2_candidates, v1_candidates):
        if merged_teams:
            break
        for matrix_path in candidates:
            if os.path.exists(matrix_path):
                data = load_json(matrix_path)
                if not data or data.get("note") == "Insufficient box-score coverage; using SRS fallback":
                    continue
                # Extract derived pivots from the ADV payload (set by generate_advanced_metrics_v2)
                if derived_pivots is None and data.get("derived_pace_pivot") is not None:
                    derived_pivots = {
                        "pace_pivot": data["derived_pace_pivot"],
                        "eff_pivot": data["derived_eff_pivot"],
                    }
                teams_list = data.get("teams", [])
                for t in teams_list:
                    if t.get("team_name") and t["team_name"] not in merged_teams:
                        merged_teams[t["team_name"]] = t
    if merged_teams:
        return attach_prior_season_stats(merged_teams, league_id, season), derived_pivots
    return None, None


def _load_teams_from_file(path):
    """Helper: load teams from a stats file, returning dict or {} on failure."""
    data = load_json(path)
    if not data:
        return {}
    # Both formats: {teams: [...]} list form and {team_name: {...}} dict form
    teams_raw = data.get("teams", data)
    if isinstance(teams_raw, list):
        return {t["team_name"]: t for t in teams_raw if t.get("team_name")}
    if isinstance(teams_raw, dict):
        return teams_raw
    return {}


def get_srs_stats(league_id, season, refresh=False):
    """Load cached [  SRS   ] matrix strictly from V2.
    Returns (team_dict, derived_pivots) so SRS crossmatch math stays centered
    around the matrix's own mean efficiency rather than drifted/clamped config pivots.
    """
    from fetch_universal_bball_stats import attach_prior_season_stats
    v1_srs = [f"data/bball_stats_{league_id}_srs.json"]
    v2_srs = []
    try:
        lid_int = int(league_id)
        if 11600 <= lid_int <= 11699:
            v2_srs.extend(["data/bball_stats_116_srs_v2.json", f"data/bball_stats_{league_id}_srs_v2.json"])
            v1_srs = ["data/bball_stats_116_srs.json"]
        elif 42300 <= lid_int <= 42399:
            v2_srs.extend(["data/bball_stats_423_srs_v2.json", f"data/bball_stats_{league_id}_srs_v2.json"])
            v1_srs = ["data/bball_stats_423_srs.json"]
    except Exception:
        pass
    v2_srs.append(f"data/bball_stats_{league_id}_srs_v2.json")

    merged_teams = {}
    derived_pivots = None
    for srs_candidates in (v2_srs, v1_srs):
        if merged_teams:
            break
        for matrix_path in srs_candidates:
            if os.path.exists(matrix_path):
                data = load_json(matrix_path)
                if not data:
                    continue
                if derived_pivots is None and data.get("derived_eff_pivot") is not None:
                    derived_pivots = {
                        "pace_pivot": data.get("derived_pace_pivot"),
                        "eff_pivot": data["derived_eff_pivot"],
                    }
                teams = _load_teams_from_file(matrix_path)
                if teams:
                    for k, v in teams.items():
                        if k not in merged_teams:
                            merged_teams[k] = v
    if merged_teams:
        if derived_pivots is None:
            eff_vals = [
                0.5 * (t["adj_off"] + t["adj_def"])
                for t in merged_teams.values()
                if isinstance(t, dict) and t.get("adj_off") is not None and t.get("adj_def") is not None
            ]
            if eff_vals:
                derived_pivots = {"pace_pivot": None, "eff_pivot": round(sum(eff_vals) / len(eff_vals), 1)}
        return attach_prior_season_stats(merged_teams, league_id, season), derived_pivots
    return {}, None


# ------------------------------------------------------------------
# STEP 4: FUZZY TEAM MATCHING
# ------------------------------------------------------------------

MASCOT_AND_GENERIC_WORDS = {
    "basket", "basketball", "club", "team", "women", "baskets", "aviv", "milan", "bologna",
    # College & Sports Mascots
    "hawks", "redhawks", "skyhawks", "seahawks", "river", "wildcats", "tigers", "bulldogs",
    "bears", "golden", "black", "eagles", "panthers", "rams", "spartans", "knights", "lions",
    "cougars", "huskies", "cardinals", "cowboys", "pirates", "rebels", "bobcats", "flames",
    "mountaineers", "warriors", "braves", "titans", "colonials", "terriers", "raiders",
    "jaguars", "lakers", "bulls", "falcons", "flyers", "wolves", "mustangs", "patriots",
    "bison", "bisons", "flashes", "peacocks", "monarchs", "jaspers", "pioneers", "broncs",
    "aggies", "mocs", "hoyas", "anteaters", "tarpons", "catamounts", "vaqueros", "paladins",
    "grizzlies", "bearcats", "danes", "great", "spiders", "red", "sharks",
    # Geographic & Institution Types
    "state", "tech", "college", "university", "north", "south", "east", "west", "central",
    "southern", "northern", "eastern", "western", "northeastern", "northwestern", "southeastern", "southwestern",
    "city", "saint", "point", "mount", "valley", "green", "fort", "polytechnic", "institute",
    "united", "stars", "storm", "kings", "royals", "univ"
}

def resolve_split_season_games(team_stats, stats_dict):
    """
    If a matched team profile has current_season_games == 0, search stats_dict
    for a split alternate sponsor entry of the same club that recorded current-season games,
    and borrow the active game count so the UI never displays 0 games.
    """
    if not team_stats or not stats_dict:
        return team_stats
    if team_stats.get("current_season_games", 0) > 0:
        return team_stats
    
    import re, difflib
    t_name = team_stats.get("team_name", "")
    clean_t = re.sub(r'[^a-zA-Z0-9\s]', ' ', t_name).lower()
    core_t = " ".join([w for w in clean_t.split() if w not in MASCOT_AND_GENERIC_WORDS])
    if not core_t:
        return team_stats
        
    for k, v in stats_dict.items():
        if v.get("current_season_games", 0) > 0:
            clean_k = re.sub(r'[^a-zA-Z0-9\s]', ' ', k).lower()
            core_k = " ".join([w for w in clean_k.split() if w not in MASCOT_AND_GENERIC_WORDS])
            if not core_k:
                continue
            
            # Exact match of core institution name
            if core_t == core_k:
                team_stats = dict(team_stats)
                team_stats["current_season_games"] = v["current_season_games"]
                break
                
            # Or high similarity between core institution names (>= 0.85)
            ratio = difflib.SequenceMatcher(None, core_t, core_k).ratio()
            if (core_t in core_k or core_k in core_t) and ratio >= 0.85:
                team_stats = dict(team_stats)
                team_stats["current_season_games"] = v["current_season_games"]
                break
                
    return team_stats

def find_team(name, stats_dict):
    """
    Case-insensitive + partial fuzzy match of team name against stats dict keys.
    Returns (matched_key, stats) or (None, None).
    """
    if not name or not stats_dict:
        return None, None

    original_name = name
    if original_name in stats_dict and stats_dict[original_name].get("current_season_games", 0) > 0:
        stats = resolve_split_season_games(stats_dict[original_name], stats_dict)
        return original_name, stats

    name = TEAM_NAME_OVERRIDES.get(name, name)

    # First try with the override name
    best_key, stats = _fuzzy_match(name, stats_dict)
    if best_key:
        stats = resolve_split_season_games(stats, stats_dict)
        return best_key, stats

    # Fallback to the original name if the override broke the match
    if name != original_name:
        best_key, stats = _fuzzy_match(original_name, stats_dict)
        if best_key:
            stats = resolve_split_season_games(stats, stats_dict)
            return best_key, stats
        
    return None, None

def _fuzzy_match(name, stats_dict):
    import unicodedata
    import re
    def _strip_accents(s):
        return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c)).lower().strip()

    name_lower = name.lower().strip()
    name_clean = _strip_accents(name)

    # Exact match
    if name in stats_dict:
        return name, stats_dict[name]

    # Case-insensitive
    for k in stats_dict:
        if k.lower() == name_lower:
            return k, stats_dict[k]

    # Critical differentiating keywords across college & international basketball
    diff_words = {
        'state', 'tech', 'am', 'a&m', 'city', 'college', 'university', 'univ',
        'north', 'south', 'east', 'west',
        'northern', 'southern', 'eastern', 'western',
        'central', 'centre', 'middle', 'midwestern',
        'northeastern', 'northwestern', 'southeastern', 'southwestern',
        'northwest', 'northeast', 'southwest', 'southeast',
        'institute', 'poly', 'polytechnic', 'academy', 'international', 'national',
        'valley', 'coast', 'coastal', 'gulf', 'pacific', 'atlantic',
        'lake', 'island', 'mount', 'mt', 'fort', 'ft',
        'corpus', 'christi', 'cc', 'md', 'fl', 'il', 'oh', 'pa', 'ny', 'ca', 'tx',
        'christian', 'baptist', 'methodist', 'catholic', 'lutheran', 'presbyterian', 'wesleyan',
        'w', 'women', 'mens', 'men', 'u20', 'u19', 'u18'
    }

    def _extract_words(s):
        s_sub = re.sub(r'[\-\/\(\)\.,]', ' ', s.lower()).strip()
        raw_tokens = s_sub.split()
        tokens = []
        for i, tok in enumerate(raw_tokens):
            if tok == 'st':
                # Distinguish trailing 'St' (State) vs leading 'St' (Saint)
                if i > 0:
                    tokens.append('state')
                else:
                    tokens.append('saint')
            else:
                tokens.append(tok)
        words = set(tokens)
        if 'a&m' in words or 'am' in words:
            words.add('am')
            words.add('a&m')
        return words

    n_words = _extract_words(name_clean)

    # Word boundary prefix match: stats key starts with name + space (e.g. 'Duke' -> 'Duke Blue Devils')
    # Guarded against collapsing distinct schools (e.g. Michigan -> Michigan State, Kansas -> Kansas State)
    prefix_candidates = []
    for k in stats_dict:
        k_clean = _strip_accents(k)
        if k_clean.startswith(name_clean + ' '):
            k_words = _extract_words(k_clean)
            if not any(dw in k_words and dw not in n_words for dw in diff_words) and not any(dw in n_words and dw not in k_words for dw in diff_words):
                prefix_candidates.append(k)

    if prefix_candidates:
        prefix_candidates.sort(key=len)
        return prefix_candidates[0], stats_dict[prefix_candidates[0]]

    # Word boundary suffix match (e.g. 'SC Vasco da Gama' stats key matching 'Vasco da Gama' query)
    rev_candidates = []
    for k in stats_dict:
        k_clean = _strip_accents(k)
        if name_clean.startswith(k_clean + ' '):
            k_words = _extract_words(k_clean)
            if not any(dw in n_words and dw not in k_words for dw in diff_words) and not any(dw in k_words and dw not in n_words for dw in diff_words):
                rev_candidates.append(k)

    if rev_candidates:
        rev_candidates.sort(key=len, reverse=True)
        return rev_candidates[0], stats_dict[rev_candidates[0]]

    # Accent-stripped partial match (whole-word boundary check to prevent 'Kansas' matching 'Arkansas')
    for k in stats_dict:
        k_clean = _strip_accents(k)
        is_word_match = bool(re.search(r'\b' + re.escape(name_clean) + r'\b', k_clean)) or bool(re.search(r'\b' + re.escape(k_clean) + r'\b', name_clean))
        if is_word_match:
            k_words = _extract_words(k_clean)
            if not any(dw in k_words and dw not in n_words for dw in diff_words) and not any(dw in n_words and dw not in k_words for dw in diff_words):
                return k, stats_dict[k]

    # High character overlap via difflib (Guarded against school collisions & differentiating words)
    import difflib
    best_key, best_score = None, 0.0
    for k in stats_dict:
        k_clean = _strip_accents(k)
        k_words = _extract_words(k_clean)
        if any(dw in k_words and dw not in n_words for dw in diff_words) or any(dw in n_words and dw not in k_words for dw in diff_words):
            continue
        similarity = difflib.SequenceMatcher(None, name_clean, k_clean).ratio()
        if similarity > best_score:
            best_key, best_score = k, similarity
            
    if best_score >= 0.92:
        return best_key, stats_dict[best_key]

    return None, None
    
def global_find_team(name):
    """
    Last resort fallback: Search ALL available bball_stats_*.json files for this team.
    Useful for teams that play in multiple leagues (e.g. Cedevita Olimpija in Slovenia vs ABA).
    """
    search_pattern = "data/bball_stats_*_adv_v2.json"
    files = glob.glob(search_pattern)
    
    # Try exact overrides first
    canonical_name = TEAM_NAME_OVERRIDES.get(name, name)
    
    for fpath in files:
        # Exclude NCAA matrices (116 and 423) from global search so European/domestic clubs never match NCAA college profiles!
        base_name = os.path.basename(fpath)
        if "_116_" in base_name or "_423_" in base_name:
            continue
        try:
            with open(fpath, encoding="utf-8") as f:
                data = json.load(f)
                teams = {t["team_name"]: t for t in data.get("teams", [])}
                
                # Try exact canonical
                if canonical_name in teams:
                    return teams[canonical_name], fpath
                
                # Try fuzzy in this file
                best_k, best_s = find_team(name, teams)
                if best_k:
                    return best_s, fpath
        except: continue
        
    return None, None


# ------------------------------------------------------------------
# STEP 5: PREDICT ONE GAME
# ------------------------------------------------------------------

def calculate_win_prob(spread, std_dev=12.0):
    """Convert a point spread to a win probability using a normal distribution."""
    # probability = norm.cdf(spread / std_dev)
    # Using a simple approximation if scipy is not available, but norm.cdf is better
    return norm.cdf(spread / std_dev)

def predict_game(away_name, home_name, away_id, home_id, team_stats, config, config_path, mode, trace, yesterday_teams=None, ghost_injuries=None, fallback_stats=None, market_total=None, derived_pivots=None):
    """
    Run the UniversalBasketballEngine for a single matchup.
    Returns engine result dict or None if teams not found.
    """
    from core.basketball_engine_v2 import UniversalBasketballEngineV2

    away_key, sA = find_team(away_name, team_stats)
    home_key, sH = find_team(home_name, team_stats)

    # Detect NCAA league to strictly isolate college basketball from international/club matrixes
    cfg = config or {}
    cfg_lid = cfg.get("league_id") or cfg.get("_league_id")
    if not cfg_lid and config_path:
        base = os.path.basename(config_path).split(".")[0]
        try:
            cfg_lid = int(base)
        except Exception:
            pass
    is_ncaa = is_ncaa_league(cfg_lid) if cfg_lid else False
    if not is_ncaa and config_path and ("ncaa" in config_path.lower() or "116" in config_path or "423" in config_path):
        is_ncaa = True

    # In-league SRS fallback if team is missing from stats_adv (e.g. newly promoted team without box scores)
    if not sA and fallback_stats:
        _, sA = find_team(away_name, fallback_stats)
        if sA:
            sA = dict(sA)
            sA["source"] = "SRS"
    if not sH and fallback_stats:
        _, sH = find_team(home_name, fallback_stats)
        if sH:
            sH = dict(sH)
            sH["source"] = "SRS"

    # GLOBAL FALLBACK (Strictly disabled for NCAA so college teams never borrow foreign club stats)
    if not is_ncaa:
        if not sA:
            sA, src = global_find_team(away_name)
            if sA:
                sA = dict(sA)
                sA["source"] = f"GLOBAL ({os.path.basename(src)})"
        if not sH:
            sH, src = global_find_team(home_name)
            if sH:
                sH = dict(sH)
                sH["source"] = f"GLOBAL ({os.path.basename(src)})"

    if not sA or not sH:
        missing = []
        if not sA: missing.append(away_name)
        if not sH: missing.append(home_name)
        return None, f"Team stats not found: {', '.join(missing)}"

    # Build game_data in the format the engine expects
    # If derived pivots are available (from ADV model's box-score analysis), use them
    # instead of config values. This ensures the crossmatch formula uses the same
    # eff_pivot that the ADV model centered its ratings around.
    config_pace = cfg.get("pace_pivot", 76)
    eff_pivot = cfg.get("eff_pivot", 108.0)
    if derived_pivots:
        if derived_pivots.get("pace_pivot") is not None:
            config_pace = derived_pivots["pace_pivot"]
        if derived_pivots.get("eff_pivot") is not None:
            eff_pivot = derived_pivots["eff_pivot"]

    MIN_GAMES_TRUST = 8
    a_tot_gp = sA.get("games_played", sA.get("games", 0))
    h_tot_gp = sH.get("games_played", sH.get("games", 0))

    a_curr_gp = sA.get("current_season_games") if sA.get("current_season_games") is not None else a_tot_gp
    h_curr_gp = sH.get("current_season_games") if sH.get("current_season_games") is not None else h_tot_gp

    prev_a = sA.get("previous_season")
    prev_h = sH.get("previous_season")
    a_prev_gp = prev_a.get("games_played", prev_a.get("games", 0)) if prev_a else max(0, a_tot_gp - a_curr_gp)
    h_prev_gp = prev_h.get("games_played", prev_h.get("games", 0)) if prev_h else max(0, h_tot_gp - h_curr_gp)

    a_gp = a_curr_gp
    h_gp = h_curr_gp

    # Cross-league baseline fallback for international cups/tournaments (strictly non-NCAA)
    if not is_ncaa and a_curr_gp < 2 and not (prev_a and (a_prev_gp >= 3 or prev_a.get("srs_rating") is not None)):
        g_team, g_src = global_find_team(away_name)
        if g_team and g_team.get("games_played", g_team.get("games", 0)) >= 3:
            sA = dict(sA)
            sA["previous_season"] = g_team
            prev_a = g_team
            a_prev_gp = g_team.get("games_played", g_team.get("games", 0))

    if not is_ncaa and h_curr_gp < 2 and not (prev_h and (h_prev_gp >= 3 or prev_h.get("srs_rating") is not None)):
        g_team, g_src = global_find_team(home_name)
        if g_team and g_team.get("games_played", g_team.get("games", 0)) >= 3:
            sH = dict(sH)
            sH["previous_season"] = g_team
            prev_h = g_team
            h_prev_gp = g_team.get("games_played", g_team.get("games", 0))

    # STRICT GUARD:
    # NCAA: Require 2+ current games OR valid prior season baseline (>= 8 games)
    # Non-NCAA / International tournaments: Require 2+ current games OR prior baseline (>= 3 games) OR total games >= 2
    min_prior = 8 if is_ncaa else 3
    a_has_baseline = (a_curr_gp >= 2) or (a_prev_gp >= min_prior) or (not is_ncaa and a_tot_gp >= 2)
    h_has_baseline = (h_curr_gp >= 2) or (h_prev_gp >= min_prior) or (not is_ncaa and h_tot_gp >= 2)

    if not a_has_baseline or not h_has_baseline:
        return None, f"Insufficient games played & no prior season baseline. {away_name} (curr={a_curr_gp}, prev={a_prev_gp}), {home_name} (curr={h_curr_gp}, prev={h_prev_gp}). Skipping."

    # Dynamic Bayesian & Prior-Season Smoothing
    def smooth_team_ratings(team_s, eff_pivot, config_pace, name):
        tot_gp = team_s.get("games_played", team_s.get("games", 0))
        gp = team_s.get("current_season_games") if team_s.get("current_season_games") is not None else tot_gp
        prev_s = team_s.get("previous_season")
        prev_gp = prev_s.get("games_played", prev_s.get("games", 0)) if prev_s else max(0, tot_gp - gp)
        
        if prev_s and prev_gp >= min_prior and gp < MIN_GAMES_TRUST:
            # Shift smoothly from prior to current over MIN_GAMES_TRUST (8) games
            w_curr = max(0.0, min(1.0, gp / float(MIN_GAMES_TRUST)))
            w_prev = 1.0 - w_curr
            
            raw_off = team_s.get("adj_off", eff_pivot)
            raw_def = team_s.get("adj_def", eff_pivot)
            raw_t   = team_s.get("adj_t", config_pace)
            
            prev_off = prev_s.get("adj_off", eff_pivot)
            prev_def = prev_s.get("adj_def", eff_pivot)
            prev_t   = prev_s.get("adj_t", config_pace)
            
            team_s["adj_off"] = round((raw_off * w_curr) + (prev_off * w_prev), 1)
            team_s["adj_def"] = round((raw_def * w_curr) + (prev_def * w_prev), 1)
            team_s["adj_t"]   = round((raw_t   * w_curr) + (prev_t   * w_prev), 1)
            team_s["prior_blended"] = True
            print(f"    ⭐ PRIOR BLEND: {name} (curr {gp}g, prior {prev_gp}g) -> Off={team_s['adj_off']}, Def={team_s['adj_def']}, Pace={team_s['adj_t']}")
        elif gp < MIN_GAMES_TRUST:
            # Fallback to standard Bayesian blend toward generic league default
            weight_team = max(0.0, min(1.0, gp / float(MIN_GAMES_TRUST)))
            weight_league = 1.0 - weight_team
            team_s["adj_off"] = round((team_s.get("adj_off", eff_pivot) * weight_team) + (eff_pivot * weight_league), 1)
            team_s["adj_def"] = round((team_s.get("adj_def", eff_pivot) * weight_team) + (eff_pivot * weight_league), 1)
            team_s["adj_t"]   = round((team_s.get("adj_t", config_pace) * weight_team) + (config_pace * weight_league), 1)
            print(f"    ⚠ SMALL SAMPLE: {name} ({gp} games) — Bayesian blending toward league average ({eff_pivot:.1f})")

        # Early-season safety clamp: for small samples (gp < 5), prevent runaway outliers from distorting projections
        if gp < 5:
            MAX_EARLY_DELTA = 16.0
            team_s["adj_off"] = round(max(eff_pivot - MAX_EARLY_DELTA, min(eff_pivot + MAX_EARLY_DELTA, team_s.get("adj_off", eff_pivot))), 1)
            team_s["adj_def"] = round(max(eff_pivot - MAX_EARLY_DELTA, min(eff_pivot + MAX_EARLY_DELTA, team_s.get("adj_def", eff_pivot))), 1)

    if a_gp < MIN_GAMES_TRUST:
        smooth_team_ratings(sA, eff_pivot, config_pace, away_name)

    if h_gp < MIN_GAMES_TRUST:
        smooth_team_ratings(sH, eff_pivot, config_pace, home_name)

    raw_pace = (sA.get("adj_t", config_pace) + sH.get("adj_t", config_pace)) / 2

    # SANITY CHECK: override adj_t if it deviates wildly from config pace_pivot
    if abs(raw_pace - config_pace) > 20:
        print(f"    ⚠ PACE OVERRIDE: adj_t ({raw_pace:.1f}) deviates from pace_pivot ({config_pace}). Using config value.")
        raw_pace = config_pace

    # FIX 2: KenPom-style crossmatch efficiency for ALL leagues
    # Use eff_pivot (which may be derived from box data for ADV, or from config for SRS)
    lg_avg_eff = eff_pivot
    a_off = sA.get("adj_off", lg_avg_eff)
    a_def = sA.get("adj_def", lg_avg_eff)
    h_off = sH.get("adj_off", lg_avg_eff)
    h_def = sH.get("adj_def", lg_avg_eff)

    # S.O.S. (Strength of Schedule) Residual Modifier (Proposal B)
    # Corrects for early/mid-season schedule bias when a team has played fewer than 16 games.
    # Teams facing tough opposition get a corrective credit, while teams padding stats get normalized.
    # NOTE: Intentionally disabled for NCAA (league_id 116/423 and conferences 11600-11699).
    # NCAA teams already have dedicated Bayesian prior-blending and conference partitioning;
    # the raw SRS margin scale (~±30 pts) is not comparable to international per-possession efficiency.
    a_gp = sA.get("current_season_games") or sA.get("games_played", 0)
    h_gp = sH.get("current_season_games") or sH.get("games_played", 0)

    sos_def_a = sA.get("sos_opp_def")
    sos_def_h = sH.get("sos_opp_def")
    sos_off_a = sA.get("sos_opp_off")
    sos_off_h = sH.get("sos_opp_off")

    a_sos_off_adj = 0.0
    h_sos_off_adj = 0.0
    a_sos_def_adj = 0.0
    h_sos_def_adj = 0.0

    if not is_ncaa and a_gp < 16:
        damp_a = max(0.0, (16 - a_gp) / 16.0) * 0.25
        if sos_def_a is not None:
            a_sos_off_adj = max(-2.5, min(2.5, (lg_avg_eff - sos_def_a) * damp_a))
        if sos_off_a is not None:
            a_sos_def_adj = max(-2.5, min(2.5, (sos_off_a - lg_avg_eff) * damp_a))
        elif sA.get("sos") is not None:
            a_sos_off_adj = max(-2.0, min(2.0, sA["sos"] * damp_a * 0.4))
            a_sos_def_adj = -a_sos_off_adj

    if not is_ncaa and h_gp < 16:
        damp_h = max(0.0, (16 - h_gp) / 16.0) * 0.25
        if sos_def_h is not None:
            h_sos_off_adj = max(-2.5, min(2.5, (lg_avg_eff - sos_def_h) * damp_h))
        if sos_off_h is not None:
            h_sos_def_adj = max(-2.5, min(2.5, (sos_off_h - lg_avg_eff) * damp_h))
        elif sH.get("sos") is not None:
            h_sos_off_adj = max(-2.0, min(2.0, sH["sos"] * damp_h * 0.4))
            h_sos_def_adj = -h_sos_off_adj

    eff_a_off = a_off + a_sos_off_adj
    eff_a_def = a_def - a_sos_def_adj
    eff_h_off = h_off + h_sos_off_adj
    eff_h_def = h_def - h_sos_def_adj

    # v4.2 Fix: Additive Model (eliminates exponential overshoot)
    a_off_delta = eff_a_off - lg_avg_eff
    h_def_delta = eff_h_def - lg_avg_eff
    h_off_delta = eff_h_off - lg_avg_eff
    a_def_delta = eff_a_def - lg_avg_eff

    exp_a_eff = lg_avg_eff + a_off_delta + h_def_delta
    exp_h_eff = lg_avg_eff + h_off_delta + a_def_delta
    crossmatch_eff = (exp_a_eff + exp_h_eff) / 2

    # FIX 4 (REVISED): Multiplicative KenPom spread perfectly constrained by Game Pace & Home Court Advantage
    raw_spread_eff = exp_h_eff - exp_a_eff
    hca_spread = cfg.get("hca_spread_bump", 2.5) 
    spread_est = (raw_spread_eff * (raw_pace / 100)) + hca_spread

    is_b2b_home = False
    is_b2b_away = False
    if yesterday_teams is not None:
        is_b2b_home = (home_id in yesterday_teams) or (home_name in yesterday_teams)
        is_b2b_away = (away_id in yesterday_teams) or (away_name in yesterday_teams)

    game_data = {
        "team":       away_name,
        "opponent":   home_name,
        "statsA":     sA,
        "statsH":     sH,
        "pace_adjustment":      raw_pace,
        "efficiency_adjustment": crossmatch_eff,
        "projected_spread": abs(spread_est),
        "market_total": market_total,
        "is_neutral": False,
        "is_b2b_home": is_b2b_home,
        "is_b2b_away": is_b2b_away,
    }

    try:
        engine = UniversalBasketballEngineV2(config_path, mode=mode)
        engine.trace_enabled = trace
        
        # Merge ghost injuries
        game_injuries = []
        if ghost_injuries:
            game_injuries.extend(ghost_injuries.get(away_name, []))
            game_injuries.extend(ghost_injuries.get(home_name, []))
            
        result = engine.calculate_total(game_data, injury_notes=game_injuries)
        # FIX 4: Spread uses both offense and defense
        spr = spread_est  # Already computed above with crossmatch formula
        model_total = result.get("final_model_total", 0.0)

        # HARD CEILING: Cap non-NBA model totals at 250 as a safety net
        if model_total > 250 and cfg.get("name") != "NBA":
            print(f"    ⚠ CEILING CAP: Inflated projection {model_total:.1f} -> 250.0")
            model_total = 250.0
            result["final_model_total"] = model_total
        
        xpts_h = (model_total / 2) + (spr / 2)
        xpts_a = (model_total / 2) - (spr / 2)
        result["xpts_h"] = round(xpts_h, 1)
        result["xpts_a"] = round(xpts_a, 1)

        # FIX 8: Configurable win probability std_dev
        win_std = cfg.get("win_prob_std_dev", 12.0)
        p_home = calculate_win_prob(spr, std_dev=win_std)
        p_away = 1.0 - p_home
        
        result["probs_1x2"] = {
            "home": round(p_home * 100, 1),
            "away": round(p_away * 100, 1)
        }
        result["predicted_result"] = "HOME" if spr > 0 else "AWAY"
        
        return result, None
    except Exception as e:
        return None, str(e)


# ------------------------------------------------------------------
# MAIN
# ------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Universal Daily Basketball Predictions")
    parser.add_argument("--date",       help="Date YYYY-MM-DD (default: today)")
    parser.add_argument("--league_id",  type=int, help="Only run one league")
    parser.add_argument("--mode",       choices=["safe", "full"], default="safe")
    parser.add_argument("--min_games",  type=int, default=1,
                        help="Skip leagues with fewer than this many games today")
    parser.add_argument("--refresh",    action="store_true", help="Re-fetch fixtures from API")
    parser.add_argument("--trace",      action="store_true", help="Show engine math trace")
    parser.add_argument("--no_calibrate", action="store_true",
                        help="Skip auto-calibration (use existing configs only)")
    parser.add_argument("--match_center", action="store_true", default=True,
                        help="Enrich with H2H, Standings, etc (costly API calls)")
    parser.add_argument("--no_match_center", action="store_false", dest="match_center",
                        help="Disable Match Center enrichment to save API credits")
    parser.add_argument("--validate",   action="store_true",
                        help="Print top 5 highest/lowest totals as sanity check")
    args = parser.parse_args()

    date_str = get_today_str(args.date)

    print("\n" + "=" * 70)
    print(f"  UNIVERSAL BASKETBALL PREDICTIONS | {date_str} | {args.mode.upper()}")
    print("=" * 70)

    # Step 1: get fixtures
    leagues = fetch_today_fixtures(date_str, refresh=args.refresh)
    if not leagues:
        print("  No fixtures found. Check API key or try --refresh.")
        return

    # Step 1.5: get yesterday's teams for Back-to-Back fatigue check
    yesterday_fatigued_teams = get_yesterday_teams(date_str, refresh=False)

    # Step 1.6: load Star Dependency Index (SDI)
    sdi_index = load_sdi_index()

    # Filter — always exclude dedicated-model leagues
    leagues = [
        l for l in leagues
        if l["league_id"] not in EXCLUDED_LEAGUE_IDS
    ]
    if args.league_id:
        if args.league_id == 116:
            leagues = [l for l in leagues if l["league_id"] == 116 or (11600 <= l["league_id"] <= 11699)]
        elif args.league_id == 423:
            leagues = [l for l in leagues if l["league_id"] == 423 or (42300 <= l["league_id"] <= 42399)]
        else:
            leagues = [l for l in leagues if l["league_id"] == args.league_id]
    if args.min_games > 1:
        leagues = [l for l in leagues if l["game_count"] >= args.min_games]

    print(f"  Running predictions for {len(leagues)} league(s)...\n")
    total_games_today = sum(l.get("game_count", 0) for l in leagues)

    all_predictions = []
    standings_by_league = {}
    total_predicted = 0
    total_skipped   = 0
    skipped_issues  = []
    
    # Load Global M.B.E.T Array
    mbet_matrix = load_json("configs/league_edge_thresholds.json") or {}
    odds_cache = {}

    today_str = datetime.now(ET_TZ).strftime("%Y-%m-%d")
    is_historical_date = (date_str < today_str)

    # Pre-load existing predictions for the target date to ensure absolute immutability of
    # already-completed, in-play, or graded games (protects against mid-day runs overwriting historical records).
    out_path = f"data/basketball/universal_predictions_{date_str}_v2.json"
    existing_preds_by_key = {}
    existing_preds_by_gid = {}
    if os.path.exists(out_path):
        try:
            existing_data = load_json(out_path) or {}
            for p in existing_data.get("predictions", []):
                h = (p.get("home_team") or "").strip().lower()
                a = (p.get("away_team") or "").strip().lower()
                if h and a:
                    existing_preds_by_key[(h, a)] = p
                gid = p.get("game_id")
                if gid:
                    existing_preds_by_gid[gid] = p
            if existing_preds_by_key:
                print(f"  Loaded {len(existing_preds_by_key)} existing prediction(s) from {out_path} for immutability protection.")
        except Exception as e:
            print(f"  Warning reading existing predictions: {e}")

    FINISHED_STATUSES = {
        "Game Finished", "Final", "AOT", "FT", "After Over Time",
        "Finished", "AWD", "Game Awarded", "Cancelled", "Game Cancelled",
        "Game Abandoned", "Game Postponed", "Postponed", "PST",
        "Interrupted", "Suspended",
    }
    IN_PLAY_STATUSES = {
        "In Play", "LIVE", "Live", "In Progress",
        "1st Half", "2nd Half", "1H", "2H",
        "Half Time", "Halftime", "HT", "Break Time", "Over Time", "OT",
        "Quarter 1", "Quarter 2", "Quarter 3", "Quarter 4",
        "1st Quarter", "2nd Quarter", "3rd Quarter", "4th Quarter",
        "Q1", "Q2", "Q3", "Q4"
    }
    NON_UPCOMING_STATUSES = FINISHED_STATUSES | IN_PLAY_STATUSES
    
    # Load Leaderboard for Confidence Scoring snapshot
    print(f"  Loading leaderboard for runtime confidence scoring...")
    lb_index = load_leaderboard()

    league_rankings = {}
    for _lb_path in ("data/basketball/league_leaderboard_v2.json", "data/basketball/league_leaderboard.json"):
        if os.path.exists(_lb_path):
            try:
                with open(_lb_path, "r", encoding="utf-8") as _lf:
                    for _le in json.load(_lf).get("leaderboard", []):
                        _le_lid = _le.get("league_id")
                        if _le_lid is not None and _le_lid not in league_rankings:
                            league_rankings[_le_lid] = _le
                break
            except Exception:
                pass

    def _league_rank_fields(entry):
        if not entry:
            return {
                "league_tier": "UNPROVEN",
                "league_edge_score": None,
                "league_ou_record": None,
                "league_ou_win_rate": None,
                "league_mae_edge": None,
            }
        rw, rl = entry.get("recent_ou_w") or 0, entry.get("recent_ou_l") or 0
        use_recent = (rw + rl) >= 5
        w, l = (rw, rl) if use_recent else (entry.get("ou_w") or 0, entry.get("ou_l") or 0)
        return {
            "league_tier": entry.get("league_tier", "UNPROVEN"),
            "league_edge_score": entry.get("shrunk_edge_score"),
            "league_ou_record": f"{w}-{l}" if (w + l) > 0 else None,
            "league_ou_win_rate": entry.get("recent_ou_win_rate") if use_recent else entry.get("ou_win_rate"),
            "league_mae_edge": entry.get("mae_edge_vs_market"),
        }

    for league_entry in leagues:
        lid      = league_entry["league_id"]
        lname    = league_entry["league_name"]
        country  = league_entry.get("country", "")
        season   = league_entry.get("season")
        games    = league_entry.get("games", [])

        # Categorize games: upcoming vs already completed / in-play
        upcoming = []
        skipped_preserved = []

        for g in games:
            g_status = g.get("status", "")
            h_norm = (g.get("home") or "").strip().lower()
            a_norm = (g.get("away") or "").strip().lower()
            gid = g.get("id")

            existing_p = existing_preds_by_gid.get(gid) or existing_preds_by_key.get((h_norm, a_norm))

            # Rule 1: If game was already graded or marked finished in existing file, PRESERVE IT AS-IS!
            if existing_p and (
                existing_p.get("actual_result") is not None
                or existing_p.get("actual_home_score") is not None
                or existing_p.get("status") in FINISHED_STATUSES
            ):
                skipped_preserved.append(existing_p)
                continue

            # Rule 2: If game is finished or live in-progress:
            if g_status in NON_UPCOMING_STATUSES:
                if existing_p:
                    # Keep original morning prediction
                    skipped_preserved.append(existing_p)
                elif is_historical_date:
                    # Pure backtest run on a historical date where no prior prediction exists
                    upcoming.append(g)
                else:
                    # Game already started or finished on live day without prior prediction
                    pass
                continue

            # Rule 3: Truly upcoming, pre-game match
            upcoming.append(g)

        print(f"  [{lid}] {lname} ({country}) — {len(games)} game(s) [{len(upcoming)} upcoming, {len(skipped_preserved)} preserved/finished]")

        if not upcoming:
            continue

        # Step 2: config
        config_path, config = get_or_calibrate_config(
            lid, lname, auto_calibrate=not args.no_calibrate
        )
        if not config_path:
            msg = f"[{lid}] {lname} - SKIP: no config available"
            print(f"    SKIP -- no config available\n")
            skipped_issues.append(msg)
            total_skipped += len(games)
            continue

        # Step 3: team stats
        stats_srs, srs_derived_pivots = get_srs_stats(lid, season, refresh=args.refresh)
        stats_adv, adv_derived_pivots = get_advanced_stats(lid)
        
        ghost_injuries = {}
        try:
            with open(f"data/ghost_injuries_{lid}.json", "r", encoding="utf-8") as f:
                ghost_injuries = json.load(f)
        except:
            pass
            
        if stats_srs is None:
            stats_srs = {}
        # We no longer skip the entire league if stats_srs is empty, 
        # because predict_game might still find the teams via global_find_team.
        # Step 4: league standings
        # Removed API standings fetch

        # Step 5: pre-fetch league recents (saves calls vs per-team)
        # Removed API league recents fetch

        # Step 6: predict each game — only upcoming (pre-outcome) games
        for game in upcoming:
            away = game["away"]
            home = game["home"]
            status = game.get("status", "")
            stage = game.get("stage", "")

            # Extract HH:MM kickoff time from fixture date (e.g. "2026-08-24 18:30" → "18:30")
            raw_time = game.get("time", "") or ""
            kickoff_time = raw_time.split(" ")[1] if " " in raw_time else None

            away_id = game.get("away_id")
            home_id = game.get("home_id")
            gid = game.get("id")

            # Fetch live market odds:
            # - Skip API-Sports lookup for NCAA D2 games (9116/9423)
            # - For NCAA D1 games on ncaa-api (ncaa_d1_*), use matched API-Sports `odds_game_id` if available
            is_d2_game = (lid in NCAA_D2_LEAGUE_IDS) or str(gid or "").startswith("ncaa_d2_")
            odds_gid = game.get("odds_game_id") if is_ncaa_api_game_id(gid) else gid
            odds_info = fetch_game_odds(odds_gid, session_cache=odds_cache) if (odds_gid and not is_d2_game) else {"has_live_odds": False}
            live_market = odds_info.get("market_total") if odds_info.get("has_live_odds") else None

            best_pass = None

            # PASS 1: Calculate ADVANCED Model if matrix exists
            result_adv, err_adv = None, None
            if stats_adv:
                result_adv, err_adv = predict_game(
                    away, home, away_id, home_id, stats_adv, config, config_path, args.mode, args.trace, yesterday_fatigued_teams, ghost_injuries, fallback_stats=stats_srs, market_total=live_market, derived_pivots=adv_derived_pivots
                )

            # PASS 2: Calculate SRS Model if matrix exists
            result_srs, err_srs = None, None
            if stats_srs:
                result_srs, err_srs = predict_game(
                    away, home, away_id, home_id, stats_srs, config, config_path, args.mode, args.trace, yesterday_fatigued_teams, ghost_injuries, market_total=live_market, derived_pivots=srs_derived_pivots
                )

            if not result_adv and not result_srs:
                err_msg = err_adv or err_srs or "No stats available"
                msg = f"[{lid}] {lname} - {away} @ {home} - SKIP: {err_msg}"
                print(f"    {away} @ {home}  -- SKIP ({err_msg})")
                skipped_issues.append(msg)
                total_skipped += 1
                continue

            adv_total = round(result_adv.get("final_model_total", 0.0), 2) if result_adv else None
            srs_total = round(result_srs.get("final_model_total", 0.0), 2) if result_srs else None

            # Model Selection (Conservative True Edge):
            # When both models are available and live market odds exist, select the model total
            # closest to the market line (|model - market| is smallest).
            # This guards against rogue runaway projections and yields a safer true lower-bound edge.
            if result_adv and result_srs:
                if live_market is not None:
                    dist_adv = abs(adv_total - live_market)
                    dist_srs = abs(srs_total - live_market)
                    if dist_adv <= dist_srs:
                        best_pass = (result_adv, "[ADVANCED]", stats_adv)
                    else:
                        best_pass = (result_srs, "[  SRS   ]", stats_srs)
                else:
                    best_pass = (result_adv, "[ADVANCED]", stats_adv)
            elif result_adv:
                best_pass = (result_adv, "[ADVANCED]", stats_adv)
            else:
                best_pass = (result_srs, "[  SRS   ]", stats_srs)

            passes = [best_pass]
                
            for res, matrix_type, active_stats in passes:
                model_total = res.get("final_model_total", 0.0)
                has_live_odds = odds_info.get("has_live_odds", False) and (live_market is not None)
                mbet = mbet_matrix.get(str(lid), {}).get("recommended_minimum_edge", 6.5)

                adv_edge = round(adv_total - live_market, 1) if (adv_total is not None and live_market is not None) else None
                srs_edge = round(srs_total - live_market, 1) if (srs_total is not None and live_market is not None) else None

                # Determine model agreement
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

                model_divergence = round(abs(adv_total - srs_total), 2) if (adv_total is not None and srs_total is not None) else None

                if has_live_odds:
                    market = live_market
                    edge = round(model_total - market, 1)
                    side = "OVER" if edge > 0 else "UNDER"
                    odds_source = odds_info.get("bookmaker") or "BOOKMAKER"
                    abs_edge = abs(edge)
                    # High-Conviction MBET Policy: Only trigger PLAY if edge clears HIGH threshold (mbet + 1.5)
                    # Borderline SOLID edges (mbet to mbet+1.5) are filtered out as PASS / SOLID
                    if abs_edge >= (mbet + 1.5):
                        decision = f"PLAY {side}"
                        confidence = "HIGH"
                    elif abs_edge >= mbet:
                        decision = "PASS"
                        confidence = "SOLID"
                    else:
                        decision = "PASS"
                        confidence = "MBET FILTER"
                    mkt_str = f"Mkt:{market:.1f} [{odds_source}]"
                    edge_str = f"Edge:{edge:+.1f} {side} [{confidence}] -> {decision}"
                else:
                    baseline = config.get("_avg_total", 145.5)
                    market = None
                    edge = None
                    side = None
                    decision = "MODEL ONLY"
                    confidence = "-"
                    odds_source = "CALIBRATED_BASELINE"
                    mkt_str = f"Mkt:N/A (Base:{baseline:.1f})"
                    edge_str = "MODEL ONLY (no live odds)"

                score_str = ""
                if game.get("home_score") is not None:
                    score_str = f"  Final: {game['away_score']}-{game['home_score']}"

                dual_info = ""
                if adv_total is not None and srs_total is not None:
                    dual_info = f" [ADV:{adv_total:.1f}|SRS:{srs_total:.1f}|{model_agreement}]"

                print(f"    {matrix_type} {away:24} @ {home:24}")
                print(f"      Model:{model_total:.1f}{dual_info}  {mkt_str}  {edge_str}{score_str} | MBET: {mbet}")

                if args.trace:
                    for t in res.get("trace", []):
                        print(f"        > {t}")

                # Optimized Match Center Data (store standings once per league at top level to avoid 50-130MB per-game duplication)
                h2h = []
                recentH = []
                recentA = []

                if args.match_center:
                    mc_data = build_live_match_center(lid, lname, season, home, away, home_id=home_id, away_id=away_id, ref_date=date_str)
                    h2h = mc_data.get("h2h", [])
                    recentH = mc_data.get("recentH", [])
                    recentA = mc_data.get("recentA", [])
                    ls_data = mc_data.get("full_standings", [])
                    s_key = _canonical_standings_key(lid)
                    if ls_data and s_key not in standings_by_league:
                        standings_by_league[s_key] = ls_data
                
                _, sA = find_team(away, active_stats)
                if not sA and stats_srs:
                    _, sA = find_team(away, stats_srs)
                if not sA:
                    sA, _ = global_find_team(away)

                _, sH = find_team(home, active_stats)
                if not sH and stats_srs:
                    _, sH = find_team(home, stats_srs)
                if not sH:
                    sH, _ = global_find_team(home)

                # Snapshot Confidence Score at Runtime
                DEFAULT_MAE = 12.0
                xpts_h = res.get("xpts_h", model_total / 2)
                xpts_a = res.get("xpts_a", model_total / 2)
                spread = abs(xpts_h - xpts_a)
                
                vol_h = sH.get("std_dev_totals", DEFAULT_MAE) if sH else DEFAULT_MAE
                vol_a = sA.get("std_dev_totals", DEFAULT_MAE) if sA else DEFAULT_MAE
                
                mae_h, bias_h, graded_h, hr_h, hr_total_h, _ = get_team_stats(home, lid, lb_index)
                mae_a, bias_a, graded_a, hr_a, hr_total_a, _ = get_team_stats(away, lid, lb_index)
                
                conf_input = {
                    "vol_a": vol_a, "vol_b": vol_h,
                    "mae_a": mae_a, "mae_b": mae_h,
                    "bias_a": bias_a, "bias_b": bias_h,
                    "spread": spread,
                    "hit_rate_a": hr_a, "hit_rate_b": hr_h,
                    "hit_rate_games_a": hr_total_a, "hit_rate_games_b": hr_total_h
                }
                conf_res = compute_confidence(conf_input)

                # Clash of Inefficient & Shootout Detection
                is_clash = False
                clash_trigger = ""
                is_shootout = False
                shootout_trigger = ""
                if sH and sA:
                    eff_pivot = config.get("eff_pivot", 108.0)
                    h_off, h_def = sH.get("adj_off"), sH.get("adj_def")
                    a_off, a_def = sA.get("adj_off"), sA.get("adj_def")
                    if h_off is not None and h_def is not None and a_off is not None and a_def is not None:
                        if h_off < eff_pivot and a_off < eff_pivot and h_def > eff_pivot and a_def > eff_pivot:
                            is_clash = True
                            if market is not None and (model_total - market) >= 7.0:
                                clash_trigger = "SHARP OVER"
                            else:
                                clash_trigger = "CLASH"
                        elif h_off > eff_pivot and a_off > eff_pivot and h_def > eff_pivot and a_def > eff_pivot:
                            is_shootout = True
                            if market is not None and (model_total - market) >= 5.0:
                                shootout_trigger = "SHARP SHOOTOUT"
                            else:
                                shootout_trigger = "SHOOTOUT"

                # Classify game into its statistical archetype segment (also feeds Women's SDI guard below)
                seg_code, seg_label = classify_basketball_segment(country, lname, home=home, away=away)

                # Star Dependency Index (SDI) lookup (strictly gender-, reserve-, and NCAA-isolated)
                lid_int = int(lid) if str(lid).isdigit() else 0
                is_ncaa_row = lid_int in (116, 423, 9116, 9423) or (11600 <= lid_int <= 11699) or (42300 <= lid_int <= 42399)
                lname_low = (lname or "").strip().lower()
                is_women_row = (
                    (lid_int in (423, 9423))
                    or (42300 <= lid_int <= 42399)
                    or ("women" in lname_low)
                    or ("women" in seg_code.lower())
                    or lname_low.endswith((" w", " (w)"))
                    or ("fem" in lname_low)
                    or ("ladies" in lname_low)
                    or str(home or "").strip().endswith((" W", " (W)"))
                    or str(away or "").strip().endswith((" W", " (W)"))
                )
                if sdi_index:
                    h_query = f"{home} W" if (is_women_row and not str(home).endswith((" W", " (W)"))) else home
                    a_query = f"{away} W" if (is_women_row and not str(away).endswith((" W", " (W)"))) else away
                    sdi_h = get_sdi_record(h_query, sdi_index, is_women=is_women_row, is_ncaa=is_ncaa_row)
                    sdi_a = get_sdi_record(a_query, sdi_index, is_women=is_women_row, is_ncaa=is_ncaa_row)
                else:
                    sdi_h, sdi_a = None, None

                # Drag-Down Under Detection
                is_drag_down = False
                if conf_res.get("floor_status", "").startswith("WEAK") and "[AVOID]" in conf_res["band"]["label"]:
                    if mae_h is not None and mae_a is not None:
                        if min(mae_h, mae_a) <= 11.5 and max(mae_h, mae_a) >= 14.5:
                            is_drag_down = True

                # Mismatch and Responsible Staking Evaluation
                mismatch_info = detect_mismatch(
                    home_team=home,
                    away_team=away,
                    home_id=home_id,
                    away_id=away_id,
                    league_id=lid,
                    projected_spread=spread,
                    market_spread=None,
                    srs_h=sH.get("srs_rating") if sH else None,
                    srs_a=sA.get("srs_rating") if sA else None,
                )

                # Smart Edge Multi-Engine Adaptive Evaluation:
                # Segment-specific routing prevents cross-league statistical pollution
                buf_score_val = conf_res.get("hit_rate_score", 0)
                buf_tier_val = "[ELITE BUFFER]" if buf_score_val >= 40 else ("[STRONG BUFFER]" if buf_score_val >= 28 else ("[NEUTRAL]" if buf_score_val >= 16 else ("[MARGINAL]" if buf_score_val > 0 else "[AVOID]")))
                conf_band_val = conf_res["band"]["label"].strip()
                smart_edge = None

                is_adv_o_srs_u = (adv_edge is not None and srs_edge is not None and adv_edge > 0 and srs_edge < 0)
                is_discordant_srs_under = (
                    is_adv_o_srs_u
                    and (conf_band_val != "[MODERATE]")
                    and (
                        (model_divergence is not None and model_divergence >= 3.1)
                        or (conf_band_val == "[SOLID]")
                    )
                )

                is_smart_over = (
                    buf_tier_val in ("[ELITE BUFFER]", "[STRONG BUFFER]")
                    and conf_band_val in ("[LOW]", "[AVOID]")
                )

                # ROUTE 1: WOMEN & ASIA -> Parked from Smart Edge
                if seg_code in ("WOMEN", "ASIA"):
                    smart_edge = None

                # ROUTE 2: NBA MEN -> 48-Min Pace Over (Unders strictly disabled due to 40% failure)
                elif seg_code == "NBA_MEN":
                    if is_smart_over or (adv_edge is not None and adv_edge >= 3.0 and srs_edge is not None and srs_edge >= 3.0):
                        smart_edge = {
                            "signal": "OVER",
                            "tier": "ELITE",
                            "recommendation": "BET FULL-TIME OVER",
                            "win_rate": "66.7% WR",
                            "tag": "📈 Smart Over",
                            "trigger": "NBA_PACE_OVER",
                            "trigger_label": "48-Min High-Pace Scoring Lead",
                            "segment": seg_code,
                            "segment_label": seg_label,
                            "buffer_tier": buf_tier_val,
                            "confidence_band": conf_band_val,
                            "model_agreement": model_agreement,
                            "model_divergence": model_divergence,
                        }

                # ROUTE 3: NCAA MEN -> College High-Line Under Discipline (Overs strictly disabled due to 38.9% failure)
                elif seg_code == "NCAA_MEN":
                    if is_discordant_srs_under:
                        smart_edge = {
                            "signal": "UNDER",
                            "tier": "ULTRA",
                            "recommendation": "BET FULL-TIME UNDER",
                            "win_rate": "80%+ WR",
                            "tag": "📈 Smart Under",
                            "trigger": "NCAA_DISCORDANT_UNDER",
                            "trigger_label": "NCAA Discordant SRS Under",
                            "segment": seg_code,
                            "segment_label": seg_label,
                            "buffer_tier": buf_tier_val,
                            "confidence_band": conf_band_val,
                            "model_agreement": model_agreement,
                            "model_divergence": model_divergence,
                        }
                    elif model_agreement == "CONFIRMED_UNDER" and (conf_band_val != "[LOW]") and not is_smart_over:
                        smart_edge = {
                            "signal": "UNDER",
                            "tier": "ELITE",
                            "recommendation": "BET FULL-TIME UNDER",
                            "win_rate": "65.7% WR",
                            "tag": "📉 Smart Under",
                            "trigger": "NCAA_COLLEGE_UNDER",
                            "trigger_label": "College High-Line Under Discipline",
                            "segment": seg_code,
                            "segment_label": seg_label,
                            "buffer_tier": buf_tier_val,
                            "confidence_band": conf_band_val,
                            "model_agreement": model_agreement,
                            "model_divergence": model_divergence,
                        }

                # ROUTE 4: NBA G-LEAGUE -> Fade Inflated 230+ Lines (73.7% Under WR)
                elif seg_code == "NBA_GLEAGUE":
                    if market is not None and market >= 228.0 and (srs_edge is None or srs_edge <= 0 or adv_edge is None or adv_edge <= 0):
                        smart_edge = {
                            "signal": "UNDER",
                            "tier": "ELITE",
                            "recommendation": "BET FULL-TIME UNDER",
                            "win_rate": "73.7% WR",
                            "tag": "📉 Smart Under",
                            "trigger": "GLEAGUE_INFLATED_UNDER",
                            "trigger_label": "Developmental Inflated Line Fade",
                            "segment": seg_code,
                            "segment_label": seg_label,
                            "buffer_tier": buf_tier_val,
                            "confidence_band": conf_band_val,
                            "model_agreement": model_agreement,
                            "model_divergence": model_divergence,
                        }

                # ROUTE 5: FIBA CORE -> Proven 4-Engine Multi-Model System
                else:
                    is_dual_consensus_under = (
                        model_agreement == "CONFIRMED_UNDER"
                        and (conf_band_val != "[LOW]")
                        and not is_smart_over
                        and (
                            conf_band_val in ("[SOLID]", "[MODERATE]")
                            or (model_divergence is not None and 5.0 <= model_divergence <= 10.0)
                        )
                    )

                    if is_discordant_srs_under:
                        smart_edge = {
                            "signal": "UNDER",
                            "tier": "ULTRA",
                            "recommendation": "BET FULL-TIME UNDER",
                            "win_rate": "87.5% WR",
                            "tag": "📉 Smart Under",
                            "trigger": "DISCORDANT_SRS_UNDER",
                            "trigger_label": "Discordant SRS Dominance (ADV Over / SRS Under)",
                            "segment": seg_code,
                            "segment_label": seg_label,
                            "buffer_tier": buf_tier_val,
                            "confidence_band": conf_band_val,
                            "model_agreement": model_agreement,
                            "model_divergence": model_divergence,
                        }
                    elif is_smart_over:
                        smart_edge = {
                            "signal": "OVER",
                            "tier": "STANDARD",
                            "recommendation": "BET FULL-TIME OVER",
                            "win_rate": "61% – 70%",
                            "tag": "📈 Smart Over",
                            "trigger": "BUFFER_SCORING_LEAD",
                            "trigger_label": "Scoring Ceiling Rebound (Low/Avoid Conf)",
                            "segment": seg_code,
                            "segment_label": seg_label,
                            "buffer_tier": buf_tier_val,
                            "confidence_band": conf_band_val,
                            "model_agreement": model_agreement,
                            "model_divergence": model_divergence,
                        }
                    elif is_dual_consensus_under:
                        smart_edge = {
                            "signal": "UNDER",
                            "tier": "ELITE",
                            "recommendation": "BET FULL-TIME UNDER",
                            "win_rate": "76% WR",
                            "tag": "📉 Smart Under",
                            "trigger": "DUAL_CONSENSUS_UNDER",
                            "trigger_label": "Dual Model Consensus (CONFIRMED_UNDER)",
                            "segment": seg_code,
                            "segment_label": seg_label,
                            "buffer_tier": buf_tier_val,
                            "confidence_band": conf_band_val,
                            "model_agreement": model_agreement,
                            "model_divergence": model_divergence,
                        }

                # Build record
                _h_csg = sH.get("current_season_games", sH.get("played", sH.get("games_played", 0))) if sH else 0
                _a_csg = sA.get("current_season_games", sA.get("played", sA.get("games_played", 0))) if sA else 0
                _xh_val = round(res.get("xpts_h", 0), 1)
                _xa_val = round(res.get("xpts_a", 0), 1)
                _mc_profile = (
                    estimate_mc_game_profile(
                        league_id=lid,
                        date_str=date_str,
                        home_team=home,
                        away_team=away,
                        segment=seg_code,
                        adv_xpts_h=_xh_val,
                        adv_xpts_a=_xa_val,
                        sdi_h=sdi_h.get("avg_sdi") if sdi_h else None,
                        sdi_a=sdi_a.get("avg_sdi") if sdi_a else None,
                    )
                    if (_xh_val > 10 and _xa_val > 10)
                    else None
                )
                _mc_sim = (
                    simulate_basketball_game_mc(
                        xpts_h=_mc_profile["mc_xpts_h"],
                        xpts_a=_mc_profile["mc_xpts_a"],
                        segment=seg_code,
                        market_total=market,
                        game_id=gid,
                        home=home,
                        away=away,
                        n_sims=8000,
                        margin_vol_mult=_mc_profile["margin_vol_mult"],
                        total_vol_mult=_mc_profile["total_vol_mult"],
                        mc_inputs=_mc_profile,
                    )
                    if (_mc_profile and _mc_profile["mc_xpts_h"] > 10 and _mc_profile["mc_xpts_a"] > 10)
                    else None
                )
                _handicap_ev = (
                    evaluate_handicap_ev(
                        odds_info=odds_info,
                        mc_sim=_mc_sim,
                        segment=seg_code,
                        game_id=gid,
                        home_team=home,
                        away_team=away,
                        n_sims=8000,
                    )
                    if odds_info.get("has_spread_odds")
                    else None
                )
                all_predictions.append({
                    "is_mismatch":  mismatch_info["is_mismatch"],
                    "mismatch_info": mismatch_info,
                    "is_drag_down":     is_drag_down,
                    "is_clash":         is_clash,
                    "clash_trigger":    clash_trigger,
                    "is_shootout":      is_shootout,
                    "shootout_trigger": shootout_trigger,
                    "smart_edge":       smart_edge,
                    "mc_sim":           _mc_sim,
                    "handicap_ev":      _handicap_ev,
                    "league_segment":   seg_code,
                    "league_segment_label": seg_label,
                    **_league_rank_fields(league_rankings.get(lid)),
                    "early_season_flag": (_h_csg < 8 or _a_csg < 8),
                    "home_season_games": _h_csg,
                    "away_season_games": _a_csg,
                    "league_id":    lid,
                    "league":       lname,
                    "country":      country,
                    "date":         date_str,
                    "time":         kickoff_time,
                    "away_team":    away,
                    "home_team":    home,
                    "status":       status,
                    "stage":        stage,
                    "model_total":  model_total,
                    "xpts_h":       round(res.get("xpts_h", 0), 1),
                    "xpts_a":       round(res.get("xpts_a", 0), 1),
                    "probs_1x2":    res.get("probs_1x2", {}),
                    "predicted_result": res.get("predicted_result"),
                    "home_source":  sH.get("source", "SRS") if sH else "SRS",
                    "away_source":  sA.get("source", "SRS") if sA else "SRS",
                    "home_team_volatility": sH.get("std_dev_totals", None) if sH else None,
                    "away_team_volatility": sA.get("std_dev_totals", None) if sA else None,
                    "game_id":      gid,
                    "market_total": market,
                    "edge":         edge,
                    "side":         side,
                    "decision":     decision,
                    "confidence":   confidence,
                    "odds_source":  odds_source,
                    "bookmaker":    odds_info.get("bookmaker") if has_live_odds else None,
                    "odds_over":    odds_info.get("odds_over") if has_live_odds else None,
                    "odds_under":   odds_info.get("odds_under") if has_live_odds else None,
                    "market_spread": odds_info.get("market_spread") if odds_info.get("has_spread_odds") else None,
                    "spread_bookmaker": odds_info.get("spread_bookmaker") if odds_info.get("has_spread_odds") else None,
                    "odds_spread_home": odds_info.get("odds_spread_home") if odds_info.get("has_spread_odds") else None,
                    "odds_spread_away": odds_info.get("odds_spread_away") if odds_info.get("has_spread_odds") else None,
                    "market_ml_home": odds_info.get("market_ml_home"),
                    "market_ml_away": odds_info.get("market_ml_away"),
                    "ml_bookmaker": odds_info.get("ml_bookmaker"),
                    "spread_offers": (odds_info.get("spread_offers") or [])[:15] if odds_info.get("has_spread_odds") else [],
                    "baseline_total": config.get("_avg_total") if not has_live_odds else None,
                    "confidence_score_band": conf_res["band"]["label"].strip(),
                    "confidence_score": conf_res["confidence_score"],
                    "floor_status": conf_res.get("floor_status", "N/A"),
                    "buffer_score": conf_res.get("hit_rate_score", 0),
                    "buffer_tier": "[ELITE BUFFER]" if conf_res.get("hit_rate_score", 0) >= 40 else ("[STRONG BUFFER]" if conf_res.get("hit_rate_score", 0) >= 28 else ("[NEUTRAL]" if conf_res.get("hit_rate_score", 0) >= 16 else ("[MARGINAL]" if conf_res.get("hit_rate_score", 0) > 0 else "[AVOID]"))),
                    "weighted_hit_rate": conf_res.get("weighted_hit_rate"),
                    "mae_h": mae_h,
                    "mae_a": mae_a,
                    "bias_h": bias_h,
                    "bias_a": bias_a,
                    "graded_h": graded_h,
                    "graded_a": graded_a,
                    "mbet_threshold": mbet,
                    "model_architecture": matrix_type.strip(),
                    "selected_model": "ADV" if "[ADVANCED]" in matrix_type else "SRS",
                    "adv_total":    adv_total,
                    "srs_total":    srs_total,
                    "adv_edge":     adv_edge,
                    "srs_edge":     srs_edge,
                    "model_agreement": model_agreement,
                    "model_divergence": model_divergence,
                    "mode":         args.mode,
                    "config_source": config.get("_source", "unknown"),
                    "tier":         config.get("_tier", "unknown"),
                    "timestamp":    datetime.now(ET_TZ).isoformat(),
                    "match_center": {
                        "h2h": h2h,
                        "recentH": recentH,
                        "recentA": recentA,
                        "statsH": {
                            "played": sH.get("current_season_games") if (sH and sH.get("current_season_games") is not None) else (sH.get("played", sH.get("games_played", 0)) if sH else 0),
                            "current_season_games": sH.get("current_season_games") if (sH and sH.get("current_season_games") is not None) else (sH.get("played", sH.get("games_played", 0)) if sH else 0),
                            "model_games": sH.get("games_played", 0) if sH else 0,
                            "win_pct": sH.get("win_pct", 0) if sH else 0,
                            "scored": sH.get("adj_off", 0) if sH else 0,
                            "conceded": sH.get("adj_def", 0) if sH else 0,
                            "sos": sH.get("sos", 0.0) if sH else 0.0,
                            "rank": sH.get("rank") if sH else None,
                            "prior_blended": bool(sH.get("prior_blended")) if sH else False,
                            "adj_t": sH.get("adj_t") if sH else None,
                            "ts_pct": sH.get("ts_pct") if sH else None,
                            "opp_ts_pct": sH.get("opp_ts_pct") if sH else None,
                            "orb_rate": sH.get("orb_rate") if sH else None,
                            "tov_rate": sH.get("tov_rate") if sH else None,
                        },
                        "statsA": {
                            "played": sA.get("current_season_games") if (sA and sA.get("current_season_games") is not None) else (sA.get("played", sA.get("games_played", 0)) if sA else 0),
                            "current_season_games": sA.get("current_season_games") if (sA and sA.get("current_season_games") is not None) else (sA.get("played", sA.get("games_played", 0)) if sA else 0),
                            "model_games": sA.get("games_played", 0) if sA else 0,
                            "win_pct": sA.get("win_pct", 0) if sA else 0,
                            "scored": sA.get("adj_off", 0) if sA else 0,
                            "conceded": sA.get("adj_def", 0) if sA else 0,
                            "sos": sA.get("sos", 0.0) if sA else 0.0,
                            "rank": sA.get("rank") if sA else None,
                            "prior_blended": bool(sA.get("prior_blended")) if sA else False,
                            "adj_t": sA.get("adj_t") if sA else None,
                            "ts_pct": sA.get("ts_pct") if sA else None,
                            "opp_ts_pct": sA.get("opp_ts_pct") if sA else None,
                            "orb_rate": sA.get("orb_rate") if sA else None,
                            "tov_rate": sA.get("tov_rate") if sA else None,
                        },
                        "sdiH": {
                            "avg_sdi": sdi_h.get("avg_sdi"),
                            "top1_pct": sdi_h.get("avg_top1_pct"),
                            "risk": sdi_h.get("risk"),
                            "risk_label": sdi_h.get("risk_label"),
                            "top_players": sdi_h.get("top_players", []),
                            "avg_off_share": sdi_h.get("avg_top1_off_share"),
                            "playmaker_risk": sdi_h.get("playmaker_risk"),
                            "top_creator": sdi_h.get("top_creator"),
                        } if sdi_h else None,
                        "sdiA": {
                            "avg_sdi": sdi_a.get("avg_sdi"),
                            "top1_pct": sdi_a.get("avg_top1_pct"),
                            "risk": sdi_a.get("risk"),
                            "risk_label": sdi_a.get("risk_label"),
                            "top_players": sdi_a.get("top_players", []),
                            "avg_off_share": sdi_a.get("avg_top1_off_share"),
                            "playmaker_risk": sdi_a.get("playmaker_risk"),
                            "top_creator": sdi_a.get("top_creator"),
                        } if sdi_a else None,
                        "season_boxscore": get_matchup_season_boxscore(lid, home, away),
                    }
                })
            total_predicted += 1

        print()

    # Summary
    print("=" * 70)
    print(f"  COMPLETE: {total_predicted} predictions  |  {total_skipped} skipped")
    print("=" * 70)

    # FIX 16: --validate flag — sanity check top/bottom projections
    if getattr(args, 'validate', False) and all_predictions:
        scored = [(p.get('model_total', 0), f"{p.get('away', '?')} @ {p.get('home', '?')}", p.get('league', '?')) for p in all_predictions if p.get('model_total')]
        scored.sort(key=lambda x: x[0], reverse=True)
        print("\n  ── VALIDATION: Top 5 Highest ──")
        for total, matchup, league in scored[:5]:
            print(f"    {total:>6.1f}  {matchup}  ({league})")
        print("  ── VALIDATION: Top 5 Lowest ──")
        for total, matchup, league in scored[-5:]:
            print(f"    {total:>6.1f}  {matchup}  ({league})")

    # Save Skipped Issues Log
    if skipped_issues:
        error_log_path = f"data/basketball/errors_{date_str}.log"
        os.makedirs(os.path.dirname(error_log_path), exist_ok=True)
        with open(error_log_path, "w", encoding="utf-8") as f:
            f.write(f"--- SKIPPED LEAGUES & ERRORS ({date_str}) ---\n")
            for issue in skipped_issues:
                f.write(f"{issue}\n")
        print(f"\n  Logged {len(skipped_issues)} issue(s) to {error_log_path}")

    # Save predictions — merge-preserve completed games from prior run so we never re-predict
    # a game that has already finished (which would embed the outcome into accuracy or wipe out grades).
    if all_predictions:
        out_path = f"data/basketball/universal_predictions_{date_str}_v2.json"

        existing_data = {}
        existing_preds = []
        if os.path.exists(out_path):
            try:
                existing_data = load_json(out_path) or {}
                existing_preds = existing_data.get("predictions", [])
            except Exception:
                existing_preds = []

        if not existing_preds:
            # Brand new file: write directly
            save_json(out_path, {
                "date": date_str,
                "mode": args.mode,
                "total_predictions": len(all_predictions),
                "standings_by_league": standings_by_league,
                "predictions": all_predictions,
            })
            print(f"\n  Saved -> {out_path} ({len(all_predictions)} predictions)")
        else:
            # Merge existing top-level standings and migrate any legacy inline per-game full_standings
            merged_standings = dict(existing_data.get("standings_by_league") or {})
            for sk, sv in standings_by_league.items():
                if sv:
                    merged_standings[sk] = sv

            # In-place update preserving exact list order, scores, grades, and top-level summaries
            new_preds_by_key = {
                ((p.get("home_team") or "").strip().lower(), (p.get("away_team") or "").strip().lower()): p
                for p in all_predictions
            }
            new_preds_by_gid = {p.get("game_id"): p for p in all_predictions if p.get("game_id")}

            final_preds = []
            applied_keys = set()
            applied_gids = set()

            has_new_ncaa_d1 = any(str(x.get("game_id") or "").startswith("ncaa_d1_") for x in all_predictions)
            for p in existing_preds:
                # Strip legacy inline full_standings if present (hoist once into standings_by_league)
                mc_old = p.get("match_center")
                if isinstance(mc_old, dict) and "full_standings" in mc_old:
                    old_fs = mc_old.pop("full_standings", None)
                    sk = _canonical_standings_key(p.get("league_id"))
                    if old_fs and sk not in merged_standings:
                        merged_standings[sk] = old_fs

                k = ((p.get("home_team") or "").strip().lower(), (p.get("away_team") or "").strip().lower())
                gid = p.get("game_id")

                # If the existing record is already graded or finished, NEVER overwrite it!
                if p.get("actual_result") is not None or p.get("actual_home_score") is not None or p.get("status") in FINISHED_STATUSES:
                    final_preds.append(p)
                    applied_keys.add(k)
                    if gid: applied_gids.add(gid)
                    continue

                # Drop superseded pre-migration API-Sports D1 entries when ncaa_d1_* D1 run is present
                if has_new_ncaa_d1 and _is_d1_league_id(p.get("league_id")) and not str(gid or "").startswith("ncaa_d1_"):
                    continue

                # If new prediction exists for this upcoming unstarted game, update it!
                new_p = (new_preds_by_gid.get(gid) if gid else None) or new_preds_by_key.get(k)
                if new_p:
                    final_preds.append(new_p)
                    applied_keys.add(k)
                    if gid: applied_gids.add(gid)
                else:
                    final_preds.append(p)

            # Append any brand new predictions that were not in existing_preds
            for p_new in all_predictions:
                k = ((p_new.get("home_team") or "").strip().lower(), (p_new.get("away_team") or "").strip().lower())
                gid = p_new.get("game_id")
                if k not in applied_keys and (not gid or gid not in applied_gids):
                    final_preds.append(p_new)

            existing_data["predictions"] = final_preds
            existing_data["standings_by_league"] = merged_standings
            existing_data["total_predictions"] = len(final_preds)
            existing_data["date"] = date_str
            existing_data["mode"] = args.mode

            save_json(out_path, existing_data)
            print(f"\n  Updated -> {out_path} ({len(final_preds)} total predictions)")

    print()


if __name__ == "__main__":
    main()
