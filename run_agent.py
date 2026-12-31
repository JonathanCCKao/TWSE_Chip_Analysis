import os
import sys
import json
import logging
import argparse
from typing import List

# 確保繁中終端環境正常顯示
# (pythonw / Windows 工作排程器執行時 sys.stdout 與 sys.stderr 為 None，必須防護，否則會在 import 階段直接 crash)
if sys.platform == "win32":
    for _stream in (sys.stdout, sys.stderr):
        if _stream is not None and hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8")

from src.collector import (
    fetch_period_chip_data,
    fetch_institutional_investors,
    fetch_margin_trading,
    fetch_sbl_trading,
    fetch_day_trading_ratio,
    fetch_monthly_revenue,
    fetch_quarterly_financials,
    fetch_shareholding_dispersion,
    fetch_volume_profile_and_fundamentals,
    fetch_authoritative_financial_news,
)
from src.db import ChipDatabase
from src.quant import QuantEngine
from src.broker_kb import BrokerKnowledgeBase
from src.custom_broker_watch import evaluate_custom_broker_alerts
from src.reporter import ChipReporter
from src.signals import fmt_price
from src.stock_resolver import StockResolver, load_watchlist
from src.screener import load_latest_screener_picks
from src.dynamic_watchlist import TIER_META, build_4tier_watchlist

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S"
)
logger = logging.getLogger("ChipAgent")

def load_config(config_path: str = "config.json") -> dict:
    if not os.path.exists(config_path):
        base_dir = os.path.dirname(os.path.abspath(__file__))
        alt_path = os.path.join(base_dir, config_path)
        if os.path.exists(alt_path):
            config_path = alt_path
        else:
            raise FileNotFoundError(f"找不到設定檔: {config_path}")
    with open(config_path, "r", encoding="utf-8") as f:
        return json.load(f)

from datetime import datetime, timedelta, timezone

_TW_TZ = timezone(timedelta(hours=8))

