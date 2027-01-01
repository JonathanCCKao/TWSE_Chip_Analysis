"""
TWSE Chip Report Portal Builder
===============================
Generates a mobile-first, UX-optimized `index.html` portal at the repository root
so GitHub Pages (`https://jonathancckao.github.io/TWSE_Chip_Analysis/`) opens a
clean, searchable dashboard linking to the latest daily, weekly, and screener reports.
"""

import argparse
import datetime
import html
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional, Tuple

CORE_PRIORITY_IDS = ["9933", "2301", "2404", "6782", "3293", "3491", "6670"]
FALLBACK_STOCK_NAMES: Dict[str, str] = {
    "1232": "大統益",
    "1303": "南亞",
    "1476": "儒鴻",
    "2301": "光寶科",
    "2376": "技嘉",
    "2404": "漢唐",
    "2474": "可成",
    "2603": "長榮",
    "2618": "長榮航",
    "3005": "神基",
    "3105": "穩懋",
    "3293": "鈊象",
    "3491": "昇達科",
    "3706": "神達",
    "3717": "聯嘉投控",
    "6235": "華孚",
    "6271": "同欣電",
    "6472": "保瑞",
    "6670": "復盛應用",
    "6782": "視陽",
    "9933": "中鼎",
}

_DATE_RE = re.compile(r"(\d{8})(?=\.html$)", re.IGNORECASE)
_STOCK_REPORT_RE = re.compile(r"^(daily|weekly)_report_([^_]+)_(\d{8})\.html$", re.IGNORECASE)
_TITLE_NAME_RE = re.compile(r"<(?:h1|title)[^>]*>([^<]+)</(?:h1|title)>", re.IGNORECASE)


def _fmt_date(yyyymmdd: str, short: bool = False) -> str:
    if len(yyyymmdd) == 8 and yyyymmdd.isdigit():
        if short:
            return f"{yyyymmdd[4:6]}/{yyyymmdd[6:8]}"
        return f"{yyyymmdd[:4]}-{yyyymmdd[4:6]}-{yyyymmdd[6:8]}"
    return yyyymmdd


def parse_watchlist(watchlist_path: Path) -> Tuple[List[str], Dict[str, str]]:
    """Return ordered stock IDs and ID->name map from `watchlist.txt`."""
    ordered_ids: List[str] = []
    names: Dict[str, str] = {}
    if not watchlist_path.exists():
        return ordered_ids, names

    for raw in watchlist_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("["):
            continue
        # Strip optional @日報 / @週報 suffix
        line = re.sub(r"@\S+", "", line).strip()
        m = re.match(r"^([0-9A-Za-z]+)\s*(.*)$", line)
        if not m:
            continue
        sid = m.group(1).strip()
        name = m.group(2).strip()
        if sid and sid not in ordered_ids:
            ordered_ids.append(sid)
        if sid and name:
            names[sid] = name
    return ordered_ids, names


def _infer_name_from_html(html_path: Path, sid: str) -> str:
    """Best-effort extract Chinese stock name from `<title>` or `<h1>` of an HTML report."""
    try:
        head = html_path.read_text(encoding="utf-8", errors="ignore")[:4096]
        for m in _TITLE_NAME_RE.finditer(head):
            txt = re.sub(r"\s+", " ", m.group(1)).strip()
            # Common patterns: "9933 中鼎 籌碼...", "中鼎 (9933) ..."
            m1 = re.search(rf"\b{re.escape(sid)}\s+([\u4e00-\u9fffA-Za-z0-9\-]+)", txt)
            if m1:
                cand = re.sub(r"(籌碼|日報|週報|戰報).*", "", m1.group(1)).strip()
                if cand:
                    return cand
            m2 = re.search(rf"([\u4e00-\u9fff]+)\s*[（(]{re.escape(sid)}[）)]", txt)
            if m2:
                return m2.group(1).strip()
    except Exception:
        pass
    return FALLBACK_STOCK_NAMES.get(sid, "")


