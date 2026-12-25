"""
Fubon Securities Trade Confirmation Email -> Private Portfolio Auto-Sync
=========================================================================
Read-only IMAP scanner restricted strictly to Fubon Securities trade confirmation
emails (`FROM admin@bhu.fbs.com.tw` & subject containing `證券成交回報`).

Security & Privacy:
- Never commits or writes portfolio positions / cost basis to the public Git repo.
- Persists `portfolio_config.json` and `trade_sync_state.json` strictly to:
  1. Private Google Drive folder `_private_portfolio/` (via existing OAuth / SA)
  2. Local backup outside repo: `Key_No_Release/` (when running on local PC)
- Deduplicates every fill by `trade_date:order_id:stock_id:trade_type:shares:price`.
- Sends a concise LINE confirmation push only when new fills or warnings occur.
"""

from __future__ import annotations

import argparse
import copy
import datetime
import email
import imaplib
import json
import logging
import os
import re
import sys
from email.header import decode_header
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from src.line_notifier import send_line_push

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("TradeMailSync")

FUBON_SENDER = "admin@bhu.fbs.com.tw"
PRIVATE_DRIVE_FOLDER = "_private_portfolio"
PORTFOLIO_FILENAME = "portfolio_config.json"
STATE_FILENAME = "trade_sync_state.json"

from src.picks_io import resolve_key_dir, resolve_local_gmail_user

LOCAL_KEY_DIR = resolve_key_dir()
LOCAL_PORTFOLIO_PATH = LOCAL_KEY_DIR / PORTFOLIO_FILENAME
LOCAL_STATE_PATH = LOCAL_KEY_DIR / STATE_FILENAME
LOCAL_GMAIL_PASS_PATH = LOCAL_KEY_DIR / "gmail_app_password.txt"

TW_TZ = datetime.timezone(datetime.timedelta(hours=8))
_STOCK_CELL_RE = re.compile(r"^([1-9]\d{3,5})\s*(.*)$")
_DATE_ZH_RE = re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
_DATE_ISO_RE = re.compile(r"(20\d{2})[-/](\d{1,2})[-/](\d{1,2})")


def _decode_mime_header(raw_val: Optional[str]) -> str:
    if not raw_val:
        return ""
    parts: List[str] = []
    for chunk, charset in decode_header(raw_val):
        if isinstance(chunk, bytes):
            enc = charset or "utf-8"
            try:
                parts.append(chunk.decode(enc, errors="replace"))
            except LookupError:
                parts.append(chunk.decode("utf-8", errors="replace"))
        else:
            parts.append(str(chunk))
    return "".join(parts).strip()


def _extract_html_from_message(msg: email.message.Message) -> str:
    html_parts: List[str] = []
    plain_parts: List[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = (part.get_content_type() or "").lower()
            disp = str(part.get("Content-Disposition") or "").lower()
            if "attachment" in disp:
                continue
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, errors="replace")
            except LookupError:
                text = payload.decode("utf-8", errors="replace")
            if ctype == "text/html":
                html_parts.append(text)
            elif ctype == "text/plain":
                plain_parts.append(text)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, errors="replace")
            except LookupError:
                text = payload.decode("utf-8", errors="replace")
            if (msg.get_content_type() or "").lower() == "text/html":
                html_parts.append(text)
            else:
                plain_parts.append(text)
    return "\n".join(html_parts or plain_parts)


def _extract_trade_date(subject: str, html_text: str) -> str:
    for src in (subject, html_text):
        m = _DATE_ZH_RE.search(src or "")
        if m:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            return f"{y:04d}-{mo:02d}-{d:02d}"
    for src in (subject, html_text):
        m = _DATE_ISO_RE.search(src or "")
        if m:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            return f"{y:04d}-{mo:02d}-{d:02d}"
    return datetime.datetime.now(TW_TZ).strftime("%Y-%m-%d")


def _clean_lots(val: float) -> Any:
    rounded = round(float(val), 4)
    if abs(rounded - round(rounded)) < 1e-6:
        return int(round(rounded))
    return rounded


