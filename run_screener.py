import os
import sys
import json
import argparse
import html
import logging
from datetime import datetime
from pathlib import Path
from typing import Dict, Any, List

if sys.platform == "win32":
    for _stream in (sys.stdout, sys.stderr):
        if _stream is not None and hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8")

from src.db import ChipDatabase
from src.etf_pool import load_etf_universe, load_mega_cap_stocks
from src.screener import (
    sync_tdcc_history,
    fetch_batch_ohlcv,
    fetch_batch_monthly_revenue,
    screen_potential_stocks,
    screen_floor_rebound_alerts,
    screen_overheated_pullback_watch,
    screen_52w_tdcc_lifecycle,
    select_steady_low_price_picks,
    enrich_top_candidates_with_brokers,
    summarize_hot_industries,
    update_and_check_screener_history,
    run_strategy_backtest,
    save_latest_screener_picks,
    evaluate_market_regime,
)
from src.stock_detail_page import ensure_15tier_detail, generate_fubon_style_detail_page
from src.collector import fetch_latest_trade_date
from src.tdcc_protection import extract_tdcc_tier_metrics, extract_tdcc_under_200, fetch_paid_in_capital_map
from src.wave_forensics import (
    analyze_wave_movers,
    save_wave_forensics_report,
    select_big_wave_movers,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)


def _build_etf_pills(etfs: List[Dict[str, Any]]) -> str:
    return " ".join(
        f'<span class="etf-pill">{e["code"]} <small>({e["weight"]:.1f}%)</small></span>'
        for e in etfs
    )


def _stock_link(stock_id: str, stock_name: str) -> str:
    url = f"stock_{stock_id}.html"
    hs_url = f"https://histock.tw/stock/large.aspx?no={stock_id}"
    return (
        f'<a href="{url}" class="stock-link" title="查看 {stock_id} {stock_name} 大戶籌碼互動詳情 (可切換 200~1000張 / 比例與人數)">{stock_id} {stock_name} ↗</a>'
        f'<a href="{hs_url}" target="_blank" class="hs-icon-link" title="前往 HiStock 嗨投資查看 {stock_id} {stock_name} 大戶籌碼圖表">📊</a>'
    )


def _stage2_pill_style(tag: str) -> str:
    """Return semantic inline CSS style for stage2 / CB / ETF / SPO badges."""
    t = (tag or "").strip()
    if t.startswith(("⚠️", "🚨", "🚫")):
        return "background:#fef2f2;color:#b91c1c;border-color:#fca5a5;"
    if t.startswith("💸"):
        return "background:#fff7ed;color:#c2410c;border-color:#fdba74;"
    if t.startswith(("💎", "📌", "🆕")):
        return "background:#eff6ff;color:#1d4ed8;border-color:#bfdbfe;"
    if t.startswith("📅"):
        return "background:#fef3c7;color:#92400e;border-color:#fde68a;"
    return "background:#ecfdf5;color:#047857;border-color:#a7f3d0;"


def _sc_cap_cell(cap_yi: float) -> str:
    if cap_yi <= 0:
        return '<td style="text-align:right;color:#94a3b8;">—</td>'
    if cap_yi <= 15.0:
        tag = '<span class="captag cap-sm">輕量</span>'
    elif cap_yi <= 35.0:
        tag = '<span class="captag cap-md">中小</span>'
    else:
        tag = '<span class="captag cap-lg">大型</span>'
    return f'<td style="text-align:right;white-space:nowrap;"><strong>{cap_yi:.1f}億</strong><br>{tag}</td>'


def _sc_tdcc_cell(it: Dict[str, Any]) -> str:
    tone = str(it.get("tdcc_tone") or "unknown")
    label = str(it.get("tdcc_label") or "—")
    styles = {
        "solid": "background:#fef2f2;color:#b91c1c;border:1px solid #fecaca;",
        "turning": "background:#eff6ff;color:#1d4ed8;border:1px solid #bfdbfe;",
        "retail": "background:#fffbeb;color:#b45309;border:1px solid #fde68a;",
        "neutral": "background:#f8fafc;color:#475569;border:1px solid #e2e8f0;",
        "unknown": "background:#f8fafc;color:#94a3b8;border:1px solid #e2e8f0;",
    }
    st = styles.get(tone, styles["unknown"])
    op = it.get("o200_pos")
    up = it.get("u10_cnt_pos")
    u4 = it.get("u10_cnt_4w_pct")
    if op is not None and up is not None:
        u4_txt = f"{u4:+.1f}%" if u4 is not None else "—"
        sub = f'<small style="color:#64748b;">大戶位階{op:.0f}%<br>散戶人{up:.0f}%({u4_txt})</small>'
    else:
        sub = ""
    return f'<td style="white-space:nowrap;"><span class="badge" style="{st}">{label}</span><br>{sub}</td>'


def _render_candidate_rows(items: List[Dict[str, Any]]) -> str:
    if not items:
        return '<tr><td colspan="11" style="text-align:center;color:#64748b;padding:24px;">本週無完全符合嚴格條件之標的</td></tr>'
    rows_html = ""
    for i, it in enumerate(items, 1):
        dt_str = f"{it['dt_ratio']:.1f}%" if it.get("dt_ratio") is not None else "—"
        dt_cls = "val-warn" if (it.get("dt_ratio") or 0) >= 40 else ""
        etf_html = _build_etf_pills(it["etfs"])
        ind_str = f'<span class="etf-pill" style="background:#f8fafc;color:#475569;border-color:#cbd5e1;">{it["industry"]}</span>' if it.get("industry") else ""
        consensus_str = f'<span class="etf-pill" style="background:#fef3c7;color:#92400e;border-color:#fde68a;">🔥{it["etf_count"]}ETF共識</span>' if it.get("etf_count", 0) >= 3 else ""
        rev_str = ""
        if it.get("rev_yoy") is not None:
            r_col = "#dc2626" if it["rev_yoy"] >= 0 else "#16a34a"
            rev_str = f'<div style="font-size:0.74rem;color:{r_col};margin-top:2px;">{it.get("rev_flag", "")} YoY {it["rev_yoy"]:+.1f}% / MoM {it.get("rev_mom", 0):+.1f}%</div>'
        s2_str = ""
        if it.get("stage2_tags"):
            s2_pills = " ".join(
                f'<span class="etf-pill" style="{_stage2_pill_style(t)}">{t}</span>'
                for t in it["stage2_tags"]
            )
            s2_str = f'<div style="margin-top:3px;">{s2_pills}</div>'
        m_sig = it.get("margin_summary") or {}
        m_str = ""
        if m_sig.get("available"):
            m_col = "#dc2626" if m_sig.get("tone") == "bull" else ("#c2410c" if m_sig.get("tone") == "warn" else "#64748b")
            m_str = f'<div style="font-size:0.72rem;color:{m_col};margin-top:2px;">{m_sig.get("compact_text", "")}</div>'
        ed = it.get("etf_distortion") or {}
        ed_str = (
            f'<div style="font-size:0.71rem;color:#b91c1c;font-weight:700;margin-top:2px;">⚠️ {ed.get("reason", "")}</div>'
            if ed.get("is_distorted") else ""
        )
        spo_ev = (it.get("chip_events") or {}).get("spo") or {}
        spo_str = (
            f'<div style="font-size:0.71rem;color:#c2410c;font-weight:700;margin-top:2px;">💸 {spo_ev.get("reason", "")}</div>'
            if spo_ev.get("is_sell_pressure_guard") else ""
        )
        stage_cls = "badge-up" if it["stage_code"] == "early_up" else ("badge-base" if it["stage_code"] == "low_base" else "badge-cons")
        cap_val = float(it.get("cap_yi") or 0.0)
        tdcc_tone = str(it.get("tdcc_tone") or "unknown")
        rows_html += f"""
        <tr class="sc-filter-row" data-cap="{cap_val:.2f}" data-tdcc="{tdcc_tone}">
            <td><strong>#{i}</strong></td>
            <td><strong>{_stock_link(it['stock_id'], it['stock_name'])}</strong> {ind_str} {consensus_str}<br><div style="margin-top:4px;">{etf_html}</div>{rev_str}{s2_str}{m_str}{ed_str}{spo_str}</td>
            {_sc_cap_cell(cap_val)}
            <td style="text-align:right;"><strong>{it['price']}</strong><br><small style="color:#64748b;">60MA乖離 {it['bias60']:+.1f}%</small></td>
            <td><span class="badge {stage_cls}">{it['stage_label']}</span></td>
            <td style="text-align:right;" class="val-red"><strong>{it['o200_now']:.1f}%</strong><br><small style="color:#64748b;">&gt;{it.get('major_threshold', 200)}張｜4W {it['o200_4w']:+.2f}% (連{it['rise_streak']}週)</small></td>
            <td style="text-align:right;" class="val-green"><strong>{it['u10_now']:.1f}%</strong><br><small style="color:#64748b;">&lt;{it.get('retail_threshold', 200)}張｜4W {it['u10_4w']:+.2f}% (連{it['fall_streak']}週)</small></td>
            {_sc_tdcc_cell(it)}
            <td style="text-align:right;">{it['vol_ratio']:.2f}x<br><small style="color:#64748b;">扣當沖 {it['net_non_dt_lots']:,}張</small></td>
            <td style="text-align:right;" class="{dt_cls}">{dt_str}</td>
            <td style="text-align:center;"><span class="score-pill">{it['score']:.0f}</span></td>
        </tr>
        """
    return rows_html


