"""
Convertible Bond (CB) Chip Thermometer & Arbitrage Pressure Radar
=================================================================
Uses 1 official TPEx OpenAPI call (`bond_ISSBD5_data`) to track all active
TWSE + TPEx domestic convertible bonds and combines with `MI_MARGN` / `zcn.djhtm`
short-repay (`券償`) metrics to surface 3 actionable chip states:
- ⚠️ CB套利壓盤警戒 (`arbitrage_pressure`): Large outstanding CB + active short-repay (`券償`) or deep in-the-money conversion supply
- 💎 CB潛在作價 (`put_catalyst`): High remaining CB near put option date or conversion price with low `券償`
- ✅ CB幾近消化 (`nearly_cleared`): <25% remaining and quiet `券償`
- 📌 流通CB觀察 (`active_watch`): General outstanding CB awareness
"""

import datetime
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional
import requests

logger = logging.getLogger(__name__)

TPEX_CB_OPENAPI_URL = "https://www.tpex.org.tw/openapi/v1/bond_ISSBD5_data"
_UA_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
_TW_TZ = datetime.timezone(datetime.timedelta(hours=8))

_CB_MAP_CACHE: Optional[Dict[str, List[Dict[str, Any]]]] = None


def load_adjusted_conv_overrides() -> Dict[str, float]:
    """Load verified post-dividend adjusted conversion-price overrides from local configs."""
    overrides: Dict[str, float] = {}
    root = Path(__file__).resolve().parent.parent
    ctci_cfg = root / "data" / "ctci_9933_key_brokers.json"
    if ctci_cfg.exists():
        try:
            cb_ref = json.loads(ctci_cfg.read_text(encoding="utf-8")).get("cb_reference") or {}
            bc = str(cb_ref.get("bond_code") or "").strip()
            adj = _safe_float(cb_ref.get("adjusted_conv_price_approx"), 0.0)
            if bc and adj > 0:
                overrides[bc] = adj
        except Exception:
            pass
    return overrides


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        if val is None or val == "":
            return default
        return float(str(val).replace(",", "").strip())
    except Exception:
        return default


def _fmt_iso_yyyymmdd(val: Any) -> str:
    s = str(val or "").strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return ""


def fetch_active_cb_map(
    force_refresh: bool = False, timeout: int = 12
) -> Dict[str, List[Dict[str, Any]]]:
    """Fetch and cache active domestic convertible bonds grouped by IssuerCode."""
    global _CB_MAP_CACHE
    if _CB_MAP_CACHE is not None and not force_refresh:
        return _CB_MAP_CACHE

    today_yyyymmdd = datetime.datetime.now(_TW_TZ).strftime("%Y%m%d")
    cb_map: Dict[str, List[Dict[str, Any]]] = {}

    try:
        resp = requests.get(TPEX_CB_OPENAPI_URL, headers=_UA_HEADERS, timeout=timeout)
        if resp.status_code != 200:
            logger.warning(f"TPEx CB OpenAPI HTTP {resp.status_code}，略過可轉債檢測")
            return {}
        rows = resp.json()
        if not isinstance(rows, list):
            logger.warning("TPEx CB OpenAPI 回傳非陣列格式，略過可轉債檢測")
            return {}

        adj_overrides = load_adjusted_conv_overrides()
        for row in rows:
            if not isinstance(row, dict):
                continue
            issuer_code = str(row.get("IssuerCode") or "").strip()
            if not issuer_code:
                continue
            # Exclude non-TWD bonds & private placements (ListingStatus='5' or empty BondCode)
            currency = str(row.get("Currency") or "1").strip()
            listing_status = str(row.get("ListingStatus") or "").strip()
            bond_code = str(row.get("BondCode") or "").strip()
            if currency != "1" or listing_status == "5" or not bond_code:
                continue

            issue_amt = _safe_float(row.get("IssueAmount"), 0.0)
            out_amt = _safe_float(row.get("OutstandingAmount"), 0.0)
            maturity_raw = str(row.get("MaturityDate") or "").strip()
            if out_amt <= 0:
                continue
            if len(maturity_raw) == 8 and maturity_raw.isdigit() and maturity_raw < today_yyyymmdd:
                continue

            conv_start_raw = str(row.get("Conversion/ExchangePeriodStartDate") or "").strip()
            is_locked = bool(
                len(conv_start_raw) == 8 and conv_start_raw.isdigit() and conv_start_raw > today_yyyymmdd
            )

            issue_yi = round(issue_amt / 1e8, 2)
            outstanding_yi = round(out_amt / 1e8, 2)
            rem_ratio = round(out_amt / issue_amt * 100.0, 1) if issue_amt > 0 else 0.0
            init_conv_price = _safe_float(
                row.get("Conversion/ExchangePriceAtIssuance"), 0.0
            )
            eff_conv_price = adj_overrides.get(bond_code, init_conv_price)
            is_adj = bond_code in adj_overrides

            cb_map.setdefault(issuer_code, []).append(
                {
                    "issuer_code": issuer_code,
                    "issuer_name": str(row.get("IssuerName") or "").strip(),
                    "bond_code": bond_code,
                    "short_name": str(row.get("ShortName") or "").strip(),
                    "issue_yi": issue_yi,
                    "outstanding_yi": outstanding_yi,
                    "remaining_ratio": rem_ratio,
                    "init_conv_price": round(init_conv_price, 2),
                    "effective_conv_price": round(eff_conv_price, 2),
                    "conv_price_is_adjusted": is_adj,
                    "conv_start_date": _fmt_iso_yyyymmdd(conv_start_raw),
                    "is_locked": is_locked,
                    "put_date": _fmt_iso_yyyymmdd(row.get("PutOptionDate")),
                    "maturity_date": _fmt_iso_yyyymmdd(maturity_raw),
                    "change_date": _fmt_iso_yyyymmdd(row.get("OutstandingChangeDate")),
                }
            )

        for sid in cb_map:
            cb_map[sid].sort(key=lambda x: x["outstanding_yi"], reverse=True)

        _CB_MAP_CACHE = cb_map
        return cb_map
    except Exception as exc:
        logger.warning(f"抓取 TPEx CB OpenAPI 失敗，略過可轉債檢測: {exc}")
        return {}


