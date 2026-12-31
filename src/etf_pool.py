import calendar
import json
import re
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Any, List, Optional
import requests

from src.db import ChipDatabase

logger = logging.getLogger(__name__)

# 台股規模前十大主動式 ETF（排除海外全球型）＋ 保留 00944（動能高息）、00733（中小型成長）＋ 5 檔經典高息/價值 ETF（涵蓋百元以下非純AI績優股），共 17 檔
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
    {"code": "00713", "name": "元大台灣高息低波", "style": "高息低波"},
    {"code": "00918", "name": "大華優利高填息30", "style": "高填息"},
    {"code": "00929", "name": "復華台灣科技優息", "style": "科技優息"},
    {"code": "0056", "name": "元大高股息", "style": "經典高息"},
    {"code": "00919", "name": "群益台灣精選高息", "style": "精選高息"},
]

HIGH_DIV_AUX_ETFS = frozenset({"00713", "00918", "00929", "0056", "00919"})


def is_high_div_only_stock(etfs: List[Any]) -> bool:
    """Return True when a stock belongs exclusively to the 5 auxiliary high-dividend ETFs."""
    codes: List[str] = []
    for e in etfs or []:
        if isinstance(e, dict):
            code = str(e.get("code") or "").strip()
        else:
            code = str(e or "").strip()
        if code:
            codes.append(code)
    return bool(codes) and all(c in HIGH_DIV_AUX_ETFS for c in codes)

# 若無法即時取得 0050 權重清單時的備援台灣市值前 20 大權值股 (依市值排序)
FALLBACK_MEGA_CAP_IDS = [
    "2330", "2454", "2317", "2308", "3711", "1303", "2891", "2881", "2303", "3037",
    "2882", "3017", "2887", "2345", "2885", "2382", "2412", "2884", "2327", "2886",
]
FALLBACK_MEGA_CAP_NAMES: Dict[str, str] = {
    "2330": "台積電", "2454": "聯發科", "2317": "鴻海", "2308": "台達電", "3711": "日月光投控",
    "1303": "南亞", "2891": "中信金", "2881": "富邦金", "2303": "聯電", "3037": "欣興",
    "2882": "國泰金", "3017": "奇鋐", "2887": "台新金", "2345": "智邦", "2885": "元大金",
    "2382": "廣達", "2412": "中華電", "2884": "玉山金", "2327": "國巨", "2886": "兆豐金",
}
_STOCK_CODE_RE = re.compile(r"^[1-9]\d{3}$")
_TW_TZ = timezone(timedelta(hours=8))


def _parse_nuxt_etf_holdings(html_text: str) -> List[Dict[str, Any]]:
    """Parse Nuxt 3 `__NUXT_DATA__` devalue flat-array payload into exact stock holdings."""
    m = re.search(r'<script[^>]*id="__NUXT_DATA__"[^>]*>(.*?)</script>', html_text, flags=re.S)
    if not m:
        return []
    try:
        arr = json.loads(m.group(1))
    except Exception:
        return []
    if not isinstance(arr, list):
        return []

    def _resolve(val: Any, depth: int = 0) -> Any:
        if depth >= 6:
            return val
        if isinstance(val, int) and not isinstance(val, bool) and 0 <= val < len(arr):
            return _resolve(arr[val], depth + 1)
        return val

    seen = set()
    items: List[Dict[str, Any]] = []
    for el in arr:
        if not isinstance(el, dict):
            continue
        if not ("code" in el and "name" in el and "weight" in el and "assetType" in el):
            continue
        asset_type = str(_resolve(el.get("assetType")) or "").strip().lower()
        if asset_type != "stock":
            continue
        code = str(_resolve(el.get("code")) or "").strip()
        if not _STOCK_CODE_RE.match(code) or code in seen:
            continue
        name = str(_resolve(el.get("name")) or "").strip()
        raw_w = _resolve(el.get("weight"))
        try:
            w = float(raw_w)
        except Exception:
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


