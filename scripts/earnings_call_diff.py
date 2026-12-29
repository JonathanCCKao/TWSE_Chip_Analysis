"""
On-Demand Earnings-Call 2-Quarter Diff Tool (`markitdown` + Chip Cross-Check)
=============================================================================
Standalone CLI tool (NOT wired into daily/intraday cloud workflows — zero bloat
to `requirements.txt`). Compares a company's previous-quarter vs current-quarter
earnings-call presentations / transcripts (PDF / PPTX / DOCX / MD / TXT),
strictly separating:
  1. Official statements / objective facts (上季原話 vs 本季原話)
  2. Tone / guidance shift flags (轉樂觀 / 持平 / 轉保守)
  3. Cross-check against latest TWSE chip & quarterly margin cache (Inference)

Usage:
  python scripts/earnings_call_diff.py --stock 2301 --prev q2.pdf --curr q3.pdf
  python scripts/earnings_call_diff.py --stock 2301 --prev q2.md --curr q3.md --no-ai
"""

from __future__ import annotations

import argparse
import datetime
import html
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TW_TZ = datetime.timezone(datetime.timedelta(hours=8))

KEY_TOPIC_KEYWORDS = [
    ("毛利率", ("毛利率", "毛利", "gross margin")),
    ("營益率 / 費用", ("營益率", "營業利益", "費用率", "operating margin")),
    ("產能利用率 / 擴產", ("產能", "稼動", "擴產", "資本支出", "capex")),
    ("展望 / 指引", ("展望", "指引", "預期", "outlook", "guidance", "需求", "拉貨")),
    ("存貨 / 訂單", ("庫存", "存貨", "能見度", "訂單", "backlog")),
    ("匯率 / 風險", ("匯率", "關稅", "逆風", "壓力", "風險", "競爭")),
]


def extract_document_markdown(path: Path) -> Tuple[str, str]:
    """Convert PDF/PPTX/DOCX/MD/TXT to clean Markdown text. Returns `(text, extractor_source)`."""
    if not path.exists():
        raise FileNotFoundError(f"找不到檔案: {path}")
    ext = path.suffix.lower()
    if ext in (".md", ".txt", ".csv"):
        return path.read_text(encoding="utf-8", errors="ignore").strip(), "plaintext"

    try:
        from markitdown import MarkItDown  # type: ignore

        md = MarkItDown()
        res = md.convert(str(path))
        text = str(getattr(res, "text_content", "") or "").strip()
        if text:
            return text, "markitdown"
    except ImportError:
        pass
    except Exception as exc:
        raise RuntimeError(f"markitdown 解析失敗 ({path.name}): {exc}") from exc

    if ext == ".pdf":
        try:
            from pypdf import PdfReader  # type: ignore

            reader = PdfReader(str(path))
            pages = [(p.extract_text() or "").strip() for p in reader.pages]
            joined = "\n\n".join(pg for pg in pages if pg)
            if joined:
                return joined, "pypdf"
        except ImportError:
            pass

    raise RuntimeError(
        f"無法解析 {path.name}：請先執行 `pip install \"markitdown[pdf]\"` 以支援 PDF/PPTX/DOCX 法說簡報解析"
    )


def load_chip_cross_check(stock_id: str, root: Path = ROOT) -> Dict[str, Any]:
    """Read local latest_daily_radar.json + chips.db (read-only) for chip & margin cross-verification."""
    sid = str(stock_id).strip()
    out: Dict[str, Any] = {"stock_id": sid, "stock_name": sid, "daily": {}, "quarterly": {}, "tdcc": {}}
    try:
        from src.stock_resolver import StockResolver

        out["stock_name"] = StockResolver().get_name(sid) or sid
    except Exception:
        pass

    daily_path = root / "reports" / "latest_daily_radar.json"
    if daily_path.exists():
        try:
            raw = json.loads(daily_path.read_text(encoding="utf-8"))
            st = (raw.get("stocks") or {}).get(sid)
            if isinstance(st, dict):
                out["daily"] = {
                    "trade_date": st.get("trade_date") or raw.get("trade_date", ""),
                    "close": st.get("close"),
                    "inst_total": (st.get("inst") or {}).get("total_net"),
                    "margin_diff_5d": (st.get("margin") or {}).get("margin_diff_5d"),
                    "cb_tag": (st.get("cb") or {}).get("tag"),
                    "line_event_alert": (st.get("chip_events") or {}).get("line_alert_text"),
                }
                if st.get("stock_name"):
                    out["stock_name"] = str(st["stock_name"])
        except Exception:
            pass

    db_path = root / "data" / "chips.db"
    if db_path.exists():
        try:
            from src.db import ChipDatabase

            db = ChipDatabase(str(db_path))
            qf = db.get_quarterly_financials_cache(sid, ttl_days=120)
            if qf and qf.get("quarters"):
                out["quarterly"] = qf["quarters"][-1]
            hist = db.get_tdcc_weekly_history(sid, limit=5)
            if hist:
                last = hist[-1]
                prev = hist[0]
                out["tdcc"] = {
                    "week_date": last.get("week_date"),
                    "over_200_ratio": last.get("over_200_ratio"),
                    "over_200_delta": round(float(last.get("over_200_ratio") or 0.0) - float(prev.get("over_200_ratio") or 0.0), 2),
                }
        except Exception:
            pass
    return out