def evaluate_cb_context(
    stock_id: str,
    current_price: float = 0.0,
    margin_data: Optional[Dict[str, Any]] = None,
    anchor_date: Optional[str] = None,
    cb_map: Optional[Dict[str, List[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Evaluate active CB chip status and arbitrage / put-option catalyst signals."""
    sid = str(stock_id or "").strip()
    resolved_map = cb_map if cb_map is not None else fetch_active_cb_map()
    cbs = resolved_map.get(sid, []) if isinstance(resolved_map, dict) else []

    if not cbs:
        return {
            "has_active_cb": False,
            "status_code": "none",
            "tag": "",
            "short_tag": "",
            "tone": "none",
            "summary_text": "",
            "detail_compact": "",
            "cbs": [],
        }

    unlocked_cbs = [c for c in cbs if not c.get("is_locked")]
    if not unlocked_cbs:
        primary = cbs[0]
        return {
            "has_active_cb": True,
            "status_code": "lockup",
            "tag": "🔒 CB閉鎖期觀察",
            "short_tag": "🔒CB閉鎖期",
            "tone": "neutral",
            "summary_text": f"{primary.get('short_name','CB')} 尚在法定轉換閉鎖期（開放日 {primary.get('conv_start_date') or '待公告'}），暫無轉換券償套利壓力。",
            "detail_compact": f"{primary.get('short_name','CB')} 閉鎖中",
            "cbs": cbs,
        }

    primary = unlocked_cbs[0]
    total_issue_yi = round(sum(float(c.get("issue_yi") or 0.0) for c in cbs), 2)
    total_outstanding_yi = round(sum(float(c.get("outstanding_yi") or 0.0) for c in cbs), 2)
    remaining_ratio = (
        round(total_outstanding_yi / total_issue_yi * 100.0, 1)
        if total_issue_yi > 0
        else float(primary.get("remaining_ratio") or 0.0)
    )

    m = margin_data or {}
    short_repay_today = int(m.get("short_repay_today") or 0)
    short_repay_5d = int(m.get("short_repay_5d") or 0)
    short_buy_5d = int(m.get("short_buy_5d") or 0)

    init_conv_price = float(primary.get("init_conv_price") or 0.0)
    put_date = str(primary.get("put_date") or "")

    ref_dt = datetime.datetime.now(_TW_TZ).date()
    if anchor_date and len(anchor_date) >= 10:
        try:
            ref_dt = datetime.date.fromisoformat(anchor_date[:10])
        except Exception:
            pass

    days_to_put: Optional[int] = None
    if put_date:
        try:
            days_to_put = (datetime.date.fromisoformat(put_date) - ref_dt).days
        except Exception:
            days_to_put = None

    has_heavy_supply = total_outstanding_yi >= 5.0 or remaining_ratio >= 30.0
    active_arb_repay = short_repay_5d >= 150 or (
        short_repay_5d >= 50 and short_repay_5d >= short_buy_5d * 2
    )
    deep_itm_heavy = False
    has_put_catalyst = False
    for cb in unlocked_cbs:
        cb_init = float(cb.get("init_conv_price") or 0.0)
        cb_eff = float(cb.get("effective_conv_price") or cb_init)
        cb_rem = float(cb.get("remaining_ratio") or 0.0)
        cb_out = float(cb.get("outstanding_yi") or 0.0)
        cb_put = str(cb.get("put_date") or "")
        cb_days_put: Optional[int] = None
        if cb_put:
            try:
                cb_days_put = (datetime.date.fromisoformat(cb_put) - ref_dt).days
            except Exception:
                cb_days_put = None
        if current_price > 0 and cb_eff > 0:
            # Known adjusted or original >= 1.15x with heavy supply, OR already partially converted (<=85%) & >= 1.05x init
            if (current_price >= cb_eff * 1.15 and (total_outstanding_yi >= 15.0 or cb_out >= 15.0)) or (
                cb_rem <= 85.0 and cb_init > 0 and current_price >= cb_init * 1.05 and cb_out >= 10.0
            ):
                deep_itm_heavy = True
        if cb_rem >= 40.0 and short_repay_5d < 50:
            already_converting_itm = (cb_rem <= 85.0 and current_price > 0 and cb_eff > 0 and current_price >= cb_eff * 1.02)
            if not already_converting_itm and (
                (cb_days_put is not None and 0 < cb_days_put <= 210)
                or (current_price > 0 and cb_eff > 0 and 0.80 * cb_eff <= current_price <= 1.08 * cb_eff)
            ):
                has_put_catalyst = True

    if has_heavy_supply and (active_arb_repay or deep_itm_heavy):
        status_code = "arbitrage_pressure"
        tag = "⚠️ CB套利壓盤警戒"
        short_tag = "⚠️CB套利壓盤"
        tone = "warn"
    elif has_put_catalyst:
        status_code = "put_catalyst"
        tag = "💎 CB潛在作價"
        short_tag = "💎CB潛在作價"
        tone = "bull"
    elif remaining_ratio < 25.0 and short_repay_5d < 50:
        status_code = "nearly_cleared"
        tag = "✅ CB幾近消化"
        short_tag = "✅CB已近消化"
        tone = "neutral"
    else:
        status_code = "active_watch"
        tag = "📌 流通CB觀察"
        short_tag = "📌流通CB"
        tone = "info"

    cb_label = (
        f"{primary['short_name']}({primary['bond_code']})"
        if primary.get("short_name") and primary.get("bond_code")
        else (primary.get("short_name") or primary.get("bond_code") or "CB")
    )
    if len(cbs) > 1:
        cb_label = f"{cb_label} 等{len(cbs)}檔"

    parts = [f"{cb_label} 未轉換 {total_outstanding_yi:.1f}億({remaining_ratio:.1f}%)"]
    if short_repay_5d > 0 or short_repay_today > 0:
        parts.append(f"近5日券償 {short_repay_5d:,}張(券買{short_buy_5d:,}張)")
    if put_date:
        if days_to_put is not None and 0 < days_to_put <= 210:
            parts.append(f"賣回日 {put_date}(剩{days_to_put}天)")
        else:
            parts.append(f"賣回日 {put_date}")
    elif init_conv_price > 0:
        parts.append(f"原始轉換價 {init_conv_price:.1f}元")

    summary_text = "｜".join(parts)
    detail_compact = (
        f"CB:{primary.get('short_name') or primary.get('bond_code')} "
        f"餘{total_outstanding_yi:.1f}億({remaining_ratio:.0f}%)"
    )
    if short_repay_5d > 0:
        detail_compact += f" 5D券償{short_repay_5d:,}張"

    return {
        "has_active_cb": True,
        "status_code": status_code,
        "tag": tag,
        "short_tag": short_tag,
        "tone": tone,
        "total_issue_yi": total_issue_yi,
        "total_outstanding_yi": total_outstanding_yi,
        "remaining_ratio": remaining_ratio,
        "short_repay_today": short_repay_today,
        "short_repay_5d": short_repay_5d,
        "short_buy_5d": short_buy_5d,
        "days_to_put": days_to_put,
        "summary_text": summary_text,
        "detail_compact": detail_compact,
        "cbs": cbs,
    }