def _render_top_charts(top_items: List[Dict[str, Any]]) -> str:
    if not top_items:
        return ""
    cards = ""
    scripts = ""
    for idx, it in enumerate(top_items[:6]):
        cid = f"disp_mini_{it['stock_id']}"
        hist = it.get("history", [])
        big_k = int(it.get("major_threshold") or 200)
        small_k = int(it.get("retail_threshold") or 200)
        band_lbl = str(it.get("price_band_label") or "")
        dates = json.dumps([h["week_date"][5:] for h in hist])
        tier_pairs = [extract_tdcc_tier_metrics(h, big_k, small_k) for h in hist]
        o200 = json.dumps([t[0] for t in tier_pairs])
        u10 = json.dumps([t[2] for t in tier_pairs])
        prices = json.dumps([h.get("price") for h in hist])
        big_lbl = f">{big_k}張大戶%"
        small_lbl = f"<{small_k}張散戶%"
        band_tag = f"⚡{band_lbl} >{big_k}/<{small_k}張 ｜ " if band_lbl else ""
        cards += f"""
        <div class="chart-card">
            <div class="chart-card-head">
                <strong>{_stock_link(it['stock_id'], it['stock_name'])}</strong>
                <span class="score-pill" style="font-size:0.78rem;">評分 {it['score']:.0f}</span>
            </div>
            <div style="font-size:0.78rem;color:#64748b;margin-bottom:6px;">
                {band_tag}{f"股本 {it['cap_yi']:.1f}億 ｜ " if it.get("cap_yi") else ""}{it.get('tdcc_label','')} ｜ {it['stage_label']} ｜ 大戶4W {it['o200_4w']:+.2f}%
            </div>
            <div id="{cid}" style="width:100%;height:220px;"></div>
        </div>
        """
        scripts += f"""
        (function init_{cid}(retry) {{
            var dom = document.getElementById('{cid}');
            if (!dom) return;
            if (typeof echarts === 'undefined') {{
                if ((retry || 0) < 15) setTimeout(function(){{ init_{cid}((retry||0)+1); }}, 200);
                return;
            }}
            var ch = echarts.init(dom);
            ch.setOption({{
                animation: false,
                tooltip: {{ trigger: 'axis' }},
                legend: {{ data: ['{big_lbl}', '{small_lbl}', '股價(元)'], top: 0, textStyle: {{ fontSize: 10 }} }},
                grid: {{ left: 38, right: 38, top: 28, bottom: 24 }},
                xAxis: {{ type: 'category', data: {dates}, axisLabel: {{ fontSize: 10 }} }},
                yAxis: [
                    {{ type: 'value', scale: true, axisLabel: {{ fontSize: 10, color: '#dc2626' }} }},
                    {{ type: 'value', scale: true, axisLabel: {{ fontSize: 10, color: '#16a34a' }} }},
                    {{ type: 'value', scale: true, show: false }}
                ],
                series: [
                    {{ name: '{big_lbl}', type: 'line', data: {o200}, itemStyle: {{ color: '#dc2626' }}, lineStyle: {{ width: 2.5 }} }},
                    {{ name: '{small_lbl}', type: 'line', yAxisIndex: 1, data: {u10}, itemStyle: {{ color: '#16a34a' }}, lineStyle: {{ width: 2 }} }},
                    {{ name: '股價(元)', type: 'line', yAxisIndex: 2, data: {prices}, itemStyle: {{ color: '#2563eb' }}, lineStyle: {{ width: 2, type: 'dashed', color: '#2563eb' }}, symbol: 'circle', symbolSize: 5 }}
                ]
            }});
            window.addEventListener('resize', function(){{ ch.resize(); }});
        }})();
        """
    return f'<div class="charts-grid">{cards}</div><script>{scripts}</script>'


def _render_overheated_pullback_rows(items: List[Dict[str, Any]]) -> str:
    if not items:
        return '<tr><td colspan="10" style="text-align:center;color:#64748b;padding:20px;">本週無符合 B1 強籌碼但短線乖離過熱之等拉回標的</td></tr>'
    rows = ""
    for i, it in enumerate(items, 1):
        etf_html = _build_etf_pills(it["etfs"])
        ind_str = f'<span class="etf-pill" style="background:#f8fafc;color:#475569;border-color:#cbd5e1;">{it["industry"]}</span>' if it.get("industry") else ""
        tags_html = ""
        if it.get("stage2_tags"):
            pills = " ".join(
                f'<span class="etf-pill" style="{_stage2_pill_style(t)}">{t}</span>'
                for t in it["stage2_tags"]
            )
            tags_html = f'<div style="margin-top:3px;">{pills}</div>'
        cap_val = float(it.get("cap_yi") or 0.0)
        m_sig = it.get("margin_summary") or {}
        if m_sig.get("available"):
            m5 = int(m_sig.get("margin_diff_5d") or 0)
            m1 = int(m_sig.get("margin_diff") or 0)
            sm = float(m_sig.get("short_margin_ratio") or 0.0)
            if m_sig.get("is_spo_arb"):
                margin_cell = (
                    f'<td style="text-align:right;white-space:nowrap;">'
                    f'<span class="val-warn"><strong>⚠️ 現增鎖價</strong></span><br>'
                    f'<small style="color:#c2410c;">資5D {m5:+,}｜券資比 {sm:.1f}%</small></td>'
                )
            else:
                m_cls = "val-red" if m5 < 0 else ("val-warn" if m_sig.get("tone") == "warn" else "")
                sm_cls = "val-red" if sm >= 15.0 else ""
                margin_cell = (
                    f'<td style="text-align:right;white-space:nowrap;">'
                    f'<span class="{m_cls}"><strong>5D {m5:+,}張</strong></span><br>'
                    f'<small style="color:#64748b;">當日 {m1:+,} ｜ <span class="{sm_cls}">券資比 {sm:.1f}%</span></small></td>'
                )
        else:
            margin_cell = '<td style="text-align:right;color:#94a3b8;">—</td>'
        ed = it.get("etf_distortion") or {}
        ed_str = (
            f'<div style="font-size:0.71rem;color:#b91c1c;font-weight:700;margin-top:2px;">⚠️ {ed.get("reason", "")}</div>'
            if ed.get("is_distorted") else ""
        )
        spo_ev = (it.get("chip_events") or {}).get("spo") or {}
        spo_str = (
            f'<div style="font-size:0.71rem;color:#c2410c;font-weight:700;margin-top:2px;">💸 {spo_ev.get("reason", "")}</div>'
            if spo_ev.get("is_sell_pressure_guard") else ""
        )
        rows += f"""
        <tr>
            <td><strong>#{i}</strong></td>
            <td><strong>{_stock_link(it['stock_id'], it['stock_name'])}</strong> {ind_str}<br><div style="margin-top:4px;">{etf_html}</div>{tags_html}{ed_str}{spo_str}</td>
            {_sc_cap_cell(cap_val)}
            <td style="text-align:right;white-space:nowrap;"><strong>{it['price']}</strong><br><small style="color:#be123c;font-weight:700;">20MA {it['bias20']:+.1f}% ｜ 60MA {it['bias60']:+.1f}%</small></td>
            <td style="text-align:right;white-space:nowrap;"><strong style="color:#1d4ed8;">{it['pullback_low']} ～ {it['pullback_high']}</strong><br><small style="color:#64748b;">月線 {it['ma20']} ～ +8%/10MA</small></td>
            <td style="text-align:right;" class="val-red"><strong>{it['o200_now']:.1f}%</strong><br><small style="color:#64748b;">&gt;{it.get('major_threshold', 200)}張｜4W {it['o200_4w']:+.2f}% (連{it['rise_streak']}週)</small></td>
            <td style="text-align:right;" class="val-green"><strong>{it['u10_now']:.1f}%</strong><br><small style="color:#64748b;">&lt;{it.get('retail_threshold', 200)}張｜4W {it['u10_4w']:+.2f}% (連{it['fall_streak']}週)</small></td>
            {_sc_tdcc_cell(it)}
            {margin_cell}
            <td style="text-align:center;"><span class="score-pill" style="background:#be123c;">{it['score']:.0f}</span></td>
        </tr>
        """
    return rows


def _render_floor_alert_rows(items: List[Dict[str, Any]]) -> str:
    if not items:
        return '<tr><td colspan="7" style="text-align:center;color:#64748b;padding:20px;">本週無符合極端超跌且大戶低檔承接之地板股</td></tr>'
    rows = ""
    for i, it in enumerate(items, 1):
        etf_html = _build_etf_pills(it["etfs"])
        cb_tag = (it.get("cb_tag") or "").strip()
        cb_pill = f' <span class="etf-pill" style="{_stage2_pill_style(cb_tag)}">{cb_tag}</span>' if cb_tag else ""
        bm_str = "、".join(it["bottom_masters"]) if it.get("bottom_masters") else "大戶連升承接"
        rows += f"""
        <tr>
            <td><strong>#{i}</strong></td>
            <td><strong>{_stock_link(it['stock_id'], it['stock_name'])}</strong>{cb_pill}<br><div style="margin-top:4px;">{etf_html}</div></td>
            <td style="text-align:right;"><strong>{it['price']}</strong><br><small style="color:#16a34a;">60MA {it['bias60']:+.1f}% ｜ 距半年低 +{it['from_low_pct']:.1f}%</small></td>
            <td style="text-align:right;" class="val-red"><strong>{it['o200_now']:.1f}%</strong><br><small style="color:#64748b;">&gt;{it.get('major_threshold', 200)}張｜4W {it['o200_4w']:+.2f}% (連{it['rise_streak']}週)</small></td>
            <td style="text-align:right;" class="val-green"><strong>{it['u10_now']:.1f}%</strong><br><small style="color:#64748b;">&lt;{it.get('retail_threshold', 200)}張｜4W {it['u10_4w']:+.2f}%</small></td>
            <td style="font-size:0.82rem;color:#334155;">{bm_str}</td>
            <td style="text-align:center;"><span class="score-pill">{it['score']:.0f}</span></td>
        </tr>
        """
    return rows