def _fetch_etf_from_etfinfo(etf_code: str) -> List[Dict[str, Any]]:
    """從 etfinfo.tw 頁面內嵌 Nuxt `__NUXT_DATA__` 資料解析完整成分股清單"""
    url = f"https://www.etfinfo.tw/etf/{etf_code}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    try:
        r = requests.get(url, headers=headers, timeout=15)
        if r.status_code != 200:
            logger.warning(f"抓取 ETF {etf_code} 失敗: HTTP {r.status_code}")
            return []
        nuxt_items = _parse_nuxt_etf_holdings(r.text)
        if nuxt_items:
            return [it for it in nuxt_items if str(it.get("stock_id") or "").strip() != str(etf_code).strip()]
        # 僅在頁面無 __NUXT_DATA__ 時退回正則備援並強制過濾合法台股代碼
        logger.warning(f"ETF {etf_code} 未找到 __NUXT_DATA__，改用正則備援解析（可能漏抓相同權重個股）")
        matches = re.findall(r'"([1-9]\d{3})","([^"]{1,20})",([\d.]+)', r.text)
        seen = set()
        items: List[Dict[str, Any]] = []
        for code, name, weight_str in matches:
            if code in seen or code == str(etf_code).strip():
                continue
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


def _prev_month_str(now_tw: datetime) -> str:
    first = now_tw.replace(day=1)
    return (first - timedelta(days=1)).strftime("%Y-%m")


def load_mega_cap_exclusions(
    db: ChipDatabase,
    top_n: int = 20,
    force_refresh: bool = False,
) -> set:
    """以 0050 權重前 top_n 大成分股作為台灣超大型權值股排除清單（按月快取，UTC+8）。"""
    if top_n <= 0:
        return set()
    now_tw = datetime.now(_TW_TZ)
    month_str = now_tw.strftime("%Y-%m")
    items = None if force_refresh else db.get_etf_constituents_cache("0050", month_str)
    if items is None:
        items = _fetch_etf_from_etfinfo("0050")
        if items and len(items) >= 40 and not any(str(it.get("stock_id") or "").strip() == "0050" for it in items):
            db.save_etf_constituents_cache("0050", month_str, items, snapshot_date=now_tw.strftime("%Y-%m-%d"))
        else:
            if items:
                logger.warning(f"⚠️ 0050 抓取疑似殘缺 ({len(items)} 檔)，拒絕寫入月快取")
            prev_m = _prev_month_str(now_tw)
            items = db.get_etf_constituents_cache("0050", prev_m)
            if items:
                logger.warning(f"⚠️ 無法更新 0050 ({month_str})，暫用上月快取 ({prev_m})")
    if not items:
        return set(FALLBACK_MEGA_CAP_IDS[:top_n])
    ranked = sorted(items, key=lambda x: float(x.get("weight", 0.0)), reverse=True)
    return {str(it["stock_id"]).strip() for it in ranked[:top_n]}


