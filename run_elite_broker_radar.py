"""
Strategy 3 Daily Report — Elite Broker Reverse Radar (由人找股日報)
==================================================================
Scans our empirically certified elite broker branches across the entire TWSE/TPEx
market via Fubon `zgb0.djhtm` (amount mode `c=B`, in thousands NTD), cross-checks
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

from src.collector import fetch_latest_trade_date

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


def fetch_market_master() -> Dict[str, Dict[str, Any]]:
    """Fetch TWSE + TPEx regular stock master: name, market, capital_yi, close, vol_lots, CB badge."""
    master: Dict[str, Dict[str, Any]] = {}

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
                "vol_lots": 0,
                "cbs": [],
            }
    except Exception as e:
        print(f"[WARN] TPEx mopsfin_t187ap03_O 失敗: {e}")

    # 2. Latest close price & volume
    try:
        for row in _fetch_json("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"):
            sid = str(row.get("Code", "")).strip()
            if sid in master:
                master[sid]["price"] = _fnum(row.get("ClosingPrice"))
                master[sid]["vol_lots"] = int(_fnum(row.get("TradeVolume")) // 1000)
    except Exception as e:
        print(f"[WARN] TWSE STOCK_DAY_ALL 失敗: {e}")

    try:
        for row in _fetch_json("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"):
            sid = str(row.get("SecuritiesCompanyCode", "")).strip()
            if sid in master:
                master[sid]["price"] = _fnum(row.get("Close"))
                master[sid]["vol_lots"] = int(_fnum(row.get("TradingShares")) // 1000)
    except Exception as e:
        print(f"[WARN] TPEx daily_close_quotes 失敗: {e}")

    # 3. Active CBs (1 call covers TWSE + TPEx)
    try:
        today_dt = datetime.datetime.now(TW_TZ).date()
        for row in _fetch_json("https://www.tpex.org.tw/openapi/v1/bond_ISSBD5_data"):
            sid = str(row.get("IssuerCode", "")).strip()
            if sid not in master:
                continue
            out_amt = _fnum(row.get("OutstandingAmount"))
            iss_amt = _fnum(row.get("IssueAmount"))
            if out_amt <= 0:
                continue
            mat_raw = str(row.get("MaturityDate", "")).strip()
            if len(mat_raw) == 8 and mat_raw.isdigit():
                mat_d = datetime.date(int(mat_raw[:4]), int(mat_raw[4:6]), int(mat_raw[6:8]))
                if mat_d < today_dt:
                    continue
            iss_raw = str(row.get("IssueDate", "")).strip()
            age_days = 9999
            if len(iss_raw) == 8 and iss_raw.isdigit():
                iss_d = datetime.date(int(iss_raw[:4]), int(iss_raw[4:6]), int(iss_raw[6:8]))
                age_days = (today_dt - iss_d).days
            master[sid]["cbs"].append({
                "name": str(row.get("ShortName", "")).strip(),
                "out_yi": round(out_amt / 1e8, 1),
                "rem_pct": round(out_amt / iss_amt * 100.0, 1) if iss_amt else 0.0,
                "init_conv": _fnum(row.get("Conversion/ExchangePriceAtIssuance")),
                "age_days": age_days,
            })
    except Exception as e:
        print(f"[WARN] TPEx CB bond_ISSBD5_data 失敗: {e}")

    return master


def classify_cb_badge(info: Dict[str, Any]) -> Tuple[str, str]:
    """Return (label, tone) for CB status per twse-chip-forensics v1.3."""
    cbs = info.get("cbs") or []
    if not cbs:
        return "無CB", "clean"
    price = float(info.get("price") or 0.0)
    has_deep_otm_new = False
    has_itm = False
    has_catalyst = False
    all_cleared = True
    for cb in cbs:
        rem = cb["rem_pct"]
        conv = cb["init_conv"]
        ratio = (price / conv) if (price > 0 and conv > 0) else 0.0
        if rem >= 25.0:
            all_cleared = False
        if rem >= 95.0 and cb["age_days"] <= 365 and 0 < ratio < 0.70:
            has_deep_otm_new = True
        elif rem >= 30.0 and ratio >= 1.15:
            has_itm = True
        elif rem >= 40.0 and 0.80 <= ratio <= 1.08:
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


def fetch_zgb0(bhid: str, b_code: str, start_date: str, end_date: str, master: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Reverse-query Fubon `zgb0.djhtm` (amount mode `c=B`, raw units = thousands NTD).
    Filters strictly to regular 4-digit TWSE/TPEx stocks in `master` (excludes ETFs/warrants).
    """
    url = (
        f"https://fubon-ebrokerdj.fbs.com.tw/z/zg/zgb/zgb0.djhtm"
        f"?a={bhid}&b={b_code}&c=B&e={start_date}&f={end_date}"
    )
    rows: List[Dict[str, Any]] = []
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        raw = urllib.request.urlopen(req, timeout=18).read()
        page = raw.decode("big5", errors="ignore")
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
        print(f"[WARN] zgb0 ({bhid}/{b_code} {start_date}..{end_date}) 失敗: {exc}")
    return rows