def _render_history_health_rows(items: List[Dict[str, Any]]) -> str:
    if not items:
        return '<tr><td colspan="7" style="text-align:center;color:#64748b;padding:18px;">近 4 週無前期嚴選入圍紀錄可追蹤</td></tr>'
    rows = ""
    for it in items:
        r_cls = "val-red" if it["ret_pct"] >= 0 else "val-green"
        ma_str = "✅ 站上月線" if it["above_ma20"] else "⚠️ 跌破月線"
        rows += f"""
        <tr>
            <td>{it['week_date']}</td>
            <td><strong>{_stock_link(it['stock_id'], it['stock_name'])}</strong></td>
            <td style="text-align:right;">{it['entry_price']}</td>
            <td style="text-align:right;">{it['current_price']}</td>
            <td style="text-align:right;" class="{r_cls}"><strong>{it['ret_pct']:+.2f}%</strong></td>
            <td style="text-align:right;">{it['o200_2w']:+.2f}% ｜ {ma_str}</td>
            <td><strong>{it['verdict']}</strong></td>
        </tr>
        """
    return rows


def _render_wave_forensics_section(wave_forensics: Dict[str, Any] = None) -> str:
    """Render Saturday's '📚 本週大波段主力覆盤（大漲 Top 3 ✕ 大跌 Top 3）' card."""
    wf = wave_forensics or {}
    rallies = wf.get("rallies") or []
    selloffs = wf.get("selloffs") or []
    if not rallies and not selloffs:
        return ""

    def _fmt_brokers(items: List[Dict[str, Any]]) -> str:
        if not items:
            return '<span style="color:#94a3b8;">—</span>'
        parts = []
        for b in items[:3]:
            bn = html.escape(str(b.get("broker_name") or ""))
            net = int(b.get("net_shares") or 0)
            pur = float(b.get("purity_pct") or 0.0)
            badges = ""
            if b.get("is_pioneer"):
                badges += "⭐"
            if b.get("is_geo"):
                badges += "🏠"
            parts.append(f"<strong>{bn}</strong>{badges}({net:,}張/{pur:.0f}%)")
        return "<br>".join(parts)

    def _render_rows(items: List[Dict[str, Any]], is_rally: bool) -> str:
        if not items:
            return '<tr><td colspan="6" style="text-align:center;color:#94a3b8;padding:12px;">本週無符合門檻之標的</td></tr>'
        ret_col = "#dc2626" if is_rally else "#16a34a"
        rows = []
        for it in items:
            sid = html.escape(str(it.get("stock_id") or ""))
            sname = html.escape(str(it.get("stock_name") or sid))
            ret = float(it.get("wave_ret_pct") or 0.0)
            w_days = int(it.get("window_days") or 20)
            pat = html.escape(str(it.get("pattern_label") or "—"))
            props = it.get("broker_proposals") or []
            prop_txt = (
                f'<span style="color:#0f766e;font-weight:700;">💡 建議追蹤 {len(props)} 家</span>'
                if props else '<span style="color:#94a3b8;">—</span>'
            )
            tpw = it.get("tdcc_pre_wave") or {}
            if tpw.get("available"):
                t_tag = html.escape(str(tpw.get("lead_tag") or "—"))
                o12 = tpw.get("pre_o400_12w")
                h12 = tpw.get("pre_holders_12w_pct")
                t_col = "#0f766e" if (is_rally and tpw.get("hit_expected")) else ("#b91c1c" if (not is_rally and tpw.get("hit_expected")) else "#64748b")
                sub_t = f"起波前 >400張12W {o12:+.2f}% / 股東{h12:+.1f}%" if (o12 is not None and h12 is not None) else ""
                tdcc_cell = f'<td style="font-size:0.78rem;"><div style="font-weight:700;color:{t_col};">{t_tag}</div><div style="font-size:0.71rem;color:#64748b;">{sub_t}</div></td>'
            else:
                tdcc_cell = '<td style="font-size:0.78rem;color:#94a3b8;">—</td>'
            rows.append(
                f"<tr>"
                f"<td>{_stock_link(sid, sname)}<div style='font-size:0.75rem;color:#64748b;'>{it.get('wave_start_date','')}~{it.get('wave_end_date','')}</div></td>"
                f"<td style='text-align:right;font-weight:800;color:{ret_col};'>{ret:+.1f}%<div style='font-size:0.74rem;color:#64748b;'>{w_days}日波段</div></td>"
                f"<td><div style='font-size:0.8rem;font-weight:700;color:#1e293b;'>{pat}</div><div style='font-size:0.74rem;margin-top:2px;'>{prop_txt}</div></td>"
                f"{tdcc_cell}"
                f"<td style='font-size:0.78rem;'>{_fmt_brokers(it.get('pioneer_brokers') or [])}</td>"
                f"<td style='font-size:0.78rem;'>{_fmt_brokers(it.get('persistent_brokers') or [])}</td>"
                f"</tr>"
            )
        return "".join(rows)

    return f"""
    <div class="card" style="border-color:#c7d2fe;background:#f8faff;">
        <div class="card-title" style="color:#312e81;">📚 本週大波段主力覆盤（大漲 Top 3 ✕ 大跌 Top 3｜學習大戶操作模式與集保前兆）</div>
        <div style="font-size:0.82rem;color:#64748b;margin:-6px 0 12px 0;">
            自動抓取本週 20D/10D/5D 持續大漲與大跌標的（含前 20 大權值股），零未來函數回溯「<strong>起波前集保前兆（>400張%×股東數×位階）</strong> ✕ 發動前先知分點（⭐）✕ 波段持續主力（純度≥65%）」；提案將於每月全專案健檢第 6 柱匯總高預測率模式與候選分點供審核（<strong>不會自動改寫追蹤清單</strong>）。
        </div>
        <div style="font-weight:800;color:#b91c1c;font-size:0.9rem;margin:8px 0 6px;">🔴 持續大漲 Top {len(rallies)}（拆解誰在拉抬與起漲前兆）</div>
        <div class="table-wrap" style="margin-bottom:14px;">
            <table>
                <thead><tr><th>標的 / 波段區間</th><th style="text-align:right;">波段漲幅</th><th>驅動模式歸因</th><th>起漲前集保前兆</th><th>起漲前先知</th><th>波段持續主力</th></tr></thead>
                <tbody>{_render_rows(rallies, True)}</tbody>
            </table>
        </div>
        <div style="font-weight:800;color:#15803d;font-size:0.9rem;margin:8px 0 6px;">🟢 持續大跌 Top {len(selloffs)}（拆解誰在倒貨與起跌前兆）</div>
        <div class="table-wrap">
            <table>
                <thead><tr><th>標的 / 波段區間</th><th style="text-align:right;">波段跌幅</th><th>驅動模式歸因</th><th>起跌前集保前兆</th><th>起跌前先跑</th><th>波段持續賣方</th></tr></thead>
                <tbody>{_render_rows(selloffs, False)}</tbody>
            </table>
        </div>
    </div>
    """


