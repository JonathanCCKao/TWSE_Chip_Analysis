"""End-to-end tests for ChipReportMailer daily/weekly email content & attachments."""

import email
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import List, Tuple
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.etf_pool import load_etf_universe  # noqa: E402
from src.geo_broker import extract_broker_city, is_geo_broker, normalize_city_from_address  # noqa: E402
from src.mailer import ChipReportMailer  # noqa: E402
from src.screener import (  # noqa: E402
    _passes_dual_track_strict,
    evaluate_market_regime,
    load_latest_screener_picks,
    save_latest_screener_picks,
    screen_floor_rebound_alerts,
    summarize_hot_industries,
    update_and_check_screener_history,
)


def _parse_mime(raw_msg: str) -> Tuple[str, List[str]]:
    """Decode HTML body and extract attachment filenames from raw MIME string."""
    msg = email.message_from_string(raw_msg)
    html_parts: List[str] = []
    attachments: List[str] = []
    for part in msg.walk():
        disp = part.get_content_disposition()
        if disp == "attachment":
            attachments.append(part.get_filename() or "")
        elif part.get_content_type() == "text/html":
            payload = part.get_payload(decode=True)
            if payload is not None:
                html_parts.append(payload.decode("utf-8"))
    return "\n".join(html_parts), attachments

SAMPLE_HTML = """<!DOCTYPE html>
<html>
<head><title>2301 光寶科 籌碼戰情報告</title></head>
<body>
  <div class="kpi-card">
    <div class="kpi-label">收盤價</div>
    <div class="kpi-value">105.5</div>
  </div>
  <div class="kpi-card">
    <div class="kpi-label">200張以上大戶</div>
    <div class="kpi-value">62.3%</div>
  </div>
  <div class="kpi-card">
    <div class="kpi-label">10張以下散戶</div>
    <div class="kpi-value">18.4%</div>
  </div>
</body>
</html>
"""


