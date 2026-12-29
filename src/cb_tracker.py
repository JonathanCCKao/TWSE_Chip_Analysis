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
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import requests

logger = logging.getLogger(__name__)

TPEX_CB_OPENAPI_URL = "https://www.tpex.org.tw/openapi/v1/bond_ISSBD5_data"
CB_CACHE_PATH = Path(__file__).resolve().parent.parent / "data" / "cb_active_cache.json"
_UA_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
_TW_TZ = datetime.timezone(datetime.timedelta(hours=8))

_CB_MAP_CACHE: Optional[Dict[str, List[Dict[str, Any]]]] = None
_CB_META_CACHE: Optional[Dict[str, Any]] = None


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


def _calc_age_days(issue_date_iso: str, today_dt: datetime.date) -> int:
    if issue_date_iso and len(issue_date_iso) >= 10:
        try:
            iss_d = datetime.date.fromisoformat(issue_date_iso[:10])
            return max(0, (today_dt - iss_d).days)
        except Exception:
            pass
    return 9999


def _refresh_cached_cb_map(
    raw_map: Dict[str, List[Dict[str, Any]]],
    today_dt: datetime.date,
    adj_overrides: Dict[str, float],
) -> Dict[str, List[Dict[str, Any]]]:
    """Re-evaluate expiry, lockup, age_days, and adjusted conv overrides on cached CB rows."""
    today_iso = today_dt.isoformat()
    out: Dict[str, List[Dict[str, Any]]] = {}
    for sid, items in raw_map.items():
        if not isinstance(items, list):
            continue
        cleaned: List[Dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            mat_iso = str(item.get("maturity_date") or "").strip()
            if mat_iso and len(mat_iso) >= 10 and mat_iso[:10] < today_iso:
                continue
            bc = str(item.get("bond_code") or "").strip()
            conv_start_iso = str(item.get("conv_start_date") or "").strip()
            is_locked = bool(conv_start_iso and len(conv_start_iso) >= 10 and conv_start_iso[:10] > today_iso)
            init_conv = _safe_float(item.get("init_conv_price"), 0.0)
            eff_conv = adj_overrides.get(bc, init_conv)
            row = dict(item)
            row["is_locked"] = is_locked
            row["age_days"] = _calc_age_days(str(item.get("issue_date") or ""), today_dt)
            row["effective_conv_price"] = round(eff_conv, 2)
            row["conv_price_is_adjusted"] = bc in adj_overrides
            cleaned.append(row)
        if cleaned:
            cleaned.sort(key=lambda x: float(x.get("outstanding_yi") or 0.0), reverse=True)
            out[sid] = cleaned
    return out


def fetch_active_cb_map_with_status(
    force_refresh: bool = False,
    timeout: int = 25,
    retries: int = 3,
    cache_path: Path = CB_CACHE_PATH,
) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, Any]]:
    """Fetch active domestic CBs with retries, local cache fallback, and explicit availability status."""
    global _CB_MAP_CACHE, _CB_META_CACHE
    use_global = Path(cache_path) == CB_CACHE_PATH
    if use_global and _CB_MAP_CACHE is not None and _CB_META_CACHE is not None and not force_refresh:
        return _CB_MAP_CACHE, _CB_META_CACHE

    today_dt = datetime.datetime.now(_TW_TZ).date()
    today_iso = today_dt.isoformat()
    today_yyyymmdd = today_dt.strftime("%Y%m%d")
    adj_overrides = load_adjusted_conv_overrides()

    last_exc: Optional[Exception] = None
    rows: Any = None
    max_attempts = max(1, int(retries))
    for attempt in range(max_attempts):
        try:
            resp = requests.get(TPEX_CB_OPENAPI_URL, headers=_UA_HEADERS, timeout=timeout)
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code}")
            payload = resp.json()
            if not isinstance(payload, list):
                raise RuntimeError("回傳非陣列格式")
            rows = payload
            break
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < max_attempts:
                time.sleep(1.5)

    if rows is not None:
        cb_map: Dict[str, List[Dict[str, Any]]] = {}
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
            issue_date_iso = _fmt_iso_yyyymmdd(row.get("IssueDate"))
            age_days = _calc_age_days(issue_date_iso, today_dt)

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
                    "issue_date": issue_date_iso,
                    "age_days": age_days,
                    "conv_start_date": _fmt_iso_yyyymmdd(conv_start_raw),
                    "is_locked": is_locked,
                    "put_date": _fmt_iso_yyyymmdd(row.get("PutOptionDate")),
                    "maturity_date": _fmt_iso_yyyymmdd(maturity_raw),
                    "change_date": _fmt_iso_yyyymmdd(row.get("OutstandingChangeDate")),
                }
            )

        for sid in cb_map:
            cb_map[sid].sort(key=lambda x: x["outstanding_yi"], reverse=True)

        meta = {"available": True, "source": "live", "date": today_iso}
        try:
            cp = Path(cache_path)
            cp.parent.mkdir(parents=True, exist_ok=True)
            cp.write_text(
                json.dumps(
                    {"updated_at": today_iso, "source": "tpex_openapi", "cb_map": cb_map},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception as cache_err:
            logger.warning(f"寫入 CB 本地快取失敗 ({cache_path}): {cache_err}")

        if use_global:
            _CB_MAP_CACHE = cb_map
            _CB_META_CACHE = meta
        return cb_map, meta

    # Live fetch failed -> try local cache fallback before declaring unavailable
    cp = Path(cache_path)
    if cp.exists():
        try:
            raw = json.loads(cp.read_text(encoding="utf-8"))
            raw_map = raw.get("cb_map") if isinstance(raw, dict) else None
            cached_date = str(raw.get("updated_at") or "").strip() if isinstance(raw, dict) else ""
            if isinstance(raw_map, dict):
                cached_map = _refresh_cached_cb_map(raw_map, today_dt, adj_overrides)
                meta = {"available": True, "source": "cache", "date": cached_date}
                logger.warning(
                    f"[WARN] TPEx CB OpenAPI 連線失敗 ({last_exc})，降級使用本地快取 (基準日: {cached_date or '未知'})"
                )
                if use_global:
                    _CB_MAP_CACHE = cached_map
                    _CB_META_CACHE = meta
                return cached_map, meta
        except Exception as read_err:
            logger.warning(f"讀取 CB 本地快取失敗 ({cp}): {read_err}")

    logger.warning(f"抓取 TPEx CB OpenAPI 失敗且無可用本地快取，標記為 CB資料暫缺: {last_exc}")
    meta = {"available": False, "source": "unavailable", "date": ""}
    if use_global:
        _CB_MAP_CACHE = {}
        _CB_META_CACHE = meta
    return {}, meta


def fetch_active_cb_map(
    force_refresh: bool = False, timeout: int = 25
) -> Dict[str, List[Dict[str, Any]]]:
    """Fetch and cache active domestic convertible bonds grouped by IssuerCode."""
    cb_map, _ = fetch_active_cb_map_with_status(force_refresh=force_refresh, timeout=timeout)
    return cb_map


def evaluate_cb_context(
    stock_id: str,
    current_price: float = 0.0,
    margin_data: Optional[Dict[str, Any]] = None,
    anchor_date: Optional[str] = None,
    cb_map: Optional[Dict[str, List[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Evaluate active CB chip status and arbitrage / put-option catalyst signals."""
    sid = str(stock_id or "").strip()
    if cb_map is not None:
        resolved_map = cb_map
        cb_meta = {"available": True, "source": "provided", "date": ""}
    else:
        resolved_map, cb_meta = fetch_active_cb_map_with_status()
        if not cb_meta.get("available"):
            return {
                "has_active_cb": False,
                "cb_available": False,
                "status_code": "unavailable",
                "tag": "⚠️ CB資料暫缺",
                "short_tag": "⚠️CB資料暫缺",
                "tone": "unknown",
                "summary_text": "TPEx 可轉債官方資料與本地快取皆暫時無法取得，請勿視為無CB。",
                "detail_compact": "CB資料暫缺",
                "cbs": [],
            }
    cbs = resolved_map.get(sid, []) if isinstance(resolved_map, dict) else []

    if not cbs:
        return {
            "has_active_cb": False,
            "cb_available": True,
            "data_source": cb_meta.get("source", "live"),
            "data_date": cb_meta.get("date", ""),
            "status_code": "none",
            "tag": "",
            "short_tag": "",
            "tone": "none",
            "summary_text": (
                f"（CB快取基準 {str(cb_meta.get('date') or '')[5:].replace('-', '/')}）"
                if cb_meta.get("source") == "cache" and cb_meta.get("date")
                else ""
            ),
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
