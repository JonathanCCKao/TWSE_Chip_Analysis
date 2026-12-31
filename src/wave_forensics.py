"""
Weekly Big-Wave Chip Forensics & Pattern Learning Engine (`src/wave_forensics.py`)
================================================================================
Automatically dissects the Top-K sustained rallies and selloffs each week
(Saturday `run_screener.py`) to uncover:
  1. Pre-wave pioneer brokers (who positioned / escaped 5-10D before ignition)
  2. In-wave persistent operators (high-purity multi-day buyers/sellers, geo links)
  3. Root-cause chip drivers (ETF distortion/removal, CB arbitrage, SPO pressure,
     margin-syndicate lockup, foreign/trust wave flow)
  4. Review-only candidate broker proposals aggregated in Monthly Health Check
     Pillar 6 (`pending_user_approval` — NEVER auto-mutates `custom_key_brokers.json`).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.cb_tracker import evaluate_cb_context, fetch_active_cb_map_with_status
from src.chip_events import evaluate_stock_chip_events, load_etf_announcement_events
from src.collector import (
    fetch_historical_range_brokers,
    fetch_institutional_investors,
    fetch_margin_trading,
)
from src.etf_pool import compute_etf_constituent_diffs
from src.etf_rebalance_guard import evaluate_etf_rebalance_distortion
from src.geo_broker import get_company_city, is_geo_broker
from src.tdcc_protection import evaluate_tdcc_52w_lifecycle, evaluate_tdcc_protection
from src.whale_intent import detect_whale_intent

TW_TZ = timezone(timedelta(hours=8))
logger = logging.getLogger(__name__)

DEFAULT_WAVE_DIR = Path("reports/wave_forensics")


def _load_day_traders(tags_path: str = "data/broker_tags.json") -> List[str]:
    p = Path(tags_path)
    if not p.exists():
        return []
    try:
        return list(json.loads(p.read_text(encoding="utf-8")).get("day_traders") or [])
    except Exception:
        return []


def _is_dt(bname: str, day_traders: List[str]) -> bool:
    return bool(bname) and any(dt and dt in bname for dt in day_traders)


def _date_str(idx_val: Any) -> str:
    if hasattr(idx_val, "strftime"):
        return idx_val.strftime("%Y-%m-%d")
    return str(idx_val)[:10]


def _broker_row_stats(row: Dict[str, Any], side: str) -> Dict[str, Any]:
    name = str(row.get("broker_name") or row.get("name") or "").strip()
    buy = float(row.get("buy_shares") or 0.0)
    sell = float(row.get("sell_shares") or 0.0)
    net = abs(int(round(float(row.get("net_shares") or 0.0))))
    tot = buy + sell
    if side == "sell":
        purity = round((sell / tot) * 100.0, 1) if tot > 0 else (100.0 if net > 0 else 0.0)
    else:
        purity = round((buy / tot) * 100.0, 1) if tot > 0 else (100.0 if net > 0 else 0.0)
    return {
        "broker_name": name,
        "net_shares": net,
        "buy_shares": int(round(buy)),
        "sell_shares": int(round(sell)),
        "purity_pct": purity,
    }


def select_big_wave_movers(
    universe: Dict[str, Dict[str, Any]],
    ohlcv_map: Dict[str, Any],
    top_k: int = 3,
    min_20d_vol: float = 300.0,
) -> Dict[str, List[Dict[str, Any]]]:
    """Select Top-K biggest sustained rallies and selloffs from the weekly universe."""
    rallies: List[Dict[str, Any]] = []
    selloffs: List[Dict[str, Any]] = []

    for sid, meta in (universe or {}).items():
        df = (ohlcv_map or {}).get(sid)
        if df is None or len(df) < 25:
            continue
        closes = df["Close"].astype(float)
        vols_lots = df["Volume"].astype(float) / 1000.0
        vol_20d = float(vols_lots.tail(20).mean())
        if vol_20d < min_20d_vol:
            continue

        c_now = float(closes.iloc[-1])
        c_5 = float(closes.iloc[-6]) if len(closes) >= 6 else c_now
        c_10 = float(closes.iloc[-11]) if len(closes) >= 11 else c_now
        c_20 = float(closes.iloc[-21]) if len(closes) >= 21 else c_now
        if c_now <= 0 or c_5 <= 0 or c_10 <= 0 or c_20 <= 0:
            continue

        ret_5d = round((c_now / c_5 - 1.0) * 100.0, 2)
        ret_10d = round((c_now / c_10 - 1.0) * 100.0, 2)
        ret_20d = round((c_now / c_20 - 1.0) * 100.0, 2)
        ma20 = round(float(closes.rolling(20).mean().iloc[-1]), 2)

        is_rally = (ret_20d >= 15.0 or ret_10d >= 12.0 or ret_5d >= 10.0)
        is_selloff = (ret_20d <= -15.0 or ret_10d <= -12.0 or ret_5d <= -10.0)
        if not (is_rally or is_selloff):
            continue

        if is_rally and (not is_selloff or ret_20d >= abs(ret_10d)):
            direction = "rally"
            if ret_20d >= 15.0:
                win_days, wave_ret, start_idx = 20, ret_20d, len(df) - 21
            elif ret_10d >= 12.0:
                win_days, wave_ret, start_idx = 10, ret_10d, len(df) - 11
            else:
                win_days, wave_ret, start_idx = 5, ret_5d, len(df) - 6
        else:
            direction = "selloff"
            if ret_20d <= -15.0:
                win_days, wave_ret, start_idx = 20, ret_20d, len(df) - 21
            elif ret_10d <= -12.0:
                win_days, wave_ret, start_idx = 10, ret_10d, len(df) - 11
            else:
                win_days, wave_ret, start_idx = 5, ret_5d, len(df) - 6

        start_idx = max(0, start_idx)
        pre_idx = max(0, start_idx - 10)
        item = {
            "stock_id": str(sid),
            "stock_name": str(meta.get("stock_name") or sid),
            "etfs": list(meta.get("etfs") or []),
            "direction": direction,
            "window_days": win_days,
            "wave_ret_pct": wave_ret,
            "ret_5d": ret_5d,
            "ret_10d": ret_10d,
            "ret_20d": ret_20d,
            "price": round(c_now, 2),
            "ma20": ma20,
            "vol_20d_avg": round(vol_20d, 0),
            "wave_start_date": _date_str(df.index[start_idx]),
            "wave_end_date": _date_str(df.index[-1]),
            "pre_start_date": _date_str(df.index[pre_idx]),
        }
        if direction == "rally":
            rallies.append(item)
        else:
            selloffs.append(item)

    rallies.sort(key=lambda x: x["wave_ret_pct"], reverse=True)
    selloffs.sort(key=lambda x: x["wave_ret_pct"])
    return {"rallies": rallies[:top_k], "selloffs": selloffs[:top_k]}


def _classify_wave_pattern(
    direction: str,
    persistent_brokers: List[Dict[str, Any]],
    margin_data: Optional[Dict[str, Any]],
    inst_data: Optional[Dict[str, Any]],
    etf_dist: Optional[Dict[str, Any]],
    chip_events: Optional[Dict[str, Any]],
    cb_ctx: Optional[Dict[str, Any]],
    whale_res: Optional[Dict[str, Any]],
) -> Tuple[List[str], str]:
    tags: List[str] = []
    m = margin_data or {}
    inst = inst_data or {}
    ce = chip_events or {}
    cb = cb_ctx or {}

    m_5d = int(m.get("margin_diff_5d") or 0)
    f_5d = int(inst.get("foreign_5d", inst.get("foreign_buy_net", inst.get("foreign_net"))) or 0)
    t_5d = int(inst.get("trust_5d", inst.get("investment_trust_net", inst.get("trust_net"))) or 0)

    if (etf_dist or {}).get("is_distorted"):
        tags.append("⚠️ETF換股失真")
    if ce.get("etf_removed_or_exiting"):
        tags.append("🚫ETF剔除賣壓")
    if cb.get("status_code") == "arbitrage_pressure":
        tags.append("🎫CB套利壓盤")
    if (ce.get("spo") or {}).get("is_sell_pressure_guard"):
        tags.append("💸現增賣壓")
    if (whale_res or {}).get("detected"):
        tags.append(str(whale_res["badge"]))

    if direction == "rally":
        if m_5d >= 500 and "🚗主力借資鎖倉" not in tags:
            tags.append("📈融資同步推升")
        elif m_5d <= -300:
            tags.append("🔥資減主力拉抬")
        if f_5d >= 1500:
            tags.append("🏛️外資波段主導")
        elif t_5d >= 1500:
            tags.append("🏦投信主導")
    else:
        if f_5d <= -1500 or t_5d <= -1500:
            tags.append("💥法人倒貨")
        if m_5d >= 500:
            tags.append("⚠️散戶接刀")
        elif m_5d <= -500:
            tags.append("🩸融資殺多清洗")

    if any(b.get("is_geo") for b in persistent_brokers):
        tags.append("🏠地緣實戶主導")
    if not tags:
        tags.append("🔄主力波段換手")
    return tags, " · ".join(tags[:3])


def _analyze_pre_wave_tdcc(
    hist_52w: List[Dict[str, Any]],
    wave_start_date: str,
    direction: str,
) -> Dict[str, Any]:
    """
    Zero-lookahead pre-wave TDCC major-vs-retail-vs-price pattern detector.
    Strictly slices `week_date <= wave_start_date` before running `evaluate_tdcc_52w_lifecycle`.
    """
    empty: Dict[str, Any] = {
        "available": False,
        "wave_start_date": str(wave_start_date or ""),
        "pre_week_date": "",
        "pre_stage_code": "unknown",
        "pre_stage_badge": "—",
        "pre_o400_4w": None,
        "pre_o400_12w": None,
        "pre_o400_pos_52w": None,
        "pre_holders_4w_pct": None,
        "pre_holders_12w_pct": None,
        "pre_price_12w_pct": None,
        "pre_price_pos_52w": None,
        "now_stage_code": "unknown",
        "now_stage_badge": "—",
        "lead_tag": "—",
        "hit_expected": False,
    }
    if not hist_52w:
        return empty

    now_lc = evaluate_tdcc_52w_lifecycle(hist_52w)
    cutoff = str(wave_start_date or "").strip()
    pre_hist = (
        [h for h in hist_52w if str(h.get("week_date") or h.get("date") or "") <= cutoff]
        if cutoff
        else list(hist_52w)
    )
    pre_lc = evaluate_tdcc_52w_lifecycle(pre_hist)
    if not pre_lc.get("available"):
        out = dict(empty)
        out["now_stage_code"] = str(now_lc.get("lifecycle_code") or "unknown")
        out["now_stage_badge"] = str(now_lc.get("lifecycle_badge") or "—")
        return out

    code = str(pre_lc.get("lifecycle_code") or "neutral")
    o4_4w = float(pre_lc.get("o400_4w") or 0.0)
    h_4w = float(pre_lc.get("holders_4w_pct") or 0.0)

    if direction == "rally":
        if code == "stealth_accumulation":
            lead_tag, hit_expected = "🐟 潛伏吸籌前兆命中", True
        elif code == "locked_markup":
            lead_tag, hit_expected = "🚀 鎖碼續攻型", True
        elif o4_4w >= 0.5 and h_4w <= -1.0:
            lead_tag, hit_expected = "📈 4W大戶先偷買", True
        else:
            lead_tag, hit_expected = "⚡ 無集保前兆（突發／題材驅動）", False
    else:
        if code == "top_divergence":
            lead_tag, hit_expected = "🚨 高檔背離逃命前兆命中", True
        elif code == "bear_distribution":
            lead_tag, hit_expected = "🧊 空頭派發延續型", True
        elif o4_4w <= -0.5 and h_4w >= 2.0:
            lead_tag, hit_expected = "📉 4W大戶先鬆動", True
        else:
            lead_tag, hit_expected = "⚡ 無集保前兆（突發／消息面殺盤）", False

    return {
        "available": True,
        "wave_start_date": cutoff,
        "pre_week_date": str(pre_lc.get("week_date") or ""),
        "pre_stage_code": code,
        "pre_stage_badge": str(pre_lc.get("lifecycle_badge") or "—"),
        "pre_o400_4w": pre_lc.get("o400_4w"),
        "pre_o400_12w": pre_lc.get("o400_12w"),
        "pre_o400_pos_52w": pre_lc.get("o400_pos_52w"),
        "pre_holders_4w_pct": pre_lc.get("holders_4w_pct"),
        "pre_holders_12w_pct": pre_lc.get("holders_12w_pct"),
        "pre_price_12w_pct": pre_lc.get("price_12w_pct"),
        "pre_price_pos_52w": pre_lc.get("price_pos_52w"),
        "now_stage_code": str(now_lc.get("lifecycle_code") or "unknown"),
        "now_stage_badge": str(now_lc.get("lifecycle_badge") or "—"),
        "lead_tag": lead_tag,
        "hit_expected": hit_expected,
    }


def analyze_wave_movers(
    db: Any,
    movers: Dict[str, List[Dict[str, Any]]],
    ref_date: str = "",
    cb_map: Optional[Dict[str, Any]] = None,
    spo_map: Optional[Dict[str, Any]] = None,
    etf_diffs_map: Optional[Dict[str, Any]] = None,
    ann_events: Optional[List[Dict[str, Any]]] = None,
    tags_path: str = "data/broker_tags.json",
) -> Dict[str, Any]:
    """Dissect pre-wave pioneers, persistent wave operators, and chip drivers for each mover."""
    day_traders = _load_day_traders(tags_path)
    if cb_map is None:
        try:
            cb_map, _ = fetch_active_cb_map_with_status()
        except Exception:
            cb_map = {}
    if etf_diffs_map is None and db is not None:
        try:
            etf_diffs_map = compute_etf_constituent_diffs(db)
        except Exception:
            etf_diffs_map = {}
    if ann_events is None:
        try:
            ann_events = load_etf_announcement_events()
        except Exception:
            ann_events = []

    out_rallies: List[Dict[str, Any]] = []
    out_selloffs: List[Dict[str, Any]] = []
    proposals: List[Dict[str, Any]] = []

    for bucket_key, target_list in (("rallies", out_rallies), ("selloffs", out_selloffs)):
        for mv in (movers or {}).get(bucket_key, []):
            sid = mv["stock_id"]
            direction = mv["direction"]
            price = float(mv.get("price") or 0.0)
            company_city = get_company_city(sid)

            pre_res: Dict[str, Any] = {}
            wave_res: Dict[str, Any] = {}
            try:
                pre_res = fetch_historical_range_brokers(sid, mv["pre_start_date"], mv["wave_start_date"]) or {}
            except Exception as exc:
                logger.debug(f"[WaveForensics] 前波段分點略過 ({sid}): {exc}")
            try:
                wave_res = fetch_historical_range_brokers(sid, mv["wave_start_date"], mv["wave_end_date"]) or {}
            except Exception as exc:
                logger.debug(f"[WaveForensics] 波段中分點略過 ({sid}): {exc}")

            m_data: Optional[Dict[str, Any]] = None
            inst_data: Optional[Dict[str, Any]] = None
            try:
                m_data = fetch_margin_trading(sid)
            except Exception:
                pass
            try:
                inst_data = fetch_institutional_investors(sid)
            except Exception:
                pass

            tdcc_hist = db.get_tdcc_weekly_history(sid, limit=28) if (db is not None and hasattr(db, "get_tdcc_weekly_history")) else []
            tdcc_52w_hist: List[Dict[str, Any]] = []
            if db is not None and hasattr(db, "get_tdcc_weekly_history"):
                try:
                    tdcc_52w_hist = db.get_tdcc_weekly_history(sid, limit=56, include_52w_only=True)
                except TypeError:
                    tdcc_52w_hist = db.get_tdcc_weekly_history(sid, limit=56)
            tdcc_pre_wave = _analyze_pre_wave_tdcc(tdcc_52w_hist, mv["wave_start_date"], direction)
            tdcc_diag = evaluate_tdcc_protection(tdcc_hist, ref_price=price) if tdcc_hist else {}
            has_cb = sid in (cb_map or {})
            cb_ctx = {}
            if has_cb:
                try:
                    cb_ctx = evaluate_cb_context(sid, current_price=price, margin_data=m_data, cb_map=cb_map)
                except Exception:
                    cb_ctx = {}
            etf_dist = evaluate_etf_rebalance_distortion(
                sid, tdcc_hist=tdcc_hist[-6:], inst_data=inst_data, margin_data=m_data, has_cb=has_cb, ref_date=ref_date
            )
            try:
                ce = evaluate_stock_chip_events(
                    db, sid, current_price=price, trade_date=ref_date,
                    cb_ctx=cb_ctx, etf_distortion=etf_dist, spo_map=spo_map,
                    etf_diffs_map=etf_diffs_map, announcement_events=ann_events,
                )
            except Exception:
                ce = {}

            pre_side_key = "top_buyers" if direction == "rally" else "top_sellers"
            wave_side_key = "top_buyers" if direction == "rally" else "top_sellers"
            counter_side_key = "top_sellers" if direction == "rally" else "top_buyers"
            stat_side = "buy" if direction == "rally" else "sell"

            pre_raw = [b for b in (pre_res.get(pre_side_key) or [])[:5] if not _is_dt(str(b.get("broker_name") or ""), day_traders)]
            wave_raw = [b for b in (wave_res.get(wave_side_key) or [])[:8] if not _is_dt(str(b.get("broker_name") or ""), day_traders)]
            counter_raw = [b for b in (wave_res.get(counter_side_key) or [])[:3]]

            pre_names = {str(b.get("broker_name") or "").strip() for b in pre_raw}
            wave_names = {str(b.get("broker_name") or "").strip() for b in wave_raw}

            persistent: List[Dict[str, Any]] = []
            for r in wave_raw:
                st = _broker_row_stats(r, stat_side)
                if st["broker_name"] and st["net_shares"] > 0 and st["purity_pct"] >= 65.0:
                    st["is_geo"] = bool(company_city and is_geo_broker(company_city, st["broker_name"]))
                    st["is_pioneer"] = st["broker_name"] in pre_names
                    persistent.append(st)
                    if len(persistent) >= 3:
                        break

            pioneers: List[Dict[str, Any]] = []
            for r in pre_raw:
                st = _broker_row_stats(r, stat_side)
                if st["broker_name"] and st["net_shares"] > 0 and (st["broker_name"] in wave_names or st["purity_pct"] >= 75.0):
                    st["continued_in_wave"] = st["broker_name"] in wave_names
                    pioneers.append(st)
                    if len(pioneers) >= 2:
                        break

            counters: List[Dict[str, Any]] = []
            c_stat_side = "sell" if direction == "rally" else "buy"
            for r in counter_raw:
                st = _broker_row_stats(r, c_stat_side)
                if st["broker_name"] and st["net_shares"] > 0:
                    if direction == "rally" or st["purity_pct"] >= 70.0:
                        counters.append(st)
                        if len(counters) >= 2:
                            break

            wi_res = detect_whale_intent(
                stock_id=sid,
                close=price,
                vwap_5d=float(wave_res.get("vwap_buy_cost") or 0.0),
                ma20=float(mv.get("ma20") or 0.0),
                top_buyers_5d=wave_res.get("top_buyers") or [],
                top_sellers_5d=wave_res.get("top_sellers") or [],
                margin_data=m_data,
                inst_data=inst_data,
                tdcc_diag=tdcc_diag,
                etf_distortion=etf_dist,
                chip_events=ce,
                cb_summary=cb_ctx,
                day_traders=day_traders,
            )
            driver_tags, pattern_label = _classify_wave_pattern(
                direction, persistent, m_data, inst_data, etf_dist, ce, cb_ctx, wi_res
            )

            stock_props: List[Dict[str, Any]] = []
            for pb in persistent:
                val_ntd = pb["net_shares"] * price * 1000.0 if price > 0 else 0.0
                if pb["purity_pct"] >= 75.0 and (pb["net_shares"] >= 200 or val_ntd >= 20_000_000.0):
                    prop = {
                        "stock_id": sid,
                        "stock_name": mv["stock_name"],
                        "broker_name": pb["broker_name"],
                        "direction": direction,
                        "suggested_role": "swing_accum" if direction == "rally" else "cb_counter",
                        "net_shares": pb["net_shares"],
                        "purity_pct": pb["purity_pct"],
                        "is_pioneer": bool(pb.get("is_pioneer")),
                        "is_geo": bool(pb.get("is_geo")),
                        "wave_ret_pct": mv["wave_ret_pct"],
                        "pattern_label": pattern_label,
                        "review_status": "pending_user_approval",
                    }
                    stock_props.append(prop)
                    proposals.append(prop)

            target_list.append({
                **mv,
                "company_city": company_city,
                "driver_tags": driver_tags,
                "pattern_label": pattern_label,
                "pioneer_brokers": pioneers,
                "persistent_brokers": persistent,
                "counter_brokers": counters,
                "broker_proposals": stock_props,
                "tdcc_pre_wave": tdcc_pre_wave,
            })

    return {
        "generated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M"),
        "ref_date": ref_date or datetime.now(TW_TZ).strftime("%Y-%m-%d"),
        "rallies": out_rallies,
        "selloffs": out_selloffs,
        "broker_proposals": proposals,
    }


def save_wave_forensics_report(
    report: Dict[str, Any],
    date_tag: str,
    out_dir: Path = DEFAULT_WAVE_DIR,
) -> Path:
    """Persist public weekly wave forensics snapshot (dated + latest pointer, zero PII)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    dated_path = out_dir / f"wave_forensics_{date_tag}.json"
    latest_path = out_dir / "latest_wave_forensics.json"
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    dated_path.write_text(payload, encoding="utf-8")
    latest_path.write_text(payload, encoding="utf-8")
    return dated_path