def scan_reports(root: Path) -> Tuple[List[Dict[str, str]], Dict[str, Dict[str, List[Dict[str, str]]]]]:
    """Scan `reports/` and return `(screener_reports, stock_reports_by_id)` sorted newest first."""
    reports_dir = root / "reports"
    screeners: List[Dict[str, str]] = []
    stocks: Dict[str, Dict[str, List[Dict[str, str]]]] = defaultdict(lambda: {"daily": [], "weekly": []})

    if not reports_dir.exists():
        return screeners, stocks

    for path in reports_dir.rglob("*.html"):
        if not path.is_file():
            continue
        rel_posix = path.relative_to(root).as_posix()
        parts = path.relative_to(reports_dir).parts
        if not parts:
            continue

        top = parts[0]
        if top.lower() in ("elite_radar", "health", "wave_forensics", "earnings_call"):
            continue
        if top.lower() == "screener":
            if not path.name.lower().startswith("weekly_screener"):
                continue
            dm = _DATE_RE.search(path.name)
            dstr = dm.group(1) if dm else "00000000"
            screeners.append({"date": dstr, "href": rel_posix, "name": path.name})
            continue

        sid = top
        m = _STOCK_REPORT_RE.match(path.name)
        if m:
            kind = m.group(1).lower()
            dstr = m.group(3)
        else:
            kind = "weekly" if "weekly" in path.name.lower() else "daily"
            dm = _DATE_RE.search(path.name)
            dstr = dm.group(1) if dm else "00000000"

        stocks[sid][kind].append({"date": dstr, "href": rel_posix, "name": path.name, "kind": kind})

    screeners.sort(key=lambda x: (x["date"], x["href"]), reverse=True)
    for sid, buckets in stocks.items():
        buckets["daily"].sort(key=lambda x: (x["date"], x["href"]), reverse=True)
        buckets["weekly"].sort(key=lambda x: (x["date"], x["href"]), reverse=True)

    return screeners, stocks


def _resolve_stock_name(
    sid: str,
    watchlist_names: Dict[str, str],
    buckets: Dict[str, List[Dict[str, str]]],
    root: Path,
) -> str:
    if watchlist_names.get(sid):
        return watchlist_names[sid]
    if FALLBACK_STOCK_NAMES.get(sid):
        return FALLBACK_STOCK_NAMES[sid]
    for kind in ("daily", "weekly"):
        if buckets[kind]:
            inferred = _infer_name_from_html(root / buckets[kind][0]["href"], sid)
            if inferred:
                return inferred
    return sid


def _render_stock_card(
    sid: str,
    name: str,
    buckets: Dict[str, List[Dict[str, str]]],
    is_core: bool = False,
) -> str:
    daily_list = buckets["daily"]
    weekly_list = buckets["weekly"]
    latest_daily = daily_list[0] if daily_list else None
    latest_weekly = weekly_list[0] if weekly_list else None
    latest_date = max(
        latest_daily["date"] if latest_daily else "",
        latest_weekly["date"] if latest_weekly else "",
    )

    core_badge = '<span class="pill pill-core">核心追蹤</span>' if is_core else ""
    date_badge = f'<span class="pill pill-date">更新 {_fmt_date(latest_date, short=True)}</span>' if latest_date else ""

    if latest_daily:
        daily_btn = (
            f'<a class="btn btn-primary" href="{html.escape(latest_daily["href"])}">'
            f'📈 最新日報 ({_fmt_date(latest_daily["date"], short=True)})</a>'
        )
    else:
        daily_btn = '<span class="btn btn-disabled">📈 尚無日報</span>'

    if latest_weekly:
        weekly_btn = (
            f'<a class="btn btn-secondary" href="{html.escape(latest_weekly["href"])}">'
            f'📊 最新週報 ({_fmt_date(latest_weekly["date"], short=True)})</a>'
        )
    else:
        weekly_btn = '<span class="btn btn-disabled">📊 尚無週報</span>'

    # Combine up to 10 most recent historical items (excluding the 2 primary buttons? Include recent 10 cleanly with tags)
    combined = []
    for item in daily_list[:8]:
        combined.append(("日報", "tag-daily", item))
    for item in weekly_list[:6]:
        combined.append(("週報", "tag-weekly", item))
    combined.sort(key=lambda x: (x[2]["date"], x[0]), reverse=True)
    history_items = combined[:10]

    history_html = ""
    if history_items:
        rows = []
        for label, cls, item in history_items:
            rows.append(
                f'<li><a href="{html.escape(item["href"])}">'
                f'<span class="tag {cls}">{label}</span>'
                f'<span>{_fmt_date(item["date"])}</span>'
                f'<span class="arrow">›</span></a></li>'
            )
        total_cnt = len(daily_list) + len(weekly_list)
        history_html = f"""
        <details class="history">
          <summary>歷史戰報（共 {total_cnt} 份，檢視近 {len(history_items)} 筆）</summary>
          <ul class="history-list">{''.join(rows)}</ul>
        </details>"""

    search_key = html.escape(f"{sid} {name}".lower())
    card_cls = "card card-core" if is_core else "card"
    return f"""
      <article class="{card_cls}" data-stock="{search_key}">
        <div class="card-head">
          <div class="stock-title">
            <span class="sid">{html.escape(sid)}</span>
            <span class="sname">{html.escape(name)}</span>
          </div>
          <div class="pills">{core_badge}{date_badge}</div>
        </div>
        <div class="actions">
          {daily_btn}
          {weekly_btn}
        </div>
        {history_html}
      </article>"""


