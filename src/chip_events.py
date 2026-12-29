"""
Unified Chip Interference Event Radar (ETF Rebalance × SPO Listing × CB)
========================================================================
Combines three structural chip-distortion sources into a single contract:
  1. SPO (現金增資 / 公開申購): Official TWSE `publicForm` API covering BOTH
     上市增資 and 上櫃增資, with 12h JSON caching and sell-pressure window guard.
  2. ETF Rebalance (Dual-Track):
     - Track A (`快照確認`): Dated snapshot diff across all 21 tracked ETFs
       via `src.etf_pool.compute_etf_constituent_diffs`.
     - Track B (`公告預告`): Review-month announcement cache in
       `data/etf_rebalance_events.json` for the 9 giant passive/high-div ETFs.
  3. CB (可轉債): Reuses existing `cb_tracker` / `cb_ctx` structure.
"""

from __future__ import annotations

import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import requests

from src.db import ChipDatabase
from src.etf_pool import (
    MAJOR_PASSIVE_ETF_SCHEDULES,
    _compute_etf_effective_date,
    compute_etf_constituent_diffs,
    get_stock_etf_rebalance_context,
)

logger = logging.getLogger(__name__)

_TW_TZ = timezone(timedelta(hours=8))

SPO_API_URL = "https://www.twse.com.tw/rwd/zh/announcement/publicForm?response=json"
SPO_CACHE_PATH = Path("data/spo_events_cache.json")
SPO_CACHE_TTL_SEC = 12 * 3600

ETF_EVENTS_CACHE_PATH = Path("data/etf_rebalance_events.json")
ETF_EVENTS_TTL_SEC = 24 * 3600

_SPO_MEM_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None, "status": "empty"}
_SPO_META_KEY = "_meta_status"
_ETF_CODE_NAME_MAP: Dict[str, str] = {e["code"]: e["name"] for e in MAJOR_PASSIVE_ETF_SCHEDULES}
_REVIEW_MONTHS = frozenset({3, 5, 6, 9, 11, 12})


def _parse_iso_date(val: Optional[str]) -> Optional[date]:
    s = str(val or "").strip()[:10]
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except Exception:
        return None


def _roc_to_iso(roc_str: str) -> Optional[str]:
    """Convert ROC date string like '115/12/24' or '116/01/05' to 'YYYY-MM-DD'."""
    s = str(roc_str or "").strip()
    m = re.match(r"^(\d{2,3})[/-](\d{1,2})[/-](\d{1,2})$", s)
    if not m:
        return None
    try:
        y = int(m.group(1)) + 1911
        mo = int(m.group(2))
        d = int(m.group(3))
        return date(y, mo, d).isoformat()
    except Exception:
        return None


def _parse_float(val: Any) -> Optional[float]:
    s = str(val or "").replace(",", "").replace("%", "").strip()
    if not s or s in ("-", "--", "暫定", "待定"):
        return None
    try:
        return float(s)
    except Exception:
        return None


def _parse_int(val: Any) -> int:
    fv = _parse_float(val)
    return int(round(fv)) if fv is not None else 0


def _business_days_diff(start_d: date, end_d: date) -> int:
    """
    Return signed Mon-Fri trading-day count from `start_d` to `end_d`.
    Positive => `end_d` is in the future; negative => `end_d` has passed.
    """
    if start_d == end_d:
        return 0
    step = 1 if end_d > start_d else -1
    cur = start_d
    cnt = 0
    while cur != end_d:
        cur += timedelta(days=step)
        if cur.weekday() < 5:
            cnt += step
    return cnt