def make_fill_key(fill: Dict[str, Any]) -> str:
    return (
        f"{fill['trade_date']}:{fill['order_id']}:{fill['stock_id']}:"
        f"{fill['trade_type']}:{int(fill['shares'])}:{float(fill['price']):.2f}"
    )


def parse_fubon_trade_html(html_text: str, subject: str = "") -> List[Dict[str, Any]]:
    """
    Parse Fubon Securities daily trade confirmation HTML email into structured fills.
    Expected table columns (8 cols in `<tr class="bodynews">`):
      股票名稱 | 交易類別 | 成交股數 | 成交單價 | 成交價金 | 委託書編號 | 成交時間 | 備註
    """
    if not html_text:
        return []
    trade_date = _extract_trade_date(subject, html_text)
    soup = BeautifulSoup(html_text, "html.parser")
    fills: List[Dict[str, Any]] = []

    for tr in soup.find_all("tr", class_="bodynews"):
        tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if len(tds) < 7:
            continue
        raw_stk, trade_type, raw_shares, raw_price, raw_amount, order_id, fill_time = [
            x.replace("\xa0", "").strip() for x in tds[:7]
        ]
        note = tds[7].replace("\xa0", "").strip() if len(tds) >= 8 else ""
        m_stk = _STOCK_CELL_RE.match(raw_stk)
        if not m_stk:
            continue
        stock_id = m_stk.group(1).strip()
        stock_name = m_stk.group(2).strip() or stock_id

        try:
            shares = int(float(raw_shares.replace(",", "")))
            price = round(float(raw_price.replace(",", "")), 2)
            amount = int(round(float(raw_amount.replace(",", "")))) if raw_amount else int(round(shares * price))
        except ValueError:
            continue
        if shares <= 0 or price <= 0:
            continue

        is_short = trade_type.startswith("券")
        if is_short:
            side = "short"
        elif "買" in trade_type:
            side = "buy"
        elif "賣" in trade_type:
            side = "sell"
        else:
            side = "unknown"

        fill: Dict[str, Any] = {
            "trade_date": trade_date,
            "stock_id": stock_id,
            "name": stock_name,
            "trade_type": trade_type,
            "side": side,
            "is_short": is_short,
            "shares": shares,
            "lots": round(shares / 1000.0, 4),
            "price": price,
            "amount": amount,
            "order_id": order_id,
            "fill_time": fill_time,
            "note": note,
        }
        fill["key"] = make_fill_key(fill)
        fills.append(fill)

    return fills


def _get_gmail_credentials() -> Tuple[str, str]:
    gmail_user = resolve_local_gmail_user()
    app_pw = (os.environ.get("GMAIL_APP_PASSWORD") or "").strip()
    if not app_pw and LOCAL_GMAIL_PASS_PATH.exists():
        app_pw = LOCAL_GMAIL_PASS_PATH.read_text(encoding="utf-8").strip()
    return gmail_user, app_pw


