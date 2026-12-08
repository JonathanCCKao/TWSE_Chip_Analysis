import re
import logging
from datetime import datetime
from typing import Dict, Any, List, Optional
import requests

from src.db import ChipDatabase

logger = logging.getLogger(__name__)

# 台股規模前十大主動式 ETF（排除海外全球型）＋ 保留 00944（動能高息）與 00733（中小型成長），共 12 檔
DEFAULT_ETF_POOL = [
    {"code": "00981A", "name": "主動統一台股增長", "style": "主動成長"},
    {"code": "00406A", "name": "主動中信台灣收益", "style": "主動收益"},
    {"code": "00403A", "name": "主動統一升級50", "style": "主動市值"},
    {"code": "00991A", "name": "主動復華未來50", "style": "主動未來"},
    {"code": "00992A", "name": "主動群益科技創新", "style": "主動科技"},
    {"code": "00982A", "name": "主動群益台灣強棒", "style": "主動強棒"},
    {"code": "00400A", "name": "主動國泰動能高息", "style": "主動動能"},
    {"code": "00985A", "name": "主動野村台灣50", "style": "主動增強"},
    {"code": "00980A", "name": "主動野村臺灣優選", "style": "主動優選"},
    {"code": "00984A", "name": "主動安聯台灣高息", "style": "主動高息"},
    {"code": "00944", "name": "野村臺灣趨勢動能高息", "style": "動能高息"},
    {"code": "00733", "name": "富邦臺灣中小", "style": "中小型成長"},
]

# 若無法即時取得 0050 權重清單時的備援台灣市值前 20 大權值股
FALLBACK_MEGA_CAP_IDS = {
    "2330", "2454", "2317", "2308", "3711", "1303", "2891", "2881", "2303", "3037",
    "2882", "3017", "2887", "2345", "2885", "2382", "2412", "2884", "2327", "2886",
}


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
            if w <= 0 or w > 95:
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


def load_mega_cap_exclusions(
    db: ChipDatabase,
    top_n: int = 20,
    force_refresh: bool = False,
) -> set:
    """以 0050 權重前 top_n 大成分股作為台灣超大型權值股排除清單（按月快取）。"""
    if top_n <= 0:
        return set()
    month_str = datetime.now().strftime("%Y-%m")
    items = None if force_refresh else db.get_etf_constituents_cache("0050", month_str)
    if items is None:
        items = _fetch_etf_from_etfinfo("0050")
        if items:
            db.save_etf_constituents_cache("0050", month_str, items)
    if not items:
        return set(FALLBACK_MEGA_CAP_IDS)
    ranked = sorted(items, key=lambda x: float(x.get("weight", 0.0)), reverse=True)
    return {str(it["stock_id"]).strip() for it in ranked[:top_n]}


def load_etf_universe(
    db: ChipDatabase,
    etfs: Optional[List[Dict[str, str]]] = None,
    force_refresh: bool = False,
    exclude_mega_cap_top_n: int = 20,
) -> Dict[str, Any]:
    """
    載入多檔互補 ETF 成分股聯集，支援以「月份 (YYYY-MM)」為單位快取於 SQLite，
    每月自動重新檢視更新成分股清單，並可自動排除台灣市值前 N 大超大型權值股。
    """
    etf_defs = etfs or DEFAULT_ETF_POOL
    month_str = datetime.now().strftime("%Y-%m")
    mega_cap_ids = load_mega_cap_exclusions(db, top_n=exclude_mega_cap_top_n, force_refresh=force_refresh)
    universe: Dict[str, Dict[str, Any]] = {}
    etf_stats: List[Dict[str, Any]] = []
    excluded_hits = set()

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
            if sid in mega_cap_ids:
                excluded_hits.add(sid)
                continue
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

    if excluded_hits:
        logger.info(f"🛡️ [Mega-Cap Filter] 已排除 {len(excluded_hits)} 檔台灣市值前 {exclude_mega_cap_top_n} 大超大型權值股")

    return {
        "month": month_str,
        "etf_stats": etf_stats,
        "stocks": universe,
        "excluded_mega_caps": sorted(excluded_hits),
    }
