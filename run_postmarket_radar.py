"""
Unified 4-Tier Post-Market Chip Radar (Night-Mode LINE Flex Carousel)
=====================================================================
Upgrades the 21:45 post-market LINE push from single-stock 9933 to the unified
4-tier watchlist (Tier 1 Holdings > Tier 2 Focus > Tier 3 Elite Top 2 > Tier 4 Screener Top 2).

Data Strategy (Zero Duplicate Scraping):
- Primary source: `reports/latest_daily_radar.json` exported directly by `run_agent.py`
  after computing all chips, brokers, CB, SPO, ETF events, and custom key brokers.
- Cold-start / missing-stock fallback: lightweight live fetch of institutional investors,
  margin trading, CB, chip events, and local DB 1D top buyer/seller (transparently marked).
- Strict privacy: NEVER includes `lots`, `cost`, or private notes.
- Funnel UX: Night-mode 2-card Flex Carousel (`size: "mega"`), 30-second traffic-light scan,
  every stock block tappable to open its full HTML daily report on GitHub Pages.
"""

from __future__ import annotations

import argparse
import datetime
import json
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_PROJECT_ROOT = Path(__file__).resolve().parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from src.cb_tracker import evaluate_cb_context
from src.chip_events import (
    evaluate_stock_chip_events,
    fetch_spo_events_map,
    load_etf_announcement_events,
)
from src.collector import (
    classify_margin_5d_signal,
    fetch_institutional_investors,
    fetch_latest_trade_date,
    fetch_margin_trading,
)
from src.dynamic_watchlist import (
    DEFAULT_ELITE_RADAR_JSON,
    TIER_META,
    build_4tier_watchlist,
)
from src.etf_pool import compute_etf_constituent_diffs
from src.line_notifier import send_line_flex
from src.signals import fmt_price

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("PostMarketRadar")

TW_TZ = datetime.timezone(datetime.timedelta(hours=8))
PAGES_BASE = "https://jonathancckao.github.io/TWSE_Chip_Analysis"
DEFAULT_DAILY_RADAR_JSON = _PROJECT_ROOT / "reports" / "latest_daily_radar.json"
_DAYTRADER_TAGS = ("隔日沖", "短線當沖")
_QUANT_FOREIGN_TAGS = ("假外資/短線量化",)


def _short_broker_label(name: str) -> str:
    return (
        str(name or "")
        .replace("台灣摩根士丹利", "大摩")
        .replace("新加坡商瑞銀", "瑞銀")
        .replace("香港上海匯豐", "匯豐")
        .replace("美商高盛", "高盛")
        .replace("永豐金證券", "永豐金")
        .replace("華南永昌-", "華南-")
        .replace("群益金鼎-", "群益-")
        .replace("元大證券", "元大")
        .replace("富邦證券", "富邦")
        .replace("凱基證券", "凱基")
    )


def _taiwan_price_color(val: float) -> str:
    if val > 0:
        return "#D93025"
    if val < 0:
        return "#15803D"
    return "#4B5563"


def _fmt_signed(val: int) -> str:
    return f"{int(val):+,}"