def fetch_fubon_trade_emails_imap(
    gmail_user: str,
    app_password: str,
    lookback_days: int = 14,
) -> List[Dict[str, Any]]:
    """
    Strictly read-only IMAP scan for Fubon Securities trade confirmation emails.
    Never reads unrelated personal emails.
    """
    if not gmail_user or not app_password:
        raise RuntimeError("缺少 GMAIL_USER 或 GMAIL_APP_PASSWORD，無法連線 IMAP。")

    since_date = (datetime.datetime.now(TW_TZ).date() - datetime.timedelta(days=max(1, lookback_days)))
    # IMAP SINCE requires English month abbreviation (DD-Mon-YYYY) regardless of OS locale
    months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    since_str = f"{since_date.day:02d}-{months[since_date.month - 1]}-{since_date.year:04d}"

    all_fills: List[Dict[str, Any]] = []
    mail = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=25)
    try:
        mail.login(gmail_user, app_password)
        status, _ = mail.select("INBOX", readonly=True)
        if status != "OK":
            raise RuntimeError(f"無法開啟 INBOX（唯讀模式）: {status}")

        typ, data = mail.search(None, f'(FROM "{FUBON_SENDER}" SINCE "{since_str}")')
        if typ != "OK" or not data or not data[0]:
            logger.info(f"ℹ️ 近 {lookback_days} 天查無來自 {FUBON_SENDER} 的成交回報信。")
            return []

        msg_ids = data[0].split()
        logger.info(f"📬 搜尋到 {len(msg_ids)} 封富邦寄件者信件（SINCE {since_str}），開始解析成交回報...")
        for mid in msg_ids:
            ft, msg_data = mail.fetch(mid, "(RFC822)")
            if ft != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                continue
            msg = email.message_from_bytes(msg_data[0][1])
            subject = _decode_mime_header(msg.get("Subject"))
            if "證券成交回報" not in subject:
                continue
            html_body = _extract_html_from_message(msg)
            parsed = parse_fubon_trade_html(html_body, subject=subject)
            if parsed:
                logger.info(f"  ✓ 解析 {subject}：{len(parsed)} 筆成交")
                all_fills.extend(parsed)
    finally:
        try:
            mail.logout()
        except Exception:
            pass

    all_fills.sort(key=lambda x: (x["trade_date"], x["fill_time"], x["order_id"], x["stock_id"]))
    return all_fills


def apply_fills_to_portfolio(
    portfolio: List[Dict[str, Any]],
    fills: List[Dict[str, Any]],
    state: Optional[Dict[str, Any]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any], List[Dict[str, Any]], List[str]]:
    """
    Apply unseen trade fills onto portfolio list (pure function, easy to unit test).
    Returns `(new_portfolio, new_state, applied_fills, warnings)`.
    """
    new_portfolio = copy.deepcopy(portfolio or [])
    new_state = copy.deepcopy(state or {})
    processed_list: List[str] = list(new_state.get("processed_keys") or [])
    processed_set = set(processed_list)
    baseline_date = str(new_state.get("baseline_date") or "").strip()

    applied: List[Dict[str, Any]] = []
    warnings: List[str] = []

    def _find_entry(sid: str) -> Optional[Dict[str, Any]]:
        for item in new_portfolio:
            if str(item.get("stock_id") or "").strip() == sid:
                return item
        return None

    for fill in fills:
        key = str(fill.get("key") or make_fill_key(fill))
        if key in processed_set:
            continue
        t_date = str(fill.get("trade_date") or "")
        if baseline_date and t_date < baseline_date:
            continue

        sid = str(fill["stock_id"]).strip()
        name = str(fill.get("name") or sid).strip()
        side = str(fill.get("side") or "unknown")
        fill_lots = float(fill.get("lots") or 0.0)
        fill_price = float(fill.get("price") or 0.0)
        t_type = str(fill.get("trade_type") or "")

        if fill.get("is_short") or side == "short":
            warnings.append(
                f"{t_date} {sid} {name} {t_type} {_clean_lots(fill_lots)}張@{fill_price:.2f}（融券單不自動改動多單庫存，請手動核對）"
            )
            processed_set.add(key)
            processed_list.append(key)
            continue

        if side == "unknown":
            warnings.append(
                f"{t_date} {sid} {name} 未知交易類別「{t_type}」（{_clean_lots(fill_lots)}張@{fill_price:.2f}），未自動入帳"
            )
            processed_set.add(key)
            processed_list.append(key)
            continue

        entry = _find_entry(sid)
        if side == "buy":
            if entry is None:
                entry = {
                    "stock_id": sid,
                    "name": name,
                    "role": "hold",
                    "lots": _clean_lots(fill_lots),
                    "cost": round(fill_price, 2),
                    "note": f"自動同步：{t_date} {t_type} {_clean_lots(fill_lots)}張@{fill_price:.2f}（待補操作紀律）",
                }
                new_portfolio.append(entry)
            elif entry.get("role") == "hold" and float(entry.get("lots") or 0.0) > 0:
                old_lots = float(entry["lots"])
                old_cost = float(entry.get("cost") or 0.0)
                total_lots = old_lots + fill_lots
                new_cost = ((old_lots * old_cost) + (fill_lots * fill_price)) / total_lots if total_lots > 0 else fill_price
                entry["lots"] = _clean_lots(total_lots)
                entry["cost"] = round(new_cost, 2)
                entry["name"] = entry.get("name") or name
            else:
                entry["role"] = "hold"
                entry["lots"] = _clean_lots(fill_lots)
                entry["cost"] = round(fill_price, 2)
                entry["name"] = entry.get("name") or name
                entry["note"] = f"自動同步轉持倉：{t_date} {t_type} {_clean_lots(fill_lots)}張@{fill_price:.2f}"
            applied.append(fill)
        elif side == "sell":
            if entry is None or entry.get("role") != "hold" or float(entry.get("lots") or 0.0) <= 0:
                warnings.append(
                    f"{t_date} {sid} {name} {t_type} {_clean_lots(fill_lots)}張@{fill_price:.2f}（目前庫存無多單紀錄，請手動確認是否為當沖或漏登）"
                )
            else:
                old_lots = float(entry["lots"])
                rem = old_lots - fill_lots
                if rem < -0.0001:
                    warnings.append(
                        f"{t_date} {sid} {name} {t_type} {_clean_lots(fill_lots)}張 大於紀錄庫存 {_clean_lots(old_lots)}張，已暫歸觀察請核對"
                    )
                    entry["role"] = "watch_buy"
                    entry.pop("lots", None)
                    entry.pop("cost", None)
                    entry["note"] = f"自動同步異常歸零：{t_date} {t_type}@{fill_price:.2f}（賣超庫存，待核對）"
                elif rem <= 0.0001:
                    entry["role"] = "watch_buy"
                    entry.pop("lots", None)
                    entry.pop("cost", None)
                    entry["note"] = f"已於 {t_date} 全數清倉@{fill_price:.2f}，自動轉觀察追蹤"
                else:
                    entry["lots"] = _clean_lots(rem)
                    entry["note"] = f"最新異動：{t_date} {t_type} {_clean_lots(fill_lots)}張@{fill_price:.2f}，剩 {_clean_lots(rem)}張"
                applied.append(fill)

        processed_set.add(key)
        processed_list.append(key)

    # Keep rolling tail of 500 processed keys so state JSON stays tiny
    new_state["processed_keys"] = processed_list[-500:]
    if applied or warnings:
        new_state["last_sync_at"] = datetime.datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S")
    return new_portfolio, new_state, applied, warnings


