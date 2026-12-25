"""
Per-Stock Custom Key Broker Watchdog
====================================
Monitors empirically verified key broker habits stored in `data/custom_key_brokers.json`
for tracked stocks (e.g., 9933, 6782, 2301, 2618) and generates actionable forecasts &
entry/exit recommendations inside Daily & Weekly reports whenever any watched broker
exceeds its calibrated 1D or 5D net-volume threshold.
"""

import datetime
import json
import logging
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

DEFAULT_REGISTRY_PATH = Path(__file__).resolve().parent.parent / "data" / "custom_key_brokers.json"
_REGISTRY_CACHE: Optional[Dict[str, Any]] = None


def load_custom_key_brokers(
    path: Optional[Path] = None, force_reload: bool = False
) -> Dict[str, Any]:
    """Load and cache `data/custom_key_brokers.json` with safe empty fallback."""
    global _REGISTRY_CACHE
    target = path or DEFAULT_REGISTRY_PATH
    if _REGISTRY_CACHE is not None and not force_reload and path is None:
        return _REGISTRY_CACHE
    if not target.exists():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            if path is None:
                _REGISTRY_CACHE = data
            return data
    except Exception as exc:
        logger.warning(f"讀取專屬關鍵分點清單失敗 ({target}): {exc}")
    return {}


def _extract_from_windows_metrics(
    windows_metrics: Dict[int, Dict[str, Any]], window: int
) -> Dict[str, int]:
    out: Dict[str, int] = {}
    wm = (windows_metrics or {}).get(window) or {}
    for row in wm.get("top_buyers") or []:
        bn = str(row.get("broker_name") or "").strip()
        if bn:
            out[bn] = abs(int(row.get("net_shares") or 0))
    for row in wm.get("top_sellers") or []:
        bn = str(row.get("broker_name") or "").strip()
        if bn:
            out[bn] = -abs(int(row.get("net_shares") or 0))
    return out


def _query_db_broker_1d_5d(
    db: Any, stock_id: str, anchor_date: Optional[str], broker_names: List[str]
) -> Tuple[Dict[str, int], Dict[str, int]]:
    """Best-effort supplement 1D and 5D net shares from `broker_daily_ledger`."""
    d1_map: Dict[str, int] = {}
    d5_map: Dict[str, int] = {}
    if db is None or not broker_names:
        return d1_map, d5_map
    conn = None
    owns_conn = False
    try:
        if hasattr(db, "conn") and db.conn is not None:
            conn = db.conn
        elif hasattr(db, "db_path") and db.db_path:
            conn = sqlite3.connect(str(db.db_path))
            owns_conn = True
        else:
            return d1_map, d5_map
        cur = conn.cursor()
        if anchor_date:
            d_rows = cur.execute(
                "SELECT DISTINCT trade_date FROM broker_daily_ledger "
                "WHERE stock_id=? AND trade_date<=? ORDER BY trade_date DESC LIMIT 5",
                (stock_id, anchor_date),
            ).fetchall()
        else:
            d_rows = cur.execute(
                "SELECT DISTINCT trade_date FROM broker_daily_ledger "
                "WHERE stock_id=? ORDER BY trade_date DESC LIMIT 5",
                (stock_id,),
            ).fetchall()
        dates = [str(r[0]) for r in d_rows if r and r[0]]
        if anchor_date and dates:
            try:
                anchor_dt = datetime.date.fromisoformat(str(anchor_date)[:10])
                dates = [
                    d for d in dates
                    if (anchor_dt - datetime.date.fromisoformat(d[:10])).days <= 14
                ]
            except (ValueError, TypeError) as exc:
                logger.warning(f"關鍵分點日期過濾失敗 ({stock_id}): {exc}")
        if not dates:
            return d1_map, d5_map
        latest_d = dates[0]
        placeholders = ",".join("?" for _ in broker_names)

        # 1D exact on latest_d (matches anchor_date if present)
        if not anchor_date or latest_d == anchor_date:
            rows_1d = cur.execute(
                f"SELECT broker_name, net_shares FROM broker_daily_ledger "
                f"WHERE stock_id=? AND trade_date=? AND broker_name IN ({placeholders})",
                [stock_id, latest_d] + broker_names,
            ).fetchall()
            for bn, net in rows_1d:
                d1_map[str(bn).strip()] = int(net or 0)

        # 5D sum across up to 5 latest distinct trading dates
        d_placeholders = ",".join("?" for _ in dates)
        rows_5d = cur.execute(
            f"SELECT broker_name, SUM(net_shares) FROM broker_daily_ledger "
            f"WHERE stock_id=? AND trade_date IN ({d_placeholders}) "
            f"AND broker_name IN ({placeholders}) GROUP BY broker_name",
            [stock_id] + dates + broker_names,
        ).fetchall()
        for bn, net_sum in rows_5d:
            d5_map[str(bn).strip()] = int(net_sum or 0)
    except Exception as exc:
        logger.debug(f"查詢 {stock_id} 專屬關鍵分點帳本失敗: {exc}")
    finally:
        if owns_conn and conn is not None:
            conn.close()
    return d1_map, d5_map