def _extract_topic_snippets(text: str, keywords: Tuple[str, ...], limit: int = 2) -> List[str]:
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.splitlines() if ln.strip()]
    hits: List[str] = []
    for ln in lines:
        low = ln.lower()
        if any(k.lower() in low for k in keywords):
            hits.append(ln[:140])
            if len(hits) >= limit:
                break
    return hits


def _format_chip_summary(chip_ctx: Dict[str, Any]) -> str:
    parts: List[str] = []
    d = chip_ctx.get("daily") or {}
    if d.get("trade_date"):
        parts.append(
            f"盤後({d['trade_date']})：收盤 {d.get('close')}｜法人合計 {d.get('inst_total')}張｜融資5D {d.get('margin_diff_5d')}張"
            + (f"｜CB {d['cb_tag']}" if d.get("cb_tag") else "")
            + (f"｜事件 {d['line_event_alert']}" if d.get("line_event_alert") else "")
        )
    t = chip_ctx.get("tdcc") or {}
    if t.get("week_date"):
        parts.append(f"集保({t['week_date']})：>200張大戶 {t.get('over_200_ratio')}% (近{5}週 {t.get('over_200_delta'):+.2f}%)")
    q = chip_ctx.get("quarterly") or {}
    if q.get("quarter"):
        parts.append(f"最新季報({q['quarter']})：毛利 {q.get('gross_margin_pct')}%｜營益 {q.get('operating_margin_pct')}%｜EPS {q.get('eps')}")
    return "\n".join(f"- {p}" for p in parts) if parts else "- 本地尚無該股最新籌碼／季報快取"


def build_earnings_diff_prompt(
    stock_id: str,
    stock_name: str,
    prev_label: str,
    prev_md: str,
    curr_label: str,
    curr_md: str,
    chip_ctx: Dict[str, Any],
) -> str:
    """Build strict Fact-vs-Inference two-quarter earnings-call comparison prompt."""
    chip_txt = _format_chip_summary(chip_ctx)
    return f"""你是台股產業與籌碼研究員，請比對 **{stock_id} {stock_name}** 兩季法說會內容，**嚴格區分「官方原話／客觀事實（Fact）」與「AI 推論（Inference）」**。

## 最新籌碼與季報交叉背景（Fact）
{chip_txt}

## {prev_label} 原文（節錄）
{prev_md[:12000]}

## {curr_label} 原文（節錄）
{curr_md[:12000]}

請輸出精煉 Markdown（繁體中文）：
1. **3 秒高階結論**：本季法說整體口徑屬「轉樂觀／持平／轉保守」？最關鍵 1 項變化是什麼？（標註為【AI 推論】）
2. **📋 官方原話兩季對照表（Fact）**：欄位為 `主題 | {prev_label} 官方說法 | {curr_label} 官方說法 | 口徑變化`（涵蓋毛利率、營益率/費用、產能/資本支出、展望指引、庫存/風險；沒有提到的明確寫「未提及」，嚴禁腦補）。
3. **⚠️ 消失的說法與新增警告**：上季敢講、本季卻突然不提或改口模糊的項目。
4. **🧠 籌碼交叉印證（Inference）**：對照上方法人、融資、集保與 CB／現增背景，判斷主力是否提前知情（提前卡位 vs 利多倒貨）。
"""


def build_offline_diff_markdown(
    stock_id: str,
    stock_name: str,
    prev_label: str,
    prev_md: str,
    curr_label: str,
    curr_md: str,
    chip_ctx: Dict[str, Any],
    extractor_info: str,
) -> str:
    """Deterministic zero-API Markdown diff table comparing extracted topic snippets."""
    rows: List[str] = [
        f"| 主題 | {prev_label} 官方原話（Fact） | {curr_label} 官方原話（Fact） | 初步狀態 |",
        "| :--- | :--- | :--- | :---: |",
    ]
    for topic, kws in KEY_TOPIC_KEYWORDS:
        p_hits = _extract_topic_snippets(prev_md, kws)
        c_hits = _extract_topic_snippets(curr_md, kws)
        p_txt = "<br>".join(p_hits) if p_hits else "（未提及）"
        c_txt = "<br>".join(c_hits) if c_hits else "（未提及）"
        if p_hits and not c_hits:
            stat = "⚠️ 本季未再提"
        elif not p_hits and c_hits:
            stat = "🆕 本季新增"
        elif p_hits and c_hits:
            stat = "🔍 需比對細節"
        else:
            stat = "—"
        rows.append(f"| **{topic}** | {p_txt} | {c_txt} | {stat} |")

    chip_txt = _format_chip_summary(chip_ctx)
    return (
        f"# {stock_id} {stock_name} — 法說會兩季對照（離線結構化版）\n\n"
        f"> 解析引擎：`{extractor_info}`｜模式：離線關鍵詞對照（Fact Only，無 AI 腦補）\n\n"
        f"## 📋 官方原話主題對照（Fact）\n\n"
        + "\n".join(rows)
        + "\n\n## 🧠 籌碼與季報交叉背景（Fact）\n\n"
        + chip_txt
        + "\n\n## ⚖️ 判讀提示（Inference）\n"
        "- 若「展望／毛利率」於本季突然未再提及或措辭轉保守，且近週大戶減碼或法人連賣，應提高警戒。\n"
        "- 若需語意級轉折判讀，可移除 `--no-ai` 並設定 `GEMINI_API_KEY`（或本機 `Key_No_Release/gemini_key.txt`）執行。\n"
    )


