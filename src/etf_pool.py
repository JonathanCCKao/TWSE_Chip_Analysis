import re
import logging
from datetime import datetime
from typing import Dict, Any, List, Optional
import requests

from src.db import ChipDatabase

logger = logging.getLogger(__name__)

# 預設 4 檔風格互補 ETF（涵蓋主動型、動能高息、中小型成長，涵蓋如 6782 視陽 / 9933 中鼎等中小型潛力股）
DEFAULT_ETF_POOL = [
    {"code": "00984A", "name": "主動安聯台灣高息", "style": "主動高息"},
    {"code": "00944", "name": "野村臺灣趨勢動能高息", "style": "動能高息"},
    {"code": "00733", "name": "富邦臺灣中小", "style": "中小型成長"},
    {"code": "00981A", "name": "主動統一台股增長", "style": "主動成長"},
]


def _fetch_etf_from_etfinfo(etf_code: str) -> List[Dict[str, Any]]:
    """從 etfinfo.tw 頁面內嵌 Nuxt 資料解析完整成分股清單"""
    url = f"https://www.etfinfo.tw/etf/{etf_code}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    try:
        r = requests.get(url, headers=headers, timeout=15)
        if r.status_code != 200:
            logger.warning(f"抓取 ETF {etf_code} 失敗: HTTP {r.status_code}")
            return []
        # Nuxt payload 格式: "3017","奇鋐",3.97
        matches = re.findall(r'"(\d{4})","([^"]{1,20})",([\d.]+)', r.text)
        seen = set()
        items: List[Dict[str, Any]] = []
        for code, name, weight_str in matches:
            if code in seen:
                continue
            # 過濾掉明顯非個股的年份數字 (如 2025, 2026)
            if code.startswith(("19", "20")) and len(name) <= 1:
                continue
            try:
                w = float(weight_str)
            except ValueError:
                continue
            if w <= 0 or w > 50:
                continue
            seen.add(code)
            items.append({
                "stock_id": code,
                "stock_name": name,
                "weight": round(w, 2),
            })
        return items
    except Exception as e:
        logger.error(f"解析 ETF {etf_code} 成分股異常: {e}")
        return []


def load_etf_universe(
    db: ChipDatabase,
    etfs: Optional[List[Dict[str, str]]] = None,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """
    載入多檔互補 ETF 成分股聯集，支援以「月份 (YYYY-MM)」為單位快取於 SQLite，
    每月自動重新檢視更新成分股清單。
    """
    etf_defs = etfs or DEFAULT_ETF_POOL
    month_str = datetime.now().strftime("%Y-%m")
    universe: Dict[str, Dict[str, Any]] = {}
    etf_stats: List[Dict[str, Any]] = []

    for e in etf_defs:
        code = e["code"]
        items = None if force_refresh else db.get_etf_constituents_cache(code, month_str)
        if items is None:
            logger.info(f"🔄 [ETF Pool] 抓取 {code} {e['name']} 最新成分股清單 (月度檢視: {month_str})...")
            items = _fetch_etf_from_etfinfo(code)
            if items:
                db.save_etf_constituents_cache(code, month_str, items)
        else:
            logger.info(f"⚡ [ETF Pool Cache] {code} {e['name']} 命中 {month_str} 快取 ({len(items)} 檔)")

        etf_stats.append({
            "code": code,
            "name": e["name"],
            "style": e.get("style", ""),
            "count": len(items or []),
        })

        for it in (items or []):
            sid = it["stock_id"]
            if sid not in universe:
                universe[sid] = {
                    "stock_id": sid,
                    "stock_name": it["stock_name"],
                    "etfs": [],
                    "total_etf_weight": 0.0,
                }
            universe[sid]["etfs"].append({
                "code": code,
                "name": e["name"],
                "weight": it["weight"],
            })
            universe[sid]["total_etf_weight"] = round(
                universe[sid]["total_etf_weight"] + it["weight"], 2
            )

    return {
        "month": month_str,
        "etf_stats": etf_stats,
        "stocks": universe,
    }