def _render_52w_lifecycle_section(lifecycle_scan: Dict[str, Any] = None) -> str:
    """Render the dedicated '🔭 52 週集保生命週期雙榜（潛伏吸籌剪刀差 × 高檔背離逃命警戒）' card."""
    lc = lifecycle_scan or {}
    acc_list = lc.get("accumulation_list") or []
    div_list = lc.get("divergence_list") or []
    v3_list = lc.get("v3_turn_list") or []
    v3_total = int(lc.get("v3_turn_total") or len(v3_list))
    sc = lc.get("stage_counts") or {}
    if not lc and not acc_list and not div_list and not v3_list:
        return ""

    def _rows(items: List[Dict[str, Any]], is_acc: bool) -> str:
        if not items:
            empty_msg = "本週無完全符合 52W 潛伏吸籌剪刀差之標的" if is_acc else "本週無觸發 52W 高檔背離派發警戒之標的"
            return f'<tr><td colspan="7" style="text-align:center;color:#64748b;padding:18px;">{empty_msg}</td></tr>'
        out = ""
        for idx, it in enumerate(items, 1):
            mega_pill = (
                ' <span class="etf-pill" style="background:#ede9fe;color:#6d28d9;border-color:#c4b5fd;">🏛️權值</span>'
                if it.get("is_mega_cap") else ""
            )
            ind_pill = (
                f' <span class="etf-pill" style="background:#f8fafc;color:#475569;border-color:#cbd5e1;">{it["industry"]}</span>'
                if it.get("industry") else ""
            )
            o_cls = "val-red" if float(it.get("o400_12w") or 0) >= 0 else "val-green"
            h_cls = "val-green" if float(it.get("holders_12w_pct") or 0) <= 0 else "val-red"
            p_cls = "val-red" if float(it.get("price_12w_pct") or 0) >= 0 else "val-green"
            pill_bg = "#0f766e" if is_acc else "#b91c1c"
            cap_val = float(it.get("cap_yi") or 0.0)
            cap_txt = f"{cap_val:.1f}億" if cap_val > 0 else "—"
            er_val = it.get("er_12w")
            r_val = it.get("mirror_corr_26w")
            ct_meta = (
                f" ｜ ER {float(er_val):.2f}・r {float(r_val):+.2f}"
                if (er_val is not None and r_val is not None) else ""
            )
            out += f"""
            <tr>
                <td><strong>#{idx}</strong></td>
                <td><strong>{_stock_link(it['stock_id'], it['stock_name'])}</strong>{mega_pill}{ind_pill}<br><small style="color:#64748b;">股本 {cap_txt} ｜ {int(it.get('weeks_count') or 0)}W 真實資料{ct_meta}</small></td>
                <td style="text-align:right;"><strong>{it['price']}</strong><br><small class="{p_cls}">12W {float(it.get('price_12w_pct') or 0):+.1f}% ｜ 位階 {float(it.get('price_pos_52w') or 0):.0f}%</small></td>
                <td style="text-align:right;" class="{o_cls}"><strong>{float(it.get('o400_now') or 0):.2f}%</strong><br><small style="color:#64748b;">12W {float(it.get('o400_12w') or 0):+.2f}% / 4W {float(it.get('o400_4w') or 0):+.2f}%</small></td>
                <td style="text-align:right;"><strong>{float(it.get('o400_pos_52w') or 0):.0f}%</strong></td>
                <td style="text-align:right;" class="{h_cls}"><strong>{int(it.get('holders_now') or 0):,}</strong><br><small style="color:#64748b;">12W {float(it.get('holders_12w_pct') or 0):+.1f}% / 4W {float(it.get('holders_4w_pct') or 0):+.1f}%</small></td>
                <td style="text-align:center;"><span class="score-pill" style="background:{pill_bg};">{float(it.get('signal_score') or 0):.0f}</span></td>
            </tr>
            """
        return out

    def _v3_rows(items: List[Dict[str, Any]]) -> str:
        if not items:
            return '<tr><td colspan="7" style="text-align:center;color:#64748b;padding:18px;">本週無觸發「低中位階 4W 鏡像轉折（r≤-0.75・ER4W≥0.70・位階≤70%）」之早期標的</td></tr>'
        out = ""
        for idx, it in enumerate(items, 1):
            mega_pill = (
                ' <span class="etf-pill" style="background:#ede9fe;color:#6d28d9;border-color:#c4b5fd;">🏛️權值</span>'
                if it.get("is_mega_cap") else ""
            )
            ind_pill = (
                f' <span class="etf-pill" style="background:#f8fafc;color:#475569;border-color:#cbd5e1;">{it["industry"]}</span>'
                if it.get("industry") else ""
            )
            p4_val = float(it.get("price_4w_pct") or 0)
            p_cls = "val-red" if p4_val >= 0 else "val-green"
            cap_val = float(it.get("cap_yi") or 0.0)
            cap_txt = f"{cap_val:.1f}億" if cap_val > 0 else "—"
            out += f"""
            <tr>
                <td><strong>#{idx}</strong></td>
                <td><strong>{_stock_link(it['stock_id'], it['stock_name'])}</strong>{mega_pill}{ind_pill}<br><small style="color:#64748b;">股本 {cap_txt} ｜ ER4W {float(it.get('er_4w') or 0):.2f}・r(26W) {float(it.get('mirror_corr_26w') or 0):+.2f}</small></td>
                <td style="text-align:right;"><strong>{it['price']}</strong><br><small class="{p_cls}">4W {p4_val:+.1f}% ｜ 位階 {float(it.get('price_pos_52w') or 0):.0f}%</small></td>
                <td style="text-align:right;" class="val-red"><strong>{float(it.get('o400_now') or 0):.2f}%</strong><br><small style="color:#64748b;">4W {float(it.get('o400_4w') or 0):+.2f}% / 前4W {float(it.get('o400_prev4w') or 0):+.2f}%</small></td>
                <td style="text-align:right;"><strong>{float(it.get('o400_pos_52w') or 0):.0f}%</strong></td>
                <td style="text-align:right;" class="val-green"><strong>{int(it.get('holders_now') or 0):,}</strong><br><small style="color:#64748b;">4W {float(it.get('holders_4w_pct') or 0):+.1f}% / 12W {float(it.get('holders_12w_pct') or 0):+.1f}%</small></td>
                <td style="text-align:center;"><span class="score-pill" style="background:#b45309;">{float(it.get('v3_turn_score') or 0):.0f}</span></td>
            </tr>
            """
        return out

    return f"""
    <div class="card" style="border-color:#93c5fd;background:#f8fbff;">
        <div class="card-title" style="color:#1e3a8a;">🔭 52 週集保生命週期雙榜（🐟 潛伏吸籌剪刀差 × 🚨 高檔背離逃命警戒｜含台灣50前20大權值股）</div>
        <div style="font-size:0.82rem;color:#475569;margin:-6px 0 10px 0;">
            獨立掃描 <strong>{int(lc.get('scanned_count') or 0)} / {int(lc.get('total_universe') or 0)} 檔</strong>（ETF 成分股池＋前 20 大權值股，<strong>不汙染上方小股本 B1 嚴選與回測</strong>）；嚴格採真實 <strong>52 週 &gt;400張大戶% × 總股東人數 × 週收盤價</strong>，並套用<strong>好球帶濾網（ER≥0.45・鏡像r≤-0.50・單週佔比&lt;65%）</strong>，主動放棄雜亂股。
            <div style="margin-top:6px;display:flex;flex-wrap:wrap;gap:6px;font-size:0.78rem;">
                <span class="etf-pill" style="background:#dcfce7;color:#166534;border-color:#86efac;">✅ 好球帶通過 {int(lc.get('clean_trend_count') or 0)} / {int(lc.get('scanned_count') or 0)}</span>
                <span class="etf-pill" style="background:#f1f5f9;color:#475569;border-color:#cbd5e1;">🔇 雜亂棄權 {int(lc.get('abstained_count') or 0)}</span>
                <span class="etf-pill" style="background:#ecfdf5;color:#047857;border-color:#6ee7b7;">🐟 潛伏吸籌 {sc.get('stealth_accumulation', 0)}</span>
                <span class="etf-pill" style="background:#fef3c7;color:#b45309;border-color:#fcd34d;">⚡ 低檔4W轉折 {v3_total}</span>
                <span class="etf-pill" style="background:#eff6ff;color:#1d4ed8;border-color:#93c5fd;">🚀 高檔鎖碼 {sc.get('locked_markup', 0)}</span>
                <span class="etf-pill" style="background:#fef2f2;color:#b91c1c;border-color:#fca5a5;">🚨 高檔背離 {sc.get('top_divergence', 0)}</span>
                <span class="etf-pill" style="background:#fffbeb;color:#b45309;border-color:#fcd34d;">🧊 空頭派發 {sc.get('bear_distribution', 0)}</span>
                <span class="etf-pill" style="background:#f8fafc;color:#475569;border-color:#cbd5e1;">⚪ 中性整理 {sc.get('neutral', 0)}</span>
            </div>
        </div>
        <div style="font-weight:800;color:#0f766e;font-size:0.9rem;margin:8px 0 6px;">🐟 潛伏吸籌剪刀差榜（Top {len(acc_list)} / 共 {int(lc.get('accumulation_total') or len(acc_list))} 檔）— &gt;400張站52W高位 × 人數續降 × 股價未過熱</div>
        <div class="table-wrap" style="margin-bottom:14px;">
            <table>
                <thead><tr><th>名次</th><th>標的 / 屬性</th><th style="text-align:right;">現價 / 12W位階</th><th style="text-align:right;">&gt;400張大戶%</th><th style="text-align:right;">52W分位</th><th style="text-align:right;">總股東人數</th><th style="text-align:center;">訊號強度</th></tr></thead>
                <tbody>{_rows(acc_list, True)}</tbody>
            </table>
        </div>
        <div style="font-weight:800;color:#b91c1c;font-size:0.9rem;margin:8px 0 6px;">🚨 高檔背離逃命警戒榜（Top {len(div_list)} / 共 {int(lc.get('divergence_total') or len(div_list))} 檔）— 股價相對高檔 × 大戶倒貨 × 散戶暴增</div>
        <div class="table-wrap" style="margin-bottom:14px;">
            <table>
                <thead><tr><th>名次</th><th>標的 / 屬性</th><th style="text-align:right;">現價 / 12W位階</th><th style="text-align:right;">&gt;400張大戶%</th><th style="text-align:right;">52W分位</th><th style="text-align:right;">總股東人數</th><th style="text-align:center;">警戒強度</th></tr></thead>
                <tbody>{_rows(div_list, False)}</tbody>
            </table>
        </div>
        <div style="font-weight:800;color:#b45309;font-size:0.9rem;margin:8px 0 6px;">⚡ 低中位階 4W 鏡像轉折觀察池（Top {len(v3_list)} / 共 {v3_total} 檔）— 早期雷達｜303檔實測 T+4W 66.7%・PF 4.45（須等關鍵分點確認再試單，不混入上方 12W 雙榜）</div>
        <div class="table-wrap">
            <table>
                <thead><tr><th>名次</th><th>標的 / 屬性</th><th style="text-align:right;">現價 / 52W位階</th><th style="text-align:right;">&gt;400張大戶%</th><th style="text-align:right;">52W分位</th><th style="text-align:right;">總股東人數</th><th style="text-align:center;">轉折評分</th></tr></thead>
                <tbody>{_v3_rows(v3_list)}</tbody>
            </table>
        </div>
    </div>
    """


