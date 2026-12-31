"""
Cloud & Local Intraday LINE Alert Runner
======================================
Supports premarket (08:30), intraday (09:30~12:30), and postclose (13:32) slots:
- Checks TWSE official holiday schedule (premarket) or live trading day (intraday/postclose)
- Fetches TWSE MIS + Yahoo Finance quotes, 5/20/60MA, US overnight indices (premarket),
  and Google News TW RSS headlines
- Summarizes actionable advice via Gemini 2.5 Flash (with deterministic fallback)
- Pushes mobile-friendly plain text via `src.line_notifier.send_line_push`
"""

import argparse
import datetime
import email.utils
import html
import json
import os
import re
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import requests

_PROJECT_ROOT = str(Path(__file__).resolve().parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from src.line_notifier import send_line_flex, send_line_push
from src.picks_io import resolve_key_dir

TW_TZ = datetime.timezone(datetime.timedelta(hours=8))
ONLINE_REPORT_URL = "https://jonathancckao.github.io/TWSE_Chip_Analysis/"
DEFAULT_PORTFOLIO_PATH = resolve_key_dir() / "portfolio_config.json"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
US_OVERNIGHT_SYMBOLS = [
    ("^SOX", "費半"),
    ("^IXIC", "那斯達克"),
    ("^GSPC", "標普500"),
    ("TSM", "台積電ADR"),
]
BADGE_TONE_STYLES: Dict[str, Dict[str, str]] = {
    "hot": {"bg": "#D93025", "fg": "#FFFFFF"},
    "danger": {"bg": "#B91C1C", "fg": "#FFFFFF"},
    "warn": {"bg": "#EA580C", "fg": "#FFFFFF"},
    "buy": {"bg": "#2563EB", "fg": "#FFFFFF"},
    "info": {"bg": "#0284C7", "fg": "#FFFFFF"},
    "neutral": {"bg": "#E5E7EB", "fg": "#374151"},
}


def resolve_slot(now_tw: datetime.datetime, slot_arg: str) -> str:
    """Resolve effective slot ('premarket', 'intraday', or 'postclose')."""
    if slot_arg in ("premarket", "intraday", "postclose"):
        return slot_arg
    hm = now_tw.hour * 60 + now_tw.minute
    if hm < 9 * 60:
        return "premarket"
    if hm >= 13 * 60 + 30:
        return "postclose"
    return "intraday"


def load_portfolio_config() -> List[Dict[str, Any]]:
    """
    Load personal positions with priority:
      1. Private Google Drive `_private_portfolio/portfolio_config.json` (live cloud auto-sync)
      2. Local `Key_No_Release/portfolio_config.json`
      3. `PORTFOLIO_JSON` env variable (fallback secret)
      4. Default 4-stock watch list (explicit warning)
    """
    has_gdrive_creds = bool(
        (os.environ.get("GDRIVE_REFRESH_TOKEN") and os.environ.get("GDRIVE_CLIENT_ID") and os.environ.get("GDRIVE_CLIENT_SECRET"))
        or os.environ.get("GDRIVE_SERVICE_ACCOUNT_KEY")
        or (resolve_key_dir() / "gdrive_user_token.json").exists()
    )
    if has_gdrive_creds:
        try:
            from src.gdrive_sync import GoogleDriveSync
            gd = GoogleDriveSync()
            if gd.service:
                cloud_data = gd.download_json_content("portfolio_config.json", folder_name="_private_portfolio")
                if isinstance(cloud_data, list) and cloud_data:
                    print(f"[INFO] ☁️ 已自私密 Google Drive 載入最新持倉設定 ({len(cloud_data)} 檔)")
                    return cloud_data
                print("[WARN] 私密 Google Drive 尚無有效 portfolio_config.json，改讀本地／Secret 備援。")
        except Exception as exc:
            print(f"[WARN] 私密 Google Drive 載入持倉失敗，改讀本地／Secret 備援: {exc}")

    if DEFAULT_PORTFOLIO_PATH.exists():
        try:
            data = json.loads(DEFAULT_PORTFOLIO_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list) and data:
                return data
        except Exception as exc:
            print(f"[ERROR] 讀取 {DEFAULT_PORTFOLIO_PATH} 失敗: {exc}")

    raw_env = (os.environ.get("PORTFOLIO_JSON") or "").strip()
    if raw_env:
        try:
            data = json.loads(raw_env)
            if isinstance(data, list) and data:
                return data
        except Exception as exc:
            print(f"[WARN] PORTFOLIO_JSON 解析失敗: {exc}")

    print("[ERROR] ⚠️ 未載入有效 Google Drive / 本地 portfolio_config.json / PORTFOLIO_JSON，退回預設 4 檔觀察清單（不含真實持倉損益）！")
    return [
        {"stock_id": "9933", "name": "中鼎", "role": "watch_buy", "note": "觀察支撐與季線表現"},
        {"stock_id": "2618", "name": "長榮航", "role": "watch_buy", "note": "觀察月線與ETF調整期表現"},
        {"stock_id": "2301", "name": "光寶科", "role": "watch_buy", "note": "觀察月線反壓與量能"},
        {"stock_id": "6782", "name": "視陽", "role": "watch_buy", "note": "觀察5MA與月線切入時機"},
    ]


def is_twse_official_holiday(today_tw: datetime.date) -> bool:
    """Check TWSE official holidaySchedule for premarket skip before 09:00 open."""
    if today_tw.weekday() >= 5:
        return True
    url = f"https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?date={today_tw.year}0101&response=json"
    try:
        r = requests.get(url, headers=HEADERS, timeout=5)
        if r.status_code != 200:
            return False
        today_iso = today_tw.isoformat()
        for row in r.json().get("data", []):
            if not row or str(row[0]).strip() != today_iso:
                continue
            name = str(row[1]) if len(row) > 1 else ""
            desc = str(row[2]) if len(row) > 2 else ""
            if "開始交易" in name or "最後交易日" in name:
                return False
            combined = f"{name} {desc}"
            if any(k in combined for k in ("放假", "無交易", "休市", "補假")):
                return True
    except Exception as exc:
        print(f"[WARN] 查詢 TWSE holidaySchedule 略過: {exc}")
    return False


def _parse_taipei_suspension_from_html(
    html_text: str, today_tw: datetime.date
) -> Optional[str]:
    """Parse DGPA nds.html and return Taipei's today work-suspension clause if closed."""
    if not html_text or "無停班停課訊息" in html_text:
        return None

    m_tbody = re.search(
        r"<tbody[^>]*class=[\"']?Table_Body[\"']?[^>]*>(.*?)</tbody>",
        html_text,
        flags=re.I | re.S,
    )
    body = m_tbody.group(1) if m_tbody else html_text

    today_slash = f"{today_tw.month}/{today_tw.day}"
    today_zh = f"{today_tw.month}月{today_tw.day}日"

    for tr in re.findall(r"<tr\b[^>]*>(.*?)</tr>", body, flags=re.I | re.S):
        tds = re.findall(r"<td\b[^>]*>(.*?)</td>", tr, flags=re.I | re.S)
        if len(tds) < 2:
            continue
        city = html.unescape(re.sub(r"<[^>]+>", " ", tds[0])).strip()
        if "臺北市" not in city and "台北市" not in city:
            continue

        raw_status = re.sub(r"<br\s*/?>|</p>", "\n", tds[1], flags=re.I)
        status_text = html.unescape(re.sub(r"<[^>]+>", " ", raw_status))
        for clause in re.split(r"[。\n]+", status_text):
            c = re.sub(r"\s+", " ", clause).strip()
            if not c or "停止上班" not in c:
                continue
            if "照常上班" in c or "尚未列入" in c:
                continue
            if any(
                ev in c
                for ev in (
                    "晚上停止上班",
                    "晚間停止上班",
                    "今晚停止上班",
                    "18:00起停止上班",
                    "18時起停止上班",
                )
            ):
                continue
            if ("明天" in c or "明日" in c) and (today_slash not in c and today_zh not in c):
                continue
            return c
    return None


def check_taipei_typhoon_closure(today_tw: datetime.date) -> Optional[str]:
    """Query DGPA natural disaster work-suspension page for Taipei City."""
    url = "https://www.dgpa.gov.tw/typh/daily/nds.html"
    try:
        r = requests.get(url, headers=HEADERS, timeout=6)
        if r.status_code != 200:
            return None
        r.encoding = "utf-8"
        return _parse_taipei_suspension_from_html(r.text, today_tw)
    except Exception as exc:
        print(f"[WARN] 查詢行政院人事行政總處停班課略過: {exc}")
        return None


def fetch_yahoo_quote_and_mas(symbol: str) -> Optional[Dict[str, Any]]:
    """Fetch 3-month daily bars from Yahoo Finance to compute live/latest price & 5/20/60MA."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?range=3mo&interval=1d"
    try:
        r = requests.get(url, headers=HEADERS, timeout=10)
        if r.status_code != 200:
            return None
        res = r.json()["chart"]["result"][0]
        meta = res.get("meta", {})
        ts_list = res.get("timestamp", [])
        q = res["indicators"]["quote"][0]
        raw_closes = q.get("close", []) or []
        closes = [float(c) for c in raw_closes if c is not None]
        if not closes:
            return None

        reg_price = meta.get("regularMarketPrice")
        price = float(reg_price) if reg_price is not None else closes[-1]

        calc_closes = closes[:-1] + [price] if len(closes) >= 1 else [price]
        ma5 = sum(calc_closes[-5:]) / min(5, len(calc_closes))
        ma20 = sum(calc_closes[-20:]) / min(20, len(calc_closes))
        ma60 = sum(calc_closes[-60:]) / min(60, len(calc_closes))

        last_ts = meta.get("regularMarketTime") or (ts_list[-1] if ts_list else None)
        last_dt = (
            datetime.datetime.fromtimestamp(int(last_ts), tz=TW_TZ)
            if last_ts
            else None
        )

        last_open = q.get("open", [None])[-1]
        last_high = q.get("high", [None])[-1]
        last_low = q.get("low", [None])[-1]
        vols = [float(x) for x in (q.get("volume") or []) if x is not None]
        last_vol = vols[-1] if vols else 0.0
        today_bar_str = datetime.datetime.now(TW_TZ).strftime("%Y-%m-%d")
        last_bar_str = (
            datetime.datetime.fromtimestamp(int(ts_list[-1]), tz=TW_TZ).strftime("%Y-%m-%d")
            if ts_list else ""
        )
        if last_bar_str == today_bar_str and len(vols) >= 2:
            prev_vols = vols[-6:-1]
        else:
            prev_vols = vols[-5:]
        vol_ma5_prev = int((sum(prev_vols) / len(prev_vols)) // 1000) if prev_vols else 0
        prev_bar_close = closes[-2] if len(closes) >= 2 else price
        if len(raw_closes) >= 2 and raw_closes[-2] is None:
            meta_prev = meta.get("previousClose")
            if meta_prev is not None and float(meta_prev) > 0:
                prev_bar_close = float(meta_prev)
        prev_day_pct = round((closes[-2] - closes[-3]) / closes[-3] * 100, 2) if len(closes) >= 3 and closes[-3] else 0.0
        dated_bars: List[Tuple[str, float]] = []
        raw_highs = q.get("high", []) or []
        raw_lows = q.get("low", []) or []
        hist_h60: List[float] = []
        hist_l60: List[float] = []
        hist_c60: List[float] = []
        for t, h, lo, c in zip(ts_list, raw_highs, raw_lows, raw_closes):
            if c is None:
                continue
            bar_dt = datetime.datetime.fromtimestamp(int(t), tz=TW_TZ).strftime("%Y-%m-%d")
            dated_bars.append((bar_dt, float(c)))
            if h is not None and lo is not None and float(h) > 0 and float(lo) > 0 and float(c) > 0:
                hist_h60.append(float(h))
                hist_l60.append(float(lo))
                hist_c60.append(float(c))

        return {
            "symbol": symbol,
            "price": round(price, 2),
            "prev_close": round(prev_bar_close, 2),
            "prev_day_pct": prev_day_pct,
            "open": round(float(last_open), 2) if last_open is not None else None,
            "high": round(float(last_high), 2) if last_high is not None else None,
            "low": round(float(last_low), 2) if last_low is not None else None,
            "volume_lots": int(last_vol // 1000),
            "vol_ma5_prev": vol_ma5_prev,
            "ma5": round(ma5, 2),
            "ma20": round(ma20, 2),
            "ma60": round(ma60, 2),
            "trade_date": last_dt.strftime("%Y-%m-%d") if last_dt else "",
            "trade_time": last_dt.strftime("%H:%M") if last_dt else "",
            "_hist_bars": dated_bars[-65:],
            "_hist_highs_60d": hist_h60[-60:],
            "_hist_lows_60d": hist_l60[-60:],
            "_hist_closes_60d": hist_c60[-60:],
        }
    except Exception as exc:
        print(f"[WARN] Yahoo Finance {symbol} 失敗: {exc}")
        return None


def fetch_us_overnight_snapshot() -> List[Dict[str, Any]]:
    """Fetch latest US market closing quotes (SOX, NASDAQ, S&P500, TSM ADR) for premarket."""
    out: List[Dict[str, Any]] = []
    for sym, label in US_OVERNIGHT_SYMBOLS:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?range=5d&interval=1d"
        try:
            r = requests.get(url, headers=HEADERS, timeout=8)
            if r.status_code != 200:
                continue
            res = r.json()["chart"]["result"][0]
            closes = [float(c) for c in res["indicators"]["quote"][0].get("close", []) if c is not None]
            if len(closes) < 2:
                continue
            curr, prev = closes[-1], closes[-2]
            pct = (curr - prev) / prev * 100 if prev else 0.0
            out.append({"symbol": sym, "label": label, "price": round(curr, 2), "pct": round(pct, 2)})
        except Exception as exc:
            print(f"[WARN] 隔夜美股 {sym} 抓取失敗: {exc}")
    return out


def _parse_pos_float(val: Any) -> Optional[float]:
    try:
        v = float(str(val).replace(",", "").strip())
        return v if v > 0 else None
    except Exception:
        return None


def _first_book_price(raw: Any) -> Optional[float]:
    if not raw or not isinstance(raw, str):
        return None
    for part in raw.split("_"):
        v = _parse_pos_float(part)
        if v is not None:
            return v
    return None


def fetch_twse_mis_snapshot(stock_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    """Best-effort TWSE MIS snapshot with 1 retry and best bid/ask fallback parsing."""
    ch_parts: List[str] = []
    for sid in stock_ids:
        if sid == "t00":
            ch_parts.append("tse_t00.tw")
        else:
            ch_parts.append(f"tse_{sid}.tw")
            ch_parts.append(f"otc_{sid}.tw")
    channels = "|".join(ch_parts)
    url = f"https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch={channels}&json=1&delay=0"
    out: Dict[str, Dict[str, Any]] = {}
    for attempt in range(2):
        try:
            r = requests.get(url, headers=HEADERS, timeout=6)
            if r.status_code != 200:
                if attempt == 0:
                    time.sleep(0.4)
                    continue
                return out
            for item in r.json().get("msgArray", []):
                code = str(item.get("c", "")).strip()
                if not code:
                    continue

                def _num(val: Any) -> Optional[float]:
                    try:
                        if val in (None, "", "-"):
                            return None
                        f = float(str(val).replace(",", ""))
                        return f if f > 0 else None
                    except Exception:
                        return None

                z_val, o_val, y_val = _num(item.get("z")), _num(item.get("o")), _num(item.get("y"))
                b1_val = _first_book_price(item.get("b"))
                a1_val = _first_book_price(item.get("a"))
                if z_val is None and o_val is None and y_val is None and b1_val is None and a1_val is None:
                    continue
                prev = out.get(code)
                if prev is not None:
                    prev_score = (2 if prev.get("z") is not None else 0) + (1 if (prev.get("b1") or prev.get("y")) else 0)
                    curr_score = (2 if z_val is not None else 0) + (1 if (b1_val or y_val) else 0)
                    if curr_score < prev_score:
                        continue
                out[code] = {
                    "date": str(item.get("d", "")),
                    "time": str(item.get("t", "")),
                    "z": z_val,
                    "o": o_val,
                    "h": _num(item.get("h")),
                    "l": _num(item.get("l")),
                    "y": y_val,
                    "b1": b1_val,
                    "a1": a1_val,
                    "v": int(_num(item.get("v")) or 0),
                }
            return out
        except Exception as exc:
            if attempt == 0:
                time.sleep(0.4)
                continue
            print(f"[INFO] TWSE MIS 略過 ({exc})")
    return out


def fetch_cnyes_realtime_snapshot(stock_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    """Fetch zero-delay real-time TWSE/TPEx index & stock quotes from Anue (cnyes) API."""
    codes = ["TWS:TSE01:INDEX"] + [f"TWS:{sid}:STOCK" for sid in stock_ids if sid and sid != "t00"]
    url = "https://ws.api.cnyes.com/ws/api/v1/quote/quotes/" + ",".join(codes)
    out: Dict[str, Dict[str, Any]] = {}
    for attempt in range(2):
        try:
            r = requests.get(url, headers=HEADERS, timeout=6)
            if r.status_code != 200:
                if attempt == 0:
                    time.sleep(0.4)
                    continue
                return out
            for item in r.json().get("data", []):
                raw_code = str(item.get("200010") or "").strip()
                if not raw_code:
                    continue
                key = "t00" if raw_code == "TSE01" else raw_code
                price = _parse_pos_float(item.get("6"))
                prev_close = _parse_pos_float(item.get("21"))
                if price is None and prev_close is None:
                    continue
                ts_val = item.get("200007")
                date_str = ""
                time_str = ""
                if ts_val:
                    try:
                        dt = datetime.datetime.fromtimestamp(int(ts_val), tz=TW_TZ)
                        date_str = dt.strftime("%Y-%m-%d")
                        time_str = dt.strftime("%H:%M")
                    except Exception:
                        pass
                vol_lots = 0
                if key != "t00":
                    raw_vol = item.get("800001")
                    try:
                        vol_lots = int(float(str(raw_vol or 0).replace(",", "")))
                    except Exception:
                        vol_lots = 0
                out[key] = {
                    "date": date_str,
                    "time": time_str,
                    "price": round(price, 2) if price is not None else None,
                    "prev_close": round(prev_close, 2) if prev_close is not None else None,
                    "open": _parse_pos_float(item.get("19")),
                    "high": _parse_pos_float(item.get("12")),
                    "low": _parse_pos_float(item.get("13")),
                    "volume_lots": vol_lots,
                }
            return out
        except Exception as exc:
            if attempt == 0:
                time.sleep(0.4)
                continue
            print(f"[INFO] 鉅亨即時報價略過 ({exc})")
    return out


def _recompute_mas(
    hist_bars: List[Tuple[str, float]],
    today_iso: str,
    live_price: float,
    prev_close: float,
) -> Tuple[float, float, float]:
    """Recompute 5/20/60MA from prior daily closes + live_price (avoiding ex-div double counting)."""
    prior_dated = [(d, float(c)) for d, c in hist_bars if d < today_iso and c is not None]
    prior = [c for _, c in prior_dated]
    if prev_close > 0:
        if not prior_dated:
            prior.append(float(prev_close))
        else:
            last_d = prior_dated[-1][0]
            try:
                gap_days = (datetime.date.fromisoformat(today_iso) - datetime.date.fromisoformat(last_d)).days
            except Exception:
                gap_days = 1
            # Only append prev_close when Yahoo actually dropped T-1 bar (gap >= 4 days incl. weekends)
            # AND prev_close isn't already identical to the last bar (avoids holiday double-counting like 2027-01-04).
            if gap_days >= 4 and abs(prior_dated[-1][1] - float(prev_close)) > 0.01:
                prior.append(float(prev_close))
    calc = prior + [float(live_price)]
    ma5 = round(sum(calc[-5:]) / min(5, len(calc)), 2)
    ma20 = round(sum(calc[-20:]) / min(20, len(calc)), 2)
    ma60 = round(sum(calc[-60:]) / min(60, len(calc)), 2)
    return ma5, ma20, ma60


def apply_realtime_quote_to_stock(
    yf_data: Dict[str, Any],
    cnyes_q: Optional[Dict[str, Any]],
    mis_q: Optional[Dict[str, Any]],
    now_tw: datetime.datetime,
    slot: str,
) -> Dict[str, Any]:
    """Merge 3-tier quotes (MIS z -> cnyes -> MIS b1/a1 -> Yahoo delayed) & recompute MAs."""
    today_compact = now_tw.strftime("%Y%m%d")
    today_iso = now_tw.strftime("%Y-%m-%d")
    out = dict(yf_data)
    out["is_stale"] = False
    out["quote_source"] = "yahoo"

    mis_ok = bool(mis_q and mis_q.get("date") == today_compact)
    cnyes_ok = bool(cnyes_q and cnyes_q.get("date") == today_iso and (cnyes_q.get("price") or 0) > 0)

    if slot != "premarket":
        if mis_ok and mis_q.get("z") is not None:
            out["price"] = round(float(mis_q["z"]), 2)
            out["quote_source"] = "mis_z"
        elif cnyes_ok:
            out["price"] = round(float(cnyes_q["price"]), 2)
            out["quote_source"] = "cnyes"
        elif mis_ok and (mis_q.get("b1") is not None or mis_q.get("a1") is not None):
            fallback_book = mis_q["b1"] if mis_q.get("b1") is not None else mis_q["a1"]
            out["price"] = round(float(fallback_book), 2)
            out["quote_source"] = "mis_orderbook"
            out["is_orderbook_quote"] = True
        else:
            out["quote_source"] = "yahoo_delayed"
            out["is_stale"] = True

        if mis_ok and mis_q.get("y") is not None:
            out["prev_close"] = round(float(mis_q["y"]), 2)
        elif cnyes_ok and cnyes_q.get("prev_close") is not None:
            out["prev_close"] = round(float(cnyes_q["prev_close"]), 2)

        if mis_ok and mis_q.get("o") is not None:
            out["open"] = round(float(mis_q["o"]), 2)
        elif cnyes_ok and cnyes_q.get("open") is not None:
            out["open"] = round(float(cnyes_q["open"]), 2)

        if mis_ok and mis_q.get("h") is not None:
            out["high"] = round(float(mis_q["h"]), 2)
        elif cnyes_ok and cnyes_q.get("high") is not None:
            out["high"] = round(float(cnyes_q["high"]), 2)

        if mis_ok and mis_q.get("l") is not None:
            out["low"] = round(float(mis_q["l"]), 2)
        elif cnyes_ok and cnyes_q.get("low") is not None:
            out["low"] = round(float(cnyes_q["low"]), 2)

        mis_v = int(mis_q.get("v") or 0) if mis_ok else 0
        cnyes_v = int(cnyes_q.get("volume_lots") or 0) if cnyes_ok else 0
        if max(mis_v, cnyes_v) > 0:
            out["volume_lots"] = max(mis_v, cnyes_v)

        if mis_ok or cnyes_ok:
            out["trade_date"] = today_iso
            if out["quote_source"] == "cnyes" and cnyes_q.get("time"):
                out["trade_time"] = str(cnyes_q["time"])[:5]
            elif mis_ok and mis_q.get("time"):
                out["trade_time"] = str(mis_q["time"])[:5]

        hist_bars = out.get("_hist_bars") or []
        if hist_bars:
            ma5, ma20, ma60 = _recompute_mas(hist_bars, today_iso, float(out["price"]), float(out["prev_close"]))
            out["ma5"], out["ma20"], out["ma60"] = ma5, ma20, ma60
    else:
        ref_y = None
        if mis_ok and mis_q.get("y") is not None:
            ref_y = round(float(mis_q["y"]), 2)
        elif cnyes_ok and cnyes_q.get("prev_close") is not None:
            ref_y = round(float(cnyes_q["prev_close"]), 2)
        if ref_y and ref_y > 0 and out.get("trade_date", "") < today_iso and abs(float(out.get("price") or 0) - ref_y) > 0.05:
            out["prev_close"] = round(float(out["price"]), 2)
            out["price"] = ref_y
            out["quote_source"] = "official_y"
            hist_bars = out.get("_hist_bars") or []
            if hist_bars:
                ma5, ma20, ma60 = _recompute_mas(hist_bars, today_iso, float(out["price"]), float(out["prev_close"]))
                out["ma5"], out["ma20"], out["ma60"] = ma5, ma20, ma60

    return out


def apply_mis_to_twii(
    twii: Optional[Dict[str, Any]],
    mis_t00: Optional[Dict[str, Any]],
    now_tw: datetime.datetime,
    slot: str,
    cnyes_twii: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Override Yahoo ^TWII with official TWSE MIS t00 / cnyes real-time index to prevent stale/missing prev_close."""
    today_compact = now_tw.strftime("%Y%m%d")
    today_iso = now_tw.strftime("%Y-%m-%d")
    mis_ok = bool(mis_t00 and mis_t00.get("date") == today_compact)
    cnyes_ok = bool(cnyes_twii and cnyes_twii.get("date") == today_iso and (cnyes_twii.get("price") or 0) > 0)

    if slot != "premarket" and (mis_ok or cnyes_ok):
        out = dict(twii) if twii else {
            "symbol": "^TWII",
            "price": 0.0,
            "prev_close": 0.0,
            "trade_date": today_iso,
            "trade_time": "",
        }
        out["is_stale"] = False
        if mis_ok and mis_t00.get("z") is not None:
            out["price"] = round(float(mis_t00["z"]), 2)
            out["quote_source"] = "mis_z"
        elif cnyes_ok:
            out["price"] = round(float(cnyes_twii["price"]), 2)
            out["quote_source"] = "cnyes"
        else:
            out["quote_source"] = "yahoo_delayed"
            out["is_stale"] = True

        if mis_ok and mis_t00.get("y") is not None:
            out["prev_close"] = round(float(mis_t00["y"]), 2)
        elif cnyes_ok and cnyes_twii.get("prev_close") is not None:
            out["prev_close"] = round(float(cnyes_twii["prev_close"]), 2)

        if mis_ok and mis_t00.get("o") is not None:
            out["open"] = round(float(mis_t00["o"]), 2)
        elif cnyes_ok and cnyes_twii.get("open") is not None:
            out["open"] = round(float(cnyes_twii["open"]), 2)
        if mis_ok and mis_t00.get("h") is not None:
            out["high"] = round(float(mis_t00["h"]), 2)
        elif cnyes_ok and cnyes_twii.get("high") is not None:
            out["high"] = round(float(cnyes_twii["high"]), 2)
        if mis_ok and mis_t00.get("l") is not None:
            out["low"] = round(float(mis_t00["l"]), 2)
        elif cnyes_ok and cnyes_twii.get("low") is not None:
            out["low"] = round(float(cnyes_twii["low"]), 2)

        out["trade_date"] = today_iso
        if out.get("quote_source") == "cnyes" and cnyes_twii.get("time"):
            out["trade_time"] = str(cnyes_twii["time"])[:5]
        elif mis_ok and mis_t00.get("time"):
            out["trade_time"] = str(mis_t00["time"])[:5]
        return out

    if slot == "premarket":
        ref_y = None
        if mis_ok and mis_t00.get("y") is not None:
            ref_y = round(float(mis_t00["y"]), 2)
        elif cnyes_ok and cnyes_twii.get("prev_close") is not None:
            ref_y = round(float(cnyes_twii["prev_close"]), 2)
        if ref_y is not None:
            if twii is None:
                return {
                    "symbol": "^TWII",
                    "price": ref_y,
                    "prev_close": ref_y,
                    "trade_date": today_iso,
                    "trade_time": "",
                    "is_stale": False,
                    "quote_source": "official_y",
                }
            if twii.get("trade_date", "") < today_iso and abs(float(twii.get("price") or 0.0) - ref_y) > 1.0:
                out = dict(twii)
                out["prev_close"] = round(float(twii["price"]), 2)
                out["price"] = ref_y
                out["is_stale"] = False
                out["quote_source"] = "official_y"
                return out

    if twii is not None and slot != "premarket":
        out = dict(twii)
        out["is_stale"] = True
        out["quote_source"] = "yahoo_delayed"
        return out
    return twii


_RANKING_NOISE_RE = re.compile(
    r"(?:融資|融券|券資比|外資|投信|自營商|法人|主力|當沖|成交量|周轉率|週轉率|漲跌幅|買超|賣超).*排行"
    r"|排行前\s*\d+\s*名|前\s*\d+\s*名排行"
    r"|(?:上市|上櫃).*(?:融資|融券|券資比).*(?:增加|減少|前\s*\d+\s*名)"
    r"|單一券商歷史明細|近5日買超|近5日賣超|盤中速報"
    r"|(?:^|\s)-\s*查詢\s*$"
)


def fetch_google_news_rss(query: str, limit: int = 4) -> List[str]:
    """Fetch concise Traditional Chinese news headlines from Google News RSS, filtering ranking-table noise."""
    encoded = urllib.parse.quote(query)
    url = f"https://news.google.com/rss/search?q={encoded}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
    titles: List[str] = []
    try:
        r = requests.get(url, headers=HEADERS, timeout=8)
        if r.status_code != 200:
            return titles
        root = ET.fromstring(r.content)
        scan_limit = max(limit * 3, 12)
        for item in root.findall("./channel/item")[:scan_limit]:
            t = (item.findtext("title") or "").strip()
            if not t or _RANKING_NOISE_RE.search(t):
                continue
            titles.append(t)
            if len(titles) >= limit:
                break
    except Exception as exc:
        print(f"[WARN] Google News RSS ({query}) 失敗: {exc}")
    return titles


CTCI_MEDIA_WATCH_DATES = (
    datetime.date(2026, 12, 21),
    datetime.date(2026, 12, 22),
)
CTCI_BULLISH_KEYWORDS = (
    "利多", "大單", "新單", "訂單", "5000億", "5千億", "破5", "創高", "新高",
    "漲停", "強漲", "大漲", "急拉", "噴", "主流股", "外資", "狂買", "買超",
    "AI", "資料中心", "核能", "核電", "獲利", "爆發", "目標價", "買進",
    "看好", "標案", "簽約", "得標", "激勵", "點火", "逆勢", "受惠", "展望佳", "法說",
    "新高", "案量", "毛利", "公共工程",
)
_AUTH_MEDIA_SOURCES = (
    "工商時報", "經濟日報", "鉅亨", "MoneyDJ", "中央社", "中時", "自由財經", "財訊", "Yahoo", "富聯網",
)


def fetch_ctci_media_radar(now_tw: datetime.datetime) -> Optional[Dict[str, Any]]:
    """
    Temporary Mon/Tue (2026-12-21 & 2026-12-22) timely media check for 9933 CTCI.
    Also activates when CTCI_MEDIA_WATCH=1 env var is set for testing.
    Returns None outside the watch window to avoid cluttering normal alerts.
    """
    force_watch = (os.environ.get("CTCI_MEDIA_WATCH") or "").strip() == "1"
    if not force_watch and now_tw.date() not in CTCI_MEDIA_WATCH_DATES:
        return None

    encoded = urllib.parse.quote('("中鼎" OR "9933") when:1d')
    url = f"https://news.google.com/rss/search?q={encoded}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
    fresh_items: List[Tuple[str, str]] = []
    bullish_items: List[str] = []
    other_count = 0

    try:
        r = requests.get(url, headers=HEADERS, timeout=8)
        if r.status_code == 200:
            root = ET.fromstring(r.content)
            for item in root.findall("./channel/item")[:10]:
                title = (item.findtext("title") or "").strip()
                if not title or _RANKING_NOISE_RE.search(title):
                    continue
                norm_title = re.sub(r"\s+", "", title)
                in_title = ("中鼎" in norm_title) or ("9933" in norm_title)
                is_auth_media = any(src in title for src in _AUTH_MEDIA_SOURCES)
                if not in_title and not is_auth_media:
                    continue
                pub_raw = (item.findtext("pubDate") or "").strip()
                pub_hm = ""
                is_fresh = True
                if pub_raw:
                    try:
                        pub_dt = email.utils.parsedate_to_datetime(pub_raw).astimezone(TW_TZ)
                        age_sec = (now_tw - pub_dt).total_seconds()
                        if age_sec > 86400 or age_sec < -3600:
                            is_fresh = False
                        pub_hm = pub_dt.strftime("%m/%d %H:%M")
                    except Exception:
                        pass
                if not is_fresh:
                    continue
                clean_title = re.sub(r"\s*-\s*[^-]+$", "", title).strip() or title
                display_title = clean_title if in_title else f"[族群點名] {clean_title}"
                fresh_items.append((pub_hm, display_title))
                if any(kw in norm_title for kw in CTCI_BULLISH_KEYWORDS):
                    prefix = f"[{pub_hm}] " if pub_hm else ""
                    bullish_items.append(f"{prefix}{display_title}")
                else:
                    other_count += 1
    except Exception as exc:
        print(f"[WARN] 中鼎即時媒體利多監測略過: {exc}")

    has_bullish = bool(bullish_items)
    return {
        "active": True,
        "has_bullish": has_bullish,
        "bullish_headlines": bullish_items[:2],
        "neutral_count": other_count,
        "all_fresh_count": len(fresh_items),
        "summary_line": (
            "🚨 偵測到中鼎即時利多新聞（疑似媒體搭配出貨！）"
            if has_bullish
            else "✅ 過去24H尚無中鼎即時利多新聞（無媒體掩護）"
        ),
    }


def is_twse_trading_day(
    today_tw: datetime.date,
    twii: Optional[Dict[str, Any]],
    mis_map: Dict[str, Dict[str, Any]],
    cnyes_map: Optional[Dict[str, Dict[str, Any]]] = None,
) -> bool:
    """Check whether today (TW time) has active market data."""
    today_iso = today_tw.strftime("%Y-%m-%d")
    today_compact = today_tw.strftime("%Y%m%d")

    if twii and twii.get("trade_date") == today_iso:
        return True
    for info in mis_map.values():
        if info.get("date") == today_compact and info.get("o") is not None:
            return True
    if cnyes_map:
        for info in cnyes_map.values():
            if info.get("date") == today_iso and (info.get("price") or 0) > 0:
                return True
    return False


def _intraday_volume_weight(now_tw: datetime.datetime, slot: str) -> float:
    """Return cumulative TWSE intraday volume weight (09:00~09:29 disabled to block false spikes)."""
    if slot == "premarket":
        return 0.0
    if slot == "postclose":
        return 1.0
    hm = now_tw.hour * 60 + now_tw.minute
    if hm < 9 * 60 + 30:
        return 0.0
    anchors = [
        (9 * 60 + 30, 0.25),
        (10 * 60 + 30, 0.48),
        (11 * 60 + 30, 0.68),
        (12 * 60 + 30, 0.84),
        (13 * 60 + 30, 1.00),
    ]
    if hm >= anchors[-1][0]:
        return 1.0
    for (t0, w0), (t1, w1) in zip(anchors[:-1], anchors[1:]):
        if t0 <= hm <= t1:
            return w0 + (w1 - w0) * (hm - t0) / (t1 - t0)
    return 0.25


def evaluate_intraday_ignition(
    stock_row: Dict[str, Any], now_tw: datetime.datetime, slot: str
) -> Dict[str, Any]:
    """Compute time-weighted estimated volume ratio and ignition / stall radar tag."""
    vol_ma5_prev = float(stock_row.get("vol_ma5_prev") or 0.0)
    vol_lots = float(stock_row.get("volume_lots") or 0.0)
    weight = _intraday_volume_weight(now_tw, slot)
    if weight <= 0 or vol_ma5_prev <= 0:
        return {"est_vol_ratio": 0.0, "label": "", "desc": ""}

    est_vol_ratio = round((vol_lots / weight) / vol_ma5_prev, 2)
    price = float(stock_row.get("price") or 0.0)
    prev_close = float(stock_row.get("prev_close") or price or 1.0)
    pct = (price - prev_close) / prev_close * 100.0 if prev_close > 0 else 0.0
    open_p = stock_row.get("open")
    is_red = True if open_p is None else (price >= float(open_p))
    ma5 = float(stock_row.get("ma5") or 0.0)
    ma20 = float(stock_row.get("ma20") or 0.0)
    bias20 = ((price - ma20) / ma20 * 100.0) if ma20 > 0 else 0.0

    if est_vol_ratio >= 2.2 and 0.8 <= pct <= 5.5 and is_red and (ma5 <= 0 or price >= ma5) and bias20 <= 12.0:
        return {
            "est_vol_ratio": est_vol_ratio,
            "label": "🚀起漲放量點火",
            "desc": f"預估均量比 {est_vol_ratio:.2f}x、價未噴遠({pct:+.1f}%)且站上5MA",
        }
    if est_vol_ratio >= 2.5 and bias20 > 12.0:
        return {
            "est_vol_ratio": est_vol_ratio,
            "label": "⚠️高檔爆量警戒",
            "desc": f"預估均量比 {est_vol_ratio:.2f}x 且月乖離 {bias20:+.1f}% 偏高，防高檔倒貨",
        }
    if est_vol_ratio >= 2.5 and not is_red:
        if bias20 < -5.0:
            return {
                "est_vol_ratio": est_vol_ratio,
                "label": "⚠️低檔爆量殺盤",
                "desc": f"預估均量比 {est_vol_ratio:.2f}x 且月乖離 {bias20:+.1f}% 破線黑K，防停損宣洩",
            }
        return {
            "est_vol_ratio": est_vol_ratio,
            "label": "⚠️放量黑K壓回",
            "desc": f"預估均量比 {est_vol_ratio:.2f}x 但開高走低黑K，勿急接刀",
        }
    if 1.5 <= est_vol_ratio < 2.2 and is_red and (ma5 <= 0 or price >= ma5) and pct > 0:
        return {
            "est_vol_ratio": est_vol_ratio,
            "label": "🔥盤中溫和量增",
            "desc": f"預估均量比 {est_vol_ratio:.2f}x 溫和推升",
        }
    return {"est_vol_ratio": est_vol_ratio, "label": "", "desc": ""}


def _slot_header(now_tw: datetime.datetime, slot: str) -> str:
    if slot == "premarket":
        return f"🌅 台股 {now_tw.strftime('%m/%d %H:%M')} 盤前建議"
    if slot == "postclose":
        return f"🔔 台股 {now_tw.strftime('%m/%d %H:%M')} 收盤總結"
    return f"📊 台股 {now_tw.strftime('%m/%d %H:%M')} 盤中戰情"


def build_fallback_message(
    now_tw: datetime.datetime,
    slot: str,
    twii: Optional[Dict[str, Any]],
    stock_rows: List[Dict[str, Any]],
    market_news: List[str],
    stock_news: List[str],
    us_overnight: Optional[List[Dict[str, Any]]] = None,
    ctci_media: Optional[Dict[str, Any]] = None,
) -> str:
    """Deterministic plain-text LINE report if GEMINI_API_KEY is absent or fails."""
    lines = [_slot_header(now_tw, slot)]
    if us_overnight:
        us_str = "｜".join(f"{u['label']}{u['pct']:+.2f}%" for u in us_overnight)
        lines.append(f"美股隔夜：{us_str}")
    if twii:
        chg = twii["price"] - twii["prev_close"]
        pct = (chg / twii["prev_close"] * 100) if twii["prev_close"] else 0.0
        lbl = "大盤昨收" if slot == "premarket" else ("大盤收盤" if slot == "postclose" else "大盤現報")
        lines.append(f"{lbl}：{twii['price']:,.2f} ({chg:+.0f} / {pct:+.2f}%)")

    if market_news:
        lines.append("\n📰 盤面焦點：")
        for h in market_news[:2]:
            lines.append(f"• {h}")

    if ctci_media and ctci_media.get("active"):
        lines.append(f"\n📢 中鼎(9933)媒體監測：{ctci_media.get('summary_line', '')}")
        for bh in ctci_media.get("bullish_headlines") or []:
            lines.append(f"  • {bh}")

    lines.append("\n🎯 追蹤個股策略：")
    price_lbl = "昨收" if slot == "premarket" else ("收盤" if slot == "postclose" else "現價")
    total_pnl_wan = 0.0
    has_hold = False
    for s in stock_rows:
        chg = s["price"] - s["prev_close"]
        pct = (chg / s["prev_close"] * 100) if s["prev_close"] else 0.0
        ma_tag = f"5MA:{s['ma5']} / 月:{s['ma20']} / 季:{s['ma60']}"
        ign = s.get("intraday_ignition") or evaluate_intraday_ignition(s, now_tw, slot)
        ign_tag = (
            f"｜量比{ign['est_vol_ratio']:.1f}x {ign['label']}".strip()
            if ign.get("est_vol_ratio", 0) > 0 and ign.get("label")
            else (f"｜預估量比{ign['est_vol_ratio']:.1f}x" if ign.get("est_vol_ratio", 0) > 0 else "")
        )
        ohl_tag = (
            f" 開{s.get('open')}/高{s.get('high')}/低{s.get('low')}"
            if slot == "postclose" and s.get("open") is not None
            else ""
        )
        if s["role"] == "hold" and s.get("cost"):
            has_hold = True
            pnl_pct = (s["price"] - s["cost"]) / s["cost"] * 100
            pnl_amt = (s["price"] - s["cost"]) * s.get("lots", 0) * 1000 / 10000
            total_pnl_wan += pnl_amt
            lines.append(
                f"▶ {s['stock_id']} {s['name']}｜{price_lbl}{s['price']:.2f}({chg:+.2f}/{pct:+.2f}%){ohl_tag} 量{s['volume_lots']:,}張{ign_tag}\n"
                f"  持倉{s.get('lots', 0)}張@{s['cost']} ({pnl_pct:+.1f}% / {pnl_amt:+.1f}萬)｜{ma_tag}\n"
                f"  策略：{s.get('note', '')}"
            )
        else:
            bias20 = (s["price"] - s["ma20"]) / s["ma20"] * 100 if s["ma20"] else 0.0
            lines.append(
                f"▶ {s['stock_id']} {s['name']}(待買)｜{price_lbl}{s['price']:.2f}({chg:+.2f}/{pct:+.2f}%){ohl_tag} 量{s['volume_lots']:,}張{ign_tag}\n"
                f"  {ma_tag} (月乖離{bias20:+.1f}%)｜{s.get('note', '')}"
            )
    if slot == "postclose" and has_hold:
        lines.append(f"\n💼 持股合計帳面損益：{total_pnl_wan:+.1f} 萬元")

    if stock_news:
        lines.append("\n📌 個股與ETF新聞：")
        for h in stock_news[:3]:
            lines.append(f"• {h}")

    return "\n".join(lines)


def build_ai_message(
    now_tw: datetime.datetime,
    slot: str,
    twii: Optional[Dict[str, Any]],
    stock_rows: List[Dict[str, Any]],
    market_news: List[str],
    stock_news: List[str],
    us_overnight: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """Use Gemini 2.5 Flash to compose a concise, actionable mobile LINE message."""
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        key_file = resolve_key_dir() / "gemini_key.txt"
        if key_file.exists():
            api_key = key_file.read_text(encoding="utf-8").strip()

    if not api_key:
        return build_fallback_message(
            now_tw, slot, twii, stock_rows, market_news, stock_news, us_overnight
        )

    try:
        from google import genai
        client = genai.Client(api_key=api_key)

        twii_str = "暫無"
        if twii:
            chg = twii["price"] - twii["prev_close"]
            pct = (chg / twii["prev_close"] * 100) if twii["prev_close"] else 0.0
            twii_str = (
                f"{twii['price']:,.2f} ({chg:+.0f}點 / {pct:+.2f}%), "
                f"開{twii.get('open')} 高{twii.get('high')} 低{twii.get('low')}"
            )

        us_str = (
            "｜".join(f"{u['label']} {u['price']}({u['pct']:+.2f}%)" for u in us_overnight)
            if us_overnight else "非盤前時段免列"
        )

        price_lbl = "昨收" if slot == "premarket" else ("收盤" if slot == "postclose" else "現價")
        stock_lines = []
        total_pnl_wan = 0.0
        has_hold = False
        for s in stock_rows:
            chg = s["price"] - s["prev_close"]
            pct = (chg / s["prev_close"] * 100) if s["prev_close"] else 0.0
            ign = s.get("intraday_ignition") or evaluate_intraday_ignition(s, now_tw, slot)
            ign_str = (
                f"預估均量比={ign['est_vol_ratio']:.2f}x({ign['label'] or '常態'})"
                if ign.get("est_vol_ratio", 0) > 0
                else "盤前/早盤前30分不計算預估量比"
            )
            pos_desc = "待買進觀察"
            if s["role"] == "hold" and s.get("cost"):
                has_hold = True
                pnl_pct = (s["price"] - s["cost"]) / s["cost"] * 100
                pnl_amt = (s["price"] - s["cost"]) * s.get("lots", 0) * 1000 / 10000
                total_pnl_wan += pnl_amt
                pos_desc = f"持有{s.get('lots', 0)}張@成本{s['cost']} (帳面{pnl_pct:+.1f}% / {pnl_amt:+.1f}萬)"
            stock_lines.append(
                f"- {s['stock_id']} {s['name']} | {price_lbl}{s['price']:.2f}({chg:+.2f}元 / {pct:+.2f}%) "
                f"開{s.get('open')} 高{s.get('high')} 低{s.get('low')} 量{s['volume_lots']:,}張 | {ign_str} | "
                f"5MA={s['ma5']}, 20MA={s['ma20']}, 60MA={s['ma60']} | 部位:{pos_desc} | 設定規則:{s.get('note', '')}"
            )
        portfolio_total_line = f"持股合計帳面損益：{total_pnl_wan:+.1f} 萬元" if has_hold else "無持倉部位"

        if slot == "premarket":
            slot_guidance = (
                "本次為 08:30 盤前建議：請結合「隔夜美股與台積電ADR表現」與「昨日收盤位階」，"
                "為每檔個股提供 09:00 開盤操盤劇本（開高進入何區間可先減碼幾張、開低須守何價位、"
                "以及待買觀察股開盤後回測何處可小量試單或勿追高）。"
            )
        elif slot == "postclose":
            slot_guidance = (
                "本次為 13:32 收盤整理資訊：請以俐落好掃視的格式整理今日收盤總覽，每檔必含"
                "「收盤價（含漲跌元與%）、開/高/低、成交張數、相對5MA/月線/季線位階、持股最新帳面損益%與金額」，"
                "文末附上「持股合計帳面損益」與今晚盤後籌碼（外資／投信／ETF換股）關注重點與明日預備方向。"
            )
        else:
            slot_guidance = (
                "本次為盤中即時戰情：請針對當下最新價量、預估均量比訊號與均線位置，給出明確即時動作"
                "（續抱／趁反彈分批減碼幾張／防守停損價／待買觀察股當下是否適合進場）。"
                "若待買進觀察股出現「🚀起漲放量點火」，請明確高亮提醒起漲訊號與以5MA或當日開盤價作為停損基準！"
            )

        header = _slot_header(now_tw, slot)
        prompt = f"""你是台股專業操盤助理，請根據以下 {now_tw.strftime('%Y-%m-%d %H:%M')}（時段：{slot}）數據與新聞，寫一則手機 LINE 通知（純文字格式，嚴禁出現 ** 或 # 等 Markdown 符號，字數控制在 450~750 字內，條理清晰易讀）：

[標題]
{header}

[隔夜美股焦點]
{us_str}

[台股大盤 ({price_lbl})]
{twii_str}

[監控個股數據]
{chr(10).join(stock_lines)}
({portfolio_total_line})

[大盤最新新聞標題]
{chr(10).join('- ' + h for h in market_news) if market_news else '無'}

[個股與ETF最新新聞標題]
{chr(10).join('- ' + h for h in stock_news) if stock_news else '無'}

輸出格式要求：
1. 第一行使用 `{header}`，緊接列出大盤現況（若為盤前請一併交代隔夜費半／台積電ADR／美股連動影響）與 1～2 句新聞主因。
2. {slot_guidance}
3. 逐檔列出以上每一檔個股：{price_lbl}漲跌%、帳面損益%（待買進標明與5MA/月線距離）、明確操作建議，若有相關個股或ETF新聞請精簡帶入；所有數字嚴格依上方數據，不可編造。"""

        resp = client.models.generate_content(model="gemini-2.5-flash", contents=prompt)
        text = (resp.text or "").replace("**", "").strip()
        if text:
            return text
    except Exception as exc:
        print(f"[WARN] Gemini 摘要失敗，改用本地備援模板: {exc}")

    return build_fallback_message(
        now_tw, slot, twii, stock_rows, market_news, stock_news, us_overnight
    )


def _taiwan_price_color(val: float) -> str:
    """Return Taiwan stock color convention (red up, green down, gray flat)."""
    if val > 0:
        return "#D93025"
    if val < 0:
        return "#188038"
    return "#5F6368"


def _clean_news_headline(title: str, max_len: int = 34) -> str:
    """Strip publisher suffix from Google News RSS title and cap length."""
    cleaned = re.sub(r"\s*[-｜|]\s*[^-｜|]+$", "", (title or "").strip()).strip()
    if not cleaned:
        cleaned = (title or "").strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1] + "…"
    return cleaned


def _format_num_opt(val: Any) -> str:
    """Format optional float price compactly without trailing zeros if integer-like."""
    if val is None:
        return "-"
    try:
        return f"{float(val):.2f}".rstrip("0").rstrip(".")
    except Exception:
        return "-"


def build_fallback_card_insights(
    now_tw: datetime.datetime,
    slot: str,
    twii: Optional[Dict[str, Any]],
    stock_rows: List[Dict[str, Any]],
    market_news: List[str],
    stock_news: List[str],
    us_overnight: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Deterministic card insights used directly or as merge base for Gemini JSON."""
    if market_news:
        market_summary = _clean_news_headline(market_news[0], max_len=34)
    elif slot == "premarket" and us_overnight:
        sox = next((u for u in us_overnight if u.get("symbol") == "^SOX"), None)
        tsm = next((u for u in us_overnight if u.get("symbol") == "TSM"), None)
        parts = [f"{u['label']}{u['pct']:+.1f}%" for u in (sox, tsm) if u]
        market_summary = f"隔夜美股：{'、'.join(parts)}" if parts else "關注開盤量價與權值股動向"
    elif twii:
        chg = twii["price"] - twii["prev_close"]
        market_summary = "權值股撐盤偏多震盪" if chg >= 0 else "大盤承壓留意支撐防守"
    else:
        market_summary = "盤中即時價量追蹤中"

    stocks_map: Dict[str, Dict[str, str]] = {}
    spotlight = ""
    for s in stock_rows:
        sid = str(s["stock_id"])
        ign = s.get("intraday_ignition") or evaluate_intraday_ignition(s, now_tw, slot)
        label = ign.get("label") or ""
        chg = float(s["price"]) - float(s["prev_close"])
        pct = (chg / float(s["prev_close"]) * 100.0) if s.get("prev_close") else 0.0

        if label == "🚀起漲放量點火":
            badge, tone = "🚀起漲點火", "hot"
        elif label in ("⚠️高檔爆量警戒", "⚠️低檔爆量殺盤"):
            badge, tone = ("⚠️高檔爆量" if "高檔" in label else "⚠️低檔爆量"), "danger"
        elif label == "⚠️放量黑K壓回":
            badge, tone = "⚠️放量黑K", "danger"
        elif label == "🔥盤中溫和量增":
            badge, tone = "🔥溫和量增", "hot"
        elif s.get("bear_market_watch"):
            badge, tone = "🔴月線觀察", "danger"
        elif s.get("role") == "watch_buy":
            badge, tone = "👀待買觀察", "info"
        else:
            badge, tone = "🛡️續抱觀察", "neutral"

        raw_note = (s.get("note") or "").strip()
        if raw_note:
            if len(raw_note) <= 56:
                action = raw_note
            else:
                cut_idx = max(raw_note.rfind("；", 0, 56), raw_note.rfind("，", 0, 56))
                if cut_idx >= 24:
                    action = raw_note[:cut_idx]
                else:
                    action = raw_note[:55] + "…"
        elif s.get("role") == "watch_buy":
            action = f"觀察5MA({s.get('ma5')})與月線({s.get('ma20')})支撐"
        else:
            action = f"守月線{s.get('ma20')}／季線{s.get('ma60')}"

        stocks_map[sid] = {"badge": badge, "tone": tone, "action": action}

        if not spotlight and (label in ("🚀起漲放量點火", "⚠️高檔爆量警戒") or abs(pct) >= 3.0):
            tag = label if label else ("強漲" if pct > 0 else "急跌")
            spotlight = f"{s['name']} {pct:+.2f}%（{tag}），留意關鍵位階"
            if len(spotlight) > 36:
                spotlight = spotlight[:35] + "…"

    footer_note = _clean_news_headline(stock_news[0], max_len=42) if stock_news else ""
    return {
        "market_summary": market_summary or "盤中即時價量追蹤中",
        "spotlight": spotlight,
        "stocks": stocks_map,
        "footer_note": footer_note,
    }


def generate_ai_card_insights(
    now_tw: datetime.datetime,
    slot: str,
    twii: Optional[Dict[str, Any]],
    stock_rows: List[Dict[str, Any]],
    market_news: List[str],
    stock_news: List[str],
    us_overnight: Optional[List[Dict[str, Any]]] = None,
    ctci_media: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Generate concise structured JSON insights for the Flex dashboard via Gemini 2.5 Flash."""
    merged_stock_news = list(stock_news or [])
    if ctci_media and ctci_media.get("active"):
        merged_stock_news.append(f"【中鼎媒體監測】{ctci_media.get('summary_line', '')}")
        for bh in ctci_media.get("bullish_headlines") or []:
            merged_stock_news.append(f"【中鼎即時利多】{bh}")
    base = build_fallback_card_insights(
        now_tw, slot, twii, stock_rows, market_news, merged_stock_news, us_overnight
    )
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        key_file = resolve_key_dir() / "gemini_key.txt"
        if key_file.exists():
            api_key = key_file.read_text(encoding="utf-8").strip()
    if not api_key:
        return base

    try:
        from google import genai

        client = genai.Client(api_key=api_key)
        twii_str = "暫無"
        if twii:
            chg = twii["price"] - twii["prev_close"]
            pct = (chg / twii["prev_close"] * 100) if twii["prev_close"] else 0.0
            twii_str = f"{twii['price']:,.2f} ({chg:+.0f}點 / {pct:+.2f}%)"

        us_str = (
            "｜".join(f"{u['label']}{u['pct']:+.2f}%" for u in us_overnight)
            if us_overnight
            else "無"
        )
        price_lbl = "昨收" if slot == "premarket" else ("收盤" if slot == "postclose" else "現價")
        stock_lines = []
        for s in stock_rows:
            chg = s["price"] - s["prev_close"]
            pct = (chg / s["prev_close"] * 100) if s["prev_close"] else 0.0
            ign = s.get("intraday_ignition") or evaluate_intraday_ignition(s, now_tw, slot)
            ign_str = (
                f"預估量比={ign['est_vol_ratio']:.2f}x({ign['label'] or '常態'})"
                if ign.get("est_vol_ratio", 0) > 0
                else "盤前無量比"
            )
            pos_desc = "待買觀察"
            if s.get("role") == "hold" and s.get("cost"):
                pnl_pct = (s["price"] - s["cost"]) / s["cost"] * 100
                pos_desc = f"持有{s.get('lots', 0)}張@{s['cost']}(損益{pnl_pct:+.1f}%)"
            stock_lines.append(
                f"- {s['stock_id']} {s['name']} | {price_lbl}{s['price']:.2f}({pct:+.2f}%) "
                f"量{s['volume_lots']:,}張 {ign_str} | 5MA={s['ma5']}, 月={s['ma20']}, 季={s['ma60']} | "
                f"{pos_desc} | 規則:{s.get('note', '')}"
            )

        slot_desc = {
            "premarket": "08:30 盤前劇本（結合隔夜美股與開高/開低應對價位）",
            "postclose": "13:32 收盤總結（收盤位階與今晚籌碼觀察重點）",
            "intraday": "盤中即時戰情（當下減碼/續抱/防守價或試單切入價）",
        }.get(slot, "盤中即時戰情")

        prompt = f"""你是台股手機即時儀表板的 UX 操盤助理。請依以下 {now_tw.strftime('%Y-%m-%d %H:%M')}（{slot_desc}）數據，輸出精簡 JSON 供 LINE 卡片呈現。

[隔夜美股] {us_str}
[台股大盤] {twii_str}
[個股數據]
{chr(10).join(stock_lines)}
[大盤新聞] {'；'.join(market_news[:4]) if market_news else '無'}
[個股新聞] {'；'.join(merged_stock_news[:6]) if merged_stock_news else '無'}

輸出 JSON 規格（嚴格遵守字數上限與鍵名，純繁體中文，不可含 Markdown）：
{{
  "market_summary": "大盤或美股連動 1 句核心原因（<=30字，不可空）",
  "spotlight": "最需注意的異常/訊號/大波動標的 1 句提醒（<=36字；若無特別異動回傳空字串 \"\"）",
  "stocks": {{
    "<代號>": {{
      "badge": "含1個Emoji的簡短行動標籤（<=6字，如 ⚡減碼區 / 🛡️續抱 / 🎯等回測 / 🚨破防線 / 🚀起漲點）",
      "tone": "僅限 hot | danger | warn | buy | info | neutral",
      "action": "1句具體操作指令含關鍵價位或張數（<=32字，不可重複價格與損益%）"
    }}
  }},
  "footer_note": "1句最重要的個股新聞或盤後籌碼提醒（<=42字，無則回傳 \"\"）"
}}"""

        resp = None
        last_ai_exc: Optional[Exception] = None
        for ai_attempt in range(2):
            try:
                resp = client.models.generate_content(
                    model="gemini-2.5-flash",
                    contents=prompt,
                    config={"response_mime_type": "application/json"},
                )
                break
            except Exception as ai_exc:
                last_ai_exc = ai_exc
                if ai_attempt == 0:
                    time.sleep(1.0)
        if resp is None:
            raise last_ai_exc if last_ai_exc else RuntimeError("Gemini empty response")
        raw = (resp.text or "").strip()
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.S).strip()
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return base

        ms = str(parsed.get("market_summary") or "").strip()
        if ms:
            base["market_summary"] = ms[:34]

        sp = parsed.get("spotlight")
        if isinstance(sp, str):
            base["spotlight"] = sp.strip()[:40]

        fn = parsed.get("footer_note")
        if isinstance(fn, str):
            base["footer_note"] = fn.strip()[:48]

        ai_stocks = parsed.get("stocks")
        if isinstance(ai_stocks, dict):
            for s in stock_rows:
                sid = str(s["stock_id"])
                item = ai_stocks.get(sid)
                if not isinstance(item, dict):
                    continue
                b_txt = str(item.get("badge") or "").strip()
                t_val = str(item.get("tone") or "").strip()
                a_txt = str(item.get("action") or "").strip()
                if b_txt:
                    base["stocks"][sid]["badge"] = b_txt[:10]
                if t_val in BADGE_TONE_STYLES:
                    base["stocks"][sid]["tone"] = t_val
                if a_txt:
                    base["stocks"][sid]["action"] = a_txt[:38]
    except Exception as exc:
        print(f"[WARN] Gemini 卡片摘要失敗，改用本地備援: {exc}")

    # Deterministic override for high-priority volume ignition / stall radar signals
    for s in stock_rows:
        sid = str(s["stock_id"])
        ign = s.get("intraday_ignition") or evaluate_intraday_ignition(s, now_tw, slot)
        label = ign.get("label") or ""
        if label == "🚀起漲放量點火":
            base["stocks"][sid]["badge"] = "🚀起漲點火"
            base["stocks"][sid]["tone"] = "hot"
        elif label == "⚠️高檔爆量警戒":
            base["stocks"][sid]["badge"] = "⚠️高檔爆量"
            base["stocks"][sid]["tone"] = "danger"

    return base


def _validate_flex_no_empty_text(node: Any, path: str = "root") -> List[str]:
    """Verify LINE Flex schema constraints (no empty text strings, no box inside baseline)."""
    errors: List[str] = []
    if isinstance(node, dict):
        ntype = node.get("type")
        if ntype == "text":
            txt = node.get("text")
            if not isinstance(txt, str) or not txt.strip():
                errors.append(f"{path}: empty or non-string text")
        if ntype == "box" and node.get("layout") == "baseline":
            for idx, ch in enumerate(node.get("contents") or []):
                if isinstance(ch, dict) and ch.get("type") == "box":
                    errors.append(f"{path}.contents[{idx}]: box inside baseline layout")
        for k, v in node.items():
            errors.extend(_validate_flex_no_empty_text(v, f"{path}.{k}"))
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            errors.extend(_validate_flex_no_empty_text(item, f"{path}[{idx}]"))
    return errors


def _build_section_banner(title: str, subtitle: str = "", is_warn: bool = False) -> Dict[str, Any]:
    bg = "#FEF2F2" if is_warn else "#EEF2FF"
    fg = "#991B1B" if is_warn else "#1E3A8A"
    parts: List[Dict[str, Any]] = [
        {"type": "text", "text": title, "size": "xs", "weight": "bold", "color": fg, "flex": 6}
    ]
    if subtitle:
        parts.append(
            {"type": "text", "text": subtitle, "size": "xxs", "weight": "bold", "color": fg, "align": "end", "flex": 4}
        )
    return {
        "type": "box",
        "layout": "horizontal",
        "alignItems": "center",
        "backgroundColor": bg,
        "cornerRadius": "6px",
        "paddingStart": "8px",
        "paddingEnd": "8px",
        "paddingTop": "4px",
        "paddingBottom": "4px",
        "contents": parts,
    }


def _build_flex_stock_rows(
    s: Dict[str, Any],
    stock_insights: Dict[str, Any],
    now_tw: datetime.datetime,
    slot: str,
) -> List[Dict[str, Any]]:
    sid = str(s["stock_id"])
    si = stock_insights.get(sid) or {}
    badge_txt = (si.get("badge") or "").strip() or (
        "🔴月線觀察" if s.get("bear_market_watch") else ("👀待買觀察" if s.get("role") == "watch_buy" else "🛡️續抱觀察")
    )
    tone_key = si.get("tone") if si.get("tone") in BADGE_TONE_STYLES else ("danger" if s.get("bear_market_watch") else "neutral")
    tone_style = BADGE_TONE_STYLES[tone_key]
    action_txt = (si.get("action") or "").strip() or (s.get("note") or "依均線紀律操作")

    chg = s["_chg"]
    pct = s["_pct"]
    price_color = _taiwan_price_color(chg)

    if s.get("role") == "hold" and s.get("cost"):
        mid_text = f"損益 {s['_pnl_pct']:+.1f}% ({s['_pnl_amt']:+.1f}萬)"
        mid_color = _taiwan_price_color(s["_pnl_amt"])
    else:
        ma5 = float(s.get("ma5") or 0.0)
        ma20 = float(s.get("ma20") or 0.0)
        bias5 = ((float(s["price"]) - ma5) / ma5 * 100.0) if ma5 > 0 else 0.0
        bias20 = ((float(s["price"]) - ma20) / ma20 * 100.0) if ma20 > 0 else 0.0
        mid_text = f"距5MA {bias5:+.1f}%｜月 {bias20:+.1f}%"
        mid_color = "#4B5563"

    ign = s.get("intraday_ignition") or evaluate_intraday_ignition(s, now_tw, slot)
    est_ratio = float(ign.get("est_vol_ratio") or 0.0)
    if slot == "premarket":
        right_metric = f"月{_format_num_opt(s.get('ma20'))} 季{_format_num_opt(s.get('ma60'))}"
    elif est_ratio > 0:
        right_metric = f"量比 {est_ratio:.2f}x"
    else:
        right_metric = f"量 {int(s.get('volume_lots') or 0):,}張"

    res_badges = s.get("resonance_badges") or []
    style_b = str(s.get("style_badge") or "").strip()
    extra_tags = list(res_badges)
    if style_b and style_b not in extra_tags:
        extra_tags.insert(0, style_b)
    if s.get("is_range") and "🔁區間" not in extra_tags:
        extra_tags.append("🔁區間")
    res_suffix = f" {' '.join(extra_tags)}" if extra_tags else ""
    card_rows: List[Dict[str, Any]] = [
        {
            "type": "box",
            "layout": "horizontal",
            "alignItems": "center",
            "contents": [
                {
                    "type": "text",
                    "text": f"{sid} {s['name']}{res_suffix}",
                    "weight": "bold",
                    "size": "sm",
                    "color": "#111827",
                    "flex": 6,
                    "wrap": True,
                },
                {
                    "type": "text",
                    "text": f"{float(s['price']):.2f} ({pct:+.2f}%)" + (" 掛單參考" if s.get("is_orderbook_quote") else ""),
                    "weight": "bold",
                    "size": "sm",
                    "color": price_color,
                    "align": "end",
                    "flex": 4,
                    "wrap": True,
                },
            ],
        },
        {
            "type": "box",
            "layout": "horizontal",
            "alignItems": "center",
            "spacing": "sm",
            "contents": [
                {
                    "type": "box",
                    "layout": "vertical",
                    "flex": 0,
                    "backgroundColor": tone_style["bg"],
                    "cornerRadius": "4px",
                    "paddingStart": "6px",
                    "paddingEnd": "6px",
                    "paddingTop": "2px",
                    "paddingBottom": "2px",
                    "contents": [
                        {"type": "text", "text": badge_txt, "size": "xxs", "weight": "bold", "color": tone_style["fg"]}
                    ],
                },
                {"type": "text", "text": mid_text, "size": "xs", "weight": "bold", "color": mid_color, "flex": 1},
                {"type": "text", "text": right_metric, "size": "xs", "color": "#6B7280", "flex": 0, "align": "end"},
            ],
        },
        {"type": "text", "text": f"▸ {action_txt}", "size": "xs", "color": "#374151", "wrap": True},
    ]

    ev_alert = str(s.get("line_event_alert") or "").strip()
    if ev_alert:
        card_rows.append(
            {
                "type": "text",
                "text": ev_alert,
                "size": "xxs",
                "weight": "bold",
                "color": "#B91C1C",
                "wrap": True,
            }
        )

    rs_info = s.get("range_swing") or {}
    rs_line = str(rs_info.get("line_compact_text") or "").strip()
    if rs_info.get("available") and rs_line and (s.get("is_range") or s.get("is_steady_low_price") or rs_info.get("is_steady_low_price")):
        rs_tone = str(rs_info.get("zone_tone") or "neutral")
        rs_col = "#047857" if rs_tone == "bull" else ("#B45309" if rs_tone == "warn" else ("#B91C1C" if rs_tone == "danger" else "#334155"))
        card_rows.append({"type": "text", "text": rs_line, "size": "xxs", "weight": "bold", "color": rs_col, "wrap": True})

    if slot == "postclose":
        ohl_line = (
            f"開{_format_num_opt(s.get('open'))} 高{_format_num_opt(s.get('high'))} 低{_format_num_opt(s.get('low'))}"
            f"｜量{int(s.get('volume_lots') or 0):,}張"
            f"｜5M:{_format_num_opt(s.get('ma5'))} 月:{_format_num_opt(s.get('ma20'))} 季:{_format_num_opt(s.get('ma60'))}"
        )
        card_rows.append({"type": "text", "text": ohl_line, "size": "xxs", "color": "#6B7280", "wrap": True})
    return card_rows


def build_flex_dashboard(
    now_tw: datetime.datetime,
    slot: str,
    twii: Optional[Dict[str, Any]],
    stock_rows: List[Dict[str, Any]],
    insights: Dict[str, Any],
    us_overnight: Optional[List[Dict[str, Any]]] = None,
    ctci_media: Optional[Dict[str, Any]] = None,
    tier_meta: Optional[Dict[str, Any]] = None,
) -> Tuple[str, Dict[str, Any]]:
    """Build mobile LINE Flex Dashboard (2-card Carousel when Tier 3/4 picks exist, else single Bubble)."""
    total_pnl_wan = 0.0
    has_hold = False
    enriched: List[Dict[str, Any]] = []
    for s in stock_rows:
        price = float(s["price"])
        prev_close = float(s["prev_close"])
        chg = price - prev_close
        pct = (chg / prev_close * 100.0) if prev_close else 0.0
        pnl_pct = 0.0
        pnl_amt = 0.0
        if s.get("role") == "hold" and s.get("cost"):
            has_hold = True
            cost = float(s["cost"])
            lots = float(s.get("lots", 0))
            pnl_pct = (price - cost) / cost * 100.0
            pnl_amt = (price - cost) * lots * 1000.0 / 10000.0
            total_pnl_wan += pnl_amt
        enriched.append(
            {
                **s,
                "_chg": chg,
                "_pct": pct,
                "_pnl_pct": pnl_pct,
                "_pnl_amt": pnl_amt,
            }
        )

    # Lock-screen notification preview (altText, <= 400 chars)
    slot_icon = "🌅" if slot == "premarket" else ("🔔" if slot == "postclose" else "📊")
    alt_parts = [now_tw.strftime("%H:%M")]
    if slot == "premarket" and us_overnight:
        sox = next((u for u in us_overnight if u.get("symbol") == "^SOX"), None)
        if sox:
            alt_parts.append(f"費半{sox['pct']:+.1f}%")
    if twii:
        twii_pct = (
            (twii["price"] - twii["prev_close"]) / twii["prev_close"] * 100.0
            if twii.get("prev_close")
            else 0.0
        )
        alt_parts.append(f"台股{twii_pct:+.1f}%")
    if has_hold:
        alt_parts.append(f"損益{total_pnl_wan:+.1f}萬")

    movers = sorted(enriched, key=lambda x: abs(x["_pct"]), reverse=True)
    movers_str = " ".join(f"{m['name']}{m['_pct']:+.1f}%" for m in movers)
    alt_text = f"{slot_icon} {'｜'.join(alt_parts)}"
    has_stale_quote = bool(
        (twii and twii.get("is_stale")) or any(s.get("is_stale") for s in enriched)
    )
    if has_stale_quote:
        alt_text = f"{alt_text} ⚠️部分報價延遲"
    if ctci_media and ctci_media.get("active") and ctci_media.get("has_bullish"):
        alt_text = f"{alt_text}｜🚨中鼎出現利多新聞"
    if movers_str:
        alt_text = f"{alt_text}｜{movers_str}"
    if len(alt_text) > 395:
        alt_text = alt_text[:392] + "..."

    # Header section
    header_contents: List[Dict[str, Any]] = []
    top_row_contents: List[Dict[str, Any]] = [
        {
            "type": "text",
            "text": _slot_header(now_tw, slot),
            "weight": "bold",
            "size": "sm",
            "color": "#FFFFFF",
            "flex": 7,
        }
    ]
    if has_hold:
        top_row_contents.append(
            {
                "type": "text",
                "text": f"總損益 {total_pnl_wan:+.1f}萬",
                "weight": "bold",
                "size": "xs",
                "color": "#FF8A80" if total_pnl_wan >= 0 else "#81C995",
                "align": "end",
                "flex": 4,
            }
        )
    header_contents.append(
        {"type": "box", "layout": "horizontal", "alignItems": "center", "contents": top_row_contents}
    )

    if twii:
        twii_chg = twii["price"] - twii["prev_close"]
        twii_pct = (twii_chg / twii["prev_close"] * 100.0) if twii.get("prev_close") else 0.0
        twii_lbl = "昨收" if slot == "premarket" else "加權"
        header_contents.append(
            {
                "type": "box",
                "layout": "horizontal",
                "alignItems": "center",
                "spacing": "sm",
                "contents": [
                    {
                        "type": "text",
                        "text": f"{twii_lbl} {twii['price']:,.0f}",
                        "weight": "bold",
                        "size": "xl",
                        "color": "#FFFFFF",
                        "flex": 0,
                    },
                    {
                        "type": "box",
                        "layout": "vertical",
                        "flex": 0,
                        "backgroundColor": _taiwan_price_color(twii_chg),
                        "cornerRadius": "4px",
                        "paddingStart": "6px",
                        "paddingEnd": "6px",
                        "paddingTop": "2px",
                        "paddingBottom": "2px",
                        "contents": [
                            {
                                "type": "text",
                                "text": f"{twii_chg:+.0f} ({twii_pct:+.2f}%)",
                                "weight": "bold",
                                "size": "xs",
                                "color": "#FFFFFF",
                            }
                        ],
                    },
                ],
            }
        )

    if slot == "premarket" and us_overnight:
        us_boxes = []
        for u in us_overnight[:4]:
            short_lbl = u["label"].replace("那斯達克", "那指").replace("標普500", "標普").replace("台積電ADR", "台積ADR")
            us_boxes.append(
                {
                    "type": "text",
                    "text": f"{short_lbl} {u['pct']:+.1f}%",
                    "size": "xxs",
                    "weight": "bold",
                    "color": "#FF8A80" if u["pct"] >= 0 else "#81C995",
                    "flex": 1,
                    "align": "center",
                }
            )
        if us_boxes:
            header_contents.append(
                {
                    "type": "box",
                    "layout": "horizontal",
                    "backgroundColor": "#1E2F4D",
                    "cornerRadius": "6px",
                    "paddingTop": "5px",
                    "paddingBottom": "5px",
                    "paddingStart": "4px",
                    "paddingEnd": "4px",
                    "contents": us_boxes,
                }
            )

    market_summary = (insights.get("market_summary") or "").strip() or "盤中即時追蹤中"
    if has_stale_quote and "報價" not in market_summary:
        market_summary = f"⚠️ 部分報價來源延遲｜{market_summary}"
    header_contents.append(
        {
            "type": "text",
            "text": market_summary,
            "size": "xs",
            "color": "#C5D4EC",
            "wrap": True,
        }
    )

    # Body section
    body_contents: List[Dict[str, Any]] = []
    pf_err = str((tier_meta or {}).get("portfolio_load_error") or "").strip()
    if pf_err:
        body_contents.append(
            {
                "type": "box",
                "layout": "vertical",
                "backgroundColor": "#FEF2F2",
                "cornerRadius": "8px",
                "paddingAll": "8px",
                "contents": [
                    {
                        "type": "text",
                        "text": f"⚠️ 持倉雲端同步異常：{pf_err[:90]}",
                        "size": "xs",
                        "weight": "bold",
                        "color": "#991B1B",
                        "wrap": True,
                    }
                ],
            }
        )
    spotlight = (insights.get("spotlight") or "").strip()
    if spotlight:
        body_contents.append(
            {
                "type": "box",
                "layout": "vertical",
                "backgroundColor": "#FFF8E1",
                "cornerRadius": "8px",
                "paddingAll": "8px",
                "contents": [
                    {
                        "type": "text",
                        "text": f"🔥 重點：{spotlight}",
                        "size": "xs",
                        "weight": "bold",
                        "color": "#92400E",
                        "wrap": True,
                    }
                ],
            }
        )

    ctci_media_active = bool(ctci_media and ctci_media.get("active"))
    if ctci_media_active:
        has_bull = bool(ctci_media.get("has_bullish"))
        media_contents: List[Dict[str, Any]] = [
            {
                "type": "text",
                "text": (
                    "📢 中鼎(9933) 媒體利多監測：🚨 偵測到即時利多！"
                    if has_bull
                    else "📢 中鼎(9933) 媒體利多監測：✅ 過去24H尚無即時利多新聞（無媒體掩護）"
                ),
                "size": "xs",
                "weight": "bold",
                "color": "#B91C1C" if has_bull else "#334155",
                "wrap": True,
            }
        ]
        if has_bull:
            for bh in (ctci_media.get("bullish_headlines") or [])[:2]:
                bh_clean = str(bh).strip()
                if bh_clean:
                    media_contents.append(
                        {
                            "type": "text",
                            "text": f"• {bh_clean[:68]}",
                            "size": "xxs",
                            "color": "#7F1D1D",
                            "wrap": True,
                        }
                    )
            media_contents.append(
                {
                    "type": "text",
                    "text": "⚠️ 留意主力搭配媒體拉高出貨（11/18 模式）",
                    "size": "xxs",
                    "weight": "bold",
                    "color": "#991B1B",
                    "wrap": True,
                }
            )
        body_contents.append(
            {
                "type": "box",
                "layout": "vertical",
                "backgroundColor": "#FEF2F2" if has_bull else "#F1F5F9",
                "cornerRadius": "8px",
                "paddingAll": "8px",
                "spacing": "xs",
                "contents": media_contents,
            }
        )

    stock_insights = insights.get("stocks") or {}
    has_tiered = any(s.get("tier") in (1, 2, 3, 4) for s in enriched)
    card1_rows = [s for s in enriched if s.get("tier") in (None, 1, 2)]
    card2_rows = [s for s in enriched if s.get("tier") in (3, 4)]

    if has_tiered and card2_rows:
        if card1_rows:
            for t_num, t_title in ((1, "📦 區段 1：庫存股（自動）"), (2, "⭐ 區段 2：重點關注（手動）"), (None, "📌 其他追蹤")):
                grp = [s for s in card1_rows if s.get("tier") == t_num]
                if not grp:
                    continue
                body_contents.append(_build_section_banner(t_title, f"{len(grp)} 檔"))
                for idx, s in enumerate(grp):
                    if idx > 0:
                        body_contents.append({"type": "separator", "color": "#E5E7EB"})
                    body_contents.append(
                        {"type": "box", "layout": "vertical", "spacing": "xs", "contents": _build_flex_stock_rows(s, stock_insights, now_tw, slot)}
                    )
            body_contents.append(
                {"type": "text", "text": "👉 右滑看「🕵️ 神算推薦 2 檔 ＋ 🔍 週報推薦 2 檔」", "size": "xxs", "color": "#64748B", "align": "center"}
            )

        # Card 2: Tier 3 (Elite 2) + Tier 4 (Screener 2)
        tm = tier_meta or {}
        c2_body: List[Dict[str, Any]] = []
        t3_grp = [s for s in card2_rows if s.get("tier") == 3]
        if t3_grp:
            ed = f"基準 {tm.get('elite_date')}" if tm.get("elite_date") else f"{len(t3_grp)} 檔"
            c2_body.append(_build_section_banner("🕵️ 區段 3：神算推薦（穩健＋爆發雙軌）", ed))
            for idx, s in enumerate(t3_grp):
                if idx > 0:
                    c2_body.append({"type": "separator", "color": "#E5E7EB"})
                c2_body.append(
                    {"type": "box", "layout": "vertical", "spacing": "xs", "contents": _build_flex_stock_rows(s, stock_insights, now_tw, slot)}
                )
        t4_grp = [s for s in card2_rows if s.get("tier") == 4]
        if t4_grp:
            is_bear = (tm.get("screener_is_bull") is False) or any(s.get("bear_market_watch") for s in t4_grp)
            s4_sub = "🔴月線下觀察" if is_bear else (f"週 {tm.get('screener_week')}" if tm.get("screener_week") else f"{len(t4_grp)} 檔")
            c2_body.append(_build_section_banner("🔍 區段 4：籌碼週報推薦（穩健＋爆發雙軌）", s4_sub, is_warn=is_bear))
            for idx, s in enumerate(t4_grp):
                if idx > 0:
                    c2_body.append({"type": "separator", "color": "#E5E7EB"})
                c2_body.append(
                    {"type": "box", "layout": "vertical", "spacing": "xs", "contents": _build_flex_stock_rows(s, stock_insights, now_tw, slot)}
                )

        footer_note = (insights.get("footer_note") or "").strip()
        if footer_note:
            c2_body.append({"type": "separator", "color": "#E5E7EB"})
            c2_body.append({"type": "text", "text": f"📌 {footer_note}", "size": "xxs", "color": "#6B7280", "wrap": True})

        # LINE Messaging API requires `size: "mega"` (NOT `"giga"`) inside a Carousel!
        bubble1: Dict[str, Any] = {
            "type": "bubble",
            "size": "mega",
            "header": {
                "type": "box", "layout": "vertical", "backgroundColor": "#162238",
                "paddingAll": "14px", "spacing": "sm", "contents": header_contents,
            },
            "body": {
                "type": "box", "layout": "vertical", "paddingAll": "12px",
                "spacing": "sm", "contents": body_contents,
            },
            "footer": {
                "type": "box", "layout": "vertical", "paddingAll": "10px",
                "contents": [{
                    "type": "button", "style": "primary", "color": "#162238", "height": "sm",
                    "action": {"type": "uri", "label": "📊 開啟線上完整籌碼戰報", "uri": ONLINE_REPORT_URL},
                }],
            },
        }
        bubble2: Dict[str, Any] = {
            "type": "bubble",
            "size": "mega",
            "header": {
                "type": "box", "layout": "vertical", "backgroundColor": "#1E3A8A",
                "paddingAll": "14px", "spacing": "xs",
                "contents": [
                    {"type": "text", "text": f"📡 {now_tw.strftime('%m/%d %H:%M')} 雷達新機會（第 2/2 頁）", "weight": "bold", "size": "sm", "color": "#FFFFFF"},
                    {"type": "text", "text": f"神算 {len(t3_grp)} 檔 ＋ 週報 {len(t4_grp)} 檔（已與庫存／關注去重遞補）", "size": "xxs", "color": "#DBEAFE", "wrap": True},
                ],
            },
            "body": {
                "type": "box", "layout": "vertical", "paddingAll": "12px",
                "spacing": "sm", "contents": c2_body,
            },
            "footer": {
                "type": "box", "layout": "vertical", "paddingAll": "10px",
                "contents": [{
                    "type": "button", "style": "primary", "color": "#1E3A8A", "height": "sm",
                    "action": {"type": "uri", "label": "🕵️ 查看神算日報與潛力週報", "uri": ONLINE_REPORT_URL},
                }],
            },
        }
        if not card1_rows:
            if body_contents:
                c2_body = body_contents + c2_body
                bubble2["body"]["contents"] = c2_body
            _errs = _validate_flex_no_empty_text(bubble2)
            if _errs:
                raise ValueError(f"LINE Flex validation failed: {_errs[:5]}")
            return alt_text, bubble2
        carousel_out = {"type": "carousel", "contents": [bubble1, bubble2]}
        _errs = _validate_flex_no_empty_text(carousel_out)
        if _errs:
            raise ValueError(f"LINE Flex validation failed: {_errs[:5]}")
        return alt_text, carousel_out

    for idx, s in enumerate(enriched):
        if idx > 0 or spotlight or ctci_media_active:
            body_contents.append({"type": "separator", "color": "#E5E7EB"})
        body_contents.append(
            {"type": "box", "layout": "vertical", "spacing": "xs", "contents": _build_flex_stock_rows(s, stock_insights, now_tw, slot)}
        )

    footer_note = (insights.get("footer_note") or "").strip()
    if footer_note:
        body_contents.append({"type": "separator", "color": "#E5E7EB"})
        body_contents.append(
            {
                "type": "text",
                "text": f"📌 {footer_note}",
                "size": "xxs",
                "color": "#6B7280",
                "wrap": True,
            }
        )

    bubble: Dict[str, Any] = {
        "type": "bubble",
        "size": "giga",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": "#162238",
            "paddingAll": "14px",
            "spacing": "sm",
            "contents": header_contents,
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "paddingAll": "12px",
            "spacing": "md",
            "contents": body_contents,
        },
        "footer": {
            "type": "box",
            "layout": "vertical",
            "paddingAll": "10px",
            "contents": [
                {
                    "type": "button",
                    "style": "primary",
                    "color": "#162238",
                    "height": "sm",
                    "action": {
                        "type": "uri",
                        "label": "📊 開啟線上完整籌碼戰報",
                        "uri": ONLINE_REPORT_URL,
                    },
                }
            ],
        },
    }
    _errs = _validate_flex_no_empty_text(bubble)
    if _errs:
        raise ValueError(f"LINE Flex validation failed: {_errs[:5]}")
    return alt_text, bubble


