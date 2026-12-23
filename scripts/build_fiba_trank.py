"""
build_fiba_trank.py
===================
Generate Bart Torvik T-Rank-style efficiency, Four Factors, and betting-edge
ratings for all FIBA Core (40m international/domestic) leagues.

Output: data/basketball/fiba_trank_ratings.json
"""

import bisect
import glob
import json
import os
import re
import shutil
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

from core.sdi_lookup import load_sdi_index, get_sdi_record
from run_basketball_daily_v2 import classify_basketball_segment

DATA_DIR = os.path.join(REPO_ROOT, "data")
BBALL_DIR = os.path.join(DATA_DIR, "basketball")
HIST_DIR = os.path.join(DATA_DIR, "historical")
OUT_PATH = os.path.join(BBALL_DIR, "fiba_trank_ratings.json")
FRONTEND_OUT = os.path.join(os.path.dirname(REPO_ROOT), "Sports Analytics", "public", "data", "basketball", "fiba_trank_ratings.json")


def _season_start_str() -> str:
    now = datetime.now()
    y = now.year if now.month >= 8 else now.year - 1
    return f"{y}-08-01"


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).strip()


def _num(d: dict, *keys):
    for k in keys:
        if d.get(k) is not None:
            try:
                return float(d[k])
            except (TypeError, ValueError):
                pass
    return None


def _hist_path_for_league(lid: int) -> str | None:
    if lid == 116:
        p = os.path.join(HIST_DIR, "ncaa_d1_116.json")
        return p if os.path.exists(p) else None
    if lid == 423:
        p = os.path.join(HIST_DIR, "ncaa_d1_423.json")
        return p if os.path.exists(p) else None
    if lid == 9116:
        p = os.path.join(HIST_DIR, "ncaa_d2_9116.json")
        return p if os.path.exists(p) else None
    if lid == 9423:
        p = os.path.join(HIST_DIR, "ncaa_d2_9423.json")
        return p if os.path.exists(p) else None
    p = os.path.join(HIST_DIR, f"api_basketball_{lid}.json")
    return p if os.path.exists(p) else None


