"""
Cloud & Local Intraday LINE Alert Runner
======================================
Fetches live TWSE/Yahoo quotes, 5/20/60MA levels, Google News TW RSS headlines,
summarizes actionable advice via Gemini (with deterministic local fallback),
and pushes a mobile-friendly LINE message via `src.line_notifier.send_line_push`.
"""

import argparse
import datetime
import json
import os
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

    # 匿名預設示範清單（不含個人張數與成本）
    return [
        {"stock_id": "9933", "name": "中鼎", "role": "watch_buy", "note": "觀察支撐與季線表現"},
        {"stock_id": "2618", "name": "長榮航", "role": "watch_buy", "note": "觀察月線與ETF調整期表現"},
        {"stock_id": "2301", "name": "光寶科", "role": "watch_buy", "note": "觀察月線反壓與量能"},
        {"stock_id": "6782", "name": "視陽", "role": "watch_buy", "note": "觀察5MA與月線切入時機"},
    ]


def fetch_yahoo_quote_and_mas(symbol: str) -> Optional[Dict[str, Any]]:
    """Fetch 3-month daily bars from Yahoo Finance to compute live price & 5/20/60MA."""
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
        prev_close = float(meta.get("chartPreviousClose") or (closes[-2] if len(closes) >= 2 else price))

        # Use latest completed close + live price for MA calculation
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
        last_vol = q.get("volume", [0])[-1] or 0

        # For ^TWII prev_close: chartPreviousClose is 3mo ago when range=3mo! Use closes[-2].
        if len(closes) >= 2:
            # Verify whether last bar already represents today
            prev_bar_close = closes[-2]
        else:
            prev_bar_close = price

        return {
            "symbol": symbol,
            "price": round(price, 2),
            "prev_close": round(prev_bar_close, 2),
            "open": round(float(last_open), 2) if last_open is not None else None,
            "high": round(float(last_high), 2) if last_high is not None else None,
            "low": round(float(last_low), 2) if last_low is not None else None,
            "volume_lots": int(last_vol // 1000),
            "ma5": round(ma5, 2),
            "ma20": round(ma20, 2),
            "ma60": round(ma60, 2),
            "trade_date": last_dt.strftime("%Y-%m-%d") if last_dt else "",
            "trade_time": last_dt.strftime("%H:%M") if last_dt else "",
        }
    except Exception as exc:
        print(f"[WARN] Yahoo Finance {symbol} 失敗: {exc}")
        return None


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


def build_fallback_message(
    now_tw: datetime.datetime,
    twii: Optional[Dict[str, Any]],
    stock_rows: List[Dict[str, Any]],
    market_news: List[str],
    stock_news: List[str],
) -> str:
    """Deterministic plain-text LINE report if GEMINI_API_KEY is absent or fails."""
    lines = [f"📊 台股 {now_tw.strftime('%m/%d %H:%M')} 盤中戰情"]
    if twii:
        chg = twii["price"] - twii["prev_close"]
        pct = (chg / twii["prev_close"] * 100) if twii["prev_close"] else 0.0
        lines.append(f"大盤：{twii['price']:,.2f} ({chg:+.0f} / {pct:+.2f}%)")

    if market_news:
        lines.append("\n📰 大盤焦點：")
        for h in market_news[:2]:
            lines.append(f"• {h}")

    lines.append("\n🎯 追蹤個股即時動態：")
    for s in stock_rows:
        chg = s["price"] - s["prev_close"]
        pct = (chg / s["prev_close"] * 100) if s["prev_close"] else 0.0
        ma_tag = f"5MA:{s['ma5']} / 月:{s['ma20']} / 季:{s['ma60']}"
        if s["role"] == "hold" and s.get("cost"):
            pnl_pct = (s["price"] - s["cost"]) / s["cost"] * 100
            pnl_amt = (s["price"] - s["cost"]) * s.get("lots", 0) * 1000 / 10000
            lines.append(
                f"▶ {s['stock_id']} {s['name']}：{s['price']:.2f} ({pct:+.2f}%) 量{s['volume_lots']:,}張\n"
                f"  持倉{s.get('lots', 0)}張@{s['cost']} (約{pnl_pct:+.1f}% / {pnl_amt:+.1f}萬)｜{ma_tag}\n"
                f"  策略：{s.get('note', '')}"
            )
        else:
            bias20 = (s["price"] - s["ma20"]) / s["ma20"] * 100 if s["ma20"] else 0.0
            lines.append(
                f"▶ {s['stock_id']} {s['name']}(待買)：{s['price']:.2f} ({pct:+.2f}%) 量{s['volume_lots']:,}張\n"
                f"  {ma_tag} (月乖離{bias20:+.1f}%)｜{s.get('note', '')}"
            )

    if stock_news:
        lines.append("\n📌 個股與ETF新聞：")
        for h in stock_news[:3]:
            lines.append(f"• {h}")

    return "\n".join(lines)


def build_ai_message(
    now_tw: datetime.datetime,
    twii: Optional[Dict[str, Any]],
    stock_rows: List[Dict[str, Any]],
    market_news: List[str],
    stock_news: List[str],
) -> str:
    """Use Gemini 2.5 Flash to compose a concise, actionable mobile LINE message."""
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        key_file = Path(r"C:\Users\jonathancc_kao\Vibe_Coding\Key_No_Release\gemini_key.txt")
        if key_file.exists():
            api_key = key_file.read_text(encoding="utf-8").strip()

    if not api_key:
        return build_fallback_message(now_tw, twii, stock_rows, market_news, stock_news)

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

        stock_lines = []
        for s in stock_rows:
            chg = s["price"] - s["prev_close"]
            pct = (chg / s["prev_close"] * 100) if s["prev_close"] else 0.0
            pos_desc = "待買進觀察"
            if s["role"] == "hold" and s.get("cost"):
                pnl_pct = (s["price"] - s["cost"]) / s["cost"] * 100
                pnl_amt = (s["price"] - s["cost"]) * s.get("lots", 0) * 1000 / 10000
                pos_desc = f"持有{s.get('lots', 0)}張@成本{s['cost']} (帳面{pnl_pct:+.1f}% / {pnl_amt:+.1f}萬)"
            stock_lines.append(
                f"- {s['stock_id']} {s['name']} | 現價{s['price']:.2f}({pct:+.2f}%) "
                f"開{s.get('open')} 高{s.get('high')} 低{s.get('low')} 量{s['volume_lots']:,}張 | "
                f"5MA={s['ma5']}, 20MA={s['ma20']}, 60MA={s['ma60']} | 部位:{pos_desc} | 設定規則:{s.get('note', '')}"
            )

        prompt = f"""你是台股盤中操盤助理，請根據以下 {now_tw.strftime('%Y-%m-%d %H:%M')} 即時數據與最新新聞，寫一則手機 LINE 通知（純文字格式，不要使用 ** 或 # 等 Markdown 符號，字數控制在 420~680 字內，條理分明易讀）：

[大盤即時]
{twii_str}

[監控個股即時數據]
{chr(10).join(stock_lines)}

[大盤最新新聞標題]
{chr(10).join('- ' + h for h in market_news) if market_news else '無'}

[個股與ETF最新新聞標題]
{chr(10).join('- ' + h for h in stock_news) if stock_news else '無'}

輸出格式要求：
1. 第一行標題：`📊 台股 {now_tw.strftime('%m/%d %H:%M')} 盤中戰情` 與大盤現況＋1～2句今日大盤新聞主因。
2. 逐檔列出以上每一檔股票：現價漲跌%、帳面損益%（待買進寫與5MA/月線位置）、當下明確操作建議（續抱／趁反彈分批減碼幾張／守哪裡／可否分批買進或等回測），若新聞有提到該股/ETF調整請一併精簡帶入（嚴格依數據，不可編造數字）。"""

        resp = client.models.generate_content(model="gemini-2.5-flash", contents=prompt)
        text = (resp.text or "").replace("**", "").strip()
        if text:
            return text
    except Exception as exc:
        print(f"[WARN] Gemini 摘要失敗，改用本地備援模板: {exc}")

    return build_fallback_message(now_tw, twii, stock_rows, market_news, stock_news)


def main():
    parser = argparse.ArgumentParser(description="Intraday hourly LINE alert runner")
    parser.add_argument("--dry-run", action="store_true", help="Print message without pushing to LINE")
    parser.add_argument("--force", action="store_true", help="Send even if market appears closed today")
    args = parser.parse_args()

    now_tw = datetime.datetime.now(TW_TZ)
    portfolio = load_portfolio_config()
    stock_ids = [str(p["stock_id"]).strip() for p in portfolio]

    twii = fetch_yahoo_quote_and_mas("^TWII")
    mis_map = fetch_twse_mis_snapshot(stock_ids + ["0050"])

    if not args.force and not is_twse_trading_day(now_tw.date(), twii, mis_map):
        print(f"⏸️ 今日 ({now_tw.strftime('%Y-%m-%d')}) 非台股交易日或尚未開盤，自動略過 LINE 推播。")
        return

    stock_rows: List[Dict[str, Any]] = []
    for item in portfolio:
        sid = str(item["stock_id"]).strip()
        yf_data = fetch_yahoo_quote_and_mas(f"{sid}.TW")
        if not yf_data:
            continue
        mis = mis_map.get(sid)
        if mis and mis.get("date") == now_tw.strftime("%Y%m%d"):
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
        stock_rows.append({**item, **yf_data})

    if not stock_rows:
        print("[ERROR] 無法取得任何個股即時報價，中止推播。")
        raise SystemExit(1)

    market_news = fetch_google_news_rss("台股 大盤 OR 加權指數 OR 台積電 when:1d", limit=4)
    names_query = " OR ".join(str(p["name"]) for p in portfolio[:6])
    stock_news = fetch_google_news_rss(f"({names_query}) when:2d", limit=6)

    msg = build_ai_message(now_tw, twii, stock_rows, market_news, stock_news)
    print("=== GENERATED LINE MESSAGE ===")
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
