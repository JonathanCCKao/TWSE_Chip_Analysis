"""Unit tests for monthly elite broker calibration & zero-lookahead forward scoreboard."""

import datetime
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from run_elite_broker_calibration import (  # noqa: E402
    evaluate_broker_from_ledger,
    evaluate_forward_scoreboard,
    grade_registered_broker,
    load_streak_state,
    save_streak_state,
)
from run_elite_broker_radar import aggregate_signals, derive_action_advice, evaluate_tdcc_protection  # noqa: E402
from run_intraday_line import (  # noqa: E402
    apply_mis_to_twii,
    apply_realtime_quote_to_stock,
    build_fallback_card_insights,
)
from src.portal_builder import build_portal_html  # noqa: E402


def _make_ohlcv(start_idx_count: int = 40, base_price: float = 100.0, step: float = 1.0):
    """Build synthetic trading days 2026-10-01 .. across weekday-like fake dates."""
    dates = [f"2026-10-{i+1:02d}" for i in range(min(30, start_idx_count))]
    if start_idx_count > 30:
        dates += [f"2026-11-{i+1:02d}" for i in range(start_idx_count - 30)]
    opens = [base_price + i * step for i in range(len(dates))]
    closes = [base_price + i * step + 0.5 for i in range(len(dates))]
    return {
        "dates": dates,
        "opens": opens,
        "closes": closes,
        "date_to_idx": {d: i for i, d in enumerate(dates)},
    }


