"""
9933 中鼎 — Post-Market Margin ✕ CB ✕ Short-Term Whale Radar
============================================================
Runs after market close (~21:45, Mon-Fri) inside GitHub Actions `daily_chip_report.yml`
to monitor:
1. Margin washout (`融資單日/3日增減`)
2. CB arbitrage pressure (`券償 / 現券償還` + TPEx `bond_ISSBD5_data`)
3. 10 tracked broker branches (`短打融資群` / `波段實戶群` / `CB對手盤`)

Sends a single scannable UX-first LINE Flex Message card (1 push quota/day)
with a clear traffic-light verdict: 🔴 過熱警戒 / 🟡 洗盤觀察 / 🟢 觸底亮燈.
"""

import argparse
import datetime
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import requests
from bs4 import BeautifulSoup

_PROJECT_ROOT = str(Path(__file__).resolve().parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from src.cb_tracker import evaluate_cb_context
from src.collector import _clean_number, fetch_historical_range_brokers, fetch_moneydj_get, roc_to_iso
from src.line_notifier import send_line_flex, send_line_push

TW_TZ = datetime.timezone(datetime.timedelta(hours=8))
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
STOCK_ID = "9933"
STOCK_NAME = "中鼎"
PAGES_BASE = "https://jonathancckao.github.io/TWSE_Chip_Analysis"

_DEFAULT_SHORT_TERM = ["元大-內湖", "凱基-台北", "兆豐-民生", "華南永昌-中正"]
_DEFAULT_SWING_ACCUM = ["富邦-基隆", "永豐金證券", "美商高盛", "台灣摩根士丹利"]
_DEFAULT_CB_COUNTER = ["富邦-台北", "華南永昌-彰化"]
KEY_BROKERS_CONFIG_PATH = Path(_PROJECT_ROOT) / "data" / "ctci_9933_key_brokers.json"


def _load_tracked_broker_groups(
    config_path: Path = KEY_BROKERS_CONFIG_PATH,
) -> Tuple[List[str], List[str], List[str]]:
    """Load 9933 key broker groups from `data/ctci_9933_key_brokers.json` with safe fallback."""
    if config_path.exists():
        try:
            cfg = json.loads(config_path.read_text(encoding="utf-8"))
            short_l = [str(x["broker_name"]).strip() for x in cfg.get("short_term_margin", []) if x.get("broker_name")]
            accum_l = [str(x["broker_name"]).strip() for x in cfg.get("swing_accumulators", []) if x.get("broker_name")]
            cb_l = [
                str(x["broker_name"]).strip()
                for x in cfg.get("cb_and_top_sellers", [])
                if x.get("broker_name") in _DEFAULT_CB_COUNTER
                or (isinstance(x.get("margin_corr"), (int, float)) and x["margin_corr"] <= -0.45)
            ]
            # Keep the primary CB counter-party radar tight (top counter-parties) if loaded cleanly
            if short_l and accum_l and cb_l:
                return short_l, accum_l, cb_l[:3]
        except Exception:
            pass
    return list(_DEFAULT_SHORT_TERM), list(_DEFAULT_SWING_ACCUM), list(_DEFAULT_CB_COUNTER)


SHORT_TERM_BROKERS, SWING_ACCUM_BROKERS, CB_COUNTER_BROKERS = _load_tracked_broker_groups()
ALL_WATCHED = set(SHORT_TERM_BROKERS + SWING_ACCUM_BROKERS + CB_COUNTER_BROKERS)


def _taiwan_color(val: float) -> str:
    if val > 0:
        return "#D93025"
    if val < 0:
        return "#188038"
    return "#5F6368"


def _short_broker_label(name: str) -> str:
    return (
        name.replace("台灣摩根士丹利", "大摩")
        .replace("美商高盛", "高盛")
        .replace("永豐金證券", "永豐金")
        .replace("華南永昌-", "華南-")
    )


def fetch_ctci_price_snapshot() -> Dict[str, Any]:
    """Fetch latest 9933.TW daily bar and 5/20/60MA from Yahoo Finance."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{STOCK_ID}.TW?range=3mo&interval=1d"
    r = requests.get(url, headers=HEADERS, timeout=12)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    ts_list = res.get("timestamp", [])
    q = res["indicators"]["quote"][0]

    bars_by_date: Dict[str, Dict[str, Any]] = {}
    for i, t in enumerate(ts_list):
        c = q.get("close", [None])[i]
        if c is None:
            continue
        dt = datetime.datetime.fromtimestamp(int(t), tz=TW_TZ).strftime("%Y-%m-%d")
        vol = int((q.get("volume", [0])[i] or 0) // 1000)
        bars_by_date[dt] = {"date": dt, "close": float(c), "vol_lots": vol}

    # Cross-check & override recent closes with official TWSE STOCK_DAY to prevent Yahoo dropped bars
    today_tw = datetime.datetime.now(TW_TZ).date()
    check_months = [today_tw.strftime("%Y%m01")]
    if today_tw.day <= 5:
        prev_m = today_tw.replace(day=1) - datetime.timedelta(days=1)
        check_months.insert(0, prev_m.strftime("%Y%m01"))
    for ym01 in check_months:
        try:
            rj = requests.get(
                f"https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY?date={ym01}&stockNo={STOCK_ID}&response=json",
                headers=HEADERS,
                timeout=10,
            ).json()
            for row in rj.get("data", []):
                if not row or len(row) < 7:
                    continue
                iso_d = roc_to_iso(str(row[0]).strip())
                c_val = _clean_number(str(row[6]))
                v_lots = int(_clean_number(str(row[1])) // 1000)
                if iso_d and c_val > 0:
                    bars_by_date[iso_d] = {"date": iso_d, "close": float(c_val), "vol_lots": v_lots}
        except Exception as exc:
            print(f"[WARN] TWSE STOCK_DAY 校準 {ym01} 略過: {exc}")

    bars = [bars_by_date[d] for d in sorted(bars_by_date.keys())]
    if not bars:
        raise RuntimeError("Yahoo Finance 與 TWSE 皆未回傳 9933 收盤資料")

    closes = [b["close"] for b in bars]
    last = bars[-1]
    prev_close = closes[-2] if len(closes) >= 2 else last["close"]
    chg = last["close"] - prev_close
    pct = (chg / prev_close * 100.0) if prev_close > 0 else 0.0

    return {
        "trade_date": last["date"],
        "close": round(last["close"], 2),
        "prev_close": round(prev_close, 2),
        "chg": round(chg, 2),
        "pct": round(pct, 2),
        "volume_lots": last["vol_lots"],
        "ma5": round(sum(closes[-5:]) / min(5, len(closes)), 2),
        "ma20": round(sum(closes[-20:]) / min(20, len(closes)), 2),
        "ma60": round(sum(closes[-60:]) / min(60, len(closes)), 2),
    }


def fetch_ctci_margin_5d() -> Dict[str, Any]:
    """Fetch latest 5 trading days of margin/short-repay (`券償`) data for 9933."""
    r = fetch_moneydj_get(f"/z/zc/zcn/zcn.djhtm?a={STOCK_ID}", headers=HEADERS, timeout=15)
    if r is None:
        raise RuntimeError("無法取得 9933 資券表（所有 MoneyDJ 鏡像站皆失敗）")
    r.encoding = "big5"
    soup = BeautifulSoup(r.text, "html.parser")

    found_header = False
    rows_5: List[List[str]] = []
    for tr in soup.find_all("tr"):
        tds = [td.get_text(strip=True) for td in tr.find_all(["td", "th"])]
        if len(tds) >= 15 and tds[0] == "日期" and "買進" in tds[1]:
            found_header = True
            continue
        if found_header and len(tds) >= 15 and "/" in tds[0]:
            rows_5.append(tds)
            if len(rows_5) >= 5:
                break

    if not rows_5:
        raise RuntimeError("無法解析富邦 9933 資券表")

    latest = rows_5[0]
    return {
        "date": latest[0],
        "iso_date": roc_to_iso(latest[0]),
        "margin_balance": int(_clean_number(latest[4])),
        "margin_diff": int(_clean_number(latest[5])),
        "margin_diff_3d": sum(int(_clean_number(x[5])) for x in rows_5[:3]),
        "short_balance": int(_clean_number(latest[11])),
        "short_diff": int(_clean_number(latest[12])),
        "short_margin_ratio": _clean_number(latest[13]),
        "short_buy_today": int(_clean_number(latest[9])),
        "short_repay_today": int(_clean_number(latest[10])),
        "short_buy_5d": sum(int(_clean_number(x[9])) for x in rows_5),
        "short_repay_5d": sum(int(_clean_number(x[10])) for x in rows_5),
    }


def fetch_watched_broker_moves(trade_date: str, db_path: str = "data/chips.db") -> Dict[str, int]:
    """Fetch 1-day net shares for tracked brokers (live Fubon primary + SQLite fallback)."""
    moves: Dict[str, int] = {}

    try:
        res = fetch_historical_range_brokers(STOCK_ID, trade_date, trade_date) or {}
        for key, sign in (("top_buyers", 1), ("top_sellers", -1)):
            for row in res.get(key, []) or []:
                bname = str(row.get("broker_name") or "").strip()
                if not bname:
                    continue
                net = abs(int(row.get("net_shares") or 0)) * sign
                if bname in ALL_WATCHED:
                    moves[bname] = net
    except Exception as exc:
        print(f"[WARN] 即時分點抓取異常，改試 DB: {exc}")

    p = Path(db_path)
    if p.exists():
        try:
            conn = sqlite3.connect(str(p))
            cur = conn.cursor()
            # Fill from period_broker_ranks (1D) if not already found
            rows = cur.execute(
                "SELECT broker_name, side, net_shares FROM period_broker_ranks "
                "WHERE stock_id=? AND window=1 AND trade_date=?",
                (STOCK_ID, trade_date),
            ).fetchall()
            for bname, side, net in rows:
                bname = str(bname or "").strip()
                if bname in ALL_WATCHED and bname not in moves:
                    sign = -1 if str(side).upper() == "SELL" else 1
                    moves[bname] = abs(int(net or 0)) * sign

            # Fill from broker_daily_ledger if still missing
            rows2 = cur.execute(
                "SELECT broker_name, net_shares FROM broker_daily_ledger "
                "WHERE stock_id=? AND trade_date=?",
                (STOCK_ID, trade_date),
            ).fetchall()
            for bname, net in rows2:
                bname = str(bname or "").strip()
                if bname in ALL_WATCHED and bname not in moves:
                    moves[bname] = int(net or 0)
            conn.close()
        except Exception as exc:
            print(f"[WARN] 讀取 DB 輔助分點略過: {exc}")

    return moves


def evaluate_ctci_radar(
    price_info: Dict[str, Any],
    margin_info: Dict[str, Any],
    cb_ctx: Dict[str, Any],
    broker_moves: Dict[str, int],
) -> Dict[str, Any]:
    """Evaluate 3-condition buyback radar and output traffic-light verdict."""
    m_diff = int(margin_info.get("margin_diff") or 0)
    m_diff_3d = int(margin_info.get("margin_diff_3d") or 0)
    repay_today = int(margin_info.get("short_repay_today") or 0)
    repay_5d = int(margin_info.get("short_repay_5d") or 0)

    short_net = sum(int(broker_moves.get(b, 0)) for b in SHORT_TERM_BROKERS)
    accum_net = sum(int(broker_moves.get(b, 0)) for b in SWING_ACCUM_BROKERS)
    counter_net = sum(int(broker_moves.get(b, 0)) for b in CB_COUNTER_BROKERS)

    # 1. Margin washout
    if m_diff <= -700 or m_diff_3d <= -1500:
        margin_cond = "pass"
    elif m_diff >= 700:
        margin_cond = "warn"
    else:
        margin_cond = "neutral"

    # 2. CB arbitrage cooling
    if repay_today < 100 and repay_5d < 500:
        cb_cond = "pass"
    elif repay_today >= 150 or repay_5d >= 500:
        cb_cond = "warn"
    else:
        cb_cond = "neutral"

    # 3. Tracked broker positioning
    if accum_net >= 300 and short_net <= 0 and counter_net > -500:
        broker_cond = "pass"
    elif short_net >= 800 or counter_net <= -1000:
        broker_cond = "warn"
    else:
        broker_cond = "neutral"

    passed_count = sum(1 for c in (margin_cond, cb_cond, broker_cond) if c == "pass")
    ma60 = float(price_info.get("ma60") or 0.0)

    if margin_cond == "warn" or broker_cond == "warn" or cb_cond == "warn":
        signal_level = "red"
        verdict_label = "🔴 過熱警戒"
        verdict_color = "#D93025"
        tint_bg = "#FEF2F2"
        tint_fg = "#991B1B"
        tint_bd = "#FECACA"
        if cb_cond == "warn" and margin_cond != "warn" and broker_cond != "warn":
            action_hint = "CB 券償套利壓盤仍強！勿急著接回，靜待券償單日降至 100 張以下且 5 日降溫。"
        else:
            action_hint = "勿追高接回！逢早盤急拉宜先調節，等融資大減與券償降溫。"
    elif margin_cond == "pass" and cb_cond != "warn" and (cb_cond == "pass" or broker_cond == "pass"):
        signal_level = "green"
        verdict_label = "🟢 觸底亮燈"
        verdict_color = "#15803D"
        tint_bg = "#F0FDF4"
        tint_fg = "#166534"
        tint_bd = "#BBF7D0"
        support_txt = f"季線 {ma60:.1f} 附近" if ma60 > 0 else "支撐區"
        action_hint = f"融資清洗＋壓盤降溫共振，可留意 {support_txt} 分批試單接回。"
    else:
        signal_level = "amber"
        verdict_label = "🟡 洗盤觀察"
        verdict_color = "#D97706"
        tint_bg = "#FFFBEB"
        tint_fg = "#92400E"
        tint_bd = "#FDE68A"
        pending = []
        if margin_cond != "pass":
            pending.append("融資大減")
        if cb_cond != "pass":
            pending.append("券償降溫")
        if broker_cond != "pass":
            pending.append("實戶轉買")
        pending_str = "／".join(pending) if pending else "確認支撐"
        action_hint = f"尚待 {pending_str}，先保留現金續觀望。"

    return {
        "signal_level": signal_level,
        "verdict_label": verdict_label,
        "verdict_color": verdict_color,
        "tint_bg": tint_bg,
        "tint_fg": tint_fg,
        "tint_bd": tint_bd,
        "margin_cond": margin_cond,
        "cb_cond": cb_cond,
        "broker_cond": broker_cond,
        "passed_count": passed_count,
        "short_net": short_net,
        "accum_net": accum_net,
        "counter_net": counter_net,
        "action_hint": action_hint,
    }


def _cond_icon(status: str) -> str:
    return "✅" if status == "pass" else ("⚠️" if status == "warn" else "⏳")


def _format_broker_group(names: List[str], moves: Dict[str, int]) -> str:
    parts = []
    for n in names:
        v = int(moves.get(n, 0))
        if abs(v) >= 20:
            parts.append(f"{_short_broker_label(n)} {v:+,}")
    return "｜".join(parts) if parts else "無大額異動"


def _validate_flex_node(node: Any, path: str = "root") -> List[str]:
    errs: List[str] = []
    if isinstance(node, dict):
        if node.get("type") == "text":
            txt = node.get("text")
            if not isinstance(txt, str) or not txt.strip():
                errs.append(f"{path}: empty text")
        if node.get("type") == "box" and node.get("layout") == "baseline":
            for i, ch in enumerate(node.get("contents") or []):
                if isinstance(ch, dict) and ch.get("type") == "box":
                    errs.append(f"{path}.contents[{i}]: box inside baseline")
        for k, v in node.items():
            errs.extend(_validate_flex_node(v, f"{path}.{k}"))
    elif isinstance(node, list):
        for i, item in enumerate(node):
            errs.extend(_validate_flex_node(item, f"{path}[{i}]"))
    return errs


def build_ctci_radar_flex(
    price_info: Dict[str, Any],
    margin_info: Dict[str, Any],
    cb_ctx: Dict[str, Any],
    broker_moves: Dict[str, int],
    eval_res: Dict[str, Any],
) -> Tuple[str, Dict[str, Any], str]:
    """Build lock-screen altText, Flex bubble dashboard, and plain-text fallback."""
    t_date = margin_info.get("iso_date") or price_info.get("trade_date") or datetime.datetime.now(TW_TZ).strftime("%Y-%m-%d")
    ym = t_date[:7]
    compact_d = t_date.replace("-", "")
    report_url = f"{PAGES_BASE}/reports/{STOCK_ID}/{ym}/daily_report_{STOCK_ID}_{compact_d}.html"

    close_p = float(price_info.get("close") or 0.0)
    chg = float(price_info.get("chg") or 0.0)
    pct = float(price_info.get("pct") or 0.0)
    m_diff = int(margin_info.get("margin_diff") or 0)
    m_diff_3d = int(margin_info.get("margin_diff_3d") or 0)
    m_bal = int(margin_info.get("margin_balance") or 0)
    sm_ratio = float(margin_info.get("short_margin_ratio") or 0.0)
    repay_today = int(margin_info.get("short_repay_today") or 0)
    repay_5d = int(margin_info.get("short_repay_5d") or 0)
    cb_rem_txt = f"{cb_ctx.get('total_outstanding_yi', 0):.1f}億" if cb_ctx.get("has_active_cb") else "無"

    # Pick single largest watched mover for lock-screen preview
    movers = sorted(broker_moves.items(), key=lambda kv: abs(kv[1]), reverse=True)
    top_mover_str = f"{_short_broker_label(movers[0][0])}{movers[0][1]:+,}" if movers and abs(movers[0][1]) >= 20 else "分點平靜"

    alt_text = (
        f"🎯 9933盤後｜{eval_res['verdict_label']}｜{close_p:.2f}({pct:+.1f}%)｜"
        f"融資{m_diff:+,}｜券償{repay_today}｜{top_mover_str}"
    )[:395]

    short_grp = _format_broker_group(SHORT_TERM_BROKERS, broker_moves)
    accum_grp = _format_broker_group(SWING_ACCUM_BROKERS, broker_moves)
    counter_grp = _format_broker_group(CB_COUNTER_BROKERS, broker_moves)

    check_rows = [
        {
            "type": "box",
            "layout": "horizontal",
            "alignItems": "center",
            "contents": [
                {"type": "text", "text": f"{_cond_icon(eval_res['margin_cond'])} 融資清洗", "size": "xs", "weight": "bold", "color": "#111827", "flex": 4},
                {"type": "text", "text": f"今日 {m_diff:+,}｜3日 {m_diff_3d:+,} (餘{m_bal:,})", "size": "xs", "color": "#374151", "align": "end", "flex": 8, "wrap": True},
            ],
        },
        {
            "type": "box",
            "layout": "horizontal",
            "alignItems": "center",
            "contents": [
                {"type": "text", "text": f"{_cond_icon(eval_res['cb_cond'])} CB 券償", "size": "xs", "weight": "bold", "color": "#111827", "flex": 4},
                {"type": "text", "text": f"今日 {repay_today:,}｜5日 {repay_5d:,}張 (餘{cb_rem_txt})", "size": "xs", "color": "#374151", "align": "end", "flex": 8, "wrap": True},
            ],
        },
        {
            "type": "box",
            "layout": "horizontal",
            "alignItems": "center",
            "contents": [
                {"type": "text", "text": f"{_cond_icon(eval_res['broker_cond'])} 分點動向", "size": "xs", "weight": "bold", "color": "#111827", "flex": 4},
                {"type": "text", "text": f"短打{eval_res['short_net']:+,}｜實戶{eval_res['accum_net']:+,}｜對手{eval_res['counter_net']:+,}", "size": "xs", "color": "#374151", "align": "end", "flex": 8, "wrap": True},
            ],
        },
    ]

    bubble: Dict[str, Any] = {
        "type": "bubble",
        "size": "giga",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": "#162238",
            "paddingAll": "14px",
            "spacing": "sm",
            "contents": [
                {
                    "type": "box",
                    "layout": "horizontal",
                    "alignItems": "center",
                    "contents": [
                        {"type": "text", "text": f"🎯 {STOCK_ID} {STOCK_NAME}・短底波段雷達", "weight": "bold", "size": "sm", "color": "#FFFFFF", "flex": 8},
                        {"type": "text", "text": t_date[5:], "size": "xs", "color": "#C5D4EC", "align": "end", "flex": 3},
                    ],
                },
                {
                    "type": "box",
                    "layout": "horizontal",
                    "alignItems": "center",
                    "spacing": "sm",
                    "contents": [
                        {"type": "text", "text": f"{close_p:.2f}", "weight": "bold", "size": "xxl", "color": "#FFFFFF", "flex": 0},
                        {
                            "type": "box",
                            "layout": "vertical",
                            "flex": 0,
                            "backgroundColor": _taiwan_color(chg),
                            "cornerRadius": "4px",
                            "paddingStart": "6px",
                            "paddingEnd": "6px",
                            "paddingTop": "2px",
                            "paddingBottom": "2px",
                            "contents": [
                                {"type": "text", "text": f"{chg:+.2f} ({pct:+.2f}%)", "size": "xs", "weight": "bold", "color": "#FFFFFF"}
                            ],
                        },
                        {
                            "type": "box",
                            "layout": "vertical",
                            "flex": 0,
                            "backgroundColor": eval_res["verdict_color"],
                            "cornerRadius": "4px",
                            "paddingStart": "6px",
                            "paddingEnd": "6px",
                            "paddingTop": "2px",
                            "paddingBottom": "2px",
                            "contents": [
                                {"type": "text", "text": eval_res["verdict_label"], "size": "xs", "weight": "bold", "color": "#FFFFFF"}
                            ],
                        },
                    ],
                },
                {
                    "type": "text",
                    "text": f"5M {price_info['ma5']:.2f}｜月 {price_info['ma20']:.2f}｜季 {price_info['ma60']:.2f}｜券資比 {sm_ratio:.1f}%",
                    "size": "xxs",
                    "color": "#C5D4EC",
                },
            ],
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "paddingAll": "12px",
            "spacing": "sm",
            "contents": [
                {
                    "type": "box",
                    "layout": "vertical",
                    "backgroundColor": eval_res["tint_bg"],
                    "borderColor": eval_res["tint_bd"],
                    "borderWidth": "1px",
                    "cornerRadius": "8px",
                    "paddingAll": "8px",
                    "contents": [
                        {
                            "type": "text",
                            "text": f"達成 {eval_res['passed_count']}/3 項｜{eval_res['action_hint']}",
                            "size": "xs",
                            "weight": "bold",
                            "color": eval_res["tint_fg"],
                            "wrap": True,
                        }
                    ],
                },
                {"type": "box", "layout": "vertical", "spacing": "xs", "contents": check_rows},
                {"type": "separator", "color": "#E5E7EB", "margin": "sm"},
                {"type": "text", "text": "重點追蹤分點今日進出（張）", "size": "xs", "weight": "bold", "color": "#111827"},
                {
                    "type": "box",
                    "layout": "vertical",
                    "spacing": "xs",
                    "contents": [
                        {"type": "text", "text": f"⚡ 短打融資：{short_grp}", "size": "xs", "color": "#374151", "wrap": True},
                        {"type": "text", "text": f"🧱 波段實戶：{accum_grp}", "size": "xs", "color": "#374151", "wrap": True},
                        {"type": "text", "text": f"🚨 CB對手盤：{counter_grp}", "size": "xs", "color": "#374151", "wrap": True},
                    ],
                },
            ],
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
                        "label": "📊 開啟 9933 今日完整籌碼日報",
                        "uri": report_url,
                    },
                }
            ],
        },
    }

    errs = _validate_flex_node(bubble)
    if errs:
        raise ValueError(f"LINE Flex validation failed: {errs}")

    fallback_text = (
        f"🎯 {STOCK_ID} {STOCK_NAME} 盤後雷達 ({t_date})\n"
        f"判定：{eval_res['verdict_label']} ({eval_res['passed_count']}/3 項)\n"
        f"收盤：{close_p:.2f} ({chg:+.2f} / {pct:+.2f}%)\n"
        f"融資：{m_diff:+,} 張（3日 {m_diff_3d:+,} / 餘 {m_bal:,} / 券資比 {sm_ratio:.1f}%）\n"
        f"CB 券償：今日 {repay_today:,} 張 / 近5日 {repay_5d:,} 張（未轉 {cb_rem_txt}）\n"
        f"短打融資：{short_grp}\n"
        f"波段實戶：{accum_grp}\n"
        f"CB對手盤：{counter_grp}\n"
        f"建議：{eval_res['action_hint']}\n"
        f"日報：{report_url}"
    )
    return alt_text, bubble, fallback_text


def main():
    parser = argparse.ArgumentParser(description="9933 CTCI post-market Margin/CB/Whale LINE radar")
    parser.add_argument("--dry-run", action="store_true", help="Print card summary without pushing to LINE")
    parser.add_argument("--text-only", action="store_true", help="Send plain-text fallback message")
    parser.add_argument("--db-path", type=str, default="data/chips.db", help="Path to SQLite chips.db")
    args = parser.parse_args()

    price_info = fetch_ctci_price_snapshot()
    margin_info = fetch_ctci_margin_5d()
    anchor_date = margin_info.get("iso_date") or price_info["trade_date"]
    broker_moves = fetch_watched_broker_moves(anchor_date, db_path=args.db_path)
    cb_ctx = evaluate_cb_context(
        STOCK_ID,
        current_price=price_info["close"],
        margin_data=margin_info,
        anchor_date=anchor_date,
    )
    eval_res = evaluate_ctci_radar(price_info, margin_info, cb_ctx, broker_moves)
    alt_text, bubble, fallback_text = build_ctci_radar_flex(
        price_info, margin_info, cb_ctx, broker_moves, eval_res
    )

    print("=== 9933 POST-MARKET RADAR ===")
    print("altText:", alt_text)
    print("verdict:", eval_res["verdict_label"], f"({eval_res['passed_count']}/3)")
    print("broker_moves:", json.dumps(broker_moves, ensure_ascii=False))
    print("fallback_text:\n" + fallback_text)

    if args.dry_run:
        print("flexBubble bytes:", len(json.dumps(bubble, ensure_ascii=False).encode("utf-8")))
        print("[DRY RUN] 已略過實際發送 LINE。")
        return

    if args.text_only:
        res = send_line_push(fallback_text, sender_name="JK 金牛9933雷達")
    else:
        res = send_line_flex(alt_text, bubble, fallback_text=fallback_text, sender_name="JK 金牛9933雷達")
    print("LINE push result:", json.dumps(res, ensure_ascii=False))
    if not res.get("ok"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