def evaluate_custom_broker_alerts(
    stock_id: str,
    windows_metrics: Optional[Dict[int, Dict[str, Any]]] = None,
    db: Any = None,
    anchor_date: Optional[str] = None,
    registry: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Evaluate tracked custom key brokers for a stock and return actionable alerts."""
    sid = str(stock_id or "").strip()
    reg = registry if registry is not None else load_custom_key_brokers()
    profile = reg.get(sid) if isinstance(reg, dict) else None
    if not isinstance(profile, dict) or not profile.get("brokers"):
        return {
            "has_profile": False,
            "stock_id": sid,
            "dna_label": "",
            "summary_rule": "",
            "alerts": [],
            "overall_tone": "none",
            "overall_action_summary": "",
            "prompt_summary": "無專屬關鍵分點追蹤清單",
        }

    brokers_cfg: List[Dict[str, Any]] = list(profile.get("brokers") or [])
    broker_names = [str(b.get("broker_name") or "").strip() for b in brokers_cfg if b.get("broker_name")]

    m1 = _extract_from_windows_metrics(windows_metrics or {}, 1)
    m5 = _extract_from_windows_metrics(windows_metrics or {}, 5)
    db1, db5 = _query_db_broker_1d_5d(db, sid, anchor_date, broker_names)

    alerts: List[Dict[str, Any]] = []
    for cfg in brokers_cfg:
        bn = str(cfg.get("broker_name") or "").strip()
        if not bn:
            continue
        net_1d = int(m1.get(bn, db1.get(bn, 0)))
        net_5d = int(m5.get(bn, db5.get(bn, 0)))
        min_1d = int(cfg.get("min_1d_lots") or 100)
        min_5d = int(cfg.get("min_5d_lots") or 300)

        hit_1d = abs(net_1d) >= min_1d
        hit_5d = abs(net_5d) >= min_5d
        if not (hit_1d or hit_5d):
            continue

        if hit_1d:
            direction = "BUY" if net_1d > 0 else "SELL"
        else:
            direction = "BUY" if net_5d > 0 else "SELL"

        if direction == "BUY":
            action = str(cfg.get("on_buy_action") or "").strip()
            tone = str(cfg.get("on_buy_tone") or "bull").strip()
        else:
            action = str(cfg.get("on_sell_action") or "").strip()
            tone = str(cfg.get("on_sell_tone") or "warn").strip()

        # 若單日反向小動作沒有設定行動，但近 5 日已觸發反向警報（如賣頂高手 5D 大賣後 1D 小買），仍保留 5D 警報
        if not action and hit_1d and hit_5d:
            alt_dir = "BUY" if net_5d > 0 else "SELL"
            if alt_dir != direction:
                direction = alt_dir
                if direction == "BUY":
                    action = str(cfg.get("on_buy_action") or "").strip()
                    tone = str(cfg.get("on_buy_tone") or "bull").strip()
                else:
                    action = str(cfg.get("on_sell_action") or "").strip()
                    tone = str(cfg.get("on_sell_tone") or "warn").strip()

        if not action:
            continue

        impact_score = abs(net_1d) * 2 + abs(net_5d)
        alerts.append(
            {
                "broker_name": bn,
                "category": str(cfg.get("category") or ""),
                "role": str(cfg.get("role") or ""),
                "stats": str(cfg.get("stats") or ""),
                "direction": direction,
                "net_1d": net_1d,
                "net_5d": net_5d,
                "action": action,
                "tone": tone,
                "impact_score": impact_score,
            }
        )

    alerts.sort(key=lambda x: x["impact_score"], reverse=True)

    bull_cnt = sum(1 for a in alerts if a["tone"] == "bull")
    bear_cnt = sum(1 for a in alerts if a["tone"] in ("danger", "warn"))
    if not alerts:
        overall_tone = "neutral"
        overall_summary = "今日專屬關鍵分點皆未達大額門檻，維持既有區間與均線紀律操作。"
        prompt_summary = f"專屬關鍵分點今日無大額異動（{profile.get('summary_rule', '')}）"
    else:
        if bear_cnt > bull_cnt and bear_cnt >= 1:
            overall_tone = "danger" if any(a["tone"] == "danger" for a in alerts) else "warn"
            overall_summary = f"偏警戒（{bear_cnt} 家空方/調節訊號 vs {bull_cnt} 家偏多）：建議控制部位、避免追高，留意反壓與防守位。"
        elif bull_cnt > bear_cnt and bull_cnt >= 1:
            overall_tone = "bull"
            overall_summary = f"偏多共振（{bull_cnt} 家鎖碼/點火訊號 vs {bear_cnt} 家調節）：籌碼具支撐，逢震盪回測均線可偏多留意。"
        else:
            overall_tone = "mixed"
            overall_summary = f"多空對作（{bull_cnt} 家偏多 vs {bear_cnt} 家調節）：主力換手激烈，宜區間高出低進並嚴守關鍵均線。"

        compact_items = [
            f"{a['broker_name']}({a['role']}, 1D{a['net_1d']:+,}/5D{a['net_5d']:+,}張)→{a['action']}"
            for a in alerts[:5]
        ]
        prompt_summary = f"[{profile.get('dna_label', '')}] {overall_summary} ｜ " + "；".join(compact_items)

    return {
        "has_profile": True,
        "stock_id": sid,
        "dna_label": str(profile.get("dna_label") or ""),
        "summary_rule": str(profile.get("summary_rule") or ""),
        "alerts": alerts,
        "overall_tone": overall_tone,
        "overall_action_summary": overall_summary,
        "prompt_summary": prompt_summary,
    }