def build_daily_radar_entry(
    stock_id: str,
    stock_name: str,
    metrics: Dict[str, Any],
    report_href: str = "",
) -> Dict[str, Any]:
    """Extract a public, zero-private-field radar snapshot from `run_agent.py`'s `metrics`."""
    sid = str(stock_id).strip()
    trade_date = str(metrics.get("trade_date") or "").strip()
    ymd = trade_date.replace("-", "")
    ym = trade_date[:7] if len(trade_date) >= 7 else ""
    href = report_href or (f"reports/{sid}/{ym}/daily_report_{sid}_{ymd}.html" if (ym and ymd) else "")

    prof = metrics.get("profile_summary") or {}
    tech = metrics.get("technical_summary") or {}
    inst = metrics.get("institutional_summary") or {}
    margin = metrics.get("margin_summary") or {}
    sbl = metrics.get("sbl_summary") or {}
    cb = metrics.get("cb_summary") or {}
    ce = metrics.get("chip_events") or {}
    cw = metrics.get("custom_broker_watch") or {}
    derived = metrics.get("derived_signals") or {}
    wm = metrics.get("windows_metrics") or {}
    m1 = wm.get(1) or wm.get("1") or {}
    m5 = wm.get(5) or wm.get("5") or {}

    ref_price = float(metrics.get("reference_price") or prof.get("current_price") or 0.0)
    prev_close = float(prof.get("prev_close") or tech.get("prev_close") or 0.0)
    pct = 0.0
    if prev_close > 0 and ref_price > 0:
        pct = round((ref_price - prev_close) / prev_close * 100.0, 2)
    elif prof.get("change_pct") is not None:
        pct = round(float(prof.get("change_pct") or 0.0), 2)

    top_b_list = m1.get("top_buyers") or []
    top_s_list = m1.get("top_sellers") or []
    dt_names: List[str] = []
    dt_lots_sum = 0
    dt_max_ratio = 0.0
    for b in top_b_list[:5]:
        tags = b.get("tags") or []
        if any(t in tags for t in _DAYTRADER_TAGS):
            bn = str(b.get("broker_name") or "").strip()
            b_lots = abs(int(b.get("net_shares") or 0))
            b_ratio = float(b.get("ratio") or 0.0)
            if bn and bn not in dt_names:
                dt_names.append(bn)
                dt_lots_sum += b_lots
                dt_max_ratio = max(dt_max_ratio, b_ratio)
    flags_1 = m1.get("behavior_flags") or []
    has_flag_dt = any("隔日沖" in str(fl) for fl in flags_1)
    dt_alert = bool(
        (has_flag_dt and dt_names)
        or (dt_names and (dt_max_ratio >= 5.0 or dt_lots_sum >= 200))
    )

    top_buyer_1d = None
    if top_b_list:
        b0 = top_b_list[0]
        top_buyer_1d = {
            "name": str(b0.get("broker_name") or "").strip(),
            "net": int(b0.get("net_shares") or 0),
            "is_daytrader": any(t in (b0.get("tags") or []) for t in _DAYTRADER_TAGS),
        }
    top_seller_1d = None
    if top_s_list:
        s0 = top_s_list[0]
        top_seller_1d = {
            "name": str(s0.get("broker_name") or "").strip(),
            "net": -abs(int(s0.get("net_shares") or 0)),
        }

    top_alerts: List[Dict[str, Any]] = []
    for a in (cw.get("alerts") or [])[:3]:
        top_alerts.append({
            "broker_name": str(a.get("broker_name") or "").strip(),
            "role": str(a.get("role") or "").strip(),
            "net_1d": int(a.get("net_1d") or 0),
            "net_5d": int(a.get("net_5d") or 0),
            "tone": str(a.get("tone") or "info"),
        })

    cb_unknown = bool(cb.get("status_code") == "unavailable" or cb.get("cb_available") is False)
    m_sig = (
        classify_margin_5d_signal(margin, has_cb=(True if cb_unknown else bool(cb.get("has_active_cb"))))
        if margin
        else {}
    )
    if cb_unknown and isinstance(m_sig, dict):
        m_sig["is_spo_arb"] = False
    etf_dist = (ce.get("etf") or {}).get("distortion") or (metrics.get("etf_rebalance_summary") or {}).get("distortion") or {}
    spo_ev = ce.get("spo") or {}

    return {
        "stock_id": sid,
        "stock_name": str(stock_name or metrics.get("stock_name") or sid).strip(),
        "trade_date": trade_date,
        "close": round(ref_price, 2),
        "prev_close": round(prev_close, 2),
        "pct": pct,
        "ma5": round(float(tech.get("ma5") or 0.0), 2),
        "ma20": round(float(tech.get("ma20") or 0.0), 2),
        "ma60": round(float(tech.get("ma60") or 0.0), 2),
        "vwap_5d": round(float(m5.get("vwap_buy_cost") or 0.0), 2),
        "inst": {
            "foreign_net": int(inst.get("foreign_buy_net") or 0),
            "trust_net": int(inst.get("investment_trust_net") or 0),
            "dealer_net": int(inst.get("dealer_net") or 0),
            "total_net": int(inst.get("institutional_total_net") or 0),
            "foreign_streak": int(inst.get("foreign_streak") or 0),
            "trust_streak": int(inst.get("trust_streak") or 0),
            "label": str((derived.get("inst") or {}).get("label") or ""),
        },
        "margin": {
            "available": bool(margin),
            "margin_diff": int(margin.get("margin_diff") or 0),
            "margin_diff_3d": int(margin.get("margin_diff_3d") or 0),
            "margin_diff_5d": int(margin.get("margin_diff_5d") or 0),
            "margin_balance": int(margin.get("margin_balance") or 0),
            "short_margin_ratio": round(float(margin.get("short_margin_ratio") or 0.0), 2),
            "short_repay_today": int(margin.get("short_repay_today") or 0),
            "short_repay_5d": int(margin.get("short_repay_5d") or 0),
            "is_spo_arb": bool(m_sig.get("is_spo_arb")),
        },
        "sbl": {
            "sbl_borrow_diff": int(sbl.get("sbl_borrow_diff") or 0),
            "sbl_sell_diff": int(sbl.get("sbl_sell_diff") or 0),
            "sbl_sell_5d_diff": int(sbl.get("sbl_sell_5d_diff") or 0),
            "forensics_code": str((sbl.get("deal_forensics") or {}).get("code") or "") if (sbl.get("deal_forensics") or {}).get("available") else "",
            "forensics_label": str((sbl.get("deal_forensics") or {}).get("label") or "") if (sbl.get("deal_forensics") or {}).get("available") else "",
            "forensics_tone": str((sbl.get("deal_forensics") or {}).get("tone") or "neutral") if (sbl.get("deal_forensics") or {}).get("available") else "neutral",
            "forensics_line": str((sbl.get("deal_forensics") or {}).get("line_compact_text") or "") if (sbl.get("deal_forensics") or {}).get("available") else "",
            "close_price": float((sbl.get("deal_forensics") or {}).get("close_price") or 0.0) if (sbl.get("deal_forensics") or {}).get("available") else 0.0,
        },
        "brokers": {
            "top_buyer_1d": top_buyer_1d,
            "top_seller_1d": top_seller_1d,
            "day_trader_alert": dt_alert,
            "day_trader_names": dt_names[:2],
            "custom_watch": {
                "has_profile": bool(cw.get("has_profile")),
                "overall_tone": str(cw.get("overall_tone") or "neutral"),
                "overall_action_summary": str(cw.get("overall_action_summary") or ""),
                "top_alerts": top_alerts,
            },
        },
        "cb": {
            "has_active_cb": bool(cb.get("has_active_cb")),
            "status_code": str(cb.get("status_code") or ""),
            "tag": str(cb.get("short_tag") or cb.get("tag") or ""),
            "total_outstanding_yi": round(float(cb.get("total_outstanding_yi") or 0.0), 2),
        },
        "chip_events": {
            "line_alert_text": str(ce.get("line_alert_text") or ""),
            "has_any_alert": bool(ce.get("has_any_alert")),
            "etf_distorted": bool(etf_dist.get("is_distorted")),
            "etf_removed_or_exiting": bool(ce.get("etf_removed_or_exiting")),
            "spo_guard": bool(spo_ev.get("is_sell_pressure_guard")),
            "compact_badges": [
                {"text": str(b.get("text") or ""), "tone": str(b.get("tone") or "neutral")}
                for b in (ce.get("compact_badges") or [])[:4]
                if isinstance(b, dict) and str(b.get("text") or "").strip()
            ],
        },
        "whale_intent": _compact_whale_intent(metrics.get("whale_intent")),
        "range_swing": _compact_range_swing(metrics.get("range_swing"), is_range_watch=bool(metrics.get("is_range_watch"))),
        "tdcc_lifecycle": _compact_tdcc_lifecycle(metrics.get("tdcc_52w_lifecycle")),
        "ai_meta": dict(metrics.get("ai_meta") or {}),
        "report_href": href,
        "data_fallback": False,
    }


