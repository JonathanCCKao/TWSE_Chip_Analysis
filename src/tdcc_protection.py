"""
Shared v3 TDCC Chip Protection Engine & Paid-in Capital Fetcher
===============================================================
Single Source of Truth used across:
  - Strategy 3 Elite Broker Reverse Radar (`run_elite_broker_radar.py`)
  - Weekly Potential-Stock Screener (`src/screener.py` + `run_screener.py`)
  - Individual Stock Daily / Weekly Reports (`src/reporter.py`)

Benchmarks against the 9933 (中鼎) / 2618 (長榮航) standard:
  - Uses 4-band price-adaptive equivalent-market-cap TDCC thresholds
    based on 26-week median close price (`ref_price`), falling back to
    `>200 / <200` when `ref_price` is omitted for backward compatibility:
      - `< 50 元`      : `> 400張` vs `< 200張`
      - `50 ~ <150 元` : `> 200張` vs `< 200張`
      - `150 ~ <500 元`: `> 100張` vs `< 50張`
      - `>= 500 元`    : `> 50張`  vs `< 10張`
  - Uses 26-week percentile of major ratio AND retail headcount plus
    4W / 12W / 26W slopes to catch high-priced-stock retail crowding and
    avoid static-threshold false positives (e.g., 6223 旺矽, 3443 創意).
"""

import json
import math
import re
import statistics
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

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


BIG_START_INDEX: Dict[int, int] = {
    50: 8,
    100: 9,
    200: 10,
    400: 11,
    600: 12,
    800: 13,
    1000: 14,
}
SMALL_END_INDEX: Dict[int, int] = {
    10: 3,
    50: 8,
    100: 9,
    200: 10,
    400: 11,
}

_TIER_DELTA_BUCKETS: List[Tuple[str, int, int]] = [
    (">1000張", 14, 15),
    ("400~1000張", 11, 14),
    ("200~400張", 10, 11),
    ("50~200張", 8, 10),
    ("10~50張", 3, 8),
    ("<10張", 0, 3),
]


def compute_ref_price_from_series(prices: List[Optional[float]]) -> Optional[float]:
    """Return median of valid positive prices (used to lock 26W price-adaptive TDCC tiers)."""
    valid: List[float] = []
    for p in prices or []:
        try:
            fp = float(p)
            if fp > 0:
                valid.append(fp)
        except Exception:
            continue
    if not valid:
        return None
    return round(float(statistics.median(valid)), 2)


def resolve_price_adaptive_tiers(ref_price: Optional[float] = None) -> Dict[str, Any]:
    """
    Resolve 4-band equivalent-market-cap TDCC thresholds from 26W median close price.
    Falls back to fixed `>200 / <200` when `ref_price` is None or <= 0.
    """
    try:
        rp = float(ref_price) if ref_price is not None else 0.0
    except Exception:
        rp = 0.0
    if rp <= 0:
        return {
            "big_threshold": 200,
            "small_threshold": 200,
            "band_code": "default",
            "band_label": "標準(>200/<200)",
            "ref_price": None,
            "is_adaptive": False,
        }
    if rp < 50.0:
        return {
            "big_threshold": 400,
            "small_threshold": 200,
            "band_code": "low",
            "band_label": "低價股(<50元)",
            "ref_price": round(rp, 2),
            "is_adaptive": True,
        }
    if rp < 150.0:
        return {
            "big_threshold": 200,
            "small_threshold": 200,
            "band_code": "mid_low",
            "band_label": "中低價(50~150元)",
            "ref_price": round(rp, 2),
            "is_adaptive": True,
        }
    if rp < 500.0:
        return {
            "big_threshold": 100,
            "small_threshold": 50,
            "band_code": "mid_high",
            "band_label": "中高價(150~500元)",
            "ref_price": round(rp, 2),
            "is_adaptive": True,
        }
    return {
        "big_threshold": 50,
        "small_threshold": 10,
        "band_code": "high",
        "band_label": "高價/千金(≥500元)",
        "ref_price": round(rp, 2),
        "is_adaptive": True,
    }


def _parse_tiers_dict(row: Dict[str, Any]) -> Dict[str, Any]:
    raw = row.get("tiers_json")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}
    return {}


def extract_tdcc_under_200(row: Dict[str, Any]) -> Tuple[float, int]:
    """
    Extract (<200-lot retail %, <200-lot retail headcount) from a TDCC weekly row.
    Priority: 15-tier `tiers_json` -> explicit `under_200_*` -> complement (`100 - o200`, `total_holders - o200_cnt`).
    """
    o200_ratio = float(row.get("over_200_ratio") or 0.0)
    o200_cnt = int(row.get("over_200_count") or 0)
    t_data = _parse_tiers_dict(row)
    pcts = t_data.get("pct") or []
    cnts = t_data.get("cnt") or []

    if isinstance(pcts, list) and len(pcts) >= 15:
        u200_ratio = round(sum(float(x or 0.0) for x in pcts[:10]), 2)
    elif row.get("under_200_ratio") is not None:
        u200_ratio = round(float(row.get("under_200_ratio") or 0.0), 2)
    else:
        u200_ratio = round(max(0.0, 100.0 - o200_ratio), 2)

    if isinstance(cnts, list) and len(cnts) >= 15:
        u200_cnt = sum(int(x or 0) for x in cnts[:10])
    elif int(t_data.get("total_holders") or row.get("total_holders") or 0) > 0:
        tot_h = int(t_data.get("total_holders") or row.get("total_holders") or 0)
        u200_cnt = max(0, tot_h - o200_cnt)
    elif row.get("under_200_count") is not None:
        u200_cnt = int(row.get("under_200_count") or 0)
    else:
        u200_cnt = int(row.get("under_10_count") or 0)

    return u200_ratio, u200_cnt