def load_mega_cap_stocks(
    db: ChipDatabase,
    top_n: int = 20,
    force_refresh: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """載入台灣 50 前 top_n 大權值股供 52 週集保生命週期雷達獨立掃描（不汙染小股本 B1 嚴選與回測池）。"""
    if top_n <= 0:
        return {}
    now_tw = datetime.now(_TW_TZ)
    month_str = now_tw.strftime("%Y-%m")
    items = None if force_refresh else db.get_etf_constituents_cache("0050", month_str)
    if items is None:
        items = _fetch_etf_from_etfinfo("0050")
        if items and len(items) >= 40 and not any(str(it.get("stock_id") or "").strip() == "0050" for it in items):
            db.save_etf_constituents_cache("0050", month_str, items, snapshot_date=now_tw.strftime("%Y-%m-%d"))
        else:
            prev_m = _prev_month_str(now_tw)
            items = db.get_etf_constituents_cache("0050", prev_m)
    out: Dict[str, Dict[str, Any]] = {}
    if not items:
        for sid in FALLBACK_MEGA_CAP_IDS[:top_n]:
            out[sid] = {
                "stock_id": sid,
                "stock_name": FALLBACK_MEGA_CAP_NAMES.get(sid, sid),
                "etfs": [{"code": "0050", "name": "台灣50權值", "weight": 0.0}],
                "total_etf_weight": 0.0,
                "is_mega_cap": True,
            }
        return out
    ranked = sorted(items, key=lambda x: float(x.get("weight", 0.0)), reverse=True)
    for it in ranked[:top_n]:
        sid = str(it["stock_id"]).strip()
        w = round(float(it.get("weight", 0.0) or 0.0), 2)
        name = str(it.get("stock_name") or FALLBACK_MEGA_CAP_NAMES.get(sid, sid)).strip()
        out[sid] = {
            "stock_id": sid,
            "stock_name": name,
            "etfs": [{"code": "0050", "name": "台灣50權值", "weight": w}],
            "total_etf_weight": w,
            "is_mega_cap": True,
        }
    return out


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
    now_tw = datetime.now(_TW_TZ)
    month_str = now_tw.strftime("%Y-%m")
    prev_m = _prev_month_str(now_tw)
    mega_cap_ids = load_mega_cap_exclusions(db, top_n=exclude_mega_cap_top_n, force_refresh=force_refresh)
    universe: Dict[str, Dict[str, Any]] = {}
    etf_stats: List[Dict[str, Any]] = []
    excluded_hits = set()

    sched_min_map = {e["code"]: int(e.get("expected_min_count", 20)) for e in MAJOR_PASSIVE_ETF_SCHEDULES}
    for e in etf_defs:
        code = e["code"]
        min_cnt = sched_min_map.get(code, 20)
        items = None if force_refresh else db.get_etf_constituents_cache(code, month_str)
        if items is None:
            logger.info(f"🔄 [ETF Pool] 抓取 {code} {e['name']} 最新成分股清單 (月度檢視: {month_str})...")
            raw_items = _fetch_etf_from_etfinfo(code)
            cleaned = [it for it in (raw_items or []) if str(it.get("stock_id") or "").strip() != code]
            if len(cleaned) >= min_cnt:
                items = cleaned
                db.save_etf_constituents_cache(code, month_str, items, snapshot_date=now_tw.strftime("%Y-%m-%d"))
            else:
                if raw_items:
                    logger.warning(f"⚠️ ETF {code} 本月抓取疑似殘缺 ({len(cleaned)}<{min_cnt} 檔)，拒絕覆寫月快取")
                prev_items = db.get_etf_constituents_cache(code, prev_m)
                if prev_items:
                    logger.warning(f"⚠️ ETF {code} 本月抓取失敗，降級沿用上月快取 ({prev_m}, {len(prev_items)} 檔)")
                    items = prev_items
                else:
                    items = []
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


# 台股主要被動／高股息 ETF 定期換股與權重再平衡日曆（影響投信連續大買／大賣之核心來源）
MAJOR_PASSIVE_ETF_SCHEDULES: List[Dict[str, Any]] = [
    {
        "code": "0050",
        "name": "元大台灣50",
        "review_months": [3, 6, 9, 12],
        "rule": "third_friday",
        "transition_days": 5,
        "expected_min_count": 48,
    },
    {
        "code": "0056",
        "name": "元大高股息",
        "review_months": [6, 12],
        "rule": "third_friday",
        "transition_days": 12,
        "expected_min_count": 48,
    },
    {
        "code": "00878",
        "name": "國泰永續高股息",
        "review_months": [5, 11],
        "rule": "month_end",
        "transition_days": 7,
        "expected_min_count": 28,
    },
    {
        "code": "00919",
        "name": "群益台灣精選高息",
        "review_months": [5, 12],
        "rule": "mid_month",
        "effective_day": 17,
        "transition_days": 14,
        "expected_min_count": 30,
    },
    {
        "code": "00918",
        "name": "大華優利高填息30",
        "review_months": [6, 12],
        "rule": "mid_month",
        "effective_day": 18,
        "transition_days": 12,
        "expected_min_count": 28,
    },
    {
        "code": "00713",
        "name": "元大台灣高息低波",
        "review_months": [6, 12],
        "rule": "mid_month",
        "effective_day": 18,
        "transition_days": 12,
        "expected_min_count": 48,
    },
    {
        "code": "00940",
        "name": "元大台灣價值高息",
        "review_months": [5, 11],
        "rule": "mid_month",
        "effective_day": 18,
        "transition_days": 12,
        "expected_min_count": 45,
    },
    {
        "code": "00929",
        "name": "復華台灣科技優息",
        "review_months": [6],
        "rule": "mid_month",
        "effective_day": 20,
        "transition_days": 12,
        "expected_min_count": 38,
    },
    {
        "code": "00939",
        "name": "統一台灣高息動能",
        "review_months": [5],
        "rule": "month_end",
        "transition_days": 10,
        "expected_min_count": 35,
    },
]


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    """回傳指定年月第 n 個 weekday (0=週一..4=週五) 之日期"""
    first_wd, days_in_month = calendar.monthrange(year, month)
    day = 1 + (weekday - first_wd) % 7 + (n - 1) * 7
    day = min(day, days_in_month)
    return date(year, month, day)


def _last_business_day_of_month(year: int, month: int) -> date:
    """回傳指定年月最後一個工作日（排除週六日）"""
    _, days_in_month = calendar.monthrange(year, month)
    d = date(year, month, days_in_month)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def _shift_year_month(year: int, month: int, delta: int) -> tuple:
    idx = year * 12 + (month - 1) + delta
    return idx // 12, idx % 12 + 1


def _compute_etf_effective_date(etf_def: Dict[str, Any], year: int, month: int) -> date:
    rule = etf_def.get("rule", "mid_month")
    if rule == "third_friday":
        return _nth_weekday_of_month(year, month, 4, 3)
    if rule == "month_end":
        return _last_business_day_of_month(year, month)
    days_in_month = calendar.monthrange(year, month)[1]
    d = date(year, month, min(int(etf_def.get("effective_day", 17)), days_in_month))
    if d.weekday() == 5:
        d += timedelta(days=2)
    elif d.weekday() == 6:
        d += timedelta(days=1)
    return d


def _load_official_transition_ends() -> Dict[str, List[Dict[str, str]]]:
    """Load official ETF transition_end overrides from data/etf_rebalance_events.json."""
    ev_path = Path(__file__).resolve().parent.parent / "data" / "etf_rebalance_events.json"
    out: Dict[str, List[Dict[str, str]]] = {}
    if not ev_path.exists():
        return out
    try:
        raw = json.loads(ev_path.read_text(encoding="utf-8"))
        events = raw if isinstance(raw, list) else (raw.get("events") if isinstance(raw, dict) else [])
        for ev in events or []:
            if not isinstance(ev, dict):
                continue
            code = str(ev.get("etf_code") or "").strip()
            eff = str(ev.get("effective_date") or "").strip()
            tend = str(ev.get("transition_end") or "").strip()
            if code and eff and tend:
                out.setdefault(code, []).append({"effective_date": eff, "transition_end": tend})
    except Exception:
        pass
    return out


def _evaluate_etf_window(etf_def: Dict[str, Any], ref_date: date) -> Optional[Dict[str, Any]]:
    """判斷參考日期是否落在該 ETF 之換股審核／生效／過渡期窗口內（優先採用官方 transition_end）"""
    review_months = set(etf_def.get("review_months", []))
    transition_days = int(etf_def.get("transition_days", 0))
    code = str(etf_def.get("code") or "").strip()
    official_ends = _load_official_transition_ends().get(code, [])
    for delta in (0, -1, 1):
        y, m = _shift_year_month(ref_date.year, ref_date.month, delta)
        if m not in review_months:
            continue
        eff_date = _compute_etf_effective_date(etf_def, y, m)
        active_start = eff_date - timedelta(days=5)
        active_end = eff_date + timedelta(days=max(3, transition_days))
        for oe in official_ends:
            try:
                oe_eff = date.fromisoformat(oe["effective_date"][:10])
                oe_end = date.fromisoformat(oe["transition_end"][:10])
                if abs((oe_eff - eff_date).days) <= 7:
                    eff_date = oe_eff
                    active_start = oe_eff - timedelta(days=5)
                    active_end = oe_end
                    break
            except Exception:
                continue
        upcoming_start = eff_date - timedelta(days=12)
        if active_start <= ref_date <= active_end:
            return {
                "status": "active_transition",
                "phase_label": "換股/權重調整執行期",
                "effective_date": eff_date.isoformat(),
                "transition_end": active_end.isoformat(),
                "window_desc": f"{eff_date.strftime('%m/%d')}生效前後({active_start.strftime('%m/%d')}~{active_end.strftime('%m/%d')})",
            }
        if upcoming_start <= ref_date < active_start:
            return {
                "status": "upcoming_review",
                "phase_label": "即將進入審核/換股期",
                "effective_date": eff_date.isoformat(),
                "transition_end": active_end.isoformat(),
                "window_desc": f"鄰近{eff_date.strftime('%m/%d')}定審生效({active_start.strftime('%m/%d')}~{active_end.strftime('%m/%d')})",
            }
    return None


def _build_all_tracked_etfs() -> List[Dict[str, str]]:
    """Combine DEFAULT_ETF_POOL (17) + extra passive giants from MAJOR_PASSIVE_ETF_SCHEDULES (4) = 21 ETFs."""
    seen = set()
    merged: List[Dict[str, str]] = []
    for e in DEFAULT_ETF_POOL:
        c = str(e.get("code") or "").strip()
        if c and c not in seen:
            seen.add(c)
            merged.append({"code": c, "name": str(e.get("name") or c), "style": str(e.get("style") or "")})
    for e in MAJOR_PASSIVE_ETF_SCHEDULES:
        c = str(e.get("code") or "").strip()
        if c and c not in seen:
            seen.add(c)
            merged.append({"code": c, "name": str(e.get("name") or c), "style": "被動/高股息"})
    return merged


ALL_TRACKED_ETFS: List[Dict[str, str]] = _build_all_tracked_etfs()
_TRACKED_ETF_NAME_MAP: Dict[str, str] = {e["code"]: e["name"] for e in ALL_TRACKED_ETFS}


def should_refresh_etf_snapshot(
    etf_def: Dict[str, Any],
    latest_snapshot_date: Optional[str],
    ref_date: Optional[date] = None,
) -> bool:
    """Return True when a giant passive ETF should refresh its dated snapshot (rebalance window awareness)."""
    rd = ref_date or datetime.now(_TW_TZ).date()
    if not latest_snapshot_date:
        return True
    try:
        latest_dt = datetime.strptime(str(latest_snapshot_date)[:10], "%Y-%m-%d").date()
    except Exception:
        return True
    if latest_dt >= rd:
        return False
    review_months = set(etf_def.get("review_months", []))
    transition_days = int(etf_def.get("transition_days", 10))
    for delta in (0, -1, 1):
        y, m = _shift_year_month(rd.year, rd.month, delta)
        if m not in review_months:
            continue
        eff_dt = _compute_etf_effective_date(etf_def, y, m)
        # Keep refreshing through the full 5-8 trading-day transition + settlement buffer
        if eff_dt <= rd <= eff_dt + timedelta(days=transition_days + 5):
            if latest_dt < eff_dt + timedelta(days=transition_days + 2):
                return True
        if eff_dt - timedelta(days=5) <= rd < eff_dt and (rd - latest_dt).days >= 2:
            return True
    win = _evaluate_etf_window(etf_def, rd)
    if win is None:
        return False
    return (rd - latest_dt).days >= 2


def _is_snapshot_diff_safe(
    etf_code: str,
    prev_items: List[Dict[str, Any]],
    latest_items: List[Dict[str, Any]],
    expected_min_count: int = 20,
) -> bool:
    """Reject corrupted/truncated legacy regex snapshots from producing false added/removed diffs."""
    code_c = str(etf_code).strip()
    if not prev_items or not latest_items:
        return False
    if any(str(it.get("stock_id") or "").strip() == code_c for it in prev_items):
        return False
    if any(str(it.get("stock_id") or "").strip() == code_c for it in latest_items):
        return False
    if len(prev_items) < expected_min_count or len(latest_items) < expected_min_count:
        return False
    if abs(len(latest_items) - len(prev_items)) > 12:
        return False
    return True


def refresh_rebalance_etf_snapshots(
    db: ChipDatabase,
    ref_date: Optional[date] = None,
    force_codes: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Preserve existing monthly caches into `etf_constituent_snapshots` first, then refresh any
    giant passive ETF currently in a rebalance window (or explicitly listed in `force_codes`).
    """
    rd = ref_date or datetime.now(_TW_TZ).date()
    month_str = rd.strftime("%Y-%m")
    today_iso = rd.isoformat()
    force_set = {str(c).strip() for c in (force_codes or []) if str(c).strip()}

    if db is None or not hasattr(db, "backfill_etf_snapshots_from_cache") or not hasattr(db, "get_etf_snapshot_history"):
        return {"ref_date": today_iso, "backfilled": 0, "refreshed": [], "skipped": [], "failed": []}
    backfilled = db.backfill_etf_snapshots_from_cache()
    refreshed: List[str] = []
    skipped: List[str] = []
    failed: List[str] = []

    for etf_def in MAJOR_PASSIVE_ETF_SCHEDULES:
        code = etf_def["code"]
        hist = db.get_etf_snapshot_history(code, limit=1)
        latest_date = hist[0]["snapshot_date"] if hist else None
        if code not in force_set and not should_refresh_etf_snapshot(etf_def, latest_date, ref_date=rd):
            skipped.append(code)
            continue
        try:
            items = _fetch_etf_from_etfinfo(code)
            min_cnt = int(etf_def.get("expected_min_count", 20))
            cleaned = [it for it in (items or []) if str(it.get("stock_id") or "").strip() != code]
            if len(cleaned) >= min_cnt:
                db.save_etf_constituents_cache(code, month_str, cleaned, snapshot_date=today_iso)
                db.save_etf_constituent_snapshot(code, today_iso, cleaned)
                refreshed.append(code)
                logger.info(f"🔄 [ETF Snapshot] 已刷新 {code} {etf_def['name']} ({today_iso}, {len(cleaned)} 檔)")
            else:
                failed.append(code)
                logger.warning(f"⚠️ [ETF Snapshot] {code} 抓取空白或殘缺 ({len(cleaned)}<{min_cnt})，保留原快照 ({latest_date})")
        except Exception as exc:
            failed.append(code)
            logger.warning(f"⚠️ [ETF Snapshot] {code} 刷新失敗: {exc}")

    return {
        "ref_date": today_iso,
        "backfilled": backfilled,
        "refreshed": refreshed,
        "skipped": skipped,
        "failed": failed,
    }


def compute_etf_constituent_diffs(
    db: ChipDatabase,
    ref_date: Optional[date] = None,
    etf_codes: Optional[List[str]] = None,
    max_age_days: int = 45,
    weight_delta_threshold: float = 0.40,
) -> Dict[str, List[Dict[str, Any]]]:
    """
    Compare latest vs previous dated snapshot across all tracked 21 ETFs.
    Returns `{stock_id: [diff_entry, ...]}` with explicit `source="快照確認"`.
    """
    rd = ref_date or datetime.now(_TW_TZ).date()
    if db is None or not hasattr(db, "get_etf_snapshot_history"):
        return {}
    codes = list(etf_codes) if etf_codes else [e["code"] for e in ALL_TRACKED_ETFS]
    sched_map = {e["code"]: e for e in MAJOR_PASSIVE_ETF_SCHEDULES}
    diffs_by_sid: Dict[str, List[Dict[str, Any]]] = {}

    for code in codes:
        hist = db.get_etf_snapshot_history(code, limit=20)
        if len(hist) < 2:
            continue
        latest = hist[0]
        snap_d = str(latest["snapshot_date"])[:10]
        try:
            latest_dt = datetime.strptime(snap_d, "%Y-%m-%d").date()
        except Exception:
            continue
        if abs((rd - latest_dt).days) > max_age_days:
            continue
        if not latest["items"]:
            continue
        min_cnt = int((sched_map.get(code) or {}).get("expected_min_count", 20))

        # Estimate effective date from schedule when applicable
        eff_date_str = ""
        if code in sched_map:
            win_est = _evaluate_etf_window(sched_map[code], latest_dt)
            if win_est:
                eff_date_str = str(win_est.get("effective_date") or "")[:10]

        # Pick pre-rebalance baseline snapshot so gradual multi-day transitions do not vanish overnight
        safe_older = [
            cand for cand in hist[1:]
            if cand.get("items")
            and str(cand["snapshot_date"])[:10] < snap_d
            and abs((latest_dt - datetime.strptime(str(cand["snapshot_date"])[:10], "%Y-%m-%d").date()).days) <= max_age_days
            and _is_snapshot_diff_safe(code, cand["items"], latest["items"], expected_min_count=min_cnt)
        ]
        prev = None
        if eff_date_str:
            pre_eff = [c for c in safe_older if str(c["snapshot_date"])[:10] < eff_date_str]
            if pre_eff:
                prev = pre_eff[0]  # most recent safe snapshot strictly before effective_date
        if prev is None and safe_older:
            # Outside an active rebalance or no pre-effective snapshot: prefer oldest within 14 days so gradual shifts persist
            within_14 = [
                c for c in safe_older
                if abs((latest_dt - datetime.strptime(str(c["snapshot_date"])[:10], "%Y-%m-%d").date()).days) <= 14
            ]
            prev = within_14[-1] if within_14 else safe_older[0]
        if prev is None:
            cand_fb = hist[1]
            logger.warning(
                f"⚠️ [ETF Diff Guard] 略過 {code} 不可靠快照比對 "
                f"({cand_fb['snapshot_date']}:{len(cand_fb['items'])}檔 vs {snap_d}:{len(latest['items'])}檔，疑似舊解析器殘缺或含自身代碼)"
            )
            continue
        prev_d = str(prev["snapshot_date"])[:10]

        now_map = {str(it.get("stock_id") or "").strip(): float(it.get("weight") or 0.0) for it in latest["items"] if str(it.get("stock_id") or "").strip()}
        prev_map = {str(it.get("stock_id") or "").strip(): float(it.get("weight") or 0.0) for it in prev["items"] if str(it.get("stock_id") or "").strip()}
        etf_name = _TRACKED_ETF_NAME_MAP.get(code, code)

        all_sids = set(now_map.keys()) | set(prev_map.keys())
        for sid in all_sids:
            in_now = sid in now_map
            in_prev = sid in prev_map
            w_now = round(now_map.get(sid, 0.0), 2)
            w_prev = round(prev_map.get(sid, 0.0), 2)
            w_delta = round(w_now - w_prev, 2)
            entry = None
            if in_now and not in_prev:
                entry = {
                    "etf_code": code,
                    "etf_name": etf_name,
                    "action": "added",
                    "label": "🆕新納入",
                    "weight_now": w_now,
                    "weight_prev": 0.0,
                    "weight_delta": w_now,
                    "effective_date": eff_date_str or snap_d,
                    "snapshot_date": snap_d,
                    "prev_snapshot_date": prev_d,
                    "source": "快照確認",
                }
            elif in_prev and not in_now:
                entry = {
                    "etf_code": code,
                    "etf_name": etf_name,
                    "action": "removed",
                    "label": "🚫剛剔除",
                    "weight_now": 0.0,
                    "weight_prev": w_prev,
                    "weight_delta": round(-w_prev, 2),
                    "effective_date": eff_date_str or snap_d,
                    "snapshot_date": snap_d,
                    "prev_snapshot_date": prev_d,
                    "source": "快照確認",
                }
            elif in_now and in_prev and w_prev >= 0.80 and w_now > 0 and (w_now / w_prev) <= 0.55:
                entry = {
                    "etf_code": code,
                    "etf_name": etf_name,
                    "action": "exiting",
                    "label": "📉過渡減碼/出清中",
                    "weight_now": w_now,
                    "weight_prev": w_prev,
                    "weight_delta": w_delta,
                    "effective_date": eff_date_str or snap_d,
                    "snapshot_date": snap_d,
                    "prev_snapshot_date": prev_d,
                    "source": "快照確認",
                }
            elif in_now and in_prev and abs(w_delta) >= weight_delta_threshold:
                is_up = w_delta > 0
                entry = {
                    "etf_code": code,
                    "etf_name": etf_name,
                    "action": "weight_up" if is_up else "weight_down",
                    "label": "📈權重調升" if is_up else "📉權重調降",
                    "weight_now": w_now,
                    "weight_prev": w_prev,
                    "weight_delta": w_delta,
                    "effective_date": eff_date_str or snap_d,
                    "snapshot_date": snap_d,
                    "prev_snapshot_date": prev_d,
                    "source": "快照確認",
                }
            if entry:
                diffs_by_sid.setdefault(sid, []).append(entry)

    # Sort each stock's changes: added/removed/exiting first, then weight_up/down by |delta|
    order_map = {"removed": 0, "exiting": 1, "added": 2, "weight_up": 3, "weight_down": 4}
    for sid in diffs_by_sid:
        diffs_by_sid[sid].sort(key=lambda x: (order_map.get(x["action"], 9), -abs(float(x.get("weight_delta") or 0.0))))
    return diffs_by_sid


def get_stock_etf_rebalance_context(
    db: ChipDatabase,
    stock_id: str,
    trade_date: Optional[str] = None,
) -> Dict[str, Any]:
    """
    查詢個股是否為台股主要被動／高股息 ETF 成分股，評估基準日是否正值換股／權重調整窗口，
    並附加最新日快照比對之異動（🆕新納入／🚫剛剔除／權重調升調降）。
    """
    tw_today = datetime.now(_TW_TZ).date()
    try:
        ref_date = datetime.strptime(trade_date[:10], "%Y-%m-%d").date() if trade_date else tw_today
    except Exception:
        ref_date = tw_today

    ref_date_str = ref_date.isoformat()
    target_month = ref_date.strftime("%Y-%m")
    current_month = tw_today.strftime("%Y-%m")

    held_by_etfs: List[Dict[str, Any]] = []
    active_rebalance_etfs: List[Dict[str, Any]] = []
    snap_diffs = compute_etf_constituent_diffs(db, ref_date=ref_date).get(stock_id, [])

    for etf_def in MAJOR_PASSIVE_ETF_SCHEDULES:
        code = etf_def["code"]
        snap_hist = db.get_etf_snapshot_history(code, limit=1) if hasattr(db, "get_etf_snapshot_history") else []
        items = None
        if snap_hist and snap_hist[0].get("items"):
            snap_month = snap_hist[0]["snapshot_date"][:7]
            if snap_month >= target_month or snap_month == current_month:
                items = snap_hist[0]["items"]
        if items is None:
            items = db.get_etf_constituents_cache(code, target_month)
        if items is None and target_month != current_month:
            items = db.get_etf_constituents_cache(code, current_month)
        if items is None:
            try:
                items = _fetch_etf_from_etfinfo(code)
                min_cnt = int(etf_def.get("expected_min_count", 20))
                cleaned = [it for it in (items or []) if str(it.get("stock_id") or "").strip() != code]
                if len(cleaned) >= min_cnt:
                    items = cleaned
                    db.save_etf_constituents_cache(code, current_month, items, snapshot_date=tw_today.isoformat())
                else:
                    items = []
            except Exception as e:
                logger.warning(f"⚠️ 取得主要 ETF {code} 成分股失敗: {e}")
                items = []

        matched = next((it for it in (items or []) if str(it.get("stock_id", "")).strip() == stock_id), None)
        if not matched:
            continue

        weight = round(float(matched.get("weight", 0.0)), 2)
        held_by_etfs.append({
            "code": code,
            "name": etf_def["name"],
            "weight": weight,
        })

        win_info = _evaluate_etf_window(etf_def, ref_date)
        if win_info:
            active_rebalance_etfs.append({
                "code": code,
                "name": etf_def["name"],
                "weight": weight,
                **win_info,
            })

    held_by_etfs.sort(key=lambda x: x["weight"], reverse=True)
    active_rebalance_etfs.sort(key=lambda x: (0 if x["status"] == "active_transition" else 1, -x["weight"]))

    is_in_rebalance = len(active_rebalance_etfs) > 0
    is_quad_witching = (
        ref_date.month in (3, 6, 9, 12)
        and abs((ref_date - _nth_weekday_of_month(ref_date.year, ref_date.month, 4, 3)).days) <= 3
    )

    if held_by_etfs:
        held_str = "、".join(f"{e['code']}({e['weight']:.2f}%)" for e in held_by_etfs)
        if active_rebalance_etfs:
            act_str = "；".join(f"{e['code']} {e['window_desc']}" for e in active_rebalance_etfs[:3])
            summary_text = f"主要ETF成分股: {held_str} ｜ 換股窗口: {act_str}"
        else:
            summary_text = f"主要ETF成分股: {held_str} ｜ 目前非定期換股調整窗口"
    else:
        summary_text = "非主要被動/高股息ETF成分股"

    if snap_diffs:
        diff_str = "、".join(f"{d['etf_code']}{d['label']}" for d in snap_diffs[:3])
        summary_text += f" ｜ 快照異動: {diff_str}"

    return {
        "trade_date": ref_date_str,
        "held_by_etfs": held_by_etfs,
        "total_etf_count": len(held_by_etfs),
        "active_rebalance_etfs": active_rebalance_etfs,
        "snapshot_diffs": snap_diffs,
        "is_in_rebalance_window": is_in_rebalance,
        "is_quad_witching_week": is_quad_witching,
        "summary_text": summary_text,
    }
