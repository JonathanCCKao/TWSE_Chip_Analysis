"""
Shared v2 TDCC Chip Protection Engine & Paid-in Capital Fetcher
===============================================================
Single Source of Truth used across:
  - Strategy 3 Elite Broker Reverse Radar (`run_elite_broker_radar.py`)
  - Weekly Potential-Stock Screener (`src/screener.py` + `run_screener.py`)
  - Individual Stock Daily / Weekly Reports (`src/reporter.py`)

Benchmarks against the 9933 (中鼎) / 2618 (長榮航) standard:
  - Uses 26-week percentile of >200-lot major ratio AND <10-lot retail headcount
    plus 4W / 12W / 26W slopes to catch high-priced-stock retail crowding and
    avoid static-threshold false positives (e.g., 6223 旺矽).
"""

import json
import re
import urllib.request
from typing import Any, Dict, List

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
_STOCK_CODE_RE = re.compile(r"^[1-9]\d{3}$")


def _fnum(val: Any) -> float:
    try:
        return float(str(val or "").replace(",", "").replace("%", "").strip())
    except Exception:
        return 0.0


def fetch_paid_in_capital_map(timeout: int = 20) -> Dict[str, float]:
    """
    Fetch TWSE + TPEx regular 4-digit stock paid-in capital in 億元 (`round(ntd / 1e8, 2)`).
    Gracefully returns `{}` (or partial map) on network failure.
    """
    cap_map: Dict[str, float] = {}
    urls = [
        ("https://openapi.twse.com.tw/v1/opendata/t187ap03_L", "公司代號", "實收資本額"),
        ("https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O", "SecuritiesCompanyCode", "Paidin.Capital.NTDollars"),
    ]
    for url, code_key, cap_key in urls:
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                rows = json.loads(resp.read().decode("utf-8"))
            for row in rows:
                sid = str(row.get(code_key, "")).strip()
                if not _STOCK_CODE_RE.match(sid):
                    continue
                cap_ntd = _fnum(row.get(cap_key))
                if cap_ntd > 0:
                    cap_map[sid] = round(cap_ntd / 1e8, 2)
        except Exception:
            continue
    return cap_map


def _nearest_pos_count(arr: List[int], idx: int) -> int:
    """回傳指定索引之正整數人數，若為 0 缺值則向鄰近 ±1/±2 週尋值，仍無則回傳 0"""
    n = len(arr)
    if n == 0:
        return 0
    norm_idx = idx if idx >= 0 else n + idx
    if norm_idx < 0:
        norm_idx = 0
    elif norm_idx >= n:
        norm_idx = n - 1
    if arr[norm_idx] > 0:
        return arr[norm_idx]
    for d in (1, 2):
        for cand in (norm_idx - d, norm_idx + d):
            if 0 <= cand < n and arr[cand] > 0:
                return arr[cand]
    return 0