def main():
    parser = argparse.ArgumentParser(description="Cloud & local LINE stock alert runner")
    parser.add_argument(
        "--slot",
        choices=["auto", "premarket", "intraday", "postclose"],
        default="auto",
        help="Execution slot (default: auto by TW time)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print message without pushing to LINE")
    parser.add_argument("--force", action="store_true", help="Send even if market appears closed today")
    parser.add_argument("--text-only", action="store_true", help="Send plain-text report instead of Flex dashboard")
    args = parser.parse_args()

    now_tw = datetime.datetime.now(TW_TZ)
    slot = resolve_slot(now_tw, args.slot)
    from src.dynamic_watchlist import build_4tier_watchlist

    wl_4tier = build_4tier_watchlist(include_private_details=True)
    tier_meta = wl_4tier["meta"]
    portfolio = wl_4tier["all_rows"]
    if portfolio:
        print(
            f"[INFO] 4 區段清單已載入（共 {len(portfolio)} 檔）："
            + " / ".join(f"區段{t}={len(wl_4tier['tiers'][t])}" for t in (1, 2, 3, 4))
        )
    else:
        portfolio = load_portfolio_config()
    stock_ids = [str(p["stock_id"]).strip() for p in portfolio]

    if slot == "premarket" and not args.force and is_twse_official_holiday(now_tw.date()):
        print(f"⏸️ 今日 ({now_tw.strftime('%Y-%m-%d')}) 為台股休市日（證交所行事曆），自動略過 08:30 盤前推播。")
        return

    if slot == "premarket" and not args.force:
        typhoon_notice = check_taipei_typhoon_closure(now_tw.date())
        if typhoon_notice:
            msg = (
                f"🌀 台股 {now_tw.strftime('%m/%d')} 休市通知（颱風／天然災害停班）\n\n"
                f"臺北市今日宣布停止上班（{typhoon_notice}），依證交所規定台股今日全日休市不開盤。\n\n"
                "今日 09:30～13:32 整點通報將自動暫停發送，待下一個交易日 08:30 恢復盤前通知，請多留意安全！"
            )
            print("=== GENERATED TYPHOON CLOSURE NOTICE ===")
            print(msg)
            if args.dry_run:
                print("[DRY RUN] 已略過實際發送 LINE。")
                return
            res = send_line_push(msg, sender_name="JK 金牛盤中戰情")
            print("LINE push result:", json.dumps(res, ensure_ascii=False))
            if not res.get("ok"):
                raise SystemExit(1)
            return

    twii = fetch_yahoo_quote_and_mas("^TWII")
    mis_map = fetch_twse_mis_snapshot(["t00"] + stock_ids + ["0050"])
    cnyes_map = fetch_cnyes_realtime_snapshot(stock_ids)
    twii = apply_mis_to_twii(twii, mis_map.get("t00"), now_tw, slot, cnyes_twii=cnyes_map.get("t00"))

    if slot != "premarket" and not args.force and not is_twse_trading_day(now_tw.date(), twii, mis_map, cnyes_map=cnyes_map):
        print(f"⏸️ 今日 ({now_tw.strftime('%Y-%m-%d')}) 非台股交易日或尚未開盤，自動略過 LINE 推播。")
        return

    if twii:
        t_chg = float(twii["price"]) - float(twii["prev_close"])
        t_pct = (t_chg / float(twii["prev_close"]) * 100.0) if twii.get("prev_close") else 0.0
        print(f"[QUOTE] t00 加權 src={twii.get('quote_source','yahoo')} price={twii['price']:.2f} prev={twii['prev_close']:.2f} ({t_chg:+.2f}/{t_pct:+.2f}%) t={twii.get('trade_time','')}")

    us_overnight = fetch_us_overnight_snapshot() if slot == "premarket" else None

    stock_rows: List[Dict[str, Any]] = []
    for item in portfolio:
        sid = str(item["stock_id"]).strip()
        yf_data = fetch_yahoo_quote_and_mas(f"{sid}.TW") or fetch_yahoo_quote_and_mas(f"{sid}.TWO")
        if not yf_data:
            continue
        yf_data = apply_realtime_quote_to_stock(
            yf_data, cnyes_map.get(sid), mis_map.get(sid), now_tw, slot
        )
        print(
            f"[QUOTE] {sid} {item.get('name','')} src={yf_data.get('quote_source')} "
            f"price={yf_data['price']:.2f} prev={yf_data['prev_close']:.2f} "
            f"open={yf_data.get('open')} vol={yf_data.get('volume_lots')} "
            f"ma5={yf_data.get('ma5')} ma20={yf_data.get('ma20')} t={yf_data.get('trade_time','')}"
        )
        row = {**item, **yf_data}
        row["intraday_ignition"] = evaluate_intraday_ignition(row, now_tw, slot)
        stock_rows.append(row)

    if not stock_rows:
        print("[ERROR] 無法取得任何個股報價，中止推播。")
        raise SystemExit(1)

    # Refresh chip event alerts (SPO + ETF rebalance) using live prices (zero noise when no active window)
    try:
        from src.chip_events import (
            evaluate_stock_chip_events,
            fetch_spo_events_map,
            load_etf_announcement_events,
        )
        from src.db import ChipDatabase
        from src.etf_pool import compute_etf_constituent_diffs

        ev_db = None
        ev_diffs = {}
        try:
            ev_db = ChipDatabase()
            ev_diffs = compute_etf_constituent_diffs(ev_db)
        except Exception:
            ev_db = None
        ev_spo_map = fetch_spo_events_map()
        ev_ann = load_etf_announcement_events()
        radar_stocks_map: Dict[str, Any] = {}
        try:
            _rp = Path(__file__).resolve().parent / "reports" / "latest_daily_radar.json"
            if _rp.exists():
                radar_stocks_map = (json.loads(_rp.read_text(encoding="utf-8")).get("stocks") or {})
        except Exception:
            radar_stocks_map = {}
        today_iso = now_tw.strftime("%Y-%m-%d")
        for s_row in stock_rows:
            _sid = str(s_row["stock_id"])
            _rsnap = radar_stocks_map.get(_sid) or {}
            _r_ce = _rsnap.get("chip_events") or {}
            _r_cb = _rsnap.get("cb") or {}
            _etf_d_in = {"is_distorted": True, "tag": "⚠️ETF換股失真"} if _r_ce.get("etf_distorted") else None
            ce = evaluate_stock_chip_events(
                ev_db,
                _sid,
                current_price=float(s_row.get("price") or 0.0),
                trade_date=today_iso,
                cb_ctx=_r_cb if _r_cb else None,
                spo_map=ev_spo_map,
                etf_diffs_map=ev_diffs,
                etf_distortion=_etf_d_in,
                announcement_events=ev_ann,
            )
            s_row["line_event_alert"] = str(ce.get("line_alert_text") or "")
            if s_row["line_event_alert"]:
                print(f"[EVENT ALERT] {s_row['stock_id']} {s_row.get('name','')} -> {s_row['line_event_alert']}")
            # Compute live 60D box range profile for @range or steady low-price stocks
            try:
                from src.range_swing import compute_60d_range_profile
                _r_rs = _rsnap.get("range_swing") or {}
                _is_steady_hint = bool(s_row.get("is_steady_low_price") or _r_rs.get("is_steady_low_price"))
                if s_row.get("is_range") or _is_steady_hint:
                    _hs = list(s_row.get("_hist_highs_60d") or [])
                    _ls = list(s_row.get("_hist_lows_60d") or [])
                    _cs = list(s_row.get("_hist_closes_60d") or [])
                    _lp = float(s_row.get("price") or 0.0)
                    _lh = max(float(s_row.get("high") or _lp), _lp)
                    _ll = min(float(s_row.get("low") or _lp), _lp) if float(s_row.get("low") or 0.0) > 0 else _lp
                    if _cs and _lp > 0:
                        _hs.append(_lh)
                        _ls.append(_ll)
                        _cs.append(_lp)
                    _rp_live = compute_60d_range_profile(
                        _hs,
                        _ls,
                        _cs,
                        ma20=float(s_row.get("ma20") or 0.0),
                        ma60=float(s_row.get("ma60") or 0.0),
                        chip_weak=bool(_r_rs.get("chip_weak")),
                        cb_arb=bool(_r_rs.get("cb_arb") or _r_cb.get("status_code") == "arbitrage_pressure"),
                    )
                    if _rp_live.get("available"):
                        _rp_live["is_steady_low_price"] = _is_steady_hint
                        s_row["range_swing"] = _rp_live
            except Exception:
                pass
    except Exception as exc:
        print(f"[WARN] 籌碼事件警戒更新略過: {exc}")

    if slot == "premarket":
        mkt_q = "台股 盤前 OR 美股 OR 費半 OR 台積電 ADR when:1d"
    elif slot == "postclose":
        mkt_q = "台股 收盤 OR 三大法人 OR 外資 OR 台積電 when:1d"
    else:
        mkt_q = "台股 大盤 OR 加權指數 OR 台積電 when:1d"

    market_news = fetch_google_news_rss(mkt_q, limit=4)
    names_query = " OR ".join(str(p["name"]) for p in portfolio[:6])
    stock_news = fetch_google_news_rss(f"({names_query}) when:2d", limit=6)
    ctci_media = fetch_ctci_media_radar(now_tw)
    if ctci_media and ctci_media.get("active"):
        print("[CTCI MEDIA RADAR]", json.dumps(ctci_media, ensure_ascii=False))

    fallback_msg = build_fallback_message(
        now_tw, slot, twii, stock_rows, market_news, stock_news, us_overnight, ctci_media=ctci_media
    )

    if args.text_only:
        msg = build_ai_message(now_tw, slot, twii, stock_rows, market_news, stock_news, us_overnight)
        print(f"=== GENERATED LINE MESSAGE (slot={slot}, mode=text) ===")
        print(msg)
        if args.dry_run:
            print("[DRY RUN] 已略過實際發送 LINE。")
            return
        res = send_line_push(msg, sender_name="JK 金牛盤中戰情")
        print("LINE push result:", json.dumps(res, ensure_ascii=False))
        if not res.get("ok"):
            raise SystemExit(1)
        return

    insights = generate_ai_card_insights(
        now_tw, slot, twii, stock_rows, market_news, stock_news, us_overnight, ctci_media=ctci_media
    )
    alt_text, flex_bubble = build_flex_dashboard(
        now_tw, slot, twii, stock_rows, insights, us_overnight=us_overnight, ctci_media=ctci_media, tier_meta=tier_meta
    )
    print(f"=== GENERATED LINE FLEX DASHBOARD (slot={slot}) ===")
    print("altText:", alt_text)
    print("insights:", json.dumps(insights, ensure_ascii=False))

    if args.dry_run:
        print("flexBubble bytes:", len(json.dumps(flex_bubble, ensure_ascii=False).encode("utf-8")))
        print("[DRY RUN] 已略過實際發送 LINE。")
        return

    res = send_line_flex(alt_text, flex_bubble, fallback_text=fallback_msg, sender_name="JK 金牛盤中戰情")
    print("LINE push result:", json.dumps(res, ensure_ascii=False))
    if not res.get("ok"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