def run(
    stock_ids: List[str] = None,
    skip_gemini: bool = False,
    mode: str = "both",
    ai_policy: str = None,
    force_refresh: bool = False,
):
    config = load_config()
    db_path = config.get("db_path", "data/chips.db")
    windows = config.get("windows", [1, 5, 20, 60, 120, 240])
    gemini_key_path = os.path.expanduser(config.get("gemini_key_path", "") or "")
    broker_tags_path = config.get("broker_tags_path", "data/broker_tags.json")
    output_dir = config.get("output_dir", "reports")
    model_name = (os.environ.get("GEMINI_MODEL") or "").strip() or config.get("model_name", "gemini-2.5-flash")
    thresholds = config.get("thresholds")
    watchlist_path = config.get("watchlist_path", "watchlist.txt")
    effective_ai_policy = ai_policy or config.get("ai_policy", "cached")
    backtest_ttl_days = int(config.get("backtest_ttl_days", 7))
    cold_window_ttl_days = int(config.get("cold_window_ttl_days", 5))
    broker_kb_dir = config.get("broker_kb_dir", "brokers")
    tracked_brokers_cfg = config.get("tracked_brokers", {})
    news_config = config.get("news_config", {})
    news_enabled = bool(news_config.get("enabled", True))
    news_top_k = int(news_config.get("top_k", 5))
    news_max_stock = int(news_config.get("max_stock_news", 4))
    news_min_macro = int(news_config.get("min_macro_news", 1))

    # 1. 初始化股票名稱/代碼識別器、資料庫、量化引擎與報告器
    resolver = StockResolver()
    db = ChipDatabase(db_path)
    quant = QuantEngine(
        db,
        tags_path=broker_tags_path,
        thresholds=thresholds,
        backtest_ttl_days=backtest_ttl_days,
    )
    broker_kb = BrokerKnowledgeBase(db, base_dir=broker_kb_dir)
    reporter = ChipReporter(
        key_path=gemini_key_path,
        model_name=model_name,
        output_dir=output_dir,
        db=db,
        ai_policy=effective_ai_policy,
    )

    # 決定要執行的股票清單 (優先使用命令列參數，否則讀取 watchlist.txt，最後保底讀取 config.json)
    if stock_ids:
        target_stocks = []
        for raw_item in stock_ids:
            resolved = resolver.resolve(raw_item)
            if resolved:
                code, name = resolved
                if code not in target_stocks:
                    target_stocks.append(code)
                    logger.info(f"[CLI] 識別成功: 「{raw_item}」 -> {code} ({name})")
            else:
                logger.warning(f"[CLI] 無法識別股票名稱或代碼: 「{raw_item}」，已略過")
    tier_meta_by_sid: Dict[str, Dict[str, Any]] = {}
    if stock_ids:
        pass
    else:
        if mode in ("daily", "both"):
            wl_4tier = build_4tier_watchlist(
                watchlist_path=watchlist_path,
                include_private_details=False,
                resolver=resolver,
            )
            target_stocks = wl_4tier["all_ids"]
            for _row in wl_4tier.get("all_rows") or []:
                tier_meta_by_sid[str(_row["stock_id"])] = _row
            for t_num in (1, 2, 3, 4):
                tm = TIER_META[t_num]
                t_items = wl_4tier["tiers"][t_num]
                if t_items:
                    logger.info(
                        f"{tm['icon']} [區段 {t_num}:{tm['title']}] ({len(t_items)} 檔): "
                        + ", ".join(
                            f"{x['stock_id']} {x['name']}" + ("(@range)" if x.get("is_range") else (f"[{x['style_badge']}]" if x.get("style_badge") else ""))
                            for x in t_items
                        )
                    )
            if not target_stocks:
                target_stocks = load_watchlist(watchlist_path, mode=mode, resolver=resolver)
        else:
            target_stocks = load_watchlist(watchlist_path, mode=mode, resolver=resolver)
        if not target_stocks:
            target_stocks = config.get("stock_list", ["6782"])

    results_summary = {}
    daily_radar_entries = {}
    failed_stocks: List[str] = []

    # 2. 逐一處理目標個股（單檔異常隔離，避免中斷整條排程）
    for stock_id in target_stocks:
        stock_name = resolver.get_name(stock_id)
        display_label = f"{stock_id} {stock_name}" if stock_name and stock_name != stock_id else stock_id
        try:
            logger.info(f"\n==========================================")
            logger.info(f"   開始執行個股分析: {display_label} (模式: {mode} | AI策略: {effective_ai_policy})")
            logger.info(f"==========================================")

            # 2.1 冷熱分離智慧採集各週期分點籌碼 (Layer 3 Optimization)
            win_status = db.get_latest_window_status(stock_id)
            anchor_date = None

            # 先抓 1 日分點以確認市場最新基準日 (anchor_date)
            logger.info(f"--> [Collector] 抓取 {display_label} 【1 日】 券商分點進出資料 (探測最新交易基準日)...")
            p1_data = fetch_period_chip_data(stock_id, 1)
            if p1_data:
                db.save_period_data(p1_data)
                anchor_date = p1_data.get("trade_date")
            else:
                anchor_date = win_status.get(1, {}).get("trade_date")
                logger.warning(f"未能取得 {display_label} 【1 日】 最新網頁資料，沿用資料庫基準日: {anchor_date}")

            for w in [w_item for w_item in windows if w_item != 1]:
                st = win_status.get(w, {})
                cached_date = st.get("trade_date")
                has_bhid = st.get("has_bhid", False)

                skip_window = False
                if not force_refresh and anchor_date and cached_date and has_bhid:
                    if cached_date == anchor_date:
                        skip_window = True
                        logger.info(f"⚡ [Collector Cache] {display_label} 【{w} 日】 已存在同日 ({anchor_date}) 分點資料，0 請求直接複用")
                    elif mode == "daily" and w in (60, 120, 240):
                        try:
                            d_anchor = datetime.strptime(anchor_date, "%Y-%m-%d")
                            d_cached = datetime.strptime(cached_date, "%Y-%m-%d")
                            if 0 <= (d_anchor - d_cached).days <= cold_window_ttl_days:
                                skip_window = True
                                logger.info(
                                    f"⚡ [Cold-Window Cache] {display_label} 日報模式沿用近期 【{w} 日】 長線分點快取 ({cached_date})，省下重複爬蟲"
                                )
                        except Exception:
                            pass

                if not skip_window:
                    logger.info(f"--> [Collector] 抓取 {display_label} 【{w} 日】 券商分點進出資料...")
                    p_data = fetch_period_chip_data(stock_id, w)
                    if p_data:
                        db.save_period_data(p_data)
                    else:
                        logger.warning(f"未能取得 {display_label} 【{w} 日】 資料")

            # 2.2 抓取三大法人、融資券、借券賣出、當沖比、月營收、集保大戶與籌碼峰 (對齊 anchor_date)
            logger.info(f"--> [Collector] 抓取 {display_label} 三大法人、資券、借券賣出、當沖比、月營收、集保大戶與 60日籌碼峰 (基準日: {anchor_date or '最新'})...")
            inst_data = fetch_institutional_investors(stock_id)
            margin_data = fetch_margin_trading(stock_id)
            sbl_data = fetch_sbl_trading(stock_id, trade_date=anchor_date)
            day_trade_data = fetch_day_trading_ratio(stock_id, trade_date=anchor_date)
            revenue_data = fetch_monthly_revenue(stock_id)
            quarterly_fin = fetch_quarterly_financials(
                stock_id,
                db=db,
                force_refresh=force_refresh,
                rev_yoy=(revenue_data or {}).get("rev_yoy"),
            )
            disp_data = fetch_shareholding_dispersion(stock_id, db=db, force_refresh=force_refresh)
            if disp_data and (disp_data.get("trend_chart_52w") or {}).get("dates"):
                try:
                    tc52 = disp_data["trend_chart_52w"]
                    d52 = tc52.get("dates") or []
                    o4_52 = tc52.get("over_400_pct") or []
                    o1k_52 = tc52.get("over_1000_pct") or []
                    th_52 = tc52.get("total_holders") or []
                    o4c_52 = tc52.get("over_400_cnt") or []
                    p_52 = tc52.get("prices") or []
                    batch_52 = [
                        {
                            "stock_id": stock_id,
                            "week_date": str(d52[i]),
                            "over_400_ratio": float(o4_52[i]) if i < len(o4_52) and o4_52[i] is not None else 0.0,
                            "over_1000_ratio": float(o1k_52[i]) if i < len(o1k_52) and o1k_52[i] is not None else 0.0,
                            "total_holders": int(th_52[i]) if i < len(th_52) and th_52[i] else 0,
                            "over_400_count": int(o4c_52[i]) if i < len(o4c_52) and o4c_52[i] else 0,
                            "close_price": float(p_52[i]) if i < len(p_52) and p_52[i] else 0.0,
                        }
                        for i in range(len(d52))
                        if d52[i]
                    ]
                    if batch_52:
                        db.save_tdcc_weekly_batch(batch_52)
                except Exception as _e52:
                    logger.debug(f"寫入 {stock_id} 52W 集保歷史失敗: {_e52}")
            profile_data = fetch_volume_profile_and_fundamentals(stock_id, anchor_date=anchor_date)

            # 2.2.1 資料完整性自動檢核與單次補抓 (Data Completeness Guard)
            missing_dims = []
            if not inst_data:
                inst_data = fetch_institutional_investors(stock_id)
                if not inst_data:
                    missing_dims.append("三大法人")
            if not margin_data:
                margin_data = fetch_margin_trading(stock_id)
                if not margin_data:
                    missing_dims.append("融資融券")
            if not sbl_data:
                sbl_data = fetch_sbl_trading(stock_id, trade_date=anchor_date)
                if not sbl_data:
                    missing_dims.append("借券/借券賣出")
            if not day_trade_data:
                day_trade_data = fetch_day_trading_ratio(stock_id, trade_date=anchor_date)
                if not day_trade_data:
                    missing_dims.append("當沖比")
            if missing_dims:
                logger.warning(f"🛡️ [Data Audit] {display_label} 補抓後仍缺漏維度: {', '.join(missing_dims)}")
            else:
                logger.info(f"🛡️ [Data Audit] {display_label} 核心籌碼維度 100% 完整通過")

            # 2.3 全量量化運算 (真假外資、集保大戶、籌碼峰支撐、1年期波段高手基因庫)
            logger.info(f"--> [Quant] 正在執行多週期量化運算、籌碼峰位階與 1 年期波段高手認證...")
            metrics = quant.analyze_stock(
                stock_id,
                windows,
                institutional_data=inst_data,
                margin_data=margin_data,
                sbl_data=sbl_data,
                day_trade_data=day_trade_data,
                revenue_data=revenue_data,
                dispersion_data=disp_data,
                profile_data=profile_data,
                quarterly_financials=quarterly_fin,
                force_rebuild_backtest=(force_refresh or mode == "weekly"),
            )
            metrics["stock_name"] = stock_name
            _tmeta = tier_meta_by_sid.get(stock_id) or {}
            metrics["is_range_watch"] = bool(_tmeta.get("is_range"))
            metrics["style_badge"] = str(_tmeta.get("style_badge") or (metrics.get("range_swing") or {}).get("style_badge") or "")

            # 2.3.2 關鍵大戶分點知識庫 (.md) 增量帳本同步與「判讀邏輯自我驗證」
            effective_trade_date = metrics.get("trade_date") or anchor_date or datetime.now(_TW_TZ).strftime("%Y-%m-%d")
            kb_result = broker_kb.sync_stock_knowledge_base(
                stock_id=stock_id,
                stock_name=stock_name,
                anchor_date=effective_trade_date,
                ref_price=metrics.get("reference_price", 0.0),
                smart_brokers=metrics.get("smart_brokers", {}),
                profile_data=profile_data,
                extra_tracked_brokers=tracked_brokers_cfg.get(stock_id, []),
                force_refresh=force_refresh,
            )
            metrics["broker_kb"] = kb_result

            # 知識庫已寫入當日 broker_daily_ledger，重算專屬關鍵分點雷達以確保使用最新 T-0 帳本
            metrics["custom_broker_watch"] = evaluate_custom_broker_alerts(
                stock_id,
                windows_metrics=metrics.get("windows_metrics"),
                db=db,
                anchor_date=effective_trade_date,
            )
            # 同步刷新 macro_signals 內之專屬關鍵分點提醒與 material_signal（避免殘留舊帳本警示）
            metrics["macro_signals"] = [
                s for s in (metrics.get("macro_signals") or [])
                if "【專屬關鍵分點提醒】" not in str(s)
            ]
            for _a in (metrics["custom_broker_watch"].get("alerts") or [])[:3]:
                metrics["macro_signals"].append(
                    f"👁️ 【專屬關鍵分點提醒】{_a['broker_name']}({_a['role']}) 1D {_a['net_1d']:+,} / 5D {_a['net_5d']:+,}張 ➔ {_a['action']}"
                )
            if hasattr(quant, "_evaluate_material_signal"):
                metrics["material_signal"] = quant._evaluate_material_signal(metrics)

            # 若邏輯自我驗證發現某位波段高手處於「主升段左側早賣/短線被軋」或「左側早買/短線套牢」，同步於宏觀訊號補充說明
            for b_sum in kb_result.get("brokers", []):
                cal = b_sum.get("calibration", {})
                badge_txt = cal.get("calibration_badge", "")
                if cal.get("confidence_state") == "LEFT_SIDE_CAUTION":
                    if "早賣" in badge_txt and (b_sum.get("net_5d", 0) <= -10 or b_sum.get("net_1d", 0) <= -5):
                        metrics["macro_signals"].append(
                            f"🔍 【大戶訊號驗證校正】「{b_sum['broker_name']}」{badge_txt}，"
                            f"顯示其習慣於主升段左側分批逢高調節，未跌破 5MA 前宜視為高檔換手預警而非立即崩跌訊號。"
                        )
                    elif "早買" in badge_txt and (b_sum.get("net_5d", 0) >= 10 or b_sum.get("net_1d", 0) >= 5):
                        metrics["macro_signals"].append(
                            f"🔍 【大戶訊號驗證校正】「{b_sum['broker_name']}」{badge_txt}，"
                            f"顯示其習慣於回檔段左側分批逢低承接，須待股價站回 5MA 方可確認右側止跌轉強。"
                        )

            # 2.3.5 權威財經新聞與催化劑雷達 (Top 5 混合配置 + SQLite 快取 + 零 Token 本地評分)
            modes_to_run = ["daily", "weekly"] if mode == "both" else [mode]
            metrics["news_by_mode"] = {}
            metrics["resonance_by_mode"] = {}

            if news_enabled:
                for m in modes_to_run:
                    cached_news = None if force_refresh else db.get_news_cache(stock_id, effective_trade_date, m)
                    if cached_news:
                        logger.info(
                            f"⚡ [News Cache] {display_label} ({m}) 命中同日權威財經新聞快取 ({len(cached_news)} 則)"
                        )
                        news_list = cached_news
                    else:
                        news_list = fetch_authoritative_financial_news(
                            stock_id=stock_id,
                            stock_name=stock_name,
                            anchor_date=effective_trade_date,
                            mode=m,
                            top_k=news_top_k,
                            max_stock_news=news_max_stock,
                            min_macro_news=news_min_macro,
                        )
                        if news_list:
                            db.save_news_cache(stock_id, effective_trade_date, m, news_list)
                    if news_list:
                        news_list = sorted(news_list, key=ChipReporter._get_news_sort_key, reverse=True)
                    metrics["news_by_mode"][m] = news_list
                    metrics["resonance_by_mode"][m] = quant.evaluate_chip_news_resonance(metrics, news_list)

                # 預設填入第一個執行模式的欄位於頂層以相容單一模式呼叫
                first_m = modes_to_run[0]
                metrics["news_items"] = metrics["news_by_mode"].get(first_m, [])
                metrics["chip_news_resonance"] = metrics["resonance_by_mode"].get(first_m, {})

            results_summary[stock_id] = {
                "stock_name": stock_name,
                "trade_date": metrics.get("trade_date", ""),
                "reference_price": metrics.get("reference_price", 0.0),
                "warnings": metrics.get("data_warnings", []),
            }

            # 終端列印核心摘要
            ref_p = fmt_price(metrics.get("reference_price", 0.0))
            t_date = metrics.get("trade_date", "")
            print(f"\n【{display_label} 全維度籌碼量化矩陣摘要 (基準日: {t_date}, 收盤價: {ref_p} 元)】")
            if inst_data:
                print(f"三大法人: 外資 {inst_data.get('foreign_buy_net', 0):+,} 張 | 投信 {inst_data.get('investment_trust_net', 0):+,} 張 | 合計 {inst_data.get('institutional_total_net', 0):+,} 張")
            if margin_data:
                print(f"散戶資券: 融資增減 {margin_data.get('margin_diff', 0):+,} 張 | 融券增減 {margin_data.get('short_diff', 0):+,} 張")
            if sbl_data:
                print(f"借券賣出: 借券淨增減 {sbl_data.get('sbl_borrow_diff', 0):+,} 張 (餘 {sbl_data.get('sbl_borrow_balance', 0):,}) | 借券賣出淨增減 {sbl_data.get('sbl_sell_diff', 0):+,} 張 (餘 {sbl_data.get('sbl_sell_balance', 0):,})")
            if disp_data:
                print(f"集保大戶: 最新集中度 {disp_data.get('concentration_ratio', 0)}% (週增減 {disp_data.get('concentration_diff', 0):+.2f}%) | 大戶持股 {disp_data.get('major_holder_ratio', 0)}%")
            if profile_data and profile_data.get("poc_low", 0) > 0:
                print(f"籌碼峰: 60日密集換手箱型 (POC) 為 {profile_data['poc_low']} ~ {profile_data['poc_high']} 元 (佔比 {profile_data['poc_volume_ratio']}%) | PE: {profile_data.get('pe_ratio')} 倍")
            if metrics.get("macro_signals"):
                print("宏觀警示: " + " | ".join(metrics["macro_signals"]))

            print(f"{'週期':<8} {'VWAP成本':<10} {'現價乖離':<10} {'前5大買方%':<12} {'前5大賣方%':<12} {'淨集中度%':<10}")
            print("-" * 65)
            for w, m in sorted(metrics.get("windows_metrics", {}).items()):
                print(f"{w:>3} 日   {m['vwap_buy_cost']:>8.2f}   {m['bias_pct']:>+8.2f}%   {m['buy_concentration_top5']:>10.2f}%   {m['sell_concentration_top5']:>10.2f}%   {m['net_concentration']:>+8.2f}%")
            print("-" * 65)

            # 2.4 主力意圖報告產出 (支援日報與週報 + SQLite 智慧快取)
            if not skip_gemini:
                modes_to_run = ["daily", "weekly"] if mode == "both" else [mode]
                for m in modes_to_run:
                    report = reporter.generate_report(metrics, mode=m, force_ai=force_refresh)
                    label = "每日戰術快報" if m == "daily" else "週末戰略週報"
                    print("\n" + "=" * 50)
                    print(f"         【{display_label} {label}】摘要")
                    print("=" * 50)
                    print(report[:350] + ("..." if len(report) > 350 else ""))
                    print("=" * 50 + "\n")
            else:
                logger.info("已略過報告生成 (skip_gemini=True)")

            # Capture radar snapshot AFTER generate_report() so ai_meta (fallback/error) is preserved
            if mode in ("daily", "both"):
                from run_postmarket_radar import build_daily_radar_entry
                daily_radar_entries[stock_id] = build_daily_radar_entry(stock_id, stock_name, metrics)

        except Exception as exc:
            failed_stocks.append(stock_id)
            logger.error(f"❌ [Fatal] {display_label} 處理失敗，跳過本檔以保護其餘排程: {exc}", exc_info=True)
            continue

    if mode in ("daily", "both") and daily_radar_entries:
        try:
            from run_postmarket_radar import save_daily_radar_snapshot
            snap_path = save_daily_radar_snapshot(
                daily_radar_entries,
                merge_existing=bool(stock_ids),
            )
            logger.info(f"🌙 已匯出 4 區段盤後雷達共用快照 -> {snap_path} ({len(daily_radar_entries)} 檔，不含私人張數/成本)")
        except Exception as exc:
            logger.warning(f"匯出盤後雷達共用快照失敗: {exc}")

    if failed_stocks:
        logger.warning(f"⚠️ 本次共有 {len(failed_stocks)}/{len(target_stocks)} 檔個股執行失敗: {', '.join(failed_stocks)}")
        if len(failed_stocks) == len(target_stocks):
            raise RuntimeError(f"所有目標個股皆執行失敗: {', '.join(failed_stocks)}")

    return results_summary

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="TWSE Multi-Period Chip Agent")
    parser.add_argument("--stock", nargs="+", help="指定個股代碼或名稱 (例: 2301 光寶科 視陽)")
    parser.add_argument("--mode", choices=["daily", "weekly", "both"], default="both", help="報告形式: daily(日報), weekly(週報), both(兩者皆產出)")
    parser.add_argument("--ai-policy", choices=["cached", "signal_only", "local"], default=None, help="AI Token 節流策略: cached(同日快取複用), signal_only(僅重大訊號調用AI), local(零Token本地引擎)")
    parser.add_argument("--force-refresh", action="store_true", help="強制重抓所有週期、重算1年回測並重新呼叫 Gemini API")
    parser.add_argument("--skip-gemini", action="store_true", help="跳過報告產出")
    args = parser.parse_args()

    run(
        stock_ids=args.stock,
        skip_gemini=args.skip_gemini,
        mode=args.mode,
        ai_policy=args.ai_policy,
        force_refresh=args.force_refresh,
    )