def generate_screener_html(
    universe_info: Dict[str, Any],
    tdcc_week: str,
    strict_list: List[Dict[str, Any]],
    watch_list: List[Dict[str, Any]],
    backtest: Dict[str, Any],
    out_path: Path,
    market_regime: Dict[str, Any] = None,
    floor_alerts: List[Dict[str, Any]] = None,
    history_health: List[Dict[str, Any]] = None,
    hot_industries: List[Any] = None,
    overheated_list: List[Dict[str, Any]] = None,
    wave_forensics: Dict[str, Any] = None,
    steady_list: List[Dict[str, Any]] = None,
    lifecycle_scan: Dict[str, Any] = None,
) -> Path:
    mr = market_regime or {"is_bull": False, "available": False, "close": 0.0, "ma20": 0.0, "bias20": 0.0, "date": ""}
    if mr.get("available") is False:
        regime_banner = (
            '<div style="background:#fffbeb;border:1px solid #fcd34d;color:#92400e;padding:12px 16px;'
            'border-radius:10px;margin-bottom:18px;font-weight:700;">'
            '⚠️ 大盤多空濾網資料缺漏（無法取得 0050 收盤）— 依保守防禦原則暫停自動匯出嚴選清單，請人工確認大盤位階。</div>'
        )
    elif mr["is_bull"]:
        regime_banner = (
            f'<div style="background:#f0fdf4;border:1px solid #86efac;color:#166534;padding:12px 16px;'
            f'border-radius:10px;margin-bottom:18px;font-weight:700;">'
            f'🟢 大盤多空濾網：0050 收盤 {mr["close"]} 元（20MA {mr["ma20"]} 元，乖離 {mr["bias20"]:+.2f}%）— '
            f'站上月線，允許依右側嚴選標的進場。</div>'
        )
    else:
        regime_banner = (
            f'<div style="background:#fef2f2;border:1px solid #fca5a5;color:#991b1b;padding:12px 16px;'
            f'border-radius:10px;margin-bottom:18px;font-weight:700;">'
            f'🔴 大盤多空濾網警示：0050 收盤 {mr["close"]} 元低於 20MA（{mr["ma20"]} 元，乖離 {mr["bias20"]:+.2f}%）— '
            f'處於月線下修正期，建議暫停新開倉（本週清單僅供觀察，不主動連動至平日日報）。</div>'
        )
    etf_badges = " ".join(
        f'<span class="etf-header-pill"><strong>{e["code"]}</strong> {e["name"]} ({e["count"]}檔)</span>'
        for e in universe_info["etf_stats"]
    )
    recent_bt_rows = ""
    for t in backtest.get("recent_trades", [])[:10]:
        r2 = f"{t['ret_2w']:+.1f}%" if t.get("ret_2w") is not None else "—"
        r3 = f"{t['ret_3w']:+.1f}%" if t.get("ret_3w") is not None else "—"
        r4 = f"{t['ret_4w']:+.1f}%" if t.get("ret_4w") is not None else "—"
        r8 = f"{t['ret_8w']:+.1f}%" if t.get("ret_8w") is not None else "—"
        c3 = "val-red" if (t.get("ret_3w") or 0) > 0 else "val-green"
        c4 = "val-red" if (t.get("ret_4w") or 0) > 0 else "val-green"
        mdd3 = t.get("mdd_3w")
        mdd3_txt = f"{mdd3:.1f}%" if mdd3 is not None else f"{t.get('mdd_4w', 0.0):.1f}%"
        recent_bt_rows += f"""
        <tr>
            <td>{t['signal_date']}</td>
            <td><strong>{_stock_link(t['stock_id'], t['stock_name'])}</strong></td>
            <td style="text-align:right;">{t['entry_price']}</td>
            <td style="text-align:right;">{r2}</td>
            <td style="text-align:right;" class="{c3}"><strong>{r3}</strong></td>
            <td style="text-align:right;" class="{c4}">{r4}</td>
            <td style="text-align:right;">{r8}</td>
            <td style="text-align:right;color:#64748b;">{mdd3_txt}</td>
        </tr>
        """

    def _render_steady_low_price_rows(items: List[Dict[str, Any]]) -> str:
        if not items:
            return '<tr><td colspan="7" style="text-align:center;color:#64748b;padding:20px;">本週無完全符合「≤100元・60D振幅≤3.5%・無CB套利・大戶/法人穩」之標的</td></tr>'
        out = ""
        for idx, it in enumerate(items, 1):
            rp = it.get("range_profile") or {}
            amp_txt = f"{float(it['avg_amp_60d']):.2f}%" if it.get("avg_amp_60d") is not None else "—"
            box_txt = (
                f"{rp['box_low_60d']:.2f}~{rp['box_high_60d']:.2f}<br>"
                f"<small style='color:#475569;'>位階 {rp['pos_pct']:.0f}%｜{rp['zone_label']}</small>"
                if rp.get("available") else "—"
            )
            src_tag = (
                '<span class="etf-pill" style="background:#ecfdf5;color:#047857;border-color:#a7f3d0;">嚴選</span>'
                if it.get("steady_source") == "strict"
                else '<span class="etf-pill" style="background:#f8fafc;color:#475569;border-color:#cbd5e1;">觀察</span>'
            )
            dt_txt = f"{float(it['dt_ratio']):.1f}%" if it.get("dt_ratio") is not None else "—"
            out += f"""
            <tr>
                <td><strong>#{idx}</strong></td>
                <td><strong>{_stock_link(it['stock_id'], it['stock_name'])}</strong> {src_tag}<br><small style="color:#64748b;">股本 {float(it.get('cap_yi') or 0.0):.1f}億</small></td>
                <td style="text-align:right;"><strong>{it['price']}</strong><br><small style="color:#64748b;">60MA {it['bias60']:+.1f}%</small></td>
                <td style="text-align:right;">{amp_txt}<br><small style="color:#64748b;">當沖 {dt_txt}</small></td>
                <td style="font-size:0.82rem;">{box_txt}</td>
                {_sc_tdcc_cell(it)}
                <td style="text-align:center;"><span class="score-pill" style="background:#0f766e;">{float(it.get('score', 0.0)):.0f}</span></td>
            </tr>
            """
        return out

    bt_wr3 = backtest.get("win_rate_3w", 0.0)
    bt_avg3 = backtest.get("avg_ret_3w", 0.0)
    bt_pf3 = backtest.get("pf_3w", 0.0)
    bt_avg_mdd3 = backtest.get("avg_mdd_3w", backtest.get("avg_mdd_4w", 0.0))
    bt_worst_mdd3 = backtest.get("worst_mdd_3w", backtest.get("worst_mdd_4w", 0.0))

    top_charts_html = _render_top_charts(strict_list if strict_list else watch_list)
    bt_chart_script = f"""
    <script>
    (function initBtChart(retry) {{
        var dom = document.getElementById('bt_perf_chart');
        if (!dom) return;
        if (typeof echarts === 'undefined') {{
            if ((retry || 0) < 15) setTimeout(function(){{ initBtChart((retry||0)+1); }}, 200);
            return;
        }}
        var ch = echarts.init(dom);
        ch.setOption({{
            animation: false,
            tooltip: {{ trigger: 'axis' }},
            legend: {{ data: ['勝率 (%)', '平均報酬 (%)'], top: 0 }},
            grid: {{ left: 45, right: 45, top: 34, bottom: 26 }},
            xAxis: {{ type: 'category', data: ['T+2週 (10D)', 'T+3週 (15D)', 'T+4週 (20D)', 'T+8週 (40D)'] }},
            yAxis: [
                {{ type: 'value', name: '勝率%', min: 0, max: 100 }},
                {{ type: 'value', name: '報酬%' }}
            ],
            series: [
                {{ name: '勝率 (%)', type: 'bar', barWidth: 36, data: [{backtest.get('win_rate_2w', 0.0)}, {bt_wr3}, {backtest.get('win_rate_4w', 0.0)}, {backtest.get('win_rate_8w', 0.0)}], itemStyle: {{ color: '#2563eb', borderRadius: [6,6,0,0] }} }},
                {{ name: '平均報酬 (%)', type: 'line', yAxisIndex: 1, data: [{backtest.get('avg_ret_2w', 0.0)}, {bt_avg3}, {backtest.get('avg_ret_4w', 0.0)}, {backtest.get('avg_ret_8w', 0.0)}], itemStyle: {{ color: '#dc2626' }}, lineStyle: {{ width: 3 }} }}
            ]
        }});
        window.addEventListener('resize', function(){{ ch.resize(); }});
    }})();
    </script>
    """

    html = f"""<!DOCTYPE html>
<html lang="zh-TW">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>台股潛力股籌碼掃描週報 - {tdcc_week}</title>
    <script src="https://cdn.jsdelivr.net/npm/echarts@5.4.3/dist/echarts.min.js"></script>
    <script>
        if (typeof echarts === 'undefined') {{
            document.write('<script src="https://cdnjs.cloudflare.com/ajax/libs/echarts/5.4.3/echarts.min.js"></scr' + 'ipt>');
        }}
    </script>
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang TC", "Microsoft JhengHei", sans-serif; background:#f1f5f9; color:#0f172a; margin:0; padding:20px 12px; line-height:1.55; }}
        .container {{ max-width: 1120px; margin: 0 auto; }}
        .hero {{ background: linear-gradient(135deg, #0f172a 0%, #1e3a8a 100%); color:#fff; padding:24px 28px; border-radius:14px; margin-bottom:20px; box-shadow:0 4px 14px rgba(15,23,42,0.12); }}
        .hero h1 {{ margin:0 0 8px 0; font-size:1.55rem; }}
        .hero-meta {{ font-size:0.9rem; color:#cbd5e1; margin-bottom:12px; }}
        .etf-header-pill {{ display:inline-block; background:rgba(255,255,255,0.14); padding:4px 10px; border-radius:20px; font-size:0.8rem; margin:3px 6px 3px 0; }}
        .card {{ background:#fff; border:1px solid #e2e8f0; border-radius:12px; padding:20px; margin-bottom:20px; box-shadow:0 1px 4px rgba(0,0,0,0.04); }}
        .card-title {{ font-size:1.12rem; font-weight:700; margin:0 0 14px 0; display:flex; align-items:center; gap:8px; border-bottom:1px solid #f1f5f9; padding-bottom:10px; }}
        .kpi-grid {{ display:grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap:12px; margin-bottom:16px; }}
        .kpi {{ background:#f8fafc; border:1px solid #e2e8f0; border-radius:10px; padding:12px 14px; }}
        .kpi-label {{ font-size:0.78rem; color:#64748b; }}
        .kpi-val {{ font-size:1.25rem; font-weight:800; margin-top:4px; }}
        table {{ width:100%; border-collapse:collapse; font-size:0.88rem; }}
        th, td {{ padding:10px 8px; border-bottom:1px solid #f1f5f9; vertical-align:middle; }}
        th {{ background:#f8fafc; color:#475569; font-weight:700; text-align:left; font-size:0.82rem; }}
        .table-wrap {{ overflow-x:auto; }}
        .val-red {{ color:#dc2626; }}
        .val-green {{ color:#16a34a; }}
        .val-warn {{ color:#d97706; font-weight:700; }}
        .etf-pill {{ display:inline-block; background:#eff6ff; color:#1d4ed8; border:1px solid #bfdbfe; padding:1px 6px; border-radius:4px; font-size:0.72rem; margin-right:3px; }}
        .badge {{ display:inline-block; padding:3px 8px; border-radius:6px; font-size:0.76rem; font-weight:700; }}
        .badge-up {{ background:#fef2f2; color:#dc2626; border:1px solid #fecaca; }}
        .badge-base {{ background:#f0fdf4; color:#15803d; border:1px solid #bbf7d0; }}
        .badge-cons {{ background:#f8fafc; color:#475569; border:1px solid #cbd5e1; }}
        .score-pill {{ display:inline-block; background:#1e3a8a; color:#fff; font-weight:800; padding:3px 10px; border-radius:14px; font-size:0.85rem; }}
        .stock-link {{ color:#0f172a; text-decoration:none; border-bottom:1px dashed #94a3b8; transition:color 0.15s, border-color 0.15s; }}
        .stock-link:hover {{ color:#2563eb; border-bottom-color:#2563eb; }}
        .hs-icon-link {{ display:inline-block; margin-left:6px; font-size:0.82rem; text-decoration:none; opacity:0.8; transition:opacity 0.15s, transform 0.15s; }}
        .hs-icon-link:hover {{ opacity:1; transform:scale(1.15); }}
        .charts-grid {{ display:grid; grid-template-columns: repeat(auto-fit, minmax(310px, 1fr)); gap:16px; }}
        .chart-card {{ border:1px solid #e2e8f0; border-radius:10px; padding:14px; background:#fff; }}
        .chart-card-head {{ display:flex; justify-content:space-between; align-items:center; margin-bottom:4px; }}
        .filterbar {{ background:#fff; border:1px solid #e2e8f0; border-radius:12px; padding:10px 14px; margin-bottom:16px; display:flex; flex-wrap:wrap; gap:8px; align-items:center; box-shadow:0 1px 4px rgba(0,0,0,0.04); }}
        .fbtn {{ border:1px solid #cbd5e1; background:#f8fafc; color:#334155; border-radius:999px; padding:5px 12px; font-size:0.8rem; font-weight:700; cursor:pointer; }}
        .fbtn.active {{ background:#0f172a; color:#fff; border-color:#0f172a; }}
        .fbtn.tdcc-toggle.active {{ background:#b91c1c; border-color:#b91c1c; color:#fff; }}
        .captag {{ font-size:0.65rem; font-weight:700; padding:1px 5px; border-radius:4px; }}
        .cap-sm {{ background:#fee2e2; color:#b91c1c; }}
        .cap-md {{ background:#eff6ff; color:#1d4ed8; }}
        .cap-lg {{ background:#f1f5f9; color:#64748b; }}
    </style>
</head>
<body>
<div class="container">
    <div class="hero">
        <h1>🔍 台股潛力股籌碼掃描週報（右側轉強 ✕ 大盤月線濾網 ✕ 大戶吸籌）</h1>
        <div class="hero-meta">
            集保基準週：<strong>{tdcc_week}</strong> ｜ 選股池總計：<strong>{len(universe_info['stocks'])} 檔</strong>（已排除前20大權值，月度檢視：{universe_info['month']}） ｜ 本週右側嚴選：<strong>{len(strict_list)} 檔</strong>
        </div>
        <div>{etf_badges}</div>
    </div>

    {regime_banner}

    <div class="card">
        <div class="card-title">📊 策略量化回測績效驗證（B1：17 ETF ＋ 高息護欄 ＋ 大盤站上月線濾網，T+3週主出場）</div>
        <div class="kpi-grid">
            <div class="kpi"><div class="kpi-label">歷史觸發訊號總數</div><div class="kpi-val">{backtest['total_signals']} 次</div></div>
            <div class="kpi"><div class="kpi-label">⭐ T+3週 (15D) 勝率</div><div class="kpi-val val-red">{bt_wr3}%</div></div>
            <div class="kpi"><div class="kpi-label">⭐ T+3週 均報酬 / PF</div><div class="kpi-val {'val-red' if bt_avg3>=0 else 'val-green'}">{bt_avg3:+.2f}% / {bt_pf3:.2f}</div></div>
            <div class="kpi"><div class="kpi-label">T+4週 (20D) 勝率 / 均報酬</div><div class="kpi-val">{backtest.get('win_rate_4w', 0.0)}% / {backtest.get('avg_ret_4w', 0.0):+.2f}%</div></div>
            <div class="kpi"><div class="kpi-label">T+8週 (40D) 勝率 / 均報酬</div><div class="kpi-val">{backtest.get('win_rate_8w', 0.0)}% / {backtest.get('avg_ret_8w', 0.0):+.2f}%</div></div>
            <div class="kpi"><div class="kpi-label">3週持有 平均/極端最大回檔</div><div class="kpi-val val-green">{bt_avg_mdd3:.1f}% / {bt_worst_mdd3:.1f}%</div></div>
        </div>
        <div id="bt_perf_chart" style="width:100%;height:240px;margin-bottom:16px;"></div>
        {bt_chart_script}
        <div class="table-wrap">
            <table>
                <thead><tr><th>觸發週</th><th>標的</th><th style="text-align:right;">T+1開盤進場</th><th style="text-align:right;">T+2週</th><th style="text-align:right;">⭐ T+3週</th><th style="text-align:right;">T+4週</th><th style="text-align:right;">T+8週</th><th style="text-align:right;">3W最大回檔</th></tr></thead>
                <tbody>{recent_bt_rows}</tbody>
            </table>
        </div>
    </div>

    <div class="filterbar" id="scFilterBar">
        <span style="font-size:0.8rem;font-weight:700;color:#334155;">📏 股本篩選：</span>
        <button type="button" class="fbtn active" data-capmax="99999" onclick="setScCap(this)">全部股本</button>
        <button type="button" class="fbtn" data-capmax="15" onclick="setScCap(this)">🔥 ≤15億（輕股本）</button>
        <button type="button" class="fbtn" data-capmax="35" onclick="setScCap(this)">⭐ ≤35億（中小）</button>
        <button type="button" class="fbtn tdcc-toggle" onclick="toggleScTdcc(this)">🏆 只看鐵板保護／轉折吸籌</button>
        <span id="scFilterCount" style="margin-left:auto;font-size:0.78rem;color:#64748b;font-weight:600;"></span>
    </div>

    <div class="card">
        <div class="card-title">🏆 本週嚴選潛力股排行榜（右側轉強 ＋ 26W 籌碼保護 ＋ 營收動能 ＋ 關鍵分點驗證）</div>
        <div style="font-size:0.83rem;color:#475569;margin:-4px 0 12px 0;">
            🔥 <strong>本週熱門族群集中度</strong>：{' ｜ '.join(f'{ind} ({cnt}檔)' for ind, cnt in (hot_industries or [])) or '分散輪動'}
        </div>
        <div class="table-wrap">
            <table>
                <thead>
                    <tr>
                        <th>名次</th><th>標的 / 所屬 ETF 成分</th><th style="text-align:right;">股本</th><th style="text-align:right;">現價 / 位階乖離</th><th>型態判定</th>
                        <th style="text-align:right;">主力大戶<br><small>(等市值動態)</small></th><th style="text-align:right;">散戶浮額<br><small>(等市值動態)</small></th><th>26W 籌碼保護</th>
                        <th style="text-align:right;">5D/20D量比</th><th style="text-align:right;">真實當沖比</th><th style="text-align:center;">潛力評分</th>
                    </tr>
                </thead>
                <tbody>{_render_candidate_rows(strict_list)}</tbody>
            </table>
        </div>
    </div>

    <div class="card" style="border-color:#6ee7b7;">
        <div class="card-title" style="color:#0f766e;">🛡️ 低價穩健波段＆區間操作首選榜（≤100 元・60D 振幅 ≤3.5%・不限股本）</div>
        <div style="font-size:0.82rem;color:#475569;margin:-6px 0 12px 0;">
            對標「長榮航型」親民好分批、洗盤溫和、無 CB 套利／ETF 失真／現增賣壓，且集保大戶穩定或法人連買之標的；不設股本上限，並自動保留區段 4 推薦席次（1 檔穩健＋1 檔爆發）。
        </div>
        <div class="table-wrap">
            <table>
                <thead>
                    <tr>
                        <th>名次</th><th>標的 / 股本</th><th style="text-align:right;">現價 / 60MA</th>
                        <th style="text-align:right;">60D均振幅 / 當沖</th><th>60D 箱型區間與燈號</th>
                        <th>26W 籌碼保護</th><th style="text-align:center;">潛力評分</th>
                    </tr>
                </thead>
                <tbody>{_render_steady_low_price_rows(steady_list or [])}</tbody>
            </table>
        </div>
    </div>

    <div class="card">
        <div class="card-title">📈 Top 潛力股近 12 週「大戶 vs 散戶」籌碼剪刀差趨勢圖</div>
        {top_charts_html}
    </div>

    <div class="card" style="border-color:#fda4af;">
        <div class="card-title" style="color:#be123c;">🔥 籌碼極強但已過熱（等拉回清單 — 籌碼全過關，僅因短線急拉乖離過大排除）</div>
        <div style="font-size:0.82rem;color:#64748b;margin:-6px 0 12px 0;">
            符合 B1 雙軌籌碼與 26W 保護條件，但因 <strong>20MA 乖離 &gt; +12%（或 60MA 乖離 &gt; +15%）</strong> 遭防追高安全閥剔除；不混入上方嚴選與歷史回測，建議等拉回至目標區間且量縮再評估。
        </div>
        <div class="table-wrap">
            <table>
                <thead>
                    <tr>
                        <th>名次</th><th>標的 / 所屬 ETF / 資券標籤</th><th style="text-align:right;">股本</th><th style="text-align:right;">現價 / 過熱乖離</th>
                        <th style="text-align:right;">建議等拉回區間</th><th style="text-align:right;">主力大戶<br><small>(等市值動態)</small></th>
                        <th style="text-align:right;">散戶浮額<br><small>(等市值動態)</small></th><th>26W 籌碼保護</th>
                        <th style="text-align:right;">5D 融資增減 / 券資比</th><th style="text-align:center;">強勢評分</th>
                    </tr>
                </thead>
                <tbody>{_render_overheated_pullback_rows(overheated_list or [])}</tbody>
            </table>
        </div>
    </div>

    <div class="card">
        <div class="card-title">🔄 前期推薦股籌碼健檢（過去 4 週嚴選追蹤與退場紀律）</div>
        <div class="table-wrap">
            <table>
                <thead>
                    <tr>
                        <th>推薦週</th><th>標的</th><th style="text-align:right;">進場價</th><th style="text-align:right;">最新價</th>
                        <th style="text-align:right;">累計報酬</th><th style="text-align:right;">大戶2W / 月線</th><th>健檢結論</th>
                    </tr>
                </thead>
                <tbody>{_render_history_health_rows(history_health or [])}</tbody>
            </table>
        </div>
    </div>

    <div class="card" style="border-color:#fdba74;">
        <div class="card-title" style="color:#c2410c;">🚨 地板抄底警報（極端超跌 ＋ 大戶／買底神手低檔承接，僅供搶反彈參考）</div>
        <div style="font-size:0.82rem;color:#64748b;margin:-6px 0 12px 0;">
            獨立監控「60MA 負乖離 &le; -10% 或距半年低點 &le; +8%」且大戶低檔吸籌之超跌標的；不混入上方右側主策略與回測統計。
        </div>
        <div class="table-wrap">
            <table>
                <thead>
                    <tr>
                        <th>名次</th><th>標的 / 所屬 ETF</th><th style="text-align:right;">現價 / 超跌位階</th>
                        <th style="text-align:right;">主力大戶<br><small>(等市值動態)</small></th><th style="text-align:right;">散戶浮額<br><small>(等市值動態)</small></th>
                        <th>買底神手 / 承接共振</th><th style="text-align:center;">反彈評分</th>
                    </tr>
                </thead>
                <tbody>{_render_floor_alert_rows((floor_alerts or [])[:10])}</tbody>
            </table>
        </div>
    </div>

    {_render_52w_lifecycle_section(lifecycle_scan)}

    {_render_wave_forensics_section(wave_forensics)}

    <div class="card">
        <div class="card-title">👀 觀察名單（符合雙向籌碼趨勢但增幅較緩、散戶浮額重或當沖偏高）</div>
        <div class="table-wrap">
            <table>
                <thead>
                    <tr>
                        <th>名次</th><th>標的 / 所屬 ETF 成分</th><th style="text-align:right;">股本</th><th style="text-align:right;">現價 / 位階乖離</th><th>型態判定</th>
                        <th style="text-align:right;">主力大戶<br><small>(等市值動態)</small></th><th style="text-align:right;">散戶浮額<br><small>(等市值動態)</small></th><th>26W 籌碼保護</th>
                        <th style="text-align:right;">5D/20D量比</th><th style="text-align:right;">真實當沖比</th><th style="text-align:center;">評分</th>
                    </tr>
                </thead>
                <tbody>{_render_candidate_rows(watch_list[:15])}</tbody>
            </table>
        </div>
    </div>

    <div class="card" style="background:#f8fafc;color:#475569;font-size:0.84rem;">
        <div class="card-title" style="font-size:1rem;">🔎 資料來源與核實連結</div>
        <ul style="margin:0;padding-left:20px;line-height:1.8;">
            <li><strong>ETF 成分股與權重（月度更新）</strong>：ETF資訊網 —
                <a href="https://www.etfinfo.tw/etf/00984A" target="_blank">00984A 主動安聯台灣高息</a> ｜
                <a href="https://www.etfinfo.tw/etf/00944" target="_blank">00944 野村臺灣趨勢動能高息</a> ｜
                <a href="https://www.etfinfo.tw/etf/00733" target="_blank">00733 富邦臺灣中小</a> ｜
                <a href="https://www.etfinfo.tw/etf/00981A" target="_blank">00981A 主動統一台股增長</a>
            </li>
            <li><strong>集保股權分散表（最新週大戶／散戶比例）</strong>：<a href="https://www.tdcc.com.tw/portal/zh/smWeb/qryStock" target="_blank">臺灣集中保管結算所 (TDCC) 集保戶股權分散表</a> 暨 <a href="https://smart.tdcc.com.tw/opendata/getOD.ashx?id=1-5" target="_blank">TDCC 開放資料 CSV</a></li>
            <li><strong>近 26 週 15 級距 ＆ 52 週全景集保趨勢（生命週期雷達與策略回測用）</strong>：<a href="https://norway.twsthr.info/StockHolders.aspx" target="_blank">台灣股市資訊網（神秘金字塔）集保股權分散歷程</a>（52 週全景嚴格採用 <code>&gt;400張% × 總股東人數 × 週收盤價</code> 真實歷史，零估算斷層）</li>
            <li><strong>當日沖銷交易統計（真實當沖比）</strong>：<a href="https://www.twse.com.tw/zh/trading/day-trade/twtb4u.html" target="_blank">臺灣證券交易所 TWTB4U</a> 暨 <a href="https://finmindtrade.com/" target="_blank">FinMind 台股開放資料 (TaiwanStockDayTrading)</a></li>
            <li><strong>日線歷史股價與成交量</strong>：<a href="https://finance.yahoo.com/" target="_blank">Yahoo Finance</a></li>
        </ul>
    </div>
</div>
<script>
let scCapMax = 99999;
let scTdccOnly = false;
function applyScFilters() {{
    const rows = document.querySelectorAll('tr.sc-filter-row');
    let shown = 0;
    rows.forEach(function(tr) {{
        const cap = parseFloat(tr.dataset.cap || '0');
        const tdcc = tr.dataset.tdcc || 'unknown';
        const capOk = (scCapMax >= 99999) || (cap > 0 && cap <= scCapMax);
        const tdccOk = (!scTdccOnly) || (tdcc === 'solid' || tdcc === 'turning');
        const ok = capOk && tdccOk;
        tr.style.display = ok ? '' : 'none';
        if (ok) shown++;
    }});
    const el = document.getElementById('scFilterCount');
    if (el) el.textContent = '符合條件：' + shown + ' / ' + rows.length + ' 筆';
}}
function setScCap(btn) {{
    document.querySelectorAll('#scFilterBar .fbtn[data-capmax]').forEach(function(b) {{ b.classList.remove('active'); }});
    btn.classList.add('active');
    scCapMax = parseFloat(btn.dataset.capmax || '99999');
    applyScFilters();
}}
function toggleScTdcc(btn) {{
    scTdccOnly = !scTdccOnly;
    btn.classList.toggle('active', scTdccOnly);
    applyScFilters();
}}
applyScFilters();
</script>
</body>
</html>"""

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html, encoding="utf-8")
    return out_path


