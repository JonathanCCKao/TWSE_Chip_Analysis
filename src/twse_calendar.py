"""
TWSE Official Holiday Guard & Holiday-Friday Early Weekly Promotion
===================================================================
Stdlib + `requests` only so both full pipelines (`daily_chip_report.yml`)
and lightweight LINE workflows (`intraday_line_alert.yml`) share a single
source of truth for TWSE holidays, Taipei typhoon closures, and TDCC
early-weekly promotion logic.
"""

from __future__ import annotations

import argparse
import datetime
import html
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Set

import requests

logger = logging.getLogger(__name__)

TW_TZ = datetime.timezone(datetime.timedelta(hours=8))
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
}
DEFAULT_SCREENER_PICKS_PATH = Path("reports/screener/latest_screener_picks.json")
_HOLIDAY_CACHE: Dict[int, Set[datetime.date]] = {}


def fetch_twse_holiday_set(year: int) -> Optional[Set[datetime.date]]:
    """Fetch and cache TWSE official market-closed weekdays for a given year."""
    if year in _HOLIDAY_CACHE:
        return _HOLIDAY_CACHE[year]

    url = (
        f"https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule"
        f"?date={year}0101&response=json"
    )
    last_exc: Optional[Exception] = None
    for _attempt in range(2):
        try:
            r = requests.get(url, headers=HEADERS, timeout=6)
            if r.status_code != 200:
                logger.warning(f"⚠️ 查詢 TWSE holidaySchedule HTTP {r.status_code} ({year})")
                continue
            data = r.json().get("data") or []
            closed: Set[datetime.date] = set()
            for row in data:
                if not row or not row[0]:
                    continue
                raw_date = str(row[0]).strip()
                try:
                    dt = datetime.date.fromisoformat(raw_date)
                except ValueError:
                    continue
                name = str(row[1]) if len(row) > 1 else ""
                desc = str(row[2]) if len(row) > 2 else ""
                if "開始交易" in name or "最後交易日" in name:
                    continue
                combined = f"{name} {desc}"
                if any(k in combined for k in ("放假", "無交易", "休市", "補假")):
                    closed.add(dt)
            _HOLIDAY_CACHE[year] = closed
            return closed
        except Exception as exc:
            last_exc = exc
    logger.warning(f"⚠️ 查詢 TWSE holidaySchedule 失敗 ({year}): {last_exc}")
    return None


def is_twse_official_holiday(
    today_tw: datetime.date,
    holiday_set: Optional[Set[datetime.date]] = None,
) -> bool:
    """Return True if `today_tw` is a weekend or an official TWSE closed holiday."""
    if today_tw.weekday() >= 5:
        return True
    if holiday_set is not None:
        return today_tw in holiday_set
    hs = fetch_twse_holiday_set(today_tw.year)
    if hs is None:
        return False
    return today_tw in hs


def parse_taipei_suspension_from_html(
    html_text: str, today_tw: datetime.date
) -> Optional[str]:
    """Parse DGPA nds.html and return Taipei's today work-suspension clause if closed."""
    if not html_text or "無停班停課訊息" in html_text:
        return None

    m_tbody = re.search(
        r"<tbody[^>]*class=[\"']?Table_Body[\"']?[^>]*>(.*?)</tbody>",
        html_text,
        flags=re.I | re.S,
    )
    body = m_tbody.group(1) if m_tbody else html_text

    today_slash = f"{today_tw.month}/{today_tw.day}"
    today_zh = f"{today_tw.month}月{today_tw.day}日"

    for tr in re.findall(r"<tr\b[^>]*>(.*?)</tr>", body, flags=re.I | re.S):
        tds = re.findall(r"<td\b[^>]*>(.*?)</td>", tr, flags=re.I | re.S)
        if len(tds) < 2:
            continue
        city = html.unescape(re.sub(r"<[^>]+>", " ", tds[0])).strip()
        if "臺北市" not in city and "台北市" not in city:
            continue

        raw_status = re.sub(r"<br\s*/?>|</p>", "\n", tds[1], flags=re.I)
        status_text = html.unescape(re.sub(r"<[^>]+>", " ", raw_status))
        for clause in re.split(r"[。\n]+", status_text):
            c = re.sub(r"\s+", " ", clause).strip()
            if not c or "停止上班" not in c:
                continue
            if "照常上班" in c or "尚未列入" in c:
                continue
            if any(
                ev in c
                for ev in (
                    "晚上停止上班",
                    "晚間停止上班",
                    "今晚停止上班",
                    "18:00起停止上班",
                    "18時起停止上班",
                )
            ):
                continue
            if ("明天" in c or "明日" in c) and (today_slash not in c and today_zh not in c):
                continue
            return c
    return None