def _compact_range_swing(rs: Optional[Dict[str, Any]], is_range_watch: bool = False) -> Dict[str, Any]:
    """Serialize minimal public 60D box & steady-low-price DNA fields for LINE radar."""
    r = rs if isinstance(rs, dict) else {}
    if not r.get("available"):
        return {"available": False, "is_range_watch": bool(is_range_watch), "is_steady_low_price": bool(r.get("is_steady_low_price"))}
    return {
        "available": True,
        "is_range_watch": bool(is_range_watch),
        "is_steady_low_price": bool(r.get("is_steady_low_price")),
        "style_badge": str(r.get("style_badge") or ""),
        "box_low_60d": round(float(r.get("box_low_60d") or 0.0), 2),
        "box_high_60d": round(float(r.get("box_high_60d") or 0.0), 2),
        "pos_pct": round(float(r.get("pos_pct") or 0.0), 1),
        "avg_amp_60d": round(float(r.get("avg_amp_60d") or 0.0), 2),
        "zone_code": str(r.get("zone_code") or ""),
        "zone_label": str(r.get("zone_label") or ""),
        "zone_tone": str(r.get("zone_tone") or "neutral"),
        "chip_weak": bool(r.get("chip_weak")),
        "cb_arb": bool(r.get("cb_arb")),
        "line_compact_text": str(r.get("line_compact_text") or ""),
    }


