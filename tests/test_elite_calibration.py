"""Unit tests for monthly elite broker calibration & zero-lookahead forward scoreboard."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