def _parse_twse_public_form_rows(payload: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    """Parse TWSE `publicForm` JSON into `{stock_id: [spo_entry, ...]}`."""
    fields = [str(f).strip() for f in (payload.get("fields") or [])]
    rows = payload.get("data") or []
    idx = {f: i for i, f in enumerate(fields)}

    def _cell(row: List[Any], key: str, fallback_idx: int) -> str:
        i = idx.get(key, fallback_idx)
        return str(row[i]).strip() if 0 <= i < len(row) else ""

    out: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        if not isinstance(row, list) or len(row) < 12:
            continue
        mkt_type = _cell(row, "發行市場", 4)
        # Keep ONLY cash capital increase (上市增資 / 上櫃增資); exclude IPO (初上市 / 初上櫃)
        if "增資" not in mkt_type:
            continue
        cancel_note = _cell(row, "取消公開抽籤", 17) if len(row) > 17 else ""
        if cancel_note and "取消" in cancel_note:
            continue
        sid = _cell(row, "證券代號", 3)
        if not sid or not re.match(r"^[1-9]\d{3,5}[A-Za-z]?$", sid):
            continue
        name = _cell(row, "證券名稱", 2)
        actual_price = _parse_float(_cell(row, "實際承銷價(元)", 10))
        offer_price = actual_price if (actual_price and actual_price > 0) else _parse_float(_cell(row, "承銷價(元)", 9))
        if not offer_price or offer_price <= 0:
            continue
        actual_shares = _parse_int(_cell(row, "實際承銷股數", 8))
        raw_shares = _parse_int(_cell(row, "承銷股數", 7))
        shares = actual_shares if actual_shares > 0 else raw_shares
        public_lots = shares // 1000 if shares > 0 else 0

        entry = {
            "stock_id": sid,
            "stock_name": name,
            "market_type": mkt_type,
            "offer_price": round(float(offer_price), 2),
            "sub_start": _roc_to_iso(_cell(row, "申購開始日", 5)),
            "sub_end": _roc_to_iso(_cell(row, "申購結束日", 6)),
            "draw_date": _roc_to_iso(_cell(row, "抽籤日期", 1)),
            "listing_date": _roc_to_iso(_cell(row, "撥券日期(上市、上櫃日期)", 11)),
            "public_lots": public_lots,
            "win_rate_pct": _parse_float(_cell(row, "中籤率(%)", 16)) if len(row) > 16 else None,
            "underwriter": _cell(row, "主辦券商", 12) if len(row) > 12 else "",
        }
        out.setdefault(sid, []).append(entry)

    for sid in out:
        out[sid].sort(key=lambda x: str(x.get("listing_date") or ""), reverse=True)
    return out


def fetch_spo_events_map(
    force_refresh: bool = False,
    cache_path: Path = SPO_CACHE_PATH,
    ttl_sec: int = SPO_CACHE_TTL_SEC,
) -> Dict[str, List[Dict[str, Any]]]:
    """
    Fetch TWSE official `publicForm` SPO events with in-memory + 12h JSON file caching.
    On HTTP error, falls back transparently to existing cache (if any) without fabricating data.
    """
    now_ts = time.time()
    use_default = (cache_path == SPO_CACHE_PATH)
    if (
        not force_refresh
        and use_default
        and _SPO_MEM_CACHE["data"] is not None
        and (now_ts - float(_SPO_MEM_CACHE["ts"])) < ttl_sec
    ):
        return _SPO_MEM_CACHE["data"]

    if not force_refresh and cache_path.exists():
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            cached_ts = float(raw.get("fetched_ts") or 0.0)
            cached_events = raw.get("events")
            if isinstance(cached_events, dict) and (now_ts - cached_ts) < ttl_sec:
                if use_default:
                    _SPO_MEM_CACHE.update({"ts": cached_ts, "data": cached_events, "status": "cache"})
                return cached_events
        except Exception:
            pass

    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    try:
        r = requests.get(SPO_API_URL, headers=headers, timeout=12)
        if r.status_code == 200:
            payload = r.json()
            if isinstance(payload, dict) and isinstance(payload.get("data"), list):
                parsed = _parse_twse_public_form_rows(payload)
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                cache_path.write_text(
                    json.dumps(
                        {
                            "fetched_ts": now_ts,
                            "fetched_at": datetime.now(_TW_TZ).strftime("%Y-%m-%d %H:%M:%S"),
                            "source": "TWSE publicForm (上市+上櫃增資)",
                            "status": "live",
                            "stock_count": len(parsed),
                            "events": parsed,
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
                if use_default:
                    _SPO_MEM_CACHE.update({"ts": now_ts, "data": parsed, "status": "live"})
                return parsed
        logger.warning(f"⚠️ TWSE publicForm 回傳異常 HTTP {r.status_code}")
    except Exception as exc:
        logger.warning(f"⚠️ 抓取證交所現增(SPO) publicForm 失敗，改讀本地快取: {exc}")

    # Transparent stale-cache fallback (Rule 14)
    if cache_path.exists():
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            cached_events = raw.get("events")
            if isinstance(cached_events, dict):
                fetched_at = str(raw.get("fetched_at") or "未知")
                logger.warning(f"⚠️ 使用過期 SPO 快取 ({fetched_at})")
                stale_copy = dict(cached_events)
                if use_default:
                    _SPO_MEM_CACHE.update({
                        "ts": now_ts - ttl_sec + 300,
                        "data": stale_copy,
                        "status": "stale_cache",
                        "fetched_at": fetched_at,
                    })
                return stale_copy
        except Exception:
            pass
    return {}


def load_cached_spo_events_map(cache_path: Path = SPO_CACHE_PATH) -> Dict[str, List[Dict[str, Any]]]:
    """Read-only helper that loads `data/spo_events_cache.json` without hitting the network."""
    if _SPO_MEM_CACHE["data"] is not None and cache_path == SPO_CACHE_PATH:
        return _SPO_MEM_CACHE["data"]
    if not cache_path.exists():
        return {}
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        events = raw.get("events")
        return events if isinstance(events, dict) else {}
    except Exception:
        return {}


def evaluate_spo_context(
    stock_id: str,
    current_price: float = 0.0,
    ref_date: Optional[str] = None,
    spo_map: Optional[Dict[str, List[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """
    Evaluate SPO (現金增資) status, discount %, trading-day countdown, and sell-pressure guard.
    Guard rule (Q3): when discount_pct <= -15% AND -3 <= trading_days_to_listing <= 10,
    apply `score_penalty=-8.0` and `is_sell_pressure_guard=True`.
    """
    rd = _parse_iso_date(ref_date) or datetime.now(_TW_TZ).date()
    smap = spo_map if spo_map is not None else fetch_spo_events_map()
    entries = (smap or {}).get(str(stock_id).strip(), [])

    empty = {
        "has_active_spo": False,
        "phase": "none",
        "phase_label": "無現增",
        "offer_price": None,
        "discount_pct": None,
        "spread_pct": None,
        "sub_start": None,
        "sub_end": None,
        "draw_date": None,
        "listing_date": None,
        "days_to_listing": None,
        "trading_days_to_listing": None,
        "public_lots": 0,
        "win_rate_pct": None,
        "market_type": "",
        "underwriter": "",
        "is_sell_pressure_guard": False,
        "score_penalty": 0.0,
        "is_line_alert": False,
        "badge_text": "",
        "line_text": "",
        "reason": "",
        "summary_text": "近期無現金增資上市",
    }
    spo_src = str(_SPO_MEM_CACHE.get("status") or "live") if spo_map is None else "provided"
    spo_fetched = str(_SPO_MEM_CACHE.get("fetched_at") or "") if spo_map is None else ""
    spo_cache_sfx = ""
    if spo_src == "stale_cache":
        mmdd_c = spo_fetched[5:10].replace("-", "/") if len(spo_fetched) >= 10 else "舊"
        spo_cache_sfx = f"（快取 {mmdd_c}）"

    if not entries:
        empty["data_source"] = spo_src
        empty["data_date"] = spo_fetched[:10] if len(spo_fetched) >= 10 else ""
        if spo_cache_sfx:
            empty["summary_text"] = f"近期無現金增資上市{spo_cache_sfx}"
        return empty

    chosen = None
    chosen_td = 999
    chosen_phase = "none"
    for ent in entries:
        sub_s = _parse_iso_date(ent.get("sub_start"))
        lst_d = _parse_iso_date(ent.get("listing_date"))
        if not lst_d:
            continue
        td_to_list = _business_days_diff(rd, lst_d)
        # Skip old completed listings (older than T+3 trading days)
        if td_to_list < -3:
            continue
        if sub_s and rd >= (sub_s - timedelta(days=5)):
            phase = "listing_digest" if td_to_list <= 0 else "pre_listing"
        elif sub_s and 0 < (sub_s - rd).days <= 20:
            phase = "upcoming"
        elif not sub_s and -3 <= td_to_list <= 20:
            phase = "listing_digest" if td_to_list <= 0 else "pre_listing"
        else:
            continue
        if chosen is None or abs(td_to_list) < abs(chosen_td):
            chosen = ent
            chosen_td = td_to_list
            chosen_phase = phase

    if chosen is None:
        empty["data_source"] = spo_src
        empty["data_date"] = spo_fetched[:10] if len(spo_fetched) >= 10 else ""
        if spo_cache_sfx:
            empty["summary_text"] = f"近期無現金增資上市{spo_cache_sfx}"
        return empty

    lst_d = _parse_iso_date(chosen.get("listing_date"))
    cal_days = (lst_d - rd).days if lst_d else 0
    offer_p = float(chosen.get("offer_price") or 0.0)
    cur_p = float(current_price or 0.0)
    discount_pct = round((offer_p - cur_p) / cur_p * 100.0, 1) if (cur_p > 0 and offer_p > 0) else None
    spread_pct = round((cur_p - offer_p) / offer_p * 100.0, 1) if (cur_p > 0 and offer_p > 0) else None

    is_guard = bool(
        discount_pct is not None
        and discount_pct <= -15.0
        and -3 <= chosen_td <= 10
    )
    score_penalty = -8.0 if is_guard else 0.0
    is_line_alert = bool(-3 <= chosen_td <= 7 or is_guard)

    offer_str = f"{offer_p:g}元"
    disc_str = f"({discount_pct:+.0f}%)" if discount_pct is not None else ""
    lst_mmdd = lst_d.strftime("%m/%d") if lst_d else ""
    lots = int(chosen.get("public_lots") or 0)

    if chosen_phase == "listing_digest":
        phase_label = "新股上市消化期"
        td_txt = "今日撥券上市" if chosen_td == 0 else f"上市後T+{abs(chosen_td)}消化"
        badge_text = f"💸現增{offer_str}{disc_str}・{lst_mmdd}上市消化"
        line_text = f"💸現增{offer_str}{disc_str} {lst_mmdd}上市消化"
    elif chosen_phase == "pre_listing":
        phase_label = "申購/鎖價待上市"
        td_txt = f"距撥券上市 {chosen_td} 交易日"
        badge_text = f"💸現增{offer_str}{disc_str}・{lst_mmdd}上市"
        line_text = f"💸現增{offer_str}{disc_str} {lst_mmdd}上市"
    else:
        phase_label = "即將啟動現增申購"
        td_txt = f"距撥券上市 {chosen_td} 交易日"
        badge_text = f"💸現增{offer_str}{disc_str}・{lst_mmdd}預定上市"
        line_text = f"💸現增{offer_str} {lst_mmdd}預定上市"

    reason = ""
    if is_guard:
        reason = (
            f"現增價 {offer_str} 較現價折價 {abs(discount_pct):.1f}%（承銷 {lots:,} 張），"
            f"{lst_mmdd} 撥券上市（{td_txt}），賣壓消化前暫停自動推薦"
        )

    summary_text = (
        f"{chosen.get('market_type', '現金增資')} 承銷價 {offer_str}"
        f"{f' (現價折溢價 {discount_pct:+.1f}%)' if discount_pct is not None else ''}"
        f"｜公開申購 {lots:,} 張｜撥券上市 {chosen.get('listing_date', '')}（{td_txt}）{spo_cache_sfx}"
    )

    return {
        "has_active_spo": True,
        "data_source": spo_src,
        "data_date": spo_fetched[:10] if len(spo_fetched) >= 10 else "",
        "phase": chosen_phase,
        "phase_label": phase_label,
        "offer_price": offer_p,
        "discount_pct": discount_pct,
        "spread_pct": spread_pct,
        "sub_start": chosen.get("sub_start"),
        "sub_end": chosen.get("sub_end"),
        "draw_date": chosen.get("draw_date"),
        "listing_date": chosen.get("listing_date"),
        "days_to_listing": cal_days,
        "trading_days_to_listing": chosen_td,
        "public_lots": lots,
        "win_rate_pct": chosen.get("win_rate_pct"),
        "market_type": chosen.get("market_type", ""),
        "underwriter": chosen.get("underwriter", ""),
        "is_sell_pressure_guard": is_guard,
        "score_penalty": score_penalty,
        "is_line_alert": is_line_alert,
        "badge_text": badge_text,
        "line_text": line_text,
        "reason": reason,
        "summary_text": summary_text,
    }


def load_etf_announcement_events(cache_path: Path = ETF_EVENTS_CACHE_PATH) -> List[Dict[str, Any]]:
    """Load Track B ETF announcement advance-notice events from JSON cache."""
    if not cache_path.exists():
        return []
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            return raw
        if isinstance(raw, dict) and isinstance(raw.get("events"), list):
            return raw["events"]
    except Exception as exc:
        logger.debug(f"讀取 ETF 公告事件快取失敗: {exc}")
    return []


def _extract_stock_ids_from_clause(clause: str, name_to_id: Dict[str, str], valid_ids: set) -> List[str]:
    """Strictly extract validated TWSE/TPEx stock IDs from a news headline clause."""
    found: List[str] = []
    seen = set()
    # Explicit 4-digit codes in parentheses or standalone
    for m in re.findall(r"(?<!\d)([1-9]\d{3})(?!\d)", clause):
        if m in valid_ids and m not in seen:
            seen.add(m)
            found.append(m)
    # Exact known Chinese stock names (strip common rebalance verbs/suffixes; skip 1-char names)
    tokens = re.split(r"[、，,／/\s與及和（）()「」『』\[\]：:]+", clause)
    prefix_re = re.compile(r"^(?:00\d{2,4}[A-Za-z]?)?(?:新增|納入|增納|新納|剔除|刪除|移除|排除|換入|換出|成分股|包括|包含|為|有)+")
    suffix_re = re.compile(r"(?:等\d*檔|等股|等)+$")
    for tok in tokens:
        t = tok.strip()
        if len(t) < 2:
            continue
        candidates = [t]
        t_clean = suffix_re.sub("", prefix_re.sub("", t)).strip()
        if t_clean and t_clean != t and len(t_clean) >= 2:
            candidates.append(t_clean)
        for cand in candidates:
            sid = name_to_id.get(cand)
            if sid and sid not in seen:
                seen.add(sid)
                found.append(sid)
                break
    return found


def refresh_etf_announcement_events(
    ref_date: Optional[date] = None,
    cache_path: Path = ETF_EVENTS_CACHE_PATH,
    force_refresh: bool = False,
    ttl_sec: int = ETF_EVENTS_TTL_SEC,
) -> List[Dict[str, Any]]:
    """
    Track B: During review months (3,5,6,9,11,12), query Google News RSS for the 9 giant passive
    ETFs and extract verified added/removed announcements into `data/etf_rebalance_events.json`.
    Preserves any existing verified events in the cache file.
    """
    rd = ref_date or datetime.now(_TW_TZ).date()
    existing_events = load_etf_announcement_events(cache_path)
    if not force_refresh and rd.month not in _REVIEW_MONTHS:
        return existing_events

    now_ts = time.time()
    if not force_refresh and cache_path.exists():
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and (now_ts - float(raw.get("fetched_ts") or 0.0)) < ttl_sec:
                return existing_events
        except Exception:
            pass

    active_defs = [e for e in MAJOR_PASSIVE_ETF_SCHEDULES if rd.month in set(e.get("review_months") or [])]
    if not active_defs:
        return existing_events

    try:
        from src.stock_resolver import StockResolver
        res = StockResolver()
        name_to_id: Dict[str, str] = {}
        valid_ids = set()
        # StockResolver exposes `code_to_name` and `name_to_code`
        for sid, nm_raw in (getattr(res, "code_to_name", None) or {}).items():
            sid_s = str(sid).strip()
            nm = str(nm_raw or "").strip()
            if re.match(r"^[1-9]\d{3}$", sid_s):
                valid_ids.add(sid_s)
                if len(nm) >= 2:
                    name_to_id[nm] = sid_s
        for nm, sid in (getattr(res, "name_to_code", None) or {}).items():
            sid_s = str(sid).strip()
            nm_s = str(nm or "").strip()
            if re.match(r"^[1-9]\d{3}$", sid_s) and len(nm_s) >= 2:
                valid_ids.add(sid_s)
                name_to_id.setdefault(nm_s, sid_s)
        # Fallback for mock resolvers exposing legacy `stocks` / `name_to_id`
        if not valid_ids:
            for sid, info in (getattr(res, "stocks", {}) or {}).items():
                sid_s = str(sid).strip()
                nm = str((info or {}).get("name") or "").strip() if isinstance(info, dict) else str(info or "").strip()
                if re.match(r"^[1-9]\d{3}$", sid_s):
                    valid_ids.add(sid_s)
                    if len(nm) >= 2:
                        name_to_id[nm] = sid_s
        if not name_to_id and hasattr(res, "name_to_id"):
            for nm, sid in (res.name_to_id or {}).items():
                sid_s = str(sid).strip()
                if re.match(r"^[1-9]\d{3}$", sid_s) and len(nm) >= 2:
                    valid_ids.add(sid_s)
                    name_to_id[nm] = sid_s
    except Exception:
        return existing_events

    if not valid_ids:
        return existing_events

    # Merge key: (etf_code, effective_date, stock_id, action)
    merged: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
    for ev in existing_events:
        k = (
            str(ev.get("etf_code") or ""),
            str(ev.get("effective_date") or ""),
            str(ev.get("stock_id") or ""),
            str(ev.get("action") or ""),
        )
        if all(k):
            merged[k] = ev

    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    new_hits = 0
    for etf_def in active_defs:
        code = etf_def["code"]
        eff_iso = _compute_etf_effective_date(etf_def, rd.year, rd.month).isoformat()
        q = quote(f"{code} 成分股 納入 刪除 when:21d")
        url = f"https://news.google.com/rss/search?q={q}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
        try:
            r = requests.get(url, headers=headers, timeout=8)
            if r.status_code != 200:
                continue
            root = ET.fromstring(r.content)
            for item in root.findall("./channel/item")[:10]:
                title = (item.findtext("title") or "").strip()
                desc_raw = (item.findtext("description") or "").strip()
                desc_clean = re.sub(r"<[^>]+>", " ", desc_raw)
                scan_text = f"{title} {desc_clean}".strip()
                if code not in scan_text:
                    continue
                if not any(k in scan_text for k in ("納入", "新增", "剔除", "刪除")):
                    continue
                # Extract explicit effective date if stated (e.g. 12/18生效 or 12月18日生效)
                ev_eff = eff_iso
                m_eff = re.search(r"(\d{1,2})[/月](\d{1,2})日?\s*生效", scan_text)
                if m_eff:
                    try:
                        ev_eff = date(rd.year, int(m_eff.group(1)), int(m_eff.group(2))).isoformat()
                    except Exception:
                        pass
                # Split headline + description into added/removed clauses
                m_add = re.search(r"(?:納入|新增)(.*?)(?:刪除|剔除|$)", scan_text)
                if m_add:
                    clause_add = re.sub(r"(?:刪除|剔除).*$", "", m_add.group(1))
                    for sid in _extract_stock_ids_from_clause(clause_add, name_to_id, valid_ids):
                        k = (code, ev_eff, sid, "added")
                        if k not in merged:
                            merged[k] = {
                                "etf_code": code,
                                "etf_name": etf_def["name"],
                                "stock_id": sid,
                                "action": "added",
                                "effective_date": ev_eff,
                                "source": "公告預告",
                                "headline": title[:80],
                                "detected_date": rd.isoformat(),
                            }
                            new_hits += 1
                m_rem = re.search(r"(?:刪除|剔除)([^。！|]*)", scan_text)
                if m_rem:
                    for sid in _extract_stock_ids_from_clause(m_rem.group(1), name_to_id, valid_ids):
                        k = (code, ev_eff, sid, "removed")
                        if k not in merged:
                            merged[k] = {
                                "etf_code": code,
                                "etf_name": etf_def["name"],
                                "stock_id": sid,
                                "action": "removed",
                                "effective_date": ev_eff,
                                "source": "公告預告",
                                "headline": title[:80],
                                "detected_date": rd.isoformat(),
                            }
                            new_hits += 1
        except Exception as exc:
            logger.debug(f"ETF {code} 公告 RSS 檢索略過: {exc}")

    events_list = sorted(
        merged.values(),
        key=lambda x: (str(x.get("effective_date") or ""), str(x.get("etf_code") or ""), str(x.get("action") or "")),
        reverse=True,
    )
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps(
            {
                "fetched_ts": now_ts,
                "fetched_at": datetime.now(_TW_TZ).strftime("%Y-%m-%d %H:%M:%S"),
                "new_hits": new_hits,
                "events": events_list,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return events_list


def _merge_etf_changes(
    stock_id: str,
    ref_date: date,
    snapshot_diffs: List[Dict[str, Any]],
    announcement_events: List[Dict[str, Any]],
    max_age_days: int = 35,
) -> List[Dict[str, Any]]:
    """
    Merge Track A (`快照確認`) and Track B (`公告確認` / `公告預告`) ETF events for one stock.
    - When Track B says `removed` AND Track A shows `exiting`, merge into ONE `action="removed"`
      record with `label="🚫剛剔除(過渡出清中)"` and `source="公告確認+快照驗證"`.
    - When both report the same `(etf_code, action)`, keep ONE entry preferring `effective_date`
      from Track B and noting confirmation source.
    """
    by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    sid_c = str(stock_id).strip()

    # Seed Track B first (filtered to recent/upcoming within max_age_days)
    for ev in announcement_events or []:
        if str(ev.get("stock_id") or "").strip() != sid_c:
            continue
        code = str(ev.get("etf_code") or "").strip()
        action = str(ev.get("action") or "").strip()
        if not code or action not in ("added", "removed"):
            continue
        eff_d = _parse_iso_date(ev.get("effective_date"))
        if eff_d and abs((ref_date - eff_d).days) > max_age_days:
            continue
        src = str(ev.get("source") or "公告預告").strip()
        if src == "公告確認":
            label = "🆕新納入" if action == "added" else "🚫剛剔除"
        else:
            label = "🆕預告納入" if action == "added" else "🚫預告剔除"
        by_key[(code, action)] = {
            "etf_code": code,
            "etf_name": str(ev.get("etf_name") or _ETF_CODE_NAME_MAP.get(code, code)),
            "action": action,
            "label": label,
            "effective_date": str(ev.get("effective_date") or ""),
            "transition_end": str(ev.get("transition_end") or ""),
            "weight_now": None,
            "weight_prev": None,
            "weight_delta": None,
            "source": src,
            "headline": str(ev.get("headline") or ""),
        }

    # Merge / confirm with Track A snapshot diffs
    for d in snapshot_diffs or []:
        code = str(d.get("etf_code") or "").strip()
        action = str(d.get("action") or "").strip()
        if not code or not action:
            continue
        # Special case: Track A `exiting` confirms Track B `removed` during multi-day transition!
        if action == "exiting" and (code, "removed") in by_key:
            existing = by_key[(code, "removed")]
            ex_src = existing.get("source") or "公告確認"
            merged_src = "公告確認+快照驗證" if ex_src == "公告確認" else "快照確認"
            existing.update({
                "label": "🚫剛剔除(過渡出清中)",
                "weight_now": d.get("weight_now"),
                "weight_prev": d.get("weight_prev"),
                "weight_delta": d.get("weight_delta"),
                "snapshot_date": d.get("snapshot_date", ""),
                "prev_snapshot_date": d.get("prev_snapshot_date", ""),
                "source": merged_src,
            })
            continue
        key = (code, action)
        existing = by_key.get(key)
        eff_date = (existing or {}).get("effective_date") or str(d.get("effective_date") or d.get("snapshot_date") or "")
        ex_src = (existing or {}).get("source", "")
        merged_src = "公告確認+快照驗證" if ex_src == "公告確認" else "快照確認"
        by_key[key] = {
            "etf_code": code,
            "etf_name": str(d.get("etf_name") or _ETF_CODE_NAME_MAP.get(code, code)),
            "action": action,
            "label": str(d.get("label") or ("🆕新納入" if action == "added" else "🚫剛剔除")),
            "effective_date": eff_date,
            "transition_end": (existing or {}).get("transition_end", ""),
            "weight_now": d.get("weight_now"),
            "weight_prev": d.get("weight_prev"),
            "weight_delta": d.get("weight_delta"),
            "snapshot_date": d.get("snapshot_date", ""),
            "prev_snapshot_date": d.get("prev_snapshot_date", ""),
            "source": merged_src,
            "headline": (existing or {}).get("headline", ""),
        }

    order_map = {"removed": 0, "exiting": 1, "added": 2, "weight_up": 3, "weight_down": 4}
    merged = list(by_key.values())
    merged.sort(key=lambda x: (order_map.get(x["action"], 9), 0 if "確認" in x["source"] else 1, x["etf_code"]))
    return merged


def _short_mmdd(iso_date: str) -> str:
    d = _parse_iso_date(iso_date)
    return d.strftime("%m/%d") if d else ""


def evaluate_stock_chip_events(
    db: Optional[ChipDatabase],
    stock_id: str,
    current_price: float = 0.0,
    trade_date: Optional[str] = None,
    cb_ctx: Optional[Dict[str, Any]] = None,
    etf_ctx: Optional[Dict[str, Any]] = None,
    etf_distortion: Optional[Dict[str, Any]] = None,
    spo_map: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    etf_diffs_map: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    announcement_events: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Unified per-stock Chip Interference Event aggregator combining:
      - ETF held/rebalance window + dual-track added/removed/weight changes + distortion guard
      - SPO (現金增資) listing countdown & sell-pressure guard
      - CB (可轉債) status
    Produces `compact_badges`, zero-noise `line_alert_text`, `skip_auto_pick`, and `ai_summary_text`.
    """
    sid = str(stock_id).strip()
    rd = _parse_iso_date(trade_date) or datetime.now(_TW_TZ).date()
    ref_iso = rd.isoformat()

    # 1. ETF context + Track A / Track B changes
    ec = dict(etf_ctx) if isinstance(etf_ctx, dict) else {}
    if not ec and db is not None:
        try:
            ec = get_stock_etf_rebalance_context(db, sid, trade_date=ref_iso)
        except Exception:
            ec = {}

    if etf_diffs_map is not None:
        snap_diffs = list(etf_diffs_map.get(sid) or [])
    elif ec.get("snapshot_diffs") is not None:
        snap_diffs = list(ec.get("snapshot_diffs") or [])
    elif db is not None:
        try:
            snap_diffs = compute_etf_constituent_diffs(db, ref_date=rd).get(sid, [])
        except Exception:
            snap_diffs = []
    else:
        snap_diffs = []

    ann_list = announcement_events if announcement_events is not None else load_etf_announcement_events()
    etf_changes = _merge_etf_changes(sid, rd, snap_diffs, ann_list)

    ed = dict(etf_distortion) if isinstance(etf_distortion, dict) else dict(ec.get("distortion") or {})
    is_etf_distorted = bool(ed.get("is_distorted"))

    # 2. SPO context
    spo = evaluate_spo_context(sid, current_price=current_price, ref_date=ref_iso, spo_map=spo_map)

    # 3. CB context
    cb = dict(cb_ctx) if isinstance(cb_ctx, dict) else {}

    # 4. Compact badges (for Strategy 2/3 cells, Email cards, and Strategy 1 header)
    compact_badges: List[Dict[str, str]] = []
    if is_etf_distorted:
        compact_badges.append({"text": str(ed.get("tag") or "⚠️ETF換股失真"), "tone": "danger", "kind": "etf_dist"})

    shown_add_rem_codes = set()
    for ch in etf_changes:
        if ch["action"] in ("added", "removed"):
            shown_add_rem_codes.add(ch["etf_code"])
            mmdd = _short_mmdd(ch.get("effective_date", ""))
            verb = "納入" if ch["action"] == "added" else ("出清中" if "過渡出清" in str(ch.get("label") or "") else "剔除")
            icon = "🆕" if ch["action"] == "added" else "🚫"
            pre = "預告" if ch["source"] == "公告預告" else ""
            w_sfx = f" {float(ch['weight_now']):.2f}%" if (ch["action"] == "removed" and ch.get("weight_now")) else ""
            date_sfx = f"({mmdd})" if mmdd else ""
            tone = "info" if ch["action"] == "added" else "danger"
            compact_badges.append({
                "text": f"{icon}{ch['etf_code']}{pre}{verb}{date_sfx}{w_sfx}",
                "tone": tone,
                "kind": "etf_change",
                "source": ch["source"],
            })
        elif ch["action"] == "exiting":
            shown_add_rem_codes.add(ch["etf_code"])
            w_now = float(ch.get("weight_now") or 0.0)
            w_prev = float(ch.get("weight_prev") or 0.0)
            compact_badges.append({
                "text": f"📉{ch['etf_code']}過渡減碼({w_prev:.2f}%→{w_now:.2f}%)",
                "tone": "danger",
                "kind": "etf_change",
                "source": ch["source"],
            })

    if spo.get("has_active_spo"):
        compact_badges.append({
            "text": spo["badge_text"],
            "tone": "danger" if spo.get("is_sell_pressure_guard") else "warn",
            "kind": "spo",
            "source": "TWSE公告",
        })

    for ae in (ec.get("active_rebalance_etfs") or [])[:2]:
        code = str(ae.get("code") or "")
        if code in shown_add_rem_codes:
            continue
        mmdd = _short_mmdd(str(ae.get("effective_date") or ""))
        date_sfx = f"({mmdd})" if mmdd else ""
        compact_badges.append({
            "text": f"📅{code}換股期{date_sfx}",
            "tone": "warn",
            "kind": "etf_window",
            "source": "定期換股",
        })

    cb_unknown = bool(cb.get("status_code") == "unavailable" or cb.get("cb_available") is False)
    if cb_unknown:
        compact_badges.append({"text": "⚠️CB資料暫缺", "tone": "warn", "kind": "cb", "source": "CB資料"})
    elif cb.get("has_active_cb"):
        cb_tag = str(cb.get("short_tag") or cb.get("tag") or "有CB").strip()
        cb_tone = "danger" if cb.get("status_code") == "arbitrage_pressure" else (
            "bull" if cb.get("status_code") == "put_catalyst" else "neutral"
        )
        compact_badges.append({"text": cb_tag, "tone": cb_tone, "kind": "cb", "source": "CB資料"})

    # 5. Zero-noise LINE high-alert line (prioritize distortion, SPO, removals over adds)
    etf_removed_or_exiting = False
    dist_parts: List[str] = []
    rem_parts: List[str] = []
    add_parts: List[str] = []
    win_parts: List[str] = []
    spo_parts: List[str] = []
    if is_etf_distorted:
        dist_parts.append("⚠️ETF換股失真")
    for ch in etf_changes:
        if ch["action"] not in ("added", "removed", "exiting"):
            continue
        eff_d = _parse_iso_date(ch.get("effective_date"))
        if eff_d and abs((rd - eff_d).days) > 21:
            continue
        mmdd = _short_mmdd(ch.get("effective_date", ""))
        if ch["action"] == "removed":
            etf_removed_or_exiting = True
            if "過渡出清" in str(ch.get("label") or ""):
                w_now = ch.get("weight_now")
                w_txt = f"剩{float(w_now):.2f}%" if w_now else "出清中"
                rem_parts.append(f"🚫{ch['etf_code']}剔除({mmdd}・{w_txt})" if mmdd else f"🚫{ch['etf_code']}剔除({w_txt})")
            else:
                verb = "預告剔除" if ch["source"] == "公告預告" else "剔除"
                rem_parts.append(f"🚫{ch['etf_code']}{verb}({mmdd})" if mmdd else f"🚫{ch['etf_code']}{verb}")
        elif ch["action"] == "exiting":
            etf_removed_or_exiting = True
            rem_parts.append(f"📉{ch['etf_code']}過渡出清中({float(ch.get('weight_now') or 0):.2f}%)")
        else:
            verb = "預告納入" if ch["source"] == "公告預告" else "新納入"
            add_parts.append(f"{ch['etf_code']}{verb}({mmdd})" if mmdd else f"{ch['etf_code']}{verb}")
    if not (rem_parts or add_parts):
        for ae in (ec.get("active_rebalance_etfs") or [])[:1]:
            te_d = _parse_iso_date(str(ae.get("transition_end") or ""))
            if te_d and rd > te_d:
                continue
            eff_d = _parse_iso_date(str(ae.get("effective_date") or ""))
            if eff_d and -5 <= (eff_d - rd).days <= 7:
                win_parts.append(f"{ae['code']}換股期({eff_d.strftime('%m/%d')})")
    if spo.get("is_line_alert"):
        spo_parts.append(spo["line_text"])
    # High-priority risks (distortion, SPO, removals) always survive the 3-slot cap
    line_parts = dist_parts + spo_parts + rem_parts + add_parts + win_parts
    line_alert_text = f"⚡ {' ・ '.join(line_parts[:3])}" if line_parts else ""

    # 6. AI summary text (for Strategy 1 Gemini prompt)
    ai_lines: List[str] = []
    if etf_changes:
        chg_str = "、".join(
            f"{c['etf_code']}{c['label']}({c.get('effective_date') or '近期'}｜{c['source']})"
            for c in etf_changes[:4]
        )
        ai_lines.append(f"ETF異動: {chg_str}")
    if ec.get("summary_text"):
        ai_lines.append(str(ec["summary_text"]))
    if spo.get("has_active_spo"):
        ai_lines.append(f"現金增資(SPO): {spo['summary_text']}" + (f" [賣壓警戒: {spo['reason']}]" if spo["is_sell_pressure_guard"] else ""))
    else:
        ai_lines.append("現金增資(SPO): 近期無" + (f"（{spo['summary_text']}）" if spo.get("data_source") == "stale_cache" else ""))
    if cb_unknown:
        ai_lines.append("可轉債(CB): 資料暫缺（請勿視為無CB）")
    elif cb.get("has_active_cb"):
        ai_lines.append(f"可轉債(CB): {cb.get('summary_text', '')}")
    else:
        cb_note = f" {cb.get('summary_text', '')}" if cb.get("data_source") == "cache" else ""
        ai_lines.append(f"可轉債(CB): 無流通CB{cb_note}")

    return {
        "stock_id": sid,
        "trade_date": ref_iso,
        "etf": {
            "held_by_etfs": ec.get("held_by_etfs") or [],
            "active_rebalance_etfs": ec.get("active_rebalance_etfs") or [],
            "is_in_rebalance_window": bool(ec.get("is_in_rebalance_window")),
            "changes": etf_changes,
            "distortion": ed,
            "summary_text": str(ec.get("summary_text") or "非主要被動/高股息ETF成分股"),
        },
        "spo": spo,
        "cb": cb,
        "compact_badges": compact_badges,
        "line_alert_text": line_alert_text,
        "etf_removed_or_exiting": etf_removed_or_exiting,
        "has_any_alert": bool(line_alert_text or is_etf_distorted or etf_removed_or_exiting or spo.get("is_sell_pressure_guard")),
        "skip_auto_pick": bool(is_etf_distorted or spo.get("is_sell_pressure_guard")),
        "ai_summary_text": " ｜ ".join(ai_lines),
    }