def _compact_tdcc_lifecycle(lc: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Serialize minimal public 52W TDCC lifecycle fields for LINE post-market alerts."""
    d = lc if isinstance(lc, dict) else {}
    return {
        "available": bool(d.get("available")),
        "lifecycle_code": str(d.get("lifecycle_code") or ""),
        "lifecycle_badge": str(d.get("lifecycle_badge") or ""),
        "lifecycle_tone": str(d.get("lifecycle_tone") or "neutral"),
        "is_clean_trend": bool(d.get("is_clean_trend")),
        "er_12w": d.get("er_12w"),
        "mirror_corr_26w": d.get("mirror_corr_26w"),
        "clean_trend_badge": str(d.get("clean_trend_badge") or ""),
        "is_top_divergence": bool(d.get("is_top_divergence")),
        "o400_12w": d.get("o400_12w"),
        "holders_12w_pct": d.get("holders_12w_pct"),
        "line_alert_text": str(d.get("line_alert_text") or ""),
    }


def _compact_whale_intent(wi: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    w = wi or {}
    return {
        "detected": bool(w.get("detected")),
        "archetype": str(w.get("archetype") or "none"),
        "badge": str(w.get("badge") or ""),
        "line_compact_text": str(w.get("line_compact_text") or ""),
        "vwap_5d": round(float(w.get("vwap_5d") or 0.0), 2),
        "defense_price": round(float(w.get("defense_price") or 0.0), 2),
        "cost_gap_pct": round(float(w.get("cost_gap_pct") or 0.0), 2),
        "exit_watch_brokers": [str(x) for x in (w.get("exit_watch_brokers") or [])[:2]],
        "exit_threshold_lots": int(w.get("exit_threshold_lots") or 0),
    }


def save_daily_radar_snapshot(
    entries_by_sid: Dict[str, Dict[str, Any]],
    trade_date: str = "",
    out_path: Path = DEFAULT_DAILY_RADAR_JSON,
    merge_existing: bool = False,
) -> Path:
    """Persist public `reports/latest_daily_radar.json` (merging same-date entries when requested)."""
    effective_date = trade_date or next(
        (str(v.get("trade_date") or "") for v in entries_by_sid.values() if v.get("trade_date")),
        datetime.datetime.now(TW_TZ).strftime("%Y-%m-%d"),
    )
    stocks_map: Dict[str, Dict[str, Any]] = {}
    if merge_existing and out_path.exists():
        try:
            old = json.loads(out_path.read_text(encoding="utf-8"))
            if isinstance(old, dict) and str(old.get("trade_date") or "") == effective_date:
                stocks_map.update(old.get("stocks") or {})
        except Exception:
            pass
    for sid, ent in (entries_by_sid or {}).items():
        clean_ent = {k: v for k, v in ent.items() if k not in ("lots", "cost", "private_note")}
        stocks_map[str(sid).strip()] = clean_ent

    ai_fb_cnt = 0
    ai_err_sample = ""
    for ent in stocks_map.values():
        am = ent.get("ai_meta") or {}
        if am.get("fallback"):
            ai_fb_cnt += 1
            if not ai_err_sample and am.get("error"):
                ai_err_sample = str(am.get("error"))[:160]
    ai_all_fallback = bool(stocks_map) and (ai_fb_cnt == len(stocks_map))

    payload = {
        "trade_date": effective_date,
        "updated_at": datetime.datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "stock_count": len(stocks_map),
        "ai_fallback_count": ai_fb_cnt,
        "ai_all_fallback": ai_all_fallback,
        "ai_error_sample": ai_err_sample,
        "stocks": stocks_map,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return out_path


def _load_json_safe(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _build_fallback_snapshot(
    row: Dict[str, Any],
    trade_date: str,
    db_obj: Any,
    spo_map: Dict[str, Any],
    etf_diffs: Dict[str, Any],
    ann_events: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Lightweight fallback fetch when a stock is absent from `latest_daily_radar.json`."""
    sid = str(row["stock_id"]).strip()
    name = str(row.get("name") or sid).strip()
    inst = fetch_institutional_investors(sid) or {}
    margin = fetch_margin_trading(sid) or {}
    cur_price = float(row.get("price") or 0.0)
    try:
        cb = evaluate_cb_context(sid, current_price=cur_price, margin_data=margin, anchor_date=trade_date)
    except Exception:
        cb = {}
    try:
        ce = evaluate_stock_chip_events(
            db_obj, sid, current_price=cur_price, trade_date=trade_date,
            cb_ctx=cb, spo_map=spo_map, etf_diffs_map=etf_diffs, announcement_events=ann_events,
        )
    except Exception:
        ce = {}

    top_b = None
    top_s = None
    dt_alert = False
    if db_obj is not None:
        try:
            with db_obj.get_connection() as conn:
                b_row = conn.execute(
                    "SELECT broker_name, net_shares FROM period_broker_ranks "
                    "WHERE stock_id=? AND window=1 AND side='BUY' ORDER BY trade_date DESC, rank ASC LIMIT 1",
                    (sid,),
                ).fetchone()
                s_row = conn.execute(
                    "SELECT broker_name, net_shares FROM period_broker_ranks "
                    "WHERE stock_id=? AND window=1 AND side='SELL' ORDER BY trade_date DESC, rank ASC LIMIT 1",
                    (sid,),
                ).fetchone()
                if b_row:
                    bn = str(b_row["broker_name"] or "").strip()
                    top_b = {"name": bn, "net": int(b_row["net_shares"] or 0), "is_daytrader": any(k in bn for k in ("凱基-台北", "富邦-建國", "元大-土城永寧"))}
                    dt_alert = bool(top_b["is_daytrader"] and top_b["net"] >= 200)
                if s_row:
                    top_s = {"name": str(s_row["broker_name"] or "").strip(), "net": -abs(int(s_row["net_shares"] or 0))}
        except Exception:
            pass

    ymd = trade_date.replace("-", "")
    ym = trade_date[:7] if len(trade_date) >= 7 else ""
    rel_href = f"reports/{sid}/{ym}/daily_report_{sid}_{ymd}.html" if (ym and ymd) else ""
    if not (rel_href and (_PROJECT_ROOT / rel_href).exists()):
        # Fall back to stock latest HTML in portal if available
        rel_href = f"https://histock.tw/stock/{sid}"

    cb_unknown_fb = bool(cb.get("status_code") == "unavailable" or cb.get("cb_available") is False)
    m_sig = (
        classify_margin_5d_signal(margin, has_cb=(True if cb_unknown_fb else bool(cb.get("has_active_cb"))))
        if margin
        else {}
    )
    if cb_unknown_fb and isinstance(m_sig, dict):
        m_sig["is_spo_arb"] = False
    return {
        "stock_id": sid,
        "stock_name": name,
        "trade_date": margin.get("iso_date") or trade_date,
        "close": cur_price,
        "prev_close": 0.0,
        "pct": 0.0,
        "ma5": 0.0,
        "ma20": 0.0,
        "ma60": 0.0,
        "vwap_5d": 0.0,
        "inst": {
            "foreign_net": int(inst.get("foreign_buy_net") or 0),
            "trust_net": int(inst.get("investment_trust_net") or 0),
            "dealer_net": int(inst.get("dealer_net") or 0),
            "total_net": int(inst.get("institutional_total_net") or 0),
            "foreign_streak": int(inst.get("foreign_streak") or 0),
            "trust_streak": int(inst.get("trust_streak") or 0),
            "label": "",
        },
        "margin": {
            "available": bool(margin),
            "margin_diff": int(margin.get("margin_diff") or 0),
            "margin_diff_3d": 0,
            "margin_diff_5d": int(margin.get("margin_diff_5d") or 0),
            "margin_balance": int(margin.get("margin_balance") or 0),
            "short_margin_ratio": round(float(margin.get("short_margin_ratio") or 0.0), 2),
            "short_repay_today": int(margin.get("short_repay_today") or 0),
            "short_repay_5d": int(margin.get("short_repay_5d") or 0),
            "is_spo_arb": bool(m_sig.get("is_spo_arb")),
        },
        "sbl": {
            "sbl_borrow_diff": 0,
            "sbl_sell_diff": 0,
            "sbl_sell_5d_diff": 0,
            "forensics_code": "",
            "forensics_label": "",
            "forensics_tone": "neutral",
            "forensics_line": "",
        },
        "brokers": {
            "top_buyer_1d": top_b,
            "top_seller_1d": top_s,
            "day_trader_alert": dt_alert,
            "day_trader_names": [top_b["name"]] if (dt_alert and top_b) else [],
            "custom_watch": {"has_profile": False, "overall_tone": "neutral", "overall_action_summary": "", "top_alerts": []},
        },
        "cb": {
            "has_active_cb": bool(cb.get("has_active_cb")),
            "status_code": str(cb.get("status_code") or ""),
            "tag": str(cb.get("short_tag") or cb.get("tag") or ""),
            "total_outstanding_yi": round(float(cb.get("total_outstanding_yi") or 0.0), 2),
        },
        "chip_events": {
            "line_alert_text": str(ce.get("line_alert_text") or ""),
            "has_any_alert": bool(ce.get("has_any_alert")),
            "etf_distorted": bool(((ce.get("etf") or {}).get("distortion") or {}).get("is_distorted")),
            "etf_removed_or_exiting": bool(ce.get("etf_removed_or_exiting")),
            "spo_guard": bool((ce.get("spo") or {}).get("is_sell_pressure_guard")),
            "compact_badges": [],
        },
        "whale_intent": _compact_whale_intent(None),
        "report_href": rel_href,
        "data_fallback": True,
    }


def evaluate_postmarket_stock_signal(snap: Dict[str, Any]) -> Dict[str, Any]:
    """Compute unified traffic-light verdict (`red` / `amber` / `green`) and crisp next-day hint."""
    inst = snap.get("inst") or {}
    margin = snap.get("margin") or {}
    brokers = snap.get("brokers") or {}
    cb = snap.get("cb") or {}
    ce = snap.get("chip_events") or {}
    cw = brokers.get("custom_watch") or {}

    inst_total = int(inst.get("total_net") or 0)
    m_diff = int(margin.get("margin_diff") or 0)
    m_5d = int(margin.get("margin_diff_5d") or 0)
    repay_today = int(margin.get("short_repay_today") or 0)
    repay_5d = int(margin.get("short_repay_5d") or 0)
    vwap_5d = float(snap.get("vwap_5d") or 0.0)
    ma20 = float(snap.get("ma20") or 0.0)

    etf_distorted = bool(ce.get("etf_distorted"))
    etf_removed = bool(ce.get("etf_removed_or_exiting"))
    spo_guard = bool(ce.get("spo_guard"))
    is_spo_arb = bool(margin.get("is_spo_arb"))
    cb_out_yi = float(cb.get("total_outstanding_yi") or 0.0)
    cb_arb = bool(
        cb.get("has_active_cb")
        and (
            cb.get("status_code") == "arbitrage_pressure"
            or (cb_out_yi >= 5.0 and (repay_today >= 150 or repay_5d >= 500))
        )
    )
    dt_alert = bool(brokers.get("day_trader_alert"))
    cw_tone = str(cw.get("overall_tone") or "neutral")
    sbl_f_code = str((snap.get("sbl") or {}).get("forensics_code") or "")

    reasons: List[str] = []
    if sbl_f_code == "active_short_raid":
        reasons.append("高息借券實質空襲")
    if etf_removed:
        reasons.append("ETF剔除過渡賣壓")
    if etf_distorted:
        reasons.append("ETF換股失真")
    if spo_guard or is_spo_arb:
        reasons.append("現增賣壓/鎖價")
    if cb_arb:
        reasons.append(f"CB券償壓盤({repay_today}/{repay_5d})")
    if cw_tone == "danger":
        reasons.append("關鍵大戶調節")
    if m_diff >= 700 and inst_total < 0:
        reasons.append("資增+法人賣")
    if dt_alert:
        reasons.append("隔日沖重倉")

    if reasons:
        level = "red"
        label = "🔴 警戒"
        badge_bg = "#FEE2E2"
        badge_fg = "#991B1B"
        if sbl_f_code == "active_short_raid":
            hint = "高息搶券並實質借券賣出，勿急接刀"
        elif cb_arb:
            if repay_today >= 100:
                hint = f"CB券償壓盤強(今日{repay_today}張)，待單日<100張"
            elif repay_5d >= 150:
                hint = f"CB 5D券償{repay_5d:,}張仍偏高(今日{repay_today}張)，待5D降溫至<150張"
            else:
                hint = "CB深價內潛在套利壓盤，留意量縮止穩勿急接"
        elif etf_removed:
            hint = "ETF剔除過渡賣壓，出清完前勿急接"
        elif etf_distorted and (spo_guard or is_spo_arb):
            hint = "ETF換股失真＋現增鎖價干擾，撥券前勿追高"
        elif spo_guard or is_spo_arb:
            hint = "現增折價賣壓／鎖價干擾，撥券前勿追高"
        elif etf_distorted:
            hint = "ETF被動換股失真，調整結束前勿追高"
        elif cw_tone == "danger":
            top_d = next((a for a in (cw.get("top_alerts") or []) if a.get("tone") == "danger"), None)
            if top_d and top_d.get("broker_name"):
                hint = f"關鍵大戶{_short_broker_label(top_d['broker_name'])}調節，控管風險勿追高"
            else:
                hint = "關鍵大戶調節，控管風險勿追高"
        elif m_diff >= 700 and inst_total < 0:
            hint = "資增＋法人賣壓，控管風險勿急接"
        elif dt_alert:
            hint = f"隔日沖介入，早盤開高勿追，守 {fmt_price(vwap_5d)}" if vwap_5d > 0 else "隔日沖介入，早盤開高勿追"
        else:
            hint = f"{reasons[0]}，控管風險勿追高"
    elif sbl_f_code == "high_cost_prep":
        level = "amber"
        label = "🟡 觀察"
        badge_bg = "#FEF3C7"
        badge_fg = "#92400E"
        hint = "高息借券備戰，勿追高並盯次日借券賣出"
    elif cw_tone == "warn":
        level = "amber"
        label = "🟡 觀察"
        badge_bg = "#FEF3C7"
        badge_fg = "#92400E"
        hint = "關鍵分點短打介入，勿追高並留意隔日倒貨"
    elif (inst_total >= 50 and m_diff <= 0) or cw_tone == "bull" or (m_diff <= -500 and inst_total >= 0):
        level = "green"
        label = "🟢 轉強"
        badge_bg = "#DCFCE7"
        badge_fg = "#166534"
        anchor_txt = f"守5D {fmt_price(vwap_5d)}" if vwap_5d > 0 else (f"守月線 {fmt_price(ma20)}" if ma20 > 0 else "順勢續抱")
        if inst_total >= 50 and m_diff < 0:
            hint = f"法人買＋資減沉澱，{anchor_txt}"
        elif inst_total >= 50 and m_diff == 0:
            hint = f"法人買＋融資持平，{anchor_txt}"
        elif m_diff <= -500:
            hint = f"融資清洗轉安定，{anchor_txt}"
        elif cw_tone == "bull":
            hint = f"關鍵大戶偏多，{anchor_txt}"
        else:
            hint = f"籌碼偏多沉澱，{anchor_txt}"
    else:
        level = "amber"
        label = "🟡 觀察"
        badge_bg = "#FEF3C7"
        badge_fg = "#92400E"
        if ma20 > 0:
            hint = f"多空交織，觀察月線 {fmt_price(ma20)} 支撐"
        elif vwap_5d > 0:
            hint = f"區間震盪，守 5D 均價 {fmt_price(vwap_5d)}"
        else:
            hint = "多空交織，靜待明確方向"

    return {
        "level": level,
        "label": label,
        "badge_bg": badge_bg,
        "badge_fg": badge_fg,
        "action_hint": hint.strip(),
        "reasons": reasons,
    }


def _resolve_report_uri(snap: Dict[str, Any]) -> str:
    href = str(snap.get("report_href") or "").strip()
    if href.startswith(("http://", "https://")):
        return href
    if href:
        return f"{PAGES_BASE}/{href.lstrip('/')}"
    sid = str(snap.get("stock_id") or "").strip()
    return f"https://histock.tw/stock/{sid}" if sid else PAGES_BASE


def _validate_flex_no_empty_text(node: Any, path: str = "root") -> List[str]:
    errs: List[str] = []
    if isinstance(node, dict):
        if node.get("type") == "text":
            txt = node.get("text")
            if not isinstance(txt, str) or not txt.strip():
                errs.append(f"{path}: empty text")
        for k, v in node.items():
            errs.extend(_validate_flex_no_empty_text(v, f"{path}.{k}"))
    elif isinstance(node, list):
        for i, item in enumerate(node):
            errs.extend(_validate_flex_no_empty_text(item, f"{path}[{i}]"))
    return errs


def _build_section_banner(title: str, subtitle: str = "", is_warn: bool = False) -> Dict[str, Any]:
    bg = "#FEF2F2" if is_warn else "#EEF2FF"
    bd = "#FECACA" if is_warn else "#C7D2FE"
    fg = "#991B1B" if is_warn else "#312E81"
    contents: List[Dict[str, Any]] = [
        {"type": "text", "text": title, "size": "xs", "weight": "bold", "color": fg, "flex": 1}
    ]
    if subtitle:
        contents.append({"type": "text", "text": subtitle, "size": "xxs", "weight": "bold", "color": fg, "align": "end", "flex": 0})
    return {
        "type": "box",
        "layout": "horizontal",
        "backgroundColor": bg,
        "borderColor": bd,
        "borderWidth": "1px",
        "cornerRadius": "6px",
        "paddingStart": "8px",
        "paddingEnd": "8px",
        "paddingTop": "4px",
        "paddingBottom": "4px",
        "margin": "md",
        "alignItems": "center",
        "contents": contents,
    }


def _build_stock_block(entry: Dict[str, Any], snap: Dict[str, Any], sig: Dict[str, Any]) -> Dict[str, Any]:
    sid = str(entry["stock_id"]).strip()
    name = str(entry.get("name") or snap.get("stock_name") or sid).strip()
    res_badges = list(entry.get("resonance_badges") or [])
    style_b = str(entry.get("style_badge") or (snap.get("range_swing") or {}).get("style_badge") or "").strip()
    if style_b and style_b not in res_badges:
        res_badges.insert(0, style_b)
    if entry.get("is_range") and "🔁區間" not in res_badges:
        res_badges.append("🔁區間")
    res_sfx = f" {' '.join(res_badges)}" if res_badges else ""
    close_p = float(snap.get("close") or 0.0)
    pct = float(snap.get("pct") or 0.0)
    price_txt = f"{fmt_price(close_p)} ({pct:+.1f}%)" if close_p > 0 else "—"
    price_col = _taiwan_price_color(pct)

    inst = snap.get("inst") or {}
    margin = snap.get("margin") or {}
    cb = snap.get("cb") or {}
    brokers = snap.get("brokers") or {}
    cw = brokers.get("custom_watch") or {}
    ce = snap.get("chip_events") or {}

    f_net = int(inst.get("foreign_net") or 0)
    t_net = int(inst.get("trust_net") or 0)
    m_diff = int(margin.get("margin_diff") or 0)
    m_5d = int(margin.get("margin_diff_5d") or 0)
    repay = int(margin.get("short_repay_today") or 0)

    flow_parts = [f"外{_fmt_signed(f_net)}", f"投{_fmt_signed(t_net)}"]
    if margin.get("available"):
        m_seg = f"資{_fmt_signed(m_diff)}(5D{_fmt_signed(m_5d)})" if m_5d else f"資{_fmt_signed(m_diff)}"
        flow_parts.append(m_seg)
    if cb.get("has_active_cb") and repay > 0:
        flow_parts.append(f"券償{repay}")
    if snap.get("data_fallback"):
        flow_parts.append("簡版")
    flow_line = "｜".join(flow_parts)

    # Line 3: Custom key broker summary OR 1D top buyer/seller + daytrader warning
    top_alerts = cw.get("top_alerts") or []
    if top_alerts:
        b_parts = [f"{_short_broker_label(a['broker_name'])}{int(a['net_1d']):+,}" for a in top_alerts[:2]]
        broker_line = f"👁️ 關鍵分點：{'｜'.join(b_parts)}"
    else:
        tb = brokers.get("top_buyer_1d")
        ts = brokers.get("top_seller_1d")
        if brokers.get("day_trader_alert") and brokers.get("day_trader_names"):
            dt_str = "、".join(_short_broker_label(n) for n in brokers["day_trader_names"][:2])
            broker_line = f"⚠️ 隔日沖：{dt_str}"
        elif tb:
            b_txt = f"主力 {_short_broker_label(tb['name'])}{int(tb['net']):+,}"
            s_txt = f"｜賣 {_short_broker_label(ts['name'])}{-abs(int(ts['net'])):+,}" if ts else ""
            broker_line = f"{b_txt}{s_txt}"
        else:
            broker_line = "分點：今日無大額集中異動"

    rows: List[Dict[str, Any]] = [
        {
            "type": "box",
            "layout": "horizontal",
            "alignItems": "center",
            "spacing": "xs",
            "contents": [
                {"type": "text", "text": f"{sid} {name}{res_sfx}", "weight": "bold", "size": "sm", "color": "#111827", "flex": 6, "wrap": True},
                {
                    "type": "box",
                    "layout": "vertical",
                    "flex": 0,
                    "backgroundColor": sig["badge_bg"],
                    "cornerRadius": "4px",
                    "paddingStart": "5px",
                    "paddingEnd": "5px",
                    "paddingTop": "1px",
                    "paddingBottom": "1px",
                    "contents": [
                        {"type": "text", "text": sig["label"], "size": "xxs", "weight": "bold", "color": sig["badge_fg"]}
                    ],
                },
                {"type": "text", "text": price_txt, "weight": "bold", "size": "xs", "color": price_col, "align": "end", "flex": 4},
            ],
        },
        {"type": "text", "text": flow_line, "size": "xxs", "color": "#374151", "wrap": True},
        {"type": "text", "text": broker_line, "size": "xxs", "color": "#4B5563", "wrap": True},
    ]

    ev_alert = str(ce.get("line_alert_text") or "").strip()
    if ev_alert:
        rows.append({"type": "text", "text": ev_alert, "size": "xxs", "weight": "bold", "color": "#B91C1C", "wrap": True})

    tdcc_lc = snap.get("tdcc_lifecycle") or {}
    tdcc_lc_alert = str(tdcc_lc.get("line_alert_text") or "").strip()
    if tdcc_lc.get("is_top_divergence") and tdcc_lc_alert:
        rows.append({"type": "text", "text": tdcc_lc_alert, "size": "xxs", "weight": "bold", "color": "#B91C1C", "wrap": True})

    wi = snap.get("whale_intent") or {}
    wi_line = str(wi.get("line_compact_text") or "").strip()
    if wi.get("detected") and wi_line:
        rows.append({"type": "text", "text": wi_line, "size": "xxs", "weight": "bold", "color": "#0F766E", "wrap": True})

    rs_info = snap.get("range_swing") or {}
    rs_line = str(rs_info.get("line_compact_text") or "").strip()
    if rs_info.get("available") and rs_line and (
        entry.get("is_range") or rs_info.get("is_range_watch") or entry.get("is_steady_low_price") or rs_info.get("is_steady_low_price")
    ):
        rs_tone = str(rs_info.get("zone_tone") or "neutral")
        rs_col = "#047857" if rs_tone == "bull" else ("#B45309" if rs_tone == "warn" else ("#B91C1C" if rs_tone == "danger" else "#334155"))
        rows.append({"type": "text", "text": rs_line, "size": "xxs", "weight": "bold", "color": rs_col, "wrap": True})

    sbl_info = snap.get("sbl") or {}
    sbl_f_line = str(sbl_info.get("forensics_line") or "").strip()
    if sbl_f_line:
        sbl_f_tone = str(sbl_info.get("forensics_tone") or "neutral")
        sbl_f_color = "#B91C1C" if sbl_f_tone == "bear" else ("#B45309" if sbl_f_tone == "warn" else "#1D4ED8")
        rows.append({"type": "text", "text": sbl_f_line, "size": "xxs", "weight": "bold", "color": sbl_f_color, "wrap": True})

    rows.append({"type": "text", "text": f"▸ {sig['action_hint']} ↗", "size": "xs", "color": "#1E1B4B", "weight": "bold", "wrap": True})

    return {
        "type": "box",
        "layout": "vertical",
        "spacing": "xs",
        "paddingTop": "6px",
        "paddingBottom": "6px",
        "action": {"type": "uri", "label": f"查看{sid}", "uri": _resolve_report_uri(snap)},
        "contents": rows,
    }


def _make_night_bubble(
    title: str,
    subtitle: str,
    regime_txt: str,
    regime_bg: str,
    body_contents: List[Dict[str, Any]],
    footer_buttons: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    bubble: Dict[str, Any] = {
        "type": "bubble",
        "size": "mega",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": "#1E1B4B",
            "paddingAll": "14px",
            "spacing": "xs",
            "contents": [
                {
                    "type": "box",
                    "layout": "horizontal",
                    "alignItems": "center",
                    "contents": [
                        {"type": "text", "text": title, "weight": "bold", "size": "md", "color": "#FFFFFF", "flex": 8},
                        {
                            "type": "box",
                            "layout": "vertical",
                            "flex": 0,
                            "backgroundColor": regime_bg,
                            "cornerRadius": "4px",
                            "paddingStart": "6px",
                            "paddingEnd": "6px",
                            "paddingTop": "2px",
                            "paddingBottom": "2px",
                            "contents": [
                                {"type": "text", "text": regime_txt, "size": "xxs", "weight": "bold", "color": "#FFFFFF"}
                            ],
                        },
                    ],
                },
                {"type": "text", "text": subtitle, "size": "xs", "color": "#C7D2FE", "wrap": True},
            ],
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "paddingAll": "12px",
            "spacing": "xs",
            "contents": body_contents,
        },
    }
    if footer_buttons:
        bubble["footer"] = {
            "type": "box",
            "layout": "horizontal",
            "spacing": "sm",
            "paddingAll": "10px",
            "contents": footer_buttons,
        }
    return bubble


def build_postmarket_radar_carousel(
    trade_date: str,
    tiers: Dict[int, List[Dict[str, Any]]],
    snapshots_by_sid: Dict[str, Dict[str, Any]],
    meta: Dict[str, Any],
    market_regime: Optional[Dict[str, Any]] = None,
    stale_cache_warning: bool = False,
) -> Tuple[str, Dict[str, Any], Dict[str, int]]:
    """Build night-mode 2-card LINE Flex Carousel (`size: "mega"`)."""
    mr = market_regime or {}
    if mr.get("available"):
        is_bull = bool(mr.get("is_bull"))
        regime_txt = f"0050站月線" if is_bull else f"0050破月線"
        regime_bg = "#15803D" if is_bull else "#DC2626"
    else:
        regime_txt = "盤後定案"
        regime_bg = "#4338CA"

    tally = {"red": 0, "green": 0, "amber": 0}
    signals_by_sid: Dict[str, Dict[str, Any]] = {}
    for t_num in (1, 2, 3, 4):
        for entry in tiers.get(t_num) or []:
            sid = str(entry["stock_id"]).strip()
            snap = snapshots_by_sid.get(sid) or {"stock_id": sid, "stock_name": entry.get("name", sid)}
            sig = evaluate_postmarket_stock_signal(snap)
            signals_by_sid[sid] = sig
            tally[sig["level"]] = tally.get(sig["level"], 0) + 1

    short_date = trade_date[5:] if len(trade_date) >= 10 else trade_date
    alt_text = (
        f"🌙 盤後籌碼雷達({short_date})｜🔴{tally['red']}警戒 🟢{tally['green']}轉強 🟡{tally['amber']}觀察｜"
        "點股票直達完整日報"
    )[:395]

    def _build_tier_block(t_nums: Tuple[int, int]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for t_num in t_nums:
            items = tiers.get(t_num) or []
            if not items:
                continue
            tm = TIER_META[t_num]
            is_bear_t4 = (t_num == 4 and not bool(meta.get("screener_is_bull", True)))
            sub_lbl = "🔴月線下觀察" if is_bear_t4 else ("穩健+爆發雙軌" if t_num in (3, 4) else f"{len(items)}檔")
            out.append(_build_section_banner(f"{tm['icon']} 區段 {t_num}：{tm['title']}", sub_lbl, is_warn=is_bear_t4))
            for i, entry in enumerate(items):
                if i > 0:
                    out.append({"type": "separator", "color": "#E2E8F0"})
                sid = str(entry["stock_id"]).strip()
                snap = snapshots_by_sid.get(sid) or {
                    "stock_id": sid,
                    "stock_name": entry.get("name", sid),
                    "report_href": f"https://histock.tw/stock/{sid}",
                    "data_fallback": True,
                }
                out.append(_build_stock_block(entry, snap, signals_by_sid[sid]))
        if not out:
            out.append({"type": "text", "text": "目前無符合條件標的", "size": "xs", "color": "#64748B"})
        return out

    b1_body = _build_tier_block((1, 2))
    b2_body = _build_tier_block((3, 4))

    warn_suffix = "｜⚠️即時補抓" if stale_cache_warning else ""
    sub1 = f"{trade_date}｜🔴 {tally['red']}警戒・🟢 {tally['green']}轉強・🟡 {tally['amber']}觀察{warn_suffix}"
    e_date = str(meta.get("elite_date") or "—")
    s_week = str(meta.get("screener_week") or "—")
    sub2 = f"神算基準 {e_date}｜週報基準 {s_week}"

    elite_url = f"{PAGES_BASE}/reports/elite_radar/elite_broker_daily_{e_date.replace('-', '')}.html" if len(e_date) >= 10 else PAGES_BASE
    footer_btns = [
        {"type": "button", "style": "primary", "color": "#312E81", "height": "sm", "action": {"type": "uri", "label": "戰報總覽", "uri": f"{PAGES_BASE}/"}},
        {"type": "button", "style": "secondary", "height": "sm", "action": {"type": "uri", "label": "神算日報", "uri": elite_url}},
    ]

    bubble1 = _make_night_bubble("🌙 盤後籌碼・庫存×關注", sub1, regime_txt, regime_bg, b1_body)
    bubble2 = _make_night_bubble("🌙 盤後籌碼・神算×週報", sub2, regime_txt, regime_bg, b2_body, footer_buttons=footer_btns)
    carousel = {"type": "carousel", "contents": [bubble1, bubble2]}
    errs = _validate_flex_no_empty_text(carousel)
    if errs:
        raise ValueError(f"LINE Flex validation failed: {errs[:5]}")
    return alt_text, carousel, tally


def main() -> int:
    parser = argparse.ArgumentParser(description="Send unified 4-tier post-market LINE Flex radar")
    parser.add_argument("--dry-run", action="store_true", help="Print preview & byte size without pushing to LINE")
    parser.add_argument("--date", type=str, default="", help="Override target trade date (YYYY-MM-DD)")
    parser.add_argument("--no-fallback", action="store_true", help="Skip live fallback fetch for missing snapshot stocks")
    args = parser.parse_args()

    wl = build_4tier_watchlist(include_private_details=False)
    tiers = wl["tiers"]
    all_rows = wl["all_rows"]
    meta = wl["meta"]
    if not all_rows:
        logger.warning("⚠️ 4 區段清單為空，略過盤後雷達推播。")
        return 0

    daily_data = _load_json_safe(DEFAULT_DAILY_RADAR_JSON)
    elite_data = _load_json_safe(DEFAULT_ELITE_RADAR_JSON)
    market_regime = elite_data.get("market_regime_0050") or {}

    expected_date = args.date.strip() or (fetch_latest_trade_date() or datetime.datetime.now(TW_TZ).strftime("%Y-%m-%d"))
    cached_date = str(daily_data.get("trade_date") or "").strip()
    stale_cache_warning = False
    if cached_date and cached_date == expected_date:
        target_date = cached_date
        cached_stocks = daily_data.get("stocks") or {}
    else:
        target_date = expected_date
        cached_stocks = {}
        stale_cache_warning = True
        if cached_date:
            logger.warning(f"⚠️ latest_daily_radar.json 基準日 ({cached_date}) 落後目標日 ({expected_date})，改走即時補抓並標示備援")
        else:
            logger.warning(f"⚠️ 尚未找到 latest_daily_radar.json，改走即時補抓 ({expected_date})")

    db_obj = None
    etf_diffs: Dict[str, Any] = {}
    spo_map: Dict[str, Any] = {}
    ann_events: List[Dict[str, Any]] = []
    need_fallback = any(str(r["stock_id"]).strip() not in cached_stocks for r in all_rows)
    if need_fallback and not args.no_fallback:
        try:
            from src.db import ChipDatabase
            db_obj = ChipDatabase()
            etf_diffs = compute_etf_constituent_diffs(db_obj)
        except Exception:
            db_obj = None
        try:
            spo_map = fetch_spo_events_map()
        except Exception:
            spo_map = {}
        try:
            ann_events = load_etf_announcement_events()
        except Exception:
            ann_events = []

    snapshots_by_sid: Dict[str, Dict[str, Any]] = {}
    fallback_cnt = 0
    for row in all_rows:
        sid = str(row["stock_id"]).strip()
        if sid in cached_stocks:
            snapshots_by_sid[sid] = cached_stocks[sid]
        elif not args.no_fallback:
            logger.info(f"ℹ️ {sid} {row.get('name', '')} 不在 latest_daily_radar.json，執行輕量補抓")
            snapshots_by_sid[sid] = _build_fallback_snapshot(row, target_date, db_obj, spo_map, etf_diffs, ann_events)
            fallback_cnt += 1
        else:
            snapshots_by_sid[sid] = {"stock_id": sid, "stock_name": row.get("name", sid), "report_href": f"https://histock.tw/stock/{sid}", "data_fallback": True}
            fallback_cnt += 1

    alt_text, carousel, tally = build_postmarket_radar_carousel(
        target_date, tiers, snapshots_by_sid, meta, market_regime=market_regime, stale_cache_warning=stale_cache_warning
    )
    payload_bytes = len(json.dumps(carousel, ensure_ascii=False).encode("utf-8"))
    print(f"=== 4-TIER POST-MARKET RADAR ({target_date}) ===")
    print(f"altText: {alt_text}")
    print(f"stocks={len(all_rows)} | fallback={fallback_cnt} | tally={tally} | bytes={payload_bytes}")
    for t_num in (1, 2, 3, 4):
        for r in tiers.get(t_num) or []:
            sid = str(r["stock_id"])
            snap = snapshots_by_sid[sid]
            sig = evaluate_postmarket_stock_signal(snap)
            print(f"  [T{t_num}] {sid} {r.get('name','')} -> {sig['label']} | {sig['action_hint']}")

    if args.dry_run:
        print("[DRY-RUN] 已略過實際發送 LINE。")
        return 0

    fallback_text = f"{alt_text}\n線上總覽：{PAGES_BASE}/"
    res = send_line_flex(alt_text, carousel, fallback_text=fallback_text, sender_name="JK 金牛盤後雷達")
    print("LINE push result:", json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