def main():
    parser = argparse.ArgumentParser(description="台股潛力股籌碼掃描週報生成器")
    parser.add_argument("--refresh-etf", action="store_true", help="強制重新抓取本月 ETF 成分股清單")
    args = parser.parse_args()

    db = ChipDatabase("data/chips.db")
    universe_info = load_etf_universe(db, force_refresh=args.refresh_etf)
    mega_cap_stocks = load_mega_cap_stocks(db, top_n=20, force_refresh=args.refresh_etf)
    stock_ids = sorted(universe_info["stocks"].keys())
    lifecycle_universe = {**universe_info["stocks"], **mega_cap_stocks}
    all_sync_ids = sorted(lifecycle_universe.keys())

    tdcc_week = sync_tdcc_history(db, all_sync_ids, min_weeks=40)
    ohlcv_map = fetch_batch_ohlcv(list(dict.fromkeys(all_sync_ids + ["0050"])))
    rev_map = fetch_batch_monthly_revenue()
    cap_map = fetch_paid_in_capital_map()
    ref_trade_date = fetch_latest_trade_date()

    market_regime = None
    try:
        from run_elite_broker_radar import fetch_market_regime_0050
        mr_twse = fetch_market_regime_0050(ref_trade_date)
        if isinstance(mr_twse, dict) and mr_twse.get("available"):
            market_regime = {
                "is_bull": bool(mr_twse["is_bull"]),
                "close": float(mr_twse["close"]),
                "ma20": float(mr_twse["ma20"]),
                "bias20": float(mr_twse.get("bias20") or 0.0),
                "date": str(mr_twse.get("date") or ""),
                "source": "twse_official",
            }
    except Exception as exc:
        logger.warning(f"TWSE 0050 官方濾網取得失敗，改用 yfinance 備援: {exc}")
    if market_regime is None:
        market_regime = evaluate_market_regime(ohlcv_map.get("0050"))
    logger.info(f"📈 [Market Regime] 0050={market_regime['close']} / 20MA={market_regime['ma20']} ({'站上月線' if market_regime['is_bull'] else '跌破月線警示'})")

    strict_list, watch_list = screen_potential_stocks(
        db, universe_info["stocks"], ohlcv_map, ref_trade_date=ref_trade_date, rev_map=rev_map, cap_map=cap_map
    )
    enrich_top_candidates_with_brokers(db, strict_list, top_n=max(20, len(strict_list)))
    enrich_top_candidates_with_brokers(db, watch_list, top_n=10)
    clean_strict_picks = [
        it for it in strict_list
        if not it.get("etf_distorted") and not it.get("spo_sell_pressure_guard")
    ]
    steady_low_price_list = select_steady_low_price_picks(clean_strict_picks, watch_list, top_n=8)
    overheated_list = screen_overheated_pullback_watch(
        db, universe_info["stocks"], ohlcv_map, cap_map=cap_map, rev_map=rev_map, top_n=10
    )
    floor_alerts = screen_floor_rebound_alerts(
        db, universe_info["stocks"], ohlcv_map, ref_trade_date=ref_trade_date
    )
    lifecycle_scan = screen_52w_tdcc_lifecycle(
        db, lifecycle_universe, ohlcv_map, cap_map=cap_map, rev_map=rev_map, top_n=15
    )
    logger.info(
        f"🔭 [52W Lifecycle] 已掃描 {lifecycle_scan['scanned_count']}/{lifecycle_scan['total_universe']} 檔（含前20大權值）"
        f" | 🐟潛伏吸籌={lifecycle_scan['accumulation_total']} 檔 | 🚨高檔背離={lifecycle_scan['divergence_total']} 檔"
        f" | ⚡低檔4W轉折={lifecycle_scan.get('v3_turn_total', 0)} 檔"
    )
    wave_movers = select_big_wave_movers(lifecycle_universe, ohlcv_map, top_k=3)
    wave_forensics = analyze_wave_movers(db, wave_movers, ref_date=tdcc_week or ref_trade_date or "")
    hot_industries = summarize_hot_industries(strict_list + watch_list[:20], top_k=4)
    history_health = update_and_check_screener_history(
        db, ohlcv_map, tdcc_week or "最新", clean_strict_picks if market_regime["is_bull"] else []
    )
    backtest = run_strategy_backtest(db, universe_info["stocks"], ohlcv_map, market_filter=True)

    date_tag = (tdcc_week or datetime.now().strftime("%Y-%m-%d")).replace("-", "")
    out_path = Path(f"reports/screener/weekly_screener_{date_tag}.html")
    wf_json = save_wave_forensics_report(wave_forensics, date_tag)
    logger.info(
        f"📚 [Wave Forensics] 已產出大波段主力覆盤 -> {wf_json} "
        f"(大漲 {len(wave_forensics['rallies'])} 檔, 大跌 {len(wave_forensics['selloffs'])} 檔, "
        f"待審核分點提案 {len(wave_forensics['broker_proposals'])} 筆)"
    )

    # 為所有入圍、觀察、過熱等拉回、地板反彈警示、歷史健檢與近期回測樣本產出富邦 App 同款大戶籌碼互動詳情頁 (消除 404)
    detail_stocks = {}
    for it in (
        strict_list
        + watch_list[:15]
        + steady_low_price_list[:8]
        + overheated_list[:10]
        + floor_alerts[:10]
        + lifecycle_scan.get("accumulation_list", [])
        + lifecycle_scan.get("divergence_list", [])
        + lifecycle_scan.get("v3_turn_list", [])
        + wave_forensics.get("rallies", [])
        + wave_forensics.get("selloffs", [])
    ):
        detail_stocks[it["stock_id"]] = {"name": it["stock_name"], "etfs": it.get("etfs", [])}
    for h in (history_health or []):
        hs = str(h.get("stock_id") or "").strip()
        if hs and hs not in detail_stocks:
            meta = universe_info["stocks"].get(hs, {})
            detail_stocks[hs] = {"name": h.get("stock_name", hs), "etfs": meta.get("etfs", [])}
    for t in backtest.get("recent_trades", [])[:15]:
        if t["stock_id"] not in detail_stocks:
            meta = universe_info["stocks"].get(t["stock_id"], {})
            detail_stocks[t["stock_id"]] = {"name": t["stock_name"], "etfs": meta.get("etfs", [])}

    ensure_15tier_detail(db, list(detail_stocks.keys()))
    for sid, dmeta in detail_stocks.items():
        hist_full = db.get_tdcc_weekly_history(sid, limit=30)
        hist_52w = db.get_tdcc_weekly_history(sid, limit=56, include_52w_only=True)
        generate_fubon_style_detail_page(
            stock_id=sid,
            stock_name=dmeta["name"],
            etfs=dmeta["etfs"],
            hist=hist_full,
            df_price=ohlcv_map.get(sid),
            out_dir=out_path.parent,
            back_report_name=out_path.name,
            hist_52w=hist_52w,
        )
    logger.info(f"📱 [Detail Pages] 已產出 {len(detail_stocks)} 檔富邦風格大戶籌碼互動詳情頁")

    generate_screener_html(
        universe_info,
        tdcc_week or "最新",
        strict_list,
        watch_list,
        backtest,
        out_path,
        market_regime=market_regime,
        floor_alerts=floor_alerts,
        history_health=history_health,
        hot_industries=hot_industries,
        overheated_list=overheated_list,
        wave_forensics=wave_forensics,
        steady_list=steady_low_price_list,
        lifecycle_scan=lifecycle_scan,
    )
    picks_json = save_latest_screener_picks(
        tdcc_week or "最新",
        clean_strict_picks,
        max_daily_picks=10,
        market_is_bull=bool(market_regime["is_bull"]),
        steady_list=steady_low_price_list,
    )
    etf_blocked_cnt = sum(1 for it in strict_list if it.get("etf_distorted"))
    spo_blocked_cnt = sum(1 for it in strict_list if it.get("spo_sell_pressure_guard"))
    logger.info(
        f"📝 已更新潛力股推薦清單 -> {picks_json} ({len(clean_strict_picks)} 檔, 攔截ETF失真={etf_blocked_cnt}檔, 攔截現增賣壓={spo_blocked_cnt}檔, 大盤={'多頭' if market_regime['is_bull'] else '🔴月線下觀察'}) "
        f"| 🔥 過熱等拉回: {len(overheated_list)} 檔 | 🚨 地板抄底警報: {len(floor_alerts)} 檔"
    )
    for i, it in enumerate(overheated_list[:6], 1):
        m_sig = it.get("margin_summary") or {}
        m_txt = f" | {m_sig.get('compact_text', '')}" if m_sig.get("available") else ""
        logger.info(f"  [過熱等拉回 #{i}] {it['stock_id']} {it['stock_name']} ({it['price']}元 | 20MA {it['bias20']:+.1f}% | 拉回 {it['pullback_low']}~{it['pullback_high']}){m_txt}")

    logger.info(f"🎉 潛力股掃描週報產出完成 -> {out_path}")
    logger.info(f"📊 嚴選入圍: {len(strict_list)} 檔 | 觀察名單: {len(watch_list)} 檔 | 回測樣本: {backtest['total_signals']} 次 (3W勝率 {backtest.get('win_rate_3w', 0.0)}%, 均報酬 {backtest.get('avg_ret_3w', 0.0):+.2f}%, PF {backtest.get('pf_3w', 0.0):.2f} | 4W勝率 {backtest['win_rate_4w']}%, 均報酬 {backtest['avg_ret_4w']:+.2f}%)")
    for i, it in enumerate(strict_list[:8], 1):
        etf_names = ",".join(e["code"] for e in it["etfs"])
        logger.info(f"  #{i} {it['stock_id']} {it['stock_name']} ({it['price']}元 | {it['stage_label']}) | 大戶4W:{it['o200_4w']:+.2f}% 散戶4W:{it['u10_4w']:+.2f}% | ETF:[{etf_names}] | 評分:{it['score']}")


if __name__ == "__main__":
    main()
