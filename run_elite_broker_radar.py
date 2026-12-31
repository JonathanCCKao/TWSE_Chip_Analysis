"""
Strategy 3 Daily Report — Elite Broker Reverse Radar (由人找股日報)
==================================================================
Scans our empirically certified elite broker branches across the entire TWSE/TPEx
market via MoneyDJ multi-mirror `zgb0.djhtm` (amount mode `c=B`, in thousands NTD), cross-checks
paid-in capital, latest price/volume, and active CB overhang (`bond_ISSBD5_data`),
and generates a UX-first mobile-friendly HTML report + summary JSON.
"""

import argparse
import datetime
import html
import json
import re
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from concurrent.futures import ThreadPoolExecutor, as_completed
from src.collector import classify_margin_5d_signal, fetch_institutional_investors, fetch_latest_trade_date, fetch_margin_trading, fetch_moneydj_get
from src.etf_rebalance_guard import evaluate_etf_rebalance_distortion
from src.etf_pool import compute_etf_constituent_diffs, refresh_rebalance_etf_snapshots
from src.chip_events import (
    evaluate_stock_chip_events,
    fetch_spo_events_map,
    load_etf_announcement_events,
    refresh_etf_announcement_events,
)
from src.tdcc_protection import build_15tier_weekly_row, evaluate_tdcc_protection
from src.range_swing import classify_steady_low_price_dna, compute_60d_range_profile

REGISTRY_PATH = ROOT / "data" / "elite_brokers_registry.json"
OUT_DIR = ROOT / "reports" / "elite_radar"
WATCHLIST_PATH = ROOT / "watchlist.txt"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
TW_TZ = datetime.timezone(datetime.timedelta(hours=8))
_STOCK_CODE_RE = re.compile(r"^[1-9]\d{3}$")


def _fnum(val: Any) -> float:
    try:
        return float(str(val or "").replace(",", "").replace("%", "").strip())
    except Exception:
        return 0.0


def _fetch_json(url: str, timeout: int = 20) -> Any:
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def load_watchlist_ids() -> set:
    ids = set()
    if not WATCHLIST_PATH.exists():
        return ids
    for raw in WATCHLIST_PATH.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("["):
            continue
        m = re.match(r"^(\d{4})\b", line)
        if m:
            ids.add(m.group(1))
    return ids


def _roc7_to_iso(roc_s: str) -> str:
    """Convert ROC date string like '1151221' or '115/12/21' to 'YYYY-MM-DD'."""
    s = str(roc_s or "").strip().replace("/", "").replace("-", "")
    if len(s) == 7 and s.isdigit():
        return f"{int(s[:3]) + 1911:04d}-{s[3:5]}-{s[5:7]}"
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return ""