def _scan_elite_radar(root: Path) -> List[Dict[str, str]]:
    """Scan `reports/elite_radar/elite_broker_daily_*.html` newest first."""
    d = root / "reports" / "elite_radar"
    out: List[Dict[str, str]] = []
    if not d.exists():
        return out
    for p in d.glob("elite_broker_daily_*.html"):
        if not p.is_file():
            continue
        dm = _DATE_RE.search(p.name)
        dstr = dm.group(1) if dm else "00000000"
        out.append({"date": dstr, "href": p.relative_to(root).as_posix(), "name": p.name})
    out.sort(key=lambda x: (x["date"], x["href"]), reverse=True)
    return out


def _scan_elite_calibrations(root: Path) -> List[Dict[str, str]]:
    """Scan `reports/elite_radar/calibration/calibration_*.html` newest first."""
    d = root / "reports" / "elite_radar" / "calibration"
    out: List[Dict[str, str]] = []
    if not d.exists():
        return out
    month_re = re.compile(r"calibration_(\d{6})\.html$", re.IGNORECASE)
    for p in d.glob("calibration_*.html"):
        if not p.is_file():
            continue
        mm = month_re.search(p.name)
        mstr = mm.group(1) if mm else "000000"
        out.append({"month": mstr, "href": p.relative_to(root).as_posix(), "name": p.name})
    out.sort(key=lambda x: (x["month"], x["href"]), reverse=True)
    return out