def _load_registered_brokers(root: Path) -> set:
    cfg = root / "data" / "custom_key_brokers.json"
    registered = set()
    if not cfg.exists():
        return registered
    try:
        raw = json.loads(cfg.read_text(encoding="utf-8"))
        for sid, entry in (raw or {}).items():
            if not isinstance(entry, dict):
                continue
            for b in entry.get("brokers") or []:
                bn = str(b.get("broker_name") or "").strip()
                if bn:
                    registered.add((str(sid), bn))
    except Exception:
        pass
    return registered


def summarize_monthly_wave_learnings(root: Path = Path("."), lookback_days: int = 35) -> Dict[str, Any]:
    """Build Monthly Health Check Pillar 6 summarizing recurring wave patterns & broker proposals."""
    wf_dir = root / "reports" / "wave_forensics"
    files = sorted(wf_dir.glob("wave_forensics_*.json")) if wf_dir.exists() else []
    if not files:
        return {
            "name": "6. 大波段主力覆盤與模式學習匯總",
            "status": "PASS",
            "summary": "尚無週報覆盤快照（將於下次週六 10:00 run_screener.py 首次產出）",
            "details": ["reports/wave_forensics/ 尚未產生資料；不影響其他健檢項目。"],
            "candidate_proposals": [],
        }

    cutoff = (datetime.now(TW_TZ) - timedelta(days=lookback_days)).strftime("%Y%m%d")
    recent_files = [f for f in files if f.stem.replace("wave_forensics_", "") >= cutoff]
    if not recent_files:
        recent_files = files[-4:]

    registered = _load_registered_brokers(root)
    pattern_counts: Dict[str, int] = {}
    agg: Dict[Tuple[str, str], Dict[str, Any]] = {}
    total_cases = 0
    rally_eval = 0
    rally_hits = 0
    selloff_eval = 0
    selloff_hits = 0
    stage_dir_counts: Dict[str, Dict[str, int]] = {}

    for fp in recent_files:
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        for side_k in ("rallies", "selloffs"):
            for item in data.get(side_k) or []:
                total_cases += 1
                for tg in item.get("driver_tags") or []:
                    pattern_counts[tg] = pattern_counts.get(tg, 0) + 1
                tpw = item.get("tdcc_pre_wave") or {}
                if tpw.get("available"):
                    scode = str(tpw.get("pre_stage_code") or "neutral")
                    sd = stage_dir_counts.setdefault(scode, {"rallies": 0, "selloffs": 0})
                    if side_k == "rallies":
                        rally_eval += 1
                        sd["rallies"] += 1
                        if tpw.get("hit_expected"):
                            rally_hits += 1
                    else:
                        selloff_eval += 1
                        sd["selloffs"] += 1
                        if tpw.get("hit_expected"):
                            selloff_hits += 1
        for prop in data.get("broker_proposals") or []:
            key = (str(prop.get("stock_id") or ""), str(prop.get("broker_name") or ""))
            if not key[0] or not key[1] or key in registered:
                continue
            rec = agg.setdefault(
                key,
                {
                    "stock_id": key[0],
                    "stock_name": str(prop.get("stock_name") or key[0]),
                    "broker_name": key[1],
                    "suggested_role": str(prop.get("suggested_role") or "swing_accum"),
                    "appearances": 0,
                    "pioneer_hits": 0,
                    "purity_sum": 0.0,
                    "total_lots": 0,
                    "review_status": "pending_user_approval",
                },
            )
            rec["appearances"] += 1
            if prop.get("is_pioneer"):
                rec["pioneer_hits"] += 1
            rec["purity_sum"] += float(prop.get("purity_pct") or 0.0)
            rec["total_lots"] += int(prop.get("net_shares") or 0)

    ranked_props: List[Dict[str, Any]] = []
    for rec in agg.values():
        avg_p = round(rec["purity_sum"] / max(1, rec["appearances"]), 1)
        ranked_props.append({
            "stock_id": rec["stock_id"],
            "stock_name": rec["stock_name"],
            "broker_name": rec["broker_name"],
            "suggested_role": rec["suggested_role"],
            "appearances": rec["appearances"],
            "pioneer_hits": rec["pioneer_hits"],
            "avg_purity_pct": avg_p,
            "total_lots": rec["total_lots"],
            "review_status": "pending_user_approval",
        })
    ranked_props.sort(
        key=lambda x: (x["appearances"], x["pioneer_hits"], x["avg_purity_pct"], x["total_lots"]),
        reverse=True,
    )
    by_stage_stats: Dict[str, Dict[str, Any]] = {}
    for scode, counts in stage_dir_counts.items():
        tot_s = counts["rallies"] + counts["selloffs"]
        by_stage_stats[scode] = {
            "rallies": counts["rallies"],
            "selloffs": counts["selloffs"],
            "total": tot_s,
            "rally_precision_pct": round(counts["rallies"] / tot_s * 100.0, 1) if tot_s > 0 else 0.0,
            "selloff_precision_pct": round(counts["selloffs"] / tot_s * 100.0, 1) if tot_s > 0 else 0.0,
        }
    tdcc_pattern_stats: Dict[str, Any] = {
        "rally_eval": rally_eval,
        "rally_hits": rally_hits,
        "rally_hit_rate_pct": round(rally_hits / rally_eval * 100.0, 1) if rally_eval > 0 else 0.0,
        "selloff_eval": selloff_eval,
        "selloff_hits": selloff_hits,
        "selloff_hit_rate_pct": round(selloff_hits / selloff_eval * 100.0, 1) if selloff_eval > 0 else 0.0,
        "by_stage": by_stage_stats,
    }

    top_patterns = sorted(pattern_counts.items(), key=lambda x: x[1], reverse=True)[:5]
    details: List[str] = [f"累計覆盤 {len(recent_files)} 期 / {total_cases} 檔次大波段案例"]
    if rally_eval or selloff_eval:
        details.append(
            f"集保前兆命中率：大漲 {rally_hits}/{rally_eval} ({tdcc_pattern_stats['rally_hit_rate_pct']:.1f}%)｜"
            f"大跌 {selloff_hits}/{selloff_eval} ({tdcc_pattern_stats['selloff_hit_rate_pct']:.1f}%)"
        )
    if by_stage_stats:
        top_st = sorted(by_stage_stats.items(), key=lambda kv: kv[1]["total"], reverse=True)[:4]
        details.append(
            "高預測率階段分布：" + "、".join(
                f"{k}(漲{v['rallies']}/跌{v['selloffs']})" for k, v in top_st
            )
        )
    if top_patterns:
        details.append("高頻驅動模式：" + "、".join(f"{k}({v}次)" for k, v in top_patterns))
    for pr in ranked_props[:6]:
        pio_txt = f"・先知{pr['pioneer_hits']}次" if pr["pioneer_hits"] else ""
        details.append(
            f"建議審核 [{pr['stock_id']} {pr['stock_name']}] {pr['broker_name']} "
            f"({pr['suggested_role']}｜出現{pr['appearances']}期・均純度{pr['avg_purity_pct']}%{pio_txt}・累計{pr['total_lots']:,}張)"
        )
    if not ranked_props:
        details.append("本月暫無未追蹤之高純度新分點提案。")

    return {
        "name": "6. 大波段主力覆盤與模式學習匯總",
        "status": "PASS",
        "summary": f"覆盤 {len(recent_files)} 期 / {total_cases} 案例｜待審核新分點提案 {len(ranked_props)} 筆",
        "details": details,
        "candidate_proposals": ranked_props[:10],
        "tdcc_pattern_stats": tdcc_pattern_stats,
    }