def _fetch_twse_mi_index_closes(anchor_date: str) -> Dict[str, Tuple[float, int]]:
    """Fetch same-day TWSE close prices & volume (lots) from RWD MI_INDEX."""
    ymd = str(anchor_date or "").strip().replace("-", "")
    if len(ymd) != 8 or not ymd.isdigit():
        return {}
    url = f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={ymd}&type=ALLBUT0999&response=json"
    last_exc: Optional[Exception] = None
    for attempt in range(2):
        try:
            payload = _fetch_json(url, timeout=20)
            if not isinstance(payload, dict) or payload.get("stat") != "OK":
                return {}
            target_table = None
            for tbl in payload.get("tables") or []:
                if isinstance(tbl, dict) and "每日收盤行情" in str(tbl.get("title") or ""):
                    target_table = tbl
                    break
            if not target_table:
                return {}
            fields = [str(f).strip() for f in (target_table.get("fields") or [])]
            idx_code = fields.index("證券代號") if "證券代號" in fields else 0
            idx_vol = fields.index("成交股數") if "成交股數" in fields else 2
            idx_close = fields.index("收盤價") if "收盤價" in fields else 8
            out: Dict[str, Tuple[float, int]] = {}
            for row in target_table.get("data") or []:
                if not isinstance(row, list) or len(row) <= max(idx_code, idx_vol, idx_close):
                    continue
                sid = str(row[idx_code]).strip()
                if not _STOCK_CODE_RE.match(sid):
                    continue
                close_s = str(row[idx_close]).strip()
                if not close_s or close_s in ("--", "-", "除權息", "除息", "除權"):
                    continue
                price = _fnum(close_s)
                if price <= 0:
                    continue
                vol_lots = int(_fnum(row[idx_vol]) // 1000)
                out[sid] = (price, vol_lots)
            return out
        except Exception as e:
            last_exc = e
            if attempt == 0:
                time.sleep(1.0)
    print(f"[WARN] TWSE MI_INDEX ({ymd}) 失敗: {last_exc}")
    return {}


def fetch_market_master(anchor_date: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """Fetch TWSE + TPEx regular stock master: name, market, capital_yi, close, vol_lots, CB badge."""
    master: Dict[str, Dict[str, Any]] = {}
    target_d = str(anchor_date or "").strip()
    if len(target_d) == 8 and target_d.isdigit():
        target_d = f"{target_d[:4]}-{target_d[4:6]}-{target_d[6:8]}"
    elif len(target_d) >= 10:
        target_d = target_d[:10]

    # 1. Capital & Name
    try:
        for row in _fetch_json("https://openapi.twse.com.tw/v1/opendata/t187ap03_L"):
            sid = str(row.get("公司代號", "")).strip()
            if not _STOCK_CODE_RE.match(sid):
                continue
            master[sid] = {
                "sid": sid,
                "name": str(row.get("公司簡稱", "")).strip(),
                "mkt": "市",
                "cap_yi": round(_fnum(row.get("實收資本額")) / 1e8, 2),
                "price": 0.0,
                "price_date": "",
                "vol_lots": 0,
                "cbs": [],
            }
    except Exception as e:
        print(f"[WARN] TWSE t187ap03_L 失敗: {e}")

    try:
        for row in _fetch_json("https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"):
            sid = str(row.get("SecuritiesCompanyCode", "")).strip()
            if not _STOCK_CODE_RE.match(sid):
                continue
            master[sid] = {
                "sid": sid,
                "name": str(row.get("CompanyAbbreviation", "")).strip(),
                "mkt": "櫃",
                "cap_yi": round(_fnum(row.get("Paidin.Capital.NTDollars")) / 1e8, 2),
                "price": 0.0,
                "price_date": "",
                "vol_lots": 0,
                "cbs": [],
            }
    except Exception as e:
        print(f"[WARN] TPEx mopsfin_t187ap03_O 失敗: {e}")

    # 2. Latest close price & volume
    openapi_date = ""
    try:
        for row in _fetch_json("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"):
            if not openapi_date and row.get("Date"):
                openapi_date = _roc7_to_iso(str(row.get("Date")))
            sid = str(row.get("Code", "")).strip()
            if sid in master:
                master[sid]["price"] = _fnum(row.get("ClosingPrice"))
                master[sid]["price_date"] = openapi_date
                master[sid]["vol_lots"] = int(_fnum(row.get("TradeVolume")) // 1000)
    except Exception as e:
        print(f"[WARN] TWSE STOCK_DAY_ALL 失敗: {e}")

    if target_d and (not openapi_date or openapi_date < target_d):
        mi_closes = _fetch_twse_mi_index_closes(target_d)
        if mi_closes:
            updated = 0
            for sid, (price, vol_lots) in mi_closes.items():
                if sid in master:
                    master[sid]["price"] = price
                    master[sid]["price_date"] = target_d
                    master[sid]["vol_lots"] = vol_lots
                    updated += 1
            print(
                f"[INFO] TWSE STOCK_DAY_ALL 基準日 ({openapi_date or '無'}) 落後目標日 ({target_d})，"
                f"已改用 MI_INDEX 補齊 {updated} 檔當日收盤價"
            )
        else:
            print(
                f"[WARN] TWSE STOCK_DAY_ALL 基準日 ({openapi_date or '無'}) 落後目標日 ({target_d})，"
                "且 MI_INDEX 無法取得當日收盤價"
            )

    tpex_date = ""
    try:
        for row in _fetch_json("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"):
            if not tpex_date and row.get("Date"):
                tpex_date = _roc7_to_iso(str(row.get("Date")))
            sid = str(row.get("SecuritiesCompanyCode", "")).strip()
            if sid in master:
                master[sid]["price"] = _fnum(row.get("Close"))
                master[sid]["price_date"] = tpex_date
                master[sid]["vol_lots"] = int(_fnum(row.get("TradingShares")) // 1000)
    except Exception as e:
        print(f"[WARN] TPEx daily_close_quotes 失敗: {e}")

    # 3. Active CBs (with retries + local cache fallback + explicit availability status)
    cb_map: Dict[str, List[Dict[str, Any]]] = {}
    cb_meta: Dict[str, Any] = {"available": False, "source": "unavailable", "date": ""}
    try:
        from src.cb_tracker import fetch_active_cb_map_with_status
        cb_map, cb_meta = fetch_active_cb_map_with_status()
    except Exception as e:
        print(f"[WARN] 載入 CB 資料失敗: {e}")

    cb_available = bool(cb_meta.get("available"))
    cb_source = str(cb_meta.get("source") or "unavailable")
    cb_cache_date = str(cb_meta.get("date") or "")
    if cb_source == "cache":
        print(f"[WARN] TPEx CB OpenAPI 連線異常，降級使用本地快取 (基準日: {cb_cache_date})")
    elif not cb_available:
        print("[WARN] TPEx CB OpenAPI 與本地快取皆無法取得，將如實標示為 ⚠️CB資料暫缺")

    for sid, info in master.items():
        info["cb_available"] = cb_available
        info["cb_source"] = cb_source
        info["cb_cache_date"] = cb_cache_date
        raw_cbs = cb_map.get(sid) or []
        info["cbs"] = [
            {
                "bond_code": c.get("bond_code", ""),
                "name": c.get("short_name", ""),
                "out_yi": round(float(c.get("outstanding_yi") or 0.0), 1),
                "rem_pct": float(c.get("remaining_ratio") or 0.0),
                "init_conv": float(c.get("init_conv_price") or 0.0),
                "eff_conv": float(c.get("effective_conv_price") or c.get("init_conv_price") or 0.0),
                "is_locked": bool(c.get("is_locked")),
                "age_days": int(c.get("age_days") if c.get("age_days") is not None else 9999),
            }
            for c in raw_cbs
        ]

    return master


def classify_cb_badge(info: Dict[str, Any]) -> Tuple[str, str]:
    """Return (label, tone) for CB status per twse-chip-forensics v1.3."""
    if info.get("cb_available") is False:
        return "⚠️CB資料暫缺", "unknown"
    cbs = info.get("cbs") or []
    if not cbs:
        return "無CB", "clean"
    unlocked = [cb for cb in cbs if not cb.get("is_locked")]
    if not unlocked:
        return "🔒CB閉鎖期", "neutral"
    price = float(info.get("price") or 0.0)
    has_deep_otm_new = False
    has_itm = False
    has_catalyst = False
    all_cleared = True
    for cb in unlocked:
        rem = cb["rem_pct"]
        init_conv = cb.get("init_conv") or 0.0
        conv = cb.get("eff_conv") or init_conv
        ratio = (price / conv) if (price > 0 and conv > 0) else 0.0
        init_ratio = (price / init_conv) if (price > 0 and init_conv > 0) else 0.0
        if rem >= 25.0:
            all_cleared = False
        if rem >= 95.0 and cb["age_days"] <= 365 and 0 < ratio < 0.70:
            has_deep_otm_new = True
        elif rem >= 30.0 and (ratio >= 1.15 or (rem <= 85.0 and init_ratio >= 1.05)):
            has_itm = True
        elif rem >= 40.0 and 0.80 <= ratio <= 1.08 and not (rem <= 85.0 and ratio >= 1.02):
            has_catalyst = True
    if has_deep_otm_new:
        return "⚠️新發CB深套", "danger"
    if has_itm:
        return "⚠️CB價內留意券償", "warn"
    if has_catalyst:
        return "💎CB作價區", "bull"
    if all_cleared:
        return "✅CB近消化", "info"
    return "📌流通CB", "neutral"


def _fetch_zgb0_page(bhid: str, b_code: str, c_mode: str, start_date: str, end_date: str) -> str:
    path_and_query = (
        f"/z/zg/zgb/zgb0.djhtm"
        f"?a={bhid}&b={b_code}&c={c_mode}&e={start_date}&f={end_date}"
    )
    resp = fetch_moneydj_get(
        path_and_query,
        headers=HEADERS,
        timeout=20,
        validator=lambda r: len(r.content) > 1000,
    )
    if resp is None:
        raise RuntimeError("zgb0 fetch failed across all MoneyDJ mirrors")
    return resp.content.decode("big5", errors="ignore")


def fetch_zgb0(
    bhid: str,
    b_code: str,
    start_date: str,
    end_date: str,
    master: Dict[str, Dict[str, Any]],
    raise_on_error: bool = False,
) -> List[Dict[str, Any]]:
    """
    Reverse-query MoneyDJ multi-mirror `zgb0.djhtm` (amount mode `c=B`, raw units = thousands NTD).
    Filters strictly to regular 4-digit TWSE/TPEx stocks in `master` (excludes ETFs/warrants).
    """
    rows: List[Dict[str, Any]] = []
    try:
        page = _fetch_zgb0_page(bhid, b_code, "B", start_date, end_date)
        soup = BeautifulSoup(page, "html.parser")
        seen = set()
        for tr in soup.find_all("tr"):
            tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
            if len(tds) != 4:
                continue
            tr_html = str(tr)
            m = re.search(r"GenLink2stk\('AS(\d{4})'", tr_html)
            if not m:
                continue
            sid = m.group(1)
            if sid not in master or sid in seen:
                continue
            buy_k = _fnum(tds[1])
            sell_k = _fnum(tds[2])
            net_k = _fnum(tds[3])
            if buy_k <= 0 and sell_k <= 0:
                continue
            seen.add(sid)
            tot_k = buy_k + sell_k
            buy_purity = (buy_k / tot_k * 100.0) if tot_k > 0 else 0.0
            sell_purity = (sell_k / tot_k * 100.0) if tot_k > 0 else 0.0
            rows.append({
                "sid": sid,
                "buy_wan": round(buy_k / 10.0, 1),
                "sell_wan": round(sell_k / 10.0, 1),
                "net_wan": round(net_k / 10.0, 1),
                "buy_purity": round(buy_purity, 1),
                "sell_purity": round(sell_purity, 1),
            })
    except Exception as exc:
        print(f"[WARN] zgb0 c=B ({bhid}/{b_code} {start_date}..{end_date}) 失敗: {exc}")
        if raise_on_error:
            raise
    return rows


def fetch_zgb0_lots(bhid: str, b_code: str, start_date: str, end_date: str, master: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, float]]:
    """
    Reverse-query MoneyDJ multi-mirror `zgb0.djhtm` (volume mode `c=E`, raw units = lots / 張).
    Returns `{sid: {"buy_lots": float, "sell_lots": float, "net_lots": float}}`.
    """
    out: Dict[str, Dict[str, float]] = {}
    try:
        page = _fetch_zgb0_page(bhid, b_code, "E", start_date, end_date)
        soup = BeautifulSoup(page, "html.parser")
        for tr in soup.find_all("tr"):
            tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
            if len(tds) != 4:
                continue
            m = re.search(r"GenLink2stk\('AS(\d{4})'", str(tr))
            if not m:
                continue
            sid = m.group(1)
            if sid not in master or sid in out:
                continue
            buy_lots = _fnum(tds[1])
            sell_lots = _fnum(tds[2])
            net_lots = _fnum(tds[3])
            if buy_lots <= 0 and sell_lots <= 0:
                continue
            out[sid] = {
                "buy_lots": buy_lots,
                "sell_lots": sell_lots,
                "net_lots": net_lots,
            }
    except Exception as exc:
        print(f"[WARN] zgb0 c=E ({bhid}/{b_code} {start_date}..{end_date}) 失敗: {exc}")
    return out


def _is_sane_cost(cost: Optional[float], ref_price: float) -> bool:
    if cost is None or cost <= 0:
        return False
    if ref_price > 0 and (cost < ref_price * 0.4 or cost > ref_price * 2.2):
        return False
    return True


def _fetch_twse_stock_day_series(
    stock_no: str,
    anchor_date: str,
    months_back: int = 3,
) -> List[Tuple[str, float]]:
    """Fetch daily closing prices from TWSE RWD STOCK_DAY across recent months up to anchor_date."""
    try:
        ad = datetime.date.fromisoformat(str(anchor_date)[:10])
    except Exception:
        return []
    by_date: Dict[str, float] = {}
    y, m = ad.year, ad.month
    for i in range(max(1, int(months_back))):
        ym_str = f"{y:04d}{m:02d}01"
        url = f"https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY?date={ym_str}&stockNo={stock_no}&response=json"
        try:
            payload = _fetch_json(url, timeout=20)
            if isinstance(payload, dict) and payload.get("stat") == "OK":
                fields = [str(f).strip() for f in (payload.get("fields") or [])]
                idx_dt = fields.index("日期") if "日期" in fields else 0
                idx_cl = fields.index("收盤價") if "收盤價" in fields else 6
                for row in payload.get("data") or []:
                    if not isinstance(row, list) or len(row) <= max(idx_dt, idx_cl):
                        continue
                    iso_d = _roc7_to_iso(str(row[idx_dt]))
                    if not iso_d or iso_d > ad.isoformat():
                        continue
                    cl = _fnum(row[idx_cl])
                    if cl > 0:
                        by_date[iso_d] = cl
        except Exception as exc:
            print(f"[WARN] TWSE STOCK_DAY ({stock_no}/{ym_str}) 失敗: {exc}")
        if i >= 1 and len(by_date) >= 25:
            break
        m -= 1
        if m == 0:
            y -= 1
            m = 12
    return sorted(by_date.items(), key=lambda x: x[0])


def fetch_market_regime_0050(anchor_date: str) -> Dict[str, Any]:
    """Fetch 0050 close vs 20MA regime filter up to anchor_date (TWSE STOCK_DAY primary, yfinance fallback)."""
    out: Dict[str, Any] = {
        "available": False,
        "close": None,
        "ma20": None,
        "bias20": None,
        "is_bull": None,
    }
    # Primary: official TWSE STOCK_DAY (same-day authoritative, avoids yfinance lag)
    twse_series = _fetch_twse_stock_day_series("0050", anchor_date, months_back=3)
    if len(twse_series) >= 20:
        closes = [p for _, p in twse_series]
        close_v = round(float(closes[-1]), 2)
        ma20_v = round(sum(closes[-20:]) / 20.0, 2)
        bias_v = round((close_v / ma20_v - 1.0) * 100.0, 2) if ma20_v > 0 else 0.0
        return {
            "available": True,
            "date": twse_series[-1][0],
            "source": "twse_stock_day",
            "close": close_v,
            "ma20": ma20_v,
            "bias20": bias_v,
            "is_bull": bool(close_v >= ma20_v),
            "_trade_dates": [d for d, _ in twse_series],
        }

    try:
        import pandas as pd
        import yfinance as yf

        df = yf.download("0050.TW", period="3mo", progress=False, auto_adjust=False, threads=False)
        if df is None or df.empty:
            return out
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        if "Close" not in df.columns:
            return out
        cs = df["Close"].dropna().astype(float)
        cs = cs[cs.index.strftime("%Y-%m-%d") <= anchor_date]
        if len(cs) < 20:
            return out
        close_v = round(float(cs.iloc[-1]), 2)
        ma20_v = round(float(cs.rolling(20).mean().iloc[-1]), 2)
        bias_v = round((close_v / ma20_v - 1.0) * 100.0, 2) if ma20_v > 0 else 0.0
        out = {
            "available": True,
            "date": cs.index[-1].strftime("%Y-%m-%d"),
            "source": "yfinance",
            "close": close_v,
            "ma20": ma20_v,
            "bias20": bias_v,
            "is_bull": bool(close_v >= ma20_v),
            "_trade_dates": [d.strftime("%Y-%m-%d") for d in cs.index],
        }
    except Exception as exc:
        print(f"[WARN] 0050 大盤濾網抓取失敗：{exc}")
    return out


def resolve_trading_window_start(
    anchor_date: str,
    trading_days: int = 10,
    market_dates: Optional[List[str]] = None,
    db_path: Optional[Path] = None,
) -> str:
    """
    Resolve exact N-trading-day window start date ending at `anchor_date`.
    Priority: 1) market_dates (0050 calendar) -> 2) chips.db ledger dates -> 3) Mon-Fri weekdays.
    """
    target_n = max(1, int(trading_days))
    if market_dates:
        cal = sorted({str(d).strip() for d in market_dates if d and str(d).strip() <= anchor_date} | {anchor_date})
        if len(cal) >= target_n:
            return cal[-target_n]
    if db_path and Path(db_path).exists():
        try:
            import sqlite3 as _sqlite3
            conn = _sqlite3.connect(str(db_path))
            rows = conn.execute(
                "SELECT DISTINCT trade_date FROM broker_daily_ledger WHERE trade_date <= ? ORDER BY trade_date DESC LIMIT ?",
                (anchor_date, target_n),
            ).fetchall()
            conn.close()
            cal = sorted({str(r[0]).strip() for r in rows if r and r[0]} | {anchor_date})
            if len(cal) >= target_n:
                return cal[-target_n]
        except Exception:
            pass
    cur = datetime.date.fromisoformat(anchor_date)
    seen = 1 if cur.weekday() < 5 else 0
    while seen < target_n:
        cur -= datetime.timedelta(days=1)
        if cur.weekday() < 5:
            seen += 1
    return cur.isoformat()


def fetch_fallback_vwap_map(
    items: List[Dict[str, Any]],
    anchor_date: str,
    is_1d: bool = False,
) -> Dict[str, float]:
    """Fetch 10D VWAP or 1D typical price via yfinance for stocks missing exact zgb0 c=E lots."""
    if not items:
        return {}
    try:
        import pandas as pd
        import yfinance as yf
    except Exception:
        return {}

    vwap_map: Dict[str, float] = {}
    seen = set()
    for it in items:
        sid = str(it.get("sid", "")).strip()
        if not sid or sid in seen:
            continue
        seen.add(sid)
        mkt = str(it.get("mkt", ""))
        tickers = [f"{sid}.TWO", f"{sid}.TW"] if mkt == "櫃" else [f"{sid}.TW", f"{sid}.TWO"]
        df = None
        for tk in tickers:
            try:
                tmp = yf.download(tk, period="1mo", progress=False, auto_adjust=False, threads=False)
                if tmp is not None and not tmp.empty:
                    if isinstance(tmp.columns, pd.MultiIndex):
                        tmp.columns = tmp.columns.get_level_values(0)
                    if "Close" in tmp.columns:
                        tmp = tmp.dropna(subset=["Close"])
                        if not tmp.empty:
                            df = tmp
                            break
            except Exception:
                continue
        if df is None or df.empty:
            continue
        df = df[df.index.strftime("%Y-%m-%d") <= anchor_date]
        if df.empty:
            continue
        if is_1d:
            last = df.iloc[-1]
            c = float(last["Close"])
            h = float(last["High"]) if "High" in df.columns else c
            l = float(last["Low"]) if "Low" in df.columns else c
            tp = (h + l + c) / 3.0 if (h > 0 and l > 0) else c
            vwap_map[sid] = round(tp, 1)
        else:
            tail = df.tail(10)
            closes = tail["Close"].astype(float)
            vols = tail["Volume"].astype(float) if "Volume" in tail.columns else None
            if vols is not None and float(vols.sum()) > 0:
                vwap = float((closes * vols).sum() / vols.sum())
            else:
                vwap = float(closes.mean())
            if vwap > 0:
                vwap_map[sid] = round(vwap, 1)
    return vwap_map


def enrich_tdcc_and_charts(
    displayed_items: List[Dict[str, Any]],
    anchor_date: str,
    db_path: Optional[Path] = None,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """
    Sync/read 6-month TDCC weekly dispersion history from `chips.db` + weekly closes via yfinance.
    Returns `(tdcc_summary_map, tdcc_chart_payload)`. Gracefully degrades on network errors.
    """
    summary_map: Dict[str, Dict[str, Any]] = {}
    chart_payload: Dict[str, Dict[str, Any]] = {}
    if not displayed_items:
        return summary_map, chart_payload

    unique_meta: Dict[str, Dict[str, Any]] = {}
    for x in displayed_items:
        sid = str(x.get("sid") or "").strip()
        if sid and sid not in unique_meta:
            unique_meta[sid] = x
    target_sids = sorted(unique_meta.keys())
    if not target_sids:
        return summary_map, chart_payload

    try:
        from src.db import ChipDatabase
        from src.screener import sync_tdcc_history
    except Exception as exc:
        print(f"[WARN] 無法載入 TDCC 模組：{exc}")
        return summary_map, chart_payload

    db_file = db_path or (ROOT / "data" / "chips.db")
    db = ChipDatabase(str(db_file))
    try:
        wk = sync_tdcc_history(db, target_sids, min_weeks=10)
        if wk:
            print(f"[INFO] TDCC 集保大戶／散戶資料同步完成（最新週：{wk}｜標的：{len(target_sids)} 檔）")
    except Exception as exc:
        print(f"[WARN] TDCC 同步部分失敗，改用本地快取：{exc}")

    # Align weekly closes via yfinance (8mo covers 26 weeks)
    price_series_map: Dict[str, Any] = {}
    try:
        import pandas as pd
        import yfinance as yf

        for sid in target_sids:
            mkt = str(unique_meta[sid].get("mkt") or "")
            tickers = [f"{sid}.TWO", f"{sid}.TW"] if mkt == "櫃" else [f"{sid}.TW", f"{sid}.TWO"]
            for tk in tickers:
                try:
                    tmp = yf.download(tk, period="8mo", progress=False, auto_adjust=False, threads=False)
                    if tmp is not None and not tmp.empty:
                        if isinstance(tmp.columns, pd.MultiIndex):
                            tmp.columns = tmp.columns.get_level_values(0)
                        if "Close" in tmp.columns:
                            cs = tmp["Close"].dropna().astype(float)
                            cs = cs[cs.index.strftime("%Y-%m-%d") <= anchor_date]
                            if not cs.empty:
                                price_series_map[sid] = cs
                                break
                except Exception:
                    continue
    except Exception as exc:
        print(f"[WARN] TDCC 週收盤價對齊失敗：{exc}")

    ok_cnt = 0
    for sid in target_sids:
        hist = db.get_tdcc_weekly_history(sid, limit=26)
        meta = unique_meta[sid]
        cs = price_series_map.get(sid)
        ref_price: Optional[float] = None
        if cs is not None and not cs.dropna().empty:
            ref_price = round(float(cs.dropna().tail(130).median()), 2)
        elif float(meta.get("price") or 0.0) > 0:
            ref_price = float(meta["price"])
        diag = evaluate_tdcc_protection(hist, ref_price=ref_price)
        if cs is not None and len(cs) >= 20:
            ma20_val = round(float(cs.rolling(20).mean().iloc[-1]), 2)
            diag["ma20"] = ma20_val
            diag["above_ma20"] = bool(float(cs.iloc[-1]) >= ma20_val)
        else:
            diag["ma20"] = None
            diag["above_ma20"] = None
        summary_map[sid] = diag
        if not diag["available"]:
            continue
        ok_cnt += 1
        dates: List[str] = []
        over200: List[float] = []
        under10: List[float] = []
        over200_cnt: List[int] = []
        under10_cnt: List[int] = []
        prices: List[Optional[float]] = []
        tiers_rows: List[Dict[str, Any]] = []

        for h in hist:
            wd = str(h.get("week_date") or "")
            dates.append(wd)
            over200.append(round(float(h.get("over_200_ratio") or 0.0), 2))
            under10.append(round(float(h.get("under_10_ratio") or 0.0), 2))
            over200_cnt.append(int(h.get("over_200_count") or 0))
            under10_cnt.append(int(h.get("under_10_count") or 0))
            wp: Optional[float] = None
            if cs is not None and len(cs) > 0 and wd:
                try:
                    import pandas as pd
                    pos = cs.index.searchsorted(pd.to_datetime(wd), side="right") - 1
                    if 0 <= pos < len(cs):
                        wp = round(float(cs.iloc[pos]), 2)
                except Exception:
                    wp = None
            prices.append(wp)
            tiers_rows.append(build_15tier_weekly_row(h, wp))

        meta = unique_meta[sid]
        chart_payload[sid] = {
            "sid": sid,
            "name": str(meta.get("name") or sid),
            "mkt": str(meta.get("mkt") or ""),
            "cap_yi": float(meta.get("cap_yi") or 0.0),
            "price": float(meta.get("price") or 0.0),
            "avg_cost": meta.get("avg_cost"),
            "week_date": diag["tdcc_week"],
            "major_threshold": diag["major_threshold"],
            "retail_threshold": diag["retail_threshold"],
            "price_band_label": diag["price_band_label"],
            "ref_price": diag["ref_price"],
            "o200": diag["o200_ratio"],
            "o200_1w": diag["o200_1w"],
            "o200_4w": diag["o200_4w"],
            "o200_pos": diag["o200_pos"],
            "o200_cnt": diag["o200_cnt"],
            "o200_cnt_1w": diag["o200_cnt_1w"],
            "u10": diag["u10_ratio"],
            "u10_1w": diag["u10_1w"],
            "u10_4w": diag["u10_4w"],
            "u10_cnt": diag["u10_cnt"],
            "u10_cnt_1w": diag["u10_cnt_1w"],
            "u10_cnt_pos": diag["u10_cnt_pos"],
            "u10_cnt_4w_pct": diag["u10_cnt_4w_pct"],
            "tdcc_label": diag["tdcc_label"],
            "tdcc_tone": diag["tdcc_tone"],
            "banner_cls": diag["banner_cls"],
            "banner_icon": diag["banner_icon"],
            "banner_title": diag["banner_title"],
            "banner_desc": diag["banner_desc"],
            "dates": dates,
            "over200": over200,
            "under10": under10,
            "prices": prices,
            "over200_cnt": over200_cnt,
            "under10_cnt": under10_cnt,
            "tiers": tiers_rows,
            "tier_deltas_4w": diag.get("tier_deltas_4w", []),
        }

    print(f"[INFO] TDCC 保護診斷完成：{ok_cnt}/{len(target_sids)} 檔具備完整趨勢圖")
    return summary_map, chart_payload


def apply_tdcc_to_items(
    items: List[Dict[str, Any]],
    tdcc_summary_map: Dict[str, Dict[str, Any]],
    is_buy: bool,
    resort: bool = False,
) -> None:
    """Attach TDCC protection fields, adjust buy priority score, and refresh action advice."""
    for x in items:
        d = tdcc_summary_map.get(x["sid"])
        if d:
            if d.get("ma20") is not None:
                x["ma20"] = d["ma20"]
            if d.get("above_ma20") is not None:
                x["above_ma20"] = d["above_ma20"]
        if d and d.get("available"):
            x["tdcc_label"] = d["tdcc_label"]
            x["tdcc_tone"] = d["tdcc_tone"]
            x["tdcc_week"] = d["tdcc_week"]
            x["major_threshold"] = d.get("major_threshold", 200)
            x["retail_threshold"] = d.get("retail_threshold", 200)
            x["price_band_label"] = d.get("price_band_label", "")
            x["o200_ratio"] = d["o200_ratio"]
            x["o200_4w"] = d["o200_4w"]
            x["o200_12w"] = d["o200_12w"]
            x["o200_26w"] = d["o200_26w"]
            x["o200_pos"] = d["o200_pos"]
            x["u10_ratio"] = d["u10_ratio"]
            x["u10_4w"] = d["u10_4w"]
            x["u10_cnt_pos"] = d["u10_cnt_pos"]
            x["u10_cnt_4w_pct"] = d["u10_cnt_4w_pct"]
            x["u10_cnt_12w_pct"] = d["u10_cnt_12w_pct"]
            x["u10_cnt_26w_pct"] = d["u10_cnt_26w_pct"]
            if is_buy:
                delta = 28.0 if d["tdcc_tone"] == "solid" else (12.0 if d["tdcc_tone"] == "turning" else (-25.0 if d["tdcc_tone"] == "retail" else 0.0))
                x["score"] = round(float(x.get("score") or 0.0) + delta, 1)
        else:
            x.setdefault("tdcc_label", "—")
            x.setdefault("tdcc_tone", "unknown")
        label, tone, reason = derive_action_advice(x, is_buy=is_buy)
        x["action_label"] = label
        x["action_tone"] = tone
        x["action_reason"] = reason
    if resort:
        items.sort(key=lambda x: (0 if x.get("tdcc_tone") != "unknown" else 1, -x["score"], -abs(x["net_wan"])))


def derive_action_advice(item: Dict[str, Any], is_buy: bool) -> Tuple[str, str, str]:
    """Return `(action_label, action_tone, action_reason)` for a radar item."""
    cb_tone = str(item.get("cb_tone") or "neutral")
    tdcc_tone = str(item.get("tdcc_tone") or "unknown")
    broker_count = int(item.get("broker_count") or 0)
    purity = float(item.get("purity") or 0.0)
    net_wan = float(item.get("net_wan") or 0.0)
    cost_gap = item.get("cost_gap_pct")

    if is_buy:
        sell_conflict = float(item.get("sell_conflict_wan") or 0.0)
        if cb_tone == "danger":
            return "⛔ 避開（深套CB）", "avoid", "新發CB深套壓頂，勿追高"
        if sell_conflict <= -5000:
            return "⚖️ 多空對作觀望", "neutral", f"神算對作(另邊賣{_fmt_amt(sell_conflict)})，靜待方向"
        if cb_tone == "warn":
            return "🟡 觀望（留意券償）", "watch", "CB價內先查融券償還，未爆量再看"
        if (broker_count >= 2 or (purity >= 75.0 and net_wan >= 5000)) and purity >= 55.0:
            if tdcc_tone == "retail":
                return "🟡 觀望（散戶浮額重）", "watch", "分點雖買但散戶浮額重，慎防套牢"
            if cost_gap is not None and cost_gap > 4.0:
                reason = (
                    f"🏆 鐵板籌碼保護，但高於成本{cost_gap:+.1f}%等拉回"
                    if tdcc_tone == "solid"
                    else f"高於主力成本{cost_gap:+.1f}%，等回測再買"
                )
                return "🟠 拉回低接", "buy_dip", reason
            if tdcc_tone == "solid":
                return "🔴 建議買入", "strong_buy", "🏆 鐵板籌碼保護＋近主力成本，優先首選"
            if tdcc_tone == "turning":
                return "🔴 建議買入", "strong_buy", "🔄 籌碼轉折吸籌＋近主力成本，可分批布局"
            reason = "貼近／低於主力成本，可分批布局" if (cost_gap is not None and cost_gap <= 0.5) else "高純度共振＋尚未遠離成本"
            return "🔴 建議買入", "strong_buy", reason
        return "🟡 偏多追蹤", "track", "共振／純度尚可，觀察續買力道"
    else:
        buy_conflict = float(item.get("buy_conflict_wan") or 0.0)
        if buy_conflict >= 5000:
            return "⚖️ 高檔換手觀望", "neutral", f"神算對作(另邊買{_fmt_amt(buy_conflict)})，嚴設移動停利"
        if broker_count >= 3 or (purity >= 75.0 and abs(net_wan) >= 1500) or (broker_count >= 2 and purity >= 60.0):
            above_ma20 = item.get("above_ma20")
            ma20 = item.get("ma20")
            if above_ma20 is True and cb_tone != "warn":
                ma20_txt = f"({ma20:.1f})" if ma20 is not None else ""
                return "🟢 高檔調節（守20MA）", "sell_warn", f"神手賣超但仍站月線{ma20_txt}，防換手洗盤、破月線再出"
            if above_ma20 is False:
                ma20_txt = f"({ma20:.1f})" if ma20 is not None else ""
                if cost_gap is not None and cost_gap >= 0:
                    return "🟢 建議賣出／減碼", "strong_sell", f"已破月線{ma20_txt}＋高於賣均{cost_gap:+.1f}%，宜果斷減碼"
                return "🟢 建議賣出／減碼", "strong_sell", f"已破月線{ma20_txt}＋神手高純度同步倒貨，勿接刀"
            if cost_gap is not None and cost_gap >= 0:
                return "🟢 建議賣出／減碼", "strong_sell", f"現價仍高於賣均{cost_gap:+.1f}%，宜逢高出"
            return "🟢 建議賣出／減碼", "strong_sell", "神手高純度同步倒貨，勿接刀"
        return "🟢 逢高調節警戒", "sell_warn", "出現神手賣壓，持股守均線、空手觀望"


def apply_cost_and_advice(
    items: List[Dict[str, Any]],
    is_buy: bool,
    fallback_vwap: Optional[Dict[str, float]] = None,
    fallback_label: str = "區間估",
) -> None:
    """Fill missing avg_cost from fallback VWAP and populate action advice fields in-place."""
    fb = fallback_vwap or {}
    for x in items:
        if x.get("avg_cost") is None and x["sid"] in fb:
            x["avg_cost"] = fb[x["sid"]]
            x["cost_source"] = fallback_label
            if x.get("price", 0) > 0 and x["avg_cost"] > 0:
                x["cost_gap_pct"] = round((x["price"] / x["avg_cost"] - 1.0) * 100.0, 1)
        label, tone, reason = derive_action_advice(x, is_buy=is_buy)
        x["action_label"] = label
        x["action_tone"] = tone
        x["action_reason"] = reason


def aggregate_signals(
    broker_rows_map: Dict[str, List[Dict[str, Any]]],
    master: Dict[str, Dict[str, Any]],
    watchlist_ids: set,
    today_1d_map: Optional[Dict[str, float]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Return (smallcap_buys, largecap_buys, sell_warnings) with exact broker VWAP cost & conflict flags."""
    buy_agg: Dict[str, Dict[str, Any]] = {}
    sell_agg: Dict[str, Dict[str, Any]] = {}

    for bname, rows in broker_rows_map.items():
        for r in rows:
            sid = r["sid"]
            net_wan = r["net_wan"]
            ref_price = float(master.get(sid, {}).get("price") or 0.0)
            if net_wan >= 500:  # >= 500萬 net buy
                ent = buy_agg.setdefault(
                    sid,
                    {"sid": sid, "net_wan": 0.0, "buy_wan": 0.0, "sell_wan": 0.0, "cost_num_k": 0.0, "cost_den_lots": 0.0, "brokers": []},
                )
                ent["net_wan"] += net_wan
                ent["buy_wan"] += r["buy_wan"]
                ent["sell_wan"] += r["sell_wan"]
                b_lots = float(r.get("buy_lots") or 0.0)
                b_cost = r.get("buy_cost")
                if b_lots > 0 and _is_sane_cost(b_cost, ref_price):
                    ent["cost_num_k"] += r["buy_wan"] * 10.0
                    ent["cost_den_lots"] += b_lots
                    clean_cost = b_cost
                else:
                    clean_cost = None
                ent["brokers"].append({"name": bname, "net_wan": net_wan, "purity": r["buy_purity"], "cost": clean_cost})
            elif net_wan <= -500:  # >= 500萬 net sell
                ent = sell_agg.setdefault(
                    sid,
                    {"sid": sid, "net_wan": 0.0, "buy_wan": 0.0, "sell_wan": 0.0, "cost_num_k": 0.0, "cost_den_lots": 0.0, "brokers": []},
                )
                ent["net_wan"] += net_wan
                ent["buy_wan"] += r["buy_wan"]
                ent["sell_wan"] += r["sell_wan"]
                s_lots = float(r.get("sell_lots") or 0.0)
                s_cost = r.get("sell_cost")
                if s_lots > 0 and _is_sane_cost(s_cost, ref_price):
                    ent["cost_num_k"] += r["sell_wan"] * 10.0
                    ent["cost_den_lots"] += s_lots
                    clean_cost = s_cost
                else:
                    clean_cost = None
                ent["brokers"].append({"name": bname, "net_wan": net_wan, "purity": r["sell_purity"], "cost": clean_cost})

    def _enrich(agg: Dict[str, Dict[str, Any]], opp_agg: Dict[str, Dict[str, Any]], is_buy: bool) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for sid, ent in agg.items():
            info = master[sid]
            tot = ent["buy_wan"] + ent["sell_wan"]
            purity = ((ent["buy_wan"] / tot) if is_buy else (ent["sell_wan"] / tot)) * 100.0 if tot > 0 else 0.0
            cb_label, cb_tone = classify_cb_badge(info)
            b_cnt = len(ent["brokers"])
            net_abs = abs(ent["net_wan"])
            cap = info["cap_yi"]
            price = float(info["price"] or 0.0)
            d1_net = (today_1d_map or {}).get(sid, 0.0)
            if net_abs < 1000:  # < 1,000萬
                continue
            avg_cost = round(ent["cost_num_k"] / ent["cost_den_lots"], 1) if ent["cost_den_lots"] > 0 else None
            cost_source = "實測" if avg_cost is not None else None
            cost_gap_pct = round((price / avg_cost - 1.0) * 100.0, 1) if (avg_cost and price > 0) else None
            opp_net = float(opp_agg[sid]["net_wan"]) if sid in opp_agg else 0.0

            score = b_cnt * 28.0 + min(purity, 100.0) * 0.45 + min(net_abs / 1000.0, 20.0) * 1.6
            if cap <= 35.0:
                score += 18.0
            if is_buy and d1_net >= 500:
                score += 10.0
            if is_buy and cb_tone == "danger":
                score -= 28.0
            ent["brokers"].sort(key=lambda x: -abs(x["net_wan"]))
            item: Dict[str, Any] = {
                "sid": sid,
                "name": info["name"],
                "mkt": info["mkt"],
                "cap_yi": cap,
                "price": price,
                "vol_lots": info["vol_lots"],
                "cb_label": cb_label,
                "cb_tone": cb_tone,
                "in_watchlist": sid in watchlist_ids,
                "broker_count": b_cnt,
                "brokers": ent["brokers"],
                "net_wan": round(ent["net_wan"], 1),
                "net_yi": round(ent["net_wan"] / 10000.0, 2),
                "purity": round(purity, 1),
                "d1_net_wan": round(d1_net, 1),
                "avg_cost": avg_cost,
                "cost_source": cost_source,
                "cost_gap_pct": cost_gap_pct,
                "sell_conflict_wan": round(opp_net, 1) if is_buy else 0.0,
                "buy_conflict_wan": round(opp_net, 1) if not is_buy else 0.0,
                "score": round(score, 1),
            }
            label, tone, reason = derive_action_advice(item, is_buy=is_buy)
            item["action_label"] = label
            item["action_tone"] = tone
            item["action_reason"] = reason
            out.append(item)
        out.sort(key=lambda x: (-x["score"], -abs(x["net_wan"])))
        return out

    all_buys = _enrich(buy_agg, sell_agg, is_buy=True)
    smallcap_buys = [x for x in all_buys if 0 < x["cap_yi"] <= 35.0]
    largecap_buys = [x for x in all_buys if x["cap_yi"] > 35.0]
    sells = _enrich(sell_agg, buy_agg, is_buy=False)
    sells.sort(key=lambda x: (0 if x["in_watchlist"] else 1, -x["broker_count"], x["net_wan"]))
    return smallcap_buys, largecap_buys, sells


def _fmt_amt(net_wan: float) -> str:
    if abs(net_wan) >= 10000:
        return f"{net_wan/10000.0:+.2f}億"
    return f"{net_wan:+.0f}萬"


def _cb_pill(label: str, tone: str) -> str:
    colors = {
        "clean": ("#ecfdf5", "#047857"),
        "info": ("#eff6ff", "#1d4ed8"),
        "bull": ("#fef3c7", "#92400e"),
        "warn": ("#fff7ed", "#c2410c"),
        "danger": ("#fef2f2", "#b91c1c"),
        "unknown": ("#fef3c7", "#92400e"),
        "neutral": ("#f3f4f6", "#4b5563"),
    }
    bg, fg = colors.get(tone, ("#f3f4f6", "#4b5563"))
    return f'<span class="pill" style="background:{bg};color:{fg};">{html.escape(label)}</span>'


def _action_pill(label: str, tone: str, reason: str = "") -> str:
    styles = {
        "strong_buy": ("#fef2f2", "#b91c1c", "#fecaca"),
        "buy_dip": ("#fff7ed", "#c2410c", "#fed7aa"),
        "watch": ("#fffbeb", "#b45309", "#fde68a"),
        "avoid": ("#f1f5f9", "#991b1b", "#cbd5e1"),
        "neutral": ("#f1f5f9", "#475569", "#cbd5e1"),
        "strong_sell": ("#ecfdf5", "#047857", "#a7f3d0"),
        "sell_warn": ("#f0fdf4", "#15803d", "#bbf7d0"),
    }
    bg, fg, bd = styles.get(tone, ("#f3f4f6", "#374151", "#e5e7eb"))
    reason_html = f'<div class="subreason">{html.escape(reason)}</div>' if reason else ""
    return f'<span class="pill pill-act" style="background:{bg};color:{fg};border:1px solid {bd};">{html.escape(label)}</span>{reason_html}'


def _render_cost_cell(x: Dict[str, Any], is_buy: bool) -> str:
    avg_cost = x.get("avg_cost")
    if not avg_cost:
        return '<td class="num">—</td>'
    gap = x.get("cost_gap_pct")
    src = str(x.get("cost_source") or "實測")
    src_cls = "src-real" if src == "實測" else "src-est"
    gap_html = ""
    if gap is not None:
        if is_buy:
            gap_color = "#d93025" if gap <= 1.0 else ("#c2410c" if gap > 4.0 else "#475569")
            gap_txt = f"現價 {gap:+.1f}%"
        else:
            gap_color = "#059669" if gap >= 0 else "#6b7280"
            gap_txt = f"較賣均 {gap:+.1f}%"
        gap_html = f'<span style="color:{gap_color};font-weight:700;">{gap_txt}</span> '
    return (
        f'<td class="num"><strong>{avg_cost:,.1f}</strong>'
        f'<div class="subnum">{gap_html}<span class="srctag {src_cls}">{html.escape(src)}</span></div></td>'
    )


def _render_cap_cell(cap_yi: float) -> str:
    if cap_yi <= 0:
        return '<td class="num">—</td>'
    if cap_yi <= 15.0:
        tag = '<span class="captag cap-sm">輕量</span>'
    elif cap_yi <= 35.0:
        tag = '<span class="captag cap-md">中小</span>'
    else:
        tag = '<span class="captag cap-lg">大型</span>'
    return f'<td class="num"><strong>{cap_yi:.1f}億</strong><div class="subnum">{tag}</div></td>'


def _render_tdcc_cell(x: Dict[str, Any], has_chart: bool) -> str:
    tone = str(x.get("tdcc_tone") or "unknown")
    label = str(x.get("tdcc_label") or "—")
    styles = {
        "solid": ("#fef2f2", "#b91c1c", "#fecaca"),
        "turning": ("#eff6ff", "#1d4ed8", "#bfdbfe"),
        "retail": ("#fffbeb", "#b45309", "#fde68a"),
        "neutral": ("#f8fafc", "#475569", "#e2e8f0"),
        "unknown": ("#f8fafc", "#94a3b8", "#e2e8f0"),
    }
    bg, fg, bd = styles.get(tone, styles["unknown"])
    badge = f'<span class="pill" style="background:{bg};color:{fg};border:1px solid {bd};">{html.escape(label)}</span>'
    if x.get("o200_ratio") is not None and x.get("o200_pos") is not None:
        o_pos = float(x.get("o200_pos") or 0.0)
        u_pos = float(x.get("u10_cnt_pos") or 0.0)
        u4_pct = float(x.get("u10_cnt_4w_pct") or 0.0)
        o_cls = "tdcc-up" if o_pos >= 75.0 else ""
        u_cls = "tdcc-dn" if u4_pct < 0 else ("tdcc-up" if u4_pct > 0 else "")
        big_k = int(x.get("major_threshold") or 200)
        small_k = int(x.get("retail_threshold") or 200)
        detail = (
            f'<div class="subnum">大戶(&gt;{big_k}) {x["o200_ratio"]:.1f}%'
            f'(<span class="{o_cls}">位階{o_pos:.0f}%</span>)<br/>'
            f'散戶(&lt;{small_k}) 位階{u_pos:.0f}%'
            f'(<span class="{u_cls}">{u4_pct:+.1f}%</span>)</div>'
        )
    else:
        detail = '<div class="subnum">資料補齊中</div>'
    sid_esc = html.escape(str(x["sid"]))
    margin_html = ""
    m_compact = str(x.get("margin_compact") or "").strip()
    if m_compact:
        m_tone = str(x.get("margin_tone") or "neutral")
        m_col = "#b91c1c" if m_tone == "bull" else ("#c2410c" if m_tone == "warn" else "#475569")
        m_tags = " ".join(html.escape(str(t)) for t in (x.get("margin_tags") or []))
        m_prefix = f"<strong>{m_tags}</strong> " if m_tags else ""
        margin_html = f'<div class="subnum" style="color:{m_col};margin-top:2px;">{m_prefix}{html.escape(m_compact)}</div>'
    etf_warn_html = ""
    ed_tag = str(x.get("etf_dist_tag") or "").strip()
    if ed_tag:
        ed_col = "#b91c1c" if x.get("etf_distorted") else "#475569"
        etf_warn_html = f'<div class="subnum" style="color:{ed_col};font-weight:700;margin-top:2px;">{html.escape(ed_tag)}</div>'
    btn = (
        f'<button type="button" class="chart-btn" onclick="openTdccModal(\'{sid_esc}\')">📊 看趨勢圖</button>'
        if has_chart
        else ""
    )
    return f'<td class="tdcccol">{badge}{detail}{margin_html}{etf_warn_html}{btn}</td>'


def _histock_link(sid: str, name: str, show_arrow: bool = False) -> str:
    """Render safe external link to HiStock stock homepage (e.g. https://histock.tw/stock/3005)."""
    sid_e = html.escape(str(sid))
    name_e = html.escape(str(name))
    arrow = " ↗" if show_arrow else ""
    return (
        f'<a class="stk-link" href="https://histock.tw/stock/{sid_e}" '
        f'target="_blank" rel="noopener noreferrer">{sid_e} {name_e}{arrow}</a>'
    )


def _fmt_price(val: float) -> str:
    """Format stock price preserving 0.05 ticks for stocks < 100."""
    v = float(val or 0.0)
    if 0 < v < 100:
        return f"{v:,.2f}"
    return f"{v:,.1f}"


def _render_chip_event_cell(x: Dict[str, Any]) -> str:
    """Render unified '⚡ 籌碼事件' cell combining CB + ETF added/removed/rebalance + SPO badges."""
    cb_lbl = str(x.get("cb_label") or "無CB").strip()
    cb_tone = str(x.get("cb_tone") or "none").strip()
    badges = [
        b for b in (x.get("chip_event_badges") or [])
        if isinstance(b, dict) and b.get("kind") in ("etf_change", "etf_window", "spo")
    ]
    pills: List[str] = []
    # Keep CB pill if active/warning/unavailable OR if no ETF/SPO events exist
    if cb_lbl not in ("無CB", "") or not badges:
        pills.append(_cb_pill(cb_lbl, cb_tone))
    tone_styles = {
        "danger": "background:#fef2f2;color:#b91c1c;border:1px solid #fca5a5;",
        "warn": "background:#fff7ed;color:#c2410c;border:1px solid #fdba74;",
        "info": "background:#eff6ff;color:#1d4ed8;border:1px solid #bfdbfe;",
        "bull": "background:#ecfdf5;color:#047857;border:1px solid #a7f3d0;",
        "neutral": "background:#f8fafc;color:#475569;border:1px solid #cbd5e1;",
    }
    for b in badges[:3]:
        txt = html.escape(str(b.get("text") or ""))
        src = html.escape(str(b.get("source") or ""))
        st = tone_styles.get(str(b.get("tone") or "neutral"), tone_styles["neutral"])
        title_attr = f' title="來源：{src}"' if src else ""
        pills.append(
            f'<span style="display:inline-block;margin:1px 0;padding:2px 6px;border-radius:999px;'
            f'font-size:11px;font-weight:700;white-space:nowrap;{st}"{title_attr}>{txt}</span>'
        )
    return "<br>".join(pills)


def _render_table_rows(
    items: List[Dict[str, Any]],
    is_buy: bool,
    show_d1: bool = False,
    chart_sids: Optional[set] = None,
    show_src: bool = False,
) -> str:
    colspan = 10 if show_d1 else 9
    if not items:
        return f'<tr><td colspan="{colspan}" class="empty">今日無符合條件標的</td></tr>'
    cs = chart_sids or set()
    trs = []
    for x in items:
        wl_badge = ' <span class="pill pill-wl">自選</span>' if x["in_watchlist"] else ""
        co_badge = f' <span class="pill pill-co">{x["broker_count"]}家共振</span>' if x["broker_count"] >= 2 else ""
        src_badge = f' <span class="pill pill-src">{html.escape(str(x["signal_src"]))}</span>' if (show_src and x.get("signal_src")) else ""
        style_b_txt = str(x.get("style_badge") or "").strip()
        style_badge = (
            f' <span class="pill" style="background:{"#ecfdf5;color:#047857;border:1px solid #a7f3d0;" if x.get("is_steady_low_price") else "#eff6ff;color:#1d4ed8;border:1px solid #bfdbfe;"}">{html.escape(style_b_txt)}</span>'
            if (show_src and style_b_txt) else ""
        )
        rp_item = x.get("range_profile") if isinstance(x.get("range_profile"), dict) else {}
        rp_sub = (
            f'<div class="subnum" style="color:#0f766e;">{html.escape(str(rp_item["line_compact_text"]))}</div>'
            if (show_src and rp_item.get("available") and rp_item.get("line_compact_text")) else ""
        )
        b_parts = []
        for b in x["brokers"]:
            cost_seg = f'/均{b["cost"]:.1f}' if b.get("cost") else ""
            b_parts.append(f'{html.escape(b["name"])}({_fmt_amt(b["net_wan"])}/{b["purity"]:.0f}%{cost_seg})')
        b_list = "、".join(b_parts)
        d1_col = ""
        if show_d1:
            d1_v = x["d1_net_wan"]
            d1_txt = f'<span style="color:#d93025;font-weight:700;">🔥{_fmt_amt(d1_v)}</span>' if d1_v >= 500 else (f'<span style="color:#059669;">{_fmt_amt(d1_v)}</span>' if d1_v <= -500 else "—")
            d1_col = f'<td class="num">{d1_txt}</td>'
        amt_color = "#d93025" if is_buy else "#059669"
        act_html = _action_pill(x.get("action_label", "—"), x.get("action_tone", "neutral"), x.get("action_reason", ""))
        cost_html = _render_cost_cell(x, is_buy=is_buy)
        cap_val = float(x.get("cap_yi") or 0.0)
        tdcc_tone = html.escape(str(x.get("tdcc_tone") or "unknown"))
        trs.append(
            f'<tr class="filter-row" data-cap="{cap_val:.2f}" data-tdcc="{tdcc_tone}">'
            f'<td><strong>{_histock_link(x["sid"], x["name"], show_arrow=True)}</strong><span class="mkt">[{x["mkt"]}]</span>{wl_badge}{co_badge}{src_badge}{style_badge}{rp_sub}</td>'
            f'<td class="actcol">{act_html}</td>'
            f'{_render_cap_cell(cap_val)}'
            f'<td class="num">{_fmt_price(float(x.get("price") or 0.0))}</td>'
            f"{cost_html}"
            f'{_render_tdcc_cell(x, has_chart=(x["sid"] in cs))}'
            f'<td>{_render_chip_event_cell(x)}</td>'
            f'<td class="num" style="color:{amt_color};font-weight:700;">{_fmt_amt(x["net_wan"])}<div class="subnum">純度 {x["purity"]:.0f}%</div></td>'
            f"{d1_col}"
            f'<td class="brokers">{b_list}</td>'
            f"</tr>"
        )
    return "".join(trs)


def enrich_champion_margin_signals(
    champion_3c: List[Dict[str, Any]],
    source_lists: List[List[Dict[str, Any]]],
    max_stocks: int = 15,
) -> None:
    """Enrich Strategy 3 3C Golden Picks with 5D margin/short-ratio + ETF rebalance distortion guards."""
    by_sid: Dict[str, Dict[str, Any]] = {}
    sids: List[str] = []
    # Cover 3C champions plus top small_10d/small_1d/large_10d lists so non-3C entries also get ETF/margin guards
    scan_pool: List[Dict[str, Any]] = list((champion_3c or [])[:15])
    for src_lst in (source_lists or []):
        scan_pool.extend((src_lst or [])[:18])
    for it in scan_pool:
        sid = str(it.get("sid") or "").strip()
        if sid and sid not in by_sid:
            by_sid[sid] = it
            sids.append(sid)
            if len(sids) >= max_stocks:
                break
    if not sids:
        return

    db_obj = None
    try:
        from src.db import ChipDatabase
        db_obj = ChipDatabase()
    except Exception:
        db_obj = None

    enrich_map: Dict[str, Dict[str, Any]] = {}

    def _fetch_one(sid: str) -> Tuple[str, Dict[str, Any]]:
        item_ref = by_sid[sid]
        cb_lbl_ref = str(item_ref.get("cb_label") or "")
        cb_unknown_ref = cb_lbl_ref == "⚠️CB資料暫缺"
        has_cb = cb_lbl_ref not in ("", "無CB", "⚠️CB資料暫缺")
        has_cb_eff = True if cb_unknown_ref else has_cb
        m_raw = None
        inst_raw = None
        try:
            m_raw = fetch_margin_trading(sid)
        except Exception:
            m_raw = None
        try:
            inst_raw = fetch_institutional_investors(sid)
        except Exception:
            inst_raw = None
        sig = classify_margin_5d_signal(m_raw, has_cb=has_cb_eff)
        if cb_unknown_ref and isinstance(sig, dict):
            sig["is_spo_arb"] = False
        tdcc_6w = []
        if db_obj is not None:
            try:
                tdcc_6w = db_obj.get_tdcc_weekly_history(sid, limit=6)
            except Exception:
                tdcc_6w = []
        ed = evaluate_etf_rebalance_distortion(
            sid, tdcc_hist=tdcc_6w, inst_data=inst_raw, margin_data=m_raw, has_cb=has_cb_eff
        )
        if cb_unknown_ref and isinstance(ed, dict):
            ed["is_spo_arb"] = False
        return sid, {"margin": sig, "margin_raw": m_raw or {}, "inst_raw": inst_raw or {}, "etf": ed}

    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(_fetch_one, sid) for sid in sids]
        for fut in as_completed(futs):
            sid, pack = fut.result()
            enrich_map[sid] = pack

    for lst in [champion_3c] + list(source_lists or []):
        for it in lst or []:
            sid = str(it.get("sid") or "").strip()
            pack = enrich_map.get(sid)
            if not pack:
                continue
            sig = pack["margin"]
            if sig.get("available"):
                it["margin_diff_5d"] = sig["margin_diff_5d"]
                it["short_margin_ratio"] = sig["short_margin_ratio"]
                it["margin_tags"] = sig["tags"]
                it["margin_tone"] = sig["tone"]
                it["margin_compact"] = sig["compact_text"]
                it["is_spo_arb"] = bool(sig.get("is_spo_arb"))
                it["margin_summary"] = {**dict(pack.get("margin_raw") or {}), "margin_diff_5d": sig["margin_diff_5d"], "short_margin_ratio": sig["short_margin_ratio"]}
            it["inst_data"] = dict(pack.get("inst_raw") or {})
            ed = pack["etf"]
            it["etf_distorted"] = bool(ed.get("is_distorted"))
            it["etf_dist_tag"] = ed.get("tag", "")
            it["etf_dist_reason"] = ed.get("reason", "")


def enrich_items_chip_events(
    lists: List[List[Dict[str, Any]]],
    anchor_date: Optional[str] = None,
) -> None:
    """Attach unified ETF/SPO/CB chip events (cached local lookup — zero per-stock HTTP overhead)."""
    db_obj = None
    try:
        from src.db import ChipDatabase
        db_obj = ChipDatabase()
        try:
            refresh_rebalance_etf_snapshots(db_obj)
        except Exception:
            pass
        etf_diffs_map = compute_etf_constituent_diffs(db_obj)
    except Exception:
        etf_diffs_map = {}

    try:
        spo_map = fetch_spo_events_map()
    except Exception:
        spo_map = {}
    try:
        ann_events = refresh_etf_announcement_events()
    except Exception:
        ann_events = load_etf_announcement_events()

    cache_by_sid: Dict[str, Dict[str, Any]] = {}
    for lst in lists or []:
        for it in lst or []:
            sid = str(it.get("sid") or "").strip()
            if not sid:
                continue
            ce = cache_by_sid.get(sid)
            if ce is None:
                cb_lbl = str(it.get("cb_label") or "")
                cb_unknown_e = cb_lbl == "⚠️CB資料暫缺"
                has_cb = cb_lbl not in ("", "無CB", "⚠️CB資料暫缺")
                cb_tone = str(it.get("cb_tone") or "")
                cb_status = (
                    "unavailable"
                    if cb_unknown_e
                    else ("new_cb_underwater" if cb_tone == "danger" else ("arbitrage_pressure" if cb_tone == "warn" else ""))
                )
                cb_ctx = {
                    "has_active_cb": has_cb,
                    "cb_available": not cb_unknown_e,
                    "short_tag": cb_lbl if (has_cb or cb_unknown_e) else "",
                    "tag": cb_lbl if (has_cb or cb_unknown_e) else "",
                    "status_code": cb_status,
                }
                etf_dist = {
                    "is_distorted": bool(it.get("etf_distorted")),
                    "tag": str(it.get("etf_dist_tag") or ""),
                    "reason": str(it.get("etf_dist_reason") or ""),
                }
                ce = evaluate_stock_chip_events(
                    db_obj,
                    sid,
                    current_price=float(it.get("price") or 0.0),
                    trade_date=anchor_date,
                    cb_ctx=cb_ctx,
                    etf_distortion=etf_dist,
                    spo_map=spo_map,
                    etf_diffs_map=etf_diffs_map,
                    announcement_events=ann_events,
                )
                cache_by_sid[sid] = ce
            it["chip_events"] = ce
            it["spo_sell_pressure_guard"] = bool(ce["spo"]["is_sell_pressure_guard"])
            it["chip_event_badges"] = ce["compact_badges"]
            it["line_event_alert"] = ce["line_alert_text"]
            if not it.get("etf_distorted") and not it.get("spo_sell_pressure_guard") and db_obj is not None and hasattr(db_obj, "get_connection"):
                try:
                    from src.whale_intent import detect_whale_intent

                    with db_obj.get_connection() as conn:
                        cur = conn.cursor()
                        cur.execute(
                            "SELECT MAX(trade_date) FROM period_broker_ranks WHERE stock_id=? AND window=5",
                            (sid,),
                        )
                        dt5 = (cur.fetchone() or [None])[0]
                        top_b5, top_s5 = [], []
                        vwap5 = 0.0
                        if dt5:
                            cur.execute(
                                "SELECT side, broker_name, buy_shares, sell_shares, net_shares "
                                "FROM period_broker_ranks WHERE stock_id=? AND window=5 AND trade_date=? "
                                "ORDER BY rank ASC LIMIT 12",
                                (sid, dt5),
                            )
                            for side, bn, bs, ss, ns in cur.fetchall():
                                row_d = {"broker_name": bn, "buy_shares": bs, "sell_shares": ss, "net_shares": ns}
                                if side == "BUY":
                                    top_b5.append(row_d)
                                elif side == "SELL":
                                    top_s5.append(row_d)
                            cur.execute(
                                "SELECT avg_buy_cost FROM stock_period_summary WHERE stock_id=? AND window=5 AND trade_date=?",
                                (sid, dt5),
                            )
                            srow = cur.fetchone()
                            vwap5 = float(srow[0] or 0.0) if srow else 0.0
                    wi = detect_whale_intent(
                        stock_id=sid,
                        close=float(it.get("price") or 0.0),
                        vwap_5d=vwap5,
                        ma20=float(it.get("ma20") or 0.0),
                        top_buyers_5d=top_b5,
                        top_sellers_5d=top_s5,
                        margin_data=it.get("margin_summary") or {},
                        inst_data=it.get("inst_data") or {},
                        tdcc_diag={
                            "tdcc_tone": it.get("tdcc_tone"),
                            "u200_cnt_4w_pct": it.get("u10_cnt_4w_pct"),
                        },
                        etf_distortion={"is_distorted": bool(it.get("etf_distorted")), "is_spo_arb": bool(it.get("is_spo_arb"))},
                        chip_events=ce,
                        cb_summary=it.get("cb_summary") or {},
                    )
                    it["whale_intent"] = wi
                    if wi.get("detected"):
                        it["chip_event_badges"] = list(it.get("chip_event_badges") or []) + [
                            {"text": wi["badge"], "tone": "info", "kind": "whale_intent", "source": "主力意圖"}
                        ]
                except Exception:
                    pass


def _fetch_60d_range_for_elite(sid: str, mkt: str = "") -> Dict[str, Any]:
    """Best-effort Yahoo 3mo daily OHLC fetch for <=100 NTD 3C champions to compute 60D box."""
    suffixes = (".TWO", ".TW") if "櫃" in str(mkt or "") or "TPEx" in str(mkt or "") else (".TW", ".TWO")
    for sfx in suffixes:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sid}{sfx}?range=4mo&interval=1d"
        try:
            data = _fetch_json(url, timeout=8)
            res = (data.get("chart", {}).get("result") or [None])[0]
            if not res:
                continue
            q = (res.get("indicators", {}).get("quote") or [{}])[0]
            hs = q.get("high") or []
            ls = q.get("low") or []
            cs = q.get("close") or []
            vh, vl, vc = [], [], []
            for h, lo, c in zip(hs, ls, cs):
                if h is not None and lo is not None and c is not None and float(h) > 0 and float(lo) > 0 and float(c) > 0:
                    vh.append(float(h))
                    vl.append(float(lo))
                    vc.append(float(c))
            if len(vc) >= 20:
                ma20 = sum(vc[-20:]) / 20.0
                ma60 = sum(vc[-60:]) / min(60, len(vc))
                return compute_60d_range_profile(vh, vl, vc, ma20=ma20, ma60=ma60)
        except Exception:
            continue
    return {"available": False}


def enrich_champion_steady_range(champion_3c: List[Dict[str, Any]], max_fetch: int = 10) -> None:
    """Attach 60D box & `🛡️低價穩健` classification to 3C champions (lightweight fetch only for <=100 NTD)."""
    fetched = 0
    for it in champion_3c or []:
        if not isinstance(it, dict):
            continue
        price = float(it.get("price") or 0.0)
        rp: Dict[str, Any] = {}
        if 0.0 < price <= 100.0 and fetched < max_fetch:
            fetched += 1
            rp = _fetch_60d_range_for_elite(str(it.get("sid") or ""), str(it.get("mkt") or ""))
        avg_amp = rp.get("avg_amp_60d") if rp.get("available") else None
        if rp.get("available"):
            it["range_profile"] = rp
            it["avg_amp_60d"] = avg_amp
        sdna = classify_steady_low_price_dna(
            price=price,
            avg_amp_60d=avg_amp,
            cb_tone=str(it.get("cb_tone") or ""),
            etf_distorted=bool(it.get("etf_distorted")),
            spo_guard=bool(it.get("spo_sell_pressure_guard") or it.get("is_spo_arb")),
            tdcc_tone=str(it.get("tdcc_tone") or ""),
            cap_yi=float(it.get("cap_yi") or 0.0),
        )
        it["is_steady_low_price"] = sdna["is_steady_low_price"]
        it["steady_bonus"] = sdna["steady_bonus"]
        it["style_track"] = sdna["style_track"]
        it["style_badge"] = sdna["style_badge"]


def apply_chip_event_guardrails(
    buy_lists: List[List[Dict[str, Any]]],
    champion_3c: Optional[List[Dict[str, Any]]] = None,
) -> None:
    """Apply ETF distortion (-18) & SPO sell-pressure (-8) penalties and downgrade buy advice consistently."""
    targets: List[List[Dict[str, Any]]] = []
    if champion_3c is not None:
        targets.append(champion_3c)
    targets.extend(buy_lists or [])
    for lst in targets:
        for it in lst or []:
            if not isinstance(it, dict) or it.get("_chip_event_guard_applied"):
                continue
            if it.get("etf_distorted"):
                it["score"] = round(float(it.get("score") or 0.0) - 18.0, 1)
                it["action_label"] = "🟡 觀望（ETF換股失真）"
                it["action_tone"] = "watch"
                it["action_reason"] = str(it.get("etf_dist_reason") or "ETF換股被動買盤失真，勿誤判為主力吸籌")
                it["_chip_event_guard_applied"] = True
            elif it.get("spo_sell_pressure_guard") or it.get("is_spo_arb"):
                it["score"] = round(float(it.get("score") or 0.0) - 8.0, 1)
                it["action_label"] = "🟡 觀望（現增賣壓警戒）"
                it["action_tone"] = "watch"
                it["action_reason"] = "現增股將上市且折價過大／鎖價套利，撥券消化前勿追高"
                it["_chip_event_guard_applied"] = True
    def _guard_sort_key(x: Dict[str, Any]) -> Tuple[Any, ...]:
        return (
            1 if (x.get("etf_distorted") or x.get("spo_sell_pressure_guard") or x.get("is_spo_arb") or x.get("action_tone") in ("watch", "avoid")) else 0,
            0 if x.get("tdcc_tone") == "solid" else 1,
            0 if (x.get("is_steady_low_price") or 0.0 < float(x.get("cap_yi") or 0.0) <= 35.0) else 1,
            0 if x.get("action_tone") == "strong_buy" else (1 if x.get("action_tone") == "buy_dip" else 2),
            -(float(x.get("score") or 0.0) + float(x.get("steady_bonus") or 0.0)),
        )
    if champion_3c is not None:
        champion_3c.sort(key=_guard_sort_key)
    for lst in (buy_lists or []):
        if isinstance(lst, list):
            lst.sort(key=_guard_sort_key)


def build_champion_3c(
    small_10d: List[Dict[str, Any]],
    small_1d: List[Dict[str, Any]],
    large_10d: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Build deduplicated 3C Champion list (elite buy × TDCC solid/turning × excl. danger CB)."""
    by_sid: Dict[str, Dict[str, Any]] = {}
    src_flags: Dict[str, set] = {}

    for src_tag, lst in (("10D", small_10d), ("1D", small_1d), ("10D", large_10d)):
        for x in lst:
            if x.get("tdcc_tone") not in ("solid", "turning") or x.get("cb_tone") == "danger":
                continue
            sid = x["sid"]
            src_flags.setdefault(sid, set()).add(src_tag)
            if sid not in by_sid:
                by_sid[sid] = dict(x)

    out: List[Dict[str, Any]] = []
    for sid, item in by_sid.items():
        flags = src_flags.get(sid, set())
        if "10D" in flags and "1D" in flags:
            item["signal_src"] = "10D+1D雙共振"
        elif "1D" in flags:
            item["signal_src"] = "1D突襲"
        else:
            item["signal_src"] = "10D重押"
        sdna = classify_steady_low_price_dna(
            price=float(item.get("price") or 0.0),
            avg_amp_60d=item.get("avg_amp_60d"),
            cb_tone=str(item.get("cb_tone") or ""),
            etf_distorted=bool(item.get("etf_distorted")),
            spo_guard=bool(item.get("spo_sell_pressure_guard") or item.get("is_spo_arb")),
            tdcc_tone=str(item.get("tdcc_tone") or ""),
            cap_yi=float(item.get("cap_yi") or 0.0),
        )
        item["is_steady_low_price"] = sdna["is_steady_low_price"]
        item["steady_bonus"] = sdna["steady_bonus"]
        item["style_track"] = sdna["style_track"]
        item["style_badge"] = sdna["style_badge"]
        out.append(item)

    out.sort(
        key=lambda x: (
            0 if x.get("tdcc_tone") == "solid" else 1,
            0 if (x.get("is_steady_low_price") or 0.0 < float(x.get("cap_yi") or 0.0) <= 35.0) else 1,
            0 if x.get("action_tone") == "strong_buy" else 1,
            -(float(x.get("score") or 0.0) + float(x.get("steady_bonus") or 0.0)),
        )
    )
    return out


def inspect_report_data_quality(
    anchor_date: str,
    master: Dict[str, Dict[str, Any]],
    displayed_items: List[Dict[str, Any]],
    expected_tdcc_week: str = "",
    market_regime: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Pre-publish Data Quality Gate: detect stale prices, CB outage/fallback, and stale TDCC weeks."""
    warnings: List[str] = []
    notices: List[str] = []

    uniq_items: Dict[str, Dict[str, Any]] = {}
    for x in displayed_items or []:
        sid = str(x.get("sid") or "").strip()
        if sid and sid not in uniq_items:
            uniq_items[sid] = x

    # 1. Price freshness & non-zero guard
    stale_price_sids: List[str] = []
    missing_price_sids: List[str] = []
    for sid, it in uniq_items.items():
        info = master.get(sid) or {}
        price = float(info.get("price") or it.get("price") or 0.0)
        p_date = str(info.get("price_date") or "").strip()
        if price <= 0:
            missing_price_sids.append(sid)
        elif p_date and anchor_date and p_date < anchor_date:
            stale_price_sids.append(sid)
    if missing_price_sids:
        warnings.append(f"{len(missing_price_sids)} 檔顯示標的缺少收盤價（{','.join(sorted(missing_price_sids)[:5])}）")
    if stale_price_sids:
        warnings.append(
            f"{len(stale_price_sids)} 檔顯示標的收盤價基準日落後 {anchor_date}（{','.join(sorted(stale_price_sids)[:5])}）"
        )

    # 2. CB coverage & source transparency
    cb_issuer_cnt = sum(1 for info in master.values() if info.get("cbs"))
    sample_info = next(iter(master.values()), {})
    cb_available = bool(sample_info.get("cb_available", cb_issuer_cnt > 0))
    cb_source = str(sample_info.get("cb_source") or ("live" if cb_issuer_cnt > 0 else "unavailable"))
    cb_cache_date = str(sample_info.get("cb_cache_date") or "")
    if not cb_available or (master and cb_issuer_cnt == 0):
        warnings.append("CB 資料暫缺，已標示為 ⚠️CB資料暫缺，絕不偽裝為無CB")
    elif cb_source == "cache":
        notices.append(f"CB 資料採本地快取降級，基準日 {cb_cache_date or '未知'}")

    # 3. TDCC freshness guard
    stale_tdcc_weeks: List[str] = []
    if expected_tdcc_week:
        for sid, it in uniq_items.items():
            wk = str(it.get("tdcc_week") or "").strip()
            if wk and wk < expected_tdcc_week:
                stale_tdcc_weeks.append(wk)
        if stale_tdcc_weeks:
            min_wk = min(stale_tdcc_weeks)
            warnings.append(
                f"{len(stale_tdcc_weeks)} 檔顯示標的集保資料落後最新應發布週 {expected_tdcc_week}，最舊 {min_wk}"
            )

    # 4. 0050 market regime date freshness notice
    mr = market_regime or {}
    if mr.get("available"):
        mr_date = str(mr.get("date") or "").strip()
        if mr_date and anchor_date and mr_date < anchor_date:
            notices.append(f"0050 大盤濾網基準日 ({mr_date}) 落後目標日 ({anchor_date})")

    return {
        "ok": len(warnings) == 0,
        "warnings": warnings,
        "notices": notices,
        "stats": {
            "displayed_unique": len(uniq_items),
            "stale_price_cnt": len(stale_price_sids),
            "missing_price_cnt": len(missing_price_sids),
            "stale_tdcc_cnt": len(stale_tdcc_weeks),
            "cb_source": cb_source,
            "cb_issuer_cnt": cb_issuer_cnt,
            "expected_tdcc_week": expected_tdcc_week,
        },
    }


def build_html_report(
    anchor_date: str,
    brokers_meta: List[Dict[str, Any]],
    small_10d: List[Dict[str, Any]],
    large_10d: List[Dict[str, Any]],
    sells_10d: List[Dict[str, Any]],
    small_1d: List[Dict[str, Any]],
    sells_1d: List[Dict[str, Any]],
    per_broker_1d: Dict[str, List[Dict[str, Any]]],
    per_broker_10d: Dict[str, List[Dict[str, Any]]],
    master: Dict[str, Dict[str, Any]],
    tdcc_chart_payload: Optional[Dict[str, Dict[str, Any]]] = None,
    market_regime: Optional[Dict[str, Any]] = None,
    data_quality: Optional[Dict[str, Any]] = None,
    champion_3c: Optional[List[Dict[str, Any]]] = None,
) -> str:
    tw_now = datetime.datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M")
    chart_map = tdcc_chart_payload or {}
    chart_sids = set(chart_map.keys())
    chart_json_safe = json.dumps(chart_map, ensure_ascii=False).replace("</", "<\\/")

    if champion_3c is None:
        champion_3c = build_champion_3c(small_10d, small_1d, large_10d)
    mr = market_regime or {}
    if mr.get("available"):
        mr_close = float(mr["close"])
        mr_ma20 = float(mr["ma20"])
        mr_bias = float(mr["bias20"])
        if mr.get("is_bull"):
            regime_html = (
                f'<div class="regime-banner bull">'
                f'<strong>🟢 大盤多頭環境｜0050 站上 20MA</strong>：'
                f'收盤 <b>{mr_close:.2f}</b> vs 月線 <b>{mr_ma20:.2f}</b>（乖離 <b>{mr_bias:+.2f}%</b>）'
                f'｜可正常依 3C 黃金首選分批布局；賣方仍須確認跌破月線再果斷減碼。</div>'
            )
        else:
            regime_html = (
                f'<div class="regime-banner caution">'
                f'<strong>⚠️ 大盤月線警戒｜0050 跌破 20MA</strong>：'
                f'收盤 <b>{mr_close:.2f}</b> vs 月線 <b>{mr_ma20:.2f}</b>（乖離 <b>{mr_bias:+.2f}%</b>）'
                f'｜建議嚴控部位、優先鎖定「🏆 鐵板保護」3C 首選並嚴守 20MA 停損紀律。</div>'
            )
    else:
        regime_html = ""

    dq = data_quality or {}
    dq_warnings = dq.get("warnings") or []
    dq_notices = dq.get("notices") or []
    if dq_warnings:
        dq_badge_txt = f"資料品質：⚠️ {len(dq_warnings)}項警示"
        li_html = "".join(f"<li>{html.escape(w)}</li>" for w in dq_warnings + dq_notices)
        dq_banner_html = (
            f'<div class="dq-banner warn">'
            f'<strong>⚠️ 資料品質警示（已主動揭露，禁止靜默掩蓋）</strong>'
            f'<ul>{li_html}</ul></div>'
        )
    elif dq_notices:
        dq_badge_txt = "資料品質：ℹ️ CB快取備援"
        li_html = "".join(f"<li>{html.escape(n)}</li>" for n in dq_notices)
        dq_banner_html = (
            f'<div class="dq-banner info">'
            f'<strong>ℹ️ 資料降級備援提示</strong>'
            f'<ul>{li_html}</ul></div>'
        )
    else:
        dq_badge_txt = "資料品質：✅ 價/CB/集保皆最新"
        dq_banner_html = ""

    if champion_3c:
        hl_buy_title = "👑 3 秒結論：3C 黃金首選 Top 3（神算買進 × 鐵板保護／轉折吸籌）"
        hl_buys_html = "、".join(
            f'{_histock_link(x["sid"], x["name"])}({html.escape(_fmt_amt(x["net_wan"]))}/{x["broker_count"]}家・{html.escape(str(x["signal_src"]))})'
            for x in champion_3c[:3]
        )
    else:
        top3_sc = small_10d[:3]
        hl_buy_title = "🔥 3 秒結論：小股本（≤35 億）重押 Top 3（今日無 3C 黃金首選）"
        hl_buys_html = "、".join(
            f'{_histock_link(x["sid"], x["name"])}({html.escape(_fmt_amt(x["net_wan"]))}/{x["broker_count"]}家)'
            for x in top3_sc
        ) or "無符合小股本重押標的"
    top3_sells = [x for x in sells_10d if x["in_watchlist"]][:2] or sells_10d[:2]
    hl_sells_html = "、".join(
        f'{_histock_link(x["sid"], x["name"])}({html.escape(_fmt_amt(x["net_wan"]))})'
        for x in top3_sells
    ) or "無明顯大賣警戒"

    broker_cards = []
    for bm in brokers_meta:
        bn = bm["broker_name"]
        b10 = sorted([r for r in per_broker_10d.get(bn, []) if r["net_wan"] >= 300], key=lambda x: -x["net_wan"])[:5]
        s10 = sorted([r for r in per_broker_10d.get(bn, []) if r["net_wan"] <= -300], key=lambda x: x["net_wan"])[:3]
        b1 = sorted([r for r in per_broker_1d.get(bn, []) if r["net_wan"] >= 200], key=lambda x: -x["net_wan"])[:3]
        def _fmt_row(r):
            info = master.get(r["sid"], {"name": r["sid"], "cap_yi": 0})
            c_cls = "buy" if r["net_wan"] > 0 else "sell"
            pur = r["buy_purity"] if r["net_wan"] > 0 else r["sell_purity"]
            return f'<li><span class="cname">{_histock_link(r["sid"], info["name"])} <small>({info["cap_yi"]:.0f}億)</small></span><span class="{c_cls}">{_fmt_amt(r["net_wan"])} / {pur:.0f}%</span></li>'
        broker_cards.append(
            f'<div class="bcard">'
            f'<div class="bhead"><strong>{html.escape(bn)}</strong><span class="pill pill-role">{html.escape(bm["role"])}</span></div>'
            f'<div class="bproof">{html.escape(bm["proof"])}</div>'
            f'<div class="blbl">⚡ 今日買超 (1D)</div><ul class="blist">{"".join(_fmt_row(r) for r in b1) or "<li class=empty>無大單</li>"}</ul>'
            f'<div class="blbl">🔴 近 10 日買超</div><ul class="blist">{"".join(_fmt_row(r) for r in b10) or "<li class=empty>無大單</li>"}</ul>'
            f'<div class="blbl">🟢 近 10 日賣超</div><ul class="blist">{"".join(_fmt_row(r) for r in s10) or "<li class=empty>無大單</li>"}</ul>'
            f'</div>'
        )

    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>策略三：神算分點反向選股日報 ({anchor_date})</title>
  <script src="https://cdn.jsdelivr.net/npm/echarts@5.4.3/dist/echarts.min.js"></script>
  <script>
    if (typeof echarts === 'undefined') {{
      document.write('<script src="https://cdnjs.cloudflare.com/ajax/libs/echarts/5.4.3/echarts.min.js"><\\/script>');
    }}
  </script>
  <style>
    :root {{ --navy:#162238; --navy2:#1e2f4d; --bg:#f3f5f9; --card:#fff; --border:#e5e7eb; --text:#111827; --muted:#6b7280; --red:#d93025; --green:#059669; }}
    * {{ box-sizing:border-box; }}
    body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Noto Sans TC","Microsoft JhengHei",sans-serif; background:var(--bg); color:var(--text); line-height:1.45; }}
    header {{ background:linear-gradient(135deg,var(--navy),var(--navy2)); color:#fff; padding:18px 16px; }}
    .wrap {{ max-width:1360px; margin:0 auto; padding:0 12px; }}
    .htop {{ display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:8px; }}
    h1 {{ margin:0; font-size:1.25rem; }}
    .back {{ color:#c5d4ec; text-decoration:none; font-size:0.85rem; border:1px solid rgba(255,255,255,.25); padding:4px 10px; border-radius:8px; }}
    .sub {{ font-size:0.82rem; color:#c5d4ec; margin-top:6px; }}
    .exec {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(260px,1fr)); gap:10px; margin:14px 0 10px; }}
    .ecard {{ background:var(--card); border-radius:12px; padding:12px 14px; border-left:4px solid var(--red); box-shadow:0 1px 4px rgba(0,0,0,.06); }}
    .ecard.sell {{ border-left-color:var(--green); }}
    .ecard .k {{ font-size:0.78rem; color:var(--muted); font-weight:700; }}
    .ecard .v {{ font-size:0.95rem; font-weight:700; margin-top:4px; }}
    .filterbar {{ background:var(--card); border:1px solid var(--border); border-radius:12px; padding:10px 12px; margin:10px 0 12px; display:flex; flex-wrap:wrap; gap:8px; align-items:center; box-shadow:0 1px 3px rgba(0,0,0,.04); }}
    .filterbar .flbl {{ font-size:0.78rem; font-weight:700; color:#334155; }}
    .fbtn {{ border:1px solid #cbd5e1; background:#f8fafc; color:#334155; border-radius:999px; padding:5px 12px; font-size:0.78rem; font-weight:700; cursor:pointer; transition:all .15s; }}
    .fbtn:hover {{ background:#eef2ff; border-color:#93c5fd; }}
    .fbtn.active {{ background:#162238; color:#fff; border-color:#162238; }}
    .fbtn.tdcc-toggle.active {{ background:#b91c1c; border-color:#b91c1c; color:#fff; }}
    .fcount {{ margin-left:auto; font-size:0.76rem; color:var(--muted); font-weight:600; }}
    .dq-banner {{ border-radius:10px; padding:10px 14px; margin:8px 0 10px; font-size:0.82rem; line-height:1.5; }}
    .dq-banner.warn {{ background:#fef2f2; border:1px solid #fca5a5; color:#991b1b; }}
    .dq-banner.info {{ background:#fffbeb; border:1px solid #fcd34d; color:#92400e; }}
    .dq-banner ul {{ margin:4px 0 0 18px; padding:0; }}
    section.panel {{ background:var(--card); border-radius:12px; padding:14px; margin:12px 0; box-shadow:0 1px 4px rgba(0,0,0,.05); overflow-x:auto; }}
    section.panel h2 {{ margin:0 0 10px; font-size:1.02rem; display:flex; align-items:center; gap:6px; }}
    table {{ width:100%; border-collapse:collapse; font-size:0.82rem; min-width:1080px; }}
    th, td {{ padding:8px 6px; border-bottom:1px solid var(--border); text-align:left; vertical-align:top; }}
    th {{ background:#f8fafc; color:#334155; font-size:0.75rem; white-space:nowrap; }}
    td.num {{ text-align:right; white-space:nowrap; }}
    td.actcol {{ min-width:142px; }}
    td.tdcccol {{ min-width:128px; }}
    .subnum {{ font-size:0.69rem; color:var(--muted); margin-top:2px; line-height:1.3; }}
    .subreason {{ font-size:0.69rem; color:#475569; margin-top:3px; line-height:1.3; }}
    .pill-act {{ font-size:0.72rem; padding:2px 7px; }}
    .srctag {{ font-size:0.64rem; padding:0 4px; border-radius:4px; font-weight:700; }}
    .src-real {{ background:#e0e7ff; color:#1e3a8a; }}
    .src-est {{ background:#f1f5f9; color:#64748b; }}
    .captag {{ font-size:0.64rem; font-weight:700; padding:1px 5px; border-radius:4px; }}
    .cap-sm {{ background:#fee2e2; color:#b91c1c; }}
    .cap-md {{ background:#eff6ff; color:#1d4ed8; }}
    .cap-lg {{ background:#f1f5f9; color:#64748b; }}
    .tdcc-up {{ color:#d93025; font-weight:700; }}
    .tdcc-dn {{ color:#059669; font-weight:700; }}
    .chart-btn {{ margin-top:4px; border:1px solid #bfdbfe; background:#eff6ff; color:#1d4ed8; border-radius:6px; padding:2px 7px; font-size:0.69rem; font-weight:700; cursor:pointer; }}
    .chart-btn:hover {{ background:#dbeafe; }}
    .mkt {{ font-size:0.72rem; color:var(--muted); margin-left:3px; }}
    .stk-link {{ color:#0f172a; text-decoration:none; border-bottom:1px dashed #94a3b8; }}
    .stk-link:hover {{ color:#1d4ed8; border-bottom-color:#1d4ed8; }}
    .brokers {{ font-size:0.77rem; color:#334155; }}
    .pill {{ display:inline-block; font-size:0.7rem; font-weight:700; padding:1px 6px; border-radius:999px; white-space:nowrap; }}
    .pill-wl {{ background:#dbeafe; color:#1e40af; margin-left:4px; }}
    .pill-co {{ background:#fee2e2; color:#b91c1c; margin-left:4px; }}
    .pill-src {{ background:#fef3c7; color:#92400e; margin-left:4px; border:1px solid #fcd34d; }}
    .pill-role {{ background:#eef2ff; color:#3730a3; }}
    .regime-banner {{ border-radius:10px; padding:10px 14px; margin:0 0 10px; font-size:0.84rem; line-height:1.45; box-shadow:0 1px 3px rgba(0,0,0,.04); }}
    .regime-banner.bull {{ background:#ecfdf5; border:1px solid #6ee7b7; border-left:5px solid #059669; color:#065f46; }}
    .regime-banner.caution {{ background:#fef2f2; border:1px solid #fca5a5; border-left:5px solid #dc2626; color:#991b1b; }}
    section.panel.champion {{ border-top:4px solid #f59e0b; background:linear-gradient(180deg,#fffbeb 0%,#ffffff 62px); }}
    .champ-meta {{ font-size:0.78rem; color:#92400e; margin:-4px 0 10px; }}
    .empty {{ text-align:center; color:var(--muted); padding:10px; list-style:none; }}
    details.panel {{ background:var(--card); border-radius:12px; padding:12px 14px; margin:12px 0; box-shadow:0 1px 4px rgba(0,0,0,.05); overflow-x:auto; }}
    details.panel summary {{ font-weight:700; cursor:pointer; font-size:0.95rem; }}
    .bgrid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(260px,1fr)); gap:10px; margin-top:10px; }}
    .bcard {{ border:1px solid var(--border); border-radius:10px; padding:10px; background:#fafbfd; }}
    .bhead {{ display:flex; justify-content:space-between; align-items:center; gap:6px; }}
    .bproof {{ font-size:0.72rem; color:var(--muted); margin:4px 0 8px; }}
    .blbl {{ font-size:0.74rem; font-weight:700; color:#334155; margin:6px 0 3px; }}
    .blist {{ margin:0; padding:0; list-style:none; font-size:0.78rem; }}
    .blist li {{ display:flex; justify-content:space-between; padding:2px 0; border-bottom:1px dashed #e5e7eb; gap:6px; }}
    .blist .buy {{ color:var(--red); font-weight:700; white-space:nowrap; }}
    .blist .sell {{ color:var(--green); font-weight:700; white-space:nowrap; }}
    footer {{ text-align:center; color:var(--muted); font-size:0.74rem; padding:18px 0 28px; }}
    /* Modal Styles */
    .modal-mask {{ display:none; position:fixed; inset:0; background:rgba(15,23,42,.62); z-index:9999; align-items:center; justify-content:center; padding:14px; }}
    .modal-mask.open {{ display:flex; }}
    .modal-box {{ background:#fff; border-radius:16px; width:100%; max-width:980px; max-height:92vh; overflow-y:auto; padding:18px 20px; box-shadow:0 20px 50px rgba(0,0,0,.3); }}
    .modal-head {{ display:flex; justify-content:space-between; align-items:center; gap:10px; border-bottom:1px solid #e5e7eb; padding-bottom:10px; margin-bottom:12px; }}
    .modal-title {{ font-size:1.1rem; font-weight:800; color:#0f172a; }}
    .modal-sub {{ font-size:0.78rem; color:#64748b; margin-top:2px; }}
    .modal-close {{ border:1px solid #cbd5e1; background:#f8fafc; border-radius:8px; padding:5px 11px; font-weight:700; cursor:pointer; color:#334155; }}
    .disp-grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(260px,1fr)); gap:12px; margin-bottom:12px; }}
    .disp-col {{ border-radius:12px; padding:12px 14px; border:1px solid #e5e7eb; }}
    .disp-col-major {{ background:#fef2f2; border-color:#fecaca; }}
    .disp-col-retail {{ background:#f0fdf4; border-color:#bbf7d0; }}
    .disp-col-title {{ display:flex; justify-content:space-between; align-items:center; gap:8px; font-size:0.86rem; font-weight:800; margin-bottom:8px; flex-wrap:wrap; }}
    .disp-major-title {{ color:#b91c1c; }}
    .disp-retail-title {{ color:#15803d; }}
    .disp-metrics-row {{ display:grid; grid-template-columns:repeat(3,1fr); gap:8px; }}
    .disp-m-label {{ display:block; font-size:0.72rem; color:#64748b; }}
    .disp-m-val {{ display:block; font-size:1.08rem; font-weight:800; color:#0f172a; margin-top:2px; }}
    .disp-banner {{ margin-top:10px; border-radius:10px; padding:10px 14px; font-size:0.84rem; display:flex; gap:10px; align-items:flex-start; line-height:1.45; }}
    .disp-banner.warn {{ background:#fef9c3; border:1px solid #fde047; color:#854d0e; }}
    .disp-banner.bull {{ background:#fef2f2; border:1px solid #fca5a5; color:#991b1b; }}
    .disp-banner.info {{ background:#eff6ff; border:1px solid #93c5fd; color:#1e40af; }}
    .disp-banner.neutral {{ background:#f8fafc; border:1px solid #cbd5e1; color:#334155; }}
    .tier-ctrl {{ margin:8px 0 6px; padding:8px 10px; background:#f8fafc; border:1px solid #e2e8f0; border-radius:10px; }}
    .tier-seg {{ display:flex; background:#e2e8f0; border-radius:18px; padding:2px; margin-bottom:7px; max-width:260px; }}
    .tier-seg button {{ flex:1; border:none; background:transparent; padding:4px 8px; border-radius:16px; font-size:0.78rem; font-weight:700; color:#475569; cursor:pointer; }}
    .tier-seg button.active {{ background:#0284c7; color:#fff; }}
    .tier-row {{ display:flex; align-items:center; gap:6px; margin-bottom:5px; flex-wrap:wrap; }}
    .tier-lbl {{ font-size:0.76rem; font-weight:700; color:#334155; min-width:48px; }}
    .tier-btns {{ display:flex; flex:1; gap:3px; min-width:200px; }}
    .tier-btns button {{ flex:1; border:1px solid #e2e8f0; background:#fff; padding:4px 3px; border-radius:6px; font-size:0.76rem; font-weight:600; color:#64748b; cursor:pointer; }}
    .tier-btns button.active {{ background:#e0f2fe; border-color:#7dd3fc; color:#0284c7; font-weight:800; }}
    .tier-delta-grid {{ display:grid; grid-template-columns:repeat(6,1fr); gap:5px; margin:6px 0 8px; }}
    .tdelta-cell {{ border-radius:7px; padding:4px 5px; text-align:center; font-size:0.72rem; }}
    .tier-tbl-wrap {{ max-height:220px; overflow:auto; margin-top:8px; border:1px solid #e2e8f0; border-radius:8px; }}
    .tier-tbl {{ width:100%; border-collapse:collapse; font-size:0.76rem; min-width:420px; }}
    .tier-tbl th {{ position:sticky; top:0; background:#f1f5f9; color:#475569; padding:5px 6px; text-align:right; }}
    .tier-tbl th:first-child, .tier-tbl td:first-child {{ text-align:left; }}
    .tier-tbl td {{ padding:4px 6px; border-top:1px solid #f1f5f9; text-align:right; font-variant-numeric:tabular-nums; }}
    @media (max-width:640px) {{ .tier-delta-grid {{ grid-template-columns:repeat(3,1fr); }} }}
  </style>
</head>
<body>
  <header>
    <div class="wrap">
      <div class="htop">
        <h1>🕵️ 策略三：神算分點反向選股日報（由人找股）</h1>
        <a class="back" href="../../index.html">← 回戰報總覽</a>
      </div>
      <div class="sub">交易基準日：{html.escape(anchor_date)}｜監控 {len(brokers_meta)} 家認證神算分點｜已排除 ETF｜含股本篩選與 TDCC 大戶/散戶趨勢｜{html.escape(dq_badge_txt)}｜產出時間：{tw_now}</div>
    </div>
  </header>
  <main class="wrap">
    <div class="exec">
      <div class="ecard">
        <div class="k">{html.escape(hl_buy_title)}</div>
        <div class="v">{hl_buys_html}</div>
      </div>
      <div class="ecard sell">
        <div class="k">⚠️ 3 秒警示：神算賣頂／調節焦點</div>
        <div class="v">{hl_sells_html}</div>
      </div>
    </div>

    {regime_html}
    {dq_banner_html}

    <div class="filterbar" id="filterBar">
      <span class="flbl">📏 股本篩選：</span>
      <button type="button" class="fbtn active" data-capmax="99999" onclick="setCapFilter(this)">全部股本</button>
      <button type="button" class="fbtn" data-capmax="15" onclick="setCapFilter(this)">🔥 ≤15億（輕股本）</button>
      <button type="button" class="fbtn" data-capmax="25" onclick="setCapFilter(this)">⭐ ≤25億（精選中小）</button>
      <button type="button" class="fbtn" data-capmax="35" onclick="setCapFilter(this)">✅ ≤35億</button>
      <button type="button" class="fbtn tdcc-toggle" id="tdccOnlyBtn" onclick="toggleTdccOnly(this)">🏆 只看鐵板保護／轉折吸籌</button>
      <span class="fcount" id="filterCount"></span>
    </div>

    <section class="panel champion">
      <h2>👑 零、3C 黃金首選（神算買進 × 鐵板保護／轉折吸籌｜1Y回測 T+20勝率 64.8%・PF 3.52）</h2>
      <div class="champ-meta">已跨榜去重（10D重押＋1D突襲＋大型同步買超），並排除新發深套CB與散戶浮額過重標的｜共 {len(champion_3c)} 檔</div>
      <table>
        <thead><tr><th>標的 / 訊號來源</th><th>操作建議</th><th class="num">股本</th><th class="num">收盤</th><th class="num">神算此波成本</th><th>大戶/散戶趨勢 (集保)</th><th>⚡ 籌碼事件</th><th class="num">合計淨買</th><th class="num">今日(1D)</th><th>參與神算分點（金額/買純度/均價）</th></tr></thead>
        <tbody>{_render_table_rows(champion_3c, is_buy=True, show_d1=True, chart_sids=chart_sids, show_src=True)}</tbody>
      </table>
    </section>

    <section class="panel">
      <h2>🔥 一、近 10 日「小股本（≤35 億）高純度重押榜」</h2>
      <table>
        <thead><tr><th>標的</th><th>操作建議</th><th class="num">股本</th><th class="num">收盤</th><th class="num">神算此波成本</th><th>大戶/散戶趨勢 (集保)</th><th>⚡ 籌碼事件</th><th class="num">合計淨買</th><th class="num">今日(1D)</th><th>參與神算分點（金額/買純度/均價）</th></tr></thead>
        <tbody>{_render_table_rows(small_10d[:18], is_buy=True, show_d1=True, chart_sids=chart_sids)}</tbody>
      </table>
    </section>

    <section class="panel">
      <h2>⚡ 二、今日（{html.escape(anchor_date)}）單日突襲買超快訊</h2>
      <table>
        <thead><tr><th>標的</th><th>操作建議</th><th class="num">股本</th><th class="num">收盤</th><th class="num">當日買均</th><th>大戶/散戶趨勢 (集保)</th><th>⚡ 籌碼事件</th><th class="num">單日淨買</th><th>出手神算分點（金額/買純度/均價）</th></tr></thead>
        <tbody>{_render_table_rows(small_1d[:12], is_buy=True, show_d1=False, chart_sids=chart_sids)}</tbody>
      </table>
    </section>

    <section class="panel">
      <h2>⚠️ 三、認證神手「高檔大賣避險榜」（近 10 日｜自選股置頂）</h2>
      <table>
        <thead><tr><th>標的</th><th>操作建議</th><th class="num">股本</th><th class="num">收盤</th><th class="num">神算此波賣均</th><th>大戶/散戶趨勢 (集保)</th><th>⚡ 籌碼事件</th><th class="num">合計淨賣</th><th>調節神算分點（金額/賣純度/均價）</th></tr></thead>
        <tbody>{_render_table_rows(sells_10d[:15], is_buy=False, show_d1=False, chart_sids=chart_sids)}</tbody>
      </table>
    </section>

    <section class="panel">
      <h2>⚡ 四、今日（{html.escape(anchor_date)}）單日突襲賣超警戒</h2>
      <table>
        <thead><tr><th>標的</th><th>操作建議</th><th class="num">股本</th><th class="num">收盤</th><th class="num">當日賣均</th><th>大戶/散戶趨勢 (集保)</th><th>⚡ 籌碼事件</th><th class="num">單日淨賣</th><th>倒貨神算分點（金額/賣純度/均價）</th></tr></thead>
        <tbody>{_render_table_rows(sells_1d[:10], is_buy=False, show_d1=False, chart_sids=chart_sids)}</tbody>
      </table>
    </section>

    <details class="panel">
      <summary>🏦 五、大型／權值股（&gt;35 億）同步買超動向（共 {len(large_10d)} 檔，點此展開）</summary>
      <table style="margin-top:10px;">
        <thead><tr><th>標的</th><th>操作建議</th><th class="num">股本</th><th class="num">收盤</th><th class="num">神算此波成本</th><th>大戶/散戶趨勢 (集保)</th><th>⚡ 籌碼事件</th><th class="num">合計淨買</th><th class="num">今日(1D)</th><th>參與神算分點</th></tr></thead>
        <tbody>{_render_table_rows(large_10d[:15], is_buy=True, show_d1=True, chart_sids=chart_sids)}</tbody>
      </table>
    </details>

    <section class="panel">
      <h2>🧩 六、{len(brokers_meta)} 大認證神算分點逐家明細</h2>
      <div class="bgrid">{"".join(broker_cards)}</div>
    </section>
  </main>

  <!-- TDCC 4-Axis Interactive Modal -->
  <div class="modal-mask" id="tdccModal" onclick="if(event.target===this) closeTdccModal()">
    <div class="modal-box" role="dialog" aria-modal="true">
      <div class="modal-head">
        <div>
          <div class="modal-title" id="mTitle">大戶／散戶籌碼趨勢</div>
          <div class="modal-sub" id="mSub"></div>
        </div>
        <button type="button" class="modal-close" onclick="closeTdccModal()">✕ 關閉</button>
      </div>
      <div class="disp-grid">
        <div class="disp-col disp-col-major">
          <div class="disp-col-title">
            <span class="disp-major-title" id="mBigTitle">🔴 【主力大戶 (&gt;200張)】 高度鎖碼看板</span>
            <span id="mO200Diff" style="font-size:0.8rem;"></span>
          </div>
          <div class="disp-metrics-row">
            <div><span class="disp-m-label" id="mBigMetricLbl">持股比例</span><span class="disp-m-val" id="mO200Pct">—</span></div>
            <div><span class="disp-m-label">大戶人數 (週增減)</span><span class="disp-m-val" id="mO200Cnt">—</span></div>
            <div><span class="disp-m-label">近 4 週變化</span><span class="disp-m-val" id="mO200W4">—</span></div>
          </div>
        </div>
        <div class="disp-col disp-col-retail">
          <div class="disp-col-title">
            <span class="disp-retail-title" id="mSmallTitle">🟢 【散戶 (&lt;200張)】 浮額清洗看板</span>
            <span id="mU10Diff" style="font-size:0.8rem;"></span>
          </div>
          <div class="disp-metrics-row">
            <div><span class="disp-m-label" id="mSmallMetricLbl">持股比例</span><span class="disp-m-val" id="mU10Pct">—</span></div>
            <div><span class="disp-m-label">散戶人數 (週增減)</span><span class="disp-m-val" id="mU10Cnt">—</span></div>
            <div><span class="disp-m-label">近 4 週變化</span><span class="disp-m-val" id="mU10W4">—</span></div>
          </div>
        </div>
      </div>
      <div class="tier-ctrl">
        <div class="tier-seg">
          <button type="button" id="mModePct" class="active" onclick="setModalTierMode('pct')">持股比例</button>
          <button type="button" id="mModeCnt" onclick="setModalTierMode('cnt')">持股人數</button>
        </div>
        <div class="tier-row">
          <span class="tier-lbl">大戶 &gt;</span>
          <div class="tier-btns" id="mBigBtns">
            <button type="button" data-val="50" onclick="setModalBig(50)">50</button>
            <button type="button" data-val="100" onclick="setModalBig(100)">100</button>
            <button type="button" data-val="200" class="active" onclick="setModalBig(200)">200</button>
            <button type="button" data-val="400" onclick="setModalBig(400)">400</button>
            <button type="button" data-val="600" onclick="setModalBig(600)">600</button>
            <button type="button" data-val="800" onclick="setModalBig(800)">800</button>
            <button type="button" data-val="1000" onclick="setModalBig(1000)">1000</button>
          </div>
        </div>
        <div class="tier-row" style="margin-bottom:0;">
          <span class="tier-lbl">散戶 &lt;</span>
          <div class="tier-btns" id="mSmallBtns">
            <button type="button" data-val="10" onclick="setModalSmall(10)">10</button>
            <button type="button" data-val="50" onclick="setModalSmall(50)">50</button>
            <button type="button" data-val="100" onclick="setModalSmall(100)">100</button>
            <button type="button" data-val="200" class="active" onclick="setModalSmall(200)">200</button>
            <button type="button" data-val="400" onclick="setModalSmall(400)">400</button>
          </div>
        </div>
      </div>
      <div style="font-size:0.74rem;font-weight:700;color:#475569;">🔍 近 4 週各級距持股變化（快速看出增減落在哪一區間）</div>
      <div class="tier-delta-grid" id="mTierDeltas"></div>
      <div id="tdccChartCanvas" style="width:100%;height:340px;"></div>
      <div class="tier-tbl-wrap">
        <table class="tier-tbl">
          <thead><tr><th>日期</th><th id="mtBig">大戶(%)</th><th id="mtBigD">大戶增減</th><th id="mtSmall">散戶(%)</th><th id="mtSmallD">散戶增減</th><th>收盤價</th></tr></thead>
          <tbody id="mTierTbody"></tbody>
        </table>
      </div>
      <div id="mEstNote" style="display:none;margin-top:6px;font-size:0.72rem;color:#92400e;background:#fffbeb;border:1px solid #fcd34d;border-radius:6px;padding:4px 8px;">⚠️ 標示「估」之歷史週次人數係依集保總人數與級距比例推估；切換「持股比例」為全期精確值。</div>
      <div id="mBanner" class="disp-banner neutral"></div>
    </div>
  </div>

  <footer>資料來源：Fubon zgb0 券商反向明細＋TDCC 集保股權分散（近 26 週）＋TWSE/TPEx 官方股本與 CB OpenAPI｜規則依據：twse-chip-forensics v1.3</footer>

  <script>
    const TDCC_DATA = {chart_json_safe};
    let activeCapMax = 99999;
    let tdccOnly = false;
    let tdccChartInstance = null;

    function applyFilters() {{
      const rows = document.querySelectorAll('tr.filter-row');
      let shown = 0;
      rows.forEach(function(tr) {{
        const cap = parseFloat(tr.dataset.cap || '0');
        const tdcc = tr.dataset.tdcc || 'unknown';
        const capOk = (activeCapMax >= 99999) || (cap > 0 && cap <= activeCapMax);
        const tdccOk = (!tdccOnly) || (tdcc === 'solid' || tdcc === 'turning');
        const ok = capOk && tdccOk;
        tr.style.display = ok ? '' : 'none';
        if (ok) shown++;
      }});
      const cntEl = document.getElementById('filterCount');
      if (cntEl) cntEl.textContent = '符合條件：' + shown + ' / ' + rows.length + ' 筆';
    }}

    function setCapFilter(btn) {{
      document.querySelectorAll('#filterBar .fbtn[data-capmax]').forEach(function(b) {{ b.classList.remove('active'); }});
      btn.classList.add('active');
      activeCapMax = parseFloat(btn.dataset.capmax || '99999');
      applyFilters();
    }}

    function toggleTdccOnly(btn) {{
      tdccOnly = !tdccOnly;
      btn.classList.toggle('active', tdccOnly);
      applyFilters();
    }}

    function fmtSigned(v, suffix) {{
      if (v === null || v === undefined || isNaN(v)) return '—';
      const s = v > 0 ? '+' : '';
      return s + v.toFixed(2) + (suffix || '');
    }}

    const BIG_START = {{ 50: 8, 100: 9, 200: 10, 400: 11, 600: 12, 800: 13, 1000: 14 }};
    const SMALL_END = {{ 10: 3, 50: 8, 100: 9, 200: 10, 400: 11 }};
    let modalSid = '';
    let modalMode = 'pct';
    let modalBig = 200;
    let modalSmall = 200;

    function calcTierRow(item, mode, bigK, smallK) {{
      const bs = BIG_START[bigK] || 10;
      const se = SMALL_END[smallK] || 10;
      const pct = item.pct || [];
      const cnt = item.cnt || [];
      let bigV = 0, smallV = 0, bigEst = false, smallEst = false;
      if (mode === 'pct') {{
        for (let i = bs; i < 15; i++) bigV += (pct[i] || 0);
        for (let i = 0; i < se; i++) smallV += (pct[i] || 0);
        bigV = Math.round(bigV * 100) / 100;
        smallV = Math.round(smallV * 100) / 100;
      }} else {{
        if (cnt.length === 15) {{
          for (let i = bs; i < 15; i++) bigV += (cnt[i] || 0);
          for (let i = 0; i < se; i++) smallV += (cnt[i] || 0);
        }} else {{
          if (bigK === 200 && item.o200c > 0) {{ bigV = item.o200c; bigEst = Boolean(item.est); }}
          else if (bigK === 400 && item.o400c > 0) {{ bigV = item.o400c; }}
          else if (bigK < 200 && item.o200c > 0) {{
            let ps = 0, p2 = 0;
            for (let i = bs; i < 15; i++) ps += (pct[i] || 0);
            for (let i = 10; i < 15; i++) p2 += (pct[i] || 0);
            bigV = p2 > 0 ? Math.round(item.o200c * (ps / p2)) : item.o200c;
            bigEst = true;
          }} else {{
            let ps = 0, p4 = 0;
            for (let i = bs; i < 15; i++) ps += (pct[i] || 0);
            for (let i = 11; i < 15; i++) p4 += (pct[i] || 0);
            bigV = (item.o400c > 0 && p4 > 0) ? Math.round(item.o400c * (ps / p4)) : 0;
            bigEst = true;
          }}
          if (smallK === 10 && item.u10c > 0) {{ smallV = item.u10c; smallEst = Boolean(item.est); }}
          else {{
            const th = item.th || 0;
            const nonBig = Math.max(0, th - (item.o200c || 0));
            smallV = th > 0 ? Math.round(nonBig * (0.94 + (se / 11) * 0.06)) : 0;
            smallEst = true;
          }}
        }}
      }}
      return {{ d: item.d, p: item.p, big: bigV, small: smallV, bigEst, smallEst }};
    }}

    function syncModalCtrlButtons() {{
      document.getElementById('mModePct').classList.toggle('active', modalMode === 'pct');
      document.getElementById('mModeCnt').classList.toggle('active', modalMode === 'cnt');
      document.querySelectorAll('#mBigBtns button').forEach(b => b.classList.toggle('active', Number(b.dataset.val) === modalBig));
      document.querySelectorAll('#mSmallBtns button').forEach(b => b.classList.toggle('active', Number(b.dataset.val) === modalSmall));
    }}

    function setModalTierMode(m) {{ modalMode = m; syncModalCtrlButtons(); renderModalTierView(); }}
    function setModalBig(v) {{ modalBig = v; syncModalCtrlButtons(); renderModalTierView(); }}
    function setModalSmall(v) {{ modalSmall = v; syncModalCtrlButtons(); renderModalTierView(); }}

    function renderModalTierView() {{
      const d = TDCC_DATA[modalSid];
      if (!d) return;
      const tiers = d.tiers || [];
      const rowsPct = tiers.map(t => calcTierRow(t, 'pct', modalBig, modalSmall));
      const rowsCnt = tiers.map(t => calcTierRow(t, 'cnt', modalBig, modalSmall));
      const activeRows = modalMode === 'pct' ? rowsPct : rowsCnt;

      // Update KPI cards dynamically for selected tier
      document.getElementById('mBigTitle').textContent = '🔴 【主力大戶 (>' + modalBig + '張)】 鎖碼看板';
      document.getElementById('mSmallTitle').textContent = '🟢 【散戶 (<' + modalSmall + '張)】 浮額看板';
      document.getElementById('mBigMetricLbl').textContent = modalMode === 'pct' ? '持股比例' : '目前人數';
      document.getElementById('mSmallMetricLbl').textContent = modalMode === 'pct' ? '持股比例' : '目前人數';

      if (rowsPct.length) {{
        const lastP = rowsPct[rowsPct.length - 1];
        const prevP = rowsPct.length >= 2 ? rowsPct[rowsPct.length - 2] : lastP;
        const w4P = rowsPct.length >= 5 ? rowsPct[rowsPct.length - 5] : rowsPct[0];
        const lastC = rowsCnt[rowsCnt.length - 1];
        const prevC = rowsCnt.length >= 2 ? rowsCnt[rowsCnt.length - 2] : lastC;
        const w4C = rowsCnt.length >= 5 ? rowsCnt[rowsCnt.length - 5] : rowsCnt[0];

        const b1 = modalMode === 'pct' ? (lastP.big - prevP.big) : (lastC.big - prevC.big);
        const s1 = modalMode === 'pct' ? (lastP.small - prevP.small) : (lastC.small - prevC.small);
        const b4 = modalMode === 'pct' ? (lastP.big - w4P.big) : (lastC.big - w4C.big);
        const s4 = modalMode === 'pct' ? (lastP.small - w4P.small) : (lastC.small - w4C.small);
        const unit = modalMode === 'pct' ? '%' : '人';
        const fNum = v => modalMode === 'pct' ? v.toFixed(2) + '%' : Math.round(v).toLocaleString() + ' 人';
        const fDiff = v => (v > 0 ? '+' : '') + (modalMode === 'pct' ? v.toFixed(2) + '%' : Math.round(v).toLocaleString() + unit);

        document.getElementById('mO200Diff').innerHTML = '週增減 <b style="color:' + (b1 >= 0 ? '#d93025' : '#059669') + '">' + fDiff(b1) + '</b>';
        document.getElementById('mO200Pct').textContent = fNum(modalMode === 'pct' ? lastP.big : lastC.big);
        document.getElementById('mO200Cnt').innerHTML = lastC.big.toLocaleString() + ' <small style="font-size:0.74rem;color:' + ((lastC.big - prevC.big) >= 0 ? '#2563eb' : '#d93025') + '">(' + ((lastC.big - prevC.big) >= 0 ? '+' : '') + (lastC.big - prevC.big).toLocaleString() + ')</small>';
        document.getElementById('mO200W4').innerHTML = '<span style="color:' + (b4 >= 0 ? '#d93025' : '#059669') + '">' + fDiff(b4) + '</span>';

        document.getElementById('mU10Diff').innerHTML = '週增減 <b style="color:' + (s1 <= 0 ? '#059669' : '#d93025') + '">' + fDiff(s1) + '</b>';
        document.getElementById('mU10Pct').textContent = fNum(modalMode === 'pct' ? lastP.small : lastC.small);
        document.getElementById('mU10Cnt').innerHTML = lastC.small.toLocaleString() + ' <small style="font-size:0.74rem;color:' + ((lastC.small - prevC.small) > 0 ? '#d93025' : '#059669') + '">(' + ((lastC.small - prevC.small) >= 0 ? '+' : '') + (lastC.small - prevC.small).toLocaleString() + ')</small>';
        document.getElementById('mU10W4').innerHTML = '<span style="color:' + (s4 <= 0 ? '#059669' : '#d93025') + '">' + fDiff(s4) + '</span>';
      }}

      // Render 6-bucket 4W tier deltas
      const dBox = document.getElementById('mTierDeltas');
      const deltas = d.tier_deltas_4w || [];
      if (dBox) {{
        if (deltas.length) {{
          dBox.innerHTML = deltas.map(it => {{
            const c = it.delta_4w > 0 ? '#dc2626' : (it.delta_4w < 0 ? '#16a34a' : '#64748b');
            const bg = it.delta_4w > 0 ? '#fef2f2' : (it.delta_4w < 0 ? '#ecfdf5' : '#f1f5f9');
            return '<div class="tdelta-cell" style="background:' + bg + ';"><div style="color:#475569;font-weight:600;">' + it.label + '</div><div style="font-weight:800;color:' + c + ';">' + (it.delta_4w > 0 ? '+' : '') + it.delta_4w.toFixed(2) + '%</div><div style="font-size:0.65rem;color:#64748b;">現 ' + it.now_pct.toFixed(1) + '%</div></div>';
          }}).join('');
        }} else {{
          dBox.innerHTML = '<div style="grid-column:1/-1;font-size:0.74rem;color:#94a3b8;">暫無 15 級距明細資料</div>';
        }}
      }}

      // Render 12-week breakdown table (newest first)
      const uLbl = modalMode === 'pct' ? '(%)' : '(人)';
      document.getElementById('mtBig').textContent = '大戶>' + modalBig + uLbl;
      document.getElementById('mtBigD').textContent = '大戶增減' + uLbl;
      document.getElementById('mtSmall').textContent = '散戶<' + modalSmall + uLbl;
      document.getElementById('mtSmallD').textContent = '散戶增減' + uLbl;
      const estTag = '<sup style="color:#d97706;font-weight:700;margin-left:2px;">估</sup>';
      let hasEst = false;
      const tb = document.getElementById('mTierTbody');
      if (tb) {{
        const startIdx = Math.max(0, activeRows.length - 12);
        let h = '';
        for (let i = activeRows.length - 1; i >= startIdx; i--) {{
          const cur = activeRows[i];
          const prev = i > 0 ? activeRows[i - 1] : cur;
          const bd = cur.big - prev.big;
          const sd = cur.small - prev.small;
          if (modalMode === 'cnt' && (cur.bigEst || cur.smallEst)) hasEst = true;
          const fV = v => modalMode === 'pct' ? v.toFixed(2) : Math.round(v).toLocaleString();
          const fD = v => (v > 0 ? '+' : '') + (modalMode === 'pct' ? v.toFixed(2) : Math.round(v).toLocaleString());
          h += '<tr><td>' + cur.d.slice(5) + '</td><td><b>' + fV(cur.big) + '</b>' + (modalMode === 'cnt' && cur.bigEst ? estTag : '') + '</td><td style="color:' + (bd > 0 ? '#dc2626' : (bd < 0 ? '#16a34a' : '#64748b')) + '">' + (i === 0 ? '—' : fD(bd)) + '</td><td><b>' + fV(cur.small) + '</b>' + (modalMode === 'cnt' && cur.smallEst ? estTag : '') + '</td><td style="color:' + (sd > 0 ? '#dc2626' : (sd < 0 ? '#16a34a' : '#64748b')) + '">' + (i === 0 ? '—' : fD(sd)) + '</td><td>' + (cur.p ? cur.p : '—') + '</td></tr>';
        }}
        tb.innerHTML = h;
      }}
      const estEl = document.getElementById('mEstNote');
      if (estEl) estEl.style.display = hasEst ? 'block' : 'none';

      // Render ECharts chart
      const dom = document.getElementById('tdccChartCanvas');
      if (!dom || typeof echarts === 'undefined') {{
        if (dom) dom.innerHTML = '<div style="padding:40px;text-align:center;color:#64748b;">⚠️ ECharts 圖表元件未載入，請確認網路連線。</div>';
        return;
      }}
      if (tdccChartInstance) tdccChartInstance.dispose();
      tdccChartInstance = echarts.init(dom);
      const dates = activeRows.map(r => r.d);
      const bArr = activeRows.map(r => r.big);
      const sArr = activeRows.map(r => r.small);
      const pArr = activeRows.map(r => r.p);
      const bName = '>' + modalBig + '張大戶' + (modalMode === 'pct' ? '(%)' : '(人)');
      const sName = '<' + modalSmall + '張散戶' + (modalMode === 'pct' ? '(%)' : '(人)');
      tdccChartInstance.setOption({{
        backgroundColor: 'transparent',
        animationDuration: 350,
        tooltip: {{ trigger: 'axis', backgroundColor: 'rgba(15,23,42,0.94)', borderColor: '#334155', textStyle: {{ color: '#f8fafc', fontSize: 12 }} }},
        legend: {{ data: [bName, sName, '週收盤價'], top: 0, textStyle: {{ color: '#475569', fontSize: 11.5 }} }},
        grid: {{ left: '5%', right: '5%', bottom: '6%', top: '16%', containLabel: true }},
        xAxis: {{ type: 'category', data: dates, axisLine: {{ lineStyle: {{ color: '#cbd5e1' }} }}, axisLabel: {{ color: '#64748b', fontSize: 10.5 }} }},
        yAxis: [
          {{ type: 'value', name: modalMode === 'pct' ? '大戶(%)' : '大戶(人)', scale: true, position: 'left', axisLabel: {{ color: '#dc2626', fontSize: 10.5 }}, axisLine: {{ show: true, lineStyle: {{ color: '#dc2626' }} }}, splitLine: {{ lineStyle: {{ color: '#f1f5f9' }} }} }},
          {{ type: 'value', name: modalMode === 'pct' ? '散戶(%)' : '散戶(人)', scale: true, position: 'right', axisLabel: {{ color: '#16a34a', fontSize: 10.5 }}, axisLine: {{ show: true, lineStyle: {{ color: '#16a34a' }} }}, splitLine: {{ show: false }} }},
          {{ type: 'value', name: '收盤價', scale: true, show: false }}
        ],
        series: [
          {{ name: bName, type: 'line', yAxisIndex: 0, smooth: true, symbol: 'circle', symbolSize: 5, lineStyle: {{ width: 2.6, color: '#dc2626' }}, itemStyle: {{ color: '#dc2626' }}, data: bArr }},
          {{ name: sName, type: 'line', yAxisIndex: 1, smooth: true, symbol: 'rect', symbolSize: 5, lineStyle: {{ width: 2.2, color: '#16a34a', type: 'dashed' }}, itemStyle: {{ color: '#16a34a' }}, data: sArr }},
          {{ name: '週收盤價', type: 'line', yAxisIndex: 2, smooth: true, symbol: 'none', lineStyle: {{ width: 2, color: '#2563eb', type: 'dashed' }}, itemStyle: {{ color: '#2563eb' }}, data: pArr }}
        ]
      }});
      tdccChartInstance.resize();
    }}

    function openTdccModal(sid) {{
      const d = TDCC_DATA[sid];
      if (!d) return;
      modalSid = sid;
      modalMode = 'pct';
      modalBig = Number(d.major_threshold || 200);
      modalSmall = Number(d.retail_threshold || 200);
      syncModalCtrlButtons();

      const mTitleEl = document.getElementById('mTitle');
      mTitleEl.textContent = '';
      const mLink = document.createElement('a');
      mLink.className = 'stk-link';
      mLink.href = 'https://histock.tw/stock/' + encodeURIComponent(d.sid);
      mLink.target = '_blank';
      mLink.rel = 'noopener noreferrer';
      mLink.textContent = d.sid + ' ' + d.name + ' ↗';
      mTitleEl.appendChild(mLink);
      mTitleEl.appendChild(document.createTextNode('｜大戶 ✕ 散戶等市值級距分析'));
      const costTxt = d.avg_cost ? ('｜神算均價 ' + d.avg_cost.toFixed(1) + '元') : '';
      const bandTxt = d.price_band_label ? ('｜⚡' + d.price_band_label + '（預設 >' + modalBig + '/<' + modalSmall + '張）') : '';
      document.getElementById('mSub').textContent = '股本 ' + d.cap_yi.toFixed(1) + '億｜基準週 ' + d.week_date + '｜收盤 ' + d.price.toFixed(1) + '元' + costTxt + bandTxt;

      const banner = document.getElementById('mBanner');
      banner.className = 'disp-banner ' + (d.banner_cls || 'neutral');
      banner.innerHTML = '<span>' + d.banner_icon + '</span><div><strong>' + d.banner_title + '</strong>：' + d.banner_desc + '</div>';

      document.getElementById('tdccModal').classList.add('open');
      setTimeout(renderModalTierView, 40);
    }}

    function closeTdccModal() {{
      document.getElementById('tdccModal').classList.remove('open');
    }}

    document.addEventListener('keydown', function(e) {{ if (e.key === 'Escape') closeTdccModal(); }});
    window.addEventListener('resize', function() {{ if (tdccChartInstance) tdccChartInstance.resize(); }});
    applyFilters();
  </script>
</body>
</html>"""


def main():
    parser = argparse.ArgumentParser(description="Strategy 3 Elite Broker Reverse Radar Daily Report")
    parser.add_argument("--date", default="", help="Target trade date YYYY-MM-DD (default: latest)")
    args = parser.parse_args()

    anchor = args.date.strip()
    if anchor and len(anchor) == 8 and anchor.isdigit():
        anchor = f"{anchor[:4]}-{anchor[4:6]}-{anchor[6:8]}"
    if not anchor:
        anchor = fetch_latest_trade_date("9933") or datetime.datetime.now(TW_TZ).strftime("%Y-%m-%d")

    # Fetch 0050 20MA market regime filter first so 10D window uses exact trading days (holiday-safe)
    market_regime = fetch_market_regime_0050(anchor)
    market_regime_public = {k: v for k, v in market_regime.items() if not k.startswith("_")}
    start_10d = resolve_trading_window_start(
        anchor,
        trading_days=10,
        market_dates=market_regime.get("_trade_dates"),
        db_path=ROOT / "data" / "chips.db",
    )

    reg = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    brokers_meta = reg["brokers"]
    watchlist_ids = load_watchlist_ids()
    print(f"[INFO] 策略三反向掃描開始｜基準日={anchor}｜區間10D={start_10d}..{anchor}｜分點數={len(brokers_meta)}")

    master = fetch_market_master(anchor_date=anchor)
    print(f"[INFO] 已載入上市櫃一般股主檔：{len(master)} 檔")

    per_broker_1d: Dict[str, List[Dict[str, Any]]] = {}
    per_broker_10d: Dict[str, List[Dict[str, Any]]] = {}
    today_1d_tot: Dict[str, float] = {}

    def _attach_lots(rows: List[Dict[str, Any]], lots_map: Dict[str, Dict[str, float]]) -> int:
        matched = 0
        for r in rows:
            sid = r["sid"]
            lm = lots_map.get(sid)
            ref_p = float(master.get(sid, {}).get("price") or 0.0)
            if lm:
                bl = float(lm.get("buy_lots") or 0.0)
                sl = float(lm.get("sell_lots") or 0.0)
                bcost = round((r["buy_wan"] * 10.0) / bl, 1) if bl > 0 else None
                scost = round((r["sell_wan"] * 10.0) / sl, 1) if sl > 0 else None
                r["buy_lots"] = bl if _is_sane_cost(bcost, ref_p) else 0.0
                r["sell_lots"] = sl if _is_sane_cost(scost, ref_p) else 0.0
                r["buy_cost"] = bcost if _is_sane_cost(bcost, ref_p) else None
                r["sell_cost"] = scost if _is_sane_cost(scost, ref_p) else None
                if r["buy_cost"] is not None or r["sell_cost"] is not None:
                    matched += 1
            else:
                r["buy_lots"] = 0.0
                r["sell_lots"] = 0.0
                r["buy_cost"] = None
                r["sell_cost"] = None
        return matched

    for bm in brokers_meta:
        bn, bhid, bc = bm["broker_name"], bm["bhid"], bm["b_code"]
        time.sleep(0.15)
        r1 = fetch_zgb0(bhid, bc, anchor, anchor, master)
        time.sleep(0.15)
        l1 = fetch_zgb0_lots(bhid, bc, anchor, anchor, master)
        time.sleep(0.15)
        r10 = fetch_zgb0(bhid, bc, start_10d, anchor, master)
        time.sleep(0.15)
        l10 = fetch_zgb0_lots(bhid, bc, start_10d, anchor, master)
        m1 = _attach_lots(r1, l1)
        m10 = _attach_lots(r10, l10)
        per_broker_1d[bn] = r1
        per_broker_10d[bn] = r10
        for row in r1:
            today_1d_tot[row["sid"]] = today_1d_tot.get(row["sid"], 0.0) + row["net_wan"]
        print(f"  ✓ {bn:10s} | 1D={len(r1):2d}(均價{m1:2d}) | 10D={len(r10):2d}(均價{m10:2d})")

    small_10d, large_10d, sells_10d = aggregate_signals(per_broker_10d, master, watchlist_ids, today_1d_map=today_1d_tot)
    small_1d, _, sells_1d = aggregate_signals(per_broker_1d, master, watchlist_ids, today_1d_map=today_1d_tot)

    # Fallback yfinance VWAP for expanded pre-resort buffer still missing exact c=E lots
    miss_10d = [x for x in (small_10d[:30] + large_10d[:25] + sells_10d[:20]) if x.get("avg_cost") is None]
    miss_1d = [x for x in (small_1d[:20] + sells_1d[:15]) if x.get("avg_cost") is None]
    fb_10d = fetch_fallback_vwap_map(miss_10d, anchor, is_1d=False)
    fb_1d = fetch_fallback_vwap_map(miss_1d, anchor, is_1d=True)
    if fb_10d or fb_1d:
        print(f"[INFO] yfinance VWAP 補齊缺漏均價：10D={len(fb_10d)} 檔｜1D={len(fb_1d)} 檔")
    apply_cost_and_advice(small_10d, is_buy=True, fallback_vwap=fb_10d, fallback_label="區間估")
    apply_cost_and_advice(large_10d, is_buy=True, fallback_vwap=fb_10d, fallback_label="區間估")
    apply_cost_and_advice(sells_10d, is_buy=False, fallback_vwap=fb_10d, fallback_label="區間估")
    apply_cost_and_advice(small_1d, is_buy=True, fallback_vwap=fb_1d, fallback_label="當日估")
    apply_cost_and_advice(sells_1d, is_buy=False, fallback_vwap=fb_1d, fallback_label="當日估")

    # Enrich expanded pre-resort buffer with TDCC chip protection & 4-axis chart payload
    displayed_all = small_10d[:30] + small_1d[:20] + sells_10d[:20] + sells_1d[:15] + large_10d[:25]
    tdcc_summary_map, tdcc_chart_payload = enrich_tdcc_and_charts(displayed_all, anchor)
    apply_tdcc_to_items(small_10d, tdcc_summary_map, is_buy=True, resort=True)
    apply_tdcc_to_items(large_10d, tdcc_summary_map, is_buy=True, resort=True)
    apply_tdcc_to_items(sells_10d, tdcc_summary_map, is_buy=False, resort=False)
    apply_tdcc_to_items(small_1d, tdcc_summary_map, is_buy=True, resort=True)
    apply_tdcc_to_items(sells_1d, tdcc_summary_map, is_buy=False, resort=False)

    if market_regime_public.get("available"):
        status_txt = "站上20MA(多頭)" if market_regime_public["is_bull"] else "跌破20MA(警戒)"
        print(f"[INFO] 0050 大盤濾網：收盤 {market_regime_public['close']} vs 20MA {market_regime_public['ma20']}（{market_regime_public['bias20']:+.2f}%）→ {status_txt}")

    champion_3c = build_champion_3c(small_10d, small_1d, large_10d)
    enrich_champion_margin_signals(champion_3c, [small_10d, small_1d, large_10d], max_stocks=25)
    enrich_items_chip_events([champion_3c, small_10d, small_1d, sells_10d, sells_1d, large_10d], anchor_date=anchor)
    enrich_champion_steady_range(champion_3c, max_fetch=12)
    apply_chip_event_guardrails([small_10d, small_1d, large_10d], champion_3c=champion_3c)

    expected_tdcc_week = ""
    try:
        from src.db import ChipDatabase
        expected_tdcc_week = ChipDatabase.get_expected_tdcc_release_date()
    except Exception:
        pass
    rendered_items = champion_3c + small_10d[:18] + small_1d[:12] + sells_10d[:15] + sells_1d[:10] + large_10d[:15]
    data_quality = inspect_report_data_quality(
        anchor,
        master,
        rendered_items,
        expected_tdcc_week=expected_tdcc_week,
        market_regime=market_regime_public,
    )
    if data_quality["ok"] and not data_quality["notices"]:
        print(f"[DATA_GATE] PASS｜顯示標的 {data_quality['stats']['displayed_unique']} 檔｜CB來源={data_quality['stats']['cb_source']}({data_quality['stats']['cb_issuer_cnt']}家)｜集保應發布週={expected_tdcc_week or '未定'}")
    else:
        for msg in data_quality["warnings"]:
            print(f"[DATA_GATE] WARN: {msg}")
        for msg in data_quality["notices"]:
            print(f"[DATA_GATE] INFO: {msg}")

    rendered_sids = {str(x.get("sid") or "") for x in rendered_items if x.get("sid")}
    tdcc_chart_payload_trimmed = {k: v for k, v in tdcc_chart_payload.items() if k in rendered_sids}

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    ymd = anchor.replace("-", "")
    html_name = f"elite_broker_daily_{ymd}.html"
    html_path = OUT_DIR / html_name
    html_content = build_html_report(
        anchor, brokers_meta, small_10d, large_10d, sells_10d, small_1d, sells_1d,
        per_broker_1d, per_broker_10d, master,
        tdcc_chart_payload=tdcc_chart_payload_trimmed,
        market_regime=market_regime_public,
        data_quality=data_quality,
        champion_3c=champion_3c,
    )
    html_path.write_text(html_content, encoding="utf-8")

    summary = {
        "trade_date": anchor,
        "report_href": f"reports/elite_radar/{html_name}",
        "broker_count": len(brokers_meta),
        "market_regime_0050": market_regime_public,
        "data_quality": data_quality,
        "champion_3c": champion_3c[:10],
        "top_smallcap_buys": small_10d[:5],
        "top_1d_buys": small_1d[:5],
        "top_sells": sells_10d[:5],
        "top_1d_sells": sells_1d[:5],
    }
    (OUT_DIR / "latest_elite_radar.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # Zero-lookahead daily snapshot for monthly calibration & forward scoreboard
    def _compact_item(x: Dict[str, Any], include_wl: bool = False) -> Dict[str, Any]:
        item = {
            "sid": x["sid"],
            "name": x["name"],
            "mkt": x["mkt"],
            "cap_yi": x["cap_yi"],
            "price": x["price"],
            "cb_label": x["cb_label"],
            "net_wan": x["net_wan"],
            "purity": x["purity"],
            "broker_count": x["broker_count"],
            "avg_cost": x.get("avg_cost"),
            "cost_source": x.get("cost_source"),
            "cost_gap_pct": x.get("cost_gap_pct"),
            "action_label": x.get("action_label"),
            "action_tone": x.get("action_tone"),
            "action_reason": x.get("action_reason"),
            "tdcc_label": x.get("tdcc_label"),
            "tdcc_tone": x.get("tdcc_tone"),
            "o200_ratio": x.get("o200_ratio"),
            "o200_4w": x.get("o200_4w"),
            "o200_pos": x.get("o200_pos"),
            "u10_ratio": x.get("u10_ratio"),
            "u10_4w": x.get("u10_4w"),
            "u10_cnt_pos": x.get("u10_cnt_pos"),
            "u10_cnt_4w_pct": x.get("u10_cnt_4w_pct"),
            "brokers": x["brokers"],
        }
        if include_wl:
            item["in_watchlist"] = bool(x.get("in_watchlist"))
        return item

    per_broker_summary: Dict[str, Dict[str, Any]] = {}
    for bm in brokers_meta:
        bn = bm["broker_name"]
        r1 = per_broker_1d.get(bn, [])
        r10 = per_broker_10d.get(bn, [])
        b10 = [r for r in r10 if r["net_wan"] > 0]
        s10 = [r for r in r10 if r["net_wan"] < 0]
        b1 = sorted([r for r in r1 if r["net_wan"] > 0], key=lambda r: -r["net_wan"])[:5]
        s1 = sorted([r for r in r1 if r["net_wan"] < 0], key=lambda r: r["net_wan"])[:5]
        per_broker_summary[bn] = {
            "cnt_1d": len(r1),
            "cnt_10d": len(r10),
            "avg_buy_purity_10d": round(sum(r["buy_purity"] for r in b10) / len(b10), 1) if b10 else None,
            "avg_sell_purity_10d": round(sum(r["sell_purity"] for r in s10) / len(s10), 1) if s10 else None,
            "top_1d_buys": [
                {
                    "sid": r["sid"],
                    "price": master.get(r["sid"], {}).get("price", 0.0),
                    "net_wan": r["net_wan"],
                    "buy_purity": r["buy_purity"],
                }
                for r in b1
            ],
            "top_1d_sells": [
                {
                    "sid": r["sid"],
                    "price": master.get(r["sid"], {}).get("price", 0.0),
                    "net_wan": r["net_wan"],
                    "sell_purity": r["sell_purity"],
                }
                for r in s1
            ],
        }

    history_dir = OUT_DIR / "history"
    history_dir.mkdir(parents=True, exist_ok=True)
    snapshot = {
        "trade_date": anchor,
        "broker_count": len(brokers_meta),
        "smallcap_buys": [_compact_item(x) for x in small_10d[:15]],
        "strike_1d_buys": [_compact_item(x) for x in small_1d[:10]],
        "sell_warnings": [_compact_item(x, include_wl=True) for x in sells_10d[:12]],
        "per_broker_summary": per_broker_summary,
    }
    snap_path = history_dir / f"elite_radar_{ymd}.json"
    snap_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[DONE] 已留存前瞻快照：{snap_path}")
    print(f"[DONE] 已產出日報：{html_path} ({len(html_content):,} chars)")
    print(f"=== 👑 3C 黃金首選（共 {len(champion_3c)} 檔）===")
    for x in champion_3c[:8]:
        print(f"  {x['sid']} {x['name']:6s} [{x['signal_src']}] 股本{x['cap_yi']:5.1f}億 | {x.get('tdcc_label','—')} | 均{x.get('avg_cost') or '—'} | {x['action_label']} | {x['action_reason']}")
    print("=== Top 6 小股本(≤35億) 10D 重押（已按籌碼保護加權）===")
    for x in small_10d[:6]:
        print(f"  {x['sid']} {x['name']:6s} 股本{x['cap_yi']:4.1f}億 | {x.get('tdcc_label','—')} 大戶{x.get('o200_ratio') or '—'}%({x.get('o200_4w') if x.get('o200_4w') is not None else '—'}%) | 均{x.get('avg_cost') or '—'} | {x['action_label']} | {x['action_reason']}")
    print("=== Top 6 單日突襲買超(1D) ===")
    for x in small_1d[:6]:
        print(f"  {x['sid']} {x['name']:6s} 股本{x['cap_yi']:4.1f}億 | {x.get('tdcc_label','—')} 大戶{x.get('o200_ratio') or '—'}%({x.get('o200_4w') if x.get('o200_4w') is not None else '—'}%) | 均{x.get('avg_cost') or '—'} | {x['action_label']} | {x['action_reason']}")
    print("=== Top 5 賣超警戒(10D, 自選優先) ===")
    for x in sells_10d[:5]:
        print(f"  {x['sid']} {x['name']:6s} 股本{x['cap_yi']:4.1f}億 | {x.get('tdcc_label','—')} | 賣均{x.get('avg_cost') or '—'} | {x['action_label']} | {x['action_reason']}")


if __name__ == "__main__":
    main()
