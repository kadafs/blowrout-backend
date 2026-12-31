"""
core/basketball_filter_stats.py
==============================
Canonical empirical win-rate & ROI evaluator for every retained Basketball UI filter.

Evaluates the exact tightened filter rules (including league tier, segment, market band,
model divergence, season depth, early-season flags, and B-Index over/under drivers)
across all historically graded prediction files (`data/basketball/universal_predictions_2026-*.json`).
Automatically invoked by `build_basketball_signal_stats.py` after every grading / aggregation pass.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from core.basketball_fiba_edge import evaluate_fiba_smart_edge
from run_basketball_daily_v2 import classify_basketball_segment


def _norm_bindex_name(s: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip()


def canon_league_id(lid: Any) -> str:
    try:
        n = int(lid)
        if 11600 <= n <= 11699:
            return "116"
        if 42300 <= n <= 42399:
            return "423"
        return str(n)
    except Exception:
        return "" if lid is None else str(lid)


def _read_first_json(paths: list[Path]) -> Any:
    for p in paths:
        if p and p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
    return None


def load_filter_references(data_dir: Path, dashboard_dir: Path | None = None) -> dict[str, Any]:
    """Load league leaderboard (for tier/MAPE) and B-Index ratings cleanly."""
    dirs = [d for d in (data_dir, dashboard_dir) if d is not None]

    lb_raw = _read_first_json(
        [d / name for name in ("league_leaderboard_v2.json", "league_leaderboard.json") for d in dirs]
    )
    lb_list = (
        lb_raw.get("leaderboard", lb_raw.get("leagues", lb_raw))
        if isinstance(lb_raw, dict)
        else (lb_raw or [])
    )
    lb_by_lid: dict[Any, dict[str, Any]] = {}
    lb_by_name: dict[str, dict[str, Any]] = {}
    for x in lb_list:
        if not isinstance(x, dict):
            continue
        lid = x.get("league_id")
        if lid is not None:
            lb_by_lid[lid] = x
            lb_by_lid[str(lid)] = x
        if x.get("name"):
            lb_by_name[str(x["name"]).upper()] = x

    bidx_raw = _read_first_json([d / "fiba_trank_ratings.json" for d in dirs])
    bidx_teams = bidx_raw.get("teams", []) if isinstance(bidx_raw, dict) else (bidx_raw or [])
    b_exact: dict[str, dict[str, Any]] = {}
    b_by_lid: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for t in bidx_teams:
        if not isinstance(t, dict):
            continue
        lid = canon_league_id(t.get("league_id"))
        nk = _norm_bindex_name(t.get("team"))
        if lid and nk:
            b_exact[f"{lid}::{nk}"] = t
            b_by_lid.setdefault(lid, []).append((nk, t))

    return {
        "lb_by_lid": lb_by_lid,
        "lb_by_name": lb_by_name,
        "b_exact": b_exact,
        "b_by_lid": b_by_lid,
    }


def resolve_league_entry(p: dict[str, Any], refs: dict[str, Any]) -> dict[str, Any] | None:
    lid = p.get("league_id")
    lb_by_lid = refs["lb_by_lid"]
    if lid in lb_by_lid:
        return lb_by_lid[lid]
    if lid is not None and str(lid) in lb_by_lid:
        return lb_by_lid[str(lid)]
    nk = f"{str(p.get('country') or '').upper()} — {str(p.get('league') or '').upper()}"
    return refs["lb_by_name"].get(nk)


def resolve_league_tier(p: dict[str, Any], refs: dict[str, Any]) -> str:
    direct = p.get("league_tier")
    if direct:
        return str(direct)
    lb = resolve_league_entry(p, refs)
    return str(lb.get("league_tier")) if (lb and lb.get("league_tier")) else "UNPROVEN"


def lookup_bindex_team(refs: dict[str, Any], league_id: Any, team_name: Any) -> dict[str, Any] | None:
    if not team_name:
        return None
    lid = canon_league_id(league_id)
    nk = _norm_bindex_name(team_name)
    if not lid or not nk:
        return None
    exact_key = f"{lid}::{nk}"
    if exact_key in refs["b_exact"]:
        return refs["b_exact"][exact_key]
    lst = refs["b_by_lid"].get(lid, [])
    if len(nk) < 4:
        return None
    hits = [t for k, t in lst if len(k) >= 4 and (k in nk or nk in k)]
    return hits[0] if len(hits) == 1 else None


def _infer_bindex_pool(th: dict[str, Any], ta: dict[str, Any]) -> str:
    pool = th.get("pool") or ta.get("pool")
    if pool:
        return str(pool)
    lid = canon_league_id(th.get("league_id") if th.get("league_id") is not None else ta.get("league_id"))
    if lid in ("116", "423"):
        return "NCAA_D1"
    if lid in ("9116", "9423"):
        return "NCAA_D2"
    if lid == "12":
        return "NBA"
    return "FIBA"


def eval_pool_over_driver(th: dict[str, Any] | None, ta: dict[str, Any] | None) -> bool | None:
    if not th or not ta:
        return None
    if (th.get("games") or 0) < 5 or (ta.get("games") or 0) < 5:
        return None
    pool = _infer_bindex_pool(th, ta)
    if pool == "NCAA_D1":
        if th.get("opp_tov_pct") is None or ta.get("opp_tov_pct") is None:
            return None
        return ((float(th["opp_tov_pct"]) + float(ta["opp_tov_pct"])) / 2.0) <= 14.7
    if pool == "NCAA_D2":
        if th.get("adj_t") is None or ta.get("adj_t") is None:
            return None
        return ((float(th["adj_t"]) + float(ta["adj_t"])) / 2.0) >= 72.0
    if pool == "NBA":
        if th.get("opp_tov_pct") is None or ta.get("opp_tov_pct") is None:
            return None
        return ((float(th["opp_tov_pct"]) + float(ta["opp_tov_pct"])) / 2.0) >= 14.0
    if th.get("tov_pct") is None or ta.get("tov_pct") is None:
        return None
    return ((float(th["tov_pct"]) + float(ta["tov_pct"])) / 2.0) <= 14.3


def _new_bucket(has_roi: bool = False) -> dict[str, Any]:
    d: dict[str, Any] = {"wins": 0, "losses": 0, "pushes": 0, "total": 0, "wr": 0.0}
    if has_roi:
        d["net_units"] = 0.0
        d["roi"] = 0.0
    return d


def _init_stat() -> dict[str, Any]:
    return {
        "all": _new_bucket(has_roi=False),
        "ro": _new_bucket(has_roi=True),
        "fiba_ro": _new_bucket(has_roi=True),
        "dec_ro": _new_bucket(has_roi=True),
    }


def _record_bucket(b: dict[str, Any], won: bool | None, odd: float | None = None) -> None:
    if won is None:
        b["pushes"] += 1
        return
    if won:
        b["wins"] += 1
        if "net_units" in b and odd is not None:
            b["net_units"] += odd - 1.0
    else:
        b["losses"] += 1
        if "net_units" in b and odd is not None:
            b["net_units"] -= 1.0


def _record_stat(
    stats: dict[str, dict[str, Any]],
    key: str,
    won: bool | None,
    *,
    ro: bool = False,
    fiba: bool = False,
    dec: bool = False,
    odd: float | None = None,
) -> None:
    st = stats[key]
    _record_bucket(st["all"], won)
    if ro:
        _record_bucket(st["ro"], won, odd)
        if fiba:
            _record_bucket(st["fiba_ro"], won, odd)
        if dec:
            _record_bucket(st["dec_ro"], won, odd)


def _finalize_bucket(b: dict[str, Any]) -> None:
    tot = b["wins"] + b["losses"]
    b["total"] = tot
    b["wr"] = round(b["wins"] / tot * 100.0, 1) if tot > 0 else 0.0
    if "net_units" in b:
        b["net_units"] = round(b["net_units"], 2)
        b["roi"] = round(b["net_units"] / tot * 100.0, 1) if tot > 0 else 0.0


def _parse_valid_market(raw_mkt: Any) -> float | None:
    if raw_mkt in (None, 0, 145.5, 230.0):
        return None
    try:
        v = float(raw_mkt)
        return v if v > 40.0 else None
    except Exception:
        return None


def _extract_period_halves(p: dict[str, Any]) -> tuple[float, float, float, float] | None:
    ps = p.get("period_scores")
    periods = ps.get("periods") if isinstance(ps, dict) else None
    if not isinstance(periods, list):
        return None
    pmap = {str(x.get("label", "")).upper().strip(): x for x in periods if isinstance(x, dict)}
    try:
        if all(q in pmap for q in ("Q1", "Q2", "Q3", "Q4")):
            h1_h = float(pmap["Q1"]["home"]) + float(pmap["Q2"]["home"])
            h1_a = float(pmap["Q1"]["away"]) + float(pmap["Q2"]["away"])
            h2_h = float(pmap["Q3"]["home"]) + float(pmap["Q4"]["home"])
            h2_a = float(pmap["Q3"]["away"]) + float(pmap["Q4"]["away"])
            return h1_h, h1_a, h2_h, h2_a
        for h1_k, h2_k in (("1H", "2H"), ("H1", "H2")):
            if h1_k in pmap and h2_k in pmap:
                h1_h = float(pmap[h1_k]["home"])
                h1_a = float(pmap[h1_k]["away"])
                h2_h = float(pmap[h2_k]["home"])
                h2_a = float(pmap[h2_k]["away"])
                return h1_h, h1_a, h2_h, h2_a
    except Exception:
        return None
    return None


def _is_ncaa_d1_men(p: dict[str, Any], seg: str | None = None) -> bool:
    if seg != "NCAA_MEN":
        return False
    lg = str(p.get("league") or "").upper()
    gid = str(p.get("game_id") or "")
    try:
        lid = int(p["league_id"]) if p.get("league_id") is not None else None
    except Exception:
        lid = None
    if "DIVISION II" in lg or "D2" in lg or "DIVISION III" in lg:
        return False
    if gid.startswith("ncaa_d2_") or lid in (9116, 9423):
        return False
    return gid.startswith("ncaa_d1_") or (lid is not None and (lid == 116 or 11600 <= lid <= 11699)) or ("NCAA" in lg)


def get_mc_htft_floor(p: dict[str, Any], seg: str) -> float:
    """Return HT/FT minimum probability floor: 70% for NCAA D1 Men & Women, 75% elsewhere."""
    if seg == "WOMEN":
        return 70.0
    if _is_ncaa_d1_men(p, seg):
        return 70.0
    return 75.0


def _pick_handicap_sweet_spot(p: dict[str, Any], segment: str | None = None) -> tuple[str, float, float] | None:
    """Replicate tightened SWEET_SPOT selection over offers (`basketball_handicap_ev.py`)."""
    hev = p.get("handicap_ev")
    mc = p.get("mc_sim")
    if not isinstance(hev, dict) or not mc:
        return None
    if hev.get("consensus_warning"):
        return None
    if segment is None:
        segment, _ = classify_basketball_segment(
            p.get("country"), p.get("league"), p.get("home_team"), p.get("away_team")
        )
    if segment == "NCAA_MEN":
        return None
    main_sp = hev.get("main_spread")
    offers = hev.get("offers") or []
    cands: list[tuple[float, str, float, float]] = []
    for o in offers:
        if not isinstance(o, dict) or (o.get("book_count") or 0) < 4:
            continue
        try:
            ln = float(o["line"])
        except Exception:
            continue
        if main_sp is not None and 1.0 <= abs(ln - float(main_sp)) <= 2.5:
            continue
        for side, settle_ln, odd_r, em_r, pin_r, med_r in (
            ("HOME", ln, o.get("home_odd"), o.get("home_ev_mkt"), o.get("pin_home_odd"), o.get("median_home_odd")),
            ("AWAY", round(-ln, 1), o.get("away_odd"), o.get("away_ev_mkt"), o.get("pin_away_odd"), o.get("median_away_odd")),
        ):
            if odd_r is None or em_r is None:
                continue
            odd = float(odd_r)
            em = float(em_r)
            if not (1.45 <= odd <= 3.50 and 4.0 <= em < 7.0):
                continue
            ref_o = pin_r if pin_r is not None else med_r
            if ref_o is not None and odd > float(ref_o) * 1.10:
                continue
            if med_r is not None and odd > float(med_r) * 1.12:
                continue
            cands.append((em, side, settle_ln, odd))
    if not cands:
        return None
    cands.sort(key=lambda x: -x[0])
    _, side, settle_ln, odd = cands[0]
    return side, settle_ln, odd


def compute_filter_win_rates(
    data_dir: Path,
    dashboard_dir: Path | None = None,
    refs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute auto-updating Win-Rate & ROI stats for every active Basketball filter."""
    if refs is None:
        refs = load_filter_references(data_dir, dashboard_dir)

    filter_keys = [
        "tier_s",
        "mape_6_5",
        "mape_5_0",
        "mbet_play_under",
        "edge_15",
        "edge_close_3",
        "mc_edge_gt_12",
        "mc_close_3",
        "fiba_all_verified",
        "fiba_discord_mc",
        "fiba_extreme_15",
        "fiba_under",
        "ovr_low_tov",
        "ovr70_low_tov",
        "both_ovr_70",
        "und_60",
        "und_70",
        "mc_ge_70",
        "hcp_ev",
    ]
    stats: dict[str, dict[str, Any]] = {k: _init_stat() for k in filter_keys}

    date_map: dict[str, Path] = {}
    for f in sorted(data_dir.glob("universal_predictions_2026-*.json")):
        d = f.stem.replace("universal_predictions_", "").replace("_v2", "")
        if "_v2" in f.stem or d not in date_map:
            date_map[d] = f

    for d_str in sorted(date_map):
        try:
            raw = json.loads(date_map[d_str].read_text(encoding="utf-8"))
        except Exception:
            continue
        preds = raw.get("predictions", raw) if isinstance(raw, dict) else raw
        if not isinstance(preds, list):
            continue
        is_dec = d_str >= "2026-12-01"

        for p in preds:
            if not isinstance(p, dict):
                continue
            hs_r = p.get("home_score") if p.get("home_score") is not None else p.get("actual_home_score")
            as_r = p.get("away_score") if p.get("away_score") is not None else p.get("actual_away_score")
            if hs_r is None or as_r is None:
                continue
            try:
                hs, as_ = float(hs_r), float(as_r)
            except Exception:
                continue
            act = hs + as_

            seg, seg_label = classify_basketball_segment(
                p.get("country"), p.get("league"), p.get("home_team"), p.get("away_team")
            )
            is_fiba = seg == "FIBA_CORE"
            lt = resolve_league_tier(p, refs)
            early = bool(p.get("early_season_flag"))
            gh = int(p.get("graded_h") or 0)
            ga = int(p.get("graded_a") or 0)
            min_g = min(gh, ga)

            # 1. MC >= 70% derivative filter (HT/FT >= 70% for NCAA D1 Men & Women, >= 75% elsewhere; 2/2 Halves >= 70%)
            mc = p.get("mc_sim") if isinstance(p.get("mc_sim"), dict) else None
            halves = _extract_period_halves(p) if mc else None
            if mc and halves is not None and lt != "TIER_F" and not early:
                h1_h, h1_a, h2_h, h2_a = halves
                ht = mc.get("ht_ft_double") or {}
                p_ht_h = float(ht.get("home_ht_ft_pct") or 0.0)
                p_ht_a = float(ht.get("away_ht_ft_pct") or 0.0)
                htft_lo = get_mc_htft_floor(p, seg)
                if max(p_ht_h, p_ht_a) >= htft_lo:
                    won = (h1_h > h1_a and hs > as_) if p_ht_h >= p_ht_a else (h1_a > h1_h and as_ > hs)
                    _record_stat(stats, "mc_ge_70", won, ro=False, fiba=is_fiba, dec=is_dec)

                wb = mc.get("win_both_halves") or {}
                p_wb_h = float(wb.get("home_pct") or 0.0)
                p_wb_a = float(wb.get("away_pct") or 0.0)
                if max(p_wb_h, p_wb_a) >= 70.0:
                    won = (h1_h > h1_a and h2_h > h2_a) if p_wb_h >= p_wb_a else (h1_a > h1_h and h2_a > h2_h)
                    _record_stat(stats, "mc_ge_70", won, ro=False, fiba=is_fiba, dec=is_dec)

            # 2. Handicap +EV (4%-7% Consensus Sweet Spot, excl. NCAA_MEN & Near-Main [1.0, 2.5])
            hev_pick = _pick_handicap_sweet_spot(p, segment=seg)
            if hev_pick is not None:
                hside, sln, odd = hev_pick
                margin_diff = (hs - as_ + sln) if hside == "HOME" else (as_ - hs + sln)
                won_hcp: bool | None = None if abs(margin_diff) < 1e-6 else (margin_diff > 0.0)
                _record_stat(stats, "hcp_ev", won_hcp, ro=True, fiba=is_fiba, dec=is_dec, odd=odd)

            # 3. Full-game Market O/U filters
            mt_r = p.get("model_total")
            if mt_r is None and isinstance(p.get("model"), dict):
                mt_r = p["model"].get("total")
            mkt = _parse_valid_market(p.get("market_total"))
            if mt_r is None or mkt is None or abs(act - mkt) < 1e-9:
                continue
            mt = float(mt_r)
            oo, ou = p.get("odds_over"), p.get("odds_under")
            try:
                ro = bool(oo and ou and 1.2 < float(oo) < 5.0 and 1.2 < float(ou) < 5.0)
                oo_f = float(oo) if ro else None
                ou_f = float(ou) if ro else None
            except Exception:
                ro = False
                oo_f = ou_f = None

            over_won = act > mkt
            under_won = act < mkt

            def _record_side(key: str, side: str) -> None:
                if side == "OVER":
                    _record_stat(stats, key, over_won, ro=ro, fiba=is_fiba, dec=is_dec, odd=oo_f)
                elif side == "UNDER":
                    _record_stat(stats, key, under_won, ro=ro, fiba=is_fiba, dec=is_dec, odd=ou_f)

            edge = round(mt - mkt, 1)
            mside = "OVER" if mt > mkt else ("UNDER" if mt < mkt else None)
            adv_e = p.get("adv_edge")
            if adv_e is None and p.get("adv_total") is not None:
                adv_e = round(float(p["adv_total"]) - mkt, 1)
            srs_e = p.get("srs_edge")
            if srs_e is None and p.get("srs_total") is not None:
                srs_e = round(float(p["srs_total"]) - mkt, 1)
            div = p.get("model_divergence")
            if div is None and p.get("adv_total") is not None and p.get("srs_total") is not None:
                div = round(abs(float(p["adv_total"]) - float(p["srs_total"])), 1)
            agr = p.get("model_agreement") or ""
            if not agr and adv_e is not None and srs_e is not None:
                agr = (
                    "CONFIRMED_UNDER"
                    if (adv_e < 0 and srs_e < 0)
                    else ("CONFIRMED_OVER" if (adv_e > 0 and srs_e > 0) else "DISCORDANT")
                )

            lb = resolve_league_entry(p, refs)
            is_adv = "ADVANCED" in str(p.get("model_architecture") or "")
            t_st = (lb.get("adv") if is_adv else lb.get("srs")) if lb else None
            mape = t_st.get("mape") if t_st and (t_st.get("graded_totals") or 0) > 0 else None

            # Edge Tier: TIER_S
            if lt == "TIER_S" and seg != "ASIA" and abs(edge) >= 3.0 and not (165.0 <= mkt < 175.0) and mside:
                _record_side("tier_s", mside)

            # League MAPE <= 6.5% / <= 5.0% (OVER side, !WOMEN, Mkt < 175)
            if mape is not None and seg != "WOMEN" and mkt < 175.0 and mt > mkt:
                if float(mape) <= 6.5:
                    _record_side("mape_6_5", "OVER")
                if float(mape) <= 5.0:
                    _record_side("mape_5_0", "OVER")

            # MBET: PLAY UNDER
            mbet = float(p.get("mbet_threshold") or 6.5)
            dec = str(p.get("decision") or "")
            conf = str(p.get("confidence") or "")
            is_high_edge = abs(mt - mkt) >= (mbet + 1.5) or conf == "HIGH"
            is_play_under = mkt > 50.0 and is_high_edge and (dec == "PLAY UNDER" or (mkt - mt) >= (mbet + 1.5))
            if (
                is_play_under
                and seg not in ("WOMEN", "NCAA_MEN")
                and mkt >= 155.0
                and not early
                and lt in ("TIER_S", "TIER_A", "TIER_B")
                and (div is None or float(div) <= 4.0)
            ):
                _record_side("mbet_play_under", "UNDER")

            # Normal Edge >= 15.0 & Close <= 3.0
            if (
                abs(edge) >= 15.0
                and lt != "TIER_F"
                and not (145.0 <= mkt < 155.0)
                and min_g >= 3
                and agr != "CONFIRMED_OVER"
                and (div is None or float(div) <= 4.0)
                and mside
            ):
                _record_side("edge_15", mside)
            if abs(edge) <= 3.0 and mside:
                _record_side("edge_close_3", mside)

            # MC Edge > 12.0 & Close <= 3.0
            mc_tot = float(mc["mc_total"]) if mc and mc.get("mc_total") is not None else None
            mc_diff = round(mc_tot - mkt, 1) if mc_tot is not None else None
            if mc_diff is not None and abs(mc_diff) > 12.0 and not early and (div is None or float(div) <= 4.0):
                _record_side("mc_edge_gt_12", "OVER" if mc_diff > 0 else "UNDER")
            if mc_diff is not None and abs(mc_diff) <= 3.0 and mc_diff != 0.0:
                _record_side("mc_close_3", "OVER" if mc_diff > 0 else "UNDER")

            # FIBA Smart Edge
            if is_fiba:
                fiba_se = evaluate_fiba_smart_edge(
                    market_total=mkt,
                    model_total=mt,
                    adv_edge=adv_e,
                    srs_edge=srs_e,
                    model_agreement=agr,
                    model_divergence=float(div) if div is not None else None,
                    mc_sim=mc,
                    segment_label=seg_label,
                    league_tier=lt,
                    graded_h=gh,
                    graded_a=ga,
                )
                if fiba_se:
                    _record_side("fiba_all_verified", fiba_se["signal"])
                    if fiba_se["trigger"] == "FIBA_DISCORDANT_MC_UNDER":
                        _record_side("fiba_discord_mc", "UNDER")
                    elif fiba_se["trigger"] == "FIBA_EXTREME_EDGE_15":
                        _record_side("fiba_extreme_15", fiba_se["signal"])
                    if fiba_se["signal"] == "UNDER":
                        _record_side("fiba_under", "UNDER")

            # B-Index Over / Under Filters
            th = lookup_bindex_team(refs, p.get("league_id"), p.get("home_team"))
            ta = lookup_bindex_team(refs, p.get("league_id"), p.get("away_team"))
            if th and ta and (th.get("games") or 0) >= 5 and (ta.get("games") or 0) >= 5:
                if th.get("over_score") is not None and ta.get("over_score") is not None:
                    min_ovr = min(float(th["over_score"]), float(ta["over_score"]))
                    drv = eval_pool_over_driver(th, ta)
                    ovr_ok = seg != "NCAA_MEN" and mkt >= 155.0 and not early and min_g >= 3 and lt != "TIER_F"
                    if ovr_ok:
                        if drv and min_ovr >= 60.0:
                            _record_side("ovr_low_tov", "OVER")
                        if drv and min_ovr >= 70.0:
                            _record_side("ovr70_low_tov", "OVER")
                        if min_ovr >= 70.0 and not (is_fiba and not drv and edge >= 0.0):
                            _record_side("both_ovr_70", "OVER")

                if th.get("under_score") is not None and ta.get("under_score") is not None:
                    min_und = min(float(th["under_score"]), float(ta["under_score"]))
                    und_ok = (
                        lt != "TIER_S"
                        and seg not in ("NCAA_MEN", "NBA_MEN")
                        and not (min_und < 73.0 and mkt < 150.0)
                    )
                    if und_ok:
                        if min_und >= 60.0:
                            _record_side("und_60", "UNDER")
                        if min_und >= 70.0:
                            _record_side("und_70", "UNDER")

    filters_out: dict[str, Any] = {}
    for k, st in stats.items():
        for bk in ("all", "ro", "fiba_ro", "dec_ro"):
            _finalize_bucket(st[bk])
        use_all = k == "mc_ge_70" or st["ro"]["total"] < 10
        primary = st["all"] if use_all else st["ro"]
        scope = "ALL" if use_all else "RO"
        filters_out[k] = {
            **st,
            "display_wr": primary["wr"],
            "display_roi": st["ro"]["roi"] if st["ro"]["total"] > 0 else None,
            "display_scope": scope,
            "display_record": f"{primary['wins']}-{primary['losses']}",
        }

    return {
        "updated_at": datetime.now().isoformat(),
        "filters": filters_out,
    }