def build_15tier_weekly_row(h: Dict[str, Any], price: Optional[float] = None) -> Dict[str, Any]:
    """Build compact 15-tier weekly payload for interactive Fubon-style tier switcher."""
    t_data = _parse_tiers_dict(h)
    raw_pcts = t_data.get("pct") or []
    raw_cnts = t_data.get("cnt") or []

    o200_r = float(h.get("over_200_ratio") or 0.0)
    u10_r = float(h.get("under_10_ratio") or 0.0)
    if isinstance(raw_pcts, list) and len(raw_pcts) >= 15:
        pcts = [round(float(x or 0.0), 2) for x in raw_pcts[:15]]
    else:
        pcts = [0.0] * 15
        pcts[0] = round(u10_r, 2)
        pcts[9] = round(max(0.0, 100.0 - o200_r - u10_r), 2)
        pcts[10] = round(o200_r, 2)

    cnts: List[int] = (
        [int(x or 0) for x in raw_cnts[:15]]
        if (isinstance(raw_cnts, list) and len(raw_cnts) == 15)
        else []
    )
    tot_h = int(t_data.get("total_holders") or h.get("total_holders") or (sum(cnts) if cnts else 0))
    o200_c = int(h.get("over_200_count") or (sum(cnts[10:]) if len(cnts) == 15 else 0))
    o400_c = int(t_data.get("over_400_cnt") or h.get("over_400_count") or (sum(cnts[11:]) if len(cnts) == 15 else 0))
    u10_c = int(h.get("under_10_count") or (sum(cnts[:3]) if len(cnts) == 15 else 0))
    is_est = False if len(cnts) == 15 else bool(t_data.get("est", True))

    return {
        "d": str(h.get("week_date") or ""),
        "p": round(float(price), 2) if (price is not None and price > 0) else None,
        "pct": pcts,
        "cnt": cnts,
        "th": tot_h,
        "o200c": o200_c,
        "o400c": o400_c,
        "u10c": u10_c,
        "est": is_est,
    }


