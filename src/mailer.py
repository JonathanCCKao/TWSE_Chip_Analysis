"""
Automated Email Dispatcher for TWSE Chip Reports
===============================================
Sends rich HTML summary emails with full interactive HTML report attachments
using Gmail SMTP (App Password) for daily盘後 and weekly集保 reports.
"""

import json
import os
import re
import sys
import smtplib
import logging
import argparse
from pathlib import Path
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.application import MIMEApplication
from typing import List, Dict, Any, Optional, Tuple
from bs4 import BeautifulSoup

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from src.screener import DEFAULT_SCREENER_PICKS_PATH, load_latest_screener_picks
from src.stock_resolver import StockResolver, load_watchlist

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s'
)
logger = logging.getLogger("ChipMailer")


class ChipReportMailer:
    """Handles parsing report summaries, building responsive HTML emails, and sending via Gmail SMTP."""

    SMTP_SERVER = "smtp.gmail.com"
    SMTP_PORT = 465

    def __init__(
        self,
        sender_email: Optional[str] = None,
        app_password: Optional[str] = None,
        recipient_email: Optional[str] = None
    ):
        from src.picks_io import resolve_key_dir, resolve_local_gmail_user

        self.sender_email = sender_email or resolve_local_gmail_user()
        self.app_password = app_password or os.environ.get("GMAIL_APP_PASSWORD")

        if not self.app_password:
            local_pass_cand = resolve_key_dir() / "gmail_app_password.txt"
            if local_pass_cand.exists():
                self.app_password = local_pass_cand.read_text(encoding='utf-8').strip()

        self.recipient_email = recipient_email or os.environ.get("GMAIL_RECIPIENT") or self.sender_email

    def _extract_report_summary(self, html_path: Path) -> Dict[str, Any]:
        """Extracts high-level summary cards from the generated HTML report."""
        summary = {
            "file_name": html_path.name,
            "stock_code": html_path.parent.parent.name,
            "title": html_path.name,
            "date": "",
            "mode": "daily",
            "close_price": "",
            "over_200_pct": "",
            "under_10_pct": "",
            "over_200_cnt": "",
            "under_10_cnt": "",
            "inst_net": "",
            "headline": ""
        }

        try:
            content = html_path.read_text(encoding='utf-8', errors='ignore')
            soup = BeautifulSoup(content, 'html.parser')

            # Title
            h1 = soup.find('h1')
            if h1:
                summary["title"] = h1.get_text(strip=True)

            # Mode
            if "weekly" in html_path.name.lower():
                summary["mode"] = "weekly"

            # Date
            badge = soup.find('span', class_='report-timestamp')
            if badge:
                summary["date"] = badge.get_text(strip=True).replace("🕒 產出時間：", "")

            # Look for dispersion stats
            for stat in soup.find_all('div', class_='stat-card'):
                text = stat.get_text(separator=' ', strip=True)
                if ">200" in text or "主力大戶" in text:
                    summary["over_200_pct"] = text
                elif "<10" in text or "散戶" in text:
                    summary["under_10_pct"] = text

            # Look for AI content teaser
            analysis = soup.find('div', class_='analysis-content')
            if analysis:
                paragraphs = analysis.find_all('p')
                for p in paragraphs:
                    p_text = p.get_text(strip=True)
                    if len(p_text) > 30 and not summary["headline"]:
                        summary["headline"] = p_text[:140] + "..."
                        break
        except Exception as e:
            logger.warning(f"解析報告 {html_path.name} 摘要失敗: {e}")

        return summary

    def _render_stock_cards(
        self,
        files: List[Path],
        pages_base: str,
        badges_map: Optional[Dict[str, List[str]]] = None,
    ) -> str:
        """Render responsive summary cards for a list of stock report HTML files."""
        cards_html = ""
        bm = badges_map or {}
        for p in files:
            item = self._extract_report_summary(p)
            stock_code = item["stock_code"]
            ym_dir = p.parent.name
            online_url = f"{pages_base}/reports/{stock_code}/{ym_dir}/{p.name}"
            card_title = item["title"] or f"{stock_code} 籌碼戰情報告"
            teaser = item["headline"] or "已完成各週期主力鎖碼、大戶散戶人數、八大官股與代操席位數據整合分析。"
            extra_badges = ""
            for b in bm.get(stock_code, []):
                if isinstance(b, dict):
                    b_txt = str(b.get("text") or "").strip()
                    b_tone = str(b.get("tone") or "warn")
                    if not b_txt:
                        continue
                    if b_tone == "danger":
                        st = "background:#fef2f2; color:#b91c1c; border:1px solid #fca5a5;"
                    elif b_tone == "info":
                        st = "background:#eff6ff; color:#1d4ed8; border:1px solid #bfdbfe;"
                    else:
                        st = "background:#fff7ed; color:#c2410c; border:1px solid #fdba74;"
                    extra_badges += f'<span style="font-size:11px; {st} padding:2px 7px; border-radius:10px; font-weight:700; margin-left:6px;">{b_txt}</span>'
                else:
                    extra_badges += f'<span style="font-size:11px; background:#fef3c7; color:#92400e; border:1px solid #fcd34d; padding:2px 7px; border-radius:10px; font-weight:700; margin-left:6px;">{b}</span>'

            cards_html += f"""
            <div style="background:#ffffff; border:1px solid #e2e8f0; border-radius:10px; padding:18px; margin-bottom:16px; box-shadow:0 1px 4px rgba(0,0,0,0.04);">
                <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:6px; border-bottom:1px solid #f1f5f9; padding-bottom:10px; margin-bottom:12px;">
                    <span style="font-size:16px; font-weight:bold; color:#0f172a;">{card_title}{extra_badges}</span>
                    <span style="font-size:12px; background:#eff6ff; color:#2563eb; padding:3px 10px; border-radius:12px; font-weight:600;">代號 {stock_code}</span>
                </div>
                <div style="font-size:14px; color:#334155; line-height:1.6; margin-bottom:14px;">
                    {teaser}
                </div>
                <div style="margin-bottom:12px;">
                    <a href="{online_url}" target="_blank" style="display:inline-block; background:#2563eb; color:#ffffff; text-decoration:none; font-size:14px; font-weight:700; padding:10px 18px; border-radius:8px; box-shadow:0 2px 4px rgba(37,99,235,0.2);">
                        📱 一鍵線上看完整戰報（含互動 K 線圖）
                    </a>
                </div>
                <div style="font-size:12px; color:#64748b; background:#f8fafc; padding:8px 12px; border-radius:6px;">
                    📎 亦附上離線備份檔：<b>{p.name}</b>（手機閱讀建議直接點擊上方藍色按鈕，電腦亦可直接下載附件開啟）
                </div>
            </div>
            """
        return cards_html

    def build_4tier_email_content(
        self,
        target_date_str: str,
        tier_files: Dict[int, List[Path]],
        meta: Dict[str, Any],
        badges_map: Optional[Dict[str, List[str]]] = None,
    ) -> Tuple[str, str]:
        """Construct 4-tier daily email matching the unified dynamic watchlist (1>2>3>4)."""
        from src.dynamic_watchlist import TIER_META

        date_formatted = f"{target_date_str[:4]}-{target_date_str[4:6]}-{target_date_str[6:]}" if len(target_date_str) == 8 else target_date_str
        pages_base = os.environ.get("GITHUB_PAGES_URL", "https://jonathancckao.github.io/TWSE_Chip_Analysis").rstrip("/")

        all_codes: List[str] = []
        for t_num in (1, 2, 3, 4):
            for p in tier_files.get(t_num, []):
                c = p.parent.parent.name
                if c not in all_codes:
                    all_codes.append(c)
        subject = f"【主力分點當日戰術快報】 {date_formatted} ｜ 4 區段精選 {len(all_codes)} 檔：{'、'.join(all_codes)}"

        sections_html = ""
        screener_is_bull = bool(meta.get("screener_is_bull", True))
        for t_num in (1, 2, 3, 4):
            files = tier_files.get(t_num, [])
            if not files:
                continue
            tm = TIER_META[t_num]
            sub_note = f"{tm['subtitle']}（{len(files)} 檔）"
            if t_num == 3 and meta.get("elite_date"):
                sub_note += f"｜基準日 {meta['elite_date']}"
            if t_num == 4:
                if meta.get("screener_week"):
                    sub_note += f"｜基準週 {meta['screener_week']}"
                if not screener_is_bull:
                    sub_note += "｜<span style='color:#b91c1c;font-weight:800;'>🔴月線下觀察</span>"
            top_border = "margin-top:24px; padding-top:16px; border-top:2px dashed #cbd5e1;" if sections_html else ""
            cards = self._render_stock_cards(files, pages_base, badges_map=badges_map)
            sections_html += f"""
            <div style="{top_border} margin-bottom:12px;">
                <div style="font-size:16px; font-weight:800; color:#1e3a8a;">
                    {tm['icon']} 區段 {t_num}：{tm['title']}
                </div>
                <div style="font-size:12.5px; color:#64748b; margin-top:3px;">{sub_note}</div>
            </div>
            {cards}
            """

        html_body = f"""
        <!DOCTYPE html>
        <html>
        <head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"></head>
        <body style="font-family:-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color:#f1f5f9; margin:0; padding:24px 16px; color:#0f172a;">
            <div style="max-width:680px; margin:0 auto; background:#ffffff; border-radius:14px; overflow:hidden; border:1px solid #cbd5e1; box-shadow:0 4px 16px rgba(15,23,42,0.08);">
                <div style="background:linear-gradient(135deg, #1e293b 0%, #0f172a 100%); padding:28px 24px; color:#ffffff;">
                    <div style="font-size:13px; text-transform:uppercase; letter-spacing:1px; color:#94a3b8; font-weight:700; margin-bottom:6px;">TWSE Chip Strategy Intelligence</div>
                    <div style="font-size:22px; font-weight:800; line-height:1.3;">【主力分點當日戰術快報】4 區段自動化清單</div>
                    <div style="font-size:14px; color:#cbd5e1; margin-top:8px;">📅 資料基準日：{date_formatted} ｜ 共 {len(all_codes)} 檔（庫存 → 重點關注 → 神算2檔 → 週報2檔）</div>
                </div>
                <div style="padding:24px 20px; background:#f8fafc;">
                    {sections_html}
                    <div style="background:#f0fdf4; border:1px solid #bbf7d0; border-radius:8px; padding:14px 16px; font-size:13px; color:#166534; line-height:1.5; margin-top:20px;">
                        💡 <b>溫馨提醒</b>：本郵件與盤中 LINE 通知共用同一套 4 區段清單（不含任何私人張數／成本於網頁與信件）。隨信附上所有個股的 <b>.html 互動戰情報告</b>。
                    </div>
                </div>
                <div style="background:#ffffff; border-top:1px solid #e2e8f0; padding:16px 20px; text-align:center; font-size:12px; color:#94a3b8;">
                    此郵件由 GitHub Actions 雲端台股籌碼分析系統自動產出並寄送 ｜ 專案架構：TWSE Chip Agent
                </div>
            </div>
        </body>
        </html>
        """
        return subject, html_body

    def build_email_content(
        self,
        target_date_str: str,
        report_files: List[Path],
        mode: str = "daily",
        screener_report_files: Optional[List[Path]] = None,
        screener_week_date: str = "",
    ) -> tuple:
        """Constructs subject and HTML body for stock daily/weekly email."""
        is_weekly = (mode == "weekly")
        mode_label = "【集保大戶籌碼戰略週報】" if is_weekly else "【主力分點當日戰術快報】"
        date_formatted = f"{target_date_str[:4]}-{target_date_str[4:6]}-{target_date_str[6:]}" if len(target_date_str) == 8 else target_date_str

        stock_codes = sorted(list(set([p.parent.parent.name for p in report_files])))
        stock_list_str = "、".join(stock_codes)

        extra_files = screener_report_files or []
        extra_codes = sorted(list(set([p.parent.parent.name for p in extra_files])))
        if extra_codes and not is_weekly:
            subject = f"{mode_label} {date_formatted} ｜ 自選股：{stock_list_str} ＋ 潛力股：{'、'.join(extra_codes)}"
        else:
            subject = f"{mode_label} {date_formatted} ｜ 自選股追蹤：{stock_list_str}"

        pages_base = os.environ.get("GITHUB_PAGES_URL", "https://jonathancckao.github.io/TWSE_Chip_Analysis").rstrip("/")
        stock_cards_html = self._render_stock_cards(report_files, pages_base)

        part2_html = ""
        if extra_files and not is_weekly:
            week_note = f"（掃描基準：{screener_week_date}）" if screener_week_date else ""
            part2_cards = self._render_stock_cards(extra_files, pages_base)
            part2_html = f"""
            <div style="margin-top:26px; margin-bottom:14px; padding-top:18px; border-top:2px dashed #cbd5e1;">
                <div style="font-size:16px; font-weight:800; color:#1e3a8a;">
                    🔍 第二部分：本週潛力股掃描精選追蹤{week_note}
                </div>
                <div style="font-size:12.5px; color:#64748b; margin-top:4px;">
                    自動連動本週潛力股掃描週報推薦標的（已排除與自選股重複者）。
                </div>
            </div>
            {part2_cards}
            """

        total_count = len(stock_codes) + len(extra_codes)
        section_heading = "📊 第一部分：自選股追蹤戰況瀏覽：" if (extra_files and not is_weekly) else "📊 今日重點戰況快速瀏覽："

        html_body = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="utf-8">
            <meta name="viewport" content="width=device-width, initial-scale=1.0">
        </head>
        <body style="font-family:-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color:#f1f5f9; margin:0; padding:24px 16px; color:#0f172a;">
            <div style="max-width:680px; margin:0 auto; background:#ffffff; border-radius:14px; overflow:hidden; border:1px solid #cbd5e1; box-shadow:0 4px 16px rgba(15,23,42,0.08);">
                <!-- Header Banner -->
                <div style="background:linear-gradient(135deg, #1e293b 0%, #0f172a 100%); padding:28px 24px; color:#ffffff;">
                    <div style="font-size:13px; text-transform:uppercase; letter-spacing:1px; color:#94a3b8; font-weight:700; margin-bottom:6px;">
                        TWSE Chip Strategy Intelligence
                    </div>
                    <div style="font-size:22px; font-weight:800; line-height:1.3;">
                        {mode_label}
                    </div>
                    <div style="font-size:14px; color:#cbd5e1; margin-top:8px;">
                        📅 資料基準日：{date_formatted} ｜ 追蹤個股數：{total_count} 檔
                    </div>
                </div>

                <!-- Main Content -->
                <div style="padding:24px 20px; background:#f8fafc;">
                    <div style="font-size:15px; font-weight:600; color:#334155; margin-bottom:16px;">
                        {section_heading}
                    </div>

                    {stock_cards_html}
                    {part2_html}

                    <!-- Footer Tip -->
                    <div style="background:#f0fdf4; border:1px solid #bbf7d0; border-radius:8px; padding:14px 16px; font-size:13px; color:#166534; line-height:1.5; margin-top:20px;">
                        💡 <b>溫馨提醒</b>：本郵件已隨信附上所有個股的 <b>.html 互動戰情報告</b>。在電腦上直接雙擊打開，即可全螢幕查閱 <b>ECharts 4 軸多尺度大戶人數趨勢圖、分點波段高手勝率評級與實戰操盤劇本</b>。
                    </div>
                </div>

                <!-- Footer -->
                <div style="background:#ffffff; border-top:1px solid #e2e8f0; padding:16px 20px; text-align:center; font-size:12px; color:#94a3b8;">
                    此郵件由 GitHub Actions 雲端台股籌碼分析系統自動產出並寄送 ｜ 專案架構：TWSE Chip Agent
                </div>
            </div>
        </body>
        </html>
        """

        return subject, html_body

    def _build_calibration_card_html(
        self,
        target_date_str: str,
        pages_base: str,
        reports_dir: Path,
    ) -> Tuple[str, Optional[Path]]:
        """Render monthly calibration notice card + optional HTML attachment ONLY on its generated date."""
        try:
            cal_json_path = reports_dir / "elite_radar" / "calibration" / "latest_calibration.json"
            if not cal_json_path.exists():
                return "", None
            cal = json.loads(cal_json_path.read_text(encoding="utf-8"))
            gen_ymd = str(cal.get("generated_date") or "").replace("-", "")
            if not (gen_ymd and target_date_str and gen_ymd == target_date_str):
                return "", None
            cnt = cal.get("counts") or {}
            cal_href = str(cal.get("report_href") or "").lstrip("/")
            cal_url = f"{pages_base}/{cal_href}" if cal_href else pages_base
            top_cands = "、".join(
                c.get("broker_name", "") for c in (cal.get("top_candidates") or [])[:3] if c.get("broker_name")
            )
            cal_month = str(cal.get("month") or "")
            cal_ml = f"{cal_month[:4]}-{cal_month[4:6]}" if len(cal_month) == 6 else cal_month
            cal_file: Optional[Path] = None
            if cal_href:
                cand_file = reports_dir / "elite_radar" / "calibration" / Path(cal_href).name
                if cand_file.exists():
                    cal_file = cand_file
            card_html = f"""
            <div style="background:#eff6ff; border:1px solid #bfdbfe; border-left:4px solid #1d4ed8; border-radius:10px; padding:14px 16px; margin-top:16px;">
                <div style="font-size:14px; font-weight:800; color:#1e3a8a; margin-bottom:6px;">
                    🧭 本月神算名單校準報表已出爐（{cal_ml}）
                </div>
                <div style="font-size:12.5px; color:#334155; line-height:1.55; margin-bottom:10px;">
                    正式名單判定：維持 <b>{cnt.get('KEEP', 0)}</b> ｜ 低頻休息 <b>{cnt.get('QUIET', 0)}</b> ｜ 黃牌 <b>{cnt.get('YELLOW_CARD', 0)}</b> ｜ 建議除名 <b>{cnt.get('DEMOTE', 0)}</b><br/>
                    🌱 候補新秀 Top 3：{top_cands or '無'}
                </div>
                <a href="{cal_url}" target="_blank" style="display:inline-block; background:#1e3a8a; color:#ffffff; text-decoration:none; font-size:12.5px; font-weight:700; padding:7px 14px; border-radius:7px;">
                    🔍 開啟月度校準報表
                </a>
            </div>"""
            return card_html, cal_file
        except Exception as exc:
            logger.warning(f"嵌入神算月度校準摘要略過: {exc}")
            return "", None

    def build_elite_radar_email_content(
        self,
        target_date_str: str,
        er: Dict[str, Any],
        elite_file: Optional[Path],
        reports_dir: Path = Path("reports"),
    ) -> Tuple[str, str, List[Path]]:
        """Construct dedicated UX-first subject, HTML body, and attachments for Strategy 3 elite broker daily email."""
        date_formatted = f"{target_date_str[:4]}-{target_date_str[4:6]}-{target_date_str[6:]}" if len(target_date_str) == 8 else target_date_str
        pages_base = os.environ.get("GITHUB_PAGES_URL", "https://jonathancckao.github.io/TWSE_Chip_Analysis").rstrip("/")

        er_date = str(er.get("trade_date") or date_formatted)
        er_ymd = er_date.replace("-", "")
        is_er_stale = bool(er_ymd and target_date_str and er_ymd != target_date_str)
        stale_prefix = f"⚠️[非當日:{er_date}] " if is_er_stale else ""
        stale_banner = (
            f"<div style='background:#fef3c7; border:1px solid #fcd34d; color:#92400e; padding:10px 14px; border-radius:8px; font-size:12.5px; font-weight:700; margin-bottom:14px;'>"
            f"⚠️ 注意：此為 {er_date} 快照資料，{date_formatted} 當日尚未產出最新神算三報表。</div>"
            if is_er_stale else ""
        )

        mr = er.get("market_regime_0050") or {}
        if mr.get("available"):
            if mr.get("is_bull"):
                regime_lbl = "0050站月線"
                regime_html = f"<div style='background:#f0fdf4; border:1px solid #86efac; color:#166534; padding:10px 14px; border-radius:8px; font-size:13px; font-weight:700; margin-bottom:16px;'>🟢 大盤濾網：0050 收 {mr.get('close')} vs 20MA {mr.get('ma20')}（{float(mr.get('bias20') or 0):+.2f}%）— 站上月線偏多</div>"
            else:
                regime_lbl = "0050跌破月線警戒"
                regime_html = f"<div style='background:#fef2f2; border:1px solid #fca5a5; color:#991b1b; padding:10px 14px; border-radius:8px; font-size:13px; font-weight:700; margin-bottom:16px;'>🔴 大盤濾網警戒：0050 收 {mr.get('close')} 低於 20MA {mr.get('ma20')}（{float(mr.get('bias20') or 0):+.2f}%）— 建議控管部位、勿追高</div>"
        else:
            regime_lbl = "0050濾網缺漏"
            regime_html = "<div style='background:#fffbeb; border:1px solid #fcd34d; color:#92400e; padding:10px 14px; border-radius:8px; font-size:13px; font-weight:700; margin-bottom:16px;'>⚠️ 大盤 0050 濾網資料暫缺，請人工確認位階。</div>"

        champ = er.get("champion_3c") or []
        buy_src = champ if champ else (er.get("top_smallcap_buys") or [])
        buy_heading = "👑 3C 黃金首選 Top 5（神算 × 鐵板保護）" if champ else "🔥 小股本(≤35億)近 10 日重押 Top 5"
        subject = f"{stale_prefix}【策略三・神算分點日報】 {er_date} ｜ 3C首選 {len(champ)} 檔（{regime_lbl}）"

        def _fmt_amt(val: Any) -> str:
            v = float(val or 0.0)
            return f"{v / 10000:+.2f}億" if abs(v) >= 10000 else f"{v:+.0f}萬"

        def _render_items(items: List[Dict[str, Any]], is_sell: bool = False) -> str:
            if not items:
                return "<div style='font-size:12.5px; color:#64748b; padding:6px 0;'>無符合訊號標的</div>"
            rows_html = ""
            amt_color = "#059669" if is_sell else "#d93025"
            for x in items:
                bnames = "、".join(b.get("name", "") for b in (x.get("brokers") or [])[:2] if b.get("name"))
                cap_s = f"{float(x.get('cap_yi') or 0):.1f}億" if x.get("cap_yi") else ""
                tdcc_s = str(x.get("tdcc_label") or "")
                cb_s = str(x.get("cb_label") or "")
                ev_badges = [
                    str(b.get("text") or "").strip()
                    for b in (x.get("chip_event_badges") or [])
                    if isinstance(b, dict) and b.get("kind") in ("etf_dist", "etf_change", "spo", "etf_window") and str(b.get("text") or "").strip()
                ]
                meta_parts = [p for p in ([cap_s, tdcc_s] + ([cb_s] if (cb_s and (cb_s != "無CB" or not ev_badges)) else []) + ev_badges) if p]
                cost_val = x.get("avg_cost")
                cost_s = f"均 {cost_val}" if cost_val else ""
                act_s = str(x.get("action_label") or "")
                wl_tag = " <span style='background:#dbeafe;color:#1d4ed8;font-size:10.5px;padding:1px 5px;border-radius:4px;font-weight:700;'>自選</span>" if x.get("in_watchlist") else ""
                sid_e = str(x.get("sid") or "")
                name_e = str(x.get("name") or "")
                stk_html = (
                    f"<a href='https://histock.tw/stock/{sid_e}' target='_blank' rel='noopener noreferrer' "
                    f"style='color:#0f172a;text-decoration:none;border-bottom:1px dashed #94a3b8;'>{sid_e} {name_e} ↗</a>"
                    if sid_e else name_e
                )
                rows_html += f"""
                <div style="background:#ffffff; border:1px solid #e2e8f0; border-radius:8px; padding:10px 12px; margin-bottom:8px;">
                    <div style="display:flex; justify-content:space-between; align-items:center; gap:8px;">
                        <div style="font-size:14px; font-weight:800; color:#0f172a;">{stk_html}{wl_tag}</div>
                        <div style="font-size:13px; font-weight:800; color:{amt_color}; white-space:nowrap;">{_fmt_amt(x.get('net_wan'))}（純度{float(x.get('purity') or 0):.0f}%）</div>
                    </div>
                    <div style="font-size:12px; color:#475569; margin-top:4px; line-height:1.45;">
                        {' ｜ '.join(meta_parts)}{(' ｜ ' + cost_s) if cost_s else ''}<br/>
                        {('<b>' + act_s + '</b>｜') if act_s else ''}分點：{bnames or '—'}
                    </div>
                </div>"""
            return rows_html

        champ_html = _render_items(buy_src[:5], is_sell=False)
        strike_html = _render_items((er.get("top_1d_buys") or [])[:3], is_sell=False)
        sells_html = _render_items((er.get("top_sells") or [])[:3], is_sell=True)

        er_href = str(er.get("report_href") or "").lstrip("/")
        if not er_href and elite_file is not None:
            er_href = f"reports/elite_radar/{elite_file.name}"
        er_url = f"{pages_base}/{er_href}" if er_href else pages_base

        cal_html, cal_file = self._build_calibration_card_html(target_date_str, pages_base, reports_dir)
        attach_list: List[Path] = []
        if elite_file is not None and elite_file.exists():
            attach_list.append(elite_file)
        if cal_file is not None and cal_file.exists():
            attach_list.append(cal_file)

        attach_note = (
            f"📎 亦附上離線備份檔：<b>{'、'.join(f.name for f in attach_list)}</b>"
            if attach_list else "💡 本日無離線 HTML 附件，請直接點擊上方按鈕開啟線上戰報。"
        )

        html_body = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="utf-8">
            <meta name="viewport" content="width=device-width, initial-scale=1.0">
        </head>
        <body style="font-family:-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color:#f1f5f9; margin:0; padding:24px 16px; color:#0f172a;">
            <div style="max-width:680px; margin:0 auto; background:#ffffff; border-radius:14px; overflow:hidden; border:1px solid #cbd5e1; box-shadow:0 4px 16px rgba(15,23,42,0.08);">
                <div style="background:linear-gradient(135deg, #162238 0%, #1e2f4d 100%); padding:26px 24px; color:#ffffff;">
                    <div style="font-size:12px; text-transform:uppercase; letter-spacing:1px; color:#fcd34d; font-weight:700; margin-bottom:6px;">
                        TWSE Strategy 3 — Elite Broker Reverse Radar
                    </div>
                    <div style="font-size:22px; font-weight:800; line-height:1.3;">
                        🕵️ 策略三・神算分點反向選股日報
                    </div>
                    <div style="font-size:13.5px; color:#cbd5e1; margin-top:8px;">
                        📅 基準日：{er_date} ｜ 追蹤神算分點：{er.get('broker_count', 9)} 家
                    </div>
                </div>

                <div style="padding:22px 20px; background:#f8fafc;">
                    {stale_banner}
                    {regime_html}

                    <div style="margin-bottom:14px;">
                        <a href="{er_url}" target="_blank" style="display:inline-block; background:#d93025; color:#ffffff; text-decoration:none; font-size:14px; font-weight:800; padding:11px 20px; border-radius:8px;">
                            📊 一鍵線上看完整策略三日報（含互動大戶圖）
                        </a>
                    </div>

                    <div style="font-size:15px; font-weight:800; color:#9a3412; margin:16px 0 8px;">{buy_heading}</div>
                    {champ_html}

                    <div style="font-size:14.5px; font-weight:800; color:#1e40af; margin:16px 0 8px;">⚡ 單日突襲買超 1D Top 3</div>
                    {strike_html}

                    <div style="font-size:14.5px; font-weight:800; color:#047857; margin:16px 0 8px;">🔴 認證神手賣超警戒 Top 3</div>
                    {sells_html}

                    {cal_html}

                    <div style="font-size:12px; color:#64748b; background:#ffffff; border:1px solid #e2e8f0; padding:10px 12px; border-radius:8px; margin-top:16px;">
                        {attach_note}
                    </div>
                </div>

                <div style="background:#ffffff; border-top:1px solid #e2e8f0; padding:14px 20px; text-align:center; font-size:12px; color:#94a3b8;">
                    此郵件獨立寄送，避免被自選股卡片截斷 ｜ TWSE Chip Agent
                </div>
            </div>
        </body>
        </html>
        """
        return subject, html_body, attach_list

    def send_elite_radar_email(
        self,
        target_date_str: str,
        dry_run: bool = False,
        reports_dir: Path = Path("reports"),
    ) -> bool:
        """Send the dedicated Strategy 3 elite broker daily radar email."""
        if not dry_run and not self.app_password:
            logger.error("❌ 未設定 Gmail 應用程式密碼 (GMAIL_APP_PASSWORD)，無法發信")
            return False

        elite_dir = reports_dir / "elite_radar"
        latest_json = elite_dir / "latest_elite_radar.json"
        if not latest_json.exists():
            logger.warning(f"⚠️ 查無 {latest_json}，無法寄送策略三神算分點日報")
            return False
        try:
            er = json.loads(latest_json.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.error(f"❌ 解析 {latest_json} 失敗: {exc}")
            return False

        er_ymd = str(er.get("trade_date") or "").replace("-", "")
        elite_file: Optional[Path] = None
        if er_ymd:
            cand = elite_dir / f"elite_broker_daily_{er_ymd}.html"
            if cand.exists():
                elite_file = cand
        if elite_file is None and er.get("report_href"):
            cand = elite_dir / Path(str(er["report_href"])).name
            if cand.exists():
                elite_file = cand

        logger.info(f"📬 準備寄送策略三神算分點日報 ({elite_file.name if elite_file else '無附件'}) 至: {self.recipient_email}...")
        subject, html_body, attach_list = self.build_elite_radar_email_content(
            target_date_str, er, elite_file, reports_dir=reports_dir
        )
        return self._deliver_email(subject, html_body, attach_list, dry_run=dry_run)

    def build_screener_email_content(
        self,
        target_date_str: str,
        screener_file: Path,
        calibration_html: str = "",
    ) -> tuple:
        """Constructs dedicated subject and HTML body for the weekly potential-stock screener email."""
        date_formatted = f"{target_date_str[:4]}-{target_date_str[4:6]}-{target_date_str[6:]}" if len(target_date_str) == 8 else target_date_str
        pages_base = os.environ.get("GITHUB_PAGES_URL", "https://jonathancckao.github.io/TWSE_Chip_Analysis").rstrip("/")
        screener_url = f"{pages_base}/reports/screener/{screener_file.name}"
        from src.etf_pool import DEFAULT_ETF_POOL
        etf_cnt = len(DEFAULT_ETF_POOL)
        etf_codes = "、".join(e["code"] for e in DEFAULT_ETF_POOL[:6]) + (" 等" if etf_cnt > 6 else "")
        subject = f"【潛力股籌碼掃描週報】 {date_formatted} ｜ {etf_cnt} 檔精選 ETF ＋ 歷史回測"

        html_body = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="utf-8">
            <meta name="viewport" content="width=device-width, initial-scale=1.0">
        </head>
        <body style="font-family:-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color:#f1f5f9; margin:0; padding:24px 16px; color:#0f172a;">
            <div style="max-width:680px; margin:0 auto; background:#ffffff; border-radius:14px; overflow:hidden; border:1px solid #cbd5e1; box-shadow:0 4px 16px rgba(15,23,42,0.08);">
                <div style="background:linear-gradient(135deg, #1e3a8a 0%, #0f172a 100%); padding:28px 24px; color:#ffffff;">
                    <div style="font-size:13px; text-transform:uppercase; letter-spacing:1px; color:#93c5fd; font-weight:700; margin-bottom:6px;">
                        TWSE Potential Stock Screener
                    </div>
                    <div style="font-size:22px; font-weight:800; line-height:1.3;">
                        【潛力股籌碼掃描週報】
                    </div>
                    <div style="font-size:14px; color:#cbd5e1; margin-top:8px;">
                        📅 資料基準日：{date_formatted} ｜ {etf_cnt} 檔精選主動＋動能 ETF 成分股籌碼掃描
                    </div>
                </div>

                <div style="padding:24px 20px; background:#f8fafc;">
                    <div style="background:linear-gradient(135deg, #eff6ff 0%, #ffffff 100%); border:2px solid #93c5fd; border-radius:10px; padding:18px; margin-bottom:16px;">
                        <div style="font-size:16px; font-weight:800; color:#1e3a8a; border-bottom:1px solid #dbeafe; padding-bottom:10px; margin-bottom:10px;">
                            🔍 本週潛力股籌碼掃描週報（雙軌高勝率篩選 ＋ 歷史回測）
                        </div>
                        <div style="font-size:13.5px; color:#334155; line-height:1.6; margin-bottom:14px;">
                            自動掃描 {etf_codes} 共 {etf_cnt} 檔 ETF 成分股，篩選「&gt;200張大戶連升 ＋ &lt;10張散戶連降 ＋ 低位階／初升段 ＋ 當沖過濾」潛力標的，內含富邦 App 同款 15 級距互動詳情頁。
                        </div>
                        <div style="margin-bottom:12px;">
                            <a href="{screener_url}" target="_blank" style="display:inline-block; background:#1e3a8a; color:#ffffff; text-decoration:none; font-size:14px; font-weight:700; padding:10px 18px; border-radius:8px;">
                                🚀 一鍵線上看潛力股掃描週報
                            </a>
                        </div>
                        <div style="font-size:12px; color:#64748b; background:#f8fafc; padding:8px 12px; border-radius:6px;">
                            📎 亦附上離線備份檔：<b>{screener_file.name}</b>
                        </div>
                    </div>
                    {calibration_html}
                </div>

                <div style="background:#ffffff; border-top:1px solid #e2e8f0; padding:16px 20px; text-align:center; font-size:12px; color:#94a3b8;">
                    此郵件由 GitHub Actions 雲端台股籌碼分析系統自動產出並寄送 ｜ 專案架構：TWSE Chip Agent
                </div>
            </div>
        </body>
        </html>
        """
        return subject, html_body

    def _deliver_email(
        self,
        subject: str,
        html_body: str,
        attach_list: List[Path],
        dry_run: bool = False,
    ) -> bool:
        """Assemble MIME message with attachments and send via SMTP_SSL (or log in dry-run)."""
        msg = MIMEMultipart("mixed")
        msg["From"] = f"台股籌碼戰情報告 <{self.sender_email}>"
        msg["To"] = self.recipient_email
        msg["Subject"] = subject

        msg_alternative = MIMEMultipart("alternative")
        msg_alternative.attach(MIMEText(html_body, "html", "utf-8"))
        msg.attach(msg_alternative)

        for f in attach_list:
            try:
                part = MIMEApplication(f.read_bytes(), Name=f.name)
                part['Content-Disposition'] = f'attachment; filename="{f.name}"'
                msg.attach(part)
                logger.info(f"📎 已夾帶附件: {f.name} ({f.stat().st_size:,} bytes)")
            except Exception as e:
                logger.error(f"夾帶附件 {f.name} 失敗: {e}")

        if dry_run:
            logger.info(f"🧪 [DRY-RUN] 主旨: {subject}")
            logger.info(f"🧪 [DRY-RUN] 共計 {len(attach_list)} 份附件: {[f.name for f in attach_list]}")
            return True

        try:
            logger.info(f"正在連線 Gmail SMTP 伺服器 ({self.SMTP_SERVER}:{self.SMTP_PORT})...")
            with smtplib.SMTP_SSL(self.SMTP_SERVER, self.SMTP_PORT) as server:
                server.login(self.sender_email, self.app_password)
                server.sendmail(self.sender_email, [self.recipient_email], msg.as_string())
            logger.info(f"🎉 成功寄出郵件「{subject}」！收件者: {self.recipient_email}")
            return True
        except Exception as e:
            logger.error(f"❌ 寄送郵件失敗: {e}")
            raise

    def send_screener_email(
        self,
        target_date_str: str,
        dry_run: bool = False,
        reports_dir: Path = Path("reports"),
    ) -> bool:
        """Send the dedicated weekly potential-stock screener email."""
        if not dry_run and not self.app_password:
            logger.error("❌ 未設定 Gmail 應用程式密碼 (GMAIL_APP_PASSWORD)，無法發信")
            return False

        screener_dir = reports_dir / "screener"
        if not screener_dir.exists():
            logger.warning("⚠️ reports/screener 資料夾不存在，略過潛力股掃描週報寄送")
            return False

        exact_sc = screener_dir / f"weekly_screener_{target_date_str}.html"
        effective_date_str = target_date_str
        if exact_sc.exists():
            screener_file = exact_sc
        else:
            all_sc = sorted(screener_dir.glob("weekly_screener_*.html"))
            if not all_sc:
                logger.warning("⚠️ 查無 weekly_screener_*.html 檔案，略過潛力股掃描週報寄送")
                return False
            screener_file = all_sc[-1]
            m_sc = re.search(r"(\d{8})", screener_file.name)
            if m_sc:
                effective_date_str = m_sc.group(1)
            logger.warning(f"⚠️ 查無 {target_date_str} 潛力股週報，改寄最新可用檔 {screener_file.name}（基準日如實標示為 {effective_date_str}）")

        logger.info(f"📬 準備寄送潛力股籌碼掃描週報 ({screener_file.name}) 至: {self.recipient_email}...")
        pages_base = os.environ.get("GITHUB_PAGES_URL", "https://jonathancckao.github.io/TWSE_Chip_Analysis").rstrip("/")
        cal_html, cal_file = self._build_calibration_card_html(target_date_str, pages_base, reports_dir)
        subject, html_body = self.build_screener_email_content(
            effective_date_str, screener_file, calibration_html=cal_html
        )
        attach_list = [screener_file]
        if cal_file is not None and cal_file.exists():
            attach_list.append(cal_file)
        return self._deliver_email(subject, html_body, attach_list, dry_run=dry_run)

    def send_reports_email(
        self,
        target_date_str: str,
        mode: str = "daily",
        stock_id: Optional[str] = None,
        dry_run: bool = False,
        reports_dir: Path = Path("reports"),
        watchlist_path: str = "watchlist.txt",
        screener_picks_path: Path = DEFAULT_SCREENER_PICKS_PATH,
        use_dynamic_tiers: bool = False,
        elite_json_path: Optional[Path] = None,
        portfolio_items: Optional[List[Dict[str, Any]]] = None,
    ) -> bool:
        """Collects reports, composes email(s) with attachments, and sends via Gmail SMTP."""
        if mode == "screener":
            return self.send_screener_email(target_date_str, dry_run=dry_run, reports_dir=reports_dir)
        if mode == "elite":
            return self.send_elite_radar_email(target_date_str, dry_run=dry_run, reports_dir=reports_dir)

        if not dry_run and not self.app_password:
            logger.error("❌ 未設定 Gmail 應用程式密碼 (GMAIL_APP_PASSWORD)，無法發信")
            return False

        if not reports_dir.exists():
            logger.warning("⚠️ reports 資料夾不存在")
            return False

        # Gather target stock HTML files
        all_files: List[Path] = []
        prefix = "weekly_report" if mode == "weekly" else "daily_report"
        query_pattern = f"*{prefix}*{target_date_str}*.html"

        for stock_folder in sorted(reports_dir.iterdir()):
            if not stock_folder.is_dir() or stock_folder.name in ("screener", "elite_radar", "health"):
                continue
            if stock_id and stock_folder.name != stock_id:
                continue

            for month_folder in stock_folder.iterdir():
                if not month_folder.is_dir():
                    continue

                for f in month_folder.glob(query_pattern):
                    all_files.append(f)

        if not all_files:
            # Fallback search any report matching date (strictly honoring stock_id filter)
            fallback_pattern = f"*{target_date_str}*.html"
            for f in sorted(reports_dir.glob(f"*/*/{fallback_pattern}")):
                folder_name = f.parent.parent.name
                if folder_name in ("screener", "elite_radar", "health"):
                    continue
                if stock_id and folder_name != stock_id:
                    continue
                all_files.append(f)

        if not all_files:
            logger.warning(f"⚠️ 在 reports/ 查無符合日期 {target_date_str} (模式: {mode}) 的戰情報告檔案")
            return False

        if use_dynamic_tiers and mode == "daily" and not stock_id:
            from src.dynamic_watchlist import DEFAULT_ELITE_RADAR_JSON, build_4tier_watchlist

            wl_res = build_4tier_watchlist(
                watchlist_path=watchlist_path,
                portfolio_items=portfolio_items,
                elite_json_path=elite_json_path or DEFAULT_ELITE_RADAR_JSON,
                screener_picks_path=screener_picks_path,
                include_private_details=False,
            )
            file_by_sid: Dict[str, Path] = {}
            for f in all_files:
                file_by_sid.setdefault(f.parent.parent.name, f)
            tier_files: Dict[int, List[Path]] = {1: [], 2: [], 3: [], 4: []}
            badges_map: Dict[str, List[str]] = {}
            all_attach_files = []
            seen_sids = set()
            for t_num in (1, 2, 3, 4):
                for entry in wl_res["tiers"][t_num]:
                    sid_e = entry["stock_id"]
                    if sid_e in seen_sids or sid_e not in file_by_sid:
                        continue
                    seen_sids.add(sid_e)
                    tier_files[t_num].append(file_by_sid[sid_e])
                    all_attach_files.append(file_by_sid[sid_e])
                    merged_b: List[Any] = list(entry.get("resonance_badges") or [])
                    for eb in (entry.get("event_badges") or [])[:3]:
                        merged_b.append(eb)
                    if merged_b:
                        badges_map[sid_e] = merged_b
            if not all_attach_files:
                logger.warning(f"⚠️ 4 區段清單內尚無 {target_date_str} 對應戰報檔（請先跑 run_agent.py）")
                return False
            logger.info(f"📬 準備寄送 4 區段個股戰情報告 ({len(all_attach_files)} 份) 至: {self.recipient_email}...")
            subject, html_body = self.build_4tier_email_content(
                target_date_str, tier_files, wl_res["meta"], badges_map=badges_map
            )
            return self._deliver_email(subject, html_body, all_attach_files, dry_run=dry_run)

        # For daily mode (when sending full report), split Part 1 (watchlist) & Part 2 (non-overlapping weekly screener picks)
        part1_files = list(all_files)
        part2_files: List[Path] = []
        screener_week_date = ""

        if mode == "daily" and not stock_id:
            screener_picks, screener_week_date = load_latest_screener_picks(screener_picks_path)
            pick_ids = {str(p.get("stock_id", "")).strip() for p in screener_picks if str(p.get("stock_id", "")).strip()}

            watchlist_ids: List[str] = []
            if Path(watchlist_path).exists():
                watchlist_ids = load_watchlist(watchlist_path, mode="daily", resolver=StockResolver())

            if watchlist_ids:
                wl_set = set(watchlist_ids)
                # Deduplicate: picks already in watchlist stay in Part 1 only
                extra_pick_ids = pick_ids - wl_set
                part1_files = [f for f in all_files if f.parent.parent.name in wl_set]
                part2_files = [f for f in all_files if f.parent.parent.name in extra_pick_ids]
            elif pick_ids:
                part1_files = [f for f in all_files if f.parent.parent.name not in pick_ids]
                part2_files = [f for f in all_files if f.parent.parent.name in pick_ids]

        all_attach_files = part1_files + part2_files
        if not all_attach_files:
            logger.warning(f"⚠️ 經 watchlist 篩選後無任何戰報檔案可寄送（date={target_date_str}, mode={mode}）")
            return False
        logger.info(f"📬 準備寄送 {len(all_attach_files)} 份個股戰情報告至: {self.recipient_email}...")
        subject, html_body = self.build_email_content(
            target_date_str,
            part1_files,
            mode=mode,
            screener_report_files=part2_files,
            screener_week_date=screener_week_date,
        )
        sent_stock = self._deliver_email(subject, html_body, all_attach_files, dry_run=dry_run)

        sent_screener = True
        if mode == "weekly" and not stock_id:
            sent_screener = self.send_screener_email(target_date_str, dry_run=dry_run, reports_dir=reports_dir)

        return bool(sent_stock and sent_screener)


def main():
    parser = argparse.ArgumentParser(description="Send TWSE Chip Reports via Gmail")
    parser.add_argument("--date", type=str, required=True, help="Target date (YYYYMMDD)")
    parser.add_argument("--mode", type=str, default="daily", choices=["daily", "weekly", "screener", "elite"], help="Report mode")
    parser.add_argument("--stock", type=str, help="Specific stock ID")
    parser.add_argument("--to", type=str, help="Recipient email override")
    parser.add_argument("--dry-run", action="store_true", help="Compose email and verify attachments without sending")
    parser.add_argument("--legacy-watchlist", action="store_true", help="Use legacy watchlist+Part2 grouping instead of 4-tier dynamic list")
    args = parser.parse_args()

    mailer = ChipReportMailer(recipient_email=args.to)
    ok = mailer.send_reports_email(
        target_date_str=args.date,
        mode=args.mode,
        stock_id=args.stock,
        dry_run=args.dry_run,
        use_dynamic_tiers=(args.mode == "daily" and not args.stock and not args.legacy_watchlist),
    )
    if not ok:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