def evaluate_tdcc_protection(hist: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    v2 TDCC chip protection model (9933/2618 benchmark):
    Uses 26-week percentile of >200-lot major ratio AND <10-lot retail headcount
    plus 4W/12W/26W slopes to avoid static-threshold & high-price-stock blind spots.
    `hist` must be sorted oldest -> newest.
    """
    if not hist or len(hist) < 2:
        return {
            "available": False,
            "tdcc_label": "—",
            "tdcc_tone": "unknown",
            "tdcc_week": hist[-1]["week_date"] if hist else "",
            "o200_ratio": None,
            "o200_1w": None,
            "o200_4w": None,
            "o200_12w": None,
            "o200_26w": None,
            "o200_pos": None,
            "o200_cnt": 0,
            "o200_cnt_1w": 0,
            "u10_ratio": None,
            "u10_1w": None,
            "u10_4w": None,
            "u10_cnt": 0,
            "u10_cnt_1w": 0,
            "u10_cnt_pos": None,
            "u10_cnt_4w_pct": None,
            "u10_cnt_12w_pct": None,
            "u10_cnt_26w_pct": None,
            "banner_cls": "neutral",
            "banner_icon": "ℹ️",
            "banner_title": "【集保資料不足】",
            "banner_desc": "尚無足夠歷週集保分散資料可供判斷。",
        }

    o200s = [float(h.get("over_200_ratio") or 0.0) for h in hist]
    u10_cnts = [int(h.get("under_10_count") or 0) for h in hist]
    last = hist[-1]
    prev = hist[-2]
    w4_idx = -5 if len(hist) >= 5 else 0
    w12_idx = -13 if len(hist) >= 13 else 0

    o200 = round(o200s[-1], 2)
    u10 = round(float(last.get("under_10_ratio") or 0.0), 2)
    o200_1w = round(o200 - o200s[-2], 2)
    u10_1w = round(u10 - float(prev.get("under_10_ratio") or 0.0), 2)
    o200_4w = round(o200 - o200s[w4_idx], 2)
    u10_4w = round(u10 - float(hist[w4_idx].get("under_10_ratio") or 0.0), 2)
    o200_12w = round(o200 - o200s[w12_idx], 2)
    o200_26w = round(o200 - o200s[0], 2)

    o200_cnt = int(last.get("over_200_count") or 0)
    o200_cnt_1w = o200_cnt - int(prev.get("over_200_count") or 0)
    u10_cnt = u10_cnts[-1]
    u10_cnt_1w = u10_cnt - u10_cnts[-2]

    o_min, o_max = min(o200s), max(o200s)
    o200_pos = round((o200 - o_min) / (o_max - o_min) * 100.0, 0) if o_max > o_min else 50.0
    valid_u10_cnts = [c for c in u10_cnts if c > 0]
    if u10_cnt > 0 and valid_u10_cnts:
        u_min, u_max = min(valid_u10_cnts), max(valid_u10_cnts)
        u10_cnt_pos = round((u10_cnt - u_min) / (u_max - u_min) * 100.0, 0) if u_max > u_min else 50.0
    else:
        u10_cnt_pos = 50.0

    u_ref_4w = _nearest_pos_count(u10_cnts, w4_idx)
    u_ref_12w = _nearest_pos_count(u10_cnts, w12_idx)
    u_ref_26w = _nearest_pos_count(u10_cnts, 0)
    u10_cnt_4w_pct = round((u10_cnt / u_ref_4w - 1.0) * 100.0, 1) if (u10_cnt > 0 and u_ref_4w > 0) else 0.0
    u10_cnt_12w_pct = round((u10_cnt / u_ref_12w - 1.0) * 100.0, 1) if (u10_cnt > 0 and u_ref_12w > 0) else 0.0
    u10_cnt_26w_pct = round((u10_cnt / u_ref_26w - 1.0) * 100.0, 1) if (u10_cnt > 0 and u_ref_26w > 0) else 0.0

    is_full = len(hist) >= 10
    is_solid = (
        (o200_pos >= 75.0 and o200_12w > 0 and o200_26w > 0 and u10_cnt_pos <= 30.0 and u10_cnt_4w_pct <= 0.0)
        if is_full
        else (o200_4w >= 0.8 and u10_cnt_4w_pct <= -2.0 and u10_4w <= -0.2)
    )
    is_retail = (
        (is_full and u10_cnt_pos >= 75.0 and u10_cnt_4w_pct > -3.0)
        or (is_full and u10_cnt_12w_pct >= 10.0 and o200_pos < 75.0)
        or (o200_4w <= -0.8 and u10_4w >= 0.3)
        or (o200_1w <= -0.5 and u10_1w >= 0.2)
    )
    is_turning = o200_4w >= 0.5 and o200_12w >= 0 and u10_cnt_4w_pct <= -1.5

    if is_solid:
        label, tone = "🏆 鐵板保護", "solid"
        b_cls, b_icon = "bull", "🏆"
        b_title = "【鐵板籌碼保護】中鼎／長榮航級大戶鎖碼 × 散戶洗淨"
        b_desc = (
            f">200張大戶半年位階 {o200_pos:.0f}%（12週 {o200_12w:+.2f}%、26週 {o200_26w:+.2f}%）× "
            f"<10張散戶人數半年位階僅 {u10_cnt_pos:.0f}%（近4週 {u10_cnt_4w_pct:+.1f}%），"
            f"籌碼高度集中、套牢風險低。"
        )
    elif is_retail:
        label, tone = "⚠️ 散戶浮額重", "retail"
        b_cls, b_icon = "warn", "🚨"
        b_title = "【警訊！高檔散戶套牢／浮額重】散戶擁擠 × 大戶未鎖碼"
        b_desc = (
            f"<10張散戶人數半年位階高達 {u10_cnt_pos:.0f}%（12週 {u10_cnt_12w_pct:+.1f}%、近4週 {u10_cnt_4w_pct:+.1f}%），"
            f">200張大戶半年位階僅 {o200_pos:.0f}%（12週 {o200_12w:+.2f}%），"
            f"上檔套牢浮額重、勿當籌碼保護。"
        )
    elif is_turning:
        label, tone = "🔄 轉折吸籌", "turning"
        b_cls, b_icon = "info", "🔄"
        b_title = "【底部轉折吸籌】大戶回補 × 散戶反轉減少"
        b_desc = (
            f">200張大戶近4週 {o200_4w:+.2f}%（12週 {o200_12w:+.2f}%），"
            f"<10張散戶人數近4週減少 {u10_cnt_4w_pct:+.1f}%（半年位階 {u10_cnt_pos:.0f}%），"
            f"籌碼初現轉折跡象。"
        )
    else:
        label, tone = "➖ 籌碼中性", "neutral"
        b_cls, b_icon = "neutral", "⚖️"
        b_title = "【籌碼中性整理】無明顯鐵板保護或極端浮額"
        b_desc = (
            f">200張大戶半年位階 {o200_pos:.0f}%（4週 {o200_4w:+.2f}%），"
            f"<10張散戶人數半年位階 {u10_cnt_pos:.0f}%（近4週 {u10_cnt_4w_pct:+.1f}%），"
            f"回歸神算分點與均線判斷。"
        )

    return {
        "available": True,
        "tdcc_label": label,
        "tdcc_tone": tone,
        "tdcc_week": str(last.get("week_date") or ""),
        "o200_ratio": o200,
        "o200_1w": o200_1w,
        "o200_4w": o200_4w,
        "o200_12w": o200_12w,
        "o200_26w": o200_26w,
        "o200_pos": o200_pos,
        "o200_cnt": o200_cnt,
        "o200_cnt_1w": o200_cnt_1w,
        "u10_ratio": u10,
        "u10_1w": u10_1w,
        "u10_4w": u10_4w,
        "u10_cnt": u10_cnt,
        "u10_cnt_1w": u10_cnt_1w,
        "u10_cnt_pos": u10_cnt_pos,
        "u10_cnt_4w_pct": u10_cnt_4w_pct,
        "u10_cnt_12w_pct": u10_cnt_12w_pct,
        "u10_cnt_26w_pct": u10_cnt_26w_pct,
        "banner_cls": b_cls,
        "banner_icon": b_icon,
        "banner_title": b_title,
        "banner_desc": b_desc,
    }