def _compute_league_box_factors(lid: int) -> dict:
    """Compute exact offensive & defensive Four Factors from current-season historical boxscores."""
    hist_path = _hist_path_for_league(lid)
    if not hist_path:
        return {}

    try:
        with open(hist_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return {}

    games = [
        g for g in (raw if isinstance(raw, list) else raw.get("games", []))
        if not str(g.get("date") or "")[:10] or str(g.get("date") or "")[:10] >= _season_start_str()
    ]
    games.sort(key=lambda g: str(g.get("date") or "")[:10])
    acc = {}
    logs = {}

    for g in games:
        stats = g.get("stats")
        if not isinstance(stats, dict):
            continue
        hs = stats.get("home")
        as_ = stats.get("away")
        if not isinstance(hs, dict) or not isinstance(as_, dict):
            continue
        h_name = g.get("home_team") or g.get("home") or ""
        a_name = g.get("away_team") or g.get("away") or ""
        h_pts = _num(g, "home_score", "h_score") or _num(hs, "pts", "PTS")
        a_pts = _num(g, "away_score", "a_score") or _num(as_, "pts", "PTS")

        for t_name, own, opp, own_pts, opp_pts in (
            (h_name, hs, as_, h_pts, a_pts),
            (a_name, as_, hs, a_pts, h_pts),
        ):
            nk = _norm(t_name)
            if not nk:
                continue
            fga = _num(own, "FGA", "fga")
            fgm = _num(own, "FGM", "fgm")
            if fga is None or fga <= 0 or fgm is None:
                continue

            tpa = _num(own, "3PA", "3pa") or 0.0
            tpm = _num(own, "3PM", "3pm") or 0.0
            fta = _num(own, "FTA", "fta") or 0.0
            ftm = _num(own, "FTM", "ftm") or 0.0
            orb = _num(own, "ORB", "orb")
            drb = _num(own, "DRB", "drb")
            trb = _num(own, "TRB", "reb")
            ast = _num(own, "AST", "ast")
            tov = _num(own, "TOV", "tov")

            opp_fga = _num(opp, "FGA", "fga") or 0.0
            opp_fgm = _num(opp, "FGM", "fgm") or 0.0
            opp_tpa = _num(opp, "3PA", "3pa") or 0.0
            opp_tpm = _num(opp, "3PM", "3pm") or 0.0
            opp_fta = _num(opp, "FTA", "fta") or 0.0
            opp_orb = _num(opp, "ORB", "orb")
            opp_drb = _num(opp, "DRB", "drb")
            opp_tov = _num(opp, "TOV", "tov")

            b = acc.setdefault(nk, {
                "g": 0,
                "pts": 0.0, "opp_pts": 0.0, "opp_pts_g": 0,
                "fgm": 0.0, "fga": 0.0, "tpm": 0.0, "tpa": 0.0, "ftm": 0.0, "fta": 0.0,
                "orb": 0.0, "opp_drb": 0.0, "orb_g": 0,
                "trb": 0.0, "trb_g": 0, "ast": 0.0, "ast_g": 0,
                "tov": 0.0, "tov_poss_denom": 0.0, "tov_g": 0,
                "opp_fgm": 0.0, "opp_fga": 0.0, "opp_tpm": 0.0, "opp_tpa": 0.0, "opp_fta": 0.0,
                "opp_tov": 0.0, "opp_tov_poss_denom": 0.0, "opp_tov_g": 0,
            })
            b["g"] += 1
            if own_pts is not None:
                b["pts"] += own_pts
            else:
                b["pts"] += (2 * (fgm - tpm) + 3 * tpm + ftm)
            if opp_pts is not None:
                b["opp_pts"] += opp_pts
                b["opp_pts_g"] += 1
            b["fgm"] += fgm
            b["fga"] += fga
            b["tpm"] += tpm
            b["tpa"] += tpa
            b["ftm"] += ftm
            b["fta"] += fta
            if orb is not None and opp_drb is not None and (orb + opp_drb) > 0:
                b["orb"] += orb
                b["opp_drb"] += opp_drb
                b["orb_g"] += 1
            if trb is not None:
                b["trb"] += trb
                b["trb_g"] += 1
            if ast is not None:
                b["ast"] += ast
                b["ast_g"] += 1
            if tov is not None:
                b["tov"] += tov
                b["tov_poss_denom"] += (fga + 0.44 * fta + tov)
                b["tov_g"] += 1
            if opp_fga > 0:
                b["opp_fgm"] += opp_fgm
                b["opp_fga"] += opp_fga
                b["opp_tpm"] += opp_tpm
                b["opp_tpa"] += opp_tpa
                b["opp_fta"] += opp_fta
                if opp_tov is not None:
                    b["opp_tov"] += opp_tov
                    b["opp_tov_poss_denom"] += (opp_fga + 0.44 * opp_fta + opp_tov)
                    b["opp_tov_g"] += 1

            poss = None
            if opp_fga > 0 and tov is not None and opp_tov is not None:
                p_est = 0.5 * ((fga + 0.44 * fta - (orb or 0.0) + tov) + (opp_fga + 0.44 * opp_fta - (opp_orb or 0.0) + opp_tov))
                if p_est > 30:
                    poss = p_est
            logs.setdefault(nk, []).append({
                "pts": own_pts if own_pts is not None else (2 * (fgm - tpm) + 3 * tpm + ftm),
                "tov": tov,
                "tov_den": (fga + 0.44 * fta + tov) if tov is not None else 0.0,
                "opp_tov": opp_tov,
                "opp_tov_den": (opp_fga + 0.44 * opp_fta + opp_tov) if (opp_fga > 0 and opp_tov is not None) else 0.0,
                "opp_tpm": opp_tpm,
                "opp_tpa": opp_tpa,
                "poss": poss,
            })

    out = {}
    for nk, b in acc.items():
        g = b["g"]
        if g <= 0 or b["fga"] <= 0:
            continue
        ts_denom = 2.0 * (b["fga"] + 0.44 * b["fta"])
        opp_ts_denom = 2.0 * (b["opp_fga"] + 0.44 * b["opp_fta"])

        l8_opp_tov_pct = None
        l8_opp_tp_pct = None
        l8_tov_pct = None
        l8_pts_pg = None
        l8_pace = None
        gl = logs.get(nk, [])
        if len(gl) >= 5:
            sub = gl[-8:]
            ot_den = sum(x["opp_tov_den"] for x in sub if x["opp_tov"] is not None)
            ot_sum = sum(x["opp_tov"] for x in sub if x["opp_tov"] is not None)
            if ot_den > 0:
                l8_opp_tov_pct = round(ot_sum / ot_den * 100, 1)
            t_den = sum(x["tov_den"] for x in sub if x["tov"] is not None)
            t_sum = sum(x["tov"] for x in sub if x["tov"] is not None)
            if t_den > 0:
                l8_tov_pct = round(t_sum / t_den * 100, 1)
            otpa_sum = sum(x["opp_tpa"] for x in sub)
            otpm_sum = sum(x["opp_tpm"] for x in sub)
            if otpa_sum > 0:
                l8_opp_tp_pct = round(otpm_sum / otpa_sum * 100, 1)
            l8_pts_pg = round(sum(x["pts"] for x in sub) / len(sub), 1)
            poss_vals = [x["poss"] for x in sub if x["poss"] is not None]
            if len(poss_vals) >= 5:
                l8_pace = round(sum(poss_vals) / len(poss_vals), 1)

        tov_pct = round(b["tov"] / b["tov_poss_denom"] * 100, 1) if b["tov_poss_denom"] > 0 else None
        pts_pg = round(b["pts"] / g, 1)
        opp_tov_pct = round(b["opp_tov"] / b["opp_tov_poss_denom"] * 100, 1) if b["opp_tov_poss_denom"] > 0 else None
        opp_tp_pct = round(b["opp_tpm"] / b["opp_tpa"] * 100, 1) if b["opp_tpa"] > 0 else None

        out[nk] = {
            "box_games": g,
            "fg_pct": round(b["fgm"] / b["fga"] * 100, 1),
            "efg_pct": round((b["fgm"] + 0.5 * b["tpm"]) / b["fga"] * 100, 1),
            "ts_pct": round(b["pts"] / ts_denom * 100, 1) if ts_denom > 0 else None,
            "tp_pct": round(b["tpm"] / b["tpa"] * 100, 1) if b["tpa"] > 0 else None,
            "tp_rate": round(b["tpa"] / b["fga"] * 100, 1),
            "tpa_pg": round(b["tpa"] / g, 1),
            "ft_pct": round(b["ftm"] / b["fta"] * 100, 1) if b["fta"] > 0 else None,
            "ftr": round(b["fta"] / b["fga"] * 100, 1),
            "orb_pct": round(b["orb"] / (b["orb"] + b["opp_drb"]) * 100, 1) if (b["orb"] + b["opp_drb"]) > 0 else None,
            "tov_pct": tov_pct,
            "reb_pg": round(b["trb"] / b["trb_g"], 1) if b["trb_g"] > 0 else None,
            "ast_pg": round(b["ast"] / b["ast_g"], 1) if b["ast_g"] > 0 else None,
            "tov_pg": round(b["tov"] / b["tov_g"], 1) if b["tov_g"] > 0 else None,
            "opp_efg_pct": round((b["opp_fgm"] + 0.5 * b["opp_tpm"]) / b["opp_fga"] * 100, 1) if b["opp_fga"] > 0 else None,
            "opp_ts_pct": round(b["opp_pts"] / opp_ts_denom * 100, 1) if (opp_ts_denom > 0 and b["opp_pts"] > 0) else None,
            "opp_tp_pct": opp_tp_pct,
            "opp_tp_rate": round(b["opp_tpa"] / b["opp_fga"] * 100, 1) if b["opp_fga"] > 0 else None,
            "opp_tov_pct": opp_tov_pct,
            "opp_pts_pg": round(b["opp_pts"] / b["opp_pts_g"], 1) if b["opp_pts_g"] > 0 else None,
            "_l8_opp_tov_pct": l8_opp_tov_pct if l8_opp_tov_pct is not None else opp_tov_pct,
            "_l8_opp_tp_pct": l8_opp_tp_pct if l8_opp_tp_pct is not None else opp_tp_pct,
            "_l8_tov_pct": l8_tov_pct if l8_tov_pct is not None else tov_pct,
            "_l8_pts_pg": l8_pts_pg if l8_pts_pg is not None else pts_pg,
            "_l8_pace": l8_pace,
        }
    return out


def _attach_over_under_scores(all_teams: list[dict]):
    """Compute pool-specific empirical Smart Over & Smart Under composite scores (0-100) from walk-forward drivers."""
    metrics_needed = [
        "adj_d", "adj_o", "ts_pct", "adj_t", "tp_pct", "opp_ts_pct", "tov_pct", "tp_rate",
        "efg_pct", "ftr", "ft_pct", "tpa_pg", "opp_tp_rate", "opp_tov_pct", "opp_tp_pct", "opp_pts_pg",
        "vol", "_l8_opp_tov_pct", "_l8_opp_tp_pct", "_l8_tov_pct", "_l8_pts_pg", "_l8_pace",
    ]
    cohorts = {}
    for t in all_teams:
        if t.get("games", 0) < 3:
            continue
        key = (t.get("pool"), t.get("gender"))
        c = cohorts.setdefault(key, {m: [] for m in metrics_needed})
        for m in metrics_needed:
            if t.get(m) is not None:
                c[m].append(float(t[m]))
    for c in cohorts.values():
        for m in metrics_needed:
            c[m].sort()

    def _pct(sorted_vals, val):
        if not sorted_vals or val is None:
            return None
        n = len(sorted_vals)
        idx = bisect.bisect_left(sorted_vals, float(val))
        return idx / max(1, n - 1)

    def _inv(v):
        return None if v is None else 1.0 - v

    for t in all_teams:
        c = cohorts.get((t.get("pool"), t.get("gender")), {})
        p = {m: _pct(c.get(m), t.get(m)) for m in metrics_needed}
        pool = t.get("pool")

        if pool == "NCAA_D1":
            # Walk-forward D1 drivers: Low OppTOV% forced, Low FTR, High Opp 3P%, Low FT%, High eFG%
            over_parts = [
                (0.30, _inv(p["_l8_opp_tov_pct"])),
                (0.20, _inv(p["ftr"])),
                (0.20, p["_l8_opp_tp_pct"]),
                (0.15, _inv(p["ft_pct"])),
                (0.15, p["efg_pct"]),
            ]
            under_parts = [
                (0.28, p["_l8_opp_tov_pct"]),
                (0.24, _inv(p["efg_pct"])),
                (0.18, p["ftr"]),
                (0.18, _inv(p["_l8_opp_tp_pct"])),
                (0.12, p["ft_pct"]),
            ]
        elif pool == "NCAA_D2":
            # Walk-forward D2 drivers: Pace (AdjT + L8), 3PA/G volume, OppTOV% transition, Opp 3PRate, Opp TS%
            l8_pace_p = p["_l8_pace"] if p["_l8_pace"] is not None else p["adj_t"]
            over_parts = [
                (0.25, p["adj_t"]),
                (0.15, l8_pace_p),
                (0.18, p["tpa_pg"]),
                (0.17, p["opp_tov_pct"]),
                (0.15, _inv(p["opp_tp_rate"])),
                (0.10, p["opp_ts_pct"]),
            ]
            under_parts = [
                (0.25, _inv(p["adj_t"])),
                (0.15, _inv(l8_pace_p)),
                (0.18, _inv(p["tpa_pg"])),
                (0.17, _inv(p["opp_tov_pct"])),
                (0.15, p["opp_tp_rate"]),
                (0.10, _inv(p["opp_ts_pct"])),
            ]
        elif pool == "NBA":
            # Walk-forward NBA contrarian drivers: market over-prices high DefRtg / OppPts / Opp3P%; under-prices OppTOV% transition
            opp_pts_p = p["opp_pts_pg"] if p["opp_pts_pg"] is not None else p["adj_d"]
            over_parts = [
                (0.35, _inv(p["adj_d"])),
                (0.25, _inv(opp_pts_p)),
                (0.25, p["opp_tov_pct"]),
                (0.15, _inv(p["opp_tp_pct"])),
            ]
            under_parts = [
                (0.35, p["adj_d"]),
                (0.25, opp_pts_p),
                (0.25, _inv(p["opp_tov_pct"])),
                (0.15, p["opp_tp_pct"]),
            ]
        else:
            # FIBA Core empirical drivers
            over_parts = [
                (0.30, p["adj_d"]),
                (0.25, p["adj_o"]),
                (0.18, p["ts_pct"]),
                (0.15, p["adj_t"]),
                (0.07, p["tp_pct"]),
                (0.05, p["opp_ts_pct"]),
            ]
            under_parts = [
                (0.30, _inv(p["adj_d"])),
                (0.22, _inv(p["adj_o"])),
                (0.15, _inv(p["adj_t"])),
                (0.12, _inv(p["ts_pct"])),
                (0.11, p["tov_pct"]),
                (0.06, p["tp_rate"]),
                (0.04, _inv(p["opp_ts_pct"])),
            ]

        ow_sum = sum(w for w, v in over_parts if v is not None)
        uw_sum = sum(w for w, v in under_parts if v is not None)
        t["over_score"] = round(sum(w * v for w, v in over_parts if v is not None) / ow_sum * 100.0, 1) if ow_sum > 0 else None
        t["under_score"] = round(sum(w * v for w, v in under_parts if v is not None) / uw_sum * 100.0, 1) if uw_sum > 0 else None

        # Side-by-side A/B walk-forward FIBA scores (L8 Opp3P% + L8 Pace + L8 TOV% + L8 Pts/G + Vol)
        if pool == "FIBA":
            wf_pace = p["_l8_pace"] if p["_l8_pace"] is not None else p["adj_t"]
            wf_tov = p["_l8_tov_pct"] if p["_l8_tov_pct"] is not None else p["tov_pct"]
            wf_over_parts = [
                (0.25, _inv(p["_l8_opp_tp_pct"])),
                (0.25, wf_pace),
                (0.20, _inv(wf_tov)),
                (0.15, p["_l8_pts_pg"]),
                (0.15, p["vol"]),
            ]
            wf_under_parts = [
                (0.30, p["_l8_opp_tp_pct"]),
                (0.25, _inv(wf_pace)),
                (0.20, wf_tov),
                (0.15, _inv(p["_l8_pts_pg"])),
                (0.10, _inv(p["vol"])),
            ]
            wfo_sum = sum(w for w, v in wf_over_parts if v is not None)
            wfu_sum = sum(w for w, v in wf_under_parts if v is not None)
            t["wf_over_score"] = round(sum(w * v for w, v in wf_over_parts if v is not None) / wfo_sum * 100.0, 1) if wfo_sum > 0 else None
            t["wf_under_score"] = round(sum(w * v for w, v in wf_under_parts if v is not None) / wfu_sum * 100.0, 1) if wfu_sum > 0 else None
        else:
            t["wf_over_score"] = None
            t["wf_under_score"] = None

        for transient in ("_l8_opp_tov_pct", "_l8_opp_tp_pct", "_l8_tov_pct", "_l8_pts_pg", "_l8_pace"):
            t.pop(transient, None)


def main():
    # 1. Build league metadata lookup from league_leaderboard_v2.json + configs/leagues_v2/*.json
    league_meta = {}
    lb_path = os.path.join(BBALL_DIR, "league_leaderboard_v2.json")
    if os.path.exists(lb_path):
        with open(lb_path, "r", encoding="utf-8") as f:
            for row in json.load(f).get("leaderboard", []):
                lid = row.get("league_id")
                if not lid:
                    continue
                full_name = row.get("name") or ""
                if " \u2014 " in full_name:
                    country, lname = full_name.split(" \u2014 ", 1)
                elif " - " in full_name:
                    country, lname = full_name.split(" - ", 1)
                else:
                    country, lname = "", full_name
                league_meta[int(lid)] = {
                    "league_id": int(lid),
                    "country": country.strip(),
                    "league": lname.strip(),
                    "display_name": full_name,
                    "league_tier": row.get("league_tier"),
                    "shrunk_edge_score": row.get("shrunk_edge_score"),
                    "ou_w": row.get("ou_w", 0),
                    "ou_l": row.get("ou_l", 0),
                }

    # Supplement country/league from recent prediction files so clean names match dashboard
    for pf in sorted(glob.glob(os.path.join(BBALL_DIR, "universal_predictions_*_v2.json")))[-10:]:
        try:
            with open(pf, "r", encoding="utf-8") as f:
                for p in json.load(f).get("predictions", []):
                    lid = p.get("league_id")
                    if not lid:
                        continue
                    lid = int(lid)
                    m = league_meta.setdefault(lid, {"league_id": lid})
                    if p.get("country"):
                        m["country"] = p["country"]
                    if p.get("league"):
                        m["league"] = p["league"]
                        c_up = (m.get("country") or "").upper()
                        l_up = p["league"].upper()
                        m["display_name"] = f"{c_up} — {l_up}" if c_up else l_up
        except Exception:
            continue

    # 2. Load team leaderboard for buffer floor & MAE/bias
    team_lb_map = {}
    tlb_path = os.path.join(BBALL_DIR, "basketball_leaderboard_v2.json")
    if os.path.exists(tlb_path):
        with open(tlb_path, "r", encoding="utf-8") as f:
            for row in json.load(f).get("leaderboard", []):
                lid = row.get("league_id")
                name = row.get("name")
                if lid is not None and name:
                    team_lb_map[(int(lid), _norm(name))] = row

    # 3. Load SDI index
    sdi_index = load_sdi_index()

    # 4. Iterate over all bball_stats_*_adv_v2.json files and keep FIBA_CORE leagues
    adv_files = sorted(glob.glob(os.path.join(DATA_DIR, "bball_stats_*_adv_v2.json")))
    all_teams = []
    fiba_leagues = []

    excluded_ids = {20, 422}
    special_meta_map = {
        12: {"league_id": 12, "country": "USA", "league": "NBA", "display_name": "USA — NBA", "pool": "NBA", "gender": "men"},
        116: {"league_id": 116, "country": "USA", "league": "NCAA Division I Men", "display_name": "USA — NCAA D1 MEN", "pool": "NCAA_D1", "gender": "men"},
        423: {"league_id": 423, "country": "USA", "league": "NCAA Division I Women", "display_name": "USA — NCAA D1 WOMEN", "pool": "NCAA_D1", "gender": "women"},
        9116: {"league_id": 9116, "country": "USA", "league": "NCAA Division II Men", "display_name": "USA — NCAA D2 MEN", "pool": "NCAA_D2", "gender": "men"},
        9423: {"league_id": 9423, "country": "USA", "league": "NCAA Division II Women", "display_name": "USA — NCAA D2 WOMEN", "pool": "NCAA_D2", "gender": "women"},
    }

    for af in adv_files:
        base = os.path.basename(af)
        m_id = re.match(r"bball_stats_(\d+)_adv_v2\.json$", base)
        if not m_id:
            continue
        lid = int(m_id.group(1))
        if lid in excluded_ids or (11600 <= lid <= 11699) or (42300 <= lid <= 42399):
            continue

        if lid in special_meta_map:
            meta = dict(special_meta_map[lid])
            lb_m = league_meta.get(lid) or {}
            if lb_m.get("league_tier"):
                meta["league_tier"] = lb_m["league_tier"]
            pool = meta["pool"]
            gender = meta["gender"]
        else:
            meta = league_meta.get(lid)
            if not meta:
                cfg_path = os.path.join(DATA_DIR, "..", "configs", "leagues_v2", f"{lid}.json")
                if os.path.exists(cfg_path):
                    try:
                        with open(cfg_path, "r", encoding="utf-8") as cf:
                            cfg = json.load(cf)
                        meta = {
                            "league_id": lid,
                            "country": "",
                            "league": cfg.get("name", f"League {lid}"),
                            "display_name": cfg.get("name", f"League {lid}").upper(),
                        }
                    except Exception:
                        meta = {"league_id": lid, "country": "", "league": f"League {lid}", "display_name": f"LEAGUE {lid}"}
                else:
                    continue

            seg, _ = classify_basketball_segment(meta.get("country", ""), meta.get("league", ""))
            if seg == "FIBA_CORE":
                pool = "FIBA"
                gender = "men"
            elif seg == "WOMEN":
                lname_l = (meta.get("league") or "").lower()
                if "wnba" in lname_l or "ncaa" in lname_l or "college" in lname_l:
                    continue
                pool = "FIBA"
                gender = "women"
            else:
                continue

        try:
            with open(af, "r", encoding="utf-8") as f:
                adv_data = json.load(f)
        except Exception:
            continue

        teams = adv_data.get("teams") or []
        if not teams:
            continue

        # Ensure Women's leagues ending in " W" (e.g. "NBL W", "LFB W") or "LEAGUE XX" with " W" teams are tagged women
        if lid not in special_meta_map:
            lu = (meta.get("league") or "").upper().strip()
            du = (meta.get("display_name") or "").upper().strip()
            w_team_cnt = sum(1 for t in teams if (t.get("team_name") or "").upper().strip().endswith((" W", "(W)")))
            if (
                lu.endswith(" W") or du.endswith(" W")
                or any(k in lu for k in ("WOMEN", "WOMAN", "LADIES", "(W)", "WNBA", "FEMENIN", "FEMININ", "FRAUEN", "KOBIET", "MOTERU", "NAISTEN", "DAMER", "KVINNER"))
                or (len(teams) > 0 and w_team_cnt >= max(1, len(teams) // 2))
            ):
                if "wnba" in lu.lower() or "ncaa" in lu.lower() or "college" in lu.lower():
                    continue
                gender = "women"
                pool = "FIBA"

        box_factors = _compute_league_box_factors(lid)

        league_teams = []
        for t in teams:
            tname = t.get("team_name")
            if not tname:
                continue
            gp = int(t.get("current_season_games") or t.get("games_played") or 0)
            if gp <= 0:
                continue
            wins = int(t.get("wins") or round((t.get("win_pct") or 0) * gp))
            losses = max(0, gp - wins)
            adj_o = t.get("adj_off")
            adj_d = t.get("adj_def")
            net = round(adj_o - adj_d, 1) if (adj_o is not None and adj_d is not None) else None

            nk = _norm(tname)
            bf = box_factors.get(nk)
            if not bf and nk:
                for bk, bv in box_factors.items():
                    if len(nk) >= 4 and (nk in bk or bk in nk):
                        bf = bv
                        break

            tlb = team_lb_map.get((lid, nk))
            sdi = get_sdi_record(tname, sdi_index)

            # Fallback to adv_v2 fields only when bounded safely (0-100%)
            raw_opp_ts = t.get("opp_ts_pct")
            safe_opp_ts = round(raw_opp_ts * 100, 1) if (raw_opp_ts is not None and 0.25 <= raw_opp_ts <= 0.85) else None
            raw_tov = t.get("tov_rate")
            safe_tov = round(raw_tov * 100, 1) if (raw_tov is not None and 0.05 <= raw_tov <= 0.40) else None

            row = {
                "team": tname,
                "league_id": lid,
                "league": meta.get("display_name") or meta.get("league"),
                "country": meta.get("country", ""),
                "pool": pool,
                "gender": gender,
                "league_tier": meta.get("league_tier"),
                "games": gp,
                "wins": wins,
                "losses": losses,
                "win_pct": round((t.get("win_pct") or (wins / gp)) * 100, 1),
                "adj_o": round(adj_o, 1) if adj_o is not None else None,
                "adj_d": round(adj_d, 1) if adj_d is not None else None,
                "net_rtg": net,
                "adj_t": round(t["adj_t"], 1) if t.get("adj_t") is not None else None,
                "sos": round(t["sos"], 2) if t.get("sos") is not None else None,
                "srs": round(t["srs_rating"], 2) if t.get("srs_rating") is not None else None,
                "vol": round(t["std_dev_totals"], 1) if t.get("std_dev_totals") is not None else None,
                # Boxscore / Four Factors
                "ts_pct": bf.get("ts_pct") if bf else None,
                "efg_pct": bf.get("efg_pct") if bf else None,
                "fg_pct": bf.get("fg_pct") if bf else None,
                "tp_pct": bf.get("tp_pct") if bf else None,
                "tp_rate": bf.get("tp_rate") if bf else None,
                "tpa_pg": bf.get("tpa_pg") if bf else None,
                "ft_pct": bf.get("ft_pct") if bf else None,
                "ftr": bf.get("ftr") if bf else None,
                "orb_pct": bf.get("orb_pct") if bf else None,
                "tov_pct": (bf.get("tov_pct") if bf else None) or safe_tov,
                "opp_ts_pct": (bf.get("opp_ts_pct") if bf else None) or safe_opp_ts,
                "opp_efg_pct": bf.get("opp_efg_pct") if bf else None,
                "opp_tp_pct": bf.get("opp_tp_pct") if bf else None,
                "opp_tp_rate": bf.get("opp_tp_rate") if bf else None,
                "opp_tov_pct": bf.get("opp_tov_pct") if bf else None,
                "opp_pts_pg": bf.get("opp_pts_pg") if bf else None,
                "reb_pg": bf.get("reb_pg") if bf else None,
                "ast_pg": bf.get("ast_pg") if bf else None,
                "_l8_opp_tov_pct": bf.get("_l8_opp_tov_pct") if bf else None,
                "_l8_opp_tp_pct": bf.get("_l8_opp_tp_pct") if bf else None,
                "_l8_tov_pct": bf.get("_l8_tov_pct") if bf else None,
                "_l8_pts_pg": bf.get("_l8_pts_pg") if bf else None,
                "_l8_pace": bf.get("_l8_pace") if bf else None,
                # Betting context
                "buffer_floor_pct": round(tlb["flat_floor_rate"] * 100, 1) if (tlb and tlb.get("flat_floor_rate") is not None) else None,
                "team_mae": tlb.get("mae") if tlb else None,
                "team_bias": tlb.get("avg_signed_delta") if tlb else None,
                "sdi_pct": sdi.get("avg_sdi") if sdi else None,
                "sdi_risk": sdi.get("risk") if sdi else None,
                "creator_pct": sdi.get("avg_top1_off_share") if sdi else None,
                "creator_risk": sdi.get("playmaker_risk") if sdi else None,
            }
            league_teams.append(row)

        if not league_teams:
            continue

        # Assign within-league rank by Net Rating
        league_teams.sort(key=lambda x: (x["net_rtg"] if x["net_rtg"] is not None else -999.0, x["win_pct"]), reverse=True)
        for idx, r in enumerate(league_teams, 1):
            r["league_rank"] = idx

        all_teams.extend(league_teams)
        fiba_leagues.append({
            "league_id": lid,
            "name": meta.get("display_name") or meta.get("league"),
            "country": meta.get("country", ""),
            "pool": pool,
            "gender": gender,
            "league_tier": meta.get("league_tier"),
            "team_count": len(league_teams),
        })

    _attach_over_under_scores(all_teams)

    all_teams.sort(key=lambda x: (x["net_rtg"] if x["net_rtg"] is not None else -999.0, x["win_pct"]), reverse=True)
    for idx, r in enumerate(all_teams, 1):
        r["rank"] = idx

    fiba_leagues.sort(key=lambda x: x["name"])

    payload = {
        "updated_at": datetime.now().isoformat(),
        "segment": "FIBA_CORE",
        "total_leagues": len(fiba_leagues),
        "total_teams": len(all_teams),
        "leagues": fiba_leagues,
        "teams": all_teams,
    }

    os.makedirs(BBALL_DIR, exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, separators=(",", ":"), ensure_ascii=False)
    print(f"Generated {OUT_PATH}: {len(all_teams)} FIBA Core teams across {len(fiba_leagues)} leagues.")

    if os.path.isdir(os.path.dirname(FRONTEND_OUT)):
        shutil.copy2(OUT_PATH, FRONTEND_OUT)
        print(f"Synced -> {FRONTEND_OUT}")


if __name__ == "__main__":
    main()