def _init_gdrive_client() -> Optional[Any]:
    try:
        from src.gdrive_sync import GoogleDriveSync
        gd = GoogleDriveSync()
        if gd.service:
            return gd
        logger.warning("⚠️ Google Drive 服務未就緒，將僅使用本地備份 / PORTFOLIO_JSON。")
    except Exception as exc:
        logger.warning(f"⚠️ 初始化 Google Drive 失敗: {exc}")
    return None


def _load_portfolio_and_state(gd: Optional[Any]) -> Tuple[List[Dict[str, Any]], Dict[str, Any], str]:
    """Load current portfolio and sync state (Priority: Drive -> Local Key_No_Release -> PORTFOLIO_JSON)."""
    portfolio: Optional[List[Dict[str, Any]]] = None
    state: Optional[Dict[str, Any]] = None
    source = "none"

    if gd is not None:
        cloud_p = gd.download_json_content(PORTFOLIO_FILENAME, folder_name=PRIVATE_DRIVE_FOLDER)
        if isinstance(cloud_p, list) and cloud_p:
            portfolio = cloud_p
            source = "gdrive"
        cloud_s = gd.download_json_content(STATE_FILENAME, folder_name=PRIVATE_DRIVE_FOLDER)
        if isinstance(cloud_s, dict):
            state = cloud_s

    if portfolio is None and LOCAL_PORTFOLIO_PATH.exists():
        try:
            loc_p = json.loads(LOCAL_PORTFOLIO_PATH.read_text(encoding="utf-8"))
            if isinstance(loc_p, list) and loc_p:
                portfolio = loc_p
                source = "local"
        except Exception as exc:
            logger.warning(f"⚠️ 讀取本地 {LOCAL_PORTFOLIO_PATH} 失敗: {exc}")

    if state is None and LOCAL_STATE_PATH.exists():
        try:
            loc_s = json.loads(LOCAL_STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(loc_s, dict):
                state = loc_s
        except Exception as exc:
            logger.warning(f"⚠️ 讀取本地 {LOCAL_STATE_PATH} 失敗: {exc}")

    if portfolio is None:
        raw_env = (os.environ.get("PORTFOLIO_JSON") or "").strip()
        if raw_env:
            try:
                env_p = json.loads(raw_env)
                if isinstance(env_p, list) and env_p:
                    portfolio = env_p
                    source = "env"
            except Exception as exc:
                logger.warning(f"⚠️ PORTFOLIO_JSON 解析失敗: {exc}")

    if state is None:
        return portfolio or [], {"processed_keys": [], "_state_missing": True}, source
    return portfolio or [], state, source


def _save_portfolio_and_state(
    gd: Optional[Any],
    portfolio: List[Dict[str, Any]],
    state: Dict[str, Any],
) -> None:
    clean_state = {k: v for k, v in (state or {}).items() if not str(k).startswith("_")}
    if gd is not None:
        pid_p = gd.upload_json_content(PORTFOLIO_FILENAME, portfolio, folder_name=PRIVATE_DRIVE_FOLDER)
        pid_s = gd.upload_json_content(STATE_FILENAME, clean_state, folder_name=PRIVATE_DRIVE_FOLDER)
        if not pid_p or not pid_s:
            raise RuntimeError(
                f"私密 Google Drive 上傳未完整成功 (portfolio_id={pid_p}, state_id={pid_s})"
            )
    if LOCAL_KEY_DIR.exists():
        LOCAL_PORTFOLIO_PATH.write_text(json.dumps(portfolio, ensure_ascii=False, indent=2), encoding="utf-8")
        LOCAL_STATE_PATH.write_text(json.dumps(clean_state, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info(f"💾 已同步備份至本機 {LOCAL_KEY_DIR}")


def _format_sync_line_message(
    applied: List[Dict[str, Any]],
    warnings: List[str],
    portfolio: List[Dict[str, Any]],
) -> str:
    lines: List[str] = ["📥【庫存自動同步】偵測到富邦新成交回報"]
    if applied:
        lines.append("\n▸ 本次入帳明細：")
        for f in applied:
            lines.append(
                f"• {f['trade_date']} {f['stock_id']} {f['name']} {f['trade_type']} "
                f"{_clean_lots(f['lots'])}張 @ {f['price']:.2f}"
            )
    if warnings:
        lines.append("\n▸ ⚠️ 需人工核對：")
        for w in warnings:
            lines.append(f"• {w}")

    holds = [p for p in portfolio if p.get("role") == "hold" and float(p.get("lots") or 0.0) > 0]
    lines.append("\n▸ 最新持倉基準：")
    if holds:
        for h in holds:
            lines.append(f"• {h['stock_id']} {h.get('name', '')}：{_clean_lots(h['lots'])}張 @ 均價 {float(h.get('cost') or 0.0):.2f}")
    else:
        lines.append("• 目前無多單持倉")
    lines.append("\n※ 成本未含手續費/證交稅，如有誤差請通知調整。")
    return "\n".join(lines)


def upload_local_baseline() -> int:
    """Upload local Key_No_Release portfolio_config.json & trade_sync_state.json to private Google Drive."""
    if not LOCAL_PORTFOLIO_PATH.exists():
        logger.error(f"❌ 找不到本機基準檔: {LOCAL_PORTFOLIO_PATH}")
        return 1
    gd = _init_gdrive_client()
    if gd is None:
        logger.error("❌ 無法連線 Google Drive，未上傳基準檔。")
        return 1
    portfolio = json.loads(LOCAL_PORTFOLIO_PATH.read_text(encoding="utf-8"))
    state = json.loads(LOCAL_STATE_PATH.read_text(encoding="utf-8")) if LOCAL_STATE_PATH.exists() else {"processed_keys": []}
    pid1 = gd.upload_json_content(PORTFOLIO_FILENAME, portfolio, folder_name=PRIVATE_DRIVE_FOLDER)
    pid2 = gd.upload_json_content(STATE_FILENAME, state, folder_name=PRIVATE_DRIVE_FOLDER)
    logger.info(f"✅ 初始基準已上傳私密 Google Drive ({PRIVATE_DRIVE_FOLDER}/): portfolio_id={pid1}, state_id={pid2}")
    return 0 if (pid1 and pid2) else 1


def sync_portfolio_from_gmail(
    dry_run: bool = False,
    notify_line: bool = True,
    lookback_days: int = 14,
) -> Dict[str, Any]:
    gd = _init_gdrive_client()
    portfolio, state, source = _load_portfolio_and_state(gd)
    logger.info(f"📦 目前庫存來源={source}｜檔數={len(portfolio)}｜已處理成交={len(state.get('processed_keys') or [])}")

    if not portfolio:
        logger.warning("⚠️ 未取得任何既有庫存基準，略過自動同步以避免誤蓋（請先執行 --upload-baseline）。")
        return {"ok": False, "reason": "no_baseline", "applied": [], "warnings": []}

    if state.get("_state_missing") or (not state.get("baseline_date") and not state.get("processed_keys")):
        warn_msg = (
            "⚠️【庫存同步防呆】雲端找不到 trade_sync_state.json（或尚未建立基準日/已處理紀錄），"
            "已暫停自動入帳以防重算歷史成交，請確認基準檔。"
        )
        logger.warning(warn_msg)
        if notify_line and not dry_run:
            send_line_push(warn_msg, sender_name="JK 金牛成交記帳")
        return {
            "ok": False,
            "reason": "missing_sync_state",
            "applied": [],
            "warnings": ["missing_sync_state"],
            "portfolio": portfolio,
        }

    gmail_user, app_pw = _get_gmail_credentials()
    fills = fetch_fubon_trade_emails_imap(gmail_user, app_pw, lookback_days=lookback_days)
    new_portfolio, new_state, applied, warnings = apply_fills_to_portfolio(portfolio, fills, state)

    logger.info(
        f"🔎 掃描成交 {len(fills)} 筆 → 新套用 {len(applied)} 筆｜警示 {len(warnings)} 筆"
    )
    if (applied or warnings) and not dry_run:
        _save_portfolio_and_state(gd, new_portfolio, new_state)
        if notify_line:
            msg = _format_sync_line_message(applied, warnings, new_portfolio)
            send_line_push(msg, sender_name="JK 金牛成交記帳")
    elif applied or warnings:
        logger.info("[DRY-RUN] 以下訊息將於正式模式寫入並推播 LINE：")
        print(_format_sync_line_message(applied, warnings, new_portfolio))
    else:
        logger.info("✅ 無新成交紀錄，庫存維持最新（不發送多餘 LINE 通知）。")

    return {
        "ok": True,
        "source": source,
        "scanned": len(fills),
        "applied": applied,
        "warnings": warnings,
        "portfolio": new_portfolio,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync private portfolio from Fubon trade confirmation emails")
    parser.add_argument("--dry-run", action="store_true", help="Parse and preview without writing Drive/local or sending LINE")
    parser.add_argument("--no-line", action="store_true", help="Skip LINE confirmation push notification")
    parser.add_argument("--lookback-days", type=int, default=14, help="IMAP lookback window in days (default: 14)")
    parser.add_argument("--upload-baseline", action="store_true", help="Upload local Key_No_Release baseline JSONs to private Google Drive")
    args = parser.parse_args()

    if args.upload_baseline:
        return upload_local_baseline()
    res = sync_portfolio_from_gmail(
        dry_run=args.dry_run,
        notify_line=not args.no_line,
        lookback_days=args.lookback_days,
    )
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
