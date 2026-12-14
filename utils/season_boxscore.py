"""
season_boxscore.py
==================
Compute per-team current-season boxscore averages (FG%, 3P%, FT%, REB, ORB,
AST, TOV, STL, BLK) from local historical archives for pre-game match cards.
"""

import glob
import json
import os
import re
from datetime import datetime

_LEAGUE_CACHE = {}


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


def _hist_paths_for_league(lid: int) -> list[str]:
    base_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "historical")
    if lid == 116 or (11600 <= lid <= 11699):
        return [os.path.join(base_dir, "ncaa_d1_116.json")]
    if lid == 423 or (42300 <= lid <= 42399):
        return [os.path.join(base_dir, "ncaa_d1_423.json")]
    if lid == 9116:
        return [os.path.join(base_dir, "ncaa_d2_9116.json")]
    if lid == 9423:
        return [os.path.join(base_dir, "ncaa_d2_9423.json")]
    p = os.path.join(base_dir, f"api_basketball_{lid}.json")
    return [p] if os.path.exists(p) else []


def _load_league_season_boxscores(lid: int) -> dict:
    if lid in _LEAGUE_CACHE:
        return _LEAGUE_CACHE[lid]

    cutoff = _season_start_str()
    acc = {}  # norm_team -> sums dict

    for path in _hist_paths_for_league(lid):
        if not os.path.exists(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            continue
        games = raw if isinstance(raw, list) else raw.get("games", [])
        for g in games:
            g_date = str(g.get("date") or "")[:10]
            if g_date and g_date < cutoff:
                continue
            stats = g.get("stats")
            if not isinstance(stats, dict):
                continue
            for side_key, name_keys in (("home", ("home_team", "home")), ("away", ("away_team", "away"))):
                s = stats.get(side_key)
                if not isinstance(s, dict):
                    continue
                t_name = next((g.get(k) for k in name_keys if g.get(k)), "")
                nk = _norm(t_name)
                if not nk:
                    continue
                fgm, fga = _num(s, "fgm", "FGM"), _num(s, "fga", "FGA")
                if fga is None or fga <= 0:
                    continue
                tpm, tpa = _num(s, "3pm", "3PM"), _num(s, "3pa", "3PA")
                ftm, fta = _num(s, "ftm", "FTM"), _num(s, "fta", "FTA")
                reb = _num(s, "reb", "TRB", "trb")
                orb = _num(s, "orb", "ORB")
                ast = _num(s, "ast", "AST")
                tov = _num(s, "tov", "TOV")
                stl = _num(s, "stl", "STL")
                blk = _num(s, "blk", "BLK")

                b = acc.setdefault(nk, {
                    "games": 0,
                    "fgm": 0.0, "fga": 0.0,
                    "tpm": 0.0, "tpa": 0.0, "tp_g": 0,
                    "ftm": 0.0, "fta": 0.0, "ft_g": 0,
                    "reb": 0.0, "reb_g": 0,
                    "orb": 0.0, "orb_g": 0,
                    "ast": 0.0, "ast_g": 0,
                    "tov": 0.0, "tov_g": 0,
                    "stl": 0.0, "stl_g": 0,
                    "blk": 0.0, "blk_g": 0,
                })
                b["games"] += 1
                b["fgm"] += (fgm or 0.0)
                b["fga"] += fga
                if tpa is not None and tpa > 0:
                    b["tpm"] += (tpm or 0.0)
                    b["tpa"] += tpa
                    b["tp_g"] += 1
                if fta is not None and fta > 0:
                    b["ftm"] += (ftm or 0.0)
                    b["fta"] += fta
                    b["ft_g"] += 1
                if reb is not None:
                    b["reb"] += reb
                    b["reb_g"] += 1
                if orb is not None:
                    b["orb"] += orb
                    b["orb_g"] += 1
                if ast is not None:
                    b["ast"] += ast
                    b["ast_g"] += 1
                if tov is not None:
                    b["tov"] += tov
                    b["tov_g"] += 1
                if stl is not None:
                    b["stl"] += stl
                    b["stl_g"] += 1
                if blk is not None:
                    b["blk"] += blk
                    b["blk_g"] += 1

    compiled = {}
    for nk, b in acc.items():
        g = b["games"]
        if g <= 0:
            continue
        compiled[nk] = {
            "games": g,
            "fgm": round(b["fgm"] / g, 1),
            "fga": round(b["fga"] / g, 1),
            "fg_pct": round(b["fgm"] / b["fga"] * 100, 1) if b["fga"] > 0 else None,
            "tpm": round(b["tpm"] / b["tp_g"], 1) if b["tp_g"] > 0 else None,
            "tpa": round(b["tpa"] / b["tp_g"], 1) if b["tp_g"] > 0 else None,
            "tp_pct": round(b["tpm"] / b["tpa"] * 100, 1) if b["tpa"] > 0 else None,
            "ftm": round(b["ftm"] / b["ft_g"], 1) if b["ft_g"] > 0 else None,
            "fta": round(b["fta"] / b["ft_g"], 1) if b["ft_g"] > 0 else None,
            "ft_pct": round(b["ftm"] / b["fta"] * 100, 1) if b["fta"] > 0 else None,
            "reb": round(b["reb"] / b["reb_g"], 1) if b["reb_g"] > 0 else None,
            "orb": round(b["orb"] / b["orb_g"], 1) if b["orb_g"] > 0 else None,
            "ast": round(b["ast"] / b["ast_g"], 1) if b["ast_g"] > 0 else None,
            "tov": round(b["tov"] / b["tov_g"], 1) if b["tov_g"] > 0 else None,
            "stl": round(b["stl"] / b["stl_g"], 1) if b["stl_g"] > 0 else None,
            "blk": round(b["blk"] / b["blk_g"], 1) if b["blk_g"] > 0 else None,
        }

    _LEAGUE_CACHE[lid] = compiled
    return compiled


def get_matchup_season_boxscore(lid: int, home_team: str, away_team: str) -> dict | None:
    """Return {'home': {...}, 'away': {...}} season-average boxscores if both teams have data."""
    try:
        lid_int = int(lid)
    except (TypeError, ValueError):
        return None
    table = _load_league_season_boxscores(lid_int)
    if not table:
        return None

    def _lookup(name: str):
        nk = _norm(name)
        if not nk:
            return None
        if nk in table:
            return table[nk]
        for k, v in table.items():
            if len(nk) >= 4 and (nk in k or k in nk):
                return v
        return None

    h = _lookup(home_team)
    a = _lookup(away_team)
    if not h or not a:
        return None
    return {"home": h, "away": a}