def aggregate_signals(
    broker_rows_map: Dict[str, List[Dict[str, Any]]],
    master: Dict[str, Dict[str, Any]],
    watchlist_ids: set,
    today_1d_map: Optional[Dict[str, float]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Return (smallcap_buys, allcap_buys, sell_warnings)."""
    buy_agg: Dict[str, Dict[str, Any]] = {}
    sell_agg: Dict[str, Dict[str, Any]] = {}

    for bname, rows in broker_rows_map.items():
        for r in rows:
            sid = r["sid"]
            net_wan = r["net_wan"]
            if net_wan >= 500:  # >= 500萬 net buy
                ent = buy_agg.setdefault(sid, {"sid": sid, "net_wan": 0.0, "buy_wan": 0.0, "sell_wan": 0.0, "brokers": []})
                ent["net_wan"] += net_wan
                ent["buy_wan"] += r["buy_wan"]
                ent["sell_wan"] += r["sell_wan"]
                ent["brokers"].append({"name": bname, "net_wan": net_wan, "purity": r["buy_purity"]})
            elif net_wan <= -500:  # >= 500萬 net sell
                ent = sell_agg.setdefault(sid, {"sid": sid, "net_wan": 0.0, "buy_wan": 0.0, "sell_wan": 0.0, "brokers": []})
                ent["net_wan"] += net_wan
                ent["buy_wan"] += r["buy_wan"]
                ent["sell_wan"] += r["sell_wan"]
                ent["brokers"].append({"name": bname, "net_wan": net_wan, "purity": r["sell_purity"]})

    def _enrich(agg: Dict[str, Dict[str, Any]], is_buy: bool) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for sid, ent in agg.items():
            info = master[sid]
            tot = ent["buy_wan"] + ent["sell_wan"]
            purity = ((ent["buy_wan"] / tot) if is_buy else (ent["sell_wan"] / tot)) * 100.0 if tot > 0 else 0.0
            cb_label, cb_tone = classify_cb_badge(info)
            b_cnt = len(ent["brokers"])
            net_abs = abs(ent["net_wan"])
            cap = info["cap_yi"]
            d1_net = (today_1d_map or {}).get(sid, 0.0)
            # Filter minor noise
            if net_abs < 1000:  # < 1,000萬
                continue
            score = b_cnt * 28.0 + min(purity, 100.0) * 0.45 + min(net_abs / 1000.0, 20.0) * 1.6
            if cap <= 35.0:
                score += 18.0
            if is_buy and d1_net >= 500:
                score += 10.0
            if is_buy and cb_tone == "danger":
                score -= 28.0
            ent["brokers"].sort(key=lambda x: -abs(x["net_wan"]))
            out.append({
                "sid": sid,
                "name": info["name"],
                "mkt": info["mkt"],
                "cap_yi": cap,
                "price": info["price"],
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
                "score": round(score, 1),
            })
        out.sort(key=lambda x: (-x["score"], -abs(x["net_wan"])))
        return out

    all_buys = _enrich(buy_agg, is_buy=True)
    smallcap_buys = [x for x in all_buys if 0 < x["cap_yi"] <= 35.0]
    largecap_buys = [x for x in all_buys if x["cap_yi"] > 35.0]
    sells = _enrich(sell_agg, is_buy=False)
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
        "neutral": ("#f3f4f6", "#4b5563"),
    }
    bg, fg = colors.get(tone, ("#f3f4f6", "#4b5563"))
    return f'<span class="pill" style="background:{bg};color:{fg};">{html.escape(label)}</span>'


def _render_table_rows(items: List[Dict[str, Any]], is_buy: bool, show_d1: bool = False) -> str:
    if not items:
        return '<tr><td colspan="7" class="empty">今日無符合條件標的</td></tr>'
    trs = []
    for x in items:
        wl_badge = ' <span class="pill pill-wl">自選</span>' if x["in_watchlist"] else ""
        co_badge = f' <span class="pill pill-co">{x["broker_count"]}家共振</span>' if x["broker_count"] >= 2 else ""
        b_list = "、".join(
            f'{html.escape(b["name"])}({_fmt_amt(b["net_wan"])}/{b["purity"]:.0f}%)'
            for b in x["brokers"]
        )
        d1_col = ""
        if show_d1:
            d1_v = x["d1_net_wan"]
            d1_txt = f'<span style="color:#d93025;font-weight:700;">🔥{_fmt_amt(d1_v)}</span>' if d1_v >= 500 else (f'<span style="color:#059669;">{_fmt_amt(d1_v)}</span>' if d1_v <= -500 else "—")
            d1_col = f'<td class="num">{d1_txt}</td>'
        amt_color = "#d93025" if is_buy else "#059669"
        trs.append(
            f"<tr>"
            f'<td><strong>{html.escape(x["sid"])} {html.escape(x["name"])}</strong><span class="mkt">[{x["mkt"]}]</span>{wl_badge}{co_badge}</td>'
            f'<td class="num">{x["cap_yi"]:.1f}億</td>'
            f'<td class="num">{x["price"]:.1f}</td>'
            f'<td>{_cb_pill(x["cb_label"], x["cb_tone"])}</td>'
            f'<td class="num" style="color:{amt_color};font-weight:700;">{_fmt_amt(x["net_wan"])}<div class="subnum">純度 {x["purity"]:.0f}%</div></td>'
            f"{d1_col}"
            f'<td class="brokers">{b_list}</td>'
            f"</tr>"
        )
    return "".join(trs)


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
) -> str:
    tw_now = datetime.datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M")
    top3_sc = small_10d[:3]
    top3_sells = [x for x in sells_10d if x["in_watchlist"]][:2] or sells_10d[:2]

    hl_buys = "、".join(
        f'{x["sid"]} {x["name"]}({_fmt_amt(x["net_wan"])}/{x["broker_count"]}家)'
        for x in top3_sc
    ) or "無符合小股本重押標的"
    hl_sells = "、".join(
        f'{x["sid"]} {x["name"]}({_fmt_amt(x["net_wan"])})'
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
            return f'<li><span class="cname">{r["sid"]} {html.escape(info["name"])} <small>({info["cap_yi"]:.0f}億)</small></span><span class="{c_cls}">{_fmt_amt(r["net_wan"])} / {pur:.0f}%</span></li>'
        broker_cards.append(
            f'<div class="bcard">'
            f'<div class="bhead"><strong>{html.escape(bn)}</strong><span class="pill pill-role">{html.escape(bm["role"])}</span></div>'
            f'<div class="bproof">{html.escape(bm["proof"])}</div>'
            f'<div class="blbl">⚡ 今日買超 (1D)</div><ul class="blist">{"".join(_fmt_row(r) for r in b1) or "<li class=empty>無大單</li>"}</ul>'
            f'<div class="blbl">🟢 近 10 日買超</div><ul class="blist">{"".join(_fmt_row(r) for r in b10) or "<li class=empty>無大單</li>"}</ul>'
            f'<div class="blbl">🔴 近 10 日賣超</div><ul class="blist">{"".join(_fmt_row(r) for r in s10) or "<li class=empty>無大單</li>"}</ul>'
            f'</div>'
        )

    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>策略三：神算分點反向選股日報 ({anchor_date})</title>
  <style>
    :root {{ --navy:#162238; --navy2:#1e2f4d; --bg:#f3f5f9; --card:#fff; --border:#e5e7eb; --text:#111827; --muted:#6b7280; --red:#d93025; --green:#059669; }}
    * {{ box-sizing:border-box; }}
    body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Noto Sans TC","Microsoft JhengHei",sans-serif; background:var(--bg); color:var(--text); line-height:1.45; }}
    header {{ background:linear-gradient(135deg,var(--navy),var(--navy2)); color:#fff; padding:18px 16px; }}
    .wrap {{ max-width:1120px; margin:0 auto; padding:0 12px; }}
    .htop {{ display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:8px; }}
    h1 {{ margin:0; font-size:1.25rem; }}
    .back {{ color:#c5d4ec; text-decoration:none; font-size:0.85rem; border:1px solid rgba(255,255,255,.25); padding:4px 10px; border-radius:8px; }}
    .sub {{ font-size:0.82rem; color:#c5d4ec; margin-top:6px; }}
    .exec {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(260px,1fr)); gap:10px; margin:14px 0; }}
    .ecard {{ background:var(--card); border-radius:12px; padding:12px 14px; border-left:4px solid var(--red); box-shadow:0 1px 4px rgba(0,0,0,.06); }}
    .ecard.sell {{ border-left-color:var(--green); }}
    .ecard .k {{ font-size:0.78rem; color:var(--muted); font-weight:700; }}
    .ecard .v {{ font-size:0.95rem; font-weight:700; margin-top:4px; }}
    section.panel {{ background:var(--card); border-radius:12px; padding:14px; margin:12px 0; box-shadow:0 1px 4px rgba(0,0,0,.05); overflow-x:auto; }}
    section.panel h2 {{ margin:0 0 10px; font-size:1.02rem; display:flex; align-items:center; gap:6px; }}
    table {{ width:100%; border-collapse:collapse; font-size:0.84rem; min-width:680px; }}
    th, td {{ padding:8px 8px; border-bottom:1px solid var(--border); text-align:left; vertical-align:top; }}
    th {{ background:#f8fafc; color:#334155; font-size:0.78rem; white-space:nowrap; }}
    td.num {{ text-align:right; white-space:nowrap; }}
    .subnum {{ font-size:0.72rem; color:var(--muted); }}
    .mkt {{ font-size:0.72rem; color:var(--muted); margin-left:3px; }}
    .brokers {{ font-size:0.78rem; color:#334155; }}
    .pill {{ display:inline-block; font-size:0.7rem; font-weight:700; padding:1px 6px; border-radius:999px; white-space:nowrap; }}
    .pill-wl {{ background:#dbeafe; color:#1e40af; margin-left:4px; }}
    .pill-co {{ background:#fee2e2; color:#b91c1c; margin-left:4px; }}
    .pill-role {{ background:#eef2ff; color:#3730a3; }}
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
  </style>
</head>
<body>
  <header>
    <div class="wrap">
      <div class="htop">
        <h1>🕵️ 策略三：神算分點反向選股日報（由人找股）</h1>
        <a class="back" href="../../index.html">← 回戰報總覽</a>
      </div>
      <div class="sub">交易基準日：{html.escape(anchor_date)}｜監控 {len(brokers_meta)} 家認證神算分點｜已排除 ETF 與權值雜訊｜產出時間：{tw_now}</div>
    </div>
  </header>
  <main class="wrap">
    <div class="exec">
      <div class="ecard">
        <div class="k">🔥 3 秒結論：小股本（≤35 億）重押 Top 3</div>
        <div class="v">{html.escape(hl_buys)}</div>
      </div>
      <div class="ecard sell">
        <div class="k">⚠️ 3 秒警示：神算賣頂／調節焦點</div>
        <div class="v">{html.escape(hl_sells)}</div>
      </div>
    </div>

    <section class="panel">
      <h2>🔥 一、近 10 日「小股本（≤35 億）高純度重押榜」</h2>
      <table>
        <thead><tr><th>標的</th><th class="num">股本</th><th class="num">收盤</th><th>CB 狀態</th><th class="num">合計淨買</th><th class="num">今日(1D)</th><th>參與神算分點（金額/買純度）</th></tr></thead>
        <tbody>{_render_table_rows(small_10d[:18], is_buy=True, show_d1=True)}</tbody>
      </table>
    </section>

    <section class="panel">
      <h2>⚡ 二、今日（{html.escape(anchor_date)}）單日突襲買超快訊</h2>
      <table>
        <thead><tr><th>標的</th><th class="num">股本</th><th class="num">收盤</th><th>CB 狀態</th><th class="num">單日淨買</th><th>出手神算分點（金額/買純度）</th></tr></thead>
        <tbody>{_render_table_rows(small_1d[:12], is_buy=True, show_d1=False)}</tbody>
      </table>
    </section>

    <section class="panel">
      <h2>🔴 三、認證神手「高檔大賣避險榜」（近 10 日｜自選股置頂）</h2>
      <table>
        <thead><tr><th>標的</th><th class="num">股本</th><th class="num">收盤</th><th>CB 狀態</th><th class="num">合計淨賣</th><th>調節神算分點（金額/賣純度）</th></tr></thead>
        <tbody>{_render_table_rows(sells_10d[:15], is_buy=False, show_d1=False)}</tbody>
      </table>
    </section>

    <section class="panel">
      <h2>⚡ 四、今日（{html.escape(anchor_date)}）單日突襲賣超警戒</h2>
      <table>
        <thead><tr><th>標的</th><th class="num">股本</th><th class="num">收盤</th><th>CB 狀態</th><th class="num">單日淨賣</th><th>倒貨神算分點（金額/賣純度）</th></tr></thead>
        <tbody>{_render_table_rows(sells_1d[:10], is_buy=False, show_d1=False)}</tbody>
      </table>
    </section>

    <details class="panel">
      <summary>🏦 五、大型／權值股（&gt;35 億）同步買超動向（共 {len(large_10d)} 檔，點此展開）</summary>
      <table style="margin-top:10px;">
        <thead><tr><th>標的</th><th class="num">股本</th><th class="num">收盤</th><th>CB 狀態</th><th class="num">合計淨買</th><th class="num">今日(1D)</th><th>參與神算分點</th></tr></thead>
        <tbody>{_render_table_rows(large_10d[:15], is_buy=True, show_d1=True)}</tbody>
      </table>
    </details>

    <section class="panel">
      <h2>🧩 六、{len(brokers_meta)} 大認證神算分點逐家明細</h2>
      <div class="bgrid">{"".join(broker_cards)}</div>
    </section>
  </main>
  <footer>資料來源：Fubon zgb0 券商反向明細＋TWSE/TPEx 官方股本與 CB OpenAPI｜規則依據：twse-chip-forensics v1.3（僅供研究參考，進場前仍須核對均線與券償）</footer>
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

    anchor_dt = datetime.date.fromisoformat(anchor)
    start_10d = (anchor_dt - datetime.timedelta(days=14)).isoformat()

    reg = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    brokers_meta = reg["brokers"]
    watchlist_ids = load_watchlist_ids()
    print(f"[INFO] 策略三反向掃描開始｜基準日={anchor}｜區間10D={start_10d}..{anchor}｜分點數={len(brokers_meta)}")

    master = fetch_market_master()
    print(f"[INFO] 已載入上市櫃一般股主檔：{len(master)} 檔")

    per_broker_1d: Dict[str, List[Dict[str, Any]]] = {}
    per_broker_10d: Dict[str, List[Dict[str, Any]]] = {}
    today_1d_tot: Dict[str, float] = {}

    for bm in brokers_meta:
        bn, bhid, bc = bm["broker_name"], bm["bhid"], bm["b_code"]
        time.sleep(0.2)
        r1 = fetch_zgb0(bhid, bc, anchor, anchor, master)
        time.sleep(0.2)
        r10 = fetch_zgb0(bhid, bc, start_10d, anchor, master)
        per_broker_1d[bn] = r1
        per_broker_10d[bn] = r10
        for row in r1:
            today_1d_tot[row["sid"]] = today_1d_tot.get(row["sid"], 0.0) + row["net_wan"]
        print(f"  ✓ {bn:10s} | 1D={len(r1):2d} 檔 | 10D={len(r10):2d} 檔")

    small_10d, large_10d, sells_10d = aggregate_signals(per_broker_10d, master, watchlist_ids, today_1d_map=today_1d_tot)
    small_1d, _, sells_1d = aggregate_signals(per_broker_1d, master, watchlist_ids, today_1d_map=today_1d_tot)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    ymd = anchor.replace("-", "")
    html_name = f"elite_broker_daily_{ymd}.html"
    html_path = OUT_DIR / html_name
    html_content = build_html_report(
        anchor, brokers_meta, small_10d, large_10d, sells_10d, small_1d, sells_1d,
        per_broker_1d, per_broker_10d, master
    )
    html_path.write_text(html_content, encoding="utf-8")

    summary = {
        "trade_date": anchor,
        "report_href": f"reports/elite_radar/{html_name}",
        "broker_count": len(brokers_meta),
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
    print("=== Top 5 小股本(≤35億) 10D 重押 ===")
    for x in small_10d[:5]:
        print(f"  {x['sid']} {x['name']:6s} ({x['cap_yi']:4.1f}億) 收{x['price']:.1f} {x['cb_label']} | {_fmt_amt(x['net_wan'])} 純度{x['purity']:.0f}% 共振{x['broker_count']}家 | 1D={_fmt_amt(x['d1_net_wan'])} | {[b['name'] for b in x['brokers']]}")
    print("=== Top 5 單日突襲買超(1D) ===")
    for x in small_1d[:5]:
        print(f"  {x['sid']} {x['name']:6s} ({x['cap_yi']:4.1f}億) 收{x['price']:.1f} {x['cb_label']} | {_fmt_amt(x['net_wan'])} 純度{x['purity']:.0f}% | {[b['name'] for b in x['brokers']]}")
    print("=== Top 5 賣超警戒(10D, 自選優先) ===")
    for x in sells_10d[:5]:
        print(f"  {x['sid']} {x['name']:6s} ({x['cap_yi']:4.1f}億) {'[自選]' if x['in_watchlist'] else ''} | {_fmt_amt(x['net_wan'])} 純度{x['purity']:.0f}% | {[b['name'] for b in x['brokers']]}")


if __name__ == "__main__":
    main()
