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
import html
import json
import os
import re
import sys
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional
import requests

_PROJECT_ROOT = str(Path(__file__).resolve().parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from src.line_notifier import send_line_push

TW_TZ = datetime.timezone(datetime.timedelta(hours=8))
DEFAULT_PORTFOLIO_PATH = Path(
    r"C:\Users\jonathancc_kao\Vibe_Coding\Key_No_Release\portfolio_config.json"
)
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
US_OVERNIGHT_SYMBOLS = [
    ("^SOX", "費半"),
    ("^IXIC", "那斯達克"),
    ("^GSPC", "標普500"),
    ("TSM", "台積電ADR"),
]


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
    """Load personal positions from PORTFOLIO_JSON env or local Key_No_Release config."""
    raw_env = (os.environ.get("PORTFOLIO_JSON") or "").strip()
    if raw_env:
        try:
            data = json.loads(raw_env)
            if isinstance(data, list) and data:
                return data
        except Exception as exc:
            print(f"[WARN] PORTFOLIO_JSON 解析失敗: {exc}")

    if DEFAULT_PORTFOLIO_PATH.exists():
        try:
            data = json.loads(DEFAULT_PORTFOLIO_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list) and data:
                return data
        except Exception as exc:
            print(f"[WARN] 讀取 {DEFAULT_PORTFOLIO_PATH} 失敗: {exc}")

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
        closes = [float(c) for c in q.get("close", []) if c is not None]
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
        prev_vols = vols[-6:-1] if len(vols) >= 2 else vols
        vol_ma5_prev = int((sum(prev_vols) / len(prev_vols)) // 1000) if prev_vols else 0
        prev_bar_close = closes[-2] if len(closes) >= 2 else price
        prev_day_pct = round((closes[-2] - closes[-3]) / closes[-3] * 100, 2) if len(closes) >= 3 and closes[-3] else 0.0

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


def fetch_twse_mis_snapshot(stock_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    """Best-effort TWSE MIS snapshot (short timeout; seamlessly degrades if unavailable)."""
    channels = "|".join(f"tse_{sid}.tw" for sid in stock_ids)
    url = f"https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch={channels}&json=1&delay=0"
    out: Dict[str, Dict[str, Any]] = {}
    try:
        r = requests.get(url, headers=HEADERS, timeout=5)
        if r.status_code != 200:
            return out
        for item in r.json().get("msgArray", []):
            code = str(item.get("c", "")).strip()
            if not code:
                continue

            def _num(val: Any) -> Optional[float]:
                try:
                    return float(str(val).replace(",", "")) if val not in (None, "", "-") else None
                except Exception:
                    return None

            out[code] = {
                "date": str(item.get("d", "")),
                "time": str(item.get("t", "")),
                "z": _num(item.get("z")),
                "o": _num(item.get("o")),
                "h": _num(item.get("h")),
                "l": _num(item.get("l")),
                "y": _num(item.get("y")),
                "v": int(_num(item.get("v")) or 0),
            }
    except Exception as exc:
        print(f"[INFO] TWSE MIS 略過 ({exc})")
    return out


def fetch_google_news_rss(query: str, limit: int = 4) -> List[str]:
    """Fetch concise Traditional Chinese news headlines from Google News RSS."""
    encoded = urllib.parse.quote(query)
    url = f"https://news.google.com/rss/search?q={encoded}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
    titles: List[str] = []
    try:
        r = requests.get(url, headers=HEADERS, timeout=8)
        if r.status_code != 200:
            return titles
        root = ET.fromstring(r.content)
        for item in root.findall("./channel/item")[:limit]:
            t = (item.findtext("title") or "").strip()
            if t:
                titles.append(t)
    except Exception as exc:
        print(f"[WARN] Google News RSS ({query}) 失敗: {exc}")
    return titles


def is_twse_trading_day(
    today_tw: datetime.date,
    twii: Optional[Dict[str, Any]],
    mis_map: Dict[str, Dict[str, Any]],
) -> bool:
    """Check whether today (TW time) has active market data."""
    today_iso = today_tw.strftime("%Y-%m-%d")
    today_compact = today_tw.strftime("%Y%m%d")

    if twii and twii.get("trade_date") == today_iso:
        return True
    for info in mis_map.values():
        if info.get("date") == today_compact and info.get("o") is not None:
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
    if est_vol_ratio >= 2.5 and (bias20 > 12.0 or not is_red):
        return {
            "est_vol_ratio": est_vol_ratio,
            "label": "⚠️高檔爆量警戒",
            "desc": f"預估均量比 {est_vol_ratio:.2f}x 但高檔或開高走低黑K，防倒貨",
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
        key_file = Path(r"C:\Users\jonathancc_kao\Vibe_Coding\Key_No_Release\gemini_key.txt")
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
                "以及 6782 視陽開盤後回測何處可小量試單或勿追高）。"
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
                "（續抱／趁反彈分批減碼幾張／防守停損價／6782 視陽當下是否適合進場）。"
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
    args = parser.parse_args()

    now_tw = datetime.datetime.now(TW_TZ)
    slot = resolve_slot(now_tw, args.slot)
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
            res = send_line_push(msg)
            print("LINE push result:", json.dumps(res, ensure_ascii=False))
            if not res.get("ok"):
                raise SystemExit(1)
            return

    twii = fetch_yahoo_quote_and_mas("^TWII")
    mis_map = fetch_twse_mis_snapshot(stock_ids + ["0050"])

    if slot != "premarket" and not args.force and not is_twse_trading_day(now_tw.date(), twii, mis_map):
        print(f"⏸️ 今日 ({now_tw.strftime('%Y-%m-%d')}) 非台股交易日或尚未開盤，自動略過 LINE 推播。")
        return

    us_overnight = fetch_us_overnight_snapshot() if slot == "premarket" else None

    stock_rows: List[Dict[str, Any]] = []
    for item in portfolio:
        sid = str(item["stock_id"]).strip()
        yf_data = fetch_yahoo_quote_and_mas(f"{sid}.TW")
        if not yf_data:
            continue
        mis = mis_map.get(sid)
        if slot != "premarket" and mis and mis.get("date") == now_tw.strftime("%Y%m%d"):
            if mis.get("z") is not None:
                yf_data["price"] = round(mis["z"], 2)
            if mis.get("y") is not None:
                yf_data["prev_close"] = round(mis["y"], 2)
            if mis.get("h") is not None:
                yf_data["high"] = round(mis["h"], 2)
            if mis.get("l") is not None:
                yf_data["low"] = round(mis["l"], 2)
            if mis.get("v"):
                yf_data["volume_lots"] = int(mis["v"])
        row = {**item, **yf_data}
        row["intraday_ignition"] = evaluate_intraday_ignition(row, now_tw, slot)
        stock_rows.append(row)

    if not stock_rows:
        print("[ERROR] 無法取得任何個股報價，中止推播。")
        raise SystemExit(1)

    if slot == "premarket":
        mkt_q = "台股 盤前 OR 美股 OR 費半 OR 台積電 ADR when:1d"
    elif slot == "postclose":
        mkt_q = "台股 收盤 OR 三大法人 OR 外資 OR 台積電 when:1d"
    else:
        mkt_q = "台股 大盤 OR 加權指數 OR 台積電 when:1d"

    market_news = fetch_google_news_rss(mkt_q, limit=4)
    names_query = " OR ".join(str(p["name"]) for p in portfolio[:6])
    stock_news = fetch_google_news_rss(f"({names_query}) when:2d", limit=6)

    msg = build_ai_message(now_tw, slot, twii, stock_rows, market_news, stock_news, us_overnight)
    print(f"=== GENERATED LINE MESSAGE (slot={slot}) ===")
    print(msg)

    if args.dry_run:
        print("[DRY RUN] 已略過實際發送 LINE。")
        return

    res = send_line_push(msg)
    print("LINE push result:", json.dumps(res, ensure_ascii=False))
    if not res.get("ok"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
