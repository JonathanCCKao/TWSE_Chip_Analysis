"""
Monthly Elite Broker Calibration & Forward Scoreboard
=====================================================
Audits the certified Strategy 3 elite broker list on a rolling 60D/180D basis,
tracks zero-lookahead forward performance of daily radar snapshots (`T+1 Open`),
mines Top 5 candidate rising-star brokers from `data/chips.db`, and produces a
mobile-first UX-first HTML calibration report.

Safety invariant: This script NEVER mutates `data/elite_brokers_registry.json`.
All promotions/demotions require explicit human approval.
"""

import argparse
import bisect
import datetime
import html
import json
import sqlite3
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from run_elite_broker_radar import fetch_market_master, fetch_zgb0

TW_TZ = datetime.timezone(datetime.timedelta(hours=8))
DEFAULT_DB = ROOT / "data" / "chips.db"
DEFAULT_REGISTRY = ROOT / "data" / "elite_brokers_registry.json"
DEFAULT_HISTORY_DIR = ROOT / "reports" / "elite_radar" / "history"
DEFAULT_OUT_DIR = ROOT / "reports" / "elite_radar" / "calibration"


def _round_opt(val: Optional[float], ndigits: int = 1) -> Optional[float]:
    if val is None:
        return None
    return round(float(val), ndigits)


def _fmt_pct(val: Optional[float], signed: bool = True) -> str:
    if val is None:
        return "—"
    return f"{val:+.1f}%" if signed else f"{val:.1f}%"


def _fmt_amt(net_wan: float) -> str:
    if abs(net_wan) >= 10000:
        return f"{net_wan / 10000.0:+.2f}億"
    return f"{net_wan:+.0f}萬"


def _resolve_latest_db_date(db_path: Path) -> str:
    if db_path.exists():
        try:
            conn = sqlite3.connect(str(db_path))
            row = conn.execute("SELECT MAX(trade_date) FROM broker_daily_ledger").fetchone()
            conn.close()
            if row and row[0]:
                return str(row[0]).strip()
        except Exception:
            pass
    return datetime.datetime.now(TW_TZ).strftime("%Y-%m-%d")


def load_streak_state(state_path: Path, target_month: str) -> Dict[str, int]:
    """
    Return previous yellow-card streaks for grading `target_month` idempotently.
    If `last_month == target_month`, reuse `prev_streaks` so re-runs never double count.
    """
    if not state_path.exists():
        return {}
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        if str(raw.get("last_month", "")) == target_month:
            return {str(k): int(v) for k, v in (raw.get("prev_streaks") or {}).items()}
        return {str(k): int(v) for k, v in (raw.get("streaks") or {}).items()}
    except Exception:
        return {}


def save_streak_state(
    state_path: Path,
    target_month: str,
    prev_streaks: Dict[str, int],
    new_streaks: Dict[str, int],
) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "last_month": target_month,
        "updated_at": datetime.datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "prev_streaks": prev_streaks,
        "streaks": new_streaks,
    }
    state_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def fetch_ohlcv_map(stock_mkt_map: Dict[str, str], period: str = "15mo") -> Dict[str, Dict[str, Any]]:
    """Download daily Open/Close series via yfinance, flattening MultiIndex columns safely."""
    import yfinance as yf

    ohlcv_map: Dict[str, Dict[str, Any]] = {}
    for sid, mkt in sorted(stock_mkt_map.items()):
        if not sid:
            continue
        if mkt == "櫃":
            candidates = [f"{sid}.TWO", f"{sid}.TW"]
        elif mkt == "市":
            candidates = [f"{sid}.TW", f"{sid}.TWO"]
        else:
            candidates = [f"{sid}.TW", f"{sid}.TWO"]

        df = None
        for ticker in candidates:
            try:
                tmp = yf.download(ticker, period=period, progress=False, auto_adjust=True, threads=False)
                if tmp is not None and not tmp.empty:
                    if isinstance(tmp.columns, pd.MultiIndex):
                        tmp.columns = tmp.columns.get_level_values(0)
                    if "Open" in tmp.columns and "Close" in tmp.columns:
                        tmp = tmp.dropna(subset=["Open", "Close"])
                        if not tmp.empty:
                            df = tmp
                            break
            except Exception:
                continue

        if df is None or df.empty:
            continue

        dates = [idx.strftime("%Y-%m-%d") for idx in df.index]
        opens = [float(x) for x in df["Open"].tolist()]
        closes = [float(x) for x in df["Close"].tolist()]
        ohlcv_map[sid] = {
            "dates": dates,
            "opens": opens,
            "closes": closes,
            "date_to_idx": {d: i for i, d in enumerate(dates)},
        }
    return ohlcv_map


def _forward_ret_from_series(
    series: Optional[Dict[str, Any]],
    signal_date: str,
    horizon: int,
    invert_for_sell: bool = False,
) -> Tuple[Optional[float], Optional[str], Optional[float]]:
    """
    Zero-lookahead return from T+1 Open to T+horizon Close.
    Returns (ret_pct, exit_date, exit_price) or (None, None, None) if not yet settled.
    """
    if not series:
        return None, None, None
    dates = series["dates"]
    opens = series["opens"]
    closes = series["closes"]
    # First trading day strictly AFTER signal_date is T+1
    entry_idx = bisect.bisect_right(dates, signal_date)
    exit_idx = entry_idx + horizon - 1
    if entry_idx >= len(dates) or exit_idx >= len(dates):
        return None, None, None
    entry_p = opens[entry_idx]
    exit_p = closes[exit_idx]
    if entry_p <= 0 or exit_p <= 0:
        return None, None, None
    raw_ret = (exit_p / entry_p - 1.0) * 100.0
    ret = -raw_ret if invert_for_sell else raw_ret
    return ret, dates[exit_idx], exit_p


