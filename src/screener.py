import csv
import io
import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple
import requests
import yfinance as yf
import pandas as pd

from src.db import ChipDatabase
from src.etf_pool import (
    compute_etf_constituent_diffs,
    is_high_div_only_stock,
    refresh_rebalance_etf_snapshots,
)
from src.chip_events import (
    evaluate_stock_chip_events,
    fetch_spo_events_map,
    load_etf_announcement_events,
    refresh_etf_announcement_events,
)
from src.collector import (
    classify_margin_5d_signal,
    fetch_day_trading_ratio,
    fetch_historical_range_brokers,
    fetch_institutional_investors,
    fetch_margin_trading,
    fetch_quarterly_financials,
    _fetch_dispersion_norway,
)
from src.etf_rebalance_guard import evaluate_etf_rebalance_distortion
from src.geo_broker import get_company_city, is_geo_broker
from src.cb_tracker import evaluate_cb_context, fetch_active_cb_map, fetch_active_cb_map_with_status
from src.tdcc_protection import (
    evaluate_tdcc_52w_lifecycle,
    evaluate_tdcc_protection,
    extract_tdcc_tier_metrics,
    extract_tdcc_under_200,
    resolve_price_adaptive_tiers,
)
from src.range_swing import classify_steady_low_price_dna, compute_60d_range_profile

logger = logging.getLogger(__name__)

_UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}


def _fetch_latest_tdcc_opendata(target_ids: set) -> List[Dict[str, Any]]:
    """一次下載集保中心開放資料 CSV (id=1-5)，解析目標股票池最新一週分散比例"""
    url = "https://smart.tdcc.com.tw/opendata/getOD.ashx?id=1-5"
    try:
        r = requests.get(url, headers=_UA, timeout=20)
        if r.status_code != 200 or not r.text:
            return []
        text = r.content.decode("utf-8-sig", errors="ignore")
        reader = csv.reader(io.StringIO(text))
        agg: Dict[str, Dict[str, Any]] = {}
        for row in reader:
            if len(row) < 6:
                continue
            sid = row[1].strip()
            if sid not in target_ids:
                continue
            raw_date = row[0].strip()
            if not raw_date.isdigit() or len(raw_date) != 8:
                continue
            week_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}"
            try:
                level = int(row[2].strip())
                cnt = int(float(row[3].strip().replace(",", "")))
                pct = float(row[5].strip().replace(",", ""))
            except ValueError:
                continue

            rec = agg.setdefault(sid, {
                "stock_id": sid,
                "week_date": week_date,
                "over_200_ratio": 0.0,
                "over_400_ratio": 0.0,
                "over_1000_ratio": 0.0,
                "under_10_ratio": 0.0,
                "over_200_count": 0,
                "under_10_count": 0,
                "_pcts": [0.0] * 15,
                "_cnts": [0] * 15,
            })
            if 1 <= level <= 15:
                rec["_pcts"][level - 1] = round(pct, 2)
                rec["_cnts"][level - 1] = cnt
            if level in (1, 2, 3):
                rec["under_10_ratio"] = round(rec["under_10_ratio"] + pct, 2)
                rec["under_10_count"] += cnt
            if level >= 11 and level <= 15:
                rec["over_200_ratio"] = round(rec["over_200_ratio"] + pct, 2)
                rec["over_200_count"] += cnt
            if level >= 12 and level <= 15:
                rec["over_400_ratio"] = round(rec["over_400_ratio"] + pct, 2)
            if level == 15:
                rec["over_1000_ratio"] = round(rec["over_1000_ratio"] + pct, 2)
        out = []
        for rec in agg.values():
            pcts = rec.pop("_pcts")
            cnts = rec.pop("_cnts")
            rec["total_holders"] = sum(cnts)
            rec["over_400_count"] = sum(cnts[11:15])
            rec["tiers_json"] = json.dumps({"pct": pcts, "cnt": cnts})
            out.append(rec)
        return out
    except Exception as e:
        logger.warning(f"TDCC OpenData 批次抓取失敗: {e}")
        return []


def _fetch_norway_tdcc_history(stock_id: str) -> List[Dict[str, Any]]:
    """從神秘金字塔 (_fetch_dispersion_norway) 免費取得近 26 週 15 級距 ＋ 52 週全景 (>400張%/總人數/收盤價) 歷程"""
    try:
        res = _fetch_dispersion_norway(stock_id)
        if not res:
            return []
        tc = res.get("trend_chart") or {}
        dates = tc.get("dates") or []
        o200 = tc.get("over_200_pct") or []
        u10 = tc.get("under_10_pct") or []
        o200_cnt = tc.get("over_200_cnt") or []
        u10_cnt = tc.get("under_10_cnt") or []
        tiers_pct_list = tc.get("tiers_pct") or []
        tot_h_list = tc.get("total_holders") or []
        o400_cnt_list = tc.get("over_400_cnt") or []
        prices_list = tc.get("prices") or []
        est_list = tc.get("count_is_estimated") or []

        by_date: Dict[str, Dict[str, Any]] = {}
        for i, d in enumerate(dates):
            if not d:
                continue
            ds = str(d)
            tp = tiers_pct_list[i] if i < len(tiers_pct_list) else []
            th = int(tot_h_list[i]) if i < len(tot_h_list) and tot_h_list[i] else 0
            o4c = int(o400_cnt_list[i]) if i < len(o400_cnt_list) and o400_cnt_list[i] else 0
            cp = float(prices_list[i]) if i < len(prices_list) and prices_list[i] else 0.0
            is_est = bool(est_list[i]) if i < len(est_list) else True
            tj = json.dumps({"pct": tp, "total_holders": th, "over_400_cnt": o4c, "est": is_est}) if tp else ""
            by_date[ds] = {
                "stock_id": stock_id,
                "week_date": ds,
                "over_200_ratio": float(o200[i]) if i < len(o200) and o200[i] is not None else 0.0,
                "over_400_ratio": round(sum(tp[11:15]), 2) if len(tp) >= 15 else 0.0,
                "over_1000_ratio": round(tp[14], 2) if len(tp) >= 15 else 0.0,
                "under_10_ratio": float(u10[i]) if i < len(u10) and u10[i] is not None else 0.0,
                "over_200_count": int(o200_cnt[i]) if i < len(o200_cnt) and o200_cnt[i] is not None else 0,
                "under_10_count": int(u10_cnt[i]) if i < len(u10_cnt) and u10_cnt[i] is not None else 0,
                "total_holders": th,
                "over_400_count": o4c,
                "close_price": cp,
                "tiers_json": tj,
            }

        # 合併 52 週全景真實欄位 (>400張%/總人數/收盤價)，不汙染 26W 欄位 (27~52 週維持 over_200_ratio=0)
        tc52 = res.get("trend_chart_52w") or {}
        d52 = tc52.get("dates") or []
        o4_52 = tc52.get("over_400_pct") or []
        o1k_52 = tc52.get("over_1000_pct") or []
        th_52 = tc52.get("total_holders") or []
        o4c_52 = tc52.get("over_400_cnt") or []
        p_52 = tc52.get("prices") or []
        for i, d in enumerate(d52):
            if not d:
                continue
            ds = str(d)
            o4_val = float(o4_52[i]) if i < len(o4_52) and o4_52[i] is not None else 0.0
            o1k_val = float(o1k_52[i]) if i < len(o1k_52) and o1k_52[i] is not None else 0.0
            th_val = int(th_52[i]) if i < len(th_52) and th_52[i] else 0
            o4c_val = int(o4c_52[i]) if i < len(o4c_52) and o4c_52[i] else 0
            p_val = float(p_52[i]) if i < len(p_52) and p_52[i] else 0.0
            if ds in by_date:
                rec = by_date[ds]
                if rec.get("over_400_ratio", 0.0) <= 0 and o4_val > 0:
                    rec["over_400_ratio"] = round(o4_val, 2)
                if rec.get("over_1000_ratio", 0.0) <= 0 and o1k_val > 0:
                    rec["over_1000_ratio"] = round(o1k_val, 2)
                if rec.get("total_holders", 0) <= 0 and th_val > 0:
                    rec["total_holders"] = th_val
                if rec.get("over_400_count", 0) <= 0 and o4c_val > 0:
                    rec["over_400_count"] = o4c_val
                if rec.get("close_price", 0.0) <= 0 and p_val > 0:
                    rec["close_price"] = round(p_val, 2)
            else:
                by_date[ds] = {
                    "stock_id": stock_id,
                    "week_date": ds,
                    "over_200_ratio": 0.0,
                    "over_400_ratio": round(o4_val, 2),
                    "over_1000_ratio": round(o1k_val, 2),
                    "under_10_ratio": 0.0,
                    "over_200_count": 0,
                    "under_10_count": 0,
                    "total_holders": th_val,
                    "over_400_count": o4c_val,
                    "close_price": round(p_val, 2),
                    "tiers_json": "",
                }

        return [by_date[k] for k in sorted(by_date.keys())]
    except Exception as e:
        logger.debug(f"Norway 集保歷史 ({stock_id}) 抓取異常: {e}")
        return []


def _needs_tdcc_backfill(
    hist: List[Dict[str, Any]],
    min_weeks: int,
    ref_weeks: List[str],
    expected_latest_week: str = "",
) -> bool:
    """判定個股是否需要補齊集保週歷史：不足週數、缺少同儕已有之中間週、最新週落後應發布週、或最新兩筆間隔 > 10 天"""
    if len(hist) < min_weeks:
        return True
    have_dates = {str(h.get("week_date", "")) for h in hist if h.get("week_date")}
    first_d = str(hist[0].get("week_date", ""))
    last_d = str(hist[-1].get("week_date", ""))
    if expected_latest_week and last_d < expected_latest_week:
        return True
    for rw in ref_weeks:
        if first_d < rw < last_d and rw not in have_dates:
            return True
    if len(hist) >= 2:
        try:
            d_last = datetime.strptime(last_d, "%Y-%m-%d").date()
            d_prev = datetime.strptime(str(hist[-2].get("week_date", "")), "%Y-%m-%d").date()
            if (d_last - d_prev).days > 10:
                return True
        except Exception:
            pass
    return False


