import os
import re
import html
import time
import json
import hashlib
import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, Optional, List

_TW_TZ = timezone(timedelta(hours=8))
from bs4 import BeautifulSoup
import markdown
from google import genai
from src.signals import fmt_price, derive_signals, merge_thresholds
from src.tdcc_protection import (
    build_15tier_weekly_row,
    compute_ref_price_from_series,
    evaluate_tdcc_52w_lifecycle,
    evaluate_tdcc_protection,
)

logger = logging.getLogger(__name__)

HTML_DASHBOARD_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-TW">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>【{stock_id}】多維度籌碼主力意圖診斷看板 - {trade_date}</title>
    <!-- ECharts CDN for lightweight interactive candlestick & volume chart -->
    <script src="https://cdn.jsdelivr.net/npm/echarts@5.4.3/dist/echarts.min.js"></script>
    <script>
        if (typeof echarts === 'undefined') {{
            document.write('<script src="https://cdnjs.cloudflare.com/ajax/libs/echarts/5.4.3/echarts.min.js"></scr' + 'ipt>');
        }}
    </script>
    <style>
        :root {{
            --bg-color: #f1f5f9;
            --card-bg: #ffffff;
            --text-main: #0f172a;
            --text-muted: #64748b;
            --primary: #2563eb;
            --primary-light: #eff6ff;
            --tw-red: #dc2626;
            --tw-red-bg: #fef2f2;
            --tw-red-border: #fecaca;
            --tw-green: #16a34a;
            --tw-green-bg: #f0fdf4;
            --tw-green-border: #bbf7d0;
            --border: #e2e8f0;
        }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang TC", "Microsoft JhengHei", sans-serif;
            background-color: var(--bg-color);
            color: var(--text-main);
            line-height: 1.6;
            margin: 0;
            padding: 24px 12px;
        }}
        .container {{
            max-width: 1040px;
            margin: 0 auto;
        }}
        .header-card {{
            background: var(--card-bg);
            border-radius: 12px;
            padding: 24px 30px;
            margin-bottom: 20px;
            box-shadow: 0 2px 10px rgba(0, 0, 0, 0.04);
            border: 1px solid var(--border);
            display: flex;
            justify-content: space-between;
            align-items: center;
            flex-wrap: wrap;
            gap: 15px;
        }}
        .header-title h1 {{
            margin: 0;
            font-size: 1.7rem;
            color: #0f172a;
        }}
        .header-subtitle {{
            color: var(--text-muted);
            font-size: 0.95rem;
            margin-top: 6px;
            display: flex;
            align-items: center;
            flex-wrap: wrap;
            gap: 6px;
        }}
        .report-timestamp {{
            color: #1e40af;
            background: #dbeafe;
            padding: 2px 8px;
            border-radius: 4px;
            font-weight: 600;
            font-size: 0.88rem;
            display: inline-block;
        }}
        .mode-badge {{
            padding: 2px 9px;
            border-radius: 6px;
            font-size: 0.85rem;
            font-weight: 700;
            display: inline-block;
        }}
        .mode-daily {{
            background: #fef3c7;
            color: #b45309;
            border: 1px solid #fde68a;
        }}
        .mode-weekly {{
            background: #ede9fe;
            color: #6d28d9;
            border: 1px solid #ddd6fe;
        }}
        .sep {{
            color: #cbd5e1;
            margin: 0 2px;
        }}
        .price-badge {{
            background: #f8fafc;
            border: 1px solid var(--border);
            padding: 10px 18px;
            border-radius: 10px;
            text-align: right;
        }}
        .price-label {{
            font-size: 0.8rem;
            color: var(--text-muted);
        }}
        .price-val {{
            font-size: 1.6rem;
            font-weight: 700;
            color: var(--tw-red);
        }}

        /* 3個月 K線圖與成交量樣式 */
        .kline-card {{
            background: var(--card-bg);
            border-radius: 12px;
            padding: 18px 20px 12px 20px;
            margin-bottom: 20px;
            box-shadow: 0 2px 10px rgba(0, 0, 0, 0.04);
            border: 1px solid var(--border);
        }}
        .kline-header {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 6px;
            flex-wrap: wrap;
            gap: 8px;
        }}
        .kline-title {{
            font-size: 1.05rem;
            font-weight: 700;
            color: #1e293b;
            display: flex;
            align-items: center;
            gap: 8px;
        }}
        .kline-tags {{
            display: inline-flex;
            gap: 6px;
            font-size: 0.75rem;
            font-weight: 600;
            margin-left: 8px;
        }}
        .k-tag {{
            padding: 1px 6px;
            border-radius: 4px;
        }}
        .k-ma5 {{ background: #fef3c7; color: #b45309; }}
        .k-ma20 {{ background: #dbeafe; color: #1d4ed8; }}
        .k-ma60 {{ background: #f3e8ff; color: #7e22ce; }}
        .kline-note {{
            font-size: 0.8rem;
            color: var(--text-muted);
        }}

        /* 宏觀雷達卡片 (4欄 Grid) */
        .radar-grid {{
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 16px;
            margin-bottom: 20px;
        }}
        .chip-events-grid {{
            display: grid;
            grid-template-columns: repeat(3, 1fr);
            gap: 12px;
        }}
        .ce-subcard {{
            background: #f8fafc;
            border: 1px solid var(--border);
            border-radius: 10px;
            padding: 12px 14px;
            font-size: 0.85rem;
            line-height: 1.5;
        }}
        .ce-subcard.warn {{
            background: #fff7ed;
            border-color: #fdba74;
        }}
        .ce-subcard.danger {{
            background: #fef2f2;
            border-color: #fca5a5;
        }}
        .ce-subcard.info {{
            background: #eff6ff;
            border-color: #bfdbfe;
        }}
        .ce-pill {{
            display: inline-block;
            font-size: 0.72rem;
            font-weight: 700;
            padding: 2px 7px;
            border-radius: 999px;
            margin: 2px 4px 2px 0;
            border: 1px solid transparent;
        }}
        .ce-pill-danger {{ background: #fee2e2; color: #b91c1c; border-color: #fca5a5; }}
        .ce-pill-warn {{ background: #ffedd5; color: #c2410c; border-color: #fdba74; }}
        .ce-pill-info {{ background: #dbeafe; color: #1d4ed8; border-color: #93c5fd; }}
        .ce-pill-bull {{ background: #dcfce7; color: #166534; border-color: #86efac; }}
        .ce-pill-neutral {{ background: #e2e8f0; color: #334155; border-color: #cbd5e1; }}
        @media (max-width: 768px) {{
            .radar-grid {{
                grid-template-columns: 1fr;
            }}
            .chip-events-grid {{
                grid-template-columns: 1fr;
            }}
        }}
        .radar-card {{
            background: var(--card-bg);
            border-radius: 12px;
            padding: 18px 22px;
            border: 1px solid var(--border);
            box-shadow: 0 2px 10px rgba(0, 0, 0, 0.04);
        }}
        .radar-card-title {{
            font-size: 1.02rem;
            font-weight: 700;
            margin-bottom: 12px;
            display: flex;
            align-items: center;
            gap: 6px;
        }}
        .radar-items {{
            display: grid;
            grid-template-columns: repeat(3, 1fr);
            gap: 10px;
            text-align: center;
        }}
        .radar-item {{
            background: #f8fafc;
            padding: 8px 10px;
            border-radius: 8px;
            border: 1px solid var(--border);
        }}
        .radar-label {{
            font-size: 0.76rem;
            color: var(--text-muted);
            margin-bottom: 2px;
        }}
        .radar-val {{
            font-size: 0.96rem;
            font-weight: 700;
        }}
        .macro-alert-box {{
            background: #fffbeb;
            border: 1px solid #fef3c7;
            border-left: 4px solid #f59e0b;
            padding: 12px 16px;
            border-radius: 8px;
            margin-bottom: 24px;
            font-size: 0.95rem;
            color: #92400e;
            font-weight: 600;
        }}

        /* 總覽表格 */
        .section-card {{
            background: var(--card-bg);
            border-radius: 12px;
            padding: 24px 30px;
            margin-bottom: 24px;
            box-shadow: 0 2px 10px rgba(0, 0, 0, 0.04);
            border: 1px solid var(--border);
        }}
        .section-title {{
            font-size: 1.25rem;
            font-weight: 700;
            margin-top: 0;
            margin-bottom: 16px;
            display: flex;
            align-items: center;
            gap: 8px;
        }}
        .matrix-table {{
            width: 100%;
            border-collapse: collapse;
            font-size: 0.95rem;
        }}
        .matrix-table th {{
            background: #f8fafc;
            color: #475569;
            font-weight: 600;
            padding: 12px 10px;
            border-bottom: 2px solid var(--border);
            text-align: center;
        }}
        .matrix-table td {{
            padding: 12px 10px;
            border-bottom: 1px solid var(--border);
            text-align: center;
        }}
        .matrix-table tr:hover td {{
            background-color: #f8fafc;
        }}
        .val-red {{
            color: var(--tw-red);
            font-weight: 600;
        }}
        .val-green {{
            color: var(--tw-green);
            font-weight: 600;
        }}

        /* 週期 Tabs 與分點對照卡片 */
        .tabs-header {{
            display: flex;
            gap: 8px;
            margin-bottom: 18px;
            flex-wrap: wrap;
        }}
        .tab-btn {{
            padding: 8px 16px;
            border-radius: 8px;
            border: 1px solid var(--border);
            background: #f8fafc;
            color: #475569;
            font-size: 0.95rem;
            font-weight: 600;
            cursor: pointer;
            transition: all 0.15s ease;
        }}
        .tab-btn:hover {{
            background: #e2e8f0;
        }}
        .tab-btn.active {{
            background: var(--primary);
            color: #ffffff;
            border-color: var(--primary);
        }}
        .period-panel {{
            display: none;
        }}
        .period-panel.active {{
            display: block;
        }}

        .broker-grid {{
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 20px;
        }}
        @media (max-width: 768px) {{
            .broker-grid {{
                grid-template-columns: 1fr;
            }}
        }}
        .side-card {{
            border-radius: 10px;
            padding: 18px;
            border: 1px solid var(--border);
        }}
        .side-card.buy {{
            background: var(--tw-red-bg);
            border-color: var(--tw-red-border);
        }}
        .side-card.sell {{
            background: var(--tw-green-bg);
            border-color: var(--tw-green-border);
        }}
        .side-header {{
            font-weight: 700;
            font-size: 1.05rem;
            margin-bottom: 12px;
            display: flex;
            justify-content: space-between;
            align-items: center;
        }}
        .side-header.buy {{
            color: var(--tw-red);
        }}
        .side-header.sell {{
            color: var(--tw-green);
        }}
        .broker-table {{
            width: 100%;
            border-collapse: collapse;
            font-size: 0.92rem;
            background: #ffffff;
            border-radius: 8px;
            overflow: hidden;
            box-shadow: 0 1px 3px rgba(0,0,0,0.03);
        }}
        .broker-table th {{
            background: #f8fafc;
            padding: 8px 10px;
            font-weight: 600;
            font-size: 0.85rem;
            color: #64748b;
            border-bottom: 1px solid var(--border);
        }}
        .broker-table td {{
            padding: 9px 10px;
            border-bottom: 1px solid #f1f5f9;
        }}
        .broker-table tr:last-child td {{
            border-bottom: none;
        }}
        .badge {{
            display: inline-block;
            font-size: 0.72rem;
            padding: 2px 6px;
            border-radius: 4px;
            font-weight: 600;
            margin-left: 4px;
            vertical-align: middle;
        }}
        .badge-daytrader {{
            background: #fee2e2;
            color: #b91c1c;
            border: 1px solid #fca5a5;
        }}
        .badge-fake-foreign {{
            background: #fdf4ff;
            color: #a21caf;
            border: 1px solid #f0abfc;
        }}
        .badge-foreign {{
            background: #e0f2fe;
            color: #0369a1;
            border: 1px solid #bae6fd;
        }}
        .badge-gov {{
            background: #fef3c7;
            color: #92400e;
            border: 1px solid #fde68a;
        }}
        .badge-disc {{
            background: #eef2ff;
            color: #4338ca;
            border: 1px solid #c7d2fe;
            font-weight: 700;
        }}
        .badge-hoarder {{
            background: #eff6ff;
            color: #1d4ed8;
            border: 1px solid #93c5fd;
            font-weight: 700;
        }}
        .badge-new-hoarder {{
            background: #ecfdf5;
            color: #047857;
            border: 1px solid #6ee7b7;
            font-weight: 700;
        }}
        .badge-geo {{
            background: #fff7ed;
            color: #c2410c;
            border: 1px solid #fdba74;
            font-weight: 700;
        }}
        .badge-harvest {{
            background: #fef2f2;
            color: #b91c1c;
            border: 1px solid #fca5a5;
            font-weight: 700;
        }}
        .badge-swing-buy {{
            background: #faf5ff;
            color: #7e22ce;
            border: 1px solid #d8b4fe;
            font-weight: 700;
        }}
        .badge-swing-sell {{
            background: #fff7ed;
            color: #c2410c;
            border: 1px solid #fed7aa;
            font-weight: 700;
        }}
        .badge-swing-warn {{
            background: #fef2f2;
            color: #b91c1c;
            border: 1px solid #fecaca;
            font-weight: 700;
        }}

        /* 分點雙欄對照表格容器 */
        .table-container {{
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 16px;
        }}
        @media (max-width: 768px) {{
            .table-container {{
                grid-template-columns: 1fr;
            }}
        }}
        .table-box {{
            background: #ffffff;
            border: 1px solid var(--border);
            border-radius: 10px;
            overflow: hidden;
        }}
        .table-header-title {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding: 10px 14px;
            font-size: 0.92rem;
            font-weight: 700;
            border-bottom: 1px solid var(--border);
        }}
        .buyer-title {{
            background: #fef2f2;
            color: #b91c1c;
        }}
        .seller-title {{
            background: #f0fdf4;
            color: #15803d;
        }}

        /* 關鍵核心主力分點動態雷達 (Smart Brokers Grid) */
        .smart-brokers-grid {{
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 16px;
        }}
        @media (max-width: 768px) {{
            .smart-brokers-grid {{
                grid-template-columns: 1fr;
            }}
        }}
        .sb-column {{
            background: #f8fafc;
            border-radius: 10px;
            padding: 16px;
            border: 1px solid var(--border);
        }}
        .sb-col-title {{
            font-size: 1.02rem;
            font-weight: 700;
            margin-bottom: 12px;
            display: flex;
            align-items: center;
            justify-content: space-between;
            border-bottom: 1px solid var(--border);
            padding-bottom: 8px;
        }}
        .sb-list {{
            display: flex;
            flex-direction: column;
            gap: 10px;
        }}
        .sb-item {{
            background: #ffffff;
            padding: 10px 14px;
            border-radius: 8px;
            border: 1px solid #e2e8f0;
            display: flex;
            flex-direction: column;
            gap: 4px;
            box-shadow: 0 1px 3px rgba(0,0,0,0.02);
        }}
        .sb-item-header {{
            display: flex;
            justify-content: space-between;
            align-items: center;
        }}
        .sb-item-name {{
            font-weight: 700;
            font-size: 0.95rem;
            color: #1e293b;
            display: flex;
            align-items: center;
            gap: 6px;
        }}
        .sb-item-desc {{
            font-size: 0.84rem;
            color: #64748b;
        }}
        .sb-empty {{
            text-align: center;
            color: #94a3b8;
            font-size: 0.88rem;
            padding: 20px 10px;
        }}

        /* 1.2 集保股權巨細動態戰情室 (Dispersion Section) */
        .disp-card {{
            background: #ffffff;
            border-radius: 12px;
            padding: 20px;
            margin-bottom: 24px;
            box-shadow: var(--shadow);
            border: 1px solid var(--border);
        }}
        .disp-header {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 16px;
            border-bottom: 1px solid var(--border);
            padding-bottom: 12px;
        }}
        .disp-title {{
            font-size: 1.15rem;
            font-weight: 700;
            color: var(--text-main);
            display: flex;
            align-items: center;
            gap: 8px;
        }}
        .disp-grid {{
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 16px;
            margin-bottom: 18px;
        }}
        @media (max-width: 768px) {{
            .disp-grid {{
                grid-template-columns: 1fr;
            }}
        }}
        .disp-col {{
            border-radius: 10px;
            padding: 14px 18px;
            display: flex;
            flex-direction: column;
            gap: 8px;
        }}
        .disp-col-major {{
            background: #fff5f5;
            border: 1px solid #fecaca;
        }}
        .disp-col-retail {{
            background: #f0fdf4;
            border: 1px solid #bbf7d0;
        }}
        .disp-col-title {{
            font-size: 0.96rem;
            font-weight: 700;
            display: flex;
            justify-content: space-between;
            align-items: center;
        }}
        .disp-major-title {{ color: #991b1b; }}
        .disp-retail-title {{ color: #166534; }}
        .disp-metrics-row {{
            display: grid;
            grid-template-columns: repeat(3, 1fr);
            gap: 10px;
            margin-top: 4px;
        }}
        .disp-metric-item {{
            display: flex;
            flex-direction: column;
        }}
        .disp-m-label {{
            font-size: 0.78rem;
            color: #64748b;
        }}
        .disp-m-val {{
            font-size: 1.15rem;
            font-weight: 700;
            color: #0f172a;
        }}
        .disp-m-diff {{
            font-size: 0.78rem;
            font-weight: 600;
            margin-left: 4px;
        }}
        .disp-banner {{
            border-radius: 8px;
            padding: 10px 14px;
            font-size: 0.88rem;
            font-weight: 600;
            display: flex;
            align-items: center;
            gap: 8px;
            margin-top: 14px;
        }}
        .disp-banner-bull {{
            background: #fef2f2;
            color: #991b1b;
            border: 1px solid #fca5a5;
        }}
        .disp-banner-bear {{
            background: #fefce8;
            color: #854d0e;
            border: 1px solid #fef08a;
        }}
        .disp-banner-neutral {{
            background: #f1f5f9;
            color: #334155;
            border: 1px solid #cbd5e1;
        }}

        /* ==================== 視覺語意高亮元件 (UI Enhancement) ==================== */
        .hero-decision,
        .hero-decision-card {{
            background: linear-gradient(135deg, #f8fafc 0%, #edf2f7 100%);
            border: 1px solid #cbd5e1;
            border-left: 6px solid var(--primary);
            border-radius: 12px;
            padding: 18px 22px;
            margin-bottom: 24px;
            box-shadow: 0 3px 12px rgba(0, 0, 0, 0.05);
        }}
        .hero-decision.banner-bull {{
            background: linear-gradient(135deg, #fff5f5 0%, #fee2e2 100%);
            border-color: #fca5a5;
            border-left: 6px solid #dc2626;
        }}
        .hero-decision.banner-caution {{
            background: linear-gradient(135deg, #fffbeb 0%, #fef3c7 100%);
            border-color: #fcd34d;
            border-left: 6px solid #d97706;
        }}
        .hero-decision.banner-danger {{
            background: linear-gradient(135deg, #fef2f2 0%, #fee2e2 100%);
            border-color: #f87171;
            border-left: 6px solid #b91c1c;
        }}
        .hero-title,
        .hero-decision-title {{
            font-size: 1.08rem;
            font-weight: 800;
            color: #0f172a;
            margin-bottom: 8px;
            display: flex;
            align-items: center;
            justify-content: space-between;
        }}
        .hero-desc {{
            font-size: 0.94rem;
            color: #334155;
            line-height: 1.65;
        }}
        .hero-decision-grid {{
            display: grid;
            grid-template-columns: repeat(4, 1fr);
            gap: 12px;
            text-align: center;
        }}
        @media (max-width: 768px) {{
            .hero-decision-grid {{
                grid-template-columns: 1fr 1fr;
            }}
        }}
        .hero-decision-item {{
            background: #ffffff;
            padding: 10px 12px;
            border-radius: 8px;
            border: 1px solid #e2e8f0;
            box-shadow: 0 1px 3px rgba(0,0,0,0.03);
        }}
        .hero-decision-lbl {{
            font-size: 0.78rem;
            color: #64748b;
            font-weight: 600;
            margin-bottom: 4px;
        }}
        .hero-decision-val {{
            font-size: 1.05rem;
            font-weight: 800;
        }}

        /* 文字內容與語意高亮標籤 */
        .analysis-content {{
            font-size: 1.02rem;
            color: #334155;
            line-height: 1.85;
        }}
        .analysis-content h2 {{
            color: #0f172a;
            font-size: 1.35rem;
            margin-top: 32px;
            margin-bottom: 14px;
            border-left: 4px solid var(--primary);
            padding-left: 12px;
        }}
        .analysis-content h3 {{
            color: #1e293b;
            font-size: 1.15rem;
            margin-top: 24px;
            margin-bottom: 12px;
        }}
        .analysis-content ul {{
            padding-left: 22px;
        }}
        .analysis-content li {{
            margin-bottom: 10px;
        }}

        /* 語意高亮膠囊 */
        .broker-pill {{
            background: #e0f2fe;
            color: #0369a1;
            padding: 2px 7px;
            border-radius: 6px;
            font-weight: 600;
            border: 1px solid #bae6fd;
            display: inline-block;
            margin: 0 2px;
            font-size: 0.95em;
        }}
        .price-pill {{
            background: #fef3c7;
            color: #92400e;
            padding: 1px 7px;
            border-radius: 6px;
            font-weight: 700;
            border: 1px solid #fde68a;
            display: inline-block;
            margin: 0 2px;
            font-family: monospace, sans-serif;
            font-size: 0.96em;
        }}
        .bullish-tag {{
            color: #dc2626;
            font-weight: 700;
            background: #fef2f2;
            padding: 1px 5px;
            border-radius: 4px;
        }}
        .bearish-tag {{
            color: #16a34a;
            font-weight: 700;
            background: #f0fdf4;
            padding: 1px 5px;
            border-radius: 4px;
        }}
        .val-pos {{
            color: #dc2626;
            font-weight: 700;
        }}
        .val-neg {{
            color: #16a34a;
            font-weight: 700;
        }}
        .alert-pill {{
            background: #fee2e2;
            color: #b91c1c;
            padding: 2px 6px;
            border-radius: 4px;
            font-weight: 700;
            border: 1px solid #fca5a5;
        }}

        /* 權威財經新聞與催化劑雷達 (Top 5) */
        .news-resonance-banner {{
            padding: 12px 16px;
            border-radius: 8px;
            margin-bottom: 16px;
            font-size: 0.92rem;
            line-height: 1.5;
            display: flex;
            align-items: center;
            gap: 10px;
        }}
        .news-res-warn {{
            background: #fffbeb;
            border: 1px solid #fde68a;
            border-left: 4px solid #d97706;
            color: #92400e;
        }}
        .news-res-bull {{
            background: #fef2f2;
            border: 1px solid #fecaca;
            border-left: 4px solid #dc2626;
            color: #991b1b;
        }}
        .news-res-bear {{
            background: #f0fdf4;
            border: 1px solid #bbf7d0;
            border-left: 4px solid #16a34a;
            color: #166534;
        }}
        .news-res-neutral {{
            background: #f8fafc;
            border: 1px solid #e2e8f0;
            border-left: 4px solid #3b82f6;
            color: #334155;
        }}
        .news-list {{
            display: flex;
            flex-direction: column;
            gap: 10px;
        }}
        .news-card {{
            display: flex;
            align-items: flex-start;
            justify-content: flex-start;
            gap: 14px;
            padding: 12px 16px;
            border-radius: 10px;
            background: #f8fafc;
            border: 1px solid #e2e8f0;
            transition: all 0.15s ease;
        }}
        .news-card:hover {{
            background: #ffffff;
            border-color: #cbd5e1;
            box-shadow: 0 2px 8px rgba(15, 23, 42, 0.05);
        }}
        .news-rank {{
            min-width: 28px;
            height: 28px;
            border-radius: 7px;
            background: #1e293b;
            color: #ffffff;
            font-weight: 700;
            font-size: 0.85rem;
            display: flex;
            align-items: center;
            justify-content: center;
            margin-top: 2px;
            flex-shrink: 0;
        }}
        .news-rank.top1 {{
            background: #dc2626;
        }}
        .news-rank.top2 {{
            background: #2563eb;
        }}
        .news-body {{
            display: flex;
            flex-direction: column;
            gap: 6px;
            flex: 1;
            min-width: 0;
            text-align: left;
        }}
        .news-title-link {{
            font-size: 0.98rem;
            font-weight: 600;
            color: #0f172a;
            text-decoration: none;
            line-height: 1.45;
            text-align: left;
            display: block;
        }}
        .news-title-link:hover {{
            color: #2563eb;
            text-decoration: underline;
        }}
        .news-meta-row, .news-badges {{
            display: flex;
            flex-wrap: wrap;
            align-items: center;
            gap: 8px;
            text-align: left;
        }}
        .news-badge {{
            font-size: 0.75rem;
            font-weight: 600;
            padding: 2px 8px;
            border-radius: 5px;
            display: inline-flex;
            align-items: center;
            gap: 4px;
        }}
        .news-badge-stock, .nb-stock {{
            background: #eff6ff;
            color: #1d4ed8;
            border: 1px solid #bfdbfe;
        }}
        .news-badge-macro, .nb-macro {{
            background: #f1f5f9;
            color: #475569;
            border: 1px solid #cbd5e1;
        }}
        .news-badge-bull, .nb-bull {{
            background: #fef2f2;
            color: #dc2626;
            border: 1px solid #fecaca;
        }}
        .news-badge-bear, .nb-bear {{
            background: #f0fdf4;
            color: #15803d;
            border: 1px solid #bbf7d0;
        }}
        .news-badge-catalyst {{
            background: #fefce8;
            color: #a16207;
            border: 1px solid #fde047;
        }}
        .news-badge-neutral, .nb-neutral {{
            background: #f8fafc;
            color: #475569;
            border: 1px solid #e2e8f0;
        }}
        .news-badge-source, .news-source-tag {{
            font-size: 0.75rem;
            font-weight: 600;
            color: #0369a1;
            background: #e0f2fe;
            border: 1px solid #bae6fd;
            padding: 2px 8px;
            border-radius: 5px;
        }}
        .news-time {{
            font-size: 0.78rem;
            color: #64748b;
            white-space: nowrap;
            font-family: inherit;
        }}

        .footer {{
            text-align: center;
            font-size: 0.85rem;
            color: var(--text-muted);
            margin-top: 30px;
            padding-bottom: 20px;
        }}
    </style>
</head>
<body>
    <div class="container">
        <!-- 頂部股票基本資訊 -->
        <div class="header-card">
            <div class="header-title">
                <h1>{report_title}</h1>
                <div class="header-subtitle">
                    {mode_badge_html}
                    <span class="report-timestamp">🕒 產出時間：{generated_at_minute}</span>
                    <span class="sep">｜</span>
                    <span>資料基準日：{trade_date}</span>
                    <span class="sep">｜</span>
                    <span>產業：{sector}</span>
                    <span class="sep">｜</span>
                    <span>分析引擎：{ai_source_label}</span>
                </div>
            </div>
            <div class="price-badge">
                <div class="price-label">{price_label}</div>
                <div class="price-val">{ref_price} 元</div>
            </div>
        </div>

        <!-- 頂部 3 個月 K 線圖與均線成交量 -->
        {kline_section_html}

        <!-- 0. 宏觀籌碼看板 (日報 2欄 / 週報 4欄) -->
        <div class="radar-grid">
            {radar_cards_html}
        </div>

        {macro_alert_html}

        <!-- 0.5 籌碼干擾事件雷達 (ETF 換股 × 現增上市 × CB 三合一) -->
        {chip_events_card_html}

        <!-- 0.6 大戶意圖與搭便車偵測卡 (命中才顯示) -->
        {whale_intent_card_html}

        <!-- 0.7 60D 箱型區間與來回操作儀表卡 (@range 或 🛡️低價穩健 顯示) -->
        {range_swing_card_html}

        <!-- 1. 多週期量化指標矩陣看板 -->
        <div class="section-card">
            <div class="section-title">{matrix_section_title}</div>
            <table class="matrix-table">
                <thead>
                    <tr>
                        <th>週期</th>
                        <th>主力買超均價 (VWAP)</th>
                        <th>現價乖離率</th>
                        <th>前 5 大買方佔比</th>
                        <th>前 5 大賣方佔比</th>
                        <th>淨集中度 (買-賣)</th>
                        <th>狀態備註</th>
                    </tr>
                </thead>
                <tbody>
                    {matrix_rows}
                </tbody>
            </table>
        </div>

        <!-- 1.2 集保股權巨細動態：主力大戶(>200張) ✕ 散戶(<10張) 6個月趨勢戰情室 -->
        {dispersion_section_html}

        <!-- 1.5 關鍵核心主力分點動態雷達 (長線囤貨大戶 ✕ 波段神算高手) -->
        {smart_brokers_html}

        <!-- 1.8 權威財經新聞與催化劑雷達 (Top 5 ｜ MoneyDJ 理財網 ✕ 鉅亨網 Anue) -->
        {news_section_html}

        <!-- 2. 分點進出紅綠雙欄對照看板 (Tabs) -->
        <div class="section-card">
            <div class="section-title">👥 各週期關鍵主力分點進出對照看板</div>
            <div class="tabs-header">
                {tabs_buttons}
            </div>
            {period_panels}
        </div>

        <!-- 3. AI 深度診斷報告 (含3秒決策Banner與語意高亮) -->
        <div class="section-card">
            <div class="section-title">{ai_section_title}</div>
            {hero_decision_html}
            <div class="analysis-content">
                {ai_content}
            </div>
        </div>

        <div class="footer" style="text-align:left; background:#f8fafc; border:1px solid #e2e8f0; border-radius:10px; padding:16px 20px; margin-top:28px;">
            <div style="font-weight:700; color:#334155; font-size:0.88rem; margin-bottom:8px;">📚 資料來源與可靠度說明（Source Attribution）</div>
            <ul style="margin:0 0 10px 18px; padding:0; font-size:0.78rem; color:#475569; line-height:1.65;">
                <li><b>官方量價與收盤報價</b>：<a href="https://www.twse.com.tw/" target="_blank" style="color:#2563eb;text-decoration:none;">臺灣證券交易所 (TWSE)</a>、<a href="https://www.tpex.org.tw/" target="_blank" style="color:#2563eb;text-decoration:none;">櫃買中心 (TPEx)</a>、Yahoo Finance（歷史 K 線與均線補充）</li>
                <li><b>借券餘額與借券賣出 (SBL)</b>：<a href="https://www.twse.com.tw/zh/trading/margin/twt72u.html" target="_blank" style="color:#2563eb;text-decoration:none;">證交所 TWT72U 借券餘額</a>、<a href="https://www.twse.com.tw/zh/trading/margin/twt93u.html" target="_blank" style="color:#2563eb;text-decoration:none;">TWT93U 上市借券賣出</a>、<a href="https://www.twse.com.tw/zh/trading/lending/t13sa710.html" target="_blank" style="color:#2563eb;text-decoration:none;">t13sa710 借券成交明細</a>、<a href="https://www.tpex.org.tw/zh-tw/mainboard/trading/margin-trading/sbl.html" target="_blank" style="color:#2563eb;text-decoration:none;">櫃買中心上櫃借券賣出</a></li>
                <li><b>券商分點、三大法人與融資融券</b>：<a href="https://djinfo.cathaysec.com.tw/" target="_blank" style="color:#2563eb;text-decoration:none;">嘉實資訊 (MoneyDJ) 多鏡像分點網（國泰 / 統一 / 凱基 / 康和等 6 站容錯）</a></li>
                <li><b>集保戶股權分散表 (TDCC)</b>：<a href="https://norway.twsthr.info/" target="_blank" style="color:#2563eb;text-decoration:none;">神秘金字塔（台灣集保結算所公開資料）</a>、<a href="https://histock.tw/stock/large.aspx" target="_blank" style="color:#2563eb;text-decoration:none;">HiStock 嗨投資（備援）</a></li>
                <li><b>即時財經新聞</b>：<a href="https://news.cnyes.com/" target="_blank" style="color:#2563eb;text-decoration:none;">鉅亨網 Anue</a>、<a href="https://news.google.com/" target="_blank" style="color:#2563eb;text-decoration:none;">Google News 財經 RSS</a></li>
            </ul>
            <div style="border-top:1px dashed #cbd5e1; padding-top:8px; font-size:0.76rem; color:#64748b; display:flex; justify-content:space-between; flex-wrap:wrap; gap:6px;">
                <span>🕒 報告產出時間：{generated_at}</span>
                <span>⚙️ 專案架構：TWSE Multi-Period Chip Agent（本報告僅供籌碼研究參考，不構成投資建議）</span>
            </div>
        </div>
    </div>

    <script>
        function openTab(tabId) {{
            document.querySelectorAll('.tab-btn').forEach(btn => btn.classList.remove('active'));
            document.querySelectorAll('.period-panel').forEach(p => p.classList.remove('active'));
            const btn = document.getElementById('btn-' + tabId);
            const panel = document.getElementById('panel-' + tabId);
            if (btn && panel) {{
                btn.classList.add('active');
                panel.classList.add('active');
            }}
        }}
    </script>
</body>
</html>
"""

class ChipReporter:
    def __init__(
        self,
        key_path: str,
        model_name: str = "gemini-2.5-flash",
        output_dir: str = "reports",
        db: Any = None,
        ai_policy: str = "cached",
    ):
        self.output_dir = output_dir
        self.model_name = model_name
        self.db = db
        self.ai_policy = ai_policy
        os.makedirs(output_dir, exist_ok=True)
        self.client = self._init_client(key_path) if ai_policy != "local" else None

    def _compute_data_hash(self, metrics: Dict[str, Any], mode: str) -> str:
        """計算核心量化數據指紋 (SHA-256)，確保數據未變動時 100% 命中 SQLite AI 快取 (0 Token)"""
        inst = metrics.get("institutional_summary", {}) or {}
        margin = metrics.get("margin_summary", {}) or {}
        sbl = metrics.get("sbl_summary", {}) or {}
        disp = metrics.get("dispersion_summary", {}) or {}
        prof = metrics.get("profile_summary", {}) or {}
        tech = metrics.get("technical_summary", {}) or {}
        smart = metrics.get("smart_brokers", {}) or {}
        w_metrics = metrics.get("windows_metrics", {}) or {}

        target_windows = [1, 5] if mode == "daily" else [1, 5, 20, 60, 120, 240]
        w_fp = {}
        for w in target_windows:
            wm = w_metrics.get(w, {})
            if wm:
                w_fp[w] = {
                    "vwap": round(float(wm.get("vwap_buy_cost", 0.0)), 2),
                    "b1": wm.get("top_buyers", [{}])[0].get("net_shares", 0) if wm.get("top_buyers") else 0,
                    "s1": wm.get("top_sellers", [{}])[0].get("net_shares", 0) if wm.get("top_sellers") else 0,
                }

        cb_h = metrics.get("cb_summary", {}) or {}
        etf_h = metrics.get("etf_rebalance_summary", {}) or {}
        etf_dist_h = etf_h.get("distortion") or {}
        ce_h = metrics.get("chip_events", {}) or {}
        cw_h = metrics.get("custom_broker_watch", {}) or {}
        wi_h = metrics.get("whale_intent", {}) or {}
        qf_h = metrics.get("quarterly_financials", {}) or {}
        dt_h = metrics.get("day_trade_summary", {}) or {}
        payload = {
            "stock_id": metrics.get("stock_id", ""),
            "trade_date": metrics.get("trade_date", ""),
            "mode": mode,
            "ref_price": round(float(metrics.get("reference_price", 0.0)), 2),
            "inst_net": inst.get("institutional_total_net", 0),
            "margin_date": margin.get("iso_date", ""),
            "margin_diff": margin.get("margin_diff", 0),
            "margin_diff_5d": margin.get("margin_diff_5d", 0),
            "short_repay_today": margin.get("short_repay_today", 0),
            "short_repay_5d": margin.get("short_repay_5d", 0),
            "short_margin_ratio": round(float(margin.get("short_margin_ratio", 0.0) or 0.0), 2),
            "sbl_date": sbl.get("iso_date", ""),
            "sbl_borrow_diff": sbl.get("sbl_borrow_diff", 0),
            "sbl_sell_diff": sbl.get("sbl_sell_diff", 0),
            "sbl_sell_today": sbl.get("sbl_sell_today", 0),
            "sbl_sell_5d_diff": sbl.get("sbl_sell_5d_diff", 0),
            "sbl_forensics_code": (sbl.get("deal_forensics") or {}).get("code", ""),
            "sbl_forensics_rate": (sbl.get("deal_forensics") or {}).get("weighted_fee_pct", 0),
            "dt_ratio": round(float(dt_h.get("day_trade_ratio", 0.0) or 0.0), 1),
            "cb_status": cb_h.get("status_code", ""),
            "cb_repay_5d": cb_h.get("short_repay_5d", 0),
            "cb_out_yi": cb_h.get("total_outstanding_yi", 0),
            "etf_in_win": bool(etf_h.get("is_in_rebalance_window")),
            "etf_distorted": bool(etf_dist_h.get("is_distorted")),
            "spo_guard": bool((ce_h.get("spo") or {}).get("is_sell_pressure_guard")),
            "cw_tone": cw_h.get("overall_tone", ""),
            "wi_detected": bool(wi_h.get("detected")),
            "wi_arch": wi_h.get("archetype", ""),
            "qf_q": qf_h.get("latest_quarter", ""),
            "qf_div": bool(qf_h.get("profit_divergence_warn")),
            "disp_date": disp.get("date", ""),
            "disp_conc": disp.get("concentration_ratio", 0.0),
            "ma5": round(float(tech.get("ma5", 0.0) or 0.0), 2),
            "vol_r": round(float(tech.get("vol_ratio_5", 0.0) or 0.0), 2),
            "swing_masters": [
                (s.get("broker_name"), s.get("role"), s.get("net_5d", 0), s.get("net_1d", 0))
                for s in smart.get("swing_masters", [])[:5]
            ],
            "hoarders": [
                (h.get("broker_name"), h.get("net_shares", 0))
                for h in smart.get("hoarders", [])[:3]
            ],
            "windows": w_fp,
            "news": [
                n.get("title", "")[:30]
                for n in (metrics.get("news_by_mode", {}).get(mode) or metrics.get("news_items") or [])[:5]
            ],
            "gov_net1": (metrics.get("gov_discretionary_summary", {}) or {}).get("gov_banks", {}).get("net_1d", 0),
            "disc_net5": (metrics.get("gov_discretionary_summary", {}) or {}).get("discretionary", {}).get("net_5d", 0),
        }
        if mode == "weekly":
            payload["poc"] = (prof.get("poc_low", 0.0), prof.get("poc_high", 0.0))

        raw_str = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(raw_str.encode("utf-8")).hexdigest()[:24]

    def _init_client(self, key_path: str) -> Optional[genai.Client]:
        # 1. 優先從環境變數讀取 (支援 GitHub Actions / 雲端部署)
        env_key = os.environ.get("GEMINI_API_KEY")
        if env_key and env_key.strip():
            try:
                return genai.Client(api_key=env_key.strip())
            except Exception as e:
                logger.error(f"透過環境變數 GEMINI_API_KEY 初始化 Gemini Client 失敗: {e}")

        # 2. 次要從本機設定路徑讀取
        if not key_path or not os.path.exists(key_path):
            logger.error(f"Gemini API Key 檔案不存在: {key_path}")
            return None
        try:
            with open(key_path, "r", encoding="utf-8") as f:
                key = f.read().strip()
            return genai.Client(api_key=key)
        except Exception as e:
            logger.error(f"初始化 Gemini Client 失敗: {e}")
            return None

    def _format_tags_html(self, tags: List[str]) -> str:
        html = ""
        rendered_types = set()
        for t in tags:
            if t == "隔日沖":
                if "daytrader" not in rendered_types:
                    html += '<span class="badge badge-daytrader">⚠️隔日沖</span>'
                    rendered_types.add("daytrader")
            elif t == "假外資/短線量化":
                if "fake_foreign" not in rendered_types:
                    html += '<span class="badge badge-fake-foreign">⚡短線假外資</span>'
                    rendered_types.add("fake_foreign")
            elif t in ["外資", "波段外資"]:
                if "foreign" not in rendered_types:
                    html += '<span class="badge badge-foreign">🏢波段外資</span>'
                    rendered_types.add("foreign")
            elif t == "官股":
                if "gov" not in rendered_types:
                    html += '<span class="badge badge-gov">🏛️官股</span>'
                    rendered_types.add("gov")
            elif "代操" in t:
                if "disc" not in rendered_types:
                    badge_title = "💼代操調節" if "調節" in t else ("💼認證代操" if "認證" in t else "💼代操鎖碼")
                    html += f'<span class="badge badge-disc">{badge_title}</span>'
                    rendered_types.add("disc")
            elif "新進純囤貨" in t or "🆕" in t:
                if "new_hoarder" not in rendered_types:
                    html += '<span class="badge badge-new-hoarder">🆕新進純囤貨</span>'
                    rendered_types.add("new_hoarder")
            elif "高檔收割警戒" in t:
                if "harvest" not in rendered_types:
                    html += '<span class="badge badge-harvest">🚨高檔收割警戒</span>'
                    rendered_types.add("harvest")
            elif "地緣" in t or "🏠" in t:
                if "geo" not in rendered_types:
                    html += '<span class="badge badge-geo">🏠地緣</span>'
                    rendered_types.add("geo")
            elif "囤貨" in t or "🔒" in t:
                if "hoarder" not in rendered_types:
                    html += '<span class="badge badge-hoarder">🔒長線囤貨</span>'
                    rendered_types.add("hoarder")
            elif "買底" in t:
                if "swing_buy" not in rendered_types:
                    html += '<span class="badge badge-swing-buy">🎯買底神手</span>'
                    rendered_types.add("swing_buy")
            elif "賣頂" in t:
                if "swing_sell" not in rendered_types:
                    html += '<span class="badge badge-swing-sell">🎯波段賣頂</span>'
                    rendered_types.add("swing_sell")
            elif "逃頂" in t or "了結" in t:
                if "swing_sell" not in rendered_types:
                    html += '<span class="badge badge-swing-sell">🎯高檔了結</span>'
                    rendered_types.add("swing_sell")
            elif "破線調節" in t:
                if "warn" not in rendered_types:
                    html += '<span class="badge badge-swing-warn">⚠️破線調節</span>'
                    rendered_types.add("warn")
            elif "波段倒貨" in t:
                if "warn" not in rendered_types:
                    html += '<span class="badge badge-swing-warn">⚠️波段倒貨</span>'
                    rendered_types.add("warn")
        return html

    def enhance_text_semantics(self, html_text: str, broker_names: List[str]) -> str:
        """
        利用 BeautifulSoup 遍歷文字節點，進行完全無害的台股視覺語意色彩高亮
        """
        soup = BeautifulSoup(html_text, "html.parser")
        
        # 整理常見分點名單 (依字元長度降序排序，並用單一正規表示式避免子字串重複包裹)
        sorted_brokers = [b for b in sorted(list(set(broker_names)), key=lambda x: len(x), reverse=True) if len(b) >= 2]
        broker_pattern = re.compile("|".join(re.escape(b) for b in sorted_brokers)) if sorted_brokers else None

        for node in list(soup.find_all(string=True)):
            if node.parent and node.parent.name in ['script', 'style', 'code', 'pre', 'span']:
                continue
            text = str(node)

            # 1. 價格點位高亮 (支援千分位與區間，例如: 1,050 元, 118.29 元, 114.5 ~ 116.6 元)
            text = re.sub(
                r'(\d[\d,]*(?:\.\d+)?(?:\s*~\s*\d[\d,]*(?:\.\d+)?)?\s*元)',
                r'<span class="price-pill">📌 \1</span>',
                text
            )

            # 2. 正負張數 (例如: +281 張, -15 張)；先消除「賣超 -123張」雙重負號（排除「買賣超 -29張」）
            text = re.sub(r'(?<!買)(賣超)\s*-(?=\d)', r'\1 ', text)
            text = re.sub(r'(\+\d+[\d,]*\s*張)', r'<span class="val-pos">\1</span>', text)
            text = re.sub(r'(-\d+[\d,]*\s*張)', r'<span class="val-neg">\1</span>', text)

            # 3. 正負百分比 (例如: +14.90%, -3.50%)
            text = re.sub(r'(\+\d+(?:\.\d+)?%)', r'<span class="val-pos">\1</span>', text)
            text = re.sub(r'(-\d+(?:\.\d+)?%)', r'<span class="val-neg">\1</span>', text)

            # 4. 券商分點名稱膠囊 (單一 pass 替換，防止「凱基-台北」與「凱基」重疊包裹)
            if broker_pattern:
                text = broker_pattern.sub(lambda m: f'<span class="broker-pill">🏢 {m.group(0)}</span>', text)

            # 5. 多空關鍵詞高亮 (加入否定前綴負向環視，避免「未突破」「不偏多」被誤標)
            text = re.sub(
                r'(?<!未)(?<!不)(?<!無)(?<!沒)(偏多|突破|站穩|多頭|鎖碼|吸籌)',
                r'<span class="bullish-tag">▲ \1</span>',
                text
            )
            text = re.sub(
                r'(?<!未)(?<!不)(?<!無)(?<!沒)(偏空|跌破|承壓|賣壓|套牢|派發|出貨)',
                r'<span class="bearish-tag">▼ \1</span>',
                text
            )

            # 6. 特殊警示標籤與神準主力標籤
            text = text.replace('隔日沖', '<span class="alert-pill">⚠️ 隔日沖</span>')
            text = text.replace('假外資', '<span class="badge badge-fake-foreign">⚡ 假外資</span>')
            text = text.replace('長線囤貨', '<span class="badge badge-hoarder">🔒 長線囤貨</span>')
            text = text.replace('認證代操', '<span class="badge badge-disc">💼 認證代操</span>')
            text = text.replace('代操鎖碼', '<span class="badge badge-disc">💼 代操鎖碼</span>')
            text = text.replace('代操席位', '<span class="badge badge-disc">💼 代操席位</span>')
            text = text.replace('買底神手', '<span class="badge badge-swing-buy">🎯 買底神手</span>')
            text = text.replace('波段賣頂', '<span class="badge badge-swing-sell">🎯 波段賣頂</span>')
            text = text.replace('高檔了結', '<span class="badge badge-swing-sell">🎯 高檔了結</span>')
            text = text.replace('破線調節', '<span class="badge badge-swing-warn">⚠️ 破線調節</span>')
            text = text.replace('波段倒貨', '<span class="badge badge-swing-warn">⚠️ 波段倒貨</span>')

            # 替換節點
            if text != str(node):
                new_node = BeautifulSoup(text, "html.parser")
                node.replace_with(new_node)

        return str(soup)

    def _build_kline_section(self, stock_id: str, kline_data: Optional[Dict[str, Any]]) -> str:
        """生成緊湊型 3 個月日 K 線圖與均線、成交量 (ECharts)"""
        if not kline_data or not kline_data.get("dates"):
            return """
            <div class="kline-card" style="text-align: center; color: var(--text-muted); padding: 20px;">
                📊 暫無近 3 個月日 K 線歷史行情數據
            </div>
            """

        dates = kline_data.get("dates", [])
        candles = kline_data.get("candles", [])
        volumes = kline_data.get("volumes", [])
        ma5 = kline_data.get("ma5", [])
        ma20 = kline_data.get("ma20", [])
        ma60 = kline_data.get("ma60", [])

        dates_json = json.dumps(dates)
        candles_json = json.dumps(candles)
        volumes_json = json.dumps(volumes)
        ma5_json = json.dumps(ma5)
        ma20_json = json.dumps(ma20)
        ma60_json = json.dumps(ma60)

        safe_id = re.sub(r"\W+", "_", str(stock_id))
        chart_id = f"kline_chart_{safe_id}"

        template = """
        <div class="kline-card">
            <div class="kline-header">
                <div class="kline-title">
                    <span>📈</span>
                    <span>【__STOCK_ID__】近 3 個月技術 K 線與均線成交量</span>
                    <span class="kline-tags">
                        <span class="k-tag k-ma5">● MA5</span>
                        <span class="k-tag k-ma20">● MA20(月線)</span>
                        <span class="k-tag k-ma60">● MA60(季線)</span>
                    </span>
                </div>
                <div class="kline-note">
                    紅漲 綠跌 ｜ 滾輪縮放 ｜ 移動游標查看逐日明細
                </div>
            </div>
            <div id="__CHART_ID__" style="width: 100%; height: 320px;">
                <noscript><div style="padding:40px 16px;text-align:center;color:#64748b;font-size:13px;">⚠️ 目前預覽環境已停用 JavaScript，請改用 Chrome / Safari 開啟網頁版以查看互動 K 線圖。</div></noscript>
            </div>
        </div>

        <script>
        (function initKlineChart(retryCount) {
            var chartDom = document.getElementById('__CHART_ID__');
            if (!chartDom) return;
            if (typeof echarts === 'undefined') {
                if ((retryCount || 0) < 15) {
                    setTimeout(function() { initKlineChart((retryCount || 0) + 1); }, 200);
                } else {
                    chartDom.innerHTML = '<div style="padding:40px 16px;text-align:center;color:#64748b;font-size:13px;">⚠️ 圖表元件載入受限（可能處於預覽沙盒或離線狀態），請改以瀏覽器開啟完整網頁檢視 K 線圖。</div>';
                }
                return;
            }
            var myChart = echarts.init(chartDom);

            var dates = __DATES_JSON__;
            var candles = __CANDLES_JSON__;
            var volumes = __VOLUMES_JSON__;
            var ma5 = __MA5_JSON__;
            var ma20 = __MA20_JSON__;
            var ma60 = __MA60_JSON__;

            var volData = volumes.map(function(val, idx) {
                var c = candles[idx];
                var isUp = c ? (c[1] >= c[0]) : true;
                return {
                    value: val,
                    itemStyle: {
                        color: isUp ? '#ef4444' : '#22c55e',
                        borderColor: isUp ? '#ef4444' : '#22c55e'
                    }
                };
            });

            var option = {
                animation: false,
                tooltip: {
                    trigger: 'axis',
                    axisPointer: {
                        type: 'cross',
                        link: [{ xAxisIndex: 'all' }],
                        label: { backgroundColor: '#334155' }
                    },
                    backgroundColor: 'rgba(15, 23, 42, 0.92)',
                    borderColor: '#334155',
                    textStyle: { color: '#ffffff', fontSize: 12 },
                    formatter: function(params) {
                        if (!params || !params.length) return '';
                        var idx = params[0].dataIndex;
                        var d = dates[idx];
                        var c = candles[idx];
                        if (!c) return '';
                        var o = c[0], cl = c[1], l = c[2], h = c[3];
                        var v = volumes[idx] || 0;
                        var prevCl = (idx > 0 && candles[idx - 1]) ? candles[idx - 1][1] : o;
                        var pct = prevCl > 0 ? ((cl - prevCl) / prevCl * 100).toFixed(2) : '0.00';
                        var isUp = cl >= prevCl;
                        var chgColor = isUp ? '#f87171' : '#4ade80';
                        var sign = isUp ? '+' : '';

                        var res = '<div style="font-weight:700; margin-bottom:4px; border-bottom:1px solid #475569; padding-bottom:3px;">' + d + '</div>';
                        res += '開盤: <b>' + o + '</b> ｜ 最高: <b>' + h + '</b><br/>';
                        res += '收盤: <b style="color:' + chgColor + '">' + cl + ' (' + sign + pct + '%)</b> ｜ 最低: <b>' + l + '</b><br/>';
                        res += '成交量: <b>' + v.toLocaleString() + ' 張</b><br/>';
                        
                        var v5 = (ma5[idx] !== null && ma5[idx] !== undefined) ? ma5[idx] : '-';
                        var v20 = (ma20[idx] !== null && ma20[idx] !== undefined) ? ma20[idx] : '-';
                        var v60 = (ma60[idx] !== null && ma60[idx] !== undefined) ? ma60[idx] : '-';
                        res += '<span style="color:#f59e0b">MA5: ' + v5 + '</span> ｜ <span style="color:#60a5fa">MA20: ' + v20 + '</span> ｜ <span style="color:#c084fc">MA60: ' + v60 + '</span>';
                        return res;
                    }
                },
                legend: {
                    data: ['日K', 'MA5', 'MA20', 'MA60'],
                    top: 0,
                    right: 15,
                    textStyle: { color: '#64748b', fontSize: 11 },
                    itemWidth: 14,
                    itemHeight: 8
                },
                grid: [
                    { left: 52, right: 20, top: 26, height: '56%' },
                    { left: 52, right: 20, top: '72%', height: '20%' }
                ],
                xAxis: [
                    {
                        type: 'category',
                        data: dates,
                        boundaryGap: true,
                        axisLine: { lineStyle: { color: '#cbd5e1' } },
                        splitLine: { show: false },
                        axisLabel: { show: false }
                    },
                    {
                        type: 'category',
                        gridIndex: 1,
                        data: dates,
                        boundaryGap: true,
                        axisLine: { lineStyle: { color: '#cbd5e1' } },
                        axisTick: { show: false },
                        splitLine: { show: false },
                        axisLabel: {
                            color: '#64748b',
                            fontSize: 10,
                            formatter: function(val) { return val.substring(5); }
                        }
                    }
                ],
                yAxis: [
                    {
                        scale: true,
                        splitArea: { show: true, areaStyle: { color: ['rgba(248,250,252,0.5)', 'rgba(255,255,255,0.2)'] } },
                        splitLine: { lineStyle: { color: '#f1f5f9' } },
                        axisLabel: { color: '#64748b', fontSize: 11 }
                    },
                    {
                        gridIndex: 1,
                        scale: true,
                        splitNumber: 2,
                        splitLine: { show: false },
                        axisLabel: {
                            color: '#64748b',
                            fontSize: 9,
                            formatter: function(val) {
                                return val >= 1000 ? (val / 1000).toFixed(0) + 'k' : val;
                            }
                        }
                    }
                ],
                dataZoom: [
                    {
                        type: 'inside',
                        xAxisIndex: [0, 1],
                        start: 0,
                        end: 100
                    }
                ],
                series: [
                    {
                        name: '日K',
                        type: 'candlestick',
                        data: candles,
                        itemStyle: {
                            color: '#ef4444',
                            color0: '#22c55e',
                            borderColor: '#ef4444',
                            borderColor0: '#22c55e'
                        }
                    },
                    {
                        name: 'MA5',
                        type: 'line',
                        data: ma5,
                        smooth: true,
                        showSymbol: false,
                        lineStyle: { width: 1.2, color: '#f59e0b' }
                    },
                    {
                        name: 'MA20',
                        type: 'line',
                        data: ma20,
                        smooth: true,
                        showSymbol: false,
                        lineStyle: { width: 1.2, color: '#2563eb' }
                    },
                    {
                        name: 'MA60',
                        type: 'line',
                        data: ma60,
                        smooth: true,
                        showSymbol: false,
                        lineStyle: { width: 1.2, color: '#9333ea' }
                    },
                    {
                        name: '成交量',
                        type: 'bar',
                        xAxisIndex: 1,
                        yAxisIndex: 1,
                        data: volData
                    }
                ]
            };

            myChart.setOption(option);
            window.addEventListener('resize', function() {
                myChart.resize();
            });
        })();
        </script>
        """

        return (
            template
            .replace("__STOCK_ID__", stock_id)
            .replace("__CHART_ID__", chart_id)
            .replace("__DATES_JSON__", dates_json)
            .replace("__CANDLES_JSON__", candles_json)
            .replace("__VOLUMES_JSON__", volumes_json)
            .replace("__MA5_JSON__", ma5_json)
            .replace("__MA20_JSON__", ma20_json)
            .replace("__MA60_JSON__", ma60_json)
        )

    def _build_dispersion_section(self, stock_id: str, dispersion_data: Optional[Dict[str, Any]]) -> str:
        """
        生成【集保股權巨細動態：主力大戶(>200張) ✕ 散戶(<200張) 6個月趨勢戰情室】
        含富邦風格 15 級距切換器（大戶 > 200/400/600/800/1000 × 散戶 < 10/50/100/200/400）、
        近 4 週 6 級距持股變化條與可展開歷週明細表。
        """
        if not dispersion_data or not dispersion_data.get("trend_chart"):
            return ""

        tc = dispersion_data.get("trend_chart", {})
        dates = tc.get("dates", [])
        if not dates:
            return ""

        safe_id = re.sub(r"\W+", "_", str(stock_id))
        chart_id = f"dispersion_chart_{safe_id}"

        o200_list = tc.get("over_200_pct", [])
        u10_list = tc.get("under_10_pct", [])
        prices_list = tc.get("prices", [])
        o200_cnt_list = tc.get("over_200_cnt", [])
        u10_cnt_list = tc.get("under_10_cnt", [])
        o400_cnt_list = tc.get("over_400_cnt", [])
        tot_h_list = tc.get("total_holders", [])
        tiers_pct_list = tc.get("tiers_pct", [])
        est_list = tc.get("count_is_estimated", [])

        hist_rows: List[Dict[str, Any]] = []
        tier_rows: List[Dict[str, Any]] = []
        for i in range(len(dates)):
            tp = tiers_pct_list[i] if i < len(tiers_pct_list) else []
            th = int(tot_h_list[i]) if i < len(tot_h_list) and tot_h_list[i] else 0
            o4c = int(o400_cnt_list[i]) if i < len(o400_cnt_list) and o400_cnt_list[i] else 0
            is_est = bool(est_list[i]) if i < len(est_list) else True
            tj = json.dumps({"pct": tp, "total_holders": th, "over_400_cnt": o4c, "est": is_est}) if (isinstance(tp, list) and len(tp) >= 15) else ""
            row = {
                "week_date": str(dates[i]),
                "over_200_ratio": float(o200_list[i]) if i < len(o200_list) and o200_list[i] is not None else 0.0,
                "under_10_ratio": float(u10_list[i]) if i < len(u10_list) and u10_list[i] is not None else 0.0,
                "over_200_count": int(o200_cnt_list[i]) if i < len(o200_cnt_list) and o200_cnt_list[i] is not None else 0,
                "under_10_count": int(u10_cnt_list[i]) if i < len(u10_cnt_list) and u10_cnt_list[i] is not None else 0,
                "total_holders": th,
                "over_400_cnt": o4c,
                "tiers_json": tj,
            }
            hist_rows.append(row)
            wp = float(prices_list[i]) if i < len(prices_list) and prices_list[i] is not None else None
            tier_rows.append(build_15tier_weekly_row(row, wp))

        disp_date = dispersion_data.get("date", "最新週")
        ref_price = compute_ref_price_from_series(prices_list)
        if not ref_price and dispersion_data.get("close_price"):
            try:
                ref_price = float(dispersion_data.get("close_price"))
            except Exception:
                ref_price = None
        tdcc_v2 = evaluate_tdcc_protection(hist_rows, ref_price=ref_price)
        init_big = int(tdcc_v2.get("major_threshold") or 200)
        init_small = int(tdcc_v2.get("retail_threshold") or 200)
        band_label = str(tdcc_v2.get("price_band_label") or "標準(>200/<200)")
        big_btns_html = "\n                        ".join(
            f'<button type="button" data-val="{k}" style="flex:1;border:1px solid {"#7dd3fc" if k == init_big else "#e2e8f0"};background:{"#e0f2fe" if k == init_big else "#fff"};color:{"#0284c7" if k == init_big else "#64748b"};padding:4px;border-radius:6px;font-size:0.78rem;font-weight:{"800" if k == init_big else "600"};cursor:pointer;">{k}</button>'
            for k in (50, 100, 200, 400, 600, 800, 1000)
        )
        small_btns_html = "\n                        ".join(
            f'<button type="button" data-val="{k}" style="flex:1;border:1px solid {"#7dd3fc" if k == init_small else "#e2e8f0"};background:{"#e0f2fe" if k == init_small else "#fff"};color:{"#0284c7" if k == init_small else "#64748b"};padding:4px;border-radius:6px;font-size:0.78rem;font-weight:{"800" if k == init_small else "600"};cursor:pointer;">{k}</button>'
            for k in (10, 50, 100, 200, 400)
        )

        o200_ratio = tdcc_v2["o200_ratio"] if tdcc_v2.get("available") else dispersion_data.get("over_200_ratio", 0.0)
        o200_diff = tdcc_v2["o200_1w"] if tdcc_v2.get("available") else dispersion_data.get("over_200_diff", 0.0)
        o200_cnt = tdcc_v2["o200_cnt"] if tdcc_v2.get("available") else dispersion_data.get("over_200_count", 0)
        o200_cnt_diff = tdcc_v2["o200_cnt_1w"] if tdcc_v2.get("available") else dispersion_data.get("over_200_count_diff", 0)
        avg_o200 = dispersion_data.get("avg_shares_over_200", 0.0)

        u200_ratio = tdcc_v2["u200_ratio"] if tdcc_v2.get("available") else round(max(0.0, 100.0 - float(o200_ratio or 0.0)), 2)
        u200_diff = tdcc_v2["u200_1w"] if tdcc_v2.get("available") else round(-float(o200_diff or 0.0), 2)
        u200_cnt = tdcc_v2["u200_cnt"] if tdcc_v2.get("available") else dispersion_data.get("under_10_count", 0)
        u200_cnt_diff = tdcc_v2["u200_cnt_1w"] if tdcc_v2.get("available") else dispersion_data.get("under_10_count_diff", 0)
        u200_4w = tdcc_v2["u200_4w"] if tdcc_v2.get("available") else 0.0

        if tdcc_v2.get("available"):
            cls_map = {
                "bull": "disp-banner-bull",
                "warn": "disp-banner-bear",
                "info": "disp-banner-bull",
                "neutral": "disp-banner-neutral",
            }
            banner_class = cls_map.get(tdcc_v2["banner_cls"], "disp-banner-neutral")
            banner_icon = tdcc_v2["banner_icon"]
            banner_title = tdcc_v2["banner_title"]
            banner_desc = tdcc_v2["banner_desc"]
        elif o200_diff >= 0.3 and u200_diff <= -0.2:
            banner_class = "disp-banner-bull"
            banner_icon = "🔥"
            banner_title = "【籌碼極度沉澱】大戶鎖碼 ✕ 散戶退場"
            banner_desc = f">200張主力大戶本週加碼 {o200_diff:+.2f}% ✕ <200張散戶浮額退場 {u200_diff:+.2f}%！籌碼向少數強手集中，多方波段底氣深厚。"
        elif o200_diff <= -0.3 and u200_diff >= 0.2:
            banner_class = "disp-banner-bear"
            banner_icon = "🚨"
            banner_title = "【警訊！高檔籌碼散戶化】大戶調節 ✕ 散戶接刀"
            banner_desc = f">200張主力大戶本週鬆動調節 {o200_diff:+.2f}% ✕ <200張散戶進場 {u200_diff:+.2f}%！嚴防主力掩護倒貨。"
        else:
            banner_class = "disp-banner-neutral"
            banner_icon = "🔄"
            banner_title = "【籌碼良性換手】主力平穩 ✕ 浮額有序整理"
            banner_desc = f">200張主力大戶變動 {o200_diff:+.2f}%，<200張散戶變動 {u200_diff:+.2f}%，籌碼結構維持常態箱型換手。"

        diff_o200_color = "#dc2626" if o200_diff >= 0 else "#16a34a"
        diff_u200_color = "#16a34a" if u200_diff <= 0 else "#dc2626"
        cnt_o200_color = "#2563eb" if o200_cnt_diff >= 0 else "#dc2626"
        cnt_u200_color = "#16a34a" if u200_cnt_diff <= 0 else "#dc2626"

        tier_rows_json = json.dumps(tier_rows, ensure_ascii=False).replace("</", "<\\/")
        deltas_json = json.dumps(tdcc_v2.get("tier_deltas_4w", []), ensure_ascii=False).replace("</", "<\\/")

        # 52 週全景真實數據序列 (>400張% × 總股東人數 × 週收盤價，零估算斷層)
        tc52 = dispersion_data.get("trend_chart_52w") or {}
        d52_list = tc52.get("dates") or []
        o4_52_list = tc52.get("over_400_pct") or []
        o1k_52_list = tc52.get("over_1000_pct") or []
        th_52_list = tc52.get("total_holders") or []
        o4c_52_list = tc52.get("over_400_cnt") or []
        p_52_list = tc52.get("prices") or []
        rows_52w: List[Dict[str, Any]] = []
        for idx52, d52 in enumerate(d52_list):
            o4_v = float(o4_52_list[idx52]) if idx52 < len(o4_52_list) and o4_52_list[idx52] is not None else 0.0
            if o4_v <= 0:
                continue
            rows_52w.append({
                "week_date": str(d52),
                "over_400_ratio": round(o4_v, 2),
                "over_1000_ratio": round(float(o1k_52_list[idx52]), 2) if idx52 < len(o1k_52_list) and o1k_52_list[idx52] is not None else 0.0,
                "total_holders": int(th_52_list[idx52]) if idx52 < len(th_52_list) and th_52_list[idx52] else 0,
                "over_400_count": int(o4c_52_list[idx52]) if idx52 < len(o4c_52_list) and o4c_52_list[idx52] else 0,
                "close_price": round(float(p_52_list[idx52]), 2) if idx52 < len(p_52_list) and p_52_list[idx52] else 0.0,
            })
        rows_52w.sort(key=lambda x: x["week_date"])
        rows_52w = rows_52w[-52:]
        lc_52w = evaluate_tdcc_52w_lifecycle(rows_52w, current_price=ref_price) if len(rows_52w) >= 13 else {"available": False}
        has_52w = len(rows_52w) >= 13
        default_view = "52w" if len(rows_52w) >= 30 else "26w"
        rows_52w_js = [
            {
                "d": r["week_date"],
                "o400": r["over_400_ratio"],
                "th": r["total_holders"],
                "p": r["close_price"] if r["close_price"] > 0 else None,
            }
            for r in rows_52w
        ]
        rows_52w_json = json.dumps(rows_52w_js, ensure_ascii=False).replace("</", "<\\/")

        lc_banner_html = ""
        if lc_52w.get("available"):
            lc_tone = str(lc_52w.get("lifecycle_tone") or "neutral")
            lc_style_map = {
                "bull": "background:#ecfdf5;border:1px solid #6ee7b7;color:#065f46;",
                "danger": "background:#fef2f2;border:1px solid #fca5a5;color:#991b1b;",
                "warn": "background:#fffbeb;border:1px solid #fcd34d;color:#92400e;",
                "neutral": "background:#f8fafc;border:1px solid #cbd5e1;color:#334155;",
            }
            ct_ok = bool(lc_52w.get("is_clean_trend"))
            ct_pill_st = (
                "background:#dcfce7;color:#166534;border:1px solid #86efac;"
                if ct_ok
                else "background:#f1f5f9;color:#475569;border:1px solid #cbd5e1;"
            )
            ct_pill = (
                f' <span style="display:inline-block;padding:1px 7px;border-radius:999px;font-size:0.74rem;font-weight:700;margin-left:6px;{ct_pill_st}">'
                f'{lc_52w.get("clean_trend_badge", "")}｜ER {float(lc_52w.get("er_12w") or 0):.2f}・r {float(lc_52w.get("mirror_corr_26w") or 0):+.2f}</span>'
            )
            v3_pill = (
                ' <span style="display:inline-block;padding:1px 7px;border-radius:999px;font-size:0.74rem;font-weight:700;margin-left:6px;background:#fef3c7;color:#92400e;border:1px solid #fcd34d;">'
                f'⚡ 低檔4W鏡像轉折（早於12W・等分點確認｜ER4W {float(lc_52w.get("er_4w") or 0):.2f}・前4W {float(lc_52w.get("o400_prev4w") or 0):+.2f}%）</span>'
                if lc_52w.get("is_v3_turn")
                else ""
            )
            lc_banner_html = (
                f'<div style="margin:6px 0 10px;padding:8px 12px;border-radius:10px;font-size:0.83rem;line-height:1.5;{lc_style_map.get(lc_tone, lc_style_map["neutral"])}">'
                f'<strong>🔭 52 週集保生命週期：{lc_52w["lifecycle_badge"]}</strong>（{lc_52w["weeks_count"]}W 真實序列）{ct_pill}{v3_pill}<br>{lc_52w["summary_desc"]}'
                f'</div>'
            )

        view_toggle_html = (
            f'<div style="display:flex;gap:6px;margin:8px 0 6px;flex-wrap:wrap;align-items:center;">'
            f'<span style="font-size:0.78rem;font-weight:700;color:#475569;">視角切換：</span>'
            f'<button type="button" id="dv_52w_{safe_id}" {"" if has_52w else "disabled "}style="border:1px solid {"#0284c7" if default_view == "52w" else "#cbd5e1"};background:{"#0284c7" if default_view == "52w" else "#fff"};color:{"#fff" if default_view == "52w" else "#334155"};padding:4px 10px;border-radius:16px;font-size:0.78rem;font-weight:700;cursor:{"pointer" if has_52w else "not-allowed"};opacity:{"1" if has_52w else "0.5"};">🔭 52 週全景（&gt;400張% × 總股東人數）</button>'
            f'<button type="button" id="dv_26w_{safe_id}" style="border:1px solid {"#0284c7" if default_view == "26w" else "#cbd5e1"};background:{"#0284c7" if default_view == "26w" else "#fff"};color:{"#fff" if default_view == "26w" else "#334155"};padding:4px 10px;border-radius:16px;font-size:0.78rem;font-weight:700;cursor:pointer;">🔍 近 26 週 15 級距細檢</button>'
            f'</div>'
        )

        return f"""
        <div class="disp-card" id="disp_card_{safe_id}">
            <div class="disp-header">
                <div class="disp-title">
                    <span>🏛️</span>
                    <span>集保股權巨細動態：主力大戶(&gt;{init_big}張) ✕ 散戶(&lt;{init_small}張) 趨勢戰情室（52W 全景／26W 15級距）</span>
                </div>
                <div style="font-size:0.84rem; color:var(--text-muted);">
                    基準週：<strong>{disp_date}</strong> ｜ ⚡ 等市值自動門檻：<strong>{band_label}</strong> ｜ 每週五盤後更新
                </div>
            </div>

            {lc_banner_html}
            {view_toggle_html}

            <!-- 1. 雙欄巨細數據對照卡 (隨級距切換即時更新) -->
            <div class="disp-grid">
                <div class="disp-col disp-col-major">
                    <div class="disp-col-title">
                        <span class="disp-major-title" id="dbig_t_{safe_id}">🔴 【主力大戶 (&gt;{init_big}張)】 高度鎖碼看板</span>
                        <span id="dbig_d_{safe_id}" style="font-size:0.82rem; font-weight:600; color:{diff_o200_color};">週增減 {o200_diff:+.2f}%</span>
                    </div>
                    <div class="disp-metrics-row">
                        <div class="disp-metric-item">
                            <span class="disp-m-label" id="dbig_ml_{safe_id}">持股比例</span>
                            <span class="disp-m-val" id="dbig_v_{safe_id}">{o200_ratio:.2f}%</span>
                        </div>
                        <div class="disp-metric-item">
                            <span class="disp-m-label">大戶人數 (週增減)</span>
                            <span class="disp-m-val" id="dbig_c_{safe_id}">{o200_cnt:,} <small style="font-size:0.75rem; color:{cnt_o200_color};">({o200_cnt_diff:+,})</small></span>
                        </div>
                        <div class="disp-metric-item">
                            <span class="disp-m-label">人均持股</span>
                            <span class="disp-m-val">{avg_o200:,.1f} <small style="font-size:0.75rem; color:#64748b;">張/人</small></span>
                        </div>
                    </div>
                </div>

                <div class="disp-col disp-col-retail">
                    <div class="disp-col-title">
                        <span class="disp-retail-title" id="dsm_t_{safe_id}">🟢 【散戶 (&lt;{init_small}張)】 浮額清洗看板</span>
                        <span id="dsm_d_{safe_id}" style="font-size:0.82rem; font-weight:600; color:{diff_u200_color};">週增減 {u200_diff:+.2f}%</span>
                    </div>
                    <div class="disp-metrics-row">
                        <div class="disp-metric-item">
                            <span class="disp-m-label" id="dsm_ml_{safe_id}">持股比例</span>
                            <span class="disp-m-val" id="dsm_v_{safe_id}">{u200_ratio:.2f}%</span>
                        </div>
                        <div class="disp-metric-item">
                            <span class="disp-m-label">散戶人數 (週增減)</span>
                            <span class="disp-m-val" id="dsm_c_{safe_id}">{u200_cnt:,} <small style="font-size:0.75rem; color:{cnt_u200_color};">({u200_cnt_diff:+,})</small></span>
                        </div>
                        <div class="disp-metric-item">
                            <span class="disp-m-label">近 4 週變化</span>
                            <span class="disp-m-val" id="dsm_w4_{safe_id}" style="color:{('#16a34a' if u200_4w <= 0 else '#dc2626')};">{u200_4w:+.2f}%</span>
                        </div>
                    </div>
                </div>
            </div>

            <!-- 1.5 富邦風格 15 級距互動切換器 + 近 4 週各級距持股變化 -->
            <div id="d26_panel_{safe_id}">
            <div style="margin:10px 0 6px; padding:8px 10px; background:#f8fafc; border:1px solid #e2e8f0; border-radius:10px;">
                <div style="display:flex; background:#e2e8f0; border-radius:18px; padding:2px; margin-bottom:7px; max-width:260px;">
                    <button type="button" id="dm_pct_{safe_id}" style="flex:1;border:none;background:#0284c7;color:#fff;padding:4px 8px;border-radius:16px;font-size:0.78rem;font-weight:700;cursor:pointer;">持股比例</button>
                    <button type="button" id="dm_cnt_{safe_id}" style="flex:1;border:none;background:transparent;color:#475569;padding:4px 8px;border-radius:16px;font-size:0.78rem;font-weight:700;cursor:pointer;">持股人數</button>
                </div>
                <div style="display:flex;align-items:center;gap:6px;margin-bottom:5px;flex-wrap:wrap;">
                    <span style="font-size:0.78rem;font-weight:700;color:#334155;min-width:48px;">大戶 &gt;</span>
                    <div id="dbig_btns_{safe_id}" style="display:flex;flex:1;gap:4px;min-width:220px;">
                        {big_btns_html}
                    </div>
                </div>
                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                    <span style="font-size:0.78rem;font-weight:700;color:#334155;min-width:48px;">散戶 &lt;</span>
                    <div id="dsm_btns_{safe_id}" style="display:flex;flex:1;gap:4px;min-width:220px;">
                        {small_btns_html}
                    </div>
                </div>
            </div>
            <div style="font-size:0.75rem;font-weight:700;color:#475569;margin:6px 0 4px;">🔍 近 4 週各級距持股變化（快速看出增減落在哪一區間）</div>
            <div id="ddelta_{safe_id}" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(92px,1fr));gap:6px;margin-bottom:8px;"></div>
            </div>

            <!-- 2. 趨勢圖 (52W 全景 / 26W 15級距雙視角) -->
            <div id="{chart_id}" style="width: 100%; height: 360px;"></div>

            <details style="margin-top:8px;">
                <summary style="cursor:pointer;font-size:0.82rem;font-weight:700;color:#334155;">📋 展開近 10 週各級距持股明細表</summary>
                <div style="overflow-x:auto;margin-top:6px;">
                    <table style="width:100%;border-collapse:collapse;font-size:0.8rem;">
                        <thead><tr style="background:#f1f5f9;color:#475569;">
                            <th style="padding:6px;text-align:left;">日期</th>
                            <th id="dth_b_{safe_id}" style="padding:6px;text-align:right;">大戶&gt;{init_big}(%)</th>
                            <th id="dth_bd_{safe_id}" style="padding:6px;text-align:right;">大戶增減</th>
                            <th id="dth_s_{safe_id}" style="padding:6px;text-align:right;">散戶&lt;{init_small}(%)</th>
                            <th id="dth_sd_{safe_id}" style="padding:6px;text-align:right;">散戶增減</th>
                            <th style="padding:6px;text-align:right;">收盤價</th>
                        </tr></thead>
                        <tbody id="dtbody_{safe_id}"></tbody>
                    </table>
                </div>
            </details>

            <!-- 3. 籌碼結構診斷條 -->
            <div class="disp-banner {banner_class}">
                <span>{banner_icon}</span>
                <div><strong>{banner_title}</strong>：{banner_desc}</div>
            </div>
        </div>

        <script>
        (function initDispersion_{safe_id}(retryCount) {{
            var chartDom = document.getElementById('{chart_id}');
            if (!chartDom) return;
            var ROWS = {tier_rows_json};
            var ROWS52 = {rows_52w_json};
            var DELTAS = {deltas_json};
            var BIG_START = {{ 50: 8, 100: 9, 200: 10, 400: 11, 600: 12, 800: 13, 1000: 14 }};
            var SMALL_END = {{ 10: 3, 50: 8, 100: 9, 200: 10, 400: 11 }};
            var viewMode = '{default_view}', curMode = 'pct', curBig = {init_big}, curSmall = {init_small}, myChart = null;

            function calcRow(item, mode, bigK, smallK) {{
                var bs = BIG_START[bigK] || 10, se = SMALL_END[smallK] || 10;
                var pct = item.pct || [], cnt = item.cnt || [];
                var bigV = 0, smallV = 0, bigEst = false, smallEst = false;
                if (mode === 'pct') {{
                    for (var i = bs; i < 15; i++) bigV += (pct[i] || 0);
                    for (var j = 0; j < se; j++) smallV += (pct[j] || 0);
                    bigV = Math.round(bigV * 100) / 100;
                    smallV = Math.round(smallV * 100) / 100;
                }} else if (cnt.length === 15) {{
                    for (var i2 = bs; i2 < 15; i2++) bigV += (cnt[i2] || 0);
                    for (var j2 = 0; j2 < se; j2++) smallV += (cnt[j2] || 0);
                }} else {{
                    if (bigK === 200 && item.o200c > 0) {{ bigV = item.o200c; bigEst = Boolean(item.est); }}
                    else if (bigK === 400 && item.o400c > 0) {{ bigV = item.o400c; }}
                    else if (bigK < 200 && item.o200c > 0) {{
                        var ps2 = 0, p2 = 0;
                        for (var i3a = bs; i3a < 15; i3a++) ps2 += (pct[i3a] || 0);
                        for (var i4a = 10; i4a < 15; i4a++) p2 += (pct[i4a] || 0);
                        bigV = p2 > 0 ? Math.round(item.o200c * (ps2 / p2)) : item.o200c;
                        bigEst = true;
                    }} else {{
                        var ps = 0, p4 = 0;
                        for (var i3 = bs; i3 < 15; i3++) ps += (pct[i3] || 0);
                        for (var i4 = 11; i4 < 15; i4++) p4 += (pct[i4] || 0);
                        bigV = (item.o400c > 0 && p4 > 0) ? Math.round(item.o400c * (ps / p4)) : 0;
                        bigEst = true;
                    }}
                    if (smallK === 10 && item.u10c > 0) {{ smallV = item.u10c; smallEst = Boolean(item.est); }}
                    else {{
                        var th = item.th || 0;
                        var nonBig = Math.max(0, th - (item.o200c || 0));
                        smallV = th > 0 ? Math.round(nonBig * (0.94 + (se / 11) * 0.06)) : 0;
                        smallEst = true;
                    }}
                }}
                return {{ d: item.d, p: item.p, big: bigV, small: smallV, bigEst: bigEst, smallEst: smallEst }};
            }}

            function renderDeltas() {{
                var el = document.getElementById('ddelta_{safe_id}');
                if (!el) return;
                if (!DELTAS.length) {{ el.innerHTML = '<div style="font-size:0.74rem;color:#94a3b8;">暫無 15 級距明細資料</div>'; return; }}
                el.innerHTML = DELTAS.map(function(it) {{
                    var c = it.delta_4w > 0 ? '#dc2626' : (it.delta_4w < 0 ? '#16a34a' : '#64748b');
                    var bg = it.delta_4w > 0 ? '#fef2f2' : (it.delta_4w < 0 ? '#ecfdf5' : '#f1f5f9');
                    return '<div style="background:' + bg + ';border-radius:7px;padding:5px 6px;text-align:center;">'
                        + '<div style="font-size:0.7rem;color:#475569;font-weight:600;">' + it.label + '</div>'
                        + '<div style="font-size:0.8rem;font-weight:800;color:' + c + ';">' + (it.delta_4w > 0 ? '+' : '') + it.delta_4w.toFixed(2) + '%</div>'
                        + '<div style="font-size:0.65rem;color:#64748b;">現 ' + it.now_pct.toFixed(1) + '%</div></div>';
                }}).join('');
            }}

            function syncBtns() {{
                var v52 = document.getElementById('dv_52w_{safe_id}');
                var v26 = document.getElementById('dv_26w_{safe_id}');
                if (v52 && v26) {{
                    v52.style.background = viewMode === '52w' ? '#0284c7' : '#fff';
                    v52.style.borderColor = viewMode === '52w' ? '#0284c7' : '#cbd5e1';
                    v52.style.color = viewMode === '52w' ? '#fff' : '#334155';
                    v26.style.background = viewMode === '26w' ? '#0284c7' : '#fff';
                    v26.style.borderColor = viewMode === '26w' ? '#0284c7' : '#cbd5e1';
                    v26.style.color = viewMode === '26w' ? '#fff' : '#334155';
                }}
                var bPct = document.getElementById('dm_pct_{safe_id}');
                var bCnt = document.getElementById('dm_cnt_{safe_id}');
                if (bPct && bCnt) {{
                    bPct.style.background = curMode === 'pct' ? '#0284c7' : 'transparent';
                    bPct.style.color = curMode === 'pct' ? '#fff' : '#475569';
                    bCnt.style.background = curMode === 'cnt' ? '#0284c7' : 'transparent';
                    bCnt.style.color = curMode === 'cnt' ? '#fff' : '#475569';
                }}
                document.querySelectorAll('#dbig_btns_{safe_id} button').forEach(function(b) {{
                    var act = Number(b.getAttribute('data-val')) === curBig;
                    b.style.background = act ? '#e0f2fe' : '#fff';
                    b.style.borderColor = act ? '#7dd3fc' : '#e2e8f0';
                    b.style.color = act ? '#0284c7' : '#64748b';
                    b.style.fontWeight = act ? '800' : '600';
                }});
                document.querySelectorAll('#dsm_btns_{safe_id} button').forEach(function(b) {{
                    var act = Number(b.getAttribute('data-val')) === curSmall;
                    b.style.background = act ? '#e0f2fe' : '#fff';
                    b.style.borderColor = act ? '#7dd3fc' : '#e2e8f0';
                    b.style.color = act ? '#0284c7' : '#64748b';
                    b.style.fontWeight = act ? '800' : '600';
                }});
            }}

            function renderAll() {{
                var p26 = document.getElementById('d26_panel_{safe_id}');
                if (viewMode === '52w' && ROWS52.length >= 13) {{
                    if (p26) p26.style.display = 'none';
                    document.getElementById('dth_b_{safe_id}').textContent = '>400張(%)';
                    document.getElementById('dth_bd_{safe_id}').textContent = '週增減(%)';
                    document.getElementById('dth_s_{safe_id}').textContent = '總股東人數';
                    document.getElementById('dth_sd_{safe_id}').textContent = '人數增減';
                    var s52 = Math.max(0, ROWS52.length - 12), th52 = '';
                    for (var m = ROWS52.length - 1; m >= s52; m--) {{
                        var rC = ROWS52[m], rP = m > 0 ? ROWS52[m - 1] : rC;
                        var bd5 = rC.o400 - rP.o400, hd5 = (rC.th || 0) - (rP.th || 0);
                        th52 += '<tr style="border-top:1px solid #f1f5f9;">'
                            + '<td style="padding:5px 6px;">' + rC.d.slice(2).replace(/-/g, '/') + '</td>'
                            + '<td style="padding:5px 6px;text-align:right;"><b>' + rC.o400.toFixed(2) + '</b></td>'
                            + '<td style="padding:5px 6px;text-align:right;color:' + (bd5 > 0 ? '#dc2626' : (bd5 < 0 ? '#16a34a' : '#64748b')) + '">' + (m === 0 ? '—' : (bd5 > 0 ? '+' : '') + bd5.toFixed(2)) + '</td>'
                            + '<td style="padding:5px 6px;text-align:right;"><b>' + (rC.th || 0).toLocaleString() + '</b></td>'
                            + '<td style="padding:5px 6px;text-align:right;color:' + (hd5 > 0 ? '#dc2626' : (hd5 < 0 ? '#16a34a' : '#64748b')) + '">' + (m === 0 ? '—' : (hd5 > 0 ? '+' : '') + hd5.toLocaleString()) + '</td>'
                            + '<td style="padding:5px 6px;text-align:right;">' + (rC.p ? rC.p : '—') + '</td></tr>';
                    }}
                    document.getElementById('dtbody_{safe_id}').innerHTML = th52;
                    if (typeof echarts === 'undefined') {{
                        if ((retryCount || 0) < 15) {{
                            setTimeout(function() {{ initDispersion_{safe_id}((retryCount || 0) + 1); }}, 200);
                        }}
                        return;
                    }}
                    if (!myChart) {{
                        myChart = echarts.init(chartDom);
                        window.addEventListener('resize', function() {{ myChart && myChart.resize(); }});
                    }}
                    myChart.setOption({{
                        backgroundColor: 'transparent',
                        animationDuration: 350,
                        tooltip: {{ trigger: 'axis', backgroundColor: 'rgba(15, 23, 42, 0.94)', borderColor: '#334155', textStyle: {{ color: '#f8fafc', fontSize: 12 }} }},
                        legend: {{ data: ['>400張大戶(%)', '總股東人數(人)', '週收盤價'], top: 0, textStyle: {{ color: '#475569', fontSize: 12 }} }},
                        grid: {{ left: '5%', right: '6%', bottom: '6%', top: '16%', containLabel: true }},
                        xAxis: {{ type: 'category', data: ROWS52.map(function(r) {{ return r.d.slice(2).replace(/-/g, '/'); }}), axisLine: {{ lineStyle: {{ color: '#cbd5e1' }} }}, axisLabel: {{ color: '#64748b', fontSize: 10 }} }},
                        yAxis: [
                            {{ type: 'value', name: '>400張(%)', scale: true, position: 'left', axisLabel: {{ color: '#dc2626' }}, axisLine: {{ show: true, lineStyle: {{ color: '#dc2626' }} }}, splitLine: {{ lineStyle: {{ color: '#f1f5f9' }} }} }},
                            {{ type: 'value', name: '總股東數', scale: true, position: 'right', axisLabel: {{ color: '#0284c7' }}, axisLine: {{ show: true, lineStyle: {{ color: '#0284c7' }} }}, splitLine: {{ show: false }} }},
                            {{ type: 'value', name: '收盤價', scale: true, show: false }}
                        ],
                        series: [
                            {{ name: '>400張大戶(%)', type: 'line', yAxisIndex: 0, smooth: true, symbol: 'none', lineStyle: {{ width: 2.6, color: '#dc2626' }}, itemStyle: {{ color: '#dc2626' }}, data: ROWS52.map(function(r) {{ return r.o400; }}) }},
                            {{ name: '總股東人數(人)', type: 'line', yAxisIndex: 1, smooth: true, symbol: 'none', lineStyle: {{ width: 2.2, color: '#0284c7', type: 'dashed' }}, itemStyle: {{ color: '#0284c7' }}, data: ROWS52.map(function(r) {{ return r.th || null; }}) }},
                            {{ name: '週收盤價', type: 'line', yAxisIndex: 2, smooth: true, symbol: 'none', lineStyle: {{ width: 2, color: '#475569', type: 'dotted' }}, itemStyle: {{ color: '#475569' }}, data: ROWS52.map(function(r) {{ return r.p; }}) }}
                        ]
                    }}, true);
                    return;
                }}
                if (p26) p26.style.display = '';
                var rowsPct = ROWS.map(function(r) {{ return calcRow(r, 'pct', curBig, curSmall); }});
                var rowsCnt = ROWS.map(function(r) {{ return calcRow(r, 'cnt', curBig, curSmall); }});
                var active = curMode === 'pct' ? rowsPct : rowsCnt;
                var bt = document.getElementById('dbig_t_{safe_id}');
                var st = document.getElementById('dsm_t_{safe_id}');
                if (bt) bt.textContent = '🔴 【主力大戶 (>' + curBig + '張)】 鎖碼看板';
                if (st) st.textContent = '🟢 【散戶 (<' + curSmall + '張)】 浮額看板';
                var bml = document.getElementById('dbig_ml_{safe_id}');
                var sml = document.getElementById('dsm_ml_{safe_id}');
                if (bml) bml.textContent = curMode === 'pct' ? '持股比例' : '目前人數';
                if (sml) sml.textContent = curMode === 'pct' ? '持股比例' : '目前人數';

                if (rowsPct.length) {{
                    var lp = rowsPct[rowsPct.length - 1], pp = rowsPct.length >= 2 ? rowsPct[rowsPct.length - 2] : lp;
                    var w4p = rowsPct.length >= 5 ? rowsPct[rowsPct.length - 5] : rowsPct[0];
                    var lc = rowsCnt[rowsCnt.length - 1], pc = rowsCnt.length >= 2 ? rowsCnt[rowsCnt.length - 2] : lc;
                    var w4c = rowsCnt.length >= 5 ? rowsCnt[rowsCnt.length - 5] : rowsCnt[0];
                    var b1 = curMode === 'pct' ? (lp.big - pp.big) : (lc.big - pc.big);
                    var s1 = curMode === 'pct' ? (lp.small - pp.small) : (lc.small - pc.small);
                    var s4 = curMode === 'pct' ? (lp.small - w4p.small) : (lc.small - w4c.small);
                    var fV = function(v) {{ return curMode === 'pct' ? v.toFixed(2) + '%' : Math.round(v).toLocaleString() + ' 人'; }};
                    var fD = function(v) {{ return (v > 0 ? '+' : '') + (curMode === 'pct' ? v.toFixed(2) + '%' : Math.round(v).toLocaleString() + '人'); }};
                    document.getElementById('dbig_d_{safe_id}').innerHTML = '週增減 <span style="color:' + (b1 >= 0 ? '#dc2626' : '#16a34a') + '">' + fD(b1) + '</span>';
                    document.getElementById('dbig_v_{safe_id}').textContent = fV(curMode === 'pct' ? lp.big : lc.big);
                    document.getElementById('dbig_c_{safe_id}').innerHTML = lc.big.toLocaleString() + ' <small style="font-size:0.75rem;color:' + ((lc.big - pc.big) >= 0 ? '#2563eb' : '#dc2626') + '">(' + ((lc.big - pc.big) >= 0 ? '+' : '') + (lc.big - pc.big).toLocaleString() + ')</small>';
                    document.getElementById('dsm_d_{safe_id}').innerHTML = '週增減 <span style="color:' + (s1 <= 0 ? '#16a34a' : '#dc2626') + '">' + fD(s1) + '</span>';
                    document.getElementById('dsm_v_{safe_id}').textContent = fV(curMode === 'pct' ? lp.small : lc.small);
                    document.getElementById('dsm_c_{safe_id}').innerHTML = lc.small.toLocaleString() + ' <small style="font-size:0.75rem;color:' + ((lc.small - pc.small) > 0 ? '#dc2626' : '#16a34a') + '">(' + ((lc.small - pc.small) >= 0 ? '+' : '') + (lc.small - pc.small).toLocaleString() + ')</small>';
                    document.getElementById('dsm_w4_{safe_id}').innerHTML = '<span style="color:' + (s4 <= 0 ? '#16a34a' : '#dc2626') + '">' + fD(s4) + '</span>';
                }}

                // Table (last 10 weeks)
                var uL = curMode === 'pct' ? '(%)' : '(人)';
                document.getElementById('dth_b_{safe_id}').textContent = '大戶>' + curBig + uL;
                document.getElementById('dth_bd_{safe_id}').textContent = '大戶增減' + uL;
                document.getElementById('dth_s_{safe_id}').textContent = '散戶<' + curSmall + uL;
                document.getElementById('dth_sd_{safe_id}').textContent = '散戶增減' + uL;
                var estTag = '<sup style="color:#d97706;font-weight:700;margin-left:2px;">估</sup>';
                var startI = Math.max(0, active.length - 10), thtml = '';
                for (var k = active.length - 1; k >= startI; k--) {{
                    var cRow = active[k], pRow = k > 0 ? active[k - 1] : cRow;
                    var bd = cRow.big - pRow.big, sd = cRow.small - pRow.small;
                    var fv = function(v) {{ return curMode === 'pct' ? v.toFixed(2) : Math.round(v).toLocaleString(); }};
                    var fd = function(v) {{ return (v > 0 ? '+' : '') + (curMode === 'pct' ? v.toFixed(2) : Math.round(v).toLocaleString()); }};
                    thtml += '<tr style="border-top:1px solid #f1f5f9;">'
                        + '<td style="padding:5px 6px;">' + cRow.d.slice(5) + '</td>'
                        + '<td style="padding:5px 6px;text-align:right;"><b>' + fv(cRow.big) + '</b>' + (curMode === 'cnt' && cRow.bigEst ? estTag : '') + '</td>'
                        + '<td style="padding:5px 6px;text-align:right;color:' + (bd > 0 ? '#dc2626' : (bd < 0 ? '#16a34a' : '#64748b')) + '">' + (k === 0 ? '—' : fd(bd)) + '</td>'
                        + '<td style="padding:5px 6px;text-align:right;"><b>' + fv(cRow.small) + '</b>' + (curMode === 'cnt' && cRow.smallEst ? estTag : '') + '</td>'
                        + '<td style="padding:5px 6px;text-align:right;color:' + (sd > 0 ? '#dc2626' : (sd < 0 ? '#16a34a' : '#64748b')) + '">' + (k === 0 ? '—' : fd(sd)) + '</td>'
                        + '<td style="padding:5px 6px;text-align:right;">' + (cRow.p ? cRow.p : '—') + '</td></tr>';
                }}
                document.getElementById('dtbody_{safe_id}').innerHTML = thtml;

                if (typeof echarts === 'undefined') {{
                    if ((retryCount || 0) < 15) {{
                        setTimeout(function() {{ initDispersion_{safe_id}((retryCount || 0) + 1); }}, 200);
                    }} else {{
                        chartDom.innerHTML = '<div style="padding:40px 16px;text-align:center;color:#64748b;font-size:13px;">⚠️ 圖表元件載入受限，請改以瀏覽器開啟完整網頁檢視趨勢圖。</div>';
                    }}
                    return;
                }}
                if (!myChart) {{
                    myChart = echarts.init(chartDom);
                    window.addEventListener('resize', function() {{ myChart && myChart.resize(); }});
                }}
                var bN = '>' + curBig + '張大戶' + (curMode === 'pct' ? '(%)' : '(人)');
                var sN = '<' + curSmall + '張散戶' + (curMode === 'pct' ? '(%)' : '(人)');
                myChart.setOption({{
                    backgroundColor: 'transparent',
                    animationDuration: 350,
                    tooltip: {{ trigger: 'axis', backgroundColor: 'rgba(15, 23, 42, 0.94)', borderColor: '#334155', textStyle: {{ color: '#f8fafc', fontSize: 12 }} }},
                    legend: {{ data: [bN, sN, '週收盤價'], top: 0, textStyle: {{ color: '#475569', fontSize: 12 }} }},
                    grid: {{ left: '5%', right: '5%', bottom: '6%', top: '16%', containLabel: true }},
                    xAxis: {{ type: 'category', data: active.map(function(r) {{ return r.d; }}), axisLine: {{ lineStyle: {{ color: '#cbd5e1' }} }}, axisLabel: {{ color: '#64748b', fontSize: 11 }} }},
                    yAxis: [
                        {{ type: 'value', name: curMode === 'pct' ? '大戶(%)' : '大戶(人)', scale: true, position: 'left', axisLabel: {{ color: '#dc2626' }}, axisLine: {{ show: true, lineStyle: {{ color: '#dc2626' }} }}, splitLine: {{ lineStyle: {{ color: '#f1f5f9' }} }} }},
                        {{ type: 'value', name: curMode === 'pct' ? '散戶(%)' : '散戶(人)', scale: true, position: 'right', axisLabel: {{ color: '#16a34a' }}, axisLine: {{ show: true, lineStyle: {{ color: '#16a34a' }} }}, splitLine: {{ show: false }} }},
                        {{ type: 'value', name: '收盤價', scale: true, show: false }}
                    ],
                    series: [
                        {{ name: bN, type: 'line', yAxisIndex: 0, smooth: true, symbol: 'circle', symbolSize: 5, lineStyle: {{ width: 2.6, color: '#dc2626' }}, itemStyle: {{ color: '#dc2626' }}, data: active.map(function(r) {{ return r.big; }}) }},
                        {{ name: sN, type: 'line', yAxisIndex: 1, smooth: true, symbol: 'rect', symbolSize: 5, lineStyle: {{ width: 2.2, color: '#16a34a', type: 'dashed' }}, itemStyle: {{ color: '#16a34a' }}, data: active.map(function(r) {{ return r.small; }}) }},
                        {{ name: '週收盤價', type: 'line', yAxisIndex: 2, smooth: true, symbol: 'none', lineStyle: {{ width: 2, color: '#2563eb', type: 'dashed' }}, itemStyle: {{ color: '#2563eb' }}, data: active.map(function(r) {{ return r.p; }}) }}
                    ]
                }}, true);
            }}

            var _b52 = document.getElementById('dv_52w_{safe_id}');
            var _b26 = document.getElementById('dv_26w_{safe_id}');
            if (_b52) _b52.onclick = function() {{ if (ROWS52.length < 13) return; viewMode = '52w'; syncBtns(); renderAll(); }};
            if (_b26) _b26.onclick = function() {{ viewMode = '26w'; syncBtns(); renderAll(); }};
            document.getElementById('dm_pct_{safe_id}').onclick = function() {{ curMode = 'pct'; syncBtns(); renderAll(); }};
            document.getElementById('dm_cnt_{safe_id}').onclick = function() {{ curMode = 'cnt'; syncBtns(); renderAll(); }};
            document.querySelectorAll('#dbig_btns_{safe_id} button').forEach(function(b) {{
                b.onclick = function() {{ curBig = Number(b.getAttribute('data-val')); syncBtns(); renderAll(); }};
            }});
            document.querySelectorAll('#dsm_btns_{safe_id} button').forEach(function(b) {{
                b.onclick = function() {{ curSmall = Number(b.getAttribute('data-val')); syncBtns(); renderAll(); }};
            }});
            renderDeltas();
            syncBtns();
            renderAll();
        }})();
        </script>
        """

    def _build_tag_badges(self, tags: List[str]) -> str:
        return self._format_tags_html(tags)

    def _generate_fallback_markdown(self, metrics: Dict[str, Any], mode: str = "daily") -> str:
        stock_id = metrics.get("stock_id", "")
        stock_name = metrics.get("stock_name", "")
        stock_label = f"{stock_id} {stock_name}" if stock_name and stock_name != stock_id else stock_id
        trade_date = metrics.get("trade_date", "")
        ref_price = metrics.get("reference_price", 0.0)
        ref_p_str = fmt_price(ref_price)
        inst = metrics.get("institutional_summary", {})
        margin = metrics.get("margin_summary", {})
        sbl = metrics.get("sbl_summary", {})
        disp = metrics.get("dispersion_summary", {})
        prof = metrics.get("profile_summary", {})
        w_metrics = metrics.get("windows_metrics", {})
        derived = metrics.get("derived_signals") or derive_signals(metrics, merge_thresholds(None))

        m1 = w_metrics.get(1, {})
        m5 = w_metrics.get(5, {})
        m20 = w_metrics.get(20, {})
        m60 = w_metrics.get(60, {})

        f_net = inst.get("foreign_buy_net", 0)
        t_net = inst.get("investment_trust_net", 0)
        d_net = inst.get("dealer_net", 0)
        total_net = inst.get("institutional_total_net", 0)
        m_diff = margin.get("margin_diff", 0)
        m_bal = margin.get("margin_balance", 0)
        sm_ratio = margin.get("short_margin_ratio", 0.0)

        smart_b = metrics.get("smart_brokers", {})
        hoarders_list = smart_b.get("hoarders", [])
        swing_list = smart_b.get("swing_masters", [])
        h_str = ", ".join([f"{h['broker_name']}({h['period']}日淨買{h['net_shares']:,}張, 純度{h['purity']:.1f}%)" for h in hoarders_list[:3]]) or "無明顯單一囤貨分點"
        s_str = "；".join([f"**{s['broker_name']}**（{s['role']}：{s.get('plain_summary') or s.get('desc', '')}）" for s in swing_list[:3]]) or "無極端轉折動作"

        gov_disc = metrics.get("gov_discretionary_summary", {}) or {}
        gov_b = gov_disc.get("gov_banks", {}) or {}
        disc_b = gov_disc.get("discretionary", {}) or {}

        news_items = (metrics.get("news_by_mode", {}).get(mode) or metrics.get("news_items") or [])[:5]
        res_info = (metrics.get("resonance_by_mode", {}).get(mode) or metrics.get("chip_news_resonance") or {})
        res_line = f"{res_info.get('label', '消息與籌碼中性驗證')} — {res_info.get('desc', '')}" if res_info else "以關鍵分點實際進出為核心依據。"
        if news_items:
            news_md_lines = "\n".join(
                [
                    f"  {n.get('rank', idx)}. **[{n.get('scope', '')}｜{n.get('sentiment', '')}]** {n.get('title', '')} *({n.get('source', '')} {n.get('pub_date', '')})*"
                    for idx, n in enumerate(news_items, 1)
                ]
            )
        else:
            news_md_lines = "  * 近期無重大異常財經消息，維持常態追蹤。"

        if mode == "daily":
            vwap_1 = m1.get("vwap_buy_cost", ref_price)
            bias_1 = m1.get("bias_pct", 0.0)
            vwap_5 = m5.get("vwap_buy_cost", ref_price)
            bias_5 = m5.get("bias_pct", 0.0)
            buyers_1 = ", ".join([b["broker_name"] for b in m1.get("top_buyers", [])[:3]]) or "無"
            sellers_1 = ", ".join([s["broker_name"] for s in m1.get("top_sellers", [])[:3]]) or "無"
            flags_1 = "; ".join(m1.get("behavior_flags", [])) if m1.get("behavior_flags") else "短線籌碼無異常集中"

            inst_attitude = derived["inst"]["desc"]
            sediment_desc = derived["sediment"]["desc"]
            vol_info = derived["volume"]
            ma_info = derived["ma"]

            tech = metrics.get("technical_summary", {})
            ign = derived.get("ignition") or {}
            ign_suffix = f" **{ign['label']}**：{ign['desc']}" if ign.get("code", "none") != "none" else ""
            tech_line = (
                f"* **技術面均線與量能**：5MA {fmt_price(tech.get('ma5', 0))} 元 ｜ "
                f"20MA {fmt_price(tech.get('ma20', 0))} 元 ｜ "
                f"60MA {fmt_price(tech.get('ma60', 0))} 元 ｜ "
                f"成交放量比 {vol_info['text']}。{ma_info['desc']}。{ign_suffix}"
            )

            # 動態取得隔日沖分點名稱（僅採真正隔日沖/當沖標籤，排除外資量化）
            dt_names = []
            for w_check in (1, 5):
                for b in w_metrics.get(w_check, {}).get("top_buyers", [])[:5]:
                    if any(t in b.get("tags", []) for t in ("隔日沖", "短線當沖")):
                        if b["broker_name"] not in dt_names:
                            dt_names.append(b["broker_name"])
            dt_target_str = f"隔日沖席位（如 {'、'.join(dt_names[:2])}）" if dt_names else "前日短線買盤"

            etf_reb = metrics.get("etf_rebalance_summary", {}) or {}
            etf_fb_line = (
                f"\n* **📅 ETF 換股／權重調整窗口**：{etf_reb.get('summary_text', '')}（留意投信規則性換股買賣壓對短線價格的干擾）。"
                if etf_reb.get("is_in_rebalance_window") else ""
            )
            ce_fb = metrics.get("chip_events", {}) or {}
            spo_fb = ce_fb.get("spo") or {}
            spo_fb_line = (
                f"\n* **💸 現金增資(SPO)上市提醒**：{spo_fb.get('summary_text', '')}"
                + (f"（{spo_fb['reason']}）" if spo_fb.get("reason") else "")
                if spo_fb.get("has_active_spo") else ""
            )
            cb_sum = metrics.get("cb_summary", {}) or {}
            cb_fb_line = (
                f"\n* **📌 可轉債(CB)籌碼狀態**：{cb_sum.get('tag', '')} — {cb_sum.get('summary_text', '')}"
                if cb_sum.get("has_active_cb") else ""
            )
            cw_fb = metrics.get("custom_broker_watch", {}) or {}
            cw_alerts = cw_fb.get("alerts") or []
            cw_fb_line = (
                "\n* **👁️ 專屬關鍵分點異動提醒**："
                + cw_fb.get("overall_action_summary", "")
                + "".join(
                    f"\n  * **{a['broker_name']}**（{a['role']}｜1D {a['net_1d']:+,} / 5D {a['net_5d']:+,}張）：{a['action']}"
                    for a in cw_alerts[:4]
                )
                if cw_alerts else ""
            )
            wi_fb = metrics.get("whale_intent", {}) or {}
            wi_fb_line = (
                f"\n* **🚗 大戶意圖偵測**：**{wi_fb.get('badge', '')}** — {wi_fb.get('prompt_summary', '')}"
                if wi_fb.get("detected") else ""
            )
            sbl_f_fb = sbl.get("deal_forensics") or {}
            sbl_f_fb_line = (
                f"\n* **🔎 大筆借券成交明細透視 (t13sa710)**：**{sbl_f_fb.get('label', '')}** — {sbl_f_fb.get('interpretation', '')}（建議：{sbl_f_fb.get('action_advice', '')}）"
                if sbl_f_fb.get("available") else ""
            )
            qf_fb = metrics.get("quarterly_financials", {}) or {}
            qf_fb_line = (
                f"\n* **📊 季報毛利／營益／EPS（事實）**：{qf_fb.get('compact_text', '')}"
                + (f" — **{qf_fb.get('tag', '')}** {qf_fb.get('alert_text', '')}" if qf_fb.get("tag") else "")
                if qf_fb.get("available") else ""
            )
            bull_facts: List[str] = []
            bear_facts: List[str] = []
            if total_net > 0:
                bull_facts.append(f"三大法人合計買超 {total_net:+,} 張")
            elif total_net < 0:
                bear_facts.append(f"三大法人合計賣超 {abs(total_net):,} 張")
            etf_dist_fb = etf_reb.get("distortion") or {}
            m_lim_fb = max(50, int((tech.get("volume") or 0) * 0.02))
            if m_diff < 0 and abs(m_diff) >= m_lim_fb:
                bull_facts.append(f"融資減 {abs(m_diff):,} 張（籌碼趨穩）")
            elif m_diff >= m_lim_fb:
                bear_facts.append(f"融資增 {m_diff:+,} 張（留意浮額）")
            if qf_fb.get("available"):
                if qf_fb.get("profit_divergence_warn"):
                    bear_facts.append(f"季報防雷：{qf_fb.get('alert_text', qf_fb.get('compact_text', ''))}")
                elif qf_fb.get("three_rates_improving"):
                    bull_facts.append(f"季報三率改善（{qf_fb.get('compact_text', '')}）")
            if cb_sum.get("has_active_cb") and cb_sum.get("status_code") in ("arbitrage_pressure", "new_cb_underwater"):
                bear_facts.append(f"CB 壓盤風險：{cb_sum.get('tag', '')}")
            if etf_dist_fb.get("is_distorted"):
                bear_facts.append(f"ETF 換股被動買盤失真（{etf_dist_fb.get('reason', '嚴禁誤判主力鎖碼')}）")
            elif etf_reb.get("is_in_rebalance_window"):
                bear_facts.append("正值 ETF 換股過渡窗，留意機械式波動")
            if spo_fb.get("is_sell_pressure_guard") or etf_dist_fb.get("is_spo_arb"):
                bear_facts.append("現增股折價上市賣壓／鎖價警戒")
            if dt_names:
                bear_facts.append(f"隔日沖席位介入（{'、'.join(dt_names[:2])}）")
            if ref_price > 0 and vwap_5 > 0 and ref_price < vwap_5:
                scen_b_line = f"現價已低於 5 日加權均價 **{fmt_price(vwap_5)} 元**，該價位已轉為上方短線反壓；未帶量站回前宜偏保守防守。"
            else:
                scen_b_line = f"以 5 日加權均價 **{fmt_price(vwap_5)} 元** 作為即時防守支撐生命線。若回測不破且量能萎縮，為短線多單安全防守點。"
            bull_debate_txt = "；".join(bull_facts) if bull_facts else "短線缺乏顯著多方量化共鳴"
            bear_debate_txt = "；".join(bear_facts) if bear_facts else "目前未觸發 CB／現增／毛利背離等重大反證"
            debate_verdict = (
                "空方反證具實體殺傷力，嚴守防守價勿追高"
                if len(bear_facts) > len(bull_facts)
                else ("多方證據略占優，但仍須尊重反證嚴設停損" if bull_facts else "多空證據均衡，維持區間觀察")
            )

            return f"""# 【{stock_label}】籌碼主力當日戰術快報

**分析日期**：{trade_date} ｜ **{derived['price_label']}**：{ref_p_str} 元

---

### 一、當日多空動態與三大法人態度
* **法人進出總覽**：外資 {f_net:+,} 張、投信 {t_net:+,} 張、自營商 {d_net:+,} 張，合計淨買賣超 {total_net:+,} 張。整體判定為：**{inst_attitude}**。{etf_fb_line}
* **🏛️ 八大官股與國家隊/代操動態**：
  * **八大官股態度**：{gov_b.get('action_label', '⚪ 官股中性')}（今日 {gov_b.get('net_1d', 0):+,} 張、近5日累計 {gov_b.get('net_5d', 0):+,} 張）。{gov_b.get('action_desc', '')}
  * **委外代操席位**：{disc_b.get('action_label', '⚪ 代操中性')}（今日 {disc_b.get('net_1d', 0):+,} 張、近5日累計 {disc_b.get('net_5d', 0):+,} 張、近20日累計 {disc_b.get('net_20d', 0):+,} 張）。{disc_b.get('action_desc', '')}
* **散戶資券消長**：融資單日增減 {m_diff:+,} 張（融資餘額 {m_bal:,} 張，券資比 {sm_ratio:.2f}%）。{sediment_desc}。{spo_fb_line}{cb_fb_line}{sbl_f_fb_line}{qf_fb_line}{cw_fb_line}{wi_fb_line}
{tech_line}
* **消息面 ✕ 籌碼面交叉印證**：**{res_line}**

---

### 二、隔日沖主力與關鍵分點監控
* **當日買超前三券商**：{buyers_1}
* **當日賣超前三券商**：{sellers_1}
* **極短線量化特徵**：{flags_1}
* **關鍵主力動態（1 年期歷史波段回測認證）**：
  * **🔒 長線囤貨大戶**：{h_str}
  * **🎯 波段神算高手**：{s_str}
* **短線成本位階**：
  * **1 日主力成本 (VWAP)**：{fmt_price(vwap_1)} 元 (現價乖離 {bias_1:+.2f}%)
  * **5 日主力成本 (VWAP)**：{fmt_price(vwap_5)} 元 (現價乖離 {bias_5:+.2f}%)
* **當日權威財經焦點 (MoneyDJ ✕ 鉅亨網 Top 5)**：
{news_md_lines}

---

### 🥊 多空強制辯論（客觀事實 vs 致命反證）
* **🔴 多方最強論點（客觀事實）**：{bull_debate_txt}
* **🟢 空方最致命反證（客觀事實）**：{bear_debate_txt}
* **⚖️ 勝出結論（AI／量化推論）**：{debate_verdict}

---

### 三、明日早盤實戰操盤劇本
1. **情境 A（早盤跳空開高 > 1.5%）**：
   * 需提防{dt_target_str}之獲利了結賣壓。若 9:30 前爆量卻無法守穩當日開盤價，切勿追價，宜逢高減碼。
2. **情境 B（平盤或小幅震盪回檔）**：
   * {scen_b_line}
3. **情境 C（帶量破位下跌）**：
   * 若有效跌破 1 日與 5 日成本帶且法人持續賣超，短線多單應嚴格執行停損退場。
"""

        else:  # weekly
            poc_l = prof.get("poc_low", 0.0)
            poc_h = prof.get("poc_high", 0.0)
            poc_ratio = prof.get("poc_volume_ratio", 0.0)
            c_ratio = disp.get("concentration_ratio", 0.0)
            c_diff = disp.get("concentration_diff", 0.0)
            maj_ratio = disp.get("major_holder_ratio", 0.0)

            vwap_20 = m20.get("vwap_buy_cost", ref_price)
            vwap_60 = m60.get("vwap_buy_cost", ref_price)
            etf_reb = metrics.get("etf_rebalance_summary", {}) or {}
            etf_fb_line = (
                f"\n* **📅 ETF 換股／權重調整窗口**：{etf_reb.get('summary_text', '')}（留意被動調權重與主動換股過渡期影響）。"
                if etf_reb.get("is_in_rebalance_window") else ""
            )
            cb_sum = metrics.get("cb_summary", {}) or {}
            cb_fb_line = (
                f"\n* **📌 可轉債(CB)籌碼狀態**：{cb_sum.get('tag', '')} — {cb_sum.get('summary_text', '')}"
                if cb_sum.get("has_active_cb") else ""
            )
            cw_fb = metrics.get("custom_broker_watch", {}) or {}
            cw_alerts = cw_fb.get("alerts") or []
            cw_fb_line = (
                "\n* **👁️ 專屬關鍵分點異動提醒**："
                + cw_fb.get("overall_action_summary", "")
                + "".join(
                    f"\n  * **{a['broker_name']}**（{a['role']}｜1D {a['net_1d']:+,} / 5D {a['net_5d']:+,}張）：{a['action']}"
                    for a in cw_alerts[:4]
                )
                if cw_alerts else ""
            )
            wi_fb = metrics.get("whale_intent", {}) or {}
            wi_fb_line = (
                f"\n* **🚗 大戶意圖偵測**：**{wi_fb.get('badge', '')}** — {wi_fb.get('prompt_summary', '')}"
                if wi_fb.get("detected") else ""
            )
            sbl_f_fb = sbl.get("deal_forensics") or {}
            sbl_f_fb_line = (
                f"\n* **🔎 大筆借券成交明細透視 (t13sa710)**：**{sbl_f_fb.get('label', '')}** — {sbl_f_fb.get('interpretation', '')}（建議：{sbl_f_fb.get('action_advice', '')}）"
                if sbl_f_fb.get("available") else ""
            )

            return f"""# 【{stock_label}】多維度籌碼主力意圖戰略週報

**分析週基準日**：{trade_date} ｜ **{derived['price_label']}**：{ref_p_str} 元 ｜ **產業**：{prof.get('sector', '台股')}

---

### 一、集保大戶週趨勢與籌碼沉澱驗證
* **集保戶股權分散動態**：{(f"最新一週籌碼集中度為 **{c_ratio:.2f}%** (週增減 **{c_diff:+.2f}%**)，千張大戶持股比 **{maj_ratio:.2f}%**。" if (disp and (c_ratio > 0 or maj_ratio > 0)) else "⚠️ 本週集保股權分散資料暫缺，請待官方更新後再確認。")}
* **籌碼沉澱結構判讀**：{(('大戶籌碼持續集中，籌碼向強手沉澱，中長線架構健康' if c_diff >= 0 else '大戶持股比例微幅下滑，需留意部分籌碼分散至散戶端') if (disp and (c_ratio > 0 or maj_ratio > 0)) else '⚠️ 資料暫缺，無法判定大戶集中趨勢')}。
* **🏛️ 八大官股與國家隊/代操波段動態**：
  * **八大官股態度**：{gov_b.get('action_label', '⚪ 官股中性')}（近5日累計 {gov_b.get('net_5d', 0):+,} 張、近20日累計 {gov_b.get('net_20d', 0):+,} 張）。{gov_b.get('action_desc', '')}
  * **委外代操席位**：{disc_b.get('action_label', '⚪ 代操中性')}（近5日累計 {disc_b.get('net_5d', 0):+,} 張、近20日累計 {disc_b.get('net_20d', 0):+,} 張）。{disc_b.get('action_desc', '')}
* **融資對沖格局**：當前融資餘額為 {m_bal:,} 張（單日增減 {m_diff:+,} 張），{derived['sediment']['desc']}。{etf_fb_line}{cb_fb_line}{sbl_f_fb_line}{cw_fb_line}{wi_fb_line}

---

### 二、多週期主力成本帶與 60 日籌碼密集峰 (POC) 交叉盤整
* **60 日籌碼密集換手箱型 (POC)**：{(f"核心成交價區間為 **{poc_l:.1f} ~ {poc_h:.1f} 元** (佔近 60 日成交量 {poc_ratio:.1f}%)。" if (poc_l > 0 and poc_h > 0) else "⚠️ 60 日籌碼密集峰 (POC) 資料暫缺，請改以 20MA / 60MA 作為防守基準。")}
* **關鍵支撐位階**：
  * **波段第一道防線**：20 日主力加權成本 (VWAP) **{fmt_price(vwap_20)} 元**。
  * **波段核心防守帶**：{(f"60 日籌碼密集箱型下緣 **{poc_l:.1f} 元** 與 60 日 VWAP **{fmt_price(vwap_60)} 元**。" if poc_l > 0 else f"60 日均線/VWAP **{fmt_price(vwap_60)} 元**（POC 暫缺）。")}
* **當前位階評判**：{('⚠️ POC 密集區資料暫缺，請先參考均線架構' if (poc_l <= 0 or poc_h <= 0) else ('現價已站穩 60 日密集換手區之上，密集區全數轉化為強力防守支撐底座' if ref_price >= poc_h else ('現價低於密集換手箱型區，上方存在解套套牢賣壓' if ref_price <= poc_l else '現價正於 60 日密集換手箱型內部進行激烈洗盤換手')))}。

---

### 三、關鍵券商波段建倉與權威財經消息交叉驗證
* **關鍵神準主力分點（1 年期歷史波段回測認證）**：
  * **🔒 長線囤貨大戶**：{h_str}
  * **🎯 波段神算高手**：{s_str}
* **技術面與均線結構**：{derived['ma']['desc']}，成交量為 5 日均量之 {derived['volume']['text']}。{(derived.get('ignition') or {}).get('alert_text', '')}
* **消息面 ✕ 籌碼面交叉印證**：**{res_line}**
* **本週五大權威財經焦點 (MoneyDJ ✕ 鉅亨網 ✕ 工商/經濟 Top 5)**：
{news_md_lines}

---

### 四、下週戰略操盤指引與關鍵防守點位
* **波段多空態勢**：{derived['ma']['desc']}，結合籌碼密集峰位階進行攻守佈局。
* **波段關鍵防守點 (破位停損點)**：{(f"**{poc_l:.1f} 元**。若週線收盤跌破此箱型下緣，波段多單宜啟動停損機制。" if poc_l > 0 else f"暫以 **20MA ({fmt_price((metrics.get('technical_signals') or {}).get('ma20'))} 元)** 為防守點（POC 資料暫缺）。")}
* **突破加碼點**：{(f"帶量突破並站穩 **{poc_h:.1f} 元** (或前高)，為籌碼沉澱完畢、新一輪主升波啟動之加碼訊號。" if poc_h > 0 else "POC 資料暫缺，待帶量突破近 20 日高點再評估加碼。")}
"""

    def _build_smart_brokers_section(self, smart_brokers: Dict[str, Any]) -> str:
        hoarders = smart_brokers.get("hoarders", [])
        swing_masters = smart_brokers.get("swing_masters", [])

        # 1. 長線囤貨大戶列表
        if hoarders:
            h_items = ""
            for h in hoarders:
                cont_tag = '<span style="color:#2563eb;font-weight:600;font-size:0.78rem;">● 跨週期持續鎖碼</span>' if h.get("continuous") else '<span style="color:#64748b;font-size:0.78rem;">● 獨立波段囤貨</span>'
                purity_val = h.get("purity", 0.0)
                purity_color = "#dc2626" if purity_val >= 80 else "#2563eb"
                is_d = h.get("is_discretionary", False) or "代操" in str(h.get("badge", ""))
                disc_badge = '<span class="badge badge-disc" style="margin-left:4px;">💼代操鎖碼</span>' if is_d else ''
                geo_badge_h = f'<span class="badge badge-geo" style="margin-left:4px;">🏠地緣({h.get("geo_city", "")})</span>' if h.get("is_geo") else ''
                if h.get("badge") == "💼代操鎖碼":
                    role_badge_h = '<span class="badge badge-disc">💼代操鎖碼</span>'
                elif h.get("badge") == "🆕新進純囤貨":
                    role_badge_h = '<span class="badge badge-new-hoarder">🆕新進純囤貨</span>'
                else:
                    role_badge_h = '<span class="badge badge-hoarder">🔒長線囤貨</span>'
                cost_str = ""
                if h.get("est_cost", 0) > 0:
                    cdiff = h.get("cost_diff_pct", 0.0)
                    cost_str = f" ｜ 估算均價 <strong>{h['est_cost']:.2f} 元</strong> (現價 {cdiff:+.1f}%)"
                h_items += f"""
                <div class="sb-item">
                    <div class="sb-item-header">
                        <div class="sb-item-name">
                            <span>🏢 {h.get('broker_name')}</span>
                            {role_badge_h}
                            {disc_badge if h.get("badge") != "💼代操鎖碼" else ""}
                            {geo_badge_h}
                        </div>
                        <div style="font-size:0.85rem;font-weight:700;color:{purity_color};">
                            純度 {purity_val:.1f}%
                        </div>
                    </div>
                    <div class="sb-item-desc">
                        {h.get('period')}日淨買入 <strong>+{h.get('net_shares', 0):,} 張</strong> (佔比 <strong>{h.get('ratio', 0):.2f}%</strong>){cost_str} ｜ {cont_tag}
                    </div>
                </div>
                """
        else:
            h_items = """
            <div class="sb-empty">
                🔍 近 120~240 日未見極高純度鎖碼之單一特定分點，籌碼主要由多家常態券商平均持有。
            </div>
            """

        # 2. 波段神算高手列表 (優先呈現 1 年期歷史波段回測認證高手)
        if swing_masters:
            s_items = ""
            for s in swing_masters:
                is_sd = s.get("is_discretionary", False)
                disc_badge_s = '<span class="badge badge-disc" style="margin-left:4px;">💼代操席位</span>' if is_sd else ''
                geo_badge_s = f'<span class="badge badge-geo" style="margin-left:4px;">🏠地緣({s.get("geo_city", "")})</span>' if s.get("is_geo") else ''
                harvest_badge_s = '<span class="badge badge-harvest" style="margin-left:4px;">🚨高檔收割警戒</span>' if s.get("harvest_alert") else ''
                role_str = s.get("role", "")
                if role_str == "🎯波段賣頂神手":
                    role_badge = '<span class="badge badge-swing-sell">🎯波段賣頂神手 (🚨本波出貨)</span>'
                    action_color = "#dc2626"
                elif role_str == "🎯歷史賣頂高手":
                    role_badge = '<span class="badge badge-swing-sell">🎯歷史賣頂高手 (常駐監控)</span>'
                    action_color = "#c2410c"
                elif role_str == "🎯歷史買底神手":
                    role_badge = '<span class="badge badge-swing-buy">🎯歷史買底神手 (🔥本波抄底)</span>'
                    action_color = "#2563eb"
                elif role_str == "🎯歷史抄底高手":
                    role_badge = '<span class="badge badge-swing-buy">🎯歷史抄底高手 (常駐監控)</span>'
                    action_color = "#7e22ce"
                elif role_str == "🎯買底神手":
                    role_badge = '<span class="badge badge-swing-buy">🎯買底神手</span>'
                    action_color = "#7e22ce"
                elif "賣頂" in role_str:
                    role_badge = '<span class="badge badge-swing-sell">🎯波段賣頂</span>'
                    action_color = "#dc2626"
                elif "破線調節" in role_str:
                    role_badge = '<span class="badge badge-swing-warn">⚠️破線調節</span>'
                    action_color = "#b91c1c"
                elif "波段倒貨" in role_str:
                    role_badge = '<span class="badge badge-swing-warn">⚠️波段倒貨</span>'
                    action_color = "#b91c1c"
                else:
                    role_badge = '<span class="badge badge-swing-sell">🎯高檔了結</span>'
                    action_color = "#c2410c"

                val_display = s.get("val_display") or (
                    f"較均價正乖離 +{s.get('bias_pct', 0.0):.1f}%"
                    if "買底" in role_str
                    else f"{s.get('period')}日賣超佔比 {s.get('ratio', 0.0):.1f}%"
                )

                s_items += f"""
                <div class="sb-item">
                    <div class="sb-item-header">
                        <div class="sb-item-name">
                            <span>🏢 {s.get('broker_name')}</span>
                            {role_badge}
                            {disc_badge_s}
                            {geo_badge_s}
                            {harvest_badge_s}
                        </div>
                        <div style="font-size:0.85rem;font-weight:700;color:{action_color};">
                            {val_display}
                        </div>
                    </div>
                    <div class="sb-item-desc">
                        {s.get('desc')}
                    </div>
                </div>
                """
        else:
            s_items = """
            <div class="sb-empty">
                🔍 當前未偵測到極端偏離之波段轉折動作，分點進出維持常態波段換手節奏。
            </div>
            """

        return f"""
        <div class="section-card">
            <div class="section-title">🌟 關鍵核心主力分點動態雷達 (長線囤貨大戶 ✕ 1年歷史認證波段高手)</div>
            <div class="smart-brokers-grid">
                <div class="sb-column">
                    <div class="sb-col-title">
                        <span>🔒 長線囤貨大戶 (中長期鎖碼底氣)</span>
                        <span style="font-size:0.8rem;color:var(--text-muted);font-weight:normal;">120~240日囤貨純度高</span>
                    </div>
                    <div class="sb-list">
                        {h_items}
                    </div>
                </div>
                <div class="sb-column">
                    <div class="sb-col-title">
                        <span>🎯 波段神算高手 (1年期逐日帳本回測認證)</span>
                        <span style="font-size:0.8rem;color:var(--text-muted);font-weight:normal;">歷史波段轉折勝率 ✕ 本波最新動態</span>
                    </div>
                    <div class="sb-list">
                        {s_items}
                    </div>
                </div>
            </div>
        </div>
        """

    @staticmethod
    def _get_news_sort_key(item: Dict[str, Any]) -> str:
        raw = str(item.get("pub_date") or item.get("published_at") or "")
        m = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:\s+(\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?", raw)
        if m:
            y = m.group(1)
            mo = f"{int(m.group(2)):02d}"
            d = f"{int(m.group(3)):02d}"
            h = f"{int(m.group(4)):02d}" if m.group(4) else "00"
            mi = f"{int(m.group(5)):02d}" if m.group(5) else "00"
            s = f"{int(m.group(6)):02d}" if m.group(6) else "00"
            return f"{y}-{mo}-{d} {h}:{mi}:{s}"
        m2 = re.search(r"(\d{1,2})[-/](\d{1,2})(?:\s+(\d{1,2}):(\d{1,2}))?", raw)
        if m2:
            mo = f"{int(m2.group(1)):02d}"
            d = f"{int(m2.group(2)):02d}"
            h = f"{int(m2.group(3)):02d}" if m2.group(3) else "00"
            mi = f"{int(m2.group(4)):02d}" if m2.group(4) else "00"
            return f"9999-{mo}-{d} {h}:{mi}:00"
        return raw

    def _build_chip_events_section(self, metrics: Dict[str, Any]) -> str:
        """Render the unified 3-in-1 '⚡ 籌碼干擾事件雷達（ETF 換股 × 現增上市 × CB）' dashboard card."""
        import html as _html_mod
        ce = metrics.get("chip_events") or {}
        etf_sec = ce.get("etf") or metrics.get("etf_rebalance_summary") or {}
        spo = ce.get("spo") or {}
        cb = ce.get("cb") or metrics.get("cb_summary") or {}

        # Sub-card 1: ETF membership / inclusion / exclusion / distortion
        held = etf_sec.get("held_by_etfs") or []
        changes = etf_sec.get("changes") or []
        dist = etf_sec.get("distortion") or {}
        active_wins = etf_sec.get("active_rebalance_etfs") or []
        etf_cls = "ce-subcard danger" if dist.get("is_distorted") else (
            "ce-subcard info" if any(c.get("action") == "added" for c in changes) else (
                "ce-subcard warn" if active_wins else "ce-subcard"
            )
        )
        etf_lines: List[str] = []
        if dist.get("is_distorted"):
            etf_lines.append(
                f'<div><span class="ce-pill ce-pill-danger">⚠️ ETF換股失真</span></div>'
                f'<div style="color:#b91c1c;font-size:0.78rem;margin-top:2px;">{_html_mod.escape(str(dist.get("reason") or ""))}</div>'
            )
        for ch in changes[:3]:
            act = ch.get("action")
            p_cls = "ce-pill-info" if act == "added" else ("ce-pill-danger" if act == "removed" else "ce-pill-neutral")
            src_txt = _html_mod.escape(str(ch.get("source") or "快照確認"))
            eff_txt = _html_mod.escape(str(ch.get("effective_date") or ""))
            eff_sfx = f"・{eff_txt}生效" if eff_txt else ""
            etf_lines.append(
                f'<div><span class="ce-pill {p_cls}">{_html_mod.escape(ch["etf_code"])} {_html_mod.escape(ch["label"])}</span>'
                f'<small style="color:#475569;">[{src_txt}]{eff_sfx}</small></div>'
            )
        if active_wins:
            win_str = "、".join(f"{_html_mod.escape(str(a['code']))}({_html_mod.escape(str(a.get('window_desc') or ''))})" for a in active_wins[:2])
            etf_lines.append(f'<div style="color:#92400e;font-size:0.78rem;margin-top:3px;">換股窗：{win_str}</div>')
        if held:
            held_pills = " ".join(
                f'<span class="ce-pill ce-pill-neutral">{_html_mod.escape(str(e["code"]))} {float(e.get("weight") or 0):.1f}%</span>'
                for e in held[:5]
            )
            etf_lines.append(f'<div style="margin-top:4px;">{held_pills}</div>')
        elif not etf_lines:
            etf_lines.append('<div style="color:#16a34a;font-weight:700;">✅ 非主要被動ETF成分股（無干擾）</div>')

        # Sub-card 2: SPO (現金增資) & new share listing sell-pressure
        spo_cls = "ce-subcard danger" if spo.get("is_sell_pressure_guard") else ("ce-subcard warn" if spo.get("has_active_spo") else "ce-subcard")
        if spo.get("has_active_spo"):
            disc = spo.get("discount_pct")
            disc_txt = f"（現價折溢價 {disc:+.1f}%）" if disc is not None else ""
            td = spo.get("trading_days_to_listing")
            td_txt = "今日撥券上市" if td == 0 else (f"上市後 T+{abs(td)} 消化" if td is not None and td < 0 else f"倒數 {td} 交易日")
            guard_html = (
                '<div style="margin-top:3px;"><span class="ce-pill ce-pill-danger">🚨 賣壓窗降級保護</span>'
                f'<small style="color:#b91c1c;">{_html_mod.escape(str(spo.get("reason") or ""))}</small></div>'
                if spo.get("is_sell_pressure_guard") else ""
            )
            spo_body = (
                f'<div><span class="ce-pill {"ce-pill-danger" if spo.get("is_sell_pressure_guard") else "ce-pill-warn"}">'
                f'{_html_mod.escape(str(spo.get("phase_label") or "現增進行中"))}</span></div>'
                f'<div style="margin-top:3px;">承銷價 <strong>{spo.get("offer_price"):g} 元</strong>{disc_txt}</div>'
                f'<div style="font-size:0.78rem;color:#475569;">申購：{spo.get("sub_start") or "—"}～{spo.get("sub_end") or "—"}｜抽籤：{spo.get("draw_date") or "—"}</div>'
                f'<div style="font-size:0.78rem;color:#0f172a;"><strong>撥券上市：{spo.get("listing_date") or "—"}</strong>（{td_txt}・{int(spo.get("public_lots") or 0):,}張）</div>'
                f'{guard_html}'
            )
        else:
            spo_body = '<div style="color:#16a34a;font-weight:700;">✅ 近期無現金增資上市賣壓</div>'

        # Sub-card 3: CB (可轉債)
        cb_code = str(cb.get("status_code") or "")
        cb_cls = "ce-subcard danger" if cb_code == "arbitrage_pressure" else ("ce-subcard info" if cb_code == "put_catalyst" else "ce-subcard")
        if cb.get("has_active_cb"):
            cb_p_cls = "ce-pill-danger" if cb_code == "arbitrage_pressure" else ("ce-pill-bull" if cb_code == "put_catalyst" else "ce-pill-neutral")
            cb_body = (
                f'<div><span class="ce-pill {cb_p_cls}">{_html_mod.escape(str(cb.get("tag") or "有流通CB"))}</span></div>'
                f'<div style="font-size:0.8rem;color:#334155;margin-top:3px;">{_html_mod.escape(str(cb.get("summary_text") or ""))}</div>'
            )
        else:
            cb_body = '<div style="color:#16a34a;font-weight:700;">✅ 無流通可轉債（無CB套利干擾）</div>'

        has_flag = bool(ce.get("has_any_alert") or cb_code == "arbitrage_pressure")
        badge_head = (
            '<span class="ce-pill ce-pill-danger" style="margin-left:auto;">⚠️ 偵測到籌碼干擾事件</span>'
            if has_flag
            else '<span class="ce-pill ce-pill-bull" style="margin-left:auto;">✅ 目前無重大制度性干擾</span>'
        )
        return f"""
        <div class="section-card" style="padding:18px 22px;">
            <div class="section-title" style="font-size:1.06rem;margin-bottom:12px;">
                <span>⚡ 籌碼干擾事件雷達（ETF 換股 × 現增上市 × CB）</span>
                {badge_head}
            </div>
            <div class="chip-events-grid">
                <div class="{etf_cls}">
                    <div style="font-weight:800;color:#0f172a;margin-bottom:6px;">📅 ETF 成分股與換股</div>
                    {''.join(etf_lines)}
                </div>
                <div class="{spo_cls}">
                    <div style="font-weight:800;color:#0f172a;margin-bottom:6px;">💸 現金增資（SPO）與上市賣壓</div>
                    {spo_body}
                </div>
                <div class="{cb_cls}">
                    <div style="font-weight:800;color:#0f172a;margin-bottom:6px;">🎫 可轉債（CB）狀態</div>
                    {cb_body}
                </div>
            </div>
        </div>
        """

    def _build_whale_intent_section(self, metrics: Dict[str, Any]) -> str:
        """Render the 4-piece '🚗 大戶意圖與搭便車偵測卡' only when an archetype triggers."""
        wi = metrics.get("whale_intent") or {}
        if not wi.get("detected"):
            return ""
        badge = html.escape(str(wi.get("badge") or "🚗大戶意圖"))
        title = html.escape(str(wi.get("title") or ""))
        core = wi.get("core_buyers") or []
        core_pills = " ".join(
            f'<span class="ce-pill ce-pill-info">{html.escape(str(b.get("broker_name") or ""))} '
            f'+{int(b.get("net_shares") or 0):,}張 ({float(b.get("purity_pct") or 0):.0f}%)</span>'
            for b in core[:3]
        )
        tot_lots = int(wi.get("total_core_lots") or 0)
        est_yi = float(wi.get("est_value_yi") or 0.0)
        v5 = float(wi.get("vwap_5d") or 0.0)
        gap = float(wi.get("cost_gap_pct") or 0.0)
        def_px = float(wi.get("defense_price") or 0.0)
        gap_color = "#dc2626" if gap >= 0 else "#0f766e"
        cp_list = wi.get("counter_parties") or []
        cp_html = (
            "<br>".join(f"• {html.escape(str(x))}" for x in cp_list)
            if cp_list
            else '<span style="color:#16a34a;font-weight:700;">✅ 暫無顯著對手盤</span>'
        )
        exit_rule = html.escape(str(wi.get("exit_rule_text") or ""))
        return f"""
        <div class="section-card" style="border-left:5px solid #0f766e;background:#f0fdfa;">
            <div class="section-title" style="color:#0f766e;margin-bottom:8px;">
                <span>🚗 大戶意圖與搭便車偵測（{badge}）</span>
                <span style="font-size:0.78rem;font-weight:600;color:#115e59;">{title}</span>
            </div>
            <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:10px;font-size:0.84rem;color:#1e293b;">
                <div style="background:#ffffff;border:1px solid #ccfbf1;border-radius:10px;padding:10px;">
                    <div style="font-weight:800;color:#0f766e;margin-bottom:4px;">① 誰在車上 ＆ 投入規模</div>
                    <div>{core_pills}</div>
                    <div style="margin-top:4px;font-size:0.78rem;color:#475569;">合計淨買 <strong>{tot_lots:,} 張</strong>（約 <strong>{est_yi:.2f} 億元</strong>）</div>
                </div>
                <div style="background:#ffffff;border:1px solid #ccfbf1;border-radius:10px;padding:10px;">
                    <div style="font-weight:800;color:#0f766e;margin-bottom:4px;">② 主力成本 ＆ 防守線</div>
                    <div>5D 均價 <strong>{fmt_price(v5)} 元</strong>（現價乖離 <strong style="color:{gap_color};">{gap:+.1f}%</strong>）</div>
                    <div style="margin-top:4px;">防守底線：<strong style="color:#b91c1c;">{fmt_price(def_px)} 元</strong></div>
                </div>
                <div style="background:#ffffff;border:1px solid #ccfbf1;border-radius:10px;padding:10px;">
                    <div style="font-weight:800;color:#0f766e;margin-bottom:4px;">③ 同場對手盤（風險透明）</div>
                    <div style="font-size:0.78rem;color:#334155;">{cp_html}</div>
                </div>
                <div style="background:#ffffff;border:1px solid #fecaca;border-radius:10px;padding:10px;">
                    <div style="font-weight:800;color:#991b1b;margin-bottom:4px;">④ 精準跳車鬧鐘</div>
                    <div style="font-size:0.78rem;color:#7f1d1d;">{exit_rule}</div>
                </div>
            </div>
        </div>
        """

    def _build_range_swing_section(self, metrics: Dict[str, Any]) -> str:
        """Render the 60D box range dashboard card for `@range` or `🛡️低價穩健` stocks."""
        rs = metrics.get("range_swing") or {}
        if not rs.get("available"):
            return ""
        is_range = bool(metrics.get("is_range_watch"))
        is_steady = bool(rs.get("is_steady_low_price"))
        if not (is_range or is_steady):
            return ""
        pos = float(rs.get("pos_pct") or 0.0)
        b_low = float(rs.get("box_low_60d") or 0.0)
        b_high = float(rs.get("box_high_60d") or 0.0)
        buy_hi = float(rs.get("buy_zone_high") or 0.0)
        sell_lo = float(rs.get("sell_zone_low") or 0.0)
        amp = float(rs.get("avg_amp_60d") or 0.0)
        z_lbl = html.escape(str(rs.get("zone_label") or ""))
        z_tone = str(rs.get("zone_tone") or "neutral")
        accent = {"bull": "#059669", "warn": "#d97706", "danger": "#dc2626"}.get(z_tone, "#2563eb")
        bg = {"bull": "#ecfdf5", "warn": "#fffbeb", "danger": "#fef2f2"}.get(z_tone, "#eff6ff")
        badges = []
        if is_steady:
            badges.append('<span class="ce-pill ce-pill-info" style="background:#ecfdf5;color:#047857;border-color:#a7f3d0;">🛡️低價穩健</span>')
        if is_range:
            badges.append('<span class="ce-pill ce-pill-info">🔁常駐區間股</span>')
        badge_html = " ".join(badges)
        return f"""
        <div class="section-card" style="border-left:5px solid {accent};background:{bg};">
            <div class="section-title" style="color:{accent};margin-bottom:8px;display:flex;flex-wrap:wrap;align-items:center;gap:8px;">
                <span>🔁 60D 箱型區間與來回操作儀表（{z_lbl}）</span>
                {badge_html}
            </div>
            <div style="margin:8px 0 10px 0;">
                <div style="display:flex;justify-content:space-between;font-size:0.78rem;color:#475569;margin-bottom:4px;">
                    <span>箱底 <strong>{fmt_price(b_low)}</strong></span>
                    <span>目前位階 <strong style="color:{accent};">{pos:.0f}%</strong>（60D 均振幅 <strong>{amp:.2f}%</strong>）</span>
                    <span>箱頂 <strong>{fmt_price(b_high)}</strong></span>
                </div>
                <div style="position:relative;height:10px;border-radius:999px;background:linear-gradient(90deg,#86efac 0%,#86efac 30%,#e2e8f0 30%,#e2e8f0 75%,#fca5a5 75%,#fca5a5 100%);">
                    <div style="position:absolute;top:-3px;left:calc({max(0.0, min(100.0, pos)):.1f}% - 7px);width:14px;height:16px;border-radius:4px;background:{accent};border:2px solid #fff;box-shadow:0 1px 4px rgba(0,0,0,0.25);"></div>
                </div>
            </div>
            <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:8px;font-size:0.82rem;color:#1e293b;">
                <div style="background:#fff;border:1px solid #d1fae5;border-radius:8px;padding:8px 10px;">
                    <div style="font-weight:700;color:#047857;">🟢 下緣低接帶（0%~30%）</div>
                    <div style="font-size:0.95rem;font-weight:800;">{fmt_price(b_low)} ～ {fmt_price(buy_hi)} 元</div>
                </div>
                <div style="background:#fff;border:1px solid #e2e8f0;border-radius:8px;padding:8px 10px;">
                    <div style="font-weight:700;color:#334155;">🟡 中段觀察／均線防守</div>
                    <div style="font-size:0.95rem;font-weight:800;">月 {fmt_price(float(rs.get('ma20') or 0.0))} / 季 {fmt_price(float(rs.get('ma60') or 0.0))}</div>
                </div>
                <div style="background:#fff;border:1px solid #fde68a;border-radius:8px;padding:8px 10px;">
                    <div style="font-weight:700;color:#b45309;">🔴 上緣獲利帶（75%~100%）</div>
                    <div style="font-size:0.95rem;font-weight:800;">{fmt_price(sell_lo)} ～ {fmt_price(b_high)} 元</div>
                </div>
            </div>
        </div>
        """

    def _build_news_section(
        self,
        news_list: List[Dict[str, Any]],
        resonance: Dict[str, str],
        mode: str = "daily",
    ) -> str:
        """建立「📰 權威財經新聞與催化劑雷達 (Top 5)」HTML 區塊"""
        if not news_list:
            return ""

        res_tone = (resonance or {}).get("tone", "neutral")
        res_label = html.escape((resonance or {}).get("label", "消息與籌碼中性觀察"))
        res_desc = html.escape((resonance or {}).get("desc", "正在追蹤權威媒體催化劑與主力分點動向。"))
        if res_tone not in ("bull", "bear", "warn", "neutral"):
            res_tone = "neutral"

        mode_subtitle = (
            "當日個股/供應鏈催化劑 ✕ 台股總經焦點 (MoneyDJ / 鉅亨網 權威白名單)"
            if mode == "daily"
            else "本週關鍵財經要聞 ✕ 產業催化劑與籌碼共振檢驗 (MoneyDJ / 鉅亨網 權威白名單)"
        )

        from src.collector import _is_noise_news_title
        clean_news = [
            it for it in (news_list or [])
            if not _is_noise_news_title(str(it.get("title") or ""))
        ]
        if not clean_news:
            return ""
        stock_news = [
            it for it in clean_news
            if "總經" not in str(it.get("scope") or it.get("category_label") or "") and it.get("category") != "macro"
        ]
        macro_news = [
            it for it in clean_news
            if "總經" in str(it.get("scope") or it.get("category_label") or "") or it.get("category") == "macro"
        ]
        stock_news.sort(key=self._get_news_sort_key, reverse=True)
        macro_news.sort(key=self._get_news_sort_key, reverse=True)
        sorted_news = stock_news + macro_news
        cards_html = ""
        for idx, item in enumerate(sorted_news[:5], start=1):
            title_esc = html.escape(str(item.get("title", "")))
            url_esc = html.escape(str(item.get("url", "#")))
            source_esc = html.escape(str(item.get("source", "財經媒體")))
            
            raw_pub = str(item.get("pub_date") or item.get("published_at") or "")
            pub_mmdd = ""
            m_date = re.search(r"(?:(\d{4})[-/])?(\d{1,2})[-/](\d{1,2})", raw_pub)
            if m_date:
                pub_mmdd = f"{int(m_date.group(2)):02d}/{int(m_date.group(3)):02d}"
            elif raw_pub:
                pub_mmdd = raw_pub[:5]
            pub_display = pub_mmdd if pub_mmdd else "今日"

            scope_raw = str(item.get("scope") or item.get("category_label") or "")
            is_macro = ("總經" in scope_raw) or (item.get("category") == "macro")
            cat_label = html.escape(scope_raw or ("🌐 台股總經" if is_macro else "🎯 個股焦點"))
            cat_css = "news-badge-macro" if is_macro else "news-badge-stock"

            sent_tone = str(item.get("sentiment_tone") or item.get("sentiment") or "neutral").lower()
            sent_label_raw = str(item.get("sentiment_label") or item.get("sentiment") or "📊 焦點動態")
            sent_label = html.escape(sent_label_raw)
            if sent_tone == "bull" or "利多" in sent_label_raw:
                sent_css = "news-badge-bull"
            elif sent_tone == "bear" or "利空" in sent_label_raw:
                sent_css = "news-badge-bear"
            elif sent_tone in ("catalyst", "warn") or "催化" in sent_label_raw:
                sent_css = "news-badge-catalyst"
            else:
                sent_css = "news-badge-neutral"

            rank_cls = f"news-rank top{idx}" if idx <= 2 else "news-rank"
            cards_html += f"""
                <div class="news-card">
                    <div class="{rank_cls}">{idx}</div>
                    <div class="news-body">
                        <a class="news-title-link" href="{url_esc}" target="_blank" rel="noopener noreferrer">{title_esc}</a>
                        <div class="news-meta-row">
                            <span class="news-badge {cat_css}">{cat_label}</span>
                            <span class="news-badge {sent_css}">{sent_label}</span>
                            <span class="news-badge news-badge-source">🏛️ {source_esc}</span>
                            <span class="news-time">🕒 {pub_display}</span>
                        </div>
                    </div>
                </div>
            """

        return f"""
        <div class="section-card">
            <h2 class="section-title">
                📰 權威財經新聞與催化劑雷達 (Top 5)
                <span style="font-size:0.84rem;color:var(--text-muted);font-weight:normal;margin-left:auto;">{mode_subtitle}</span>
            </h2>
            <div class="news-resonance-banner news-res-{res_tone}">
                <div>💡 <strong>消息 ✕ 籌碼共振檢驗：【{res_label}】</strong> — {res_desc}</div>
            </div>
            <div class="news-list">
                {cards_html}
            </div>
        </div>
        """

    def build_dashboard_html(
        self,
        metrics: Dict[str, Any],
        ai_markdown: str,
        mode: str = "daily",
        ai_source_label: str = "Gemini 2.5 Flash",
    ) -> str:
        """組裝包含視覺語意高亮與3秒決策Banner的 HTML 儀表板 (支援日報與週報模式)"""
        stock_id = metrics.get("stock_id", "")
        stock_name = metrics.get("stock_name", "")
        stock_label = f"{stock_id} {stock_name}" if stock_name and stock_name != stock_id else stock_id
        trade_date = metrics.get("trade_date", "")
        ref_price = metrics.get("reference_price", 0.0)
        ref_price_str = fmt_price(ref_price)
        raw_windows_data = sorted(metrics.get("windows_metrics", {}).items())
        derived = metrics.get("derived_signals") or derive_signals(metrics, merge_thresholds(None))

        # 根據日報 / 週報決定顯示的週期範圍
        if mode == "daily":
            active_windows = [1, 5]
            report_title = f"【{stock_label}】籌碼主力當日戰術快報 (Daily)"
            mode_badge_html = '<span class="mode-badge mode-daily">🌅 每日戰術快報</span>'
            matrix_section_title = "⚡ 當日與短線 (1日 / 5日) 主力加權成本與集中度矩陣"
            ai_section_title = "🎯 AI 操盤手明日早盤實戰劇本"
        else:
            active_windows = [5, 20, 60, 120, 240] if any(w in [60, 120] for w, _ in raw_windows_data) else [w for w, _ in raw_windows_data]
            report_title = f"【{stock_label}】多維度籌碼主力意圖戰略週報 (Weekly)"
            mode_badge_html = '<span class="mode-badge mode-weekly">🌌 週末戰略週報</span>'
            matrix_section_title = "📊 多週期主力加權成本階梯 (VWAP) 與集中度矩陣 (全維度)"
            ai_section_title = "🤖 AI 機構籌碼分析師波段戰略深度報告"

        windows_data = [item for item in raw_windows_data if item[0] in active_windows]
        if not windows_data:
            windows_data = raw_windows_data

        inst = metrics.get("institutional_summary", {})
        margin = metrics.get("margin_summary", {})
        sbl = metrics.get("sbl_summary", {})
        disp = metrics.get("dispersion_summary", {})
        prof = metrics.get("profile_summary", {})
        macro_signals = metrics.get("macro_signals", [])

        # 收集所有買賣券商名稱 (供文章自動高亮，含 1 年認證高手與囤貨大戶)
        all_brokers = []
        for w, m in raw_windows_data:
            for b in m.get("top_buyers", []):
                all_brokers.append(b["broker_name"])
            for s in m.get("top_sellers", []):
                all_brokers.append(s["broker_name"])
        for h in metrics.get("smart_brokers", {}).get("hoarders", []):
            all_brokers.append(h["broker_name"])
        for s in metrics.get("smart_brokers", {}).get("swing_masters", []):
            all_brokers.append(s["broker_name"])

        # 1. 三大法人與融資券 (統一使用 derived_signals 確保全報告零矛盾)
        f_net = inst.get("foreign_buy_net", 0)
        t_net = inst.get("investment_trust_net", 0)
        d_net = inst.get("dealer_net", 0)
        total_net = inst.get("institutional_total_net", 0)
        f_ratio = inst.get("foreign_ratio", 0.0)
        inst_ratio = inst.get("institutional_ratio", 0.0)

        m_balance = margin.get("margin_balance", 0)
        m_diff = margin.get("margin_diff", 0)
        s_balance = margin.get("short_balance", 0)
        s_diff = margin.get("short_diff", 0)
        sm_ratio = margin.get("short_margin_ratio", 0.0)

        sediment_status = derived["sediment"]["label"]

        # 2. 集保股權分散
        disp_conc = disp.get("concentration_ratio", 0.0)
        disp_diff = disp.get("concentration_diff", 0.0)
        disp_major = disp.get("major_holder_ratio", 0.0)
        disp_foreign = disp.get("foreign_ratio", 0.0)
        disp_dir = disp.get("director_ratio", 0.0)
        disp_date = disp.get("date", "最新週")
        o200_ratio = disp.get("over_200_ratio", disp_conc)
        o200_diff = disp.get("over_200_diff", disp_diff)
        u10_ratio = disp.get("under_10_ratio", 0.0)
        u10_diff = disp.get("under_10_diff", 0.0)

        # 3. 籌碼峰與基本面
        poc_l = prof.get("poc_low", 0.0)
        poc_h = prof.get("poc_high", 0.0)
        poc_ratio = prof.get("poc_volume_ratio", 0.0)
        pe_ratio = prof.get("pe_ratio", 0.0)
        pb_ratio = prof.get("pb_ratio", 0.0)
        yield_pct = prof.get("yield_pct", 0.0)
        sector = prof.get("sector", "台股上市公司")

        poc_status = "整理中"
        if poc_l > 0 and poc_h > 0 and ref_price > 0:
            if ref_price >= poc_h:
                poc_status = "🧱站穩支撐"
            elif ref_price <= poc_l:
                poc_status = "⚠️承壓套牢"

        # 組裝雷達卡片：日報顯示 3 欄 (法人 + 資券 + 技術)，週報顯示完整 5 欄
        f_streak = inst.get("foreign_streak", 0)
        t_streak = inst.get("trust_streak", 0)
        f_5d = inst.get("foreign_5d", 0)
        t_5d = inst.get("trust_5d", 0)
        f_streak_tag = f" (連{'買' if f_streak > 0 else '賣'}{abs(f_streak)}日)" if f_streak else ""
        t_streak_tag = f" (連{'買' if t_streak > 0 else '賣'}{abs(t_streak)}日)" if t_streak else ""
        card_inst = f"""
            <div class="radar-card">
                <div class="radar-card-title">🏛️ 三大法人買賣超與連買趨勢</div>
                <div class="radar-items">
                    <div class="radar-item">
                        <div class="radar-label">外資{f_streak_tag}</div>
                        <div class="radar-val {'val-red' if f_net >= 0 else 'val-green'}">{f_net:+,} 張 <span style="font-size:0.74rem;color:var(--text-muted);">(5D {f_5d:+,})</span></div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">投信{t_streak_tag}</div>
                        <div class="radar-val {'val-red' if t_net >= 0 else 'val-green'}">{t_net:+,} 張 <span style="font-size:0.74rem;color:var(--text-muted);">(5D {t_5d:+,})</span></div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">自營商</div>
                        <div class="radar-val {'val-red' if d_net >= 0 else 'val-green'}">{d_net:+,} 張</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">法人合計</div>
                        <div class="radar-val {'val-red' if total_net >= 0 else 'val-green'}">{total_net:+,} 張</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">外資持股比</div>
                        <div class="radar-val">{f_ratio:.2f}%</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">法人總持股</div>
                        <div class="radar-val">{inst_ratio:.2f}%</div>
                    </div>
                </div>
            </div>
        """

        cb_sum = metrics.get("cb_summary", {}) or {}
        cb_card_note = ""
        if cb_sum.get("has_active_cb"):
            cb_tone = cb_sum.get("tone", "info")
            if cb_tone == "warn":
                cb_bg, cb_fg, cb_bd = "#fff7ed", "#c2410c", "#fed7aa"
            elif cb_tone in ("bull", "info"):
                cb_bg, cb_fg, cb_bd = "#eff6ff", "#1d4ed8", "#bfdbfe"
            else:
                cb_bg, cb_fg, cb_bd = "#f8fafc", "#475569", "#e2e8f0"
            cb_card_note = (
                f'<div style="margin-top:8px;padding:7px 10px;border-radius:6px;'
                f'font-size:0.78rem;line-height:1.45;background:{cb_bg};color:{cb_fg};'
                f'border:1px solid {cb_bd};"><strong>{cb_sum.get("tag", "")}</strong>｜'
                f'{cb_sum.get("summary_text", "")}</div>'
            )

        card_margin = f"""
            <div class="radar-card">
                <div class="radar-card-title">📈 融資融券散戶動態</div>
                <div class="radar-items">
                    <div class="radar-item">
                        <div class="radar-label">融資餘額</div>
                        <div class="radar-val">{m_balance:,} 張</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">融資增減</div>
                        <div class="radar-val {'val-red' if m_diff >= 0 else 'val-green'}">{m_diff:+,} 張</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">融券餘額</div>
                        <div class="radar-val">{s_balance:,} 張</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">融券增減</div>
                        <div class="radar-val {'val-red' if s_diff >= 0 else 'val-green'}">{s_diff:+,} 張</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">券資比</div>
                        <div class="radar-val">{sm_ratio:.2f}%</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">籌碼沉澱訊號</div>
                        <div class="radar-val" style="font-size:0.85rem;">{sediment_status}</div>
                    </div>
                </div>
                {cb_card_note}
            </div>
        """

        sbl_b_bal = sbl.get("sbl_borrow_balance", 0)
        sbl_b_diff = sbl.get("sbl_borrow_diff", 0)
        sbl_s_bal = sbl.get("sbl_sell_balance", 0)
        sbl_s_diff = sbl.get("sbl_sell_diff", 0)
        sbl_s_today = sbl.get("sbl_sell_today", 0)
        sbl_s_ret = sbl.get("sbl_sell_return", 0)
        sbl_5d_diff = sbl.get("sbl_sell_5d_diff", 0)
        sbl_days = sbl.get("sbl_days_count", 0)
        sbl_trend_suffix = f" (5D {sbl_5d_diff:+,})" if sbl_days >= 2 else ""
        sbl_sig = derived.get("sbl", {}) if isinstance(derived, dict) else {}
        sbl_short_lbl = sbl_sig.get("short", "中性平穩")
        sbl_tone = sbl_sig.get("tone", "neutral")
        sbl_status_html = f"<span class='{'val-red' if sbl_tone == 'bull' else ('val-green' if sbl_tone == 'bear' else '')}'>{sbl_short_lbl}</span>"
        sbl_b_bal_str = f"{sbl_b_bal:,} 張" if (sbl_b_bal > 0 or sbl_s_bal == 0) else "— (僅有借券賣出)"
        sbl_b_diff_str = f"{sbl_b_diff:+,} 張" if (sbl_b_bal > 0 or sbl_s_bal == 0) else "—"
        sbl_forensics = sbl.get("deal_forensics") or {}
        sbl_forensics_html = ""
        if sbl_forensics.get("available"):
            import html as _html_sbl
            sf_tone = str(sbl_forensics.get("tone") or "neutral")
            if sf_tone == "bear":
                sf_bg, sf_bd, sf_fg = "#fef2f2", "#fca5a5", "#991b1b"
            elif sf_tone == "warn":
                sf_bg, sf_bd, sf_fg = "#fff7ed", "#fdba74", "#9a3412"
            else:
                sf_bg, sf_bd, sf_fg = "#f0f9ff", "#bae6fd", "#075985"
            sf_label = _html_sbl.escape(str(sbl_forensics.get("label") or ""))
            sf_type = _html_sbl.escape(str(sbl_forensics.get("deal_type") or ""))
            sf_dom_lots = int(sbl_forensics.get("dominant_lots") or 0)
            sf_tot_lots = int(sbl_forensics.get("total_deal_lots") or sf_dom_lots)
            sf_lots = int(sbl_forensics.get("displayed_lots") or sf_dom_lots)
            sf_is_multi = sf_tot_lots > sf_dom_lots and sf_lots == sf_tot_lots
            sf_lots_html = (
                f"合計 <b>{sf_lots:,} 張</b>（最大單筆 {sf_dom_lots:,} 張）"
                if sf_is_multi
                else f"<b>{sf_lots:,} 張</b>"
            )
            sf_yi = float(sbl_forensics.get("notional_yi") or 0.0)
            sf_rate = float(sbl_forensics.get("weighted_fee_pct") or 0.0)
            sf_daily = int(sbl_forensics.get("daily_fee_ntd") or 0)
            sf_days = int(sbl_forensics.get("term_days") or 182)
            sf_term_w = float(sbl_forensics.get("term_fee_wan") or 0.0)
            sf_pair = (
                f"｜前日剛還券 {abs(int(sbl_forensics.get('prev_borrow_diff') or 0)):,} 張"
                if sbl_forensics.get("is_rollover_pair") else ""
            )
            sf_actor = _html_sbl.escape(str(sbl_forensics.get("actor") or ""))
            sf_collat = _html_sbl.escape(str(sbl_forensics.get("collateral_note") or ""))
            sf_advice = _html_sbl.escape(str(sbl_forensics.get("action_advice") or ""))
            sbl_forensics_html = f"""
                <div style="margin-top:8px; padding:8px 10px; background:{sf_bg}; border:1px solid {sf_bd}; border-radius:6px; font-size:0.78rem; line-height:1.5; color:#1f2937;">
                    <div style="display:flex; justify-content:space-between; align-items:center; gap:6px; flex-wrap:wrap; margin-bottom:3px;">
                        <span style="font-weight:700; color:{sf_fg};">🔎 大筆借券成交透視 (TWSE t13sa710)</span>
                        <span style="font-weight:700; color:{sf_fg}; background:#fff; border:1px solid {sf_bd}; border-radius:4px; padding:1px 6px; font-size:0.72rem;">{sf_label}</span>
                    </div>
                    <div>{sf_type} {sf_lots_html}（市值約 <b>{sf_yi:.2f} 億</b>）｜年息 <b>{sf_rate:.2f}%</b>（日息約 <b>{sf_daily:,} 元</b>／{sf_days}天約 {sf_term_w:.2f} 萬）{sf_pair}</div>
                    <div style="margin-top:2px; color:#374151;">🏛️ {sf_actor}｜{sf_collat}</div>
                    <div style="margin-top:2px; font-weight:600; color:{sf_fg};">💡 {sf_advice}</div>
                </div>
            """
        elif sbl_forensics.get("attempted"):
            sbl_forensics_html = """
                <div style="margin-top:8px; padding:6px 8px; background:#f8fafc; border:1px dashed #cbd5e1; border-radius:6px; font-size:0.74rem; color:#64748b;">
                    ⚠️ 觸發大筆借券透視但未取得 t13sa710 明細，暫以借券餘額變動判讀
                </div>
            """
        card_sbl = f"""
            <div class="radar-card">
                <div class="radar-card-title">🏦 借券與借券賣出 (大戶空方/避險)</div>
                <div class="radar-items">
                    <div class="radar-item">
                        <div class="radar-label">借券總餘額</div>
                        <div class="radar-val">{sbl_b_bal_str}</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">借券淨增減</div>
                        <div class="radar-val {'val-green' if sbl_b_diff > 0 else ('val-red' if sbl_b_diff < 0 else '')}">{sbl_b_diff_str}</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">借券賣出餘額</div>
                        <div class="radar-val">{sbl_s_bal:,} 張</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">借券賣出淨增減</div>
                        <div class="radar-val {'val-green' if sbl_s_diff > 0 else ('val-red' if sbl_s_diff < 0 else '')}">{sbl_s_diff:+,} 張<span style="font-size:0.74rem;color:var(--text-muted);">{sbl_trend_suffix}</span></div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">當日賣出 / 還券</div>
                        <div class="radar-val" style="font-size:0.85rem;">{sbl_s_today:,} / {sbl_s_ret:,} 張</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">大戶借券意象</div>
                        <div class="radar-val" style="font-size:0.85rem;">{sbl_status_html}</div>
                    </div>
                </div>
                {sbl_forensics_html}
            </div>
        """

        card_disp = f"""
            <div class="radar-card">
                <div class="radar-card-title">📊 集保股權動態 (大戶 vs 散戶)</div>
                <div class="radar-items">
                    <div class="radar-item">
                        <div class="radar-label">>200張大戶</div>
                        <div class="radar-val">{o200_ratio:.1f}% <span style="font-size:0.75rem;" class="{'val-red' if o200_diff >= 0 else 'val-green'}">({o200_diff:+.2f}%)</span></div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label"><10張散戶</div>
                        <div class="radar-val">{u10_ratio:.1f}% <span style="font-size:0.75rem;" class="{'val-green' if u10_diff <= 0 else 'val-red'}">({u10_diff:+.2f}%)</span></div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">千張大戶持股比</div>
                        <div class="radar-val">{disp_major:.1f}%</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">外資持股比</div>
                        <div class="radar-val">{disp_foreign:.2f}%</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">董監持股比</div>
                        <div class="radar-val">{disp_dir:.2f}%</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">集保週基準日</div>
                        <div class="radar-val" style="font-size:0.82rem;">{disp_date}</div>
                    </div>
                </div>
            </div>
        """

        card_poc = f"""
            <div class="radar-card">
                <div class="radar-card-title">🧱 60日籌碼密集峰 (Volume Profile) & 估值</div>
                <div class="radar-items">
                    <div class="radar-item">
                        <div class="radar-label">密集換手區 (POC)</div>
                        <div class="radar-val" style="color:var(--primary);">{poc_l:.1f}~{poc_h:.1f} 元</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">密集峰成交佔比</div>
                        <div class="radar-val">{poc_ratio:.1f}%</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">本益比 (PE)</div>
                        <div class="radar-val">{pe_ratio:.1f} 倍</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">股價淨值比 (PB)</div>
                        <div class="radar-val">{pb_ratio:.2f}</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">殖利率 (Yield)</div>
                        <div class="radar-val">{yield_pct:.2f}%</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">箱型支撐位階</div>
                        <div class="radar-val" style="font-size:0.85rem;">{poc_status}</div>
                    </div>
                </div>
            </div>
        """

        # 4. 技術面 5MA/20MA/60MA 均線交叉與放量共振卡片
        tech = metrics.get("technical_summary", {})
        t_ma5 = tech.get("ma5", 0.0)
        t_ma20 = tech.get("ma20", 0.0)
        t_ma60 = tech.get("ma60", 0.0)
        t_vol = tech.get("volume", 0)
        vol_r5 = tech.get("vol_ratio_5", 1.0)
        is_surge = tech.get("is_vol_surge", False)
        ma20_up = tech.get("ma20_slope_up", False)
        is_bull_align = tech.get("is_bullish_alignment", False)
        c_5_20 = tech.get("cross_5_20", False)

        tech_pattern_text = derived["ma"]["label"]
        tech_pattern_class = derived["ma"]["css_class"]
        vol_status_text = derived["volume"]["text"]
        vol_status_class = derived["volume"]["css_class"]

        dt_info = metrics.get("day_trade_summary", {}) or {}
        dt_ratio = dt_info.get("day_trade_ratio")
        dt_str = f"{dt_ratio:.1f}% ({dt_info.get('day_trade_lots', 0):,}張)" if dt_ratio is not None else "—"
        rev_info = metrics.get("revenue_summary", {}) or {}
        rev_str = f"{rev_info.get('rev_month', '')} YoY {rev_info.get('rev_yoy', 0):+.1f}% / MoM {rev_info.get('rev_mom', 0):+.1f}%" if rev_info.get("rev_month") else "—"
        qf_info = metrics.get("quarterly_financials", {}) or {}
        qf_str = qf_info.get("compact_text") or "—"
        if qf_info.get("tag"):
            qf_str = f"{qf_str} · {qf_info['tag']}"
        qf_cls = "val-green" if qf_info.get("tone") in ("danger", "warn") else ("val-red" if qf_info.get("tone") == "bull" else "")

        card_tech = f"""
            <div class="radar-card">
                <div class="radar-card-title">⚡ 技術面均線、當沖與營收動能</div>
                <div class="radar-items">
                    <div class="radar-item">
                        <div class="radar-label">均線型態</div>
                        <div class="radar-val {tech_pattern_class}" style="font-weight:700;">{tech_pattern_text}</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">成交放量比 / 真實當沖比</div>
                        <div class="radar-val {vol_status_class}">{vol_status_text} <span style="font-size:0.75rem;color:var(--text-muted);">｜ 當沖 {dt_str}</span></div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">5MA / 20MA (月線)</div>
                        <div class="radar-val">{fmt_price(t_ma5)} / {fmt_price(t_ma20)} 元</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">最新月營收動能</div>
                        <div class="radar-val" style="font-size:0.83rem;">{rev_str}</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">最新季毛利／營益／EPS</div>
                        <div class="radar-val {qf_cls}" style="font-size:0.8rem;">{qf_str}</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">60MA (季線生命線)</div>
                        <div class="radar-val">{fmt_price(t_ma60)} 元</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">20MA 月線斜率</div>
                        <div class="radar-val {'val-red' if ma20_up else 'val-green'}">{'↗️ 翻揚助漲' if ma20_up else '↘️ 下彎反壓'}</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">當日成交張數</div>
                        <div class="radar-val">{t_vol:,} 張</div>
                    </div>
                </div>
            </div>
        """

        # 5. 八大官股與國家隊/代操動態卡片
        gov_disc = metrics.get("gov_discretionary_summary", {}) or {}
        gov_data = gov_disc.get("gov_banks", {}) or {}
        disc_data = gov_disc.get("discretionary", {}) or {}

        g_net1 = gov_data.get("net_1d", 0)
        g_net5 = gov_data.get("net_5d", 0)
        g_label = gov_data.get("action_label", "⚪ 官股中性")

        d_net1 = disc_data.get("net_1d", 0)
        d_net5 = disc_data.get("net_5d", 0)
        d_label = disc_data.get("action_label", "⚪ 代操中性")

        card_gov_disc = f"""
            <div class="radar-card">
                <div class="radar-card-title">🏛️ 八大官股與國家隊/代操動態</div>
                <div class="radar-items">
                    <div class="radar-item">
                        <div class="radar-label">官股單日買賣超</div>
                        <div class="radar-val {'val-red' if g_net1 >= 0 else 'val-green'}">{g_net1:+,} 張</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">官股近5日累計</div>
                        <div class="radar-val {'val-red' if g_net5 >= 0 else 'val-green'}">{g_net5:+,} 張</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">官股態度評級</div>
                        <div class="radar-val" style="font-size:0.83rem;">{g_label}</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">代操單日買賣超</div>
                        <div class="radar-val {'val-red' if d_net1 >= 0 else 'val-green'}">{d_net1:+,} 張</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">代操近5日累計</div>
                        <div class="radar-val {'val-red' if d_net5 >= 0 else 'val-green'}">{d_net5:+,} 張</div>
                    </div>
                    <div class="radar-item">
                        <div class="radar-label">代操鎖碼評級</div>
                        <div class="radar-val" style="font-size:0.83rem;">{d_label}</div>
                    </div>
                </div>
            </div>
        """

        if mode == "daily":
            radar_cards_html = f"{card_inst}\n{card_gov_disc}\n{card_margin}\n{card_sbl}\n{card_tech}"
        else:
            radar_cards_html = f"{card_inst}\n{card_gov_disc}\n{card_margin}\n{card_sbl}\n{card_tech}\n{card_disp}\n{card_poc}"

        macro_alert_html = ""
        if macro_signals and mode == "weekly":
            alerts_text = "<br>".join(macro_signals)
            macro_alert_html = f'<div class="macro-alert-box">{alerts_text}</div>'
        elif mode == "daily":
            # 日報顯示短線隔日沖、1年認證波段高手出貨/抄底、法人異常、借券避險壓盤、官股/代操與技術面共振警示
            daily_alerts = [
                s for s in macro_signals
                if any(k in s for k in ("隔日沖", "當沖", "量化", "法人", "金叉", "多頭排列", "共振", "出量", "沉澱", "警戒", "賣頂", "抄底", "高檔了結", "破線調節", "主力轉賣", "八大官股", "國家隊", "代操", "護盤", "借券", "雙重空襲", "避險", "ETF", "換股", "權重調整", "量比價先行", "起漲點火", "高檔爆量", "放量起漲", "專屬關鍵分點", "CB套利", "CB潛在", "CB資料暫缺", "現增", "上市賣壓", "新納入", "剛剔除", "成分股異動", "前日資料", "季報", "毛利", "大戶意圖", "低息", "高息"))
            ]
            if daily_alerts:
                macro_alert_html = f'<div class="macro-alert-box">{"<br>".join(daily_alerts)}</div>'

        # 專屬關鍵分點異動追蹤 UX 卡片（置頂於摘要區，一眼看懂後續走勢推演與進出場建議）
        cw = metrics.get("custom_broker_watch", {}) or {}
        cw_alerts = cw.get("alerts") or []
        if cw.get("has_profile") and cw_alerts:
            import html as _html_mod
            cw_tone = cw.get("overall_tone", "neutral")
            if cw_tone == "danger":
                cw_border, cw_bg, cw_head_fg = "#dc2626", "#fef2f2", "#991b1b"
            elif cw_tone == "warn":
                cw_border, cw_bg, cw_head_fg = "#ea580c", "#fff7ed", "#9a3412"
            elif cw_tone == "bull":
                cw_border, cw_bg, cw_head_fg = "#16a34a", "#f0fdf4", "#166534"
            else:
                cw_border, cw_bg, cw_head_fg = "#2563eb", "#eff6ff", "#1e3a8a"
            cw_rows_html = ""
            for a in cw_alerts[:6]:
                t_key = a.get("tone", "info")
                pill_bg, pill_fg = (
                    ("#fee2e2", "#b91c1c") if t_key == "danger"
                    else (("#ffedd5", "#c2410c") if t_key == "warn"
                          else (("#dcfce7", "#166534") if t_key == "bull" else ("#e0f2fe", "#0369a1")))
                )
                d_cls = "val-red" if a["net_1d"] >= 0 else "val-green"
                d5_cls = "val-red" if a["net_5d"] >= 0 else "val-green"
                cw_rows_html += (
                    f'<tr>'
                    f'<td style="padding:7px 8px;vertical-align:top;white-space:nowrap;">'
                    f'<strong>{_html_mod.escape(a["broker_name"])}</strong><br>'
                    f'<span style="display:inline-block;margin-top:2px;font-size:0.72rem;padding:1px 6px;border-radius:4px;background:{pill_bg};color:{pill_fg};font-weight:700;">{_html_mod.escape(a["role"])}</span>'
                    f'</td>'
                    f'<td style="padding:7px 8px;vertical-align:top;text-align:right;white-space:nowrap;font-size:0.82rem;">'
                    f'1D <span class="{d_cls}"><strong>{a["net_1d"]:+,}</strong></span><br>'
                    f'5D <span class="{d5_cls}"><strong>{a["net_5d"]:+,}</strong></span>'
                    f'</td>'
                    f'<td style="padding:7px 8px;vertical-align:top;font-size:0.82rem;color:#1e293b;line-height:1.45;">'
                    f'{_html_mod.escape(a["action"])}'
                    f'</td>'
                    f'</tr>'
                )
            cw_card_html = (
                f'<div style="margin-top:12px;background:{cw_bg};border:1px solid {cw_border};border-left:5px solid {cw_border};border-radius:10px;padding:12px 14px;">'
                f'<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:6px;margin-bottom:6px;">'
                f'<strong style="color:{cw_head_fg};font-size:0.95rem;">👁️ 專屬關鍵分點異動追蹤 ✕ 走勢推演與進出場建議</strong>'
                f'<span style="font-size:0.74rem;padding:2px 8px;border-radius:999px;background:#ffffff;color:#334155;border:1px solid #cbd5e1;font-weight:700;">{_html_mod.escape(cw.get("dna_label", ""))}</span>'
                f'</div>'
                f'<div style="font-size:0.82rem;color:{cw_head_fg};font-weight:700;margin-bottom:8px;">{_html_mod.escape(cw.get("overall_action_summary", ""))}</div>'
                f'<div style="overflow-x:auto;"><table style="width:100%;border-collapse:collapse;background:#ffffff;border-radius:6px;overflow:hidden;">'
                f'<thead><tr style="background:#f8fafc;color:#475569;font-size:0.76rem;text-align:left;">'
                f'<th style="padding:6px 8px;border-bottom:1px solid #e2e8f0;">關鍵分點與定位</th>'
                f'<th style="padding:6px 8px;border-bottom:1px solid #e2e8f0;text-align:right;">1D / 5D (張)</th>'
                f'<th style="padding:6px 8px;border-bottom:1px solid #e2e8f0;">後續走勢推演與進出場建議</th>'
                f'</tr></thead><tbody>{cw_rows_html}</tbody></table></div>'
                f'</div>'
            )
            macro_alert_html = f"{macro_alert_html}{cw_card_html}"

        # 5. 矩陣表格列
        matrix_rows = ""
        w20_vwap = 0.0
        w5_vwap = 0.0
        day_trader_alert = False
        day_trader_brokers = []

        for w, m in windows_data:
            bias = m.get("bias_pct", 0.0)
            bias_class = "val-red" if bias >= 0 else "val-green"
            net_conc = m.get("net_concentration", 0.0)
            conc_class = "val-red" if net_conc >= 0 else "val-green"

            if w == 5:
                w5_vwap = m.get("vwap_buy_cost", 0.0)
            if w == 20:
                w20_vwap = m.get("vwap_buy_cost", 0.0)

            tag_note = ""
            if w in [1, 5] and any("隔日沖" in f for f in m.get("behavior_flags", [])):
                tag_note = '<span style="color:#dc2626;font-weight:600;">⚠️隔日沖重倉</span>'
                day_trader_alert = True
                for b in m.get("top_buyers", [])[:3]:
                    if "隔日沖" in b.get("tags", []) or "假外資/短線量化" in b.get("tags", []):
                        if b["broker_name"] not in day_trader_brokers:
                            day_trader_brokers.append(b["broker_name"])
            elif w in [20, 60] and net_conc > 5.0:
                tag_note = '<span style="color:#2563eb;font-weight:600;">🔒波段鎖碼</span>'

            row = f"""
            <tr>
                <td><strong>{w} 日</strong></td>
                <td>{fmt_price(m.get('vwap_buy_cost', 0.0))} 元</td>
                <td class="{bias_class}">{bias:+.2f}%</td>
                <td>{m.get('buy_concentration_top5', 0.0):.2f}%</td>
                <td>{m.get('sell_concentration_top5', 0.0):.2f}%</td>
                <td class="{conc_class}">{net_conc:+.2f}%</td>
                <td>{tag_note}</td>
            </tr>
            """
            matrix_rows += row

        dt_names_str = f" (如 {'、'.join(day_trader_brokers[:2])})" if day_trader_brokers else ""

        # 6. 英雄決策 Banner (整合籌碼面與技術面共振燈號；結構性風險優先覆寫多頭文案)
        if mode == "daily":
            _etf_reb_b = metrics.get("etf_rebalance_summary", {}) or {}
            _etf_dist_b = _etf_reb_b.get("distortion") or {}
            _ce_b = metrics.get("chip_events", {}) or {}
            _spo_b = _ce_b.get("spo") or {}
            _cb_b = metrics.get("cb_summary", {}) or {}
            _cw_b = metrics.get("custom_broker_watch", {}) or {}
            _sbl_f_b = (metrics.get("sbl_summary", {}) or {}).get("deal_forensics") or {}

            _risk_reasons_b: List[str] = []
            if _sbl_f_b.get("available") and _sbl_f_b.get("code") == "active_short_raid":
                _risk_reasons_b.append("高息借券實質空襲")
            if _ce_b.get("etf_removed_or_exiting"):
                _risk_reasons_b.append("ETF剔除過渡賣壓")
            if _etf_dist_b.get("is_distorted"):
                _risk_reasons_b.append("ETF換股被動買盤失真")
            if _spo_b.get("is_sell_pressure_guard") or _etf_dist_b.get("is_spo_arb"):
                _risk_reasons_b.append("現增折價賣壓／鎖價警戒")
            if _cb_b.get("status_code") == "arbitrage_pressure":
                _risk_reasons_b.append("CB套利券償壓盤")
            if _cw_b.get("overall_tone") == "danger":
                _risk_reasons_b.append("關鍵認證大戶調節出貨")

            if _risk_reasons_b:
                _r_title = " ＋ ".join(_risk_reasons_b[:2])
                _r_detail = "、".join(_risk_reasons_b)
                _vwap_hint = f"（5D 主力均價 {fmt_price(w5_vwap)} 元僅供防守參考）" if w5_vwap > 0 else ""
                hero_decision_html = f"""
                <div class="hero-decision banner-caution">
                    <div class="hero-title">🔴 【高風險警戒】偵測到 {_r_title}，嚴禁盲目追高</div>
                    <div class="hero-desc">本日雖有帳面法人買盤或短線波動，但底層同步命中「{_r_detail}」，與盤後 LINE 紅燈警示一致{_vwap_hint}。建議優先控管風險，待結構干擾消化完畢再評估偏多。</div>
                </div>
                """
            elif day_trader_alert:
                if c_5_20 or is_bull_align:
                    hero_decision_html = f"""
                    <div class="hero-decision banner-caution">
                        <div class="hero-title">⚠️ 【隔日沖假突破預警】均線型態偏多但隔日沖重倉介入，早盤切勿追高</div>
                        <div class="hero-desc">今日技術面雖呈現均線偏多或放量表態，但前段買超偵測到隔日沖券商{dt_names_str}重倉介入，隔日早盤極易開高走低倒貨！明日以防守為主，觀察回測 5日成本 {fmt_price(w5_vwap)} 元支撐力道。</div>
                    </div>
                    """
                else:
                    hero_decision_html = f"""
                    <div class="hero-decision banner-caution">
                        <div class="hero-title">⚠️ 【明日早盤劇本】短線隔日沖重倉介入，開高慎防急倒貨賣壓</div>
                        <div class="hero-desc">今日 1~5 日短線分點偵測到隔日沖或高頻量化帳戶{dt_names_str}買超佔比偏高。明日早盤開高切勿追價，觀察 9:30 前賣壓釋放力道，並以 5 日主力成本 {fmt_price(w5_vwap)} 元為短線防守線。</div>
                    </div>
                    """
            elif is_bull_align and is_surge and (total_net > 0 or m_diff < 0):
                chip_reason = (
                    f"三大法人大買 {total_net:+,} 張"
                    if total_net > 0
                    else f"融資減少 {abs(m_diff):,} 張、浮額有效沉澱"
                )
                hero_decision_html = f"""
                <div class="hero-decision banner-bull">
                    <div class="hero-title">👑 【技術 ✕ 籌碼共振強攻】三線多頭放量攻擊，籌碼結構同步轉強</div>
                    <div class="hero-desc">現價強勢站上 5MA > 20MA > 60MA，成交量放大至 5MA 量之 {vol_r5:.2f} 倍，且{chip_reason}，多方主升攻擊波確立！</div>
                </div>
                """
            elif c_5_20 and is_surge:
                hero_decision_html = f"""
                <div class="hero-decision banner-bull">
                    <div class="hero-title">🚀 【帶量黃金交叉】5MA 強勢向上穿越月線 (20MA)，短線動能引爆</div>
                    <div class="hero-desc">5MA 向上黃金交叉 20MA，成交量有效放大至 {vol_r5:.2f} 倍攻擊量，宣告短期整理結束。明日早盤回測 5MA ({fmt_price(t_ma5)} 元) 守穩為強勢攻擊點。</div>
                </div>
                """
            elif derived["inst"]["tier"] == "strong_buy":
                hero_decision_html = f"""
                <div class="hero-decision banner-bull">
                    <div class="hero-title">🔥 【當日戰術訊號】三大法人顯著買超，短線多頭動能強勁</div>
                    <div class="hero-desc">今日三大法人合計大舉加碼 {total_net:+,} 張，短線多方掌握盤面主控權。明日早盤回測 1日/5日成本區間不破可持續偏多操作。</div>
                </div>
                """
            else:
                hero_decision_html = f"""
                <div class="hero-decision" style="border-left: 4px solid #64748b; background: #f8fafc;">
                    <div class="hero-title">🔄 【當日戰術訊號】短線多空籌碼交織，維持區間震盪節奏</div>
                    <div class="hero-desc">當前現價 {ref_price_str} 元緊貼短期主力成本，多空雙方互有進退，明日早盤操作宜順勢應對、切忌追高殺低。</div>
                </div>
                """
        else:  # weekly
            swing_list_w = metrics.get("smart_brokers", {}).get("swing_masters", [])
            cert_sell_w = [
                s for s in swing_list_w
                if s.get("is_1y_certified") and s.get("action") == "SELL" and (s.get("net_5d", 0) <= -15 or s.get("net_1d", 0) <= -10)
            ]
            cert_buy_w = [
                s for s in swing_list_w
                if s.get("is_1y_certified") and s.get("action") == "BUY" and (s.get("net_5d", 0) >= 15 or s.get("net_1d", 0) >= 10)
            ]
            cert_watch_w = [s for s in swing_list_w if s.get("is_1y_certified")]
            watch_note = (
                f" ｜ 1年認證高手監控：{'、'.join(s['broker_name'] for s in cert_watch_w[:3])}"
                if cert_watch_w else ""
            )

            _etf_reb_w = metrics.get("etf_rebalance_summary", {}) or {}
            _etf_dist_w = _etf_reb_w.get("distortion") or {}
            _ce_w = metrics.get("chip_events", {}) or {}
            _spo_w = _ce_w.get("spo") or {}
            _cb_w = metrics.get("cb_summary", {}) or {}
            _cw_w = metrics.get("custom_broker_watch", {}) or {}
            _sbl_f_w = (metrics.get("sbl_summary", {}) or {}).get("deal_forensics") or {}
            _risk_w: List[str] = []
            if _sbl_f_w.get("available") and _sbl_f_w.get("code") == "active_short_raid":
                _risk_w.append("高息借券實質空襲")
            if _ce_w.get("etf_removed_or_exiting"):
                _risk_w.append("ETF剔除過渡賣壓")
            if _etf_dist_w.get("is_distorted"):
                _risk_w.append("ETF換股被動買盤失真")
            if _spo_w.get("is_sell_pressure_guard") or _etf_dist_w.get("is_spo_arb"):
                _risk_w.append("現增折價賣壓／鎖價警戒")
            if _cb_w.get("status_code") == "arbitrage_pressure":
                _risk_w.append("CB套利券償壓盤")
            if _cw_w.get("overall_tone") == "danger":
                _risk_w.append("關鍵認證大戶調節出貨")

            if _risk_w:
                hero_decision_html = f"""
                <div class="hero-decision banner-caution">
                    <div class="hero-title">🔴 【週報高風險警戒】偵測到 {' ＋ '.join(_risk_w[:2])}，嚴禁盲目追高</div>
                    <div class="hero-desc">本週結構面同步命中「{'、'.join(_risk_w)}」，建議先控管風險，嚴守 20D VWAP ({fmt_price(w20_vwap)} 元) 與 60D POC ({poc_l:.1f}~{poc_h:.1f}元) 防線，待干擾消化後再評估偏多{watch_note}。</div>
                </div>
                """
            elif cert_sell_w:
                top_sw = cert_sell_w[0]
                sw_n5 = int(top_sw.get("net_5d", 0) or 0)
                sw_n1 = int(top_sw.get("net_1d", 0) or 0)
                sw_move = (
                    f"近 5 日累計賣超 {abs(sw_n5):,} 張"
                    if sw_n5 < 0
                    else f"今日轉賣 {abs(sw_n1):,} 張（近 5 日淨 {sw_n5:+,} 張）"
                )
                hero_decision_html = f"""
                <div class="hero-decision banner-danger">
                    <div class="hero-title">🚨 【週報波段轉折警報】1 年歷史認證賣頂高手「{top_sw['broker_name']}」本週密集調節出貨！</div>
                    <div class="hero-desc">過去 1 年 {top_sw.get('high_zone_events_count', 0)} 度於波段高點精準逃頂 (回檔勝率 {top_sw.get('sell_win_rate', 0):.0f}%、正價差 +{top_sw.get('spread_pct', 0):.1f}%) 之神準分點，{sw_move}。下週切勿盲目追高，嚴守 20D VWAP ({fmt_price(w20_vwap)} 元) 與 60D POC ({poc_l:.1f}~{poc_h:.1f}元) 防線！</div>
                </div>
                """
            elif cert_buy_w:
                top_bw = cert_buy_w[0]
                hero_decision_html = f"""
                <div class="hero-decision banner-bull">
                    <div class="hero-title">🔥 【週報波段抄底訊號】1 年歷史認證買底高手「{top_bw['broker_name']}」本週進場佈局！</div>
                    <div class="hero-desc">具歷史低檔精準建倉基因 (正價差 +{top_bw.get('spread_pct', 0):.1f}%) 之波段高手近 5 日積極買超 {top_bw.get('net_5d', 0):+,} 張，搭配 60 日籌碼密集峰 ({poc_l:.1f}~{poc_h:.1f}元) 形成中長線底部支撐。</div>
                </div>
                """
            elif is_bull_align and poc_l > 0 and ref_price >= poc_h:
                hero_decision_html = f"""
                <div class="hero-decision banner-bull">
                    <div class="hero-title">👑 【波段主升共振訊號】三線多頭排列 ＋ 突破 60 日籌碼密集峰</div>
                    <div class="hero-desc">現價站穩 60 日換手箱型 ({poc_l:.1f}~{poc_h:.1f}元) 之上，且均線呈現 5MA > 20MA > 60MA 完美多頭架構，波段趨勢極度強勢{watch_note}。</div>
                </div>
                """
            elif poc_l > 0 and ref_price >= poc_h:
                hero_decision_html = f"""
                <div class="hero-decision banner-bull">
                    <div class="hero-title">🚀 【大戶戰略訊號】強勢突破 60 日籌碼密集峰，開啟全新波段格局</div>
                    <div class="hero-desc">現價已站穩近 60 日密集換手箱型區 ({poc_l:.1f}~{poc_h:.1f}元) 之上，該區間已由上檔壓力轉化為實質防守鐵板{watch_note}。</div>
                </div>
                """
            elif total_net > 0 and m_diff < 0:
                hero_decision_html = f"""
                <div class="hero-decision banner-bull">
                    <div class="hero-title">🔥 【大戶戰略訊號】極致籌碼沉澱（大戶吸籌 ＋ 散戶退場）</div>
                    <div class="hero-desc">三大法人波段積極買超，同時散戶融資減少，且集保大戶持股高達 {disp_major:.1f}%。籌碼流向強手{watch_note}。</div>
                </div>
                """
            elif poc_l > 0 and ref_price <= poc_l:
                hero_decision_html = f"""
                <div class="hero-decision banner-caution">
                    <div class="hero-title">⚠️ 【大戶戰略警示】現價承壓於 60 日籌碼峰下方，注意解套賣壓</div>
                    <div class="hero-desc">現價位於核心換手箱型區 ({poc_l:.1f}~{poc_h:.1f}元) 之下，上方累積大量套牢籌碼。反彈遇 POC 箱型下緣宜減碼應對{watch_note}。</div>
                </div>
                """
            else:
                hero_decision_html = f"""
                <div class="hero-decision" style="border-left: 4px solid #64748b; background: #f8fafc;">
                    <div class="hero-title">🔄 【大戶戰略訊號】處於核心籌碼密集峰內部，波段震盪洗盤換手</div>
                    <div class="hero-desc">股價正於 60 日換手箱型 ({poc_l:.1f}~{poc_h:.1f}元) 激烈交戰，建議等待帶量突破上緣或回測 20日 VWAP ({fmt_price(w20_vwap)} 元) 止跌再行佈局{watch_note}。</div>
                </div>
                """

        # 6. 組裝分點頁籤 (Tabs)
        tab_buttons = ""
        period_panels = ""
        first_tab = True

        for w, m in windows_data:
            active_cls = "active" if first_tab else ""
            tab_buttons += f'<button class="tab-btn {active_cls}" id="btn-{w}" onclick="openTab(\'{w}\')">{w} 日週期</button>'

            buy_tbody = ""
            for b in m.get("top_buyers", []):
                tags_badge = self._build_tag_badges(b.get("tags", []))
                dt_sh = b.get("matched_dt", 0) if w == 1 else 0
                b_buy_sh, b_sell_sh = b.get("buy_shares", 0), b.get("sell_shares", 0)
                dt_badge = (
                    f'<span style="display:inline-block;background:#fef3c7;color:#b45309;font-size:0.72rem;padding:1px 6px;border-radius:4px;font-weight:600;margin-left:4px;" title="當日買進 {b_buy_sh:,} / 賣出 {b_sell_sh:,} 張">⚡雙向沖 {dt_sh:,}張</span>'
                    if dt_sh > 0 else ""
                )
                buy_tbody += f"""
                <tr>
                    <td><strong>#{b.get('rank', '-')}</strong></td>
                    <td>{b.get('broker_name', '')} {tags_badge}{dt_badge}</td>
                    <td style="text-align:right;" class="val-red">+{b.get('net_shares', 0):,}</td>
                    <td style="text-align:right;">{b.get('ratio', 0.0):.2f}%</td>
                </tr>
                """

            sell_tbody = ""
            for s in m.get("top_sellers", []):
                tags_badge = self._build_tag_badges(s.get("tags", []))
                dt_sh = s.get("matched_dt", 0) if w == 1 else 0
                s_buy_sh, s_sell_sh = s.get("buy_shares", 0), s.get("sell_shares", 0)
                dt_badge = (
                    f'<span style="display:inline-block;background:#fef3c7;color:#b45309;font-size:0.72rem;padding:1px 6px;border-radius:4px;font-weight:600;margin-left:4px;" title="當日買進 {s_buy_sh:,} / 賣出 {s_sell_sh:,} 張">⚡雙向沖 {dt_sh:,}張</span>'
                    if dt_sh > 0 else ""
                )
                sell_tbody += f"""
                <tr>
                    <td><strong>#{s.get('rank', '-')}</strong></td>
                    <td>{s.get('broker_name', '')} {tags_badge}{dt_badge}</td>
                    <td style="text-align:right;" class="val-green">-{s.get('net_shares', 0):,}</td>
                    <td style="text-align:right;">{s.get('ratio', 0.0):.2f}%</td>
                </tr>
                """

            panel = f"""
            <div id="panel-{w}" class="period-panel {active_cls}">
                <div class="table-container">
                    <div class="table-box">
                        <div class="table-header-title buyer-title">
                            <span>🔴 前 5 大買超券商</span>
                            <span>買方前五佔比: {m.get('buy_concentration_top5', 0.0):.2f}%</span>
                        </div>
                        <table class="broker-table">
                            <thead>
                                <tr>
                                    <th style="width:12%;">名次</th>
                                    <th>券商分點名稱</th>
                                    <th style="text-align:right;width:25%;">淨買超</th>
                                    <th style="text-align:right;width:20%;">比重</th>
                                </tr>
                            </thead>
                            <tbody>
                                {buy_tbody}
                            </tbody>
                        </table>
                    </div>
                    <div class="table-box">
                        <div class="table-header-title seller-title">
                            <span>🟢 前 5 大賣超券商</span>
                            <span>賣方前五佔比: {m.get('sell_concentration_top5', 0.0):.2f}%</span>
                        </div>
                        <table class="broker-table">
                            <thead>
                                <tr>
                                    <th style="width:12%;">名次</th>
                                    <th>券商分點名稱</th>
                                    <th style="text-align:right;width:25%;">淨賣超</th>
                                    <th style="text-align:right;width:20%;">比重</th>
                                </tr>
                            </thead>
                            <tbody>
                                {sell_tbody}
                            </tbody>
                        </table>
                    </div>
                </div>
            </div>
            """
            period_panels += panel
            first_tab = False

        # 7. 轉換 Markdown 並套用全套視覺語意文字高亮！
        base_ai_html = markdown.markdown(ai_markdown, extensions=["tables", "fenced_code"])
        enhanced_ai_html = self.enhance_text_semantics(base_ai_html, all_brokers)

        now = datetime.now(_TW_TZ)
        generated_at_minute = now.strftime("%Y-%m-%d %H:%M")
        generated_at_sec = now.strftime("%Y-%m-%d %H:%M:%S")

        kline_section_html = self._build_kline_section(stock_label, prof.get("kline_data"))
        dispersion_section_html = self._build_dispersion_section(stock_label, metrics.get("dispersion_summary", {}))
        smart_brokers_html = self._build_smart_brokers_section(metrics.get("smart_brokers", {}))
        news_list = (metrics.get("news_by_mode") or {}).get(mode, metrics.get("news_items", []))
        resonance = (metrics.get("resonance_by_mode") or {}).get(mode, metrics.get("chip_news_resonance", {}))
        news_section_html = self._build_news_section(news_list, resonance, mode=mode)
        chip_events_card_html = self._build_chip_events_section(metrics)
        whale_intent_card_html = self._build_whale_intent_section(metrics)
        range_swing_card_html = self._build_range_swing_section(metrics)

        return HTML_DASHBOARD_TEMPLATE.format(
            stock_id=stock_id,
            trade_date=trade_date,
            ref_price=ref_price_str,
            price_label=derived["price_label"],
            ai_source_label=ai_source_label,
            sector=sector,
            report_title=report_title,
            mode_badge_html=mode_badge_html,
            radar_cards_html=radar_cards_html,
            matrix_section_title=matrix_section_title,
            dispersion_section_html=dispersion_section_html,
            smart_brokers_html=smart_brokers_html,
            news_section_html=news_section_html,
            ai_section_title=ai_section_title,
            kline_section_html=kline_section_html,
            generated_at_minute=generated_at_minute,
            macro_alert_html=macro_alert_html,
            chip_events_card_html=chip_events_card_html,
            whale_intent_card_html=whale_intent_card_html,
            range_swing_card_html=range_swing_card_html,
            matrix_rows=matrix_rows,
            hero_decision_html=hero_decision_html,
            tabs_buttons=tab_buttons,
            period_panels=period_panels,
            ai_content=enhanced_ai_html,
            generated_at=generated_at_sec
        )

    def build_prompt(self, metrics: Dict[str, Any], mode: str = "daily") -> str:
        """高密度結構化 Prompt 生成器 (已針對日報與週報壓縮 ~45% Input Token 並強化 1 年回測高手基因與權威財經新聞共振解析)"""
        stock_id = metrics.get("stock_id", "")
        stock_name = metrics.get("stock_name", "")
        stock_label = f"{stock_id} {stock_name}" if stock_name and stock_name != stock_id else stock_id
        trade_date = metrics.get("trade_date", "")
        ref_price = metrics.get("reference_price", 0.0)
        ref_p_str = fmt_price(ref_price)
        inst = metrics.get("institutional_summary", {})
        margin = metrics.get("margin_summary", {})
        sbl = metrics.get("sbl_summary", {})
        disp = metrics.get("dispersion_summary", {})
        prof = metrics.get("profile_summary", {})
        macro_signals = metrics.get("macro_signals", [])
        derived = metrics.get("derived_signals") or derive_signals(metrics, merge_thresholds(None))

        smart_brokers = metrics.get("smart_brokers", {})
        hoarders = smart_brokers.get("hoarders", [])
        swing_masters = smart_brokers.get("swing_masters", [])
        hoarders_summary = ", ".join([f"{h['broker_name']}({h['period']}D+{h['net_shares']:,}張/{h['ratio']}%,純度{h['purity']:.0f}%)" for h in hoarders[:3]]) or "無單一高純度囤貨分點"
        swing_summary = "；".join([f"{s['broker_name']}[{s['role']}: {s.get('plain_summary') or s.get('desc', '')}]" for s in swing_masters[:4]]) or "維持常態換手"

        news_list = (metrics.get("news_by_mode") or {}).get(mode, metrics.get("news_items", []))
        sorted_prompt_news = sorted(news_list or [], key=self._get_news_sort_key, reverse=True)
        resonance = (metrics.get("resonance_by_mode") or {}).get(mode, metrics.get("chip_news_resonance", {}))
        res_summary = f"{resonance.get('label', '中性')}: {resonance.get('desc', '')}" if resonance else "中性觀察"
        news_summary = "；".join(
            [
                f"({i+1})[{(n.get('pub_date') or n.get('published_at') or '')[:10]}|{n.get('scope') or n.get('category_label') or '新聞'}|{n.get('sentiment') or n.get('sentiment_label') or '動態'}|{n.get('source','')}] {n.get('title','')}"
                + (f" ({n.get('summary','')[:70]}...)" if n.get("summary") else "")
                for i, n in enumerate(sorted_prompt_news[:5])
            ]
        ) or "近期無特殊重大個股新聞"
        data_warnings = metrics.get("data_warnings", []) or []
        warnings_line = "；".join(data_warnings) if data_warnings else "無（各來源日期同步）"
        dt_info = metrics.get("day_trade_summary", {}) or {}
        dt_prompt = f"{dt_info.get('day_trade_ratio'):.1f}%({dt_info.get('day_trade_lots', 0):,}張)" if dt_info.get("day_trade_ratio") is not None else "N/A"
        rev_info = metrics.get("revenue_summary", {}) or {}
        rev_prompt = f"{rev_info.get('rev_month','')} YoY {rev_info.get('rev_yoy',0):+.1f}%/MoM {rev_info.get('rev_mom',0):+.1f}%" if rev_info.get("rev_month") else "N/A"
        qf_info = metrics.get("quarterly_financials", {}) or {}
        if qf_info.get("available"):
            qf_prompt = qf_info.get("compact_text", "") + (f" ({qf_info.get('tag')}: {qf_info.get('alert_text')})" if qf_info.get("tag") else "")
        else:
            qf_prompt = "暫無季報資料"
        inst_trend_prompt = f"外資連{inst.get('foreign_streak', 0):+d}日(5D:{inst.get('foreign_5d', 0):+,}/20D:{inst.get('foreign_20d', 0):+,}) | 投信連{inst.get('trust_streak', 0):+d}日(5D:{inst.get('trust_5d', 0):+,}/20D:{inst.get('trust_20d', 0):+,})"

        gov_disc = metrics.get("gov_discretionary_summary", {}) or {}
        gov_info = gov_disc.get("gov_banks", {}) or {}
        disc_info = gov_disc.get("discretionary", {}) or {}
        gov_line_daily = (
            f"1D={gov_info.get('net_1d', 0):+,}張, 5D={gov_info.get('net_5d', 0):+,}張 ({gov_info.get('action_label', '中性')})"
            if gov_info else "中性常態進出"
        )
        disc_line_daily = (
            f"1D={disc_info.get('net_1d', 0):+,}張, 5D={disc_info.get('net_5d', 0):+,}張, 20D={disc_info.get('net_20d', 0):+,}張 ({disc_info.get('action_label', '中性')})"
            if disc_info else "中性常態進出"
        )
        gov_line_weekly = (
            f"5D={gov_info.get('net_5d', 0):+,}張, 20D={gov_info.get('net_20d', 0):+,}張 ({gov_info.get('action_label', '中性')})"
            if gov_info else "中性常態進出"
        )
        disc_line_weekly = (
            f"5D={disc_info.get('net_5d', 0):+,}張, 20D={disc_info.get('net_20d', 0):+,}張 ({disc_info.get('action_label', '中性')})"
            if disc_info else "中性常態進出"
        )
        etf_reb = metrics.get("etf_rebalance_summary", {}) or {}
        ce_ai = metrics.get("chip_events", {}) or {}
        etf_prompt = ce_ai.get("ai_summary_text") or etf_reb.get("summary_text") or "非主要被動/高股息ETF成分股"
        cb_sum = metrics.get("cb_summary", {}) or {}
        cb_prompt = f"{cb_sum.get('tag', '')} ({cb_sum.get('summary_text', '')})" if cb_sum.get("has_active_cb") else "無流通可轉債"
        cw_sum = metrics.get("custom_broker_watch", {}) or {}
        custom_watch_prompt = cw_sum.get("prompt_summary") or "無專屬關鍵分點追蹤清單"
        wi_sum = metrics.get("whale_intent", {}) or {}
        wi_prompt = (
            wi_sum.get("prompt_summary")
            if wi_sum.get("detected")
            else (wi_sum.get("blocked_reason") or "無明顯主力鎖倉便車訊號")
        )
        sbl_forensics_p = sbl.get("deal_forensics") or {}
        sbl_forensics_suffix = (
            f" | 🔎t13sa710明細透視:{sbl_forensics_p['prompt_summary']}"
            if sbl_forensics_p.get("available") and sbl_forensics_p.get("prompt_summary")
            else ""
        )
        ign = derived.get("ignition") or {}
        ign_prompt = f"{ign['label']} — {ign['desc']}" if ign.get("code", "none") != "none" else "無異常放量起漲訊號"

        if mode == "daily":
            m1 = metrics.get("windows_metrics", {}).get(1, {})
            m5 = metrics.get("windows_metrics", {}).get(5, {})
            b1_str = ", ".join([f"{b['broker_name']}(+{b['net_shares']}張" + (f"/雙向沖{b['matched_dt']}張" if b.get('matched_dt', 0) > 0 else "") + f"/{b['tags']})" for b in m1.get("top_buyers", [])[:3]])
            s1_str = ", ".join([f"{s['broker_name']}(-{s['net_shares']}張" + (f"/雙向沖{s['matched_dt']}張" if s.get('matched_dt', 0) > 0 else "") + f"/{s['tags']})" for s in m1.get("top_sellers", [])[:3]])
            b5_str = ", ".join([f"{b['broker_name']}(+{b['net_shares']}張/{b['tags']})" for b in m5.get("top_buyers", [])[:3]])
            s5_str = ", ".join([f"{s['broker_name']}(-{s['net_shares']}張/{s['tags']})" for s in m5.get("top_sellers", [])[:3]])

            tech = metrics.get("technical_summary", {})
            tech_desc = (
                f"5MA={fmt_price(tech.get('ma5', 0))}, 20MA={fmt_price(tech.get('ma20', 0))}, 60MA={fmt_price(tech.get('ma60', 0))}, "
                f"量比={derived['volume']['text']}, 均線={derived['ma']['label']}({derived['ma']['desc']})"
            )

            return f"""# 台股當日籌碼戰術快報 ({stock_label} | {trade_date} | {derived['price_label']}:{ref_p_str}元)
[量化事實(嚴禁矛盾)]
- 法人: 外資{inst.get('foreign_buy_net', 0):+,}/投信{inst.get('investment_trust_net', 0):+,}/自營{inst.get('dealer_net', 0):+,}/合計{inst.get('institutional_total_net', 0):+,}張 ({derived['inst']['label']}:{derived['inst']['desc']}) | 連買賣趨勢: {inst_trend_prompt}
- 📅ETF成分股與換股窗口: {etf_prompt}
- 📌可轉債(CB)籌碼狀態: {cb_prompt}
- 👁️專屬關鍵分點追蹤異動: {custom_watch_prompt}
- 🚗大戶意圖／搭便車偵測: {wi_prompt}
- 🏛️八大官股與代操: 官股({gov_line_daily}) | 代操({disc_line_daily})
- 資券與集保(TDCC): 融資{margin.get('margin_diff', 0):+,}張(餘{margin.get('margin_balance', 0):,}) | >200張主力={disp.get('over_200_ratio', disp.get('concentration_ratio', 0)):.1f}%({disp.get('over_200_diff', disp.get('concentration_diff', 0)):+.2f}%) | <10張散戶={disp.get('under_10_ratio', 0):.1f}%({disp.get('under_10_diff', 0):+.2f}%)
- 🏦借券與借券賣出: 借券餘{sbl.get('sbl_borrow_balance', 0):,}張({sbl.get('sbl_borrow_diff', 0):+,}) | 借券賣出餘{sbl.get('sbl_sell_balance', 0):,}張({sbl.get('sbl_sell_diff', 0):+,}, 5D累計:{sbl.get('sbl_sell_5d_diff', 0):+,}, 當日賣{sbl.get('sbl_sell_today', 0)}/還{sbl.get('sbl_sell_return', 0)}) -> 系統判讀:{derived.get('sbl', {}).get('label', '中性')}({derived.get('sbl', {}).get('desc', '')}){sbl_forensics_suffix}
- 技術與基本面: {tech_desc} | 真實當沖比={dt_prompt} | 最新月營收={rev_prompt} | 季報毛利/營益/EPS={qf_prompt} | 60D籌碼密集峰(POC)={prof.get('poc_low', 0)}~{prof.get('poc_high', 0)}元(佔比{prof.get('poc_volume_ratio', 0)}%)
- 🔥量比價先行偵測: {ign_prompt}
- ⚠️系統宏觀與大戶校正警示: {'; '.join(macro_signals[:6]) if macro_signals else '中性'}
- ⏳資料新鮮度提醒: {warnings_line}
- 🔒長線囤貨大戶: {hoarders_summary}
- 🎯1年回測認證波段高手: {swing_summary}
- 1D主力: VWAP={fmt_price(m1.get('vwap_buy_cost', 0.0))}元({m1.get('bias_pct', 0.0):+.2f}%), 買前3:[{b1_str}], 賣前3:[{s1_str}], 警示:{'; '.join(m1.get('behavior_flags', [])) or '無'}
- 5D主力: VWAP={fmt_price(m5.get('vwap_buy_cost', 0.0))}元({m5.get('bias_pct', 0.0):+.2f}%), 買前3:[{b5_str}], 賣前3:[{s5_str}]
- 📰近期Top5權威財經新聞: {news_summary}
- 💡消息✕籌碼共振檢驗: {res_summary}

請以台股實戰操盤手視角輸出精煉 Markdown (380~520字)，並嚴格區分【客觀事實（官方財報／營收／分點與資券數據）】與【AI 推論】，不得將推測寫成已知事實:
1. **當日多空動態與技術/籌碼共振**(須與上方系統判定一致；若正值 ETF 換股／權重調整窗口，須明確區分投信買賣超是『規則性調權重』還是『基本面看多／看空』，並給出調整期前後的操作因應)
2. **關鍵分點、1年認證波段高手、官股代操與新聞催化劑交叉驗證**(點名1年回測高手歷史勝率與近5日動作，剖析八大官股逆勢/調節態度與委外代操席位囤貨或結算動向，並檢驗當日Top5新聞屬利多真吸籌、利多出盡逢高調節或利空測試洗盤)
3. **🥊 多空強制辯論（Bull vs Bear）**：
   - `🔴 多方最強論點`（僅限引用實際集保／分點／均線／毛利率事實）
   - `🟢 空方最致命反證`（強制逐一檢視 CB 券償、賣頂高手出貨、季毛利率連降或背離、ETF 換股失真、現增折價賣壓、隔日沖）
   - `⚖️ 勝出結論`（明示此為 AI 推論）
4. **明日早盤實戰操盤劇本**(開高因應、平盤/回檔之5D VWAP即時防守價與停損點；若「專屬關鍵分點追蹤異動」出現大額訊號，務必點名該分點並說明後續可能走勢與進出場建議；若 `🚗大戶意圖／搭便車偵測` 命中 `主力借資鎖倉`，須明確區分「特定大實戶借融資多日鎖倉（可評估搭便車＋嚴守主力成本與跳車分點）」與「散戶盲目融資追高」，嚴禁混為一談；若 t13sa710 借券透視判定為「外資低息調帳／展期（年息<=0.10%且借券賣出未動）」，須明確告知讀者此非搶券砸盤、改盯後續單日借券賣出；若為「高息搶券空襲／備戰」，則須明確提示風險與因應)
"""

        else:  # weekly (矩陣式壓縮 Prompt，省下 50% Input Token)
            matrix_lines = ["|週期|買方VWAP(乖離)|買前5%/賣前5%/淨集中%|買超前3|賣超前3|", "|---|---|---|---|---|"]
            for w, m in sorted(metrics.get("windows_metrics", {}).items()):
                vwap = fmt_price(m.get("vwap_buy_cost", 0.0))
                bias = m.get("bias_pct", 0.0)
                b_str = ",".join([f"{b['broker_name']}(+{b['net_shares']})" for b in m.get("top_buyers", [])[:3]])
                s_str = ",".join([f"{s['broker_name']}(-{s['net_shares']})" for s in m.get("top_sellers", [])[:3]])
                matrix_lines.append(
                    f"|{w}D|{vwap}({bias:+.1f}%)|{m.get('buy_concentration_top5',0):.1f}%/{m.get('sell_concentration_top5',0):.1f}%/{m.get('net_concentration',0):+.1f}%|{b_str}|{s_str}|"
                )
            matrix_md = "\n".join(matrix_lines)

            return f"""# 台股機構籌碼戰略週報 ({stock_label} | {trade_date} | {derived['price_label']}:{ref_p_str}元 | {prof.get('sector', '台股')})
[宏觀與1年回測主力結構(嚴禁矛盾)]
- 法人: 外資{inst.get('foreign_buy_net', 0):+,}/投信{inst.get('investment_trust_net', 0):+,}/合計{inst.get('institutional_total_net', 0):+,}張 ({derived['inst']['label']}), 外資持股{inst.get('foreign_ratio', 0)}% | 連買賣趨勢: {inst_trend_prompt}
- 📅ETF成分股與換股窗口: {etf_prompt}
- 📌可轉債(CB)籌碼狀態: {cb_prompt}
- 👁️專屬關鍵分點追蹤異動: {custom_watch_prompt}
- 🚗大戶意圖／搭便車偵測: {wi_prompt}
- 🏛️八大官股與代操波段結構: 官股={gov_line_weekly} | 代操={disc_line_weekly}
- 資券與集保(TDCC): 融資餘{margin.get('margin_balance', 0):,}張({margin.get('margin_diff', 0):+,}) | >200張大戶={disp.get('over_200_ratio', disp.get('concentration_ratio', 0)):.1f}%(週{disp.get('over_200_diff', disp.get('concentration_diff', 0)):+.2f}%, {disp.get('over_200_count', 0)}人) | <10張散戶={disp.get('under_10_ratio', 0):.1f}%(週{disp.get('under_10_diff', 0):+.2f}%, {disp.get('under_10_count', 0)}人) | 千張大戶={disp.get('major_holder_ratio', 0)}%
- 🏦借券與借券賣出: 借券餘{sbl.get('sbl_borrow_balance', 0):,}張({sbl.get('sbl_borrow_diff', 0):+,}) | 借券賣出餘{sbl.get('sbl_sell_balance', 0):,}張({sbl.get('sbl_sell_diff', 0):+,}, 5D累計:{sbl.get('sbl_sell_5d_diff', 0):+,}, 賣{sbl.get('sbl_sell_today', 0)}/還{sbl.get('sbl_sell_return', 0)}) -> 系統判讀:{derived.get('sbl', {}).get('label', '中性')}({derived.get('sbl', {}).get('desc', '')}){sbl_forensics_suffix}
- 60D籌碼密集峰(POC): {prof.get('poc_low', 0)}~{prof.get('poc_high', 0)}元 (量佔比{prof.get('poc_volume_ratio', 0)}%) | 真實當沖比={dt_prompt} | 最新月營收={rev_prompt} | 季報毛利/營益/EPS={qf_prompt} | 估值: PE={prof.get('pe_ratio', 'N/A')}, PB={prof.get('pb_ratio', 'N/A')}, 殖利率={prof.get('yield_pct', 'N/A')}%
- 🔥量比價先行偵測: {ign_prompt}
- ⏳資料新鮮度提醒: {warnings_line}
- 🔒長線囤貨大戶(120~240D): {hoarders_summary}
- 🎯1年回測認證波段高手: {swing_summary}
- 📰本週Top5權威財經新聞: {news_summary}
- 💡消息✕籌碼共振檢驗: {res_summary}
- 系統宏觀訊號: {'; '.join(macro_signals) if macro_signals else '中性'}

[全週期主力成本與集中度矩陣]
{matrix_md}

請以機構籌碼分析師視角輸出結構化 Markdown 週報 (700~920字)，並嚴格區分【客觀事實（官方財報／數據）】與【AI 推論】:
1. **集保大戶週趨勢與融資對沖結構驗證**
2. **多週期主力成本階梯(20/60/120/240D VWAP) ✕ 60日籌碼峰(POC)支撐壓力位階**
3. **關鍵分點深度解析 ✕ 官股代操動態 ✕ 本週Top5權威財經新聞交叉驗證(長線囤貨大戶鎖碼底氣、八大官股護盤/提款訊號、委外代操長線鎖碼、1年歷史認證波段高手最新動向與消息面共振/背離檢驗)**
4. **🥊 多空強制辯論（Bull vs Bear）**：列出 `🔴 多方最強論點`、`🟢 空方最致命反證`（CB 券償、季毛利率背離／連降、賣頂高手、ETF 換股、現增折價）與 `⚖️ 勝出結論`
5. **下週波段實戰操盤指引(多空態勢、關鍵破位停損價與突破加碼點；若「專屬關鍵分點追蹤異動」出現大額訊號，務必點名並推演後續走勢與進出場建議；若正值 ETF 換股／權重調整窗口，須區分規則性調權重與真實基本面動向，並提醒生效／過渡期前後之因應；若 t13sa710 借券透視判定為「外資低息調帳／展期（年息<=0.10%且借券賣出未動）」，須明確告知讀者此非搶券砸盤、改盯後續單日借券賣出；若為「高息搶券空襲／備戰」，則須明確提示風險與因應)**
"""

    def generate_report(
        self,
        metrics: Dict[str, Any],
        mode: str = "daily",
        force_ai: bool = False,
        ai_policy_override: Optional[str] = None,
    ) -> str:
        """
        生成報告 (支援四層省流機制):
        - ai_policy == 'cached' (預設): 同股、同日、同模式且數據指紋未變動時，100% 命中 SQLite 快取 (0 Token)
        - ai_policy == 'signal_only': 僅當觸發重大籌碼/高手/技術異動時呼叫 Gemini，平淡日自動使用本地零矛盾量化引擎 (0 Token)
        - ai_policy == 'local': 100% 使用本地零矛盾量化引擎 (0 Token)
        """
        mode_label = "每日戰術快報" if mode == "daily" else "週末戰略週報"
        stock_id = metrics.get("stock_id", "stock")
        trade_date = metrics.get("trade_date", datetime.now().strftime("%Y-%m-%d"))
        policy = ai_policy_override or self.ai_policy or "cached"
        data_hash = self._compute_data_hash(metrics, mode)

        logger.info(f"正在生成 {stock_id} 【{mode_label}】 (AI策略: {policy}, 指紋: {data_hash[:8]})...")

        report_markdown = None
        ai_source_label = "本地量化引擎 (0-Token)"

        # Layer 1: 優先檢查 SQLite AI 報告快取 (同日且核心數據指紋未變 -> 0 Token 秒讀)
        if self.db is not None and not force_ai and policy != "local":
            cached_rep = self.db.get_ai_report_cache(stock_id, trade_date, mode, data_hash)
            if cached_rep and cached_rep.get("ai_markdown"):
                report_markdown = cached_rep["ai_markdown"]
                base_lbl = cached_rep.get("ai_source_label", f"Gemini ({self.model_name})")
                ai_source_label = f"{base_lbl} ⚡[SQLite快取複用 0-Token]" if "快取" not in base_lbl else base_lbl
                logger.info(
                    f"⚡ [AI Cache Hit] {stock_id} ({mode}, {trade_date}) 數據指紋未變動，"
                    f"直接載入 SQLite 快取報告 (節省 100% Gemini Token)"
                )

        # Layer 4: 根據 ai_policy 決定是否呼叫 Gemini API
        if not report_markdown:
            should_call_ai = False
            if policy == "local" or not self.client:
                should_call_ai = False
                ai_source_label = "本地量化引擎 (Local 0-Token)"
            elif policy == "signal_only":
                mat = metrics.get("material_signal", {})
                if mat.get("is_material", False) or mode == "weekly":
                    should_call_ai = True
                    logger.info(
                        f"🔥 [Signal Triggered] {stock_id} 觸發重大訊號 ({', '.join(mat.get('reasons', ['週報深度解析']))})，啟動 Gemini 深度分析"
                    )
                else:
                    should_call_ai = False
                    ai_source_label = "本地量化引擎 (平淡日智慧省流 0-Token)"
                    logger.info(f"🌱 [Signal Quiet] {stock_id} 今日無極端主力/技術異動，自動採用本地零矛盾量化快報 (0 Token)")
            else:  # 'cached'
                should_call_ai = True

            ai_failed = False
            ai_err_msg = ""
            if should_call_ai and self.client:
                prompt = self.build_prompt(metrics, mode=mode)
                models_to_try = [self.model_name]
                if self.model_name != "gemini-2.5-flash":
                    models_to_try.append("gemini-2.5-flash")
                tried_fallback = False
                for active_model in models_to_try:
                    for attempt in range(1, 3):
                        try:
                            response = self.client.models.generate_content(
                                model=active_model,
                                contents=prompt
                            )
                            report_markdown = response.text
                            ai_source_label = (
                                f"Gemini ({active_model})"
                                + (" [自動切換備援模型]" if active_model != self.model_name else "")
                            )
                            if self.db is not None and report_markdown:
                                self.db.save_ai_report_cache(
                                    stock_id, trade_date, mode, data_hash, ai_source_label, report_markdown
                                )
                            break
                        except Exception as e:
                            ai_err_msg = f"{type(e).__name__}: {str(e)[:180]}"
                            logger.warning(f"Gemini API ({active_model}) 呼叫第 {attempt} 次遇到異常: {e}")
                            is_404 = ("404" in str(e)) or ("NOT_FOUND" in str(e).upper())
                            if is_404 and active_model != models_to_try[-1]:
                                logger.warning(f"偵測到模型 {active_model} 不可用 (404)，立即切換備援模型 {models_to_try[-1]}")
                                tried_fallback = True
                                break
                            if attempt < 2:
                                time.sleep(2)
                    if report_markdown:
                        break
                    if not tried_fallback:
                        break
                if not report_markdown:
                    ai_failed = True
                    ai_source_label = "⚠️ 本地量化備援 (Gemini 暫時異常)"
                    logger.warning(f"Gemini 失敗，本次改用本地量化備援（不寫入快取）: {ai_err_msg}")

            metrics["ai_meta"] = {
                "source": ai_source_label,
                "model": self.model_name,
                "fallback": bool(ai_failed),
                "error": ai_err_msg if ai_failed else "",
            }
        else:
            metrics["ai_meta"] = {
                "source": ai_source_label,
                "model": self.model_name,
                "fallback": False,
                "error": "",
            }

        if not report_markdown:
            report_markdown = self._generate_fallback_markdown(metrics, mode=mode)
            if self.db is not None and policy == "signal_only" and not ai_failed:
                self.db.save_ai_report_cache(
                    stock_id, trade_date, mode, data_hash, ai_source_label, report_markdown
                )

        date_clean = trade_date.replace("-", "")

        # 依各股代碼與月份分類存放 (例如: reports/2301/2026-10/)
        month_str = trade_date[:7] if len(trade_date) >= 7 and "-" in trade_date else datetime.now(_TW_TZ).strftime("%Y-%m")
        target_dir = os.path.join(self.output_dir, stock_id, month_str)
        os.makedirs(target_dir, exist_ok=True)

        file_prefix = "daily_report" if mode == "daily" else "weekly_report"
        dashboard_html = self.build_dashboard_html(
            metrics,
            report_markdown,
            mode=mode,
            ai_source_label=ai_source_label,
        )
        html_path = os.path.join(target_dir, f"{file_prefix}_{stock_id}_{date_clean}.html")
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(dashboard_html)

        logger.info(f"【{mode_label}】已成功產出 HTML 儀表板: {html_path}")
        return report_markdown