def build_portal_html(root: Path) -> str:
    """Build complete responsive HTML string for `index.html`."""
    wl_ids, wl_names = parse_watchlist(root / "watchlist.txt")
    screeners, stocks = scan_reports(root)

    # Latest report date across all scanned reports
    all_dates = [s["date"] for s in screeners[:1] if s["date"].isdigit()]
    for buckets in stocks.values():
        for kind in ("daily", "weekly"):
            if buckets[kind] and buckets[kind][0]["date"].isdigit():
                all_dates.append(buckets[kind][0]["date"])
    latest_overall = _fmt_date(max(all_dates)) if all_dates else "尚無資料"

    # Active watchlist order: live watchlist.txt first (plus legacy core fallback if empty), then core priority IDs
    core_ids: List[str] = []
    for wid in wl_ids:
        if wid not in core_ids:
            core_ids.append(wid)
    for cid in CORE_PRIORITY_IDS:
        if cid not in core_ids:
            core_ids.append(cid)
    core_id_set = set(core_ids)

    active_ids: List[str] = []
    for cid in core_ids:
        if cid in wl_ids or cid in stocks:
            active_ids.append(cid)
    for wid in wl_ids:
        if wid not in active_ids:
            active_ids.append(wid)

    archived_ids = sorted([sid for sid in stocks.keys() if sid not in active_ids])

    # Screener section
    if screeners:
        latest_sc = screeners[0]
        past_sc_items = "".join(
            f'<li><a href="{html.escape(s["href"])}"><span class="tag tag-screener">掃描</span>'
            f'<span>{_fmt_date(s["date"])}</span><span class="arrow">›</span></a></li>'
            for s in screeners[1:9]
        )
        past_sc_html = (
            f'<details class="history"><summary>歷屆潛力股掃描（近 {min(8, len(screeners)-1)} 期）</summary>'
            f'<ul class="history-list">{past_sc_items}</ul></details>'
            if len(screeners) > 1
            else ""
        )
        screener_section = f"""
        <section class="screener-card">
          <div class="screener-main">
            <div>
              <div class="screener-kicker">🔥 本週量化嚴選潛力標的</div>
              <h2>潛力股籌碼掃描週報</h2>
              <div class="screener-meta">最新掃描基準日：{_fmt_date(latest_sc['date'])}（共收錄 {len(screeners)} 期）</div>
            </div>
            <a class="btn btn-accent" href="{html.escape(latest_sc['href'])}">立即閱讀 ➔</a>
          </div>
          {past_sc_html}
        </section>"""
    else:
        screener_section = ""

    elite_reports = _scan_elite_radar(root)
    elite_cals = _scan_elite_calibrations(root)
    if elite_reports:
        latest_er = elite_reports[0]
        cal_btn_html = ""
        if elite_cals:
            lc = elite_cals[0]
            ml = f"{lc['month'][:4]}-{lc['month'][4:6]}" if len(lc["month"]) == 6 else lc["month"]
            cal_btn_html = (
                f'<a class="btn btn-secondary" href="{html.escape(lc["href"])}" '
                f'style="padding:10px 14px;white-space:nowrap;">🧭 月度校準 ({ml})</a>'
            )
        past_er_items = "".join(
            f'<li><a href="{html.escape(e["href"])}"><span class="tag tag-screener">反向</span>'
            f'<span>{_fmt_date(e["date"])}</span><span class="arrow">›</span></a></li>'
            for e in elite_reports[1:9]
        )
        past_er_html = (
            f'<details class="history"><summary>歷期策略三日報（近 {min(8, len(elite_reports)-1)} 期）</summary>'
            f'<ul class="history-list">{past_er_items}</ul></details>'
            if len(elite_reports) > 1
            else ""
        )
        elite_broker_label = "認證神算分點"
        try:
            reg_path = root / "data" / "elite_brokers_registry.json"
            if reg_path.exists():
                b_cnt = len(json.loads(reg_path.read_text(encoding="utf-8")).get("brokers") or [])
                if b_cnt > 0:
                    elite_broker_label = f"{b_cnt} 大認證分點"
        except Exception:
            pass
        elite_section = f"""
        <section class="screener-card" style="border-left:4px solid #d93025;">
          <div class="screener-main">
            <div>
              <div class="screener-kicker" style="color:#d93025;">🕵️ 策略三：由人找股反向雷達（每日）</div>
              <h2>神算分點反向選股日報</h2>
              <div class="screener-meta">最新基準日：{_fmt_date(latest_er['date'])}（{elite_broker_label}｜已排除 ETF｜共收錄 {len(elite_reports)} 期）</div>
            </div>
            <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">
              {cal_btn_html}
              <a class="btn btn-accent" href="{html.escape(latest_er['href'])}">立即閱讀 ➔</a>
            </div>
          </div>
          {past_er_html}
        </section>"""
    else:
        elite_section = ""

    active_cards = []
    for sid in active_ids:
        buckets = stocks.get(sid, {"daily": [], "weekly": []})
        sname = _resolve_stock_name(sid, wl_names, buckets, root)
        active_cards.append(_render_stock_card(sid, sname, buckets, is_core=(sid in core_id_set)))

    archived_cards = []
    for sid in archived_ids:
        buckets = stocks[sid]
        sname = _resolve_stock_name(sid, wl_names, buckets, root)
        archived_cards.append(_render_stock_card(sid, sname, buckets, is_core=False))

    archived_section = ""
    if archived_cards:
        archived_section = f"""
      <details class="archive-section">
        <summary>📁 歷史／非目前自選追蹤標的（{len(archived_cards)} 檔）</summary>
        <div class="grid archived-grid">
          {''.join(archived_cards)}
        </div>
      </details>"""

    tw_tz = datetime.timezone(datetime.timedelta(hours=8))
    built_at = datetime.datetime.now(tw_tz).strftime("%Y-%m-%d %H:%M")

    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>台股籌碼戰報總覽｜線上互動報告入口</title>
  <style>
    :root {{
      --navy: #162238;
      --navy-2: #1e2f4d;
      --bg: #f3f5f9;
      --card: #ffffff;
      --border: #e5e7eb;
      --text: #111827;
      --muted: #6b7280;
      --red: #d93025;
      --blue: #2563eb;
      --amber-bg: #fff8e1;
      --amber-fg: #92400e;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Noto Sans TC", "Microsoft JhengHei", sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }}
    header {{
      background: linear-gradient(135deg, var(--navy) 0%, var(--navy-2) 100%);
      color: #ffffff;
      padding: 20px 16px 18px;
      box-shadow: 0 2px 10px rgba(22, 34, 56, 0.18);
    }}
    .wrap {{
      max-width: 1080px;
      margin: 0 auto;
    }}
    .header-top {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
    }}
    h1 {{
      margin: 0;
      font-size: 1.3rem;
      letter-spacing: 0.02em;
    }}
    .header-actions {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }}
    .arch-link {{
      display: inline-flex;
      align-items: center;
      gap: 5px;
      text-decoration: none;
      background: rgba(59, 130, 246, 0.24);
      border: 1px solid rgba(147, 197, 253, 0.55);
      padding: 4px 11px;
      border-radius: 999px;
      font-size: 0.78rem;
      font-weight: 700;
      color: #ffffff;
    }}
    .arch-link:hover {{
      background: rgba(59, 130, 246, 0.42);
    }}
    .status-pill {{
      background: rgba(255, 255, 255, 0.14);
      border: 1px solid rgba(255, 255, 255, 0.2);
      padding: 4px 10px;
      border-radius: 999px;
      font-size: 0.78rem;
      color: #e2e8f0;
    }}
    .sub {{
      margin: 6px 0 12px;
      font-size: 0.85rem;
      color: #c5d4ec;
    }}
    .search-box {{
      width: 100%;
      max-width: 420px;
      padding: 10px 14px;
      border-radius: 10px;
      border: 1px solid rgba(255, 255, 255, 0.22);
      background: rgba(255, 255, 255, 0.12);
      color: #ffffff;
      font-size: 0.95rem;
      outline: none;
    }}
    .search-box::placeholder {{ color: #cbd5e1; }}
    .search-box:focus {{ background: rgba(255, 255, 255, 0.18); border-color: #93c5fd; }}
    main {{
      padding: 16px;
    }}
    .screener-card {{
      background: var(--card);
      border: 1px solid #fde68a;
      border-left: 5px solid #ea580c;
      border-radius: 12px;
      padding: 16px;
      margin-bottom: 18px;
      box-shadow: 0 2px 8px rgba(0, 0, 0, 0.04);
    }}
    .screener-main {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
    }}
    .screener-kicker {{
      font-size: 0.78rem;
      font-weight: 700;
      color: #c2410c;
      margin-bottom: 2px;
    }}
    .screener-card h2 {{
      margin: 0;
      font-size: 1.12rem;
    }}
    .screener-meta {{
      font-size: 0.82rem;
      color: var(--muted);
      margin-top: 2px;
    }}
    .section-title {{
      font-size: 0.95rem;
      font-weight: 700;
      color: #334155;
      margin: 6px 0 12px;
      display: flex;
      justify-content: space-between;
      align-items: center;
    }}
    .grid {{
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(300px, 1fr));
      gap: 14px;
    }}
    .card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 14px;
      box-shadow: 0 1px 4px rgba(0, 0, 0, 0.03);
      display: flex;
      flex-direction: column;
      gap: 10px;
    }}
    .card-core {{
      border-color: #bfdbfe;
      box-shadow: 0 2px 8px rgba(37, 99, 235, 0.08);
    }}
    .card-head {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
    }}
    .stock-title {{
      display: flex;
      align-items: baseline;
      gap: 6px;
    }}
    .sid {{
      font-size: 1.12rem;
      font-weight: 800;
      color: var(--navy);
    }}
    .sname {{
      font-size: 1.05rem;
      font-weight: 700;
    }}
    .pills {{
      display: flex;
      gap: 5px;
      flex-wrap: wrap;
      justify-content: flex-end;
    }}
    .pill {{
      font-size: 0.72rem;
      font-weight: 700;
      padding: 2px 7px;
      border-radius: 999px;
      white-space: nowrap;
    }}
    .pill-core {{
      background: #fee2e2;
      color: var(--red);
    }}
    .pill-date {{
      background: #f1f5f9;
      color: #475569;
    }}
    .actions {{
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 8px;
    }}
    .btn {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-height: 44px;
      padding: 8px 10px;
      border-radius: 8px;
      font-size: 0.86rem;
      font-weight: 700;
      text-decoration: none;
      text-align: center;
      transition: opacity 0.15s ease;
    }}
    .btn:active {{ opacity: 0.8; }}
    .btn-primary {{
      background: var(--navy);
      color: #ffffff;
    }}
    .btn-secondary {{
      background: #eff6ff;
      color: #1d4ed8;
      border: 1px solid #bfdbfe;
    }}
    .btn-accent {{
      background: var(--red);
      color: #ffffff;
      padding: 10px 18px;
      white-space: nowrap;
    }}
    .btn-disabled {{
      background: #f3f4f6;
      color: #9ca3af;
      cursor: default;
    }}
    details.history {{
      border-top: 1px dashed var(--border);
      padding-top: 8px;
      margin-top: 2px;
    }}
    details.history summary {{
      cursor: pointer;
      font-size: 0.8rem;
      color: var(--muted);
      font-weight: 600;
      list-style: none;
      user-select: none;
    }}
    details.history summary::-webkit-details-marker {{ display: none; }}
    .history-list {{
      list-style: none;
      margin: 8px 0 0;
      padding: 0;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }}
    .history-list li a {{
      display: flex;
      align-items: center;
      gap: 8px;
      padding: 6px 8px;
      border-radius: 6px;
      text-decoration: none;
      color: #374151;
      font-size: 0.82rem;
      background: #f8fafc;
    }}
    .history-list li a:hover {{ background: #eef2ff; }}
    .history-list .arrow {{ margin-left: auto; color: #9ca3af; font-weight: 700; }}
    .tag {{
      font-size: 0.7rem;
      font-weight: 700;
      padding: 1px 6px;
      border-radius: 4px;
    }}
    .tag-daily {{ background: #e0e7ff; color: #3730a3; }}
    .tag-weekly {{ background: #dcfce7; color: #166534; }}
    .tag-screener {{ background: #ffedd5; color: #9a3412; }}
    .archive-section {{
      margin-top: 22px;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 12px 14px;
    }}
    .archive-section > summary {{
      cursor: pointer;
      font-weight: 700;
      font-size: 0.92rem;
      color: #475569;
    }}
    .archived-grid {{ margin-top: 12px; }}
    footer {{
      text-align: center;
      padding: 18px 16px 28px;
      font-size: 0.78rem;
      color: var(--muted);
    }}
    .empty-msg {{
      display: none;
      text-align: center;
      padding: 28px;
      color: var(--muted);
      background: var(--card);
      border-radius: 12px;
      border: 1px dashed var(--border);
    }}
  </style>
</head>
<body>
  <header>
    <div class="wrap">
      <div class="header-top">
        <h1>📊 台股籌碼戰報總覽</h1>
        <div class="header-actions">
          <a class="arch-link" href="docs/architecture.html">🗺️ 系統運作架構圖</a>
          <span class="status-pill">🕒 最後更新：{html.escape(built_at)} (UTC+8)</span>
          <span class="status-pill">最新報表：{html.escape(latest_overall)}</span>
        </div>
      </div>
      <p class="sub">一鍵開啟日報分點明細、集保大戶週報與互動 K 線圖（手機／桌面自適應）</p>
      <input id="stockFilter" class="search-box" type="search" placeholder="🔍 快速篩選代號或股名（如 9933、視陽）..." autocomplete="off" />
    </div>
  </header>

  <main class="wrap">
    {screener_section}
    {elite_section}

    <div class="section-title">
      <span>🎯 目前自選追蹤標的（{len(active_cards)} 檔）</span>
    </div>
    <div id="emptyHint" class="empty-msg">找不到符合關鍵字的標的</div>
    <section class="grid" id="activeGrid">
      {''.join(active_cards)}
    </section>

    {archived_section}
  </main>

  <footer class="wrap">
    最後更新：{html.escape(built_at)} (UTC+8) ｜ TWSE Chip Strategy Agent
  </footer>

  <script>
    (function () {{
      const input = document.getElementById('stockFilter');
      const cards = Array.from(document.querySelectorAll('.card'));
      const emptyHint = document.getElementById('emptyHint');
      if (!input) return;
      input.addEventListener('input', function () {{
        const q = this.value.trim().toLowerCase();
        let visibleActive = 0;
        cards.forEach(function (card) {{
          const hit = !q || (card.dataset.stock || '').includes(q);
          card.style.display = hit ? '' : 'none';
          if (hit && card.closest('#activeGrid')) visibleActive++;
        }});
        if (emptyHint) emptyHint.style.display = (q && visibleActive === 0) ? 'block' : 'none';
      }});
    }})();
  </script>
</body>
</html>
"""


def main():
    parser = argparse.ArgumentParser(description="Build root index.html portal for GitHub Pages")
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Repository root path",
    )
    parser.add_argument(
        "--output",
        type=str,
        default="index.html",
        help="Output filename relative to root (default: index.html)",
    )
    args = parser.parse_args()

    root = args.root.resolve()
    out_path = (root / args.output) if not Path(args.output).is_absolute() else Path(args.output)
    content = build_portal_html(root)
    out_path.write_text(content, encoding="utf-8")
    print(f"Generated {out_path} ({len(content.encode('utf-8')):,} bytes)")


if __name__ == "__main__":
    main()
