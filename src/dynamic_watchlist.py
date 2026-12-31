"""
4-Tier Dynamic Watchlist Resolver (Single Source of Truth)
==========================================================
Unified ordering across Daily Reports (`run_agent.py`), Daily Email (`src/mailer.py`),
and Intraday/Premarket/Postclose LINE Carousel (`run_intraday_line.py`):

  Tier 1: Active Holdings (auto from private Google Drive / local portfolio_config.json)
  Tier 2: Focus Watchlist (manual `watchlist.txt`)
  Tier 3: Strategy 3 Elite Broker Radar Top 2 (≤35億 preferred, excludes conflict/watch)
  Tier 4: Strategy 2 Weekly Screener Top 2 (≤35億 preferred, marks 🔴月線下觀察 when bear)

Deduplication priority: 1 > 2 > 3 > 4, with automatic backfill for Tiers 3 & 4,
plus resonance badges (`🎯神算共振` / `🔍週報共振`) on Tier 1/2 entries.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from src.picks_io import (
    DEFAULT_SCREENER_PICKS_PATH,
    ELITE_ACTION_EXCLUDED_TONES,
    ELITE_ACTION_RANK_BY_TONE,
    load_latest_screener_picks_bundle,
    resolve_key_dir,
)
from src.range_swing import pick_dual_track_top
from src.stock_resolver import StockResolver, load_watchlist_with_tags

logger = logging.getLogger(__name__)

DEFAULT_PORTFOLIO_PATH = resolve_key_dir() / "portfolio_config.json"
DEFAULT_ELITE_RADAR_JSON = Path("reports/elite_radar/latest_elite_radar.json")

TIER_META: Dict[int, Dict[str, str]] = {
    1: {"key": "holdings", "icon": "📦", "title": "庫存股", "subtitle": "自動同步"},
    2: {"key": "focus", "icon": "⭐", "title": "重點關注", "subtitle": "手動維護"},
    3: {"key": "elite", "icon": "🕵️", "title": "神算推薦", "subtitle": "自動精選"},
    4: {"key": "screener", "icon": "🔍", "title": "籌碼週報推薦", "subtitle": "自動精選"},
}

_ACTION_EXCLUDED_TONES = ELITE_ACTION_EXCLUDED_TONES
_ACTION_RANK_BY_TONE = ELITE_ACTION_RANK_BY_TONE


def load_raw_portfolio_entries_with_status() -> Tuple[List[Dict[str, Any]], str]:
    """Load raw portfolio config from private Drive -> local Key_No_Release -> PORTFOLIO_JSON env.

    Returns `(entries, error_message)`. `error_message` is non-empty when configured
    credentials/env failed to yield portfolio entries so callers can surface explicit warnings.
    """
    errors: List[str] = []
    has_gdrive_creds = bool(
        (os.environ.get("GDRIVE_REFRESH_TOKEN") and os.environ.get("GDRIVE_CLIENT_ID") and os.environ.get("GDRIVE_CLIENT_SECRET"))
        or os.environ.get("GDRIVE_SERVICE_ACCOUNT_KEY")
        or (resolve_key_dir() / "gdrive_user_token.json").exists()
    )
    if has_gdrive_creds:
        try:
            from src.gdrive_sync import GoogleDriveSync
            gd = GoogleDriveSync()
            if gd.service:
                cloud_data = gd.download_json_content("portfolio_config.json", folder_name="_private_portfolio")
                if isinstance(cloud_data, list) and cloud_data:
                    logger.info(f"☁️ 已自私密 Google Drive 載入持倉設定 ({len(cloud_data)} 筆)")
                    return cloud_data, ""
                errors.append("Google Drive 未找到有效的 portfolio_config.json")
            else:
                errors.append("Google Drive 驗證失敗或連線中斷")
        except Exception as exc:
            errors.append(f"Google Drive 載入異常: {exc}")
            logger.warning(f"私密 Google Drive 載入持倉失敗，改讀本地／Secret 備援: {exc}")

    if DEFAULT_PORTFOLIO_PATH.exists():
        try:
            data = json.loads(DEFAULT_PORTFOLIO_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list) and data:
                return data, ""
        except Exception as exc:
            errors.append(f"本地持倉檔讀取失敗: {exc}")
            logger.warning(f"讀取 {DEFAULT_PORTFOLIO_PATH} 失敗: {exc}")

    raw_env = (os.environ.get("PORTFOLIO_JSON") or "").strip()
    if raw_env:
        try:
            data = json.loads(raw_env)
            if isinstance(data, list) and data:
                return data, ""
            errors.append("PORTFOLIO_JSON 格式無效或為空")
        except Exception as exc:
            errors.append(f"PORTFOLIO_JSON 解析失敗: {exc}")
            logger.warning(f"PORTFOLIO_JSON 解析失敗: {exc}")

    return [], "；".join(errors)


def load_raw_portfolio_entries() -> List[Dict[str, Any]]:
    """Load raw portfolio config from private Drive -> local Key_No_Release -> PORTFOLIO_JSON env."""
    entries, _ = load_raw_portfolio_entries_with_status()
    return entries


def load_active_holdings(
    portfolio_items: Optional[List[Dict[str, Any]]] = None,
    include_private_details: bool = False,
) -> List[Dict[str, Any]]:
    """Return active holdings (`role == 'hold'` and `lots > 0`); strips private fields when requested."""
    raw = portfolio_items if portfolio_items is not None else load_raw_portfolio_entries()
    out: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for p in raw or []:
        if not isinstance(p, dict):
            continue
        if str(p.get("role") or "").strip().lower() != "hold":
            continue
        try:
            lots = float(p.get("lots") or 0.0)
        except (TypeError, ValueError):
            lots = 0.0
        if lots <= 0:
            continue
        sid = str(p.get("stock_id") or "").strip()
        if not sid or sid in seen:
            continue
        seen.add(sid)
        name = str(p.get("name") or sid).strip()
        if include_private_details:
            entry = {**p, "stock_id": sid, "name": name, "tier": 1, "tier_label": "庫存股"}
        else:
            entry = {"stock_id": sid, "name": name, "role": "watch_buy", "tier": 1, "tier_label": "庫存股"}
        out.append(entry)
    return out


def _elite_action_rank(item: Dict[str, Any]) -> Tuple[bool, int]:
    """Return (is_excluded, rank) for Strategy 3 champion_3c entries."""
    tone = str(item.get("action_tone") or "").strip().lower()
    lbl = str(item.get("action_label") or "").strip()
    if tone in _ACTION_EXCLUDED_TONES or "對作" in lbl or "觀望" in lbl or "調節" in lbl or "避開" in lbl:
        return True, 99
    if tone in _ACTION_RANK_BY_TONE:
        return False, _ACTION_RANK_BY_TONE[tone]
    if "建議買入" in lbl:
        return False, 0
    if "拉回低接" in lbl:
        return False, 1
    if "偏多追蹤" in lbl:
        return False, 2
    return False, 3


def select_elite_top_picks(
    elite_json_path: Path = DEFAULT_ELITE_RADAR_JSON,
    exclude_ids: Optional[Set[str]] = None,
    limit: int = 2,
    prefer_cap_yi: float = 35.0,
) -> Tuple[List[Dict[str, Any]], str, Set[str]]:
    """
    Select top N qualified Strategy 3 picks:
      - Excludes conflict/watch/sell warnings
      - Prioritizes market cap <= 35億 (falls back to larger cap if fewer than `limit`)
      - Ranks: 建議買入 > 拉回低接 > 偏多追蹤, then highest score
    Returns (selected_items, trade_date, all_qualified_sids).
    """
    excl = set(exclude_ids or ())
    if not elite_json_path.exists():
        return [], "", set()
    try:
        data = json.loads(elite_json_path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning(f"讀取神算日報快照失敗 ({elite_json_path}): {exc}")
        return [], "", set()
    if not isinstance(data, dict):
        return [], "", set()

    trade_date = str(data.get("trade_date") or "").strip()
    candidates = data.get("champion_3c") or []
    qualified: List[Tuple[Tuple[int, int, float], Dict[str, Any]]] = []
    all_qualified_sids: Set[str] = set()

    for raw in candidates:
        if not isinstance(raw, dict):
            continue
        sid = str(raw.get("sid") or raw.get("stock_id") or "").strip()
        if not sid:
            continue
        if raw.get("etf_distorted") or raw.get("spo_sell_pressure_guard"):
            continue
        excluded, act_rank = _elite_action_rank(raw)
        if excluded:
            continue
        all_qualified_sids.add(sid)
        if sid in excl:
            continue
        try:
            cap_yi = float(raw.get("cap_yi") or 0.0)
        except (TypeError, ValueError):
            cap_yi = 0.0
        try:
            score = float(raw.get("score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        cap_group = 0 if (0 < cap_yi <= prefer_cap_yi) else 1
        qualified.append(((cap_group, act_rank, -score), raw))

    qualified.sort(key=lambda pair: pair[0])
    ordered_raws = [raw for _, raw in qualified]
    picked_raws = pick_dual_track_top(
        ordered_raws,
        limit=limit,
        prefer_cap_yi=prefer_cap_yi,
        rank_key=lambda r: (
            _elite_action_rank(r)[1],
            -(float(r.get("score") or 0.0) + float(r.get("steady_bonus") or 0.0)),
        ),
        id_key="sid",
    )
    selected: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for raw in picked_raws:
        sid = str(raw.get("sid") or raw.get("stock_id") or "").strip()
        if not sid or sid in seen:
            continue
        seen.add(sid)
        name = str(raw.get("name") or raw.get("stock_name") or sid).strip()
        avg_cost = raw.get("avg_cost")
        cost_txt = f"均{float(avg_cost):.1f}" if avg_cost else ""
        act_lbl = str(raw.get("action_label") or "").strip()
        act_reason = str(raw.get("action_reason") or "").strip()
        margin_txt = str(raw.get("margin_compact") or "").strip()
        style_badge = str(raw.get("style_badge") or ("🛡️低價穩健" if raw.get("is_steady_low_price") else ("🚀小股本爆發" if 0 < float(raw.get("cap_yi") or 0.0) <= prefer_cap_yi else ""))).strip()
        rp = raw.get("range_profile") if isinstance(raw.get("range_profile"), dict) else {}
        note_parts = [p for p in [style_badge, act_lbl, f"神算成本{cost_txt}" if cost_txt else "", margin_txt or act_reason] if p]
        selected.append({
            "stock_id": sid,
            "name": name,
            "role": "watch_buy",
            "tier": 3,
            "tier_label": "神算推薦",
            "cap_yi": round(float(raw.get("cap_yi") or 0.0), 2),
            "action_label": act_lbl,
            "action_tone": str(raw.get("action_tone") or "").strip(),
            "avg_cost": avg_cost,
            "tdcc_label": str(raw.get("tdcc_label") or "").strip(),
            "margin_compact": margin_txt,
            "signal_src": str(raw.get("signal_src") or "").strip(),
            "is_steady_low_price": bool(raw.get("is_steady_low_price")),
            "style_track": str(raw.get("style_track") or ""),
            "style_badge": style_badge,
            "range_profile": rp if rp.get("available") else {},
            "note": "｜".join(note_parts),
        })
        if len(selected) >= limit:
            break
    return selected, trade_date, all_qualified_sids


def select_screener_top_picks(
    screener_picks_path: Path = DEFAULT_SCREENER_PICKS_PATH,
    exclude_ids: Optional[Set[str]] = None,
    limit: int = 2,
    prefer_cap_yi: float = 35.0,
) -> Tuple[List[Dict[str, Any]], str, bool, Set[str]]:
    """
    Select top N Strategy 2 weekly screener picks:
      - Prioritizes market cap <= 35億 (falls back to larger cap if fewer than `limit`)
      - Ranks by highest score
      - Flags `bear_market_watch=True` when `market_is_bull` is False (🔴月線下觀察)
    Returns (selected_items, tdcc_week, market_is_bull, all_strict_sids).
    """
    excl = set(exclude_ids or ())
    strict_picks, steady_picks, tdcc_week, market_is_bull = load_latest_screener_picks_bundle(screener_picks_path)
    all_strict_sids = {str(p.get("stock_id") or "").strip() for p in strict_picks if str(p.get("stock_id") or "").strip()}

    # Merge steady_picks + strict_picks deduplicated by stock_id for dual-track picking
    merged_map: Dict[str, Dict[str, Any]] = {}
    for raw in list(steady_picks or []) + list(strict_picks or []):
        if not isinstance(raw, dict):
            continue
        if raw.get("etf_distorted") or raw.get("spo_sell_pressure_guard"):
            continue
        sid = str(raw.get("stock_id") or "").strip()
        if not sid or sid in excl:
            continue
        if sid not in merged_map:
            merged_map[sid] = dict(raw)
        elif raw.get("is_steady_low_price") and not merged_map[sid].get("is_steady_low_price"):
            merged_map[sid] = dict(raw)

    picked_raws = pick_dual_track_top(
        list(merged_map.values()),
        limit=limit,
        prefer_cap_yi=prefer_cap_yi,
        rank_key=lambda r: -(float(r.get("score") or 0.0) + float(r.get("steady_bonus") or 0.0)),
        id_key="stock_id",
    )

    selected: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for raw in picked_raws:
        sid = str(raw.get("stock_id") or "").strip()
        if not sid or sid in seen:
            continue
        seen.add(sid)
        name = str(raw.get("stock_name") or raw.get("name") or sid).strip()
        stage = str(raw.get("stage_label") or "").strip()
        tdcc_lbl = str(raw.get("tdcc_label") or "").strip()
        m_compact = str(raw.get("margin_compact") or "").strip()
        o4 = raw.get("o200_4w")
        o4_txt = f"大戶4W {float(o4):+.2f}%" if o4 is not None else ""
        watch_prefix = "🔴月線下觀察" if not market_is_bull else ""
        cap_val = float(raw.get("cap_yi") or 0.0)
        style_badge = str(raw.get("style_badge") or ("🛡️低價穩健" if raw.get("is_steady_low_price") else ("🚀小股本爆發" if 0 < cap_val <= prefer_cap_yi else ""))).strip()
        rp = raw.get("range_profile") if isinstance(raw.get("range_profile"), dict) else {}
        note_parts = [p for p in [watch_prefix, style_badge, tdcc_lbl or stage, o4_txt, m_compact] if p]
        selected.append({
            "stock_id": sid,
            "name": name,
            "role": "watch_buy",
            "tier": 4,
            "tier_label": "籌碼週報推薦",
            "cap_yi": round(cap_val, 2),
            "score": float(raw.get("score") or 0.0),
            "stage_label": stage,
            "tdcc_label": tdcc_lbl,
            "margin_compact": m_compact,
            "bear_market_watch": not market_is_bull,
            "is_steady_low_price": bool(raw.get("is_steady_low_price")),
            "style_track": str(raw.get("style_track") or ""),
            "style_badge": style_badge,
            "range_profile": rp if rp.get("available") else {},
            "note": "｜".join(note_parts),
        })
        if len(selected) >= limit:
            break
    return selected, tdcc_week, market_is_bull, all_strict_sids


def build_4tier_watchlist(
    watchlist_path: str = "watchlist.txt",
    portfolio_items: Optional[List[Dict[str, Any]]] = None,
    elite_json_path: Path = DEFAULT_ELITE_RADAR_JSON,
    screener_picks_path: Path = DEFAULT_SCREENER_PICKS_PATH,
    include_private_details: bool = False,
    elite_limit: int = 2,
    screener_limit: int = 2,
    prefer_cap_yi: float = 35.0,
    resolver: Optional[StockResolver] = None,
) -> Dict[str, Any]:
    """Build the unified 4-tier deduplicated watchlist (1 > 2 > 3 > 4) with resonance badges."""
    res_obj = resolver or StockResolver()

    # Keep private notes for focus stocks when available in portfolio config (only if include_private_details)
    portfolio_load_error = ""
    if portfolio_items is not None:
        raw_portfolio = portfolio_items
    else:
        raw_portfolio, portfolio_load_error = load_raw_portfolio_entries_with_status()
    note_by_sid: Dict[str, str] = {}
    if include_private_details:
        for p in raw_portfolio or []:
            if isinstance(p, dict) and str(p.get("stock_id") or "").strip():
                n = str(p.get("note") or "").strip()
                if n:
                    note_by_sid[str(p["stock_id"]).strip()] = n

    # Tier 1: Active holdings (auto)
    tier1 = load_active_holdings(portfolio_items=raw_portfolio, include_private_details=include_private_details)
    used_ids: Set[str] = {x["stock_id"] for x in tier1}

    # Tier 2: Focus watchlist (manual watchlist.txt, preserving @range tag)
    tier2: List[Dict[str, Any]] = []
    range_sids: Set[str] = set()
    if Path(watchlist_path).exists():
        wl_entries = load_watchlist_with_tags(watchlist_path, mode="daily", resolver=res_obj)
        for ent in wl_entries:
            sid_c = str(ent.get("stock_id") or "").strip()
            if not sid_c:
                continue
            if ent.get("is_range"):
                range_sids.add(sid_c)
            if sid_c in used_ids:
                continue
            used_ids.add(sid_c)
            name = ent.get("name") or res_obj.get_name(sid_c) or sid_c
            item2: Dict[str, Any] = {
                "stock_id": sid_c,
                "name": name,
                "role": "watch_buy",
                "tier": 2,
                "tier_label": "重點關注",
                "is_range": bool(ent.get("is_range")),
                "tags": list(ent.get("tags") or []),
            }
            if include_private_details and sid_c in note_by_sid:
                item2["note"] = note_by_sid[sid_c]
            tier2.append(item2)
    # Propagate @range tag onto Tier 1 active holdings if also tagged in watchlist.txt
    for h in tier1:
        if h["stock_id"] in range_sids:
            h["is_range"] = True
            h.setdefault("tags", [])
            if "range" not in h["tags"]:
                h["tags"].append("range")

    # Tier 3: Strategy 3 Elite Broker Top 2 (skip used_ids, backfill automatically)
    tier3, elite_date, elite_qualified_sids = select_elite_top_picks(
        elite_json_path=elite_json_path,
        exclude_ids=used_ids,
        limit=elite_limit,
        prefer_cap_yi=prefer_cap_yi,
    )
    used_ids.update(x["stock_id"] for x in tier3)

    # Tier 4: Strategy 2 Weekly Screener Top 2 (skip used_ids, backfill automatically)
    tier4, screener_week, screener_is_bull, screener_strict_sids = select_screener_top_picks(
        screener_picks_path=screener_picks_path,
        exclude_ids=used_ids,
        limit=screener_limit,
        prefer_cap_yi=prefer_cap_yi,
    )
    used_ids.update(x["stock_id"] for x in tier4)

    # Attach resonance badges to Tier 1/2 entries (and Tier 3 if also in screener strict)
    for lst in (tier1, tier2, tier3):
        for it in lst:
            badges: List[str] = []
            sid = it["stock_id"]
            if it["tier"] in (1, 2) and sid in elite_qualified_sids:
                badges.append("🎯神算共振")
            if sid in screener_strict_sids:
                badges.append("🔍週報共振")
            it["resonance_badges"] = badges
    for it in tier4:
        it["resonance_badges"] = []

    tiers = {1: tier1, 2: tier2, 3: tier3, 4: tier4}
    all_rows = tier1 + tier2 + tier3 + tier4
    _attach_chip_event_alerts(all_rows)
    return {
        "tiers": tiers,
        "all_rows": all_rows,
        "all_ids": [x["stock_id"] for x in all_rows],
        "meta": {
            "elite_date": elite_date,
            "screener_week": screener_week,
            "screener_is_bull": screener_is_bull,
            "total_count": len(all_rows),
            "portfolio_load_error": portfolio_load_error,
        },
    }


def _attach_chip_event_alerts(rows: List[Dict[str, Any]]) -> None:
    """Attach local-cache ETF/SPO event badges & LINE alert lines without network calls or failing."""
    if not rows:
        return
    try:
        from src.chip_events import (
            evaluate_stock_chip_events,
            load_cached_spo_events_map,
            load_etf_announcement_events,
        )
        from src.db import ChipDatabase
        from src.etf_pool import compute_etf_constituent_diffs

        db_obj = None
        etf_diffs_map: Dict[str, List[Dict[str, Any]]] = {}
        try:
            db_obj = ChipDatabase()
            etf_diffs_map = compute_etf_constituent_diffs(db_obj)
        except Exception:
            db_obj = None
        spo_map = load_cached_spo_events_map()
        ann_events = load_etf_announcement_events()

        for it in rows:
            sid = str(it.get("stock_id") or "").strip()
            if not sid:
                continue
            price_val = float(it.get("price") or 0.0)
            ce = evaluate_stock_chip_events(
                db_obj,
                sid,
                current_price=price_val,
                spo_map=spo_map,
                etf_diffs_map=etf_diffs_map,
                announcement_events=ann_events,
            )
            it["event_badges"] = [
                b for b in (ce.get("compact_badges") or [])
                if b.get("kind") in ("etf_dist", "etf_change", "spo", "etf_window")
            ]
            it["line_event_alert"] = str(ce.get("line_alert_text") or "")
    except Exception as exc:
        logger.debug(f"4區段附加籌碼事件徽章略過: {exc}")


def main() -> None:
    """Print public preview of the 4-tier watchlist (NO lots/cost printed)."""
    res = build_4tier_watchlist(include_private_details=False)
    meta = res["meta"]
    print(f"=== 4 區段自動化清單預覽（共 {meta['total_count']} 檔）===")
    print(f"神算基準日：{meta['elite_date'] or '無'} ｜ 週報基準週：{meta['screener_week'] or '無'}（{'多頭' if meta['screener_is_bull'] else '🔴月線下觀察'}）")
    for t_num in (1, 2, 3, 4):
        tm = TIER_META[t_num]
        rows = res["tiers"][t_num]
        extra = " [🔴月線下觀察]" if (t_num == 4 and not meta["screener_is_bull"]) else ""
        print(f"\n{tm['icon']} 區段 {t_num}：{tm['title']}（{tm['subtitle']}，{len(rows)} 檔）{extra}")
        if not rows:
            print("  （目前無標的）")
            continue
        for x in rows:
            b_txt = f" [{' '.join(x['resonance_badges'])}]" if x.get("resonance_badges") else ""
            cap_txt = f" | 股本 {x['cap_yi']:.1f}億" if x.get("cap_yi") else ""
            print(f"  - {x['stock_id']} {x['name']}{cap_txt}{b_txt}")


if __name__ == "__main__":
    main()