def _calc_window_metrics(
    rows: List[Dict[str, Any]],
    ohlcv_map: Dict[str, Dict[str, Any]],
    cutoff_dates: set,
) -> Dict[str, Any]:
    """
    Compute directional purity and zero-lookahead T+10/T+20 event metrics for a window.
    Note: `broker_daily_ledger.{buy,sell,net}_shares` are ALREADY in lots (張).
    """
    win_rows = [r for r in rows if r["trade_date"] in cutoff_dates]
    active_rows = [r for r in win_rows if (r["buy_shares"] + r["sell_shares"]) > 0]
    active_days = len({r["trade_date"] for r in active_rows})
    stocks_touched = sorted({r["stock_id"] for r in active_rows})

    if active_rows:
        purities = [
            abs(r["buy_shares"] - r["sell_shares"]) / (r["buy_shares"] + r["sell_shares"]) * 100.0
            for r in active_rows
        ]
        avg_purity = sum(purities) / len(purities)
    else:
        avg_purity = None

    by_stock: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in active_rows:
        by_stock[r["stock_id"]].append(r)

    buy_r10: List[float] = []
    buy_r20: List[float] = []
    sell_avoid10: List[float] = []
    buy_events = 0
    sell_events = 0
    buy_event_stocks: Dict[str, int] = defaultdict(int)
    sell_event_stocks: Dict[str, int] = defaultdict(int)

    for sid, srows in by_stock.items():
        srows.sort(key=lambda x: x["trade_date"])
        series = ohlcv_map.get(sid)
        abs_nets = [abs(r["net_shares"]) for r in srows if abs(r["net_shares"]) > 0]
        med_abs = statistics.median(abs_nets) if abs_nets else 0.0
        thresh = max(10.0, 1.5 * med_abs)

        # Build trading-date index map for 5-trading-day cooldown per stock
        t_dates = series["dates"] if series else sorted({r["trade_date"] for r in srows})
        td_idx = {d: i for i, d in enumerate(t_dates)}
        last_buy_pos = -999
        last_sell_pos = -999

        for r in srows:
            td = r["trade_date"]
            pos = td_idx.get(td, bisect.bisect_left(t_dates, td))
            buy_s = r["buy_shares"]
            sell_s = r["sell_shares"]
            net_s = r["net_shares"]
            tot_s = buy_s + sell_s
            if tot_s <= 0:
                continue

            if net_s >= thresh and (buy_s / tot_s) >= 0.60 and (pos - last_buy_pos) >= 5:
                buy_events += 1
                buy_event_stocks[sid] += 1
                last_buy_pos = pos
                ret10, _, _ = _forward_ret_from_series(series, td, 10, invert_for_sell=False)
                ret20, _, _ = _forward_ret_from_series(series, td, 20, invert_for_sell=False)
                if ret10 is not None:
                    buy_r10.append(ret10)
                if ret20 is not None:
                    buy_r20.append(ret20)

            if net_s <= -thresh and (sell_s / tot_s) >= 0.60 and (pos - last_sell_pos) >= 5:
                sell_events += 1
                sell_event_stocks[sid] += 1
                last_sell_pos = pos
                aret10, _, _ = _forward_ret_from_series(series, td, 10, invert_for_sell=True)
                if aret10 is not None:
                    sell_avoid10.append(aret10)

    def _stats(vals: List[float]) -> Tuple[Optional[float], Optional[float], int]:
        if not vals:
            return None, None, 0
        wins = sum(1 for v in vals if v > 0)
        return wins / len(vals) * 100.0, sum(vals) / len(vals), len(vals)

    b_win10, b_avg10, b_n10 = _stats(buy_r10)
    b_win20, b_avg20, b_n20 = _stats(buy_r20)
    s_win10, s_avg10, s_n10 = _stats(sell_avoid10)

    return {
        "active_days": active_days,
        "stocks_count": len(stocks_touched),
        "stocks": stocks_touched,
        "purity": _round_opt(avg_purity),
        "buy_events": buy_events,
        "buy_settled_10": b_n10,
        "buy_win10": _round_opt(b_win10),
        "buy_avg10": _round_opt(b_avg10),
        "buy_settled_20": b_n20,
        "buy_win20": _round_opt(b_win20),
        "buy_avg20": _round_opt(b_avg20),
        "sell_events": sell_events,
        "sell_settled_10": s_n10,
        "sell_avoid_win10": _round_opt(s_win10),
        "sell_avoid_avg10": _round_opt(s_avg10),
        "buy_event_stocks": dict(buy_event_stocks),
        "sell_event_stocks": dict(sell_event_stocks),
    }