def check_taipei_typhoon_closure(today_tw: datetime.date) -> Optional[str]:
    """Query DGPA natural disaster work-suspension page for Taipei City."""
    url = "https://www.dgpa.gov.tw/typh/daily/nds.html"
    try:
        r = requests.get(url, headers=HEADERS, timeout=6)
        if r.status_code != 200:
            return None
        r.encoding = "utf-8"
        return parse_taipei_suspension_from_html(r.text, today_tw)
    except Exception as exc:
        logger.warning(f"⚠️ 查詢行政院人事行政總處停班課略過: {exc}")
        return None


def fetch_latest_tdcc_week_date() -> Optional[str]:
    """Fast streaming probe of TDCC OpenData (id=1-5) header to read latest week YYYY-MM-DD."""
    url = "https://smart.tdcc.com.tw/opendata/getOD.ashx?id=1-5"
    resp = None
    try:
        resp = requests.get(url, headers=HEADERS, stream=True, timeout=10)
        if resp.status_code != 200:
            logger.warning(f"⚠️ 探測集保 OpenData 日期 HTTP {resp.status_code}")
            return None
        raw = b""
        for chunk in resp.iter_content(chunk_size=4096):
            if chunk:
                raw += chunk
            if len(raw) >= 4096:
                break
        text = raw.decode("utf-8-sig", errors="ignore")
        for line in text.splitlines()[:10]:
            m = re.match(r"^(\d{8}),", line.strip())
            if m:
                d = m.group(1)
                return f"{d[:4]}-{d[4:6]}-{d[6:8]}"
    except Exception as exc:
        logger.warning(f"⚠️ 探測集保 OpenData 最新週次失敗: {exc}")
    finally:
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass
    return None