def compute_4w_tier_deltas(hist: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Compute 6-bucket ownership % deltas (latest vs 4W ago and 1W ago) from 15-tier TDCC history."""
    if not hist:
        return []
    last_t = _parse_tiers_dict(hist[-1]).get("pct") or []
    if not isinstance(last_t, list) or len(last_t) < 15:
        return []
    w4_idx = -5 if len(hist) >= 5 else 0
    w1_idx = -2 if len(hist) >= 2 else 0
    prev4_t = _parse_tiers_dict(hist[w4_idx]).get("pct") or []
    prev1_t = _parse_tiers_dict(hist[w1_idx]).get("pct") or []
    has_4w = isinstance(prev4_t, list) and len(prev4_t) >= 15
    has_1w = isinstance(prev1_t, list) and len(prev1_t) >= 15

    out: List[Dict[str, Any]] = []
    for label, s_idx, e_idx in _TIER_DELTA_BUCKETS:
        now_pct = round(sum(float(x or 0.0) for x in last_t[s_idx:e_idx]), 2)
        d4 = round(now_pct - sum(float(x or 0.0) for x in prev4_t[s_idx:e_idx]), 2) if has_4w else 0.0
        d1 = round(now_pct - sum(float(x or 0.0) for x in prev1_t[s_idx:e_idx]), 2) if has_1w else 0.0
        out.append({"label": label, "now_pct": now_pct, "delta_4w": d4, "delta_1w": d1})
    return out


def extract_tdcc_tier_metrics(
    row: Dict[str, Any],
    big_threshold: int = 200,
    small_threshold: int = 200,
) -> Tuple[float, int, float, int]:
    """
    Extract `(big_ratio, big_count, small_ratio, small_count)` for arbitrary TDCC thresholds
    (`big_threshold` in 50/100/200/400/600/800/1000, `small_threshold` in 10/50/100/200/400).
    Priority: 15-tier `tiers_json` -> explicit summary columns -> safe proportional fallback.
    """
    bs = BIG_START_INDEX.get(int(big_threshold), 10)
    se = SMALL_END_INDEX.get(int(small_threshold), 10)
    t_data = _parse_tiers_dict(row)
    pcts = t_data.get("pct") or []
    cnts = t_data.get("cnt") or []

    o200_ratio = float(row.get("over_200_ratio") or 0.0)
    o400_ratio = float(row.get("over_400_ratio") or 0.0)
    o200_cnt = int(row.get("over_200_count") or 0)
    o400_cnt = int(t_data.get("over_400_cnt") or row.get("over_400_count") or 0)
    u10_cnt = int(row.get("under_10_count") or 0)
    tot_h = int(t_data.get("total_holders") or row.get("total_holders") or 0)

    has_15_pct = isinstance(pcts, list) and len(pcts) >= 15
    if has_15_pct:
        big_ratio = round(sum(float(x or 0.0) for x in pcts[bs:15]), 2)
        small_ratio = round(sum(float(x or 0.0) for x in pcts[:se]), 2)
    else:
        if int(big_threshold) >= 400 and o400_ratio > 0:
            big_ratio = round(o400_ratio, 2)
        else:
            big_ratio = round(o200_ratio, 2)
        if int(small_threshold) <= 10:
            small_ratio = round(float(row.get("under_10_ratio") or 0.0), 2)
        else:
            small_ratio = extract_tdcc_under_200(row)[0]

    if isinstance(cnts, list) and len(cnts) == 15:
        big_cnt = sum(int(x or 0) for x in cnts[bs:15])
        small_cnt = sum(int(x or 0) for x in cnts[:se])
    else:
        # Major headcount fallback
        if int(big_threshold) == 200 and o200_cnt > 0:
            big_cnt = o200_cnt
        elif int(big_threshold) == 400 and o400_cnt > 0:
            big_cnt = o400_cnt
        elif int(big_threshold) < 200 and has_15_pct and o200_cnt > 0:
            p200 = sum(float(x or 0.0) for x in pcts[10:15])
            big_cnt = int(round(o200_cnt * (big_ratio / p200))) if p200 > 0 else o200_cnt
        elif int(big_threshold) < 200 and has_15_pct and o400_cnt > 0:
            p400 = sum(float(x or 0.0) for x in pcts[11:15])
            big_cnt = int(round(o400_cnt * (big_ratio / p400))) if p400 > 0 else o400_cnt
        elif int(big_threshold) > 200 and has_15_pct and o400_cnt > 0:
            p400 = sum(float(x or 0.0) for x in pcts[11:15])
            big_cnt = int(round(o400_cnt * (big_ratio / p400))) if p400 > 0 else o400_cnt
        else:
            big_cnt = o200_cnt if o200_cnt > 0 else o400_cnt

        # Retail headcount fallback
        if int(small_threshold) <= 10 and u10_cnt > 0:
            small_cnt = u10_cnt
        elif tot_h > 0:
            small_cnt = max(0, tot_h - o200_cnt)
        elif row.get("under_200_count") is not None and int(small_threshold) >= 200:
            small_cnt = int(row.get("under_200_count") or 0)
        else:
            small_cnt = u10_cnt

    return big_ratio, big_cnt, small_ratio, small_cnt


def evaluate_tdcc_protection(
    hist: List[Dict[str, Any]],
    ref_price: Optional[float] = None,
) -> Dict[str, Any]:
    """
    v3 TDCC chip protection model with 4-band price-adaptive equivalent-market-cap tiers:
    Uses 26-week percentile of major ratio AND retail headcount plus 4W/12W/26W slopes
    to avoid static-threshold & high-price-stock blind spots (e.g., 6223 旺矽, 3443 創意).
    When `ref_price` is None, defaults to `>200 / <200` for backward compatibility.
    Keeps `o200_*`, `u200_*`, and `u10_*` keys as aliases pointing to the active tier series.
    `hist` must be sorted oldest -> newest.
    """
    tier_cfg = resolve_price_adaptive_tiers(ref_price)
    big_k = int(tier_cfg["big_threshold"])
    small_k = int(tier_cfg["small_threshold"])
    band_code = str(tier_cfg["band_code"])
    band_label = str(tier_cfg["band_label"])
    is_adaptive = bool(tier_cfg["is_adaptive"])
    tier_badge = f">{big_k}張 / <{small_k}張"
    band_prefix = f"[{band_label}] " if is_adaptive else ""

    # 防禦性過濾：若傳入含僅有 price_table 之 27~52 週列，自動排除以免污染 26W 計算
    if hist:
        full_rows = [
            h for h in hist
            if float(h.get("over_200_ratio") or 0.0) > 0
            or float(h.get("under_10_ratio") or 0.0) > 0
            or '"pct":' in str(h.get("tiers_json") or "")
            or (isinstance(h.get("tiers_json"), dict) and len(h["tiers_json"].get("pct") or []) >= 15)
        ]
        if full_rows:
            hist = full_rows

    if not hist or len(hist) < 2:
        return {
            "available": False,
            "major_threshold": big_k,
            "retail_threshold": small_k,
            "price_band_code": band_code,
            "price_band_label": band_label,
            "ref_price": tier_cfg["ref_price"],
            "is_adaptive_tier": is_adaptive,
            "tier_badge": tier_badge,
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
            "u200_ratio": None,
            "u200_1w": None,
            "u200_4w": None,
            "u200_cnt": 0,
            "u200_cnt_1w": 0,
            "u200_cnt_pos": None,
            "u200_cnt_4w_pct": None,
            "u200_cnt_12w_pct": None,
            "u200_cnt_26w_pct": None,
            "u10_ratio": None,
            "u10_1w": None,
            "u10_4w": None,
            "u10_cnt": 0,
            "u10_cnt_1w": 0,
            "u10_cnt_pos": None,
            "u10_cnt_4w_pct": None,
            "u10_cnt_12w_pct": None,
            "u10_cnt_26w_pct": None,
            "tier_deltas_4w": [],
            "banner_cls": "neutral",
            "banner_icon": "ℹ️",
            "banner_title": "【集保資料不足】",
            "banner_desc": "尚無足夠歷週集保分散資料可供判斷。",
        }

    tier_tuples = [extract_tdcc_tier_metrics(h, big_k, small_k) for h in hist]
    o200s = [t[0] for t in tier_tuples]
    o200_cnts = [t[1] for t in tier_tuples]
    u200_ratios = [t[2] for t in tier_tuples]
    u200_cnts = [t[3] for t in tier_tuples]

    last = hist[-1]
    w4_idx = -5 if len(hist) >= 5 else 0
    w12_idx = -13 if len(hist) >= 13 else 0

    o200 = round(o200s[-1], 2)
    u200 = round(u200_ratios[-1], 2)
    o200_1w = round(o200 - o200s[-2], 2)
    u200_1w = round(u200 - u200_ratios[-2], 2)
    o200_4w = round(o200 - o200s[w4_idx], 2)
    u200_4w = round(u200 - u200_ratios[w4_idx], 2)
    o200_12w = round(o200 - o200s[w12_idx], 2)
    o200_26w = round(o200 - o200s[0], 2)

    o200_cnt = o200_cnts[-1]
    o200_cnt_1w = o200_cnt - o200_cnts[-2]
    u200_cnt = u200_cnts[-1]
    u200_cnt_1w = u200_cnt - u200_cnts[-2]

    o_min, o_max = min(o200s), max(o200s)
    o200_pos = round((o200 - o_min) / (o_max - o_min) * 100.0, 0) if o_max > o_min else 50.0
    valid_u_cnts = [c for c in u200_cnts if c > 0]
    if u200_cnt > 0 and valid_u_cnts:
        u_min, u_max = min(valid_u_cnts), max(valid_u_cnts)
        u200_cnt_pos = round((u200_cnt - u_min) / (u_max - u_min) * 100.0, 0) if u_max > u_min else 50.0
    else:
        u200_cnt_pos = 50.0

    u_ref_4w = _nearest_pos_count(u200_cnts, w4_idx)
    u_ref_12w = _nearest_pos_count(u200_cnts, w12_idx)
    u_ref_26w = _nearest_pos_count(u200_cnts, 0)
    u200_cnt_4w_pct = round((u200_cnt / u_ref_4w - 1.0) * 100.0, 1) if (u200_cnt > 0 and u_ref_4w > 0) else 0.0
    u200_cnt_12w_pct = round((u200_cnt / u_ref_12w - 1.0) * 100.0, 1) if (u200_cnt > 0 and u_ref_12w > 0) else 0.0
    u200_cnt_26w_pct = round((u200_cnt / u_ref_26w - 1.0) * 100.0, 1) if (u200_cnt > 0 and u_ref_26w > 0) else 0.0

    is_full = len(hist) >= 10
    is_solid = (
        (o200_pos >= 75.0 and o200_12w > 0 and o200_26w > 0 and u200_cnt_pos <= 30.0 and u200_cnt_4w_pct <= 0.0)
        if is_full
        else (o200_4w >= 0.8 and u200_cnt_4w_pct <= -2.0 and u200_4w <= -0.2)
    )
    is_retail = (
        (is_full and u200_cnt_pos >= 75.0 and u200_cnt_4w_pct > -3.0)
        or (is_full and u200_cnt_12w_pct >= 10.0 and o200_pos < 75.0)
        or (o200_4w <= -0.8 and u200_4w >= 0.3)
        or (o200_1w <= -0.5 and u200_1w >= 0.2)
    )
    is_turning = o200_4w >= 0.5 and o200_12w >= 0 and u200_cnt_4w_pct <= -1.5

    if is_solid:
        label, tone = "🏆 鐵板保護", "solid"
        b_cls, b_icon = "bull", "🏆"
        b_title = "【鐵板籌碼保護】中鼎／長榮航級大戶鎖碼 × 散戶洗淨"
        b_desc = (
            f"{band_prefix}>{big_k}張大戶半年位階 {o200_pos:.0f}%（12週 {o200_12w:+.2f}%、26週 {o200_26w:+.2f}%）× "
            f"<{small_k}張散戶人數半年位階僅 {u200_cnt_pos:.0f}%（近4週 {u200_cnt_4w_pct:+.1f}%），"
            f"籌碼高度集中、套牢風險低。"
        )
    elif is_retail:
        label, tone = "⚠️ 散戶浮額重", "retail"
        b_cls, b_icon = "warn", "🚨"
        b_title = "【警訊！高檔散戶套牢／浮額重】散戶擁擠 × 大戶未鎖碼"
        b_desc = (
            f"{band_prefix}<{small_k}張散戶人數半年位階高達 {u200_cnt_pos:.0f}%（12週 {u200_cnt_12w_pct:+.1f}%、近4週 {u200_cnt_4w_pct:+.1f}%），"
            f">{big_k}張大戶半年位階僅 {o200_pos:.0f}%（12週 {o200_12w:+.2f}%），"
            f"上檔套牢浮額重、勿當籌碼保護。"
        )
    elif is_turning:
        label, tone = "🔄 轉折吸籌", "turning"
        b_cls, b_icon = "info", "🔄"
        b_title = "【底部轉折吸籌】大戶回補 × 散戶反轉減少"
        b_desc = (
            f"{band_prefix}>{big_k}張大戶近4週 {o200_4w:+.2f}%（12週 {o200_12w:+.2f}%），"
            f"<{small_k}張散戶人數近4週減少 {u200_cnt_4w_pct:+.1f}%（半年位階 {u200_cnt_pos:.0f}%），"
            f"籌碼初現轉折跡象。"
        )
    else:
        label, tone = "➖ 籌碼中性", "neutral"
        b_cls, b_icon = "neutral", "⚖️"
        b_title = "【籌碼中性整理】無明顯鐵板保護或極端浮額"
        b_desc = (
            f"{band_prefix}>{big_k}張大戶半年位階 {o200_pos:.0f}%（4週 {o200_4w:+.2f}%），"
            f"<{small_k}張散戶人數半年位階 {u200_cnt_pos:.0f}%（近4週 {u200_cnt_4w_pct:+.1f}%），"
            f"回歸神算分點與均線判斷。"
        )

    return {
        "available": True,
        "major_threshold": big_k,
        "retail_threshold": small_k,
        "price_band_code": band_code,
        "price_band_label": band_label,
        "ref_price": tier_cfg["ref_price"],
        "is_adaptive_tier": is_adaptive,
        "tier_badge": tier_badge,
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
        "u200_ratio": u200,
        "u200_1w": u200_1w,
        "u200_4w": u200_4w,
        "u200_cnt": u200_cnt,
        "u200_cnt_1w": u200_cnt_1w,
        "u200_cnt_pos": u200_cnt_pos,
        "u200_cnt_4w_pct": u200_cnt_4w_pct,
        "u200_cnt_12w_pct": u200_cnt_12w_pct,
        "u200_cnt_26w_pct": u200_cnt_26w_pct,
        # Backward-compatible aliases pointing to the active retail metrics
        "u10_ratio": u200,
        "u10_1w": u200_1w,
        "u10_4w": u200_4w,
        "u10_cnt": u200_cnt,
        "u10_cnt_1w": u200_cnt_1w,
        "u10_cnt_pos": u200_cnt_pos,
        "u10_cnt_4w_pct": u200_cnt_4w_pct,
        "u10_cnt_12w_pct": u200_cnt_12w_pct,
        "u10_cnt_26w_pct": u200_cnt_26w_pct,
        "tier_deltas_4w": compute_4w_tier_deltas(hist),
        "banner_cls": b_cls,
        "banner_icon": b_icon,
        "banner_title": b_title,
        "banner_desc": b_desc,
    }


def _nearest_pos_float(arr: List[float], idx: int) -> float:
    """回傳指定索引之正浮點數，若為 0 缺值則向鄰近 ±1/±2 週尋值，仍無則回傳 0.0"""
    n = len(arr)
    if n == 0:
        return 0.0
    norm_idx = idx if idx >= 0 else n + idx
    if norm_idx < 0:
        norm_idx = 0
    elif norm_idx >= n:
        norm_idx = n - 1
    if arr[norm_idx] > 0:
        return float(arr[norm_idx])
    for d in (1, 2):
        for cand in (norm_idx - d, norm_idx + d):
            if 0 <= cand < n and arr[cand] > 0:
                return float(arr[cand])
    return 0.0


def _pearson_corr(xs: List[float], ys: List[float]) -> float:
    """Compute Pearson correlation coefficient (pure stdlib); returns 0.0 when degenerate."""
    n = len(xs)
    if n < 3 or len(ys) != n:
        return 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if dx == 0.0 or dy == 0.0:
        return 0.0
    return num / (dx * dy)


def evaluate_tdcc_52w_lifecycle(
    hist_52w: List[Dict[str, Any]],
    prices_by_date: Optional[Dict[str, float]] = None,
    current_price: Optional[float] = None,
) -> Dict[str, Any]:
    """
    52-week full lifecycle TDCC classifier built strictly on real `>400張% × 總股東人數 × 週收盤價`.
    `hist_52w` must be sorted oldest -> newest.
    """
    unavailable: Dict[str, Any] = {
        "available": False,
        "weeks_count": 0,
        "week_date": "",
        "o400_now": None,
        "o400_4w": None,
        "o400_12w": None,
        "o400_52w": None,
        "o400_pos_52w": None,
        "holders_now": 0,
        "holders_4w_pct": None,
        "holders_12w_pct": None,
        "holders_52w_pct": None,
        "holders_pos_52w": None,
        "price_now": 0.0,
        "price_4w_pct": None,
        "price_12w_pct": None,
        "price_52w_pct": None,
        "price_pos_52w": None,
        "o400_4w_softening": False,
        "er_12w": None,
        "mirror_corr_26w": None,
        "max_1w_share_12w": None,
        "er_4w": None,
        "o400_prev4w": None,
        "max_1w_share_4w": None,
        "is_v3_turn": False,
        "v3_turn_badge": "",
        "v3_turn_score": 0.0,
        "is_clean_trend": False,
        "clean_trend_badge": "—",
        "clean_trend_reason": "",
        "raw_lifecycle_code": "unknown",
        "lifecycle_code": "unknown",
        "lifecycle_badge": "—",
        "lifecycle_tone": "unknown",
        "is_top_divergence": False,
        "early_warning": "",
        "summary_desc": "尚無足夠 52 週集保資料（需至少 13 週）。",
        "line_alert_text": "",
        "signal_score": 0.0,
    }
    if not hist_52w:
        return unavailable

    p_map = prices_by_date or {}
    normalized: List[Dict[str, Any]] = []
    for r in hist_52w:
        w_date = str(r.get("week_date") or r.get("date") or "").strip()
        if not w_date:
            continue
        t_data = _parse_tiers_dict(r)
        pcts = t_data.get("pct") or []
        cnts = t_data.get("cnt") or []

        o400 = float(r.get("over_400_ratio") or r.get("over_400_pct") or 0.0)
        if o400 <= 0 and isinstance(pcts, list) and len(pcts) >= 15:
            o400 = round(sum(float(x or 0.0) for x in pcts[11:15]), 2)
        if o400 <= 0:
            continue

        holders = int(
            r.get("total_holders")
            or t_data.get("total_holders")
            or (sum(int(x or 0) for x in cnts) if isinstance(cnts, list) and len(cnts) == 15 else 0)
            or 0
        )
        price = float(r.get("close_price") or r.get("price") or 0.0)
        if price <= 0 and w_date in p_map:
            price = float(p_map.get(w_date) or 0.0)

        normalized.append({
            "week_date": w_date,
            "o400": round(o400, 2),
            "holders": holders,
            "price": round(price, 2) if price > 0 else 0.0,
        })

    normalized.sort(key=lambda x: x["week_date"])
    window = normalized[-52:]
    if len(window) < 13:
        out = dict(unavailable)
        out["weeks_count"] = len(window)
        out["week_date"] = window[-1]["week_date"] if window else ""
        return out

    if window[-1]["price"] <= 0 and current_price is not None and float(current_price) > 0:
        window[-1]["price"] = round(float(current_price), 2)

    o400s = [w["o400"] for w in window]
    holders_arr = [w["holders"] for w in window]
    prices_arr = [w["price"] for w in window]

    w4_idx = -5 if len(window) >= 5 else 0
    w12_idx = -13 if len(window) >= 13 else 0

    o400_now = round(o400s[-1], 2)
    o400_4w = round(o400_now - o400s[w4_idx], 2)
    o400_12w = round(o400_now - o400s[w12_idx], 2)
    o400_52w = round(o400_now - o400s[0], 2)
    o_min, o_max = min(o400s), max(o400s)
    o400_pos_52w = round((o400_now - o_min) / (o_max - o_min) * 100.0, 1) if o_max > o_min else 50.0

    holders_now = _nearest_pos_count(holders_arr, -1)
    h_ref_4w = _nearest_pos_count(holders_arr, w4_idx)
    h_ref_12w = _nearest_pos_count(holders_arr, w12_idx)
    h_ref_52w = _nearest_pos_count(holders_arr, 0)
    holders_4w_pct = round((holders_now / h_ref_4w - 1.0) * 100.0, 1) if (holders_now > 0 and h_ref_4w > 0) else 0.0
    holders_12w_pct = round((holders_now / h_ref_12w - 1.0) * 100.0, 1) if (holders_now > 0 and h_ref_12w > 0) else 0.0
    holders_52w_pct = round((holders_now / h_ref_52w - 1.0) * 100.0, 1) if (holders_now > 0 and h_ref_52w > 0) else 0.0
    valid_h = [h for h in holders_arr if h > 0]
    if holders_now > 0 and valid_h:
        h_min, h_max = min(valid_h), max(valid_h)
        holders_pos_52w = round((holders_now - h_min) / (h_max - h_min) * 100.0, 1) if h_max > h_min else 50.0
    else:
        holders_pos_52w = 50.0

    price_now = _nearest_pos_float(prices_arr, -1)
    p_ref_4w = _nearest_pos_float(prices_arr, w4_idx)
    p_ref_12w = _nearest_pos_float(prices_arr, w12_idx)
    p_ref_52w = _nearest_pos_float(prices_arr, 0)
    price_4w_pct = round((price_now / p_ref_4w - 1.0) * 100.0, 1) if (price_now > 0 and p_ref_4w > 0) else 0.0
    price_12w_pct = round((price_now / p_ref_12w - 1.0) * 100.0, 1) if (price_now > 0 and p_ref_12w > 0) else 0.0
    price_52w_pct = round((price_now / p_ref_52w - 1.0) * 100.0, 1) if (price_now > 0 and p_ref_52w > 0) else 0.0
    valid_p = [p for p in prices_arr if p > 0]
    if price_now > 0 and valid_p:
        p_min, p_max = min(valid_p), max(valid_p)
        price_pos_52w = round((price_now - p_min) / (p_max - p_min) * 100.0, 1) if p_max > p_min else 50.0
    else:
        price_pos_52w = 50.0

    o400_4w_softening = bool(o400_12w > 0 and o400_4w <= -0.8)

    # Clean-Trend ('好球帶') Abstention Gate: validated on 303 stocks / 12,087 rolling stock-weeks
    seg = o400s[-13:]
    net_move = abs(seg[-1] - seg[0])
    diffs = [abs(seg[k] - seg[k - 1]) for k in range(1, len(seg))]
    total_path = sum(diffs)
    er_12w = round(net_move / total_path, 3) if total_path > 0 else 0.0
    max_1w_share_12w = round(max(diffs) / net_move, 3) if (diffs and net_move > 1e-6) else 1.0
    pairs_26w = [(float(w["o400"]), float(w["holders"])) for w in window[-26:] if w["o400"] > 0 and w["holders"] > 0]
    mirror_corr_26w = (
        round(_pearson_corr([p[0] for p in pairs_26w], [p[1] for p in pairs_26w]), 3)
        if len(pairs_26w) >= 6
        else 0.0
    )
    is_clean_trend = bool(er_12w >= 0.45 and max_1w_share_12w < 0.65 and mirror_corr_26w <= -0.50)
    if is_clean_trend:
        clean_trend_badge = "✅ 高秩序趨勢股"
        clean_trend_reason = (
            f"平滑度 ER {er_12w:.2f}｜鏡像 r {mirror_corr_26w:+.2f}｜單週佔比 {max_1w_share_12w * 100:.0f}%"
        )
    else:
        fail_parts: List[str] = []
        if er_12w < 0.45:
            fail_parts.append(f"ER {er_12w:.2f}<0.45")
        if mirror_corr_26w > -0.50:
            fail_parts.append(f"鏡像r {mirror_corr_26w:+.2f}>-0.50")
        if max_1w_share_12w >= 0.65:
            fail_parts.append(f"單週跳階 {max_1w_share_12w * 100:.0f}%≥65%")
        clean_trend_badge = "🔇 籌碼雜亂（集保棄權）"
        clean_trend_reason = "、".join(fail_parts)

    # V3 Low/Mid-Range 4W Mirror Inflection Radar (validated on 303 stocks: T+4W WR 66.7%, T+12W PF 4.45)
    seg4 = o400s[-5:] if len(o400s) >= 5 else o400s
    net4 = abs(seg4[-1] - seg4[0]) if len(seg4) >= 2 else 0.0
    diffs4 = [abs(seg4[k] - seg4[k - 1]) for k in range(1, len(seg4))]
    path4 = sum(diffs4)
    er_4w = round(net4 / path4, 3) if path4 > 0 else 0.0
    max_1w_share_4w = round(max(diffs4) / net4, 3) if (diffs4 and net4 > 1e-6) else 1.0
    o400_prev4w = round(o400s[-5] - o400s[-9], 2) if len(o400s) >= 9 else 0.0
    is_v3_turn = bool(
        len(o400s) >= 9
        and mirror_corr_26w <= -0.75
        and er_4w >= 0.70
        and max_1w_share_4w < 0.75
        and o400_4w >= 1.0
        and holders_4w_pct <= -3.0
        and o400_prev4w <= 0.0
        and price_pos_52w <= 70.0
    )
    v3_turn_badge = "⚡ 低檔4W鏡像轉折" if is_v3_turn else ""
    v3_turn_score = (
        round(
            min(
                100.0,
                45.0
                + min(25.0, max(o400_4w, 0.0) * 7.0)
                + min(20.0, abs(min(holders_4w_pct, 0.0)) * 2.0)
                + max(0.0, (70.0 - price_pos_52w) * 0.15),
            ),
            1,
        )
        if is_v3_turn
        else 0.0
    )

    is_top_div = (
        (price_pos_52w >= 65.0 or price_12w_pct >= 15.0)
        and (o400_12w <= -1.0 or (o400_4w <= -0.8 and o400_pos_52w < 80.0))
        and (holders_12w_pct >= 8.0 or holders_4w_pct >= 4.0)
    )
    is_stealth_acc = (
        o400_pos_52w >= 75.0
        and (o400_12w >= 1.5 or (o400_12w >= 0.8 and o400_4w >= 0.5))
        and (holders_12w_pct <= -3.0 or (holders_pos_52w <= 30.0 and holders_4w_pct <= -1.0))
        and (-15.0 <= price_12w_pct <= 20.0)
        and price_pos_52w <= 80.0
    )
    is_locked_markup = (
        (price_12w_pct > 20.0 or price_pos_52w >= 75.0)
        and o400_pos_52w >= 70.0
        and o400_12w >= 0.0
        and o400_4w >= -0.3
        and holders_12w_pct < 10.0
        and holders_4w_pct < 5.0
    )
    is_bear_dist = (
        o400_pos_52w <= 35.0
        and o400_12w < 0.0
        and (holders_12w_pct >= 3.0 or holders_pos_52w >= 70.0)
    )

    early_warning = ""
    line_alert_text = ""
    signal_score = 0.0

    if is_top_div:
        code = "top_divergence"
        badge = "🚨 高檔背離派發"
        tone = "danger"
        line_alert_text = f"🚨 52W高檔背離：>400張12W {o400_12w:+.1f}%・股東數{holders_12w_pct:+.0f}%，防主力倒貨"
        summary_desc = (
            f"股價處52週相對高檔（位階 {price_pos_52w:.0f}%、12W {price_12w_pct:+.1f}%），"
            f"但 >400張大戶明確調節（12W {o400_12w:+.2f}%、4W {o400_4w:+.2f}%）"
            f"且總股東數暴增（12W {holders_12w_pct:+.1f}%、4W {holders_4w_pct:+.1f}%），嚴防主力高檔倒貨。"
        )
        signal_score = round(
            min(
                100.0,
                40.0
                + min(25.0, abs(min(o400_12w, 0.0)) * 6.0 + abs(min(o400_4w, 0.0)) * 5.0)
                + min(25.0, max(holders_12w_pct, 0.0) * 0.8 + max(holders_4w_pct, 0.0) * 1.2)
                + max(0.0, (price_pos_52w - 50.0) * 0.2),
            ),
            1,
        )
    elif is_stealth_acc:
        code = "stealth_accumulation"
        badge = "🐟 潛伏吸籌剪刀差"
        tone = "bull"
        summary_desc = (
            f">400張大戶站上52週高位（位階 {o400_pos_52w:.0f}%、12W {o400_12w:+.2f}%、4W {o400_4w:+.2f}%），"
            f"同時總股東數明顯減少（12W {holders_12w_pct:+.1f}%、位階 {holders_pos_52w:.0f}%），"
            f"股價尚處盤整／初起漲（12W {price_12w_pct:+.1f}%），具主力潛伏剪刀差特徵。"
        )
        signal_score = round(
            min(
                100.0,
                40.0
                + min(25.0, max(o400_12w, 0.0) * 5.5 + max(o400_4w, 0.0) * 4.0)
                + min(25.0, abs(min(holders_12w_pct, 0.0)) * 1.8)
                + max(0.0, (o400_pos_52w - 70.0) * 0.3),
            ),
            1,
        )
    elif is_locked_markup:
        code = "locked_markup"
        badge = "🚀 高檔鎖碼主升"
        tone = "bull"
        summary_desc = (
            f"股價已起漲（12W {price_12w_pct:+.1f}%、位階 {price_pos_52w:.0f}%），"
            f"惟 >400張大戶穩守52週高檔（位階 {o400_pos_52w:.0f}%、4W {o400_4w:+.2f}%）"
            f"且股東人數未失控（12W {holders_12w_pct:+.1f}%），主升籌碼鎖定良好，可順勢續抱。"
        )
        signal_score = round(min(100.0, 50.0 + (o400_pos_52w - 60.0) * 0.5), 1)
    elif is_bear_dist:
        code = "bear_distribution"
        badge = "🧊 空頭派發／冬眠"
        tone = "warn"
        summary_desc = (
            f">400張大戶陷落52週低位（位階 {o400_pos_52w:.0f}%、12W {o400_12w:+.2f}%）"
            f"且總股東數續增／套牢（12W {holders_12w_pct:+.1f}%、位階 {holders_pos_52w:.0f}%），"
            f"屬弱勢派發期，宜避開等待籌碼止跌翻揚。"
        )
        signal_score = round(min(100.0, 40.0 + abs(min(o400_12w, 0.0)) * 5.0), 1)
    else:
        code = "neutral"
        badge = "⚪ 中性整理"
        tone = "neutral"
        summary_desc = (
            f">400張大戶52週位階 {o400_pos_52w:.0f}%（12W {o400_12w:+.2f}%、4W {o400_4w:+.2f}%），"
            f"總股東數12W {holders_12w_pct:+.1f}%（位階 {holders_pos_52w:.0f}%），"
            f"股價12W {price_12w_pct:+.1f}%（位階 {price_pos_52w:.0f}%）。"
        )
        if o400_4w_softening:
            early_warning = "⚠️ 近4週>400張初見鬆動，留心連週續降"
            summary_desc += f" {early_warning}。"

    raw_lifecycle_code = code
    if not is_clean_trend and raw_lifecycle_code in ("stealth_accumulation", "top_divergence"):
        code = "noisy_abstain"
        badge = "🔇 籌碼雜亂（集保棄權）"
        tone = "neutral"
        is_top_div = False
        line_alert_text = ""
        signal_score = 0.0
        summary_desc = (
            f"籌碼未過好球帶（{clean_trend_reason}），屬雜亂震盪或單週事件跳階，系統主動棄權不預測。"
        )
    else:
        is_top_div = bool(is_top_div and is_clean_trend)
        if not is_top_div:
            line_alert_text = ""

    return {
        "available": True,
        "weeks_count": len(window),
        "week_date": window[-1]["week_date"],
        "o400_now": o400_now,
        "o400_4w": o400_4w,
        "o400_12w": o400_12w,
        "o400_52w": o400_52w,
        "o400_pos_52w": o400_pos_52w,
        "holders_now": holders_now,
        "holders_4w_pct": holders_4w_pct,
        "holders_12w_pct": holders_12w_pct,
        "holders_52w_pct": holders_52w_pct,
        "holders_pos_52w": holders_pos_52w,
        "price_now": round(price_now, 2),
        "price_4w_pct": price_4w_pct,
        "price_12w_pct": price_12w_pct,
        "price_52w_pct": price_52w_pct,
        "price_pos_52w": price_pos_52w,
        "o400_4w_softening": o400_4w_softening,
        "er_12w": er_12w,
        "mirror_corr_26w": mirror_corr_26w,
        "max_1w_share_12w": max_1w_share_12w,
        "er_4w": er_4w,
        "o400_prev4w": o400_prev4w,
        "max_1w_share_4w": max_1w_share_4w,
        "is_v3_turn": is_v3_turn,
        "v3_turn_badge": v3_turn_badge,
        "v3_turn_score": v3_turn_score,
        "is_clean_trend": is_clean_trend,
        "clean_trend_badge": clean_trend_badge,
        "clean_trend_reason": clean_trend_reason,
        "raw_lifecycle_code": raw_lifecycle_code,
        "lifecycle_code": code,
        "lifecycle_badge": badge,
        "lifecycle_tone": tone,
        "is_top_divergence": bool(is_top_div),
        "early_warning": early_warning,
        "summary_desc": summary_desc,
        "line_alert_text": line_alert_text,
        "signal_score": signal_score,
    }