class TestEliteCalibration(unittest.TestCase):
    def test_grade_keep_quiet_yellow_demote(self) -> None:
        meta = {"broker_name": "測試-分點"}

        # Healthy -> KEEP, resets streak to 0
        healthy_db = {"d60": {"active_days": 10, "purity": 72.0, "buy_events": 3, "buy_avg10": 4.2, "buy_win10": 66.7, "sell_events": 0}, "d180": {"purity": 70.0}}
        healthy_fb = {"sig_stocks_30d": 50, "high_purity_cnt_30d": 25, "high_purity_share_30d": 50.0}
        g_keep = grade_registered_broker(meta, healthy_db, healthy_fb, None, prev_streak=1)
        self.assertEqual(g_keep["action"], "KEEP")
        self.assertEqual(g_keep["streak"], 0)

        # Low activity with healthy 180D purity -> QUIET (keeps prev_streak, no false yellow card)
        quiet_db = {"d60": {"active_days": 1, "purity": 80.0, "buy_events": 0, "sell_events": 0}, "d180": {"purity": 65.0}}
        g_quiet = grade_registered_broker(meta, quiet_db, {"sig_stocks_30d": 10, "high_purity_cnt_30d": 1, "high_purity_share_30d": 10.0}, None, prev_streak=1)
        self.assertEqual(g_quiet["action"], "QUIET")
        self.assertEqual(g_quiet["streak"], 1)

        # Dual-confirmed churn collapse 1st month -> YELLOW_CARD (streak 0 -> 1)
        churn_db = {"d60": {"active_days": 20, "purity": 25.0, "buy_events": 2, "buy_avg10": 0.0, "buy_win10": 50.0, "sell_events": 1, "sell_avoid_win10": 0.0}, "d180": {"purity": 30.0}}
        bad_fb = {"sig_stocks_30d": 65, "high_purity_cnt_30d": 2, "high_purity_share_30d": 3.1}
        g_yellow = grade_registered_broker(meta, churn_db, bad_fb, None, prev_streak=0)
        self.assertEqual(g_yellow["action"], "YELLOW_CARD")
        self.assertEqual(g_yellow["streak"], 1)

        # Dual-confirmed churn collapse 2nd consecutive month -> DEMOTE (streak 1 -> 2)
        g_demote = grade_registered_broker(meta, churn_db, bad_fb, None, prev_streak=1)
        self.assertEqual(g_demote["action"], "DEMOTE")
        self.assertEqual(g_demote["streak"], 2)

        # Mega-retail branch with strong DB 60D edge (>=55% win rate) -> KEEP (offsets noise)
        retail_edge_db = {"d60": {"active_days": 30, "purity": 28.0, "buy_events": 4, "buy_avg10": 3.5, "buy_win10": 75.0, "sell_events": 0}, "d180": {"purity": 30.0}}
        g_retail = grade_registered_broker(meta, retail_edge_db, bad_fb, None, prev_streak=0)
        self.assertEqual(g_retail["action"], "KEEP")
        self.assertIn("散戶混合大點，靠波段勝率抵銷雜訊", g_retail["reasons"])

        # Bad DB 60D buy events offset by strong sell-avoidance -> KEEP
        offset_db = {
            "d60": {
                "active_days": 12,
                "purity": 65.0,
                "buy_events": 4,
                "buy_avg10": -3.5,
                "buy_win10": 25.0,
                "sell_events": 3,
                "sell_avoid_win10": 66.7,
            },
            "d180": {"purity": 65.0},
        }
        g_offset = grade_registered_broker(meta, offset_db, None, None, prev_streak=0)
        self.assertEqual(g_offset["action"], "KEEP")

    def test_streak_state_idempotent_same_month(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "calibration_state.json"
            save_streak_state(sp, "202612", {"A": 0}, {"A": 1})
            # Re-running same month restores prev_streaks (0), NOT 1
            self.assertEqual(load_streak_state(sp, "202612"), {"A": 0})
            # Moving to next month uses persisted streaks (1)
            self.assertEqual(load_streak_state(sp, "202701"), {"A": 1})

    def test_evaluate_broker_from_ledger_lots_cooldown_and_lookahead(self) -> None:
        series = _make_ohlcv(start_idx_count=35, base_price=100.0, step=1.0)
        ohlcv = {"2330": series}
        # Two consecutive buy spikes within 5 days -> cooldown counts ONLY the first.
        # Add 3 normal small-net days so median(|net|) is realistic (10 lots -> thresh = 15 lots).
        rows = [
            {"stock_id": "2330", "trade_date": "2026-10-01", "buy_shares": 100.0, "sell_shares": 0.0, "net_shares": 100.0},
            {"stock_id": "2330", "trade_date": "2026-10-02", "buy_shares": 120.0, "sell_shares": 0.0, "net_shares": 120.0},
            {"stock_id": "2330", "trade_date": "2026-10-03", "buy_shares": 10.0, "sell_shares": 10.0, "net_shares": 0.0},
            {"stock_id": "2330", "trade_date": "2026-10-04", "buy_shares": 10.0, "sell_shares": 0.0, "net_shares": 10.0},
            {"stock_id": "2330", "trade_date": "2026-10-05", "buy_shares": 10.0, "sell_shares": 0.0, "net_shares": 10.0},
            {"stock_id": "2330", "trade_date": "2026-10-06", "buy_shares": 10.0, "sell_shares": 0.0, "net_shares": 10.0},
        ]
        m = evaluate_broker_from_ledger(rows, ohlcv, anchor_date="2026-11-05", global_trade_dates=series["dates"])
        d60 = m["d60"]
        self.assertEqual(d60["active_days"], 6)
        self.assertEqual(d60["buy_events"], 1)  # cooldown merged days 1-2 & 4-6 inside 5D window
        # Signal on 2026-10-01 -> entry is T+1 Open (101.0), T+10 Close is idx 10 (110.5)
        expected_r10 = round((110.5 / 101.0 - 1.0) * 100.0, 1)
        self.assertEqual(d60["buy_avg10"], expected_r10)
        self.assertEqual(d60["buy_win10"], 100.0)
        # Purity avg of [100%, 100%, 0%, 100%, 100%, 100%] = 83.3%
        self.assertEqual(d60["purity"], 83.3)

    def test_forward_scoreboard_settled_dedup_and_cold_start(self) -> None:
        series = _make_ohlcv(start_idx_count=35, base_price=50.0, step=1.0)
        ohlcv = {"6223": series}
        with tempfile.TemporaryDirectory() as tmp:
            hdir = Path(tmp)
            # Day 1 pick
            (hdir / "elite_radar_20261001.json").write_text(
                json.dumps({
                    "trade_date": "2026-10-01",
                    "smallcap_buys": [{"sid": "6223", "name": "旺矽", "price": 50.5, "brokers": [{"name": "國泰-敦南"}]}],
                    "strike_1d_buys": [],
                    "sell_warnings": [],
                }),
                encoding="utf-8",
            )
            # Day 3 duplicate within 5 days -> deduplicated
            (hdir / "elite_radar_20261003.json").write_text(
                json.dumps({
                    "trade_date": "2026-10-03",
                    "smallcap_buys": [{"sid": "6223", "name": "旺矽", "price": 52.5, "brokers": [{"name": "國泰-敦南"}]}],
                    "strike_1d_buys": [],
                    "sell_warnings": [],
                }),
                encoding="utf-8",
            )
            sb = evaluate_forward_scoreboard(hdir, ohlcv, anchor_date="2026-10-25")
            self.assertEqual(sb["summary"]["snapshot_count"], 2)
            self.assertEqual(sb["summary"]["overall"]["tracked"], 1)
            p = sb["picks"][0]
            self.assertEqual(p["signal_date"], "2026-10-01")
            self.assertEqual(p["entry_price"], 51.0)  # T+1 Open
            self.assertEqual(p["status"], "已結算T+20")
            self.assertGreater(p["r10"], 0)
            self.assertEqual(sb["broker_attribution"]["國泰-敦南"]["settled_t10"], 1)

            # Cold-start: anchor == signal_date -> 待結算
            sb_cold = evaluate_forward_scoreboard(hdir, ohlcv, anchor_date="2026-10-01")
            self.assertEqual(sb_cold["picks"][0]["status"], "待結算")
            self.assertIsNone(sb_cold["picks"][0]["r10"])

    def test_portal_builder_includes_calibration_link(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "watchlist.txt").write_text("9933 中鼎\n", encoding="utf-8")
            er_dir = root / "reports" / "elite_radar"
            cal_dir = er_dir / "calibration"
            cal_dir.mkdir(parents=True, exist_ok=True)
            (er_dir / "elite_broker_daily_20261221.html").write_text("<html></html>", encoding="utf-8")
            (cal_dir / "calibration_202612.html").write_text("<html></html>", encoding="utf-8")

            html_out = build_portal_html(root)
            self.assertIn("reports/elite_radar/calibration/calibration_202612.html", html_out)
            self.assertIn("月度校準 (2026-12)", html_out)

    def test_derive_action_advice_rules(self) -> None:
        # Near cost + resonance + clean CB -> strong_buy
        lbl, tone, _ = derive_action_advice(
            {"cb_tone": "clean", "broker_count": 2, "purity": 70.0, "net_wan": 5000, "cost_gap_pct": 0.2, "sell_conflict_wan": 0},
            is_buy=True,
        )
        self.assertEqual(tone, "strong_buy")
        self.assertIn("建議買入", lbl)

        # Chasing >+4% above cost -> buy_dip
        lbl, tone, _ = derive_action_advice(
            {"cb_tone": "clean", "broker_count": 3, "purity": 72.0, "net_wan": 8000, "cost_gap_pct": 7.5, "sell_conflict_wan": 0},
            is_buy=True,
        )
        self.assertEqual(tone, "buy_dip")
        self.assertIn("拉回低接", lbl)

        # Deep-OTM new CB overrides strong buy -> avoid
        _, tone, _ = derive_action_advice(
            {"cb_tone": "danger", "broker_count": 6, "purity": 80.0, "net_wan": 30000, "cost_gap_pct": -1.0, "sell_conflict_wan": 0},
            is_buy=True,
        )
        self.assertEqual(tone, "avoid")

        # Large internal buy/sell conflict -> neutral
        _, tone, _ = derive_action_advice(
            {"cb_tone": "bull", "broker_count": 2, "purity": 70.0, "net_wan": 19800, "cost_gap_pct": -0.3, "sell_conflict_wan": -28000},
            is_buy=True,
        )
        self.assertEqual(tone, "neutral")

        # Sell side: above sell avg (unknown MA20 -> backward-compatible strong_sell)
        lbl, tone, reason = derive_action_advice(
            {"cb_tone": "clean", "broker_count": 4, "purity": 65.0, "net_wan": -12000, "cost_gap_pct": 2.4, "buy_conflict_wan": 0},
            is_buy=False,
        )
        self.assertEqual(tone, "strong_sell")
        self.assertIn("建議賣出", lbl)
        self.assertIn("高於賣均", reason)

        # Sell side: still above 20MA (no CB warn) -> sell_warn (watch for rotation)
        lbl, tone, reason = derive_action_advice(
            {"cb_tone": "clean", "broker_count": 4, "purity": 65.0, "net_wan": -12000, "cost_gap_pct": 2.4, "buy_conflict_wan": 0, "ma20": 215.5, "above_ma20": True},
            is_buy=False,
        )
        self.assertEqual(tone, "sell_warn")
        self.assertIn("守20MA", lbl)
        self.assertIn("215.5", reason)

        # Sell side: broke below 20MA -> strong_sell with breakdown confirmation
        lbl, tone, reason = derive_action_advice(
            {"cb_tone": "clean", "broker_count": 4, "purity": 65.0, "net_wan": -12000, "cost_gap_pct": -1.5, "buy_conflict_wan": 0, "ma20": 220.0, "above_ma20": False},
            is_buy=False,
        )
        self.assertEqual(tone, "strong_sell")
        self.assertIn("已破月線", reason)
        self.assertIn("220.0", reason)

    def test_aggregate_signals_vwap_cost_outlier_and_conflict(self) -> None:
        master = {
            "2404": {"sid": "2404", "name": "漢唐", "mkt": "市", "cap_yi": 19.1, "price": 900.0, "vol_lots": 1000, "cbs": []},
            "3491": {"sid": "3491", "name": "昇達科", "mkt": "櫃", "cap_yi": 6.9, "price": 1600.0, "vol_lots": 500, "cbs": []},
        }
        rows_map = {
            "永豐金-信義": [
                # buy_wan=2700 -> 27000千 / 30張 = 900.0元 (exact)
                {"sid": "2404", "buy_wan": 2700.0, "sell_wan": 0.0, "net_wan": 2700.0, "buy_purity": 100.0, "sell_purity": 0.0, "buy_lots": 30.0, "sell_lots": 0.0, "buy_cost": 900.0, "sell_cost": None},
                # 3491 conflict buy
                {"sid": "3491", "buy_wan": 8000.0, "sell_wan": 0.0, "net_wan": 8000.0, "buy_purity": 100.0, "sell_purity": 0.0, "buy_lots": 50.0, "sell_lots": 0.0, "buy_cost": 1600.0, "sell_cost": None},
            ],
            "永豐金-匯立": [
                # buy_wan=1760 -> 17600千 / 20張 = 880.0元 -> blended (27000+17600)/(30+20) = 892.0元
                {"sid": "2404", "buy_wan": 1760.0, "sell_wan": 0.0, "net_wan": 1760.0, "buy_purity": 100.0, "sell_purity": 0.0, "buy_lots": 20.0, "sell_lots": 0.0, "buy_cost": 880.0, "sell_cost": None},
                # 3491 conflict sell with bogus outlier cost (300元 vs price 1600元 -> ignored)
                {"sid": "3491", "buy_wan": 0.0, "sell_wan": 6000.0, "net_wan": -6000.0, "buy_purity": 0.0, "sell_purity": 100.0, "buy_lots": 0.0, "sell_lots": 200.0, "buy_cost": None, "sell_cost": 300.0},
            ],
        }
        small_buys, _, sells = aggregate_signals(rows_map, master, {"2404"})
        b2404 = [x for x in small_buys if x["sid"] == "2404"][0]
        self.assertEqual(b2404["avg_cost"], 892.0)
        self.assertEqual(b2404["cost_source"], "實測")
        self.assertEqual(b2404["cost_gap_pct"], 0.9)
        self.assertEqual(b2404["action_tone"], "strong_buy")

        b3491 = [x for x in small_buys if x["sid"] == "3491"][0]
        self.assertEqual(b3491["sell_conflict_wan"], -6000.0)
        self.assertEqual(b3491["action_tone"], "neutral")

        s3491 = [x for x in sells if x["sid"] == "3491"][0]
        self.assertIsNone(s3491["avg_cost"])  # outlier filtered out
        self.assertEqual(s3491["buy_conflict_wan"], 8000.0)
        self.assertEqual(s3491["action_tone"], "neutral")

    def test_evaluate_tdcc_protection_and_advice_integration(self) -> None:
        # Empty / 1-week fallback
        self.assertFalse(evaluate_tdcc_protection([])["available"])
        self.assertEqual(evaluate_tdcc_protection([{"week_date": "2026-12-18"}])["tdcc_tone"], "unknown")

        def _mk_hist(o200_vals, u10_vals, u10_cnt_vals):
            return [
                {
                    "week_date": f"2026-09-{i+1:02d}",
                    "over_200_ratio": o200_vals[i],
                    "under_10_ratio": u10_vals[i],
                    "over_200_count": 100 + i,
                    "under_10_count": u10_cnt_vals[i],
                }
                for i in range(len(o200_vals))
            ]

        # 1. SOLID (9933/2618 benchmark): major at 100% 26W high, retail headcount at 0% low & still dropping
        solid_h = _mk_hist(
            [66 + i * 0.6 for i in range(14)],
            [12 - i * 0.2 for i in range(14)],
            [50000 - i * 400 for i in range(14)],
        )
        d_solid = evaluate_tdcc_protection(solid_h)
        self.assertEqual(d_solid["tdcc_tone"], "solid")
        self.assertEqual(d_solid["o200_pos"], 100.0)
        self.assertEqual(d_solid["u10_cnt_pos"], 0.0)

        # 2. RETAIL (6223 旺矽 benchmark): static major >55% (61.5%) & flat 4W (-0.2%),
        #    YET retail headcount surged to 94%+ high -> MUST be flagged as "retail", NOT locked!
        retail_h = _mk_hist(
            [62.3, 62.2, 62.1, 62.0, 61.9, 61.8, 61.7, 61.7, 61.7, 61.7, 61.6, 61.5, 61.5, 61.5],
            [10.0, 10.3, 10.6, 11.0, 11.3, 11.6, 11.9, 12.1, 12.2, 12.4, 12.5, 12.4, 12.4, 12.4],
            [46000, 49000, 52000, 56000, 60000, 64000, 68000, 72000, 76000, 78000, 79500, 80000, 80500, 81000],
        )
        d_retail = evaluate_tdcc_protection(retail_h)
        self.assertEqual(d_retail["tdcc_tone"], "retail")

        # 3. TURNING: major recovering (4W >=+0.5%, 12W >=0), retail headcount reversing down (4W <=-1.5%),
        #    not yet at fortress percentile (major started high, dipped at idx 1, now bouncing)
        turn_h = _mk_hist(
            [56.0, 49.0, 49.2, 49.4, 49.5, 49.6, 49.8, 50.0, 50.1, 50.2, 50.4, 50.6, 50.8, 51.0],
            [20.0, 22.5, 22.3, 22.1, 22.0, 21.8, 21.6, 21.5, 21.2, 21.0, 20.8, 20.6, 20.4, 20.2],
            [30000, 36000, 35800, 35500, 35200, 35000, 34800, 34500, 34000, 33800, 33400, 33000, 32600, 32000],
        )
        d_turn = evaluate_tdcc_protection(turn_h)
        self.assertEqual(d_turn["tdcc_tone"], "turning")

        # 4. NEUTRAL: mid-range major pos, retail count bounced in last 4W (3653-like)
        neutral_h = _mk_hist(
            [76.0, 77.0, 79.0, 78.5, 78.2, 78.0, 78.1, 78.0, 77.9, 77.8, 78.0, 78.0, 78.1, 78.1],
            [6.0, 5.8, 5.5, 5.3, 5.2, 5.1, 5.1, 5.2, 5.2, 5.1, 5.1, 5.2, 5.2, 5.2],
            [52000, 48000, 44000, 40000, 36000, 34000, 34500, 35000, 35500, 36000, 36500, 37500, 38500, 39000],
        )
        d_neutral = evaluate_tdcc_protection(neutral_h)
        self.assertEqual(d_neutral["tdcc_tone"], "neutral")

        # TDCC retail downgrades strong_buy -> watch
        _, tone, reason = derive_action_advice(
            {"cb_tone": "clean", "tdcc_tone": "retail", "broker_count": 3, "purity": 75.0, "net_wan": 8000, "cost_gap_pct": -0.5, "sell_conflict_wan": 0},
            is_buy=True,
        )
        self.assertEqual(tone, "watch")
        self.assertIn("浮額重", reason)

        # TDCC solid highlights fortress chip protection in strong_buy
        _, tone, reason = derive_action_advice(
            {"cb_tone": "clean", "tdcc_tone": "solid", "broker_count": 3, "purity": 75.0, "net_wan": 8000, "cost_gap_pct": -0.5, "sell_conflict_wan": 0},
            is_buy=True,
        )
        self.assertEqual(tone, "strong_buy")
        self.assertIn("鐵板籌碼保護", reason)

        # Conflict reason prints exact opposing net amount
        _, tone, reason = derive_action_advice(
            {"cb_tone": "clean", "broker_count": 2, "purity": 65.0, "net_wan": -3800, "buy_conflict_wan": 18500},
            is_buy=False,
        )
        self.assertEqual(tone, "neutral")
        self.assertIn("+1.85億", reason)

    def test_screener_v2_tdcc_demotes_crowded_retail_and_adds_capital(self) -> None:
        from src.screener import screen_potential_stocks

        # 65 trading days rising gently above rising 20MA/60MA with vol_ratio >= 1.2
        dates = pd.bdate_range("2026-09-01", periods=65)
        closes = [100.0 + i * 0.12 for i in range(65)]
        vols = [1_000_000] * 60 + [1_500_000] * 5
        df_px = pd.DataFrame({"Open": closes, "High": closes, "Low": closes, "Close": closes, "Volume": vols}, index=dates)

        # Fortress stock (9933-style): 26W major rising to 100%, retail headcount dropping to 0%
        solid_hist = [
            {
                "week_date": f"2026-09-{i+1:02d}",
                "over_200_ratio": 60.0 + i * 0.4,
                "under_10_ratio": 18.0 - i * 0.2,
                "over_200_count": 100 + i,
                "under_10_count": 50000 - i * 500,
            }
            for i in range(14)
        ]
        # Crowded retail stock (6223-style): 4W major slightly up & retail% slightly down,
        # YET 12W retail headcount surged +50% and sits at 100% 26W high -> must demote to watch!
        crowded_hist = [
            {
                "week_date": f"2026-09-{i+1:02d}",
                "over_200_ratio": 62.0 if i < 10 else 62.0 + (i - 9) * 0.25,
                "under_10_ratio": 12.0 if i < 10 else 12.0 - (i - 9) * 0.15,
                "over_200_count": 80,
                "under_10_count": 40000 + i * 1600,
            }
            for i in range(14)
        ]

        class _FakeDB:
            def get_tdcc_weekly_history(self, sid, limit=28):
                return solid_hist if sid == "9933" else crowded_hist

        universe = {
            "9933": {"stock_name": "中鼎", "etfs": [{"code": "00944", "weight": 2.0}]},
            "6223": {"stock_name": "旺矽", "etfs": [{"code": "00733", "weight": 2.0}]},
        }
        with patch("src.screener.fetch_day_trading_ratio", return_value=None):
            strict, watch = screen_potential_stocks(
                _FakeDB(),
                universe,
                {"9933": df_px, "6223": df_px},
                cap_map={"9933": 96.2, "6223": 9.8},
            )
        self.assertEqual([x["stock_id"] for x in strict], ["9933"])
        self.assertEqual(strict[0]["cap_yi"], 96.2)
        self.assertEqual(strict[0]["tdcc_tone"], "solid")
        self.assertEqual([x["stock_id"] for x in watch], ["6223"])
        self.assertEqual(watch[0]["cap_yi"], 9.8)
        self.assertEqual(watch[0]["tdcc_tone"], "retail")

    def test_reporter_dispersion_banner_uses_v2_26w_not_1w_headfake(self) -> None:
        from src.reporter import ChipReporter

        rg = ChipReporter.__new__(ChipReporter)
        # 1-week looks bullish (+0.4% major, -0.3% retail%),
        # BUT 26W retail headcount surged from 40k -> 80k (100% high!) -> must show 🚨 warning!
        disp = {
            "date": "2026-12-18",
            "over_200_ratio": 61.5,
            "over_200_diff": 0.4,
            "over_200_count": 71,
            "over_200_count_diff": 1,
            "avg_shares_over_200": 800.0,
            "under_10_ratio": 12.4,
            "under_10_diff": -0.3,
            "under_10_count": 80000,
            "under_10_count_diff": -200,
            "avg_shares_under_10": 0.5,
            "trend_chart": {
                "dates": [f"2026-09-{i+1:02d}" for i in range(14)],
                "over_200_pct": [62.5 - i * 0.1 for i in range(13)] + [61.5],
                "under_10_pct": [10.0 + i * 0.2 for i in range(13)] + [12.4],
                "prices": [100 + i for i in range(14)],
                "over_200_cnt": [75] * 14,
                "under_10_cnt": [40000 + i * 3100 for i in range(14)],
            },
        }
        html_sec = rg._build_dispersion_section("6223", disp)
        self.assertIn("警訊！高檔散戶套牢", html_sec)
        self.assertNotIn("籌碼極度沉澱", html_sec)

    def test_apply_mis_to_twii_overrides_stale_yahoo_prev_close(self) -> None:
        tz = datetime.timezone(datetime.timedelta(hours=8))
        now_tw = datetime.datetime(2026, 12, 22, 9, 48, tzinfo=tz)

        # Reproduce 2026-12-22 bug: Yahoo missed 12/21 bar and fell back to 12/18 close (38437.38)
        stale_twii = {
            "symbol": "^TWII",
            "price": 39124.0,
            "prev_close": 38437.38,
            "trade_date": "2026-12-22",
            "trade_time": "09:29",
        }
        mis_t00 = {
            "date": "20261222",
            "time": "09:48:00",
            "z": 39412.98,
            "y": 39520.69,
            "o": 39224.14,
            "h": 39500.0,
            "l": 39100.0,
        }
        res = apply_mis_to_twii(stale_twii, mis_t00, now_tw, "intraday")
        self.assertEqual(res["price"], 39412.98)
        self.assertEqual(res["prev_close"], 39520.69)
        self.assertLess(res["price"] - res["prev_close"], 0)
        self.assertEqual(res["trade_time"], "09:48")

        # Intraday fallback when Yahoo twii is None
        res_none = apply_mis_to_twii(None, mis_t00, now_tw, "intraday")
        self.assertEqual(res_none["price"], 39412.98)
        self.assertEqual(res_none["prev_close"], 39520.69)
        self.assertEqual(res_none["trade_date"], "2026-12-22")

        # Premarket case: Yahoo dropped yesterday close (stuck at 2026-12-18 38437.38) while MIS y=39520.69
        stale_pre = {
            "symbol": "^TWII",
            "price": 38437.38,
            "prev_close": 38267.23,
            "trade_date": "2026-12-18",
            "trade_time": "13:30",
        }
        res_pre = apply_mis_to_twii(stale_pre, mis_t00, now_tw, "premarket")
        self.assertEqual(res_pre["price"], 39520.69)
        self.assertEqual(res_pre["prev_close"], 38437.38)

    def test_intraday_3tier_quote_handles_mis_dash_and_recomputes_ma(self) -> None:
        tz = datetime.timezone(datetime.timedelta(hours=8))
        now_tw = datetime.datetime(2026, 12, 22, 10, 30, tzinfo=tz)
        hist = [
            ("2026-12-16", 53.0),
            ("2026-12-17", 55.4),
            ("2026-12-18", 56.9),
            ("2026-12-21", 59.7),
            ("2026-12-22", 59.8),
        ]
        yf_delayed = {
            "symbol": "9933.TW",
            "price": 59.8,
            "prev_close": 59.7,
            "open": 59.3,
            "high": 59.9,
            "low": 59.3,
            "volume_lots": 1000,
            "ma5": 56.96,
            "ma20": 56.96,
            "ma60": 56.96,
            "trade_date": "2026-12-22",
            "trade_time": "10:10",
            "_hist_bars": hist,
        }
        mis_dash = {
            "date": "20261222",
            "time": "10:30:05",
            "z": None,
            "o": 59.3,
            "h": 59.9,
            "l": 58.8,
            "y": 59.7,
            "b1": 59.2,
            "a1": 59.4,
            "v": 2101,
        }
        cnyes_live = {
            "date": "2026-12-22",
            "time": "10:29",
            "price": 59.4,
            "prev_close": 59.7,
            "high": 59.9,
            "low": 58.8,
            "volume_lots": 2102,
        }

        # Tier 1: MIS z is '-', cnyes takes over cleanly & recomputes MA5 using 59.4 (not 59.8)
        r1 = apply_realtime_quote_to_stock(yf_delayed, cnyes_live, mis_dash, now_tw, "intraday")
        self.assertEqual(r1["price"], 59.4)
        self.assertEqual(r1["prev_close"], 59.7)
        self.assertEqual(r1["open"], 59.3)
        self.assertEqual(r1["volume_lots"], 2102)
        self.assertEqual(r1["quote_source"], "cnyes")
        self.assertFalse(r1["is_stale"])
        self.assertEqual(r1["ma5"], round((53.0 + 55.4 + 56.9 + 59.7 + 59.4) / 5.0, 2))

        # Tier 2: cnyes unavailable & MIS z is '-' -> uses MIS best bid (59.2), NOT delayed Yahoo (59.8)
        r2 = apply_realtime_quote_to_stock(yf_delayed, None, mis_dash, now_tw, "intraday")
        self.assertEqual(r2["price"], 59.2)
        self.assertEqual(r2["quote_source"], "mis_orderbook")
        self.assertTrue(r2["is_orderbook_quote"])
        self.assertFalse(r2["is_stale"])

        # Tier 3: both live sources down -> flags is_stale=True
        r3 = apply_realtime_quote_to_stock(yf_delayed, None, None, now_tw, "intraday")
        self.assertTrue(r3["is_stale"])
        self.assertEqual(r3["quote_source"], "yahoo_delayed")

        # Fallback insight truncation keeps stop-loss price "58.5" intact (no mid-number chop)
        row = {
            **r1,
            "stock_id": "9933",
            "name": "中鼎",
            "role": "hold",
            "note": "已先出14張@59.5；剩6張趁60.8~62.5分批收割，跌破58.5全清",
        }
        fb = build_fallback_card_insights(now_tw, "intraday", None, [row], [], [])
        self.assertIn("58.5", fb["stocks"]["9933"]["action"])

    def test_p0_screener_broker_enrichment_and_market_regime_fail_closed(self) -> None:
        from src.screener import enrich_top_candidates_with_brokers, evaluate_market_regime, screen_floor_rebound_alerts

        # 1) Market regime fails closed when 0050 data missing
        mr = evaluate_market_regime(None)
        self.assertFalse(mr["is_bull"])
        self.assertFalse(mr["available"])

        # 2) enrich_top_candidates_with_brokers works with 3-arg fetch_historical_range_brokers + list backtest
        class _ListBTDB:
            def get_smart_broker_backtest(self, sid):
                return [{"broker_name": "凱基-台中", "role_type": "BOTTOM_BUYER", "buy_win_rate": 78.0, "wave_inventory": {"harvest_alert": True}}]
            def get_tdcc_weekly_history(self, sid, limit=12):
                return [
                    {"week_date": "2026-11-06", "over_200_ratio": 40.0, "under_10_ratio": 30.0},
                    {"week_date": "2026-11-13", "over_200_ratio": 40.5, "under_10_ratio": 29.6},
                    {"week_date": "2026-11-20", "over_200_ratio": 41.0, "under_10_ratio": 29.2},
                    {"week_date": "2026-11-27", "over_200_ratio": 41.5, "under_10_ratio": 28.8},
                    {"week_date": "2026-12-04", "over_200_ratio": 42.1, "under_10_ratio": 28.2},
                ]

        fake_brokers = {
            "top_buyers": [
                {"broker_name": "元大-竹科", "buy_shares": 100, "sell_shares": 5, "net_shares": 95},
            ],
            "top_sellers": [],
        }
        cands = [{"stock_id": "2330", "stock_name": "台積電", "price": 100.0, "score": 60.0}]
        with patch("src.screener.fetch_historical_range_brokers", return_value=fake_brokers) as mock_fb, \
             patch("src.screener.fetch_active_cb_map", return_value={}), \
             patch("src.screener.get_company_city", return_value="新竹"):
            out = enrich_top_candidates_with_brokers(_ListBTDB(), cands, top_n=1)
        self.assertEqual(mock_fb.call_count, 1)
        self.assertEqual(len(mock_fb.call_args.args), 3)  # (sid, start_date, end_date)
        tags = out[0]["stage2_tags"]
        self.assertIn("🆕純囤貨", tags)
        self.assertIn("🎯買底神手", tags)
        self.assertIn("🚨高檔收割警戒", tags)

        # 3) screen_floor_rebound_alerts accepts list return from get_smart_broker_backtest
        idx = pd.bdate_range("2026-08-01", periods=70)
        closes = [100.0] * 60 + [85.0 - i * 0.3 for i in range(10)]
        df_floor = pd.DataFrame({"Close": closes, "Volume": [800_000.0] * 70}, index=idx)
        alerts = screen_floor_rebound_alerts(_ListBTDB(), {"9999": {"stock_name": "地板測試", "etfs": []}}, {"9999": df_floor})
        self.assertEqual(len(alerts), 1)
        self.assertIn("凱基-台中(78%)", alerts[0]["bottom_masters"])

    def test_p0_nuxt_etf_parser_resolves_dedup_weights(self) -> None:
        from src.etf_pool import _parse_nuxt_etf_holdings

        # Simulate Nuxt 3 devalue flat array where two stocks share weight=0.2 (index 1)
        arr = [
            "root",
            0.2,
            "stock",
            "future",
            "3045", "台灣大",
            "4904", "遠傳",
            "TX:2027", "台指期",
            "0050", "sector",
            {"code": 4, "name": 5, "weight": 1, "assetType": 2},
            {"code": 6, "name": 7, "weight": 1, "assetType": 2},
            {"code": 8, "name": 9, "weight": 1, "assetType": 3},
            {"code": 10, "name": 11, "weight": 1, "assetType": 2},
        ]
        html_doc = f'<script type="application/json" id="__NUXT_DATA__">{json.dumps(arr, ensure_ascii=False)}</script>'
        parsed = _parse_nuxt_etf_holdings(html_doc)
        self.assertEqual([x["stock_id"] for x in parsed], ["3045", "4904"])
        self.assertEqual([x["weight"] for x in parsed], [0.2, 0.2])

    def test_p0_ctci_radar_cb_warn_blocks_green(self) -> None:
        from run_ctci_postmarket_radar import evaluate_ctci_radar

        v = evaluate_ctci_radar(
            price_info={"ma60": 50.0},
            margin_info={"margin_diff": -900, "margin_diff_3d": -1600, "short_repay_today": 250, "short_repay_5d": 800},
            cb_ctx={},
            broker_moves={"富邦-基隆": 500},
        )
        self.assertEqual(v["signal_level"], "red")
        self.assertIn("過熱警戒", v["verdict_label"])
        self.assertIn("券償", v["action_hint"])

    def test_p0_cb_lockup_and_adjusted_conv_guard(self) -> None:
        from src.cb_tracker import evaluate_cb_context

        # Locked CB -> lockup (NOT arbitrage_pressure even if deep ITM)
        locked_map = {
            "2316": [{
                "bond_code": "23161", "short_name": "楠梓電一",
                "issue_yi": 35.0, "outstanding_yi": 35.0, "remaining_ratio": 100.0,
                "init_conv_price": 50.0, "effective_conv_price": 50.0,
                "is_locked": True, "conv_start_date": "2027-01-22", "put_date": "2028-10-22",
            }]
        }
        r_lock = evaluate_cb_context("2316", current_price=80.0, cb_map=locked_map)
        self.assertEqual(r_lock["status_code"], "lockup")

        # 9933-style partially converted CB (rem=68.3%, init=51.8, adj=43.6) at price=55.0 -> arbitrage_pressure, NOT put_catalyst
        adj_map = {
            "9933": [{
                "bond_code": "99332", "short_name": "中鼎二",
                "issue_yi": 60.0, "outstanding_yi": 41.0, "remaining_ratio": 68.3,
                "init_conv_price": 51.8, "effective_conv_price": 43.6,
                "is_locked": False, "conv_start_date": "2024-10-24", "put_date": "2027-07-23",
            }]
        }
        r_arb = evaluate_cb_context("9933", current_price=55.0, margin_data={"short_repay_5d": 10}, cb_map=adj_map)
        self.assertEqual(r_arb["status_code"], "arbitrage_pressure")

    def test_p0_signals_aliases_and_custom_broker_5d_sell_preserved(self) -> None:
        from src.signals import merge_thresholds
        from src.custom_broker_watch import evaluate_custom_broker_alerts

        th = merge_thresholds({
            "inst_strong_net_min": 300,
            "inst_strong_vol_pct": 0.05,
            "margin_notable_min": 80,
            "margin_notable_vol_pct": 0.02,
            "day_trader_ratio_min": 3.0,
        })
        self.assertEqual(th["inst_min_lots"], 300.0)
        self.assertEqual(th["inst_vol_pct"], 5.0)
        self.assertEqual(th["margin_min_lots"], 80.0)
        self.assertEqual(th["margin_vol_pct"], 2.0)
        self.assertEqual(th["day_trader_ratio"], 3.0)
        self.assertEqual(th["ignition_day_trader_ratio"], 15.0)

        # Sell-top broker with empty on_buy_action: 5D -1300 + 1D +200 MUST still trigger 5D danger alert!
        reg = {
            "9933": {
                "dna_label": "test",
                "summary_rule": "test",
                "brokers": [{
                    "broker_name": "華南永昌-彰化",
                    "min_1d_lots": 100,
                    "min_5d_lots": 300,
                    "on_buy_action": "",
                    "on_sell_action": "高檔倒貨警戒",
                    "on_sell_tone": "danger",
                }],
            }
        }
        win_m = {
            1: {"top_buyers": [{"broker_name": "華南永昌-彰化", "net_shares": 200}], "top_sellers": []},
            5: {"top_buyers": [], "top_sellers": [{"broker_name": "華南永昌-彰化", "net_shares": 1300}]},
        }
        res = evaluate_custom_broker_alerts("9933", windows_metrics=win_m, registry=reg)
        self.assertEqual(len(res["alerts"]), 1)
        self.assertEqual(res["alerts"][0]["direction"], "SELL")
        self.assertEqual(res["alerts"][0]["tone"], "danger")

    def test_p0_elite_radar_no_unenriched_leapfrog(self) -> None:
        from run_elite_broker_radar import apply_tdcc_to_items

        items = [
            {"sid": "1111", "score": 120.0, "net_wan": 5000.0, "cb_tone": "clean", "broker_count": 2, "purity": 70.0},
            {"sid": "2222", "score": 110.0, "net_wan": 4000.0, "cb_tone": "clean", "broker_count": 2, "purity": 70.0},
        ]
        tdcc_map = {
            "1111": {
                "available": True, "tdcc_label": "⚠️ 散戶浮額重", "tdcc_tone": "retail",
                "tdcc_week": "2026-12-18", "o200_ratio": 55.0, "o200_4w": -1.0,
                "o200_12w": -2.0, "o200_26w": -3.0, "o200_pos": 20.0,
                "u10_ratio": 25.0, "u10_4w": 1.0, "u10_cnt_pos": 95.0,
                "u10_cnt_4w_pct": 5.0, "u10_cnt_12w_pct": 12.0, "u10_cnt_26w_pct": 25.0,
            }
        }
        apply_tdcc_to_items(items, tdcc_map, is_buy=True, resort=True)
        # 1111 drops to 95.0, yet unenriched 2222 (110.0, unknown) MUST NOT leapfrog ahead of it
        self.assertEqual(items[0]["sid"], "1111")
        self.assertEqual(items[1]["sid"], "2222")

    def test_p1_portal_excludes_elite_radar_fake_stock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "watchlist.txt").write_text("9933 中鼎\n", encoding="utf-8")
            cal_dir = root / "reports" / "elite_radar" / "calibration"
            cal_dir.mkdir(parents=True, exist_ok=True)
            (cal_dir / "calibration_202612.html").write_text("<html></html>", encoding="utf-8")
            (root / "reports" / "elite_radar" / "elite_broker_daily_20261221.html").write_text("<html></html>", encoding="utf-8")
            html_out = build_portal_html(root)
            self.assertNotIn('data-stock="elite_radar', html_out)
            self.assertNotIn('<span class="sid">elite_radar</span>', html_out)

    def test_p1_reporter_news_schema_and_no_missing_fabrication(self) -> None:
        from src.reporter import ChipReporter

        rg = ChipReporter.__new__(ChipReporter)
        news_items = [
            {
                "title": "外資大買台股創高",
                "source": "鉅亨網",
                "pub_date": "2026-12-22 09:00",
                "url": "https://news.cnyes.com/1",
                "scope": "🌐 台股總經",
                "sentiment": "🔥 利多催化",
                "sentiment_tone": "bull",
                "score": 95.0,
            }
        ]
        sec = rg._build_news_section(news_items, {"tone": "bull", "label": "共振", "desc": "同步偏多"}, mode="daily")
        self.assertIn("news-badge-macro", sec)
        self.assertIn("news-badge-bull", sec)
        self.assertIn("news-res-bull", sec)
        self.assertIn("🌐 台股總經", sec)

        # Missing TDCC & POC must NOT fabricate bullish lockup or stop-loss 0.0
        md = rg._generate_fallback_markdown(
            {
                "stock_id": "9999",
                "stock_name": "測試股",
                "trade_date": "2026-12-21",
                "reference_price": 100.0,
                "dispersion_summary": {},
                "volume_profile": {},
                "windows_metrics": {},
                "smart_brokers": {},
                "technical_signals": {"ma20": 95.0},
            },
            mode="weekly",
        )
        self.assertNotIn("大戶籌碼持續集中", md)
        self.assertNotIn("**0.0 元**", md)
        self.assertIn("資料暫缺", md)

    def test_p1_line_flex_skips_fallback_on_429_and_401(self) -> None:
        from unittest.mock import MagicMock
        from src.line_notifier import send_line_flex

        for code in (401, 429):
            mock_resp = MagicMock(status_code=code, text="error")
            with patch("src.line_notifier.requests.post", return_value=mock_resp) as mock_post:
                res = send_line_flex("alt", {"type": "bubble"}, fallback_text="fb", token="t", user_id="u")
                self.assertFalse(res["ok"])
                self.assertEqual(res["status_code"], code)
                self.assertEqual(mock_post.call_count, 1)  # NO blind fallback push!

    def test_p1_ctci_media_catches_sector_and_spaced_headlines(self) -> None:
        from unittest.mock import MagicMock
        from run_intraday_line import fetch_ctci_media_radar

        rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss><channel>
          <item><title>公共工程旺營造廠案量新高- 日報 - 工商時報</title><pubDate>Tue, 22 Dec 2026 03:00:00 +0800</pubDate></item>
          <item><title>《上市公司最具軋空條件個股2-1》美國50、中華電、中 鼎 - 富聯網</title><pubDate>Tue, 22 Dec 2026 07:36:00 +0800</pubDate></item>
        </channel></rss>""".encode("utf-8")
        mock_r = MagicMock(status_code=200, content=rss_xml)
        now_tw = datetime.datetime(2026, 12, 22, 10, 30, tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
        with patch("run_intraday_line.requests.get", return_value=mock_r):
            res = fetch_ctci_media_radar(now_tw)
        self.assertTrue(res["has_bullish"])
        self.assertEqual(res["all_fresh_count"], 2)
        self.assertTrue(any("族群點名" in h and "公共工程旺" in h for h in res["bullish_headlines"]))

    def test_p1_cnyes_open_field_19_used_when_mis_missing(self) -> None:
        tz = datetime.timezone(datetime.timedelta(hours=8))
        now_tw = datetime.datetime(2026, 12, 22, 10, 30, tzinfo=tz)
        yf_d = {"symbol": "9933.TW", "price": 59.0, "prev_close": 59.7, "open": 56.8, "trade_date": "2026-12-21", "_hist_bars": []}
        cnyes_q = {"date": "2026-12-22", "time": "10:30", "price": 59.4, "prev_close": 59.7, "open": 59.3, "high": 59.9, "low": 58.8, "volume_lots": 2100}
        res = apply_realtime_quote_to_stock(yf_d, cnyes_q, None, now_tw, "intraday")
        self.assertEqual(res["open"], 59.3)
        self.assertEqual(res["price"], 59.4)

    def test_moneydj_ranking_noise_filter(self) -> None:
        from unittest.mock import MagicMock
        from src.collector import _is_noise_news_title
        from run_intraday_line import fetch_ctci_media_radar

        for noisy in (
            "12/21上市融資增加排行前20名 - MoneyDJ理財網",
            "12/21上市近二日券資比前20名排行",
            "12/22上櫃投信買超排行前15名",
            "中鼎(9933) 單一券商歷史明細",
            "Fitell Corporation - 查詢",
        ):
            self.assertTrue(_is_noise_news_title(noisy), f"Expected noise filtered: {noisy}")

        self.assertFalse(_is_noise_news_title("[族群點名] 公共工程旺營造廠案量新高- 日報"))

        rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss><channel>
          <item><title>12/21上市融資增加排行前20名 - MoneyDJ理財網</title><pubDate>Tue, 22 Dec 2026 07:00:00 +0800</pubDate></item>
          <item><title>12/21上市近二日券資比前20名排行 - MoneyDJ理財網</title><pubDate>Tue, 22 Dec 2026 07:05:00 +0800</pubDate></item>
          <item><title>公共工程旺營造廠案量新高- 日報 - 工商時報</title><pubDate>Tue, 22 Dec 2026 03:00:00 +0800</pubDate></item>
        </channel></rss>""".encode("utf-8")
        mock_r = MagicMock(status_code=200, content=rss_xml)
        now_tw = datetime.datetime(2026, 12, 22, 10, 30, tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
        with patch("run_intraday_line.requests.get", return_value=mock_r):
            res = fetch_ctci_media_radar(now_tw)
        self.assertEqual(res["all_fresh_count"], 1)
        self.assertTrue(res["has_bullish"])
        self.assertTrue(any("公共工程旺" in h for h in res["bullish_headlines"]))

    def test_p2_tdcc_zero_count_gap_and_detail_est_label(self) -> None:
        from src.db import ChipDatabase
        from src.screener import _needs_tdcc_backfill, sync_tdcc_history
        from src.stock_detail_page import generate_fubon_style_detail_page

        # 1) under_10_count == 0 in prior week must NOT distort percentile to 37%
        hist_zero = [
            {"week_date": f"2026-09-{i+1:02d}", "over_200_ratio": 60.0, "under_10_ratio": 18.0, "over_200_count": 100, "under_10_count": (0 if i == 1 else 20000 + i * 500)}
            for i in range(14)
        ]
        # Latest (i=13) = 26500; valid non-zero min = 20000, max = 26500 -> pos MUST be 100%, NOT ~24%
        d_zero = evaluate_tdcc_protection(hist_zero)
        self.assertEqual(d_zero["u10_cnt_pos"], 100.0)

        # 2) save_tdcc_weekly_batch protects positive counts & exact "cnt" tiers_json;
        #    _needs_tdcc_backfill catches internal missing week (e.g. 2026-12-11)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = ChipDatabase(str(Path(tmp) / "test.db"))
            db.save_tdcc_weekly_batch([{
                "stock_id": "9933", "week_date": "2026-12-18",
                "over_200_ratio": 75.09, "under_10_ratio": 7.23,
                "over_200_count": 399, "under_10_count": 44759,
                "tiers_json": json.dumps({"pct": [1.0]*15, "cnt": [100]*15}),
            }])
            # Norway overwrite with 0 counts & no "cnt" key must NOT clobber exact data
            db.save_tdcc_weekly_batch([{
                "stock_id": "9933", "week_date": "2026-12-18",
                "over_200_ratio": 75.09, "under_10_ratio": 7.23,
                "over_200_count": 0, "under_10_count": 0,
                "tiers_json": json.dumps({"pct": [1.0]*15, "total_holders": 50521, "over_400_cnt": 250, "est": False}),
            }])
            row = db.get_tdcc_weekly_history("9933", limit=1)[0]
            self.assertEqual(row["over_200_count"], 399)
            self.assertEqual(row["under_10_count"], 44759)
            self.assertIn('"cnt":', row["tiers_json"])

            # Gap detection: 10 weeks present, missing 2026-12-11 internal week -> True
            h_gap = [{"week_date": d} for d in [
                "2026-10-09", "2026-10-16", "2026-10-23", "2026-10-30",
                "2026-11-06", "2026-11-13", "2026-11-20", "2026-11-27",
                "2026-12-04", "2026-12-18",
            ]]
            self.assertTrue(_needs_tdcc_backfill(h_gap, min_weeks=10, ref_weeks=["2026-12-04", "2026-12-11", "2026-12-18"]))

            # sync_tdcc_history backfills gap stock
            for rec in h_gap:
                db.save_tdcc_weekly_batch([{
                    "stock_id": "9933", "week_date": rec["week_date"],
                    "over_200_ratio": 74.0, "under_10_ratio": 7.5,
                    "over_200_count": 390, "under_10_count": 45000,
                }])
            with patch("src.screener._fetch_latest_tdcc_opendata", return_value=[]), \
                 patch("src.screener._fetch_norway_tdcc_history", return_value=[]) as mock_nw:
                sync_tdcc_history(db, ["9933"], min_weeks=10)
            mock_nw.assert_called_once_with("9933")

            # 3) Detail page includes estimated notice and `估` marker
            out_dir = Path(tmp) / "out"
            out_dir.mkdir()
            hist_detail = [
                {
                    "week_date": "2026-11-13", "over_200_ratio": 72.0, "under_10_ratio": 8.0,
                    "over_200_count": 378, "under_10_count": 45100,
                    "tiers_json": json.dumps({"pct": [1.0]*15, "total_holders": 50963, "over_400_cnt": 250, "est": True}),
                },
                {
                    "week_date": "2026-12-18", "over_200_ratio": 75.09, "under_10_ratio": 7.23,
                    "over_200_count": 399, "under_10_count": 44759,
                    "tiers_json": json.dumps({"pct": [1.0]*15, "cnt": [100]*15}),
                },
            ]
            p = generate_fubon_style_detail_page("9933", "中鼎", [], hist_detail, pd.DataFrame(), out_dir, "weekly.html")
            html_txt = p.read_text(encoding="utf-8")
            self.assertIn('id="est-notice"', html_txt)
            self.assertIn("估</sup>", html_txt)
            self.assertIn('"base_cnt_est": true', html_txt)
            self.assertIn('"base_cnt_est": false', html_txt)

    def test_p2_norway_anchored_calibration_no_cliff(self) -> None:
        from unittest.mock import MagicMock
        from src.collector import _fetch_dispersion_norway

        def _detail_row(d8, p_u10_each, p_200_400, p_rest_o200):
            vals = [p_u10_each]*3 + [1.0]*7 + [p_200_400] + [p_rest_o200]*4
            return "<tr><td>" + d8 + "</td>" + "".join(f"<td>{v}</td>" for v in vals) + "</tr>"

        def _price_row(d8, tot_s, tot_h, o400, close):
            cols = [d8, str(tot_s), str(tot_h), "0", "0", "0", str(o400), "0", "0", "0", "0", "50.0", str(close)]
            return "<tr>" + "".join(f"<td>{c}</td>" for c in cols) + "</tr>"

        # 4 weeks: newest 3 have exact counts (u10/tot_h = 0.885), week 4 is estimated
        html_doc = f"""
        <html><body>
          <table>
            <tr><th>小於1張</th><th>1000張以上</th></tr>
            {_detail_row("20261218", 2.4, 12.0, 15.0)}
            {_detail_row("20261211", 2.4, 12.0, 15.0)}
            {_detail_row("20261204", 2.4, 12.0, 15.0)}
            {_detail_row("20261127", 2.5, 12.0, 15.0)}
          </table>
          <table>
            <tr><th>&gt;400張大股東持有張數</th><th>收盤價</th></tr>
            {_price_row("20261218", 800000, 50000, 260, 59.0)}
            {_price_row("20261211", 800000, 50000, 260, 58.0)}
            {_price_row("20261204", 800000, 50000, 260, 57.0)}
            {_price_row("20261127", 800000, 50000, 260, 56.0)}
          </table>
          <table>
            <tr><th>持股張數分級</th><th>400 張以上</th></tr>
            <tr><td></td><td></td><td>20261218</td><td>20261211</td><td>20261204</td></tr>
            <tr><td>1</td><td>1-999股</td><td>20000</td><td>0</td><td>0</td><td>0</td><td>20000</td><td>0</td><td>0</td><td>0</td><td>20000</td></tr>
            <tr><td>2</td><td>1-5張</td><td>18000</td><td>0</td><td>0</td><td>0</td><td>18000</td><td>0</td><td>0</td><td>0</td><td>18000</td></tr>
            <tr><td>3</td><td>5-10張</td><td>6250</td><td>0</td><td>0</td><td>0</td><td>6250</td><td>0</td><td>0</td><td>0</td><td>6250</td></tr>
            <tr><td>11</td><td>200-400張</td><td>140</td><td>0</td><td>0</td><td>0</td><td>140</td><td>0</td><td>0</td><td>0</td><td>140</td></tr>
            <tr><td>12</td><td>400-600張</td><td>260</td><td>0</td><td>0</td><td>0</td><td>260</td><td>0</td><td>0</td><td>0</td><td>260</td></tr>
          </table>
        </body></html>
        """
        mock_r = MagicMock(status_code=200, text=html_doc)
        with patch("src.collector._safe_get", return_value=mock_r):
            res = _fetch_dispersion_norway("9933")
        self.assertIsNotNone(res)
        tc = res["trend_chart"]
        self.assertEqual(tc["count_is_estimated"], [True, False, False, False])
        # Old naive formula gave ~0.93 * 50000 = 46500 (huge cliff vs 44250 exact).
        # Anchored formula MUST stay smoothly around ~44260.
        est_w4_u10 = tc["under_10_cnt"][0]
        self.assertLess(abs(est_w4_u10 - 44250), 200)

    def test_p2_calibration_settled_counts_and_fubon_disconnect_streak(self) -> None:
        from run_elite_broker_calibration import fetch_ohlcv_map

        meta = {"broker_name": "測試-分點"}
        # buy_events=4, YET only 1 settled (buy_settled_10=1) -> MUST NOT trigger yellow card
        unsettled_db = {
            "d60": {
                "active_days": 10, "purity": 70.0,
                "buy_events": 4, "buy_settled_10": 1, "buy_avg10": -5.0, "buy_win10": 0.0,
                "sell_events": 0, "sell_settled_10": 0,
            },
            "d180": {"purity": 70.0},
        }
        g_keep = grade_registered_broker(meta, unsettled_db, None, None, prev_streak=0)
        self.assertEqual(g_keep["action"], "KEEP")

        # Fubon disconnect (available=False) MUST preserve prev_streak=1 (no silent reset to 0)
        g_disc = grade_registered_broker(meta, unsettled_db, {"available": False}, None, prev_streak=1)
        self.assertEqual(g_disc["action"], "KEEP")
        self.assertEqual(g_disc["streak"], 1)
        self.assertTrue(any("不可用" in r for r in g_disc["reasons"]))

        # fetch_ohlcv_map must use auto_adjust=True
        idx = pd.bdate_range("2026-10-01", periods=3)
        df_fake = pd.DataFrame({"Open": [10.0, 10.5, 11.0], "Close": [10.2, 10.8, 11.2]}, index=idx)
        with patch("yfinance.download", return_value=df_fake) as mock_dl:
            fetch_ohlcv_map({"2330": "市"}, period="1mo")
        self.assertTrue(mock_dl.call_args.kwargs.get("auto_adjust"))

    def test_p2_official_quote_prev_month_and_holiday_trade_date_and_histock_iso(self) -> None:
        from unittest.mock import MagicMock
        from src.collector import _extract_moneydj_trade_date, fetch_official_daily_quote
        from src.db import ChipDatabase

        # 1) Dec 1st returns empty December, falls back to November
        def _fake_twse_get(url, **kwargs):
            r = MagicMock(status_code=200)
            if "date=20261201" in url:
                r.json.return_value = {"stat": "很抱歉，沒有符合條件的資料!", "data": []}
            elif "date=20261130" in url:
                r.json.return_value = {
                    "stat": "OK",
                    "data": [["115/11/30", "1,000,000", "50,000,000", "50.0", "51.0", "49.5", "50.5", "+0.5", "100"]],
                }
            else:
                r.json.return_value = {}
            return r

        with patch("src.collector._safe_get", side_effect=_fake_twse_get):
            q = fetch_official_daily_quote("9933", target_date="2026-12-01")
        self.assertIsNotNone(q)
        self.assertEqual(q["date"], "2026-11-30")
        self.assertEqual(q["close"], 50.5)

        # 2) Holiday / error page toDay='2026/12/20' (Sunday) rejected
        self.assertIsNone(_extract_moneydj_trade_date("<script>var toDay = '2026/12/20';</script><div>error</div>"))
        self.assertIsNone(_extract_moneydj_trade_date("<script>var toDay = '2026/12/21';</script><div>error</div>"))
        self.assertEqual(_extract_moneydj_trade_date("<script>var toDay = '2026/12/21';</script><td>合計買超張數</td>"), "2026-12-21")
        self.assertEqual(_extract_moneydj_trade_date("最後更新日：2026/12/21"), "2026-12-21")

        # 3) Dispersion cache normalizes YYYY/MM/DD to YYYY-MM-DD so slash dates cannot overshadow newer ISO dates
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = ChipDatabase(str(Path(tmp) / "disp.db"))
            db.save_dispersion_cache("9933", "2026/12/04", {"date": "2026/12/04", "over_200_ratio": 74.0})
            db.save_dispersion_cache("9933", "2026-12-18", {"date": "2026-12-18", "over_200_ratio": 75.1})
            latest = db.get_dispersion_cache("9933")
            self.assertEqual(latest["date"], "2026-12-18")
            self.assertEqual(latest["over_200_ratio"], 75.1)

    def test_p2_broker_kb_ttl_and_stock_resolver_otc_and_regex(self) -> None:
        from unittest.mock import MagicMock
        from src.broker_kb import BrokerKnowledgeBase
        from src.stock_resolver import StockResolver

        # 1) BrokerKB passes as_of_date to get_certified_discretionary_brokers & flags expired TTL
        mock_db = MagicMock()
        mock_db.get_known_broker_codes.return_value = {}
        mock_db.get_certified_discretionary_brokers.return_value = []
        kb = BrokerKnowledgeBase(mock_db, base_dir=tempfile.mkdtemp())
        kline = [{"date": f"2026-12-{i+1:02d}", "Open": 50.0, "High": 51.0, "Low": 49.0, "Close": 50.5, "Volume": 1000} for i in range(21)]
        kb.sync_stock_knowledge_base("9933", "中鼎", "2026-12-21", 50.5, {"swing_masters": [], "hoarders": []}, {"kline_1y": kline})
        mock_db.get_certified_discretionary_brokers.assert_called_once_with("9933", as_of_date="2026-12-21")

        # 2) _render_stock_overview_markdown marks expired row accurately if passed directly
        md = kb._render_stock_overview_markdown(
            "9933", "中鼎", "2026-12-21", 50.5, [],
            certified_disc=[{"broker_name": "舊-分點", "buy_purity": 90.0, "vwap_buy_cost": 48.0, "net_shares_20d": 500, "certified_at": "2026-11-25", "expires_at": "2026-12-16"}],
        )
        self.assertIn("(已過期)", md)
        self.assertNotIn("(TTL有效)", md)

        # 3) StockResolver preserves cached TPEx stocks on TPEx outage & parses names containing `力`
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "tw_stock_map.json"
            cp.write_text(json.dumps({"3293": "鈊象", "2330": "台積電", "9933": "中鼎", **{str(1100+i): f"測試{i}" for i in range(60)}}, ensure_ascii=False), encoding="utf-8")
            sr = StockResolver(str(cp))

            def _fake_get(url, **kwargs):
                if "twse.com.tw" in url:
                    r = MagicMock(status_code=200)
                    r.json.return_value = [{"Code": "2330", "Name": "台積電"}]
                    return r
                if "tpex.org.tw" in url:
                    raise RuntimeError("TPEx down")
                r = MagicMock(status_code=200)
                if "3529" in url:
                    r.content = ("<div>3529 力旺主力進出</div>" + (" " * 220)).encode("big5")
                else:
                    r.content = ("<div>6770 力積電主力進出</div>" + (" " * 220)).encode("big5")
                return r

            with patch("src.stock_resolver.requests.get", side_effect=_fake_get), patch("src.collector.requests.get", side_effect=_fake_get):
                sr.refresh_from_official()
                self.assertEqual(sr.code_to_name.get("3293"), "鈊象")
                self.assertEqual(sr._probe_moneydj_name("3529"), "力旺")
                self.assertEqual(sr._probe_moneydj_name("6770"), "力積電")

    def test_p2_backtest_t1_open_and_exact_10d_trading_window(self) -> None:
        from run_elite_broker_radar import resolve_trading_window_start
        from src.screener import run_strategy_backtest

        # 1) Strategy 3 10D window spans a 9-day holiday accurately
        # Trading dates: Jan 20..23 (4 days), holiday Jan 24..Feb 1, Feb 2..9 (6 days) -> 10th day back is Jan 20
        mkt_dates = [
            "2026-01-19", "2026-01-20", "2026-01-21", "2026-01-22", "2026-01-23",
            "2026-02-02", "2026-02-03", "2026-02-04", "2026-02-05", "2026-02-06", "2026-02-09",
        ]
        self.assertEqual(resolve_trading_window_start("2026-02-09", trading_days=10, market_dates=mkt_dates), "2026-01-20")

        # 2) run_strategy_backtest enters at T+1 Open (105.0), NOT Friday T+0 Close (100.0)
        dates = pd.bdate_range("2026-05-01", periods=130)
        closes = [90.0 + i * 0.15 for i in range(130)]
        opens = [c - 0.1 for c in closes]
        vols = [600_000.0] * 130
        # Trigger week index = 4 -> Friday pos_list around idx 65..70; force distinct Open jump on next day
        hist = []
        for w in range(12):
            wd = dates[50 + w * 5].strftime("%Y-%m-%d")
            hist.append({
                "week_date": wd,
                "over_200_ratio": 55.0 + w * 0.6,
                "under_10_ratio": 25.0 - w * 0.5,
                "over_200_count": 200 + w,
                "under_10_count": 20000 - w * 200,
            })
        sig_pos = 50 + 4 * 5  # index 70 (first eligible w=4)
        for i in range(sig_pos - 4, sig_pos + 1):
            vols[i] = 1_500_000.0  # strong volume ratio vr >= 1.2
        closes[sig_pos] = 100.0
        opens[sig_pos + 1] = 105.0  # T+1 Open gap up
        df_bt = pd.DataFrame({"Open": opens, "Close": closes, "Volume": vols}, index=dates)

        class _FakeBTDB:
            def get_tdcc_weekly_history(self, sid, limit=30):
                return hist

        res = run_strategy_backtest(_FakeBTDB(), {"2404": {"stock_name": "漢唐"}}, {"2404": df_bt}, market_filter=False)
        self.assertGreaterEqual(res["total_signals"], 1)
        first_t = [t for t in res["recent_trades"] if t["signal_date"] == hist[4]["week_date"]][0]
        self.assertEqual(first_t["entry_price"], 105.0)
        self.assertEqual(first_t["entry_date"], dates[sig_pos + 1].strftime("%Y-%m-%d"))

    def test_strategy3_report_includes_histock_links(self) -> None:
        from run_elite_broker_radar import build_html_report

        sample_buy = {
            "sid": "3293", "name": "鈊象", "mkt": "櫃", "cap_yi": 28.2, "price": 828.0,
            "cb_label": "無CB", "cb_tone": "clean", "net_wan": 27900.0, "d1_net_wan": 0.0,
            "purity": 100.0, "broker_count": 1, "in_watchlist": True, "score": 95.0,
            "tdcc_tone": "solid", "tdcc_label": "🏆 鐵板保護", "o200_ratio": 67.4, "o200_pos": 100.0,
            "u10_cnt_pos": 0.0, "u10_cnt_4w_pct": -2.7, "action_label": "⚖️ 多空對作觀望",
            "action_tone": "neutral", "action_reason": "測試", "avg_cost": 790.4, "cost_source": "實測",
            "cost_gap_pct": 4.8, "brokers": [{"name": "永豐金-匯立", "net_wan": 27900.0, "purity": 100.0, "cost": 790.4}],
        }
        sample_sell = {**sample_buy, "sid": "3005", "name": "神基", "net_wan": -5000.0, "brokers": [{"name": "國泰-敦南", "net_wan": -5000.0, "purity": 80.0, "cost": 120.0}]}
        html_out = build_html_report(
            "2026-12-22",
            [{"broker_name": "永豐金-匯立", "role": "神算", "proof": "測試"}],
            [sample_buy], [], [sample_sell], [], [],
            {"永豐金-匯立": []},
            {"永豐金-匯立": [{"sid": "3293", "net_wan": 27900.0, "buy_purity": 100.0, "sell_purity": 0.0}]},
            {"3293": {"name": "鈊象", "cap_yi": 28.2}, "3005": {"name": "神基", "cap_yi": 60.0}},
        )
        # HiStock links appear in 3-sec summary cards, table rows, broker cards, and modal JS
        self.assertGreaterEqual(html_out.count("https://histock.tw/stock/3293"), 3)
        self.assertGreaterEqual(html_out.count("https://histock.tw/stock/3005"), 2)
        self.assertIn("https://histock.tw/stock/' + encodeURIComponent(d.sid)", html_out)

    def test_cloud_cb_cache_fallback_and_no_fake_clean_badge(self) -> None:
        from run_elite_broker_radar import _cb_pill, classify_cb_badge
        from src.cb_tracker import fetch_active_cb_map_with_status

        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "cb_active_cache.json"
            fake_rows = [
                {
                    "IssuerCode": "9933",
                    "IssuerName": "中鼎",
                    "BondCode": "99332",
                    "ShortName": "中鼎二",
                    "Currency": "1",
                    "ListingStatus": "1",
                    "IssueAmount": "4500000000",
                    "OutstandingAmount": "4100000000",
                    "Conversion/ExchangePriceAtIssuance": "47.0",
                    "Conversion/ExchangePeriodStartDate": "20240101",
                    "IssueDate": "20231001",
                    "PutOptionDate": "20261001",
                    "MaturityDate": "20291001",
                }
            ]

            class _Resp:
                status_code = 200
                def json(self):
                    return fake_rows

            with patch("src.cb_tracker.requests.get", return_value=_Resp()):
                cb_map, meta = fetch_active_cb_map_with_status(
                    force_refresh=True, retries=1, cache_path=cache_file
                )
            self.assertTrue(meta["available"])
            self.assertEqual(meta["source"], "live")
            self.assertIn("9933", cb_map)
            self.assertTrue(cache_file.exists())

            # Simulate cloud timeout -> falls back to local cache
            with patch("src.cb_tracker.requests.get", side_effect=TimeoutError("timed out")):
                cb_map2, meta2 = fetch_active_cb_map_with_status(
                    force_refresh=True, retries=1, cache_path=cache_file
                )
            self.assertTrue(meta2["available"])
            self.assertEqual(meta2["source"], "cache")
            self.assertEqual(cb_map2["9933"][0]["bond_code"], "99332")

            # Simulate missing cache + timeout -> unavailable (MUST NOT silently render "無CB")
            missing_cache = Path(tmp) / "missing_cache.json"
            with patch("src.cb_tracker.requests.get", side_effect=TimeoutError("timed out")):
                cb_map3, meta3 = fetch_active_cb_map_with_status(
                    force_refresh=True, retries=1, cache_path=missing_cache
                )
            self.assertFalse(meta3["available"])
            self.assertEqual(meta3["source"], "unavailable")
            self.assertEqual(cb_map3, {})

            label, tone = classify_cb_badge({"cb_available": False, "cbs": [], "price": 58.8})
            self.assertEqual((label, tone), ("⚠️CB資料暫缺", "unknown"))
            self.assertIn("#fef3c7", _cb_pill(label, tone))

    def test_cloud_twse_stale_openapi_falls_back_to_mi_index(self) -> None:
        from run_elite_broker_radar import _roc7_to_iso, fetch_market_master

        self.assertEqual(_roc7_to_iso("1151221"), "2026-12-21")
        self.assertEqual(_roc7_to_iso("115/12/22"), "2026-12-22")

        def _fake_fetch(url: str, timeout: int = 20):
            if "t187ap03_L" in url:
                return [{"公司代號": "9933", "公司簡稱": "中鼎", "實收資本額": "9620000000"}]
            if "t187ap03_O" in url:
                return []
            if "STOCK_DAY_ALL" in url:
                return [{"Date": "1151221", "Code": "9933", "ClosingPrice": "59.70", "TradeVolume": "3000000"}]
            if "MI_INDEX" in url:
                return {
                    "stat": "OK",
                    "tables": [
                        {
                            "title": "115年12月22日 每日收盤行情(全部)",
                            "fields": ["證券代號", "證券名稱", "成交股數", "收盤價"],
                            "data": [["9933", "中鼎", "4,486,695", "58.80"]],
                        }
                    ],
                }
            if "tpex_mainboard_daily_close_quotes" in url:
                return []
            raise AssertionError(f"unexpected url: {url}")

        with (
            patch("run_elite_broker_radar._fetch_json", side_effect=_fake_fetch),
            patch(
                "src.cb_tracker.fetch_active_cb_map_with_status",
                return_value=({}, {"available": True, "source": "live", "date": "2026-12-22"}),
            ),
        ):
            master = fetch_market_master(anchor_date="2026-12-22")

        self.assertEqual(master["9933"]["price"], 58.8)
        self.assertEqual(master["9933"]["vol_lots"], 4486)
        self.assertTrue(master["9933"]["cb_available"])

    def test_cloud_tdcc_stale_week_triggers_norway_backfill(self) -> None:
        from src.screener import _needs_tdcc_backfill, sync_tdcc_history

        base_fri = datetime.date(2026, 12, 4)
        hist_12 = [
            {"week_date": (base_fri - datetime.timedelta(days=7 * (11 - i))).isoformat()}
            for i in range(12)
        ]
        # Without expected_latest_week -> appears up-to-date
        self.assertFalse(_needs_tdcc_backfill(hist_12, min_weeks=10, ref_weeks=[]))
        # With expected_latest_week newer than last_d -> triggers backfill!
        self.assertTrue(
            _needs_tdcc_backfill(hist_12, min_weeks=10, ref_weeks=[], expected_latest_week="2026-12-18")
        )

        saved_batches = []

        class _FakeTDCCDB:
            def save_tdcc_weekly_batch(self, rows):
                saved_batches.extend(rows)

            def get_recent_tdcc_weeks(self, limit=6):
                return ["2026-12-04"]

            def get_expected_tdcc_release_date(self):
                return "2026-12-18"

            def get_tdcc_weekly_history(self, sid, limit=30):
                return hist_12

        norway_rows = [{"stock_id": "9933", "week_date": "2026-12-18"}]
        with (
            patch("src.screener._fetch_latest_tdcc_opendata", return_value=[]),
            patch("src.screener._fetch_norway_tdcc_history", return_value=norway_rows) as mock_norway,
        ):
            latest_w = sync_tdcc_history(_FakeTDCCDB(), ["9933"], min_weeks=10)

        mock_norway.assert_called_once_with("9933")
        self.assertEqual(latest_w, "2026-12-18")
        self.assertEqual(saved_batches, norway_rows)

    def test_data_quality_gate_detects_stale_price_cb_and_tdcc(self) -> None:
        from run_elite_broker_radar import build_html_report, inspect_report_data_quality

        # Dirty case: stale price date, unavailable CB, stale TDCC week
        dirty_master = {
            "9933": {"name": "中鼎", "cap_yi": 96.2, "price": 59.7, "price_date": "2026-12-21", "cb_available": False, "cb_source": "unavailable", "cbs": []},
        }
        dirty_items = [{"sid": "9933", "price": 59.7, "tdcc_week": "2026-12-04"}]
        dq_dirty = inspect_report_data_quality(
            "2026-12-22", dirty_master, dirty_items, expected_tdcc_week="2026-12-18"
        )
        self.assertFalse(dq_dirty["ok"])
        self.assertEqual(len(dq_dirty["warnings"]), 3)

        html_dirty = build_html_report(
            "2026-12-22",
            [{"broker_name": "永豐金-匯立", "role": "神算", "proof": "測試"}],
            [], [], [], [], [],
            {"永豐金-匯立": []}, {"永豐金-匯立": []},
            dirty_master,
            data_quality=dq_dirty,
        )
        self.assertIn("dq-banner warn", html_dirty)
        self.assertIn("資料品質警示", html_dirty)
        self.assertIn("CB 資料暫缺", html_dirty)

        # Clean case
        clean_master = {
            "9933": {"name": "中鼎", "cap_yi": 96.2, "price": 58.8, "price_date": "2026-12-22", "cb_available": True, "cb_source": "live", "cbs": [{"bond_code": "99332"}]},
        }
        clean_items = [{"sid": "9933", "price": 58.8, "tdcc_week": "2026-12-18"}]
        dq_clean = inspect_report_data_quality(
            "2026-12-22", clean_master, clean_items, expected_tdcc_week="2026-12-18"
        )
        self.assertTrue(dq_clean["ok"])
        self.assertEqual(dq_clean["warnings"], [])
        self.assertEqual(dq_clean["notices"], [])

    def test_0050_regime_prefers_twse_stock_day_and_sub100_price_fmt(self) -> None:
        from run_elite_broker_radar import _fmt_price, fetch_market_regime_0050

        self.assertEqual(_fmt_price(46.75), "46.75")
        self.assertEqual(_fmt_price(58.8), "58.80")
        self.assertEqual(_fmt_price(1230.0), "1,230.0")

        base = datetime.date(2026, 11, 23)
        series = [( (base + datetime.timedelta(days=i)).isoformat(), 92.0 ) for i in range(21)]
        series.append(("2026-12-22", 90.45))

        with patch("run_elite_broker_radar._fetch_twse_stock_day_series", return_value=series):
            mr = fetch_market_regime_0050("2026-12-22")

        self.assertTrue(mr["available"])
        self.assertEqual(mr["date"], "2026-12-22")
        self.assertEqual(mr["close"], 90.45)
        self.assertEqual(mr["source"], "twse_stock_day")
        self.assertEqual(mr["_trade_dates"][-1], "2026-12-22")
        self.assertFalse(mr["is_bull"])

    def test_project_docs_and_configs_stay_consistent(self) -> None:
        from src.portal_builder import FALLBACK_STOCK_NAMES
        from src.stock_resolver import StockResolver, load_watchlist

        # 1. All core JSON files parse cleanly as non-empty dicts
        json_paths = [
            PROJECT_ROOT / "config.json",
            PROJECT_ROOT / "data" / "elite_brokers_registry.json",
            PROJECT_ROOT / "data" / "ctci_9933_key_brokers.json",
            PROJECT_ROOT / "data" / "custom_key_brokers.json",
            PROJECT_ROOT / "data" / "cb_active_cache.json",
            PROJECT_ROOT / "data" / "company_geo_map.json",
        ]
        loaded = {}
        for jp in json_paths:
            self.assertTrue(jp.exists(), f"Missing JSON: {jp}")
            obj = json.loads(jp.read_text(encoding="utf-8"))
            self.assertIsInstance(obj, dict)
            self.assertGreater(len(obj), 0, f"Empty JSON: {jp}")
            loaded[jp.name] = obj

        # 2. watchlist.txt == config.json stock_list & portal FALLBACK_STOCK_NAMES coverage
        wl_daily = load_watchlist(str(PROJECT_ROOT / "watchlist.txt"), mode="daily", resolver=StockResolver())
        cfg = loaded["config.json"]
        self.assertEqual(set(wl_daily), set(cfg["stock_list"]))
        for sid in wl_daily:
            self.assertIn(sid, FALLBACK_STOCK_NAMES, f"{sid} missing from portal_builder.FALLBACK_STOCK_NAMES")

        # 3. 6670 key broker rules registered
        self.assertIn("6670", loaded["custom_key_brokers.json"])

        # 4. config.json model_name aligns with daily_chip_report.yml GEMINI_MODEL
        yml_text = (PROJECT_ROOT / ".github" / "workflows" / "daily_chip_report.yml").read_text(encoding="utf-8")
        self.assertIn(f"GEMINI_MODEL: '{cfg['model_name']}'", yml_text)

        # 5. Authoritative docs exist and have no stale contradictions
        for doc_rel in ("README.md", "docs/CLOUD_AUTOMATION_SUMMARY.md", "docs/潛力股籌碼掃描週報需求企劃書.md", "docs/SYSTEM_ARCHITECTURE.md", "docs/architecture.html"):
            txt = (PROJECT_ROOT / doc_rel).read_text(encoding="utf-8")
            self.assertNotIn("4 檔互補型 ETF", txt, f"Stale 4-ETF spec found in {doc_rel}")
            self.assertNotIn("每週五 22:00", txt, f"Stale Fri-22:00 schedule found in {doc_rel}")

        # 6. Architecture infographic & Mermaid doc stay aligned with live modules and portal
        from src.portal_builder import build_portal_html
        required_arch_tokens = (
            "dynamic_watchlist",
            "chip_events",
            "etf_rebalance_guard",
            "run_screener",
            "run_elite_broker_radar",
            "run_intraday_line",
            "intraday_line_alert.yml",
            "run_monthly_health_check.py",
            "ci_gate.yml",
            "週六",
        )
        for doc_rel in ("docs/SYSTEM_ARCHITECTURE.md", "docs/architecture.html"):
            txt = (PROJECT_ROOT / doc_rel).read_text(encoding="utf-8")
            for tok in required_arch_tokens:
                self.assertIn(tok, txt, f"Missing '{tok}' in {doc_rel}")
        portal_html = build_portal_html(PROJECT_ROOT)
        self.assertIn('href="docs/architecture.html"', portal_html)

    def test_sanity_gate_architecture_sync_and_diff_guard(self) -> None:
        from scripts import sanity_gate

        # 1. Workflow edit without architecture docs -> FAIL
        errs = sanity_gate.check_arch_diff_entries([("M", ".github/workflows/ci_gate.yml")])
        self.assertTrue(errs)
        self.assertIn("docs/architecture.html", errs[0])
        self.assertIn("docs/SYSTEM_ARCHITECTURE.md", errs[0])

        # 2. Only one architecture doc updated -> FAIL
        errs_half = sanity_gate.check_arch_diff_entries(
            [("M", ".github/workflows/ci_gate.yml"), ("M", "docs/architecture.html")]
        )
        self.assertTrue(errs_half)
        self.assertIn("docs/SYSTEM_ARCHITECTURE.md", errs_half[0])

        # 3. Both architecture docs updated -> PASS
        self.assertEqual(
            sanity_gate.check_arch_diff_entries(
                [
                    ("M", ".github/workflows/ci_gate.yml"),
                    ("M", "docs/architecture.html"),
                    ("M", "docs/SYSTEM_ARCHITECTURE.md"),
                ]
            ),
            [],
        )

        # 4. New module added without architecture docs -> FAIL
        self.assertTrue(sanity_gate.check_arch_diff_entries([("A", "src/new_engine.py")]))

        # 5. Ordinary bugfix in existing module -> PASS (no false positive)
        self.assertEqual(sanity_gate.check_arch_diff_entries([("M", "src/collector.py")]), [])

        # 6. Real repository passes Gate 5 (coverage + timestamp parity)
        self.assertEqual(sanity_gate._gate5_architecture_sync(check_arch_diff=False), [])

    def test_whale_intent_three_archetypes_and_guards(self) -> None:
        from src.reporter import ChipReporter
        from src.whale_intent import detect_whale_intent
        import run_postmarket_radar as pmr

        # 1. Archetype A: 9933-like margin syndicate lockup
        wi_a = detect_whale_intent(
            stock_id="9933",
            close=58.4,
            vwap_5d=57.87,
            ma20=57.97,
            top_buyers_5d=[
                {"broker_name": "永豐金證券", "buy_shares": 2365, "sell_shares": 211, "net_shares": 2154},
                {"broker_name": "元大-內湖", "buy_shares": 2121, "sell_shares": 29, "net_shares": 2092},
                {"broker_name": "凱基-台北", "buy_shares": 3879, "sell_shares": 1815, "net_shares": 2064},
            ],
            top_sellers_5d=[
                {"broker_name": "台灣摩根士丹利", "buy_shares": 790, "sell_shares": 3897, "net_shares": 3107},
            ],
            margin_data={"margin_diff_5d": 6457, "short_repay_5d": 1482},
            inst_data={"foreign_net": 137, "trust_net": 0},
            tdcc_diag={"tdcc_tone": "solid", "u200_cnt_4w_pct": -3.3},
            cb_summary={"status_code": "arbitrage_pressure", "short_repay_5d": 1482},
            daily_ledger_5d={
                "永豐金證券": [{"trade_date": "2026-12-23", "net_shares": 259}, {"trade_date": "2026-12-24", "net_shares": -2}],
                "元大-內湖": [{"trade_date": "2026-12-23", "net_shares": 303}, {"trade_date": "2026-12-24", "net_shares": -6}],
            },
        )
        self.assertTrue(wi_a["detected"])
        self.assertEqual(wi_a["archetype"], "margin_syndicate_lockup")
        self.assertEqual(wi_a["badge"], "🚗主力借資鎖倉")
        self.assertIn("永豐金證券", wi_a["exit_watch_brokers"])
        self.assertIn("元大-內湖", wi_a["exit_watch_brokers"])
        self.assertTrue(any("CB" in cp for cp in wi_a["counter_parties"]))
        self.assertTrue(any("摩根士丹利" in cp for cp in wi_a["counter_parties"]))

        # 2. Archetype A vetoed when core brokers dump heavily on latest day
        wi_a_dump = detect_whale_intent(
            stock_id="9933",
            close=58.4,
            vwap_5d=57.87,
            top_buyers_5d=[
                {"broker_name": "永豐金證券", "buy_shares": 2365, "sell_shares": 211, "net_shares": 2154},
                {"broker_name": "元大-內湖", "buy_shares": 2121, "sell_shares": 29, "net_shares": 2092},
            ],
            margin_data={"margin_diff_5d": 6457},
            tdcc_diag={"tdcc_tone": "solid", "u200_cnt_4w_pct": -3.3},
            daily_ledger_5d={
                "永豐金證券": [{"trade_date": "2026-12-24", "net_shares": -500}],
                "元大-內湖": [{"trade_date": "2026-12-24", "net_shares": -450}],
            },
        )
        self.assertFalse(wi_a_dump["detected"])

        # 3. Archetype B: 2618-like passive dump absorption
        wi_b = detect_whale_intent(
            stock_id="2618",
            close=45.6,
            vwap_5d=46.32,
            ma20=45.48,
            top_buyers_5d=[
                {"broker_name": "台灣摩根士丹利", "buy_shares": 51952, "sell_shares": 7085, "net_shares": 44867},
                {"broker_name": "美商高盛", "buy_shares": 33872, "sell_shares": 10071, "net_shares": 23801},
                {"broker_name": "摩根大通", "buy_shares": 22873, "sell_shares": 5237, "net_shares": 17636},
            ],
            inst_data={"foreign_net": 20475, "trust_net": -28716, "foreign_streak": 5},
            tdcc_diag={"tdcc_tone": "solid", "u200_cnt_4w_pct": -1.2},
            chip_events={"etf_removed_or_exiting": True},
        )
        self.assertTrue(wi_b["detected"])
        self.assertEqual(wi_b["archetype"], "passive_dump_absorption")
        self.assertEqual(wi_b["badge"], "🚗趁賣壓吃貨")

        # 4. Archetype C: 6472-like silent high-purity lockup
        wi_c = detect_whale_intent(
            stock_id="6472",
            close=380.5,
            vwap_5d=370.19,
            top_buyers_5d=[
                {"broker_name": "新加坡商瑞銀", "buy_shares": 933, "sell_shares": 112, "net_shares": 821},
                {"broker_name": "永豐金-匯立", "buy_shares": 622, "sell_shares": 0, "net_shares": 622},
                {"broker_name": "港商麥格理", "buy_shares": 176, "sell_shares": 0, "net_shares": 176},
            ],
            inst_data={"foreign_net": 215, "trust_net": 175},
            tdcc_diag={"tdcc_tone": "turning", "u200_cnt_4w_pct": -1.0},
        )
        self.assertTrue(wi_c["detected"])
        self.assertEqual(wi_c["archetype"], "silent_high_purity_lockup")
        self.assertEqual(wi_c["badge"], "🚗高純度鎖碼")

        # 5. Anti-trap exclusions
        wi_etf_block = detect_whale_intent(
            stock_id="3706",
            close=75.1,
            vwap_5d=70.32,
            top_buyers_5d=[
                {"broker_name": "元大證券", "buy_shares": 58000, "sell_shares": 4000, "net_shares": 54000},
                {"broker_name": "永豐金證券", "buy_shares": 16000, "sell_shares": 600, "net_shares": 15400},
            ],
            etf_distortion={"is_distorted": True},
        )
        self.assertFalse(wi_etf_block["detected"])
        self.assertIn("ETF", wi_etf_block["blocked_reason"])

        wi_clash_block = detect_whale_intent(
            stock_id="2301",
            close=215.0,
            vwap_5d=211.48,
            top_buyers_5d=[
                {"broker_name": "台新", "buy_shares": 14400, "sell_shares": 356, "net_shares": 14044},
                {"broker_name": "統一", "buy_shares": 6400, "sell_shares": 198, "net_shares": 6202},
            ],
            inst_data={"foreign_net": -7702, "trust_net": 7358},
            tdcc_diag={"tdcc_tone": "neutral"},
        )
        self.assertFalse(wi_clash_block["detected"])

        wi_chase_block = detect_whale_intent(
            stock_id="9933",
            close=64.0,
            vwap_5d=57.87,
            top_buyers_5d=[
                {"broker_name": "永豐金證券", "buy_shares": 2365, "sell_shares": 211, "net_shares": 2154},
                {"broker_name": "元大-內湖", "buy_shares": 2121, "sell_shares": 29, "net_shares": 2092},
            ],
        )
        self.assertFalse(wi_chase_block["detected"])
        self.assertIn("追高", wi_chase_block["blocked_reason"])

        # 6. Reporter HTML card + Post-market LINE block integration
        reporter = ChipReporter(key_path="")
        card_html = reporter._build_whale_intent_section({"whale_intent": wi_a})
        self.assertIn("大戶意圖與搭便車偵測", card_html)
        self.assertIn("主力借資鎖倉", card_html)
        self.assertIn("精準跳車鬧鐘", card_html)
        self.assertEqual(reporter._build_whale_intent_section({"whale_intent": wi_etf_block}), "")

        snap_9933 = {
            "stock_id": "9933",
            "stock_name": "中鼎",
            "close": 58.4,
            "pct": -1.02,
            "vwap_5d": 57.87,
            "inst": {"foreign_net": 137, "trust_net": 0, "total_net": 162},
            "margin": {"available": True, "margin_diff": 57, "margin_diff_5d": 6457, "short_repay_today": 398, "short_repay_5d": 1482},
            "cb": {"has_active_cb": True, "status_code": "arbitrage_pressure"},
            "brokers": {},
            "chip_events": {},
            "whale_intent": pmr._compact_whale_intent(wi_a),
        }
        entry_9933 = {"stock_id": "9933", "name": "中鼎", "resonance_badges": []}
        sig_9933 = pmr.evaluate_postmarket_stock_signal(snap_9933)
        block = pmr._build_stock_block(entry_9933, snap_9933, sig_9933)
        texts = [c.get("text", "") for c in block["contents"] if c.get("type") == "text"]
        self.assertTrue(any("🚗" in t and "主力借資鎖倉" in t for t in texts))
        # Red CB warning badge must remain intact (never suppressed)
        hdr_texts = json.dumps(block["contents"][0], ensure_ascii=False)
        self.assertIn("🔴 警戒", hdr_texts)

    def test_wave_forensics_selection_dissection_and_monthly_pillar(self) -> None:
        from unittest.mock import patch
        import pandas as pd
        import run_screener
        from src import wave_forensics as wf

        dates = pd.date_range("2026-11-16", periods=30, freq="B")

        def _mk_df(start: float, end: float, vol_lots: int = 1000) -> pd.DataFrame:
            prices = [start + (end - start) * i / (len(dates) - 1) for i in range(len(dates))]
            return pd.DataFrame(
                {"Open": prices, "High": prices, "Low": prices, "Close": prices, "Volume": [vol_lots * 1000] * len(dates)},
                index=dates,
            )

        universe = {
            "1111": {"stock_name": "飆股甲"},
            "2222": {"stock_name": "飆股乙"},
            "3333": {"stock_name": "飆股丙"},
            "4444": {"stock_name": "跌股甲"},
            "5555": {"stock_name": "跌股乙"},
            "6666": {"stock_name": "跌股丙"},
            "7777": {"stock_name": "橫盤股"},
            "8888": {"stock_name": "低量飆"},
        }
        ohlcv = {
            "1111": _mk_df(100, 140, 1500),
            "2222": _mk_df(100, 132, 1200),
            "3333": _mk_df(100, 126, 1000),
            "4444": _mk_df(100, 68, 1500),
            "5555": _mk_df(100, 74, 1200),
            "6666": _mk_df(100, 78, 1000),
            "7777": _mk_df(100, 103, 1500),
            "8888": _mk_df(100, 160, 50),
        }
        movers = wf.select_big_wave_movers(universe, ohlcv, top_k=3)
        self.assertEqual([m["stock_id"] for m in movers["rallies"]], ["1111", "2222", "3333"])
        self.assertEqual([m["stock_id"] for m in movers["selloffs"]], ["4444", "5555", "6666"])

        def _fake_brokers(sid, s_d, e_d):
            if sid in ("1111", "2222", "3333"):
                return {
                    "vwap_buy_cost": 118.0,
                    "top_buyers": [
                        {"broker_name": "神秘分點A", "buy_shares": 900, "sell_shares": 50, "net_shares": 850},
                        {"broker_name": "神秘分點B", "buy_shares": 500, "sell_shares": 40, "net_shares": 460},
                    ],
                    "top_sellers": [{"broker_name": "外資賣方", "buy_shares": 100, "sell_shares": 500, "net_shares": 400}],
                }
            return {
                "vwap_buy_cost": 80.0,
                "top_buyers": [{"broker_name": "散戶低接", "buy_shares": 300, "sell_shares": 250, "net_shares": 50}],
                "top_sellers": [
                    {"broker_name": "逃命分點X", "buy_shares": 30, "sell_shares": 800, "net_shares": 770},
                ],
            }

        with (
            patch.object(wf, "fetch_historical_range_brokers", side_effect=_fake_brokers),
            patch.object(wf, "fetch_margin_trading", return_value={"margin_diff_5d": 900}),
            patch.object(wf, "fetch_institutional_investors", return_value={"foreign_net": -2500, "trust_net": 0}),
            patch.object(wf, "evaluate_stock_chip_events", return_value={}),
            patch.object(wf, "get_company_city", return_value=""),
            patch.object(wf, "fetch_active_cb_map_with_status", return_value=({}, {})),
        ):
            rep = wf.analyze_wave_movers(None, movers, ref_date="2026-12-26")

        self.assertEqual(len(rep["rallies"]), 3)
        self.assertEqual(len(rep["selloffs"]), 3)
        self.assertTrue(any(p["broker_name"] == "神秘分點A" and p["review_status"] == "pending_user_approval" for p in rep["broker_proposals"]))
        self.assertTrue(any(b.get("is_pioneer") for b in rep["rallies"][0]["persistent_brokers"]))

        # Screener HTML rendering check
        html_sec = run_screener._render_wave_forensics_section(rep)
        self.assertIn("本週大波段主力覆盤", html_sec)
        self.assertIn("1111", html_sec)
        self.assertIn("4444", html_sec)

        # Save + Monthly Pillar 6 aggregation + already-registered filtering
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            wf.save_wave_forensics_report(rep, "20261226", out_dir=tmp_p / "reports" / "wave_forensics")
            (tmp_p / "data").mkdir(parents=True, exist_ok=True)
            (tmp_p / "data" / "custom_key_brokers.json").write_text(
                json.dumps({"1111": {"brokers": [{"broker_name": "神秘分點A"}]}}),
                encoding="utf-8",
            )
            pillar = wf.summarize_monthly_wave_learnings(root=tmp_p)
            self.assertEqual(pillar["status"], "PASS")
            self.assertIn("大波段主力覆盤", pillar["name"])
            # (1111, 神秘分點A) is already registered so must be filtered out
            self.assertFalse(any(p["stock_id"] == "1111" and p["broker_name"] == "神秘分點A" for p in pillar["candidate_proposals"]))
            self.assertTrue(any(p["stock_id"] == "2222" and p["broker_name"] == "神秘分點A" for p in pillar["candidate_proposals"]))

    def test_news_filtering_macro_purity_and_ordering(self) -> None:
        from unittest.mock import patch
        from src import collector as col
        from src.reporter import ChipReporter

        # 1. Noise titles from 2026-12-28 audit MUST all be blocked
        noise_samples = [
            "新聞內容-016F0002-66A7-4727-9F46-15B57A9882C0",
            "證交所12/24元大金融證金公司標借證券及數量彙總表",
            "上市認購(售)權證12/29彙總表",
            "投信近3日賣超個股",
            "投信近3日買超個股",
            "創意 押價內外15%",
            "雍智 選逾五個月",
            "1227 權傾多空",
            "最牛一輪／神達發威 群益63鼓掌",
            "受保護的內容: 20261227晚間分析",
            "「中鼎」的搜尋結果",
            "BiyaPay美股觀察｜Anthropic創上市新高",
            "復盛應用 6670 - 總覽",
            "中國信託臺灣優選成長高股息ETF基金(基金之配息來源可能為收益平準金且基金並無保證收益及配息) - 持股- 國內基金",
        ]
        for bad in noise_samples:
            self.assertTrue(col._is_noise_news_title(bad), f"Should block noise title: {bad}")

        # 2. Macro purity: single-stock headlines rejected, genuine macro accepted
        self.assertFalse(col._is_true_macro_headline("〈華新科法說〉明年看好三大成長動能 AI相關營收比重上看3成"))
        self.assertFalse(col._is_true_macro_headline("晨暉更名保瑞威德健康 打造跨國消費健康平台"))
        self.assertFalse(col._is_true_macro_headline("中鼎:澄清媒體有關本公司之報導"))
        self.assertTrue(col._is_true_macro_headline("台股收漲250點 外資買超百億元"))
        self.assertTrue(col._is_true_macro_headline("〈台股盤後〉權值股領軍 加權指數創高"))

        # 3. Strict stock entity match + superstring collision guard (2618 長榮航 vs 2645 長榮航太)
        self.assertFalse(col._title_matches_target_stock("長榮航太:本公司線上學習系統發生資安事件", "2618", "長榮航"))
        self.assertTrue(col._title_matches_target_stock("《航運股》長榮航、華航支持台灣選手獲獎", "2618", "長榮航"))
        self.assertTrue(col._title_matches_target_stock("中鼎:澄清媒體有關本公司之報導", "9933", "中鼎"))
        self.assertFalse(col._title_matches_target_stock("前董事長吳乃仁擬主張1.8億四人分攤還款台糖", "1232", "大統益"))

        # 4. End-to-end ordering & age filter: stock news strictly before macro news
        tw_tz = datetime.timezone(datetime.timedelta(hours=8))
        now_dt = datetime.datetime(2026, 12, 28, 22, 0, tzinfo=tw_tz)
        old_dt = datetime.datetime(2023, 3, 27, 10, 0, tzinfo=tw_tz)
        stock_dt = datetime.datetime(2026, 12, 24, 15, 0, tzinfo=tw_tz)

        fake_stock_rss = [
            {"title": "新聞內容-016F0002-66A7-4727-9F46-15B57A9882C0", "source": "MoneyDJ 理財網", "pub_date": "2026-12-28 12:00", "pub_dt": now_dt, "url": "https://a"},
            {"title": " unrelated sidebar hit", "source": "MoneyDJ 理財網", "pub_date": "2026-12-28 11:00", "pub_dt": now_dt, "url": "https://b"},
            {"title": "中鼎 9933 - 總覽", "source": "MoneyDJ 理財網", "pub_date": "2023-03-27 10:00", "pub_dt": old_dt, "url": "https://c"},
            {"title": "取得台積電美國三期工程？中鼎：經確認並無此事", "source": "MoneyDJ 理財網", "pub_date": "2026-12-24 15:00", "pub_dt": stock_dt, "url": "https://d"},
        ]
        fake_macro_rss = [
            {"title": "〈華新科法說〉明年看好三大成長動能 AI相關營收比重上看3成", "source": "鉅亨網 Anue", "pub_date": "2026-12-28 19:00", "pub_dt": now_dt, "url": "https://e"},
            {"title": "台股量縮收紅 外資買超120億元", "source": "鉅亨網 Anue", "pub_date": "2026-12-28 18:00", "pub_dt": now_dt, "url": "https://f"},
        ]
        with (
            patch.object(col, "_fetch_google_rss_news", side_effect=[fake_stock_rss, fake_macro_rss]),
            patch.object(col, "_fetch_cnyes_direct_news", return_value=[]),
        ):
            res = col.fetch_authoritative_financial_news("9933", "中鼎", anchor_date="2026-12-28", mode="daily")

        titles = [r["title"] for r in res]
        self.assertEqual(len(res), 2)
        self.assertIn("中鼎", titles[0])
        self.assertEqual(res[0]["scope"], "🎯 個股焦點")
        self.assertEqual(res[1]["scope"], "🌐 台股總經")
        self.assertIn("台股量縮收紅", titles[1])
        self.assertFalse(any("華新科" in t or "016F0002" in t for t in titles))

        rep = ChipReporter(key_path="")
        sec_html = rep._build_news_section(res, {"tone": "neutral", "label": "觀察", "desc": "測試"}, mode="daily")
        self.assertLess(sec_html.index("中鼎"), sec_html.index("台股量縮收紅"))

    def test_monthly_health_check_auto_skip_and_html_report(self) -> None:
        from run_monthly_health_check import (
            build_health_email_content,
            build_health_html_report,
            compute_overall_verdict,
            should_skip_monthly_auto,
        )
        from src.portal_builder import scan_reports

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            # Day > 7 -> skip
            skip_late, _ = should_skip_monthly_auto(datetime.date(2027, 1, 10), tmp_p, "202701")
            self.assertTrue(skip_late)
            # Day 1..7 & missing report -> run
            skip_go, _ = should_skip_monthly_auto(datetime.date(2027, 1, 1), tmp_p, "202701")
            self.assertFalse(skip_go)
            # Already exists -> skip
            (tmp_p / "health_202701.json").write_text("{}", encoding="utf-8")
            skip_dup, _ = should_skip_monthly_auto(datetime.date(2027, 1, 2), tmp_p, "202701")
            self.assertTrue(skip_dup)

            # Portal builder MUST ignore reports/health/
            fake_root = tmp_p / "repo"
            h_dir = fake_root / "reports" / "health"
            h_dir.mkdir(parents=True, exist_ok=True)
            (h_dir / "health_202701.html").write_text("<html></html>", encoding="utf-8")
            _, stocks = scan_reports(fake_root)
            self.assertNotIn("health", stocks)

        # Verdict, HTML & Email rendering (PASS & FAIL)
        pass_pillars = [
            {"name": "單元測試與文件設定一致性守門", "status": "PASS", "summary": "53/53 OK", "details": [], "passed_tests": 53, "total_tests": 53},
            {"name": "策略三日報 50% 隨機真實數據抽檢", "status": "PASS", "summary": "28/28 一致", "details": [], "passed": 28, "sampled": 28},
        ]
        rep_pass = {"month": "202701", "generated_at": "2027-01-01 21:50", "verdict": compute_overall_verdict(pass_pillars), "pillars": pass_pillars}
        self.assertEqual(rep_pass["verdict"], "PASS")
        sub_p, _ = build_health_email_content(rep_pass, "health_202701.html")
        self.assertIn("通過", sub_p)
        self.assertIn("53/53 OK", sub_p)
        self.assertIn("🟢 全部通過", build_health_html_report(rep_pass))

        fail_pillars = [
            {"name": "單元測試與文件設定一致性守門", "status": "FAIL", "summary": "1 項失敗", "details": ["FAIL: test_x"], "passed_tests": 52, "total_tests": 53},
        ]
        rep_fail = {"month": "202701", "generated_at": "2027-01-01 21:50", "verdict": compute_overall_verdict(fail_pillars), "pillars": fail_pillars}
        self.assertEqual(rep_fail["verdict"], "FAIL")
        sub_f, body_f = build_health_email_content(rep_fail, "health_202701.html")
        self.assertIn("異常警戒", sub_f)
        self.assertIn("health_202701.html", body_f)

    def test_tdcc_under200_default_and_4w_tier_deltas(self) -> None:
        from src.tdcc_protection import compute_4w_tier_deltas, evaluate_tdcc_protection, extract_tdcc_under_200

        # Exact 15-tier pct & cnt row
        pct_old = [2.0, 4.0, 3.0, 2.0, 1.0, 2.0, 2.0, 1.0, 4.0, 6.0, 5.0, 3.0, 2.0, 2.0, 61.0]  # <200 = 27.0%
        cnt_old = [20000, 18000, 4000, 1800, 700, 900, 500, 250, 580, 400, 180, 60, 30, 20, 100]  # <200 = 47130
        pct_new = [1.5, 3.5, 2.5, 2.0, 1.0, 2.0, 1.5, 1.0, 4.0, 5.0, 5.0, 3.0, 2.0, 2.0, 64.0]  # <200 = 24.0%
        cnt_new = [19000, 17500, 3800, 1700, 680, 880, 480, 240, 560, 360, 185, 62, 32, 20, 105]  # <200 = 45200

        r_old = {"week_date": "2026-11-20", "over_200_ratio": 73.0, "over_200_count": 390, "tiers_json": json.dumps({"pct": pct_old, "cnt": cnt_old})}
        r_new = {"week_date": "2026-12-18", "over_200_ratio": 76.0, "over_200_count": 404, "tiers_json": json.dumps({"pct": pct_new, "cnt": cnt_new})}
        self.assertEqual(extract_tdcc_under_200(r_new), (24.0, 45200))

        # Fallback using total_holders - over_200_count when cnt array absent
        r_fb = {"week_date": "2026-12-18", "over_200_ratio": 76.0, "over_200_count": 404, "tiers_json": json.dumps({"pct": pct_new, "total_holders": 45604})}
        self.assertEqual(extract_tdcc_under_200(r_fb), (24.0, 45200))

        hist = [dict(r_old, week_date=f"2026-11-{10+i:02d}") for i in range(4)] + [r_new]
        deltas = compute_4w_tier_deltas(hist)
        self.assertEqual(len(deltas), 6)
        self.assertEqual(deltas[0]["label"], ">1000張")
        self.assertEqual(deltas[0]["delta_4w"], 3.0)
        self.assertEqual(deltas[3]["label"], "50~200張")
        self.assertEqual(deltas[3]["delta_4w"], -1.0)

        diag = evaluate_tdcc_protection(hist)
        self.assertEqual(diag["retail_threshold"], 200)
        self.assertEqual(diag["u200_ratio"], 24.0)
        self.assertEqual(diag["u200_cnt"], 45200)
        self.assertEqual(diag["u10_ratio"], 24.0)  # alias preserved
        self.assertIn("<200張散戶人數", diag["banner_desc"])

    def test_interactive_tier_switcher_in_all_three_reports(self) -> None:
        from run_elite_broker_radar import build_html_report
        from src.reporter import ChipReporter
        from src.stock_detail_page import generate_fubon_style_detail_page

        pct = [1.5, 3.5, 2.5, 2.0, 1.0, 2.0, 1.5, 1.0, 4.0, 5.0, 5.0, 3.0, 2.0, 2.0, 64.0]
        cnt = [19000, 17500, 3800, 1700, 680, 880, 480, 240, 560, 360, 185, 62, 32, 20, 105]

        # 1. Strategy 1 (reporter.py)
        rep = ChipReporter(key_path="", output_dir="reports")
        disp = {
            "date": "2026-12-18",
            "over_200_ratio": 76.0, "over_200_diff": 0.5, "over_200_count": 404, "over_200_count_diff": 2, "avg_shares_over_200": 500.0,
            "under_10_ratio": 7.5, "under_10_diff": -0.2, "under_10_count": 40300, "under_10_count_diff": -100, "avg_shares_under_10": 0.5,
            "trend_chart": {
                "dates": ["2026-12-11", "2026-12-18"],
                "over_200_pct": [75.5, 76.0], "under_10_pct": [7.7, 7.5],
                "over_200_cnt": [402, 404], "under_10_cnt": [40400, 40300],
                "prices": [58.0, 58.8], "tiers_pct": [pct, pct],
                "total_holders": [45700, 45604], "over_400_cnt": [218, 219], "count_is_estimated": [False, False],
            },
        }
        s1_html = rep._build_dispersion_section("9933", disp)
        self.assertIn("散戶(&lt;200張)", s1_html)
        self.assertIn("curSmall = 200", s1_html)
        self.assertIn("近 4 週各級距持股變化", s1_html)
        for k in ("200", "400", "600", "800", "1000"):
            self.assertIn(f'data-val="{k}"', s1_html)

        # 2. Strategy 2 (stock_detail_page.py)
        with tempfile.TemporaryDirectory() as tmp:
            hist = [{
                "week_date": "2026-12-18", "over_200_ratio": 76.0, "under_10_ratio": 7.5,
                "over_200_count": 404, "under_10_count": 40300,
                "tiers_json": json.dumps({"pct": pct, "cnt": cnt}),
            }]
            df_p = pd.DataFrame({"Close": [58.8]}, index=pd.to_datetime(["2026-12-18"]))
            out_p = generate_fubon_style_detail_page("9933", "中鼎", [], hist, df_p, Path(tmp), "weekly.html")
            s2_html = out_p.read_text(encoding="utf-8")
            self.assertIn("let curSmall = 200;", s2_html)
            self.assertIn("active-small\" onclick=\"setSmall(200, this)\"", s2_html)
            self.assertIn("近 4 週各級距持股變化", s2_html)

        # 3. Strategy 3 (run_elite_broker_radar.py)
        s3_html = build_html_report(
            "2026-12-22",
            [{"broker_name": "永豐金-匯立", "role": "神算", "proof": "測試"}],
            [], [], [], [], [],
            {"永豐金-匯立": []}, {"永豐金-匯立": []},
            {"9933": {"name": "中鼎", "cap_yi": 96.2}},
        )
        self.assertIn("let modalSmall = 200;", s3_html)
        self.assertIn('id="mModePct"', s3_html)
        self.assertIn('id="mTierDeltas"', s3_html)
        self.assertIn('id="mTierTbody"', s3_html)

    def test_price_adaptive_tdcc_tiers_and_reports(self) -> None:
        from run_elite_broker_radar import build_html_report
        from src.reporter import ChipReporter
        from src.stock_detail_page import generate_fubon_style_detail_page
        from src.tdcc_protection import (
            compute_ref_price_from_series,
            evaluate_tdcc_protection,
            extract_tdcc_tier_metrics,
            resolve_price_adaptive_tiers,
        )

        # 1. Verify all 4 price bands + default fallback
        self.assertEqual(resolve_price_adaptive_tiers(None)["big_threshold"], 200)
        self.assertEqual(resolve_price_adaptive_tiers(None)["small_threshold"], 200)
        low_cfg = resolve_price_adaptive_tiers(40.0)
        self.assertEqual((low_cfg["big_threshold"], low_cfg["small_threshold"]), (400, 200))
        ml_cfg = resolve_price_adaptive_tiers(100.0)
        self.assertEqual((ml_cfg["big_threshold"], ml_cfg["small_threshold"]), (200, 200))
        mh_cfg = resolve_price_adaptive_tiers(260.0)
        self.assertEqual((mh_cfg["big_threshold"], mh_cfg["small_threshold"]), (100, 50))
        hi_cfg = resolve_price_adaptive_tiers(1200.0)
        self.assertEqual((hi_cfg["big_threshold"], hi_cfg["small_threshold"]), (50, 10))
        self.assertEqual(compute_ref_price_from_series([None, 0, 100.0, 200.0, 300.0]), 200.0)

        # 2. Verify extract_tdcc_tier_metrics & evaluate_tdcc_protection adapt dynamically
        # 15-tier: <10 = 10%, 10~50 = 10%, 50~100 = 5%, 100~200 = 5%, 200~400 = 5%, >=400 = 65%
        pct = [2.0, 5.0, 3.0, 2.0, 2.0, 2.0, 2.0, 2.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 50.0]
        cnt = [1000, 800, 300, 100, 80, 60, 40, 20, 120, 80, 40, 20, 10, 8, 50]
        row = {"week_date": "2026-12-18", "over_200_ratio": 70.0, "over_200_count": 128, "tiers_json": json.dumps({"pct": pct, "cnt": cnt})}
        self.assertEqual(extract_tdcc_tier_metrics(row, 50, 10), (80.0, 328, 10.0, 2100))
        self.assertEqual(extract_tdcc_tier_metrics(row, 400, 200), (65.0, 88, 30.0, 2600))

        hist = [dict(row, week_date=f"2026-12-{1+i:02d}") for i in range(5)]
        d_hi = evaluate_tdcc_protection(hist, ref_price=1200.0)
        self.assertEqual((d_hi["major_threshold"], d_hi["retail_threshold"]), (50, 10))
        self.assertEqual(d_hi["o200_ratio"], 80.0)
        self.assertEqual(d_hi["u10_ratio"], 10.0)
        self.assertIn(">50張", d_hi["banner_desc"])
        self.assertIn("<10張", d_hi["banner_desc"])

        d_lo = evaluate_tdcc_protection(hist, ref_price=40.0)
        self.assertEqual((d_lo["major_threshold"], d_lo["retail_threshold"]), (400, 200))
        self.assertEqual(d_lo["o200_ratio"], 65.0)
        self.assertEqual(d_lo["u10_ratio"], 30.0)

        # 3. Verify all 3 reports include 50/100 big buttons and auto-set initial tiers
        rep = ChipReporter(key_path="", output_dir="reports")
        disp_hi = {
            "date": "2026-12-18",
            "over_200_ratio": 70.0, "over_200_diff": 0.5, "over_200_count": 128, "over_200_count_diff": 2, "avg_shares_over_200": 500.0,
            "under_10_ratio": 10.0, "under_10_diff": -0.2, "under_10_count": 2100, "under_10_count_diff": -10, "avg_shares_under_10": 0.5,
            "trend_chart": {
                "dates": ["2026-12-11", "2026-12-18"],
                "over_200_pct": [69.5, 70.0], "under_10_pct": [10.2, 10.0],
                "over_200_cnt": [126, 128], "under_10_cnt": [2110, 2100],
                "prices": [1180.0, 1220.0], "tiers_pct": [pct, pct],
                "total_holders": [2728, 2728], "over_400_cnt": [88, 88], "count_is_estimated": [False, False],
            },
        }
        s1_hi = rep._build_dispersion_section("5274", disp_hi)
        self.assertIn("curBig = 50, curSmall = 10", s1_hi)
        self.assertIn('data-val="50"', s1_hi)
        self.assertIn('data-val="100"', s1_hi)
        self.assertIn("高價/千金", s1_hi)

        disp_lo = json.loads(json.dumps(disp_hi))
        disp_lo["trend_chart"]["prices"] = [39.0, 41.0]
        s1_lo = rep._build_dispersion_section("9933", disp_lo)
        self.assertIn("curBig = 400, curSmall = 200", s1_lo)

        with tempfile.TemporaryDirectory() as tmp:
            p_hi = generate_fubon_style_detail_page("5274", "信驊", [], [row], pd.DataFrame({"Close": [1200.0]}, index=pd.to_datetime(["2026-12-18"])), Path(tmp), "w.html")
            h_hi = p_hi.read_text(encoding="utf-8")
            self.assertIn("let curBig = 50;", h_hi)
            self.assertIn("let curSmall = 10;", h_hi)
            self.assertIn("setBig(50, this)", h_hi)
            self.assertIn("setBig(100, this)", h_hi)

            p_lo = generate_fubon_style_detail_page("9933", "中鼎", [], [row], pd.DataFrame({"Close": [40.0]}, index=pd.to_datetime(["2026-12-18"])), Path(tmp), "w.html")
            h_lo = p_lo.read_text(encoding="utf-8")
            self.assertIn("let curBig = 400;", h_lo)
            self.assertIn("let curSmall = 200;", h_lo)

        s3_html = build_html_report(
            "2026-12-22",
            [{"broker_name": "永豐金-匯立", "role": "神算", "proof": "測試"}],
            [], [], [], [], [],
            {"永豐金-匯立": []}, {"永豐金-匯立": []},
            {"5274": {"name": "信驊", "cap_yi": 3.8}},
            tdcc_chart_payload={"5274": {"sid": "5274", "name": "信驊", "major_threshold": 50, "retail_threshold": 10, "price_band_label": "高價/千金(≥500元)"}},
        )
        self.assertIn('data-val="50" onclick="setModalBig(50)"', s3_html)
        self.assertIn('data-val="100" onclick="setModalBig(100)"', s3_html)
        self.assertIn("modalBig = Number(d.major_threshold || 200);", s3_html)
        self.assertIn("modalSmall = Number(d.retail_threshold || 200);", s3_html)

    def test_fubon_trade_mail_parser_and_portfolio_sync(self) -> None:
        from src.trade_mail_sync import apply_fills_to_portfolio, parse_fubon_trade_html

        sample_html = """
        <html><body>
        <table>
          <tr class="bodynews">
            <td>2618長榮航</td><td>現買</td><td>5,000</td><td>45.15</td><td>225,750</td><td>o2183</td><td>10:35:30</td><td></td>
          </tr>
          <tr class="bodynews">
            <td>2618長榮航</td><td>現買</td><td>5,000</td><td>45.15</td><td>225,750</td><td>oE104</td><td>10:57:54</td><td></td>
          </tr>
          <tr class="bodynews">
            <td>3293鈊象</td><td>零買</td><td>200</td><td>820.00</td><td>164,000</td><td>o9001</td><td>11:00:00</td><td></td>
          </tr>
          <tr class="bodynews">
            <td>2301光寶科</td><td>資賣</td><td>2,000</td><td>215.00</td><td>430,000</td><td>o9002</td><td>11:10:00</td><td></td>
          </tr>
          <tr class="bodynews">
            <td>9933中鼎</td><td>券賣</td><td>1,000</td><td>60.00</td><td>60,000</td><td>o9003</td><td>11:20:00</td><td></td>
          </tr>
        </table>
        </body></html>
        """
        fills = parse_fubon_trade_html(sample_html, subject="富邦證券2026年12月24日證券成交回報")
        self.assertEqual(len(fills), 5)
        self.assertEqual(fills[0]["stock_id"], "2618")
        self.assertEqual(fills[0]["lots"], 5.0)
        self.assertEqual(fills[2]["lots"], 0.2)
        self.assertTrue(fills[4]["is_short"])

        base_portfolio = [
            {"stock_id": "9933", "name": "中鼎", "role": "hold", "lots": 6, "cost": 57.0},
            {"stock_id": "2301", "name": "光寶科", "role": "hold", "lots": 5, "cost": 250.0},
            {"stock_id": "3293", "name": "鈊象", "role": "watch_buy"},
        ]
        p1, st1, applied1, warns1 = apply_fills_to_portfolio(base_portfolio, fills, {"baseline_date": "2026-12-24", "processed_keys": []})
        by_id = {x["stock_id"]: x for x in p1}
        self.assertEqual(by_id["2618"]["role"], "hold")
        self.assertEqual(by_id["2618"]["lots"], 10)
        self.assertEqual(by_id["2618"]["cost"], 45.15)
        self.assertEqual(by_id["3293"]["role"], "hold")
        self.assertEqual(by_id["3293"]["lots"], 0.2)
        self.assertEqual(by_id["2301"]["lots"], 3)
        self.assertEqual(by_id["2301"]["cost"], 250.0)
        # Short sell must warn and NOT mutate 9933 long lots
        self.assertEqual(by_id["9933"]["lots"], 6)
        self.assertEqual(len(warns1), 1)
        self.assertIn("融券單", warns1[0])
        self.assertEqual(len(applied1), 4)

        # Deduplication: re-running same fills changes nothing
        p2, st2, applied2, warns2 = apply_fills_to_portfolio(p1, fills, st1)
        self.assertEqual(applied2, [])
        self.assertEqual(warns2, [])

        # Full sell converts hold -> watch_buy and clears lots/cost
        sell_all_html = '<table><tr class="bodynews"><td>2301光寶科</td><td>現賣</td><td>3,000</td><td>220.00</td><td>660,000</td><td>o9100</td><td>09:15:00</td><td></td></tr></table>'
        sell_all = parse_fubon_trade_html(sell_all_html, subject="富邦證券2026年12月25日證券成交回報")
        p3, _, applied3, warns3 = apply_fills_to_portfolio(p2, sell_all, st2)
        by_id3 = {x["stock_id"]: x for x in p3}
        self.assertEqual(by_id3["2301"]["role"], "watch_buy")
        self.assertNotIn("lots", by_id3["2301"])
        self.assertNotIn("cost", by_id3["2301"])
        self.assertEqual(len(applied3), 1)
        self.assertEqual(warns3, [])

    def test_expanded_17_etf_pool_and_track2_v_shape_strict(self) -> None:
        from src.etf_pool import DEFAULT_ETF_POOL, is_high_div_only_stock
        from src.screener import _passes_dual_track_strict, _passes_tdcc_b1_guard, run_strategy_backtest

        codes = {e["code"] for e in DEFAULT_ETF_POOL}
        self.assertEqual(len(DEFAULT_ETF_POOL), 17)
        for req_code in ("00713", "00918", "00929", "0056", "00919"):
            self.assertIn(req_code, codes)

        # 3005 神基 (2026-12-18): o2w=+0.71, o4w=+0.51, u2w=-0.72, u4w=-0.55, b20=+8.5, b60=-1.2, vr=1.56, streak=2+
        self.assertTrue(_passes_dual_track_strict(0.71, 0.51, -0.72, -0.55, 8.5, -1.2, 1.56, ma20_up=True, rise_streak=2, fall_streak=2))
        # 3706 神達 (2026-12-18): o2w=+0.76, o4w=+0.39, u2w=-0.76, u4w=-0.39, b20=+9.1, b60=-7.0, vr=1.32, streak=2+
        self.assertTrue(_passes_dual_track_strict(0.76, 0.39, -0.76, -0.39, 9.1, -7.0, 1.32, ma20_up=True, rise_streak=2, fall_streak=2))
        # Reject chasing high bias60 (> 5.0) or insufficient streak (< 2) on Track 2
        self.assertFalse(_passes_dual_track_strict(0.76, 0.39, -0.76, -0.39, 9.1, 6.5, 1.32, ma20_up=True, rise_streak=2, fall_streak=2))
        self.assertFalse(_passes_dual_track_strict(0.76, 0.39, -0.76, -0.39, 9.1, -2.0, 1.32, ma20_up=True, rise_streak=1, fall_streak=2))
        # Backward compat: Track 1 still passes without streak args
        self.assertTrue(_passes_dual_track_strict(0.5, 1.0, -0.2, -0.5, 2.5, 4.0, 1.2, ma20_up=True))

        # B1 high-div-only detection & TDCC guard
        self.assertTrue(is_high_div_only_stock([{"code": "00929"}]))
        self.assertTrue(is_high_div_only_stock(["00713", "00919"]))
        self.assertFalse(is_high_div_only_stock([{"code": "00981A"}, {"code": "00919"}]))
        self.assertFalse(is_high_div_only_stock([]))

        self.assertTrue(_passes_tdcc_b1_guard("solid", True))
        self.assertTrue(_passes_tdcc_b1_guard("turning", True))
        self.assertFalse(_passes_tdcc_b1_guard("neutral", True))
        self.assertFalse(_passes_tdcc_b1_guard("retail", True))
        self.assertTrue(_passes_tdcc_b1_guard("neutral", False))
        self.assertFalse(_passes_tdcc_b1_guard("retail", False))

        # Backtest returns T+3W (15D) keys
        class _EmptyBTDB:
            def get_tdcc_weekly_history(self, sid, limit=30):
                return []

        bt_empty = run_strategy_backtest(_EmptyBTDB(), {"1232": {"stock_name": "大統益", "etfs": [{"code": "00713"}]}}, {}, market_filter=False)
        for key in ("win_rate_3w", "avg_ret_3w", "n_3w", "pf_3w", "avg_mdd_3w", "worst_mdd_3w"):
            self.assertIn(key, bt_empty)

    def test_margin_5d_signal_overheated_pullback_and_strategy3_badge(self) -> None:
        from run_elite_broker_radar import _render_tdcc_cell
        from src.collector import classify_margin_5d_signal
        from src.screener import enrich_top_candidates_with_brokers, screen_overheated_pullback_watch

        # 1) Shared 5D margin classifier
        sig_bull = classify_margin_5d_signal({"margin_diff": -210, "margin_diff_5d": -420, "margin_balance": 2304, "short_diff_5d": 12, "short_margin_ratio": 1.87})
        self.assertTrue(sig_bull["available"])
        self.assertEqual(sig_bull["tone"], "bull")
        self.assertIn("✨5D資減", sig_bull["tags"])
        self.assertEqual(sig_bull["score_delta"], 4.0)

        sig_sq = classify_margin_5d_signal({"margin_diff": -100, "margin_diff_5d": -300, "margin_balance": 16724, "short_diff_5d": 400, "short_margin_ratio": 27.83}, has_cb=False)
        self.assertIn("✨5D資減", sig_sq["tags"])
        self.assertIn("🔥高券資比(27.8%)", sig_sq["tags"])

        sig_warn = classify_margin_5d_signal({"margin_diff": 200, "margin_diff_5d": 650, "margin_balance": 3000, "short_diff_5d": 0, "short_margin_ratio": 2.0})
        self.assertEqual(sig_warn["tone"], "warn")
        self.assertIn("⚠️5D資增過熱", sig_warn["tags"])
        self.assertEqual(sig_warn["score_delta"], -5.0)

        # 2) Overheated pullback watch: captures overheated strong-chip stock, skips normal bias20 stock & retail high-div-only stock
        dates = pd.bdate_range("2026-07-01", periods=100)
        closes_hot = [100.0] * 90 + [102.0, 104.0, 106.0, 109.0, 112.0, 115.0, 118.0, 120.0, 122.0, 125.0]
        vols_hot = [500_000.0] * 95 + [1_200_000.0] * 5
        df_hot = pd.DataFrame({"Open": closes_hot, "Close": closes_hot, "Volume": vols_hot}, index=dates)

        closes_norm = [100.0] * 95 + [101.0, 101.5, 102.0, 102.5, 103.0]
        df_norm = pd.DataFrame({"Open": closes_norm, "Close": closes_norm, "Volume": vols_hot}, index=dates)

        hist_solid = [
            {"week_date": dates[40 + i * 5].strftime("%Y-%m-%d"), "over_200_ratio": 70.0 + i * 0.4, "under_10_ratio": 25.0 - i * 0.4, "over_200_count": 200 + i, "under_10_count": 10000 - i * 100}
            for i in range(12)
        ]
        hist_retail = [
            {"week_date": dates[40 + i * 5].strftime("%Y-%m-%d"), "over_200_ratio": 60.0 + (0.0 if i < 7 else (i - 7) * 0.4), "under_10_ratio": 35.0 - (0.0 if i < 7 else (i - 7) * 0.4), "over_200_count": 200, "under_10_count": 9000 + i * 200}
            for i in range(12)
        ]

        class _MockOHDB:
            def get_tdcc_weekly_history(self, sid, limit=30):
                return hist_retail if sid == "3211" else hist_solid

        uni = {
            "3005": {"stock_name": "神基", "etfs": [{"code": "00713", "weight": 1.0}]},
            "9939": {"stock_name": "宏全", "etfs": [{"code": "00400A", "weight": 1.0}]},
            "3211": {"stock_name": "順達", "etfs": [{"code": "00929", "weight": 1.0}]},
        }
        ohlcv = {"3005": df_hot, "9939": df_norm, "3211": df_hot}
        fake_margin = {"iso_date": "2026-12-24", "margin_diff": -210, "margin_diff_5d": -420, "margin_balance": 2304, "short_diff_5d": 12, "short_margin_ratio": 27.83}
        with patch("src.screener.fetch_margin_trading", return_value=fake_margin), \
             patch("src.screener.fetch_active_cb_map", return_value={}):
            oh = screen_overheated_pullback_watch(_MockOHDB(), uni, ohlcv)
        oh_ids = [x["stock_id"] for x in oh]
        self.assertEqual(oh_ids, ["3005"])
        self.assertLessEqual(oh[0]["pullback_low"], oh[0]["pullback_high"])
        self.assertIn("✨5D資減", oh[0]["stage2_tags"])
        self.assertIn("🔥高券資比(27.8%)", oh[0]["stage2_tags"])

        # 3) Stage 2 enriches non-CB candidates with margin_summary
        cands = [{"stock_id": "1232", "stock_name": "大統益", "price": 174.0, "score": 80.0, "stage2_tags": []}]

        class _MockStage2DB:
            def get_smart_broker_backtest(self, sid):
                return []

        with patch("src.screener.fetch_historical_range_brokers", return_value={"top_buyers": []}), \
             patch("src.screener.fetch_margin_trading", return_value=fake_margin), \
             patch("src.screener.fetch_active_cb_map", return_value={}), \
             patch("src.screener.fetch_quarterly_financials", return_value={"available": False}):
            enrich_top_candidates_with_brokers(_MockStage2DB(), cands, top_n=1)
        self.assertTrue(cands[0]["margin_summary"]["available"])
        self.assertIn("✨5D資減", cands[0]["stage2_tags"])
        self.assertEqual(cands[0]["score"], 84.0)

        # 4) Strategy 3 TDCC cell renders 5D margin badge
        cell_html = _render_tdcc_cell({
            "sid": "3293", "tdcc_tone": "solid", "tdcc_label": "🏆 鐵板保護",
            "o200_ratio": 67.4, "o200_pos": 100.0, "u10_cnt_pos": 0.0, "u10_cnt_4w_pct": -2.7,
            "margin_tags": ["✨5D資減"], "margin_tone": "bull", "margin_compact": "資5D -120張(當日-30)｜券資比1.2%",
        }, has_chart=True)
        self.assertIn("✨5D資減", cell_html)
        self.assertIn("資5D -120張", cell_html)

    def test_4tier_dynamic_watchlist_carousel_and_mailer(self) -> None:
        from run_intraday_line import build_flex_dashboard
        from src.dynamic_watchlist import build_4tier_watchlist
        from src.mailer import ChipReportMailer
        from src.screener import save_latest_screener_picks

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            wl_path = tp / "watchlist.txt"
            wl_path.write_text("[全部]\n6782 視陽\n3005 神基\n3706 神達\n9933 中鼎\n", encoding="utf-8")

            elite_json = tp / "latest_elite_radar.json"
            elite_json.write_text(json.dumps({
                "trade_date": "2026-12-24",
                "champion_3c": [
                    {"sid": "3293", "name": "鈊象", "cap_yi": 28.2, "score": 150, "action_tone": "conflict", "action_label": "⚖️ 多空對作觀望"},
                    {"sid": "3044", "name": "健鼎", "cap_yi": 52.6, "score": 160, "action_tone": "strong_buy", "action_label": "🔴 建議買入", "avg_cost": 506.6},
                    {"sid": "9933", "name": "中鼎", "cap_yi": 20.0, "score": 155, "action_tone": "strong_buy", "action_label": "🔴 建議買入", "avg_cost": 56.4},
                    {"sid": "1476", "name": "儒鴻", "cap_yi": 27.4, "score": 150, "action_tone": "strong_buy", "action_label": "🔴 建議買入", "avg_cost": 390.3},
                    {"sid": "6472", "name": "保瑞", "cap_yi": 12.8, "score": 140, "action_tone": "pullback", "action_label": "🟠 拉回低接", "avg_cost": 364.1},
                ],
            }, ensure_ascii=False), encoding="utf-8")

            sc_json = tp / "latest_screener_picks.json"
            save_latest_screener_picks(
                "2026-12-24",
                [
                    {"stock_id": "3005", "stock_name": "神基", "cap_yi": 62.5, "score": 99.0, "tdcc_label": "🏆 鐵板保護"},
                    {"stock_id": "1232", "stock_name": "大統益", "cap_yi": 16.0, "score": 96.6, "tdcc_label": "🏆 鐵板保護"},
                    {"stock_id": "6670", "stock_name": "復盛應用", "cap_yi": 13.9, "score": 96.0, "tdcc_label": "🏆 鐵板保護"},
                    {"stock_id": "9939", "stock_name": "宏全", "cap_yi": 29.6, "score": 89.5, "tdcc_label": "🏆 鐵板保護"},
                ],
                out_path=sc_json,
                max_daily_picks=10,
                market_is_bull=False,
            )

            portfolio_items = [
                {"stock_id": "9933", "name": "中鼎", "role": "hold", "lots": 10, "cost": 57.92},
                {"stock_id": "2301", "name": "光寶科", "role": "watch_buy", "lots": 0},  # Cleared out -> MUST NOT appear in Tier 1
            ]

            pub = build_4tier_watchlist(
                watchlist_path=str(wl_path),
                portfolio_items=portfolio_items,
                elite_json_path=elite_json,
                screener_picks_path=sc_json,
                include_private_details=False,
            )
            # 1) Exact ordering & deduplication + backfill
            self.assertEqual([x["stock_id"] for x in pub["tiers"][1]], ["9933"])
            self.assertEqual([x["stock_id"] for x in pub["tiers"][2]], ["6782", "3005", "3706"])  # 9933 promoted to Tier 1
            # 3293 conflict excluded, 9933 skipped (already Tier 1), 3044 >35億 deferred -> 1476 & 6472 picked
            self.assertEqual([x["stock_id"] for x in pub["tiers"][3]], ["1476", "6472"])
            # 3005 skipped (already Tier 2) -> 1232 & 6670 picked with bear_market_watch=True
            self.assertEqual([x["stock_id"] for x in pub["tiers"][4]], ["1232", "6670"])
            self.assertTrue(all(x["bear_market_watch"] for x in pub["tiers"][4]))
            # Resonance badges on Tier 1/2
            self.assertIn("🎯神算共振", pub["tiers"][1][0]["resonance_badges"])
            self.assertIn("🔍週報共振", pub["tiers"][2][1]["resonance_badges"])
            # Privacy: NO lots or cost when include_private_details=False
            for row in pub["all_rows"]:
                self.assertNotIn("lots", row)
                self.assertNotIn("cost", row)

            # 2) LINE Flex Carousel check (must be carousel with size='mega', NOT 'giga', <50KB)
            priv = build_4tier_watchlist(
                watchlist_path=str(wl_path),
                portfolio_items=portfolio_items,
                elite_json_path=elite_json,
                screener_picks_path=sc_json,
                include_private_details=True,
            )
            fake_rows = [
                {**r, "price": 100.0, "prev_close": 98.0, "open": 99.0, "high": 101.0, "low": 98.0, "volume_lots": 1000, "ma5": 99.0, "ma20": 95.0, "ma60": 90.0}
                for r in priv["all_rows"]
            ]
            now_tw = datetime.datetime(2026, 12, 25, 10, 30, tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
            alt, flex = build_flex_dashboard(now_tw, "intraday", {"price": 23000.0, "prev_close": 22900.0}, fake_rows, {"market_summary": "震盪"}, tier_meta=priv["meta"])
            self.assertEqual(flex["type"], "carousel")
            self.assertEqual(len(flex["contents"]), 2)
            for b in flex["contents"]:
                self.assertEqual(b["size"], "mega")
            flex_bytes = len(json.dumps(flex, ensure_ascii=False).encode("utf-8"))
            self.assertLess(flex_bytes, 45000)

            # 3) Mailer 4-tier email groups files cleanly with zero duplicates
            rep_dir = tp / "reports"
            for sid in pub["all_ids"]:
                d = rep_dir / sid / "2026-12"
                d.mkdir(parents=True, exist_ok=True)
                (d / f"daily_report_{sid}_20261224.html").write_text("<html><title>T</title><body></body></html>", encoding="utf-8")
            mailer = ChipReportMailer(sender_email="t@example.com", app_password="x", recipient_email="r@example.com")
            with patch("src.mailer.smtplib.SMTP_SSL") as mock_smtp:
                ok = mailer.send_reports_email(
                    "20261224", mode="daily", reports_dir=rep_dir, watchlist_path=str(wl_path),
                    screener_picks_path=sc_json, use_dynamic_tiers=True, elite_json_path=elite_json, portfolio_items=portfolio_items,
                )
                self.assertTrue(ok)
                raw_msg = mock_smtp.return_value.__enter__.return_value.sendmail.call_args[0][2]
            import email as _em
            msg = _em.message_from_string(raw_msg)
            html_part = [p.get_payload(decode=True).decode("utf-8") for p in msg.walk() if p.get_content_type() == "text/html"][0]
            atts = [p.get_filename() for p in msg.walk() if p.get_filename()]
            for lbl in ("區段 1：庫存股", "區段 2：重點關注", "區段 3：神算推薦", "區段 4：籌碼週報推薦", "🔴月線下觀察"):
                self.assertIn(lbl, html_part)
            self.assertEqual(len(atts), len(set(atts)))
            self.assertEqual(len(atts), 8)

    def test_line_sender_avatar_payload_and_truncation(self) -> None:
        from unittest.mock import MagicMock
        from src.line_notifier import (
            DEFAULT_SENDER_ICON_URL,
            DEFAULT_SENDER_NAME,
            build_sender_payload,
            send_line_flex,
            send_line_push,
        )

        # Default payload uses JK golden bull avatar & name
        s_def = build_sender_payload()
        self.assertEqual(s_def["name"], DEFAULT_SENDER_NAME)
        self.assertEqual(s_def["iconUrl"], DEFAULT_SENDER_ICON_URL)

        # Truncation <= 20 chars & reject non-HTTPS icon URL
        s_long = build_sender_payload("這是一個超級無敵長超過二十個字元的發送者名稱測試", "http://insecure.example.com/a.png")
        self.assertEqual(len(s_long["name"]), 20)
        self.assertNotIn("iconUrl", s_long)

        # Opt-out works
        self.assertIsNone(build_sender_payload("", ""))

        # send_line_push and send_line_flex include sender field in API JSON
        ok_resp = MagicMock(status_code=200, text="{}")
        with patch("src.line_notifier.requests.post", return_value=ok_resp) as mock_post:
            res_p = send_line_push("測試", token="tok", user_id="uid", sender_name="JK 金牛盤中戰情")
            self.assertTrue(res_p["ok"])
            payload_p = mock_post.call_args.kwargs["json"]
            self.assertEqual(payload_p["messages"][0]["sender"]["name"], "JK 金牛盤中戰情")
            self.assertEqual(payload_p["messages"][0]["sender"]["iconUrl"], DEFAULT_SENDER_ICON_URL)

            res_f = send_line_flex("alt", {"type": "bubble", "body": {"type": "box", "layout": "vertical", "contents": []}}, token="tok", user_id="uid", sender_name="JK 金牛9933雷達")
            self.assertTrue(res_f["ok"])
            payload_f = mock_post.call_args.kwargs["json"]
            self.assertEqual(payload_f["messages"][0]["sender"]["name"], "JK 金牛9933雷達")
            self.assertEqual(payload_f["messages"][0]["sender"]["iconUrl"], DEFAULT_SENDER_ICON_URL)

    def test_etf_rebalance_distortion_and_spo_arb_guard(self) -> None:
        from src.collector import classify_margin_5d_signal
        from src.dynamic_watchlist import select_elite_top_picks
        from src.etf_rebalance_guard import evaluate_etf_rebalance_distortion

        # 1) 3706 神達 fingerprint: ETF passive absorption + foreign dump + non-CB SPO lock-up
        tdcc_3706 = [
            {"week_date": "2026-12-11", "over_200_ratio": 57.55, "over_200_count": 262},
            {"week_date": "2026-12-18", "over_200_ratio": 57.96, "over_200_count": 265},
            {"week_date": "2026-12-24", "over_200_ratio": 59.12, "over_200_count": 251},
        ]
        inst_3706 = {"trust_5d": 70243, "foreign_5d": -36914, "iso_date": "2026-12-24"}
        margin_3706 = {"margin_diff": -696, "margin_diff_5d": -2473, "margin_balance": 16724, "short_diff_5d": 4453, "short_margin_ratio": 27.83}

        m_sig = classify_margin_5d_signal(margin_3706, has_cb=False)
        self.assertTrue(m_sig["is_spo_arb"])
        self.assertEqual(m_sig["tone"], "warn")
        self.assertEqual(m_sig["score_delta"], -6.0)
        self.assertNotIn("✨5D資減", m_sig["tags"])
        self.assertTrue(any("現增/套利鎖價" in t for t in m_sig["tags"]))

        ed_3706 = evaluate_etf_rebalance_distortion("3706", tdcc_hist=tdcc_3706, inst_data=inst_3706, margin_data=margin_3706, has_cb=False, ref_date="2026-12-24")
        self.assertEqual(ed_3706["level"], "high")
        self.assertTrue(ed_3706["is_distorted"])
        self.assertTrue(ed_3706["is_spo_arb"])
        self.assertEqual(ed_3706["tag"], "⚠️ETF換股失真")
        self.assertEqual(ed_3706["score_penalty"], -18.0)

        # 2) 3260 威剛 & 2548 華固 also trigger high distortion
        ed_3260 = evaluate_etf_rebalance_distortion(
            "3260",
            tdcc_hist=[{"week_date": "2026-12-18", "over_200_ratio": 42.8, "over_200_count": 208}, {"week_date": "2026-12-24", "over_200_ratio": 45.72, "over_200_count": 200}],
            inst_data={"trust_5d": 23584, "foreign_5d": -7862},
            has_cb=True,
        )
        self.assertEqual(ed_3260["level"], "high")
        self.assertTrue(ed_3260["is_distorted"])

        # 3) 3005 神基 (holders expanded +7) -> only watch, NOT distorted
        ed_3005 = evaluate_etf_rebalance_distortion(
            "3005",
            tdcc_hist=[{"week_date": "2026-12-11", "over_200_ratio": 78.2, "over_200_count": 295}, {"week_date": "2026-12-18", "over_200_ratio": 78.6, "over_200_count": 293}, {"week_date": "2026-12-24", "over_200_ratio": 79.8, "over_200_count": 300}],
            inst_data={"trust_5d": 10914, "foreign_5d": -1582},
            has_cb=False,
        )
        self.assertEqual(ed_3005["level"], "watch")
        self.assertFalse(ed_3005["is_distorted"])
        self.assertEqual(ed_3005["tag"], "📌投信/ETF主導買盤")

        # 4) 6670 復盛應用 / 9933 中鼎 -> clean none
        ed_6670 = evaluate_etf_rebalance_distortion(
            "6670",
            tdcc_hist=[{"week_date": "2026-12-18", "over_200_ratio": 88.4, "over_200_count": 120}, {"week_date": "2026-12-24", "over_200_ratio": 88.9, "over_200_count": 121}],
            inst_data={"trust_5d": 114, "foreign_5d": 421},
            has_cb=True,
        )
        self.assertEqual(ed_6670["level"], "none")
        self.assertFalse(ed_6670["is_distorted"])

        # 5) select_elite_top_picks blocks etf_distorted=True items
        with tempfile.TemporaryDirectory() as tmp:
            ej = Path(tmp) / "elite.json"
            ej.write_text(json.dumps({
                "trade_date": "2026-12-24",
                "champion_3c": [
                    {"sid": "3706", "name": "神達", "cap_yi": 20.0, "score": 180, "action_tone": "strong_buy", "action_label": "🔴 建議買入", "etf_distorted": True},
                    {"sid": "1476", "name": "儒鴻", "cap_yi": 27.4, "score": 150, "action_tone": "strong_buy", "action_label": "🔴 建議買入", "etf_distorted": False},
                ],
            }, ensure_ascii=False), encoding="utf-8")
            sel, _, _ = select_elite_top_picks(elite_json_path=ej, limit=2)
            self.assertEqual([x["stock_id"] for x in sel], ["1476"])

    def test_unified_chip_events_spo_and_etf_dual_track(self) -> None:
        from datetime import date, datetime
        from src.chip_events import (
            _parse_twse_public_form_rows,
            evaluate_spo_context,
            evaluate_stock_chip_events,
        )
        from src.db import ChipDatabase
        from src.dynamic_watchlist import select_elite_top_picks, select_screener_top_picks
        from src.etf_pool import compute_etf_constituent_diffs
        from src.reporter import ChipReporter
        from run_intraday_line import _build_flex_stock_rows, _validate_flex_no_empty_text

        # 1) TWSE publicForm parsing + 3706 神達 SPO sell-pressure guard
        fake_payload = {
            "fields": [
                "序號", "抽籤日期", "證券名稱", "證券代號", "發行市場",
                "申購開始日", "申購結束日", "承銷股數", "實際承銷股數",
                "承銷價(元)", "實際承銷價(元)", "撥券日期(上市、上櫃日期)",
                "主辦券商", "申購股數", "總金額", "總合格件數", "中籤率(%)", "取消公開抽籤",
            ],
            "data": [
                ["5", "115/12/24", "神達", "3706", "上市增資", "115/12/18", "115/12/22", "10,200,000", "10,200,000", "52", "52", "116/01/05", "凱基", "1,000", "530,400,000", "140,486", "7.26", ""],
                ["9", "115/12/24", "某新股", "7899", "初上市", "115/12/18", "115/12/22", "5,000,000", "5,000,000", "100", "100", "116/01/05", "元大", "1,000", "0", "0", "1.0", ""],
            ],
        }
        spo_map = _parse_twse_public_form_rows(fake_payload)
        self.assertIn("3706", spo_map)
        self.assertNotIn("7899", spo_map)  # IPO excluded

        spo_3706 = evaluate_spo_context("3706", current_price=75.1, ref_date="2026-12-25", spo_map=spo_map)
        self.assertTrue(spo_3706["has_active_spo"])
        self.assertEqual(spo_3706["listing_date"], "2027-01-05")
        self.assertEqual(spo_3706["public_lots"], 10200)
        self.assertAlmostEqual(spo_3706["discount_pct"], -30.8, places=1)
        self.assertTrue(spo_3706["is_sell_pressure_guard"])
        self.assertEqual(spo_3706["score_penalty"], -8.0)
        self.assertTrue(spo_3706["is_line_alert"])

        # After T+3 (e.g. 2027-01-12), SPO guard clears automatically
        spo_after = evaluate_spo_context("3706", current_price=75.1, ref_date="2027-01-12", spo_map=spo_map)
        self.assertFalse(spo_after["has_active_spo"])
        self.assertFalse(spo_after["is_sell_pressure_guard"])

        # 2) Dated ETF snapshots preserve baseline + detect added / removed cleanly
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = ChipDatabase(db_path=str(Path(tmp) / "chips.db"))
            filler = [{"stock_id": str(5000 + i), "stock_name": f"F{i}", "weight": 1.8} for i in range(48)]
            db.save_etf_constituent_snapshot("0056", "2026-12-01", [
                {"stock_id": "2301", "stock_name": "光寶科", "weight": 2.5},
                {"stock_id": "9999", "stock_name": "測試舊", "weight": 1.2},
            ] + filler)
            db.save_etf_constituent_snapshot("0056", "2026-12-20", [
                {"stock_id": "2301", "stock_name": "光寶科", "weight": 2.6},
                {"stock_id": "3706", "stock_name": "神達", "weight": 1.5},
            ] + filler)
            diffs = compute_etf_constituent_diffs(db, ref_date=date(2026, 12, 25), etf_codes=["0056"])
            self.assertEqual(diffs["3706"][0]["action"], "added")
            self.assertEqual(diffs["3706"][0]["source"], "快照確認")
            self.assertEqual(diffs["9999"][0]["action"], "removed")

            # Track A + Track B merge prefers source="快照確認" & keeps Track B effective_date
            ann_events = [
                {"etf_code": "0056", "etf_name": "元大高股息", "stock_id": "3706", "action": "added", "effective_date": "2026-12-18", "source": "公告預告"},
                {"etf_code": "00919", "etf_name": "群益台灣精選高息", "stock_id": "3005", "action": "added", "effective_date": "2026-12-28", "source": "公告預告"},
            ]
            ce_3706 = evaluate_stock_chip_events(
                db, "3706", current_price=75.1, trade_date="2026-12-25",
                spo_map=spo_map, etf_diffs_map=diffs, announcement_events=ann_events,
                cb_ctx={"has_active_cb": False},
            )
            ch_3706 = ce_3706["etf"]["changes"][0]
            self.assertEqual(ch_3706["source"], "快照確認")
            self.assertEqual(ch_3706["effective_date"], "2026-12-18")
            self.assertTrue(ce_3706["skip_auto_pick"])
            self.assertIn("0056", ce_3706["line_alert_text"])
            self.assertIn("現增52元", ce_3706["line_alert_text"])

            # Pre-effective Track B alone keeps source="公告預告"
            ce_3005 = evaluate_stock_chip_events(
                db, "3005", current_price=122.5, trade_date="2026-12-25",
                spo_map={}, etf_diffs_map={}, announcement_events=ann_events,
                cb_ctx={"has_active_cb": False},
            )
            self.assertEqual(ce_3005["etf"]["changes"][0]["source"], "公告預告")
            self.assertIn("預告納入", ce_3005["line_alert_text"])

            # Strategy 1 3-in-1 card renders cleanly
            rep = ChipReporter(key_path="")
            card_html = rep._build_chip_events_section({"chip_events": ce_3706})
            self.assertIn("籌碼干擾事件雷達", card_html)
            self.assertIn("0056", card_html)
            self.assertIn("2027-01-05", card_html)
            self.assertIn("賣壓窗降級保護", card_html)

            # Tier 3 / Tier 4 skip spo_sell_pressure_guard=True and backfill
            ej = Path(tmp) / "elite.json"
            ej.write_text(json.dumps({
                "trade_date": "2026-12-24",
                "champion_3c": [
                    {"sid": "3706", "name": "神達", "cap_yi": 20.0, "score": 180, "action_tone": "strong_buy", "action_label": "🔴 建議買入", "spo_sell_pressure_guard": True},
                    {"sid": "6472", "name": "保瑞", "cap_yi": 12.0, "score": 140, "action_tone": "strong_buy", "action_label": "🔴 建議買入", "spo_sell_pressure_guard": False},
                ],
            }, ensure_ascii=False), encoding="utf-8")
            sel3, _, _ = select_elite_top_picks(elite_json_path=ej, limit=2)
            self.assertEqual([x["stock_id"] for x in sel3], ["6472"])

            sp = Path(tmp) / "picks.json"
            sp.write_text(json.dumps({
                "tdcc_week": "2026-12-24",
                "market_is_bull": True,
                "strict_picks": [
                    {"stock_id": "3706", "stock_name": "神達", "score": 99, "cap_yi": 20.0, "spo_sell_pressure_guard": True},
                    {"stock_id": "1232", "stock_name": "大統益", "score": 88, "cap_yi": 16.0, "spo_sell_pressure_guard": False},
                ],
            }, ensure_ascii=False), encoding="utf-8")
            sel4, _, _, _ = select_screener_top_picks(screener_picks_path=sp, limit=2)
            self.assertEqual([x["stock_id"] for x in sel4], ["1232"])

        # 3) LINE Flex zero-noise check
        base_row = {
            "stock_id": "3706", "name": "神達", "role": "watch_buy", "price": 75.1,
            "_chg": 2.1, "_pct": 2.88, "_pnl_pct": 0.0, "_pnl_amt": 0.0,
            "ma5": 73.0, "ma20": 70.0, "ma60": 68.0, "volume_lots": 18255,
            "intraday_ignition": {"est_vol_ratio": 1.2}, "line_event_alert": "",
        }
        now_tw = datetime(2026, 12, 25, 10, 0)
        rows_quiet = _build_flex_stock_rows(base_row, {}, now_tw, "intraday")
        rows_alert = _build_flex_stock_rows({**base_row, "line_event_alert": ce_3706["line_alert_text"]}, {}, now_tw, "intraday")
        self.assertEqual(len(rows_alert), len(rows_quiet) + 1)
        self.assertEqual(rows_alert[-1]["color"], "#B91C1C")
        self.assertEqual(_validate_flex_no_empty_text({"type": "box", "layout": "vertical", "contents": rows_alert}), [])

    def test_trade_sync_missing_state_guard_and_gdrive_root_resolution(self) -> None:
        from unittest.mock import MagicMock
        from src.gdrive_sync import GoogleDriveSync
        from src.trade_mail_sync import sync_portfolio_from_gmail

        # 1) Missing trade_sync_state.json MUST pause sync (never replay historical fills!)
        sample_pf = [{"stock_id": "9933", "name": "中鼎", "role": "hold", "lots": 10, "cost": 57.92}]
        with patch("src.trade_mail_sync._init_gdrive_client", return_value=None), \
             patch("src.trade_mail_sync._load_portfolio_and_state", return_value=(sample_pf, {"processed_keys": [], "_state_missing": True}, "env")), \
             patch("src.trade_mail_sync.fetch_fubon_trade_emails_imap") as mock_imap, \
             patch("src.trade_mail_sync._save_portfolio_and_state") as mock_save, \
             patch("src.trade_mail_sync.send_line_push") as mock_line:
            res = sync_portfolio_from_gmail(dry_run=False, notify_line=True)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "missing_sync_state")
        mock_imap.assert_not_called()
        mock_save.assert_not_called()
        mock_line.assert_called_once()
        self.assertIn("trade_sync_state.json", mock_line.call_args.args[0])

        # 2) GoogleDriveSync resolves canonical project folder when root_folder_id is omitted
        gd = GoogleDriveSync(dry_run=True)
        gd.root_folder_id = None
        gd.service = MagicMock()
        gd.service.files.return_value.list.return_value.execute.return_value = {
            "files": [{"id": "canonical-root-id", "name": gd.DEFAULT_PROJECT_FOLDER_NAME}]
        }
        resolved = gd._resolve_default_project_folder()
        self.assertEqual(resolved, "canonical-root-id")
        self.assertEqual(gd.root_folder_id, "canonical-root-id")

    def test_postmarket_4tier_radar_signal_and_flex_carousel(self) -> None:
        from run_postmarket_radar import (
            _validate_flex_no_empty_text,
            build_postmarket_radar_carousel,
            evaluate_postmarket_stock_signal,
            save_daily_radar_snapshot,
        )

        # 1) Traffic-light verdict rules
        sig_red_cb = evaluate_postmarket_stock_signal({
            "stock_id": "9933", "inst": {"total_net": 500},
            "margin": {"margin_diff": -600, "short_repay_today": 180, "short_repay_5d": 300},
            "cb": {"has_active_cb": True, "status_code": "arbitrage_pressure"},
        })
        self.assertEqual(sig_red_cb["level"], "red")

        sig_no_cb_repay = evaluate_postmarket_stock_signal({
            "stock_id": "2301", "inst": {"total_net": 500},
            "margin": {"margin_diff": -600, "short_repay_today": 200, "short_repay_5d": 600},
            "cb": {"has_active_cb": False, "status_code": ""},
        })
        self.assertNotEqual(sig_no_cb_repay["level"], "red")

        sig_cw_warn = evaluate_postmarket_stock_signal({
            "stock_id": "9933", "inst": {"total_net": 500},
            "margin": {"margin_diff": -200},
            "brokers": {"custom_watch": {"overall_tone": "warn"}},
        })
        self.assertEqual(sig_cw_warn["level"], "amber")
        self.assertIn("短打", sig_cw_warn["action_hint"])

        sig_red_dt = evaluate_postmarket_stock_signal({
            "stock_id": "3706", "inst": {"total_net": 1000},
            "margin": {"margin_diff": -200}, "brokers": {"day_trader_alert": True},
            "vwap_5d": 73.5,
        })
        self.assertEqual(sig_red_dt["level"], "red")
        self.assertIn("隔日沖", sig_red_dt["action_hint"])

        sig_red_etf = evaluate_postmarket_stock_signal({
            "stock_id": "3706", "inst": {"total_net": 5000},
            "chip_events": {"etf_distorted": True},
        })
        self.assertEqual(sig_red_etf["level"], "red")

        sig_green = evaluate_postmarket_stock_signal({
            "stock_id": "6670", "inst": {"total_net": 320},
            "margin": {"margin_diff": -120, "margin_diff_5d": -450}, "vwap_5d": 282.0,
        })
        self.assertEqual(sig_green["level"], "green")

        sig_amber = evaluate_postmarket_stock_signal({
            "stock_id": "6782", "inst": {"total_net": 0},
            "margin": {"margin_diff": 20}, "ma20": 325.0,
        })
        self.assertEqual(sig_amber["level"], "amber")

        # 2) save_daily_radar_snapshot strips private keys & merges same-date entries
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "latest_daily_radar.json"
            save_daily_radar_snapshot(
                {"9933": {"stock_id": "9933", "trade_date": "2026-12-25", "close": 59.7, "lots": 10, "cost": 57.92}},
                out_path=sp,
            )
            save_daily_radar_snapshot(
                {"2618": {"stock_id": "2618", "trade_date": "2026-12-25", "close": 45.2}},
                out_path=sp,
                merge_existing=True,
            )
            saved = json.loads(sp.read_text(encoding="utf-8"))
            self.assertEqual(set(saved["stocks"].keys()), {"9933", "2618"})
            self.assertNotIn("lots", saved["stocks"]["9933"])
            self.assertNotIn("cost", saved["stocks"]["9933"])

        # 3) Night-mode 2-card carousel validity (size="mega", URIs, zero private info, <30KB)
        tiers = {
            1: [{"stock_id": "9933", "name": "中鼎", "resonance_badges": []}],
            2: [{"stock_id": "3706", "name": "神達", "resonance_badges": []}],
            3: [{"stock_id": "1476", "name": "儒鴻", "resonance_badges": ["🎯神算共振"]}],
            4: [{"stock_id": "6670", "name": "復盛應用", "resonance_badges": []}],
        }
        snaps = {
            "9933": {"stock_id": "9933", "stock_name": "中鼎", "close": 59.7, "pct": 0.34, "inst": {"foreign_net": 500, "trust_net": 10, "total_net": 510}, "margin": {"available": True, "margin_diff": -300, "margin_diff_5d": -800}, "cb": {"has_active_cb": True}, "brokers": {"custom_watch": {"top_alerts": [{"broker_name": "富邦-基隆", "net_1d": 220}]}}, "chip_events": {"line_alert_text": ""}, "report_href": "reports/9933/2026-12/daily_report_9933_20261225.html"},
            "3706": {"stock_id": "3706", "stock_name": "神達", "close": 75.1, "pct": 2.88, "inst": {"foreign_net": -4000, "trust_net": 8000, "total_net": 4000}, "margin": {"available": True, "margin_diff": -800, "margin_diff_5d": -2400}, "brokers": {}, "chip_events": {"etf_distorted": True, "spo_guard": True, "line_alert_text": "⚡ 0056新納入(12/18) ・ 💸現增52元(-31%) 01/05上市"}, "report_href": "reports/3706/2026-12/daily_report_3706_20261225.html"},
            "1476": {"stock_id": "1476", "stock_name": "儒鴻", "close": 410.0, "pct": 1.2, "inst": {"foreign_net": 300, "trust_net": 50, "total_net": 350}, "margin": {"available": True, "margin_diff": -20, "margin_diff_5d": -50}, "brokers": {"top_buyer_1d": {"name": "永豐金-匯立", "net": 150}}, "chip_events": {"line_alert_text": ""}, "report_href": "reports/1476/2026-12/daily_report_1476_20261225.html"},
            "6670": {"stock_id": "6670", "stock_name": "復盛應用", "close": 290.0, "pct": 0.7, "inst": {"foreign_net": 200, "trust_net": 80, "total_net": 280}, "margin": {"available": True, "margin_diff": -10, "margin_diff_5d": -30}, "brokers": {}, "chip_events": {"line_alert_text": ""}, "report_href": "reports/6670/2026-12/daily_report_6670_20261225.html"},
        }
        alt, car, tally = build_postmarket_radar_carousel(
            "2026-12-25", tiers, snaps,
            {"elite_date": "2026-12-24", "screener_week": "2026-12-24", "screener_is_bull": False},
            market_regime={"available": True, "is_bull": False},
        )
        self.assertEqual(car["type"], "carousel")
        self.assertEqual([b["size"] for b in car["contents"]], ["mega", "mega"])
        self.assertEqual(tally, {"red": 1, "green": 3, "amber": 0})
        self.assertEqual(_validate_flex_no_empty_text(car), [])
        raw_js = json.dumps(car, ensure_ascii=False)
        self.assertLess(len(raw_js.encode("utf-8")), 30000)
        self.assertIn("daily_report_9933_20261225.html", raw_js)
        self.assertIn("0056新納入", raw_js)

    def test_etf_snapshot_integrity_transition_exiting_and_00919_2618(self) -> None:
        from datetime import date
        from src.chip_events import evaluate_stock_chip_events
        from src.db import ChipDatabase
        from src.etf_pool import (
            MAJOR_PASSIVE_ETF_SCHEDULES,
            _is_snapshot_diff_safe,
            compute_etf_constituent_diffs,
            should_refresh_etf_snapshot,
        )
        from run_postmarket_radar import evaluate_postmarket_stock_signal

        # 1) Legacy truncated 40-stock 0056 snapshot with bogus self-row 0056 MUST be rejected
        bad_prev = [{"stock_id": "0056", "stock_name": "元大高股息", "weight": 0.04}] + [
            {"stock_id": str(1000 + i), "stock_name": f"S{i}", "weight": 2.0} for i in range(39)
        ]
        good_now = [{"stock_id": str(1000 + i), "stock_name": f"S{i}", "weight": 1.8} for i in range(55)]
        self.assertFalse(_is_snapshot_diff_safe("0056", bad_prev, good_now, expected_min_count=48))

        # 2) should_refresh_etf_snapshot stays active through 00919's 8-trading-day transition on 2026-12-25
        etf_00919 = next(e for e in MAJOR_PASSIVE_ETF_SCHEDULES if e["code"] == "00919")
        self.assertTrue(should_refresh_etf_snapshot(etf_00919, "2026-12-16", ref_date=date(2026, 12, 25)))

        # 3) 00919 transition sell-down (1.47% -> 0.44%) detects `exiting` & merges with Track B `removed`
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = ChipDatabase(db_path=str(Path(tmp) / "chips.db"))
            prev_919 = [{"stock_id": "2618", "stock_name": "長榮航", "weight": 1.47}] + [
                {"stock_id": str(2000 + i), "stock_name": f"C{i}", "weight": 2.0} for i in range(47)
            ]
            now_919 = [{"stock_id": "2618", "stock_name": "長榮航", "weight": 0.44}] + [
                {"stock_id": str(2000 + i), "stock_name": f"C{i}", "weight": 2.0} for i in range(47)
            ]
            db.save_etf_constituent_snapshot("00919", "2026-12-16", prev_919)
            db.save_etf_constituent_snapshot("00919", "2026-12-25", now_919)
            diffs = compute_etf_constituent_diffs(db, ref_date=date(2026, 12, 25), etf_codes=["00919"])
            self.assertEqual(diffs["2618"][0]["action"], "exiting")

            ann = [{
                "etf_code": "00919", "etf_name": "群益台灣精選高息", "stock_id": "2618",
                "action": "removed", "effective_date": "2026-12-17", "source": "公告確認",
            }]
            ce_2618 = evaluate_stock_chip_events(
                db, "2618", current_price=45.15, trade_date="2026-12-25",
                spo_map={}, etf_diffs_map=diffs, announcement_events=ann, cb_ctx={"has_active_cb": False},
            )
            ch0 = ce_2618["etf"]["changes"][0]
            self.assertEqual(ch0["action"], "removed")
            self.assertEqual(ch0["source"], "公告確認+快照驗證")
            self.assertIn("過渡出清中", ch0["label"])
            self.assertTrue(ce_2618["etf_removed_or_exiting"])
            self.assertIn("00919剔除", ce_2618["line_alert_text"])

            # 4) Post-market radar flags 2618 RED while ETF removal sell-down is active
            sig_2618 = evaluate_postmarket_stock_signal({
                "stock_id": "2618", "inst": {"total_net": 100}, "margin": {"margin_diff": -50},
                "chip_events": {"etf_removed_or_exiting": True},
            })
            self.assertEqual(sig_2618["level"], "red")
            self.assertIn("ETF剔除過渡賣壓", sig_2618["action_hint"])

    def test_audit_p0_p1_regressions_and_real_contracts(self) -> None:
        import subprocess
        import sqlite3
        from datetime import date
        from run_elite_broker_radar import apply_chip_event_guardrails, derive_action_advice
        from src.chip_events import _extract_stock_ids_from_clause
        from src.custom_broker_watch import _query_db_broker_1d_5d
        from src.db import ChipDatabase
        from src.dynamic_watchlist import select_elite_top_picks
        from src.etf_pool import compute_etf_constituent_diffs

        # 1) Lightweight import isolation (yfinance/pandas/numpy blocked)
        code = (
            "import sys\n"
            "for m in ('yfinance','pandas','numpy'):\n"
            "    sys.modules[m] = None\n"
            "import run_intraday_line\n"
            "from src.picks_io import load_latest_screener_picks_meta\n"
            "from src.dynamic_watchlist import build_4tier_watchlist\n"
            "print('LIGHTWEIGHT_OK')\n"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}")
        self.assertIn("LIGHTWEIGHT_OK", proc.stdout)

        # 2) Real producer -> consumer contract test using derive_action_advice() outputs
        def _make_item(sid: str, name: str, cap: float, score: float, **kw):
            it = {"sid": sid, "name": name, "cap_yi": cap, "score": score, "broker_count": 2, "purity": 70.0, "net_wan": 6000.0, "tdcc_tone": "solid", "cb_tone": "neutral", "cost_gap_pct": 1.0}
            it.update(kw)
            lbl, tone, reason = derive_action_advice(it, is_buy=True)
            it.update({"action_label": lbl, "action_tone": tone, "action_reason": reason})
            return it

        c_avoid = _make_item("1111", "避開股", 15.0, 200.0, cb_tone="danger")
        c_neutral = _make_item("2222", "對作股", 15.0, 190.0, sell_conflict_wan=-8000.0)
        c_watch = _make_item("3333", "觀望股", 15.0, 180.0, cb_tone="warn")
        c_buy = _make_item("4444", "買入股", 15.0, 150.0, cost_gap_pct=1.0)
        c_dip = _make_item("5555", "低接股", 15.0, 145.0, cost_gap_pct=8.0)
        c_track = _make_item("6666", "追蹤股", 15.0, 140.0, broker_count=1, purity=50.0, net_wan=1000.0)
        self.assertEqual(c_avoid["action_tone"], "avoid")
        self.assertEqual(c_neutral["action_tone"], "neutral")
        self.assertEqual(c_watch["action_tone"], "watch")
        self.assertEqual(c_buy["action_tone"], "strong_buy")
        self.assertEqual(c_dip["action_tone"], "buy_dip")
        self.assertEqual(c_track["action_tone"], "track")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ej = Path(tmp) / "elite.json"
            ej.write_text(json.dumps({"trade_date": "2026-12-25", "champion_3c": [c_avoid, c_neutral, c_watch, c_track, c_dip, c_buy]}, ensure_ascii=False), encoding="utf-8")
            sel, _, all_q = select_elite_top_picks(elite_json_path=ej, limit=3)
            self.assertEqual([x["stock_id"] for x in sel], ["4444", "5555", "6666"])
            self.assertEqual(all_q, {"4444", "5555", "6666"})

        # 3) apply_chip_event_guardrails penalizes & downgrades distorted/SPO champions and re-sorts
        g_etf = {**_make_item("7777", "失真股", 15.0, 180.0), "etf_distorted": True, "etf_dist_reason": "ETF換股被動"}
        g_spo = {**_make_item("8888", "現增股", 15.0, 170.0), "spo_sell_pressure_guard": True}
        g_ok = _make_item("9999", "乾淨股", 15.0, 120.0)
        champs = [g_etf, g_spo, g_ok]
        apply_chip_event_guardrails([champs], champion_3c=champs)
        self.assertEqual(g_etf["score"], 162.0)  # penalized ONCE despite appearing in both lists
        self.assertEqual(g_etf["action_tone"], "watch")
        self.assertEqual(g_spo["score"], 162.0)
        self.assertEqual(g_spo["action_tone"], "watch")
        self.assertEqual([x["sid"] for x in champs][0], "9999")

        # 4) Track B StockResolver (`code_to_name` / `name_to_code`) extraction works on real class
        from src.stock_resolver import StockResolver
        res = StockResolver()
        self.assertTrue(len(res.code_to_name) > 500)
        sids = _extract_stock_ids_from_clause("新增長榮航、神達(3706)", res.name_to_code, set(res.code_to_name.keys()))
        self.assertIn("3706", sids)
        self.assertIn("2618", sids)

        # 5) Multi-day ETF transition diff keeps pre-rebalance baseline (12/16) even after 12/25 & 12/26 snapshots
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = ChipDatabase(db_path=str(Path(tmp) / "chips.db"))
            base_919 = [{"stock_id": "2618", "stock_name": "長榮航", "weight": 1.47}] + [{"stock_id": str(2000 + i), "stock_name": f"C{i}", "weight": 2.0} for i in range(47)]
            mid_919 = [{"stock_id": "2618", "stock_name": "長榮航", "weight": 0.65}] + [{"stock_id": str(2000 + i), "stock_name": f"C{i}", "weight": 2.0} for i in range(47)]
            now_919 = [{"stock_id": "2618", "stock_name": "長榮航", "weight": 0.44}] + [{"stock_id": str(2000 + i), "stock_name": f"C{i}", "weight": 2.0} for i in range(47)]
            db.save_etf_constituent_snapshot("00919", "2026-12-16", base_919)
            db.save_etf_constituent_snapshot("00919", "2026-12-25", mid_919)
            db.save_etf_constituent_snapshot("00919", "2026-12-26", now_919)
            diffs = compute_etf_constituent_diffs(db, ref_date=date(2026, 12, 26), etf_codes=["00919"])
            self.assertEqual(diffs["2618"][0]["action"], "exiting")
            self.assertEqual(diffs["2618"][0]["prev_snapshot_date"], "2026-12-16")

        # 6) Custom broker watchdog 14-day freshness filter actually excludes stale ledger rows
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db_p = Path(tmp) / "cbw.db"
            conn = sqlite3.connect(str(db_p))
            conn.execute("CREATE TABLE broker_daily_ledger (stock_id TEXT, trade_date TEXT, broker_name TEXT, net_shares INTEGER)")
            conn.execute("INSERT INTO broker_daily_ledger VALUES ('9933', '2026-11-01', '測試-分點', 500)")
            conn.execute("INSERT INTO broker_daily_ledger VALUES ('9933', '2026-12-24', '測試-分點', 120)")
            conn.commit()
            conn.close()

            class _DBWrap:
                def __init__(self, p):
                    self.db_path = p

            d1, d5 = _query_db_broker_1d_5d(_DBWrap(db_p), "9933", "2026-12-24", ["測試-分點"])
            self.assertEqual(d1["測試-分點"], 120)
            self.assertEqual(d5["測試-分點"], 120)  # stale 2026-11-01 (53d old) MUST be excluded

    def test_direct_src_cli_entrypoints_without_pythonpath(self) -> None:
        import os
        import subprocess

        clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        cli_checks = [
            [sys.executable, "src/gdrive_sync.py", "--help"],
            [sys.executable, "src/gdrive_sync.py", "--dry-run", "--backup-db"],
            [sys.executable, "src/line_notifier.py", "--help"],
            [sys.executable, "src/dynamic_watchlist.py"],
            [sys.executable, "src/mailer.py", "--help"],
            [sys.executable, "src/portal_builder.py", "--help"],
            [sys.executable, "src/trade_mail_sync.py", "--help"],
        ]
        for cmd in cli_checks:
            proc = subprocess.run(cmd, env=clean_env, capture_output=True, text=True, check=False)
            self.assertEqual(
                proc.returncode,
                0,
                msg=f"CLI failed: {' '.join(cmd)}\nstdout={proc.stdout}\nstderr={proc.stderr}",
            )

    def test_finmind_quarterly_margin_guard_and_cache(self) -> None:
        from src.collector import evaluate_quarterly_margin_trend
        from src.db import ChipDatabase
        from src.reporter import ChipReporter

        # 1) Revenue YoY +22% vs GM -2.2pp MUST trigger danger profit divergence
        qs_div = [
            {"date": "2026-03-31", "quarter": "2026Q1", "gross_margin_pct": 25.0, "operating_margin_pct": 12.0, "eps": 2.1},
            {"date": "2026-06-30", "quarter": "2026Q2", "gross_margin_pct": 26.0, "operating_margin_pct": 13.0, "eps": 2.4},
            {"date": "2026-09-30", "quarter": "2026Q3", "gross_margin_pct": 23.8, "operating_margin_pct": 10.5, "eps": 1.9},
        ]
        ev_div = evaluate_quarterly_margin_trend(qs_div, rev_yoy=22.0)
        self.assertTrue(ev_div["profit_divergence_warn"])
        self.assertEqual(ev_div["tone"], "danger")
        self.assertEqual(ev_div["tag"], "🚨營收獲利背離")

        # 2) Consecutive 2-quarter GM decline MUST trigger warn even without rev_yoy
        qs_drop2 = [
            {"date": "2026-03-31", "quarter": "2026Q1", "gross_margin_pct": 28.0, "operating_margin_pct": 15.0, "eps": 2.5},
            {"date": "2026-06-30", "quarter": "2026Q2", "gross_margin_pct": 26.5, "operating_margin_pct": 13.5, "eps": 2.2},
            {"date": "2026-09-30", "quarter": "2026Q3", "gross_margin_pct": 25.5, "operating_margin_pct": 12.0, "eps": 2.0},
        ]
        ev_drop2 = evaluate_quarterly_margin_trend(qs_drop2)
        self.assertTrue(ev_drop2["profit_divergence_warn"])
        self.assertEqual(ev_drop2["gm_streak_down"], 2)
        self.assertEqual(ev_drop2["tone"], "warn")

        # 3) Improving gross + operating margin with positive EPS -> bull
        qs_bull = [
            {"date": "2026-06-30", "quarter": "2026Q2", "gross_margin_pct": 24.0, "operating_margin_pct": 12.0, "eps": 2.1},
            {"date": "2026-09-30", "quarter": "2026Q3", "gross_margin_pct": 25.9, "operating_margin_pct": 15.1, "eps": 3.27},
        ]
        ev_bull = evaluate_quarterly_margin_trend(qs_bull)
        self.assertTrue(ev_bull["three_rates_improving"])
        self.assertEqual(ev_bull["tone"], "bull")
        self.assertEqual(ev_bull["tag"], "💎三率改善")

        # 4) Empty input stays unavailable (never fakes 0%)
        self.assertFalse(evaluate_quarterly_margin_trend([])["available"])

        # 5) 30-day SQLite cache round-trip
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = ChipDatabase(db_path=str(Path(tmp) / "qf.db"))
            db.save_quarterly_financials_cache("2301", {"quarters": qs_bull, "source": "finmind"})
            cached = db.get_quarterly_financials_cache("2301", ttl_days=30)
            self.assertIsNotNone(cached)
            self.assertEqual(cached["quarters"][-1]["quarter"], "2026Q3")

        # 6) Reporter prompt & 0-token fallback include Fact-vs-Inference + Bull-vs-Bear debate
        rep = ChipReporter(key_path="", ai_policy="local")
        sample_metrics = {
            "stock_id": "2301",
            "stock_name": "光寶科",
            "trade_date": "2026-12-24",
            "reference_price": 215.0,
            "institutional_summary": {"foreign_buy_net": 1000, "investment_trust_net": 200, "dealer_net": 0, "institutional_total_net": 1200},
            "margin_summary": {"margin_diff": -300, "margin_balance": 10000, "short_margin_ratio": 5.0},
            "quarterly_financials": ev_div,
            "windows_metrics": {1: {"vwap_buy_cost": 214.0, "bias_pct": 0.4, "top_buyers": [], "top_sellers": []}, 5: {"vwap_buy_cost": 210.0, "bias_pct": 2.3, "top_buyers": [], "top_sellers": []}},
        }
        prompt_daily = rep.build_prompt(sample_metrics, mode="daily")
        prompt_weekly = rep.build_prompt(sample_metrics, mode="weekly")
        fb_daily = rep._generate_fallback_markdown(sample_metrics, mode="daily")
        self.assertIn("多空強制辯論", prompt_daily)
        self.assertIn("嚴格區分【客觀事實", prompt_daily)
        self.assertIn("多空強制辯論", prompt_weekly)
        self.assertIn("季報毛利/營益/EPS=", prompt_daily)
        self.assertIn("多空強制辯論", fb_daily)
        self.assertIn("營收獲利背離", fb_daily)

    def test_earnings_call_diff_cli_and_monthly_github_radar(self) -> None:
        import io
        from scripts.earnings_call_diff import main as ec_main
        import run_monthly_health_check as mhc

        # 1) On-demand earnings call diff CLI (offline --no-ai mode)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            tp = Path(tmp)
            q2 = tp / "q2.md"
            q3 = tp / "q3.md"
            out_dir = tp / "out"
            q2.write_text("毛利率目標維持 26%~27%\n展望下半年 AI 伺服器拉貨強勁\n資本支出預計 50 億元\n", encoding="utf-8")
            q3.write_text("毛利率受匯率壓力影響降至 24.5%\n存貨調整已近尾聲\n", encoding="utf-8")
            rc = ec_main(["--stock", "2301", "--prev", str(q2), "--curr", str(q3), "--prev-label", "2026Q2", "--curr-label", "2026Q3", "--out-dir", str(out_dir), "--no-ai"])
            self.assertEqual(rc, 0)
            mds = list(out_dir.glob("diff_2301_*.md"))
            htmls = list(out_dir.glob("diff_2301_*.html"))
            self.assertEqual(len(mds), 1)
            self.assertEqual(len(htmls), 1)
            md_txt = mds[0].read_text(encoding="utf-8")
            self.assertIn("2026Q2", md_txt)
            self.assertIn("本季未再提", md_txt)
            self.assertIn("籌碼與季報交叉背景", md_txt)

        # 2) Monthly GitHub ecosystem radar (mocked OK + spam filter + outage returns WARN, never FAIL)
        class _FakeResp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def _fake_urlopen(req, timeout=12):
            u = req.full_url if hasattr(req, "full_url") else str(req)
            if "/releases/latest" in u:
                return _FakeResp(json.dumps({"tag_name": "v2.0.0", "published_at": "2026-12-20T00:00:00Z"}).encode("utf-8"))
            if "/search/repositories" in u:
                return _FakeResp(json.dumps({"items": [
                    {"full_name": "spam/crypto-bot", "stargazers_count": 9999, "description": "binance trading bot", "html_url": "https://github.com/spam/crypto-bot"},
                    {"full_name": "reputable/tw-fin", "stargazers_count": 1200, "description": "Taiwan stock earnings research", "html_url": "https://github.com/reputable/tw-fin"},
                ]}).encode("utf-8"))
            return _FakeResp(json.dumps({"stargazers_count": 3000, "pushed_at": "2026-12-25T00:00:00Z"}).encode("utf-8"))

        with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            res_ok = mhc.check_github_ecosystem_radar(Path("."), skip_live=False)
        self.assertEqual(res_ok["status"], "PASS")
        self.assertTrue(any("reputable/tw-fin" in d for d in res_ok["details"]))
        self.assertFalse(any("crypto-bot" in d for d in res_ok["details"]))

        with patch("urllib.request.urlopen", side_effect=OSError("rate limited")):
            res_down = mhc.check_github_ecosystem_radar(Path("."), skip_live=False)
        self.assertEqual(res_down["status"], "WARN")

    def test_sbl_deal_forensics_all_archetypes_and_radar_integration(self) -> None:
        from src.collector import _parse_roc_date_to_iso
        from src.signals import analyze_sbl_deal_forensics, classify_sbl, merge_thresholds
        from run_postmarket_radar import (
            evaluate_postmarket_stock_signal,
            _build_stock_block,
            _validate_flex_no_empty_text,
        )

        # 1) ROC date parsing
        self.assertEqual(_parse_roc_date_to_iso("115年12月28日"), "2026-12-28")
        self.assertEqual(_parse_roc_date_to_iso("bad"), "")

        # 2) Real 9933 2026-12-28 benchmark -> internal_rollover
        payload_rollover = {
            "available": True,
            "api_ok": True,
            "target_date": "2026-12-28",
            "deals_on_date": [
                {
                    "trade_date": "2026-12-28",
                    "deal_type": "議借",
                    "lots": 6141,
                    "fee_rate_pct": 0.01,
                    "close_price": 57.60,
                    "due_date_roc": "116年06月28日",
                    "term_days": 182,
                }
            ],
            "recent_deals": [
                {"trade_date": "2026-12-24", "deal_type": "議借", "lots": 2542, "fee_rate_pct": 0.37, "close_price": 58.40, "term_days": 182},
                {"trade_date": "2026-12-08", "deal_type": "議借", "lots": 2990, "fee_rate_pct": 0.78, "close_price": 60.00, "term_days": 182},
            ],
        }
        sbl_9933 = {
            "sbl_borrow_balance": 86527,
            "sbl_borrow_diff": 6112,
            "sbl_sell_balance": 9616,
            "sbl_sell_diff": 0,
            "sbl_sell_today": 0,
        }
        f_roll = analyze_sbl_deal_forensics(sbl_9933, payload_rollover, ref_price=57.60, prev_borrow_diff=-4946)
        self.assertTrue(f_roll["available"])
        self.assertEqual(f_roll["code"], "internal_rollover")
        self.assertEqual(f_roll["tone"], "neutral")
        self.assertAlmostEqual(f_roll["notional_yi"], 3.54, places=2)
        self.assertEqual(f_roll["daily_fee_ntd"], 97)
        self.assertTrue(f_roll["is_rollover_pair"])

        # classify_sbl must rewrite 💣借券備戰 -> 🔄低息議借調帳
        th = merge_thresholds(None)
        sbl_with_f = {**sbl_9933, "deal_forensics": f_roll}
        cls_roll = classify_sbl(sbl_with_f, inst_net=0, vol_lots=5000, th=th, has_inst=True)
        self.assertEqual(cls_roll["code"], "sbl_rollover")
        self.assertIn("低息", cls_roll["label"])

        # 3) active_short_raid
        payload_raid = {
            "available": True,
            "api_ok": True,
            "target_date": "2026-12-28",
            "deals_on_date": [
                {"trade_date": "2026-12-28", "deal_type": "競價", "lots": 1200, "fee_rate_pct": 1.80, "close_price": 100.0, "due_date_roc": "116年06月28日", "term_days": 182}
            ],
            "recent_deals": [],
        }
        sbl_raid = {"sbl_borrow_balance": 5000, "sbl_borrow_diff": 1200, "sbl_sell_balance": 2000, "sbl_sell_diff": 600, "sbl_sell_today": 800}
        f_raid = analyze_sbl_deal_forensics(sbl_raid, payload_raid, ref_price=100.0)
        self.assertEqual(f_raid["code"], "active_short_raid")
        self.assertEqual(f_raid["tone"], "bear")
        cls_raid = classify_sbl({**sbl_raid, "deal_forensics": f_raid}, inst_net=-500, vol_lots=3000, th=th, has_inst=True)
        self.assertEqual(cls_raid["code"], "double_short")
        self.assertIn("1.80%", cls_raid["desc"])

        # 4) high_cost_prep
        payload_prep = {
            "available": True,
            "api_ok": True,
            "target_date": "2026-12-28",
            "deals_on_date": [
                {"trade_date": "2026-12-28", "deal_type": "議借", "lots": 1500, "fee_rate_pct": 1.63, "close_price": 58.6, "due_date_roc": "116年06月02日", "term_days": 182}
            ],
            "recent_deals": [],
        }
        sbl_prep = {"sbl_borrow_balance": 10000, "sbl_borrow_diff": 1500, "sbl_sell_balance": 1000, "sbl_sell_diff": 0, "sbl_sell_today": 0}
        f_prep = analyze_sbl_deal_forensics(sbl_prep, payload_prep, ref_price=58.6)
        self.assertEqual(f_prep["code"], "high_cost_prep")
        self.assertEqual(f_prep["tone"], "warn")

        # 5) normal_institutional_sbl
        payload_norm = {
            "available": True,
            "api_ok": True,
            "target_date": "2026-12-28",
            "deals_on_date": [
                {"trade_date": "2026-12-28", "deal_type": "議借", "lots": 2542, "fee_rate_pct": 0.37, "close_price": 58.4, "due_date_roc": "116年06月24日", "term_days": 182}
            ],
            "recent_deals": [],
        }
        sbl_norm = {"sbl_borrow_balance": 80415, "sbl_borrow_diff": 2542, "sbl_sell_balance": 9616, "sbl_sell_diff": 5, "sbl_sell_today": 5}
        f_norm = analyze_sbl_deal_forensics(sbl_norm, payload_norm, ref_price=58.4)
        self.assertEqual(f_norm["code"], "normal_institutional_sbl")

        # 6) Unavailable graceful degradation (no fake fee rates)
        f_na = analyze_sbl_deal_forensics(sbl_9933, {"available": False, "deals_on_date": [], "error": "timeout"})
        self.assertFalse(f_na["available"])
        self.assertTrue(f_na["attempted"])
        self.assertNotIn("weighted_fee_pct", f_na)

        # 7) Postmarket radar integration & Flex validation
        base_snap = {
            "stock_id": "9933", "stock_name": "中鼎", "close": 57.6, "pct": -1.3,
            "inst": {"foreign_net": 100, "trust_net": 0, "total_net": 100},
            "margin": {"available": True, "margin_diff": -50, "margin_diff_5d": -200, "short_repay_today": 0, "short_repay_5d": 0},
            "brokers": {"custom_watch": {"overall_tone": "neutral", "top_alerts": []}},
            "cb": {"has_active_cb": False},
            "chip_events": {},
            "whale_intent": {"detected": False},
            "report_href": "",
        }
        snap_roll = {**base_snap, "sbl": {"forensics_code": f_roll["code"], "forensics_tone": f_roll["tone"], "forensics_line": f_roll["line_compact_text"]}}
        sig_roll = evaluate_postmarket_stock_signal(snap_roll)
        self.assertNotEqual(sig_roll["level"], "red")

        snap_raid = {**base_snap, "sbl": {"forensics_code": f_raid["code"], "forensics_tone": f_raid["tone"], "forensics_line": f_raid["line_compact_text"]}}
        sig_raid = evaluate_postmarket_stock_signal(snap_raid)
        self.assertEqual(sig_raid["level"], "red")
        self.assertIn("高息借券實質空襲", sig_raid["reasons"])

        snap_prep = {**base_snap, "sbl": {"forensics_code": f_prep["code"], "forensics_tone": f_prep["tone"], "forensics_line": f_prep["line_compact_text"]}}
        sig_prep = evaluate_postmarket_stock_signal(snap_prep)
        self.assertEqual(sig_prep["level"], "amber")

        for sn, sg in ((snap_roll, sig_roll), (snap_raid, sig_raid), (snap_prep, sig_prep)):
            block = _build_stock_block({"stock_id": "9933", "name": "中鼎"}, sn, sg)
            self.assertEqual(_validate_flex_no_empty_text(block), [])

    def test_red_team_truth_table_and_gate6_invariants(self) -> None:
        from run_postmarket_radar import (
            build_daily_radar_entry,
            evaluate_postmarket_stock_signal,
            _build_stock_block,
        )
        from src.signals import analyze_sbl_deal_forensics
        from src.etf_rebalance_guard import evaluate_etf_rebalance_distortion
        from src.collector import _clean_news_title, _is_duplicate_title, _NOISE_PATTERNS
        from src.chip_events import evaluate_stock_chip_events
        from src.whale_intent import detect_whale_intent
        from scripts.sanity_gate import check_radar_and_html_semantic_truth
        import run_intraday_line as ril

        # 1) Seller sign normalization (never '+310' for seller)
        ent = build_daily_radar_entry(
            "3005",
            "神基",
            {
                "trade_date": "2026-12-29",
                "reference_price": 127.0,
                "windows_metrics": {
                    1: {
                        "top_buyers": [{"broker_name": "永豐金證券", "net_shares": 1270, "ratio": 10.0, "tags": []}],
                        "top_sellers": [{"broker_name": "凱基-台南", "net_shares": 310, "ratio": 3.0, "tags": []}],
                        "behavior_flags": [],
                    },
                    5: {},
                },
            },
        )
        self.assertEqual(ent["brokers"]["top_seller_1d"]["net"], -310)
        sig_clean = evaluate_postmarket_stock_signal(ent)
        blk_clean = _build_stock_block({"stock_id": "3005", "name": "神基"}, ent, sig_clean)
        self.assertIn("賣 凱基-台南-310", json.dumps(blk_clean, ensure_ascii=False))
        self.assertNotIn("賣 凱基-台南+310", json.dumps(blk_clean, ensure_ascii=False))

        # 2) Truth table: ETF-only vs SPO-only vs BOTH (never mix copy)
        base = {
            "stock_id": "2301", "stock_name": "光寶科", "close": 230.0, "pct": 6.7,
            "inst": {"foreign_net": -1446, "trust_net": 6433, "total_net": 5459},
            "margin": {"available": True, "margin_diff": -323, "margin_diff_5d": -436, "short_repay_today": 0, "short_repay_5d": 0, "is_spo_arb": False},
            "brokers": {"custom_watch": {"overall_tone": "neutral", "top_alerts": []}, "day_trader_alert": False},
            "cb": {"has_active_cb": False, "status_code": "none", "total_outstanding_yi": 0.0},
            "sbl": {},
            "whale_intent": {"detected": False},
            "report_href": "",
        }
        sig_etf = evaluate_postmarket_stock_signal({**base, "chip_events": {"etf_distorted": True, "spo_guard": False}})
        self.assertIn("ETF被動換股失真", sig_etf["action_hint"])
        self.assertNotIn("現增", sig_etf["action_hint"])
        self.assertNotIn("撥券", sig_etf["action_hint"])

        sig_spo = evaluate_postmarket_stock_signal({**base, "chip_events": {"etf_distorted": False, "spo_guard": True}})
        self.assertIn("現增", sig_spo["action_hint"])
        self.assertNotIn("換股", sig_spo["action_hint"])

        sig_both = evaluate_postmarket_stock_signal({**base, "chip_events": {"etf_distorted": True, "spo_guard": True}})
        self.assertIn("ETF換股失真", sig_both["action_hint"])
        self.assertIn("現增", sig_both["action_hint"])

        # 3) CB repay self-consistency: today=23 must NOT say 待單日<100張
        snap_cb = {
            **base,
            "stock_id": "9933",
            "cb": {"has_active_cb": True, "status_code": "arbitrage_pressure", "total_outstanding_yi": 41.0},
            "margin": {"available": True, "margin_diff": 127, "margin_diff_5d": 1463, "short_repay_today": 23, "short_repay_5d": 1014, "is_spo_arb": False},
            "chip_events": {},
        }
        sig_cb = evaluate_postmarket_stock_signal(snap_cb)
        self.assertNotIn("待單日<100張", sig_cb["action_hint"])
        self.assertIn("5D券償", sig_cb["action_hint"])

        # 4) cw_tone=danger outranks day_trader_alert (6670 Fubon Neihu fix)
        snap_6670 = {
            **base,
            "stock_id": "6670",
            "chip_events": {},
            "brokers": {
                "day_trader_alert": True,
                "day_trader_names": ["凱基-台北"],
                "custom_watch": {"overall_tone": "danger", "top_alerts": [{"broker_name": "富邦-內湖", "net_1d": -20, "tone": "danger"}]},
            },
        }
        sig_6670 = evaluate_postmarket_stock_signal(snap_6670)
        self.assertIn("富邦-內湖", sig_6670["action_hint"])

        # 5) Green verdict precision: +1 lot inst & 0 margin must NOT say 資減沉澱
        snap_1lot = {
            **base,
            "inst": {"foreign_net": 1, "trust_net": 0, "total_net": 1},
            "margin": {"available": True, "margin_diff": 0, "margin_diff_5d": 0, "short_repay_today": 0, "short_repay_5d": 0, "is_spo_arb": False},
            "chip_events": {},
        }
        self.assertNotEqual(evaluate_postmarket_stock_signal(snap_1lot)["level"], "green")

        # 6) Daytrader tag filter excludes pure foreign quant brokers (美林 / 麥格理)
        ent_ml = build_daily_radar_entry(
            "2301",
            "光寶科",
            {
                "trade_date": "2026-12-29",
                "reference_price": 230.0,
                "windows_metrics": {
                    1: {
                        "top_buyers": [{"broker_name": "美林", "net_shares": 767, "ratio": 3.97, "tags": ["假外資/短線量化"]}],
                        "top_sellers": [],
                        "behavior_flags": ["⚠️ 隔日沖/短線量化分點佔比偏高"],
                    },
                    5: {},
                },
            },
        )
        self.assertFalse(ent_ml["brokers"]["day_trader_alert"])

        # 7) SBL multi-deal notional parity (no 2.4x inflation!) & rollover ratio guard
        f_multi = analyze_sbl_deal_forensics(
            {"sbl_borrow_balance": 60000, "sbl_borrow_diff": 500, "sbl_sell_today": 100, "sbl_sell_diff": 10},
            {
                "available": True,
                "deals_on_date": [
                    {"trade_date": "2026-12-29", "deal_type": "議借", "lots": 200, "fee_rate_pct": 0.30, "close_price": 230.0, "term_days": 182},
                    {"trade_date": "2026-12-29", "deal_type": "議借", "lots": 283, "fee_rate_pct": 0.30, "close_price": 230.0, "term_days": 182},
                ],
                "recent_deals": [],
            },
            ref_price=230.0,
            prev_borrow_diff=-3321,
        )
        self.assertEqual(f_multi["displayed_lots"], 483)
        self.assertAlmostEqual(f_multi["notional_yi"], 483 * 1000 * 230 / 1e8, places=2)
        self.assertFalse(f_multi["is_rollover_pair"])  # 483 < 0.25 * 3321

        # 8) etf_rebalance_guard handles explicit None & 2W-only divergence label
        ed_2w = evaluate_etf_rebalance_distortion(
            "9999",
            tdcc_hist=[
                {"over_200_ratio": 50.0, "over_200_count": 100},
                {"over_200_ratio": 50.8, "over_200_count": 95},
                {"over_200_ratio": 51.3, "over_200_count": 90},
            ],
            inst_data={"trust_5d": 5000, "foreign_5d": -3000},
            margin_data={"margin_diff_5d": None, "margin_diff": -800, "short_diff_5d": 1200, "short_margin_ratio": 20.0},
            has_cb=False,
        )
        self.assertTrue(ed_2w["is_spo_arb"])
        self.assertIn("2W", ed_2w["reason"])

        # 9) CB unavailable must NOT emit 無流通CB
        ce_na = evaluate_stock_chip_events(
            db=None,
            stock_id="9933",
            current_price=58.0,
            trade_date="2026-12-29",
            cb_ctx={"has_active_cb": False, "cb_available": False, "status_code": "unavailable", "tag": "⚠️ CB資料暫缺"},
            spo_map={},
            etf_diffs_map={},
            announcement_events=[],
        )
        self.assertNotIn("無流通CB", ce_na["ai_summary_text"])
        self.assertIn("資料暫缺", ce_na["ai_summary_text"])
        self.assertTrue(any("CB資料暫缺" in b.get("text", "") for b in ce_na["compact_badges"]))

        # 10) Whale intent blocks is_spo_arb & ignores stale T-1 ledger
        wi_blk = detect_whale_intent(
            "3706", close=70.0, vwap_5d=70.0, ma20=65.0,
            top_buyers_5d=[{"broker_name": "富邦", "net_shares": 600, "purity_pct": 90.0}],
            etf_distortion={"is_distorted": False, "is_spo_arb": True},
        )
        self.assertFalse(wi_blk["detected"])
        self.assertIn("現增", wi_blk["blocked_reason"])

        # 11) Intraday holiday MA guard (2027-01-04 must NOT double-count 2026-12-31 close 100.0)
        hist_bars = [(f"2026-12-{d:02d}", 90.0) for d in (24, 25, 28, 29, 30)] + [("2026-12-31", 100.0)]
        ma5, _, _ = ril._recompute_mas(hist_bars, prev_close=100.0, live_price=105.0, today_iso="2027-01-04")
        # Correct last 5 closes: 90, 90, 90, 100, 105 -> avg = 95.0 (buggy double-count gave 97.0)
        self.assertAlmostEqual(ma5, 95.0, places=2)

        # 12) Intraday ignition oversold crash must NOT say 高檔爆量警戒
        ign_low = ril.evaluate_intraday_ignition(
            {"price": 85.0, "prev_close": 90.0, "open": 89.0, "ma5": 88.0, "ma20": 100.0, "volume_lots": 5000, "vol_ma5_prev": 1000},
            ril.datetime.datetime(2026, 12, 29, 13, 30, tzinfo=ril.TW_TZ),
            "postclose",
        )
        self.assertNotIn("高檔", ign_low["label"])
        self.assertIn("低檔爆量殺盤", ign_low["label"])

        # 13) Tier 4 bear_market_watch fallback badge must be 🔴月線觀察
        fb_ins = ril.build_fallback_card_insights(
            ril.datetime.datetime(2026, 12, 29, 10, 30, tzinfo=ril.TW_TZ),
            "intraday", None,
            [{"stock_id": "6670", "name": "復盛應用", "price": 280.0, "prev_close": 282.0, "role": "watch_buy", "bear_market_watch": True, "ma5": 285.0, "ma20": 295.0, "ma60": 300.0}],
            [], [],
        )
        self.assertEqual(fb_ins["stocks"]["6670"]["badge"], "🔴月線觀察")
        self.assertEqual(fb_ins["stocks"]["6670"]["tone"], "danger")

        # 14) News hygiene (noise, PUA, 10-char prefix dedup)
        self.assertIn("分時圖", _NOISE_PATTERNS)
        self.assertIn("強強滾", _NOISE_PATTERNS)
        self.assertNotIn("\ue19d", _clean_news_title("其他\ue19d明事項"))
        self.assertTrue(_is_duplicate_title("晨暉更名保瑞威德健康A公告", ["晨暉更名保瑞威德健康B公告"]))

        # 15) broker_tags mutual exclusion (foreign_institutions ∩ discretionary_known_brokers == ∅)
        bt = json.loads(Path("data/broker_tags.json").read_text(encoding="utf-8"))
        self.assertEqual(set(bt["foreign_institutions"]) & set(bt["discretionary_known_brokers"]), set())

        # 16) Gate 6 catches deliberate contradictions
        bad_radar = {
            "trade_date": "2026-12-29",
            "stocks": {
                "2301": {
                    **base,
                    "chip_events": {"etf_distorted": True, "spo_guard": False, "compact_badges": [{"text": "📅0056換股期(12/18)"}]},
                }
            },
        }
        bad_html = {"2301": '<div class="hero-decision banner-bull"><div class="hero-title">🔥</div><div class="hero-desc">可持續偏多操作</div></div><div>近5日累計 +-48 張</div>'}
        g6_errs = check_radar_and_html_semantic_truth(
            bad_radar,
            html_by_sid=bad_html,
            etf_events=[{"etf_code": "0056", "effective_date": "2026-12-18", "transition_end": "2026-12-28"}],
            broker_tags={"foreign_institutions": ["美商高盛"], "discretionary_known_brokers": ["美商高盛"]},
        )
        self.assertTrue(any("外資與委外代操" in e for e in g6_errs))
        self.assertTrue(any("已過期" in e for e in g6_errs))
        self.assertTrue(any("Hero 橫幅" in e for e in g6_errs))
        self.assertTrue(any("雙重正負號" in e for e in g6_errs))

        # 17) Period-separated ETF announcement regex matches 納入...。刪除...
        import re as _re
        scan_t = "00919納入漢唐、瑞儀。刪除長榮、陽明"
        m_a = _re.search(r"(?:納入|新增)(.*?)(?:刪除|剔除|$)", scan_t)
        self.assertIsNotNone(m_a)
        self.assertIn("漢唐", m_a.group(1))
        self.assertNotIn("長榮", m_a.group(1))

        # 18) SBL fallback HTML multi-deal notional matches displayed total lots
        from src.reporter import ChipReporter
        rep = ChipReporter(key_path="", ai_policy="local")
        fb_m = {
            "stock_id": "2301", "stock_name": "光寶科", "trade_date": "2026-12-29", "reference_price": 230.0,
            "institutional_summary": {"institutional_total_net": -500},
            "margin_summary": {"margin_diff": -100, "margin_balance": 8000, "short_margin_ratio": 5.0},
            "sbl_summary": {"sbl_borrow_balance": 60000, "sbl_borrow_diff": 500, "sbl_sell_balance": 4000, "sbl_sell_diff": 0, "deal_forensics": f_multi},
            "windows_metrics": {1: {"vwap_buy_cost": 229.0, "bias_pct": 0.4, "top_buyers": [], "top_sellers": []}, 5: {"vwap_buy_cost": 225.0, "bias_pct": 2.2, "top_buyers": [], "top_sellers": []}},
        }
        fb_md = rep._generate_fallback_markdown(fb_m, mode="daily")
        self.assertIsNone(_re.search(r"(?<!淨買)賣超\s+-500", fb_md))
        self.assertIn("合計賣超 500 張", fb_md)
        html_out = rep.build_dashboard_html(fb_m, fb_md, mode="daily", ai_source_label="local")
        self.assertIn("合計 <b>483 張</b>", html_out)

    def test_moneydj_multi_mirror_failover_and_circuit_breaker(self) -> None:
        """驗證 MoneyDJ 6 鏡像池遇 410 熔斷、連線異常自動切換並記憶偏好鏡像，且 5 支程式碼無硬編碼已下線網址。"""
        from unittest.mock import MagicMock, patch
        import requests as _req
        import src.collector as _col

        called_urls = []

        def fake_get(url, headers=None, timeout=15):
            called_urls.append(url)
            if _col.MONEYDJ_MIRRORS[0] in url:
                m = MagicMock()
                m.status_code = 410
                m.content = b""
                return m
            if _col.MONEYDJ_MIRRORS[1] in url:
                raise _req.ConnectionError("mock mirror timeout/reset")
            m = MagicMock()
            m.status_code = 200
            m.content = b"<html>" + (b"x" * 300) + b"</html>"
            return m

        _col.reset_moneydj_mirror_state()
        try:
            with patch("src.collector.requests.get", side_effect=fake_get), patch("src.collector.time.sleep"):
                r1 = _col.fetch_moneydj_get("/z/zc/zco/zco_9933_1.djhtm")
                self.assertIsNotNone(r1)
                self.assertEqual(r1.status_code, 200)
                self.assertIn(_col.MONEYDJ_MIRRORS[0], _col._DEAD_MONEYDJ_MIRRORS)
                self.assertEqual(_col._PREFERRED_MONEYDJ_MIRROR, _col.MONEYDJ_MIRRORS[2])

                called_urls.clear()
                r2 = _col.fetch_moneydj_get("/z/zc/zcl/zcl.djhtm?a=9933")
                self.assertIsNotNone(r2)
                self.assertEqual(r2.status_code, 200)
                self.assertEqual(len(called_urls), 1)
                self.assertIn(_col.MONEYDJ_MIRRORS[2], called_urls[0])
        finally:
            _col.reset_moneydj_mirror_state()

        # Verify no retired hardcoded fubon-ebrokerdj URL remains in the 5 upgraded files
        for rel in (
            "src/collector.py",
            "run_elite_broker_radar.py",
            "run_ctci_postmarket_radar.py",
            "src/stock_resolver.py",
            "src/reporter.py",
        ):
            src_txt = Path(rel).read_text(encoding="utf-8")
            self.assertNotIn("https://fubon-ebrokerdj.fbs.com.tw", src_txt, f"Hardcoded retired URL found in {rel}")

    def test_range_swing_dna_and_60d_box_zones(self) -> None:
        """驗證低價穩健波段 DNA 濾網與 60D 箱型四段燈號（含破箱防接刀防呆）。"""
        from src.range_swing import (
            STYLE_SMALLCAP,
            STYLE_STEADY,
            classify_steady_low_price_dna,
            compute_60d_range_profile,
        )

        # 1) 2618-like steady low-price stock (large cap, <=100, amp <=3.5%, dt <40%, clean CB, inst bull)
        dna_ok = classify_steady_low_price_dna(
            price=47.5, avg_amp_60d=2.1, dt_ratio=24.0,
            cb_status_code="none", cb_tone="", etf_distorted=False, spo_guard=False,
            tdcc_tone="neutral", inst_bullish=True, cap_yi=540.0,
        )
        self.assertTrue(dna_ok["is_steady_low_price"])
        self.assertEqual(dna_ok["style_track"], STYLE_STEADY)
        self.assertEqual(dna_ok["style_badge"], "🛡️低價穩健")
        self.assertEqual(dna_ok["steady_bonus"], 9.0)  # +6 (20~80) +3 (amp<=2.5)

        # 2) Rejected cases: >100 NTD / amp >3.5% / dt >=40% / CB arbitrage / ETF distorted
        self.assertFalse(classify_steady_low_price_dna(price=120.0, avg_amp_60d=2.0, inst_bullish=True)["is_steady_low_price"])
        self.assertFalse(classify_steady_low_price_dna(price=45.0, avg_amp_60d=4.2, inst_bullish=True)["is_steady_low_price"])
        self.assertFalse(classify_steady_low_price_dna(price=45.0, avg_amp_60d=2.0, dt_ratio=42.0, inst_bullish=True)["is_steady_low_price"])
        self.assertFalse(classify_steady_low_price_dna(price=45.0, avg_amp_60d=2.0, cb_status_code="arbitrage_pressure", inst_bullish=True)["is_steady_low_price"])
        self.assertFalse(classify_steady_low_price_dna(price=45.0, avg_amp_60d=2.0, etf_distorted=True, inst_bullish=True)["is_steady_low_price"])
        small_only = classify_steady_low_price_dna(price=180.0, avg_amp_60d=4.0, cap_yi=20.0, tdcc_tone="solid")
        self.assertEqual(small_only["style_track"], STYLE_SMALLCAP)
        self.assertEqual(small_only["style_badge"], "🚀小股本爆發")

        # 3) 60D Box four zones: buy / mid / sell / breakdown_caution
        base_h = [50.0] * 59
        base_l = [40.0] * 59
        base_c = [45.0] * 59
        rp_buy = compute_60d_range_profile(base_h + [42.0], base_l + [41.0], base_c + [41.5], ma20=44.0, ma60=43.0)
        self.assertTrue(rp_buy["available"])
        self.assertEqual(rp_buy["zone_code"], "buy_zone")
        self.assertIn("🟢下緣低接區", rp_buy["line_compact_text"])

        rp_mid = compute_60d_range_profile(base_h + [46.0], base_l + [44.5], base_c + [45.5], ma20=45.0, ma60=44.0)
        self.assertEqual(rp_mid["zone_code"], "mid_zone")

        rp_sell = compute_60d_range_profile(base_h + [49.0], base_l + [47.5], base_c + [48.5], ma20=45.0, ma60=44.0)
        self.assertEqual(rp_sell["zone_code"], "sell_zone")
        self.assertIn("🔴上緣獲利區", rp_sell["line_compact_text"])

        rp_bad_chip = compute_60d_range_profile(base_h + [41.5], base_l + [40.5], base_c + [41.0], chip_weak=True)
        self.assertEqual(rp_bad_chip["zone_code"], "breakdown_caution")
        rp_break = compute_60d_range_profile(base_h + [39.5], base_l + [38.5], base_c + [39.0])
        self.assertEqual(rp_break["zone_code"], "breakdown_caution")

    def test_watchlist_range_tag_and_dual_track_4tier_selection(self) -> None:
        """驗證 @range 標籤解析、雙軌 1穩健+1爆發 配額與缺額遞補、及日報 HTML/LINE 渲染。"""
        import tempfile
        from src.dynamic_watchlist import select_elite_top_picks, select_screener_top_picks
        from src.reporter import ChipReporter
        from src.stock_resolver import load_watchlist, load_watchlist_with_tags
        from run_postmarket_radar import _build_stock_block, evaluate_postmarket_stock_signal

        # 1) Live watchlist.txt parses 2618 as @range
        wl_ents = load_watchlist_with_tags("watchlist.txt", mode="daily")
        by_id = {e["stock_id"]: e for e in wl_ents}
        self.assertIn("2618", by_id)
        self.assertTrue(by_id["2618"]["is_range"])
        self.assertIn("2618", load_watchlist("watchlist.txt", mode="daily"))

        with tempfile.TemporaryDirectory() as td:
            ep = Path(td) / "elite.json"
            ep.write_text(json.dumps({
                "trade_date": "2026-12-31",
                "champion_3c": [
                    {"sid": "1111", "name": "飆股甲", "cap_yi": 18.0, "score": 92.0, "action_tone": "strong_buy", "action_label": "建議買入", "is_steady_low_price": False},
                    {"sid": "2222", "name": "飆股乙", "cap_yi": 22.0, "score": 88.0, "action_tone": "strong_buy", "action_label": "建議買入", "is_steady_low_price": False},
                    {"sid": "2618", "name": "長榮航", "cap_yi": 540.0, "score": 80.0, "action_tone": "buy_dip", "action_label": "拉回低接", "is_steady_low_price": True, "style_track": "steady_low_price", "style_badge": "🛡️低價穩健"},
                ],
            }, ensure_ascii=False), encoding="utf-8")
            t3, _, _ = select_elite_top_picks(elite_json_path=ep, limit=2)
            self.assertEqual([x["stock_id"] for x in t3], ["2618", "1111"])

            sp = Path(td) / "screener.json"
            sp.write_text(json.dumps({
                "tdcc_week": "2026-12-25",
                "market_is_bull": True,
                "strict_picks": [
                    {"stock_id": "3333", "stock_name": "小飆A", "cap_yi": 15.0, "score": 95.0, "is_steady_low_price": False},
                    {"stock_id": "4444", "stock_name": "小飆B", "cap_yi": 25.0, "score": 90.0, "is_steady_low_price": False},
                ],
                "steady_picks": [
                    {"stock_id": "5555", "stock_name": "穩健甲", "cap_yi": 300.0, "score": 78.0, "steady_bonus": 9.0, "is_steady_low_price": True, "style_track": "steady_low_price", "style_badge": "🛡️低價穩健"},
                ],
            }, ensure_ascii=False), encoding="utf-8")
            t4, _, _, _ = select_screener_top_picks(screener_picks_path=sp, limit=2)
            self.assertEqual([x["stock_id"] for x in t4], ["5555", "3333"])

            # Fallback when steady track is empty -> fills both slots with smallcap momentum
            sp_fb = Path(td) / "screener_fb.json"
            sp_fb.write_text(json.dumps({
                "tdcc_week": "2026-12-25",
                "market_is_bull": True,
                "strict_picks": [
                    {"stock_id": "3333", "stock_name": "小飆A", "cap_yi": 15.0, "score": 95.0},
                    {"stock_id": "4444", "stock_name": "小飆B", "cap_yi": 25.0, "score": 90.0},
                ],
                "steady_picks": [],
            }, ensure_ascii=False), encoding="utf-8")
            t4_fb, _, _, _ = select_screener_top_picks(screener_picks_path=sp_fb, limit=2)
            self.assertEqual([x["stock_id"] for x in t4_fb], ["3333", "4444"])

        # 2) HTML dashboard card & postmarket LINE block show 60D box info
        sample_rs = {
            "available": True, "is_steady_low_price": True, "style_badge": "🛡️低價穩健",
            "box_low_60d": 42.0, "box_high_60d": 48.5, "pos_pct": 92.0, "avg_amp_60d": 2.1,
            "buy_zone_low": 42.0, "buy_zone_high": 43.95, "sell_zone_low": 46.88, "sell_zone_high": 48.5,
            "ma20": 45.3, "ma60": 44.7, "zone_code": "sell_zone", "zone_label": "🔴上緣獲利區", "zone_tone": "warn",
            "line_compact_text": "🔁箱型 42.00~48.50(位階92%)｜🔴上緣獲利區",
        }
        rep = ChipReporter(key_path="", ai_policy="local")
        card_html = rep._build_range_swing_section({"is_range_watch": True, "range_swing": sample_rs})
        self.assertIn("60D 箱型區間與來回操作儀表", card_html)
        self.assertIn("🔁常駐區間股", card_html)
        self.assertIn("🛡️低價穩健", card_html)
        snap = {"stock_id": "2618", "stock_name": "長榮航", "close": 48.3, "pct": 1.7, "range_swing": sample_rs}
        blk = _build_stock_block({"stock_id": "2618", "name": "長榮航", "is_range": True}, snap, evaluate_postmarket_stock_signal(snap))
        self.assertIn("🔁箱型 42.00~48.50(位階92%)｜🔴上緣獲利區", json.dumps(blk, ensure_ascii=False))

    def test_tdcc_52w_lifecycle_all_stages_and_db_isolation(self) -> None:
        from src.db import ChipDatabase
        from src.tdcc_protection import evaluate_tdcc_52w_lifecycle

        def _mk_dates(n: int = 52):
            base = datetime.date(2025, 12, 26)
            return [(base + datetime.timedelta(days=7 * i)).isoformat() for i in range(n)]

        dates = _mk_dates(52)

        # 1) stealth_accumulation (modeled on 1303 2026-04: >400 high & rising, holders falling, price flat/low-mid of 52W range)
        h_acc = []
        for i, d in enumerate(dates):
            o4 = 74.0 + i * 0.08 if i < 40 else 77.2 + (i - 40) * 0.22
            hd = 180000 - i * 300 if i < 40 else 168000 - (i - 40) * 900
            if i < 10:
                pr = 96.0 - i * 1.0  # earlier 52W high at 96 so current ~88 sits mid-range
            elif i < 40:
                pr = 82.0 + (i % 6) * 0.6
            else:
                pr = 84.0 + (i - 40) * 0.4
            h_acc.append({"week_date": d, "over_400_ratio": round(o4, 2), "total_holders": int(hd), "close_price": round(pr, 2)})
        r_acc = evaluate_tdcc_52w_lifecycle(h_acc)
        self.assertTrue(r_acc["available"])
        self.assertEqual(r_acc["lifecycle_code"], "stealth_accumulation")
        self.assertFalse(r_acc["is_top_divergence"])

        # 2) locked_markup (price surging >+20%, >400 holds near peak, holders flat)
        h_mark = []
        for i, d in enumerate(dates):
            o4 = 72.0 + i * 0.15 if i < 40 else 78.0 + (i - 40) * 0.05
            hd = 160000 - i * 100
            pr = 90.0 if i < 40 else 90.0 + (i - 40) * 3.2
            h_mark.append({"week_date": d, "over_400_ratio": round(o4, 2), "total_holders": int(hd), "close_price": round(pr, 2)})
        r_mark = evaluate_tdcc_52w_lifecycle(h_mark)
        self.assertEqual(r_mark["lifecycle_code"], "locked_markup")

        # 3) top_divergence (modeled on 2308 2026-05: price high, >400 dropping, holders exploding)
        h_div = []
        for i, d in enumerate(dates):
            o4 = 83.0 - (0.0 if i < 40 else (i - 40) * 0.25)
            hd = 100000 if i < 40 else 100000 + (i - 40) * 3500
            pr = 1200.0 + i * 18.0
            h_div.append({"week_date": d, "over_400_ratio": round(o4, 2), "total_holders": int(hd), "close_price": round(pr, 2)})
        r_div = evaluate_tdcc_52w_lifecycle(h_div)
        self.assertEqual(r_div["lifecycle_code"], "top_divergence")
        self.assertTrue(r_div["is_top_divergence"])
        self.assertIn("52W高檔背離", r_div["line_alert_text"])

        # 4) bear_distribution (>400 stuck low, holders elevated/rising)
        h_bear = []
        for i, d in enumerate(dates):
            o4 = 84.0 - i * 0.2
            hd = 90000 + i * 1200
            pr = 1500.0 - i * 12.0
            h_bear.append({"week_date": d, "over_400_ratio": round(o4, 2), "total_holders": int(hd), "close_price": round(pr, 2)})
        r_bear = evaluate_tdcc_52w_lifecycle(h_bear)
        self.assertEqual(r_bear["lifecycle_code"], "bear_distribution")

        # 5) neutral with o400_4w_softening (modeled on 6782: 12W positive, 4W <= -0.8%, NO false top_divergence)
        h_soft = []
        for i, d in enumerate(dates):
            if i < 40:
                o4 = 60.0
            elif i < 48:
                o4 = 60.0 + (i - 39) * 0.45  # peaks +3.6%
            else:
                o4 = 63.6 - (i - 47) * 0.28  # 4W pulls back -1.12%, 12W still +2.48%
            hd = 50000 - i * 10
            pr = 300.0 + i * 0.8
            h_soft.append({"week_date": d, "over_400_ratio": round(o4, 2), "total_holders": int(hd), "close_price": round(pr, 2)})
        r_soft = evaluate_tdcc_52w_lifecycle(h_soft)
        self.assertEqual(r_soft["lifecycle_code"], "neutral")
        self.assertFalse(r_soft["is_top_divergence"])
        self.assertTrue(r_soft["o400_4w_softening"])
        self.assertIn("鬆動", r_soft["early_warning"])

        # 6) DB 52W isolation: 26 older price_table-only + 26 full 15-tier rows
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            db = ChipDatabase(str(Path(td) / "test.db"))
            recs = []
            for i, d in enumerate(dates):
                if i < 26:
                    recs.append({
                        "stock_id": "1303", "week_date": d,
                        "over_200_ratio": 0.0, "under_10_ratio": 0.0,
                        "over_400_ratio": 75.0 + i * 0.05, "over_1000_ratio": 60.0,
                        "total_holders": 180000 - i * 100, "over_400_count": 420,
                        "close_price": 85.0 + i * 0.2, "tiers_json": "",
                    })
                else:
                    recs.append({
                        "stock_id": "1303", "week_date": d,
                        "over_200_ratio": 85.0, "under_10_ratio": 9.5,
                        "over_400_ratio": 78.0 + (i - 26) * 0.05, "over_1000_ratio": 62.0,
                        "total_holders": 170000 - (i - 26) * 200, "over_400_count": 430,
                        "close_price": 95.0 + (i - 26) * 0.5,
                        "tiers_json": json.dumps({"pct": [3.0] * 10 + [7.0] + [12.0] * 4}),
                    })
            db.save_tdcc_weekly_batch(recs)
            def_rows = db.get_tdcc_weekly_history("1303", limit=56)
            all_rows = db.get_tdcc_weekly_history("1303", limit=56, include_52w_only=True)
            self.assertEqual(len(def_rows), 26)
            self.assertTrue(all(float(r["over_200_ratio"]) > 0 for r in def_rows))
            self.assertEqual(len(all_rows), 52)

    def test_tdcc_52w_dual_view_html_line_and_wave_pre_pattern(self) -> None:
        from src.reporter import ChipReporter
        from src.stock_detail_page import generate_fubon_style_detail_page
        from src.wave_forensics import _analyze_pre_wave_tdcc, save_wave_forensics_report, summarize_monthly_wave_learnings
        from run_postmarket_radar import _build_stock_block, _validate_flex_no_empty_text, evaluate_postmarket_stock_signal

        base = datetime.date(2025, 12, 26)
        dates = [(base + datetime.timedelta(days=7 * i)).isoformat() for i in range(40)]
        o4s = [75.0 + i * 0.1 for i in range(40)]
        ths = [150000 - i * 400 for i in range(40)]
        prs = [100.0 + i * 0.3 for i in range(40)]

        # 1) Reporter dual-view HTML
        disp = {
            "date": dates[-1],
            "over_200_ratio": 85.0, "over_200_diff": 0.4, "over_200_count": 500, "over_200_count_diff": 2,
            "under_10_ratio": 9.0, "under_10_diff": -0.3, "under_10_count": 10000, "under_10_count_diff": -50,
            "trend_chart": {
                "dates": dates[-26:], "over_200_pct": [85.0] * 26, "under_10_pct": [9.0] * 26,
                "prices": prs[-26:], "over_200_cnt": [500] * 26, "under_10_cnt": [10000] * 26,
                "tiers_pct": [[0.9] * 10 + [6.0, 5.0, 5.0, 5.0, 70.0]] * 26,
                "total_holders": ths[-26:], "over_400_cnt": [300] * 26, "count_is_estimated": [False] * 26,
            },
            "trend_chart_52w": {
                "dates": dates, "over_400_pct": o4s, "over_1000_pct": [60.0] * 40,
                "total_holders": ths, "over_400_cnt": [300] * 40, "prices": prs,
            },
        }
        rep = ChipReporter(key_path="", ai_policy="local")
        sec = rep._build_dispersion_section("1303", disp)
        self.assertIn("52 週全景", sec)
        self.assertIn("近 26 週 15 級距細檢", sec)
        self.assertIn("52 週集保生命週期", sec)

        # 2) Detail page dual-view HTML
        hist_52 = [
            {"week_date": dates[i], "over_400_ratio": o4s[i], "total_holders": ths[i], "close_price": prs[i]}
            for i in range(40)
        ]
        with tempfile.TemporaryDirectory() as td:
            p = generate_fubon_style_detail_page(
                "1303", "南亞", [], hist_52[-12:], pd.DataFrame(), Path(td), "weekly.html", hist_52w=hist_52
            )
            txt = p.read_text(encoding="utf-8")
            self.assertIn("view-52w", txt)
            self.assertIn("view-26w", txt)
            self.assertIn("RAW52", txt)

        # 3) Postmarket LINE red alert ONLY when is_top_divergence=True
        snap_ok = {"stock_id": "2308", "stock_name": "台達電", "close": 1100.0, "pct": 1.0,
                   "tdcc_lifecycle": {"is_top_divergence": False, "line_alert_text": ""}}
        blk_ok = _build_stock_block({"stock_id": "2308", "name": "台達電"}, snap_ok, evaluate_postmarket_stock_signal(snap_ok))
        self.assertNotIn("52W高檔背離", json.dumps(blk_ok, ensure_ascii=False))
        self.assertEqual(_validate_flex_no_empty_text(blk_ok), [])

        snap_div = {"stock_id": "2308", "stock_name": "台達電", "close": 2100.0, "pct": -2.5,
                    "tdcc_lifecycle": {"is_top_divergence": True, "line_alert_text": "🚨 52W高檔背離：>400張12W -1.6%・股東數+31%，防主力倒貨"}}
        blk_div = _build_stock_block({"stock_id": "2308", "name": "台達電"}, snap_div, evaluate_postmarket_stock_signal(snap_div))
        self.assertIn("52W高檔背離", json.dumps(blk_div, ensure_ascii=False))
        self.assertEqual(_validate_flex_no_empty_text(blk_div), [])

        # 4) Wave forensics zero-lookahead pre-wave TDCC & monthly pillar precision stats
        hist_wave = []
        for i, d in enumerate(dates):
            if i < 25:
                o4, hd, pr = 70.0 + i * 0.16, 160000 - i * 800, 100.0 + (i % 4) * 0.5
            else:
                # Future after wave_start_date: intentionally flipped to top divergence to prove zero lookahead!
                o4, hd, pr = 74.0 - (i - 24) * 0.4, 140000 + (i - 24) * 4000, 100.0 + (i - 24) * 10.0
            hist_wave.append({"week_date": d, "over_400_ratio": round(o4, 2), "total_holders": int(hd), "close_price": round(pr, 2)})

        pre_res = _analyze_pre_wave_tdcc(hist_wave, dates[24], "rally")
        self.assertTrue(pre_res["available"])
        self.assertEqual(pre_res["pre_week_date"], dates[24])
        self.assertEqual(pre_res["pre_stage_code"], "stealth_accumulation")
        self.assertTrue(pre_res["hit_expected"])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wf_rep = {
                "generated_at": "2027-01-01 00:55",
                "ref_date": dates[30],
                "rallies": [{"stock_id": "1303", "stock_name": "南亞", "driver_tags": ["🐟潛伏吸籌"], "tdcc_pre_wave": pre_res}],
                "selloffs": [],
                "broker_proposals": [],
            }
            save_wave_forensics_report(wf_rep, "20270101", out_dir=root / "reports" / "wave_forensics")
            pillar = summarize_monthly_wave_learnings(root=root)
            self.assertEqual(pillar["tdcc_pattern_stats"]["rally_eval"], 1)
            self.assertEqual(pillar["tdcc_pattern_stats"]["rally_hits"], 1)
            self.assertEqual(pillar["tdcc_pattern_stats"]["rally_hit_rate_pct"], 100.0)

    def test_clean_trend_abstention_gate_and_ui_badges(self) -> None:
        from src.db import ChipDatabase
        from src.reporter import ChipReporter
        from src.screener import screen_52w_tdcc_lifecycle
        from src.stock_detail_page import generate_fubon_style_detail_page
        from src.tdcc_protection import evaluate_tdcc_52w_lifecycle

        base = datetime.date(2025, 12, 26)
        dates = [(base + datetime.timedelta(days=7 * i)).isoformat() for i in range(52)]

        # 1) Messy / single-week-spike stock (modeled on 3706: huge 1-week jump -> max_1w_share >= 65%)
        h_noisy = []
        for i, d in enumerate(dates):
            if i < 40:
                o4, hd, pr = 70.0, 120000, 80.0
            elif i == 46:
                o4, hd, pr = 73.2, 114000, 79.0  # single massive ETF-style step jump
            elif i < 46:
                o4, hd, pr = 70.0 + (0.2 if i % 2 else -0.2), 120000, 80.0
            else:
                o4, hd, pr = 73.2 + (0.15 if i % 2 else -0.15), 114000, 78.5
            h_noisy.append({"week_date": d, "over_400_ratio": round(o4, 2), "total_holders": int(hd), "close_price": round(pr, 2)})
        r_noisy = evaluate_tdcc_52w_lifecycle(h_noisy)
        self.assertTrue(r_noisy["available"])
        self.assertFalse(r_noisy["is_clean_trend"])
        self.assertEqual(r_noisy["lifecycle_code"], "noisy_abstain")
        self.assertEqual(r_noisy["raw_lifecycle_code"], "stealth_accumulation")
        self.assertFalse(r_noisy["is_top_divergence"])
        self.assertEqual(r_noisy["line_alert_text"], "")
        self.assertIn("籌碼雜亂（集保棄權）", r_noisy["clean_trend_badge"])

        # 2) Smooth high-ER stock with moderate mirror corr (~-0.55, modeled on 9933-style tolerance)
        h_smooth = []
        for i, d in enumerate(dates):
            o4 = 60.0 + (0.0 if i < 38 else (i - 37) * 0.45)
            # Holders flat for first 26W then modest drop so 26W r is moderate negative (<= -0.50)
            hd = 50000 if i < 42 else 50000 - (i - 41) * 450
            pr = 44.0 + (0.0 if i < 40 else (i - 39) * 0.3)
            h_smooth.append({"week_date": d, "over_400_ratio": round(o4, 2), "total_holders": int(hd), "close_price": round(pr, 2)})
        r_smooth = evaluate_tdcc_52w_lifecycle(h_smooth)
        self.assertTrue(r_smooth["is_clean_trend"])
        self.assertGreaterEqual(r_smooth["er_12w"], 0.90)
        self.assertLessEqual(r_smooth["mirror_corr_26w"], -0.50)
        self.assertIn("高秩序趨勢股", r_smooth["clean_trend_badge"])

        # 3) Screener excludes noisy_abstain from dual-board & tracks clean/abstained counts
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            db = ChipDatabase(str(Path(td) / "clean.db"))
            recs = []
            for r in h_noisy:
                recs.append({"stock_id": "3706", **r})
            for r in h_smooth:
                recs.append({"stock_id": "9933", **r})
            db.save_tdcc_weekly_batch(recs)
            scan = screen_52w_tdcc_lifecycle(
                db,
                {"3706": {"stock_name": "神達"}, "9933": {"stock_name": "中鼎"}},
                {},
            )
            self.assertEqual(scan["clean_trend_count"], 1)
            self.assertEqual(scan["abstained_count"], 1)
            self.assertEqual(scan["accumulation_total"], 0)
            self.assertEqual(scan["stage_counts"]["noisy_abstain"], 1)

        # 4) Reporter & detail page banners render Clean-Trend badges honestly
        disp = {
            "date": dates[-1],
            "over_200_ratio": 75.0, "over_200_diff": 0.2, "over_200_count": 300, "over_200_count_diff": 1,
            "under_10_ratio": 12.0, "under_10_diff": -0.1, "under_10_count": 10000, "under_10_count_diff": -10,
            "trend_chart": {
                "dates": dates[-26:], "over_200_pct": [75.0] * 26, "under_10_pct": [12.0] * 26,
                "prices": [80.0] * 26, "over_200_cnt": [300] * 26, "under_10_cnt": [10000] * 26,
                "tiers_pct": [[1.2] * 10 + [5.0, 5.0, 5.0, 5.0, 55.0]] * 26,
                "total_holders": [120000] * 26, "over_400_cnt": [200] * 26, "count_is_estimated": [False] * 26,
            },
            "trend_chart_52w": {
                "dates": dates,
                "over_400_pct": [r["over_400_ratio"] for r in h_noisy],
                "over_1000_pct": [55.0] * 52,
                "total_holders": [r["total_holders"] for r in h_noisy],
                "over_400_cnt": [200] * 52,
                "prices": [r["close_price"] for r in h_noisy],
            },
        }
        sec_noisy = ChipReporter(key_path="", ai_policy="local")._build_dispersion_section("3706", disp)
        self.assertIn("籌碼雜亂（集保棄權）", sec_noisy)
        with tempfile.TemporaryDirectory() as td:
            p_sm = generate_fubon_style_detail_page(
                "9933", "中鼎", [], h_smooth[-12:], pd.DataFrame(), Path(td), "w.html", hist_52w=h_smooth
            )
            self.assertIn("高秩序趨勢股", p_sm.read_text(encoding="utf-8"))

    def test_v3_4w_mirror_inflection_radar(self) -> None:
        from run_screener import _render_52w_lifecycle_section
        from src.db import ChipDatabase
        from src.reporter import ChipReporter
        from src.screener import screen_52w_tdcc_lifecycle
        from src.stock_detail_page import generate_fubon_style_detail_page
        from src.tdcc_protection import evaluate_tdcc_52w_lifecycle

        base = datetime.date(2025, 12, 26)
        dates = [(base + datetime.timedelta(days=7 * i)).isoformat() for i in range(52)]

        # Case A: Low/mid-range smooth 4W V-turn after steady decline (2327/2376 style)
        # 12W start & end offset so ER(12W) is low (<0.45), proving V3 catches turns 12W ER misses
        h_v3 = []
        h_high = []
        for i, d in enumerate(dates):
            if i <= 47:
                o4 = 74.0 - (12.0 / 47.0) * i
                hd = 50000 + 500 * i
                pr_low = 600.0 - (290.0 / 47.0) * i
                pr_high = 300.0 + (650.0 / 47.0) * i
            else:
                k = i - 47
                o4 = 62.0 + 0.60 * k
                hd = 73500 - 1200 * k
                pr_low = 310.0 + 6.25 * k
                pr_high = 950.0 + 40.0 * k
            h_v3.append({"week_date": d, "over_400_ratio": round(o4, 2), "total_holders": int(hd), "close_price": round(pr_low, 2)})
            h_high.append({"week_date": d, "over_400_ratio": round(o4, 2), "total_holders": int(hd), "close_price": round(pr_high, 2)})

        r_v3 = evaluate_tdcc_52w_lifecycle(h_v3)
        self.assertTrue(r_v3["available"])
        self.assertTrue(r_v3["is_v3_turn"])
        self.assertEqual(r_v3["v3_turn_badge"], "⚡ 低檔4W鏡像轉折")
        self.assertGreater(r_v3["v3_turn_score"], 50.0)
        self.assertGreaterEqual(r_v3["er_4w"], 0.70)
        self.assertLess(r_v3["max_1w_share_4w"], 0.75)
        self.assertLessEqual(r_v3["o400_prev4w"], 0.0)
        self.assertLessEqual(r_v3["mirror_corr_26w"], -0.75)
        self.assertLessEqual(r_v3["price_pos_52w"], 70.0)
        self.assertFalse(r_v3["is_clean_trend"])
        self.assertNotEqual(r_v3["lifecycle_code"], "stealth_accumulation")

        # Case B: Same 4W V-turn chips but high-altitude price (price_pos_52w > 70%, 3037 Aug trap)
        r_high = evaluate_tdcc_52w_lifecycle(h_high)
        self.assertTrue(r_high["available"])
        self.assertFalse(r_high["is_v3_turn"])
        self.assertEqual(r_high["v3_turn_score"], 0.0)
        self.assertEqual(r_high["v3_turn_badge"], "")

        # Screener isolates V3 into v3_turn_list without polluting 12W dual-board
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            db = ChipDatabase(str(Path(td) / "v3.db"))
            recs = [{"stock_id": "2327", **r} for r in h_v3] + [{"stock_id": "3037", **r} for r in h_high]
            db.save_tdcc_weekly_batch(recs)
            scan = screen_52w_tdcc_lifecycle(
                db,
                {"2327": {"stock_name": "國巨"}, "3037": {"stock_name": "欣興"}},
                {},
            )
            self.assertEqual(scan["v3_turn_total"], 1)
            self.assertEqual([x["stock_id"] for x in scan["v3_turn_list"]], ["2327"])
            self.assertEqual(scan["accumulation_total"], 0)
            self.assertEqual(scan["divergence_total"], 0)

            html_sec = _render_52w_lifecycle_section(scan)
            self.assertIn("低中位階 4W 鏡像轉折觀察池", html_sec)
            self.assertIn("⚡ 低檔4W轉折 1", html_sec)
            self.assertIn("2327", html_sec)

        # Reporter & detail page render V3 amber pill
        disp_v3 = {
            "date": dates[-1],
            "over_200_ratio": 70.0, "over_200_diff": 0.6, "over_200_count": 300, "over_200_count_diff": 2,
            "under_10_ratio": 10.0, "under_10_diff": -0.2, "under_10_count": 9000, "under_10_count_diff": -50,
            "trend_chart": {
                "dates": dates[-26:], "over_200_pct": [70.0] * 26, "under_10_pct": [10.0] * 26,
                "prices": [r["close_price"] for r in h_v3[-26:]], "over_200_cnt": [300] * 26, "under_10_cnt": [9000] * 26,
                "tiers_pct": [[1.0] * 10 + [5.0, 5.0, 5.0, 5.0, 50.0]] * 26,
                "total_holders": [r["total_holders"] for r in h_v3[-26:]], "over_400_cnt": [200] * 26, "count_is_estimated": [False] * 26,
            },
            "trend_chart_52w": {
                "dates": dates,
                "over_400_pct": [r["over_400_ratio"] for r in h_v3],
                "over_1000_pct": [50.0] * 52,
                "total_holders": [r["total_holders"] for r in h_v3],
                "over_400_cnt": [200] * 52,
                "prices": [r["close_price"] for r in h_v3],
            },
        }
        rep_sec = ChipReporter(key_path="", ai_policy="local")._build_dispersion_section("2327", disp_v3)
        self.assertIn("⚡ 低檔4W鏡像轉折", rep_sec)
        with tempfile.TemporaryDirectory() as td:
            p_v3 = generate_fubon_style_detail_page(
                "2327", "國巨", [], h_v3[-12:], pd.DataFrame(), Path(td), "w.html", hist_52w=h_v3
            )
            self.assertIn("⚡ 低檔4W鏡像轉折", p_v3.read_text(encoding="utf-8"))

    def test_twse_calendar_holiday_guard_and_friday_early_weekly(self) -> None:
        from src.screener import save_latest_screener_picks
        from src.twse_calendar import (
            get_last_emailed_screener_week,
            mark_screener_emailed,
            resolve_workflow_dispatch_plan,
        )

        # 2027 official holidays fixture: New Year (Fri 1/1) + Lunar New Year (2/2~2/10)
        hols = {
            datetime.date(2027, 1, 1),
            datetime.date(2027, 2, 2),
            datetime.date(2027, 2, 3),
            datetime.date(2027, 2, 4),
            datetime.date(2027, 2, 5),
            datetime.date(2027, 2, 8),
            datetime.date(2027, 2, 9),
            datetime.date(2027, 2, 10),
        }
        h_fn = lambda d: (d.weekday() >= 5 or d in hols)
        t_none = lambda _d: None

        # 1) Regular Monday (2027-01-04) daily -> run normally
        p_mon = resolve_workflow_dispatch_plan(
            "daily", today_tw=datetime.date(2027, 1, 4),
            holiday_checker=h_fn, typhoon_checker=t_none,
        )
        self.assertEqual(p_mon["effective_mode"], "daily")
        self.assertFalse(p_mon["should_skip"])

        # 2) Non-Friday holiday (Thu 2027-02-04) daily -> skip silently
        p_lny = resolve_workflow_dispatch_plan(
            "daily", today_tw=datetime.date(2027, 2, 4),
            holiday_checker=h_fn, typhoon_checker=t_none,
        )
        self.assertEqual(p_lny["effective_mode"], "skip")
        self.assertTrue(p_lny["should_skip"])

        # 3) Holiday Friday (2027-01-01) with Mon-Thu open & TDCC 2026-12-31 published -> promote to weekly
        p_fri = resolve_workflow_dispatch_plan(
            "daily", today_tw=datetime.date(2027, 1, 1),
            holiday_checker=h_fn, typhoon_checker=t_none,
            tdcc_week_fetcher=lambda: "2026-12-31",
            emailed_week_getter=lambda: "2026-12-24",
        )
        self.assertEqual(p_fri["effective_mode"], "weekly")
        self.assertFalse(p_fri["should_skip"])
        self.assertTrue(p_fri["promoted_to_weekly"])

        # 4) Saturday (2027-01-02) weekly AFTER Friday already emailed 2026-12-31 -> skip duplicate
        p_sat_dup = resolve_workflow_dispatch_plan(
            "weekly", today_tw=datetime.date(2027, 1, 2),
            holiday_checker=h_fn, typhoon_checker=t_none,
            tdcc_week_fetcher=lambda: "2026-12-31",
            emailed_week_getter=lambda: "2026-12-31",
        )
        self.assertTrue(p_sat_dup["should_skip"])
        self.assertEqual(p_sat_dup["effective_mode"], "skip")

        # 5) Saturday (2027-01-02) weekly when Friday email failed -> retry automatically
        p_sat_retry = resolve_workflow_dispatch_plan(
            "weekly", today_tw=datetime.date(2027, 1, 2),
            holiday_checker=h_fn, typhoon_checker=t_none,
            tdcc_week_fetcher=lambda: "2026-12-31",
            emailed_week_getter=lambda: "2026-12-24",
        )
        self.assertFalse(p_sat_retry["should_skip"])
        self.assertEqual(p_sat_retry["effective_mode"], "weekly")

        # 6) Full-week holiday Friday (2027-02-05, Mon-Fri all closed) -> skip
        p_full_hol_fri = resolve_workflow_dispatch_plan(
            "daily", today_tw=datetime.date(2027, 2, 5),
            holiday_checker=lambda d: True, typhoon_checker=t_none,
            tdcc_week_fetcher=lambda: "2027-02-01",
            emailed_week_getter=lambda: "2027-01-29",
        )
        self.assertTrue(p_full_hol_fri["should_skip"])

        # 7) force=True or explicit stock_arg bypasses holiday guard
        p_force = resolve_workflow_dispatch_plan(
            "daily", force=True, today_tw=datetime.date(2027, 1, 1),
            holiday_checker=h_fn, typhoon_checker=t_none,
        )
        self.assertFalse(p_force["should_skip"])
        self.assertEqual(p_force["effective_mode"], "daily")
        p_stock = resolve_workflow_dispatch_plan(
            "daily", stock_arg="2376", today_tw=datetime.date(2027, 1, 1),
            holiday_checker=h_fn, typhoon_checker=t_none,
        )
        self.assertFalse(p_stock["should_skip"])
        self.assertEqual(p_stock["effective_mode"], "daily")

        # 8) emailed_tdcc_week round-trips and survives save_latest_screener_picks
        with tempfile.TemporaryDirectory() as td:
            picks_p = Path(td) / "latest_screener_picks.json"
            save_latest_screener_picks("2026-12-31", [], out_path=picks_p, market_is_bull=True)
            self.assertEqual(get_last_emailed_screener_week(picks_p), "")
            self.assertEqual(mark_screener_emailed(picks_p), "2026-12-31")
            self.assertEqual(get_last_emailed_screener_week(picks_p), "2026-12-31")
            save_latest_screener_picks("2027-01-08", [], out_path=picks_p, market_is_bull=True)
            self.assertEqual(get_last_emailed_screener_week(picks_p), "2026-12-31")

        # 9) Workflow YAML wires the guard and idempotent marker properly
        yml = (PROJECT_ROOT / ".github" / "workflows" / "daily_chip_report.yml").read_text(encoding="utf-8")
        self.assertIn("--resolve-github-outputs", yml)
        self.assertIn("--mark-screener-emailed", yml)
        self.assertIn("should_skip != 'true'", yml)




if __name__ == "__main__":
    unittest.main()