def get_last_emailed_screener_week(
    picks_path: Path = DEFAULT_SCREENER_PICKS_PATH,
) -> str:
    """Return last emailed TDCC week stored in `latest_screener_picks.json`, else ''."""
    if not picks_path.exists():
        return ""
    try:
        data = json.loads(picks_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return str(data.get("emailed_tdcc_week") or "").strip()
    except Exception as exc:
        logger.warning(f"⚠️ 讀取 emailed_tdcc_week 失敗 ({picks_path}): {exc}")
    return ""


def mark_screener_emailed(
    picks_path: Path = DEFAULT_SCREENER_PICKS_PATH,
    tdcc_week: Optional[str] = None,
) -> str:
    """Persist `emailed_tdcc_week` in `latest_screener_picks.json` for idempotent weekly delivery."""
    data: Dict[str, Any] = {}
    if picks_path.exists():
        try:
            loaded = json.loads(picks_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except Exception as exc:
            logger.warning(f"⚠️ 讀取既有 screener picks 失敗，將重建標記 ({picks_path}): {exc}")
    week = (tdcc_week or str(data.get("tdcc_week") or "")).strip()
    if week:
        data["emailed_tdcc_week"] = week
        picks_path.parent.mkdir(parents=True, exist_ok=True)
        picks_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return week


def resolve_workflow_dispatch_plan(
    requested_mode: str,
    stock_arg: str = "",
    force: bool = False,
    today_tw: Optional[datetime.date] = None,
    holiday_checker: Optional[Callable[[datetime.date], bool]] = None,
    typhoon_checker: Optional[Callable[[datetime.date], Optional[str]]] = None,
    tdcc_week_fetcher: Optional[Callable[[], Optional[str]]] = None,
    emailed_week_getter: Optional[Callable[[], str]] = None,
) -> Dict[str, Any]:
    """
    Resolve effective GitHub Actions execution plan for `daily_chip_report.yml`:
    - Regular weekday (non-holiday, no typhoon): run `daily` normally.
    - Non-Friday holiday / typhoon closure: skip `daily` to avoid duplicate stale pushes.
    - Friday holiday (when Mon-Thu had >=1 trading day) & latest TDCC week is already published
      and not yet emailed: auto-promote `daily` -> `weekly` so user receives the weekly report early.
    - Saturday `weekly`: skip cleanly if that TDCC week was already emailed on Friday.
    """
    mode = (requested_mode or "daily").strip().lower()
    stock = (stock_arg or "").strip()
    today = today_tw or datetime.datetime.now(TW_TZ).date()

    if force or stock or mode in ("calibrate", "health", "both"):
        return {
            "effective_mode": mode,
            "should_skip": False,
            "promoted_to_weekly": False,
            "reason": "override_or_non_guarded_mode",
            "tdcc_week": "",
        }

    h_check = holiday_checker or is_twse_official_holiday
    t_check = typhoon_checker or check_taipei_typhoon_closure
    tdcc_fetch = tdcc_week_fetcher or fetch_latest_tdcc_week_date
    emailed_get = emailed_week_getter or get_last_emailed_screener_week

    if mode == "daily":
        is_hol = bool(h_check(today))
        typhoon = None if is_hol else t_check(today)
        if not is_hol and not typhoon:
            return {
                "effective_mode": "daily",
                "should_skip": False,
                "promoted_to_weekly": False,
                "reason": "trading_day",
                "tdcc_week": "",
            }
        if today.weekday() == 4:
            monday = today - datetime.timedelta(days=4)
            has_mon_thu_trading = any(
                not bool(h_check(monday + datetime.timedelta(days=i))) for i in range(4)
            )
            if has_mon_thu_trading:
                latest_tdcc = (tdcc_fetch() or "").strip()
                last_emailed = (emailed_get() or "").strip()
                if latest_tdcc and latest_tdcc >= monday.isoformat() and latest_tdcc != last_emailed:
                    return {
                        "effective_mode": "weekly",
                        "should_skip": False,
                        "promoted_to_weekly": True,
                        "reason": f"friday_holiday_early_weekly:{latest_tdcc}",
                        "tdcc_week": latest_tdcc,
                    }
        return {
            "effective_mode": "skip",
            "should_skip": True,
            "promoted_to_weekly": False,
            "reason": f"holiday_skip:{'typhoon' if typhoon else today.isoformat()}",
            "tdcc_week": "",
        }

    if mode == "weekly":
        latest_tdcc = (tdcc_fetch() or "").strip()
        last_emailed = (emailed_get() or "").strip()
        if latest_tdcc and last_emailed and latest_tdcc <= last_emailed:
            return {
                "effective_mode": "skip",
                "should_skip": True,
                "promoted_to_weekly": False,
                "reason": f"weekly_already_emailed:{latest_tdcc}",
                "tdcc_week": latest_tdcc,
            }
        return {
            "effective_mode": "weekly",
            "should_skip": False,
            "promoted_to_weekly": False,
            "reason": "weekly_ready",
            "tdcc_week": latest_tdcc,
        }

    return {
        "effective_mode": mode,
        "should_skip": False,
        "promoted_to_weekly": False,
        "reason": "passthrough",
        "tdcc_week": "",
    }


def _parse_bool(val: str) -> bool:
    return str(val or "").strip().lower() in ("1", "true", "yes", "y", "on")


def main() -> None:
    parser = argparse.ArgumentParser(description="TWSE 行事曆休市守門與週五提前週報調度器")
    parser.add_argument("--resolve-github-outputs", action="store_true")
    parser.add_argument("--mode", default="daily")
    parser.add_argument("--stock", default="")
    parser.add_argument("--force", default="false")
    parser.add_argument("--mark-screener-emailed", action="store_true")
    parser.add_argument("--picks-path", default=str(DEFAULT_SCREENER_PICKS_PATH))
    parser.add_argument("--tdcc-week", default="")
    args = parser.parse_args()

    if args.mark_screener_emailed:
        marked = mark_screener_emailed(Path(args.picks_path), tdcc_week=args.tdcc_week or None)
        print(f"✅ 已標記 emailed_tdcc_week={marked or '(empty)'} -> {args.picks_path}")
        return

    if args.resolve_github_outputs:
        plan = resolve_workflow_dispatch_plan(
            requested_mode=args.mode,
            stock_arg=args.stock,
            force=_parse_bool(args.force),
        )
        print(
            f"[TWSE_CALENDAR] requested={args.mode} | effective={plan['effective_mode']} "
            f"| skip={plan['should_skip']} | promoted_weekly={plan['promoted_to_weekly']} "
            f"| reason={plan['reason']}"
        )
        gh_out = os.environ.get("GITHUB_OUTPUT", "").strip()
        if gh_out:
            with open(gh_out, "a", encoding="utf-8") as fh:
                fh.write(f"mode={plan['effective_mode']}\n")
                fh.write(f"stock_arg={str(args.stock or '').strip()}\n")
                fh.write(f"should_skip={'true' if plan['should_skip'] else 'false'}\n")
                fh.write(f"skip_reason={plan['reason']}\n")
        return

    today = datetime.datetime.now(TW_TZ).date()
    print(f"today={today.isoformat()} | is_holiday={is_twse_official_holiday(today)}")


if __name__ == "__main__":
    main()
