"""
Zero-Heavy-Dependency Shared Constants & Lightweight JSON IO
============================================================
Strictly stdlib-only (`json`, `os`, `pathlib`, `typing`) so lightweight cloud
workflows (e.g., `intraday_line_alert.yml` without `pandas`/`yfinance`/`numpy`)
can safely share watchlist/pick contracts, local key paths, and Strategy 3 tone
definitions with the full analysis pipeline.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Tuple

logger = logging.getLogger(__name__)

DEFAULT_SCREENER_PICKS_PATH = Path("reports/screener/latest_screener_picks.json")

# Single Source of Truth for Strategy 3 (`derive_action_advice`) <-> 4-Tier Watchlist
ELITE_ACTION_EXCLUDED_TONES = frozenset({"avoid", "conflict", "watch", "sell_warn"})
ELITE_ACTION_RANK_BY_TONE: Dict[str, int] = {
    "strong_buy": 0,
    "buy": 0,
    "buy_dip": 1,
    "pullback": 1,
    "track": 2,
}


def resolve_key_dir() -> Path:
    """Resolve local Key_No_Release directory without hardcoding a username."""
    env_dir = (os.environ.get("CHIP_KEY_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / "Vibe_Coding" / "Key_No_Release"


def resolve_local_gmail_user() -> str:
    """Resolve Gmail user from env or local key file without committing PII."""
    env_user = (os.environ.get("GMAIL_USER") or "").strip()
    if env_user:
        return env_user
    key_file = resolve_key_dir() / "gmail_user.txt"
    if key_file.exists():
        try:
            return key_file.read_text(encoding="utf-8").strip()
        except Exception:
            pass
    return ""


def load_latest_screener_picks_bundle(
    picks_path: Path = DEFAULT_SCREENER_PICKS_PATH,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], str, bool]:
    """Load `(strict_picks, steady_picks, tdcc_week, market_is_bull)` from latest screener JSON."""
    if not picks_path.exists():
        picks, tdcc_week = _parse_picks_from_screener_html_lazy(picks_path.parent)
        return picks, [], tdcc_week, True
    try:
        data = json.loads(picks_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return [], [], "", True
        strict_picks = data.get("strict_picks", []) or []
        steady_picks = data.get("steady_picks", []) or []
        tdcc_week = str(data.get("tdcc_week", ""))
        market_is_bull = bool(data.get("market_is_bull", True))
        return strict_picks, steady_picks, tdcc_week, market_is_bull
    except Exception as e:
        logger.warning(f"⚠️ 讀取潛力股推薦清單失敗 ({picks_path}): {e}")
        picks, tdcc_week = _parse_picks_from_screener_html_lazy(picks_path.parent)
        return picks, [], tdcc_week, True


def load_latest_screener_picks_meta(
    picks_path: Path = DEFAULT_SCREENER_PICKS_PATH,
) -> Tuple[List[Dict[str, Any]], str, bool]:
    """Load latest weekly strict-screen picks along with tdcc_week and market_is_bull flag.

    Stdlib-only fast path; falls back to HTML parsing only if JSON is missing/corrupt.
    """
    strict_picks, _steady, tdcc_week, market_is_bull = load_latest_screener_picks_bundle(picks_path)
    return strict_picks, tdcc_week, market_is_bull


def _parse_picks_from_screener_html_lazy(screener_dir: Path) -> Tuple[List[Dict[str, Any]], str]:
    """Fallback HTML parser importing bs4 lazily only when JSON handoff is absent."""
    html_files = sorted(screener_dir.glob("weekly_screener_*.html"))
    if not html_files:
        return [], ""
    latest_html = html_files[-1]
    try:
        import re
        from bs4 import BeautifulSoup

        raw = latest_html.read_text(encoding="utf-8")
        soup = BeautifulSoup(raw, "html.parser")
        week_m = re.search(r"集保基準週：\s*([0-9-]+)", soup.get_text(" ", strip=True))
        tdcc_week = week_m.group(1) if week_m else latest_html.stem.replace("weekly_screener_", "")
        picks: List[Dict[str, Any]] = []
        for el in soup.find_all(class_="card-title") + soup.find_all(["h2", "h3"]):
            if "本週嚴選潛力股排行榜" in el.get_text():
                tbl = el.find_next("table")
                if tbl:
                    for tr in tbl.find_all("tr")[1:]:
                        tds = tr.find_all("td")
                        if len(tds) < 2:
                            continue
                        link_el = tds[1].find("a", class_="stock-link") or tds[1].find("a")
                        txt = link_el.get_text(" ", strip=True) if link_el else tds[1].get_text(" ", strip=True)
                        m = re.match(r"(\d{4,6}[A-Za-z]?)\s+([^\s↗]+)", txt)
                        if m:
                            picks.append({
                                "stock_id": m.group(1),
                                "stock_name": m.group(2),
                                "score": 0.0,
                                "stage_label": "",
                                "price": None,
                            })
                break
        return picks[:5], tdcc_week
    except Exception as e:
        logger.warning(f"⚠️ 從 {latest_html.name} 解析潛力股失敗: {e}")
        return [], ""
