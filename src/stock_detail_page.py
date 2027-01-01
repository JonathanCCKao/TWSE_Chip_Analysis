import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, Any, List, Optional
import pandas as pd

from src.db import ChipDatabase
from src.screener import _fetch_norway_tdcc_history
from src.tdcc_protection import evaluate_tdcc_52w_lifecycle, resolve_price_adaptive_tiers

logger = logging.getLogger(__name__)


def ensure_15tier_detail(db: ChipDatabase, stock_ids: List[str]):
    """確保指定股票池已具備 15 級距明細 (tiers_json)，僅首次或缺漏時補抓"""
    need = []
    for sid in stock_ids:
        hist = db.get_tdcc_weekly_history(sid, limit=26)
        has_tiers = sum(1 for h in hist if h.get("tiers_json"))
        if has_tiers < 8:
            need.append(sid)
    if not need:
        return
    logger.info(f"🔄 [Detail Pages] 正在為 {len(need)} 檔入圍標的補齊 15 級距互動明細...")
    batch: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = {pool.submit(_fetch_norway_tdcc_history, sid): sid for sid in need}
        for fut in as_completed(futs):
            rows = fut.result()
            if rows:
                batch.extend(rows)
    if batch:
        db.save_tdcc_weekly_batch(batch)


def generate_fubon_style_detail_page(
    stock_id: str,
    stock_name: str,
    etfs: List[Dict[str, Any]],
    hist: List[Dict[str, Any]],
    df_price: pd.DataFrame,
    out_dir: Path,
    back_report_name: str,
    hist_52w: Optional[List[Dict[str, Any]]] = None,
) -> Path:
    """產出 100% 仿富邦證券 App「大戶籌碼」風格的純靜態互動詳情頁"""
    closes = df_price["Close"].astype(float) if df_price is not None and not df_price.empty else None
    latest_price = round(float(closes.iloc[-1]), 2) if closes is not None and len(closes) > 0 else 0.0
    prev_price = round(float(closes.iloc[-2]), 2) if closes is not None and len(closes) > 1 else latest_price
    chg = round(latest_price - prev_price, 2)
    chg_pct = round(chg / prev_price * 100.0, 2) if prev_price > 0 else 0.0
    ref_price = float(closes.dropna().tail(130).median()) if (closes is not None and not closes.dropna().empty) else None
    tier_cfg = resolve_price_adaptive_tiers(ref_price)
    init_big = int(tier_cfg["big_threshold"])
    init_small = int(tier_cfg["small_threshold"])
    band_label = str(tier_cfg["band_label"])
    big_btns_html = "\n                ".join(
        f'<button type="button" class="tier-btn{" active-big" if k == init_big else ""}" onclick="setBig({k}, this)">{k}</button>'
        for k in (50, 100, 200, 400, 600, 800, 1000)
    )
    small_btns_html = "\n                ".join(
        f'<button type="button" class="tier-btn{" active-small" if k == init_small else ""}" onclick="setSmall({k}, this)">{k}</button>'
        for k in (10, 50, 100, 200, 400)
    )

    weekly_payload: List[Dict[str, Any]] = []
    for h in hist:
        w_dt = pd.to_datetime(h["week_date"])
        w_price = 0.0
        if closes is not None and len(closes) > 0:
            pos = closes.index.searchsorted(w_dt, side="right") - 1
            if 0 <= pos < len(closes):
                w_price = round(float(closes.iloc[pos]), 2)

        t_data = {}
        if h.get("tiers_json"):
            try:
                t_data = json.loads(h["tiers_json"])
            except Exception:
                t_data = {}

        pcts = t_data.get("pct") or []
        cnts = t_data.get("cnt") or []
        tot_h = t_data.get("total_holders") or (sum(cnts) if cnts else 0)
        o200_c = h.get("over_200_count", 0)
        o400_c = t_data.get("over_400_cnt", 0)
        u10_c = h.get("under_10_count", 0)

        # 若無精確 15 級距比例，依既有欄位填入相容佔位
        if len(pcts) < 15:
            pcts = [0.0] * 15
            pcts[0] = h.get("under_10_ratio", 0.0)
            pcts[10] = h.get("over_200_ratio", 0.0)

        has_exact_cnts = bool(isinstance(cnts, list) and len(cnts) == 15)
        base_cnt_est = False if has_exact_cnts else bool(t_data.get("est", True))
        weekly_payload.append({
            "date": h["week_date"],
            "price": w_price,
            "pcts": pcts,
            "cnts": cnts,
            "tot_h": tot_h,
            "o200_c": o200_c,
            "o400_c": o400_c,
            "u10_c": u10_c,
            "has_exact_cnts": has_exact_cnts,
            "base_cnt_est": base_cnt_est,
        })

    # 52 週全景真實數據序列 (>400張% × 總股東人數 × 週收盤價，零估算斷層)
    source_52w = hist_52w if hist_52w else hist
    prices_by_date_52w: Dict[str, float] = {}
    weekly_52w_payload: List[Dict[str, Any]] = []
    for h5 in (source_52w or []):
        wd = str(h5.get("week_date") or "").strip()
        if not wd:
            continue
        t5 = {}
        if h5.get("tiers_json"):
            try:
                t5 = json.loads(h5["tiers_json"]) if isinstance(h5["tiers_json"], str) else dict(h5["tiers_json"])
            except Exception:
                t5 = {}
        pct5 = t5.get("pct") or []
        cnt5 = t5.get("cnt") or []
        o400_r = float(h5.get("over_400_ratio") or 0.0)
        if o400_r <= 0 and isinstance(pct5, list) and len(pct5) >= 15:
            o400_r = round(sum(float(x or 0.0) for x in pct5[11:15]), 2)
        if o400_r <= 0:
            continue
        o1000_r = float(h5.get("over_1000_ratio") or 0.0)
        if o1000_r <= 0 and isinstance(pct5, list) and len(pct5) >= 15:
            o1000_r = round(float(pct5[14] or 0.0), 2)
        tot_h5 = int(
            h5.get("total_holders")
            or t5.get("total_holders")
            or (sum(int(x or 0) for x in cnt5) if isinstance(cnt5, list) and len(cnt5) == 15 else 0)
            or 0
        )
        o400_c5 = int(h5.get("over_400_count") or t5.get("over_400_cnt") or 0)
        wp5 = float(h5.get("close_price") or h5.get("price") or 0.0)
        if wp5 <= 0 and closes is not None and len(closes) > 0:
            pos5 = closes.index.searchsorted(pd.to_datetime(wd), side="right") - 1
            if 0 <= pos5 < len(closes):
                wp5 = round(float(closes.iloc[pos5]), 2)
                prices_by_date_52w[wd] = wp5
        weekly_52w_payload.append({
            "date": wd,
            "price": round(wp5, 2) if wp5 > 0 else 0.0,
            "o400": round(o400_r, 2),
            "o1000": round(o1000_r, 2),
            "tot_h": tot_h5,
            "o400_c": o400_c5,
        })
    weekly_52w_payload.sort(key=lambda x: x["date"])
    weekly_52w_payload = weekly_52w_payload[-52:]

    lifecycle = evaluate_tdcc_52w_lifecycle(
        source_52w or [],
        prices_by_date=prices_by_date_52w,
        current_price=latest_price if latest_price > 0 else None,
    )
    default_view = "52w" if len(weekly_52w_payload) >= 30 else "26w"
    has_52w = len(weekly_52w_payload) >= 13

    lc_banner_html = ""
    if lifecycle.get("available"):
        lc_tone = str(lifecycle.get("lifecycle_tone") or "neutral")
        lc_style_map = {
            "bull": "background:#ecfdf5;border:1px solid #6ee7b7;color:#065f46;",
            "danger": "background:#fef2f2;border:1px solid #fca5a5;color:#991b1b;",
            "warn": "background:#fffbeb;border:1px solid #fcd34d;color:#92400e;",
            "neutral": "background:#f8fafc;border:1px solid #cbd5e1;color:#334155;",
        }
        lc_st = lc_style_map.get(lc_tone, lc_style_map["neutral"])
        ct_ok = bool(lifecycle.get("is_clean_trend"))
        ct_pill_st = (
            "background:#dcfce7;color:#166534;border:1px solid #86efac;"
            if ct_ok
            else "background:#f1f5f9;color:#475569;border:1px solid #cbd5e1;"
        )
        ct_pill = (
            f' <span style="display:inline-block;padding:1px 7px;border-radius:999px;font-size:0.72rem;font-weight:700;margin-left:4px;{ct_pill_st}">'
            f'{lifecycle.get("clean_trend_badge", "")}｜ER {float(lifecycle.get("er_12w") or 0):.2f}・r {float(lifecycle.get("mirror_corr_26w") or 0):+.2f}</span>'
        )
        v3_pill = (
            ' <span style="display:inline-block;padding:1px 7px;border-radius:999px;font-size:0.72rem;font-weight:700;margin-left:4px;background:#fef3c7;color:#92400e;border:1px solid #fcd34d;">'
            f'⚡ 低檔4W鏡像轉折（早於12W・等分點確認｜ER4W {float(lifecycle.get("er_4w") or 0):.2f}・前4W {float(lifecycle.get("o400_prev4w") or 0):+.2f}%）</span>'
            if lifecycle.get("is_v3_turn")
            else ""
        )
        lc_banner_html = (
            f'<div style="margin:8px 16px 0;padding:8px 12px;border-radius:10px;font-size:0.8rem;line-height:1.45;{lc_st}">'
            f'<strong>{lifecycle["lifecycle_badge"]}</strong>（{lifecycle["weeks_count"]}W 真實序列）{ct_pill}{v3_pill}<br>{lifecycle["summary_desc"]}'
            f'</div>'
        )

    etf_pills = " ".join(
        f'<span class="etf-tag">{e["code"]} ({e["weight"]:.1f}%)</span>' for e in etfs
    )
    chg_cls = "val-up" if chg > 0 else ("val-down" if chg < 0 else "")
    chg_sign = "+" if chg > 0 else ""

    payload_json = json.dumps(weekly_payload, ensure_ascii=False)
    payload_52w_json = json.dumps(weekly_52w_payload, ensure_ascii=False)
    html = f"""<!DOCTYPE html>
<html lang="zh-TW">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{stock_name} ({stock_id}) 大戶籌碼與股權分散詳情</title>
    <script src="https://cdn.jsdelivr.net/npm/echarts@5.4.3/dist/echarts.min.js"></script>
    <script>
        if (typeof echarts === 'undefined') {{
            document.write('<script src="https://cdnjs.cloudflare.com/ajax/libs/echarts/5.4.3/echarts.min.js"></scr' + 'ipt>');
        }}
    </script>
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang TC", "Microsoft JhengHei", sans-serif; background:#f8fafc; color:#0f172a; margin:0; padding:14px 10px 40px; }}
        .app-wrap {{ max-width: 680px; margin: 0 auto; background:#ffffff; border-radius:16px; border:1px solid #e2e8f0; box-shadow:0 4px 16px rgba(15,23,42,0.06); overflow:hidden; }}
        .top-nav {{ display:flex; justify-content:space-between; align-items:center; padding:12px 16px; border-bottom:1px solid #f1f5f9; background:#ffffff; }}
        .back-btn {{ text-decoration:none; color:#2563eb; font-size:0.88rem; font-weight:600; }}
        .ext-btn {{ text-decoration:none; color:#64748b; font-size:0.8rem; }}
        .stock-head {{ text-align:center; padding:12px 16px 8px; }}
        .stock-title {{ font-size:1.35rem; font-weight:800; margin:0; }}
        .stock-price-line {{ font-size:0.95rem; margin-top:4px; color:#475569; }}
        .etf-row {{ margin-top:6px; }}
        .etf-tag {{ display:inline-block; background:#eff6ff; color:#1d4ed8; font-size:0.72rem; padding:2px 8px; border-radius:12px; margin:2px; font-weight:600; }}
        .val-up {{ color:#dc2626; font-weight:700; }}
        .val-down {{ color:#16a34a; font-weight:700; }}
        .seg-wrap {{ padding:10px 16px; }}
        .seg-control {{ display:flex; background:#f1f5f9; border-radius:24px; padding:3px; }}
        .seg-btn {{ flex:1; border:none; background:transparent; padding:8px 0; border-radius:20px; font-size:0.92rem; font-weight:700; color:#64748b; cursor:pointer; transition:all 0.15s; }}
        .seg-btn.active {{ background:#0284c7; color:#ffffff; box-shadow:0 2px 6px rgba(2,132,199,0.25); }}
        .filter-rows {{ padding:4px 16px 8px; }}
        .filter-row {{ display:flex; align-items:center; gap:6px; margin-bottom:8px; flex-wrap:wrap; }}
        .filter-lbl {{ font-size:0.85rem; font-weight:700; color:#334155; min-width:54px; }}
        .tier-group {{ display:flex; flex:1; background:#f8fafc; border-radius:8px; padding:2px; gap:2px; }}
        .tier-btn {{ flex:1; border:none; background:transparent; padding:6px 4px; border-radius:6px; font-size:0.84rem; font-weight:600; color:#64748b; cursor:pointer; }}
        .tier-btn.active-big {{ background:#e0f2fe; color:#0284c7; font-weight:800; }}
        .tier-btn.active-small {{ background:#e0f2fe; color:#0284c7; font-weight:800; }}
        .chart-box {{ padding:4px 10px 8px; }}
        .table-box {{ padding:0 12px 16px; overflow-x:auto; }}
        table {{ width:100%; border-collapse:collapse; font-size:0.86rem; }}
        th {{ color:#64748b; font-weight:600; padding:10px 6px; border-top:1px solid #e2e8f0; border-bottom:1px solid #e2e8f0; text-align:right; font-size:0.78rem; }}
        th:first-child {{ text-align:left; }}
        td {{ padding:10px 6px; border-bottom:1px solid #f1f5f9; text-align:right; font-variant-numeric: tabular-nums; }}
        td:first-child {{ text-align:left; color:#334155; font-weight:600; }}
        .note-bar {{ font-size:0.74rem; color:#94a3b8; text-align:center; padding:8px 16px 0; }}
    </style>
</head>
<body>
<div class="app-wrap">
    <div class="top-nav">
        <a href="{back_report_name}" class="back-btn">← 返回潛力股週報</a>
        <div>
            <a href="https://histock.tw/stock/large.aspx?no={stock_id}" target="_blank" class="ext-btn" style="margin-right:10px;">📊 HiStock ↗</a>
            <a href="https://norway.twsthr.info/StockHolders.aspx?stock={stock_id}" target="_blank" class="ext-btn">神秘金字塔 ↗</a>
        </div>
    </div>
    <div class="stock-head">
        <h1 class="stock-title">{stock_name} {stock_id}</h1>
        <div class="stock-price-line">
            最新收盤：<span class="{chg_cls}">{latest_price} ({chg_sign}{chg} / {chg_sign}{chg_pct}%)</span>
        </div>
        <div class="etf-row">{etf_pills}</div>
        <div style="margin-top:8px;display:inline-block;background:#fef3c7;color:#92400e;border:1px solid #fcd34d;border-radius:999px;padding:3px 10px;font-size:0.74rem;font-weight:700;">
            ⚡ 依股價自動對齊：{band_label}（預設 大戶 &gt;{init_big}張 ／ 散戶 &lt;{init_small}張）
        </div>
    </div>

    {lc_banner_html}

    <div class="seg-wrap" style="padding-bottom:4px;">
        <div class="seg-control" style="background:#e2e8f0;">
            <button type="button" class="seg-btn{" active" if default_view == "52w" else ""}" id="view-52w" onclick="setView('52w')" {"" if has_52w else "disabled style='opacity:0.45;cursor:not-allowed;'"}>🔭 52 週全景（&gt;400張% × 總人數）</button>
            <button type="button" class="seg-btn{" active" if default_view == "26w" else ""}" id="view-26w" onclick="setView('26w')">🔍 近 26 週 15 級距細檢</button>
        </div>
    </div>

    <div class="seg-wrap" id="seg-mode-wrap">
        <div class="seg-control">
            <button class="seg-btn active" id="mode-pct" onclick="setMode('pct')">持股比例</button>
            <button class="seg-btn" id="mode-cnt" onclick="setMode('cnt')">持股人數</button>
        </div>
    </div>

    <div class="filter-rows" id="filter-rows-wrap">
        <div class="filter-row">
            <span class="filter-lbl">大戶 &gt;</span>
            <div class="tier-group" id="big-group">
                {big_btns_html}
            </div>
        </div>
        <div class="filter-row">
            <span class="filter-lbl">散戶 &lt;</span>
            <div class="tier-group" id="small-group">
                {small_btns_html}
            </div>
        </div>
    </div>

    <div id="tier-delta-box" style="margin:0 16px 8px; padding:8px 10px; background:#f8fafc; border:1px solid #e2e8f0; border-radius:10px;">
        <div style="font-size:0.76rem;font-weight:700;color:#475569;margin-bottom:6px;">🔍 近 4 週各級距持股變化（快速看出增減落在哪一區間）</div>
        <div id="tier-delta-grid" style="display:grid;grid-template-columns:repeat(3,1fr);gap:6px;"></div>
    </div>

    <div class="chart-box">
        <div id="fubon_chart" style="width:100%; height:260px;"></div>
    </div>

    <div id="est-notice" style="display:none; margin:0 12px 10px; padding:8px 12px; border-radius:8px; background:#fffbeb; border:1px solid #fcd34d; color:#92400e; font-size:0.78rem; line-height:1.45;">
        ⚠️ 標示「估」之歷史週次人數係依集保總人數與級距比例推估（具完整 15 級距或近 1～3 週為官方精確人數）；切換「持股比例」為全期精確值。
    </div>

    <div class="table-box">
        <table>
            <thead>
                <tr>
                    <th>日期</th>
                    <th id="th-big">大戶持股(%)</th>
                    <th id="th-big-diff">大戶增減(%)</th>
                    <th id="th-small">散戶持股(%)</th>
                    <th id="th-small-diff">散戶增減(%)</th>
                    <th>收盤價</th>
                </tr>
            </thead>
            <tbody id="detail-tbody"></tbody>
        </table>
    </div>
    <div class="note-bar" id="note-bar">資料來源：臺灣集保結算所 (TDCC) 15 級距股權分散表 ✕ Yahoo Finance 收盤價</div>
</div>

<script>
const RAW = {payload_json};
const RAW52 = {payload_52w_json};
let curView = '{default_view}';
let curMode = 'pct';
let curBig = {init_big};
let curSmall = {init_small};
let chartInstance = null;

// 15 級距索引: 0:<1, 1:1-5, 2:5-10, 3:10-15, 4:15-20, 5:20-30, 6:30-40, 7:40-50, 8:50-100, 9:100-200, 10:200-400, 11:400-600, 12:600-800, 13:800-1000, 14:>1000
const BIG_START = {{ 50: 8, 100: 9, 200: 10, 400: 11, 600: 12, 800: 13, 1000: 14 }};
const SMALL_END = {{ 10: 3, 50: 8, 100: 9, 200: 10, 400: 11 }};

function calcRow(item) {{
    const bs = BIG_START[curBig];
    const se = SMALL_END[curSmall];
    let bigVal = 0, smallVal = 0;
    let bigEst = false, smallEst = false;

    if (curMode === 'pct') {{
        for (let i = bs; i < 15; i++) bigVal += (item.pcts[i] || 0);
        for (let i = 0; i < se; i++) smallVal += (item.pcts[i] || 0);
        bigVal = Math.round(bigVal * 100) / 100;
        smallVal = Math.round(smallVal * 100) / 100;
    }} else {{
        if (item.cnts && item.cnts.length === 15) {{
            for (let i = bs; i < 15; i++) bigVal += (item.cnts[i] || 0);
            for (let i = 0; i < se; i++) smallVal += (item.cnts[i] || 0);
        }} else {{
            // 歷史週次若僅有總人數與 >200/>400/<10 人數，依級距比重進行估算並標示「估」
            if (curBig === 200 && item.o200_c > 0) {{
                bigVal = item.o200_c;
                bigEst = Boolean(item.base_cnt_est);
            }} else if (curBig === 400 && item.o400_c > 0) {{
                bigVal = item.o400_c;
                bigEst = false;
            }} else if (curBig < 200 && item.o200_c > 0) {{
                let pctSum = 0;
                for (let i = bs; i < 15; i++) pctSum += (item.pcts[i] || 0);
                let pct200 = 0;
                for (let i = 10; i < 15; i++) pct200 += (item.pcts[i] || 0);
                bigVal = pct200 > 0 ? Math.round(item.o200_c * (pctSum / pct200)) : item.o200_c;
                bigEst = true;
            }} else {{
                let pctSum = 0;
                for (let i = bs; i < 15; i++) pctSum += (item.pcts[i] || 0);
                let pct400 = 0;
                for (let i = 11; i < 15; i++) pct400 += (item.pcts[i] || 0);
                bigVal = (item.o400_c > 0 && pct400 > 0) ? Math.round(item.o400_c * (pctSum / pct400)) : 0;
                bigEst = true;
            }}
            if (curSmall === 10 && item.u10_c > 0) {{
                smallVal = item.u10_c;
                smallEst = Boolean(item.base_cnt_est);
            }} else {{
                const totH = item.tot_h || 0;
                let nonBig = Math.max(0, totH - (item.o200_c || 0));
                smallVal = totH > 0 ? Math.round(nonBig * (0.94 + (se / 11) * 0.06)) : 0;
                smallEst = true;
            }}
        }}
    }}
    return {{ date: item.date, price: item.price, big: bigVal, small: smallVal, bigEst, smallEst }};
}}

function renderTierDeltas() {{
    const box = document.getElementById('tier-delta-grid');
    if (!box || !RAW.length) return;
    const last = RAW[RAW.length - 1].pcts || [];
    const w4Idx = RAW.length >= 5 ? RAW.length - 5 : 0;
    const prev = RAW[w4Idx].pcts || [];
    const buckets = [
        ['>1000張', 14, 15], ['400~1000張', 11, 14], ['200~400張', 10, 11],
        ['50~200張', 8, 10], ['10~50張', 3, 8], ['<10張', 0, 3],
    ];
    let html = '';
    buckets.forEach(([lbl, s, e]) => {{
        let nowV = 0, prevV = 0;
        for (let i = s; i < e; i++) {{ nowV += (last[i] || 0); prevV += (prev[i] || 0); }}
        const diff = Math.round((nowV - prevV) * 100) / 100;
        const c = diff > 0 ? '#dc2626' : (diff < 0 ? '#16a34a' : '#64748b');
        const bg = diff > 0 ? '#fef2f2' : (diff < 0 ? '#ecfdf5' : '#f1f5f9');
        html += `<div style="background:${{bg}};border-radius:7px;padding:5px 6px;text-align:center;">
            <div style="font-size:0.7rem;color:#475569;font-weight:600;">${{lbl}}</div>
            <div style="font-size:0.82rem;font-weight:800;color:${{c}};">${{diff > 0 ? '+' : ''}}${{diff.toFixed(2)}}%</div>
            <div style="font-size:0.66rem;color:#64748b;">現 ${{nowV.toFixed(1)}}%</div>
        </div>`;
    }});
    box.innerHTML = html;
}}

function render52w() {{
    const segMode = document.getElementById('seg-mode-wrap');
    const fRows = document.getElementById('filter-rows-wrap');
    const dBox = document.getElementById('tier-delta-box');
    const estNotice = document.getElementById('est-notice');
    if (segMode) segMode.style.display = 'none';
    if (fRows) fRows.style.display = 'none';
    if (dBox) dBox.style.display = 'none';
    if (estNotice) estNotice.style.display = 'none';

    document.getElementById('th-big').textContent = '>400張(%)';
    document.getElementById('th-big-diff').textContent = '週增減(%)';
    document.getElementById('th-small').textContent = '總股東人數';
    document.getElementById('th-small-diff').textContent = '人數增減';

    let tbodyHtml = '';
    for (let i = RAW52.length - 1; i >= 0; i--) {{
        const cur = RAW52[i];
        const prev = i > 0 ? RAW52[i - 1] : cur;
        const bDiff = (cur.o400 - prev.o400).toFixed(2);
        const hDiff = (cur.tot_h || 0) - (prev.tot_h || 0);
        const bCls = Number(bDiff) > 0 ? 'val-up' : (Number(bDiff) < 0 ? 'val-down' : '');
        const hCls = hDiff > 0 ? 'val-up' : (hDiff < 0 ? 'val-down' : '');
        tbodyHtml += `<tr>
            <td>${{cur.date.slice(2).replace(/-/g, '/')}}</td>
            <td><strong>${{cur.o400.toFixed(2)}}</strong></td>
            <td class="${{bCls}}">${{i === 0 ? '—' : (Number(bDiff) > 0 ? '+' : '') + bDiff}}</td>
            <td><strong>${{(cur.tot_h || 0).toLocaleString()}}</strong></td>
            <td class="${{hCls}}">${{i === 0 ? '—' : (hDiff > 0 ? '+' : '') + hDiff.toLocaleString()}}</td>
            <td>${{cur.price > 0 ? cur.price : '—'}}</td>
        </tr>`;
    }}
    document.getElementById('detail-tbody').innerHTML = tbodyHtml;

    const noteBar = document.getElementById('note-bar');
    if (noteBar) noteBar.textContent = '52 週全景模式：真實 >400張大戶% × 總股東人數 × 週收盤價（神秘金字塔 / TDCC，零估算斷層）';

    if (typeof echarts === 'undefined') return;
    if (!chartInstance) {{
        chartInstance = echarts.init(document.getElementById('fubon_chart'));
        window.addEventListener('resize', () => chartInstance && chartInstance.resize());
    }}
    const dates = RAW52.map(s => s.date.slice(2).replace(/-/g, '/'));
    chartInstance.setOption({{
        animation: false,
        tooltip: {{ trigger: 'axis' }},
        legend: {{ data: ['>400張(%)', '總股東人數', '收盤價'], top: 0, textStyle: {{ fontSize: 12 }} }},
        grid: {{ left: 48, right: 56, top: 32, bottom: 26 }},
        xAxis: {{ type: 'category', data: dates, axisLabel: {{ fontSize: 10, color: '#64748b' }} }},
        yAxis: [
            {{ type: 'value', scale: true, axisLabel: {{ fontSize: 10, color: '#ea580c' }}, splitLine: {{ lineStyle: {{ color: '#f1f5f9' }} }} }},
            {{ type: 'value', scale: true, axisLabel: {{ fontSize: 10, color: '#06b6d4' }}, splitLine: {{ show: false }} }},
            {{ type: 'value', scale: true, show: false }}
        ],
        series: [
            {{ name: '>400張(%)', type: 'line', data: RAW52.map(s => s.o400), itemStyle: {{ color: '#ea580c' }}, lineStyle: {{ width: 2.5 }}, symbol: 'none' }},
            {{ name: '總股東人數', type: 'line', yAxisIndex: 1, data: RAW52.map(s => s.tot_h || null), itemStyle: {{ color: '#06b6d4' }}, lineStyle: {{ width: 2.5 }}, symbol: 'none' }},
            {{ name: '收盤價', type: 'line', yAxisIndex: 2, data: RAW52.map(s => s.price > 0 ? s.price : null), itemStyle: {{ color: '#2563eb' }}, lineStyle: {{ width: 2, type: 'dashed', color: '#2563eb' }}, symbol: 'none' }}
        ]
    }}, true);
}}

function renderAll() {{
    const btn52 = document.getElementById('view-52w');
    const btn26 = document.getElementById('view-26w');
    if (btn52) btn52.classList.toggle('active', curView === '52w');
    if (btn26) btn26.classList.toggle('active', curView === '26w');
    if (curView === '52w' && RAW52.length >= 13) {{
        render52w();
        return;
    }}
    const segMode = document.getElementById('seg-mode-wrap');
    const fRows = document.getElementById('filter-rows-wrap');
    const dBox = document.getElementById('tier-delta-box');
    if (segMode) segMode.style.display = '';
    if (fRows) fRows.style.display = '';
    if (dBox) dBox.style.display = '';
    const noteBar = document.getElementById('note-bar');
    if (noteBar) noteBar.textContent = '資料來源：臺灣集保結算所 (TDCC) 15 級距股權分散表 ✕ Yahoo Finance 收盤價';
    renderTierDeltas();
    const series = RAW.map(calcRow);
    const dates = series.map(s => s.date.slice(2).replace('-', '/'));
    const bigArr = series.map(s => s.big);
    const smallArr = series.map(s => s.small);
    const priceArr = series.map(s => s.price > 0 ? s.price : null);

    // Update estimated notice visibility
    const estNotice = document.getElementById('est-notice');
    if (estNotice) {{
        const hasAnyEst = (curMode === 'cnt') && series.some(s => s.bigEst || s.smallEst);
        estNotice.style.display = hasAnyEst ? 'block' : 'none';
    }}

    // Update table headers
    const unit = curMode === 'pct' ? '(%)' : '(人)';
    document.getElementById('th-big').textContent = '大戶持股' + unit;
    document.getElementById('th-big-diff').textContent = '大戶增減' + unit;
    document.getElementById('th-small').textContent = '散戶持股' + unit;
    document.getElementById('th-small-diff').textContent = '散戶增減' + unit;

    // Render table (newest on top)
    let tbodyHtml = '';
    const estTag = '<sup style="color:#d97706;font-weight:700;margin-left:2px;">估</sup>';
    for (let i = series.length - 1; i >= 0; i--) {{
        const cur = series[i];
        const prev = i > 0 ? series[i - 1] : cur;
        const bDiff = curMode === 'pct' ? (cur.big - prev.big).toFixed(2) : (cur.big - prev.big);
        const sDiff = curMode === 'pct' ? (cur.small - prev.small).toFixed(2) : (cur.small - prev.small);
        const bCls = Number(bDiff) > 0 ? 'val-up' : (Number(bDiff) < 0 ? 'val-down' : '');
        const sCls = Number(sDiff) > 0 ? 'val-up' : (Number(sDiff) < 0 ? 'val-down' : '');
        const fmtVal = v => curMode === 'pct' ? v.toFixed(2) : v.toLocaleString();
        const fmtDiff = d => (Number(d) > 0 ? '+' : '') + (curMode === 'pct' ? d : Number(d).toLocaleString());
        tbodyHtml += `<tr>
            <td>${{cur.date.slice(5).replace('-', '/')}}</td>
            <td><strong>${{fmtVal(cur.big)}}</strong>${{cur.bigEst ? estTag : ''}}</td>
            <td class="${{bCls}}">${{i === 0 ? '—' : fmtDiff(bDiff)}}</td>
            <td><strong>${{fmtVal(cur.small)}}</strong>${{cur.smallEst ? estTag : ''}}</td>
            <td class="${{sCls}}">${{i === 0 ? '—' : fmtDiff(sDiff)}}</td>
            <td>${{cur.price > 0 ? cur.price : '—'}}</td>
        </tr>`;
    }}
    document.getElementById('detail-tbody').innerHTML = tbodyHtml;

    // Render ECharts
    if (typeof echarts === 'undefined') return;
    if (!chartInstance) {{
        chartInstance = echarts.init(document.getElementById('fubon_chart'));
        window.addEventListener('resize', () => chartInstance && chartInstance.resize());
    }}
    chartInstance.setOption({{
        animation: false,
        tooltip: {{ trigger: 'axis' }},
        legend: {{ data: ['大戶', '散戶', '股價'], top: 0, textStyle: {{ fontSize: 12 }} }},
        grid: {{ left: 46, right: 46, top: 32, bottom: 26 }},
        xAxis: {{ type: 'category', data: dates, axisLabel: {{ fontSize: 10, color: '#64748b' }} }},
        yAxis: [
            {{ type: 'value', scale: true, axisLabel: {{ fontSize: 10, color: '#ea580c' }}, splitLine: {{ lineStyle: {{ color: '#f1f5f9' }} }} }},
            {{ type: 'value', scale: true, axisLabel: {{ fontSize: 10, color: '#06b6d4' }}, splitLine: {{ show: false }} }},
            {{ type: 'value', scale: true, show: false }}
        ],
        series: [
            {{ name: '大戶', type: 'line', data: bigArr, itemStyle: {{ color: '#ea580c' }}, lineStyle: {{ width: 2.5 }}, symbol: 'none' }},
            {{ name: '散戶', type: 'line', yAxisIndex: 1, data: smallArr, itemStyle: {{ color: '#06b6d4' }}, lineStyle: {{ width: 2.5 }}, symbol: 'none' }},
            {{ name: '股價', type: 'line', yAxisIndex: 2, data: priceArr, itemStyle: {{ color: '#2563eb' }}, lineStyle: {{ width: 2, type: 'dashed', color: '#2563eb' }}, symbol: 'none' }}
        ]
    }}, true);
}}

function setView(v) {{
    if (v === '52w' && RAW52.length < 13) return;
    curView = v;
    renderAll();
}}
function setMode(m) {{
    curMode = m;
    document.getElementById('mode-pct').classList.toggle('active', m === 'pct');
    document.getElementById('mode-cnt').classList.toggle('active', m === 'cnt');
    renderAll();
}}
function setBig(v, btn) {{
    curBig = v;
    document.querySelectorAll('#big-group .tier-btn').forEach(b => b.classList.remove('active-big'));
    btn.classList.add('active-big');
    renderAll();
}}
function setSmall(v, btn) {{
    curSmall = v;
    document.querySelectorAll('#small-group .tier-btn').forEach(b => b.classList.remove('active-small'));
    btn.classList.add('active-small');
    renderAll();
}}

window.addEventListener('DOMContentLoaded', () => setTimeout(renderAll, 50));
</script>
</body>
</html>"""
    out_path = out_dir / f"stock_{stock_id}.html"
    out_path.write_text(html, encoding="utf-8")
    return out_path
