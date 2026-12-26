"""
LINE Messaging API Push Notifier
================================
Lightweight LINE Official Account push notification helper for hourly market alerts.
Credentials lookup order:
1. Explicit arguments (`token`, `user_id`)
2. Environment variables (`LINE_CHANNEL_ACCESS_TOKEN`, `LINE_USER_ID`)
3. Local config file: `~/Vibe_Coding/Key_No_Release/line_config.json` (or `$CHIP_KEY_DIR`)
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import requests

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from src.picks_io import resolve_key_dir

LINE_PUSH_URL = "https://api.line.me/v2/bot/message/push"
DEFAULT_LINE_CONFIG_PATH = resolve_key_dir() / "line_config.json"
DEFAULT_SENDER_NAME = "JK 金牛戰情室"
DEFAULT_SENDER_ICON_URL = (
    "https://jonathancckao.github.io/TWSE_Chip_Analysis/assets/jk_bull_avatar.png"
)
MAX_TEXT_CHUNK_LEN = 4500


def build_sender_payload(
    sender_name: Optional[str] = None,
    sender_icon_url: Optional[str] = None,
) -> Optional[Dict[str, str]]:
    """Build LINE Messaging API `sender` object (name <= 20 chars, https iconUrl)."""
    if sender_name == "":
        raw_name = ""
    else:
        raw_name = (
            sender_name
            if sender_name is not None
            else (os.environ.get("LINE_SENDER_NAME") or DEFAULT_SENDER_NAME)
        )
    if sender_icon_url == "":
        raw_icon = ""
    else:
        raw_icon = (
            sender_icon_url
            if sender_icon_url is not None
            else (os.environ.get("LINE_SENDER_ICON_URL") or DEFAULT_SENDER_ICON_URL)
        )

    sender: Dict[str, str] = {}
    name_clean = str(raw_name or "").strip()[:20]
    icon_clean = str(raw_icon or "").strip()
    if name_clean:
        sender["name"] = name_clean
    if icon_clean.startswith("https://"):
        sender["iconUrl"] = icon_clean
    return sender or None


def load_line_credentials(
    token: Optional[str] = None,
    user_id: Optional[str] = None,
    config_path: Path = DEFAULT_LINE_CONFIG_PATH,
) -> Tuple[str, str]:
    """Load LINE Messaging API Channel Access Token and target User ID."""
    resolved_token = (token or os.environ.get("LINE_CHANNEL_ACCESS_TOKEN") or "").strip()
    resolved_user = (user_id or os.environ.get("LINE_USER_ID") or "").strip()

    if (not resolved_token or not resolved_user) and config_path.exists():
        try:
            cfg = json.loads(config_path.read_text(encoding="utf-8"))
            if not resolved_token:
                resolved_token = str(cfg.get("channel_access_token", "") or "").strip()
            if not resolved_user:
                resolved_user = str(cfg.get("user_id", "") or "").strip()
        except Exception as exc:
            print(f"[WARN] 讀取 LINE 設定檔 {config_path} 失敗: {exc}")

    return resolved_token, resolved_user


def _split_text_chunks(message: str, limit: int = MAX_TEXT_CHUNK_LEN) -> List[str]:
    """Split a long message into LINE-safe chunks (<= 5,000 chars each, <= 5 messages/push)."""
    text = (message or "").strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    chunks: List[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, limit)
        if split_at <= 0:
            split_at = limit
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    return chunks[:5]


def send_line_push(
    message: str,
    token: Optional[str] = None,
    user_id: Optional[str] = None,
    config_path: Path = DEFAULT_LINE_CONFIG_PATH,
    timeout: int = 12,
    sender_name: Optional[str] = None,
    sender_icon_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Send a text push message via LINE Messaging API."""
    resolved_token, resolved_user = load_line_credentials(
        token=token, user_id=user_id, config_path=config_path
    )
    if not resolved_token or not resolved_user:
        return {
            "ok": False,
            "error": (
                "缺少 LINE 憑證：請設定環境變數 LINE_CHANNEL_ACCESS_TOKEN / LINE_USER_ID，"
                f"或建立設定檔 {config_path}"
            ),
        }

    chunks = _split_text_chunks(message)
    if not chunks:
        return {"ok": False, "error": "訊息內容為空，無法發送 LINE 通知"}

    sender_obj = build_sender_payload(sender_name=sender_name, sender_icon_url=sender_icon_url)
    messages: List[Dict[str, Any]] = []
    for chunk in chunks:
        m: Dict[str, Any] = {"type": "text", "text": chunk}
        if sender_obj:
            m["sender"] = sender_obj
        messages.append(m)

    headers = {
        "Authorization": f"Bearer {resolved_token}",
        "Content-Type": "application/json",
    }
    payload = {
        "to": resolved_user,
        "messages": messages,
    }

    last_err = ""
    last_status: Optional[int] = None
    for attempt in range(2):
        try:
            resp = requests.post(LINE_PUSH_URL, headers=headers, json=payload, timeout=timeout)
            last_status = resp.status_code
            if 200 <= resp.status_code < 300:
                return {"ok": True, "status_code": resp.status_code, "chunks": len(chunks)}
            last_err = f"LINE API HTTP {resp.status_code}: {resp.text[:300]}"
            if resp.status_code >= 500 and attempt == 0:
                time.sleep(1.0)
                continue
            return {"ok": False, "status_code": resp.status_code, "error": last_err}
        except Exception as exc:
            last_err = f"發送 LINE 推播失敗: {exc}"
            if attempt == 0:
                time.sleep(1.0)
                continue
    out: Dict[str, Any] = {"ok": False, "error": last_err}
    if last_status is not None:
        out["status_code"] = last_status
    return out