def _call_gemini_if_available(prompt: str) -> Optional[str]:
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        try:
            from src.picks_io import resolve_key_dir

            kf = resolve_key_dir() / "gemini_key.txt"
            if kf.exists():
                api_key = kf.read_text(encoding="utf-8").strip()
        except Exception:
            pass
    if not api_key:
        return None
    try:
        from google import genai

        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(model="gemini-2.5-flash", contents=prompt)
        return str(getattr(resp, "text", "") or "").strip() or None
    except Exception as exc:
        print(f"[WARN] Gemini 法說對照呼叫失敗，改用離線結構化對照: {exc}")
        return None


def _render_html(title: str, md_text: str) -> str:
    try:
        import markdown  # type: ignore

        body = markdown.markdown(md_text, extensions=["tables", "fenced_code"])
    except Exception:
        body = f"<pre>{html.escape(md_text)}</pre>"
    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{html.escape(title)}</title>
  <style>
    body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Noto Sans TC",sans-serif; background:#f3f5f9; color:#111827; line-height:1.6; }}
    .wrap {{ max-width:980px; margin:20px auto; padding:20px 24px; background:#fff; border-radius:12px; box-shadow:0 2px 10px rgba(0,0,0,.05); }}
    table {{ width:100%; border-collapse:collapse; margin:12px 0; font-size:0.9rem; }}
    th, td {{ border:1px solid #e2e8f0; padding:8px 10px; text-align:left; vertical-align:top; }}
    th {{ background:#f8fafc; }}
    blockquote {{ border-left:4px solid #1e3a8a; background:#eff6ff; padding:8px 14px; margin:10px 0; border-radius:6px; }}
  </style>
</head>
<body><div class="wrap">{body}</div></body>
</html>"""


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="On-demand 2-quarter earnings-call diff tool (markitdown + chip cross-check)")
    parser.add_argument("--stock", required=True, help="Stock ID (e.g., 2301)")
    parser.add_argument("--prev", required=True, type=Path, help="Previous-quarter presentation/transcript (PDF/PPTX/DOCX/MD/TXT)")
    parser.add_argument("--curr", required=True, type=Path, help="Current-quarter presentation/transcript (PDF/PPTX/DOCX/MD/TXT)")
    parser.add_argument("--prev-label", default="上季法說", help="Label for previous quarter")
    parser.add_argument("--curr-label", default="本季法說", help="Label for current quarter")
    parser.add_argument("--out-dir", type=Path, default=ROOT / "reports" / "earnings_call", help="Output directory")
    parser.add_argument("--no-ai", action="store_true", help="Skip Gemini API and produce deterministic offline diff")
    args = parser.parse_args(argv)

    sid = str(args.stock).strip()
    prev_md, prev_src = extract_document_markdown(args.prev)
    curr_md, curr_src = extract_document_markdown(args.curr)
    chip_ctx = load_chip_cross_check(sid)
    sname = chip_ctx.get("stock_name") or sid
    extractor_info = f"{prev_src} / {curr_src}"

    result_md: Optional[str] = None
    if not args.no_ai:
        prompt = build_earnings_diff_prompt(sid, sname, args.prev_label, prev_md, args.curr_label, curr_md, chip_ctx)
        result_md = _call_gemini_if_available(prompt)
    if not result_md:
        result_md = build_offline_diff_markdown(
            sid, sname, args.prev_label, prev_md, args.curr_label, curr_md, chip_ctx, extractor_info
        )

    args.out_dir.mkdir(parents=True, exist_ok=True)
    today_ymd = datetime.datetime.now(TW_TZ).strftime("%Y%m%d")
    md_path = args.out_dir / f"diff_{sid}_{today_ymd}.md"
    html_path = args.out_dir / f"diff_{sid}_{today_ymd}.html"
    md_path.write_text(result_md, encoding="utf-8")
    html_path.write_text(_render_html(f"{sid} {sname} 法說兩季對照", result_md), encoding="utf-8")
    print(f"[DONE] 法說會兩季對照已產出 -> {md_path} | {html_path} (解析器={extractor_info})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