def evaluate_broker_from_ledger(
    rows: List[Dict[str, Any]],
    ohlcv_map: Dict[str, Dict[str, Any]],
    anchor_date: str,
    global_trade_dates: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Evaluate a single broker across rolling 60D and 180D trading windows up to `anchor_date`.
    Each row in `rows` must have: stock_id, trade_date, buy_shares, sell_shares, net_shares (in lots/張).
    """
    filtered = [r for r in rows if r["trade_date"] <= anchor_date]
    if global_trade_dates is None:
        all_td = sorted({r["trade_date"] for r in filtered})
    else:
        all_td = sorted([d for d in global_trade_dates if d <= anchor_date])

    d60 = set(all_td[-60:]) if all_td else set()
    d180 = set(all_td[-180:]) if all_td else set()
    return {
        "d60": _calc_window_metrics(filtered, ohlcv_map, d60),
        "d180": _calc_window_metrics(filtered, ohlcv_map, d180),
    }


def fetch_fubon_30d_health(
    brokers_meta: List[Dict[str, Any]],
    anchor_date: str,
    master: Dict[str, Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """Query Fubon `zgb0` over the last ~32 calendar days for live market-wide purity check."""
    anchor_dt = datetime.date.fromisoformat(anchor_date)
    start_30d = (anchor_dt - datetime.timedelta(days=32)).isoformat()
    health: Dict[str, Dict[str, Any]] = {}
    for bm in brokers_meta:
        bn = bm["broker_name"]
        time.sleep(0.2)
        try:
            rows = fetch_zgb0(bm["bhid"], bm["b_code"], start_30d, anchor_date, master, raise_on_error=True)
        except Exception as exc:
            print(f"  [WARN] Fubon 30D {bn} 連線失敗，將標記為不可用並保留既有黃牌累計: {exc}")
            health[bn] = {"available": False}
            continue
        tot_turnover = sum(r["buy_wan"] + r["sell_wan"] for r in rows)
        if tot_turnover > 0:
            weighted_purity = sum(abs(r["buy_wan"] - r["sell_wan"]) for r in rows) / tot_turnover * 100.0
        else:
            weighted_purity = None
        sig_rows = [r for r in rows if abs(r["net_wan"]) >= 500.0]
        high_purity_cnt_30d = sum(
            1
            for r in sig_rows
            if (r["net_wan"] >= 500.0 and r["buy_purity"] >= 70.0)
            or (r["net_wan"] <= -500.0 and r["sell_purity"] >= 70.0)
        )
        high_purity_share_30d = _round_opt(high_purity_cnt_30d / len(sig_rows) * 100.0) if sig_rows else None
        buys = sorted([r for r in rows if r["net_wan"] > 0], key=lambda x: -x["net_wan"])[:3]
        sells = sorted([r for r in rows if r["net_wan"] < 0], key=lambda x: x["net_wan"])[:2]
        health[bn] = {
            "available": True,
            "mkt_active_stocks_30d": len(rows),
            "mkt_avg_purity_30d": _round_opt(weighted_purity),
            "sig_stocks_30d": len(sig_rows),
            "high_purity_cnt_30d": high_purity_cnt_30d,
            "high_purity_share_30d": high_purity_share_30d,
            "top_buys_30d": [
                {"sid": r["sid"], "name": master.get(r["sid"], {}).get("name", ""), "net_wan": r["net_wan"], "purity": r["buy_purity"]}
                for r in buys
            ],
            "top_sells_30d": [
                {"sid": r["sid"], "name": master.get(r["sid"], {}).get("name", ""), "net_wan": r["net_wan"], "purity": r["sell_purity"]}
                for r in sells
            ],
        }
        print(
            f"  ✓ Fubon 30D {bn:10s} | 檔數={len(rows):2d} | 高純度(>=70%)="
            f"{high_purity_cnt_30d}/{len(sig_rows)} ({_fmt_pct(high_purity_share_30d, signed=False)})"
        )
    return health


def evaluate_forward_scoreboard(
    history_dir: Path,
    ohlcv_map: Dict[str, Dict[str, Any]],
    anchor_date: str,
) -> Dict[str, Any]:
    """
    Evaluate real zero-lookahead picks saved in `history_dir/elite_radar_*.json`.
    Applies 5-trading-day per-stock deduplication per signal category.
    """
    snap_files = sorted(history_dir.glob("elite_radar_*.json")) if history_dir.exists() else []
    snapshots: List[Dict[str, Any]] = []
    for fp in snap_files:
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
            if str(data.get("trade_date", "")) <= anchor_date:
                snapshots.append(data)
        except Exception:
            continue
    snapshots.sort(key=lambda x: x.get("trade_date", ""))

    # Build a combined trading-date calendar from OHLCV + snapshot dates for dedup spacing
    cal_set = {str(s.get("trade_date", "")) for s in snapshots if s.get("trade_date")}
    for ser in ohlcv_map.values():
        cal_set.update(ser["dates"])
    calendar = sorted(cal_set)
    cal_idx = {d: i for i, d in enumerate(calendar)}

    picks: List[Dict[str, Any]] = []
    last_seen: Dict[Tuple[str, str], int] = {}
    broker_attr_vals: Dict[str, List[float]] = defaultdict(list)

    categories = [
        ("smallcap_buys", "小股本10D重押", False),
        ("strike_1d_buys", "單日突襲買超", False),
        ("sell_warnings", "賣超避險警示", True),
    ]

    for snap in snapshots:
        sdate = str(snap.get("trade_date", ""))
        if not sdate:
            continue
        pos = cal_idx.get(sdate, bisect.bisect_left(calendar, sdate))
        for cat_key, cat_label, is_sell in categories:
            for item in snap.get(cat_key) or []:
                sid = str(item.get("sid", "")).strip()
                if not sid:
                    continue
                dedup_key = (cat_key, sid)
                if pos - last_seen.get(dedup_key, -999) < 5:
                    continue
                last_seen[dedup_key] = pos

                series = ohlcv_map.get(sid)
                entry_price: Optional[float] = None
                entry_date: Optional[str] = None
                latest_price: Optional[float] = None
                latest_ret: Optional[float] = None
                r5: Optional[float] = None
                r10: Optional[float] = None
                r20: Optional[float] = None
                status = "待結算"

                if series:
                    eidx = bisect.bisect_right(series["dates"], sdate)
                    # Restrict latest exit to <= anchor_date
                    max_idx = bisect.bisect_right(series["dates"], anchor_date) - 1
                    if eidx <= max_idx and eidx < len(series["dates"]) and series["opens"][eidx] > 0:
                        entry_date = series["dates"][eidx]
                        entry_price = series["opens"][eidx]
                        latest_price = series["closes"][max_idx]
                        raw_lat = (latest_price / entry_price - 1.0) * 100.0
                        latest_ret = -raw_lat if is_sell else raw_lat
                        status = "追蹤中"

                        # Compute T+5 / T+10 / T+20 capped at anchor_date
                        for h, name_h in ((5, "r5"), (10, "r10"), (20, "r20")):
                            xidx = eidx + h - 1
                            if xidx <= max_idx and xidx < len(series["dates"]):
                                raw_h = (series["closes"][xidx] / entry_price - 1.0) * 100.0
                                val_h = -raw_h if is_sell else raw_h
                                if name_h == "r5":
                                    r5 = val_h
                                elif name_h == "r10":
                                    r10 = val_h
                                    status = "已結算T+10"
                                else:
                                    r20 = val_h
                                    status = "已結算T+20"

                if entry_price is None:
                    entry_price = float(item.get("price") or 0.0) or None

                bnames = [b.get("name", "") for b in (item.get("brokers") or []) if b.get("name")]
                if r10 is not None:
                    for bn in bnames:
                        broker_attr_vals[bn].append(r10)

                picks.append({
                    "signal_date": sdate,
                    "category": cat_key,
                    "category_label": cat_label,
                    "is_sell": is_sell,
                    "sid": sid,
                    "name": str(item.get("name", "")),
                    "cb_label": str(item.get("cb_label", "")),
                    "brokers": bnames,
                    "entry_date": entry_date,
                    "entry_price": _round_opt(entry_price, 2),
                    "latest_price": _round_opt(latest_price, 2),
                    "r5": _round_opt(r5),
                    "r10": _round_opt(r10),
                    "r20": _round_opt(r20),
                    "latest_ret": _round_opt(latest_ret),
                    "status": status,
                })

    def _agg_cat(cat_key: Optional[str] = None) -> Dict[str, Any]:
        sub = [p for p in picks if (cat_key is None or p["category"] == cat_key)]
        v5 = [p["r5"] for p in sub if p["r5"] is not None]
        v10 = [p["r10"] for p in sub if p["r10"] is not None]
        v20 = [p["r20"] for p in sub if p["r20"] is not None]
        return {
            "tracked": len(sub),
            "settled_t5": len(v5),
            "win5": _round_opt(sum(1 for x in v5 if x > 0) / len(v5) * 100.0) if v5 else None,
            "avg5": _round_opt(sum(v5) / len(v5)) if v5 else None,
            "settled_t10": len(v10),
            "win10": _round_opt(sum(1 for x in v10 if x > 0) / len(v10) * 100.0) if v10 else None,
            "avg10": _round_opt(sum(v10) / len(v10)) if v10 else None,
            "settled_t20": len(v20),
            "win20": _round_opt(sum(1 for x in v20 if x > 0) / len(v20) * 100.0) if v20 else None,
            "avg20": _round_opt(sum(v20) / len(v20)) if v20 else None,
        }

    broker_attribution: Dict[str, Dict[str, Any]] = {}
    for bn, vals in broker_attr_vals.items():
        broker_attribution[bn] = {
            "settled_t10": len(vals),
            "win10": _round_opt(sum(1 for v in vals if v > 0) / len(vals) * 100.0),
            "avg10": _round_opt(sum(vals) / len(vals)),
        }

    summary = {
        "snapshot_count": len(snapshots),
        "first_date": snapshots[0]["trade_date"] if snapshots else None,
        "last_date": snapshots[-1]["trade_date"] if snapshots else None,
        "overall": _agg_cat(None),
        "by_category": {
            "smallcap_buys": _agg_cat("smallcap_buys"),
            "strike_1d_buys": _agg_cat("strike_1d_buys"),
            "sell_warnings": _agg_cat("sell_warnings"),
        },
    }
    return {
        "summary": summary,
        "picks": picks,
        "broker_attribution": broker_attribution,
    }


def grade_registered_broker(
    broker_meta: Dict[str, Any],
    db_metrics: Dict[str, Any],
    fubon_30d: Optional[Dict[str, Any]],
    fwd_attr: Optional[Dict[str, Any]],
    prev_streak: int,
) -> Dict[str, Any]:
    """
    Three-tier monthly calibration decision engine:
      - QUIET (⏸️ 低頻休息): low 60D activity without purity collapse -> keeps prev_streak
      - YELLOW_CARD (🟡 黃牌觀察): 1st consecutive month failing checks
      - DEMOTE (🔴 建議除名): >= 2 consecutive months failing checks
      - KEEP (🏆 維持正式): healthy -> resets streak to 0
    """
    d60 = db_metrics.get("d60") or {}
    d180 = db_metrics.get("d180") or {}
    fubon_ok = (fubon_30d is not None) and (fubon_30d.get("available", True) is not False)
    sig_cnt = int((fubon_30d or {}).get("sig_stocks_30d") or 0) if fubon_ok else 0
    hp_cnt = int((fubon_30d or {}).get("high_purity_cnt_30d") or 0) if fubon_ok else 0
    hp_share = (fubon_30d or {}).get("high_purity_share_30d") if fubon_ok else None
    d60_purity = d60.get("purity")
    buy_n10 = int(d60["buy_settled_10"]) if d60.get("buy_settled_10") is not None else int(d60.get("buy_events") or 0)
    buy_avg10 = d60.get("buy_avg10")
    buy_win10 = d60.get("buy_win10")
    sell_n10 = int(d60["sell_settled_10"]) if d60.get("sell_settled_10") is not None else int(d60.get("sell_events") or 0)
    sell_aw10 = d60.get("sell_avoid_win10")
    has_db_edge = (
        (buy_n10 >= 3 and buy_win10 is not None and buy_win10 >= 55.0)
        or (sell_n10 >= 3 and sell_aw10 is not None and sell_aw10 >= 55.0)
    )
    fubon_collapse = (
        fubon_ok
        and sig_cnt >= 20
        and hp_cnt <= 3
        and hp_share is not None
        and hp_share < 8.0
        and d60_purity is not None
        and d60_purity < 35.0
        and not has_db_edge
    )

    d60_active = int(d60.get("active_days") or 0)
    d180_purity = d180.get("purity")

    if d60_active < 3 and not fubon_collapse and d180_purity is not None and d180_purity >= 50.0:
        return {
            "broker_name": broker_meta["broker_name"],
            "action": "QUIET",
            "badge": "⏸️ 低頻休息",
            "streak": int(prev_streak),
            "reasons": [f"DB近60日僅活躍{d60_active}日，屬低頻波段空窗；180日純度{d180_purity:.1f}%仍穩健"],
        }

    yellow_reasons: List[str] = []
    if fubon_collapse:
        yellow_reasons.append(
            f"全市場30日高純度(≥70%)僅{hp_cnt}/{sig_cnt}檔({hp_share:.1f}%)且DB60D純度{d60_purity:.1f}%，疑似雜訊過高／轉為當沖"
        )

    offset_by_sell = (sell_n10 >= 3 and sell_aw10 is not None and sell_aw10 >= 55.0)
    if (
        buy_n10 >= 3
        and buy_avg10 is not None
        and buy_win10 is not None
        and buy_avg10 < -2.0
        and buy_win10 < 40.0
        and not offset_by_sell
    ):
        yellow_reasons.append(f"DB近60日買進已結算{buy_n10}次 T+10均{buy_avg10:+.1f}%／勝率{buy_win10:.0f}%")

    fwd_n = int((fwd_attr or {}).get("settled_t10") or 0)
    fwd_w = (fwd_attr or {}).get("win10")
    fwd_a = (fwd_attr or {}).get("avg10")
    if fwd_n >= 5 and fwd_w is not None and fwd_a is not None and fwd_w < 40.0 and fwd_a < -2.0:
        yellow_reasons.append(f"前瞻記分板{fwd_n}筆 T+10勝率{fwd_w:.0f}%／均{fwd_a:+.1f}%")

    if yellow_reasons:
        new_streak = int(prev_streak) + 1
        if new_streak >= 2:
            action, badge = "DEMOTE", "🔴 建議除名"
        else:
            action, badge = "YELLOW_CARD", "🟡 黃牌觀察"
        return {
            "broker_name": broker_meta["broker_name"],
            "action": action,
            "badge": badge,
            "streak": new_streak,
            "reasons": yellow_reasons,
        }

    notes: List[str] = []
    if d60_purity is not None:
        notes.append(f"60日純度{d60_purity:.1f}%")
    if sig_cnt > 0:
        notes.append(f"全市場30D高純度{hp_cnt}/{sig_cnt}檔")
    if fubon_ok and sig_cnt >= 20 and hp_cnt <= 3 and has_db_edge:
        notes.append("散戶混合大點，靠波段勝率抵銷雜訊")
    if offset_by_sell:
        notes.append(f"賣頂避險勝率{sell_aw10:.0f}%抵銷")
    final_streak = 0
    if not fubon_ok and int(prev_streak) > 0:
        final_streak = int(prev_streak)
        notes.append("⚠️ 本次 Fubon 30D 不可用，保留既有黃牌累計（不重置）")
    return {
        "broker_name": broker_meta["broker_name"],
        "action": "KEEP",
        "badge": "🏆 維持正式",
        "streak": final_streak,
        "reasons": notes or ["指標正常，維持正式名單"],
    }


def mine_candidate_brokers(
    conn: sqlite3.Connection,
    registered_names: set,
    ohlcv_map: Dict[str, Dict[str, Any]],
    anchor_date: str,
    master: Dict[str, Dict[str, Any]],
    global_trade_dates: List[str],
    top_n: int = 5,
) -> List[Dict[str, Any]]:
    """Scan non-registered branch brokers in `broker_daily_ledger` and return Top N rising stars."""
    d180_start = global_trade_dates[-180] if len(global_trade_dates) >= 180 else (global_trade_dates[0] if global_trade_dates else "2000-01-01")
    cur = conn.execute(
        """
        SELECT broker_name, bhid, b_code, stock_id, trade_date, buy_shares, sell_shares, net_shares
        FROM broker_daily_ledger
        WHERE trade_date >= ? AND trade_date <= ?
          AND broker_name LIKE '%-%'
          AND bhid IS NOT NULL AND bhid != ''
          AND b_code IS NOT NULL AND b_code != ''
        """,
        (d180_start, anchor_date),
    )

    by_broker: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    codes_map: Dict[str, Tuple[str, str]] = {}
    for bn, bhid, bc, sid, td, bs, ss, ns in cur.fetchall():
        if bn in registered_names:
            continue
        codes_map[bn] = (str(bhid).strip(), str(bc).strip())
        by_broker[bn].append({
            "stock_id": str(sid).strip(),
            "trade_date": str(td).strip(),
            "buy_shares": float(bs or 0.0),
            "sell_shares": float(ss or 0.0),
            "net_shares": float(ns or 0.0),
        })

    candidates: List[Dict[str, Any]] = []
    for bn, rows in by_broker.items():
        metrics = evaluate_broker_from_ledger(rows, ohlcv_map, anchor_date, global_trade_dates=global_trade_dates)
        d60 = metrics["d60"]
        d180 = metrics["d180"]
        act180 = d180["active_days"]
        pur180 = d180["purity"] or 0.0
        pur60 = d60["purity"]
        ev_tot = d180["buy_events"] + d180["sell_events"]
        b_n10 = int(d180.get("buy_settled_10", d180["buy_events"]))
        b_n20 = int(d180.get("buy_settled_20", d180["buy_events"]))
        s_n10 = int(d180.get("sell_settled_10", d180["sell_events"]))
        if act180 < 8 or pur180 < 55.0 or ev_tot < 4 or (b_n10 + s_n10) < 3:
            continue

        bw10 = d180["buy_win10"]
        ba10 = d180["buy_avg10"]
        bw20 = d180["buy_win20"]
        ba20 = d180["buy_avg20"]
        sw10 = d180["sell_avoid_win10"]
        sa10 = d180["sell_avoid_avg10"]

        buy_edge = (
            (b_n10 >= 3 and bw10 is not None and ba10 is not None and bw10 >= 60.0 and ba10 >= 2.0)
            or (b_n20 >= 3 and bw20 is not None and ba20 is not None and bw20 >= 60.0 and ba20 >= 3.0)
        )
        sell_edge = s_n10 >= 3 and (
            sw10 is not None and sa10 is not None and sw10 >= 65.0 and sa10 >= 2.0
        )
        locker_edge = (
            ((pur60 is not None and pur60 >= 75.0) or pur180 >= 75.0)
            and ((b_n20 >= 2 and ba20 is not None and ba20 > 0) or (b_n10 >= 2 and ba10 is not None and ba10 > 0))
        )
        if not (buy_edge or sell_edge or locker_edge):
            continue

        if buy_edge and sell_edge:
            style, role = "swing", "候補雙向波段高手"
        elif sell_edge:
            style, role = "swing", "候補賣頂避險神手"
        elif locker_edge and not buy_edge:
            style, role = "locker", "候補高純度鎖碼戶"
        else:
            style, role = "swing", "候補低接波段新秀"

        # Composite ranking score
        score = pur180 * 0.45 + d180["stocks_count"] * 4.0 + min(ev_tot, 20) * 1.2
        if buy_edge:
            score += max(ba10 or 0.0, ba20 or 0.0) * 2.5 + (max(bw10 or 0.0, bw20 or 0.0) - 50.0) * 0.5
        if sell_edge:
            score += (sa10 or 0.0) * 2.0 + ((sw10 or 0.0) - 50.0) * 0.4
        if locker_edge:
            score += 8.0

        proof_sids = sorted(
            set(d180["buy_event_stocks"].keys()) | set(d180["sell_event_stocks"].keys())
        )[:4]
        proof_stocks = [
            f"{sid}{master.get(sid, {}).get('name', '')}".strip()
            for sid in proof_sids
        ]
        bhid, bc = codes_map[bn]
        candidates.append({
            "broker_name": bn,
            "bhid": bhid,
            "b_code": bc,
            "style": style,
            "role": role,
            "stocks_count": d180["stocks_count"],
            "active_days_180d": act180,
            "proof_stocks": proof_stocks,
            "purity_60d": pur60,
            "purity_180d": _round_opt(pur180),
            "buy_events_180d": d180["buy_events"],
            "buy_win10": bw10,
            "buy_avg10": ba10,
            "buy_win20": bw20,
            "buy_avg20": ba20,
            "sell_events_180d": d180["sell_events"],
            "sell_avoid_win10": sw10,
            "sell_avoid_avg10": sa10,
            "edges": [lbl for flag, lbl in ((buy_edge, "買進優勢"), (sell_edge, "賣頂優勢"), (locker_edge, "高純度鎖碼")) if flag],
            "score": round(score, 1),
        })

    candidates.sort(key=lambda x: (-x["score"], -(x["purity_180d"] or 0.0)))
    return candidates[:top_n]


def build_calibration_html(
    month: str,
    anchor_date: str,
    counts: Dict[str, int],
    broker_audits: List[Dict[str, Any]],
    scoreboard: Dict[str, Any],
    candidates: List[Dict[str, Any]],
) -> str:
    tw_now = datetime.datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M")
    ym_label = f"{month[:4]}-{month[4:6]}" if len(month) == 6 else month

    def _badge_style(action: str) -> str:
        return {
            "KEEP": "background:#ecfdf5;color:#047857;border:1px solid #a7f3d0;",
            "QUIET": "background:#f1f5f9;color:#475569;border:1px solid #cbd5e1;",
            "YELLOW_CARD": "background:#fffbeb;color:#b45309;border:1px solid #fde68a;",
            "DEMOTE": "background:#fef2f2;color:#b91c1c;border:1px solid #fecaca;",
        }.get(action, "background:#f3f4f6;color:#374151;")

    def _ret_cls(val: Optional[float]) -> str:
        if val is None:
            return ""
        return "pos" if val > 0 else ("neg" if val < 0 else "")

    audit_rows_html = []
    for a in broker_audits:
        d60 = a["db_metrics"]["d60"]
        d180 = a["db_metrics"]["d180"]
        fb = a.get("fubon_30d") or {}
        fa = a.get("fwd_attr") or {}
        if fb.get("sig_stocks_30d"):
            fb_txt = f"{fb['high_purity_cnt_30d']}/{fb['sig_stocks_30d']}檔 ({fb['high_purity_share_30d']:.1f}%)"
            fb_sub = "<div class='subcell'>高純度≥70%</div>"
        elif fb.get("mkt_avg_purity_30d") is not None:
            fb_txt = f"{fb['mkt_avg_purity_30d']:.1f}% ({fb['mkt_active_stocks_30d']}檔)"
            fb_sub = ""
        else:
            fb_txt = "未抓／無資料"
            fb_sub = ""
        b60_txt = f"{d60['buy_events']}次｜{_fmt_pct(d60['buy_win10'], False)} / {_fmt_pct(d60['buy_avg10'])}" if d60["buy_events"] else "—"
        s60_txt = f"{d60['sell_events']}次｜{_fmt_pct(d60['sell_avoid_win10'], False)} / {_fmt_pct(d60['sell_avoid_avg10'])}" if d60["sell_events"] else "—"
        fwd_txt = f"{fa['settled_t10']}筆｜{_fmt_pct(fa['win10'], False)} / {_fmt_pct(fa['avg10'])}" if fa.get("settled_t10") else "冷啟動累積中"
        reasons_txt = "；".join(a["reasons"])
        audit_rows_html.append(
            f"<tr>"
            f"<td><b>{html.escape(a['broker_name'])}</b><div class='subcell'>{html.escape(a.get('role',''))}</div></td>"
            f"<td><span class='badge' style='{_badge_style(a['action'])}'>{html.escape(a['badge'])}</span>"
            f"<div class='subcell'>連黃 {a['streak']} 月</div></td>"
            f"<td class='num'>{_fmt_pct(d60.get('purity'), False)}<div class='subcell'>{d60['active_days']}日</div></td>"
            f"<td class='num'>{_fmt_pct(d180.get('purity'), False)}<div class='subcell'>{d180['active_days']}日</div></td>"
            f"<td class='num'>{html.escape(fb_txt)}{fb_sub}</td>"
            f"<td class='num'>{html.escape(b60_txt)}</td>"
            f"<td class='num'>{html.escape(s60_txt)}</td>"
            f"<td class='num'>{html.escape(fwd_txt)}</td>"
            f"<td class='reason'>{html.escape(reasons_txt)}</td>"
            f"</tr>"
        )

    sb_sum = scoreboard["summary"]
    sb_ov = sb_sum["overall"]
    sb_picks = scoreboard["picks"]
    sb_rows_html = []
    if sb_picks:
        for p in sorted(sb_picks, key=lambda x: (x["signal_date"], x["category"]), reverse=True)[:40]:
            ep_txt = f"{p['entry_price']:.1f}" if p["entry_price"] else "—"
            sb_rows_html.append(
                f"<tr>"
                f"<td>{html.escape(p['signal_date'])}</td>"
                f"<td>{html.escape(p['category_label'])}</td>"
                f"<td><b>{html.escape(p['sid'])} {html.escape(p['name'])}</b><div class='subcell'>{html.escape(', '.join(p['brokers'][:2]))}</div></td>"
                f"<td class='num'>{ep_txt}</td>"
                f"<td class='num {_ret_cls(p['r5'])}'>{_fmt_pct(p['r5'])}</td>"
                f"<td class='num {_ret_cls(p['r10'])}'>{_fmt_pct(p['r10'])}</td>"
                f"<td class='num {_ret_cls(p['r20'])}'>{_fmt_pct(p['r20'])}</td>"
                f"<td class='num {_ret_cls(p['latest_ret'])}'>{_fmt_pct(p['latest_ret'])}</td>"
                f"<td><span class='pill'>{html.escape(p['status'])}</span></td>"
                f"</tr>"
            )
    else:
        sb_rows_html.append("<tr><td colspan='9' class='empty'>尚無歷史前瞻快照，將於每日策略三執行後自動累積。</td></tr>")

    cand_rows_html = []
    cand_json_list = []
    if candidates:
        for c in candidates:
            b_txt = (
                f"{c['buy_events_180d']}次｜T10勝{_fmt_pct(c['buy_win10'], False)}({_fmt_pct(c['buy_avg10'])})"
                if c["buy_events_180d"] else "—"
            )
            s_txt = (
                f"{c['sell_events_180d']}次｜避跌{_fmt_pct(c['sell_avoid_win10'], False)}({_fmt_pct(c['sell_avoid_avg10'])})"
                if c["sell_events_180d"] else "—"
            )
            sample_note = (
                "<div class='subcell' style='color:#b45309;font-weight:700;'>⚠️ 單股樣本（建議先試訓1個月）</div>"
                if c["stocks_count"] == 1
                else ""
            )
            cand_rows_html.append(
                f"<tr>"
                f"<td><b>{html.escape(c['broker_name'])}</b><div class='subcell'>{html.escape('／'.join(c['edges']))}</div></td>"
                f"<td class='num'>{c['stocks_count']} 檔<div class='subcell'>{html.escape('、'.join(c['proof_stocks'][:2]))}</div>{sample_note}</td>"
                f"<td class='num'>{_fmt_pct(c['purity_60d'], False)}</td>"
                f"<td class='num'><b>{_fmt_pct(c['purity_180d'], False)}</b></td>"
                f"<td class='num'>{html.escape(b_txt)}</td>"
                f"<td class='num'>{html.escape(s_txt)}</td>"
                f"<td class='num'><b>{c['score']:.1f}</b></td>"
                f"</tr>"
            )
            cand_json_list.append({
                "broker_name": c["broker_name"],
                "bhid": c["bhid"],
                "b_code": c["b_code"],
                "style": c["style"],
                "role": c["role"],
                "tier": "candidate",
                "added_at": anchor_date,
                "proof": f"180D純度{c['purity_180d']:.0f}%、{','.join(c['proof_stocks'][:3])}；買T10勝{_fmt_pct(c['buy_win10'], False)}/賣避跌{_fmt_pct(c['sell_avoid_win10'], False)}",
            })
    else:
        cand_rows_html.append("<tr><td colspan='7' class='empty'>本期資料庫未篩出符合嚴格門檻之新候補分點。</td></tr>")

    cand_snippet = html.escape(json.dumps(cand_json_list, ensure_ascii=False, indent=2))
    top_cand_headline = "、".join(c["broker_name"] for c in candidates[:3]) if candidates else "本期無符合門檻候補"
    alert_headline = (
        f"黃牌 {counts['YELLOW_CARD']} 家 / 建議除名 {counts['DEMOTE']} 家"
        if (counts["YELLOW_CARD"] or counts["DEMOTE"])
        else "全數健康，無黃牌／除名警示"
    )

    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>神算名單月度校準報表（{ym_label}）</title>
  <style>
    :root {{
      --navy:#162238; --bg:#f3f5f9; --card:#fff; --border:#e5e7eb;
      --text:#111827; --muted:#6b7280; --red:#d93025; --green:#059669;
    }}
    * {{ box-sizing:border-box; }}
    body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Noto Sans TC","Microsoft JhengHei",sans-serif; background:var(--bg); color:var(--text); line-height:1.45; }}
    header {{ background:linear-gradient(135deg,#162238 0%,#233a5e 100%); color:#fff; padding:18px 16px; }}
    .wrap {{ max-width:1180px; margin:0 auto; }}
    .htop {{ display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:8px; }}
    h1 {{ margin:0; font-size:1.22rem; }}
    .back {{ color:#e2e8f0; text-decoration:none; font-size:0.82rem; border:1px solid rgba(255,255,255,.3); padding:4px 10px; border-radius:999px; }}
    .sub {{ font-size:0.8rem; color:#c5d4ec; margin-top:6px; }}
    main {{ padding:14px 12px 24px; }}
    .exec {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(220px,1fr)); gap:10px; margin-bottom:14px; }}
    .ecard {{ background:var(--card); border:1px solid var(--border); border-left:4px solid var(--navy); border-radius:10px; padding:12px 14px; }}
    .ecard.warn {{ border-left-color:#d97706; }}
    .ecard.cand {{ border-left-color:var(--red); }}
    .ecard .k {{ font-size:0.75rem; color:var(--muted); font-weight:700; margin-bottom:4px; }}
    .ecard .v {{ font-size:0.98rem; font-weight:800; }}
    .panel {{ background:var(--card); border:1px solid var(--border); border-radius:12px; padding:14px; margin-bottom:14px; overflow-x:auto; }}
    h2 {{ margin:0 0 10px; font-size:1rem; }}
    table {{ width:100%; border-collapse:collapse; font-size:0.8rem; min-width:760px; }}
    th, td {{ padding:8px 7px; border-bottom:1px solid #f1f5f9; text-align:left; vertical-align:top; }}
    th {{ background:#f8fafc; color:#475569; font-weight:700; white-space:nowrap; }}
    td.num, th.num {{ text-align:right; white-space:nowrap; }}
    .subcell {{ font-size:0.7rem; color:var(--muted); font-weight:400; margin-top:2px; }}
    .reason {{ font-size:0.75rem; color:#334155; max-width:260px; }}
    .badge {{ display:inline-block; font-size:0.72rem; font-weight:700; padding:2px 8px; border-radius:999px; white-space:nowrap; }}
    .pill {{ display:inline-block; font-size:0.7rem; background:#f1f5f9; color:#334155; padding:2px 7px; border-radius:6px; white-space:nowrap; }}
    .pos {{ color:var(--red); font-weight:700; }}
    .neg {{ color:var(--green); font-weight:700; }}
    .empty {{ text-align:center; color:var(--muted); padding:16px; }}
    .kpi-row {{ display:flex; flex-wrap:wrap; gap:8px; margin-bottom:10px; font-size:0.78rem; }}
    .kpi-chip {{ background:#f8fafc; border:1px solid var(--border); border-radius:8px; padding:6px 10px; }}
    pre {{ background:#0f172a; color:#e2e8f0; padding:12px; border-radius:8px; overflow-x:auto; font-size:0.74rem; line-height:1.45; }}
    .notice {{ background:#fffbeb; border:1px solid #fde68a; border-radius:10px; padding:10px 14px; font-size:0.78rem; color:#92400e; margin-bottom:14px; }}
    footer {{ text-align:center; color:var(--muted); font-size:0.74rem; padding:14px 0 26px; }}
  </style>
</head>
<body>
  <header>
    <div class="wrap">
      <div class="htop">
        <h1>🧭 神算名單月度校準報表（{ym_label}）</h1>
        <a class="back" href="../../../index.html">← 回戰報總覽</a>
      </div>
      <div class="sub">交易基準日：{html.escape(anchor_date)}｜滾動 60D/180D 健檢＋前瞻記分板＋候補試訓挖掘｜產出：{tw_now} (TW)</div>
    </div>
  </header>
  <main class="wrap">
    <div class="exec">
      <div class="ecard">
        <div class="k">🏆 3 秒總覽：正式名單（{len(broker_audits)} 家）</div>
        <div class="v">維持 {counts['KEEP']} ｜ 休息 {counts['QUIET']}</div>
      </div>
      <div class="ecard warn">
        <div class="k">⚠️ 黃牌／除名警戒（連 2 月才除名）</div>
        <div class="v">{html.escape(alert_headline)}</div>
      </div>
      <div class="ecard cand">
        <div class="k">🌱 本月候補新秀 Top 3</div>
        <div class="v">{html.escape(top_cand_headline)}</div>
      </div>
      <div class="ecard">
        <div class="k">📊 前瞻記分板（零未來函數 T+1 Open）</div>
        <div class="v">{sb_sum['snapshot_count']} 天快照 ｜ T+10 已結算 {sb_ov['settled_t10']} 筆</div>
      </div>
    </div>

    <div class="notice">
      🔒 <b>人機把關聲明</b>：本報表僅產出升降級建議，<b>絕不自動改寫</b> <code>data/elite_brokers_registry.json</code>。所有正式晉升或除名須由你拍板確認後再更新。
    </div>

    <section class="panel">
      <h2>一、{len(broker_audits)} 大認證神算分點健檢（滾動 60D／180D ＋ 全市場 30D）</h2>
      <table>
        <thead>
          <tr>
            <th>分點 / 角色</th><th>判定</th><th class="num">DB 60D 純度</th><th class="num">DB 180D 純度</th>
            <th class="num">全市場 30D</th><th class="num">60D 買進(T+10)</th><th class="num">60D 賣頂避跌</th>
            <th class="num">前瞻歸因(T+10)</th><th>判定依據</th>
          </tr>
        </thead>
        <tbody>{''.join(audit_rows_html)}</tbody>
      </table>
    </section>

    <section class="panel">
      <h2>二、策略三歷史選股「零未來函數」前瞻記分板</h2>
      <div class="kpi-row">
        <div class="kpi-chip">快照區間：<b>{html.escape(str(sb_sum['first_date'] or '—'))} ～ {html.escape(str(sb_sum['last_date'] or '—'))}</b></div>
        <div class="kpi-chip">追蹤訊號：<b>{sb_ov['tracked']} 筆</b>（5日去重）</div>
        <div class="kpi-chip">T+5 勝率/均：<b>{_fmt_pct(sb_ov['win5'], False)} / {_fmt_pct(sb_ov['avg5'])}</b></div>
        <div class="kpi-chip">T+10 勝率/均：<b>{_fmt_pct(sb_ov['win10'], False)} / {_fmt_pct(sb_ov['avg10'])}</b></div>
        <div class="kpi-chip">T+20 勝率/均：<b>{_fmt_pct(sb_ov['win20'], False)} / {_fmt_pct(sb_ov['avg20'])}</b></div>
      </div>
      <table>
        <thead>
          <tr>
            <th>訊號日</th><th>類別</th><th>標的 / 參與分點</th><th class="num">T+1 Open</th>
            <th class="num">T+5</th><th class="num">T+10</th><th class="num">T+20</th><th class="num">最新</th><th>狀態</th>
          </tr>
        </thead>
        <tbody>{''.join(sb_rows_html)}</tbody>
      </table>
    </section>

    <section class="panel">
      <h2>三、資料庫自動挖掘：Top {len(candidates)} 候補試訓分點池</h2>
      <table>
        <thead>
          <tr>
            <th>分點 / 優勢</th><th class="num">涵蓋股數</th><th class="num">60D 純度</th><th class="num">180D 純度</th>
            <th class="num">180D 買進(T+10)</th><th class="num">180D 賣頂避跌</th><th class="num">綜合分</th>
          </tr>
        </thead>
        <tbody>{''.join(cand_rows_html)}</tbody>
      </table>
      <details style="margin-top:10px;">
        <summary style="cursor:pointer;font-size:0.8rem;font-weight:700;color:#475569;">📋 展開候補名單 JSON 片段（拍板晉升用）</summary>
        <pre>{cand_snippet}</pre>
      </details>
    </section>
  </main>
  <footer>TWSE Chip Strategy Agent ｜ 月度校準報表（{ym_label}）｜ 規則：低頻休息不誤殺、連續 2 個月黃牌才建議除名</footer>
</body>
</html>"""


def main() -> int:
    parser = argparse.ArgumentParser(description="Monthly Elite Broker Calibration & Forward Scoreboard")
    parser.add_argument("--date", default="", help="Anchor trade date YYYY-MM-DD (default: latest in chips.db)")
    parser.add_argument("--month", default="", help="Target calibration month YYYYMM (default: anchor YYYYMM)")
    parser.add_argument("--monthly-auto", action="store_true", help="Only run on TW days 1-7 if month report missing")
    parser.add_argument("--no-fubon", action="store_true", help="Skip live Fubon zgb0 30D health queries")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--history-dir", type=Path, default=DEFAULT_HISTORY_DIR)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    args = parser.parse_args()

    tw_today = datetime.datetime.now(TW_TZ).date()
    anchor = args.date.strip()
    if anchor and len(anchor) == 8 and anchor.isdigit():
        anchor = f"{anchor[:4]}-{anchor[4:6]}-{anchor[6:8]}"
    if not anchor:
        anchor = _resolve_latest_db_date(args.db)

    target_month = args.month.strip() or anchor.replace("-", "")[:6]
    out_dir = args.out_dir
    html_path = out_dir / f"calibration_{target_month}.html"

    if args.monthly_auto:
        if tw_today.day > 7:
            print(f"[SKIP] --monthly-auto: 今日為 {tw_today.isoformat()}（非每月 1～7 日），略過校準。")
            return 0
        if html_path.exists():
            print(f"[SKIP] --monthly-auto: 本月校準報表已存在（{html_path}），略過重複執行。")
            return 0

    reg = json.loads(args.registry.read_text(encoding="utf-8"))
    brokers_meta = reg["brokers"]
    registered_names = {b["broker_name"] for b in brokers_meta}
    print(f"[INFO] 開始神算名單月度校準｜月份={target_month}｜基準日={anchor}｜正式名單={len(brokers_meta)} 家")

    # Fetch market master (stock names & market hint市/櫃)
    master: Dict[str, Dict[str, Any]] = {}
    try:
        master = fetch_market_master()
        print(f"[INFO] 已載入上市櫃主檔：{len(master)} 檔")
    except Exception as e:
        print(f"[WARN] 主檔取得失敗，將改用預設 .TW/.TWO 備援：{e}")

    # Query DB coverage & build OHLCV stock universe
    conn = sqlite3.connect(str(args.db))
    global_trade_dates = [
        str(r[0])
        for r in conn.execute(
            "SELECT DISTINCT trade_date FROM broker_daily_ledger WHERE trade_date <= ? ORDER BY trade_date",
            (anchor,),
        ).fetchall()
    ]
    db_stocks = {
        str(r[0]).strip()
        for r in conn.execute("SELECT DISTINCT stock_id FROM broker_daily_ledger").fetchall()
        if r[0]
    }
    snap_stocks = set()
    if args.history_dir.exists():
        for fp in args.history_dir.glob("elite_radar_*.json"):
            try:
                sd = json.loads(fp.read_text(encoding="utf-8"))
                for ck in ("smallcap_buys", "strike_1d_buys", "sell_warnings"):
                    for it in sd.get(ck) or []:
                        if it.get("sid"):
                            snap_stocks.add(str(it["sid"]).strip())
            except Exception:
                continue

    stock_mkt_map = {
        sid: str(master.get(sid, {}).get("mkt") or "")
        for sid in (db_stocks | snap_stocks)
    }
    print(f"[INFO] 載入 yfinance OHLCV（共 {len(stock_mkt_map)} 檔）...")
    ohlcv_map = fetch_ohlcv_map(stock_mkt_map, period="15mo")
    print(f"[INFO] OHLCV 成功取得 {len(ohlcv_map)} / {len(stock_mkt_map)} 檔")

    # Pillar 1: DB metrics for registered brokers
    reg_db_rows: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    if registered_names:
        ph = ",".join(["?"] * len(registered_names))
        cur = conn.execute(
            f"""
            SELECT broker_name, stock_id, trade_date, buy_shares, sell_shares, net_shares
            FROM broker_daily_ledger
            WHERE broker_name IN ({ph}) AND trade_date <= ?
            """,
            (*sorted(registered_names), anchor),
        )
        for bn, sid, td, bs, ss, ns in cur.fetchall():
            reg_db_rows[bn].append({
                "stock_id": str(sid).strip(),
                "trade_date": str(td).strip(),
                "buy_shares": float(bs or 0.0),
                "sell_shares": float(ss or 0.0),
                "net_shares": float(ns or 0.0),
            })

    fubon_health: Dict[str, Dict[str, Any]] = {}
    if not args.no_fubon and master:
        print("[INFO] 執行 Fubon zgb0 全市場 30D 健康檢查...")
        fubon_health = fetch_fubon_30d_health(brokers_meta, anchor, master)
    else:
        print("[INFO] 已略過 Fubon 30D 查詢（--no-fubon 或主檔不可用）。")

    # Pillar 2: Forward scoreboard
    scoreboard = evaluate_forward_scoreboard(args.history_dir, ohlcv_map, anchor)
    fwd_attr_map = scoreboard["broker_attribution"]

    # Grade registered brokers with idempotent streaks
    state_path = out_dir / "calibration_state.json"
    prev_streaks = load_streak_state(state_path, target_month)
    new_streaks: Dict[str, int] = {}
    counts = {"KEEP": 0, "QUIET": 0, "YELLOW_CARD": 0, "DEMOTE": 0}
    broker_audits: List[Dict[str, Any]] = []

    for bm in brokers_meta:
        bn = bm["broker_name"]
        db_m = evaluate_broker_from_ledger(reg_db_rows.get(bn, []), ohlcv_map, anchor, global_trade_dates=global_trade_dates)
        fb = fubon_health.get(bn)
        fa = fwd_attr_map.get(bn)
        grade = grade_registered_broker(bm, db_m, fb, fa, prev_streaks.get(bn, 0))
        new_streaks[bn] = grade["streak"]
        counts[grade["action"]] = counts.get(grade["action"], 0) + 1
        broker_audits.append({
            **grade,
            "role": bm.get("role", ""),
            "style": bm.get("style", ""),
            "db_metrics": db_m,
            "fubon_30d": fb,
            "fwd_attr": fa,
        })

    # Pillar 3: Mine Top 5 candidates
    candidates = mine_candidate_brokers(
        conn, registered_names, ohlcv_map, anchor, master, global_trade_dates, top_n=5
    )
    conn.close()

    # Save outputs (never touches elite_brokers_registry.json)
    out_dir.mkdir(parents=True, exist_ok=True)
    html_content = build_calibration_html(target_month, anchor, counts, broker_audits, scoreboard, candidates)
    html_path.write_text(html_content, encoding="utf-8")
    save_streak_state(state_path, target_month, prev_streaks, new_streaks)

    report_href = f"reports/elite_radar/calibration/{html_path.name}"
    latest_payload = {
        "month": target_month,
        "generated_date": tw_today.isoformat(),
        "anchor_date": anchor,
        "report_href": report_href,
        "counts": counts,
        "broker_audits": [
            {
                "broker_name": a["broker_name"],
                "action": a["action"],
                "badge": a["badge"],
                "streak": a["streak"],
                "reasons": a["reasons"],
                "d60_purity": a["db_metrics"]["d60"]["purity"],
                "d60_active_days": a["db_metrics"]["d60"]["active_days"],
                "d180_purity": a["db_metrics"]["d180"]["purity"],
                "fubon_30d_purity": (a.get("fubon_30d") or {}).get("mkt_avg_purity_30d"),
                "fubon_30d_stocks": (a.get("fubon_30d") or {}).get("mkt_active_stocks_30d"),
                "fubon_30d_high_purity_cnt": (a.get("fubon_30d") or {}).get("high_purity_cnt_30d"),
                "fubon_30d_sig_stocks": (a.get("fubon_30d") or {}).get("sig_stocks_30d"),
                "fubon_30d_high_purity_share": (a.get("fubon_30d") or {}).get("high_purity_share_30d"),
            }
            for a in broker_audits
        ],
        "scoreboard_summary": scoreboard["summary"],
        "top_candidates": candidates,
    }
    latest_json_path = out_dir / "latest_calibration.json"
    latest_json_path.write_text(json.dumps(latest_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n[DONE] 已產出月度校準報表：{html_path} ({len(html_content):,} chars)")
    print(f"=== 正式名單判定：{counts} ===")
    for a in broker_audits:
        d60 = a["db_metrics"]["d60"]
        d180 = a["db_metrics"]["d180"]
        fb = a.get("fubon_30d") or {}
        print(
            f"  {a['badge']} {a['broker_name']:10s} | 連黃={a['streak']} | "
            f"60D純={_fmt_pct(d60['purity'], False)}({d60['active_days']}日) | "
            f"180D純={_fmt_pct(d180['purity'], False)} | "
            f"FB高純={fb.get('high_purity_cnt_30d', '-')}/{fb.get('sig_stocks_30d', '-')}({ _fmt_pct(fb.get('high_purity_share_30d'), False)}) | "
            f"{'; '.join(a['reasons'])}"
        )
    print(f"\n=== 資料庫挖掘 Top {len(candidates)} 候補分點 ===")
    for c in candidates:
        print(
            f"  🌱 {c['broker_name']:10s} ({c['bhid']}/{c['b_code']}) | 分數={c['score']:5.1f} | "
            f"{c['stocks_count']}檔 {c['proof_stocks']} | 180D純={_fmt_pct(c['purity_180d'], False)} | "
            f"買T10={_fmt_pct(c['buy_win10'], False)}({_fmt_pct(c['buy_avg10'])}) | "
            f"賣避跌={_fmt_pct(c['sell_avoid_win10'], False)}({_fmt_pct(c['sell_avoid_avg10'])})"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