def sync_tdcc_history(db: ChipDatabase, stock_ids: List[str], min_weeks: int = 10) -> str:
    """同步最新一週全市場集保資料，並為歷史不足或缺週斷層之標的補齊近 26 週紀錄"""
    target_set = set(stock_ids)
    latest_rows = _fetch_latest_tdcc_opendata(target_set)
    latest_week = ""
    if latest_rows:
        db.save_tdcc_weekly_batch(latest_rows)
        latest_week = max(r["week_date"] for r in latest_rows)
        logger.info(f"📥 [TDCC OpenData] 已批次更新 {len(latest_rows)} 檔最新週集保資料 ({latest_week})")

    ref_weeks = db.get_recent_tdcc_weeks(limit=6) if hasattr(db, "get_recent_tdcc_weeks") else []
    expected_week = latest_week or (
        db.get_expected_tdcc_release_date() if hasattr(db, "get_expected_tdcc_release_date") else ""
    )
    if min_weeks > 30:
        need_backfill = []
        for sid in stock_ids:
            h52 = db.get_tdcc_weekly_history(sid, limit=max(56, min_weeks + 8), include_52w_only=True)
            has_holders = sum(1 for r in h52[-12:] if int(r.get("total_holders") or 0) > 0)
            if (
                has_holders < min(6, len(h52))
                or _needs_tdcc_backfill(
                    h52,
                    min_weeks,
                    ref_weeks,
                    expected_latest_week=expected_week,
                )
            ):
                need_backfill.append(sid)
    else:
        need_backfill = [
            sid
            for sid in stock_ids
            if _needs_tdcc_backfill(
                db.get_tdcc_weekly_history(sid, limit=30),
                min_weeks,
                ref_weeks,
                expected_latest_week=expected_week,
            )
        ]
    if need_backfill:
        logger.info(f"🔄 [TDCC Backfill] 正在為 {len(need_backfill)} 檔成分股補齊近半年集保週歷史...")
        batch_all: List[Dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = {pool.submit(_fetch_norway_tdcc_history, sid): sid for sid in need_backfill}
            for fut in as_completed(futs):
                rows = fut.result()
                if rows:
                    batch_all.extend(rows)
        if batch_all:
            db.save_tdcc_weekly_batch(batch_all)
            logger.info(f"💾 [TDCC Backfill] 已寫入 {len(batch_all)} 筆歷週集保紀錄至 chips.db")
            if not latest_week:
                cand_dates = [r["week_date"] for r in batch_all if r.get("week_date")]
                if cand_dates:
                    latest_week = max(cand_dates)

    if not latest_week and stock_ids:
        hist = db.get_tdcc_weekly_history(stock_ids[0], limit=1)
        if hist:
            latest_week = hist[-1]["week_date"]
    return latest_week


def fetch_batch_ohlcv(stock_ids: List[str]) -> Dict[str, pd.DataFrame]:
    """透過 yfinance 批次下載全選股池近 1 年日線 OHLCV (自動處理 .TW 與 .TWO)"""
    tickers_tw = [f"{sid}.TW" for sid in stock_ids]
    logger.info(f"📈 [Price Batch] 正在批次下載 {len(stock_ids)} 檔成分股近 1 年日線價量...")
    ohlcv_map: Dict[str, pd.DataFrame] = {}

    try:
        df_all = yf.download(tickers_tw, period="1y", group_by="ticker", threads=True, progress=False)
        missing_two: List[str] = []
        for sid in stock_ids:
            tk = f"{sid}.TW"
            sub = None
            if isinstance(df_all.columns, pd.MultiIndex) and tk in df_all.columns.get_level_values(0):
                sub = df_all[tk].dropna(subset=["Close"])
            elif not isinstance(df_all.columns, pd.MultiIndex) and len(stock_ids) == 1:
                sub = df_all.dropna(subset=["Close"])
            if sub is not None and len(sub) >= 30:
                sub = sub.copy()
                sub.index = pd.to_datetime(sub.index).tz_localize(None)
                ohlcv_map[sid] = sub
            else:
                missing_two.append(sid)

        if missing_two:
            tickers_two = [f"{sid}.TWO" for sid in missing_two]
            df_two = yf.download(tickers_two, period="1y", group_by="ticker", threads=True, progress=False)
            for sid in missing_two:
                tk = f"{sid}.TWO"
                sub = None
                if isinstance(df_two.columns, pd.MultiIndex) and tk in df_two.columns.get_level_values(0):
                    sub = df_two[tk].dropna(subset=["Close"])
                elif not isinstance(df_two.columns, pd.MultiIndex) and len(missing_two) == 1:
                    sub = df_two.dropna(subset=["Close"])
                if sub is not None and len(sub) >= 30:
                    sub = sub.copy()
                    sub.index = pd.to_datetime(sub.index).tz_localize(None)
                    ohlcv_map[sid] = sub
    except Exception as e:
        logger.error(f"yfinance 批次下載失敗: {e}")

    logger.info(f"📈 [Price Batch] 成功載入 {len(ohlcv_map)}/{len(stock_ids)} 檔完整日線價量")
    return ohlcv_map


def _calc_consecutive_rising(vals: List[float]) -> int:
    cnt = 0
    for i in range(len(vals) - 1, 0, -1):
        if vals[i] > vals[i - 1]:
            cnt += 1
        else:
            break
    return cnt


def _calc_consecutive_falling(vals: List[float]) -> int:
    cnt = 0
    for i in range(len(vals) - 1, 0, -1):
        if vals[i] < vals[i - 1]:
            cnt += 1
        else:
            break
    return cnt


def _passes_dual_track_strict(
    o200_2w: float, o200_4w: float,
    u10_2w: float, u10_4w: float,
    bias20: float, bias60: float, vol_ratio: float,
    ma20_up: bool = True,
    rise_streak: int = 0,
    fall_streak: int = 0,
) -> bool:
    """
    右側強勢籌碼雙軌嚴選核心條件 (Single Source of Truth，篩選與回測共用)：
    - Track 1 (長線慢牛鎖碼): 大戶2W>0 & 4W>=0.8% ＋ 散戶2W<0 & 4W<=-0.4% ＋ 20MA(0~+10%翻揚) ＋ 60MA<=12% ＋ 量比>=1.1x
    - Track 2 (⚡V型2W急加速轉強 — 神基/神達原型): 大戶2W>=+0.60% & 4W>0 & 連升>=2週 ＋ 散戶2W<=-0.50% & 4W<0 & 連降>=2週
      ＋ 20MA(0~+10%翻揚) ＋ 60MA<=5% ＋ 量比>=1.2x
    （純左側低位階標的自動歸入觀察名單，不納入嚴選進場）
    """
    track1 = (
        o200_2w > 0
        and o200_4w >= 0.8
        and u10_2w < 0
        and u10_4w <= -0.4
        and 0.0 <= bias20 <= 10.0
        and bias60 <= 12.0
        and vol_ratio >= 1.1
        and ma20_up
    )
    track2 = (
        o200_2w >= 0.60
        and u10_2w <= -0.50
        and o200_4w > 0.0
        and u10_4w < 0.0
        and rise_streak >= 2
        and fall_streak >= 2
        and 0.0 <= bias20 <= 10.0
        and bias60 <= 5.0
        and vol_ratio >= 1.2
        and ma20_up
    )
    return bool(track1 or track2)


def _passes_tdcc_b1_guard(tdcc_tone: str, is_high_div_only: bool) -> bool:
    """B1 籌碼護欄：新增 5 檔高息 ETF 獨有股須具備 26W 鐵板保護/轉折吸籌；核心 12 ETF 排除散戶浮額重。"""
    if is_high_div_only:
        return tdcc_tone in ("solid", "turning")
    return tdcc_tone != "retail"


def evaluate_market_regime(df_0050: Optional[pd.DataFrame]) -> Dict[str, Any]:
    """判定台股大盤（以 0050 為基準）是否站上 20MA 多頭濾網；缺資料採失敗保守 (is_bull=False)。"""
    if df_0050 is None or len(df_0050) < 20:
        logger.warning("⚠️ 無法取得 0050 20MA 資料，大盤濾網採保守防禦 (is_bull=False)")
        return {"is_bull": False, "available": False, "close": 0.0, "ma20": 0.0, "bias20": 0.0, "date": ""}
    closes = df_0050["Close"].astype(float)
    close_now = float(closes.iloc[-1])
    ma20_now = float(closes.rolling(20).mean().iloc[-1])
    bias20 = round((close_now - ma20_now) / ma20_now * 100.0, 2) if ma20_now > 0 else 0.0
    dt_str = df_0050.index[-1].strftime("%Y-%m-%d") if hasattr(df_0050.index[-1], "strftime") else str(df_0050.index[-1])[:10]
    return {
        "is_bull": bool(close_now >= ma20_now),
        "available": True,
        "close": round(close_now, 2),
        "ma20": round(ma20_now, 2),
        "bias20": bias20,
        "date": dt_str,
    }


def fetch_batch_monthly_revenue() -> Dict[str, Dict[str, Any]]:
    """批次取得上市 (TWSE) 與上櫃 (TPEx) 最新月營收 MoM/YoY 與中文產業別。"""
    rev_map: Dict[str, Dict[str, Any]] = {}
    urls = [
        "https://openapi.twse.com.tw/v1/opendata/t187ap05_L",
        "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O",
    ]
    for url in urls:
        try:
            r = requests.get(url, headers=_UA, timeout=15)
            if r.status_code != 200:
                continue
            for row in r.json():
                sid = str(row.get("公司代號", "")).strip()
                if not sid:
                    continue
                def _pf(v):
                    try:
                        return round(float(v), 2)
                    except (TypeError, ValueError):
                        return None
                rev_map[sid] = {
                    "rev_ym": str(row.get("資料年月", "")).strip(),
                    "industry": str(row.get("產業別", "")).strip(),
                    "mom_pct": _pf(row.get("營業收入-上月比較增減(%)")),
                    "yoy_pct": _pf(row.get("營業收入-去年同月增減(%)")),
                }
        except Exception as e:
            logger.debug(f"批次月營收抓取失敗 ({url}): {e}")
    return rev_map


def screen_potential_stocks(
    db: ChipDatabase,
    universe: Dict[str, Dict[str, Any]],
    ohlcv_map: Dict[str, pd.DataFrame],
    ref_trade_date: Optional[str] = None,
    rev_map: Optional[Dict[str, Dict[str, Any]]] = None,
    cap_map: Optional[Dict[str, float]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    核心篩選：
    1. >200張大戶持股比例持續上升（近2週 & 近4週為正，或連升 >= 2 週）
    2. <10張散戶持股比例持續下降（近2週 & 近4週為負）
    3. 股價位於低位階或初升段（60MA 乖離 <= 15%，距半年高點未過度追高）
    4. 結合量能異常放大與扣除當沖後真實留倉量
    回傳 (嚴選名單, 觀察名單)
    """
    strict_candidates: List[Dict[str, Any]] = []
    watch_candidates: List[Dict[str, Any]] = []

    for sid, meta in universe.items():
        hist = db.get_tdcc_weekly_history(sid, limit=28)
        df = ohlcv_map.get(sid)
        if len(hist) < 5 or df is None or len(df) < 60:
            continue

        ref_price = float(df["Close"].astype(float).dropna().tail(130).median())
        tier_cfg = resolve_price_adaptive_tiers(ref_price)
        big_k = int(tier_cfg["big_threshold"])
        small_k = int(tier_cfg["small_threshold"])
        tier_pairs = [extract_tdcc_tier_metrics(h, big_k, small_k) for h in hist]
        o200 = [t[0] for t in tier_pairs]
        u10 = [t[2] for t in tier_pairs]

        o200_now = o200[-1]
        o200_1w = round(o200[-1] - o200[-2], 2)
        o200_2w = round(o200[-1] - o200[-3], 2)
        o200_4w = round(o200[-1] - o200[-5], 2)

        u10_now = u10[-1]
        u10_1w = round(u10[-1] - u10[-2], 2)
        u10_2w = round(u10[-1] - u10[-3], 2)
        u10_4w = round(u10[-1] - u10[-5], 2)

        rise_streak = _calc_consecutive_rising(o200)
        fall_streak = _calc_consecutive_falling(u10)

        # 籌碼雙向共振條件：大戶持續升、散戶持續降
        chip_rising = (o200_2w > 0 and o200_4w > 0 and (o200_1w >= 0 or rise_streak >= 2))
        retail_falling = (u10_2w < 0 and u10_4w < 0 and (u10_1w <= 0 or fall_streak >= 2))
        if not (chip_rising and retail_falling):
            continue

        # 價量與位階計算
        closes = df["Close"].astype(float)
        vols_lots = (df["Volume"].astype(float) / 1000.0)
        price = float(closes.iloc[-1])
        ma5 = float(closes.rolling(5).mean().iloc[-1])
        ma20 = float(closes.rolling(20).mean().iloc[-1])
        ma60 = float(closes.rolling(60).mean().iloc[-1])
        ma20_prev = float(closes.rolling(20).mean().iloc[-5]) if len(closes) >= 25 else ma20
        high_120 = float(closes.tail(120).max())
        low_120 = float(closes.tail(120).min())

        vol_5d_avg = float(vols_lots.tail(5).mean())
        vol_20d_avg = float(vols_lots.tail(20).mean())
        if vol_20d_avg < 300:  # 濾除極低流動性股
            continue

        vol_ratio = round(vol_5d_avg / vol_20d_avg, 2) if vol_20d_avg > 0 else 1.0
        bias20 = round((price - ma20) / ma20 * 100.0, 2) if ma20 > 0 else 0.0
        bias60 = round((price - ma60) / ma60 * 100.0, 2) if ma60 > 0 else 0.0
        from_high_pct = round((price - high_120) / high_120 * 100.0, 2) if high_120 > 0 else 0.0

        # 排除已過度飆漲的高檔股（60MA 乖離 > 15% 或 20MA 乖離 > 12%）
        if bias60 > 15.0 or bias20 > 12.0:
            continue
        # 排除無止境破底股（低於 20MA 超過 7% 且均線向下）
        if bias20 < -7.0:
            continue

        # 判定股價位階標籤
        if price >= ma20 and ma20 >= ma20_prev and bias60 > 0:
            stage_label = "🚀 初升段剛轉強"
            stage_code = "early_up"
        elif bias60 <= 3.0 and price >= ma20 * 0.96:
            stage_label = "🌱 低位階築底吃貨"
            stage_code = "low_base"
        else:
            stage_label = "📊 整理轉折蓄勢"
            stage_code = "consolidate"

        # 查詢當沖佔比並計算「扣除當沖後真實留倉換手量」(嚴格對齊同一交易日之全天成交量，避免盤中誤除)
        latest_vol_lots = float(vols_lots.iloc[-1])
        dt_info = fetch_day_trading_ratio(sid, trade_date=ref_trade_date)
        dt_lots = dt_info.get("day_trade_lots", 0) if dt_info else 0
        dt_date_str = dt_info.get("iso_date", "") if dt_info else ""
        dt_day_vol = 0.0
        dt_aligned = False
        if dt_date_str:
            pos_dt = df.index.searchsorted(pd.to_datetime(dt_date_str), side="right") - 1
            if 0 <= pos_dt < len(vols_lots) and df.index[pos_dt].strftime("%Y-%m-%d") == dt_date_str:
                dt_day_vol = float(vols_lots.iloc[pos_dt])
                dt_aligned = True
        dt_ratio = round(dt_lots / dt_day_vol * 100.0, 1) if (dt_info and dt_aligned and dt_day_vol > 0) else None
        net_non_dt_lots = max(0, round(dt_day_vol - dt_lots)) if (dt_info and dt_aligned and dt_day_vol > 0) else round(latest_vol_lots)
        # 真實留倉量相較 20 日均量比（扣當沖）
        real_vol_ratio = round((net_non_dt_lots / vol_20d_avg), 2) if vol_20d_avg > 0 else vol_ratio

        # 綜合籌碼潛力評分 (滿分 100)
        chip_net_4w = round(o200_4w - u10_4w, 2)
        score = 40.0
        score += min(20.0, max(0.0, o200_4w * 3.0))
        score += min(15.0, max(0.0, abs(u10_4w) * 3.0))
        score += min(10.0, rise_streak * 2.5)
        if stage_code in ("early_up", "low_base"):
            score += 8.0
        if vol_ratio >= 1.25:
            score += 7.0
        if dt_ratio is not None and dt_ratio >= 45.0:
            score -= 10.0  # 當沖過熱扣分

        # 基本面月營收動能 & 多 ETF 共振加成
        rev_info = (rev_map or {}).get(sid, {})
        rev_ym = rev_info.get("rev_ym", "")
        rev_mom = rev_info.get("mom_pct")
        rev_yoy = rev_info.get("yoy_pct")
        industry = rev_info.get("industry", "")
        etf_count = len(meta.get("etfs", []))
        rev_flag = ""
        rev_weak = False
        if rev_yoy is not None and rev_mom is not None:
            if rev_yoy <= -10.0 and rev_mom < 0:
                rev_flag = "⚠️營收雙減"
                rev_weak = True
                score -= 10.0
            elif rev_yoy > 0 and rev_mom > 0:
                rev_flag = "📈營收雙增"
                score += 6.0
            elif rev_yoy >= 20.0:
                rev_flag = "🚀營收年高增"
                score += 4.0
        if etf_count >= 3:
            score += 5.0

        # v3 26-week price-adaptive TDCC chip protection & paid-in capital weighting
        tdcc_diag = evaluate_tdcc_protection(hist, ref_price=ref_price)
        tdcc_tone = tdcc_diag["tdcc_tone"]
        cap_yi = float((cap_map or {}).get(sid) or 0.0)
        if tdcc_tone == "solid":
            score += 12.0
        elif tdcc_tone == "turning":
            score += 5.0
        elif tdcc_tone == "retail":
            score -= 15.0
        if 0 < cap_yi <= 15.0:
            score += 4.0
        elif 15.0 < cap_yi <= 35.0:
            score += 2.0
        elif cap_yi > 100.0:
            score -= 4.0

        hist_with_price = []
        for h in hist[-12:]:
            w_dt = pd.to_datetime(h["week_date"])
            pos_p = df.index.searchsorted(w_dt, side="right") - 1
            w_price = round(float(closes.iloc[pos_p]), 2) if 0 <= pos_p < len(closes) else None
            hist_with_price.append({**h, "price": w_price})

        high_div_only = is_high_div_only_stock(meta.get("etfs", []))
        df_h = [float(x) for x in df["High"].astype(float).tail(60).tolist()] if "High" in df.columns else [float(x) for x in closes.tail(60).tolist()]
        df_l = [float(x) for x in df["Low"].astype(float).tail(60).tolist()] if "Low" in df.columns else [float(x) for x in closes.tail(60).tolist()]
        df_c = [float(x) for x in closes.tail(60).tolist()]
        range_prof = compute_60d_range_profile(
            df_h, df_l, df_c, ma20=ma20, ma60=ma60, chip_weak=(tdcc_tone == "retail"), cb_arb=False
        )
        avg_amp_60d = range_prof.get("avg_amp_60d") if range_prof.get("available") else None
        steady_dna = classify_steady_low_price_dna(
            price=price,
            avg_amp_60d=avg_amp_60d,
            dt_ratio=dt_ratio,
            tdcc_tone=tdcc_tone,
            cap_yi=cap_yi,
        )
        item = {
            "stock_id": sid,
            "stock_name": meta["stock_name"],
            "etfs": meta["etfs"],
            "etf_count": etf_count,
            "high_div_only": high_div_only,
            "cap_yi": cap_yi,
            "avg_amp_60d": avg_amp_60d,
            "range_profile": range_prof,
            "is_steady_low_price": steady_dna["is_steady_low_price"],
            "steady_bonus": steady_dna["steady_bonus"],
            "style_track": steady_dna["style_track"],
            "style_badge": steady_dna["style_badge"],
            "rev_weak": bool(rev_weak),
            "major_threshold": big_k,
            "retail_threshold": small_k,
            "price_band_label": tier_cfg["band_label"],
            "ref_price": tier_cfg["ref_price"],
            "tdcc_label": tdcc_diag["tdcc_label"],
            "tdcc_tone": tdcc_tone,
            "o200_pos": tdcc_diag["o200_pos"],
            "u10_cnt_pos": tdcc_diag["u10_cnt_pos"],
            "u10_cnt_4w_pct": tdcc_diag["u10_cnt_4w_pct"],
            "u10_cnt_12w_pct": tdcc_diag["u10_cnt_12w_pct"],
            "industry": industry,
            "rev_ym": rev_ym,
            "rev_mom": rev_mom,
            "rev_yoy": rev_yoy,
            "rev_flag": rev_flag,
            "stage2_tags": (
                ["🔥量比價先行"]
                if (
                    vol_ratio >= 1.5
                    and 0.0 <= bias20 <= 8.0
                    and (from_high_pct is None or from_high_pct <= -3.0 or bias60 <= 12.0)
                )
                else []
            ),
            "stage2_detail": "",
            "price": round(price, 2),
            "ma20": round(ma20, 2),
            "ma60": round(ma60, 2),
            "bias20": bias20,
            "bias60": bias60,
            "from_high_pct": from_high_pct,
            "stage_label": stage_label,
            "stage_code": stage_code,
            "o200_now": o200_now,
            "o200_1w": o200_1w,
            "o200_2w": o200_2w,
            "o200_4w": o200_4w,
            "u200_now": u10_now,
            "u200_1w": u10_1w,
            "u200_2w": u10_2w,
            "u200_4w": u10_4w,
            "u10_now": u10_now,
            "u10_1w": u10_1w,
            "u10_2w": u10_2w,
            "u10_4w": u10_4w,
            "chip_net_4w": chip_net_4w,
            "rise_streak": rise_streak,
            "fall_streak": fall_streak,
            "vol_5d_avg": round(vol_5d_avg),
            "vol_20d_avg": round(vol_20d_avg),
            "vol_ratio": vol_ratio,
            "dt_ratio": dt_ratio,
            "net_non_dt_lots": net_non_dt_lots,
            "real_vol_ratio": real_vol_ratio,
            "score": round(min(100.0, max(0.0, score)), 1),
            "history": hist_with_price,  # 近 12 週含股價供繪製趨勢圖
        }

        is_track1 = _passes_dual_track_strict(
            o200_2w, o200_4w, u10_2w, u10_4w, bias20, bias60, vol_ratio, ma20_up=(ma20 > ma20_prev)
        )
        is_strict = _passes_dual_track_strict(
            o200_2w, o200_4w, u10_2w, u10_4w, bias20, bias60, vol_ratio,
            ma20_up=(ma20 > ma20_prev), rise_streak=rise_streak, fall_streak=fall_streak,
        )
        if is_strict and not is_track1:
            item["stage2_tags"].append("⚡V型2W急加速")

        if (
            is_strict
            and (dt_ratio is None or dt_ratio < 50.0)
            and not rev_weak
            and _passes_tdcc_b1_guard(tdcc_tone, high_div_only)
        ):
            strict_candidates.append(item)
        else:
            watch_candidates.append(item)

    strict_candidates.sort(key=lambda x: x["score"], reverse=True)
    watch_candidates.sort(key=lambda x: x["score"], reverse=True)
    return strict_candidates, watch_candidates


def screen_floor_rebound_alerts(
    db: ChipDatabase,
    universe: Dict[str, Dict[str, Any]],
    ohlcv_map: Dict[str, pd.DataFrame],
    ref_trade_date: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    獨立「地板股 ＋ 買底神手共振」抄底警報（不更動主策略與回測條件）：
    - 股價極端超跌（60MA 負乖離 <= -10% 或 距半年低點 <= +8%）
    - 集保大戶低檔連續承接（2W > 0 且 (4W >= 0.5% 或連升>=2週) 且散戶下降）
    - 若 chips.db 內已有認證 BOTTOM_BUYER / WAVE_WHALE 買底神手，同步標註共振加分
    """
    alerts: List[Dict[str, Any]] = []
    cb_map = fetch_active_cb_map()
    for sid, meta in universe.items():
        hist = db.get_tdcc_weekly_history(sid, limit=12)
        df = ohlcv_map.get(sid)
        if len(hist) < 5 or df is None or len(df) < 60:
            continue

        closes = df["Close"].astype(float)
        vols_lots = df["Volume"].astype(float) / 1000.0
        vol_20d_avg = float(vols_lots.tail(20).mean())
        if vol_20d_avg < 300:
            continue

        price = float(closes.iloc[-1])
        ma60 = float(closes.rolling(60).mean().iloc[-1])
        low_120 = float(closes.tail(120).min())
        bias60 = round((price - ma60) / ma60 * 100.0, 2) if ma60 > 0 else 0.0
        from_low_pct = round((price - low_120) / low_120 * 100.0, 2) if low_120 > 0 else 99.0
        if not (bias60 <= -10.0 or from_low_pct <= 8.0):
            continue

        ref_price = float(closes.dropna().tail(130).median())
        tier_cfg = resolve_price_adaptive_tiers(ref_price)
        big_k = int(tier_cfg["big_threshold"])
        small_k = int(tier_cfg["small_threshold"])
        tier_pairs = [extract_tdcc_tier_metrics(h, big_k, small_k) for h in hist]
        o200 = [t[0] for t in tier_pairs]
        u10 = [t[2] for t in tier_pairs]
        o200_2w = round(o200[-1] - o200[-3], 2)
        o200_4w = round(o200[-1] - o200[-5], 2)
        u10_2w = round(u10[-1] - u10[-3], 2)
        u10_4w = round(u10[-1] - u10[-5], 2)
        rise_streak = _calc_consecutive_rising(o200)
        if not (o200_2w > 0 and (o200_4w >= 0.5 or rise_streak >= 2) and (u10_2w < 0 or u10_4w < 0)):
            continue

        # 檢查 chips.db 是否已有認證「買底神手 / 巨鱷」
        bottom_masters: List[str] = []
        try:
            cached_bt = db.get_smart_broker_backtest(sid)
            bt_recs = (
                cached_bt
                if isinstance(cached_bt, list)
                else (cached_bt.get("records", []) if isinstance(cached_bt, dict) else [])
            )
            for rec in bt_recs:
                if rec.get("role_type") == "BOTTOM_BUYER" or rec.get("is_wave_whale"):
                    bottom_masters.append(f"{rec['broker_name']}({rec.get('buy_win_rate', 0):.0f}%)")
        except Exception as exc:
            logger.warning(f"讀取 {sid} 買底神手回測快取失敗: {exc}")

        score = 50.0 + min(20.0, abs(min(bias60, 0.0))) + min(15.0, o200_4w * 4.0) + (15.0 if bottom_masters else 0.0)
        cb_ctx = evaluate_cb_context(sid, current_price=round(price, 2), cb_map=cb_map) if sid in cb_map else {}
        alerts.append({
            "stock_id": sid,
            "stock_name": meta.get("stock_name", sid),
            "etfs": meta.get("etfs", []),
            "price": round(price, 2),
            "bias60": bias60,
            "from_low_pct": from_low_pct,
            "o200_now": round(o200[-1], 2),
            "o200_4w": o200_4w,
            "major_threshold": big_k,
            "retail_threshold": small_k,
            "price_band_label": tier_cfg["band_label"],
            "u200_now": round(u10[-1], 2),
            "u200_4w": u10_4w,
            "u10_now": round(u10[-1], 2),
            "u10_4w": u10_4w,
            "rise_streak": rise_streak,
            "bottom_masters": bottom_masters[:3],
            "cb_summary": cb_ctx,
            "cb_tag": cb_ctx.get("short_tag", "") if cb_ctx else "",
            "score": round(min(100.0, score), 1),
        })

    alerts.sort(key=lambda x: x["score"], reverse=True)
    return alerts


def screen_52w_tdcc_lifecycle(
    db: ChipDatabase,
    universe: Dict[str, Dict[str, Any]],
    ohlcv_map: Dict[str, pd.DataFrame],
    cap_map: Optional[Dict[str, float]] = None,
    rev_map: Optional[Dict[str, Dict[str, Any]]] = None,
    top_n: int = 15,
) -> Dict[str, Any]:
    """
    獨立「🔭 52 週集保生命週期雙榜」掃描（ETF 成分股池 ＋ 台灣 50 前 20 大權值股）：
    - 嚴格採用真實 52 週 `>400張% × 總股東人數 × 週收盤價`（零估算斷層）
    - 不更動原 B1 小股本嚴選池與歷史回測統計
    """
    accumulation_list: List[Dict[str, Any]] = []
    divergence_list: List[Dict[str, Any]] = []
    v3_turn_list: List[Dict[str, Any]] = []
    stage_counts: Dict[str, int] = {
        "stealth_accumulation": 0,
        "locked_markup": 0,
        "top_divergence": 0,
        "bear_distribution": 0,
        "neutral": 0,
        "noisy_abstain": 0,
        "unknown": 0,
    }
    scanned_count = 0
    clean_trend_count = 0
    abstained_count = 0

    for sid, meta in universe.items():
        hist_52w = db.get_tdcc_weekly_history(sid, limit=56, include_52w_only=True)
        if not hist_52w:
            stage_counts["unknown"] += 1
            continue

        df = ohlcv_map.get(sid)
        prices_by_date: Dict[str, float] = {}
        latest_close = 0.0
        if df is not None and len(df) > 0 and "Close" in df.columns:
            closes = df["Close"].astype(float).dropna()
            if len(closes) > 0:
                latest_close = round(float(closes.iloc[-1]), 2)
                for h in hist_52w:
                    wd = str(h.get("week_date") or "").strip()
                    if not wd or float(h.get("close_price") or 0.0) > 0:
                        continue
                    pos_p = closes.index.searchsorted(pd.to_datetime(wd), side="right") - 1
                    if 0 <= pos_p < len(closes):
                        prices_by_date[wd] = round(float(closes.iloc[pos_p]), 2)

        lc = evaluate_tdcc_52w_lifecycle(hist_52w, prices_by_date=prices_by_date, current_price=latest_close or None)
        code = str(lc.get("lifecycle_code") or "unknown")
        stage_counts[code] = stage_counts.get(code, 0) + 1
        if not lc.get("available"):
            continue
        scanned_count += 1
        if lc.get("is_clean_trend"):
            clean_trend_count += 1
        else:
            abstained_count += 1

        in_12w_dual = code in ("stealth_accumulation", "top_divergence") and bool(lc.get("is_clean_trend"))
        in_v3_turn = bool(lc.get("is_v3_turn"))
        if not (in_12w_dual or in_v3_turn):
            continue

        rev_info = (rev_map or {}).get(sid, {})
        item = {
            "stock_id": sid,
            "stock_name": str(meta.get("stock_name") or sid),
            "is_mega_cap": bool(meta.get("is_mega_cap")),
            "etfs": meta.get("etfs") or [],
            "cap_yi": float((cap_map or {}).get(sid) or 0.0),
            "industry": str(rev_info.get("industry") or ""),
            "price": round(float(latest_close or lc.get("price_now") or 0.0), 2),
            "o400_now": lc["o400_now"],
            "o400_4w": lc["o400_4w"],
            "o400_12w": lc["o400_12w"],
            "o400_pos_52w": lc["o400_pos_52w"],
            "holders_now": lc["holders_now"],
            "holders_4w_pct": lc["holders_4w_pct"],
            "holders_12w_pct": lc["holders_12w_pct"],
            "price_4w_pct": lc["price_4w_pct"],
            "price_12w_pct": lc["price_12w_pct"],
            "price_pos_52w": lc["price_pos_52w"],
            "er_12w": lc["er_12w"],
            "mirror_corr_26w": lc["mirror_corr_26w"],
            "max_1w_share_12w": lc["max_1w_share_12w"],
            "er_4w": lc["er_4w"],
            "o400_prev4w": lc["o400_prev4w"],
            "max_1w_share_4w": lc["max_1w_share_4w"],
            "is_v3_turn": in_v3_turn,
            "v3_turn_badge": lc["v3_turn_badge"],
            "v3_turn_score": lc["v3_turn_score"],
            "is_clean_trend": bool(lc["is_clean_trend"]),
            "clean_trend_badge": lc["clean_trend_badge"],
            "lifecycle_code": code,
            "lifecycle_badge": lc["lifecycle_badge"],
            "summary_desc": lc["summary_desc"],
            "signal_score": lc["signal_score"],
            "weeks_count": lc["weeks_count"],
        }
        if in_12w_dual:
            if code == "stealth_accumulation":
                accumulation_list.append(item)
            else:
                divergence_list.append(item)
        if in_v3_turn:
            v3_turn_list.append(item)

    accumulation_list.sort(key=lambda x: x["signal_score"], reverse=True)
    divergence_list.sort(key=lambda x: x["signal_score"], reverse=True)
    v3_turn_list.sort(key=lambda x: x["v3_turn_score"], reverse=True)
    return {
        "scanned_count": scanned_count,
        "total_universe": len(universe),
        "clean_trend_count": clean_trend_count,
        "abstained_count": abstained_count,
        "stage_counts": stage_counts,
        "accumulation_list": accumulation_list[:top_n],
        "divergence_list": divergence_list[:top_n],
        "accumulation_total": len(accumulation_list),
        "divergence_total": len(divergence_list),
        "v3_turn_list": v3_turn_list[:top_n],
        "v3_turn_total": len(v3_turn_list),
    }


def screen_overheated_pullback_watch(
    db: ChipDatabase,
    universe: Dict[str, Dict[str, Any]],
    ohlcv_map: Dict[str, pd.DataFrame],
    cap_map: Optional[Dict[str, float]] = None,
    rev_map: Optional[Dict[str, Any]] = None,
    top_n: int = 10,
) -> List[Dict[str, Any]]:
    """
    獨立「🔥 籌碼極強但已過熱（等拉回清單）」：
    專門補捉籌碼完全符合 B1 雙軌條件與 26W 籌碼護欄，但因短線急拉
    (20MA乖離 > +12% 或 60MA乖離 > +15%) 遭主表防追高安全閥剔除之強勢股，
    並附上建議等拉回價格區間與最新 5D 融資融券／券資比訊號。
    不更動主嚴選條件與歷史回測統計。
    """
    items: List[Dict[str, Any]] = []
    for sid, meta in universe.items():
        hist = db.get_tdcc_weekly_history(sid, limit=30)
        df = ohlcv_map.get(sid)
        if len(hist) < 5 or df is None or len(df) < 60:
            continue

        closes = df["Close"].astype(float)
        vols_lots = df["Volume"].astype(float) / 1000.0
        vol_5d_avg = float(vols_lots.tail(5).mean())
        vol_20d_avg = float(vols_lots.tail(20).mean())
        if vol_20d_avg < 300:
            continue

        price = float(closes.iloc[-1])
        ma10 = float(closes.rolling(10).mean().iloc[-1])
        ma20 = float(closes.rolling(20).mean().iloc[-1])
        ma60 = float(closes.rolling(60).mean().iloc[-1])
        ma20_prev = float(closes.rolling(20).mean().iloc[-5]) if len(closes) >= 25 else ma20
        if not (ma20 > 0 and ma60 > 0 and ma20 > ma20_prev):
            continue

        vol_ratio = round(vol_5d_avg / vol_20d_avg, 2) if vol_20d_avg > 0 else 1.0
        bias20 = round((price - ma20) / ma20 * 100.0, 2)
        bias60 = round((price - ma60) / ma60 * 100.0, 2)
        # 精準對應主篩選 `if bias60 > 15.0 or bias20 > 12.0: continue` 剔除區（零重疊）
        if not (bias20 > 0 and vol_ratio >= 1.1 and (bias20 > 12.0 or bias60 > 15.0)):
            continue

        ref_price = float(closes.dropna().tail(130).median())
        tier_cfg = resolve_price_adaptive_tiers(ref_price)
        big_k = int(tier_cfg["big_threshold"])
        small_k = int(tier_cfg["small_threshold"])
        tier_pairs = [extract_tdcc_tier_metrics(h, big_k, small_k) for h in hist]
        o200 = [t[0] for t in tier_pairs]
        u10 = [t[2] for t in tier_pairs]
        o200_2w = round(o200[-1] - o200[-3], 2)
        o200_4w = round(o200[-1] - o200[-5], 2)
        u10_2w = round(u10[-1] - u10[-3], 2)
        u10_4w = round(u10[-1] - u10[-5], 2)
        rise_streak = _calc_consecutive_rising(o200)
        fall_streak = _calc_consecutive_falling(u10)

        t1_chip = (o200_2w > 0 and o200_4w >= 0.8 and u10_2w < 0 and u10_4w <= -0.4)
        t2_chip = (
            o200_2w >= 0.60
            and u10_2w <= -0.50
            and o200_4w > 0
            and u10_4w < 0
            and rise_streak >= 2
            and fall_streak >= 2
        )
        if not (t1_chip or t2_chip):
            continue

        high_div_only = is_high_div_only_stock(meta.get("etfs", []))
        tdcc_diag = evaluate_tdcc_protection(hist, ref_price=ref_price)
        tdcc_tone = tdcc_diag["tdcc_tone"]
        if not _passes_tdcc_b1_guard(tdcc_tone, high_div_only):
            continue

        pullback_low = round(ma20, 2)
        pullback_high = round(min(ma10, ma20 * 1.08), 2)
        if pullback_high < pullback_low:
            pullback_high = round(ma20 * 1.05, 2)

        cap_yi = float((cap_map or {}).get(sid) or 0.0)
        rev_info = (rev_map or {}).get(sid, {})
        score = (
            50.0
            + min(20.0, max(0.0, o200_4w * 4.0))
            + min(15.0, max(0.0, abs(u10_4w) * 3.5))
            + min(10.0, rise_streak * 2.5)
            + (10.0 if tdcc_tone == "solid" else (5.0 if tdcc_tone == "turning" else 0.0))
        )
        items.append({
            "stock_id": sid,
            "stock_name": meta.get("stock_name", sid),
            "etfs": meta.get("etfs", []),
            "etf_count": len(meta.get("etfs", [])),
            "cap_yi": cap_yi,
            "industry": rev_info.get("industry", ""),
            "rev_yoy": rev_info.get("yoy_pct"),
            "rev_mom": rev_info.get("mom_pct"),
            "price": round(price, 2),
            "ma10": round(ma10, 2),
            "ma20": round(ma20, 2),
            "ma60": round(ma60, 2),
            "bias20": bias20,
            "bias60": bias60,
            "pullback_low": pullback_low,
            "pullback_high": pullback_high,
            "vol_ratio": vol_ratio,
            "major_threshold": big_k,
            "retail_threshold": small_k,
            "price_band_label": tier_cfg["band_label"],
            "o200_now": round(o200[-1], 2),
            "o200_2w": o200_2w,
            "o200_4w": o200_4w,
            "u10_now": round(u10[-1], 2),
            "u10_2w": u10_2w,
            "u10_4w": u10_4w,
            "rise_streak": rise_streak,
            "fall_streak": fall_streak,
            "tdcc_tone": tdcc_tone,
            "tdcc_label": tdcc_diag["tdcc_label"],
            "o200_pos": tdcc_diag["o200_pos"],
            "u10_cnt_pos": tdcc_diag["u10_cnt_pos"],
            "u10_cnt_4w_pct": tdcc_diag["u10_cnt_4w_pct"],
            "track_tag": "⚡V型2W急加速" if (t2_chip and not t1_chip) else "🚀強勢突破過熱",
            "stage2_tags": ["⚡V型2W急加速" if (t2_chip and not t1_chip) else "🚀強勢突破過熱"],
            "margin_summary": classify_margin_5d_signal(None),
            "score": round(min(100.0, score), 1),
        })

    items.sort(key=lambda x: x["score"], reverse=True)
    cb_map, cb_meta = fetch_active_cb_map_with_status()
    cb_available = bool(cb_meta.get("available"))
    if not cb_available:
        logger.warning("⚠️ [Stage2] CB 資料暫缺，將標示 cb_unavailable=True，絕不偽裝為無 CB。")
    spo_map = fetch_spo_events_map()
    try:
        refresh_rebalance_etf_snapshots(db)
    except Exception:
        pass
    try:
        ann_events = refresh_etf_announcement_events()
    except Exception:
        ann_events = load_etf_announcement_events()
    etf_diffs_map = compute_etf_constituent_diffs(db)
    for it in items[:top_n]:
        sid = it["stock_id"]
        tags: List[str] = list(it.get("stage2_tags") or [])
        m_data = None
        inst_data = None
        cb_unknown_l = not cb_available
        has_cb = (sid in cb_map) if cb_available else False
        has_cb_eff = True if cb_unknown_l else has_cb
        it["cb_unavailable"] = cb_unknown_l
        cb_ctx = (
            {"has_active_cb": False, "cb_available": False, "status_code": "unavailable", "tag": "⚠️ CB資料暫缺", "short_tag": "⚠️CB資料暫缺"}
            if cb_unknown_l
            else {}
        )
        etf_dist = {}
        try:
            m_data = fetch_margin_trading(sid)
            m_sig = classify_margin_5d_signal(m_data, has_cb=has_cb_eff)
            if cb_unknown_l:
                m_sig["is_spo_arb"] = False
            it["margin_summary"] = m_sig
            if m_sig["available"]:
                for t in m_sig["tags"]:
                    if t not in tags:
                        tags.append(t)
                delta = float(m_sig["score_delta"])
                if m_sig["tone"] == "bull":
                    delta += 2.0  # 過熱股仍資減加分至 +6
                it["score"] = round(min(100.0, max(0.0, float(it["score"]) + delta)), 1)
        except Exception as exc:
            logger.warning(f"過熱清單資券查詢失敗 ({sid}): {exc}")
        try:
            inst_data = fetch_institutional_investors(sid)
        except Exception as exc:
            logger.warning(f"過熱清單三大法人查詢失敗 ({sid}): {exc}")
        try:
            tdcc_6w = db.get_tdcc_weekly_history(sid, limit=6)
            etf_dist = evaluate_etf_rebalance_distortion(
                sid, tdcc_hist=tdcc_6w, inst_data=inst_data, margin_data=m_data, has_cb=has_cb_eff
            )
            it["etf_distortion"] = etf_dist
            it["etf_distorted"] = bool(etf_dist["is_distorted"])
            if etf_dist["tag"] and etf_dist["tag"] not in tags:
                tags.append(etf_dist["tag"])
            if etf_dist["score_penalty"]:
                it["score"] = round(min(100.0, max(0.0, float(it["score"]) + float(etf_dist["score_penalty"]))), 1)
        except Exception as exc:
            logger.warning(f"過熱清單 ETF 失真檢核失敗 ({sid}): {exc}")
        if has_cb:
            try:
                cb_ctx = evaluate_cb_context(
                    sid,
                    current_price=float(it.get("price") or 0.0),
                    margin_data=m_data,
                    cb_map=cb_map,
                )
                it["cb_summary"] = cb_ctx
                cb_tag = cb_ctx.get("short_tag", "")
                if cb_tag and cb_tag not in tags:
                    tags.append(cb_tag)
            except Exception:
                pass
        try:
            ce = evaluate_stock_chip_events(
                db,
                sid,
                current_price=float(it.get("price") or 0.0),
                cb_ctx=cb_ctx,
                etf_distortion=etf_dist,
                spo_map=spo_map,
                etf_diffs_map=etf_diffs_map,
                announcement_events=ann_events,
            )
            it["chip_events"] = ce
            it["spo_sell_pressure_guard"] = bool(ce["spo"]["is_sell_pressure_guard"])
            it["chip_event_badges"] = ce["compact_badges"]
            it["line_event_alert"] = ce["line_alert_text"]
            for b in ce["compact_badges"]:
                if b.get("kind") in ("spo", "etf_change") and b["text"] not in tags:
                    tags.append(b["text"])
            if ce["spo"]["score_penalty"]:
                it["score"] = round(min(100.0, max(0.0, float(it["score"]) + float(ce["spo"]["score_penalty"]))), 1)
        except Exception as exc:
            logger.warning(f"過熱清單統一籌碼事件檢核失敗 ({sid}): {exc}")
        it["stage2_tags"] = tags

    items[:top_n] = sorted(items[:top_n], key=lambda x: x["score"], reverse=True)
    return items[:top_n]


def enrich_top_candidates_with_brokers(
    db: ChipDatabase,
    candidates: List[Dict[str, Any]],
    top_n: int = 10,
    tags_path: str = "data/broker_tags.json",
    ohlcv_map: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """
    兩段式分點精選驗證：僅針對初篩前 top_n 檔抓取近 20 日券商分點，
    檢查地緣分點、新進純囤貨主力與認證神算高手共振，調整評分並重排順序。
    """
    if not candidates:
        return candidates
    day_traders: List[str] = []
    tpath = Path(tags_path)
    if tpath.exists():
        try:
            day_traders = json.loads(tpath.read_text(encoding="utf-8")).get("day_traders", [])
        except Exception:
            pass
    cb_map, cb_meta = fetch_active_cb_map_with_status()
    cb_available = bool(cb_meta.get("available"))
    if not cb_available:
        logger.warning("⚠️ [Stage2] CB 資料暫缺，將標示 cb_unavailable=True，絕不偽裝為無 CB。")
    spo_map = fetch_spo_events_map()
    try:
        refresh_rebalance_etf_snapshots(db)
    except Exception:
        pass
    try:
        ann_events = refresh_etf_announcement_events()
    except Exception:
        ann_events = load_etf_announcement_events()
    etf_diffs_map = compute_etf_constituent_diffs(db)

    tw_now = datetime.now(timezone(timedelta(hours=8)))
    end_d = tw_now.strftime("%Y-%m-%d")
    start_d = (tw_now - timedelta(days=30)).strftime("%Y-%m-%d")

    for it in candidates[:top_n]:
        sid = it["stock_id"]
        tags: List[str] = list(it.get("stage2_tags") or [])
        details: List[str] = []
        delta_score = 0.0
        company_city = get_company_city(sid)

        broker_res = None
        try:
            res = fetch_historical_range_brokers(sid, start_d, end_d)
            broker_res = res
            buy_top = (res or {}).get("top_buyers", [])[:5]
            geo_names = []
            pure_names = []
            for b in buy_top:
                bname = b.get("broker_name", "")
                if any(dt in bname for dt in day_traders):
                    continue
                if company_city and is_geo_broker(company_city, bname):
                    geo_names.append(bname)
                tot = b.get("buy_shares", 0) + b.get("sell_shares", 0)
                purity = (b.get("buy_shares", 0) / tot) if tot > 0 else 0.0
                if purity >= 0.80 and b.get("net_shares", 0) >= 50:
                    pure_names.append(f"{bname}({purity*100:.0f}%)")
            if geo_names:
                tags.append(f"🏠地緣({company_city})")
                details.append(f"地緣:{','.join(geo_names[:2])}")
                delta_score += 6.0
            if pure_names:
                tags.append("🆕純囤貨")
                details.append(f"純囤貨:{','.join(pure_names[:2])}")
                delta_score += 6.0
        except Exception as exc:
            logger.warning(f"Stage2 分點驗證失敗 ({sid}): {exc}")

        try:
            cached_bt = db.get_smart_broker_backtest(sid)
            recs = (
                cached_bt
                if isinstance(cached_bt, list)
                else (cached_bt.get("records", []) if isinstance(cached_bt, dict) else [])
            )
            b_masters = [r["broker_name"] for r in recs if r.get("role_type") == "BOTTOM_BUYER" or r.get("is_wave_whale")]
            harvest_warn = any((r.get("wave_inventory") or {}).get("harvest_alert") for r in recs)
            if b_masters:
                tags.append("🎯買底神手")
                details.append(f"買底:{','.join(b_masters[:2])}")
                delta_score += 5.0
            if harvest_warn:
                tags.append("🚨高檔收割警戒")
                delta_score -= 10.0
        except Exception as exc:
            logger.warning(f"Stage2 回測快取讀取失敗 ({sid}): {exc}")

        m_data = None
        inst_data = None
        cb_unknown_l = not cb_available
        has_cb = (sid in cb_map) if cb_available else False
        has_cb_eff = True if cb_unknown_l else has_cb
        it["cb_unavailable"] = cb_unknown_l
        cb_ctx = (
            {"has_active_cb": False, "cb_available": False, "status_code": "unavailable", "tag": "⚠️ CB資料暫缺", "short_tag": "⚠️CB資料暫缺"}
            if cb_unknown_l
            else {}
        )
        etf_dist = {}
        try:
            m_data = fetch_margin_trading(sid)
            m_sig = classify_margin_5d_signal(m_data, has_cb=has_cb_eff)
            if cb_unknown_l:
                m_sig["is_spo_arb"] = False
            it["margin_summary"] = m_sig
            if m_sig["available"]:
                for mt in m_sig["tags"]:
                    if mt not in tags:
                        tags.append(mt)
                details.append(m_sig["compact_text"])
                delta_score += float(m_sig["score_delta"])
        except Exception as exc:
            logger.warning(f"Stage2 資券查詢失敗 ({sid}): {exc}")

        try:
            inst_data = fetch_institutional_investors(sid)
        except Exception as exc:
            logger.warning(f"Stage2 三大法人查詢失敗 ({sid}): {exc}")
        try:
            tdcc_6w = db.get_tdcc_weekly_history(sid, limit=6)
            etf_dist = evaluate_etf_rebalance_distortion(
                sid, tdcc_hist=tdcc_6w, inst_data=inst_data, margin_data=m_data, has_cb=has_cb_eff
            )
            it["etf_distortion"] = etf_dist
            it["etf_distorted"] = bool(etf_dist["is_distorted"])
            if etf_dist["tag"] and etf_dist["tag"] not in tags:
                tags.append(etf_dist["tag"])
            if etf_dist["reason"]:
                details.append(etf_dist["reason"])
            delta_score += float(etf_dist["score_penalty"])
        except Exception as exc:
            logger.warning(f"Stage2 ETF 失真檢核失敗 ({sid}): {exc}")

        if has_cb:
            try:
                cb_ctx = evaluate_cb_context(
                    sid,
                    current_price=float(it.get("price") or 0.0),
                    margin_data=m_data,
                    cb_map=cb_map,
                )
                it["cb_summary"] = cb_ctx
                if cb_ctx.get("short_tag") and cb_ctx["short_tag"] not in tags:
                    tags.append(cb_ctx["short_tag"])
                if cb_ctx.get("detail_compact"):
                    details.append(cb_ctx["detail_compact"])
            except Exception:
                pass

        try:
            ce = evaluate_stock_chip_events(
                db,
                sid,
                current_price=float(it.get("price") or 0.0),
                cb_ctx=cb_ctx,
                etf_distortion=etf_dist,
                spo_map=spo_map,
                etf_diffs_map=etf_diffs_map,
                announcement_events=ann_events,
            )
            it["chip_events"] = ce
            it["spo_sell_pressure_guard"] = bool(ce["spo"]["is_sell_pressure_guard"])
            it["chip_event_badges"] = ce["compact_badges"]
            it["line_event_alert"] = ce["line_alert_text"]
            for b in ce["compact_badges"]:
                if b.get("kind") in ("spo", "etf_change") and b["text"] not in tags:
                    tags.append(b["text"])
            if ce["spo"]["reason"]:
                details.append(ce["spo"]["reason"])
            delta_score += float(ce["spo"]["score_penalty"])
        except Exception as exc:
            logger.warning(f"Stage2 統一籌碼事件檢核失敗 ({sid}): {exc}")

        try:
            qf = fetch_quarterly_financials(sid, db=db, rev_yoy=it.get("rev_yoy"))
            it["quarterly_financials"] = qf
            if qf.get("available"):
                if qf.get("profit_divergence_warn"):
                    if qf.get("tag") and qf["tag"] not in tags:
                        tags.append(qf["tag"])
                    details.append(qf["compact_text"])
                    delta_score -= 4.0
                elif qf.get("three_rates_improving"):
                    if qf.get("tag") and qf["tag"] not in tags:
                        tags.append(qf["tag"])
                    details.append(qf["compact_text"])
                    delta_score += 3.0
        except Exception as exc:
            logger.debug(f"Stage2 季財報毛利防雷略過 ({sid}): {exc}")

        try:
            from src.whale_intent import detect_whale_intent

            _vwap_5d_sc = float((broker_res or {}).get("vwap_buy_cost") or 0.0)
            _df_sc = (ohlcv_map or {}).get(sid) if isinstance(ohlcv_map, dict) else None
            if _vwap_5d_sc <= 0 and _df_sc is not None and len(_df_sc) >= 1:
                _df5 = _df_sc.tail(5)
                try:
                    _vs = float(_df5["Volume"].sum())
                    if _vs > 0:
                        _vwap_5d_sc = float((_df5["Close"] * _df5["Volume"]).sum() / _vs)
                except Exception:
                    _vwap_5d_sc = 0.0
            if _vwap_5d_sc <= 0:
                _vwap_5d_sc = float(it.get("vwap_5d") or it.get("ma5") or 0.0)
            wi = detect_whale_intent(
                stock_id=sid,
                close=float(it.get("price") or 0.0),
                vwap_5d=_vwap_5d_sc,
                ma20=float(it.get("ma20") or 0.0),
                top_buyers_5d=(broker_res or {}).get("top_buyers") or [],
                top_sellers_5d=(broker_res or {}).get("top_sellers") or [],
                margin_data=m_data,
                inst_data=inst_data,
                tdcc_diag={
                    "tdcc_tone": it.get("tdcc_tone"),
                    "u200_cnt_4w_pct": it.get("u10_cnt_4w_pct"),
                },
                etf_distortion=etf_dist,
                chip_events=it.get("chip_events") or {},
                cb_summary=cb_ctx,
                day_traders=day_traders,
            )
            it["whale_intent"] = wi
            if wi.get("detected"):
                if wi["badge"] not in tags:
                    tags.append(wi["badge"])
                details.append(wi["line_compact_text"])
                delta_score += 4.0
        except Exception as exc:
            logger.debug(f"Stage2 大戶意圖偵測略過 ({sid}): {exc}")

        it["stage2_tags"] = tags
        it["stage2_detail"] = " ｜ ".join(details)
        it["score"] = round(min(100.0, max(0.0, float(it.get("score", 0.0)) + delta_score)), 1)

        # Re-evaluate Steady Low-Price Swing DNA & 60D box guard with real CB/ETF/SPO/institutional data
        _inst_bull = bool(
            inst_data
            and (
                (int(inst_data.get("foreign_streak") or 0) >= 2 and int(inst_data.get("foreign_buy_net") or 0) > 0)
                or (int(inst_data.get("trust_streak") or 0) >= 2 and int(inst_data.get("investment_trust_net") or 0) > 0)
                or int(inst_data.get("institutional_total_net") or 0) > 0
            )
        )
        _cb_code = str((cb_ctx or {}).get("status_code") or "")
        _cb_arb = (_cb_code == "arbitrage_pressure") or bool((it.get("margin_summary") or {}).get("is_spo_arb"))
        _sdna = classify_steady_low_price_dna(
            price=float(it.get("price") or 0.0),
            avg_amp_60d=it.get("avg_amp_60d"),
            dt_ratio=it.get("dt_ratio"),
            cb_status_code=_cb_code,
            cb_tone="danger" if _cb_arb else "",
            etf_distorted=bool(it.get("etf_distorted")),
            spo_guard=bool(it.get("spo_sell_pressure_guard")),
            tdcc_tone=str(it.get("tdcc_tone") or ""),
            inst_bullish=_inst_bull,
            cap_yi=float(it.get("cap_yi") or 0.0),
        )
        it["is_steady_low_price"] = _sdna["is_steady_low_price"]
        it["steady_bonus"] = _sdna["steady_bonus"]
        it["style_track"] = _sdna["style_track"]
        it["style_badge"] = _sdna["style_badge"]
        if isinstance(it.get("range_profile"), dict) and it["range_profile"].get("available"):
            _rp = it["range_profile"]
            _chip_weak = (str(it.get("tdcc_tone") or "") == "retail") or (
                bool(inst_data) and int(inst_data.get("institutional_total_net") or 0) < -500
            )
            _rp_upd = compute_60d_range_profile(
                [_rp["box_low_60d"]] * 18 + [_rp["box_high_60d"], _rp["price"]],
                [_rp["box_low_60d"]] * 19 + [_rp["price"]],
                [_rp["box_low_60d"]] * 19 + [_rp["price"]],
                ma20=float(it.get("ma20") or 0.0),
                ma60=float(it.get("ma60") or 0.0),
                chip_weak=_chip_weak,
                cb_arb=_cb_arb,
            )
            if _rp_upd.get("available"):
                _rp_upd["avg_amp_60d"] = _rp.get("avg_amp_60d", _rp_upd["avg_amp_60d"])
                _rp_upd["days"] = _rp.get("days", _rp_upd["days"])
                it["range_profile"] = _rp_upd
        if it["is_steady_low_price"] and "🛡️低價穩健" not in it["stage2_tags"]:
            it["stage2_tags"].append("🛡️低價穩健")

    candidates.sort(key=lambda x: x["score"], reverse=True)
    return candidates


def select_steady_low_price_picks(
    strict_list: List[Dict[str, Any]],
    watch_list: List[Dict[str, Any]],
    top_n: int = 8,
) -> List[Dict[str, Any]]:
    """Collect clean `🛡️低價穩健` candidates across strict + watch lists (unlimited cap)."""
    seen = set()
    pool: List[Dict[str, Any]] = []
    for src_tag, lst in (("strict", strict_list or []), ("watch", watch_list or [])):
        for it in lst:
            if not isinstance(it, dict):
                continue
            sid = str(it.get("stock_id") or "").strip()
            if not sid or sid in seen:
                continue
            if it.get("etf_distorted") or it.get("spo_sell_pressure_guard") or it.get("rev_weak"):
                continue
            if not it.get("is_steady_low_price"):
                continue
            seen.add(sid)
            row = dict(it)
            row["steady_source"] = src_tag
            pool.append(row)
    pool.sort(
        key=lambda x: (
            0 if x.get("steady_source") == "strict" else 1,
            -(float(x.get("score") or 0.0) + float(x.get("steady_bonus") or 0.0)),
        )
    )
    return pool[:top_n]


def summarize_hot_industries(items: List[Dict[str, Any]], top_k: int = 4) -> List[Tuple[str, int]]:
    """統計入圍與觀察名單之產業族群熱度排行。"""
    counts: Dict[str, int] = {}
    for it in items:
        ind = str(it.get("industry", "")).strip()
        if ind:
            counts[ind] = counts.get(ind, 0) + 1
    return sorted(counts.items(), key=lambda kv: kv[1], reverse=True)[:top_k]


DEFAULT_SCREENER_HISTORY_PATH = Path("reports/screener/screener_history.json")


def update_and_check_screener_history(
    db: ChipDatabase,
    ohlcv_map: Dict[str, pd.DataFrame],
    tdcc_week: str,
    strict_list: List[Dict[str, Any]],
    history_path: Path = DEFAULT_SCREENER_HISTORY_PATH,
) -> List[Dict[str, Any]]:
    """
    追蹤過去 4 週嚴選推薦標的之最新籌碼與均線健檢狀態，補齊波段出場與汰弱紀律。
    """
    history_records: List[Dict[str, Any]] = []
    if history_path.exists():
        try:
            raw = json.loads(history_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                history_records = raw
        except Exception:
            history_records = []

    # Evaluate previous weeks' picks (exclude current tdcc_week)
    seen_sid: set = set()
    health_rows: List[Dict[str, Any]] = []
    prior_entries = [r for r in history_records if r.get("week_date") and r.get("week_date") != tdcc_week]
    # Sort oldest first within last 4 weeks so earliest entry price is tracked
    prior_entries.sort(key=lambda x: x.get("week_date", ""))
    for rec in prior_entries:
        sid = str(rec.get("stock_id", "")).strip()
        if not sid or sid in seen_sid:
            continue
        seen_sid.add(sid)
        entry_p = float(rec.get("entry_price") or 0.0)
        df = ohlcv_map.get(sid)
        if df is None or len(df) < 20 or entry_p <= 0:
            continue
        closes = df["Close"].astype(float)
        cur_p = float(closes.iloc[-1])
        ma20 = float(closes.rolling(20).mean().iloc[-1])
        ret_pct = round((cur_p - entry_p) / entry_p * 100.0, 2)
        above_ma20 = cur_p >= ma20

        hist = db.get_tdcc_weekly_history(sid, limit=6)
        ref_price = float(closes.dropna().tail(130).median())
        tier_cfg = resolve_price_adaptive_tiers(ref_price)
        big_k = int(tier_cfg["big_threshold"])
        small_k = int(tier_cfg["small_threshold"])
        o200_2w = (
            round(
                extract_tdcc_tier_metrics(hist[-1], big_k, small_k)[0]
                - extract_tdcc_tier_metrics(hist[-3], big_k, small_k)[0],
                2,
            )
            if len(hist) >= 3
            else 0.0
        )

        if ret_pct <= -8.0 or (o200_2w < 0 and not above_ma20):
            verdict = "🔴 建議汰弱／停利"
        elif o200_2w >= 0 and above_ma20:
            verdict = "🟢 籌碼續抱"
        else:
            verdict = "🟡 震盪觀察"

        health_rows.append({
            "week_date": rec.get("week_date", ""),
            "stock_id": sid,
            "stock_name": rec.get("stock_name", sid),
            "entry_price": round(entry_p, 2),
            "current_price": round(cur_p, 2),
            "ret_pct": ret_pct,
            "above_ma20": above_ma20,
            "o200_2w": o200_2w,
            "verdict": verdict,
        })

    # Merge current week's strict_list and retain rolling last 6 weeks
    kept = [r for r in history_records if r.get("week_date") != tdcc_week]
    for it in (strict_list or []):
        kept.append({
            "week_date": tdcc_week,
            "stock_id": str(it["stock_id"]).strip(),
            "stock_name": str(it.get("stock_name", "")).strip(),
            "entry_price": float(it.get("price") or 0.0),
        })
    weeks_sorted = sorted({r.get("week_date", "") for r in kept if r.get("week_date")}, reverse=True)[:6]
    kept = [r for r in kept if r.get("week_date") in set(weeks_sorted)]
    try:
        history_path.parent.mkdir(parents=True, exist_ok=True)
        history_path.write_text(json.dumps(kept, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass

    health_rows.sort(key=lambda x: x["week_date"], reverse=True)
    return health_rows


def run_strategy_backtest(
    db: ChipDatabase,
    universe: Dict[str, Dict[str, Any]],
    ohlcv_map: Dict[str, pd.DataFrame],
    market_filter: bool = True,
) -> Dict[str, Any]:
    """
    針對右側籌碼條件 + 大盤站上月線濾網 + B1 籌碼護欄進行近半年歷史回測：
    統計每次觸發後，持有 T+2週 / T+3週 (15D 主目標) / T+4週 / T+8週 之勝率、平均報酬、PF 與最大回檔。
    """
    trades: List[Dict[str, Any]] = []
    df_0050 = ohlcv_map.get("0050")
    ma20_0050 = df_0050["Close"].astype(float).rolling(20).mean() if (df_0050 is not None and len(df_0050) >= 20) else None

    for sid, meta in universe.items():
        hist = db.get_tdcc_weekly_history(sid, limit=30)
        df = ohlcv_map.get(sid)
        if len(hist) < 10 or df is None or len(df) < 80:
            continue
        high_div_only = is_high_div_only_stock(meta.get("etfs", []))

        closes = df["Close"].astype(float)
        opens = df["Open"].astype(float) if "Open" in df.columns else closes
        vols_lots = (df["Volume"].astype(float) / 1000.0)
        ma20_series = closes.rolling(20).mean()
        ma60_series = closes.rolling(60).mean()
        v5_series = vols_lots.rolling(5).mean()
        v20_series = vols_lots.rolling(20).mean()

        last_trigger_idx = -10
        for idx in range(4, len(hist) - 2):
            if idx - last_trigger_idx < 4:  # 同檔股票 4 週內不重複計算同波段訊號
                continue

            w_dt = pd.to_datetime(hist[idx]["week_date"])
            pos_list = df.index.searchsorted(w_dt, side="right") - 1
            entry_idx = pos_list + 1
            if pos_list < 60 or pos_list >= len(df) - 10 or entry_idx >= len(df):
                continue

            # Zero-lookahead ref price: median close up to signal bar `pos_list`
            bt_ref_p = float(closes.iloc[max(0, pos_list - 120):pos_list + 1].median())
            bt_tier = resolve_price_adaptive_tiers(bt_ref_p)
            bk = int(bt_tier["big_threshold"])
            sk = int(bt_tier["small_threshold"])
            b_now, _, s_now, _ = extract_tdcc_tier_metrics(hist[idx], bk, sk)
            b_1p, _, s_1p, _ = extract_tdcc_tier_metrics(hist[idx - 1], bk, sk)
            b_2p, _, s_2p, _ = extract_tdcc_tier_metrics(hist[idx - 2], bk, sk)
            b_4p, _, s_4p, _ = extract_tdcc_tier_metrics(hist[idx - 4], bk, sk)
            r_streak = 2 if (b_now > b_1p > b_2p) else (1 if b_now > b_1p else 0)
            f_streak = 2 if (s_now < s_1p < s_2p) else (1 if s_now < s_1p else 0)
            o200_2w = b_now - b_2p
            o200_4w = b_now - b_4p
            u10_2w = s_now - s_2p
            u10_4w = s_now - s_4p

            if market_filter and df_0050 is not None and ma20_0050 is not None:
                p0 = df_0050.index.searchsorted(w_dt, side="right") - 1
                if p0 >= 20 and float(df_0050["Close"].iloc[p0]) < float(ma20_0050.iloc[p0]):
                    continue

            sig_p = float(closes.iloc[pos_list])
            m20_p = float(ma20_series.iloc[pos_list])
            m20_prev = float(ma20_series.iloc[pos_list - 5])
            m60_p = float(ma60_series.iloc[pos_list])
            v20_p = float(v20_series.iloc[pos_list])
            v5_p = float(v5_series.iloc[pos_list])
            if not (m20_p > 0 and m60_p > 0 and v20_p >= 300):
                continue
            b20 = (sig_p - m20_p) / m20_p * 100.0
            b60 = (sig_p - m60_p) / m60_p * 100.0
            vr = (v5_p / v20_p) if v20_p > 0 else 1.0
            if not _passes_dual_track_strict(
                o200_2w, o200_4w, u10_2w, u10_4w, b20, b60, vr,
                ma20_up=(m20_p > m20_prev), rise_streak=r_streak, fall_streak=f_streak,
            ):
                continue
            bt_tdcc_tone = evaluate_tdcc_protection(hist[:idx + 1], ref_price=bt_ref_p)["tdcc_tone"]
            if not _passes_tdcc_b1_guard(bt_tdcc_tone, high_div_only):
                continue

            # Zero-lookahead entry at T+1 Open (falls back to T+1 Close if Open missing/invalid)
            entry_p = float(opens.iloc[entry_idx])
            if pd.isna(entry_p) or entry_p <= 0:
                entry_p = float(closes.iloc[entry_idx])
            if pd.isna(entry_p) or entry_p <= 0:
                continue

            last_trigger_idx = idx
            # T+10D (2W), T+15D (3W), T+20D (4W), T+40D (8W) measured from T+1 Open entry_idx
            ret_2w = ((float(closes.iloc[entry_idx + 9]) - entry_p) / entry_p * 100.0) if entry_idx + 9 < len(df) else None
            ret_3w = ((float(closes.iloc[entry_idx + 14]) - entry_p) / entry_p * 100.0) if entry_idx + 14 < len(df) else None
            ret_4w = ((float(closes.iloc[entry_idx + 19]) - entry_p) / entry_p * 100.0) if entry_idx + 19 < len(df) else None
            ret_8w = ((float(closes.iloc[entry_idx + 39]) - entry_p) / entry_p * 100.0) if entry_idx + 39 < len(df) else None

            min_p_3w = float(closes.iloc[entry_idx:min(len(df), entry_idx + 15)].min())
            mdd_3w = (min_p_3w - entry_p) / entry_p * 100.0
            window_end = min(len(df), entry_idx + 20)
            min_p = float(closes.iloc[entry_idx:window_end].min())
            mdd_4w = (min_p - entry_p) / entry_p * 100.0

            trades.append({
                "stock_id": sid,
                "stock_name": meta["stock_name"],
                "signal_date": hist[idx]["week_date"],
                "entry_date": df.index[entry_idx].strftime("%Y-%m-%d"),
                "entry_price": round(entry_p, 2),
                "ret_2w": round(ret_2w, 2) if ret_2w is not None else None,
                "ret_3w": round(ret_3w, 2) if ret_3w is not None else None,
                "ret_4w": round(ret_4w, 2) if ret_4w is not None else None,
                "ret_8w": round(ret_8w, 2) if ret_8w is not None else None,
                "mdd_3w": round(mdd_3w, 2),
                "mdd_4w": round(mdd_4w, 2),
            })

    def _stats(vals: List[float]) -> Tuple[float, float, int]:
        if not vals:
            return 0.0, 0.0, 0
        wins = sum(1 for v in vals if v > 0)
        return round(wins / len(vals) * 100.0, 1), round(sum(vals) / len(vals), 2), len(vals)

    def _profit_factor(vals: List[float]) -> float:
        if not vals:
            return 0.0
        gross_win = sum(v for v in vals if v > 0)
        gross_loss = abs(sum(v for v in vals if v < 0))
        if gross_loss == 0:
            return 99.9 if gross_win > 0 else 0.0
        return round(gross_win / gross_loss, 2)

    r2 = [t["ret_2w"] for t in trades if t["ret_2w"] is not None]
    r3 = [t["ret_3w"] for t in trades if t["ret_3w"] is not None]
    r4 = [t["ret_4w"] for t in trades if t["ret_4w"] is not None]
    r8 = [t["ret_8w"] for t in trades if t["ret_8w"] is not None]
    mdds_3w = [t["mdd_3w"] for t in trades if t["ret_3w"] is not None]
    mdds = [t["mdd_4w"] for t in trades]

    wr2, avg2, n2 = _stats(r2)
    wr3, avg3, n3 = _stats(r3)
    wr4, avg4, n4 = _stats(r4)
    wr8, avg8, n8 = _stats(r8)
    pf3 = _profit_factor(r3)
    worst_mdd_3w = round(min(mdds_3w), 2) if mdds_3w else 0.0
    avg_mdd_3w = round(sum(mdds_3w) / len(mdds_3w), 2) if mdds_3w else 0.0
    worst_mdd = round(min(mdds), 2) if mdds else 0.0
    avg_mdd = round(sum(mdds) / len(mdds), 2) if mdds else 0.0

    trades.sort(key=lambda x: x["signal_date"], reverse=True)
    return {
        "total_signals": len(trades),
        "win_rate_2w": wr2, "avg_ret_2w": avg2, "n_2w": n2,
        "win_rate_3w": wr3, "avg_ret_3w": avg3, "n_3w": n3, "pf_3w": pf3,
        "win_rate_4w": wr4, "avg_ret_4w": avg4, "n_4w": n4,
        "win_rate_8w": wr8, "avg_ret_8w": avg8, "n_8w": n8,
        "avg_mdd_3w": avg_mdd_3w,
        "worst_mdd_3w": worst_mdd_3w,
        "avg_mdd_4w": avg_mdd,
        "worst_mdd_4w": worst_mdd,
        "recent_trades": trades[:15],
    }


DEFAULT_SCREENER_PICKS_PATH = Path("reports/screener/latest_screener_picks.json")


def _serialize_screener_pick(it: Dict[str, Any]) -> Dict[str, Any]:
    m_sig = it.get("margin_summary") if isinstance(it.get("margin_summary"), dict) else {}
    rp = it.get("range_profile") if isinstance(it.get("range_profile"), dict) else {}
    return {
        "stock_id": str(it["stock_id"]).strip(),
        "stock_name": str(it.get("stock_name", "")).strip(),
        "score": float(it.get("score", 0.0)),
        "stage_label": str(it.get("stage_label", "")).strip(),
        "price": it.get("price"),
        "cap_yi": round(float(it.get("cap_yi") or 0.0), 2),
        "tdcc_label": str(it.get("tdcc_label") or "").strip(),
        "o200_4w": it.get("o200_4w"),
        "margin_compact": str(m_sig.get("compact_text") or "").strip(),
        "etf_distorted": bool(it.get("etf_distorted")),
        "spo_sell_pressure_guard": bool(it.get("spo_sell_pressure_guard")),
        "chip_event_badges": it.get("chip_event_badges") or [],
        "line_event_alert": str(it.get("line_event_alert") or "").strip(),
        "avg_amp_60d": it.get("avg_amp_60d"),
        "is_steady_low_price": bool(it.get("is_steady_low_price")),
        "steady_bonus": float(it.get("steady_bonus") or 0.0),
        "style_track": str(it.get("style_track") or ""),
        "style_badge": str(it.get("style_badge") or ""),
        "range_profile": rp if rp.get("available") else {},
    }


def save_latest_screener_picks(
    tdcc_week: str,
    strict_list: List[Dict[str, Any]],
    out_path: Path = DEFAULT_SCREENER_PICKS_PATH,
    max_daily_picks: int = 5,
    market_is_bull: Optional[bool] = None,
    steady_list: Optional[List[Dict[str, Any]]] = None,
) -> Path:
    """Persist weekly strict-screen & steady-low-price picks for downstream daily/LINE dual-track sync."""
    ranked = sorted(strict_list or [], key=lambda it: float(it.get("score", 0.0)), reverse=True)
    if max_daily_picks > 0:
        ranked = ranked[:max_daily_picks]
    picks_out = [_serialize_screener_pick(it) for it in ranked]

    steady_ranked = sorted(
        steady_list or [it for it in (strict_list or []) if it.get("is_steady_low_price")],
        key=lambda it: -(float(it.get("score", 0.0)) + float(it.get("steady_bonus", 0.0))),
    )[:6]
    steady_out = [_serialize_screener_pick(it) for it in steady_ranked]

    prev_emailed_week = ""
    if out_path.exists():
        try:
            prev_obj = json.loads(out_path.read_text(encoding="utf-8"))
            if isinstance(prev_obj, dict):
                prev_emailed_week = str(prev_obj.get("emailed_tdcc_week") or "").strip()
        except Exception:
            prev_emailed_week = ""

    payload = {
        "tdcc_week": tdcc_week,
        "max_daily_picks": max_daily_picks,
        "market_is_bull": True if market_is_bull is None else bool(market_is_bull),
        "strict_picks": picks_out,
        "steady_picks": steady_out,
    }
    if prev_emailed_week:
        payload["emailed_tdcc_week"] = prev_emailed_week
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return out_path


def _parse_picks_from_screener_html(screener_dir: Path) -> tuple:
    """Fallback parser: extract strict picks from latest weekly_screener_*.html if JSON is absent."""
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
        # Find leaderboard table right after "本週嚴選潛力股排行榜"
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


def load_latest_screener_picks_meta(
    picks_path: Path = DEFAULT_SCREENER_PICKS_PATH,
) -> Tuple[List[Dict[str, Any]], str, bool]:
    """Load latest weekly strict-screen picks along with tdcc_week and market_is_bull flag."""
    from src.picks_io import load_latest_screener_picks_meta as _load_meta

    return _load_meta(picks_path)


def load_latest_screener_picks(
    picks_path: Path = DEFAULT_SCREENER_PICKS_PATH,
) -> tuple:
    """Load latest weekly strict-screen picks; falls back to latest weekly_screener_*.html."""
    picks, tdcc_week, _ = load_latest_screener_picks_meta(picks_path)
    return picks, tdcc_week