def send_line_flex(
    alt_text: str,
    flex_contents: Dict[str, Any],
    fallback_text: Optional[str] = None,
    token: Optional[str] = None,
    user_id: Optional[str] = None,
    config_path: Path = DEFAULT_LINE_CONFIG_PATH,
    timeout: int = 12,
    sender_name: Optional[str] = None,
    sender_icon_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Send a LINE Flex Message push notification, with optional plain-text fallback."""
    resolved_token, resolved_user = load_line_credentials(
        token=token, user_id=user_id, config_path=config_path
    )
    if not resolved_token or not resolved_user:
        return {
            "ok": False,
            "error": (
                "缺少 LINE 憑證：請設定環境變數 LINE_CHANNEL_ACCESS_TOKEN / LINE_USER_ID，"
                f"或建立設定檔 {config_path}"
            ),
        }

    safe_alt_text = (" ".join((alt_text or "").split())).strip()
    if not safe_alt_text:
        safe_alt_text = "台股即時整點通報"
    if len(safe_alt_text) > 400:
        safe_alt_text = safe_alt_text[:397] + "..."

    sender_obj = build_sender_payload(sender_name=sender_name, sender_icon_url=sender_icon_url)
    flex_msg: Dict[str, Any] = {
        "type": "flex",
        "altText": safe_alt_text,
        "contents": flex_contents,
    }
    if sender_obj:
        flex_msg["sender"] = sender_obj

    headers = {
        "Authorization": f"Bearer {resolved_token}",
        "Content-Type": "application/json",
    }
    payload = {
        "to": resolved_user,
        "messages": [flex_msg],
    }

    flex_payload_bytes = len(json.dumps(flex_contents, ensure_ascii=False).encode("utf-8"))
    if flex_payload_bytes > 48_000:
        err_msg = f"LINE Flex payload 超過安全上限 ({flex_payload_bytes} > 48000 bytes)"
        print(f"[ERROR] {err_msg}")
        if fallback_text:
            fb_res = send_line_push(
                fallback_text,
                token=resolved_token,
                user_id=resolved_user,
                config_path=config_path,
                timeout=timeout,
                sender_name=sender_name,
                sender_icon_url=sender_icon_url,
            )
            fb_res["fallback"] = True
            fb_res["flex_error"] = err_msg
            return fb_res
        return {"ok": False, "error": err_msg}

    err_msg = ""
    status_code: Optional[int] = None
    for attempt in range(2):
        try:
            resp = requests.post(LINE_PUSH_URL, headers=headers, json=payload, timeout=timeout)
            status_code = resp.status_code
            if 200 <= resp.status_code < 300:
                return {"ok": True, "status_code": resp.status_code, "type": "flex"}
            err_msg = f"LINE API HTTP {resp.status_code}: {resp.text[:300]}"
            if resp.status_code >= 500 and attempt == 0:
                time.sleep(1.0)
                continue
            break
        except Exception as exc:
            err_msg = f"發送 LINE Flex 推播失敗: {exc}"
            if attempt == 0:
                time.sleep(1.0)
                continue

    # 憑證失效 (401/403) 或推播額度耗盡 (429) 時不可盲目改發純文字備援
    if fallback_text and status_code not in (401, 403, 429):
        print(f"[WARN] Flex 推播失敗，改用純文字備援: {err_msg}")
        fb_res = send_line_push(
            fallback_text,
            token=resolved_token,
            user_id=resolved_user,
            config_path=config_path,
            timeout=timeout,
            sender_name=sender_name,
            sender_icon_url=sender_icon_url,
        )
        fb_res["fallback"] = True
        fb_res["flex_error"] = err_msg
        return fb_res

    out: Dict[str, Any] = {"ok": False, "error": err_msg}
    if status_code is not None:
        out["status_code"] = status_code
    return out


def main():
    parser = argparse.ArgumentParser(description="Send a LINE Messaging API push notification.")
    parser.add_argument("--test", action="store_true", help="Send a test ping message")
    parser.add_argument("--message", "-m", type=str, default="", help="Custom message text to push")
    args = parser.parse_args()

    msg = args.message.strip()
    if args.test and not msg:
        msg = "✅ 分點籌碼盤中即時通知（LINE Messaging API）連線測試成功！"
    if not msg:
        parser.error("請指定 --test 或 --message")

    res = send_line_push(msg)
    print(json.dumps(res, ensure_ascii=False))
    if not res.get("ok"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