class TestMailerE2E(unittest.TestCase):
    """Verify daily and weekly emails include all expected links and attachments."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.reports_dir = Path(self.tmp.name) / "reports"
        self.stocks = ["1303", "2301", "3005", "6782", "9933"]
        for code in self.stocks:
            month_dir = self.reports_dir / code / "2026-12"
            month_dir.mkdir(parents=True, exist_ok=True)
            (month_dir / f"daily_report_{code}_20261204.html").write_text(SAMPLE_HTML, encoding="utf-8")
            (month_dir / f"weekly_report_{code}_20261204.html").write_text(SAMPLE_HTML, encoding="utf-8")

        screener_dir = self.reports_dir / "screener"
        screener_dir.mkdir(parents=True, exist_ok=True)
        (screener_dir / "weekly_screener_20261204.html").write_text("<html><body>Screener</body></html>", encoding="utf-8")
        self.watchlist_path = Path(self.tmp.name) / "watchlist.txt"
        self.watchlist_path.write_text("\n".join(self.stocks), encoding="utf-8")
        self.picks_path = screener_dir / "latest_screener_picks.json"
        save_latest_screener_picks("2026-12-04", [], out_path=self.picks_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_daily_email_omits_part2_when_no_screener_picks(self) -> None:
        mailer = ChipReportMailer(sender_email="test@example.com", app_password="dummy", recipient_email="to@example.com")
        with patch("src.mailer.smtplib.SMTP_SSL") as mock_smtp:
            ok = mailer.send_reports_email(
                "20261204",
                mode="daily",
                reports_dir=self.reports_dir,
                watchlist_path=str(self.watchlist_path),
                screener_picks_path=self.picks_path,
            )
            self.assertTrue(ok)
            mock_smtp.assert_called_once()
            raw_msg = mock_smtp.return_value.__enter__.return_value.sendmail.call_args[0][2]

        html_body, attachments = _parse_mime(raw_msg)
        for code in self.stocks:
            self.assertIn(f"daily_report_{code}_20261204.html", html_body)
            self.assertIn(f"daily_report_{code}_20261204.html", attachments)
        self.assertNotIn("第二部分：本週潛力股掃描精選追蹤", html_body)
        self.assertNotIn("weekly_screener_20261204.html", attachments)

    def test_daily_email_includes_part2_and_deduplicates_watchlist(self) -> None:
        extra_dir = self.reports_dir / "2454" / "2026-12"
        extra_dir.mkdir(parents=True, exist_ok=True)
        (extra_dir / "daily_report_2454_20261204.html").write_text(SAMPLE_HTML, encoding="utf-8")
        save_latest_screener_picks(
            "2026-12-04",
            [
                {"stock_id": "2301", "stock_name": "光寶科", "score": 88},
                {"stock_id": "2454", "stock_name": "聯發科", "score": 91},
            ],
            out_path=self.picks_path,
        )

        mailer = ChipReportMailer(sender_email="test@example.com", app_password="dummy", recipient_email="to@example.com")
        with patch("src.mailer.smtplib.SMTP_SSL") as mock_smtp:
            ok = mailer.send_reports_email(
                "20261204",
                mode="daily",
                reports_dir=self.reports_dir,
                watchlist_path=str(self.watchlist_path),
                screener_picks_path=self.picks_path,
            )
            self.assertTrue(ok)
            raw_msg = mock_smtp.return_value.__enter__.return_value.sendmail.call_args[0][2]

        html_body, attachments = _parse_mime(raw_msg)
        self.assertIn("第一部分：自選股追蹤戰況瀏覽", html_body)
        self.assertIn("第二部分：本週潛力股掃描精選追蹤（掃描基準：2026-12-04）", html_body)
        self.assertIn("daily_report_2454_20261204.html", html_body)
        self.assertIn("daily_report_2454_20261204.html", attachments)
        # Ensure overlapping 2301 appears only once (not duplicated into Part 2)
        self.assertEqual(attachments.count("daily_report_2301_20261204.html"), 1)
        self.assertEqual(len(attachments), 6)

    def test_load_picks_falls_back_to_html_when_json_missing(self) -> None:
        self.picks_path.unlink(missing_ok=True)
        html_sample = """<html><body>
        <div>集保基準週： 2026-12-04</div>
        <h2>🏆 本週嚴選潛力股排行榜</h2>
        <table><tr><th>名次</th><th>標的</th></tr>
        <tr><td>#1</td><td><a class="stock-link" href="stock_3105.html">3105 穩懋 ↗</a></td></tr>
        <tr><td>#2</td><td><a class="stock-link" href="stock_3293.html">3293 鈊象 ↗</a></td></tr>
        </table></body></html>"""
        (self.picks_path.parent / "weekly_screener_20261204.html").write_text(html_sample, encoding="utf-8")
        picks, week = load_latest_screener_picks(self.picks_path)
        self.assertEqual(week, "2026-12-04")
        self.assertEqual([p["stock_id"] for p in picks], ["3105", "3293"])

    def test_save_picks_caps_daily_part2_to_top5(self) -> None:
        raw_picks = [
            {"stock_id": f"100{i}", "stock_name": f"股{i}", "score": 60 + i}
            for i in range(8)
        ]
        save_latest_screener_picks("2026-12-04", raw_picks, out_path=self.picks_path, max_daily_picks=5)
        picks, _ = load_latest_screener_picks(self.picks_path)
        self.assertEqual([p["stock_id"] for p in picks], ["1007", "1006", "1005", "1004", "1003"])

    def test_etf_universe_excludes_mega_caps(self) -> None:
        class _DummyDB:
            def get_etf_constituents_cache(self, code, month):
                if code == "0050":
                    return [{"stock_id": "2330", "stock_name": "台積電", "weight": 55.0}]
                return [
                    {"stock_id": "2330", "stock_name": "台積電", "weight": 15.0},
                    {"stock_id": "6782", "stock_name": "視陽", "weight": 2.0},
                ]

        res = load_etf_universe(_DummyDB(), etfs=[{"code": "00981A", "name": "測試ETF"}], exclude_mega_cap_top_n=20)
        self.assertNotIn("2330", res["stocks"])
        self.assertIn("6782", res["stocks"])
        self.assertEqual(res["excluded_mega_caps"], ["2330"])

    def test_right_side_strict_rejects_left_side_and_market_regime(self) -> None:
        import pandas as pd
        # Left-side negative bias20 should be rejected
        self.assertFalse(_passes_dual_track_strict(0.5, 1.2, -0.2, -0.5, bias20=-1.5, bias60=-3.0, vol_ratio=1.3, ma20_up=True))
        # Right-side + ma20_up + vol >= 1.1 should pass
        self.assertTrue(_passes_dual_track_strict(0.5, 1.2, -0.2, -0.5, bias20=2.5, bias60=4.0, vol_ratio=1.2, ma20_up=True))
        # Below MA20 market regime
        idx = pd.date_range("2026-11-01", periods=25, freq="B")
        df_bear = pd.DataFrame({"Close": [100.0] * 24 + [90.0]}, index=idx)
        self.assertFalse(evaluate_market_regime(df_bear)["is_bull"])
        df_bull = pd.DataFrame({"Close": [100.0] * 24 + [105.0]}, index=idx)
        self.assertTrue(evaluate_market_regime(df_bull)["is_bull"])

    def test_geo_broker_city_matching(self) -> None:
        self.assertEqual(normalize_city_from_address("臺中市大雅區科雅路12號"), "台中")
        self.assertEqual(normalize_city_from_address("No. 5, New Taipei City"), "新北")
        self.assertEqual(extract_broker_city("凱基-台中"), "台中")
        self.assertEqual(extract_broker_city("凱基-永華"), "台南")
        self.assertEqual(extract_broker_city("台灣摩根士丹利"), "")
        self.assertTrue(is_geo_broker("台中", "元大-豐原"))
        self.assertFalse(is_geo_broker("台中", "凱基-台北"))

    def test_wave_inventory_and_harvest_alert(self) -> None:
        import pandas as pd
        from src.quant import QuantEngine
        # Build 70 trading days: low price 100 on days 0..40, rally to 120 on days 41..69
        dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2026-08-01", periods=70)]
        closes = [100.0] * 45 + [100.0 + (i - 44) * 0.8 for i in range(45, 70)]
        df_p = pd.DataFrame({
            "date": dates,
            "Open": closes,
            "High": [c * 1.01 for c in closes],
            "Low": [c * 0.99 for c in closes],
            "Close": closes,
        })
        for col, w in [("pct_20d", 20.0), ("pct_60d", 20.0), ("fwd_20d_gain_pct", 15.0), ("fwd_60d_gain_pct", 18.0), ("fwd_10d_drop_pct", -5.0)]:
            df_p[col] = w
        # Make low price percentile on early days, high price on last 5 days
        df_p.loc[:40, "pct_20d"] = 10.0
        df_p.loc[:40, "pct_60d"] = 10.0
        df_p.loc[65:, "pct_20d"] = 90.0
        df_p.loc[65:, "pct_60d"] = 90.0

        ledger = []
        # Wave 1 low buy (days 10-12: +150 lots each at 100) + high sell (days 30-31: -100 lots)
        for i in (10, 11, 12):
            ledger.append({"date": dates[i], "buy": 150, "sell": 0, "net": 150})
        # Wave 2 low buy (days 40-42: +150 lots each at 100), then rally to 119.2, then last 2 days sell -20 lots each
        for i in (40, 41, 42):
            ledger.append({"date": dates[i], "buy": 150, "sell": 0, "net": 150})
        ledger.append({"date": dates[68], "buy": 0, "sell": 20, "net": -20})
        ledger.append({"date": dates[69], "buy": 0, "sell": 20, "net": -20})

        class _FakeDB:
            def get_broker_daily_ledger_rows(self, sid, bname, s, e):
                return ledger
            def get_broker_ledger_last_date(self, sid, bname):
                return dates[-1]
            def save_broker_daily_ledger_rows(self, *a, **kw):
                pass

        qe = QuantEngine(_FakeDB())
        with patch("src.quant.fetch_broker_daily_ledger", return_value=ledger):
            rec = qe._score_broker_1y_ledger("測試高手", "1234", "1234", "6782", df_p, ref_price=closes[-1])
        self.assertIsNotNone(rec)
        inv = rec.get("wave_inventory", {})
        self.assertEqual(inv.get("wave_buy_lots"), 450)
        self.assertEqual(inv.get("wave_rem_lots"), 410)
        self.assertGreater(inv.get("unrealized_pnl_pct", 0), 15.0)
        self.assertTrue(inv.get("harvest_alert"))

    def test_floor_rebound_alerts_independent_of_strict(self) -> None:
        import pandas as pd
        idx = pd.bdate_range("2026-08-01", periods=70)
        # 60 days around 100, last 10 days drop to 82 (60MA bias <= -10% and near 6M low)
        closes = [100.0] * 60 + [85.0 - i * 0.3 for i in range(10)]
        df_floor = pd.DataFrame({"Close": closes, "Volume": [800_000.0] * 70}, index=idx)

        class _FloorDB:
            def get_tdcc_weekly_history(self, sid, limit=12):
                return [
                    {"week_date": "2026-11-06", "over_200_ratio": 40.0, "under_10_ratio": 30.0},
                    {"week_date": "2026-11-13", "over_200_ratio": 40.4, "under_10_ratio": 29.8},
                    {"week_date": "2026-11-20", "over_200_ratio": 40.8, "under_10_ratio": 29.5},
                    {"week_date": "2026-11-27", "over_200_ratio": 41.3, "under_10_ratio": 29.1},
                    {"week_date": "2026-12-04", "over_200_ratio": 41.9, "under_10_ratio": 28.6},
                ]
            def get_smart_broker_backtest(self, sid):
                return {"records": [{"broker_name": "凱基-台中", "role_type": "BOTTOM_BUYER", "buy_win_rate": 75.0}]}

        universe = {"9999": {"stock_name": "地板股測試", "etfs": [{"code": "00733", "weight": 1.0}]}}
        alerts = screen_floor_rebound_alerts(_FloorDB(), universe, {"9999": df_floor})
        self.assertEqual(len(alerts), 1)
        self.assertLessEqual(alerts[0]["bias60"], -10.0)
        self.assertIn("凱基-台中(75%)", alerts[0]["bottom_masters"])

    def test_hot_industries_and_history_health_check(self) -> None:
        import json
        import pandas as pd
        inds = summarize_hot_industries([
            {"industry": "半導體業"}, {"industry": "半導體業"}, {"industry": "電子零組件業"}
        ])
        self.assertEqual(inds[0], ("半導體業", 2))

        hist_path = Path(self.tmp.name) / "screener_history.json"
        hist_path.write_text(json.dumps([
            {"week_date": "2026-11-27", "stock_id": "3105", "stock_name": "穩懋", "entry_price": 100.0},
            {"week_date": "2026-11-27", "stock_id": "2034", "stock_name": "允強", "entry_price": 100.0},
        ]), encoding="utf-8")
        idx = pd.bdate_range("2026-10-01", periods=30)
        ohlcv = {
            "3105": pd.DataFrame({"Close": [100.0] * 25 + [112.0] * 5}, index=idx),
            "2034": pd.DataFrame({"Close": [100.0] * 25 + [88.0] * 5}, index=idx),
        }

        class _HistDB:
            def get_tdcc_weekly_history(self, sid, limit=6):
                delta = 1.0 if sid == "3105" else -1.0
                return [
                    {"week_date": "2026-11-20", "over_200_ratio": 50.0},
                    {"week_date": "2026-11-27", "over_200_ratio": 50.0 + delta},
                    {"week_date": "2026-12-04", "over_200_ratio": 50.0 + delta * 2},
                ]

        rows = update_and_check_screener_history(_HistDB(), ohlcv, "2026-12-04", [], history_path=hist_path)
        verdicts = {r["stock_id"]: r["verdict"] for r in rows}
        self.assertEqual(verdicts["3105"], "🟢 籌碼續抱")
        self.assertEqual(verdicts["2034"], "🔴 建議汰弱／停利")

    def test_weekly_email_sends_two_separate_emails(self) -> None:
        mailer = ChipReportMailer(sender_email="test@example.com", app_password="dummy", recipient_email="to@example.com")
        with patch("src.mailer.smtplib.SMTP_SSL") as mock_smtp:
            ok = mailer.send_reports_email(
                "20261204",
                mode="weekly",
                reports_dir=self.reports_dir,
                watchlist_path=str(self.watchlist_path),
                screener_picks_path=self.picks_path,
            )
            self.assertTrue(ok)
            sendmail_mock = mock_smtp.return_value.__enter__.return_value.sendmail
            self.assertEqual(sendmail_mock.call_count, 2)
            raw_stock_msg = sendmail_mock.call_args_list[0][0][2]
            raw_screener_msg = sendmail_mock.call_args_list[1][0][2]

        # Email 1: Stock weekly reports ONLY
        stock_html, stock_attachments = _parse_mime(raw_stock_msg)
        self.assertNotIn("weekly_screener_20261204.html", stock_html)
        self.assertNotIn("weekly_screener_20261204.html", stock_attachments)
        for code in self.stocks:
            self.assertIn(f"https://jonathancckao.github.io/TWSE_Chip_Analysis/reports/{code}/2026-12/weekly_report_{code}_20261204.html", stock_html)
            self.assertIn(f"weekly_report_{code}_20261204.html", stock_attachments)

        # Email 2: Potential-stock screener weekly report ONLY
        screener_html, screener_attachments = _parse_mime(raw_screener_msg)
        self.assertIn("https://jonathancckao.github.io/TWSE_Chip_Analysis/reports/screener/weekly_screener_20261204.html", screener_html)
        self.assertEqual(screener_attachments, ["weekly_screener_20261204.html"])
        for code in self.stocks:
            self.assertNotIn(f"weekly_report_{code}_20261204.html", screener_attachments)

    def test_cli_script_runs_without_pythonpath(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        proc = subprocess.run(
            [sys.executable, str(PROJECT_ROOT / "src" / "mailer.py"), "--help"],
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

    def test_dry_run_skips_smtp_and_password(self) -> None:
        mailer = ChipReportMailer(sender_email="test@example.com", app_password="", recipient_email="to@example.com")
        with patch("src.mailer.smtplib.SMTP_SSL") as mock_smtp:
            ok = mailer.send_reports_email(
                "20261204",
                mode="weekly",
                dry_run=True,
                reports_dir=self.reports_dir,
                watchlist_path=str(self.watchlist_path),
                screener_picks_path=self.picks_path,
            )
            self.assertTrue(ok)
            mock_smtp.assert_not_called()

    def test_elite_radar_dedicated_email_and_attachment(self) -> None:
        import json

        elite_dir = self.reports_dir / "elite_radar"
        cal_dir = elite_dir / "calibration"
        cal_dir.mkdir(parents=True, exist_ok=True)
        (elite_dir / "elite_broker_daily_20261222.html").write_text("<html><body>Elite</body></html>", encoding="utf-8")
        (cal_dir / "calibration_202612.html").write_text("<html><body>Cal</body></html>", encoding="utf-8")
        (elite_dir / "latest_elite_radar.json").write_text(
            json.dumps({
                "trade_date": "2026-12-22",
                "report_href": "reports/elite_radar/elite_broker_daily_20261222.html",
                "broker_count": 9,
                "market_regime_0050": {"available": True, "close": 90.45, "ma20": 91.93, "bias20": -1.61, "is_bull": False},
                "champion_3c": [{"sid": "1476", "name": "儒鴻", "cap_yi": 27.4, "tdcc_label": "🏆 鐵板保護", "cb_label": "無CB", "avg_cost": 390.3, "action_label": "🔴 建議買入", "net_wan": 5200, "purity": 78.0, "brokers": [{"name": "永豐金-匯立"}]}],
                "top_1d_buys": [{"sid": "3529", "name": "力旺", "cap_yi": 7.5, "tdcc_label": "➖ 籌碼中性", "cb_label": "無CB", "avg_cost": 4007.0, "action_label": "🔴 建議買入", "net_wan": 3100, "purity": 92.0, "brokers": [{"name": "統一-桃園"}]}],
                "top_sells": [{"sid": "3491", "name": "昇達科", "cap_yi": 6.9, "in_watchlist": True, "tdcc_label": "⚠️ 散戶浮額重", "cb_label": "無CB", "avg_cost": 1534.8, "action_label": "🟢 高檔調節", "net_wan": -4200, "purity": 68.0, "brokers": [{"name": "國泰-敦南"}]}],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        (cal_dir / "latest_calibration.json").write_text(
            json.dumps({
                "month": "202612",
                "generated_date": "2026-12-22",
                "report_href": "reports/elite_radar/calibration/calibration_202612.html",
                "counts": {"KEEP": 8, "QUIET": 0, "YELLOW_CARD": 1, "DEMOTE": 0},
                "top_candidates": [{"broker_name": "群益金鼎-開元"}],
            }, ensure_ascii=False),
            encoding="utf-8",
        )

        mailer = ChipReportMailer(sender_email="test@example.com", app_password="dummy", recipient_email="to@example.com")
        with patch("src.mailer.smtplib.SMTP_SSL") as mock_smtp:
            ok = mailer.send_reports_email("20261222", mode="elite", reports_dir=self.reports_dir)
            self.assertTrue(ok)
            raw_msg = mock_smtp.return_value.__enter__.return_value.sendmail.call_args[0][2]

        import email.header
        msg = email.message_from_string(raw_msg)
        subj = str(email.header.make_header(email.header.decode_header(msg["Subject"])))
        self.assertIn("策略三・神算分點日報", subj)
        self.assertIn("3C首選 1 檔", subj)
        self.assertIn("0050跌破月線警戒", subj)

        html_body, attachments = _parse_mime(raw_msg)
        self.assertIn("1476 儒鴻", html_body)
        self.assertIn("https://histock.tw/stock/1476", html_body)
        self.assertIn("單日突襲買超 1D Top 3", html_body)
        self.assertIn("賣超警戒 Top 3", html_body)
        self.assertIn("本月神算名單校準報表已出爐", html_body)
        self.assertEqual(attachments, ["elite_broker_daily_20261222.html", "calibration_202612.html"])

        # Stale date check
        with patch("src.mailer.smtplib.SMTP_SSL") as mock_smtp:
            ok_stale = mailer.send_reports_email("20261223", mode="elite", reports_dir=self.reports_dir)
            self.assertTrue(ok_stale)
            raw_stale = mock_smtp.return_value.__enter__.return_value.sendmail.call_args[0][2]
        msg_stale = email.message_from_string(raw_stale)
        subj_stale = str(email.header.make_header(email.header.decode_header(msg_stale["Subject"])))
        self.assertIn("⚠️[非當日:2026-12-22]", subj_stale)

        # Daily stock email must NOT duplicate Strategy 3 block anymore
        with patch("src.mailer.smtplib.SMTP_SSL") as mock_smtp:
            mailer.send_reports_email("20261204", mode="daily", reports_dir=self.reports_dir, watchlist_path=str(self.watchlist_path), screener_picks_path=self.picks_path)
            raw_daily = mock_smtp.return_value.__enter__.return_value.sendmail.call_args[0][2]
        daily_html, _ = _parse_mime(raw_daily)
        self.assertNotIn("策略三日報：", daily_html)

    def test_screener_email_fallback_older_date_uses_re_cleanly(self) -> None:
        # Remove 20261204 screener and add only older 20261201 so fallback regex branch executes
        sc_dir = self.reports_dir / "screener"
        (sc_dir / "weekly_screener_20261204.html").unlink()
        (sc_dir / "weekly_screener_20261201.html").write_text("<html><body>Old</body></html>", encoding="utf-8")

        mailer = ChipReportMailer(sender_email="test@example.com", app_password="dummy", recipient_email="to@example.com")
        with patch("src.mailer.smtplib.SMTP_SSL") as mock_smtp:
            ok = mailer.send_screener_email("20261204", reports_dir=self.reports_dir)
            self.assertTrue(ok)
            raw_msg = mock_smtp.return_value.__enter__.return_value.sendmail.call_args[0][2]

        import email.header
        msg = email.message_from_string(raw_msg)
        subj = str(email.header.make_header(email.header.decode_header(msg["Subject"])))
        self.assertIn("2026-12-01", subj)


if __name__ == "__main__":
    unittest.main()
